#!/usr/bin/python
import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""Pastes.io random-ID guesser — hits the pastes.io JSON API with random 8-char IDs."""
import json
import os
import random
import re
import string
import time

import requests
from classes.utility import (
    ScavUtility, DatabaseTracker, atomic_write_text, banner, content_size, log,
    save_paste, setup_signals, mark_crawled, disk_space_ok,
    log_startup_storage_notice, maybe_apply_retention,
)

running = setup_signals()
tools = ScavUtility()
session = requests.session()
searchTerms = tools.loadSearchTerms()

_last_mtime = 0

try:
    with open("configs/pastesio.json") as f:
        cfg = json.load(f)
except (FileNotFoundError, json.JSONDecodeError):
    log("ERROR", "configs/pastesio.json missing or invalid")
    raise SystemExit(1)

TIER = cfg.get("tier", "free")
API_KEY = cfg.get("api_key", "")
HEADERS = {}
if API_KEY:
    HEADERS["Authorization"] = "Bearer " + API_KEY

tried = DatabaseTracker("logs/tracker.db", table="tried_pastesio")
CHARS = string.ascii_letters + string.digits
PASTE_ID_RE = re.compile(r'^[A-Za-z0-9_.-]+$')
ARCHIVE_CHECK_INTERVAL = 300
last_archive_check = 0.0


def random_id():
    return "".join(random.choices(CHARS, k=8))


def sleep_until_midnight():
    now = time.time()
    midnight = int(now // 86400 + 1) * 86400
    delta = midnight - now + 60
    log("INFO", "daily limit reached — sleeping " + str(int(delta // 60)) + "m until UTC midnight")
    time.sleep(delta)


def handle(response):
    """Process a pastes.io response. Returns True if we should try another ID."""
    if response.status_code == 200:
        data = response.json()
        paste_id = data["success"]["slug"]
        if (not isinstance(paste_id, str) or not PASTE_ID_RE.match(paste_id)
                or paste_id in (".", "..")):
            log("WARN", "skipping unsupported pastes.io slug " + repr(paste_id))
            return True
        pastepath = "data/raw_pastes/pastesio/" + paste_id
        content = data["success"]["content"]
        if not disk_space_ok("pastesio " + paste_id, content_size(content)):
            return True
        log("OK", "hit — " + paste_id)
        atomic_write_text(pastepath, content)

        saved = save_paste("pastesio", paste_id, pastepath, content, searchTerms)
        if saved is None:
            log("WARN", "pastesio " + paste_id + " deferred: disk space below minimum")
            try:
                os.remove(pastepath)
            except OSError:
                pass
            return "deferred"
        tried.add(paste_id)
        return True

    if response.status_code == 404:
        return True

    if response.status_code == 429:
        remaining = int(response.headers.get("RateLimit-Remaining", 0))
        if TIER == "free" or remaining == 0:
            sleep_until_midnight()
            return True
        retry = int(response.headers.get("Retry-After", 60))
        log("WARN", "rate limited — sleeping " + str(retry) + "s")
        time.sleep(retry)
        return True

    log("ERROR", "unexpected status " + str(response.status_code) + " for " + response.url)
    time.sleep(60)
    return True


banner(["s-pastesio", "random-ID guesser — GET https://pastes.io/api/pastes/{id}",
        str(len(searchTerms)) + " search terms loaded · email:password detection always on",
        "tier: " + TIER + " · key: " + ("set" if API_KEY else "none")])
log_startup_storage_notice()

while running[0]:
    maybe_apply_retention()
    if not disk_space_ok("pastesio"):
        time.sleep(60)
        continue
    # Auto-reload search terms if file changed on disk
    try:
        mtime = os.path.getmtime("configs/searchterms.txt")
        if mtime != _last_mtime:
            _last_mtime = mtime
            new_terms = tools.loadSearchTerms()
            searchTerms.clear()
            searchTerms.update(new_terms)
            log("OK", "reloaded " + str(len(searchTerms)) + " search terms (file changed)")
    except OSError:
        pass

    now = time.time()
    if now - last_archive_check >= ARCHIVE_CHECK_INTERVAL:
        log("INFO", "checking archive threshold")
        tools.archivepastes("data/raw_pastes/pastesio")
        last_archive_check = now
    pid = random_id()
    if tried.has(pid):
        continue

    url = "https://pastes.io/api/pastes/" + pid
    try:
        resp = session.get(url, headers=HEADERS, timeout=10)
        if resp.status_code == 200:
            log("INFO", "trying " + pid + " — hit")
        elif resp.status_code == 404:
            tried.add(pid)
            log("INFO", "trying " + pid + " — miss")
        result = handle(resp)
        if result == "deferred":
            log("WARN", "pass paused — disk space below minimum; retrying later")
            time.sleep(60)
            continue
        mark_crawled("pastesio")
        time.sleep(random.randint(5, 10))
    except Exception as e:
        log("ERROR", "request failed for " + pid + ": " + str(e))
        time.sleep(30)