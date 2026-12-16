# -*- coding: utf-8 -*-
"""Q-подача-шанса-автопилота (испытатель 15.12): «шанс около 10%, +5%/−2%» читался как убыточная ставка."""
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from orchestrator import autopilot as AP  # noqa: E402

BET = {"W": 0.050893, "L": 0.015755, "p": 0.103, "p_выход": 0.4515, "p_срок": 0.4455,
       "срок_средний_результат": 0.016759, "E": 0.003336, "отношение": 3.2303}


def test_three_outcomes_line_shows_all_paths_and_expectation():
    s = AP.bet_line(BET, "24 декабря", True)
    assert "цель +5% — около 10%" in s and "выход по стопу −2% — около 45%" in s
    assert "к 24 декабря без цели — около 45%, в среднем +1,7%" in s and "после издержек +0,3%" in s


def test_flag_off_keeps_old_line_and_missing_fields_fall_back():
    old = "Ставка: шанс около 10%. Выигрыш +5%, потеря −2%. Выигрыш больше потери в 3,2 раза."
    assert AP.bet_line(BET, "x", False) == old
    assert AP.bet_line({k: v for k, v in BET.items() if k != "p_срок"}, "x", True) == old


def test_card_with_three_outcomes_passes_lint():
    d = json.loads((ROOT / "reports/autopilot/2026-12-10/decision.json").read_text(encoding="utf-8"))
    t = d["текст"].replace(AP.bet_line(d["ставка"], AP.END_MARK, False), AP.bet_line(d["ставка"], AP.END_MARK, True))
    assert "три исхода" in t and AP.lint_card(t, 1800) == []


def test_flag_reader_defaults_off(monkeypatch, tmp_path):
    monkeypatch.setattr(AP, "ROOT", tmp_path)
    assert AP.three_outcomes_on() is False
