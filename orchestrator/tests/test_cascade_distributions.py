# -*- coding: utf-8 -*-
"""Q-выплаты-в-каскаде (26.12): выплата фонда в окне события не превращается в «движение уже прошло»."""
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from data import eodhd as E                    # noqa: E402
from orchestrator import cascade_build as CB  # noqa: E402

DATES = ["2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17", "2026-12-18", "2026-12-21"]


def _con(adj_shift=True, div=True):
    con = sqlite3.connect(":memory:")
    con.executescript(E.SCHEMA)
    raw = [30.30, 30.35, 30.40, 30.45, 30.49, 29.69]
    # скорректированный ряд EODHD со сдвигом поправки на день: «падение» уже в 18.12, а не 21.12
    adj = [29.60, 29.62, 29.63, 29.63, 30.49, 29.69] if adj_shift else raw
    con.executemany("INSERT INTO quotes (symbol,date,close,adjusted_close) VALUES ('UUP.US',?,?,?)",
                    list(zip(DATES, raw, adj)))
    if div:
        con.execute("INSERT INTO distributions VALUES ('UUP.US','2026-12-21',0.71324,'x')")
    return con


def _realized(con):
    got = {}

    def fake_build(chain, shock0, **kw):
        got["r"] = kw["realized_fn"]("UUP.US", 5)
        return []
    orig = CB.build_chain_nodes
    CB.build_chain_nodes = fake_build
    try:
        CB.build_from_db([], 0.0, horizon_days=5, con=con, promotions={})
    finally:
        CB.build_chain_nodes = orig
    return got["r"]


def test_distribution_in_window_uses_total_return():
    import math
    r = _realized(_con())
    tr = 1.0
    raw = [30.30, 30.35, 30.40, 30.45, 30.49, 29.69]
    for i in range(1, 6):
        tr *= (raw[i] + (0.71324 if i == 5 else 0)) / raw[i - 1]
    assert r == round(math.log(tr), 6)        # полная доходность по сырым ценам с выплатой
    assert r != round(math.log(29.69 / 29.60), 6)   # а не ход сдвинутого скорректированного ряда


def test_no_distribution_keeps_old_path():
    con = _con(adj_shift=False, div=False)
    import math
    assert _realized(con) == round(math.log(29.69 / 30.30), 6)
