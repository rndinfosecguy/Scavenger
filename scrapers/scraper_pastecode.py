#!/usr/bin/python
import sys, os; sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
"""Pastecode.io scraper — polls https://pastecode.io/archive for new snippets."""
import re
from bs4 import BeautifulSoup, SoupStrainer
from classes.utility import TransientFetchError, is_permanent_http_status, run_scraper

PASTECODE_RE = re.compile(r'^/s/([A-Za-z0-9]{8})(?:\?.*)?$')

def fetch_raw(pid, session):
    resp = session.get("https://pastecode.io/s/" + pid, timeout=10)
    if resp.status_code != 200:
        if is_permanent_http_status(resp.status_code):
            return None
        raise TransientFetchError("HTTP " + str(resp.status_code))
    soup = BeautifulSoup(resp.text, 'html.parser', parse_only=SoupStrainer('pre'))
    pre = soup.find('pre')
    if pre is None:
        raise TransientFetchError("HTTP 200 response missing <pre> element")
    return pre.get_text()

run_scraper(
    "pastecode", "s-pastecode",
    "https://pastecode.io/archive", PASTECODE_RE, fetch_raw,
    dedup_table="tried_pastecode",
    item_sleep=(3, 6),
    pass_sleep=180,
    backoff_max=900,
)