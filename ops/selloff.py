#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ops/selloff.py — сборка «Режима распродажи» из базы (spec/TZ_selloff_mode.md, этап 2).

Читает ТОЛЬКО таблицы модуля (selloff_quotes, macro_series, sp500_membership, selloff_fundamentals),
считает индикаторы mathlib/selloff.py в обоих вариантах порогов (фиксированные / процентильные)
и состояние рынка. Ничего не шлёт и никуда не пишет, кроме явно запрошенного файла --csv.

Варианты (открытые вопросы к владельцу 08.12 — считаем оба, сравнение на этапе 3):
  --credit hy|baa       индикатор 3: HY OAS (FRED, только с 12.2023) | BAA10Y (с 1986, только процентили)
  --breadth members|sectors   индикатор 4: исторический состав S&P 500 (неполный до ~2011) | 9 отраслевых фондов

    python3 ops/selloff.py today
    python3 ops/selloff.py today --credit baa --breadth sectors
    python3 ops/selloff.py history --csv путь.csv
    python3 ops/selloff.py watch            # черновик списка покупок
"""
import argparse, copy, csv, pathlib, sqlite3, sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from mathlib import selloff as M          # noqa: E402
from data.selloff_data import SECTORS, WATCH_DRAFT   # noqa: E402

DB = ROOT / "storage" / "oracle.db"
START = "1995-01-03"


def _prices(con, sym, col="adjusted_close"):
    return dict(con.execute(f"SELECT date, {col} FROM selloff_quotes WHERE symbol=? AND {col} IS NOT NULL", (sym,)))


def _macro(con, sid):
    return dict(con.execute("SELECT date, value FROM macro_series WHERE series=?", (sid,)))


def compute(con, credit="hy", breadth="members"):
    cal = [r[0] for r in con.execute("SELECT date FROM selloff_quotes WHERE symbol='SPY.US' AND date>=? "
                                     "ORDER BY date", (START,))]
    spy = M.align(cal, _prices(con, "SPY.US"))
    vals = {
        "drawdown": M.drawdown(spy),
        "vix": M.align(cal, _prices(con, "VIX.INDX", "close")),
        "credit": M.align(cal, _macro(con, "BAMLH0A0HYM2" if credit == "hy" else "BAA10Y"), strict_before=True),
        "rates": M.align(cal, _macro(con, "DGS10"), strict_before=True),
        "hyg_ief": M.change(M.ratio(M.align(cal, _prices(con, "HYG.US")), M.align(cal, _prices(con, "IEF.US"))), 20),
    }
    if breadth == "members":
        mem = {}
        for code, st, en in con.execute("SELECT code, start_date, end_date FROM sp500_membership"):
            mem.setdefault(code + ".US", []).append((st, en))
    else:
        mem = {s: [(None, None)] for s in SECTORS}
    above = {}
    for s in mem:
        p = _prices(con, s)
        if p:
            above[s] = M.above_sma(M.align(cal, p, max_gap_days=5))
    vals["breadth"], measured, members = M.breadth(cal, above, mem)

    specs = copy.deepcopy(M.INDICATORS)
    if credit == "baa":
        specs["credit"].update(name="Спред облигаций Moody's Baa к 10-летним (замена HY OAS), %",
                               fixed_warn=None, fixed_panic=None)   # пороги 5/8% к Baa не относятся
    if breadth == "sectors":
        specs["breadth"]["name"] = "Доля 9 отраслевых фондов S&P 500 выше 200-дневной средней"
    res = {"calendar": cal, "values": vals, "specs": specs, "breadth_measured": measured,
           "breadth_members": members, "variants": {}}
    for variant in ("fixed", "pct"):
        fl, thr = {}, {}
        for k, spec in specs.items():
            f, tw, tp = M.flags(vals[k], spec, variant)
            fl[k], thr[k] = f, (tw, tp)
        states = [M.state({k: fl[k][i] for k in specs}) for i in range(len(cal))]
        res["variants"][variant] = {"flags": fl, "thresholds": thr, "states": states}
    return res


def _fmt(k, v):
    if v is None:
        return "нет данных"
    if k in ("drawdown", "breadth", "hyg_ief"):
        return f"{v * 100:.1f}%"
    return f"{v:.2f}"


def cmd_today(res):
    i = len(res["calendar"]) - 1
    print(f"Дата: {res['calendar'][i]}")
    for k, spec in res["specs"].items():
        line = f"  {spec['name']}: {_fmt(k, res['values'][k][i])}"
        for variant in ("fixed", "pct"):
            tw, tp = res["variants"][variant]["thresholds"][k]
            w, p = res["variants"][variant]["flags"][k][i]
            mark = "ПАНИКА" if p else "предупр." if w else "—" if w is not None else "не измерено"
            line += f" | {variant}: пороги {_fmt(k, tw[i])}/{_fmt(k, tp[i])} → {mark}"
        print(line)
    if "breadth" in res["values"]:
        print(f"  покрытие индикатора 4: {res['breadth_measured'][i]} из {res['breadth_members'][i]}")
    for variant in ("fixed", "pct"):
        print(f"Состояние ({variant}): {res['variants'][variant]['states'][i]}")


ETF_LEVEL, STOCK_LEVEL = 0.20, 0.30   # уровни по умолчанию ТЗ; свой уровень бумаги — на этапе 4


def watch(con, symbols=WATCH_DRAFT):
    """Черновик списка покупок (НЕ утверждён): просадка от годового максимума, до уровня интереса,
    долг/EBITDA и знак свободного денежного потока из снимка отчётности EODHD."""
    out = []
    for s in symbols:
        rows = con.execute("SELECT adjusted_close FROM selloff_quotes WHERE symbol=? AND adjusted_close IS NOT NULL "
                           "ORDER BY date DESC LIMIT 252", (s,)).fetchall()
        closes = [r[0] for r in reversed(rows)]
        f = con.execute("SELECT name, type, net_debt, ebitda_ttm, fcf_ttm FROM selloff_fundamentals WHERE symbol=?",
                        (s,)).fetchone()
        is_etf = bool(f and (f[1] or "").upper() == "ETF")
        z = M.interest_zone(closes, ETF_LEVEL if is_etf else STOCK_LEVEL)
        facts = ({"долг_к_ebitda": None, "свободный_поток": None, "пометка": "фонд — неприменимо"} if is_etf
                 else M.debt_facts(*(f[2:] if f else (None, None, None))))
        out.append({"бумага": s, "имя": f[0] if f else None, **z, **facts})
    return out


def cmd_watch(con):
    print("Черновик списка покупок (не утверждён). Уровень: фонд 20%, акция 30% от годового максимума.")
    for r in watch(con):
        dd = "нет данных" if r["просадка"] is None else f"{r['просадка'] * 100:.1f}%"
        gap = "нет данных" if r["до_уровня"] is None else f"{r['до_уровня'] * 100:.1f} п.п."
        nd = r["пометка"] or f"{r['долг_к_ebitda']:.2f}"
        zone = "В ЗОНЕ" if r["в_зоне"] else ""
        print(f"  {r['бумага']:9} просадка {dd:>7} | до уровня {gap:>10} {zone:6} | долг/EBITDA {nd} | "
              f"своб. поток {r['свободный_поток'] or 'нет данных'}")


def cmd_history(res, path):
    keys = list(res["specs"])
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["date"] + keys + ["breadth_measured", "breadth_members", "state_fixed", "state_pct"])
        for i, t in enumerate(res["calendar"]):
            w.writerow([t] + [res["values"][k][i] for k in keys]
                       + [res["breadth_measured"][i], res["breadth_members"][i],
                          res["variants"]["fixed"]["states"][i]["состояние"],
                          res["variants"]["pct"]["states"][i]["состояние"]])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["today", "history", "watch"])
    ap.add_argument("--credit", choices=["hy", "baa"], default="hy")
    ap.add_argument("--breadth", choices=["members", "sectors"], default="members")
    ap.add_argument("--csv")
    a = ap.parse_args()
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    if a.cmd == "watch":
        cmd_watch(con)
        return 0
    res = compute(con, a.credit, a.breadth)
    if a.cmd == "today":
        cmd_today(res)
    else:
        if not a.csv:
            raise SystemExit("нужен --csv")
        cmd_history(res, a.csv)
        print("записано:", a.csv)
    return 0


if __name__ == "__main__":
    sys.exit(main())
