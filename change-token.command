#!/bin/bash
# Double-click to connect a different bot. Your channels, words and ID stay as they are.
cd "$(dirname "$0")" || exit 1
echo "Paste the new token from @BotFather and press Enter (it stays invisible):"
read -rs TOKEN; echo
TOKEN="$(printf %s "$TOKEN" | tr -d '[:space:]')"
if ! [[ "$TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]{30,}$ ]]; then
  echo "This does not look like a bot token. Nothing was changed. Open this file again to retry."
  exit 1
fi
if grep -qxF "BOT_TOKEN=$TOKEN" .env; then
  echo "This is the same token as before. Copy the token of the NEW bot. Nothing was changed."
  exit 1
fi
umask 077
REST="$(grep -v '^BOT_TOKEN=' .env)"
printf 'BOT_TOKEN=%s\n%s\n' "$TOKEN" "$REST" > .env
echo "Saved. Starting the new bot..."
exec bash ./start.command
