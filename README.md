# Grok Usage

**Budget your Grok weekly limit: pace each day, re-budget what's left, and never end up with zero-usage days.**

A desktop budget manager for your xAI / grok.com weekly limit. Set a daily
budget, watch your pace through the day, and what's left is re-budgeted over
the remaining days automatically — so you land at 99.9% right at reset
instead of running dry early or wasting allowance. Tokens and dollars split
by product (Build, Bot, Chat, API, Cursor), cached-input share, and cost per
million tokens. It only reads data: it never
spends Grok usage and never changes anything on xAI or grok.com.

![Grok Usage dashboard](docs/screenshot.png)

## Download (Windows)

1. Go to the [latest release](https://github.com/Zaaphod/grok-usage/releases/latest)
   and download **GrokUsage.exe**. No Python, no installer.
2. Double-click it. Windows SmartScreen may warn because the app is not
   code-signed: click **More info → Run anyway**.
3. On first run it walks you through pasting your grok.com cookie, then
   shows your dashboard. It also adds a Start menu shortcut.

That's it. Everything below is for running from source, macOS/Linux, or the
optional background collector.

## Why

The weekly limit is a black box. You find out you burned it when it's gone.
Grok Usage shows you the burn as it happens, including the one number that
matters day to day:

> **End today at ≤ 73.0% — now: 65.1%**

That's what's left of your week, spread evenly over the days remaining. Stay
under it and you never hit the wall on Sunday.

## Features

- Live weekly limit: percent, dollars, and tokens used and remaining
- Daily pacing goal, adjusted every day for what you've actually spent
- Usage split by product: Grok Build, Grok Bot, Chat, API, Cursor
- Cost per 1M tokens, week average and current 15-minute rate
- Cached-input share, so you can see why your effective rate is what it is
- Paid on-demand and credit-pool usage tracked separately from the allowance
- Browse past weeks, reset-aligned, with daily charts
- Optional background collector (NAS, Raspberry Pi, or your PC) that keeps
  history in a local SQLite store and publishes snapshots the viewer opens
  instantly

Full feature details: [docs/features.md](docs/features.md)

## Your cookie stays on your machine

Grok Usage reads your usage from grok.com using your own session cookie.
That cookie is stored encrypted on Windows (DPAPI, tied to your user
account) or in a mode-600 file elsewhere. It is never logged, never sent
anywhere except grok.com, and you should never paste it into a chat with
any assistant — the app asks for it directly.

## Not a programmer? Let your Grok Bot set it up

Copy the box below and paste it to your Grok Bot. It does the whole setup.
The only thing you do is paste your cookie into the Grok Usage window when
the bot walks you through it.

```
Please set up Grok Usage for me from https://github.com/Zaaphod/grok-usage

Follow BOT_SETUP.md in that repository. Do all of the setup yourself. Don't
ask me to open a terminal, run commands, edit files, or install things by
hand.

The only thing I should do is paste my grok.com cookie into the Grok Usage
app, and only after you walk me through finding it with the simple
step-by-step wording in BOT_SETUP. Never ask me to paste the cookie or any
key into this chat. Don't print, log, or save secrets in a place I might
share.

When you're done, tell me in plain language that it's ready and how I can
open it again later. If I ever want it removed, follow the undo steps in
BOT_SETUP and do that yourself too.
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
