# focus_guard

A productivity enforcement tool that uses local computer vision to detect whether you are on task, locks your screen when you drift, and uses a cryptographic time-lock beacon to prevent you from ending the session early.

---

## Overview

focus_guard runs as a background system service under a dedicated `focusguard` user. It periodically takes a screenshot and uses a local CLIP model to classify whether you are working on your designated task. If you are not, it sends a desktop notification and locks your screen. The session can only end when a pre-determined deadline arrives, verified by the [drand](https://drand.love/) distributed randomness beacon — a public, tamper-evident clock that cannot be faked.

The core idea: make distraction sufficiently annoying that staying on task becomes the path of least resistance.

---

## Components

### CLIP-based focus detection (`focus_guard.py`)

Every 15 seconds, the service takes a screenshot using `scrot` and runs it through `clip-ViT-B-32` (a local, offline vision-language model). CLIP scores the screenshot against a set of candidate text labels — one group describing on-task states, another describing off-task states. If the best off-task label scores higher than the best on-task label, the session is flagged.

CLIP was chosen because:
- It runs entirely locally with no API calls or network dependency
- It loads in seconds and runs in under 1 second per check
- It uses only ~400MB RAM
- It handles rich natural language descriptions as labels, meaning you can describe your task in plain English

The on-task and off-task labels are defined at the top of `focus_guard.py` and should be updated to match your actual task before starting a session.

### Screen locking

When an off-task check is detected, focus_guard:
1. Sends a critical desktop notification: "Get back to work — locking in 4s..."
2. Waits 4 seconds (so you can see the warning)
3. Calls `loginctl lock-session 2` to lock dmrivers' session

`loginctl lock-session` was chosen over tools like `i3lock` or `slock` because it locks the *session owner's* session (dmrivers), meaning you unlock it with your own password — not the `focusguard` user's password (which you don't know).

### drand time-lock stop signal

The session stop time is set when you launch focus_guard. The service calculates the corresponding round number on the [drand quicknet](https://drand.love/) mainnet beacon (which publishes a new random value every 3 seconds). It then polls that round endpoint every 30 seconds. When the beacon publishes that round — i.e., when your deadline arrives — the service exits cleanly.

This means:
- You cannot fake the stop time (the beacon is distributed across the League of Entropy)
- If you are offline, the session continues until you reconnect and the beacon is reachable
- Past rounds are always available, so if you set a deadline in the past it resolves immediately

The beacon is purely used as a tamper-evident clock. No encryption or decryption is involved.

### Backdoor

While the drand beacon provides the intended stop mechanism, a backdoor exists for safety during testing:

```bash
touch /tmp/focus_stop
```

The service checks for this file on every loop iteration and exits cleanly if it exists. The file is deleted automatically on exit.

The backdoor is intentional and documented. The roadmap includes removing it once the system has been validated in production, at which point the only stop mechanism will be the drand beacon.

### File locking via chown

When the service starts, it calls `focus_lock` (a root-owned wrapper script) to `chown -R` the entire `~/Code/focus_guard` directory to the `focusguard` user. This means:
- You cannot edit `focus_guard.py` to change the labels or disable checks mid-session
- You cannot edit the install script to weaken the setup mid-session

When the service exits (via beacon, backdoor, or crash), it calls `focus_unlock` to return ownership to dmrivers. The files are freely editable between sessions.

The `focusguard` user is in the `dmrivers` group, so it can always read the files regardless of which user owns them (directory permissions are set to 750).

### focusguard system user

The service runs as `focusguard`, a system user with no home directory and no login shell (`/usr/sbin/nologin`). This means:
- Your normal `dmrivers` account cannot `kill` the process without `sudo`
- You cannot `systemctl stop focus_guard.service` without `sudo`
- The session is enforced at the OS level, not just by the script

The `focusguard` user has a minimal set of `sudo` privileges defined in `/etc/sudoers.d/focusguard`:
- `loginctl lock-session 2` — to lock dmrivers' screen
- `/usr/local/bin/focus_lock` — to lock project files on session start
- `/usr/local/bin/focus_unlock` — to unlock project files on session end
- `notify-send` as dmrivers — to send desktop notifications through dmrivers' D-Bus session

### i3 status bar integration

focus_guard writes session statistics to `/tmp/i3_focus` after every CLIP check:

```
focus: 12.5m on / 2.5m off
```

This file is read by `~/.config/i3/brightness_json_wrapper.sh`, which injects it as a JSON block into the i3bar output stream. It appears in green (`#a3be8c`, matching `color_good` in the i3status config) while the session is active, and disappears automatically when the session ends (the file is deleted in the `finally` block).

The minutes are calculated from the count of 15-second CLIP intervals classified as on-task or off-task respectively, giving you a live view of focus quality across the session.

---

## Installation

```bash
sudo bash ~/Code/focus_guard/install_focus_guard.sh
```

The install script is idempotent — safe to re-run at any time. It:
- Creates the `focusguard` system user
- Copies the CLIP model into `~/Code/focus_guard/models/` if not already there
- Sets file permissions (dmrivers-owned between sessions)
- Creates `/usr/local/bin/focus_lock` and `/usr/local/bin/focus_unlock`
- Writes `/etc/sudoers.d/focusguard`
- Writes and enables `/etc/systemd/system/focus_guard.service`

---

## Usage

```bash
focus_guard --timer 2h
focus_guard --timer 90 minutes
focus_guard --time 17:30
```

The `focus_guard` launcher (`~/.local/bin/focus_guard`) parses the deadline, writes it to `/tmp/focus_guard.env` for the service to read, starts `focus_guard.service` via sudo, and launches `/usr/local/bin/timer` in the background to show a countdown in the terminal and i3bar.

---

## Customising the task labels

Edit `~/Code/focus_guard/focus_guard.py` (only possible between sessions):

```python
ON_TASK_LABELS = [
    "Google Slides presentation open in a browser with slide thumbnails",
    "editing slides about forecasting, statistical methods or machine learning",
    "presentation slides showing charts, bullet points and research results",
]
OFF_TASK_LABELS = [
    "browsing social media, news or entertainment",
    "watching video or entertainment",
    "reading or writing emails or messages",
    "idle screen or desktop",
    "chat application or messaging",
]
```

Labels should be written as natural image captions. CLIP performs best with descriptive phrases rather than single words. The on-task check passes if the highest-scoring on-task label beats the highest-scoring off-task label.

---

## Roadmap

- Remove the backdoor file mechanism once reliability is confirmed
- Lock `/etc/systemd/system/focus_guard.service` against editing without sudo (currently root-owned, so already protected)
- Optionally: remove dmrivers from sudoers during a session by encrypting the sudoers file with tlock, making even sudo unavailable until the beacon fires
