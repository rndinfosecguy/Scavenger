#!/usr/bin/python
import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""GitHub gist scraper — polls https://gist.github.com/discover for new gists."""
import gc
import random
import re
import time

import requests
from bs4 import BeautifulSoup, SoupStrainer

from classes.utility import (
    DatabaseTracker, ScavUtility, atomic_write_text, banner, divider,
    is_permanent_http_status, log, save_paste, setup_signals, mark_crawled,
    disk_space_ok, log_startup_storage_notice, maybe_apply_retention,
)

running = setup_signals()
tools = ScavUtility()
session = requests.session()
session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"})
searchTerms = tools.loadSearchTerms()

tracked = DatabaseTracker("logs/tracker.db", table="crawled")
GIST_LINK_RE = re.compile(r'^/([^/]+)/([a-f0-9]{32})$')

backoff = 5
_last_mtime = 0

banner(["s-github", "polls https://gist.github.com/discover for latest gists",
        str(len(searchTerms)) + " search terms loaded · email:password detection always on"])
log_startup_storage_notice()

while running[0]:
    maybe_apply_retention()
    if not disk_space_ok("github pass"):
        time.sleep(60)
        continue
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
    session = requests.session()
    session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"})
    divider("gist pass")
    log("INFO", "checking archive threshold")
    tools.archivepastes("data/raw_pastes/github")

    try:
        response = session.get("https://gist.github.com/discover", timeout=15)
        if response.status_code != 200:
            log("WARN", "discover page returned " + str(response.status_code) + " - retrying later")
            del response
            del session
            gc.collect()
            time.sleep(backoff)
            backoff = min(backoff * 2, 1800)
            continue
        soup = BeautifulSoup(response.text, 'html.parser', parse_only=SoupStrainer('a'))
        del response
        time.sleep(random.randint(5, 10))

        newcounter = 0
        hitcounter = 0
        disk_blocked = False

        for link in soup:
            if not running[0]:
                break
            href = link.get('href')
            if not href:
                continue
            m = GIST_LINK_RE.match(href)
            if not m:
                continue
            user = m.group(1)
            gist_id = m.group(2)

            if tracked.has(gist_id):
                continue

            if not disk_space_ok("github " + gist_id):
                disk_blocked = True
                break
            log("INFO", "crawling gist " + gist_id)
            try:
                raw = session.get("https://gist.github.com/" + user + "/" + gist_id + "/raw",
                                  timeout=10)
                if raw.status_code != 200:
                    if is_permanent_http_status(raw.status_code):
                        log("WARN", "gist " + gist_id + " not found - skipping permanently")
                        tracked.add(gist_id)
                    else:
                        log("WARN", "gist " + gist_id + " returned " + str(raw.status_code) + " - will retry")
                        time.sleep(10)
                    del raw
                    continue

                content = raw.text
                del raw
                if not disk_space_ok("github " + gist_id,
                                     len(content.encode("utf-8", errors="replace"))):
                    disk_blocked = True
                    break
                pastepath = "data/raw_pastes/github/" + gist_id
                atomic_write_text(pastepath, content)
                saved = save_paste("github", gist_id, pastepath, content, searchTerms)
                if saved is None:
                    log("WARN", "github " + gist_id + " deferred: disk space below minimum")
                    try:
                        os.remove(pastepath)
                    except OSError:
                        pass
                    disk_blocked = True
                    break
                newcounter += 1
                hitcounter += saved
                del content
                tracked.add(gist_id)

                time.sleep(random.randint(15, 30))
            except Exception as e:
                log("ERROR", "gist " + gist_id + " failed: " + str(e))
                time.sleep(30)
                continue

        del soup
        del session
        gc.collect()
        if disk_blocked:
            log("WARN", "pass paused — disk space below minimum; retrying later")
            time.sleep(60)
            continue
        divider()
        log("OK", "pass complete — crawled " + str(newcounter) + " new gist(s), found " + str(hitcounter) + " hit(s)")
        mark_crawled("github")
        backoff = 5
        log("INFO", "sleeping 240s before the next pass")
        time.sleep(240)

    except requests.exceptions.RequestException as e:
        log("ERROR", "discover page failed: " + str(e))
        log("WARN", "backing off " + str(backoff) + "s")
        del session
        gc.collect()
        time.sleep(backoff)
        backoff = min(backoff * 2, 1800)
        continue