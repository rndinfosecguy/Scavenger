#!/usr/bin/python
"""Backfill the SQLite detection index from existing hit files.

Reads data/files_with_passwords/ and data/otherSensitivePastes/ without
modifying, moving, or renaming any paste files.
"""
import os
import sys

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, REPO_ROOT)

from classes.utility import DETECTION_DB, backfill_detection_index, log


def main():
    try:
        os.chdir(REPO_ROOT)
    except OSError as e:
        log("ERROR", "cannot change to repository root: " + str(e))
        return 1
    try:
        result = backfill_detection_index()
    except Exception as e:
        log("ERROR", "detection backfill failed: " + str(e))
        return 1
    if result is None:
        log("WARN", "detection backfill is already running - skipping")
        return 1
    files_seen, rows_written = result
    log("OK", "backfilled " + str(files_seen) + " file(s), wrote " + str(rows_written)
        + " detection row(s) into " + DETECTION_DB)
    return 0


if __name__ == "__main__":
    sys.exit(main())
