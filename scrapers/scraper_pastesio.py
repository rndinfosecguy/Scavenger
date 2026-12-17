#!/usr/bin/python
import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""Pastes.io random-ID guesser — hits the pastes.io JSON API with random 8-char IDs."""
import json
import os
import random
import shutil
import string
import time

import requests
from classes.utility import (
    ScavUtility, DatabaseTracker, banner, divider, log, record_detections,
    sanitize_filename, short, setup_signals, mark_crawled,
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
        pastepath = "data/raw_pastes/pastesio/" + paste_id
        if os.path.exists(pastepath):
            return True

        content = data["success"]["content"]
        log("OK", "hit — " + paste_id)
        with open(pastepath, "w") as f:
            f.write(content)

        detections = tools.analyze_detections(content.splitlines(), searchTerms)
        matches = [(d.category, d.value, d.bucket) for d in detections]
        for category, value, _ in matches:
            log("OK", category + " detected - " + short(value))

        passwords = [m for m in matches if m[2] == "passwords"]
        sensitive = [m for m in matches if m[2] == "sensitive"]
        if passwords:
            log("OK", "credentials saved to data/files_with_passwords/pastesio/ (" + paste_id + ")")
            shutil.copy2(pastepath, "data/files_with_passwords/pastesio/.")
        elif sensitive:
            cat, val, _ = sensitive[0]
            if cat == "keyword":
                label = sanitize_filename("keyword_" + val)
            else:
                label = sanitize_filename(cat)
            log("OK", "sensitive data saved to data/otherSensitivePastes/pastesio/ (" + paste_id + ")")
            shutil.copy2(pastepath, "data/otherSensitivePastes/pastesio/" + label + "_" + paste_id)
        if detections:
            try:
                detected_at = os.path.getmtime(pastepath)
            except OSError:
                detected_at = None
            record_detections("pastesio", paste_id, detections, detected_at)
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

while running[0]:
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
        handle(resp)
        mark_crawled("pastesio")
        time.sleep(random.randint(5, 10))
    except Exception as e:
        log("ERROR", "request failed for " + pid + ": " + str(e))
        time.sleep(30)