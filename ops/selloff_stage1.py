#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ops/selloff_stage1.py — таблица приёмки этапа 1 модуля «Режим распродажи» (spec/TZ_selloff_mode.md).

По каждому ряду: первая дата, последняя дата, число наблюдений, число пропусков.
Пропуск = торговый день биржи США (календарь — дни, когда есть бар SPY в selloff_quotes) внутри
[первая, последняя] дата ряда, на который у ряда нет значения. Только чтение базы.

    python3 ops/selloff_stage1.py            # таблица в markdown
"""
import pathlib, sqlite3, sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from data.selloff_data import CORE, WATCH_DRAFT   # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parents[1]
DB = ROOT / "storage" / "oracle.db"
CAL = "SPY.US"


def gaps(cal_dates, series_dates):
    """Число торговых дней календаря в пределах ряда, где у ряда нет наблюдения. Чистая функция."""
    s = set(series_dates)
    if not s:
        return None
    lo, hi = min(s), max(s)
    return sum(1 for d in cal_dates if lo <= d <= hi and d not in s)


def main():
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    cal = [r[0] for r in con.execute("SELECT date FROM selloff_quotes WHERE symbol=? ORDER BY date", (CAL,))]
    print("| Ряд | Источник | Первая дата | Последняя дата | Наблюдений | Пропусков (торг. дней) |")
    print("|---|---|---|---|---|---|")
    for sid, in con.execute("SELECT DISTINCT series FROM macro_series ORDER BY series").fetchall():
        ds = [r[0] for r in con.execute("SELECT date FROM macro_series WHERE series=? ORDER BY date", (sid,))]
        print(f"| {sid} | FRED | {ds[0]} | {ds[-1]} | {len(ds)} | {gaps(cal, ds)} |")
    members = {r[0] + ".US" for r in con.execute("SELECT code FROM sp500_membership")}
    for sym, in con.execute("SELECT DISTINCT symbol FROM selloff_quotes ORDER BY symbol").fetchall():
        if sym in members and sym not in CORE and sym not in WATCH_DRAFT:
            continue
        ds = [r[0] for r in con.execute("SELECT date FROM selloff_quotes WHERE symbol=? ORDER BY date", (sym,))]
        print(f"| {sym} | EODHD | {ds[0]} | {ds[-1]} | {len(ds)} | {gaps(cal, ds)} |")
    tot = con.execute("SELECT COUNT(*) FROM sp500_membership").fetchone()[0]
    have = con.execute("SELECT COUNT(DISTINCT symbol) FROM selloff_quotes WHERE symbol IN (SELECT code||'.US' FROM sp500_membership)").fetchone()[0]
    print(f"\nСостав S&P 500 (EODHD): {tot} записей о членстве ({len(members)} тикеров), цены есть у {have} тикеров.")
    print("Число членов индекса на дату по данным состава (без даты входа считаются членами с начала):")
    for d in ["2000-03-01", "2002-10-01", "2008-10-01", "2011-08-01", "2016-02-01", "2018-12-24",
              "2020-03-16", "2022-10-03", "2026-12-01"]:
        n = con.execute("SELECT COUNT(*) FROM sp500_membership WHERE COALESCE(start_date,'0000')<=? "
                        "AND COALESCE(end_date,'9999')>=?", (d, d)).fetchone()[0]
        p = con.execute("SELECT COUNT(DISTINCT q.symbol) FROM sp500_membership m JOIN selloff_quotes q "
                        "ON q.symbol=m.code||'.US' AND q.date=? WHERE COALESCE(m.start_date,'0000')<=? "
                        "AND COALESCE(m.end_date,'9999')>=?", (d, d, d)).fetchone()[0]
        print(f"  {d}: членов {n}, с ценой в этот день {p}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
