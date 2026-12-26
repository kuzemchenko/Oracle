# -*- coding: utf-8 -*-
"""Q-распределения-в-ценах (машинист 25.12): «доллар упал на 2.6%» 23.12 — выплата UUP, а не рынок."""
import datetime
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))
from mathlib import market_moves as MM  # noqa: E402
import event_menu as EM                 # noqa: E402

RAW = [("2026-12-16", 30.40), ("2026-12-17", 30.45), ("2026-12-18", 30.49), ("2026-12-21", 29.69)]
SM = {"день": {"ход": -0.026, "обычное": 0.0036, "кратность": -7.2},
      "неделя": {"ход": -0.02, "обычное": 0.008, "кратность": -2.5},
      "резкое": True, "окно": "день", "сила": 7.2, "вниз": True, "дата": "2026-12-21"}


def test_total_return_adds_distribution():
    assert MM.total_return(RAW, {"2026-12-21": 0.71324}, 1) == -0.0028
    assert MM.total_return(RAW, {}, 1) == round(29.69 / 30.49 - 1, 4)


def test_distribution_unmasks_false_crash():
    r = MM.recheck_with_distributions(SM, RAW, {"2026-12-21": 0.71324})
    assert r["резкое"] is False and r["выплата_в_окне"] and "выплата" in r["снято"]


def test_real_move_stays_sharp():
    raw = RAW[:-1] + [("2026-12-21", 28.0)]                 # настоящее падение −8% без выплаты
    r = MM.recheck_with_distributions(dict(SM, день=dict(SM["день"], ход=-0.0817)), raw, {})
    assert r["резкое"] is True and "снято" not in r


def test_menu_verifier_drops_artifact_and_flags_unverified():
    measured = {"UUP.US": dict(SM), "XYZ.US": dict(SM)}
    out = EM.verify_sharp(measured, datetime.date(2026, 12, 23), raw={"UUP.US": RAW, "XYZ.US": RAW},
                          divs_fn=lambda s, since: {"2026-12-21": 0.71324} if s == "UUP.US" else None)
    assert out["UUP.US"]["резкое"] is False
    assert out["XYZ.US"]["резкое"] is True and out["XYZ.US"]["выплаты_не_проверены"]
