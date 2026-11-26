#!/usr/bin/env bash
# ============================================================
# TeraBox Downloader Bot — cron watchdog (fallback)
#
# Use this ONLY if you cannot use the systemd service
# (deploy/install-service.sh is preferred — it restarts in ~5s
# and also starts on boot).
#
# Install (once):
#   crontab -e
#   add this line (adjust path if different):
#   * * * * * /root/NTM/TeraBox-Downloader-Bot/deploy/watchdog.sh
#
# It checks every minute: if the bot process is not running,
# it starts it again with nohup. If the systemd unit is
# installed, the watchdog does nothing (systemd owns the bot).
# ============================================================
set -u

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR" || exit 0

# systemd service owns the bot -> nothing to do
if [ -f "/etc/systemd/system/terabox-bot.service" ]; then
    exit 0
fi

# already running?
if pgrep -f "python.*main\.py" >/dev/null 2>&1; then
    exit 0
fi

PY="$REPO_DIR/venv/bin/python"
if [ ! -x "$PY" ]; then
    PY="$(command -v python3 || command -v python || true)"
fi
if [ -z "$PY" ] || [ ! -x "$PY" ]; then
    echo "$(date '+%F %T') watchdog: no python interpreter found" >> "$REPO_DIR/watchdog.log"
    exit 1
fi

nohup "$PY" -u main.py >> "$REPO_DIR/bot.log" 2>&1 &
echo "$(date '+%F %T') watchdog: bot was down, restarted (pid $!)" >> "$REPO_DIR/watchdog.log"
