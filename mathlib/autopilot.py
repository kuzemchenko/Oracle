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


def first_passage(win, loss, drift_total, sigma_d, horizon_days, *, direction=LONG, paths=4000, seed=20261208):
    """Шанс дойти до цели раньше уровня выхода за horizon_days (по дневным закрытиям; моделируется ЛОГ-ЦЕНА со
    сдвигом drift_total за весь срок — знак сдвига = сторона тезиса). Барьеры — в ценах ФАКТИЧЕСКОЙ стороны:
    лонг: цель 1+W, выход 1−L; шорт: цель 1−W, выход 1+L (ревью Codex 08.12: шорт раньше считался как лонг).
    Детерминированно (фиксированное зерно). expiry_mean — средний результат ставки (в её сторону) при выходе по сроку."""
    h = max(int(horizon_days), 1)
    if not (win > 0 and loss > 0 and sigma_d and sigma_d > 0):
        return None
    if direction == SHORT and win >= 1:
        return None                                         # цель шорта ниже нуля недостижима
    if direction == LONG and loss >= 1:
        return None
    rng = np.random.default_rng(int(seed))
    # без сигнала цена — «честная игра» (нулевой средний доход): сдвиг лог-цены −σ²/2 в день. Иначе выпуклость
    # логнормального пути сама давала лонгу +0.2% за две недели и штрафовала шорт (ретро 08.12: ложные «плюсы»).
    mu = float(drift_total) / h - 0.5 * float(sigma_d) ** 2
    path = np.cumsum(rng.standard_normal((int(paths), h)) * float(sigma_d) + mu, axis=1)
    if direction == LONG:
        hit_w, hit_l = path >= math.log(1 + win), path <= math.log(1 - loss)
    else:
        hit_w, hit_l = path <= math.log(1 - win), path >= math.log(1 + loss)
    big = h + 1
    t_w = np.where(hit_w.any(axis=1), hit_w.argmax(axis=1), big)
    t_l = np.where(hit_l.any(axis=1), hit_l.argmax(axis=1), big)
    win_m = (t_w < t_l) & (t_w <= h)
    loss_m = (t_l < t_w) & (t_l <= h)
    exp_m = ~(win_m | loss_m)
    sgn = 1.0 if direction == LONG else -1.0
    # фактический результат — по ЗАКРЫТИЮ дня выхода (как в сверке resolve): с проскоком за уровень, а не ровно W/L
    exit_t = np.where(win_m, t_w, np.where(loss_m, t_l, h - 1))
    realized = sgn * (np.exp(path[np.arange(path.shape[0]), exit_t]) - 1)
    nonwin = ~win_m
    return {"p_win": float(win_m.mean()), "p_loss": float(loss_m.mean()), "p_expiry": float(exp_m.mean()),
            "expiry_mean": float(realized[exp_m].mean()) if exp_m.any() else 0.0,
            "win_mean": float(realized[win_m].mean()) if win_m.any() else float(win),
            "nonwin_loss": float(-realized[nonwin].mean()) if nonwin.any() else 0.0,
            "mean": float(realized.mean())}


def expectation(p, win, loss, cost):
    """E = p·W − (1−p)·L − c (ТЗ, минимальное требование 2). L здесь — СРЕДНЯЯ потеря на невыигрыше
    (выход по стопу или по сроку), а не всегда полный стоп: исход «срок» бывает и в плюс (ревью Codex 08.12)."""
    return float(p) * float(win) - (1 - float(p)) * float(loss) - float(cost)


def avg_loss(fp, stop_loss):
    """Средняя потеря на невыигрыше (выход по стопу — с проскоком — или по сроку) из той же симуляции."""
    if "nonwin_loss" in fp:
        return float(fp["nonwin_loss"])
    rest = 1.0 - fp["p_win"]
    if rest <= 0:
        return float(stop_loss)
    return (fp["p_loss"] * float(stop_loss) - fp["p_expiry"] * fp["expiry_mean"]) / rest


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
    """Ставка разведки кодом. expected_move — полный ожидаемый ход узла (доля; сторону задаёт direction); цель W —
    неотыгранный остаток; выход L — правило выхода; шанс p — first_passage со сдвигом, сжатым по надёжности связи;
    ожидание E — с СРЕДНЕЙ потерей на невыигрыше (L_сред). Неизвестная отыгранность остаётся None (тайминг не
    измерен — требование не выполнится), а не превращается в ноль. Возвращает dict или {'брак': причина} (П8)."""
    if direction not in (LONG, SHORT):
        return {"брак": "нет направления"}
    if expected_move is None:
        return {"брак": "нет ожидаемого хода (измеритель амплитуды)"}
    frac = None if played_fraction is None else float(played_fraction)
    win = abs(float(expected_move)) * max(0.0, 1.0 - min(max(frac or 0.0, 0.0), 1.0))
    sd = daily_sigma(closes, vol_window)
    if sd is None:
        return {"брак": "мало истории цены для шума (σ)"}
    if win <= 0:
        return {"брак": "ход уже отыгран"}
    if direction == SHORT and win >= 1:
        return {"брак": "цель шорта недостижима (падение больше 100%)"}
    loss = exit_distance(sd, horizon_days, k_sigma)
    if loss >= 1:
        return {"брак": "уровень выхода за пределами цены"}
    r = max(0.0, min(1.0, float(reliability))) if (shrink and reliability is not None) else (1.0 if not shrink else 0.0)
    target_log = math.log(1 + win) if direction == LONG else math.log(1 - win)
    fp = first_passage(win, loss, target_log * r, sd, horizon_days, direction=direction, paths=paths, seed=seed)
    p = fp["p_win"]
    l_avg = avg_loss(fp, loss)
    w_avg = fp.get("win_mean", win)
    return {"направление": direction, "срок_дней": int(horizon_days), "W": round(win, 6), "L": round(loss, 6),
            "W_сред": round(w_avg, 6), "L_сред": round(l_avg, 6), "c": round(float(cost), 6), "p": round(p, 4),
            "p_выход": round(fp["p_loss"], 4), "p_срок": round(fp["p_expiry"], 4),
            "срок_средний_результат": round(fp["expiry_mean"], 6),
            "E": round(expectation(p, w_avg, l_avg, cost), 6),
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
    """Оценка 1–10 = сводный балл скоринга §7 × 10 С ПОТОЛКОМ по пройденной ступени (ТЗ): без суда — не выше 7,
    без «устоял» на ступени 2 — не выше 5. Ступень НЕ поднимает оценку (ревью Codex 08.12: раньше суд превращал
    балл 4 в «8, сильная»). Слово — по полученной оценке: 8–10 сильная, 6–7 рабочая, 1–5 слабая."""
    raw = max(1, int(round(max(0.0, min(1.0, float(score_total))) * 10)))
    if stage >= 3 and court_pass:
        cap = 10
    elif stage >= 2 and stress_verdict == "устоял":
        cap = 7
    else:
        cap = 5
    g = min(raw, cap)
    return g, ("сильная" if g >= 8 else "рабочая" if g >= 6 else "слабая")


# ───────────────────────────────────────────────── вход и исход
def session_close_utc(day, half_days=()):
    """Время закрытия торговой сессии США в UTC: 16:00 по Нью-Йорку (13:00 в сокращённые дни), с переходом времени."""
    from zoneinfo import ZoneInfo
    hour = 13 if day in set(half_days or ()) else 16
    local = _dt.datetime.fromisoformat(day).replace(hour=hour, tzinfo=ZoneInfo("America/New_York"))
    return local.astimezone(_dt.timezone.utc)


def entry_bar(bars, sealed_at_iso, half_days=()):
    """Цена входа = закрытие ближайшей торговой сессии ПОСЛЕ печати (бар дня D годится, только если печать была
    раньше фактического закрытия D по Нью-Йорку). bars: [(дата, close)]. None — подходящего закрытия ещё нет."""
    ts = _dt.datetime.fromisoformat(str(sealed_at_iso).replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=_dt.timezone.utc)
    for d, c in sorted(bars):
        if session_close_utc(d, half_days) > ts and c is not None:
            return d, float(c)
    return None


def entry_session(sealed_at_iso, trading_day_fn, half_days=(), max_days=10):
    """Дата сессии, чьё закрытие станет ценой входа (для карточки: «по цене закрытия …»)."""
    ts = _dt.datetime.fromisoformat(str(sealed_at_iso).replace("Z", "+00:00"))
    d = ts.date()
    for _ in range(max_days):
        iso = d.isoformat()
        if trading_day_fn(iso) and session_close_utc(iso, half_days) > ts:
            return iso
        d += _dt.timedelta(days=1)
    return None


def resolve(bet, entry_price, bars_after, *, horizon_days, levels=None):
    if not (entry_price and entry_price > 0):
        return None                               # испорченная цена входа — исход не судим
    """Исход по закрытиям после входа: первое касание цели — «цель», уровня выхода — «выход», иначе по закрытию
    последнего дня срока — «срок». bars_after — [(дата, close)] строго после даты входа, по порядку.
    Возвращает None, пока срок не истёк и ни один уровень не задет (и при не положительной цене входа)."""
    sgn = 1 if bet["направление"] == LONG else -1
    if levels:                                   # уровни, ЗАПИСАННЫЕ при входе (ревью Codex р.9: пересчёт давал 110.00000000000001)
        tgt, stp = float(levels["цель"]), float(levels["выход"])
    else:
        tgt = entry_price * (1 + sgn * bet["W"])
        stp = entry_price * (1 - sgn * bet["L"])
    eps = 1e-9 * max(abs(tgt), abs(stp), 1.0)   # касание уровня с точностью до округления записи
    for i, (d, c) in enumerate(bars_after[:horizon_days]):
        if c is None:
            continue
        if (c >= tgt - eps) if sgn > 0 else (c <= tgt + eps):
            return _outcome(WIN, d, c, entry_price, sgn, bet["c"], i + 1)
        if (c <= stp + eps) if sgn > 0 else (c >= stp - eps):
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


def benchmark_return(prices_by_symbol, weights, start, end, slack_days=5):
    """Доход бенчмарка (60% SPY + 40% DBC) за период владения [start, end]: цена начала — первая в [start, start+5д],
    цена конца — последняя в [end−5д, end], и начало не позже конца. Иначе None — «нет данных» (ревью Codex 08.12)."""
    s0 = _dt.date.fromisoformat(start)
    e0 = _dt.date.fromisoformat(end)
    s_hi = (s0 + _dt.timedelta(days=slack_days)).isoformat()
    e_lo = (e0 - _dt.timedelta(days=slack_days)).isoformat()
    tot = 0.0
    for sym, w in weights.items():
        px = prices_by_symbol.get(sym) or {}
        ds = sorted(px)
        sd = next((d for d in ds if start <= d <= s_hi), None)
        ed = next((d for d in reversed(ds) if e_lo <= d <= end), None)
        if not sd or not ed or sd >= ed or not px[sd] or not px[ed]:     # одна котировка на оба конца — «нет данных»
            return None
        tot += float(w) * (px[ed] / px[sd] - 1)
    return round(tot, 6)


def correlation(xs, ys):
    pairs = [(float(x), float(y)) for x, y in zip(xs, ys) if x is not None and y is not None]
    if len(pairs) < 3:
        return None
    a = np.array(pairs)
    if np.std(a[:, 0]) == 0 or np.std(a[:, 1]) == 0:
        return None
    return round(float(np.corrcoef(a[:, 0], a[:, 1])[0, 1]), 4)
