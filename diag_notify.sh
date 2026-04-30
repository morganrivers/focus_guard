#!/usr/bin/env bash
# Diagnostic script for notify-send / dunst visibility issues
export DISPLAY=:0
export DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus

SEP="----------------------------------------"

echo "$SEP"
echo "1. DUNST PROCESS"
pgrep -a dunst

echo "$SEP"
echo "2. DUNST SETTINGS (origin/offset/timeout/layer/follow/fullscreen)"
dunstctl settings 2>&1 | grep -E "origin|offset|timeout|layer|follow|fullscreen|gap|screen|monitor|font|geometry|frame"

echo "$SEP"
echo "3. DUNST RULES"
dunstctl rules 2>&1

echo "$SEP"
echo "4. DUNST IS-PAUSED"
dunstctl is-paused 2>&1

echo "$SEP"
echo "5. THEORY 1 — does notify-logger.sh hang?"
echo "   Sending notification WITH script in place, timing it:"
time timeout 5 notify-send -u critical "DiagTest1" "with script" 2>&1
echo "   exit: $?"
sleep 1
echo "   In history? (should see DiagTest1)"
dunstctl history 2>&1 | grep -A2 '"summary"' | grep -i "diagtest1" || echo "   NOT FOUND in history"

echo "$SEP"
echo "6. THEORY 1 — bypass script, test raw dunst"
echo "   Temporarily disabling script hook..."
cp ~/.config/dunst/dunstrc ~/.config/dunst/dunstrc.diag_backup
sed -i 's|script = .*|# script disabled for test|' ~/.config/dunst/dunstrc
systemctl --user restart dunst 2>/dev/null || pkill dunst; sleep 1; DISPLAY=:0 dunst &>/tmp/dunst_diag.log &
sleep 1
echo "   Sending notification WITHOUT script:"
notify-send -u critical "DiagTest2" "without script - can you see this?"
sleep 3
echo "   Restoring dunstrc..."
cp ~/.config/dunst/dunstrc.diag_backup ~/.config/dunst/dunstrc
pkill dunst; sleep 1; DISPLAY=:0 dunst &>/tmp/dunst_diag.log &
sleep 1
echo "   In history? (should see DiagTest2)"
dunstctl history 2>&1 | grep -A2 '"summary"' | grep -i "diagtest2" || echo "   NOT FOUND"

echo "$SEP"
echo "7. THEORY 3 — check chatmute rule skip_display behaviour"
echo "   Sending LOW urgency (not critical) notification:"
notify-send -u low "DiagTest3" "low urgency - can you see this?"
sleep 2
echo "   Sending NORMAL urgency notification:"
notify-send -u normal "DiagTest4" "normal urgency - can you see this?"
sleep 2

echo "$SEP"
echo "8. THEORY 2 — dunst position"
echo "   Current screen resolution:"
xrandr | grep " connected" | head -3
echo "   Dunst origin/offset from settings:"
dunstctl settings 2>&1 | grep -E "origin|offset|monitor"
echo "   (If empty, dunst uses compiled default: top-right, offset 10x50)"

echo "$SEP"
echo "9. DUNST LOG (last 20 lines)"
cat /tmp/dunst_diag.log 2>/dev/null | tail -20 || echo "(no log)"

echo "$SEP"
echo "Done. Report which DiagTest notifications were VISIBLE on screen."
