"""Search in all posts of the team's channels: the archive, and all versions of a word.

Every word is turned into one simple form, so different alphabets and spellings meet:
мошина, moshina, moşina -> moshina;  ўлчов, o'lchov, ölçov, olchov -> olchov."""
import functools
import os
import re
import sqlite3
import threading
import time

import words

KEEP_DAYS = 180
MAX_FOUND = 3000
APOS = "'ʻʼ‘’`´"
WORD = re.compile(rf"[^\W_]+(?:[{APOS}]+[^\W_]+)*")
_CYR = dict(zip("абвгдежзийклмнопрстуфхцчшщъыьэюяўқғҳё",
                "a b v g d e j z i y k l m n o p r s t u f h ts ch sh sh _ i _ e yu ya o q g h yo".split()))
_MAP = {ord(k): v.replace("_", "") for k, v in _CYR.items()}
_MAP.update({ord(k): v for k, v in {"ş": "sh", "ç": "ch", "ö": "o", "ó": "o", "ğ": "g", "ı": "i", "x": "h", "w": "v", **{c: "" for c in APOS}}.items()})


@functools.lru_cache(200000)
def simple(word):
    return word.lower().replace("\u0307", "").translate(_MAP).replace("ts", "s").replace("ye", "e")


def simple_text(text):
    return " ".join(filter(None, (simple(w) for w in WORD.findall(text))))


# ---------------------------------------------------------------- alphabets

_TO_CYR = [("o'", "ў"), ("g'", "ғ"), ("sh", "ш"), ("ch", "ч"), ("yo", "ё"), ("yu", "ю"), ("ya", "я"), ("ye", "е"), ("ts", "ц")]
_ONE_CYR = str.maketrans("abdefghijklmnopqrstuvxyz'", "абдефгҳижклмнопқрстувхйзъ")
_TO_LAT = {**{k: v for k, v in _CYR.items() if v != "_"}, "х": "x", "ў": "o'", "ғ": "g'", "ц": "s", "ъ": "", "ь": ""}


def tidy(s):
    s = re.sub(rf"[{APOS}]", "'", s.lower().replace("\u0307", ""))
    for a, b in (("ş", "sh"), ("ç", "ch"), ("ö", "o'"), ("ó", "o'"), ("ğ", "g'")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()


def is_cyr(s):
    return bool(re.search(r"[а-яёўқғҳ]", s.lower()))


def foreign(s):
    """Looks like an English word: Uzbek has no w and no c without h."""
    return bool(re.search(r"w|c(?!h)", s.lower())) and not is_cyr(s)


def to_cyr(s):
    s = tidy(s)
    if is_cyr(s):
        return s
    s = re.sub(r"\be", "э", s)
    for a, b in _TO_CYR:
        s = s.replace(a, b)
    return s.translate(_ONE_CYR)


def to_lat(s):
    return "".join(_TO_LAT.get(c, c) for c in s.lower())


def new_spelling(s):
    for a, b in (("sh", "ş"), ("ch", "ç"), ("o'", "ö"), ("g'", "ğ")):
        s = s.replace(a, b)
    return s


def forms(text, english=False):
    """How to write one word: [as is, the other alphabet, the new Uzbek spelling]."""
    t = tidy(text)
    if english or foreign(t):
        return [t]
    lat, cyr = (to_lat(t), t) if is_cyr(t) else (t, to_cyr(t))
    return list(dict.fromkeys([t, lat, cyr, new_spelling(lat)]))


# ---------------------------------------------------------------- dictionary

def dict_key(s):
    """The same key for машина, машины, mashina and the common mistake moshina."""
    return " ".join(w.replace("o", "a").rstrip("aeiuy") if len(w) > 3 else w for w in simple_text(s).split())


@functools.lru_cache(1)
def _dictionary():
    d = {}
    for g in words.groups():
        for w, _ in g:
            d.setdefault(dict_key(w), []).append(g)
    return d


def from_dictionary(s):
    """Other names of the word: [(word, language)]. A word can be in several groups."""
    return list(dict.fromkeys(x for g in _dictionary().get(dict_key(s), []) for x in g))


# ---------------------------------------------------------------- endings

_SHORT = r"(?:e?s|(?:lar|ler|ni|ning|ga|ka|qa|da|dan)\w{0,8}|i|si|sini|sida|im|a|u|e|ov|am|ami|ah|iy|om)?"
_LONG = r"(?:e?s|(?:lar|ler|ni|ga|ka|qa|da|si|im|ing|li|chi|siz|lash|ch)\w{0,10}|[aeiouy]\w{0,3}|m)?"


_ADJ = re.compile(r"(\w{4,})(?:iy|oy|aya|oe|ie)$")  # технический -> технического, техническая


def _stem(w):
    """The part of a word which all its forms begin with."""
    m = _ADJ.match(w)
    return m.group(1) if m else w[:-1] if len(w) > 4 and w[-1] in "aeiou" else w


def _token(w):
    if len(w) <= 4:
        return re.escape(w) + _SHORT
    if _ADJ.match(w):
        return rf"(?:{re.escape(w)}{_LONG}|{re.escape(_stem(w))}(?:iy|oy|aya|oe|ie|iya|iyu|ogo|omu|im|imi|ih|uyu|om|ey|ego|emu|yu))"
    ending = r"\w{0,10}" if len(w) >= 7 else _LONG
    if w[-1] in "aeiou":  # машина -> машин, машины, машиной
        return rf"(?:{re.escape(w)}{ending}|{re.escape(w[:-1])}(?:[aeiouy]\w{{0,2}})?)"
    return re.escape(w) + ending


def pattern(versions):
    """One expression for all versions of a word or a phrase, for simple text."""
    alts = [" ".join(_token(w) for w in simple_text(v).split()) for v in versions]
    return re.compile(r"(?<!\w)(?:" + "|".join(a for a in alts if a) + r")(?!\w)")


def _fts(v):
    return " AND ".join(f'"{_stem(w)}"*' for w in simple_text(v).split())


def spans(text, versions_list):
    """Places of the found words in the original text."""
    marks = [(m.start(), m.end(), simple(m.group())) for m in WORD.finditer(text)]
    marks = [m for m in marks if m[2]]
    line, at = "", {}
    for i, (_, _, s) in enumerate(marks):
        at[len(line)] = i
        line += s + " "
    out = []
    for vs in versions_list:
        for m in pattern(vs).finditer(line):
            first = at[m.start()]
            out.append((marks[first][0], marks[first + m.group().count(" ")][1]))
    return sorted(set(out))


# ---------------------------------------------------------------- archive

class Archive:
    """All posts of the channels, in a separate file. It can be deleted: the bot fills it again."""

    def __init__(self, path):
        self.lock = threading.RLock()
        self.con = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.executescript("""
        CREATE TABLE IF NOT EXISTS posts(id INTEGER PRIMARY KEY, channel TEXT, post_id INTEGER, title TEXT, posted TEXT,
            body TEXT, added INTEGER, UNIQUE(channel, post_id));
        CREATE INDEX IF NOT EXISTS posts_added ON posts(added);
        CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(body);
        CREATE TABLE IF NOT EXISTS filled(channel TEXT PRIMARY KEY, at INTEGER);
        CREATE TABLE IF NOT EXISTS searches(id INTEGER PRIMARY KEY, uid INTEGER, spec TEXT, ids TEXT, created INTEGER);
        CREATE TABLE IF NOT EXISTS translations(word TEXT PRIMARY KEY, result TEXT);
        """)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

    def all(self, q, *a):
        with self.lock:
            return self.con.execute(q, a).fetchall()

    def one(self, q, *a):
        with self.lock:
            return self.con.execute(q, a).fetchone()

    def run(self, q, *a):
        with self.lock:
            return self.con.execute(q, a).rowcount

    def save(self, channel, title, posts):
        """Adds posts, skips known ones. Returns how many are new."""
        rows = [(p["id"], p["date"], p["text"], simple_text(p["text"])) for p in posts if p["text"]]
        new, now = 0, int(time.time())
        with self.lock:
            self.con.execute("BEGIN")
            try:
                for pid, date, body, plain in rows:
                    c = self.con.execute("INSERT OR IGNORE INTO posts(channel,post_id,title,posted,body,added) VALUES(?,?,?,?,?,?)",
                                         (channel, pid, title or channel, date, body, now))
                    if c.rowcount:
                        self.con.execute("INSERT INTO fts(rowid,body) VALUES(?,?)", (c.lastrowid, plain))
                        new += 1
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise
        return new

    def clean(self):
        old = int(time.time()) - KEEP_DAYS * 86400
        with self.lock:
            self.con.execute("BEGIN")
            try:
                self.con.execute("DELETE FROM fts WHERE rowid IN (SELECT id FROM posts WHERE added<?)", (old,))
                self.con.execute("DELETE FROM posts WHERE added<?", (old,))
                self.con.execute("DELETE FROM searches WHERE created<?", (int(time.time()) - 7 * 86400,))
                self.con.execute("COMMIT")
            except Exception:
                self.con.execute("ROLLBACK")
                raise

    def has(self, text):
        """Is the word met in the posts at least twice? Used to accept a changed spelling."""
        return len(self.all("SELECT rowid FROM fts WHERE fts MATCH ? LIMIT 2",
                            " AND ".join(f'"{w}"*' for w in simple_text(text).split()))) > 1

    def find(self, versions_list, any_word=False, channels=None):
        """versions_list: for every searched word, its versions. Returns ids of posts, newest first."""
        parts = ["(" + " OR ".join(f"({_fts(v)})" for v in vs if simple_text(v)) + ")" for vs in versions_list]
        q = (" OR " if any_word else " AND ").join(p for p in parts if p != "()")
        if not q:
            return []
        rows = self.all("SELECT p.id, p.channel, f.body FROM fts f JOIN posts p ON p.id=f.rowid WHERE fts MATCH ? "
                        "ORDER BY p.posted DESC LIMIT ?", q, MAX_FOUND * 2)
        pats, test = [pattern(vs) for vs in versions_list], any if any_word else all
        return [r["id"] for r in rows if (channels is None or r["channel"] in channels) and test(p.search(r["body"]) for p in pats)][:MAX_FOUND]


def other_vowels(word, archive):
    """moshina -> mashina: a and o are often mixed up. Only spellings which really occur in the posts."""
    s, out = simple_text(word), []
    if len(s) < 5 or foreign(word):
        return out
    t = tidy(word)
    a, o = ("а", "о") if is_cyr(t) else ("a", "o")
    for i, c in enumerate(t):
        if c in (a, o) and t[i + 1:i + 2].isalpha():  # not the last letter: that is an ending
            v = t[:i] + (o if c == a else a) + t[i + 1:]
            if archive.has(v):
                out.append(v)
    return out
