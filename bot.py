#!/usr/bin/env python3
"""Channel Monitor: watches public Telegram channels for keywords and reports matching posts to a team.

The channels, keywords and reports are common for everyone. Pause, quiet hours and language are personal.

Needs only Python 3.9+ (no extra libraries). Settings come from environment variables:
  BOT_TOKEN      token from @BotFather
  ADMIN_ID       your numeric Telegram ID (the owner)
  DB_PATH        database file            (default: monitor.db)
  CHECK_MINUTES  how often to check       (default: 1)
"""
import csv
import functools
import html
import http.client
import io
import json
import logging
import os
import re
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

import finder
from texts import LANGS, button_key, tr

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0") or 0)
DB_PATH = os.environ.get("DB_PATH", "monitor.db")
CHECK_MINUTES = max(1, int(os.environ.get("CHECK_MINUTES", "1") or 1))
API_BASE = os.environ.get("API_BASE", "https://api.telegram.org")
TME_BASE = os.environ.get("TME_BASE", "https://t.me")
CHANNEL_PAUSE = float(os.environ.get("CHANNEL_PAUSE", "1"))
TZ = timezone(timedelta(hours=5))  # Tashkent

# Starting lists for the owner, taken from the first channel_monitor.py. Change them later in the bot.
START_CHANNELS = ["durov", "telegram", "personal_blog_of_mine"]
START_KEYWORDS = ["customs", "таможня", "tariff"]

# Ready-made sets: one tap adds all channels of a set. The names of the sets are in texts.py.
SETS = {
    "uz": ["uzstandardchannel", "uzakkreditatsiya", "uznim", "raqobatgovuz", "aslbelgisi", "customschannel", "miit_uz",
           "uzpharmcontrol", "uzchamber", "lexuzofficial", "huquqiyaxborot", "shmirziyoyev", "press_secretary_uz",
           "senatuz", "qonunchilikpalatasi"],
    "ea": ["eecommission", "rosstandart", "gosstandartby", "fsagovru", "rct_consulting"],
    "nw": ["normauz", "uzbnorma", "spotuz", "gazetauz", "gazetauz_ozb", "kunuzofficial", "daryo", "podrobno", "uza_uz", "qalampir"],
    "cu": ["customs_rf", "proved_is_here", "centrved", "ovedinfo", "freeved", "zloytam", "autodeklarant", "rastamojka_uz"],
}

TEAM = 0  # owner of the common lists in the database
MAX_CHANNELS, MAX_WORDS, MAX_PAGES, MAX_TRIES, MAX_ITEMS = 150, 300, 10, 20, 100
log = logging.getLogger("monitor")
backup_retry = 0  # time of the next try to send the weekly backup
archive = None  # archive of all posts for the search, see finder.py
TR_BASE = os.environ.get("TR_BASE", "https://api.mymemory.translated.net")  # free translator, no key
BACKFILL_DAYS = 30
ME = ""  # the bot's username, filled at start

# Try IPv4 first: on networks with broken IPv6 every connection would otherwise hang.
_lookup = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: sorted(_lookup(*a, **k), key=lambda x: x[0] != socket.AF_INET)

SSL = ssl.create_default_context()
if not SSL.cert_store_stats()["x509_ca"] and os.path.exists("/etc/ssl/cert.pem"):
    SSL.load_verify_locations("/etc/ssl/cert.pem")  # Python from python.org on a Mac has no certificates of its own


# ---------------------------------------------------------------- Telegram API

class ApiError(Exception):
    def __init__(self, code, text):
        super().__init__(f"{code}: {text}")
        self.code, self.text = code, text


def why(e):
    """Short reason of a network failure. Never contains the URL, because the URL holds the token."""
    reason = getattr(e, "reason", e)
    return type(reason).__name__ if isinstance(reason, BaseException) else str(reason)[:60]


def _post(method, body, content_type, timeout, tries=4):
    req = urllib.request.Request(f"{API_BASE}/bot{TOKEN}/{method}", data=body,
                                 headers={"Content-Type": content_type})
    for attempt in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=SSL) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            try:
                data = json.load(e)
            except ValueError:
                data = {}
            wait = data.get("parameters", {}).get("retry_after")
            if e.code == 429 and wait and wait <= 60 and attempt < tries - 1:
                time.sleep(wait + 1)
                continue
            raise ApiError(e.code, data.get("description", "error")) from None
        except (OSError, ValueError, http.client.HTTPException) as e:
            # After a timeout the message may already be delivered: do not send it twice.
            maybe_sent = isinstance(e, TimeoutError) and method.startswith("send")
            if attempt < tries - 1 and not maybe_sent:
                time.sleep(1 + attempt * 2)
                continue
            raise ApiError(0, f"network problem ({why(e)})") from None


def api(method, timeout=12, **params):
    return _post(method, json.dumps(params).encode(), "application/json", timeout)


def send(chat_id, text, **extra):
    return api("sendMessage", chat_id=chat_id, text=text[:4096], parse_mode="HTML",
               link_preview_options={"is_disabled": True}, **extra)


def try_send(chat_id, text, **extra):
    try:
        return send(chat_id, text, **extra)
    except ApiError as e:
        log.warning("could not message %s: %s", chat_id, e)


def send_file(chat_id, name, data, caption, kind="text/csv"):
    b = uuid.uuid4().hex
    parts = []
    for k, v in (("chat_id", str(chat_id)), ("caption", caption)):
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="document"; filename="{name}"\r\n'
                 f"Content-Type: {kind}\r\n\r\n".encode() + data + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    return _post("sendDocument", b"".join(parts), f"multipart/form-data; boundary={b}", 60)


# ---------------------------------------------------------------- database

class DB:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        is_new = not self.con.execute("SELECT 1 FROM sqlite_master WHERE name='users'").fetchone()
        self.con.executescript("""
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, name TEXT, username TEXT, status TEXT,
            lang TEXT DEFAULT 'en', lang_set INTEGER DEFAULT 0, state TEXT);
        CREATE TABLE IF NOT EXISTS settings(name TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS targets(chat_id INTEGER PRIMARY KEY, kind TEXT, title TEXT, owner_id INTEGER,
            approved INTEGER DEFAULT 0, paused INTEGER DEFAULT 0, quiet_from INTEGER, quiet_to INTEGER);
        CREATE TABLE IF NOT EXISTS channels(username TEXT PRIMARY KEY, title TEXT, last_id INTEGER DEFAULT 0,
            fails INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS subs(target_id INTEGER, channel TEXT, PRIMARY KEY(target_id, channel));
        CREATE TABLE IF NOT EXISTS words(id INTEGER PRIMARY KEY, target_id INTEGER, word TEXT, exclude INTEGER,
            UNIQUE(target_id, word, exclude));
        CREATE TABLE IF NOT EXISTS matches(id INTEGER PRIMARY KEY, target_id INTEGER, channel TEXT, post_id INTEGER,
            title TEXT, posted TEXT, found TEXT, body TEXT, created INTEGER, sent INTEGER DEFAULT 0,
            tries INTEGER DEFAULT 0, UNIQUE(target_id, channel, post_id));
        CREATE TABLE IF NOT EXISTS deliveries(match_id INTEGER, chat_id INTEGER, sent INTEGER DEFAULT 0,
            tries INTEGER DEFAULT 0, msg_id INTEGER, PRIMARY KEY(match_id, chat_id));
        CREATE TABLE IF NOT EXISTS synonyms(key TEXT, word TEXT, keep INTEGER, uid INTEGER, PRIMARY KEY(key, word));
        CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY, uid INTEGER, action TEXT, item TEXT, created INTEGER);
        """)
        for table, col in (("subs", "added_by"), ("words", "added_by"), ("matches", "taken_by")):
            if col not in [c["name"] for c in self.con.execute(f"PRAGMA table_info({table})")]:
                self.con.execute(f"ALTER TABLE {table} ADD COLUMN {col} INTEGER")
        if "weak" not in [c["name"] for c in self.con.execute("PRAGMA table_info(matches)")]:
            self.con.execute("ALTER TABLE matches ADD COLUMN weak INTEGER DEFAULT 0")  # 1: too few keywords, kept but not sent
        if self.con.execute("PRAGMA user_version").fetchone()[0] < 2:
            if not is_new:
                self.backup("before-team")
                self.merge_into_team()
            self.con.execute("PRAGMA user_version=2")

    def merge_into_team(self):
        """Older versions kept separate lists for every person and group. Joins them into one."""
        c = self.con
        c.execute("BEGIN")
        try:
            owner = "(SELECT owner_id FROM targets t WHERE t.chat_id=x.target_id)"
            c.execute(f"INSERT OR IGNORE INTO subs(target_id,channel,added_by) SELECT 0,channel,{owner} FROM subs x ORDER BY target_id<0")
            c.execute("DELETE FROM subs WHERE target_id<>0")
            c.execute(f"INSERT OR IGNORE INTO words(target_id,word,exclude,added_by) SELECT 0,word,exclude,{owner} FROM words x ORDER BY target_id<0, id")
            c.execute("DELETE FROM words WHERE target_id<>0")
            # A word that one person looked for and another one skipped: looking for it wins.
            c.execute("DELETE FROM words WHERE exclude=1 AND word IN (SELECT word FROM words WHERE exclude=0)")
            waiting = c.execute("SELECT channel,post_id,target_id FROM matches WHERE sent=0 AND tries<20").fetchall()
            c.execute("DELETE FROM matches WHERE id NOT IN (SELECT min(id) FROM matches GROUP BY channel,post_id)")
            c.execute("UPDATE matches SET target_id=0")
            for w in waiting:
                c.execute("INSERT OR IGNORE INTO deliveries(match_id,chat_id) SELECT id,? FROM matches WHERE channel=? AND post_id=?",
                          (w["target_id"], w["channel"], w["post_id"]))
            for t in ("sources", "links", "finds", "votes"):  # smart search is no longer part of the bot
                c.execute(f"DROP TABLE IF EXISTS {t}")
            c.execute("INSERT OR IGNORE INTO settings VALUES('seeded','1')")
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        log.info("The separate lists are joined into one team list. Copy of the old data: folder 'backups'.")

    def backup(self, name):
        """Saves a full copy next to the database and keeps the 7 newest daily ones."""
        folder = os.path.join(os.path.dirname(os.path.abspath(self.path)), "backups")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        file = os.path.join(folder, f"{name}.db")
        with self.lock:
            copy = sqlite3.connect(file)
            os.chmod(file, 0o600)
            self.con.backup(copy)
            copy.close()
        daily = sorted(f for f in os.listdir(folder) if re.fullmatch(r"\d{4}-\d\d-\d\d\.db", f))
        for f in daily[:-7]:
            os.remove(os.path.join(folder, f))

    def all(self, q, *a):
        with self.lock:
            return self.con.execute(q, a).fetchall()

    def one(self, q, *a):
        with self.lock:
            return self.con.execute(q, a).fetchone()

    def run(self, q, *a):
        with self.lock:
            return self.con.execute(q, a).rowcount


db = None


def lang_of(uid):
    u = db.one("SELECT lang FROM users WHERE id=?", uid)
    return u["lang"] if u else "en"


def name_of(uid):
    u = db.one("SELECT name FROM users WHERE id=?", uid) if uid else None
    return u["name"].split(" ")[0][:20] if u and u["name"] else "?"


def record(uid, action, item):
    """The team history. Returns the number of the record, which the Undo button uses."""
    with db.lock:
        db.run("INSERT INTO log(uid,action,item,created) VALUES(?,?,?,?)", uid, action, item, int(time.time()))
        return db.one("SELECT max(id) i FROM log")["i"]


def interval():
    r = db.one("SELECT value FROM settings WHERE name='interval'")
    return int(r["value"]) if r else CHECK_MINUTES


# ---------------------------------------------------------------- reading channels

LINK_RE = re.compile(r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?(\+?[A-Za-z0-9_]+)", re.I)
NOT_CHANNELS = {"joinchat", "addstickers", "share", "proxy", "socks", "addlist", "boost", "c", "iv"}


def looks_like_channel(s):
    return bool(LINK_RE.match(s) or re.fullmatch(r"@\w+", s))


def channel_name(s):
    m = LINK_RE.match(s.strip())
    name = (m.group(1) if m else s.strip().lstrip("@")).lower()
    return name if re.fullmatch(r"[a-z][a-z0-9_]{3,31}", name) and name not in NOT_CHANNELS else None


def html_to_text(s):
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</(p|div|blockquote|li)>", "\n", s, flags=re.I)
    s = html.unescape(re.sub(r"<[^>]+>", "", s))
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def inner_div(s, start):
    depth = 1
    for m in re.compile(r"<div\b|</div>", re.I).finditer(s, start):
        depth += -1 if m.group().startswith("</") else 1
        if depth == 0:
            return s[start:m.start()]
    return s[start:]


def parse_page(page):
    t = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    marks = list(re.finditer(r'data-post="[A-Za-z0-9_]+/(\d+)"', page))
    posts = {}
    for i, m in enumerate(marks):
        chunk = page[m.start(): marks[i + 1].start() if i + 1 < len(marks) else len(page)]
        o = re.search(r'<div class="[^"]*\bjs-message_text\b[^"]*"[^>]*>', chunk)
        text = html_to_text(inner_div(chunk, o.end())) if o else ""
        d = re.search(r'<time[^>]*datetime="([^"]+)"', chunk)
        pid = int(m.group(1))
        if pid not in posts or (text and not posts[pid]["text"]):
            posts[pid] = {"id": pid, "text": text, "date": d.group(1) if d else ""}
    return (html.unescape(t.group(1)) if t else ""), [posts[k] for k in sorted(posts)]


class ChannelError(Exception):
    closed = False  # True: the channel is private or does not exist


def fetch_channel(name, before=None, q=None):
    args = {k: v for k, v in (("q", q), ("before", before)) if v}
    url = f"{TME_BASE}/s/{name}" + ("?" + urllib.parse.urlencode(args) if args else "")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) ChannelMonitor/1.0",
                                               "Accept-Language": "en"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=15, context=SSL) as r:
                final, page = r.geturl(), r.read().decode("utf-8", "replace")
            break
        except urllib.error.HTTPError as e:
            raise ChannelError(f"t.me answered with error {e.code}") from None
        except (OSError, http.client.HTTPException) as e:
            if attempt == 2:
                raise ChannelError(f"t.me is not reachable ({why(e)})") from None
            time.sleep(1 + attempt * 2)
    if "/s/" not in final or ("tgme_channel_info" not in page and "data-post=" not in page):
        err = ChannelError("no public web preview (private, wrong name, or not a channel)")
        err.closed = True
        raise err
    return parse_page(page)


def new_posts(name, last_id):
    """Posts newer than last_id, oldest first. Goes back several pages after downtime."""
    title, posts = fetch_channel(name)
    found = {p["id"]: p for p in posts if p["id"] > last_id}
    pages = 1
    while posts and posts[0]["id"] > last_id + 1 and last_id > 0 and pages < MAX_PAGES:
        oldest = posts[0]["id"]
        time.sleep(CHANNEL_PAUSE)
        _, posts = fetch_channel(name, oldest)
        posts = [p for p in posts if p["id"] < oldest]
        found.update({p["id"]: p for p in posts if p["id"] > last_id})
        pages += 1
    return title, [found[k] for k in sorted(found)]


# ---------------------------------------------------------------- matching and reports

SAME = str.maketrans({"ё": "е", "ʻ": "'", "ʼ": "'", "‘": "'", "’": "'", "`": "'", "´": "'",
                      "ó": "ö", "\n": " ", "\t": " ", "\u00a0": " "})
NEW_UZ = (("sh", "ş"), ("ch", "ç"), ("o'", "ö"), ("g'", "ğ"))  # old and new Uzbek spelling


def norm(s):
    """Lower-case and unify letters, keeping the length (so positions stay valid)."""
    return "".join(c.lower() if len(c.lower()) == 1 else c for c in s).translate(SAME)


def clean_word(s):
    return re.sub(r" +", " ", norm(s)).strip()


def find_words(text, words, excludes):
    t = norm(text)
    if any(w in t for w in excludes):
        return []
    return [w for w in words if any(x in t for x in spellings(w))]


def old_uz(w):
    for a, b in NEW_UZ:
        w = w.replace(b, a)
    return w


@functools.lru_cache(4096)
def spellings(w):
    """The word as written, plus the old and the new Uzbek spelling: tartibga solish, tartibga soliş."""
    old = new = old_uz(w)
    for a, b in NEW_UZ:
        new = new.replace(a, b)
    return tuple({w, old, new})


def strength(found):
    """How many different keywords a post has. Forms of one word count once:
    "технического регламент" and "технических регламент", or a phrase and its longer version."""
    f = {old_uz(w) for w in found}
    f = [w for w in f if not any(w != v and w in v for v in f)]
    return len({" ".join(x[:5] for x in w.split()) for w in f})


def need():
    """How many different keywords a post must have to be reported."""
    v = db.one("SELECT value FROM settings WHERE name='need'")
    return int(v["value"]) if v else 1


def esc(s):
    return html.escape(str(s or ""), quote=False)


def highlight(text, found):
    low, mark = norm(text), [False] * len(text)
    for w in {x for f in found for x in spellings(f)}:
        i = low.find(w)
        while i >= 0:
            mark[i:i + len(w)] = [True] * len(w)
            i = low.find(w, i + len(w))
    out, bold = [], False
    for c, m in zip(text, mark):
        if m != bold:
            out.append("<b>" if m else "</b>")
            bold = m
        out.append(esc(c))
    return "".join(out) + ("</b>" if bold else "")


def excerpt(text, found, size=700):
    if len(text) <= size:
        return text
    low = norm(text)
    first = min([i for i in (low.find(x) for w in found for x in spellings(w)) if i >= 0] or [0])
    a = max(0, min(first - 200, len(text) - size))
    return ("…" if a else "") + text[a:a + size] + ("…" if a + size < len(text) else "")


def local_time(value):
    try:
        d = datetime.fromisoformat(value) if isinstance(value, str) else datetime.fromtimestamp(value, timezone.utc)
        return d.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    except (ValueError, TypeError):
        return "?"


def report_buttons(m, lang):
    taken = m["taken_by"]
    return {"inline_keyboard": [
        [{"text": tr(lang, "b_open"), "url": f"https://t.me/{m['channel']}/{m['post_id']}"}],
        [btn(f"✅ {name_of(taken)}" if taken else tr(lang, "b_take"), "hd", TEAM, m["id"])]]}


def report(m, lang):
    found = json.loads(m["found"])
    text = (f"{tr(lang, 'match')}\n📢 {esc(m['title'])} (@{m['channel']})\n"
            f"🕒 {local_time(m['posted'])}\n🔑 {esc(', '.join(found))}\n\n"
            f"{highlight(excerpt(m['body'], found), found)}")
    return text, report_buttons(m, lang)


def check_channel(name):
    ch = db.one("SELECT * FROM channels WHERE username=?", name)
    if not ch:
        return
    try:
        title, fresh = new_posts(name, ch["last_id"])
    except ChannelError as e:
        db.run("UPDATE channels SET fails=fails+1 WHERE username=?", name)
        log.warning("@%s: %s", name, e)
        if ch["fails"] == 2:  # third failure in a row: tell the owner once
            try_send(ADMIN_ID, tr(lang_of(ADMIN_ID), "adm_fail", name=name))
        return
    title = title or ch["title"]
    keep_posts(name, title, fresh)
    ws = db.all("SELECT word, exclude FROM words WHERE target_id=?", TEAM)
    yes, no = [w["word"] for w in ws if not w["exclude"]], [w["word"] for w in ws if w["exclude"]]
    enough = need()
    for p in fresh:
        hit = find_words(p["text"], yes, no) if p["text"] else []
        if hit:
            save_match(name, p, title, hit, strength(hit) < enough)
    # Saved only after matches are stored, so a crash never loses posts.
    last = max([ch["last_id"]] + [p["id"] for p in fresh])
    db.run("UPDATE channels SET title=?, last_id=?, fails=0 WHERE username=?", title, last, name)
    if ch["fails"] >= 3:
        try_send(ADMIN_ID, tr(lang_of(ADMIN_ID), "adm_back", name=name))


def save_match(name, p, title, hit, weak=False):
    """Stores one report for the team and puts it in the queue of every member and group.
    A weak one (too few keywords) is only stored, so that nothing is lost."""
    with db.lock:
        db.run("BEGIN")
        try:
            if db.run("INSERT OR IGNORE INTO matches(target_id,channel,post_id,title,posted,found,body,created,weak) VALUES(?,?,?,?,?,?,?,?,?)",
                      TEAM, name, p["id"], title, p["date"], json.dumps(hit, ensure_ascii=False), p["text"], int(time.time()), int(weak)) and not weak:
                db.run("INSERT INTO deliveries(match_id,chat_id) SELECT m.id, t.chat_id FROM matches m, targets t "
                       "WHERE m.target_id=? AND m.channel=? AND m.post_id=? AND t.approved=1 AND t.paused=0", TEAM, name, p["id"])
            db.run("COMMIT")
        except Exception:
            db.run("ROLLBACK")
            raise


def is_quiet(t, hour=None):
    a, b = t["quiet_from"], t["quiet_to"]
    if a is None or b is None or a == b:
        return False
    h = datetime.now(TZ).hour if hour is None else hour
    return a <= h < b if a < b else h >= a or h < b


def deliver():
    """Sends waiting reports. Failed ones stay in the queue and are tried again."""
    for t in db.all("SELECT * FROM targets WHERE approved=1 AND paused=0"):
        if is_quiet(t):
            continue
        for m in db.all("SELECT m.* FROM deliveries d JOIN matches m ON m.id=d.match_id "
                        "WHERE d.chat_id=? AND d.sent=0 AND d.tries<? ORDER BY m.id LIMIT 20", t["chat_id"], MAX_TRIES):
            text, kb = report(m, lang_of(t["owner_id"]))
            key = (m["id"], t["chat_id"])
            try:
                msg = send(t["chat_id"], text, reply_markup=kb)
                db.run("UPDATE deliveries SET sent=1, msg_id=? WHERE match_id=? AND chat_id=?",
                       msg.get("message_id") if isinstance(msg, dict) else None, *key)
                time.sleep(0.1 if t["kind"] == "user" else 3)  # Telegram allows ~20 messages/min in a group
            except ApiError as e:
                log.warning("report to %s failed: %s", t["chat_id"], e)
                if e.code == 403:  # blocked, or removed from the group
                    db.run("UPDATE targets SET paused=1 WHERE chat_id=?", t["chat_id"])
                elif e.code == 400:
                    db.run("UPDATE deliveries SET tries=tries+1 WHERE match_id=? AND chat_id=?", *key)
                break


def send_backup():
    """Sends a full copy of the data to the owner only. The bot token is not in it."""
    name = "to-telegram"
    db.backup(name)
    file = os.path.join(os.path.dirname(os.path.abspath(db.path)), "backups", name + ".db")
    try:
        with open(file, "rb") as f:
            data = f.read()
    finally:
        os.remove(file)
    lang = lang_of(ADMIN_ID)
    count = {k: db.one(f"SELECT count(*) n FROM {t}")["n"] for k, t in (("c", "subs"), ("w", "words"), ("r", "matches"))}
    send_file(ADMIN_ID, f"bot-backup-{datetime.now(TZ):%Y-%m-%d}.db", data, tr(lang, "backup_caption", **count),
              "application/octet-stream")
    db.run("INSERT OR REPLACE INTO settings VALUES('backup_sent',?)", str(int(time.time())))


def weekly_backup():
    """Once in 7 days, not at night. After a failure tries again in an hour."""
    global backup_retry
    r = db.one("SELECT value FROM settings WHERE name='backup_sent'")
    now = time.time()
    if now < backup_retry or datetime.now(TZ).hour < 9 or (r and now - int(r["value"]) < 7 * 86400):
        return
    backup_retry = now + 3600
    try:
        send_backup()
        log.info("the weekly backup is sent to the owner")
    except ApiError as e:
        log.warning("weekly backup: %s, trying again in an hour", e)


def checker():
    last, saved = 0, ""
    while True:
        try:
            if time.time() >= last + interval() * 60:
                last = time.time()
                names = [r["channel"] for r in db.all("SELECT DISTINCT channel FROM subs")]
                for n in names:
                    try:
                        check_channel(n)
                    except Exception:
                        log.exception("error while checking @%s", n)
                    time.sleep(CHANNEL_PAUSE)
                log.info("checked %d channel(s)", len(names))
                db.run("DELETE FROM matches WHERE created<?", int(time.time()) - 90 * 86400)
                db.run("DELETE FROM deliveries WHERE match_id NOT IN (SELECT id FROM matches)")
                today = datetime.now(TZ).strftime("%Y-%m-%d")
                if saved != today:
                    db.backup(today)
                    saved = today
                    archive.clean()
            deliver()
            weekly_backup()
        except Exception:
            log.exception("checker error")
        time.sleep(5)


# ---------------------------------------------------------------- lists

def add_channel(uid, raw, lang):
    """Adds a channel to the common list. Returns (added, message)."""
    name = channel_name(raw)
    if not name:
        return False, tr(lang, "ch_bad", x=esc(raw[:60]))
    if db.one("SELECT 1 FROM subs WHERE channel=?", name):
        return True, tr(lang, "ch_have", name=name)
    if db.one("SELECT count(*) n FROM subs")["n"] >= MAX_CHANNELS:
        return False, tr(lang, "limit", n=MAX_CHANNELS)
    try:
        title, posts = fetch_channel(name)
    except ChannelError as e:
        return False, tr(lang, "ch_closed" if e.closed else "ch_net", name=name)
    title = title or name
    # Start from the newest post, so old posts are not reported.
    db.run("INSERT OR IGNORE INTO channels(username,title,last_id) VALUES(?,?,?)", name, title, posts[-1]["id"] if posts else 0)
    if db.run("INSERT OR IGNORE INTO subs(target_id,channel,added_by) VALUES(?,?,?)", TEAM, name, uid):
        record(uid, "+c", name)
    return True, tr(lang, "ch_added", title=esc(title), name=name)


def remove_channel(uid, name):
    if not db.run("DELETE FROM subs WHERE channel=?", name):
        return None  # a colleague was faster
    db.run("DELETE FROM channels WHERE username=?", name)
    return record(uid, "-c", name)


def add_word(uid, raw, exclude, lang):
    w = clean_word(raw)
    if not 2 <= len(w) <= 64:
        return False, tr(lang, "kw_len", w=esc(raw[:70]))
    old = db.one("SELECT * FROM words WHERE word=?", w)
    if old and bool(old["exclude"]) == bool(exclude):
        return True, tr(lang, "kw_have", w=esc(w), who=esc(name_of(old["added_by"])))
    if not old and db.one("SELECT count(*) n FROM words")["n"] >= MAX_WORDS:
        return False, tr(lang, "limit", n=MAX_WORDS)
    if old:  # it was in the other list: move it
        remove_word(uid, old["id"])
    if db.run("INSERT OR IGNORE INTO words(target_id,word,exclude,added_by) VALUES(?,?,?,?)", TEAM, w, int(bool(exclude)), uid):
        record(uid, "+x" if exclude else "+w", w)
    return True, tr(lang, "ex_added" if exclude else "kw_added", w=esc(w))


def remove_word(uid, word_id):
    w = db.one("SELECT * FROM words WHERE id=?", word_id)
    if not w or not db.run("DELETE FROM words WHERE id=?", word_id):
        return None
    return record(uid, "-x" if w["exclude"] else "-w", w["word"])


def restore(uid, log_id, lang):
    """Brings back something that was removed."""
    e = db.one("SELECT * FROM log WHERE id=? AND action LIKE '-%'", log_id)
    if not e:
        return False, tr(lang, "empty")
    return add_channel(uid, "@" + e["item"], lang) if e["action"] == "-c" else add_word(uid, e["item"], e["action"] == "-x", lang)


def split_items(text):
    parts = [s.strip() for s in re.split(r"[\n,;]+", text) if s.strip()]
    out = []
    for p in parts:  # "@one @two" without commas
        words = p.split()
        out += words if len(words) > 1 and all(looks_like_channel(w) for w in words) else [p]
    return list(dict.fromkeys(out))[:MAX_ITEMS]


def add_channels(uid, t, items, lang):
    """Adds one or many channels and shows the result. Many are added in the background with a progress line."""
    if len(items) <= 3:
        res = [add_channel(uid, s, lang) for s in items]
        body = "\n".join(r[1] for r in res)
        return after_adding(uid, t, lang, body, "ch") if any(r[0] for r in res) else send(uid, body or tr(lang, "ask_ch"))
    set_state(uid)
    send(uid, "👌", reply_markup=main_keyboard(lang))
    msg = send(uid, tr(lang, "adding", i=0, n=len(items)))
    mid = msg.get("message_id") if isinstance(msg, dict) else None

    def work():
        new, have, bad = [], 0, []
        for i, s in enumerate(items, 1):
            name = channel_name(s)
            if name and db.one("SELECT 1 FROM subs WHERE channel=?", name):
                have += 1
                continue
            try:
                ok, text = add_channel(uid, s, lang)
            except Exception:
                log.exception("adding a channel")
                ok, text = False, tr(lang, "ch_net", name=esc(name or s[:60]))
            (new if ok else bad).append(text)
            if i % 5 == 0 and mid:
                try:
                    api("editMessageText", chat_id=uid, message_id=mid, text=tr(lang, "adding", i=i, n=len(items)))
                except ApiError:
                    pass
            time.sleep(CHANNEL_PAUSE / 3)
        text = tr(lang, "added_many", a=len(new), h=have, b=len(bad))
        if bad:
            text += "\n\n" + "\n".join(bad[:15]) + ("\n…" if len(bad) > 15 else "")
        try:
            show(uid, (text, [[btn(tr(lang, "b_channels"), "cl", t, 0)], [btn(tr(lang, "k_menu"), "home", uid)]]), mid)
        except ApiError as e:
            log.warning("adding channels: %s", e)
    threading.Thread(target=work, daemon=True).start()


def find_listed(text):
    """Which of the pasted words and channels are in the lists. Returns (words, channels, unknown)."""
    ws, cs, no = [], [], []
    for s in split_items(text):
        w = db.one("SELECT * FROM words WHERE word=?", clean_word(s))
        c = db.one("SELECT channel FROM subs WHERE channel=?", channel_name(s) or "")
        if w and not s.startswith("@"):
            ws.append(w["word"])
        elif c:
            cs.append(c["channel"])
        else:
            no.append(s)
    return ws, cs, no


def send_list(uid, items):
    """The list with commas, ready to copy. Tapping the grey text copies it."""
    part = ""
    for x in items + [None]:
        if part and (x is None or len(part) + len(x) > 3000):
            send(uid, f"<code>{esc(part)}</code>")
            part = ""
        if x is not None:
            part += (", " if part else "") + x


def add_words(uid, text, exclude, lang):
    res, phrase = [], False
    for s in split_items(text):
        if looks_like_channel(s):
            res.append(add_channel(uid, s, lang))
            continue
        minus = s[0] in "-−–"
        res.append(add_word(uid, s[1:] if minus else s, exclude or minus, lang))
        phrase = phrase or (" " in clean_word(s) and not exclude)
    text = "\n".join(r[1] for r in res)
    return any(r[0] for r in res), text + ("\n\n" + tr(lang, "phrase") if phrase else "")


def drop_target(chat):
    """Stops reports to a person or a group. The team's lists and reports stay."""
    db.run("DELETE FROM deliveries WHERE chat_id=? AND sent=0", chat)
    db.run("DELETE FROM targets WHERE chat_id=?", chat)


# ---------------------------------------------------------------- people

def allowed(uid):
    u = db.one("SELECT status FROM users WHERE id=?", uid)
    return uid == ADMIN_ID or bool(u and u["status"] == "approved")


def can_manage(uid, target):
    """TEAM and one's own chat: every member. A group: who connected it, or the owner."""
    if not allowed(uid):
        return False
    if target == TEAM:
        return True
    t = db.one("SELECT * FROM targets WHERE chat_id=?", target)
    return bool(t) and (target == uid or (t["kind"] == "group" and uid in (ADMIN_ID, t["owner_id"])))


def approve_user(uid, name):
    db.run("UPDATE users SET status='approved' WHERE id=?", uid)
    db.run("INSERT OR IGNORE INTO targets(chat_id,kind,title,owner_id,approved) VALUES(?,'user',?,?,1)", uid, name, uid)


def full_name(u):
    return " ".join(filter(None, [u.get("first_name"), u.get("last_name")])) or str(u["id"])


def who(u):
    return esc(u["name"]) + (f" (@{u['username']})" if u["username"] else "")


def get_state(uid):
    u = db.one("SELECT state FROM users WHERE id=?", uid)
    return json.loads(u["state"]) if u and u["state"] else {}


def set_state(uid, **kw):
    db.run("UPDATE users SET state=? WHERE id=?", json.dumps(kw, ensure_ascii=False) if kw else None, uid)


# ---------------------------------------------------------------- screens
# Every screen returns (text, rows of buttons). A button's data is "action|target|argument".

PAGE = 8


def btn(text, action, target=0, arg=""):
    return {"text": text[:60], "callback_data": f"{action}|{target}|{arg}"}


def link(text, url):
    return {"text": text, "url": url}


def pager(action, t, page, total):
    pages = (total + PAGE - 1) // PAGE
    if pages < 2:
        return []
    return [[btn("◀️", action, t, (page - 1) % pages), btn(f"{page + 1}/{pages}", "nop"),
             btn("▶️", action, t, (page + 1) % pages)]]


def home(uid, t, lang):
    if t not in (uid, TEAM):
        return group_screen(uid, t, lang)
    row = db.one("SELECT * FROM targets WHERE chat_id=?", uid)
    c = db.one("SELECT count(*) n FROM subs")["n"]
    k = db.one("SELECT count(*) n FROM words WHERE exclude=0")["n"]
    p = db.one("SELECT count(*) n FROM users WHERE status='approved'")["n"]
    midnight = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    def since(x):
        return db.one("SELECT count(*) n FROM matches WHERE weak=0 AND created>=?", int(x))["n"]
    text = "\n".join([tr(lang, "home"), "", tr(lang, "off" if row["paused"] else "on"),
                      tr(lang, "counts", c=c, k=k, d=since(midnight), w=since(time.time() - 7 * 86400)),
                      tr(lang, "every", n=interval()), tr(lang, "need_is", n=need()), "", tr(lang, "shared", n=p)])
    if not c or not k:
        text += "\n\n" + tr(lang, "next_ch" if not c else "next_kw")
    return text, [[btn(tr(lang, "b_find"), "sr", uid)],
                  [btn(tr(lang, "b_add_ch"), "ac", uid), btn(tr(lang, "b_add_kw"), "aw", uid)],
                  [btn(f"{tr(lang, 'b_channels')} ({c})", "cl", uid, 0), btn(f"{tr(lang, 'b_keywords')} ({k})", "kl", uid, 0)],
                  [btn(tr(lang, "b_reports"), "rp", uid, 0), btn(tr(lang, "b_test"), "ts", uid)],
                  [btn(f"{tr(lang, 'b_users')} ({p})", "us", uid), btn(tr(lang, "b_history"), "hi", uid, 0)],
                  [btn(tr(lang, "b_groups"), "gr", uid), btn(tr(lang, "b_settings"), "st", uid)],
                  [btn(tr(lang, "b_resume" if row["paused"] else "b_pause"), "ps", uid), btn(tr(lang, "b_help"), "hp", uid)]]


def group_screen(uid, t, lang):
    row = db.one("SELECT * FROM targets WHERE chat_id=?", t)
    text = f"👥 <b>{esc(row['title'])}</b>\n\n" + tr(lang, "off" if row["paused"] else "g_on") + "\n" + \
        tr(lang, "quiet_is", v=quiet_value(t, lang)) + "\n\n" + tr(lang, "g_note")
    return text, [[btn(tr(lang, "b_gresume" if row["paused"] else "b_gpause"), "ps", t), btn(tr(lang, "b_quiet"), "qm", t)],
                  [btn(tr(lang, "b_leave"), "gd", t)], [btn(tr(lang, "b_back"), "gr", uid)]]


def channels_screen(uid, t, lang, page=0, undo=None):
    rows = db.all("SELECT c.*, s.added_by FROM subs s JOIN channels c ON c.username=s.channel ORDER BY c.title COLLATE NOCASE")
    page = min(page, max(0, (len(rows) - 1) // PAGE))
    part = rows[page * PAGE:(page + 1) * PAGE]
    text = tr(lang, "channels") + f" ({len(rows)})\n\n" + ("\n".join(
        f"• <a href=\"https://t.me/{r['username']}\">{esc(r['title'])}</a>" + (f" · {esc(name_of(r['added_by']))}" if r["added_by"] else "")
        + (" " + tr(lang, "cant_read") if r["fails"] >= 3 else "") for r in part) or tr(lang, "empty"))
    if part:
        text += "\n\n" + tr(lang, "tap_rm")
    kb = [[btn(f"🗑 {r['title']}", "cr", t, f"{r['username']},{page}")] for r in part] + pager("cl", t, page, len(rows))
    if undo:
        kb.append([btn(tr(lang, "b_undo"), "un", t, undo)])
    kb.append([btn(tr(lang, "b_add_ch"), "ac", t), btn(tr(lang, "b_sets"), "ss", t)])
    if rows:
        kb.append([btn(tr(lang, "b_rm_many"), "rm", t), btn(tr(lang, "b_copy"), "cp", t, "c")])
    return text, kb + [[btn(tr(lang, "b_back"), "home", t)]]


def sets_screen(uid, t, lang):
    have = {r["channel"] for r in db.all("SELECT channel FROM subs")}
    return tr(lang, "sets"), [[btn(f"{tr(lang, 'set_' + k)} ({sum(c in have for c in v)}/{len(v)})", "sp", t, k)] for k, v in SETS.items()] + \
        [[btn(tr(lang, "b_back"), "cl", t, 0)]]


def set_screen(uid, t, lang, k):
    have = {r["channel"] for r in db.all("SELECT channel FROM subs")}
    new = [c for c in SETS[k] if c not in have]
    text = f"<b>{tr(lang, 'set_' + k)}</b>\n\n" + "\n".join(f"{'✅' if c in have else '▫️'} @{c}" for c in SETS[k]) + "\n\n" + \
        tr(lang, "set_note" if new else "set_all")
    return text, ([[btn(tr(lang, "b_add_set", n=len(new)), "sa", t, k)]] if new else []) + [[btn(tr(lang, "b_back"), "ss", t)]]


def words_screen(uid, t, lang, page=0, undo=None):
    rows = db.all("SELECT * FROM words ORDER BY exclude, word")
    size = PAGE * 2  # two buttons in a row
    page = min(page, max(0, (len(rows) - 1) // size))
    part = rows[page * size:(page + 1) * size]
    yes, no = [r["word"] for r in part if not r["exclude"]], [r["word"] for r in part if r["exclude"]]
    text = tr(lang, "keywords") + f" ({sum(not r['exclude'] for r in rows)})\n" + tr(lang, "need_is", n=need()) + "\n\n" + (esc(", ".join(yes)) or ("" if rows else tr(lang, "empty")))
    if no:
        text += "\n\n" + tr(lang, "skips") + "\n" + esc(", ".join(no))
    if rows:
        text += "\n\n" + tr(lang, "tap_rm")
    b = [btn(f"{'🗑🚫' if r['exclude'] else '🗑'} {r['word']}", "wr", t, f"{r['id']},{page}") for r in part]
    kb = [b[i:i + 2] for i in range(0, len(b), 2)] + pager("kl", t, page, (len(rows) + 1) // 2)
    if undo:
        kb.append([btn(tr(lang, "b_undo"), "un", t, undo)])
    kb.append([btn(tr(lang, "b_add_kw"), "aw", t), btn(tr(lang, "b_add_ex"), "ax", t)])
    if rows:
        kb.append([btn(tr(lang, "b_rm_many"), "rm", t), btn(tr(lang, "b_copy"), "cp", t, "w")])
    return text, kb + [[btn(tr(lang, "b_back"), "home", t)]]


def history_screen(uid, t, lang, page=0):
    n = db.one("SELECT count(*) n FROM log")["n"]
    rows = db.all("SELECT * FROM log ORDER BY id DESC LIMIT ? OFFSET ?", PAGE, page * PAGE)
    icon = {"c": "📢 @", "w": "🔑 ", "x": "🚫 "}
    text = tr(lang, "history") + "\n\n" + ("\n".join(
        f"{'➕' if r['action'][0] == '+' else '🗑'} {icon[r['action'][1]]}{esc(r['item'])}\n      {esc(name_of(r['uid']))}, {local_time(r['created'])}"
        for r in rows) or tr(lang, "empty"))
    kb = []
    for r in rows:
        kind, item = r["action"], r["item"]
        gone = kind[0] == "-" and not (db.one("SELECT 1 FROM subs WHERE channel=?", item) if kind == "-c" else db.one("SELECT 1 FROM words WHERE word=?", item))
        if gone and not any(b[0]["text"] == f"↩️ {item}"[:60] for b in kb):
            kb.append([btn(f"↩️ {item}", "un", t, r["id"])])
    return text, kb + pager("hi", t, page, n) + [[btn(tr(lang, "b_back"), "home", t)]]


def match_line(r, words, taken=None):
    return (f"<a href=\"https://t.me/{r['channel']}/{r['post_id']}\">{esc(r['title'])}</a> · {local_time(r['posted'])}"
            + (f" · ✅ {esc(name_of(taken))}" if taken else "") + "\n"
            f"{highlight(excerpt(' '.join(r['body'].split()), words, 160), words)}")


def reports_screen(uid, t, lang, page=0):
    n = db.one("SELECT count(*) n FROM matches WHERE weak=0")["n"]
    weak = db.one("SELECT count(*) n FROM matches WHERE weak=1")["n"]
    rows = db.all("SELECT * FROM matches WHERE weak=0 ORDER BY id DESC LIMIT ? OFFSET ?", PAGE, page * PAGE)
    text = tr(lang, "reports") + f" ({n})\n\n" + ("\n\n".join(match_line(r, json.loads(r["found"]), r["taken_by"]) for r in rows) or tr(lang, "empty"))
    kb = pager("rp", t, page, n)
    if n:
        kb.append([btn(tr(lang, "b_find"), "sr", t), btn(tr(lang, "b_export"), "ex", t)])
    if weak:
        kb.append([btn(f"{tr(lang, 'b_weak')} ({weak})", "wk", t, 0)])
    return text, kb + [[btn(tr(lang, "b_back"), "home", t)]]


def weak_screen(uid, t, lang, page=0):
    """Posts with too few keywords. They are not sent, but can be looked through here."""
    n = db.one("SELECT count(*) n FROM matches WHERE weak=1")["n"]
    rows = db.all("SELECT * FROM matches WHERE weak=1 ORDER BY id DESC LIMIT ? OFFSET ?", PAGE, page * PAGE)
    text = tr(lang, "weak") + f" ({n})\n\n" + ("\n\n".join(match_line(r, json.loads(r["found"])) for r in rows) or tr(lang, "empty"))
    return text, pager("wk", t, page, n) + [[btn(tr(lang, "b_back"), "rp", t, 0)]]


# ---------------------------------------------------------------- search in all posts

def keep_posts(name, title, items):
    """Puts posts into the archive. The search is an extra: its failure must never stop the reports."""
    try:
        return archive.save(name, title, items)
    except Exception:
        log.exception("archive")
        return 0


def filler():
    """Slowly loads the last 30 days of every channel into the archive, once for a channel."""
    for m in db.all("SELECT * FROM matches"):
        keep_posts(m["channel"], m["title"], [{"id": m["post_id"], "date": m["posted"], "text": m["body"]}])
    while True:
        try:
            done = {r["channel"] for r in archive.all("SELECT channel FROM filled")}
            for r in db.all("SELECT channel FROM subs"):
                if r["channel"] not in done:
                    fill(r["channel"])
        except Exception:
            log.exception("filling the archive")
        time.sleep(30)


def fill(name):
    since, before = (datetime.now(timezone.utc) - timedelta(days=BACKFILL_DAYS)).isoformat(), None
    try:
        for _ in range(25):
            title, items = fetch_channel(name, before)
            if not items or (before and items[0]["id"] >= before):
                break
            keep_posts(name, title, items)
            before = items[0]["id"]
            if before < 2 or min(p["date"] or since for p in items) < since:
                break
            time.sleep(CHANNEL_PAUSE)
    except ChannelError as e:
        log.info("archive of @%s: %s", name, e)
        if before is None and not e.closed:
            return  # no connection: later
    archive.run("INSERT OR REPLACE INTO filled VALUES(?,?)", name, int(time.time()))


def translate(word):
    """Translations of a word which is not in the dictionary: [(word, language)]. Only the word itself is sent."""
    r = archive.one("SELECT result FROM translations WHERE word=?", word)
    if r:
        return json.loads(r["result"])

    def ask_net(src, dst):
        url = f"{TR_BASE}/get?" + urllib.parse.urlencode({"q": word, "langpair": f"{src}|{dst}"})
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "ChannelMonitor/1.0"}), timeout=4, context=SSL) as a:
            d = json.loads(a.read().decode("utf-8", "replace"))
        if str(d.get("responseStatus")) != "200" or d.get("quotaFinished"):
            raise OSError("translator limit")
        res = []
        for m in sorted(d.get("matches") or [], key=lambda m: -float(m.get("match") or 0)):
            t = finder.tidy(m.get("translation") or "").strip(" .,!?\"«»")
            good = re.fullmatch(r"[^\W\d_][\w' -]{1,39}", t) and len(t.split()) <= max(2, len(word.split()) + 1)
            alphabet = finder.is_cyr(t) == (dst == "ru") or dst == "uz"
            if float(m.get("match") or 0) >= 0.84 and float(m.get("quality") or 0) >= 60 and good and alphabet and finder.simple_text(t) != finder.simple_text(word):
                res.append((t, dst))
        return res[:2]

    if finder.is_cyr(word) and not re.search("[ўқғҳ]", word):
        ways = [("ru", "en", "uz")]
    elif finder.foreign(word):
        ways = [("en", "ru", "uz")]
    else:
        ways = [("uz", "ru", "en"), ("en", "ru", "uz")]
    out = []
    try:
        for src, one, two in ways:
            out = ask_net(src, one)
            if out:
                out += ask_net(src, two)
                break
    except (OSError, ValueError, TypeError, AttributeError, http.client.HTTPException) as e:
        log.info("translator: %s", why(e))
        return out
    archive.run("INSERT OR REPLACE INTO translations VALUES(?,?)", word, json.dumps(out, ensure_ascii=False))
    return out


def versions(word):
    """All versions of a searched word: [{"t": word, "en": is it English, "on": use it}]."""
    known = finder.from_dictionary(word)
    english = finder.foreign(word) or any(l == "en" and finder.simple_text(w) == finder.simple_text(word) for w, l in known)
    found = [(word, "en" if english else "")] + [(v, "") for v in ([] if english else finder.other_vowels(word, archive))]
    found += known or [tuple(x) for x in translate(word)]
    key, out, seen = finder.dict_key(word), [], set()
    own = db.all("SELECT * FROM synonyms WHERE key=?", key)
    found += [(r["word"], "") for r in own if r["keep"]]
    off = {finder.simple_text(r["word"]) for r in own if not r["keep"]}
    for t, lang in found:
        s = finder.simple_text(t)
        if s in seen and lang != "en":  # "import" is also импорт: search both alphabets
            for v in out:
                v["en"] = 0 if finder.simple_text(v["t"]) == s else v["en"]
        if s and s not in seen:
            seen.add(s)
            out.append({"t": finder.tidy(t), "en": int(lang == "en"), "on": int(s not in off)})
    return out[:12]


def label(v):
    return " / ".join(finder.forms(v["t"], v["en"])[:2])


def get_search(uid, sid):
    r = archive.one("SELECT * FROM searches WHERE id=? AND uid=?", sid, uid)
    return json.loads(r["spec"]) if r else None


def active(spec):
    return [[v["t"] for v in k["v"] if v["on"]] or [k["w"]] for k in spec["k"]]


def do_search(uid, spec, sid=None):
    """Searches the archive and remembers the result. Returns the number of the search."""
    ids = json.dumps(archive.find(active(spec), spec["any"], {r["channel"] for r in db.all("SELECT channel FROM subs")}))
    text = json.dumps(spec, ensure_ascii=False)
    with archive.lock:
        if sid:
            archive.run("UPDATE searches SET spec=?, ids=? WHERE id=? AND uid=?", text, ids, sid, uid)
            return sid
        archive.run("INSERT INTO searches(uid,spec,ids,created) VALUES(?,?,?,?)", uid, text, ids, int(time.time()))
        return archive.one("SELECT max(id) i FROM searches")["i"]


def start_search(uid, text, lang):
    """The user sent words. Everything slow happens in the background."""
    ws = list(dict.fromkeys(filter(None, (finder.tidy(w).strip(" .!?\"«»") for w in re.split(r"[,;\n]+", text)))))
    ws = [w for w in ws if 2 <= len(w) <= 64 and finder.simple_text(w)][:5]
    if not ws:
        return send(uid, tr(lang, "f_ask"))
    msg = send(uid, tr(lang, "f_wait"))
    mid = msg.get("message_id") if isinstance(msg, dict) else None

    def work():
        try:
            sid = do_search(uid, {"k": [{"w": w, "v": versions(w)} for w in ws], "any": 0, "deep": 0})
            if json.loads(archive.one("SELECT ids FROM searches WHERE id=?", sid)["ids"]):
                show(uid, results_screen(uid, sid, lang), mid)
            else:
                deep_search(uid, sid, lang, mid)  # nothing recent: look in the whole history at once
        except Exception:
            log.exception("search")
            try_send(uid, tr(lang, "f_error"))
    threading.Thread(target=work, daemon=True).start()


deep_lock = threading.Lock()


def deep_search(uid, sid, lang, mid):
    """Asks Telegram's own search in every channel, so posts of all years are found."""
    if not deep_lock.acquire(blocking=False):
        return show(uid, (tr(lang, "f_busy"), [[btn(tr(lang, "b_again"), "fd", uid, sid)]]), mid)
    try:
        spec = get_search(uid, sid)
        lists = [[(f, i) for v in k["v"] if v["on"] for i, f in enumerate(finder.forms(v["t"], v["en"]))] for k in spec["k"]]
        lists = [[f for f, _ in sorted(x, key=lambda y: y[1])] for x in lists]  # the main spelling of every version first
        qs = list(dict.fromkeys(f for row in zip_all(lists) for f in row if f))[:10]
        jobs = [(c["channel"], q) for q in qs for c in db.all("SELECT channel FROM subs ORDER BY channel")]
        state = {"i": 0, "bad": 0, "shown": time.time()}
        lock = threading.Lock()

        def progress():
            show(uid, (tr(lang, "f_deep", p=state["i"] * 100 // max(1, len(jobs))), []), mid)

        def worker():
            while True:
                with lock:
                    if state["i"] >= len(jobs):
                        return
                    name, q = jobs[state["i"]]
                    state["i"] += 1
                    tell = time.time() - state["shown"] > 5
                    if tell:
                        state["shown"] = time.time()
                try:
                    if tell:
                        progress()
                    title, items = fetch_channel(name, q=q)
                    keep_posts(name, title, items)
                except (ChannelError, ApiError):
                    state["bad"] += 1
        progress()
        crew = [threading.Thread(target=worker, daemon=True) for _ in range(6)]
        for w in crew:
            w.start()
        for w in crew:
            w.join()
        spec["deep"], spec["bad"] = 1, int(state["bad"] > len(jobs) // 5)
        do_search(uid, spec, sid)
        show(uid, results_screen(uid, sid, lang), mid)
    finally:
        deep_lock.release()


def zip_all(lists):
    return [[x[i] for x in lists if i < len(x)] for i in range(max(map(len, lists), default=0))]


def bold(text, places):
    out, at = [], 0
    for a, b in places:
        if a >= at:
            out += [esc(text[at:a]), "<b>", esc(text[a:b]), "</b>"]
            at = b
    return "".join(out) + esc(text[at:])


def found_line(r, vs):
    body = " ".join(r["body"].split())
    places = finder.spans(body, vs)
    a = max(0, (places[0][0] if places else 0) - 60)
    a = body.find(" ", a) + 1 if a else 0
    cut = body[a:a + 190]
    cut = cut if a + 190 >= len(body) else cut.rsplit(" ", 1)[0]
    text = bold(cut, [(x - a, y - a) for x, y in places if x >= a and y <= a + len(cut)])
    return (f"<a href=\"https://t.me/{r['channel']}/{r['post_id']}\">{esc(r['title'])}</a> · {local_time(r['posted'])[:10]}\n"
            f"{'…' if a else ''}{text}{'…' if a + len(cut) < len(body) else ''}")


def results_screen(uid, sid, lang, page=0):
    r = archive.one("SELECT * FROM searches WHERE id=? AND uid=?", sid, uid)
    if not r:
        return tr(lang, "f_old"), [[btn(tr(lang, "b_find"), "sr", uid)]]
    spec, ids = json.loads(r["spec"]), json.loads(r["ids"])
    size, vs = 5, active(spec)
    rows = {p["id"]: p for p in archive.all(f"SELECT * FROM posts WHERE id IN ({','.join('?' * len(ids[page * size:][:size]))})", *ids[page * size:][:size])}
    joint = tr(lang, "f_or") if spec["any"] else "+"
    head = "🔎 " + f" {joint} ".join(f"<b>{esc(k['w'])}</b>" for k in spec["k"])
    also = list(dict.fromkeys(label(v) for k in spec["k"] for v in k["v"][1:] if v["on"]))
    text = head + ("\n🔠 " + tr(lang, "f_also", x=esc(", ".join(also)[:300])) if also else "") + "\n" + tr(lang, "f_count", n=f"{len(ids)}{'+' if len(ids) >= finder.MAX_FOUND else ''}")
    text += "\n" + tr(lang, "f_all_time" if spec["deep"] else "f_recent")
    if spec.get("bad"):
        text += "\n" + tr(lang, "f_partly")
    lines = [found_line(rows[i], vs) for i in ids[page * size:][:size] if i in rows]
    text += "\n\n" + ("\n\n".join(lines) or tr(lang, "f_none"))
    pages, kb = (len(ids) + size - 1) // size, []
    if pages > 1:
        kb.append([btn("◀️", "fp", uid, f"{sid},{(page - 1) % pages}"), btn(f"{page + 1}/{pages}", "nop"), btn("▶️", "fp", uid, f"{sid},{(page + 1) % pages}")])
    if not spec["deep"]:
        kb.append([btn(tr(lang, "b_deep"), "fd", uid, sid)])
    kb.append([btn(tr(lang, "b_versions"), "fv", uid, sid)] + ([btn(tr(lang, "b_excel"), "fx", uid, sid)] if ids else []))
    if len(spec["k"]) > 1:
        kb.append([btn(tr(lang, "b_all_words" if spec["any"] else "b_any_word"), "fa", uid, sid)])
    kb.append([btn(tr(lang, "b_find_new"), "sr", uid), btn(tr(lang, "b_to_kw"), "fk", uid, sid)])
    return text, kb + [[btn(tr(lang, "k_menu"), "home", uid)]]


def versions_screen(uid, sid, lang):
    spec = get_search(uid, sid)
    if not spec:
        return tr(lang, "f_old"), [[btn(tr(lang, "b_find"), "sr", uid)]]
    kb = []
    for i, k in enumerate(spec["k"]):
        b = [btn(("✅ " if v["on"] else "▫️ ") + label(v), "ft", uid, f"{sid},{i},{n}") for n, v in enumerate(k["v"])]
        kb += [b[n:n + 2] for n in range(0, len(b), 2)]
        kb.append([btn(tr(lang, "b_version", w=k["w"]), "fw", uid, f"{sid},{i}")])
    return tr(lang, "f_versions"), kb + [[btn(tr(lang, "b_results"), "fr", uid, sid)]]


def remember(uid, word, version, keep):
    db.run("INSERT OR REPLACE INTO synonyms VALUES(?,?,?,?)", finder.dict_key(word), version, int(keep), uid)


def add_versions(uid, sid, i, text, lang):
    spec = get_search(uid, sid)
    if not spec or i >= len(spec["k"]):
        return show(uid, versions_screen(uid, sid, lang))
    k = spec["k"][i]
    for w in re.split(r"[,;\n]+", text)[:10]:
        w = finder.tidy(w).strip(" .!?\"«»")
        s = finder.simple_text(w)
        if not s or not 2 <= len(w) <= 64:
            continue
        same = next((v for v in k["v"] if finder.simple_text(v["t"]) == s), None)
        if same:
            same["on"] = 1
        elif len(k["v"]) < 20:
            k["v"].append({"t": w, "en": int(finder.foreign(w)), "on": 1})
        remember(uid, k["w"], w, True)
    do_search(uid, spec, sid)
    return show(uid, versions_screen(uid, sid, lang))


def excel_search(uid, sid, lang):
    ids = json.loads(archive.one("SELECT ids FROM searches WHERE id=? AND uid=?", sid, uid)["ids"])
    f = io.StringIO()
    w = csv.writer(f, delimiter=";")
    w.writerow(["Date", "Channel", "Link", "Text"])
    def safe(s):
        return "'" + s if s[:1] in "=+-@" else s
    for i in ids:
        r = archive.one("SELECT * FROM posts WHERE id=?", i)
        if r:
            w.writerow([local_time(r["posted"]), safe(r["title"]), f"https://t.me/{r['channel']}/{r['post_id']}", safe(r["body"])])
    send_file(uid, "search.csv", f.getvalue().encode("utf-8-sig"), tr(lang, "f_file", n=len(ids)))


def quiet_value(t, lang):
    r = db.one("SELECT * FROM targets WHERE chat_id=?", t)
    return tr(lang, "none") if r["quiet_from"] is None else f"{r['quiet_from']:02}:00–{r['quiet_to']:02}:00"


def settings_screen(uid, t, lang):
    text = tr(lang, "settings") + "\n\n" + tr(lang, "quiet_is", v=quiet_value(t, lang)) + "\n" + tr(lang, "every", n=interval()) + "\n" + tr(lang, "need_is", n=need())
    kb = [[btn(tr(lang, "b_quiet"), "qm", t)], [btn(tr(lang, "b_lang"), "lg", t)]]
    if uid == ADMIN_ID:
        kb.append([btn(tr(lang, "b_need"), "nm", t)])
        kb.append([btn(tr(lang, "b_interval"), "im", t)])
        kb.append([btn(tr(lang, "b_backup"), "bk", t)])
        text += "\n" + tr(lang, "backup_note")
    return text, kb + [[btn(tr(lang, "b_back"), "home", t)]]


def quiet_screen(uid, t, lang):
    opts = [(22, 7), (22, 8), (23, 7), (23, 8), (0, 8), (20, 9)]
    b = [btn(f"{a:02}:00–{z:02}:00", "qs", t, f"{a}-{z}") for a, z in opts]
    back = "home" if t != uid else "st"
    return (tr(lang, "quiet") + "\n\n" + tr(lang, "quiet_is", v=quiet_value(t, lang)),
            [b[i:i + 2] for i in range(0, 6, 2)] + [[btn(tr(lang, "b_off"), "qs", t, "off")], [btn(tr(lang, "b_back"), back, t)]])


def need_screen(uid, t, lang):
    return tr(lang, "need"), [[btn(("✅ " if n == need() else "") + str(n), "nv", t, n) for n in (1, 2, 3)], [btn(tr(lang, "b_back"), "st", t)]]


def interval_screen(uid, t, lang):
    b = [btn(("✅ " if n == interval() else "") + tr(lang, "min", n=n), "iv", t, n) for n in (1, 5, 10, 15, 30)]
    return tr(lang, "interval"), [b[:3], b[3:], [btn(tr(lang, "b_back"), "st", t)]]


def lang_rows(t, back=None):
    rows = [[btn(label, "ls", t, code)] for code, label in LANGS.items()]
    return rows + ([[btn(back, "st", t)]] if back else [])


def groups_screen(uid, t, lang):
    rows = db.all("SELECT * FROM targets WHERE kind='group' AND approved=1 AND (owner_id=? OR ?) ORDER BY title", uid, uid == ADMIN_ID)
    kb = [[btn(("⏸ " if r["paused"] else "👥 ") + r["title"], "home", r["chat_id"])] for r in rows]
    return tr(lang, "groups"), kb + [[link(tr(lang, "b_to_group"), f"https://t.me/{ME}?startgroup=add")],
                                     [btn(tr(lang, "b_back"), "home", uid)]]


def users_screen(uid, t, lang):
    rows = db.all("SELECT * FROM users WHERE status<>'new' AND (status='approved' OR ?) ORDER BY status='approved', id<>?, name",
                  uid == ADMIN_ID, ADMIN_ID)
    icon = {"approved": "✅", "pending": "⏳", "rejected": "🚫"}
    text = tr(lang, "users") + "\n\n" + "\n".join(f"{'👑' if r['id'] == ADMIN_ID else icon[r['status']]} {who(r)}" for r in rows)
    kb = []
    for r in rows[:40]:
        if uid == ADMIN_ID and r["id"] != ADMIN_ID:
            kb.append([btn(f"🗑 {r['name']}", "uq", t, r["id"]) if r["status"] == "approved" else btn(f"✅ {r['name']}", "ua", t, r["id"])])
    q = urllib.parse.urlencode({"url": f"https://t.me/{ME}?start=hi", "text": tr(lang, "invite_text")})
    return text + "\n\n" + tr(lang, "users_how"), kb + [[link(tr(lang, "b_invite"), f"https://t.me/share/url?{q}")],
                                                         [btn(tr(lang, "b_back"), "home", t)]]


# ---------------------------------------------------------------- sending screens

def main_keyboard(lang):
    return {"keyboard": [[{"text": tr(lang, "k_find")}, {"text": tr(lang, "k_menu")}], [{"text": tr(lang, "k_ch")}, {"text": tr(lang, "k_kw")}]],
            "resize_keyboard": True, "is_persistent": True}


def show(chat, screen, msg_id=None):
    """Changes the message under the pressed button, or sends a new one."""
    text, rows = screen
    kb = {"inline_keyboard": rows}
    if len(text) > 4000:  # cut on a line border, so no tag is left open
        text = text[:4000].rsplit("\n", 1)[0] + "\n…"
    if msg_id:
        try:
            return api("editMessageText", chat_id=chat, message_id=msg_id, text=text, parse_mode="HTML",
                       reply_markup=kb, link_preview_options={"is_disabled": True})
        except ApiError as e:
            if "not modified" in e.text:
                return None
            log.info("edit: %s", e)
    return send(chat, text, reply_markup=kb)


def ask(uid, what, t, lang, **more):
    set_state(uid, ask=what, t=t, **more)
    rows = [[{"text": tr(lang, "k_cancel")}]]
    if what == "ch":
        rows.insert(0, [{"text": tr(lang, "k_pick"), "request_chat": {
            "request_id": 1, "chat_is_channel": True, "chat_has_username": True,
            "request_title": True, "request_username": True}}])
    send(uid, tr(lang, {"ch": "ask_ch", "kw": "ask_kw", "ex": "ask_ex", "find": "f_ask", "ver": "f_ask_ver", "rm": "ask_rm"}[what]),
         reply_markup={"keyboard": rows, "resize_keyboard": True})


def after_adding(uid, t, lang, text, what):
    """Shows the result, then leads to the next step."""
    set_state(uid)
    send(uid, text, reply_markup=main_keyboard(lang))
    if what == "ch" and not db.one("SELECT 1 FROM words WHERE exclude=0"):
        return ask(uid, "kw", t, lang)
    if what == "kw" and not db.one("SELECT 1 FROM subs"):
        return ask(uid, "ch", t, lang)
    show(uid, home(uid, t, lang))


def run_test(uid, t, lang):
    ws = db.all("SELECT word, exclude FROM words")
    yes, no = [w["word"] for w in ws if not w["exclude"]], [w["word"] for w in ws if w["exclude"]]
    chans = db.all("SELECT channel FROM subs ORDER BY random()")
    back = [[btn(tr(lang, "b_back"), "home", t)]]
    if not yes or not chans:
        return show(uid, (tr(lang, "test_need"), back))
    msg = send(uid, tr(lang, "testing"))

    def work():
        n, hits, enough = 0, [], need()
        for c in chans[:20]:
            try:
                title, posts = fetch_channel(c["channel"])
            except ChannelError:
                continue
            for p in posts:
                if p["text"]:
                    n += 1
                    found = find_words(p["text"], yes, no)
                    if found and strength(found) >= enough:
                        hits.append((p["date"], {"channel": c["channel"], "post_id": p["id"], "title": title, "posted": p["date"],
                                                 "body": p["text"]}, found))
            time.sleep(CHANNEL_PAUSE / 2)
        hits.sort(key=lambda h: h[0], reverse=True)
        text = tr(lang, "tested", n=n, m=len(hits)) + "\n\n"
        text += "\n\n".join(match_line(r, f) for _, r, f in hits[:5]) or tr(lang, "test_none")
        try:
            show(uid, (text, back), msg.get("message_id") if isinstance(msg, dict) else None)
        except ApiError as e:
            log.warning("test: %s", e)
    threading.Thread(target=work, daemon=True).start()


def export(uid, t, lang):
    f = io.StringIO()
    w = csv.writer(f, delimiter=";")
    w.writerow(["Date", "Channel", "Keywords", "Link", "Taken by", "Text"])
    def safe(s):  # a cell that starts like a formula must stay text
        return "'" + s if s[:1] in "=+-@" else s
    for r in db.all("SELECT * FROM matches WHERE weak=0 ORDER BY id DESC"):
        w.writerow([local_time(r["posted"]), safe(r["title"]), safe(", ".join(json.loads(r["found"]))),
                    f"https://t.me/{r['channel']}/{r['post_id']}", safe(name_of(r["taken_by"])) if r["taken_by"] else "", safe(r["body"])])
    send_file(uid, "reports.csv", f.getvalue().encode("utf-8-sig"), tr(lang, "file_note"))


# ---------------------------------------------------------------- messages

COMMANDS = {"/menu": home, "/channels": channels_screen, "/keywords": words_screen,
            "/reports": reports_screen, "/settings": settings_screen, "/team": users_screen, "/history": history_screen}


def greet_search(uid, lang):
    """Once for every member: the new button appears on the keyboard."""
    if db.run("INSERT OR IGNORE INTO settings VALUES(?,?)", f"find:{uid}", "1"):
        send(uid, tr(lang, "f_new"), reply_markup=main_keyboard(lang))


def begin(uid, name, lang):
    """First screen after choosing the language. A new member sees the team's lists at once."""
    c = db.one("SELECT count(*) n FROM subs")["n"]
    if not c:
        send(uid, tr(lang, "welcome", name=esc(name)), reply_markup=main_keyboard(lang))
        return ask(uid, "ch", uid, lang)
    send(uid, tr(lang, "welcome_team", name=esc(name)), reply_markup=main_keyboard(lang))
    return show(uid, home(uid, uid, lang))


def on_private(m):
    u, text = m["from"], (m.get("text") or "").strip()
    uid, name = u["id"], full_name(u)
    if not db.run("UPDATE users SET name=?, username=? WHERE id=?", name, u.get("username"), uid):
        code = (u.get("language_code") or "en")[:2]
        db.run("INSERT INTO users(id,name,username,status,lang) VALUES(?,?,?,'new',?)", uid, name, u.get("username"),
               code if code in LANGS else "en")
    lang = lang_of(uid)
    if uid == ADMIN_ID and not db.one("SELECT 1 FROM targets WHERE chat_id=?", uid):
        approve_user(uid, name)
        if db.run("INSERT OR IGNORE INTO settings VALUES('seeded','1')"):  # only once in the life of the database
            for c in START_CHANNELS:
                add_channel(uid, "@" + c, lang)
            for w in START_KEYWORDS:
                add_word(uid, w, False, lang)
    if not allowed(uid):
        me = db.one("SELECT * FROM users WHERE id=?", uid)
        if me["status"] == "new":
            db.run("UPDATE users SET status='pending' WHERE id=?", uid)
            al = lang_of(ADMIN_ID)
            try_send(ADMIN_ID, tr(al, "request", who=who(me)), reply_markup={"inline_keyboard": [
                [btn(tr(al, "b_approve"), "ua", ADMIN_ID, uid), btn(tr(al, "b_reject"), "ur", ADMIN_ID, uid)]]})
        return send(uid, tr(lang, "private"))

    st = get_state(uid)
    t = st.get("t", uid)
    if not can_manage(uid, t):
        t, st = uid, {}
    asked = st.get("ask")

    # A channel chosen with the button, or a forwarded post.
    origin = m.get("forward_origin") or {}
    if "chat_shared" in m or origin.get("type") == "channel":
        nick = (m.get("chat_shared") or origin.get("chat") or {}).get("username")
        ok, res = add_channel(uid, "@" + nick, lang) if nick else (False, tr(lang, "ch_private"))
        return after_adding(uid, t, lang, res, "ch") if ok else send(uid, res)

    key = button_key(text)
    if key == "k_cancel":
        set_state(uid)
        send(uid, tr(lang, "cancelled"), reply_markup=main_keyboard(lang))
        return show(uid, home(uid, t, lang))
    if key == "k_menu":
        set_state(uid)
        greet_search(uid, lang)
        return show(uid, home(uid, uid, lang))
    if key == "k_find":
        return ask(uid, "find", uid, lang)
    if key in ("k_ch", "k_kw"):
        return ask(uid, key[2:], uid, lang)

    if text.startswith("/"):
        cmd, _, arg = text.partition(" ")
        cmd = cmd.lower().split("@")[0]
        set_state(uid)
        if cmd == "/start":
            if re.fullmatch(r"g-?\d+", arg) and can_manage(uid, int(arg[1:])):
                return show(uid, home(uid, int(arg[1:]), lang))
            if not db.one("SELECT lang_set FROM users WHERE id=?", uid)["lang_set"]:
                return show(uid, ("\n".join(tr(c, "pick_lang") for c in LANGS), lang_rows(uid)))
            send(uid, "👋", reply_markup=main_keyboard(lang))
            return show(uid, home(uid, uid, lang))
        if cmd == "/search":
            return start_search(uid, arg, lang) if arg.strip() else ask(uid, "find", uid, lang)
        if cmd == "/help":
            return show(uid, (tr(lang, "help"), [[btn(tr(lang, "b_back"), "home", uid)]]))
        return show(uid, COMMANDS.get(cmd, home)(uid, uid, lang))

    if not text:
        return show(uid, home(uid, uid, lang))

    if asked == "ch":
        return add_channels(uid, t, split_items(text), lang)
    if asked in ("kw", "ex"):
        ok, body = add_words(uid, text, asked == "ex", lang)
        return after_adding(uid, t, lang, body, asked) if ok else send(uid, body or tr(lang, "ask_kw"))
    if asked == "rm":
        ws, cs, no = find_listed(text)
        if not ws and not cs:
            return send(uid, tr(lang, "rm_none"))
        set_state(uid, rm=[ws, cs])
        send(uid, "👌", reply_markup=main_keyboard(lang))
        names = ", ".join(ws + ["@" + c for c in cs])
        body = tr(lang, "sure_many", n=len(ws) + len(cs)) + "\n\n" + esc(names[:2500]) + ("…" if len(names) > 2500 else "")
        if no:
            body += "\n\n" + tr(lang, "rm_unknown", x=esc(", ".join(no)[:600]))
        return show(uid, (body, [[btn(tr(lang, "b_no_rm"), "home", uid)], [btn(tr(lang, "b_yes_rm"), "rx", uid)]]))
    if asked == "find":
        set_state(uid)
        send(uid, "👌", reply_markup=main_keyboard(lang))
        return start_search(uid, text, lang)
    if asked == "ver":
        set_state(uid)
        send(uid, "👌", reply_markup=main_keyboard(lang))
        return add_versions(uid, st["s"], st["i"], text, lang)

    # Nothing was asked: channel links are added.
    items = split_items(text)
    if items and all(looks_like_channel(s) for s in items):
        return add_channels(uid, uid, items, lang)
    return start_search(uid, text, lang)  # any other text is a search


def connect_group(chat, title, user):
    uid = user["id"]
    if not allowed(uid):
        return try_send(chat, tr((user.get("language_code") or "en")[:2], "g_denied"))
    old = db.one("SELECT * FROM targets WHERE chat_id=?", chat)
    if old and old["approved"]:
        return None
    db.run("INSERT INTO targets(chat_id,kind,title,owner_id,approved) VALUES(?,'group',?,?,1) "
           "ON CONFLICT(chat_id) DO UPDATE SET approved=1, paused=0, title=excluded.title, owner_id=excluded.owner_id", chat, title, uid)
    lang = lang_of(uid)
    try_send(chat, tr(lang, "g_hello"), reply_markup={"inline_keyboard": [[link(tr(lang, "b_setup"), f"https://t.me/{ME}?start=g{chat}")]]})
    if uid != ADMIN_ID:
        try_send(ADMIN_ID, tr(lang_of(ADMIN_ID), "g_new", who=esc(full_name(user)), g=esc(title)))


def on_group(m):
    chat, new = m["chat"]["id"], m.get("migrate_to_chat_id")
    if new:  # Telegram gave the group a new ID
        for table, col in (("deliveries", "chat_id"), ("targets", "chat_id")):
            db.run(f"UPDATE OR IGNORE {table} SET {col}=? WHERE {col}=?", new, chat)
        return
    cmd, _, arg = (m.get("text") or "").strip().partition(" ")
    cmd, uid = cmd.lower().split("@")[0], m["from"]["id"]
    if cmd not in ("/start", "/menu", "/settings", "/connect"):
        return
    if can_manage(uid, chat) and db.one("SELECT approved FROM targets WHERE chat_id=?", chat)["approved"]:
        if arg != "add":  # "add" comes from the "Add me to a group" button, which already answered
            lang = lang_of(uid)
            send(chat, tr(lang, "g_hello"), reply_markup={"inline_keyboard": [[link(tr(lang, "b_setup"), f"https://t.me/{ME}?start=g{chat}")]]})
        return
    connect_group(chat, m["chat"].get("title", "Group"), m["from"])


def on_member(c):
    """The bot was added to a group or removed from it."""
    if c["chat"]["type"] not in ("group", "supergroup"):
        return
    if c["new_chat_member"]["status"] in ("member", "administrator"):
        connect_group(c["chat"]["id"], c["chat"].get("title", "Group"), c["from"])
    elif c["new_chat_member"]["status"] in ("left", "kicked"):
        db.run("UPDATE targets SET approved=0 WHERE chat_id=? AND kind='group'", c["chat"]["id"])


# ---------------------------------------------------------------- button taps

SCREENS = {"home": home, "st": settings_screen, "qm": quiet_screen, "im": interval_screen,
           "gr": groups_screen, "us": users_screen, "ss": sets_screen, "nm": need_screen}
PAGED = {"cl": channels_screen, "kl": words_screen, "rp": reports_screen, "hi": history_screen, "wk": weak_screen}
ADMIN_ONLY = {"im", "iv", "nm", "nv", "bk", "ua", "ur", "uq"}


def on_button(q):
    uid = q["from"]["id"]
    note = ""
    try:
        note = tap(uid, q) or ""
    finally:
        try:
            api("answerCallbackQuery", callback_query_id=q["id"], text=note)
        except ApiError:
            pass


def tap(uid, q):
    msg = q.get("message") or {}
    chat, mid = msg.get("chat", {}).get("id"), msg.get("message_id")
    parts = (q.get("data") or "").split("|")
    lang = lang_of(uid)
    if len(parts) != 3:
        return None
    act, t, arg = parts[0], int(parts[1]), parts[2]
    if act == "hd":  # works in groups too
        return take(uid, int(arg), lang) if allowed(uid) else tr(lang, "no_access")
    if chat != uid:
        return None
    if act == "nop":
        return None
    if not can_manage(uid, t) or (act in ADMIN_ONLY and uid != ADMIN_ID):
        return tr(lang, "no_access")
    st = get_state(uid)

    if act in SCREENS:
        set_state(uid)
        show(uid, SCREENS[act](uid, t, lang), mid)
    elif act in PAGED:
        show(uid, PAGED[act](uid, t, lang, int(arg)), mid)
    elif act in ("ac", "aw", "ax", "sr", "rm"):
        ask(uid, {"rm": "rm", "ac": "ch", "aw": "kw", "ax": "ex", "sr": "find"}[act], t, lang)
    elif act in ("fp", "fr", "fv"):
        sid, _, page = arg.partition(",")
        show(uid, versions_screen(uid, int(sid), lang) if act == "fv" else results_screen(uid, int(sid), lang, int(page or 0)), mid)
    elif act in ("ft", "fa", "fd", "fx", "fk", "fw"):
        nums = [int(x) for x in arg.split(",")]
        sid, spec = nums[0], get_search(uid, nums[0])
        if not spec:
            show(uid, results_screen(uid, sid, lang), mid)
        elif act == "fa":
            spec["any"] = 1 - spec["any"]
            do_search(uid, spec, sid)
            show(uid, results_screen(uid, sid, lang), mid)
        elif act == "ft":
            k = spec["k"][nums[1]]
            v = k["v"][nums[2]]
            if v["on"] and sum(x["on"] for x in k["v"]) == 1:
                return tr(lang, "f_last")
            v["on"] = 1 - v["on"]
            if nums[2]:  # the word itself is always on in a new search
                remember(uid, k["w"], v["t"], v["on"])
            do_search(uid, spec, sid)
            show(uid, versions_screen(uid, sid, lang), mid)
        elif act == "fd":
            threading.Thread(target=deep_search, args=(uid, sid, lang, mid), daemon=True).start()
        elif act == "fx":
            excel_search(uid, sid, lang)
        elif act == "fw":
            ask(uid, "ver", uid, lang, s=sid, i=nums[1])
        elif act == "fk":
            ok, body = add_words(uid, ", ".join(k["w"] for k in spec["k"]), False, lang)
            send(uid, body)
    elif act == "hp":
        show(uid, (tr(lang, "help"), [[btn(tr(lang, "b_back"), "home", t)]]), mid)
    elif act == "ts":
        run_test(uid, t, lang)
    elif act == "ex":
        export(uid, t, lang)
    elif act == "ps":
        db.run("UPDATE targets SET paused=1-paused WHERE chat_id=?", t)
        show(uid, home(uid, t, lang), mid)
        if not db.one("SELECT paused FROM targets WHERE chat_id=?", t)["paused"]:
            return tr(lang, "on" if t == uid else "g_on")
        return tr(lang, "paused_note") if t == uid else tr(lang, "off")

    elif act in ("cr", "wr"):  # the first tap only asks
        item, _, page = arg.partition(",")
        lst, screen = ("cl", channels_screen) if act == "cr" else ("kl", words_screen)
        row = db.one("SELECT title x FROM channels WHERE username=?", item) if act == "cr" else db.one("SELECT word x FROM words WHERE id=?", int(item))
        if not row:  # a colleague was faster
            show(uid, screen(uid, t, lang, int(page or 0)), mid)
            return tr(lang, "removed")
        name = f"{row['x']} (@{item})" if act == "cr" else row["x"]
        show(uid, (tr(lang, "sure_rm", x=esc(name)), [[btn(tr(lang, "b_no_rm"), lst, t, page or 0)],
                                                      [btn(tr(lang, "b_yes_rm"), "cx" if act == "cr" else "wx", t, arg)]]), mid)
    elif act in ("cx", "wx"):
        item, _, page = arg.partition(",")
        if act == "cx":
            show(uid, channels_screen(uid, t, lang, int(page or 0), undo=remove_channel(uid, item)), mid)
        else:
            show(uid, words_screen(uid, t, lang, int(page or 0), undo=remove_word(uid, int(item))), mid)
        return tr(lang, "removed")
    elif act == "rx" and st.get("rm"):
        set_state(uid)
        n = 0
        for w in st["rm"][0]:
            row = db.one("SELECT id FROM words WHERE word=?", w)
            n += bool(row and remove_word(uid, row["id"]))
        n += sum(bool(remove_channel(uid, c)) for c in st["rm"][1])
        show(uid, (tr(lang, "removed_many", n=n), [[btn(tr(lang, "b_history"), "hi", uid, 0)], [btn(tr(lang, "k_menu"), "home", uid)]]), mid)
    elif act == "sp" and arg in SETS:
        show(uid, set_screen(uid, t, lang, arg), mid)
    elif act == "sa" and arg in SETS:
        show(uid, sets_screen(uid, t, lang), mid)
        add_channels(uid, t, ["@" + c for c in SETS[arg] if not db.one("SELECT 1 FROM subs WHERE channel=?", c)] or ["@" + SETS[arg][0]], lang)
    elif act == "cp":
        send_list(uid, ["@" + r["channel"] for r in db.all("SELECT channel FROM subs ORDER BY channel")] if arg == "c" else
                  [r["word"] for r in db.all("SELECT word FROM words WHERE exclude=0 ORDER BY word")])
    elif act == "nv" and arg in ("1", "2", "3"):
        db.run("INSERT OR REPLACE INTO settings VALUES('need',?)", arg)
        show(uid, need_screen(uid, t, lang), mid)
        return tr(lang, "saved")
    elif act == "un":
        e = db.one("SELECT action FROM log WHERE id=?", int(arg))
        ok, res = restore(uid, int(arg), lang)
        if not ok:
            send(uid, res)
            return None
        show(uid, (channels_screen if e["action"] == "-c" else words_screen)(uid, t, lang), mid)
        return tr(lang, "restored")

    elif act == "qs":
        a, z = (None, None) if arg == "off" else map(int, arg.split("-"))
        db.run("UPDATE targets SET quiet_from=?, quiet_to=? WHERE chat_id=?", a, z, t)
        show(uid, quiet_screen(uid, t, lang), mid)
        return tr(lang, "saved")
    elif act == "bk":
        try:
            send_backup()
        except ApiError as e:
            log.warning("backup: %s", e)
            send(uid, tr(lang, "backup_failed"))
    elif act == "iv":
        db.run("INSERT OR REPLACE INTO settings VALUES('interval',?)", str(int(arg)))
        show(uid, interval_screen(uid, t, lang), mid)
        return tr(lang, "saved")
    elif act == "lg":
        show(uid, (tr(lang, "pick_lang"), lang_rows(t, tr(lang, "b_back"))), mid)
    elif act == "ls" and arg in LANGS:
        first = not db.one("SELECT lang_set FROM users WHERE id=?", uid)["lang_set"]
        db.run("UPDATE users SET lang=?, lang_set=1 WHERE id=?", arg, uid)
        if first:
            show(uid, ("✅ " + LANGS[arg], []), mid)
            begin(uid, q["from"].get("first_name", ""), arg)
        else:
            send(uid, "✅ " + LANGS[arg], reply_markup=main_keyboard(arg))
            show(uid, settings_screen(uid, t, arg), mid)

    elif act in ("ua", "ur", "uq"):
        u = db.one("SELECT * FROM users WHERE id=? AND id<>?", int(arg), ADMIN_ID)
        if not u:
            return None
        if act == "uq":
            return show(uid, (tr(lang, "sure_user", who=who(u)),
                              [[btn(tr(lang, "b_yes_rm"), "ur", t, u["id"])], [btn(tr(lang, "b_back"), "us", t)]]), mid) and None
        if act == "ua":
            approve_user(u["id"], u["name"])
            ul = lang_of(u["id"])
            try_send(u["id"], tr(ul, "granted") + "\n\n" + "\n".join(tr(c, "pick_lang") for c in LANGS),
                     reply_markup={"inline_keyboard": lang_rows(u["id"])})
        else:
            db.run("UPDATE users SET status='rejected', state=NULL WHERE id=?", u["id"])
            drop_target(u["id"])
            db.run("UPDATE targets SET owner_id=? WHERE owner_id=?", ADMIN_ID, u["id"])  # the owner takes over their groups
        show(uid, (tr(lang, "approved" if act == "ua" else "rejected", who=who(u)), [[btn(tr(lang, "b_users"), "us", t)]]), mid)

    elif act == "gd":
        g = db.one("SELECT title FROM targets WHERE chat_id=?", t)
        show(uid, (tr(lang, "sure_group", g=esc(g["title"])),
                   [[btn(tr(lang, "b_yes_rm"), "gx", t)], [btn(tr(lang, "b_back"), "home", t)]]), mid)
    elif act == "gx" and t != uid:
        drop_target(t)
        try:
            api("leaveChat", chat_id=t)
        except ApiError as e:
            log.info("leave: %s", e)
        show(uid, groups_screen(uid, uid, lang), mid)
        return tr(lang, "removed")

    elif act in ("tk", "tx", "tf") and st.get("text"):
        show(uid, ("✏️ " + esc(st["text"][:200]), []), mid)
        if act == "tf":
            set_state(uid)
            start_search(uid, st["text"], lang)
        else:
            ok, body = add_words(uid, st["text"], act == "tx", lang)
            after_adding(uid, t, lang, body, "kw" if act == "tk" else "ex") if ok else send(uid, body)
    return None


def take(uid, match_id, lang):
    """A member says "I'll handle it". Everyone sees the name on their copy of the report."""
    m = db.one("SELECT * FROM matches WHERE id=?", match_id)
    if not m:
        return tr(lang, "empty")
    if m["taken_by"] and m["taken_by"] != uid:
        return tr(lang, "taken_by", who=name_of(m["taken_by"]))
    new = None if m["taken_by"] else uid
    if not db.run("UPDATE matches SET taken_by=? WHERE id=? AND taken_by IS ?", new, match_id, m["taken_by"]):
        return tr(lang, "taken_by", who=name_of(db.one("SELECT taken_by FROM matches WHERE id=?", match_id)["taken_by"]))

    def update_copies():
        for d in db.all("SELECT d.*, t.owner_id FROM deliveries d JOIN targets t ON t.chat_id=d.chat_id WHERE d.match_id=? AND d.msg_id IS NOT NULL", match_id):
            now = db.one("SELECT * FROM matches WHERE id=?", match_id)
            try:
                api("editMessageReplyMarkup", chat_id=d["chat_id"], message_id=d["msg_id"], reply_markup=report_buttons(now, lang_of(d["owner_id"])))
            except ApiError as e:
                log.info("report buttons: %s", e)
    threading.Thread(target=update_copies, daemon=True).start()
    return tr(lang, "taken" if new else "released")


def handle(upd):
    if "callback_query" in upd:
        return on_button(upd["callback_query"])
    if "my_chat_member" in upd:
        return on_member(upd["my_chat_member"])
    m = upd.get("message")
    if not m or not m.get("from"):
        return
    if m["chat"]["type"] == "private":
        on_private(m)
    elif m["chat"]["type"] in ("group", "supergroup"):
        on_group(m)


# ---------------------------------------------------------------- start

def self_check():
    """Used by the installer: python3 bot.py --check"""
    ok = True
    try:
        print(f"OK   bot token: @{api('getMe')['username']}")
    except ApiError as e:
        ok = False
        print(f"FAIL bot token: {e}")
    try:
        _, posts = fetch_channel("durov")
        good = any(p["text"] for p in posts)
        ok = ok and good
        print("OK   channel pages can be read" if good else "FAIL channel page opened, but no text was found")
    except ChannelError as e:
        ok = False
        print(f"FAIL channel pages: {e}")
    return ok


def set_profile():
    """Fills the blue Menu button and the text people see before pressing Start."""
    for code in ("", "ru", "uz"):
        lang = code or "en"
        cmds = [{"command": c, "description": tr(lang, "c_" + c)} for c in ("menu", "search", "channels", "keywords", "reports", "team", "history", "settings", "help")]
        api("setMyCommands", commands=cmds, scope={"type": "all_private_chats"}, language_code=code)
        api("setMyCommands", commands=[c for c in cmds if c["command"] == "settings"], scope={"type": "all_group_chats"}, language_code=code)
        api("setMyDescription", description=tr(lang, "about"), language_code=code)


def main():
    global db, archive, ME
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    if not TOKEN or not ADMIN_ID:
        sys.exit("BOT_TOKEN and ADMIN_ID must be set.")
    if "--check" in sys.argv:
        sys.exit(0 if self_check() else 1)
    db = DB(DB_PATH)
    archive = finder.Archive(os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), "posts.db"))
    while True:
        try:
            ME = api("getMe")["username"]
            api("deleteWebhook")
            break
        except ApiError as e:
            if e.code in (401, 404):
                sys.exit("Telegram rejected the bot token.")
            log.warning("start: %s, trying again", e)
            time.sleep(10)
    try:
        set_profile()
    except ApiError as e:
        log.warning("menu texts: %s", e)
    log.info("The bot works: https://t.me/%s", ME)
    threading.Thread(target=checker, daemon=True).start()
    threading.Thread(target=filler, daemon=True).start()
    offset = 0
    while True:
        try:
            updates = _post("getUpdates", json.dumps({"offset": offset, "timeout": 50, "allowed_updates": [
                "message", "callback_query", "my_chat_member"]}).encode(), "application/json", 65, tries=1)
        except ApiError as e:
            if e.code == 409:
                log.error("This bot token is already used by another program. Stop that program, or use a separate bot.")
            else:
                log.warning("getUpdates: %s", e)
            time.sleep(5)
            continue
        for u in updates:
            offset = u["update_id"] + 1
            try:
                handle(u)
            except ApiError as e:
                log.warning("update: %s", e)
            except Exception:
                log.exception("update error")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
