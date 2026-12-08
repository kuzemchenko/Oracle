#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ops/autopilot_board.py — табло точности автопилота «Идея дня» (ТЗ docs/TZ_autopilot_idea_dnya.md).

Раз в неделю (пятница) — одним сообщением; в последнюю пятницу месяца — подробный отчёт. Все числа — код
(mathlib/autopilot). До 30 закрытых ставок — пометка «мало данных, выводы делать рано» (§10, N ≥ 30).
Семь пунктов ТЗ: ставки; бенчмарк 60% SPY + 40% DBC; по оценкам; выбранные против теней; калибровка (Brier);
система против Максима; стоимость идеи и её связь с результатом.

    python3 ops/autopilot_board.py weekly [--notify] [--monthly]
"""
import argparse
import datetime as _dt
import json
import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))
from mathlib import autopilot as A        # noqa: E402
import autopilot_journal as J             # noqa: E402

NOTICES = ROOT / "journal" / "notices.jsonl"
DECISIONS = ROOT / "journal" / "decisions_user.jsonl"
FRAME = "Исследовательский инструмент, не инвестиционная рекомендация."


def _cfg():
    return yaml.safe_load((ROOT / "config" / "autopilot.yaml").read_text(encoding="utf-8"))


def replies(path=None):
    out = {}
    p = pathlib.Path(path or DECISIONS)
    if p.exists():
        for ln in p.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if r.get("type") == "autopilot_reply" and r.get("verdict") in ("согласен", "против", "пропускаю", "нет ответа"):
                out.setdefault(r["bet_id"], r["verdict"])          # первый явный ответ
    return out


def compute(journal=None, decisions=None, prices=None, cfg=None):
    cfg = cfg or _cfg()
    bets, days = J.state(journal)
    closed = [b for b in bets.values() if b["исход"] is not None]
    main = [b for b in closed if not b["ставка"].get("shadow")]
    shadows = [b for b in closed if b["ставка"].get("shadow")]
    size = float(cfg["card"]["size_usd"])
    res = lambda bs: [{"результат": b["исход"]["результат"]} for b in bs]   # noqa: E731
    board = {"записано": sum(1 for b in bets.values() if not b["ставка"].get("shadow")),
             "закрыто": len(main), "дней": len(days),
             "дней_без_ставки": sum(1 for d in days.values() if d["статус"] == "без ставки"),
             "сбоев": sum(1 for d in days.values() if d["статус"] == "сбой"),
             "ставки": A.summarize(res(main), size), "тени": A.summarize(res(shadows), size)}
    # 2. бенчмарк за те же периоды владения
    if prices is None:
        prices = {}
        for sym in cfg["scoreboard"]["benchmark"]:
            # бенчмарк — полный доход (с дивидендами): скорректированная цена, если есть
            # только скорректированная шкала: сырую цену в неё не подставляем (нет — «нет данных» для периода)
            prices[sym] = {r[0]: r[2] for r in J.closes(sym, "2026-01-01") if len(r) > 2 and r[2]}
    bm = [A.benchmark_return(prices, cfg["scoreboard"]["benchmark"], b["вход"]["дата_входа"], b["исход"]["дата_выхода"])
          for b in main if b["вход"]]
    bm = [x for x in bm if x is not None]
    board["бенчмарк_средний"] = round(sum(bm) / len(bm), 6) if bm else None
    board["бенчмарк_сопоставимых"] = len(bm)
    # 3. по оценкам
    board["по_словам"] = {w: A.summarize(res([b for b in main if b["ставка"].get("слово") == w]), size)
                          for w in ("сильная", "рабочая", "слабая")}
    # 5. калибровка: заявленный шанс против «цель раньше выхода и до срока»
    board["brier"] = A.brier([(b["ставка"]["p"], 1 if b["исход"]["исход"] == "цель" else 0) for b in main])
    board["brier_кода"] = A.brier([(b["ставка"].get("p_кода"), 1 if b["исход"]["исход"] == "цель" else 0) for b in main])
    # 6. система против Максима
    rp = replies(decisions)
    board["максим"] = {v: A.summarize(res([b for b in main if rp.get(b["ставка"]["id"], "нет ответа") == v]), size)
                       for v in ("согласен", "против", "пропускаю", "нет ответа")}
    # 7. стоимость идеи и связь с результатом
    spent = [b["ставка"].get("потрачено_usd") for b in main]
    board["стоимость_идеи_средняя"] = round(sum(x or 0 for x in spent) / len(spent), 4) if spent else None
    board["связь_траты_результат"] = A.correlation(spent, [b["исход"]["результат"] for b in main])
    board["мало_данных"] = len(main) < int(cfg["scoreboard"]["min_closed_for_conclusions"])
    return board


def _p(x):
    return "—" if x is None else f"{x * 100:+.1f}%".replace("-", "−")


def text(board, monthly=False):
    s, t = board["ставки"], board["тени"]
    lines = [f"Табло автопилота «Идея дня»{' — месячный отчёт' if monthly else ''}."]
    if board["мало_данных"]:
        lines.append(f"Мало данных, выводы делать рано: закрыто {board['закрыто']} ставок из нужных 30.")
    share = "—" if s["доля_выигрышных"] is None else f"{s['доля_выигрышных'] * 100:.0f}%"
    lines.append(f"Ставки: записано {board['записано']}, закрыто {s['закрыто']}, выигрышных {share}, "
                 f"в среднем {_p(s['средний_результат'])} на ставку после издержек, всего ${s['сумма_usd']:+.0f} при $500 на идею.")
    lines.append(f"Рынок (60% SPY + 40% DBC) за те же сроки: в среднем {_p(board['бенчмарк_средний'])} "
                 f"(сопоставимых ставок: {board['бенчмарк_сопоставимых']} из {s['закрыто']}).")
    pw = board["по_словам"]
    lines.append("По оценкам: " + "; ".join(f"{w} — {pw[w]['закрыто']} шт., {_p(pw[w]['средний_результат'])}"
                                            for w in ("сильная", "рабочая", "слабая")) + ".")
    lines.append(f"Выбранные против отвергнутых (тени): {_p(s['средний_результат'])} против {_p(t['средний_результат'])}"
                 f" ({t['закрыто']} теней закрыто).")
    lines.append(f"Точность шанса (Brier, меньше — лучше; монетка — 0,25): "
                 f"{'—' if board['brier'] is None else str(board['brier']).replace('.', ',')}.")
    m = board["максим"]
    lines.append("Ты и система: " + "; ".join(f"{v} — {m[v]['закрыто']} шт., {_p(m[v]['средний_результат'])}"
                                            for v in ("согласен", "против", "нет ответа")) + ".")
    if board["стоимость_идеи_средняя"] is not None:
        lines.append(f"Стоимость идеи дня в среднем ${board['стоимость_идеи_средняя']:.2f}.")
    if monthly:
        lines.append(f"Дней: {board['дней']}, без ставки {board['дней_без_ставки']}, сбоев {board['сбоев']}. "
                     f"Связь потраченного на идею с результатом: "
                     f"{'мало данных' if board['связь_траты_результат'] is None else str(board['связь_траты_результат']).replace('.', ',')}.")
    lines.append(FRAME)
    return "\n".join(lines)


def is_last_friday(d):
    return d.isoweekday() == 5 and (d + _dt.timedelta(days=7)).month != d.month


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["weekly"])
    ap.add_argument("--notify", action="store_true")
    ap.add_argument("--monthly", action="store_true")
    a = ap.parse_args(argv)
    monthly = a.monthly or is_last_friday(_dt.date.today())
    t = text(compute(), monthly=monthly)
    if a.notify:
        with NOTICES.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"), "text": t,
                                 "source": "табло автопилота"}, ensure_ascii=False) + "\n")
    print(t)
    return 0


if __name__ == "__main__":
    sys.exit(main())
