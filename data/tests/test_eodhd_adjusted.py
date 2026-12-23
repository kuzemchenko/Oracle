# -*- coding: utf-8 -*-
"""Q-распределения-в-ценах (испытатель 22.12): ложный «обвал» IGOV −3.6% / EEMA −17% — старый пересчёт в базе."""
import datetime
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from data import eodhd as E    # noqa: E402

TODAY = datetime.date.today()


def _row(d, close, adj):
    return {"date": d.isoformat(), "open": close, "high": close, "low": close, "close": close,
            "adjusted_close": adj, "volume": 1}


def _db(rows):
    con = sqlite3.connect(":memory:")
    con.executescript(E.SCHEMA)
    E.upsert(con, "IGOV.US", rows)
    return con


def test_redistribution_triggers_full_refetch(monkeypatch):
    d1, d2 = TODAY - datetime.timedelta(days=3), TODAY - datetime.timedelta(days=2)
    con = _db([_row(d1, 39.31, 39.31)])                       # загружено до выплаты: adj == close
    calls = []

    def fetch(sym, key, frm, to):
        calls.append(frm)
        return [_row(d1, 39.31, 38.04), _row(d2, 37.89, 37.89)]   # EODHD пересчитал 17.12 после выплаты
    monkeypatch.setattr(E, "fetch_eod", fetch)
    n, span = E.sync_symbol(con, "IGOV.US", "k", "2019-01-01")
    assert "перекачано целиком" in span and calls[-1] == "2019-01-01"
    adj = dict(con.execute("SELECT date, adjusted_close FROM quotes").fetchall())
    assert adj[d1.isoformat()] == 38.04                       # ступеньки −3.6% больше нет: 38.04 → 37.89


def test_no_change_keeps_incremental_with_overlap(monkeypatch):
    d1, d2 = TODAY - datetime.timedelta(days=3), TODAY - datetime.timedelta(days=2)
    con = _db([_row(d1, 50.0, 50.0)])
    calls = []

    def fetch(sym, key, frm, to):
        calls.append(frm)
        return [_row(d1, 50.0, 50.0), _row(d2, 51.0, 51.0)]
    monkeypatch.setattr(E, "fetch_eod", fetch)
    n, span = E.sync_symbol(con, "IGOV.US", "k", "2019-01-01")
    assert len(calls) == 1 and "перекачано" not in span
    assert calls[0] == (d1 - datetime.timedelta(days=E.ADJ_OVERLAP_DAYS)).isoformat()


def test_already_current_does_not_call_api(monkeypatch):
    con = _db([_row(TODAY, 50.0, 50.0)])
    monkeypatch.setattr(E, "fetch_eod", lambda *a: (_ for _ in ()).throw(AssertionError("API не нужен")))
    assert E.sync_symbol(con, "IGOV.US", "k", "2019-01-01") == (0, "актуально")
