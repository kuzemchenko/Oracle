#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""data/fred.py — коннектор FRED (Федеральный резервный банк Сент-Луиса), модуль «Режим распродажи».

ТЗ: spec/TZ_selloff_mode.md (этап 1, источник разрешён владельцем 08.12.2026).
Пишет в storage/oracle.db, таблица macro_series — ОТДЕЛЬНАЯ: общую таблицу quotes не трогаем,
её читают калибровка и подбор бумаг (вывод калибровки обязан остаться байт в байт).
Детерминирован, без LLM. Ключ FRED_API_KEY из .env → официальный интерфейс; без ключа — публичный CSV.
FRED помечает нерабочий день точкой «.» — такие дни НЕ пишем (П8: нет наблюдения ≠ 0).

Запуск (от пользователя oracle):
    python3 data/fred.py                    # все ряды из SERIES
    python3 data/fred.py --series DGS10     # один ряд
    python3 data/fred.py --status
"""
import argparse, datetime, pathlib, sqlite3, sys, time, urllib.parse, urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
DB = ROOT / "storage" / "oracle.db"
URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"

# ряд → что это (для отчёта этапа 1). Пороги здесь НЕ живут.
SERIES = {
    "VIXCLS": "VIX — индекс ожидаемой волатильности S&P 500 (закрытие), CBOE через FRED",
    "BAMLH0A0HYM2": "HY OAS — спред высокодоходных облигаций США, ICE BofA, % (FRED отдаёт только ~3 года)",
    "DGS10": "Доходность 10-летних казначейских бумаг США, %",
    "BAA10Y": "КАНДИДАТ-ЗАМЕНА HY OAS: спред корп. облигаций Moody's Baa к 10-летним, % (длинная история)",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS macro_series (
    series      TEXT NOT NULL,
    date        TEXT NOT NULL,      -- ISO YYYY-MM-DD
    value       REAL NOT NULL,
    source      TEXT DEFAULT 'fred',
    fetched_at  TEXT,
    PRIMARY KEY (series, date)
);
"""


def db_connect(path=DB):
    con = sqlite3.connect(path, timeout=60)
    con.executescript(SCHEMA)
    return con


def parse_csv(text):
    """CSV FRED → [(date, value)]; «.» и пустые значения пропускаются. Чистая функция (тест)."""
    lines = text.strip().splitlines()
    if not lines or "," not in lines[0]:
        raise ValueError(f"не CSV FRED: {text[:80]!r}")
    out = []
    for ln in lines[1:]:
        parts = ln.strip().split(",")
        if len(parts) < 2:
            continue
        d, v = parts[0][:10], parts[1].strip()
        try:
            datetime.date.fromisoformat(d)
            out.append((d, float(v)))
        except ValueError:
            continue
    return out


API = ("https://api.stlouisfed.org/fred/series/observations?series_id={sid}"
       "&api_key={key}&file_type=json")


def parse_api(obj):
    """JSON официального интерфейса FRED → [(date, value)]; «.» пропускается. Чистая функция (тест)."""
    if "observations" not in obj:
        raise ValueError(f"FRED API: {obj.get('error_message', 'нет observations')}")
    out = []
    for o in obj["observations"]:
        try:
            datetime.date.fromisoformat(o["date"])
            out.append((o["date"], float(o["value"])))
        except (KeyError, ValueError, TypeError):
            continue
    return out


def fetch(sid, tries=3):
    """С ключом FRED_API_KEY (из .env) — официальный интерфейс; без ключа или при его сбое —
    публичная выгрузка CSV. Ключ в текст ошибок и логи не попадает."""
    import json, os
    key = os.environ.get("FRED_API_KEY")
    if key:
        for k in range(tries):
            try:
                url = API.format(sid=urllib.parse.quote(sid), key=urllib.parse.quote(key))
                with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "oracle/1.0"}),
                                            timeout=60) as r:
                    return parse_api(json.loads(r.read().decode("utf-8", "ignore")))
            except Exception:                        # noqa: BLE001 — падаем на CSV ниже
                time.sleep(2 ** (k + 1))
    err = None
    for k in range(tries):
        try:
            req = urllib.request.Request(URL.format(sid=urllib.parse.quote(sid)),
                                         headers={"User-Agent": "oracle/1.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                return parse_csv(r.read().decode("utf-8", "ignore"))
        except Exception as e:                       # noqa: BLE001 — сеть FRED рвётся; повтор
            err = e
            time.sleep(2 ** (k + 1))
    raise RuntimeError(f"FRED {sid}: {err}")


def upsert(con, sid, rows):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    con.executemany("INSERT OR REPLACE INTO macro_series(series,date,value,source,fetched_at) "
                    "VALUES (?,?,?,'fred',?)", [(sid, d, v, now) for d, v in rows])
    con.commit()
    return len(rows)


def status(con):
    return con.execute("SELECT series, MIN(date), MAX(date), COUNT(*) FROM macro_series "
                       "GROUP BY series ORDER BY series").fetchall()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--series", action="append")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    con = db_connect()
    if a.status:
        for r in status(con):
            print(*r, sep="\t")
        return 0
    bad = 0
    for sid in a.series or list(SERIES):
        try:
            n = upsert(con, sid, fetch(sid))
            print(f"{sid}: {n} наблюдений")
        except Exception as e:                       # noqa: BLE001 — П8: честно «не достал»
            bad += 1
            print(f"{sid}: НЕ ДОСТАЛ — {e}", file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
