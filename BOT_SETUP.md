# BOT_SETUP.md

This guide is for a Grok Bot (or another AI assistant) setting up **Grok Usage** for someone who is not a programmer.

**Do the work yourself.** Use your own tools to detect their operating system, install what is needed, download the program, create a launcher, and open the window. Do not ask them to open a terminal, type commands, edit files, or install anything by hand.

**The only thing they should do** is paste a grok.com sign-in value (a cookie) into the Grok Usage window, after you walk them through finding it with the wording in section 2. Never ask them to paste that cookie, or any key, into the chat. Never print, log, or save secrets in a place they might share.

Talk to them in plain language. Do not use jargon in messages they will read. Do not read this file aloud. Use the "What to say" lines as written, or something just as simple. Exact commands belong only in the "For you (the bot)" blocks and in the notes at the end.

---

## What you are installing

Grok Usage is a small desktop window that shows how much of their weekly Grok usage they have used, broken out by product (Build, Bot, Chat, API, Cursor), plus simple daily charts. It only reads usage. It never spends usage and never changes anything on xAI or grok.com.

You will:

1. Detect their operating system and get the program ready (Python with the window toolkit, the app files, a launcher with the icon).
2. Open the Grok Usage window for them.
3. Walk them, one small step at a time, through copying a sign-in cookie from grok.com and pasting it into that window (not into chat).
4. Check that the window is showing their usage, and tell them how to open it again later.

A Management API key is optional. Do not ask for one during first setup. The cookie is enough to get the window working.

**Do not set up a hidden 5-minute background refresh for a normal desktop install.** The app itself does not poll the network. It fetches once when the window opens, and again only when they click Refresh. If a collector snapshot folder is configured, the open window also checks that snapshot file's time and size about every 45 seconds (a file check only) and redraws on its own when the collector publishes new data. A background collector is optional later, and only if they clearly want always-on updates or already have an always-on machine for that (see section 4).

---

## Rules

- Never ask them to open a terminal or run a command.
- Never ask them to paste a cookie, a key, or a team id into this chat.
- Never print, log, or commit secrets. If a tool might echo a secret, do not use that path.
- If you write a config or env file, put it only on their machine, keep it private, and never put the cookie or a key in chat or in a shared folder.
- If something fails, fix it yourself or explain the problem in plain language. Do not hand them a command to try.
- If a step shows an installer or password prompt on their screen, ask them only to click Approve or to enter the password in that prompt — never to type a command.

---

## 1. Get the program ready (do this yourself)

Start with a short, plain message:

> I'm going to set up Grok Usage on your computer. You won't need to type any commands. I'll let you know when the window is open.

Then detect the OS and follow the matching subsection. After the window is open, go to section 2.

Shared steps on every OS:

1. Detect Windows, macOS, or Linux (including Raspberry Pi).
2. Install Python 3.10 or newer, with tkinter, if it is missing or cannot open a window (`import tkinter` must work).
3. Download the zip, not git: `https://github.com/Zaaphod/grok-usage/archive/refs/heads/main.zip`
4. Extract it into the per-OS folder below. The zip unpacks a `grok-usage-main` folder; unwrap it so `grok_usage.py`, `grok-usage.ico`, and `grok-usage-icon.png` sit in the install folder itself.
5. Create a virtual environment in that folder (recommended) and install `requirements.txt` into it. tkinter is not a pip package; it has to come from the Python install in step 2. Pillow is optional and makes the window icon look nicer.
6. Copy `config.example.json` to `config.json` next to `grok_usage.py`. Leave secrets out of it.
7. Create a launcher with the icon, as described for that OS. On Windows, launch the app first and see whether it already created a Start menu shortcut.
8. Do **not** create a 5-minute scheduled task as part of this default setup.
9. Open the app, confirm the window appeared, then continue with the cookie walkthrough.

### 1.1 Windows

**Install folder:** `%LOCALAPPDATA%\Programs\GrokUsage`

**For you (the bot) — Python, if missing**

Check `py -3 -c "import sys, tkinter; print(sys.version)"` or `python -c "import sys, tkinter; print(sys.version)"`. You need 3.10+ with tkinter.

Preferred:

```
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements --disable-interactivity
```

The official Python 3.12 winget package includes tcl/tk. After it finishes, refresh the process PATH from the Machine and User environment values, then verify `import tkinter` again.

If winget is not available or fails, use a silent python.org installer that includes tcl/tk. Download the current 3.12 Windows installer that matches the PC (`amd64` or `arm64`) and run it with:

```
python-3.12.x-amd64.exe /quiet InstallAllUsers=0 PrependPath=1 Include_tcltk=1 Include_pip=1 Include_launcher=1 Include_test=0 SimpleInstall=1
```

Use the `arm64` installer on ARM PCs. `Include_tcltk=1` is required. Then refresh PATH and verify tkinter.

**For you (the bot) — download, venv, packages**

```
$zip = "$env:TEMP\grok-usage-main.zip"
$dest = "$env:LOCALAPPDATA\Programs\GrokUsage"
Invoke-WebRequest -Uri "https://github.com/Zaaphod/grok-usage/archive/refs/heads/main.zip" -OutFile $zip
New-Item -ItemType Directory -Force -Path $dest | Out-Null
Expand-Archive -Path $zip -DestinationPath "$env:TEMP\grok-usage-extract" -Force
# Unwrap grok-usage-main so grok_usage.py is directly in $dest
Copy-Item -Recurse -Force "$env:TEMP\grok-usage-extract\grok-usage-main\*" $dest
py -3 -m venv "$dest\.venv"
& "$dest\.venv\Scripts\python.exe" -m pip install -U pip
& "$dest\.venv\Scripts\python.exe" -m pip install -r "$dest\requirements.txt"
Copy-Item "$dest\config.example.json" "$dest\config.json" -ErrorAction SilentlyContinue
```

Do not overwrite an existing `config.json` that already has their settings.

**For you (the bot) — launch, then the Start menu shortcut**

Start the window with no extra console:

```
& "$dest\.venv\Scripts\pythonw.exe" "$dest\grok_usage.py"
```

On Windows, the app itself tries to create a Start menu shortcut the first time it launches (`ensure_start_menu_shortcut` in `grok_usage.py`). It writes `Grok Usage.lnk` to the all-users Start menu (`%PROGRAMDATA%\Microsoft\Windows\Start Menu\Programs\Grok Usage.lnk`) if this process can write there; otherwise it writes the same name in the per-user Start menu (`%APPDATA%\Microsoft\Windows\Start Menu\Programs\Grok Usage.lnk`). The shortcut uses `pythonw.exe` next to the current interpreter (so a venv launch will point at the venv), the working directory is the script folder, and the icon is `grok-usage.ico` when that file is present. It would use `Run-GrokUsage.vbs` only if that file existed next to the script; this repository does not include that file, so the shortcut target is pythonw plus `grok_usage.py`.

After the window is open, check those two `.lnk` paths. If one exists and points at this install, do **not** create a second shortcut.

If neither shortcut was created, make a per-user Start menu shortcut yourself: target = the venv `pythonw.exe`, arguments = the quoted path to `grok_usage.py`, working directory = the install folder, icon = `grok-usage.ico`.

Then go to section 2.

### 1.2 macOS

**Install folder:** `~/Applications/Grok Usage` (create `~/Applications` if needed)

**For you (the bot) — Python, if missing**

Check `python3 -c "import sys, tkinter; print(sys.version)"`. You need 3.10+ with tkinter.

Preferred, if Homebrew is already there:

```
brew install python-tk@3.12
```

(or the current `python-tk` formula). Then verify `import tkinter` with the Homebrew `python3`.

If Homebrew is not available, use the official python.org macOS installer, which includes Tcl/Tk. If a graphical installer or password prompt appears, ask them only to approve it.

**For you (the bot) — download, venv, packages**

```
DEST="$HOME/Applications/Grok Usage"
ZIP="/tmp/grok-usage-main.zip"
curl -L "https://github.com/Zaaphod/grok-usage/archive/refs/heads/main.zip" -o "$ZIP"
mkdir -p "$DEST"
unzip -o "$ZIP" -d /tmp/grok-usage-extract
# Unwrap grok-usage-main so grok_usage.py is directly in $DEST
rsync -a "/tmp/grok-usage-extract/grok-usage-main/" "$DEST/"
python3 -m venv "$DEST/.venv"
"$DEST/.venv/bin/python" -m pip install -U pip
"$DEST/.venv/bin/python" -m pip install -r "$DEST/requirements.txt"
cp -n "$DEST/config.example.json" "$DEST/config.json"
```

**For you (the bot) — launcher with the icon**

Create a small app at `~/Applications/Grok Usage.app`, or a `Grok Usage.command` in `~/Applications` if you cannot build the app bundle. Prefer the `.app`.

A minimal `Grok Usage.app`:

- `Contents/MacOS/Grok Usage` — an executable script that `cd`s to the install folder and runs `.venv/bin/python grok_usage.py`.
- `Contents/Info.plist` — `CFBundleName` and `CFBundleDisplayName` are `Grok Usage`; `CFBundleIdentifier` can be `com.grokusage.viewer`; `CFBundleIconFile` is `AppIcon` if you create an icns.
- Icon: convert `grok-usage-icon.png` to `Contents/Resources/AppIcon.icns` with `sips` and `iconutil` when those tools exist. If you cannot make an icns, a `.command` plus the PNG is fine; make the `.command` executable.

Example `.command` body (only if you are not making an `.app`):

```
#!/bin/bash
DEST="$HOME/Applications/Grok Usage"
exec "$DEST/.venv/bin/python3" "$DEST/grok_usage.py"
```

Open the app with `open "~/Applications/Grok Usage.app"` (or the `.command`). Then go to section 2.

### 1.3 Linux and Raspberry Pi

**Install folder:** `~/.local/opt/grok-usage`

**For you (the bot) — Python, if missing**

Check `python3 -c "import sys, tkinter; print(sys.version)"`. You need 3.10+ with tkinter (3.9 is enough only if you are installing the collector by itself).

- Debian, Ubuntu, and Raspberry Pi OS: `sudo apt-get update && sudo apt-get install -y python3 python3-venv python3-pip python3-tk`
- Fedora / RHEL: `sudo dnf install -y python3 python3-pip python3-tkinter`
- Arch: `sudo pacman -S --noconfirm python python-pip python-virtualenv tk`

If `sudo` shows a password prompt, ask them only to enter the password in that prompt. Then verify `import tkinter`.

**For you (the bot) — download, venv, packages**

```
DEST="$HOME/.local/opt/grok-usage"
ZIP="/tmp/grok-usage-main.zip"
curl -L "https://github.com/Zaaphod/grok-usage/archive/refs/heads/main.zip" -o "$ZIP"
mkdir -p "$DEST"
unzip -o "$ZIP" -d /tmp/grok-usage-extract
rsync -a "/tmp/grok-usage-extract/grok-usage-main/" "$DEST/"
python3 -m venv "$DEST/.venv"
"$DEST/.venv/bin/python" -m pip install -U pip
"$DEST/.venv/bin/python" -m pip install -r "$DEST/requirements.txt"
cp -n "$DEST/config.example.json" "$DEST/config.json"
```

**For you (the bot) — desktop launcher with the icon**

Write `~/.local/share/applications/grok-usage.desktop` (create the folder if needed), using their real home path, not a placeholder:

```
[Desktop Entry]
Type=Application
Name=Grok Usage
Comment=Grok usage dashboard
Exec=/home/USER/.local/opt/grok-usage/.venv/bin/python /home/USER/.local/opt/grok-usage/grok_usage.py
Path=/home/USER/.local/opt/grok-usage
Icon=/home/USER/.local/opt/grok-usage/grok-usage-icon.png
Terminal=false
Categories=Utility;
```

Mark the file executable. Run `update-desktop-database ~/.local/share/applications` if that command exists. Then start the app with the venv `python` (same Exec line) so the window appears, and go to section 2.

### After the window is open

Tell them:

> I've set up Grok Usage and opened it on your computer. You should see a window titled Grok Usage. Next I'll help you connect it to your grok.com account. You won't need to type any commands. The only thing you'll do is copy a sign-in value from your browser and paste it into that window — not into this chat.

Then continue with section 2.

---

## 2. Walk them through the cookie (the only thing they do)

This is the one part that needs them. Go one step at a time. Wait until they say they are ready before you send the next step. If they get stuck, stay calm, repeat the same step in even simpler words, and do not jump ahead.

The sign-in value is called a cookie. The app has a **Paste cookie** button for it. Remind them, more than once if needed, not to paste it into the chat.

### Step A — Explain what is about to happen

> Grok Usage needs a one-time sign-in from your grok.com account so it can show your usage. I'll walk you through this slowly. You will copy a sign-in value (it is called a cookie) from your web browser and paste it into the Grok Usage window. Please don't paste it here in our chat — I should never see it. Tell me when you're ready to start.

### Step B — Open grok.com

> In your web browser, go to grok.com and make sure you're signed in, the same way you usually use Grok. Tell me when you can see your usual Grok page.

### Step C — Open the browser's inspect panel

> On that grok.com page, right-click a blank area and choose **Inspect** (some browsers say **Inspect element**). A panel will open on the side or the bottom of the window. That is normal. You are not changing your account — you are only looking up a sign-in value the app needs. Tell me when you can see that panel.

If they are on a Mac using Safari and there is no Inspect option, use this instead (only if needed):

> In Safari, open Settings, then Advanced, and turn on the option about features for web developers (it may say "Show features for web developers" or "Show Develop menu"). Close Settings. Then, in the Develop menu at the top of the screen, choose **Show Web Inspector**. Tell me when that panel is open.

### Step D — Open the Network list

> In that panel, click the **Network** tab. If you don't see the word Network, look for a double-arrow or a **>>** menu — it is often hiding in there. Tell me when you've clicked Network.

### Step E — Refresh the page

> With the Network tab open, refresh the grok.com page (you can press F5, or click the browser's refresh button). A list of items should appear in the panel. Tell me when you see that list.

### Step F — Copy the cookie

> Click the first item in that list that mentions grok. Then look for a section called **Request Headers**, and in that section a line called **Cookie**. Click the Cookie line and copy the whole long value. It will look like a long string of mixed text — that is expected. Tell me when you have it copied. Remember, don't paste it here.

If they cannot find "Cookie", try:

> Click a few other items in the list that mention grok.com, and look under Request Headers each time, until you see a Cookie line. If you'd like, you can also click the small filter or search box in that panel and type "cookie" to help find it.

### Step G — Paste it into the app, not into chat

> Now go to the Grok Usage window (it should already be on your screen). Click **Paste cookie**, paste what you copied, and confirm. Don't paste it into this chat. Tell me when that's done, and I'll check that the window is showing your usage.

If the window asked for the cookie on first launch, they can paste it into that prompt instead of using the button — still on their computer, never in chat.

### If the cookie is later expired

The window may say the cookie expired. Walk them through the same steps again, just as slowly, and have them use **Paste cookie** / **Update cookie** in the app.

---

## 3. Check that it worked (do this yourself)

After they confirm they pasted the cookie into the app, check the running window or a local data file yourself. You should see this week's usage numbers. Refresh in the app is only a backup if something looks stale.

Then tell them:

> You're all set. Your Grok Usage window should now show this week's usage. You can leave the window open, or close it and open it again later from the Start menu (Windows) or from the Grok Usage app on your computer. If the numbers ever stop updating, tell me and I'll help you refresh the sign-in the same way we just did.

Do not ask them to run a test command. If you want an extra check, run `python3 grok_usage.py --no-gui` yourself; it should finish cleanly and write files under `output/`.

---

## 4. Optional: a background collector (skip for a normal desktop install)

**Default: skip this section.** The desktop app does not poll grok.com or xAI. It fetches once at startup and again only when the person clicks Refresh. When a collector snapshot exists, the window redraws automatically when that snapshot changes (a file time and size check about every 45 seconds, with no network). For a normal computer, that is enough. Do not create a hidden 5-minute Task Scheduler job, launchd agent, cron line, or systemd timer unless they clearly ask for always-on updates, or they already have an always-on machine (a NAS, a Raspberry Pi, or a computer that stays on) and want a snapshot waiting when they open the window.

If you do set one up, do it yourself and tell them in plain language:

> I'll also set this to quietly refresh in the background every few minutes, so the numbers stay up to date even when the window is closed. You don't have to do anything for that.

Then, only with your own tools:

- Copy `collector.env.example` to a private env file that is **not** in a shared or easily published folder. On Windows, keep it in their user profile; on macOS or Linux, mode 600.
- Put the cookie into that file with the collector's `--update-cookie` option, reading the value from stdin. Never print it. Only do this if you already have a safe local way to pass the value.
- Do not put a Management key in unless they later choose to add one.
- Schedule the **collector** script, not the desktop window: `grok_usage_collector.py --once --config /path/to/collector.env` every 5 minutes, hidden (see the notes at the end for per-OS commands). The collector will not run unless you pass `--once` or one of its other action flags.
- Point the viewer's `snapshot_dir` at the folder where the collector publishes `usage.sqlite` and `collector-status.json`.

If this would require new machines, new accounts, or SSH keys they do not already have, skip it.

---

## 5. Optional Management key (skip unless they ask)

Do not bring this up during first setup. If they later want extra daily totals from the xAI Management API, walk them to [console.x.ai](https://console.x.ai/), help them create a key, and have them enter it **in the Grok Usage window or a local prompt on their computer**, never in chat. You may also store it in a private user setting (`XAI_MANAGEMENT_KEY`) or, on macOS/Linux, a mode-600 file in the app's state folder. Never put the key in `config.json` if that file might be shared.

---

## 6. If they want it removed

Do the removal yourself. Then tell them, in plain language, that it is gone. Nothing here requires a restart of their computer.

**On every OS:** stop and remove any background collector you created; delete its private env file and any live database or log folder you created (that also removes the collector's stored cookie or key); remove a published snapshot folder, or leave it if they still want the history. Unset `XAI_MANAGEMENT_KEY` and `GROK_USAGE_TEAM_ID` if you set them. Uninstall Python itself only if you installed it solely for this project.

**Windows**

- Delete the Start menu shortcut(s) you found or created: `%PROGRAMDATA%\Microsoft\Windows\Start Menu\Programs\Grok Usage.lnk` and/or `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Grok Usage.lnk`.
- Delete the install folder `%LOCALAPPDATA%\Programs\GrokUsage`.
- If you created a scheduled collector task, delete it (for example the task name you chose, such as `Grok Usage collector`).
- If they want a full wipe, also delete the state folder `%LOCALAPPDATA%\GrokUsage` (cookie, usage history, logs) and the settings folder `%APPDATA%\Grok Usage` (window size and layout).

**macOS**

- Delete `~/Applications/Grok Usage.app` and/or `~/Applications/Grok Usage.command`, and the install folder `~/Applications/Grok Usage`.
- If you created a LaunchAgent, unload and delete it (for example `~/Library/LaunchAgents/com.grokusage.collector.plist`).
- If they want a full wipe, also delete `~/.local/share/grok-usage` (or `$XDG_DATA_HOME/grok-usage`) and `~/.config/grok-usage` (or `$XDG_CONFIG_HOME/grok-usage`).

**Linux and Raspberry Pi**

- Delete `~/.local/share/applications/grok-usage.desktop` and the install folder `~/.local/opt/grok-usage`.
- If you created a systemd user timer or a cron line, disable and remove it.
- If they want a full wipe, also delete `~/.local/share/grok-usage` (or `$XDG_DATA_HOME/grok-usage`) and `~/.config/grok-usage` (or `$XDG_CONFIG_HOME/grok-usage`).

---

## Notes for you (do not read this aloud)

These are the technical details you may need. Keep them out of messages to the person.

**Why there is no default 5-minute task.** In `grok_usage.py` the GUI section states: "No network polling. Fetch once at startup and again when the user clicks Refresh." The one-minute `after()` timer only updates the "Last refreshed" age label. The auto-refresh timer (`AUTO_REFRESH_SEC`, 45 seconds) only checks the published snapshot file's time and size, and redraws from it when it changes. Neither timer touches the network. `SNAPSHOT_FRESH_SEC` (default 20 minutes) is only about whether a collector snapshot is fresh enough to open without a live fetch. The collector script has no built-in scheduler; it exits with an error unless you pass `--once`, `--status`, `--update-cookie`, `--update-key`, or `--seed`.

**If you do schedule a collector.** Run only `grok_usage_collector.py --once --config /path/to/collector.env` every 5 minutes, hidden. Do not schedule the desktop app.

- Windows: a hidden Task Scheduler task, `/SC MINUTE /MO 5`, running the venv `pythonw.exe` (not `python.exe`) with those arguments so no console flashes. Set the working directory to the install folder and Hidden = true (task XML, or the equivalent in the Task Scheduler COM API).
- macOS: a LaunchAgent in `~/Library/LaunchAgents/` with `StartInterval` 300 and `ProgramArguments` pointing at the venv Python, the collector script, `--once`, and `--config`.
- Linux: a systemd user timer (`OnCalendar=*:0/5`) or a user crontab line `*/5 * * * *` with the same command; discard stdout/stderr if you do not want mail.

**Windows shortcut behavior (from the code).** `main()` calls `ensure_start_menu_shortcut()` on every normal launch, including `--no-gui`. It is a no-op on non-Windows. All-users path is preferred when writable; it will not also create a per-user duplicate if the all-users shortcut already exists. `Set-LnkAppUserModelId.ps1` is used only if that helper is present next to the script; this repository does not include it, so pinning the taskbar icon may not get an AppUserModelID unless you add one yourself. Default `APP_USER_MODEL_ID` is `GrokUsage.App` and can be set in config.

**Requirements.** Viewer: Python 3.10+, `requests`, `matplotlib`, `tkinter`. Collector: Python 3.9+ and `requests` only. See `README.md` for Windows-only conveniences (DPAPI cookie storage, Start menu shortcut, taskbar id, toasts). On macOS/Linux the cookie and optional key are mode-600 files under the state directory.

**Paths.** State (usage.sqlite, logs, cookie): `%LOCALAPPDATA%\GrokUsage` or `~/.local/share/grok-usage`. UI settings (window size, not secrets): `%APPDATA%\Grok Usage\settings.json` or `~/.config/grok-usage/settings.json`. Overrides: `GROK_USAGE_STATE_DIR`, `GROK_USAGE_SETTINGS_DIR`, `GROK_USAGE_CONFIG`.

**Config and secrets.** Paths, team id, SSH host, and the optional notify hook come from `config.json` and/or environment variables. The cookie lives in the user state directory, not in git. On Windows it is DPAPI-encrypted; elsewhere it is a mode-600 file. `--update-cookie` and `--update-key` on the collector read from stdin and never print the value.

**Launch and flags.** Windows viewer: venv `pythonw.exe grok_usage.py`. macOS/Linux viewer: venv `python3 grok_usage.py`. `--no-gui` writes charts and `dashboard.html` under `output/` without a window (you can use this to verify). `--force-fetch` skips a collector snapshot and fetches from grok.com incrementally. `--config` and `--settings-file` are available if you need them.

**Collector flags.** `--once --config /path/to/collector.env`. Status kinds include `ok`, `auth`, and `backoff`. Auth failures after `FAIL_THRESHOLD` should surface in the app as an expired cookie, which you resolve by walking them through section 2 again.

**Verification you can run yourself.** After a cookie paste, the window should show weekly totals. `python3 grok_usage.py --no-gui` should exit 0 when data is available. If SSH control is configured, **Run now** should update the status line and **Update cookie** should report success without showing the cookie.

**Safety.** This repository must not contain cookies, keys, tokens, IPs, hostnames, or personal paths. If you ever need to copy a secret, do it through a local prompt, a local form, or stdin — never through chat.
