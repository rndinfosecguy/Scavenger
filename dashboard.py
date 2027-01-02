import datetime
import html
import http.server
import os
import re
import signal
import sqlite3
import socketserver
import ssl
import subprocess
import sys
import threading
import time
from urllib.parse import quote, urlsplit

from classes.dashboard_history import (
    SNAPSHOT_INTERVAL,
    build_summary as build_dashboard_summary,
    load_processed_offsets,
    record_snapshot as record_history_snapshot,
)
from classes.utility import (
    ARCHIVE_THRESHOLD,
    DETECTION_DB,
    DetectionStore,
    _decode_sourcegraph_safe_id,
    _split_github_activity_entry,
    _split_huggingface_entry,
    ensure_detection_backfill,
    log as utility_log,
    maybe_apply_retention,
    next_crawl_info,
    running_tmux_sessions,
)

PORT = 8080
HOST = "127.0.0.1"
YEAR_SECONDS = 365 * 86400
CACHE_TTL = 15
ACTIVITY_CACHE_TTL = 60

ACTIVITY_DAYS = 30
DEFAULT_ACTIVITY_RANGE = "30d"

SOURCES = ["pastebin", "pastesio", "github", "dpaste", "pastecode", "gitlab", "ideone", "pastegg", "sourcegraph", "huggingface", "github_activity"]

SOURCE_TAGS = {
    "pastebin": "PB",
    "pastesio": "PS",
    "github": "GH",
    "dpaste": "DP",
    "pastecode": "PC",
    "gitlab": "GL",
    "ideone": "ID",
    "pastegg": "PG",
    "sourcegraph": "SG",
    "huggingface": "HF",
    "github_activity": "GA",
}

SOURCE_LABELS = {
    "pastebin": "Pastebin",
    "pastesio": "Pastes.io",
    "github": "GitHub Gists",
    "dpaste": "Dpaste",
    "pastecode": "PasteCode",
    "gitlab": "GitLab",
    "ideone": "Ideone",
    "pastegg": "paste.gg",
    "sourcegraph": "Sourcegraph",
    "huggingface": "Hugging Face",
    "github_activity": "GitHub Activity",
}

SOURCE_ORDER = {
    "pastebin": 0,
    "pastesio": 1,
    "github": 2,
    "github_activity": 3,
    "dpaste": 4,
    "pastecode": 5,
    "gitlab": 6,
    "ideone": 7,
    "pastegg": 8,
    "sourcegraph": 9,
    "huggingface": 10,
}

SOURCE_URLS = {
    "pastebin": "https://pastebin.com/raw/",
    "pastesio": "https://pastes.io/raw/",
    "github": "https://gist.github.com/",
    "dpaste": "https://dpaste.com/",
    "pastecode": "https://pastecode.io/s/",
    "gitlab": "https://gitlab.com/-/snippets/",
    "ideone": "https://ideone.com/",
    "pastegg": "https://paste.gg/p/anonymous/",
    "sourcegraph": "https://sourcegraph.com/",
    "huggingface": "https://huggingface.co/",
    "github_activity": "https://github.com/",
}


def paste_url(source, paste_id):
    base = SOURCE_URLS.get(source)
    if not base or not paste_id:
        return ""
    if source in ("sourcegraph", "huggingface", "github_activity"):
        return base + quote(str(paste_id), safe="/@-._~")
    return base + quote(str(paste_id), safe="")

SOURCE_PALETTE = (
    "#7fd6ff",  # sky
    "#d8a8ff",  # orchid
    "#72cfe0",  # cyan
    "#e6b566",  # amber
    "#ff9a9a",  # coral
    "#f0c674",  # gold
    "#c8e06a",  # chartreuse
    "#b7a4ff",  # violet
    "#a8ff60",  # green
    "#9fb8ff",  # periwinkle
    "#ffb38a",  # peach
    "#6fe0b8",  # mint
)


def _source_hash(name):
    value = 0
    for char in name:
        value = (value * 31 + ord(char)) & 0xFFFFFFFF
    return value


def _build_source_colors(sources):
    """Assign distinct palette colors from a stable hash of each source name."""
    colors = {}
    used = set()
    for source in sorted(sources):
        index = _source_hash(source) % len(SOURCE_PALETTE)
        while index in used and len(used) < len(SOURCE_PALETTE):
            index = (index + 1) % len(SOURCE_PALETTE)
        used.add(index)
        colors[source] = SOURCE_PALETTE[index]
    return colors


SOURCE_COLORS = _build_source_colors(SOURCES)

DATA_DIRS = {
    "raw": "data/raw_pastes",
    "passwords": "data/files_with_passwords",
    "sensitive": "data/otherSensitivePastes",
}

_scan_cache = {}
_scan_lock = threading.Lock()
_cache_inflight = {}
_backfill_checked = False
_backfill_check_lock = threading.Lock()
_backfill_thread = None
_BACKFILL_RETRY_SECONDS = 60
_backfill_next_attempt = 0.0


def _route_path(raw_path):
    path = urlsplit(raw_path).path
    if path != "/":
        path = path.rstrip("/")
    return path or "/"


def _sanitize_log_text(value):
    return re.sub(
        r'[\x00-\x1f\x7f]',
        lambda match: "\\x%02x" % ord(match.group(0)),
        str(value),
    )


def _cached(key, builder, ttl=None):
    """Return a cached builder result until the cache TTL expires."""
    ttl = CACHE_TTL if ttl is None else ttl
    while True:
        now = time.monotonic()
        with _scan_lock:
            hit = _scan_cache.get(key)
            if hit and now < hit[0]:
                return hit[1]
            event = _cache_inflight.get(key)
            if event is None:
                event = threading.Event()
                _cache_inflight[key] = event
                owner = True
            else:
                owner = False
        if owner:
            try:
                value = builder()
            except BaseException:
                with _scan_lock:
                    _cache_inflight.pop(key, None)
                event.set()
                raise
            with _scan_lock:
                _scan_cache[key] = (time.monotonic() + ttl, value)
                _cache_inflight.pop(key, None)
            event.set()
            return value
        event.wait()

def _running_sessions():
    return _cached("tmux_sessions", running_tmux_sessions, ttl=5)


def count_files(path):
    try:
        with os.scandir(path) as entries:
            return sum(1 for entry in entries if entry.is_file())
    except OSError:
        return 0

def _open_detection_db_readonly():
    conn = sqlite3.connect("file:" + DETECTION_DB + "?mode=ro", uri=True, timeout=5)
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def count_pastesio_attempts():
    path = "logs/tracker.db"
    if not os.path.exists(path):
        return 0
    try:
        conn = sqlite3.connect("file:" + path + "?mode=ro", uri=True, timeout=5)
        try:
            return conn.execute("SELECT COUNT(*) FROM tried_pastesio").fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return 0


def count_archived(source, per_archive=ARCHIVE_THRESHOLD):
    """Sum embedded archive counts, falling back to per_archive for legacy zips."""
    count = 0
    legacy = 0
    try:
        entries = os.listdir("archive")
    except OSError:
        return 0
    for f in entries:
        if not (f.startswith(source + "_") and f.endswith(".zip")):
            continue
        if any(other != source and len(other) > len(source)
               and f.startswith(other + "_") for other in SOURCES):
            continue
        path = os.path.join("archive", f)
        try:
            if not os.path.isfile(path) or os.path.islink(path):
                continue
        except OSError:
            continue
        m = re.search(r'_n(\d+)(?:_\d+)?\.zip$', f)
        if m:
            count += int(m.group(1))
        else:
            legacy += 1
    return count + legacy * per_archive


def get_last_crawled(source):
    """Read the last-crawled timestamp file and return (timestamp, short_display)."""
    try:
        with open("logs/" + source + "_last_crawled.txt", encoding="utf-8") as f:
            ts = float(f.read().strip())
        elapsed = time.time() - ts
        if elapsed < 0:
            return (ts, "clock skew")
        if elapsed < 60:
            return (ts, "just now")
        elif elapsed < 3600:
            return (ts, str(int(elapsed // 60)) + "m ago")
        elif elapsed < 86400:
            hours = int(elapsed // 3600)
            mins = int((elapsed % 3600) // 60)
            return (ts, str(hours) + "h " + str(mins) + "m ago")
        elif elapsed < YEAR_SECONDS:
            days = int(elapsed // 86400)
            hours = int((elapsed % 86400) // 3600)
            return (ts, str(days) + "d " + str(hours) + "h ago")
        else:
            years = int(elapsed // YEAR_SECONDS)
            days = int((elapsed % YEAR_SECONDS) // 86400)
            return (ts, str(years) + "y " + str(days) + "d ago")
    except (OSError, ValueError, UnicodeError, OverflowError):
        return (0, "never")


def source_status(source):
    """Return active/stale/unknown from the existing last-crawled freshness threshold."""
    ts, _ = get_last_crawled(source)
    if ts == 0:
        return "unknown"
    elapsed = time.time() - ts
    if elapsed < 0:
        return "unknown"
    return "active" if elapsed < 3600 else "stale"


def source_is_online(source):
    """Return True if scraper wrote a last-crawled timestamp within the last hour."""
    return source_status(source) == "active"


def _scan_detections():
    """Walk password/sensitive dirs once and return (mtime, source, label, filename, paste_id)."""
    entries = []
    for source in SOURCES:
        for key, fixed_label in (("passwords", "email:password"), ("sensitive", None)):
            directory = DATA_DIRS[key] + "/" + source
            try:
                iterator = os.scandir(directory)
            except OSError:
                continue
            with iterator:
                for entry in iterator:
                    f = entry.name
                    try:
                        if not entry.is_file():
                            continue
                        if fixed_label:
                            label = fixed_label
                            paste_id = f
                            if source == "sourcegraph":
                                paste_id = _decode_sourcegraph_safe_id(f)
                            elif source in ("huggingface", "github_activity"):
                                paste_id = f.replace("--", "/")
                        else:
                            if source == "sourcegraph":
                                match = re.match(
                                    r'^(.+?)_([A-Za-z0-9.-]+\.[A-Za-z]{2,}--.*)$', f
                                )
                                if match:
                                    label, safe_id = match.groups()
                                    paste_id = _decode_sourcegraph_safe_id(safe_id)
                                elif "_" in f:
                                    label, paste_id = f.rsplit("_", 1)
                                else:
                                    label = f
                                    paste_id = f
                            elif source == "huggingface":
                                label, paste_id = _split_huggingface_entry(f)
                            elif source == "github_activity":
                                label, paste_id = _split_github_activity_entry(f)
                            elif "_" in f:
                                label, paste_id = f.rsplit("_", 1)
                            else:
                                label = f
                                paste_id = f
                            if not label:
                                label = f
                        mtime = entry.stat().st_mtime
                    except (OSError, ValueError, TypeError):
                        continue
                    entries.append((mtime, source, label, f, paste_id))
    return entries

def _detection_snapshot():
    return _cached("detections", _scan_detections)


def _backfill_marker_set():
    if not os.path.exists(DETECTION_DB):
        return False
    try:
        conn = _open_detection_db_readonly()
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key = ?", ("backfilled_at",)
            ).fetchone()
            return bool(row and row[0])
        finally:
            conn.close()
    except Exception:
        return False


def _run_backfill_thread():
    global _backfill_checked, _backfill_next_attempt
    try:
        if ensure_detection_backfill():
            _backfill_checked = True
            _backfill_next_attempt = 0.0
        else:
            _backfill_next_attempt = time.time() + _BACKFILL_RETRY_SECONDS
    except Exception as e:
        _backfill_next_attempt = time.time() + _BACKFILL_RETRY_SECONDS
        utility_log("WARN", "detection backfill failed: " + str(e))
    finally:
        with _scan_lock:
            _scan_cache.clear()


def _ensure_detection_index():
    global _backfill_checked, _backfill_thread
    if _backfill_checked:
        return True
    with _backfill_check_lock:
        if _backfill_checked:
            return True
        if _backfill_marker_set():
            _backfill_checked = True
            return True
        if time.time() < _backfill_next_attempt:
            return False
        if _backfill_thread is None or not _backfill_thread.is_alive():
            _backfill_thread = threading.Thread(target=_run_backfill_thread, daemon=True)
            _backfill_thread.start()
        return False


def _query_detection_db(kind, limit):
    try:
        if not _ensure_detection_index():
            return None
        if not os.path.exists(DETECTION_DB):
            return None
        conn = _open_detection_db_readonly()
        try:
            if conn.execute("SELECT 1 FROM detections LIMIT 1").fetchone() is None:
                return None
            if kind == "top":
                rows = conn.execute(
                    "SELECT label, COUNT(*) AS count FROM detections "
                    "WHERE is_primary = 1 GROUP BY label "
                    "ORDER BY count DESC, label ASC LIMIT ?",
                    (int(limit),),
                ).fetchall()
                return [(label, count) for label, count in rows]
            return conn.execute(
                "SELECT detected_at, source, label, severity, confidence, paste_id "
                "FROM detections WHERE is_primary = 1 "
                "ORDER BY detected_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
        finally:
            conn.close()
    except Exception:
        return None


def _collect_top_types(limit=10):
    db_rows = _query_detection_db("top", limit)
    if db_rows is not None:
        return db_rows
    from collections import Counter
    counts = Counter(label for _, _, label, _, _ in _detection_snapshot())
    return counts.most_common(limit)


def collect_top_types(limit=10):
    """Count primary detection labels from SQLite, falling back to files."""
    limit = int(limit)
    return _cached("top_types:" + str(limit), lambda: _collect_top_types(limit))


def _collect_top_total():
    try:
        if not _ensure_detection_index():
            return None
        if not os.path.exists(DETECTION_DB):
            return None
        conn = _open_detection_db_readonly()
        try:
            if conn.execute("SELECT 1 FROM detections LIMIT 1").fetchone() is None:
                return None
            row = conn.execute(
                "SELECT COUNT(*) FROM detections WHERE is_primary = 1"
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
    except Exception:
        return None


def collect_top_total():
    """Return all primary detections for percentage denominators."""
    return _cached("top_total", _collect_top_total)


def _collect_recent(limit=10):
    db_rows = _query_detection_db("recent", limit)
    if db_rows is not None:
        return [(ts, source, label, "", severity, confidence, paste_id)
                for ts, source, label, severity, confidence, paste_id in db_rows]
    entries = sorted(_detection_snapshot(), key=lambda x: x[0], reverse=True)
    return [(mtime, source, label, filename, None, None, paste_id)
            for mtime, source, label, filename, paste_id in entries[:limit]]


def collect_recent(limit=10):
    """Return recent primary detections from SQLite, falling back to files.

    Tuple shape: (mtime, source, label, filename, severity, confidence, paste_id).
    """
    limit = int(limit)
    return _cached("recent:" + str(limit), lambda: _collect_recent(limit))

def _collect_stats():
    rows = []
    totals = {"raw": 0, "passwords": 0, "sensitive": 0}
    processed_offsets = load_processed_offsets()

    for source in SOURCES:
        raw = (count_files(DATA_DIRS["raw"] + "/" + source)
               + count_archived(source)
               + int(processed_offsets.get(source, 0)))
        pw = count_files(DATA_DIRS["passwords"] + "/" + source)
        sec = count_files(DATA_DIRS["sensitive"] + "/" + source)
        rows.append((source, raw, pw, sec))
        totals["raw"] += raw
        totals["passwords"] += pw
        totals["sensitive"] += sec

    pio_attempts = count_pastesio_attempts()
    return rows, totals, pio_attempts


def collect_stats():
    return _cached("stats", _collect_stats)


def _collect_detection_daily(days, now=None):
    now = float(time.time() if now is None else now)
    today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
    start_date = today - datetime.timedelta(days=days - 1)
    end_date = today + datetime.timedelta(days=1)
    start_ts = datetime.datetime.combine(
        start_date, datetime.time.min, tzinfo=datetime.timezone.utc
    ).timestamp()
    end_ts = datetime.datetime.combine(
        end_date, datetime.time.min, tzinfo=datetime.timezone.utc
    ).timestamp()
    dates = [(start_date + datetime.timedelta(days=i)).isoformat() for i in range(days)]
    counts = {date: {"pw": 0, "sec": 0, "total": 0} for date in dates}
    available = False
    has_history = False
    if os.path.exists(DETECTION_DB):
        try:
            conn = sqlite3.connect(DETECTION_DB, timeout=5)
            try:
                conn.execute("PRAGMA busy_timeout = 5000")
                available = True
                has_history = conn.execute(
                    "SELECT 1 FROM detections WHERE is_primary = 1 LIMIT 1"
                ).fetchone() is not None
                rows = conn.execute(
                    "SELECT day, "
                    "SUM(CASE WHEN is_pw = 1 THEN 1 ELSE 0 END), "
                    "SUM(CASE WHEN is_pw = 0 THEN 1 ELSE 0 END) "
                    "FROM ("
                    "SELECT date(detected_at, 'unixepoch') AS day, source, paste_id, "
                    "MAX(CASE WHEN bucket = 'passwords' THEN 1 ELSE 0 END) AS is_pw "
                    "FROM detections WHERE is_primary = 1 "
                    "AND detected_at >= ? AND detected_at < ? "
                    "GROUP BY day, source, paste_id"
                    ") GROUP BY day",
                    (start_ts, end_ts),
                ).fetchall()
                for day, pw, sec in rows:
                    if day in counts:
                        pw_count = int(pw or 0)
                        sec_count = int(sec or 0)
                        counts[day] = {
                            "pw": pw_count,
                            "sec": sec_count,
                            "total": pw_count + sec_count,
                        }
            finally:
                conn.close()
        except Exception:
            available = False
            has_history = False
            counts = {date: {"pw": 0, "sec": 0, "total": 0} for date in dates}
    return {
        "days": days,
        "dates": dates,
        "counts": counts,
        "available": available,
        "has_history": has_history,
    }


def collect_detection_daily(days=ACTIVITY_DAYS, now=None):
    """Return distinct pastes with primary detections per UTC day."""
    if now is not None:
        return _collect_detection_daily(days, now)
    return _cached(
        "detection_daily:" + str(days),
        lambda: _collect_detection_daily(days),
        ttl=ACTIVITY_CACHE_TTL,
    )


def _collect_activity(now=None):
    explicit_now = now
    now = float(time.time() if now is None else now)
    if explicit_now is None:
        daily = collect_detection_daily(ACTIVITY_DAYS)
    else:
        daily = collect_detection_daily(ACTIVITY_DAYS, now=explicit_now)
    buckets = [
        {"date": date, "count": int(daily["counts"][date]["total"])}
        for date in daily["dates"]
    ]
    return {
        "metric": "pastes_with_detections_per_day",
        "range": DEFAULT_ACTIVITY_RANGE,
        "granularity": "day",
        "timezone": "UTC",
        "days": ACTIVITY_DAYS,
        "updated_at": int(now),
        "available": daily["available"],
        "has_history": daily["has_history"],
        "incomplete_last": True,
        "buckets": buckets,
    }

def collect_activity(now=None):
    """Return daily counts of distinct pastes with primary detections."""
    if now is not None:
        return _collect_activity(now)
    return _cached("activity", _collect_activity, ttl=ACTIVITY_CACHE_TTL)


def _apply_detection_summary(summary, daily):
    """Use detection-index daily paste counts for password/sensitive card context."""
    if not summary or "metrics" not in summary:
        return summary
    dates = daily.get("dates") or []
    counts = daily.get("counts") or {}
    if not daily.get("available"):
        state = "unavailable"
    elif not daily.get("has_history"):
        state = "empty"
    else:
        state = "ok"
    today_counts = counts.get(dates[-1], {}) if dates else {}
    for key in ("pw", "sec"):
        metric = summary["metrics"].get(key)
        if not metric:
            continue
        metric["change"] = None
        metric["detection_state"] = state
        if state == "ok":
            metric["detected_today"] = int(today_counts.get(key, 0))
            metric["series"] = [
                {"date": day, "value": int(counts.get(day, {}).get(key, 0))}
                for day in dates[-14:]
            ]
        else:
            metric["detected_today"] = None
            metric["series"] = []
    return summary


def _record_current_snapshot():
    """Record aggregate current counts for background history capture."""
    rows, totals, _ = collect_stats()
    active = 0
    for name, _, _, _ in rows:
        if source_status(name) == "active":
            active += 1
    return record_history_snapshot(
        totals["raw"], totals["passwords"], totals["sensitive"], active, len(rows)
    )


def _snapshot_loop(stop_event):
    """Capture aggregate counters hourly and run automatic retention."""
    while not stop_event.wait(SNAPSHOT_INTERVAL):
        try:
            _record_current_snapshot()
        except Exception as e:
            utility_log("WARN", "dashboard history snapshot failed: " + str(e))
        try:
            maybe_apply_retention()
        except Exception as e:
            utility_log("WARN", "automatic retention failed: " + str(e))


def _format_detection_today(metric):
    state = metric.get("detection_state")
    if state == "unavailable":
        return "Detection history unavailable"
    if state == "empty":
        return "No detection history yet"
    count = metric.get("detected_today")
    if count is None:
        return "Detection history unavailable"
    return f"{int(count):,} detected today"


def _format_metric_change(change, writable):
    if change is None:
        return "Today baseline pending" if writable else "Today change unavailable"
    if change > 0:
        return "Net +" + f"{change:,}" + " today"
    if change < 0:
        return "Net -" + f"{abs(change):,}" + " today"
    return "No net change today"


def _format_active_context(metric):
    total = int(metric.get("total", 0))
    if total == 0:
        return "No sources configured"
    stale = int(metric.get("stale", 0))
    unknown = int(metric.get("unknown", 0))
    parts = []
    if stale:
        parts.append(str(stale) + " stale")
    if unknown:
        parts.append(str(unknown) + " unknown")
    return " · ".join(parts) if parts else "All sources active"


def _metric_card(key, label, value_html, context, value_class, context_title):
    return (
        '<article class="metric-card" data-metric="' + key + '">'
        '<div class="metric-label">' + label + '</div>'
        '<div class="metric-value ' + value_class + '" id="total-' + key + '">' + value_html + '</div>'
        '<div class="metric-context" id="context-' + key + '" title="' + context_title + '">'
        + context + '</div>'
        '</article>'
    )


def _activity_initial_state(activity):
    if not activity.get("available"):
        return (
            '<div class="activity-state">'
            '<div class="activity-state-title">Detection history unavailable</div>'
            '<div class="activity-state-note">The detection index could not be read.</div>'
            '</div>'
        )
    if not activity.get("has_history"):
        return (
            '<div class="activity-state">'
            '<div class="activity-state-title">No detection history yet</div>'
            '<div class="activity-state-note">Pastes with primary detections will appear after detections are indexed.</div>'
            '</div>'
        )
    return (
        '<div class="activity-state">'
        '<div class="activity-state-title">Loading detection activity</div>'
        '<div class="activity-state-note">Preparing chart...</div>'
        '</div>'
    )


def _activity_range_buttons(activity):
    disabled = "" if activity.get("available") else " disabled"
    labels = (("7d", "7D"), ("30d", "30D"))
    parts = []
    for key, label in labels:
        pressed = "true" if key == DEFAULT_ACTIVITY_RANGE else "false"
        parts.append(
            '<button type="button" class="range-btn" data-range="' + key
            + '" aria-pressed="' + pressed + '"' + disabled + '>' + label + '</button>'
        )
    return "".join(parts)


def build_page():
    rows, totals, pio = collect_stats()
    now = time.time()
    running_sessions = _running_sessions()

    def fm(v):
        return f"{v:,}"

    top_types = collect_top_types(10)
    top_denominator = collect_top_total()
    top_max = max((count for _, count in top_types), default=1)
    top_html = ('<div class="top-section panel-top" id="top-section">'
                '<div class="panel-head"><span class="panel-title">Top detection categories</span>'
                '<span class="panel-meta">bars relative to top category</span></div>'
                '<div class="panel-body" id="top-body">')
    if top_types:
        for rank, (label, count) in enumerate(top_types, 1):
            bar_pct = count / top_max * 100
            row_class = "top-row"
            share_html = ""
            if top_denominator is not None and top_denominator > 0:
                share = count / top_denominator * 100
                share_text = "<0.1%" if 0 < share < 0.1 else f"{share:.1f}%"
                share_html = (
                    '<span class="top-share" title="' + fm(count) + ' of '
                    + fm(top_denominator) + ' primary detections">' + share_text + '</span>'
                )
                row_class += " has-share"
            top_html += (
                '<div class="' + row_class + '">'
                + '<span class="top-rank">' + str(rank).zfill(2) + '</span>'
                + '<span class="top-label" title="' + html.escape(str(label), quote=True) + '">' + html.escape(str(label)) + '</span>'
                + '<span class="top-count">' + fm(count) + '</span>'
                + share_html
                + '<span class="top-bar"><span class="top-fill" style="width: ' + str(bar_pct) + '%;"></span></span>'
                + '</div>\n'
            )
    else:
        top_html += '<div class="empty">No detections recorded yet.</div>'
    top_html += '</div></div>'

    recent = collect_recent(10)
    recent_html = ('<div class="top-section panel-recent" id="recent-section">'
                   '<div class="panel-head"><span class="panel-title">Recent detections</span></div>'
                   '<div class="panel-body" id="recent-body">')
    if recent:
        for mtime, source, label, _, severity, _, paste_id in recent:
            age = time.time() - mtime
            if age < 60:
                ts = "just now"
            elif age < 3600:
                ts = str(int(age // 60)) + "m ago"
            elif age < 86400:
                ts = str(int(age // 3600)) + "h ago"
            elif age < YEAR_SECONDS:
                ts = str(int(age // 86400)) + "d ago"
            else:
                ts = str(int(age // YEAR_SECONDS)) + "y ago"
            score_parts = []
            if severity:
                score_parts.append(
                    '<span class="recent-severity sev-'
                    + html.escape(str(severity).lower(), quote=True) + '">'
                    + html.escape(str(severity).upper()) + '</span>'
                )
            severity_html = '<span class="recent-score">' + ''.join(score_parts) + '</span>'
            link = paste_url(source, paste_id)
            if link:
                row_open = ('<a class="recent-row" href="' + html.escape(link, quote=True)
                            + '" target="_blank" rel="noopener noreferrer">')
                row_close = '</a>\n'
            else:
                row_open = '<div class="recent-row">'
                row_close = '</div>\n'
            recent_html += (
                row_open
                + '<span class="recent-time">' + ts + '</span>'
                + '<span class="recent-label" title="' + html.escape(str(label), quote=True) + '">' + html.escape(str(label)) + '</span>'
                + '<span class="recent-source"><span class="src-mark src-mark-sm" style="--source-color: ' + SOURCE_COLORS.get(source, "var(--muted)") + '">' + SOURCE_TAGS.get(source, "?") + '</span><span class="recent-source-name">' + html.escape(str(SOURCE_LABELS.get(source, source)), quote=True) + '</span></span>'
                + severity_html
                + row_close
            )
    else:
        recent_html += '<div class="empty">No detections recorded yet.</div>'
    recent_html += '</div></div>'

    labels_row = (
        '<div class="src-row src-header" role="row">'
        '<span class="src-cell src-cell-icon" aria-hidden="true"></span>'
        '<span class="src-cell src-cell-name" role="columnheader" aria-sort="none">'
        '<button type="button" class="sort-btn" data-sort="name" aria-label="Sort by source name">Source'
        '<span class="sort-indicator" aria-hidden="true"></span></button></span>'
        '<span class="src-cell src-cell-num raw" role="columnheader" aria-sort="none">'
        '<button type="button" class="sort-btn" data-sort="raw" aria-label="Sort by processed files">Processed'
        '<span class="sort-indicator" aria-hidden="true"></span></button></span>'
        '<span class="src-cell src-cell-num pw" role="columnheader" aria-sort="none">'
        '<button type="button" class="sort-btn" data-sort="pw" aria-label="Sort by password files">Password files'
        '<span class="sort-indicator" aria-hidden="true"></span></button></span>'
        '<span class="src-cell src-cell-num sec" role="columnheader" aria-sort="none">'
        '<button type="button" class="sort-btn" data-sort="sec" aria-label="Sort by sensitive files">Sensitive files'
        '<span class="sort-indicator" aria-hidden="true"></span></button></span>'
        '<span class="src-cell src-cell-last" role="columnheader" aria-sort="none">'
        '<button type="button" class="sort-btn" data-sort="next" aria-label="Sort by next crawl">Next crawl'
        '<span class="sort-indicator" aria-hidden="true"></span></button></span>'
        '<span class="src-cell src-cell-status" role="columnheader" aria-sort="none">'
        '<button type="button" class="sort-btn" data-sort="status" aria-label="Sort by status">Status'
        '<span class="sort-indicator" aria-hidden="true"></span></button></span>'
        '</div>'
    )

    rows_sorted = sorted(rows, key=lambda r: SOURCE_ORDER.get(r[0], 99))
    sources_rows = ""
    active_sources = 0
    stale_sources = 0
    unknown_sources = 0
    for name, raw, pw, sec in rows_sorted:
        label = SOURCE_LABELS[name]
        status = source_status(name)
        if status == "active":
            active_sources += 1
        elif status == "stale":
            stale_sources += 1
        else:
            unknown_sources += 1
        row_class = " src-row-inactive" if status != "active" else ""
        status_class = "dot-" + status
        status_text = status.capitalize()
        status_dot = ('<span class="' + status_class + '" data-field="state">'
                      + status_text + '</span>')
        last_ts, last_str = get_last_crawled(name)
        next_str, next_ts, crawling = next_crawl_info(
            name, last_ts, now=now, running_sessions=running_sessions
        )
        tries = ""
        if name == "pastesio":
            tries_hidden = "" if pio else ' style="display: none;"'
            tries = (' <span class="attempts" data-field="tries"' + tries_hidden
                     + ">[" + fm(pio) + " tries]</span>")
        sources_rows += (
            "<div class=\"src-row" + row_class + "\" data-source=\"" + name
            + "\" data-source-label=\"" + html.escape(str(label), quote=True) + "\" data-status=\"" + status
            + "\" style=\"--source-color: " + SOURCE_COLORS.get(name, "var(--muted)") + "\">"
            + "<span class=\"src-cell src-cell-icon\"><span class=\"src-mark\">" + SOURCE_TAGS[name] + "</span></span>"
            + "<span class=\"src-cell src-cell-name\">" + html.escape(str(label)) + tries + "</span>"
            + "<span class=\"src-stats\">"
            + "<span class=\"src-cell src-cell-num raw" + (" is-zero" if raw == 0 else "") + "\" data-field=\"raw\" data-label=\"Processed\">" + fm(raw) + "</span>"
            + "<span class=\"src-cell src-cell-num pw" + (" is-zero" if pw == 0 else "") + "\" data-field=\"pw\" data-label=\"Password files\">" + fm(pw) + "</span>"
            + "<span class=\"src-cell src-cell-num sec" + (" is-zero" if sec == 0 else "") + "\" data-field=\"sec\" data-label=\"Sensitive files\">" + fm(sec) + "</span>"
            + "</span>"
            + "<span class=\"src-cell src-cell-last\" data-label=\"Next crawl\">"
            + "<span class=\"crawled-at" + (" is-crawling" if crawling else "")
            + "\" data-field=\"next\" data-sort-value=\"" + str(next_ts)
            + "\">" + html.escape(next_str) + "</span>"
            + "</span>"
            + "<span class=\"src-cell src-cell-status\" data-label=\"Status\">"
            + status_dot
            + "</span>"
            + "</div>\n"
        )
    source_summary = str(active_sources) + " of " + str(len(rows_sorted)) + " active"

    summary = build_dashboard_summary(
        totals["raw"], totals["passwords"], totals["sensitive"],
        active_sources, len(rows_sorted), stale_sources, unknown_sources
    )
    summary = _apply_detection_summary(summary, collect_detection_daily(ACTIVITY_DAYS))
    summary_metrics = summary["metrics"]
    numeric_title = "Net stored-file change since today's first UTC snapshot."
    detection_title = "Distinct pastes with primary detections today (UTC)."
    active_title = "Active: crawled within 1h. Stale: over 1h. Unknown: no timestamp."
    active_class = "active-num has-active" if active_sources > 0 else "active-num"
    summary_html = (
        _metric_card(
            "raw", "Processed files", fm(summary_metrics["raw"]["value"]),
            _format_metric_change(summary_metrics["raw"]["change"], summary["history_writable"]),
            "raw-num", numeric_title
        )
        + _metric_card(
            "pw", "Password files", fm(summary_metrics["pw"]["value"]),
            _format_detection_today(summary_metrics["pw"]),
            "pw-num", detection_title
        )
        + _metric_card(
            "sec", "Sensitive files", fm(summary_metrics["sec"]["value"]),
            _format_detection_today(summary_metrics["sec"]),
            "sec-num", detection_title
        )
        + _metric_card(
            "active", "Active sources",
            str(active_sources) + " / " + str(len(rows_sorted)),
            _format_active_context(summary_metrics["active"]),
            active_class, active_title
        )
    )

    initial_activity = collect_activity()
    activity_state = _activity_initial_state(initial_activity)
    activity_buttons = _activity_range_buttons(initial_activity)


    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>scavenger :: dashboard</title>
<style>
  @import url('https://fonts.googleapis.com/css2?family=JetBrains+Mono:ital,wght@0,400;0,500;0,600;0,700;1,400&display=swap');

  *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }

  :root {
    --bg:         #08090B;
    --panel:      #101216;
    --panel-2:    #16191E;
    --ink:        #CDD3DA;
    --ink-bright: #F0F3F5;
    --muted:      #A1A9B2;
    --dim:        #858F99;
    --line:       #232930;
    --line-strong:#333B45;
    --green:      #A8FF60;
    --violet:     #B7A4FF;
    --amber:      #E5B567;
    --sev-high-fg: #FF858D;
    --sev-medium-fg: #EAC07A;
    --sev-low-fg: #AAB7C5;
    --text-xs:    .6875rem; /* 11px */
    --text-sm:    .75rem;   /* 12px */
    --text-base:  .8125rem; /* 13px */
    --text-md:    .875rem;  /* 14px */
    --text-counter-secondary: clamp(1.25rem, 2.2vw, 2rem);   /* 20-32px, card-width aware */
    --space-1: 4px;
    --space-2: 8px;
    --space-3: 12px;
    --space-4: 16px;
    --space-5: 20px;
    --space-6: 24px;
    --space-8: 32px;
    --radius: 8px;
    --row-hover:  rgba(255,255,255,0.025);
    --row-sep:    rgba(255,255,255,0.035);
  }

  html { background: var(--bg); }
  body {
    font-family: "JetBrains Mono", "Fira Code", "Cascadia Code", "Courier New", monospace;
    background: var(--bg);
    color: var(--ink);
    min-height: 100vh;
    line-height: 1.45;
    padding: var(--space-6) var(--space-4) var(--space-8);
    display: flex;
    justify-content: center;
    font-feature-settings: "tnum" 1, "zero" 1;
  }

  .app { width: min(1320px, 100%); }

  /* ===== MASTHEAD ===== */
  .masthead {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: var(--space-4);
    padding-bottom: var(--space-4);
    margin-bottom: var(--space-4);
    border-bottom: 1px solid var(--line);
  }
  .brand { display: flex; align-items: center; gap: var(--space-4); min-width: 0; }
  .logo {
    width: 9.5rem;
    height: 3rem;
    background: url("scavenger_logo.png") no-repeat left center;
    background-size: contain;
    flex: 0 0 auto;
  }
  .brand-meta { display: flex; align-items: center; min-width: 0; }
  .eyebrow {
    font-size: var(--text-xs);
    letter-spacing: .08em;
    text-transform: uppercase;
    color: var(--muted);
    white-space: nowrap;
  }
  .masthead-status {
    display: flex;
    align-items: center;
    gap: var(--space-3);
    font-size: var(--text-sm);
    letter-spacing: .02em;
    color: var(--muted);
    white-space: nowrap;
  }
  .masthead-meta { color: var(--muted); font-variant-numeric: tabular-nums; }
  .masthead-sep {
    display: inline-block;
    width: 1px;
    height: .85rem;
    background: var(--line-strong);
  }
  .last-sync { color: var(--muted); }
  .live-status {
    display: inline-flex;
    align-items: center;
    gap: .4rem;
    min-width: 0;
  }
  .live-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--dim);
    flex: 0 0 auto;
    transition: background-color 180ms ease-out;
  }
  .live-status[data-state="live"] .live-dot {
    background: var(--green);
    animation: live-pulse 2.8s ease-out infinite;
  }
  .live-status[data-state="paused"] .live-dot,
  .live-status[data-state="stale"] .live-dot { background: var(--amber); }
  @keyframes live-pulse {
    0%, 100% { box-shadow: 0 0 0 0 rgba(168, 255, 96, 0); }
    50% { box-shadow: 0 0 0 3px rgba(168, 255, 96, 0.14); }
  }
  .pause-btn {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 28px;
    padding: 3px 8px;
    border: 1px solid var(--line-strong);
    border-radius: 4px;
    background: var(--panel-2);
    color: var(--muted);
    font: inherit;
    font-size: var(--text-xs);
    line-height: 1.3;
    letter-spacing: .04em;
    cursor: pointer;
    transition: background-color 160ms ease-out, color 160ms ease-out, border-color 160ms ease-out;
  }
  .pause-btn:hover { background: var(--row-hover); color: var(--ink); }
  .pause-btn[aria-pressed="true"] {
    color: var(--amber);
    border-color: var(--line-strong);
    background: rgba(229, 181, 103, 0.08);
  }
  .pause-btn:focus-visible { outline: 2px solid var(--green); outline-offset: 2px; }

  /* ===== SUMMARY METRICS ===== */
  .summary-grid {
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    grid-auto-rows: 1fr;
    gap: 0;
    margin-bottom: var(--space-4);
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    overflow: hidden;
  }
  .metric-card {
    display: flex;
    flex-direction: column;
    min-width: 0;
    padding: var(--space-4) var(--space-5);
    background: transparent;
    border: 0;
    border-radius: 0;
  }
  .metric-card + .metric-card { border-left: 1px solid var(--line); }
  .metric-label {
    min-width: 0;
    font-size: var(--text-xs);
    text-transform: uppercase;
    letter-spacing: .08em;
    color: var(--muted);
    line-height: 1.4;
  }
  .metric-value {
    display: flex;
    align-items: flex-end;
    min-height: 2.25rem;
    margin-top: var(--space-2);
    font-size: var(--text-counter-secondary);
    font-weight: 700;
    line-height: 1.15;
    letter-spacing: -.045em;
    color: var(--ink-bright);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    min-width: 0;
  }
  .metric-value.active-num { color: var(--ink-bright); }
  .metric-value.active-num.has-active { color: var(--green); }
  .metric-value.is-updated { animation: metric-flash 420ms ease-out; border-radius: 3px; }
  @keyframes metric-flash {
    0% { background-color: rgba(168, 255, 96, 0.12); }
    100% { background-color: transparent; }
  }
  .metric-context {
    margin-top: auto;
    padding-top: var(--space-2);
    font-size: var(--text-sm);
    color: var(--muted);
    line-height: 1.4;
    letter-spacing: .01em;
    min-width: 0;
    overflow-wrap: anywhere;
  }

  /* ===== ACTIVITY CHART ===== */
  .activity-section { margin-bottom: var(--space-4); }
  .activity-head { flex-wrap: wrap; }
  .panel-heading {
    display: flex;
    align-items: baseline;
    gap: var(--space-2);
    min-width: 0;
    flex-wrap: wrap;
  }
  .activity-controls {
    display: flex;
    align-items: center;
    gap: var(--space-2);
    margin-left: auto;
    flex-wrap: wrap;
  }
  .activity-stale {
    display: inline-flex;
    align-items: center;
    padding: 2px 6px;
    border: 1px solid var(--line-strong);
    border-radius: 4px;
    color: var(--amber);
    font-size: var(--text-xs);
    line-height: 1.35;
    letter-spacing: .04em;
    text-transform: uppercase;
  }
  .activity-stale[hidden] { display: none; }
  .range-control {
    display: inline-flex;
    align-items: center;
    gap: 2px;
    padding: 2px;
    border: 1px solid var(--line);
    border-radius: 6px;
    background: var(--panel-2);
  }
  .range-btn {
    min-height: 30px;
    border: 0;
    border-radius: 4px;
    background: transparent;
    color: var(--dim);
    padding: 4px 10px;
    font: inherit;
    font-size: var(--text-xs);
    line-height: 1.3;
    letter-spacing: .04em;
    cursor: pointer;
    transition: background-color 160ms ease-out, color 160ms ease-out, border-color 160ms ease-out;
  }
  .range-btn:hover { color: var(--ink); }
  .range-btn[aria-pressed="true"] { background: var(--line); color: var(--ink-bright); }
  .range-btn:focus-visible { outline: 2px solid var(--green); outline-offset: 1px; }
  .range-btn:disabled { opacity: .45; cursor: not-allowed; }
  .activity-body { padding-top: var(--space-3); }
  .activity-chart {
    position: relative;
    width: 100%;
    height: 220px;
    outline: none;
    touch-action: pan-y;
  }
  .activity-chart:focus-visible {
    outline: 2px solid var(--green);
    outline-offset: 2px;
    border-radius: 4px;
  }
  .activity-chart svg { display: block; width: 100%; height: 100%; overflow: visible; }
  .activity-grid line { stroke: var(--line); stroke-width: 1; }
  .activity-grid .activity-zero { stroke: var(--line-strong); }
  .activity-axis-label {
    fill: var(--dim);
    font-family: inherit;
    font-size: 11px;
    font-variant-numeric: tabular-nums;
  }
  .activity-area { fill: rgba(168, 255, 96, 0.08); stroke: none; }
  .activity-line {
    fill: none;
    stroke: var(--green);
    stroke-width: 2;
    stroke-linecap: round;
    stroke-linejoin: round;
    vector-effect: non-scaling-stroke;
  }
  .activity-crosshair {
    stroke: var(--muted);
    stroke-width: 1;
    stroke-dasharray: 3 3;
    opacity: .55;
    pointer-events: none;
  }
  .activity-single-point { fill: var(--green); }
  .activity-hover-dot {
    fill: var(--green);
    stroke: var(--panel);
    stroke-width: 2;
    pointer-events: none;
  }
  .activity-tooltip {
    position: absolute;
    z-index: 5;
    min-width: 9.5rem;
    max-width: min(18rem, calc(100% - 8px));
    padding: var(--space-2) var(--space-3);
    border: 1px solid var(--line-strong);
    border-radius: 6px;
    background: var(--panel-2);
    box-shadow: 0 4px 12px rgba(0, 0, 0, .25);
    pointer-events: none;
  }
  .activity-tooltip[hidden] { display: none; }
  .activity-tooltip-date {
    font-size: var(--text-xs);
    color: var(--muted);
    white-space: nowrap;
  }
  .activity-tooltip-count {
    margin-top: 2px;
    font-size: var(--text-sm);
    font-weight: 600;
    color: var(--ink-bright);
    font-variant-numeric: tabular-nums;
  }
  .activity-tooltip-note {
    margin-top: 2px;
    font-size: var(--text-xs);
    color: var(--amber);
  }
  .activity-state {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    height: 100%;
    gap: var(--space-1);
    padding: var(--space-4);
    border: 1px dashed var(--line);
    border-radius: 6px;
    background: rgba(255, 255, 255, 0.012);
    text-align: center;
  }
  .activity-state-title {
    color: var(--muted);
    font-size: var(--text-sm);
    font-weight: 600;
  }
  .activity-state-note {
    max-width: 34rem;
    color: var(--dim);
    font-size: var(--text-xs);
    line-height: 1.5;
  }

  /* ===== SOURCE TABLE ===== */
  .inventory {
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    padding: var(--space-4) var(--space-5);
    margin-bottom: var(--space-4);
  }
  .inventory-head { padding-bottom: var(--space-3); }
  .inventory-head + .src-table { border-top: 0; }
  .src-table {
    border-top: 0;
    border-bottom: 0;
    background: transparent;
  }
  .src-row {
    display: grid;
    grid-template-columns: 2rem minmax(9rem, 1.3fr) minmax(5.25rem, .7fr) minmax(7.5rem, .9fr) minmax(7.75rem, .9fr) minmax(7.5rem, 1fr) 5.5rem;
    align-items: center;
    column-gap: var(--space-2);
    min-height: 2.55rem;
    padding: var(--space-1) var(--space-3);
    font-size: var(--text-base);
    line-height: 1.45;
    transition: background .18s ease;
  }
  .src-row:not(.src-header) { border-top: 1px solid var(--line); }
  .src-header + .src-row { border-top-color: transparent; }
  .src-row:hover { background: var(--row-hover); }
  .src-header {
    color: var(--dim);
    text-transform: uppercase;
    font-size: var(--text-sm);
    font-weight: 600;
    letter-spacing: .08em;
    min-height: 2.5rem;
    padding-top: var(--space-2);
    padding-bottom: var(--space-2);
    border-bottom: 1px solid var(--line-strong);
  }
  .src-header:hover { background: transparent; }
  .sort-btn {
    display: inline-flex;
    align-items: center;
    gap: .25rem;
    width: 100%;
    padding: 0;
    border: 0;
    background: transparent;
    color: inherit;
    font: inherit;
    letter-spacing: inherit;
    text-transform: inherit;
    cursor: pointer;
    white-space: nowrap;
    transition: color 160ms ease-out;
  }
  .sort-btn:hover { color: var(--ink); }
  .sort-btn:focus-visible { outline: 2px solid var(--green); outline-offset: 2px; }
  .src-header .src-cell-num .sort-btn { justify-content: flex-end; }
  .sort-indicator {
    display: inline-block;
    min-width: .65rem;
    color: var(--dim);
    font-size: var(--text-xs);
    line-height: 1;
  }

  .src-cell { display: flex; align-items: center; min-width: 0; }
  .src-stats { display: contents; }
  .src-mark, .src-cell-name, .src-cell-num, .src-cell-last { transition: opacity 200ms ease-out; }
  .src-cell-icon { justify-content: flex-start; }
  .src-mark {
    display: inline-grid;
    place-items: center;
    width: 1.75rem;
    height: 1.75rem;
    border: 1px solid var(--source-color, var(--line-strong));
    background: var(--panel-2);
    color: var(--source-color, var(--muted));
    font-size: var(--text-xs);
    font-weight: 600;
    letter-spacing: .02em;
    line-height: 1.35;
  }
  .src-cell-name {
    display: flex;
    align-items: baseline;
    justify-content: flex-start;
    gap: .45rem;
    color: var(--ink-bright);
    font-size: var(--text-base);
    font-weight: 500;
    text-align: left;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .src-cell-num {
    justify-content: flex-end;
    text-align: right;
    font-variant-numeric: tabular-nums;
    font-size: var(--text-base);
    color: var(--ink);
  }
  .src-cell-num.raw { color: var(--ink-bright); }
  .src-cell-num.pw { color: var(--green); }
  .src-cell-num.sec { color: var(--violet); }
  .src-cell-num.is-zero { color: var(--dim); }
  .src-header .src-cell-num { color: var(--dim); }
  .src-cell-last,
  .src-cell-status {
    justify-content: flex-start;
    min-width: 0;
    white-space: nowrap;
    overflow: hidden;
  }
  .src-cell-last {
    justify-content: flex-end;
    padding-left: var(--space-5);
    padding-right: var(--space-2);
  }
  .src-header .src-cell-last .sort-btn { justify-content: flex-end; }
  .src-row-inactive .src-mark,
  .src-row-inactive .src-cell-name,
  .src-row-inactive .src-cell-num { opacity: .75; }
  .src-row-inactive .attempts { color: var(--muted); }
  .src-row-inactive .src-cell-last { opacity: .82; }
  .attempts {
    color: var(--dim);
    font-size: var(--text-xs);
    font-weight: 400;
    letter-spacing: .02em;
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }
  .dot-active, .dot-stale, .dot-unknown {
    display: inline-flex;
    align-items: center;
    gap: .35rem;
    font-size: var(--text-xs);
    font-weight: 500;
    text-transform: uppercase;
    letter-spacing: .06em;
    white-space: nowrap;
  }
  .dot-active { color: var(--ink); }
  .dot-stale { color: var(--amber); }
  .dot-unknown { color: var(--muted); }
  .dot-active, .dot-stale, .dot-unknown { transition: color 220ms ease-out; }
  .dot-active::before, .dot-stale::before, .dot-unknown::before {
    content: "";
    width: 5px;
    height: 5px;
    border-radius: 50%;
    background: currentColor;
    transition: background-color 220ms ease-out;
  }
  .dot-active::before { background: var(--green); }
  .crawled-at {
    min-width: 0;
    text-align: right;
    font-size: var(--text-sm);
    color: var(--muted);
    white-space: nowrap;
    font-variant-numeric: tabular-nums;
  }
  .crawled-at.is-crawling { color: var(--green); font-weight: 600; }

  /* ===== ANALYSIS ===== */
  .analysis-grid {
    display: grid;
    grid-template-columns: minmax(0, 3fr) minmax(0, 2fr);
    align-items: stretch;
    gap: var(--space-4);
    margin-top: 0;
    margin-bottom: var(--space-4);
    background: transparent;
  }
  .top-section {
    padding: var(--space-4) var(--space-5) var(--space-5);
    min-width: 0;
    background: var(--panel);
    border: 1px solid var(--line);
    border-radius: var(--radius);
  }
  .panel-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: var(--space-3);
    row-gap: var(--space-2);
    padding-bottom: var(--space-3);
    border-bottom: 1px solid var(--line);
  }
  .panel-title {
    display: flex;
    align-items: center;
    font-size: var(--text-md);
    font-weight: 600;
    line-height: 1.4;
    letter-spacing: .01em;
    color: var(--ink-bright);
  }
  .panel-meta {
    font-size: var(--text-xs);
    text-transform: uppercase;
    letter-spacing: .08em;
    color: var(--dim);
  }
  .panel-body { padding-top: var(--space-3); }
  .empty {
    padding: var(--space-4) 0 var(--space-2);
    color: var(--dim);
    font-size: var(--text-sm);
    letter-spacing: .02em;
  }

  .top-row {
    display: grid;
    grid-template-columns: 2rem minmax(0, 1fr) auto;
    grid-template-areas:
      "rank label count"
      ". bar bar";
    align-items: center;
    column-gap: var(--space-2);
    row-gap: var(--space-1);
    padding: var(--space-2) 0;
    font-size: var(--text-base);
    line-height: 1.4;
  }
  .top-row.has-share {
    grid-template-columns: 2rem minmax(0, 1fr) auto 4.25rem;
    grid-template-areas:
      "rank label count share"
      ". bar bar bar";
  }
  .top-row + .top-row { border-top: 1px solid var(--row-sep); }
  .top-rank {
    grid-area: rank;
    align-self: start;
    padding-top: .12rem;
    color: var(--dim);
    font-size: var(--text-xs);
    letter-spacing: .04em;
    font-variant-numeric: tabular-nums;
  }
  .top-label {
    grid-area: label;
    min-width: 0;
    color: var(--ink);
    line-height: 1.35;
    white-space: normal;
    overflow-wrap: anywhere;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .top-bar {
    grid-area: bar;
    display: block;
    height: 3px;
    border-radius: 0;
    background: transparent;
    overflow: visible;
  }
  .top-fill {
    display: block;
    height: 100%;
    border-radius: 1px;
    background: var(--green);
    opacity: .55;
    transition: width .55s cubic-bezier(.2,.7,.2,1);
  }
  .top-count {
    grid-area: count;
    align-self: start;
    padding-top: .12rem;
    min-width: 2.5rem;
    text-align: right;
    color: var(--muted);
    font-size: var(--text-sm);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }
  .top-share {
    grid-area: share;
    align-self: start;
    padding-top: .12rem;
    text-align: right;
    color: var(--dim);
    font-size: var(--text-xs);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .recent-row {
    display: grid;
    grid-template-columns: 4.75rem minmax(0, 1fr) 10rem 4.25rem;
    align-items: center;
    gap: var(--space-2);
    min-height: 2.65rem;
    padding: var(--space-2) 0;
    font-size: var(--text-base);
    line-height: 1.4;
    color: inherit;
    text-decoration: none;
  }
  .recent-row { transition: background-color 160ms ease-out, color 160ms ease-out; }
  .recent-row.is-new { animation: recent-new 1800ms ease-out; }
  @keyframes recent-new {
    0% { background-color: rgba(168, 255, 96, 0.10); }
    100% { background-color: transparent; }
  }
  .recent-row { border-top: 1px solid transparent; }
  .recent-row + .recent-row { border-top-color: var(--row-sep); }
  a.recent-row:hover { background: var(--row-hover); }
  a.recent-row:hover .recent-label { color: var(--green); }
  .recent-row:focus-visible { outline: 2px solid var(--green); outline-offset: 2px; }
  .recent-row { touch-action: manipulation; }
  a.recent-row:active, button.recent-row:active { background: var(--row-hover); }
  .recent-time { color: var(--muted); font-size: var(--text-sm); font-variant-numeric: tabular-nums; white-space: nowrap; }
  .recent-score {
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 0;
    min-width: 0;
  }
  .recent-severity {
    display: inline-flex;
    align-items: center;
    justify-content: flex-end;
    padding: 0;
    border: 0;
    background: transparent;
    color: var(--sev-fg, var(--sev-low-fg));
    font-size: var(--text-xs);
    font-weight: 600;
    letter-spacing: .06em;
    line-height: 1.35;
    white-space: nowrap;
    flex: 0 0 auto;
  }
  .recent-severity.sev-high { --sev-fg: var(--sev-high-fg); }
  .recent-severity.sev-medium { --sev-fg: var(--sev-medium-fg); }
  .recent-severity.sev-low { --sev-fg: var(--sev-low-fg); }
  .sr-only {
    position: absolute;
    width: 1px;
    height: 1px;
    padding: 0;
    margin: -1px;
    overflow: hidden;
    clip: rect(0, 0, 0, 0);
    white-space: nowrap;
    border: 0;
  }
  .recent-source {
    display: flex;
    align-items: center;
    gap: .4rem;
    min-width: 0;
    color: var(--muted);
    font-size: var(--text-base);
    font-weight: 500;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .recent-source-name {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .recent-label {
    min-width: 0;
    color: var(--ink-bright);
    font-size: var(--text-base);
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
    transition: color 160ms ease-out;
  }
  .src-mark-sm { flex: 0 0 1.5rem; width: 1.5rem; height: 1.5rem; font-size: var(--text-xs); }

  /* ===== FOOTER ===== */
  .footer {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: var(--space-4);
    margin-top: var(--space-4);
    padding-top: var(--space-3);
    border-top: 1px solid var(--line);
    font-size: var(--text-xs);
    letter-spacing: .08em;
    text-transform: uppercase;
    color: var(--dim);
  }

  /* ===== RESPONSIVE ===== */
  @media (max-width: 1024px) {
    .summary-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .metric-card:nth-child(3) { border-left: 0; }
    .metric-card:nth-child(n+3) { border-top: 1px solid var(--line); }
    .metric-value { font-size: clamp(1.5rem, 4vw, 2rem); }
  }

  @media (max-width: 960px) {
    .analysis-grid { grid-template-columns: minmax(0, 1fr); }
  }

  @media (max-width: 900px) {
    .src-header { display: none; }
    .src-table { border-top: 0; }
    .inventory { padding: var(--space-4); }
    .src-row {
      grid-template-columns: 2rem minmax(0, 1fr) auto;
      grid-template-areas:
        "mark name status"
        "mark stats stats"
        "mark last last";
      row-gap: var(--space-2);
      column-gap: var(--space-2);
      min-height: 0;
      padding: var(--space-3);
    }
    .src-cell-icon { grid-area: mark; align-self: start; }
    .src-cell-name { grid-area: name; }
    .src-cell-status {
      grid-area: status;
      align-self: center;
      justify-content: flex-end;
      flex-direction: row;
      gap: .35rem;
    }
    .src-stats {
      display: grid;
      grid-area: stats;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: var(--space-2);
      min-width: 0;
    }
    .src-stats .src-cell-num { grid-area: auto; }
    .src-cell-last {
      grid-area: last;
      padding-left: 0;
      padding-right: 0;
      flex-direction: row;
      align-items: baseline;
      justify-content: flex-start;
      gap: .35rem;
    }
    .src-cell-num {
      flex-direction: column;
      align-items: flex-start;
      justify-content: flex-start;
      gap: .1rem;
      min-width: 0;
    }
    .src-cell-num::before,
    .src-cell-last::before {
      content: attr(data-label);
      color: var(--dim);
      font-size: var(--text-xs);
      letter-spacing: .06em;
      text-transform: uppercase;
      line-height: 1.3;
    }
    .src-cell-num::before {
      white-space: normal;
      overflow-wrap: anywhere;
    }
    .src-cell-last::before { white-space: nowrap; }
    .src-cell-status::before { content: none; }
    .crawled-at { min-width: 0; text-align: left; }
  }

  @media (max-width: 720px) {
    body { padding: var(--space-4) var(--space-3) var(--space-6); }
    .masthead { flex-wrap: wrap; gap: var(--space-3); }
    .masthead-status { width: 100%; justify-content: flex-start; gap: var(--space-2); flex-wrap: wrap; }
    .metric-card { padding: var(--space-4); }
    .activity-chart { height: 175px; }
    .activity-controls { width: 100%; margin-left: 0; justify-content: space-between; }
    .range-btn { min-height: 36px; padding: 6px 12px; }
    .pause-btn { min-height: 36px; padding: 6px 10px; }
    .top-row {
      grid-template-columns: 1.5rem minmax(0,1fr) auto;
      grid-template-areas:
        "rank label count"
        ". bar bar";
      row-gap: var(--space-2);
    }
    .top-row.has-share {
      grid-template-columns: 1.5rem minmax(0,1fr) auto 3.5rem;
      grid-template-areas:
        "rank label count share"
        ". bar bar bar";
    }
    .top-rank { grid-area: rank; }
    .top-label { grid-area: label; }
    .top-bar { grid-area: bar; }
    .top-count { grid-area: count; }
    .top-share { grid-area: share; }
    .recent-row {
      grid-template-columns: minmax(0, 1fr) auto auto;
      grid-template-areas:
        "source score time"
        "label label label";
      row-gap: var(--space-2);
      min-height: 0;
      padding: var(--space-3) 0;
    }
    .recent-time { grid-area: time; text-align: right; white-space: nowrap; }
    .recent-score { grid-area: score; justify-self: end; min-width: 0; }
    .recent-source { grid-area: source; }
    .recent-label {
      grid-area: label;
      padding-left: 0;
      white-space: normal;
      overflow: visible;
      text-overflow: clip;
      overflow-wrap: anywhere;
      line-height: 1.35;
    }
  }

  @media (max-width: 480px) {
    .logo { width: 7.5rem; height: 2.4rem; }
    .brand { flex-wrap: wrap; gap: var(--space-2); }
    .eyebrow { white-space: normal; line-height: 1.3; }
    .metric-card { padding: var(--space-3) var(--space-4); }
    .metric-value { font-size: clamp(1rem, 4vw, 1.5rem); }
    .inventory { padding: var(--space-3); }
    .src-row { padding: var(--space-3) var(--space-2); }
    .src-cell-num::before { letter-spacing: .03em; }
    .top-section { padding: var(--space-4); }
    .footer { flex-direction: column; align-items: flex-start; gap: var(--space-2); }
  }

  @media (max-width: 380px) {
    .summary-grid { grid-template-columns: minmax(0, 1fr); }
    .summary-grid .metric-card { border-left: 0; border-top: 1px solid var(--line); }
    .summary-grid .metric-card:first-child { border-top: 0; }
    .metric-value { font-size: clamp(1.25rem, 5vw, 1.5rem); }
  }

  .suppress-motion *,
  .suppress-motion *::before,
  .suppress-motion *::after {
    transition: none !important;
    animation: none !important;
  }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: .01ms !important;
      animation-iteration-count: 1 !important;
      transition-duration: .01ms !important;
    }
    .live-status[data-state="live"] .live-dot { animation: none !important; }
    .metric-value.is-updated,
    .recent-row.is-new { animation: none !important; background: transparent !important; }
  }
</style>
</head>
<body>
<div class="app">
  <header class="masthead">
    <div class="brand">
      <div class="logo" role="img" aria-label="Scavenger"></div>
      <div class="brand-meta">
        <div class="eyebrow">OSINT / LEAK MONITOR</div>
      </div>
    </div>
    <div class="masthead-status" aria-live="polite">
      <span class="masthead-meta">poll 60s</span>
      <span class="masthead-sep" aria-hidden="true"></span>
      <span class="live-status" id="live-status" data-state="connecting" title="Connecting">
        <span class="live-dot" aria-hidden="true"></span>
        <span class="last-sync" id="last-sync">last sync</span>
      </span>
      <button type="button" class="pause-btn" id="pause-updates" aria-pressed="false" aria-label="Pause updates" title="Pause updates">Pause</button>
    </div>
  </header>

  <section class="summary-grid" aria-label="Summary metrics">
""" + summary_html + """
  </section>

  <section class="top-section activity-section" id="activity-section" aria-labelledby="activity-title">
    <div class="panel-head activity-head">
      <div class="panel-heading">
        <span class="panel-title" id="activity-title">Detection activity</span>
      </div>
      <div class="activity-controls">
        <span class="activity-stale" id="activity-stale" hidden>stale</span>
        <div class="range-control" role="group" aria-label="Activity time range">
          """ + activity_buttons + """
        </div>
      </div>
    </div>
    <div class="panel-body activity-body">
      <div class="activity-chart" id="activity-chart" tabindex="0" role="group" aria-label="Detection activity. Use arrow keys to inspect values.">
        """ + activity_state + """
      </div>
      <span class="sr-only" id="activity-live" aria-live="polite"></span>
    </div>
  </section>

  <div class="analysis-grid">
""" + recent_html + top_html + """
  </div>

  <section class="inventory" aria-label="Sources">
    <div class="panel-head inventory-head">
      <span class="panel-title">Sources</span>
      <span class="panel-meta" id="source-summary">""" + source_summary + """</span>
    </div>
    <div class="src-table">
""" + labels_row + sources_rows + """
    </div>
  </section>

  <footer class="footer">
    <span>Scavenger</span>
  </footer>
</div>
<script>
var c=function(x){return x.toLocaleString('en')};
function setField(row,name,value){var el=row.querySelector('[data-field="'+name+'"]');if(el&&el.textContent!==value)el.textContent=value;}
function esc(value){return String(value==null?'':value).replace(/[&<>"']/g,function(ch){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch];});}
function setSourceNum(row,name,value){var el=row.querySelector('[data-field="'+name+'"]');if(!el)return;var text=c(value);if(el.textContent!==text)el.textContent=text;el.classList.toggle('is-zero',Number(value)===0);}
var updatesPaused=false;
var refreshTimer=null;
var refreshGeneration=0;
var suppressNextUpdateAnimations=false;
var suppressMotionTimer=null;
var liveStatsOk=false,liveActivityOk=false,liveStatsError=false,liveActivityError=false;
var metricLastValues={},metricFlashTimers={};
var recentBaselineReady=false,recentSeenKeys={},lastRecentHtml=null,lastTopHtml=null;
function updateLiveStatus(){
var el=document.getElementById('live-status');
if(!el)return;
var state='connecting';
if(updatesPaused)state='paused';
else if(liveStatsOk&&liveActivityOk)state='live';
else if(liveStatsError||liveActivityError)state='stale';
el.setAttribute('data-state',state);
var label=state==='live'?'Live updates active':state==='paused'?'Updates paused':state==='stale'?'Updates stale or failed':'Connecting';
el.setAttribute('aria-label',label);
el.title=label;
}
function setPauseButton(){
var btn=document.getElementById('pause-updates');
if(!btn)return;
btn.setAttribute('aria-pressed',updatesPaused?'true':'false');
btn.textContent=updatesPaused?'Resume':'Pause';
var label=updatesPaused?'Resume updates':'Pause updates';
btn.setAttribute('aria-label',label);
btn.title=label;
}
function flashMetricValue(key,el){
if(!el)return;
if(window.matchMedia&&window.matchMedia('(prefers-reduced-motion: reduce)').matches)return;
if(metricFlashTimers[key])clearTimeout(metricFlashTimers[key]);
el.classList.remove('is-updated');
void el.offsetWidth;
el.classList.add('is-updated');
metricFlashTimers[key]=setTimeout(function(){el.classList.remove('is-updated');metricFlashTimers[key]=null;},500);
}
function recentCanUpdate(rb){
if(!rb)return false;
if(rb.contains(document.activeElement))return false;
var sel=window.getSelection&&window.getSelection();
if(sel&&sel.rangeCount&&sel.anchorNode&&rb.contains(sel.anchorNode))return false;
return true;
}
function setMetricValue(key,value){
var el=document.getElementById('total-'+key);
if(!el)return;
var text=String(value);
if(metricLastValues[key]!==undefined&&metricLastValues[key]!==text&&!suppressNextUpdateAnimations)flashMetricValue(key,el);
metricLastValues[key]=text;
if(el.textContent!==text)el.textContent=text;
}
function pauseUpdates(){
if(updatesPaused)return;
updatesPaused=true;
if(refreshTimer){clearTimeout(refreshTimer);refreshTimer=null;}
refreshGeneration++;
activityRequest++;
var chart=document.getElementById('activity-chart');
if(chart)chart.removeAttribute('aria-busy');
setPauseButton();
updateLiveStatus();
}
function resumeUpdates(){
if(!updatesPaused)return;
updatesPaused=false;
refreshGeneration++;
activityRequest++;
suppressNextUpdateAnimations=true;
liveStatsOk=false;liveActivityOk=false;liveStatsError=false;liveActivityError=false;
setPauseButton();
updateLiveStatus();
refreshDashboard();
}
function scheduleRefresh(){
if(refreshTimer){clearTimeout(refreshTimer);refreshTimer=null;}
if(updatesPaused)return;
refreshTimer=setTimeout(refreshDashboard,60000);
}
function initLiveControls(){
var btn=document.getElementById('pause-updates');
if(btn)btn.addEventListener('click',function(){if(updatesPaused)resumeUpdates();else pauseUpdates();});
setPauseButton();
updateLiveStatus();
}
function summaryContext(key,m,s){
if(key==='active'){
if(!m.total)return 'No sources configured';
var parts=[];
if(m.stale)parts.push(m.stale+' stale');
if(m.unknown)parts.push(m.unknown+' unknown');
return parts.length?parts.join(' · '):'All sources active';
}
if(key==='pw'||key==='sec'){
if(m.detection_state==='unavailable')return 'Detection history unavailable';
if(m.detection_state==='empty')return 'No detection history yet';
var n=(m.detected_today===null||m.detected_today===undefined)?null:Number(m.detected_today);
if(n===null||isNaN(n))return 'Detection history unavailable';
return c(n)+' detected today';
}
if(m.change===null||m.change===undefined){
return s.history_writable?'Today baseline pending':'Today change unavailable';
}
if(m.change>0)return 'Net +'+c(m.change)+' today';
if(m.change<0)return 'Net -'+c(Math.abs(m.change))+' today';
return 'No net change today';
}
function applySummary(s){
if(!s||!s.metrics)return;
var keys=['raw','pw','sec','active'];
for(var i=0;i<keys.length;i++){
var key=keys[i],m=s.metrics[key];
if(!m)continue;
var val=(key==='active')?(c(m.value)+' / '+c(m.total)):c(m.value);
setMetricValue(key,val);
if(key==='active'){var activeEl=document.getElementById('total-active');if(activeEl)activeEl.classList.toggle('has-active',Number(m.value)>0);}
var ctx=document.getElementById('context-'+key);
if(ctx)ctx.textContent=summaryContext(key,m,s);
}
}
var activityRange='30d';
var activityData=null;
var activityRequest=0;
var activityStale=false;
var activityLastSuccess=0;
var activityGeom=null;
var activityHoverIndex=-1;
var activityResizeTimer=null;
var activityRenderedKey=null;
function updateActivityRangeButtons(){
var buttons=document.querySelectorAll('.range-btn');
for(var i=0;i<buttons.length;i++){
var btn=buttons[i],key=btn.getAttribute('data-range');
btn.setAttribute('aria-pressed',key===activityRange?'true':'false');
if(activityData)btn.disabled=activityData.available===false;
}
}
function updateActivityStale(){
var el=document.getElementById('activity-stale');
if(!el)return;
if(activityStale&&activityLastSuccess){
el.hidden=false;
el.title='Last update failed; showing data from '+new Date(activityLastSuccess).toISOString().slice(11,19)+' UTC';
}else{
el.hidden=true;
el.removeAttribute('title');
}
}
function activityState(kind){
var title,note;
if(kind==='unavailable'){title='Detection history unavailable';note='The detection index could not be read.';}
else if(kind==='empty'){title='No detection history yet';note='Pastes with primary detections will appear after detections are indexed.';}
else if(kind==='range_empty'){title='No detections in this range';note='No pastes with primary detections were recorded in this range.';}
else if(kind==='error'){title='Unable to load detection activity';note='The last update failed and no previous chart is available.';}
else{title='Loading detection activity';note='Preparing chart...';}
return '<div class="activity-state"><div class="activity-state-title">'+title+'</div>'+(note?'<div class="activity-state-note">'+note+'</div>':'')+'</div>';
}
function niceActivityMax(value){
if(value<=0)return 0;
if(value<=5)return Math.ceil(value);
var exp=Math.floor(Math.log(value)/Math.LN10);
var base=Math.pow(10,exp);
var frac=value/base;
var nice=frac<=1?1:(frac<=2?2:(frac<=5?5:10));
return nice*base;
}
function formatActivityAxis(value){
var sign=value<0?'-':'';
var v=Math.abs(value);
if(v>=1000000)return sign+(v/1000000).toFixed(v%1000000===0?0:1)+'M';
if(v>=1000)return sign+(v/1000).toFixed(v%1000===0?0:1)+'K';
return sign+String(Math.round(v));
}
function formatActivityPastes(value){
var n=Math.max(0,Number(value)||0);
return c(n)+' paste'+(n===1?'':'s')+' with detections';
}
function formatActivityBucket(date,granularity){
if(granularity==='hour')return String(date).slice(0,10)+' '+String(date).slice(11,16)+' UTC';
return String(date)+' UTC';
}
function formatActivityAxisLabel(date,granularity){
if(granularity==='hour')return String(date).slice(11,16);
return String(date).slice(5);
}
function renderActivityState(kind){
var chart=document.getElementById('activity-chart');
if(!chart)return;
activityGeom=null;
activityHoverIndex=-1;
activityRenderedKey=null;
chart.innerHTML=activityState(kind);
chart.removeAttribute('aria-busy');
}
function activityViewData(){
if(!activityData)return null;
var buckets=activityData.buckets||[];
if(activityRange==='7d'&&buckets.length>7){
return {available:activityData.available,has_history:activityData.has_history,granularity:activityData.granularity,incomplete_last:activityData.incomplete_last,range:'7d',buckets:buckets.slice(buckets.length-7)};
}
return activityData;
}
function renderActivity(force){
var chart=document.getElementById('activity-chart');
if(!chart)return;
if(!activityData){renderActivityState('loading');return;}
if(activityData.available===false){renderActivityState('unavailable');return;}
if(!activityData.has_history){renderActivityState('empty');return;}
var data=activityViewData();
var buckets=data.buckets||[];
if(!buckets.length){renderActivityState('empty');return;}
var renderKey=JSON.stringify([activityRange,data.available,data.has_history,data.granularity,data.incomplete_last,buckets]);
if(!force&&renderKey===activityRenderedKey&&chart.querySelector('svg'))return;
activityRenderedKey=renderKey;
var width=Math.max(260,Math.round(chart.clientWidth||800));
var height=Math.round(chart.clientHeight||220);
var compact=width<520;
var left=compact?42:52;
var right=compact?8:12;
var top=10;
var bottom=compact?22:26;
var plotW=Math.max(10,width-left-right);
var plotH=Math.max(10,height-top-bottom);
var baseline=top+plotH;
var values=[],hasValue=false,minVal=0,maxVal=0;
for(var i=0;i<buckets.length;i++){
var raw=buckets[i].count;
if(raw===null||raw===undefined){values.push(null);continue;}
var val=Number(raw);
if(isNaN(val)){values.push(null);continue;}
values.push(val);hasValue=true;
if(val<minVal)minVal=val;
if(val>maxVal)maxVal=val;
}
if(!hasValue){renderActivityState('range_empty');return;}
var yMin,yMax;
if(minVal===0&&maxVal===0){yMin=-1;yMax=1;}
else{
yMax=niceActivityMax(maxVal);
yMin=minVal<0?-niceActivityMax(-minVal):0;
}
var span=(yMax-yMin)||1;
var zeroY=top+plotH-((0-yMin)/span)*plotH;
var xs=[],ys=[];
for(var j=0;j<values.length;j++){
var x=(values.length===1)?(left+plotW/2):(left+(j/(values.length-1))*plotW);
xs.push(x);
ys.push(values[j]===null?null:(top+plotH-((values[j]-yMin)/span)*plotH));
}
var lineParts=[],areaParts=[],singlePoints=[],segment=[];
function closeActivitySegment(){
if(!segment.length)return;
if(segment.length===1){singlePoints.push({x:segment[0].x,y:segment[0].y});segment=[];return;}
var line='';
for(var s=0;s<segment.length;s++){
line+=(s===0?'M':'L')+segment[s].x.toFixed(2)+' '+segment[s].y.toFixed(2)+(s<segment.length-1?' ':'');
}
lineParts.push(line);
var area='M '+segment[0].x.toFixed(2)+' '+zeroY.toFixed(2)+' L '+segment[0].x.toFixed(2)+' '+segment[0].y.toFixed(2);
for(var a=1;a<segment.length;a++)area+=' L '+segment[a].x.toFixed(2)+' '+segment[a].y.toFixed(2);
area+=' L '+segment[segment.length-1].x.toFixed(2)+' '+zeroY.toFixed(2)+' Z';
areaParts.push(area);
segment=[];
}
for(var k=0;k<xs.length;k++){
if(values[k]===null)closeActivitySegment();
else segment.push({x:xs[k],y:ys[k]});
}
closeActivitySegment();
var linePath=lineParts.join(' ');
var areaPath=areaParts.join(' ');
var totalNet=0,maxUp=null,maxUpDate='',maxDown=null,maxDownDate='';
for(var n=0;n<values.length;n++){
if(values[n]===null)continue;
totalNet+=values[n];
if(maxUp===null||values[n]>maxUp){maxUp=values[n];maxUpDate=buckets[n].date;}
if(maxDown===null||values[n]<maxDown){maxDown=values[n];maxDownDate=buckets[n].date;}
}
var aria='Detection activity, '+buckets.length+' UTC days, pastes with detections per day. ';
if(totalNet===0&&maxUp===0&&maxDown===0)aria+='No pastes with detections in this range.';
else{
aria+='Total '+formatActivityPastes(totalNet)+'.';
if(maxUp!==null&&maxUp>0)aria+=' Highest '+formatActivityPastes(maxUp)+' on '+formatActivityBucket(maxUpDate,data.granularity)+'.';
}
var svg='<svg viewBox="0 0 '+width+' '+height+'" width="100%" height="100%" role="img" aria-label="'+aria+'">';
svg+='<g class="activity-grid">';
for(var g=0;g<=3;g++){
var gy=top+(g/3)*plotH;
svg+='<line x1="'+left.toFixed(2)+'" y1="'+gy.toFixed(2)+'" x2="'+(left+plotW).toFixed(2)+'" y2="'+gy.toFixed(2)+'"/>';
}
if(yMin<0&&yMax>0)svg+='<line class="activity-zero" x1="'+left.toFixed(2)+'" y1="'+zeroY.toFixed(2)+'" x2="'+(left+plotW).toFixed(2)+'" y2="'+zeroY.toFixed(2)+'"/>';
svg+='</g>';
svg+='<g class="activity-axis">';
svg+='<text class="activity-axis-label" x="'+(left-6).toFixed(2)+'" y="'+(top+3).toFixed(2)+'" text-anchor="end">'+formatActivityAxis(yMax)+'</text>';
if(yMin<0&&yMax>0)svg+='<text class="activity-axis-label" x="'+(left-6).toFixed(2)+'" y="'+(zeroY+3).toFixed(2)+'" text-anchor="end">0</text>';
svg+='<text class="activity-axis-label" x="'+(left-6).toFixed(2)+'" y="'+(baseline+3).toFixed(2)+'" text-anchor="end">'+formatActivityAxis(yMin)+'</text>';
var labelCount=compact?3:5;
var labelIndexes=[];
if(values.length===1){labelIndexes=[0];}
else{
for(var l=0;l<labelCount;l++){
var idx=Math.round(l*(values.length-1)/(labelCount-1));
if(labelIndexes.indexOf(idx)<0)labelIndexes.push(idx);
}
}
for(var m=0;m<labelIndexes.length;m++){
var li=labelIndexes[m];
var anchor=(m===0)?'start':(m===labelIndexes.length-1?'end':'middle');
var lx=xs[li];
if(anchor==='start')lx=Math.max(left,lx);
if(anchor==='end')lx=Math.min(left+plotW,lx);
svg+='<text class="activity-axis-label" x="'+lx.toFixed(2)+'" y="'+(height-6).toFixed(2)+'" text-anchor="'+anchor+'">'+formatActivityAxisLabel(buckets[li].date,data.granularity)+'</text>';
}
svg+='</g>';
if(areaPath)svg+='<path class="activity-area" d="'+areaPath+'"/>';
if(linePath)svg+='<path class="activity-line" d="'+linePath+'"/>';
for(var sp=0;sp<singlePoints.length;sp++)svg+='<circle class="activity-single-point" cx="'+singlePoints[sp].x.toFixed(2)+'" cy="'+singlePoints[sp].y.toFixed(2)+'" r="2.5"/>';
svg+='<line class="activity-crosshair" id="activity-crosshair" x1="0" x2="0" y1="'+top.toFixed(2)+'" y2="'+baseline.toFixed(2)+'" visibility="hidden"/>';
svg+='<circle class="activity-hover-dot" id="activity-hover-dot" cx="0" cy="0" r="3" visibility="hidden"/>';
svg+='</svg>';
chart.innerHTML=svg+'<div class="activity-tooltip" id="activity-tooltip" hidden></div>';
chart.removeAttribute('aria-busy');
activityGeom={width:width,height:height,left:left,top:top,plotW:plotW,plotH:plotH,baseline:baseline,zeroY:zeroY,xs:xs,ys:ys,buckets:buckets,values:values,yMin:yMin,yMax:yMax,granularity:data.granularity,range:data.range,incompleteLast:!!data.incomplete_last};
activityHoverIndex=-1;
}
function activityIndexFromPointer(e){
if(!activityGeom||!activityGeom.xs.length)return -1;
var chart=document.getElementById('activity-chart');
if(!chart)return -1;
var rect=chart.getBoundingClientRect();
if(!rect.width)return -1;
var localX=(e.clientX-rect.left)*(activityGeom.width/rect.width);
var best=0,bestDist=Infinity;
for(var i=0;i<activityGeom.xs.length;i++){
var d=Math.abs(activityGeom.xs[i]-localX);
if(d<bestDist){bestDist=d;best=i;}
}
return best;
}
function showActivityHover(index){
if(!activityGeom||index<0||index>=activityGeom.buckets.length)return;
var chart=document.getElementById('activity-chart');
var cross=document.getElementById('activity-crosshair');
var dot=document.getElementById('activity-hover-dot');
var tip=document.getElementById('activity-tooltip');
if(!chart||!cross||!dot||!tip)return;
activityHoverIndex=index;
var x=activityGeom.xs[index],y=activityGeom.ys[index];
cross.setAttribute('x1',x.toFixed(2));
cross.setAttribute('x2',x.toFixed(2));
cross.setAttribute('visibility','visible');
if(y===null){dot.setAttribute('visibility','hidden');}
else{
dot.setAttribute('cx',x.toFixed(2));
dot.setAttribute('cy',y.toFixed(2));
dot.setAttribute('visibility','visible');
}
var bucket=activityGeom.buckets[index];
var raw=bucket.count;
var hasValue=(raw!==null&&raw!==undefined&&!isNaN(Number(raw)));
var count=hasValue?Number(raw):null;
var dateText=formatActivityBucket(bucket.date,activityGeom.granularity);
var partial=activityGeom.incompleteLast&&index===activityGeom.buckets.length-1;
tip.innerHTML='';
var dateEl=document.createElement('div');
dateEl.className='activity-tooltip-date';
dateEl.textContent=dateText;
var countEl=document.createElement('div');
countEl.className='activity-tooltip-count';
countEl.textContent=hasValue?formatActivityPastes(count):'No detection recorded';
tip.appendChild(dateEl);
tip.appendChild(countEl);
if(partial){
var note=document.createElement('div');
note.className='activity-tooltip-note';
note.textContent='in progress';
tip.appendChild(note);
}
tip.hidden=false;
var rect=chart.getBoundingClientRect();
var scale=rect.width/activityGeom.width;
var xPx=x*scale;
var yForTip=(y===null?activityGeom.zeroY:y);
var yPx=yForTip*(rect.height/activityGeom.height);
var tipW=tip.offsetWidth||160;
var tipH=tip.offsetHeight||46;
var leftPx=xPx+12;
if(leftPx+tipW>rect.width-4)leftPx=xPx-tipW-12;
if(leftPx<4)leftPx=4;
if(leftPx+tipW>rect.width-4)leftPx=Math.max(4,rect.width-tipW-4);
var topPx=yPx-tipH-10;
if(topPx<4)topPx=yPx+10;
if(topPx+tipH>rect.height-4)topPx=Math.max(4,rect.height-tipH-4);
tip.style.left=leftPx+'px';
tip.style.top=topPx+'px';
}
function hideActivityHover(){
var cross=document.getElementById('activity-crosshair');
var dot=document.getElementById('activity-hover-dot');
var tip=document.getElementById('activity-tooltip');
if(cross)cross.setAttribute('visibility','hidden');
if(dot)dot.setAttribute('visibility','hidden');
if(tip)tip.hidden=true;
activityHoverIndex=-1;
}
function announceActivity(index){
if(!activityGeom||index<0||index>=activityGeom.buckets.length)return;
var live=document.getElementById('activity-live');
if(!live)return;
var bucket=activityGeom.buckets[index];
var raw=bucket.count;
var hasValue=(raw!==null&&raw!==undefined&&!isNaN(Number(raw)));
var partial=activityGeom.incompleteLast&&index===activityGeom.buckets.length-1;
live.textContent=formatActivityBucket(bucket.date,activityGeom.granularity)+', '+(hasValue?formatActivityPastes(Number(raw)):'no detection recorded')+(partial?', in progress':'');
}
function loadActivity(){
if(updatesPaused)return;
var chart=document.getElementById('activity-chart');
if(chart)chart.setAttribute('aria-busy','true');
var requestId=++activityRequest;
fetch('/api/activity').then(function(r){
if(!r.ok)throw new Error('HTTP '+r.status);
return r.json();
}).then(function(d){
if(requestId!==activityRequest||updatesPaused)return;
if(d.available===false&&activityData&&activityData.available!==false&&activityData.has_history){
activityStale=true;
liveActivityOk=false;
liveActivityError=true;
updateLiveStatus();
updateActivityRangeButtons();
updateActivityStale();
return;
}
activityData=d;
activityStale=false;
activityLastSuccess=Date.now();
liveActivityOk=true;
liveActivityError=false;
updateLiveStatus();
updateActivityStale();
updateActivityRangeButtons();
renderActivity();
}).catch(function(){
if(requestId!==activityRequest||updatesPaused)return;
if(chart)chart.removeAttribute('aria-busy');
liveActivityOk=false;
liveActivityError=true;
updateLiveStatus();
if(activityData){
activityStale=true;
updateActivityRangeButtons();
updateActivityStale();
}else{
renderActivityState('error');
}
});
}
function initActivityControls(){
var buttons=document.querySelectorAll('.range-btn');
for(var i=0;i<buttons.length;i++){
buttons[i].addEventListener('click',function(){
var range=this.getAttribute('data-range');
if(!range||range===activityRange)return;
activityRange=range;
updateActivityRangeButtons();
renderActivity();
});
}
}
function initActivityInteractions(){
var chart=document.getElementById('activity-chart');
if(!chart)return;
chart.addEventListener('pointermove',function(e){
if(!activityGeom)return;
if(e.pointerType==='touch'&&e.buttons===0)return;
var idx=activityIndexFromPointer(e);
if(idx>=0)showActivityHover(idx);
});
chart.addEventListener('pointerdown',function(e){
if(!activityGeom)return;
var idx=activityIndexFromPointer(e);
if(idx>=0)showActivityHover(idx);
});
chart.addEventListener('pointerleave',function(e){
if(e.pointerType==='mouse'||e.pointerType===undefined)hideActivityHover();
});
chart.addEventListener('pointercancel',hideActivityHover);
chart.addEventListener('focus',function(){
if(!activityGeom||activityHoverIndex>=0)return;
showActivityHover(activityGeom.buckets.length-1);
});
chart.addEventListener('blur',hideActivityHover);
chart.addEventListener('keydown',function(e){
if(!activityGeom)return;
var n=activityGeom.buckets.length;
if(!n)return;
var idx=activityHoverIndex;
if(e.key==='ArrowRight'){
e.preventDefault();idx=idx<0?0:Math.min(n-1,idx+1);showActivityHover(idx);announceActivity(idx);
}else if(e.key==='ArrowLeft'){
e.preventDefault();idx=idx<0?n-1:Math.max(0,idx-1);showActivityHover(idx);announceActivity(idx);
}else if(e.key==='Home'){
e.preventDefault();showActivityHover(0);announceActivity(0);
}else if(e.key==='End'){
e.preventDefault();showActivityHover(n-1);announceActivity(n-1);
}else if(e.key==='Escape'){
e.preventDefault();hideActivityHover();
}
});
document.addEventListener('pointerdown',function(e){
if(chart&&!chart.contains(e.target))hideActivityHover();
});
if(typeof ResizeObserver!=='undefined'){
var ro=new ResizeObserver(function(){
if(!activityData)return;
clearTimeout(activityResizeTimer);
activityResizeTimer=setTimeout(function(){if(activityData)renderActivity(true);},80);
});
ro.observe(chart);
}else{
window.addEventListener('resize',function(){
if(!activityData)return;
clearTimeout(activityResizeTimer);
activityResizeTimer=setTimeout(function(){if(activityData)renderActivity(true);},80);
});
}
}
function applyTop(top,total){
var tb=document.getElementById('top-body');
if(!tb)return;
if(!top||!top.length){
var emptyHtml='<div class="empty">No detections recorded yet.</div>';
if(emptyHtml!==lastTopHtml){tb.innerHTML=emptyHtml;lastTopHtml=emptyHtml;}
return;
}
var max=1;
for(var i=0;i<top.length;i++){if(top[i].count>max)max=top[i].count;}
var hasShare=(typeof total==='number'&&total>0);
var h='';
for(var j=0;j<top.length;j++){
var pct=top[j].count/max*100;
var rank=(j+1<10?'0':'')+(j+1);
var cls='top-row';
var shareHtml='';
if(hasShare){
var share=top[j].count/total*100;
var shareText=(share>0&&share<0.1)?'<0.1%':share.toFixed(1)+'%';
shareHtml='<span class="top-share" title="'+c(top[j].count)+' of '+c(total)+' primary detections">'+shareText+'</span>';
cls+=' has-share';
}
h+='<div class="'+cls+'"><span class="top-rank">'+rank+'</span><span class="top-label" title="'+esc(top[j].label)+'">'+esc(top[j].label)+'</span><span class="top-count">'+c(top[j].count)+'</span>'+shareHtml+'<span class="top-bar"><span class="top-fill" style="width: '+pct+'%;"></span></span></div>';
}
if(h!==lastTopHtml){tb.innerHTML=h;lastTopHtml=h;}
}
var sourceTable=document.querySelector('.src-table');
var sourceOriginalRows=sourceTable?Array.prototype.slice.call(sourceTable.querySelectorAll('.src-row:not(.src-header)')):[];
var sourceSortKey=null,sourceSortDir=1;
function sourceSortValue(row,key){
if(key==='name'){return (row.getAttribute('data-source-label')||'').toLowerCase();}
if(key==='status'){var st=row.getAttribute('data-status')||'unknown';return st==='active'?0:(st==='stale'?1:2);}
if(key==='next'){var el=row.querySelector('[data-field="next"]');var v=el?parseFloat(el.getAttribute('data-sort-value')):0;return isNaN(v)?0:v;}
var el=row.querySelector('[data-field="'+key+'"]');if(!el)return 0;var n=parseFloat(el.textContent.replace(/,/g,''));return isNaN(n)?0:n;
}
function applySourceSort(){
if(!sourceTable)return;
var rows=sourceSortKey?sourceOriginalRows.slice().sort(function(a,b){
var av=sourceSortValue(a,sourceSortKey),bv=sourceSortValue(b,sourceSortKey);
if(typeof av==='string'||typeof bv==='string'){return String(av).localeCompare(String(bv))*sourceSortDir;}
return (av-bv)*sourceSortDir;
}):sourceOriginalRows;
rows.forEach(function(row){sourceTable.appendChild(row);});
var buttons=sourceTable.querySelectorAll('.sort-btn');
for(var i=0;i<buttons.length;i++){
var btn=buttons[i],key=btn.getAttribute('data-sort'),ind=btn.querySelector('.sort-indicator'),th=btn.closest('[role="columnheader"]');
if(ind)ind.textContent=(key===sourceSortKey)?(sourceSortDir===1?'▲':'▼'):'';
if(th)th.setAttribute('aria-sort',key===sourceSortKey?(sourceSortDir===1?'ascending':'descending'):'none');
}
}
if(sourceTable){
var sortButtons=sourceTable.querySelectorAll('.sort-btn');
for(var sb=0;sb<sortButtons.length;sb++){
sortButtons[sb].addEventListener('click',function(){
var key=this.getAttribute('data-sort');
if(sourceSortKey===key){sourceSortDir=-sourceSortDir;}else{sourceSortKey=key;sourceSortDir=1;}
applySourceSort();
});
}
}
initLiveControls();
initActivityControls();
initActivityInteractions();
function refreshDashboard(){
if(updatesPaused)return;
if(refreshTimer){clearTimeout(refreshTimer);refreshTimer=null;}
var generation=refreshGeneration;
var last=document.getElementById('last-sync');
loadActivity();
fetch('/api/stats').then(function(r){
if(!r.ok)throw new Error('HTTP '+r.status);
return r.json();
}).then(function(d){
if(generation!==refreshGeneration||updatesPaused)return;
liveStatsOk=true;
liveStatsError=false;
updateLiveStatus();
var suppressMotion=suppressNextUpdateAnimations;
var app=document.querySelector('.app');
if(suppressMotion&&app)app.classList.add('suppress-motion');
if(d.summary){applySummary(d.summary);}else{
setMetricValue('raw',c(d.totals.raw));
setMetricValue('pw',c(d.totals.pw));
setMetricValue('sec',c(d.totals.sec));
}
var I={},D={},C={};
var activeCount=0,totalCount=0;
if(d.sources)for(var i=0;i<d.sources.length;i++){
var s=d.sources[i];
I[s.name]=s.icon;D[s.name]=s.display;C[s.name]=s.color;
totalCount++;
var status=s.status||(s.online?'active':'unknown');
if(status==='active')activeCount++;
var row=document.querySelector('[data-source="'+s.name+'"]');
if(!row)continue;
var previousStatus=row.getAttribute('data-status');
row.classList.toggle('src-row-inactive',status!=='active');
row.setAttribute('data-status',status);
setSourceNum(row,'raw',s.raw);
setSourceNum(row,'pw',s.pw);
setSourceNum(row,'sec',s.sec);
var lastEl=row.querySelector('[data-field="next"]');
if(lastEl){lastEl.textContent=s.next||s.last||'';var ns=(s.next_ts!==undefined)?s.next_ts:s.last_ts;if(ns!==undefined)lastEl.setAttribute('data-sort-value',String(ns));lastEl.classList.toggle('is-crawling',!!s.crawling);}
var dot=row.querySelector('[data-field="state"]');
if(dot&&previousStatus!==status){dot.className='dot-'+status;dot.textContent=status.charAt(0).toUpperCase()+status.slice(1);}
}
var sourceSummary=document.getElementById('source-summary');
if(sourceSummary){var summaryText=activeCount+' of '+totalCount+' active';if(sourceSummary.textContent!==summaryText)sourceSummary.textContent=summaryText;}
if(sourceSortKey)applySourceSort();
var pio=document.querySelector('[data-source="pastesio"] [data-field="tries"]');
if(pio){pio.textContent='['+c(d.pio)+' tries]';pio.style.display=d.pio?'':'none';}
applyTop(d.top,d.top_total);
var rb=document.getElementById('recent-body');
if(rb){
var recent=d.recent||[];
if(recent.length){
var h='',recentKeys={};
var recentBaseline=recentBaselineReady;
for(var j=0;j<recent.length;j++){
var r=recent[j],a=Date.now()/1e3-r.ts;
var t=a<60?'just now':a<3600?Math.floor(a/60)+'m ago':a<86400?Math.floor(a/3600)+'h ago':a<31536000?Math.floor(a/86400)+'d ago':Math.floor(a/31536000)+'y ago';
var mark=I[r.source]?'<span class="src-mark src-mark-sm" style="--source-color:'+esc(C[r.source]||'var(--muted)')+'">'+esc(I[r.source])+'</span>':'';
var sev='<span class="recent-score"></span>';
if(r.severity){sev='<span class="recent-score"><span class="recent-severity sev-'+esc(String(r.severity).toLowerCase())+'">'+esc(String(r.severity).toUpperCase())+'</span></span>';}
var rowKey=String(r.ts)+'|'+String(r.source)+'|'+String(r.label)+'|'+String(r.severity||'')+'|'+String(r.url||'');
recentKeys[rowKey]=true;
var isNew=recentBaseline&&!recentSeenKeys[rowKey]&&!suppressNextUpdateAnimations;
var rowClass='recent-row'+(isNew?' is-new':'');
var rowOpen=r.url?'<a class="'+rowClass+'" href="'+esc(r.url)+'" target="_blank" rel="noopener noreferrer">':'<div class="'+rowClass+'">';
var rowClose=r.url?'</a>':'</div>';
h+=rowOpen+'<span class="recent-time">'+t+'</span><span class="recent-label" title="'+esc(r.label)+'">'+esc(r.label)+'</span><span class="recent-source">'+mark+'<span class="recent-source-name">'+esc(D[r.source]||r.source)+'</span></span>'+sev+rowClose;
}
if(h!==lastRecentHtml&&recentCanUpdate(rb)){rb.innerHTML=h;lastRecentHtml=h;}
recentSeenKeys=recentKeys;recentBaselineReady=true;
}else{
var emptyHtml='<div class="empty">No detections recorded yet.</div>';
if(emptyHtml!==lastRecentHtml&&recentCanUpdate(rb)){rb.innerHTML=emptyHtml;lastRecentHtml=emptyHtml;}
recentSeenKeys={};recentBaselineReady=true;
}
}
if(last)last.textContent='last sync '+new Date().toLocaleTimeString('en-GB',{hour12:false});
if(suppressMotion){
suppressNextUpdateAnimations=false;
if(suppressMotionTimer)clearTimeout(suppressMotionTimer);
suppressMotionTimer=setTimeout(function(){if(app)app.classList.remove('suppress-motion');suppressMotionTimer=null;},80);
}
}).catch(function(e){
if(generation!==refreshGeneration||updatesPaused)return;
liveStatsOk=false;
liveStatsError=true;
updateLiveStatus();
}).then(function(){
if(generation===refreshGeneration&&!updatesPaused)scheduleRefresh();
});
}
refreshDashboard();

</script>
</body>
</html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    def handle(self):
        """Catch SSL handshake errors so a single bad client doesn't crash the server."""
        try:
            super().handle()
        except (ssl.SSLError, ConnectionError, OSError) as e:
            ts = datetime.datetime.now().strftime("%H:%M:%S")
            print(ts + " SSL/connection error: " + str(e))

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' data:; "
            "connect-src 'self'; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'",
        )
        super().end_headers()

    def do_GET(self):
        self.close_connection = True
        route = _route_path(self.path)
        if route == "/":
            page = build_page()
            self.send_response(200)
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(page.encode("utf-8"))))
            self.end_headers()
            self.wfile.write(page.encode("utf-8"))
        elif route == "/api/stats":
            self._serve_stats()
        elif route == "/api/activity":
            self._serve_activity()
        elif route.startswith("/scavenger_logo."):
            # Serve the logo from a fixed path - no user input involved
            logo = "scavenger_logo.png"
            if os.path.exists(logo):
                with open(logo, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Connection", "close")
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_response(404)
                self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, fmt, *args):
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        print(ts + " " + _sanitize_log_text(fmt % args))

    def _serve_activity(self):
        """Serve the default 30-day daily distinct-paste detection activity."""
        _ensure_detection_index()
        self._send_activity_json(200, collect_activity())

    def _send_activity_json(self, status, payload):
        import json
        data = json.dumps(payload)
        encoded = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _serve_stats(self):
        """Serve /api/stats as JSON for the live-update script."""
        import json
        rows, totals, pio = collect_stats()
        running_sessions = _running_sessions()
        now = time.time()
        sources = []
        active_count = 0
        stale_count = 0
        unknown_count = 0
        for name, raw, pw, sec in rows:
            status = source_status(name)
            if status == "active":
                active_count += 1
            elif status == "stale":
                stale_count += 1
            else:
                unknown_count += 1
            online = status == "active"
            last_ts, last_str = get_last_crawled(name)
            next_str, next_ts, crawling = next_crawl_info(
                name, last_ts, now=now, running_sessions=running_sessions
            )
            sources.append({
                "name": name,
                "display": SOURCE_LABELS.get(name, name),
                "icon": SOURCE_TAGS.get(name, ""),
                "color": SOURCE_COLORS.get(name, ""),
                "raw": raw, "pw": pw, "sec": sec,
                "online": online,
                "status": status,
                "last": last_str,
                "last_ts": last_ts,
                "next": next_str,
                "next_ts": next_ts,
                "crawling": crawling,
            })
        top_types = [{"label": lab, "count": cnt} for lab, cnt in collect_top_types(10)]
        top_denominator = collect_top_total()
        recent = [
            {"ts": mtime, "source": s, "label": l,
             "severity": sev, "confidence": conf,
             "url": paste_url(s, paste_id)}
            for mtime, s, l, _, sev, conf, paste_id in collect_recent(10)
        ]
        summary = build_dashboard_summary(
            totals["raw"], totals["passwords"], totals["sensitive"],
            active_count, len(rows), stale_count, unknown_count
        )
        summary = _apply_detection_summary(summary, collect_detection_daily(ACTIVITY_DAYS))
        data = json.dumps({
            "totals": {"raw": totals["raw"], "pw": totals["passwords"], "sec": totals["sensitive"]},
            "sources": sources,
            "top": top_types,
            "top_total": top_denominator,
            "recent": recent,
            "pio": pio,
            "summary": summary,
        })
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data.encode("utf-8"))))
        self.end_headers()
        self.wfile.write(data.encode("utf-8"))


class _SSLServer(socketserver.ThreadingTCPServer):
    """ThreadingTCPServer that wraps each client connection with SSL individually.

    Unlike wrapping the server socket with SSL, this ensures accept() never blocks
    on a stuck TLS handshake - each connection gets its own 5-second timeout.
    """
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, handler, cert):
        super().__init__(addr, handler)
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(cert)
        self._ssl_ctx = ctx

    def get_request(self):
        sock, addr = self.socket.accept()
        sock.settimeout(5)
        try:
            return self._ssl_ctx.wrap_socket(sock, server_side=True), addr
        except (ssl.SSLError, OSError) as e:
            sock.close()
            raise OSError("SSL handshake failed")


def _ensure_dashboard_cert(cert="logs/dashboard.pem"):
    """Create the dashboard's TLS certificate, including its parent directory."""
    parent = os.path.dirname(cert)
    if parent:
        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as e:
            print("dashboard: cannot create certificate directory " + parent + ": " + str(e))
            return False
    if os.path.exists(cert):
        return True
    tmp = cert + ".tmp." + str(os.getpid())
    try:
        result = subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048",
            "-keyout", tmp, "-out", tmp, "-days", "3650", "-nodes",
            "-subj", "/CN=localhost",
        ], capture_output=True, text=True)
    except FileNotFoundError:
        print("dashboard: openssl not found; install openssl to create " + cert)
        return False
    except OSError as e:
        print("dashboard: failed to launch openssl: " + str(e))
        return False
    if result.returncode != 0 or not os.path.exists(tmp):
        detail = (result.stderr or result.stdout or "").strip()
        message = "dashboard: failed to create TLS certificate"
        if detail:
            message += ": " + detail
        print(message)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    try:
        os.replace(tmp, cert)
    except OSError as e:
        print("dashboard: failed to install TLS certificate: " + str(e))
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False
    return True


def _run():
    cert = "logs/dashboard.pem"
    if not _ensure_dashboard_cert(cert):
        print("dashboard: cannot start HTTPS without a TLS certificate")
        raise SystemExit(1)

    httpd = _SSLServer((HOST, PORT), Handler, cert)

    def _shutdown(sig, frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _shutdown)

    stop_snapshot = threading.Event()
    snapshot_thread = threading.Thread(
        target=_snapshot_loop,
        args=(stop_snapshot,),
        daemon=True,
        name="dashboard-history",
    )
    snapshot_thread.start()

    print("dashboard: https://" + HOST + ":" + str(PORT))
    try:
        while True:
            httpd.handle_request()
    except KeyboardInterrupt:
        stop_snapshot.set()
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        print("\n" + ts + " shutting down dashboard...")
        httpd.server_close()
        sys.exit(0)


if __name__ == "__main__":
    _run()
