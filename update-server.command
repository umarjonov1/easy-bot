#!/bin/bash
# Sends the newest bot code from this Mac to the server. The data and keys on the server stay as they are.
SERVER="clone@192.168.151.164"
cd "$(dirname "$0")" || exit 1
SOCK="/tmp/easybot-ssh-$$"
finish() { ssh -S "$SOCK" -O exit "$SERVER" >/dev/null 2>&1; echo; read -rp "Press Enter to close"; exit "$1"; }
fail() { echo; echo "STOPPED: $1"; finish 1; }
for f in bot.py texts.py finder.py words.py install.sh lists-update.py; do [ -s "$f" ] || fail "the file $f is missing in this folder."; done

echo "1/3  Connecting to the server. Type the SERVER password (it stays invisible) and press Enter."
ssh -M -S "$SOCK" -o ControlPersist=600 -fN "$SERVER" || fail "no connection to the server. Nothing was changed."
ssh -S "$SOCK" "$SERVER" 'test -e /opt/channel-monitor/bot.py' || fail "the bot was not found on the server. Nothing was changed."

echo "2/3  Copying the new version..."
set -o pipefail
COPYFILE_DISABLE=1 tar -czf - bot.py texts.py finder.py words.py install.sh lists-update.py | ssh -S "$SOCK" "$SERVER" \
  'umask 077; mkdir -p ~/easy-bot/update && tar -xzf - -C ~/easy-bot/update --no-same-owner --warning=no-unknown-keyword' \
  || fail "the copying did not finish. The bot on the server still works as before."

echo "3/3  Installing. If asked for a password, type the SERVER password again."
ssh -t -S "$SOCK" "$SERVER" 'cd ~/easy-bot/update && sudo bash -c "
  rm -rf /opt/channel-monitor-old; cp -a /opt/channel-monitor /opt/channel-monitor-old
  if bash install.sh; then
    set -a; . /etc/channel-monitor.env; set +a; install -m 644 lists-update.py /opt/channel-monitor/; cd /opt/channel-monitor
    echo; runuser -u channel-monitor -- python3 -B lists-update.py /var/lib/channel-monitor/monitor.db \
      || echo THE KEYWORD LIST WAS NOT CHANGED. Send a screenshot of this window.
    exit 0
  fi
  echo; echo Returning to the previous version...
  cp -a /opt/channel-monitor-old/. /opt/channel-monitor/; systemctl restart channel-monitor; exit 1"' \
  || fail "the update did not finish. Send a screenshot of this window."
echo
echo "UPDATE DONE. You can close everything."
finish 0
