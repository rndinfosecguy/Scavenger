"""Small local store for aggregate dashboard counter snapshots.

Only aggregate counts and timestamps are persisted. Day boundaries are UTC
calendar days, matching the dashboard's existing daily detection activity
buckets. No paste IDs, contents, credentials, or detection values are stored.
"""

import datetime
import os
import sqlite3
import time

HISTORY_DB = "logs/dashboard_history.db"
HISTORY_DAYS = 14
MIN_SPARK_POINTS = 3
MIN_WRITE_INTERVAL = 60
SNAPSHOT_INTERVAL = 3600  # background server snapshot cadence in seconds

_SCHEMA = """
CREATE TABLE IF NOT EXISTS daily_metrics (
    day TEXT PRIMARY KEY,
    first_ts REAL NOT NULL,
    first_raw INTEGER NOT NULL,
    first_pw INTEGER NOT NULL,
    first_sec INTEGER NOT NULL,
    first_active INTEGER NOT NULL,
    first_total INTEGER NOT NULL,
    last_ts REAL NOT NULL,
    last_raw INTEGER NOT NULL,
    last_pw INTEGER NOT NULL,
    last_sec INTEGER NOT NULL,
    last_active INTEGER NOT NULL,
    last_total INTEGER NOT NULL
)
"""

_PROCESSED_OFFSETS_SCHEMA = """
CREATE TABLE IF NOT EXISTS processed_offsets (
    source TEXT PRIMARY KEY,
    offset INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
)
"""

_COLUMNS = (
    "day",
    "first_ts", "first_raw", "first_pw", "first_sec", "first_active", "first_total",
    "last_ts", "last_raw", "last_pw", "last_sec", "last_active", "last_total",
)
_SELECT_COLUMNS = ", ".join(_COLUMNS)


def ensure_processed_offsets_table(path=HISTORY_DB):
    """Create the processed offset table; return False on read-only/error."""
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = _connect(path)
        try:
            with conn:
                conn.execute(_PROCESSED_OFFSETS_SCHEMA)
        finally:
            conn.close()
        return True
    except (sqlite3.Error, OSError):
        return False


def load_processed_offsets(path=HISTORY_DB):
    """Return {source: retained-pruned processed offset}."""
    if not os.path.exists(path):
        return {}
    try:
        conn = _connect(path)
        try:
            rows = conn.execute(
                "SELECT source, offset FROM processed_offsets"
            ).fetchall()
            return {str(row["source"]): int(row["offset"]) for row in rows}
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}


def add_processed_offset(source, amount, path=HISTORY_DB, ts=None):
    """Add to a source's processed offset; return False on read-only/error."""
    try:
        amount = int(amount)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        now = float(time.time() if ts is None else ts)
        conn = _connect(path)
        try:
            with conn:
                conn.execute(_PROCESSED_OFFSETS_SCHEMA)
                conn.execute(
                    "INSERT INTO processed_offsets (source, offset, updated_at) "
                    "VALUES (?, ?, ?) ON CONFLICT(source) DO UPDATE SET "
                    "offset = MAX(0, offset + excluded.offset), "
                    "updated_at = excluded.updated_at",
                    (str(source), amount, now),
                )
        finally:
            conn.close()
        return True
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return False


def utc_day(ts=None):
    """Return the UTC calendar day for a unix timestamp."""
    value = time.time() if ts is None else float(ts)
    return datetime.datetime.fromtimestamp(value, datetime.timezone.utc).date().isoformat()


def _connect(path):
    conn = sqlite3.connect(path, timeout=5)
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.row_factory = sqlite3.Row
    return conn


def _read_day(path, day):
    if not os.path.exists(path):
        return None
    try:
        conn = _connect(path)
        try:
            row = conn.execute(
                "SELECT " + _SELECT_COLUMNS + " FROM daily_metrics WHERE day = ?",
                (day,),
            ).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None


def load_history_state(days=HISTORY_DAYS, now=None, path=HISTORY_DB):
    """Return (available, existing daily snapshot rows) for the last N UTC days."""
    today = utc_day(now)
    try:
        cutoff = (
            datetime.date.fromisoformat(today) - datetime.timedelta(days=max(1, int(days)) - 1)
        ).isoformat()
    except ValueError:
        return False, []
    if not os.path.exists(path):
        return True, []
    try:
        conn = _connect(path)
        try:
            rows = conn.execute(
                "SELECT " + _SELECT_COLUMNS + " FROM daily_metrics "
                "WHERE day >= ? AND day <= ? ORDER BY day ASC",
                (cutoff, today),
            ).fetchall()
            return True, [dict(row) for row in rows]
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return False, []


def load_history(days=HISTORY_DAYS, now=None, path=HISTORY_DB):
    """Return existing daily snapshot rows for the last N UTC days.

    Missing days are not synthesized; callers receive only real rows.
    """
    return load_history_state(days=days, now=now, path=path)[1]


def record_snapshot(raw, pw, sec, active, total, ts=None, path=HISTORY_DB):
    """Record today's aggregate snapshot, returning baseline/writability state.

    A day's first row is immutable and acts as that UTC day's observed baseline.
    The last values are updated only when counts change and at least
    MIN_WRITE_INTERVAL seconds have passed since the previous update.
    """
    now = float(time.time() if ts is None else ts)
    day = utc_day(now)
    existing = _read_day(path, day)

    if existing is not None:
        writable = True
        values = (int(raw), int(pw), int(sec), int(active), int(total))
        previous = (
            int(existing["last_raw"]), int(existing["last_pw"]), int(existing["last_sec"]),
            int(existing["last_active"]), int(existing["last_total"]),
        )
        if values != previous and (now - float(existing["last_ts"])) >= MIN_WRITE_INTERVAL:
            try:
                parent = os.path.dirname(path)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                conn = _connect(path)
                try:
                    with conn:
                        conn.execute(
                            "UPDATE daily_metrics SET last_ts = ?, last_raw = ?, last_pw = ?, "
                            "last_sec = ?, last_active = ?, last_total = ? "
                            "WHERE day = ? AND last_ts <= ?",
                            (now, values[0], values[1], values[2], values[3], values[4],
                             day, now - MIN_WRITE_INTERVAL),
                        )
                finally:
                    conn.close()
            except (sqlite3.Error, OSError):
                writable = False
        return {
            "day": day,
            "baseline_available": True,
            "writable": writable,
            "row": existing,
        }

    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = _connect(path)
        try:
            with conn:
                conn.execute(_SCHEMA)
                conn.execute(
                    "INSERT OR IGNORE INTO daily_metrics ("
                    + _SELECT_COLUMNS
                    + ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        day,
                        now, int(raw), int(pw), int(sec), int(active), int(total),
                        now, int(raw), int(pw), int(sec), int(active), int(total),
                    ),
                )
        finally:
            conn.close()
        return {
            "day": day,
            "baseline_available": False,
            "writable": True,
            "row": None,
        }
    except (sqlite3.Error, OSError):
        return {
            "day": day,
            "baseline_available": False,
            "writable": False,
            "row": None,
        }


def build_summary(raw, pw, sec, active, total, stale=0, unknown=0,
                  now=None, path=HISTORY_DB, days=HISTORY_DAYS):
    """Build current metric values, UTC-day net changes, and daily history.

    This function is strictly read-only; background recording calls
    record_snapshot directly.
    """
    now = float(time.time() if now is None else now)
    day = utc_day(now)
    existing = _read_day(path, day)
    snapshot = {
        "day": day,
        "baseline_available": existing is not None,
        "writable": True,
        "row": existing,
    }
    rows = load_history(days=days, now=now, path=path)
    by_day = {row["day"]: row for row in rows}
    today_row = by_day.get(day)
    baseline_available = bool(snapshot["baseline_available"] and today_row is not None)

    def change_for(key, current):
        if not baseline_available:
            return None
        return int(current) - int(today_row["first_" + key])

    history = []
    seen_today = False
    for row in rows:
        row_day = row["day"]
        if row_day == day:
            history.append({
                "date": row_day,
                "raw": int(raw),
                "pw": int(pw),
                "sec": int(sec),
                "active": int(active),
            })
            seen_today = True
        else:
            history.append({
                "date": row_day,
                "raw": int(row["last_raw"]),
                "pw": int(row["last_pw"]),
                "sec": int(row["last_sec"]),
                "active": int(row["last_active"]),
            })
    if not seen_today:
        history.append({
            "date": day,
            "raw": int(raw),
            "pw": int(pw),
            "sec": int(sec),
            "active": int(active),
        })

    metrics = {
        "raw": {
            "value": int(raw),
            "change": change_for("raw", raw),
            "series": [{"date": item["date"], "value": item["raw"]} for item in history],
        },
        "pw": {
            "value": int(pw),
            "change": change_for("pw", pw),
            "series": [{"date": item["date"], "value": item["pw"]} for item in history],
        },
        "sec": {
            "value": int(sec),
            "change": change_for("sec", sec),
            "series": [{"date": item["date"], "value": item["sec"]} for item in history],
        },
        "active": {
            "value": int(active),
            "total": int(total),
            "stale": int(stale),
            "unknown": int(unknown),
            "series": [{"date": item["date"], "value": item["active"]} for item in history],
        },
    }
    return {
        "day": day,
        "timezone": "UTC",
        "history_days": int(days),
        "min_spark_points": MIN_SPARK_POINTS,
        "baseline_available": baseline_available,
        "history_writable": bool(snapshot["writable"]),
        "history": history,
        "metrics": metrics,
    }
