# -*- coding: utf-8 -*-
"""Тесты журнала автопилота: печать, неизменность, вход без заглядывания, сверка исходов."""
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

import autopilot_journal as J   # noqa: E402


def _bet(**kw):
    b = {"id": "ap_2026-12-08_XYZ.US_L", "дата": "2026-12-08", "бумага": "XYZ.US", "направление": "лонг",
         "W": 0.10, "L": 0.05, "c": 0.002, "p": 0.45, "E": 0.0173, "отношение": 2.0, "срок_дней": 3,
         "оценка": 6, "слово": "рабочая", "ступень": 2, "круг": 1, "ts": "2026-12-08T07:30:00+00:00"}
    b.update(kw)
    return b


def test_seal_and_verify_and_tamper(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    J.seal_day("2026-12-08", "ставка", path=p, ставка="ap_2026-12-08_XYZ.US_L")
    assert J.verify(p)["ok"]
    lines = p.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0]); rec["p"] = 0.9                      # подмена шанса задним числом
    p.write_text(json.dumps(rec, ensure_ascii=False) + "\n" + lines[1] + "\n", encoding="utf-8")
    assert not J.verify(p)["ok"]


def test_truncation_caught_by_anchor(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    J.seal_day("2026-12-08", "ставка", path=p)
    first = p.read_text(encoding="utf-8").splitlines()[0]
    p.write_text(first + "\n", encoding="utf-8")
    assert not J.verify(p)["ok"]


def test_seal_refuses_negative_expectation_and_duplicates(tmp_path):
    p = tmp_path / "ap.jsonl"
    with pytest.raises(ValueError):
        J.seal_bet(_bet(E=-0.01), path=p)
    J.seal_bet(_bet(E=-0.01, shadow=True, id="t1"), path=p)         # тень с минусом — пишется (честный счёт)
    J.seal_bet(_bet(), path=p)
    with pytest.raises(ValueError):
        J.seal_bet(_bet(), path=p)
    with pytest.raises(ValueError):
        J.seal_bet({k: v for k, v in _bet(id="x").items() if k != "p"}, path=p)


def test_resolve_entry_after_seal_and_outcome(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    bars = [("2026-12-05", 50.0), ("2026-12-08", 100.0), ("2026-12-09", 104.0), ("2026-12-10", 111.0)]
    r = J.resolve_all(path=p, fetch=lambda s, since: [b for b in bars if b[0] >= since], log=lambda *a: None)
    assert r == {"входов": 1, "исходов": 1}
    bets, _ = J.state(p)
    b = bets["ap_2026-12-08_XYZ.US_L"]
    assert b["вход"]["дата_входа"] == "2026-12-08" and b["вход"]["цена_входа"] == 100.0   # не 05.12
    assert b["исход"]["исход"] == "цель" and b["исход"]["дата_выхода"] == "2026-12-10"
    assert J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None) == {"входов": 0, "исходов": 0}
    assert J.verify(p)["ok"]


def test_resolve_waits_when_no_close_yet(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(ts="2026-12-08T22:00:00+00:00"), path=p)
    r = J.resolve_all(path=p, fetch=lambda s, since: [("2026-12-08", 100.0)], log=lambda *a: None)
    assert r == {"входов": 0, "исходов": 0}


def test_append_refuses_after_lost_tail(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    J.seal_day("2026-12-08", "ставка", path=p)
    first = p.read_text(encoding="utf-8").splitlines()[0]
    p.write_text(first + "\n", encoding="utf-8")                  # потерян хвост
    with pytest.raises(J.JournalBroken):
        J.seal_day("2026-12-09", "без ставки", path=p)            # запись не «узаконивает» усечение
    assert not J.verify(p)["ok"]
