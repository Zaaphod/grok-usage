# BOT_SETUP.md

Step-by-step instructions for another person's Grok Bot or AI assistant to install Grok Usage for its user. Humans can follow this too.

**Rules you must follow**

- Never ask the user to paste a grok.com Cookie header or an xAI Management key into chat.
- Never print, log, echo, or commit those values, the team id, or the contents of `collector.env` / `config.json`.
- If a command would display an env file, skip it or redact it.
- Prefer a local prompt, a local GUI field, or a file the user edits themselves (mode 600 / tight ACLs).
- Do not force-close the user's other apps. Do not put secrets on a shared, synced, or world-writable folder.

## 1. Get the code

Clone https://github.com/Zaaphod/grok-usage (if it is still private, the user must grant access or provide a local copy). Work from that folder.

```bash
git clone https://github.com/Zaaphod/grok-usage.git
cd grok-usage
```

Install Python if needed: **3.10+** for the viewer, **3.9+** for the collector only.

```bash
python3 -m pip install -r requirements.txt
```

On Windows, install Python from python.org and enable **tcl/tk** and **py launcher**. On Debian/Raspberry Pi: `sudo apt install python3 python3-tk python3-pip` and then install `requests` and `matplotlib` (viewer) or just `requests` (collector).

## 2. Viewer config (no secrets required yet)

Copy `config.example.json` to `config.json` in the same folder (already gitignored). Set:

- `timezone` — IANA zone for display (for example `America/New_York`).
- `xai_team_id` — only if using the Management API. Ask the user to paste it into `config.json` themselves, or set `GROK_USAGE_TEAM_ID` in their user environment. Do not put it in chat.
- `snapshot_dir` — folder where the collector will publish `usage.sqlite` and `collector-status.json`. Leave empty if the viewer will fetch on its own.
- `notify_command` — optional. Examples:
  - Linux: `notify-send Grok Usage {message}`
  - A wrapper script the user already has: `C:\Tools\notify.cmd {job} {message} --status {status}`
- `collector.ssh_host`, `ssh_key`, `remote_script`, `remote_config`, `start_command`, `stop_command` — only if you will manage a remote collector over SSH. Use a host alias, not a hard-coded assumption. `start_command` / `stop_command` may include `{id}` (from `collector-cron.json` in the snapshot folder) and `{enabled}`.

## 3. Where to get the grok.com cookie (safely)

The cookie is the `Cookie` request header from a logged-in grok.com session.

1. The user signs in at https://grok.com in their own browser.
2. They open DevTools → Network, click any request to grok.com, and copy the **Cookie** request header value.
3. They paste it only into:
   - the viewer's **Paste cookie** or **Collector → Update cookie** dialog, or
   - a local `--update-cookie` stdin redirect from a file they create and then delete, or
   - the `GROK_COOKIE=` line of their private `collector.env` (mode 600), edited locally.

Tell them this in words. Do not offer to receive the value in chat.

Storage:

- Viewer on Windows: DPAPI-encrypted file in the state directory (`%LOCALAPPDATA%\GrokUsage\live_cookie.bin`).
- Viewer elsewhere: mode-600 file in `~/.local/share/grok-usage/` (or `GROK_USAGE_STATE_DIR`).
- Collector: only inside the env/config file you pointed `--config` at.

## 4. Management API key (optional)

If the user wants Build/Chat/API daily totals from the Management API:

1. They create a **Management** key at https://console.x.ai (Team settings → Management Keys), not a regular API key.
2. They set `XAI_MANAGEMENT_KEY` in their user environment, or (collector) in `collector.env`.
3. They set `GROK_USAGE_TEAM_ID` or `xai_team_id` the same way.

The viewer can prompt once in a local console or window and then persist the key (Windows user env, or a mode-600 `management.key` in the state directory on other systems). Still never through chat.

## 5. Scheduling the collector

Pick one host that stays on (a NAS, a Raspberry Pi, or the desktop itself).

- **Linux / macOS / Raspberry Pi:** crontab `*/5 * * * *` or a systemd timer running `python3 grok_usage_collector.py --once --config /path/to/collector.env`. Discard stdout/stderr if you do not want mail; logging goes to `GROK_USAGE_LOG`.
- **Windows:** Task Scheduler, hidden, every 5 minutes, same arguments.
- **TrueNAS:** a cron job (optionally via `midclt call cronjob.create`). Keep `collector.env` in a root-only directory, not on a guest-writable share. Publish the snapshot to a share the desktop can read.

A first run can seed an existing local `usage.sqlite` with `--seed /path/to/usage.sqlite`. After that, runs are incremental.

## 6. Verify it works

1. Run `python3 grok_usage_collector.py --once --config /path/to/collector.env`. A successful run stays quiet on stdout and writes a status JSON (no secrets) and, if configured, a snapshot. Confirm the snapshot file grows and `collector-status.json` has a recent success time. Do not `cat` the env file to "verify" the cookie.
2. Open the viewer (`pythonw grok_usage.py` on Windows, `python3 grok_usage.py` elsewhere). It should load the snapshot if `snapshot_dir` is set, or fetch incrementally. Weekly percent and dollar figures should appear. Refresh is a manual fallback.
3. If you configured SSH, use **Run now** and confirm the status line updates. **Update cookie** should report success without showing the cookie.
4. `python3 grok_usage.py --no-gui` should exit 0 when data is available and write files under `output/`.

If the cookie is expired, the UI says `cookie expired - open Grok Usage > Update cookie`. Have the user paste a fresh header locally.

## 7. How to undo

1. Disable or delete the scheduled task / cron / systemd timer / TrueNAS cron job.
2. Remove the collector env file and the live database/log directory you created (this deletes the stored cookie/key for the collector).
3. Remove any published snapshot folder you created, or leave it if the user still wants history.
4. For the viewer: delete the Start menu shortcut if one was created (`Grok Usage.lnk` under the user's or all-users Start Menu\Programs). Delete the state directory (`%LOCALAPPDATA%\GrokUsage` or `~/.local/share/grok-usage`) and the settings directory (`%APPDATA%\Grok Usage` or `~/.config/grok-usage`) if the user wants a full wipe (this removes the local cookie, optional key file, sqlite history, and window settings).
5. Unset `XAI_MANAGEMENT_KEY` and `GROK_USAGE_TEAM_ID` from the user environment if you set them.
6. Uninstall Python packages only if you installed them solely for this project.

The git clone folder can then be deleted. Nothing in this repository requires a machine reboot.
