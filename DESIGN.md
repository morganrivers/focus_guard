# focus_guard — design notes

## Overview

focus_guard runs as a background system service under a dedicated `focusguard`
system user. Every 15 seconds it takes a screenshot, runs it through a local
CLIP model, and decides whether the screen looks like on-task work. If not, it
sends a desktop notification and locks the screen via `loginctl lock-session`.

A session ends when a pre-determined deadline arrives. By default that
deadline is encoded as a [drand](https://drand.love/) quicknet round number;
the service polls the drand HTTP API every 30 seconds and exits cleanly when
that round publishes. drand is a public, distributed randomness beacon — it
cannot be advanced by editing your local clock or by killing the network.

The premise: make distraction sufficiently annoying that staying on task is
the path of least resistance, and put the off-switch out of your reach for the
length of a session you committed to in advance.

## Components

### CLIP-based focus detection (`focus_guard.py`)

Each tick, focus_guard takes a screenshot with `scrot -u` (active window only)
and embeds it with the ONNX CLIP vision model
(`Qdrant/clip-ViT-B-32-vision`, via [fastembed](https://github.com/qdrant/fastembed)).
It also runs `pytesseract` OCR on the screenshot, concatenates the active
window title with the OCR words, and embeds that text with the matching ONNX
text model (`Qdrant/clip-ViT-B-32-text`). The image and text embeddings are
averaged and re-normalized; cosine similarity against pre-embedded on-task and
off-task label sets decides the verdict.

Why fastembed (ONNX) instead of `sentence-transformers` (PyTorch):
- ~340 MB of model weights vs ~600 MB + ~1 GB of torch. Total venv stays under 1 GB.
- No CUDA assumptions. Same code path on CPU-only laptops.
- Same CLIP-ViT-B/32 weights as the original; embeddings are
  cross-compatible with the sentence-transformers version.

Labels are defined at the top of `focus_guard.py`. They're read at session
start, so they cannot be edited mid-session (the project tree is owned by
`focusguard` while the service is running — see "File locking").

### Token-bucket allowances (zenity prompt)

When CLIP says off-task and the active window title is one focus_guard
hasn't seen before, focus_guard pops a `zenity` "is this on-task?" dialog
(via `sudo -u $FOCUS_USER /usr/local/bin/focus_zenity` so it appears on the
desktop user's display). A "yes" answer:
- Adds the title to `known_titles.json` so future ticks with the same title
  short-circuit CLIP entirely.
- Costs one allowance from a token bucket (default: 3 max, +1 every 10
  on-task minutes).

This stops the prompt from becoming a free veto on the off-task verdict
while still letting you reclassify legitimate work that happens to look
distracting (e.g., reading an arxiv paper in a browser tab that also has
Twitter pinned).

### Screen locking via `loginctl`

When a tick is off-task, focus_guard:
1. Sends a critical desktop notification: "Get back to work — locking in 4s..."
2. Sleeps 4 seconds so you can see the warning.
3. Calls `sudo loginctl lock-session <id>` against the desktop user's session.

`loginctl lock-session` was chosen over `i3lock` / `slock` because it locks
the *session owner's* session, meaning recovery is the user's normal screen
unlock — not the `focusguard` user's password (which they don't know).

`--violent` mode replaces the lock with `kill -9` against the active window's
PID. Any session over 10 minutes (violent or not) requires an explicit
"understood N minutes" typed confirmation, so a mistyped duration can't strand
the user; in `--violent` mode the prompt prints a more prominent banner
warning that off-task windows are killed and unsaved work in them is lost.

### drand time-lock stop signal

The session deadline is committed to a specific drand quicknet round at
session start (round number = `floor((deadline - genesis) / period) + 1`).
The service polls `https://api.drand.sh/<chain-hash>/public/<round>` every
30 seconds; when it returns 200, the round has been published and the
session ends.

drand quicknet publishes a new round every 3 seconds. The chain parameters
(`genesis_time`, `period`, `public_key`, chain hash) are hardcoded at the
top of `focus_guard.py` so session *start* doesn't need network — only the
periodic deadline check does. If the network is down at deadline, the
service keeps polling until reconnected; the session does not end early.

### File locking via `chown`

When a session starts, `focus_guard.py` calls `sudo /usr/local/bin/focus_lock`,
which `chown -R`s `$FOCUS_DIR` to `focusguard:focusguard`. While a session
runs, the desktop user can't edit `focus_guard.py`, the labels, the launcher,
or any helper script. When the session exits (drand round, system clock,
backdoor file, or crash), the matching `focus_unlock` reverses the chown.

The `focusguard` user is also a member of the desktop user's group, and
`$FOCUS_DIR` is mode 770, so `focusguard` can always read its own files
regardless of which user owns them.

### `focusguard` system user + sudoers

The service runs as `focusguard`, a system user with no home directory and
`/usr/sbin/nologin` as its shell. The desktop user can't `kill` it without
sudo, can't `systemctl stop focus_guard.service` without sudo, and can't
edit its working files mid-session. Enforcement happens at the OS level,
not just inside the script.

`focusguard`'s sudo privileges are pinned in `/etc/sudoers.d/focusguard`:

- `loginctl lock-session *` (root) — to lock the desktop session.
- `/usr/local/bin/focus_lock`, `focus_unlock`, `focus_kill_window` (root) — chown + kill.
- `/usr/local/bin/focus_sudo_lock`, `focus_sudo_unlock`, `focus_sudo_unlock_backdoor` (root) — for the optional sudo-revocation feature.
- `/usr/local/bin/focus_notify`, `focus_zenity` (as `$FOCUS_USER`) — to send notifications and prompts through the desktop user's D-Bus session.

Each helper is a fixed-path wrapper, so the sudoers rule never has to
whitelist arguments — `focusguard` can't, e.g., redirect `chown` at an
arbitrary directory.

### Optional sudo-revocation (`focus_sudo_lock` / `focus_sudo_unlock_offline`)

If the user opts in (`focus_sudo_lock <round> <ts> <pubkey>` is wired into
`focus_guard.py` automatically when not in `--system-time` mode), the
session-start path:

1. Removes the desktop user from the `sudo` group.
2. Drops a sudoers fragment at `/etc/sudoers.d/${FOCUS_USER}_focus` allowing
   only `focus_sudo_unlock` and `focus_sudo_unlock_offline`.
3. Generates a random 8-hex-char passcode, writes it root-only at
   `/var/lib/focus_guard/session/passcode`, and stores a tlock ciphertext
   (encrypted to the stop round) at `.../ct`.

At deadline, `focus_sudo_unlock` checks the drand API; if the round has
published it removes the lock files and re-adds the user to `sudo`.

#### Offline unlock procedure (QR + browser-side decrypt)

When the machine has no internet at deadline, `focus_sudo_unlock_offline`
falls back to a phone-as-internet recovery flow. The dev box stays offline;
only the phone needs network. Step by step:

1. On the locked machine, the user runs `focus_show_unlock_qr` (no sudo
   required — the script reads only the round number and ciphertext, both
   of which are public). It renders a terminal QR encoding the URL
   `${FOCUS_UNLOCK_URL_BASE}?r=<round>&ct=<hex_ciphertext>`. The default
   base URL is `https://morganrivers.nfshost.com/unlock.html`; the
   installer accepts `FOCUS_UNLOCK_URL_BASE=...` so users can host their
   own copy and remove the dependency on the project author's host.
2. The user scans the QR with their phone. `unlock.html` is a static
   single-page module: it parses `r` and `ct` from the query string, polls
   `https://api.drand.sh/<chain-hash>/public/<round>` until that round
   publishes (retrying every 3 s up to 120 attempts), then runs
   `tlock-js`'s `decryptOnG2` in the browser to decrypt the ciphertext
   using the published beacon signature. The recovered plaintext (an
   8-hex-char passcode) is rendered on the phone screen.
3. The user types the passcode back into the terminal on the locked
   machine. `focus_sudo_unlock_offline` constant-time compares the typed
   string against the copy stored at `/var/lib/focus_guard/session/passcode`
   (mode 600, root-owned). On a match it removes the session sudoers
   fragment and re-adds the user to the `sudo` group.

Two properties of this flow are worth being explicit about:

- **No secrets ever transit the network.** The QR contains only the round
  number and the tlock ciphertext, both of which are public. The passcode
  exists in two places — encrypted inside the ciphertext (decryptable only
  after the round publishes) and plaintext on the locked machine (root-
  readable only). The phone derives the passcode locally from the public
  beacon; the dev box never sees the phone.
- **The phone can't unlock early.** `unlock.html` blocks on
  `api.drand.sh/.../public/<round>` returning 200, which it will not
  before the deadline because drand's threshold-BLS signing is distributed
  across operators the user does not control. Editing the system clock,
  blocking DNS, or running `unlock.html` on a faster computer doesn't
  help — the round has to actually publish.

The crypto pipeline (`tlock-js` for encrypt/decrypt, the drand chain
pubkey, and the matching beacon round) is self-tested at install time
against a checked-in past-round fixture
(`tests/fixtures/quicknet_round_TEST.json`). The install refuses to
complete if the round-trip fails — so if the install succeeded, the
offline recovery path provably works on this machine.

### Backdoor (`/tmp/focus_guard_stop`)

The service polls `/tmp/focus_guard_stop` on every loop iteration (~0.5 s
granularity) and exits cleanly if the file exists. The file is unlinked
on exit. This is documented and intentional: the system is not yet stable
enough to remove. To disable for a specific session, delete the
`os.path.exists(BACKDOOR_FILE)` check in `focus_guard.py` between sessions.

## File layout

After install:

```
$FOCUS_DIR/                        ~/.local/share/focus_guard/  (default)
├── focus_guard.py                 the service entry point
├── focus_guard_launcher.py        ~/.local/bin/focus_guard wraps this
├── focus_guard.service            systemd unit (rendered template)
├── focus_lock, focus_unlock, ...  helper scripts (also installed to /usr/local/bin/)
├── tlock_encrypt.js               Node helper for tlock encryption
├── unlock.html                    phone-side beacon fetch + decrypt page
├── requirements.txt, package.json
├── .venv/                         Python venv (fastembed, Pillow, requests, ...)
├── node_modules/                  tlock-js + deps
├── models/                        ONNX CLIP weights (cached by fastembed)
└── tests/                         crypto self-test + drand fixture

/etc/focus_guard.conf              FOCUS_USER, FOCUS_DIR, FOCUS_UNLOCK_URL_BASE
/etc/systemd/system/focus_guard.service
/etc/sudoers.d/focusguard
/usr/local/bin/focus_*             root-owned helpers (mirrors of $FOCUS_DIR/focus_*)
/usr/local/lib/focus_guard/        vendored tlock_encrypt.js + node_modules (root-owned)
/var/lib/focus_guard/session/      passcode (mode 600), ct, round (during sessions)
/etc/focus_guard_stop_round
/etc/focus_guard_stop_ts
/etc/focus_guard_pubkey
~/.xprofile                        appended: xhost +si:localuser:focusguard
```

## Templating

The repo files are templates. The single source of truth at runtime is
`/etc/focus_guard.conf`, written by `install.sh`. Bash and Python helpers
source it at the top of every invocation; the systemd unit is rendered once
at install time via `sed`. This keeps the repo clean of any specific user's
identity (`grep dmrivers focus_guard/` should be empty) and makes the same
codebase work for any single-user X11 + systemd machine.

