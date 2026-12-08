# -*- coding: utf-8 -*-
"""Тесты mathlib/autopilot.py (автопилот «Идея дня»): ставка, требования, оценка, вход без заглядывания, исход."""
import math
import pathlib
import random
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from mathlib import autopilot as A   # noqa: E402


def _walk(n=120, vol=0.02, seed=1, start=100.0):
    rnd = random.Random(seed)
    x, out = start, []
    for _ in range(n):
        x *= math.exp(rnd.gauss(0, vol))
        out.append(x)
    return out


def test_first_passage_is_deterministic_and_symmetric_without_drift():
    a = A.first_passage(0.05, 0.05, 0.0, 0.02, 20, paths=6000, seed=7)
    b = A.first_passage(0.05, 0.05, 0.0, 0.02, 20, paths=6000, seed=7)
    assert a == b
    assert abs(a["p_win"] - a["p_loss"]) < 0.04
    assert abs(a["p_win"] + a["p_loss"] + a["p_expiry"] - 1) < 1e-9


def test_drift_raises_chance():
    lo = A.first_passage(0.05, 0.025, 0.0, 0.02, 20)["p_win"]
    hi = A.first_passage(0.05, 0.025, math.log(1.05), 0.02, 20)["p_win"]
    assert hi > lo + 0.1


def test_make_bet_and_shrink_by_reliability():
    closes = _walk()
    b1 = A.make_bet(direction=A.LONG, expected_move=0.20, played_fraction=0.25, reliability=1.0,
                    closes=closes, cost=0.001, horizon_days=20)
    b0 = A.make_bet(direction=A.LONG, expected_move=0.20, played_fraction=0.25, reliability=0.0,
                    closes=closes, cost=0.001, horizon_days=20)
    assert abs(b1["W"] - 0.15) < 1e-9                      # неотыгранный остаток
    assert abs(b1["L"] - 0.5 * b1["σ_дневн"] * math.sqrt(20)) < 1e-5   # значения округлены до 6 знаков
    assert b1["p"] > b0["p"]                                # надёжная связь → больше шанс
    assert abs(b1["E"] - A.expectation(b1["p"], b1["W_сред"], b1["L_сред"], 0.001)) < 1e-4   # p округлён до 4 знаков


def test_make_bet_honest_rejections():
    assert "брак" in A.make_bet(direction="?", expected_move=0.1, played_fraction=0, reliability=1,
                                closes=_walk(), cost=0, horizon_days=20)
    assert "брак" in A.make_bet(direction=A.LONG, expected_move=None, played_fraction=0, reliability=1,
                                closes=_walk(), cost=0, horizon_days=20)
    assert "брак" in A.make_bet(direction=A.LONG, expected_move=0.1, played_fraction=0, reliability=1,
                                closes=_walk(n=10), cost=0, horizon_days=20)
    assert "брак" in A.make_bet(direction=A.LONG, expected_move=0.1, played_fraction=1.0, reliability=1,
                                closes=_walk(), cost=0, horizon_days=20)


def test_timing_and_requirements():
    assert A.timing_verdict(0.9) == A.LATE and A.timing_verdict(-0.1) == A.EARLY
    assert A.timing_verdict(0.3) == A.ONTIME and A.timing_verdict(0.3, trap=True) == A.TRAP
    good = {"срок_дней": 20, "E": 0.01, "отношение": 2.5}
    ok, fails, wl = A.requirements(good, timing=A.ONTIME, who_sells="продают фонды по правилу")
    assert ok and not fails and not wl
    ok, fails, wl = A.requirements(good, timing=A.EARLY, who_sells="x")
    assert not ok and wl
    bad = {"срок_дней": 5, "E": -0.01, "отношение": 1.2}
    ok, fails, _ = A.requirements(bad, timing=A.LATE, who_sells="", manip_score=8, liquid=False,
                                  duplicate=True, driver_open=3)
    assert not ok and len(fails) == 9


def test_grade_caps_by_stage_never_lift():
    assert A.grade(0.95, stage=1) == (5, "слабая")
    assert A.grade(0.30, stage=1) == (3, "слабая")
    assert A.grade(0.95, stage=2, stress_verdict="устоял") == (7, "рабочая")
    assert A.grade(0.40, stage=2, stress_verdict="устоял") == (4, "слабая")       # ступень не поднимает
    assert A.grade(0.95, stage=2, stress_verdict="ослаб") == (5, "слабая")
    assert A.grade(0.40, stage=3, court_pass=True) == (4, "слабая")             # суд не превращает 4 в 8
    assert A.grade(0.85, stage=3, court_pass=True) == (8, "сильная")
    assert A.grade(0.95, stage=3, court_pass=False, stress_verdict="устоял") == (7, "рабочая")


def test_entry_is_never_before_seal():
    bars = [("2026-12-08", 10.0), ("2026-12-09", 11.0), ("2026-12-10", 12.0)]
    assert A.entry_bar(bars, "2026-12-08T07:30:00+00:00") == ("2026-12-08", 10.0)
    assert A.entry_bar(bars, "2026-12-08T21:30:00+00:00") == ("2026-12-09", 11.0)
    assert A.entry_bar(bars, "2026-12-08T20:30:00+00:00") == ("2026-12-08", 10.0)  # зимой закрытие в 21:00 UTC
    assert A.entry_bar(bars, "2026-12-10T22:00:00+00:00") is None          # закрытия ещё нет — ждём
    # перебор: при любой печати вход не раньше даты печати
    for h in range(24):
        ts = f"2026-12-09T{h:02d}:00:00+00:00"
        d, _ = A.entry_bar(bars, ts)
        assert d >= "2026-12-09"


def test_resolve_win_loss_expiry_pending_and_short():
    bet = {"направление": A.LONG, "W": 0.10, "L": 0.05, "c": 0.002}
    win = A.resolve(bet, 100, [("d1", 103), ("d2", 111)], horizon_days=5)
    assert win["исход"] == A.WIN and win["дней"] == 2 and abs(win["результат"] - (0.11 - 0.002)) < 1e-9
    loss = A.resolve(bet, 100, [("d1", 94)], horizon_days=5)
    assert loss["исход"] == A.LOSS and loss["результат"] < 0
    assert A.resolve(bet, 100, [("d1", 101)], horizon_days=5) is None    # срок не вышел
    exp = A.resolve(bet, 100, [("d1", 101), ("d2", 102)], horizon_days=2)
    assert exp["исход"] == A.EXPIRY and exp["дата_выхода"] == "d2"
    short = {"направление": A.SHORT, "W": 0.10, "L": 0.05, "c": 0.0}
    assert A.resolve(short, 100, [("d1", 89)], horizon_days=5)["исход"] == A.WIN
    assert A.resolve(short, 100, [("d1", 106)], horizon_days=5)["исход"] == A.LOSS
    assert A.levels(short, 100) == {"цель": 90.0, "выход": 105.0}


def test_scoreboard_helpers():
    assert A.brier([(0.7, 1), (0.2, 0)]) == round((0.09 + 0.04) / 2, 4)
    s = A.summarize([{"результат": 0.1}, {"результат": -0.05}], size_usd=500)
    assert s == {"закрыто": 2, "доля_выигрышных": 0.5, "средний_результат": 0.025, "сумма_usd": 25.0}
    px = {"SPY.US": {"2026-01-02": 100, "2026-01-30": 110}, "DBC.US": {"2026-01-02": 20, "2026-01-30": 19}}
    assert A.benchmark_return(px, {"SPY.US": 0.6, "DBC.US": 0.4}, "2026-01-02", "2026-01-30") == round(0.6 * 0.1 - 0.4 * 0.05, 6)
    assert A.correlation([1, 2, 3], [2, 4, 6]) == 1.0


def test_short_uses_its_own_barriers():
    # без сдвига: шорт с целью −10% и выходом +5% — шанс как у зеркального лонга, но барьеры свои
    s = A.first_passage(0.10, 0.05, 0.0, 0.02, 20, direction=A.SHORT, seed=3)
    l = A.first_passage(0.10, 0.05, 0.0, 0.02, 20, direction=A.LONG, seed=3)
    assert s["p_win"] < s["p_loss"] and l["p_win"] < l["p_loss"]
    down = A.first_passage(0.10, 0.05, math.log(0.9), 0.02, 20, direction=A.SHORT, seed=3)
    assert down["p_win"] > s["p_win"] + 0.2                 # сдвиг вниз помогает шорту
    assert A.first_passage(1.2, 0.05, 0.0, 0.02, 20, direction=A.SHORT) is None
    b = A.make_bet(direction=A.SHORT, expected_move=-1.5, played_fraction=0, reliability=1, closes=_walk(),
                   cost=0, horizon_days=20)
    assert "брак" in b


def test_expectation_uses_average_loss_not_full_stop():
    fp = {"p_win": 0.3, "p_loss": 0.2, "p_expiry": 0.5, "expiry_mean": 0.02}
    la = A.avg_loss(fp, 0.05)
    assert abs(la - (0.2 * 0.05 - 0.5 * 0.02) / 0.7) < 1e-12
    assert A.expectation(0.3, 0.10, la, 0.0) > A.expectation(0.3, 0.10, 0.05, 0.0)
    b = A.make_bet(direction=A.LONG, expected_move=0.2, played_fraction=0.1, reliability=0.5, closes=_walk(),
                   cost=0.001, horizon_days=20)
    assert abs(b["E"] - A.expectation(b["p"], b["W_сред"], b["L_сред"], 0.001)) < 1e-4


def test_unknown_played_fraction_stays_unknown():
    b = A.make_bet(direction=A.LONG, expected_move=0.2, played_fraction=None, reliability=0.5, closes=_walk(),
                   cost=0.001, horizon_days=20)
    assert b["отыгранность"] is None and A.timing_verdict(b["отыгранность"]) is None
    ok, fails, _ = A.requirements({"срок_дней": 20, "E": 0.01, "отношение": 3}, timing=None, who_sells="x")
    assert not ok and "тайминг не измерен" in fails


def test_half_day_close_and_entry_session():
    assert A.session_close_utc("2026-11-27", half_days=["2026-11-27"]).hour == 18        # 13:00 ET зимой
    assert A.session_close_utc("2026-07-01").hour == 20                                 # летом 16:00 ET = 20:00 UTC
    td = lambda d: __import__("datetime").date.fromisoformat(d).isoweekday() <= 5      # noqa: E731
    assert A.entry_session("2026-12-11T22:00:00+00:00", td) == "2026-12-14"             # пятница вечер → понедельник


def test_benchmark_needs_prices_inside_period():
    px = {"SPY.US": {"2026-12-01": 100, "2026-12-10": 110}, "DBC.US": {"2026-12-01": 20, "2026-12-10": 20}}
    assert A.benchmark_return(px, {"SPY.US": 0.6, "DBC.US": 0.4}, "2026-12-03", "2026-12-08") is None


def test_no_signal_means_no_expected_profit():
    # без сдвига ожидание ставки ≈ −издержки для обеих сторон (никакой «бесплатной» выпуклости)
    for d in (A.LONG, A.SHORT):
        fp = A.first_passage(0.10, 0.05, 0.0, 0.02, 20, direction=d, paths=40000, seed=11)
        e = A.expectation(fp["p_win"], fp["win_mean"], A.avg_loss(fp, 0.05), 0.0)
        assert abs(e - fp["mean"]) < 1e-9                 # формула ТЗ = средний фактический результат путей
        assert abs(e) < 0.0015, (d, e)


def test_benchmark_single_quote_inside_is_no_data():
    px = {"SPY.US": {"2026-12-05": 100}, "DBC.US": {"2026-12-05": 20}}
    assert A.benchmark_return(px, {"SPY.US": 0.6, "DBC.US": 0.4}, "2026-12-03", "2026-12-08") is None
