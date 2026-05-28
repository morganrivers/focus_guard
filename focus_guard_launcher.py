#!/usr/bin/env python3
"""focus_guard launcher — start a timed focus session with screen-lock enforcement."""

import argparse
import json
import os
import pwd
import re
import subprocess
import sys
from datetime import datetime, timedelta, date


def _load_conf() -> dict:
    cfg: dict = {}
    path = os.environ.get("FOCUS_CONF", "/etc/focus_guard.conf")
    if os.path.isfile(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    cfg.setdefault(
        "FOCUS_USER",
        os.environ.get("SUDO_USER") or pwd.getpwuid(os.geteuid()).pw_name,
    )
    cfg.setdefault("FOCUS_DIR", os.path.dirname(os.path.realpath(__file__)))
    cfg.setdefault(
        "FOCUS_UNLOCK_URL_BASE",
        "https://morganrivers.nfshost.com/unlock.html",
    )
    cfg.setdefault("FOCUS_VENV", os.path.join(cfg["FOCUS_DIR"], ".venv"))
    return cfg


CFG = _load_conf()
PROJECT_DIR = CFG["FOCUS_DIR"]
ENV_FILE = os.path.join(PROJECT_DIR, "focus_guard.env")
LABELS_FILE = os.path.join(PROJECT_DIR, "focus_labels.txt")
BACKDOOR_FILE = "/tmp/focus_guard_stop"
KNOWN_TITLES_FILE = os.path.join(PROJECT_DIR, "known_titles.json")


def _check_known_titles():
    """If known_titles.json has entries, show them and ask to clear, keep, or cancel."""
    try:
        with open(KNOWN_TITLES_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        return
    except Exception:
        return

    titles = data.get("on_task", [])
    if not titles:
        return

    if not sys.stdin.isatty():
        return

    print()
    print("Known on-task titles (auto-greenlit without CLIP check):")
    for t in titles:
        print(f"  {t!r}")
    print()
    print(f"  [c] Clear all  [k] Keep  [anything else] Cancel and edit {KNOWN_TITLES_FILE}")
    try:
        answer = input("  > ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.")
        sys.exit(1)
    if answer == "c":
        with open(KNOWN_TITLES_FILE, "w") as f:
            json.dump({"on_task": []}, f, indent=2)
        print("Cleared.")
    elif answer == "k":
        print("Keeping existing titles.")
    else:
        print(f"Exiting — edit {KNOWN_TITLES_FILE} then re-run.")
        sys.exit(0)
    print()


def _format_duration(seconds: float) -> str:
    total_min = round(seconds / 60)
    if total_min < 60:
        return f"{total_min} minutes"
    h, m = divmod(total_min, 60)
    return f"{h} hours" if m == 0 else f"{h} hours {m} minutes"


def confirm_long_session(secs: int):
    """Require typed confirmation for any session over 10 minutes so a
    mistyped duration can't lock the screen for hours."""
    if secs <= 600:
        return
    if not sys.stdin.isatty():
        return
    duration_str = _format_duration(secs)
    expected = f"understood {duration_str}"
    print()
    print(f"  Long focus session — your screen will be locked when off-task.")
    print(f"  Warning: sudo access will be revoked for that time period.")
    print(f"  Session length: {duration_str}")
    print(f"  Type exactly to confirm: {expected}")
    while True:
        try:
            response = input("  > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            sys.exit(1)
        if response == expected:
            print()
            return
        print(f"  Expected exactly: {expected!r}")


def parse_duration_secs(s: str) -> int | None:
    s = s.strip()
    m = re.fullmatch(r'(?:(\d+)h)?(?:(\d+)m(?:in)?)?(?:(\d+)s)?', s.replace(" ", ""))
    if m and any(m.groups()):
        h, mn, sc = int(m.group(1) or 0), int(m.group(2) or 0), int(m.group(3) or 0)
        if h or mn or sc:
            return h * 3600 + mn * 60 + sc
    total, found = 0, False
    for pattern, mult in [(r'(\d+)\s*h(?:ours?)?', 3600),
                          (r'(\d+)\s*m(?:in(?:utes?)?)?', 60),
                          (r'(\d+)\s*s(?:ec(?:onds?)?)?', 1)]:
        m = re.search(pattern, s, re.I)
        if m:
            total += int(m.group(1)) * mult
            found = True
    if found:
        return total
    if re.fullmatch(r'\d+', s):
        return int(s) * 60
    return None


def main():
    parser = argparse.ArgumentParser(
        description="Start a focus session: locks screen if you go off-task, stops at deadline via drand beacon."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--timer", nargs="+", metavar="DURATION",
                       help="Duration e.g. '20 minutes', '2h', '1h30m'")
    group.add_argument("--time", metavar="HH:MM",
                       help="Stop at a specific time today e.g. 17:55")
    parser.add_argument("--system-time", action="store_true",
                        help="Use system clock instead of drand beacon (allows offline use)")
    parser.add_argument("--off-task-minutes", type=float, default=None, metavar="MIN",
                        help="Minutes of consecutive off-task time before locking/killing (default: 1.0). Brief glances under this threshold are tolerated.")
    args = parser.parse_args()

    if args.off_task_minutes is not None and args.off_task_minutes < 0:
        sys.exit(f"--off-task-minutes must be non-negative, got {args.off_task_minutes}")

    if args.timer:
        duration_str = " ".join(args.timer)
        secs = parse_duration_secs(duration_str)
        if not secs:
            sys.exit(f"Cannot parse duration: {duration_str!r}")
        stop_time = datetime.now() + timedelta(seconds=secs)
    else:
        try:
            t = datetime.strptime(args.time, "%H:%M")
            stop_time = datetime.combine(date.today(), t.time())
        except ValueError:
            sys.exit(f"Cannot parse time: {args.time!r} — expected HH:MM")
        secs = int((stop_time - datetime.now()).total_seconds())
        if secs <= 0:
            sys.exit("Stop time is in the past.")

    _check_known_titles()
    confirm_long_session(secs)

    stop_str = stop_time.strftime("%H:%M:%S")
    print(f"Focus session until {stop_time.strftime('%H:%M:%S')} ({secs // 60}m {secs % 60}s from now)")
    print(f"Backdoor: touch {BACKDOOR_FILE}")
    if os.path.isfile(LABELS_FILE):
        print(f"Labels:   {LABELS_FILE}")
        print(f"          (edit on/off-task phrases between sessions; re-parsed at every start)")
    else:
        print(f"Labels:   {LABELS_FILE} (missing — built-in defaults will be used)")

    try:
        os.remove(BACKDOOR_FILE)
        print("Cleared stale stop file.")
    except OSError:
        pass

    with open(ENV_FILE, "w") as f:
        f.write(f"FOCUS_STOP_TIME={stop_str}\n")
        if args.system_time:
            f.write("FOCUS_USE_SYSTEM_TIME=true\n")
        if args.off_task_minutes is not None:
            f.write(f"FOCUS_OFF_TASK_MINUTES={args.off_task_minutes}\n")

    subprocess.run(["sudo", "systemctl", "restart", "focus_guard.service"], check=True)

    # systemctl restart returns success once the process is spawned, even if
    # it crashes immediately (e.g. ExecStart permission errors). Verify it
    # actually stayed up.
    import time
    time.sleep(1.5)
    res = subprocess.run(
        ["systemctl", "is-active", "focus_guard.service"],
        capture_output=True, text=True,
    )
    state = res.stdout.strip()
    if state != "active":
        print(f"Service failed to start (state={state!r}). Recent logs:", file=sys.stderr)
        subprocess.run(
            ["journalctl", "-u", "focus_guard.service", "-n", "20", "--no-pager"],
        )
        sys.exit(1)
    print("Service started.")


if __name__ == "__main__":
    main()
