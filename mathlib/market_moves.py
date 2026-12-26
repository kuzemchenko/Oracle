# -*- coding: utf-8 -*-
"""mathlib/market_moves.py — «резкое движение» цены против собственной истории бумаги (Q-меню-рынок). Инв#6.

Зачем: меню событий 22.11 предложило «атаку на судно в Балтике», а падение широкого рынка США на 9% за неделю
не увидело — оно смотрело только новости. Здесь чистый расчёт по ряду цен закрытия, без моделей и без сети:

  • ход за 1 и за 5 торговых дней (последняя цена против цены 1 и 5 торговых дней назад);
  • «обычное колебание» бумаги — типичный размер такого же хода за последний год (252 торговых дня ДО
    измеряемого окна, чтобы сегодняшний обвал не раздувал собственную норму): корень из среднего квадрата
    дневных (или пятидневных, внахлёст) ходов;
  • кратность = ход / обычное колебание: «упала за день в 4 раза сильнее, чем обычно колеблется за день».

«Резкое движение» (порог понятный и один на всех): ход за день ИЛИ за 5 дней не меньше 3 обычных колебаний
и не меньше 2% по величине (второе условие отсекает «тихие» бумаги вроде фонда краткосрочных облигаций, где
3 обычных колебания — это десятые доли процента).

Разрыв ряда (дневной ход больше «разрыв», по умолчанию 45%) — почти всегда дробление акций без поправки
прежних цен в базе, а не рынок: в истории такой день в норму не идёт, а если он попал в измеряемое окно —
ход не измерен (None), а не ложное «−70% за день».

Дыра в датах (ревью 22.11): ход считается по соседним строкам ряда, поэтому если у ряда есть даты и между концами
измеряемого окна прошло больше календарных дней, чем бывает у стольких торговых дней (выходные и праздники
учтены: до 6 дней на «день», до 11 на «5 дней»), — в базе пропущены торги, «ход за день» был бы ходом за недели →
не измерен (None). Ряд без дат этой проверки не проходит (нечем проверять).

Мало истории → None (честное «нет данных», П8). Это измерение «что случилось», а не прогноз.
"""
import datetime
import math

DEFAULTS = {"дней_истории": 252, "мин_наблюдений": 120, "порог_кратности": 3.0, "мин_ход": 0.02, "разрыв": 0.45}
WINDOWS = (("день", 1), ("неделя", 5))


def _params(rules=None):
    return dict(DEFAULTS, **{k: v for k, v in (rules or {}).items() if k in DEFAULTS and v is not None})


def _series(closes):
    """[(дата, цена)] или [цена] по возрастанию даты → ([даты | None], [цены]); пустые и неположительные цены —
    пропуск (в базе встречаются нули у новых бумаг)."""
    dates, vals = [], []
    for row in closes or []:
        d, c = (row[0], row[1]) if isinstance(row, (tuple, list)) else (None, row)
        try:
            c = float(c)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(c) or c <= 0:
            continue
        dates.append(d)
        vals.append(c)
    return dates, vals


def daily_returns(vals, gap=None):
    """Дневные ходы (доля) по ряду цен; ход по величине не меньше gap — разрыв ряда → None на этом месте."""
    out = []
    for i in range(1, len(vals)):
        r = vals[i] / vals[i - 1] - 1
        out.append(None if (gap is not None and abs(r) >= gap) else r)
    return out


def window_returns(rets, days):
    """Ходы за `days` дней внахлёст: для каждого места — произведение (1+ход) по окну; в окне есть разрыв → None."""
    out = []
    for i in range(days - 1, len(rets)):
        w = rets[i - days + 1:i + 1]
        if any(x is None for x in w):
            out.append(None)
            continue
        p = 1.0
        for x in w:
            p *= 1 + x
        out.append(p - 1)
    return out


def typical_move(rets, days, lookback=None, min_obs=None):
    """Обычное колебание за `days` дней: корень из среднего квадрата ходов за `days` дней по последним `lookback`
    дневным ходам ряда `rets` (сам ряд — уже БЕЗ измеряемого окна). → (величина, число наблюдений) или None."""
    p = _params()
    lookback = int(lookback or p["дней_истории"])
    min_obs = int(min_obs or p["мин_наблюдений"])
    obs = [x for x in window_returns(rets[-lookback:], days) if x is not None]
    if len(obs) < min_obs:
        return None
    rms = math.sqrt(sum(x * x for x in obs) / len(obs))
    return (rms, len(obs)) if rms > 0 else None


def max_calendar_span(days):
    """Сколько календарных дней самое большее занимают `days` торговых: 5 торговых — это 7 календарных, плюс запас
    4 дня на праздники (два праздника в окне на стыке декабря и января)."""
    return math.ceil(days * 7 / 5) + 4


def window_has_hole(dates, days):
    """Между концами окна в `days` последних строк прошло больше max_calendar_span — в ряду пропущены торги.
    Дат нет или они не читаются → False (нечем проверять)."""
    if len(dates) < days + 1:
        return False
    try:
        d0 = datetime.date.fromisoformat(str(dates[-1 - days])[:10])
        d1 = datetime.date.fromisoformat(str(dates[-1])[:10])
    except (TypeError, ValueError):
        return False
    return (d1 - d0).days > max_calendar_span(days)


def measure(closes, days=1, rules=None):
    """Ход за `days` торговых дней и его необычность. → {ход, обычное, кратность, наблюдений, дата} или None
    (мало истории, разрыв ряда или дыра в датах в измеряемом окне, нулевая норма). Кратность со знаком хода."""
    p = _params(rules)
    dates, vals = _series(closes)
    if len(vals) < days + 2 or window_has_hole(dates, days):
        return None
    rets = daily_returns(vals, p["разрыв"])
    cur = rets[-days:]
    if any(x is None for x in cur):
        return None
    typ = typical_move(rets[:-days], days, p["дней_истории"], p["мин_наблюдений"])
    if typ is None:
        return None
    move = vals[-1] / vals[-1 - days] - 1
    return {"ход": round(move, 4), "обычное": round(typ[0], 4), "кратность": round(move / typ[0], 2),
            "наблюдений": typ[1], "дата": None if dates[-1] is None else str(dates[-1])}


def is_sharp(m, rules=None):
    """Мера measure → True, если ход не меньше порога кратности И не меньше минимального хода; None → False."""
    if not m:
        return False
    p = _params(rules)
    return abs(m["кратность"]) >= p["порог_кратности"] and abs(m["ход"]) >= p["мин_ход"]


def window_has_gap(closes, days=5, rules=None):
    """В последних `days` дневных ходах есть разрыв ряда (подозрение на дробление акций без поправки цен)."""
    p = _params(rules)
    _, vals = _series(closes)
    return any(x is None for x in daily_returns(vals, p["разрыв"])[-days:])


def summary(closes, rules=None):
    """Сводка по бумаге: меры за день и за 5 дней и признак «резкое движение».
    → {день, неделя, резкое, окно, сила, вниз, дата} или None, если не измерен ни один срок.
    «окно» — срок, на котором движение сильнее по кратности (среди резких, если они есть); «сила» — его кратность
    по величине; «вниз» — знак хода на этом сроке."""
    ms = {name: measure(closes, days, rules) for name, days in WINDOWS}
    if not any(ms.values()):
        return None
    sharp = [n for n, _ in WINDOWS if is_sharp(ms[n], rules)]
    pool = sharp or [n for n, _ in WINDOWS if ms[n]]
    lead = max(pool, key=lambda n: abs(ms[n]["кратность"]))
    return {"день": ms["день"], "неделя": ms["неделя"], "резкое": bool(sharp), "окно": lead,
            "сила": abs(ms[lead]["кратность"]), "вниз": ms[lead]["ход"] < 0,
            "дата": (ms["день"] or ms["неделя"])["дата"]}


# ── Q-распределения-в-ценах (испытатель 22.12, машинист 25.12) ────────────────────────────────────────────────────
# Скорректированный ряд EODHD бывает сдвинут на день (UUP: выплата $0.71 с ex-date 21.12, а поправка стоит на 18.12 —
# «доллар упал на 2.6%», хотя индекс доллара −0.1%). Поэтому каждое «резкое» движение перепроверяется ПОЛНОЙ
# доходностью по сырым закрытиям с прибавлением выплат: (close_t + div_t) / close_{t-1} − 1 за каждый день окна.

def total_return(raw, divs, days, end=None, digits=4):
    """raw — [(дата, сырое закрытие)] по возрастанию; divs — {ex_date: выплата на акцию}; окно — последние `days`
    торговых дней (до `end` включительно, если задан). → доля или None (мало строк, нулевые цены)."""
    rows = [(str(d)[:10], float(c)) for d, c in (raw or []) if c is not None and float(c) > 0]
    if end:
        rows = [r for r in rows if r[0] <= str(end)[:10]]
    if len(rows) < days + 1:
        return None
    acc = 1.0
    for (d0, c0), (d1, c1) in zip(rows[-days - 1:-1], rows[-days:]):
        acc *= (c1 + float((divs or {}).get(d1, 0.0))) / c0
    return round(acc - 1, digits) if digits is not None else acc - 1


def recheck_with_distributions(sm, raw, divs, rules=None):
    """Сводка summary() → та же сводка, где ход каждого срока заменён полной доходностью (выплаты внутри окна учтены,
    обычное колебание прежнее). Если после этого движение перестало быть резким — «резкое» = False и пометка
    «выплата». raw пусто → None (проверить нечем: решает вызывающий)."""
    if not sm or not raw:
        return None
    out = dict(sm)
    end = sm.get("дата")
    had_div = False
    for name, days in WINDOWS:
        m = sm.get(name)
        if not m:
            continue
        tr = total_return(raw, divs, days, end)
        if tr is None:
            continue
        rows = [str(d)[:10] for d, _c in raw if not end or str(d)[:10] <= str(end)[:10]][-days:]
        if any(d in (divs or {}) for d in rows):
            had_div = True
        out[name] = dict(m, ход=tr, кратность=round(tr / m["обычное"], 2) if m.get("обычное") else m["кратность"])
    sharp = [n for n, _ in WINDOWS if is_sharp(out.get(n), rules)]
    pool = sharp or [n for n, _ in WINDOWS if out.get(n)]
    lead = max(pool, key=lambda n: abs(out[n]["кратность"]))
    out.update(резкое=bool(sharp), окно=lead, сила=abs(out[lead]["кратность"]), вниз=out[lead]["ход"] < 0,
               выплата_в_окне=had_div, проверено_полной_доходностью=True)
    if sm.get("резкое") and not sharp:
        out["снято"] = "движение — выплата фонда/дивиденд, а не рынок (полная доходность по сырым ценам)"
    return out
