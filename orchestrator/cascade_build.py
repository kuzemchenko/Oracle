# -*- coding: utf-8 -*-
"""orchestrator/cascade_build.py — сборка узлов-КОМПАНИЙ из АВТОРСКОЙ каскадной цепочки (Этап 4 §3c).

Резолв идёт в КОНКРЕТНУЮ компанию ниже по каскаду (CLF, GEV…), НЕ в proxy_etf темы (D1). Источник
шока (якорь цепочки, напр. VRT) — лишь корень; торгуемый edge — на дальних чокпоинт-узлах (§5/П5).

Покозвенный прогноз (§3c, инвариант 6 — свёртку считает КОД):
  • звено upstream→down: ярус A, если бета пинится на лету (Этап 3); иначе механизм-гипотеза карты
    (ярус C — низкая надёжность, широкая полоса) — research-only, без seal (П16);
  • compose_chain свёртывает путь корень→узел (амплитуда + проброс дисперсии + надёжность);
  • cascade_edge = амплитуда − уже отыгранное на терминале → ранг по |edge|×надёжность.

Доступ к данным инъектируется (sensitivity_fn/realized_fn/vol_fn/has_data_fn) — модуль тестируется
без БД; build_from_db() подключает боевые источники из storage/oracle.db.
"""
import math
import pathlib
import sys

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mathlib import cascade as CAS                       # noqa: E402
from mathlib.calibration import sensitivity as SEN       # noqa: E402
from mathlib.calibration import forward_promotion as FP   # noqa: E402

CHAINS = ROOT / "knowledge" / "cascade_chains.yaml"
PROMOTIONS = ROOT / "knowledge" / "forward_promotions.yaml"
MIN_BARS = 60
R2_PIN_CAP = 0.95   # P1#6: верхний кап надёжности пина — r²≈1.0 на рынках = артефакт, не идеальная связь


def _cascade_thresholds():
    """Этап1: пороги гарда вырожденного пина из config/thresholds.yaml (секция cascade). Нет секции/
    ключа → дефолты из mathlib.cascade (fail-safe, поведение без секции — прежнее)."""
    try:
        th = yaml.safe_load(open(ROOT / "config" / "thresholds.yaml", encoding="utf-8")) or {}
        c = th.get("cascade") or {}
        return (int(c.get("min_transfer_obs", CAS.MIN_TRANSFER_OBS)),
                float(c.get("r2_degenerate", CAS.R2_DEGENERATE)))
    except Exception:
        return CAS.MIN_TRANSFER_OBS, CAS.R2_DEGENERATE


_MIN_TRANSFER_OBS, _R2_DEGENERATE = _cascade_thresholds()


def load_chains(path=CHAINS):
    return (yaml.safe_load(open(path, encoding="utf-8")) or {}).get("chains", [])


def load_promotions(path=PROMOTIONS):
    """Форвард-промоушены рёбер (ops/promote_edges.py --apply). {edge_key: запись}. Нет файла → {}.
    Применяются только записи с promote=True (драйвер пишет именно их, но фильтруем на всякий)."""
    if not pathlib.Path(path).exists():
        return {}
    doc = yaml.safe_load(open(path, encoding="utf-8")) or {}
    return {k: v for k, v in (doc.get("promotions") or {}).items() if (v or {}).get("promote")}


def chains_for_source(src, chains=None):
    """Авторские цепочки, чей ЯКОРЬ (узел минимального порядка) = источник шока src.

    Источник — корень каскада; вниз по цепочке резолвим в компании. Сравнение по инструментам узла.
    """
    out = []
    for c in (chains if chains is not None else load_chains()):
        nodes = sorted((c.get("nodes") or []), key=lambda n: n.get("order", 0))
        if not nodes:
            continue
        anchor = nodes[0]
        if src in (anchor.get("instruments") or []):
            out.append(c)
    return out


def _rep_with_data(node, has_data_fn):
    """Представительный торгуемый инструмент узла, у которого ЕСТЬ данные (иначе None — П8)."""
    for inst in (node.get("instruments") or []):
        if has_data_fn(inst):
            return inst
    return None


def _link_from_sensitivity(up, down, lag, rec, promotions=None):
    """Звено по ярусам §3c: исторический пин → A; иначе ФОРВАРД-промоушен ребра → A (заработан на
    запечатанных исходах, §10); иначе механизм-гипотеза карты (C, research-only)."""
    _r2fs = float(rec.get("r2_fullsample") or 0.0) if rec else 0.0
    _nobs = rec.get("n_obs") if rec else None                    # None → длина неизвестна (не демотируем по ней)
    _short = _nobs is not None and int(_nobs) < _MIN_TRANSFER_OBS
    _degenerate_pin = bool(rec and rec.get("pinned") and (_r2fs >= _R2_DEGENERATE or _short))
    if rec and rec.get("pinned") and rec.get("beta_pinned") is not None and not _degenerate_pin:
        beta = float(rec["beta_pinned"])
        sd = round(abs(beta) * max(float(rec.get("rel_dispersion") or 0.1), 0.05), 6)
        # P1#6: кап r² — даже пин не бывает «идеальным» на реальных рынках; r²≈1.0 = артефакт
        # (короткая/вырожденная история). Ограничиваем сверху, чтобы фиктивная уверенность не текла.
        rel = min(float(rec.get("r2_fullsample") or 0.5), R2_PIN_CAP)
        return {"tier": "A", "gain": beta, "gain_sd": sd,
                "reliability": round(rel, 4),
                "lag": int(lag), "established": True,
                "провенанс": f"ярус A (пин β={round(beta,4)}): {up}→{down}"}
    # Этап1 (аудит 07.2026): вырожденный пин (r²≈1.0 — фиктивная надёжность 14/24 money-печатей июня)
    # ИЛИ короткий ряд (n_obs < min_transfer_obs) НЕ даёт ярус A — падаем в механизм-гипотезу (ярус C,
    # research-only). Так «идеальная связь» на коротком/коллинеарном ряде не течёт в денежный трек.
    if _degenerate_pin:
        prior = float(rec.get("beta_pinned") or rec.get("beta_fullsample") or 1.0)
        return CAS.link_mechanism(prior, lag=int(lag),
                                  провенанс=f"{up}→{down}: пин вырожден (r²={round(_r2fs,3)}, "
                                            f"n={_nobs if _nobs is not None else '?'}) → механизм "
                                            f"(ярус C, research-only)")
    # ФОРВАРД-промоушен (решение 28.06): ребро заработало ярус A корректными запечатанными форвард-
    # прогнозами (N≥30, значимый скилл, §10). Перенос ДОКАЗАН форвардом; величину берём точечной.
    prom = (promotions or {}).get(FP.edge_key(up, down, lag)) if promotions else None
    if prom and prom.get("promote"):
        # F0#5/§2.6: форвард доказывает ПЕРЕНОС (направление), НЕ величину. Берём точечную бету из
        # промоушена/sensitivity; если величина НЕИЗВЕСТНА — НЕ фабрикуем gain=1.0 в money-трек
        # (это уходило в amplitude/edge_rank как реальная амплитуда). Без величины → механизм (research).
        beta = prom.get("beta_fullsample")
        if beta is None:
            beta = (rec or {}).get("beta_fullsample")
        if beta is not None:
            return {"tier": "A", "gain": float(beta),
                    "gain_sd": round(abs(float(beta)) * 0.5, 6),     # форвард доказал перенос, не величину
                    "reliability": round(float(prom.get("reliability") or 0.0), 4),
                    "lag": int(lag), "established": True,
                    "провенанс": (f"ярус A (форвард-промоушен): {up}→{down} — "
                                  f"N={prom.get('n')}, hit-rate {prom.get('hit_rate')}, "
                                  f"BSS {prom.get('bss')} над базой {prom.get('p0')} (§10)")}
        # величина неизвестна → падаем в механизм-гипотезу ниже (research-only, без фикции 1.0)
    # не пинится / нет данных → механизм-гипотеза карты (низкая надёжность, широкая полоса)
    prior, why = 1.0, "бета не пинится (Этап 3) → механизм карты"
    if rec and rec.get("beta_fullsample") is not None:
        prior = float(rec["beta_fullsample"])
        why = f"fullsample β={round(prior,3)} не устойчива → механизм"
    return CAS.link_mechanism(prior, lag=int(lag), провенанс=f"{up}→{down}: {why}")


def build_chain_nodes(chain, shock0, *, horizon_days,
                      sensitivity_fn, realized_fn, vol_fn, has_data_fn, shock0_sd=0.0,
                      promotions=None):
    """Авторская цепочка + корневой шок → ранжированные узлы-КОМПАНИИ (совместимы с resolve_node).

    amplitude узла для резолва = НЕпрокинутый edge (расчётная амплитуда − уже отыгранное на терминале);
    sealable = sealable_path свёртки (все звенья A и перенос установлен). Ранг = |edge|×надёжность.
    """
    nodes = sorted((chain.get("nodes") or []), key=lambda n: n.get("order", 0))
    edges = {(e.get("from"), e.get("to")): e for e in (chain.get("edges") or [])}
    reps = {n.get("order"): (_rep_with_data(n, has_data_fn), n) for n in nodes}
    # УНИКАЛЬНЫЕ порядки по возрастанию — звенья строим по ним (как edges картографа), а НЕ zip по
    # сырому списку с дублями. Картограф (event_mapping._proposal_to_chain) может дать несколько узлов
    # ОДНОГО порядка; reps дедупит по order, но zip(orders, orders[1:]) на [1,2,2,3] рождал само-звено
    # order_i→order_i → on_the_fly(X,X) → β=1, r²=1.0, ФИКТИВНЫЙ ярус-A, забивавший money-трек. Дедуп
    # по uorders + гард up==down это убивает (П8: само-звено — это не связь, а артефакт).
    uorders = sorted(reps.keys())

    # последовательные звенья order_i → order_{i+1}
    links_seq = []
    links_meta = []                              # (up_sym, down_sym, lag) для path_edges (форвард-атрибуция)
    for a, b in zip(uorders, uorders[1:]):
        up, down = reps[a][0], reps[b][0]
        if up is None or down is None or up == down:
            links_seq.append(None)
            links_meta.append(None)
            continue
        lag = int((edges.get((a, b)) or {}).get("lag_days") or 0)
        links_seq.append(_link_from_sensitivity(up, down, lag, sensitivity_fn(up, down, lag),
                                                promotions=promotions))
        links_meta.append((up, down, lag))

    out = []
    for idx in range(1, len(uorders)):           # терминал = uorders[idx]; путь = links_seq[:idx]
        order = uorders[idx]
        down, node = reps[order]
        if down is None:
            continue                             # нет инструмента с данными — узел не резолвится (П8)
        path = links_seq[:idx]
        path_meta = links_meta[:idx]
        # path_edges: рёбра пути для ФОРВАРД-атрибуции исхода (forward_promotion). Однозвенный путь
        # (len==1, order-2 узел) → бинарный исход терминала чисто измеряет это ребро.
        path_edges = [{"from": m[0], "to": m[1], "lag": m[2],
                       "tier": (l or {}).get("tier"), "beta_fullsample": (l or {}).get("gain")}
                      for m, l in zip(path_meta, path) if m is not None]
        comp = CAS.compose_chain(path, shock0, shock0_sd=shock0_sd)
        amp_total = comp.get("amplitude")
        amp_sd = comp.get("amplitude_sd") or 0.0
        realized = realized_fn(down, horizon_days) or 0.0
        edge = CAS.cascade_edge(amp_total, realized, amplitude_sd=amp_sd) if amp_total is not None else None
        sigma = vol_fn(down) or 0.0
        # P1#4: вероятность с НЕопределённостью сноса (amp_sd, проброс дисперсии) и сжатием к 0.5 по
        # надёжности связи — иначе слабое звено (r²≈0.04) давало уверенность 0.99 (артефакт).
        prob = (CAS.node_probability(edge["edge"], sigma, horizon_days, 0.0,
                                     amplitude_sd=amp_sd, reliability=comp.get("reliability"))
                if (edge and sigma > 0) else None)
        # P1#5: money-идея ТОЛЬКО если есть неотыгранный ход В СТОРОНУ каскада (unpriced_fraction>0 и
        # |amplitude|≥порога шума). Иначе edge держится на −realized — это ставка ПРОТИВ недавнего хода
        # (мин-реверс на уровне шума), не каскадная возможность → research-only (не в money/seal).
        frac = (edge or {}).get("unpriced_fraction")
        genuine_unpriced = (frac is not None and frac > 0)
        out.append({
            "узел": down, "order": order, "chokepoint": bool(node.get("chokepoint")),
            "инверсия": bool(node.get("инверсия")),   # B1: контринтуитивный узел картографа (толпа ждёт обратного)
            "узел_описание": node.get("node"),   # Этап3 #5: ТЕКСТ звена из карты цепочки (для «Разбора дня»)
            "amplitude": (edge["edge"] if edge else None),       # резолв по НЕпрокинутому edge
            "amplitude_total": amp_total,
            "sealable": bool(comp.get("sealable_path")),
            "probability": prob,
            "reliability_r2": comp.get("reliability"),
            "lowest_tier": comp.get("lowest_tier"),
            "tiers": comp.get("tiers"),
            "lag_total": comp.get("lag_total"),       # суммарное окно входа (для ворот §R2)
            "edge": edge,
            "edge_rank": CAS.edge_rank_score(edge["edge"] if edge else None, comp.get("reliability")),
            "research": (not bool(comp.get("sealable_path"))) or (not genuine_unpriced),
            "причина": (comp.get("причина_seal") if genuine_unpriced else
                       "research-only: нет неотыгранного хода в сторону каскада (edge — реверс/шум, P1#5)"),
            "провенанс_звеньев": [l.get("провенанс") if l else "звено без данных (П8)" for l in path],
            "path_edges": path_edges,                 # рёбра пути для форвард-атрибуции (forward_promotion)
        })
    out.sort(key=lambda o: o.get("edge_rank") or 0.0, reverse=True)
    return {"chain_id": chain.get("id"), "shock": shock0, "horizon_days": horizon_days, "узлы": out}


# ── боевая обвязка: источники данных из storage/oracle.db ────────────────────────────
def build_from_db(chain, shock0, *, horizon_days, con, db=None, promotions=None, asof=None):
    """build_chain_nodes с боевыми доступами к quotes (чувствительность на лету, отыгранное, вола).
    promotions=None → грузим knowledge/forward_promotions.yaml (форвард-заработанные ярус-A рёбра).

    asof='YYYY-MM-DD' (replay-долг F3/П2а, закрыт ночью 04.07): realized/vol терминалов, гейт
    достаточности баров И чувствительности звеньев (on_the_fly через loader) считаются по барам
    date<=asof — граф «как был бы на дату asof», без look-ahead (П16; кросс-ревью ночного
    пакета закрыло и чувствительности)."""
    if promotions is None:
        promotions = load_promotions()
    _asof_sql = " AND date <= ?" if asof else ""

    def has_data_fn(sym):
        # F0#8: гейт достаточности баров считаем по ТОЙ ЖЕ выборке, что _closes (COALESCE adj/close)
        args = (sym, asof) if asof else (sym,)
        n = con.execute("SELECT COUNT(*) FROM quotes WHERE symbol=? "
                        "AND COALESCE(adjusted_close, close) IS NOT NULL" + _asof_sql,
                        args).fetchone()[0]
        return n >= MIN_BARS

    def _closes(sym, limit):
        # F0#8: adjusted_close — realized/вола на сыром close искажаются корпдействиями (edge корёжится)
        args = (sym, asof, limit) if asof else (sym, limit)
        rows = con.execute("SELECT COALESCE(adjusted_close, close) FROM quotes WHERE symbol=? "
                           "AND COALESCE(adjusted_close, close) IS NOT NULL" + _asof_sql +
                           " ORDER BY date DESC LIMIT ?", args).fetchall()
        return [float(r[0]) for r in reversed(rows)]

    def _distributions(sym, d_from, d_to):
        try:
            return dict(con.execute("SELECT ex_date, value FROM distributions WHERE symbol=? AND ex_date>? "
                                    "AND ex_date<=?", (sym, d_from, d_to)).fetchall())
        except Exception:                                    # noqa: BLE001 — нет таблицы (старая база) = нет выплат
            return {}

    def realized_fn(sym, h):
        # §R2.1: реализованное = реакция терминала за ОКНО СОБЫТИЯ (не за горизонт) — выровнено с
        # шоком корня, который тоже меряется за это окно. Иначе несоосность горизонтов (прошлый баг).
        # Q-выплаты-в-каскаде (26.12): если в окне есть выплата (фонды в декабре), ход — полная доходность по СЫРЫМ
        # закрытиям с выплатой: скорректированный ряд EODHD бывает сдвинут на день (UUP 18→21.12) и даёт ложное
        # «движение уже прошло». Без выплат в окне — прежний расчёт, байт в байт.
        w = CAS.EVENT_WINDOW_DAYS
        args = (sym, asof, w + 1) if asof else (sym, w + 1)
        raw = con.execute("SELECT date, close FROM quotes WHERE symbol=? AND close IS NOT NULL" + _asof_sql +
                          " ORDER BY date DESC LIMIT ?", args).fetchall()
        raw = [(str(d)[:10], float(c)) for d, c in reversed(raw)]
        if len(raw) == w + 1:
            divs = _distributions(sym, raw[0][0], raw[-1][0])
            if divs:
                from mathlib import market_moves as MM
                tr = MM.total_return(raw, divs, w, digits=None)
                if tr is not None and tr > -1:
                    return round(math.log(1 + tr), 6)
        return CAS.window_return(_closes(sym, w + 1))

    def vol_fn(sym):
        cl = _closes(sym, 61)
        r = CAS.log_returns(cl)
        return float(r.std()) if r.size >= 2 else 0.0

    def sensitivity_fn(up, down, lag):
        return SEN.on_the_fly(up, down, lag=lag, db=db, asof=asof)

    return build_chain_nodes(chain, shock0, horizon_days=horizon_days,
                             sensitivity_fn=sensitivity_fn, realized_fn=realized_fn,
                             vol_fn=vol_fn, has_data_fn=has_data_fn, promotions=promotions)
