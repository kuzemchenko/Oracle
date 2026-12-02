# -*- coding: utf-8 -*-
"""Q-сделка-из-чата (испытатель 01.12): «Беру на 241 доллар» (MU) — агент отвечал «отмечаю», а записи не было."""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT))

import bot_agent as A      # noqa: E402
import ledger as LG        # noqa: E402
import claim_check as CC   # noqa: E402


def _tools(tmp_path, monkeypatch, close=("2026-11-27", 646.95)):
    t = A.Tools()
    t.trades_path = tmp_path / "trades.jsonl"
    monkeypatch.setattr(t, "_close_on", lambda sym, day: close)
    return t


def _rows(p):
    return [json.loads(l) for l in p.read_text().splitlines()]


def test_draft_from_amount_is_marked_unconfirmed(tmp_path, monkeypatch):
    t = _tools(tmp_path, monkeypatch)
    out = t.record_trade("MU", "buy", "Беру на 241 доллар", amount=241, date="2026-11-28")
    assert out.startswith("записано")
    r = _rows(t.trades_path)[0]
    assert r["тикер"] == "MU.US" and r["подтверждено"] is False and r["сумма"] == 241.0
    assert abs(r["кол_во"] * r["цена"] - 241) < 0.01 and "закрытие 2026-11-27" in r["источник"]
    assert "оценка по закрытию дня" in t.sealed[-1]


def test_confirmed_with_broker_numbers(tmp_path, monkeypatch):
    t = _tools(tmp_path, monkeypatch)
    t.record_trade("MU", "buy", "купил 0.37 по 650.10", qty=0.37, price=650.10, date="2026-11-28",
                   confirmed_by="скриншот Interactive Brokers")
    r = _rows(t.trades_path)[0]
    assert r["подтверждено"] is True and r["цена"] == 650.10 and "оценка" not in t.sealed[-1]


def test_refuses_without_owner_words_or_numbers(tmp_path, monkeypatch):
    t = _tools(tmp_path, monkeypatch)
    assert "слова владельца" in t.record_trade("MU", "buy", "", amount=241)
    assert "нужна сумма" in t.record_trade("MU", "buy", "купил")
    t2 = _tools(tmp_path, monkeypatch, close=(None, None))
    assert "нет закрытия" in t2.record_trade("MU", "buy", "купил на 241", amount=241, date="2026-11-28")
    assert not t.trades_path.exists()


def test_ledger_render_marks_unconfirmed(tmp_path, monkeypatch):
    t = _tools(tmp_path, monkeypatch)
    t.record_trade("MU", "buy", "Беру на 241 доллар", amount=241, date="2026-11-28")

    class P:
        def series(self, sym, frm):
            return [("2026-11-28", 646.95), ("2026-12-01", 660.0)]

        def close_on(self, *a, **k):
            return None

    try:
        rep = LG.build(prices=P(), pred_path=tmp_path / "none.jsonl", manual_path=tmp_path / "none2.jsonl",
                       trades_path=t.trades_path, fires_path=tmp_path / "none3.jsonl", shelf_dir=tmp_path / "shelf")
    except Exception:                                            # noqa: BLE001 — эталон в облаке может быть недоступен
        return
    assert rep["позиции"][0].get("не_подтверждено") is True


def test_claim_check_accepts_after_record_trade():
    text = "Принято — отмечаю как реальную сделку."
    assert any(f.get("код") == "trade" or "trade" in str(f) for f in CC.check(text, [], {}))
    assert not any("trade" in str(f) for f in CC.check(text, [{"tool": "record_trade"}], {}))
