#!/usr/bin/env bash
# ============================================================
# TeraBox Downloader Bot — auto-restart installer (systemd)
#
# Usage (on the VPS):
#   cd ~/NTM/TeraBox-Downloader-Bot
#   sudo bash deploy/install-service.sh
#
# What it does:
#   1. Stops any manually started (nohup) bot process for THIS repo
#   2. Creates /etc/systemd/system/terabox-bot.service
#      - Restart=always  -> comes back after crashes, OOM kills, reboots
#      - RestartSec=5    -> back online in ~5 seconds
#      - StartLimitIntervalSec=0 -> never gives up retrying
#      - stdout/stderr appended to bot.log (so /logs keeps working)
#   3. Enables the service on boot and starts it now
# ============================================================
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE_NAME="terabox-bot"
UNIT_PATH="/etc/systemd/system/${SERVICE_NAME}.service"

if [ "$(id -u)" -ne 0 ]; then
    echo "ERROR: run with sudo:  sudo bash deploy/install-service.sh"
    exit 1
fi

# ---- pick the user that should run the bot (owner of the repo) ----
RUN_USER="$(stat -c '%U' "$REPO_DIR" 2>/dev/null || true)"
if [ -z "$RUN_USER" ] || [ "$RUN_USER" = "UNKNOWN" ]; then
    RUN_USER="${SUDO_USER:-$(id -un)}"
fi

# ---- pick the python interpreter (venv preferred) ----
PY="$REPO_DIR/venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="$(command -v python3 || command -v python || true)"
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
    echo "ERROR: no python interpreter found (expected $REPO_DIR/venv/bin/python or python3)"
    exit 1
fi

echo "Repo:     $REPO_DIR"
echo "User:     $RUN_USER"
echo "Python:   $PY"
echo

# ---- stop any manually started bot for THIS repo only ----
for pid in $(pgrep -f "python.*main\.py" 2>/dev/null || true); do
    pid_cwd="$(readlink "/proc/$pid/cwd" 2>/dev/null || true)"
    if [ "$pid_cwd" = "$REPO_DIR" ]; then
        echo "Stopping existing bot process (pid $pid)..."
        kill "$pid" 2>/dev/null || true
    fi
done
sleep 2

# ---- write the systemd unit ----
echo "Writing $UNIT_PATH ..."
cat > "$UNIT_PATH" <<EOF
[Unit]
Description=TeraBox Downloader Bot
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$REPO_DIR
ExecStart=$PY -u main.py
Restart=always
RestartSec=5
KillSignal=SIGTERM
TimeoutStopSec=30
Environment=PYTHONUNBUFFERED=1
StandardOutput=append:$REPO_DIR/bot.log
StandardError=append:$REPO_DIR/bot.log

[Install]
WantedBy=multi-user.target
EOF

# systemd < 240 does not support StandardOutput=append:
SYSTEMD_MAJOR="$(systemctl --version 2>/dev/null | head -n1 | awk '{print $2}' || echo 0)"
if [ "${SYSTEMD_MAJOR:-0}" -lt 240 ] 2>/dev/null; then
    echo "systemd < 240 detected — logs go to journal instead of bot.log"
    sed -i "s|^StandardOutput=append:.*|StandardOutput=journal|" "$UNIT_PATH"
    sed -i "s|^StandardError=append:.*|StandardError=journal|" "$UNIT_PATH"
fi

touch "$REPO_DIR/bot.log"
chown "$RUN_USER" "$REPO_DIR/bot.log" 2>/dev/null || true

systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null 2>&1 || true
systemctl reset-failed "$SERVICE_NAME" >/dev/null 2>&1 || true
systemctl restart "$SERVICE_NAME"

sleep 4
if systemctl is-active --quiet "$SERVICE_NAME"; then
    echo
    echo "✅ Bot installed as a systemd service and is RUNNING."
    echo "   It will auto-restart on crash / OOM / reboot (5s delay)."
    echo
    echo "Useful commands:"
    echo "  systemctl status terabox-bot      # current state"
    echo "  systemctl restart terabox-bot     # manual restart"
    echo "  systemctl stop terabox-bot        # stop"
    echo "  journalctl -u terabox-bot -n 50   # service logs (if journal mode)"
    echo "  tail -f $REPO_DIR/bot.log         # bot log"
else
    echo
    echo "❌ Service failed to start — last lines:"
    journalctl -u "$SERVICE_NAME" -n 30 --no-pager 2>/dev/null || true
    echo
    echo "Check the log: tail -n 50 $REPO_DIR/bot.log"
    exit 1
fi
