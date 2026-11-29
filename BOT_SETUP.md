# BOT_SETUP.md

This guide is for a Grok Bot (or another AI assistant) setting up **Grok Usage** for someone who is not a programmer.

**Do the work yourself.** Use your own tools to download the program, install what it needs, write the config files, open the window, and (if you set one up) schedule the background updater. Do not ask the person to open a terminal, type commands, edit files, or install anything by hand.

**The only thing they should do** is paste a grok.com sign-in value (a cookie) into the Grok Usage window, after you walk them through finding it with the wording below. Never ask them to paste that cookie, or any key, into the chat. Never print, log, or save secrets in a place they might share.

Talk to them in plain language. Do not use jargon in messages they will read. Do not read this file aloud. Use the "What to say" lines as written, or something just as simple.

---

## What you are installing

Grok Usage is a small desktop window that shows how much of their weekly Grok usage they have used, broken out by product (Build, Bot, Chat, API, Cursor), plus simple daily charts. It only reads usage. It never spends usage and never changes anything on xAI or grok.com.

You will:

1. Download the program and get it ready on their computer.
2. Open the Grok Usage window for them.
3. Walk them, one small step at a time, through copying a sign-in cookie from grok.com and pasting it into that window (not into chat).
4. Check that the window is showing their usage, and tell them how to open it again later.
5. Optionally set a quiet background updater so the numbers stay fresh. Do this yourself; they do not need to help.

A Management API key is optional. Do not ask for one during first setup. The cookie is enough to get the window working.

---

## Rules

- Never ask them to open a terminal or run a command.
- Never ask them to paste a cookie, a key, or a team id into this chat.
- Never print, log, or commit secrets. If a tool might echo a secret, do not use that path.
- If you write a config or env file, put it only on their machine, keep it private, and never put the cookie or a key in chat or in a shared folder.
- If something fails, fix it yourself or explain the problem in plain language. Do not hand them a command to try.
- If the GitHub repository is still private, pause and tell them you cannot download it yet, instead of asking them to clone it by hand.

---

## 1. Get the program ready (do this yourself)

Download or copy the project from `https://github.com/Zaaphod/grok-usage` onto their computer, in a normal folder they can keep (for example a `Grok Usage` folder in their user profile or Documents). Do not put secrets in that folder in a way that would be easy to share later.

Then, still yourself:

- Make sure Python 3.10 or newer is installed (3.9 is enough for the collector only). If it is missing, install it for them, including `tcl/tk` on macOS or Linux so the window can open.
- Install the Python packages listed in `requirements.txt` (`requests` and `matplotlib`; Pillow is optional and makes the window icon look nicer).
- Copy `config.example.json` to `config.json` next to `grok_usage.py`. Leave secrets out of it. Fill in only non-secret paths if you already know them (for example a snapshot folder). You can set `xai_team_id` later if they ever add a Management key; skip it for now.
- Start the app so a window appears on their screen:
  - Windows: launch with `pythonw` so no extra console window stays open.
  - macOS or Linux: launch with `python3`.
- On Windows, a Start menu shortcut named **Grok Usage** may appear. That is fine.

If the window cannot open (for example tkinter is missing), fix that yourself, then try again.

When the window is open, tell them:

> I've set up Grok Usage and opened it on your computer. You should see a window titled Grok Usage. Next I'll help you connect it to your grok.com account. You won't need to type any commands. The only thing you'll do is copy a sign-in value from your browser and paste it into that window — not into this chat.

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

## 4. Optional: keep the numbers fresh in the background

Do this yourself after the window is working, unless they ask you not to. Tell them in plain language what you are doing, and do not ask them to help.

> I'll also set this to quietly refresh in the background every few minutes, so the numbers stay up to date. You don't have to do anything for that.

On their computer (or on a small always-on machine they already have, if that is clearly a better place):

- Copy `collector.env.example` to a private env file that is **not** in a shared or easily published folder. Lock down the file permissions (on Windows, keep it in their user profile; on macOS or Linux, mode 600).
- Put the cookie into that file using the collector's `--update-cookie` option, reading the value from stdin. Never print it. Only do this if you already have a safe local way to pass the value; otherwise let the collector wait until the viewer has a stored cookie you can transfer safely, or skip the collector and let the window fetch live on its own.
- Do not put a Management key in unless they later choose to add one.
- Schedule a hidden run about every five minutes (Task Scheduler on Windows, cron or a systemd timer on macOS/Linux, or the NAS/TrueNAS job tools if you are using a NAS). Keep the window hidden. Pass `--once --config` with the private env file.
- Point the viewer's `snapshot_dir` at the folder where the collector publishes `usage.sqlite` and the status file, if you are using a collector.

If setting up a collector would require them to do extra work (new machines, new accounts, routers, or SSH keys they do not already have), skip it and leave the window fetching live data itself. Tell them the window is ready, and that you can add a background updater later if they want.

---

## 5. Optional Management key (skip unless they ask)

Do not bring this up during first setup. If they later want extra daily totals from the xAI Management API, walk them to [console.x.ai](https://console.x.ai/), help them create a key, and have them enter it **in the Grok Usage window or a local prompt on their computer**, never in chat. You may also store it in a private user setting (`XAI_MANAGEMENT_KEY`) or, on macOS/Linux, a mode-600 file in the app's state folder. Never put the key in `config.json` if that file might be shared.

---

## 6. If they want it removed

Do the removal yourself. Then tell them, in plain language, that it is gone.

- Stop and remove any scheduled background updater you created.
- Delete the collector env file and the live database or log folder you created (this also removes the collector's stored cookie or key).
- Remove any published snapshot folder, or leave it if they still want the history.
- For the window: remove the Start menu shortcut if you created one (`Grok Usage.lnk`). If they want a full wipe, also remove the state folder (`%LOCALAPPDATA%\GrokUsage` or `~/.local/share/grok-usage`) and the settings folder (`%APPDATA%\Grok Usage` or `~/.config/grok-usage`). That removes the local cookie, any saved key, usage history, and window size.
- Unset `XAI_MANAGEMENT_KEY` and `GROK_USAGE_TEAM_ID` if you set them.
- Uninstall Python packages only if you installed them solely for this project.
- You can then delete the folder you downloaded the program into.

Nothing here requires a restart of their computer.

---

## Notes for you (do not read this aloud)

These are the technical details you may need. Keep them out of messages to the person.

**Requirements.** Viewer: Python 3.10+, `requests`, `matplotlib`, `tkinter`. Collector: Python 3.9+ and `requests` only. See `README.md` for Windows-only conveniences (DPAPI cookie storage, Start menu shortcut, taskbar id, toasts). On macOS/Linux the cookie and optional key are mode-600 files under the state directory.

**Config and secrets.** Paths, team id, SSH host, and the optional notify hook come from `config.json` and/or environment variables. `GROK_USAGE_CONFIG` can point at the config file. The cookie lives in the user state directory, not in git. On Windows it is DPAPI-encrypted; elsewhere it is a mode-600 file. `--update-cookie` and `--update-key` on the collector read from stdin and never print the value.

**Launch.** `pythonw grok_usage.py` on Windows; `python3 grok_usage.py` elsewhere. `--no-gui` writes charts and `dashboard.html` under `output/` without a window. `--settings-file` and `--config` are available if you need them.

**Collector flags.** `--once --config /path/to/collector.env`. Status files: `ok`, `auth`, `backoff`. Auth failures after `FAIL_THRESHOLD` should surface in the app as an expired cookie, which you resolve by walking them through section 2 again.

**Verification you can run yourself.** First collector run, or the viewer after a cookie paste, should show weekly totals. If SSH control is configured, **Run now** should update the status line and **Update cookie** should report success without showing the cookie.

**Safety.** This repository must not contain cookies, keys, tokens, IPs, hostnames, or personal paths. If you ever need to copy a secret, do it through a local prompt, a local form, or stdin — never through chat.
