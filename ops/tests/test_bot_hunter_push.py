# -*- coding: utf-8 -*-
"""Тик доставки идей охотника (вопрос владельца 02.11: «MP так и не попала в Telegram»).

Закрепляет (ре-гейт №2 02.11): канал за флагом hunter_push; гейт = lint_hunter_idea
(правила «Идеи дня» + рамка «не рекомендация» КОДОМ + запрет вероятностных слов даже
прописью — Инв#6/П16); новый файл уходит один раз (дедуп по имени); битый текст — не
уходит, заметка в дозор; сбой сети в середине цикла НЕ теряет отметки уже доставленных
(state пишется по-событийно — иначе дубль-пуши владельцу); боевой файл MP чист."""
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ops"))
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops" / "tests"))

import bot as BOT                    # noqa: E402
import presentation_lint as PL       # noqa: E402
from test_bot_v2_loop import _bot    # noqa: E402

GOOD = ("Идея дня — проверочная идея. MP Materials (MP) — добытчик редкоземов: ставлю на рост.\n\n"
        "Что это значит для тебя. Ничего делать не нужно.\n\n"
        "Что делать. Ждать. Цель $51.44, стоп $35.61, сверка 15 декабря. Решение за тобой.\n"
        "Это исследовательский инструмент, не инвестиционная рекомендация.")

MD = ("# Исследование\n\nИсточники: https://www.reuters.com/a (2026-10-30), "
      "https://finance.yahoo.com/b (2026-10-31) — каждый несущий факт с датой.\n" * 3)

ODDS = GOOD.replace("Ждать.", "Ждать. Выплата примерно четыре к одному, "
                               "а шанс срыва — около трети.")


def _pres_on():
    return {"hunter_push": True}


def _setup(tmp_path, monkeypatch, files, no_md=(), no_card=(), verdict="PASS"):
    """Ревью 02.11: новая идея обязана иметь §9-карточку и пройти серверный шлагбаум и суд
    разных семейств — заготовка кладёт карточку к каждому файлу и ставит заглушку суда."""
    import json as _json
    import datetime as _dt
    from ops import hunter_seal as HS, hunter_court as HC
    import orchestrator.universe_resolver as U
    from test_idea_gate import CARD
    monkeypatch.setattr(BOT, "ROOT", tmp_path)
    monkeypatch.setattr(BOT.R, "load_presentation", _pres_on)
    monkeypatch.setattr(HS, "MAX_SEAL_LAG_DAYS", 10 ** 6)        # имена тестов датированы жёстко
    # серверные котировки: свежее закрытие «вчера» (возраст цены сервер меряет по своему дню),
    # закрытие в день повода — как в карточке, ряд для σ базы шума
    _last = (_dt.datetime.now(_dt.timezone.utc).date() - _dt.timedelta(days=1)).isoformat()
    _closes = [39.57 * (1.03 if i % 2 else 0.97) for i in range(60)] + [39.57]
    prices = {"last_close": 39.57, "last_date": _last, "trigger_close": CARD["trigger_close"],
              "closes": _closes}
    monkeypatch.setattr(HS, "_server_prices",
                        lambda a, td=None, con=None: (dict(prices, trigger_date=td)
                                                      if prices.get("last_close") else None))
    monkeypatch.setattr(U, "is_sealable", lambda a, **k: True)
    import idea_gate as G
    from ops import idea_gate as G2
    _today = _dt.date(2026, 11, 2)
    for mod in (G, G2):                                        # шлагбаум считает от даты карточки
        _orig = mod.check
        monkeypatch.setattr(mod, "check", lambda c, today=None, horizon_from=None, _o=_orig:
                            _o(c, today=_today, horizon_from=None))
    calls = []
    monkeypatch.setattr(HC, "judge_card", lambda card, **k: (calls.append(card) or (
        {"verdict": verdict, "objection": "проверить спрос", "evidence": "«x»"} if verdict else None),
        None if verdict else "нет ключа"))
    d = tmp_path / "reports" / "ideas"
    d.mkdir(parents=True)
    for name, text in files:
        (d / name).write_text(text, encoding="utf-8")
        if name not in no_md:                        # П8: исследование с источниками рядом
            (d / name.replace(".push.txt", ".md")).write_text(MD, encoding="utf-8")
        if name not in no_card:
            (d / name.replace(".push.txt", ".card.json")).write_text(
                _json.dumps(CARD, ensure_ascii=False), encoding="utf-8")
    b = _bot()
    notes = []
    monkeypatch.setattr(b, "_notice_dozor", lambda t: notes.append(t))
    monkeypatch.setattr(b, "_notice_owner", lambda t: notes.append(t))      # аудит 03.11: владельцу
    b._test_prices = prices                                     # тест может «уронить» котировки
    return b, notes


def test_hunter_push_delivers_once_and_lints(tmp_path, monkeypatch):
    b, notes = _setup(tmp_path, monkeypatch, [
        ("idea_2026-11-01_MP.push.txt", GOOD),
        ("idea_2026-11-02_BAD.push.txt", "Жаргон: каскад и edge 🚀"),
        ("idea_2026-11-03_ODDS.push.txt", ODDS),
    ])
    b._tick_hunter_ideas()
    sent = [t for _c, t, _k in b.tg.sent]
    assert any("проверочная идея" in t for t in sent)
    assert not any("каскад" in t for t in sent), "битый текст не должен уходить"
    assert not any("четыре к одному" in t for t in sent), \
        "вероятностные слова без расчёта/печати §9 не должны уходить (Инв#6/П16)"
    assert any("BAD" in n for n in notes) and any("ODDS" in n for n in notes)
    n = len(b.tg.sent)
    b._tick_hunter_ideas()                       # повтор — дедуп (по имени+хешу содержимого)
    assert len(b.tg.sent) == n
    assert sorted({k.split("@")[0] for k in b.state["hunter_pushed"]}) == [
        "idea_2026-11-01_MP.push.txt", "idea_2026-11-02_BAD.push.txt",
        "idea_2026-11-03_ODDS.push.txt"]
    # владелец 04.11: брак не прячется — показан «для обсуждения» без битого текста
    assert sum("показываю для обсуждения" in t for t in sent) == 2


def test_hunter_fixed_file_redelivered(tmp_path, monkeypatch):
    """Перепроверка №3: брак не хоронит файл навечно — починенная версия (новый хеш)
    доставляется; доставленная версия повторно не уходит."""
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_F.push.txt", "Жаргон: каскад")])
    b._tick_hunter_ideas()
    assert notes and len(b.tg.sent) == 1 and "показываю для обсуждения" in b.tg.sent[0][1]
    assert "каскад" not in b.tg.sent[0][1]                        # битый текст не уходит
    f = tmp_path / "reports" / "ideas" / "idea_2026-11-02_F.push.txt"
    f.write_text(GOOD, encoding="utf-8")
    b._tick_hunter_ideas()
    assert any("проверочная идея" in t and "вот полная записка" in t for _c, t, _k in b.tg.sent)
    assert b.tg.sent[-1][2] is None                               # кнопки уже под первым показом
    n = len(b.tg.sent)
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == n


def test_hunter_flag_off_sends_nothing(tmp_path, monkeypatch):
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-01_MP.push.txt", GOOD)])
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"hunter_push": False})
    b._tick_hunter_ideas()
    assert not b.tg.sent and not b.state.get("hunter_pushed")


def test_hunter_network_failure_keeps_delivered_marks(tmp_path, monkeypatch):
    """Сбой сети на ВТОРОМ файле: первый уже доставлен и ОТМЕЧЕН (нет дубля на ретрае),
    второй не отмечен (ретрай следующим тиком); заметка о lint-браке не дублируется."""
    import json as _json
    from test_idea_gate import CARD
    b, notes = _setup(tmp_path, monkeypatch, [
        ("idea_2026-11-01_A.push.txt", GOOD),
        ("idea_2026-11-02_BAD.push.txt", "Жаргон: каскад"),
        ("idea_2026-11-03_B.push.txt", GOOD.replace("проверочная", "вторая")
         .replace("MP Materials (MP) — добытчик редкоземов", "CF Industries (CF) — производитель удобрений")),
    ])
    cf = {**CARD, "ticker": "CF.US", "name": "CF Industries", "spec9": {**CARD["spec9"], "asset": "CF.US"}}
    (tmp_path / "reports" / "ideas" / "idea_2026-11-03_B.card.json").write_text(
        _json.dumps(cf, ensure_ascii=False), encoding="utf-8")
    calls = {"n": 0}

    def flaky(text, kb):
        calls["n"] += 1
        return None if "вторая" in text else 1   # сеть падает только на файле B

    monkeypatch.setattr(b, "_send_card", flaky)
    b._tick_hunter_ideas()
    assert sorted({k.split("@")[0] for k in b.state["hunter_pushed"]}) == [
        "idea_2026-11-01_A.push.txt", "idea_2026-11-02_BAD.push.txt"]
    assert len(notes) == 1
    b._tick_hunter_ideas()                       # «сеть починилась» — но наш стаб всё ещё падает
    # A один раз, показ брака BAD один раз (владелец 04.11), B — дважды (ретрай)
    assert calls["n"] == 4, "ретрай только недоставленного файла B (A и показ BAD не дублируются)"
    assert len(notes) == 1, "заметка о том же битом файле не спамится в дозор"


def test_hunter_requires_research_md(tmp_path, monkeypatch):
    """Перепроверка №2 02.11 (П8): пуш без файла исследования с источниками рядом — брак.
    Перепроверка №4: брак не вечный — появился .md → идея доставляется; дозор не спамится."""
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_X.push.txt", GOOD)],
                      no_md=("idea_2026-11-02_X.push.txt",))
    b._tick_hunter_ideas()
    assert not b.tg.sent and notes and "источник" in notes[0]
    b._tick_hunter_ideas()
    assert len(notes) == 1                       # повтор без .md — заметка одна
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_X.md").write_text(MD, encoding="utf-8")
    b._tick_hunter_ideas()
    assert any("проверочная идея" in t for _c, t, _k in b.tg.sent)


def test_odds_wordforms_blocked():
    """Перепроверка №2 02.11: обходы запрета прописью закрыты; величины хода — живут."""
    for bad in ("Выплата один к четырём.", "Сбывается в девяти случаях из десяти.",
                "Вероятно, продлят паузу.", "Срыв в трети случаев.", "Шансы невелики.",
                "Сбывается в 65% случаев.", "Выплата 4 к 1.", "В девяти случаях из 10."):
        assert PL.odds_markers(bad), bad
    assert not PL.odds_markers("Бумага прибавила половину и стоит вдвое ниже пика.")


def test_odds_inside_quotes_blocked_for_hunter():
    """Перепроверка №3: кавычки охотника — его же текст, «Суд сказал: «шанс 65%»» не лазейка."""
    bad = GOOD.replace("Ждать.", "Ждать. Суд сказал: «шанс 65%, четыре к одному».")
    assert any("вероятностные" in v for v in PL.lint_hunter_idea(bad))
    spam = GOOD.replace("Ждать.", "Ждать. «" + " ".join(str(i) for i in range(1, 21)) + "».")
    assert any("число-спам" in v for v in PL.lint_hunter_idea(spam))


def test_battle_mp_file_passes_hunter_lint():
    """Боевой файл идеи дня (MP, охота v3 02.11) обязан проходить кодовый гейт канала и быть
    согласован со своей §9-карточкой — иначе мост молчит и жалоба владельца вернётся."""
    import json as _json
    from ops import hunter_seal as HS
    card = _json.loads((ROOT / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").read_text("utf-8"))
    assert HS.push_card_mismatch((ROOT / "reports" / "ideas" / "idea_2026-11-02_MP.push.txt")
                                 .read_text("utf-8"), card) is None
    p = ROOT / "reports" / "ideas" / "idea_2026-11-02_MP.push.txt"
    viol = PL.lint_hunter_idea(p.read_text(encoding="utf-8"))
    assert viol == [], viol


def test_hunter_push_carries_buttons_footer_and_seals(tmp_path, monkeypatch):
    """Архитектура 02.11: идея охотника — главная идея дня. Перед доставкой карточка §9
    печатается (трек hunter_idea), в пуш КОДОМ дописывается строка о печати и счёт метода,
    под пушем — кнопки V2; «Качаем» работает по этой идее."""
    import json as _json
    from ops import hunter_seal as HS                 # ТО ЖЕ имя модуля, что импортирует бот
    sys.path.insert(0, str(ROOT / "ops" / "tests"))
    from test_idea_gate import CARD
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    monkeypatch.setattr(HS, "OUTC", tmp_path / "out.jsonl")
    import orchestrator.universe_resolver as U
    monkeypatch.setattr(U, "is_sealable", lambda a, **k: True)
    import datetime as _dt
    day = _dt.datetime.now(_dt.timezone.utc).date().isoformat()   # печать задним числом запрещена
    b, notes = _setup(tmp_path, monkeypatch, [(f"idea_{day}_MP.push.txt", GOOD)])
    (tmp_path / "reports" / "ideas" / f"idea_{day}_MP.card.json").write_text(
        _json.dumps(CARD, ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_ideas()
    assert not notes, notes
    _c, text, kb = b.tg.sent[-1]
    assert "Записал в журнал проверку: закроется ли MP выше 45" in text
    assert "Счёт метода охотника" in text
    assert text.rstrip().endswith("не инвестиционная рекомендация.")   # рамка — последней
    datas = [btn["callback_data"] for row in kb["inline_keyboard"] for btn in row]
    assert f"v:q:h_{day}_MP" in datas
    lid = b.state["last_idea_day"]
    assert lid["lead"] == "MP.US" and lid["source"] == "hunter"
    rows = [_json.loads(x) for x in pred.read_text("utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["kind"] == "hunter_idea"


def test_hunter_changed_after_delivery_goes_once_as_update(tmp_path, monkeypatch):
    """Перепроверка 02.11: «обновлённая версия» — только для версии, доставленной НОВЫМ кодом
    (явный список hunter_delivered); без суда и без второй ставки. Легаси-отметка «просто имя»
    (старый код так помечал и доставку, и брак) — файл не пересылается вовсе."""
    upd = GOOD.replace("Что делать.", "Что изменилось. Отчёт 5 ноября вышел — план прежний.\n\nЧто делать.")
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-01_MP.push.txt", upd)])
    b.state["hunter_delivered"] = ["idea_2026-11-01_MP.push.txt@0000000000"]   # доставлена прежняя версия
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 1 and b.tg.sent[0][1].startswith("Обновлённая версия записки")
    assert "Что изменилось. Отчёт 5 ноября вышел" in b.tg.sent[0][1]
    assert "новой ставки не делаю" in b.tg.sent[0][1]
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 1                                          # обновление — один раз
    b2, _n2 = _setup(tmp_path / "legacy", monkeypatch, [("idea_2026-11-01_MP.push.txt", GOOD)])
    b2.state["hunter_pushed"] = ["idea_2026-11-01_MP.push.txt"]
    b2._tick_hunter_ideas()
    assert not b2.tg.sent


def test_empty_md_is_not_a_source(tmp_path, monkeypatch):
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_E.push.txt", GOOD)],
                      no_md=("idea_2026-11-02_E.push.txt",))
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_E.md").write_text("", encoding="utf-8")
    b._tick_hunter_ideas()
    assert not b.tg.sent and notes


def test_server_observation_not_pushed_as_lead_but_idea_is(tmp_path, monkeypatch):
    """Архитектура 02.11: утренняя «Наблюдение дня» (защищать нечего) главным пушем не уходит,
    прогон помечен обработанным; защищаемая «Идея дня» от сервера уходит как раньше."""
    import bot_state as S
    monkeypatch.setattr(S, "STATE_PATH", tmp_path / "bot_state.json")
    monkeypatch.setattr(S, "DECISIONS_PATH", tmp_path / "decisions_user.jsonl")
    monkeypatch.setattr(BOT, "ROOT", tmp_path)
    pres = {"send_mock_to_telegram": False, "idea_day_lead": True, "top3_lead": True,
            "daily_case_lead": True, "server_observation_push": False,
            "mode": "short", "still_unclear": set()}
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: pres)
    monkeypatch.setattr(BOT.R, "money_ideas_from_protocol", lambda p: [])
    monkeypatch.setattr(BOT.W, "ingest_protocol", lambda p, existing_ids=None: [])
    for genre, head, expect_push in (("наблюдение", "Наблюдение дня — текст.", False),
                                     ("идея", "Идея дня — текст.", True)):
        proto = {"run_id": f"ef_{genre}", "ts": "2026-11-03T09:00:00+00:00", "mode": "live"}
        monkeypatch.setattr(BOT.R, "new_runs", lambda pushed, _p=proto: [_p] if _p["run_id"] not in pushed else [])
        monkeypatch.setattr(BOT.R, "idea_of_day_from_protocol",
                            lambda p, _h=head, _g=genre, **kw: (_h, {"idx": {"1": "LNG.US"},
                                                                     "lead": "LNG.US", "genre": _g}, []))
        b = _bot()
        b._tick_reports()
        sent = [t for _c, t, _k in b.tg.sent]
        assert (any(head in t for t in sent)) is expect_push, (genre, sent)
        assert proto["run_id"] in b.state["digest_sent"]
        if not expect_push:
            assert not sent, "наблюдение не должно уходить и фолбэком (Топ-3/Разбор дня)"


def test_buttons_paper_and_skip_reason_write_decisions(tmp_path, monkeypatch):
    """Разбор 02.11 (метрика «отклик»): «Беру на бумагу» → action=paper; «Мимо: не верю» →
    skip + отдельная строка мотива; повторное нажатие — дедуп."""
    import json as _json
    import bot_state as S
    monkeypatch.setattr(S, "DECISIONS_PATH", tmp_path / "decisions_user.jsonl")
    monkeypatch.setattr(S, "STATE_PATH", tmp_path / "bot_state.json")
    monkeypatch.setattr(BOT, "ROOT", tmp_path)
    for code, action in (("p", "paper"), ("m2", "skip")):
        b = _bot()
        b.state["last_idea_day"] = {"run_id": "h_x", "lead": "MP.US", "idx": {},
                                    "issued_at": "2026-11-02T11:00:00+00:00", "source": "hunter"}
        b._on_callback({"id": "c", "data": f"v:{code}:h_x",
                        "message": {"message_id": 5, "chat": {"id": 555}}})
    rows = [_json.loads(x) for x in (tmp_path / "decisions_user.jsonl").read_text("utf-8").splitlines()]
    assert [r.get("action") for r in rows if r["type"] == "decision"] == ["paper", "skip"]
    assert any(r["type"] == "motive" and r["motive"] == "не верю" for r in rows)
    kb = BOT.Bot._idea_kb("h_x")
    labels = [btn["text"] for row in kb["inline_keyboard"] for btn in row]
    assert "Мимо: не понял" in labels and "📝 Беру на бумагу" in labels
    assert all(len(btn["callback_data"].encode()) <= 64 for row in kb["inline_keyboard"] for btn in row)


def test_shadows_sealed_silently_and_outcome_pushed(tmp_path, monkeypatch):
    """Тени отвергнутых печатаются в hunter_killed без пуша; сверенная идея охотника →
    сообщение «сбылось/не сбылось» один раз."""
    import json as _json
    from ops import hunter_seal as HS
    sys.path.insert(0, str(ROOT / "ops" / "tests"))
    from test_idea_gate import CARD
    pred, outc = tmp_path / "pred.jsonl", tmp_path / "out.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    monkeypatch.setattr(HS, "OUTC", outc)
    import orchestrator.universe_resolver as U
    monkeypatch.setattr(U, "is_sealable", lambda a, **k: True)
    import datetime as _dt
    day = _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    b, _notes = _setup(tmp_path, monkeypatch, [])
    other = {**CARD, "ticker": "CF.US", "spec9": {**CARD["spec9"], "asset": "CF.US"}}
    (tmp_path / "reports" / "ideas" / f"idea_{day}_killed.shadow.json").write_text(
        _json.dumps([CARD, other], ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_followups()
    rows = [_json.loads(x) for x in pred.read_text("utf-8").splitlines()]
    assert len(rows) == 2 and {r["asset"] for r in rows} == {"MP.US", "CF.US"}   # ВСЕ тени
    assert all(r["kind"] == "hunter_killed" for r in rows) and not b.tg.sent
    b._tick_hunter_followups()
    assert len(pred.read_text("utf-8").splitlines()) == 2          # тень печатается один раз
    rec, _ = HS.seal_card(CARD, idea_file=f"idea_{day}_MP.push.txt", predictions_path=pred,
                          sealable_fn=lambda a: True)
    outc.write_text(_json.dumps({"hash": rec["hash"], "kind": "hunter_idea", "asset": "MP.US",
                                 "direction": "above", "threshold": 45.0, "outcome": 1,
                                 "observed_value": 47.2, "resolve_by": "2026-12-15"}) + "\n",
                    encoding="utf-8")
    b._tick_hunter_followups()
    b._tick_hunter_followups()
    msgs = [t for _c, t, _k in b.tg.sent]
    assert len(msgs) == 1 and "закроется ли MP выше 45" in msgs[0] and "сбылось" in msgs[0]


def test_stale_card_not_sealed_retroactively(tmp_path):
    """П16: карточка охоты старше 3 дней не печатается — это было бы задним числом."""
    import datetime as _dt
    from ops import hunter_seal as HS
    sys.path.insert(0, str(ROOT / "ops" / "tests"))
    from test_idea_gate import CARD
    rec, why = HS.seal_card(CARD, idea_file="idea_2026-10-20_MP.push.txt",
                            predictions_path=tmp_path / "p.jsonl", sealable_fn=lambda a: True,
                            today=_dt.date(2026, 11, 2))
    assert rec is None and "задним числом" in why


def test_court_fatal_blocks_and_shadows(tmp_path, monkeypatch):
    """П10 (ревью 02.11): суд разных семейств FATAL → в СЧЁТ идея не идёт (только тенью), дозор.
    Владелец 04.11 («не прячь — покажи, решу сам»): записка уходит ОДИН раз с доводом против и кнопками."""
    import json as _json
    from ops import hunter_seal as HS
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)], verdict="FATAL")
    b._tick_hunter_ideas()
    assert any("отверг суд разных семейств" in n for n in notes)
    rows = [_json.loads(x) for x in pred.read_text("utf-8").splitlines()]
    assert rows and rows[0]["kind"] == "hunter_killed" and all(r["kind"] != "hunter_idea" for r in rows)
    assert len(b.tg.sent) == 1
    _c, text, kb = b.tg.sent[0]
    assert "показываю для обсуждения, в счёт пока не записал" in text and "нашла довод против" in text
    assert kb and "v:q:h_2026-11-02_MP" in _json.dumps(kb)
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 1                                   # повторно не шлём


def test_court_unavailable_fail_closed_retry_hourly(tmp_path, monkeypatch):
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)], verdict=None)
    b._tick_hunter_ideas()
    b._tick_hunter_ideas()
    assert not b.tg.sent
    assert sum("суд разных семейств сейчас недоступен" in n for n in notes) == 1


def test_court_fix_adds_second_check_line(tmp_path, monkeypatch):
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)], verdict="FIX")
    b._tick_hunter_ideas()
    text = b.tg.sent[-1][1]
    assert "Вторая проверка (модели других разработчиков, вслепую)" in text and "проверить спрос" in text
    assert text.rstrip().endswith("не инвестиционная рекомендация.")


def test_new_idea_without_card_or_failing_server_gate_not_sent(tmp_path, monkeypatch):
    import json as _json
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_A.push.txt", GOOD),
                                              ("idea_2026-11-02_B.push.txt", GOOD.replace("проверочная", "вторая"))],
                      no_card=("idea_2026-11-02_A.push.txt",))
    from test_idea_gate import CARD
    bad = {**CARD, "catalyst": {"what": "x", "date": "2027-06-01"}}   # катализатор вне окна
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_B.card.json").write_text(
        _json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_ideas()
    assert any("без §9-карточки" in n for n in notes) and any("серверный шлагбаум" in n for n in notes)
    # владелец 04.11: брак шлагбаума не прячется — идея B показана с причиной (без карточки A — нет)
    assert len(b.tg.sent) == 1 and "показываю для обсуждения" in b.tg.sent[0][1]
    assert "проверка сервера не пропустила её в счёт" in b.tg.sent[0][1] and "_B" in str(b.tg.sent[0][2])


def test_more_ideas_under_hunter_uses_server_top3(tmp_path, monkeypatch):
    b, _notes = _setup(tmp_path, monkeypatch, [])
    b.state["last_idea_day"] = {"run_id": "h_2026-11-02_MP", "lead": "MP.US", "source": "hunter"}
    b.state["last_top3"] = {"run_id": "ef_srv", "idx": {}}
    asked = []
    monkeypatch.setattr(BOT.R, "load_protocol", lambda rid: asked.append(rid) or None)
    b._cmd_more_ideas(555)
    assert asked == ["ef_srv"]


def test_watchdog_one_honest_message_when_no_idea_by_13(tmp_path, monkeypatch):
    import datetime as _dt
    b, notes = _setup(tmp_path, monkeypatch, [])
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"server_observation_push": False, "daily_hunt": True})
    early = _dt.datetime(2026, 11, 2, 13, 5, tzinfo=_dt.timezone.utc)
    b._tick_idea_day_watchdog(early)                 # перепроверка №3: до штатной доставки — молчим
    assert not b.tg.sent
    mon13 = _dt.datetime(2026, 11, 2, BOT.WATCHDOG_HOUR_UTC, 5, tzinfo=_dt.timezone.utc)
    b._tick_idea_day_watchdog(mon13)
    b._tick_idea_day_watchdog(mon13)
    msgs = [t for _c, t, _k in b.tg.sent]
    assert len(msgs) == 1 and "пока не готова" in msgs[0] and notes
    assert "пришлю, как только пройдёт" not in msgs[0]          # без невыполнимых обещаний
    b2, _n2 = _bot(), None
    b2.state["idea_day_delivered"] = "2026-11-02"
    b2._tick_idea_day_watchdog(mon13)
    assert not b2.tg.sent


def test_honest_zero_is_not_an_idea_genre():
    import bot_reports as R
    proto = {"run_id": "ef_z", "ts": "2026-11-03T09:00:00+00:00", "граф_отбор": {"топ_k": []}}
    text, meta, _v = R.idea_of_day_from_protocol(proto)
    if text and "Сегодня стоящего нет" in text:
        assert meta["genre"] == "наблюдение"


def test_quiet_restart_on_new_code_only_if_compiles(tmp_path, monkeypatch):
    """Ревью 02.11: ежечасный pull приносит код — бот тихо перезапускается, но только если
    новый код компилируется (иначе цикл падений); битый код → заметка в дозор."""
    b, notes = _setup(tmp_path, monkeypatch, [])
    monkeypatch.setattr(BOT, "_code_signature", lambda: (2, 2.0))
    monkeypatch.setattr(BOT, "_code_files", lambda: [])
    assert b._maybe_restart_on_new_code((1, 1.0)) is True and b.state["quiet_restart"] is True
    assert b._maybe_restart_on_new_code((2, 2.0)) is False          # подпись та же — работаем
    broken = tmp_path / "broken.py"
    broken.write_text("def x(:\n", encoding="utf-8")
    monkeypatch.setattr(BOT, "_code_files", lambda: [broken])
    b.state.pop("quiet_restart", None)
    assert b._maybe_restart_on_new_code((1, 1.0)) is False and notes and "не компилируется" in notes[-1]


def test_nocard_noted_once_and_unsealable_new_idea_not_sent(tmp_path, monkeypatch):
    """Перепроверка 02.11: «нет карточки» — одна заметка, не спам каждым тиком; новая идея, которую
    не удалось запечатать, не уходит (печать до доставки, П16)."""
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_A.push.txt", GOOD)],
                      no_card=("idea_2026-11-02_A.push.txt",))
    for _ in range(5):
        b._tick_hunter_ideas()
    assert len(notes) == 1 and not b.tg.sent
    import orchestrator.universe_resolver as U
    b2, notes2 = _setup(tmp_path / "u", monkeypatch, [("idea_2026-11-02_B.push.txt", GOOD)])
    monkeypatch.setattr(U, "is_sealable", lambda a, **k: False)
    b2._tick_hunter_ideas()
    assert any("не запечатан" in n for n in notes2)
    # владелец 04.11: показана «для обсуждения», в счёт не записана
    assert len(b2.tg.sent) == 1 and "в счёт пока не записал: записать проверку в счёт не вышло" in b2.tg.sent[0][1]


def test_second_check_line_is_linted():
    """Сырой текст судьи другого семейства идёт после линта пуша — линтуется сам."""
    from ops import hunter_court as HC
    assert HC.second_check_line({"objection": "шанс провала около 70%, вероятно"}) == HC.GENERIC_LINE
    assert HC.second_check_line({"objection": "см. wf_abcdef12 и 1 2 3 4"}) == HC.GENERIC_LINE
    ok = HC.second_check_line({"objection": "спрос на магниты может не подтвердиться отчётом"})
    assert "спрос на магниты" in ok


def test_update_of_delivered_idea_skips_seal_window_but_not_court(tmp_path, monkeypatch):
    """Исправление доставленной идеи через неделю: без шлагбаума новой ставки (печати нет),
    но через суд разных семейств и сверку с карточкой."""
    from ops import hunter_seal as HS
    upd = GOOD.replace("Что делать.", "Что изменилось. Новый факт по отчёту.\n\nЧто делать.")
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", upd)], verdict="PASS")
    b.state["hunter_delivered"] = ["idea_2026-11-02_MP.push.txt@0000000000"]
    monkeypatch.setattr(HS, "server_check", lambda *a, **k: (_ for _ in ()).throw(AssertionError("не нужен")))
    b._tick_hunter_ideas()
    assert b.tg.sent and b.tg.sent[0][1].startswith("Обновлённая версия записки")


def test_transient_price_failure_retries_instead_of_burying(tmp_path, monkeypatch):
    """Перепроверка №2: временный сбой котировок (БД занята, EODHD не ответил) не хоронит идею
    навсегда — повтор через час, одна заметка; котировки вернулись — идея уходит."""
    import datetime as _dt
    import bot_state as S
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    b._test_prices["last_close"] = None
    b._tick_hunter_ideas()
    b._tick_hunter_ideas()
    assert not b.tg.sent and len(notes) == 1 and "ждёт серверных котировок" in notes[0]
    assert not any(k.endswith(":bad") for k in b.state.get("hunter_pushed") or [])
    b._test_prices["last_close"] = 39.57
    b._tick_hunter_ideas()
    assert not b.tg.sent                                         # час ещё не прошёл
    later = S.now_utc() + _dt.timedelta(minutes=61)
    monkeypatch.setattr(S, "now_utc", lambda: later)
    b._tick_hunter_ideas()
    assert any("проверочная идея" in t for _c, t, _k in b.tg.sent)


def test_flipped_header_not_sent(tmp_path, monkeypatch):
    flipped = GOOD.replace("ставлю на рост", "ставлю на снижение")
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", flipped)])
    b._tick_hunter_ideas()
    assert any("заголовок" in n for n in notes)
    # показана без заголовка, спорящего с карточкой: перевёрнутая сторона владельцу не уходит
    assert len(b.tg.sent) == 1 and "ставлю на снижение" not in b.tg.sent[0][1]
    assert "показываю для обсуждения" in b.tg.sent[0][1]


def test_update_changing_sealed_bet_blocked(tmp_path, monkeypatch):
    """Исправление доставленной идеи с другим порогом — не уходит (в журнале другая ставка)."""
    import json as _json
    from ops import hunter_seal as HS
    from test_idea_gate import CARD
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    HS.seal_card(CARD, idea_file="idea_2026-11-02_MP.push.txt", predictions_path=pred,
                 sealable_fn=lambda a: True, today=__import__("datetime").date(2026, 11, 2))
    b.state["hunter_delivered"] = ["idea_2026-11-02_MP.push.txt@0000000000"]
    moved = {**CARD, "spec9": {**CARD["spec9"], "threshold": 47.0}}
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").write_text(
        _json.dumps(moved, ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_ideas()
    assert not b.tg.sent and any("меняет порог" in n for n in notes)


def test_buttons_of_each_hunter_idea_live_and_kachaem_shows_objection(tmp_path, monkeypatch):
    """Перепроверка №2: у каждой идеи охотника свои кнопки (вторая идея не убивает кнопки первой);
    «Качаем» показывает сомнение второй проверки, которое обещала строка «вторая проверка»."""
    import bot_state as S
    monkeypatch.setattr(S, "DECISIONS_PATH", tmp_path / "decisions_user.jsonl")
    from test_idea_gate import CARD
    import json as _json
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-01_MP.push.txt", GOOD),
                                               ("idea_2026-11-02_CF.push.txt", GOOD.replace(
                                                   "MP Materials (MP) — добытчик редкоземов",
                                                   "CF Industries (CF) — производитель удобрений"))],
                       verdict="FIX")
    cf = {**CARD, "ticker": "CF.US", "name": "CF Industries", "spec9": {**CARD["spec9"], "asset": "CF.US"}}
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_CF.card.json").write_text(
        _json.dumps(cf, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(b, "_cmd_check_idea", lambda chat, lead: None)
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 2
    assert b.state["last_idea_day"]["run_id"] == "h_2026-11-02_CF"
    n = len(b.tg.sent)
    b._on_callback({"id": "c", "data": "v:q:h_2026-11-01_MP",
                    "message": {"message_id": 5, "chat": {"id": 555}}})
    after = [t for _c, t, _k in b.tg.sent[n:]]
    assert not any("устарела" in t for t in after)
    assert any("Сомнение второй проверки" in t and "проверить спрос" in t for t in after)
    assert b.state["hunter_lids"]["h_2026-11-01_MP"]["action"] == "deep_dive"
    assert not b.state["last_idea_day"].get("action")            # текущая идея дня не тронута


def test_shadow_transient_failure_retried(tmp_path, monkeypatch):
    import json as _json
    import datetime as _dt
    import bot_state as S
    from ops import hunter_seal as HS
    from test_idea_gate import CARD
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    monkeypatch.setattr(HS, "OUTC", tmp_path / "out.jsonl")
    b, _notes = _setup(tmp_path, monkeypatch, [])
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_killed.shadow.json").write_text(
        _json.dumps([CARD], ensure_ascii=False), encoding="utf-8")
    b._test_prices["last_close"] = None
    b._tick_hunter_followups()
    assert not pred.exists() and "idea_2026-11-02_killed.shadow.json" not in (b.state.get("hunter_shadow") or [])
    b._test_prices["last_close"] = 39.57
    later = S.now_utc() + _dt.timedelta(minutes=61)
    monkeypatch.setattr(S, "now_utc", lambda: later)
    b._tick_hunter_followups()
    rows = [_json.loads(x) for x in pred.read_text("utf-8").splitlines()]
    assert len(rows) == 1 and rows[0]["kind"] == "hunter_killed"


def test_git_pull_alert_dedup_only_after_delivery(tmp_path, monkeypatch):
    import json as _json
    b, _notes = _setup(tmp_path, monkeypatch, [])
    j = tmp_path / "journal"
    j.mkdir(exist_ok=True)
    (j / "alerts.jsonl").write_text(_json.dumps({"label": "git_pull", "exit": 3,
                                                 "ts": "2026-11-03T10:05:00Z"}) + "\n", encoding="utf-8")
    real = b.tg.send_message
    monkeypatch.setattr(b.tg, "send_message", lambda *a, **k: None)
    b._tick_alerts()
    assert not (b.state.get("git_pull_alert_days") or {}).get("3")
    monkeypatch.setattr(b.tg, "send_message", real)
    b._tick_alerts()
    assert any("не смог забрать правки кода" in t and "ветки сервера и GitHub разошлись" in t
               and "git pull --rebase --autostash" in t for _c, t, _k in b.tg.sent)   # причина и команда
    assert b.state["git_pull_alert_days"]["3"] == "2026-11-03:3"        # дедуп — по дню И коду


def test_selfcheck_imports_hunter_modules(capsys):
    assert BOT.selfcheck() == 0
    assert "модули охоты: OK" in capsys.readouterr().out


def test_raw_court_odds_never_reach_owner(tmp_path, monkeypatch):
    """Перепроверка №3 (блокер): сырое возражение судьи с шансами не уходит владельцу ни строкой
    в пуше, ни по кнопке «Качаем», ни в заметке дозора о FATAL."""
    import bot_state as S
    from ops import hunter_court as HC
    monkeypatch.setattr(S, "DECISIONS_PATH", tmp_path / "decisions_user.jsonl")
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)], verdict="FIX")
    monkeypatch.setattr(HC, "judge_card", lambda card, **k: (
        {"verdict": "FIX", "objection": "шанс провала около 70%, вероятно", "evidence": ""}, None))
    monkeypatch.setattr(b, "_cmd_check_idea", lambda chat, lead: None)
    b._tick_hunter_ideas()
    b._on_callback({"id": "c", "data": "v:q:h_2026-11-02_MP",
                    "message": {"message_id": 5, "chat": {"id": 555}}})
    allt = " ".join(t for _c, t, _k in b.tg.sent)
    assert "70%" not in allt and "шанс провала" not in allt
    assert HC.GENERIC_LINE in allt and "Качаем" not in HC.GENERIC_LINE
    b2, notes2 = _setup(tmp_path / "f", monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    monkeypatch.setattr(HC, "judge_card", lambda card, **k: (
        {"verdict": "FATAL", "point": 1, "objection": "шанс 65% что продлят", "evidence": "x"}, None))
    b2._tick_hunter_ideas()
    assert notes2 and not any("65%" in n for n in notes2) and any("пункт рубрики 1" in n for n in notes2)


def test_new_version_after_failed_delivery_must_keep_sealed_bet(tmp_path, monkeypatch):
    """Перепроверка №3: печать прошла, доставка сорвалась, пришла новая версия с ДРУГОЙ ставкой —
    она не уходит с подписью «уже записан» (в журнале другая ставка)."""
    import json as _json
    from ops import hunter_seal as HS
    from test_idea_gate import CARD
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    monkeypatch.setattr(b, "_send_card", lambda text, kb: None)        # сеть упала после печати
    b._tick_hunter_ideas()
    assert pred.exists() and not b.tg.sent
    moved = {**CARD, "spec9": {**CARD["spec9"], "threshold": 47.0}}
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").write_text(
        _json.dumps(moved, ensure_ascii=False), encoding="utf-8")
    sent = []
    monkeypatch.setattr(b, "_send_card", lambda text, kb: sent.append(text) or 1)
    b._tick_hunter_ideas()
    assert not sent and any("меняет порог" in n for n in notes)


def test_delivered_text_has_code_money_paragraphs(tmp_path, monkeypatch):
    """Перепроверка №4: абзацы с деньгами в ДОСТАВЛЕННОМ пуше — текст кода по серверным ценам."""
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    b._test_prices["last_close"] = 39.57
    b._tick_hunter_ideas()
    text = b.tg.sent[-1][1]
    assert "Сколько можно заработать и чем рискую. На пятьсот долларов" in text
    assert "+$150 (+30%)" in text and "−$50 (−10%)" in text and "втрое" in text
    assert text.index("Сколько можно заработать") < text.index("Что делать")


def test_kachaem_for_hunter_shows_dossier_not_old_funnel(tmp_path, monkeypatch):
    """Перепроверка №4: «Качаем» под идеей охотника не гонит её в старую воронку со старым судом
    («зарезали» прямо под идеей) — показывает досье из карточки; фрагменты с шансами отброшены."""
    import json as _json
    import bot_state as S
    from test_idea_gate import CARD
    monkeypatch.setattr(S, "DECISIONS_PATH", tmp_path / "decisions_user.jsonl")
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    card = {**CARD, "facts": CARD["facts"] + [{"text": "шанс продления 70%", "url": "https://x.org/a",
                                                "date": "2026-10-30"}]}
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").write_text(
        _json.dumps(card, ensure_ascii=False), encoding="utf-8")
    called = []
    monkeypatch.setattr(b, "_cmd_check_idea", lambda chat, lead: called.append(lead))
    b._tick_hunter_ideas()
    n = len(b.tg.sent)
    b._on_callback({"id": "c", "data": "v:q:h_2026-11-02_MP",
                    "message": {"message_id": 5, "chat": {"id": 555}}})
    after = " ".join(t for _c, t, _k in b.tg.sent[n:])
    assert not called, "старая воронка под идеей охотника не запускается"
    assert "вот на чём стоит идея" in after and "Факты с источниками" in after
    assert "jonesday.com" in after and "70%" not in after
    assert "не инвестиционная рекомендация" in after


def test_broken_card_does_not_block_following_ideas(tmp_path, monkeypatch):
    """Перепроверка №4: карточка со spec9-строкой роняла весь тик — следующие идеи не шли никогда."""
    import json as _json
    from test_idea_gate import CARD
    b, notes = _setup(tmp_path, monkeypatch, [
        ("idea_2026-11-01_ZZ.push.txt", GOOD.replace("MP Materials (MP)", "Zeta (ZZ) и MP")),
        ("idea_2026-11-02_MP.push.txt", GOOD)])
    (tmp_path / "reports" / "ideas" / "idea_2026-11-01_ZZ.card.json").write_text(
        _json.dumps({**CARD, "ticker": "ZZ.US", "spec9": "битая"}, ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_ideas()
    assert any("проверочная идея" in t and "Zeta" not in t for _c, t, _k in b.tg.sent)
    assert any("ZZ" in n for n in notes)


def test_fork_reminder_on_catalyst_day_once(tmp_path, monkeypatch):
    """Перепроверка №4: в день катализатора код сам напоминает условие и план из записки (обещание
    «напишу перед открытием» больше не висит без исполнителя); один раз; «Мимо» — без напоминания."""
    import datetime as _dt
    b, _notes = _setup(tmp_path, monkeypatch, [])
    b.state["hunter_lids"] = {
        "h_2026-11-02_MP": {"run_id": "h_2026-11-02_MP", "lead": "MP.US", "source": "hunter",
                            "sealed": True, "name": "MP Materials", "catalyst_date": "2026-11-10",
                            "header": "Идея с триггером — … ставлю на рост, если Пекин не продлит.",
                            "todo": "Что делать. Вход не дороже $40.30."},
        "h_2026-11-03_X": {"run_id": "h_2026-11-03_X", "lead": "X.US", "source": "hunter",
                           "sealed": True, "catalyst_date": "2026-11-10", "action": "skip"}}
    early = _dt.datetime(2026, 11, 10, 9, 0, tzinfo=_dt.timezone.utc)
    b._tick_hunter_fork_reminders(early)
    assert not b.tg.sent
    noon = _dt.datetime(2026, 11, 10, 12, 30, tzinfo=_dt.timezone.utc)
    b._tick_hunter_fork_reminders(noon)
    b._tick_hunter_fork_reminders(noon)
    msgs = [t for _c, t, _k in b.tg.sent]
    assert len(msgs) == 1 and "день развилки по идее MP Materials" in msgs[0]
    assert "Вход не дороже $40.30" in msgs[0] and "не инвестиционная рекомендация" in msgs[0]


def test_fork_reminder_and_status_change_read_current_status(tmp_path, monkeypatch):
    """VQ-4: стоп пробит → напоминание в день развилки НЕ печатает план как действующий (архив с пометкой),
    а смена статуса приходит владельцу одним сообщением; повторно не шлётся."""
    import datetime as _dt
    from ops import idea_revision as IR
    b, _notes = _setup(tmp_path, monkeypatch, [])
    d = b._ideas_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / "idea_2026-11-02_MP.card.json").write_text(
        (ROOT / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").read_text("utf-8"), encoding="utf-8")
    monkeypatch.setattr(IR, "closes_from_snapshot", lambda *a, **k: [("2026-11-03", 40.0), ("2026-11-05", 33.74),
                                                                     ("2026-11-09", 34.0)])
    b.state["hunter_lids"] = {
        "h_2026-11-02_MP": {"run_id": "h_2026-11-02_MP", "lead": "MP.US", "source": "hunter",
                            "sealed": True, "name": "MP Materials", "catalyst_date": "2026-11-09",
                            "header": "Идея с триггером — ставлю на рост.",
                            "todo": "Что делать. Вход не дороже $40.30."}}
    noon = _dt.datetime(2026, 11, 9, 12, 30, tzinfo=_dt.timezone.utc)
    b._tick_hunter_fork_reminders(noon)
    msg = b.tg.sent[-1][1]
    assert "Вход не дороже $40.30" not in msg and "НЕ действует" in msg and "отменена условием" in msg
    assert "Архивные уровни" in msg
    n = len(b.tg.sent)
    b._tick_idea_status(noon)
    b._idea_status_at = None
    b._tick_idea_status(noon + _dt.timedelta(hours=1))
    status_msgs = [t for _c, t, _k in b.tg.sent[n:]]
    assert len(status_msgs) == 1 and "статус сменился на «отменена условием»" in status_msgs[0]
    assert "ниже стопа $35.50" in status_msgs[0] and "не меняются" in status_msgs[0]


def test_update_repriced_by_server_and_waits_on_missing_prices(tmp_path, monkeypatch):
    """Перепроверка №4: исправление доставленной идеи — цифры по серверным ценам; нет котировок —
    повтор, не брак."""
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    b.state["hunter_delivered"] = ["idea_2026-11-02_MP.push.txt@0000000000"]
    b._test_prices["last_close"] = None
    b._tick_hunter_ideas()
    assert not b.tg.sent and any("ждёт серверных котировок" in n for n in notes)
    assert not any(k.endswith(":bad") for k in b.state.get("hunter_pushed") or [])


def test_final_text_checked_before_seal_nothing_sealed_on_reject(tmp_path, monkeypatch):
    """Перепроверка №5 (блокер): итоговый текст (после подстановки кодом) проверяется ДО печати —
    отбракованная идея не попадает в журнал (не портит счёт и не блокирует бумагу)."""
    from ops import hunter_seal as HS
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    # цель и стоп есть ТОЛЬКО в черновом абзаце о деньгах — после подстановки кода их в тексте нет
    draft = GOOD.replace("Что делать. Ждать. Цель $51.44, стоп $35.61, сверка 15 декабря. Решение за тобой.",
                         "Сколько можно заработать и чем рискую. Цель $51.44, стоп $35.61.\n\n"
                         "Что делать. Ждать до 15 декабря. Решение за тобой.")
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", draft)])
    b._tick_hunter_ideas()
    assert not pred.exists(), "ничего не запечатано"
    assert len(b.tg.sent) == 1 and "показываю для обсуждения" in b.tg.sent[0][1]
    assert "$51.44" not in b.tg.sent[0][1]                         # числа модели владельцу не уходят
    assert any("итогового текста" in n and "цел" in n for n in notes)


def test_environment_error_is_retry_not_bad(tmp_path, monkeypatch):
    """Перепроверка №5: сбой окружения (лок журнала, база) — повтор, а не вечный брак."""
    from ops import hunter_seal as HS
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])

    def boom(*a, **k):
        raise OSError("журнал занят")
    monkeypatch.setattr(HS, "seal_card", boom)
    b._tick_hunter_ideas()
    assert not b.tg.sent
    assert not any(k.endswith(":bad") for k in b.state.get("hunter_pushed") or [])
    assert b.state.get("hunter_retry") and any("сбоя окружения" in n for n in notes)


def test_broken_utf8_push_does_not_block_others(tmp_path, monkeypatch):
    """Перепроверка №6: битый UTF-8 (UnicodeDecodeError — это ValueError) больше не роняет тик."""
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    (tmp_path / "reports" / "ideas" / "idea_2026-11-01_AA.push.txt").write_bytes(b"\xff\xfe\x00bad")
    (tmp_path / "reports" / "ideas" / "idea_2026-11-01_AA.md").write_text(MD, encoding="utf-8")
    b._tick_hunter_ideas()
    assert any("проверочная идея" in t for _c, t, _k in b.tg.sent)
    assert any("AA" in n for n in notes)


def test_shadow_env_error_retried_not_lost(tmp_path, monkeypatch):
    import json as _json
    import datetime as _dt
    import bot_state as S
    from ops import hunter_seal as HS
    from test_idea_gate import CARD
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    monkeypatch.setattr(HS, "OUTC", tmp_path / "out.jsonl")
    b, _notes = _setup(tmp_path, monkeypatch, [])
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_killed.shadow.json").write_text(
        _json.dumps([CARD], ensure_ascii=False), encoding="utf-8")
    real = HS.seal_card
    monkeypatch.setattr(HS, "seal_card", lambda *a, **k: (_ for _ in ()).throw(PermissionError("лок")))
    b._tick_hunter_followups()
    assert "idea_2026-11-02_killed.shadow.json" not in (b.state.get("hunter_shadow") or [])
    monkeypatch.setattr(HS, "seal_card", real)
    later = S.now_utc() + _dt.timedelta(minutes=61)
    monkeypatch.setattr(S, "now_utc", lambda: later)
    b._tick_hunter_followups()
    assert pred.exists() and len(pred.read_text("utf-8").splitlines()) == 1


def test_dossier_marks_only_lens_marker_and_check_dates(tmp_path, monkeypatch):
    import json as _json
    import bot_state as S
    from test_idea_gate import CARD
    monkeypatch.setattr(S, "DECISIONS_PATH", tmp_path / "decisions_user.jsonl")
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    card = {**CARD, "facts": [
        {"text": "Время линзой не подтверждено; само продление подтверждено.", "url": "https://a.org/1",
         "date": "2026-09-23"},
        {"text": "Пересказ. [Линза фактов: не подтверждено — ставку не несёт.]", "url": "https://b.org/2",
         "date": "2026-11-03", "date_kind": "проверка"}] + CARD["facts"]}
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").write_text(
        _json.dumps(card, ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_ideas()
    lid = b.state["hunter_lids"]["h_2026-11-02_MP"]
    dossier = b._hunter_dossier(lid)
    lines = [ln for ln in dossier.split("\n") if ln.startswith("•")]
    assert not lines[0].startswith("• (не подтверждено") and "(2026-09-23, a.org)" in lines[0]
    assert lines[1].startswith("• (не подтверждено, ставку не несёт)") and "проверено 2026-11-03" in lines[1]


def test_git_pull_alerts_dedup_per_exit_code(tmp_path, monkeypatch):
    import json as _json
    b, _notes = _setup(tmp_path, monkeypatch, [])
    j = tmp_path / "journal"
    j.mkdir(exist_ok=True)
    rows = [{"label": "git_pull", "exit": c, "ts": f"2026-11-03T1{i}:05:00Z"} for i, c in enumerate((10, 2, 10, 2))]
    (j / "alerts.jsonl").write_text("\n".join(_json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    b._tick_alerts()
    msgs = [t for _c, t, _k in b.tg.sent]
    assert len(msgs) == 1                                        # код 10 — раз за сутки; код 2 (2 сбоя) — молча


def test_git_pull_network_glitch_is_silent_until_three_in_a_row(tmp_path, monkeypatch):
    """Владелец 04.11: разовый «нет связи с GitHub» — шум (сервер сам повторяет каждый час). Пишем,
    только если сбой связи 3 раза подряд за 3.5 часа, и один раз за сутки."""
    import json as _json
    b, _notes = _setup(tmp_path, monkeypatch, [])
    j = tmp_path / "journal"
    j.mkdir(exist_ok=True)
    f = j / "alerts.jsonl"
    f.write_text(_json.dumps({"label": "git_pull", "exit": 2, "ts": "2026-11-04T10:05:07Z"}) + "\n", encoding="utf-8")
    b._tick_alerts()
    assert b.tg.sent == []                                       # один сбой — молча
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(_json.dumps({"label": "git_pull", "exit": 2, "ts": "2026-11-04T15:05:07Z"}) + "\n")
    b._tick_alerts()
    assert b.tg.sent == []                                       # второй через 5 часов — не подряд, молча
    with open(f, "a", encoding="utf-8") as fh:
        for h in (16, 17):
            fh.write(_json.dumps({"label": "git_pull", "exit": 2, "ts": f"2026-11-04T{h}:05:07Z"}) + "\n")
    b._tick_alerts()
    msgs = [t for _c, t, _k in b.tg.sent]
    assert len(msgs) == 1 and "три часа подряд" in msgs[0] and "githubstatus.com" in msgs[0]



def test_trigger_idea_price_above_entry_limit_still_valid(tmp_path, monkeypatch):
    """Прицельная проверка 03.11 (регрессия a38fdfd): граница входа — лимит. «Идея с триггером» с рынком
    чуть выше границы (вход в день развилки) не ждёт и не пишет «план не действует»; далеко (>5%) — ждёт."""
    import json as _json
    from ops import hunter_seal as HS
    card = _json.loads((ROOT / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").read_text("utf-8"))
    text = (ROOT / "reports" / "ideas" / "idea_2026-11-02_MP.push.txt").read_text("utf-8")
    import datetime as _dt
    closes = [40.0 * (1.03 if i % 2 else 0.97) for i in range(60)] + [40.9]
    near = lambda a, td=None: {"last_close": 40.9, "last_date": "2026-11-02", "trigger_close": 48.89,
                               "trigger_date": td, "closes": closes}
    ok, fails, c2 = HS.server_check(card, idea_file="idea_2026-11-02_MP.push.txt",
                                    today=_dt.date(2026, 11, 3), prices_fn=near)
    assert ok, fails
    final, probs = HS.prepare_push(text, c2, update=True)
    assert not probs and "план уже не действует" not in final and "не дороже $40.30" in final
    far = lambda a, td=None: dict(near(a, td), last_close=43.5)
    ok2, f2, _ = HS.server_check(card, idea_file="idea_2026-11-02_MP.push.txt",
                                 today=_dt.date(2026, 11, 3), prices_fn=far)
    assert not ok2 and HS.is_transient(f2)


def test_exact_asymmetry_1_5_renders_and_frame_survives_todo_replace():
    from ops import hunter_seal as HS
    from test_idea_gate import CARD
    x = 3.6022
    card = {**CARD, "entry_limit": 40.0, "target_price": round(40 + 1.5 * x, 4), "stop_price": round(40 - x, 4)}
    rend, probs = HS.render_with_problems(card)
    assert not any("полутора" in p for p in probs) and "в полтора раза" in rend["money"]
    broken = {**CARD, "spec9": {**CARD["spec9"], "last_close": 35.0}}
    txt = ("Идея дня — x. MP Materials (MP) — x: ставлю на рост.\n\nЧто это значит для тебя. Ничего.\n\n"
           "Что делать: вход не дороже $40. Цель $51.44, стоп $35.61, сверка 15 декабря.\n"
           "Это исследовательский инструмент, не инвестиционная рекомендация.")
    final, probs2 = HS.prepare_push(txt, broken, update=True)
    assert "не дороже $40" not in final and "исследовательский инструмент" in final
    assert not any("рамки" in p for p in probs2), probs2



def test_update_without_what_changed_is_silent_and_greeting_once(tmp_path, monkeypatch):
    """03.11 (отзыв владельца): та же идея второй раз без новостей и два «на связи» — шум.
    Исправление без абзаца «Что изменилось.» тихо заменяет прошлую версию; приветствие — один раз."""
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    b.state["hunter_delivered"] = ["idea_2026-11-02_MP.push.txt@0000000000"]
    b.state["hunter_lids"] = {"h_2026-11-02_MP": {"run_id": "h_2026-11-02_MP", "sealed": True}}
    b._tick_hunter_ideas()
    assert not b.tg.sent
    assert any(k.startswith("idea_2026-11-02_MP.push.txt@") and k != "idea_2026-11-02_MP.push.txt@0000000000"
               for k in b.state["hunter_delivered"])
    # ре-гейт №2 03.11 (П8): сменились дата развилки/заголовок/план — НЕ тихо: уходит обновлением с пометкой
    b2, _n2 = _setup(tmp_path / "m", monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    b2.state["hunter_delivered"] = ["idea_2026-11-02_MP.push.txt@0000000000"]
    b2.state["hunter_lids"] = {"h_2026-11-02_MP": {"run_id": "h_2026-11-02_MP", "catalyst_date": "2026-01-01",
                                                   "header": "старый заголовок", "sealed": True}}
    b2._tick_hunter_ideas()
    assert b2.tg.sent and "Поменялись дата развилки" in b2.tg.sent[-1][1]
    lid = b2.state["hunter_lids"]["h_2026-11-02_MP"]
    assert lid["header"] != "старый заголовок" and lid["catalyst_date"] != "2026-01-01"


def test_second_check_line_answers_itself():
    from ops import hunter_court as HC
    line = HC.second_check_line({"objection": "вход может быть задержкой текста",
                                 "answer": "тогда продаю на ближайшем закрытии"})
    assert "Мой ответ: «тогда продаю на ближайшем закрытии»" in line and "сверь" not in line


def test_delivery_journal_records_what_reached_owner(tmp_path, monkeypatch):
    """Аудит 03.11 (P0): journal/deliveries.jsonl — что РЕАЛЬНО ушло владельцу (вид, файл, хеш
    текста, кнопки), тихий день и суточное «бот жив»; по нему считаются дни с идеей точки Б."""
    import datetime as _dt
    import json as _json
    dl = tmp_path / "deliv.jsonl"
    monkeypatch.setattr(BOT, "DELIVERIES_PATH", dl)
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-01_MP.push.txt", GOOD)])
    b._tick_hunter_ideas()
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"server_observation_push": False, "daily_hunt": True})
    b.state["idea_day_delivered"] = None
    b._tick_idea_day_watchdog(_dt.datetime(2026, 11, 3, BOT.WATCHDOG_HOUR_UTC, 5, tzinfo=_dt.timezone.utc))
    day = _dt.datetime(2026, 11, 3, 16, 0, tzinfo=_dt.timezone.utc)
    b._tick_heartbeat(day)
    b._tick_heartbeat(day)                                      # раз в сутки
    rows = [_json.loads(x) for x in dl.read_text("utf-8").splitlines()]
    kinds = [r["kind"] for r in rows]
    assert kinds == ["идея охотника", "тихий день", "бот жив"]
    idea = rows[0]
    assert idea["ref"] == "idea_2026-11-01_MP.push.txt" and idea["buttons"] is True
    assert idea["lint_ok"] is True and len(idea["sha256"]) == 64 and idea["message_id"]


def test_backup_idea_goes_only_after_leader_is_rejected(tmp_path, monkeypatch):
    """Аудит 03.11 (P0): запасная (reports/ideas/alt/) уходит тем же путём, но только когда лидер
    даты окончательно отбракован; при доставленном лидере — молчит."""
    import json as _json
    from test_idea_gate import CARD
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-01_BAD.push.txt", "Жаргон: каскад и edge 🚀")])
    alt = tmp_path / "reports" / "ideas" / "alt"
    alt.mkdir()
    (alt / "idea_2026-11-01_MP.push.txt").write_text(GOOD, encoding="utf-8")
    (alt / "idea_2026-11-01_MP.md").write_text(MD, encoding="utf-8")
    (alt / "idea_2026-11-01_MP.card.json").write_text(_json.dumps(CARD, ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_ideas()                              # лидер бракуется — показан «для обсуждения»
    assert len(b.tg.sent) == 1 and "показываю для обсуждения" in b.tg.sent[0][1]
    b._tick_hunter_ideas()                              # следующий тик — запасная
    sent = [t for _c, t, _k in b.tg.sent]
    assert len(sent) == 2 and "проверочная идея" in sent[1]
    lid = b.state["hunter_lids"]["h_2026-11-01_MP"]
    assert lid["idea_file"] == "alt/idea_2026-11-01_MP.push.txt" and lid.get("backup")
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 2                          # одна запасная на дату, без повторов
    from orchestrator import deep_dive as DD             # «Качаем» по запасной находит её карточку
    assert DD.hunter_card("h_2026-11-01_MP", tmp_path / "reports" / "ideas")["ticker"] == CARD["ticker"]


def test_backup_silent_when_leader_delivered(tmp_path, monkeypatch):
    import json as _json
    from test_idea_gate import CARD
    b, _n = _setup(tmp_path, monkeypatch, [("idea_2026-11-01_MP.push.txt", GOOD)])
    alt = tmp_path / "reports" / "ideas" / "alt"
    alt.mkdir()
    (alt / "idea_2026-11-01_ZZ.push.txt").write_text(GOOD, encoding="utf-8")
    (alt / "idea_2026-11-01_ZZ.md").write_text(MD, encoding="utf-8")
    (alt / "idea_2026-11-01_ZZ.card.json").write_text(_json.dumps(CARD, ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_ideas()
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 1 and "h_2026-11-01_ZZ" not in (b.state.get("hunter_lids") or {})


def test_honest_zero_delivered_even_on_weekend_and_linted(tmp_path, monkeypatch):
    import datetime as _dt
    import json as _json
    b, notes = _setup(tmp_path, monkeypatch, [])
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"server_observation_push": False})
    sat = _dt.datetime(2026, 11, 7, BOT.WATCHDOG_HOUR_UTC, 5, tzinfo=_dt.timezone.utc)
    f = tmp_path / "reports" / "ideas" / "idea_2026-11-07_none.json"
    f.write_text(_json.dumps({"checked": 7, "reasons": [
        "у трёх бумаг повод уже отыгран ценой", "у остальных не нашлось подтверждённой даты события"],
        "best_candidate": {"name": "Cal-Maine Foods", "ticker": "CALM.US",
                           "what_missing": "нет даты решения регулятора",
                           "becomes_idea_if": "регулятор назначит дату слушаний до конца ноября"}},
        ensure_ascii=False), encoding="utf-8")
    b._tick_idea_day_watchdog(sat)
    msg = b.tg.sent[-1][1]
    assert "готов защищать, нет" in msg and "Cal-Maine Foods (CALM)" in msg and "Станет идеей, если" in msg
    assert "Проверил кандидатов: 7" in msg
    b2, notes2 = _setup(tmp_path / "x", monkeypatch, [])
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"server_observation_push": False, "daily_hunt": True})
    f2 = tmp_path / "x" / "reports" / "ideas" / "idea_2026-11-09_none.json"
    f2.write_text(_json.dumps({"reasons": ["шанс 60% мал"]}, ensure_ascii=False), encoding="utf-8")
    mon = _dt.datetime(2026, 11, 9, BOT.WATCHDOG_HOUR_UTC, 5, tzinfo=_dt.timezone.utc)
    b2._tick_idea_day_watchdog(mon)
    assert "пока не готова" in b2.tg.sent[-1][1] and any("Честный ноль" in n for n in notes2)


def test_more_ideas_under_hunter_shows_this_hunts_candidates(tmp_path, monkeypatch):
    """Аудит 03.11 (P1): «Что ещё было» под идеей охотника — кандидаты ЭТОЙ охоты простыми словами
    (без линз FIX/PASS и служебных условий), без лидера; журнала нет — прежний Топ-3 сервера."""
    import json as _json
    b, _n = _setup(tmp_path, monkeypatch, [])
    log_rows = [
        {"дата": "2026-11-02", "инструмент": "MP (MP Materials — добытчик редкоземов)", "вердикт": "выбрана"},
        {"дата": "2026-11-02", "инструмент": "MU (Micron Technology — производитель памяти)",
         "вердикт": "не доведена", "причина": "Факты — FIX: не открыты", "пересмотреть_если": "гард по URL"},
        {"дата": "2026-11-02", "инструмент": "CTVA (Corteva — семена и защита растений)", "вердикт": "отвергнута"},
        {"дата": "2026-11-01", "инструмент": "XLE (Energy Select — фонд нефтяников)", "вердикт": "отвергнута"}]
    (tmp_path / "reports" / "ideas" / "hunt_log.jsonl").write_text(
        "".join(_json.dumps(r, ensure_ascii=False) + "\n" for r in log_rows), encoding="utf-8")
    b.state["last_idea_day"] = {"run_id": "h_2026-11-02_MP", "lead": "MP.US", "source": "hunter"}
    b._cmd_more_ideas("555")
    t = b.tg.sent[-1][1]
    assert "Micron Technology (MU), производитель памяти" in t and "Corteva (CTVA)" in t
    assert "MP Materials" not in t and "XLE" not in t and "FIX" not in t and "URL" not in t
    assert "проверка нашла улику" in t and "не инвестиционная рекомендация" in t


def test_scheduled_jobs_run_behind_flags_once_per_day(tmp_path, monkeypatch):
    """Аудит 03.11 (P1 №24): «ок» владельца = флаг в presentation.yaml; бот сам запускает задачу раз
    в её день после её часа, через cron_alert.sh, не дублирует идущую; без флага — ничего."""
    import datetime as _dt
    monkeypatch.setattr(BOT, "ROOT", tmp_path)
    (tmp_path / "journal").mkdir()
    b = _bot()
    started = []

    class P:
        def __init__(self, cmd, **k):
            started.append(cmd)
            self.done = False

        def poll(self):
            return 0 if self.done else None
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {})
    tue = _dt.datetime(2026, 11, 10, 9, 45, tzinfo=_dt.timezone.utc)
    b._tick_scheduled_jobs(tue, popen=P)
    assert not started                                         # флаги выключены
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"deep_dive_auto": True, "week_odds_auto": True})
    b._tick_scheduled_jobs(_dt.datetime(2026, 11, 10, 8, 0, tzinfo=_dt.timezone.utc), popen=P)
    assert not started                                         # раньше своего часа
    b._tick_scheduled_jobs(tue, popen=P)
    labels = sorted(c[1] for c in started)
    assert labels == ["deep_dive", "week_odds"] and all(c[0].endswith("cron_alert.sh") for c in started)
    b._tick_scheduled_jobs(tue, popen=P)
    assert len(started) == 2                                   # раз в день
    wed = _dt.datetime(2026, 11, 11, 9, 45, tzinfo=_dt.timezone.utc)
    b._tick_scheduled_jobs(wed, popen=P)                       # deep_dive ещё идёт — второй не стартует
    assert len(started) == 2
    for pr in b._job_procs.values():
        pr.done = True
    b._tick_scheduled_jobs(wed, popen=P)                       # завершился → в среду только deep_dive
    assert [c[1] for c in started[2:]] == ["deep_dive"]


def test_silent_dozor_not_pushed_and_watchdog_says_why(tmp_path, monkeypatch):
    """Аудит 03.11 (P1 №13): служебные заметки охотника владельцу не уходят; сторож шлёт ОДНО
    сообщение с причиной простыми словами."""
    import datetime as _dt
    import json as _json
    monkeypatch.setattr(BOT, "ROOT", tmp_path)
    (tmp_path / "journal").mkdir()
    b = _bot()
    b._notice_dozor("Идея охотника idea_x.push.txt не прошла серверный шлагбаум (ход 3%) — в Telegram не ушла.")
    b._notice_owner("Сервер забрал новый код, но он не компилируется.")
    rows = [_json.loads(x) for x in (tmp_path / "journal" / "notices.jsonl").read_text("utf-8").splitlines()]
    assert rows[0]["silent"] is True and "silent" not in rows[1]
    b._tick_notices()
    sent = [t for _c, t, _k in b.tg.sent]
    assert sent == ["Сервер забрал новый код, но он не компилируется."]
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"server_observation_push": False, "daily_hunt": True})
    day = rows[0]["ts"][:10]
    d = _dt.datetime.fromisoformat(day + "T15:05:00+00:00")
    if d.isoweekday() > 5:
        d = d - _dt.timedelta(days=d.isoweekday() - 5)
        (tmp_path / "journal" / "notices.jsonl").write_text(
            _json.dumps({**rows[0], "ts": d.date().isoformat() + "T10:00:00+00:00"}, ensure_ascii=False) + "\n",
            encoding="utf-8")
    b._tick_idea_day_watchdog(d)
    msg = b.tg.sent[-1][1]
    assert "перестала проходить планку" in msg and len(b.tg.sent) == 2


def test_job_flags_survive_real_yaml_load_and_format_save(tmp_path):
    """Ре-гейт 03.11 (блокер): флаги *_auto читаются из НАСТОЯЩЕГО YAML (раньше load_presentation их
    выбрасывал — ни одна задача за флагом не стартовала) и не стираются командой /format."""
    p = tmp_path / "presentation.yaml"
    p.write_text("mode: long\nprice_snapshot_auto: true\ndeep_dive_auto: false\n", encoding="utf-8")
    pres = BOT.R.load_presentation(p)
    assert pres["price_snapshot_auto"] is True and pres["deep_dive_auto"] is False
    BOT.R.save_presentation(mode="short", path=p)
    assert BOT.R.load_presentation(p)["price_snapshot_auto"] is True
    real = BOT.R.load_presentation(ROOT / "config" / "presentation.yaml")
    assert real["price_snapshot_auto"] is True                 # боевой конфиг: снимок цен включён
    assert real["event_menu_auto"] is True                     # 04.11: меню событий включено владельцем


def test_honest_zero_goes_in_the_morning_and_snapshot_exact_date(tmp_path, monkeypatch):
    """Ре-гейт 03.11: честный ноль уходит сразу (до 15:00 — засчитывается точкой Б), а не в час
    сторожа; снимок цен не выдаёт закрытие прошлого дня за цену в день повода."""
    import datetime as _dt
    import json as _json
    b, _n = _setup(tmp_path, monkeypatch, [])
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"server_observation_push": False})
    (tmp_path / "reports" / "ideas" / "idea_2026-11-04_none.json").write_text(_json.dumps(
        {"checked": 3, "reasons": ["факты не удалось подтвердить первоисточниками"]}, ensure_ascii=False), "utf-8")
    b._tick_idea_day_watchdog(_dt.datetime(2026, 11, 4, 5, 10, tzinfo=_dt.timezone.utc))
    assert b.tg.sent and "готов защищать, нет" in b.tg.sent[-1][1]
    b2, _n2 = _setup(tmp_path / "y", monkeypatch, [])
    b2._tick_idea_day_watchdog(_dt.datetime(2026, 11, 4, 5, 10, tzinfo=_dt.timezone.utc))
    assert not b2.tg.sent                                         # без ноля до часа сторожа — тишина
    import price_snapshot as PS
    snap = tmp_path / "s.json"
    snap.write_text(_json.dumps({"as_of": "2026-11-03", "symbols": {"MP.US": [
        ["2026-10-30", 39.5], ["2026-11-02", 38.4], ["2026-11-03", 38.0]]}}), encoding="utf-8")
    assert PS.lookup("MP", "2026-11-02", path=snap)["точно_на_дату"] is True
    assert PS.lookup("MP", "2026-11-01", path=snap)["точно_на_дату"] is False      # воскресенье
    late = PS.lookup("MP", "2026-11-04", path=snap)
    assert late["on_or_before"] is None and late["точно_на_дату"] is False


def test_regate2_on_demand_retry_and_one_idea_per_day(tmp_path, monkeypatch):
    """Ре-гейт №2 03.11: (1) «найди идею» в Telegram — подсказка про охоту по запросу, не старый прогон;
    (2) режим по запросу — сторож «идея не готова» по часам молчит; (3) сбой Telegram не теряет выпуск
    «Шансов недели» (знак двигается только после отправки); (4) после запасной лидер той же даты не уходит."""
    import datetime as _dt
    import json as _json
    from test_idea_gate import CARD
    b, _n = _setup(tmp_path, monkeypatch, [])
    assert BOT.Bot._intent_hunt("найди идею про медь") and not BOT.Bot._intent_hunt("прогон")
    talked = []
    monkeypatch.setattr(b, "_chat", lambda chat, text: talked.append(text))
    b._on_message({"chat": {"id": b.chat_id}, "text": "найди идею про медь"})
    # 04.11 «сними рельсы»: «найди идею» = разговор «круги на воде» с агентом диалога, не старый прогон
    assert talked == ["найди идею про медь"]
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"server_observation_push": False})
    n0 = len(b.tg.sent)
    b._tick_idea_day_watchdog(_dt.datetime(2026, 11, 4, 16, 0, tzinfo=_dt.timezone.utc))
    assert len(b.tg.sent) == n0                                    # по запросу — без «не готова»
    # (3) «Шансы недели»: сбой отправки → повтор
    d = tmp_path / "journal" / "week_odds"
    d.mkdir(parents=True)
    from orchestrator import week_odds as WO
    from test_week_odds import _theses, _mechs, StubClient, NOW
    base = WO.run_week_odds(mode="mock", seal=False, now=NOW, theses_path=_theses(tmp_path),
                            mechs_path=_mechs(tmp_path), out_dir=tmp_path / "x", client=StubClient())
    (d / "wo_20261110T081000Z.json").write_text(_json.dumps({**base, "mode": "live", "запечатано": 2,
                                                             "печать_запрошена": True}, ensure_ascii=False), "utf-8")
    monkeypatch.setattr(BOT.R, "load_presentation", lambda: {"week_odds_push": True})
    real = b.tg.send_message
    monkeypatch.setattr(b.tg, "send_message", lambda *a, **k: None)
    b._tick_week_odds()
    monkeypatch.setattr(b.tg, "send_message", real)
    b._tick_week_odds()
    assert any("Шансы недели" in t for _c, t, _k in b.tg.sent)
    # (4) запасная ушла → поздно доделанный лидер той же даты не уходит второй идеей
    b2, _n2 = _setup(tmp_path / "z", monkeypatch, [])
    ideas = tmp_path / "z" / "reports" / "ideas"
    b2.state["hunter_alt_days"] = ["2026-11-01"]
    (ideas / "idea_2026-11-01_MP.push.txt").write_text(GOOD, encoding="utf-8")
    (ideas / "idea_2026-11-01_MP.md").write_text(MD, encoding="utf-8")
    (ideas / "idea_2026-11-01_MP.card.json").write_text(_json.dumps(CARD, ensure_ascii=False), encoding="utf-8")
    b2._tick_hunter_ideas()
    assert not b2.tg.sent



def test_held_idea_is_shown_now_and_recorded_later_with_short_note(tmp_path, monkeypatch):
    """Владелец 04.11: DHT сервер придержал (рынок далеко за границей входа) и молчал. Теперь: записка
    уходит СРАЗУ с пометкой «в счёт пока не записал, входить рано»; когда цена подошла — запись в
    счёт и КОРОТКОЕ сообщение без повтора записки и без вторых кнопок."""
    import json as _json
    import datetime as _dt
    from ops import hunter_seal as HS
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    src = ROOT / "reports" / "ideas"
    text = (src / "idea_2026-11-02_MP.push.txt").read_text("utf-8")
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", text)])
    card = _json.loads((src / "idea_2026-11-02_MP.card.json").read_text("utf-8"))
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").write_text(
        _json.dumps(card, ensure_ascii=False), encoding="utf-8")
    lim = float(card["entry_limit"])
    last = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    closes = [lim * (1.03 if i % 2 else 0.97) for i in range(60)]

    def prices(px):
        return lambda a, td=None, con=None: {"last_close": px, "last_date": last, "trigger_close": card["trigger_close"],
                                              "trigger_date": td, "closes": closes + [px]}
    monkeypatch.setattr(HS, "_server_prices", prices(round(lim * 1.08, 2)))
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 1
    _c, text1, kb = b.tg.sent[0]
    assert "в счёт пока не записал" in text1 and "входить пока рано" in text1 and kb
    assert not pred.exists() or all(_json.loads(x)["kind"] != "hunter_idea" for x in pred.read_text("utf-8").splitlines())
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 1                                   # показана один раз
    monkeypatch.setattr(HS, "_server_prices", prices(round(lim * 1.01, 2)))
    b.state["hunter_retry"] = {}                                  # час повтора наступил
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 2, b.tg.sent[-1][1][:300]
    _c2, text2, kb2 = b.tg.sent[1]
    assert "цена подошла к входу в пределах правила" in text2 and "записал проверку в счёт" in text2
    assert kb2 is None and "входить только на его условиях" in text2
    assert len(text2) < len(text1)
    rows = [_json.loads(x) for x in pred.read_text("utf-8").splitlines()]
    assert any(r["kind"] == "hunter_idea" for r in rows)


def _held_setup(tmp_path, monkeypatch, verdict="PASS"):
    """Реальная записка MP (вход по условию) + серверные цены по желанию теста."""
    import json as _json
    import datetime as _dt
    from ops import hunter_seal as HS
    pred = tmp_path / "pred.jsonl"
    monkeypatch.setattr(HS, "PRED", pred)
    src = ROOT / "reports" / "ideas"
    text = (src / "idea_2026-11-02_MP.push.txt").read_text("utf-8")
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", text)], verdict=verdict)
    card = _json.loads((src / "idea_2026-11-02_MP.card.json").read_text("utf-8"))
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").write_text(
        _json.dumps(card, ensure_ascii=False), encoding="utf-8")
    lim = float(card["entry_limit"])
    last = (_dt.date.today() - _dt.timedelta(days=1)).isoformat()
    closes = [lim * (1.03 if i % 2 else 0.97) for i in range(60)]

    def at(px):
        monkeypatch.setattr(HS, "_server_prices", lambda a, td=None, con=None: {
            "last_close": px, "last_date": last, "trigger_close": card["trigger_close"], "trigger_date": td,
            "closes": closes + [px]})
    return b, notes, at, lim, pred


def test_shown_held_idea_later_killed_by_court_gets_one_owner_line(tmp_path, monkeypatch):
    """Ревью 04.11 (high): показанную «вход пока рано» идею потом отверг суд — владельцу одна строка,
    а не тишина; повторов нет."""
    b, notes, at, lim, pred = _held_setup(tmp_path, monkeypatch, verdict="FATAL")
    at(round(lim * 1.08, 2))
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 1
    at(round(lim * 1.01, 2))
    b.state["hunter_retry"] = {}
    b._tick_hunter_ideas()
    b._tick_hunter_ideas()
    owner = [n for n in notes if "в счёт эту идею не записал" in n]
    assert len(b.tg.sent) == 1 and len(owner) == 1 and "нашла довод против" in owner[0]
    assert "так и не подошла" not in owner[0]


def test_skip_on_shown_idea_survives_recording_and_blocks_reminder(tmp_path, monkeypatch):
    """Ревью 04.11: «Мимо» под показанной идеей не теряется при её записи в счёт; напоминания нет."""
    import datetime as _dt
    b, _notes, at, lim, _pred = _held_setup(tmp_path, monkeypatch)
    at(round(lim * 1.08, 2))
    b._tick_hunter_ideas()
    rid = "h_2026-11-02_MP"
    b.state["hunter_lids"][rid]["action"] = "skip"
    at(round(lim * 1.01, 2))
    b.state["hunter_retry"] = {}
    b._tick_hunter_ideas()
    lid = b.state["hunter_lids"][rid]
    assert lid.get("action") == "skip" and lid.get("sealed")
    n = len(b.tg.sent)
    day = lid.get("catalyst_date")
    if day:
        b._tick_hunter_fork_reminders(_dt.datetime.fromisoformat(day + "T12:30:00+00:00"))
    assert len(b.tg.sent) == n


def test_shown_unrecorded_idea_still_gets_fork_reminder_and_is_logged_apart(tmp_path, monkeypatch):
    """Ревью 04.11: обещанное запиской напоминание в день развилки приходит и по показанной (не записанной)
    идее — с пометкой; доставка показа — отдельным видом, замер точки Б её как идею охотника не считает."""
    import datetime as _dt
    import json as _json
    b, _notes, at, lim, _pred = _held_setup(tmp_path, monkeypatch)
    log_path = tmp_path / "deliv.jsonl"
    monkeypatch.setattr(BOT, "DELIVERIES_PATH", log_path)
    at(round(lim * 1.08, 2))
    b._tick_hunter_ideas()
    kinds = [_json.loads(x)["kind"] for x in log_path.read_text("utf-8").splitlines()]
    assert kinds == ["идея для обсуждения"]
    lid = b.state["hunter_lids"]["h_2026-11-02_MP"]
    assert lid.get("unrecorded") and lid.get("catalyst_date")
    b._tick_hunter_fork_reminders(_dt.datetime.fromisoformat(lid["catalyst_date"] + "T12:30:00+00:00"))
    assert "В счёт эта идея не записана" in b.tg.sent[-1][1]


def test_gate_reasons_reach_owner_in_plain_words(tmp_path, monkeypatch):
    """Ревью 04.11 (high): сырые строки шлагбаума («асимметрия 0.86 < 1.5», «сырая вероятность», «§9»)
    владельцу не уходят — только человеческие слова."""
    import json as _json
    from test_idea_gate import CARD
    b, _notes = _setup(tmp_path, monkeypatch, [("idea_2026-11-02_MP.push.txt", GOOD)])
    bad = {**CARD, "target_price": 41.0, "spec9": {**CARD["spec9"], "probability": 0.99}}
    (tmp_path / "reports" / "ideas" / "idea_2026-11-02_MP.card.json").write_text(
        _json.dumps(bad, ensure_ascii=False), encoding="utf-8")
    b._tick_hunter_ideas()
    assert len(b.tg.sent) == 1
    t = b.tg.sent[0][1]
    assert "показываю для обсуждения" in t
    for raw in ("асимметрия", "вероятност", "§9", "< 1.5", ".push.txt"):
        assert raw not in t, raw


def test_card_older_than_window_is_not_shown(tmp_path, monkeypatch):
    """Ревью 04.11: карточка старше окна печати (запасная после снятия лидера) с непересчитанными ценами
    «для обсуждения» не показывается."""
    from ops import hunter_seal as HS
    b, notes = _setup(tmp_path, monkeypatch, [("idea_2026-10-20_MP.push.txt", GOOD)])
    monkeypatch.setattr(HS, "MAX_SEAL_LAG_DAYS", 3)
    b._tick_hunter_ideas()
    assert not b.tg.sent and any("шлагбаум" in n for n in notes)


def test_status_back_from_waiting_to_active_is_announced(tmp_path, monkeypatch):
    """Испытатель 17.11: цена вернулась к границе входа → «действует» — владелец получает одну строку,
    а не остаётся с последним «по плану не входить»."""
    import datetime as _dt
    import json as _json
    from ops import idea_revision as IR
    b, _notes = _setup(tmp_path, monkeypatch, [])
    d = b._ideas_dir()
    d.mkdir(parents=True, exist_ok=True)
    d0 = _dt.datetime.now(_dt.timezone.utc).date()                 # _idea_current смотрит на сегодняшнюю дату
    card = _json.loads((ROOT / "reports" / "ideas" / "idea_2026-11-04_FSLR.card.json").read_text("utf-8"))
    card["catalyst"]["date"] = str(d0 + _dt.timedelta(days=30))     # испытатель 08.12: катализатор 04.12 прошёл —
    (d / "idea_2026-11-04_FSLR.card.json").write_text(              # тест проверяет «ждёт входа», не катализатор
        _json.dumps(card, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(IR, "REV_DIR", tmp_path / "rev")
    day1, day2 = str(d0 - _dt.timedelta(days=2)), str(d0 - _dt.timedelta(days=1))
    prices = {"v": [(day1, 201.14)]}
    monkeypatch.setattr(IR, "closes_from_snapshot", lambda *a, **k: prices["v"])
    b.state["hunter_lids"] = {"h_2026-11-04_FSLR": {"run_id": "h_2026-11-04_FSLR", "lead": "FSLR.US",
                                                    "source": "hunter", "sealed": True, "name": "First Solar"}}
    t = _dt.datetime(2026, 11, 9, 12, 0, tzinfo=_dt.timezone.utc)
    b._tick_idea_status(t)
    assert "«ждёт входа»" in b.tg.sent[-1][1]
    prices["v"] = [(day1, 201.14), (day2, 171.39)]
    b._idea_status_at = None
    n = len(b.tg.sent)
    b._tick_idea_status(t + _dt.timedelta(days=5))
    new = [m for _c, m, _k in b.tg.sent[n:]]
    assert len(new) == 1 and "«действует»" in new[0] and "снова действует" in new[0]
