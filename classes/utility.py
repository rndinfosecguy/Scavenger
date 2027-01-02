#!/usr/bin/python

import base64
import datetime
import json
import os
import random
import re
import shutil
import signal
import sqlite3
import subprocess
import time
import zipfile
from dataclasses import dataclass, replace
from functools import lru_cache

from classes.storage import disk_space_status, maybe_apply_retention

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
DETECTION_SOURCES = ["pastebin", "pastesio", "github", "dpaste", "pastecode", "gitlab", "ideone", "pastegg", "sourcegraph", "huggingface", "github_activity"]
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
PLACEHOLDER_MARKERS = (
    "example", "sample", "test", "dummy", "changeme", "your_", "fixture",
    "fake", "placeholder", "redacted", "opaque", "sentinel",
)
KEYWORD_STRICT_SOURCES = {"sourcegraph", "huggingface", "github_activity"}
MIN_CONFIDENCE_BY_SOURCE = {"sourcegraph": 60, "huggingface": 60, "github_activity": 60}

PLACEHOLDER_VALUE_RE = re.compile(
    r'(?i)(?:exampl|sample|dummy|changeme|your[_-]?|fixtures?|fake|placeholder|'
    r'redacted|opaque|sentinel|hunter2|p4ss|s3cr3t|super[_-]?secret|override|'
    r'012345|123456|abc123|123abc|def456|abcdef|abcdefgh|qwerty|'
    r'(?<![a-z0-9])tests?(?![a-z0-9])|([a-z])\1{7,}|0{8,})'
)
PLACEHOLDER_CONTEXT_RE = re.compile(
    r'(?i)(?:\b(?:examples?|samples?|dummy|changeme|your[_-]?|fixtures?|fake|'
    r'placeholder|redacted|opaque|sentinel|mock(?:s|ed)?|tests?|e2e|'
    r'override|hunter2|p4ss|super[_-]?secret)\b|'
    r'012345|123456|abc123|123abc|def456|abcdef|abcdefgh|qwerty|'
    r'([a-z])\1{7,}|0{8,})'
)
TEST_PATH_RE = re.compile(
    r'(?i)(?:^|[/\\._-])(?:tests?|__tests__|specs?|fixtures?|mocks?|examples?|'
    r'samples?|demos?|e2e|vendor|third[_-]?party|generated)(?:[/\\._-]|$)'
)
DOC_PATH_RE = re.compile(
    r'(?i)(?:^|[/\\._-])(?:docs?|documentation|readme)(?:[/\\._-]|$)'
)
RULE_PATH_RE = re.compile(
    r'(?i)(?:gitleaks(?:[-_.][^/]*)?\.(?:toml|ya?ml|json)|detect[-_]secrets|'
    r'secrets\.baseline|secretlint|trufflehog|regexes?\.ya?ml|'
    r'token_whitelist|allowlist)'
)
GOOGLE_CLIENT_PATH_RE = re.compile(
    r'(?i)(?:google-services\.json|googleservice-info\.plist|firebase_options|'
    r'AndroidManifest\.xml|Info\.plist|analytics(?:\.js)?|firebase|'
    r'(?:^|/)res/values(?:/|$)|'
    r'(?:^|/)(?:android|ios|flutter|react-native|electron|web|frontend|client|desktop)(?:/|$))'
)
GOOGLE_CLIENT_CONTEXT_RE = re.compile(
    r'(?i)(?:FIREBASE_WEB_API_KEY|google-services|GoogleService-Info|'
    r'mobilesdk_app_id|gcm_defaultSenderId|analytics\.js|gtag\()'
)
PEM_START_RE = re.compile(r'-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED |DSA )?PRIVATE KEY-----')
PEM_END_RE = re.compile(r'-----END (?:RSA |EC |OPENSSH |ENCRYPTED |DSA )?PRIVATE KEY-----')
ASSIGNMENT_CATEGORIES = {"password assignment", "API key assignment", "secret assignment"}


@dataclass(frozen=True)
class Detection:
    category: str
    value: str
    bucket: str
    severity: str
    confidence: int
    label: str
    is_primary: bool = False


def _valid_assignment_literal(value, quoted):
    value = (value or "").strip()
    if len(value) < 12 or PLACEHOLDER_VALUE_RE.search(value):
        return False
    if value.startswith(("$", "{", "<", ">", "[", "]", "&")):
        return False
    if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', value):
        if not quoted or value.isupper() or value.islower():
            return False
    classes = sum(bool(re.search(cls, value)) for cls in (r'[a-z]', r'[A-Z]', r'[0-9]', r'[^A-Za-z0-9]'))
    if classes < 2 or len(set(value)) < 4:
        return False
    return True


def _assignment_value(match, line):
    value = None
    quoted = False
    for index, group in enumerate(match.groups()):
        if group is not None:
            value = group
            quoted = index < 2
            break
    if value is None or not _valid_assignment_literal(value, quoted):
        return None
    if not quoted:
        following = line[match.end():match.end() + 1]
        if following and following not in " \t,;)]}\"'":
            return None
    return value.strip()


def _match_value(match):
    if match.lastindex:
        for group in match.groups():
            if group is not None:
                return group
    return match.group(0)


def _has_complete_private_key(text, header=None):
    decoded = text.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")
    for start in PEM_START_RE.finditer(decoded):
        if header is not None and start.group(0) != header:
            continue
        tail = decoded[start.end():start.end() + 16384]
        end = PEM_END_RE.search(tail)
        if not end:
            continue
        lines = [line.strip() for line in tail[:end.start()].splitlines() if line.strip()]
        if not lines:
            continue
        total = 0
        valid = True
        for line in lines:
            if line.startswith(("Proc-Type:", "DEK-Info:")):
                continue
            if re.fullmatch(r'[A-Za-z0-9+/=]+', line):
                total += len(line)
            else:
                valid = False
                break
        if valid and total >= 40:
            return True
    return False


def _valid_jwt(value):
    parts = value.split(".")
    if len(parts) != 3:
        return False
    try:
        header = json.loads(base64.urlsafe_b64decode(parts[0] + "=" * (-len(parts[0]) % 4)))
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except Exception:
        return False
    if not isinstance(header, dict) or not isinstance(payload, dict):
        return False
    algorithm = str(header.get("alg", "")).lower()
    if not algorithm or algorithm == "none":
        return False
    if str(payload.get("sub", "")) == "1234567890" or payload.get("name") == "John Doe":
        return False
    if payload.get("iat") in (1516239022, 1516239022.0):
        return False
    if PLACEHOLDER_VALUE_RE.search(json.dumps(payload)):
        return False
    return True


def _valid_database_url(value):
    match = re.match(r'(?i)^[a-z][a-z0-9+.-]*://([^:]+):([^@]+)@([^/]+)$', value)
    if not match:
        return False
    user, password, host = match.groups()
    lowered = password.lower()
    if any(token in (user + password) for token in ("${", "$", "<", ">", "{", "}")):
        return False
    if PLACEHOLDER_VALUE_RE.search(user) or PLACEHOLDER_VALUE_RE.search(password):
        return False
    if len(password) < 6 or lowered in {
        "pass", "password", "secret", "s3cret", "test", "example",
        "changeme", "dev", "admin", "root", "postgres", "mysql", "redis",
    }:
        return False
    host_lower = host.lower()
    if host_lower in {"host", "hostname", "localhost", "db", "database", "server", "example.com"}:
        return False
    if host_lower.startswith(("localhost", "127.0.0.1", "0.0.0.0", "example.", "db.example")):
        return False
    if "example" in host_lower and ".example" in host_lower:
        return False
    if user.lower() in {"user", "username", "your_user", "your-user"} and password.lower() in {"pass", "password"}:
        return False
    return True


def _keyword_has_context(line):
    stripped = line.lstrip()
    if stripped.startswith(("#", "//", "*", "<!--", "-", "grep ", "rg ")):
        return False
    if re.search(r'\\[bBdDwWsS]|\[\^?[A-Za-z0-9]|regex|pattern', line, re.IGNORECASE):
        return False
    url_match = re.search(
        r'\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^\s"\'`]+',
        line, re.IGNORECASE,
    )
    if url_match and not _valid_database_url(url_match.group(0).rstrip('.,;)')):
        return False
    match = re.search(r'[:=]\s*["\']?([A-Za-z0-9_\-+/=!@%^~]{12,})', line)
    if not match or PLACEHOLDER_VALUE_RE.search(match.group(1)):
        return False
    return True


def _is_google_client_context(path_context, window):
    normalized = (path_context or "").replace("\\", "/")
    variants = (normalized, normalized.replace("--", "/"))
    if any(GOOGLE_CLIENT_PATH_RE.search(item) for item in variants):
        return True
    return bool(GOOGLE_CLIENT_CONTEXT_RE.search(window))


def mark_primary_detections(detections):
    """Return detections with primary flag selected (password first, else first)."""
    primary_index = None
    for index, detection in enumerate(detections):
        if detection.bucket == "passwords":
            primary_index = index
            break
    if primary_index is None and detections:
        primary_index = 0
    return [replace(d, is_primary=(index == primary_index))
            for index, d in enumerate(detections)]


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


class DiskSpaceDeferred(Exception):
    """Raised when work must stop and retry after free disk space recovers."""


def content_size(content):
    if isinstance(content, str):
        return len(content.encode("utf-8", errors="replace"))
    try:
        return len(content)
    except TypeError:
        return 0


def _atomic_write(path, content, mode, encoding=None, errors=None):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp." + str(os.getpid()) + "." + str(time.time_ns())
    try:
        if "b" in mode:
            with open(tmp, mode) as f:
                f.write(content)
        else:
            with open(tmp, mode, encoding=encoding, errors=errors) as f:
                f.write(content)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path, content, encoding="utf-8", errors="replace"):
    _atomic_write(path, content, "w", encoding=encoding, errors=errors)


def atomic_write_bytes(path, content):
    _atomic_write(path, content, "wb")


def is_permanent_http_status(status_code):
    """Return True for HTTP responses that will never succeed on retry."""
    return status_code in (404, 410)


def log(level, message):
    """Print a single colorized, icon-tagged log line."""
    color, icon = LOG_LEVELS[level]
    timestamp = datetime.datetime.now().strftime("%H:%M:%S")
    print(Style.DIM + timestamp + Style.RESET_ALL + " " + color + icon + Style.RESET_ALL + " " + message)


_last_disk_warning = 0.0


def log_startup_storage_notice():
    """Log current filesystem free-space state at process startup."""
    status = disk_space_status()
    if status["level"] == "critical":
        log("ERROR", "low disk space: " + status["summary"]
            + " (below configured minimum thresholds)")
    elif status["level"] == "warn":
        log("WARN", "low disk space: " + status["summary"])
    else:
        log("INFO", "disk free: " + status["summary"])


def disk_space_ok(context="", required_bytes=0):
    """Return False when critical free-space thresholds are breached."""
    global _last_disk_warning
    status = disk_space_status(required_bytes=required_bytes)
    if status["level"] != "critical":
        return True
    now = time.time()
    if now - _last_disk_warning >= 60:
        _last_disk_warning = now
        log("WARN", "low disk space (" + context + "): " + status["summary"]
            + " - pausing writes/fetches")
    return False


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


_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*m")


def _visible_length(text):
    return len(_ANSI_ESCAPE_RE.sub("", text))


def _clip_visible(text, width):
    if width <= 0:
        return ""
    if _visible_length(text) <= width:
        return text
    result = []
    visible = 0
    index = 0
    length = len(text)
    while index < length and visible < width:
        if text[index] == "\x1b":
            match = _ANSI_ESCAPE_RE.match(text, index)
            if match:
                result.append(match.group(0))
                index = match.end()
                continue
        result.append(text[index])
        visible += 1
        index += 1
    result.append(Style.RESET_ALL)
    return "".join(result)


def banner(lines, width=None):
    """Print a rounded-corner box with centered text lines. Defaults to terminal width."""
    cols = width or shutil.get_terminal_size().columns
    inner = cols - 4
    print(Style.DIM + "╭" + "─" * (cols - 2) + "╮" + Style.RESET_ALL)
    for line in lines:
        clipped = _clip_visible(line, inner)
        clipped_len = _visible_length(clipped)
        left = (inner - clipped_len) // 2
        right = inner - clipped_len - left
        print(Style.DIM + "│ " + Style.RESET_ALL + " " * left + Style.BRIGHT + clipped + Style.RESET_ALL + " " * right + Style.DIM + " │" + Style.RESET_ALL)
    print(Style.DIM + "╰" + "─" * (cols - 2) + "╯" + Style.RESET_ALL)


def panel(title, *lines, width=None):
    """Print a rounded-corner box with a title embedded in the top edge. Defaults to terminal width."""
    cols = width or shutil.get_terminal_size().columns
    inner = cols - 4
    head = "╭── " + title + " "
    head_len = _visible_length(head)
    pad = cols - head_len - 1
    print(Style.DIM + head + "─" * max(0, pad) + "╮" + Style.RESET_ALL)
    for line in lines:
        clipped = _clip_visible(line, inner)
        clipped_len = _visible_length(clipped)
        print(Style.DIM + "│ " + Style.RESET_ALL + clipped + " " * max(0, inner - clipped_len) + Style.DIM + " │" + Style.RESET_ALL)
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
    ("OpenAI key", re.compile(
        r'\bsk-(?!ant-)(?:proj-[A-Za-z0-9_-]{20,}|[A-Za-z0-9]{20,})\b')),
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
    ("password assignment", re.compile(
        r"""\b(?:passwd|password)\s*[:=]\s*(?:"([^"\r\n]{12,})"|'([^'\r\n]{12,})'|
        ([A-Za-z0-9_\-+/=!@%^~]{12,}))""",
        re.IGNORECASE | re.VERBOSE)),
    ("API key assignment", re.compile(
        r"""\bapi[_-]?key\s*[:=]\s*(?:"([^"\r\n]{12,})"|'([^'\r\n]{12,})'|
        ([A-Za-z0-9_\-+/=!@%^~]{12,}))""",
        re.IGNORECASE | re.VERBOSE)),
    ("secret assignment", re.compile(
        r"""\bsecret\s*[:=]\s*(?:"([^"\r\n]{12,})"|'([^'\r\n]{12,})'|
        ([A-Za-z0-9_\-+/=!@%^~]{12,}))""",
        re.IGNORECASE | re.VERBOSE)),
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

    def _scan_matches(self, content, search_terms):
        """Return (category, value, bucket, line, line_index) matches per line."""
        matches = []
        seen = set()

        def add(category, value, bucket, line, index):
            key = (category, value)
            if key not in seen:
                seen.add(key)
                matches.append((category, value, bucket, line, index))

        for index, raw_line in enumerate(content):
            line = raw_line.strip()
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
                        add("email:password", left + ":" + password, "passwords", line, index)

            for name, pattern in PRECISE_PATTERNS:
                m = pattern.search(line)
                if m:
                    if name in ASSIGNMENT_CATEGORIES:
                        value = _assignment_value(m, line)
                        if value is None:
                            continue
                    else:
                        value = _match_value(m)
                    add(name, value, "sensitive", line, index)

            for search_item in search_terms:
                if search_item.startswith(REGEX_PREFIX):
                    expression = search_item[len(REGEX_PREFIX):]
                    try:
                        pattern = compile_search_regex(expression)
                    except re.error:
                        continue
                    if pattern.search(line):
                        add("keyword", search_item, "sensitive", line, index)
                elif search_item in line:
                    add("keyword", search_item, "sensitive", line, index)

        return matches

    def _scan_content(self, content, search_terms):
        """Return raw (category, value, bucket) matches for each line."""
        return [(category, value, bucket)
                for category, value, bucket, _line, _index in self._scan_matches(content, search_terms)]

    def analyze_detections(self, content, search_terms, path_context="", strict_keywords=False, min_confidence=0):
        """Return filtered, scored Detection objects, marking the primary match."""
        lines = list(content)
        text = "\n".join(lines)
        raw_matches = self._scan_matches(lines, search_terms)

        normalized = (path_context or "").replace("\\", "/")
        path_variants = (normalized, normalized.replace("--", "/"))
        path_is_test = any(TEST_PATH_RE.search(path) for path in path_variants if path)
        path_is_docs = any(DOC_PATH_RE.search(path) for path in path_variants if path)
        path_is_rules = any(RULE_PATH_RE.search(path) for path in path_variants if path)
        complete_private_key_cache = {}

        results = []
        for category, value, bucket, line, index in raw_matches:
            if path_is_test or path_is_docs or path_is_rules:
                continue
            window = "\n".join(lines[max(0, index - 1):index + 2])

            if category == "private key header":
                if value not in complete_private_key_cache:
                    complete_private_key_cache[value] = _has_complete_private_key(text, value)
                if not complete_private_key_cache[value]:
                    continue
            elif category == "JWT":
                if not _valid_jwt(value):
                    continue
            elif category == "database URL":
                if not _valid_database_url(value):
                    continue

            if PLACEHOLDER_VALUE_RE.search(value):
                continue
            if PLACEHOLDER_CONTEXT_RE.search(window):
                continue

            if category == "keyword":
                if strict_keywords and not _keyword_has_context(line):
                    continue

            severity, confidence = score_detection(category, value, bucket)
            if category == "keyword" and strict_keywords:
                severity, confidence = "medium", 60
            if _is_google_client_context(path_context, window) and (
                    category == "Google API key" or value.lower().startswith("aiza")):
                severity = "low"
                confidence = min(confidence, 45)
            if min_confidence and (confidence < min_confidence or severity == "low"):
                continue

            results.append(Detection(
                category=category,
                value=value,
                bucket=bucket,
                severity=severity,
                confidence=confidence,
                label=detection_label(category, value),
                is_primary=False,
            ))

        return mark_primary_detections(results)

    def archivepastes(self, directory):
        if not load_archive_enabled():
            return False

        source = os.path.basename(os.path.normpath(directory))
        if not disk_space_ok("archive " + source):
            return False
        try:
            os.makedirs("archive", exist_ok=True)
        except OSError as e:
            log("ERROR", "cannot create archive directory: " + str(e))
            return False
        lockpath = os.path.join("archive", ".archive-" + source + ".lock")
        try:
            lock = open(lockpath, "a+")
        except OSError as e:
            log("ERROR", "cannot open archive lock for " + source + ": " + str(e))
            return False

        with lock:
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
                except OSError as e:
                    log("WARN", "cannot list raw directory for " + source + ": " + str(e))
                    return False

                pastecount = len(names)
                if pastecount <= ARCHIVE_THRESHOLD:
                    return False

                stamp = str(time.time())
                archive_name = source + "_" + stamp + "_n" + str(pastecount) + ".zip"
                suffix = 1
                while os.path.exists(os.path.join("archive", archive_name)):
                    archive_name = (source + "_" + stamp + "_n" + str(pastecount)
                                    + "_" + str(suffix) + ".zip")
                    suffix += 1
                target = os.path.join("archive", archive_name)
                tmp = target + ".tmp." + str(os.getpid())
                try:
                    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as archive:
                        for name in names:
                            filepath = os.path.join(directory, name)
                            try:
                                archive.write(filepath, filepath)
                            except FileNotFoundError:
                                continue
                    os.replace(tmp, target)
                except Exception as e:
                    log("ERROR", "archive failed for " + source + ": " + str(e))
                    return False
                finally:
                    try:
                        if os.path.exists(tmp):
                            os.unlink(tmp)
                    except OSError:
                        pass

                delete_errors = 0
                for name in names:
                    try:
                        os.remove(os.path.join(directory, name))
                    except FileNotFoundError:
                        pass
                    except OSError as e:
                        delete_errors += 1
                        if delete_errors == 1:
                            log("WARN", "could not remove raw paste during archive: " + str(e))
                if delete_errors:
                    log("WARN", "archived " + source + " but " + str(delete_errors)
                        + " raw file(s) could not be removed")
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

    def delete_paste(self, source, paste_id):
        self.conn.execute(
            "DELETE FROM detections WHERE source = ? AND paste_id = ?",
            (source, paste_id),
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


def _decode_sourcegraph_safe_id(safe_id):
    if "-----blob--" in safe_id:
        before, path = safe_id.split("-----blob--", 1)
        if "@" in before:
            repository, commit = before.rsplit("@", 1)
            return (repository.replace("--", "/") + "@" + commit
                    + "/-/blob/" + path.replace("--", "/"))
    return safe_id.replace("--", "/")


def _split_huggingface_entry(entry):
    labels = sorted(
        (sanitize_filename(category) for category in DETECTION_PROFILES),
        key=len, reverse=True,
    )
    for label in labels:
        prefix = label + "_"
        if entry.startswith(prefix) and "--blob--main--" in entry[len(prefix):]:
            return label, entry[len(prefix):].replace("--", "/")
    match = re.match(
        r'^(keyword_.+?)_((?:(?:datasets|spaces)--)?[^/]+--[^/]+--blob--main--.*)$',
        entry,
    )
    if match:
        return match.group(1), match.group(2).replace("--", "/")
    parts = entry.rsplit("_", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return entry, entry


def _split_github_activity_entry(entry):
    labels = sorted(
        (sanitize_filename(category) for category in DETECTION_PROFILES),
        key=len, reverse=True,
    )
    for label in labels:
        prefix = label + "_"
        if entry.startswith(prefix) and "--" in entry[len(prefix):]:
            return label, entry[len(prefix):].replace("--", "/")
    match = re.match(
        r'^(keyword_.+?)_([^/]+--[^/]+--(?:commit|issues|pull|blob)--.*)$',
        entry,
    )
    if match:
        return match.group(1), match.group(2).replace("--", "/")
    parts = entry.rsplit("_", 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return entry, entry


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
            except OSError as e:
                log("WARN", "cannot list " + directory + ": " + str(e))
                continue

            for entry in entries:
                filepath = os.path.join(directory, entry)
                if not os.path.isfile(filepath):
                    continue

                processed += 1
                try:
                    if kind == "passwords":
                        file_label = "email:password"
                        if source == "sourcegraph":
                            paste_id = _decode_sourcegraph_safe_id(entry)
                        elif source == "huggingface":
                            paste_id = entry.replace("--", "/")
                        elif source == "github_activity":
                            paste_id = entry.replace("--", "/")
                        else:
                            paste_id = entry
                    elif source == "sourcegraph":
                        match = re.match(
                            r'^(.+?)_([A-Za-z0-9.-]+\.[A-Za-z]{2,}--.*)$', entry
                        )
                        if match:
                            file_label, safe_id = match.groups()
                            paste_id = _decode_sourcegraph_safe_id(safe_id)
                        elif "_" in entry:
                            file_label, paste_id = entry.rsplit("_", 1)
                        else:
                            file_label = entry
                            paste_id = entry
                    elif source == "huggingface":
                        file_label, paste_id = _split_huggingface_entry(entry)
                    elif source == "github_activity":
                        file_label, paste_id = _split_github_activity_entry(entry)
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

                    strict_source = source in KEYWORD_STRICT_SOURCES
                    path_context = (paste_id if strict_source else "")
                    detections = tools.analyze_detections(
                        content.splitlines(),
                        search_terms,
                        path_context=path_context,
                        strict_keywords=strict_source,
                        min_confidence=MIN_CONFIDENCE_BY_SOURCE.get(source, 0),
                    )
                    if strict_source:
                        store.delete_paste(source, paste_id)
                    if strict_source and not detections:
                        files_seen += 1
                        continue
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


CRAWL_INTERVALS = {
    "pastebin": 300,
    "pastesio": 10,
    "github": 240,
    "dpaste": 180,
    "pastecode": 180,
    "gitlab": 240,
    "ideone": 180,
    "pastegg": 180,
    "sourcegraph": 1800,
    "huggingface": 1800,
    "github_activity": 1800,
}
CRAWL_CONFIG_INTERVALS = {
    "sourcegraph": ("configs/code_search.json", 1800),
    "huggingface": ("configs/huggingface.json", 1800),
    "github_activity": ("configs/github_activity.json", 1800),
}
SOURCE_SESSIONS = {
    "pastebin": ("s-pastebin-archive", "s-pastebin-track"),
    "pastesio": ("s-pastesio",),
    "github": ("s-github",),
    "dpaste": ("s-dpaste",),
    "pastecode": ("s-pastecode",),
    "gitlab": ("s-gitlab",),
    "ideone": ("s-ideone",),
    "pastegg": ("s-pastegg",),
    "sourcegraph": ("s-sourcegraph",),
    "huggingface": ("s-huggingface",),
    "github_activity": ("s-github-activity",),
}


def running_tmux_sessions(timeout=2):
    """Return active tmux session names, or None when tmux is unavailable."""
    try:
        result = subprocess.run(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if result.returncode != 0:
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def crawl_interval_seconds(source, running_sessions=None):
    if source == "pastebin":
        if running_sessions is not None:
            if "s-pastebin-archive" in running_sessions:
                return float(CRAWL_INTERVALS["pastebin"])
            if "s-pastebin-track" in running_sessions:
                return 10800.0
        return float(CRAWL_INTERVALS["pastebin"])
    config = CRAWL_CONFIG_INTERVALS.get(source)
    if config:
        path, default = config
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            value = data.get("pass_sleep") if isinstance(data, dict) else None
            if (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and value > 0):
                return float(value)
        except (OSError, ValueError, TypeError):
            pass
        return float(default)
    return float(CRAWL_INTERVALS.get(source, 300))


def _format_wait(seconds):
    seconds = max(0.0, float(seconds))
    if seconds < 60:
        return "<1m"
    minutes = int((seconds + 59) // 60)
    if minutes < 60:
        return str(minutes) + "m"
    hours, rem = divmod(minutes, 60)
    if hours < 24:
        return str(hours) + "h" + (" " + str(rem) + "m" if rem else "")
    days, hours = divmod(hours, 24)
    return str(days) + "d" + (" " + str(hours) + "h" if hours else "")


def next_crawl_info(source, last_ts, now=None, running_sessions=None):
    """Return (display text, sort timestamp, is_crawling_now)."""
    now = time.time() if now is None else float(now)
    sessions = SOURCE_SESSIONS.get(source)
    running = None
    if running_sessions is not None and sessions:
        running = any(session in running_sessions for session in sessions)
    if running is False:
        return "stopped", 0.0, False
    if not last_ts:
        return ("starting up" if running else "never"), 0.0, False
    interval = crawl_interval_seconds(source, running_sessions)
    next_ts = float(last_ts) + interval
    remaining = next_ts - now
    if running and remaining <= 0:
        return "crawling now", next_ts, True
    if remaining <= 0:
        return "due now", next_ts, False
    return "in " + _format_wait(remaining), next_ts, False


def save_paste(source_dir, paste_id, pastepath, content, search_terms,
               path_context=None, detections=None):
    """Analyze content and save to appropriate dir. Returns hit count."""
    safe_id = paste_id.replace("/", "--")
    tools = ScavUtility()
    if path_context is None:
        path_context = paste_id if source_dir in KEYWORD_STRICT_SOURCES else ""
    if detections is None:
        detections = tools.analyze_detections(
            content.splitlines(),
            search_terms,
            path_context=path_context,
            strict_keywords=source_dir in KEYWORD_STRICT_SOURCES,
            min_confidence=MIN_CONFIDENCE_BY_SOURCE.get(source_dir, 0),
        )
    detections = list(detections)
    matches = [(d.category, d.value, d.bucket) for d in detections]

    for category, value, _ in matches:
        log("OK", category + " detected - " + short(value))

    passwords = [m for m in matches if m[2] == "passwords"]
    sensitive = [m for m in matches if m[2] == "sensitive"]
    if (passwords or sensitive) and not disk_space_ok(
            "save_paste " + source_dir, content_size(content)):
        return None
    hitcounter = 0
    if passwords:
        hitcounter = 1
        dest_dir = "data/files_with_passwords/" + source_dir
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copy2(pastepath, dest_dir + "/.")
        log("OK", "credentials saved to data/files_with_passwords/" + source_dir + "/ (" + paste_id + ")")
    elif sensitive:
        hitcounter = 1
        cat, val, _ = sensitive[0]
        if cat == "keyword":
            label = sanitize_filename("keyword_" + val)
        else:
            label = sanitize_filename(cat)
        dest_dir = "data/otherSensitivePastes/" + source_dir
        os.makedirs(dest_dir, exist_ok=True)
        shutil.copy2(pastepath, dest_dir + "/" + label + "_" + safe_id)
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
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, handler)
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

    log_startup_storage_notice()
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
        maybe_apply_retention()
        if not disk_space_ok(session_name + " pass"):
            time.sleep(60)
            continue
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
            disk_blocked = False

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

                if tracked.has(pid):
                    continue

                if not disk_space_ok(source_name + " " + pid):
                    disk_blocked = True
                    break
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

                    if not disk_space_ok(source_name + " " + pid,
                                         content_size(content)):
                        disk_blocked = True
                        break
                    pastepath = "data/raw_pastes/" + sdir + "/" + safe_pid
                    atomic_write_text(pastepath, content)
                    saved = save_paste(sdir, pid, pastepath, content, search_terms)
                    if saved is None:
                        log("WARN", source_name + " " + pid
                            + " deferred: disk space below minimum")
                        try:
                            os.remove(pastepath)
                        except OSError:
                            pass
                        disk_blocked = True
                        break
                    tracked.add(pid)
                    newcounter += 1
                    hitcounter += saved

                    time.sleep(random.randint(*item_sleep))
                except Exception as e:
                    log("ERROR", source_name + " " + pid + " failed: " + str(e))
                    time.sleep(10)
                    continue

            if disk_blocked:
                log("WARN", "pass paused — disk space below minimum; retrying later")
                if per_pass_session and running[0]:
                    del session
                time.sleep(60)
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