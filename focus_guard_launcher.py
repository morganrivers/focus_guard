#!/usr/bin/env python3
"""focus_guard launcher — start a timed focus session with screen-lock enforcement."""

import argparse
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, date
from focus_guard_common import (
    CFG, PROJECT_DIR, BACKDOOR_FILE, KNOWN_TITLES_FILE, LABELS_FILE, ENV_FILE,
    confirm_long_session, parse_duration_secs, _check_known_titles, _check_labels,
    _format_duration,
)


DRAND_CHAIN = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"


def _check_drand_reachable() -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"https://api.drand.sh/{DRAND_CHAIN}/info", timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def _confirm_offline(args, preview_stop: datetime):
    if args.system_time:
        return
    if _check_drand_reachable():
        return
    print()
    print("  ⚠️  No internet — cannot reach drand beacon (api.drand.sh).")
    print(f"  Session ends at {preview_stop.strftime('%H:%M:%S')}.")
    print(f"  If internet is not restored by then, you cannot unlock without --system-time mode.")
    print()
    print("  [s] Switch to --system-time mode (drand not required to unlock)")
    print("  [c] Continue with drand mode anyway (will retry at unlock)")
    print("  [a] Abort")
    while True:
        try:
            answer = input("  > ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            sys.exit(1)
        if answer == "s":
            args.system_time = True
            print("  -> system-time mode enabled.")
            return
        if answer == "c":
            print("  -> continuing with drand mode.")
            return
        if answer == "a":
            sys.exit(0)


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
    parser.add_argument("--classifier", choices=["minilm", "nomic", "clip"], default=None,
                        help="Classifier to use (default: minilm).")
    parser.add_argument("--benchmark", action="store_true",
                        help="Collect screenshots+OCR into ~/Code/focus_guard_benchmark/ (up to 100).")
    parser.add_argument("--delay", metavar="DURATION", default="1m",
                        help="Countdown before session starts (default: 1 minute, 0 to start immediately).")
    args = parser.parse_args()

    if args.off_task_minutes is not None and args.off_task_minutes < 0:
        sys.exit(f"--off-task-minutes must be non-negative, got {args.off_task_minutes}")
    delay_secs = parse_duration_secs(args.delay)
    if delay_secs is None:
        sys.exit(f"Cannot parse delay: {args.delay!r}")

    if args.timer:
        duration_str = " ".join(args.timer)
        secs = parse_duration_secs(duration_str)
        if not secs:
            sys.exit(f"Cannot parse duration: {duration_str!r}")
    else:
        try:
            t = datetime.strptime(args.time, "%H:%M")
            fixed_stop = datetime.combine(date.today(), t.time())
        except ValueError:
            sys.exit(f"Cannot parse time: {args.time!r} — expected HH:MM")
        secs = int((fixed_stop - datetime.now()).total_seconds()) - delay_secs
        if secs <= 0:
            sys.exit("Stop time is in the past (or too soon given delay).")

    preview_stop = (datetime.now() + timedelta(seconds=delay_secs + secs)) if args.timer else fixed_stop
    _confirm_offline(args, preview_stop)

    selected_labels = _check_labels()
    _check_known_titles()
    confirm_long_session(secs)

    if delay_secs > 0:
        delay_label = _format_duration(delay_secs)
        msg = f"Focus guard begins in {delay_label}"
        print(msg)
        subprocess.run(["notify-send", "--urgency=normal", "Focus Guard", msg],
                       capture_output=True)
        time.sleep(delay_secs)

    stop_time = datetime.now() + timedelta(seconds=secs) if args.timer else fixed_stop
    stop_str = stop_time.strftime("%H:%M:%S")
    print(f"Focus session until {stop_time.strftime('%H:%M:%S')} ({secs // 60}m {secs % 60}s from now)")
    print(f"Backdoor: touch {BACKDOOR_FILE}")
    print()

    try:
        os.remove(BACKDOOR_FILE)
        print("Cleared stale stop file.")
    except OSError:
        pass

    with open(ENV_FILE, "w") as f:
        f.write(f"FOCUS_STOP_TIME={stop_str}\n")
        f.write(f"FOCUS_LABELS_FILE={selected_labels}\n")
        if args.system_time:
            f.write("FOCUS_USE_SYSTEM_TIME=true\n")
        if args.off_task_minutes is not None:
            f.write(f"FOCUS_OFF_TASK_MINUTES={args.off_task_minutes}\n")
        if args.classifier is not None:
            f.write(f"FOCUS_CLASSIFIER={args.classifier}\n")
        if args.benchmark:
            f.write("FOCUS_BENCHMARK=true\n")

    subprocess.run(["sudo", "systemctl", "restart", "focus_guard.service"], check=True)

    # systemctl restart returns success once the process is spawned, even if
    # it crashes immediately (e.g. ExecStart permission errors). Verify it
    # actually stayed up.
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
