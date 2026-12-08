# webwatch

Watch web pages for changes and get notified — prices, stock, terms pages, competitor updates, status pages.

Tracks one or more URLs, detects real content changes (cosmetic whitespace doesn't count), builds a diff of what changed, and notifies you via console, webhook or Telegram. Zero dependencies: Python standard library only.

## Features

- **Change detection with diffs** — see exactly which lines changed
- **Selector mode** — watch only one element (`.price`, `#total`, `div.stats`), ignore ads and banners
- **Noise filtering** — scripts/styles stripped, whitespace normalized, so layout tweaks don't trigger false alarms
- **Notifications** — console output, any JSON webhook (Slack/Discord style), Telegram bot
- **Stateful** — snapshots stored locally, change history counted per URL
- **Daemon or cron** — run forever with `--daemon`, or once from cron/CI with `--once`
- **JSON output** — pipe results into other tools
- **Offline tests** — 56 tests against a local HTTP server, no network needed

## Setup

```bash
git clone https://github.com/ZapHab/webwatch.git
cd webwatch
python -m venv .venv
.venv\Scripts\activate        # Windows
source .venv/bin/activate     # macOS/Linux
```

No dependencies to install — standard library only. Requires Python 3.10+.

## Usage

```bash
# Watch a page (first run saves a baseline)
python webwatch.py https://example.com/pricing

# Check once, JSON output (great for cron)
python webwatch.py https://example.com --once --format json

# Watch only the price element — ads and banners won't trigger alarms
python webwatch.py https://shop.example/product/42 --selector ".price"

# Watch many URLs from a file, notify Telegram on changes
python webwatch.py --file sites.txt --notify-telegram

# Run as a service, check every 5 minutes
python webwatch.py --daemon --interval 300 --notify-webhook https://hooks.slack.com/services/XXX

# Custom state location
python webwatch.py https://example.com --state-dir /var/lib/webwatch
```

`sites.txt` (one URL per line, `#` = comment):

```
# competitor prices
https://competitor.example/pricing
https://other.example/plans
```

### Telegram notifications

```bash
export TELEGRAM_BOT_TOKEN="123456:ABC..."   # from @BotFather
export TELEGRAM_CHAT_ID="your chat id"      # from @userinfobot
python webwatch.py https://example.com --notify-telegram
```

### Example output

```
CHANGED  https://example.com/pricing
--- https://example.com/pricing
+++ https://example.com/pricing
@@ -3,4 +3,4 @@
-Free plan
-- Pro plan $12/mo
+Free plan
+- Pro plan $9/mo
```

## Exit codes

| Code | Meaning |
|------|---------|
| 0 | Success (including "no changes") |
| 1 | Usage/input error (bad URL, bad selector, bad flags) |
| 2 | All fetches failed (network down, all URLs 404) |

## How it works

1. Fetch page → strip `<script>`/`<style>` → extract visible text → normalize whitespace
2. Hash the text; compare with the stored snapshot
3. On difference: produce a unified diff, save the new snapshot, notify

Because whitespace and markup are normalized, a CSS/layout change won't wake you up — only actual content changes do.

## Tests

```bash
python test_webwatch.py
```

Tests spin up a local HTTP server in-process; no internet required.

## Project structure

```
webwatch/
├── webwatch.py        # CLI + fetch/diff/notify logic
├── test_webwatch.py   # offline unit tests (local HTTP server)
├── requirements.txt   # empty — stdlib only
└── README.md
```

## License

MIT
