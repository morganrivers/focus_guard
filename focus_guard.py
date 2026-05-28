#!/usr/bin/env python3
"""Focus guard: CLIP screenshot check + drand tlock stop signal + backdoor."""

import argparse
import pwd
import signal
import subprocess
import tempfile
import time
import sys
import os
import json
import re
import traceback
from datetime import datetime, date
import numpy as np
import requests
import pytesseract
from PIL import Image
from fastembed import ImageEmbedding, TextEmbedding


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

# --- Config ---
PROJECT_DIR = CFG["FOCUS_DIR"]
DEV_USER = CFG["FOCUS_USER"]
LEARNING_MODE = True          # True: ask via zenity when off-task threshold crossed; False: just use saved list
KNOWN_TITLES_FILE = os.path.join(PROJECT_DIR, "known_titles.json")
LABELS_FILE = os.path.join(PROJECT_DIR, "focus_labels.txt")
ZENITY_TITLE_BUDGET = 3       # max unique window titles to ask about per session (non-rolling mode)
ROLLING_ALLOWANCE = True      # True: token-bucket allowances; False: fixed ZENITY_TITLE_BUDGET
ALLOWANCE_MAX = 3             # max allowances held at once
ALLOWANCE_EARN_MINUTES = 10   # on-task minutes needed to earn +1 allowance
CONSECUTIVE_ON_TASK_REQUIRED = 2  # consecutive on-task checks needed to reset the off-task streak
CAPTURE_DIR = CFG.get("FOCUS_CAPTURE_DIR", os.environ.get("FOCUS_CAPTURE_DIR", ""))  # set to save screenshots

# Fallback labels used only when LABELS_FILE is missing — the installed copy
# of focus_labels.txt is the source of truth users edit between sessions.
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
ON_TASK_LABELS: list[str] = []
OFF_TASK_LABELS: list[str] = []
CHECK_INTERVAL = 15
DRAND_CHECK_INTERVAL = 30
SNOOZE_DURATION_SEC = float(os.environ.get("FOCUS_SNOOZE_DURATION_MIN", "3")) * 60
SNOOZE_EARN_SEC     = float(os.environ.get("FOCUS_SNOOZE_EARN_MIN",     "5")) * 60
BACKDOOR_FILE = "/tmp/focus_guard_stop"
BAR_FILE = "/tmp/i3_focus"

DRAND_API = "https://api.drand.sh"
CHAIN_HASH = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"

# drand quicknet chain parameters — stable, public constants. Hardcoded so session
# start doesn't need network. Verify with: curl https://api.drand.sh/$CHAIN_HASH/info
QUICKNET_PERIOD = 3
QUICKNET_GENESIS_TIME = 1692803367
QUICKNET_PUBKEY = (
    "83cf0f2896adee7eb8b5f01fcad3912212c437e0073e911fb90022d3e760183c"
    "8c4b450b6a0a6c3ac6a5776a2d1064510d1fec758c921cc22b0e17e63aaf4bcb"
    "5ed66304de9cf809bd274ca73bab4af5a6e9c76a4bc09e76eae8991ef5ece45a"
)

def log(msg: str):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

# --- Labels ---

def load_labels() -> tuple[list[str], list[str]]:
    """Parse LABELS_FILE; fall back to defaults if it's missing.

    Format: '[on_task]' / '[off_task]' section headers, one label per line,
    '#' comments and blank lines ignored. A missing file is normal on first
    run (defaults used); empty sections raise so the user notices the typo
    before a session runs with broken classification.
    """
    if not os.path.isfile(LABELS_FILE):
        log(f"LABELS — file not found at {LABELS_FILE}, using built-in defaults")
        return list(DEFAULT_ON_TASK_LABELS), list(DEFAULT_OFF_TASK_LABELS)

    sections: dict[str, list[str]] = {"on_task": [], "off_task": []}
    current: str | None = None
    with open(LABELS_FILE) as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                name = line[1:-1].strip().lower()
                if name not in sections:
                    raise ValueError(f"{LABELS_FILE}:{lineno}: unknown section '[{name}]' (expected [on_task] or [off_task])")
                current = name
                continue
            if current is None:
                raise ValueError(f"{LABELS_FILE}:{lineno}: label '{line}' before any [on_task]/[off_task] section")
            sections[current].append(line)

    if not sections["on_task"] or not sections["off_task"]:
        raise ValueError(f"{LABELS_FILE}: both [on_task] and [off_task] must contain at least one label")
    return sections["on_task"], sections["off_task"]

# --- Known titles ---

def load_known_titles() -> list[str]:
    try:
        with open(KNOWN_TITLES_FILE) as f:
            return json.load(f).get("on_task", [])
    except FileNotFoundError:
        return []
    except Exception:
        return []

def save_known_title(title: str):
    try:
        try:
            with open(KNOWN_TITLES_FILE) as f:
                data = json.load(f)
        except Exception:
            data = {"on_task": []}
        if title not in data["on_task"]:
            data["on_task"].append(title)
        with open(KNOWN_TITLES_FILE, "w") as f:
            json.dump(data, f, indent=2)
    except Exception as e:
        log(f"KNOWN TITLES SAVE ERROR — {e}")

def ask_user(window_title: str, allowances: int = 0, allowance_max: int = 0,
             snooze_available: bool = False, snooze_earn_remaining_sec: float = 0) -> bool | str | None:
    # notify-send --action buttons don't work in this desktop env — always use zenity.
    return _ask_zenity(window_title, allowances, allowance_max, snooze_available, snooze_earn_remaining_sec)

def _ask_zenity(window_title: str, allowances: int = 0, allowance_max: int = 0,
                snooze_available: bool = False, snooze_earn_remaining_sec: float = 0) -> bool | str | None:
    try:
        snooze_min = int(SNOOZE_DURATION_SEC // 60)
        active_label = f"Snooze {snooze_min}m"
        if snooze_available:
            info_str = f"{allowances}/{allowance_max} allowances left (Yes costs 1)"
            cmd = ["sudo", "-u", DEV_USER, "/usr/local/bin/focus_zenity", window_title, info_str, active_label]
        else:
            earn_min = snooze_earn_remaining_sec / 60
            info_str = (
                f"{allowances}/{allowance_max} allowances left (Yes costs 1)\n"
                f"Snooze: earn {earn_min:.1f}m more on-task to unlock"
            )
            cmd = ["sudo", "-u", DEV_USER, "/usr/local/bin/focus_zenity", window_title, info_str]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            if snooze_available and result.stdout.strip() == active_label:
                return "snooze"
            return False
        return None  # timeout (rc=5) or error
    except Exception as e:
        log(f"ZENITY ERROR — {e}")
        return None

# --- drand ---

def round_for_time(target: datetime) -> int:
    delta = target.timestamp() - QUICKNET_GENESIS_TIME
    return max(1, int(delta / QUICKNET_PERIOD) + 1)

def round_published(round_number: int) -> bool:
    try:
        r = requests.get(f"{DRAND_API}/{CHAIN_HASH}/public/{round_number}", timeout=10)
        return r.status_code == 200
    except Exception as e:
        log(f"drand check error: {e}")
        return False

# --- Model (fastembed / ONNX CLIP) ---

CLIP_TEXT_MODEL = "Qdrant/clip-ViT-B-32-text"
CLIP_VISION_MODEL = "Qdrant/clip-ViT-B-32-vision"
MODELS_CACHE_DIR = os.path.join(PROJECT_DIR, "models")

_LABEL_EMBS = None   # numpy array (N_labels, D), L2-normalized
_TEXT_MODEL = None
_VISION_MODEL = None


def _l2_normalize(vec):
    n = np.linalg.norm(vec)
    return vec if n == 0 else (vec / n)


def load_model():
    """Load fastembed CLIP text + vision encoders and pre-compute label embeddings.

    Returns a (text_model, vision_model) tuple kept for compatibility with the
    existing call sites; module-level globals hold the embeddings.
    """
    global _LABEL_EMBS, _TEXT_MODEL, _VISION_MODEL
    os.makedirs(MODELS_CACHE_DIR, exist_ok=True)
    _TEXT_MODEL = TextEmbedding(model_name=CLIP_TEXT_MODEL, cache_dir=MODELS_CACHE_DIR)
    _VISION_MODEL = ImageEmbedding(model_name=CLIP_VISION_MODEL, cache_dir=MODELS_CACHE_DIR)
    label_vecs = list(_TEXT_MODEL.embed(ON_TASK_LABELS + OFF_TASK_LABELS))
    arr = np.vstack([v.astype(np.float32) for v in label_vecs])
    arr = arr / np.linalg.norm(arr, axis=1, keepdims=True)
    _LABEL_EMBS = arr
    return (_TEXT_MODEL, _VISION_MODEL)

def get_active_window_title() -> str:
    try:
        result = subprocess.run(
            ["xdotool", "getactivewindow", "getwindowname"],
            capture_output=True, text=True, timeout=5,
        )
        return result.stdout.strip()
    except Exception:
        return ""

def get_active_window_pid() -> int | None:
    try:
        result = subprocess.run(
            ["xdotool", "getactivewindow", "getwindowpid"],
            capture_output=True, text=True, timeout=5,
        )
        pid = int(result.stdout.strip())
        return pid if pid >= 100 else None
    except Exception:
        return None

_PNG_MAGIC = b'\x89PNG\r\n\x1a\n'

def _screenshot_valid(path: str) -> bool:
    try:
        if os.path.getsize(path) < 512:
            return False
        with open(path, 'rb') as f:
            return f.read(8) == _PNG_MAGIC
    except OSError:
        return False

def take_screenshot(path: str) -> str:
    """Takes screenshot of the active window; falls back to full screen if no focused window."""
    title = get_active_window_title()
    subprocess.run(["scrot", "-u", path], check=False)
    if not _screenshot_valid(path):
        log("SCREENSHOT — focused-window capture invalid, falling back to full screen")
        if os.path.exists(path):
            os.unlink(path)
        subprocess.run(["scrot", path], check=True)
    return title

def check_on_task(model, image_path: str, window_title: str = "") -> tuple[bool, float, list]:
    return _check_on_task_clip(model, image_path, window_title)

_STOPWORDS = {
    "the", "a", "an", "and", "or", "of", "to", "in", "is", "it", "that",
    "this", "for", "on", "with", "as", "at", "by", "be", "are", "was",
    "from", "has", "have", "not", "but", "its", "if", "so", "do", "we",
    "you", "i", "my", "your", "their", "our", "he", "she", "they", "his",
}

_OCR_CONFIG = "--oem 1 --psm 11"  # LSTM only, sparse text — fastest useful mode

def _ocr_text(image_path: str) -> str:
    try:
        img = Image.open(image_path).convert("L")  # grayscale
        raw = pytesseract.image_to_string(img, config=_OCR_CONFIG)
        words = re.findall(r"[a-zA-Z]{3,}", raw)
        seen = set()
        unique = []
        for w in words:
            lw = w.lower()
            if lw not in _STOPWORDS and lw not in seen:
                seen.add(lw)
                unique.append(w)
        return " ".join(unique[:60])
    except Exception:
        return ""

def _check_on_task_clip(model, image_path: str, window_title: str = "") -> tuple[bool, float, list]:
    text_model, vision_model = model
    img_emb = next(vision_model.embed([image_path])).astype(np.float32)
    img_emb = _l2_normalize(img_emb)

    ocr_text = _ocr_text(image_path)
    text_signal = " ".join(p for p in [window_title, ocr_text] if p)
    if text_signal:
        text_emb = next(text_model.embed([text_signal])).astype(np.float32)
        text_emb = _l2_normalize(text_emb)
        combined = _l2_normalize(0.5 * img_emb + 0.5 * text_emb)
    else:
        combined = img_emb

    # _LABEL_EMBS rows are pre-normalized, combined is normalized → dot = cosine.
    scores = (_LABEL_EMBS @ combined).tolist()
    all_labels = ON_TASK_LABELS + OFF_TASK_LABELS
    labeled = list(zip(all_labels, scores))
    best_on = max(scores[:len(ON_TASK_LABELS)])
    best_off = max(scores[len(ON_TASK_LABELS):])
    return best_on > best_off, best_on - best_off, labeled

# --- actions ---

def notify(title: str, message: str):
    log(f"NOTIFY — sending: title={title!r} message={message!r}")
    result = subprocess.run([
        "sudo", "-u", DEV_USER, "/usr/local/bin/focus_notify", "-u", "critical", "-t", "4000", title, message,
    ], capture_output=True, text=True)
    if result.returncode != 0:
        log(f"NOTIFY ERROR — exit={result.returncode} stderr={result.stderr.strip()!r}")
    else:
        log(f"NOTIFY OK — exit=0")

def get_session_id() -> str:
    r = subprocess.run(["loginctl", "list-sessions", "--no-legend"], capture_output=True, text=True)
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[2] == DEV_USER:
            log(f"SESSION — found session {parts[0]} for {DEV_USER}")
            return parts[0]
    log(f"SESSION — no session found for {DEV_USER}!")
    return ""

def lock_screen():
    log("LOCK — sleeping 4s then locking screen...")
    time.sleep(4)
    session = get_session_id()
    if session:
        result = subprocess.run(["sudo", "loginctl", "lock-session", session], capture_output=True, text=True)
        log(f"LOCK — loginctl exit={result.returncode} stderr={result.stderr.strip()!r}")
    else:
        log("LOCK — skipped, no session found")

def kill_window(pid: int):
    log(f"VIOLENT — killing PID {pid}...")
    result = subprocess.run(
        ["sudo", "/usr/local/bin/focus_kill_window", str(pid)],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        log(f"VIOLENT — killed PID {pid}")
    else:
        log(f"VIOLENT — kill failed (exit {result.returncode}): {result.stderr.strip()!r}, falling back to lock")
        lock_screen()

def bar_write(intervals_on: int, intervals_off: int, start_time: datetime, stop_time: datetime, violent: bool = False):
    on_min = intervals_on * CHECK_INTERVAL / 60
    off_min = intervals_off * CHECK_INTERVAL / 60
    now = datetime.now()
    total_sec = (stop_time - start_time).total_seconds()
    elapsed_sec = (now - start_time).total_seconds()
    pct = max(0.0, min(1.0, elapsed_sec / total_sec)) if total_sec > 0 else 0.0
    remaining_min = max(0.0, (stop_time - now).total_seconds() / 60)
    bar_width = 8
    filled = round(pct * bar_width)
    bar = "█" * filled + "░" * (bar_width - filled)
    label = "focus†" if violent else "focus"
    text = f"#a3be8c|{label}: {bar} {pct*100:.0f}% on={on_min:.1f}m off={off_min:.1f}m {remaining_min:.0f}m left"
    try:
        with open(BAR_FILE, "w") as f:
            f.write(text)
        log(f"BAR — {text}")
    except OSError as e:
        log(f"BAR ERROR — {e}")

def bar_clear():
    try:
        os.unlink(BAR_FILE)
    except OSError:
        pass

def lock_project():
    log("PROJECT — locking (chown to focusguard)...")
    subprocess.run(["sudo", "/usr/local/bin/focus_lock"], check=False)
    log("PROJECT — locked")

def unlock_project():
    log(f"PROJECT — unlocking (chown to {DEV_USER})...")
    subprocess.run(["sudo", "/usr/local/bin/focus_unlock"], check=False)
    log("PROJECT — unlocked")

def lock_sudo(stop_round: int, stop_ts: int, pubkey_hex: str = "") -> bool:
    log(f"SUDO — locking (drand round {stop_round}, stop_ts {stop_ts})...")
    result = subprocess.run(
        ["sudo", "/usr/local/bin/focus_sudo_lock", str(stop_round), str(stop_ts), pubkey_hex],
        check=False,
    )
    if result.returncode == 0:
        log("SUDO — locked")
        return True
    log(f"SUDO — lock failed (exit {result.returncode}), continuing without sudo lock")
    return False

def unlock_sudo():
    log("SUDO — checking beacon/clock for unlock...")
    subprocess.run(["sudo", "/usr/local/bin/focus_sudo_unlock"], check=False)

def unlock_sudo_backdoor():
    log("SUDO — backdoor unlock (unconditional)...")
    subprocess.run(["sudo", "/usr/local/bin/focus_sudo_unlock_backdoor"], check=False)

# --- main ---

def _format_duration(seconds: float) -> str:
    total_min = round(seconds / 60)
    if total_min < 60:
        return f"{total_min} minutes"
    h, m = divmod(total_min, 60)
    return f"{h} hours" if m == 0 else f"{h} hours {m} minutes"

def confirm_long_session(remaining_seconds: float, violent: bool):
    """Gate sessions over 10 minutes behind a typed confirmation.

    Fires for any long session — locking or violent — so a mistyped duration
    can't strand the user. In --violent mode prints an extra prominent
    warning that off-task windows are killed (not just hidden behind a lock),
    so a user who reflex-types the confirmation still sees the escalation.
    """
    if remaining_seconds <= 600:
        return
    if not sys.stdin.isatty():
        log("CONFIRM — no tty, skipping long-session confirmation")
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
            break
        print(f"  Expected exactly: {expected!r}")

def parse_stop_time(s: str) -> datetime:
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            t = datetime.strptime(s, fmt)
            return datetime.combine(date.today(), t.time())
        except ValueError:
            continue
    return datetime.fromisoformat(s)

def main():
    parser = argparse.ArgumentParser(description="Focus Guard")
    parser.add_argument("stop_time", nargs="?", help="Stop time (HH:MM)")
    parser.add_argument("--violent", action="store_true", help="Kill off-task window process instead of locking screen")
    parser.add_argument("--allowances", type=int, default=None, metavar="N", help="Override max allowances (default: ALLOWANCE_MAX in config)")
    parser.add_argument(
        "--off-task-minutes",
        type=float,
        default=None,
        metavar="MIN",
        help="Minutes of consecutive off-task time before locking/killing (default: 1.0). Brief glances under this threshold are tolerated. Also settable via FOCUS_OFF_TASK_MINUTES env var.",
    )
    args = parser.parse_args()

    raw = args.stop_time or os.environ.get("FOCUS_STOP_TIME")
    violent = args.violent

    global ALLOWANCE_MAX
    if args.allowances is not None:
        ALLOWANCE_MAX = args.allowances

    off_task_threshold_min = args.off_task_minutes
    if off_task_threshold_min is None:
        env_val = os.environ.get("FOCUS_OFF_TASK_MINUTES", "").strip()
        if env_val:
            try:
                off_task_threshold_min = float(env_val)
            except ValueError:
                log(f"FOCUS_OFF_TASK_MINUTES invalid: {env_val!r}, using default 1.0")
    if off_task_threshold_min is None:
        off_task_threshold_min = 1.0
    if off_task_threshold_min < 0:
        off_task_threshold_min = 0.0
    off_task_threshold_sec = off_task_threshold_min * 60.0

    if not raw:
        print("Usage: focus_guard.py HH:MM  (e.g. 17:00)")
        print(f"Backdoor: touch {BACKDOOR_FILE}")
        sys.exit(1)

    stop_time = parse_stop_time(raw)
    remaining_preview = (stop_time - datetime.now()).total_seconds()

    confirm_long_session(remaining_preview, violent)

    try:
        with open(BAR_FILE, "w") as f:
            f.write("#ebcb8b|AI loading...")
    except OSError:
        pass

    print(f"PID: {os.getpid()}", flush=True)

    global ON_TASK_LABELS, OFF_TASK_LABELS
    ON_TASK_LABELS, OFF_TASK_LABELS = load_labels()
    print(f"Labels file:  {LABELS_FILE}", flush=True)
    print(f"  on-task ({len(ON_TASK_LABELS)}):  {ON_TASK_LABELS}", flush=True)
    print(f"  off-task ({len(OFF_TASK_LABELS)}): {OFF_TASK_LABELS}", flush=True)

    print("Loading CLIP (fastembed)...", flush=True)
    try:
        model = load_model()
        # fastembed's vision model is lazy — encode a dummy image so a missing or
        # corrupt model file surfaces here (loud notify) rather than as a swallowed
        # error in the first real loop iteration.
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            smoke_path = f.name
        try:
            Image.new("RGB", (8, 8), color=(0, 0, 0)).save(smoke_path)
            next(model[1].embed([smoke_path]))
        finally:
            try:
                os.unlink(smoke_path)
            except OSError:
                pass
    except Exception as e:
        log(f"CLIP LOAD ERROR — {e}")
        traceback.print_exc()
        notify(
            "Focus Guard — CLIP failed to load",
            f"CLIP model not loaded: {e}. To re-download, delete {MODELS_CACHE_DIR} and restart focus_guard.service.",
        )
        sys.exit(1)
    print("CLIP loaded.", flush=True)

    use_system_time = os.environ.get("FOCUS_USE_SYSTEM_TIME", "").lower() in ("1", "true", "yes")

    stop_round = 0
    if use_system_time:
        print(f"Stop mode:    system clock (forced via FOCUS_USE_SYSTEM_TIME)", flush=True)
    else:
        stop_round = round_for_time(stop_time)
        print(f"Stop round:   {stop_round} (drand quicknet, hardcoded constants)", flush=True)

    notify("Focus Guard", f"Session started — ends at {stop_time.strftime('%H:%M:%S')}")

    print(f"Stop time:    {stop_time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    print(f"Current time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    remaining = (stop_time - datetime.now()).total_seconds()
    print(f"Remaining:    {remaining:.0f}s ({remaining/60:.1f}m)", flush=True)
    print(f"Backdoor:     touch {BACKDOOR_FILE}", flush=True)
    print(f"Check interval: {CHECK_INTERVAL}s clip", flush=True)
    print(f"Off-task threshold: {off_task_threshold_min:g}m before {'kill' if violent else 'lock'}", flush=True)
    if ROLLING_ALLOWANCE:
        print(f"Allowances:   {ALLOWANCE_MAX} max, earn +1 per {ALLOWANCE_EARN_MINUTES}m on-task", flush=True)
    if CAPTURE_DIR:
        print(f"Captures:     saving to {CAPTURE_DIR}", flush=True)
    print(flush=True)

    lock_project()
    sudo_locked = False
    if not use_system_time:
        sudo_locked = lock_sudo(stop_round, int(stop_time.timestamp()), QUICKNET_PUBKEY)
        if not sudo_locked:
            # Encryption failed (node missing, tlock lib broken, etc.) — degrade to
            # system-time mode so the session still runs.
            log("DRAND — encryption setup failed, falling back to system-time mode")
            notify("Focus Guard", "tlock unavailable — using system clock for this session")
            use_system_time = True
            stop_round = 0
            sudo_locked = lock_sudo(0, int(stop_time.timestamp()))
        else:
            # If service restarted after a reboot, the stored round may differ from what we
            # computed from today's env-file stop time — prefer the stored one.
            try:
                stored_round = int(open("/etc/focus_guard_stop_round").read().strip())
                if stored_round > 0 and stored_round != stop_round:
                    log(f"DRAND — using stored round {stored_round} (computed {stop_round} from env stop time)")
                    stop_round = stored_round
            except Exception:
                pass
    else:
        sudo_locked = lock_sudo(0, int(stop_time.timestamp()))

    start_time = datetime.now()
    last_clip_check = 0
    last_drand_check = 0
    intervals_on = 0
    intervals_off = 0
    check_count = 0
    # Zenity budget tracking
    asked_titles: set[str] = set()       # for fixed-budget mode
    allowances = ALLOWANCE_MAX            # for rolling mode
    on_task_intervals_since_earned = 0   # for rolling mode
    backdoor_triggered = False
    off_streak_start: float | None = None  # wall-clock time the current off-task streak began
    consecutive_on_task = 0               # consecutive on-task checks; resets streak only after N
    clip_failure_count = 0                # consecutive CLIP errors; resets on success
    window_samples: list[str] = []        # window titles sampled between CLIP checks
    last_snooze_time: float | None = None  # wall-clock time snooze was last activated
    snooze_tokens: int = 0                # 0 or 1 — earned by on-task time, capped at 1
    on_task_sec_for_snooze: float = 0.0  # accumulates during on-task checks toward next earn
    exit_reason = "unknown"

    def _signal_handler(signum, frame):
        sig_name = signal.Signals(signum).name
        log(f"SIGNAL — received {sig_name} ({signum}), exiting cleanly")
        notify("Focus Guard — stopped", f"Received {sig_name} — session ended early")
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGHUP, _signal_handler)

    try:
        while True:
            now = time.time()

            if os.path.exists(BACKDOOR_FILE):
                log("Backdoor file detected — exiting.")
                try:
                    os.remove(BACKDOOR_FILE)
                except OSError:
                    pass
                backdoor_triggered = True
                exit_reason = "backdoor"
                break

            # Stop condition
            if use_system_time:
                if datetime.now() >= stop_time:
                    log("System clock — session over")
                    notify("Focus Guard", "Time's up!")
                    exit_reason = "timer_elapsed"
                    break
            elif now - last_drand_check >= DRAND_CHECK_INTERVAL:
                last_drand_check = now
                log(f"DRAND — checking round {stop_round}...")
                if round_published(stop_round):
                    log(f"DRAND — round {stop_round} published, session over")
                    notify("Focus Guard", "Time's up!")
                    exit_reason = "drand_elapsed"
                    break
                else:
                    remaining = max(0, stop_time.timestamp() - time.time())
                    log(f"DRAND — round not yet published, {remaining:.0f}s remaining")

            _in_snooze = last_snooze_time is not None and now < last_snooze_time + SNOOZE_DURATION_SEC

            if _in_snooze and now - last_clip_check >= CHECK_INTERVAL:
                _snooze_rem = last_snooze_time + SNOOZE_DURATION_SEC - now
                log(f"SNOOZE — {_snooze_rem:.0f}s remaining, skipping CLIP")
                try:
                    with open(BAR_FILE, "w") as f:
                        f.write(f"#ebcb8b|focus: snooze {_snooze_rem:.0f}s")
                except OSError:
                    pass
                last_clip_check = now

            if not _in_snooze and now - last_clip_check >= CHECK_INTERVAL:
                if last_snooze_time is not None and now < last_snooze_time + SNOOZE_DURATION_SEC + CHECK_INTERVAL:
                    log("SNOOZE — ended, resuming normal checks")
                check_count += 1
                log(f"CLIP — check #{check_count} starting screenshot...")
                path = None
                try:
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                        path = f.name
                    os.unlink(path)  # let scrot create it fresh (won't overwrite existing file)
                    take_screenshot(path)
                    window_pid = get_active_window_pid() if violent else None
                    if window_samples:
                        _counts: dict[str, int] = {}
                        for _s in window_samples:
                            _counts[_s] = _counts.get(_s, 0) + 1
                        win_title = max(_counts, key=lambda k: _counts[k])
                        log(f"WINDOW — {win_title!r} (dominant: {_counts[win_title]}/{len(window_samples)} samples)  pid={window_pid}")
                        window_samples.clear()
                    else:
                        win_title = get_active_window_title()
                        log(f"WINDOW — {win_title!r} (no samples, live read)  pid={window_pid}")

                    # Green-light: known on-task title skips CLIP entirely
                    known_titles = load_known_titles()
                    if win_title and win_title in known_titles:
                        log(f"KNOWN TITLE — green-lit, skipping CLIP")
                        on_task, margin, labeled = True, 1.0, [("known on-task title", 1.0)]
                    else:
                        ocr = _ocr_text(path)
                        log(f"OCR — {len(ocr)} chars: {ocr[:120]!r}")
                        log("CLIP — running inference...")
                        on_task, margin, labeled = check_on_task(model, path, window_title=win_title)

                    if on_task:
                        intervals_on += 1
                        consecutive_on_task += 1
                        if consecutive_on_task >= CONSECUTIVE_ON_TASK_REQUIRED:
                            off_streak_start = None
                        if ROLLING_ALLOWANCE and allowances < ALLOWANCE_MAX:
                            on_task_intervals_since_earned += 1
                            earn_after = int(ALLOWANCE_EARN_MINUTES * 60 / CHECK_INTERVAL)
                            if on_task_intervals_since_earned >= earn_after:
                                allowances += 1
                                on_task_intervals_since_earned = 0
                                log(f"ALLOWANCE — earned +1, now {allowances}/{ALLOWANCE_MAX}")
                        if snooze_tokens < 1:
                            on_task_sec_for_snooze += CHECK_INTERVAL
                            if on_task_sec_for_snooze >= SNOOZE_EARN_SEC:
                                snooze_tokens = 1
                                on_task_sec_for_snooze = 0.0
                                snooze_min = int(SNOOZE_DURATION_SEC // 60)
                                log(f"SNOOZE — earned a snooze token ({snooze_min}m)")
                                notify("Focus Guard", f"Nice focus! You've earned a {snooze_min}-minute snooze.")
                    else:
                        consecutive_on_task = 0
                        intervals_off += 1
                        if off_streak_start is None:
                            off_streak_start = time.time()
                        elapsed_so_far = time.time() - off_streak_start
                        notify("Focus Guard", f"Off-task: {win_title!r} — {elapsed_so_far:.0f}s/{off_task_threshold_sec:.0f}s")

                    allowance_str = f"  allowances={allowances}/{ALLOWANCE_MAX}" if ROLLING_ALLOWANCE else ""
                    status = "ON TASK ✓" if on_task else "OFF TASK ✗"
                    log(f"CLIP — {status}  margin={margin:+.4f}  checks={check_count}  on={intervals_on}  off={intervals_off}{allowance_str}")
                    log("CLIP — scores:")
                    for label, score in sorted(labeled, key=lambda x: -x[1]):
                        if label in ON_TASK_LABELS:
                            tag = "(ON) "
                        elif label in OFF_TASK_LABELS:
                            tag = "(OFF)"
                        else:
                            tag = "     "
                        log(f"         {tag} {score:.4f}  {label}")

                    bar_write(intervals_on, intervals_off, start_time, stop_time, violent)

                    if not on_task:
                        elapsed_off = time.time() - off_streak_start
                        if elapsed_off >= off_task_threshold_sec:
                            # Grace period elapsed — ask via zenity. The answer is now binding:
                            # on-task → save + spend allowance; off-task/timeout → lock/kill.
                            acted = False
                            if LEARNING_MODE and win_title:
                                snooze_avail = snooze_tokens > 0
                                earn_remaining = max(0.0, SNOOZE_EARN_SEC - on_task_sec_for_snooze)
                                if ROLLING_ALLOWANCE:
                                    can_ask = allowances > 0
                                else:
                                    can_ask = win_title not in asked_titles and len(asked_titles) < ZENITY_TITLE_BUDGET
                                    if can_ask:
                                        asked_titles.add(win_title)
                                log(f"ZENITY — asking about {win_title!r} (allowances: {allowances}/{ALLOWANCE_MAX}, snooze={'available' if snooze_avail else f'earn {earn_remaining/60:.1f}m'})")
                                user_says = ask_user(
                                    win_title,
                                    allowances if can_ask else 0,
                                    ALLOWANCE_MAX,
                                    snooze_avail,
                                    earn_remaining,
                                )
                                if user_says is True and can_ask:
                                    if ROLLING_ALLOWANCE:
                                        allowances -= 1
                                        log(f"ALLOWANCE — used 1 (override), now {allowances}/{ALLOWANCE_MAX}")
                                    save_known_title(win_title)
                                    log(f"LEARNED — '{win_title}' added to on-task list")
                                    on_task = True
                                    off_streak_start = None
                                    acted = True
                                elif user_says == "snooze":
                                    last_snooze_time = now
                                    snooze_tokens -= 1
                                    on_task_sec_for_snooze = 0.0
                                    off_streak_start = None
                                    consecutive_on_task = 0
                                    resume_at = datetime.fromtimestamp(now + SNOOZE_DURATION_SEC).strftime('%H:%M:%S')
                                    log(f"SNOOZE — activated for {SNOOZE_DURATION_SEC/60:.0f}m, checks resume at {resume_at}")
                                    notify("Focus Guard", f"Snoozed — checks resume at {resume_at}. Earn {SNOOZE_EARN_SEC/60:.0f}m on-task for next snooze.")
                                    acted = True
                                else:
                                    log("ZENITY — confirmed off-task (or timed out), locking/killing")

                            if not acted:
                                if violent and window_pid:
                                    notify("Focus Guard", f"Off-task {elapsed_off:.0f}s — killing window (PID {window_pid}) in 4s...")
                                    time.sleep(4)
                                    kill_window(window_pid)
                                else:
                                    notify("Focus Guard", f"Off-task {elapsed_off:.0f}s — locking in 4s...")
                                    lock_screen()
                                # Restart the grace period after acting — prevents zenity from
                                # firing on every check while the off-task window stays focused.
                                off_streak_start = time.time()
                                consecutive_on_task = 0
                        else:
                            log(f"OFF-TASK — {elapsed_off:.0f}s/{off_task_threshold_sec:.0f}s grace period, holding")

                    clip_failure_count = 0
                except Exception as e:
                    clip_failure_count += 1
                    log(f"CLIP ERROR — {e} (consecutive: {clip_failure_count})")
                    traceback.print_exc()
                    notify(
                        "Focus Guard — CLIP error",
                        f"CLIP inference failed ({clip_failure_count}x): {e}. If this repeats, delete {MODELS_CACHE_DIR} and restart focus_guard.service to re-download.",
                    )
                    if clip_failure_count >= 3:
                        log("CLIP — 3 consecutive failures, exiting so service can restart")
                        notify(
                            "Focus Guard — stopping",
                            f"CLIP failed 3x in a row. Re-download with: rm -rf {MODELS_CACHE_DIR} && sudo systemctl restart focus_guard.service",
                        )
                        exit_reason = "clip_failures"
                        break
                finally:
                    if path is not None:
                        if CAPTURE_DIR:
                            try:
                                os.makedirs(CAPTURE_DIR, exist_ok=True)
                                ts = time.strftime("%Y%m%d_%H%M%S")
                                dest = os.path.join(CAPTURE_DIR, f"{ts}_{check_count:04d}.png")
                                os.rename(path, dest)
                                path = None
                            except OSError as e:
                                log(f"CAPTURE — archive to {CAPTURE_DIR} failed: {e}")
                        if path is not None:
                            try:
                                os.unlink(path)
                            except OSError:
                                pass
                    last_clip_check = time.time()

            # Poll for the backdoor file frequently so `touch /tmp/focus_guard_stop`
            # is noticed within ~0.5s instead of waiting for the next loop iteration.
            for _i in range(10):  # ~5s total in 0.5s chunks
                if os.path.exists(BACKDOOR_FILE):
                    break
                if _i % 6 == 0:  # sample every ~3s
                    _t = get_active_window_title()
                    if _t:
                        window_samples.append(_t)
                time.sleep(0.5)
    except SystemExit:
        raise
    except Exception as e:
        exit_reason = f"exception: {e}"
        log(f"FATAL — unhandled exception in main loop: {e}")
        traceback.print_exc()
        notify("Focus Guard — crashed", f"Unexpected error: {e}")
        raise
    finally:
        log(f"SESSION END — reason={exit_reason!r}  on={intervals_on}  off={intervals_off}  checks={check_count}")
        bar_clear()
        unlock_project()
        if sudo_locked:
            if backdoor_triggered:
                unlock_sudo_backdoor()
            else:
                unlock_sudo()

if __name__ == "__main__":
    main()
