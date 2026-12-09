# -*- coding: utf-8 -*-
"""Тесты автопилота в боте (карточка, ответы, «нет ответа») и табло точности."""
import datetime as dt
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

import bot_autopilot as BA       # noqa: E402
import autopilot_journal as J    # noqa: E402
import autopilot_board as B      # noqa: E402


import pytest                    # noqa: E402


@pytest.fixture(autouse=True)
def _fixed_real_clock(monkeypatch):
    """tick сверяет «настоящие» часы с днём карточки (смена суток за время тика). Тесты задают время явно — настоящие
    часы фиксируются на начало декабря 2026, иначе тест с датой 08.12 падал, как только календарь уходил на 09.12."""
    monkeypatch.setattr(BA.S, "now_utc", lambda: dt.datetime(2026, 12, 1, 0, 0, tzinfo=dt.timezone.utc))


class _TG:
    def __init__(self):
        self.sent = []

    def send_message(self, chat, text, reply_markup=None):
        self.sent.append(text)
        return {"message_id": 1}


class _Bot:
    def __init__(self):
        self.state, self.chat_id, self.tg = {}, 42, _TG()
        self.cards, self.deliveries = [], []

    def save(self):
        pass

    def _send_card(self, text, kb):
        self.cards.append(text)
        return 777

    def _log_delivery(self, kind, **kw):
        self.deliveries.append(kind)


def _card(tmp, day="2026-12-09", status="ставка"):
    p = tmp / day
    p.mkdir(parents=True)
    (p / "card.json").write_text(json.dumps({"дата": day, "статус": status, "текст": "Идея дня…\nИсследовательский инструмент, не инвестиционная рекомендация.", "ставка": "ap_x"},
                                            ensure_ascii=False), encoding="utf-8")


def test_card_sent_once_after_time(tmp_path):
    _card(tmp_path)
    bot = _Bot()
    early = dt.datetime(2026, 12, 9, 7, 0, tzinfo=dt.timezone.utc)
    late = dt.datetime(2026, 12, 9, 7, 45, tzinfo=dt.timezone.utc)
    assert BA.tick(bot, early, pres={"autopilot_push": True}, out_dir=tmp_path) is None
    assert BA.tick(bot, late, pres={"autopilot_push": True}, out_dir=tmp_path) == 777
    assert BA.tick(bot, late, pres={"autopilot_push": True}, out_dir=tmp_path) is None   # второй раз не шлёт
    assert bot.cards[0].startswith("Идея дня…") and len(bot.cards) == 1 and bot.state["autopilot_cards"][-1]["bet_id"] == "ap_x"
    assert BA.tick(_Bot(), late, pres={"autopilot_push": False}, out_dir=tmp_path) is None


def test_reply_recorded_and_no_answer(tmp_path):
    bot = _Bot()
    sent = dt.datetime(2026, 12, 9, 7, 45, tzinfo=dt.timezone.utc)
    bot.state["autopilot_card"] = {"bet_id": "ap_x", "mid": 777, "sent_at": sent.isoformat(), "replied": False}
    path = tmp_path / "dec.jsonl"
    assert not BA.capture_reply(bot, 42, "что думаешь про нефть?", {}, now=sent, path=path)   # обычный вопрос
    assert BA.capture_reply(bot, 42, "Против, рынок уже знает", {}, now=sent + dt.timedelta(hours=2), path=path)
    rec = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert rec["verdict"] == "против" and rec["bet_id"] == "ap_x" and rec["text"] == "рынок уже знает"
    bot2 = _Bot()
    bot2.state["autopilot_card"] = {"bet_id": "ap_y", "mid": 1, "sent_at": sent.isoformat(), "replied": False}
    assert not BA.no_answer(bot2, sent + dt.timedelta(hours=23), path=path)
    assert BA.no_answer(bot2, sent + dt.timedelta(hours=25), path=path)
    last = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert last["verdict"] == "нет ответа" and last["bet_id"] == "ap_y"


def test_reply_quote_without_keyword_is_comment(tmp_path):
    bot = _Bot()
    sent = dt.datetime(2026, 12, 9, 7, 45, tzinfo=dt.timezone.utc)
    bot.state["autopilot_card"] = {"bet_id": "ap_x", "mid": 777, "sent_at": sent.isoformat(), "replied": False}
    assert BA.capture_reply(bot, 42, "интересно, а сроки?", {"reply_to_message": {"message_id": 777}},
                            now=sent, path=tmp_path / "d.jsonl")
    assert json.loads((tmp_path / "d.jsonl").read_text(encoding="utf-8"))["verdict"] == "комментарий"


def test_board_compute_and_text(tmp_path):
    j = tmp_path / "ap.jsonl"
    for i, (res, shadow, word) in enumerate([(0.08, False, "рабочая"), (-0.03, False, "слабая"), (0.02, True, "слабая")]):
        b = {"id": f"b{i}", "дата": "2026-12-01", "бумага": "X.US", "направление": "лонг", "W": 0.1, "L": 0.05,
             "c": 0.002, "p": 0.5, "p_кода": 0.45, "E": 0.02, "отношение": 2.0, "срок_дней": 10, "оценка": 6,
             "слово": word, "ступень": 2, "круг": 1, "shadow": shadow, "потрачено_usd": 3.0 + i}
        J.seal_bet(b, path=j)
        J.append({"тип": "вход", "ref": f"b{i}", "дата_входа": "2026-12-01", "цена_входа": 100}, path=j)
        J.append({"тип": "исход", "ref": f"b{i}", "исход": "цель" if res > 0 else "выход", "дата_выхода": "2026-12-05",
                  "результат": res}, path=j)
    prices = {"SPY.US": {"2026-12-01": 100, "2026-12-05": 101}, "DBC.US": {"2026-12-01": 20, "2026-12-05": 20}}
    board = B.compute(journal=j, decisions=tmp_path / "none.jsonl", prices=prices)
    assert board["ставки"]["закрыто"] == 2 and board["тени"]["закрыто"] == 1
    assert board["мало_данных"] and board["brier"] == 0.25
    assert abs(board["бенчмарк_средний"] - 0.006) < 1e-9
    t = B.text(board, monthly=True)
    assert "Мало данных" in t and B.FRAME in t and "Рынок (60% SPY + 40% DBC)" in t



def test_each_card_has_its_own_reply_window(tmp_path):
    bot = _Bot()
    mon = dt.datetime(2026, 12, 7, 9, 0, tzinfo=dt.timezone.utc)
    tue = dt.datetime(2026, 12, 8, 7, 45, tzinfo=dt.timezone.utc)
    bot.state["autopilot_cards"] = [{"bet_id": "mon", "mid": 1, "sent_at": mon.isoformat(), "replied": False},
                                    {"bet_id": "tue", "mid": 2, "sent_at": tue.isoformat(), "replied": False}]
    path = tmp_path / "d.jsonl"
    now = tue + dt.timedelta(minutes=30)
    # цитата понедельничной карточки — ответ уходит на понедельничную ставку, а не на вторничную
    assert BA.capture_reply(bot, 42, "против", {"reply_to_message": {"message_id": 1}}, now=now, path=path)
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["bet_id"] == "mon"
    # просто слово — последней открытой (вторничной)
    assert BA.capture_reply(bot, 42, "согласен", {}, now=now, path=path)
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["bet_id"] == "tue"



def test_expired_quote_is_not_moved_to_new_card(tmp_path):
    bot = _Bot()
    mon = dt.datetime(2026, 12, 7, 7, 45, tzinfo=dt.timezone.utc)
    tue = dt.datetime(2026, 12, 8, 7, 45, tzinfo=dt.timezone.utc)
    bot.state["autopilot_cards"] = [{"bet_id": "mon", "mid": 1, "sent_at": mon.isoformat(), "replied": False},
                                    {"bet_id": "tue", "mid": 2, "sent_at": tue.isoformat(), "replied": False}]
    path = tmp_path / "d.jsonl"
    assert BA.capture_reply(bot, 42, "против", {"reply_to_message": {"message_id": 1}},
                            now=tue + dt.timedelta(hours=2), path=path)
    assert not path.exists()                         # ничего не записано на вторничную ставку
    assert "закрыто" in bot.tg.sent[-1]


def test_missed_card_of_previous_day_is_delivered_after_grace(tmp_path):
    _card(tmp_path, day="2026-12-08")
    bot = _Bot()
    now = dt.datetime(2026, 12, 9, 11, 0, tzinfo=dt.timezone.utc)        # сегодняшней нет и после ожидания
    assert BA.tick(bot, now, pres={"autopilot_push": True}, out_dir=tmp_path) == 777
    assert bot.state["autopilot_cards"][-1]["day"] == "2026-12-08"


def test_one_card_per_day_older_archived(tmp_path):
    _card(tmp_path, day="2026-12-07")
    (tmp_path / "2026-12-08").mkdir()
    (tmp_path / "2026-12-08" / "card.json").write_text(json.dumps({"дата": "2026-12-08", "статус": "ставка",
                                                                   "текст": "сегодня\nИсследовательский инструмент, не инвестиционная рекомендация.", "ставка": "ap_t"},
                                                                  ensure_ascii=False), encoding="utf-8")
    bot = _Bot()
    t = dt.datetime(2026, 12, 8, 7, 45, tzinfo=dt.timezone.utc)
    assert BA.tick(bot, t, pres={"autopilot_push": True}, out_dir=tmp_path) == 777
    assert BA.tick(bot, t + dt.timedelta(minutes=5), pres={"autopilot_push": True}, out_dir=tmp_path) is None
    assert len(bot.cards) == 1 and bot.cards[0].startswith("сегодня")   # одна карточка в день, сегодняшняя
    old = json.loads((tmp_path / "2026-12-07" / "card.json").read_text(encoding="utf-8"))
    assert old.get("архив") and not old.get("отправлено")



def test_card_failing_lint_is_not_sent_as_is(tmp_path):
    (tmp_path / "2026-12-09").mkdir()
    (tmp_path / "2026-12-09" / "card.json").write_text(json.dumps({"дата": "2026-12-09", "статус": "ставка",
                                                                   "текст": "без рамки", "ставка": "ap_z"},
                                                                  ensure_ascii=False), encoding="utf-8")
    bot = _Bot()
    BA.tick(bot, dt.datetime(2026, 12, 9, 7, 45, tzinfo=dt.timezone.utc), pres={"autopilot_push": True}, out_dir=tmp_path)
    assert bot.cards and "не прошёл проверку" in bot.cards[0] and "без рамки" not in bot.cards[0]
    from orchestrator import autopilot as _AP
    assert not _AP.lint_card(bot.cards[0], 1800)            # само уведомление проходит линтер


def test_two_bot_instances_send_once(tmp_path):
    _card(tmp_path)
    a, b = _Bot(), _Bot()                                 # два экземпляра с РАЗНЫМ состоянием в памяти
    t = dt.datetime(2026, 12, 9, 7, 45, tzinfo=dt.timezone.utc)
    BA.tick(a, t, pres={"autopilot_push": True}, out_dir=tmp_path)
    BA.tick(b, t, pres={"autopilot_push": True}, out_dir=tmp_path)
    assert len(a.cards) + len(b.cards) == 1


def test_tick_started_before_midnight_does_not_take_previous_day_slot(tmp_path, monkeypatch):
    _card(tmp_path, day="2026-12-08")
    bot = _Bot()
    monkeypatch.setattr(BA.S, "now_utc", lambda: dt.datetime(2026, 12, 9, 0, 0, 1, tzinfo=dt.timezone.utc))
    started = dt.datetime(2026, 12, 8, 23, 59, 59, tzinfo=dt.timezone.utc)
    assert BA.tick(bot, started, pres={"autopilot_push": True}, out_dir=tmp_path) is None
    assert not (tmp_path / "state" / "delivery_2026-12-08.claim").exists()


def test_no_delivery_outside_morning_window(tmp_path):
    _card(tmp_path)
    bot = _Bot()
    assert BA.tick(bot, dt.datetime(2026, 12, 9, 23, 59, tzinfo=dt.timezone.utc), pres={"autopilot_push": True},
                   out_dir=tmp_path) is None and bot.cards == []



def test_board_does_not_mix_raw_into_adjusted(monkeypatch, tmp_path):
    rows = [("2026-12-01", 100.0, None), ("2026-12-05", 55.0, 50.0)]
    monkeypatch.setattr(B.J, "closes", lambda sym, since, fetch=None: rows)
    j = tmp_path / "ap.jsonl"
    J.seal_bet({"id": "b", "дата": "2026-12-01", "бумага": "X.US", "направление": "лонг", "W": 0.1, "L": 0.05,
                "c": 0.0, "p": 0.5, "E": 0.01, "отношение": 2.0, "срок_дней": 3, "оценка": 5, "слово": "слабая",
                "ступень": 1, "круг": 1}, path=j)
    J.append({"тип": "вход", "ref": "b", "дата_входа": "2026-12-01", "цена_входа": 100}, path=j)
    J.append({"тип": "исход", "ref": "b", "исход": "срок", "дата_выхода": "2026-12-05", "результат": 0.0}, path=j)
    board = B.compute(journal=j, decisions=tmp_path / "n.jsonl")
    assert board["бенчмарк_средний"] is None and board["бенчмарк_сопоставимых"] == 0


def test_autopilot_internal_scan_is_not_pushed_as_report(tmp_path):
    import bot_reports as R
    for rid in ("ap_2026-12-09_scan", "ef_20261209T090000Z"):
        (tmp_path / f"{rid}.json").write_text(json.dumps({"run_id": rid, "ts": "2026-12-09T07:20:00+00:00"}),
                                              encoding="utf-8")
    ids = [p["run_id"] for p in R.new_runs([], logs_dir=tmp_path)]
    assert ids == ["ef_20261209T090000Z"]
