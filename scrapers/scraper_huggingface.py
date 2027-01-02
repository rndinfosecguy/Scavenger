#!/usr/bin/python
import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""Hugging Face public repos scraper — unauthenticated models/datasets/Spaces crawler."""
import hashlib
import json
import random
import re
import sqlite3
import time
from urllib.parse import quote

import requests
from classes.utility import (
    DEFAULT_UA, DETECTION_PROFILES, DOC_PATH_RE, KEYWORD_STRICT_SOURCES,
    MIN_CONFIDENCE_BY_SOURCE, RULE_PATH_RE, TEST_PATH_RE, DetectionStore,
    DiskSpaceDeferred, ScavUtility, TransientFetchError, atomic_write_text,
    banner, content_size, divider, log, mark_crawled, mark_primary_detections,
    save_paste, setup_signals, disk_space_ok, log_startup_storage_notice,
    maybe_apply_retention, sanitize_filename,
)

CONFIG_PATH = "configs/huggingface.json"
BASE_URL = "https://huggingface.co"
API_BASE = BASE_URL + "/api"
REPO_TYPES = ("models", "datasets", "spaces")
LIST_SORTS = ("lastModified", "createdAt")
TREE_MODES = ("root_first", "recursive")
RAW_PREFIXES = {"models": "", "datasets": "datasets/", "spaces": "spaces/"}
SAFE_ID_RE = re.compile(r'^[^\x00-\x1f\\:*?"<>|]+$')
ALLOWED_EXTENSIONS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".sh", ".bash", ".zsh", ".rb", ".go",
    ".rs", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".cs", ".php", ".lua",
    ".sql", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
    ".properties", ".env", ".txt", ".md", ".mdx", ".csv", ".tsv", ".ipynb",
    ".pem", ".key", ".tf", ".tfvars", ".vue", ".svelte", ".html", ".htm",
    ".bat", ".ps1", ".pl", ".r", ".scala", ".dart", ".gradle", ".kts",
    ".graphql", ".proto", ".dockerfile",
}
ALLOWED_BASENAME_RE = re.compile(
    r'(?i)^(?:\.env(?:\..*)?|dockerfile(?:\..*)?|makefile|'
    r'config(?:\..*)?|settings(?:\..*)?|credentials?(?:\..*)?|secrets?(?:\..*)?|'
    r'tokens?(?:\..*)?|passwords?(?:\..*)?|docker-compose(?:\..*)?|'
    r'\.npmrc|\.pypirc|\.netrc|\.gitconfig)$'
)
LOW_SIGNAL_BASENAME_RE = re.compile(
    r'(?i)^(?:tokenizer(?:[._-].*)?|special_tokens_map\.json|vocab(?:\..*)?|'
    r'merges\.txt|added_tokens\.json|generation_config\.json|'
    r'preprocessor_config\.json|processor_config\.json|'
    r'sentencepiece\.bpe\.model|spiece\.model|training_args\.bin)$'
)
SENSITIVE_NAME_RE = re.compile(
    r'(?i)(?:\.env|config|secret|credential|token|password|settings|auth|key)'
)
MAX_SAFE_ID_LEN = 180
KNOWN_HIT_LABELS = {sanitize_filename(category) for category in DETECTION_PROFILES}


def _sleep(seconds, running):
    remaining = float(seconds)
    while remaining > 0 and running[0]:
        time.sleep(min(5, remaining))
        remaining -= 5


def _random_sleep(pair, running):
    _sleep(random.uniform(pair[0], pair[1]), running)


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("top-level value must be an object")
    except (FileNotFoundError, json.JSONDecodeError, ValueError) as e:
        log("ERROR", CONFIG_PATH + " missing or invalid: " + str(e))
        raise SystemExit(1)

    repo_types = cfg.get("repo_types", list(REPO_TYPES))
    if (not isinstance(repo_types, list) or not repo_types
            or any(item not in REPO_TYPES for item in repo_types)
            or len(set(repo_types)) != len(repo_types)):
        log("ERROR", CONFIG_PATH + " 'repo_types' must be unique values from models/datasets/spaces")
        raise SystemExit(1)

    def _int(name, default, minimum, maximum=None):
        value = cfg.get(name, default)
        if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
            log("ERROR", CONFIG_PATH + " '" + name + "' must be an integer >= " + str(minimum))
            raise SystemExit(1)
        if maximum is not None:
            value = min(value, maximum)
        return value

    def _sleep_range(name, default):
        value = cfg.get(name, default)
        if (not isinstance(value, list) or len(value) != 2
                or any(not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0 for v in value)
                or value[0] > value[1]):
            log("ERROR", CONFIG_PATH + " '" + name + "' must be [min, max] non-negative numbers")
            raise SystemExit(1)
        return (value[0], value[1])

    list_sorts = cfg.get("list_sorts", list(LIST_SORTS))
    if (not isinstance(list_sorts, list) or not list_sorts
            or any(item not in LIST_SORTS for item in list_sorts)
            or len(set(list_sorts)) != len(list_sorts)):
        log("ERROR", CONFIG_PATH + " 'list_sorts' must be unique values from lastModified/createdAt")
        raise SystemExit(1)

    tree_mode = cfg.get("tree_mode", "root_first")
    if tree_mode not in TREE_MODES:
        log("ERROR", CONFIG_PATH + " 'tree_mode' must be one of " + "/".join(TREE_MODES))
        raise SystemExit(1)

    priority_dirs = cfg.get("priority_dirs", ["app", "src", "scripts", "config", "configs", "notebooks"])
    if (not isinstance(priority_dirs, list)
            or any(not isinstance(item, str) or not item.strip() or "/" in item for item in priority_dirs)):
        log("ERROR", CONFIG_PATH + " 'priority_dirs' must be a list of top-level directory names")
        raise SystemExit(1)

    search_queries = cfg.get("search_queries", [])
    if not isinstance(search_queries, list):
        log("ERROR", CONFIG_PATH + " 'search_queries' must be a list")
        raise SystemExit(1)
    validated_queries = []
    for item in search_queries:
        if (not isinstance(item, dict) or item.get("repo_type") not in REPO_TYPES
                or not isinstance(item.get("search"), str) or not item["search"].strip()):
            log("ERROR", CONFIG_PATH + " 'search_queries' entries need repo_type and search")
            raise SystemExit(1)
        validated_queries.append({"repo_type": item["repo_type"], "search": item["search"].strip()})

    repos_per_type = _int("repos_per_type", 60, 1, 100)
    limits_raw = cfg.get("repo_type_limits", {})
    if not isinstance(limits_raw, dict):
        log("ERROR", CONFIG_PATH + " 'repo_type_limits' must be an object")
        raise SystemExit(1)
    repo_type_limits = {}
    for repo_type in REPO_TYPES:
        value = limits_raw.get(repo_type, repos_per_type)
        if not isinstance(value, int) or isinstance(value, bool) or not 2 <= value <= 100:
            log("ERROR", CONFIG_PATH + " 'repo_type_limits." + repo_type + "' must be an integer 2-100")
            raise SystemExit(1)
        repo_type_limits[repo_type] = value

    skip_lfs = cfg.get("skip_lfs", True)
    if not isinstance(skip_lfs, bool):
        log("ERROR", CONFIG_PATH + " 'skip_lfs' must be true or false")
        raise SystemExit(1)

    return {
        "repo_types": [t for t in repo_types],
        "repos_per_type": repos_per_type,
        "repo_type_limits": repo_type_limits,
        "list_sorts": list_sorts,
        "search_queries": validated_queries,
        "tree_mode": tree_mode,
        "priority_dirs": [item.strip() for item in priority_dirs],
        "max_tree_requests_per_repo": _int("max_tree_requests_per_repo", 3, 1, 20),
        "max_files_per_repo": _int("max_files_per_repo", 40, 1, 500),
        "max_files_per_pass": _int("max_files_per_pass", 100, 1, 1000),
        "max_requests_per_pass": _int("max_requests_per_pass", 320, 1, 10000),
        "max_file_bytes": _int("max_file_bytes", 262144, 1024),
        "request_sleep": _sleep_range("request_sleep", [1, 2]),
        "repo_sleep": _sleep_range("repo_sleep", [2, 4]),
        "pass_sleep": _int("pass_sleep", 1800, 60),
        "rate_limit_margin": _int("rate_limit_margin", 40, 0, 500),
        "rate_limit_window_seconds": _int("rate_limit_window_seconds", 300, 10, 3600),
        "rate_limit_window_max": _int("rate_limit_window_max", 400, 1, 10000),
        "backoff_max": _int("backoff_max", 3600, 60),
        "skip_lfs": skip_lfs,
    }


class HuggingFaceTransientError(TransientFetchError):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class HuggingFaceBudgetExceeded(Exception):
    pass


class HuggingFaceState:
    def __init__(self, path="logs/tracker.db"):
        self.conn = sqlite3.connect(path)
        self.conn.execute("PRAGMA busy_timeout=5000")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS huggingface_repos (
                repo_type TEXT NOT NULL,
                repo_id TEXT NOT NULL,
                last_modified TEXT,
                blocked INTEGER NOT NULL DEFAULT 0,
                last_checked REAL,
                PRIMARY KEY (repo_type, repo_id)
            )
            """
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS huggingface_files (
                repo_type TEXT NOT NULL,
                repo_id TEXT NOT NULL,
                path TEXT NOT NULL,
                oid TEXT NOT NULL,
                paste_id TEXT NOT NULL,
                updated_at REAL,
                PRIMARY KEY (repo_type, repo_id, path)
            )
            """
        )
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS seen_huggingface_values (id TEXT PRIMARY KEY)"
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS huggingface_cursors (
                repo_type TEXT NOT NULL,
                sort TEXT NOT NULL,
                cursor TEXT,
                updated_at REAL,
                PRIMARY KEY (repo_type, sort)
            )
            """
        )
        self.conn.commit()

    def get_repo(self, repo_type, repo_id):
        return self.conn.execute(
            "SELECT last_modified, blocked FROM huggingface_repos "
            "WHERE repo_type = ? AND repo_id = ?",
            (repo_type, repo_id),
        ).fetchone()

    def set_repo(self, repo_type, repo_id, last_modified, blocked=0):
        self.conn.execute(
            """
            INSERT INTO huggingface_repos
                (repo_type, repo_id, last_modified, blocked, last_checked)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(repo_type, repo_id) DO UPDATE SET
                last_modified = excluded.last_modified,
                blocked = excluded.blocked,
                last_checked = excluded.last_checked
            """,
            (repo_type, repo_id, last_modified or "", int(blocked), time.time()),
        )
        self.conn.commit()

    def block_repo(self, repo_type, repo_id, last_modified=None):
        self.conn.execute(
            """
            INSERT INTO huggingface_repos
                (repo_type, repo_id, last_modified, blocked, last_checked)
            VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(repo_type, repo_id) DO UPDATE SET
                blocked = 1,
                last_modified = COALESCE(excluded.last_modified, huggingface_repos.last_modified),
                last_checked = excluded.last_checked
            """,
            (repo_type, repo_id, last_modified, time.time()),
        )
        self.conn.commit()

    def get_repo_files(self, repo_type, repo_id):
        rows = self.conn.execute(
            "SELECT path, oid FROM huggingface_files WHERE repo_type = ? AND repo_id = ?",
            (repo_type, repo_id),
        ).fetchall()
        return {path: oid for path, oid in rows}

    def set_file(self, repo_type, repo_id, path, oid, paste_id):
        self.conn.execute(
            """
            INSERT INTO huggingface_files
                (repo_type, repo_id, path, oid, paste_id, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_type, repo_id, path) DO UPDATE SET
                oid = excluded.oid,
                paste_id = excluded.paste_id,
                updated_at = excluded.updated_at
            """,
            (repo_type, repo_id, path, oid, paste_id, time.time()),
        )
        self.conn.commit()

    def get_cursor(self, repo_type, sort):
        row = self.conn.execute(
            "SELECT cursor FROM huggingface_cursors WHERE repo_type = ? AND sort = ?",
            (repo_type, sort),
        ).fetchone()
        return row[0] if row and row[0] else None

    def set_cursor(self, repo_type, sort, cursor):
        self.conn.execute(
            """
            INSERT INTO huggingface_cursors (repo_type, sort, cursor, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(repo_type, sort) DO UPDATE SET
                cursor = excluded.cursor,
                updated_at = excluded.updated_at
            """,
            (repo_type, sort, cursor, time.time()),
        )
        self.conn.commit()

    def has_value(self, value_hash):
        return self.conn.execute(
            "SELECT 1 FROM seen_huggingface_values WHERE id = ?", (value_hash,)
        ).fetchone() is not None

    def add_value(self, value_hash):
        self.conn.execute(
            "INSERT OR IGNORE INTO seen_huggingface_values (id) VALUES (?)", (value_hash,)
        )
        self.conn.commit()

    def close(self):
        self.conn.close()


class RateLimiter:
    def __init__(self, cfg, running):
        self.cfg = cfg
        self.running = running
        self.remaining = None
        self.reset_at = 0.0
        self.last_request = 0.0
        self.request_times = []
        self.requests = 0
        self.policy_limit = None
        self.policy_window = None

    def start_pass(self):
        self.requests = 0

    def wait(self):
        while True:
            now = time.time()
            window = self.policy_window or self.cfg["rate_limit_window_seconds"]
            self.request_times = [t for t in self.request_times if now - t < window]
            max_window = self.cfg["rate_limit_window_max"]
            if self.policy_limit:
                max_window = min(max_window, max(1, self.policy_limit - self.cfg["rate_limit_margin"]))
            if len(self.request_times) >= max_window:
                wait = self.request_times[0] + window - now + 0.5
                if wait > 0:
                    _sleep(wait, self.running)
                    continue
            break

        if self.remaining is not None and self.remaining <= self.cfg["rate_limit_margin"]:
            now = time.time()
            if self.reset_at > now:
                wait = self.reset_at - now + 1
                log("WARN", "Hugging Face rate limit margin reached - sleeping "
                    + str(int(wait)) + "s")
                _sleep(wait, self.running)
            self.remaining = None

        delay = random.uniform(*self.cfg["request_sleep"])
        target = self.last_request + delay
        if target > time.time():
            _sleep(target - time.time(), self.running)

    def after(self, response):
        raw = response.headers.get("ratelimit") or response.headers.get("RateLimit")
        if raw:
            remaining = re.search(r'\br\s*=\s*(\d+)', raw)
            reset = re.search(r'\bt\s*=\s*(\d+)', raw)
            if remaining:
                self.remaining = int(remaining.group(1))
            if reset:
                self.reset_at = time.time() + int(reset.group(1))
        policy = response.headers.get("ratelimit-policy") or response.headers.get("RateLimit-Policy")
        if policy:
            limit = re.search(r'\bq\s*=\s*(\d+)', policy)
            window = re.search(r'\bw\s*=\s*(\d+)', policy)
            if limit:
                self.policy_limit = int(limit.group(1))
            if window:
                self.policy_window = int(window.group(1))


def _retry_after(response):
    value = response.headers.get("Retry-After")
    if value:
        try:
            return max(1, int(float(value)))
        except ValueError:
            pass
    raw = response.headers.get("ratelimit") or response.headers.get("RateLimit") or ""
    match = re.search(r'\bt\s*=\s*(\d+)', raw)
    if match:
        return max(1, int(match.group(1)))
    return None


def _next_link(response):
    link = response.headers.get("Link") or ""
    for part in link.split(","):
        match = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', part)
        if match:
            return match.group(1)
    return None


def _request(session, url, limiter, running, **kwargs):
    if limiter.requests >= limiter.cfg["max_requests_per_pass"]:
        raise HuggingFaceBudgetExceeded()
    limiter.wait()
    limiter.requests += 1
    limiter.request_times.append(time.time())
    limiter.last_request = time.time()
    try:
        response = session.get(url, timeout=(10, 30), **kwargs)
    except requests.exceptions.RequestException as e:
        raise HuggingFaceTransientError("request failed: " + str(e))
    limiter.after(response)
    return response


def _require_ok(response, what):
    if response.status_code == 429 or response.status_code >= 500:
        raise HuggingFaceTransientError(
            what + " returned HTTP " + str(response.status_code),
            _retry_after(response),
        )
    if response.status_code != 200:
        raise HuggingFaceTransientError(
            what + " returned HTTP " + str(response.status_code),
            _retry_after(response),
        )


def _json(response):
    try:
        return response.json()
    except ValueError as e:
        raise HuggingFaceTransientError("invalid JSON response: " + str(e))


def _repo_items(data):
    if not isinstance(data, list):
        raise HuggingFaceTransientError("unexpected repository list response")
    return [item for item in data
            if isinstance(item, dict) and isinstance(item.get("id"), str)]


def fetch_recent_repos(session, repo_type, sort, cfg, state, limiter, running):
    total_limit = cfg["repo_type_limits"][repo_type]
    per_sort_limit = max(2, total_limit // max(1, len(cfg["list_sorts"])))
    first_limit = max(1, (per_sort_limit + 1) // 2)
    deep_limit = max(0, per_sort_limit - first_limit)
    params = {"sort": sort, "direction": -1, "limit": first_limit}
    response = _request(
        session, API_BASE + "/" + repo_type, limiter, running,
        params=params, headers={"Accept": "application/json"},
    )
    if response.status_code != 200:
        _require_ok(response, "Hugging Face " + repo_type + " list")
    items = _repo_items(_json(response))[:first_limit]
    first_next = _next_link(response)

    saved_cursor = state.get_cursor(repo_type, sort)
    deep_next = None
    if deep_limit and saved_cursor:
        deep_response = _request(
            session, saved_cursor, limiter, running,
            headers={"Accept": "application/json"},
        )
        if deep_response.status_code == 200:
            items.extend(_repo_items(_json(deep_response))[:deep_limit])
            deep_next = _next_link(deep_response)
        elif deep_response.status_code in (400, 404, 410):
            deep_next = None
        else:
            _require_ok(deep_response, "Hugging Face " + repo_type + " cursor list")
    return items, deep_next or first_next


def fetch_search_repos(session, repo_type, search, limit, limiter, running):
    response = _request(
        session, API_BASE + "/" + repo_type, limiter, running,
        params={
            "search": search,
            "sort": "lastModified",
            "direction": -1,
            "limit": min(100, max(1, limit)),
        },
        headers={"Accept": "application/json"},
    )
    if response.status_code != 200:
        _require_ok(response, "Hugging Face " + repo_type + " search")
    return _repo_items(_json(response))


def _normalize_tree_entry(entry, prefix=""):
    path = entry.get("path")
    if prefix and isinstance(path, str) and not path.startswith(prefix + "/"):
        entry = dict(entry)
        entry["path"] = prefix + "/" + path
    return entry


def _tree_url(repo_type, repo_id, subpath=""):
    url = API_BASE + "/" + repo_type + "/" + quote(repo_id, safe="/") + "/tree/main"
    if subpath:
        url += "/" + quote(subpath, safe="/")
    return url


def fetch_tree(session, repo_type, repo_id, cfg, limiter, running, metrics):
    entries = []
    dir_paths = set()
    requests_used = 0
    truncated = False

    def fetch_pages(first_url, params=None, collect_dirs=False, prefix="", missing_ok=False):
        nonlocal requests_used, truncated
        url = first_url
        while url:
            if not running[0]:
                return "interrupted"
            if requests_used >= cfg["max_tree_requests_per_repo"]:
                truncated = True
                return "truncated"
            response = _request(
                session, url, limiter, running, params=params,
                headers={"Accept": "application/json"},
            )
            params = None
            requests_used += 1
            if response.status_code in (404, 410):
                return "missing" if missing_ok else "blocked"
            if response.status_code != 200:
                _require_ok(response, "Hugging Face tree " + repo_id)
            data = _json(response)
            if not isinstance(data, list):
                raise HuggingFaceTransientError("unexpected tree response for " + repo_id)
            for entry in data:
                if not isinstance(entry, dict):
                    continue
                if entry.get("type") == "file":
                    if prefix:
                        entries.append(_normalize_tree_entry(entry, prefix))
                    else:
                        entries.append(entry)
                elif (collect_dirs and entry.get("type") == "directory"
                      and isinstance(entry.get("path"), str)):
                    dir_paths.add(entry["path"])
            url = _next_link(response)
        return "ok"

    if cfg["tree_mode"] == "recursive":
        status = fetch_pages(
            _tree_url(repo_type, repo_id),
            params={"recursive": "true", "expand": "false"},
        )
        metrics["tree_requests"] += requests_used
        if requests_used:
            metrics["trees_fetched"] += 1
        if status == "interrupted":
            return "interrupted", []
        if status == "blocked":
            return "blocked", []
        return ("truncated" if truncated else "ok"), entries

    status = fetch_pages(_tree_url(repo_type, repo_id), collect_dirs=True)
    if status == "blocked":
        metrics["tree_requests"] += requests_used
        return "blocked", []
    if status == "interrupted":
        metrics["tree_requests"] += requests_used
        return "interrupted", []
    for directory in cfg["priority_dirs"]:
        if directory not in dir_paths:
            continue
        if requests_used >= cfg["max_tree_requests_per_repo"]:
            truncated = True
            break
        status = fetch_pages(
            _tree_url(repo_type, repo_id, directory),
            collect_dirs=False,
            prefix=directory,
            missing_ok=True,
        )
        if status == "interrupted":
            metrics["tree_requests"] += requests_used
            return "interrupted", []
        if status == "truncated":
            truncated = True
            break
    metrics["tree_requests"] += requests_used
    if requests_used:
        metrics["trees_fetched"] += 1
    return ("truncated" if truncated else "ok"), entries

def fetch_raw(session, repo_type, repo_id, path, cfg, limiter, running):
    url = (BASE_URL + "/" + RAW_PREFIXES[repo_type]
           + quote(repo_id, safe="/") + "/raw/main/" + quote(path, safe="/"))
    response = _request(session, url, limiter, running, stream=True)
    with response:
        if response.status_code in (404, 410):
            return "blocked", None
        if response.status_code != 200:
            _require_ok(response, "Hugging Face raw " + repo_id + "/" + path)
        length = response.headers.get("Content-Length")
        if length and length.isdigit() and int(length) > cfg["max_file_bytes"]:
            return "too_large", None
        chunks = []
        total = 0
        for chunk in response.iter_content(chunk_size=8192):
            if not chunk:
                continue
            total += len(chunk)
            if total > cfg["max_file_bytes"]:
                return "too_large", None
            chunks.append(chunk)
        data = b"".join(chunks)
    if b"\x00" in data[:512]:
        return "binary", None
    return "ok", data.decode("utf-8", errors="replace")


def paste_id_for(repo_type, repo_id, path):
    prefix = "" if repo_type == "models" else repo_type + "/"
    return prefix + repo_id + "/blob/main/" + path


def _file_extension(path):
    base = path.rsplit("/", 1)[-1].lower()
    if base.startswith(".env"):
        return ".env"
    if base.endswith(".") or "." not in base:
        return ""
    return "." + base.rsplit(".", 1)[-1]


def _file_priority(path):
    base = path.rsplit("/", 1)[-1]
    extension = _file_extension(path)
    if SENSITIVE_NAME_RE.search(base):
        return 0
    if extension in (".ipynb", ".py", ".js", ".ts", ".sh"):
        return 1
    return 2


def is_eligible_file(entry, cfg, repo_type, repo_id):
    path = entry.get("path")
    if not isinstance(path, str) or not path:
        return False
    if cfg.get("skip_lfs", True) and entry.get("lfs") is not None:
        return False
    size = entry.get("size")
    if (not isinstance(size, (int, float)) or isinstance(size, bool)
            or size <= 0 or size > cfg["max_file_bytes"]):
        return False
    if path.startswith("/") or "\\" in path or any(part in ("", ".", "..") for part in path.split("/")):
        return False
    if not SAFE_ID_RE.match(path):
        return False
    base = path.rsplit("/", 1)[-1]
    if LOW_SIGNAL_BASENAME_RE.match(base):
        return False
    extension = _file_extension(path)
    if extension not in ALLOWED_EXTENSIONS and not ALLOWED_BASENAME_RE.match(base):
        return False
    paste_id = paste_id_for(repo_type, repo_id, path)
    if len(paste_id.replace("/", "--")) > MAX_SAFE_ID_LEN:
        return False
    if TEST_PATH_RE.search(paste_id) or DOC_PATH_RE.search(paste_id) or RULE_PATH_RE.search(paste_id):
        return False
    return True


def _entry_oid(entry):
    oid = entry.get("oid")
    if oid:
        return str(oid)
    lfs = entry.get("lfs")
    if isinstance(lfs, dict) and lfs.get("oid"):
        return str(lfs["oid"])
    return ""


def _notebook_text(path, raw_text):
    if not path.lower().endswith(".ipynb"):
        return raw_text
    try:
        notebook = json.loads(raw_text)
        parts = []
        for cell in notebook.get("cells", []):
            source = cell.get("source")
            if isinstance(source, str):
                parts.append(source)
            elif isinstance(source, list):
                parts.extend(str(item) for item in source)
            for output in cell.get("outputs", []) or []:
                text = output.get("text")
                if isinstance(text, str):
                    parts.append(text)
                elif isinstance(text, list):
                    parts.extend(str(item) for item in text)
                data = output.get("data")
                if isinstance(data, dict):
                    plain = data.get("text/plain")
                    if isinstance(plain, str):
                        parts.append(plain)
                    elif isinstance(plain, list):
                        parts.extend(str(item) for item in plain)
        return "\n".join(parts) if parts else raw_text
    except (ValueError, TypeError, AttributeError):
        return raw_text


def _hit_file_matches_paste(name, safe_id):
    if name == safe_id:
        return True
    suffix = "_" + safe_id
    if not name.endswith(suffix):
        return False
    label = name[:-len(suffix)]
    return label in KNOWN_HIT_LABELS or label.startswith("keyword_")


def _remove_old_hits(paste_id, safe_id):
    for base in ("data/files_with_passwords/huggingface",
                 "data/otherSensitivePastes/huggingface"):
        if not os.path.isdir(base):
            continue
        try:
            names = os.listdir(base)
        except OSError:
            continue
        for name in names:
            if _hit_file_matches_paste(name, safe_id):
                try:
                    os.remove(os.path.join(base, name))
                except OSError:
                    pass
    try:
        store = DetectionStore()
        try:
            store.delete_paste("huggingface", paste_id)
        finally:
            store.close()
    except Exception as e:
        log("WARN", "failed to clear old detections for " + paste_id + ": " + str(e))


def process_repo(session, repo_type, repo_item, cfg, tools, search_terms,
                 state, limiter, running, remaining_budget, metrics):
    repo_id = repo_item["id"]
    last_modified = str(repo_item.get("lastModified") or "")
    if repo_item.get("private") is True or repo_item.get("disabled") is True:
        state.block_repo(repo_type, repo_id, last_modified)
        metrics["blocked"] += 1
        return 0, 0, 0, False
    if repo_item.get("gated"):
        state.block_repo(repo_type, repo_id, last_modified)
        metrics["blocked"] += 1
        return 0, 0, 0, False

    status, entries = fetch_tree(session, repo_type, repo_id, cfg, limiter, running, metrics)
    if status == "blocked":
        state.block_repo(repo_type, repo_id, last_modified)
        metrics["blocked"] += 1
        log("WARN", "Hugging Face " + repo_type + " " + repo_id + " blocked/unavailable - skipping")
        return 0, 0, 0, False
    if status == "interrupted":
        return 0, 0, 0, True
    tree_truncated = status == "truncated"
    if tree_truncated:
        log("WARN", "Hugging Face " + repo_type + " " + repo_id
            + " tree truncated at request limit; will retry later")

    known_files = state.get_repo_files(repo_type, repo_id)
    eligible = [entry for entry in entries if is_eligible_file(entry, cfg, repo_type, repo_id)]
    metrics["eligible"] += len(eligible)
    eligible.sort(key=lambda entry: (_file_priority(entry["path"]), entry["path"]))

    unseen = []
    for entry in eligible:
        oid = _entry_oid(entry)
        if not oid:
            continue
        path = entry["path"]
        if known_files.get(path) == oid:
            continue
        unseen.append(entry)
    repo_incomplete = len(unseen) > cfg["max_files_per_repo"]
    selected = unseen[:cfg["max_files_per_repo"]]

    deferred = len(selected) > remaining_budget
    if deferred:
        selected = selected[:remaining_budget]
    if not selected:
        if not tree_truncated:
            state.set_repo(repo_type, repo_id, last_modified, 0)
        return 0, 0, 0, tree_truncated

    newcounter = 0
    hitcounter = 0
    file_requests = 0
    had_write_failure = False
    for entry in selected:
        if not running[0]:
            return newcounter, hitcounter, file_requests, True
        path = entry["path"]
        oid = _entry_oid(entry)
        paste_id = paste_id_for(repo_type, repo_id, path)
        safe_id = paste_id.replace("/", "--")
        if (not SAFE_ID_RE.match(paste_id) or len(safe_id) > MAX_SAFE_ID_LEN):
            log("INFO", "skipping unsupported Hugging Face path " + path)
            metrics["skipped"] += 1
            state.set_file(repo_type, repo_id, path, oid, paste_id)
            continue
        if not disk_space_ok("huggingface " + paste_id):
            raise DiskSpaceDeferred("huggingface disk space below minimum")
        log("INFO", "crawling huggingface " + paste_id)
        file_requests += 1
        try:
            raw_status, raw_text = fetch_raw(
                session, repo_type, repo_id, path, cfg, limiter, running
            )
        except TransientFetchError:
            raise
        if raw_status != "ok":
            log("WARN", "Hugging Face " + paste_id + " skipped (" + raw_status + ")")
            metrics["skipped"] += 1
            old_oid = known_files.get(path)
            if old_oid and old_oid != oid:
                pastepath = "data/raw_pastes/huggingface/" + safe_id
                _remove_old_hits(paste_id, safe_id)
                try:
                    os.remove(pastepath)
                except OSError:
                    pass
            state.set_file(repo_type, repo_id, path, oid, paste_id)
            continue

        if not disk_space_ok("huggingface " + paste_id, content_size(raw_text)):
            raise DiskSpaceDeferred("huggingface disk space below minimum")
        pastepath = "data/raw_pastes/huggingface/" + safe_id
        old_oid = known_files.get(path)
        if old_oid and old_oid != oid:
            _remove_old_hits(paste_id, safe_id)
        try:
            atomic_write_text(pastepath, raw_text, encoding="utf-8", errors="replace")
        except OSError as e:
            log("ERROR", "Hugging Face write failed for " + paste_id + ": " + str(e))
            metrics["skipped"] += 1
            had_write_failure = True
            continue
        newcounter += 1
        metrics["fetched"] += 1
        detection_text = _notebook_text(path, raw_text)
        detections = tools.analyze_detections(
            detection_text.splitlines(),
            search_terms,
            path_context=paste_id,
            strict_keywords="huggingface" in KEYWORD_STRICT_SOURCES,
            min_confidence=MIN_CONFIDENCE_BY_SOURCE.get("huggingface", 0),
        )
        metrics["matched"] += len(detections)
        fresh = []
        fresh_keys = set()
        for detection in detections:
            if detection.category != "keyword":
                key = hashlib.sha256(
                    detection.value.encode("utf-8", errors="replace")
                ).hexdigest()
                if key in fresh_keys or state.has_value(key):
                    metrics["deduped"] += 1
                    continue
                fresh_keys.add(key)
            fresh.append(detection)
        if fresh:
            fresh = mark_primary_detections(fresh)
            saved = save_paste(
                "huggingface", paste_id, pastepath, raw_text, search_terms,
                path_context=paste_id, detections=fresh,
            )
            if saved is None:
                log("WARN", "Hugging Face " + paste_id
                    + " deferred: disk space below minimum")
                try:
                    os.remove(pastepath)
                except OSError:
                    pass
                raise DiskSpaceDeferred("huggingface save deferred")
            hitcounter += saved
            metrics["hits"] += saved
            if saved:
                for key in fresh_keys:
                    state.add_value(key)
        state.set_file(repo_type, repo_id, path, oid, paste_id)

    if deferred or repo_incomplete or tree_truncated or had_write_failure:
        return newcounter, hitcounter, file_requests, True
    state.set_repo(repo_type, repo_id, last_modified, 0)
    return newcounter, hitcounter, file_requests, False


def _new_type_metrics():
    return {
        "listed": 0, "skipped_unchanged": 0, "blocked": 0, "trees_fetched": 0,
        "tree_requests": 0, "eligible": 0, "fetched": 0, "skipped": 0,
        "matched": 0, "deduped": 0, "hits": 0,
    }


def main():
    cfg = load_config()
    running = setup_signals()
    tools = ScavUtility()
    search_terms = tools.loadSearchTerms()
    state = HuggingFaceState()
    limiter = RateLimiter(cfg, running)
    session = requests.session()
    session.headers.update({"User-Agent": DEFAULT_UA})
    os.makedirs("data/raw_pastes/huggingface", exist_ok=True)

    banner(["s-huggingface", "public models/datasets/Spaces (unauthenticated)",
            str(len(search_terms)) + " search terms loaded · "
            + str(len(cfg["repo_types"])) + " repo types · no API keys"])
    log_startup_storage_notice()

    _last_mtime = 0
    backoff = 5
    while running[0]:
        maybe_apply_retention()
        if not disk_space_ok("huggingface pass"):
            _sleep(60, running)
            continue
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

        divider("huggingface pass")
        log("INFO", "checking archive threshold")
        tools.archivepastes("data/raw_pastes/huggingface")

        limiter.start_pass()
        newcounter = 0
        hitcounter = 0
        processed_files = 0
        types_ok = 0
        stop_early = False
        disk_blocked = False
        type_metrics = {repo_type: _new_type_metrics() for repo_type in cfg["repo_types"]}

        for repo_type in cfg["repo_types"]:
            if not running[0] or stop_early:
                break
            if processed_files >= cfg["max_files_per_pass"]:
                break
            type_items = []
            seen_repo_ids = set()
            pending_cursors = []
            try:
                for sort in cfg["list_sorts"]:
                    recent_items, next_cursor = fetch_recent_repos(
                        session, repo_type, sort, cfg, state, limiter, running)
                    pending_cursors.append((sort, next_cursor))
                    for item in recent_items:
                        repo_id = item["id"]
                        if repo_id not in seen_repo_ids:
                            seen_repo_ids.add(repo_id)
                            type_items.append(item)
                for query in cfg["search_queries"]:
                    if query["repo_type"] != repo_type:
                        continue
                    limit = min(cfg["repo_type_limits"][repo_type], 20)
                    for item in fetch_search_repos(
                            session, repo_type, query["search"], limit, limiter, running):
                        repo_id = item["id"]
                        if repo_id not in seen_repo_ids:
                            seen_repo_ids.add(repo_id)
                            type_items.append(item)
            except HuggingFaceBudgetExceeded:
                log("WARN", "request budget reached while listing " + repo_type)
                stop_early = True
                break
            except TransientFetchError as e:
                wait = getattr(e, "retry_after", None) or backoff
                wait = min(max(1, wait), cfg["backoff_max"])
                log("WARN", str(e) + " - backing off " + str(wait) + "s")
                _sleep(wait, running)
                backoff = min(max(backoff, wait) * 2, cfg["backoff_max"])
                continue
            types_ok += 1
            backoff = 5
            tm = type_metrics[repo_type]
            tm["listed"] = len(type_items)
            log("INFO", "found " + str(len(type_items)) + " recent Hugging Face " + repo_type)

            type_complete = True
            for repo_item in type_items:
                if not running[0]:
                    type_complete = False
                    break
                if processed_files >= cfg["max_files_per_pass"]:
                    type_complete = False
                    break
                repo_id = repo_item["id"]
                last_modified = str(repo_item.get("lastModified") or "")
                existing = state.get_repo(repo_type, repo_id)
                if existing:
                    if existing[1]:
                        tm["blocked"] += 1
                        continue
                    if existing[0] and existing[0] == last_modified:
                        tm["skipped_unchanged"] += 1
                        continue
                remaining = cfg["max_files_per_pass"] - processed_files
                try:
                    crawled, hits, requests_made, deferred = process_repo(
                        session, repo_type, repo_item, cfg, tools, search_terms,
                        state, limiter, running, remaining, tm,
                    )
                except DiskSpaceDeferred as e:
                    log("WARN", "Hugging Face " + repo_type + " " + repo_id
                        + " deferred: " + str(e))
                    type_complete = False
                    disk_blocked = True
                    stop_early = True
                    break
                except HuggingFaceBudgetExceeded:
                    log("WARN", "request budget reached while crawling " + repo_type + " " + repo_id)
                    type_complete = False
                    stop_early = True
                    break
                except TransientFetchError as e:
                    type_complete = False
                    wait = getattr(e, "retry_after", None) or backoff
                    wait = min(max(1, wait), cfg["backoff_max"])
                    log("WARN", "Hugging Face " + repo_type + " " + repo_id + ": " + str(e)
                        + " - backing off " + str(wait) + "s")
                    _sleep(wait, running)
                    backoff = min(max(backoff, wait) * 2, cfg["backoff_max"])
                    continue
                except Exception as e:
                    type_complete = False
                    log("ERROR", "Hugging Face " + repo_type + " " + repo_id + " failed: " + str(e))
                    continue
                newcounter += crawled
                hitcounter += hits
                processed_files += requests_made
                backoff = 5
                if deferred:
                    type_complete = False
                    stop_early = True
                    break
                _random_sleep(cfg["repo_sleep"], running)
            if type_complete:
                for sort, next_cursor in pending_cursors:
                    state.set_cursor(repo_type, sort, next_cursor)

        if not running[0]:
            break
        if disk_blocked:
            log("WARN", "pass paused — disk space below minimum; retrying later")
            _sleep(60, running)
            continue
        if types_ok == 0:
            log("WARN", "no Hugging Face repo lists succeeded - backing off " + str(backoff) + "s")
            _sleep(backoff, running)
            backoff = min(backoff * 2, cfg["backoff_max"])
            continue

        for repo_type in cfg["repo_types"]:
            tm = type_metrics[repo_type]
            log("INFO", "stats " + repo_type + ": listed=" + str(tm["listed"])
                + " unchanged=" + str(tm["skipped_unchanged"])
                + " blocked=" + str(tm["blocked"])
                + " trees=" + str(tm["trees_fetched"])
                + " tree_req=" + str(tm["tree_requests"])
                + " eligible=" + str(tm["eligible"])
                + " fetched=" + str(tm["fetched"])
                + " skipped=" + str(tm["skipped"])
                + " matched=" + str(tm["matched"])
                + " deduped=" + str(tm["deduped"])
                + " hits=" + str(tm["hits"]))
        log("INFO", "requests_used=" + str(limiter.requests)
            + " rate_remaining=" + str(limiter.remaining))
        divider()
        log("OK", "pass complete — crawled " + str(newcounter) + " new, found "
            + str(hitcounter) + " hit(s)")
        mark_crawled("huggingface")
        backoff = 5
        log("INFO", "sleeping " + str(cfg["pass_sleep"]) + "s before the next pass")
        _sleep(cfg["pass_sleep"], running)

    state.close()


if __name__ == "__main__":
    main()
