# -*- coding: utf-8 -*-
"""Тесты mathlib/selloff.py и сборки ops/selloff.py («Режим распродажи», этап 2).
Главный — отсутствие заглядывания в будущее: обрезка всех рядов на дате t не меняет ни одного
значения, порога или состояния на датах ≤ t."""
import datetime
import pathlib
import random
import sqlite3
import sys

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mathlib import selloff as M   # noqa: E402


def _cal(n, start="2000-01-03"):
    d = datetime.date.fromisoformat(start)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += datetime.timedelta(days=1)
    return out


# ---------------------------------------------------------------- базовые функции
def test_align_same_day_and_strict_before():
    cal = ["2020-01-02", "2020-01-03", "2020-01-06"]
    s = {"2020-01-02": 1.0, "2020-01-03": 2.0}
    assert M.align(cal, s) == [1.0, 2.0, 2.0]
    assert M.align(cal, s, strict_before=True) == [None, 1.0, 2.0]   # FRED — только вчерашнее


def test_align_does_not_carry_stale_values():
    cal = ["2020-01-02", "2020-02-03"]
    assert M.align(cal, {"2020-01-02": 1.0}) == [1.0, None]


def test_drawdown_window_and_value():
    closes = [100.0] * 3 + [80.0]
    dd = M.drawdown(closes, window=3)
    assert dd[:3] == [None, None, 0.0] and abs(dd[3] - 0.2) < 1e-12
    dd = M.drawdown([100.0, None, 90.0], window=3)            # пропуск внутри окна не мешает
    assert dd[:2] == [None, None] and abs(dd[2] - 0.1) < 1e-12


def test_above_sma():
    closes = [1.0] * 4 + [2.0]
    assert M.above_sma(closes, n=4, min_obs=4) == [None, None, None, False, True]
    assert M.above_sma([1.0, None, 1.0, 1.0, 2.0], n=4, min_obs=4)[-1] is None   # в окне 3 цены


def test_breadth_respects_membership_periods_and_coverage():
    cal = ["2020-01-01", "2020-01-02", "2020-01-03"]
    above = {"A": [True, True, True], "B": [False, None, False]}
    mem = {"A": [(None, "2020-01-01"), ("2020-01-03", None)],   # выходил и вернулся
           "B": [("2020-01-02", None)], "C": [(None, None)]}      # у C нет цен
    shares, measured, members = M.breadth(cal, above, mem)
    assert members == [2, 2, 3]
    assert measured == [1, 0, 2]
    assert shares == [1.0, None, 0.5]


def test_expanding_quantile_uses_only_past_and_matches_numpy():
    rnd = random.Random(7)
    v = [rnd.gauss(0, 1) for _ in range(300)]
    thr = M.expanding_quantile(v, 0.95, min_obs=50)
    assert thr[49] is None and thr[50] is not None
    for i in (50, 123, 299):
        assert abs(thr[i] - float(np.quantile(v[:i], 0.95))) < 1e-12
    assert M.expanding_quantile(v, None, min_obs=1) == [None] * 300


def test_breach_directions():
    assert M.breach(31, 30, "high") is True and M.breach(29, 30, "high") is False
    assert M.breach(0.1, 0.2, "low") is True
    assert M.breach(None, 1, "high") is None and M.breach(1, None, "high") is None


def test_state_rules():
    f = lambda w, p: (w, p)   # noqa: E731
    assert M.state({"a": f(True, True), "b": f(True, True), "c": f(True, True)})["состояние"] == M.PANIC
    assert M.state({"a": f(True, True), "b": f(True, False), "c": f(False, False)})["состояние"] == M.WARN
    assert M.state({"a": f(True, False), "b": f(False, False)})["состояние"] == M.CALM
    assert M.state({"a": f(False, False), "b": f(None, None)})["состояние"] == M.UNMEASURED
    assert M.state({"a": f(True, False), "b": f(False, False)}, k_warn=1)["состояние"] == M.WARN


def test_interest_zone_and_debt_facts():
    closes = [100.0] * 251 + [75.0]
    z = M.interest_zone(closes, 0.20)
    assert z["в_зоне"] is True and abs(z["просадка"] - 0.25) < 1e-12 and z["до_уровня"] == 0.0
    z = M.interest_zone(closes, 0.30)
    assert z["в_зоне"] is False and abs(z["до_уровня"] - 0.05) < 1e-12
    assert M.interest_zone([100.0] * 10, 0.2)["в_зоне"] is None             # мало истории — П8
    assert M.debt_facts(200, 100, -5) == {"долг_к_ebitda": 2.0, "свободный_поток": "минус", "пометка": None}
    assert M.debt_facts(None, 100, None)["пометка"] == "нет данных"
    assert M.debt_facts(10, -1, 1)["долг_к_ebitda"] is None


# ---------------------------------------------------------------- заглядывание в будущее
def _synthetic(n=900, seed=3):
    rnd = random.Random(seed)
    cal = _cal(n)
    def walk(start, vol):
        x, out = start, {}
        for d in cal:
            x *= 1 + rnd.gauss(0, vol)
            out[d] = x
        return out
    return cal, walk


def test_no_lookahead_mathlib_flags_and_states():
    cal, walk = _synthetic()
    spy = M.align(cal, walk(100, 0.02))
    vals = {"drawdown": M.drawdown(spy), "vix": [abs(x) for x in M.align(cal, walk(20, 0.05))],
            "hyg_ief": M.change(M.ratio(M.align(cal, walk(80, 0.01)), M.align(cal, walk(100, 0.005))), 20)}
    specs = {k: M.INDICATORS[k] for k in vals}

    def run(L):
        v = {k: x[:L] for k, x in vals.items()}
        out = {}
        for variant in ("fixed", "pct"):
            fl = {k: M.flags(v[k], specs[k], variant) for k in v}
            out[variant] = ([{k: fl[k][0][i] for k in v} for i in range(L)],
                            {k: (fl[k][1], fl[k][2]) for k in v})
        return out

    full = run(len(cal))
    for cut in (520, 700, 899):
        part = run(cut)
        for variant in ("fixed", "pct"):
            assert part[variant][0] == full[variant][0][:cut]
            for k in vals:
                assert part[variant][1][k][0] == full[variant][1][k][0][:cut]


def _make_db(path, cal, walk, cut=None):
    from data import fred, selloff_data
    con = selloff_data.db_connect(path)
    fred.db_connect(path).close()
    keep = [d for d in cal if cut is None or d <= cut]
    for sym, start, vol in [("SPY.US", 100, 0.02), ("VIX.INDX", 20, 0.05), ("HYG.US", 80, 0.01),
                            ("IEF.US", 100, 0.004), ("A.US", 50, 0.02), ("B.US", 30, 0.03)]:
        s = walk(start, vol)
        con.executemany("INSERT INTO selloff_quotes(symbol,date,close,adjusted_close) VALUES (?,?,?,?)",
                        [(sym, d, s[d], s[d]) for d in keep])
    for sid, start in [("BAMLH0A0HYM2", 4.0), ("DGS10", 4.0), ("BAA10Y", 2.0)]:
        s = walk(start, 0.01)
        con.executemany("INSERT INTO macro_series(series,date,value) VALUES (?,?,?)", [(sid, d, s[d]) for d in keep])
    con.executemany("INSERT INTO sp500_membership(code,start_date,end_date) VALUES (?,?,?)",
                    [("A", None, None), ("B", cal[300], None)])
    con.commit()
    return con


def test_no_lookahead_full_pipeline(tmp_path, monkeypatch):
    """Сборка из базы: обрезанная на дате t база даёт ровно те же значения/пороги/состояния до t."""
    sys.path.insert(0, str(ROOT / "ops"))
    import selloff as OPS
    monkeypatch.setattr(OPS, "START", "2000-01-01")
    cal = _cal(900)
    for credit, breadth in (("hy", "members"), ("baa", "sectors")):
        seed_walks = []
        for cut in (None, cal[650]):
            rnd = random.Random(11)

            def walk(start, vol, rnd=rnd):
                x, out = start, {}
                for d in cal:
                    x *= 1 + rnd.gauss(0, vol)
                    out[d] = x
                return out
            con = _make_db(tmp_path / f"{credit}_{cut}.db", cal, walk, cut)
            seed_walks.append(OPS.compute(con, credit, breadth))
        full, part = seed_walks
        L = len(part["calendar"])
        assert L == 651 and part["calendar"] == full["calendar"][:L]
        for k in full["values"]:
            assert part["values"][k] == full["values"][k][:L], k
        for variant in ("fixed", "pct"):
            fv, pv = full["variants"][variant], part["variants"][variant]
            assert pv["states"] == fv["states"][:L]
            for k in fv["flags"]:
                assert pv["flags"][k] == fv["flags"][k][:L], (variant, k)
