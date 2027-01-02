#!/usr/bin/python
import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""Sourcegraph public code search scraper — unauthenticated, query-driven."""
import hashlib
import json
import random
import re
import time
from urllib.parse import quote

import requests
from classes.utility import (
    DEFAULT_UA, MIN_CONFIDENCE_BY_SOURCE, DatabaseTracker, ScavUtility,
    TransientFetchError, atomic_write_text, banner, content_size, divider, log,
    mark_crawled, mark_primary_detections, save_paste, setup_signals,
    disk_space_ok, log_startup_storage_notice, maybe_apply_retention,
)

CONFIG_PATH = "configs/code_search.json"
SEARCH_URL = "https://sourcegraph.com/.api/search/stream"
RAW_BASE = "https://sourcegraph.com/"
SAFE_ID_RE = re.compile(r'^[A-Za-z0-9._@/-]+$')
MAX_SNIPPET_CHARS = 2000
MAX_CONTENT_CHARS = 16000


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            cfg = json.load(f)
        if not isinstance(cfg, dict):
            raise ValueError("top-level value must be an object")
    except (FileNotFoundError, json.JSONDecodeError, ValueError) as e:
        log("ERROR", CONFIG_PATH + " missing or invalid: " + str(e))
        raise SystemExit(1)

    queries = cfg.get("queries")
    if not isinstance(queries, list) or not any(isinstance(q, str) and q.strip() for q in queries):
        log("ERROR", CONFIG_PATH + " must contain a non-empty 'queries' list")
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
                or any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in value)
                or value[0] > value[1]):
            log("ERROR", CONFIG_PATH + " '" + name + "' must be [min, max] non-negative integers")
            raise SystemExit(1)
        return (value[0], value[1])

    exclude_files = cfg.get("exclude_files", "")
    if not isinstance(exclude_files, str):
        log("ERROR", CONFIG_PATH + " 'exclude_files' must be a string")
        raise SystemExit(1)

    return {
        "queries": [q.strip() for q in queries if isinstance(q, str) and q.strip()],
        "exclude_files": exclude_files.strip(),
        "max_results_per_query": _int("max_results_per_query", 10, 1, 100),
        "max_file_bytes": _int("max_file_bytes", 262144, 1024),
        "query_sleep": _sleep_range("query_sleep", [10, 20]),
        "item_sleep": _sleep_range("item_sleep", [4, 8]),
        "pass_sleep": _int("pass_sleep", 1800, 60),
        "backoff_max": _int("backoff_max", 3600, 60),
    }


def _sleep(seconds, running):
    remaining = float(seconds)
    while remaining > 0 and running[0]:
        time.sleep(min(5, remaining))
        remaining -= 5


def _random_sleep(pair, running):
    _sleep(random.randint(pair[0], pair[1]), running)


def _retry_after(response):
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(1, int(float(value)))
    except ValueError:
        return None


def extract_snippet(item):
    parts = []
    for match in item.get("lineMatches") or []:
        line = match.get("line") or ""
        if not line:
            continue
        if len(line) > MAX_SNIPPET_CHARS:
            offsets = match.get("offsetAndLengths") or []
            if offsets and 0 <= offsets[0][0] < len(line):
                start, length = offsets[0]
                begin = max(0, start - 200)
                end = min(len(line), start + length + 200)
                line = line[begin:end]
            else:
                line = line[:MAX_SNIPPET_CHARS]
        parts.append(line)
    for match in item.get("chunkMatches") or []:
        content = match.get("content") or ""
        if content:
            parts.append(content[:MAX_SNIPPET_CHARS])
    return "\n".join(parts)[:MAX_CONTENT_CHARS]


def stream_search(session, query, max_results, running):
    results = []
    with session.get(
        SEARCH_URL,
        params={"q": query, "v": "V3"},
        headers={"Accept": "text/event-stream"},
        stream=True,
        timeout=(10, 45),
    ) as response:
        if response.status_code != 200:
            return results, response.status_code, _retry_after(response)

        event = None
        for raw_line in response.iter_lines(decode_unicode=True):
            if not running[0] or len(results) >= max_results:
                break
            if raw_line is None:
                continue
            line = raw_line.rstrip("\r")
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                if event != "matches":
                    continue
                try:
                    payload = json.loads(line[5:].lstrip())
                except (ValueError, TypeError):
                    continue
                items = payload if isinstance(payload, list) else [payload]
                for item in items:
                    if not isinstance(item, dict) or item.get("type") != "content":
                        continue
                    repository = item.get("repository")
                    commit = item.get("commit")
                    path = item.get("path")
                    if not repository or not commit or not path:
                        continue
                    snippet = extract_snippet(item)
                    if not snippet:
                        continue
                    results.append({
                        "repository": repository,
                        "commit": commit,
                        "path": path,
                        "snippet": snippet,
                    })
                    if len(results) >= max_results:
                        break
            elif line == "":
                event = None
    return results, 200, None


def paste_id_for(result):
    return (result["repository"] + "@" + result["commit"]
            + "/-/blob/" + result["path"])


def _raw_url(result):
    repo = quote(result["repository"], safe="/")
    path = quote(result["path"], safe="/")
    return (RAW_BASE + repo + "@" + result["commit"]
            + "/-/raw/" + path)


def fetch_content(session, result, max_file_bytes):
    fallback = result["snippet"]
    try:
        with session.get(_raw_url(result), stream=True, timeout=(10, 30)) as response:
            if response.status_code in (404, 410):
                return fallback
            if response.status_code != 200:
                raise TransientFetchError(
                    "Sourcegraph raw returned HTTP " + str(response.status_code)
                )
            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                total += len(chunk)
                if total > max_file_bytes:
                    return fallback
                chunks.append(chunk)
            data = b"".join(chunks)
    except requests.exceptions.RequestException as e:
        raise TransientFetchError("Sourcegraph raw request failed: " + str(e))
    if b"\x00" in data[:512]:
        return fallback
    return data.decode("utf-8", errors="replace") or fallback


def main():
    cfg = load_config()
    running = setup_signals()
    tools = ScavUtility()
    search_terms = tools.loadSearchTerms()
    tracked = DatabaseTracker("logs/tracker.db", table="tried_sourcegraph")
    seen_values = DatabaseTracker("logs/tracker.db", table="seen_sourcegraph_values")
    session = requests.session()
    session.headers.update({"User-Agent": DEFAULT_UA})
    os.makedirs("data/raw_pastes/sourcegraph", exist_ok=True)

    banner(["s-sourcegraph", "queries Sourcegraph public code search (unauthenticated)",
            str(len(search_terms)) + " local search terms loaded · "
            + str(len(cfg["queries"])) + " code search queries"])
    log_startup_storage_notice()

    _last_mtime = 0
    backoff = 5
    while running[0]:
        maybe_apply_retention()
        if not disk_space_ok("sourcegraph pass"):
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

        divider("sourcegraph pass")
        log("INFO", "checking archive threshold")
        tools.archivepastes("data/raw_pastes/sourcegraph")

        newcounter = 0
        hitcounter = 0
        queries_ok = 0
        disk_blocked = False

        for query in cfg["queries"]:
            if not running[0]:
                break
            full_query = query
            if "count:" not in full_query:
                full_query += " count:" + str(cfg["max_results_per_query"])
            if cfg["exclude_files"] and "-file:" not in full_query:
                full_query += " -file:" + cfg["exclude_files"]
            try:
                results, status, retry_after = stream_search(
                    session, full_query, cfg["max_results_per_query"], running
                )
            except requests.exceptions.RequestException as e:
                log("WARN", "Sourcegraph query failed: " + str(e))
                _sleep(backoff, running)
                backoff = min(backoff * 2, cfg["backoff_max"])
                continue

            if status != 200:
                wait = retry_after if retry_after else backoff
                log("WARN", "Sourcegraph returned HTTP " + str(status)
                    + " - backing off " + str(wait) + "s")
                _sleep(min(wait, cfg["backoff_max"]), running)
                backoff = min(max(backoff, wait) * 2, cfg["backoff_max"])
                continue

            queries_ok += 1
            backoff = 5

            for result in results:
                if not running[0]:
                    break
                paste_id = paste_id_for(result)
                safe_id = paste_id.replace("/", "--")
                if (not SAFE_ID_RE.match(paste_id) or len(safe_id) > 180
                        or ".." in result["path"].split("/")):
                    log("INFO", "skipping unsupported sourcegraph path " + result["path"])
                    tracked.add(paste_id)
                    continue
                if tracked.has(paste_id):
                    continue
                if not disk_space_ok("sourcegraph " + result["path"]):
                    disk_blocked = True
                    break
                log("INFO", "crawling sourcegraph " + result["repository"] + " " + result["path"])
                try:
                    content = fetch_content(session, result, cfg["max_file_bytes"])
                    if not disk_space_ok("sourcegraph " + result["path"],
                                         content_size(content)):
                        disk_blocked = True
                        break
                    pastepath = "data/raw_pastes/sourcegraph/" + safe_id
                    atomic_write_text(pastepath, content, encoding="utf-8", errors="replace")
                    newcounter += 1
                    detections = tools.analyze_detections(
                        content.splitlines(),
                        search_terms,
                        path_context=paste_id,
                        strict_keywords=True,
                        min_confidence=MIN_CONFIDENCE_BY_SOURCE.get("sourcegraph", 0),
                    )
                    fresh = []
                    fresh_keys = set()
                    for detection in detections:
                        if detection.category != "keyword":
                            key = hashlib.sha256(
                                detection.value.encode("utf-8", errors="replace")
                            ).hexdigest()
                            if key in fresh_keys or seen_values.has(key):
                                continue
                            fresh_keys.add(key)
                        fresh.append(detection)
                    if fresh:
                        fresh = mark_primary_detections(fresh)
                        saved = save_paste(
                            "sourcegraph", paste_id, pastepath, content, search_terms,
                            path_context=paste_id, detections=fresh,
                        )
                        if saved is None:
                            log("WARN", "sourcegraph " + paste_id
                                + " deferred: disk space below minimum")
                            try:
                                os.remove(pastepath)
                            except OSError:
                                pass
                            newcounter -= 1
                            disk_blocked = True
                            break
                        hitcounter += saved
                        if saved:
                            for key in fresh_keys:
                                seen_values.add(key)
                    tracked.add(paste_id)
                except TransientFetchError as e:
                    log("WARN", "sourcegraph " + result["path"]
                        + " transient failure: " + str(e) + " - will retry")
                except Exception as e:
                    log("ERROR", "sourcegraph " + result["path"] + " failed: " + str(e))
                _random_sleep(cfg["item_sleep"], running)

            if disk_blocked:
                break
            if running[0]:
                _random_sleep(cfg["query_sleep"], running)

        if disk_blocked:
            log("WARN", "pass paused — disk space below minimum; retrying later")
            _sleep(60, running)
            continue
        if not running[0]:
            break
        if queries_ok == 0:
            log("WARN", "no Sourcegraph queries succeeded - backing off " + str(backoff) + "s")
            _sleep(backoff, running)
            backoff = min(backoff * 2, cfg["backoff_max"])
            continue

        divider()
        log("OK", "pass complete — crawled " + str(newcounter) + " new, found "
            + str(hitcounter) + " hit(s)")
        mark_crawled("sourcegraph")
        backoff = 5
        log("INFO", "sleeping " + str(cfg["pass_sleep"]) + "s before the next pass")
        _sleep(cfg["pass_sleep"], running)


if __name__ == "__main__":
    main()
