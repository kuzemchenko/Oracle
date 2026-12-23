# -*- coding: utf-8 -*-
"""Предохранитель тестов ops/: НИ ОДИН тест не пишет боевые журналы рабочей копии (П16).

Инцидент 02.11: бот импортирует ops.hunter_seal, тест подменил путь у hunter_seal (другое имя
того же файла) — печать ушла в journal/predictions.jsonl облачной копии (откатано git checkout,
сервер не затронут). Теперь пути журнала печати охотника перенаправляются во временную папку
для ОБОИХ имён модуля, автоматически для каждого теста."""
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "ops")):
    if p not in sys.path:
        sys.path.insert(0, p)


def _journal_snapshot():
    """Размер и время изменения каждого файла journal/ — чтобы поймать ЛЮБУЮ запись теста в боевые журналы,
    даже по пути, который предохранитель ещё не перенаправляет (машинист 11.12: замены моделей автопилота)."""
    snap = {}
    base = ROOT / "journal"
    for f in base.rglob("*"):
        try:
            if f.is_file():
                st = f.stat()
                snap[str(f.relative_to(ROOT))] = (st.st_size, st.st_mtime_ns)
        except OSError:
            continue
    return snap


@pytest.fixture(autouse=True)
def _journal_untouched():
    before = _journal_snapshot()
    yield
    after = _journal_snapshot()
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert not changed, ("тест записал в боевой журнал (П16) — перенаправь путь в tmp_path в ops/tests/conftest.py: "
                         + ", ".join(changed[:5]))


@pytest.fixture(autouse=True)
def _no_battle_journal_writes(tmp_path, monkeypatch):
    import importlib
    # 12.12: журнал замен моделей (orchestrator/openrouter) и протоколы воронки — во временную папку
    for name in ("orchestrator.openrouter", "orchestrator.funnel", "orchestrator.challenge"):
        try:
            mod = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(mod, "FUNNEL_LOGS", tmp_path / "guard_funnel_logs")
    for name in ("ops.hunter_seal", "hunter_seal"):
        mod = importlib.import_module(name)
        monkeypatch.setattr(mod, "PRED", tmp_path / "guard_predictions.jsonl")
        monkeypatch.setattr(mod, "OUTC", tmp_path / "guard_outcomes.jsonl")
        # ИНЦИДЕНТ 13.11: test_battle_journal_blocked_in_cloud передаёт ЯВНЫЙ боевой путь и ждёт отказа
        # «только на сервере»; на самом сервере (/home/oracle/…) отказа нет — тест запечатал фальшивую
        # EQT-запись в настоящий journal/predictions.jsonl. Под тестами боевой журнал закрыт ВСЕГДА,
        # где бы ни шёл прогон (облако или сервер); временные пути — свободно.
        _orig_allowed = mod._battle_write_allowed

        def _deny_battle(target, _mod=mod, _orig=_orig_allowed):
            try:
                if pathlib.Path(target).resolve() == _mod.BATTLE_PRED.resolve():
                    return False
            except OSError:
                pass
            return _orig(target)
        monkeypatch.setattr(mod, "_battle_write_allowed", _deny_battle)
    # ревью 02.11: состояние бота и журнал решений владельца — тоже во временную папку
    # (bot_state.json исключён из git, поэтому порча была невидима; на сервере — живое состояние)
    for name in ("ops.bot_state", "bot_state"):
        try:
            st = importlib.import_module(name)
        except ImportError:
            continue
        monkeypatch.setattr(st, "STATE_PATH", tmp_path / "guard_bot_state.json")
        monkeypatch.setattr(st, "DECISIONS_PATH", tmp_path / "guard_decisions.jsonl")
    # аудит 03.11: журнал доставок бота — тоже мимо рабочей копии
    for name in ("ops.bot", "bot"):
        # 11.11: модуль бота мог ещё не быть импортирован этим тестом, а импортироваться позже внутри него —
        # тогда путь доставок оставался боевым (тест дописал строку в журнал облачной копии). Импортируем заранее.
        try:
            mod = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "DELIVERIES_PATH"):
            monkeypatch.setattr(mod, "DELIVERIES_PATH", tmp_path / "guard_deliveries.jsonl")
        if mod is not None and hasattr(mod, "POINT_VERDICTS_PATH"):
            monkeypatch.setattr(mod, "POINT_VERDICTS_PATH", tmp_path / "guard_point_verdicts.jsonl")
    # 04.11: журнал разговоров агента диалога и журнал трат — тоже мимо рабочей копии
    for name in ("ops.bot_agent", "bot_agent"):
        try:
            ag = importlib.import_module(name)
        except ImportError:
            continue
        monkeypatch.setattr(ag, "CHAT_LOG", tmp_path / "guard_chat_agent.jsonl")
        monkeypatch.setattr(ag, "CHAT_REQUESTS", tmp_path / "guard_chat_requests.jsonl")
    # VQ-4 (09.11): актуальные статусы идей и очереди поиска — тоже мимо рабочей копии
    for name in ("ops.idea_revision", "idea_revision"):
        try:
            ir = importlib.import_module(name)
        except ImportError:
            continue
        monkeypatch.setattr(ir, "REV_DIR", tmp_path / "guard_revisions")
    for name in ("ops.search_queue", "search_queue"):
        try:
            sq = importlib.import_module(name)
        except ImportError:
            continue
        monkeypatch.setattr(sq, "SEARCH_DIR", tmp_path / "guard_searches")
    # ИНЦИДЕНТ 22.11: после включения флага idea_verdict_push тест агента (поиск «медь», SCHN) записал свои
    # вердикты в настоящий reports/ideas/verdicts/verdicts.jsonl — по этому файлу считается счёт метода комитета.
    # Запись вердиктов и источники карты секторов (база, EODHD) под тестами — только временные/пустые;
    # тесты, которым нужны свои источники, подставляют их сами (их подмена идёт после этой).
    for name in ("ops.idea_verdict", "idea_verdict"):
        try:
            iv = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(iv, "OUT", tmp_path / "guard_verdicts")
        monkeypatch.setattr(iv, "DAILY_SEARCHES", tmp_path / "guard_searches_daily")
        monkeypatch.setattr(iv, "fetch_valuation", lambda *a, **k: None)
        # общий счёт и цены — не под тестами: без явно переданных ставок независимость «не измерена» (None)
        def _no_ledger(*a, **k):
            raise RuntimeError("под тестами открытые ставки передаются явно")
        monkeypatch.setattr(iv, "open_bets", _no_ledger)
        monkeypatch.setattr(iv, "_closes_for", lambda *a, **k: None)
    for name in ("ops.sector_view", "sector_view"):
        try:
            sv = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(sv, "FETCH", {"closes": lambda *a, **k: None, "general": lambda *a, **k: None})
        monkeypatch.setattr(sv, "CACHE", tmp_path / "guard_ticker_sector.json")
    # 22.11: ежедневная самостоятельная работа — её итоги, поиски, разговор и сообщения владельцу под тестами временные
    for name in ("ops.daily_committee", "daily_committee"):
        try:
            dc = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(dc, "OUT", tmp_path / "guard_daily")
        monkeypatch.setattr(dc, "SEARCH_ROOT", tmp_path / "guard_daily_searches")
        monkeypatch.setattr(dc, "CHAT", tmp_path / "guard_daily_chat.jsonl")
        monkeypatch.setattr(dc, "NOTICES", tmp_path / "guard_daily_notices.jsonl")
    # 25.11: ценовой будильник — лист ожидания под тестами временный
    for name in ("ops.bot_watchlist", "bot_watchlist"):
        try:
            wl = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(wl, "WATCHLIST_PATH", tmp_path / "guard_watchlist.jsonl")
    # 02.12: запись сделок из разговора — общий счёт под тестами временный
    for name in ("ops.ledger", "ledger"):
        try:
            lg = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(lg, "TRADES", tmp_path / "guard_trades.jsonl")
    # 23.12: имена бумаг из EODHD — под тестами без сети и без общего кэша
    for name in ("ops.bot_reports", "bot_reports"):
        try:
            br = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(br, "NAMES_CACHE", tmp_path / "guard_asset_names.json")
    monkeypatch.delenv("EODHD_API_KEY", raising=False)
    # 02.12: свежий якорь записи разговора — под тестами без сети
    for name in ("ops.chat_seal", "chat_seal"):
        try:
            cs = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(cs, "_eodhd_closes", lambda *a, **k: [])
    # 08.12: автопилот «Идея дня» — его журнал, карточки и состояние под тестами временные
    for name in ("ops.autopilot_journal", "autopilot_journal"):
        try:
            aj = importlib.import_module(name)
        except Exception:                                    # noqa: BLE001
            continue
        monkeypatch.setattr(aj, "JOURNAL", tmp_path / "guard_autopilot.jsonl")
    try:
        ap = importlib.import_module("orchestrator.autopilot")
        monkeypatch.setattr(ap, "OUT", tmp_path / "guard_autopilot_out")
        monkeypatch.setattr(ap, "COSTS", tmp_path / "guard_costs.jsonl")
    except Exception:                                        # noqa: BLE001
        pass
    yield
