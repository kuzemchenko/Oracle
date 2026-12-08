# -*- coding: utf-8 -*-
"""Тесты журнала автопилота: печать, неизменность, вход без заглядывания, сверка исходов."""
import json
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

import autopilot_journal as J   # noqa: E402


def _bet(**kw):
    b = {"id": "ap_2026-12-08_XYZ.US_L", "дата": "2026-12-08", "бумага": "XYZ.US", "направление": "лонг",
         "W": 0.10, "L": 0.05, "c": 0.002, "p": 0.45, "E": 0.0173, "отношение": 2.0, "срок_дней": 3,
         "оценка": 6, "слово": "рабочая", "ступень": 2, "круг": 1, "ts": "2026-12-08T07:30:00+00:00"}
    b.update(kw)
    return b


def test_seal_and_verify_and_tamper(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    J.seal_day("2026-12-08", "ставка", path=p, ставка="ap_2026-12-08_XYZ.US_L")
    assert J.verify(p)["ok"]
    lines = p.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[0]); rec["p"] = 0.9                      # подмена шанса задним числом
    p.write_text(json.dumps(rec, ensure_ascii=False) + "\n" + lines[1] + "\n", encoding="utf-8")
    assert not J.verify(p)["ok"]


def test_truncation_caught_by_anchor(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    J.seal_day("2026-12-08", "ставка", path=p)
    first = p.read_text(encoding="utf-8").splitlines()[0]
    p.write_text(first + "\n", encoding="utf-8")
    assert not J.verify(p)["ok"]


def test_seal_refuses_negative_expectation_and_duplicates(tmp_path):
    p = tmp_path / "ap.jsonl"
    with pytest.raises(ValueError):
        J.seal_bet(_bet(E=-0.01), path=p)
    J.seal_bet(_bet(E=-0.01, shadow=True, id="t1"), path=p)         # тень с минусом — пишется (честный счёт)
    J.seal_bet(_bet(), path=p)
    with pytest.raises(ValueError):
        J.seal_bet(_bet(), path=p)
    with pytest.raises(ValueError):
        J.seal_bet({k: v for k, v in _bet(id="x").items() if k != "p"}, path=p)


def test_resolve_entry_after_seal_and_outcome(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    bars = [("2026-12-05", 50.0), ("2026-12-08", 100.0), ("2026-12-09", 104.0), ("2026-12-10", 111.0)]
    r = J.resolve_all(path=p, fetch=lambda s, since: [b for b in bars if b[0] >= since], log=lambda *a: None)
    assert r == {"входов": 1, "исходов": 1}
    bets, _ = J.state(p)
    b = bets["ap_2026-12-08_XYZ.US_L"]
    assert b["вход"]["дата_входа"] == "2026-12-08" and b["вход"]["цена_входа"] == 100.0   # не 05.12
    assert b["исход"]["исход"] == "цель" and b["исход"]["дата_выхода"] == "2026-12-10"
    assert J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None) == {"входов": 0, "исходов": 0}
    assert J.verify(p)["ok"]


def test_resolve_waits_when_no_close_yet(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(ts="2026-12-08T22:00:00+00:00"), path=p)
    r = J.resolve_all(path=p, fetch=lambda s, since: [("2026-12-08", 100.0)], log=lambda *a: None)
    assert r == {"входов": 0, "исходов": 0}


def test_append_refuses_after_lost_tail(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    J.seal_day("2026-12-08", "ставка", path=p)
    first = p.read_text(encoding="utf-8").splitlines()[0]
    p.write_text(first + "\n", encoding="utf-8")                  # потерян хвост
    with pytest.raises(J.JournalBroken):
        J.seal_day("2026-12-09", "без ставки", path=p)            # запись не «узаконивает» усечение
    assert not J.verify(p)["ok"]


def test_crash_between_line_and_anchor_is_recovered_only_for_declared_tail(tmp_path, monkeypatch):
    import json as _json
    from mathlib import sealing as SEAL
    p = tmp_path / "ap.jsonl"
    J.seal_day("2026-12-08", "без ставки", path=p)
    real = SEAL._write_anchor
    calls = {"n": 0}

    def crash(path, count, last):
        calls["n"] += 1
        raise RuntimeError("обрыв процесса до обновления якоря")
    monkeypatch.setattr(SEAL, "_write_anchor", crash)
    with pytest.raises(RuntimeError):
        J.seal_day("2026-12-09", "без ставки", path=p)
    monkeypatch.setattr(SEAL, "_write_anchor", real)
    assert J.verify(p)["ok"]                               # проверка сама дозавершила объявленную запись
    J.seal_day("2026-12-10", "без ставки", path=p)
    assert J.verify(p)["ok"] and len(J.read(p)) == 3


def test_undeclared_tail_is_not_accepted(tmp_path):
    import json as _json
    p = tmp_path / "ap.jsonl"
    J.seal_day("2026-12-08", "без ставки", path=p)
    rec = _json.loads(p.read_text(encoding="utf-8").splitlines()[0])
    with open(p, "a", encoding="utf-8") as f:                 # чужая дописка в обход append, без намерения
        f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    with pytest.raises(J.JournalBroken):
        J.seal_day("2026-12-09", "без ставки", path=p)


def test_half_written_line_is_rolled_back(tmp_path, monkeypatch):
    import builtins, io
    p = tmp_path / "ap.jsonl"
    J.seal_day("2026-12-08", "без ставки", path=p)
    real_open = builtins.open

    class Half(io.TextIOWrapper):
        pass

    def broken_open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        if str(file) == str(p) and "a" in mode:
            w = f.write

            def half(s):
                w(s[: len(s) // 2])
                f.flush()
                raise RuntimeError("обрыв посреди строки")
            f.write = half
        return f
    monkeypatch.setattr(builtins, "open", broken_open)
    with pytest.raises(RuntimeError):
        J.seal_day("2026-12-09", "без ставки", path=p)
    monkeypatch.setattr(builtins, "open", real_open)
    J.seal_day("2026-12-10", "без ставки", path=p)          # оборванная строка снята, запись идёт
    assert J.verify(p)["ok"] and [r["дата"] for r in J.read(p)] == ["2026-12-08", "2026-12-10"]


def test_half_line_is_repaired_before_first_read(tmp_path, monkeypatch):
    import builtins
    p = tmp_path / "ap.jsonl"
    J.seal_day("2026-12-08", "без ставки", path=p)
    real_open = builtins.open

    def broken_open(file, mode="r", *a, **k):
        f = real_open(file, mode, *a, **k)
        if str(file) == str(p) and "a" in mode:
            w = f.write

            def half(s):
                w(s[: len(s) // 2])
                f.flush()
                raise RuntimeError("обрыв")
            f.write = half
        return f
    monkeypatch.setattr(builtins, "open", broken_open)
    with pytest.raises(RuntimeError):
        J.seal_day("2026-12-09", "без ставки", path=p)
    monkeypatch.setattr(builtins, "open", real_open)
    bets, days = J.state(p)                                  # чтение не падает: строка снята до чтения
    assert list(days) == ["2026-12-08"] and J.verify(p)["ok"]


def test_entry_waits_for_promised_session_and_gaps(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)                               # печать 08.12 07:30 → обещанный вход — закрытие 08.12
    bars = [("2026-12-09", 104.0), ("2026-12-10", 111.0)]    # бара 08.12 нет
    assert J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None) == {"входов": 0, "исходов": 0}
    bars2 = [("2026-12-08", 100.0), ("2026-12-10", 111.0)]   # пробел 09.12 внутри срока — исход не судим
    assert J.resolve_all(path=p, fetch=lambda s, since: bars2, log=lambda *a: None) == {"входов": 1, "исходов": 0}


def test_parallel_resolution_writes_once(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    bars = [("2026-12-08", 100.0), ("2026-12-09", 104.0), ("2026-12-10", 111.0)]
    f = lambda s, since: bars                                  # noqa: E731
    J.resolve_all(path=p, fetch=f, log=lambda *a: None)
    # вторая «параллельная» сверка, видевшая старое состояние: записи вход/исход не задвоятся
    rec_in = {"тип": "вход", "ref": "ap_2026-12-08_XYZ.US_L", "дата_входа": "2026-12-08", "цена_входа": 100.0}
    assert J.append(rec_in, p, unique=("тип", "ref")) is None
    kinds = [r["тип"] for r in J.read(p)]
    assert kinds.count("вход") == 1 and kinds.count("исход") == 1


def test_unicode_line_separator_in_text_does_not_split_record(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_day("2026-12-08", "без ставки", path=p, почему="заголовок с разделителем")
    assert J.read(p)[0]["почему"] == "заголовок с разделителем" and J.verify(p)["ok"]


def test_resolution_waits_without_calendar(tmp_path, monkeypatch):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    monkeypatch.setattr(J, "_calendar", lambda: (_ for _ in ()).throw(J.CalendarUnavailable("нет файла")))
    bars = [("2026-12-08", 100.0), ("2026-12-09", 104.0), ("2026-12-10", 111.0)]
    assert J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None) == {"входов": 0, "исходов": 0}


def test_promised_session_stored_in_bet_is_used(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(ts="2026-12-24T19:00:00+00:00", сессия_входа="2026-12-28", дата="2026-12-24"), path=p)
    bars = [("2026-12-24", 90.0), ("2026-12-28", 100.0), ("2026-12-29", 112.0)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None)
    bets, _ = J.state(p)
    assert list(bets.values())[0]["вход"]["дата_входа"] == "2026-12-28"


def test_dividend_does_not_move_sealed_target(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10), path=p)                          # вход 100 → цель 110
    # дивиденд $1: скорректированная история сдвинулась (99), сырые закрытия — нет; 109.5 < 110 — цель НЕ достигнута
    bars = [("2026-12-08", 100.0, 99.0), ("2026-12-09", 105.0, 105.0), ("2026-12-10", 109.5, 109.5)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None)
    bets, _ = J.state(p)
    b = list(bets.values())[0]
    assert b["вход"]["цена_входа"] == 100.0 and b["исход"] is None


def test_split_is_converted_to_entry_units(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.30), path=p)
    # сплит 2:1 после входа: сырое 100 → 56 (это 112 в единицах входа) — цель достигнута, а не «−44%»
    bars = [("2026-12-08", 100.0, 50.0), ("2026-12-09", 52.0, 52.0), ("2026-12-10", 56.0, 56.0)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None,
                  splits_fetch=lambda s, since: [("2026-12-09", 2.0)])          # датированный сплит EODHD
    b = list(J.state(p)[0].values())[0]
    assert b["исход"]["исход"] == "цель" and abs(b["исход"]["цена_выхода"] - 112.0) < 1e-6


def test_missing_adjusted_price_waits(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.30), path=p)
    bars = [("2026-12-08", 100.0, None), ("2026-12-09", 52.0, 52.0), ("2026-12-10", 55.0, 55.0)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None,
                  splits_fetch=lambda s, since: None)                         # сплиты неизвестны и шкалы нет — ждём
    assert list(J.state(p)[0].values())[0]["исход"] is None



def test_exact_touch_of_recorded_target_is_a_win(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.05), path=p)
    bars = [("2026-12-08", 100.0, 100.0), ("2026-12-09", 110.0, 110.0), ("2026-12-10", 94.0, 94.0)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None)
    assert list(J.state(p)[0].values())[0]["исход"]["исход"] == "цель"


def test_five_for_four_split_is_not_a_loss(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.05), path=p)
    bars = [("2026-12-08", 100.0, 80.0), ("2026-12-09", 80.0, 80.0), ("2026-12-10", 81.0, 81.0)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None,
                  splits_fetch=lambda s, since: [("2026-12-09", 1.25)])
    b = list(J.state(p)[0].values())[0]
    assert b["исход"] is None or b["исход"]["исход"] != "выход"


def test_split_plus_dividend_is_not_a_false_win(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.30), path=p)
    # 2:1 и дивиденд $1 на старую акцию: 54.75 сырых = 109.5 в единицах входа < цели 110
    bars = [("2026-12-08", 100.0, 49.5), ("2026-12-09", 54.0, 54.0), ("2026-12-10", 54.75, 54.75)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None,
                  splits_fetch=lambda s, since: [("2026-12-09", 2.0)])
    assert list(J.state(p)[0].values())[0]["исход"] is None


def test_unexplained_jump_waits(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.05), path=p)
    bars = [("2026-12-08", 100.0, 80.0), ("2026-12-09", 80.0, 80.0), ("2026-12-10", 81.0, 81.0)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None, splits_fetch=lambda s, since: None)
    assert list(J.state(p)[0].values())[0]["исход"] is None        # список сплитов недоступен — не «−20%», ждём


def test_early_outcome_not_hidden_by_later_gap(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.05), path=p)
    bars = [("2026-12-08", 100.0, 100.0), ("2026-12-09", 111.0, 111.0), ("2026-12-10", 112.0, None)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None, splits_fetch=lambda s, since: None)
    assert list(J.state(p)[0].values())[0]["исход"]["исход"] == "цель"


def test_unknown_split_list_small_split_waits(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.05), path=p)
    # сплит 11:10 (не в списке — список недоступен): 110 → 100 без потери стоимости — не «−9%», а ожидание
    bars = [("2026-12-08", 110.0, 100.0), ("2026-12-09", 100.0, 100.0), ("2026-12-10", 101.0, 101.0)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None, splits_fetch=lambda s, since: None)
    assert list(J.state(p)[0].values())[0]["исход"] is None


def test_special_dividend_with_known_splits_uses_raw_barriers(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(W=0.10, L=0.05), path=p)
    # спецдивиденд $12: скорректированная история сдвинута на 12%; сплитов нет (список получен) — стоп по сырым $88
    bars = [("2026-12-08", 100.0, 88.0), ("2026-12-09", 88.0, 88.0), ("2026-12-10", 88.0, 88.0)]
    J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None, splits_fetch=lambda s, since: [])
    assert list(J.state(p)[0].values())[0]["исход"]["исход"] == "выход"


def test_zero_entry_price_is_not_recorded(tmp_path):
    p = tmp_path / "ap.jsonl"
    J.seal_bet(_bet(), path=p)
    bars = [("2026-12-08", 0.0, 0.0), ("2026-12-09", 104.0, 104.0)]
    assert J.resolve_all(path=p, fetch=lambda s, since: bars, log=lambda *a: None)["входов"] == 0
