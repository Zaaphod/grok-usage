# Grok Usage

A desktop dashboard and a portable background collector for your xAI / grok.com usage: weekly budget, tokens and dollars by product (Build, Bot, Chat, API, Cursor), cached-input share, and daily charts. It only reads data; it never spends Grok usage and never changes anything on xAI or grok.com.

![Grok Usage dashboard](docs/screenshot.png)

## Features

- Live weekly limit and daily usage from grok.com (a stored session cookie).
- Optional xAI Management API for Build / Chat / API daily totals.
- Incremental billing-event history in a local SQLite store (no secrets).
- Optional remote collector that fetches on a schedule and publishes a snapshot the viewer can open instantly.
- Window position, size, and table column widths remembered per user.
- Collector Start / Stop / Run now / Update cookie over SSH when you configure a host (the cookie is never logged).
- Collector status badge in the window (Running, scheduled, last success).
- Daily end-of-day goal on the adjusted pace: what is left of the week at the start of today, spread evenly over the days left (including today). The goal is (week % used before today) + (100 − that) ÷ days left. The "End today at ≤ X%" line, the marker on the weekly included usage bar, today's white tick on the week chart, and today's green or red bar color all use that one number.
- If today ended now: a light green line on the week chart, from the day after today through the end of the week, at (100 − usage so far, including today's partial) ÷ the number of days after today. The legend shows that value. It updates with live data and is hidden on a past week or when no future days remain. Future navy "tank" bars stay at the Adjusted target while today is under, and drop to this line when today is over (that leftover cannot be unspent). Today's tank stays at Adjusted. The Ideal and Adjusted lines are unchanged.
- Extra usage after the weekly allowance is used up: only events that draw from the included allowance (usage type not free, credits, or on_demand) are used to split the weekly percent across days, to compute $ and tokens per 1M, and to estimate past weeks, so credit-pool and paid on-demand events can no longer pile the whole week into one day. The note under the budget chart reports paid on-demand dollars and tokens (with the on-demand $ per 1M next to the included Bot rate) and the credit-pool tokens. A fresh week with nothing used says so instead of claiming billing events were unavailable.
- Cost per 1M tokens, selected week: a chart between the week budget chart and the full-history chart that follows the week picked in the week selector (Previous / Next / This week / the drop-down) and redraws when it changes. Same method as the full-history chart (change in the product's cents divided by the included tokens in between, credits and paid extra never counted) in 1-hour token-weighted bins (hours under 1M tokens skipped), Bot and Build, the week-average line, paid on-demand points, free-credits shading, grey collector-gap shading, line breaks at gaps, and an x axis spanning the whole reset-to-reset week in ET. Weeks before the first stored 5-minute snapshot show a "No cost data for this week" note. Check it with --test-cost-week OUT_DIR and --test-week-switch (hidden window; needs --store and --settings-file). Snapshots stored with no by-product split (a collector hiccup) are now ignored by the current rate and the cost charts.
- Cost per 1M tokens, full history: a chart above "This week's models" showing the included-allowance $ per 1M for Grok Bot (3-hour, token-weighted bins; bins under about 2M tokens are skipped) and Grok Build, week-average step lines, dashed lines at each weekly reset, paid on-demand points, shading for the free-credits period, and a line break wherever the collector has a gap over about 6 hours. It is computed live from the stored 5-minute snapshots and billing events on every refresh, so it covers the whole history and grows by itself; same method as the current rate (change in the product's cents divided by the included tokens in between, credits and paid extra never counted). Check it with --test-cost-history OUT_DIR (optionally --store a usage.sqlite copy), which also writes cost-history.png.
- Current rate: under the week-average $ per 1M tokens boxes, a "Current rate, last 15 min" box shows the same $ per 1M, $1 = tokens, and 1% = tokens for Grok Bot (and Grok Build once it has usage), computed over the newest stored weekly snapshots about 15 minutes apart: the change in the product's cents divided by the included-allowance tokens in billing events between those snapshot times, with the time window shown in ET. It shows "not enough recent usage" under about 1M tokens (or when the cost did not change), "allowance used up" at 100% or when credit-pool or paid extra events are in the window, and "week just reset" right after a reset. The week-average boxes are unchanged. Check it with --test-current-rate (optionally --store a usage.sqlite copy).
- Extra usage on the daily budget chart: paid on-demand (purple) and credit-pool (light purple, hatched) usage is stacked on top of each day's included bar, scaled as dollars divided by the week's included $ budget, and labeled with its dollars (for example +$10.00 paid). The percent under each day stays the included week percent. The extra segments do not change the Ideal, Adjusted or If today ended now lines or the over-target colors. Paid dollars come from the paid events; credit-pool dollars are grok.com's daily cost minus the paid events of that UTC day, spread over the credit events by tokens.
- Auto-refresh when new data arrives: about every 45 seconds the window checks the collector snapshot file's time and size (a file check only, with no network and no Grok usage). When it changes and stays the same for 5 seconds, the window redraws in place. It shows no popup, takes no focus, and keeps the window size and scroll position. Refresh reloads the collector snapshot right away when it is under 20 minutes old, and otherwise fetches from grok.com. "Last refreshed" shows when the collector fetched the data, so old data never looks current.
- Browse past weeks: Previous week / Next week / This week buttons and a dropdown of stored reset-aligned weeks. The week chart, Tokens per day, Dollars per day, totals, and models update for the selected week (those daily charts show the same 7 reset-aligned days as the week chart, including This week), and the window is clearly labeled when you are looking at a past week. Auto-refresh still updates the current week in the background. If official weekly percent and dollars were not stored for an older week, the window shows tokens from stored billing events and says so. The Weekly included usage card still appears and is labeled not recorded; when tokens can be estimated from official-week Build and Bot rates it also shows a hatched Estimated from tokens bar (never stored as official data). Empty dollar and rate sections are hidden so there is no large blank gap.
- Optional notify hook after the first load or a crash (a command you set in config; nothing is called if it is unset).
- Export-CSV fallback if the live session is missing.

## Paste this to your Grok Bot to download and set up

Not a programmer? Copy the box below and paste it to your Grok Bot. The bot will set everything up on your computer. The only thing you will do is paste a sign-in value into the Grok Usage window, when the bot walks you through it.

```
Please set up Grok Usage for me from https://github.com/Zaaphod/grok-usage

Follow BOT_SETUP.md in that repository. Do all of the setup yourself. Don't ask me to open a terminal, run commands, edit files, or install things by hand.

The only thing I should do is paste my grok.com cookie into the Grok Usage app, and only after you walk me through finding it with the simple step-by-step wording in BOT_SETUP. Never ask me to paste the cookie or any key into this chat. Don't print, log, or save secrets in a place I might share.

When you're done, tell me in plain language that it's ready and how I can open it again later. If I ever want it removed, follow the undo steps in BOT_SETUP and do that yourself too.
```

## Requirements

**Viewer (`grok_usage.py`):** Python 3.10+, `requests`, `matplotlib`, and `tkinter`. Pillow is optional (nicer window icon).

**Collector (`grok_usage_collector.py`):** Python 3.9+ and `requests` only. No GUI, no Windows-only APIs, no scheduler built in.

```bash
pip install -r requirements.txt
```

### What is Windows-only?

The viewer is a Tkinter app and runs on Windows, macOS, and Linux if tkinter is installed, but several conveniences are Windows-specific:

| Capability | Windows | macOS / Linux |
| --- | --- | --- |
| Dashboard window and charts | Yes | Yes (needs tkinter) |
| Cookie storage | DPAPI-encrypted | Mode-600 file in the state directory |
| Management key persistence | User environment variable | Mode-600 file in the state directory (or your own env) |
| Start menu shortcut | Yes | n/a |
| Taskbar AppUserModelID | Yes | n/a |
| Non-focus-stealing toast | Yes | Use `notify_command` (for example `notify-send`) |
| Win32 snapshot / extra window-placement helpers | Yes | Tk `geometry` is used on every platform |
| Collector itself | Yes | Yes |

Paths, secrets, team id, SSH host, and the notify hook come from a config file and/or environment variables. There are no machine names, personal paths, or keys in the scripts.

## Quick start (viewer)

1. Copy `config.example.json` to `config.json` next to `grok_usage.py` (or set `GROK_USAGE_CONFIG`). This file is gitignored.
2. Set `xai_team_id` if you will use the Management API (from console.x.ai). Put the key in the `XAI_MANAGEMENT_KEY` environment variable; do not put the key in chat or in a shared file.
3. Optionally set `snapshot_dir` to the folder where the collector publishes `usage.sqlite` and status JSON.
4. Run:

```bash
# Windows (no leftover console):
pythonw grok_usage.py

# macOS / Linux (or a Windows console):
python3 grok_usage.py
```

On first run the app may ask for a Management key and a grok.com Cookie header. Paste those into the app or a local prompt, never into a chat with an assistant. On Windows the cookie is stored with DPAPI for your user; elsewhere it is a mode-600 file under the state directory.

`--no-gui` writes charts and `dashboard.html` under `output/` without opening a window.

## Quick start (collector)

Copy `collector.env.example` to a file that is **not** on a shared or world-writable folder, `chmod 600` it, and fill in `GROK_COOKIE`, optional `XAI_MANAGEMENT_KEY` and `GROK_USAGE_TEAM_ID`, plus paths for the live database and published snapshot.

```bash
python3 grok_usage_collector.py --once --config /path/to/collector.env
```

`--update-cookie` and `--update-key` read the new value from stdin and write it to the config file; they never print it.

### Windows Task Scheduler

Create a hidden task that runs every 5 minutes:

`pythonw` or `python` with arguments `--once --config C:\path\to\collector.env`.

Keep `collector.env` in your user profile with tight ACLs, not in a shared folder.

### macOS / Linux cron or systemd

```
*/5 * * * *  /usr/bin/python3 /path/to/grok_usage_collector.py --once --config /path/to/collector.env
```

Redirect or discard stdout/stderr if you do not want cron mail; the script logs successful runs to `GROK_USAGE_LOG`. A systemd timer is a good alternative.

### NAS (TrueNAS cron)

Install Python 3.9+ and `requests` on the NAS (or a jail/dataset you prefer). Put the script on the NAS, and put `collector.env` in a **root-only** directory (mode 600), not on a guest-writable share. Publish the snapshot and status JSON to a folder the desktop app can read, and point the viewer's `snapshot_dir` at that folder.

Example cron (user `root`, every 5 minutes, stdout/stderr discarded):

```
*/5 * * * *  /usr/local/bin/python3 /path/to/grok_usage_collector.py --once --config /path/to/collector.env
```

On TrueNAS CORE you can create that job with `midclt call cronjob.create` if you want Start/Stop from the desktop app. Put the job id in `collector-cron.json` in the snapshot folder, and set `collector.start_command` / `stop_command` in the viewer config, for example:

```json
"start_command": "midclt call cronjob.update {id} '{\"enabled\": true}'",
"stop_command": "midclt call cronjob.update {id} '{\"enabled\": false}'"
```

Those commands are examples only; any remote command works.

### Raspberry Pi

Same as Linux. Python 3.9+ from apt (`sudo apt install python3 python3-requests` or a venv), copy the collector, use a mode-600 env file, and a crontab or systemd timer every 5 minutes. A Pi is a good always-on collector; the desktop viewer can read the published snapshot over a network share or a synced folder.

## Configuration

See `config.example.json` and `collector.env.example`. Useful environment variables (they override the file):

- `XAI_MANAGEMENT_KEY` — Management API key (never commit this)
- `GROK_USAGE_TEAM_ID` — team id for that API
- `GROK_USAGE_CONFIG` — path to the viewer config JSON
- `GROK_USAGE_SNAPSHOT_DIR` — published snapshot folder
- `GROK_USAGE_NOTIFY_COMMAND` — optional hook, with `{status}`, `{message}`, `{job}`
- `GROK_USAGE_SSH_HOST` / `GROK_USAGE_SSH_KEY` — collector SSH
- `GROK_USAGE_STATE_DIR` / `GROK_USAGE_SETTINGS_DIR` / `GROK_USAGE_TZ`

The per-user **state** directory (usage.sqlite, logs, cookie) is `%LOCALAPPDATA%\GrokUsage` on Windows and `~/.local/share/grok-usage` on macOS/Linux. UI **settings** (window size, not secrets) are `%APPDATA%\Grok Usage\settings.json` or `~/.config/grok-usage/settings.json`.

## License

MIT. Copyright (c) 2026 James Richters.
