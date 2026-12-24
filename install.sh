#!/bin/bash
# Installs or updates Channel Monitor on Ubuntu/Debian. Run as root: bash install.sh
set -euo pipefail
cd "$(dirname "$0")"
APP=/opt/channel-monitor
ENV=/etc/channel-monitor.env
DATA=/var/lib/channel-monitor

[ "$(id -u)" = 0 ] || { echo "Please run: sudo bash install.sh"; exit 1; }
command -v python3 >/dev/null || { apt-get update -qq; apt-get install -y -qq python3 ca-certificates; }

if [ ! -s "$ENV" ] && [ -s .env ]; then
  install -m 600 .env "$ENV"   # keys prepared on the Mac
  NEW=1
elif [ ! -s "$ENV" ]; then
  echo "Paste the bot token from @BotFather and press Enter (it stays invisible):"
  read -rs TOKEN; echo
  read -rp "Your Telegram ID from @userinfobot (only digits): " ADMIN
  TOKEN="$(printf %s "$TOKEN" | tr -d '[:space:]')"; ADMIN="$(printf %s "$ADMIN" | tr -d '[:space:]')"
  [[ "$TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo "This does not look like a bot token. Run the installer again."; exit 1; }
  [[ "$ADMIN" =~ ^[0-9]+$ ]] || { echo "The ID must be only digits. Run the installer again."; exit 1; }
  (umask 077; printf 'BOT_TOKEN=%s\nADMIN_ID=%s\nCHECK_MINUTES=1\n' "$TOKEN" "$ADMIN" > "$ENV")
  NEW=1
fi

echo "Checking..."
if ! (set -a; . "$ENV"; set +a; python3 bot.py --check); then
  [ -n "${NEW:-}" ] && rm -f "$ENV"
  echo "Not installed. Fix the line marked FAIL, then run the installer again."
  exit 1
fi

id channel-monitor >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin channel-monitor
systemctl stop channel-monitor 2>/dev/null || true
install -d "$APP"
install -m 644 bot.py texts.py finder.py words.py "$APP/"
install -d -m 700 -o channel-monitor -g channel-monitor "$DATA"
if [ -s monitor.db ] && [ ! -e "$DATA/monitor.db" ]; then
  # Take over the lists made during the test on the Mac.
  python3 -c "import sqlite3,sys; sqlite3.connect('monitor.db').execute('VACUUM INTO ?', (sys.argv[1],))" "$DATA/monitor.db"
  chown channel-monitor:channel-monitor "$DATA/monitor.db"; chmod 600 "$DATA/monitor.db"
  echo "Your lists from the Mac were copied."
fi
rm -f .env   # the keys now live only in $ENV
cat > /etc/systemd/system/channel-monitor.service <<EOF
[Unit]
Description=Telegram Channel Monitor
After=network-online.target
Wants=network-online.target

[Service]
EnvironmentFile=$ENV
Environment=DB_PATH=$DATA/monitor.db PYTHONUNBUFFERED=1
ExecStart=/usr/bin/python3 $APP/bot.py
User=channel-monitor
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
StateDirectory=channel-monitor
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable -q channel-monitor
systemctl restart channel-monitor
sleep 4
if systemctl is-active -q channel-monitor; then
  echo
  echo "DONE. The bot is running and starts by itself after a restart."
  echo "Open your bot in Telegram and press Start."
else
  journalctl -u channel-monitor -n 20 --no-pager
  echo "The bot did not start. Send a screenshot of the lines above."
  exit 1
fi
