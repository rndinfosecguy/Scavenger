#!/usr/bin/python
import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""Pastebin user track scraper — follows users listed in configs/users.txt."""
import os
import time
from bs4 import BeautifulSoup, SoupStrainer
import requests
from classes.utility import (
    PASTE_ID_RE, ScavUtility, DatabaseTracker, atomic_write_bytes, banner, content_size,
    divider, is_permanent_http_status, log, panel, save_paste, setup_signals,
    mark_crawled, disk_space_ok, log_startup_storage_notice, maybe_apply_retention,
)

running = setup_signals()
tools = ScavUtility()
session = requests.session()
session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 6.1; rv:31.0) Gecko/20100101 Firefox/31.0"})
searchTerms = tools.loadSearchTerms()

tracked = DatabaseTracker("logs/tracker.db", table="crawled", legacy_log="logs/alreadytrackedpastes.log")

banner(["s-pastebin-track", "user track - follows configs/users.txt targets",
        str(len(searchTerms)) + " search terms loaded · email:password detection always on"])
log_startup_storage_notice()

_last_mtime = 0
iterator = 1
while running[0]:
    maybe_apply_retention()
    if not disk_space_ok("pastebin pass"):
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

    try:
        with open("configs/users.txt", "r") as f:
            relevantUsers = [line.strip() for line in f if line.strip()]
    except OSError as e:
        log("WARN", "cannot read configs/users.txt: " + str(e))
        relevantUsers = []

    divider("track round " + str(iterator))
    iterator += 1

    log("INFO", "checking archive threshold")
    tools.archivepastes("data/raw_pastes/pastebin")

    if not relevantUsers:
        log("WARN", "no tracked users in configs/users.txt - add one target per line")
        log("INFO", "sleeping 3h before the next round")
        remaining = 10800
        while remaining > 0 and running[0]:
            time.sleep(min(5, remaining))
            remaining -= 5
        continue

    log("INFO", "tracking " + str(len(relevantUsers)) + " user(s): " + ", ".join(relevantUsers))

    disk_blocked = False
    for user in relevantUsers:
        if not running[0] or disk_blocked:
            break
        try:
            log("INFO", "checking user '" + user + "'")
            user_response = session.get("https://pastebin.com/u/" + user, timeout=15)
            if user_response.status_code != 200:
                log("WARN", "user '" + user + "' returned " + str(user_response.status_code) + " - skipping")
                if not is_permanent_http_status(user_response.status_code):
                    time.sleep(10)
                continue
            response = user_response.text

            existsCounter = 0
            newcounter = 0
            hitcounter = 0
            for link in BeautifulSoup(response, 'html.parser', parse_only=SoupStrainer('a')):
                paste_id = PASTE_ID_RE.match(link["href"]) if link.has_attr('href') else None
                if not paste_id:
                    continue
                paste_id = paste_id.group(1)
                if tracked.has(paste_id):
                    existsCounter += 1
                    continue

                if not disk_space_ok("pastebin " + paste_id):
                    disk_blocked = True
                    break
                log("INFO", "crawling " + paste_id)
                try:
                    curPaste = session.get("https://pastebin.com/raw/" + paste_id, timeout=10)
                    if curPaste.status_code != 200:
                        if is_permanent_http_status(curPaste.status_code):
                            log("WARN", "pastebin " + paste_id + " not found - skipping permanently")
                            tracked.add(paste_id)
                        else:
                            log("WARN", "pastebin " + paste_id + " returned " + str(curPaste.status_code) + " - will retry")
                            time.sleep(10)
                        continue
                    pastecontent = curPaste.content.decode('utf-8', errors='replace')
                    if not disk_space_ok("pastebin " + paste_id,
                                         content_size(curPaste.content)):
                        disk_blocked = True
                        break

                    pastepath = "data/raw_pastes/pastebin/" + paste_id
                    atomic_write_bytes(pastepath, curPaste.content)
                    saved = save_paste(
                        "pastebin", paste_id, pastepath, pastecontent, searchTerms
                    )
                    if saved is None:
                        log("WARN", "pastebin " + paste_id
                            + " deferred: disk space below minimum")
                        try:
                            os.remove(pastepath)
                        except OSError:
                            pass
                        disk_blocked = True
                        break
                    newcounter += 1
                    hitcounter += saved
                    tracked.add(paste_id)

                    log("INFO", "sleeping 20s till the next paste")
                    time.sleep(20)
                except Exception as e:
                    log("ERROR", paste_id + " failed: " + str(e))
                    continue

            if disk_blocked:
                break
            if existsCounter:
                log("WARN", "skipped " + str(existsCounter) + " already-crawled pastes for user '" + user + "'")
            panel("user '" + user + "'",
               "crawled " + str(newcounter) + " new paste(s), " + str(hitcounter) + " hit(s)",
               "sleeping 10min before the next user check")
            time.sleep(600)
        except Exception as e:
            log("ERROR", "user '" + user + "' failed: " + str(e))

    if disk_blocked:
        log("WARN", "pass paused — disk space below minimum; retrying later")
        time.sleep(60)
        continue
    if running[0]:
        mark_crawled("pastebin")
        log("INFO", "sleeping 3h before the next round")
        remaining = 10800
        while remaining > 0 and running[0]:
            time.sleep(min(5, remaining))
            remaining -= 5