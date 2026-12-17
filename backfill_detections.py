#!/usr/bin/python
"""Backfill the SQLite detection index from existing hit files.

Reads data/files_with_passwords/ and data/otherSensitivePastes/ without
modifying, moving, or renaming any paste files.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from classes.utility import DETECTION_DB, backfill_detection_index, log


def main():
    result = backfill_detection_index()
    if result is None:
        log("WARN", "detection backfill is already running - skipping")
        return
    files_seen, rows_written = result
    log("OK", "backfilled " + str(files_seen) + " file(s), wrote " + str(rows_written)
        + " detection row(s) into " + DETECTION_DB)


if __name__ == "__main__":
    main()
