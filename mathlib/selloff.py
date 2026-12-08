# -*- coding: utf-8 -*-
"""mathlib/selloff.py — «Режим распродажи»: индикаторы падения/паники и состояние рынка.

ТЗ: spec/TZ_selloff_mode.md (этап 2). Инвариант 6: только детерминированный код, без LLM.
П16 соблюдён: здесь нет прогнозов LLM; калибровка этих индикаторов на истории — честная зона §23.1.

ЗАЧЕМ. Каждый день ответить на два вопроса: «началось ли серьёзное падение» (ПРЕДУПРЕЖДЕНИЕ) и
«наступила ли паника» (ПАНИКА), и показать, какие бумаги списка подешевели до уровня интереса.

ЗАГЛЯДЫВАНИЕ В БУДУЩЕЕ ЗАПРЕЩЕНО. Каждое значение на дату t зависит только от данных с датой ≤ t
(ряды FRED — строго < t: они публикуются на следующий день). Процентильные пороги — расширяющееся
окно по значениям СТРОГО ДО t. Свойство проверяется тестом «обрезка ряда не меняет прошлое».

ПОРОГИ ниже — ГИПОТЕЗЫ ТЗ для проверки на истории (этап 3), не истина. После утверждения
владельцем (этап 4) они переезжают в config/thresholds.yaml и замораживаются.

Единицы: просадка и доля — доли (0.10 = 10%); VIX — пункты; спреды и доходность — проценты
FRED (5.0 = 500 б.п.); изменение HYG/IEF — доля за 20 торговых дней.
"""
from bisect import bisect_left, insort
import math

import numpy as np

# ---------------------------------------------------------------- гипотезы порогов (ТЗ 08.12)
# direction: "high" — плохо, когда значение высокое; "low" — плохо, когда низкое.
# fixed_*: фиксированный порог (None — не используется); pct_*: квантиль расширяющегося окна.
INDICATORS = {
    "drawdown": {"name": "Просадка SPY от максимума за 252 дня", "direction": "high",
                 "fixed_warn": 0.10, "fixed_panic": 0.20, "pct_warn": 0.95, "pct_panic": 0.99},
    "vix": {"name": "VIX — индекс страха", "direction": "high",
            "fixed_warn": 30.0, "fixed_panic": 40.0, "pct_warn": 0.95, "pct_panic": 0.99},
    "credit": {"name": "Спред рискованных облигаций (HY OAS), %", "direction": "high",
               "fixed_warn": 5.0, "fixed_panic": 8.0, "pct_warn": 0.95, "pct_panic": 0.99},
    "breadth": {"name": "Доля акций S&P 500 выше 200-дневной средней", "direction": "low",
                "fixed_warn": 0.40, "fixed_panic": 0.20, "pct_warn": 0.05, "pct_panic": 0.01},
    "rates": {"name": "Доходность 10-летних гособлигаций США, %", "direction": "high",
              "fixed_warn": 5.25, "fixed_panic": None, "pct_warn": 0.95, "pct_panic": None},
    # у №6 фиксированного уровня нет — сам порог ТЗ задан процентилем (5-й / 1-й)
    "hyg_ief": {"name": "HYG к IEF, изменение за 20 дней", "direction": "low",
                "fixed_warn": None, "fixed_panic": None, "pct_warn": 0.05, "pct_panic": 0.01,
                "fixed_is_pct": True},
}
K_WARN = 2      # «два из» — гипотеза
K_PANIC = 3     # «три из» — гипотеза
MIN_PCT_OBS = 504   # процентиль считаем, когда за плечами ≥ 2 лет наблюдений; раньше — None (П8)

CALM, WARN, PANIC, UNMEASURED = "СПОКОЙНО", "ПРЕДУПРЕЖДЕНИЕ", "ПАНИКА", "НЕ ИЗМЕРЕНО"


# ---------------------------------------------------------------- выравнивание по календарю
def align(calendar, series, *, strict_before=False, max_gap_days=7):
    """Ряд {дата: значение} → список по датам календаря: последнее значение с датой ≤ t
    (strict_before=True — строго < t, для рядов, публикуемых на следующий день).
    Значение старше max_gap_days календарных дней не протягиваем — None (П8)."""
    import datetime as _dt
    ds = sorted(series)
    out = []
    for t in calendar:
        i = bisect_left(ds, t) if strict_before else bisect_left(ds, t + "~")
        if i == 0:
            out.append(None)
            continue
        d = ds[i - 1]
        gap = (_dt.date.fromisoformat(t) - _dt.date.fromisoformat(d)).days
        out.append(series[d] if gap <= max_gap_days else None)
    return out


# ---------------------------------------------------------------- индикаторы
def drawdown(closes, window=252):
    """1 − цена / максимум за последние `window` торговых дней (включая сегодня). None до
    накопления полного окна или при пропуске цены."""
    out = []
    for i, c in enumerate(closes):
        if c is None or i + 1 < window:
            out.append(None)
            continue
        w = [x for x in closes[i + 1 - window:i + 1] if x is not None]
        out.append(1.0 - c / max(w) if w else None)
    return out


def change(values, n=20):
    """Относительное изменение за n позиций календаря: v[t]/v[t−n] − 1."""
    out = []
    for i, v in enumerate(values):
        p = values[i - n] if i >= n else None
        out.append(v / p - 1.0 if v is not None and p not in (None, 0) else None)
    return out


def ratio(a, b):
    return [x / y if x is not None and y not in (None, 0) else None for x, y in zip(a, b)]


def above_sma(closes, n=200, min_obs=190):
    """Для каждой позиции: цена выше своей n-дневной средней? None, если в окне < min_obs цен."""
    v = np.array([np.nan if c is None else c for c in closes], dtype=float)
    ok = ~np.isnan(v)
    cs = np.concatenate([[0.0], np.cumsum(np.where(ok, v, 0.0))])
    cn = np.concatenate([[0], np.cumsum(ok)])
    out = []
    for i in range(len(v)):
        lo = max(0, i + 1 - n)
        k = cn[i + 1] - cn[lo]
        if not ok[i] or i + 1 < n or k < min_obs:
            out.append(None)
        else:
            out.append(bool(v[i] > (cs[i + 1] - cs[lo]) / k))
    return out


def breadth(calendar, above_by_symbol, membership):
    """Доля членов индекса на дату, у которых цена выше 200-дневной средней.
    above_by_symbol: {символ: [True/False/None по календарю]};
    membership: {символ: [(начало|None, конец|None), …]} — член, если начало ≤ t ≤ конец.
    Возвращает (доли, измерено, членов): доля — среди членов с посчитанной средней; покрытие
    = измерено / членов показывается отдельно (до ~2011 состав EODHD неполный — ошибка выжившего)."""
    cal = np.array(calendar)
    L = len(cal)
    m_tot = np.zeros(L, dtype=int)
    n_tot = np.zeros(L, dtype=int)
    a_tot = np.zeros(L, dtype=int)
    for s, periods in membership.items():
        mask = np.zeros(L, dtype=bool)
        for st, en in periods:
            mask |= (cal >= (st or "0000")) & (cal <= (en or "9999"))
        if not mask.any():
            continue
        m_tot += mask
        row = above_by_symbol.get(s)
        if not row:
            continue
        known = np.array([x is not None for x in row]) & mask
        up = np.array([bool(x) for x in row]) & known
        n_tot += known
        a_tot += up
    shares = [float(a) / n if n else None for a, n in zip(a_tot, n_tot)]
    return shares, [int(x) for x in n_tot], [int(x) for x in m_tot]


# ---------------------------------------------------------------- пороги
def _quantile(sorted_vals, q):
    """Квантиль с линейной интерполяцией (как numpy по умолчанию) по отсортированному списку."""
    n = len(sorted_vals)
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, n - 1)
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


def expanding_quantile(values, q, min_obs=MIN_PCT_OBS):
    """Порог на дату t = квантиль q всех значений СТРОГО ДО t (без заглядывания вперёд).
    None, пока наблюдений меньше min_obs, или если q is None."""
    out, hist = [], []
    for v in values:
        out.append(_quantile(hist, q) if q is not None and len(hist) >= min_obs else None)
        if v is not None:
            insort(hist, v)
    return out


def breach(value, threshold, direction):
    """Сработал ли порог: None — нечего сравнивать (нет значения или порога)."""
    if value is None or threshold is None:
        return None
    return value >= threshold if direction == "high" else value <= threshold


def flags(values, spec, variant):
    """По индикатору: [(предупреждение, паника)] по календарю. variant: "fixed" | "pct"."""
    d = spec["direction"]
    if variant == "pct" or spec.get("fixed_is_pct"):
        tw = expanding_quantile(values, spec["pct_warn"])
        tp = expanding_quantile(values, spec["pct_panic"])
    else:
        tw = [spec["fixed_warn"]] * len(values)
        tp = [spec["fixed_panic"]] * len(values)
    return [(breach(v, w, d), breach(v, p, d)) for v, w, p in zip(values, tw, tp)], tw, tp


def state(day_flags, k_warn=K_WARN, k_panic=K_PANIC):
    """day_flags: {индикатор: (предупреждение, паника)} на один день.
    ПАНИКА — паник ≥ k_panic; ПРЕДУПРЕЖДЕНИЕ — предупреждений ≥ k_warn; иначе СПОКОЙНО.
    Индикатор без значения (None) не считается ни «за», ни «против»; если измерено меньше
    индикаторов, чем нужно для «двух из» — НЕ ИЗМЕРЕНО (П8: тишина данных ≠ спокойствие)."""
    w = sum(1 for a, _ in day_flags.values() if a)
    p = sum(1 for _, b in day_flags.values() if b)
    measured = sum(1 for a, _ in day_flags.values() if a is not None)
    if p >= k_panic:
        s = PANIC
    elif w >= k_warn:
        s = WARN
    elif measured < k_warn:
        s = UNMEASURED
    else:
        s = CALM
    return {"состояние": s, "предупреждений": w, "паник": p, "измерено": measured}


# ---------------------------------------------------------------- список покупок
def interest_zone(closes, level, window=252):
    """Бумага списка: просадка от годового максимума и расстояние до уровня интереса.
    level — доля (0.20 фонд / 0.30 акция по умолчанию ТЗ). в_зоне — просадка ≥ уровня."""
    dd = drawdown(closes, window)[-1] if closes else None
    if dd is None:
        return {"просадка": None, "уровень": level, "до_уровня": None, "в_зоне": None}
    return {"просадка": dd, "уровень": level, "до_уровня": max(0.0, level - dd), "в_зоне": dd >= level}


def debt_facts(net_debt, ebitda_ttm, fcf_ttm):
    """Чистый долг / EBITDA и знак свободного денежного потока. Нет данных → None (П8).
    EBITDA ≤ 0 — отношение не имеет смысла: None с пометкой."""
    if net_debt is None or ebitda_ttm is None:
        nd = None
        note = "нет данных"
    elif ebitda_ttm <= 0:
        nd, note = None, "EBITDA не положительная — отношение не считается"
    else:
        nd, note = net_debt / ebitda_ttm, None
    sign = None if fcf_ttm is None else ("плюс" if fcf_ttm > 0 else "минус" if fcf_ttm < 0 else "ноль")
    return {"долг_к_ebitda": nd, "свободный_поток": sign, "пометка": note}
