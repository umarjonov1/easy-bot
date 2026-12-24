<p align="center">
  <img src="bot-photo.png" width="140" alt="Bot photo">
</p>

# Channel Monitor

A Telegram bot that watches public channels and tells a team about posts on its topic.
It was made for technical regulation news in Uzbekistan and the EAEU, but the channels and keywords can be anything.

- **Easy:** everything works with buttons, in English, Russian and Uzbek.
- **For a team:** channels, keywords and reports are shared.
- **Simple to run:** Python only, no extra libraries and no paid services.

## What it does

### Reports
- Reads new posts in the team's channels, every 1 to 30 minutes.
- Sends posts that contain enough different keywords (1, 2 or 3). Forms of one word count once.
- Finds Uzbek words in the old and the new Latin spelling: `solish` and `soliş`.
- Keeps posts with too few keywords in **🗂 Reports → 🔹 Posts with fewer keywords**, so nothing is lost.
- **🙋 I'll handle it** shows colleagues who is working on a post.
- Can also send the reports to Telegram groups.

### Search
- Send the bot any word, and it finds posts with it in all channels.
- Finds other versions of the word. For example, `moshina` also finds мошина, mashina, машина, avtomobil and car.
- Several words with a comma: posts with **all** of the words, or with **any** of them.
- **🌐 Search older posts too** uses Telegram's own search in every channel.
- Results can be downloaded for Excel.

### Lists
- Add up to 100 channels or keywords in one message, separated by commas.
- **📦 Ready-made sets** add a group of channels with one tap.
- The bot asks before it removes anything. **🕓 History** shows who changed what, and can bring items back.

### Personal settings
- Pause, quiet hours and language are separate for every person.

## Who can do what

| Action | Team member | Owner |
|---|:---:|:---:|
| Add and remove channels and keywords | ✅ | ✅ |
| Search, reports, history | ✅ | ✅ |
| Approve and remove people | | ✅ |
| Change how often to check and how many keywords are needed | | ✅ |
| Get backups | | ✅ |

New people wait until the owner approves them.

## Install on a server

You need:
- Ubuntu or Debian with `systemd` and Python 3.9 or newer
- a user with `sudo` rights
- a bot token from [@BotFather](https://t.me/BotFather)
- your numeric Telegram ID, for example from [@userinfobot](https://t.me/userinfobot)

```bash
git clone https://github.com/umarjonov1/easy-bot.git
cd easy-bot
sudo bash install.sh
```

The installer asks for the token and your ID, checks the connection and starts the bot.
The bot then starts by itself after a crash or a server restart.
Open the bot in Telegram and press **Start**.

> **One token, one bot.** Two running copies with the same token block each other.

## Update

**From a Mac:** write your server's address in the `SERVER=` line of `update-server.command` and double-click the file.
It sends the code to the server and installs it. If the installation fails, the previous version comes back.
On its first run it also changes the keyword list once, as written in `lists-update.py`.

**On the server**, if you installed with `git clone`:

```bash
cd easy-bot
git pull
sudo bash install.sh
```

Updates do not change the keys, channels, people or reports.

## Settings

The keys are in `/etc/channel-monitor.env` on the server:

| Name | Meaning |
|---|---|
| `BOT_TOKEN` | Token from @BotFather |
| `ADMIN_ID` | Telegram ID of the owner |
| `CHECK_MINUTES` | How often to check, if it was not chosen in the bot |

After changing this file, restart the bot. Everything else is changed in the bot itself.

## Useful commands

| Task | Command |
|---|---|
| Is it running? | `sudo systemctl status channel-monitor --no-pager` |
| Latest messages | `sudo journalctl -u channel-monitor -n 30 --no-pager` |
| Restart | `sudo systemctl restart channel-monitor` |
| Stop | `sudo systemctl stop channel-monitor` |

## Backups

- A full copy of the data is saved every day in `/var/lib/channel-monitor/backups`. The last 7 days are kept.
- Once a week the bot sends a copy to the owner in Telegram.
- The owner can get one at any time: **⚙️ Settings → 💾 Send me a backup now**.

The search archive (`posts.db`) is not in the backup. The bot loads the last 30 days of posts again.

## Files

| File | What it is |
|---|---|
| `bot.py` | The bot: buttons, checking channels, reports |
| `finder.py` | Search: archive, alphabets, word versions |
| `words.py` | Dictionary for the search: English, Russian, Uzbek |
| `texts.py` | All texts of the bot in three languages |
| `install.sh` | Installs or updates the bot on a server |
| `update-server.command` | Sends a new version from a Mac to the server |
| `lists-update.py` | One-time change of the keyword list |
| `change-token.command` | Old helper for running the bot on a Mac, not used on the server |

On the server, the code is in `/opt/channel-monitor` and the data is in `/var/lib/channel-monitor`.

## Limits

- Only **public** channels can be read, and only the text of posts, not text inside pictures or videos.
- The bot does not read messages in groups.
- Up to 150 channels and 300 keywords.
- The search archive keeps posts for 180 days.

## Privacy and security

- Never upload `.env`, database files or backups. `.gitignore` already blocks them.
- Backups contain names and Telegram IDs of the team. Do not forward them.
- If a searched word is not in the dictionary, only that word is sent to the free translator [MyMemory](https://mymemory.translated.net).
- If the token becomes public, send `/revoke` to @BotFather at once and put the new token into the settings file.
