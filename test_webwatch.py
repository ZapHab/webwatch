"""
Offline tests for webwatch. No external network needed - a local
HTTP server is started in-process.

Run:  python test_webwatch.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import webwatch
from webwatch import (
    InputError,
    StateStore,
    WatchState,
    check_url,
    extract_fragment,
    html_to_text,
    load_targets,
    make_diff,
    normalize,
    fetch,
)

FAILED = 0


def ok(label: str, condition: bool, detail: str = "") -> None:
    global FAILED
    if condition:
        print(f"OK   {label}")
    else:
        FAILED += 1
        print(f"FAIL {label} {detail}")


# ---------------------------------------------------------------------------
# Local test server
# ---------------------------------------------------------------------------

PAGES: dict[str, str] = {}
STATUS: dict[str, int] = {}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if self.path == "/missing":
            self.send_response(404)
            self.end_headers()
            return
        body = PAGES.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(STATUS.get(self.path, 200))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, *args) -> None:  # silence
        pass


def start_server() -> tuple[HTTPServer, str]:
    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_html_to_text() -> None:
    html = """
    <html><head><title>T</title><script>var x = 1;</script>
    <style>.a{color:red}</style></head>
    <body><h1> Hello   World </h1><p>Line 1</p><p>Line 2 &amp; more</p></body></html>
    """
    text = html_to_text(html)
    ok("script stripped", "var x" not in text)
    ok("style stripped", "color:red" not in text)
    ok("tags stripped", "<h1>" not in text)
    ok("entities decoded", "Line 2 & more" in text)
    ok("text present", "Hello World" in text and "Line 1" in text)


def test_normalize() -> None:
    ok("collapses spaces", normalize("  a \t b  ") == "a b")
    ok("drops empty lines", normalize("a\n\n \n b") == "a\nb")
    ok("keeps lines", normalize("a\nb") == "a\nb")


def test_extract_fragment() -> None:
    html = """
    <div id="main"><span class="price old">$9</span>
    <span class="price">$19</span><p>ignore</p></div>
    """
    frag = extract_fragment(html, ".price")
    ok("class selector first match", "$9" in frag)
    frag = extract_fragment(html, "span.price")
    ok("tag.class selector", "$9" in frag)
    frag = extract_fragment(html, "#main")
    ok("id selector", "ignore" in frag)
    ok("missing selector -> empty", extract_fragment(html, ".nope") == "")
    try:
        extract_fragment(html, "..bad..")
    except InputError:
        ok("bad selector raises", True)
    else:
        ok("bad selector raises", False)


def test_make_diff() -> None:
    diff = make_diff("a\nb\nc", "a\nB\nc")
    ok("diff detects line change", "-b" in diff and "+B" in diff)
    ok("diff context present", "@@" in diff)
    ok("no change -> empty", make_diff("same", "same") == "")
    long_old = "\n".join(f"line {i}" for i in range(200))
    long_new = "\n".join(f"line {i}!" for i in range(200))
    diff = make_diff(long_old, long_new, max_lines=10)
    ok("diff truncated", "more diff lines" in diff, diff[:200])


def test_state_store(tmp: Path) -> None:
    store = StateStore(tmp / "state")
    ok("missing state -> None", store.load("http://x") is None)
    state = WatchState(url="http://x", digest="abc", text="hello", changes=3)
    store.save(state)
    loaded = store.load("http://x")
    ok("state roundtrip", loaded is not None and loaded.digest == "abc")
    ok("changes preserved", loaded is not None and loaded.changes == 3)
    ok("url survives hashing", loaded is not None and loaded.url == "http://x")
    # corrupt file
    for p in (tmp / "state").glob("*.json"):
        p.write_text("{not json", encoding="utf-8")
    ok("corrupt state -> None", store.load("http://x") is None)


def test_load_targets(tmp: Path) -> None:
    class A:
        urls = ["https://a.example"]
        file = None

    ok("keeps valid url", load_targets(A) == ["https://a.example"])

    list_file = tmp / "urls.txt"
    list_file.write_text(
        "# comment\nhttps://b.example\n\nnot-a-url\nhttps://c.example\n",
        encoding="utf-8",
    )

    class B:
        urls = []
        file = str(list_file)

    try:
        load_targets(B)
    except InputError as exc:
        ok("invalid line raises", "not-a-url" in str(exc))
    else:
        ok("invalid line raises", False)

    list_file.write_text("# comment\nhttps://b.example\n\nhttps://c.example\n", encoding="utf-8")
    got = load_targets(B)
    ok("file parsed + deduped", got == ["https://b.example", "https://c.example"], str(got))

    class C:
        urls = []
        file = None

    try:
        load_targets(C)
    except InputError:
        ok("no urls raises", True)
    else:
        ok("no urls raises", False)


def test_fetch_and_check(server_url: str) -> None:
    PAGES["/page"] = "<html><body><h1>Title</h1><p>Body v1</p></body></html>"

    page = fetch(server_url + "/page")
    ok("fetch ok", page.ok, page.error)
    ok("fetch text", "Body v1" in page.text, page.text)
    ok("digest short", len(page.digest) == 16)

    page404 = fetch(server_url + "/missing")
    ok("404 -> not ok", not page404.ok and page404.status == 404)
    ok("404 has error", "404" in page404.error)

    page404b = fetch(server_url + "/nope")
    ok("missing page -> not ok", not page404b.ok)

    with tempfile.TemporaryDirectory() as td:
        store = StateStore(Path(td))
        r1 = check_url(server_url + "/page", store, now="2026-01-01T00:00:00")
        ok("first check = new", r1.status == "new", r1.status)
        r2 = check_url(server_url + "/page", store, now="2026-01-01T00:01:00")
        ok("second check = unchanged", r2.status == "unchanged", r2.status)

        PAGES["/page"] = "<html><body><h1>Title</h1><p>Body v2 CHANGED</p></body></html>"
        r3 = check_url(server_url + "/page", store, now="2026-01-01T00:02:00")
        ok("edit detected", r3.status == "changed", r3.status)
        ok("diff has old line", "-Body v1" in r3.diff, r3.diff)
        ok("diff has new line", "+Body v2 CHANGED" in r3.diff)
        ok("change counter", r3.extra.get("change_number") == 1, str(r3.extra))

        # cosmetic whitespace change should NOT count (normalize collapses)
        PAGES["/page"] = "<html><body><h1>Title</h1><p>Body v2 CHANGED</p>   </body></html>"
        r4 = check_url(server_url + "/page", store, now="2026-01-01T00:03:00")
        ok("whitespace-only = unchanged", r4.status == "unchanged", r4.status)

        # error path
        r5 = check_url(server_url + "/missing", store, now="2026-01-01T00:04:00")
        ok("404 check = error", r5.status == "error", r5.status)

        del PAGES["/page"]


def test_selector_watch(server_url: str) -> None:
    PAGES["/product"] = """
    <html><body>
      <div class="ad">Buy now, 50% off!!!</div>
      <div class="price">$19.99</div>
      <footer>Copyright</footer>
    </body></html>
    """
    with tempfile.TemporaryDirectory() as td:
        store = StateStore(Path(td))
        r1 = check_url(server_url + "/product", store, selector=".price", now="t1")
        ok("selector baseline", r1.status == "new", r1.status + " " + r1.error)
        r2 = check_url(server_url + "/product", store, selector=".price", now="t2")
        ok("selector unchanged", r2.status == "unchanged", r2.status)

        # ad changes, price doesn't -> with selector, no change detected
        PAGES["/product"] = PAGES["/product"].replace("50% off", "70% off!!")
        r3 = check_url(server_url + "/product", store, selector=".price", now="t3")
        ok("ad change ignored with selector", r3.status == "unchanged", r3.status)

        # price changes -> detected
        PAGES["/product"] = PAGES["/product"].replace("$19.99", "$17.99")
        r4 = check_url(server_url + "/product", store, selector=".price", now="t4")
        ok("price change detected", r4.status == "changed", r4.status)

        # bad selector
        r5 = check_url(server_url + "/product", store, selector=".nothing", now="t5")
        ok("bad selector -> error", r5.status == "error", r5.status)
    del PAGES["/product"]


def test_cli(server_url: str) -> None:
    PAGES["/cli"] = "<html><body><p>hello</p></body></html>"
    with tempfile.TemporaryDirectory() as td:
        state = str(Path(td) / "st")

        code = webwatch.main(["--once", "--state-dir", state, "ftp://bad.example"])
        ok("bad scheme exits 1", code == 1)

        code = webwatch.main(["--once", "--state-dir", state])
        ok("no urls exits 1", code == 1)

        code = webwatch.main(["--once", "--daemon", "--state-dir", state, server_url + "/cli"])
        ok("once+daemon exits 1", code == 1)

        code = webwatch.main(["--once", "--interval", "5", "--state-dir", state, server_url + "/cli"])
        ok("interval < 10 exits 1", code == 1)

        code = webwatch.main(["--once", "--state-dir", state, "--format", "json", server_url + "/cli"])
        ok("success exits 0", code == 0)

        code = webwatch.main(["--once", "--state-dir", state, server_url + "/missing"])
        ok("all-failed exits 2", code == 2)
    del PAGES["/cli"]


def test_json_output(server_url: str) -> None:
    PAGES["/j"] = "<html><body><p>v1</p></body></html>"
    import io
    from contextlib import redirect_stdout

    with tempfile.TemporaryDirectory() as td:
        buf = io.StringIO()
        with redirect_stdout(buf):
            webwatch.main(["--once", "--state-dir", str(Path(td) / "s"),
                           "--format", "json", server_url + "/j"])
        out = json.loads(buf.getvalue())
        ok("json output list", isinstance(out, list) and out[0]["status"] == "new")
    del PAGES["/j"]


def main() -> int:
    test_html_to_text()
    test_normalize()
    test_extract_fragment()
    test_make_diff()
    with tempfile.TemporaryDirectory() as td:
        test_state_store(Path(td))
        test_load_targets(Path(td))

    server, base = start_server()
    try:
        test_fetch_and_check(base)
        test_selector_watch(base)
        test_cli(base)
        test_json_output(base)
    finally:
        server.shutdown()

    print()
    if FAILED:
        print(f"{FAILED} TEST(S) FAILED")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
