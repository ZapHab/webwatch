"""
webwatch - watch web pages for changes and get notified.

Tracks one or more URLs, detects content changes (hash + diff), and
notifies you via console, webhook or Telegram. Designed to run unattended
with `--daemon` or from cron with `--once`.

Usage:
    python webwatch.py https://example.com/pricing
    python webwatch.py sites.txt --once --format json
    python webwatch.py https://example.com --selector ".price" --notify-telegram
    python webwatch.py --daemon --interval 300

Exit codes: 0 = no changes / success, 1 = usage or input error,
2 = fetch failure (all URLs failed).

Author: Edward Kikot
License: MIT
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

log = logging.getLogger("webwatch")

DEFAULT_STATE_DIR = Path(".webwatch")
DEFAULT_TIMEOUT = 20
DEFAULT_INTERVAL = 300
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (compatible; webwatch/1.0; +https://github.com/ZapHab/webwatch)"
)
SKIP_TAGS = {"script", "style", "noscript", "template", "svg"}

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class WebwatchError(Exception):
    """Base class for webwatch errors."""


class InputError(WebwatchError):
    """Bad arguments or unreadable input (exit code 1)."""


class FetchError(WebwatchError):
    """Could not fetch a URL (exit code 2)."""


# ---------------------------------------------------------------------------
# Content extraction
# ---------------------------------------------------------------------------


class _TextExtractor(HTMLParser):
    """Collect visible text from an HTML document."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            text = data.strip()
            if text:
                self.parts.append(text)


def html_to_text(html: str) -> str:
    """Strip tags/scripts and return normalized visible text."""
    extractor = _TextExtractor()
    extractor.feed(html)
    extractor.close()
    return normalize("\n".join(extractor.parts))


def normalize(text: str) -> str:
    """Collapse whitespace so cosmetic changes don't count as content."""
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def extract_fragment(html: str, selector: str) -> str:
    """Extract a CSS-ish selector: supports tag, .class, #id and tag.class.

    Kept dependency-free on purpose; for complex selectors install
    beautifulsoup4 and use --selector with full CSS support.
    """
    sel = selector.strip()
    m = re.fullmatch(r"(?P<tag>[a-zA-Z0-9-]*)(?:\.(?P<cls>[\w-]+))?(?:#(?P<id>[\w-]+))?", sel)
    if not m or (not m.group("tag") and not m.group("cls") and not m.group("id")):
        raise InputError(f"unsupported selector: {selector!r}")

    want_tag = (m.group("tag") or "").lower() or None
    want_cls = m.group("cls")
    want_id = m.group("id")

    pattern = re.compile(
        r"<(%s)([^>]*)>(.*?)</\1>" % (want_tag or r"[a-zA-Z0-9-]+"),
        re.IGNORECASE | re.DOTALL,
    )
    # Advance one character past a non-matching tag so nested elements
    # (div > span.price) are still found.
    pos = 0
    while True:
        match = pattern.search(html, pos)
        if not match:
            return ""
        attrs = match.group(2) or ""
        ok = True
        if want_id and not re.search(r'id=["\']%s["\']' % re.escape(want_id), attrs):
            ok = False
        if ok and want_cls:
            cm = re.search(r'class=["\']([^"\']*)["\']', attrs)
            if not cm or want_cls not in cm.group(1).split():
                ok = False
        if ok:
            return match.group(0)
        pos = match.start() + 1


# ---------------------------------------------------------------------------
# Fetching
# ---------------------------------------------------------------------------


@dataclass
class PageResult:
    url: str
    ok: bool
    text: str = ""
    status: int = 0
    error: str = ""

    @property
    def digest(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()[:16]


def fetch(url: str, timeout: int = DEFAULT_TIMEOUT, selector: str | None = None) -> PageResult:
    """Download a URL and reduce it to comparable text."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "en",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            charset = response.headers.get_content_charset() or "utf-8"
            status = getattr(response, "status", 200)
    except urllib.error.HTTPError as exc:
        return PageResult(url, ok=False, status=exc.code, error=f"HTTP {exc.code}")
    except Exception as exc:  # noqa: BLE001 - URLError, timeout, DNS, ...
        return PageResult(url, ok=False, error=str(exc) or type(exc).__name__)

    try:
        html = raw.decode(charset, errors="replace")
    except (LookupError, ValueError):
        html = raw.decode("utf-8", errors="replace")

    if selector:
        html = extract_fragment(html, selector)
        text = normalize(html_to_text(html)) or normalize(html)
    else:
        text = html_to_text(html)

    if not text:
        return PageResult(url, ok=False, status=status,
                          error="no extractable text (empty page or bad selector)")
    return PageResult(url, ok=True, text=text, status=status)


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


@dataclass
class WatchState:
    url: str
    digest: str = ""
    text: str = ""
    checked_at: str = ""
    changed_at: str = ""
    changes: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "digest": self.digest,
            "text": self.text,
            "checked_at": self.checked_at,
            "changed_at": self.changed_at,
            "changes": self.changes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "WatchState":
        return cls(
            url=data.get("url", ""),
            digest=data.get("digest", ""),
            text=data.get("text", ""),
            checked_at=data.get("checked_at", ""),
            changed_at=data.get("changed_at", ""),
            changes=int(data.get("changes", 0)),
        )


class StateStore:
    """JSON files under state_dir, one per URL."""

    def __init__(self, state_dir: Path = DEFAULT_STATE_DIR) -> None:
        self.state_dir = Path(state_dir)

    def _path(self, url: str) -> Path:
        name = hashlib.sha256(url.encode("utf-8")).hexdigest()[:20] + ".json"
        return self.state_dir / name

    def load(self, url: str) -> WatchState | None:
        path = self._path(url)
        if not path.exists():
            return None
        try:
            return WatchState.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError, ValueError) as exc:
            log.warning("corrupt state for %s (%s), starting fresh", url, exc)
            return None

    def save(self, state: WatchState) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._path(state.url).write_text(
            json.dumps(state.as_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


# ---------------------------------------------------------------------------
# Change detection and diff
# ---------------------------------------------------------------------------


def make_diff(old: str, new: str, context: int = 2, max_lines: int = 40) -> str:
    """Unified diff of two text snapshots, truncated for messaging."""
    diff = list(
        difflib.unified_diff(
            old.splitlines(), new.splitlines(), lineterm="", n=context
        )
    )
    if not diff:
        return ""
    if len(diff) > max_lines:
        diff = diff[:max_lines] + [f"... ({len(diff) - max_lines} more diff lines)"]
    return "\n".join(diff)


@dataclass
class CheckResult:
    url: str
    status: str  # "new" | "unchanged" | "changed" | "error"
    digest: str = ""
    diff: str = ""
    error: str = ""
    http_status: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "status": self.status,
            "digest": self.digest,
            "diff": self.diff,
            "error": self.error,
            "http_status": self.http_status,
            **self.extra,
        }


def check_url(
    url: str,
    store: StateStore,
    timeout: int = DEFAULT_TIMEOUT,
    selector: str | None = None,
    now: str = "",
) -> CheckResult:
    """Fetch a URL and compare it against the stored snapshot."""
    page = fetch(url, timeout=timeout, selector=selector)
    if not page.ok:
        return CheckResult(url, status="error", error=page.error, http_status=page.status)

    previous = store.load(url)
    if previous is None:
        store.save(
            WatchState(url=url, digest=page.digest, text=page.text,
                       checked_at=now, changes=0)
        )
        return CheckResult(url, status="new", digest=page.digest)

    if previous.digest == page.digest:
        previous.checked_at = now
        store.save(previous)
        return CheckResult(url, status="unchanged", digest=page.digest)

    diff = make_diff(previous.text, page.text)
    store.save(
        WatchState(
            url=url,
            digest=page.digest,
            text=page.text,
            checked_at=now,
            changed_at=now,
            changes=previous.changes + 1,
        )
    )
    return CheckResult(url, status="changed", digest=page.digest, diff=diff,
                       extra={"change_number": previous.changes + 1})


# ---------------------------------------------------------------------------
# Notification targets
# ---------------------------------------------------------------------------


def notify_console(results: list[CheckResult]) -> None:
    for r in results:
        if r.status == "changed":
            print(f"[CHANGED] {r.url}\n{r.diff}\n")
        elif r.status == "error":
            print(f"[ERROR] {r.url}: {r.error}", file=sys.stderr)


def notify_webhook(url: str, results: list[CheckResult], timeout: int = 15) -> None:
    """POST JSON results to any webhook (Slack/Discord-compatible text)."""
    changed = [r for r in results if r.status in ("changed", "error")]
    if not changed:
        return
    payload = json.dumps(
        {"text": "\n\n".join(
            f"{r.url}\n{r.diff or r.error}" for r in changed
        )},
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        url, data=payload, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            log.info("webhook status %s", response.status)
    except Exception as exc:  # noqa: BLE001
        log.warning("webhook failed: %s", exc)


def notify_telegram(results: list[CheckResult], timeout: int = 15) -> None:
    """Send changes to Telegram via Bot API (needs TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID)."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        log.warning(
            "telegram notification skipped: set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
        )
        return
    changed = [r for r in results if r.status in ("changed", "error")]
    if not changed:
        return
    text = "\n\n".join(
        f"<b>{r.url}</b>\n<pre>{(r.diff or r.error)[:3500]}</pre>" for r in changed
    )[:4000]
    payload = urllib.parse.urlencode(
        {"chat_id": chat_id, "text": text, "parse_mode": "HTML"}
    ).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage", data=payload
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            log.info("telegram status %s", response.status)
    except Exception as exc:  # noqa: BLE001
        log.warning("telegram failed: %s", exc)


# ---------------------------------------------------------------------------
# Input helpers
# ---------------------------------------------------------------------------


def load_targets(args: argparse.Namespace) -> list[str]:
    urls: list[str] = list(args.urls)
    if args.file:
        path = Path(args.file)
        if not path.exists():
            raise InputError(f"url list not found: {path}")
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(line)
    urls = list(dict.fromkeys(urls))  # dedupe, keep order
    for url in urls:
        if not re.match(r"^https?://", url, re.IGNORECASE):
            raise InputError(f"not an http(s) url: {url}")
    if not urls:
        raise InputError("no urls given (pass them or use --file)")
    return urls


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="webwatch",
        description="Watch web pages for changes and get notified.",
    )
    parser.add_argument("urls", nargs="*", help="URLs to watch")
    parser.add_argument("--file", help="file with one URL per line (# = comment)")
    parser.add_argument("--selector", help="watch only this element (tag, .class, #id)")
    parser.add_argument("--once", action="store_true", help="check once and exit")
    parser.add_argument("--daemon", action="store_true", help="run forever")
    parser.add_argument(
        "--interval", type=int, default=DEFAULT_INTERVAL,
        help=f"seconds between checks in daemon mode (default: {DEFAULT_INTERVAL})",
    )
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                        help=f"per-request timeout (default: {DEFAULT_TIMEOUT})")
    parser.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR),
                        help="where snapshots are stored")
    parser.add_argument("--format", choices=("text", "json"), default="text",
                        help="output format (default: text)")
    parser.add_argument("--notify-webhook", metavar="URL",
                        help="POST changes to this webhook")
    parser.add_argument("--notify-telegram", action="store_true",
                        help="send changes via Telegram bot")
    parser.add_argument("--verbose", action="store_true", help="enable info logging")
    return parser


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def run_once(args: argparse.Namespace, urls: list[str], store: StateStore) -> list[CheckResult]:
    now = time.strftime("%Y-%m-%dT%H:%M:%S")
    return [
        check_url(url, store, timeout=args.timeout, selector=args.selector, now=now)
        for url in urls
    ]


def report(results: list[CheckResult], fmt: str) -> None:
    if fmt == "json":
        print(json.dumps([r.as_dict() for r in results], ensure_ascii=False, indent=2))
        return
    for r in results:
        if r.status == "changed":
            print(f"CHANGED  {r.url}\n{r.diff}\n")
        elif r.status == "new":
            print(f"NEW      {r.url} (baseline saved: {r.digest})")
        elif r.status == "error":
            print(f"ERROR    {r.url}: {r.error}", file=sys.stderr)
        else:
            print(f"OK       {r.url} (unchanged)")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s %(message)s",
    )
    if args.once and args.daemon:
        print("error: --once and --daemon are mutually exclusive", file=sys.stderr)
        return 1
    if args.interval < 10:
        print("error: --interval must be >= 10 seconds", file=sys.stderr)
        return 1

    try:
        urls = load_targets(args)
    except InputError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    store = StateStore(Path(args.state_dir))

    try:
        if args.daemon:
            log.info("watching %s url(s) every %ss (Ctrl+C to stop)", len(urls), args.interval)
            while True:
                results = run_once(args, urls, store)
                for r in results:
                    if r.status == "changed":
                        log.info("CHANGED %s", r.url)
                if args.notify_webhook:
                    notify_webhook(args.notify_webhook, results)
                if args.notify_telegram:
                    notify_telegram(results)
                time.sleep(args.interval)
        else:
            results = run_once(args, urls, store)
            report(results, args.format)
            if args.notify_webhook:
                notify_webhook(args.notify_webhook, results)
            if args.notify_telegram:
                notify_telegram(results)
            if all(r.status == "error" for r in results):
                return 2
            return 0
    except KeyboardInterrupt:
        log.info("stopped")
        return 0
    except WebwatchError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
