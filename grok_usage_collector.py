#!/usr/bin/env python3
"""Grok Usage collector — incremental fetch into a local SQLite store.

Fetches new grok.com usage (usage-status, query-daily-usage, query-billing-items)
and, optionally, xAI Management API usage into a SQLite database. After a
successful run it can publish an atomic snapshot of that database plus a
status JSON file, so a dashboard can read them without locking the live DB
or talking to the network.

This script is portable: Python 3.9+ with the stdlib and ``requests``.
It contains no Windows-only, TrueNAS-only, or GUI code. Schedule it
however you like (cron, Task Scheduler, a systemd timer). Pass every
path and secret through a config file and/or environment variables —
never commit secrets, and this script never prints or logs them.

Typical cron line (every 5 minutes)::

    */5 * * * *  python3 /path/to/grok_usage_collector.py --once --config /path/to/collector.env

Config file format is ``KEY=value`` lines (``#`` comments, optional quotes).
Environment variables of the same names override the file. Recognized keys:

    GROK_COOKIE                 grok.com Cookie header (required for grok.com)
    XAI_MANAGEMENT_KEY          optional Management API bearer token
    GROK_USAGE_TEAM_ID          team id for the Management API (required if the key is set)
    GROK_USAGE_DB               live SQLite path (WAL). Required.
    GROK_USAGE_SNAPSHOT         optional snapshot path, replaced atomically after success
    GROK_USAGE_STATUS           optional collector-status.json path (no secrets)
    GROK_USAGE_ALERT            optional alert JSON path (no secrets)
    GROK_USAGE_LOG              optional log file (in addition to stderr)
    GROK_USAGE_LOCK             optional lock file so overlapping runs exit cleanly
    GROK_USAGE_TZ               IANA timezone for local timestamps in status JSON
                                (default America/New_York)
    GROK_USAGE_DAYS             initial backfill window and daily/API window (default 30)
    GROK_USAGE_OVERLAP_MINUTES  refetch overlap on incremental runs (default 5)
    GROK_USAGE_FAIL_THRESHOLD   consecutive failures before an alert (default 3)
    GROK_USAGE_ALERT_COOLDOWN_SEC  minimum seconds between alerts (default 3600)

The script is silent on success (log file only). It does not send email,
toasts, or chat notifications — write GROK_USAGE_ALERT and let a wrapper
or the desktop app notify humans. Alerts are emitted when the cookie is
rejected (HTTP 401/403) or when GROK_USAGE_FAIL_THRESHOLD runs fail in a
row, and are throttled to at most once per cooldown period.

CLI::

    --once              fetch incrementally, then publish snapshot/status
    --status            print the last status JSON (paths only, no secrets)
    --update-cookie     read a new Cookie header from stdin and write it
                        into the config file; never prints the value
    --update-key        same, for XAI_MANAGEMENT_KEY
    --seed PATH         copy an existing usage.sqlite into GROK_USAGE_DB
                        when the live DB does not yet exist
    --config PATH       config file (or set GROK_USAGE_CONFIG)
    --full-backfill     refetch the whole GROK_USAGE_DAYS window (rare)

Cookie and key values are never written to the log, stdout, or status/alert
files. HTTP error bodies are reduced to a short reason string.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
import traceback
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

try:
    import requests
except ImportError as exc:  # pragma: no cover
    sys.stderr.write("grok_usage_collector requires the 'requests' package\n")
    raise SystemExit(2) from exc


VERSION = "1.0"
URL_STATUS = "https://grok.com/dashboard/api/dashboard/v2/usage-status"
URL_DAILY = "https://grok.com/dashboard/api/dashboard/v2/query-daily-usage"
URL_EVENTS = "https://grok.com/dashboard/api/dashboard/v2/query-billing-items"
URL_MGMT = "https://management-api.x.ai"
PAGE_SIZE = 500
MAX_PAGES = 200
USER_AGENT = "grok-usage-collector/1.0"
RETRY_DELAYS = (2, 5, 15, 30)

# Secret-bearing config keys — never logged or written to status/alert files.
SECRET_KEYS = ("GROK_COOKIE", "XAI_MANAGEMENT_KEY")

# CSV / JSON usage-unit names collapsed onto one stored column name.
UNIT_ALIASES = {
    "prompt-text-tokens": "prompt",
    "prompt text tokens": "prompt",
    "cached-prompt-text-tokens": "cached_prompt",
    "cached prompt text tokens": "cached_prompt",
    "completion-text-tokens": "completion",
    "completion text tokens": "completion",
    "reasoning-text-tokens": "reasoning",
    "reasoning text tokens": "reasoning",
    "cache-write-text-tokens": "cache_write",
    "cache write text tokens": "cache_write",
}
API_PRODUCT_MAP = {"api": "grok-api"}
API_TOKEN_TYPES = {
    "Prompt text tokens",
    "Cached prompt text tokens",
    "Completion text tokens",
    "Reasoning text tokens",
}

# Config keys whose values are treated as filesystem paths (expanded).
PATH_KEYS = (
    "GROK_USAGE_DB",
    "GROK_USAGE_SNAPSHOT",
    "GROK_USAGE_STATUS",
    "GROK_USAGE_ALERT",
    "GROK_USAGE_LOG",
    "GROK_USAGE_LOCK",
    "GROK_USAGE_CONFIG",
)


# --------------------------------------------------------------------- logging

def _looks_secret(text: str) -> bool:
    low = text.lower()
    if "cookie:" in low or "authorization:" in low or "bearer " in low:
        return True
    return False


def log(cfg: dict | None, msg: str) -> None:
    """Write a line to stderr and, if configured, the log file. Never logs secrets."""
    if _looks_secret(msg):
        msg = "[redacted line that looked like it contained a secret]"
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} {msg}"
    try:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    except Exception:
        pass
    path = (cfg or {}).get("GROK_USAGE_LOG")
    if not path:
        return
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


# --------------------------------------------------------------------- config

def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def load_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=value lines. Values may be quoted. Comments start with #."""
    out: dict[str, str] = {}
    if not path.exists():
        raise FileNotFoundError(f"config file not found: {path}")
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key:
            out[key] = _strip_quotes(val)
    return out


def load_config(config_path: Path | None) -> dict[str, Any]:
    """File first, then environment (env wins). Expands path values. Strips secrets from copies used for logging."""
    data: dict[str, str] = {}
    cfg_file = config_path
    if cfg_file is None and os.environ.get("GROK_USAGE_CONFIG"):
        cfg_file = Path(os.environ["GROK_USAGE_CONFIG"]).expanduser()
    if cfg_file is not None:
        data.update(load_env_file(Path(cfg_file).expanduser()))
        data["GROK_USAGE_CONFIG"] = str(Path(cfg_file).expanduser())
    for key in (
        "GROK_COOKIE",
        "XAI_MANAGEMENT_KEY",
        "GROK_USAGE_TEAM_ID",
        "GROK_USAGE_TZ",
        "GROK_USAGE_DAYS",
        "GROK_USAGE_OVERLAP_MINUTES",
        "GROK_USAGE_FAIL_THRESHOLD",
        "GROK_USAGE_ALERT_COOLDOWN_SEC",
        *PATH_KEYS,
    ):
        if key in os.environ and os.environ[key] != "":
            data[key] = os.environ[key]
    # Defaults
    data.setdefault("GROK_USAGE_TZ", "America/New_York")
    data.setdefault("GROK_USAGE_DAYS", "30")
    data.setdefault("GROK_USAGE_OVERLAP_MINUTES", "5")
    data.setdefault("GROK_USAGE_FAIL_THRESHOLD", "3")
    data.setdefault("GROK_USAGE_ALERT_COOLDOWN_SEC", "3600")
    for key in PATH_KEYS:
        if data.get(key):
            data[key] = str(Path(data[key]).expanduser())
    return data


def require_db(cfg: dict) -> Path:
    raw = cfg.get("GROK_USAGE_DB")
    if not raw:
        raise SystemExit("GROK_USAGE_DB is not set (config file or environment)")
    return Path(raw)


def tzinfo_of(cfg: dict) -> ZoneInfo:
    try:
        return ZoneInfo(cfg.get("GROK_USAGE_TZ") or "America/New_York")
    except Exception:
        return ZoneInfo("America/New_York")


def _int(cfg: dict, key: str, default: int) -> int:
    try:
        return int(cfg.get(key, default))
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------- secret file updates (stdin only)

def _rewrite_config_key(config_path: Path, key: str, value: str) -> None:
    """Replace or append KEY=value in the config file. Never prints the value."""
    if not config_path.exists():
        raise SystemExit(f"config file not found: {config_path}")
    original = config_path.read_text(encoding="utf-8")
    lines = original.splitlines(keepends=True)
    wrote = False
    new_lines: list[str] = []
    prefix = key + "="
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("#") or not stripped.startswith(prefix):
            new_lines.append(line)
            continue
        nl = "\n" if line.endswith("\n") else ""
        new_lines.append(f"{key}={value}{nl}")
        wrote = True
    if not wrote:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] += "\n"
        new_lines.append(f"{key}={value}\n")
    text = "".join(new_lines)
    tmp = config_path.with_name(config_path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(config_path)
    try:
        os.chmod(config_path, 0o600)
    except OSError:
        pass


def update_secret_from_stdin(cfg: dict, key: str) -> int:
    config_path = cfg.get("GROK_USAGE_CONFIG")
    if not config_path:
        log(cfg, f"cannot persist {key}: no --config / GROK_USAGE_CONFIG file")
        return 1
    raw = sys.stdin.read()
    # A Cookie header may be one long line; trim surrounding whitespace only.
    value = raw.strip()
    if not value:
        log(cfg, f"{key} update failed: stdin was empty")
        return 1
    _rewrite_config_key(Path(config_path), key, value)
    log(cfg, f"{key} updated ({len(value)} characters written to config file)")
    return 0


# --------------------------------------------------------------------- lock (stdlib, Unix + Windows)

def acquire_lock(path: Path):
    """Non-blocking exclusive lock. Returns an open file object, or None if busy."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = open(path, "a+", encoding="utf-8")
    try:
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    except (OSError, Exception):
        fh.close()
        return None
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
    except OSError:
        pass
    return fh


def release_lock(fh) -> None:
    if fh is None:
        return
    try:
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except ImportError:
            import msvcrt
            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        fh.close()
    except Exception:
        pass


# --------------------------------------------------------------------- time / parse helpers

def parse_ts(value) -> datetime | None:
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


def iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_number(v) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def format_local(dt: datetime, cfg: dict) -> str:
    tz = tzinfo_of(cfg)
    local = dt.astimezone(tz)
    # Example: Sunday, Nov 29, 2026, 10:50 AM ET
    tz_label = "ET" if str(tz) == "America/New_York" else str(tz)
    return local.strftime("%A, %b %-d, %Y, %-I:%M %p ").replace(",", ",", 1) + tz_label


def format_local_safe(dt: datetime, cfg: dict) -> str:
    """strftime %-d / %-I are POSIX-only; fall back if they are not supported."""
    tz = tzinfo_of(cfg)
    local = dt.astimezone(tz)
    tz_label = "ET" if str(tz) == "America/New_York" else local.tzname() or str(tz)
    day = str(local.day)
    hour = local.strftime("%I").lstrip("0") or "12"
    return f"{local.strftime('%A, %b')} {day}, {local.year}, {hour}:{local.strftime('%M %p')} {tz_label}"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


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


def looks_like_challenge(text: str, content_type: str) -> bool:
    low = (text or "")[:400].lower()
    ctype = (content_type or "").lower()
    if "just a moment" in low or "cf-browser" in low or "cf-chl" in low:
        return True
    if "text/html" in ctype and "<html" in low:
        return True
    return False


# --------------------------------------------------------------------- HTTP

def live_headers(cookie: str) -> dict[str, str]:
    # POST query-daily-usage requires Origin, otherwise grok.com returns 403.
    return {
        "Cookie": cookie,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "Origin": "https://grok.com",
        "Referer": "https://grok.com/dashboard/usage",
    }


def classify_live_http(status: int, text: str, content_type: str) -> tuple[str, str]:
    """Return (kind, message). kind is expired|blocked|retry|error. Never includes secrets."""
    reason = short_error_reason(text)
    if looks_like_challenge(text, content_type):
        return "blocked", "grok.com returned a block or challenge page (Cloudflare)"
    if status in (401, 403):
        extra = f" ({reason})" if reason else f" (HTTP {status})"
        if reason and "origin" in reason.lower():
            return "blocked", f"grok.com refused the request{extra}"
        return "expired", f"cookie expired or was refused{extra}"
    if status == 429 or status >= 500:
        extra = f" ({reason})" if reason else f" (HTTP {status})"
        return "retry", f"temporary error{extra}"
    return "error", f"grok.com request failed (HTTP {status}" + (f": {reason}" if reason else "") + ")"


def request_with_retry(
    sess: requests.Session,
    method: str,
    url: str,
    *,
    headers: dict,
    timeout: int = 60,
    retries: bool = True,
    **kwargs,
) -> tuple[Any, str, str | None]:
    """Return (payload, message, kind). kind is None on success."""
    delays: Iterable[int] = (0,) + (RETRY_DELAYS if retries else ())
    last_msg, last_kind = "request failed", "error"
    for delay in delays:
        if delay:
            time.sleep(delay)
        try:
            r = sess.request(method, url, headers=headers, timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            last_msg, last_kind = f"network error ({type(exc).__name__})", "retry"
            continue
        if r.status_code == 200:
            try:
                payload = r.json()
            except ValueError:
                kind, msg = classify_live_http(r.status_code, r.text, r.headers.get("content-type", ""))
                if kind != "blocked":
                    kind, msg = "blocked", f"{url.rsplit('/', 1)[-1]} did not return JSON"
                return None, msg, kind
            if not isinstance(payload, (dict, list)):
                return None, f"unexpected JSON type {type(payload).__name__}", "error"
            return payload, "ok", None
        kind, msg = classify_live_http(r.status_code, r.text, r.headers.get("content-type", ""))
        last_msg, last_kind = msg, kind
        if kind == "retry":
            continue
        return None, msg, kind
    return None, last_msg, last_kind


# --------------------------------------------------------------------- SQLite (schema matches the Grok Usage dashboard)

SCHEMA = """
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


def open_store(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    if "model" not in cols:
        conn.execute("ALTER TABLE events ADD COLUMN model TEXT")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_events_model ON events(model, event_epoch)")
    for col in (
        "prompt_tokens",
        "cached_prompt_tokens",
        "completion_tokens",
        "reasoning_tokens",
        "cache_write_tokens",
    ):
        if col not in cols:
            conn.execute(f"ALTER TABLE events ADD COLUMN {col} REAL")
    conn.commit()
    return conn


def meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))


def newest_event_time(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT MAX(event_time) FROM events").fetchone()
    return parse_ts(row[0]) if row and row[0] else None


def event_costs(item: dict) -> tuple[float, float | None, str]:
    pricing = item.get("pricing") if isinstance(item.get("pricing"), dict) else {}
    included = None
    for field in ("included", "includedCost", "included_cost", "includedDollars"):
        included = parse_number(pricing.get(field))
        if included is not None:
            break
    contracted = parse_number(
        pricing.get("contracted") if "contracted" in pricing else pricing.get("contractedCost")
    )
    if contracted is None:
        contracted = 0.0
    if included is not None and included > 0:
        return contracted, included, "pricing.included"
    return contracted, included, "pricing.contracted"


def event_token_parts(item: dict) -> dict | None:
    usage = item.get("usage") if isinstance(item.get("usage"), dict) else None
    if not usage:
        return None
    parts = {"prompt": 0.0, "cached_prompt": 0.0, "completion": 0.0, "reasoning": 0.0, "cache_write": 0.0}
    found = False
    for key, val in usage.items():
        alias = UNIT_ALIASES.get(str(key).lower())
        if not alias:
            continue
        n = parse_number(val)
        if n is None:
            continue
        parts[alias] = n
        found = True
    return parts if found else None


def event_tokens(item: dict) -> float:
    v = parse_number(item.get("totalTokens"))
    if v:
        return v
    parts = event_token_parts(item)
    if parts:
        return sum(parts.values())
    usage = item.get("usage") if isinstance(item.get("usage"), dict) else {}
    total = 0.0
    for val in usage.values():
        n = parse_number(val)
        if n:
            total += n
    return total


def event_model(item: dict) -> str:
    """Exact model string from displayExtras.model (or model / modelName). Never stores email or displayLabel."""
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
    """Insert or update events. Never stores email, principal, or cookie. Returns (new, already-stored)."""
    rows = []
    for item in items:
        if not isinstance(item, dict):
            continue
        eid = item.get("billingItemId") or item.get("id")
        ts = parse_ts(item.get("eventTime") or item.get("timestamp"))
        if not eid or ts is None:
            continue
        contracted, included, field = event_costs(item)
        parts = event_token_parts(item)
        rows.append((
            str(eid),
            ts.isoformat(),
            ts.timestamp(),
            str(item.get("product") or ""),
            str(item.get("usageType") or ""),
            str(item.get("chargeCategory") or ""),
            contracted,
            included,
            event_tokens(item),
            field,
            event_model(item),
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
    now = utc_now().isoformat()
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
    now = utc_now().isoformat()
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
            utc_now().isoformat(),
            str(live.get("resets_at") or ""),
            live.get("used_cents"),
            live.get("budget_cents"),
            live.get("pct"),
            wstart.astimezone(timezone.utc).isoformat(),
            wend.astimezone(timezone.utc).isoformat(),
            json.dumps(live.get("by_product_cents") or {}),
        ),
    )


# --------------------------------------------------------------------- parsers (grok.com + Management API)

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
            if isinstance(item, dict) and any(
                k in item for k in ("usedCents", "used_cents", "budgetCents", "budget_cents", "resetsAt", "resets_at")
            ):
                return item
    return {}


def _by_product(raw) -> dict[str, float]:
    if raw in (None, {}, []):
        return {}
    if isinstance(raw, dict):
        if _product_name(raw) and any(k in raw for k in ("usedCents", "used_cents", "cents", "value", "amount")):
            return {_product_name(raw): _cents(raw)}
        return {str(p): _cents(v) for p, v in raw.items()}
    if isinstance(raw, list):
        by: dict[str, float] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            name = _product_name(item)
            if name:
                by[name] = _cents(item)
            elif len(item) == 1:
                p, v = next(iter(item.items()))
                by[str(p)] = _cents(v)
        return by
    return {}


def parse_live(data) -> dict:
    out: dict = {"by_product_cents": {}}
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and (
                "weeklyIncludedUsage" in item
                or "weeklyIncludedUsageByProduct" in item
                or "usedCents" in item
            ):
                data = item
                break
        else:
            out["by_product_cents"] = _by_product(data)
            return out
    if not isinstance(data, dict):
        return out
    w = _weekly_block(data.get("weeklyIncludedUsage"))
    used = w.get("usedCents", w.get("used_cents"))
    budget = w.get("budgetCents", w.get("budget_cents"))
    try:
        if used is not None and budget:
            out["used_cents"], out["budget_cents"] = float(used), float(budget)
            if out["budget_cents"]:
                out["pct"] = 100.0 * out["used_cents"] / out["budget_cents"]
    except (TypeError, ValueError):
        pass
    resets = w.get("resetsAt") or w.get("resets_at")
    if resets:
        out["resets_at"] = resets
    out["by_product_cents"] = _by_product(
        data.get("weeklyIncludedUsageByProduct") or data.get("weekly_included_usage_by_product")
    )
    return out


def parse_daily_usage(data) -> tuple[dict, dict, dict, str]:
    tokens: dict = defaultdict(float)
    included: dict = defaultdict(float)
    cost: dict = defaultdict(float)
    if isinstance(data, list):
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


def weekly_window(live: dict | None, last_reset: str | None) -> tuple[datetime, datetime]:
    if live and live.get("resets_at"):
        end = datetime.fromisoformat(str(live["resets_at"]).replace("Z", "+00:00"))
        return end - timedelta(days=7), end
    now = utc_now()
    if last_reset:
        try:
            end = datetime.fromisoformat(str(last_reset).replace("Z", "+00:00"))
        except ValueError:
            end = now
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        while end <= now:
            end += timedelta(days=7)
        while end - timedelta(days=7) > now:
            end -= timedelta(days=7)
        return end - timedelta(days=7), end
    # No live reset and no saved value: last 7 days until usage-status reports it.
    return now - timedelta(days=7), now


def local_day(ts: str, tz: ZoneInfo) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(tz).strftime("%Y-%m-%d")


def api_series(data: dict):
    for s in data.get("timeSeries") or []:
        group = [str(x) for x in (s.get("group") or s.get("groupLabels") or [])]
        pts = {dp.get("timestamp"): float((dp.get("values") or [0])[0] or 0) for dp in s.get("dataPoints") or []}
        yield group, pts


def parse_api_units(units: dict, tz: ZoneInfo) -> dict:
    tokens: dict = defaultdict(float)
    for group, pts in api_series(units):
        if len(group) < 2 or group[1] not in API_TOKEN_TYPES:
            continue
        prod = API_PRODUCT_MAP.get(group[0], group[0])
        for ts, v in pts.items():
            if v:
                tokens[(local_day(ts, tz), prod)] += v
    return tokens


def parse_api_usd(usd: dict, tz: ZoneInfo) -> dict:
    cost: dict = defaultdict(float)
    for group, pts in api_series(usd):
        if not group:
            continue
        prod = API_PRODUCT_MAP.get(group[0], group[0])
        for ts, v in pts.items():
            if v:
                cost[(local_day(ts, tz), prod)] += v
    return cost


# --------------------------------------------------------------------- fetches

def ingest_billing_items(
    cfg: dict,
    conn: sqlite3.Connection,
    sess: requests.Session,
    cookie: str,
    start: datetime,
    end: datetime,
) -> tuple[int, int, int, str, str | None]:
    """Page through query-billing-items and commit each page. Returns (pages, new, seen, status, kind)."""
    pages = new = seen = 0
    cursor = None
    kind = None
    while pages < MAX_PAGES:
        params = {
            "scope": "user",
            "startTime": iso_z(start),
            "endTime": iso_z(end),
            "pageSize": PAGE_SIZE,
        }
        if cursor:
            params["cursor"] = cursor
        payload, why, kind = request_with_retry(
            sess, "GET", URL_EVENTS, headers=live_headers(cookie), timeout=60, params=params,
        )
        pages += 1
        if payload is None:
            if pages == 1:
                return pages, new, seen, why, kind
            return pages, new, seen, f"ok, then stopped ({why})", kind
        items = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            return pages, new, seen, f"unexpected JSON ({json_shape(payload)})", "error"
        try:
            n, s = upsert_events(conn, items)
            conn.commit()
        except Exception as exc:
            log(cfg, f"  page {pages} commit failed: {type(exc).__name__}")
            return pages, new, seen, f"ok, then stopped (page {pages} commit failed: {type(exc).__name__})", "error"
        new += n
        seen += s
        log(cfg, f"  Catching up: page {pages} ({new} new, {seen} already stored)")
        pag = payload.get("pagination") if isinstance(payload, dict) else {}
        has_more = bool(pag.get("hasMore")) if isinstance(pag, dict) else False
        cursor = pag.get("nextCursor") if isinstance(pag, dict) else None
        # Drop the page promptly so a long catch-up does not hold every page in memory.
        del items
        del payload
        if not has_more or not cursor:
            break
    return pages, new, seen, "ok", None


def fetch_management_api(
    cfg: dict,
    sess: requests.Session,
    key: str,
    team_id: str,
    start: date,
    end_excl: date,
) -> tuple[dict, dict, str, str | None]:
    tz = tzinfo_of(cfg)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}

    def post(values: list[str], group_by: list[str]):
        body = {"analyticsRequest": {
            "timeRange": {
                "startTime": f"{start.isoformat()} 00:00:00",
                "endTime": f"{end_excl.isoformat()} 00:00:00",
                "timezone": str(cfg.get("GROK_USAGE_TZ") or "America/New_York"),
            },
            "timeUnit": "TIME_UNIT_DAY",
            "values": [{"name": v, "aggregation": "AGGREGATION_SUM"} for v in values],
            "groupBy": group_by,
            "filters": [],
        }}
        return request_with_retry(
            sess, "POST", f"{URL_MGMT}/v1/billing/teams/{team_id}/usage",
            headers=headers, timeout=60, json=body,
        )

    units, why_u, kind_u = post(["units"], ["product", "unit_type"])
    usd, why_d, kind_d = post(["usd"], ["product"])
    if units is None and usd is None:
        return {}, {}, why_u or why_d or "management API failed", kind_u or kind_d
    tokens = parse_api_units(units, tz) if isinstance(units, dict) else {}
    cost = parse_api_usd(usd, tz) if isinstance(usd, dict) else {}
    return tokens, cost, f"ok, {start} to {end_excl - timedelta(days=1)}", None


# --------------------------------------------------------------------- snapshot, status, alerts

def atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


def publish_snapshot(cfg: dict, live_path: Path, dest: Path) -> None:
    """Copy the live DB to dest via sqlite backup, then atomically replace dest.

    The temp file is written next to dest so the final replace stays on one
    filesystem. Readers should copy the snapshot elsewhere before opening it
    if the snapshot itself may sit on a network share.
    """
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    src = sqlite3.connect(str(live_path), timeout=60)
    try:
        try:
            src.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()
    tmp.replace(dest)
    log(cfg, f"  snapshot published ({dest}, {dest.stat().st_size} bytes)")


def load_status(cfg: dict) -> dict:
    path = cfg.get("GROK_USAGE_STATUS")
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_status(cfg: dict, **fields) -> dict:
    prev = load_status(cfg)
    # Never copy unknown secret-looking keys forward.
    status = {k: v for k, v in prev.items() if k not in SECRET_KEYS and "cookie" not in k.lower() and "key" not in k.lower()}
    status.update(fields)
    status["version"] = VERSION
    path = cfg.get("GROK_USAGE_STATUS")
    if path:
        atomic_write_json(Path(path), status)
    return status


def maybe_write_alert(cfg: dict, status: dict) -> None:
    """Write a throttled alert file on cookie expiry or repeated failures. No secrets."""
    path = cfg.get("GROK_USAGE_ALERT")
    if not path:
        return
    kind = status.get("last_error_kind")
    failures = int(status.get("consecutive_failures") or 0)
    threshold = _int(cfg, "GROK_USAGE_FAIL_THRESHOLD", 3)
    cooldown = _int(cfg, "GROK_USAGE_ALERT_COOLDOWN_SEC", 3600)
    expired = kind == "expired"
    repeated = failures >= threshold and not status.get("ok")
    if not expired and not repeated:
        return
    alert_kind = "expired" if expired else "failures"
    if expired:
        message = "cookie expired - update GROK_COOKIE"
    else:
        message = f"collector failed {failures} times in a row" + (
            f": {status.get('last_error')}" if status.get("last_error") else ""
        )
    existing: dict = {}
    p = Path(path)
    if p.exists():
        try:
            existing = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
    last_epoch = existing.get("created_epoch")
    try:
        last_epoch = float(last_epoch) if last_epoch is not None else 0.0
    except (TypeError, ValueError):
        last_epoch = 0.0
    now = utc_now()
    # Throttle: same kind within the cooldown is suppressed. A new kind (e.g. expired
    # after ordinary failures) is allowed through.
    if existing.get("kind") == alert_kind and (now.timestamp() - last_epoch) < cooldown:
        return
    payload = {
        "id": now.strftime("%Y%m%dT%H%M%SZ"),
        "kind": alert_kind,
        "message": message,
        "consecutive_failures": failures,
        "created_utc": now.isoformat(),
        "created_epoch": now.timestamp(),
        "created_local": format_local_safe(now, cfg),
    }
    atomic_write_json(p, payload)
    log(cfg, f"  alert written ({alert_kind})")


# --------------------------------------------------------------------- one run

def seed_db(cfg: dict, source: Path) -> int:
    dest = require_db(cfg)
    if not source.exists():
        log(cfg, f"seed source not found: {source}")
        return 1
    if dest.exists() and dest.stat().st_size > 0:
        # Already present — do not overwrite a live database.
        log(cfg, f"live DB already exists ({dest}); seed skipped")
        return 0
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".seed-tmp")
    if tmp.exists():
        tmp.unlink()
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=60)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
    finally:
        src.close()
    tmp.replace(dest)
    log(cfg, f"seeded live DB from {source} ({dest.stat().st_size} bytes)")
    return 0


def run_once(cfg: dict, full_backfill: bool = False) -> int:
    db_path = require_db(cfg)
    cookie = (cfg.get("GROK_COOKIE") or "").strip()
    api_key = (cfg.get("XAI_MANAGEMENT_KEY") or "").strip()
    team_id = (cfg.get("GROK_USAGE_TEAM_ID") or "").strip()
    days = _int(cfg, "GROK_USAGE_DAYS", 30)
    overlap = timedelta(minutes=_int(cfg, "GROK_USAGE_OVERLAP_MINUTES", 5))
    tz = tzinfo_of(cfg)
    today = datetime.now(tz).date()
    start_day = today - timedelta(days=days - 1)
    end_excl = today + timedelta(days=1)
    now = utc_now()

    prev = load_status(cfg)
    write_status(
        cfg,
        running=True,
        ok=prev.get("ok"),
        last_attempt_utc=now.isoformat(),
        last_attempt_local=format_local_safe(now, cfg),
        last_attempt_epoch=now.timestamp(),
        pid=os.getpid(),
    )

    errors: list[tuple[str, str, str | None]] = []
    pages = new = seen = 0
    mode = "incremental"
    live: dict | None = None

    sess = requests.Session()
    conn = open_store(db_path)
    try:
        if not cookie:
            errors.append(("grok.com", "GROK_COOKIE is not set", "missing"))
        else:
            payload, why, kind = request_with_retry(
                sess, "GET", URL_STATUS, headers=live_headers(cookie),
                timeout=30, params={"scope": "user"},
            )
            if payload is None:
                errors.append(("usage-status", why, kind))
                log(cfg, f"  usage-status: {why}")
            else:
                live = parse_live(payload)
                if live.get("pct") is not None:
                    log(cfg, f"  usage-status ok: {live['pct']:.1f}% used")
                else:
                    log(cfg, "  usage-status ok (no weekly figures in JSON)")
                # Persist last known reset so a later run can still compute the window.
                if live.get("resets_at"):
                    meta_set(conn, "last_reset", str(live["resets_at"]))

            if kind != "expired":
                daily_payload, daily_why, daily_kind = request_with_retry(
                    sess, "POST", URL_DAILY, headers=live_headers(cookie), timeout=60,
                    json={
                        "scope": "user",
                        "startTime": f"{start_day.isoformat()}T00:00:00.000Z",
                        "endTime": f"{end_excl.isoformat()}T00:00:00.000Z",
                        "filters": {},
                        "groupBy": ["product"],
                        "topN": 10,
                    },
                )
                if daily_payload is None:
                    errors.append(("query-daily-usage", daily_why, daily_kind))
                    log(cfg, f"  query-daily-usage: {daily_why}")
                else:
                    tokens, included, cost, daily_st = parse_daily_usage(daily_payload)
                    upsert_daily_points(conn, tokens, included, cost)
                    conn.commit()
                    log(cfg, f"  query-daily-usage {daily_st}")

            # Billing items: incremental from the newest stored event, unless
            # the DB is empty or --full-backfill was requested. A single
            # unfillable older event must never trigger a multi-week refetch.
            newest = newest_event_time(conn)
            history_start = datetime.combine(start_day, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)
            if full_backfill or newest is None:
                ev_start = history_start
                mode = "backfill" if newest is None else "full-backfill"
            else:
                ev_start = newest - overlap
                mode = "incremental"
            if ev_start >= now:
                ev_start = now - overlap
            log(cfg, f"  query-billing-items {mode} from {iso_z(ev_start)}")
            if kind != "expired":
                pages, new, seen, ev_why, ev_kind = ingest_billing_items(
                    cfg, conn, sess, cookie, ev_start, now + timedelta(seconds=1),
                )
                log(cfg, f"  query-billing-items {ev_why}, {mode}, {pages} page(s), {new} new, {seen} already stored")
                if ev_why != "ok" and not (ev_why or "").startswith("ok"):
                    errors.append(("query-billing-items", ev_why, ev_kind))

        if api_key and team_id:
            # After the first fill, only refetch yesterday + today.
            cached_tokens, cached_cost = load_api_days(conn, start_day, today)
            fetch_start = start_day if not cached_tokens else today - timedelta(days=1)
            api_tokens, api_cost, api_why, api_kind = fetch_management_api(
                cfg, sess, api_key, team_id, fetch_start, end_excl,
            )
            if api_kind:
                errors.append(("management-api", api_why, api_kind))
                log(cfg, f"  management API: {api_why}")
            else:
                # Keep older cached days; replace the refetch window.
                for bag, fresh in ((cached_tokens, api_tokens), (cached_cost, api_cost)):
                    for k in [k for k in bag if date.fromisoformat(k[0]) >= fetch_start]:
                        bag.pop(k, None)
                    bag.update(fresh)
                upsert_api_days(conn, cached_tokens, cached_cost)
                conn.commit()
                log(cfg, f"  management API {api_why}")
        elif api_key and not team_id:
            log(cfg, "  management API skipped (GROK_USAGE_TEAM_ID is not set)")

        wstart, wend = weekly_window(live, meta_get(conn, "last_reset"))
        if live:
            save_weekly_snapshot(conn, live, wstart, wend)
            conn.commit()
        try:
            conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
    finally:
        conn.close()
        sess.close()

    finished = utc_now()
    # A cookie expiry is always a failed run. Other partial errors fail the run
    # if no live data was written, but a daily or API hiccup after a successful
    # event ingest still counts as success (with last_error recorded).
    expired = any(k == "expired" for _, _, k in errors)
    missing = any(k == "missing" for _, _, k in errors)
    hard_fail = expired or missing or (errors and pages == 0 and live is None)
    ok = not hard_fail
    last_error = errors[0][1] if errors else None
    last_kind = errors[0][2] if errors else None
    if ok:
        consecutive = 0
    else:
        consecutive = int(prev.get("consecutive_failures") or 0) + 1

    fields = {
        "running": False,
        "ok": ok,
        "pid": None,
        "mode": mode,
        "pages": pages,
        "new_events": new,
        "already_stored": seen,
        "consecutive_failures": consecutive,
        "last_error": last_error,
        "last_error_kind": last_kind,
        "last_attempt_utc": finished.isoformat(),
        "last_attempt_local": format_local_safe(finished, cfg),
        "last_attempt_epoch": finished.timestamp(),
        "message": (
            f"ok, {mode}, {pages} page(s), {new} new, {seen} already stored"
            if ok else (last_error or "collector failed")
        ),
    }
    if ok:
        fields.update(
            last_success_utc=finished.isoformat(),
            last_success_local=format_local_safe(finished, cfg),
            last_success_epoch=finished.timestamp(),
        )
        snap = cfg.get("GROK_USAGE_SNAPSHOT")
        if snap:
            try:
                publish_snapshot(cfg, db_path, Path(snap))
            except Exception as exc:
                log(cfg, f"  snapshot failed: {type(exc).__name__}")
                fields["ok"] = False
                fields["last_error"] = f"snapshot failed: {type(exc).__name__}"
                fields["last_error_kind"] = "error"
                fields["consecutive_failures"] = int(prev.get("consecutive_failures") or 0) + 1
                fields["message"] = fields["last_error"]
                ok = False
    status = write_status(cfg, **fields)
    if not ok:
        maybe_write_alert(cfg, status)
        log(cfg, f"run failed: {fields['message']}")
        return 1
    log(cfg, f"run ok: {fields['message']}")
    return 0


# --------------------------------------------------------------------- CLI

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Portable Grok usage collector (stdlib + requests). "
                    "Schedule it externally. Secrets come from --config or the environment.",
    )
    ap.add_argument("--config", help="Path to a KEY=value config file (or set GROK_USAGE_CONFIG).")
    ap.add_argument("--once", action="store_true", help="Run one incremental fetch and publish the snapshot.")
    ap.add_argument("--status", action="store_true", help="Print the last status JSON (no secrets).")
    ap.add_argument("--update-cookie", action="store_true", help="Read a new GROK_COOKIE from stdin and save it to the config file.")
    ap.add_argument("--update-key", action="store_true", help="Read a new XAI_MANAGEMENT_KEY from stdin and save it to the config file.")
    ap.add_argument("--seed", metavar="PATH", help="Copy an existing usage.sqlite into GROK_USAGE_DB if the live DB is missing.")
    ap.add_argument("--full-backfill", action="store_true", help="Refetch the whole GROK_USAGE_DAYS window instead of incremental.")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg_path = Path(args.config).expanduser() if args.config else None
    try:
        cfg = load_config(cfg_path)
    except FileNotFoundError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 2

    if args.update_cookie:
        return update_secret_from_stdin(cfg, "GROK_COOKIE")
    if args.update_key:
        return update_secret_from_stdin(cfg, "XAI_MANAGEMENT_KEY")
    if args.seed:
        return seed_db(cfg, Path(args.seed).expanduser())
    if args.status:
        status = load_status(cfg)
        if not status:
            sys.stderr.write("no status file (set GROK_USAGE_STATUS and run --once)\n")
            return 1
        json.dump(status, sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0 if status.get("ok") else 1
    if not args.once:
        sys.stderr.write("specify --once, --status, --update-cookie, --update-key, or --seed\n")
        return 2

    lock_path = Path(cfg["GROK_USAGE_LOCK"]) if cfg.get("GROK_USAGE_LOCK") else require_db(cfg).with_suffix(".lock")
    fh = acquire_lock(lock_path)
    if fh is None:
        log(cfg, "another collector run is already in progress; exiting")
        return 0
    try:
        return run_once(cfg, full_backfill=args.full_backfill)
    except Exception:
        log(cfg, "unhandled error:\n" + traceback.format_exc())
        prev = load_status(cfg)
        status = write_status(
            cfg,
            running=False,
            ok=False,
            pid=None,
            last_error="unhandled error (see collector log)",
            last_error_kind="error",
            consecutive_failures=int(prev.get("consecutive_failures") or 0) + 1,
            last_attempt_utc=utc_now().isoformat(),
            last_attempt_epoch=utc_now().timestamp(),
            last_attempt_local=format_local_safe(utc_now(), cfg),
            message="unhandled error (see collector log)",
        )
        maybe_write_alert(cfg, status)
        return 1
    finally:
        release_lock(fh)


if __name__ == "__main__":
    raise SystemExit(main())
