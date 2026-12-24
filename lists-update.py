"""One-time change of the team's keywords (23.12.2026). update-server.command runs it on the server.
Makes a backup first, writes every change to the bot's History and never runs twice."""
import sys
import time

sys.path.insert(0, "/opt/channel-monitor")
import bot  # noqa: E402

NAME = "lists-2026-12-23"
REMOVE = """akkreditas, akkreditatsiya, markirovka, metrologiya, standartlar institut, standartlashtirish, standartlaş,
tbtinfo, texnik qo'mita, texnik qömita, texnik reglament, uztest, аккредитац, маркировк, межгосударственный стандарт,
метролог, сертификац, стандартизац, стандартлар институт, стандартлашт"""
ADD = """muvofiqlik deklaratsiya, muvofiqlikni tasdiqla, sertifikatlashtirish organ, majburiy sertifikat,
akkreditatsiya guvohnoma, akkreditatsiya soha, metrologik attestatsiya, metrologik qiyosla, metrologik ta'minot,
metrologik nazorat, o'lchov vosita, o'lchash vosita, o'lchovlar birlig, o'z dst, davlat standart,
umumiy texnik reglament, texnik reglament talab, savdodagi texnik to'siq, sinov bayonnoma, sifat menejmenti tizim,
мувофиқлик декларация, мувофиқликни тасдиқла, сертификатлаштириш орган, мажбурий сертификат,
аккредитация гувоҳнома, аккредитация соҳа, метрологик аттестация, метрологик қиёсла, метрологик таъминот,
метрологик назорат, ўлчов восита, ўлчаш восита, ўлчовлар бирлиг, давлат стандарт, умумий техник регламент,
савдодаги техник тўсиқ, синов баённома, сифат менежменти тизим,
декларирование соответств, декларирования соответств, деклараций о соответств, орган по сертификации,
органа по сертификации, органов по сертификации, органы по сертификации, обязательной сертификац,
обязательная сертификац, схемы сертификац, схемы декларирован, аттестат аккредитац, области аккредитац,
испытательная лаборатор, испытательной лаборатор, испытательных лаборатор, протоколов испытан, протоколы испытан,
метрологическая аттестац, метрологической аттестац, средств измерен, единства измерен, межгосударственных стандарт,
требованиям технических регламент, единый знак обращения, единого знака обращения, единым знаком обращения,
17025, 17065"""


def items(text):
    return [w.strip() for w in text.replace("\n", " ").split(",") if w.strip()]


def main():
    db = bot.db = bot.DB(sys.argv[1])
    if db.one("SELECT 1 FROM settings WHERE name=?", NAME):
        print("The keyword list was already updated before. Nothing to do.")
        return
    db.backup("before-" + NAME + time.strftime("-%H%M%S"))
    out = [w for w in map(bot.clean_word, items(REMOVE))
           for r in [db.one("SELECT id FROM words WHERE word=? AND exclude=0", w)] if r and bot.remove_word(bot.ADMIN_ID, r["id"])]
    new, bad = 0, []
    for w in map(bot.clean_word, items(ADD)):
        if not db.one("SELECT 1 FROM words WHERE word=?", w):
            ok, _ = bot.add_word(bot.ADMIN_ID, w, False, "en")
            new += ok
            if not ok:
                bad.append(w)
    db.run("INSERT OR REPLACE INTO settings VALUES('need','2')")
    db.run("INSERT INTO settings VALUES(?,?)", NAME, str(int(time.time())))
    print(f"KEYWORDS: removed {len(out)}, added {new}, not added {len(bad)}, total now",
          db.one("SELECT count(*) n FROM words WHERE exclude=0")["n"])
    print("RULE: a post needs at least 2 different keywords.")


if __name__ == "__main__":
    main()
