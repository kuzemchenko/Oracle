#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""data/selloff_data.py — данные EODHD для модуля «Режим распродажи» (spec/TZ_selloff_mode.md, этап 1).

Пишет ТОЛЬКО в свои таблицы storage/oracle.db:
  selloff_quotes      — дневные ряды (SPY, VIX, HYG, IEF, индекс S&P 500, черновик списка покупок,
                        все бумаги, когда-либо входившие в S&P 500 — для индикатора «доля выше 200-дн. средней»);
  sp500_membership    — исторический состав S&P 500 по EODHD (с датами входа/выхода);
  selloff_fundamentals— снимок сырых чисел отчётности для списка покупок (чистый долг, EBITDA, свободный
                        денежный поток) — расчёт отношений будет на этапе 2 в mathlib/.
Общую таблицу quotes НЕ трогаем: её читают калибровка (mathlib/calibration/loader.py — все символы)
и подбор бумаг; новая история туда изменила бы вывод калибровки (ТЗ: байт в байт).
Детерминирован, без LLM. Ключ — EODHD_API_KEY из .env (в логи не пишется).

Запуск (от пользователя oracle, с .env):
    python3 data/selloff_data.py core          # SPY/VIX/HYG/IEF/индекс + список покупок + отчётность
    python3 data/selloff_data.py members       # состав S&P 500 + цены всех его бумаг (долго)
    python3 data/selloff_data.py search SpaceX # поиск тикера в EODHD
"""
import argparse, concurrent.futures as cf, datetime, json, os, pathlib, sqlite3, sys, time
import urllib.error, urllib.parse, urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]
DB = ROOT / "storage" / "oracle.db"
HISTORY_FROM = "1995-01-01"   # запас: 252 дня окна и 200-дн. средняя к 2000 году

CORE = {
    "SPY.US": "фонд на S&P 500",
    "GSPC.INDX": "индекс S&P 500 (до 1993 — замена SPY)",
    "VIX.INDX": "VIX — индекс страха",
    "HYG.US": "фонд высокодоходных облигаций",
    "IEF.US": "фонд 7–10-летних казначейских бумаг",
}
# 9 отраслевых фондов S&P 500 (с 12.1998) — замена индикатора 4 без ошибки выжившего
SECTORS = ["XLB.US", "XLE.US", "XLF.US", "XLI.US", "XLK.US", "XLP.US", "XLU.US", "XLV.US", "XLY.US"]
# черновик списка покупок из ТЗ (НЕ утверждён владельцем)
WATCH_DRAFT = ["SPY.US", "QQQ.US", "FCX.US", "BHP.US", "CCJ.US", "CAT.US", "PWR.US", "NVDA.US",
               "TSM.US", "ASML.US", "MSFT.US", "GOOGL.US", "TM.US", "RKLB.US"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS selloff_quotes (
    symbol TEXT NOT NULL, date TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL,
    adjusted_close REAL, volume INTEGER, source TEXT DEFAULT 'eodhd', fetched_at TEXT,
    PRIMARY KEY (symbol, date)
);
CREATE TABLE IF NOT EXISTS sp500_membership (
    code TEXT NOT NULL, name TEXT, start_date TEXT, end_date TEXT,
    is_active_now INTEGER, is_delisted INTEGER, fetched_at TEXT,
    UNIQUE (code, start_date, end_date)   -- бумага могла входить в индекс несколько раз
);
CREATE TABLE IF NOT EXISTS selloff_fundamentals (
    symbol TEXT PRIMARY KEY, name TEXT, type TEXT,
    net_debt REAL, net_debt_date TEXT, ebitda_ttm REAL, fcf_ttm REAL, fcf_quarters INTEGER,
    fcf_last_date TEXT, note TEXT, fetched_at TEXT
);
"""


def _key():
    k = os.environ.get("EODHD_API_KEY")
    if not k:
        raise SystemExit("нет EODHD_API_KEY (запускать с .env)")
    return k


def _get(path, params, tries=3):
    q = dict(params, api_token=_key(), fmt="json")
    url = "https://eodhd.com/api/" + path + "?" + urllib.parse.urlencode(q)
    err = None
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "oracle/1.0"})
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.loads(r.read().decode("utf-8", "ignore"))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            err = f"HTTP {e.code}"
        except Exception as e:                        # noqa: BLE001
            err = type(e).__name__
        time.sleep(2 ** (k + 1))
    raise RuntimeError(err)                           # ключ в текст ошибки не попадает


def db_connect(path=DB):
    con = sqlite3.connect(path, timeout=120)
    con.executescript(SCHEMA)
    return con


def load_prices(con, symbols, workers=6):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    res = {}

    def one(s):
        try:
            d = _get(f"eod/{s}", {"from": HISTORY_FROM})
            return s, (d if isinstance(d, list) else None), None
        except Exception as e:                        # noqa: BLE001
            return s, None, str(e)

    with cf.ThreadPoolExecutor(workers) as ex:
        for s, rows, err in ex.map(one, symbols):
            if rows:
                con.executemany(
                    "INSERT OR REPLACE INTO selloff_quotes VALUES (?,?,?,?,?,?,?,?,'eodhd',?)",
                    [(s, r["date"], r.get("open"), r.get("high"), r.get("low"), r.get("close"),
                      r.get("adjusted_close"), r.get("volume"), now) for r in rows])
                con.commit()
                res[s] = len(rows)
            else:
                res[s] = err or "нет данных"
    return res


def ttm_fundamentals(f):
    """Сырые числа отчётности из ответа /fundamentals. Чистая функция (тест). Нет поля → None (П8)."""
    gen = f.get("General") or {}
    fin = f.get("Financials") or {}
    bs = ((fin.get("Balance_Sheet") or {}).get("quarterly") or {})
    cfq = ((fin.get("Cash_Flow") or {}).get("quarterly") or {})
    hl = f.get("Highlights") or {}

    def num(x):
        try:
            return float(x) if x not in (None, "", "None") else None
        except (TypeError, ValueError):
            return None

    nd, nd_date = None, None
    for d in sorted(bs, reverse=True):
        row = bs[d] or {}
        v = num(row.get("netDebt"))
        if v is None:
            debt = num(row.get("shortLongTermDebtTotal"))
            cash = num(row.get("cashAndShortTermInvestments") or row.get("cash"))
            v = debt - cash if debt is not None and cash is not None else None
        if v is not None:
            nd, nd_date = v, d
            break
    qs = sorted(cfq, reverse=True)[:4]
    fcfs = [num((cfq[d] or {}).get("freeCashFlow")) for d in qs]
    fcf = sum(fcfs) if len(fcfs) == 4 and all(x is not None for x in fcfs) else None
    return {"name": gen.get("Name"), "type": gen.get("Type"), "net_debt": nd, "net_debt_date": nd_date,
            "ebitda_ttm": num(hl.get("EBITDA")), "fcf_ttm": fcf, "fcf_quarters": len([x for x in fcfs if x is not None]),
            "fcf_last_date": qs[0] if qs else None}


def load_fundamentals(con, symbols):
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    out = {}
    for s in symbols:
        try:
            f = _get(f"fundamentals/{s}", {})
        except Exception as e:                        # noqa: BLE001
            out[s] = f"сбой {e}"
            continue
        if not f:
            out[s] = "нет данных"
            continue
        t = ttm_fundamentals(f)
        note = "фонд — долг/EBITDA неприменимы" if (t["type"] or "").upper() == "ETF" else None
        con.execute("INSERT OR REPLACE INTO selloff_fundamentals VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (s, t["name"], t["type"], t["net_debt"], t["net_debt_date"], t["ebitda_ttm"],
                     t["fcf_ttm"], t["fcf_quarters"], t["fcf_last_date"], note, now))
        out[s] = t
    con.commit()
    return out


def load_membership(con):
    f = _get("fundamentals/GSPC.INDX", {}) or {}
    h = f.get("HistoricalTickerComponents") or {}
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    con.execute("DELETE FROM sp500_membership")       # снимок целиком из одного ответа EODHD
    con.executemany("INSERT OR REPLACE INTO sp500_membership VALUES (?,?,?,?,?,?,?)",
                    [(x.get("Code"), x.get("Name"), x.get("StartDate"), x.get("EndDate"),
                      x.get("IsActiveNow"), x.get("IsDelisted"), now) for x in h.values()])
    con.commit()
    return [x.get("Code") for x in h.values() if x.get("Code")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["core", "members", "membership", "search"])
    ap.add_argument("query", nargs="?")
    a = ap.parse_args()
    if a.what == "membership":
        print("записей состава:", len(load_membership(db_connect())))
        return 0
    if a.what == "search":
        print(json.dumps(_get(f"search/{urllib.parse.quote(a.query)}", {}), ensure_ascii=False, indent=1)[:3000])
        return 0
    con = db_connect()
    if a.what == "core":
        syms = list(dict.fromkeys(list(CORE) + SECTORS + WATCH_DRAFT))
        for s, n in load_prices(con, syms).items():
            print(s, n, sep="\t")
        for s, t in load_fundamentals(con, WATCH_DRAFT).items():
            print("F", s, t if isinstance(t, str) else {k: t[k] for k in ("net_debt", "ebitda_ttm", "fcf_ttm")}, sep="\t")
    else:
        codes = load_membership(con)
        res = load_prices(con, [c + ".US" for c in codes])
        miss = [s for s, n in res.items() if not isinstance(n, int)]
        print(f"состав: {len(codes)} бумаг; цены есть у {len(codes) - len(miss)}; нет у {len(miss)}")
        print("нет:", " ".join(sorted(miss)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
