#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ops/autopilot_journal.py — журнал автопилота «Идея дня» и сверка (ТЗ docs/TZ_autopilot_idea_dnya.md, этап 1).

journal/autopilot.jsonl — ОТДЕЛЬНЫЙ трек: в счёт 270 (§11) не идёт. Только дозапись, hash-цепочка + внешний якорь
(mathlib.sealing.append_chained — тот же механизм, что у outcomes.jsonl), защита хуком guard_journal.
Типы событий (поле «тип»):
  ставка — решение дня (shadow=true — «тень»: прошла разведку, но не выбрана); печать ДО отправки карточки;
  день   — итог дня: ставка / без ставки / сбой (сбой не маскируется);
  вход   — цена входа = закрытие ближайшей сессии ПОСЛЕ печати (mathlib.autopilot.entry_bar);
  исход  — цель / выход / срок по закрытиям после входа (mathlib.autopilot.resolve).
Запечатанную запись изменить нельзя: любая правка ломает цепочку (verify), усечение — якорь.

    python3 ops/autopilot_journal.py resolve     # входы + исходы (зовёт и run.py --mode resolve)
    python3 ops/autopilot_journal.py verify
    python3 ops/autopilot_journal.py open
"""
import argparse
import datetime as _dt
import json
import os
import pathlib
import sqlite3
import sys
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mathlib import autopilot as A        # noqa: E402
from mathlib import sealing as SEAL       # noqa: E402

JOURNAL = ROOT / "journal" / "autopilot.jsonl"
DB = ROOT / "storage" / "oracle.db"
HASH, PREV = "rec_hash", "prev_rec_hash"


# ───────────────────────────────────────────────── запись/чтение
def read(path=None):
    """Снимок журнала ПОД ЛОКОМ записи, с дозавершением оборванной записи (ревью Codex р.5: параллельная дозапись
    между восстановлением и чтением давала JSONDecodeError)."""
    p = pathlib.Path(path or JOURNAL)
    if not p.exists():
        return []
    with SEAL._locked(p):
        _recover_intent(p)
        text = p.read_text(encoding="utf-8")
    return [json.loads(ln) for ln in text.split("\n") if ln.strip()]      # только \n — не U+2028 и т.п.


class JournalBroken(RuntimeError):
    """Журнал не сходится с цепочкой или якорем — запись остановлена (иначе якорь «узаконит» усечение)."""


def _intent_path(p):
    return pathlib.Path(str(p) + ".intent.json")


def _recover_intent(p):
    """Обрыв посреди записи (ревью Codex р.2–3). Намерение хранит прежнюю границу файла и ПОЛНУЮ новую строку:
    - после границы ровно эта строка — дописываем якорь (запись состоялась);
    - после границы начало этой строки (оборванная запись) — возвращаем файл к прежней границе (запись не состоялась);
    - после границы ничего — снимаем намерение; что-то иное — не трогаем (проверка цепочки/якоря откажет)."""
    ip = _intent_path(p)
    if not ip.exists():
        return
    try:
        intent = json.loads(ip.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if "size" not in intent or "line" not in intent:
        # намерение прежнего формата (только число строк и hash): дозаписать якорь, если журнал ровно совпадает
        try:
            recs = SEAL.read_predictions(p)
        except ValueError:
            return
        if len(recs) == intent.get("count") and recs and recs[-1].get(HASH) == intent.get("last_hash"):
            if SEAL.verify_chain(p, hash_field=HASH, prev_field=PREV, require_hash=True)[0]:
                SEAL._write_anchor(p, intent["count"], intent["last_hash"])
                ip.unlink()
        elif len(recs) == intent.get("count", 0) - 1:
            ip.unlink()
        return
    try:
        size0, line = int(intent["size"]), intent["line"].encode("utf-8")
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    size = p.stat().st_size if p.exists() else 0
    if size == size0:
        ip.unlink()
        return
    with open(p, "rb") as f:
        f.seek(size0)
        tail = f.read()
    if tail == line:
        SEAL._write_anchor(p, intent["count"], intent["last_hash"])
        ip.unlink()
    elif line.startswith(tail):
        with open(p, "r+b") as f:
            f.truncate(size0)
        ip.unlink()


def recover(path=None):
    """Дозавершить оборванную запись ПОД ЛОКОМ — вызывается до первого чтения журнала (ревью Codex р.4)."""
    p = pathlib.Path(path or JOURNAL)
    if not _intent_path(p).exists():
        return
    with SEAL._locked(p):
        _recover_intent(p)


_LINE_BREAKS = {"\u2028": "\\u2028", "\u2029": "\\u2029", "\x85": "\\u0085", "\x0b": "\\u000b",
                "\x0c": "\\u000c", "\x1c": "\\u001c", "\x1d": "\\u001d", "\x1e": "\\u001e"}


def _safe_line(rec):
    """JSON-строка без символов, которые splitlines() принимает за конец строки (U+2028 в заголовке новости делил
    запись надвое — ревью Codex р.6). Экранирование — та же JSON-строка: содержимое и hash записи не меняются."""
    line = json.dumps(rec, ensure_ascii=False)
    for ch, esc in _LINE_BREAKS.items():
        line = line.replace(ch, esc)
    return line + "\n"


def append(rec, path=None, unique=None):
    """Единственный путь записи. ПОД ЛОКОМ: (1) дозавершить оборванное намерение, (2) проверить цепочку и прежний
    якорь (ревью Codex: без этого потерянный хвост узаконивался), (3) объявить намерение (ожидаемые число строк и
    hash), (4) дописать строку, (5) обновить якорь, (6) снять намерение."""
    p = pathlib.Path(path or JOURNAL)
    rec = dict(rec)
    rec.setdefault("ts", SEAL.now_utc_iso())
    rec.pop(HASH, None)
    with SEAL._locked(p):
        _recover_intent(p)
        ok_chain, bad = SEAL.verify_chain(p, hash_field=HASH, prev_field=PREV, require_hash=True)
        ok_anchor, why = SEAL.verify_anchor(p, hash_field=HASH)
        if not (ok_chain and ok_anchor):
            raise JournalBroken(f"журнал автопилота повреждён: битые {bad}, якорь: {why} — запись остановлена")
        recs = SEAL.read_predictions(p)
        if unique and any(all(r.get(k) == rec.get(k) for k in unique) for r in recs):
            return None                           # такая запись уже есть (параллельная сверка) — второй не будет
        rec[PREV] = (recs[-1].get(HASH) if recs else None) or SEAL.GENESIS_PREV_HASH
        rec[HASH] = SEAL._content_hash(rec, HASH)
        ip = _intent_path(p)
        tmp = ip.with_suffix(".tmp")
        line = _safe_line(rec)
        p.parent.mkdir(parents=True, exist_ok=True)
        size0 = p.stat().st_size if p.exists() else 0
        tmp.write_text(json.dumps({"count": len(recs) + 1, "last_hash": rec[HASH], "size": size0, "line": line},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, ip)
        with open(p, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())
        SEAL._write_anchor(p, len(recs) + 1, rec[HASH])
        ip.unlink()
    return rec


def verify(path=None):
    p = pathlib.Path(path or JOURNAL)
    recover(p)
    ok_chain, bad = SEAL.verify_chain(p, hash_field=HASH, prev_field=PREV, require_hash=True)
    ok_anchor, why = SEAL.verify_anchor(p, hash_field=HASH)
    return {"ok": ok_chain and ok_anchor, "битые": bad, "якорь": why}


def bet_id(day, symbol, direction, shadow=False):
    return f"ap_{day}_{symbol}_{'L' if direction == A.LONG else 'S'}{'_t' if shadow else ''}"


def seal_bet(bet, path=None):
    """Печать ставки (или тени). Обязательные поля проверяет код — П8: без выдумок, без пропусков."""
    need = ("id", "дата", "бумага", "направление", "W", "L", "c", "p", "E", "отношение", "срок_дней",
            "оценка", "слово", "ступень", "круг")
    miss = [k for k in need if bet.get(k) is None]
    if miss:
        raise ValueError(f"ставка без полей {miss} — печать запрещена")
    if bet["E"] <= 0 and not bet.get("shadow"):
        raise ValueError("ставка с отрицательным ожиданием не записывается даже на бумагу (ТЗ)")
    ids = {r.get("id") for r in read(path) if r.get("тип") == "ставка"}
    if bet["id"] in ids:
        raise ValueError(f"ставка {bet['id']} уже запечатана")
    return append({"тип": "ставка", "shadow": bool(bet.get("shadow")), **bet}, path)


def seal_day(day, status, **fields):
    path = fields.pop("path", None)
    if status not in ("ставка", "без ставки", "сбой"):
        raise ValueError(status)
    return append({"тип": "день", "дата": day, "статус": status, **fields}, path)


def state(path=None):
    """Свёртка событий: {id: {ставка, вход, исход}} + дни. Сначала — дозавершение оборванной записи."""
    recover(path)
    bets, days = {}, {}
    for r in read(path):
        t = r.get("тип")
        if t == "ставка":
            bets[r["id"]] = {"ставка": r, "вход": None, "исход": None}
        elif t in ("вход", "исход") and r.get("ref") in bets:
            bets[r["ref"]][t] = r
        elif t == "день":
            days[r["дата"]] = r
    return bets, days


def open_bets(path=None, include_shadow=False):
    bets, _ = state(path)
    return [b for b in bets.values() if b["исход"] is None and (include_shadow or not b["ставка"].get("shadow"))]


# ───────────────────────────────────────────────── цены
def db_closes(symbol, since=None, db=None):
    """[(дата, close)] из общей таблицы quotes (только чтение)."""
    p = pathlib.Path(db or DB)
    if not p.exists():
        return []
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
    try:
        # сырое закрытие и скорректированное: барьеры — по сырым ценам, поправка только на сплит (ревью Codex р.7–8)
        q = "SELECT date, close, adjusted_close FROM quotes WHERE symbol=? AND close IS NOT NULL"
        args = [symbol]
        if since:
            q += " AND date>=?"
            args.append(since)
        return [(d, float(c), (float(a) if a is not None else None))
                for d, c, a in con.execute(q + " ORDER BY date", args)]
    finally:
        con.close()


def eodhd_closes(symbol, since):
    """Запасной путь для бумаг вне базы: EODHD напрямую, без записи в quotes (калибровка не меняется)."""
    key = os.environ.get("EODHD_API_KEY")
    if not key:
        return []
    url = (f"https://eodhd.com/api/eod/{urllib.parse.quote(symbol)}?"
           + urllib.parse.urlencode({"api_token": key, "fmt": "json", "from": since}))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "oracle/1.0"}), timeout=60) as r:
            rows = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:                                   # noqa: BLE001 — П8: нет данных, а не выдумка
        return []
    return [(x["date"], float(x["close"]),
             float(x["adjusted_close"]) if x.get("adjusted_close") is not None else None)
            for x in rows if x.get("close") is not None]


def closes(symbol, since, fetch=None):
    """База, а если в базе нет свежих дат — EODHD. fetch — подмена для тестов."""
    if fetch is not None:
        return fetch(symbol, since)
    rows = db_closes(symbol, since)
    if not rows or rows[-1][0] < (_dt.date.today() - _dt.timedelta(days=4)).isoformat():
        ext = eodhd_closes(symbol, since)
        if ext and (not rows or ext[-1][0] > rows[-1][0]):
            return ext
    return rows


def _half_days():
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "autopilot.yaml").read_text(encoding="utf-8")) or {}
        return list((cfg.get("schedule") or {}).get("nyse_half_days") or [])
    except (OSError, ValueError):
        return []


# ───────────────────────────────────────────────── сверка
class CalendarUnavailable(RuntimeError):
    """Календарь сессий не прочитан — сверка откладывается (не подставляем обычные будни: ревью Codex р.7)."""


def _calendar():
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "autopilot.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, ValueError) as e:
        raise CalendarUnavailable(str(e)) from e
    sch = cfg.get("schedule") or {}
    if not sch.get("nyse_holidays"):
        raise CalendarUnavailable("нет списка праздников NYSE")
    hol = set(sch.get("nyse_holidays") or [])
    wd = set(sch.get("weekdays") or [1, 2, 3, 4, 5])

    def trading(d):
        return _dt.date.fromisoformat(d).isoweekday() in wd and d not in hol
    return trading, list(sch.get("nyse_half_days") or [])


def _sessions_after(day, n, trading):
    out, d = [], _dt.date.fromisoformat(day)
    while len(out) < n:
        d += _dt.timedelta(days=1)
        if trading(d.isoformat()):
            out.append(d.isoformat())
    return out


ADJ_DRIFT_UNKNOWN = 0.03   # список сплитов НЕ получен: сдвиг шкалы больше 3% (не обычный дивиденд) — ждём


def _pos(x):
    return x is not None and x == x and x > 0


def eodhd_splits(symbol, since):
    """Датированные сплиты EODHD: [(дата, коэффициент)] (4:1 → 4.0). None — не удалось узнать (сеть/ключ)."""
    key = os.environ.get("EODHD_API_KEY")
    if not key:
        return None
    url = (f"https://eodhd.com/api/splits/{urllib.parse.quote(symbol)}?"
           + urllib.parse.urlencode({"api_token": key, "fmt": "json", "from": since}))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "oracle/1.0"}), timeout=60) as r:
            rows = json.loads(r.read().decode("utf-8", "ignore"))
        out = []
        for x in rows:
            a, b = str(x["split"]).split("/")
            out.append((x["date"], float(a) / float(b)))
        return out
    except Exception:                                   # noqa: BLE001 — сплиты неизвестны: решит проверка по ценам
        return None


def comparable(full, entry_day, days, splits):
    """Сырые закрытия дней ПО ПОРЯДКУ в единицах входа.
    - Список датированных сплитов EODHD получен (splits — список, может быть пустым): цена дня × коэффициенты сплитов
      после входа; дивиденды любого размера барьеры не двигают (ревью Codex р.10: спецдивиденд вешал ставку).
    - Список НЕ получен (splits is None): принимаем день, только если шкала сырой/скорректированной цены сдвинулась
      не больше чем на 3% (обычный дивиденд); иначе — возможен неизвестный сплит, ждём (р.10: сплит 11:10).
    Возвращает список до первого дня, который сопоставить нельзя (ранний исход этим не скрывается)."""
    e = full.get(entry_day)
    if not e or not _pos(e[0]):
        return []
    out = []
    for d in days:
        c, a = full[d]
        if not _pos(c):
            break
        f = 1.0
        for sd, ratio in (splits or []):
            if entry_day < sd <= d:
                f *= ratio
        if splits is None:
            if not (_pos(a) and _pos(e[1])):
                break                                     # ни списка сплитов, ни скорректированных цен — шкалу не сверить
            k = (c / a) / (e[0] / e[1])
            if abs(k - 1.0) > ADJ_DRIFT_UNKNOWN:
                break                                     # возможен неизвестный сплит — ждём
        out.append((d, c * f))
    return out


def resolve_all(path=None, fetch=None, log=print, splits_fetch=None):
    """Входы и исходы для всех незакрытых ставок и теней. Вход — закрытие ИМЕННО обещанной сессии (первая сессия
    после печати по календарю NYSE): нет её бара — ждём, а не берём следующий (ревью Codex р.6). Исход — только по
    непрерывной последовательности сессий: пробел в данных — ждём. Одна запись вход/исход на ставку (под локом)."""
    try:
        trading, half = _calendar()
    except CalendarUnavailable as e:
        log(f"автопилот: сверка отложена — календарь сессий недоступен ({e})")
        return {"входов": 0, "исходов": 0}
    bets, _ = state(path)
    n_in = n_out = 0
    for bid, b in bets.items():
        st = b["ставка"]
        if b["исход"] is not None:
            continue
        full = {r[0]: (float(r[1]), (r[2] if len(r) > 2 else float(r[1]))) for r in closes(st["бумага"], st["дата"], fetch=fetch)}
        bars = {d: v[0] for d, v in full.items()}
        ent = b["вход"]
        if ent is None:
            sess = st.get("сессия_входа") or A.entry_session(st["ts"], trading, half)
            if not sess or sess not in bars or not _pos(bars[sess]):
                continue                                 # цена входа должна быть конечной и положительной (р.10)
            lv = A.levels(st, bars[sess])
            ent = append({"тип": "вход", "ref": bid, "дата_входа": sess, "цена_входа": bars[sess], **lv}, path,
                         unique=("тип", "ref"))
            if ent is None:
                continue
            n_in += 1
        need = _sessions_after(ent["дата_входа"], int(st["срок_дней"]), trading)
        seq = []
        for d in need:
            if d not in bars:
                break                                    # пробел в данных: дальше не судим, ждём
            seq.append((d, bars[d]))
        # барьеры — по СЫРЫМ закрытиям против ЗАПИСАННЫХ уровней (дивиденд не двигает цель); сплит — по датированным
        # событиям EODHD; дни — по порядку, до первого несопоставимого
        sp = (splits_fetch or (eodhd_splits if fetch is None else (lambda s_, since: [])))(st["бумага"], ent["дата_входа"])
        comp = comparable(full, ent["дата_входа"], [d for d, _c in seq], sp)
        out = A.resolve(st, float(ent["цена_входа"]), comp, horizon_days=int(st["срок_дней"]),
                        levels={"цель": ent.get("цель"), "выход": ent.get("выход")} if ent.get("цель") is not None else None)
        if out:
            if append({"тип": "исход", "ref": bid, **out}, path, unique=("тип", "ref")) is not None:
                n_out += 1
    log(f"автопилот: входов {n_in}, исходов {n_out}")
    return {"входов": n_in, "исходов": n_out}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["resolve", "verify", "open"])
    a = ap.parse_args(argv)
    if a.cmd == "resolve":
        v = verify()
        if not v["ok"] and JOURNAL.exists():
            print("журнал автопилота повреждён — сверка остановлена:", v, file=sys.stderr)
            return 3
        resolve_all()
    elif a.cmd == "verify":
        print(json.dumps(verify(), ensure_ascii=False))
    else:
        for b in open_bets():
            s = b["ставка"]
            print(s["id"], s["бумага"], s["направление"], s.get("оценка"), (b["вход"] or {}).get("цена_входа"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
