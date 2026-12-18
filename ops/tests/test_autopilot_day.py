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


def _llm_factory(cost=0.05, verdict="устоял", calls=None, manip=2, links_ok=True):
    def llm(role, system, user, run_id, exclude):
        pay = json.loads(user)
        facts = pay.get("факты") or {}
        news = [n["адрес"] for n in facts.get("новости") or []] or [None]
        comp = (facts.get("компания") or {}).get("адрес")
        if calls is not None:
            calls.append((role, run_id, exclude))
        fam = {"autopilot_recon": "anthropic/x", "autopilot_reviewer": "google/x", "autopilot_critic": "x-ai/x",
               "autopilot_midjudge": "openai/x", "autopilot_card": "anthropic/y"}[role]
        assert fam.split("/")[0] not in (exclude or []), "П10: модель из исключённого семейства"
        body = {"autopilot_recon": {"тезис": "событие двигает спрос", "кто_продаёт": "фонды по правилу ребалансировки",
                                    "макродрайвер": "спрос", "что_опровергнет": "отмена события", "неизвестно": ["сроки"]},
                "autopilot_reviewer": {"звенья": ([{"номер": z["номер"], "ключевое": z["ключевое"],
                                                    "подтверждение": "источник",
                                                    "адрес": news[0] if z["номер"] == 1 else (comp or news[0])}
                                                   for z in pay.get("звенья") or []] if links_ok else []),
                                       "вердикт": "OK"},
                "autopilot_critic": {"главное_возражение": "рынок уже знает", "уже_в_цене": "частично", "манип_балл": manip},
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


def _facts(c, mf, db=None, day=None, cutoff=None):
    return {"цена": {"последнее_закрытие": mf["last_close"], "адрес": f"база:quotes:{c['бумага']}"},
            "новости": [{"заголовок": "событие", "адрес": "https://news.example/1", "дата": "2026-12-08"}],
            "компания": {"имя": "X", "адрес": f"база:fundamentals:{c['бумага']}"}}


def _run(tmp_path, monkeypatch, *, protocol=None, llm=None, court=None, budget=None, **kw):
    monkeypatch.setattr(AP, "_false_breakout", lambda mf: False)
    monkeypatch.setattr(AP, "moved_against", lambda mf, d, **k: False)
    monkeypatch.setattr(AP, "facts_pack", _facts)
    cfg = AP.load_cfg()
    b = budget or AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    return AP.run_day(DAY, cfg=cfg, llm=llm or _llm_factory(), budget=b,
                      scan_fn=lambda d: protocol if protocol is not None else _protocol(),
                      court_fn=court or _court(), fetch=_fetch, journal=tmp_path / "ap.jsonl", out_dir=tmp_path / "out",
                      now=dt.datetime(2026, 12, 9, 7, 20, tzinfo=dt.timezone.utc),
                      log=lambda *a: None, estimate=lambda *a: 0.6, **kw), b


def test_day_ends_with_sealed_bet_shadows_and_card(tmp_path, monkeypatch):
    r, b = _run(tmp_path, monkeypatch)
    assert r["статус"] == "ставка", r.get("журнал_хода")
    assert r["слово"] in ("сильная", "рабочая", "слабая") and 1 <= r["оценка"] <= 10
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
    with pytest.raises(AP.BudgetStop):                       # потолок моделей проекта $500, а не общий $700
        AP.Budget(cfg, DAY, limits=LIMITS, month_total=499.7, spent_day=0, spent_month_ap=0).check("court", "X", 0.6)


def _ap_spent_for(cap_per_day, days_left=16):
    """Сколько автопилот должен был потратить за прошлые дни месяца, чтобы утром вышел нужный дневной потолок."""
    return AP.load_cfg()["money"]["month_cap_usd"] - cap_per_day * days_left


def test_trading_days_left_december():
    cfg = AP.load_cfg()
    assert AP.trading_days_left("2026-12-09", cfg) == 16          # 25.12 биржа закрыта
    assert AP.trading_days_left("2026-12-31", cfg) == 1
    assert AP.trading_days_left("2026-12-01", cfg) == 22


def test_day_cap_is_month_remainder_over_trading_days_left():
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    assert b.days_left == 16 and b.mode == "обычный"
    assert abs(b.day_cap - cfg["money"]["month_cap_usd"] / 16) < 1e-3        # $306 / 16 ≈ $19.1
    assert b.reserve == 9.0 and b.court_cap == 15.0
    # не больше $25, даже если остаток велик и limits.yaml разрешает больше
    big = {"budget": LIMITS["budget"], "per_run_token_budget_usd": {"autopilot": 100.0}}
    assert AP.Budget(cfg, "2026-12-31", limits=big, month_total=0, spent_day=0, spent_month_ap=0).day_cap == 25.0
    # и не больше потолка режима из limits.yaml ($20)
    assert AP.Budget(cfg, "2026-12-31", limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0).day_cap == 20.0


def test_economy_and_scan_only_modes_by_day_cap():
    cfg = AP.load_cfg()
    e = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=_ap_spent_for(10.0))
    assert e.mode == "экономный" and e.economy and not e.scan_only
    assert abs(e.day_cap - 10.0) < 1e-6 and e.court_cap == 10.0 and e.reserve == 4.0
    o = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=_ap_spent_for(5.0))
    assert o.mode == "только_поиск" and o.scan_only and not o.economy and o.reserve == 0.0
    edge = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=_ap_spent_for(12.0))
    assert edge.mode == "обычный"                                  # $12 ровно — уже обычный
    edge6 = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=_ap_spent_for(6.0))
    assert edge6.mode == "экономный"                               # $6 ровно — экономный


def test_other_modes_spending_does_not_shrink_day_cap_but_hits_500_stop():
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=495, spent_day=0, spent_month_ap=0)
    assert b.mode == "обычный"
    with pytest.raises(AP.BudgetStop):                             # общий стоп $500 из limits.yaml действует
        b.check("court", "X", 6.0)


def test_court_broken_then_working_idea(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, court=_court(outcome="РАЗБИТА"))
    assert r["статус"] in ("ставка", "без ставки")
    # разбитая в суде не становится идеей дня
    bets = [x for x in J.read(tmp_path / "ap.jsonl") if x["тип"] == "ставка" and not x["shadow"]]
    assert all((b.get("суд") or {}).get("исход") != "РАЗБИТА" for b in bets)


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
    r = AP.run_day(DAY, cfg=cfg, llm=_llm_factory(), budget=b, scan_fn=boom, fetch=_fetch, court_fn=_court(),
                   journal=tmp_path / "ap.jsonl", out_dir=tmp_path / "out", estimate=lambda *a: 0.6,
                   now=dt.datetime(2026, 12, 9, 7, 20, tzinfo=dt.timezone.utc))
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



def test_resume_after_crash_finishes_same_decision(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, seal=True)
    dec = json.loads((tmp_path / "out" / DAY / "decision.json").read_text(encoding="utf-8"))
    # обрыв между решением и печатью: журнала нет, решение сохранено
    (tmp_path / "ap.jsonl").unlink()
    pathlib.Path(str(tmp_path / "ap.jsonl") + ".anchor.json").unlink()
    (tmp_path / "out" / DAY / "card.json").unlink()

    def no_scan(d):
        raise AssertionError("после обрыва нового отбора быть не должно")
    r2, _ = _run(tmp_path, monkeypatch, protocol=None)  # scan_fn ниже подменим
    assert r2.get("возобновлено") and r2["статус"] == dec["статус"]
    ids = [x["id"] for x in J.read(tmp_path / "ap.jsonl") if x["тип"] == "ставка" and not x["shadow"]]
    assert ids == [dec["ставка"]["id"]]
    assert (tmp_path / "out" / DAY / "card.json").exists() and J.verify(tmp_path / "ap.jsonl")["ok"]


def test_day_lock_blocks_second_process(tmp_path, monkeypatch):
    lock = AP._day_lock(tmp_path / "out" / DAY)
    try:
        r, _ = _run(tmp_path, monkeypatch)
        assert r["статус"].startswith("пропуск") and not (tmp_path / "ap.jsonl").exists()
    finally:
        lock.close()


def test_dry_run_has_no_side_effects(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, seal=False)
    assert not (tmp_path / "ap.jsonl").exists()
    assert not (tmp_path / "out" / "state").exists() and not (tmp_path / "out" / DAY / "card.json").exists()


def test_live_run_only_for_today(tmp_path):
    r = AP.run_day("2026-01-07", cfg=AP.load_cfg(), journal=tmp_path / "ap.jsonl", out_dir=tmp_path / "o")
    assert r["статус"].startswith("отказ") and not (tmp_path / "ap.jsonl").exists()


def test_failed_mandatory_requirement_excludes_idea(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, llm=_llm_factory(manip=9))        # манипуляция 9 при пороге 7
    for x in J.read(tmp_path / "ap.jsonl"):
        if x["тип"] == "ставка" and not x["shadow"]:
            assert x["ступень"] < 2, "идея с проваленным требованием на ступени 2 не может быть идеей дня"


def test_empty_review_is_a_gap_not_a_pass(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, llm=_llm_factory(links_ok=False))
    ideas = r["идеи"]
    assert all(v.get("суд") is None for v in ideas.values())            # без подтверждённых звеньев суда нет
    assert r["статус"] == "ставка" and r["слово"] == "слабая"


def test_budget_restores_from_attempt_files_not_costs(tmp_path):
    costs = tmp_path / "costs.jsonl"
    costs.write_text("\n".join(json.dumps(r) for r in [
        {"ts": f"{DAY}T05:00:00+00:00", "mode": "live", "cost_usd": 3.0, "run_id": "bot_x"},
        {"ts": f"{DAY}T07:12:00+00:00", "mode": "autopilot", "cost_usd": 9.9, "run_id": f"ap_{DAY}_recon_X"}]) + "\n",
        encoding="utf-8")
    st = tmp_path / "state"
    st.mkdir()
    (st / f"reserve_{DAY}.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in [
        {"id": "a", "ступень": "recon", "идея": "T0.US_L", "usd": 0.5},
        {"id": "a", "снят": True, "цена": 0.2},                 # цена известна — считается ровно один раз
        {"id": "b", "ступень": "scan", "идея": None, "usd": 0.3}]) + "\n", encoding="utf-8")       # обрыв: резерв
    (st / "reserve_2026-12-02.jsonl").write_text(json.dumps({"id": "c", "ступень": "court", "идея": "Z", "usd": 1.2},
                                                            ensure_ascii=False) + "\n", encoding="utf-8")
    b = AP.Budget(AP.load_cfg(), DAY, costs_log=costs, limits=LIMITS, reserve_path=st / f"reserve_{DAY}.jsonl")
    assert abs(b.spent_day - 0.5) < 1e-9 and b.by_idea == {"T0.US_L": 0.2} and abs(b.by_stage["scan"] - 0.3) < 1e-9
    assert abs(b.month_ap0 - 1.2) < 1e-9            # открытый резерв прошлого дня месяца не забыт
    assert abs(b.month_other - 3.0) < 1e-9          # строки автопилота в журнале трат лимиты не двоят
    assert b.available("scan") <= b.scan_cap - 0.3 + 1e-9


def test_partial_line_in_attempt_file_is_trimmed(tmp_path):
    res = tmp_path / "state" / f"reserve_{DAY}.jsonl"
    res.parent.mkdir()
    res.write_text(json.dumps({"id": "a", "ступень": "recon", "идея": None, "usd": 0.5}) + "\n" + '{"id": "b", "ст',
                   encoding="utf-8")
    b = AP.Budget(AP.load_cfg(), DAY, costs_log=tmp_path / "none.jsonl", limits=LIMITS, reserve_path=res)
    t = b.reserve_attempt("recon", None, 1.2)
    b2 = AP.Budget(AP.load_cfg(), DAY, costs_log=tmp_path / "none.jsonl", limits=LIMITS, reserve_path=res)
    assert abs(b2.spent_day - 1.7) < 1e-9 and t["id"]


def test_call_bound_uses_prices_and_max_tokens():
    # граница = максимум по цепочке роли: (байты ввода × вход + лимит ответа × выход) × 1.15
    est = AP.call_bound("autopilot_recon", "x" * 1000, "y" * 1000, prices={"anthropic/claude-haiku-5.5": [1e-7, 5e-7],
                        "deepseek/deepseek-chat-v3.1": [2.5e-7, 9.5e-7], "openai/gpt-5-mini": [2.5e-7, 2e-6]})
    assert abs(est - round((2000 * 2.5e-7 + 2000 * 2e-6) * 1.15, 6)) < 1e-9
    unknown = AP.call_bound("autopilot_recon", "x", "y", prices={}, model="vendor/unknown-model")
    assert unknown >= 2000 * 75e-6                       # модели нет ни в каталоге, ни в запасных — дорогая заглушка



def test_quote_address_does_not_confirm_event():
    links = [{"номер": 1, "ключевое": True}, {"номер": 2, "ключевое": True}]
    facts = {"цена": {"адрес": "база:quotes:X"}, "новости": [], "компания": {"адрес": "база:fundamentals:X"}}
    rev = {"звенья": [{"номер": 1, "подтверждение": "источник", "адрес": "база:quotes:X"},
                      {"номер": 2, "подтверждение": "источник", "адрес": "база:fundamentals:X"}]}
    assert AP.link_gaps(links, rev, facts) == [1]          # событие — только новостью; справка о компании — для звена 2


def test_manip_failure_excludes_even_if_judge_not_reached(tmp_path, monkeypatch):
    calls = []
    base = _llm_factory(manip=9, calls=calls)

    def llm(role, system, user, run_id, exclude):
        if role == "autopilot_midjudge":
            raise AP.BudgetStop("нет денег на судью")
        return base(role, system, user, run_id, exclude)
    r, _ = _run(tmp_path, monkeypatch, llm=llm)
    for x in J.read(tmp_path / "ap.jsonl"):
        if x["тип"] == "ставка" and not x["shadow"]:
            assert (x.get("отчёт_§8") or {}).get("7_манипуляции", {}).get("балл_критика") != 9


def test_judge_probability_zero_is_respected(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, court=_court(prob=0.0))
    for x in J.read(tmp_path / "ap.jsonl"):
        if x["тип"] == "ставка" and not x["shadow"]:
            assert x.get("p_суда") != 0.0, "ставка с нулевым шансом суда не может быть идеей дня"


def test_court_quota_is_per_day_in_economy(tmp_path, monkeypatch):
    seen = []
    court = _court(outcome="РАЗБИТА")

    def spy(day, st, key):
        seen.append(key)
        return court(day, st, key)
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=_ap_spent_for(10.0))   # экономный
    assert b.economy
    _run(tmp_path, monkeypatch, court=spy, budget=b)
    assert len(seen) <= cfg["money"]["economy"]["court_n"]


def test_veto_does_not_count_as_broken(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch, court=_court(outcome="ВЕТО"))
    day = [x for x in J.read(tmp_path / "ap.jsonl") if x["тип"] == "день"][0]
    assert not day.get("разбиты") or all(k not in (day.get("вето_суда") or []) for k in day["разбиты"])


def test_recover_yesterday_decision_without_models(tmp_path, monkeypatch):
    r, _ = _run(tmp_path, monkeypatch)
    out = tmp_path / "out" / DAY
    dec = json.loads((out / "decision.json").read_text(encoding="utf-8"))
    (tmp_path / "ap.jsonl").unlink()
    pathlib.Path(str(tmp_path / "ap.jsonl") + ".anchor.json").unlink()
    (out / "card.json").unlink()
    monkeypatch.setattr(AP, "_now", lambda: dt.datetime(2026, 12, 10, 7, 20, tzinfo=dt.timezone.utc))
    done = AP.recover_pending(tmp_path / "out", tmp_path / "ap.jsonl", AP.load_cfg(), skip="2026-12-10")
    assert done == [DAY] and (out / "card.json").exists()
    ids = [x["id"] for x in J.read(tmp_path / "ap.jsonl") if x["тип"] == "ставка" and not x["shadow"]]
    assert ids == [dec["ставка"]["id"]]


def test_card_dates_follow_nyse_calendar():
    cfg = AP.load_cfg()
    assert AP.add_trading_days("2026-12-14", 10, cfg) == "2026-12-29"          # Рождество 25.12 — не сессия
    t = "Записано по цене закрытия " + AP.ENTRY_MARK + ". Срок до " + AP.END_MARK + "."
    assert AP.fill_card(t, "2026-12-14", 10, cfg) == "Записано по цене закрытия 14 декабря. Срок до 29 декабря."


def test_scan_cap_checked_before_call():
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    b.charge("scan", None, 1.4)
    with pytest.raises(AP.BudgetStop):
        b.check("scan", None, 0.2)                   # 1.4 + 0.2 > потолка скана 1.5


def test_unreadable_attempt_file_stops_paid_calls(tmp_path):
    res = tmp_path / "state" / f"reserve_{DAY}.jsonl"
    res.parent.mkdir()
    res.write_text('{"id": "a", "usd": 19.9}\n{битая строка}\n', encoding="utf-8")
    with pytest.raises(AP.BudgetStop):
        AP.Budget(AP.load_cfg(), DAY, costs_log=tmp_path / "c.jsonl", limits=LIMITS, reserve_path=res)


def test_today_spending_does_not_move_day_cap():
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    cap = b.day_cap
    b.check("recon", "X", 0.6)
    b.charge("recon", "X", 0.6)
    assert b.day_cap == cap and b.mode == "обычный"              # пересчёт только утром следующего дня
    b2 = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=19.0, spent_month_ap=19.0)
    assert b2.day_cap == cap                                       # сегодняшние траты не входят в «прошлые дни»
    with pytest.raises(AP.BudgetStop):
        b2.check("court", "X", 0.4)                                # 19.0 + 0.4 > $19.1


def test_unreadable_attempt_folder_stops_paid_calls(tmp_path, monkeypatch):
    res = tmp_path / "state" / f"reserve_{DAY}.jsonl"
    res.parent.mkdir()
    res.write_text('{"id": "a", "usd": 19.9}\n', encoding="utf-8")

    def boom(*a, **k):
        raise PermissionError("нет доступа")
    monkeypatch.setattr(AP.os, "listdir", boom)
    with pytest.raises(AP.BudgetStop):
        AP.Budget(AP.load_cfg(), DAY, costs_log=tmp_path / "c.jsonl", limits=LIMITS, reserve_path=res)


def test_paid_attempts_stop_when_utc_day_changes(monkeypatch):
    b = AP.Budget(AP.load_cfg(), DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    b.clock_check = True
    monkeypatch.setattr(AP, "_now", lambda: dt.datetime(2026, 12, 10, 0, 0, 1, tzinfo=dt.timezone.utc))
    with pytest.raises(AP.BudgetStop):
        b.check("recon", "X", 0.1)


def test_costs_read_error_blocks_reservation(tmp_path, monkeypatch):
    costs = tmp_path / "c.jsonl"
    costs.write_text("", encoding="utf-8")
    b = AP.Budget(AP.load_cfg(), DAY, costs_log=costs, limits=LIMITS, reserve_path=tmp_path / "s" / f"reserve_{DAY}.jsonl")
    import builtins
    real = builtins.open

    def bad(file, mode="r", *a, **k):
        if str(file) == str(costs):
            raise OSError("разовый сбой чтения")
        return real(file, mode, *a, **k)
    monkeypatch.setattr(builtins, "open", bad)
    with pytest.raises(AP.BudgetStop):
        b.check("recon", "X", 0.1)


def test_wrong_field_types_from_model_do_not_break_day(tmp_path, monkeypatch):
    base = _llm_factory()

    def llm(role, system, user, run_id, exclude):
        r = base(role, system, user, run_id, exclude)
        body = json.loads(r["text"])
        if role == "autopilot_recon":
            body["макродрайвер"] = ["медь", "Китай"]          # список вместо строки
            body["неизвестно"] = {"а": "сроки"}               # объект вместо списка
        if role == "autopilot_card":
            body["неизвестно"] = {"x": 1}
        r["text"] = json.dumps(body, ensure_ascii=False)
        return r
    r, _ = _run(tmp_path, monkeypatch, llm=llm)
    assert r["статус"] == "ставка" and not r["линт"]
    bet = [x for x in J.read(tmp_path / "ap.jsonl") if x["тип"] == "ставка" and not x["shadow"]][0]
    assert isinstance(bet["макродрайвер"], str) and bet.get("сессия_входа") == DAY


def test_recon_quota_in_economy(tmp_path, monkeypatch):
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=_ap_spent_for(10.0))
    calls = []
    base = _llm_factory(cost=0.4, calls=calls)
    r, _ = _run(tmp_path, monkeypatch, llm=base, budget=b)
    # экономный режим: квота разведки 3, а не 5
    assert sum(1 for c in calls if c[0] == "autopilot_recon") <= cfg["money"]["economy"]["recon_n"]
    if r["статус"] == "ставка":
        assert "Экономный режим" in r["карточка"]


def test_scan_only_day_no_stress_no_court_grade_capped(tmp_path, monkeypatch):
    cfg = AP.load_cfg()
    b = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=_ap_spent_for(5.0))
    calls, courts = [], []
    court = _court()

    def spy(day, st, key):
        courts.append(key)
        return court(day, st, key)
    r, _ = _run(tmp_path, monkeypatch, llm=_llm_factory(cost=0.1, calls=calls), court=spy, budget=b)
    roles = {c[0] for c in calls}
    assert not courts and not roles & {"autopilot_reviewer", "autopilot_critic", "autopilot_midjudge"}
    assert sum(1 for c in calls if c[0] == "autopilot_recon") <= cfg["money"]["scan_only"]["recon_n"]
    assert "Бюджет месяца на исходе" in r["карточка"]
    if r["статус"] == "ставка":
        assert r["оценка"] <= 5 and r["слово"] == "слабая"


def test_paid_attempts_closed_from_2350_utc(monkeypatch):
    b = AP.Budget(AP.load_cfg(), DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    b.clock_check = True
    monkeypatch.setattr(AP, "_now", lambda: dt.datetime(2026, 12, 9, 23, 51, tzinfo=dt.timezone.utc))
    with pytest.raises(AP.BudgetStop):
        b.check("recon", "X", 0.1)


def test_non_string_address_is_a_gap_not_a_crash():
    links = [{"номер": 1, "ключевое": True}]
    facts = {"новости": [{"адрес": "news:1"}]}
    assert AP.link_gaps(links, {"звенья": [{"номер": 1, "подтверждение": "источник", "адрес": ["news:1"]}]}, facts) == [1]


def test_one_price_scale_for_selection():
    assert AP._one_scale(("2026-12-01", 102.0, 98.0, 100.0, 10, 50.0)) == ("2026-12-01", 51.0, 49.0, 50.0, 10)
    assert AP._one_scale(("2026-12-01", 102.0, 98.0, 100.0, 10, None)) == ("2026-12-01", 102.0, 98.0, 100.0, 10)


def test_no_bet_names_ticker_and_no_zero_ratio():
    """Испытатель 15.12: «Ближе всех была CLF: выигрыш всего в 0,0 раза больше потери» — без имени и с нулём."""
    from orchestrator import autopilot as _AP
    t = _AP.no_bet_text("2026-12-09", {"просмотрено": 15, "разведка": 0}, "CLF.US_L", "выигрыш/потеря 0.0 < 2")
    assert "CLF (Cleveland-Cliffs)" in t and "0,0 раза" not in t and "выигрыша нет вовсе" in t
    assert "(компанию не опознал)" in _AP._named("ZZZQ.US_L")


def test_owner_held_and_discussed_tickers_are_named():
    """Машинист 18.12: 16.12 владелец получил «Ближе всех была MU (компанию не опознал)» — про свой же Micron."""
    from orchestrator import autopilot as _AP
    assert _AP._named("MU.US_S") == "MU (Micron)"
    assert _AP._named("BRK-B.US_L") == "BRK-B (Berkshire Hathaway)"
