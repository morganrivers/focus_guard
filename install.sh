#!/usr/bin/env bash
# focus_guard installer.
# Works two ways:
#   1. Remote: curl -sSL https://github.com/morganrivers/focus_guard/releases/latest/download/install.sh | sudo -E bash
#   2. Local:  sudo bash install.sh   (from inside the cloned repo)
# Uninstall:   sudo bash install.sh uninstall
set -euo pipefail

# Re-exec under sudo if not already root, preserving env (FOCUS_DIR, etc.).
if [ "$(id -u)" -ne 0 ]; then
    exec sudo -E "$0" "$@"
fi

# ── 0. uninstall mode ────────────────────────────────────────────────────────
if [ "${1:-}" = "uninstall" ]; then
    FOCUS_USER="${SUDO_USER:?must run via sudo so SUDO_USER is set}"
    FOCUS_USER_HOME="$(getent passwd "$FOCUS_USER" | cut -d: -f6)"
    FOCUS_DIR="${FOCUS_DIR:-$FOCUS_USER_HOME/.local/share/focus_guard}"

    if systemctl is-active --quiet focus_guard.service 2>/dev/null; then
        echo "Stop the active focus session before uninstalling." >&2
        exit 1
    fi

    systemctl disable focus_guard.service 2>/dev/null || true
    rm -f /etc/systemd/system/focus_guard.service
    systemctl daemon-reload 2>/dev/null || true

    rm -f /usr/local/bin/focus_lock /usr/local/bin/focus_unlock \
          /usr/local/bin/focus_notify /usr/local/bin/focus_zenity \
          /usr/local/bin/focus_kill_window /usr/local/bin/focus_session_init \
          /usr/local/bin/focus_show_unlock_qr /usr/local/bin/focus_sudo_lock \
          /usr/local/bin/focus_sudo_unlock /usr/local/bin/focus_sudo_unlock_backdoor \
          /usr/local/bin/focus_sudo_unlock_offline

    rm -f /etc/sudoers.d/focusguard "/etc/sudoers.d/${FOCUS_USER}_focus"
    rm -rf /usr/local/lib/focus_guard /var/lib/focus_guard
    rm -f /etc/focus_guard.conf
    rm -f /etc/focus_guard_stop_round /etc/focus_guard_stop_ts /etc/focus_guard_pubkey

    userdel focusguard 2>/dev/null || true

    XPROFILE="$FOCUS_USER_HOME/.xprofile"
    if [ -f "$XPROFILE" ]; then
        sed -i '/added by focus_guard/d' "$XPROFILE"
    fi

    rm -f "$FOCUS_USER_HOME/.local/bin/focus_guard"

    if [ -d "$FOCUS_DIR" ]; then
        echo ""
        echo "$FOCUS_DIR contains the venv and bundled models."
        read -r -p "Delete it? [y/N] " ans < /dev/tty || ans="n"
        if [ "${ans:-n}" = "y" ] || [ "${ans:-n}" = "Y" ]; then
            rm -rf "$FOCUS_DIR"
            echo "Removed $FOCUS_DIR"
        else
            echo "Keeping $FOCUS_DIR"
        fi
    fi

    echo "Uninstalled."
    exit 0
fi

# ── 1. resolve who and where ─────────────────────────────────────────────────
FOCUS_USER="${SUDO_USER:?must run via sudo so SUDO_USER is set}"
FOCUS_USER_HOME="$(getent passwd "$FOCUS_USER" | cut -d: -f6)"
FOCUS_UID="$(id -u "$FOCUS_USER")"
FOCUS_DIR="${FOCUS_DIR:-$FOCUS_USER_HOME/.local/share/focus_guard}"
FOCUS_UNLOCK_URL_BASE="${FOCUS_UNLOCK_URL_BASE:-https://morganrivers.nfshost.com/unlock.html}"
FOCUS_VENV="$FOCUS_DIR/.venv"
FOCUS_BIN="$FOCUS_USER_HOME/.local/bin"

# Don't trample an active session.
if systemctl is-active --quiet focus_guard.service 2>/dev/null; then
    echo "Focus session active. Stop it before reinstalling." >&2
    exit 1
fi

# Detect remote-vs-local mode.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-}")" 2>/dev/null && pwd)" || true
if [ -n "${SCRIPT_DIR:-}" ] && [ -f "$SCRIPT_DIR/focus_guard.py" ]; then
    SOURCE_DIR="$SCRIPT_DIR"
else
    SOURCE_DIR="$(mktemp -d)"
    echo "Downloading release tarball..."
    curl -sSL "https://github.com/morganrivers/focus_guard/releases/latest/download/focus_guard.tar.gz" \
        | tar -xz -C "$SOURCE_DIR" --strip-components=1
fi

echo "Installing focus_guard for user '$FOCUS_USER' to $FOCUS_DIR"

# ── 2. system-package PATH check (no apt-get) ────────────────────────────────
REQUIRED_BINS=(scrot notify-send zenity node npm python3 xhost loginctl systemctl curl chown useradd visudo xprintidle)
MISSING=()
for b in "${REQUIRED_BINS[@]}"; do
    command -v "$b" >/dev/null 2>&1 || MISSING+=("$b")
done
if ! python3 -c 'import venv' 2>/dev/null; then
    MISSING+=("python3-venv")
fi
if [ "${#MISSING[@]}" -gt 0 ]; then
    echo "Missing required tools: ${MISSING[*]}" >&2
    echo "" >&2
    echo "Install them and re-run. On Debian/Ubuntu:" >&2
    echo "  sudo apt-get install -y scrot libnotify-bin zenity nodejs npm python3-pip python3-venv x11-xserver-utils curl xprintidle" >&2
    echo "" >&2
    echo "On Fedora:" >&2
    echo "  sudo dnf install -y scrot libnotify zenity nodejs npm python3-pip python3-virtualenv xorg-x11-server-utils curl" >&2
    echo "" >&2
    echo "On Arch:" >&2
    echo "  sudo pacman -S --needed scrot libnotify zenity nodejs npm python-pip xorg-xhost curl" >&2
    exit 1
fi

# ── 3. focusguard system user ────────────────────────────────────────────────
if ! id -u focusguard >/dev/null 2>&1; then
    useradd -r -s /usr/sbin/nologin -M focusguard
else
    echo "focusguard user already exists"
fi
usermod -aG "$FOCUS_USER" focusguard

# ── 4. install_dir + source files + venv as $FOCUS_USER ──────────────────────
sudo -u "$FOCUS_USER" mkdir -p "$FOCUS_DIR" "$FOCUS_BIN"

if [ "$SOURCE_DIR" != "$FOCUS_DIR" ]; then
    SRC_FILES=(
        focus_guard.py focus_guard_launcher.py focus_guard_common.py focus_guard.service
        _minilm_text.py _nomic_text.py
        focus_lock focus_unlock focus_notify focus_zenity focus_kill_window
        focus_session_init focus_show_unlock_qr focus_sudo_lock focus_sudo_unlock
        focus_sudo_unlock_backdoor focus_sudo_unlock_offline
        tlock_encrypt.js unlock.html requirements.txt package.json
        diag_notify.sh README.md DESIGN.md LICENSE
    )
    for f in "${SRC_FILES[@]}"; do
        if [ -e "$SOURCE_DIR/$f" ]; then
            sudo -u "$FOCUS_USER" cp -r "$SOURCE_DIR/$f" "$FOCUS_DIR/$f"
        fi
    done
    if [ -d "$SOURCE_DIR/tests" ]; then
        sudo -u "$FOCUS_USER" rm -rf "$FOCUS_DIR/tests"
        sudo -u "$FOCUS_USER" cp -r "$SOURCE_DIR/tests" "$FOCUS_DIR/tests"
    fi
    if [ -d "$SOURCE_DIR/data" ]; then
        sudo -u "$FOCUS_USER" rm -rf "$FOCUS_DIR/data"
        sudo -u "$FOCUS_USER" cp -r "$SOURCE_DIR/data" "$FOCUS_DIR/data"
    fi
    if [ -e "$SOURCE_DIR/focus_labels.txt" ]; then
        sudo -u "$FOCUS_USER" cp "$SOURCE_DIR/focus_labels.txt" "$FOCUS_DIR/focus_labels.txt"
    fi
    if [ -d "$SOURCE_DIR/focus_labels" ]; then
        sudo -u "$FOCUS_USER" mkdir -p "$FOCUS_DIR/focus_labels"
        sudo -u "$FOCUS_USER" cp -r "$SOURCE_DIR/focus_labels/." "$FOCUS_DIR/focus_labels/"
    fi
fi

# Python venv + deps
if [ ! -x "$FOCUS_VENV/bin/python3" ]; then
    sudo -u "$FOCUS_USER" python3 -m venv "$FOCUS_VENV"
fi
echo "Installing Python dependencies (this can take a minute)..."
sudo -u "$FOCUS_USER" "$FOCUS_VENV/bin/pip" install --quiet --upgrade pip
sudo -u "$FOCUS_USER" "$FOCUS_VENV/bin/pip" install --quiet -r "$FOCUS_DIR/requirements.txt"

# Node deps for tlock_encrypt.js
echo "Installing Node dependencies..."
sudo -u "$FOCUS_USER" bash -c "cd '$FOCUS_DIR' && npm install --silent --no-audit --no-fund"

# ── 5. verify bundled MiniLM ONNX model ──────────────────────────────────────
MINILM_DIR="$FOCUS_DIR/data/models/all-MiniLM-L6-v2-onnx"
if [ ! -f "$MINILM_DIR/model.onnx" ] || [ ! -f "$MINILM_DIR/tokenizer.json" ]; then
    echo "ERROR: MiniLM model files missing at $MINILM_DIR" >&2
    echo "Expected data/models/all-MiniLM-L6-v2-onnx/{model.onnx,tokenizer.json} in the source tree." >&2
    exit 1
fi
NOMIC_DIR="$FOCUS_DIR/data/models/nomic-embed-text-v1-onnx-int8"
if [ ! -f "$NOMIC_DIR/model_quantized.onnx" ] || [ ! -f "$NOMIC_DIR/tokenizer.json" ]; then
    echo "ERROR: Nomic model files missing at $NOMIC_DIR" >&2
    echo "Expected data/models/nomic-embed-text-v1-onnx-int8/{model_quantized.onnx,tokenizer.json} in the source tree." >&2
    exit 1
fi
echo "MiniLM and Nomic models present."
sudo -u "$FOCUS_USER" "$FOCUS_VENV/bin/python" - <<PYEOF
import sys
sys.path.insert(0, "$FOCUS_DIR")
import _minilm_text, _nomic_text
_minilm_text.load().embed(["warmup"])
print("MiniLM smoke test passed.")
_nomic_text.load().embed(["warmup"])
print("Nomic smoke test passed.")
PYEOF

# ── 6. write /etc/focus_guard.conf ───────────────────────────────────────────
cat > /etc/focus_guard.conf <<EOF
FOCUS_USER=$FOCUS_USER
FOCUS_DIR=$FOCUS_DIR
FOCUS_UNLOCK_URL_BASE=$FOCUS_UNLOCK_URL_BASE
FOCUS_VENV=$FOCUS_VENV
EOF
chmod 644 /etc/focus_guard.conf

# ── 7. vendor tlock + session state ──────────────────────────────────────────
mkdir -p /usr/local/lib/focus_guard
cp "$FOCUS_DIR/tlock_encrypt.js" /usr/local/lib/focus_guard/tlock_encrypt.js
chmod 755 /usr/local/lib/focus_guard/tlock_encrypt.js
rm -rf /usr/local/lib/focus_guard/node_modules
cp -r "$FOCUS_DIR/node_modules" /usr/local/lib/focus_guard/node_modules
chown -R root:root /usr/local/lib/focus_guard
chmod 755 /usr/local/lib/focus_guard

mkdir -p /var/lib/focus_guard/session
chown root:root /var/lib/focus_guard/session
chmod 711 /var/lib/focus_guard/session

# ── 8. install /usr/local/bin/focus_* helpers ────────────────────────────────
for s in focus_lock focus_unlock focus_notify focus_zenity focus_kill_window \
         focus_session_init focus_show_unlock_qr focus_sudo_lock focus_sudo_unlock \
         focus_sudo_unlock_backdoor focus_sudo_unlock_offline; do
    install -m 0755 -o root -g root "$FOCUS_DIR/$s" "/usr/local/bin/$s"
done

# ── 9. write sudoers ─────────────────────────────────────────────────────────
cat > /etc/sudoers.d/focusguard <<EOF
Cmnd_Alias FOCUS_ROOT = /usr/bin/loginctl lock-session *, \\
                        /usr/local/bin/focus_lock, \\
                        /usr/local/bin/focus_unlock, \\
                        /usr/local/bin/focus_sudo_lock, \\
                        /usr/local/bin/focus_sudo_unlock, \\
                        /usr/local/bin/focus_sudo_unlock_backdoor, \\
                        /usr/local/bin/focus_kill_window
Cmnd_Alias FOCUS_USER_CMDS = /usr/local/bin/focus_notify, \\
                             /usr/local/bin/focus_zenity
focusguard ALL=(root)         NOPASSWD: FOCUS_ROOT
focusguard ALL=($FOCUS_USER)  NOPASSWD: FOCUS_USER_CMDS
EOF
chmod 440 /etc/sudoers.d/focusguard
visudo -cf /etc/sudoers.d/focusguard

# ── 10. render and install systemd unit ──────────────────────────────────────
sed -e "s|__FOCUS_USER__|$FOCUS_USER|g" \
    -e "s|__FOCUS_USER_HOME__|$FOCUS_USER_HOME|g" \
    -e "s|__FOCUS_UID__|$FOCUS_UID|g" \
    -e "s|__FOCUS_DIR__|$FOCUS_DIR|g" \
    -e "s|__FOCUS_VENV_PYTHON__|$FOCUS_VENV/bin/python3|g" \
    "$FOCUS_DIR/focus_guard.service" \
    > /etc/systemd/system/focus_guard.service
chmod 644 /etc/systemd/system/focus_guard.service
systemctl daemon-reload
systemctl enable focus_guard.service

# ── 11. set ownership/permissions on FOCUS_DIR ───────────────────────────────
chown -R "$FOCUS_USER":"$FOCUS_USER" "$FOCUS_DIR"
chmod -R 750 "$FOCUS_DIR"
chmod 770 "$FOCUS_DIR"
chmod g+r "$FOCUS_USER_HOME/.Xauthority" 2>/dev/null || true

# focusguard (in $FOCUS_USER's group) needs to traverse the path to FOCUS_DIR.
# Add g+x to each parent component up to (not including) $FOCUS_USER_HOME, so
# the systemd service can exec $FOCUS_VENV/bin/python3.
parent="$FOCUS_DIR"
while [ "$parent" != "$FOCUS_USER_HOME" ] && [ "$parent" != "/" ] && [ -n "$parent" ]; do
    parent="$(dirname "$parent")"
    [ "$parent" = "$FOCUS_USER_HOME" ] && break
    chmod g+x "$parent" 2>/dev/null || true
done

# ── 12a. xhost permission (current session) ──────────────────────────────────
sudo -u "$FOCUS_USER" xhost +si:localuser:focusguard 2>/dev/null \
    || echo "Note: xhost call failed (no X server in this context). Will be set at next login via .xprofile."

# ── 12b. persist xhost across logins via ~/.xprofile (idempotent) ────────────
XPROFILE="$FOCUS_USER_HOME/.xprofile"
XHOST_LINE='xhost +si:localuser:focusguard >/dev/null 2>&1  # added by focus_guard'
if [ ! -f "$XPROFILE" ]; then
    sudo -u "$FOCUS_USER" touch "$XPROFILE"
fi
if ! grep -qF 'added by focus_guard' "$XPROFILE"; then
    echo "$XHOST_LINE" | sudo -u "$FOCUS_USER" tee -a "$XPROFILE" >/dev/null
fi

# ── 13. crypto-pipeline self-test (offline-safe) ─────────────────────────────
FIXTURE="$FOCUS_DIR/tests/fixtures/quicknet_round_TEST.json"
SELFTEST="$FOCUS_DIR/tests/crypto_selftest.py"
if [ ! -f "$FIXTURE" ] || [ ! -f "$SELFTEST" ]; then
    echo "Warning: crypto self-test fixture missing — skipping. The sudo-revocation feature may not work." >&2
else
    echo "Running crypto pipeline self-test (offline)..."
    if ! sudo -u "$FOCUS_USER" "$FOCUS_VENV/bin/python3" "$SELFTEST" --fixture "$FIXTURE"; then
        echo "ERROR: crypto self-test failed. The sudo-revocation feature would be broken on this install." >&2
        echo "Fix the underlying issue (likely node_modules / tlock-js) and re-run install.sh." >&2
        exit 1
    fi
    echo "Crypto self-test passed."
fi

# Live pubkey-drift check — non-fatal if offline.
echo "Optional: checking drand quicknet pubkey hasn't drifted..."
CHAIN="52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"
EXPECTED_PUBKEY=$(grep -E '^EXPECTED_PUBKEY' "$SELFTEST" 2>/dev/null | head -1 | sed 's/.*= *"\(.*\)".*/\1/')
LIVE_PUBKEY=$(curl -sS -m 5 "https://api.drand.sh/${CHAIN}/info" 2>/dev/null \
    | python3 -c 'import sys, json; d=json.load(sys.stdin); print(d.get("public_key",""))' 2>/dev/null || true)
if [ -z "$LIVE_PUBKEY" ]; then
    echo "  (no internet — skipping pubkey-drift check; this is fine for offline installs)"
elif [ -n "$EXPECTED_PUBKEY" ] && [ "$LIVE_PUBKEY" != "$EXPECTED_PUBKEY" ]; then
    echo "  WARNING: drand quicknet pubkey may have rotated:" >&2
    echo "    expected (compiled in): $EXPECTED_PUBKEY" >&2
    echo "    live (from drand API):  $LIVE_PUBKEY" >&2
    echo "  Sudo-revocation may not work. File an issue against focus_guard." >&2
else
    echo "  Live pubkey matches compiled value."
fi

# ── 14. post-render templating sanity check ──────────────────────────────────
# Catch unresolved __PLACEHOLDER__ tokens in any rendered file.
LEAKS=$(grep -rlE '__[A-Z_]+__' /usr/local/bin/focus_* /etc/sudoers.d/focusguard \
                                /etc/systemd/system/focus_guard.service \
                                /etc/focus_guard.conf 2>/dev/null || true)
if [ -n "$LEAKS" ]; then
    echo "ERROR: unresolved template placeholder survived in: $LEAKS" >&2
    echo "Templating bug — fix and re-run install.sh." >&2
    exit 1
fi

# ── 15. generate ~/.local/bin/focus_guard wrapper ────────────────────────────
cat > "$FOCUS_BIN/focus_guard" <<EOF
#!/bin/bash
exec "$FOCUS_VENV/bin/python3" "$FOCUS_DIR/focus_guard_launcher.py" "\$@"
EOF
chmod +x "$FOCUS_BIN/focus_guard"
chown "$FOCUS_USER":"$FOCUS_USER" "$FOCUS_BIN/focus_guard"

echo ""
echo "Done."
USER_PATH="$(sudo -u "$FOCUS_USER" bash -lc 'printf %s "$PATH"' 2>/dev/null || echo "")"
_path_ok=false
case ":$USER_PATH:" in
    *":$FOCUS_BIN:"*) _path_ok=true ;;
esac
# Also check profile files — Ubuntu's default .profile adds ~/.local/bin when it exists,
# so bash -lc under sudo often misses it even though it will be on PATH in a real session.
grep -qsE '\.local/bin' \
    "$FOCUS_USER_HOME/.profile" \
    "$FOCUS_USER_HOME/.bash_profile" \
    "$FOCUS_USER_HOME/.bashrc" \
    "$FOCUS_USER_HOME/.zshrc" 2>/dev/null && _path_ok=true
if ! $_path_ok; then
    echo "Note: $FOCUS_BIN is not on $FOCUS_USER's \$PATH. Add it to use the focus_guard command."
fi
echo "Run:"
echo "  focus_guard --timer 1h"
echo "Backdoor (intentional, while system stabilizes):"
echo "  touch /tmp/focus_guard_stop   # exits the active session immediately"
