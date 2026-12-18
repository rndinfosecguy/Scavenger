#!/usr/bin/python

import datetime
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import time
import zipfile
from dataclasses import dataclass, replace
from functools import lru_cache

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    from colorama import Fore, Style
except ImportError:
    class _Fore:
        BLACK = RED = GREEN = YELLOW = BLUE = MAGENTA = CYAN = WHITE = ""
        LIGHTBLACK_EX = LIGHTRED_EX = LIGHTGREEN_EX = LIGHTYELLOW_EX = ""
        LIGHTBLUE_EX = LIGHTMAGENTA_EX = LIGHTCYAN_EX = LIGHTWHITE_EX = ""

    class _Style:
        RESET_ALL = BRIGHT = DIM = NORMAL = ""

    Fore = _Fore()
    Style = _Style()


LOG_LEVELS = {
    "INFO": (Fore.CYAN, "ℹ"),
    "OK": (Fore.GREEN, "✓"),
    "WARN": (Fore.YELLOW, "⚠"),
    "ERROR": (Fore.RED, "✗"),
}

ARCHIVE_CONFIG = "configs/archive.json"
DEFAULT_ARCHIVE_ENABLED = True
ARCHIVE_THRESHOLD = 48000
_archive_settings_cache = (None, DEFAULT_ARCHIVE_ENABLED)
REGEX_PREFIX = "re:"

DETECTION_DB = "logs/detections.db"
DETECTION_BACKFILL_LOCK = "logs/.detections-backfill.lock"
DETECTION_SOURCES = ["pastebin", "pastesio", "github", "dpaste", "pastecode", "gitlab", "ideone", "pastegg"]
SEVERITY_RANK = {"high": 3, "medium": 2, "low": 1}
DETECTION_PROFILES = {
    "private key header": ("high", 98),
    "AWS access key": ("high", 96),
    "GitHub token": ("high", 97),
    "Slack token": ("high", 95),
    "Google API key": ("high", 92),
    "JWT": ("high", 92),
    "Stripe live key": ("high", 96),
    "SendGrid key": ("high", 95),
    "OpenAI key": ("high", 94),
    "Anthropic key": ("high", 94),
    "Discord webhook": ("high", 92),
    "Slack webhook": ("high", 90),
    "GitLab token": ("high", 93),
    "npm token": ("high", 93),
    "database URL": ("high", 90),
    "email:password": ("high", 85),
    "SQL insert sensitive table": ("medium", 68),
    "password assignment": ("medium", 72),
    "API key assignment": ("medium", 72),
    "secret assignment": ("medium", 70),
}
PLACEHOLDER_MARKERS = ("example", "sample", "test", "dummy", "changeme", "your_")


@dataclass(frozen=True)
class Detection:
    category: str
    value: str
    bucket: str
    severity: str
    confidence: int
    label: str
    is_primary: bool = False


def score_detection(category, value, bucket):
    """Return (severity, confidence) for a detection."""
    if category == "keyword":
        if isinstance(value, str) and value.startswith(REGEX_PREFIX):
            severity, confidence = "medium", 55
        else:
            severity, confidence = "low", 40
    else:
        profile = DETECTION_PROFILES.get(category)
        if profile:
            severity, confidence = profile
        elif bucket == "passwords":
            severity, confidence = "high", 75
        else:
            severity, confidence = "medium", 60

    lowered = (value or "").lower()
    if any(marker in lowered for marker in PLACEHOLDER_MARKERS):
        confidence = max(0, confidence - 20)
    return severity, confidence


def detection_label(category, value):
    """Return the display/save label matching the current file naming logic."""
    if category == "email:password":
        return "email:password"
    if category == "keyword":
        return sanitize_filename("keyword_" + value)
    return sanitize_filename(category)


class TransientFetchError(Exception):
    """Raised when a paste fetch failed in a way that should be retried later."""


def is_permanent_http_status(status_code):
    """Return True for HTTP responses that will never succeed on retry."""
    return status_code in (404, 410)


def log(level, message):
    """Print a single colorized, icon-tagged log line."""
    color, icon = LOG_LEVELS[level]
    timestamp = datetime.datetime.now().strftime("%H:%M:%S")
    print(Style.DIM + timestamp + Style.RESET_ALL + " " + color + icon + Style.RESET_ALL + " " + message)


def load_archive_enabled():
    """Return whether archiving is enabled in configs/archive.json."""
    global _archive_settings_cache
    try:
        stat = os.stat(ARCHIVE_CONFIG)
        signature = (stat.st_mtime_ns, stat.st_size)
    except FileNotFoundError:
        return DEFAULT_ARCHIVE_ENABLED
    except OSError as e:
        log("WARN", "cannot read configs/archive.json (" + str(e) + ") - using default")
        return DEFAULT_ARCHIVE_ENABLED

    if _archive_settings_cache[0] == signature:
        return _archive_settings_cache[1]

    try:
        with open(ARCHIVE_CONFIG) as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("top-level value must be an object")
        enabled = cfg.get("enabled", DEFAULT_ARCHIVE_ENABLED)
        if not isinstance(enabled, bool):
            raise ValueError("'enabled' must be true or false")
    except (OSError, json.JSONDecodeError, ValueError) as e:
        log("WARN", "invalid configs/archive.json (" + str(e) + ") - using default")
        enabled = DEFAULT_ARCHIVE_ENABLED

    _archive_settings_cache = (signature, enabled)
    return enabled


def divider(title=""):
    """Print a full-width thin horizontal rule with an optional bright title."""
    width = shutil.get_terminal_size().columns
    if title:
        wrapped = " " + title + " "
        pad = max(0, width - len(wrapped))
        half = pad // 2
        left = Style.DIM + "─" * half + Style.RESET_ALL
        right = Style.DIM + "─" * (pad - half) + Style.RESET_ALL
        print(left + Style.BRIGHT + wrapped + Style.RESET_ALL + right)
    else:
        print(Style.DIM + "─" * width + Style.RESET_ALL)


def banner(lines, width=None):
    """Print a rounded-corner box with centered text lines. Defaults to terminal width."""
    cols = width or shutil.get_terminal_size().columns
    inner = cols - 4
    print(Style.DIM + "╭" + "─" * (cols - 2) + "╮" + Style.RESET_ALL)
    for line in lines:
        clipped = line[:inner]
        left = (inner - len(clipped)) // 2
        right = inner - len(clipped) - left
        print(Style.DIM + "│ " + Style.RESET_ALL + " " * left + Style.BRIGHT + clipped + Style.RESET_ALL + " " * right + Style.DIM + " │" + Style.RESET_ALL)
    print(Style.DIM + "╰" + "─" * (cols - 2) + "╯" + Style.RESET_ALL)


def panel(title, *lines, width=None):
    """Print a rounded-corner box with a title embedded in the top edge. Defaults to terminal width."""
    cols = width or shutil.get_terminal_size().columns
    inner = cols - 4
    head = "╭── " + title + " "
    head_len = len(head)
    pad = cols - head_len - 1
    print(Style.DIM + head + "─" * max(0, pad) + "╮" + Style.RESET_ALL)
    for line in lines:
        clipped = line[:inner]
        print(Style.DIM + "│ " + Style.RESET_ALL + clipped + " " * (inner - len(clipped)) + Style.DIM + " │" + Style.RESET_ALL)
    print(Style.DIM + "╰" + "─" * (cols - 2) + "╯" + Style.RESET_ALL)


PASTE_ID_RE = re.compile(r'^/([A-Za-z0-9]{8})(?:\?.*)?$')

PRECISE_PATTERNS = [
    ("AWS access key", re.compile(r'\b((?:AKIA|ASIA)[0-9A-Z]{16})\b')),
    ("GitHub token", re.compile(r'\b(ghp_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{23,})\b')),
    ("Slack token", re.compile(r'\b(xox[baprs]-[0-9]{10,12}-[0-9A-Za-z-]{10,}-[0-9A-Za-z-]{20,32})\b')),
    ("private key header", re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED |DSA )?PRIVATE KEY-----')),
    ("Google API key", re.compile(r'\b(AIza[0-9A-Za-z_-]{35})\b')),
    ("JWT", re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b')),
    ("Stripe live key", re.compile(r'\b(?:sk|rk)_live_[0-9A-Za-z]{20,}\b')),
    ("SendGrid key", re.compile(r'\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}\b')),
    ("OpenAI key", re.compile(r'\bsk-(?!ant-)(?:proj-)?[A-Za-z0-9_-]{20,}\b')),
    ("Anthropic key", re.compile(r'\bsk-ant-[A-Za-z0-9_-]{20,}\b')),
    ("Discord webhook", re.compile(r'https://discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_-]+')),
    ("Slack webhook", re.compile(r'https://hooks\.slack\.com/services/T[A-Z0-9]+/B[A-Z0-9]+/[A-Za-z0-9]+')),
    ("GitLab token", re.compile(r'\bglpat-[A-Za-z0-9_-]{20,}\b')),
    ("npm token", re.compile(r'\bnpm_[A-Za-z0-9]{36}\b')),
    ("database URL", re.compile(
        r'\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://'
        r'[^:\s/@]+:[^@\s]+@[^/\s]+', re.IGNORECASE)),
    ("SQL insert sensitive table", re.compile(
        r'\binsert\s+into\s+'
        r'(users?|passwords?|credentials?|accounts?|admins?|'
        r'customers?|members?|logins?|sessions?|tokens?|keys?|'
        r'employees?|patients?|payments?|billing|credit_cards?|'
        r'bank_accounts?|addresses?|phones?|profiles?|'
        r'auth|wp_users?|subscriptions?|configurations?|secrets?|'
        r'backups?|dumps?|leaks?|employees?|orders?|transactions?|'
        r'contacts?)'
        r'\b', re.IGNORECASE)),
    ("password assignment", re.compile(r'\b(?:passwd|password)\s*[:=]\s*([^\s,:;@]{12,})', re.IGNORECASE)),
    ("API key assignment", re.compile(r'\bapi[_-]?key\s*[:=]\s*([^\s,:;@]{12,})', re.IGNORECASE)),
    ("secret assignment", re.compile(r'\bsecret\s*[:=]\s*([^\s,:;@]{12,})', re.IGNORECASE)),
]


def short(value, limit=30):
    """Truncate a value for console output, appending a horizontal ellipsis."""
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def sanitize_filename(value, limit=24):
    """Turn an arbitrary matched value into a short, safe filename fragment."""
    cleaned = re.sub(r'[^A-Za-z0-9_.-]', '_', value)
    cleaned = cleaned.strip("._")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip("._")
    return cleaned or "match"


@lru_cache(maxsize=512)
def compile_search_regex(expression):
    """Compile and cache a regex search term."""
    return re.compile(expression)


class ScavUtility:
    EMAIL_REGEX = re.compile(
        r'^(?=.{1,64}@)[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*@[^-][A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*(\.[A-Za-z]{2,})$'
    )

    def check(self, email):
        if self.EMAIL_REGEX.search(email):
            return 1
        else:
            return 0

    def loadSearchTerms(self):
        searchterms = set()
        f = open("configs/searchterms.txt", "r")
        tmpcontent = f.readlines()
        f.close()

        for tmpline in tmpcontent:
            tmpline = tmpline.strip()
            if not tmpline:
                continue
            if tmpline.startswith(REGEX_PREFIX):
                expression = tmpline[len(REGEX_PREFIX):]
                if not expression:
                    log("WARN", "ignoring empty regex search term")
                    continue
                try:
                    pattern = compile_search_regex(expression)
                except re.error as e:
                    log("WARN", "invalid regex search term " + tmpline + " (" + str(e) + ") - skipping")
                    continue
                if pattern.search(""):
                    log("WARN", "regex search term matches empty string - skipping: " + tmpline)
                    continue
            searchterms.add(tmpline)
        return searchterms

    def _scan_content(self, content, search_terms):
        """Return raw (category, value, bucket) matches for each line."""
        matches = []
        seen = set()

        def add(category, value, bucket):
            key = (category, value)
            if key not in seen:
                seen.add(key)
                matches.append((category, value, bucket))

        for line in content:
            line = line.strip()
            if not line:
                continue

            if "@" in line and ":" in line:
                left, sep, right = line.partition(":")
                left = left.strip()
                right = right.strip()
                if sep and left and "@" in left and self.check(left) == 1:
                    password = right.split(" ", 1)[0].split("|", 1)[0]
                    lower_password = password.lower()
                    if (4 <= len(password) <= 40
                            and not password.startswith(("/", "~"))
                            and not lower_password.startswith(("http://", "https://"))):
                        add("email:password", left + ":" + password, "passwords")

            for name, pattern in PRECISE_PATTERNS:
                m = pattern.search(line)
                if m:
                    value = m.group(1) if m.lastindex else m.group(0)
                    add(name, value, "sensitive")

            for search_item in search_terms:
                if search_item.startswith(REGEX_PREFIX):
                    expression = search_item[len(REGEX_PREFIX):]
                    try:
                        pattern = compile_search_regex(expression)
                    except re.error:
                        continue
                    if pattern.search(line):
                        add("keyword", search_item, "sensitive")
                elif search_item in line:
                    add("keyword", search_item, "sensitive")

        return matches

    def analyze_content(self, content, search_terms):
        """Return raw (category, value, bucket) tuples for compatibility."""
        return self._scan_content(content, search_terms)

    def analyze_detections(self, content, search_terms):
        """Return scored Detection objects, marking the primary match."""
        matches = self._scan_content(content, search_terms)
        primary_index = None
        for index, (_category, _value, bucket) in enumerate(matches):
            if bucket == "passwords":
                primary_index = index
                break
        if primary_index is None and matches:
            primary_index = 0

        results = []
        for index, (category, value, bucket) in enumerate(matches):
            severity, confidence = score_detection(category, value, bucket)
            results.append(Detection(
                category=category,
                value=value,
                bucket=bucket,
                severity=severity,
                confidence=confidence,
                label=detection_label(category, value),
                is_primary=(index == primary_index),
            ))
        return results

    def archivepastes(self, directory):
        if not load_archive_enabled():
            return False

        source = os.path.basename(os.path.normpath(directory))
        os.makedirs("archive", exist_ok=True)
        lockpath = os.path.join("archive", ".archive-" + source + ".lock")

        with open(lockpath, "a+") as lock:
            if fcntl is not None:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    log("INFO", "archive already running for " + source + " - skipping")
                    return False

            try:
                try:
                    names = [name for name in os.listdir(directory)
                             if os.path.isfile(os.path.join(directory, name))]
                except FileNotFoundError:
                    return False

                pastecount = len(names)
                if pastecount <= ARCHIVE_THRESHOLD:
                    return False

                stamp = str(time.time())
                archivepath = source + "_" + stamp + "_n" + str(pastecount) + ".zip"
                suffix = 1
                while os.path.exists(archivepath):
                    archivepath = (source + "_" + stamp + "_n" + str(pastecount)
                                   + "_" + str(suffix) + ".zip")
                    suffix += 1
                with zipfile.ZipFile(archivepath, "w", zipfile.ZIP_DEFLATED) as archive:
                    for name in names:
                        filepath = os.path.join(directory, name)
                        try:
                            archive.write(filepath, filepath)
                        except FileNotFoundError:
                            continue
                shutil.move(archivepath, "archive/")
                for name in names:
                    try:
                        os.remove(os.path.join(directory, name))
                    except FileNotFoundError:
                        pass
                log("OK", "archived " + str(pastecount) + " raw paste(s) from " + source)
                return True
            finally:
                if fcntl is not None:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


class DatabaseTracker:
    """SQLite-backed dedup tracker for paste IDs. Handles migration from legacy flat files."""

    def __init__(self, db_path, table="pastes", legacy_log=None):
        self.table = table
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path)
        self.conn.execute("CREATE TABLE IF NOT EXISTS " + table + " (id TEXT PRIMARY KEY)")
        if legacy_log and os.path.exists(legacy_log):
            self._migrate(legacy_log)

    def _migrate(self, path):
        with open(path) as f:
            ids = [line.strip() for line in f if line.strip()]
        for pid in ids:
            self.conn.execute("INSERT OR IGNORE INTO " + self.table + " VALUES (?)", (pid,))
        self.conn.commit()
        os.remove(path)
        log("OK", "migrated " + os.path.basename(path) + " → " + os.path.basename(self.db_path))

    def has(self, paste_id):
        return self.conn.execute("SELECT 1 FROM " + self.table + " WHERE id = ?", (paste_id,)).fetchone() is not None

    def add(self, paste_id):
        self.conn.execute("INSERT OR IGNORE INTO " + self.table + " VALUES (?)", (paste_id,))
        self.conn.commit()


class DetectionStore:
    """SQLite index for scored detections. Separate from the dedup tracker DB."""

    def __init__(self, db_path=None):
        self.db_path = db_path or DETECTION_DB
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS detections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                paste_id TEXT NOT NULL,
                category TEXT NOT NULL,
                value TEXT NOT NULL,
                bucket TEXT NOT NULL,
                label TEXT NOT NULL,
                severity TEXT NOT NULL CHECK(severity IN ('high','medium','low')),
                confidence INTEGER NOT NULL CHECK(confidence BETWEEN 0 AND 100),
                is_primary INTEGER NOT NULL DEFAULT 0,
                detected_at REAL NOT NULL,
                UNIQUE(source, paste_id, category, value, bucket)
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_recent "
            "ON detections(is_primary, detected_at DESC)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_top "
            "ON detections(is_primary, label)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_detections_paste "
            "ON detections(source, paste_id)"
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)"
        )
        self.conn.commit()

    def record_paste(self, source, paste_id, detections, detected_at=None):
        if detected_at is None:
            detected_at = time.time()
        rows = [
            (
                source,
                paste_id,
                d.category,
                d.value,
                d.bucket,
                d.label,
                d.severity,
                int(d.confidence),
                1 if d.is_primary else 0,
                float(detected_at),
            )
            for d in detections
        ]
        if not rows:
            return
        self.conn.executemany(
            """
            INSERT INTO detections
                (source, paste_id, category, value, bucket, label,
                 severity, confidence, is_primary, detected_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source, paste_id, category, value, bucket) DO UPDATE SET
                label = excluded.label,
                severity = excluded.severity,
                confidence = excluded.confidence,
                is_primary = excluded.is_primary,
                detected_at = excluded.detected_at
            """,
            rows,
        )
        self.conn.commit()

    def recent(self, limit=10):
        rows = self.conn.execute(
            "SELECT detected_at, source, label, severity, confidence, paste_id "
            "FROM detections WHERE is_primary = 1 "
            "ORDER BY detected_at DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return rows

    def top_types(self, limit=10):
        rows = self.conn.execute(
            "SELECT label, COUNT(*) AS count FROM detections "
            "WHERE is_primary = 1 GROUP BY label "
            "ORDER BY count DESC, label ASC LIMIT ?",
            (int(limit),),
        ).fetchall()
        return [(label, count) for label, count in rows]

    def has_rows(self):
        return self.conn.execute("SELECT 1 FROM detections LIMIT 1").fetchone() is not None

    def get_meta(self, key):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key, value):
        self.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
            (key, str(value)),
        )
        self.conn.commit()

    def close(self):
        self.conn.close()


_detection_store = None


def get_detection_store():
    global _detection_store
    if _detection_store is None:
        _detection_store = DetectionStore()
    return _detection_store


def record_detections(source, paste_id, detections, detected_at=None):
    """Best-effort detection index write. Never blocks paste saving."""
    try:
        get_detection_store().record_paste(source, paste_id, detections, detected_at)
    except Exception as e:
        log("WARN", "failed to record detections for " + source + " " + paste_id + ": " + str(e))


def _acquire_backfill_lock():
    os.makedirs("logs", exist_ok=True)
    lock = open(DETECTION_BACKFILL_LOCK, "a+")
    if fcntl is not None:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock.close()
            return None
    return lock


def _release_backfill_lock(lock):
    if fcntl is not None:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
    lock.close()


def _count_detection_files():
    total = 0
    for source in DETECTION_SOURCES:
        for base_dir in ("data/files_with_passwords", "data/otherSensitivePastes"):
            directory = os.path.join(base_dir, source)
            try:
                entries = os.listdir(directory)
            except FileNotFoundError:
                continue
            for entry in entries:
                if os.path.isfile(os.path.join(directory, entry)):
                    total += 1
    return total


def _normalize_primary(detections, kind, file_label):
    bucket = "passwords" if kind == "passwords" else "sensitive"
    primary_index = None
    for index, detection in enumerate(detections):
        if detection.bucket == bucket:
            primary_index = index
            break

    if primary_index is not None:
        normalized = []
        for index, detection in enumerate(detections):
            is_primary = index == primary_index
            normalized.append(replace(
                detection,
                is_primary=is_primary,
                label=file_label if is_primary else detection.label,
            ))
        return normalized

    if kind == "passwords":
        category = "email:password"
        value = ""
    elif file_label.startswith("keyword_"):
        category = "keyword"
        value = file_label[len("keyword_"):]
    else:
        category = file_label
        value = file_label

    severity, confidence = score_detection(category, value, bucket)
    fallback = Detection(
        category=category,
        value=value,
        bucket=bucket,
        severity=severity,
        confidence=confidence,
        label=file_label,
        is_primary=True,
    )
    return [replace(detection, is_primary=False) for detection in detections] + [fallback]


def _backfill_into(store, tools, search_terms, verbose=True):
    total = _count_detection_files()
    if verbose:
        log("INFO", "starting detection backfill (" + str(total) + " files)")

    files_seen = 0
    rows_written = 0
    processed = 0
    last_log = time.monotonic()
    for source in DETECTION_SOURCES:
        for kind, base_dir in (
            ("passwords", "data/files_with_passwords"),
            ("sensitive", "data/otherSensitivePastes"),
        ):
            directory = os.path.join(base_dir, source)
            try:
                entries = os.listdir(directory)
            except FileNotFoundError:
                continue

            for entry in entries:
                filepath = os.path.join(directory, entry)
                if not os.path.isfile(filepath):
                    continue

                processed += 1
                try:
                    if kind == "passwords":
                        paste_id = entry
                        file_label = "email:password"
                    elif "_" in entry:
                        file_label, paste_id = entry.rsplit("_", 1)
                    else:
                        file_label = entry
                        paste_id = entry

                    try:
                        with open(filepath, errors="replace") as f:
                            content = f.read()
                        detected_at = os.path.getmtime(filepath)
                    except OSError as e:
                        log("WARN", "failed to read " + filepath + ": " + str(e))
                        continue

                    detections = tools.analyze_detections(content.splitlines(), search_terms)
                    detections = _normalize_primary(detections, kind, file_label)
                    store.record_paste(source, paste_id, detections, detected_at)
                    files_seen += 1
                    rows_written += len(detections)
                finally:
                    now = time.monotonic()
                    if verbose and (processed == total or now - last_log >= 1.0):
                        log("INFO", "backfill progress " + str(processed) + "/" + str(total)
                            + " [" + source + "]")
                        last_log = now
    return files_seen, rows_written


def backfill_detection_index(verbose=True):
    """Force a read-only rescan of existing hit files into the detection store."""
    lock = _acquire_backfill_lock()
    if lock is None:
        return None
    try:
        store = DetectionStore()
        try:
            tools = ScavUtility()
            search_terms = tools.loadSearchTerms()
            files_seen, rows_written = _backfill_into(
                store, tools, search_terms, verbose=verbose
            )
            store.set_meta("backfilled_at", str(time.time()))
            return files_seen, rows_written
        finally:
            store.close()
    finally:
        _release_backfill_lock(lock)


def ensure_detection_backfill(verbose=True):
    """Run the one-time legacy backfill if it has not happened yet."""
    lock = _acquire_backfill_lock()
    if lock is None:
        return False
    try:
        store = DetectionStore()
        try:
            if store.get_meta("backfilled_at"):
                return True
            tools = ScavUtility()
            search_terms = tools.loadSearchTerms()
            files_seen, rows_written = _backfill_into(
                store, tools, search_terms, verbose=verbose
            )
            store.set_meta("backfilled_at", str(time.time()))
            log("OK", "backfilled " + str(files_seen) + " detection file(s), wrote "
                + str(rows_written) + " row(s)")
            return True
        finally:
            store.close()
    finally:
        _release_backfill_lock(lock)


# ---------------------------------------------------------------------------
# Shared helpers for scrapers
# ---------------------------------------------------------------------------

DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"


def mark_crawled(source_name):
    """Write a timestamp recording that a scraper just completed a pass."""
    try:
        with open("logs/" + source_name + "_last_crawled.txt", "w") as f:
            f.write(str(time.time()))
    except OSError:
        pass


def save_paste(source_dir, paste_id, pastepath, content, search_terms):
    """Analyze content and save to appropriate dir. Returns hit count."""
    safe_id = paste_id.replace("/", "--")
    tools = ScavUtility()
    detections = tools.analyze_detections(content.splitlines(), search_terms)
    matches = [(d.category, d.value, d.bucket) for d in detections]

    for category, value, _ in matches:
        log("OK", category + " detected - " + short(value))

    passwords = [m for m in matches if m[2] == "passwords"]
    sensitive = [m for m in matches if m[2] == "sensitive"]
    hitcounter = 0
    if passwords:
        hitcounter = 1
        shutil.copy2(pastepath, "data/files_with_passwords/" + source_dir + "/.")
        log("OK", "credentials saved to data/files_with_passwords/" + source_dir + "/ (" + paste_id + ")")
    elif sensitive:
        hitcounter = 1
        cat, val, _ = sensitive[0]
        if cat == "keyword":
            label = sanitize_filename("keyword_" + val)
        else:
            label = sanitize_filename(cat)
        shutil.copy2(pastepath, "data/otherSensitivePastes/" + source_dir + "/" + label + "_" + safe_id)
        log("OK", "sensitive data saved to data/otherSensitivePastes/" + source_dir + "/ (" + paste_id + ")")

    if detections:
        try:
            detected_at = os.path.getmtime(pastepath)
        except OSError:
            detected_at = None
        record_detections(source_dir, paste_id, detections, detected_at)
    return hitcounter


def setup_signals():
    """Set up SIGINT/SIGTERM handlers so the scraper exits gracefully. Returns a running flag list."""
    flag = [True]
    def handler(sig, frame):
        flag[0] = False
        log("WARN", "shutting down...")
        raise KeyboardInterrupt()
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)
    return flag


def run_scraper(
    source_name,
    session_name,
    archive_url,
    link_re,
    fetch_raw,
    *,
    source_dir=None,
    dedup_table="crawled",
    item_sleep=(5, 10),
    pass_sleep=300,
    backoff_max=900,
    per_pass_session=False,
    verify=True,
):
    """Run an infinite-loop scraper with the standard pattern.

    Parameters
    ----------
    source_name : str          — short source identifier ("pastebin", "github", …)
    session_name : str         — tmux session name for the banner
    archive_url : str          — URL to poll for new links
    link_re : compiled regex   — extracts paste ID from <a href> (group 1)
    fetch_raw : callable(str)  — takes paste_id, returns content string or None
    source_dir : str | None    — override subdirectory under data/raw_pastes/…
    dedup_table : str          — name of the SQLite table to use
    item_sleep : (int, int)    — (min, max) seconds between items
    pass_sleep : int           — seconds between passes
    backoff_max : int          — max exponential backoff seconds
    per_pass_session : bool    — fresh requests.session() each pass?
    verify : bool              — verify TLS certificates? (set False for broken certs like dpaste)
    """
    running = setup_signals()
    if not verify:
        import urllib3
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    tools = ScavUtility()
    search_terms = tools.loadSearchTerms()
    tracked = DatabaseTracker("logs/tracker.db", table=dedup_table)
    sdir = source_dir or source_name
    backoff = 5

    import requests
    ua = {"User-Agent": DEFAULT_UA}

    banner([session_name, "polls " + archive_url,
            str(len(search_terms)) + " search terms loaded · email:password detection always on"])

    def make_session():
        s = requests.session()
        s.headers.update(ua)
        s.verify = verify
        return s

    session = make_session()
    _last_mtime = 0

    while running[0]:
        # Auto-reload search terms if file changed on disk
        try:
            mtime = os.path.getmtime("configs/searchterms.txt")
            if mtime != _last_mtime:
                _last_mtime = mtime
                new_terms = tools.loadSearchTerms()
                search_terms.clear()
                search_terms.update(new_terms)
                log("OK", "reloaded " + str(len(search_terms)) + " search terms (file changed)")
        except OSError:
            pass

        if per_pass_session:
            session = make_session()

        divider(session_name + " pass")
        log("INFO", "checking archive threshold")
        tools.archivepastes("data/raw_pastes/" + sdir)

        try:
            resp = session.get(archive_url, timeout=15)
            if resp.status_code != 200:
                log("WARN", archive_url + " returned " + str(resp.status_code) + " — retrying later")
                if per_pass_session:
                    del session
                time.sleep(backoff)
                backoff = min(backoff * 2, backoff_max)
                continue

            from bs4 import BeautifulSoup, SoupStrainer
            soup = BeautifulSoup(resp.text, 'html.parser', parse_only=SoupStrainer('a'))
            time.sleep(random.randint(3, 6))

            newcounter = 0
            hitcounter = 0
            seen = set()

            for link in soup:
                if not running[0]:
                    break
                href = link.get('href')
                if not href:
                    continue
                m = link_re.match(href)
                if not m:
                    continue
                pid = m.group(1)
                safe_pid = pid.replace("/", "--")
                if pid in seen:
                    continue
                seen.add(pid)

                if tracked.has(pid) or os.path.exists("data/raw_pastes/" + sdir + "/" + safe_pid):
                    continue

                log("INFO", "crawling " + source_name + " " + pid)
                try:
                    try:
                        content = fetch_raw(pid, session)
                    except TransientFetchError as e:
                        log("WARN", source_name + " " + pid + " transient failure: " + str(e) + " - will retry")
                        time.sleep(10)
                        continue

                    if content is None:
                        log("WARN", source_name + " " + pid + " not found - skipping permanently")
                        tracked.add(pid)
                        continue

                    pastepath = "data/raw_pastes/" + sdir + "/" + safe_pid
                    with open(pastepath, "w") as f:
                        f.write(content)
                    tracked.add(pid)
                    newcounter += 1

                    hitcounter += save_paste(sdir, pid, pastepath, content, search_terms)

                    time.sleep(random.randint(*item_sleep))
                except Exception as e:
                    log("ERROR", source_name + " " + pid + " failed: " + str(e))
                    time.sleep(10)
                    continue

            if per_pass_session and running[0]:
                del session

            divider()
            log("OK", "pass complete — crawled " + str(newcounter) + " new, found " + str(hitcounter) + " hit(s)")
            mark_crawled(source_name)
            backoff = 5

            if running[0]:
                log("INFO", "sleeping " + str(pass_sleep) + "s before the next pass")
                remaining = pass_sleep
                while remaining > 0 and running[0]:
                    time.sleep(min(5, remaining))
                    remaining -= 5

        except requests.exceptions.RequestException as e:
            log("ERROR", "request failed: " + str(e))
            log("WARN", "backing off " + str(backoff) + "s")
            if per_pass_session:
                del session
            time.sleep(backoff)
            backoff = min(backoff * 2, backoff_max)
            continue