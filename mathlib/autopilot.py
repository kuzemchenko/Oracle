# -*- coding: utf-8 -*-
"""mathlib/autopilot.py — математика автопилота «Идея дня» (ТЗ docs/TZ_autopilot_idea_dnya.md).

Инвариант 6: всё здесь — детерминированный код. Модель не ставит ни цель, ни выход, ни шанс разведки,
ни ожидание, ни оценку, ни исход. П16: расчёт по ценам ТОЛЬКО до даты печати; исход — по ценам ПОСЛЕ входа.

Термины (в процентах — доли, 0.05 = 5%):
  W — выигрыш при достижении цели; L — потеря при выходе по стопу; c — издержки круга (вход+выход);
  p — шанс «цена дойдёт до цели раньше, чем до выхода, и до срока»;
  E = p·W − (1−p)·L − c — ожидание после издержек; отношение = W / L.
"""
import datetime as _dt
import math

import numpy as np

LONG, SHORT = "лонг", "шорт"
EARLY, ONTIME, LATE, TRAP = "РАНО", "ВОВРЕМЯ", "ПОЗДНО", "ЛОВУШКА"
WIN, LOSS, EXPIRY = "цель", "выход", "срок"


# ───────────────────────────────────────────────── ставка
def daily_sigma(closes, window=60):
    """Стандартное отклонение дневных лог-доходностей за последние `window` дней. None — мало данных."""
    c = [x for x in closes if x is not None and x > 0][-(window + 1):]
    if len(c) < max(20, window // 2):
        return None
    r = np.diff(np.log(np.array(c, dtype=float)))
    s = float(np.std(r, ddof=1))
    return s if s > 0 else None


def exit_distance(sigma_d, horizon_days, k_sigma=0.5):
    """Правило выхода (config/autopilot.yaml exit_rule): L = k·σ_d·√h."""
    return float(k_sigma) * float(sigma_d) * math.sqrt(max(int(horizon_days), 1))


def first_passage(win, loss, drift_total, sigma_d, horizon_days, *, paths=4000, seed=20261208):
    """Шанс дойти до +win раньше −loss за horizon_days (по дневным закрытиям, лог-цена, сдвиг drift_total за
    весь срок). Детерминированно (фиксированное зерно). Возвращает доли исходов и средний результат по сроку."""
    h = max(int(horizon_days), 1)
    if not (win > 0 and loss > 0 and sigma_d and sigma_d > 0):
        return None
    rng = np.random.default_rng(int(seed))
    mu = float(drift_total) / h
    steps = rng.standard_normal((int(paths), h)) * float(sigma_d) + mu
    path = np.cumsum(steps, axis=1)
    up, dn = math.log(1 + win), math.log(1 - loss) if loss < 1 else -math.inf
    hit_up = path >= up
    hit_dn = path <= dn
    big = h + 1
    t_up = np.where(hit_up.any(axis=1), hit_up.argmax(axis=1), big)
    t_dn = np.where(hit_dn.any(axis=1), hit_dn.argmax(axis=1), big)
    win_m = (t_up < t_dn) & (t_up <= h)
    loss_m = (t_dn < t_up) & (t_dn <= h)
    exp_m = ~(win_m | loss_m)
    end = np.exp(path[:, -1]) - 1
    return {"p_win": float(win_m.mean()), "p_loss": float(loss_m.mean()), "p_expiry": float(exp_m.mean()),
            "expiry_mean": float(end[exp_m].mean()) if exp_m.any() else 0.0}


def expectation(p, win, loss, cost):
    """E = p·W − (1−p)·L − c (ТЗ, минимальное требование 2)."""
    return float(p) * float(win) - (1 - float(p)) * float(loss) - float(cost)


def timing_verdict(played_fraction, *, late=0.8, early=0.0, trap=False):
    """Тайминг по отыгранности ожидаемого хода (код, не мнение модели):
    ловушка (ценовой детектор манипуляции) → ЛОВУШКА; ≥ late → ПОЗДНО; < early (цена ушла против) → РАНО."""
    if trap:
        return TRAP
    if played_fraction is None:
        return None
    if played_fraction >= late:
        return LATE
    if played_fraction < early:
        return EARLY
    return ONTIME


def make_bet(*, direction, expected_move, played_fraction, reliability, closes, cost, horizon_days,
             k_sigma=0.5, vol_window=60, paths=4000, seed=20261208, shrink=True):
    """Ставка разведки кодом. expected_move — полный ожидаемый ход узла (доля, знак не важен: сторону задаёт
    direction); цель W = неотыгранный остаток; выход L — правило выхода; p — first_passage со сдвигом,
    сжатым по надёжности связи. Возвращает dict или {'брак': причина} (П8 — без выдумок)."""
    if direction not in (LONG, SHORT):
        return {"брак": "нет направления"}
    if expected_move is None:
        return {"брак": "нет ожидаемого хода (измеритель амплитуды)"}
    frac = 0.0 if played_fraction is None else max(float(played_fraction), 0.0)
    win = abs(float(expected_move)) * max(0.0, 1.0 - min(frac, 1.0))
    sd = daily_sigma(closes, vol_window)
    if sd is None:
        return {"брак": "мало истории цены для шума (σ)"}
    if win <= 0:
        return {"брак": "ход уже отыгран"}
    loss = exit_distance(sd, horizon_days, k_sigma)
    r = max(0.0, min(1.0, float(reliability))) if (shrink and reliability is not None) else (1.0 if not shrink else 0.0)
    drift = math.log(1 + win) * r
    fp = first_passage(win, loss, drift, sd, horizon_days, paths=paths, seed=seed)
    p = fp["p_win"]
    return {"направление": direction, "срок_дней": int(horizon_days), "W": round(win, 6), "L": round(loss, 6),
            "c": round(float(cost), 6), "p": round(p, 4), "p_выход": round(fp["p_loss"], 4),
            "p_срок": round(fp["p_expiry"], 4), "E": round(expectation(p, win, loss, cost), 6),
            "отношение": round(win / loss, 4) if loss > 0 else None, "σ_дневн": round(sd, 6),
            "надёжность_сдвига": r, "отыгранность": frac}


def requirements(bet, *, timing, ratio_min=2.0, horizon_min=10, horizon_max=40, manip_score=None,
                 manip_threshold=7.0, liquid=True, who_sells=None, duplicate=False, driver_open=0, max_per_driver=3):
    """Минимальные требования ТЗ (после разведки). Возвращает (прошла, [невыполненные], лист_ожидания)."""
    fails = []
    if "брак" in bet:
        return False, [bet["брак"]], False
    if not (horizon_min <= bet["срок_дней"] <= horizon_max):
        fails.append(f"срок {bet['срок_дней']} дн вне 2–8 недель")
    if bet["E"] <= 0:
        fails.append("ожидание после издержек не положительное")
    if (bet["отношение"] or 0) < ratio_min:
        fails.append(f"выигрыш/потеря {bet['отношение']} < {ratio_min}")
    waitlist = timing == EARLY
    if timing in (LATE, TRAP):
        fails.append(f"тайминг {timing}")
    elif timing == EARLY:
        fails.append("тайминг РАНО — в лист ожидания")
    elif timing is None:
        fails.append("тайминг не измерен")
    if manip_score is not None and manip_score >= manip_threshold:
        fails.append(f"манипуляционный балл {manip_score} ≥ {manip_threshold}")
    if not liquid:
        fails.append("ликвидность ниже порога")
    if not (who_sells and str(who_sells).strip()):
        fails.append("нет ответа «кто продаёт нам и почему он неправ»")
    if duplicate:
        fails.append("уже есть открытая ставка автопилота на ту же бумагу в ту же сторону")
    if driver_open >= max_per_driver:
        fails.append(f"на макродрайвер уже {driver_open} открытых ставок")
    return (not fails), fails, waitlist


# ───────────────────────────────────────────────── оценка
def grade(score_total, *, stage, court_pass=False, stress_verdict=None):
    """Оценка 1–10 = сводный балл скоринга §7 × 10, с потолком по пройденной ступени (ТЗ):
    сильная 8–10 — прошла суд (порог 3.0); рабочая 6–7 — устояла на ступени 2, суд не разбил;
    слабая ≤5 — прошла только разведку или «ослаб» на ступени 2. Возвращает (оценка, слово)."""
    raw = int(round(max(0.0, min(1.0, float(score_total))) * 10))
    raw = max(1, raw)
    if stage >= 3 and court_pass:
        return max(8, min(10, raw)), "сильная"
    if stage >= 2 and stress_verdict == "устоял":
        return max(6, min(7, raw)), "рабочая"
    return min(5, raw), "слабая"


# ───────────────────────────────────────────────── вход и исход
def entry_bar(bars, sealed_at_iso, close_utc_hour=20):
    """Цена входа = закрытие ближайшей торговой сессии ПОСЛЕ печати. Бар дня D годится, только если печать была
    раньше самого раннего закрытия этого дня (20:00 UTC летом); иначе — следующий бар. bars: [(дата, close)]."""
    ts = _dt.datetime.fromisoformat(str(sealed_at_iso).replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=_dt.timezone.utc)
    for d, c in sorted(bars):
        close_t = _dt.datetime.fromisoformat(d).replace(hour=close_utc_hour, tzinfo=_dt.timezone.utc)
        if close_t > ts and c is not None:
            return d, float(c)
    return None


def resolve(bet, entry_price, bars_after, *, horizon_days):
    """Исход по закрытиям после входа: первое касание цели — «цель», уровня выхода — «выход», иначе по закрытию
    последнего дня срока — «срок». bars_after — [(дата, close)] строго после даты входа, по порядку.
    Возвращает None, пока срок не истёк и ни один уровень не задет."""
    sgn = 1 if bet["направление"] == LONG else -1
    tgt = entry_price * (1 + sgn * bet["W"])
    stp = entry_price * (1 - sgn * bet["L"])
    for i, (d, c) in enumerate(bars_after[:horizon_days]):
        if c is None:
            continue
        if (c >= tgt) if sgn > 0 else (c <= tgt):
            return _outcome(WIN, d, c, entry_price, sgn, bet["c"], i + 1)
        if (c <= stp) if sgn > 0 else (c >= stp):
            return _outcome(LOSS, d, c, entry_price, sgn, bet["c"], i + 1)
    if len(bars_after) >= horizon_days:
        d, c = bars_after[horizon_days - 1]
        return _outcome(EXPIRY, d, c, entry_price, sgn, bet["c"], horizon_days)
    return None


def _outcome(kind, d, c, entry, sgn, cost, days):
    gross = sgn * (c / entry - 1)
    return {"исход": kind, "дата_выхода": d, "цена_выхода": round(float(c), 6), "дней": days,
            "результат_до_издержек": round(gross, 6), "результат": round(gross - cost, 6)}


def levels(bet, ref_price):
    sgn = 1 if bet["направление"] == LONG else -1
    return {"цель": round(ref_price * (1 + sgn * bet["W"]), 4), "выход": round(ref_price * (1 - sgn * bet["L"]), 4)}


# ───────────────────────────────────────────────── табло
def brier(pairs):
    """pairs: [(p, 1|0)] → Brier; None при пустом."""
    pairs = [(float(p), int(y)) for p, y in pairs if p is not None and y is not None]
    return round(sum((p - y) ** 2 for p, y in pairs) / len(pairs), 4) if pairs else None


def summarize(results, size_usd=500.0):
    """results: [{'результат': доля, ...}] закрытых ставок → сводка табло (п.1 ТЗ)."""
    r = [float(x["результат"]) for x in results if x.get("результат") is not None]
    if not r:
        return {"закрыто": 0, "доля_выигрышных": None, "средний_результат": None, "сумма_usd": 0.0}
    return {"закрыто": len(r), "доля_выигрышных": round(sum(1 for x in r if x > 0) / len(r), 4),
            "средний_результат": round(sum(r) / len(r), 6), "сумма_usd": round(sum(r) * size_usd, 2)}


def benchmark_return(prices_by_symbol, weights, start, end):
    """Доход бенчмарка (60% SPY + 40% DBC) за период владения [start, end] по закрытиям. None — нет цены."""
    tot = 0.0
    for sym, w in weights.items():
        px = prices_by_symbol.get(sym) or {}
        ds = sorted(px)
        s = next((px[d] for d in ds if d >= start), None)
        e = next((px[d] for d in reversed(ds) if d <= end), None)
        if not s or not e:
            return None
        tot += float(w) * (e / s - 1)
    return round(tot, 6)


def correlation(xs, ys):
    pairs = [(float(x), float(y)) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 3:
        return None
    a = np.array(pairs)
    if np.std(a[:, 0]) == 0 or np.std(a[:, 1]) == 0:
        return None
    return round(float(np.corrcoef(a[:, 0], a[:, 1])[0, 1]), 4)
