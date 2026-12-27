"""Disk usage reporting, optional retention, and free-space guards."""

import contextlib
import copy
import json
import os
import re
import shutil
import time

try:
    import fcntl
except ImportError:
    fcntl = None

RETENTION_CONFIG = "configs/retention.json"
RETENTION_LOCK = "logs/.retention.lock"
RETENTION_LAST_RUN = "logs/.retention_last_run"
DEFAULT_CONFIG = {
    "enabled": False,
    "raw_max_age_days": 90,
    "max_archives_per_source": 12,
    "run_interval_minutes": 60,
    "keep_hit_files": True,
    "disk_warn_free_mb": 1024,
    "disk_min_free_mb": 256,
    "disk_min_free_percent": 2.0,
    "source_overrides": {},
}
_FALLBACK_SOURCES = [
    "pastebin", "pastesio", "github", "dpaste", "pastecode", "gitlab",
    "ideone", "pastegg", "sourcegraph", "huggingface", "github_activity",
]


def _sources():
    try:
        from classes.utility import DETECTION_SOURCES
        return list(DETECTION_SOURCES)
    except Exception:
        return list(_FALLBACK_SOURCES)


def _number(value, default, minimum=0, maximum=None, integer=False, allow_zero=True):
    if isinstance(value, bool):
        return default
    if not isinstance(value, (int, float)):
        return default
    if integer and int(value) != value:
        return default
    if value < minimum:
        return default
    if not allow_zero and value == 0:
        return default
    if maximum is not None and value > maximum:
        return default
    return int(value) if integer else float(value)


def _bool(value, default):
    return value if isinstance(value, bool) else default


_CONFIG_CACHE = {"key": None, "value": None}


def load_retention_config(path=RETENTION_CONFIG):
    """Load retention/disk settings, falling back to safe disabled defaults."""
    try:
        stat = os.stat(path)
        cache_key = (path, stat.st_mtime_ns, stat.st_size)
    except OSError:
        cache_key = (path, None, None)
    if _CONFIG_CACHE["key"] == cache_key and _CONFIG_CACHE["value"] is not None:
        return copy.deepcopy(_CONFIG_CACHE["value"])
    raw = {}
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            raw = data
    except (OSError, ValueError):
        raw = {}
    cfg = dict(DEFAULT_CONFIG)
    cfg["enabled"] = _bool(raw.get("enabled"), False)
    cfg["keep_hit_files"] = _bool(raw.get("keep_hit_files"), True)
    cfg["raw_max_age_days"] = _number(raw.get("raw_max_age_days"), 90, 1, integer=True)
    cfg["max_archives_per_source"] = _number(
        raw.get("max_archives_per_source"), 12, 0, integer=True
    )
    cfg["run_interval_minutes"] = _number(
        raw.get("run_interval_minutes"), 60, 1, integer=True
    )
    cfg["disk_warn_free_mb"] = _number(raw.get("disk_warn_free_mb"), 1024, 0)
    cfg["disk_min_free_mb"] = _number(raw.get("disk_min_free_mb"), 256, 0)
    cfg["disk_min_free_percent"] = _number(
        raw.get("disk_min_free_percent"), 2.0, 0, 100
    )
    overrides = raw.get("source_overrides")
    if not isinstance(overrides, dict):
        overrides = {}
    clean_overrides = {}
    for source, values in overrides.items():
        if not isinstance(source, str) or not isinstance(values, dict):
            continue
        item = {}
        if "raw_max_age_days" in values:
            item["raw_max_age_days"] = _number(
                values.get("raw_max_age_days"), cfg["raw_max_age_days"], 1, integer=True
            )
        if "max_archives_per_source" in values:
            item["max_archives_per_source"] = _number(
                values.get("max_archives_per_source"), cfg["max_archives_per_source"],
                0, integer=True,
            )
        if item:
            clean_overrides[source] = item
    cfg["source_overrides"] = clean_overrides
    _CONFIG_CACHE["key"] = cache_key
    _CONFIG_CACHE["value"] = copy.deepcopy(cfg)
    return copy.deepcopy(cfg)


def _source_policy(cfg, source):
    policy = {
        "raw_max_age_days": cfg["raw_max_age_days"],
        "max_archives_per_source": cfg["max_archives_per_source"],
    }
    policy.update((cfg.get("source_overrides") or {}).get(source, {}))
    return policy


def _dir_stats(path):
    files = 0
    total = 0
    try:
        entries = os.scandir(path)
    except OSError:
        return 0, 0
    with entries:
        for entry in entries:
            try:
                if entry.is_file(follow_symlinks=False):
                    files += 1
                    total += entry.stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return files, total


def _archive_entries(sources):
    result = {source: [] for source in sources}
    other = []
    try:
        entries = os.scandir("archive")
    except OSError:
        return result, other
    with entries:
        for entry in entries:
            try:
                if not entry.is_file(follow_symlinks=False) or not entry.name.endswith(".zip"):
                    continue
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            matched = None
            for source in sorted(sources, key=len, reverse=True):
                if entry.name.startswith(source + "_"):
                    matched = source
                    break
            item = {
                "path": entry.path,
                "name": entry.name,
                "bytes": int(stat.st_size),
                "mtime": float(stat.st_mtime),
            }
            if matched:
                result[matched].append(item)
            else:
                other.append(item)
    return result, other


def disk_space_status(required_bytes=0, cfg=None, path="."):
    cfg = cfg or load_retention_config()
    try:
        usage = shutil.disk_usage(path)
        total = int(usage.total)
        free = int(usage.free)
        used = int(usage.used)
    except OSError as e:
        return {
            "level": "critical",
            "total_bytes": 0,
            "free_bytes": 0,
            "used_bytes": 0,
            "free_percent": 0.0,
            "required_bytes": int(required_bytes or 0),
            "summary": "unable to read disk usage: " + str(e),
        }
    effective_free = max(0, free - int(required_bytes or 0))
    free_percent = (effective_free / total * 100.0) if total else 0.0
    min_bytes = int(cfg["disk_min_free_mb"] * 1024 * 1024)
    warn_bytes = int(cfg["disk_warn_free_mb"] * 1024 * 1024)
    level = "ok"
    if effective_free < min_bytes or free_percent < cfg["disk_min_free_percent"]:
        level = "critical"
    elif effective_free < warn_bytes:
        level = "warn"
    return {
        "level": level,
        "total_bytes": total,
        "free_bytes": free,
        "effective_free_bytes": effective_free,
        "used_bytes": used,
        "free_percent": free_percent,
        "required_bytes": int(required_bytes or 0),
        "summary": (
            _format_bytes(effective_free) + " free / " + _format_bytes(total)
            + " (" + f"{free_percent:.1f}%" + ")"
        ),
    }


def _format_bytes(value):
    value = float(value or 0)
    units = ("B", "KB", "MB", "GB", "TB")
    index = 0
    while value >= 1024 and index < len(units) - 1:
        value /= 1024.0
        index += 1
    return f"{value:.1f} {units[index]}"


def format_bytes(value):
    return _format_bytes(value)


def archive_file_count(name):
    """Return embedded archive count, matching dashboard count_archived."""
    match = re.search(r'_n(\d+)(?:_\d+)?\.zip$', name)
    if match:
        return int(match.group(1))
    try:
        from classes.utility import ARCHIVE_THRESHOLD
        return int(ARCHIVE_THRESHOLD)
    except Exception:
        return 48000


def disk_usage_report(cfg=None):
    cfg = cfg or load_retention_config()
    sources = _sources()
    archives_by_source, other_archives = _archive_entries(sources)
    source_rows = {}
    totals = {
        "raw_files": 0, "raw_bytes": 0,
        "password_files": 0, "password_bytes": 0,
        "sensitive_files": 0, "sensitive_bytes": 0,
        "archive_files": 0, "archive_bytes": 0,
    }
    for source in sources:
        raw_f, raw_b = _dir_stats("data/raw_pastes/" + source)
        pw_f, pw_b = _dir_stats("data/files_with_passwords/" + source)
        sec_f, sec_b = _dir_stats("data/otherSensitivePastes/" + source)
        arc = archives_by_source.get(source, [])
        arc_f = len(arc)
        arc_b = sum(item["bytes"] for item in arc)
        source_rows[source] = {
            "raw": {"files": raw_f, "bytes": raw_b},
            "passwords": {"files": pw_f, "bytes": pw_b},
            "sensitive": {"files": sec_f, "bytes": sec_b},
            "archives": {"files": arc_f, "bytes": arc_b},
        }
        totals["raw_files"] += raw_f
        totals["raw_bytes"] += raw_b
        totals["password_files"] += pw_f
        totals["password_bytes"] += pw_b
        totals["sensitive_files"] += sec_f
        totals["sensitive_bytes"] += sec_b
        totals["archive_files"] += arc_f
        totals["archive_bytes"] += arc_b
    logs_files, logs_bytes = _dir_stats("logs")
    databases = []
    for name in ("detections.db", "tracker.db", "dashboard_history.db"):
        total_bytes = 0
        found = False
        for suffix in ("", "-wal", "-shm"):
            path = "logs/" + name + suffix
            try:
                if os.path.isfile(path):
                    found = True
                    total_bytes += os.path.getsize(path)
            except OSError:
                pass
        if found:
            databases.append({"path": "logs/" + name, "bytes": total_bytes})
    other_bytes = sum(item["bytes"] for item in other_archives)
    disk = disk_space_status(cfg=cfg)
    data_bytes = totals["raw_bytes"] + totals["password_bytes"] + totals["sensitive_bytes"]
    return {
        "sources": source_rows,
        "totals": totals,
        "data_bytes": data_bytes,
        "archive_bytes": totals["archive_bytes"] + other_bytes,
        "other_archive_files": len(other_archives),
        "other_archive_bytes": other_bytes,
        "logs": {"files": logs_files, "bytes": logs_bytes},
        "databases": databases,
        "disk": disk,
        "config": cfg,
    }


def format_disk_report(report):
    lines = []
    lines.append("Scavenger disk usage")
    lines.append("Storage root: " + os.getcwd())
    disk = report["disk"]
    lines.append(
        "Free space: " + disk["summary"]
        + " [" + disk["level"].upper() + "]"
    )
    cfg = report["config"]
    lines.append(
        "Thresholds: warn below " + str(cfg["disk_warn_free_mb"]) + " MB; "
        "critical below " + str(cfg["disk_min_free_mb"]) + " MB or "
        + f"{cfg['disk_min_free_percent']:.1f}% free"
    )
    header = (
        f"{'source':<18} {'raw files':>10} {'raw size':>10} "
        f"{'pw files':>9} {'pw size':>10} {'sec files':>10} {'sec size':>10} "
        f"{'archives':>8} {'archive size':>13}"
    )
    lines.append("")
    lines.append(header)
    lines.append("-" * len(header))
    for source in _sources():
        row = report["sources"][source]
        lines.append(
            f"{source:<18} {row['raw']['files']:>10} {_format_bytes(row['raw']['bytes']):>10} "
            f"{row['passwords']['files']:>9} {_format_bytes(row['passwords']['bytes']):>10} "
            f"{row['sensitive']['files']:>10} {_format_bytes(row['sensitive']['bytes']):>10} "
            f"{row['archives']['files']:>8} {_format_bytes(row['archives']['bytes']):>13}"
        )
    totals = report["totals"]
    lines.append("-" * len(header))
    lines.append(
        f"{'TOTAL':<18} {totals['raw_files']:>10} {_format_bytes(totals['raw_bytes']):>10} "
        f"{totals['password_files']:>9} {_format_bytes(totals['password_bytes']):>10} "
        f"{totals['sensitive_files']:>10} {_format_bytes(totals['sensitive_bytes']):>10} "
        f"{totals['archive_files']:>8} {_format_bytes(totals['archive_bytes']):>13}"
    )
    if report.get("other_archive_files"):
        lines.append(
            "Unmatched archive files: " + str(report["other_archive_files"])
            + " files, " + _format_bytes(report["other_archive_bytes"])
        )
    lines.append("")
    lines.append(
        "Logs directory: " + str(report["logs"]["files"]) + " files, "
        + _format_bytes(report["logs"]["bytes"])
    )
    if report["databases"]:
        lines.append("Databases:")
        for item in report["databases"]:
            lines.append("  " + item["path"] + "  " + _format_bytes(item["bytes"]))
    else:
        lines.append("Databases: none found")
    status = "enabled" if cfg["enabled"] else "disabled"
    lines.append("Retention: " + status)
    return "\n".join(lines)


def read_last_retention_run():
    try:
        with open(RETENTION_LAST_RUN) as f:
            return float(f.read().strip())
    except (OSError, ValueError):
        return None


def _write_last_retention_run(ts):
    os.makedirs("logs", exist_ok=True)
    tmp = RETENTION_LAST_RUN + ".tmp." + str(os.getpid())
    try:
        with open(tmp, "w") as f:
            f.write(f"{float(ts):.6f}\n")
        os.replace(tmp, RETENTION_LAST_RUN)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


@contextlib.contextmanager
def _retention_lock():
    os.makedirs("logs", exist_ok=True)
    with open(RETENTION_LOCK, "a+") as lock:
        if fcntl is not None:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        try:
            yield True
        finally:
            if fcntl is not None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _format_duration(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return str(seconds) + "s"
    minutes = seconds // 60
    if minutes < 60:
        return str(minutes) + "m"
    hours = minutes // 60
    if hours < 48:
        rem = minutes % 60
        return str(hours) + "h" + (" " + str(rem) + "m" if rem else "")
    days = hours // 24
    rem = hours % 24
    return str(days) + "d" + (" " + str(rem) + "h" if rem else "")


def _format_timestamp(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))


def retention_report(cfg=None, now=None):
    cfg = cfg or load_retention_config()
    now = float(time.time() if now is None else now)
    sources = _sources()
    archives_by_source, other_archives = _archive_entries(sources)
    rows = {}
    total_candidates = 0
    total_bytes = 0
    for source in sources:
        policy = _source_policy(cfg, source)
        raw_dir = "data/raw_pastes/" + source
        raw_candidates = []
        raw_count = 0
        raw_bytes = 0
        cutoff = now - policy["raw_max_age_days"] * 86400
        try:
            entries = os.scandir(raw_dir)
        except OSError:
            entries = None
        if entries is not None:
            with entries:
                for entry in entries:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    raw_count += 1
                    raw_bytes += int(stat.st_size)
                    if stat.st_mtime < cutoff:
                        raw_candidates.append({
                            "kind": "raw",
                            "path": entry.path,
                            "bytes": int(stat.st_size),
                            "mtime": float(stat.st_mtime),
                        })
        raw_candidates.sort(key=lambda item: (item["mtime"], item["path"]))
        archive_items = sorted(
            archives_by_source.get(source, []),
            key=lambda item: (item["mtime"], item["name"]),
        )
        archive_count = len(archive_items)
        archive_bytes = sum(item["bytes"] for item in archive_items)
        max_count = int(policy["max_archives_per_source"])
        archive_candidates = []
        remaining = list(archive_items)
        while remaining and len(remaining) > max_count:
            item = remaining.pop(0)
            archive_candidates.append({
                "kind": "archive",
                "path": item["path"],
                "bytes": item["bytes"],
                "mtime": item["mtime"],
                "file_count": archive_file_count(item["name"]),
            })
        candidates = raw_candidates + archive_candidates
        candidate_bytes = sum(item["bytes"] for item in candidates)
        total_candidates += len(candidates)
        total_bytes += candidate_bytes
        rows[source] = {
            "policy": policy,
            "raw_count": raw_count,
            "raw_bytes": raw_bytes,
            "archive_count": archive_count,
            "archive_bytes": archive_bytes,
            "raw_candidates": raw_candidates,
            "archive_candidates": archive_candidates,
            "candidate_count": len(candidates),
            "candidate_bytes": candidate_bytes,
        }
    last_run = read_last_retention_run()
    interval_seconds = cfg["run_interval_minutes"] * 60
    next_run = (last_run + interval_seconds) if last_run is not None else now
    return {
        "enabled": bool(cfg["enabled"]),
        "keep_hit_files": bool(cfg["keep_hit_files"]),
        "sources": rows,
        "total_candidates": total_candidates,
        "total_bytes": total_bytes,
        "other_archive_files": len(other_archives),
        "now": now,
        "last_run": last_run,
        "interval_seconds": interval_seconds,
        "next_run": next_run,
        "config": cfg,
    }


def format_retention_report(report):
    cfg = report["config"]
    now = report["now"]
    lines = []
    lines.append("Retention mode: " + ("ENABLED" if report["enabled"] else "DISABLED"))
    lines.append(
        "Policy: raw max age " + str(cfg["raw_max_age_days"]) + " days; "
        "archives max " + str(cfg["max_archives_per_source"]) + "/source; "
        "hit files kept forever"
    )
    if report["enabled"]:
        lines.append(
            "Automatic retention: every " + str(cfg["run_interval_minutes"])
            + " minute(s) while any scraper or dashboard is running"
        )
    else:
        lines.append("Automatic retention: disabled")
    if not report["enabled"]:
        lines.append("No pruning will be applied unless retention is enabled in " + RETENTION_CONFIG + ".")
    last_run = report.get("last_run")
    if last_run is None:
        lines.append("Last retention run: never")
        if report["enabled"]:
            lines.append("Next automatic run: due on the next scraper or dashboard pass")
    else:
        lines.append(
            "Last retention run: " + _format_timestamp(last_run)
            + " (" + _format_duration(now - last_run) + " ago)"
        )
        if report["enabled"]:
            remaining = report["next_run"] - now
            if remaining <= 0:
                lines.append("Next automatic run: due on the next scraper or dashboard pass")
            else:
                lines.append("Next automatic run: in " + _format_duration(remaining))
    lines.append(
        "Candidates: " + str(report["total_candidates"]) + " file(s), "
        + _format_bytes(report["total_bytes"]) + " would be removed"
    )
    lines.append("")
    lines.append(
        f"{'source':<18} {'raw files':>9} {'raw stale':>9} {'raw bytes':>10} "
        f"{'archives':>8} {'arc stale':>9} {'arc bytes':>10} {'candidate size':>15}"
    )
    lines.append("-" * 98)
    for source in _sources():
        row = report["sources"][source]
        lines.append(
            f"{source:<18} {row['raw_count']:>9} {len(row['raw_candidates']):>9} "
            f"{_format_bytes(row['raw_bytes']):>10} {row['archive_count']:>8} "
            f"{len(row['archive_candidates']):>9} {_format_bytes(row['archive_bytes']):>10} "
            f"{_format_bytes(row['candidate_bytes']):>15}"
        )
    lines.append("")
    lines.append("Status is read-only — no files were deleted.")
    return "\n".join(lines)


@contextlib.contextmanager
def _archive_lock(source):
    os.makedirs("archive", exist_ok=True)
    lockpath = "archive/.archive-" + source + ".lock"
    with open(lockpath, "a+") as lock:
        if fcntl is not None:
            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        try:
            yield True
        finally:
            if fcntl is not None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _safe_remove(path, base_dir):
    base = os.path.realpath(base_dir)
    real = os.path.realpath(path)
    if not (real == base or real.startswith(base + os.sep)):
        return False, 0, "path outside expected directory"
    if os.path.islink(path) or not os.path.isfile(path):
        return False, 0, "not a regular file"
    size = int(os.path.getsize(path))
    try:
        os.remove(path)
    except OSError as e:
        return False, 0, str(e)
    return True, size, ""


def _apply_retention_unlocked(cfg, now, report=None):
    report = report or retention_report(cfg, now)
    if report["total_candidates"]:
        from classes.dashboard_history import ensure_processed_offsets_table
        if not ensure_processed_offsets_table():
            return {
                "applied": False,
                "reason": "offset_store_unwritable",
                "removed_count": 0,
                "removed_bytes": 0,
                "offset_added": 0,
                "errors": ["cannot write logs/dashboard_history.db processed_offsets"],
                "skipped_sources": [],
                "report": report,
            }
    from classes.dashboard_history import add_processed_offset
    removed_count = 0
    removed_bytes = 0
    offset_added = 0
    errors = []
    skipped_sources = []
    for source in _sources():
        row = report["sources"][source]
        raw_candidates = row["raw_candidates"]
        archive_candidates = row["archive_candidates"]
        if not raw_candidates and not archive_candidates:
            continue
        with _archive_lock(source) as locked:
            if not locked:
                skipped_sources.append(source)
                continue
            for item in raw_candidates:
                ok, size, err = _safe_remove(item["path"], "data/raw_pastes/" + source)
                if ok:
                    removed_count += 1
                    removed_bytes += size
                    if add_processed_offset(source, 1):
                        offset_added += 1
                    else:
                        errors.append(item["path"] + ": processed offset update failed")
                elif err:
                    errors.append(item["path"] + ": " + err)
            for item in archive_candidates:
                file_count = int(item.get(
                    "file_count", archive_file_count(os.path.basename(item["path"]))
                ))
                ok, size, err = _safe_remove(item["path"], "archive")
                if ok:
                    removed_count += 1
                    removed_bytes += size
                    if add_processed_offset(source, file_count):
                        offset_added += file_count
                    else:
                        errors.append(item["path"] + ": processed offset update failed")
                elif err:
                    errors.append(item["path"] + ": " + err)
    return {
        "applied": True,
        "reason": "enabled",
        "removed_count": removed_count,
        "removed_bytes": removed_bytes,
        "offset_added": offset_added,
        "errors": errors,
        "skipped_sources": skipped_sources,
        "report": report,
    }


def _log_retention_result(result):
    try:
        from classes.utility import log
    except Exception:
        return
    try:
        removed = result.get("removed_count", 0)
        errors = result.get("errors") or []
        skipped = result.get("skipped_sources") or []
        if result.get("reason") == "offset_store_unwritable":
            log("WARN", "retention skipped: cannot update "
                + "logs/dashboard_history.db processed offsets")
        elif result.get("applied") and removed:
            message = (
                "retention pruned " + str(removed) + " file(s), "
                + _format_bytes(result.get("removed_bytes", 0)) + " freed"
            )
            if result.get("offset_added"):
                message += " · recorded " + str(result["offset_added"]) + " processed offset(s)"
            log("OK", message)
        elif result.get("applied"):
            log("INFO", "retention check complete — no files pruned")
        elif errors:
            log("WARN", "retention failed: " + errors[0])
        if skipped:
            log("INFO", "retention skipped locked source(s): " + ", ".join(skipped))
        if result.get("applied") and errors:
            log("WARN", "retention completed with " + str(len(errors)) + " error(s): "
                + errors[0])
    except Exception:
        pass


def apply_retention(cfg=None, now=None, report=None):
    """Manually apply retention if enabled, using the global retention lock."""
    cfg = cfg or load_retention_config()
    if not cfg["enabled"]:
        return {
            "applied": False,
            "reason": "disabled",
            "removed_count": 0,
            "removed_bytes": 0,
            "offset_added": 0,
            "errors": [],
            "skipped_sources": [],
            "report": report,
        }
    run_time = float(time.time() if now is None else now)
    try:
        with _retention_lock() as locked:
            if not locked:
                return {
                    "applied": False,
                    "reason": "locked",
                    "removed_count": 0,
                    "removed_bytes": 0,
                    "offset_added": 0,
                    "errors": [],
                    "skipped_sources": [],
                    "report": report,
                }
            result = _apply_retention_unlocked(cfg, run_time, report)
            if not _write_last_retention_run(run_time):
                result["errors"].append("could not update " + RETENTION_LAST_RUN)
            return result
    except OSError as e:
        return {
            "applied": False,
            "reason": "lock_error",
            "removed_count": 0,
            "removed_bytes": 0,
            "offset_added": 0,
            "errors": ["retention lock failed: " + str(e)],
            "skipped_sources": [],
            "report": report,
        }


def maybe_apply_retention(now=None):
    """Run automatic retention at most once per interval across all processes."""
    cfg = load_retention_config()
    if not cfg["enabled"]:
        return {"ran": False, "reason": "disabled"}
    run_time = float(time.time() if now is None else now)
    interval = cfg["run_interval_minutes"] * 60
    try:
        with _retention_lock() as locked:
            if not locked:
                return {"ran": False, "reason": "locked"}
            last_run = read_last_retention_run()
            if last_run is not None and 0 <= run_time - last_run < interval:
                return {
                    "ran": False,
                    "reason": "throttled",
                    "last_run": last_run,
                    "next_run": last_run + interval,
                }
            result = _apply_retention_unlocked(cfg, run_time, None)
            if not _write_last_retention_run(run_time):
                result["errors"].append("could not update " + RETENTION_LAST_RUN)
            _log_retention_result(result)
            result["ran"] = True
            result["ran_at"] = run_time
            return result
    except Exception as e:
        result = {
            "ran": False,
            "reason": "error",
            "applied": False,
            "removed_count": 0,
            "errors": [str(e)],
        }
        _log_retention_result(result)
        return result


def format_apply_report(result):
    if not result["applied"]:
        if result.get("reason") == "offset_store_unwritable":
            return (
                "Cannot update logs/dashboard_history.db processed offsets; "
                "no files were deleted."
            )
        if result.get("reason") == "locked":
            return (
                "Another retention run is already in progress. "
                "No files were deleted; try again later."
            )
        if result.get("reason") == "lock_error" and result.get("errors"):
            return result["errors"][0] + "; no files were deleted."
        return (
            "Retention is disabled in " + RETENTION_CONFIG + ". "
            "No files were deleted. Run --retention-status to inspect status."
        )
    if result["removed_count"] == 0 and not result["errors"]:
        lines = ["No retention candidates found."]
    else:
        lines = [
            "Removed " + str(result["removed_count"]) + " file(s), "
            + _format_bytes(result["removed_bytes"]) + ".",
        ]
    if result.get("offset_added"):
        lines.append("Recorded " + str(result["offset_added"])
                     + " processed offset(s) in logs/dashboard_history.db.")
    if result["skipped_sources"]:
        lines.append(
            "Skipped locked source(s): " + ", ".join(result["skipped_sources"])
        )
    if result["errors"]:
        lines.append("Errors:")
        for error in result["errors"][:50]:
            lines.append("  " + error)
        if len(result["errors"]) > 50:
            lines.append("  ... " + str(len(result["errors"]) - 50) + " more")
    return "\n".join(lines)


def purge_runtime_data():
    """Delete collected runtime data/logs and recreate clean storage directories."""
    removed = []
    errors = []
    for path in ("data", "archive", "logs"):
        try:
            if os.path.islink(path) or os.path.isfile(path):
                os.unlink(path)
                removed.append(path)
            elif os.path.isdir(path):
                shutil.rmtree(path)
                removed.append(path)
        except OSError as e:
            errors.append(path + ": " + str(e))
    dirs = ["data", "archive", "logs"]
    for source in _sources():
        dirs.extend([
            "data/raw_pastes/" + source,
            "data/files_with_passwords/" + source,
            "data/otherSensitivePastes/" + source,
        ])
    for path in dirs:
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            errors.append(path + ": " + str(e))
    return {"removed": removed, "errors": errors}
