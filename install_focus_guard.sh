#!/usr/bin/env bash
set -e

PROJ=/home/dmrivers/Code/focus_guard
MODEL_SRC=/home/dmrivers/.cache/huggingface/hub/models--sentence-transformers--clip-ViT-B-32
TLOCK_LIB=/usr/local/lib/focus_guard
SESSION_DIR=/var/lib/focus_guard/session
UNLOCK_URL_BASE="https://morganrivers.nfshost.com/unlock.html"

useradd -r -s /usr/sbin/nologin -M focusguard 2>/dev/null || echo "focusguard user already exists"

# Node.js for tlock_encrypt.js. Best-effort — apt may be unavailable on dev machines.
if ! command -v node >/dev/null 2>&1; then
    apt-get install -y nodejs 2>/dev/null || echo "Warning: nodejs install failed — focus_session_init will fail until node is on PATH."
fi

# Vendor tlock_encrypt.js + its node_modules into a system path so root-owned
# scripts don't have to read from /home/dmrivers (which gets chowned during sessions).
mkdir -p "$TLOCK_LIB"
if [ -f "$PROJ/tlock_encrypt.js" ]; then
    cp "$PROJ/tlock_encrypt.js" "$TLOCK_LIB/tlock_encrypt.js"
    chmod 755 "$TLOCK_LIB/tlock_encrypt.js"
fi
if [ -d "$PROJ/node_modules" ]; then
    rm -rf "$TLOCK_LIB/node_modules"
    cp -r "$PROJ/node_modules" "$TLOCK_LIB/node_modules"
fi
chown -R root:root "$TLOCK_LIB"
chmod 755 "$TLOCK_LIB"

# Session state lives outside /etc — passcode is mode 600, ct/round mode 644.
mkdir -p "$SESSION_DIR"
chown root:root "$SESSION_DIR"
chmod 711 "$SESSION_DIR"  # any user can stat children, only root lists

if [ -d "$MODEL_SRC" ] && [ ! -d "$PROJ/models/hub/models--sentence-transformers--clip-ViT-B-32" ]; then
    echo "Copying CLIP model into project..."
    mkdir -p "$PROJ/models/hub"
    cp -r "$MODEL_SRC" "$PROJ/models/hub/"
fi

# Files stay owned by dmrivers between sessions — focusguard reads via group membership
# lock_project()/unlock_project() in focus_guard.py toggle ownership at runtime
chown -R dmrivers:dmrivers "$PROJ"
chmod -R 750 "$PROJ"
chmod 770 "$PROJ"  # dmrivers can ls; focusguard can enter

usermod -aG dmrivers focusguard
chmod g+r /home/dmrivers/.Xauthority

xhost +si:localuser:focusguard

# Wrappers around chown (sudoers can't reliably whitelist args with colons,
# so the path is fixed inside the script) and around notify-send (sudo strips
# the env vars notify-send needs to reach dmrivers' D-Bus session).
install -m 0755 -o root -g root "$PROJ/focus_lock"          /usr/local/bin/focus_lock
install -m 0755 -o root -g root "$PROJ/focus_unlock"        /usr/local/bin/focus_unlock
install -m 0755 -o root -g root "$PROJ/focus_notify"        /usr/local/bin/focus_notify
install -m 0755 -o root -g root "$PROJ/focus_zenity"        /usr/local/bin/focus_zenity

install -m 0755 -o root -g root "$PROJ/focus_sudo_lock"     /usr/local/bin/focus_sudo_lock
install -m 0755 -o root -g root "$PROJ/focus_session_init"  /usr/local/bin/focus_session_init

# Offline-friendly QR display. Runnable by any user (no sudo): the inputs are
# the drand round number and a tlock ciphertext, neither of which are secrets.
# Use this when the dev machine has no internet — your phone fetches the beacon
# and decrypts the ciphertext to show the passcode.
install -m 0755 -o root -g root "$PROJ/focus_show_unlock_qr" /usr/local/bin/focus_show_unlock_qr

install -m 0755 -o root -g root "$PROJ/focus_sudo_unlock"          /usr/local/bin/focus_sudo_unlock
install -m 0755 -o root -g root "$PROJ/focus_sudo_unlock_backdoor" /usr/local/bin/focus_sudo_unlock_backdoor
install -m 0755 -o root -g root "$PROJ/focus_sudo_unlock_offline"  /usr/local/bin/focus_sudo_unlock_offline

python3 -m pip install py_ecc --quiet 2>/dev/null && echo "py_ecc installed." || echo "Warning: py_ecc install failed — BLS verification on piped JSON unavailable."
apt-get install -y qrencode 2>/dev/null || echo "Warning: qrencode install failed — QR display will fall back to plain URL."

install -m 0755 -o root -g root "$PROJ/focus_kill_window" /usr/local/bin/focus_kill_window

cat > /etc/sudoers.d/focusguard << 'EOF'
Cmnd_Alias FOCUS_ROOT = /usr/bin/loginctl lock-session *, \
                        /usr/local/bin/focus_lock, \
                        /usr/local/bin/focus_unlock, \
                        /usr/local/bin/focus_sudo_lock, \
                        /usr/local/bin/focus_sudo_unlock, \
                        /usr/local/bin/focus_sudo_unlock_backdoor, \
                        /usr/local/bin/focus_kill_window
Cmnd_Alias FOCUS_USER = /usr/local/bin/focus_notify, \
                        /usr/local/bin/focus_zenity
focusguard ALL=(root)     NOPASSWD: FOCUS_ROOT
focusguard ALL=(dmrivers) NOPASSWD: FOCUS_USER
EOF
chmod 440 /etc/sudoers.d/focusguard
visudo -cf /etc/sudoers.d/focusguard

ln -sf "$PROJ/focus_guard.service" /etc/systemd/system/focus_guard.service

systemctl daemon-reload
systemctl enable focus_guard.service

echo ""
echo "Done. Start with: focus_guard --timer 1h"
echo "Backdoor:         touch /tmp/focus_guard_stop"
