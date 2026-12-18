#!/usr/bin/env python3
"""Desktop Grok usage dashboard.

The window is the visible GUI. Matplotlib stays on the Agg backend even in
the GUI (charts are drawn as PNGs); Tk never shares a backend with the worker
thread. Crash traces go to the per-user state directory log (see README).

Shows Grok usage as well as it can be shown without spending any Grok usage.
It only reads data; it never changes anything on xAI or grok.com.

Sources, in order:
  1. Live grok.com (stored session): GET usage-status for the weekly limit
     (usedCents/budgetCents shown as dollars: cents / 100) and POST
     query-daily-usage for current daily tokens and contractedCost (dollars
     as returned) by product, including grok-bot and cursor. POST requires
     Origin https://grok.com. The session is stored under the per-user state
     directory and is never printed or logged. On Windows the cookie is
     encrypted with DPAPI; on other systems it is written as a user-only
     (mode 600) file.
     GET query-billing-items supplies per-event timestamps for exact
     reset-to-reset week bars (pageSize 500 max; pagination.nextCursor).
     If it is missing, expired, or grok.com blocks the request, a red banner
     tells you to re-paste it (--setup-live or Paste cookie). CSV is then
     used as a fallback. No store scraping and no attempt to get past a block.
     A permanent SQLite store in the per-user state directory keeps events,
     daily points, weekly snapshots, and Management API days (no secrets).
     The preferred live copy is a snapshot published by the collector; the
     snapshot directory is set in the app config file (no secrets). The
     window copies that file locally and opens the copy so a network share
     is not locked. Refresh (and the collector) only fetch events newer than
     the newest stored row, with a short overlap, then dedupe by id. A
     single event that still lacks a cached-token split does not retrigger a
     full-window refetch.
  2. xAI Management API - daily tokens and usd for grok-build, grok-chat, api.
     Key: env var XAI_MANAGEMENT_KEY (or the app config / a user env). Asked
     once if missing (visible paste). Never printed, logged, or written to a
     world-readable file. Team id: env var GROK_USAGE_TEAM_ID or the app config.
  3. grok.com export CSV fallback when live daily data is not available:
     newest personal-unified-usage-*.csv in configured search directories
     (Downloads by default).

Also writes dashboard.html, PNG charts and CSVs under output/. The GUI
does not open a browser.

Window position and size, maximized state, the monitor, scroll position, and
table column widths are saved (debounced) on move, resize, and close to a
per-user settings.json and restored on open. If the saved position is no
longer on-screen, the window opens on the primary monitor. No secrets are
written there.

A Collector panel (and Collector menu) shows whether the remote collector is
scheduled, the last successful fetch time, and the last error, when a
snapshot directory and optional SSH host are configured. Start / Stop run
configured remote commands over SSH; Run now kicks off one collector pass;
Update cookie pastes a new session and pushes it to the collector config
over SSH without ever logging or printing it. Repeated collector failures
or a 401/expired cookie can invoke an optional notify command and, on
Windows, a non-focus-stealing toast, with the wording "cookie expired -
open Grok Usage > Update cookie". Successful collector runs stay silent.

An optional notify command (config notify_command or env
GROK_USAGE_NOTIFY_COMMAND) is run after the first GUI load, on a fatal
crash, and at the end of a --no-gui run — not on Refresh. Placeholders:
{status}, {message}, {job}. If it is unset, the app only logs the result.

Per-bot split is NOT available outside the Grok Bot app.
"""

from __future__ import annotations

import argparse
import base64
import csv
import ctypes
import faulthandler
import html
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from ctypes import wintypes
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib

# Always Agg. TkAgg is process-wide and not thread-safe: a morning catch-up
# crashed in tcl86t.dll (0x80000003) while the worker was in GC and the UI
# was in mainloop. GUI charts are rendered to PNG and shown in a Tk Label.
matplotlib.use("Agg")

import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.lines import Line2D  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402
import requests  # noqa: E402
import tkinter as tk
from tkinter import ttk


def set_current_process_app_id(app_id: str | None = None) -> None:
    """Tag this process so the Windows taskbar uses the Grok Usage icon, not pythonw."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id or APP_USER_MODEL_ID))
    except Exception:
        pass


def _platform_state_dir() -> Path:
    override = os.environ.get("GROK_USAGE_STATE_DIR")
    if override:
        return Path(os.path.expandvars(os.path.expanduser(override)))
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "GrokUsage"
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / "grok-usage"


def _platform_settings_dir() -> Path:
    override = os.environ.get("GROK_USAGE_SETTINGS_DIR")
    if override:
        return Path(os.path.expandvars(os.path.expanduser(override)))
    if os.name == "nt":
        return Path(os.environ.get("APPDATA") or (Path.home() / "AppData" / "Roaming")) / "Grok Usage"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "grok-usage"


def _looks_like_placeholder(val: str) -> bool:
    v = (val or "").strip()
    if not v:
        return True
    low = v.lower()
    return low in {"your_team_id", "changeme", "todo", "example"} or (v.startswith("<") and v.endswith(">"))


def _expand_path(val: str | Path | None) -> Path:
    if val is None or str(val).strip() == "":
        return Path()
    return Path(os.path.expandvars(os.path.expanduser(str(val))))


JOB = "grok-usage"
NOTIFY_COMMAND = ""
NOTIFY_JOB = JOB
TEAM_ID = ""
MGMT = "https://management-api.x.ai"
URL_STATUS = "https://grok.com/dashboard/api/dashboard/v2/usage-status"
URL_DAILY = "https://grok.com/dashboard/api/dashboard/v2/query-daily-usage"
ENV_NAME = "XAI_MANAGEMENT_KEY"
TZ_NAME = "America/New_York"
TZ = ZoneInfo(TZ_NAME)
# When packaged with PyInstaller, __file__ points into a temp extraction
# folder; the real home of the app is the folder holding the .exe.
SCRIPT_DIR = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(os.path.abspath(__file__)).parent
)
OUT_DIR = SCRIPT_DIR / "output"
STATE_DIR = _platform_state_dir()
CONFIG = STATE_DIR / "config.json"  # runtime state (last reset, etc.); no secrets
COOKIE_FILE = STATE_DIR / "live_cookie.bin"
LOG_FILE = STATE_DIR / "grok_usage.log"
CRASH_LOG = STATE_DIR / "grok-usage.log"  # tracebacks and native faults; no secrets
API_CACHE_FILE = STATE_DIR / "api_daily_cache.json"  # legacy; Management API days now live in the SQLite store
STORE_PATH = STATE_DIR / "usage.sqlite"  # permanent local history; no secrets
# Snapshot / collector paths are empty until the app config or env sets them.
NAS_STORE_DIR = Path()
NAS_SNAPSHOT = Path()
NAS_STATUS = Path()
NAS_ALERT = Path()
NAS_ALERT_ACK = Path()
NAS_CRON_STATE = Path()
NAS_CACHE_DB = STATE_DIR / "usage-from-collector.sqlite"
COLLECTOR_REMOTE = ""
COLLECTOR_CONFIG_REMOTE = ""
COLLECTOR_SSH_HOST = ""
COLLECTOR_SSH_KEY = Path()
COLLECTOR_REMOTE_PYTHON = "python3"
COLLECTOR_START_COMMAND = ""
COLLECTOR_STOP_COMMAND = ""
COLLECTOR_STATUS_COMMAND = ""
CSV_SEARCH_DIRS: list[Path] = []
COOKIE_EXPIRED_UI = "cookie expired - open Grok Usage > Update cookie"
SNAPSHOT_FRESH_SEC = 20 * 60

ICON_NAME = "grok-usage.ico"
APP_USER_MODEL_ID = "GrokUsage.App"
PROGRAM_FILES_ICON_DIR = Path()


def _refresh_derived_paths() -> None:
    """Recompute paths that follow STATE_DIR or the snapshot directory."""
    global CONFIG, COOKIE_FILE, LOG_FILE, CRASH_LOG, API_CACHE_FILE, STORE_PATH
    global NAS_SNAPSHOT, NAS_STATUS, NAS_ALERT, NAS_ALERT_ACK, NAS_CRON_STATE, NAS_CACHE_DB
    CONFIG = STATE_DIR / "config.json"
    COOKIE_FILE = STATE_DIR / "live_cookie.bin"
    LOG_FILE = STATE_DIR / "grok_usage.log"
    CRASH_LOG = STATE_DIR / "grok-usage.log"
    API_CACHE_FILE = STATE_DIR / "api_daily_cache.json"
    STORE_PATH = STATE_DIR / "usage.sqlite"
    NAS_CACHE_DB = STATE_DIR / "usage-from-collector.sqlite"
    if NAS_STORE_DIR and str(NAS_STORE_DIR):
        NAS_SNAPSHOT = NAS_STORE_DIR / "usage.sqlite"
        NAS_STATUS = NAS_STORE_DIR / "collector-status.json"
        NAS_ALERT = NAS_STORE_DIR / "collector-alert.json"
        NAS_ALERT_ACK = NAS_STORE_DIR / "collector-alert-ack.json"
        NAS_CRON_STATE = NAS_STORE_DIR / "collector-cron.json"
    else:
        NAS_SNAPSHOT = Path()
        NAS_STATUS = Path()
        NAS_ALERT = Path()
        NAS_ALERT_ACK = Path()
        NAS_CRON_STATE = Path()


def load_app_config_file(path: Path | None = None) -> dict:
    """Load the optional app config (paths, team id, notify hook, collector SSH).

    Search order: explicit path, GROK_USAGE_CONFIG, config.json next to the
    script, then config.json in the per-user settings directory. Environment
    variables override file values. Never commits secrets; keep the real file
    out of git (see config.example.json).
    """
    candidates: list[Path] = []
    if path:
        candidates.append(Path(path))
    envp = os.environ.get("GROK_USAGE_CONFIG")
    if envp:
        candidates.append(Path(os.path.expandvars(os.path.expanduser(envp))))
    candidates.append(SCRIPT_DIR / "config.json")
    candidates.append(_platform_settings_dir() / "config.json")
    seen: set[Path] = set()
    for p in candidates:
        try:
            p = p.resolve()
        except OSError:
            pass
        if p in seen:
            continue
        seen.add(p)
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            continue
    return {}


def apply_app_config(path: Path | None = None) -> None:
    """Apply app config and environment overrides to module-level settings."""
    global TEAM_ID, TZ_NAME, TZ, STATE_DIR, SETTINGS_DIR, SETTINGS_FILE, OUT_DIR
    global NAS_STORE_DIR, COLLECTOR_REMOTE, COLLECTOR_CONFIG_REMOTE
    global COLLECTOR_SSH_HOST, COLLECTOR_SSH_KEY, COLLECTOR_REMOTE_PYTHON
    global COLLECTOR_START_COMMAND, COLLECTOR_STOP_COMMAND, COLLECTOR_STATUS_COMMAND
    global CSV_SEARCH_DIRS, NOTIFY_COMMAND, NOTIFY_JOB, APP_USER_MODEL_ID
    global PROGRAM_FILES_ICON_DIR, SNAPSHOT_FRESH_SEC

    cfg = load_app_config_file(path)
    coll = cfg.get("collector") if isinstance(cfg.get("collector"), dict) else {}

    team = os.environ.get("GROK_USAGE_TEAM_ID") or cfg.get("xai_team_id") or ""
    TEAM_ID = "" if _looks_like_placeholder(str(team)) else str(team).strip()

    tz = (os.environ.get("GROK_USAGE_TZ") or cfg.get("timezone") or TZ_NAME or "America/New_York").strip()
    try:
        TZ = ZoneInfo(tz)
        TZ_NAME = tz
    except Exception:
        TZ_NAME = "America/New_York"
        TZ = ZoneInfo(TZ_NAME)

    state = os.environ.get("GROK_USAGE_STATE_DIR") or cfg.get("state_dir")
    if state:
        STATE_DIR = _expand_path(state)
    settings = os.environ.get("GROK_USAGE_SETTINGS_DIR") or cfg.get("settings_dir")
    if settings:
        SETTINGS_DIR = _expand_path(settings)
        SETTINGS_FILE = SETTINGS_DIR / "settings.json"

    out = os.environ.get("GROK_USAGE_OUT_DIR") or cfg.get("output_dir")
    if out:
        OUT_DIR = _expand_path(out)

    snap = os.environ.get("GROK_USAGE_SNAPSHOT_DIR") or cfg.get("snapshot_dir") or ""
    NAS_STORE_DIR = _expand_path(snap) if str(snap).strip() else Path()
    _refresh_derived_paths()

    CSV_SEARCH_DIRS = []
    for item in cfg.get("csv_search_dirs") or []:
        p = _expand_path(item)
        if p:
            CSV_SEARCH_DIRS.append(p)

    NOTIFY_COMMAND = (os.environ.get("GROK_USAGE_NOTIFY_COMMAND") or cfg.get("notify_command") or "").strip()
    NOTIFY_JOB = (os.environ.get("GROK_USAGE_NOTIFY_JOB") or cfg.get("notify_job") or JOB).strip() or JOB

    COLLECTOR_SSH_HOST = (os.environ.get("GROK_USAGE_SSH_HOST") or coll.get("ssh_host") or "").strip()
    key = os.environ.get("GROK_USAGE_SSH_KEY") or coll.get("ssh_key") or ""
    COLLECTOR_SSH_KEY = _expand_path(key) if str(key).strip() else Path()
    COLLECTOR_REMOTE = (os.environ.get("GROK_USAGE_REMOTE_SCRIPT") or coll.get("remote_script") or "").strip()
    COLLECTOR_CONFIG_REMOTE = (os.environ.get("GROK_USAGE_REMOTE_CONFIG") or coll.get("remote_config") or "").strip()
    COLLECTOR_REMOTE_PYTHON = (coll.get("remote_python") or "python3").strip() or "python3"
    COLLECTOR_START_COMMAND = (coll.get("start_command") or "").strip()
    COLLECTOR_STOP_COMMAND = (coll.get("stop_command") or "").strip()
    COLLECTOR_STATUS_COMMAND = (coll.get("status_command") or "").strip()

    icon_dir = cfg.get("icon_dir") or ""
    PROGRAM_FILES_ICON_DIR = _expand_path(icon_dir) if str(icon_dir).strip() else Path()
    app_id = (cfg.get("app_user_model_id") or APP_USER_MODEL_ID).strip()
    if app_id:
        APP_USER_MODEL_ID = app_id

    try:
        if cfg.get("snapshot_fresh_sec") is not None:
            SNAPSHOT_FRESH_SEC = int(cfg.get("snapshot_fresh_sec"))
    except (TypeError, ValueError):
        pass


# SETTINGS_DIR is referenced by apply_app_config; give it a default first.
SETTINGS_DIR = _platform_settings_dir()
SETTINGS_FILE = SETTINGS_DIR / "settings.json"

apply_app_config()
if os.name == "nt" and "--no-gui" not in sys.argv:
    set_current_process_app_id()

EVENTS_URL = "https://grok.com/dashboard/api/dashboard/v2/query-billing-items"
EVENTS_PAGE_SIZE = 500  # grok.com allows 1..500
EVENTS_OVERLAP = timedelta(minutes=5)
# Last known weekly reset (Mon Nov 30 2026 8:39 PM ET); rolled forward 7 days at a time.
DEFAULT_RESET_UTC = ""  # optional fallback; live usage-status resetsAt is preferred
API_PRODUCT_MAP = {"api": "grok-api"}  # name used by the Management API -> name used by the CSV
API_TOKEN_TYPES = {
    "Prompt text tokens", "Cached prompt text tokens",
    "Completion text tokens", "Reasoning text tokens",
}
CSV_UNIT_ALIASES = {  # CSV usage-JSON keys -> one name
    "prompt-text-tokens": "prompt", "prompt text tokens": "prompt",
    "cached-prompt-text-tokens": "cached_prompt", "cached prompt text tokens": "cached_prompt",
    "completion-text-tokens": "completion", "completion text tokens": "completion",
    "reasoning-text-tokens": "reasoning", "reasoning text tokens": "reasoning",
    "cache-write-text-tokens": "cache_write", "cache write text tokens": "cache_write",
}
COLORS = {
    "grok-build": "#4ea1ff",
    "grok-bot": "#f07178",
    "cursor": "#c792ea",
    "grok-chat": "#c3e88d",
    "grok-api": "#ffcb6b",
}
BG = "#1b1d21"
BG_PANEL = "#252830"
FG = "#e8eaed"
FG_DIM = "#9aa0a6"
BANNER_BG = "#5a1d1d"
BANNER_FG = "#ffd6d6"
ACCENT = "#4ea1ff"
GRID = "#3c4048"
# Collector panel: one font for the label, status text, badge and its buttons.
COLL_FONT = ("Segoe UI", 10)
COLL_FONT_BOLD = ("Segoe UI", 10, "bold")
COLL_GREEN = "#3fb950"   # running, recent success
COLL_AMBER = "#f0b429"   # starting / stopping (command in flight)
COLL_WARN = "#ff8c42"    # running, but last run failed or no success lately
COLL_RED = "#f85149"     # stopped (scheduled off)
COLL_GREY = "#8b949e"    # unknown (store not reachable / no cron state)
COLL_START_BG = "#2b7a3d"  # Start highlighted when the collector is stopped
# 2026-12-18: big red "COOKIE EXPIRED" alert (same font as the big "% used" headline) and red Update cookie button.
COOKIE_ALERT_RED = "#ff2a2a"
COOKIE_ALERT_BTN_BG = "#e10600"
COOKIE_ALERT_TEXT = "COOKIE EXPIRED \u2014 click Update cookie"
COLL_STALE_S = 15 * 60   # no success in this long while scheduled = stale
COLL_START_GRACE_S = 7 * 60  # after Start, wait this long before calling it stale
# Daily target (adjusted pace: what is left of the week spread over the days left).
TARGET_BLUE = "#8fd3ff"  # light blue: today's goal text and the marker on the weekly bar
TARGET_OK = "#3fb950"    # current usage at or under today's goal
TARGET_AMBER = "#f0b429"  # over by up to TARGET_RED_OVER points
TARGET_RED = "#f85149"   # over by more than that
TARGET_RED_OVER = 5.0
CREATE_NO_WINDOW = 0x08000000


# ----------------------------------------------------------------- helpers
def log(msg: str = "") -> None:
    try:
        print(msg, flush=True)
    except Exception:
        pass
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as f:
            f.write(msg + "\n")
    except Exception:
        pass


def fmt_int(n: float) -> str:
    return f"{int(round(n)):,}"


def fmt_dollars(n: float) -> str:
    return f"${n:,.2f}"


def fmt_tokens(n: float) -> str:
    """Compact token counts for the summary, e.g. 6.9B or 412M."""
    try:
        n = float(n or 0)
    except (TypeError, ValueError):
        n = 0.0
    sign = "-" if n < 0 else ""
    n = abs(n)
    if n >= 1_000_000_000:
        s = f"{n / 1_000_000_000:.1f}B"
    elif n >= 100_000_000:
        s = f"{n / 1_000_000:.0f}M"
    elif n >= 1_000_000:
        s = f"{n / 1_000_000:.1f}M"
    elif n >= 1_000:
        s = f"{n / 1_000:.1f}K"
    else:
        return f"{sign}{int(round(n))}"
    if s.endswith(".0B") or s.endswith(".0M") or s.endswith(".0K"):
        s = s[:-3] + s[-1]
    return sign + s


def cents_to_dollars(cents: float) -> float:
    """usage-status usedCents/budgetCents/cents are integer cents; dollars = cents / 100."""
    return float(cents) / 100.0


def apply_dark_rc() -> None:
    plt.rcParams.update({
        "figure.facecolor": BG,
        "axes.facecolor": BG_PANEL,
        "savefig.facecolor": BG,
        "axes.edgecolor": GRID,
        "axes.labelcolor": FG,
        "axes.titlecolor": FG,
        "text.color": FG,
        "xtick.color": FG_DIM,
        "ytick.color": FG_DIM,
        "grid.color": GRID,
        "legend.facecolor": BG_PANEL,
        "legend.edgecolor": GRID,
        "legend.labelcolor": FG,
    })


def et(dt: datetime) -> str:
    return dt.astimezone(TZ).strftime("%b %d, %Y %I:%M %p ET").replace(" 0", " ")


def et_short(dt: datetime) -> str:
    """Month, day, time ET; no year. Used next to the Refresh button."""
    return dt.astimezone(TZ).strftime("%b %d, %I:%M %p ET").replace(" 0", " ")


def last_refreshed_label(when: datetime, now: datetime | None = None) -> str:
    """Relative age plus timestamp, e.g. 'Last refreshed 12 minutes ago (Nov 28, 9:13 PM ET)'."""
    if when is None:
        return "Last refreshed —"
    if now is None:
        now = datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    seconds = int((now - when).total_seconds())
    if seconds < 0:
        seconds = 0
    if seconds < 60:
        age = "just now"
    elif seconds < 3600:
        n = seconds // 60
        age = "1 minute ago" if n == 1 else f"{n} minutes ago"
    elif seconds < 86400:
        n = seconds // 3600
        age = "1 hour ago" if n == 1 else f"{n} hours ago"
    else:
        n = seconds // 86400
        age = "1 day ago" if n == 1 else f"{n} days ago"
    return f"Last refreshed {age} ({et_short(when)})"


def sanitize_log_text(text: str) -> str:
    """Strip cookie, Authorization, and key-like values from text before any log write."""
    if not text:
        return text
    text = re.sub(r"(?i)(cookie|authorization|bearer|xai_management_key)\s*[:=]\s*\S+", r"\1=[redacted]", text)
    text = re.sub(r"(?i)\b(xai-[A-Za-z0-9_-]{8,})", "[redacted-key]", text)
    text = re.sub(r"(?i)\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", "[redacted-token]", text)
    return text


_fault_fp = None


def crash_log(msg: str, exc: BaseException | None = None) -> None:
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(TZ).strftime("%Y-%m-%d %I:%M:%S %p ET").replace(" 0", " ")
        parts = [f"{stamp} {sanitize_log_text(msg)}"]
        if exc is not None:
            parts.append(sanitize_log_text("".join(traceback.format_exception(type(exc), exc, exc.__traceback__))))
        with CRASH_LOG.open("a", encoding="utf-8") as f:
            f.write("\n".join(parts) + "\n")
    except Exception:
        pass


def install_crash_handlers() -> None:
    """Write unexpected tracebacks to grok-usage.log. Never logs cookie or key values."""
    global _fault_fp
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        return

    def hook(exc_type, exc, tb):
        crash_log(f"Unhandled {getattr(exc_type, '__name__', exc_type)}", exc)
        if exc_type not in (SystemExit, KeyboardInterrupt):
            notify_fatal_crash(getattr(exc_type, "__name__", "error"))

    sys.excepthook = hook

    def thread_hook(args):
        name = args.thread.name if getattr(args, "thread", None) else "?"
        crash_log(f"Thread {name} crashed: {getattr(args.exc_type, '__name__', args.exc_type)}", args.exc_value)

    threading.excepthook = thread_hook
    try:
        if _fault_fp is None:
            _fault_fp = open(CRASH_LOG, "a", encoding="utf-8")
            faulthandler.enable(file=_fault_fp, all_threads=True)
    except Exception:
        pass


install_crash_handlers()


NO_PROMPT = False


def interactive() -> bool:
    return (not NO_PROMPT) and sys.stdin is not None and sys.stdin.isatty()


def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


# ------------------------------------------- per-user UI settings (no secrets)
# Window position, size, and other UI settings are remembered here. This file
# is per user and is not the cookie or app-config store. No secrets.
if "SETTINGS_FILE" not in globals() or SETTINGS_FILE is None:
    SETTINGS_DIR = _platform_settings_dir()
SETTINGS_FILE = SETTINGS_DIR / "settings.json"
SETTINGS_DEBOUNCE_MS = 500
WINDOW_DEFAULT_W, WINDOW_DEFAULT_H = 1220, 940
WINDOW_MIN_W, WINDOW_MIN_H = 1000, 720
MODEL_TREE_DEFAULTS = (("model", 280), ("product", 90), ("tokens", 110), ("share", 180), ("cost", 100))
PRODUCT_TREE_DEFAULTS = (("product", 160), ("tokens", 160), ("share", 110), ("dollars", 160), ("budget", 180))


def load_ui_settings(path: Path | None = None) -> dict:
    """Load the per-user UI settings JSON. Never stores secrets; returns {} if missing or bad."""
    target = Path(path) if path else SETTINGS_FILE
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_ui_settings(data: dict, path: Path | None = None) -> Path:
    """Atomically write UI settings. path is for tests; the app uses SETTINGS_FILE."""
    target = Path(path) if path else SETTINGS_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    tmp.replace(target)
    return target


def _default_monitor() -> dict:
    return {"left": 0, "top": 0, "right": 1920, "bottom": 1080, "primary": True}


def list_monitors() -> list[dict]:
    """Work-area rectangles for each display. Falls back to a single default monitor."""
    if os.name != "nt":
        return [_default_monitor()]
    try:
        user32 = ctypes.windll.user32
        found: list[dict] = []

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", RECT),
                        ("rcWork", RECT), ("dwFlags", ctypes.c_ulong)]

        def _enum(hmon, hdc, lprect, lparam):
            info = MONITORINFO()
            info.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
                r = info.rcWork
                found.append({
                    "left": int(r.left), "top": int(r.top),
                    "right": int(r.right), "bottom": int(r.bottom),
                    "primary": bool(info.dwFlags & 1),
                })
            return 1

        proc = ctypes.WINFUNCTYPE(
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(RECT), ctypes.c_void_p,
        )(_enum)
        user32.EnumDisplayMonitors(None, None, proc, 0)
        return found or [_default_monitor()]
    except Exception:
        return [_default_monitor()]


def primary_monitor(monitors: list[dict] | None = None) -> dict:
    mons = monitors if monitors is not None else list_monitors()
    for m in mons:
        if m.get("primary"):
            return m
    return mons[0] if mons else _default_monitor()


def _monitor_contains_point(m: dict, x: int, y: int) -> bool:
    return m["left"] <= x < m["right"] and m["top"] <= y < m["bottom"]


def monitor_for_window(x: int, y: int, w: int, h: int, monitors: list[dict]) -> dict | None:
    """The monitor that contains the title-bar mid-point, else the one with the most overlap."""
    if not monitors:
        return None
    cx, cy = x + max(w, 1) // 2, y + 16
    for m in monitors:
        if _monitor_contains_point(m, cx, cy):
            return m
    best, area = None, 0
    for m in monitors:
        ix = max(x, m["left"])
        iy = max(y, m["top"])
        iw = min(x + w, m["right"]) - ix
        ih = min(y + h, m["bottom"]) - iy
        a = max(0, iw) * max(0, ih)
        if a > area:
            best, area = m, a
    return best if area > 0 else None


def window_is_on_screen(x: int, y: int, w: int, h: int, monitors: list[dict]) -> bool:
    """True if enough of the window (title bar / a usable corner) is on a current monitor."""
    m = monitor_for_window(x, y, w, h, monitors)
    if not m:
        return False
    ix = max(x, m["left"])
    iy = max(y, m["top"])
    iw = min(x + w, m["right"]) - ix
    ih = min(y + h, m["bottom"]) - iy
    return iw >= min(200, max(w // 3, 80)) and ih >= 80


def _clamp_size(w, h, monitor: dict) -> tuple[int, int]:
    mw = max(int(monitor["right"] - monitor["left"]), WINDOW_MIN_W)
    mh = max(int(monitor["bottom"] - monitor["top"]), WINDOW_MIN_H)
    try:
        w = int(w)
        h = int(h)
    except (TypeError, ValueError):
        w, h = WINDOW_DEFAULT_W, WINDOW_DEFAULT_H
    w = min(max(w, WINDOW_MIN_W), mw)
    h = min(max(h, WINDOW_MIN_H), mh)
    return w, h


def place_on_monitor(w, h, monitor: dict) -> tuple[int, int, int, int]:
    """Place the (clamped) size on the monitor's work area, slightly toward the top."""
    w, h = _clamp_size(w, h, monitor)
    mw = int(monitor["right"] - monitor["left"])
    mh = int(monitor["bottom"] - monitor["top"])
    x = int(monitor["left"]) + max(0, (mw - w) // 2)
    y = int(monitor["top"]) + max(0, min(40, mh - h))
    return x, y, w, h


def resolve_window_geometry(saved: dict | None, monitors: list[dict] | None = None) -> dict:
    """Return a window rect that is on a current monitor.

    If the saved position is still on-screen, keep it (size clamped to that
    monitor). If the saved monitor is gone or the rect is off-screen, fall
    back to the primary monitor, keeping the saved size when it fits.
    """
    monitors = list(monitors) if monitors is not None else list_monitors()
    primary = primary_monitor(monitors)
    saved = saved or {}
    try:
        x, y = int(saved.get("x")), int(saved.get("y"))
        w, h = int(saved.get("width") or WINDOW_DEFAULT_W), int(saved.get("height") or WINDOW_DEFAULT_H)
        have_pos = True
    except (TypeError, ValueError):
        x = y = 0
        w, h = WINDOW_DEFAULT_W, WINDOW_DEFAULT_H
        have_pos = False
    zoomed = bool(saved.get("zoomed"))
    if have_pos and window_is_on_screen(x, y, w, h, monitors):
        mon = monitor_for_window(x, y, w, h, monitors) or primary
        w, h = _clamp_size(w, h, mon)
        x = min(max(x, mon["left"]), mon["right"] - w)
        y = min(max(y, mon["top"]), mon["bottom"] - h)
        return {"x": x, "y": y, "width": w, "height": h, "zoomed": zoomed, "fallback": False}
    x, y, w, h = place_on_monitor(w, h, primary)
    return {"x": x, "y": y, "width": w, "height": h, "zoomed": False, "fallback": True}


def clamp_column_width(width, default: int) -> int:
    try:
        n = int(width)
    except (TypeError, ValueError):
        return default
    return min(max(n, 40), 2000)



def _toplevel_hwnd(win) -> int:
    user32 = ctypes.windll.user32
    return int(user32.GetAncestor(int(win.winfo_id()), 2) or int(win.winfo_id()))


def _window_frame_chrome(win) -> tuple[int, int]:
    """Outer frame minus client area (title bar and borders). Zero if not yet measurable."""
    if os.name != "nt":
        return 0, 0
    try:
        hwnd = _toplevel_hwnd(win)
        wr = wintypes.RECT()
        cr = wintypes.RECT()
        if not ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(wr)):
            return 0, 0
        if not ctypes.windll.user32.GetClientRect(hwnd, ctypes.byref(cr)):
            return 0, 0
        return (
            max(0, int(wr.right - wr.left) - int(cr.right - cr.left)),
            max(0, int(wr.bottom - wr.top) - int(cr.bottom - cr.top)),
        )
    except Exception:
        return 0, 0


def _parse_wm_geometry(geom: str) -> tuple[int, int, int, int] | None:
    """Parse Tk's wm geometry string 'WxH+X+Y' (client size, not winfo)."""
    m = re.match(r"^(\d+)x(\d+)([+-]\d+)([+-]\d+)$", (geom or "").strip())
    if not m:
        return None
    return int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4))


def _placement_normal_rect(win) -> tuple[int, int, int, int, bool] | None:
    """Win32 restored (unmaximized) outer rect plus zoomed flag, or None."""
    if os.name != "nt":
        return None
    try:
        class WINDOWPLACEMENT(ctypes.Structure):
            _fields_ = [
                ("length", ctypes.c_uint), ("flags", ctypes.c_uint), ("showCmd", ctypes.c_uint),
                ("ptMinPosition", wintypes.POINT), ("ptMaxPosition", wintypes.POINT),
                ("rcNormalPosition", wintypes.RECT),
            ]
        wp = WINDOWPLACEMENT()
        wp.length = ctypes.sizeof(WINDOWPLACEMENT)
        hwnd = _toplevel_hwnd(win)
        if not ctypes.windll.user32.GetWindowPlacement(hwnd, ctypes.byref(wp)):
            return None
        r = wp.rcNormalPosition
        zoomed = wp.showCmd == 3 or bool(wp.flags & 2)
        return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top), zoomed
    except Exception:
        return None


def collect_window_geometry(win) -> dict:
    """Save Tk's wm geometry (client width/height and position).

    That is the same coordinate space `geometry()` uses to restore the window,
    including under DPI scaling. winfo_width/height can disagree with that
    string when scaling is not 100%. When the window is maximized, the zoomed
    flag is saved along with the restored (normal) client size.
    """
    out = {
        "x": None, "y": None, "width": WINDOW_DEFAULT_W, "height": WINDOW_DEFAULT_H,
        "zoomed": False, "monitor": None, "coords": "client",
    }
    try:
        win.update_idletasks()
    except Exception:
        pass
    zoomed = False
    try:
        zoomed = str(win.state()) == "zoomed"
    except Exception:
        pass
    placement = _placement_normal_rect(win)
    if placement and placement[4]:
        zoomed = True
    out["zoomed"] = zoomed
    parsed = None
    try:
        parsed = _parse_wm_geometry(win.geometry())
    except Exception:
        parsed = None
    if zoomed and placement:
        x, y, outer_w, outer_h, _ = placement
        cw, ch = _window_frame_chrome(win)
        w, h = max(WINDOW_MIN_W, outer_w - cw), max(WINDOW_MIN_H, outer_h - ch)
        out.update(x=x, y=y, width=w, height=h)
    elif parsed:
        w, h, x, y = parsed
        out.update(x=x, y=y, width=w, height=h)
    else:
        try:
            out["x"], out["y"] = int(win.winfo_x()), int(win.winfo_y())
            out["width"], out["height"] = int(win.winfo_width()), int(win.winfo_height())
        except Exception:
            pass
    if out["x"] is not None:
        mon = monitor_for_window(out["x"], out["y"], out["width"], out["height"], list_monitors())
        if mon:
            out["monitor"] = {k: mon[k] for k in ("left", "top", "right", "bottom")}
    return out


def apply_window_geometry(win, saved: dict | None, monitors: list[dict] | None = None) -> dict:
    """Place the window from saved settings using Tk's wm geometry string.

    Older builds saved the Win32 outer frame size from GetWindowPlacement and
    applied it only with SetWindowPlacement, leaving Tk's geometry at the
    startup default. The next update_idletasks (chart draw) then snapped the
    window back to 1220x940. Always set win.geometry(...) so Tk agrees.
    Legacy files without coords=client are treated as outer frame sizes.
    """
    resolved = resolve_window_geometry(saved, monitors)
    x, y, w, h = resolved["x"], resolved["y"], resolved["width"], resolved["height"]
    zoomed = bool(resolved.get("zoomed"))
    saved = saved or {}
    if os.name == "nt" and saved.get("coords") != "client":
        try:
            win.update_idletasks()
            cw, ch = _window_frame_chrome(win)
            if cw or ch:
                w = max(WINDOW_MIN_W, int(w) - cw)
                h = max(WINDOW_MIN_H, int(h) - ch)
                mon = monitor_for_window(x, y, w, h, monitors if monitors is not None else list_monitors())
                if mon:
                    w, h = _clamp_size(w, h, mon)
        except Exception:
            pass
    try:
        if zoomed:
            try:
                if str(win.state()) == "zoomed":
                    win.state("normal")
            except Exception:
                pass
        # Client size and position, the units Tk's geometry manager honors.
        win.geometry(f"{int(w)}x{int(h)}+{int(x)}+{int(y)}")
        win.update_idletasks()
        if zoomed:
            win.state("zoomed")
    except Exception:
        pass
    resolved["width"], resolved["height"] = int(w), int(h)
    resolved["coords"] = "client"
    return resolved


def self_test_ui_settings() -> tuple[bool, str]:
    """Headless checks. Writes only to a temp file, never the real settings path."""
    import tempfile
    primary = {"left": 0, "top": 0, "right": 1920, "bottom": 1040, "primary": True}
    second = {"left": 1920, "top": 0, "right": 3840, "bottom": 1080, "primary": False}
    both = [primary, second]
    kept = resolve_window_geometry(
        {"x": 2100, "y": 80, "width": 1220, "height": 900, "zoomed": False}, both,
    )
    if kept.get("fallback") or kept["x"] < 1920:
        return False, f"kept-on-second failed: {kept}"
    gone = resolve_window_geometry(
        {"x": 2100, "y": 80, "width": 1220, "height": 900, "zoomed": True}, [primary],
    )
    if not gone.get("fallback") or gone["x"] >= 1920 or gone["zoomed"]:
        return False, f"missing-monitor fallback failed: {gone}"
    off = resolve_window_geometry(
        {"x": -8000, "y": -4000, "width": 1220, "height": 900}, both,
    )
    if not off.get("fallback") or not window_is_on_screen(off["x"], off["y"], off["width"], off["height"], both):
        return False, f"off-screen fallback failed: {off}"
    payload = {
        "window": {"x": 80, "y": 60, "width": 1300, "height": 880, "zoomed": False,
                   "monitor": {k: primary[k] for k in ("left", "top", "right", "bottom")}},
        "scroll": {"y": 0.25},
        "columns": {"model_tree": {"model": 320}, "tree": {"product": 200}},
    }
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "settings.json"
        save_ui_settings(payload, path)
        loaded = load_ui_settings(path)
        if loaded.get("window", {}).get("width") != 1300 or loaded.get("scroll", {}).get("y") != 0.25:
            return False, f"roundtrip failed: {loaded}"
        if path.resolve() == SETTINGS_FILE.resolve():
            return False, "self-test wrote the real settings path"
        bad = Path(td) / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        if load_ui_settings(bad) != {}:
            return False, "corrupt file should return {}"
    if clamp_column_width(12, 160) != 40 or clamp_column_width(99999, 160) != 2000:
        return False, "column clamp failed"
    return True, (
        "ok: off-screen and missing-monitor fall back to the primary display; "
        "an on-screen window on a second monitor is kept; load/save roundtrip works; "
        f"user file is {SETTINGS_FILE}"
    )


def _default_settings_path() -> Path:
    return _platform_settings_dir() / "settings.json"


def self_test_live_window(settings_path: Path) -> tuple[bool, str]:
    """Hidden, off-screen Tk save/restore of client geometry. Never writes the real settings file."""
    import tkinter as tk

    settings_path = Path(settings_path)
    if settings_path.resolve() == _default_settings_path().resolve():
        return False, "refusing to use the real settings path"
    want_w, want_h = 1400, 1000
    # Off-screen so the test window cannot flash on the user's display or steal focus.
    want_x, want_y = -4000, -4000

    def close(a, b, tol=8) -> bool:
        try:
            return abs(int(a) - int(b)) <= tol
        except Exception:
            return False

    def hidden_mapped() -> "tk.Tk":
        root = tk.Tk()
        root.withdraw()
        try:
            root.attributes("-alpha", 0)
        except Exception:
            pass
        root.geometry(f"{WINDOW_DEFAULT_W}x{WINDOW_DEFAULT_H}+{want_x}+{want_y}")
        root.update_idletasks()
        if os.name == "nt":
            try:
                user32 = ctypes.windll.user32
                hwnd = _toplevel_hwnd(root)
                GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x08000000, 0x00000080
                SW_SHOWNOACTIVATE, HWND_BOTTOM = 4, 1
                style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
                user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                user32.SetWindowPos(hwnd, HWND_BOTTOM, want_x, want_y, 0, 0, 0x0001 | 0x0010 | 0x0040)
            except Exception:
                try:
                    root.deiconify()
                except Exception:
                    pass
        else:
            try:
                root.deiconify()
            except Exception:
                pass
        root.update_idletasks()
        root.update()
        return root

    root = hidden_mapped()
    try:
        root.geometry(f"{want_w}x{want_h}+{want_x}+{want_y}")
        root.update_idletasks()
        root.update()
        collected = collect_window_geometry(root)
        if collected.get("coords") != "client":
            return False, f"collect missing coords=client: {collected}"
        save_ui_settings({"window": collected, "scroll": {}, "columns": {}}, settings_path)
        first_geom = root.geometry()
        chrome = _window_frame_chrome(root)
    finally:
        try:
            root.destroy()
        except Exception:
            pass

    loaded = load_ui_settings(settings_path)
    win = loaded.get("window") or {}
    if win.get("coords") != "client":
        return False, f"saved file missing coords=client: {loaded}"
    if not close(win.get("width"), want_w) or not close(win.get("height"), want_h):
        return False, f"saved size mismatch: {win} first geom {first_geom}"

    root = hidden_mapped()
    try:
        # Start at the default size the app uses at init, then restore — and
        # call update_idletasks again, which previously snapped the window back.
        root.geometry(f"{WINDOW_DEFAULT_W}x{WINDOW_DEFAULT_H}+{want_x}+{want_y}")
        root.update_idletasks()
        apply_window_geometry(root, win)
        root.update_idletasks()
        root.update()
        got = collect_window_geometry(root)
        second_geom = root.geometry()
        # Legacy files stored the outer frame size with no coords flag.
        cw, ch = chrome if chrome != (0, 0) else _window_frame_chrome(root)
        legacy = {
            "x": want_x, "y": want_y,
            "width": want_w + cw, "height": want_h + ch,
            "zoomed": False,
        }
        apply_window_geometry(root, legacy)
        root.update_idletasks()
        legacy_got = collect_window_geometry(root)
    finally:
        try:
            root.destroy()
        except Exception:
            pass

    if not close(got.get("width"), want_w) or not close(got.get("height"), want_h):
        return False, (
            f"restore size mismatch after update_idletasks: want {want_w}x{want_h} "
            f"got {got} geom {second_geom}"
        )
    if cw or ch:
        if not close(legacy_got.get("width"), want_w) or not close(legacy_got.get("height"), want_h):
            return False, (
                f"legacy outer conversion failed: chrome {cw}x{ch} "
                f"applied {want_w+cw}x{want_h+ch} got {legacy_got}"
            )
    if settings_path.resolve() == _default_settings_path().resolve():
        return False, "self-test wrote the real settings path"
    return True, (
        f"ok: {want_w}x{want_h} survived save, hidden relaunch, and update_idletasks "
        f"({second_geom}); legacy outer converted using chrome {cw}x{ch}"
    )


# ------------------------------------------------- DPAPI (cookie, this user)
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> _Blob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_protect(data: bytes) -> bytes:
    blob_in, _keep = _blob(data)
    blob_out = _Blob()
    if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(blob_in), "grok-usage", None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def dpapi_unprotect(data: bytes) -> bytes:
    blob_in, _keep = _blob(data)
    blob_out = _Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _persist_secret_file(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value.encode("utf-8"))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def save_cookie(value: str) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        COOKIE_FILE.write_bytes(dpapi_protect(value.encode("utf-8")))
    else:
        _persist_secret_file(COOKIE_FILE, value)
    cfg = load_config()
    cfg.pop("live_skip", None)
    save_config(cfg)


def delete_cookie() -> None:
    try:
        if COOKIE_FILE.exists():
            COOKIE_FILE.unlink()
    except OSError:
        pass


# ------------------------------------------------------------ key handling
def user_env_get(name: str) -> str:
    if os.name == "nt":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                return str(winreg.QueryValueEx(k, name)[0])
        except Exception:
            return ""
    if name == ENV_NAME:
        p = STATE_DIR / "management.key"
        try:
            if p.is_file():
                return p.read_text(encoding="utf-8").strip()
        except OSError:
            return ""
    return ""


def user_env_set(name: str, value: str) -> None:
    os.environ[name] = value
    if os.name == "nt":
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)
        try:  # tell running programs the environment changed (new consoles pick it up)
            ctypes.windll.user32.SendMessageTimeoutW(0xFFFF, 0x001A, 0, "Environment", 0x0002, 5000, ctypes.byref(wintypes.DWORD()))
        except Exception:
            pass
        return
    if name == ENV_NAME:
        _persist_secret_file(STATE_DIR / "management.key", value)


def check_key(key: str) -> tuple[bool, str]:
    try:
        r = requests.get(f"{MGMT}/auth/management-keys/validation",
                         headers={"Authorization": f"Bearer {key}", "Accept": "application/json"}, timeout=30)
    except requests.RequestException as e:
        return False, f"network error ({type(e).__name__})"
    if r.status_code == 200:
        return True, "ok"
    if r.status_code == 401:
        return False, "rejected (HTTP 401) - a regular API key will not work; it must be a Management Key"
    return False, f"HTTP {r.status_code}"


def get_key() -> str | None:
    key = (os.environ.get(ENV_NAME) or user_env_get(ENV_NAME)).strip()
    if key:
        return key
    log(f"{ENV_NAME} is not set on this PC.")
    if not interactive():
        log("Not a console session, so I can't ask for it. Skipping the Management API.")
        return None
    log("Paste your xAI Management Key (console.x.ai > Team settings > Management Keys).")
    log("What you paste is shown. Press Enter alone to skip.")
    key = input("Management key: ").strip()
    if not key:
        log("Skipped. The Management API part will be left out.")
        return None
    ok, why = check_key(key)
    if not ok:
        log(f"That key did not work: {why}. Not saved.")
        return None
    user_env_set(ENV_NAME, key)
    log(f"Key checked and saved as {ENV_NAME} (Windows user environment, or a mode-600 file in the state directory on other systems).")
    return key


# ------------------------------------------------------- HTTP sessions (reused)
_sessions: dict[str, requests.Session] = {}
_sessions_lock = threading.Lock()


def http_session(name: str, headers: dict | None = None) -> requests.Session:
    """Reuse one Session per name so connections stay warm. Not shared across threads."""
    with _sessions_lock:
        sess = _sessions.get(name)
        if sess is None:
            sess = requests.Session()
            _sessions[name] = sess
        if headers:
            sess.headers.update(headers)
        return sess


# ------------------------------------------------------- source 1: mgmt API
def api_post(sess: requests.Session, start: date, end_excl: date, values: list[str], group_by: list[str]) -> dict:
    body = {"analyticsRequest": {
        "timeRange": {"startTime": f"{start.isoformat()} 00:00:00", "endTime": f"{end_excl.isoformat()} 00:00:00", "timezone": TZ_NAME},
        "timeUnit": "TIME_UNIT_DAY",
        "values": [{"name": v, "aggregation": "AGGREGATION_SUM"} for v in values],
        "groupBy": group_by, "filters": []}}
    if not TEAM_ID:
        raise RuntimeError("GROK_USAGE_TEAM_ID is not set (env var or app config xai_team_id)")
    r = sess.post(f"{MGMT}/v1/billing/teams/{TEAM_ID}/usage", json=body, timeout=60)
    r.raise_for_status()
    data = r.json()
    if data.get("limitReached"):
        log("  Warning: API says limitReached; data may be incomplete (try fewer days).")
    return data


def local_day(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(TZ).strftime("%Y-%m-%d")


def series(data: dict):
    for s in data.get("timeSeries") or []:
        group = [str(x) for x in (s.get("group") or s.get("groupLabels") or [])]
        pts = {dp.get("timestamp"): float((dp.get("values") or [0])[0] or 0) for dp in s.get("dataPoints") or []}
        yield group, pts


def _parse_api_units(units: dict) -> dict:
    tokens: dict = defaultdict(float)
    for group, pts in series(units):
        if len(group) < 2 or group[1] not in API_TOKEN_TYPES:
            continue
        prod = API_PRODUCT_MAP.get(group[0], group[0])
        for ts, v in pts.items():
            if v:
                tokens[(local_day(ts), prod)] += v
    return tokens


def _parse_api_usd(usd: dict) -> dict:
    cost: dict = defaultdict(float)
    for group, pts in series(usd):
        prod = API_PRODUCT_MAP.get(group[0] if group else "?", group[0] if group else "?")
        for ts, v in pts.items():
            if v:
                cost[(local_day(ts), prod)] += v
    return cost


def _load_api_cache(days: int, today: date) -> tuple[dict, dict]:
    """Completed days only (strictly before today), from the SQLite store. No keys stored."""
    start = today - timedelta(days=days - 1)
    tokens, cost = {}, {}
    try:
        with open_store() as conn:
            tokens, cost = load_api_days(conn, start, today)
    except Exception:
        tokens, cost = {}, {}
    if tokens or cost:
        return tokens, cost
    # One-time read of the older JSON cache, if the store does not have these days yet.
    try:
        raw = json.loads(API_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}, {}
    for key, val in (raw.get("tokens") or {}).items():
        try:
            day, prod = key.split("|", 1)
            if date.fromisoformat(day) < today:
                tokens[(day, prod)] = float(val)
        except Exception:
            continue
    for key, val in (raw.get("cost") or {}).items():
        try:
            day, prod = key.split("|", 1)
            if date.fromisoformat(day) < today:
                cost[(day, prod)] = float(val)
        except Exception:
            continue
    return tokens, cost


def _save_api_cache(tokens: dict, cost: dict, days: int, today: date) -> None:
    completed_t = {(d, p): v for (d, p), v in tokens.items() if date.fromisoformat(d) < today}
    completed_c = {(d, p): v for (d, p), v in cost.items() if date.fromisoformat(d) < today}
    try:
        with open_store() as conn:
            upsert_api_days(conn, completed_t, completed_c)
            conn.commit()
    except Exception:
        pass


def fetch_api(key: str, days: int):
    """Returns (tokens[(day, product)] , usd[(day, product)], status text).

    Completed days are read from the local cache; only today (partial) and any
    missing earlier days are requested. Two Management API posts run in parallel.
    """
    today = datetime.now(TZ).date()
    start, end_excl = today - timedelta(days=days - 1), today + timedelta(days=1)
    cached_tokens, cached_cost = _load_api_cache(days, today)
    cached_days = {d for (d, _p) in cached_tokens} | {d for (d, _p) in cached_cost}
    needed = []
    cursor = start
    while cursor < end_excl:
        if cursor.isoformat() not in cached_days or cursor >= today:
            needed.append(cursor)
        cursor += timedelta(days=1)
    if needed:
        fetch_start, fetch_end = needed[0], needed[-1] + timedelta(days=1)
    else:
        fetch_start, fetch_end = today, end_excl
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}
    tokens: dict = defaultdict(float, cached_tokens)
    cost: dict = defaultdict(float, cached_cost)
    # Drop cached rows in the refetch window so today's partial figures are replaced.
    for bag in (tokens, cost):
        for k in [k for k in bag if start <= date.fromisoformat(k[0]) and date.fromisoformat(k[0]) >= fetch_start]:
            if date.fromisoformat(k[0]) >= fetch_start:
                bag.pop(k, None)
    sess_units = http_session("mgmt-units", headers)
    sess_usd = http_session("mgmt-usd", headers)
    with ThreadPoolExecutor(max_workers=2) as pool:
        fut_units = pool.submit(api_post, sess_units, fetch_start, fetch_end, ["units"], ["product", "unit_type"])
        fut_usd = pool.submit(api_post, sess_usd, fetch_start, fetch_end, ["usd"], ["product"])
        units = fut_units.result()
        usd = fut_usd.result()
    for k, v in _parse_api_units(units).items():
        tokens[k] += v
    for k, v in _parse_api_usd(usd).items():
        cost[k] += v
    _save_api_cache(tokens, cost, days, today)
    cached_note = ""
    if cached_days:
        cached_note = f"; cached {len(cached_days)} earlier day(s)"
    return tokens, cost, f"ok, {start} to {today} ({TZ_NAME}); today is partial{cached_note}"


# --------------------------------------------------------- source 2: export
def find_export() -> Path | None:
    dirs = [Path.home() / "Downloads"]
    onedrive = os.environ.get("OneDrive")
    if onedrive:
        dirs.append(Path(onedrive) / "Downloads")
    for extra in CSV_SEARCH_DIRS:
        if extra not in dirs:
            dirs.append(extra)
    found: list[Path] = []
    for d in dirs:
        try:
            found += list(d.glob("personal-unified-usage-*.csv"))
        except OSError:
            pass
    return max(found, key=lambda p: p.stat().st_mtime) if found else None


def read_export(path: Path):
    """Returns (tokens[(day, product)], on_demand_usd[(day, product)], first_dt, last_dt, rows, events[(dt, product, tokens)])."""
    tokens: dict = defaultdict(float)
    od: dict = defaultdict(float)
    events = []
    first = last = None
    rows = 0
    with path.open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            try:
                dt = datetime.fromisoformat(r["Event Time"].replace("Z", "+00:00"))
                usage = json.loads(r.get("Usage") or "{}")
            except Exception:
                continue
            rows += 1
            prod = r.get("Product", "?")
            n = 0.0
            for k, v in usage.items():
                if CSV_UNIT_ALIASES.get(k.lower()):
                    try:
                        n += float(v)
                    except ValueError:
                        pass
            day = dt.astimezone(TZ).strftime("%Y-%m-%d")
            tokens[(day, prod)] += n
            if r.get("Usage Type") == "on_demand":
                try:
                    od[(day, prod)] += float(r.get("Pricing Contracted") or 0)
                except ValueError:
                    pass
            events.append((dt, prod, n))
            first = dt if first is None or dt < first else first
            last = dt if last is None or dt > last else last
    return tokens, od, first, last, rows, events


# ------------------------------------------------------ source 3: live (opt)
def get_cookie() -> str | None:
    cfg = load_config()
    if COOKIE_FILE.exists():
        try:
            raw = COOKIE_FILE.read_bytes()
            if os.name == "nt":
                return dpapi_unprotect(raw).decode("utf-8")
            return raw.decode("utf-8")
        except Exception:
            log("Saved grok.com cookie could not be read. Ignoring it.")
    if cfg.get("live_skip") or not interactive():
        return None
    log("")
    log("OPTIONAL: live weekly limit and daily usage from grok.com.")
    log("To include it, paste your own grok.com Cookie header (from your browser's dev tools, Network tab,")
    log("any request to grok.com > Request Headers > cookie). It is saved for this user only")
    log("(Windows DPAPI, or a mode-600 file on other systems) and never printed to the log.")
    log("What you paste is shown. Press Enter alone to skip; I won't ask again (run with --setup-live to change your mind).")
    c = input("grok.com cookie: ").strip()
    if not c:
        cfg["live_skip"] = True
        save_config(cfg)
        log("Skipped.")
        return None
    return c


def live_headers(value: str) -> dict[str, str]:
    # POST query-daily-usage requires Origin, otherwise grok.com returns 403 "Invalid origin".
    headers = {
        "Cookie": value,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "grok-usage-local-script/1.0 (personal use)",
        "Origin": "https://grok.com",
        "Referer": "https://grok.com/dashboard/usage",
    }
    surface = load_config().get("dashboard_surface")
    if surface:
        headers["x-cursor-dashboard-surface"] = str(surface)
    return headers


def looks_like_challenge(text: str, content_type: str) -> bool:
    low = (text or "")[:400].lower()
    ctype = (content_type or "").lower()
    if "just a moment" in low or "cf-browser" in low or "cf-chl" in low:
        return True
    if "text/html" in ctype and "<html" in low:
        return True
    return False


def short_error_reason(text: str) -> str:
    try:
        obj = json.loads(text)
    except Exception:
        return ""
    if not isinstance(obj, dict):
        return ""
    for k in ("error", "message", "msg", "detail", "reason"):
        v = obj.get(k)
        if isinstance(v, str) and 0 < len(v) <= 200:
            return v
    return ""


def classify_live_http(status: int, text: str, content_type: str) -> tuple[str, str]:
    """Return (kind, message). kind is expired|blocked|error. Never includes secrets."""
    reason = short_error_reason(text)
    if looks_like_challenge(text, content_type):
        return "blocked", (
            "grok.com returned a block or challenge page (Cloudflare). "
            "No bypass was attempted. Try again later, or re-paste the session with --setup-live "
            "(or the Paste cookie button) if this keeps happening."
        )
    if status in (401, 403):
        if reason and "origin" in reason.lower():
            return "blocked", f"grok.com refused the live request ({reason}). Live data was skipped."
        extra = f" ({reason})" if reason else f" (HTTP {status})"
        return "expired", (
            f"The saved grok.com session was refused{extra}. It may have expired. "
            "Sign in at grok.com if needed, then paste a fresh Cookie header "
            "(click Paste cookie, or open Grok Usage > Update cookie)."
        )
    if status == 429 or status >= 500:
        extra = f" ({reason})" if reason else f" (HTTP {status})"
        return "retry", f"temporary error{extra}"
    return "error", f"grok.com live request failed (HTTP {status}" + (f": {reason}" if reason else "") + ")."


def _save_cookie_if_new(value: str) -> None:
    if not COOKIE_FILE.exists():
        save_cookie(value)


# ------------------------------------------------ session renewal (added 2026-12-18)
# grok.com session tokens (WorkosCursorSessionToken) last about 1 hour. When the
# saved token is expired, GET /dashboard/usage answers 307 -> /dashboard/api/auth/login,
# and that login endpoint uses WorkosCursorRefreshToken to set a fresh 1-hour
# WorkosCursorSessionToken (plus SessionMeta / XaiOrigin) via Set-Cookie.
# The same response also sends an empty WorkosCursorSessionToken for Path=/ to
# delete an old root-path copy; that deletion must NOT wipe the new Path=/dashboard token.
# Renewed cookies are saved back with save_cookie (overwrites the stored cookie).
# Cookie values are never logged.

RENEW_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)
RENEW_MARGIN_SEC = 300
_renew_lock = threading.Lock()
_renewed_cookie: str | None = None       # newest cookie obtained in this process
_renew_failed_for: str | None = None     # cookie whose renewal failed (do not retry it every request)


def _cookie_pairs(cookie: str) -> list[list[str]]:
    pairs: list[list[str]] = []
    for part in (cookie or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip():
                pairs.append([k.strip(), v.strip()])
    return pairs


def _cookie_get(cookie: str, name: str) -> str | None:
    for k, v in _cookie_pairs(cookie):
        if k == name:
            return v
    return None


def session_token_exp(cookie: str) -> float | None:
    """Return the exp (epoch seconds) of WorkosCursorSessionToken, or None."""
    from urllib.parse import unquote
    tok = _cookie_get(cookie, "WorkosCursorSessionToken")
    if not tok:
        return None
    segs = unquote(tok).split(".")
    if len(segs) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(segs[1] + "=" * (-len(segs[1]) % 4)))
        return float(payload["exp"])
    except Exception:
        return None


def _exp_text(exp: float | None) -> str:
    if not exp:
        return "unknown"
    try:
        return datetime.fromtimestamp(exp, TZ).strftime("%Y-%m-%d %H:%M:%S ET")
    except Exception:
        return "unknown"


def merge_set_cookies(cookie: str, set_cookies: list[str]) -> tuple[str, list[str]]:
    """Merge Set-Cookie headers into a flat Cookie header. Returns (new header, changed names).
    Empty / expired deletions are ignored when the same response also sets a non-empty
    cookie of that name (path-scoped replacement); otherwise the cookie is removed."""
    parsed = []
    for sc in set_cookies or []:
        if "=" not in sc.split(";", 1)[0]:
            continue
        name, val = sc.split(";", 1)[0].split("=", 1)
        name, val = name.strip(), val.strip()
        attrs = {}
        for a in sc.split(";")[1:]:
            a = a.strip()
            if "=" in a:
                ak, av = a.split("=", 1)
                attrs[ak.strip().lower()] = av.strip()
            else:
                attrs[a.lower()] = ""
        ma = attrs.get("max-age")
        try:
            ma_neg = ma is not None and int(ma) <= 0
        except ValueError:
            ma_neg = False
        deletion = val == "" or ma_neg or "1970" in attrs.get("expires", "")
        parsed.append((name, val, bool(deletion)))
    replaced = {n for n, v, d in parsed if not d}
    pairs = _cookie_pairs(cookie)
    changed: list[str] = []
    for name, val, deletion in parsed:
        idx = next((i for i, p in enumerate(pairs) if p[0] == name), None)
        if deletion:
            if name in replaced:
                continue
            if idx is not None:
                pairs.pop(idx)
                if name not in changed:
                    changed.append(name)
            continue
        if idx is None:
            pairs.append([name, val])
            changed.append(name)
        elif pairs[idx][1] != val:
            pairs[idx][1] = val
            if name not in changed:
                changed.append(name)
    return "; ".join(f"{k}={v}" for k, v in pairs), changed


def _set_cookie_list(resp) -> list[str]:
    try:
        return list(resp.raw.headers.getlist("Set-Cookie"))
    except Exception:
        v = resp.headers.get("Set-Cookie")
        return [v] if v else []


def _store_renewed_cookie(cookie: str) -> None:
    """Remember a renewed cookie for this process and overwrite the saved cookie."""
    global _renewed_cookie
    _renewed_cookie = cookie
    try:
        save_cookie(cookie)
    except Exception as ex:
        log(f"  could not save renewed grok.com cookie ({type(ex).__name__})")


def _try_refresh_grok_cookie(cookie_str: str) -> str | None:
    """Ask grok.com to mint a new session token using the saved refresh token.
    Returns the merged Cookie header with a fresh WorkosCursorSessionToken, or None."""
    from urllib.parse import urljoin, urlsplit
    url = "https://grok.com/dashboard/usage"
    merged = cookie_str
    changed_all: list[str] = []
    sess = requests.Session()
    for _hop in range(4):
        headers = {
            "Cookie": merged,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "User-Agent": RENEW_UA,
        }
        try:
            r = sess.get(url, headers=headers, timeout=30, allow_redirects=False)
        except requests.RequestException as exc:
            log(f"  session renewal: network error ({type(exc).__name__})")
            return None
        merged, changed = merge_set_cookies(merged, _set_cookie_list(r))
        changed_all += [c for c in changed if c not in changed_all]
        got_fresh = "WorkosCursorSessionToken" in changed_all and (session_token_exp(merged) or 0) > time.time() + 60
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            nxt = urljoin(url, r.headers["Location"])
            host = urlsplit(nxt).hostname or ""
            if host != "grok.com":
                log(f"  session renewal: redirected away from grok.com ({host}); refresh token probably no longer valid")
                return None
            if got_fresh:
                break
            url = nxt
            continue
        # The normal dashboard page is HTML too, so only real challenge markers count here.
        low = (r.text or "")[:2000].lower()
        if r.headers.get("cf-mitigated") or "just a moment" in low or "cf-chl" in low or "cf-browser-verification" in low:
            log(f"  session renewal: grok.com returned a block or challenge page (Cloudflare, HTTP {r.status_code})")
            return None
        break
    exp = session_token_exp(merged)
    if "WorkosCursorSessionToken" in changed_all and exp and exp > time.time() + 60:
        log(f"  session renewal ok: new WorkosCursorSessionToken valid until {_exp_text(exp)} (updated: {', '.join(changed_all)})")
        return merged
    log("  session renewal did not return a new session token")
    return None


def _renew_cookie(cookie: str, reason: str) -> str | None:
    """Renew cookie once (serialized across the parallel live threads)."""
    global _renew_failed_for
    with _renew_lock:
        if _renewed_cookie and _renewed_cookie != cookie:
            exp = session_token_exp(_renewed_cookie)
            if exp is None or exp > time.time() + 60:
                return _renewed_cookie  # another thread already renewed it
        if _renew_failed_for == cookie or not _cookie_get(cookie, "WorkosCursorRefreshToken"):
            return None
        log(f"  renewing grok.com session ({reason})")
        fresh = _try_refresh_grok_cookie(cookie)
        if fresh:
            _store_renewed_cookie(fresh)
            return fresh
        _renew_failed_for = cookie
        return None


def _prepare_live_cookie(cookie: str) -> str:
    """Use the newest renewed cookie and renew early when the session token is about to expire."""
    global _renewed_cookie
    if _renewed_cookie and _renewed_cookie != cookie:
        e_in, e_mem = session_token_exp(cookie), session_token_exp(_renewed_cookie)
        if e_in is None or e_mem is None or e_in > e_mem:
            _renewed_cookie = None  # the saved cookie was replaced (e.g. Update cookie) with a newer one
        else:
            cookie = _renewed_cookie
    exp = session_token_exp(cookie)
    if exp is not None and exp - time.time() < RENEW_MARGIN_SEC and _cookie_get(cookie, "WorkosCursorRefreshToken"):
        fresh = _renew_cookie(cookie, f"session token expires {_exp_text(exp)}")
        if fresh:
            cookie = fresh
    return cookie


def _absorb_response_cookies(cookie: str, resp) -> None:
    """Save grok.com cookies that a normal API response refreshed via Set-Cookie."""
    global _renewed_cookie
    try:
        scs = _set_cookie_list(resp)
        if not scs:
            return
        merged, changed = merge_set_cookies(cookie, scs)
        interesting = [c for c in changed if c.startswith("WorkosCursor") or c in ("sso", "sso-rw")]
        if interesting and _cookie_get(merged, "WorkosCursorSessionToken"):
            with _renew_lock:
                if _renewed_cookie and _renewed_cookie != cookie and _renewed_cookie != merged:
                    return  # a newer renewal exists; do not overwrite it with an older merge
                _store_renewed_cookie(merged)
    except Exception:
        pass



def _live_request(method: str, url: str, value: str, **kwargs):
    kwargs["timeout"] = kwargs.get("timeout", 30)
    value = _prepare_live_cookie(value)
    result = _live_request_once(method, url, value, **dict(kwargs))
    if result[0] is None and result[2] == "expired":
        fresh = _renew_cookie(value, "grok.com refused the saved session")
        if fresh:
            value = fresh
            result = _live_request_once(method, url, value, **dict(kwargs))
    if result[0] is None and result[2] == "expired":
        delete_cookie()
        result = (None, result[1] + " The saved session was removed.", "expired")
    return result


def _live_request_once(method: str, url: str, value: str, **kwargs):
    if "usage-status" in url:
        sess_name = "live-status"
    elif "query-billing-items" in url:
        sess_name = "live-events"
    else:
        sess_name = "live-daily"
    try:
        sess = http_session(sess_name)
        r = sess.request(method, url, headers=live_headers(value), timeout=kwargs.pop("timeout", 30), **kwargs)
    except requests.RequestException as e:
        return None, f"network error ({type(e).__name__})", "error"
    if r.status_code == 200:
        try:
            payload = r.json()
        except ValueError:
            kind, msg = classify_live_http(r.status_code, r.text, r.headers.get("content-type", ""))
            if kind != "blocked":
                msg = f"{url.split('/')[-1]} did not return JSON; skipped"
                kind = "blocked"
            return None, msg, kind
        if not isinstance(payload, (dict, list)):
            return None, f"{url.split('/')[-1]} unexpected JSON type {type(payload).__name__}", "error"
        _save_cookie_if_new(value)
        _absorb_response_cookies(value, r)
        return payload, "ok", None
    kind, msg = classify_live_http(r.status_code, r.text, r.headers.get("content-type", ""))
    return None, msg, kind


def _live_request_retry(method: str, url: str, value: str, **kwargs):
    """Retry on 429, 5xx, and network errors with backoff. Other kinds return immediately."""
    delays = (0, 2, 5, 15, 30)
    last = (None, "request failed", "error")
    for delay in delays:
        if delay:
            time.sleep(delay)
        payload, why, kind = _live_request(method, url, value, **kwargs)
        if payload is not None:
            return payload, why, kind
        retryable = kind == "retry" or (kind == "error" and why and "network error" in why)
        last = (payload, why, kind)
        if not retryable:
            return payload, why, kind
    return last


def fetch_usage_status(value: str) -> tuple[dict | None, str, str | None]:
    return _live_request_retry("GET", URL_STATUS, value, params={"scope": "user"}, timeout=30)


def fetch_daily_usage(value: str, start: date, end_excl: date) -> tuple[dict | None, str, str | None]:
    body = {
        "scope": "user",
        "startTime": f"{start.isoformat()}T00:00:00.000Z",
        "endTime": f"{end_excl.isoformat()}T00:00:00.000Z",
        "filters": {},
        "groupBy": ["product"],
        "topN": 10,
    }
    return _live_request_retry("POST", URL_DAILY, value, json=body, timeout=60)


def fetch_live(value: str) -> tuple[dict | None, str]:
    """Back-compat wrapper around usage-status."""
    payload, why, _kind = fetch_usage_status(value)
    return payload, why

def _parse_number(v) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def _parse_ts(value) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


_store_path_override: Path | None = None


def current_store_path() -> Path:
    return _store_path_override or STORE_PATH


class _ClosingConnection(sqlite3.Connection):
    """sqlite3 connection whose `with` block commits (or rolls back) AND closes.

    A plain sqlite3 `with conn:` only commits; the file stays open until the
    object is garbage-collected. On Windows an open handle blocks replacing or
    deleting the file, so a leaked handle on the snapshot copy made every later
    copy fail and the window kept reloading old data. Closing here means no
    store handle outlives its `with open_store() as conn:` block.
    """

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            try:
                self.close()
            except Exception:
                pass


def open_store() -> sqlite3.Connection:
    """Permanent local history (or a collector snapshot copy). No secrets.

    Always use as `with open_store() as conn:`; the connection is closed when
    the block ends (see _ClosingConnection).
    """
    path = current_store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=60, factory=_ClosingConnection)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS events (
            billing_item_id TEXT PRIMARY KEY,
            event_time TEXT NOT NULL,
            event_epoch REAL NOT NULL,
            product TEXT,
            usage_type TEXT,
            charge_category TEXT,
            contracted REAL,
            included_cost REAL,
            tokens REAL,
            cost_field TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_events_time ON events(event_epoch);
        CREATE INDEX IF NOT EXISTS idx_events_product ON events(product, event_epoch);

        CREATE TABLE IF NOT EXISTS daily_points (
            day TEXT NOT NULL,
            product TEXT NOT NULL,
            tokens REAL,
            included_tokens REAL,
            contracted_cost REAL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (day, product)
        );

        CREATE TABLE IF NOT EXISTS weekly_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fetched_at TEXT NOT NULL,
            resets_at TEXT,
            used_cents REAL,
            budget_cents REAL,
            pct REAL,
            week_start TEXT,
            week_end TEXT,
            by_product_json TEXT
        );

        CREATE TABLE IF NOT EXISTS api_days (
            day TEXT NOT NULL,
            product TEXT NOT NULL,
            tokens REAL,
            cost_usd REAL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (day, product)
        );

        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
        """
    )
    cols = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    if "model" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN model TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_model ON events(model, event_epoch)")
    for col in ("prompt_tokens", "cached_prompt_tokens", "completion_tokens",
                "reasoning_tokens", "cache_write_tokens"):
        if col not in cols:
            conn.execute(f"ALTER TABLE events ADD COLUMN {col} REAL")
    conn.commit()
    return conn


def store_meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def store_meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))


def newest_event_time(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT MAX(event_time) FROM events").fetchone()
    return _parse_ts(row[0]) if row and row[0] else None


def oldest_event_time(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT MIN(event_time) FROM events").fetchone()
    return _parse_ts(row[0]) if row and row[0] else None


def _event_costs(item: dict) -> tuple[float, float | None, str]:
    """Return (contracted_dollars, included_cost_dollars_or_None, field_used). Log keys only at call site."""
    pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    included = None
    for field in ("included", "includedCost", "included_cost", "includedDollars"):
        included = _parse_number(pricing.get(field))
        if included is not None:
            break
    contracted = _parse_number(pricing.get("contracted") if "contracted" in pricing else pricing.get("contractedCost"))
    if contracted is None:
        contracted = 0.0
    if included is not None and included > 0:
        return contracted, included, "pricing.included"
    return contracted, included, "pricing.contracted"


def _event_token_parts(item: dict) -> dict | None:
    """Split usage into prompt / cached_prompt / completion / reasoning / cache_write.

    Uses the billing-item usage object (the same units as the grok.com export CSV).
    Returns None when that object is missing or has no known token keys (do not
    guess). Keys are recorded, never emails or other secrets.
    """
    usage = item.get("usage") if isinstance(item.get("usage"), dict) else {}
    if not usage:
        return None
    parts = {k: 0.0 for k in ("prompt", "cached_prompt", "completion", "reasoning", "cache_write")}
    found = False
    for key, val in usage.items():
        alias = CSV_UNIT_ALIASES.get(str(key).lower())
        if not alias or alias not in parts:
            continue
        n = _parse_number(val)
        if n:
            parts[alias] += n
        found = True
    return parts if found else None


def _event_tokens(item: dict) -> float:
    v = _parse_number(item.get("totalTokens"))
    if v:
        return v
    parts = _event_token_parts(item)
    if parts:
        return sum(parts.values())
    usage = item.get("usage") if isinstance(item.get("usage"), dict) else {}
    total = 0.0
    for val in usage.values():
        n = _parse_number(val)
        if n:
            total += n
    return total


def _event_model(item: dict) -> str:
    """Exact model string from the billing item, or '' if it has none. Never invents a name.

    grok.com Usage events expose this as the Model column, on the item as
    displayExtras.model (and, if present, model / modelName). Email and
    displayLabel in displayExtras are not stored.
    """
    extras = item.get("displayExtras") if isinstance(item.get("displayExtras"), dict) else {}
    for src in (extras, item):
        if not isinstance(src, dict):
            continue
        for key in ("model", "modelName", "model_name"):
            v = src.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def upsert_events(conn: sqlite3.Connection, items: list[dict]) -> tuple[int, int]:
    """Insert events, skipping unknown shapes. Never stores email, principal, or cookie. Returns (new, seen)."""
    new = seen = 0
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        eid = item.get("billingItemId") or item.get("id")
        ts = _parse_ts(item.get("eventTime") or item.get("timestamp"))
        if not eid or ts is None:
            continue
        contracted, included, field = _event_costs(item)
        parts = _event_token_parts(item)
        rows.append((
            str(eid),
            ts.isoformat(),
            ts.timestamp(),
            str(item.get("product") or ""),
            str(item.get("usageType") or ""),
            str(item.get("chargeCategory") or ""),
            contracted,
            included,
            _event_tokens(item),
            field,
            _event_model(item),
            None if parts is None else parts["prompt"],
            None if parts is None else parts["cached_prompt"],
            None if parts is None else parts["completion"],
            None if parts is None else parts["reasoning"],
            None if parts is None else parts["cache_write"],
        ))
    if not rows:
        return 0, 0
    before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    conn.executemany(
        """
        INSERT INTO events(
            billing_item_id, event_time, event_epoch, product, usage_type, charge_category,
            contracted, included_cost, tokens, cost_field, model,
            prompt_tokens, cached_prompt_tokens, completion_tokens, reasoning_tokens, cache_write_tokens
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(billing_item_id) DO UPDATE SET
            event_time=excluded.event_time,
            event_epoch=excluded.event_epoch,
            product=excluded.product,
            usage_type=excluded.usage_type,
            charge_category=excluded.charge_category,
            contracted=excluded.contracted,
            included_cost=excluded.included_cost,
            tokens=excluded.tokens,
            cost_field=excluded.cost_field,
            model=excluded.model,
            prompt_tokens=COALESCE(excluded.prompt_tokens, events.prompt_tokens),
            cached_prompt_tokens=COALESCE(excluded.cached_prompt_tokens, events.cached_prompt_tokens),
            completion_tokens=COALESCE(excluded.completion_tokens, events.completion_tokens),
            reasoning_tokens=COALESCE(excluded.reasoning_tokens, events.reasoning_tokens),
            cache_write_tokens=COALESCE(excluded.cache_write_tokens, events.cache_write_tokens)
        """,
        rows,
    )
    after = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    new = after - before
    seen = len(rows) - new
    return new, seen


def upsert_daily_points(conn: sqlite3.Connection, tokens: dict, included: dict, cost: dict) -> None:
    now = datetime.now(timezone.utc).isoformat()
    keys = set(tokens) | set(included) | set(cost)
    rows = [
        (d, p, tokens.get((d, p), 0.0), included.get((d, p), 0.0), cost.get((d, p), 0.0), now)
        for (d, p) in keys
    ]
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO daily_points(day, product, tokens, included_tokens, contracted_cost, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(day, product) DO UPDATE SET
            tokens=excluded.tokens,
            included_tokens=excluded.included_tokens,
            contracted_cost=excluded.contracted_cost,
            fetched_at=excluded.fetched_at
        """,
        rows,
    )


def upsert_api_days(conn: sqlite3.Connection, tokens: dict, cost: dict) -> None:
    now = datetime.now(timezone.utc).isoformat()
    keys = set(tokens) | set(cost)
    rows = [(d, p, tokens.get((d, p), 0.0), cost.get((d, p), 0.0), now) for (d, p) in keys]
    if not rows:
        return
    conn.executemany(
        """
        INSERT INTO api_days(day, product, tokens, cost_usd, fetched_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(day, product) DO UPDATE SET
            tokens=excluded.tokens,
            cost_usd=excluded.cost_usd,
            fetched_at=excluded.fetched_at
        """,
        rows,
    )


def load_api_days(conn: sqlite3.Connection, start: date, today: date) -> tuple[dict, dict]:
    tokens, cost = {}, {}
    rows = conn.execute(
        "SELECT day, product, tokens, cost_usd FROM api_days WHERE day >= ? AND day < ?",
        (start.isoformat(), today.isoformat()),
    )
    for day, prod, tok, usd in rows:
        if tok:
            tokens[(day, prod)] = float(tok)
        if usd:
            cost[(day, prod)] = float(usd)
    return tokens, cost


def save_weekly_snapshot(conn: sqlite3.Connection, live: dict | None, wstart: datetime, wend: datetime) -> None:
    live = live or {}
    conn.execute(
        """
        INSERT INTO weekly_snapshots(fetched_at, resets_at, used_cents, budget_cents, pct, week_start, week_end, by_product_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now(timezone.utc).isoformat(),
            str(live.get("resets_at") or ""),
            live.get("used_cents"),
            live.get("budget_cents"),
            live.get("pct"),
            wstart.astimezone(timezone.utc).isoformat(),
            wend.astimezone(timezone.utc).isoformat(),
            json.dumps(live.get("by_product_cents") or {}),
        ),
    )


def load_latest_weekly_snapshot(conn: sqlite3.Connection) -> dict | None:
    """Rebuild the `live` dict from the newest weekly_snapshots row. No secrets."""
    row = conn.execute(
        """
        SELECT resets_at, used_cents, budget_cents, pct, by_product_json
        FROM weekly_snapshots
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return None
    live: dict = {"by_product_cents": {}}
    if row["resets_at"]:
        live["resets_at"] = row["resets_at"]
    if row["used_cents"] is not None:
        live["used_cents"] = float(row["used_cents"])
    if row["budget_cents"] is not None:
        live["budget_cents"] = float(row["budget_cents"])
    if row["pct"] is not None:
        live["pct"] = float(row["pct"])
    try:
        live["by_product_cents"] = json.loads(row["by_product_json"] or "{}") or {}
    except (TypeError, ValueError):
        live["by_product_cents"] = {}
    return live


def _same_instant(a, b, slack: float = 2.0) -> bool:
    """True when two timestamps (datetime or ISO string) are within slack seconds."""
    ta = a if isinstance(a, datetime) else _parse_ts(a)
    tb = b if isinstance(b, datetime) else _parse_ts(b)
    if ta is None or tb is None:
        return False
    if ta.tzinfo is None:
        ta = ta.replace(tzinfo=timezone.utc)
    if tb.tzinfo is None:
        tb = tb.replace(tzinfo=timezone.utc)
    return abs((ta - tb).total_seconds()) < slack


def week_range_label(wstart: datetime, wend: datetime, *, is_current: bool = False) -> str:
    """Short ET date range, e.g. 'Nov 23 – Nov 30, 2026' or 'This week (Nov 30 – Dec 7, 2026)'."""
    a = wstart.astimezone(TZ)
    b = wend.astimezone(TZ)

    def day(dt: datetime) -> str:
        return dt.strftime("%b %d").replace(" 0", " ")

    if a.year != b.year:
        text = f"{day(a)}, {a.year} – {day(b)}, {b.year}"
    else:
        text = f"{day(a)} – {day(b)}, {b.year}"
    if is_current:
        return f"This week ({text})"
    return text


def week_key(wend: datetime) -> str:
    """Stable id for a reset-aligned week (UTC end instant)."""
    return wend.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_weekly_snapshot_for_window(conn: sqlite3.Connection, wstart: datetime,
                                    wend: datetime) -> tuple[dict | None, datetime | None]:
    """Newest weekly_snapshots row for this reset week. Returns (live, fetched_at)."""
    rows = conn.execute(
        """
        SELECT fetched_at, resets_at, used_cents, budget_cents, pct, week_start, week_end, by_product_json
        FROM weekly_snapshots
        ORDER BY id DESC
        """
    ).fetchall()
    picked = None
    for row in rows:
        if _same_instant(row["week_end"], wend) or _same_instant(row["resets_at"], wend) \
                or _same_instant(row["week_start"], wstart):
            picked = row
            break
    if not picked:
        return None, None
    live: dict = {"by_product_cents": {}}
    if picked["resets_at"]:
        live["resets_at"] = picked["resets_at"]
    if picked["used_cents"] is not None:
        live["used_cents"] = float(picked["used_cents"])
    if picked["budget_cents"] is not None:
        live["budget_cents"] = float(picked["budget_cents"])
    if picked["pct"] is not None:
        live["pct"] = float(picked["pct"])
    try:
        live["by_product_cents"] = json.loads(picked["by_product_json"] or "{}") or {}
    except (TypeError, ValueError):
        live["by_product_cents"] = {}
    return live, _parse_ts(picked["fetched_at"])


def list_stored_weeks(conn: sqlite3.Connection, current_wend: datetime,
                      now: datetime | None = None) -> list[dict]:
    """Reset-aligned weeks that have stored events or a weekly snapshot, newest first.

    Only weeks with at least one billing event or an official weekly snapshot are
    included. The oldest week is marked partial when events start after it began.
    """
    now = now or datetime.now(timezone.utc)
    current_wend = current_wend.astimezone(timezone.utc)
    oldest = oldest_event_time(conn)
    row = conn.execute(
        "SELECT MIN(week_start) FROM weekly_snapshots WHERE week_start IS NOT NULL AND week_start != ''"
    ).fetchone()
    oldest_snap = _parse_ts(row[0]) if row and row[0] else None
    floor = oldest
    if oldest_snap and (floor is None or oldest_snap < floor):
        floor = oldest_snap
    weeks: list[dict] = []
    end = current_wend
    for _ in range(52):
        start = end - timedelta(days=7)
        ev = conn.execute(
            """
            SELECT COUNT(*) AS n, MIN(event_time) AS first_event
            FROM events
            WHERE event_epoch >= ? AND event_epoch < ?
            """,
            (start.timestamp(), end.timestamp()),
        ).fetchone()
        ev_n = int(ev["n"] or 0)
        first_event = _parse_ts(ev["first_event"]) if ev and ev["first_event"] else None
        live, fetched_at = load_weekly_snapshot_for_window(conn, start, end)
        is_current = _same_instant(end, current_wend)
        if ev_n or live is not None or is_current:
            official = bool(live is not None and live.get("pct") is not None)
            # Incomplete only when stored history itself starts after this week began
            # (not merely because the first event that week was hours after the reset).
            partial = bool(oldest is not None and oldest > start + timedelta(minutes=1))
            if ev_n == 0 and official is False and is_current is False:
                pass
            else:
                weeks.append({
                    "key": week_key(end),
                    "wstart": start,
                    "wend": end,
                    "label": week_range_label(start, end, is_current=is_current),
                    "is_current": is_current,
                    "has_official_pct": official,
                    "event_count": ev_n,
                    "partial": partial,
                    "first_event": first_event,
                    "snapshot_fetched_at": fetched_at,
                    "live": live,
                })
        if floor is not None and end <= floor and ev_n == 0:
            break
        end = start
    return weeks


def load_daily_points(conn: sqlite3.Connection, start: date, today: date) -> tuple[dict, dict, dict]:
    tokens, included, cost = {}, {}, {}
    rows = conn.execute(
        """
        SELECT day, product, tokens, included_tokens, contracted_cost
        FROM daily_points
        WHERE day >= ? AND day <= ?
        """,
        (start.isoformat(), today.isoformat()),
    )
    for day, prod, tok, inc, usd in rows:
        if tok:
            tokens[(day, prod)] = float(tok)
        if inc:
            included[(day, prod)] = float(inc)
        if usd:
            cost[(day, prod)] = float(usd)
    return tokens, included, cost


def events_in_window(conn: sqlite3.Connection, wstart: datetime, wend: datetime) -> list[sqlite3.Row]:
    return list(conn.execute(
        """
        SELECT billing_item_id, event_time, event_epoch, product, usage_type, charge_category,
               contracted, included_cost, tokens, cost_field, model,
               prompt_tokens, cached_prompt_tokens, completion_tokens, reasoning_tokens, cache_write_tokens
        FROM events
        WHERE event_epoch >= ? AND event_epoch < ?
        ORDER BY event_epoch
        """,
        (wstart.timestamp(), wend.timestamp()),
    ))


def fetch_billing_items(value: str, start: datetime, end: datetime, progress=None) -> tuple[dict | None, str, str | None]:
    """GET query-billing-items for [start, end), pageSize 500, following pagination.nextCursor."""
    params = {
        "scope": "user",
        "startTime": _iso_z(start),
        "endTime": _iso_z(end),
        "pageSize": EVENTS_PAGE_SIZE,
    }
    return _live_request("GET", EVENTS_URL, value, params=params, timeout=60)


def ingest_billing_items(value: str, start: datetime, end: datetime, progress=None) -> tuple[int, int, int, str, str | None]:
    """Fetch pages and upsert. Returns (pages, new, seen, status, kind). Logs keys only, never values or secrets."""
    pages = new = seen = 0
    cursor = None
    logged_shape = False
    kind = None
    while pages < 200:
        params = {
            "scope": "user",
            "startTime": _iso_z(start),
            "endTime": _iso_z(end),
            "pageSize": EVENTS_PAGE_SIZE,
        }
        if cursor:
            params["cursor"] = cursor
        payload, why, kind = _live_request_retry("GET", EVENTS_URL, value, params=params, timeout=60)
        pages += 1
        if payload is None:
            if pages == 1:
                return pages, new, seen, why, kind
            return pages, new, seen, f"ok, then stopped ({why})", kind
        if not logged_shape:
            log(f"  query-billing-items shape: {json_shape(payload)}")
            if isinstance(payload, dict):
                items0 = payload.get("data")
                if isinstance(items0, list) and items0 and isinstance(items0[0], dict):
                    pricing = items0[0].get("pricing")
                    extra = ""
                    if isinstance(pricing, dict):
                        extra = "; pricing keys: " + ", ".join(sorted(map(str, pricing.keys())))
                    log(f"  first event keys: {', '.join(sorted(map(str, items0[0].keys())))}{extra}")
                    usage0 = items0[0].get("usage")
                    if isinstance(usage0, dict):
                        log("  first event usage keys: " + (", ".join(sorted(map(str, usage0.keys()))) or "(none)"))
                    else:
                        log("  first event usage: " + type(usage0).__name__)
            logged_shape = True
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return pages, new, seen, f"unexpected JSON ({json_shape(payload)})", "error"
        try:
            with open_store() as conn:
                n, s = upsert_events(conn, items)
                conn.commit()
        except Exception as ex:
            log(f"  page {pages} commit failed: {type(ex).__name__}")
            return pages, new, seen, f"ok, then stopped (page {pages} commit failed: {type(ex).__name__})", "error"
        new += n
        seen += s
        if progress:
            try:
                progress(f"Catching up: page {pages} ({new} new, {seen} already stored)...", None, 5)
            except Exception:
                pass
        pag = payload.get("pagination") if isinstance(payload, dict) else {}
        has_more = bool(pag.get("hasMore")) if isinstance(pag, dict) else False
        cursor = pag.get("nextCursor") if isinstance(pag, dict) else None
        del items
        del payload
        if not has_more or not cursor:
            break
    return pages, new, seen, "ok", None


def refresh_event_store(value: str, history_start: datetime, now: datetime, progress=None,
                       incremental_only: bool = True) -> tuple[str, str | None, dict]:
    """Fetch only events newer than the newest stored row (plus a short overlap).

    incremental_only is True by default so one event that still lacks a
    cached-token split cannot retrigger a full-window (33-page) refetch.
    Pass incremental_only=False only for a deliberate full backfill.
    """
    stats = {"pages": 0, "new": 0, "seen": 0}
    with open_store() as conn:
        newest = newest_event_time(conn)
        oldest = oldest_event_time(conn)
        need_models = bool(conn.execute("SELECT 1 FROM events WHERE model IS NULL LIMIT 1").fetchone())
        missing_usage = conn.execute(
            """
            SELECT MIN(event_time) FROM events
            WHERE tokens > 0 AND prompt_tokens IS NULL AND cached_prompt_tokens IS NULL
              AND event_epoch >= ?
            """,
            (history_start.timestamp(),),
        ).fetchone()
        missing_from = _parse_ts(missing_usage[0]) if missing_usage and missing_usage[0] else None
    if not incremental_only and need_models and oldest:
        # Model was added after events were first stored; refetch so displayExtras.model is saved.
        start = min(oldest, history_start)
        mode = "model-backfill"
    elif not incremental_only and missing_from:
        # Usage split (cached vs prompt) was added after events were stored.
        start = max(missing_from, history_start)
        mode = "usage-split-backfill"
    elif newest and newest > history_start:
        start = newest - EVENTS_OVERLAP
        mode = "incremental"
    else:
        start = history_start
        mode = "backfill"
    if start >= now:
        start = now - EVENTS_OVERLAP
    pages, new, seen, why, kind = ingest_billing_items(value, start, now + timedelta(seconds=1), progress=progress)
    stats.update(pages=pages, new=new, seen=seen, mode=mode, why=why)
    if why != "ok" and not (why or "").startswith("ok"):
        return why, kind, stats
    return (
        f"ok, {mode}, {pages} page(s), {new} new, {seen} already stored, pageSize {EVENTS_PAGE_SIZE}",
        None,
        stats,
    )





def backfill_usage_split_from_csv(conn: sqlite3.Connection, path: Path | None) -> int:
    """Fill prompt/cached/completion columns from a grok.com export CSV. No secrets stored."""
    if not path or not Path(path).exists():
        return 0
    updates = []
    with Path(path).open(newline="", encoding="utf-8-sig") as f:
        for r in csv.DictReader(f):
            eid = r.get("Billing Item ID") or r.get("billingItemId") or r.get("Billing item ID")
            if not eid:
                continue
            try:
                usage = json.loads(r.get("Usage") or "{}")
            except Exception:
                continue
            if not isinstance(usage, dict) or not usage:
                continue
            parts = _event_token_parts({"usage": usage})
            if parts is None:
                continue
            updates.append((
                parts["prompt"], parts["cached_prompt"], parts["completion"],
                parts["reasoning"], parts["cache_write"], str(eid),
            ))
    if not updates:
        return 0
    before = conn.execute(
        "SELECT COUNT(*) FROM events WHERE prompt_tokens IS NULL AND cached_prompt_tokens IS NULL"
    ).fetchone()[0]
    conn.executemany(
        """
        UPDATE events SET
            prompt_tokens = COALESCE(prompt_tokens, ?),
            cached_prompt_tokens = COALESCE(cached_prompt_tokens, ?),
            completion_tokens = COALESCE(completion_tokens, ?),
            reasoning_tokens = COALESCE(reasoning_tokens, ?),
            cache_write_tokens = COALESCE(cache_write_tokens, ?)
        WHERE billing_item_id = ?
        """,
        updates,
    )
    after = conn.execute(
        "SELECT COUNT(*) FROM events WHERE prompt_tokens IS NULL AND cached_prompt_tokens IS NULL"
    ).fetchone()[0]
    return max(0, before - after)


def _event_parts_from_row(ev) -> dict | None:
    def _get(key):
        try:
            return ev[key]
        except (KeyError, IndexError, TypeError):
            return ev.get(key) if isinstance(ev, dict) else None
    prompt, cached = _get("prompt_tokens"), _get("cached_prompt_tokens")
    if prompt is None and cached is None:
        return None
    return {
        "prompt": float(prompt or 0),
        "cached_prompt": float(cached or 0),
        "completion": float(_get("completion_tokens") or 0),
        "reasoning": float(_get("reasoning_tokens") or 0),
        "cache_write": float(_get("cache_write_tokens") or 0),
    }


CACHE_PRICING_NOTE = (
    "Cached prompt tokens are a separate usage unit on grok.com billing items "
    "(and on the Management API for Grok Build). query-daily-usage totals do not "
    "split cache. Included events do not report a separate $ for cached vs fresh "
    "input (pricing.contracted is 0), so this is a token-count view only. Cached "
    "input is billed at a lower rate than new input; that is one reason tokens "
    "per dollar vary."
)


def compute_cache_stats(event_rows, wstart, wend, buckets=None) -> dict:
    """Cached vs fresh prompt tokens from stored billing-item usage. Nothing is invented."""
    week: dict = defaultdict(lambda: defaultdict(float))
    week_events = defaultdict(int)
    week_split = defaultdict(int)
    day_rows = []
    if buckets:
        day_rows = [{
            "start": b["start"], "end": b["end"], "label": b.get("label") or "",
            "by": defaultdict(lambda: defaultdict(float)),
        } for b in buckets]

    def consume(ev, target):
        parts = _event_parts_from_row(ev)
        if not parts:
            return False
        prod = ev["product"] or "?"
        for k, v in parts.items():
            target[prod][k] += v
        return True

    for ev in event_rows or []:
        ev = dict(ev)
        if (ev.get("usage_type") or "").lower() == "free":
            continue
        epoch = ev.get("event_epoch")
        if epoch is None:
            continue
        if wstart is not None and wend is not None and wstart.timestamp() <= float(epoch) < wend.timestamp():
            prod = ev.get("product") or "?"
            week_events[prod] += 1
            if consume(ev, week):
                week_split[prod] += 1
        if day_rows:
            i = assign_event_to_bucket(
                datetime.fromtimestamp(float(epoch), tz=timezone.utc),
                [{"start": r["start"], "end": r["end"]} for r in day_rows],
            )
            if i is not None:
                consume(ev, day_rows[i]["by"])

    products = []
    for prod in list(BUDGET_STACK) + [p for p in week if p not in BUDGET_STACK]:
        u = week.get(prod)
        if not u:
            continue
        prompt, cached = u["prompt"], u["cached_prompt"]
        inp = prompt + cached
        if inp <= 0 and u["completion"] <= 0 and u["cache_write"] <= 0:
            continue
        products.append({
            "product": prod,
            "name": display_name(prod),
            "prompt": prompt,
            "cached_prompt": cached,
            "completion": u["completion"],
            "cache_write": u["cache_write"],
            "input": inp,
            "cached_pct": (100.0 * cached / inp) if inp else 0.0,
            "events_with_split": week_split.get(prod, 0),
            "events_total": week_events.get(prod, 0),
            "line": (
                f"{display_name(prod)}: {100.0 * cached / inp:.1f}% of input cached"
                f" ({fmt_tokens(cached)} cached, {fmt_tokens(prompt)} fresh prompt)"
                if inp else f"{display_name(prod)}: no prompt tokens with a cache split"
            ),
        })
    days = []
    for r in day_rows:
        entry = {"label": r["label"], "start": r["start"], "end": r["end"], "products": {}}
        for prod, u in r["by"].items():
            inp = u["prompt"] + u["cached_prompt"]
            if inp <= 0:
                continue
            entry["products"][prod] = {
                "prompt": u["prompt"], "cached_prompt": u["cached_prompt"],
                "input": inp, "cached_pct": 100.0 * u["cached_prompt"] / inp,
            }
        days.append(entry)
    known = sum(week_split.values())
    total = sum(week_events.values())
    note = (
        f"From stored grok.com billing-item usage for this week; "
        f"{known:,} of {total:,} non-free events have a prompt/cache split."
    )
    return {
        "products": products,
        "days": days,
        "note": note,
        "pricing_note": CACHE_PRICING_NOTE,
        "events_with_split": known,
        "events_total": total,
    }


def chart_cached_share(model: dict):
    """Cached share of input tokens per reset-to-reset day, for products we have."""
    rows = [r for r in (model or {}).get("days") or [] if r.get("products")]
    if not rows:
        return None
    apply_dark_rc()
    fig, ax = plt.subplots(figsize=(11.4, 3.0))
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    prods = []
    for r in rows:
        for p in r["products"]:
            if p not in prods:
                prods.append(p)
    # Prefer Build/Bot first.
    ordered = [p for p in ("grok-build", "grok-bot") if p in prods] + [p for p in prods if p not in ("grok-build", "grok-bot")]
    x = list(range(len(rows)))
    for p in ordered[:4]:
        ys = []
        for r in rows:
            rec = (r.get("products") or {}).get(p)
            ys.append(rec["cached_pct"] if rec else float("nan"))
        color = BUDGET_COLOR.get(p) or STACK_COLORS.get(p) or color_for(p)
        ax.plot(x, ys, marker="o", markersize=3.5, linewidth=1.6, color=color, label=display_name(p))
    ax.set_ylim(0, 105)
    ax.set_ylabel("% of input cached")
    ax.set_title(model.get("title") or "Cached share of input per day")
    ax.legend(loc="lower left", fontsize=8, ncol=min(4, len(ordered)))
    ax.grid(True, axis="y", alpha=0.35)
    labels = [r["label"] for r in rows]
    step = max(1, (len(labels) - 1) // 7)
    ticks = list(range(0, len(labels), step))
    if ticks and ticks[-1] != len(labels) - 1:
        ticks.append(len(labels) - 1)
    ax.set_xticks(ticks)
    ax.set_xticklabels([labels[i] for i in ticks], rotation=45, ha="right")
    fig.tight_layout()
    return fig


def json_shape(obj) -> str:
    """Describe a JSON value's shape (types and keys only; never values)."""
    if isinstance(obj, dict):
        keys = ", ".join(sorted(map(str, obj.keys()))[:20])
        more = "" if len(obj) <= 20 else f", +{len(obj) - 20} more"
        return f"object with keys: {keys}{more}" if keys else "empty object"
    if isinstance(obj, list):
        kinds = ", ".join(sorted({type(x).__name__ for x in obj[:20]})) or "empty"
        extra = ""
        if obj and isinstance(obj[0], dict) and obj[0]:
            extra = "; first item keys: " + ", ".join(sorted(map(str, obj[0].keys()))[:20])
        return f"list of {len(obj)} ({kinds}){extra}"
    return type(obj).__name__


def _cents(v) -> float:
    if isinstance(v, dict):
        for k in ("usedCents", "used_cents", "cents", "value", "amount"):
            if v.get(k) is not None:
                try:
                    return float(v[k])
                except (TypeError, ValueError):
                    return 0.0
        for nest in ("usage", "weeklyIncludedUsage", "included"):
            if nest in v:
                return _cents(v[nest])
        return 0.0
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _product_name(item: dict) -> str | None:
    for k in ("product", "productName", "name", "id", "key", "label"):
        if item.get(k):
            return str(item[k])
    return None


def _weekly_block(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict) and any(k in item for k in ("usedCents", "used_cents", "budgetCents", "budget_cents", "resetsAt", "resets_at")):
                return item
    return {}


def _by_product(raw) -> tuple[dict[str, float], str | None]:
    if raw in (None, {}, []):
        return {}, None
    if isinstance(raw, dict):
        if _product_name(raw) and any(k in raw for k in ("usedCents", "used_cents", "cents", "value", "amount")):
            return {_product_name(raw): _cents(raw)}, None
        return {str(p): _cents(v) for p, v in raw.items()}, None
    if isinstance(raw, list):
        by: dict[str, float] = {}
        skipped = 0
        for item in raw:
            if isinstance(item, dict):
                name = _product_name(item)
                if name:
                    by[name] = _cents(item)
                elif len(item) == 1:
                    p, v = next(iter(item.items()))
                    by[str(p)] = _cents(v)
                else:
                    skipped += 1
            else:
                skipped += 1
        if not by:
            return {}, f"weeklyIncludedUsageByProduct is a list with no product fields ({json_shape(raw)})"
        note = f"weeklyIncludedUsageByProduct is a list of {len(raw)}"
        if skipped:
            note += f"; ignored {skipped} unexpected item(s)"
        return by, note
    return {}, f"weeklyIncludedUsageByProduct has unexpected type {type(raw).__name__} ({json_shape(raw)})"


def parse_live(data) -> dict:
    out: dict = {"by_product_cents": {}}
    if isinstance(data, list):
        log(f"  live JSON is a list ({json_shape(data)}); looking for usage fields inside it.")
        for item in data:
            if isinstance(item, dict) and (
                "weeklyIncludedUsage" in item
                or "weeklyIncludedUsageByProduct" in item
                or "usedCents" in item
            ):
                data = item
                break
        else:
            # The list itself may be the by-product series.
            by, note = _by_product(data)
            if note:
                log(f"  {note}")
            if by:
                out["by_product_cents"] = by
            else:
                log("  no weekly usage fields found in the live JSON; live figures skipped.")
            return out
    if not isinstance(data, dict):
        log(f"  live JSON has unexpected type {type(data).__name__}; live figures skipped.")
        return out

    w_raw = data.get("weeklyIncludedUsage")
    if w_raw is not None and not isinstance(w_raw, dict):
        log(f"  weeklyIncludedUsage is {json_shape(w_raw)}, not an object; trying to read it anyway.")
    w = _weekly_block(w_raw)
    used = w.get("usedCents", w.get("used_cents"))
    budget = w.get("budgetCents", w.get("budget_cents"))
    try:
        if used is not None and budget:
            out["used_cents"], out["budget_cents"] = float(used), float(budget)
            if out["budget_cents"]:
                out["pct"] = 100.0 * out["used_cents"] / out["budget_cents"]
    except (TypeError, ValueError):
        log("  weekly used/budget values were not numbers; overall percent skipped.")
    resets = w.get("resetsAt") or w.get("resets_at")
    if resets:
        out["resets_at"] = resets

    by, note = _by_product(data.get("weeklyIncludedUsageByProduct") or data.get("weekly_included_usage_by_product"))
    if note:
        log(f"  {note}")
    out["by_product_cents"] = by
    plan = None
    for block in (data, w, data.get("weeklyIncludedStatus"), data.get("monthlyUsage")):
        if isinstance(block, str) and 0 < len(block) <= 40 and block.lower() in ("ultra", "pro", "super", "plus", "basic", "free"):
            plan = block
        elif isinstance(block, dict):
            for k in ("plan", "planName", "planType", "tier", "subscription", "name"):
                v = block.get(k)
                if isinstance(v, str) and 0 < len(v) <= 40:
                    plan = v
                    break
        if plan:
            break
    if plan:
        out["plan"] = plan
    return out



def parse_daily_usage(data) -> tuple[dict, dict, str]:
    """Return (tokens, included_tokens, cost_usd, status) keyed (day, product).

    day is the UTC calendar date from dayStartTime (YYYY-MM-DD). Those UTC midnights
    label a 24-hour bucket whose morning falls on the same ET date.
    contractedCost is used as dollars as returned (no conversion).
    """
    tokens: dict = defaultdict(float)
    included: dict = defaultdict(float)
    cost: dict = defaultdict(float)
    if isinstance(data, list):
        log(f"  query-daily-usage is a list ({json_shape(data)}); looking for series inside it.")
        for item in data:
            if isinstance(item, dict) and ("series" in item or "points" in item):
                data = item
                break
        else:
            return tokens, included, cost, f"unexpected list shape ({json_shape(data)})"
    if not isinstance(data, dict):
        return tokens, included, cost, f"unexpected type {type(data).__name__}"

    series_list = data.get("series")
    if not isinstance(series_list, list):
        return tokens, included, cost, f"no series list ({json_shape(data)})"

    n_points = 0
    for srs in series_list:
        if not isinstance(srs, dict):
            continue
        dims = srs.get("dimensions") if isinstance(srs.get("dimensions"), dict) else {}
        prod = dims.get("product") or _product_name(srs) or "other"
        prod = API_PRODUCT_MAP.get(str(prod), str(prod))
        points = srs.get("points")
        if not isinstance(points, list):
            continue
        for pt in points:
            if not isinstance(pt, dict):
                continue
            ts = pt.get("dayStartTime") or pt.get("timestamp") or pt.get("time") or pt.get("date") or ""
            day = str(ts)[:10]
            if len(day) != 10:
                continue
            try:
                tok = float(pt.get("tokens") or 0)
            except (TypeError, ValueError):
                tok = 0.0
            try:
                inc = float(pt.get("includedTokens") if pt.get("includedTokens") is not None else tok)
            except (TypeError, ValueError):
                inc = tok
            try:
                c = float(pt.get("contractedCost") or 0)
            except (TypeError, ValueError):
                c = 0.0
            tokens[(day, prod)] += tok
            included[(day, prod)] += inc
            cost[(day, prod)] += c
            n_points += 1
    products = sorted({pr for (_, pr) in tokens})
    return tokens, included, cost, f"ok, {n_points} points, products: {', '.join(products) or '(none)'}"


# ----------------------------------------------------------- weekly window
def weekly_window(live: dict | None) -> tuple[datetime, datetime, str]:
    cfg = load_config()
    note = ""
    if live and live.get("resets_at"):
        end = datetime.fromisoformat(str(live["resets_at"]).replace("Z", "+00:00"))
        cfg["last_reset"] = end.astimezone(timezone.utc).isoformat()
        save_config(cfg)
        note = "reset time from grok.com (live)"
    else:
        base = cfg.get("last_reset") or DEFAULT_RESET_UTC
        now = datetime.now(timezone.utc)
        if base:
            end = datetime.fromisoformat(str(base).replace("Z", "+00:00"))
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            while end <= now:
                end += timedelta(days=7)
            while end - timedelta(days=7) > now:
                end -= timedelta(days=7)
            note = "reset time assumed from the last known reset, rolled forward weekly; may be off if the plan's reset changed"
        else:
            end = now
            note = "reset time unknown; showing the last 7 days until grok.com reports the real reset"
    return end - timedelta(days=7), end, note


def _history_note_for(week: dict) -> str:
    """Plain-language note when a past week is missing official % or is incomplete."""
    parts = []
    if week.get("partial") and week.get("first_event") is not None:
        parts.append(
            f"Stored billing events begin {et(week['first_event'])}, so this week is incomplete."
        )
    if not week.get("has_official_pct"):
        parts.append(
            "Official weekly percent and dollar totals were not stored for this week. "
            "Showing tokens from stored billing events."
        )
    elif week.get("snapshot_fetched_at") is not None and not week.get("is_current"):
        parts.append(
            f"Weekly percent and dollars are from the last stored snapshot at {et(week['snapshot_fetched_at'])}."
        )
    return " ".join(parts)


def build_one_history_view(conn: sqlite3.Connection, week: dict, base: dict,
                           now: datetime) -> dict:
    """Week-scoped fields for one stored reset week. Read-only; does not write the store."""
    wstart, wend = week["wstart"], week["wend"]
    products = list(base.get("products") or [])
    live = week.get("live") if week.get("has_official_pct") else None
    event_rows = events_in_window(conn, wstart, wend)
    ev_products = sorted({(ev["product"] or "?") for ev in event_rows if ev["product"]})
    for p in ev_products:
        if p not in products:
            products.append(p)
    buckets = week_buckets(wstart, wend)
    official = bool(week.get("has_official_pct") and live and live.get("pct") is not None)
    unit = "pct" if official else "tokens"
    week_complete = wend <= now + timedelta(seconds=1)
    week_model = build_week_model(
        live, buckets, {}, {}, products, now,
        event_rows=event_rows,
        week_complete=week_complete,
        y_unit=unit,
    )
    label = week["label"]
    if official:
        week_model["chart_title"] = f"Week of {week_range_label(wstart, wend)}: budget"
        try:
            _t, _i, _cost = load_daily_points(conn, wstart.date() - timedelta(days=1), wend.date() + timedelta(days=1))
        except Exception:
            _cost = {}
        week_model["extra_days"] = compute_extra_by_day(
            event_rows, buckets, _cost, cents_to_dollars(float((live or {}).get("budget_cents") or 0)))
    else:
        week_model["chart_title"] = f"Week of {week_range_label(wstart, wend)}: tokens"
        try:
            _t, _i, _cost = load_daily_points(conn, wstart.date() - timedelta(days=1), wend.date() + timedelta(days=1))
        except Exception:
            _cost = {}
        # No official weekly % for this week: scale extra dollars with the plan's
        # included $ budget from the stored weekly snapshots (same plan, $553.95).
        _b = 0.0
        try:
            _r = conn.execute("SELECT budget_cents FROM weekly_snapshots WHERE budget_cents > 0 ORDER BY id DESC LIMIT 1").fetchone()
            _b = cents_to_dollars(float(_r[0])) if _r else 0.0
        except Exception:
            _b = 0.0
        week_model["extra_days"] = compute_extra_by_day(event_rows, buckets, _cost, _b)
    token_stats = compute_week_token_stats(
        event_rows, base.get("api_tokens") or {}, wstart, wend, now,
        today_start=week_model.get("today_start"),
        today_end=week_model.get("today_end") or wend,
        live_tokens=None,
        range_start=None, range_end=None,
    )
    model_breakdown = compute_model_breakdown(
        event_rows, wstart, wend,
        week_total=token_stats.get("week_total") or None,
    )
    cache_stats = compute_cache_stats(event_rows, wstart, wend, buckets)
    token_efficiency = compute_token_efficiency(live, token_stats) if official else {}
    split_tokens: dict = defaultdict(float)
    for ev in event_rows:
        if (ev["usage_type"] or "").lower() == "free":
            continue
        split_tokens[ev["product"] or "?"] += ev["tokens"] or 0.0
    split = sorted((kv for kv in split_tokens.items() if kv[1] > 0), key=lambda x: -x[1]) or [("none", 0)]
    week_total = sum(t for _, t in split)
    history_note = _history_note_for(week)
    wnote = (
        f"Stored billing events for {week_range_label(wstart, wend)} "
        f"({week.get('event_count') or 0} events)"
    )
    if history_note:
        wnote += "; " + history_note
    viewing = (
        f"Viewing {week_range_label(wstart, wend)}, a past week. "
        "Auto-refresh still updates this week in the background."
    )
    tpd, dpd, od = build_daily_charts_for_week(
        event_rows, wstart, wend, live=live, is_current=False,
    )
    extra_usage = compute_extra_usage(event_rows, od)
    if not od:
        od = extra_usage["ondemand_dollars"]
        extra_usage["total_dollars"] = od
    return {
        "live": live or {},
        "wstart": wstart,
        "wend": wend,
        "wnote": wnote,
        "week": week_model,
        "week_total": week_total,
        "split": split,
        "token_stats": token_stats,
        "model_breakdown": model_breakdown,
        "cache_stats": cache_stats,
        "token_efficiency": token_efficiency,
        "week_label": label,
        "week_chart_title": week_model.get("chart_title"),
        "history_note": history_note,
        "history_banner": viewing,
        "view_is_current": False,
        "has_official_pct": official,
        "week_partial": bool(week.get("partial")),
        "products": products,
        "tokens_per_day": tpd,
        "dollars_per_day": dpd,
        "ondemand_dollars": od,
        "extra_usage": extra_usage,
    }


def build_history_index(conn: sqlite3.Connection, current_wend: datetime,
                        base: dict, now: datetime) -> tuple[list[dict], dict]:
    """List stored weeks and precompute past-week views. Read-only."""
    weeks = list_stored_weeks(conn, current_wend, now=now)
    views: dict = {}
    for week in weeks:
        # Public metadata only in the list (no live snapshot payload).
        meta = {k: week[k] for k in (
            "key", "wstart", "wend", "label", "is_current", "has_official_pct",
            "event_count", "partial", "first_event", "snapshot_fetched_at",
        )}
        week["_meta"] = meta
        if week["is_current"]:
            continue
        views[week["key"]] = build_one_history_view(conn, week, base, now)
    public = [week["_meta"] for week in weeks]
    return public, views


def apply_history_view(base_ctx: dict, key: str | None) -> dict:
    """Return a display ctx for the selected week. Current week uses base_ctx as-is."""
    ctx = dict(base_ctx or {})
    weeks = ctx.get("history_weeks") or []
    current = next((w for w in weeks if w.get("is_current")), None)
    current_key = current["key"] if current else None
    if not key or key == current_key:
        ctx["view_is_current"] = True
        ctx["week_label"] = (current or {}).get("label") or week_range_label(
            ctx.get("wstart") or datetime.now(timezone.utc),
            ctx.get("wend") or datetime.now(timezone.utc),
            is_current=True,
        )
        ctx["week_chart_title"] = "This week's budget"
        ctx["history_note"] = ""
        ctx["history_banner"] = ""
        if ctx.get("week"):
            ctx["week"] = dict(ctx["week"])
            ctx["week"]["chart_title"] = "This week's budget"
        return ctx
    view = (ctx.get("history_views") or {}).get(key)
    if not view:
        return apply_history_view(base_ctx, current_key)
    merged = dict(ctx)
    merged.update(view)
    merged["history_weeks"] = weeks
    merged["history_views"] = ctx.get("history_views") or {}
    merged["made_at"] = ctx.get("made_at")
    merged["sources"] = ctx.get("sources")
    merged["ok"] = ctx.get("ok", True)
    merged["message"] = ctx.get("message")
    merged["banner"] = ctx.get("banner")
    merged["banner_kind"] = ctx.get("banner_kind")
    merged["live_daily_ok"] = ctx.get("live_daily_ok")
    merged["timings"] = ctx.get("timings")
    return merged


def day_in_week(day: str, wstart: datetime, wend: datetime) -> bool:
    """Include a YYYY-MM-DD bucket if its UTC noon falls inside the weekly window."""
    try:
        mid = datetime.fromisoformat(day + "T12:00:00+00:00")
    except ValueError:
        return False
    return wstart <= mid < wend


# -------------------------------------------------------------- week budget + charts

# Page colors for the weekly budget bars (Build green, Bot light green, overflow red).
WEEK_BUILD = "#2f9e6b"
WEEK_BOT = "#9fd9b5"
WEEK_API = "#5bb8a8"
# This week's budget: every source has a greenish under-target shade and a
# reddish over-target shade, like Build (dark) / Bot (light).
#   under: Build #2f9e6b sea green, Bot #9fd9b5 mint, Chat #c5e84a yellow-green, Cursor #3cc7c0 turquoise
#   over:  Build #b33a3a dark red, Bot #e08a8a salmon, Chat #f2709c rose,         Cursor #ff6a2b vermilion
WEEK_CHAT = "#c5e84a"         # Grok Chat, under target (also legend chips and the Cached share line)
WEEK_CURSOR = "#3cc7c0"       # Cursor, under target (also legend chips and the Cached share line)
WEEK_OVER_CHAT = "#f2709c"    # Grok Chat, over target
WEEK_OVER_CURSOR = "#ff6a2b"  # Cursor, over target
STACK_CURSOR = "#4fc3f7"      # Cursor on Tokens/Dollars per day (turquoise would blur into Build teal there)
WEEK_OTHER = "#6b6967"   # grey: anything that is not Build, Bot, Chat or Cursor
WEEK_OVER_BUILD = "#b33a3a"
WEEK_OVER_BOT = "#e08a8a"
WEEK_OVER_API = "#c45c5c"
WEEK_OVER_OTHER = "#c07070"
WEEK_FUTURE = "#1c2c4a"
WEEK_TARGET_BAR = "#3a5c94"  # translucent navy fill for today + remaining days
WEEK_TARGET_EDGE = "#4a70a8"
WEEK_IDEAL = "#f0a04a"
WEEK_ADJUSTED = "#4ea3f0"
WEEK_ENDED_NOW = "#8ee89a"  # light green: remaining-days target if today ended now
WEEK_TODAY_EDGE = "#f5d76e"
# grok.com "Weekly included usage" card (sampled from the site card)
WEEK_CARD_BG = "#282726"
WEEK_CARD_TEAL = "#33bca5"
WEEK_CARD_ORANGE = "#fa9600"
WEEK_CARD_REMAIN = "#393837"
WEEK_CARD_TITLE = "#8b8a88"
WEEK_CARD_BIG = "#c4c2c1"
WEEK_CARD_USED = "#8a8987"
WEEK_CARD_LEGEND = "#92918f"
WEEK_CARD_RESETS = "#7c7b79"
PRODUCT_DISPLAY = {
    "grok-build": "Grok Build",
    "grok-bot": "Grok Bot",
    "grok-api": "API",
    "cursor": "Cursor",
    "grok-chat": "Grok Chat",
}
BUDGET_STACK = ["grok-build", "grok-bot", "grok-api", "cursor", "grok-chat"]
BUDGET_COLOR = {
    "grok-build": WEEK_BUILD,
    "grok-bot": WEEK_BOT,
    "grok-api": WEEK_API,
    "cursor": WEEK_CURSOR,
    "grok-chat": WEEK_CHAT,
}
BUDGET_OVER = {
    "grok-build": WEEK_OVER_BUILD,
    "grok-bot": WEEK_OVER_BOT,
    "grok-api": WEEK_OVER_API,
    "cursor": WEEK_OVER_CURSOR,
    "grok-chat": WEEK_OVER_CHAT,
}


def color_for(product: str) -> str:
    if product in COLORS:
        return COLORS[product]
    palette = ["#82aaff", "#f78c6c", "#c3e88d", "#89ddff", "#ffcb6b", "#c792ea"]
    return palette[abs(hash(product)) % len(palette)]


def display_name(product: str) -> str:
    return PRODUCT_DISPLAY.get(product, product)


def week_buckets(wstart: datetime, wend: datetime) -> list[dict]:
    buckets = []
    t = wstart
    while t < wend - timedelta(seconds=1):
        end = min(t + timedelta(days=1), wend)
        a = t.astimezone(TZ).strftime("%a")
        b = end.astimezone(TZ).strftime("%a")
        buckets.append({"start": t, "end": end, "label": f"{a}–{b}"})
        t = end
        if len(buckets) >= 7:
            break
    return buckets


def assign_day_to_bucket(day: str, buckets: list[dict]) -> int | None:
    try:
        mid = datetime.fromisoformat(day + "T12:00:00+00:00")
    except ValueError:
        return None
    for i, b in enumerate(buckets):
        if b["start"] <= mid < b["end"]:
            return i
    return None


def human_delta(seconds: float) -> str:
    if seconds < 0:
        seconds = 0
    d, rem = divmod(int(seconds), 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d} day" + ("s" if d != 1 else ""))
    if h:
        parts.append(f"{h} hour" + ("s" if h != 1 else ""))
    if m and not d:
        parts.append(f"{m} min")
    return " ".join(parts) if parts else "under a minute"


def assign_event_to_bucket(ts: datetime, buckets: list[dict]) -> int | None:
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    ts = ts.astimezone(timezone.utc)
    for i, b in enumerate(buckets):
        start, end = b["start"], b["end"]
        if start.tzinfo is None:
            start = start.replace(tzinfo=timezone.utc)
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        if start <= ts < end:
            return i
    return None


PRODUCT_SHORT = {
    "grok-build": "Build",
    "grok-bot": "Bot",
    "grok-api": "API",
    "grok-chat": "Chat",
    "cursor": "Cursor",
}


def short_product(product: str) -> str:
    return PRODUCT_SHORT.get(product, product or "?")


def compute_model_breakdown(event_rows, wstart: datetime, wend: datetime, week_total: float | None = None) -> dict:
    """Per-model totals for the reset-to-reset week, from stored billing items only.

    Model names are the exact displayExtras.model strings (no renaming). Events
    with no model (typical for Grok Build) are kept as an empty name and noted.
    """
    buckets: dict[tuple[str, str], dict] = {}
    build_tokens = build_with = build_without = 0.0
    w0, w1 = wstart.timestamp(), wend.timestamp()
    for ev in event_rows or []:
        ev = dict(ev)
        if (ev.get("usage_type") or "").lower() == "free":
            continue
        epoch = ev.get("event_epoch")
        if epoch is None:
            continue
        if not (w0 <= float(epoch) < w1):
            continue
        prod = ev.get("product") or "?"
        raw = ev.get("model")
        name = "" if raw is None else str(raw)
        toks = float(ev.get("tokens") or 0)
        cost = None
        inc, con = ev.get("included_cost"), ev.get("contracted")
        try:
            if inc is not None and float(inc) > 0:
                cost = float(inc)
            elif con is not None and float(con) > 0:
                cost = float(con)
        except (TypeError, ValueError):
            cost = None
        key = (name, prod)
        row = buckets.get(key)
        if row is None:
            row = {"tokens": 0.0, "cost": 0.0, "has_cost": False, "n": 0}
            buckets[key] = row
        row["tokens"] += toks
        row["n"] += 1
        if cost is not None:
            row["cost"] += cost
            row["has_cost"] = True
        if prod == "grok-build":
            build_tokens += toks
            if name:
                build_with += toks
            else:
                build_without += toks
    total = float(week_total) if week_total else sum(v["tokens"] for v in buckets.values())
    if not total:
        total = sum(v["tokens"] for v in buckets.values())
    rows = []
    for (name, prod), v in buckets.items():
        rows.append({
            "model": name,
            "product": prod,
            "product_short": short_product(prod),
            "tokens": v["tokens"],
            "share": (100.0 * v["tokens"] / total) if total else 0.0,
            "cost": v["cost"] if v["has_cost"] else None,
            "events": v["n"],
        })
    rows.sort(key=lambda r: (-r["tokens"], r["product"], r["model"]))
    notes = []
    if build_tokens and build_with == 0:
        notes.append(
            "Grok Build billing items in this week do not include a model name; "
            "the Model column (displayExtras.model) is present on Grok Bot events only."
        )
    elif build_tokens and build_without:
        notes.append(
            f"Some Grok Build billing items have no model name "
            f"({fmt_tokens(build_without)} of {fmt_tokens(build_tokens)} Build tokens)."
        )
    if rows and all(r["cost"] is None for r in rows):
        notes.append(
            "No non-zero cost was present on these billing items (pricing.contracted is 0), so Cost is blank."
        )
    return {
        "rows": rows,
        "note": " ".join(notes),
        "total": total,
        "build_without_model": build_without,
        "build_tokens": build_tokens,
    }



WEEK_CARD_TEAL_EST = "#7ed9cc"      # lighter Build fill for estimated bars
WEEK_CARD_ORANGE_EST = "#fdc070"    # lighter Bot fill for estimated bars
WEEK_CARD_TEAL_HATCH = "#2a8f82"
WEEK_CARD_ORANGE_HATCH = "#c27820"


def _hatch_segments(x1, y1, x2, y2, spacing: int = 4) -> list[tuple[float, float, float, float]]:
    """45-degree hatch line segments clipped to the rectangle [x1,y1,x2,y2]."""
    if x2 <= x1 or y2 <= y1:
        return []
    lines: list[tuple[float, float, float, float]] = []
    k0 = int(x1 + y1)
    k1 = int(x2 + y2) + spacing
    for k in range(k0, k1, max(int(spacing), 2)):
        xa = max(x1, k - y2)
        xb = min(x2, k - y1)
        if xb > xa + 0.5:
            lines.append((xa, k - xa, xb, k - xb))
    return lines


def _wrap_card_text(text, font, max_w, text_w) -> list[str]:
    words = (text or "").split()
    lines: list[str] = []
    cur = ""
    for word in words:
        trial = word if not cur else cur + " " + word
        if cur and text_w(trial, font) > max_w:
            lines.append(cur)
            cur = word
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines or [""]


def build_included_estimate_calibration(ctx: dict | None, views: dict | None) -> dict:
    """Pooled $/token and %/token rates from weeks that have official included usage.

    Read-only: never writes the store, and never copies estimates into live or
    weekly_snapshots. Rates are pooled (sum of official $ / sum of tokens) across
    those weeks, separately for Grok Build and Grok Bot (and any other product
    that has both official included $ and tokens).
    """
    samples: list[dict] = []
    ctx = ctx or {}
    live = ctx.get("live") or {}
    if live.get("pct") is not None and live.get("budget_cents"):
        samples.append({
            "label": ctx.get("week_label") or week_range_label(
                ctx.get("wstart") or datetime.now(timezone.utc),
                ctx.get("wend") or datetime.now(timezone.utc),
                is_current=True,
            ),
            "wstart": ctx.get("wstart"),
            "live": live,
            "token_stats": ctx.get("token_stats") or {},
        })
    for view in (views or {}).values():
        if not view or not view.get("has_official_pct"):
            continue
        vlive = view.get("live") or {}
        if vlive.get("pct") is None or not vlive.get("budget_cents"):
            continue
        samples.append({
            "label": view.get("week_label") or week_range_label(
                view.get("wstart"), view.get("wend"),
            ),
            "wstart": view.get("wstart"),
            "live": vlive,
            "token_stats": view.get("token_stats") or {},
        })

    def _sort_key(s):
        st = s.get("wstart")
        if isinstance(st, datetime):
            return st.timestamp()
        return 0.0

    samples.sort(key=_sort_key)
    totals: dict[str, dict] = {}
    budget_cents = 0.0
    labels: list[str] = []
    for sample in samples:
        slive = sample["live"]
        bud = float(slive.get("budget_cents") or 0)
        by = dict(slive.get("by_product_cents") or {})
        if not bud:
            continue
        budget_cents = bud
        rated = False
        ts = sample.get("token_stats") or {}
        products = list(BUDGET_STACK)
        for p in by:
            if p not in products:
                products.append(p)
        for product in products:
            tokens = _week_tokens_for_product(ts, product)
            cents = float(by.get(product) or 0)
            core = product in ("grok-build", "grok-bot")
            if tokens <= 0 or cents <= 0:
                continue
            if (not core) and tokens < 10_000:
                continue
            rec = totals.setdefault(product, {"tokens": 0.0, "cents": 0.0})
            rec["tokens"] += tokens
            rec["cents"] += cents
            rated = True
        if rated and sample["label"] not in labels:
            labels.append(sample["label"])

    rates: dict[str, dict] = {}
    if budget_cents > 0:
        for product, rec in totals.items():
            tok, cents = rec["tokens"], rec["cents"]
            if tok <= 0 or cents <= 0:
                continue
            dollars = cents_to_dollars(cents)
            rates[product] = {
                "tokens": tok,
                "cents": cents,
                "dollars": dollars,
                "cents_per_token": cents / tok,
                "dollars_per_token": dollars / tok,
                "pct_per_token": (100.0 * cents / budget_cents) / tok,
            }
    return {
        "rates": rates,
        "budget_cents": budget_cents,
        "week_labels": labels,
    }


def estimate_included_usage(token_stats, calibration) -> dict | None:
    """Apply calibration rates to one week's stored tokens. Not official; do not store."""
    cal = calibration or {}
    rates = cal.get("rates") or {}
    budget_cents = float(cal.get("budget_cents") or 0)
    if not rates or budget_cents <= 0:
        return None
    ts = token_stats or {}
    by = dict(ts["included_by_product"] if ts.get("included_by_product") is not None else (ts.get("by_product") or {}))
    if not by and ts.get("included_by_product") is None:
        if ts.get("build"):
            by["grok-build"] = float(ts.get("build") or 0)
        if ts.get("bot"):
            by["grok-bot"] = float(ts.get("bot") or 0)
    if not any(float(v or 0) > 0 for v in by.values()):
        return None
    est_cents = 0.0
    build_cents = 0.0
    bot_cents = 0.0
    unrated: list[str] = []
    for product, tok in by.items():
        tok = float(tok or 0)
        if tok <= 0:
            continue
        rec = rates.get(product)
        if not rec:
            unrated.append(product)
            continue
        cents = tok * float(rec["cents_per_token"])
        est_cents += cents
        if product == "grok-build":
            build_cents += cents
        elif product == "grok-bot":
            bot_cents += cents
    if est_cents <= 0:
        return None
    used_pct = 100.0 * est_cents / budget_cents
    build_pct = 100.0 * build_cents / budget_cents
    bot_pct = 100.0 * bot_cents / budget_cents
    used_d = cents_to_dollars(est_cents)
    budget_d = cents_to_dollars(budget_cents)
    labels = list(cal.get("week_labels") or [])
    if len(labels) == 0:
        weeks_text = "the official weeks"
    elif len(labels) == 1:
        weeks_text = labels[0]
    elif len(labels) == 2:
        weeks_text = f"{labels[0]} and {labels[1]}"
    else:
        weeks_text = ", ".join(labels[:-1]) + f", and {labels[-1]}"
    named = []
    for p in ("grok-build", "grok-bot"):
        if p in rates:
            named.append(display_name(p))
    for p in rates:
        if p not in ("grok-build", "grok-bot"):
            named.append(display_name(p))
    if len(named) == 0:
        names = "per-product"
    elif len(named) == 1:
        names = named[0]
    elif len(named) == 2:
        names = f"{named[0]} and {named[1]}"
    else:
        names = ", ".join(named[:-1]) + f", and {named[-1]}"
    note = (
        f"Estimated from tokens using {names} dollars- and percent-per-token rates, "
        f"pooled from official weeks {weeks_text}. "
        f"Not official, and not stored as official data."
    )
    if unrated:
        left = ", ".join(display_name(p) for p in unrated)
        note += (
            f" Tokens from {left} were left out "
            f"(no official included-dollar rate in the calibration weeks)."
        )
    return {
        "estimated": True,
        "used_pct": used_pct,
        "build_pct": build_pct,
        "bot_pct": bot_pct,
        "estimate_label": "Estimated from tokens",
        "estimate_pct_label": f"est. {used_pct:.1f}% used",
        "dollar_label": f"est. {fmt_dollars(used_d)} of {fmt_dollars(budget_d)}",
        "build_label": f"Grok Build est. {build_pct:.1f}%",
        "bot_label": f"Grok Bot est. {bot_pct:.1f}%",
        "estimate_note": note,
    }


def week_included_card_from_ctx(ctx: dict | None, live=None, model=None) -> dict:
    """Weekly included usage card for a collect_data / history view ctx."""
    ctx = ctx or {}
    return week_included_card(
        live if live is not None else ctx.get("live"),
        model if model is not None else ctx.get("week"),
        wend=ctx.get("wend"),
        token_stats=ctx.get("token_stats"),
        calibration=ctx.get("included_estimate_cal"),
    )


def week_included_card(live: dict | None, model: dict | None = None,
                       wend=None, token_stats=None, calibration=None) -> dict:
    """Numbers for the grok.com-style Weekly included usage card.

    Always returns a card. When official weekly percent and dollars were not
    stored for the selected week, recorded is False and labels say
    "not recorded". If a token estimate can be formed from official-week
    rates, the card also carries a clearly labeled estimate (never stored
    as official data).
    """
    live = live or {}
    model = model or {}
    budget = float(live.get("budget_cents") or model.get("budget_cents") or 0)
    used_pct = model.get("week_pct")
    if used_pct is None:
        used_pct = live.get("pct")
    recorded = bool(budget and used_pct is not None)

    def _ended_label(dt: datetime) -> str:
        local = dt.astimezone(TZ)
        return f"{local.strftime('%b')} {local.day}"

    resets_label = ""
    raw = live.get("resets_at")
    dt = _parse_ts(raw) if raw else None
    if recorded and dt is not None:
        # Same wording as before for a known official reset time.
        resets_label = f"Resets {_ended_label(dt)}"
        if dt <= datetime.now(timezone.utc) + timedelta(seconds=1):
            resets_label = f"Week ended {_ended_label(dt)}"
    elif wend is not None:
        wt = wend if isinstance(wend, datetime) else _parse_ts(wend)
        if wt is not None:
            resets_label = f"Week ended {_ended_label(wt)}"

    if not recorded:
        card = {
            "recorded": False,
            "estimated": False,
            "used_pct": None,
            "used_pct_label": "not recorded",
            "used_sub": "Official weekly percent and dollars were not recorded for this week.",
            "build_pct": 0.0,
            "bot_pct": 0.0,
            "build_label": "Grok Build not recorded",
            "bot_label": "Grok Bot not recorded",
            "resets_label": resets_label,
            "dollar_label": "not recorded",
            "estimate_label": "",
            "estimate_pct_label": "",
            "estimate_note": "",
        }
        est = estimate_included_usage(token_stats, calibration)
        if est:
            card.update(est)
        return card
    used_pct = float(used_pct or 0)
    used_cents = float(live.get("used_cents") or 0)
    by = live.get("by_product_cents") or {}
    build_pct = 100.0 * float(by.get("grok-build") or 0) / budget
    bot_pct = 100.0 * float(by.get("grok-bot") or 0) / budget
    return {
        "recorded": True,
        "estimated": False,
        "used_pct": used_pct,
        "used_pct_label": f"{used_pct:.1f}% used",
        "used_sub": "",
        "build_pct": build_pct,
        "bot_pct": bot_pct,
        "build_label": f"Grok Build {build_pct:.0f}%",
        "bot_label": f"Grok Bot {bot_pct:.0f}%",
        "resets_label": resets_label,
        "dollar_label": f"{fmt_dollars(cents_to_dollars(used_cents))} of {fmt_dollars(cents_to_dollars(budget))}",
        "estimate_label": "",
        "estimate_pct_label": "",
        "estimate_note": "",
    }


def render_week_included_card(card: dict | None, width: int = 1100) -> bytes:
    """Headless PNG of the Weekly included usage card, including a not-recorded state."""
    from PIL import Image, ImageDraw
    card = card or week_included_card({}, {})
    recorded = card.get("recorded", True)
    estimated = bool(card.get("estimated")) and not recorded
    font_title = _summary_font(16, True) or _summary_font(16)
    font_big = _summary_font(36, True) or _summary_font(36)
    font_used = _summary_font(24)
    font_leg = _summary_font(16)
    font_note = _summary_font(13) or font_leg

    # Probe text widths with a throwaway image so the card height can include a wrapped note.
    probe = Image.new("RGB", (10, 10), BG)
    pd = ImageDraw.Draw(probe)

    def text_w(text, font, draw=pd):
        if font is None:
            return 8 * len(text or "")
        try:
            return int(draw.textlength(text or "", font=font))
        except Exception:
            box = draw.textbbox((0, 0), text or "", font=font)
            return box[2] - box[0]

    w = max(int(width), 400)
    note_lines: list[str] = []
    if estimated and card.get("estimate_note"):
        note_lines = _wrap_card_text(card["estimate_note"], font_note, w - 48, text_w)
    if estimated:
        h = 232 + 16 * len(note_lines)
    elif not recorded:
        h = 200
    else:
        h = 180
    im = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(im)

    def text_w_d(text, font):
        return text_w(text, font, draw=d)

    x0, y0, x1, y1 = 0, 0, w, h
    d.rounded_rectangle([x0, y0, x1 - 1, y1 - 1], radius=14, fill=WEEK_CARD_BG)
    d.text((x0 + 20, y0 + 16), "Weekly included usage", fill=WEEK_CARD_TITLE, font=font_title)
    if not recorded:
        d.text((x0 + 20, y0 + 44), "not recorded", fill=WEEK_CARD_BIG, font=font_big)
        d.text(
            (x0 + 20, y0 + (92 if not estimated else 78)),
            card.get("used_sub") or "Official weekly percent and dollars were not recorded for this week.",
            fill=WEEK_CARD_USED, font=font_note,
        )
        if estimated:
            est_l = card.get("estimate_label") or "Estimated from tokens"
            d.text((x0 + 20, y0 + 96), est_l, fill=WEEK_CARD_BIG, font=font_leg)
            pct_l = card.get("estimate_pct_label") or ""
            d.text((x0 + 20 + text_w_d(est_l, font_leg) + 12, y0 + 94), pct_l,
                   fill=WEEK_CARD_BIG, font=font_used)
            if card.get("dollar_label"):
                d.text((x0 + 20, y0 + 118), card["dollar_label"], fill=WEEK_CARD_USED, font=font_note)
            bar_y = y0 + 140
        else:
            bar_y = y0 + 120
    else:
        num, _, rest = (card.get("used_pct_label") or "0% used").partition(" ")
        d.text((x0 + 20, y0 + 44), num, fill=WEEK_CARD_BIG, font=font_big)
        d.text((x0 + 20 + text_w_d(num, font_big) + 8, y0 + 56), rest or "used", fill=WEEK_CARD_USED, font=font_used)
        if card.get("dollar_label"):
            d.text((x0 + 20, y0 + 88), card["dollar_label"], fill=WEEK_CARD_USED, font=font_note)
        bar_y = y0 + 114
    bar_x0, bar_x1 = x0 + 20, x1 - 20
    bar_w = bar_x1 - bar_x0
    d.rounded_rectangle([bar_x0, bar_y, bar_x1, bar_y + 6], radius=3, fill=WEEK_CARD_REMAIN)
    show_bar = recorded or estimated
    if show_bar:
        bx = bar_x0
        bw = bar_w * max(card.get("build_pct") or 0, 0) / 100.0
        ow = bar_w * max(card.get("bot_pct") or 0, 0) / 100.0
        segs = []
        if bw > 0:
            segs.append((bx, bx + bw, WEEK_CARD_TEAL_EST if estimated else WEEK_CARD_TEAL,
                         WEEK_CARD_TEAL_HATCH if estimated else None))
            bx += bw
        if ow > 0:
            segs.append((bx, bx + ow, WEEK_CARD_ORANGE_EST if estimated else WEEK_CARD_ORANGE,
                         WEEK_CARD_ORANGE_HATCH if estimated else None))
        for xa, xb, fill, hatch in segs:
            d.rectangle([xa, bar_y, xb, bar_y + 6], fill=fill)
            if hatch:
                for x1s, y1s, x2s, y2s in _hatch_segments(xa, bar_y, xb, bar_y + 6, spacing=4):
                    d.line([(x1s, y1s), (x2s, y2s)], fill=hatch, width=1)
    foot = bar_y + 20
    lx = x0 + 20
    build_color = WEEK_CARD_TEAL_EST if estimated else WEEK_CARD_TEAL
    bot_color = WEEK_CARD_ORANGE_EST if estimated else WEEK_CARD_ORANGE
    for color, label in ((build_color, card.get("build_label") or ""),
                         (bot_color, card.get("bot_label") or "")):
        d.ellipse([lx, foot + 5, lx + 8, foot + 13], fill=color)
        d.text((lx + 14, foot), label, fill=WEEK_CARD_LEGEND, font=font_leg)
        lx += 14 + text_w_d(label, font_leg) + 22
    if card.get("resets_label"):
        rw = text_w_d(card["resets_label"], font_leg)
        d.text((x1 - 20 - rw, foot), card["resets_label"], fill=WEEK_CARD_RESETS, font=font_leg)
    if estimated and note_lines:
        ny = foot + 22
        for line in note_lines:
            d.text((x0 + 20, ny), line, fill=WEEK_CARD_USED, font=font_note)
            ny += 16
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def compute_week_token_stats(event_rows, api_tokens, wstart: datetime, wend: datetime,
                             now: datetime, today_start=None, today_end=None,
                             live_tokens=None, range_start=None, range_end=None) -> dict:
    """This week's tokens from billing items, with Management API for complete Build days.

    Bot (and other non-Build products) use stored query-billing-items tokens in the
    exact reset-to-reset window, excluding free events. Grok Build uses the
    Management API on complete ET calendar days fully inside that window when a
    value is present, and billing items for the partial first day, today, and any
    day the API has not landed. Today's tokens use the current reset-time 24h bucket.
    """
    evs = []
    for ev in event_rows or []:
        ev = dict(ev)
        if (ev.get("usage_type") or "").lower() == "free":
            continue
        epoch = ev.get("event_epoch")
        if epoch is None:
            ts = _parse_ts(ev.get("event_time"))
            epoch = ts.timestamp() if ts else None
        if epoch is None:
            continue
        ev["_epoch"] = float(epoch)
        ev["_tokens"] = float(ev.get("tokens") or 0)
        ev["_product"] = ev.get("product") or "?"
        evs.append(ev)

    def in_span(epoch, start, end) -> bool:
        return start is not None and end is not None and start.timestamp() <= epoch < end.timestamp()

    # Complete ET calendar days fully inside the week and already finished (not today).
    today_et = now.astimezone(TZ).date()
    api_build_days: set[str] = set()
    api_build_tokens = 0.0
    d = wstart.astimezone(TZ).date()
    last = wend.astimezone(TZ).date()
    while d <= last:
        day_s = datetime(d.year, d.month, d.day, tzinfo=TZ)
        day_e = day_s + timedelta(days=1)
        key = d.isoformat()
        fully = (day_s >= wstart.astimezone(TZ) and day_e <= wend.astimezone(TZ) and d < today_et)
        api_val = (api_tokens or {}).get((key, "grok-build"))
        if fully and api_val:
            api_build_days.add(key)
            api_build_tokens += float(api_val)
        d += timedelta(days=1)

    by_week: dict[str, float] = defaultdict(float)
    # Same, but only events that draw from the weekly included allowance (not
    # credits / paid on-demand). Price per token and estimates use this one.
    by_included: dict[str, float] = defaultdict(float)
    extra_api_build = 0.0
    # Events in the week, but skip Build events on days already counted from the API.
    for ev in evs:
        if not in_span(ev["_epoch"], wstart, wend):
            continue
        prod = ev["_product"]
        if prod == "grok-build" and api_build_days:
            ts = datetime.fromtimestamp(ev["_epoch"], tz=timezone.utc).astimezone(TZ)
            if ts.date().isoformat() in api_build_days:
                if not counts_against_included(ev):
                    extra_api_build += ev["_tokens"]
                continue
        by_week[prod] += ev["_tokens"]
        if counts_against_included(ev):
            by_included[prod] += ev["_tokens"]
    if api_build_tokens:
        by_week["grok-build"] = by_week.get("grok-build", 0.0) + api_build_tokens
        by_included["grok-build"] = max(
            0.0, by_included.get("grok-build", 0.0) + api_build_tokens - extra_api_build)

    by_today: dict[str, float] = defaultdict(float)
    t0, t1 = today_start, today_end or now
    if t0 is not None:
        for ev in evs:
            if in_span(ev["_epoch"], t0, t1):
                by_today[ev["_product"]] += ev["_tokens"]

    week_total = sum(by_week.values())
    today_total = sum(by_today.values())
    wstart_et = wstart.astimezone(TZ)
    wend_et = wend.astimezone(TZ)
    source = (
        f"this week is the live reset-to-reset window {et(wstart)} to {et(wend)}; "
        f"Grok Bot (and other non-Build) tokens from stored grok.com billing items "
        f"(non-free); Grok Build from the Management API on complete ET days"
    )
    if api_build_days:
        source += f" ({', '.join(sorted(api_build_days))})"
    source += " and billing items for partial or missing days"

    days30 = 0.0
    days30_note = ""
    if live_tokens:
        days30 = float(sum(live_tokens.values()))
        if range_start and range_end:
            days30_note = (
                f"{fmt_tokens(days30)} is the last {(range_end - range_start).days + 1} days "
                f"({range_start.isoformat()} to {range_end.isoformat()} ET) from grok.com "
                f"query-daily-usage — the Total on the site, not this week"
            )
        else:
            days30_note = f"{fmt_tokens(days30)} is the query-daily-usage range total on grok.com, not this week"

    return {
        "week_total": week_total,
        "build": float(by_week.get("grok-build") or 0),
        "bot": float(by_week.get("grok-bot") or 0),
        "today_total": today_total,
        "today_build": float(by_today.get("grok-build") or 0),
        "today_bot": float(by_today.get("grok-bot") or 0),
        "by_product": dict(by_week),
        "included_by_product": dict(by_included),
        "source": source,
        "days30": days30,
        "days30_note": days30_note,
        "api_build_days": sorted(api_build_days),
    }


# Billing-event usage types that are NOT drawn from the weekly included allowance.
# "free" is free; "credits" is the credit pool and "on_demand" is paid extra usage.
# Both of those carry a dollar cost (or none) of their own and must never be used
# as weights for the weekly included percent: once the allowance hits 100% every
# later event is one of these, and a cost weight made the whole week land in the
# one day that had paid events (fixed 2026-12-07).
NON_INCLUDED_USAGE_TYPES = ("free", "credits", "on_demand")


def event_usage_type(ev) -> str:
    """Lower-case usage_type of a billing event (sqlite Row or dict)."""
    try:
        v = ev["usage_type"]
    except (KeyError, IndexError, TypeError):
        try:
            v = ev.get("usage_type")
        except AttributeError:
            v = None
    return (v or "").lower()


def counts_against_included(ev) -> bool:
    """True when the event draws from the weekly included allowance."""
    return event_usage_type(ev) not in NON_INCLUDED_USAGE_TYPES


def build_week_model(live, buckets, token_by, included_by, products, now: datetime,
                     event_rows=None, event_stats=None, week_complete: bool = False,
                     y_unit: str | None = None) -> dict:
    """Allocate the live weekly % across the 7 reset-time days.

    When billing events are available, each event is bucketed by its timestamp
    into the reset-to-reset day (exactly 24h from the live resetsAt). Each
    product is scaled separately: that day's tokens (or cost weight) times
    this week's % per token for that product, so Build days sum to Build
    weekly % and Bot days sum to Bot weekly %. Those bars are marked exact.
    If the events call fails, daily-point weights use the same per-product
    rates when usage-status is available.
    """
    n = len(buckets)
    per = [{p: 0.0 for p in products} for _ in range(n)]
    estimated = True
    weight_name = "included tokens" if included_by else "tokens"
    event_stats = dict(event_stats or {})
    unit = (y_unit or "pct").lower()
    if unit not in ("pct", "tokens"):
        unit = "pct"

    used_events = []
    if event_rows:
        for ev in event_rows:
            ut = (ev["usage_type"] or "").lower()
            if ut == "free":
                continue
            # Weekly-percent mode: only events that draw from the included
            # allowance carry weight. Token mode shows every token used.
            if unit != "tokens" and ut in NON_INCLUDED_USAGE_TYPES:
                continue
            ts = _parse_ts(ev["event_time"]) or (datetime.fromtimestamp(ev["event_epoch"], tz=timezone.utc) if ev["event_epoch"] else None)
            if ts is None:
                continue
            i = assign_event_to_bucket(ts, buckets)
            if i is None:
                continue
            used_events.append(ev)
        # Prefer a real included/contracted cost weight when the events carry one.
        cost_sum = 0.0
        for ev in used_events:
            inc = ev["included_cost"] if ev["included_cost"] is not None else None
            c = ev["contracted"] if ev["contracted"] is not None else 0.0
            cost_sum += (inc if inc else 0.0) or 0.0
        contracted_sum = sum((ev["contracted"] or 0.0) for ev in used_events)
        included_cost_sum = sum((ev["included_cost"] or 0.0) for ev in used_events if ev["included_cost"] is not None)
        # Token-mode charts must use token counts. A few events can carry a
        # leftover contracted cost of a few dollars and would otherwise become
        # the only bar heights (near zero) for weeks with no official %.
        use_cost = unit != "tokens" and (included_cost_sum > 0 or contracted_sum > 0)
        if use_cost:
            weight_name = "event included cost" if included_cost_sum > 0 else "event contracted cost"
            for ev in used_events:
                i = assign_event_to_bucket(_parse_ts(ev["event_time"]), buckets)
                if i is None:
                    continue
                w = (ev["included_cost"] if included_cost_sum > 0 and ev["included_cost"] else None)
                if not w:
                    w = ev["contracted"] or 0.0
                prod = ev["product"] or "?"
                per[i].setdefault(prod, 0.0)
                per[i][prod] += w
        else:
            weight_name = "included event tokens"
            for ev in used_events:
                i = assign_event_to_bucket(_parse_ts(ev["event_time"]), buckets)
                if i is None:
                    continue
                prod = ev["product"] or "?"
                per[i].setdefault(prod, 0.0)
                per[i][prod] += ev["tokens"] or 0.0
        if any(sum(row.values()) for row in per):
            estimated = False
            event_stats["used_events"] = len(used_events)
            event_stats["contracted_sum_dollars"] = contracted_sum
            event_stats["included_cost_sum_dollars"] = included_cost_sum
            event_stats["token_sum"] = sum((ev["tokens"] or 0.0) for ev in used_events)
            event_stats["weight_name"] = weight_name

    if estimated:
        src = included_by or token_by
        for (day, prod), val in (src or {}).items():
            i = assign_day_to_bucket(day, buckets)
            if i is None:
                continue
            if prod not in per[i]:
                per[i][prod] = 0.0
            per[i][prod] += val

    now = now.astimezone(timezone.utc)
    current_i = next((i for i, b in enumerate(buckets) if b["start"] <= now < b["end"]), None)
    if week_complete:
        # A finished past week has no "today": draw every day as complete.
        current_i = None
    elif current_i is None and buckets:
        if now < buckets[0]["start"]:
            current_i = 0
        elif now >= buckets[-1]["end"]:
            current_i = len(buckets) - 1

    week_pct = float((live or {}).get("pct") or 0)
    budget_cents = float((live or {}).get("budget_cents") or 0)
    used_cents = float((live or {}).get("used_cents") or 0)
    # Weight only elapsed buckets (through today). Each product is scaled with
    # its own rate so Build day % sums to Build weekly % (and Bot likewise),
    # instead of splitting a day's total % by token share (which ignored that
    # a Build token costs more than a Bot token).
    last_used = current_i if current_i is not None else n - 1
    elapsed = list(range(0, last_used + 1)) if last_used is not None else []
    totals = [sum(per[i].values()) for i in range(n)]
    elapsed_weight = sum(totals[i] for i in elapsed) or 0.0
    day_pct = [0.0] * n
    day_split = [{p: 0.0 for p in per[i]} for i in range(n)]
    week_tok_by: dict = defaultdict(float)
    for i in elapsed:
        for p, v in per[i].items():
            week_tok_by[p] += float(v or 0)
    rates = weekly_product_rates(live, week_tok_by)
    if unit == "tokens":
        # Raw token stacks; do not pretend these are a share of the weekly budget.
        for i in elapsed:
            day_pct[i] = totals[i]
            for p, v in per[i].items():
                day_split[i][p] = float(v or 0.0)
        week_token_total = sum(day_pct)
        ideal = (week_token_total / n) if n else 0.0
    elif rates and budget_cents:
        for i in elapsed:
            for p, v in per[i].items():
                r = rates.get(p) or (rates.get("other") if p not in ("grok-build", "grok-bot") else None)
                if not r or not v:
                    continue
                day_split[i][p] = float(v) * r["pct_per_token"]
            day_pct[i] = sum(day_split[i].values())
        ideal = 100.0 / 7.0
    elif week_pct and elapsed_weight:
        for i in elapsed:
            day_pct[i] = week_pct * (totals[i] / elapsed_weight)
            if totals[i]:
                for p, v in per[i].items():
                    day_split[i][p] = day_pct[i] * (v / totals[i])
        ideal = 100.0 / 7.0
    elif elapsed_weight:
        # No live weekly %: show raw token share of the week so far (still estimated).
        for i in elapsed:
            day_pct[i] = 100.0 * (totals[i] / elapsed_weight)
            if totals[i]:
                for p, v in per[i].items():
                    day_split[i][p] = day_pct[i] * (v / totals[i])
        ideal = 100.0 / 7.0
    else:
        ideal = 100.0 / 7.0
    used_before = sum(day_pct[i] for i in range(current_i)) if current_i else 0.0
    days_left = n - current_i if current_i is not None else 0
    adjusted = ((100.0 - used_before) / days_left) if days_left else 0.0
    cumulative = []
    running = 0.0
    for i in range(n):
        running += day_pct[i]
        cumulative.append(running)

    by_cents = (live or {}).get("by_product_cents") or {}
    legend = []
    for p in ("grok-build", "grok-bot", "grok-api"):
        cents = by_cents.get(p)
        pct = (100.0 * cents / budget_cents) if cents is not None and budget_cents else None
        legend.append({"product": p, "cents": cents, "pct": pct, "dollars": cents_to_dollars(cents) if cents is not None else None})

    day_targets = []
    used_so_far = 0.0
    for i in range(n):
        if unit == "tokens":
            day_targets.append(ideal)
        else:
            left = n - i
            day_targets.append(((100.0 - used_so_far) / left) if left else 0.0)
            used_so_far += day_pct[i]

    today_pct = day_pct[current_i] if current_i is not None else 0.0
    # Today's own target is the same adjusted number as day_targets[today]; the
    # bar color, the white tick and the "End today" header all use it.
    today_target = day_targets[current_i] if current_i is not None else 0.0
    left_today = today_target - today_pct
    # If today ended right now: leftover weekly budget (including today's
    # partial usage) spread over the day-slots after today only. Hidden when
    # there is no current day, no future days, or the chart is in tokens.
    future_days = (n - current_i - 1) if current_i is not None else 0
    if unit == "tokens" or not future_days:
        if_ended_now = None
    else:
        if_ended_now = (100.0 - (used_before + today_pct)) / future_days
    today_end = buckets[current_i]["end"] if current_i is not None else None
    today_start = buckets[current_i]["start"] if current_i is not None else None
    time_left = (today_end - now).total_seconds() if today_end else 0
    reset_in = (buckets[-1]["end"] - now).total_seconds() if buckets else 0

    return {
        "buckets": buckets,
        "day_pct": day_pct,
        "day_split": day_split,
        "cumulative": cumulative,
        "current_i": current_i,
        "ideal": ideal,
        "adjusted": adjusted,
        "day_targets": day_targets,
        "today_target": today_target,
        "used_before": used_before,
        "days_left": days_left,
        "future_days": future_days,
        "if_ended_now": if_ended_now,
        "estimated": estimated,
        "weight_name": weight_name,
        "week_pct": week_pct,
        "used_cents": used_cents,
        "budget_cents": budget_cents,
        "legend": legend,
        "today_pct": today_pct,
        "left_today": left_today,
        "today_start": today_start,
        "today_end": today_end,
        "time_left_s": time_left,
        "reset_in_s": reset_in,
        "plan": (live or {}).get("plan"),
        "event_stats": event_stats if not estimated else event_stats,
        "y_unit": unit,
        "week_complete": bool(week_complete),
        "no_usage": not any(totals),
    }



def week_tank_caption(model: dict) -> str:
    """One or two sentences for the week-chart note about navy tank bars."""
    adj = float(model.get("adjusted") or 0.0)
    ended = model.get("if_ended_now")
    text = f"Today has a translucent navy bar at today's Adjusted target ({adj:.1f}%)."
    if ended is None:
        return text + " Remaining days, when shown, use a navy bar at that same Adjusted target."
    return (
        text
        + " Remaining days stay at that height while today is under, and drop to the "
        + f"light green If today ended now line ({ended:.1f}%) when today is over. "
        + "That line is the leftover weekly budget, counting today's usage so far, "
        + "spread over the days after today."
    )


def future_tank_height(adjusted: float, if_ended_now) -> float:
    """Navy bar height for days after today.

    Stays at the Adjusted target while today is under (the green line sits
    above the tanks). Drops to the If today ended now value when today is
    over, because that leftover cannot be unspent. Never goes below zero.
    """
    adj = float(adjusted or 0.0)
    if if_ended_now is not None and float(if_ended_now) < adj:
        return max(float(if_ended_now), 0.0)
    return adj


def mpl_no_mathtext(artists) -> None:
    """Turn off matplotlib mathtext for chart text, so a pair of dollar signs in a
    dollar amount (e.g. "$20.19 ... $13.21") is shown literally instead of being
    read as math (which drops the $ and italicises the words between them).
    Uses Text.set_parse_math (matplotlib 3.6+); on older matplotlib it escapes
    each $ as \\$ instead. Safe to call with None or a list of artists."""
    if artists is None:
        return
    if not isinstance(artists, (list, tuple)):
        artists = [artists]
    for art in artists:
        if art is None:
            continue
        setter = getattr(art, "set_parse_math", None)
        if callable(setter):
            setter(False)
        else:
            try:
                t = art.get_text()
                art.set_text(t.replace("\\$", "$").replace("$", "\\$"))
            except Exception:
                pass


def mpl_fig_dollar_safe(fig) -> None:
    """Disable mathtext on every text artist of a chart: titles, axis labels,
    tick labels, legend texts, annotations and figure texts."""
    try:
        from matplotlib.text import Text
        mpl_no_mathtext([t for t in fig.findobj(Text)])
    except Exception:
        pass


def fig_to_png(fig) -> bytes:
    mpl_fig_dollar_safe(fig)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=130, facecolor=fig.get_facecolor())
    return buf.getvalue()


def legend_above(ax, handles, max_cols: int = 6) -> None:
    """Put the legend outside the plot, just above the axes (under the title).

    One row when it fits (up to max_cols entries), otherwise as many columns as
    needed for two rows. The title is padded up by the legend's height so
    tall bars can never run into the legend and nothing overlaps the title.
    """
    handles = list(handles or [])
    if not handles:
        return
    n = len(handles)
    ncol = n if n <= max_cols else -(-n // 2)
    rows = -(-n // ncol)
    ax.legend(handles=handles, loc="lower center", bbox_to_anchor=(0.5, 1.0), ncol=ncol,
              fontsize=8, frameon=False, borderaxespad=0.4, columnspacing=1.4,
              handlelength=1.6, handletextpad=0.5)
    ax.set_title(ax.get_title(), pad=10 + 15 * rows)


WEEK_Y_STEPS = (1, 2, 5, 10, 15, 20, 25, 30, 40, 50, 60, 75, 100)
WEEK_Y_HEADROOM = 1.15   # the tallest drawn item sits at most at ~87% of the plot height
WEEK_LABEL_FRAC = 0.09   # room above a bar for its two-line value label, as a share of Y max


def week_chart_ymax(drawn_max: float, label_base_max: float = 0.0) -> float:
    """Y max for "This week's budget": the smallest nice step that fits.

    drawn_max is the tallest thing drawn on the chart (a stacked day bar, the
    Ideal line, the Adjusted line, the If today ended now line, a white
    per-day target tick). The result is
    the smallest value in WEEK_Y_STEPS that is >= drawn_max * WEEK_Y_HEADROOM
    and leaves room for the value label above the tallest bar
    (label_base_max + WEEK_LABEL_FRAC * ymax). The scale is capped at 100%;
    only if something drawn is above 100% does it grow past 100 (in steps of 10).
    """
    top = max(float(drawn_max or 0.0), 0.0)
    base = max(float(label_base_max or 0.0), 0.0)
    for step in WEEK_Y_STEPS:
        if step >= top * WEEK_Y_HEADROOM and step >= base + WEEK_LABEL_FRAC * step:
            return float(step)
    if top <= 100.0:
        return 100.0
    ymax = 10.0 * -(-(max(top * WEEK_Y_HEADROOM, (base) / (1 - WEEK_LABEL_FRAC))) // 10)
    return float(ymax)


def _grow_ymax_for_labels(ymax: float, base: float, lines: int) -> float:
    """Raise the week-chart Y max (nice steps) so `lines` text lines fit above `base`."""
    per_line = 0.036
    need = base + (lines + 0.6) * per_line * ymax
    guard = 0
    while ymax < need and guard < 40:
        nxt = next((st for st in WEEK_Y_STEPS if st > ymax), None)
        ymax = float(nxt) if nxt is not None else ymax + 10.0
        need = base + (lines + 0.6) * per_line * ymax
        guard += 1
    return float(ymax)


def week_chart_token_ymax(drawn_max: float, label_base_max: float = 0.0) -> float:
    """Y max for a token week chart: the smallest 1/2/5 * 10^k that fits."""
    top = max(float(drawn_max or 0.0), 0.0)
    base = max(float(label_base_max or 0.0), 0.0)
    need = max(top * WEEK_Y_HEADROOM, (base / (1 - WEEK_LABEL_FRAC)) if base else 0.0, 1.0)
    exp = 0
    n = need
    while n >= 10:
        n /= 10.0
        exp += 1
    while n < 1 and exp > 0:
        n *= 10.0
        exp -= 1
    for step in (1, 2, 5, 10):
        cand = step * (10 ** exp)
        if cand >= need:
            return float(cand)
    return float(10 * (10 ** exp))


def chart_week_budget(model: dict):
    """This week's budget: one bar per 24h day starting at the reset time."""
    apply_dark_rc()
    fig, ax = plt.subplots(figsize=(11.4, 5.0))
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    buckets = model["buckets"]
    n = len(buckets)
    x = list(range(n))
    ideal = model["ideal"]
    current_i = model["current_i"]
    width = 0.62
    unit = (model.get("y_unit") or "pct").lower()
    token_mode = unit == "tokens"

    # Highlight the current day.
    if current_i is not None:
        ax.axvspan(current_i - 0.5, current_i + 0.5, color="#2a2a18", zorder=0)

    # Today and remaining days: a translucent navy "tank" bar. Today stays
    # at the Adjusted target. Future days stay at Adjusted while today is
    # under that target, and drop to the If today ended now value when
    # today is over (that leftover cannot be unspent). Past days have none.
    adj = model["adjusted"] or ideal
    ended = model.get("if_ended_now")
    if current_i is not None and not token_mode:
        for i in range(current_i, n):
            if i > current_i:
                height = future_tank_height(adj, ended)
            else:
                height = adj
            if height > 0:
                ax.bar(i, height, width=width, color=WEEK_TARGET_BAR, alpha=0.45,
                       edgecolor=WEEK_TARGET_EDGE, linewidth=0.8, zorder=2)

    # Used / current days: the WHOLE bar is green if the day stayed at or
    # under its own adjusted target, or red if it went over. Exactly two
    # shades: dark = Build, light = Bot. Each day's target is
    # (100 - week % used at the start of that day) / days left including it.
    hatch = "///" if model.get("estimated") else None
    day_targets = list(model.get("day_targets") or [])
    if len(day_targets) < n:
        used_so_far = 0.0
        day_targets = []
        for i in range(n):
            left = n - i
            day_targets.append(((100.0 - used_so_far) / left) if left else 0.0)
            used_so_far += (model["day_pct"][i] if i < len(model["day_pct"]) else 0.0)
    drawn_max = 0.0       # tallest bar / tick actually drawn (for the Y scale)
    pending_labels = []   # (day index, y, text) bar value labels, placed after extras
    included_top = [0.0] * n
    label_base_max = 0.0  # highest value-label baseline
    for i in range(n):
        if current_i is not None and i > current_i:
            continue
        total = model["day_pct"][i]
        target = day_targets[i]
        if current_i is not None and i == current_i and model.get("today_target") is not None:
            target = float(model["today_target"])  # same number as the End today header
        over_target = (not token_mode) and total > target + 1e-9
        dark, light = (WEEK_OVER_BUILD, WEEK_OVER_BOT) if over_target else (WEEK_BUILD, WEEK_BOT)
        split = model["day_split"][i] or {}
        build = split.get("grok-build") or 0.0
        extras = {"grok-chat": 0.0, "cursor": 0.0}
        for p, v in split.items():
            k = fold_stack_product(p)
            if k in extras:
                extras[k] += float(v or 0)
        rest = max(total - build - sum(extras.values()), 0.0)
        bot_part = min(float(split.get("grok-bot") or 0.0), rest)
        other_part = max(rest - bot_part, 0.0)
        if bot_part == 0.0 and not split:
            bot_part, other_part = rest, 0.0  # no split known: keep the old light segment
        y = 0.0
        # Like Build (dark) / Bot (light), Chat and Cursor switch from their green
        # shade to their own red shade on an over-target day. Other stays grey.
        chat_col, cur_col = (WEEK_OVER_CHAT, WEEK_OVER_CURSOR) if over_target else (WEEK_CHAT, WEEK_CURSOR)
        segs = [(build, dark), (bot_part, light),
                (extras["grok-chat"], chat_col), (extras["cursor"], cur_col), (other_part, WEEK_OTHER)]
        for val, col in segs:
            if val > 0:
                ax.bar(i, val, width=width, bottom=y, color=col,
                       hatch=hatch, edgecolor=BG, linewidth=0.4, zorder=3)
                y += val
        if current_i is not None and i == current_i:
            ax.bar(i, max(y, 0.01), width=width + 0.06, bottom=0,
                   fill=False, edgecolor=WEEK_TODAY_EDGE, linewidth=1.6, zorder=4)
        # Past days and today: a short white tick at that day's own target
        # (for today, the same number as the "End today" header).
        if not token_mode and (current_i is None or i <= current_i):
            tick = width * 0.42
            ax.plot([i - tick, i + tick], [target, target],
                    color="#f4f0e6", linewidth=1.6, zorder=7, solid_capstyle="butt")

        if total or (current_i is not None and i <= current_i):
            bot = model["day_split"][i].get("grok-bot") or 0
            if token_mode:
                label = fmt_tokens(total)
                extra = []
                if build:
                    extra.append(f"Bld {fmt_tokens(build)}")
                if bot:
                    extra.append(f"Bot {fmt_tokens(bot)}")
                if extras["grok-chat"] > 0:
                    extra.append(f"Chat {fmt_tokens(extras['grok-chat'])}")
                if extras["cursor"] > 0:
                    extra.append(f"Cur {fmt_tokens(extras['cursor'])}")
            else:
                label = f"{total:.1f}%"
                extra = []
                if build:
                    extra.append(f"Bld {build:.1f}")
                if bot:
                    extra.append(f"Bot {bot:.1f}")
                if extras["grok-chat"] >= 0.05:
                    extra.append(f"Chat {extras['grok-chat']:.1f}")
                if extras["cursor"] >= 0.05:
                    extra.append(f"Cur {extras['cursor']:.1f}")
            if extra:
                label += "\n" + "  ".join(extra)
            label_y = max(y, total, (0.0 if token_mode else target))
            # Drawn later, after any extra (paid / credit-pool) segments are
            # stacked on top, so the label sits above the whole stack.
            pending_labels.append((i, label_y, label))
        drawn_max = max(drawn_max, y, total, target)
        included_top[i] = max(y, total)

    if token_mode:
        if ideal:
            ax.axhline(ideal, color=WEEK_IDEAL, linestyle="--", linewidth=1.4, zorder=6)
    else:
        ax.axhline(ideal, color=WEEK_IDEAL, linestyle="--", linewidth=1.4, zorder=6)
        # Adjusted applies from today through the remaining future days only.
        if model["days_left"] and current_i is not None:
            adj = model["adjusted"]
            ax.plot([current_i - 0.5, n - 0.5], [adj, adj],
                    color=WEEK_ADJUSTED, linestyle="-", linewidth=1.5, zorder=6, solid_capstyle="butt")
        elif model["days_left"]:
            ax.axhline(model["adjusted"], color=WEEK_ADJUSTED, linestyle="-", linewidth=1.5, zorder=6)
        # Light green line across future days only (the day after today
        # through week end). Hidden when if_ended_now is None.
        if ended is not None and current_i is not None:
            ax.plot([current_i + 0.5, n - 0.5], [ended, ended],
                    color=WEEK_ENDED_NOW, linestyle="-", linewidth=1.5,
                    zorder=6, solid_capstyle="butt")

    # Extra usage (paid on-demand + credit pool) stacked on top of each day's
    # included bar. Same % axis: dollars / the week's included $ budget * 100.
    # It never changes the included bars, targets, ticks, lines or colors.
    extra_days = model.get("extra_days") or {}
    extra_top = list(included_top)
    extra_cum = []
    extra_label_lines = []   # (day index, [(text, color), ...]) dollar labels above the stack
    if (not token_mode) and extra_days.get("has_extra"):
        pp = list(extra_days.get("paid_pct") or [])
        cp = list(extra_days.get("credit_pct") or [])
        pd_ = list(extra_days.get("paid_dollars") or [])
        cd_ = list(extra_days.get("credit_dollars") or [])
        run = 0.0
        for i in range(n):
            pv = pp[i] if i < len(pp) else 0.0
            cv = cp[i] if i < len(cp) else 0.0
            pdl = pd_[i] if i < len(pd_) else 0.0
            cdl = cd_[i] if i < len(cd_) else 0.0
            run += pdl + cdl
            extra_cum.append(run)
            base = included_top[i]
            y = base
            if pv > 0:
                ax.bar(i, pv, width=width, bottom=y, color=EXTRA_PAID_COLOR,
                       edgecolor=BG, linewidth=0.4, zorder=3)
                y += pv
            if cv > 0:
                ax.bar(i, cv, width=width, bottom=y, color=EXTRA_CREDIT_COLOR,
                       hatch=EXTRA_CREDIT_HATCH, edgecolor="#8b6fc0", linewidth=0.4, zorder=3)
                y += cv
            extra_top[i] = y
            drawn_max = max(drawn_max, y)
            texts = []
            if cdl > 0.005:
                texts.append(("+" + fmt_dollars(cdl) + " credit", "#d9c2f5"))
            if pdl > 0.005:
                texts.append(("+" + fmt_dollars(pdl) + " paid", "#b695ee"))
            if texts:
                extra_label_lines.append((i, texts))

    default_title = "This week's tokens" if token_mode else "This week's budget"
    ax.set_ylabel("Tokens" if token_mode else "% of weekly limit")
    ax.set_title(model.get("chart_title") or default_title)
    ax.set_xticks(x)
    xticks = []
    for i, b in enumerate(buckets):
        if token_mode:
            cum = fmt_tokens(model["cumulative"][i])
        else:
            cum = f"{model['cumulative'][i]:.1f}%"
        tick = f"{b['label']}\n{cum}"
        if extra_cum and (extra_cum[i] > 0.005):
            tick += f"\n+{fmt_dollars(extra_cum[i])} extra"
        xticks.append(tick)
    ax.set_xticklabels(xticks, fontsize=8)

    # Bar value labels: above the included bar, or above the extra segments
    # stacked on it.
    for i, label_y, label in pending_labels:
        top = max(label_y, extra_top[i])
        ax.text(i, top, label, ha="center", va="bottom", fontsize=7, color=FG, zorder=5)
        label_base_max = max(label_base_max, top)
    # Extra dollar labels sit above the stack (and above the bar's own % label
    # when it has one). Reserve room for them before choosing the Y max.
    label_days = {i for i, _y, _l in pending_labels}
    # Auto-scale to what is drawn: bars, white ticks (past days and today),
    # Ideal, Adjusted, and the If today ended now line. Future days'
    # day_targets are not drawn (the last day's can be 100%), so they no
    # longer force a 0-100 axis.
    if token_mode:
        drawn_max = max(drawn_max, ideal or 0.0)
        ymax = week_chart_token_ymax(drawn_max, label_base_max)
    else:
        ended_h = ended if (ended is not None and ended > 0) else 0.0
        drawn_max = max(drawn_max, ideal, (model["adjusted"] or 0.0) if model["days_left"] else 0.0, ended_h)
        ymax = week_chart_ymax(drawn_max, label_base_max)
        for i, texts in extra_label_lines:
            need_lines = len(texts) + (2 if i in label_days else 0)
            ymax = _grow_ymax_for_labels(ymax, extra_top[i], need_lines)
    ax.set_ylim(0, ymax)
    # Reposition bar labels with a small gap now that Y max is known.
    gap = ymax * 0.015
    if token_mode:
        for t in list(ax.texts):
            x_t, y_t = t.get_position()
            t.set_position((x_t, y_t + gap))
    for i, texts in extra_label_lines:
        # Pixel offsets keep the dollar labels snug above the stack and above
        # the day's own % label (about 12 px per label line).
        own_lines = 0
        if i in label_days:
            own_lines = len(next(l for j, _y, l in pending_labels if j == i).split("\n"))
        base_px = 4 + own_lines * 12
        # texts are ordered top segment first (credit) then paid; draw bottom-up
        for k, (txt, col) in enumerate(reversed(texts)):
            mpl_no_mathtext(ax.annotate(txt, xy=(i, extra_top[i]), xytext=(0, base_px + k * 11),
                        textcoords="offset points", ha="center", va="bottom",
                        fontsize=6.8, color=col, zorder=8, fontweight="bold",
                        annotation_clip=False))
    ax.set_xlim(-0.6, n - 0.4)
    ax.grid(True, axis="y", alpha=0.35)
    handles = [
        Patch(facecolor=WEEK_BUILD, edgecolor=BG, label="Grok Build"),
        Patch(facecolor=WEEK_BOT, edgecolor=BG, label="Grok Bot"),
    ]
    # Chat / Cursor legend entries always; Other only when this week has it.
    seen = {"grok-chat": False, "cursor": False, "other": False}
    for i in range(n):
        split = model["day_split"][i] if i < len(model["day_split"]) else {}
        for p, v in (split or {}).items():
            k = fold_stack_product(p)
            if k in seen and k not in ("grok-build", "grok-bot") and float(v or 0) > 0:
                if p in ("grok-build", "grok-bot"):
                    continue
                seen[k] = True
    for k, col, lab in (("grok-chat", WEEK_CHAT, "Grok Chat"),
                        ("cursor", WEEK_CURSOR, "Cursor"),
                        ("other", WEEK_OTHER, "Other")):
        if seen[k] or k in STACK_ALWAYS_LEGEND:
            handles.append(Patch(facecolor=col, edgecolor=BG, label=lab))
    if token_mode:
        if ideal:
            handles.append(Line2D([0], [0], color=WEEK_IDEAL, linestyle="--", linewidth=1.4,
                                  label=f"Even pace  {fmt_tokens(ideal)}"))
        ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _p: fmt_tokens(v) if v else "0"))
    else:
        handles += [
            Patch(facecolor=WEEK_OVER_BUILD, edgecolor=BG, label="Build over target"),
            Patch(facecolor=WEEK_OVER_BOT, edgecolor=BG, label="Bot over target"),
            Patch(facecolor=WEEK_OVER_CHAT, edgecolor=BG, label="Chat over target"),
            Patch(facecolor=WEEK_OVER_CURSOR, edgecolor=BG, label="Cursor over target"),
            Line2D([0], [0], color=WEEK_IDEAL, linestyle="--", linewidth=1.4, label=f"Ideal  {ideal:.1f}%"),
        ]
        if model["days_left"]:
            handles.append(Line2D([0], [0], color=WEEK_ADJUSTED, linestyle="-", linewidth=1.5,
                                  label=f"Adjusted  {model['adjusted']:.1f}%"))
        if ended is not None:
            handles.append(Line2D([0], [0], color=WEEK_ENDED_NOW, linestyle="-", linewidth=1.5,
                                  label=f"If today ended now  {ended:.1f}%"))
    if (not token_mode) and extra_days.get("has_extra"):
        if extra_days.get("paid_total", 0) > 0.005:
            handles.append(Patch(facecolor=EXTRA_PAID_COLOR, edgecolor=BG, label="Paid extra"))
        if extra_days.get("credit_total", 0) > 0.005:
            handles.append(Patch(facecolor=EXTRA_CREDIT_COLOR, edgecolor="#8b6fc0",
                                 hatch=EXTRA_CREDIT_HATCH, label="Credit pool"))
    legend_above(ax, handles)
    fig.tight_layout()
    cap = extra_note_sentence(extra_days) if (not token_mode) else ""
    if token_mode and extra_days and (extra_days.get("paid_total", 0) > 0.005 or extra_days.get("credit_total", 0) > 0.005):
        bits = []
        for i, b in enumerate(buckets):
            v = extra_days["paid_dollars"][i] + extra_days["credit_dollars"][i]
            if v > 0.005:
                bits.append(f"{b['label']} {fmt_dollars(v)}")
        cap = ("Extra paid / credit-pool usage this week (" + ", ".join(bits) + ") is not stacked here: "
               "this week's chart is in tokens because no official weekly % was stored for it.")
    if cap:
        import textwrap
        lines = textwrap.wrap(cap, 165)
        fig.tight_layout(rect=(0, 0.028 * len(lines) + 0.005, 1, 1))
        mpl_no_mathtext(fig.text(0.5, 0.006, "\n".join(lines), ha="center", va="bottom", fontsize=7,
                                color="#b9b7b4"))
    return fig


# Stack segments for Tokens per day / Dollars per day (and the extra segments on
# This week's budget). Grok Chat and Cursor get their own segment; anything else
# is "other". A segment and its legend entry are drawn only when it has data.
STACK_ORDER = ("grok-build", "grok-bot", "grok-chat", "cursor", "other")
STACK_LABELS = {"grok-build": "Grok Build", "grok-bot": "Grok Bot", "grok-chat": "Grok Chat",
                "cursor": "Cursor", "other": "Other"}
STACK_COLORS = {"grok-build": WEEK_CARD_TEAL, "grok-bot": WEEK_CARD_ORANGE, "grok-chat": WEEK_CHAT,
                "cursor": STACK_CURSOR, "other": WEEK_OTHER}
# Grok Chat and Cursor always get a legend entry on every bar chart (even at zero
# in the window), so they are never mistaken for "Other". Other stays data-only.
STACK_ALWAYS_LEGEND = ("grok-chat", "cursor")
STACK_CSV = {"grok-build": "build", "grok-bot": "bot", "grok-chat": "chat", "cursor": "cursor", "other": "other"}


def fold_stack_product(product: str) -> str:
    p = (product or "").strip().lower().replace("_", "-").replace(" ", "-")
    if p == "grok-build":
        return "grok-build"
    if p == "grok-bot":
        return "grok-bot"
    if p in ("grok-chat", "chat"):
        return "grok-chat"
    if p == "cursor" or p.startswith("cursor-"):
        return "cursor"
    return "other"


def reset_day_buckets(wend: datetime, now: datetime | None = None, n: int = 30) -> list[dict]:
    """n consecutive 24h days on the live reset cadence, ending at the bucket that contains now."""
    now = now or datetime.now(timezone.utc)
    end = wend
    if now < end:
        while end - timedelta(days=1) > now:
            end -= timedelta(days=1)
    start = end - timedelta(days=n)
    buckets = []
    t = start
    while t < end - timedelta(seconds=1):
        b_end = min(t + timedelta(days=1), end)
        # Label with the ET calendar date the daytime of this 24h bucket falls on.
        mid = t + (b_end - t) / 2
        label = mid.astimezone(TZ).strftime("%b ") + str(mid.astimezone(TZ).day)
        buckets.append({"start": t, "end": b_end, "label": label})
        t = b_end
    return buckets


def compute_tokens_per_day(event_rows, live_tokens, buckets: list[dict],
                           included_only: bool = False) -> dict:
    """Reset-to-reset 24h token stacks (Build / Bot / Chat / Cursor / Other) for the Tokens per day chart.

    Prefers stored billing items (non-free) bucketed by each event's timestamp.
    Buckets with no events are filled from query-daily-usage points assigned by
    UTC noon into the same reset-time days. Names and totals are not invented.
    """
    rows = [
        {"start": b["start"], "end": b["end"], "label": b["label"],
         **{k: 0.0 for k in STACK_ORDER}, "total": 0.0,
         "source": ""}
        for b in buckets
    ]
    ev_used = False
    for ev in event_rows or []:
        ev = dict(ev)
        if (ev.get("usage_type") or "").lower() == "free":
            continue
        if included_only and not counts_against_included(ev):
            continue
        epoch = ev.get("event_epoch")
        if epoch is None:
            ts = _parse_ts(ev.get("event_time"))
            epoch = ts.timestamp() if ts else None
        if epoch is None:
            continue
        epoch = float(epoch)
        tokens = float(ev.get("tokens") or 0)
        if tokens == 0:
            continue
        stack = fold_stack_product(ev.get("product") or "")
        for row in rows:
            if row["start"].timestamp() <= epoch < row["end"].timestamp():
                row[stack] += tokens
                row["source"] = "billing-items"
                ev_used = True
                break
    if live_tokens:
        for (day, prod), tok in live_tokens.items():
            try:
                val = float(tok or 0)
            except (TypeError, ValueError):
                val = 0.0
            if val == 0:
                continue
            i = assign_day_to_bucket(day, buckets)
            if i is None:
                continue
            if rows[i]["source"] == "billing-items":
                continue
            rows[i][fold_stack_product(prod)] += val
            rows[i]["source"] = "query-daily-usage"
    for row in rows:
        row["total"] = sum(row[k] for k in STACK_ORDER)
    sources = sorted({r["source"] for r in rows if r["source"]})
    note = "reset-to-reset 24h days"
    if ev_used:
        note += " from stored billing items"
        if "query-daily-usage" in sources:
            note += " (gaps filled from query-daily-usage)"
    elif "query-daily-usage" in sources:
        note += " from query-daily-usage points assigned into reset-time buckets"
    start_l = rows[0]["label"] if rows else ""
    end_l = rows[-1]["label"] if rows else ""
    return {
        "rows": rows,
        "note": note,
        "title": f"Tokens per day ({start_l} to {end_l})" if rows else "Tokens per day",
        "source": " + ".join(sources),
    }


def compute_extra_usage(event_rows, od_total: float = 0.0) -> dict:
    """Usage that did not come from the weekly included allowance, from stored events.

    on_demand = paid extra usage (events carry their own dollar cost);
    credits = credit pool (events carry no cost; grok.com's daily contractedCost
    does price them, so credits $ = daily total minus on-demand event $).
    """
    out = {"ondemand_tokens": 0.0, "ondemand_dollars": 0.0, "ondemand_events": 0,
           "credits_tokens": 0.0, "credits_events": 0, "ondemand_products": set()}
    for ev in event_rows or []:
        ut = event_usage_type(ev)
        try:
            tok = float(ev["tokens"] or 0)
        except (KeyError, IndexError, TypeError, ValueError):
            tok = 0.0
        if ut == "on_demand":
            out["ondemand_tokens"] += tok
            try:
                out["ondemand_dollars"] += float(ev["contracted"] or 0)
            except (KeyError, IndexError, TypeError, ValueError):
                pass
            out["ondemand_events"] += 1
            try:
                out["ondemand_products"].add(ev["product"] or "?")
            except (KeyError, IndexError, TypeError):
                pass
        elif ut == "credits":
            out["credits_tokens"] += tok
            out["credits_events"] += 1
    out["ondemand_products"] = sorted(out["ondemand_products"])
    od_total = float(od_total or 0)
    out["total_dollars"] = od_total
    rest = od_total - out["ondemand_dollars"]
    out["credits_dollars"] = rest if (out["credits_tokens"] > 0 and rest > 0.005) else None
    return out


EXTRA_PAID_COLOR = "#9b6ee0"     # purple: paid on-demand extra, stacked on top of the included bar
EXTRA_CREDIT_COLOR = "#d9c2f5"   # light purple, hatched: credit-pool extra
EXTRA_CREDIT_HATCH = "xx"


def _utc_day(epoch: float) -> str:
    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime("%Y-%m-%d")


def _ev_get(ev, key):
    try:
        return ev[key]
    except (KeyError, IndexError, TypeError):
        try:
            return ev.get(key)
        except AttributeError:
            return None


def compute_extra_by_day(event_rows, buckets, daily_cost=None, budget_dollars: float = 0.0) -> dict:
    """Paid on-demand and credit-pool dollars per reset-aligned day, for stacking on
    the daily budget chart (added 2026-12-07 at James's request).

    Paid on-demand: each on_demand event carries its own dollar cost, so it is exact
    and bucketed by its own timestamp.
    Credit pool: credit events carry no cost. grok.com's daily contractedCost (UTC
    calendar days) prices them together with paid on-demand, so for each UTC day
    credit $ = daily contractedCost - paid on-demand event $ that UTC day. That UTC-day
    credit $ is spread over the credit events by their tokens and each event is put
    in its reset-aligned day, so a credit run that crosses a reset-day boundary is
    split where it happened. If a UTC day with credit events has no daily cost
    point, those credit tokens are left unpriced (never invented).
    Percent on the chart = dollars / the week's included $ budget * 100.
    """
    n = len(buckets)
    paid = [0.0] * n
    credit = [0.0] * n
    credit_tok = [0.0] * n
    unpriced_tok = 0.0
    cost_by_day: dict = defaultdict(float)
    for (day, _p), v in (daily_cost or {}).items():
        try:
            cost_by_day[day] += float(v or 0)
        except (TypeError, ValueError):
            pass
    od_by_utc: dict = defaultdict(float)
    cr_tok_by_utc: dict = defaultdict(float)
    evs = []
    for ev in event_rows or []:
        ut = event_usage_type(ev)
        if ut not in ("on_demand", "credits"):
            continue
        epoch = _ev_get(ev, "event_epoch")
        if epoch is None:
            ts = _parse_ts(_ev_get(ev, "event_time"))
            epoch = ts.timestamp() if ts else None
        if epoch is None:
            continue
        epoch = float(epoch)
        i = assign_event_to_bucket(datetime.fromtimestamp(epoch, tz=timezone.utc), buckets)
        if i is None:
            continue
        tok = float(_ev_get(ev, "tokens") or 0)
        if ut == "on_demand":
            c = float(_ev_get(ev, "contracted") or 0)
            paid[i] += c
            od_by_utc[_utc_day(epoch)] += c
        else:
            credit_tok[i] += tok
            cr_tok_by_utc[_utc_day(epoch)] += tok
            evs.append((i, epoch, tok))
    credit_usd_by_utc = {}
    for day, tok in cr_tok_by_utc.items():
        if tok <= 0:
            continue
        if day in cost_by_day:
            rest = cost_by_day[day] - od_by_utc.get(day, 0.0)
            credit_usd_by_utc[day] = max(rest, 0.0)
    for i, epoch, tok in evs:
        day = _utc_day(epoch)
        if day in credit_usd_by_utc and cr_tok_by_utc[day] > 0:
            credit[i] += credit_usd_by_utc[day] * tok / cr_tok_by_utc[day]
        else:
            unpriced_tok += tok
    budget = float(budget_dollars or 0)
    paid_pct = [(100.0 * v / budget) if budget else 0.0 for v in paid]
    credit_pct = [(100.0 * v / budget) if budget else 0.0 for v in credit]
    return {
        "paid_dollars": paid,
        "credit_dollars": credit,
        "credit_tokens": credit_tok,
        "paid_pct": paid_pct,
        "credit_pct": credit_pct,
        "paid_total": sum(paid),
        "credit_total": sum(credit),
        "unpriced_credit_tokens": unpriced_tok,
        "budget_dollars": budget,
        "has_extra": any(v > 0.005 for v in paid) or any(v > 0.005 for v in credit),
    }


def extra_note_sentence(x) -> str:
    """Plain sentence for the chart note saying how the extra segments are figured."""
    if not x or not x.get("has_extra"):
        if x and x.get("unpriced_credit_tokens"):
            return (f"Credit-pool usage ({fmt_tokens(x['unpriced_credit_tokens'])} tokens) has no grok.com daily cost "
                    "point, so it is not priced or drawn.")
        return ""
    bits = []
    if x["paid_total"] > 0.005:
        bits.append(f"paid extra {fmt_dollars(x['paid_total'])}")
    if x["credit_total"] > 0.005:
        bits.append(f"credit pool about {fmt_dollars(x['credit_total'])}")
    s = ("Extra usage on top of the included bars (outside the weekly allowance, not counted in the % under each day): "
         + ", ".join(bits) + ". ")
    s += ("Paid extra dollars are each paid event's own cost, placed on the reset-aligned day it happened. ")
    if x["credit_total"] > 0.005:
        s += ("Credit-pool events carry no cost, so their dollars are grok.com's daily cost minus the paid events "
              "of that UTC day, spread over the credit events by tokens. ")
    if x.get("unpriced_credit_tokens"):
        s += f"Credit-pool usage with no daily cost point ({fmt_tokens(x['unpriced_credit_tokens'])} tokens) is not drawn. "
    s += f"Heights use dollars divided by the week's included budget ({fmt_dollars(x['budget_dollars'])})."
    return s


def ondemand_sentence(ctx) -> str:
    """One plain sentence for the extra-usage note (all three renderers use it)."""
    ctx = ctx or {}
    od = float(ctx.get("ondemand_dollars") or 0)
    if not od:
        return ""
    base = f"On-demand cost (outside the weekly included usage) in this week: {fmt_dollars(od)}."
    x = ctx.get("extra_usage") or {}
    parts = []
    if x.get("ondemand_tokens"):
        seg = (f"paid on-demand {fmt_dollars(x['ondemand_dollars'])} for "
               f"{fmt_tokens(x['ondemand_tokens'])} tokens "
               f"({fmt_dollars(x['ondemand_dollars'] / (x['ondemand_tokens'] / 1e6))} per 1M")
        eff = ctx.get("token_efficiency") or {}
        inc = eff.get("bot_per_million")
        if x.get("ondemand_products") == ["grok-bot"] and inc and x["ondemand_dollars"] > 0:
            seg += f", {x['ondemand_dollars'] / (x['ondemand_tokens'] / 1e6) / inc:.1f}x the included Bot rate of {fmt_dollars(inc)} per 1M"
        parts.append(seg + ")")
    if x.get("credits_tokens"):
        seg = f"credit pool {fmt_tokens(x['credits_tokens'])} tokens"
        if x.get("credits_dollars"):
            seg = f"credit pool about {fmt_dollars(x['credits_dollars'])} for {fmt_tokens(x['credits_tokens'])} tokens"
        parts.append(seg)
    if parts:
        base += " Of that: " + "; ".join(parts) + "."
    return base


def week_estimate_reason(model) -> str:
    """Why daily bars are estimated, in plain words."""
    if (model or {}).get("no_usage"):
        return "no usage has been recorded yet this week, so there is nothing to split"
    return "billing events were not available"


def compute_ondemand_dollars(live_cost) -> float:
    """Sum contractedCost / on-demand dollars from query-daily-usage, if any."""
    total = 0.0
    for val in (live_cost or {}).values():
        try:
            total += float(val or 0)
        except (TypeError, ValueError):
            pass
    return total


ALLOWANCE_NOTE = (
    "Weekly allowance is fixed in dollars; tokens per dollar vary by model and caching "
    "(cached input is much cheaper)."
)


def _week_tokens_for_product(token_stats, product: str) -> float:
    """Tokens that drew from the weekly included allowance (credits and paid
    on-demand tokens are left out, so $ per token compares like with like)."""
    ts = token_stats or {}
    inc = ts.get("included_by_product")
    if inc is not None:
        return float(inc.get(product) or 0)
    by = ts.get("by_product") or {}
    if product in by:
        return float(by.get(product) or 0)
    if product == "grok-build":
        return float(ts.get("build") or 0)
    if product == "grok-bot":
        return float(ts.get("bot") or 0)
    return 0.0


def compute_token_efficiency(live, token_stats) -> dict:
    """Price per token for every product we can actually compute a rate for.

    Uses this week's tokens and live usage-status share of the weekly budget
    (product % × budget $ / product week tokens). Products without both a
    known $ and known tokens are omitted (never guessed). Grok Build and
    Grok Bot still appear as 'no usage yet' when that side has no tokens.
    Also returns $ per 1M, tokens per $1, tokens per 1%, and a Build-vs-Bot
    cost ratio when both sides exist.
    """
    live = live or {}
    ts = token_stats or {}
    budget_cents = float(live.get("budget_cents") or 0)
    by = live.get("by_product_cents") or {}
    if not budget_cents:
        return {}
    budget_d = cents_to_dollars(budget_cents)
    out: dict = {
        "note": ALLOWANCE_NOTE,
        "budget_dollars": budget_d,
        "price_title": "Price per token",
        "price_lines": [],
        "products": [],
    }

    products: list[str] = []
    for p in BUDGET_STACK:
        if p not in products:
            products.append(p)
    for p in by:
        if p not in products:
            products.append(p)

    def rate_line(name: str, tokens: float, cents) -> str | None:
        if cents is None or tokens <= 0:
            return None
        pct = 100.0 * float(cents) / budget_cents
        if pct <= 0:
            return None
        dollars = budget_d * (pct / 100.0)
        if dollars <= 0:
            return None
        per_pct = tokens / pct
        per_m = dollars / (tokens / 1_000_000.0)
        per_dollar = tokens / dollars
        return (
            f"{name}: {fmt_dollars(per_m)} per 1M tokens  ·  "
            f"$1 = {fmt_tokens(per_dollar)} tokens  "
            f"(1% = {fmt_tokens(per_pct)})"
        )

    for product in products:
        name = display_name(product)
        tokens = _week_tokens_for_product(ts, product)
        cents = by.get(product)
        core = product in ("grok-build", "grok-bot")
        line = rate_line(name, tokens, cents)
        if line is None:
            if core:
                out["price_lines"].append(f"{name}: no usage yet")
            continue
        # A single-digit token count (e.g. one API image) cannot support a
        # meaningful $ per 1M / tokens per $1 rate; leave those products out
        # rather than inventing a scale from a tiny sample.
        if (not core) and tokens < 10_000:
            continue
        pct = 100.0 * float(cents) / budget_cents
        dollars = budget_d * (pct / 100.0)
        rec = {
            "product": product,
            "name": name,
            "tokens": tokens,
            "pct": pct,
            "dollars": dollars,
            "tokens_per_pct": tokens / pct,
            "tokens_per_dollar": tokens / dollars,
            "per_million": dollars / (tokens / 1_000_000.0),
            "line": line,
        }
        out["products"].append(rec)
        out["price_lines"].append(line)
        if product == "grok-build":
            out["build_tokens"] = tokens
            out["build_pct"] = pct
            out["build_dollars"] = dollars
            out["build_tokens_per_pct"] = rec["tokens_per_pct"]
            out["build_per_million"] = rec["per_million"]
        elif product == "grok-bot":
            out["bot_tokens"] = tokens
            out["bot_pct"] = pct
            out["bot_dollars"] = dollars
            out["bot_tokens_per_pct"] = rec["tokens_per_pct"]
            out["bot_per_million"] = rec["per_million"]

    if out.get("build_per_million") and out.get("bot_per_million"):
        b, o = out["build_per_million"], out["bot_per_million"]
        if b > 0 and o > 0:
            if b > o:
                ratio = b / o
                out["ratio"] = ratio
                out["ratio_label"] = f"Build costs {ratio:.1f}x Bot per token"
            elif o > b:
                ratio = o / b
                out["ratio"] = ratio
                out["ratio_label"] = f"Bot costs {ratio:.1f}x Build per token"
            else:
                out["ratio"] = 1.0
                out["ratio_label"] = "Build and Bot cost the same per token"
            out["price_ratio"] = out["ratio_label"]

    computed = [r["line"] for r in out["products"]]
    bits = list(computed)
    if out.get("price_ratio"):
        bits.append(out["price_ratio"])
    out["line"] = "  ·  ".join(bits)
    out["boxes"] = price_rate_boxes({"budget_cents": budget_cents}, out)
    return out if out.get("price_lines") or out.get("line") or out.get("boxes") else {}


def price_rate_boxes(live, eff) -> list[dict]:
    """Big summary boxes: weekly budget first, then one box per computable product rate."""
    boxes: list[dict] = []
    eff = eff or {}
    live = live or {}
    budget_d = eff.get("budget_dollars")
    if budget_d is None and live.get("budget_cents"):
        budget_d = cents_to_dollars(live["budget_cents"])
    if budget_d:
        boxes.append({
            "title": "Weekly budget",
            "value": fmt_dollars(budget_d),
            "sub": "this week's included allowance",
        })
    seen: set[str] = set()
    for rec in eff.get("products") or []:
        seen.add(rec["product"])
        boxes.append({
            "title": rec["name"],
            "value": f"{fmt_dollars(rec['per_million'])} per 1M tokens",
            "sub": (
                f"$1 = {fmt_tokens(rec['tokens_per_dollar'])} tokens"
                f"  ·  1% = {fmt_tokens(rec['tokens_per_pct'])}"
            ),
        })
    for product in ("grok-build", "grok-bot"):
        if product in seen:
            continue
        name = display_name(product)
        if any((line or "").startswith(name + ": no usage yet") for line in eff.get("price_lines") or []):
            boxes.append({"title": name, "value": "no usage yet", "sub": ""})
    return boxes


# ---- Current rate ($ per 1M tokens over the most recent ~15 minutes) -------------------
# The week figure above is a running average from the reset to now. The current rate
# compares two stored 5-minute weekly snapshots about 15 minutes apart: the change in
# the product's cents divided by the included-allowance tokens in billing events
# between those two snapshot times. Credits and on_demand events are never counted.
CURRENT_RATE_TARGET_S = 15 * 60       # window length we aim for
CURRENT_RATE_MIN_SPAN_S = 10 * 60     # shortest snapshot pair we accept
CURRENT_RATE_MAX_SPAN_S = 30 * 60     # longest (collector gap) we accept
CURRENT_RATE_MIN_TOKENS = 1_000_000   # fewer tokens than this: not meaningful
CURRENT_RATE_MIN_CENTS = 10           # snapshots are whole cents: under 10c is too coarse
CURRENT_RATE_STALE_S = 15 * 60        # newest snapshot older than this is called out
CURRENT_RATE_PRODUCTS = ("grok-build", "grok-bot")


def _current_rate_window_label(a: datetime, b: datetime, now: datetime | None = None) -> str:
    a = a.astimezone(TZ)
    b = b.astimezone(TZ)

    def hm(d: datetime, with_ampm: bool) -> str:
        s = d.strftime("%I:%M %p" if with_ampm else "%I:%M").lstrip("0")
        return s

    same_ampm = a.strftime("%p") == b.strftime("%p")
    text = f"{hm(a, not same_ampm)} – {hm(b, True)} ET"
    ref = (now or datetime.now(timezone.utc)).astimezone(TZ)
    if b.date() != ref.date():
        text = b.strftime("%b %d, ").replace(" 0", " ") + text
    return text


def compute_current_rate(conn, now: datetime | None = None) -> dict:
    """Rate over the newest ~15 minutes of stored snapshots. Never raises on thin data.

    Returns {"state": "ok"|"reset"|"nodata", "reason": str, "window_start", "window_end",
    "age_s", "label", "products": {product: {...}}}. Each product entry has a
    "state" of "rate", "few" (too little usage), "capped" (100% / credits / on_demand)
    or "reset", plus the numbers when there is a rate.
    """
    now = now or datetime.now(timezone.utc)
    rows = conn.execute(
        "SELECT id, fetched_at, week_start, used_cents, budget_cents, pct, by_product_json "
        "FROM weekly_snapshots ORDER BY id DESC LIMIT 60"
    ).fetchall()
    snaps = []
    for r in rows:
        fe = _parse_ts(r["fetched_at"])
        if fe is None:
            continue
        try:
            by = json.loads(r["by_product_json"] or "{}") or {}
        except (TypeError, ValueError):
            by = {}
        if not by and float(r["used_cents"] or 0) > 0:
            continue  # the collector now and then stores a snapshot with no by-product split; it says nothing about the rate
        snaps.append({
            "fe": fe, "ws": _parse_ts(r["week_start"]), "by": by,
            "used": r["used_cents"], "budget": r["budget_cents"], "pct": r["pct"],
        })
    out: dict = {"state": "nodata", "reason": "no stored snapshots yet", "products": {}}
    if not snaps:
        return out
    snaps.sort(key=lambda s: s["fe"])
    latest = snaps[-1]
    out["window_end"] = latest["fe"]
    out["age_s"] = max(0.0, (now - latest["fe"]).total_seconds())
    target = latest["fe"].timestamp() - CURRENT_RATE_TARGET_S

    def span(s):
        return (latest["fe"] - s["fe"]).total_seconds()

    cands = [s for s in snaps[:-1] if CURRENT_RATE_MIN_SPAN_S <= span(s) <= CURRENT_RATE_MAX_SPAN_S]
    same_week = [
        s for s in cands
        if (s["ws"] is None and latest["ws"] is None)
        or (s["ws"] is not None and latest["ws"] is not None and abs((s["ws"] - latest["ws"]).total_seconds()) < 2)
    ]
    if not same_week:
        if cands:
            out.update(state="reset", reason="week just reset")
        else:
            out.update(reason="no stored snapshot from about 15 minutes ago")
        return out
    first = min(same_week, key=lambda s: abs(s["fe"].timestamp() - target))
    t0, t1 = first["fe"].timestamp(), latest["fe"].timestamp()
    out["window_start"] = first["fe"]
    out["label"] = _current_rate_window_label(first["fe"], latest["fe"], now)
    out["state"] = "ok"
    out["reason"] = ""
    budget = float(latest["budget"] or 0)
    at_cap = bool(budget) and (
        float(latest["used"] or 0) >= budget or float(latest["pct"] or 0) >= 99.95
    )
    # tokens by product and usage type between the two snapshot times
    tok: dict = {}
    for r in conn.execute(
        "SELECT product, LOWER(COALESCE(usage_type, '')) AS ut, SUM(tokens) AS t FROM events "
        "WHERE event_epoch > ? AND event_epoch <= ? GROUP BY product, ut", (t0, t1)
    ):
        tok[(r["product"], r["ut"])] = float(r["t"] or 0)
    for prod in CURRENT_RATE_PRODUCTS:
        cents = float(latest["by"].get(prod) or 0) - float(first["by"].get(prod) or 0)
        inc = tok.get((prod, "included"), 0.0)
        paid = tok.get((prod, "on_demand"), 0.0)
        cred = tok.get((prod, "credits"), 0.0)
        rec = {"product": prod, "cents": cents, "tokens": inc, "paid_tokens": paid, "credit_tokens": cred}
        if cents < 0:
            rec.update(state="reset", reason="week just reset")
        elif at_cap or paid > 0 or cred > 0:
            bits = []
            if at_cap:
                bits.append("weekly allowance at 100%")
            if paid > 0:
                bits.append(f"{fmt_tokens(paid)} tokens of paid extra")
            if cred > 0:
                bits.append(f"{fmt_tokens(cred)} tokens from the credit pool")
            rec.update(state="capped", reason="; ".join(bits))
        elif inc < CURRENT_RATE_MIN_TOKENS or cents < CURRENT_RATE_MIN_CENTS or not budget:
            rec.update(state="few", reason=(
                f"{fmt_tokens(inc)} tokens and {fmt_dollars(max(cents, 0) / 100.0)} in the window; "
                f"needs about {fmt_tokens(CURRENT_RATE_MIN_TOKENS)} tokens"
            ))
        else:
            dollars = cents / 100.0
            pct = 100.0 * cents / budget
            rec.update(
                state="rate", dollars=dollars, pct=pct,
                per_million=dollars / (inc / 1_000_000.0),
                tokens_per_dollar=inc / dollars,
                tokens_per_pct=inc / pct,
            )
        out["products"][prod] = rec
    return out


def add_current_rate_boxes(eff: dict, cur: dict | None) -> None:
    """Append the "Current rate, last 15 min" boxes under the week-average boxes.

    The week-average boxes are not touched. A label box with the time window comes
    first, then one box for each of Grok Build and Grok Bot that already has a
    week box (so Build only appears once it has usage this week).
    """
    if not eff or not cur or not eff.get("boxes"):
        return
    eff["current_rate"] = cur
    state = cur.get("state")
    if state == "ok":
        sub = "newest stored 5-minute snapshots"
        if cur.get("age_s", 0) > CURRENT_RATE_STALE_S:
            sub += f"  ·  newest is {int(cur['age_s'] // 60)} min old"
        eff["boxes"].append({"title": "Current rate, last 15 min", "value": cur.get("label") or "", "sub": sub})
    else:
        eff["boxes"].append({
            "title": "Current rate, last 15 min",
            "value": "no rate yet",
            "sub": cur.get("reason") or "",
        })
    have = {rec["product"] for rec in eff.get("products") or []}
    for prod in CURRENT_RATE_PRODUCTS:
        if prod not in have:
            continue
        name = display_name(prod)
        rec = (cur.get("products") or {}).get(prod)
        title = f"{name}, current"
        if state != "ok" or not rec:
            eff["boxes"].append({"title": title, "value": "no rate yet", "sub": ""})
            continue
        st = rec["state"]
        if st == "rate":
            eff["boxes"].append({
                "title": title,
                "value": f"{fmt_dollars(rec['per_million'])} per 1M tokens",
                "sub": (
                    f"$1 = {fmt_tokens(rec['tokens_per_dollar'])} tokens"
                    f"  ·  1% = {fmt_tokens(rec['tokens_per_pct'])}"
                    f"  ·  {fmt_tokens(rec['tokens'])} tokens in window"
                ),
            })
        elif st == "few":
            eff["boxes"].append({"title": title, "value": "not enough recent usage", "sub": rec.get("reason") or ""})
        elif st == "capped":
            eff["boxes"].append({
                "title": title, "value": "allowance used up",
                "sub": "no included-allowance rate: " + (rec.get("reason") or ""),
            })
        else:
            eff["boxes"].append({"title": title, "value": "week just reset", "sub": ""})


# ---- Cost per 1M tokens, full history (live from the store; grows by itself) ------------
COST_HIST_BIN_H = 3                   # hours per bin (ET-aligned)
COST_HIST_MIN_TOKENS = 2_000_000      # skip bins with fewer included tokens than this
COST_HIST_GAP_S = 6.5 * 3600          # break the line across a data gap longer than this
COST_HIST_PRODUCTS = ("grok-bot", "grok-build")
COST_HIST_NOTE = (
    "Each point is a 3-hour bin: the change in the product's cents between stored 5-minute snapshots divided by the "
    "included-allowance tokens in billing events over the same intervals (credits and paid on-demand are never counted). "
    "Bins under 2M tokens are skipped, and a line breaks where there is no data for about 6 hours or the weekly "
    "allowance was at 100%. Dashed lines are each week's average from its reset (the week box above); paid on-demand "
    "points are their own dollars divided by their own tokens."
)


_cost_hist_cache: dict = {}


def compute_cost_history(conn, use_cache: bool = False) -> dict:
    """$ per 1M tokens over the whole stored history, built live from the store.

    Same method as the current rate: for each pair of consecutive snapshots of the
    same reset week, the product's change in cents divided by the included-allowance
    tokens in billing events between the two snapshot times. Intervals that end at
    100% of the weekly allowance are left out. Returns {} when there is too little data.
    """
    import bisect
    key = None
    if use_cache:
        try:
            key = tuple(conn.execute(
                "SELECT (SELECT COUNT(*) FROM weekly_snapshots), (SELECT MAX(id) FROM weekly_snapshots), "
                "(SELECT COUNT(*) FROM events), (SELECT MAX(event_epoch) FROM events), "
                "(SELECT SUM(used_cents) FROM weekly_snapshots)").fetchone())
            if _cost_hist_cache.get("key") == key:
                return _cost_hist_cache["value"]
        except Exception:
            key = None
    value = _compute_cost_history(conn)
    if key is not None:
        _cost_hist_cache["key"] = key
        _cost_hist_cache["value"] = value
    return value


def _compute_cost_history(conn) -> dict:
    import bisect
    rows = conn.execute(
        "SELECT id, fetched_at, week_start, week_end, used_cents, budget_cents, by_product_json "
        "FROM weekly_snapshots ORDER BY id"
    ).fetchall()
    snaps = []
    for r in rows:
        fe = _parse_ts(r["fetched_at"])
        ws = _parse_ts(r["week_start"])
        if fe is None or ws is None:
            continue
        try:
            by = json.loads(r["by_product_json"] or "{}") or {}
        except (TypeError, ValueError):
            by = {}
        budget = float(r["budget_cents"] or 0)
        used = float(r["used_cents"] or 0)
        if not by and used > 0:
            continue  # a snapshot stored with no by-product split (collector hiccup) is not a cost reading
        snaps.append({
            "fe": fe.timestamp(), "ws": ws.timestamp(),
            "we": (_parse_ts(r["week_end"]).timestamp() if _parse_ts(r["week_end"]) else None),
            "by": by, "capped": bool(budget) and used >= budget - 0.5, "used": used, "budget": budget,
        })
    snaps.sort(key=lambda s: s["fe"])
    if len(snaps) < 2:
        return {}
    cum: dict = {}
    for p in COST_HIST_PRODUCTS:
        eps, cs, run = [], [], 0.0
        for r in conn.execute(
            "SELECT event_epoch, tokens FROM events WHERE product = ? AND LOWER(COALESCE(usage_type, '')) = 'included' "
            "ORDER BY event_epoch", (p,)
        ):
            run += float(r["tokens"] or 0)
            eps.append(float(r["event_epoch"]))
            cs.append(run)
        cum[p] = (eps, cs)

    def tok_to(p, t):
        eps, cs = cum[p]
        i = bisect.bisect_right(eps, t)
        return cs[i - 1] if i else 0.0

    segs = {p: [] for p in COST_HIST_PRODUCTS}
    capped_spans = []
    for a, b in zip(snaps, snaps[1:]):
        if abs(a["ws"] - b["ws"]) >= 2:
            continue
        if b["capped"]:
            capped_spans.append((a["fe"], b["fe"]))
            continue
        for p in COST_HIST_PRODUCTS:
            dc = float(b["by"].get(p) or 0) - float(a["by"].get(p) or 0)
            if dc < 0:
                continue
            segs[p].append({"a": a["fe"], "b": b["fe"], "dc": dc, "t": tok_to(p, b["fe"]) - tok_to(p, a["fe"])})
    resets = sorted({s["ws"] for s in snaps})
    out: dict = {"first_snap": snaps[0]["fe"], "last_snap": snaps[-1]["fe"], "resets": resets, "products": {}}

    def bin_series(p):
        acc: dict = {}
        for x in segs[p]:
            mid = (x["a"] + x["b"]) / 2
            dt = datetime.fromtimestamp(mid, TZ)
            bs = dt.replace(hour=dt.hour - dt.hour % COST_HIST_BIN_H, minute=0, second=0, microsecond=0).timestamp()
            wk = sum(1 for r_ in resets if r_ <= mid)
            v = acc.setdefault((bs, wk), {"dc": 0.0, "t": 0.0, "a": x["a"], "b": x["b"]})
            v["dc"] += x["dc"]
            v["t"] += x["t"]
            v["a"] = min(v["a"], x["a"])
            v["b"] = max(v["b"], x["b"])
        res = []
        for v in acc.values():
            if v["t"] < COST_HIST_MIN_TOKENS or v["dc"] <= 0:
                continue
            res.append({"t": (v["a"] + v["b"]) / 2, "tokens": v["t"], "rate": v["dc"] / 100.0 / (v["t"] / 1e6)})
        res.sort(key=lambda d: d["t"])
        return res

    for p in COST_HIST_PRODUCTS:
        out["products"][p] = {"bins": bin_series(p)}
    # week averages: from each reset to the last snapshot below 100%
    weeks = []
    last_ws = resets[-1]
    for w in resets:
        ss = [s for s in snaps if abs(s["ws"] - w) < 2]
        ok = [s for s in ss if not s["capped"]]
        if not ok:
            continue
        lp = ok[-1]
        end = (ss[-1]["we"] or lp["fe"]) if w != last_ws else lp["fe"]
        d = {}
        for p in COST_HIST_PRODUCTS:
            cents = float(lp["by"].get(p) or 0)
            t = tok_to(p, lp["fe"]) - tok_to(p, w)
            d[p] = (cents / 100.0 / (t / 1e6)) if (t > 1_000_000 and cents > 0) else None
        weeks.append({"start": w, "end": end, "avg": d})
    out["weeks"] = weeks
    # paid on-demand points: each run of on_demand events (same product, under 24 h apart)
    pts, grp = [], []
    for r in conn.execute(
        "SELECT event_epoch, product, tokens, contracted FROM events WHERE LOWER(COALESCE(usage_type, '')) = 'on_demand' "
        "AND product IN ('grok-bot', 'grok-build') ORDER BY product, event_epoch"
    ):
        e = (float(r["event_epoch"]), r["product"], float(r["tokens"] or 0), float(r["contracted"] or 0))
        if grp and e[1] == grp[-1][1] and e[0] - grp[-1][0] < 24 * 3600:
            grp.append(e)
        else:
            if grp:
                pts.append(grp)
            grp = [e]
    if grp:
        pts.append(grp)
    out["on_demand"] = []
    for g in pts:
        t = sum(e[2] for e in g)
        usd = sum(e[3] for e in g)
        if t >= COST_HIST_MIN_TOKENS / 2 and usd > 0 and g[-1][0] >= resets[0]:
            out["on_demand"].append({
                "product": g[0][1], "t": (g[0][0] + g[-1][0]) / 2, "tokens": t, "dollars": usd,
                "rate": usd / (t / 1e6),
            })
    # free credit-pool periods: runs of credits events less than 24 hours apart
    cred, cur = [], None
    for r in conn.execute(
        "SELECT event_epoch FROM events WHERE LOWER(COALESCE(usage_type, '')) = 'credits' ORDER BY event_epoch"
    ):
        e = float(r["event_epoch"])
        if cur and e - cur[1] < 24 * 3600:
            cur[1] = e
        else:
            cur = [e, e]
            cred.append(cur)
    out["credits"] = [(a, b) for a, b in cred]
    out["capped_spans"] = capped_spans
    out["segs"] = segs
    if not any(out["products"][p]["bins"] for p in COST_HIST_PRODUCTS) and not weeks:
        return {}
    return out


def chart_cost_history(model: dict):
    """Grok Bot / Grok Build $ per 1M tokens over the whole stored history (dark, app style)."""
    if not model or not any((model.get("products") or {}).get(p, {}).get("bins") for p in COST_HIST_PRODUCTS):
        return None
    import matplotlib.dates as mdates
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    apply_dark_rc()
    fig, ax = plt.subplots(figsize=(11.4, 4.6))
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)

    def D(e):
        return mdates.date2num(datetime.fromtimestamp(e, TZ))

    bot = model["products"]["grok-bot"]["bins"]
    build = model["products"]["grok-build"]["bins"]
    weeks = model.get("weeks") or []
    resets = model.get("resets") or []
    first = model.get("first_snap")
    last = model.get("last_snap") or first
    x_lo = resets[0] if resets else first
    col_bot, col_build = STACK_COLORS["grok-bot"], STACK_COLORS["grok-build"]
    vals = [b["rate"] for b in bot + build] + [o["rate"] for o in model.get("on_demand") or []]
    vals += [w["avg"][p] for w in weeks for p in COST_HIST_PRODUCTS if w["avg"].get(p)]
    ymax = max(vals) * 1.18 if vals else 1.0
    ax.set_ylim(0, ymax)
    ax.set_xlim(D(x_lo) - 0.15, D(last) + 0.25)
    ax.grid(True, alpha=0.35)
    ax.set_axisbelow(True)
    # free credit-pool periods
    for a, b in model.get("credits") or []:
        ax.axvspan(D(a), D(b), color=EXTRA_CREDIT_COLOR, alpha=0.18, lw=0, zorder=1)
    # before the first 5-minute snapshot only the week average is known
    if first and x_lo and first - x_lo > 3600:
        ax.axvspan(D(x_lo), D(first), color="#ffffff", alpha=0.035, lw=0, zorder=1)
        ax.text(D((x_lo + first) / 2), ymax * 0.62,
                "No 5-minute snapshots before\n" + datetime.fromtimestamp(first, TZ).strftime("%a %b %d, %I:%M %p ET").replace(" 0", " ")
                + ";\nonly the week average is known here",
                ha="center", va="center", fontsize=8, color=FG_DIM, style="italic")
    # weekly resets
    for r_ in resets[1:]:
        ax.axvline(D(r_), color=FG_DIM, ls="--", lw=1.0, alpha=0.8, zorder=2)
    # week averages (step lines)
    avg_col = "#c7c9f5"
    label_weeks = weeks[-6:]
    for w in weeks:
        x0, x1 = D(w["start"]), D(w["end"])
        if w["avg"].get("grok-bot"):
            ax.plot([x0, x1], [w["avg"]["grok-bot"]] * 2, color=avg_col, lw=2.0, ls=(0, (6, 3)), zorder=3)
            if w in label_weeks:
                ax.text((x0 + x1) / 2, w["avg"]["grok-bot"] + ymax * 0.012, "Bot week avg $%.3f" % w["avg"]["grok-bot"],
                        ha="center", va="bottom", fontsize=7.5, color=avg_col, fontweight="bold", zorder=7,
                        bbox=dict(facecolor=BG, edgecolor="none", alpha=0.75, pad=1.0))
        if w["avg"].get("grok-build"):
            ax.plot([x0, x1], [w["avg"]["grok-build"]] * 2, color=col_build, lw=1.4, ls=(0, (1.5, 2.5)), alpha=0.8, zorder=3)

    def breaks_between(p, q):
        return any(p["t"] < b <= q["t"] for b in resets) or any(a_ < q["t"] and b_ > p["t"] for a_, b_ in model.get("capped_spans") or [])

    def plot_binned(series, color, marker, lw, ms):
        xs, ys, prev = [], [], None
        for b in series:
            if prev is not None and (b["t"] - prev["t"] > COST_HIST_GAP_S or breaks_between(prev, b)):
                ax.plot(xs, ys, color=color, lw=lw, marker=marker, ms=ms, zorder=5)
                xs, ys = [], []
            xs.append(D(b["t"]))
            ys.append(b["rate"])
            prev = b
        if xs:
            ax.plot(xs, ys, color=color, lw=lw, marker=marker, ms=ms, zorder=5)

    plot_binned(build, col_build, "s", 1.5, 3.6)
    plot_binned(bot, col_bot, "o", 2.0, 4.0)
    # paid on-demand
    for i, o in enumerate(model.get("on_demand") or []):
        xm = D(o["t"])
        ax.scatter([xm], [o["rate"]], marker="D", s=46, color=EXTRA_PAID_COLOR, edgecolor="white", lw=0.7, zorder=8)
        ax.annotate(
            "Paid on-demand (%s): $%.2f for %.1fM tokens = $%.2f/1M" % (display_name(o["product"]), o["dollars"], o["tokens"] / 1e6, o["rate"]),
            xy=(xm, o["rate"]), xytext=(-10, 14 + 12 * (i % 2)), textcoords="offset points",
            ha="right", va="bottom", fontsize=7.5, color=EXTRA_PAID_COLOR, zorder=9)
    ax.set_ylabel("$ per 1M tokens (included allowance)")
    ax.set_title("Cost per 1M tokens, full history")
    span_days = max(1.0, (last - x_lo) / 86400.0)
    if span_days > 24:
        ax.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=mdates.MO, tz=TZ))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%b %d", tz=TZ))
    else:
        ax.xaxis.set_major_locator(mdates.DayLocator(tz=TZ))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%a\n%b %d", tz=TZ))
    ax.set_xlabel("Date (ET); tick = midnight" if span_days <= 24 else "Week starting (ET)")
    handles = [Line2D([], [], color=col_bot, lw=2.0, marker="o", ms=4, label="Grok Bot, 3-hour bins")]
    if build:
        handles.append(Line2D([], [], color=col_build, lw=1.5, marker="s", ms=4, label="Grok Build, 3-hour bins"))
    if any(w["avg"].get("grok-bot") for w in weeks):
        handles.append(Line2D([], [], color=avg_col, lw=2.0, ls=(0, (6, 3)), label="Grok Bot week average"))
    if any(w["avg"].get("grok-build") for w in weeks):
        handles.append(Line2D([], [], color=col_build, lw=1.4, ls=(0, (1.5, 2.5)), label="Grok Build week average"))
    if model.get("on_demand"):
        handles.append(Line2D([], [], color=EXTRA_PAID_COLOR, lw=0, marker="D", ms=6, markeredgecolor="white", label="Paid on-demand"))
    if len(resets) > 1:
        handles.append(Line2D([], [], color=FG_DIM, lw=1.0, ls="--", label="Weekly reset"))
    if model.get("credits"):
        handles.append(Patch(facecolor=EXTRA_CREDIT_COLOR, alpha=0.35, label="Free credits period"))
    legend_above(ax, handles, max_cols=4)
    for a, b in model.get("credits") or []:
        ax.text(D((a + b) / 2), ymax * 0.02, "Free credits\n" + datetime.fromtimestamp(a, TZ).strftime("%b %d %I:%M %p").replace(" 0", " ")
                + " -\n" + datetime.fromtimestamp(b, TZ).strftime("%b %d %I:%M %p ET").replace(" 0", " "),
                ha="center", va="bottom", fontsize=7, color=EXTRA_CREDIT_COLOR, zorder=7)
    fig.tight_layout()
    return fig

# ---- Cost per 1M tokens, one selected week (same method, finer bins) --------------------
COST_WEEK_BIN_H = 1                   # hours per bin (ET-aligned)
COST_WEEK_MIN_TOKENS = 1_000_000      # skip hours with fewer included tokens than this
COST_WEEK_IDLE_S = 3 * 3600           # break the line across more than this with no usable bin
COST_WEEK_COLLECTOR_GAP_S = 30 * 60   # a stored-snapshot interval longer than this is a collector gap
COST_WEEK_NOTE = (
    "The same $ per 1M as the full-history chart, for the week picked above (reset to reset), in 1-hour bins: the change in "
    "the product's cents between stored 5-minute snapshots divided by the included-allowance tokens in billing events over "
    "the same intervals (credits and paid on-demand are never counted). Hours under 1M tokens are skipped. A line breaks "
    "where there is no usable hour for about 3 hours, where the collector had a gap (grey), or where the weekly allowance "
    "was at 100%. The dashed line is the week's average from its reset; paid on-demand points are their own dollars "
    "divided by their own tokens. Weeks before the first stored 5-minute snapshot have no cost data."
)


def compute_cost_week(model: dict, ws: float, we: float) -> dict:
    """1-hour $ per 1M bins for one reset-to-reset week [ws, we), from compute_cost_history()'s raw segments."""
    first = (model or {}).get("first_snap")
    last = (model or {}).get("last_snap")
    out: dict = {"start": ws, "end": we, "first_snap": first, "last_snap": last, "bins": {p: [] for p in COST_HIST_PRODUCTS},
                 "avg": {}, "on_demand": [], "credits": [], "gaps": [], "capped_spans": [], "has_data": False, "reason": ""}
    if not model or not model.get("segs"):
        out["reason"] = "No cost data for this week: no stored 5-minute snapshots yet."
        return out
    for p in COST_HIST_PRODUCTS:
        acc: dict = {}
        for x in model["segs"].get(p, []):
            mid = (x["a"] + x["b"]) / 2
            if not (ws <= mid < we):
                continue
            bs = datetime.fromtimestamp(mid, TZ).replace(minute=0, second=0, microsecond=0).timestamp()
            v = acc.setdefault(bs, {"dc": 0.0, "t": 0.0, "a": x["a"], "b": x["b"]})
            v["dc"] += x["dc"]
            v["t"] += x["t"]
            v["a"] = min(v["a"], x["a"])
            v["b"] = max(v["b"], x["b"])
            if x["b"] - x["a"] > COST_WEEK_COLLECTOR_GAP_S and p == COST_HIST_PRODUCTS[0]:
                out["gaps"].append((x["a"], x["b"]))
        res = []
        for v in acc.values():
            if v["t"] < COST_WEEK_MIN_TOKENS or v["dc"] <= 0:
                continue
            res.append({"t": (v["a"] + v["b"]) / 2, "tokens": v["t"], "rate": v["dc"] / 100.0 / (v["t"] / 1e6)})
        res.sort(key=lambda d: d["t"])
        out["bins"][p] = res
    for w in model.get("weeks") or []:
        if abs(w["start"] - ws) < 60:
            out["avg"] = dict(w["avg"])
            out["avg_end"] = w["end"]
    out["on_demand"] = [o for o in model.get("on_demand") or [] if ws <= o["t"] < we]
    out["credits"] = [(max(a, ws), min(b, we)) for a, b in model.get("credits") or [] if b > ws and a < we]
    out["capped_spans"] = [(a, b) for a, b in model.get("capped_spans") or [] if b > ws and a < we]
    out["resets"] = [r_ for r_ in model.get("resets") or [] if ws < r_ < we]
    out["has_data"] = any(out["bins"][p] for p in COST_HIST_PRODUCTS) or any(v for v in out["avg"].values())
    if not out["has_data"]:
        if first and we <= first:
            out["reason"] = ("No cost data for this week: the collector's 5-minute snapshots only began "
                             + datetime.fromtimestamp(first, TZ).strftime("%a %b %d, %I:%M %p ET").replace(" 0", " ")
                             + ", after this week ended.")
        elif first and ws > (last or first) + 3600:
            out["reason"] = "No cost data for this week yet."
        else:
            out["reason"] = "No cost data for this week: fewer than 1M included tokens in any hour with stored snapshots."
    return out


def chart_cost_week(wm: dict, label: str | None = None):
    """One-week $ per 1M tokens vs time (dark, app style), or a short 'no cost data' note."""
    if not wm:
        return None
    import matplotlib.dates as mdates
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    apply_dark_rc()
    lab = (label or "").strip()
    if lab.startswith("This week"):
        lab = "t" + lab[1:]
    title = "Cost per 1M tokens, " + lab if lab else "Cost per 1M tokens, selected week"
    if not wm.get("has_data"):
        fig, ax = plt.subplots(figsize=(11.4, 1.9))
        fig.patch.set_facecolor(BG)
        ax.set_facecolor(BG)
        ax.set_xticks([])
        ax.set_yticks([])
        for sp in ax.spines.values():
            sp.set_visible(False)
        ax.set_title(title)
        ax.text(0.5, 0.45, wm.get("reason") or "No cost data for this week.", ha="center", va="center",
                transform=ax.transAxes, fontsize=10, color=FG_DIM, style="italic", wrap=True)
        fig.tight_layout()
        return fig
    ws, we = wm["start"], wm["end"]
    fig, ax = plt.subplots(figsize=(11.4, 4.2))
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)

    def D(e):
        return mdates.date2num(datetime.fromtimestamp(e, TZ))

    col_bot, col_build = STACK_COLORS["grok-bot"], STACK_COLORS["grok-build"]
    bot, build = wm["bins"]["grok-bot"], wm["bins"]["grok-build"]
    avg = wm.get("avg") or {}
    vals = [b["rate"] for b in bot + build] + [o["rate"] for o in wm["on_demand"]] + [v for v in avg.values() if v]
    ymax = max(vals) * 1.2 if vals else 1.0
    ax.set_ylim(0, ymax)
    ax.set_xlim(D(ws), D(we))
    ax.grid(True, alpha=0.35)
    ax.set_axisbelow(True)
    for a, b in wm["credits"]:
        ax.axvspan(D(a), D(b), color=EXTRA_CREDIT_COLOR, alpha=0.18, lw=0, zorder=1)
    for a, b in wm["gaps"]:
        ax.axvspan(D(a), D(b), color="#8a8d99", alpha=0.16, lw=0, zorder=1)
    first = wm.get("first_snap")
    if first and ws < first < we:
        ax.axvspan(D(ws), D(first), color="#ffffff", alpha=0.035, lw=0, zorder=1)
        ax.text(D((ws + first) / 2), ymax * 0.62,
                "No 5-minute snapshots before\n" + datetime.fromtimestamp(first, TZ).strftime("%a %b %d, %I:%M %p ET").replace(" 0", " ")
                + ";\nonly the week average is known here", ha="center", va="center", fontsize=8, color=FG_DIM, style="italic")
    avg_col = "#c7c9f5"
    ax_end = min(we, wm.get("avg_end") or we)
    if avg.get("grok-bot"):
        ax.plot([D(ws), D(ax_end)], [avg["grok-bot"]] * 2, color=avg_col, lw=2.0, ls=(0, (6, 3)), zorder=3)
        ax.text(D(ws) + 0.08, avg["grok-bot"] + ymax * 0.015, "Bot week avg $%.3f" % avg["grok-bot"], ha="left", va="bottom",
                fontsize=7.5, color=avg_col, fontweight="bold", zorder=7, bbox=dict(facecolor=BG, edgecolor="none", alpha=0.75, pad=1.0))
    if avg.get("grok-build"):
        ax.plot([D(ws), D(ax_end)], [avg["grok-build"]] * 2, color=col_build, lw=1.4, ls=(0, (1.5, 2.5)), alpha=0.8, zorder=3)
    last = wm.get("last_snap")
    if last and ws < last < we - 3600:
        ax.axvline(D(last), color=FG_DIM, ls=":", lw=0.9, zorder=2)
        ax.text(D(last) + 0.04, ymax * 0.97, "latest data", ha="left", va="top", fontsize=7, color=FG_DIM, zorder=7)

    def breaks_between(p, q):
        return (any(a_ < q["t"] and b_ > p["t"] for a_, b_ in wm["capped_spans"])
                or any(a_ < q["t"] and b_ > p["t"] for a_, b_ in wm["gaps"]))

    def plot_binned(series, color, marker, lw, ms):
        xs, ys, prev = [], [], None
        for b in series:
            if prev is not None and (b["t"] - prev["t"] > COST_WEEK_IDLE_S or breaks_between(prev, b)):
                ax.plot(xs, ys, color=color, lw=lw, marker=marker, ms=ms, zorder=5)
                xs, ys = [], []
            xs.append(D(b["t"]))
            ys.append(b["rate"])
            prev = b
        if xs:
            ax.plot(xs, ys, color=color, lw=lw, marker=marker, ms=ms, zorder=5)

    plot_binned(build, col_build, "s", 1.3, 3.0)
    plot_binned(bot, col_bot, "o", 1.8, 3.4)
    for i, o in enumerate(wm["on_demand"]):
        xm = D(o["t"])
        ax.scatter([xm], [o["rate"]], marker="D", s=46, color=EXTRA_PAID_COLOR, edgecolor="white", lw=0.7, zorder=8)
        ax.annotate(
            "Paid on-demand (%s): $%.2f for %.1fM tokens = $%.2f/1M" % (display_name(o["product"]), o["dollars"], o["tokens"] / 1e6, o["rate"]),
            xy=(xm, o["rate"]), xytext=(-10, 14 + 12 * (i % 2)), textcoords="offset points",
            ha="right", va="bottom", fontsize=7.5, color=EXTRA_PAID_COLOR, zorder=9)
    ax.set_ylabel("$ per 1M tokens (included allowance)")
    ax.set_title(title)
    ax.xaxis.set_major_locator(mdates.DayLocator(tz=TZ))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%a\n%b %d", tz=TZ))
    ax.xaxis.set_minor_locator(mdates.HourLocator(byhour=(6, 12, 18), tz=TZ))
    ax.set_xlabel("Date (ET); tick = midnight; the axis runs from this week's reset to the next")
    handles = []
    if bot:
        handles.append(Line2D([], [], color=col_bot, lw=1.8, marker="o", ms=4, label="Grok Bot, 1-hour bins"))
    if build:
        handles.append(Line2D([], [], color=col_build, lw=1.3, marker="s", ms=4, label="Grok Build, 1-hour bins"))
    if avg.get("grok-bot"):
        handles.append(Line2D([], [], color=avg_col, lw=2.0, ls=(0, (6, 3)), label="Grok Bot week average"))
    if avg.get("grok-build"):
        handles.append(Line2D([], [], color=col_build, lw=1.4, ls=(0, (1.5, 2.5)), label="Grok Build week average"))
    if wm["on_demand"]:
        handles.append(Line2D([], [], color=EXTRA_PAID_COLOR, lw=0, marker="D", ms=6, markeredgecolor="white", label="Paid on-demand"))
    if wm["credits"]:
        handles.append(Patch(facecolor=EXTRA_CREDIT_COLOR, alpha=0.35, label="Free credits period"))
    if wm["gaps"]:
        handles.append(Patch(facecolor="#8a8d99", alpha=0.35, label="Collector gap"))
    if handles:
        legend_above(ax, handles, max_cols=4)
    for a, b in wm["credits"]:
        ax.text(D((a + b) / 2), ymax * 0.02, "Free credits\n" + datetime.fromtimestamp(a, TZ).strftime("%b %d %I:%M %p").replace(" 0", " ")
                + " -\n" + datetime.fromtimestamp(b, TZ).strftime("%b %d %I:%M %p ET").replace(" 0", " "),
                ha="center", va="bottom", fontsize=7, color=EXTRA_CREDIT_COLOR, zorder=7)
    fig.tight_layout()
    return fig



def cost_week_figure(ctx: dict):
    """The one-week cost chart for the week the ctx shows (None when there is no cost history store at all)."""
    ch = ctx.get("cost_history") or {}
    ws, we = ctx.get("wstart"), ctx.get("wend")
    if not ch or ws is None or we is None:
        return None
    return chart_cost_week(compute_cost_week(ch, ws.timestamp(), we.timestamp()), ctx.get("week_label"))


def weekly_product_rates(live, week_tokens: dict) -> dict:
    """Per-product $ and % of weekly budget per token.

    Build $/token = (Build weekly % × budget $) / Build week tokens, and the same
    for Bot and any other product in usage-status weeklyIncludedUsageByProduct.
    Products not in that map share any leftover used $ in proportion to their tokens.
    """
    live = live or {}
    budget_cents = float(live.get("budget_cents") or 0)
    used_cents = float(live.get("used_cents") or 0)
    by = dict(live.get("by_product_cents") or {})
    # usage-status may spell Chat / Cursor differently; fold those onto the stack keys
    # (Build and Bot keys are left exactly as they are).
    for k in list(by):
        canon = fold_stack_product(k)
        if canon in ("grok-chat", "cursor") and k != canon and canon not in by:
            by[canon] = by.pop(k)
    tokens = {p: float(t or 0) for p, t in (week_tokens or {}).items()}
    out: dict = {}
    rated_cents = 0.0

    def entry(cents, tok):
        cents = float(cents or 0)
        dollars = cents_to_dollars(cents)
        pct = (100.0 * cents / budget_cents) if budget_cents else 0.0
        return {
            "tokens": tok,
            "cents": cents,
            "dollars": dollars,
            "pct": pct,
            "dollars_per_token": (dollars / tok) if tok else 0.0,
            "pct_per_token": (pct / tok) if tok else 0.0,
        }

    for p, tok in tokens.items():
        if p in by and tok > 0:
            out[p] = entry(by[p], tok)
            rated_cents += float(by[p] or 0)
    leftover_cents = used_cents - sum(float(c or 0) for c in by.values())
    # If usage-status used $ exceeds the products we could rate from week tokens,
    # assign that leftover (and any unused by_product cents not in week_tokens)
    # to unrated token buckets such as "other".
    unrated = {p: tok for p, tok in tokens.items() if p not in out and tok > 0}
    leftover_cents = used_cents - rated_cents
    other_tok = sum(unrated.values())
    if other_tok > 0 and leftover_cents:
        shared = entry(leftover_cents, other_tok)
        for p in unrated:
            out[p] = dict(shared)
            out[p]["tokens"] = unrated[p]
    return out


def compute_dollars_per_day(tpd, live, wstart, wend, live_cost=None) -> dict:
    """Included $ per reset-to-reset day, stacked Build/Bot/Chat/Cursor/Other, plus on-demand on top.

    Chat, Cursor and Other use their own usage-status $ when present; otherwise
    they share the leftover used $ by tokens (the same rule "other" always had),
    and on earlier weeks a non-Build/Bot rate from under 1M current-week tokens is
    not applied.

    Each product is scaled with its own $/token from this week's usage-status
    dollars (weeklyIncludedUsageByProduct) and this week's tokens for that
    product. Current-week days are exact: they sum to that product's weekly $.
    Earlier weeks use the same per-product rates and are marked estimated.
    On-demand contractedCost from query-daily-usage is added on top when present.
    """
    rows_in = list((tpd or {}).get("rows") or [])
    if not rows_in or wstart is None or wend is None:
        return {}
    used_d = cents_to_dollars(float((live or {}).get("used_cents") or 0))
    week_tok = 0.0
    week_by = defaultdict(float)
    for r in rows_in:
        if wstart <= r["start"] < wend:
            week_tok += r["total"]
            for key in STACK_ORDER:
                week_by[key] += float(r.get(key) or 0)
    rates = weekly_product_rates(live, week_by)
    out_rows = []
    exact_labels, est_labels = [], []
    have_rates = any(rates.get(k, {}).get("dollars_per_token") for k in STACK_ORDER)
    for r in rows_in:
        in_week = wstart <= r["start"] < wend
        exact = bool(in_week and have_rates)
        parts = {}
        for key in STACK_ORDER:
            tok = float(r.get(key) or 0)
            info = rates.get(key) or {}
            rate = info.get("dollars_per_token") or 0.0
            # A leftover "other" rate from a tiny current-week sample (for
            # example 1 API token and $0.02 leftover) must not be applied to
            # earlier weeks that have millions of other tokens.
            if (not exact) and key not in ("grok-build", "grok-bot"):
                sample = float(info.get("tokens") or 0)
                if sample < 1_000_000:
                    rate = 0.0
            parts[key] = tok * rate
        included = sum(parts.values())
        row = {
            "start": r["start"], "end": r["end"], "label": r["label"],
            "estimated": not exact,
            "included": included,
            **{k: parts[k] for k in STACK_ORDER},
            "ondemand": 0.0,
        }
        out_rows.append(row)
        (exact_labels if exact else est_labels).append(r["label"])
    if live_cost:
        buckets = [{"start": r["start"], "end": r["end"]} for r in out_rows]
        for (day, _prod), val in live_cost.items():
            try:
                c = float(val or 0)
            except (TypeError, ValueError):
                c = 0.0
            if c == 0:
                continue
            i = assign_day_to_bucket(day, buckets)
            if i is not None:
                out_rows[i]["ondemand"] += c
    od_total = sum(r["ondemand"] for r in out_rows)
    start_l = out_rows[0]["label"] if out_rows else ""
    end_l = out_rows[-1]["label"] if out_rows else ""
    all_in_week = bool(rows_in) and all(wstart <= r["start"] < wend for r in rows_in)
    range_text = week_range_label(wstart, wend)
    if all_in_week:
        if have_rates:
            note = (
                f"Included $ for {range_text} is exact: "
                "each product uses its own $/token from this week's usage-status $ and tokens. "
                "Same 24h reset-to-reset days as the week chart."
            )
        else:
            note = (
                f"Included dollars were not stored for {range_text}. "
                "The token chart above is from stored billing events."
            )
        title = f"Dollars per day ({range_text})" if out_rows else "Dollars per day"
    else:
        note = (
            f"Included $ for the current week ({et(wstart)} to {et(wend)}) is exact: "
            "each product uses its own $/token from this week's usage-status $ and tokens. "
            "Earlier days are estimated from those same per-product rates (hatched). "
            "Same 24h reset-to-reset buckets as Tokens per day."
        )
        title = f"Dollars per day ({start_l} to {end_l})" if out_rows else "Dollars per day"
    if od_total:
        note += f" On-demand contractedCost ({fmt_dollars(od_total)} in this window) is stacked on top."
    return {
        "rows": out_rows,
        "note": note,
        "title": title,
        "exact_labels": exact_labels,
        "estimated_labels": est_labels,
        "week_tokens": week_tok,
        "used_dollars": used_d,
        "rates": rates,
        "ondemand_total": od_total,
        "has_included": bool(have_rates),
        "week_scoped": all_in_week,
    }



def build_daily_charts_for_week(
    event_rows, wstart, wend, live=None, live_tokens=None, live_cost=None,
    *, is_current: bool = False,
) -> tuple[dict, dict, float]:
    """Tokens per day and Dollars per day for one reset-aligned week.

    Uses the same 7 reset-to-reset days as the week chart (including empty
    future days in the current week). Included $ is exact when that week has
    official usage-status dollars; otherwise dollars are omitted rather than
    invented from another week's rates.
    """
    buckets = week_buckets(wstart, wend)
    tpd = dict(compute_tokens_per_day(event_rows, live_tokens, buckets) or {})
    rng = week_range_label(wstart, wend)
    heading = f"This week, {rng}" if is_current else rng
    if tpd.get("rows"):
        tpd["title"] = f"Tokens per day ({heading})"
        base_note = tpd.get("note") or "reset-to-reset 24h days"
        tpd["note"] = (
            f"The same 7 reset-to-reset 24h days as the week chart, for {heading}. "
            + base_note
        )
        tpd["week_scoped"] = True
    official = bool(live and live.get("pct") is not None)
    # The $ chart divides the included dollars over included tokens only;
    # credit and paid on-demand tokens are stacked on top as on-demand dollars.
    tpd_inc = dict(compute_tokens_per_day(event_rows, live_tokens, buckets, included_only=True) or {})
    dpd = dict(compute_dollars_per_day(
        tpd_inc, live if official else None, wstart, wend, live_cost=live_cost,
    ) or {})
    if dpd.get("rows") and not live_cost:
        # A past week has no daily-usage cost points; stack the paid on-demand
        # events (they carry their own dollar cost) on the day they happened.
        added = 0.0
        for ev in event_rows or []:
            if event_usage_type(ev) != "on_demand":
                continue
            try:
                c = float(ev["contracted"] or 0)
                epoch = float(ev["event_epoch"])
            except (KeyError, IndexError, TypeError, ValueError):
                continue
            if c <= 0:
                continue
            for row in dpd["rows"]:
                if row["start"].timestamp() <= epoch < row["end"].timestamp():
                    row["ondemand"] += c
                    added += c
                    break
        if added:
            dpd["ondemand_total"] = float(dpd.get("ondemand_total") or 0) + added
            dpd["note"] = (dpd.get("note") or "") + (
                f" Paid on-demand ({fmt_dollars(added)} from stored billing events) is stacked on top.")
    if dpd.get("rows"):
        dpd["title"] = f"Dollars per day ({heading})"
    od = float(dpd.get("ondemand_total") or 0)
    return tpd, dpd, od




def chart_tokens_per_day(model: dict):
    """Stacked Build / Bot / Chat / Cursor / Other tokens for the last ~30 reset-to-reset days."""
    apply_dark_rc()
    rows = [r for r in (model or {}).get("rows") or []]
    if not rows:
        return None
    fig, ax = plt.subplots(figsize=(11.4, 3.4))
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    x = list(range(len(rows)))
    labels = [r["label"] for r in rows]
    bottom = [0.0] * len(rows)
    width = 0.78
    for key in STACK_ORDER:
        vals = [r[key] / 1e6 for r in rows]
        if not any(v > 0 for v in vals):
            continue
        ax.bar(x, vals, bottom=bottom, width=width, label=STACK_LABELS[key],
               color=STACK_COLORS[key], zorder=3)
        bottom = [b + v for b, v in zip(bottom, vals)]
    from matplotlib.patches import Patch
    handles = [Patch(facecolor=STACK_COLORS[k], edgecolor=BG, label=STACK_LABELS[k])
               for k in STACK_ORDER
               if k in STACK_ALWAYS_LEGEND or any(float(r.get(k) or 0) > 0 for r in rows)]
    ax.margins(y=0.08)
    ax.set_ylabel("Tokens (millions)")
    ax.set_title(model.get("title") or "Tokens per day")
    legend_above(ax, handles)
    ax.grid(True, axis="y", alpha=0.35)
    # First and last labels, plus about six in between.
    step = max(1, (len(rows) - 1) // 7)
    ticks = list(range(0, len(rows), step))
    if ticks[-1] != len(rows) - 1:
        ticks.append(len(rows) - 1)
    ax.set_xticks(ticks)
    ax.set_xticklabels([labels[i] for i in ticks], rotation=45, ha="right")
    fig.tight_layout()
    return fig


ONDEMAND_BAR = "#e8c547"


def chart_dollars_per_day(model: dict):
    """Stacked Build / Bot / Chat / Cursor / Other included $ for the last ~30 reset-to-reset days."""
    apply_dark_rc()
    rows = [r for r in (model or {}).get("rows") or []]
    if not rows:
        return None
    fig, ax = plt.subplots(figsize=(11.4, 3.4))
    fig.patch.set_facecolor(BG)
    ax.set_facecolor(BG)
    width = 0.78
    has_est = any(r.get("estimated") for r in rows)
    has_od = any((r.get("ondemand") or 0) > 0 for r in rows)
    for i, r in enumerate(rows):
        bottom = 0.0
        hatch = "///" if r.get("estimated") else None
        alpha = 0.78 if r.get("estimated") else 1.0
        for key in STACK_ORDER:
            val = float(r.get(key) or 0)
            if val <= 0:
                continue
            ax.bar(i, val, bottom=bottom, width=width, color=STACK_COLORS[key],
                   hatch=hatch, edgecolor=BG, linewidth=0.3, alpha=alpha, zorder=3)
            bottom += val
        od = float(r.get("ondemand") or 0)
        if od > 0:
            # On-demand contractedCost is exact even on earlier weeks — do not hatch it.
            ax.bar(i, od, bottom=bottom, width=width, color=ONDEMAND_BAR,
                   edgecolor=BG, linewidth=0.3, zorder=4)
    from matplotlib.patches import Patch
    # Legend: Chat and Cursor always; other segments only when they have data in this window.
    handles = [Patch(facecolor=STACK_COLORS[k], edgecolor=BG, label=STACK_LABELS[k])
               for k in STACK_ORDER
               if k in STACK_ALWAYS_LEGEND or any(float(r.get(k) or 0) > 0 for r in rows)]
    if has_od:
        handles.append(Patch(facecolor=ONDEMAND_BAR, edgecolor=BG, label="On-demand"))
    if has_est:
        handles.append(Patch(facecolor="#5a5856", hatch="///", edgecolor=FG_DIM,
                             label="Estimated (earlier weeks)"))
    ax.margins(y=0.08)
    ax.set_ylabel("Dollars")
    ax.set_title(model.get("title") or "Dollars per day")
    legend_above(ax, handles)
    ax.grid(True, axis="y", alpha=0.35)
    labels = [r["label"] for r in rows]
    step = max(1, (len(rows) - 1) // 7)
    ticks = list(range(0, len(rows), step))
    if ticks[-1] != len(rows) - 1:
        ticks.append(len(rows) - 1)
    ax.set_xticks(ticks)
    ax.set_xticklabels([labels[i] for i in ticks], rotation=45, ha="right")
    fig.tight_layout()
    return fig


def chart_daily_tokens(days, products, table):
    """Legacy calendar-day chart; Tokens per day uses chart_tokens_per_day."""
    apply_dark_rc()
    fig, ax = plt.subplots(figsize=(11.4, 3.2))
    bottom = [0.0] * len(days)
    for p in products:
        vals = [table.get((d, p), {}).get("tokens", 0) / 1e6 for d in days]
        ax.bar(days, vals, bottom=bottom, label=display_name(p), color=color_for(p))
        bottom = [b + v for b, v in zip(bottom, vals)]
    ax.margins(y=0.08)
    ax.set_ylabel("Tokens (millions)")
    ax.set_title(f"Daily tokens by product ({days[0]} to {days[-1]})")
    ax.legend(loc="upper left", fontsize=8, ncol=min(4, len(products) or 1))
    ax.grid(True, axis="y", alpha=0.35)
    step = max(1, len(days) // 8)
    ax.set_xticks(days[::step])
    for lab in ax.get_xticklabels():
        lab.set_rotation(45)
        lab.set_ha("right")
    fig.tight_layout()
    return fig
# -------------------------------------------------------------- outputs + collect

def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def img_tag(b: bytes) -> str:
    return f'<img src="data:image/png;base64,{base64.b64encode(b).decode()}" style="max-width:100%">'


def build_html(ctx: dict) -> str:
    e = html.escape
    live = ctx.get("live") or {}
    model = ctx.get("week") or {}
    banner = f"<p class=banner>{e(ctx['banner'])}</p>" if ctx.get("banner") else ""
    week_pct = model.get("week_pct")
    if week_pct is not None and live.get("budget_cents"):
        head = (
            f"<p class=big>Current usage, as of {e(et(ctx['made_at']))}: {week_pct:.1f}% used</p>"
            f"<p>{fmt_dollars(cents_to_dollars(live['used_cents']))} of "
            f"{fmt_dollars(cents_to_dollars(live['budget_cents']))}"
            + (f" · {e(live['plan'])}" if live.get("plan") else "")
            + f" · resets in {e(human_delta(model.get('reset_in_s') or 0))} ({e(et(ctx['wend']))})</p>"
        )
    else:
        head = "<p class=warn>Live weekly limit is not available.</p>"
    legend = "".join(
        f"<span class=chip><i style='background:{BUDGET_COLOR.get(item['product'], ACCENT)}'></i>"
        f"{e(display_name(item['product']))} "
        f"{'' if item['pct'] is None else f'{item['pct']:.1f}%'}"
        f"{'' if item['dollars'] is None else ' · ' + fmt_dollars(item['dollars'])}</span>"
        for item in model.get("legend") or []
    )
    tiles = ""
    card_html = ""
    if live.get("budget_cents"):
        used_d = cents_to_dollars(live["used_cents"])
        bud_d = cents_to_dollars(live["budget_cents"])
        left_d = bud_d - used_d
        left_pct = 100 - (model.get("week_pct") or 0)
        t_today = model.get("adjusted") or 0
        left_today = model.get("left_today") or 0
        ts = ctx.get("token_stats") or {}
        today_tok = fmt_tokens(ts.get("today_total") or 0) if ts.get("today_total") else ""
        tiles = "<div class=tiles>" + "".join([
            f"<div><h3>Used so far</h3><b>{fmt_dollars(used_d)}  ·  {model.get('week_pct', 0):.1f}%</b><s>"
            + (f"{fmt_tokens(ts['week_total'])} tokens this week  ·  " if ts.get("week_total") else "")
            + f"of the {fmt_dollars(bud_d)} weekly budget</s></div>",
            f"<div><h3>Left in the week</h3><b>{fmt_dollars(left_d)}  ·  {left_pct:.1f}%</b><s>remaining</s></div>",
            f"<div><h3>Build / Bot</h3><b>"
            + " / ".join(
                f"{display_name(i['product']).replace('Grok ', '')} {i['pct']:.1f}%"
                + (f"  {fmt_dollars(i['dollars'])}" if i.get('dollars') is not None else "")
                for i in (model.get('legend') or []) if i.get('pct') is not None and i['product'] in ('grok-build', 'grok-bot')
            ) + "</b><s>"
            + (f"{fmt_tokens(ts.get('build') or 0)} / {fmt_tokens(ts.get('bot') or 0)} tokens this week"
               if ts.get("week_total") else "share of the weekly budget")
            + "</s></div>",
            f"<div><h3>Today's target</h3><b>{fmt_dollars(t_today / 100 * bud_d)}  ·  {t_today:.1f}%</b><s>adjusted target for today</s></div>",
            f"<div><h3>Left in today's budget</h3><b>"
            + (f"over by {fmt_dollars(abs(left_today) / 100 * bud_d)}  ·  {abs(left_today):.1f}%"
               if left_today < 0
               else f"{fmt_dollars(left_today / 100 * bud_d)}  ·  {left_today:.1f}%")
            + f"</b><s>today so far {fmt_dollars((model.get('today_pct') or 0) / 100 * bud_d)}  ·  {(model.get('today_pct') or 0):.1f}%"
            + (f"  ·  {today_tok} tokens" if today_tok else "")
            + "</s></div>",
            f"<div><h3>Time left in today's 24h</h3><b>{e(human_delta(model.get('time_left_s') or 0))}</b>"
            + f"<s>until {e(et(model['today_end'])) if model.get('today_end') else ''}</s></div>",
        ]) + "</div>"
        card = week_included_card_from_ctx(ctx, live, model)
        if card.get("recorded"):
            big = f"{e(card['used_pct_label'].split(' ',1)[0])} <span>used</span>"
            if card.get("dollar_label"):
                big += f"<div class=wc-sub>{e(card['dollar_label'])}</div>"
        else:
            big = f"{e(card['used_pct_label'])}<div class=wc-sub>{e(card.get('used_sub') or '')}</div>"
            if card.get("estimated"):
                big += (
                    f"<div class=wc-est>{e(card.get('estimate_label') or 'Estimated from tokens')}"
                    f"  {e(card.get('estimate_pct_label') or '')}</div>"
                )
                if card.get("dollar_label"):
                    big += f"<div class=wc-sub>{e(card['dollar_label'])}</div>"
        bar_cls = "wc-bar est" if card.get("estimated") and not card.get("recorded") else "wc-bar"
        card_html = (
            "<div class=weekly-card>"
            "<div class=wc-title>Weekly included usage</div>"
            f"<div class=wc-big>{big}</div>"
            f"<div class={bar_cls}>"
            f"<i class=build style='width:{(card.get('build_pct') or 0):.3f}%'></i>"
            f"<i class=bot style='width:{(card.get('bot_pct') or 0):.3f}%'></i>"
            "</div>"
            "<div class=wc-foot>"
            f"<span><i class=dot build></i> {e(card['build_label'])}</span>"
            f"<span><i class=dot bot></i> {e(card['bot_label'])}</span>"
            + (f"<span class=resets>{e(card['resets_label'])}</span>" if card.get("resets_label") else "")
            + "</div>"
            + (f"<p class=wc-est-note>{e(card['estimate_note'])}</p>" if card.get("estimate_note") else "")
            + "</div>"
        )
    week_total = ctx.get("week_total") or 1
    rows = []
    for p, t in ctx.get("split") or []:
        cents = (live.get("by_product_cents") or {}).get(p)
        dollars = fmt_dollars(cents_to_dollars(cents)) if cents is not None else "—"
        bpct = f"{100 * cents / live['budget_cents']:.1f}%" if cents is not None and live.get("budget_cents") else "—"
        rows.append(
            f"<tr><td>{e(display_name(p))}</td><td class=n>{fmt_int(t)}</td>"
            f"<td class=n>{100 * t / week_total:.1f}%</td><td class=n>{dollars}</td><td class=n>{bpct}</td></tr>"
        )
    mb = ctx.get("model_breakdown") or {}
    models_html = ""
    if mb.get("rows") or mb.get("note"):
        mrows = []
        for r in mb.get("rows") or []:
            name = e(r["model"]) if r["model"] else "<span class=dim>(no model name)</span>"
            cost = fmt_dollars(r["cost"]) if r.get("cost") is not None else "—"
            barw = max(min(r["share"], 100), 0)
            mrows.append(
                f"<tr><td class=mono>{name}</td><td>{e(r['product_short'])}</td>"
                f"<td class=n>{fmt_tokens(r['tokens'])}</td>"
                f"<td class=n><span class=mbar><i style='width:{barw:.2f}%'></i></span> {r['share']:.1f}%</td>"
                f"<td class=n>{cost}</td></tr>"
            )
        models_html = (
            "<h2>This week's models</h2>"
            + (f"<p class=note>{e(mb['note'])}</p>" if mb.get("note") else "")
            + "<table class=models><tr><th>Model</th><th>Product</th><th>Tokens</th><th>Share</th><th>Cost</th></tr>"
            + "".join(mrows) + "</table>"
        )
    od = ctx.get("ondemand_dollars")
    ondemand_html = (
        f"<p class=note>{e(ondemand_sentence(ctx))}</p>"
        if od
        else ""
    )
    eff = ctx.get("token_efficiency") or {}
    rate_boxes = eff.get("boxes") or price_rate_boxes(live, eff)
    rate_html = ""
    if rate_boxes:
        cells = "".join(
            f"<div><h3>{e(b['title'])}</h3><b>{e(b['value'])}</b>"
            + (f"<s>{e(b['sub'])}</s>" if b.get("sub") else "")
            + "</div>"
            for b in rate_boxes
        )
        foot = ""
        if eff.get("price_ratio"):
            foot += f"<p class=ratio>{e(eff['price_ratio'])}</p>"
        if eff.get("note"):
            foot += f"<p class=muted>{e(eff['note'])}</p>"
        rate_html = f"<div class=tiles>{cells}</div>{foot}"
    cache = ctx.get("cache_stats") or {}
    cache_html = ""
    if cache.get("products"):
        cells = "".join(
            f"<div><h3>{e(r['name'])}</h3><b>{r['cached_pct']:.1f}% of input cached</b>"
            f"<s>{fmt_tokens(r['cached_prompt'])} cached  ·  {fmt_tokens(r['prompt'])} fresh prompt</s></div>"
            for r in cache["products"] if r.get("input")
        )
        cache_html = (
            "<h2>Cached input this week</h2>"
            + (f"<p class=note>{e(cache.get('note') or '')}</p>" if cache.get("note") else "")
            + (f"<div class=tiles>{cells}</div>" if cells else "")
            + (f"<p class=muted>{e(cache.get('pricing_note') or '')}</p>" if cache.get("pricing_note") else "")
        )
    srcs = "".join(f"<li><b>{e(a)}</b>: {e(b)}</li>" for a, b in ctx.get("sources") or [])
    est = ""
    if model.get("estimated"):
        est = (f"<p class=note>Daily bars are estimated from each day's share of this week's "
               f"{e(model.get('weight_name') or 'tokens')}, scaled to the live weekly percent "
               f"({week_estimate_reason(model)}). Hatched bars are estimated. A whole bar is green if that day's total is at or under its own adjusted target, "
               "or red if it went over (each source has its own green shade, or its own red shade on an over-target day: Grok Build, Grok Bot, Grok Chat, Cursor; Other is grey). Each day's target is (100 minus the week percent already used at the start of that day) "
               "divided by the days left including that day. A short tick on the bar marks that target. "
               f"{week_tank_caption(model)} "
               "Days run from the live reset time to the same time the next day. "
               "The cumulative % under each day is the week total at the end of that day.</p>")
    else:
        est = (f"<p class=note>Daily bars are exact: each bar is one 24h day from the live reset time to the next, "
               f"from grok.com billing events bucketed by timestamp. The live weekly percent is split by this week's "
               f"{e(model.get('weight_name') or 'event weight')}. Solid bars = exact. A whole bar is green if that day's total is at or under its own adjusted target, "
               "or red if it went over (each source has its own green shade, or its own red shade on an over-target day: Grok Build, Grok Bot, Grok Chat, Cursor; Other is grey). Each day's target is (100 minus the week percent already used at the start of that day) "
               "divided by the days left including that day. A short tick on the bar marks that target. "
               f"{week_tank_caption(model)} "
               "The cumulative % under each day is the week total at the end of that day.</p>")
    return f"""<!doctype html><html><head><meta charset=utf-8><title>Grok usage</title>
<style>
body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;max-width:1120px;background:{BG};color:{FG}}}
table{{border-collapse:collapse;margin:8px 0}}td,th{{border:1px solid {GRID};padding:4px 10px}}
th{{background:{BG_PANEL}}}
.n{{text-align:right;font-variant-numeric:tabular-nums}}
.warn{{background:#3a3010;padding:8px 12px;border-left:4px solid #e0a800}}
.banner{{background:{BANNER_BG};color:{BANNER_FG};padding:12px 14px;border-left:6px solid #ff6b6b;font-weight:600}}
.big{{font-size:22px;font-weight:600}}
.note{{background:{BG_PANEL};padding:8px 12px;border-left:4px solid {ACCENT}}}
.efficiency{{margin:10px 8px 2px;color:{FG};font-size:13px;line-height:1.45}}
.muted{{margin:2px 8px 10px;color:{FG_DIM};font-size:12px;line-height:1.4}}
.ratio{{margin:6px 8px 2px;color:{FG};font-size:13px;font-weight:600}}
.muted{{margin:2px 8px 8px;color:{FG_DIM};font-size:12px;font-weight:400}}
small,.dim{{color:{FG_DIM}}}
.chip{{display:inline-flex;align-items:center;gap:8px;background:{BG_PANEL};padding:6px 12px;margin:0 8px 8px 0;border-radius:16px}}
.chip i{{display:inline-block;width:10px;height:10px;border-radius:50%}}
.tiles{{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:12px 0}}
.tiles div{{background:{BG_PANEL};padding:12px 14px;border-radius:8px}}
.tiles h3{{margin:0;font-size:12px;color:{FG_DIM};font-weight:600;text-transform:uppercase;letter-spacing:.03em}}
.tiles b{{display:block;font-size:22px;margin:4px 0}}
.tiles s{{text-decoration:none;color:{FG_DIM};font-size:12px}}
.weekly-card{{background:{WEEK_CARD_BG};border-radius:14px;padding:18px 20px 16px;margin:12px 0 4px}}
.weekly-card .wc-title{{color:{WEEK_CARD_TITLE};font-size:13px;font-weight:600}}
.weekly-card .wc-big{{font-size:28px;font-weight:650;color:{WEEK_CARD_BIG};margin:10px 0 14px;letter-spacing:-0.02em}}
.weekly-card .wc-big span{{font-weight:500;color:{WEEK_CARD_USED};font-size:22px}}
.weekly-card .wc-bar{{display:flex;height:6px;border-radius:4px;overflow:hidden;background:{WEEK_CARD_REMAIN}}}
.weekly-card .wc-bar i{{display:block;height:100%}}
.weekly-card .wc-bar i.build{{background:{WEEK_CARD_TEAL}}}
.weekly-card .wc-bar i.bot{{background:{WEEK_CARD_ORANGE}}}
.weekly-card .wc-bar.est i.build{{background:repeating-linear-gradient(135deg,{WEEK_CARD_TEAL_EST} 0 3px,{WEEK_CARD_TEAL_HATCH} 3px 6px)}}
.weekly-card .wc-bar.est i.bot{{background:repeating-linear-gradient(135deg,{WEEK_CARD_ORANGE_EST} 0 3px,{WEEK_CARD_ORANGE_HATCH} 3px 6px)}}
.weekly-card .wc-est{{font-size:16px;font-weight:600;color:{WEEK_CARD_BIG};margin-top:8px}}
.weekly-card .wc-est-note{{color:{WEEK_CARD_USED};font-size:12px;margin:10px 0 0;line-height:1.35}}
.weekly-card .wc-foot{{display:flex;align-items:center;gap:18px;margin-top:14px;color:{WEEK_CARD_LEGEND};font-size:13px}}
.weekly-card .wc-foot .dot{{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:8px;vertical-align:middle}}
.weekly-card .wc-foot .dot.build{{background:{WEEK_CARD_TEAL}}}
.weekly-card .wc-foot .dot.bot{{background:{WEEK_CARD_ORANGE}}}
.weekly-card .wc-foot .resets{{margin-left:auto;color:{WEEK_CARD_RESETS}}}
.models .mono{{font-family:Consolas,Cascadia Mono,monospace;font-size:13px}}
.mbar{{display:inline-block;width:88px;height:8px;background:{WEEK_CARD_REMAIN};border-radius:4px;vertical-align:middle;margin-right:8px}}
.mbar i{{display:block;height:100%;background:{WEEK_CARD_TEAL};border-radius:4px}}
</style></head><body>
<h1>Grok usage</h1>
<small>Made {e(et(ctx['made_at']))} on this computer. Last refreshed {e(et(ctx['made_at']))}. Reading data only; no Grok usage spent. Days of the week start at the reset time.</small>
{banner}
<p class=note><b>Per-bot split is not available here.</b> This page shows usage by product (Grok Bot as a whole, Grok Build, API, Cursor, Grok Chat). The busiest-bot section from the Grok Bot app is omitted.</p>
{head}
<div>{legend}</div>
{card_html}
{rate_html}
{tiles}
{ondemand_html}
<h2>This week's budget</h2>
{est}
{img_tag(ctx['png_week']) if ctx.get('png_week') else ''}
{('<h2>Cost per 1M tokens, ' + e(ctx.get('week_label') or 'selected week') + '</h2><p class=note>' + e(COST_WEEK_NOTE) + '</p>' + img_tag(ctx['png_costweek'])) if ctx.get('png_costweek') else ''}
{('<h2>Cost per 1M tokens, full history</h2><p class=note>' + e(COST_HIST_NOTE) + '</p>' + img_tag(ctx['png_cost'])) if ctx.get('png_cost') else ''}
{models_html}
<table><tr><th>Product</th><th>Tokens this week</th><th>Token share</th><th>Weekly included $</th><th>Share of weekly budget</th></tr>{''.join(rows)}</table>
<h2>Tokens per day</h2>
<p class=note>{e((ctx.get('tokens_per_day') or {}).get('note') or 'Each bar is one 24h reset-to-reset day, the same 7 days as the week chart, for the selected week. Stacked by Grok Build, Grok Bot, Grok Chat and Cursor (each only when it has usage), and Other.')}</p>
{img_tag(ctx['png_daily']) if ctx.get('png_daily') else ''}
{cache_html}
{('<h2>Cached share of input per day</h2><p class=note>Percent of prompt-side tokens that were cached prompt tokens, for each reset-to-reset day that has a stored usage split. query-daily-usage totals are not used here; they do not break out cache.</p>' + img_tag(ctx['png_cached'])) if ctx.get('png_cached') else ''}
<h2>Dollars per day</h2>
<p class=note>{e((ctx.get('dollars_per_day') or {}).get('note') or 'Included $ uses each product\'s own $/token from this week\'s usage-status $ and tokens, for the same 7 reset-to-reset days as the week chart. On-demand contractedCost is stacked on top when present.')}</p>
{img_tag(ctx['png_dollars']) if ctx.get('png_dollars') else ''}
<h2>Sources</h2><ul>{srcs}</ul>
</body></html>"""


def _summary_font(size: int, bold: bool = False):
    candidates = []
    windir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if bold:
        candidates += [windir / "segoeuib.ttf", windir / "seguiib.ttf", Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")]
    else:
        candidates += [windir / "segoeui.ttf", windir / "segoeui.ttf", Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")]
    try:
        from PIL import ImageFont
    except Exception:
        return None
    for p in candidates:
        try:
            if p.exists():
                return ImageFont.truetype(str(p), size)
        except Exception:
            continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def _draw_tile_grid(d, y, w, cards, font_h, font_v, font_s, text_w, cols=3, tile_h=110, gap=10) -> int:
    """Draw a Used-so-far-style card grid; returns the y below it."""
    if not cards:
        return y
    tile_w = (w - 16 - gap * (cols - 1)) // cols
    for i, item in enumerate(cards):
        if isinstance(item, dict):
            title, value, sub = item.get("title") or "", item.get("value") or "", item.get("sub") or ""
        else:
            title, value, sub = item
        col, row = i % cols, i // cols
        tx = 8 + col * (tile_w + gap)
        ty = y + row * (tile_h + gap)
        d.rounded_rectangle([tx, ty, tx + tile_w, ty + tile_h], radius=8, fill=BG_PANEL)
        d.text((tx + 14, ty + 10), (title or "").upper(), fill=FG_DIM, font=font_h)
        d.text((tx + 14, ty + 32), value, fill=FG, font=font_v)
        if sub:
            for j, wrap in enumerate(_wrap_text(sub, font_s, tile_w - 28, text_w)[:2]):
                d.text((tx + 14, ty + 68 + j * 16), wrap, fill=FG_DIM, font=font_s)
    rows = (len(cards) + cols - 1) // cols
    return y + rows * (tile_h + gap) + 4


def _draw_rate_boxes(d, y, w, live, eff, font_h, font_v, font_s, font_ratio, text_w) -> int:
    """Weekly budget + per-product rate boxes, then the Build/Bot ratio and note."""
    boxes = (eff or {}).get("boxes") or price_rate_boxes(live, eff)
    if not boxes:
        return y
    y = _draw_tile_grid(d, y, w, boxes, font_h, font_v, font_s, text_w)
    if (eff or {}).get("price_ratio"):
        d.text((8, y), eff["price_ratio"], fill=FG, font=font_ratio or font_h)
        y += 22
    if (eff or {}).get("note"):
        for wrap in _wrap_text(eff["note"], font_s, w - 24, text_w)[:2]:
            d.text((8, y), wrap, fill=FG_DIM, font=font_s)
            y += 16
    return y + 4


def _draw_price_block(d, y, w, eff, font_title, font_body, font_muted, text_w) -> int:
    """Back-compat wrapper: rate boxes when present, else the old compact lines."""
    boxes = (eff or {}).get("boxes") or []
    if boxes:
        return _draw_rate_boxes(d, y, w, {}, eff, font_title, font_title, font_muted, font_title, text_w)
    lines = list((eff or {}).get("price_lines") or [])
    if not lines:
        return y
    d.text((8, y), (eff or {}).get("price_title") or "Price per token", fill=FG, font=font_title)
    y += 24
    for line in lines:
        d.text((8, y), line, fill=FG, font=font_body)
        y += 20
    if (eff or {}).get("price_ratio"):
        d.text((8, y), eff["price_ratio"], fill=FG, font=font_title)
        y += 22
    if (eff or {}).get("note"):
        for wrap in _wrap_text(eff["note"], font_muted, w - 24, text_w)[:2]:
            d.text((8, y), wrap, fill=FG_DIM, font=font_muted)
            y += 16
    return y + 6


def render_top_boxes(ctx: dict) -> bytes:
    """PNG of the Weekly included usage card plus the new rate boxes (for chart-top-boxes.png)."""
    from PIL import Image, ImageDraw
    live = ctx.get("live") or {}
    model = ctx.get("week") or {}
    card = week_included_card_from_ctx(ctx, live, model)
    eff = ctx.get("token_efficiency") or {}
    boxes = eff.get("boxes") or price_rate_boxes(live, eff)
    nrows = (len(boxes) + 2) // 3 if boxes else 0
    box_h = nrows * 120 + (26 if eff.get("price_ratio") else 0) + (36 if eff.get("note") else 0)
    w, h = 1100, 8 + (168 if card else 0) + 10 + box_h + 8
    im = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(im)
    font_title = _summary_font(16, True) or _summary_font(16)
    font_big = _summary_font(36, True) or _summary_font(36)
    font_used = _summary_font(24)
    font_leg = _summary_font(16)
    font_body = _summary_font(13) or font_leg

    def text_w(text, font):
        if font is None:
            return 8 * len(text or "")
        try:
            return int(d.textlength(text, font=font))
        except Exception:
            box = d.textbbox((0, 0), text, font=font)
            return box[2] - box[0]

    y = 8
    if card:
        x0, y0, x1, y1 = 8, y, w - 8, y + 168
        d.rounded_rectangle([x0, y0, x1, y1], radius=14, fill=WEEK_CARD_BG)
        d.text((x0 + 20, y0 + 16), "Weekly included usage", fill=WEEK_CARD_TITLE, font=font_title)
        num, _, rest = (card.get("used_pct_label") or "0% used").partition(" ")
        d.text((x0 + 20, y0 + 44), num, fill=WEEK_CARD_BIG, font=font_big)
        d.text((x0 + 20 + text_w(num, font_big) + 8, y0 + 56), rest or "used", fill=WEEK_CARD_USED, font=font_used)
        bar_y = y0 + 108
        bar_x0, bar_x1 = x0 + 20, x1 - 20
        bar_w = bar_x1 - bar_x0
        d.rounded_rectangle([bar_x0, bar_y, bar_x1, bar_y + 6], radius=3, fill=WEEK_CARD_REMAIN)
        bx = bar_x0
        bw = bar_w * max(card.get("build_pct") or 0, 0) / 100.0
        ow = bar_w * max(card.get("bot_pct") or 0, 0) / 100.0
        if bw > 0:
            d.rectangle([bx, bar_y, bx + bw, bar_y + 6], fill=WEEK_CARD_TEAL)
            bx += bw
        if ow > 0:
            d.rectangle([bx, bar_y, bx + ow, bar_y + 6], fill=WEEK_CARD_ORANGE)
        foot = bar_y + 20
        lx = x0 + 20
        for color, label in ((WEEK_CARD_TEAL, card.get("build_label") or ""),
                             (WEEK_CARD_ORANGE, card.get("bot_label") or "")):
            d.ellipse([lx, foot + 5, lx + 8, foot + 13], fill=color)
            d.text((lx + 14, foot), label, fill=WEEK_CARD_LEGEND, font=font_leg)
            lx += 14 + text_w(label, font_leg) + 22
        if card.get("resets_label"):
            rw = text_w(card["resets_label"], font_leg)
            d.text((x1 - 20 - rw, foot), card["resets_label"], fill=WEEK_CARD_RESETS, font=font_leg)
        y = y1 + 10
    font_tile_h = _summary_font(12, True) or _summary_font(12)
    font_tile_v = _summary_font(22, True) or _summary_font(22)
    font_tile_s = _summary_font(13) or font_body
    y = _draw_rate_boxes(d, y, w, live, eff, font_tile_h, font_tile_v, font_tile_s, font_title, text_w)
    im = im.crop((0, 0, w, min(h, y + 8)))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def render_price_per_token(ctx: dict) -> bytes:
    """Alias kept so older callers still write a price-area screenshot."""
    return render_top_boxes(ctx)


def render_summary_top(ctx: dict) -> bytes:
    """PNG of the Weekly included usage card, Price per token, and the summary tiles."""
    from PIL import Image, ImageDraw
    live = ctx.get("live") or {}
    model = ctx.get("week") or {}
    ts = ctx.get("token_stats") or {}
    card = week_included_card_from_ctx(ctx, live, model)
    od = ctx.get("ondemand_dollars") or 0
    eff = ctx.get("token_efficiency") or {}
    od_h = 26 if od else 0
    boxes = eff.get("boxes") or price_rate_boxes(live, eff)
    nrows = (len(boxes) + 2) // 3 if boxes else 0
    cache = ctx.get("cache_stats") or {}
    cache_h = 26 + 120 if cache.get("products") else 0
    box_h = nrows * 120 + (26 if eff.get("price_ratio") else 0) + (36 if eff.get("note") else 0)
    w, h = 1100, 8 + 182 + box_h + 14 + 2 * 120 + cache_h + od_h + 16
    im = Image.new("RGB", (w, h), BG)
    d = ImageDraw.Draw(im)
    font_title = _summary_font(16, True) or _summary_font(16)
    font_big = _summary_font(36, True) or _summary_font(36)
    font_used = _summary_font(24)
    font_leg = _summary_font(16)
    font_tile_h = _summary_font(12, True) or _summary_font(12)
    font_tile_v = _summary_font(22, True) or _summary_font(22)
    font_tile_s = _summary_font(13)

    def text_w(text, font):
        if font is None:
            return 8 * len(text or "")
        try:
            return int(d.textlength(text, font=font))
        except Exception:
            box = d.textbbox((0, 0), text, font=font)
            return box[2] - box[0]

    y = 8
    if card:
        x0, y0, x1, y1 = 8, y, w - 8, y + 168
        d.rounded_rectangle([x0, y0, x1, y1], radius=14, fill=WEEK_CARD_BG)
        d.text((x0 + 20, y0 + 16), "Weekly included usage", fill=WEEK_CARD_TITLE, font=font_title)
        num, _, rest = (card.get("used_pct_label") or "0% used").partition(" ")
        d.text((x0 + 20, y0 + 44), num, fill=WEEK_CARD_BIG, font=font_big)
        d.text((x0 + 20 + text_w(num, font_big) + 8, y0 + 56), rest or "used", fill=WEEK_CARD_USED, font=font_used)
        bar_y = y0 + 108
        bar_x0, bar_x1 = x0 + 20, x1 - 20
        bar_w = bar_x1 - bar_x0
        d.rounded_rectangle([bar_x0, bar_y, bar_x1, bar_y + 6], radius=3, fill=WEEK_CARD_REMAIN)
        bx = bar_x0
        bw = bar_w * max(card.get("build_pct") or 0, 0) / 100.0
        ow = bar_w * max(card.get("bot_pct") or 0, 0) / 100.0
        if bw > 0:
            d.rectangle([bx, bar_y, bx + bw, bar_y + 6], fill=WEEK_CARD_TEAL)
            bx += bw
        if ow > 0:
            d.rectangle([bx, bar_y, bx + ow, bar_y + 6], fill=WEEK_CARD_ORANGE)
        foot = bar_y + 20
        lx = x0 + 20
        for color, label in ((WEEK_CARD_TEAL, card.get("build_label") or ""),
                             (WEEK_CARD_ORANGE, card.get("bot_label") or "")):
            d.ellipse([lx, foot + 5, lx + 8, foot + 13], fill=color)
            d.text((lx + 14, foot), label, fill=WEEK_CARD_LEGEND, font=font_leg)
            lx += 14 + text_w(label, font_leg) + 22
        if card.get("resets_label"):
            rw = text_w(card["resets_label"], font_leg)
            d.text((x1 - 20 - rw, foot), card["resets_label"], fill=WEEK_CARD_RESETS, font=font_leg)
        y = y1 + 10

    y = _draw_rate_boxes(d, y, w, live, eff, font_tile_h, font_tile_v, font_tile_s or font_leg, font_title, text_w)

    if live.get("budget_cents"):
        used_d = cents_to_dollars(live["used_cents"])
        bud_d = cents_to_dollars(live["budget_cents"])
        left_d = bud_d - used_d
        left_pct = 100 - (model.get("week_pct") or 0)
        t_today = model.get("adjusted") or 0
        left_today = model.get("left_today") or 0
        today_so_far = model.get("today_pct") or 0
        def share(i):
            name = display_name(i["product"]).replace("Grok ", "")
            bits = [f"{i['pct']:.1f}%"]
            if i.get("dollars") is not None:
                bits.append(fmt_dollars(i["dollars"]))
            return f"{name} " + "  ".join(bits)
        build_bot = " / ".join(
            share(i) for i in (model.get("legend") or [])
            if i.get("pct") is not None and i["product"] in ("grok-build", "grok-bot")
        ) or "—"
        if left_today < 0:
            left_today_val = f"over by {fmt_dollars(abs(left_today) / 100 * bud_d)}  ·  {abs(left_today):.1f}%"
        else:
            left_today_val = f"{fmt_dollars(left_today / 100 * bud_d)}  ·  {left_today:.1f}%"
        used_sub = f"of the {fmt_dollars(bud_d)} weekly budget"
        if ts.get("week_total"):
            used_sub = f"{fmt_tokens(ts['week_total'])} tokens this week  ·  " + used_sub
        build_sub = "share of the weekly budget"
        if ts.get("week_total") or ts.get("build") or ts.get("bot"):
            build_sub = f"{fmt_tokens(ts.get('build') or 0)} / {fmt_tokens(ts.get('bot') or 0)} tokens this week"
        today_sub = f"today so far {fmt_dollars(today_so_far / 100 * bud_d)}  ·  {today_so_far:.1f}%"
        if ts.get("today_total"):
            today_sub += f"  ·  {fmt_tokens(ts['today_total'])} tokens"
        cards = [
            ("Used so far", f"{fmt_dollars(used_d)}  ·  {model.get('week_pct', 0):.1f}%", used_sub),
            ("Left in the week", f"{fmt_dollars(left_d)}  ·  {left_pct:.1f}%", "remaining"),
            ("Build / Bot", build_bot, build_sub),
            ("Today's target", f"{fmt_dollars(t_today / 100 * bud_d)}  ·  {t_today:.1f}%", "adjusted target for today"),
            ("Left in today's budget", left_today_val, today_sub),
            ("Time left in today's 24h",
             human_delta(model.get("time_left_s") or 0),
             f"until {et(model['today_end'])}" if model.get("today_end") else ""),
        ]
        gap, cols = 10, 3
        tile_w = (w - 16 - gap * (cols - 1)) // cols
        tile_h = 110
        for i, (title, value, sub) in enumerate(cards):
            col, row = i % cols, i // cols
            tx = 8 + col * (tile_w + gap)
            ty = y + row * (tile_h + gap)
            d.rounded_rectangle([tx, ty, tx + tile_w, ty + tile_h], radius=8, fill=BG_PANEL)
            d.text((tx + 14, ty + 10), title.upper(), fill=FG_DIM, font=font_tile_h)
            d.text((tx + 14, ty + 32), value, fill=FG, font=font_tile_v)
            d.text((tx + 14, ty + 68), sub, fill=FG_DIM, font=font_tile_s)
        y = y + 2 * (tile_h + gap) + 8
    if od:
        d.text(
            (8, y),
            ondemand_sentence(ctx),
            fill=FG_DIM, font=font_tile_s or font_leg,
        )
        y += 22
    cache = ctx.get("cache_stats") or {}
    cache_cards = [
        (r["name"], f"{r['cached_pct']:.1f}% of input cached",
         f"{fmt_tokens(r['cached_prompt'])} cached  ·  {fmt_tokens(r['prompt'])} fresh prompt")
        for r in (cache.get("products") or []) if r.get("input")
    ]
    if cache_cards:
        y = _draw_tile_grid(d, y, w, cache_cards, font_tile_h, font_tile_v, font_tile_s or font_leg, text_w)
    # Crop leftover blank space below the last drawn row.
    im = im.crop((0, 0, w, min(h, y + 8)))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _wrap_text(text: str, font, max_w: int, text_w) -> list[str]:
    words = (text or "").split()
    line, lines = "", []
    for word in words:
        trial = (line + " " + word).strip()
        if text_w(trial, font) > max_w and line:
            lines.append(line)
            line = word
        else:
            line = trial
    if line:
        lines.append(line)
    return lines


def _draw_models_block(d, y: int, w: int, mb: dict, fonts: dict, text_w) -> int:
    """Draw the This week's models table starting at y; return the y under it."""
    font_title = fonts["title"]
    font_tile_h = fonts["tile_h"]
    font_leg = fonts["leg"]
    font_note = fonts.get("note") or fonts.get("tile_s") or font_leg
    mrows = list(mb.get("rows") or [])
    d.text((8, y), "This week's models", fill=FG, font=font_title)
    y += 28
    note = mb.get("note") or ""
    if note:
        for line in _wrap_text(note, font_note, w - 24, text_w)[:4]:
            d.text((8, y), line, fill=FG_DIM, font=font_note)
            y += 18
        y += 6
    xs = [8, 360, 500, 680, 940]
    headers = ["Model", "Product", "Tokens", "Share", "Cost"]
    for xh, lab in zip(xs, headers):
        d.text((xh, y), lab.upper(), fill=FG_DIM, font=font_tile_h)
    y += 22
    bar_max = 200
    for r in mrows:
        name = r["model"] if r["model"] else "(no model name)"
        d.text((xs[0], y), name, fill=FG if r["model"] else FG_DIM, font=font_leg)
        d.text((xs[1], y), r["product_short"], fill=FG, font=font_leg)
        d.text((xs[2], y), fmt_tokens(r["tokens"]), fill=FG, font=font_leg)
        bw = int(bar_max * max(min(r["share"], 100), 0) / 100.0)
        color = WEEK_CARD_TEAL if r["product"] == "grok-build" else WEEK_CARD_ORANGE
        d.rounded_rectangle([xs[3], y + 5, xs[3] + bar_max, y + 13], radius=3, fill=WEEK_CARD_REMAIN)
        if bw > 0:
            d.rectangle([xs[3], y + 5, xs[3] + bw, y + 13], fill=color)
        d.text((xs[3] + bar_max + 10, y), f"{r['share']:.1f}%", fill=FG, font=font_leg)
        cost = fmt_dollars(r["cost"]) if r.get("cost") is not None else "—"
        d.text((xs[4], y), cost, fill=FG, font=font_leg)
        y += 24
    return y


def render_window_preview(ctx: dict) -> bytes:
    """One PNG of the window's upper half: card + tiles, week budget, then models."""
    from PIL import Image, ImageDraw
    parts = []
    if ctx.get("png_summary"):
        parts.append(Image.open(io.BytesIO(ctx["png_summary"])).convert("RGB"))
    if ctx.get("png_week"):
        parts.append(Image.open(io.BytesIO(ctx["png_week"])).convert("RGB"))
    mb = ctx.get("model_breakdown") or {}
    mrows = list(mb.get("rows") or [])
    w = max([1100] + [im.width for im in parts])
    models_h = 0
    if mrows or mb.get("note"):
        models_h = 40 + (72 if mb.get("note") else 0) + 26 + 24 * max(len(mrows), 1) + 16
    h = sum(im.height for im in parts) + models_h + 8
    canvas = Image.new("RGB", (w, h), BG)
    y = 0
    for im in parts:
        if im.width != w:
            # pad on the sides; do not stretch the chart
            xoff = (w - im.width) // 2
            canvas.paste(im, (max(xoff, 0), y))
        else:
            canvas.paste(im, (0, y))
        y += im.height
    if models_h:
        d = ImageDraw.Draw(canvas)
        font_title = _summary_font(16, True) or _summary_font(16)
        font_leg = _summary_font(16)
        font_tile_h = _summary_font(12, True) or _summary_font(12)
        font_tile_s = _summary_font(13)
        def text_w(text, font):
            if font is None:
                return 8 * len(text or "")
            try:
                return int(d.textlength(text, font=font))
            except Exception:
                box = d.textbbox((0, 0), text, font=font)
                return box[2] - box[0]
        y = _draw_models_block(
            d, y + 8, w, mb,
            {"title": font_title, "tile_h": font_tile_h, "leg": font_leg, "tile_s": font_tile_s, "note": font_tile_s},
            text_w,
        )
        canvas = canvas.crop((0, 0, w, min(h, y + 8)))
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def write_outputs(ctx: dict) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    daily_rows = []
    for d in ctx.get("days") or []:
        for p in ctx.get("products") or []:
            v = ctx["table"].get((d, p), {})
            if v.get("tokens") or v.get("cost_usd"):
                daily_rows.append({
                    "date": d, "product": p,
                    "tokens": int(round(v.get("tokens") or 0)),
                    "source": v.get("source") or "",
                    "cost_usd": round(v.get("cost_usd") or 0, 6),
                    "cost_field": v.get("cost_field") or "",
                })
    write_csv(OUT_DIR / "daily-by-product.csv", daily_rows,
              ["date", "product", "tokens", "source", "cost_usd", "cost_field"])
    live = ctx.get("live") or {}
    model = ctx.get("week") or {}
    wrows = []
    for p, t in ctx.get("split") or []:
        cents = (live.get("by_product_cents") or {}).get(p)
        wrows.append({
            "week_start_et": et(ctx["wstart"]),
            "week_end_et": et(ctx["wend"]),
            "product": p,
            "tokens": int(round(t)),
            "token_share_pct": round(100 * t / (ctx.get("week_total") or 1), 2),
            "weekly_included_dollars": round(cents_to_dollars(cents), 2) if cents is not None else "",
            "live_used_cents": round(cents, 2) if cents is not None else "",
            "live_pct_of_budget": round(100 * cents / live["budget_cents"], 2) if cents is not None and live.get("budget_cents") else "",
        })
    write_csv(OUT_DIR / "weekly-split.csv", wrows,
              ["week_start_et", "week_end_et", "product", "tokens", "token_share_pct",
               "weekly_included_dollars", "live_used_cents", "live_pct_of_budget"])
    mb = ctx.get("model_breakdown") or {}
    if mb.get("rows"):
        mcsv = []
        for r in mb["rows"]:
            mcsv.append({
                "week_start_et": et(ctx["wstart"]),
                "week_end_et": et(ctx["wend"]),
                "model": r["model"],
                "product": r["product"],
                "tokens": int(round(r["tokens"])),
                "share_pct": round(r["share"], 3),
                "cost_dollars": round(r["cost"], 6) if r.get("cost") is not None else "",
                "events": r.get("events") or "",
            })
        write_csv(OUT_DIR / "weekly-models.csv", mcsv,
                  ["week_start_et", "week_end_et", "model", "product", "tokens", "share_pct", "cost_dollars", "events"])
    tpd = ctx.get("tokens_per_day") or {}
    if tpd.get("rows"):
        drows = []
        for r in tpd["rows"]:
            drows.append({
                "label": r["label"],
                "start_et": et(r["start"]),
                "end_et": et(r["end"]),
                **{f"{STACK_CSV[k]}_tokens": int(round(r[k])) for k in STACK_ORDER},
                "total_tokens": int(round(r["total"])),
                "source": r.get("source") or "",
            })
        write_csv(OUT_DIR / "tokens-per-day.csv", drows,
                  ["label", "start_et", "end_et"] + [f"{STACK_CSV[k]}_tokens" for k in STACK_ORDER]
                  + ["total_tokens", "source"])
    dpd = ctx.get("dollars_per_day") or {}
    if dpd.get("rows"):
        drows = []
        for r in dpd["rows"]:
            drows.append({
                "label": r["label"],
                "start_et": et(r["start"]),
                "end_et": et(r["end"]),
                **{f"{STACK_CSV[k]}_dollars": round(r[k], 4) for k in STACK_ORDER},
                "included_dollars": round(r["included"], 4),
                "ondemand_dollars": round(r["ondemand"], 4),
                "estimated": "yes" if r.get("estimated") else "",
            })
        write_csv(OUT_DIR / "dollars-per-day.csv", drows,
                  ["label", "start_et", "end_et"] + [f"{STACK_CSV[k]}_dollars" for k in STACK_ORDER]
                  + ["included_dollars", "ondemand_dollars", "estimated"])
    if model.get("buckets"):
        brows = []
        for i, b in enumerate(model["buckets"]):
            brows.append({
                "bucket": b["label"],
                "start_et": et(b["start"]),
                "end_et": et(b["end"]),
                "pct_of_weekly_limit": round(model["day_pct"][i], 3),
                "build_pct": round(model["day_split"][i].get("grok-build") or 0, 3),
                "bot_pct": round(model["day_split"][i].get("grok-bot") or 0, 3),
                "cumulative_pct": round(model["cumulative"][i], 3),
                "adjusted_target": round((model.get("day_targets") or [0] * (i + 1))[i], 3) if model.get("day_targets") else "",
                "estimated": "yes" if model.get("estimated") and not (model.get("current_i") is not None and i > model["current_i"]) else "",
            })
        write_csv(OUT_DIR / "weekly-budget-bars.csv", brows,
                  ["bucket", "start_et", "end_et", "pct_of_weekly_limit", "build_pct", "bot_pct", "cumulative_pct", "adjusted_target", "estimated"])
    if ctx.get("png_week"):
        (OUT_DIR / "chart-week-budget.png").write_bytes(ctx["png_week"])
    if ctx.get("png_daily"):
        (OUT_DIR / "chart-daily-tokens.png").write_bytes(ctx["png_daily"])
    if ctx.get("png_dollars"):
        (OUT_DIR / "chart-daily-dollars.png").write_bytes(ctx["png_dollars"])
    if ctx.get("png_summary"):
        (OUT_DIR / "chart-summary-top.png").write_bytes(ctx["png_summary"])
    if ctx.get("png_top_boxes") or ctx.get("png_price"):
        blob = ctx.get("png_top_boxes") or ctx.get("png_price")
        (OUT_DIR / "chart-top-boxes.png").write_bytes(blob)
        (OUT_DIR / "chart-price-per-token.png").write_bytes(blob)
    if ctx.get("png_cached"):
        (OUT_DIR / "chart-cached-share.png").write_bytes(ctx["png_cached"])
    if ctx.get("png_cost"):
        (OUT_DIR / "chart-cost-per-1m-history.png").write_bytes(ctx["png_cost"])
    if ctx.get("png_costweek"):
        (OUT_DIR / "chart-cost-per-1m-week.png").write_bytes(ctx["png_costweek"])
    cache = ctx.get("cache_stats") or {}
    if cache.get("products"):
        write_csv(OUT_DIR / "cached-input-week.csv", [
            {
                "product": r["product"],
                "name": r["name"],
                "cached_pct": round(r["cached_pct"], 2),
                "cached_prompt": int(r["cached_prompt"]),
                "fresh_prompt": int(r["prompt"]),
                "input": int(r["input"]),
                "completion": int(r.get("completion") or 0),
                "cache_write": int(r.get("cache_write") or 0),
                "events_with_split": r["events_with_split"],
                "events_total": r["events_total"],
            }
            for r in cache["products"]
        ], ["product", "name", "cached_pct", "cached_prompt", "fresh_prompt", "input",
            "completion", "cache_write", "events_with_split", "events_total"])
    if ctx.get("png_window"):
        (OUT_DIR / "chart-window.png").write_bytes(ctx["png_window"])
    (OUT_DIR / "dashboard.html").write_text(build_html(ctx), encoding="utf-8")


def _report(progress, label: str, done: int | None = None, total: int = 4) -> None:
    log(label)
    if progress:
        try:
            progress(label, done, total)
        except Exception:
            pass


def collect_data(args, progress=None, skip_network: bool = False, store_path: Path | None = None) -> dict:
    """Network and file reads only. No matplotlib, no Tk, safe on a worker thread.

    skip_network=True rebuilds the dashboard from the current store (a NAS
    snapshot copy, or the local usage.sqlite) without calling grok.com.
    """
    global _store_path_override
    prev = _store_path_override
    if store_path is not None:
        _store_path_override = Path(store_path)
    try:
        return _collect_data_impl(args, progress, skip_network=skip_network)
    finally:
        _store_path_override = prev


def _collect_data_impl(args, progress=None, skip_network: bool = False) -> dict:
    """Body of collect_data. Call collect_data() so the store path is restored."""
    sources: list[tuple[str, str]] = []
    banner = None
    banner_kind = None
    timings: dict[str, float] = {}
    today = datetime.now(TZ).date()
    start = today - timedelta(days=args.days - 1)
    end_excl = today + timedelta(days=1)

    key = None
    session = None
    if not skip_network:
        key = None if getattr(args, "no_api", False) else get_key()
        if not getattr(args, "no_live", False):
            session = get_cookie()

    work = {}
    if key:
        work["api"] = "Checking xAI API..."
    if session:
        work["weekly"] = "Checking grok.com weekly..."
        work["daily"] = "Checking grok.com daily..."
    if work:
        _report(progress, " / ".join(work.values()))

    api_tokens: dict = {}
    api_cost: dict = {}
    live = None
    live_tokens: dict = {}
    live_included: dict = {}
    live_cost: dict = {}
    live_daily_ok = False
    status_payload = status_why = status_kind = None
    daily_payload = daily_why = daily_kind = None

    snap_fetched_at = None  # when the collector last fetched grok.com (snapshot loads only)
    if skip_network:
        _report(progress, "Loading collector snapshot...")
        try:
            with open_store() as conn:
                live = load_latest_weekly_snapshot(conn)
                row = conn.execute("SELECT fetched_at FROM weekly_snapshots ORDER BY id DESC LIMIT 1").fetchone()
                snap_fetched_at = _parse_ts(row[0]) if row and row[0] else None
                live_tokens, live_included, live_cost = load_daily_points(conn, start, today)
                api_tokens, api_cost = load_api_days(conn, start, today)
            live_daily_ok = bool(live_tokens or live_cost)
            sources.append(("collector snapshot", f"read-only from {current_store_path().name}"))
            if live and live.get("pct") is not None:
                sources.append(("grok.com usage-status", "from last collector snapshot"))
            if live_daily_ok:
                sources.append(("grok.com query-daily-usage", "from last collector snapshot"))
            if api_tokens or api_cost:
                sources.append(("xAI Management API", "from last collector snapshot"))
            log(f"  loaded from collector snapshot ({current_store_path()})")
        except Exception as ex:
            log(f"  snapshot load failed: {type(ex).__name__}")
            crash_log("snapshot load failed", ex)
            banner, banner_kind = f"Could not read the collector snapshot ({type(ex).__name__}).", "error"

    def run_api():
        t0 = time.perf_counter()
        try:
            result = fetch_api(key, args.days)
        finally:
            key_local = None  # noqa: F841 — do not keep the key around
        timings["xAI API"] = time.perf_counter() - t0
        return result

    def run_weekly():
        t0 = time.perf_counter()
        result = fetch_usage_status(session)
        timings["grok.com weekly"] = time.perf_counter() - t0
        return result

    def run_daily():
        t0 = time.perf_counter()
        result = fetch_daily_usage(session, start, end_excl)
        timings["grok.com daily"] = time.perf_counter() - t0
        return result

    futures = {}
    if key or session:
        with ThreadPoolExecutor(max_workers=3) as pool:
            if key:
                futures[pool.submit(run_api)] = "api"
            if session:
                futures[pool.submit(run_weekly)] = "weekly"
                futures[pool.submit(run_daily)] = "daily"
            done_names = []
            for fut in as_completed(futures):
                name = futures[fut]
                done_names.append(name)
                remaining = [work[n] for n in work if n not in done_names]
                if remaining:
                    _report(progress, " / ".join(remaining), done=len(done_names))
                else:
                    _report(progress, "Finishing data...", done=len(done_names))
                if name == "api":
                    try:
                        api_tokens, api_cost, st = fut.result()
                        sources.append(("xAI Management API", st))
                        log(f"  {st} ({timings.get('xAI API', 0):.2f}s)")
                    except Exception as ex:
                        sources.append(("xAI Management API", f"failed: {type(ex).__name__}"))
                        log(f"  failed: {type(ex).__name__}: {sanitize_log_text(str(ex)[:200])} ({timings.get('xAI API', 0):.2f}s)")
                elif name == "weekly":
                    try:
                        status_payload, status_why, status_kind = fut.result()
                    except Exception as ex:
                        status_payload, status_why, status_kind = None, f"network error ({type(ex).__name__})", "error"
                        log(f"  usage-status failed: {type(ex).__name__}")
                elif name == "daily":
                    try:
                        daily_payload, daily_why, daily_kind = fut.result()
                    except Exception as ex:
                        daily_payload, daily_why, daily_kind = None, f"network error ({type(ex).__name__})", "error"
                        log(f"  query-daily-usage failed: {type(ex).__name__}")
        key = None

    cookie_for_events = None
    if skip_network:
        pass
    else:
        if not key and getattr(args, "no_api", False):
            sources.append(("xAI Management API", "skipped (--no-api)"))
        elif not any(a == "xAI Management API" for a, _ in sources) and not getattr(args, "no_api", False):
            sources.append(("xAI Management API", "skipped (no key)"))

        cookie_for_events = None
        if getattr(args, "no_live", False):
            sources.append(("grok.com live", "skipped (--no-live)"))
            log("  skipped (--no-live)")
        elif not session:
            banner_kind = "missing"
            banner = (
                "Live grok.com data is not available because no session is saved. "
                "Paste your grok.com Cookie header (click Paste cookie, or run with --setup-live). "
                "Daily figures will use the newest export CSV if one is present."
            )
            sources.append(("grok.com live", "skipped (no session saved)"))
            log("  " + banner)
        else:
            if status_payload is not None:
                try:
                    live = parse_live(status_payload)
                except Exception as ex:
                    live = None
                    log(f"  usage-status parse failed ({type(ex).__name__}); continuing.")
                if live and live.get("pct") is not None:
                    log(f"  usage-status ok: {live['pct']:.1f}% used "
                        f"({fmt_dollars(cents_to_dollars(live['used_cents']))} of "
                        f"{fmt_dollars(cents_to_dollars(live['budget_cents']))})"
                        f" ({timings.get('grok.com weekly', 0):.2f}s)")
                    sources.append((
                        "grok.com usage-status",
                        f"ok, {live['pct']:.1f}% used, "
                        f"{fmt_dollars(cents_to_dollars(live['used_cents']))} of "
                        f"{fmt_dollars(cents_to_dollars(live['budget_cents']))}",
                    ))
                else:
                    sources.append(("grok.com usage-status", "ok, but no weekly figures were found in the JSON"))
                    log("  usage-status ok, but no weekly figures were found")
            elif session:
                sources.append(("grok.com usage-status", status_why or "failed"))
                log("  " + (status_why or "usage-status failed"))
                banner, banner_kind = status_why, status_kind

            if session and status_kind != "expired":
                if daily_payload is not None:
                    try:
                        live_tokens, live_included, live_cost, daily_st = parse_daily_usage(daily_payload)
                    except Exception as ex:
                        daily_st = f"unexpected JSON ({type(ex).__name__})"
                        log(f"  query-daily-usage parse failed: {daily_st}")
                        sources.append(("grok.com query-daily-usage", daily_st))
                    else:
                        if live_tokens or live_cost:
                            live_daily_ok = True
                            sources.append(("grok.com query-daily-usage", daily_st))
                            log(f"  query-daily-usage {daily_st} ({timings.get('grok.com daily', 0):.2f}s)")
                        else:
                            sources.append(("grok.com query-daily-usage", "ok, but no daily points found"))
                            log("  query-daily-usage ok, but no daily points found")
                else:
                    sources.append(("grok.com query-daily-usage", daily_why or "failed"))
                    log("  " + (daily_why or "query-daily-usage failed"))
                    if not banner:
                        banner, banner_kind = daily_why, daily_kind
            cookie_for_events = session
            session = None

    event_rows = []
    event_fetch_stats: dict = {}
    try:
        exp_bf = Path(args.csv) if getattr(args, "csv", None) else find_export()
        if exp_bf and Path(exp_bf).exists():
            with open_store() as conn:
                n_bf = backfill_usage_split_from_csv(conn, Path(exp_bf))
                conn.commit()
            if n_bf:
                msg = f"{n_bf:,} events from {Path(exp_bf).name}"
                sources.append(("Cached-token CSV backfill", msg))
                log(f"  usage-split CSV backfill: {msg}")
            else:
                log(f"  usage-split CSV backfill: no new rows from {Path(exp_bf).name}")
    except Exception as ex:
        log(f"  usage-split CSV backfill failed: {type(ex).__name__}")
        crash_log("usage-split CSV backfill failed", ex)
    if cookie_for_events:
        _report(progress, "Checking grok.com events...", done=3, total=5)
        t_ev = time.perf_counter()
        wstart_pre, wend_pre, _ = weekly_window(live)
        history_start = datetime.combine(start, datetime.min.time(), tzinfo=TZ).astimezone(timezone.utc)
        if history_start > wstart_pre:
            history_start = wstart_pre
        try:
            ev_why, ev_kind, event_fetch_stats = refresh_event_store(
                cookie_for_events, history_start, datetime.now(timezone.utc), progress=progress,
            )
            timings["grok.com events"] = time.perf_counter() - t_ev
            sources.append(("grok.com query-billing-items", ev_why))
            log(f"  query-billing-items {ev_why} ({timings['grok.com events']:.2f}s)")
            if ev_kind in ("expired", "blocked") and not banner:
                banner, banner_kind = ev_why, ev_kind
        except Exception as ex:
            timings["grok.com events"] = time.perf_counter() - t_ev
            ev_why = f"failed: {type(ex).__name__}"
            sources.append(("grok.com query-billing-items", ev_why))
            log(f"  query-billing-items {ev_why} ({timings['grok.com events']:.2f}s)")
            crash_log("query-billing-items failed", ex)
        cookie_for_events = None

    if banner and not live_daily_ok and banner_kind in ("missing", "expired", "blocked") and "CSV" not in (banner or ""):
        banner = banner + " Daily figures will use the newest export CSV if one is present."

    log("[CSV] grok.com usage export CSV (fallback if live daily is missing) ...")
    csv_tokens, csv_od, events, c_last = {}, {}, [], None
    if live_daily_ok:
        sources.append(("grok.com export CSV", "not needed (live daily data was used)"))
        log("  skipped (live daily data was used)")
    else:
        t0 = time.perf_counter()
        exp = Path(args.csv) if getattr(args, "csv", None) else find_export()
        if exp and Path(exp).exists():
            csv_tokens, csv_od, c_first, c_last, nrows, events = read_export(Path(exp))
            msg = f"{Path(exp).name}: {nrows:,} rows, events through {et(c_last)} (fallback)"
            sources.append(("grok.com export CSV", msg))
            log(f"  {msg}")
        else:
            sources.append(("grok.com export CSV", "not found (export from grok.com/dashboard/usage into Downloads)"))
            log("  not found in Downloads or configured csv_search_dirs")
        timings["csv fallback"] = time.perf_counter() - t0

    empty = {
        "ok": False,
        "message": "no data: live daily failed and no Management key / export CSV was available",
        "sources": sources, "banner": banner or "No usage data could be loaded.",
        "banner_kind": banner_kind or "error", "live": live, "days": [], "products": [],
        "table": {}, "split": [], "week_total": 0, "token_stats": {}, "model_breakdown": {},
        "tokens_per_day": {}, "dollars_per_day": {}, "token_efficiency": {}, "cache_stats": {}, "ondemand_dollars": 0,
        "wstart": datetime.now(timezone.utc), "wend": datetime.now(timezone.utc), "wnote": "",
        "week": {}, "made_at": datetime.now(timezone.utc), "live_daily_ok": False,
        "timings": timings,
        "history_weeks": [], "history_views": {}, "view_is_current": True,
        "week_label": "", "week_chart_title": "This week's budget",
        "history_note": "", "history_banner": "",
    }
    if not live_tokens and not api_tokens and not csv_tokens:
        return empty

    t0 = time.perf_counter()
    days = [(start + timedelta(days=i)).isoformat() for i in range((today - start).days + 1)]
    products = sorted(
        {p for (_, p) in live_tokens} | {p for (_, p) in api_tokens} | {p for (_, p) in csv_tokens},
        key=lambda p: (p not in ("grok-build", "grok-bot", "grok-api"), p),
    )
    table: dict = {}
    api_prods = {x for (_, x) in api_tokens} | {x for (_, x) in api_cost}
    for d in days:
        for p in products:
            if live_daily_ok:
                tok, cost, src, field = live_tokens.get((d, p), 0.0), live_cost.get((d, p), 0.0), "live", "contractedCost"
            elif p in api_prods:
                tok, cost, src, field = api_tokens.get((d, p), 0.0), api_cost.get((d, p), 0.0), "api", "api_usd"
            else:
                tok, cost, src, field = csv_tokens.get((d, p), 0.0), csv_od.get((d, p), 0.0), "csv", "Pricing Contracted"
            table[(d, p)] = {"tokens": tok, "cost_usd": cost, "source": src, "cost_field": field}

    wstart, wend, wnote = weekly_window(live)
    buckets = week_buckets(wstart, wend)
    current_rate = None
    cost_history = None

    def _derived_from_store(c) -> None:
        nonlocal current_rate, cost_history
        try:
            current_rate = compute_current_rate(c, datetime.now(timezone.utc))
        except Exception as ex:
            log(f"  current rate unavailable: {type(ex).__name__}")
        try:
            cost_history = compute_cost_history(c, use_cache=True)
        except Exception as ex:
            log(f"  cost history unavailable: {type(ex).__name__}")

    try:
        with open_store() as conn:
            if live_daily_ok:
                upsert_daily_points(conn, live_tokens, live_included, live_cost)
            # Current rate: a snapshot load must read the collector's snapshots BEFORE
            # this window adds its own copy of the newest one at "now" (that copy would
            # pair stale cents with newer events); a live fetch includes its own fresh row.
            if skip_network:
                _derived_from_store(conn)
            save_weekly_snapshot(conn, live, wstart, wend)
            if not skip_network:
                _derived_from_store(conn)
            event_rows = events_in_window(conn, wstart, wend)
            conn.commit()
    except Exception as ex:
        log(f"  usage store write failed: {type(ex).__name__}")
        crash_log("usage store write failed", ex)
        event_rows = []
    split_tokens: dict = defaultdict(float)
    week_token_by: dict = defaultdict(float)
    week_included_by: dict = defaultdict(float)
    if live_daily_ok:
        for (d, p), val in live_tokens.items():
            i = assign_day_to_bucket(d, buckets)
            if i is None:
                continue
            split_tokens[p] += val
            week_token_by[(d, p)] += val
            week_included_by[(d, p)] += live_included.get((d, p), val)
        wnote += "; weekly bars use live daily buckets assigned by UTC noon into reset-time days"
    elif events:
        for dt, p, n in events:
            if wstart <= dt < wend:
                split_tokens[p] += n
                day = dt.astimezone(timezone.utc).strftime("%Y-%m-%d")
                week_token_by[(day, p)] += n
        wnote += f"; token split from the export (events through {et(c_last)})"
    else:
        for d in days:
            if day_in_week(d, wstart, wend):
                for p in products:
                    split_tokens[p] += table[(d, p)]["tokens"]
                    week_token_by[(d, p)] += table[(d, p)]["tokens"]
        wnote += "; token split by day from the Management API"
    split = sorted((kv for kv in split_tokens.items() if kv[1] > 0), key=lambda x: -x[1]) or [("none", 0)]
    week_total = sum(t for _, t in split)

    now = datetime.now(timezone.utc)
    week_model = build_week_model(
        live, buckets,
        week_token_by,
        week_included_by if live_daily_ok else {},
        products, now,
        event_rows=event_rows,
        event_stats=dict(event_fetch_stats or {}),
    )
    week_model["extra_days"] = compute_extra_by_day(
        event_rows, buckets, live_cost if live_daily_ok else {},
        cents_to_dollars(float((live or {}).get("budget_cents") or 0)))
    token_stats = compute_week_token_stats(
        event_rows, api_tokens, wstart, wend, now,
        today_start=week_model.get("today_start"),
        today_end=week_model.get("today_end") or now,
        live_tokens=live_tokens if live_daily_ok else None,
        range_start=start, range_end=today,
    )
    if token_stats.get("week_total"):
        wnote += (
            f"; tokens this week {fmt_tokens(token_stats['week_total'])} "
            f"(Build {fmt_tokens(token_stats['build'])}, Bot {fmt_tokens(token_stats['bot'])})"
        )
        sources.append(("Tokens this week", token_stats.get("source") or ""))
        if token_stats.get("days30_note"):
            sources.append(("Tokens on grok.com (range total)", token_stats["days30_note"]))

    model_breakdown = compute_model_breakdown(
        event_rows, wstart, wend,
        week_total=token_stats.get("week_total") or None,
    )
    if model_breakdown.get("rows"):
        named = [r for r in model_breakdown["rows"] if r["model"]]
        sources.append((
            "Models this week",
            f"{len(named)} named model(s) from stored billing items (displayExtras.model) in the reset-to-reset window; "
            + (model_breakdown.get("note") or "Build events included when they carry a model"),
        ))

    tokens_per_day, dollars_per_day, ondemand_dollars = build_daily_charts_for_week(
        event_rows, wstart, wend, live=live,
        live_tokens=live_tokens if live_daily_ok else None,
        live_cost=live_cost if live_daily_ok else None,
        is_current=True,
    )
    tpd_buckets = week_buckets(wstart, wend)
    if tokens_per_day.get("rows"):
        sources.append(("Tokens per day", tokens_per_day.get("note") or "this week's reset-to-reset days"))
    if ondemand_dollars:
        sources.append((
            "On-demand cost",
            f"{fmt_dollars(ondemand_dollars)} contractedCost from query-daily-usage over the daily range "
            f"(outside the weekly included usage)",
        ))
    token_efficiency = compute_token_efficiency(live, token_stats)
    try:
        add_current_rate_boxes(token_efficiency, current_rate)
    except Exception as ex:
        log(f"  current rate boxes unavailable: {type(ex).__name__}")
    if token_efficiency.get("line") or token_efficiency.get("price_lines"):
        sources.append(("Price per token", token_efficiency.get("line") or ""))
    if dollars_per_day.get("has_included") or dollars_per_day.get("ondemand_total"):
        sources.append(("Dollars per day", dollars_per_day.get("note") or ""))
    cache_stats = compute_cache_stats(
        event_rows, wstart, wend, tpd_buckets,
    )
    if cache_stats.get("products"):
        sources.append(("Cached input this week", cache_stats.get("note") or ""))

    if not week_model.get("estimated") and event_rows:
        wnote += (
            f"; weekly bars are exact reset-to-reset days from live resetsAt, "
            f"using {week_model.get('weight_name') or 'billing events'}"
        )
        est = week_model.get("event_stats") or {}
        used = (live or {}).get("used_cents")
        dollars = float(est.get("contracted_sum_dollars") or 0)
        inc_d = float(est.get("included_cost_sum_dollars") or 0)
        cost_dollars = inc_d if inc_d > 0 else dollars
        if used is not None:
            cents = cost_dollars * 100.0
            diff = cents - used
            est["used_cents"] = used
            est["cost_diff_cents"] = diff
            week_model["event_stats"] = est
            log(
                f"  event cost check: event {week_model.get('weight_name')} "
                f"{fmt_dollars(cost_dollars)} ({cents:.2f} cents) vs usage-status usedCents {used:.2f}; "
                f"difference {diff:.2f} cents"
            )
            if cost_dollars == 0:
                log(
                    f"  pricing.contracted was 0 on every stored event; "
                    f"bars use included-event tokens (sum {est.get('token_sum', 0):,.0f}) "
                    f"scaled to the live weekly percent"
                )
    elif week_model.get("estimated"):
        wnote += "; weekly bars estimated from daily points (billing events unavailable)"
    timings["assemble"] = time.perf_counter() - t0

    got = []
    for a, b in sources:
        bl = b.lower()
        if b.startswith(("skipped", "failed", "not found", "not needed")):
            continue
        if "refused" in bl or b.startswith("network") or "did not return" in b or "unexpected JSON" in b or "parse failed" in bl:
            continue
        got.append(a)
    message = "dashboard ready; sources used: " + ", ".join(got) if got else "dashboard built with limited sources"

    ctx = {
        "ok": True, "message": message, "sources": sources, "banner": banner, "banner_kind": banner_kind,
        "live": live, "days": days, "products": products, "table": table, "split": split,
        "week_total": week_total, "token_stats": token_stats, "model_breakdown": model_breakdown,
        "tokens_per_day": tokens_per_day, "dollars_per_day": dollars_per_day,
        "token_efficiency": token_efficiency, "cache_stats": cache_stats, "ondemand_dollars": ondemand_dollars,
        "cost_history": cost_history or {},
        "extra_usage": compute_extra_usage(event_rows, ondemand_dollars),
        "wstart": wstart, "wend": wend, "wnote": wnote, "week": week_model,
        # For a snapshot load, "Last refreshed" / "as of" is the time the collector
        # fetched the data, not the time the window reloaded it, so old data looks old.
        "made_at": snap_fetched_at or now, "live_daily_ok": live_daily_ok, "timings": timings,
        "api_tokens": api_tokens,
        "history_weeks": [],
        "history_views": {},
        "view_is_current": True,
        "week_label": week_range_label(wstart, wend, is_current=True),
        "week_chart_title": "This week's budget",
        "history_note": "",
        "history_banner": "",
    }
    try:
        with open_store() as conn:
            weeks, views = build_history_index(conn, wend, ctx, now)
        ctx["history_weeks"] = weeks
        ctx["history_views"] = views
        cal = build_included_estimate_calibration(ctx, views)
        ctx["included_estimate_cal"] = cal
        if weeks:
            current = next((w for w in weeks if w.get("is_current")), weeks[0])
            ctx["week_label"] = current.get("label") or ctx["week_label"]
        log(f"  stored weeks with data: {len(weeks)}"
            + (f" (oldest {weeks[-1]['label']})" if weeks else ""))
    except Exception as ex:
        log(f"  history week index failed: {type(ex).__name__}")
        crash_log("history week index failed", ex)
    if timings:
        log("  timings: " + ", ".join(f"{k} {v:.2f}s" for k, v in timings.items()))
    if live and live.get("pct") is not None:
        log(f"Weekly limit: {live['pct']:.1f}%  "
            f"{fmt_dollars(cents_to_dollars(live['used_cents']))} of "
            f"{fmt_dollars(cents_to_dollars(live['budget_cents']))}")
    if week_model and live and week_model.get("day_split"):
        bsum = sum((row.get("grok-build") or 0) for row in week_model["day_split"])
        osum = sum((row.get("grok-bot") or 0) for row in week_model["day_split"])
        by = live.get("by_product_cents") or {}
        bud = float(live.get("budget_cents") or 0) or 1.0
        bpct = 100.0 * float(by.get("grok-build") or 0) / bud
        opct = 100.0 * float(by.get("grok-bot") or 0) / bud
        log(f"  week-bar Build % sum {bsum:.2f}% vs usage-status {bpct:.2f}%; "
            f"Bot % sum {osum:.2f}% vs {opct:.2f}%")
    log("This week by product (tokens):")
    for p, t in split:
        extra = ""
        if live and p in (live.get("by_product_cents") or {}):
            extra = f"   included {fmt_dollars(cents_to_dollars(live['by_product_cents'][p]))}"
        log(f"  {p:<12} {fmt_int(t):>16}  {100 * t / (week_total or 1):5.1f}%{extra}")
    if model_breakdown.get("rows"):
        log("This week by model (billing items, reset-to-reset):")
        for r in model_breakdown["rows"]:
            label = r["model"] if r["model"] else "(no model name)"
            cost = f"  {fmt_dollars(r['cost'])}" if r.get("cost") is not None else ""
            log(f"  {label:<28} {r['product_short']:<6} {fmt_tokens(r['tokens']):>8}  {r['share']:5.1f}%{cost}")
        if model_breakdown.get("note"):
            log("  " + model_breakdown["note"])
    if tokens_per_day.get("rows"):
        log(f"Tokens per day: {tokens_per_day.get('title')}; {tokens_per_day.get('note')}")
    if token_efficiency.get("price_lines") or token_efficiency.get("line"):
        log("Price per token:")
        for line in token_efficiency.get("price_lines") or []:
            log("  " + line)
        if token_efficiency.get("price_ratio"):
            log("  " + token_efficiency["price_ratio"])
        if token_efficiency.get("note"):
            log("  " + token_efficiency["note"])
    if cache_stats.get("products"):
        log("Cached input this week:")
        for rec in cache_stats["products"]:
            log("  " + rec["line"])
        if cache_stats.get("note"):
            log("  " + cache_stats["note"])
        names = {r["product"]: r for r in cache_stats["products"]}
        b, o = names.get("grok-build"), names.get("grok-bot")
        if b and o and b.get("input") and o.get("input"):
            log(
                f"  Both products are highly cached this week "
                f"(Build {b['cached_pct']:.1f}%, Bot {o['cached_pct']:.1f}% of input), "
                f"so the per-token price difference is not explained by cache share alone. "
                f"Included events do not break out $ for cached vs fresh input (pricing.contracted is 0)."
                if (b["cached_pct"] >= 80 and o["cached_pct"] >= 80)
                else
                "  Included events do not break out $ for cached vs fresh input (pricing.contracted is 0)."
            )
        else:
            log("  Included events do not break out $ for cached vs fresh input (pricing.contracted is 0).")
    if dollars_per_day.get("rows"):
        log(f"Dollars per day: {dollars_per_day.get('title')}")
        exact = ", ".join(dollars_per_day.get("exact_labels") or []) or "(none)"
        est = ", ".join(dollars_per_day.get("estimated_labels") or []) or "(none)"
        log(f"  exact days (current week, per-product $/token): {exact}")
        log(f"  estimated days (this week's per-product $/token): {est}")
        rates = dollars_per_day.get("rates") or {}
        for key, label in (("grok-build", "Build"), ("grok-bot", "Bot")):
            r = rates.get(key) or {}
            if r.get("dollars_per_token"):
                log(f"  {label} rate {fmt_dollars(r['dollars_per_token'] * 1_000_000)} per 1M "
                    f"({fmt_tokens(r['tokens'])} tokens, {fmt_dollars(r['dollars'])})")
        by = (live or {}).get("by_product_cents") or {}
        for key, label in (("grok-build", "Build"), ("grok-bot", "Bot")):
            s = sum(row[key] for row in dollars_per_day["rows"] if not row.get("estimated"))
            target = cents_to_dollars(by.get(key) or 0)
            log(f"  current-week {label} $ sum {fmt_dollars(s)} vs usage-status {fmt_dollars(target)}")
        nov28 = next((row for row in dollars_per_day["rows"] if row.get("label") == "Nov 28"), None)
        if nov28:
            tpd_rows = (tokens_per_day or {}).get("rows") or []
            t28 = next((row for row in tpd_rows if row.get("label") == "Nov 28"), None)
            tok = ""
            if t28:
                tok = (f" tokens Build {t28['grok-build']:,.0f} / Bot {t28['grok-bot']:,.0f}")
            inc = sum(nov28[k] for k in STACK_ORDER)
            bshare = (100 * nov28["grok-build"] / inc) if inc else 0
            log(f"  Nov 28 dollars: Build {fmt_dollars(nov28['grok-build'])} / "
                f"Bot {fmt_dollars(nov28['grok-bot'])} "
                f"({bshare:.1f}% Build of included {fmt_dollars(inc)}){tok}")
        if dollars_per_day.get("ondemand_total"):
            log(f"  on-demand on top: {fmt_dollars(dollars_per_day['ondemand_total'])}")
    if ondemand_dollars:
        log(f"On-demand cost (this week): {fmt_dollars(ondemand_dollars)}")
    if banner:
        log("")
        log("BANNER: " + banner)
    return ctx


def render_pngs(ctx: dict) -> None:
    """Build PNG bytes for the HTML dashboard. Main thread only (TkAgg is not thread-safe)."""
    apply_dark_rc()
    try:
        ctx["png_summary"] = render_summary_top(ctx)
        ctx["png_top_boxes"] = render_top_boxes(ctx)
        ctx["png_price"] = ctx["png_top_boxes"]
    except Exception as ex:
        log(f"  summary image failed: {type(ex).__name__}")
        crash_log("summary image failed", ex)
    week_model = ctx.get("week") or {}
    fig_week = chart_week_budget(week_model) if week_model.get("buckets") else None
    fig_daily = chart_tokens_per_day(ctx.get("tokens_per_day") or {})
    fig_dollars = chart_dollars_per_day(ctx.get("dollars_per_day") or {})
    fig_cached = chart_cached_share({
        "title": "Cached share of input per day",
        "days": (ctx.get("cache_stats") or {}).get("days") or [],
    })
    ctx["png_week"] = fig_to_png(fig_week) if fig_week else b""
    ctx["png_daily"] = fig_to_png(fig_daily) if fig_daily else b""
    ctx["png_dollars"] = fig_to_png(fig_dollars) if fig_dollars else b""
    ctx["png_cached"] = fig_to_png(fig_cached) if fig_cached else b""
    try:
        fig_cost = chart_cost_history(ctx.get("cost_history") or {})
    except Exception as ex:
        log(f"  cost history chart failed: {type(ex).__name__}")
        fig_cost = None
    ctx["png_cost"] = fig_to_png(fig_cost) if fig_cost else b""
    fig_costweek = None
    try:
        fig_costweek = cost_week_figure(ctx)
    except Exception as ex:
        log(f"  cost week chart failed: {type(ex).__name__}")
    ctx["png_costweek"] = fig_to_png(fig_costweek) if fig_costweek else b""
    for fig in (fig_week, fig_daily, fig_dollars, fig_cached, fig_cost, fig_costweek):
        if fig is not None:
            plt.close(fig)
    try:
        ctx["png_window"] = render_window_preview(ctx)
    except Exception as ex:
        log(f"  window preview failed: {type(ex).__name__}")
        crash_log("window preview failed", ex)


def collect(args, progress=None, write_files: bool = True) -> dict:
    cache = None
    if not getattr(args, "force_fetch", False):
        cache = copy_nas_snapshot_to_cache()
    if cache is not None:
        ctx = collect_data(args, progress=progress, skip_network=True, store_path=cache)
    else:
        ctx = collect_data(args, progress=progress)
    if write_files and ctx.get("ok"):
        t0 = time.perf_counter()
        _report(progress, "Drawing charts...", done=3)
        render_pngs(ctx)
        write_outputs(ctx)
        (ctx.setdefault("timings", {}))["write files"] = time.perf_counter() - t0
        log(f"Dashboard : {OUT_DIR / 'dashboard.html'} ({ctx['timings']['write files']:.2f}s)")
        _report(progress, "Done", done=4)
    return ctx



def notify_done(ok: bool, msg: str) -> None:
    """Log the result and, if configured, run the optional notify command.

    notify_command (or GROK_USAGE_NOTIFY_COMMAND) is a command line or a JSON
    argument list. Placeholders: {status}, {message}, {job}. If unset, only
    the log line is written. The message is sanitized and contains no secrets.
    """
    status = "ok" if ok else "fail"
    safe = "".join(ch for ch in msg if ch.isalnum() or ch in " .,:-_/>")[:200] or "done"
    log("")
    log(f"Result: {status} - {safe}")
    raw = (os.environ.get("GROK_USAGE_NOTIFY_COMMAND") or NOTIFY_COMMAND or "").strip()
    if not raw:
        return
    try:
        parsed = json.loads(raw)
        parts = [str(p) for p in parsed] if isinstance(parsed, list) else None
    except Exception:
        parts = None
    if parts is None:
        import shlex
        parts = shlex.split(raw, posix=(os.name != "nt"))
    mapped = [
        str(p).replace("{status}", status).replace("{message}", safe).replace("{job}", NOTIFY_JOB)
        for p in parts
    ]
    if not mapped:
        return
    try:
        kwargs = {"timeout": 120}
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kwargs["startupinfo"] = si
        subprocess.run(mapped, **kwargs)
    except Exception as ex:
        log(f"(Could not run notify command: {type(ex).__name__})")


_fatal_done = False


def notify_fatal_crash(exc_name: str) -> None:
    """One optional notify (fail) if the process dies unexpectedly. No secrets in the message."""
    global _fatal_done
    if _fatal_done:
        return
    _fatal_done = True
    try:
        notify_done(False, f"Grok Usage window crashed ({exc_name})")
    except Exception:
        pass



# ------------------------------------------------------- remote collector (UI)
# The portable collector script has no GUI or host-specific scheduler code.
# This section is the desktop app's manager: it reads the published status and
# snapshot from snapshot_dir, talks to the collector host over SSH (when
# configured) for Start/Stop/Run now/Update cookie, and surfaces throttled
# failure alerts (optional notify command + a non-focus-stealing Windows toast).

def snapshot_mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def snapshot_is_fresh(path: Path, max_age: float = SNAPSHOT_FRESH_SEC) -> bool:
    m = snapshot_mtime(path)
    return m is not None and (time.time() - m) <= max_age


AUTO_REFRESH_SEC = 45        # how often the window checks the snapshot signature
AUTO_REFRESH_SETTLE_SEC = 5  # the new signature must hold this long before reloading


def snapshot_signature() -> tuple | None:
    """(mtime_ns, size) of the published collector snapshot, or None if absent.

    Only a stat: no network, nothing is read or locked.
    """
    try:
        src = NAS_SNAPSHOT
        if not str(src) or str(src) == "." or not src.is_file():
            return None
        st = src.stat()
        return (int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return None


def autorefresh_step(current, loaded, pending):
    """Decide what the auto-refresh timer does. Returns (action, new_pending).

    action: "none" (no snapshot or unchanged), "wait" (changed; check again
    after AUTO_REFRESH_SETTLE_SEC), or "reload" (changed and stable).
    """
    if current is None or current == loaded:
        return "none", None
    if current != pending:
        return "wait", current
    return "reload", None


def self_test_autorefresh() -> tuple[bool, str]:
    """No window: check the decision rules and that a file change changes the signature."""
    import tempfile
    global NAS_SNAPSHOT
    checks = [
        (autorefresh_step(None, None, None), ("none", None)),
        (autorefresh_step((1, 2), (1, 2), None), ("none", None)),
        (autorefresh_step((1, 3), (1, 2), None), ("wait", (1, 3))),
        (autorefresh_step((1, 4), (1, 2), (1, 3)), ("wait", (1, 4))),
        (autorefresh_step((1, 3), (1, 2), (1, 3)), ("reload", None)),
        (autorefresh_step((1, 3), None, (1, 3)), ("reload", None)),
    ]
    for got, want in checks:
        if got != want:
            return False, f"autorefresh_step gave {got}, expected {want}"
    saved = NAS_SNAPSHOT
    try:
        with tempfile.TemporaryDirectory() as d:
            NAS_SNAPSHOT = Path(d) / "usage.sqlite"
            if snapshot_signature() is not None:
                return False, "missing snapshot did not give None"
            NAS_SNAPSHOT.write_bytes(b"a")
            a = snapshot_signature()
            time.sleep(0.05)
            NAS_SNAPSHOT.write_bytes(b"ab")
            b = snapshot_signature()
            if a is None or b is None or a == b:
                return False, f"signature did not change ({a} -> {b})"
    finally:
        NAS_SNAPSHOT = saved
    return True, (f"ok: decision rules and file signature work; checks every {AUTO_REFRESH_SEC}s, "
                  f"reloads after {AUTO_REFRESH_SETTLE_SEC}s settle")


def self_test_current_rate(store_path: Path | None = None) -> tuple[bool, str]:
    """No window: check the 15-minute current rate on made-up stores, then on a store copy.

    Covers a steady rate, too little usage, zero cost change, a reset inside the window,
    the 100% cap, credits / on_demand events, an idle Build, and a stale newest snapshot.
    """
    import tempfile
    base = datetime(2026, 12, 8, 18, 0, tzinfo=timezone.utc)
    wk = datetime(2026, 12, 8, 1, 39, 39, tzinfo=timezone.utc)

    def make(snaps, events):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.executescript(
            "CREATE TABLE weekly_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, fetched_at TEXT, resets_at TEXT,"
            " used_cents REAL, budget_cents REAL, pct REAL, week_start TEXT, week_end TEXT, by_product_json TEXT);"
            "CREATE TABLE events (billing_item_id TEXT PRIMARY KEY, event_epoch REAL, product TEXT, usage_type TEXT, tokens REAL);"
        )
        for (t, ws, bot, build, pct) in snaps:
            by = {"grok-bot": bot}
            if build is not None:
                by["grok-build"] = build
            c.execute(
                "INSERT INTO weekly_snapshots(fetched_at, week_start, used_cents, budget_cents, pct, by_product_json) VALUES (?,?,?,?,?,?)",
                (t.isoformat(), ws.isoformat(), bot + (build or 0), 55395.0, pct, json.dumps(by)))
        for i, (t, prod, ut, tk) in enumerate(events):
            c.execute("INSERT INTO events VALUES (?,?,?,?,?)", (f"e{i}", t.timestamp(), prod, ut, tk))
        return c

    def steady(cents_per_5=30, tok_per_5=1_000_000, n=7, ws=wk, pct=20.0, usage="included", build=None):
        snaps = [(base + timedelta(minutes=5 * i), ws, 1000 + cents_per_5 * i, build, pct) for i in range(n)]
        events = [(base + timedelta(minutes=5 * i - 2), "grok-bot", usage, tok_per_5) for i in range(1, n)]
        return make(snaps, events)

    now = base + timedelta(minutes=31)
    problems: list[str] = []

    def check(name, cond):
        if not cond:
            problems.append(name)

    # 1. steady: 90 cents over 3M included tokens in 15 min = $0.30 per 1M
    cur = compute_current_rate(steady(), now)
    b = cur["products"].get("grok-bot", {})
    check("steady state", cur["state"] == "ok" and b.get("state") == "rate")
    check("steady $/1M", abs(b.get("per_million", 0) - 0.30) < 1e-9)
    check("steady $1 tokens", abs(b.get("tokens_per_dollar", 0) - 1_000_000 / 0.30) < 1)
    check("steady 1% tokens", abs(b.get("tokens_per_pct", 0) - 3_000_000 / (100 * 90 / 55395.0)) < 1)
    check("window is 15 min", abs((cur["window_end"] - cur["window_start"]).total_seconds() - 900) < 1)
    check("window label", cur.get("label", "").endswith("ET") and "–" in cur.get("label", ""))
    eff = {"products": [{"product": "grok-bot", "name": "Grok Bot"}], "boxes": [{"title": "Grok Bot", "value": "$0.32 per 1M tokens", "sub": ""}]}
    add_current_rate_boxes(eff, cur)
    titles = [x["title"] for x in eff["boxes"]]
    check("boxes appended", titles == ["Grok Bot", "Current rate, last 15 min", "Grok Bot, current"])
    check("week box untouched", eff["boxes"][0]["value"] == "$0.32 per 1M tokens")
    check("current box value", eff["boxes"][-1]["value"] == "$0.30 per 1M tokens")
    # 2. too few tokens, and 3. zero cost change
    cur = compute_current_rate(steady(tok_per_5=200_000), now)
    check("few tokens", cur["products"]["grok-bot"]["state"] == "few")
    cur = compute_current_rate(steady(cents_per_5=0), now)
    check("zero cost change", cur["products"]["grok-bot"]["state"] == "few")
    # 4. reset inside the window (new week_start partway through) and cents drop
    snaps = [(base + timedelta(minutes=5 * i), wk if i < 5 else wk + timedelta(days=7), 90000 if i < 5 else 20 * (i - 4), None, 99.0 if i < 5 else 0.1) for i in range(7)]
    cur = compute_current_rate(make(snaps, []), now)
    check("reset in window", cur["state"] == "reset" and not cur["products"])
    # 5. 100% cap
    cur = compute_current_rate(steady(pct=100.0), now)
    check("cap at 100%", cur["products"]["grok-bot"]["state"] == "capped")
    # 6. credits / on_demand events in the window
    for ut in ("credits", "on_demand"):
        c = steady()
        c.execute("INSERT INTO events VALUES (?,?,?,?,?)", ("x" + ut, (base + timedelta(minutes=27)).timestamp(), "grok-bot", ut, 500_000))
        check("extra events " + ut, compute_current_rate(c, now)["products"]["grok-bot"]["state"] == "capped")
    # 7. Build with a rate of its own, idle Build, and a stale newest snapshot
    snaps = [(base + timedelta(minutes=5 * i), wk, 1000 + 30 * i, 500 + 50 * i if i < 4 else 650, 20.0) for i in range(7)]
    events = [(base + timedelta(minutes=5 * i - 2), "grok-bot", "included", 1_000_000) for i in range(1, 7)]
    events += [(base + timedelta(minutes=5 * i - 2), "grok-build", "included", 2_000_000) for i in range(1, 4)]
    cur = compute_current_rate(make(snaps, events), now)
    check("build window rate", cur["products"]["grok-build"]["state"] in ("rate", "few"))
    check("bot with build", cur["products"]["grok-bot"]["state"] == "rate")
    snaps = [(base + timedelta(minutes=5 * i), wk, 1000 + 30 * i, 500, 20.0) for i in range(7)]
    cur = compute_current_rate(make(snaps, events[:6]), now)
    check("idle build", cur["products"]["grok-build"]["state"] == "few")
    cur = compute_current_rate(steady(), base + timedelta(minutes=70))
    eff = {"products": [{"product": "grok-bot", "name": "Grok Bot"}], "boxes": [{"title": "Grok Bot", "value": "x", "sub": ""}]}
    add_current_rate_boxes(eff, cur)
    check("stale note", "min old" in eff["boxes"][1]["sub"])
    # 8. empty store and gap in snapshots
    check("empty store", compute_current_rate(make([], []), now)["state"] == "nodata")
    snaps = [(base, wk, 1000, None, 20.0), (base + timedelta(minutes=50), wk, 2000, None, 21.0)]
    check("gap", compute_current_rate(make(snaps, []), now)["state"] == "nodata")
    if problems:
        return False, "failed: " + ", ".join(problems)
    detail = "synthetic checks passed"
    if store_path is not None:
        store_path = Path(store_path)
        if not store_path.is_file():
            return False, f"store not found: {store_path}"
        src = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
        cur = compute_current_rate(src, datetime.now(timezone.utc))
        src.close()
        bits = [f"state={cur['state']}"]
        if cur.get("label"):
            bits.append("window " + cur["label"])
        for prod, rec in (cur.get("products") or {}).items():
            if rec["state"] == "rate":
                bits.append(f"{prod} {fmt_dollars(rec['per_million'])} per 1M, $1 = {fmt_tokens(rec['tokens_per_dollar'])}, "
                            f"1% = {fmt_tokens(rec['tokens_per_pct'])}, {fmt_tokens(rec['tokens'])} tokens")
            else:
                bits.append(f"{prod} {rec['state']}: {rec.get('reason', '')}")
        detail += "; real store: " + "; ".join(bits)
    return True, detail


def self_test_week_switch(store_path: Path) -> tuple[bool, str]:
    """Hidden Tk check (never shown, never the real settings file): build the real window from a store copy, then walk
    the week selector and confirm the one-week cost chart redraws for each selected week."""
    import tempfile
    import shutil
    import types
    import tkinter as tk
    if SETTINGS_FILE.resolve() == _default_settings_path().resolve():
        return False, "refusing to use the real settings path (pass --settings-file)"
    store_path = Path(store_path)
    if not store_path.is_file():
        return False, f"store not found: {store_path}"
    tmp = Path(tempfile.mkdtemp(prefix="gu-weekswitch-"))
    problems: list[str] = []
    notes: list[str] = []
    orig_tk = tk.Tk

    class HiddenTk(orig_tk):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            self.withdraw()
            try:
                self.attributes("-alpha", 0)
            except Exception:
                pass

    app = None
    try:
        work = tmp / "usage.sqlite"
        shutil.copy(store_path, work)
        _set_state_dir_for_test(tmp)
        args = types.SimpleNamespace(days=30, no_api=True, no_live=True, no_prompt=True, csv=None, force_fetch=False,
                                     test_refreshes=0, screenshot=None, open=False, setup_live=False)
        ctx = collect_data(args, skip_network=True, store_path=work)
        weeks = ctx.get("history_weeks") or []
        if len(weeks) < 2:
            return False, "store copy has fewer than two stored weeks"
        tk.Tk = HiddenTk
        try:
            app = UsageApp(args, ctx=ctx)
        finally:
            tk.Tk = orig_tk
        app.root.update_idletasks()

        rec: list = []
        real_chart = chart_cost_week

        def recording_chart(wm, label=None):
            fig = real_chart(wm, label)
            if fig is not None:
                rec.append({"title": fig.axes[0].get_title(), "texts": " ".join(t.get_text() for t in fig.axes[0].texts),
                            "start": wm.get("start"), "has_data": wm.get("has_data")})
            return fig

        def shown_images():
            return [it for it in app._canvases if it.get("widget") is not None and it["widget"].master is app.costweek_host]

        globals()["chart_cost_week"] = recording_chart

        order = list(app.body.pack_slaves())
        ix = lambda w: order.index(w) if w in order else -1
        if not (0 <= ix(app.week_host) < ix(app.costweek_title) < ix(app.costweek_note) < ix(app.costweek_host)
                < ix(app.cost_title) < ix(app.cost_host) < ix(app.models_title)):
            problems.append("section order is not week budget, one-week cost, full history, models")
        seen = []
        keys = [w["key"] for w in weeks]
        for key in [keys[0]] + keys[1:] + [keys[0]]:
            n0 = len(rec)
            app._select_week(key)
            app.root.update_idletasks()
            w = next(x for x in weeks if x["key"] == key)
            if len(rec) != n0 + 1 or len(shown_images()) != 1:
                problems.append(f"one-week cost chart not redrawn once for {w['label']} ({len(rec) - n0} draws, {len(shown_images())} images)")
                continue
            title, texts = rec[-1]["title"], rec[-1]["texts"]
            lab = w["label"]
            lab = ("t" + lab[1:]) if lab.startswith("This week") else lab
            if lab not in title:
                problems.append(f"title for {w['label']} was '{title}'")
            if len(app.costweek_host.winfo_children()) != 1:
                problems.append("stale chart widgets for " + w["label"])
            seen.append(("no data" if "No cost data" in texts else "chart") + ":" + w["label"][:12])
        if not any(x.startswith("no data") for x in seen) or not any(x.startswith("chart") for x in seen):
            problems.append("expected both chart weeks and no-data weeks in the store")
        notes.append("walked " + ", ".join(seen))
        # a refresh-style repopulate keeps the selected week's chart
        app._select_week(keys[1])
        app.populate(apply_history_view(app._base_ctx or ctx, keys[1]))
        app.root.update_idletasks()
        if not rec or weeks[1]["label"] not in rec[-1]["title"] or len(shown_images()) != 1:
            problems.append("repopulate lost the selected week")
    finally:
        tk.Tk = orig_tk
        if "real_chart" in locals():
            globals()["chart_cost_week"] = real_chart
        if app is not None:
            try:
                app.root.destroy()
            except Exception:
                pass
        shutil.rmtree(tmp, ignore_errors=True)
    if problems:
        return False, "failed: " + "; ".join(problems)
    return True, "ok: " + "; ".join(notes)


def self_test_cost_week(store_path: Path | None = None, out_dir: Path | None = None) -> tuple[bool, str]:
    """No window: check the one-week $ per 1M chart (1-hour bins, week selection, gaps, no-data note) on made-up
    stores, then on a copy of a real store (PNGs go to out_dir when given)."""
    base = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc).timestamp()
    wk = datetime(2026, 12, 8, 1, 39, 39, tzinfo=timezone.utc).timestamp()
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    problems: list[str] = []

    def check(name, cond):
        if not cond:
            problems.append(name)

    def make(snaps, events):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.executescript(
            "CREATE TABLE weekly_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, fetched_at TEXT, resets_at TEXT,"
            " used_cents REAL, budget_cents REAL, pct REAL, week_start TEXT, week_end TEXT, by_product_json TEXT);"
            "CREATE TABLE events (billing_item_id TEXT PRIMARY KEY, event_epoch REAL, product TEXT, usage_type TEXT,"
            " tokens REAL, contracted REAL);"
        )
        for (t, ws, bot, used) in snaps:
            c.execute("INSERT INTO weekly_snapshots(fetched_at, used_cents, budget_cents, week_start, week_end, by_product_json) VALUES (?,?,?,?,?,?)",
                      (iso(t), used, 55395.0, iso(ws), iso(ws + 7 * 86400), json.dumps({"grok-bot": bot} if bot is not None else {})))
        for i, (t, prod, ut, tk, usd) in enumerate(events):
            c.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", (f"e{i}", t, prod, ut, tk, usd))
        return c

    def steady(hours, start=0, cents=30, tok=1_000_000, ws=wk, bot0=0):
        n = int(hours * 12)
        snaps = [(base + (start + i * 5 / 60) * 3600, ws, bot0 + cents * i, 1000 + cents * i) for i in range(n + 1)]
        events = [(base + (start + (i * 5 - 2) / 60) * 3600, "grok-bot", "included", tok, 0) for i in range(1, n + 1)]
        return snaps, events

    W = 7 * 86400
    # 1. steady $0.30 per 1M in 1-hour bins, on_demand and credits inside the week
    s, e = steady(9)
    e = e + [(base + 3600, "grok-bot", "credits", 50_000_000, 0), (base + 7200, "grok-bot", "on_demand", 9_000_000, 5.0)]
    m = compute_cost_history(make(s, e))
    wm = compute_cost_week(m, wk, wk + W)
    bins = wm["bins"]["grok-bot"]
    check("hourly bins (8-10)", 8 <= len(bins) <= 10)
    check("bin rate 0.30", bins and all(abs(b["rate"] - 0.30) < 1e-9 for b in bins))
    check("bin tokens 12M", bins and all(abs(b["tokens"] - 12_000_000) < 1 for b in bins[1:-1]))
    check("week avg 0.30", abs((wm["avg"].get("grok-bot") or 0) - 0.30) < 1e-9)
    check("on-demand + credits in week", len(wm["on_demand"]) == 1 and len(wm["credits"]) == 1)
    check("has data", wm["has_data"])
    # 2. thin hours skipped (600k tokens per hour)
    s, e = steady(3, tok=50_000, cents=1)
    check("thin hours skipped", not compute_cost_week(compute_cost_history(make(s, e)), wk, wk + W)["bins"]["grok-bot"])
    # 3. two weeks: each selected week shows only its own bins and average
    ws2 = base + 5.25 * 3600
    s1, e1 = steady(5)
    s2, e2 = steady(5, start=5.5, ws=ws2, cents=60)
    m = compute_cost_history(make(s1 + s2, e1 + e2))
    w1 = compute_cost_week(m, wk, ws2)
    w2 = compute_cost_week(m, ws2, ws2 + W)
    check("week 1 rate 0.30 only", w1["bins"]["grok-bot"] and all(abs(b["rate"] - 0.30) < 1e-9 for b in w1["bins"]["grok-bot"]))
    check("week 2 rate 0.60 only", w2["bins"]["grok-bot"] and all(abs(b["rate"] - 0.60) < 1e-9 for b in w2["bins"]["grok-bot"]))
    check("week averages follow selection", abs(w1["avg"]["grok-bot"] - 0.30) < 1e-9 and abs(w2["avg"]["grok-bot"] - 0.60) < 1e-9)
    check("bins stay inside the week", all(wk <= b["t"] < ws2 for b in w1["bins"]["grok-bot"]))
    # 4. before snapshots began: no-data note and a short figure
    old = compute_cost_week(m, wk - 14 * 86400, wk - 7 * 86400)
    check("old week no data", not old["has_data"] and old["reason"].startswith("No cost data for this week"))
    fo = chart_cost_week(old, "Nov 9 – Nov 16, 2026")
    check("no-data figure", fo is not None and fo.get_size_inches()[1] < 3)
    if fo is not None:
        check("no-data text", any("No cost data" in t.get_text() for t in fo.axes[0].texts))
        plt.close(fo)
    # 5. a collector gap over 30 minutes breaks the line and is shaded; $ signs are literal
    sa, ea = steady(4)
    sb, eb = steady(4, start=11, bot0=5000)
    m = compute_cost_history(make(sa + sb, ea + eb))
    wm = compute_cost_week(m, wk, wk + W)
    check("gap recorded", len(wm["gaps"]) == 1)
    fig = chart_cost_week(wm, "This week (Dec 8 – Dec 15, 2026)")
    check("chart drawn", fig is not None)
    if fig is not None:
        bot_lines = [ln for ln in fig.axes[0].lines if ln.get_marker() == "o"]
        check("gap breaks the line", len(bot_lines) == 2)
        png = fig_to_png(fig)
        check("png bytes", png[:8] == b"\x89PNG\r\n\x1a\n")
        from matplotlib.text import Text
        dollars = [t for t in fig.findobj(Text) if "$" in (t.get_text() or "")]
        check("dollar texts present", len(dollars) > 0)
        check("mathtext off", all((hasattr(t, "get_parse_math") and not t.get_parse_math()) or "\\$" in t.get_text() for t in dollars))
        check("title follows week label", "this week (Dec 8" in fig.axes[0].get_title())
        plt.close(fig)
    check("empty model", not compute_cost_week({}, wk, wk + W)["has_data"])
    if problems:
        return False, "failed: " + ", ".join(problems)
    detail = "synthetic checks passed"
    if store_path is not None:
        store_path = Path(store_path)
        if not store_path.is_file():
            return False, f"store not found: {store_path}"
        src = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
        m = compute_cost_history(src)
        src.close()
        if not m or not m.get("resets"):
            return False, "real store gave no cost history"
        parts, last_png = [], None
        starts = list(m["resets"]) + [m["resets"][0] - 7 * 86400]
        for st in sorted(starts):
            wm = compute_cost_week(m, st, st + 7 * 86400)
            fig = chart_cost_week(wm, datetime.fromtimestamp(st, TZ).strftime("Week of %b %d"))
            if fig is None:
                return False, "no figure for week " + str(st)
            png = fig_to_png(fig)
            plt.close(fig)
            parts.append("%s %s" % (datetime.fromtimestamp(st, TZ).strftime("%b %d"),
                                    ("%d Bot/%d Build bins" % (len(wm["bins"]["grok-bot"]), len(wm["bins"]["grok-build"]))) if wm["has_data"] else "no data"))
            if out_dir is not None:
                Path(out_dir).mkdir(parents=True, exist_ok=True)
                (Path(out_dir) / ("cost-week-" + datetime.fromtimestamp(st, TZ).strftime("%Y%m%d") + ".png")).write_bytes(png)
        detail += "; real store weeks: " + ", ".join(parts)
        if out_dir is not None:
            detail += f"; wrote cost-week-*.png in {out_dir}"
    return True, detail


def self_test_cost_history(store_path: Path | None = None, out_dir: Path | None = None) -> tuple[bool, str]:
    """No window: check the full-history $ per 1M chart data and drawing on made-up stores,
    then on a copy of a real store (a PNG goes to out_dir when given)."""
    base = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc).timestamp()
    wk = datetime(2026, 12, 8, 1, 39, 39, tzinfo=timezone.utc).timestamp()
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat()
    problems: list[str] = []

    def check(name, cond):
        if not cond:
            problems.append(name)

    def make(snaps, events):
        c = sqlite3.connect(":memory:")
        c.row_factory = sqlite3.Row
        c.executescript(
            "CREATE TABLE weekly_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, fetched_at TEXT, resets_at TEXT,"
            " used_cents REAL, budget_cents REAL, pct REAL, week_start TEXT, week_end TEXT, by_product_json TEXT);"
            "CREATE TABLE events (billing_item_id TEXT PRIMARY KEY, event_epoch REAL, product TEXT, usage_type TEXT,"
            " tokens REAL, contracted REAL);"
        )
        for (t, ws, bot, used) in snaps:
            c.execute("INSERT INTO weekly_snapshots(fetched_at, used_cents, budget_cents, week_start, week_end, by_product_json) VALUES (?,?,?,?,?,?)",
                      (iso(t), used, 55395.0, iso(ws), iso(ws + 7 * 86400), json.dumps({"grok-bot": bot} if bot is not None else {})))
        for i, (t, prod, ut, tk, usd) in enumerate(events):
            c.execute("INSERT INTO events VALUES (?,?,?,?,?,?)", (f"e{i}", t, prod, ut, tk, usd))
        return c

    def steady(hours, start=0, cents=30, tok=1_000_000, ws=wk, bot0=0):
        n = int(hours * 12)
        snaps = [(base + (start + i * 5 / 60) * 3600, ws, bot0 + cents * i, 1000 + cents * i) for i in range(n + 1)]
        events = [(base + (start + (i * 5 - 2) / 60) * 3600, "grok-bot", "included", tok, 0) for i in range(1, n + 1)]
        return snaps, events

    # 1. steady $0.30 per 1M, bins, and noise from credits / on_demand tokens
    s, e = steady(9)
    e = e + [(base + 3600, "grok-bot", "credits", 50_000_000, 0), (base + 7200, "grok-bot", "on_demand", 9_000_000, 5.0)]
    m = compute_cost_history(make(s, e))
    bins = m["products"]["grok-bot"]["bins"]
    check("bins exist", len(bins) >= 2)
    check("bin rate 0.30", bins and all(abs(b["rate"] - 0.30) < 1e-9 for b in bins))
    check("week avg 0.30", m["weeks"] and abs(m["weeks"][0]["avg"]["grok-bot"] - 0.30) < 1e-9)
    check("on-demand point", len(m["on_demand"]) == 1 and abs(m["on_demand"][0]["rate"] - 5.0 / 9.0) < 1e-9)
    check("credits span", len(m["credits"]) == 1)
    # 2. bins under 2M tokens skipped
    s, e = steady(3, tok=20_000, cents=1)
    check("thin bins skipped", not compute_cost_history(make(s, e)).get("products", {}).get("grok-bot", {}).get("bins"))
    # 3. a reset: two weeks, no negative or crossing segment, two week averages
    s1, e1 = steady(5)
    s2, e2 = steady(5, start=5.5, ws=base + 5.25 * 3600, cents=60, bot0=0)
    m = compute_cost_history(make(s1 + s2, e1 + e2))
    check("two weeks", len(m["weeks"]) == 2 and len(m["resets"]) == 2)
    check("reset bins", all(b["rate"] > 0 for b in m["products"]["grok-bot"]["bins"]))
    check("week 2 avg 0.60", abs(m["weeks"][1]["avg"]["grok-bot"] - 0.60) < 1e-9)
    # 4. capped snapshots are left out
    s, e = steady(6)
    s = [(t, w, b, (55395.0 if i > 40 else u)) for i, (t, w, b, u) in enumerate(s)]
    m = compute_cost_history(make(s, e))
    check("capped spans", len(m["capped_spans"]) > 0)
    # 5. a gap over about 6 hours breaks the line (two drawn lines), and $ signs are literal
    sa, ea = steady(4)
    sb, eb = steady(4, start=11, bot0=5000)
    m = compute_cost_history(make(sa + sb, ea + eb))
    fig = chart_cost_history(m)
    check("chart drawn", fig is not None)
    if fig is not None:
        bot_lines = [ln for ln in fig.axes[0].lines if ln.get_marker() == "o"]
        check("gap breaks the line", len(bot_lines) == 2)
        png = fig_to_png(fig)
        check("png bytes", png[:8] == b"\x89PNG\r\n\x1a\n")
        from matplotlib.text import Text
        dollars = [t for t in fig.findobj(Text) if "$" in (t.get_text() or "")]
        check("dollar texts present", len(dollars) > 0)
        check("mathtext off", all((hasattr(t, "get_parse_math") and not t.get_parse_math()) or "\\$" in t.get_text() for t in dollars))
        plt.close(fig)
    # 5b. a stray snapshot with no by-product split (collector hiccup) is ignored, not read as a drop to zero
    s, e = steady(6)
    s = [(t, w, (None if i == 40 else b), u) for i, (t, w, b, u) in enumerate(s)]
    m = compute_cost_history(make(s, e))
    check("stray empty split ignored", m["weeks"] and abs(m["weeks"][0]["avg"]["grok-bot"] - 0.30) < 0.02
          and all(0.2 < b["rate"] < 0.45 for b in m["products"]["grok-bot"]["bins"]))
    # 6. too little data
    check("empty store", compute_cost_history(make([], [])) == {})
    check("no chart for empty", chart_cost_history({}) is None)
    if problems:
        return False, "failed: " + ", ".join(problems)
    detail = "synthetic checks passed"
    if store_path is not None:
        store_path = Path(store_path)
        if not store_path.is_file():
            return False, f"store not found: {store_path}"
        src = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True)
        src.row_factory = sqlite3.Row
        t0 = time.perf_counter()
        m = compute_cost_history(src)
        secs = time.perf_counter() - t0
        src.close()
        if not m:
            return False, "real store gave no cost history"
        nb = {p: len(m["products"][p]["bins"]) for p in COST_HIST_PRODUCTS}
        fig = chart_cost_history(m)
        if fig is None:
            return False, "real store gave no chart"
        png = fig_to_png(fig)
        plt.close(fig)
        last = m["products"]["grok-bot"]["bins"][-1] if m["products"]["grok-bot"]["bins"] else None
        wk_txt = ", ".join("%s %s" % (datetime.fromtimestamp(w["start"], TZ).strftime("%b %d"),
                                      fmt_dollars(w["avg"]["grok-bot"]) if w["avg"].get("grok-bot") else "n/a") for w in m["weeks"])
        detail += (f"; real store: Bot {nb['grok-bot']} bins, Build {nb['grok-build']} bins, {len(m['weeks'])} weeks ({wk_txt}), "
                   f"{len(m['on_demand'])} paid on-demand, {len(m['credits'])} credits period, "
                   f"last Bot bin {fmt_dollars(last['rate']) if last else 'n/a'} per 1M, computed in {secs:.2f}s, png {len(png)} bytes")
        if out_dir is not None:
            Path(out_dir).mkdir(parents=True, exist_ok=True)
            (Path(out_dir) / "cost-history.png").write_bytes(png)
            detail += f"; wrote cost-history.png in {out_dir}"
    return True, detail


def self_test_week_history(store_path: Path, out_dir: Path) -> tuple[bool, str]:
    """No window: list stored weeks, build past-week views, render charts to PNGs.

    Uses a temp state directory and a copy of the store so nothing is written next
    to the live app's settings or the collector snapshot.
    """
    import tempfile
    import types

    store_path = Path(store_path)
    out_dir = Path(out_dir)
    if not store_path.is_file():
        return False, f"store not found: {store_path}"
    out_dir.mkdir(parents=True, exist_ok=True)
    saved_state = STATE_DIR
    try:
        tmp = Path(tempfile.mkdtemp(prefix="grok-usage-hist-"))
        _set_state_dir_for_test(tmp)
        work = tmp / "usage-test.sqlite"
        src = sqlite3.connect(str(store_path))
        dst = sqlite3.connect(str(work))
        src.backup(dst)
        dst.close()
        src.close()
        args = types.SimpleNamespace(days=30, no_api=True, no_live=True, no_prompt=True, csv=None)
        ctx = collect_data(args, skip_network=True, store_path=work)
        weeks = ctx.get("history_weeks") or []
        if len(weeks) < 2:
            return False, f"expected several stored weeks, got {len(weeks)}"
        current = [w for w in weeks if w.get("is_current")]
        if len(current) != 1:
            return False, f"expected one current week, got {len(current)}"
        official = [w for w in weeks if w.get("has_official_pct")]
        past = [w for w in weeks if not w.get("is_current")]
        if not past:
            return False, "no past weeks with stored data"
        written: list[str] = []

        def render(week: dict, tag: str) -> dict:
            view = apply_history_view(ctx, week["key"])
            model = dict(view.get("week") or {})
            if not model.get("buckets"):
                raise RuntimeError(f"no week model for {week['label']}")
            if week.get("is_current"):
                model["chart_title"] = model.get("chart_title") or "This week's budget"
            fig = chart_week_budget(model)
            dest = out_dir / f"week-history-{tag}.png"
            dest.write_bytes(fig_to_png(fig))
            try:
                plt.close(fig)
            except Exception:
                pass
            if not dest.is_file() or dest.stat().st_size < 1000:
                raise RuntimeError(f"chart PNG was not written: {dest}")
            written.append(dest.name)
            card = week_included_card_from_ctx(view)
            dest = out_dir / f"week-history-{tag}-included-card.png"
            dest.write_bytes(render_week_included_card(card))
            if not dest.is_file() or dest.stat().st_size < 500:
                raise RuntimeError(f"included-card PNG was not written: {dest}")
            written.append(dest.name)
            view["_included_card"] = card
            tpd = view.get("tokens_per_day") or {}
            trows = tpd.get("rows") or []
            if len(trows) != 7:
                raise RuntimeError(f"{tag}: expected 7 Tokens per day bars, got {len(trows)}")
            if not tpd.get("week_scoped"):
                raise RuntimeError(f"{tag}: Tokens per day was not scoped to the selected week")
            fig = chart_tokens_per_day(tpd)
            dest = out_dir / f"week-history-{tag}-tokens-per-day.png"
            dest.write_bytes(fig_to_png(fig))
            try:
                plt.close(fig)
            except Exception:
                pass
            if not dest.is_file() or dest.stat().st_size < 1000:
                raise RuntimeError(f"chart PNG was not written: {dest}")
            written.append(dest.name)
            dpd = view.get("dollars_per_day") or {}
            if dpd.get("has_included") or dpd.get("ondemand_total"):
                fig = chart_dollars_per_day(dpd)
                dest = out_dir / f"week-history-{tag}-dollars-per-day.png"
                dest.write_bytes(fig_to_png(fig))
                try:
                    plt.close(fig)
                except Exception:
                    pass
                if not dest.is_file() or dest.stat().st_size < 1000:
                    raise RuntimeError(f"chart PNG was not written: {dest}")
                written.append(dest.name)
            return view

        current_view = render(current[0], "current")
        ctitle = (current_view.get("tokens_per_day") or {}).get("title") or ""
        if "This week" not in ctitle:
            return False, f"This week tokens title was {ctitle!r}"
        if not (current_view.get("dollars_per_day") or {}).get("has_included"):
            return False, "This week missing included dollars per day"
        if not (current_view.get("_included_card") or {}).get("recorded"):
            return False, "This week included-usage card missing official figures"
        official_past = [w for w in past if w.get("has_official_pct")]
        token_past = [w for w in past if not w.get("has_official_pct")]
        if official_past:
            view = render(official_past[0], "official-pct")
            if not (view.get("dollars_per_day") or {}).get("has_included"):
                return False, "official past week missing included dollars per day"
            if not (view.get("_included_card") or {}).get("recorded"):
                return False, "official past week included-usage card missing official figures"
            if (view.get("_included_card") or {}).get("estimated"):
                return False, "official past week included-usage card was marked estimated"
            if not any(r.get("included") for r in (view.get("dollars_per_day") or {}).get("rows") or []):
                return False, "official past week dollars per day were all zero"
            if not view.get("has_official_pct"):
                return False, "official past week lost its percent"
            # Guard for the 2026-12-07 bug: day bars must add up to the official weekly percent
            # (credits / paid on-demand events must not become weights).
            wk = view.get("week") or {}
            if abs(sum(wk.get("day_pct") or []) - float((view.get("live") or {}).get("pct") or 0)) > 1.0:
                return False, (f"official past week day bars add up to {sum(wk.get('day_pct') or []):.1f}% "
                               f"but the weekly percent is {(view.get('live') or {}).get('pct')}")
            if view.get("view_is_current"):
                return False, "past week marked as current"
            if (view.get("week") or {}).get("current_i") is not None:
                return False, "completed past week still has a today index"
        if token_past:
            view = render(token_past[0], "tokens-only")
            if (view.get("dollars_per_day") or {}).get("has_included"):
                return False, "token-only week unexpectedly has included dollars"
            card = view.get("_included_card") or {}
            if card.get("recorded") is not False or "not recorded" not in (card.get("used_pct_label") or ""):
                return False, "token-only week included-usage card should say not recorded"
            if not card.get("estimated") or "Estimated from tokens" not in (card.get("estimate_label") or ""):
                return False, "token-only week included-usage card missing Estimated from tokens"
            if not (card.get("used_pct") or 0) > 0:
                return False, "token-only week token estimate was zero"
            enote = card.get("estimate_note") or ""
            cal_labels = list(((ctx.get("included_estimate_cal") or {}).get("week_labels")) or [])
            missing = [lab for lab in cal_labels if lab not in enote]
            if not cal_labels or missing or "official weeks" not in enote or "Nov 23" not in enote:
                return False, f"estimate note does not name the calibration weeks actually used ({cal_labels}): {enote!r}"
            if card.get("recorded"):
                return False, "token estimate was stored as official"
            if (view.get("week") or {}).get("y_unit") != "tokens":
                return False, "token-only week was not drawn in tokens"
            if not view.get("history_note"):
                return False, "token-only week missing the note that official percent is unavailable"
            if not any(view.get("week", {}).get("day_pct") or []):
                return False, f"token-only week {token_past[0]['label']} had no token bars"
        # Oldest week, when it is not the same as the first token-only week
        oldest = weeks[-1]
        if not oldest.get("is_current") and (not token_past or oldest["key"] != token_past[0]["key"]):
            view = render(oldest, "oldest")
            if oldest.get("event_count") and not any(view.get("week", {}).get("day_pct") or []):
                return False, f"oldest week {oldest['label']} had events but no token bars"
        partial = [w for w in weeks if w.get("partial")]
        if partial and (not token_past or partial[0]["key"] != token_past[0]["key"]):
            render(partial[0], "partial")
        kept = apply_history_view(ctx, past[0]["key"])
        if kept.get("view_is_current") or kept.get("wend") != past[0]["wend"]:
            return False, "apply_history_view did not keep the selected past week"
        this = apply_history_view(ctx, current[0]["key"])
        if not this.get("view_is_current"):
            return False, "This week view was not current"
        oldest, newest = weeks[-1], weeks[0]
        est_bits = []
        for w in weeks:
            if w.get("has_official_pct"):
                continue
            ev = apply_history_view(ctx, w["key"])
            cinfo = week_included_card_from_ctx(ev)
            if cinfo.get("estimated") and cinfo.get("used_pct") is not None:
                tag = f"{w['label']} est. {cinfo['used_pct']:.1f}%"
                if w.get("partial"):
                    tag += " (incomplete)"
                est_bits.append(tag)
        detail = (
            f"ok: {len(weeks)} stored weeks, {len(official)} with official weekly %; "
            f"newest {newest['label']}; oldest {oldest['label']}"
            + ("; oldest week is incomplete" if oldest.get("partial") else "")
            + (("; estimates: " + "; ".join(est_bits)) if est_bits else "")
            + f"; wrote {', '.join(written)} in {out_dir}"
        )
        return True, detail
    finally:
        _set_state_dir_for_test(saved_state)


def _set_state_dir_for_test(path: Path) -> None:
    """Point the module's state dir at a temp folder (or restore it). Test only."""
    global STATE_DIR
    STATE_DIR = Path(path)
    _refresh_derived_paths()


def _snapshot_cache_files() -> list:
    """Local snapshot copies (usage-from-nas*.sqlite), newest first. No -wal/-shm/.tmp."""
    base = NAS_CACHE_DB
    try:
        files = [p for p in base.parent.glob(f"{base.stem}*{base.suffix}") if p.name.endswith(base.suffix)]
        return sorted(files, key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return []


def _cleanup_snapshot_caches(keep: Path) -> None:
    """Best effort: delete older local copies (and their -wal/-shm). A file still open is skipped."""
    base = NAS_CACHE_DB
    try:
        for p in base.parent.glob(f"{base.stem}*"):
            if p.name.startswith(keep.name):
                continue
            try:
                p.unlink()
            except OSError:
                pass
    except OSError:
        pass


def copy_nas_snapshot_to_cache(allow_stale: bool = True) -> Path | None:
    """Copy the published snapshot off the share to a NEW local file, then open that copy.

    Each copy gets its own file name (usage-from-nas-<time>.sqlite), so nothing
    has to overwrite a file that might still be open, and an old -wal file can
    never be applied to a new copy. Older copies are deleted best effort.
    Returns the new local path. If the copy fails: with allow_stale (startup)
    the newest older copy is returned and the "Last refreshed" age shows how old
    it is; without it (auto-refresh) None is returned and the window keeps its
    current view.
    """
    src = NAS_SNAPSHOT
    try:
        if not src or not str(src) or str(src) == "." or not src.is_file():
            return None
    except OSError:
        return None
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    base = NAS_CACHE_DB
    last_err = None
    for _attempt in range(3):
        dest = base.with_name(f"{base.stem}-{time.time_ns()}{base.suffix}")
        tmp = dest.with_name(dest.name + ".tmp")
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dest)
            log(f"  copied collector snapshot to {dest} ({dest.stat().st_size} bytes)")
            _cleanup_snapshot_caches(dest)
            return dest
        except OSError as ex:
            last_err = type(ex).__name__
            try:
                tmp.unlink()
            except OSError:
                pass
            time.sleep(0.4)
    log(f"  could not copy collector snapshot ({last_err})")
    if not allow_stale:
        return None
    older = _snapshot_cache_files()
    return older[0] if older else None


def load_json_file(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def load_collector_status() -> dict:
    return load_json_file(NAS_STATUS)


def load_collector_alert() -> dict:
    return load_json_file(NAS_ALERT)


def load_collector_alert_ack() -> dict:
    return load_json_file(NAS_ALERT_ACK)


def ack_collector_alert(alert: dict) -> None:
    if not alert:
        return
    payload = {
        "id": alert.get("id"),
        "kind": alert.get("kind"),
        "acked_utc": datetime.now(timezone.utc).isoformat(),
    }
    try:
        NAS_STORE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = NAS_ALERT_ACK.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(NAS_ALERT_ACK)
    except OSError as ex:
        log(f"  could not ack collector alert: {type(ex).__name__}")


def pending_collector_alert() -> dict | None:
    alert = load_collector_alert()
    if not alert or not alert.get("id"):
        return None
    ack = load_collector_alert_ack()
    if ack.get("id") and ack.get("id") == alert.get("id"):
        return None
    return alert


def alert_user_message(alert: dict) -> str:
    if (alert or {}).get("kind") == "expired":
        return COOKIE_EXPIRED_UI
    return str(alert.get("message") or "Grok Usage collector failed")


def _scrub(text: str, secret: bytes | None) -> str:
    if not text:
        return ""
    if secret:
        try:
            token = secret.decode("utf-8", "replace").strip()
        except Exception:
            token = ""
        if token and token in text:
            text = text.replace(token, "[redacted]")
    return text


def _ssh_kwargs(stdin_data: bytes | None, timeout: int) -> dict:
    kwargs = {"capture_output": True, "timeout": timeout, "input": stdin_data}
    if os.name == "nt":
        kwargs["creationflags"] = CREATE_NO_WINDOW
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kwargs["startupinfo"] = si
    return kwargs


def ssh_collector(remote: str, stdin_data: bytes | None = None, timeout: int = 60) -> tuple[int, str, str]:
    """Run a command on the configured collector host over SSH. stdin may be a cookie; it is never logged."""
    host = (COLLECTOR_SSH_HOST or "").strip()
    if not host:
        return 1, "", "collector SSH host is not configured (set collector.ssh_host or GROK_USAGE_SSH_HOST)"
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8"]
    key = COLLECTOR_SSH_KEY
    if key and str(key) and Path(key).exists():
        argv += ["-o", "IdentitiesOnly=yes", "-i", str(key)]
    argv += [host, remote]
    try:
        r = subprocess.run(argv, **_ssh_kwargs(stdin_data, timeout))
    except Exception as ex:
        return 1, "", type(ex).__name__
    out = (r.stdout or b"").decode("utf-8", "replace")
    err = (r.stderr or b"").decode("utf-8", "replace")
    out, err = _scrub(out, stdin_data), _scrub(err, stdin_data)
    return r.returncode, out, err


def collector_cron_id() -> int | None:
    data = load_json_file(NAS_CRON_STATE)
    try:
        return int(data["id"]) if data.get("id") is not None else None
    except (TypeError, ValueError):
        return None


def collector_set_enabled(enabled: bool) -> tuple[bool, str]:
    template = COLLECTOR_START_COMMAND if enabled else COLLECTOR_STOP_COMMAND
    if not template:
        return False, "collector start/stop commands are not configured (see collector.start_command / stop_command in config.example.json)"
    cid = collector_cron_id()
    remote = (
        template.replace("{id}", "" if cid is None else str(cid))
        .replace("{enabled}", "true" if enabled else "false")
    )
    if "{id}" in template and cid is None:
        return False, "collector-cron.json has no job id, and the start/stop command uses {id}"
    code, out, err = ssh_collector(remote, timeout=30)
    if code != 0:
        return False, (err or out or "start/stop command failed").strip()[:200]
    # Remember the last requested state locally so the panel can show it
    # even if a later SSH query fails.
    try:
        state = load_json_file(NAS_CRON_STATE)
        state["id"] = cid
        state["enabled"] = bool(enabled)
        tmp = NAS_CRON_STATE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(NAS_CRON_STATE)
    except OSError:
        pass
    return True, "scheduled collector " + ("started" if enabled else "stopped")


def collector_run_now() -> tuple[bool, str]:
    import shlex
    if not COLLECTOR_REMOTE or not COLLECTOR_CONFIG_REMOTE:
        return False, "collector remote_script and remote_config are not set"
    remote = "%s %s --once --config %s" % (
        COLLECTOR_REMOTE_PYTHON,
        shlex.quote(COLLECTOR_REMOTE), shlex.quote(COLLECTOR_CONFIG_REMOTE),
    )
    code, out, err = ssh_collector(remote, timeout=180)
    # The collector writes a summary on stderr; show the last line only (no secrets).
    lines = [ln for ln in (err or out or "").splitlines() if ln.strip()]
    summary = lines[-1] if lines else ("exit %d" % code)
    if code != 0:
        return False, summary[:200]
    return True, summary[:200]


def collector_push_cookie(cookie: str) -> tuple[bool, str]:
    """Push a new grok.com cookie to the collector config over SSH. Never logs the value."""
    if not (cookie or "").strip():
        return False, "cookie was empty"
    import shlex
    if not COLLECTOR_REMOTE or not COLLECTOR_CONFIG_REMOTE:
        return False, "collector remote_script and remote_config are not set"
    remote = "%s %s --update-cookie --config %s" % (
        COLLECTOR_REMOTE_PYTHON,
        shlex.quote(COLLECTOR_REMOTE), shlex.quote(COLLECTOR_CONFIG_REMOTE),
    )
    data = cookie.strip().encode("utf-8")
    code, out, err = ssh_collector(remote, stdin_data=data, timeout=30)
    # Scrub again in case the remote echoed anything.
    summary = _scrub(((err or out or "").strip() or ("exit %d" % code)), data)
    if code != 0:
        return False, summary.splitlines()[-1][:200] if summary else "update-cookie failed"
    return True, "cookie updated on the collector host"


def show_windows_toast(title: str, message: str) -> None:
    """Non-focus-stealing balloon via a hidden PowerShell NotifyIcon. No visible task."""
    if os.name != "nt":
        return
    # Build the script without interpolating anything that could break quoting.
    # Title and message are passed as environment variables, not in the command line.
    script = (
        "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Warning; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(8000, $env:GROK_TOAST_TITLE, $env:GROK_TOAST_BODY, "
        "[System.Windows.Forms.ToolTipIcon]::Warning); "
        "Start-Sleep -Seconds 10; $n.Dispose()"
    )
    env = os.environ.copy()
    env["GROK_TOAST_TITLE"] = (title or "Grok Usage")[:60]
    env["GROK_TOAST_BODY"] = (message or "")[:200]
    try:
        kwargs = {"timeout": 20, "env": env, "capture_output": True}
        if os.name == "nt":
            kwargs["creationflags"] = CREATE_NO_WINDOW
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kwargs["startupinfo"] = si
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", script],
            **kwargs,
        )
    except Exception as ex:
        log(f"  toast failed: {type(ex).__name__}")


def notify_collector_alert(alert: dict) -> None:
    """Optional notify fail + a Windows toast. Ack the alert so it fires once."""
    msg = alert_user_message(alert)
    log("Collector alert: " + msg)
    try:
        notify_done(False, msg)
    except Exception as ex:
        log(f"  collector notify failed: {type(ex).__name__}")
    try:
        show_windows_toast("Grok Usage collector", msg)
    except Exception as ex:
        log(f"  collector toast failed: {type(ex).__name__}")
    ack_collector_alert(alert)


def daily_end_target(model: dict | None) -> dict | None:
    """End-of-today goal for the weekly included allowance, on the ADJUSTED pace.

    Formula (all in % of the weekly allowance):
        today_target = (100 - used_before) / days_left      (days left incl. today)
        goal         = used_before + today_target
    used_before is the week % used before today's 24h day started (days start at
    the weekly reset time). today_target is the same number as the week chart's
    Adjusted line, today's bar color and today's white tick, so they all agree.
    Example: 72.2% used before today, 2 days left -> 72.2 + 27.8 / 2 = 86.1%.
    The goal is reached at the end of today's 24h day (the next reset-time
    boundary; on the last day that is the weekly reset itself).
    """
    m = model or {}
    if m.get("current_i") is None or not m.get("days_left"):
        return None
    used_before = float(m.get("used_before") or 0.0)
    today_target = m.get("today_target")
    if today_target is None:
        today_target = m.get("adjusted") or 0.0
    today_target = max(float(today_target), 0.0)
    pct = min(used_before + today_target, 100.0)
    end = m.get("today_end")
    if end:
        t = end.astimezone(TZ).strftime("%I:%M %p").lstrip("0")
        when = (f"by the reset at {t} ET" if m.get("days_left") == 1
                else f"by {t} ET (end of today's 24h)")
    else:
        when = "by the end of today's 24h"
    return {
        "pct": pct,
        "today_target": today_target,
        "used_before": used_before,
        "days_left": int(m.get("days_left") or 0),
        "goal_end": end,
        "label": f"End today at \u2264 {pct:.1f}%",
        "short": f"Today's goal {pct:.1f}%",
        "when": when,
    }


def target_usage_color(now_pct: float, target_pct: float) -> str:
    over = float(now_pct) - float(target_pct)
    if over <= 0.0005:
        return TARGET_OK
    if over <= TARGET_RED_OVER:
        return TARGET_AMBER
    return TARGET_RED


def collector_state(status: dict | None, cron_enabled: bool | None, busy: str | None = None,
                    store_ok: bool = True, now_epoch: float | None = None,
                    started_epoch: float | None = None) -> dict:
    """Badge for the Collector panel: {key, text, color}.

    key is one of starting, stopping, running, warn, stopped, unknown.
    running = scheduled on and a success within COLL_STALE_S (or just started).
    warn    = scheduled on but the last run failed, or no success lately.
    """
    status = status or {}
    if busy == "start":
        return {"key": "starting", "text": "\u25cf Starting\u2026", "color": COLL_AMBER}
    if busy == "stop":
        return {"key": "stopping", "text": "\u25cf Stopping\u2026", "color": COLL_AMBER}
    if not store_ok:
        return {"key": "unknown", "text": "\u25cf Unknown", "color": COLL_GREY}
    if cron_enabled is False:
        return {"key": "stopped", "text": "\u25cf Stopped", "color": COLL_RED}
    if cron_enabled is None:
        return {"key": "unknown", "text": "\u25cf Unknown", "color": COLL_GREY}
    now_epoch = time.time() if now_epoch is None else now_epoch
    try:
        last_ok = float(status.get("last_success_epoch") or 0)
    except (TypeError, ValueError):
        last_ok = 0.0
    failed = (status.get("ok") is False) or bool(status.get("consecutive_failures")) \
        or status.get("last_error_kind") == "expired"
    if failed and not status.get("running"):
        return {"key": "warn", "text": "\u25cf Running, but last run failed", "color": COLL_WARN}
    if status.get("running"):
        return {"key": "running", "text": "\u25cf Running (collecting now)", "color": COLL_GREEN}
    age = now_epoch - last_ok if last_ok else None
    if age is None or age > COLL_STALE_S:
        if started_epoch and now_epoch - started_epoch < COLL_START_GRACE_S:
            return {"key": "running", "text": "\u25cf Running (waiting for first run)", "color": COLL_GREEN}
        mins = int(age // 60) if age is not None else None
        stale = f"no success in {mins} min" if mins is not None else "no success yet"
        return {"key": "warn", "text": f"\u25cf Running, but stale ({stale})", "color": COLL_WARN}
    if status.get("last_error"):
        return {"key": "warn", "text": "\u25cf Running, last run had an error", "color": COLL_WARN}
    return {"key": "running", "text": "\u25cf Running", "color": COLL_GREEN}


COLL_FONT_NAME = "GrokUsageCollectorFont"


def setup_collector_styles(root, style):
    """One named font for the collector buttons, label, badge and status text.

    The button style is configured first; then its font is read back from the
    style (style.lookup) and resolved with tkfont.Font(...).actual(), which
    includes Tk's DPI scaling. That exact font is registered as the named font
    COLL_FONT_NAME and applied to every collector style (buttons and labels),
    so the collector text is the same family, size and weight as the button
    text by construction. Returns the tkinter.font.Font object.
    """
    import tkinter as tk
    import tkinter.font as tkfont
    style.configure("Coll.TButton", font=COLL_FONT)
    src = style.lookup("Coll.TButton", "font") or "TkDefaultFont"
    actual = tkfont.Font(root=root, font=src).actual()
    try:
        font = tkfont.Font(root=root, name=COLL_FONT_NAME, exists=False, **actual)
    except tk.TclError:
        font = tkfont.Font(root=root, name=COLL_FONT_NAME, exists=True)
        font.configure(**actual)
    style.configure("Coll.TButton", font=COLL_FONT_NAME)
    style.map("Coll.TButton", background=[("active", "#343a46"), ("disabled", "#22252b")],
              foreground=[("disabled", "#5f6570")])
    style.configure("CollStart.TButton", font=COLL_FONT_NAME, background=COLL_START_BG,
                    foreground="#ffffff", bordercolor=COLL_GREEN)
    style.map("CollStart.TButton", background=[("active", "#34914a"), ("disabled", "#22252b")],
              foreground=[("disabled", "#5f6570")])
    style.configure("CollStop.TButton", font=COLL_FONT_NAME, bordercolor=COLL_RED)
    style.map("CollStop.TButton", background=[("active", "#4a2b2b"), ("disabled", "#22252b")],
              foreground=[("disabled", "#5f6570")])
    # Same ink as the button text (FG), so the line does not read smaller than the buttons.
    style.configure("Coll.TLabel", background=BG, foreground=FG, font=COLL_FONT_NAME)
    # Red "Update cookie" button while the cookie is expired (2026-12-18).
    style.configure("CollCookieExpired.TButton", font=COLL_FONT_NAME, background=COOKIE_ALERT_BTN_BG,
                    foreground="#ffffff", bordercolor=COOKIE_ALERT_RED)
    style.map("CollCookieExpired.TButton",
              background=[("active", "#ff2a2a"), ("pressed", "#b80500"), ("disabled", "#7a1a1a")],
              foreground=[("disabled", "#ffd6d6"), ("active", "#ffffff")])
    return font


def self_test_collector_font() -> tuple[bool, str]:
    """Hidden check (the root is withdrawn and never mapped): collector text font == button font."""
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import ttk
    root = tk.Tk()
    root.withdraw()
    try:
        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TButton", background=BG_PANEL, foreground=FG, padding=(14, 5))
        # Keep a reference: a tkinter Font object deletes its named Tk font when collected.
        font_obj = setup_collector_styles(root, style)
        row = ttk.Frame(root)
        btn = ttk.Button(row, text="Run now", style="Coll.TButton")
        lbl = ttk.Label(row, text="Run now", style="Coll.TLabel")
        badge = tk.Label(row, text="Run now", font=COLL_FONT_NAME)
        for w in (btn, lbl, badge):
            w.pack(side="left")
        root.update_idletasks()
        def act(f):
            return tkfont.Font(root=root, font=f).actual()
        fonts = {
            "Coll.TButton": act(style.lookup("Coll.TButton", "font")),
            "CollStart.TButton": act(style.lookup("CollStart.TButton", "font")),
            "CollStop.TButton": act(style.lookup("CollStop.TButton", "font")),
            "Coll.TLabel": act(style.lookup("Coll.TLabel", "font")),
            "badge": act(str(badge.cget("font"))),
        }
        ref = fonts["Coll.TButton"]
        bad = [k for k, v in fonts.items() if v != ref]
        if ref != act(COLL_FONT):
            bad.append(f"Coll.TButton vs COLL_FONT {act(COLL_FONT)}")
        m = tkfont.Font(root=root, font=COLL_FONT_NAME).measure("Run now")
        detail = (f"{COLL_FONT_NAME} = {ref.get('family')} {ref.get('size')} {ref.get('weight')} "
                  f"(tk scaling {float(root.tk.call('tk', 'scaling')):.3f}, 'Run now' {m}px)")
        del font_obj
        if bad:
            return False, "mismatch: " + ", ".join(f"{k}={fonts.get(k, '')}" for k in bad) + "; " + detail
        return True, "ok: buttons, label, badge and status text all use " + detail
    finally:
        root.destroy()


def format_status_line(status: dict, cron_enabled: bool | None = None) -> str:
    """One-line collector status for the panel. Times already stored as *local ET* when possible."""
    parts = []
    if cron_enabled is True:
        parts.append("scheduled: on")
    elif cron_enabled is False:
        parts.append("scheduled: off")
    else:
        parts.append("scheduled: unknown")
    if status.get("running"):
        parts.append("run in progress")
    last = status.get("last_success_local") or ""
    if last:
        parts.append("last success: " + last)
    elif status.get("last_success_epoch"):
        try:
            dt = datetime.fromtimestamp(float(status["last_success_epoch"]), timezone.utc).astimezone(TZ)
            parts.append("last success: " + dt.strftime("%I:%M %p ET").lstrip("0"))
        except (TypeError, ValueError, OSError):
            parts.append("last success: (unknown)")
    else:
        parts.append("last success: never")
    err = status.get("last_error")
    kind = status.get("last_error_kind")
    if kind == "expired":
        parts.append("last error: " + COOKIE_EXPIRED_UI)
    elif err:
        parts.append("last error: " + str(err)[:120])
    else:
        parts.append("last error: none")
    return "  ·  ".join(parts)


def collector_cookie_expired(status: dict | None, banner_kind: str | None = None,
                            pushed_epoch: float | None = None) -> bool:
    """True while the grok.com cookie is expired: the collector's last run failed with
    last_error_kind "expired" (and no success since), or this window's own refresh
    reported banner_kind "expired". A successful Update cookie push at pushed_epoch
    clears it until a collector attempt made after the push fails again."""
    status = status or {}
    if status.get("last_error_kind") == "expired" and status.get("ok") is not True:
        try:
            attempt = float(status.get("last_attempt_epoch") or 0)
        except (TypeError, ValueError):
            attempt = 0.0
        if not pushed_epoch or attempt > pushed_epoch:
            return True
    if banner_kind == "expired" and not pushed_epoch:
        return True
    return False


# ----------------------------------------------------------------- GUI
# No network polling. Fetch once at startup and again when the user clicks
# Refresh. Auto-refresh: every AUTO_REFRESH_SEC a hidden background thread
# stats the collector snapshot (usage.sqlite: mtime + size, no network, no
# data read). When that signature changes and stays the same for
# AUTO_REFRESH_SETTLE_SEC (so a half-written file is never loaded), the
# window reloads quietly from the snapshot: no progress bar, no popup, no
# focus change, window geometry and scroll position kept. A failed quiet
# reload keeps the current view. The Refresh button is disabled while a fetch
# runs. "Last refreshed <age> (<time ET>)" is shown next to it and retimed once
# a minute with Tk after() — no network, no notify command, no focus change.
# Matplotlib figures and Tk widgets are created and destroyed only on the UI thread.

def capture_tk_window(win, dest: Path) -> bool:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    win.update_idletasks()
    win.update()
    try:
        win.deiconify()
        win.lift()
        win.attributes("-topmost", True)
    except Exception:
        pass
    win.update()
    time.sleep(0.5)
    win.update_idletasks()
    win.update()
    try:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        hwnd = user32.GetAncestor(int(win.winfo_id()), 2) or int(win.winfo_id())
        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
        width, height = rect.right - rect.left, rect.bottom - rect.top
        if width > 0 and height > 0:
            hwnd_dc = user32.GetWindowDC(hwnd)
            mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
            bmp = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
            gdi32.SelectObject(mem_dc, bmp)
            printed = False
            try:
                printed = bool(user32.PrintWindow(hwnd, mem_dc, 2))
            except Exception:
                printed = False
            if not printed:
                gdi32.BitBlt(mem_dc, 0, 0, width, height, hwnd_dc, 0, 0, 0x00CC0020)

            class BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [
                    ("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                    ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long), ("biYPelsPerMeter", ctypes.c_long),
                    ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
                ]

            class BITMAPINFO(ctypes.Structure):
                _fields_ = [("bmiHeader", BITMAPINFOHEADER)]

            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = width
            bmi.bmiHeader.biHeight = -height
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            buf = (ctypes.c_ubyte * (width * height * 4))()
            gdi32.GetDIBits(mem_dc, bmp, 0, height, buf, ctypes.byref(bmi), 0)
            gdi32.DeleteObject(bmp)
            gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(hwnd, hwnd_dc)
            raw = bytes(buf)
            try:
                from PIL import Image
                Image.frombuffer("RGBA", (width, height), raw, "raw", "BGRA", 0, 1).convert("RGB").save(dest)
            except Exception:
                ppm = dest.with_suffix(".ppm")
                with ppm.open("wb") as f:
                    f.write(f"P6 {width} {height} 255\n".encode("ascii"))
                    rgb = bytearray()
                    for i in range(0, len(raw), 4):
                        rgb.extend((raw[i + 2], raw[i + 1], raw[i]))
                    f.write(rgb)
                import matplotlib.image as mpimg
                plt.imsave(dest, mpimg.imread(str(ppm)))
                try:
                    ppm.unlink()
                except OSError:
                    pass
            try:
                win.attributes("-topmost", False)
            except Exception:
                pass
            return dest.exists() and dest.stat().st_size > 0
    except Exception as ex:
        log(f"(Win32 window capture failed: {type(ex).__name__})")
    try:
        from PIL import ImageGrab
        x, y = win.winfo_rootx(), win.winfo_rooty()
        w, h = win.winfo_width(), win.winfo_height()
        ImageGrab.grab(bbox=(x, y, x + w, y + h)).save(dest)
        try:
            win.attributes("-topmost", False)
        except Exception:
            pass
        return dest.exists() and dest.stat().st_size > 0
    except Exception as ex:
        log(f"(Screen grab failed: {type(ex).__name__})")
        try:
            win.attributes("-topmost", False)
        except Exception:
            pass
        return False


class UsageApp:
    def __init__(self, args, ctx: dict | None = None):
        import tkinter as tk
        from tkinter import ttk

        self.args = args
        self.ctx = ctx
        self.tk = tk
        set_current_process_app_id()
        self.root = tk.Tk()
        self.root.title("Grok Usage")
        self.root.configure(bg=BG)
        menubar = tk.Menu(self.root)
        collector_menu = tk.Menu(menubar, tearoff=0)
        collector_menu.add_command(label="Run now", command=self.on_collector_run_now)
        collector_menu.add_command(label="Start scheduled collector", command=self.on_collector_start)
        collector_menu.add_command(label="Stop scheduled collector", command=self.on_collector_stop)
        collector_menu.add_separator()
        collector_menu.add_command(label="Update cookie…", command=self.on_update_nas_cookie)
        menubar.add_cascade(label="Collector", menu=collector_menu)
        self.root.config(menu=menubar)
        apply_window_icons(self.root)
        self.root.minsize(WINDOW_MIN_W, WINDOW_MIN_H)
        self.root.geometry(f"{WINDOW_DEFAULT_W}x{WINDOW_DEFAULT_H}")
        self._settings = load_ui_settings()
        self._restoring_settings = True
        self._pending_geometry = (self._settings or {}).get("window") or None
        self._settings_after_id = None
        self._canvases = []  # list of {canvas, fig, widget}
        self._fetching = False
        self._startup = ctx is None
        self._write_files_on_next = ctx is None  # first GUI load may write files; Refresh does not
        self._refreshed_at = (ctx or {}).get("made_at") if ctx else None
        self._age_after_id = None
        self._hide_after_id = None
        self._collector_after_id = None
        self._cron_enabled = None
        self._collector_busy = None  # None | "start" | "stop" | "run" | "cookie"
        self._collector_started_epoch = None
        self._cookie_pushed_epoch = None
        self._daily_target = None
        self._base_ctx = ctx
        self._view_wend_key = None
        self._hist_combo_guard = False
        # Auto-refresh (snapshot signature watch; see the GUI header comment).
        self._snap_loaded_sig = None
        self._snap_pending_sig = None
        self._auto_after_id = None
        self._auto_checking = False
        self._refresh_count = 0
        def _tk_exc(exc, val, tb):
            crash_log(f"Tk callback {getattr(exc, '__name__', exc)}", val)
        self.root.report_callback_exception = _tk_exc
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", background=BG, foreground=FG, fieldbackground=BG_PANEL, bordercolor=GRID)
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=BG_PANEL)
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("Dim.TLabel", background=BG, foreground=FG_DIM)
        style.configure("Card.TLabel", background=BG_PANEL, foreground=FG)
        style.configure("CardDim.TLabel", background=BG_PANEL, foreground=FG_DIM)
        style.configure("Title.TLabel", background=BG, foreground=FG, font=("Segoe UI", 20, "bold"))
        style.configure("Big.TLabel", background=BG, foreground=FG, font=("Segoe UI", 28, "bold"))
        style.configure("CookieAlert.TLabel", background=BG, foreground=COOKIE_ALERT_RED,
                        font=("Segoe UI", 28, "bold"))
        style.configure("TButton", background=BG_PANEL, foreground=FG, padding=(14, 5))
        style.map("TButton", background=[("active", "#343a46"), ("disabled", "#2a2d35")])
        # Collector buttons and collector text share one named Tk font, read from the
        # button style itself (see setup_collector_styles). Disabled = dim text.
        self.coll_font = setup_collector_styles(self.root, style)  # keep: Font objects delete their named font when collected
        style.configure("Treeview", background=BG_PANEL, foreground=FG, fieldbackground=BG_PANEL, rowheight=24)
        style.configure("Treeview.Heading", background="#2f3440", foreground=FG, relief="flat")
        style.map("Treeview", background=[("selected", "#3d5a80")], foreground=[("selected", FG)])
        style.configure("TCombobox", fieldbackground=BG_PANEL, background=BG_PANEL,
                        foreground=FG, arrowcolor=FG)
        style.map("TCombobox",
                  fieldbackground=[("readonly", BG_PANEL)],
                  foreground=[("readonly", FG)],
                  background=[("readonly", BG_PANEL)])

        # Scrollable body. No timers fetch data.
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)
        self.vscroll = ttk.Scrollbar(outer, orient="vertical")
        self.vscroll.pack(side="right", fill="y")
        self.scroller = tk.Canvas(outer, bg=BG, highlightthickness=0, yscrollcommand=self.vscroll.set)
        self.scroller.pack(side="left", fill="both", expand=True)
        self.vscroll.configure(command=self.scroller.yview)
        self.body = ttk.Frame(self.scroller)
        self._body_id = self.scroller.create_window((0, 0), window=self.body, anchor="nw")
        self.body.bind("<Configure>", lambda e: self.scroller.configure(scrollregion=self.scroller.bbox("all")))
        self.scroller.bind("<Configure>", lambda e: self.scroller.itemconfigure(self._body_id, width=e.width))
        self.scroller.bind_all("<MouseWheel>", self._on_wheel)

        pad = {"padx": 20}

        top = ttk.Frame(self.body)
        top.pack(fill="x", pady=(16, 4), **pad)
        self.title_label = ttk.Label(top, text="Current usage", style="Title.TLabel")
        self.title_label.pack(side="left")
        ttk.Button(top, text="Paste cookie", command=self.on_paste_cookie).pack(side="right", padx=(8, 0))
        self.refresh_btn = ttk.Button(top, text="Refresh", command=self.on_refresh)
        self.refresh_btn.pack(side="right")
        self.refreshed = ttk.Label(top, style="Dim.TLabel")
        self.refreshed.pack(side="right", padx=(0, 12))

        collector = ttk.Frame(self.body)
        collector.pack(fill="x", pady=(6, 0), **pad)
        ttk.Label(collector, text="Collector", style="Coll.TLabel").pack(side="left")
        self.collector_badge = tk.Label(collector, text="\u25cf Checking\u2026", bg=BG, fg=COLL_GREY,
                                        font=COLL_FONT_NAME)
        self.collector_badge.pack(side="left", padx=(10, 0))
        self.collector_status = ttk.Label(collector, style="Coll.TLabel", text="(checking…)")
        self.collector_status.pack(side="left", padx=(10, 8))
        self.collector_update_btn = ttk.Button(collector, text="Update cookie", style="Coll.TButton",
                                               command=self.on_update_nas_cookie)
        self.collector_update_btn.pack(side="right", padx=(8, 0))
        self.collector_run_btn = ttk.Button(collector, text="Run now", style="Coll.TButton",
                                            command=self.on_collector_run_now)
        self.collector_run_btn.pack(side="right", padx=(8, 0))
        self.collector_stop_btn = ttk.Button(collector, text="Stop", style="Coll.TButton",
                                             command=self.on_collector_stop)
        self.collector_stop_btn.pack(side="right", padx=(8, 0))
        self.collector_start_btn = ttk.Button(collector, text="Start", style="Coll.TButton",
                                              command=self.on_collector_start)
        self.collector_start_btn.pack(side="right")

        status_row = ttk.Frame(self.body)
        status_row.pack(fill="x", **pad)
        self.status = ttk.Label(status_row, style="Coll.TLabel", text="")
        self.status.pack(side="left")
        self.progress = ttk.Progressbar(status_row, mode="determinate", maximum=4, length=240)
        self.progress.pack(side="left", padx=(12, 0))

        self.as_of = ttk.Label(self.body, style="Dim.TLabel")
        self.as_of.pack(fill="x", **pad)
        # Big red cookie-expired alert, packed just above the big "% used" headline only while expired.
        self.cookie_alert = ttk.Label(self.body, text=COOKIE_ALERT_TEXT, style="CookieAlert.TLabel")
        self._cookie_alert_on = False
        self.pct_label = ttk.Label(self.body, style="Big.TLabel")
        self.pct_label.pack(fill="x", pady=(8, 0), **pad)
        self.sub_label = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100)
        self.sub_label.pack(fill="x", **pad)

        self.legend = ttk.Frame(self.body)
        self.legend.pack(fill="x", pady=(10, 6), **pad)

        self.banner_frame = self.tk.Frame(self.body, bg=BANNER_BG, padx=12, pady=10)
        self.banner_label = self.tk.Label(
            self.banner_frame, bg=BANNER_BG, fg=BANNER_FG, justify="left",
            wraplength=1080, font=("Segoe UI", 10, "bold"), anchor="w",
        )
        self.banner_label.pack(fill="x")

        self.week_card = self.tk.Canvas(self.body, bg=BG, highlightthickness=0, height=0)
        self.week_card.pack(fill="x", pady=(10, 2), **pad)
        self._week_card_info = None
        self.week_card.bind("<Configure>", self._on_week_card_resize)

        self.rate_tiles = ttk.Frame(self.body)
        self.rate_tiles.pack(fill="x", pady=(8, 2), **pad)
        self.price_ratio = ttk.Label(self.body, style="TLabel", wraplength=1100)
        self.price_ratio.pack(anchor="w", padx=8, pady=(2, 0))
        self.allowance_note = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100)
        self.allowance_note.pack(anchor="w", fill="x", padx=8, pady=(2, 0))

        self.tiles = ttk.Frame(self.body)
        self.tiles.pack(fill="x", pady=(8, 4), **pad)
        self.ondemand_note = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100)
        self.ondemand_note.pack(fill="x", **pad)

        self.cache_title = ttk.Label(self.body, text="", style="Title.TLabel")
        self.cache_title.pack(anchor="w", pady=(8, 2), **pad)
        self.cache_tiles = ttk.Frame(self.body)
        self.cache_tiles.pack(fill="x", pady=(0, 2), **pad)
        self.cache_note = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100)
        self.cache_note.pack(fill="x", **pad)

        self.hist_row = ttk.Frame(self.body)
        self.hist_row.pack(fill="x", pady=(12, 0), **pad)
        self.hist_prev = ttk.Button(self.hist_row, text="Previous week", command=self.on_prev_week)
        self.hist_prev.pack(side="left")
        self.hist_this = ttk.Button(self.hist_row, text="This week", command=self.on_this_week)
        self.hist_this.pack(side="left", padx=(8, 0))
        self.hist_next = ttk.Button(self.hist_row, text="Next week", command=self.on_next_week)
        self.hist_next.pack(side="left", padx=(8, 0))
        self.hist_week = tk.StringVar(value="")
        self.hist_combo = ttk.Combobox(self.hist_row, textvariable=self.hist_week, state="readonly",
                                       width=36, font=("Segoe UI", 10))
        self.hist_combo.pack(side="left", padx=(16, 0))
        self.hist_combo.bind("<<ComboboxSelected>>", self.on_week_chosen)

        self.week_title = ttk.Label(self.body, text="This week's budget", style="Title.TLabel")
        self.week_title.pack(anchor="w", pady=(12, 2), **pad)
        self.history_note = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100)
        self.history_note.pack(fill="x", **pad)
        self.week_note = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100)
        self.week_note.pack(fill="x", **pad)
        # Big daily goal directly above the chart: "End today at <= X%" and "Now: Y%".
        self.target_row = ttk.Frame(self.body)
        self.target_row.pack(fill="x", pady=(10, 0), **pad)
        self.target_label = tk.Label(self.target_row, text="", bg=BG, fg=TARGET_BLUE,
                                     font=("Segoe UI", 24, "bold"))
        self.target_label.pack(side="left")
        self.target_now = tk.Label(self.target_row, text="", bg=BG, fg=FG, font=("Segoe UI", 24, "bold"))
        self.target_now.pack(side="left", padx=(28, 0))
        self.target_sub = tk.Label(self.target_row, text="", bg=BG, fg=FG_DIM, font=COLL_FONT,
                                   justify="left", anchor="w")
        self.target_sub.pack(side="left", padx=(20, 0), pady=(10, 0))
        self.week_host = ttk.Frame(self.body)
        self.week_host.pack(fill="x", pady=4, **pad)

        self.costweek_title = ttk.Label(self.body, text="Cost per 1M tokens, selected week", style="Title.TLabel")
        self.costweek_title.pack(anchor="w", pady=(12, 2), **pad)
        self.costweek_note = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100, text=COST_WEEK_NOTE)
        self.costweek_note.pack(fill="x", **pad)
        self.costweek_host = ttk.Frame(self.body)
        self.costweek_host.pack(fill="x", pady=4, **pad)

        self.cost_title = ttk.Label(self.body, text="Cost per 1M tokens, full history", style="Title.TLabel")
        self.cost_title.pack(anchor="w", pady=(12, 2), **pad)
        self.cost_note = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100, text=COST_HIST_NOTE)
        self.cost_note.pack(fill="x", **pad)
        self.cost_host = ttk.Frame(self.body)
        self.cost_host.pack(fill="x", pady=4, **pad)

        self.models_title = ttk.Label(self.body, text="This week's models", style="Title.TLabel")
        self.models_title.pack(anchor="w", pady=(12, 2), **pad)
        self.models_note = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100)
        self.models_note.pack(fill="x", **pad)
        mcols = ("model", "product", "tokens", "share", "cost")
        self.model_tree = ttk.Treeview(self.body, columns=mcols, show="headings", height=6)
        mheadings = {
            "model": "Model", "product": "Product", "tokens": "Tokens",
            "share": "Share of week's tokens", "cost": "Cost",
        }
        for c, wdt in (("model", 280), ("product", 90), ("tokens", 110), ("share", 180), ("cost", 100)):
            self.model_tree.heading(c, text=mheadings[c])
            self.model_tree.column(c, width=wdt, anchor="e" if c != "model" else "w")
        self.model_tree.pack(fill="x", pady=(6, 4), **pad)

        cols = ("product", "tokens", "share", "dollars", "budget")
        self.tree = ttk.Treeview(self.body, columns=cols, show="headings", height=6)
        headings = {
            "product": "Product", "tokens": "Tokens this week", "share": "Token share",
            "dollars": "Weekly included $", "budget": "Share of weekly budget",
        }
        for c, w in (("product", 160), ("tokens", 160), ("share", 110), ("dollars", 160), ("budget", 180)):
            self.tree.heading(c, text=headings[c])
            self.tree.column(c, width=w, anchor="e" if c != "product" else "w")
        self.tree.pack(fill="x", pady=(8, 8), **pad)
        self._apply_column_widths((self._settings or {}).get("columns") or {})

        self.daily_host = ttk.Frame(self.body)
        self.daily_host.pack(fill="both", expand=True, pady=(0, 4), **pad)
        self.sources_label = ttk.Label(self.body, style="Dim.TLabel", wraplength=1100, justify="left")
        self.sources_label.pack(fill="x", pady=(0, 16), **pad)

        note = ttk.Label(
            self.body,
            text="Per-bot split is not available here (the busiest-bot section from the Grok Bot app is omitted). This window shows usage by product.",
            style="Dim.TLabel", wraplength=1100,
        )
        note.pack(fill="x", pady=(0, 20), **pad)

        self.root.bind("<Configure>", self._on_root_configure)
        self.root.bind("<Map>", self._on_root_mapped_restore)
        self.vscroll.bind("<ButtonRelease-1>", lambda e: self._schedule_save_settings())
        self.model_tree.bind("<ButtonRelease-1>", lambda e: self._schedule_save_settings())
        self.tree.bind("<ButtonRelease-1>", lambda e: self._schedule_save_settings())
        self.root.after_idle(self._restore_window_settings)

        self._capture_pack_opts()
        if ctx:
            self.populate(ctx)
            self._hide_progress()
        else:
            self.status.configure(text="Starting…")
            self.as_of.configure(text="Loading usage…")
            self.refreshed.configure(text="Last refreshed —")
            self.root.after(50, self._start_fetch)
        self.root.after(200, self._refresh_collector_panel)
        self._ensure_collector_clock()
        self._schedule_autorefresh()

    def _on_wheel(self, event):
        self.scroller.yview_scroll(int(-event.delta / 120), "units")
        self._schedule_save_settings()

    def _clear(self, frame):
        for w in frame.winfo_children():
            w.destroy()

    def _capture_pack_opts(self) -> None:
        """Remember pack options so optional sections can be hidden and restored in order."""
        self._pack_opts = {}
        for w in self.body.pack_slaves():
            info = w.pack_info()
            self._pack_opts[w] = {k: v for k, v in info.items() if k != "in"}
        # banner_frame is packed only when a banner is present
        if self.banner_frame not in self._pack_opts:
            self._pack_opts[self.banner_frame] = {"fill": "x", "padx": 20, "pady": (6, 6)}

    def _repack_optional(self, visible: dict) -> None:
        """Show or hide optional sections without leaving a blank gap, keeping order."""
        order = [
            self.legend, self.banner_frame, self.week_card,
            self.rate_tiles, self.price_ratio, self.allowance_note,
            self.tiles, self.ondemand_note,
            self.cache_title, self.cache_tiles, self.cache_note,
            self.hist_row, self.week_title, self.history_note, self.week_note,
            self.target_row, self.week_host,
            self.costweek_title, self.costweek_note, self.costweek_host,
            self.cost_title, self.cost_note, self.cost_host,
            self.models_title, self.models_note, self.model_tree, self.tree,
            self.daily_host, self.sources_label,
        ]
        prev = self.sub_label
        for w in order:
            show = visible.get(w, True)
            try:
                if w.winfo_manager() == "pack":
                    w.pack_forget()
            except Exception:
                pass
            if not show:
                continue
            kw = dict(self._pack_opts.get(w) or {"fill": "x", "padx": 20})
            kw["after"] = prev
            try:
                w.pack(**kw)
                prev = w
            except Exception:
                pass

    def _card(self, parent, title, value, sub, wraplength=320):
        f = ttk.Frame(parent, style="Card.TFrame", padding=12)
        ttk.Label(f, text=title.upper(), style="CardDim.TLabel", font=("Segoe UI", 8, "bold")).pack(anchor="w")
        ttk.Label(f, text=value, style="Card.TLabel", font=("Segoe UI", 18, "bold")).pack(anchor="w", pady=(2, 0))
        ttk.Label(f, text=sub, style="CardDim.TLabel", wraplength=wraplength).pack(anchor="w")
        return f

    def _clear_canvases(self):
        """Destroy Tk canvases and close their figures on the UI thread only."""
        items = list(self._canvases)
        self._canvases = []
        for item in items:
            widget = item.get("widget") if isinstance(item, dict) else item
            canvas = item.get("canvas") if isinstance(item, dict) else None
            fig = item.get("fig") if isinstance(item, dict) else None
            try:
                if widget is not None:
                    widget.pack_forget()
                    widget.destroy()
            except Exception:
                pass
            try:
                if canvas is not None and hasattr(canvas, "close"):
                    canvas.close()
            except Exception:
                pass
            try:
                if fig is not None:
                    plt.close(fig)
            except Exception:
                pass

    def _draw_fig(self, fig, host):
        """Render the figure with Agg into a PNG and show it in a Label (no TkAgg)."""
        try:
            png = fig_to_png(fig)
        except Exception as ex:
            log(f"  chart render failed: {type(ex).__name__}")
            png = b""
        try:
            plt.close(fig)
        except Exception:
            pass
        if not png:
            return
        try:
            photo = self.tk.PhotoImage(data=base64.b64encode(png))
        except Exception as ex:
            log(f"  chart image failed: {type(ex).__name__}")
            return
        lbl = self.tk.Label(host, image=photo, bg=BG, bd=0, highlightthickness=0)
        lbl.image = photo  # keep a reference
        lbl.pack(fill="both", expand=True, pady=4)
        self._canvases.append({"canvas": None, "fig": None, "widget": lbl, "photo": photo})

    def _current_week_pct(self) -> float | None:
        ctx = self.ctx or {}
        live = ctx.get("live") or {}
        if live.get("pct") is not None:
            return float(live["pct"])
        wk = (ctx.get("week") or {}).get("week_pct")
        return float(wk) if wk is not None else None

    def _week_list(self) -> list:
        return list((self._base_ctx or self.ctx or {}).get("history_weeks") or [])

    def _sync_history_nav(self, ctx: dict) -> None:
        """Update Previous / This week / Next and the week dropdown from ctx."""
        weeks = ctx.get("history_weeks") or self._week_list()
        labels = [w["label"] for w in weeks]
        self._hist_combo_guard = True
        try:
            self.hist_combo.configure(values=labels)
            label = ctx.get("week_label") or ""
            if label in labels:
                self.hist_week.set(label)
            elif labels:
                self.hist_week.set(labels[0])
            current_key = next((w["key"] for w in weeks if w.get("is_current")), None)
            view_key = self._view_wend_key or current_key
            keys = [w["key"] for w in weeks]
            i = keys.index(view_key) if view_key in keys else 0
            self.hist_prev.configure(state="normal" if i + 1 < len(keys) else "disabled")
            self.hist_next.configure(state="normal" if i > 0 else "disabled")
            this_state = "disabled" if ctx.get("view_is_current", True) else "normal"
            self.hist_this.configure(state=this_state)
        except Exception:
            pass
        finally:
            self._hist_combo_guard = False
        try:
            self.week_title.configure(text=ctx.get("week_chart_title") or "This week's budget")
            note = " ".join(x for x in ((ctx.get("history_banner") or ""), (ctx.get("history_note") or "")) if x)
            self.history_note.configure(text=note)
            if ctx.get("view_is_current", True):
                self.models_title.configure(text="This week's models")
            elif ctx.get("wstart") and ctx.get("wend"):
                self.models_title.configure(text=f"Models for {week_range_label(ctx['wstart'], ctx['wend'])}")
        except Exception:
            pass

    def _select_week(self, key: str | None) -> None:
        self._view_wend_key = key
        base = self._base_ctx or self.ctx
        if not base:
            return
        try:
            y = float(self.scroller.yview()[0])
        except Exception:
            y = None
        self.populate(apply_history_view(base, key))
        if y is not None:
            try:
                self.root.update_idletasks()
                self.scroller.yview_moveto(y)
            except Exception:
                pass

    def on_prev_week(self) -> None:
        weeks = self._week_list()
        keys = [w["key"] for w in weeks]
        current_key = next((w["key"] for w in weeks if w.get("is_current")), None)
        cur = self._view_wend_key or current_key
        if cur not in keys:
            return
        i = keys.index(cur)
        if i + 1 < len(keys):
            self._select_week(keys[i + 1])

    def on_next_week(self) -> None:
        weeks = self._week_list()
        keys = [w["key"] for w in weeks]
        current_key = next((w["key"] for w in weeks if w.get("is_current")), None)
        cur = self._view_wend_key or current_key
        if cur not in keys:
            return
        i = keys.index(cur)
        if i > 0:
            self._select_week(keys[i - 1])

    def on_this_week(self) -> None:
        weeks = self._week_list()
        current = next((w for w in weeks if w.get("is_current")), None)
        self._select_week(current["key"] if current else None)

    def on_week_chosen(self, _event=None) -> None:
        if self._hist_combo_guard:
            return
        label = self.hist_week.get()
        week = next((w for w in self._week_list() if w.get("label") == label), None)
        if week:
            self._select_week(week["key"])

    def _show_daily_target(self) -> None:
        """Fill the big goal line above the chart from self._daily_target (UI thread)."""
        tgt = self._daily_target
        now_pct = self._current_week_pct()
        try:
            if not tgt:
                self.target_label.configure(text="")
                self.target_now.configure(text="")
                self.target_sub.configure(text="")
                return
            self.target_label.configure(text=tgt["label"])
            if now_pct is None:
                self.target_now.configure(text="Now: \u2014", fg=FG_DIM)
                sub = (f"adjusted pace: {tgt['used_before']:.1f}% used before today + "
                       f"{tgt['today_target']:.1f}% for today ({tgt['days_left']} days left incl. today), {tgt['when']}")
            else:
                diff = now_pct - tgt["pct"]
                self.target_now.configure(text=f"Now: {now_pct:.1f}%", fg=target_usage_color(now_pct, tgt["pct"]))
                if diff > 0.0005:
                    room = f"{diff:.1f} points over today's goal"
                else:
                    room = f"{-diff:.1f} points of room left today"
                sub = (f"{room}\nadjusted pace: {tgt['used_before']:.1f}% used before today + "
                       f"{tgt['today_target']:.1f}% for today ({tgt['days_left']} days left incl. today), {tgt['when']}")
            self.target_sub.configure(text=sub)
        except Exception:
            pass

    def _tick_daily_target(self) -> None:
        """Once a minute: recompute today's goal from the week model; repaint only if it moved."""
        ctx = self.ctx or {}
        if not ctx.get("wstart") or not ctx.get("view_is_current", True):
            return
        tgt = daily_end_target(ctx.get("week"))
        old = self._daily_target
        if tgt and old and abs(tgt["pct"] - old["pct"]) < 0.05 and tgt["when"] == old["when"]:
            return
        self._daily_target = tgt
        info = self._week_card_info
        if info is not None:
            if tgt:
                info["target_pct"] = tgt["pct"]
                info["target_label"] = tgt["short"]
            else:
                info.pop("target_pct", None)
                info.pop("target_label", None)
            try:
                self._paint_week_card(info, max(self.week_card.winfo_width(), 400))
            except Exception:
                pass
        self._show_daily_target()

    def _on_week_card_resize(self, event) -> None:
        if event.widget is not self.week_card:
            return
        if event.width < 40:
            return
        if self._week_card_info:
            self._paint_week_card(self._week_card_info, event.width)

    def _paint_week_card(self, info: dict, width: int) -> None:
        c = self.week_card
        width = max(int(width), 400)
        pad_x, pad_y = 20, 16
        recorded = info.get("recorded", True)
        estimated = bool(info.get("estimated")) and not recorded
        has_goal = bool(recorded and info.get("target_pct") is not None)
        note = (info.get("estimate_note") or "").strip() if estimated else ""
        # ~90 chars per line at 10pt on a typical 1100px card
        note_lines = 0
        if note:
            note_lines = max(1, (len(note) + 89) // 90)
        if estimated:
            height = 232 + 16 * note_lines
        elif not recorded:
            height = 200
        else:
            height = 200 if has_goal else 188
        c.configure(height=height, bg=BG)
        c.delete("all")
        r = 14
        x1, y1, x2, y2 = 0, 0, width - 1, height - 1
        # rounded rect
        c.create_arc(x1, y1, x1 + 2 * r, y1 + 2 * r, start=90, extent=90, fill=WEEK_CARD_BG, outline=WEEK_CARD_BG)
        c.create_arc(x2 - 2 * r, y1, x2, y1 + 2 * r, start=0, extent=90, fill=WEEK_CARD_BG, outline=WEEK_CARD_BG)
        c.create_arc(x1, y2 - 2 * r, x1 + 2 * r, y2, start=180, extent=90, fill=WEEK_CARD_BG, outline=WEEK_CARD_BG)
        c.create_arc(x2 - 2 * r, y2 - 2 * r, x2, y2, start=270, extent=90, fill=WEEK_CARD_BG, outline=WEEK_CARD_BG)
        c.create_rectangle(x1 + r, y1, x2 - r, y2, fill=WEEK_CARD_BG, outline=WEEK_CARD_BG)
        c.create_rectangle(x1, y1 + r, x2, y2 - r, fill=WEEK_CARD_BG, outline=WEEK_CARD_BG)
        c.create_text(pad_x, pad_y + 2, anchor="nw", text="Weekly included usage",
                      fill=WEEK_CARD_TITLE, font=("Segoe UI", 10, "bold"))
        recorded = info.get("recorded", True)
        if not recorded:
            c.create_text(pad_x, 42, anchor="nw", text="not recorded",
                          fill=WEEK_CARD_BIG, font=("Segoe UI", 22, "bold"))
            c.create_text(
                pad_x, 74 if not estimated else 72, anchor="nw",
                text=info.get("used_sub") or "Official weekly percent and dollars were not recorded for this week.",
                fill=WEEK_CARD_USED, font=("Segoe UI", 11),
            )
            if estimated:
                est_l = info.get("estimate_label") or "Estimated from tokens"
                c.create_text(pad_x, 92, anchor="nw", text=est_l,
                              fill=WEEK_CARD_BIG, font=("Segoe UI", 11, "bold"))
                try:
                    tid = c.create_text(0, -40, anchor="nw", text=est_l, font=("Segoe UI", 11, "bold"))
                    bb = c.bbox(tid)
                    c.delete(tid)
                    est_x = pad_x + ((bb[2] - bb[0]) if bb else 140) + 12
                except Exception:
                    est_x = pad_x + 160
                c.create_text(est_x, 90, anchor="nw",
                              text=info.get("estimate_pct_label") or "",
                              fill=WEEK_CARD_BIG, font=("Segoe UI", 16, "bold"))
                if info.get("dollar_label"):
                    c.create_text(pad_x, 112, anchor="nw", text=info["dollar_label"],
                                  fill=WEEK_CARD_USED, font=("Segoe UI", 11))
                bar_y, bar_h = 134, 6
            else:
                bar_y, bar_h = 108, 6
            has_goal = False
        else:
            used = info.get("used_pct_label") or "0% used"
            num, _, rest = used.partition(" ")
            try:
                tmp = c.create_text(pad_x, 42, anchor="nw", text=num, fill=WEEK_CARD_BIG, font=("Segoe UI", 22, "bold"))
                bbox = c.bbox(tmp)
                used_x = (bbox[2] + 8) if bbox else pad_x + 70
            except Exception:
                used_x = pad_x + 70
            c.create_text(used_x, 50, anchor="nw", text=rest or "used",
                          fill=WEEK_CARD_USED, font=("Segoe UI", 16))
            if info.get("dollar_label"):
                c.create_text(pad_x, 74, anchor="nw", text=info["dollar_label"],
                              fill=WEEK_CARD_USED, font=("Segoe UI", 11))
            bar_y, bar_h = 102, 6
        bar_x1, bar_x2 = pad_x, width - pad_x
        bar_w = max(bar_x2 - bar_x1, 1)
        # remainder track, then build and bot
        c.create_rectangle(bar_x1, bar_y, bar_x2, bar_y + bar_h, fill=WEEK_CARD_REMAIN, outline=WEEK_CARD_REMAIN)
        # clip rounded ends with a slight radius look: just a short rectangle is fine (thin bar)
        bx = bar_x1
        build_w = bar_w * max(float(info.get("build_pct") or 0), 0) / 100.0
        bot_w = bar_w * max(float(info.get("bot_pct") or 0), 0) / 100.0
        show_bar = recorded or estimated
        segs = []
        if show_bar and build_w > 0:
            segs.append((bx, bx + build_w, WEEK_CARD_TEAL_EST if estimated else WEEK_CARD_TEAL,
                         WEEK_CARD_TEAL_HATCH if estimated else None))
            bx += build_w
        if show_bar and bot_w > 0:
            segs.append((bx, bx + bot_w, WEEK_CARD_ORANGE_EST if estimated else WEEK_CARD_ORANGE,
                         WEEK_CARD_ORANGE_HATCH if estimated else None))
        for xa, xb, fill, hatch in segs:
            c.create_rectangle(xa, bar_y, xb, bar_y + bar_h, fill=fill, outline=fill)
            if hatch:
                for x1s, y1s, x2s, y2s in _hatch_segments(xa, bar_y, xb, bar_y + bar_h, spacing=4):
                    c.create_line(x1s, y1s, x2s, y2s, fill=hatch, width=1)
        foot_y = 124 if not estimated else 152
        if has_goal:
            # Light blue marker at today's adjusted-pace goal, label just under the bar.
            tp = min(max(float(info["target_pct"]), 0.0), 100.0)
            mx = bar_x1 + bar_w * tp / 100.0
            c.create_line(mx, bar_y - 9, mx, bar_y + bar_h + 5, fill=TARGET_BLUE, width=3)
            tid = c.create_text(mx, bar_y + bar_h + 7, anchor="n", text=info.get("target_label") or f"Today's goal {tp:.1f}%",
                                fill=TARGET_BLUE, font=("Segoe UI", 10, "bold"))
            try:
                bb = c.bbox(tid)
                if bb:
                    if bb[0] < bar_x1:
                        c.move(tid, bar_x1 - bb[0], 0)
                    elif bb[2] > bar_x2:
                        c.move(tid, bar_x2 - bb[2], 0)
            except Exception:
                pass
            foot_y = 144
        # legend
        lx = pad_x
        build_color = WEEK_CARD_TEAL_EST if estimated else WEEK_CARD_TEAL
        bot_color = WEEK_CARD_ORANGE_EST if estimated else WEEK_CARD_ORANGE
        for color, label in ((build_color, info.get("build_label") or "Grok Build"),
                             (bot_color, info.get("bot_label") or "Grok Bot")):
            c.create_oval(lx, foot_y + 5, lx + 8, foot_y + 13, fill=color, outline=color)
            c.create_text(lx + 14, foot_y + 2, anchor="nw", text=label,
                          fill=WEEK_CARD_LEGEND, font=("Segoe UI", 10))
            # advance by an estimate of label width
            try:
                tid = c.create_text(0, -40, anchor="nw", text=label, font=("Segoe UI", 10))
                bb = c.bbox(tid)
                c.delete(tid)
                lx += 14 + ((bb[2] - bb[0]) if bb else 90) + 20
            except Exception:
                lx += 130
        if info.get("resets_label"):
            c.create_text(width - pad_x, foot_y + 2, anchor="ne", text=info["resets_label"],
                          fill=WEEK_CARD_RESETS, font=("Segoe UI", 10))
        if estimated and note:
            c.create_text(pad_x, foot_y + 22, anchor="nw", text=note,
                          fill=WEEK_CARD_USED, font=("Segoe UI", 9),
                          width=max(width - 2 * pad_x, 200))

    def populate(self, ctx: dict) -> None:
        self.ctx = ctx
        live = ctx.get("live") or {}
        model = ctx.get("week") or {}
        made = ctx.get("made_at") or datetime.now(timezone.utc)
        self._refreshed_at = made
        self._update_age_label()
        self._ensure_age_clock()
        viewing_past = not ctx.get("view_is_current", True)
        self._sync_history_nav(ctx)
        if viewing_past:
            self.title_label.configure(text="Past week")
            try:
                self.root.title(f"Grok Usage — {ctx.get('week_label') or 'past week'}")
            except Exception:
                pass
            self.as_of.configure(
                text=(
                    f"Showing a past week. Collector last fetched {et(made)}. "
                    "Days start at the reset time. Reading data only; no Grok usage spent."
                )
            )
            if live.get("pct") is not None:
                self.pct_label.configure(text=f"{live['pct']:.1f}% used")
                plan = f" · {live['plan']}" if live.get("plan") else ""
                dollars = ""
                if live.get("budget_cents"):
                    dollars = (
                        f"{fmt_dollars(cents_to_dollars(live['used_cents']))} of "
                        f"{fmt_dollars(cents_to_dollars(live['budget_cents']))}{plan}  ·  "
                    )
                self.sub_label.configure(text=f"{dollars}Week ended {et(ctx['wend'])}")
            else:
                total = (ctx.get("token_stats") or {}).get("week_total") or ctx.get("week_total") or 0
                self.pct_label.configure(text=f"{fmt_tokens(total)} tokens")
                self.sub_label.configure(
                    text=f"{et(ctx['wstart'])} to {et(ctx['wend'])}. Official weekly percent was not stored for this week."
                )
        else:
            self.title_label.configure(text="Current usage")
            try:
                self.root.title("Grok Usage")
            except Exception:
                pass
            self.as_of.configure(text=f"Current usage, as of {et(made)}. Days start at the reset time. Reading data only; no Grok usage spent.")

            if live.get("pct") is not None:
                self.pct_label.configure(text=f"{live['pct']:.1f}% used")
                plan = f" · {live['plan']}" if live.get("plan") else ""
                self.sub_label.configure(
                    text=(
                        f"{fmt_dollars(cents_to_dollars(live['used_cents']))} of "
                        f"{fmt_dollars(cents_to_dollars(live['budget_cents']))}"
                        f"{plan}  ·  Resets in {human_delta(model.get('reset_in_s') or 0)} "
                        f"({et(ctx['wend'])})"
                    )
                )
            else:
                self.pct_label.configure(text="Weekly limit unavailable")
                self.sub_label.configure(text=f"This week: {et(ctx['wstart'])} to {et(ctx['wend'])}. {ctx.get('wnote') or ''}")

        self._clear(self.legend)
        for item in model.get("legend") or []:
            chip = ttk.Frame(self.legend, style="Card.TFrame", padding=(10, 6))
            chip.pack(side="left", padx=(0, 8))
            sw = self.tk.Canvas(chip, width=12, height=12, bg=BG_PANEL, highlightthickness=0)
            sw.pack(side="left", padx=(0, 6))
            sw.create_rectangle(0, 0, 12, 12, fill=BUDGET_COLOR.get(item["product"], ACCENT), outline="")
            txt = display_name(item["product"])
            if item.get("pct") is not None:
                txt += f"  {item['pct']:.1f}%"
            if item.get("dollars") is not None:
                txt += f"  ·  {fmt_dollars(item['dollars'])}"
            ttk.Label(chip, text=txt, style="Card.TLabel").pack(side="left")

        if ctx.get("banner"):
            self.banner_label.configure(text=ctx["banner"])
        else:
            self.banner_label.configure(text="")

        self._clear(self.tiles)
        card_info = week_included_card_from_ctx(ctx, live, model)
        self._daily_target = daily_end_target(model) if not viewing_past else None
        if card_info.get("recorded") and self._daily_target:
            card_info["target_pct"] = self._daily_target["pct"]
            card_info["target_label"] = self._daily_target["short"]
        self._week_card_info = card_info
        self._show_daily_target()
        self.week_card.update_idletasks()
        self._paint_week_card(card_info, max(self.week_card.winfo_width(), 400))
        if live.get("budget_cents"):
            used_d = cents_to_dollars(live["used_cents"])
            bud_d = cents_to_dollars(live["budget_cents"])
            left_d = bud_d - used_d
            left_pct = 100 - (model.get("week_pct") or 0)
            t_today = model.get("adjusted") or 0
            left_today = model.get("left_today") or 0
            ts = ctx.get("token_stats") or {}
            def _share(i):
                name = display_name(i["product"]).replace("Grok ", "")
                bits = [f"{i['pct']:.1f}%"]
                if i.get("dollars") is not None:
                    bits.append(fmt_dollars(i["dollars"]))
                return f"{name} " + "  ".join(bits)
            build_bot = " / ".join(
                _share(i)
                for i in (model.get("legend") or [])
                if i.get("pct") is not None and i["product"] in ("grok-build", "grok-bot")
            ) or "—"
            t_today_d = t_today / 100.0 * bud_d
            left_today_d = left_today / 100.0 * bud_d
            today_so_far = model.get("today_pct") or 0
            today_so_far_d = today_so_far / 100.0 * bud_d
            if left_today < 0:
                left_today_val = f"over by {fmt_dollars(abs(left_today_d))}  ·  {abs(left_today):.1f}%"
            else:
                left_today_val = f"{fmt_dollars(left_today_d)}  ·  {left_today:.1f}%"
            used_sub = f"of the {fmt_dollars(bud_d)} weekly budget"
            if ts.get("week_total"):
                used_sub = f"{fmt_tokens(ts['week_total'])} tokens this week  ·  " + used_sub
            build_sub = "share of the weekly budget"
            if ts.get("week_total") or ts.get("build") or ts.get("bot"):
                build_sub = f"{fmt_tokens(ts.get('build') or 0)} / {fmt_tokens(ts.get('bot') or 0)} tokens this week"
            today_sub = f"today so far {fmt_dollars(today_so_far_d)}  ·  {today_so_far:.1f}%"
            if ts.get("today_total"):
                today_sub += f"  ·  {fmt_tokens(ts['today_total'])} tokens"
            cards = [
                ("Used so far", f"{fmt_dollars(used_d)}  ·  {model.get('week_pct', 0):.1f}%", used_sub),
                ("Left in the week", f"{fmt_dollars(left_d)}  ·  {left_pct:.1f}%", "remaining"),
                ("Build / Bot", build_bot, build_sub),
                ("Today's target", f"{fmt_dollars(t_today_d)}  ·  {t_today:.1f}%", "adjusted target for today"),
                ("Left in today's budget",
                 left_today_val,
                 today_sub),
                ("Time left in today's 24h",
                 human_delta(model.get("time_left_s") or 0),
                 f"until {et(model['today_end'])}" if model.get("today_end") else ""),
            ]
            for i, (title, value, sub) in enumerate(cards):
                c = self._card(self.tiles, title, value, sub)
                c.grid(row=i // 3, column=i % 3, sticky="nsew", padx=4, pady=4)
            for col in range(3):
                self.tiles.columnconfigure(col, weight=1)

        od = ctx.get("ondemand_dollars") or 0
        eff = ctx.get("token_efficiency") or {}
        self._clear(self.rate_tiles)
        boxes = eff.get("boxes") or price_rate_boxes(live, eff)
        for i, b in enumerate(boxes):
            c = self._card(self.rate_tiles, b["title"], b["value"], b.get("sub") or "", wraplength=320)
            c.grid(row=i // 3, column=i % 3, sticky="nsew", padx=4, pady=4)
        for col in range(3):
            self.rate_tiles.columnconfigure(col, weight=1)
        self.price_ratio.configure(text=eff.get("price_ratio") or "")
        self.allowance_note.configure(text=eff.get("note") or "")
        self.ondemand_note.configure(
            text=(
                ondemand_sentence(ctx)
                if od else ""
            )
        )
        cache = ctx.get("cache_stats") or {}
        self._clear(self.cache_tiles)
        cache_rows = [r for r in (cache.get("products") or []) if r.get("input")]
        self.cache_title.configure(text="Cached input this week" if cache_rows else "")
        for i, r in enumerate(cache_rows):
            c = self._card(
                self.cache_tiles, r["name"],
                f"{r['cached_pct']:.1f}% of input cached",
                f"{fmt_tokens(r['cached_prompt'])} cached  ·  {fmt_tokens(r['prompt'])} fresh prompt",
                wraplength=320,
            )
            c.grid(row=i // 3, column=i % 3, sticky="nsew", padx=4, pady=4)
        for col in range(3):
            self.cache_tiles.columnconfigure(col, weight=1)
        note_bits = []
        if cache.get("note"):
            note_bits.append(cache["note"])
        if cache.get("pricing_note"):
            note_bits.append(cache["pricing_note"])
        self.cache_note.configure(text="  ".join(note_bits))

        mb = ctx.get("model_breakdown") or {}
        self.models_note.configure(text=mb.get("note") or "")
        for item in self.model_tree.get_children():
            self.model_tree.delete(item)
        mrows = mb.get("rows") or []
        for r in mrows:
            name = r["model"] if r["model"] else "(no model name)"
            cost = fmt_dollars(r["cost"]) if r.get("cost") is not None else "—"
            self.model_tree.insert(
                "", "end",
                values=(name, r["product_short"], fmt_tokens(r["tokens"]), f"{r['share']:.1f}%", cost),
            )
        self.model_tree.configure(height=min(max(len(mrows), 3), 12))

        if model.get("estimated"):
            self.week_note.configure(
                text=(
                    f"Daily bars are estimated from each day's share of this week's {model.get('weight_name') or 'tokens'}, "
                    f"scaled to the live weekly percent ({week_estimate_reason(model)}). Hatched = estimated. "
                    "A whole bar is green if that day's total is at or under its own adjusted target, or red if it went over "
                    "(each source has its own green shade, or its own red shade on an over-target day: Grok Build, Grok Bot, Grok Chat, Cursor; Other is grey). Each day's target is (100 minus the week percent already used "
                    "at the start of that day) divided by the days left including that day. A short tick on the bar marks that target. "
                    f"{week_tank_caption(model)} "
                    "The number under each day is the week total at the end of that day. "
                    "Days run from the live reset time to the same time the next day."
                )
            )
        else:
            self.week_note.configure(
                text=(
                    "Daily bars are exact: each bar is one 24h day from the live reset time to the same time the next day "
                    "(from grok.com billing events, bucketed by each event's timestamp). "
                    f"The live weekly percent is split by this week's {model.get('weight_name') or 'event weight'}. "
                    "Solid bars = exact. A whole bar is green if that day's total is at or under its own adjusted target, or red if it went over "
                    "(each source has its own green shade, or its own red shade on an over-target day: Grok Build, Grok Bot, Grok Chat, Cursor; Other is grey). Each day's target is (100 minus the week percent already used "
                    "at the start of that day) divided by the days left including that day. A short tick on the bar marks that target. "
                    f"{week_tank_caption(model)} "
                    "The number under each day is the week total at the end of that day."
                )
            )

        _xn = extra_note_sentence(model.get("extra_days"))
        if _xn and (model.get("y_unit") or "pct") != "tokens":
            self.week_note.configure(text=(self.week_note.cget("text") or "") + " " + _xn)

        self._clear_canvases()
        t0 = time.perf_counter()
        if model.get("buckets"):
            self._draw_fig(chart_week_budget(model), self.week_host)
        tpd = ctx.get("tokens_per_day") or {}
        if tpd.get("rows"):
            self._draw_fig(chart_tokens_per_day(tpd), self.daily_host)
        cache = ctx.get("cache_stats") or {}
        if any((r.get("products") or {}) for r in (cache.get("days") or [])):
            self._draw_fig(chart_cached_share({
                "title": "Cached share of input per day",
                "days": cache.get("days") or [],
            }), self.daily_host)
        dpd = ctx.get("dollars_per_day") or {}
        if dpd.get("has_included") or dpd.get("ondemand_total"):
            self._draw_fig(chart_dollars_per_day(dpd), self.daily_host)
        costweek_fig = None
        try:
            costweek_fig = cost_week_figure(ctx)
            if costweek_fig is not None:
                self._draw_fig(costweek_fig, self.costweek_host)
        except Exception as ex:
            log(f"  cost week chart failed: {type(ex).__name__}")
            costweek_fig = None
        cost_fig = None
        try:
            cost_fig = chart_cost_history(ctx.get("cost_history") or {})
            if cost_fig is not None:
                self._draw_fig(cost_fig, self.cost_host)
        except Exception as ex:
            log(f"  cost history chart failed: {type(ex).__name__}")
            cost_fig = None

        for item in self.tree.get_children():
            self.tree.delete(item)
        week_total = ctx.get("week_total") or 1
        for p, t in ctx.get("split") or []:
            cents = (live.get("by_product_cents") or {}).get(p)
            dollars = fmt_dollars(cents_to_dollars(cents)) if cents is not None else "—"
            budget = f"{100 * cents / live['budget_cents']:.1f}%" if cents is not None and live.get("budget_cents") else "—"
            self.tree.insert("", "end", values=(display_name(p), fmt_int(t), f"{100 * t / week_total:.1f}%", dollars, budget))

        self.sources_label.configure(text="Sources: " + "  |  ".join(f"{a}: {b}" for a, b in ctx.get("sources") or []))
        draw_s = time.perf_counter() - t0
        (ctx.setdefault("timings", {}))["drawing charts"] = draw_s
        log(f"  drawing charts {draw_s:.2f}s")
        recorded = bool((self._week_card_info or {}).get("recorded"))
        has_models = bool(mrows or (mb.get("note") if (ctx.get("model_breakdown") or {}) else None))
        has_split = bool(ctx.get("split"))
        hist_note = " ".join(x for x in ((ctx.get("history_banner") or ""), (ctx.get("history_note") or "")) if x)
        self._repack_optional({
            self.legend: bool(model.get("legend")),
            self.banner_frame: bool(ctx.get("banner")),
            self.week_card: True,
            self.rate_tiles: bool(recorded and boxes),
            self.price_ratio: bool(recorded and eff.get("price_ratio")),
            self.allowance_note: bool(recorded and eff.get("note")),
            self.tiles: bool(recorded and live.get("budget_cents")),
            self.ondemand_note: bool(od),
            self.cache_title: bool(cache_rows),
            self.cache_tiles: bool(cache_rows),
            self.cache_note: bool(cache_rows and note_bits),
            self.hist_row: True,
            self.week_title: True,
            self.history_note: bool(hist_note),
            self.week_note: bool((self.week_note.cget("text") or "").strip()),
            self.target_row: bool(self._daily_target) and not viewing_past,
            self.week_host: bool(model.get("buckets")),
            self.costweek_title: costweek_fig is not None,
            self.costweek_note: costweek_fig is not None,
            self.costweek_host: costweek_fig is not None,
            self.cost_title: cost_fig is not None,
            self.cost_note: cost_fig is not None,
            self.cost_host: cost_fig is not None,
            self.models_title: has_models,
            self.models_note: bool(has_models and mb.get("note")),
            self.model_tree: has_models,
            self.tree: has_split,
            self.daily_host: True,
            self.sources_label: bool(ctx.get("sources")),
        })
        self.root.update_idletasks()
        # Chart packing can reset Tk's geometry to the startup default unless
        # the saved size is applied again after the first draw.
        if self._pending_geometry:
            self._restoring_settings = True
            try:
                apply_window_geometry(self.root, self._pending_geometry)
            except Exception:
                pass
            try:
                self.root.after(200, lambda: self._end_restore_settings(clear_pending=True))
            except Exception:
                self._restoring_settings = False
                self._pending_geometry = None
        self._restore_scroll()
        self._update_cookie_alert()

    def _set_progress(self, label: str, done: int | None, total: int) -> None:
        try:
            if not self.root.winfo_exists():
                return
            self.status.configure(text=label)
            if total:
                self.progress.configure(maximum=max(total, 1))
            if done is not None:
                self.progress.configure(value=done)
            if not self.progress.winfo_ismapped():
                self.progress.pack(side="left", padx=(12, 0))
        except Exception:
            pass

    def _hide_progress(self) -> None:
        try:
            self.progress.configure(value=0)
            self.progress.pack_forget()
            self.status.configure(text="")
        except Exception:
            pass

    def _progress_from_worker(self, label, done, total):
        # Marshall to the UI thread. Never touch Tk from the worker.
        self.root.after(0, lambda l=label, d=done, t=total: self._set_progress(l, d, t))

    def _update_age_label(self) -> None:
        if self._fetching:
            return
        when = self._refreshed_at
        if when is None:
            return
        try:
            self.refreshed.configure(text=last_refreshed_label(when))
        except Exception:
            pass

    def _ensure_age_clock(self) -> None:
        if self._age_after_id is not None:
            return
        self._tick_age_label()

    def _tick_age_label(self) -> None:
        self._age_after_id = None
        self._update_age_label()
        try:
            self._tick_daily_target()
        except Exception:
            pass
        try:
            if self.root.winfo_exists():
                self._age_after_id = self.root.after(60_000, self._tick_age_label)
        except Exception:
            pass

    def _cancel_age_clock(self) -> None:
        aid = self._age_after_id
        self._age_after_id = None
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass

    def _on_root_configure(self, event=None) -> None:
        if event is not None and event.widget is not self.root:
            return
        if self._restoring_settings:
            return
        self._schedule_save_settings()

    def _schedule_save_settings(self, delay: int = SETTINGS_DEBOUNCE_MS) -> None:
        if self._restoring_settings:
            return
        try:
            if not self.root.winfo_exists():
                return
        except Exception:
            return
        aid = self._settings_after_id
        self._settings_after_id = None
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        try:
            self._settings_after_id = self.root.after(delay, self._save_settings_now)
        except Exception:
            pass

    def _column_widths(self, tree, defaults) -> dict:
        out = {}
        for name, default in defaults:
            try:
                out[name] = clamp_column_width(tree.column(name, "width"), default)
            except Exception:
                out[name] = default
        return out

    def _apply_column_widths(self, saved: dict) -> None:
        saved = saved or {}
        for tree, key, defaults in (
            (self.model_tree, "model_tree", MODEL_TREE_DEFAULTS),
            (self.tree, "tree", PRODUCT_TREE_DEFAULTS),
        ):
            widths = saved.get(key) or {}
            for name, default in defaults:
                try:
                    tree.column(name, width=clamp_column_width(widths.get(name), default))
                except Exception:
                    pass

    def _collect_ui_settings(self) -> dict:
        data = {
            "window": collect_window_geometry(self.root),
            "scroll": {},
            "columns": {
                "model_tree": self._column_widths(self.model_tree, MODEL_TREE_DEFAULTS),
                "tree": self._column_widths(self.tree, PRODUCT_TREE_DEFAULTS),
            },
        }
        try:
            frac = self.scroller.yview()
            if frac:
                data["scroll"]["y"] = float(frac[0])
        except Exception:
            pass
        return data

    def _save_settings_now(self) -> None:
        self._settings_after_id = None
        if self._restoring_settings:
            return
        try:
            if not self.root.winfo_exists():
                return
            data = self._collect_ui_settings()
            save_ui_settings(data)
            self._settings = data
        except Exception as ex:
            log(f"  could not save window settings: {type(ex).__name__}")

    def _on_root_mapped_restore(self, event=None) -> None:
        """Windows Tk ignores size in geometry() until the window is mapped."""
        if event is not None and getattr(event, "widget", None) is not self.root:
            return
        if not self._pending_geometry:
            return
        self._restoring_settings = True
        try:
            apply_window_geometry(self.root, self._pending_geometry)
        except Exception:
            self._restoring_settings = False

    def _restore_window_settings(self) -> None:
        self._restoring_settings = True
        try:
            self.root.update_idletasks()
            saved = (self._settings or {}).get("window") or {}
            self._pending_geometry = saved or self._pending_geometry
            resolved = apply_window_geometry(self.root, saved)
            geom = self.root.geometry()
            if resolved.get("fallback"):
                log("  window settings: saved position was off-screen or on a missing monitor; opened on the primary display")
            else:
                log(f"  window settings restored from {SETTINGS_FILE} ({geom})")
            self._restore_scroll()
        except Exception as ex:
            log(f"  could not restore window settings: {type(ex).__name__}")
        try:
            self.root.after(300, self._end_restore_settings)
        except Exception:
            self._restoring_settings = False

    def _end_restore_settings(self, clear_pending: bool = False) -> None:
        try:
            if self._pending_geometry:
                apply_window_geometry(self.root, self._pending_geometry)
        except Exception:
            pass
        self._restoring_settings = False
        self._restore_scroll()
        if clear_pending:
            self._pending_geometry = None

    def _restore_scroll(self) -> None:
        y = ((self._settings or {}).get("scroll") or {}).get("y")
        if not isinstance(y, (int, float)) or not (0 <= float(y) <= 1):
            return
        try:
            self.scroller.yview_moveto(float(y))
        except Exception:
            pass

    def _on_close(self) -> None:
        self._restoring_settings = False
        aid = self._settings_after_id
        self._settings_after_id = None
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        self._save_settings_now()
        self._cancel_age_clock()
        auto = getattr(self, "_auto_after_id", None)
        self._auto_after_id = None
        if auto is not None:
            try:
                self.root.after_cancel(auto)
            except Exception:
                pass
        hid = getattr(self, "_hide_after_id", None)
        self._hide_after_id = None
        if hid is not None:
            try:
                self.root.after_cancel(hid)
            except Exception:
                pass
        self._clear_canvases()
        try:
            self.root.destroy()
        except Exception:
            pass

    def _schedule_autorefresh(self, delay_s: float | None = None) -> None:
        """(Re)arm the single auto-refresh timer. Hidden; never touches focus or geometry."""
        if getattr(self.args, "force_fetch", False) or getattr(self.args, "test_refreshes", 0) \
                or getattr(self.args, "screenshot", None):
            return
        aid = self._auto_after_id
        self._auto_after_id = None
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        try:
            ms = int(1000 * (AUTO_REFRESH_SEC if delay_s is None else delay_s))
            self._auto_after_id = self.root.after(ms, self._autorefresh_tick)
        except Exception:
            self._auto_after_id = None

    def _autorefresh_tick(self) -> None:
        self._auto_after_id = None
        if self._fetching or self._auto_checking or self._collector_busy:
            self._schedule_autorefresh()
            return
        self._auto_checking = True

        def work():
            sig = snapshot_signature()  # stat only, off the UI thread (G: can be slow)
            try:
                self.root.after(0, lambda s=sig: self._autorefresh_result(s))
            except Exception:
                pass

        threading.Thread(target=work, daemon=True, name="grok-usage-autorefresh").start()

    def _autorefresh_result(self, sig) -> None:
        self._auto_checking = False
        try:
            action, self._snap_pending_sig = autorefresh_step(sig, self._snap_loaded_sig, self._snap_pending_sig)
            if action == "reload" and not self._fetching:
                log("Auto-refresh: collector snapshot changed; reloading quietly")
                self._start_fetch(write_files=False, notify=False, from_store=True, quiet=True)
            elif action == "wait":
                self._schedule_autorefresh(AUTO_REFRESH_SETTLE_SEC)
                return
        except Exception as ex:
            crash_log(f"Auto-refresh check failed: {type(ex).__name__}", ex)
        self._schedule_autorefresh()

    def _start_fetch(self, write_files: bool | None = None, notify: bool = True,
                    from_store: bool | None = None, quiet: bool = False) -> None:
        # Called at startup (notify=True, one optional notify) and by Refresh (notify=False).
        # The age clock never calls this. Startup prefers a collector snapshot (from_store=None);
        # Refresh is the manual network fallback (from_store=False).
        if self._fetching:
            return
        self._fetching = True
        if write_files is None:
            write_files = bool(self._write_files_on_next)
            self._write_files_on_next = False
        try:
            self.refresh_btn.configure(state="disabled")
        except Exception:
            pass
        if not quiet:
            self._set_progress("Starting…", 0, 4)
        progress = (lambda *_a: None) if quiet else self._progress_from_worker

        def work():
            ctx = None
            snap_sig = None
            try:
                use_store = from_store
                cache = None
                if use_store is not False:
                    # Signature BEFORE the copy: if the collector writes again
                    # during the copy, the next check sees a newer signature.
                    snap_sig = snapshot_signature()
                if use_store is None:
                    cache = copy_nas_snapshot_to_cache()
                    use_store = cache is not None
                elif use_store:
                    cache = copy_nas_snapshot_to_cache(allow_stale=not quiet)
                    if cache is None:
                        use_store = False
                        if quiet:
                            raise OSError("collector snapshot could not be copied")
                if use_store:
                    ctx = collect_data(
                        self.args, progress=progress,
                        skip_network=True, store_path=cache,
                    )
                else:
                    ctx = collect_data(self.args, progress=progress)
            except Exception as ex:
                crash_log(f"Fetch failed: {type(ex).__name__}", ex)
                ctx = dict(self.ctx or {})
                ctx["ok"] = False
                ctx["message"] = f"error: {type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
                ctx["banner"] = ctx["message"]
                ctx.setdefault("made_at", datetime.now(timezone.utc))
                log(ctx["message"])
            self.root.after(0, lambda c=ctx, w=write_files, n=notify, s=snap_sig:
                            self._refresh_done(c, write_files=w, notify=n, quiet=quiet, snap_sig=s))

        threading.Thread(target=work, daemon=True, name="grok-usage-fetch").start()

    def on_refresh(self) -> None:
        # Manual only — nothing else calls this on a timer.
        # Never run the notify command on Refresh; that is once per launch (first load) or a fatal crash.
        # This is the fallback local incremental fetch when the collector is not used.
        # When the collector snapshot is fresh, Refresh reloads it at once (the same
        # data the collector just stored). Otherwise it does the incremental grok.com
        # fetch into the local store, as before. --force-fetch always fetches.
        if not getattr(self.args, "force_fetch", False) and snapshot_signature() is not None \
                and snapshot_is_fresh(NAS_SNAPSHOT):
            self._start_fetch(write_files=False, notify=False, from_store=True)
            return
        self._start_fetch(write_files=False, notify=False, from_store=False)

    def _refresh_done(self, ctx: dict, write_files: bool = False, notify: bool = True,
                      quiet: bool = False, snap_sig=None) -> None:
        if snap_sig is not None:
            # Remember what was loaded (even if a quiet reload failed, so a bad
            # file is not retried every check; the next collector write retries).
            self._snap_loaded_sig = snap_sig
        if quiet:
            self._refresh_quiet_done(ctx)
            return
        try:
            self._set_progress("Drawing charts...", 3, 4)
            if write_files and ctx and ctx.get("ok"):
                try:
                    t0 = time.perf_counter()
                    render_pngs(ctx)
                    write_outputs(ctx)
                    (ctx.setdefault("timings", {}))["write files"] = time.perf_counter() - t0
                    log(f"Dashboard : {OUT_DIR / 'dashboard.html'} ({ctx['timings']['write files']:.2f}s)")
                except Exception as ex:
                    crash_log(f"Writing output files failed: {type(ex).__name__}", ex)
            if ctx:
                self._base_ctx = ctx
                self.populate(apply_history_view(ctx, self._view_wend_key))
            if notify and ctx is not None:
                try:
                    notify_done(bool(ctx.get("ok")), ctx.get("message") or "refresh finished")
                except Exception as ex:
                    crash_log(f"notify command failed: {type(ex).__name__}", ex)
            self._set_progress("Done", 4, 4)
            self._hide_after_id = self.root.after(800, self._hide_progress)
        except Exception as ex:
            crash_log(f"Refresh finish failed: {type(ex).__name__}", ex)
        finally:
            self._fetching = False
            try:
                self.refresh_btn.configure(state="normal")
            except Exception:
                pass
            self._update_age_label()
            self._ensure_age_clock()
            self._refresh_collector_panel()
            self._maybe_notify_collector_alert()
            self._refresh_count += 1
            if getattr(self.args, "test_refreshes", 0):
                self.root.after(200, self._continue_test_refreshes)
            elif self._refresh_count == 1 and getattr(self.args, "screenshot", None):
                self.root.after(700, lambda: self._do_screenshot(self.args.screenshot))

    def _refresh_quiet_done(self, ctx: dict) -> None:
        """Finish an auto-refresh: redraw in place, keep scroll; no progress bar, no Done.bat."""
        try:
            if ctx and ctx.get("ok"):
                try:
                    y = float(self.scroller.yview()[0])
                except Exception:
                    y = None
                self._base_ctx = ctx
                self.populate(apply_history_view(ctx, self._view_wend_key))
                if y is not None:
                    try:
                        self.root.update_idletasks()
                        self.scroller.yview_moveto(y)
                    except Exception:
                        pass
                log("Auto-refresh: redrawn from the collector snapshot")
            else:
                log("Auto-refresh: reload failed; keeping the current view "
                    + sanitize_log_text(str((ctx or {}).get("message") or ""))[:150])
        except Exception as ex:
            crash_log(f"Auto-refresh redraw failed: {type(ex).__name__}", ex)
        finally:
            self._fetching = False
            try:
                self.refresh_btn.configure(state="normal")
            except Exception:
                pass
            self._update_age_label()
            self._ensure_age_clock()
            self._refresh_collector_panel()

    def _set_collector_busy(self, busy: bool, kind: str | None = None) -> None:
        """Busy: disable all collector buttons (badge shows Starting/Stopping). Idle: back to state-based buttons."""
        self._collector_busy = (kind or "run") if busy else None
        if busy:
            for attr in ("collector_start_btn", "collector_stop_btn", "collector_run_btn", "collector_update_btn"):
                btn = getattr(self, attr, None)
                if btn is None:
                    continue
                try:
                    btn.configure(state="disabled")
                except Exception:
                    pass
        self._refresh_collector_panel()

    def _apply_collector_buttons(self, key: str) -> None:
        """Running: Start dim/disabled, Stop active. Stopped: Start highlighted, Stop disabled. Run now stays on."""
        if self._collector_busy:
            return
        start, stop = self.collector_start_btn, self.collector_stop_btn
        try:
            if key in ("running", "warn"):
                start.configure(state="disabled", style="Coll.TButton")
                stop.configure(state="normal", style="CollStop.TButton")
            elif key == "stopped":
                start.configure(state="normal", style="CollStart.TButton")
                stop.configure(state="disabled", style="Coll.TButton")
            else:
                start.configure(state="normal", style="Coll.TButton")
                stop.configure(state="normal", style="Coll.TButton")
            self.collector_run_btn.configure(state="normal")
            self.collector_update_btn.configure(state="normal")
        except Exception:
            pass

    def _refresh_collector_panel(self) -> None:
        status = load_collector_status()
        # Re-read the cron state each time (Start/Stop rewrite collector-cron.json);
        # fall back to the last state this window set if the file can't be read.
        enabled = None
        state = load_json_file(NAS_CRON_STATE)
        if "enabled" in state:
            enabled = bool(state.get("enabled"))
            self._cron_enabled = enabled
        else:
            enabled = self._cron_enabled
        store_ok = bool(status) or NAS_STATUS.exists()
        if not store_ok:
            text = "snapshot directory is not reachable (check snapshot_dir in your config)"
        else:
            text = format_status_line(status, enabled)
        busy = self._collector_busy if self._collector_busy in ("start", "stop") else None
        badge = collector_state(status, enabled, busy=busy, store_ok=store_ok,
                                started_epoch=self._collector_started_epoch)
        try:
            self.collector_status.configure(text=text)
            self.collector_badge.configure(text=badge["text"], fg=badge["color"])
        except Exception:
            pass
        self._apply_collector_buttons(badge["key"])
        self._update_cookie_alert(status)

    def _update_cookie_alert(self, status: dict | None = None) -> None:
        """Show the big red COOKIE EXPIRED line and turn Update cookie red while the cookie is expired;
        restore the normal look once it is valid again."""
        try:
            if status is None:
                status = load_collector_status()
            expired = collector_cookie_expired(status, (self.ctx or {}).get("banner_kind"),
                                               self._cookie_pushed_epoch)
            if expired:
                if self.cookie_alert.winfo_manager() != "pack":
                    self.cookie_alert.pack(fill="x", padx=20, pady=(8, 0), before=self.pct_label)
                self.collector_update_btn.configure(style="CollCookieExpired.TButton")
            else:
                if self.cookie_alert.winfo_manager() == "pack":
                    self.cookie_alert.pack_forget()
                if str(self.collector_update_btn.cget("style")) != "Coll.TButton":
                    self.collector_update_btn.configure(style="Coll.TButton")
            self._cookie_alert_on = expired
        except Exception as ex:
            log(f"  cookie alert update failed: {type(ex).__name__}")

    def _ensure_collector_clock(self) -> None:
        if self._collector_after_id is not None:
            return
        def tick():
            self._collector_after_id = None
            try:
                self._refresh_collector_panel()
                self._maybe_notify_collector_alert()
            finally:
                try:
                    self._collector_after_id = self.root.after(60_000, tick)
                except Exception:
                    self._collector_after_id = None
        self._collector_after_id = self.root.after(60_000, tick)

    def _maybe_notify_collector_alert(self) -> None:
        alert = pending_collector_alert()
        if not alert:
            return
        notify_collector_alert(alert)
        self._refresh_collector_panel()

    def on_collector_start(self) -> None:
        self._run_collector_action(lambda: collector_set_enabled(True), "Starting collector…", kind="start")

    def on_collector_stop(self) -> None:
        self._run_collector_action(lambda: collector_set_enabled(False), "Stopping collector…", kind="stop")

    def on_collector_run_now(self) -> None:
        def work():
            ok, msg = collector_run_now()
            def done():
                self._set_collector_busy(False)
                if ok:
                    self.status.configure(text="Collector run finished; reloading snapshot…")
                    self._start_fetch(write_files=False, notify=False, from_store=True)
                else:
                    self.status.configure(text="Collector run failed: " + msg)
                    self._maybe_notify_collector_alert()
            self.root.after(0, done)
        if self._fetching:
            self.status.configure(text="Wait for the current load to finish, then try Run now.")
            return
        self._set_collector_busy(True, "run")
        self.status.configure(text="Running collector…")
        threading.Thread(target=work, daemon=True, name="grok-usage-collector-run").start()

    def _run_collector_action(self, fn, busy_text: str, kind: str | None = None) -> None:
        def work():
            try:
                ok, msg = fn()
            except Exception as ex:
                ok, msg = False, f"collector command failed ({type(ex).__name__})"
            def done():
                if ok and "started" in msg:
                    self._cron_enabled = True
                    self._collector_started_epoch = time.time()
                elif ok and "stopped" in msg:
                    self._cron_enabled = False
                    self._collector_started_epoch = None
                self.status.configure(text=msg)
                self._set_collector_busy(False)  # repaints badge + buttons right away
            self.root.after(0, done)
        self._set_collector_busy(True, kind)
        self.status.configure(text=busy_text)
        threading.Thread(target=work, daemon=True, name="grok-usage-collector-ctl").start()

    def on_update_nas_cookie(self) -> None:
        """Automatic cookie update (2026-12-18): opens a dedicated Grok sign-in Chrome
        window (own profile, never your normal Chrome), reads its grok.com cookies
        over the local DevTools connection, verifies them against grok.com, pushes the
        verified cookie to the NAS collector and saves it locally. "Manual paste..."
        opens the old paste box. Cookie values are never shown or logged."""
        try:
            import helper_auto_cookie as hac
        except Exception as ex:
            log(f"  auto cookie helper unavailable ({type(ex).__name__}); using manual paste")
            self.on_update_nas_cookie_manual()
            return
        existing = getattr(self, "_auto_cookie_win", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.lift()
                    return
            except Exception:
                pass
        tk = self.tk
        win = tk.Toplevel(self.root)
        self._auto_cookie_win = win
        win.title("Updating Grok cookie...")
        win.configure(bg=BG)
        win.transient(self.root)
        try:
            win.geometry(f"+{self.root.winfo_rootx() + 80}+{self.root.winfo_rooty() + 80}")
        except Exception:
            pass
        ttk.Label(win, text="Updating Grok cookie...", style="TLabel",
                  font=("Segoe UI", 12, "bold")
                  ).pack(anchor="w", padx=16, pady=(16, 6))
        status = ttk.Label(win, text="Opening Grok sign-in window...", style="TLabel",
                           justify="left", wraplength=460)
        status.pack(anchor="w", padx=16, pady=(0, 6))
        ttk.Label(win, style="Dim.TLabel", justify="left", wraplength=460,
                  text=("A separate Grok sign-in window opens in Chrome (its own profile; your normal\n"
                        "Chrome is not touched). Sign in to grok.com there if asked. This finishes by\n"
                        "itself once grok.com accepts the sign-in.")
                  ).pack(anchor="w", padx=16, pady=(0, 4))
        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=16, pady=(8, 16))

        cancel = threading.Event()
        state = {"chrome": None, "finished": False, "manual": False}

        def set_status(text: str) -> None:
            def apply():
                try:
                    if win.winfo_exists():
                        status.configure(text=text)
                except Exception:
                    pass
            try:
                self.root.after(0, apply)
            except Exception:
                pass

        def close_dialog() -> None:
            state["finished"] = True
            try:
                win.destroy()
            except Exception:
                pass
            if getattr(self, "_auto_cookie_win", None) is win:
                self._auto_cookie_win = None

        def cleanup_chrome() -> None:
            chrome = state.get("chrome")
            if chrome is not None:
                try:
                    chrome.close()
                except Exception as ex:
                    log(f"  auto cookie: closing dedicated Chrome failed ({type(ex).__name__})")
                state["chrome"] = None

        def do_cancel() -> None:
            cancel.set()
            set_status("Cancelling...")
            def work():
                cleanup_chrome()
                self.root.after(0, close_dialog)
            threading.Thread(target=work, daemon=True, name="grok-usage-auto-cookie-cancel").start()

        def manual_done() -> None:
            # Manual paste succeeded: stop the automatic flow and close the dedicated window.
            cancel.set()
            def work():
                cleanup_chrome()
                self.root.after(0, close_dialog)
            threading.Thread(target=work, daemon=True, name="grok-usage-auto-cookie-manual").start()

        def open_manual() -> None:
            self.on_update_nas_cookie_manual(on_success=manual_done)

        def finish_success() -> None:
            self._cookie_pushed_epoch = time.time()
            self._update_cookie_alert()
            close_dialog()
            self.status.configure(text="Grok cookie updated automatically; running collector...")
            def work():
                try:
                    ok, msg = collector_run_now()
                except Exception as ex:
                    ok, msg = False, f"collector run failed ({type(ex).__name__})"
                def done():
                    self._refresh_collector_panel()
                    if ok:
                        self.status.configure(text="Grok cookie updated; collector run finished.")
                        try:
                            if not self._fetching:
                                self._start_fetch(write_files=False, notify=False, from_store=True)
                        except Exception:
                            pass
                    else:
                        self.status.configure(text="Grok cookie updated; collector run: " + msg)
                self.root.after(0, done)
            threading.Thread(target=work, daemon=True, name="grok-usage-auto-cookie-run").start()

        def worker() -> None:
            chrome = hac.DedicatedChrome()
            state["chrome"] = chrome
            try:
                set_status("Opening Grok sign-in window...")
                chrome.launch()
                ws_url = chrome.wait_ready(cancel=cancel)
            except Exception as ex:
                if cancel.is_set():
                    return
                msg = str(ex) if isinstance(ex, hac.AutoCookieError) else type(ex).__name__
                log(f"  auto cookie: could not open the sign-in window ({msg})")
                cleanup_chrome()
                set_status(f"Could not open the Grok sign-in window: {msg}\nUse Manual paste... instead.")
                return
            last_text = None
            misses = 0
            dashboard_opened = False
            dashboard_tries = 0
            auth_fail_since = None
            while not cancel.is_set():
                if not chrome.is_running():
                    misses += 1
                    if misses >= 2:
                        log("  auto cookie: dedicated Grok sign-in window was closed")
                        cleanup_chrome()
                        self.root.after(0, close_dialog)
                        return
                    time.sleep(1.0)
                    continue
                misses = 0
                text = "Waiting for you to sign in to grok.com..."
                try:
                    cookies = hac.read_grok_cookies(ws_url)
                except Exception as ex:
                    cookies = None
                    text = f"Could not read cookies from the sign-in window ({type(ex).__name__}); retrying..."
                if cookies is not None and hac.has_auth_cookies(cookies):
                    if not hac.has_billing_cookie(cookies):
                        # Signed in on grok.com, but the usage endpoints also need the dashboard
                        # session cookie (WorkosCursorSessionToken), set by /dashboard/usage.
                        if dashboard_tries < 3:
                            dashboard_tries += 1
                            try:
                                hac.open_dashboard_tab(ws_url)
                                dashboard_opened = True
                                log("  auto cookie: opened the grok.com usage dashboard in the dedicated window")
                            except Exception as ex:
                                log(f"  auto cookie: could not open the usage dashboard ({type(ex).__name__})")
                            text = "Signed in to grok.com. Opening the usage dashboard to finish the billing session..."
                        else:
                            text = ("Signed in to grok.com, but the usage dashboard session cookie has not appeared. "
                                    "Open https://grok.com/dashboard/usage in the sign-in window, or use Manual paste...")
                        if cancel.is_set():
                            return
                        if text != last_text:
                            set_status(text)
                            last_text = text
                        for _ in range(15):
                            if cancel.is_set():
                                return
                            time.sleep(0.2)
                        continue
                    header = hac.build_cookie_header(cookies)
                    set_status("Verifying cookie...")
                    try:
                        ok, why = hac.verify_cookie(header, live_headers, URL_STATUS)
                    except Exception as ex:
                        ok, why = False, f"check failed ({type(ex).__name__})"
                    if ok:
                        if cancel.is_set():
                            header = ""
                            return
                        set_status("Pushing to NAS collector...")
                        try:
                            pushed, msg = collector_push_cookie(header)
                        except Exception as ex:
                            pushed, msg = False, f"push failed ({type(ex).__name__})"
                        if pushed:
                            try:
                                save_cookie(header.strip())
                            except Exception as ex:
                                log(f"  auto cookie: local cookie save failed ({type(ex).__name__})")
                            header = ""
                            log("  auto cookie: verified grok.com cookie pushed to the NAS collector")
                            set_status("Cookie updated. Closing the sign-in window...")
                            cleanup_chrome()
                            self.root.after(0, finish_success)
                            return
                        header = ""
                        text = "Push to NAS failed: " + msg + "  (retrying; or use Manual paste...)"
                        log("  auto cookie: push to NAS failed")
                        time.sleep(4.0)
                    else:
                        header = ""
                        if why.startswith("not signed in"):
                            if auth_fail_since is None:
                                auth_fail_since = time.time()
                            waited = int(time.time() - auth_fail_since)
                            text = (f"Signed in to grok.com, waiting for grok.com to accept the usage session... "
                                    f"{why}, {waited} s. If this continues, use Manual paste...")
                        else:
                            text = f"Checking sign-in... {why}"
                if cancel.is_set():
                    return
                if text != last_text:
                    set_status(text)
                    last_text = text
                for _ in range(9):
                    if cancel.is_set():
                        return
                    time.sleep(0.2)

        ttk.Button(btns, text="Cancel", command=do_cancel).pack(side="right")
        ttk.Button(btns, text="Manual paste...", command=open_manual).pack(side="right", padx=(0, 8))
        win.protocol("WM_DELETE_WINDOW", do_cancel)
        threading.Thread(target=worker, daemon=True, name="grok-usage-auto-cookie").start()

    def on_update_nas_cookie_manual(self, on_success=None) -> None:
        """Masked paste box; the cookie is pushed over SSH and never logged."""
        win = self.tk.Toplevel(self.root)
        win.title("Update collector cookie")
        win.configure(bg=BG)
        win.transient(self.root)
        ttk.Label(
            win,
            text=("Paste a fresh grok.com Cookie header. It is sent to the collector host over SSH\n"
                  "and stored in a root-only file. It is never logged or printed."),
            style="TLabel",
            justify="left",
        ).pack(anchor="w", padx=16, pady=(16, 8))
        var = self.tk.StringVar()
        entry = ttk.Entry(win, textvariable=var, show="*", width=72)
        entry.pack(fill="x", padx=16)
        entry.focus_set()
        also_local = self.tk.BooleanVar(value=True)
        ttk.Checkbutton(
            win, text="Also save this cookie on this PC (this user only)",
            variable=also_local,
        ).pack(anchor="w", padx=16, pady=(8, 0))
        status = ttk.Label(win, style="Dim.TLabel", text="")
        status.pack(anchor="w", padx=16, pady=(8, 0))
        btns = ttk.Frame(win)
        btns.pack(fill="x", padx=16, pady=16)

        def close():
            var.set("")
            try:
                win.destroy()
            except Exception:
                pass

        def push():
            cookie = var.get()
            if not (cookie or "").strip():
                status.configure(text="Paste a cookie first.")
                return
            status.configure(text="Pushing to the collector host…")
            win.update_idletasks()
            ok, msg = collector_push_cookie(cookie)
            if also_local.get() and ok:
                try:
                    save_cookie(cookie.strip())
                except Exception as ex:
                    log(f"  local cookie save failed: {type(ex).__name__}")
            # Clear the paste box whether or not the push worked.
            var.set("")
            entry.delete(0, "end")
            status.configure(text=msg)
            if ok:
                self.status.configure(text=msg)
                self._cookie_pushed_epoch = time.time()
                self._update_cookie_alert()
                self.root.after(800, close)
                if on_success is not None:
                    try:
                        on_success()
                    except Exception:
                        pass

        ttk.Button(btns, text="Push to NAS", command=push).pack(side="right")
        ttk.Button(btns, text="Cancel", command=close).pack(side="right", padx=(0, 8))
        win.protocol("WM_DELETE_WINDOW", close)

    def on_paste_cookie(self) -> None:
        self.prompt_cookie(force=True)

    def prompt_cookie(self, force: bool = False) -> bool:
        if NO_PROMPT and not force:
            return False
        tk = self.tk
        dlg = tk.Toplevel(self.root)
        dlg.title("Paste grok.com cookie")
        dlg.configure(bg=BG)
        dlg.transient(self.root)
        dlg.grab_set()
        tk.Label(
            dlg, bg=BG, fg=FG, justify="left", wraplength=560,
            text=(
                "One-time setup: Grok Usage reads your usage from grok.com using "
                "your own browser sign-in cookie.\n\n"
                "1. Open grok.com in your browser and make sure you are signed in.\n"
                "2. Press F12 to open developer tools, then click the Network tab.\n"
                "3. Reload the page (F5) and click any request to grok.com.\n"
                "4. Under Request Headers, find the line starting with \"cookie:\" "
                "and copy the whole value after it.\n"
                "5. Paste it below and click Save and refresh.\n\n"
                "It is saved encrypted for this user only, sent only to grok.com, "
                "and never printed or written to a log. Never paste it into a chat."
            ),
        ).pack(padx=16, pady=(16, 8), anchor="w")
        text = tk.Text(dlg, width=72, height=6, bg=BG_PANEL, fg=FG, insertbackground=FG, wrap="word")
        text.pack(padx=16, pady=4, fill="both", expand=True)
        text.focus_set()
        result = {"saved": False}

        def save():
            value = text.get("1.0", "end").strip()
            text.delete("1.0", "end")
            if not value:
                dlg.destroy()
                return
            try:
                save_cookie(value)
            except Exception as ex:
                log(f"Could not save the session: {type(ex).__name__}")
                dlg.destroy()
                return
            value = None
            result["saved"] = True
            log("Session saved (encrypted, this Windows user only).")
            dlg.destroy()
            self.on_refresh()

        def cancel():
            text.delete("1.0", "end")
            dlg.destroy()

        btns = tk.Frame(dlg, bg=BG)
        btns.pack(pady=12)
        tk.Button(btns, text="Save and refresh", command=save, bg=BG_PANEL, fg=FG).pack(side="left", padx=6)
        tk.Button(btns, text="Cancel", command=cancel, bg=BG_PANEL, fg=FG).pack(side="left", padx=6)
        dlg.protocol("WM_DELETE_WINDOW", cancel)
        self.root.wait_window(dlg)
        return result["saved"]

    def _continue_test_refreshes(self) -> None:
        target = int(getattr(self.args, "test_refreshes", 0) or 0)
        if target <= 0:
            return
        # First populate counts as load 0; then run `target` refreshes.
        done = self._refresh_count - 1
        if done >= target:
            log(f"Test refreshes finished: {done} of {target} succeeded without a crash.")
            self.root.after(300, self._on_close)
            return
        log(f"Test refresh {done + 1} of {target}…")
        self._start_fetch(write_files=False, notify=False)

    def run(self, screenshot: str | None = None) -> int:
        # Screenshot is taken after the first load finishes drawing, not on a timer
        # at startup (the first fetch takes longer than 700ms).
        self.root.mainloop()
        return 0

    def _do_screenshot(self, path: str) -> None:
        ok = capture_tk_window(self.root, Path(path))
        log(f"Window screenshot: {'saved' if ok else 'failed'} ({path if ok else 'not written'})")
        self.root.after(200, self._on_close)


def _icon_dirs() -> list[Path]:
    dirs: list[Path] = []
    if PROGRAM_FILES_ICON_DIR and str(PROGRAM_FILES_ICON_DIR):
        dirs.append(Path(PROGRAM_FILES_ICON_DIR))
    bundle = getattr(sys, "_MEIPASS", None)
    if bundle:
        dirs.append(Path(bundle))
    dirs.append(SCRIPT_DIR)
    return dirs


def find_app_icon() -> Path | None:
    """Optional configured icon_dir first, then the script folder."""
    for folder in _icon_dirs():
        candidate = folder / ICON_NAME
        if candidate.is_file():
            return candidate
    return None


def find_app_icon_png() -> Path | None:
    """A PNG of the icon for Tk iconphoto (large sizes). Same search order as the .ico."""
    for folder in _icon_dirs():
        for name in ("grok-usage-icon.png", "grok-usage.png"):
            candidate = folder / name
            if candidate.is_file():
                return candidate
    return None


def _photo_from_image(root, image):
    from PIL import ImageTk
    if image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGBA")
    return ImageTk.PhotoImage(image, master=root)


def _load_icon_photo(root, ico: Path | None):
    """Load a PhotoImage for iconphoto: prefer a PNG, else the largest size in the .ico."""
    png = find_app_icon_png()
    if png is not None:
        try:
            return tk.PhotoImage(file=str(png), master=root)
        except Exception:
            pass
        try:
            from PIL import Image
            return _photo_from_image(root, Image.open(png))
        except Exception:
            pass
    if ico is not None and ico.is_file():
        try:
            from PIL import Image
            im = Image.open(ico)
            frames = []
            try:
                i = 0
                while True:
                    im.seek(i)
                    frames.append(im.copy())
                    i += 1
            except EOFError:
                pass
            best = max(frames, key=lambda fr: fr.size[0] * fr.size[1]) if frames else im
            return _photo_from_image(root, best)
        except Exception:
            return None
    return None


def apply_window_icons(root) -> None:
    """Set the window and taskbar icon from grok-usage.ico, plus a PNG for large sizes."""
    ico = find_app_icon()
    if ico is not None:
        try:
            root.iconbitmap(default=str(ico))
        except Exception:
            try:
                root.iconbitmap(str(ico))
            except Exception:
                pass
    try:
        photo = _load_icon_photo(root, ico)
        if photo is not None:
            root._icon_photo = photo  # keep a reference so Tk does not drop it
            root.iconphoto(True, photo)
    except Exception:
        pass


def set_shortcut_app_user_model_id(path: Path, app_id: str = APP_USER_MODEL_ID) -> bool:
    """Write System.AppUserModel.ID onto a .lnk so pinning matches the window."""
    if os.name != "nt":
        return False
    dest = Path(path)
    if not dest.is_file():
        return False
    helper = Path(__file__).resolve().parent / "Set-LnkAppUserModelId.ps1"
    if not helper.is_file():
        log("(AppUserModelID on shortcut: Set-LnkAppUserModelId.ps1 is missing)")
        return False
    try:
        r = subprocess.run(
            [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(helper),
                "-Path", str(dest),
                "-AppId", app_id,
            ],
            timeout=30,
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if r.returncode != 0:
            err = (r.stderr or r.stdout or "").strip().replace("\n", " ")[:200]
            log("(AppUserModelID on shortcut: " + (err or ("exit " + str(r.returncode))) + ")")
            return False
        return True
    except Exception as ex:
        log("(AppUserModelID on shortcut: " + type(ex).__name__ + ")")
        return False



def ensure_start_menu_shortcut() -> str | None:
    if os.name != "nt":
        return None
    script = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else Path(os.path.abspath(__file__))
    folder = script.parent
    vbs = folder / "Run-GrokUsage.vbs"
    pythonw = Path(sys.executable)
    if pythonw.name.lower() == "python.exe":
        candidate = pythonw.with_name("pythonw.exe")
        if candidate.exists():
            pythonw = candidate
    icon = find_app_icon()
    name = "Grok Usage.lnk"
    all_users = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs" / name
    per_user = Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs" / name
    # Prefer an all-users shortcut if this process can write it; otherwise per-user.
    # If that shortcut already exists, do not also create a per-user duplicate.
    targets = [all_users]
    if not all_users.exists():
        targets.append(per_user)
    elif _shortcut_writable(all_users):
        targets = [all_users]
    else:
        # Exists but this process cannot update it (needs elevation). Leave it.
        targets = []

    def write_lnk(dest: Path) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        ico = str(icon).replace("'", "''") if icon else ""
        if getattr(sys, "frozen", False):
            target = str(script)
            args = ""
        elif vbs.exists():
            target = r"C:\Windows\System32\wscript.exe"
            args = f'\"{vbs}\"'
        else:
            target = str(pythonw)
            args = f'\"{script}\"'
        wd = str(folder).replace("'", "''")
        target = target.replace("'", "''")
        dest_s = str(dest).replace("'", "''")
        ps = (
            f"$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{dest_s}');"
            f"$s.TargetPath='{target}';"
            f"$s.Arguments='{args}';"
            f"$s.WorkingDirectory='{wd}';"
            f"$s.WindowStyle=1;"
            f"$s.Description='Grok usage dashboard';"
        )
        if ico:
            ps += f"$s.IconLocation='{ico},0';"
        ps += "$s.Save()"
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            timeout=30,
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if not (dest.exists() and r.returncode == 0):
            return False
        # WScript.Shell Save() does not write AppUserModelID and can clear it.
        set_shortcut_app_user_model_id(dest, APP_USER_MODEL_ID)
        return True

    last_err = None
    for dest in targets:
        if not dest.parent:
            continue
        try:
            if write_lnk(dest):
                return str(dest)
        except Exception as ex:
            last_err = type(ex).__name__
            continue
    if all_users.exists():
        return str(all_users)
    if per_user.exists():
        return str(per_user)
    if last_err:
        log(f"(Could not create Start menu shortcut: {last_err})")
    return None


def _shortcut_writable(path: Path) -> bool:
    try:
        return os.access(path, os.W_OK)
    except Exception:
        return False


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Local Grok usage dashboard (read-only). The window SHOWS.")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--csv", help="Use this export CSV instead of the newest one found (fallback only).")
    ap.add_argument("--no-api", action="store_true")
    ap.add_argument("--no-live", action="store_true")
    ap.add_argument("--setup-live", action="store_true", help="Forget the saved session and ask again.")
    ap.add_argument("--no-prompt", action="store_true", help="Never ask for a key or cookie (for unattended runs).")
    ap.add_argument("--no-gui", action="store_true", help="Write files only; do not open the desktop window.")
    ap.add_argument("--no-open", action="store_true", help="Ignored; the browser is no longer opened automatically.")
    ap.add_argument("--open", action="store_true", help="Also open dashboard.html in the default browser.")
    ap.add_argument("--screenshot", help="After drawing the window, save a PNG of it and exit.")
    ap.add_argument("--test-refreshes", type=int, default=0, metavar="N",
                    help="After the first load, click Refresh N times and exit (for crash testing).")
    ap.add_argument("--force-fetch", action="store_true",
                    help="Do not use the collector snapshot; fetch from grok.com (incremental).")
    ap.add_argument("--config", help="App config JSON (paths, team id, notify hook, collector SSH). Overrides GROK_USAGE_CONFIG.")
    ap.add_argument("--settings-file", help="Use this settings JSON instead of the per-user settings.json.")
    ap.add_argument("--test-collector-font", action="store_true",
                    help="Hidden check that the collector text uses the same font as its buttons, then exit.")
    ap.add_argument("--test-autorefresh", action="store_true",
                    help="No-window check of the auto-refresh rules and snapshot signature, then exit.")
    ap.add_argument("--test-window-settings", action="store_true",
                    help="Hidden window size save/restore self-test, then exit. Use with --settings-file.")
    ap.add_argument("--test-week-history", metavar="OUT_DIR",
                    help="No-window check of past-week views against a usage store; write chart PNGs to OUT_DIR and exit.")
    ap.add_argument("--test-cost-history", metavar="OUT_DIR",
                    help="No-window check of the full-history $ per 1M chart on made-up data (and on --store when given); writes the PNG to OUT_DIR, then exit.")
    ap.add_argument("--test-cost-week", metavar="OUT_DIR",
                    help="No-window check of the one-week $ per 1M chart on made-up data (and on --store when given); writes PNGs to OUT_DIR, then exit.")
    ap.add_argument("--test-week-switch", action="store_true",
                    help="Hidden Tk check that the one-week cost chart follows the week selector, using --store and --settings-file, then exit.")
    ap.add_argument("--test-current-rate", action="store_true",
                    help="No-window check of the 15-minute current rate on made-up data (and on --store when given), then exit.")
    ap.add_argument("--store", help="SQLite usage store for --test-week-history (a copy is used; the file is not modified).")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    global NO_PROMPT, SETTINGS_FILE
    NO_PROMPT = args.no_prompt
    if getattr(args, "config", None):
        apply_app_config(Path(args.config))
    if args.settings_file:
        SETTINGS_FILE = Path(args.settings_file)
    if getattr(args, "test_collector_font", False):
        try:
            ok, detail = self_test_collector_font()
        except Exception as ex:
            ok, detail = False, f"{type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
        log("Collector font self-test: " + detail)
        return 0 if ok else 1
    if getattr(args, "test_autorefresh", False):
        try:
            ok, detail = self_test_autorefresh()
        except Exception as ex:
            ok, detail = False, f"{type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
        log("Auto-refresh self-test: " + detail)
        return 0 if ok else 1
    if args.test_window_settings:
        if not args.settings_file:
            log("error: --test-window-settings requires --settings-file")
            return 1
        if SETTINGS_FILE.resolve() == _default_settings_path().resolve():
            log("error: --test-window-settings must not use the real settings path")
            return 1
        try:
            ok, detail = self_test_live_window(SETTINGS_FILE)
            log("Window size self-test: " + detail)
            return 0 if ok else 1
        except Exception as ex:
            log(f"Window size self-test failed: {type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}")
            return 1
    if getattr(args, "test_cost_history", None):
        try:
            ok, detail = self_test_cost_history(Path(args.store) if args.store else None, Path(args.test_cost_history))
        except Exception as ex:
            ok, detail = False, f"{type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
        log("Cost history self-test: " + detail)
        return 0 if ok else 1
    if getattr(args, "test_week_switch", False):
        try:
            ok, detail = self_test_week_switch(Path(args.store)) if args.store else (False, "--store is required")
        except Exception as ex:
            crash_log("week switch self-test", ex)
            ok, detail = False, f"{type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
        log("Week switch self-test: " + detail)
        return 0 if ok else 1
    if getattr(args, "test_cost_week", None):
        try:
            ok, detail = self_test_cost_week(Path(args.store) if args.store else None, Path(args.test_cost_week))
        except Exception as ex:
            ok, detail = False, f"{type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
        log("Cost week self-test: " + detail)
        return 0 if ok else 1
    if getattr(args, "test_current_rate", False):
        try:
            ok, detail = self_test_current_rate(Path(args.store) if args.store else None)
        except Exception as ex:
            ok, detail = False, f"{type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
        log("Current rate self-test: " + detail)
        return 0 if ok else 1
    if getattr(args, "test_week_history", None):
        store = Path(args.store) if args.store else None
        if store is None:
            log("error: --test-week-history requires --store (path to a usage.sqlite copy)")
            return 1
        try:
            ok, detail = self_test_week_history(store, Path(args.test_week_history))
        except Exception as ex:
            ok, detail = False, f"{type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
        log("Week history self-test: " + detail)
        return 0 if ok else 1
    if args.setup_live:
        cfg = load_config()
        cfg.pop("live_skip", None)
        save_config(cfg)
        delete_cookie()
        log("Live setup reset; you'll be asked for the session.")

    try:
        shortcut = ensure_start_menu_shortcut()
        if shortcut:
            log(f"Start menu shortcut: {shortcut}")
    except Exception as ex:
        log(f"(Start menu shortcut: {type(ex).__name__})")

    if args.no_gui and not args.screenshot:
        try:
            ok_s, detail = self_test_ui_settings()
            log("UI settings self-test: " + detail)
            if not ok_s:
                log("  UI settings self-test FAILED")
        except Exception as ex:
            log(f"UI settings self-test failed: {type(ex).__name__}")
        try:
            ctx = collect(args, write_files=True)
        except Exception as ex:
            msg = f"error: {type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}"
            crash_log(msg, ex)
            log(msg)
            notify_done(False, msg)
            return 1
        notify_done(bool(ctx.get("ok")), ctx.get("message") or "done")
        if args.open:
            try:
                import webbrowser
                webbrowser.open((OUT_DIR / "dashboard.html").as_uri())
            except Exception:
                pass
        return 0 if ctx.get("ok") else 1

    # Open the window first so startup can show a status line. Fetch runs on a
    # worker thread; charts are drawn on the UI thread when the data arrives.
    try:
        app = UsageApp(args, ctx=None)
        first_run = not COOKIE_FILE.exists() and not (NAS_SNAPSHOT and str(NAS_SNAPSHOT))
        if (args.setup_live or first_run) and not COOKIE_FILE.exists() and not NO_PROMPT:
            app.prompt_cookie(force=True)
        return app.run(screenshot=args.screenshot)
    except Exception as ex:
        crash_log(f"Could not open the desktop window: {type(ex).__name__}", ex)
        log(f"Could not open the desktop window ({type(ex).__name__}: {sanitize_log_text(str(ex)[:150])}). Files are in {OUT_DIR}.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
