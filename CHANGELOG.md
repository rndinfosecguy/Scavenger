# Changelog

## 3.22.0 — 2027-01-02

### Added
- **Next crawl countdown and crawl activity** — the dashboard sources table and `scavenger.py --status` now show the next crawl countdown (`in Xm`, `in Xh`, `due now`, `crawling now`, `stopped`, `never`) based on each scraper's configured/default pass interval. The dashboard highlights `crawling now` when the managed tmux session is active and a crawl is due, and checks tmux sessions with a short 5-second cache.

### Changed
- **Dashboard sources column** — replaced Last activity with Next crawl in both dashboard variants, including sorting and live `/api/stats` updates; the API also exposes `next`, `next_ts`, and `crawling` fields.

## 3.21.3 — 2027-01-02

### Fixed
- **Storage write and purge safety** — raw paste writes are atomic and hit directories are created automatically; disk-refused hit saves are deferred instead of marking pastes processed; scrapers restart writes cleanly after disk pressure and no longer skip incomplete raw files; CLI/backfill paths anchor to the repository root; purge aborts when session state is unknown or writers do not exit, and shutdown handlers cover `SIGHUP`.

## 3.21.2 — 2027-01-01

### Fixed
- **Dashboard scan resilience and caching** — malformed hit filenames and files disappearing or becoming unreadable during scans no longer break dashboard rendering or backfill; concurrent cache misses now share one build, file counts use `scandir`, and top/recent/activity queries reuse cached results to avoid slow reload spikes.
- **Backfill reliability** — locked or failed backfill attempts now use a retry cooldown, completed backfills clear cached detection/activity data, `/api/activity` triggers legacy backfill, and read-only checks avoid creating SQLite/tracker files.
- **Dashboard routing and logging** — query strings and trailing slashes are accepted consistently; control/ANSI characters are sanitized from request logs; paste.gg recent links use the anonymous paste URL.
- **Last-crawled handling** — unreadable timestamp files and future timestamps no longer cause errors or false “active” status.
- **Archive counting** — archive scans skip directories/symlinks and tolerate archive directory read errors.
- **Dashboard TLS certificate** — certificate generation now creates `logs/`, installs the certificate atomically, reports openssl failures cleanly, and no longer crashes with `FileNotFoundError` on a fresh checkout.
- **Scraper reliability** — GitHub Activity now isolates item errors, retries transient raw/API failures without permanently skipping files, handles comment pagination, enforces configured commit/file limits, and stops saving partial issues on comment failures; Sourcegraph retries transient raw failures and stops all queries on critical disk space; Hugging Face respects `skip_lfs`, avoids suffix-collision hit deletion, handles tree truncation/cursors safely, and does not mark failed repos/files complete; Pastebin track pauses cleanly on disk pressure and tolerates missing `users.txt`; GitLab skips gzip/zip snippet archives; Pastecode retries responses without `<pre>`; Paste.gg/Pastes.io validate IDs; GitHub Gists reload search terms; archiving installs ZIPs atomically and cleans temp files on failure.

### Changed
- **CLI, editor, and setup safety** — editor flags can no longer be combined, editor launch falls back from `vi` to `vim` with failure reporting, backfill script failures return nonzero exit codes, and `setup.sh` aborts if a storage directory cannot be created.

## 3.21.1 — 2026-12-28

### Changed
- **Dashboard metric label** — renamed "Processed pastes" to "Processed files" in the dashboard summary metrics.

## 3.21.0 — 2026-12-27

### Added
- **Storage reporting** — added `--disk-report` for per-source raw, password-hit, sensitive-hit, archive, log, database, and free-space usage.
- **Optional retention policy** — disabled by default via `configs/retention.json`; supports raw-paste max age, archive count limits per source, per-source overrides, and configurable free-space warning/minimum thresholds.
- **Automatic retention** — throttled maintenance hook runs at most once per `run_interval_minutes` (default 60) from scraper/dashboard processes with a shared non-blocking lock and timestamp so simultaneous triggers skip instead of overlapping.
- **Retention inspection and manual trigger** — `--retention-status` shows candidates, last run, and next automatic run without deleting files; `--retention-apply` manually applies retention when enabled.
- **Processed-count offsets** — retained raw/archive deletions record aggregate offsets in `logs/dashboard_history.db`, preserving cumulative dashboard Processed pastes totals without pruning detection rows or history snapshots.
- **Free-space protection** — startup disk-space notices in the control script and scrapers; archive saves and scraper fetches/writes pause gracefully when critical free-space thresholds are reached.
- **Full data purge** — `--purge-data` stops managed sessions, deletes `data/`, `archive/`, and `logs/`, and recreates clean storage directories after explicit `PURGE` confirmation.
- **Colored control output** — colorized control panel, status table, help text, disk/retention reports, and purge prompts in `scavenger.py`, with ANSI-aware panel alignment in `classes/utility.py`.

### Changed
- **Retention documentation and CLI** — added a Retention section to `README.md` explaining automatic operation, locking, limits, and when to use the manual trigger; renamed the read-only check to `--retention-status`.
- **Dashboard processed counts** — added per-source processed offsets and fixed archive source-prefix matching so `github_activity` archives are not counted under `github`.

## 3.20.1 — 2026-12-22

### Security
- **Dashboard output escaping** — HTML-escaped detection labels, source labels, severity values, and version output in server-rendered markup and JavaScript live updates to prevent stored HTML/script injection.
- **HTTP security headers** — added Content-Security-Policy, X-Content-Type-Options, X-Frame-Options, Referrer-Policy, and Permissions-Policy to dashboard responses; switched dashboard HTML and JSON API responses to `Cache-Control: no-store`.

### Changed
- **Dashboard version display removed** — removed the header version badge and footer version number from the dashboard UI; release metadata remains in `VERSION` and `scavenger.py --version`.

## 3.20.0 — 2026-12-22

### Added
- **Dashboard activity chart** — responsive SVG activity chart with 7D/30D range selection, hover/touch/keyboard crosshair and tooltip, UTC labels, empty/unavailable/error states, stale-chart preservation, and cached `/api/activity` data.
- **Historical dashboard snapshots** — hourly aggregate-only counter snapshots in `logs/dashboard_history.db`, written only by the dashboard server background task, used for raw-paste daily net changes and active-source history.
- **Live update controls** — pause/resume automatic refresh, live status indicator, new-row and metric update highlights, reduced-motion support, and accessible chart/focus behavior.

### Changed
- **Dashboard design system and layout** — 4px spacing scale, panel surfaces/radii, continuous summary statistics strip, reordered sections (Recent Detections 60% left, Top Detection Categories 40% right), responsive layouts from 320–1920px, compact header/footer, and polished footer/version display.
- **Summary metrics** — four metrics with contextual daily stats, neutral values, lime active-source emphasis, accurate detection-index daily counts, and preserved raw-paste count semantics.
- **Recent detections** — reorganized Time | Detection category | Source | Severity columns, simplified severity styling, aligned source marks, and preserved link and privacy-modal behavior.
- **Top detection categories** — compact ranking bars scaled relative to the top category, correct all-primary-detection percentage denominator, and improved spacing.
- **Sources table** — clarified headers, Active/Stale/Unknown statuses, sortable columns with persisted order, zero-value muting, right-aligned Last activity, and mobile card layout.
- **Dashboard API** — `/api/stats` includes summary, history, and top totals; `/api/activity` returns fixed 30-day daily counts of distinct pastes with primary detections, cached for 60 seconds and without parameters.
- **Accessibility and interaction** — keyboard navigation, visible focus indicators, reduced-motion support, restrained transitions, and non-color status text.

### Fixed
- Corrected responsive overflow, clipped metric values, source-symbol alignment, and stale/empty/unavailable dashboard states.

## 3.19.0 — 2026-12-21

### Added
- **Dashboard activity API** — `GET /api/activity` returns daily `primary_detections_per_day` buckets for the last 30 UTC days from `logs/detections.db` (missing days filled with `0`, aggregate date/count only, no secret values or paste contents).

## 3.18.1 — 2026-12-21

### Fixed
- **Dashboard recent-detection links** — filesystem-fallback ID decoding now restores Sourcegraph, Hugging Face, and GitHub Activity IDs so links work before detection DB backfill is ready; mirrored in dashboard_safe label decoding.
- **Dashboard source ordering** — moved GitHub Activity directly below GitHub Gists.
- **Recent-detection source badges** — fixed tag badge shrinking for long source names and added ellipsis cutoff for source labels, preserving identical badge sizes.

## 3.18.0 — 2026-12-20

### Added
- **GitHub activity scraper** — new `-G`/`--github-activity` source polls public GitHub Events (`PushEvent`) and fetches commit patches, searches public issues/PRs (with optional comment fetches), and supports optional token-gated code search. Separate source ID `github_activity` distinguishes it from the existing HTML gist crawler (`github`, now labeled GitHub Gists).
- **GitHub activity config** — `configs/github_activity.json` with optional empty `token`, event/search limits, search pacing, per-pass request budget, and rate-limit margin; anonymous mode logs a clear notice and skips code search queries.
- **Dashboard/backfill registration** — `github_activity` source maps/links (`GA`, GitHub Activity, clickable github.com paths), backfill parsing, placeholder dirs, and trigger-able via `--start-all`.

### Changed
- **Dashboard labels** — existing `github` gist source display label is now `GitHub Gists`; source ID/data paths remain unchanged.

## 3.17.0 — 2026-12-20

### Changed
- **Hugging Face discovery yield** — repo types now default to `spaces`, `datasets`, `models` with per-type caps; polls both `lastModified` and `createdAt` with cursor rotation (`huggingface_cursors`), optional `search_queries`, and priority discovery for higher-yield repos.
- **Root-first tree scanning** — non-recursive root tree first, then targeted `priority_dirs` (bounded by `max_tree_requests_per_repo`), avoiding directory-heavy recursive scans; recursive mode remains available.
- **File selection** — skips low-signal generated tokenizer/model metadata, expands eligible code/config/HTML/IaC extensions and credential filenames, and prioritizes secret-like names/notebooks/scripts. Keeps 256 KiB file cap, 100 files/pass, and 30-minute pass sleep.
- **Rate limiting** — added local sliding-window request limiter, `ratelimit-policy` parsing, configurable safety margin (default 40), hard per-pass request budget (default 320), and clean pass stop without advancing unprocessed state.
- **Observability** — per-pass stats log now reports per-repo-type listed/unchanged/blocked/tree/eligible/fetched/skipped/detection/dedup/hit counts plus requests used and remaining quota.

## 3.16.0 — 2026-12-20

### Added
- **Hugging Face public repos scraper** — new unauthenticated `-H`/`--huggingface` source polls recently updated public models, datasets, and Spaces, reads recursive trees, and fetches small text/code/config/notebook files (with `.ipynb` cell extraction) under tight size/binary/LFS caps.
- **Rate-limit-aware crawling** — serial requests with configurable delays, per-pass repo/file caps, `ratelimit` header handling, `Retry-After` support, exponential backoff, and skip tracking for private/gated/blocked repos.
- **Hugging Face state** — `huggingface_repos`, `huggingface_files`, and `seen_huggingface_values` state in `logs/tracker.db` to skip unchanged repos/files, handle updated file versions, and deduplicate repeated literal detections.
- **Config** — `configs/huggingface.json` with no credential fields.

### Changed
- Registered `huggingface` in the control script, setup dirs, detection backfill, dashboard source maps/links, and placeholder storage dirs. Detection applies the shared strict keyword/confidence gate (60) and precision filters.

## 3.15.0 — 2026-12-20

### Added
- **Start all / stop all commands** — `--start-all` launches every scraper plus the dashboard; `--stop-all` stops every managed session. Neither can be combined with source flags.
- **Conditional Pastebin user track** — `--start-all` and bare `--restart` include `pastebin-track` only when `configs/users.txt` has at least one non-empty username; otherwise they log a skip message. Explicit `-t` still starts it regardless.

## 3.14.0 — 2026-12-20

### Added
- **Detection precision filters** — context-aware placeholder filtering (test/fixture/example/doc/rule paths, placeholder values and nearby markers), stricter assignment regexes, complete-PEM validation for private keys, JWT payload validation, database URL placeholder checks, tightened OpenAI key matching, and Google client-config key downgrade.
- **Sourcegraph accuracy controls** — `configs/code_search.json` now has `exclude_files` path exclusions for queries; Sourcegraph applies strict keyword context, a minimum confidence gate (60) that skips low-confidence/placeholder hits while retaining raw files, and deduplicates repeated literal secret values across files via `seen_sourcegraph_values`.
- **Backfill filtering** — Sourcegraph detection backfill applies the same strict filters and removes stale rows for rescanned Sourcegraph pastes.

### Changed
- **Sourcegraph keyword policy** — keyword-only matches require credential-shaped assignment context; bare terms in docs, commands, lists, and regex definitions are rejected.
- **Assignment matching** — password/API key/secret assignment patterns now require literal/token-shaped values and ignore environment lookups, property access, function calls, and test sentinels.

## 3.13.0 — 2026-12-19

### Added
- **Sourcegraph public code search scraper** — new `-q`/`--sourcegraph` source searches public code unauthenticated via the Sourcegraph streaming API, fetches small matching files (with snippet fallback), and stores detections under the new `sourcegraph` source.
- **Code search config** — `configs/code_search.json` controls queries, per-query result caps, file-size limits, item/query/pass sleeps, and backoff. Defaults are intentionally slow (30-minute passes, serial requests) to stay friendly to unauthenticated rate limits.
- **Source registration** — sourcegraph added to setup storage dirs, detection backfill, dashboard source stats, and clickable recent-detection links.

## 3.12.1 — 2026-12-19

### Changed
- **Cleanup** — removed unused imports and the unused `ScavUtility.analyze_content()` compatibility wrapper; GitHub gist, Pastebin track, and Pastes.io scrapers now use the shared `save_paste()` helper instead of duplicating save/detection logic.
- **Placeholder folders** — corrected the `pastesoi` placeholder directories to `pastesio` to match the runtime source name.
- **Repository ignores** — expanded `.gitignore` for runtime data, logs, archives, plans, and local artifacts while keeping placeholder READMEs trackable.

### Fixed
- **Stale log file** — removed the tracked empty `logs/findSensitiveData_othersensitivedata.log`.

## 3.12.0 — 2026-12-18

### Added
- **Clickable recent detections** — recent detection rows now link to the original paste URL and open in a new browser tab. `/api/stats` recent entries include the `url` field.

## 3.11.0 — 2026-12-18

### Added
- **Detection backfill progress** — automatic backfill logs start, periodic processed/total progress, and completion to the dashboard server log; manual `backfill_detections.py` runs log the same progress in the terminal.

## 3.10.2 — 2026-12-17

### Changed
- **Recent detections spacing** — reduced the source column width so severity badges sit closer to the source name.

## 3.10.1 — 2026-12-17

### Fixed
- **Automatic detection backfill** — existing hit files are now indexed automatically on first dashboard access when the detection database has no `backfilled_at` marker, using a filesystem lock and a `meta` table. This prevents legacy detections from disappearing after the first new detection. `backfill_detections.py` remains available for a forced manual rescan.

## 3.10.0 — 2026-12-17

### Added
- **Severity and confidence scoring** — detections receive `high`/`medium`/`low` severity and 0-100 confidence using a deterministic table; placeholder values lower confidence.
- **SQLite detection index** — new `logs/detections.db` stores all matches with primary flags, labels, scores, and timestamps. Existing paste directories and filenames are unchanged.
- **Backfill script** — `python3 backfill_detections.py` indexes existing hit files read-only, preserving labels and file mtimes.

### Changed
- **Dashboard** — recent detections show severity and confidence from the detection index, with file-scan fallback when the database is empty or missing.
- **Tweetbot** — tweets include each leak's severity; queued leaks are prioritized by severity, then confidence, then source priority.

## 3.9.1 — 2026-12-15

### Changed
- **Dashboard readout label** — renamed "Passwords" to "Email:password" to accurately describe the detected credential-pair count.

## 3.9.0 — 2026-12-14

### Added
- **Regex search terms** — `configs/searchterms.txt` now supports `re:<pattern>` entries with cached compilation, invalid/broad pattern filtering, and `-e` validation.
- **Expanded secret detection** — added JWT, Stripe live keys, SendGrid, OpenAI/Anthropic keys, Discord/Slack webhooks, GitLab/npm tokens, and database URLs with credentials.

### Fixed
- **Email:password parsing** — lines now split at the first colon after a valid email, so passwords containing `:` are detected while URL-like values are rejected.

## 3.8.2 — 2026-12-13

### Fixed
- **Transient fetch handling** — non-permanent HTTP failures are no longer marked as crawled; 404/410 remain permanent skips while 429/5xx failures are retried.
- **GitHub discover reliability** — non-200 discover responses now back off instead of being treated as empty successful passes.
- **paste.gg retries** — transient detail and file failures are retried instead of permanently skipping the paste.
- **Pastebin track** — distinguishes permanently missing pastes from transient failures.
- **Archive concurrency** — per-source file locking prevents simultaneous archive operations, with tolerant file deletion.
- **Control script robustness** — tmux commands now have timeouts and shell-quoted paths.
- **Archive config reload** — uses `st_mtime_ns` plus file size for reliable change detection.

## 3.8.1 — 2026-12-12

### Fixed
- **README logo in light mode** — added an inverted light-mode logo (`scavenger_logo_light.png`) and a theme-aware `<picture>` selector. The dashboard continues to use the original `scavenger_logo.png`.

## 3.8.0 — 2026-12-11

### Added
- **Per-source dashboard colors** — each source now gets a stable, distinct color derived from its name, applied to source tags, row status rails, and recent-detection tags. The curated palette probes for collisions so known sources stay visually distinct.

## 3.7.0 — 2026-12-10

### Changed
- **Dashboard visual redesign** — refined terminal-ledger presentation with a wider layout, asymmetric readout, monogram source tags, intentional typography/spacing, live sync status, designed empty states, and responsive stacked source rows. Removed decorative section numbering, redundant tagline, live-feed/sync chips, and secondary cache labels; aligned readout values, improved metadata legibility, and reduced animation noise. Emoji source icons were replaced with typographic tags.

## 3.6.1 — 2026-12-05

### Fixed
- **Tweetbot batch queue** — pending batches now reload each pass, deduplicate queued IDs, and preserve the 4-hour timeout across restarts.
- **Tweetbot Ideone links** — source-aware ID extraction prevents trailing digits from truncating Ideone IDs.
- **`setup.sh` Debian/Ubuntu detection** — `apt-get` now matches the package-manager case.
- **Legacy database migration** — removed the invalid `PRAGMA database` lookup that caused a `TypeError`.
- **Pastebin track reliability** — added request timeouts and HTTP status checks before writing or analyzing pastes.
- **Dashboard live sections** — the top-detected list and pastes.io attempt count now update through `/api/stats`.
- **pastes.io archiving** — archive checks are throttled to once every 5 minutes instead of every random-ID attempt.

## 3.6.0 — 2026-12-01

### Added
- **Archiving toggle** — `configs/archive.json` controls whether raw-paste archiving runs (`enabled`, default `true`). The threshold is fixed at 48000 files. Settings reload when the file changes; missing or invalid config falls back safely.

### Changed
- **Archive names and dashboard counts** — new archives include their exact paste count (`<source>_<timestamp>_n<count>.zip`). The dashboard sums those counts and uses 48000 for legacy zips.

## 3.5.2 — 2026-11-29

### Fixed
- **Live recent detections** — the recent-detections container is now always rendered (hidden when empty), so detections that appear after page load show up on the next 60s refresh.

## 3.5.1 — 2026-11-26

### Fixed
- **Dashboard health in `--status`** — the dashboard row now shows `online` only when its tmux session exists and `https://127.0.0.1:8080/` responds. A running session with no HTTP response shows `unreachable`; no session shows `offline`.

## 3.5.0 — 2026-11-26

### Added
- **Live dashboard source table** — per-source counts, online state, and last-crawled text now refresh through `/api/stats` without a page reload.
- **Control-script lifecycle commands** — `--status`, `--stop`, `--restart`, and `--version`. Starting an already-running session now reports `already running` instead of a tmux error. `--stop`/`--restart` with no source flags apply to all managed sessions.

### Changed
- **Dashboard scan caching** — detection, top-type, recent, and stat scans share a 15s cache, avoiding repeated filesystem walks on each request.
- **Refresh interval docs** — dashboard documentation is now consistently 60s.

### Fixed
- **Dashboard shutdown** — added the missing `sys` import, `SIGTERM` handling, and an `if __name__ == "__main__"` guard around server startup.

## 3.4.0 — 2026-11-24

### Added
- **Longer time units on the dashboard** — crawler status now shows days after 24h (`1d 3h ago`) and years after 365 days (`1y 35d ago`). Recent detections also roll up to years (`1y ago`).

## 3.3.0 — 2026-11-22

### Added
- **Mobile-responsive dashboard** — the dashboard now adapts to small screens (≤480px). Source table scrolls horizontally with proportionally scaled columns. Stat cards switch to 2-column layout. Top-detected bars use fixed widths for consistent alignment. Logo, padding, and font sizes scale down. No layout changes on desktop.

## 3.2.0 — 2026-11-20

### Added
- **Recent detections feed on the dashboard** — shows the last 10 detected pastes with timestamp, source, and detection type. Updates live via the `/api/stats` endpoint without page refresh. Includes `collect_recent()` and corresponding CSS/JS.

## 3.1.3 — 2026-11-19

### Fixed
- **Dashboard page truncated in browser** — `Content-Length` was calculated using character count instead of byte count. Multi-byte Unicode characters (box-drawing, emoji) caused the reported length to be shorter than the actual page, making browsers stop reading before the closing HTML tags and JavaScript. The page now reports correct byte-length headers.

## 3.1.2 — 2026-11-19

### Fixed
- **Status column alignment** — status dots now align vertically across all source rows. Time text (`3m ago`, `1h 15m ago`) is right-aligned with a fixed minimum width so the dots don't shift when time strings differ in length.

## 3.1.1 — 2026-11-19

### Fixed
- **Label cleanup in standalone scrapers** — `scraper_github.py`, `scraper_pastebin_track.py`, and `scraper_pastesio.py` still used the old value-based label (`sanitize_filename(sensitive[0][1])`) instead of the category name. This caused filenames like `before_content_{id}` instead of `secret_assignment_{id}`. Now all 9 scrapers consistently use the detection category name as the filename prefix.

## 3.1.0 — 2026-11-18

### Search terms
- **Auto-reload** — scrapers now detect changes to `configs/searchterms.txt` on each pass and reload automatically. No more restart needed after editing. (`-e` shows "will be picked up automatically on the next pass".)
- **Validation** — editing via `-e` now warns if a term is too short (≤3 chars) or overlaps with a built-in precise pattern.

### Dashboard
- **Last-crawled timestamps** — each source row shows when it last completed a pass (`· 3m`, `· 1h 15m`, `· never`)
- **Online/offline by timestamp** — a source is considered offline if no crawl happened in the last hour, regardless of tmux sessions. The old tmux-based check (which could show orphaned sessions as "online") is replaced entirely.
- **Graceful shutdown** — `Ctrl+C` now exits cleanly with a shutdown message.
- **Fixed SSL handshake hang** — replaced `serve_forever()` with an interruptible `handle_request()` loop. Stuck TLS connections no longer block the server.

### Other
- **Semantic versioning** — added `VERSION` file and `CHANGELOG.md`.
- **Version badge in README** with link to changelog.

## 3.0.0 — 2026-11-18

### Major changes
- **Complete rework of the control script** — switched from cryptic numbered flags (`-0`..`-9`) to mnemonic letter flags (`-a`, `-t`, `-g`, etc.). The help panel is now auto-generated from a data-driven module registry.
- **Data-driven module system** — adding a new scraper is a single line in the `SCRAPERS` list. Argument parsing, panel display, and tmux dispatch are all generated automatically.
- **`os.system()` replaced with `subprocess.run()`** throughout the control script.
- **Shared scraper loop** — 6 of 9 scrapers now use the new `run_scraper()` helper from `classes/utility.py`, centralizing the common infinite-loop pattern (archive, fetch listing, parse links, analyze, save, sleep).
- **Consistent naming** — scraper files renamed to `scraper_<source>.py` and moved to a `scrapers/` subdirectory. tmux sessions renamed to `s-<source>`.
- **Web dashboard overhaul** — new dark hacker aesthetic with JetBrains Mono font, CRT scan-line overlay, terminal-style source table with scraper status column, archive count estimates, and top-detected-types section.
- **Search term auto-reload** — scrapers now detect file changes to `configs/searchterms.txt` on each pass and reload automatically. No more restart required after editing search terms.
- **Search term validation** — editing via `-e` now warns about terms that are too short or overlap with built-in precise patterns.
- **Graceful shutdown** — all scrapers respond instantly to `Ctrl+C`/`SIGTERM` via `KeyboardInterrupt` in signal handlers.
- **paste.gg scraper** added (`-s`/`--pastegg`).
- **Ideone.com scraper** added (`-i`/`--ideone`).
- **Dashboard fixes** — fixed path traversal vulnerability, added socket timeout for stuck TLS handshakes, replaced `serve_forever()` with interruptible `handle_request()` loop.
- **False positive reduction** — password/API key/secret assignment minimum length raised from 6 to 12 characters. Added precise regex patterns for Google API keys and SQL inserts targeting sensitive tables.
- **Label cleanup** — sensitive file labels now use detection category names instead of raw matched values.
- **Tweetbot fixes** — dpaste 9-char ID truncation fixed. GitLab regex anchor fixed. GitHub moved to lowest priority in the source tuple.
- **Logo integration** — `scavenger_logo.png` with transparent background. Dashboard header shows the logo.

### File structure changes
- `scavenger.py` — rewritten (data-driven registry, mnemonic flags, subprocess)
- `classes/utility.py` — added `run_scraper()`, `save_paste()`, `setup_signals()`
- `scrapers/` — new directory containing all 9 scraper files
- `scrapers/scraper_ideone.py` — new (ideone.com)
- `scrapers/scraper_pastegg.py` — new (paste.gg)
- `dashboard.py` — overhauled UI, fixed security issues
- `AGENTS.md` — rewritten
- `README.md` — rewritten
- Deleted: `pbincomArchiveScrape.py`, `pbincomTrackUser.py`, `pbincomIOscrape.py`, `gbingistscrape.py`, `dpastesiteScrape.py`, `pastecodeScrape.py`, `gitlabsnippetScrape.py`