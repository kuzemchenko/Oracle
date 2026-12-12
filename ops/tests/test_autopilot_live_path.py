# -*- coding: utf-8 -*-
"""Сквозной тест БОЕВОГО пути автопилота с заглушкой только транспорта (ревью Codex р.3): настоящий
orchestrator.event_first.run_event_first + настоящий StageGuard + настоящий LiveClient; подменён лишь HTTP-ответ
модели (и тяжёлые внешние источники скана). Проверяет: протокол скана собирается со стражем автопилота (раньше —
AttributeError на guard.calls), повтор после 503 укладывается в одну проверку, траты учтены, потолок скана держится."""
import datetime as dt
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

from orchestrator import autopilot as AP          # noqa: E402
from orchestrator import event_first as EF        # noqa: E402
from orchestrator import openrouter as OR         # noqa: E402

DAY = "2026-12-09"
LIMITS = {"budget": {"tokens_usd_month": 500, "total_usd_month": 700}, "per_run_token_budget_usd": {"autopilot": 20.0}}


@pytest.fixture
def transport(monkeypatch):
    """Ответы «сервера» OpenRouter: очередь (код, стоимость). Считает реальные HTTP-попытки."""
    state = {"queue": [], "attempts": 0}

    def one_call(self, model, role_cfg, system, user):
        state["attempts"] += 1
        state.setdefault("max_tokens", []).append(role_cfg.get("max_tokens"))
        kind, cost = state["queue"].pop(0) if state["queue"] else ("ok", 0.01)
        if kind == "503":
            raise OR._Retryable("unavailable", "503 stub")
        return json.dumps({"ok": True}), {"prompt_tokens": 10, "completion_tokens": 5}, cost
    monkeypatch.setattr(OR.LiveClient, "_one_call", one_call)
    monkeypatch.setattr(OR.LiveClient, "RETRY_BACKOFF_S", (0.0, 0.0))
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(OR, "COSTS_LOG", pathlib.Path("/tmp") / f"ap_live_costs_{id(state)}.jsonl")
    return state


def _day(cfg, budget):
    caller = AP.Caller(budget, None, DAY, estimate=lambda *a: 0.05)
    return AP.Day(DAY, cfg, budget, caller, fetch=lambda s: [], seal=False)


def test_live_scan_builds_protocol_with_stage_guard(transport, monkeypatch, tmp_path):
    cfg = AP.load_cfg()
    budget = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    day = _day(cfg, budget)
    # тяжёлые внешние источники скана — заглушки; сам контур event_first — настоящий
    monkeypatch.setattr(EF.ES, "scan_events_live", lambda **k: {
        "источники": {}, "сырых_сигналов": 0, "статистических_после_FDR": 0, "топ_события": [],
        "новостные_события": [], "сигналы": [], "кандидат_события": []})
    calls = []

    def carto(scan, universe, mode, run_id, max_map=10, guard=None):
        c = OR.make_client(mode=mode, run_id=run_id)
        c.cost_guard = guard
        transport["queue"] = [("503", None), ("ok", 0.02)]
        c.complete("generator", "sys", "user", agent_id="event_mapper", output_kind="json")
        calls.append(1)
        return []
    monkeypatch.setattr(EF, "_cartographer_pass", carto)
    monkeypatch.setattr(EF, "_daily_debate_alert", lambda *a, **k: None)
    monkeypatch.setattr(EF.AF, "annotate_ideas", lambda *a, **k: {})
    for fn in ("begin", "note", "outer", "set_outer_total", "finish"):
        monkeypatch.setattr(EF.PROG, fn, lambda *a, **k: None)
    p = AP.live_scan(day)
    assert calls and "граф_отбор" in p
    # каждая HTTP-попытка учитывается: 503 без цены — резерв остаётся тратой, успешная — по цене
    assert p["бюджет_прогона"]["вызовов"] == 2 and p["бюджет_прогона"]["без_стоимости"] == 1
    assert transport["attempts"] == 2                     # 503 и повтор — две HTTP-попытки
    assert transport["max_tokens"][-1] == AP.COURT_MAX_TOKENS   # страж задал жёсткий лимит ответа роли скана
    assert abs(budget.by_stage["scan"] - 0.07) < 1e-9 and abs(budget.spent_day - 0.07) < 1e-9   # 0.05 резерв + 0.02


def test_live_scan_stops_at_scan_cap(transport, monkeypatch):
    cfg = AP.load_cfg()
    budget = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    day = _day(cfg, budget)
    day.caller.estimate = lambda *a: 1.6          # верхняя граница одной попытки больше потолка скана 1.5
    monkeypatch.setattr(EF.ES, "scan_events_live", lambda **k: {
        "источники": {}, "сырых_сигналов": 0, "статистических_после_FDR": 0, "топ_события": [],
        "новостные_события": [], "сигналы": [], "кандидат_события": []})

    def carto(scan, universe, mode, run_id, max_map=10, guard=None):
        c = OR.make_client(mode=mode, run_id=run_id)
        c.cost_guard = guard
        c.complete("generator", "sys", "user", agent_id="event_mapper", output_kind="json")
        return []
    monkeypatch.setattr(EF, "_cartographer_pass", carto)
    monkeypatch.setattr(EF, "_daily_debate_alert", lambda *a, **k: None)
    for fn in ("begin", "note", "outer", "set_outer_total", "finish"):
        monkeypatch.setattr(EF.PROG, fn, lambda *a, **k: None)
    with pytest.raises(AP.ScanIncomplete):
        AP.live_scan(day)
    assert transport["attempts"] == 0 and budget.spent_day == 0      # вызова не было — потолок проверен ДО


def test_live_caller_path_checks_before_and_books_failed_paid_attempt(transport, monkeypatch):
    cfg = AP.load_cfg()
    budget = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
    caller = AP.Caller(budget, None, DAY, estimate=lambda *a: 0.1)

    def one_call(self, model, role_cfg, system, user):
        transport["attempts"] += 1
        if transport["attempts"] == 1:
            e = OR._Retryable("empty", "пустой ответ")
            e.cost = 0.03                                 # платная пустая попытка
            raise e
        return json.dumps({"тезис": "т"}), {}, 0.02
    monkeypatch.setattr(OR.LiveClient, "_one_call", one_call)
    r, model = caller.ask("autopilot_recon", "autopilot_recon", {"x": 1}, stage="recon", idea="X.US_L")
    assert r == {"тезис": "т"}
    assert abs(budget.by_idea["X.US_L"] - 0.05) < 1e-9          # 0.03 пустой + 0.02 успешный



class _Crash(BaseException):
    """Смерть процесса посреди HTTP-запроса (не перехватывается обычными except Exception)."""


def test_restart_after_paid_attempt_keeps_money_and_one_delivery(transport, monkeypatch, tmp_path):
    import autopilot_journal as J
    import bot_autopilot as BA
    cfg = AP.load_cfg()
    costs = tmp_path / "costs.jsonl"
    costs.write_text("", encoding="utf-8")
    res = tmp_path / "state" / f"reserve_{DAY}.jsonl"
    # процесс 1: попытка зарезервирована на диске и отправлена — процесс умер до известной цены
    b1 = AP.Budget(cfg, DAY, costs_log=costs, limits=LIMITS, reserve_path=res)
    caller = AP.Caller(b1, None, DAY, estimate=lambda *a: 0.4)

    def die(self, model, role_cfg, system, user):
        transport["attempts"] += 1
        raise _Crash()
    monkeypatch.setattr(OR.LiveClient, "_one_call", die)
    with pytest.raises(_Crash):
        caller.ask("autopilot_recon", "autopilot_recon", {"x": 1}, stage="recon", idea="X.US_L")
    # процесс 2: бюджет восстановлен с диска — неснятый резерв = трата (деньги не потеряны)
    b2 = AP.Budget(cfg, DAY, costs_log=costs, limits=LIMITS, reserve_path=res)
    assert abs(b2.spent_day - 0.4) < 1e-9 and abs(b2.by_idea["X.US_L"] - 0.4) < 1e-9
    # доставка: бот отправил карточку и умер до отметки «отправлено» — после рестарта второй раз не шлёт
    out = tmp_path / "out"
    (out / DAY).mkdir(parents=True)
    (out / DAY / "card.json").write_text(json.dumps({"дата": DAY, "статус": "без ставки", "ставка": None,
                                                     "текст": "Идея дня: ставки нет.\n" + AP.FRAME},
                                                    ensure_ascii=False), encoding="utf-8")

    state_file = tmp_path / "bot_state.json"

    class Bot:
        """Состояние бота — с ДИСКА, как в бою (рестарт = новый объект, читающий файл)."""
        def __init__(self):
            self.state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
            self.chat_id, self.sent = 1, []
            self.tg = type("T", (), {"send_message": lambda *a, **k: None})()

        def save(self):
            state_file.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")

        def _send_card(self, text, kb):
            self.sent.append(text)
            return 555

        def _log_delivery(self, *a, **k):
            pass
    bot = Bot()
    now = dt.datetime(2026, 12, 9, 7, 45, tzinfo=dt.timezone.utc)
    _freeze_bot_clock(monkeypatch, BA)
    monkeypatch.setattr(BA, "mark_sent", lambda *a, **k: (_ for _ in ()).throw(_Crash()))
    with pytest.raises(_Crash):
        BA.tick(bot, now, pres={"autopilot_push": True}, out_dir=out)
    monkeypatch.undo()
    _freeze_bot_clock(monkeypatch, BA)
    bot2 = Bot()                                              # рестарт: состояние читается с диска
    assert BA.tick(bot2, now + dt.timedelta(minutes=2), pres={"autopilot_push": True}, out_dir=out) is None
    assert len(bot.sent) == 1 and bot2.sent == []



def test_price_recorded_before_crash_counts_once(transport, tmp_path):
    cfg = AP.load_cfg()
    res = tmp_path / "state" / f"reserve_{DAY}.jsonl"
    b1 = AP.Budget(cfg, DAY, costs_log=tmp_path / "c.jsonl", limits=LIMITS, reserve_path=res)
    t = b1.reserve_attempt("recon", "X", 0.4)
    b1.settle_attempt(t, 0.01)                       # цена записана в файл попыток; процесс умер до журнала трат
    b2 = AP.Budget(cfg, DAY, costs_log=tmp_path / "c.jsonl", limits=LIMITS, reserve_path=res)
    assert abs(b2.spent_day - 0.01) < 1e-9 and abs(b2.by_idea["X"] - 0.01) < 1e-9


def test_budget_stop_inside_client_is_a_stop_not_a_model_error(transport, monkeypatch):
    cfg = AP.load_cfg()
    budget = AP.Budget(cfg, DAY, limits=LIMITS, month_total=0, spent_day=19.9, spent_month_ap=19.9)
    caller = AP.Caller(budget, None, DAY, estimate=lambda *a: 0.5)
    with pytest.raises(AP.BudgetStop):
        caller.ask("autopilot_card", "autopilot_card", {"x": 1}, stage="card", idea=None)
    assert transport["attempts"] == 0


def _freeze_bot_clock(monkeypatch, BA):
    """bot_autopilot сверяет день карточки с НАСТОЯЩИМИ часами (S.now_utc); тест зашит на DAY — часы замораживаются,
    иначе после DAY тест падает по календарю, а не по коду (машинист 11.12)."""
    monkeypatch.setattr(BA.S, "now_utc", lambda: dt.datetime.fromisoformat(DAY + "T08:00:00+00:00"))


def test_telegram_timeout_does_not_cause_resend(tmp_path, monkeypatch):
    import bot_autopilot as BA
    _freeze_bot_clock(monkeypatch, BA)
    out = tmp_path / "out"
    (out / DAY).mkdir(parents=True)
    (out / DAY / "card.json").write_text(json.dumps({"дата": DAY, "статус": "без ставки", "ставка": None,
                                                     "текст": "Идея дня: ставки нет.\n" + AP.FRAME},
                                                    ensure_ascii=False), encoding="utf-8")

    class Bot:
        def __init__(self):
            self.state, self.chat_id, self.sent = {}, 1, []

        def save(self):
            pass

        def _send_card(self, text, kb):
            self.sent.append(text)
            return None                                  # тайм-аут: Telegram мог принять сообщение

        def _log_delivery(self, *a, **k):
            pass
    bot = Bot()
    now = dt.datetime(2026, 12, 9, 7, 45, tzinfo=dt.timezone.utc)
    BA.tick(bot, now, pres={"autopilot_push": True}, out_dir=out)
    BA.tick(bot, now + dt.timedelta(minutes=1), pres={"autopilot_push": True}, out_dir=out)
    bot2 = Bot()
    BA.tick(bot2, now + dt.timedelta(hours=5), pres={"autopilot_push": True}, out_dir=out)
    assert len(bot.sent) == 1 and bot2.sent == []
