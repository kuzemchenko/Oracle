# -*- coding: utf-8 -*-
"""ops/bot_autopilot.py — автопилот «Идея дня» в боте (ТЗ docs/TZ_autopilot_idea_dnya.md, «Что получает Максим»).

  tick(bot, now)                — карточка дня (флаг autopilot_push) после config/autopilot.yaml card.card_after_utc;
                                  через 24 часа без ответа — запись «нет ответа» в журнал решений;
  capture_reply(bot, chat, text, msg) — ответ на карточку: «согласен» / «против» / «пропускаю» + свободный текст
                                  → journal решений владельца со ссылкой на ставку. Ни один ответ ничего не блокирует.
Порядок «печать → карточка» гарантирует автопилот: карточка-файл появляется только ПОСЛЕ печати ставки.
"""
import datetime as _dt
import json
import pathlib

import yaml

import bot_state as S

ROOT = pathlib.Path(__file__).resolve().parents[1]
OUT = ROOT / "reports" / "autopilot"
CFG = ROOT / "config" / "autopilot.yaml"
VERDICTS = {"согласен": "согласен", "согласна": "согласен", "за": "согласен", "против": "против",
            "пропускаю": "пропускаю", "пропуск": "пропускаю", "пропущу": "пропускаю"}


def _cfg():
    try:
        return yaml.safe_load(CFG.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError):
        return {}


def _hhmm(s, default=(7, 30)):
    try:
        h, m = str(s).split(":")
        return int(h), int(m)
    except (ValueError, AttributeError):
        return default


WINDOW_END_UTC = (16, 0)        # окно доставки карточки: с card_after_utc до 16:00 UTC (никаких отправок у полуночи)


def card_due(day, now, out_dir=None, days_back=7, grace_hours=3):
    """Какую карточку слать сейчас — НЕ БОЛЬШЕ ОДНОЙ за день (ревью Codex р.3). Приоритет у сегодняшней (после
    card_after_utc); более старые неотправленные при этом уходят в архив, а не вторым сообщением. Старая карточка
    (дозавершённый после обрыва день) шлётся, только если сегодняшней нет и через grace_hours после обычного времени.
    Возвращает (день, карточка, [дни_в_архив]) или None."""
    import datetime as _d
    base = pathlib.Path(out_dir or OUT)
    hh, mm = _hhmm((_cfg().get("schedule") or {}).get("card_after_utc"))
    unsent = []
    for back in range(days_back, -1, -1):
        d = (_d.date.fromisoformat(day) - _d.timedelta(days=back)).isoformat()
        try:
            card = json.loads((base / d / "card.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if card.get("отправлено") or card.get("архив") or card.get("отправка_начата"):
            continue                                  # начатая отправка с неизвестным итогом сама не повторяется
        unsent.append((d, card))
    if not unsent:
        return None
    due_t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    win_end = now.replace(hour=WINDOW_END_UTC[0], minute=WINDOW_END_UTC[1], second=0, microsecond=0)
    if now >= win_end:
        return None                                   # вне утреннего окна доставки — ни одной карточки (ревью Codex р.8)
    if unsent[-1][0] == day:
        if now < due_t:
            return None
        return day, unsent[-1][1], [d for d, _c in unsent[:-1]]
    if now < due_t + _d.timedelta(hours=grace_hours):
        return None                                   # ждём сегодняшнюю карточку
    return unsent[-1][0], unsent[-1][1], [d for d, _c in unsent[:-1]]


def claim_slot(day, out_dir=None):
    """Захват слота доставки на UTC-дату: True — слот наш; False — уже занят другим процессом/раньше."""
    import os
    d = pathlib.Path(out_dir or OUT) / "state"
    d.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(str(d / f"delivery_{day}.claim"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w") as f:
        f.write(str(os.getpid()))
    return True


def archive_card(day, reason, out_dir=None):
    p = pathlib.Path(out_dir or OUT) / day / "card.json"
    card = json.loads(p.read_text(encoding="utf-8"))
    card["архив"] = reason
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(card, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def _update_card(day, out_dir, **fields):
    p = pathlib.Path(out_dir or OUT) / day / "card.json"
    card = json.loads(p.read_text(encoding="utf-8"))
    for k, v in fields.items():
        if v is None:
            card.pop(k, None)
        else:
            card[k] = v
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(card, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def mark_sent(day, mid, now, out_dir=None):
    _update_card(day, out_dir, отправлено=now.isoformat(timespec="seconds"), message_id=mid)


def tick(bot, now=None, pres=None, out_dir=None):
    now = now or S.now_utc()
    pres = pres if pres is not None else __import__("bot_reports").load_presentation()
    if not pres.get("autopilot_push"):
        return None
    day = now.date().isoformat()
    sent = None
    if bot.state.get("autopilot_sent_on") == day:     # одна карточка в день
        no_answer(bot, now)
        return None
    due = card_due(day, now, out_dir)
    card = due[1] if due else None
    if card and card.get("текст"):
        card_day = due[0]
        text = card["текст"]
        try:
            import sys as _sys
            _sys.path.insert(0, str(ROOT))
            from orchestrator import autopilot as _AP
            problems = _AP.lint_card(text, int((_cfg().get("card") or {}).get("max_len", 1800)))
        except Exception as e:                                # noqa: BLE001 — без линтера не шлём непроверенное
            problems = [f"линтер недоступен: {type(e).__name__}"]
        if problems:
            # постоянный проверенный текст, без диагностики (она сама может нарушать линтер — ревью Codex р.5)
            text = (f"Идея дня за {card_day}: карточку не отправляю — текст не прошёл проверку. Запись в журнале сделана.\n"
                    "Исследовательский инструмент, не инвестиционная рекомендация.")
        # слот дня — АТОМАРНО по UTC-дате доставки (создание файла с O_EXCL): из двух экземпляров бота шлёт один
        # (ревью Codex р.6); плюс «отправка начата» на карточке — при обрыве карточка сама не уйдёт второй раз
        real = S.now_utc()
        if real.date().isoformat() > day:
            return None                               # сутки сменились за время тика — решит следующий тик (ревью Codex р.7)
        if not claim_slot(day, out_dir):
            return None
        bot.state["autopilot_sent_on"] = day
        bot.save()
        _update_card(card_day, out_dir, отправка_начата=now.isoformat(timespec="seconds"))
        mid = bot._send_card(text, None)
        if mid is None:
            # итог неизвестен (тайм-аут Telegram мог скрыть принятую отправку): слот и отметку НЕ снимаем — лучше
            # пропуск, чем дубль (ревью Codex р.5); повтор — только вручную
            _update_card(card_day, out_dir, итог_отправки="неизвестен")
            bot._log_delivery("идея дня (автопилот): итог отправки неизвестен", ref=f"autopilot/{card_day}",
                              text=text, mid=None, buttons=False, lint_ok=not problems)
            return None
        mark_sent(card_day, mid, now, out_dir)
        for old in due[2]:                                     # архив старых — только после подтверждённой доставки
            archive_card(old, f"не отправлена: в тот же день доставки ушла карточка за {card_day}", out_dir)
        day = card_day
        # окно ответа — СВОЁ у каждой карточки (ревью Codex 08.12: новая карточка затирала окно предыдущей)
        wins = _windows(bot)
        wins.append({"day": day, "bet_id": card.get("ставка"), "mid": mid, "sent_at": now.isoformat(timespec="seconds"),
                     "replied": False, "status": card.get("статус")})
        bot.state["autopilot_cards"] = wins[-10:]
        bot._log_delivery({"ставка": "идея дня (автопилот)", "без ставки": "идея дня (автопилот): без ставки",
                           "сбой": "идея дня (автопилот): сбой"}.get(card.get("статус"), "идея дня (автопилот)"),
                          ref=f"autopilot/{day}", text=text, mid=mid, buttons=False,
                          lint_ok=not problems)
        bot.save()
        sent = mid
    no_answer(bot, now)
    return sent


def _windows(bot):
    wins = bot.state.get("autopilot_cards")
    if wins is None:
        old = bot.state.pop("autopilot_card", None)               # совместимость со старым форматом состояния
        wins = [old] if old else []
        bot.state["autopilot_cards"] = wins
    return wins


def _window_hours():
    return float((_cfg().get("card") or {}).get("reply_window_hours", 24))


def no_answer(bot, now, path=None):
    """Каждое истёкшее окно (24 ч) без ответа — своя запись «нет ответа» со ссылкой на СВОЮ ставку."""
    done = 0
    for c in _windows(bot):
        if not c or c.get("replied") or not c.get("bet_id"):
            continue
        sent = S.parse_iso(c.get("sent_at"))
        if sent is None or (now - sent).total_seconds() < _window_hours() * 3600:
            continue
        S.append_autopilot_reply(bet_id=c["bet_id"], verdict="нет ответа", text=None, chat_id=bot.chat_id,
                                 card_sent_at=c.get("sent_at"), now=now, path=path)
        c["replied"] = True
        done += 1
    if done:
        bot.save()
    return bool(done)


def parse_reply(text):
    t = (text or "").strip()
    first = t.split()[0].lower().strip(".,!:;—-") if t else ""
    v = VERDICTS.get(first)
    rest = t[len(t.split()[0]):].strip(" .,!:;—-") if v and t.split() else t
    return v, (rest or None)


def capture_reply(bot, chat, text, msg, now=None, path=None):
    """Ответ на карточку автопилота → журнал решений. Сначала — явная цитата конкретной карточки (по её message_id);
    иначе сообщение со словом «согласен/против/пропускаю» относится к ПОСЛЕДНЕЙ открытой карточке в окне 24 ч.
    Иначе False (обычный разговор)."""
    now = now or S.now_utc()
    wins = [c for c in _windows(bot) if c and c.get("bet_id")]
    if not wins:
        return False

    def _open(c):
        sent = S.parse_iso(c.get("sent_at"))
        return sent is not None and (now - sent).total_seconds() <= _window_hours() * 3600 and not c.get("replied")
    quoted = ((msg or {}).get("reply_to_message") or {}).get("message_id")
    verdict, rest = parse_reply(text)
    target = None
    if quoted is not None:
        target = next((c for c in wins if c.get("mid") == quoted), None)
        if target is not None and not _open(target):
            # цитата ИСТЁКШЕЙ карточки на другую ставку не переносится (ревью Codex р.2)
            bot.tg.send_message(chat, "Окно ответа на эту карточку уже закрыто (24 часа) — ответ в сверку не записан.")
            return True
    if target is None and verdict is not None and quoted is None:
        target = next((c for c in reversed(wins) if _open(c)), None)
    if target is None:
        return False
    S.append_autopilot_reply(bet_id=target["bet_id"], verdict=verdict or "комментарий",
                             text=rest if verdict else text, chat_id=bot.chat_id,
                             card_sent_at=target.get("sent_at"), now=now, path=path)
    if verdict:
        target["replied"] = True
    bot.save()
    bot.tg.send_message(chat, f"Записал: {verdict or 'комментарий'}. Это пойдёт в сверку «система против тебя»; "
                              "на запись ставки ответ не влияет.")
    return True
