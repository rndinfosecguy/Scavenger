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

from classes.utility import (
    ARCHIVE_THRESHOLD,
    DETECTION_DB,
    DetectionStore,
    _decode_sourcegraph_safe_id,
    _split_github_activity_entry,
    _split_huggingface_entry,
    ensure_detection_backfill,
    log as utility_log,
)

PORT = 8080
HOST = "127.0.0.1"
YEAR_SECONDS = 365 * 86400
CACHE_TTL = 15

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
    "pastegg": "https://paste.gg/",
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
_backfill_checked = False
_backfill_check_lock = threading.Lock()
_backfill_thread = None


def _cached(key, builder):
    """Return a cached builder result until CACHE_TTL expires."""
    now = time.monotonic()
    with _scan_lock:
        hit = _scan_cache.get(key)
        if hit and now < hit[0]:
            return hit[1]
    value = builder()
    with _scan_lock:
        _scan_cache[key] = (now + CACHE_TTL, value)
    return value


def count_files(path):
    try:
        return len([f for f in os.listdir(path) if os.path.isfile(os.path.join(path, f))])
    except FileNotFoundError:
        return 0


def count_pastesio_attempts():
    try:
        with sqlite3.connect("logs/tracker.db") as conn:
            return conn.execute("SELECT COUNT(*) FROM tried_pastesio").fetchone()[0]
    except Exception:
        return 0


def count_archived(source, per_archive=ARCHIVE_THRESHOLD):
    """Sum embedded archive counts, falling back to per_archive for legacy zips."""
    count = 0
    legacy = 0
    try:
        entries = os.listdir("archive")
    except FileNotFoundError:
        return 0
    for f in entries:
        if not (f.startswith(source + "_") and f.endswith(".zip")):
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
        with open("logs/" + source + "_last_crawled.txt") as f:
            ts = float(f.read().strip())
        elapsed = time.time() - ts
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
    except (FileNotFoundError, ValueError):
        return (0, "never")


def source_is_online(source):
    """Return True if scraper wrote a last-crawled timestamp within the last hour."""
    ts, _ = get_last_crawled(source)
    if ts == 0:
        return False
    return (time.time() - ts) < 3600


def _scan_detections():
    """Walk password/sensitive dirs once and return (mtime, source, label, filename, paste_id)."""
    entries = []
    for source in SOURCES:
        for key, fixed_label in (("passwords", "email:password"), ("sensitive", None)):
            directory = DATA_DIRS[key] + "/" + source
            try:
                for f in os.listdir(directory):
                    path = os.path.join(directory, f)
                    if not os.path.isfile(path):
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
                            else:
                                label, paste_id = f.rsplit("_", 1)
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
                    entries.append((os.path.getmtime(path), source, label, f, paste_id))
            except FileNotFoundError:
                pass
    return entries


def _detection_snapshot():
    return _cached("detections", _scan_detections)


def _backfill_marker_set():
    if not os.path.exists(DETECTION_DB):
        return False
    try:
        store = DetectionStore(DETECTION_DB)
        try:
            return bool(store.get_meta("backfilled_at"))
        finally:
            store.close()
    except Exception:
        return False


def _run_backfill_thread():
    global _backfill_checked
    try:
        if ensure_detection_backfill():
            _backfill_checked = True
    except Exception as e:
        utility_log("WARN", "detection backfill failed: " + str(e))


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
        store = DetectionStore(DETECTION_DB)
        try:
            if not store.has_rows():
                return None
            if kind == "top":
                return store.top_types(limit)
            return store.recent(limit)
        finally:
            store.close()
    except Exception:
        return None


def collect_top_types(limit=10):
    """Count primary detection labels from SQLite, falling back to files."""
    db_rows = _query_detection_db("top", limit)
    if db_rows is not None:
        return db_rows
    from collections import Counter
    counts = Counter(label for _, _, label, _, _ in _detection_snapshot())
    return counts.most_common(limit)


def collect_recent(limit=10):
    """Return recent primary detections from SQLite, falling back to files.

    Tuple shape: (mtime, source, label, filename, severity, confidence, paste_id).
    """
    db_rows = _query_detection_db("recent", limit)
    if db_rows is not None:
        return [(ts, source, label, "", severity, confidence, paste_id)
                for ts, source, label, severity, confidence, paste_id in db_rows]
    entries = sorted(_detection_snapshot(), key=lambda x: x[0], reverse=True)
    return [(mtime, source, label, filename, None, None, paste_id)
            for mtime, source, label, filename, paste_id in entries[:limit]]


def _collect_stats():
    rows = []
    totals = {"raw": 0, "passwords": 0, "sensitive": 0}

    for source in SOURCES:
        raw = count_files(DATA_DIRS["raw"] + "/" + source) + count_archived(source)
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


def collect_activity():
    """Return daily primary detection counts for the last 30 UTC days."""
    days = 30
    today = datetime.datetime.now(datetime.timezone.utc).date()
    start_date = today - datetime.timedelta(days=days - 1)
    end_date = today + datetime.timedelta(days=1)
    start_ts = datetime.datetime.combine(
        start_date, datetime.time.min, tzinfo=datetime.timezone.utc
    ).timestamp()
    end_ts = datetime.datetime.combine(
        end_date, datetime.time.min, tzinfo=datetime.timezone.utc
    ).timestamp()
    dates = [(start_date + datetime.timedelta(days=i)).isoformat() for i in range(days)]
    counts = {date: 0 for date in dates}
    if os.path.exists(DETECTION_DB):
        try:
            conn = sqlite3.connect(DETECTION_DB)
            try:
                rows = conn.execute(
                    "SELECT date(detected_at, 'unixepoch'), COUNT(*) FROM detections "
                    "WHERE is_primary = 1 AND detected_at >= ? AND detected_at < ? "
                    "GROUP BY 1",
                    (start_ts, end_ts),
                ).fetchall()
            finally:
                conn.close()
            for day, count in rows:
                if day in counts:
                    counts[day] = int(count)
        except Exception:
            pass
    return {
        "metric": "primary_detections_per_day",
        "days": days,
        "updated_at": int(time.time()),
        "buckets": [{"date": date, "count": counts[date]} for date in dates],
    }


def build_page():
    rows, totals, pio = collect_stats()

    def fm(v):
        return f"{v:,}"

    top_types = collect_top_types(10)
    top_total = max((c for _, c in top_types), default=1)
    top_html = ('<div class="top-section panel-top" id="top-section">'
                '<div class="panel-head"><span class="panel-title">Top detected</span>'
                '<span class="panel-meta">by category</span></div>'
                '<div class="panel-body" id="top-body">')
    if top_types:
        for rank, (label, count) in enumerate(top_types, 1):
            bar_pct = count / top_total * 100
            top_html += (
                '<div class="top-row">'
                + '<span class="top-rank">' + str(rank).zfill(2) + '</span>'
                + '<span class="top-label">' + label + '</span>'
                + '<span class="top-bar"><span class="top-fill" style="width: ' + str(bar_pct) + '%;"></span></span>'
                + '<span class="top-count">' + fm(count) + '</span>'
                + '</div>\n'
            )
    else:
        top_html += '<div class="empty">No detections recorded yet.</div>'
    top_html += '</div></div>'

    recent = collect_recent(10)
    recent_html = ('<div class="top-section panel-recent" id="recent-section">'
                   '<div class="panel-head"><span class="panel-title">Recent detections</span>'
                   '<span class="panel-meta">latest first</span></div>'
                   '<div class="panel-body" id="recent-body">')
    if recent:
        for mtime, source, label, _, severity, confidence, paste_id in recent:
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
            if severity:
                severity_html = ('<span class="recent-severity sev-' + str(severity).lower()
                                 + '">' + str(severity).upper() + ' ' + str(confidence) + '</span>')
            else:
                severity_html = '<span class="recent-severity"></span>'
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
                + '<span class="recent-source"><span class="src-mark src-mark-sm" style="--source-color: ' + SOURCE_COLORS.get(source, "var(--muted)") + '">' + SOURCE_TAGS.get(source, "?") + '</span><span class="recent-source-name">' + SOURCE_LABELS.get(source, source) + '</span></span>'
                + severity_html
                + '<span class="recent-label">' + label + '</span>'
                + row_close
            )
    else:
        recent_html += '<div class="empty">No detections recorded yet.</div>'
    recent_html += '</div></div>'

    labels_row = '<div class="src-row src-header"><span class="src-cell src-cell-icon"></span><span class="src-cell src-cell-name">source</span><span class="src-cell src-cell-num raw">raw</span><span class="src-cell src-cell-num pw">pw</span><span class="src-cell src-cell-num sec">sec</span><span class="src-cell src-cell-tail">status</span></div>'

    rows_sorted = sorted(rows, key=lambda r: SOURCE_ORDER.get(r[0], 99))
    sources_rows = ""
    for name, raw, pw, sec in rows_sorted:
        label = SOURCE_LABELS[name]
        online = source_is_online(name)
        row_class = " src-row-offline" if not online else ""
        status_class = "dot-online" if online else "dot-offline"
        status_text = "online" if online else "offline"
        status_dot = ('<span class="' + status_class + '" data-field="state">'
                      + status_text + '</span>')
        _, last_str = get_last_crawled(name)
        tries = ""
        if name == "pastesio":
            tries_hidden = "" if pio else ' style="display: none;"'
            tries = (' <span class="attempts" data-field="tries"' + tries_hidden
                     + ">[" + fm(pio) + " tries]</span>")
        sources_rows += (
            "<div class=\"src-row" + row_class + "\" data-source=\"" + name + "\" style=\"--source-color: " + SOURCE_COLORS.get(name, "var(--muted)") + "\">"
            + "<span class=\"src-cell src-cell-icon\"><span class=\"src-mark\">" + SOURCE_TAGS[name] + "</span></span>"
            + "<span class=\"src-cell src-cell-name\">" + label + tries + "</span>"
            + "<span class=\"src-cell src-cell-num raw\" data-field=\"raw\" data-label=\"raw\">" + fm(raw) + "</span>"
            + "<span class=\"src-cell src-cell-num pw\" data-field=\"pw\" data-label=\"pw\">" + fm(pw) + "</span>"
            + "<span class=\"src-cell src-cell-num sec\" data-field=\"sec\" data-label=\"sec\">" + fm(sec) + "</span>"
            + "<span class=\"src-cell src-cell-tail\">"
            + status_dot
            + "<span class=\"crawled-at\" data-field=\"last\">" + last_str + "</span>"
            + "</span>"
            + "</div>\n"
        )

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
    --bg:         #08090b;
    --panel:      #0c0e10;
    --panel-2:    #101315;
    --ink:        #d4d8cf;
    --ink-bright: #eef2e6;
    --muted:      #767c72;
    --dim:        #4b514a;
    --line:       #1a201b;
    --line-strong:#283029;
    --green:      #a8ff60;
    --cyan:       #72cfe0;
    --violet:     #b7a4ff;
    --amber:      #d9ad63;
    --red:        #e06c75;
  }

  html { background: var(--bg); }
  body {
    font-family: "JetBrains Mono", "Fira Code", "Cascadia Code", "Courier New", monospace;
    background: var(--bg);
    color: var(--ink);
    min-height: 100vh;
    line-height: 1.45;
    padding: 1.6rem 1.2rem 2rem;
    display: flex;
    justify-content: center;
    font-feature-settings: "tnum" 1, "zero" 1;
  }

  body::after {
    content: "";
    position: fixed;
    inset: 0;
    pointer-events: none;
    background: repeating-linear-gradient(
      0deg,
      rgba(255,255,255,0.012) 0px,
      rgba(255,255,255,0.012) 1px,
      transparent 1px,
      transparent 4px
    );
    z-index: 999;
  }

  .app { width: min(1180px, 100%); }

  /* ===== MASTHEAD ===== */
  .masthead {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 1.5rem;
    padding-bottom: 1rem;
    border-bottom: 1px solid var(--line-strong);
  }
  .brand { display: flex; align-items: center; gap: 1rem; min-width: 0; }
  .logo {
    width: 9.5rem;
    height: 3rem;
    background: url("scavenger_logo.png") no-repeat left center;
    background-size: contain;
    flex: 0 0 auto;
  }
  .brand-meta { display: flex; align-items: center; min-width: 0; }
  .eyebrow {
    font-size: .52rem;
    letter-spacing: .16em;
    text-transform: uppercase;
    color: var(--muted);
    white-space: nowrap;
  }
  .masthead-status {
    display: flex;
    align-items: center;
    gap: 1.1rem;
    font-size: .58rem;
    letter-spacing: .04em;
    color: var(--muted);
    white-space: nowrap;
  }
  .last-sync { color: var(--muted); }

  /* ===== READOUT ===== */
  .readout {
    display: grid;
    grid-template-columns: 1.5fr 1fr 1fr;
    border-bottom: 1px solid var(--line-strong);
    margin-bottom: 1.8rem;
  }
  .readout > div { padding-top: 1.2rem; padding-bottom: 1.1rem; }
  .readout-primary { padding-left: 0; }
  .readout-item { border-left: 1px solid var(--line); padding-left: 1.6rem; }
  .readout-label {
    font-size: .55rem;
    text-transform: uppercase;
    letter-spacing: .15em;
    color: var(--muted);
  }
  .readout-value {
    display: flex;
    align-items: flex-end;
    min-height: 3.2rem;
    margin-top: .25rem;
    font-size: 2.2rem;
    font-weight: 700;
    line-height: 1;
    letter-spacing: -.045em;
    color: var(--ink-bright);
    font-variant-numeric: tabular-nums;
  }
  .readout-primary .readout-value { font-size: 3.2rem; }
  .readout-value.raw-num { color: var(--cyan); }
  .readout-value.pw-num { color: var(--green); }
  .readout-value.sec-num { color: var(--violet); }
  .readout-note {
    margin-top: .45rem;
    font-size: .6rem;
    color: var(--muted);
    letter-spacing: .02em;
  }

  /* ===== SOURCE TABLE ===== */
  .src-table {
    border-top: 1px solid var(--line-strong);
    border-bottom: 1px solid var(--line-strong);
    background: rgba(255,255,255,0.01);
  }
  .src-row {
    position: relative;
    display: grid;
    grid-template-columns: 2rem minmax(8rem, 1.25fr) 4.2rem 4.2rem 4.2rem minmax(10rem, 1fr);
    align-items: center;
    column-gap: .8rem;
    padding: .6rem 1rem .6rem .9rem;
    font-size: .74rem;
    transition: background .18s ease;
  }
  .src-row:not(.src-header) { border-top: 1px solid var(--line); }
  .src-header + .src-row { border-top: 0; }
  .src-row:not(.src-header)::before {
    content: "";
    position: absolute;
    left: 0;
    top: .55rem;
    bottom: .55rem;
    width: 2px;
    background: var(--source-color, var(--amber));
    opacity: .5;
    transition: opacity .18s ease;
  }
  .src-row:not(.src-header):not(.src-row-offline)::before {
    background: var(--source-color, var(--green));
    opacity: .85;
  }
  .src-row:hover { background: rgba(255,255,255,0.025); }
  .src-row:hover::before { opacity: 1; }
  .src-header {
    color: var(--dim);
    text-transform: uppercase;
    font-size: .54rem;
    letter-spacing: .13em;
    padding-top: .5rem;
    padding-bottom: .5rem;
    border-bottom: 1px solid var(--line-strong);
  }
  .src-header:hover { background: transparent; }
  .src-header::before { display: none; }

  .src-cell { display: flex; align-items: center; min-width: 0; }
  .src-cell-icon { justify-content: flex-start; }
  .src-mark {
    display: inline-grid;
    place-items: center;
    width: 1.55rem;
    height: 1.55rem;
    border: 1px solid var(--source-color, var(--line-strong));
    background: var(--panel-2);
    color: var(--source-color, var(--muted));
    font-size: .5rem;
    font-weight: 600;
    letter-spacing: .04em;
    line-height: 1;
  }
  .src-cell-name {
    display: flex;
    align-items: baseline;
    gap: .45rem;
    color: var(--ink-bright);
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .src-cell-num {
    justify-content: flex-end;
    font-variant-numeric: tabular-nums;
    font-size: .78rem;
    color: var(--ink);
  }
  .src-cell-num.raw { color: var(--ink-bright); }
  .src-cell-num.pw { color: var(--green); }
  .src-cell-num.sec { color: var(--violet); }
  .src-header .src-cell-num { color: var(--dim); }
  .src-cell-tail {
    justify-content: flex-end;
    gap: .55rem;
    white-space: nowrap;
    overflow: hidden;
  }
  .src-row-offline .src-mark,
  .src-row-offline .src-cell-name,
  .src-row-offline .src-cell-num { opacity: .55; }
  .src-row-offline .src-cell-tail { opacity: .78; }
  .attempts {
    color: var(--dim);
    font-size: .55rem;
    font-weight: 400;
    letter-spacing: .02em;
    white-space: nowrap;
  }
  .dot-online, .dot-offline {
    display: inline-flex;
    align-items: center;
    gap: .35rem;
    font-size: .55rem;
    text-transform: uppercase;
    letter-spacing: .09em;
    white-space: nowrap;
  }
  .dot-online { color: var(--green); }
  .dot-offline { color: var(--amber); }
  .dot-online::before, .dot-offline::before {
    content: "";
    width: 4px;
    height: 4px;
    border-radius: 50%;
    background: currentColor;
    box-shadow: 0 0 5px currentColor;
  }
  .crawled-at {
    min-width: 5.2rem;
    text-align: right;
    font-size: .6rem;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }

  /* ===== ANALYSIS ===== */
  .analysis-grid {
    display: grid;
    grid-template-columns: minmax(0, 1.18fr) minmax(0, .82fr);
    margin-top: 1.9rem;
    border-top: 1px solid var(--line-strong);
    border-bottom: 1px solid var(--line-strong);
    background: var(--panel);
  }
  .top-section { padding: 1rem 1.1rem 1.1rem; min-width: 0; }
  .panel-recent { border-left: 1px solid var(--line-strong); }
  .panel-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: .75rem;
    padding-bottom: .55rem;
    border-bottom: 1px solid var(--line);
  }
  .panel-title {
    display: flex;
    align-items: center;
    font-size: .68rem;
    font-weight: 600;
    letter-spacing: .01em;
    color: var(--ink-bright);
  }
  .panel-meta {
    font-size: .52rem;
    text-transform: uppercase;
    letter-spacing: .1em;
    color: var(--dim);
  }
  .panel-body { padding-top: .25rem; }
  .empty {
    padding: .9rem 0 .3rem;
    color: var(--dim);
    font-size: .62rem;
    letter-spacing: .02em;
  }

  .top-row {
    display: grid;
    grid-template-columns: 1.7rem minmax(6rem, 1fr) minmax(3rem, 1.55fr) 3.1rem;
    align-items: center;
    gap: .55rem;
    padding: .42rem 0;
    font-size: .68rem;
  }
  .top-row + .top-row { border-top: 1px solid rgba(255,255,255,.035); }
  .top-rank { color: var(--dim); font-size: .52rem; letter-spacing: .06em; }
  .top-label {
    color: var(--ink);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .top-bar {
    display: block;
    height: 3px;
    background: rgba(255,255,255,.055);
    overflow: hidden;
  }
  .top-fill {
    display: block;
    height: 100%;
    background: var(--green);
    transition: width .55s cubic-bezier(.2,.7,.2,1);
  }
  .top-count {
    text-align: right;
    color: var(--muted);
    font-size: .62rem;
    font-variant-numeric: tabular-nums;
  }

  .recent-row {
    display: grid;
    grid-template-columns: 4rem 6.5rem 4.4rem minmax(0, 1fr);
    align-items: center;
    gap: .6rem;
    padding: .4rem 0;
    font-size: .68rem;
    color: inherit;
    text-decoration: none;
  }
  .recent-row + .recent-row { border-top: 1px solid rgba(255,255,255,.035); }
  a.recent-row:hover { background: rgba(255,255,255,.025); }
  a.recent-row:hover .recent-label { color: var(--green); }
  .recent-row:focus-visible { outline: 1px solid var(--green); outline-offset: 2px; }
  .recent-time { color: var(--muted); font-size: .58rem; font-variant-numeric: tabular-nums; }
  .recent-severity {
    font-size: .5rem;
    font-weight: 600;
    letter-spacing: .07em;
    white-space: nowrap;
    color: var(--dim);
    font-variant-numeric: tabular-nums;
  }
  .recent-severity.sev-high { color: var(--red); }
  .recent-severity.sev-medium { color: var(--amber); }
  .recent-severity.sev-low { color: var(--muted); }
  .recent-source {
    display: flex;
    align-items: center;
    gap: .4rem;
    min-width: 0;
    color: var(--muted);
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
    color: var(--ink-bright);
    font-weight: 500;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  .src-mark-sm { flex: 0 0 1.25rem; width: 1.25rem; height: 1.25rem; font-size: .42rem; }

  /* ===== FOOTER ===== */
  .footer {
    display: flex;
    justify-content: space-between;
    gap: 1rem;
    margin-top: 1rem;
    padding-top: .7rem;
    border-top: 1px solid var(--line);
    font-size: .52rem;
    letter-spacing: .1em;
    text-transform: uppercase;
    color: var(--dim);
  }

  /* ===== RESPONSIVE ===== */
  @media (max-width: 960px) {
    .analysis-grid { grid-template-columns: 1fr; }
    .panel-recent { border-left: 0; border-top: 1px solid var(--line-strong); }
  }

  @media (max-width: 720px) {
    body { padding: 1rem .7rem 1.5rem; }
    .masthead { flex-wrap: wrap; gap: 1rem; }
    .masthead-status { width: 100%; justify-content: flex-end; gap: .6rem; }
    .readout { grid-template-columns: 1fr 1fr; }
    .readout-primary { grid-column: 1 / -1; padding-bottom: 1rem; }
    .readout-primary .readout-value { font-size: 2.7rem; }
    .readout-value { min-height: 2.6rem; }
    .readout-item { border-left: 0; border-top: 1px solid var(--line); padding-top: .85rem; padding-left: 0; }
    .readout-item + .readout-item { border-left: 1px solid var(--line); padding-left: 1.2rem; }
    .src-header { display: none; }
    .src-table { border-top: 1px solid var(--line-strong); }
    .src-row {
      grid-template-columns: 2rem 1fr 1fr 1fr;
      grid-template-areas:
        "mark name name name"
        "mark raw pw sec"
        "mark tail tail tail";
      row-gap: .3rem;
      column-gap: .45rem;
      padding: .75rem .75rem .7rem .8rem;
    }
    .src-row:not(.src-header)::before { top: .6rem; bottom: .6rem; }
    .src-cell-icon { grid-area: mark; align-self: start; }
    .src-cell-name { grid-area: name; }
    .src-cell-num { justify-content: flex-start; font-size: .7rem; }
    .src-cell-num.raw { grid-area: raw; }
    .src-cell-num.pw { grid-area: pw; }
    .src-cell-num.sec { grid-area: sec; }
    .src-cell-num::before {
      content: attr(data-label);
      margin-right: .35rem;
      color: var(--dim);
      font-size: .48rem;
      letter-spacing: .1em;
      text-transform: uppercase;
    }
    .src-cell-tail { grid-area: tail; justify-content: flex-start; gap: .6rem; }
    .crawled-at { min-width: 0; }
    .top-row {
      grid-template-columns: 1.5rem minmax(0,1fr) 2.5rem;
      grid-template-areas:
        "rank label count"
        ". bar bar";
      row-gap: .25rem;
    }
    .top-rank { grid-area: rank; }
    .top-label { grid-area: label; }
    .top-bar { grid-area: bar; }
    .top-count { grid-area: count; }
    .recent-row {
      grid-template-columns: 3.6rem minmax(0,1fr) auto;
      grid-template-areas:
        "time source severity"
        "label label label";
      row-gap: .1rem;
    }
    .recent-time { grid-area: time; }
    .recent-severity { grid-area: severity; justify-self: end; }
    .recent-source { grid-area: source; }
    .recent-label { grid-area: label; padding-left: 4.1rem; }
  }

  @media (max-width: 480px) {
    .logo { width: 7.5rem; height: 2.4rem; }
    .readout-value { font-size: 1.7rem; min-height: 2.2rem; }
    .readout-primary .readout-value { font-size: 2.4rem; }
    .readout-label, .panel-meta { font-size: .48rem; }
    .top-section { padding: .8rem .75rem .9rem; }
    .footer { flex-direction: column; gap: .3rem; }
  }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: .01ms !important;
      animation-iteration-count: 1 !important;
      transition-duration: .01ms !important;
    }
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
      <span class="last-sync" id="last-sync">last sync</span>
    </div>
  </header>

  <section class="readout" aria-label="Totals">
    <div class="readout-primary">
      <div class="readout-label">Raw pastes</div>
      <div class="readout-value raw-num" id="total-raw">""" + fm(totals["raw"]) + """</div>
      <div class="readout-note">""" + str(len(SOURCES)) + """ sources</div>
    </div>
    <div class="readout-item">
      <div class="readout-label">Email:password</div>
      <div class="readout-value pw-num" id="total-pw">""" + fm(totals["passwords"]) + """</div>
    </div>
    <div class="readout-item">
      <div class="readout-label">Secrets</div>
      <div class="readout-value sec-num" id="total-sec">""" + fm(totals["sensitive"]) + """</div>
    </div>
  </section>

  <section class="inventory" aria-label="Sources">
    <div class="src-table">
""" + labels_row + sources_rows + """
    </div>
  </section>

  <div class="analysis-grid">
""" + top_html + recent_html + """
  </div>

  <footer class="footer">
    <span>Scavenger / localhost:""" + str(PORT) + """</span>
    <span>poll 60s</span>
  </footer>
</div>
<script>
var c=function(x){return x.toLocaleString('en')};
function setField(row,name,value){var el=row.querySelector('[data-field="'+name+'"]');if(el)el.textContent=value;}
function applyTop(top){
var tb=document.getElementById('top-body');
if(!tb)return;
if(!top||!top.length){tb.innerHTML='<div class="empty">No detections recorded yet.</div>';return;}
var max=1;
for(var i=0;i<top.length;i++){if(top[i].count>max)max=top[i].count;}
var h='';
for(var j=0;j<top.length;j++){
var pct=top[j].count/max*100;
var rank=(j+1<10?'0':'')+(j+1);
h+='<div class="top-row"><span class="top-rank">'+rank+'</span><span class="top-label">'+top[j].label+'</span><span class="top-bar"><span class="top-fill" style="width: '+pct+'%;"></span></span><span class="top-count">'+c(top[j].count)+'</span></div>';
}
tb.innerHTML=h;
}
(function f(){
var last=document.getElementById('last-sync');
fetch('/api/stats').then(function(r){return r.json()}).then(function(d){
document.getElementById('total-raw').textContent=c(d.totals.raw);
document.getElementById('total-pw').textContent=c(d.totals.pw);
document.getElementById('total-sec').textContent=c(d.totals.sec);
var I={},D={},C={};
if(d.sources)for(var i=0;i<d.sources.length;i++){
var s=d.sources[i];
I[s.name]=s.icon;D[s.name]=s.display;C[s.name]=s.color;
var row=document.querySelector('[data-source="'+s.name+'"]');
if(!row)continue;
row.classList.toggle('src-row-offline',!s.online);
setField(row,'raw',c(s.raw));
setField(row,'pw',c(s.pw));
setField(row,'sec',c(s.sec));
setField(row,'last',s.last);
var dot=row.querySelector('[data-field="state"]');
if(dot){dot.className=s.online?'dot-online':'dot-offline';dot.textContent=s.online?'online':'offline';}
}
var pio=document.querySelector('[data-source="pastesio"] [data-field="tries"]');
if(pio){pio.textContent='['+c(d.pio)+' tries]';pio.style.display=d.pio?'':'none';}
applyTop(d.top);
var rb=document.getElementById('recent-body');
if(rb){
var recent=d.recent||[];
if(recent.length){
var h='';
for(var j=0;j<recent.length;j++){
var r=recent[j],a=Date.now()/1e3-r.ts;
var t=a<60?'just now':a<3600?Math.floor(a/60)+'m ago':a<86400?Math.floor(a/3600)+'h ago':a<31536000?Math.floor(a/86400)+'d ago':Math.floor(a/31536000)+'y ago';
var mark=I[r.source]?'<span class="src-mark src-mark-sm" style="--source-color:'+(C[r.source]||'var(--muted)')+'">'+I[r.source]+'</span>':'';
var sev='<span class="recent-severity"></span>';
if(r.severity){sev='<span class="recent-severity sev-'+String(r.severity).toLowerCase()+'">'+String(r.severity).toUpperCase()+' '+r.confidence+'</span>';}
var rowOpen=r.url?'<a class="recent-row" href="'+r.url+'" target="_blank" rel="noopener noreferrer">':'<div class="recent-row">';
var rowClose=r.url?'</a>':'</div>';
h+=rowOpen+'<span class="recent-time">'+t+'</span><span class="recent-source">'+mark+'<span class="recent-source-name">'+(D[r.source]||r.source)+'</span></span>'+sev+'<span class="recent-label">'+r.label+'</span>'+rowClose;
}
rb.innerHTML=h;
}else{
rb.innerHTML='<div class="empty">No detections recorded yet.</div>';
}
}
if(last)last.textContent='last sync '+new Date().toLocaleTimeString('en-GB',{hour12:false});
}).catch(function(e){});
setTimeout(f,60000);
})();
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

    def do_GET(self):
        self.close_connection = True
        if self.path == "/":
            page = build_page()
            self.send_response(200)
            self.send_header("Connection", "close")
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(page.encode("utf-8"))))
            self.end_headers()
            self.wfile.write(page.encode("utf-8"))
        elif self.path == "/api/stats":
            self._serve_stats()
        elif self.path.startswith("/api/activity"):
            parsed = urlsplit(self.path)
            if parsed.path == "/api/activity":
                self._serve_activity()
            else:
                self.send_response(404)
                self.end_headers()
        elif self.path.startswith("/scavenger_logo."):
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
        print(ts + " " + fmt % args)

    def _serve_activity(self):
        """Serve daily primary-detection counts without secret values or contents."""
        self._send_activity_json(200, collect_activity())

    def _send_activity_json(self, status, payload):
        import json
        data = json.dumps(payload)
        encoded = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _serve_stats(self):
        """Serve /api/stats as JSON for the live-update script."""
        import json
        rows, totals, pio = collect_stats()
        sources = []
        for name, raw, pw, sec in rows:
            online = source_is_online(name)
            _, last_str = get_last_crawled(name)
            sources.append({
                "name": name,
                "display": SOURCE_LABELS.get(name, name),
                "icon": SOURCE_TAGS.get(name, ""),
                "color": SOURCE_COLORS.get(name, ""),
                "raw": raw, "pw": pw, "sec": sec,
                "online": online,
                "last": last_str,
            })
        top_types = [{"label": lab, "count": cnt} for lab, cnt in collect_top_types(10)]
        recent = [
            {"ts": mtime, "source": s, "label": l,
             "severity": sev, "confidence": conf,
             "url": paste_url(s, paste_id)}
            for mtime, s, l, _, sev, conf, paste_id in collect_recent(10)
        ]
        data = json.dumps({
            "totals": {"raw": totals["raw"], "pw": totals["passwords"], "sec": totals["sensitive"]},
            "sources": sources,
            "top": top_types,
            "recent": recent,
            "pio": pio,
        })
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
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


def _run():
    cert = "logs/dashboard.pem"
    if not os.path.exists(cert):
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", cert,
            "-out", cert, "-days", "3650", "-nodes",
            "-subj", "/CN=localhost",
        ], capture_output=True)

    httpd = _SSLServer((HOST, PORT), Handler, cert)

    def _shutdown(sig, frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _shutdown)

    print("dashboard: https://" + HOST + ":" + str(PORT))
    try:
        while True:
            httpd.handle_request()
    except KeyboardInterrupt:
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        print("\n" + ts + " shutting down dashboard...")
        httpd.server_close()
        sys.exit(0)


if __name__ == "__main__":
    _run()