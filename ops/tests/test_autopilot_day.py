# -*- coding: utf-8 -*-
"""Тесты лестницы автопилота «Идея дня» на тестовом дне с заглушками вместо моделей (ТЗ, этап 2):
ни один потолок не превышен, резерв под суд не тронут до суда, день всегда заканчивается записью,
печать — раньше карточки, тени пишутся, «без ставки» и «сбой» честные."""
import datetime as dt
import json
import math
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

from orchestrator import autopilot as AP   # noqa: E402
import autopilot_journal as J              # noqa: E402

DAY = "2026-12-09"   # среда
LIMITS = {"budget": {"tokens_usd_month": 500, "total_usd_month": 700}, "per_run_token_budget_usd": {"autopilot": 20.0}}


def _bars(drift=0.0008, n=300, start=100.0, vol_amp=0.006):
    d = dt.date.fromisoformat(DAY) - dt.timedelta(days=int(n * 1.5))
    out, i, x = [], 0, start
    while len(out) < n:
        d += dt.timedelta(days=1)
        if d.isoweekday() > 5:
            continue
        i += 1
        x = start * math.exp(drift * i) * (1 + vol_amp * math.sin(i * 1.3) + 0.5 * vol_amp * math.cos(i * 0.7))
        out.append((d.isoformat(), x * 1.005, x * 0.995, x, 5_000_000))
    return out


def _fetch(sym):
    return _bars()


def _protocol(n=6, move=0.15, played=0.1, rel=0.8):
    nodes = [{"актив": f"T{i}.US", "полный_ход": move * (1 if i % 2 == 0 else -1), "edge": move * (1 if i % 2 == 0 else -1),
              "отыгранность_узла": played, "надёжность_r2": rel, "порядок": 2, "событие": f"событие {i % 3}",
              "цепочка": f"ch{i}", "узлы_каскада": [{"узел": f"звено {i}"}], "score": 1 - i / 10} for i in range(n)]
    return {"граф_отбор": {"money_трек": nodes[:1], "провизорный_трек": nodes[1:]}}


def _llm_factory(cost=0.05, verdict="устоял", calls=None):
    def llm(role, system, user, run_id, exclude):
        if calls is not None:
            calls.append((role, run_id, exclude))
        fam = {"autopilot_recon": "anthropic/x", "autopilot_reviewer": "google/x", "autopilot_critic": "x-ai/x",
               "autopilot_midjudge": "openai/x", "autopilot_card": "anthropic/y"}[role]
        assert fam.split("/")[0] not in (exclude or []), "П10: модель из исключённого семейства"
        body = {"autopilot_recon": {"тезис": "событие двигает спрос", "кто_продаёт": "фонды по правилу ребалансировки",
                                    "макродрайвер": "спрос", "что_опровергнет": "отмена события", "неизвестно": ["сроки"]},
                "autopilot_reviewer": {"звенья": [{"номер": 1, "ключевое": True, "подтверждение": "источник",
                                                   "адрес": "https://example.org/a"}], "вердикт": "OK"},
                "autopilot_critic": {"главное_возражение": "рынок уже знает", "уже_в_цене": "частично", "манип_балл": 2},
                "autopilot_midjudge": {"вердикт": verdict, "почему": "держится",
                                       "почему_возражение_не_разбило": "возражение не про масштаб"},
                "autopilot_card": {"почему": "событие меняет спрос", "что_за_бумага": "производитель меди",
                                   "возражение": "рынок уже знает", "судья": "не про масштаб", "неизвестно": ["сроки"]}}[role]
        return {"text": json.dumps(body, ensure_ascii=False), "model": fam, "cost": cost}
    return llm


def _court(outcome="УСТОЯЛА", prob=0.6, cost=0.4):
    def fn(day, st, key):
        for _ in range(5):                       # пять ролей суда — каждая проходит потолки
            day.budget.check("court", key, day.budget.margin)
            day.budget.charge("court", key, cost / 5)
        return {"исход": outcome, "балл": 3.4 if outcome == "УСТОЯЛА" else 2.1, "порог": 3.0,
                "вероятность_судьи": prob if outcome == "УСТОЯЛА" else None, "почему_возможность": "спрос не в цене"}
    return fn


def _run(tmp_path, monkeypatch, *, protocol=None, llm=None, court=None, budget=None, **kw):
    monkeypatch.setattr(AP, "_false_breakout", lambda mf: False)
    cfg = AP.load_cfg()
    b = budget or AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    return AP.run_day(DAY, cfg=cfg, llm=llm or _llm_factory(), budget=b,
                      scan_fn=lambda d: protocol if protocol is not None else _protocol(),
                      court_fn=court or _court(), fetch=_fetch, journal=tmp_path / "ap.jsonl", out_dir=tmp_path / "out",
                      money_seal_fn=lambda d, st: None, now=dt.datetime(2026, 12, 9, 7, 20, tzinfo=dt.timezone.utc),
                      log=lambda *a: None, **kw), b


def test_day_ends_with_sealed_bet_shadows_and_card(tmp_path, monkeypatch):
    r, b = _run(tmp_path, monkeypatch)
    assert r["статус"] == "ставка", r.get("журнал_хода")
    assert r["слово"] == "сильная" and r["оценка"] >= 8
    assert not r["линт"], r["линт"]
    recs = J.read(tmp_path / "ap.jsonl")
    kinds = [x["тип"] for x in recs]
    assert kinds.count("день") == 1 and kinds.count("ставка") >= 2          # ставка + тени
    assert sum(1 for x in recs if x["тип"] == "ставка" and x["shadow"]) >= 1
    assert J.verify(tmp_path / "ap.jsonl")["ok"]
    card = json.loads((tmp_path / "out" / DAY / "card.json").read_text(encoding="utf-8"))
    assert card["ставка"] == r["ставка"] and len(card["текст"]) <= 1800
    assert "Исследовательский инструмент, не инвестиционная рекомендация." in card["текст"]
    assert "Записано на бумагу" in card["текст"]
    # повторный запуск того же дня ничего не пишет
    r2, _ = _run(tmp_path, monkeypatch)
    assert r2["статус"] == "день уже записан" and len(J.read(tmp_path / "ap.jsonl")) == len(recs)


def test_seal_happens_before_card(tmp_path, monkeypatch):
    order = []
    real_seal, real_card = J.seal_bet, AP._write_card
    monkeypatch.setattr(J, "seal_bet", lambda rec, path=None: (order.append("печать"), real_seal(rec, path=path))[1])
    monkeypatch.setattr(AP, "_write_card", lambda out, card: (order.append("карточка"), real_card(out, card))[1])
    _run(tmp_path, monkeypatch)
    assert order[0] == "печать" and order.index("карточка") > 0


def test_caps_never_exceeded_and_reserve_untouched(tmp_path, monkeypatch):
    spent_before_court = []
    court = _court(cost=1.0)

    def court_spy(day, st, key):
        spent_before_court.append(day.budget.spent_day)
        return court(day, st, key)
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    r, b = _run(tmp_path, monkeypatch, llm=_llm_factory(cost=0.55), court=court_spy, budget=b)
    assert b.spent_day <= b.day_cap + 1e-9
    for k, v in b.by_idea.items():
        assert v <= b.idea_caps["court"] + 1e-9
    assert all(s <= b.day_cap - b.reserve + 1e-9 for s in spent_before_court)
    assert r["статус"] in ("ставка", "без ставки")


def test_budget_stop_refuses_call_before_it_happens():
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=10.5, spent_month_ap=10.5)
    with pytest.raises(AP.BudgetStop):
        b.check("recon", "X", 0.6)          # 10.5 + 0.6 > 20 − 9 (резерв)
    b.check("court", "X", 0.6)               # суду резерв доступен
    with pytest.raises(AP.BudgetStop):
        AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=449.8).check("recon", "X", 0.6)
    with pytest.raises(AP.BudgetStop):
        AP.Budget(cfg, DAY, limits=LIMITS, month_total=699.7, spent_day=0, spent_month_ap=0).check("court", "X", 0.6)


def test_economy_mode_switches_itself():
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=401, spent_day=0, spent_month_ap=0)
    assert b.economy and b.day_cap == 12.0 and b.court_cap == 10.0
    assert not AP.Budget(cfg, DAY, limits=LIMITS, month_total=100, spent_day=0, spent_month_ap=0).economy


def test_court_broken_then_working_idea(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, court=_court(outcome="РАЗБИТА"))
    assert r["статус"] == "ставка" and r["слово"] in ("рабочая", "слабая")
    # разбитая в суде не становится идеей дня
    bets = [x for x in J.read(tmp_path / "ap.jsonl") if x["тип"] == "ставка" and not x["shadow"]]
    assert (bets[0].get("суд") or {}).get("исход") != "РАЗБИТА"


def test_weak_when_stress_weakens(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, llm=_llm_factory(verdict="ослаб"))
    assert r["статус"] == "ставка" and r["слово"] == "слабая" and r["оценка"] <= 5


def test_no_bet_day_is_honest(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, protocol=_protocol(move=0.01))      # ход меньше шума → нет ставки
    assert r["статус"] == "без ставки"
    day = [x for x in J.read(tmp_path / "ap.jsonl") if x["тип"] == "день"][0]
    assert day["статус"] == "без ставки"
    card = json.loads((tmp_path / "out" / DAY / "card.json").read_text(encoding="utf-8"))
    assert "ставки нет" in card["текст"] and len(card["текст"].splitlines()) <= 6


def test_failure_is_recorded_not_masked(tmp_path, monkeypatch):
    def boom(d):
        raise RuntimeError("все модели роли 'x' исчерпаны")
    monkeypatch.setattr(AP, "_false_breakout", lambda mf: False)
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    r = AP.run_day(DAY, cfg=cfg, llm=_llm_factory(), budget=b, scan_fn=boom, fetch=_fetch,
                   journal=tmp_path / "ap.jsonl", out_dir=tmp_path / "out", money_seal_fn=lambda d, st: None)
    assert r["статус"] == "сбой"
    day = J.read(tmp_path / "ap.jsonl")[0]
    assert day["тип"] == "день" and day["статус"] == "сбой"
    card = json.loads((tmp_path / "out" / DAY / "card.json").read_text(encoding="utf-8"))
    assert "сбой" in card["текст"] and "модели недоступны" in card["текст"]


def test_non_trading_day_skipped(tmp_path):
    r = AP.run_day("2026-12-12", cfg=AP.load_cfg(), journal=tmp_path / "ap.jsonl", out_dir=tmp_path / "o")
    assert r["статус"] == "не торговый день" and not (tmp_path / "ap.jsonl").exists()


def test_p10_families_excluded_on_stress(tmp_path, monkeypatch):
    calls = []
    _run(tmp_path, monkeypatch, llm=_llm_factory(calls=calls))
    mj = [c for c in calls if c[0] == "autopilot_midjudge"]
    assert mj and set(mj[0][2]) >= {"anthropic", "google", "x-ai"}


def test_card_lint_catches_problems():
    assert AP.lint_card("x" * 2000, 1800)
    assert "нет строки-рамки" in AP.lint_card("текст", 1800)
    assert AP.lint_card("Покупай сейчас ap_1 " + AP.FRAME, 1800)


def test_narrow_search_line_after_four_empty_days_of_ten(tmp_path):
    j = tmp_path / "ap.jsonl"
    for i, st in enumerate(["ставка", "без ставки", "без ставки", "без ставки"]):
        J.seal_day(f"2026-12-0{i + 1}", st, path=j)
    assert AP.narrow_search_line(j) is None                    # три из десяти — ещё норма
    J.seal_day("2026-12-07", "без ставки", path=j)
    line = AP.narrow_search_line(j)
    assert line and "слишком узкий" in line and "не смягчаю" in line
