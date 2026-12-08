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


def card_due(day, now, out_dir=None):
    """Готовая и ещё не отправленная карточка дня или None."""
    p = pathlib.Path(out_dir or OUT) / day / "card.json"
    try:
        card = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if card.get("отправлено"):
        return None
    hh, mm = _hhmm((_cfg().get("schedule") or {}).get("card_after_utc"))
    if (now.hour, now.minute) < (hh, mm):
        return None
    return card


def mark_sent(day, mid, now, out_dir=None):
    p = pathlib.Path(out_dir or OUT) / day / "card.json"
    card = json.loads(p.read_text(encoding="utf-8"))
    card["отправлено"] = now.isoformat(timespec="seconds")
    card["message_id"] = mid
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(card, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def tick(bot, now=None, pres=None, out_dir=None):
    now = now or S.now_utc()
    pres = pres if pres is not None else __import__("bot_reports").load_presentation()
    if not pres.get("autopilot_push"):
        return None
    day = now.date().isoformat()
    sent = None
    card = card_due(day, now, out_dir)
    if card and card.get("текст"):
        mid = bot._send_card(card["текст"], None)
        if mid is None:
            return None                                       # не дошло — повтор в следующий тик
        mark_sent(day, mid, now, out_dir)
        bot.state["autopilot_card"] = {"day": day, "bet_id": card.get("ставка"), "mid": mid,
                                       "sent_at": now.isoformat(timespec="seconds"), "replied": False,
                                       "status": card.get("статус")}
        bot._log_delivery({"ставка": "идея дня (автопилот)", "без ставки": "идея дня (автопилот): без ставки",
                           "сбой": "идея дня (автопилот): сбой"}.get(card.get("статус"), "идея дня (автопилот)"),
                          ref=f"autopilot/{day}", text=card["текст"], mid=mid, buttons=False,
                          lint_ok=not card.get("линт"))
        bot.save()
        sent = mid
    no_answer(bot, now)
    return sent


def no_answer(bot, now, path=None):
    """Через окно ответа (24 ч) без ответа — запись «нет ответа» (ТЗ: «Нет ответа — запись „нет ответа“»)."""
    c = bot.state.get("autopilot_card") or {}
    if not c or c.get("replied") or not c.get("bet_id"):
        return False
    win = float((_cfg().get("card") or {}).get("reply_window_hours", 24))
    sent = S.parse_iso(c.get("sent_at"))
    if sent is None or (now - sent).total_seconds() < win * 3600:
        return False
    S.append_autopilot_reply(bet_id=c["bet_id"], verdict="нет ответа", text=None, chat_id=bot.chat_id,
                             card_sent_at=c.get("sent_at"), now=now, path=path)
    c["replied"] = True
    bot.save()
    return True


def parse_reply(text):
    t = (text or "").strip()
    first = t.split()[0].lower().strip(".,!:;—-") if t else ""
    v = VERDICTS.get(first)
    rest = t[len(t.split()[0]):].strip(" .,!:;—-") if v and t.split() else t
    return v, (rest or None)


def capture_reply(bot, chat, text, msg, now=None, path=None):
    """Ответ на карточку автопилота → журнал решений. Ловим: ответ-цитату на саму карточку ИЛИ сообщение,
    начинающееся со слова «согласен/против/пропускаю», в окне 24 ч. Иначе False (обычный разговор)."""
    c = bot.state.get("autopilot_card") or {}
    if not c or not c.get("bet_id") or c.get("replied"):
        return False
    now = now or S.now_utc()
    sent = S.parse_iso(c.get("sent_at"))
    win = float((_cfg().get("card") or {}).get("reply_window_hours", 24))
    if sent is None or (now - sent).total_seconds() > win * 3600:
        return False
    is_reply = ((msg or {}).get("reply_to_message") or {}).get("message_id") == c.get("mid")
    verdict, rest = parse_reply(text)
    if not is_reply and verdict is None:
        return False
    S.append_autopilot_reply(bet_id=c["bet_id"], verdict=verdict or "комментарий", text=rest if verdict else text,
                             chat_id=bot.chat_id, card_sent_at=c.get("sent_at"), now=now, path=path)
    if verdict:
        c["replied"] = True
    bot.save()
    bot.tg.send_message(chat, f"Записал: {verdict or 'комментарий'}. Это пойдёт в сверку «система против тебя»; "
                              "на запись ставки ответ не влияет.")
    return True
