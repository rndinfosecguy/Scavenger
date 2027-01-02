#!/usr/bin/python
import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""GitHub public activity scraper — events, issues/PRs, optional code search (API)."""
import hashlib
import json
import random
import re
import time
from urllib.parse import quote

import requests
from classes.utility import (
    DEFAULT_UA, KEYWORD_STRICT_SOURCES, MIN_CONFIDENCE_BY_SOURCE, DatabaseTracker,
    ScavUtility, TransientFetchError, atomic_write_text, banner, content_size,
    divider, log, mark_crawled, mark_primary_detections, save_paste,
    setup_signals, disk_space_ok, log_startup_storage_notice,
    maybe_apply_retention,
)

CONFIG_PATH = "configs/github_activity.json"
API_BASE = "https://api.github.com"
RAW_BASE = "https://raw.githubusercontent.com"
SAFE_ID_RE = re.compile(r'^[^\x00-\x1f\\:*?"<>|]+$')
MAX_SAFE_ID_LEN = 180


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

    token = cfg.get("token", "")
    if token is None:
        token = ""
    if not isinstance(token, str):
        log("ERROR", CONFIG_PATH + " 'token' must be a string (empty for unauthenticated)")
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

    def _string_list(name):
        value = cfg.get(name, [])
        if not isinstance(value, list) or any(not isinstance(item, str) or not item.strip() for item in value):
            log("ERROR", CONFIG_PATH + " '" + name + "' must be a list of non-empty strings")
            raise SystemExit(1)
        return [item.strip() for item in value]

    include_comments = cfg.get("include_comments", True)
    if not isinstance(include_comments, bool):
        log("ERROR", CONFIG_PATH + " 'include_comments' must be true or false")
        raise SystemExit(1)

    return {
        "token": token.strip(),
        "max_events": _int("max_events", 100, 1, 300),
        "max_event_pages": _int("max_event_pages", 1, 1, 5),
        "max_commits_per_push": _int("max_commits_per_push", 2, 1, 20),
        "max_commits_per_pass": _int("max_commits_per_pass", 10, 1, 100),
        "max_files_per_commit": _int("max_files_per_commit", 20, 1, 300),
        "search_queries": _string_list("search_queries"),
        "max_results_per_query": _int("max_results_per_query", 5, 1, 100),
        "include_comments": include_comments,
        "code_search_queries": _string_list("code_search_queries"),
        "max_requests_per_pass": _int("max_requests_per_pass", 25, 1, 5000),
        "max_file_bytes": _int("max_file_bytes", 262144, 1024),
        "request_sleep": _sleep_range("request_sleep", [2, 4]),
        "search_sleep": _sleep_range("search_sleep", [7, 12]),
        "pass_sleep": _int("pass_sleep", 1800, 60),
        "rate_limit_margin": _int("rate_limit_margin", 3, 0, 100),
        "backoff_max": _int("backoff_max", 3600, 60),
    }


class GitHubTransientError(TransientFetchError):
    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class GitHubBudgetExceeded(Exception):
    pass


class GitHubPermanentError(Exception):
    pass


def _next_link(response):
    link = response.headers.get("Link") or ""
    for part in link.split(","):
        match = re.search(r'<([^>]+)>\s*;\s*rel="?next"?', part)
        if match:
            return match.group(1)
    return None


def _truncate_utf8(text, max_bytes):
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", errors="ignore")


class GitHubRateLimiter:
    def __init__(self, cfg, running):
        self.cfg = cfg
        self.running = running
        self.remaining = {}
        self.reset = {}
        self.last_request = {}
        self.requests = 0

    def start_pass(self):
        self.requests = 0

    def _pace(self, resource):
        pace = self.cfg["search_sleep"] if resource == "search" else self.cfg["request_sleep"]
        delay = random.uniform(pace[0], pace[1])
        last = self.last_request.get(resource, 0.0)
        target = last + delay
        if target > time.time():
            _sleep(target - time.time(), self.running)
        now = time.time()
        self.last_request[resource] = now
        self.requests += 1

    def before(self, resource):
        if self.requests >= self.cfg["max_requests_per_pass"]:
            raise GitHubBudgetExceeded()
        remaining = self.remaining.get(resource)
        reset = self.reset.get(resource, 0.0)
        if remaining is not None and remaining <= self.cfg["rate_limit_margin"] and reset > time.time():
            wait = reset - time.time() + 1
            log("WARN", "GitHub " + resource + " rate limit margin reached - sleeping "
                + str(int(wait)) + "s")
            _sleep(wait, self.running)
            self.remaining[resource] = None
        self._pace(resource)

    def after(self, response, resource):
        remaining = response.headers.get("X-RateLimit-Remaining")
        reset = response.headers.get("X-RateLimit-Reset")
        if remaining is not None and remaining.isdigit():
            self.remaining[resource] = int(remaining)
        if reset is not None and reset.isdigit():
            self.reset[resource] = float(int(reset))


def _retry_after(response):
    value = response.headers.get("Retry-After")
    if value:
        try:
            return max(1, int(float(value)))
        except ValueError:
            pass
    reset = response.headers.get("X-RateLimit-Reset")
    if reset and reset.isdigit():
        return max(1, int(float(reset) - time.time()))
    return None


def _request(session, url, limiter, running, resource="core", **kwargs):
    limiter.before(resource)
    try:
        response = session.get(url, timeout=(10, 30), **kwargs)
    except requests.exceptions.RequestException as e:
        raise GitHubTransientError("request failed: " + str(e))
    limiter.after(response, resource)
    return response


def _headers(limit_override=None):
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if limit_override:
        headers["Accept"] = limit_override
    return headers


def _json(response):
    try:
        return response.json()
    except ValueError as e:
        raise GitHubTransientError("invalid JSON response: " + str(e))


def _check_response(response, what):
    status = response.status_code
    if status == 200:
        return
    if status in (400, 404, 410, 422):
        raise GitHubPermanentError(what + " returned HTTP " + str(status))
    if status in (401, 403) and response.headers.get("X-RateLimit-Remaining") == "0":
        raise GitHubTransientError(what + " rate limited", _retry_after(response))
    if status == 429 or status >= 500:
        raise GitHubTransientError(what + " returned HTTP " + str(status), _retry_after(response))
    if status in (401, 403):
        raise GitHubTransientError(what + " returned HTTP " + str(status), _retry_after(response))
    raise GitHubTransientError(what + " returned HTTP " + str(status), _retry_after(response))


def _api_get_json(session, path, limiter, running, resource="core", params=None, headers=None, allow_not_found=False):
    response = _request(
        session, API_BASE + path, limiter, running, resource=resource,
        params=params, headers=headers or _headers(),
    )
    if response.status_code in (404, 410) and allow_not_found:
        return None
    _check_response(response, "GitHub API " + path)
    return _json(response)


def fetch_events(session, cfg, limiter, running):
    events = []
    per_page = min(100, cfg["max_events"])
    for page in range(1, cfg["max_event_pages"] + 1):
        params = {"per_page": per_page, "page": page}
        data = _api_get_json(
            session, "/events", limiter, running, params=params,
            headers=_headers(),
        )
        if not isinstance(data, list):
            break
        events.extend(item for item in data if isinstance(item, dict))
        if len(events) >= cfg["max_events"] or len(data) < per_page:
            break
    return events[:cfg["max_events"]]


def fetch_commit(session, repo, sha, limiter, running, cfg):
    path = "/repos/" + quote(repo, safe="/") + "/commits/" + quote(sha, safe="")
    data = _api_get_json(
        session, path, limiter, running, resource="core", allow_not_found=True
    )
    if not isinstance(data, dict):
        return None
    patches = []
    for item in (data.get("files") or [])[:cfg["max_files_per_commit"]]:
        if not isinstance(item, dict):
            continue
        patch = item.get("patch")
        if isinstance(patch, str) and patch:
            patches.append(patch)
    if not patches:
        return None
    return "\n".join(patches)


def _paste_id_from_html_url(html_url, fallback):
    if isinstance(html_url, str) and html_url.startswith("https://github.com/"):
        rel = html_url[len("https://github.com/"):].split("?", 1)[0].split("#", 1)[0].strip("/")
        if rel:
            return rel
    return fallback


def search_issues(session, query, cfg, limiter, running):
    data = _api_get_json(
        session, "/search/issues", limiter, running, resource="search",
        params={
            "q": query,
            "sort": "updated",
            "order": "desc",
            "per_page": min(100, cfg["max_results_per_query"]),
        },
        headers=_headers(),
    )
    if not isinstance(data, dict):
        return []
    items = data.get("items") or []
    return [item for item in items if isinstance(item, dict)][:cfg["max_results_per_query"]]


def fetch_issue_comments(session, repo, number, limiter, running):
    path = "/repos/" + quote(repo, safe="/") + "/issues/" + str(number) + "/comments"
    url = API_BASE + path
    params = {"per_page": 100}
    comments = []
    for _page in range(10):
        response = _request(
            session, url, limiter, running, resource="core",
            params=params, headers=_headers(),
        )
        if response.status_code in (404, 410):
            return comments
        if response.status_code != 200:
            _check_response(response, "GitHub issue comments")
        data = _json(response)
        if not isinstance(data, list):
            break
        comments.extend(
            item.get("body") for item in data
            if isinstance(item, dict) and isinstance(item.get("body"), str)
        )
        next_url = _next_link(response)
        if not next_url:
            break
        url = next_url
        params = None
    return comments


def search_code(session, query, cfg, limiter, running):
    data = _api_get_json(
        session, "/search/code", limiter, running, resource="search",
        params={
            "q": query,
            "sort": "indexed",
            "order": "desc",
            "per_page": min(100, cfg["max_results_per_query"]),
        },
        headers=_headers(),
    )
    if not isinstance(data, dict):
        return []
    items = data.get("items") or []
    return [item for item in items if isinstance(item, dict)][:cfg["max_results_per_query"]]


def fetch_raw_text(session, repo, sha, path, cfg, limiter, running):
    url = (RAW_BASE + "/" + quote(repo, safe="/") + "/" + quote(sha, safe="")
           + "/" + quote(path, safe="/"))
    response = _request(session, url, limiter, running, resource="raw", stream=True)
    with response:
        if response.status_code in (404, 410):
            return "blocked", None
        if response.status_code != 200:
            _check_response(response, "GitHub raw")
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


def _safe_paste_id(paste_id):
    if not paste_id or len(paste_id.replace("/", "--")) > MAX_SAFE_ID_LEN:
        return None
    if not SAFE_ID_RE.match(paste_id):
        return None
    if any(part in ("", ".", "..") for part in paste_id.split("/")):
        return None
    return paste_id.replace("/", "--")


def save_activity_item(paste_id, content, tools, search_terms, tracked, seen_values, metrics, max_file_bytes):
    safe_id = _safe_paste_id(paste_id)
    if not safe_id:
        log("INFO", "skipping unsupported GitHub activity ID " + str(paste_id))
        if paste_id:
            tracked.add(paste_id)
        return 0
    if tracked.has(paste_id):
        return 0
    if not isinstance(content, str) or not content.strip():
        tracked.add(paste_id)
        return 0
    content = _truncate_utf8(content, max_file_bytes)
    detections = tools.analyze_detections(
        content.splitlines(),
        search_terms,
        path_context=paste_id,
        strict_keywords="github_activity" in KEYWORD_STRICT_SOURCES,
        min_confidence=MIN_CONFIDENCE_BY_SOURCE.get("github_activity", 0),
    )
    metrics["matched"] += len(detections)
    fresh = []
    fresh_keys = set()
    for detection in detections:
        if detection.category != "keyword":
            key = hashlib.sha256(detection.value.encode("utf-8", errors="replace")).hexdigest()
            if key in fresh_keys or seen_values.has(key):
                metrics["deduped"] += 1
                continue
            fresh_keys.add(key)
        fresh.append(detection)
    pastepath = "data/raw_pastes/github_activity/" + safe_id
    if not disk_space_ok("github_activity " + paste_id, content_size(content)):
        return None
    try:
        atomic_write_text(pastepath, content, encoding="utf-8", errors="replace")
    except OSError as e:
        log("ERROR", "GitHub activity write failed for " + paste_id + ": " + str(e))
        return 0
    metrics["fetched"] += 1
    saved = 0
    if fresh:
        fresh = mark_primary_detections(fresh)
        saved = save_paste(
            "github_activity", paste_id, pastepath, content, search_terms,
            path_context=paste_id, detections=fresh,
        )
        if saved is None:
            log("WARN", "GitHub activity " + paste_id
                + " deferred: disk space below minimum")
            try:
                os.remove(pastepath)
            except OSError:
                pass
            metrics["fetched"] -= 1
            return None
        metrics["hits"] += saved
        if saved:
            for key in fresh_keys:
                seen_values.add(key)
    tracked.add(paste_id)
    return saved


def _handle_transient(e, backoff, cfg, running, label):
    wait = getattr(e, "retry_after", None) or backoff
    wait = min(max(1, wait), cfg["backoff_max"])
    log("WARN", label + ": " + str(e) + " - backing off " + str(wait) + "s")
    _sleep(wait, running)
    return min(max(backoff, wait) * 2, cfg["backoff_max"])


def main():
    cfg = load_config()
    running = setup_signals()
    tools = ScavUtility()
    search_terms = tools.loadSearchTerms()
    tracked = DatabaseTracker("logs/tracker.db", table="tried_github_activity")
    seen_values = DatabaseTracker("logs/tracker.db", table="seen_github_activity_values")
    limiter = GitHubRateLimiter(cfg, running)
    session = requests.session()
    session.headers.update({"User-Agent": DEFAULT_UA})
    if cfg["token"]:
        session.headers.update({"Authorization": "Bearer " + cfg["token"]})
        auth_text = "authenticated token configured"
    else:
        auth_text = "unauthenticated low-volume mode"
    os.makedirs("data/raw_pastes/github_activity", exist_ok=True)

    banner(["s-github-activity", "public events / issues / PRs / commits (GitHub API)",
            auth_text + " · " + str(len(search_terms)) + " search terms loaded"])
    log_startup_storage_notice()

    if not cfg["token"] and cfg["code_search_queries"]:
        log("INFO", "GitHub code search queries skipped: token required")

    _last_mtime = 0
    backoff = 5
    while running[0]:
        maybe_apply_retention()
        if not disk_space_ok("github_activity pass"):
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

        divider("github_activity pass")
        log("INFO", "checking archive threshold")
        tools.archivepastes("data/raw_pastes/github_activity")

        limiter.start_pass()
        metrics = {"events": 0, "commits": 0, "issues": 0, "code": 0,
                   "fetched": 0, "matched": 0, "deduped": 0, "hits": 0}
        pass_ok = 0
        commits_processed = 0
        stop_early = False
        disk_blocked = False

        # 1) Public events -> PushEvent -> commit patches
        events_capped = False
        try:
            events = fetch_events(session, cfg, limiter, running)
            pass_ok += 1
            metrics["events"] = len(events)
            seen_commits = set()
            for event in events:
                if not running[0] or stop_early or events_capped:
                    break
                if event.get("type") != "PushEvent":
                    continue
                repo = (event.get("repo") or {}).get("name")
                payload = event.get("payload") or {}
                if not isinstance(repo, str) or not repo:
                    continue
                commits = payload.get("commits") or []
                shas = []
                for commit in commits:
                    if isinstance(commit, dict) and isinstance(commit.get("sha"), str):
                        shas.append(commit["sha"])
                if not shas and isinstance(payload.get("head"), str):
                    shas.append(payload["head"])
                for sha in list(reversed(shas))[:cfg["max_commits_per_push"]]:
                    if not running[0] or stop_early or events_capped:
                        break
                    if commits_processed >= cfg["max_commits_per_pass"]:
                        events_capped = True
                        break
                    key = repo + "/commit/" + sha
                    if key in seen_commits or tracked.has(key):
                        continue
                    seen_commits.add(key)
                    commits_processed += 1
                    log("INFO", "crawling github_activity " + key)
                    try:
                        content = fetch_commit(session, repo, sha, limiter, running, cfg)
                    except GitHubBudgetExceeded:
                        log("WARN", "request budget reached while fetching GitHub commit")
                        stop_early = True
                        break
                    except GitHubPermanentError as e:
                        log("WARN", "GitHub commit " + key + " permanently skipped: " + str(e))
                        tracked.add(key)
                        continue
                    except TransientFetchError as e:
                        backoff = _handle_transient(e, backoff, cfg, running,
                                                    "GitHub commit " + key)
                        continue
                    if content is None:
                        tracked.add(key)
                        continue
                    metrics["commits"] += 1
                    try:
                        saved = save_activity_item(
                            key, content, tools, search_terms, tracked, seen_values,
                            metrics, cfg["max_file_bytes"],
                        )
                    except Exception as e:
                        log("ERROR", "GitHub activity commit save failed for " + key + ": " + str(e))
                        continue
                    if saved is None:
                        log("WARN", "github_activity pass deferred on disk space")
                        disk_blocked = True
                        stop_early = True
                        break
                    backoff = 5
        except GitHubBudgetExceeded:
            log("WARN", "request budget reached while fetching GitHub events")
            stop_early = True
        except GitHubPermanentError as e:
            log("WARN", "GitHub events permanently unavailable: " + str(e))
        except TransientFetchError as e:
            backoff = _handle_transient(e, backoff, cfg, running, "GitHub events")

        # 2) Issue / PR search queries
        if not stop_early:
            for query in cfg["search_queries"]:
                if not running[0] or stop_early:
                    break
                try:
                    items = search_issues(session, query, cfg, limiter, running)
                    pass_ok += 1
                except GitHubBudgetExceeded:
                    log("WARN", "request budget reached during GitHub issue search")
                    stop_early = True
                    break
                except GitHubPermanentError as e:
                    log("WARN", "GitHub issue search query skipped: " + str(e))
                    continue
                except TransientFetchError as e:
                    backoff = _handle_transient(e, backoff, cfg, running,
                                                "GitHub issue search")
                    continue
                for item in items:
                    if not running[0] or stop_early:
                        break
                    repo = None
                    repository_url = item.get("repository_url")
                    if isinstance(repository_url, str) and "/repos/" in repository_url:
                        repo = repository_url.split("/repos/", 1)[1]
                    number = item.get("number")
                    if not repo or number is None:
                        continue
                    kind = "pull" if item.get("pull_request") else "issues"
                    paste_id = _paste_id_from_html_url(
                        item.get("html_url"), repo + "/" + kind + "/" + str(number)
                    )
                    if tracked.has(paste_id):
                        continue
                    body = item.get("body") or ""
                    parts = [item.get("title") or "", body]
                    quoted_terms = re.findall(r'"([^"]+)"', query)
                    needs_comments = (not quoted_terms) or not any(
                        term in body for term in quoted_terms
                    )
                    if cfg["include_comments"] and needs_comments and (item.get("comments") or 0) > 0:
                        try:
                            comments = fetch_issue_comments(session, repo, number, limiter, running)
                            parts.extend(comments)
                        except GitHubBudgetExceeded:
                            log("WARN", "request budget reached while fetching GitHub issue comments")
                            stop_early = True
                            break
                        except GitHubPermanentError as e:
                            log("WARN", "GitHub issue " + paste_id + " comments permanently unavailable: " + str(e))
                            continue
                        except TransientFetchError as e:
                            backoff = _handle_transient(e, backoff, cfg, running,
                                                        "GitHub issue comments")
                            continue
                    content = "\n".join(part for part in parts if isinstance(part, str))
                    log("INFO", "crawling github_activity " + paste_id)
                    metrics["issues"] += 1
                    try:
                        saved = save_activity_item(
                            paste_id, content, tools, search_terms, tracked, seen_values,
                            metrics, cfg["max_file_bytes"],
                        )
                    except Exception as e:
                        log("ERROR", "GitHub activity issue save failed for " + paste_id + ": " + str(e))
                        continue
                    if saved is None:
                        log("WARN", "github_activity pass deferred on disk space")
                        disk_blocked = True
                        stop_early = True
                        break
                    backoff = 5

        # 3) Optional code search (token required)
        if not stop_early and cfg["code_search_queries"]:
            if not cfg["token"]:
                pass
            else:
                for query in cfg["code_search_queries"]:
                    if not running[0] or stop_early:
                        break
                    try:
                        items = search_code(session, query, cfg, limiter, running)
                        pass_ok += 1
                    except GitHubBudgetExceeded:
                        log("WARN", "request budget reached during GitHub code search")
                        stop_early = True
                        break
                    except GitHubPermanentError as e:
                        log("WARN", "GitHub code search query skipped: " + str(e))
                        continue
                    except TransientFetchError as e:
                        backoff = _handle_transient(e, backoff, cfg, running,
                                                    "GitHub code search")
                        continue
                    for item in items:
                        if not running[0] or stop_early:
                            break
                        repo_data = item.get("repository") or {}
                        repo = repo_data.get("full_name")
                        path = item.get("path")
                        sha = item.get("sha")
                        if not isinstance(repo, str) or not isinstance(path, str) or not isinstance(sha, str):
                            continue
                        paste_id = _paste_id_from_html_url(
                            item.get("html_url"), repo + "/blob/" + sha + "/" + path
                        )
                        if tracked.has(paste_id):
                            continue
                        try:
                            status, text = fetch_raw_text(session, repo, sha, path, cfg, limiter, running)
                        except GitHubBudgetExceeded:
                            log("WARN", "request budget reached while fetching GitHub raw file")
                            stop_early = True
                            break
                        except GitHubPermanentError as e:
                            log("WARN", "GitHub raw " + paste_id + " permanently skipped: " + str(e))
                            tracked.add(paste_id)
                            continue
                        except TransientFetchError as e:
                            backoff = _handle_transient(e, backoff, cfg, running,
                                                        "GitHub raw " + paste_id)
                            continue
                        if status != "ok":
                            tracked.add(paste_id)
                            continue
                        log("INFO", "crawling github_activity " + paste_id)
                        metrics["code"] += 1
                        try:
                            saved = save_activity_item(
                                paste_id, text, tools, search_terms, tracked, seen_values,
                                metrics, cfg["max_file_bytes"],
                            )
                        except Exception as e:
                            log("ERROR", "GitHub activity code save failed for " + paste_id + ": " + str(e))
                            continue
                        if saved is None:
                            log("WARN", "github_activity pass deferred on disk space")
                            disk_blocked = True
                            stop_early = True
                            break
                        backoff = 5

        if not running[0]:
            break
        if disk_blocked:
            log("WARN", "pass paused — disk space below minimum; retrying later")
            _sleep(60, running)
            continue
        if pass_ok == 0:
            log("WARN", "no GitHub activity requests succeeded - backing off " + str(backoff) + "s")
            _sleep(backoff, running)
            backoff = min(backoff * 2, cfg["backoff_max"])
            continue

        log("INFO", "stats: events=" + str(metrics["events"])
            + " commits=" + str(metrics["commits"])
            + " issues=" + str(metrics["issues"])
            + " code=" + str(metrics["code"])
            + " fetched=" + str(metrics["fetched"])
            + " matched=" + str(metrics["matched"])
            + " deduped=" + str(metrics["deduped"])
            + " hits=" + str(metrics["hits"])
            + " requests=" + str(limiter.requests))
        divider()
        log("OK", "pass complete — crawled " + str(metrics["fetched"]) + " new, found "
            + str(metrics["hits"]) + " hit(s)")
        mark_crawled("github_activity")
        backoff = 5
        log("INFO", "sleeping " + str(cfg["pass_sleep"]) + "s before the next pass")
        _sleep(cfg["pass_sleep"], running)


if __name__ == "__main__":
    main()
