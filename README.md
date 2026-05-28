# focus_guard

Opinionated personal-use focus-enforcement tooling for Linux (X11 + systemd).
Distro-agnostic, but the installer is only regularly tested on apt-based systems.

A background service takes a screenshot every 15 seconds, runs it through a
local CLIP model, and locks your screen when the model decides you're off-task.
Session length is committed at start time; the service exits when a public
[drand](https://drand.love/) beacon round publishes — a tamper-evident clock
you can't fast-forward by editing your system time.

---

## Requirements

- Linux with X11 and systemd
- Distro-agnostic; the installer checks for `scrot`, `notify-send`, `zenity`,
  `node`, `npm`, `python3`, `xhost`, `loginctl`, `systemctl`, `curl`, `chown`,
  `useradd`, `visudo` and prints a per-distro install hint if anything is
  missing (it never invokes a package manager itself).
- Python 3.8+ with the `venv` module
- Node.js 16+
- ~700 MB free disk (Python venv + ONNX CLIP models + Node deps)
- Internet on first install for the model download. After install, the tool
  runs offline if you start sessions with `--system-time`. The drand-mode
  deadline check and the online unlock page need internet.

## Install

```bash
curl -sSL https://github.com/morganrivers/focus_guard/releases/latest/download/install.sh | sudo -E bash
```

This will:
1. Create the `focusguard` system user (no login shell).
2. Install the project into `~/.local/share/focus_guard/` and create a Python venv.
3. Download the CLIP ONNX models (`Qdrant/clip-ViT-B-32-text` + `-vision`) into the project dir.
4. Vendor `tlock-js` + `node_modules` into `/usr/local/lib/focus_guard/`.
5. Install root-owned helper scripts to `/usr/local/bin/focus_*` and a sudoers rule at `/etc/sudoers.d/focusguard`.
6. Render and enable `/etc/systemd/system/focus_guard.service`.
7. Run an offline crypto self-test (drand fixture tlock encrypt/decrypt round-trip) — install fails if this fails.
8. Add a `focus_guard` wrapper to `~/.local/bin/`.

Optional environment overrides:

- `FOCUS_DIR=...` — install into a non-default location.
- `FOCUS_UNLOCK_URL_BASE=...` — point the QR/unlock flow at your own copy of `unlock.html` instead of the project default.

## Usage

```bash
focus_guard --timer 2h
focus_guard --time 17:30
focus_guard --timer 90 minutes
focus_guard --timer 25 minutes --system-time           # offline-friendly
focus_guard --timer 2h --off-task-minutes 0.5          # lock after 30s off-task
focus_guard --timer 2h --off-task-minutes 0            # lock on first off-task check
```

`--off-task-minutes` (default `1.0`) sets how long you can be continuously
off-task before the screen locks (or the window is killed in `--violent` mode).
Brief glances under the threshold are tolerated — useful so a momentary task
switch (~10s) doesn't immediately lock the screen. The threshold is also
settable via `FOCUS_OFF_TASK_MINUTES` in the env file.

The launcher writes the deadline to `$FOCUS_DIR/focus_guard.env` and restarts
`focus_guard.service` via sudo. The session ends when the configured drand
round publishes (or, in `--system-time` mode, when the local clock crosses the
deadline).

## Backdoor (intentional)

While focus_guard is in early development, an explicit escape hatch is provided:

```bash
touch /tmp/focus_guard_stop
```

This immediately ends the active session. It's intentional — the system isn't
yet stable enough to remove it. Once you trust the tool, you can disable the
backdoor by deleting the corresponding check from `$FOCUS_DIR/focus_guard.py`
(grep for `/tmp/focus_guard_stop`). The change applies on the next service
restart, so do it between sessions.

## Customizing labels

Edit `$FOCUS_DIR/focus_labels.txt`. The format has two sections,
`[on_task]` and `[off_task]`, with one phrase per line; `#` starts a
comment. Labels are natural-language image captions, so CLIP performs best
with descriptive phrases rather than single words. A check passes if the
highest-scoring on-task label beats the highest-scoring off-task label. The
launcher prints the file path on every start, and labels are re-parsed at
session start — edits take effect on the next session. They cannot be
edited mid-session because the project tree is chowned to `focusguard`
while the service is running.

## Optional: sudo-revocation feature

`focus_sudo_lock` removes you from the `sudo` group at session start and
time-locks recovery against the drand beacon. The sudo group is restored when
the configured round publishes (or, offline, when you scan the QR code with
your phone, decrypt the passcode, and type it back in).

## Hosting your own unlock page

The default `https://morganrivers.nfshost.com/unlock.html` works but is owned
by the project author. To remove that dependency, copy `unlock.html` from the
repo to any web server and pass `FOCUS_UNLOCK_URL_BASE=https://your.host/unlock.html`
when running the installer.

## Uninstall

```bash
curl -sSL https://github.com/morganrivers/focus_guard/releases/latest/download/install.sh | sudo bash -s uninstall
```

The uninstaller removes the systemd unit, helper scripts, sudoers files,
session state, the system user, and the `.xprofile` line. It prompts before
deleting `$FOCUS_DIR` (which contains the venv and the cached ONNX models).

## Design

See [DESIGN.md](DESIGN.md) for the full architecture write-up: CLIP labeling,
chown locking, the systemd/sudoers split, the drand round mechanism, and the
`tlock`-encrypted offline-unlock flow.

## License

MIT — see [LICENSE](LICENSE).
