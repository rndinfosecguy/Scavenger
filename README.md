# Scavenger - OSINT Bot
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="scavenger_logo.png">
  <source media="(prefers-color-scheme: light)" srcset="scavenger_logo_light.png">
  <img src="scavenger_logo.png" alt="Scavenger logo">
</picture>

**v3.21.2** — [CHANGELOG](CHANGELOG.md)

Multi-source OSINT credential-leak crawler for paste sites.

[![Python 3](https://img.shields.io/badge/python-3.14-blue?logo=python)](https://python.org)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![Last commit](https://img.shields.io/github/last-commit/rndinfosecguy/Scavenger)](https://github.com/rndinfosecguy/Scavenger)
[![GitHub stars](https://img.shields.io/github/stars/rndinfosecguy/Scavenger?color=gold&logo=github)](https://github.com/rndinfosecguy/Scavenger)

[bot in action](https://twitter.com/leak_scavenger)

> **FOR RESEARCH ONLY.** This tool is intended for researchers and defenders to detect exposed secrets on public paste sites before attackers exploit them. Do not host or distribute breach data.

---

Want to analyze collected pastes or a lot of other plaintext files? Use my project [BlackSignal](https://github.com/rndinfosecguy/BlackSignal)

---

## Scrapers

| Source | Method | Flag |
|--------|--------|------|
| Pastebin archive | polls `https://pastebin.com/archive` for new pastes | `-a` |
| Pastebin user track | follows users from `configs/users.txt` | `-t` |
| Pastes.io | random 8-char ID guesses against the JSON API | `-p` |
| GitHub Gists | polls `https://gist.github.com/discover` for new gists | `-g` |
| Dpaste.com | polls `https://dpaste.com/public/` | `-d` |
| Pastecode.io | polls `https://pastecode.io/archive` | `-c` |
| GitLab snippets | polls `https://gitlab.com/explore/snippets` | `-l` |
| Ideone.com | polls `https://ideone.com/recent` | `-i` |
| paste.gg | polls `https://api.paste.gg/v1/pastes` | `-s` |
| Sourcegraph | queries public code via the streaming search API (unauthenticated) | `-q` |
| Hugging Face | polls recent public models, datasets, and Spaces (unauthenticated) | `-H` |
| GitHub activity | public events/commit patches/issues/PRs via GitHub API (optional token; code search needs token) | `-G` |

Additional: `-D` for the web dashboard, `-e`/`-u` to edit search terms/users.

---
> [!IMPORTANT]
> For users upgrading from **< 3.10.0**:
> 
> Detection metadata and severity/confidence scores were added and are indexed in `logs/detections.db`. Existing active instances upgrading from a version **< 3.10.0** are backfilled automatically on first dashboard access. However, I recommend using manual `python3 backfill_detections.py` instead and I highly recommend not to cancel a backfill proccess and not running the manual backfill multiple times as this might brick the application. If you messed up remove the detections table with `rm logs/detections.db` and start again with `python3 backfill_detections.py`. All new detections are recorded automatically and the paste folder structure and behaviour under `data/` remains as it is.

## Setup

```console
./setup.sh
```

Or manually:

```console
pip install -r requirements.txt
```

Required: Python 3, `tmux`, `vi`, `openssl`. See `setup.sh` for details.

## Usage

Start scrapers via the control script:

```console
python3 scavenger.py -a -t
```

Each flag launches a scraper in a detached tmux session. You can combine multiple flags.

Start every scraper plus the dashboard:

```console
python3 scavenger.py --start-all
```

`pastebin-track` is included automatically only when `configs/users.txt` contains at least one non-empty username; otherwise it is skipped with a log message. Explicit `-t` still starts it.

List sessions:
```console
tmux ls
```

Attach to a running scraper:

```console
tmux a -t s-pastebin-archive
```

Detach with `Ctrl+B d`.

Scripts can also be run directly:

```console
python3 scrapers/scraper_pastebin_archive.py
```

Inspect, stop, or restart managed sessions without attaching:

```console
python3 scavenger.py --start-all
python3 scavenger.py --stop-all
python3 scavenger.py --status
python3 scavenger.py --status -a -t
python3 scavenger.py --stop -a -t
python3 scavenger.py --restart -a
python3 scavenger.py --version
```

`--start-all` starts every scraper plus the dashboard; `--stop-all` stops every managed session. Neither can be combined with source flags. `--stop` and `--restart` with no source flags also apply to every managed session; bare `--restart` uses the same `configs/users.txt` check for `pastebin-track` as `--start-all`. For the dashboard, `--status` also checks `https://127.0.0.1:8080/` over HTTPS and reports `unreachable` if the tmux session exists but the site does not respond.

Storage maintenance:

- `python3 scavenger.py --disk-report` — show per-source raw/password/sensitive/archive sizes, log/database sizes, and free disk space.
- `python3 scavenger.py --retention-status` — read-only retention status: current candidates, limits, last run, and next automatic run. It never deletes files.
- `python3 scavenger.py --retention-apply` — manual retention trigger; removes candidates only when retention is enabled.
- `python3 scavenger.py --purge-data` — permanently delete all collected runtime data in `data/`, `archive/`, and `logs/`, stop managed sessions, and recreate clean storage directories; configuration files in `configs/` are preserved.

## Retention

Retention is **disabled by default** in `configs/retention.json`. Nothing is pruned while `"enabled": false`; `--retention-apply` also refuses to run in that state.

When enabled:

- **Automatic runs** happen in scraper processes and the dashboard background loop, at most once per `run_interval_minutes` (default `60`). The interval is shared across the installation, so any running scraper or dashboard can perform the check when it is due.
- **Single-run safety** uses the non-blocking lock file `logs/.retention.lock`. If one process is already checking/applying retention, other simultaneous triggers skip that pass instead of queueing a second run. The last completed run time is recorded in `logs/.retention_last_run`.
- **Raw pastes** older than `raw_max_age_days` (default `90`) are pruned.
- **Archives** are kept newest-first up to `max_archives_per_source` (default `12`) per source; older ZIPs beyond the limit are pruned.
- **Per-source overrides** can set `raw_max_age_days` or `max_archives_per_source` under `source_overrides`.
- **Never pruned:** password hit files (`data/files_with_passwords/`), sensitive hit files (`data/otherSensitivePastes/`), detection rows in `logs/detections.db`, and dashboard history snapshots in `logs/dashboard_history.db`.
- **Dashboard counts:** when retained raw/archive files are pruned, their processed counts are recorded as aggregate offsets in `logs/dashboard_history.db` so the cumulative **Processed files** total stays unchanged.

`--retention-status` is a command to inspect how close each source is to retention and see when the next automatic run is due. `--retention-apply` is only a **manual trigger for when it is needed** - for example, when no scraper or dashboard is running (so automatic maintenance cannot run), immediately after enabling/changing retention, or when you want to free space right away instead of waiting for the next interval. It uses the same global lock, so it cannot overlap an automatic run.

## Dashboard

```console
python3 scavenger.py -D
```

HTTPS at `https://127.0.0.1:8080`, auto-refreshes every 60s.

JSON endpoints:

- `GET /api/stats` — current totals, source stats, top types, and recent detections.
- `GET /api/activity` — daily counts of distinct pastes with primary detections for the last 30 UTC days from `logs/detections.db`, no secret values or paste contents.

## Config

- `configs/searchterms.txt` — one substring per line; prefix a line with `re:` for a Python regex. Email:password detection is always on.
- `configs/users.txt` — target usernames for pastebin (one per line). If non-empty, `--start-all` and bare `--restart` include `pastebin-track` automatically.
- `configs/pastesio.json` — pastes.io API key (optional) and tier (`"free"` or `"pro"`).
- `configs/archive.json` — raw-paste archiving toggle: `enabled` (boolean).
- `configs/retention.json` — optional retention and disk warning thresholds: disabled by default; `raw_max_age_days`, `max_archives_per_source`, `run_interval_minutes`, optional `source_overrides`, and free-space warning/minimum thresholds (`disk_warn_free_mb`, `disk_min_free_mb`, `disk_min_free_percent`).
- `configs/code_search.json` — Sourcegraph public code search queries, `exclude_files` path filter, result/file limits, and pacing sleeps for the unauthenticated `-q` scraper (no API key).
- `configs/huggingface.json` — Hugging Face public repo types/limits, `list_sorts` discovery with cursor rotation, `search_queries`, root-first tree `priority_dirs`, file-size cap, request/rate-limit controls, and pacing sleeps for the unauthenticated `-H` scraper (no API key).
- `configs/github_activity.json` — GitHub public events/issues/PR/commit search settings, pacing, request budgets, and an optional `token` (empty = anonymous low-volume; code search queries require a token). Fine-grained public read token strongly recommended.

## Collected Pastes

```
data/
├── raw_pastes/               # All downloaded pastes
├── files_with_passwords/     # Pastes where passwords have been found
└── otherSensitivePastes/     # Pastes with other sensitive data defined by searchterms.txt
```

> When archiving is enabled and a source exceeds 48000 raw files, they are zipped and moved to `archive/`. Set `"enabled": false` in `configs/archive.json` to disable this.

## Files

| File | Purpose |
|------|---------|
| `scavenger.py` | Control script - launches modules via tmux |
| `classes/utility.py` | Shared helpers: detection, scoring, SQLite stores, archive, scraper loop |
| `classes/storage.py` | Disk reporting, optional retention, processed offsets, and free-space guards |
| `classes/dashboard_history.py` | Aggregate dashboard history snapshots and processed-count offsets |
| `backfill_detections.py` | One-time backfill for the SQLite detection index |
| `scrapers/scraper_*.py` | One scraper per source |
| `dashboard.py` | Web dashboard |
| `setup.sh` | Setup to create dirs and install dependencies |

## License

[MIT](LICENSE) © rndinfosecguy

## Disclaimer

This software is provided for educational and research purposes only. Users are solely responsible for compliance with applicable laws and terms of service of any data source. Do not use this tool to store or distribute stolen data.
