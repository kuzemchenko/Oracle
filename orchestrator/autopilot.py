#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""orchestrator/autopilot.py — автопилот «Идея дня» (ТЗ docs/TZ_autopilot_idea_dnya.md, решение Максима 08.12.2026).

Каждый торговый день система САМА: ищет кандидатов → выделяет деньги на изучение ступенями → выносит решение →
запечатывает его в journal/autopilot.jsonl (отдельный трек, не в счёт 270) → готовит одну карточку владельцу.

Лестница (config/autopilot.yaml):
  0 скан     — действующий контур event_first (картограф + каскады), под ВНЕШНИМ потолком автопилота;
  1 разведка — ставку (цель, выход, срок, шанс, ожидание) считает КОД (mathlib/autopilot); дешёвая модель только
               формулирует тезис и «кто продаёт нам»; минимальные требования — код;
  2 прочность— ревьюер данных, критик и слепой промежуточный судья — три разных семейства (П10), пересчёт кодом;
  3 суд      — действующий состязательный контур orchestrator/debate.run_debate БЕЗ изменений (порог 3.0).
Правило против самообмана: модели не видят бюджета; повышение решают код и независимый судья.
Три потолка (идея / день / месяц) проверяются ДО каждого вызова модели; резерв под суд не тратится раньше суда.

    python3 orchestrator/run.py --mode autopilot            # боевой день
    python3 orchestrator/autopilot.py run [--dry]           # то же; --dry — без печати и карточки
"""
import argparse
import datetime as _dt
import json
import math
import pathlib
import random
import re
import sqlite3
import sys
import traceback

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

from mathlib import autopilot as A          # noqa: E402
from mathlib import scoring as SC           # noqa: E402

CFG_PATH = ROOT / "config" / "autopilot.yaml"
COSTS = ROOT / "journal" / "costs.jsonl"
DB = ROOT / "storage" / "oracle.db"
OUT = ROOT / "reports" / "autopilot"
PROMPTS = ROOT / "agents" / "prompts"
FRAME = "Исследовательский инструмент, не инвестиционная рекомендация."
STAGES = ("scan", "recon", "stress", "court", "card")


def load_cfg(path=None):
    return yaml.safe_load(pathlib.Path(path or CFG_PATH).read_text(encoding="utf-8"))


def _now():
    return _dt.datetime.now(_dt.timezone.utc)


def is_trading_day(day, cfg):
    d = _dt.date.fromisoformat(day)
    return d.isoweekday() in cfg["schedule"]["weekdays"] and day not in set(cfg["schedule"].get("nyse_holidays") or [])


# ═════════════════════════════════════════════════ деньги: три потолка + резерв под суд
class BudgetStop(Exception):
    """Потолок достигнут — вызова нет (ТЗ «Деньги»)."""


class Budget:
    def __init__(self, cfg, day, *, costs_log=None, limits=None, month_total=None, spent_day=None, spent_month_ap=None):
        m = cfg["money"]
        self.day = day
        lim = limits
        if lim is None:
            from mathlib import limits as L
            lim = L.load_limits()
        self.tokens_month_cap = float(lim["budget"]["tokens_usd_month"])
        self.total_month_cap = float(lim["budget"]["total_usd_month"])
        mode_cap = float((lim.get("per_run_token_budget_usd") or {}).get("autopilot", m["day_cap_usd"]))
        month = day[:7]
        if month_total is None or spent_day is None or spent_month_ap is None:
            md, dd, ma = self._from_costs(costs_log or COSTS, day, month)
            month_total = md if month_total is None else month_total
            spent_day = dd if spent_day is None else spent_day
            spent_month_ap = ma if spent_month_ap is None else spent_month_ap
        self.month_total0 = float(month_total)
        self.spent_day = float(spent_day)              # переживает перезапуск: считано из costs.jsonl по run_id ap_<день>
        self.month_ap0 = float(spent_month_ap) - float(spent_day)
        econ = m["economy"]
        self.economy = self.month_total0 >= econ["trigger_fraction"] * self.tokens_month_cap
        self.day_cap = min(mode_cap, econ["day_cap_usd"] if self.economy else m["day_cap_usd"])
        self.court_cap = econ["court_cap_usd"] if self.economy else m["idea_caps_usd"]["court"]
        self.reserve = min(float(m["court_reserve_usd"]), self.court_cap, self.day_cap)
        self.month_cap = float(m["month_cap_usd"])
        self.idea_caps = dict(m["idea_caps_usd"], court=self.court_cap)
        self.scan_cap = float(m["scan_cap_usd"])
        self.margin = float(m["per_call_margin_usd"])
        self.by_idea = {}
        self.log = []

    @staticmethod
    def _from_costs(path, day, month):
        tot = dd = ma = 0.0
        p = pathlib.Path(path)
        if p.exists():
            for ln in p.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("mode") == "mock" or not str(r.get("ts", "")).startswith(month):
                    continue
                c = float(r.get("cost_usd") or 0)
                tot += c
                rid = str(r.get("run_id") or "")
                if rid.startswith("ap_"):
                    ma += c
                    if rid.startswith(f"ap_{day}"):
                        dd += c
        return tot, dd, ma

    def free(self, stage):
        """Сколько ещё можно потратить на этой ступени за день (резерв под суд не трогают скан/разведка/прочность)."""
        cap = self.day_cap - (0.0 if stage in ("court", "card") else self.reserve)
        return round(cap - self.spent_day, 6)

    def check(self, stage, idea, est):
        est = float(est)
        if self.spent_day + est > self.day_cap - (0.0 if stage in ("court", "card") else self.reserve):
            raise BudgetStop(f"дневной потолок ${self.day_cap:.2f} (потрачено ${self.spent_day:.2f}, "
                             f"резерв под суд ${self.reserve:.2f}) — ступень {stage}")
        cap = self.idea_caps.get(stage)
        if idea and cap is not None and self.by_idea.get(idea, 0.0) + est > cap:
            raise BudgetStop(f"потолок на идею ${cap} (ступень {stage}, идея {idea})")
        if self.month_ap0 + self.spent_day + est > self.month_cap:
            raise BudgetStop(f"месячный потолок автопилота ${self.month_cap}")
        if self.month_total0 + self.spent_day + est >= self.total_month_cap:
            raise BudgetStop(f"месячный потолок проекта ${self.total_month_cap} (§30 п.2)")

    def charge(self, stage, idea, cost):
        c = float(cost if isinstance(cost, (int, float)) else self.margin)   # без цены — честная оценка, не ноль
        self.spent_day += c
        if idea:
            self.by_idea[idea] = self.by_idea.get(idea, 0.0) + c
        self.log.append({"ступень": stage, "идея": idea, "usd": round(c, 6)})
        return c

    def summary(self):
        by = {}
        for r in self.log:
            by[r["ступень"]] = round(by.get(r["ступень"], 0.0) + r["usd"], 4)
        return {"потрачено_за_день": round(self.spent_day, 4), "потолок_дня": self.day_cap, "резерв_суда": self.reserve,
                "экономный_режим": self.economy, "по_ступеням": by,
                "по_идеям": {k: round(v, 4) for k, v in self.by_idea.items()}}


# ═════════════════════════════════════════════════ вызовы моделей (через один шлюз)
def _parse_json(text):
    t = str(text or "").strip()
    t = re.sub(r"^```(?:json)?|```$", "", t, flags=re.M).strip()
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        return json.loads(t[i:j + 1])
    except ValueError:
        return None


class Caller:
    """Шлюз: проверка потолков ДО вызова → вызов → учёт стоимости. llm(role, system, user, run_id, exclude) → dict
    {text, model, cost}; в боевом режиме — LiveClient(mode='autopilot'), в тестах — заглушка."""

    def __init__(self, budget, llm, day):
        self.budget, self.llm, self.day = budget, llm, day
        self.models_used = {}

    def ask(self, role, prompt_name, payload, *, stage, idea, exclude=None):
        self.budget.check(stage, idea, self.budget.margin)
        system = (PROMPTS / f"{prompt_name}.md").read_text(encoding="utf-8")
        user = json.dumps(payload, ensure_ascii=False, default=str)
        r = self.llm(role, system, user, f"ap_{self.day}_{stage}_{idea or 'day'}", exclude)
        self.budget.charge(stage, idea, r.get("cost"))
        self.models_used[f"{stage}:{role}"] = r.get("model")
        return _parse_json(r.get("text")), r.get("model")


def live_llm(role, system, user, run_id, exclude):
    from orchestrator.openrouter import LiveClient
    c = LiveClient(run_id=run_id, mode="autopilot")
    r = c.complete(role, system, user, agent_id=role, output_kind="json", exclude_family=exclude)
    return {"text": r["text"], "model": r["model"], "cost": r.get("cost")}


class GuardedClient:
    """Клиент суда: тот же LiveClient, но КАЖДЫЙ вызов сначала проходит потолки автопилота."""

    def __init__(self, inner, budget, idea):
        self.inner, self.budget, self.idea = inner, budget, idea
        self.models = getattr(inner, "models", None)
        self.run_id = getattr(inner, "run_id", None)
        self.cost_guard = None
        self.mode = getattr(inner, "mode", "autopilot")

    def complete(self, role, system, user, **kw):
        self.budget.check("court", self.idea, self.budget.margin)
        r = self.inner.complete(role, system, user, **kw)
        self.budget.charge("court", self.idea, r.get("cost"))
        return r


def family(model):
    return str(model or "").split("/", 1)[0] or None


# ═════════════════════════════════════════════════ цены (только до даты решения — без заглядывания)
def ohlc(symbol, before, db=None, fetch=None):
    """[(дата, high, low, close, volume)] СТРОГО до даты `before` (сегодняшний бар ещё не закрыт)."""
    if fetch is not None:
        return [r for r in fetch(symbol) if r[0] < before]
    rows = []
    p = pathlib.Path(db or DB)
    if p.exists():
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
        try:
            rows = con.execute("SELECT date, high, low, close, volume FROM quotes WHERE symbol=? AND date<? "
                               "AND close IS NOT NULL ORDER BY date", (symbol, before)).fetchall()
        finally:
            con.close()
    stale = not rows or rows[-1][0] < (_dt.date.fromisoformat(before) - _dt.timedelta(days=5)).isoformat()
    if stale:
        import autopilot_journal as J
        start = (_dt.date.fromisoformat(before) - _dt.timedelta(days=400)).isoformat()
        ext = _eod_full(symbol, start, J)
        ext = [r for r in ext if r[0] < before]
        if ext and (not rows or ext[-1][0] > rows[-1][0]):
            rows = ext
    return [tuple(r) for r in rows]


def _eod_full(symbol, since, J):
    import os
    import urllib.parse
    import urllib.request
    key = os.environ.get("EODHD_API_KEY")
    if not key:
        return []
    url = (f"https://eodhd.com/api/eod/{urllib.parse.quote(symbol)}?"
           + urllib.parse.urlencode({"api_token": key, "fmt": "json", "from": since}))
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "oracle/1.0"}), timeout=60) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:                                      # noqa: BLE001 — П8: нет данных
        return []
    return [(x["date"], x.get("high"), x.get("low"), x.get("close"), x.get("volume")) for x in data
            if x.get("close") is not None]


def market_facts(symbol, before, fetch=None):
    """σ, ATR14, последнее закрытие, издержки круга и ликвидность — кодом из дневных баров до даты решения."""
    from mathlib.calibration import costs as CO
    rows = ohlc(symbol, before, fetch=fetch)
    if len(rows) < 40:
        return None
    closes = [r[3] for r in rows]
    trs = []
    for i in range(1, len(rows)):
        h, lo, pc = rows[i][1] or rows[i][3], rows[i][2] or rows[i][3], rows[i - 1][3]
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))
    atr = sum(trs[-14:]) / min(14, len(trs))
    import numpy as np

    class _S:                                               # формат mathlib.calibration.costs: .close/.volume/.symbol
        def __init__(self):
            self.symbol = symbol
            self.close = np.array([float(r[3]) for r in rows[-60:]])
            self.volume = np.array([float(r[4] or 0) for r in rows[-60:]])

        def __len__(self):
            return len(self.close)
    series = _S()
    try:
        ic = CO.instrument_costs(series, 500.0)
        rt, adv = ic.get("round_trip_bps"), ic.get("adv_usd_median")
    except Exception:                                      # noqa: BLE001
        rt, adv = None, None
    vol = sorted(r[4] or 0 for r in rows[-60:])[len(rows[-60:]) // 2]
    return {"closes": closes, "last_close": closes[-1], "last_date": rows[-1][0], "atr14": atr,
            "round_trip_bps": rt, "adv_usd_median": adv, "median_volume": vol}


# ═════════════════════════════════════════════════ кандидаты из скана
def candidates_from_protocol(protocol):
    """Узлы графа event_first (money + провизорный трек, уже в форме фактов) → кандидаты. Направление — знак
    ПОЛНОГО хода механизма; если неотыгранный остаток уже другого знака — узел переотыгран (V0 stage-review)."""
    g = protocol.get("граф_отбор") or {}
    out = []
    for track, key in (("money", "money_трек"), ("провизорный", "провизорный_трек")):
        for i, n in enumerate(g.get(key) or []):
            full = n.get("полный_ход")
            sym = n.get("актив")
            restored = False
            if full in (None, 0) and n.get("edge") not in (None, 0) and (n.get("отыгранность_узла") or 0) < 1:
                # протоколы до 02.11 не несли полного хода: остаток edge = полный × (1 − отыгранность) → восстановить
                full = float(n["edge"]) / (1.0 - float(n.get("отыгранность_узла") or 0))
                restored = True
            if not sym or full in (None, 0):
                continue
            direction = A.LONG if full > 0 else A.SHORT
            played = n.get("отыгранность_узла")
            edge = n.get("edge")
            if edge is not None and full is not None and edge * full < 0:
                played = max(1.0, played or 0)
            out.append({"бумага": sym, "направление": direction, "полный_ход": float(full), "отыгранность": played,
                        "надёжность": n.get("надёжность_r2"), "порядок": n.get("порядок") or 1,
                        "событие": n.get("событие") or n.get("цепочка") or "нет данных", "цепочка": n.get("цепочка"),
                        "звенья": [u.get("узел") for u in (n.get("узлы_каскада") or []) if u.get("узел")],
                        "ярусы": n.get("ярусы"), "лаг_дней": n.get("лаг_дней"), "трек": track,
                        "балл_графа": n.get("score") or 0.0, "ранг_графа": i, "ход_восстановлен": restored})
    # события по силе: лучший балл кандидата
    ev = {}
    for c in out:
        ev[c["событие"]] = max(ev.get(c["событие"], 0.0), c["балл_графа"])
    order = {e: k + 1 for k, e in enumerate(sorted(ev, key=lambda e: -ev[e]))}
    for c in out:
        c["ранг_события"] = order[c["событие"]]
    return out


def split_circles(cands, cfg):
    """Круг 1 — главные события (ранг 1–5), порядок 2–3 (и 1-й — правила v2); круг 2 — события 6–15 и порядок ≥3."""
    lo, hi = cfg["ladder"]["circle2_event_ranks"]
    c1 = [c for c in cands if c["ранг_события"] < lo and c["порядок"] <= 3]
    c2 = [c for c in cands if c not in c1 and (lo <= c["ранг_события"] <= hi or c["порядок"] >= 3)]
    return c1, c2


# ═════════════════════════════════════════════════ ступень 1: ставка кодом + разведка
def horizon_for(c, cfg):
    r = cfg["requirements"]
    lag = c.get("лаг_дней") or 0
    # срок = ожидаемый лаг движения + 2 недели запаса, в рамках 2–8 недель ТЗ. Ход измерителя амплитуды считан по
    # окну шока в несколько дней; растягивать срок без причины = раздувать шум (и уровень выхода) без роста цели.
    return int(max(r["horizon_days_min"], min(r["horizon_days_max"], int(lag) + r["horizon_days_min"])))


def code_bet(c, mf, cfg):
    pr = cfg["probability"]
    ex = cfg["exit_rule"]
    h = horizon_for(c, cfg)
    cost = (mf.get("round_trip_bps") or 40.0) / 1e4          # нет оценки издержек → консервативно 40 бп (П8: помечено)
    bet = A.make_bet(direction=c["направление"], expected_move=c["полный_ход"], played_fraction=c["отыгранность"],
                     reliability=c.get("надёжность"), closes=mf["closes"], cost=cost, horizon_days=h,
                     k_sigma=ex["k_sigma"], vol_window=ex["vol_window_days"], paths=pr["paths"], seed=pr["seed"],
                     shrink=pr.get("drift_shrink_by_reliability", True))
    if "брак" not in bet:
        bet["издержки_оценены"] = mf.get("round_trip_bps") is not None
        bet["цена_ориентир"] = mf["last_close"]
        bet["дата_цены"] = mf["last_date"]
        bet["уровни_ориентир"] = A.levels(bet, mf["last_close"])
    return bet


def composite(c, bet, mf, *, timing, manip=None, reviewer_ok=None, judge_prob=None):
    """Действующий сводный балл скоринга §7 (orchestrator/synthesis.derive_criteria + mathlib/scoring)."""
    from orchestrator import synthesis as SY
    cand = {"актив": c["бумага"], "направление": c["направление"], "вероятность_школы": bet["p"],
            "_тайминг": timing or "", "горизонт": bet["срок_дней"]}
    if manip is not None:
        cand["_манип_балл"] = manip
    recs = {}
    if reviewer_ok is not None:
        recs["e_data_reviewer"] = {"ok": True, "judgment": {"вердикт": "OK" if reviewer_ok else "ВОЗВРАТ"}}
    ctx = {"indicators": {c["бумага"]: {"atr14": mf["atr14"], "last_close": mf["last_close"]}}}
    costs = {c["бумага"]: {"round_trip_bps": mf.get("round_trip_bps") or 40.0, "adv_usd_median": mf.get("adv_usd_median"),
                           "short_borrow_fee_bps": None}}
    crit = SY.derive_criteria(cand, recs, ctx, costs, judge_prob=judge_prob)
    s = SC.score_idea(crit["values"])
    return {"total": s["total"], "критерии": s["criteria_values"], "пробелы": crit["пробелы_П8"]}


def idea_key(c):
    return f"{c['бумага']}_{'L' if c['направление'] == A.LONG else 'S'}"


# ═════════════════════════════════════════════════ ступень 2: пакет фактов для ревьюера
def facts_pack(c, mf, db=None, day=None):
    """Факты собирает КОД: новости по событию (заголовок, адрес, дата), цены, сведения о компании. П8: что нашли."""
    facts = {"цена": {"последнее_закрытие": mf["last_close"], "дата": mf["last_date"]}, "новости": [], "компания": None}
    p = pathlib.Path(db or DB)
    if not p.exists():
        return facts
    end = day or _now().date().isoformat()
    since = (_dt.date.fromisoformat(end) - _dt.timedelta(days=14)).isoformat()
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=30)
    try:
        ev = str(c.get("событие") or "")
        rows = []
        # только две недели до даты решения (индекс по дате; без заглядывания вперёд)
        win = "substr(published_at,1,10) >= ? AND substr(published_at,1,10) < ? AND url IS NOT NULL"
        if ev and ev != "нет данных":
            rows = con.execute(f"SELECT title, url, published_at FROM news WHERE {win} AND title LIKE ? "
                               "ORDER BY published_at DESC LIMIT 3", (since, end, ev[:60] + "%")).fetchall()
            if not rows:
                words = sorted({w for w in re.findall(r"[A-Za-zА-Яа-я]{5,}", ev)}, key=len, reverse=True)[:3]
                if len(words) >= 2:
                    q = " AND ".join("title LIKE ?" for _ in words)
                    rows = con.execute(f"SELECT title, url, published_at FROM news WHERE {win} AND {q} "
                                       "ORDER BY published_at DESC LIMIT 3",
                                       [since, end] + [f"%{w}%" for w in words]).fetchall()
        facts["новости"] = [{"заголовок": t, "адрес": u, "дата": (d or "")[:10]} for t, u, d in rows]
        f = con.execute("SELECT name, sector, industry, market_cap_mln FROM fundamentals WHERE symbol=?",
                        (c["бумага"],)).fetchone()
        if f:
            facts["компания"] = {"имя": f[0], "сектор": f[1], "отрасль": f[2], "капитализация_млн": f[3]}
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return facts


def dossier(c, bet):
    return {"бумага": c["бумага"], "направление": c["направление"], "событие": c["событие"],
            "звенья": c["звенья"] or [c.get("цепочка") or "нет данных"], "порядок": c["порядок"],
            "ставка_кодом": {"цель_%": round(bet["W"] * 100, 2), "выход_%": round(bet["L"] * 100, 2),
                             "срок_торговых_дней": bet["срок_дней"], "шанс_кода": bet["p"],
                             "ожидание_%": round(bet["E"] * 100, 2), "отыгранность": bet["отыгранность"]}}


# ═════════════════════════════════════════════════ день
class Day:
    def __init__(self, day, cfg, budget, caller, *, fetch=None, scan_fn=None, court_fn=None, journal=None,
                 out_dir=None, open_bets=None, now=None, seal=True, money_seal_fn=None):
        self.day, self.cfg, self.budget, self.caller = day, cfg, budget, caller
        self.fetch, self.scan_fn, self.court_fn = fetch, scan_fn, court_fn
        self.journal, self.out_dir, self.seal = journal, pathlib.Path(out_dir or OUT), seal
        self.money_seal_fn = money_seal_fn
        self.db = DB if fetch is None else pathlib.Path("/nonexistent")   # с подменой цен — без боевой базы (тесты)
        self.open_bets = open_bets if open_bets is not None else []
        self.now = now or _now()
        self.log = []
        self.mf_cache = {}
        self.ideas = {}                       # key → состояние идеи
        self.counts = {"просмотрено": 0, "разведка": 0, "прочность": 0, "суд": 0}
        self.circles_done = 0
        self.court_reached = False
        self.protocol = None
        ld = self.cfg["ladder"]
        if budget.economy:
            e = cfg["money"]["economy"]
            self.n = {"recon": e["recon_n"], "stress": e["stress_n"], "stress_max": e["stress_n"], "court": e["court_n"],
                      "court_max": e["court_n"]}
        else:
            self.n = {"recon": ld["recon_n"], "stress": ld["stress_n"], "stress_max": ld["stress_max"],
                      "court": ld["court_n"], "court_max": ld["court_max"]}

    def note(self, *a):
        self.log.append(" ".join(str(x) for x in a))

    def mf(self, sym):
        if sym not in self.mf_cache:
            self.mf_cache[sym] = market_facts(sym, self.day, fetch=self.fetch)
        return self.mf_cache[sym]

    # ── ступень 0
    def scan(self):
        if self.scan_fn is not None:
            self.protocol = self.scan_fn(self)
        else:
            self.protocol = live_scan(self)
        return candidates_from_protocol(self.protocol or {})

    # ── ступень 1
    def recon(self, pool, circle):
        req = self.cfg["requirements"]
        thr = _manip_threshold()
        drivers = {}
        for b in self.open_bets:
            d = (b.get("макродрайвер") or "").strip().lower()
            if d:
                drivers[d] = drivers.get(d, 0) + 1
        open_keys = {(b.get("бумага"), b.get("направление")) for b in self.open_bets}
        scored = []
        for c in pool:
            k = idea_key(c)
            if k in self.ideas or _frozen(k, self.journal):
                continue
            self.counts["просмотрено"] += 1
            mf = self.mf(c["бумага"])
            if not mf:
                self.ideas[k] = {"c": c, "ступень": 0, "отказ": ["нет цен для расчёта (П8)"], "круг": circle}
                continue
            bet = code_bet(c, mf, self.cfg)
            if "брак" in bet:
                self.ideas[k] = {"c": c, "ступень": 0, "отказ": [bet["брак"]], "круг": circle}
                continue
            timing = A.timing_verdict(bet["отыгранность"] if c["отыгранность"] is None or c["отыгранность"] >= 0
                                      else c["отыгранность"], late=req["late_fraction"], early=req["early_fraction"],
                                      trap=_false_breakout(mf))
            liquid = (mf.get("median_volume") or 0) >= _min_volume()
            pre_ok, pre_fail, wl = A.requirements(bet, timing=timing, ratio_min=req["ratio_min"],
                                                  horizon_min=req["horizon_days_min"], horizon_max=req["horizon_days_max"],
                                                  liquid=liquid, who_sells="(проверка после разведки)",
                                                  duplicate=(c["бумага"], c["направление"]) in open_keys)
            st = {"c": c, "bet": bet, "mf": mf, "timing": timing, "ступень": 0, "круг": circle}
            self.ideas[k] = st
            if not pre_ok:
                st["отказ"] = pre_fail
                if wl:
                    st["лист_ожидания"] = True
                continue
            st["балл_разведки"] = composite(c, bet, mf, timing=timing)["total"]
            scored.append((st["балл_разведки"], k))
        scored.sort(reverse=True)
        passed = []
        for _s, k in scored[: self.n["recon"]]:
            st = self.ideas[k]
            try:
                r, model = self.caller.ask("autopilot_recon", "autopilot_recon", dossier(st["c"], st["bet"]),
                                           stage="recon", idea=k)
            except BudgetStop as e:
                self.note("стоп бюджета на разведке:", e)
                break
            self.counts["разведка"] += 1
            st["ступень"] = 1
            st["разведка"] = r or {}
            st["модели"] = {"разведка": model}
            who = (r or {}).get("кто_продаёт")
            if who and str(who).strip().lower() in ("нет данных", "—", "-"):
                who = None
            drv = str((r or {}).get("макродрайвер") or "").strip().lower()
            ok, fails, _wl = A.requirements(st["bet"], timing=st["timing"], ratio_min=req["ratio_min"],
                                            horizon_min=req["horizon_days_min"], horizon_max=req["horizon_days_max"],
                                            manip_threshold=thr, who_sells=who,
                                            duplicate=(st["c"]["бумага"], st["c"]["направление"]) in open_keys,
                                            driver_open=drivers.get(drv, 0), max_per_driver=req["max_per_driver"])
            if not ok:
                st["отказ"] = fails
                continue
            st["прошла_разведку"] = True
            passed.append(k)
        return passed

    # ── ступень 2
    def stress(self, keys):
        req = self.cfg["requirements"]
        thr = _manip_threshold()
        ranked = sorted(keys, key=lambda k: -self.ideas[k]["балл_разведки"])
        limit = self.n["stress"]
        stood = []
        for i, k in enumerate(ranked):
            if i >= limit:
                break
            st = self.ideas[k]
            d = dossier(st["c"], st["bet"])
            d["тезис"] = (st.get("разведка") or {}).get("тезис")
            d["факты"] = facts_pack(st["c"], st["mf"], db=self.db, day=self.day)
            rm = str((st.get("модели") or {}).get("разведка") or "")
            gen = family(rm) if "/" in rm else "anthropic"          # П10: семейство автора тезиса (разведки)
            try:
                rev, m1 = self.caller.ask("autopilot_reviewer", "autopilot_reviewer", d, stage="stress", idea=k,
                                          exclude=[gen])
                crit, m2 = self.caller.ask("autopilot_critic", "autopilot_critic", d, stage="stress", idea=k,
                                           exclude=sorted({gen, family(m1)} - {None}))
                sides = [("тезис и проверка звеньев", {"тезис": d["тезис"], "звенья": (rev or {}).get("звенья")}),
                         ("возражение", {"возражение": (crit or {}).get("главное_возражение"),
                                         "уже_в_цене": (crit or {}).get("уже_в_цене")})]
                random.Random(f"{self.day}{k}").shuffle(sides)        # слепота: порядок случаен, авторы скрыты
                jpay = {"тезис": d["тезис"], "бумага": d["бумага"], "направление": d["направление"],
                        "материалы": {chr(65 + j): s[1] for j, s in enumerate(sides)}}
                mj, m3 = self.caller.ask("autopilot_midjudge", "autopilot_midjudge", jpay, stage="stress", idea=k,
                                         exclude=sorted({gen, family(m1), family(m2)} - {None}))
            except BudgetStop as e:
                self.note("стоп бюджета на прочности:", e)
                break
            self.counts["прочность"] += 1
            st["ступень"] = 2
            st["модели"].update({"ревьюер": m1, "критик": m2, "промежуточный_судья": m3})
            st["ревьюер"], st["критик"], st["промсудья"] = rev or {}, crit or {}, mj or {}
            verdict = str((mj or {}).get("вердикт") or "ослаб").strip().lower()
            if verdict not in ("устоял", "ослаб", "разбит"):
                verdict = "ослаб"
            key_gaps = [z for z in ((rev or {}).get("звенья") or [])
                        if z.get("ключевое") and str(z.get("подтверждение")).lower() != "источник"]
            manip = (crit or {}).get("манип_балл")
            manip = float(manip) if isinstance(manip, (int, float)) else None
            comp = composite(st["c"], st["bet"], st["mf"], timing=st["timing"], manip=manip,
                             reviewer_ok=(str((rev or {}).get("вердикт")).upper() == "OK" and not key_gaps))
            st["балл_прочности"] = comp["total"]
            drop = (st["балл_разведки"] - comp["total"]) / st["балл_разведки"] if st["балл_разведки"] else 0
            ok, fails, _ = A.requirements(st["bet"], timing=st["timing"], ratio_min=req["ratio_min"],
                                          horizon_min=req["horizon_days_min"], horizon_max=req["horizon_days_max"],
                                          manip_score=manip, manip_threshold=thr,
                                          who_sells=(st.get("разведка") or {}).get("кто_продаёт"))
            reasons = []
            if key_gaps:
                reasons.append("ключевое звено без подтверждения («нет данных»)")
            if not ok:
                reasons += fails
            if drop > req["score_drop_max"]:
                reasons.append(f"сводный балл упал на {drop:.0%} против разведки")
            st["вердикт_прочности"] = verdict
            st["к_суду"] = verdict == "устоял" and not reasons
            st["почему_не_к_суду"] = reasons if verdict == "устоял" else [f"вердикт «{verdict}»"] + reasons
            if st["к_суду"]:
                stood.append(k)
            # третий кандидат — только если первые два не дали «к суду» и бюджет позволяет (ТЗ: 2, до 3)
            if i + 1 == limit and not stood and limit < self.n["stress_max"]:
                limit += 1
        return stood

    # ── ступень 3
    def court(self, keys):
        ranked = sorted(keys, key=lambda k: -self.ideas[k]["балл_прочности"])
        done = 0
        for k in ranked:
            if done >= self.n["court_max"] or (done >= self.n["court"] and any(
                    self.ideas[x].get("суд", {}).get("исход") == "УСТОЯЛА" for x in ranked)):
                break
            st = self.ideas[k]
            if self.budget.free("court") < 1.0:
                self.note("на суд не хватает денег дня")
                break
            self.court_reached = True
            try:
                res = (self.court_fn or live_court)(self, st, k)
            except BudgetStop as e:
                self.note("стоп бюджета в суде:", e)
                st["суд"] = {"исход": "ОШИБКА_СУДА", "примечание": str(e)}
                break
            except Exception as e:                               # noqa: BLE001 — сбой суда не промотирует идею
                st["суд"] = {"исход": "ОШИБКА_СУДА", "примечание": f"{type(e).__name__}: {e}"}
                done += 1
                continue
            self.counts["суд"] += 1
            st["ступень"] = 3
            st["суд"] = res
            done += 1

    # ── выбор идеи дня
    def decide(self):
        cands = []
        for k, st in self.ideas.items():
            if not st.get("прошла_разведку"):
                continue
            court = st.get("суд") or {}
            if st.get("вердикт_прочности") == "разбит" or court.get("исход") == "РАЗБИТА":
                continue
            bet = dict(st["bet"])
            jp = court.get("вероятность_судьи") if court.get("исход") == "УСТОЯЛА" else None
            if isinstance(jp, (int, float)) and 0 < jp < 1:
                bet["p_суда"] = jp
                bet["p"] = round(float(jp), 4)
                bet["E"] = round(A.expectation(bet["p"], bet["W"], bet["L"], bet["c"]), 6)
            if bet["E"] <= 0:
                st.setdefault("отказ", []).append("ожидание после шанса суда не положительное")
                continue
            court_pass = court.get("исход") == "УСТОЯЛА"
            stage = st["ступень"]
            total = st.get("балл_прочности", st["балл_разведки"])
            if court_pass:
                total = composite(st["c"], bet, st["mf"], timing=st["timing"], manip=(st.get("критик") or {}).get("манип_балл")
                                  if isinstance((st.get("критик") or {}).get("манип_балл"), (int, float)) else None,
                                  reviewer_ok=True, judge_prob=bet.get("p_суда"))["total"]
            grade, word = A.grade(total, stage=stage, court_pass=court_pass, stress_verdict=st.get("вердикт_прочности"))
            tier = 0 if court_pass else (1 if st.get("вердикт_прочности") == "устоял" else 2)
            cands.append((tier, -total, k, bet, grade, word, total))
        cands.sort()
        return cands

    # ── главный цикл
    def run(self):
        cands = self.scan()
        c1, c2 = split_circles(cands, self.cfg)
        circles = [(1, c1), (2, c2 + waitlist_candidates(self)), (3, bench_candidates(self))]
        for num, pool in circles[: self.cfg["ladder"]["max_circles"]]:
            if self.court_reached:
                break
            self.circles_done = num
            passed = self.recon(pool, num) if num < 3 else self.recon_bench(pool)
            if not passed:
                continue
            stood = self.stress(passed)
            if stood:
                self.court(stood)
        return self.decide()

    def recon_bench(self, pool):
        """Круг 3: скамейка — повторно разведку не оплачивает; дешёвая проверка кодом (цена не убежала)."""
        passed = []
        for e in pool:
            k = e["key"]
            if k in self.ideas:
                continue
            c = e["c"]
            mf = self.mf(c["бумага"])
            if not mf:
                continue
            bet = code_bet(c, mf, self.cfg)
            if "брак" in bet:
                continue
            sgn = 1 if c["направление"] == A.LONG else -1
            ran = sgn * (mf["last_close"] / e["цена"] - 1)
            if ran >= self.cfg["ladder"]["bench_price_runaway"] * e["W"]:
                continue
            req = self.cfg["requirements"]
            ok, _f, _ = A.requirements(bet, timing=e["timing"], ratio_min=req["ratio_min"],
                                       horizon_min=req["horizon_days_min"], horizon_max=req["horizon_days_max"],
                                       who_sells=(e.get("разведка") or {}).get("кто_продаёт"))
            if not ok:
                continue
            self.counts["просмотрено"] += 1
            st = {"c": c, "bet": bet, "mf": mf, "timing": e["timing"], "ступень": 1, "круг": 3, "разведка": e.get("разведка"),
                  "модели": {"разведка": "скамейка (без повторной оплаты)"}, "прошла_разведку": True, "со_скамейки": e["дата"]}
            st["балл_разведки"] = composite(c, bet, mf, timing=e["timing"])["total"]
            self.ideas[k] = st
            passed.append(k)
        return passed


# ═════════════════════════════════════════════════ боевые реализации скана и суда
def live_scan(day):
    from orchestrator import event_first as EF
    from orchestrator import run_budget as RB
    free = min(day.budget.scan_cap, day.budget.free("scan"))
    if free <= 0.1:
        raise BudgetStop("нет денег на скан")
    guard = RB.RunBudgetGuard("autopilot", max(0.05, free - 0.05))
    try:
        p = EF.run_event_first(mode="live", k=0, write=True, run_id=f"ap_{day.day}_scan", skip_contour=True,
                               cost_guard=guard, keep_tracks=True)
    finally:
        day.budget.charge("scan", None, guard.spent_usd)
    if p.get("ОСТАНОВ_бюджет"):
        day.note("скан остановлен потолком скана — берём то, что успели (протокол без графа)")
    return p


def live_court(day, st, key):
    from orchestrator import context as _C
    from orchestrator import debate as _D
    from orchestrator.openrouter import LiveClient
    c = st["c"]
    ctx = _C.build_context()
    con = sqlite3.connect(str(_C.DB), timeout=30) if _C.DB.exists() else None
    try:
        sym = c["бумага"]
        if con is not None and sym not in ctx.get("quotes", {}):
            q = _C._quotes(con, sym)
            if q:
                ctx["quotes"][sym] = {"last": q[-1], "n_bars": len(q), "first_date": q[0]["date"], "last_date": q[-1]["date"]}
                ctx["indicators"][sym] = _C._indicators(q)
    finally:
        if con is not None:
            con.close()
    if not (ctx.get("quotes", {}).get(c["бумага"]) or {}).get("last"):
        return {"исход": "ПРОПУСК", "примечание": "нет котировки в базе — суд не проводится (P2#8)"}
    client = GuardedClient(LiveClient(run_id=f"ap_{day.day}_court_{key}", mode="autopilot"), day.budget, key)
    bet = st["bet"]
    дело = {"событие_исток_заголовок": c["событие"], "механизм_по_звеньям": c["звенья"], "порядок_узла": c["порядок"],
            "ожидаемый_полный_ход": c["полный_ход"], "неотыгранный_edge": bet["W"] * (1 if c["направление"] == A.LONG else -1),
            "надёжность_r2": c.get("надёжность"), "лаг_дней": c.get("лаг_дней"),
            "котировка_терминала": (ctx.get("quotes", {}).get(c["бумага"]) or {}).get("last"),
            "ставка_автопилота": dossier(c, bet)["ставка_кодом"],
            "возражение_ступени_2": (st.get("критик") or {}).get("главное_возражение")}
    cand = {"актив": c["бумага"], "направление": c["направление"],
            "тезис": (st.get("разведка") or {}).get("тезис") or c["событие"],
            "дело_каскада": дело, "школа": "каскад",
            "разрешимость": f"цена дойдёт до цели раньше, чем до уровня выхода, и до срока {bet['срок_дней']} торговых дней"}
    d = _D.run_debate(cand, ctx, client, run_id=f"ap_{day.day}_court_{key}")
    v = d.get("вердикт") or {}
    judge = ((d.get("реплики") or {}).get("судья") or {}).get("judgment") or {}
    return {"исход": v.get("исход"), "балл": v.get("средний_балл_рубрики"), "порог": v.get("порог"),
            "вероятность_судьи": v.get("вероятность_судьи"), "кто_против": judge.get("кто_продаёт_нам_и_почему_неправ"),
            "почему_возможность": judge.get("почему_возможность_ещё_существует"), "примечание": v.get("примечание")}


def live_money_seal(day, st):
    """ТЗ: идея прошла денежный суд по действующей процедуре без изменений → дополнительно запечатывается в денежном
    треке, как сейчас. Только для узла денежного трека (ярус A) — тем же путём, что event_first (seal_spec)."""
    if st["c"].get("трек") != "money" or (st.get("суд") or {}).get("исход") != "УСТОЯЛА":
        return None
    from orchestrator import cascade_resolve as CR
    from orchestrator import forecast as FC
    tracks = (day.protocol or {}).get("_треки") or {}
    node = next((s["node"] for s in tracks.get("money", []) if s.get("symbol") == st["c"]["бумага"]), None)
    if node is None:
        return {"запечатано": False, "почему": "узел денежного трека не найден в скане"}
    con = sqlite3.connect(str(DB), timeout=30)
    try:
        spec = CR.seal_spec(node, kind="cascade_money", run_id=f"ap_{day.day}_money", horizon_days=5, con=con,
                            now_dt=day.now)
    finally:
        con.close()
    return {"запечатано": bool(spec and FC.seal_prediction(spec))}


# ═════════════════════════════════════════════════ состояние между днями: скамейка, лист ожидания, заморозка
def _state_path(name, out_dir=None):
    return pathlib.Path(out_dir or OUT) / "state" / f"{name}.json"


def _load_state(name, out_dir=None):
    p = _state_path(name, out_dir)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save_state(name, data, out_dir=None):
    p = _state_path(name, out_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    tmp.replace(p)


def _trading_days_between(a, b):
    d0, d1 = _dt.date.fromisoformat(a), _dt.date.fromisoformat(b)
    n, d = 0, d0
    while d < d1:
        d += _dt.timedelta(days=1)
        if d.isoweekday() <= 5:
            n += 1
    return n


def bench_candidates(day):
    keep = []
    for e in _load_state("bench", day.out_dir):
        if 0 < _trading_days_between(e["дата"], day.day) <= day.cfg["ladder"]["bench_days"]:
            keep.append(e)
    return keep


def waitlist_candidates(day):
    """Лист ожидания: «РАНО» (цена ушла против тезиса). Триггер — цена вернулась к уровню постановки."""
    out = []
    for e in _load_state("waitlist", day.out_dir):
        if _trading_days_between(e["дата"], day.day) > 20:
            continue
        mf = day.mf(e["c"]["бумага"])
        if not mf:
            continue
        sgn = 1 if e["c"]["направление"] == A.LONG else -1
        if sgn * (mf["last_close"] / e["цена"] - 1) >= 0:
            c = dict(e["c"], отыгранность=0.0)
            out.append(c)
    return out


def _frozen(key, journal):
    """Действующее правило: дважды разбитая идея заморожена (не берём снова)."""
    try:
        import autopilot_journal as J
        n = sum(1 for r in J.read(journal) if r.get("тип") == "день" and key in (r.get("разбиты") or []))
    except Exception:                                      # noqa: BLE001
        return False
    return n >= 2


def _manip_threshold():
    try:
        th = yaml.safe_load((ROOT / "config" / "thresholds.yaml").read_text(encoding="utf-8")) or {}
        return float((th.get("manipulation") or {}).get("score_block_threshold", 7.0))
    except (OSError, ValueError):
        return 7.0


def _min_volume():
    try:
        u = yaml.safe_load((ROOT / "config" / "universe.yaml").read_text(encoding="utf-8")) or {}
        return float((u.get("liquidity_filter") or {}).get("min_avg_daily_volume", 100000))
    except (OSError, ValueError):
        return 100000.0


def _false_breakout(mf):
    """Ценовой детектор манипуляции (ложный пробой 20-дневного максимума/минимума с возвратом за последние 3 дня)."""
    c = mf["closes"]
    if len(c) < 25:
        return False
    for i in range(len(c) - 3, len(c)):
        hi, lo = max(c[i - 20:i]), min(c[i - 20:i])
        if (c[i - 1] > hi and c[i] < hi) or (c[i - 1] < lo and c[i] > lo):
            return True
    return False


# ═════════════════════════════════════════════════ карточка
def _pct(x):
    return f"{x * 100:+.0f}%".replace("+-", "−").replace("-", "−")


def _ru_date(iso):
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]
    d = _dt.date.fromisoformat(iso)
    return f"{d.day} {months[d.month - 1]}"


def add_trading_days(day, n):
    d = _dt.date.fromisoformat(day)
    k = 0
    while k < n:
        d += _dt.timedelta(days=1)
        if d.isoweekday() <= 5:
            k += 1
    return d.isoformat()


def open_line(journal=None, day=None):
    import autopilot_journal as J
    bets, _ = J.state(journal)
    opened = [b for b in bets.values() if not b["ставка"].get("shadow") and b["исход"] is None]
    closed = sorted([b for b in bets.values() if not b["ставка"].get("shadow") and b["исход"] is not None],
                    key=lambda b: b["исход"]["дата_выхода"])
    s = f"Открытых ставок: {len(opened)}."
    if closed:
        last = closed[-1]
        o = last["исход"]
        how = {"цель": "дошла до цели", "выход": "сработал выход", "срок": "вышел срок"}[o["исход"]]
        s += f" Последней закрылась {last['ставка']['бумага'].split('.')[0]}: {_pct(o['результат'])}, {how}."
    return s


def card_text(day, pick, ideas, counts, spent, *, words=None, economy=False, journal=None):
    """Карточка дня (ТЗ «Что получает Максим»). Числа — код; фразы — редактор (words) или запасной текст кода."""
    k, bet, grade, word = pick
    st = ideas[k]
    c = st["c"]
    w = words or {}
    sym = c["бумага"].split(".")[0]
    side = "рост" if c["направление"] == A.LONG else "падение"
    end = _ru_date(add_trading_days(day, bet["срок_дней"]))
    lv = bet["уровни_ориентир"]
    court = st.get("суд") or {}
    judge_line = w.get("судья") or (court.get("почему_возможность") if court.get("исход") == "УСТОЯЛА"
                                    else (st.get("промсудья") or {}).get("почему_возражение_не_разбило")
                                    or "судья не проверял")
    objection = w.get("возражение") or (st.get("критик") or {}).get("главное_возражение") or "критик не привлекался (идея прошла только разведку)"
    unknown = w.get("неизвестно") or (st.get("разведка") or {}).get("неизвестно") or ["нет данных"]
    if isinstance(unknown, str):
        unknown = [unknown]
    why = w.get("почему") or (st.get("разведка") or {}).get("тезис") or c["событие"]
    what = w.get("что_за_бумага") or "нет данных о компании"
    lines = [
        f"Идея дня, {_ru_date(day)}. Оценка: {grade} из 10, {word}.",
        "",
        f"Что: ставка на {side} {sym} ({what}). Срок до {end}.",
        f"Почему: {why}",
        f"Ставка: шанс около {bet['p'] * 100:.0f}%. Выигрыш {_pct(bet['W'])}, потеря {_pct(-bet['L'])}. "
        f"Выигрыш больше потери в {str(round(bet['отношение'], 1)).replace('.', ',')} раза.",
        f"Выход: цена {'ниже' if c['направление'] == A.LONG else 'выше'} ${lv['выход']:.2f} или тезис не сработал до {end}.",
        f"Главное возражение: {objection} Судья: {judge_line}",
        "Чего не знаем: " + "; ".join(str(x) for x in unknown[:2]) + ".",
        f"Как искал: просмотрено {counts['просмотрено']} кандидатов, {counts['разведка']} изучено, "
        f"{counts['прочность']} проверены на прочность, {counts['суд']} дошли до суда. Потрачено ${spent:.0f}.",
        "",
        f"Записано на бумагу по цене закрытия {_ru_date(day)}. Делать ничего не нужно.",
        "Не согласен — ответь «против» и одной фразой почему. Ответ пойдёт в сверку.",
    ]
    if economy:
        lines.append("Экономный режим: израсходовано больше 80% месячного бюджета на модели.")
    lines += ["", open_line(journal, day), FRAME]
    return "\n".join(lines)


def no_bet_text(day, counts, closest, reason, journal=None):
    s = (f"Идея дня, {_ru_date(day)}: ставки нет. Просмотрено {counts['просмотрено']} кандидатов, "
         f"изучено {counts['разведка']}.\n")
    s += (f"Ближе всех была {closest.split('_')[0].split('.')[0]}: {reason}.\n" if closest else
          "Ни один кандидат не дошёл до расчёта ставки.\n")
    s += "Ставка с отрицательным ожиданием не записывается даже на бумагу.\n" + open_line(journal, day) + "\n" + FRAME
    return s


def narrow_search_line(journal=None, cfg=None, day=None):
    """ТЗ: «если дней без ставки больше трёх за десять торговых — сообщить, что поиск слишком узкий, и предложить
    расширить источники; смягчать требования запрещено». Считается по журналу (включая текущий день, если записан)."""
    import autopilot_journal as J
    cfg = cfg or load_cfg()
    w = cfg.get("watch") or {}
    _, days = J.state(journal)
    last = [days[d] for d in sorted(days)[-int(w.get("narrow_search_window", 10)):]]
    n = sum(1 for d in last if d.get("статус") == "без ставки")
    if n <= int(w.get("narrow_search_days", 3)):
        return None
    return (f"Дней без ставки за последние {len(last)} торговых: {n}. Поиск слишком узкий: требования не смягчаю, "
            "предлагаю расширить источники — больше событий в скан, длинные темы полки, бумаги «в зоне» режима распродажи.")


def failure_text(day, reason):
    return (f"Идея дня, {_ru_date(day)}: сбой, идеи нет. Причина: {reason}. День записан как сбой, а не как «нет идей».\n"
            + FRAME)


def lint_card(text, max_len):
    """Линтер карточки: длина, рамка, без эмодзи и служебных идентификаторов, без «покупай»."""
    problems = []
    if len(text) > max_len:
        problems.append(f"длина {len(text)} > {max_len}")
    if FRAME not in text:
        problems.append("нет строки-рамки")
    if re.search(r"[\U0001F300-\U0001FAFF☀-➿]", text):
        problems.append("эмодзи")
    if re.search(r"\b(ap_|ef_|s_\d|rec_hash|None|null)\b", text):
        problems.append("служебные идентификаторы")
    if re.search(r"\bпокупа(й|йте)\b", text, re.I):
        problems.append("призыв «покупай»")
    return problems


def _trim(text, max_len):
    if len(text) <= max_len:
        return text
    lines = text.split("\n")
    for key in ("Чего не знаем:", "Главное возражение:", "Почему:"):
        for i, ln in enumerate(lines):
            if ln.startswith(key) and len("\n".join(lines)) > max_len:
                over = len("\n".join(lines)) - max_len
                lines[i] = ln[: max(len(key) + 20, len(ln) - over - 1)].rstrip() + "…"
    return "\n".join(lines)[:max_len]


# ═════════════════════════════════════════════════ запись дня
def section8(st, bet, grade, word):
    """Полный разбор из 13 полей §8 — в журнал целиком (в Telegram — по команде)."""
    c = st["c"]
    court = st.get("суд") or {}
    return {
        "1_актив_направление_инструмент": f"{c['бумага']} {c['направление']}, акции/фонд, бумажная ставка",
        "2_цепочка": [c["событие"]] + list(c["звенья"]),
        "3_вероятность": {"шанс_кода": st["bet"]["p"], "шанс_суда": bet.get("p_суда"),
                          "калибровка": "новый трек — калибровка копится в журнале автопилота"},
        "4_сценарии": {"выигрыш": bet["W"], "потеря": bet["L"], "издержки": bet["c"], "ожидание": bet["E"],
                       "отношение": bet["отношение"]},
        "5_отыгранность": {"доля": bet["отыгранность"], "тайминг": st["timing"]},
        "6_кто_продаёт": (st.get("разведка") or {}).get("кто_продаёт") or court.get("кто_против") or "нет данных",
        "7_манипуляции": {"балл_критика": (st.get("критик") or {}).get("манип_балл"),
                          "ценовой_детектор": st["timing"] == A.TRAP},
        "8_риск": "бумага, $500 на идею; выход по правилу кода",
        "9_балл": {"оценка": grade, "слово": word, "разведка": st.get("балл_разведки"), "прочность": st.get("балл_прочности"),
                   "критик": (st.get("критик") or {}).get("главное_возражение"),
                   "судья": court or st.get("промсудья")},
        "10_источники": [n.get("адрес") for n in ((st.get("ревьюер") or {}).get("звенья") or []) if n.get("адрес")],
        "11_что_неизвестно": (st.get("разведка") or {}).get("неизвестно") or ["нет данных"],
        "12_инвалидация": (st.get("разведка") or {}).get("что_опровергнет") or "нет данных",
        "13_рамка": FRAME,
    }


def bet_record(day, k, st, bet, grade, word, *, shadow, budget, models, circle):
    import autopilot_journal as J
    c = st["c"]
    return {"id": J.bet_id(day, c["бумага"], c["направление"], shadow=shadow), "ключ": k, "дата": day,
            "бумага": c["бумага"], "направление": c["направление"], "W": bet["W"], "L": bet["L"], "c": bet["c"],
            "p": bet["p"], "p_кода": st["bet"]["p"], "p_суда": bet.get("p_суда"), "E": bet["E"],
            "отношение": bet["отношение"], "срок_дней": bet["срок_дней"], "оценка": grade, "слово": word,
            "ступень": st["ступень"], "круг": circle, "порядок_каскада": c["порядок"], "событие": c["событие"],
            "цепочка": c["звенья"], "макродрайвер": (st.get("разведка") or {}).get("макродрайвер"),
            "главное_возражение": (st.get("критик") or {}).get("главное_возражение"),
            "вердикт_прочности": st.get("вердикт_прочности"), "суд": st.get("суд"),
            "потрачено_usd": round(budget.by_idea.get(k, 0.0), 4), "модели": st.get("модели") or models,
            "уровни_ориентир": bet["уровни_ориентир"], "издержки_оценены": bet.get("издержки_оценены"),
            "отчёт_§8": section8(st, bet, grade, word), "shadow": shadow, "ts": budget_ts(budget)}


def budget_ts(budget):
    """Время печати = момент решения дня (в боевом режиме — сейчас; в ретро-проверке — утро исторического дня)."""
    return getattr(budget, "now_iso", None) or _now().isoformat(timespec="seconds")


def run_day(day=None, *, cfg=None, llm=None, budget=None, scan_fn=None, court_fn=None, fetch=None, journal=None,
            out_dir=None, seal=True, card_words_fn=None, money_seal_fn=None, now=None, log=print):
    """Один день автопилота. Всегда заканчивается записью: ставка / без ставки / сбой (сбой не маскируется)."""
    import autopilot_journal as J
    cfg = cfg or load_cfg()
    explicit_now = now is not None                 # ретро-проверка/тест: печать датируется историческим утром
    now = now or _now()
    day = day or now.date().isoformat()
    out = pathlib.Path(out_dir or OUT) / day
    result = {"дата": day, "начато": now.isoformat(timespec="seconds")}
    if not is_trading_day(day, cfg):
        result["статус"] = "не торговый день"
        return result
    _, days = J.state(journal)
    if day in days:
        result["статус"] = "день уже записан"
        result["запись"] = days[day]
        return result
    try:
        budget = budget or Budget(cfg, day)
        budget.now_iso = now.isoformat(timespec="seconds") if explicit_now else None
        caller = Caller(budget, llm or live_llm, day)
        open_b = [b["ставка"] for b in J.open_bets(journal)]
        D = Day(day, cfg, budget, caller, fetch=fetch, scan_fn=scan_fn, court_fn=court_fn, journal=journal,
                out_dir=out_dir, open_bets=open_b, now=now, seal=seal, money_seal_fn=money_seal_fn)
        ranked = D.run()
    except Exception as e:                                       # noqa: BLE001 — сбой не маскируем
        reason = f"{type(e).__name__}: {e}"
        result.update(статус="сбой", причина=reason, трасса=traceback.format_exc()[-2000:])
        text = failure_text(day, _human_failure(e))
        if seal:
            J.seal_day(day, "сбой", path=journal, причина=reason, ts=budget_ts(budget))
            _write_card(out, {"дата": day, "статус": "сбой", "текст": text, "ставка": None})
        _write(out / "day.json", result)
        return result

    result["счёт"] = D.counts
    result["кругов"] = D.circles_done
    result["журнал_хода"] = D.log
    result["идеи"] = {k: _brief(st) for k, st in D.ideas.items()}
    broken = [k for k, st in D.ideas.items()
              if st.get("вердикт_прочности") == "разбит" or (st.get("суд") or {}).get("исход") == "РАЗБИТА"]
    # бенч и лист ожидания — на следующие дни
    bench = [e for e in _load_state("bench", out_dir) if _trading_days_between(e["дата"], day) <= cfg["ladder"]["bench_days"]]
    wait = [e for e in _load_state("waitlist", out_dir) if _trading_days_between(e["дата"], day) <= 20]
    picked = ranked[0] if ranked else None
    for k, st in D.ideas.items():
        if st.get("лист_ожидания") and st.get("mf") and not any(w["key"] == k for w in wait):
            wait.append({"key": k, "дата": day, "c": st["c"], "цена": st["mf"]["last_close"]})
        if st.get("прошла_разведку") and (not picked or picked[2] != k) and not st.get("со_скамейки") \
                and k not in broken and not any(b["key"] == k for b in bench):
            bench.append({"key": k, "дата": day, "c": st["c"], "цена": st["mf"]["last_close"], "W": st["bet"]["W"],
                          "timing": st["timing"], "разведка": st.get("разведка")})
    _save_state("bench", bench, out_dir)
    _save_state("waitlist", wait, out_dir)

    if not picked:
        closest, reason = _closest(D.ideas)
        text = no_bet_text(day, D.counts, closest, reason, journal)
        result.update(статус="без ставки", ближе_всех=closest, почему=reason, бюджет=budget.summary())
        if seal:
            J.seal_day(day, "без ставки", path=journal, ts=budget_ts(budget), счёт=D.counts, ближе_всех=closest, почему=reason,
                       потрачено_usd=round(budget.spent_day, 4), разбиты=broken, кругов=D.circles_done)
            narrow = narrow_search_line(journal, cfg)
            if narrow:
                text = text.replace(FRAME, narrow + "\n" + FRAME)
                result["узкий_поиск"] = narrow
            _write_card(out, {"дата": day, "статус": "без ставки", "текст": text, "ставка": None})
        result["карточка"] = text
        _write(out / "day.json", result)
        return result

    tier, _neg, k, bet, grade, word, total = picked
    st = D.ideas[k]
    words = None
    try:
        words = (card_words_fn or _card_words)(D, st, bet)
    except BudgetStop as e:
        D.note("карточка без редактора (бюджет):", e)
    except Exception as e:                                       # noqa: BLE001 — запасной текст кода
        D.note("карточка без редактора:", type(e).__name__, e)
    rec = bet_record(day, k, st, bet, grade, word, shadow=False, budget=budget, models=caller.models_used,
                     circle=st["круг"])
    text = _trim(card_text(day, (k, bet, grade, word), D.ideas, D.counts, budget.spent_day, words=words,
                           economy=budget.economy, journal=journal), cfg["card"]["max_len"])
    problems = lint_card(text, cfg["card"]["max_len"])
    if problems and words:
        text = _trim(card_text(day, (k, bet, grade, word), D.ideas, D.counts, budget.spent_day, words=None,
                               economy=budget.economy, journal=journal), cfg["card"]["max_len"])
        problems = lint_card(text, cfg["card"]["max_len"])
    result.update(статус="ставка", ставка=rec["id"], оценка=grade, слово=word, линт=problems, бюджет=budget.summary())
    if seal:
        sealed = J.seal_bet(rec, path=journal)                   # СНАЧАЛА печать, ПОТОМ карточка (ТЗ)
        for k2, st2 in D.ideas.items():                          # тени: прошли разведку, не выбраны
            if k2 == k or not st2.get("прошла_разведку"):
                continue
            b2 = dict(st2["bet"])
            g2, w2 = A.grade(st2.get("балл_прочности", st2["балл_разведки"]), stage=st2["ступень"],
                             court_pass=(st2.get("суд") or {}).get("исход") == "УСТОЯЛА",
                             stress_verdict=st2.get("вердикт_прочности"))
            try:
                J.seal_bet(bet_record(day, k2, st2, b2, g2, w2, shadow=True, budget=budget, models=caller.models_used,
                                      circle=st2["круг"]), path=journal)
            except ValueError as e:
                D.note("тень не записана:", e)
        money = (money_seal_fn or live_money_seal)(D, st)
        J.seal_day(day, "ставка", path=journal, ts=budget_ts(budget), ставка=rec["id"], hash=sealed[J.HASH], счёт=D.counts,
                   потрачено_usd=round(budget.spent_day, 4), разбиты=broken, кругов=D.circles_done,
                   денежный_трек=money)
        _write_card(out, {"дата": day, "статус": "ставка", "текст": text, "ставка": rec["id"], "линт": problems})
    result["карточка"] = text
    result["журнал_хода"] = D.log
    _write(out / "day.json", result)
    return result


def _card_words(D, st, bet):
    d = dossier(st["c"], bet)
    d.update({"тезис": (st.get("разведка") or {}).get("тезис"),
              "возражение_критика": (st.get("критик") or {}).get("главное_возражение"),
              "промежуточный_судья": (st.get("промсудья") or {}).get("почему_возражение_не_разбило"),
              "суд": {k: v for k, v in (st.get("суд") or {}).items() if k in ("исход", "почему_возможность", "кто_против")},
              "неизвестно": (st.get("разведка") or {}).get("неизвестно"),
              "компания": facts_pack(st["c"], st["mf"], db=D.db, day=D.day).get("компания")})
    words, _m = D.caller.ask("autopilot_card", "autopilot_card", d, stage="card", idea=None)
    if not isinstance(words, dict):
        return None
    for key in list(words):                                       # П8: числа в фразах редактора не допускаются
        v = words[key]
        if isinstance(v, str) and re.search(r"\d", v):
            words[key] = re.sub(r"\s*\S*\d\S*", "", v).strip() or None
        if isinstance(v, list):
            words[key] = [x for x in v if isinstance(x, str) and not re.search(r"\d", x)] or None
    return {k: v for k, v in words.items() if v}


def _closest(ideas):
    best, why, rank = None, None, -1
    for k, st in ideas.items():
        r = st.get("ступень", 0) * 10 + (1 if st.get("bet") and "брак" not in st["bet"] else 0)
        if r > rank:
            rank, best = r, k
            fails = st.get("отказ") or st.get("почему_не_к_суду") or []
            why = "; ".join(fails[:2]) if fails else "не прошла требования"
    return best, why


def _brief(st):
    b = st.get("bet") or {}
    return {"ступень": st.get("ступень"), "круг": st.get("круг"), "отказ": st.get("отказ"),
            "ставка": {k: b.get(k) for k in ("W", "L", "p", "E", "отношение", "срок_дней")} if b else None,
            "тайминг": st.get("timing"), "балл_разведки": st.get("балл_разведки"),
            "балл_прочности": st.get("балл_прочности"), "вердикт_прочности": st.get("вердикт_прочности"),
            "суд": (st.get("суд") or {}).get("исход"), "событие": st["c"].get("событие"), "порядок": st["c"].get("порядок")}


def _human_failure(e):
    if isinstance(e, BudgetStop):
        return f"не хватило денег: {e}"
    s = str(e)
    if "OPENROUTER" in s or "модели роли" in s:
        return "модели недоступны"
    if "database" in s.lower() or "sqlite" in s.lower():
        return "база данных недоступна"
    return f"внутренняя ошибка ({type(e).__name__})"


def _write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)


def _write_card(out, card):
    card["готово_utc"] = _now().isoformat(timespec="seconds")
    _write(out / "card.json", card)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--day")
    ap.add_argument("--dry", action="store_true", help="без печати в журнал и без карточки")
    a = ap.parse_args(argv)
    r = run_day(a.day, seal=not a.dry)
    print(json.dumps({k: v for k, v in r.items() if k not in ("идеи", "трасса")}, ensure_ascii=False, indent=1, default=str))
    return 0 if r.get("статус") in ("ставка", "без ставки", "не торговый день", "день уже записан") else 2


if __name__ == "__main__":
    sys.exit(main())
