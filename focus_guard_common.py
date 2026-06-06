#!/usr/bin/env python3
import json
import os
import pwd
import re
import subprocess
import sys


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
BACKDOOR_FILE = "/tmp/focus_guard_stop"
KNOWN_TITLES_FILE = os.path.join(PROJECT_DIR, "known_titles.json")
LABELS_DIR = os.path.join(PROJECT_DIR, "focus_labels")
LABELS_FILE = os.environ.get("FOCUS_LABELS_FILE") or os.path.join(PROJECT_DIR, "focus_labels.txt")
ENV_FILE = os.path.join(PROJECT_DIR, "focus_guard.env")


def _format_duration(seconds: float) -> str:
    total_min = round(seconds / 60)
    if total_min < 60:
        return f"{total_min} minutes"
    h, m = divmod(total_min, 60)
    return f"{h} hours" if m == 0 else f"{h} hours {m} minutes"


def confirm_long_session(remaining_seconds: float, violent: bool = False):
    if remaining_seconds <= 600:
        return
    if not sys.stdin.isatty():
        return
    duration_str = _format_duration(remaining_seconds)
    expected = f"understood {duration_str}"
    print()
    if violent:
        bar = "*" * 64
        print(f"  {bar}")
        print(f"  *** VIOLENT MODE — kill -9 against off-task window PIDs   ***")
        print(f"  *** Off-task windows are KILLED, not locked. Unsaved work ***")
        print(f"  *** in those windows will be LOST. This is not a drill.   ***")
        print(f"  {bar}")
    else:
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


DEFAULT_ON_TASK_LABELS = [
    "content on screen relating to forecasting or statistical models",
    "presentation or slide editor open on screen",
    "programming work related to forecasting",
    "content relating to writing a thesis",
]
DEFAULT_OFF_TASK_LABELS = [
    "programming work unrelated to forecasting",
    "social media feed or news website",
    "video streaming or entertainment website",
    "online shopping website",
    "idle desktop with no active work",
    "chat or messaging application",
    "video game",
]


def load_labels(path: str | None = None) -> tuple[list[str], list[str]]:
    target = path if path is not None else LABELS_FILE
    if not os.path.isfile(target):
        print(f"LABELS — file not found at {target}, using built-in defaults")
        return list(DEFAULT_ON_TASK_LABELS), list(DEFAULT_OFF_TASK_LABELS)

    sections: dict[str, list[str]] = {"on_task": [], "off_task": []}
    current: str | None = None
    with open(target) as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                name = line[1:-1].strip().lower()
                if name not in sections:
                    raise ValueError(f"{target}:{lineno}: unknown section '[{name}]' (expected [on_task] or [off_task])")
                current = name
                continue
            if current is None:
                raise ValueError(f"{target}:{lineno}: label '{line}' before any [on_task]/[off_task] section")
            sections[current].append(line)

    if not sections["on_task"] or not sections["off_task"]:
        raise ValueError(f"{target}: both [on_task] and [off_task] must contain at least one label")
    return sections["on_task"], sections["off_task"]


def _select_labels_file() -> str:
    import curses
    import glob
    import shutil
    from datetime import datetime as _dt

    os.makedirs(LABELS_DIR, exist_ok=True)

    _NEW = object()

    def _gather() -> list[str]:
        return sorted(
            glob.glob(os.path.join(LABELS_DIR, "*.txt")),
            key=os.path.getmtime, reverse=True,
        )

    def _run(stdscr):
        curses.curs_set(0)
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_BLACK, curses.COLOR_WHITE)
        idx = 0

        while True:
            files = _gather()
            if not files:
                return LABELS_FILE
            idx = min(idx, len(files) - 1)

            stdscr.clear()
            h, w = stdscr.getmaxyx()
            stdscr.addstr(0, 0, "[up/down] move  [Enter] select  [n] new  [q] abort"[:w - 1])

            for i, fpath in enumerate(files):
                row = i + 2
                if row >= h:
                    break
                name = os.path.basename(fpath)
                try:
                    mtime = _dt.fromtimestamp(os.path.getmtime(fpath)).strftime("%Y-%m-%d %H:%M")
                except OSError:
                    mtime = "?"
                prefix = "> " if i == idx else "  "
                line = f"{prefix}{name:<55} {mtime}"
                if i == idx:
                    stdscr.attron(curses.color_pair(1))
                stdscr.addstr(row, 0, line[:w - 1])
                if i == idx:
                    stdscr.attroff(curses.color_pair(1))

            stdscr.refresh()
            key = stdscr.getch()

            if key in (curses.KEY_UP, ord('k')):
                idx = max(0, idx - 1)
            elif key in (curses.KEY_DOWN, ord('j')):
                idx = min(len(files) - 1, idx + 1)
            elif key in (10, 13, curses.KEY_ENTER):
                return files[idx]
            elif key == ord('n'):
                return _NEW
            elif key in (ord('q'), 27):
                sys.exit(0)

    result = curses.wrapper(_run)

    if result is not _NEW:
        assert isinstance(result, str)
        return result

    files = _gather()
    most_recent = files[0] if files else None

    print("New file suffix (e.g. 'coding', blank for timestamp): ", end="", flush=True)
    try:
        suffix = input().strip()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.")
        sys.exit(1)

    if not suffix:
        suffix = _dt.now().strftime("%Y%m%d_%H%M%S")
    safe = re.sub(r'[^a-zA-Z0-9_-]', '_', suffix)
    new_path = os.path.join(LABELS_DIR, f"focus_labels_{safe}.txt")

    if most_recent:
        shutil.copy2(most_recent, new_path)
    else:
        with open(new_path, "w") as f:
            f.write("[on_task]\n")
            for lbl in DEFAULT_ON_TASK_LABELS:
                f.write(f"{lbl}\n")
            f.write("\n[off_task]\n")
            for lbl in DEFAULT_OFF_TASK_LABELS:
                f.write(f"{lbl}\n")

    editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
    subprocess.run([editor, new_path])
    return new_path


def _check_labels() -> str:
    if not sys.stdin.isatty():
        return LABELS_FILE

    selected = _select_labels_file()

    while True:
        on_labels, off_labels = load_labels(selected)
        print(f"\nLabels:   {selected}" + ("" if os.path.isfile(selected) else " (missing — built-in defaults)"))
        print(f"  On-task ({len(on_labels)}):")
        for lbl in on_labels:
            print(f"    + {lbl}")
        print(f"  Off-task ({len(off_labels)}):")
        for lbl in off_labels:
            print(f"    - {lbl}")
        print()
        print("  [e] Edit labels file  [Enter] Continue")
        try:
            answer = input("  > ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            sys.exit(1)
        if answer != "e":
            break
        editor = os.environ.get("VISUAL") or os.environ.get("EDITOR") or "nano"
        subprocess.run([editor, selected])
        print()

    return selected


def _check_known_titles():
    try:
        with open(KNOWN_TITLES_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        return
    except Exception:
        return

    items = data.get("recent_on_task", [])
    items = [x for x in items if isinstance(x, dict) and x.get("title")]
    if not items:
        return

    if not sys.stdin.isatty():
        return

    print()
    print("Recent on-task windows (auto-greenlit, used for refocus):")
    for x in items:
        score = x.get("score", 0.0)
        print(f"  {x.get('title','')!r} class={x.get('wm_class','')!r} score={score:.4f}")
    print()
    print(f"  [c] Clear all  [k] Keep  [anything else] Cancel and edit {KNOWN_TITLES_FILE}")
    try:
        answer = input("  > ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\nAborted.")
        sys.exit(1)
    if answer == "c":
        with open(KNOWN_TITLES_FILE, "w") as f:
            json.dump({"recent_on_task": []}, f, indent=2)
        print("Cleared.")
    elif answer == "k":
        print("Keeping existing entries.")
    else:
        print(f"Exiting — edit {KNOWN_TITLES_FILE} then re-run.")
        sys.exit(0)
    print()
