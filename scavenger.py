import argparse
import os
import re
import shlex
import shutil
import ssl
import subprocess
import sys
import time
import urllib.request

from classes.utility import DETECTION_SOURCES, Fore, Style, next_crawl_info

RESET = Style.RESET_ALL
_SOURCE_SET = set(DETECTION_SOURCES)


def _paint(text, color="", style=""):
    return style + color + str(text) + RESET


def _section(text):
    return _paint(text, Fore.CYAN, Style.BRIGHT)


def _option(text):
    return _paint(text, Fore.YELLOW, Style.BRIGHT)


def _label(text):
    return _paint(text, Fore.CYAN)


def _cell(text, width, color="", style=""):
    plain = str(text)
    padded = plain.ljust(width)
    if not color and not style:
        return padded
    return style + color + plain + RESET + (" " * (width - len(plain)))


# Each entry: (flag_letter, long_name, script, tmux_session, help_text, source)
SCRAPERS = [
    ("a", "pastebin-archive", "scrapers/scraper_pastebin_archive.py", "s-pastebin-archive",
     "Pastebin archive scrape module", "pastebin"),
    ("t", "pastebin-track",   "scrapers/scraper_pastebin_track.py",   "s-pastebin-track",
     "Pastebin user track module", "pastebin"),
    ("p", "pastesio",         "scrapers/scraper_pastesio.py",         "s-pastesio",
     "Pastes.io random-ID scraper", "pastesio"),
    ("g", "github",           "scrapers/scraper_github.py",           "s-github",
     "GitHub gist scraper", "github"),
    ("d", "dpaste",           "scrapers/scraper_dpaste.py",           "s-dpaste",
     "Dpaste.com scraper", "dpaste"),
    ("c", "pastecode",        "scrapers/scraper_pastecode.py",        "s-pastecode",
     "Pastecode.io scraper", "pastecode"),
    ("l", "gitlab",           "scrapers/scraper_gitlab.py",           "s-gitlab",
     "GitLab snippet scraper", "gitlab"),
    ("i", "ideone",           "scrapers/scraper_ideone.py",           "s-ideone",
     "Ideone.com recent codes scraper", "ideone"),
    ("s", "pastegg",          "scrapers/scraper_pastegg.py",          "s-pastegg",
     "paste.gg API scraper", "pastegg"),
    ("q", "sourcegraph",      "scrapers/scraper_sourcegraph.py",     "s-sourcegraph",
     "Sourcegraph public code search", "sourcegraph"),
    ("H", "huggingface",      "scrapers/scraper_huggingface.py",     "s-huggingface",
     "Hugging Face public repos", "huggingface"),
    ("G", "github-activity",  "scrapers/scraper_github_activity.py", "s-github-activity",
     "GitHub public activity (API)", "github_activity"),
]

UTILITIES = [
    ("D", "dashboard",  "dashboard.py", "s-dashboard",
     "Web dashboard (HTTPS 127.0.0.1:8080, auto-refresh 60s)"),
]

EDITORS = [
    ("e", "edit-search", "configs/searchterms.txt",
     "Edit search terms file"),
    ("u", "edit-users",  "configs/users.txt",
     "Edit tracked users file"),
]

YEAR_SECONDS = 365 * 86400
DASHBOARD_URL = "https://127.0.0.1:8080/"


def _repo_root():
    return os.path.dirname(os.path.abspath(__file__))


def _help_text(flag, items):
    for item in items:
        if item[0] == flag:
            return item[4] if len(item) > 4 else item[-1]
    return ""


def _build_panel_lines():
    lines = ["", _section("  SCRAPERS")]
    for flag, name, *_ in SCRAPERS:
        lines.append("  " + _option("-" + flag + ", --" + name) + "  "
                     + _help_text(flag, SCRAPERS))
    lines.append("")
    lines.append(_section("  UTILITIES"))
    for flag, name, *_ in UTILITIES:
        lines.append("  " + _option("-" + flag + ", --" + name) + "  "
                     + _help_text(flag, UTILITIES))
    lines.append("")
    lines.append(_section("  EDITORS  (cannot be combined with other flags)"))
    for flag, name, *_ in EDITORS:
        lines.append("  " + _option("-" + flag + ", --" + name) + "  "
                     + _help_text(flag, EDITORS))
    lines.append("")
    lines.append(_section("  CONTROL"))
    controls = [
        ("--start-all", "start all scrapers + dashboard"),
        ("--stop-all", "stop all managed sessions"),
        ("--status", "show tmux and last-crawl state"),
        ("--disk-report", "show data/archive/log/db disk usage"),
        ("--retention-status", "show retention status and candidates"),
        ("--retention-apply", "apply retention now if enabled"),
        ("--purge-data", "delete all data/archive/logs (confirmation required)"),
        ("--stop", "stop selected sessions (no flags = all)"),
        ("--restart", "restart selected sessions (no flags = all)"),
        ("--version", "print version"),
    ]
    for option, description in controls:
        lines.append("  " + _option(option.ljust(19)) + " " + description)
    lines.append("")
    lines.append(_paint("  python3 scavenger.py -a -t  (combine flags)", style=Style.DIM))
    return lines


def _show_panel():
    from classes.utility import panel
    panel(_section("scavenger"), *_build_panel_lines(), width=80)


class _ColorHelpFormatter(argparse.RawDescriptionHelpFormatter):
    def format_help(self):
        text = super().format_help()
        lines = []
        in_usage = False
        for line in text.splitlines():
            stripped = line.lstrip()
            if line.startswith("usage:"):
                in_usage = True
                lines.append(_paint(line, Fore.CYAN, Style.BRIGHT))
            elif in_usage:
                if line.startswith(" "):
                    lines.append(_paint(line, Fore.CYAN, Style.BRIGHT))
                else:
                    in_usage = False
                    lines.append(line)
            elif line and not line.startswith(" ") and line.endswith(":"):
                lines.append(_section(line))
            elif stripped.startswith("-"):
                indent = line[:len(line) - len(stripped)]
                match = re.match(r"^(\S.*?)(\s{2,})(\S.*)$", stripped)
                if match:
                    lines.append(indent + _option(match.group(1)) + match.group(2)
                                 + match.group(3))
                else:
                    lines.append(indent + _option(stripped))
            else:
                lines.append(line)
        output = "\n".join(lines)
        if text.endswith("\n"):
            output += "\n"
        return output


def _build_parser():
    parser = argparse.ArgumentParser(
        description="multi-source credential-leak crawler control script",
        formatter_class=_ColorHelpFormatter,
    )
    for flag, name, *_ in SCRAPERS:
        parser.add_argument("-" + flag, "--" + name,
                            help=_help_text(flag, SCRAPERS), action="store_true")
    for flag, name, *_ in UTILITIES:
        parser.add_argument("-" + flag, "--" + name,
                            help=_help_text(flag, UTILITIES), action="store_true")
    for flag, name, *_ in EDITORS:
        parser.add_argument("-" + flag, "--" + name,
                            help=_help_text(flag, EDITORS) + " (cannot combine)",
                            action="store_true")
    control = parser.add_mutually_exclusive_group()
    control.add_argument("--start-all", action="store_true",
                         help="Start all scrapers + dashboard")
    control.add_argument("--stop-all", action="store_true",
                         help="Stop all managed sessions")
    control.add_argument("--status", action="store_true",
                         help="Show tmux session and last-crawl state")
    control.add_argument("--stop", action="store_true",
                         help="Stop selected sessions (no flags = all)")
    control.add_argument("--restart", action="store_true",
                         help="Restart selected sessions (no flags = all)")
    control.add_argument("--disk-report", action="store_true",
                         help="Show storage and free-space usage")
    control.add_argument("--retention-status", action="store_true",
                         help="Show retention status and candidate files without deleting")
    control.add_argument("--retention-apply", action="store_true",
                         help="Apply retention now if enabled")
    control.add_argument("--purge-data", action="store_true",
                         help="Delete all collected data/logs and reset storage")
    control.add_argument("--version", action="store_true",
                         help="Print the Scavenger version")
    return parser


def _session_state(session_name):
    """Return True/False for running/stopped, or None if tmux is unavailable."""
    try:
        result = subprocess.run(["tmux", "has-session", "-t", session_name],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=5)
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        return None
    return result.returncode == 0


def _session_process_groups(session_name):
    try:
        result = subprocess.run(
            ["tmux", "list-panes", "-t", session_name, "-F", "#{pane_pid}"],
            capture_output=True, text=True, timeout=5,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    groups = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line.isdigit():
            continue
        pid = int(line)
        try:
            group = os.getpgid(pid)
        except OSError:
            group = pid
        if group not in groups:
            groups.append(group)
    return groups


def _process_group_alive(group):
    try:
        os.killpg(group, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _dashboard_online(timeout=2):
    """Return True if the dashboard responds over HTTPS with a successful status."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(DASHBOARD_URL, timeout=timeout, context=context) as response:
            return 200 <= response.status < 400
    except Exception:
        return False


def _start_tmux(session_name, script_file, module_name):
    from classes.utility import log
    state = _session_state(session_name)
    if state is True:
        log("WARN", module_name + " already running  [" + session_name + "]")
        return True
    if state is None:
        log("ERROR", "tmux not installed - cannot launch " + module_name)
        return False
    repo_root = _repo_root()
    command = ("cd " + shlex.quote(repo_root) + " && python3 "
               + shlex.quote(script_file))
    try:
        result = subprocess.run(["tmux", "new", "-d", "-s", session_name, command],
                                capture_output=True, text=True, timeout=10)
    except FileNotFoundError:
        log("ERROR", "tmux not installed - cannot launch " + module_name)
        return False
    except subprocess.TimeoutExpired:
        log("ERROR", "tmux timed out while launching " + module_name)
        return False
    if result.returncode != 0:
        log("ERROR", "failed to launch " + module_name + ": " + result.stderr.strip())
        return False
    log("OK", "launched " + module_name + "  [" + session_name + "]")
    return True


def _stop_tmux(session_name, module_name):
    from classes.utility import log
    state = _session_state(session_name)
    if state is None:
        log("ERROR", "tmux not installed - cannot stop " + module_name)
        return False
    if not state:
        log("INFO", module_name + " already stopped  [" + session_name + "]")
        return True
    process_groups = _session_process_groups(session_name)
    try:
        result = subprocess.run(["tmux", "kill-session", "-t", session_name],
                                capture_output=True, text=True, timeout=5)
    except FileNotFoundError:
        log("ERROR", "tmux not installed - cannot stop " + module_name)
        return False
    except subprocess.TimeoutExpired:
        log("ERROR", "tmux timed out while stopping " + module_name)
        return False
    if result.returncode != 0:
        log("ERROR", "failed to stop " + module_name + ": " + result.stderr.strip())
        return False
    alive = [group for group in process_groups if _process_group_alive(group)]
    deadline = time.time() + 10
    while alive and time.time() < deadline:
        time.sleep(0.1)
        alive = [group for group in alive if _process_group_alive(group)]
    if alive:
        log("WARN", module_name + " did not exit after stop  [" + session_name + "]")
        return False
    log("OK", "stopped " + module_name + "  [" + session_name + "]")
    return True


def _read_version():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "VERSION")
    try:
        with open(path) as f:
            return f.read().strip() or "unknown"
    except OSError:
        return "unknown"


def _read_last_crawled(source):
    if not source:
        return 0
    try:
        with open("logs/" + source + "_last_crawled.txt") as f:
            return float(f.read().strip())
    except (FileNotFoundError, ValueError):
        return 0


def _format_age(ts):
    if not ts:
        return "never"
    elapsed = time.time() - ts
    if elapsed < 60:
        return "just now"
    if elapsed < 3600:
        return str(int(elapsed // 60)) + "m ago"
    if elapsed < 86400:
        return str(int(elapsed // 3600)) + "h " + str(int((elapsed % 3600) // 60)) + "m ago"
    if elapsed < YEAR_SECONDS:
        return str(int(elapsed // 86400)) + "d " + str(int((elapsed % 86400) // 3600)) + "h ago"
    return str(int(elapsed // YEAR_SECONDS)) + "y " + str(int((elapsed % YEAR_SECONDS) // 86400)) + "d ago"


def _session_records():
    records = []
    for flag, name, script, session, _help_text, source in SCRAPERS:
        records.append({"flag": flag, "name": name, "script": script,
                        "session": session, "source": source})
    for flag, name, script, session, _help_text in UTILITIES:
        records.append({"flag": flag, "name": name, "script": script,
                        "session": session, "source": None})
    return records


def _configured_users():
    try:
        with open("configs/users.txt") as f:
            return [line.strip() for line in f if line.strip()]
    except OSError:
        return []


def _all_start_records():
    records = _session_records()
    if _configured_users():
        return records
    from classes.utility import log
    log("INFO", "pastebin-track skipped - no users configured in configs/users.txt")
    return [record for record in records if record["name"] != "pastebin-track"]


def _selected_sessions(args):
    records = _session_records()
    selected = [r for r in records if getattr(args, r["name"].replace("-", "_"))]
    return selected or records


def _show_status(records):
    from classes.utility import panel
    now = time.time()
    session_states = []
    active_sessions = set()
    tmux_known = True
    for rec in records:
        tmux = _session_state(rec["session"])
        if tmux is None:
            tmux_known = False
        elif tmux:
            active_sessions.add(rec["session"])
        session_states.append((rec, tmux))
    running_sessions = active_sessions if tmux_known else None
    rows = []
    for rec, tmux in session_states:
        source = rec["source"]
        tmux_str = "unknown" if tmux is None else ("running" if tmux else "stopped")
        if source:
            ts = _read_last_crawled(source)
            next_str, _next_ts, _crawling = next_crawl_info(
                source, ts, now=now, running_sessions=running_sessions
            )
            state = "online" if ts and (now - ts) < 3600 else "offline"
        elif rec["name"] == "dashboard":
            next_str = "-"
            if tmux is True:
                state = "online" if _dashboard_online() else "unreachable"
            elif tmux is False:
                state = "offline"
            else:
                state = "unknown"
        else:
            next_str = "-"
            state = "-"
        rows.append((rec["name"], "-" + rec["flag"], rec["session"], tmux_str, next_str, state))

    headers = ("module", "flag", "session", "tmux", "next crawl", "state")
    widths = [max(len(str(row[i])) for row in [headers] + rows) for i in range(6)]
    lines = ["  ".join(_cell(value, widths[i], color=Fore.CYAN, style=Style.BRIGHT)
                              for i, value in enumerate(headers))]
    for row in rows:
        name, flag, session, tmux_str, next_str, state = row
        tmux_color = Fore.GREEN if tmux_str == "running" else Fore.YELLOW
        if state == "online":
            state_color = Fore.GREEN
        elif state == "unreachable":
            state_color = Fore.RED
        elif state in ("offline", "unknown"):
            state_color = Fore.YELLOW
        else:
            state_color = Style.DIM
        next_color = Fore.GREEN if next_str == "crawling now" else ""
        lines.append("  ".join([
            _cell(name, widths[0], style=Style.BRIGHT),
            _cell(flag, widths[1], color=Fore.YELLOW),
            _cell(session, widths[2], style=Style.DIM),
            _cell(tmux_str, widths[3], color=tmux_color),
            _cell(next_str, widths[4], color=next_color),
            _cell(state, widths[5], color=state_color),
        ]))
    panel(_section("scavenger status"), *lines,
          width=sum(widths) + 2 * (len(widths) - 1) + 4)


def _start_sessions(records):
    ok = True
    for rec in records:
        if not _start_tmux(rec["session"], rec["script"], rec["name"]):
            ok = False
    return ok


def _stop_sessions(records):
    ok = True
    for rec in records:
        if not _stop_tmux(rec["session"], rec["name"]):
            ok = False
    return ok


def _edit_file(filepath, label):
    from classes.utility import log
    editor = shutil.which("vi") or shutil.which("vim")
    if not editor:
        log("ERROR", "no editor found (install vi or vim)")
        return False
    try:
        result = subprocess.run([editor, filepath])
    except OSError as e:
        log("ERROR", "failed to launch editor: " + str(e))
        return False
    if result.returncode != 0:
        log("ERROR", label + " editor exited with status " + str(result.returncode))
        return False
    if label == "edit-search":
        _validate_search_terms()
    log("WARN", label + " changed - will be picked up automatically on the next pass")
    return True


def _validate_search_terms():
    """Check searchterms.txt for entries that may cause noise."""
    from classes.utility import REGEX_PREFIX, compile_search_regex, log, PRECISE_PATTERNS
    warnings = []
    try:
        for line in open("configs/searchterms.txt"):
            line = line.strip()
            if not line:
                continue
            if line.startswith(REGEX_PREFIX):
                expression = line[len(REGEX_PREFIX):]
                if not expression:
                    warnings.append("  're:' - empty regex")
                    continue
                try:
                    pattern = compile_search_regex(expression)
                except re.error as e:
                    warnings.append(f"  '{line}' - invalid regex: {e}")
                    continue
                if pattern.search(""):
                    warnings.append(f"  '{line}' - matches the empty string, likely too broad")
                if len(expression) <= 3:
                    warnings.append(f"  '{line}' - very short regex, likely false positives")
                continue
            if len(line) <= 3:
                warnings.append(f"  '{line}' - too short, likely false positives")
            for name, _ in PRECISE_PATTERNS:
                if line.lower() in name.lower():
                    warnings.append(f"  '{line}' - overlaps with precise pattern '{name}'")
    except FileNotFoundError:
        return
    if warnings:
        log("WARN", "potential issues in searchterms.txt:")
        for w in warnings:
            log("WARN", w)
    else:
        log("OK", "no issues found in searchterms.txt")


def _collect_flags(args, items):
    return {getattr(args, name.replace("-", "_")) for _, name, *_ in items}


def _colorize_disk_report(text):
    lines = []
    for line in text.splitlines():
        if line.startswith("Scavenger disk usage"):
            lines.append(_section(line))
        elif line.startswith("Storage root:"):
            label, rest = line.split(":", 1)
            lines.append(_label(label + ":") + rest)
        elif line.startswith("Free space:"):
            if "[OK]" in line:
                color = Fore.GREEN
            elif "[WARN]" in line:
                color = Fore.YELLOW
            else:
                color = Fore.RED
            lines.append(_paint(line, color, Style.BRIGHT))
        elif line.startswith("Thresholds:"):
            lines.append(_paint(line, style=Style.DIM))
        elif line.startswith("source "):
            lines.append(_section(line))
        elif line.startswith("---"):
            lines.append(_paint(line, style=Style.DIM))
        elif line.startswith("TOTAL"):
            lines.append(_paint(line, style=Style.BRIGHT))
        elif line.startswith("Unmatched archive"):
            lines.append(_paint(line, Fore.YELLOW))
        elif line.startswith("Logs directory:"):
            label, rest = line.split(":", 1)
            lines.append(_label(label + ":") + rest)
        elif line.startswith("Databases:"):
            lines.append(_section(line))
        elif line.startswith("Retention:"):
            label, value = line.split(":", 1)
            color = Fore.GREEN if "enabled" in value else Fore.YELLOW
            lines.append(_label(label + ":") + _paint(value, color, Style.BRIGHT))
        elif line.startswith("  "):
            stripped = line.lstrip()
            indent = line[:len(line) - len(stripped)]
            parts = stripped.split(None, 1)
            if parts and parts[0].startswith("logs/"):
                rest = stripped[len(parts[0]):]
                lines.append(indent + _label(parts[0]) + rest)
            else:
                lines.append(line)
        elif line:
            parts = line.split(None, 1)
            if parts and parts[0] in _SOURCE_SET:
                lines.append(_label(parts[0]) + line[len(parts[0]):])
            else:
                lines.append(line)
        else:
            lines.append(line)
    return "\n".join(lines)


def _colorize_retention_report(text):
    lines = []
    for line in text.splitlines():
        if line.startswith("Retention mode:"):
            label, value = line.split(":", 1)
            color = Fore.GREEN if "ENABLED" in value else Fore.YELLOW
            lines.append(_label(label + ":") + _paint(value, color, Style.BRIGHT))
        elif line.startswith("Policy:"):
            label, rest = line.split(":", 1)
            lines.append(_label(label + ":") + rest)
        elif line.startswith("Automatic retention:"):
            label, rest = line.split(":", 1)
            color = Fore.YELLOW if "disabled" in rest else Fore.GREEN
            lines.append(_label(label + ":") + _paint(rest, color))
        elif line.startswith("No pruning"):
            lines.append(_paint(line, Fore.YELLOW))
        elif line.startswith("Last retention run:"):
            label, rest = line.split(":", 1)
            if "never" in rest:
                rest = _paint(rest, style=Style.DIM)
            lines.append(_label(label + ":") + rest)
        elif line.startswith("Next automatic run:"):
            label, rest = line.split(":", 1)
            color = Fore.YELLOW if "due" in rest else Fore.CYAN
            lines.append(_label(label + ":") + _paint(rest, color))
        elif line.startswith("Candidates:"):
            label, rest = line.split(":", 1)
            color = Fore.GREEN if rest.strip().startswith("0 ") else Fore.YELLOW
            lines.append(_label(label + ":") + _paint(rest, color, Style.BRIGHT))
        elif line.startswith("source "):
            lines.append(_section(line))
        elif line.startswith("---"):
            lines.append(_paint(line, style=Style.DIM))
        elif line.startswith("Status is read-only"):
            lines.append(_paint(line, style=Style.DIM))
        elif line:
            parts = line.split(None, 1)
            if parts and parts[0] in _SOURCE_SET:
                lines.append(_label(parts[0]) + line[len(parts[0]):])
            else:
                lines.append(line)
        else:
            lines.append(line)
    return "\n".join(lines)


def _colorize_apply_report(text, result):
    if not result.get("applied"):
        if result.get("reason") == "disabled" or result.get("reason") == "locked":
            return _paint(text, Fore.YELLOW)
        return _paint(text, Fore.RED)
    lines = []
    for line in text.splitlines():
        if line.startswith("No retention candidates"):
            lines.append(_paint(line, Fore.GREEN))
        elif line.startswith("Removed "):
            lines.append(_paint(line, Fore.GREEN, Style.BRIGHT))
        elif line.startswith("Recorded "):
            lines.append(_paint(line, Fore.CYAN))
        elif line.startswith("Skipped "):
            lines.append(_paint(line, Fore.YELLOW))
        elif line.startswith("Errors:"):
            lines.append(_paint(line, Fore.RED, Style.BRIGHT))
        elif line.startswith("  "):
            lines.append(_paint(line, Fore.RED))
        else:
            lines.append(line)
    return "\n".join(lines)


def _purge_all_data():
    from classes.storage import purge_runtime_data
    print(_paint("WARNING: This will permanently delete ALL collected Scavenger data:",
                 Fore.RED, Style.BRIGHT))
    for item in (
        "raw pastes",
        "password and sensitive hit files",
        "archives",
        "tracker, detection, and dashboard history databases",
        "logs and the generated TLS certificate",
        "running managed Scavenger tmux sessions will be stopped",
    ):
        print(_paint("  - " + item, Fore.YELLOW))
    print(_paint("Configuration files in configs/ and source code will be kept.",
                 style=Style.DIM))
    print(_paint("This cannot be undone.", Fore.RED, Style.BRIGHT))
    try:
        answer = input(_paint("Type PURGE to confirm, or anything else to cancel: ",
                              Fore.YELLOW, Style.BRIGHT))
    except (EOFError, KeyboardInterrupt):
        print("\n" + _paint("Purge cancelled.", Fore.YELLOW))
        return False
    if answer.strip() != "PURGE":
        print(_paint("Purge cancelled.", Fore.YELLOW))
        return False
    records = _session_records()
    states = []
    for record in records:
        state = _session_state(record["session"])
        if state is None:
            print(_paint("ERROR: cannot determine tmux session state; purge aborted.",
                         Fore.RED, Style.BRIGHT))
            return False
        states.append((record, state))
    running = [record for record, state in states if state]
    if running:
        print(_paint("Stopping running Scavenger sessions...", Fore.CYAN))
        if not _stop_sessions(running):
            print(_paint("ERROR: could not stop all Scavenger sessions; purge aborted.",
                         Fore.RED, Style.BRIGHT))
            return False
        still_running = [
            record for record in running
            if _session_state(record["session"]) is not False
        ]
        if still_running:
            print(_paint("ERROR: Scavenger sessions are still active; purge aborted.",
                         Fore.RED, Style.BRIGHT))
            return False
    result = purge_runtime_data()
    if result["removed"]:
        print(_paint("Purged runtime data: " + ", ".join(result["removed"]),
                     Fore.GREEN))
    if result["errors"]:
        print(_paint("Purge completed with errors:", Fore.RED, Style.BRIGHT))
        for error in result["errors"]:
            print(_paint("  " + error, Fore.RED))
        return False
    print(_paint("Storage reset complete.", Fore.GREEN, Style.BRIGHT))
    return True


def main():
    os.chdir(_repo_root())
    parser = _build_parser()
    args = parser.parse_args()

    scraper_flags = _collect_flags(args, SCRAPERS)
    utility_flags = _collect_flags(args, UTILITIES)
    editor_flags = _collect_flags(args, EDITORS)

    any_scraper = any(scraper_flags)
    any_utility = any(utility_flags)
    any_editor = any(editor_flags)
    operation = ("start-all" if args.start_all else
                 "stop-all" if args.stop_all else
                 "status" if args.status else
                 "stop" if args.stop else
                 "restart" if args.restart else
                 "disk-report" if args.disk_report else
                 "retention-status" if args.retention_status else
                 "retention-apply" if args.retention_apply else
                 "purge-data" if args.purge_data else None)

    if args.version:
        if any_scraper or any_utility or any_editor or operation:
            from classes.utility import log
            log("ERROR", "--version cannot be used with other arguments")
            sys.exit(1)
        print(_read_version())
        sys.exit(0)

    if not (any_scraper or any_utility or any_editor or operation):
        _show_panel()
        sys.exit(0)

    # Editors cannot be combined with other flags or with each other
    selected_editors = [
        (flag, name) for flag, name, *_ in EDITORS
        if getattr(args, name.replace("-", "_"))
    ]
    if len(selected_editors) > 1:
        from classes.utility import log
        log("ERROR", "editor flags cannot be combined: " + ", ".join(
            "-" + flag + "/--" + name for flag, name in selected_editors
        ))
        sys.exit(1)
    if any_editor and (any_scraper or any_utility or operation):
        from classes.utility import log
        for flag, name, *_ in EDITORS:
            if getattr(args, name.replace("-", "_")):
                log("ERROR", "-" + flag + "/--" + name + " cannot be used with other arguments")
        sys.exit(1)

    if operation in ("start-all", "stop-all") and (any_scraper or any_utility):
        from classes.utility import log
        log("ERROR", "--" + operation + " cannot be combined with source flags")
        sys.exit(1)

    if operation == "purge-data":
        if any_scraper or any_utility or any_editor:
            from classes.utility import log
            log("ERROR", "--purge-data cannot be combined with other arguments")
            sys.exit(1)
        sys.exit(0 if _purge_all_data() else 1)

    if operation in ("disk-report", "retention-status", "retention-apply"):
        if any_scraper or any_utility or any_editor:
            from classes.utility import log
            log("ERROR", "--" + operation + " cannot be combined with other arguments")
            sys.exit(1)
        if operation == "disk-report":
            from classes.storage import disk_usage_report, format_disk_report
            print(_colorize_disk_report(format_disk_report(disk_usage_report())))
            sys.exit(0)
        if operation == "retention-status":
            from classes.storage import retention_report, format_retention_report
            print(_colorize_retention_report(
                format_retention_report(retention_report())))
            sys.exit(0)
        from classes.storage import apply_retention, format_apply_report
        result = apply_retention()
        print(_colorize_apply_report(format_apply_report(result), result))
        sys.exit(0 if result["applied"] else 1)

    if operation:
        if operation == "start-all":
            from classes.utility import log_startup_storage_notice
            log_startup_storage_notice()
            ok = _start_sessions(_all_start_records())
            sys.exit(0 if ok else 1)
        if operation == "stop-all":
            ok = _stop_sessions(_session_records())
            sys.exit(0 if ok else 1)
        if operation == "status":
            _show_status(_selected_sessions(args))
            return
        if operation == "restart" and not (any_scraper or any_utility):
            from classes.utility import log_startup_storage_notice
            log_startup_storage_notice()
            ok = _stop_sessions(_session_records())
            ok = _start_sessions(_all_start_records()) and ok
            sys.exit(0 if ok else 1)
        records = _selected_sessions(args)
        ok = _stop_sessions(records)
        if operation == "restart":
            ok = _start_sessions(records) and ok
        sys.exit(0 if ok else 1)

    # Start scrapers
    if any_scraper or any_utility:
        from classes.utility import log_startup_storage_notice
        log_startup_storage_notice()
    ok = True
    for flag, name, script, session, *_ in SCRAPERS:
        if getattr(args, name.replace("-", "_")):
            ok = _start_tmux(session, script, name) and ok

    # Start utilities
    for flag, name, script, session, *_ in UTILITIES:
        if getattr(args, name.replace("-", "_")):
            ok = _start_tmux(session, script, name) and ok

    # Run editors
    for flag, name, filepath, *_ in EDITORS:
        if getattr(args, name.replace("-", "_")):
            _edit_file(filepath, name)

    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
