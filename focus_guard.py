#!/usr/bin/env python3
"""Focus guard: MiniLM+tesseract screenshot check + drand tlock stop signal + backdoor."""

import argparse
import re
import shutil
import signal
import subprocess
import tempfile
import time
import sys
import os
import json
import traceback
from datetime import datetime, date
import numpy as np
import requests
import pytesseract
from PIL import Image
import _minilm_text
import _nomic_text
from focus_guard_common import (
    CFG, PROJECT_DIR, BACKDOOR_FILE, KNOWN_TITLES_FILE, LABELS_FILE,
    _format_duration, confirm_long_session,
    DEFAULT_ON_TASK_LABELS, DEFAULT_OFF_TASK_LABELS, load_labels,
)

try:
    from fastembed import ImageEmbedding, TextEmbedding as _ClipTextEmbedding
    _FASTEMBED_AVAILABLE = True
except ImportError:
    _FASTEMBED_AVAILABLE = False

# --- Config ---
DEV_USER = CFG["FOCUS_USER"]
LEARNING_MODE = True          # True: ask via zenity when off-task threshold crossed; False: just use saved list
ZENITY_TITLE_BUDGET = 3       # max unique window titles to ask about per session (non-rolling mode)
ROLLING_ALLOWANCE = True      # True: token-bucket allowances; False: fixed ZENITY_TITLE_BUDGET
ALLOWANCE_MAX = 3             # max allowances held at once
ALLOWANCE_EARN_MINUTES = 10   # on-task minutes needed to earn +1 allowance
CONSECUTIVE_ON_TASK_REQUIRED = 2  # consecutive on-task checks needed to reset the off-task streak
CONFIDENT_OFF_TASK_MARGIN = -0.15  # margin below this skips the allowance/zenity dialog entirely
RECENT_ON_TASK_MAX = 10           # recent on-task (title+class) records retained for refocus/green-light
RECENT_REFOCUS_CANDIDATES = 3     # top-N most recent considered when picking a refocus target
CAPTURE_DIR = CFG.get("FOCUS_CAPTURE_DIR", os.environ.get("FOCUS_CAPTURE_DIR", ""))  # set to save screenshots
BENCHMARK_DIR = os.path.expanduser("~/Code/focus_guard_benchmark")
BENCHMARK_MAX = 100
BENCHMARK_COOLDOWN_SEC = 300  # skip re-capture of same title within this window

ON_TASK_LABELS: list[str] = []
OFF_TASK_LABELS: list[str] = []
CHECK_INTERVAL = 15
DRAND_CHECK_INTERVAL = 30
IDLE_THRESHOLD_SEC = 180.0
IDLE_NOTIFY_COOLDOWN_SEC = 60.0
SNOOZE_DURATION_SEC = float(os.environ.get("FOCUS_SNOOZE_DURATION_MIN", "3")) * 60
SNOOZE_EARN_SEC     = float(os.environ.get("FOCUS_SNOOZE_EARN_MIN",     "5")) * 60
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

# --- Known titles ---

def load_recent_on_task() -> list[dict]:
    try:
        with open(KNOWN_TITLES_FILE) as f:
            data = json.load(f)
    except FileNotFoundError:
        return []
    except Exception:
        return []
    items = data.get("recent_on_task", [])
    return [x for x in items if isinstance(x, dict) and x.get("title")]

def record_on_task(title: str, wm_class: str, score: float):
    if not title:
        return
    try:
        items = load_recent_on_task()
        items = [x for x in items
                 if not (x.get("title") == title and x.get("wm_class", "") == wm_class)]
        items.insert(0, {
            "title": title,
            "wm_class": wm_class,
            "score": float(score),
            "ts": time.time(),
        })
        items = items[:RECENT_ON_TASK_MAX]
        with open(KNOWN_TITLES_FILE, "w") as f:
            json.dump({"recent_on_task": items}, f, indent=2)
    except Exception as e:
        log(f"RECENT ON-TASK SAVE ERROR — {e}")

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

# --- Model ---

CLASSIFIER = "minilm"  # overridden by --classifier flag in main()

_LABEL_EMBS   = None   # numpy array (N_labels, D), L2-normalized
_MINILM_MODEL = None
_NOMIC_MODEL  = None

# ── CLIP (fastembed) — kept intact; only used when --classifier clip ──────────
CLIP_TEXT_MODEL   = "Qdrant/clip-ViT-B-32-text"
CLIP_VISION_MODEL = "Qdrant/clip-ViT-B-32-vision"
MODELS_CACHE_DIR  = os.path.join(PROJECT_DIR, "models")
_TEXT_MODEL   = None
_VISION_MODEL = None


def _l2_normalize(vec):
    n = np.linalg.norm(vec)
    return vec if n == 0 else (vec / n)


def _load_minilm_model():
    global _LABEL_EMBS, _MINILM_MODEL
    _MINILM_MODEL = _minilm_text.load()
    label_vecs = _MINILM_MODEL.embed(ON_TASK_LABELS + OFF_TASK_LABELS)
    arr = label_vecs / np.linalg.norm(label_vecs, axis=1, keepdims=True)
    _LABEL_EMBS = arr.astype(np.float32)
    return _MINILM_MODEL


def _load_nomic_model():
    global _LABEL_EMBS, _NOMIC_MODEL
    _NOMIC_MODEL = _nomic_text.load()
    label_vecs = _NOMIC_MODEL.embed(ON_TASK_LABELS + OFF_TASK_LABELS, query=False)
    arr = label_vecs / np.linalg.norm(label_vecs, axis=1, keepdims=True)
    _LABEL_EMBS = arr.astype(np.float32)
    return _NOMIC_MODEL


def _load_clip_model():
    global _LABEL_EMBS, _TEXT_MODEL, _VISION_MODEL
    os.makedirs(MODELS_CACHE_DIR, exist_ok=True)
    _TEXT_MODEL   = _ClipTextEmbedding(model_name=CLIP_TEXT_MODEL, cache_dir=MODELS_CACHE_DIR)
    _VISION_MODEL = ImageEmbedding(model_name=CLIP_VISION_MODEL, cache_dir=MODELS_CACHE_DIR)
    label_vecs = list(_TEXT_MODEL.embed(ON_TASK_LABELS + OFF_TASK_LABELS))
    arr = np.vstack([v.astype(np.float32) for v in label_vecs])
    arr = arr / np.linalg.norm(arr, axis=1, keepdims=True)
    _LABEL_EMBS = arr
    return (_TEXT_MODEL, _VISION_MODEL)


def load_model():
    if CLASSIFIER == "nomic":
        return _load_nomic_model()
    if CLASSIFIER == "clip":
        return _load_clip_model()
    return _load_minilm_model()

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

def get_active_window_class() -> str:
    try:
        wid = subprocess.run(
            ["xdotool", "getactivewindow"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
        if not wid:
            return ""
        out = subprocess.run(
            ["xprop", "-id", wid, "WM_CLASS"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        m = re.search(r'"[^"]*",\s*"([^"]*)"', out)
        return m.group(1) if m else ""
    except Exception:
        return ""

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
    if CLASSIFIER == "nomic":
        return _check_on_task_nomic(model, image_path, window_title)
    if CLASSIFIER == "clip":
        return _check_on_task_clip(model, image_path, window_title)
    return _check_on_task_minilm(model, image_path, window_title)


def _check_on_task_minilm(model, image_path: str, window_title: str = "") -> tuple[bool, float, list]:
    ocr_text = _ocr_text(image_path)
    text_signal = " ".join(p for p in [window_title, ocr_text] if p) or "empty screen"
    vec = model.embed([text_signal])[0]
    vec = _l2_normalize(vec)
    scores = (_LABEL_EMBS @ vec).tolist()
    all_labels = ON_TASK_LABELS + OFF_TASK_LABELS
    labeled = list(zip(all_labels, scores))
    best_on  = max(scores[:len(ON_TASK_LABELS)])
    best_off = max(scores[len(ON_TASK_LABELS):])
    return best_on > best_off, best_on - best_off, labeled


def _check_on_task_nomic(model, image_path: str, window_title: str = "") -> tuple[bool, float, list]:
    ocr_text = _ocr_text(image_path)
    text_signal = " ".join(p for p in [window_title, ocr_text] if p) or "empty screen"
    vec = model.embed([text_signal], query=True)[0]
    vec = _l2_normalize(vec)
    scores = (_LABEL_EMBS @ vec).tolist()
    all_labels = ON_TASK_LABELS + OFF_TASK_LABELS
    labeled = list(zip(all_labels, scores))
    best_on  = max(scores[:len(ON_TASK_LABELS)])
    best_off = max(scores[len(ON_TASK_LABELS):])
    return best_on > best_off, best_on - best_off, labeled


_OCR_CONFIG = "--oem 1 --psm 11"  # LSTM only, sparse text — fastest useful mode

def _ocr_text(image_path: str) -> str:
    try:
        img = Image.open(image_path).convert("L")
        return pytesseract.image_to_string(img, config=_OCR_CONFIG)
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

_NOTIFY_HINTS: dict[str, list[str]] = {
    "good": [
        "--hint=string:bgcolor:#1e6b3a",
        "--hint=string:fgcolor:#ffffff",
        "--hint=string:frcolor:#27ae60",
    ],
    "warn": [
        "--hint=string:bgcolor:#a04000",
        "--hint=string:fgcolor:#ffffff",
        "--hint=string:frcolor:#d35400",
    ],
    "lock": [
        "--hint=string:bgcolor:#922b21",
        "--hint=string:fgcolor:#ffffff",
        "--hint=string:frcolor:#c0392b",
    ],
}

def notify(title: str, message: str, hint: str = ""):
    log(f"NOTIFY — sending: title={title!r} message={message!r} hint={hint!r}")
    hint_args = _NOTIFY_HINTS.get(hint, [])
    result = subprocess.run([
        "sudo", "-u", DEV_USER, "/usr/local/bin/focus_notify",
        "-u", "critical", "-t", "4000",
        *hint_args, title, message,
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

def bar_write(intervals_on: int, intervals_off: int, start_time: datetime, stop_time: datetime, violent: bool = False, on_task: bool | None = None):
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
    base = "focus†" if violent else "focus"
    if on_task is True:
        color, label = "#a3be8c", f"{base} 🥹"
    elif on_task is False:
        color, label = "#d08770", f"⚠️ {base}"
    else:
        color, label = "#ebcb8b", base
    text = f"{color}|{label}: {bar} {pct*100:.0f}% on={on_min:.1f}m off={off_min:.1f}m {remaining_min:.0f}m left"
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

def get_idle_seconds() -> float:
    try:
        result = subprocess.run(["xprintidle"], capture_output=True, text=True, timeout=5)
        return int(result.stdout.strip()) / 1000.0
    except Exception:
        return 0.0

def _i3_focus(wid: str) -> bool:
    """Send i3 focus and verify the active window actually became `wid`.

    i3-msg returncode reports command parse success, not effective focus —
    a queued FocusIn from a closing modal (e.g. zenity) can clobber us
    moments later. Verify; retry once if the focus didn't stick.
    """
    try:
        target = int(wid)
    except ValueError:
        return False
    for _ in range(2):
        try:
            result = subprocess.run(
                ["i3-msg", f"[id={wid}] focus"],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode != 0:
                return False
        except FileNotFoundError:
            return False
        except Exception:
            return False
        time.sleep(0.15)
        try:
            active = subprocess.run(
                ["xdotool", "getactivewindow"],
                capture_output=True, text=True, timeout=5,
            ).stdout.strip()
            if active and int(active) == target:
                return True
        except Exception:
            return False
    return False

def _wm_class_of(wid: str) -> str:
    try:
        out = subprocess.run(
            ["xprop", "-id", wid, "WM_CLASS"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        m = re.search(r'"[^"]*",\s*"([^"]*)"', out)
        return m.group(1) if m else ""
    except Exception:
        return ""

def _find_window(title: str, wm_class: str) -> str | None:
    """Find a window by exact title and (if given) exact WM_CLASS, across all i3 workspaces.

    xdotool 3.x cannot combine --name and --class in one search, so we search by
    name and verify class via xprop. --onlyvisible is intentionally omitted: in
    i3, windows on non-current workspaces are unmapped and would be filtered out.
    """
    if not title:
        return None
    try:
        result = subprocess.run(
            ["xdotool", "search", "--name", f"^{re.escape(title)}$"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return None
        for wid in result.stdout.strip().split():
            if not wm_class or _wm_class_of(wid) == wm_class:
                return wid
        return None
    except Exception:
        return None

def focus_known_on_task_window() -> bool:
    recent = load_recent_on_task()
    if not recent:
        log("IDLE — no recent on-task windows to switch to")
        return False
    candidates = recent[:RECENT_REFOCUS_CANDIDATES]
    visible: list[tuple[dict, str]] = []
    for entry in candidates:
        wid = _find_window(entry.get("title", ""), entry.get("wm_class", ""))
        if wid:
            visible.append((entry, wid))
    if not visible:
        log(f"IDLE — no visible window among top {RECENT_REFOCUS_CANDIDATES} recent on-task entries")
        return False
    best_entry, best_wid = max(visible, key=lambda v: v[0].get("score", 0.0))
    title = best_entry.get("title", "")
    wm_class = best_entry.get("wm_class", "")
    score = best_entry.get("score", 0.0)
    via = "i3" if _i3_focus(best_wid) else None
    if via is None:
        try:
            subprocess.run(
                ["xdotool", "windowactivate", "--sync", best_wid],
                capture_output=True, timeout=5, check=False,
            )
            via = "xdotool"
        except Exception as e:
            log(f"IDLE — error activating {title!r} class={wm_class!r}: {e}")
            return False
    log(f"IDLE — focused on-task window via {via}: {title!r} class={wm_class!r} score={score:.4f} (wid={best_wid})")
    return True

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
    result = subprocess.run(["sudo", "/usr/local/bin/focus_sudo_unlock_backdoor"], capture_output=True, text=True)
    if result.returncode == 0:
        log("SUDO — backdoor unlock succeeded")
        notify("Focus Guard — sudo restored", "Open a new terminal for sudo to take effect.", hint="good")
    else:
        log(f"SUDO — backdoor unlock FAILED (exit {result.returncode}): {result.stderr.strip()!r}")

# --- main ---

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
    parser.add_argument(
        "--classifier",
        choices=["minilm", "nomic", "clip"],
        default="minilm",
        help="Text classifier to use (default: minilm). 'clip' requires fastembed + CLIP models.",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help=f"Collect up to {BENCHMARK_MAX} screenshots+OCR into {BENCHMARK_DIR} for offline evaluation.",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        metavar="MIN",
        help="Delay in minutes before enforcement begins (model loads immediately; locking starts after delay).",
    )
    args = parser.parse_args()

    raw = args.stop_time or os.environ.get("FOCUS_STOP_TIME")
    violent = args.violent

    global ALLOWANCE_MAX, CLASSIFIER
    CLASSIFIER = args.classifier or os.environ.get("FOCUS_CLASSIFIER", "minilm")
    if CLASSIFIER not in ("minilm", "nomic", "clip"):
        log(f"FOCUS_CLASSIFIER invalid: {CLASSIFIER!r}, using minilm")
        CLASSIFIER = "minilm"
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
    print(f"Labels:  {LABELS_FILE}", flush=True)
    print(f"  On-task ({len(ON_TASK_LABELS)}):", flush=True)
    for _lbl in ON_TASK_LABELS:
        print(f"    + {_lbl}", flush=True)
    print(f"  Off-task ({len(OFF_TASK_LABELS)}):", flush=True)
    for _lbl in OFF_TASK_LABELS:
        print(f"    - {_lbl}", flush=True)
    print(flush=True)

    print(f"Loading classifier: {CLASSIFIER}...", flush=True)
    try:
        model = load_model()
        warmup_embed = model.embed if CLASSIFIER != "clip" else model[0].embed
        warmup_embed(["warmup"])
    except Exception as e:
        log(f"CLASSIFIER LOAD ERROR ({CLASSIFIER}) — {e}")
        traceback.print_exc()
        notify(
            f"Focus Guard — {CLASSIFIER} failed to load",
            str(e),
            hint="lock",
        )
        sys.exit(1)
    print(f"{CLASSIFIER} loaded.", flush=True)

    use_system_time = os.environ.get("FOCUS_USE_SYSTEM_TIME", "").lower() in ("1", "true", "yes")

    stop_round = 0
    if use_system_time:
        print(f"Stop mode:    system clock (forced via FOCUS_USE_SYSTEM_TIME)", flush=True)
    else:
        stop_round = round_for_time(stop_time)
        print(f"Stop round:   {stop_round} (drand quicknet, hardcoded constants)", flush=True)

    delay_sec = args.delay * 60.0

    notify("Focus Guard", f"Session started — ends at {stop_time.strftime('%H:%M:%S')}" + (f" (enforcement in {args.delay:g}m)" if delay_sec > 0 else ""), hint="good")

    print(f"Stop time:    {stop_time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    print(f"Current time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    remaining = (stop_time - datetime.now()).total_seconds()
    print(f"Remaining:    {remaining:.0f}s ({remaining/60:.1f}m)", flush=True)
    print(f"Backdoor:     touch {BACKDOOR_FILE}", flush=True)
    print(f"Check interval: {CHECK_INTERVAL}s {CLASSIFIER}+tesseract", flush=True)
    print(f"Off-task threshold: {off_task_threshold_min:g}m before {'kill' if violent else 'refocus (lock if no on-task window)'}", flush=True)
    if ROLLING_ALLOWANCE:
        print(f"Allowances:   {ALLOWANCE_MAX} max, earn +1 per {ALLOWANCE_EARN_MINUTES}m on-task", flush=True)
    if CAPTURE_DIR:
        print(f"Captures:     saving to {CAPTURE_DIR}", flush=True)
    if delay_sec > 0:
        print(f"Start delay:  {args.delay:g}m", flush=True)
    print(flush=True)

    if delay_sec > 0:
        def _fmt_left(sec: float) -> str:
            return f"{sec:.0f}s" if sec < 60 else _format_duration(sec)

        _fixed = [10, 60, 120, 180, 300, 600, 900, 1800, 2700, 3600]
        _hourly = [n * 3600 for n in range(2, int(delay_sec // 3600) + 1)]
        _pending = sorted({t for t in _fixed + _hourly if t < delay_sec}, reverse=True)

        notify("Focus Guard", f"Enforcement begins in {_fmt_left(delay_sec)}.", hint="warn")
        log(f"START DELAY — {delay_sec:.0f}s total, {len(_pending)} reminder(s) queued")

        deadline = time.time() + delay_sec
        while True:
            left = deadline - time.time()
            if left <= 0:
                break
            while _pending and left <= _pending[0]:
                t = _pending.pop(0)
                notify("Focus Guard", f"Enforcement in {_fmt_left(t)}.", hint="warn")
                log(f"START DELAY — notified at {t:.0f}s threshold")
            try:
                with open(BAR_FILE, "w") as f:
                    f.write(f"#ebcb8b|focus: starting in {left:.0f}s")
            except OSError:
                pass
            time.sleep(min(5.0, max(0.1, left)))

        log("START DELAY — done, enforcement begins now")
        notify("Focus Guard", "Enforcement starting now.", hint="warn")

    lock_project()
    sudo_locked = False
    if not use_system_time:
        sudo_locked = lock_sudo(stop_round, int(stop_time.timestamp()), QUICKNET_PUBKEY)
        if not sudo_locked:
            # Encryption failed (node missing, tlock lib broken, etc.) — degrade to
            # system-time mode so the session still runs.
            log("DRAND — encryption setup failed, falling back to system-time mode")
            notify("Focus Guard", "tlock unavailable — using system clock for this session", hint="warn")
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
    clip_failure_count = 0                # consecutive inference errors; resets on success
    window_samples: list[tuple[str, str]] = []  # (title, wm_class) pairs sampled between checks
    last_snooze_time: float | None = None  # wall-clock time snooze was last activated
    snooze_tokens: int = 0                # 0 or 1 — earned by on-task time, capped at 1
    on_task_sec_for_snooze: float = 0.0  # accumulates during on-task checks toward next earn
    last_idle_notify_time: float | None = None
    exit_reason = "unknown"
    bench_enabled = args.benchmark or os.environ.get("FOCUS_BENCHMARK", "").lower() in ("1", "true", "yes")
    bench_count = 0
    bench_seen: dict[str, float] = {}  # title -> last capture time
    if bench_enabled:
        os.makedirs(BENCHMARK_DIR, exist_ok=True)
        log(f"BENCHMARK — enabled, saving up to {BENCHMARK_MAX} captures to {BENCHMARK_DIR}")

    def _signal_handler(signum, frame):
        sig_name = signal.Signals(signum).name
        log(f"SIGNAL — received {sig_name} ({signum}), exiting cleanly")
        notify("Focus Guard — stopped", f"Received {sig_name} — session ended early", hint="lock")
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
                    notify("Focus Guard", "Time's up!", hint="good")
                    exit_reason = "timer_elapsed"
                    break
            elif now - last_drand_check >= DRAND_CHECK_INTERVAL:
                last_drand_check = now
                log(f"DRAND — checking round {stop_round}...")
                if round_published(stop_round):
                    log(f"DRAND — round {stop_round} published, session over")
                    notify("Focus Guard", "Time's up!", hint="good")
                    exit_reason = "drand_elapsed"
                    break
                else:
                    remaining = max(0, stop_time.timestamp() - time.time())
                    log(f"DRAND — round not yet published, {remaining:.0f}s remaining")

            _in_snooze = last_snooze_time is not None and now < last_snooze_time + SNOOZE_DURATION_SEC

            if _in_snooze and now - last_clip_check >= CHECK_INTERVAL:
                _snooze_rem = last_snooze_time + SNOOZE_DURATION_SEC - now
                log(f"SNOOZE — {_snooze_rem:.0f}s remaining, skipping inference")
                try:
                    with open(BAR_FILE, "w") as f:
                        f.write(f"#ebcb8b|focus: snooze {_snooze_rem:.0f}s")
                except OSError:
                    pass
                last_clip_check = now

            if not _in_snooze and now - last_clip_check >= CHECK_INTERVAL:
                if last_snooze_time is not None and now < last_snooze_time + SNOOZE_DURATION_SEC + CHECK_INTERVAL:
                    log("SNOOZE — ended, resuming normal checks")
                idle_sec = get_idle_seconds()
                if idle_sec >= IDLE_THRESHOLD_SEC:
                    if last_idle_notify_time is None or now - last_idle_notify_time >= IDLE_NOTIFY_COOLDOWN_SEC:
                        idle_min = idle_sec / 60
                        log(f"IDLE — {idle_sec:.0f}s of inactivity, sending encouragement")
                        notify("Focus Guard — Keep going!", f"Inactive for {idle_min:.1f}m — time to focus!", hint="good")
                        focus_known_on_task_window()
                        last_idle_notify_time = now
                    else:
                        cooldown_left = IDLE_NOTIFY_COOLDOWN_SEC - (now - last_idle_notify_time)
                        log(f"IDLE — {idle_sec:.0f}s idle, notify cooldown {cooldown_left:.0f}s remaining")
                    last_clip_check = now
                else:
                    if last_idle_notify_time is not None:
                        log("IDLE — activity resumed after idle period")
                        last_idle_notify_time = None
                    check_count += 1
                    log(f"{CLASSIFIER.upper()} — check #{check_count} starting screenshot...")
                    path = None
                    try:
                        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
                            path = f.name
                        os.unlink(path)  # let scrot create it fresh (won't overwrite existing file)
                        take_screenshot(path)
                        window_pid = get_active_window_pid() if violent else None
                        if window_samples:
                            _counts: dict[tuple[str, str], int] = {}
                            for _s in window_samples:
                                _counts[_s] = _counts.get(_s, 0) + 1
                            _dominant = max(_counts, key=lambda k: _counts[k])
                            win_title, win_class = _dominant
                            log(f"WINDOW — {win_title!r} class={win_class!r} (dominant: {_counts[_dominant]}/{len(window_samples)} samples)  pid={window_pid}")
                            window_samples.clear()
                        else:
                            win_title = get_active_window_title()
                            win_class = get_active_window_class()
                            log(f"WINDOW — {win_title!r} class={win_class!r} (no samples, live read)  pid={window_pid}")
                        win_context = " | ".join(p for p in [win_class, win_title] if p) or "empty screen"

                        if bench_enabled and bench_count < BENCHMARK_MAX:
                            _now_b = time.time()
                            _last_b = bench_seen.get(win_title, 0)
                            if _now_b - _last_b >= BENCHMARK_COOLDOWN_SEC:
                                bench_count += 1
                                bench_seen[win_title] = _now_b
                                _ts_b = time.strftime("%Y%m%d_%H%M%S")
                                _safe = re.sub(r'[^a-zA-Z0-9_-]', '_', win_title)[:50]
                                _stem = f"{bench_count:04d}_{_ts_b}_{_safe}"
                                shutil.copy2(path, os.path.join(BENCHMARK_DIR, _stem + ".png"))
                                open(os.path.join(BENCHMARK_DIR, _stem + ".txt"), "w").write(f"context: {win_context}\n\n{_ocr_text(path)}")
                                log(f"BENCHMARK — {bench_count}/{BENCHMARK_MAX} saved: {_stem}")
                            else:
                                _remaining = BENCHMARK_COOLDOWN_SEC - (_now_b - _last_b)
                                log(f"BENCHMARK — skipping {win_title!r}, cooldown {_remaining:.0f}s remaining")

                        # Green-light: recent on-task (title+class) skips inference entirely
                        recent = load_recent_on_task()
                        if win_title and any(
                            e.get("title") == win_title and e.get("wm_class", "") == win_class
                            for e in recent
                        ):
                            log(f"RECENT ON-TASK — green-lit {win_title!r} class={win_class!r}, skipping inference")
                            on_task, margin, labeled = True, 1.0, [("recent on-task window", 1.0)]
                        else:
                            ocr = _ocr_text(path)
                            log(f"OCR — {len(ocr)} chars: {ocr[:120]!r}")
                            log(f"{CLASSIFIER.upper()} — running inference...")
                            log(f"WINDOW — context={win_context!r}")
                            on_task, margin, labeled = check_on_task(model, path, window_title=win_context)

                        if on_task:
                            record_on_task(win_title, win_class, margin)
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
                                    notify("Focus Guard", f"Nice focus! You've earned a {snooze_min}-minute snooze.", hint="good")
                        else:
                            consecutive_on_task = 0
                            intervals_off += 1
                            if off_streak_start is None:
                                off_streak_start = time.time()
                            elapsed_so_far = time.time() - off_streak_start
                            action = "kill" if violent else "refocus"
                            notify("Focus Guard", f"⚠️ Off-task: {win_title!r} — {elapsed_so_far:.0f}s/{off_task_threshold_sec:.0f}s ({action})", hint="warn")

                        allowance_str = f"  allowances={allowances}/{ALLOWANCE_MAX}" if ROLLING_ALLOWANCE else ""
                        status = "ON TASK ✓" if on_task else "OFF TASK ✗"
                        log(f"{CLASSIFIER.upper()} — {status}  margin={margin:+.4f}  checks={check_count}  on={intervals_on}  off={intervals_off}{allowance_str}")
                        log(f"{CLASSIFIER.upper()} — scores:")
                        for label, score in sorted(labeled, key=lambda x: -x[1]):
                            if label in ON_TASK_LABELS:
                                tag = "(ON) "
                            elif label in OFF_TASK_LABELS:
                                tag = "(OFF)"
                            else:
                                tag = "     "
                            log(f"         {tag} {score:.4f}  {label}")

                        bar_write(intervals_on, intervals_off, start_time, stop_time, violent, on_task=on_task)

                        if not on_task:
                            elapsed_off = time.time() - off_streak_start
                            if elapsed_off >= off_task_threshold_sec:
                                acted = False
                                if LEARNING_MODE and win_title and margin < CONFIDENT_OFF_TASK_MARGIN:
                                    log(f"ZENITY — skipping (margin={margin:+.4f} < {CONFIDENT_OFF_TASK_MARGIN:+.4f}, confident off-task)")
                                elif LEARNING_MODE and win_title:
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
                                        record_on_task(win_title, win_class, 1.0)
                                        log(f"LEARNED — {win_title!r} class={win_class!r} added to recent on-task list")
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
                                        notify("Focus Guard", f"Snoozed — checks resume at {resume_at}. Earn {SNOOZE_EARN_SEC/60:.0f}m on-task for next snooze.", hint="good")
                                        acted = True
                                    else:
                                        log("ZENITY — confirmed off-task (or timed out), locking/killing")
                                        # Let X11 process the post-zenity FocusIn (restoring focus to
                                        # the off-task window) before we try to refocus, so our
                                        # i3-msg focus isn't clobbered by a delayed event.
                                        time.sleep(0.3)

                                if not acted:
                                    if violent and window_pid:
                                        notify("Focus Guard", f"⚠️ Off-task {elapsed_off:.0f}s — killing window (PID {window_pid}) in 4s...", hint="lock")
                                        time.sleep(4)
                                        kill_window(window_pid)
                                    else:
                                        refocused = focus_known_on_task_window()
                                        if refocused:
                                            notify("Focus Guard", f"⚠️ Off-task {elapsed_off:.0f}s — refocused to on-task window", hint="warn")
                                        else:
                                            notify("Focus Guard", f"⚠️ Off-task {elapsed_off:.0f}s — no on-task window found, locking in 4s...", hint="lock")
                                            lock_screen()
                                    consecutive_on_task = 0
                            else:
                                log(f"OFF-TASK — {elapsed_off:.0f}s/{off_task_threshold_sec:.0f}s grace period, holding")

                        clip_failure_count = 0
                    except Exception as e:
                        clip_failure_count += 1
                        log(f"{CLASSIFIER.upper()} ERROR — {e} (consecutive: {clip_failure_count})")
                        traceback.print_exc()
                        notify(
                            "Focus Guard — inference error",
                            f"MiniLM inference failed ({clip_failure_count}x): {e}.",
                            hint="lock",
                        )
                        if clip_failure_count >= 3:
                            log(f"{CLASSIFIER.upper()} — 3 consecutive failures, exiting so service can restart")
                            notify(
                                "Focus Guard — stopping",
                                "MiniLM failed 3x in a row. Check data/models/all-MiniLM-L6-v2-onnx/ and restart focus_guard.service.",
                                hint="lock",
                            )
                            exit_reason = "inference_failures"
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
                        window_samples.append((_t, get_active_window_class()))
                time.sleep(0.5)
    except SystemExit:
        raise
    except Exception as e:
        exit_reason = f"exception: {e}"
        log(f"FATAL — unhandled exception in main loop: {e}")
        traceback.print_exc()
        notify("Focus Guard — crashed", f"Unexpected error: {e}", hint="lock")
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
