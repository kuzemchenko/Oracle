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
import os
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


def trading_days_left(day, cfg):
    """Торговые дни месяца с day включительно до конца месяца (праздники NYSE — из config/autopilot.yaml)."""
    d0 = _dt.date.fromisoformat(day)
    d, n = d0, 0
    while d.month == d0.month:
        if is_trading_day(d.isoformat(), cfg):
            n += 1
        d += _dt.timedelta(days=1)
    return n


# ═════════════════════════════════════════════════ деньги: три потолка + резерв под суд
class BudgetStop(Exception):
    """Потолок достигнут — вызова нет (ТЗ «Деньги»). budget_stop — признак для клиента моделей: это не сбой сети."""
    budget_stop = True


class Budget:
    """Три потолка (идея / день / месяц) + резерв под суд. Проверка — ДО каждой HTTP-попытки по ВЕРХНЕЙ границе её
    цены; попытка сначала РЕЗЕРВИРУЕТСЯ на диске (reserve_<день>.jsonl), резерв снимается только при известной цене
    (ревью Codex р.4: обрыв после отправки не должен терять деньги). После перезапуска траты дня = известные цены из
    journal/costs.jsonl + неснятые резервы. Месяц — свой потолок автопилота и потолок моделей проекта; чужие траты
    дочитываются перед каждой проверкой. Дневной потолок и режим дня (обычный / экономный / только поиск) — утром:
    остаток месячного бюджета автопилота ÷ оставшиеся торговые дни месяца, не больше $25 (решение Максима 08.12)."""

    def __init__(self, cfg, day, *, costs_log=None, limits=None, month_total=None, spent_day=None, spent_month_ap=None,
                 reserve_path=None):
        self.cfg = cfg
        m = cfg["money"]
        self.day = day
        lim = limits
        if lim is None:
            from mathlib import limits as L
            lim = L.load_limits()
        self.tokens_month_cap = float(lim["budget"]["tokens_usd_month"])
        self.mode_cap = float((lim.get("per_run_token_budget_usd") or {}).get("autopilot", m["day_cap_max_usd"]))
        self.costs_path = pathlib.Path(costs_log or COSTS)
        self.reserve_path = pathlib.Path(reserve_path) if reserve_path else None
        self.clock_check = False                 # боевой день: при смене UTC-суток платные попытки прекращаются
        self._offset = None
        by_idea, by_stage = {}, {}
        if month_total is None or spent_day is None or spent_month_ap is None:
            # ИСТОЧНИК ПРАВДЫ трат автопилота — файлы попыток reserve_<день>.jsonl (ревью Codex р.5): каждая HTTP-
            # попытка там ровно один раз — по цене, если она известна, иначе по зарезервированной границе. Строки
            # автопилота в journal/costs.jsonl для лимитов не суммируются (иначе двойной счёт или потеря при обрыве).
            other, self._offset = self._other_costs(self.costs_path, day[:7])
            ap_day, ap_month, by_idea, by_stage = self._reserves_month()
            month_total = other + ap_month if month_total is None else month_total
            spent_day = ap_day if spent_day is None else spent_day
            spent_month_ap = ap_month if spent_month_ap is None else spent_month_ap
        self.spent_day = float(spent_day)
        self.month_other = float(month_total) - float(spent_month_ap)   # траты проекта БЕЗ автопилота
        self.month_ap0 = float(spent_month_ap) - float(spent_day)         # автопилот за прошлые дни месяца
        self.month_cap = float(m["month_cap_usd"])
        self.days_left = trading_days_left(day, cfg)
        self.scan_cap = float(m["scan_cap_usd"])
        self.margin = float(m["per_call_margin_usd"])
        self.by_idea = dict(by_idea)
        self.by_stage = dict(by_stage)
        self.log = []
        self._apply_mode()

    def _apply_mode(self, upcoming=0.0):
        """Дневной потолок и режим дня (решение Максима 08.12): остаток месячного бюджета автопилота (без трат
        сегодняшнего дня) ÷ оставшиеся торговые дни месяца, включая сегодня; не больше $25 и не больше потолка режима
        из limits.yaml. Траты сегодняшнего дня потолок не меняют — он пересчитывается только утром следующего дня.
        $12 и выше — обычный режим; от $6 до $12 — экономный; ниже $6 — только скан и разведка.
        Аргумент upcoming оставлен для совместимости вызовов: режим от предстоящей попытки больше не зависит."""
        m = self.cfg["money"]
        econ, only = m["economy"], m["scan_only"]
        left = max(0.0, self.month_cap - self.month_ap0)
        self.day_cap_plan = round(left / max(1, self.days_left), 4)
        self.day_cap = round(min(float(m["day_cap_max_usd"]), self.mode_cap, self.day_cap_plan), 4)
        if self.day_cap < float(only["below_usd"]):
            self.mode = "только_поиск"
        elif self.day_cap < float(econ["below_usd"]):
            self.mode = "экономный"
        else:
            self.mode = "обычный"
        self.economy = self.mode == "экономный"
        self.scan_only = self.mode == "только_поиск"
        if self.scan_only:
            self.court_cap, reserve = 0.0, 0.0
        elif self.economy:
            self.court_cap, reserve = float(econ["court_cap_usd"]), float(econ["court_reserve_usd"])
        else:
            self.court_cap, reserve = float(m["idea_caps_usd"]["court"]), float(m["court_reserve_usd"])
        self.reserve = min(reserve, self.court_cap, self.day_cap)
        self.idea_caps = dict(m["idea_caps_usd"], court=self.court_cap)

    @staticmethod
    def _other_costs(path, month):
        """Траты месяца ДРУГИХ режимов (не автопилота) из журнала трат; смещение — после последней полной строки."""
        tot, offset = 0.0, 0
        p = pathlib.Path(path)
        if p.exists():
            with open(p, "rb") as f:
                data = f.read()
            end = data.rfind(b"\n") + 1
            offset = end
            for ln in data[:end].decode("utf-8", "ignore").splitlines():
                try:
                    r = json.loads(ln)
                except ValueError:
                    continue
                if r.get("mode") == "mock" or not str(r.get("ts", "")).startswith(month):
                    continue
                if str(r.get("run_id") or "").startswith("ap_"):
                    continue
                tot += float(r.get("cost_usd") or 0)
        return tot, offset

    @staticmethod
    def _read_attempts(path):
        """{id: {usd, цена, ступень, идея}} из файла попыток; неполная последняя строка игнорируется. Существующий,
        но нечитаемый файл или битая ПОЛНАЯ строка — стоп платных вызовов (ревью Codex р.6: иначе бюджет обнулялся)."""
        att = {}
        p = pathlib.Path(path)
        if not p.exists():
            return att
        try:
            data = p.read_bytes()
        except OSError as e:
            raise BudgetStop(f"файл попыток {p.name} не читается ({type(e).__name__}) — траты дня неизвестны") from e
        end = data.rfind(b"\n") + 1
        for ln in data[:end].decode("utf-8").split("\n"):
            if not ln.strip():
                continue
            try:
                r = json.loads(ln)
            except ValueError as e:
                raise BudgetStop(f"файл попыток {p.name} повреждён — траты дня неизвестны") from e
            a = att.setdefault(r["id"], {})
            if r.get("снят"):
                a["цена"] = float(r["цена"])
            else:
                a.update(usd=float(r["usd"]), ступень=r.get("ступень"), идея=r.get("идея"))
        return att

    def _reserves_month(self):
        """Траты автопилота: сегодня (по ступеням и идеям) и за месяц — по всем файлам попыток месяца."""
        if not self.reserve_path:
            return 0.0, 0.0, {}, {}
        day_t = month_t = 0.0
        by_idea, by_stage = {}, {}
        d = self.reserve_path.parent
        try:
            names = os.listdir(d) if d.exists() else []
        except OSError as e:
            raise BudgetStop(f"папка файлов попыток не читается ({type(e).__name__}) — траты неизвестны") from e
        files = sorted(d / n for n in names if n.startswith(f"reserve_{self.day[:7]}-") and n.endswith(".jsonl"))
        for f in files:
            for a in self._read_attempts(f).values():
                if "usd" not in a:
                    continue
                v = a.get("цена", a["usd"])
                month_t += v
                if f.name == self.reserve_path.name:
                    day_t += v
                    by_stage[a["ступень"]] = by_stage.get(a["ступень"], 0.0) + v
                    if a.get("идея"):
                        by_idea[a["идея"]] = by_idea.get(a["идея"], 0.0) + v
        return day_t, month_t, by_idea, by_stage

    def _persist(self, rec):
        """Дозапись в файл попыток под локом; оборванный хвост (неполная строка) сначала снимается — эта попытка ещё
        не была отправлена (резерв пишется ДО запроса), а неполное снятие резерва оставляет резерв в силе."""
        if not self.reserve_path:
            return
        import fcntl
        self.reserve_path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(self.reserve_path) + ".lock", "a", encoding="utf-8") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                if self.reserve_path.exists():
                    data = self.reserve_path.read_bytes()
                    if data and not data.endswith(b"\n"):
                        with open(self.reserve_path, "r+b") as f:
                            f.truncate(data.rfind(b"\n") + 1)
                with open(self.reserve_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)

    def reserve_attempt(self, stage, idea, est):
        """Проверка всех потолков → резерв верхней границы попытки (на диск ДО отправки запроса)."""
        self.check(stage, idea, est)
        import uuid
        rid = uuid.uuid4().hex
        self._persist({"id": rid, "ts": _now().isoformat(timespec="seconds"), "ступень": stage, "идея": idea,
                       "usd": round(float(est), 6)})
        self.charge(stage, idea, None, est=est)
        return {"id": rid, "est": float(est), "stage": stage, "idea": idea}

    def settle_attempt(self, token, cost):
        """Известна цена — СНАЧАЛА долговечная запись цены по id попытки, потом поправка в памяти. Неизвестна —
        резерв остаётся тратой."""
        if token is None or not isinstance(cost, (int, float)):
            return
        self._persist({"id": token["id"], "снят": True, "цена": float(cost)})
        delta = float(cost) - token["est"]
        self.spent_day += delta
        self.by_stage[token["stage"]] = self.by_stage.get(token["stage"], 0.0) + delta
        if token["idea"]:
            self.by_idea[token["idea"]] = self.by_idea.get(token["idea"], 0.0) + delta
        self.log.append({"ступень": token["stage"], "идея": token["idea"], "usd": round(delta, 6), "поправка": True})
        self._apply_mode()

    def _day_room(self, stage):
        return self.day_cap - (0.0 if stage in ("court", "card") else self.reserve) - self.spent_day

    def available(self, stage, idea=None):
        self.refresh()
        room = [self._day_room(stage), self.month_cap - self.month_ap0 - self.spent_day,
                self.tokens_month_cap - self.month_other - self.month_ap0 - self.spent_day]
        cap = self.idea_caps.get(stage)
        if idea and cap is not None:
            room.append(cap - self.by_idea.get(idea, 0.0))
        if stage == "scan":
            room.append(self.scan_cap - self.by_stage.get("scan", 0.0))
        return round(min(room), 6)

    def free(self, stage):
        return round(self._day_room(stage), 6)

    def refresh(self):
        """Чужие траты месяца, записанные после старта: дочитываем журнал трат с прошлой границы ПОЛНЫХ строк."""
        if self._offset is None:
            return
        if self._offset == 0 and not self.costs_path.exists():
            return                                   # журнала трат нет и не было — чужих трат нет
        try:
            with open(self.costs_path, "rb") as f:
                f.seek(self._offset)
                chunk = f.read()
        except OSError as e:
            raise BudgetStop(f"журнал трат не дочитан ({type(e).__name__}) — месячный остаток неизвестен") from e
        end = chunk.rfind(b"\n") + 1
        if end <= 0:
            return
        self._offset += end
        for ln in chunk[:end].decode("utf-8", "ignore").splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            rid = str(r.get("run_id") or "")
            if r.get("mode") == "mock" or rid.startswith("ap_") or not str(r.get("ts", "")).startswith(self.day[:7]):
                continue
            self.month_other += float(r.get("cost_usd") or 0)

    def check(self, stage, idea, est):
        if self.clock_check:
            n = _now()
            if n.date().isoformat() != self.day or (n.hour, n.minute) >= (23, 50):
                raise BudgetStop(f"день {self.day} закрыт для платных попыток (UTC 23:50 и позже) — без перехода суток")
        self.refresh()
        est = float(est)
        self._apply_mode(upcoming=est)           # режим — с учётом предстоящего резерва этой попытки
        if est > self._day_room(stage):
            raise BudgetStop(f"дневной потолок ${self.day_cap:.2f} (потрачено ${self.spent_day:.2f}, резерв под суд "
                             f"${self.reserve:.2f}, верхняя граница вызова ${est:.2f}) — ступень {stage}")
        cap = self.idea_caps.get(stage) if stage != "card" else self.idea_caps.get("court")
        if idea and cap is not None and self.by_idea.get(idea, 0.0) + est > cap:
            raise BudgetStop(f"потолок на идею ${cap} (ступень {stage}, идея {idea})")
        if self.month_ap0 + self.spent_day + est > self.month_cap:
            raise BudgetStop(f"месячный потолок автопилота ${self.month_cap}")
        if self.month_other + self.month_ap0 + self.spent_day + est > self.tokens_month_cap:
            raise BudgetStop(f"месячный потолок моделей проекта ${self.tokens_month_cap} (limits.yaml)")
        if stage == "scan" and self.by_stage.get("scan", 0.0) + est > self.scan_cap:
            raise BudgetStop(f"потолок скана ${self.scan_cap}")

    def charge(self, stage, idea, cost, est=None):
        if isinstance(cost, (int, float)):
            c = float(cost)
        else:
            c = float(est if est is not None else self.margin)   # без цены — верхняя граница, не ноль
        self.spent_day += c
        self.by_stage[stage] = self.by_stage.get(stage, 0.0) + c
        if idea:
            self.by_idea[idea] = self.by_idea.get(idea, 0.0) + c
        self.log.append({"ступень": stage, "идея": idea, "usd": round(c, 6)})
        return c

    def summary(self):
        by = {k: round(v, 4) for k, v in self.by_stage.items()}   # включая восстановленные после рестарта
        return {"потрачено_за_день": round(self.spent_day, 4), "потолок_дня": self.day_cap, "резерв_суда": self.reserve,
                "экономный_режим": self.economy, "режим_дня": self.mode, "торговых_дней_осталось": self.days_left,
                "месячный_бюджет_автопилота": self.month_cap, "по_ступеням": by,
                "по_идеям": {k: round(v, 4) for k, v in self.by_idea.items()}}


# ═════════════════════════════════════════════════ верхняя оценка цены вызова (по каталогу OpenRouter)
FALLBACK_PRICE = (15e-6, 75e-6)
DEFAULT_FAILED_ATTEMPT_USD = 0.6         # неудачная попытка без цены в журнале трат — считается платной          # $/токен вход/выход, если модели нет в каталоге — заведомо дороже реальных
COURT_MAX_TOKENS = 16000                 # жёсткий лимит ответа ролей суда в автопилоте (типичный ответ — 1–3 тыс.)
DEFAULT_MAX_TOKENS = 16000


def model_prices(out_dir=None, refresh=True):
    """Цены моделей ($/токен) из каталога OpenRouter, кэш на день в reports/autopilot/state/prices.json."""
    path = _state_path("prices", out_dir)
    today = _now().date().isoformat()
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cache = {}
    if cache.get("дата") == today or not refresh:
        return cache.get("цены") or {}
    try:
        import urllib.request
        with urllib.request.urlopen(urllib.request.Request("https://openrouter.ai/api/v1/models",
                                                           headers={"User-Agent": "oracle/1.0"}), timeout=30) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))["data"]
        prices = {m["id"]: [float(m["pricing"].get("prompt") or 0), float(m["pricing"].get("completion") or 0)]
                  for m in data if m.get("pricing")}
        _save_state("prices", {"дата": today, "цены": prices}, out_dir)
        return prices
    except Exception:                                        # noqa: BLE001 — каталог недоступен: старый кэш или запасная цена
        return cache.get("цены") or {}


def _spare_prices():
    """Запасные цены из config/autopilot.yaml ($/млн → $/токен) — на холодный старт без каталога и кэша."""
    try:
        raw = (load_cfg().get("prices_fallback_usd_per_mtok") or {})
        return {m: [float(v[0]) / 1e6, float(v[1]) / 1e6] for m, v in raw.items()}
    except Exception:                                         # noqa: BLE001
        return {}


def call_bound(role, system, user, exclude=None, *, models=None, prices=None, max_tokens=None, model=None):
    """Верхняя граница цены ОДНОГО вызова: (байты ввода × цена входа + лимит ответа × цена выхода) × 1.15.
    Байты UTF-8 — не меньше числа токенов (токен ≥ 1 байта), поэтому это граница, а не оценка (ревью Codex р.2).
    model — конкретная модель попытки; без неё — худшая по цепочке роли после П10-исключений."""
    from orchestrator import openrouter as O
    cfg = O.resolve_role(role, models)
    chain = [model] if model else O.filtered_chain(cfg, exclude, models)
    out_tok = int(max_tokens or cfg.get("max_tokens") or DEFAULT_MAX_TOKENS)
    in_tok = len(system.encode("utf-8")) + len(user.encode("utf-8"))
    prices = prices or {}
    spare = _spare_prices()
    worst = 0.0
    for m in chain:
        pin, pout = prices.get(m) or spare.get(m) or FALLBACK_PRICE
        worst = max(worst, in_tok * pin + out_tok * pout)
    return round(worst * 1.15, 6)


class StageGuard:
    """Страж ступени для LiveClient (cost_guard). before() — один раз на модель: лимит ответа роли (в копии назначений
    моделей клиента) и верхняя граница цены попытки. attempt_start() — перед КАЖДОЙ HTTP-попыткой (и повтором):
    все потолки + резерв на диск. attempt_done() — известная цена заменяет резерв; неизвестная — резерв остаётся.
    Для скана отказ = RunBudgetExceeded: event_first штатно останавливается с пометкой «ОСТАНОВ»."""

    def __init__(self, budget, stage, idea, *, prices=None, estimate=None, scan=False):
        self.budget, self.stage, self.idea = budget, stage, idea
        self.prices, self.estimate, self.scan = prices, estimate, scan
        self.est = budget.margin
        self.spent_usd = 0.0
        self.calls = 0                       # поля, которые читает протокол event_first
        self.unaccounted_calls = 0
        self.estimated_usd = 0.0
        self.mode = "autopilot"
        self.cap_usd = budget.scan_cap if scan else budget.day_cap
        self._capped = set()

    def before(self, client, role, system, user, exclude, model):
        if id(client) not in self._capped:
            import copy
            m = copy.deepcopy(client.models)
            for sec in ("roles", "school_roles"):
                for cfg in (m.get(sec) or {}).values():
                    if isinstance(cfg, dict):
                        cfg.setdefault("max_tokens", COURT_MAX_TOKENS)
            client.models = m
            self._capped.add(id(client))
        self.est = float(self.estimate(role, system, user, exclude) if self.estimate else
                         call_bound(role, system, user, exclude, models=client.models, prices=self.prices, model=model))

    def attempt_start(self, model):
        try:
            return self.budget.reserve_attempt(self.stage, self.idea, self.est)
        except BudgetStop as e:
            if self.scan:
                from orchestrator import run_budget as RB
                raise RB.RunBudgetExceeded("autopilot", self.budget.spent_day, self.budget.day_cap) from e
            raise

    def attempt_done(self, token, cost, ok):
        self.calls += 1
        if isinstance(cost, (int, float)):
            self.spent_usd += float(cost)
            self.budget.settle_attempt(token, cost)
        else:
            self.unaccounted_calls += 1
            self.spent_usd += self.est
            self.estimated_usd += self.est

    def add(self, cost):                      # учёт уже сделан по попыткам (attempt_*); оставлено для совместимости
        pass

    def __call__(self, cost):
        pass


# ═════════════════════════════════════════════════ вызовы моделей (через один шлюз)
def as_text(v):
    """Поле ответа модели → строка или None (ревью Codex р.7: список/объект вместо строки ронял день)."""
    if v is None:
        return None
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, (list, tuple)):
        parts = [as_text(x) for x in v]
        return "; ".join(p for p in parts if p) or None
    if isinstance(v, dict):
        return as_text(list(v.values()))
    return str(v)


def as_list(v):
    if v is None:
        return []
    if isinstance(v, (list, tuple)):
        return [t for t in (as_text(x) for x in v) if t]
    t = as_text(v)
    return [t] if t else []


def as_number(v):
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


SCHEMAS = {   # форма ответа каждой роли: текстовые поля, списки, числа (всё прочее — как есть)
    "autopilot_recon": {"text": ("тезис", "кто_продаёт", "макродрайвер", "что_опровергнет"), "list": ("неизвестно",)},
    "autopilot_critic": {"text": ("главное_возражение", "уже_в_цене", "манип_причина", "что_бы_изменило_мнение"),
                         "num": ("манип_балл",)},
    "autopilot_midjudge": {"text": ("вердикт", "почему", "почему_возражение_не_разбило")},
    "autopilot_reviewer": {"text": ("вердикт", "почему")},
    "autopilot_card": {"text": ("почему", "что_за_бумага", "возражение", "судья"), "list": ("неизвестно",)},
}


def normalize(role, obj):
    if not isinstance(obj, dict):
        return None
    sch = SCHEMAS.get(role) or {}
    out = dict(obj)
    for k in sch.get("text", ()):
        if k in out:
            out[k] = as_text(out[k])
    for k in sch.get("list", ()):
        if k in out:
            out[k] = as_list(out[k])
    for k in sch.get("num", ()):
        if k in out:
            out[k] = as_number(out[k])
    if role == "autopilot_reviewer":
        out["звенья"] = [z for z in (out.get("звенья") or []) if isinstance(z, dict)] if isinstance(
            out.get("звенья"), list) else []
    return out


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
    """Шлюз вызовов моделей. Боевой режим (llm=None): LiveClient(mode='autopilot') со StageGuard — проверка ДО каждой
    попытки и учёт каждой платной попытки. Тестовый (llm — заглушка): та же проверка до вызова по estimate."""

    def __init__(self, budget, llm, day, estimate=None):
        self.budget, self.llm, self.day = budget, llm, day
        self.estimate = estimate
        self.models_used = {}
        self._prices = None

    def prices(self):
        if self._prices is None:
            self._prices = {} if self.estimate is not None else model_prices()
        return self._prices

    def bound(self, role, prompt_name, payload, exclude=None):
        """Верхняя граница цены ближайшей попытки (для квот ступени — по резерву конкретной попытки)."""
        system = (PROMPTS / f"{prompt_name}.md").read_text(encoding="utf-8")
        user = json.dumps(payload, ensure_ascii=False, default=str)
        if self.estimate is not None:
            return float(self.estimate(role, system, user, exclude))
        from orchestrator import openrouter as O
        primary = O.filtered_chain(O.resolve_role(role), exclude)[0]
        return call_bound(role, system, user, exclude, prices=self.prices(), model=primary)

    def ask(self, role, prompt_name, payload, *, stage, idea, exclude=None):
        system = (PROMPTS / f"{prompt_name}.md").read_text(encoding="utf-8")
        user = json.dumps(payload, ensure_ascii=False, default=str)
        run_id = f"ap_{self.day}_{stage}_{idea or 'day'}"
        if self.llm is None:
            from orchestrator.openrouter import LiveClient
            client = LiveClient(run_id=run_id, mode="autopilot")
            client.cost_guard = StageGuard(self.budget, stage, idea, prices=self.prices(), estimate=self.estimate)
            r = client.complete(role, system, user, agent_id=role, output_kind="json", exclude_family=exclude)
        else:
            est = (float(self.estimate(role, system, user, exclude)) if self.estimate is not None else
                   call_bound(role, system, user, exclude, prices=self.prices()))
            self.budget.check(stage, idea, est)
            r = self.llm(role, system, user, run_id, exclude)
            self.budget.charge(stage, idea, r.get("cost"), est=est)
        self.models_used[f"{stage}:{role}"] = r.get("model")
        return normalize(role, _parse_json(r.get("text"))), r.get("model")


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
            raw = con.execute("SELECT date, high, low, close, volume, adjusted_close FROM quotes WHERE symbol=? AND date<? "
                              "AND close IS NOT NULL ORDER BY date", (symbol, before)).fetchall()
            rows = [_one_scale(r) for r in raw]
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


def _one_scale(r):
    """(дата, high, low, close, volume, adj) → цены в ОДНОЙ шкале (скорректированной на сплиты и дивиденды): шум и
    «цена против тезиса» не искажаются сплитом (ревью Codex р.10). Нет скорректированной — сырая как есть."""
    d, h, l, c, v, a = (tuple(r) + (None,) * 6)[:6]
    if a and c:
        k = float(a) / float(c)
        return (d, (h * k if h else h), (l * k if l else l), float(a), v)
    return (d, h, l, c, v)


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
    return [_one_scale((x["date"], x.get("high"), x.get("low"), x.get("close"), x.get("volume"),
                        x.get("adjusted_close"))) for x in data if x.get("close") is not None]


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
    # полная цепочка звеньев: граф отдаёт только конечный узел, а идеи картографа — весь путь (ревью Codex р.3)
    full = {}
    for ki in protocol.get("картограф_идеи") or []:
        nodes = sorted(ki.get("узлы_каскада") or [], key=lambda u: u.get("порядок") or 0)
        # путь ДО узла, к которому привязана бумага (в т.ч. средний узел), а не только до дальнего (ревью Codex р.4)
        for idx, u in enumerate(nodes):
            path = [x.get("узел") for x in nodes[: idx + 1] if x.get("узел")]
            for sym in u.get("тикеры") or []:
                if sym and path:
                    full.setdefault((sym, ki.get("событие")), path)
        texts = [u.get("узел") for u in nodes if u.get("узел")]
        for sym in ki.get("все_инструменты") or [ki.get("актив")]:
            if sym and texts:
                full.setdefault((sym, ki.get("событие")), texts)
    authored = {}
    try:
        from orchestrator import cascade_build as CB
        for ch in CB.load_chains():
            authored[ch.get("id")] = ch
    except Exception:                                    # noqa: BLE001 — нет библиотеки цепочек: остаётся путь графа
        authored = {}
    for c in out:
        ch = authored.get(c.get("цепочка"))
        if ch:
            # авторская цепочка: путь по её id до узла, к которому привязана бумага (ревью Codex р.5)
            nodes = sorted(ch.get("nodes") or [], key=lambda u: u.get("order") or 0)
            upto = next((i for i, u in enumerate(nodes) if c["бумага"] in (u.get("instruments") or [])), None)
            if upto is not None:
                c["звенья"] = [u.get("node") for u in nodes[: upto + 1] if u.get("node")]
                continue
        path = full.get((c["бумага"], c["событие"]))
        if path and len(path) > len(c["звенья"]):
            c["звенья"] = path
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
def facts_pack(c, mf, db=None, day=None, cutoff=None):
    """Факты собирает КОД: новости по событию (заголовок, адрес, дата), цены, сведения о компании. П8: что нашли."""
    facts = {"цена": {"последнее_закрытие": mf["last_close"], "дата": mf["last_date"], "адрес": f"база:quotes:{c['бумага']}"},
             "новости": [], "компания": None}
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
        # до МОМЕНТА решения (утренняя новость 06:45 попадает в запуск 07:10 — ревью Codex р.10), не дальше
        end = (cutoff or _now()).astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        win = "substr(published_at,1,10) >= ? AND substr(published_at,1,19) <= ? AND url IS NOT NULL"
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
            facts["компания"] = {"имя": f[0], "сектор": f[1], "отрасль": f[2], "капитализация_млн": f[3],
                                 "адрес": f"база:fundamentals:{c['бумага']}"}
    except sqlite3.Error:
        pass
    finally:
        con.close()
    return facts


def chain_links(c):
    """Весь путь от события к бумаге: звено 1 — само событие, дальше звенья каскада; ключевые — первое и последнее."""
    rest = [z for z in (c.get("звенья") or []) if z]
    links = [{"номер": 1, "текст": c.get("событие") or "нет данных", "ключевое": True}]
    for i, z in enumerate(rest):
        links.append({"номер": i + 2, "текст": z, "ключевое": i == len(rest) - 1})
    if not rest:
        links.append({"номер": 2, "текст": f"{c['бумага']} зависит от события (связь каскада)", "ключевое": True})
    return links


def allowed_addresses(facts, link_no, last_no):
    """Чем можно подтвердить звено: событие (1) — только новостью; последнее звено (бумага зависит от цепочки) —
    новостью или справкой о компании; котировка не подтверждает ни событие, ни причинную связь (ревью Codex р.2)."""
    news = {n.get("адрес") for n in facts.get("новости") or [] if n.get("адрес")}
    if link_no == 1:
        return news
    if link_no == last_no and (facts.get("компания") or {}).get("адрес"):
        return news | {facts["компания"]["адрес"]}
    return news


def link_gaps(links, review, facts):
    """Ключевые звенья без подтверждения адресом ИЗ ПЕРЕДАННЫХ фактов. Пустой или неполный ответ ревьюера = пробел
    (ревью Codex 08.12: раньше {"звенья": []} давал «пробелов нет»)."""
    last_no = max(ln["номер"] for ln in links)
    got = {}
    for z in (review or {}).get("звенья") or []:
        try:
            got[int(z.get("номер"))] = z
        except (TypeError, ValueError):
            continue
    gaps = []
    for ln in links:
        if not ln["ключевое"]:
            continue
        z = got.get(ln["номер"]) or {}
        allowed = allowed_addresses(facts, ln["номер"], last_no)
        addr = z.get("адрес")
        if (str(z.get("подтверждение") or "").lower() != "источник" or not isinstance(addr, str)
                or addr not in allowed):
            gaps.append(ln["номер"])
    return gaps


def dossier(c, bet):
    return {"бумага": c["бумага"], "направление": c["направление"], "событие": c["событие"],
            "звенья": chain_links(c), "порядок": c["порядок"],
            "ставка_кодом": {"цель_%": round(bet["W"] * 100, 2), "выход_%": round(bet["L"] * 100, 2),
                             "срок_торговых_дней": bet["срок_дней"], "шанс_кода": bet["p"],
                             "ожидание_%": round(bet["E"] * 100, 2), "отыгранность": bet["отыгранность"]}}


# ═════════════════════════════════════════════════ день
class Day:
    def __init__(self, day, cfg, budget, caller, *, fetch=None, scan_fn=None, court_fn=None, journal=None,
                 out_dir=None, open_bets=None, now=None, seal=True, money_seal_fn=None, facts_db=None):
        self.day, self.cfg, self.budget, self.caller = day, cfg, budget, caller
        self.fetch, self.scan_fn, self.court_fn = fetch, scan_fn, court_fn
        self.journal, self.out_dir, self.seal = journal, pathlib.Path(out_dir or OUT), seal
        self.money_seal_fn = money_seal_fn
        self.db = facts_db or (DB if fetch is None else pathlib.Path("/nonexistent"))   # тесты — без боевой базы
        self.open_bets = open_bets if open_bets is not None else []
        self.now = now or _now()
        self.log = []
        self.mf_cache = {}
        self.ideas = {}                       # key → состояние идеи
        self.counts = {"просмотрено": 0, "разведка": 0, "прочность": 0, "суд": 0}
        self.circles_done = 0
        self.courts_today = 0                   # квота суда — на день, не на один вызов court() (ревью Codex р.2)
        self.court_reached = False
        self.protocol = None

    @property
    def n(self):
        """Квоты ступеней — по ТЕКУЩЕМУ режиму бюджета (экономный может включиться посреди дня)."""
        ld = self.cfg["ladder"]
        if getattr(self.budget, "scan_only", False):      # бюджет месяца на исходе: только скан и разведка
            r = self.cfg["money"]["scan_only"]["recon_n"]
            return {"recon": r, "stress": 0, "stress_max": 0, "court": 0, "court_max": 0}
        if self.budget.economy:
            e = self.cfg["money"]["economy"]
            return {"recon": e["recon_n"], "stress": e["stress_n"], "stress_max": e["stress_n"], "court": e["court_n"],
                    "court_max": e["court_n"]}
        return {"recon": ld["recon_n"], "stress": ld["stress_n"], "stress_max": ld["stress_max"],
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

    # ── общие проверки (разведка, скамейка, выбор): открытые позиции и макродрайверы
    def _open_state(self):
        drivers = {}
        for b in self.open_bets:
            d = (as_text(b.get("макродрайвер")) or "").lower()
            if d:
                drivers[d] = drivers.get(d, 0) + 1
        return drivers, {(b.get("бумага"), b.get("направление")) for b in self.open_bets}

    def _full_requirements(self, st, *, manip=None):
        """Все минимальные требования ТЗ на текущих данных (повторяются на прочности, скамейке и при выборе)."""
        req = self.cfg["requirements"]
        drivers, open_keys = self._open_state()
        r = st.get("разведка") or {}
        who = as_text(r.get("кто_продаёт"))
        if who and str(who).strip().lower() in ("нет данных", "—", "-"):
            who = None
        drv = (as_text(r.get("макродрайвер")) or "").lower()
        liquid = (st["mf"].get("median_volume") or 0) >= _min_volume()
        return A.requirements(st["bet"], timing=st["timing"], ratio_min=req["ratio_min"],
                              horizon_min=req["horizon_days_min"], horizon_max=req["horizon_days_max"],
                              manip_score=manip, manip_threshold=_manip_threshold(), liquid=liquid, who_sells=who,
                              duplicate=(st["c"]["бумага"], st["c"]["направление"]) in open_keys,
                              driver_open=drivers.get(drv, 0) if drv else 0, max_per_driver=req["max_per_driver"])

    # ── ступень 1
    def recon(self, pool, circle):
        req = self.cfg["requirements"]
        _drivers, open_keys = self._open_state()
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
            # тайминг — по исходной отыгранности (None — не измерено) + цена ушла против тезиса → РАНО + ловушка
            timing = day_timing(c, mf, req)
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
        asked = 0
        for _s, k in scored:
            try:
                self.budget.refresh()
                st0 = self.ideas[k]
                self.budget._apply_mode(upcoming=self.caller.bound(       # квота — по границе ИМЕННО этой попытки
                    "autopilot_recon", "autopilot_recon", dossier(st0["c"], st0["bet"])))
            except BudgetStop as e:
                self.note("стоп бюджета перед разведкой:", e)
                break
            if asked >= self.n["recon"]:          # квота — по ТЕКУЩЕМУ режиму перед каждой идеей (ревью Codex р.5–7)
                break
            asked += 1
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
            ok, fails, _wl = self._full_requirements(st)
            if not ok:
                st["отказ"] = fails
                continue
            st["прошла_разведку"] = True
            passed.append(k)
        return passed

    # ── ступень 2
    def stress(self, keys):
        req = self.cfg["requirements"]
        ranked = sorted(keys, key=lambda k: -self.ideas[k]["балл_разведки"])
        limit = self.n["stress"]
        stood = []
        for i, k in enumerate(ranked):
            try:
                self.budget.refresh()
                st0 = self.ideas[k]
                self.budget._apply_mode(upcoming=self.caller.bound(
                    "autopilot_reviewer", "autopilot_reviewer", dossier(st0["c"], st0["bet"])))
            except BudgetStop as e:
                self.note("стоп бюджета перед прочностью:", e)
                break
            limit = min(limit, self.n["stress_max"])      # экономный режим мог включиться после прошлой идеи
            if self.budget.economy:
                limit = min(limit, self.n["stress"])
            if i >= limit:
                break
            st = self.ideas[k]
            d = dossier(st["c"], st["bet"])
            d["тезис"] = (st.get("разведка") or {}).get("тезис")
            facts = facts_pack(st["c"], st["mf"], db=self.db, day=self.day, cutoff=self.now)
            d["факты"] = facts
            rm = str((st.get("модели") or {}).get("разведка") or "")
            gen = family(rm) if "/" in rm else "anthropic"          # П10: семейство автора тезиса (разведки)
            try:
                rev, m1 = self.caller.ask("autopilot_reviewer", "autopilot_reviewer", d, stage="stress", idea=k,
                                          exclude=[gen])
                crit, m2 = self.caller.ask("autopilot_critic", "autopilot_critic", d, stage="stress", idea=k,
                                           exclude=sorted({gen, family(m1)} - {None}))
                _m = (crit or {}).get("манип_балл")
                if isinstance(_m, (int, float)):
                    st["манип"] = float(_m)
                    ok0, fails0, _ = self._full_requirements(st, manip=float(_m))
                    if not ok0:
                        st["запрет"] = fails0         # провал обязательного требования фиксируется СРАЗУ (не ждёт судью)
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
            gaps = link_gaps(d["звенья"], rev, facts)
            manip = st.get("манип")
            comp = composite(st["c"], st["bet"], st["mf"], timing=st["timing"], manip=manip,
                             reviewer_ok=(str((rev or {}).get("вердикт")).upper() == "OK" and not gaps))
            st["балл_прочности"] = comp["total"]
            drop = (st["балл_разведки"] - comp["total"]) / st["балл_разведки"] if st["балл_разведки"] else 0
            ok, fails, _ = self._full_requirements(st, manip=manip)
            if not ok:
                st["запрет"] = fails              # обязательное требование не выполнено — идеей дня быть не может
            reasons = []
            if gaps:
                reasons.append(f"ключевые звенья без подтверждения из фактов: {gaps}")
            reasons += fails
            if drop > req["score_drop_max"]:
                reasons.append(f"сводный балл упал на {drop:.0%} против разведки")
            st["вердикт_прочности"] = verdict
            # «устоял» для оценки и суда — только при полном подтверждении и без провалов (иначе по сути «ослаб»)
            st["вердикт_для_оценки"] = "устоял" if (verdict == "устоял" and not reasons) else (
                "разбит" if verdict == "разбит" else "ослаб")
            st["к_суду"] = st["вердикт_для_оценки"] == "устоял"
            st["почему_не_к_суду"] = reasons if verdict == "устоял" else [f"вердикт «{verdict}»"] + reasons
            if st["к_суду"]:
                stood.append(k)
            # третий кандидат — только если первые два не дали «к суду» (ТЗ: 2, до 3)
            if i + 1 == limit and not stood and limit < self.n["stress_max"]:
                limit += 1
        return stood

    # ── ступень 3
    def court(self, keys):
        ranked = sorted(keys, key=lambda k: -self.ideas[k]["балл_прочности"])
        for k in ranked:
            if "суд" in self.ideas[k] or self.ideas[k].get("запрет"):
                continue
            if self.courts_today >= self.n["court_max"] or (self.courts_today >= self.n["court"] and self.accepted()):
                break
            st = self.ideas[k]
            if self.budget.available("court", k) < 1.0:
                self.note("на суд не хватает денег")
                break
            self.courts_today += 1                       # попытка суда засчитывается ДО вызова (ревью Codex р.3)
            try:
                res = (self.court_fn or live_court)(self, st, k)
            except BudgetStop as e:
                self.note("стоп бюджета в суде:", e)
                st["суд"] = {"исход": "ОШИБКА_СУДА", "примечание": str(e)}
                break
            except Exception as e:                               # noqa: BLE001 — сбой суда не промотирует идею
                st["суд"] = {"исход": "ОШИБКА_СУДА", "примечание": f"{type(e).__name__}: {e}"}
                continue
            self.counts["суд"] += 1
            st["ступень"] = 3
            st["суд"] = res
            if res.get("исход") == "ВЕТО":
                st["запрет"] = (st.get("запрет") or []) + ["процедурное вето суда (не отвечены обязательные вопросы)"]

    def accepted(self):
        """Поиск заканчивается, когда есть идея, прошедшая суд и пригодная для ставки (без запрета, ожидание после
        шанса суда > 0). Разбитая или ставшая невыгодной после суда — ищем дальше (ревью Codex р.2)."""
        for k, st in self.ideas.items():
            if (st.get("суд") or {}).get("исход") == "УСТОЯЛА" and not st.get("запрет"):
                if self.final(k)[0]["E"] > 0:
                    return True
        return False

    # ── итог по идее: ставка с финальным шансом, оценка
    def final(self, k):
        st = self.ideas[k]
        court = st.get("суд") or {}
        bet = dict(st["bet"])
        jp = court.get("вероятность_судьи") if court.get("исход") == "УСТОЯЛА" else None
        if isinstance(jp, (int, float)) and 0 <= jp <= 1:
            bet["p_суда"] = jp
            bet["p"] = round(float(jp), 4)
            bet["E"] = round(A.expectation(bet["p"], bet.get("W_сред", bet["W"]), bet["L_сред"], bet["c"]), 6)
        court_pass = court.get("исход") == "УСТОЯЛА"
        total = st.get("балл_прочности", st.get("балл_разведки", 0.0))
        if court_pass:
            total = composite(st["c"], bet, st["mf"], timing=st["timing"], manip=st.get("манип"),
                              reviewer_ok=True, judge_prob=bet.get("p_суда"))["total"]
        grade, word = A.grade(total, stage=st["ступень"], court_pass=court_pass,
                              stress_verdict=st.get("вердикт_для_оценки"))
        if getattr(self.budget, "scan_only", False):    # бюджет месяца на исходе: оценка не выше 5 (решение 08.12)
            grade = min(grade, int(self.cfg["money"]["scan_only"]["grade_max"]))
            word = "сильная" if grade >= 8 else "рабочая" if grade >= 6 else "слабая"
        return bet, grade, word, total

    # ── выбор идеи дня
    def decide(self):
        cands = []
        for k, st in self.ideas.items():
            if not st.get("прошла_разведку") or st.get("запрет"):
                continue
            court = st.get("суд") or {}
            if st.get("вердикт_прочности") == "разбит" or court.get("исход") in ("РАЗБИТА", "ВЕТО"):
                continue
            bet, grade, word, total = self.final(k)
            if bet["E"] <= 0:
                st.setdefault("отказ", []).append("ожидание после шанса суда не положительное")
                continue
            # ТЗ: сначала устоявшие на ступени 2, затем прошедшие разведку; внутри — по оценке и баллу
            tier = 0 if st.get("вердикт_для_оценки") == "устоял" else 1
            cands.append((tier, -grade, -total, k, bet, grade, word, total))
        cands.sort()
        return [(t, nt, k, bet, g, w, tot) for (t, _ng, nt, k, bet, g, w, tot) in cands]

    # ── главный цикл
    def run(self):
        cands = self.scan()
        c1, c2 = split_circles(cands, self.cfg)
        circles = [(1, lambda: c1), (2, lambda: c2 + waitlist_candidates(self)), (3, lambda: bench_candidates(self))]
        for num, pool_fn in circles[: self.cfg["ladder"]["max_circles"]]:
            if self.accepted():
                break
            self.circles_done = num
            pool = pool_fn()
            passed = self.recon(pool, num) if num < 3 else self.recon_bench(pool)
            if not passed:
                continue
            if getattr(self.budget, "scan_only", False):
                continue                                  # только поиск: проверки на прочность и суда нет
            stood = self.stress(passed)
            if stood:
                self.court(stood)
        return self.decide()

    def recon_bench(self, pool):
        """Круг 3: скамейка — повторно разведку не оплачивает; заново код: цена не убежала, все требования (позиции,
        драйвер, ликвидность, тайминг с детектором ловушки) — на сегодняшних данных; семейство автора — сохранённое."""
        req = self.cfg["requirements"]
        passed = []
        for e in pool:
            k = e["key"]
            if k in self.ideas or _frozen(k, self.journal):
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
            c = dict(c, отыгранность=progressed(c, ran))        # ставка и тайминг — от обновлённой отыгранности
            bet = code_bet(c, mf, self.cfg)
            if "брак" in bet:
                continue
            model = str(e.get("модель_разведки") or "")
            if "/" not in model:
                continue                                   # автор неизвестен — П10 не проверить, не угадываем
            timing = day_timing(c, mf, req)                # тайминг заново на сегодняшних ценах
            st = {"c": c, "bet": bet, "mf": mf, "timing": timing, "ступень": 1, "круг": 3,
                  "разведка": normalize("autopilot_recon", e.get("разведка")) or {},
                  "модели": {"разведка": model}, "со_скамейки": e["дата"]}
            self.counts["просмотрено"] += 1
            ok, fails, _ = self._full_requirements(st)
            if not ok:
                st["отказ"] = fails
                self.ideas[k] = st
                continue
            st["прошла_разведку"] = True
            st["балл_разведки"] = composite(c, bet, mf, timing=timing)["total"]
            self.ideas[k] = st
            passed.append(k)
        return passed


# ═════════════════════════════════════════════════ боевые реализации скана и суда
class ScanIncomplete(RuntimeError):
    """Скан не завершён (потолок/отказ/нет графа) — это сбой дня, а не «день без ставки» (ревью Codex 08.12)."""


def live_scan(day):
    from orchestrator import event_first as EF
    free = day.budget.available("scan")
    if free <= 0.1:
        raise BudgetStop(f"нет денег на скан (доступно ${free:.2f} с учётом дня, месяца и резерва суда)")
    guard = StageGuard(day.budget, "scan", None, prices=day.caller.prices(), estimate=day.caller.estimate, scan=True)
    p = EF.run_event_first(mode="live", k=0, write=day.seal, run_id=f"ap_{day.day}_scan", skip_contour=True,
                           cost_guard=guard, keep_tracks=True, stage_proposals=day.seal)
    if p.get("ОСТАНОВ_бюджет") or p.get("ОТКАЗ_бюджет"):
        raise ScanIncomplete("скан событий остановлен потолком денег — картина дня неполная")
    if "граф_отбор" not in p:
        raise ScanIncomplete("скан событий не построил граф кандидатов")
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
    client = LiveClient(run_id=f"ap_{day.day}_court_{key}", mode="autopilot")
    client.cost_guard = StageGuard(day.budget, "court", key, prices=day.caller.prices(), estimate=day.caller.estimate)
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


MONEY_TRACK_NOTE = ("не печатается: суд автопилота судил ставку автопилота (цель раньше выхода за её срок), а не "
                    "§9-спецификацию денежного трека; дополнительная печать допустима только по штатному денежному суду "
                    "над той же спецификацией (ревью Codex 08.12)")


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


def progressed(c, moved):
    """Отыгранность после хода цены `moved` (в сторону тезиса) от точки постановки: исходная + ход/полный ход.
    Не сбрасывается в ноль (ревью Codex р.3: остаток цели раздувался без нового основания)."""
    base = c.get("отыгранность")
    if base is None:
        return None
    full = abs(float(c.get("полный_ход") or 0))
    return float(base) + (moved / full if full else 0.0)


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
        moved = sgn * (mf["last_close"] / e["цена"] - 1)
        if moved >= 0:
            out.append(dict(e["c"], отыгранность=progressed(e["c"], moved)))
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


def moved_against(mf, direction, days=5, k=0.5):
    """Цена за последние `days` сессий ушла ПРОТИВ тезиса больше, чем на k·σ·√days. Граф обрезает отрицательную
    отыгранность до нуля, поэтому «РАНО» ловим здесь — по ценам до даты решения (ревью Codex р.2)."""
    c = mf["closes"]
    if len(c) <= days:
        return False
    sd = A.daily_sigma(c)
    if not sd:
        return False
    sgn = 1 if direction == A.LONG else -1
    return sgn * (c[-1] / c[-1 - days] - 1) < -k * sd * math.sqrt(days)


def day_timing(c, mf, req):
    t = A.timing_verdict(c.get("отыгранность"), late=req["late_fraction"], early=req["early_fraction"],
                         trap=_false_breakout(mf))
    if t == A.ONTIME and moved_against(mf, c["направление"]):
        return A.EARLY
    return t


def _false_breakout(mf):
    """Ценовой детектор манипуляции: ложный пробой 20-дневного максимума/минимума с возвратом за последние 3 дня.
    Экстремум — по окну ДО бара пробоя (ревью Codex 08.12: окно раньше включало сам бар пробоя)."""
    c = mf["closes"]
    if len(c) < 25:
        return False
    for i in range(len(c) - 3, len(c)):
        brk = i - 1                                         # бар пробоя
        hi, lo = max(c[brk - 20:brk]), min(c[brk - 20:brk])
        if (c[brk] > hi and c[i] < hi) or (c[brk] < lo and c[i] > lo):
            return True
    return False


# ═════════════════════════════════════════════════ карточка
def _plural(n, one, few, many):
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _sent(x):
    """Фраза с точкой в конце (между полями карточки не должно быть слипшихся предложений)."""
    t = str(x or "").strip()
    return t if not t or t[-1] in ".!?…" else t + "."


def human_reason(r):
    """Причина отказа простыми словами (для карточки «без ставки»)."""
    t = str(r or "")
    m = re.match(r"выигрыш/потеря ([\d.]+) < ([\d.]+)", t)
    if m and float(m.group(1)) < 0.05:                 # испытатель 15.12: «выигрыш в 0,0 раза больше потери»
        return "по расчёту выигрыша нет вовсе — цель не дальше точки выхода"
    if m:
        return (f"выигрыш всего в {float(m.group(1)):.1f} раза больше потери, а нужно не меньше чем в "
                f"{float(m.group(2)):.0f}").replace(".", ",", 1)
    rep = {"ожидание после издержек не положительное": "с учётом издержек ставка в среднем теряет деньги",
           "тайминг ПОЗДНО": "движение уже прошло", "тайминг ЛОВУШКА": "похоже на ложный пробой цены",
           "тайминг РАНО — в лист ожидания": "цена пока идёт против идеи — отложена в лист ожидания",
           "ход уже отыгран": "движение уже прошло", "мало истории цены для шума (σ)": "мало истории цен",
           "нет цен для расчёта (П8)": "нет цен в базе"}
    for k, v in rep.items():
        if t.startswith(k):
            return v
    return t


def _pct(x):
    return f"{x * 100:+.0f}%".replace("+-", "−").replace("-", "−")


def _ru_date(iso):
    months = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
              "ноября", "декабря"]
    d = _dt.date.fromisoformat(iso)
    return f"{d.day} {months[d.month - 1]}"


def add_trading_days(day, n, cfg=None):
    """n-я торговая сессия после day — по календарю NYSE (выходные и праздники из config/autopilot.yaml)."""
    cfg = cfg or load_cfg()
    d = _dt.date.fromisoformat(day)
    k = 0
    while k < n:
        d += _dt.timedelta(days=1)
        if is_trading_day(d.isoformat(), cfg):
            k += 1
    return d.isoformat()


ENTRY_MARK, END_MARK = "⟨ВХОД⟩", "⟨СРОК⟩"


def fill_card(template, entry_day, horizon, cfg=None):
    """Дата входа и срок — из фактической сессии входа и календаря, отдельными полями (не заменой строки)."""
    end = add_trading_days(entry_day, int(horizon), cfg)
    return template.replace(ENTRY_MARK, _ru_date(entry_day)).replace(END_MARK, _ru_date(end))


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


def budget_line(mode, cfg=None):
    """Строка карточки о режиме дня (автопилот не меняет режим молча)."""
    if mode == "экономный":
        return "Экономный режим: бюджет месяца на модели расходуется быстрее плана, сегодня проверка короче."
    if mode == "только_поиск":
        return (cfg or load_cfg())["money"]["scan_only"]["card_line"]
    return None


def _pct1(x):
    return f"{x * 100:+.1f}%".replace("+-", "−").replace("-", "−").replace(".", ",")


def three_outcomes_on():
    """Флаг autopilot_three_outcomes в config/presentation.yaml (правило 01.11: образец → «ок» владельца → флаг)."""
    try:
        import yaml
        cfg = yaml.safe_load((ROOT / "config" / "presentation.yaml").read_text(encoding="utf-8")) or {}
    except Exception:                                            # noqa: BLE001 — нет конфига = прежняя строка
        return False
    return bool(cfg.get("autopilot_three_outcomes"))


def bet_line(bet, end, three=False):
    """Строка «Ставка». Q-подача-шанса-автопилота (испытатель 15.12): одно число «шанс около 10%, выигрыш +5%, потеря −2%»
    читается как убыточная ставка (10%×5% < 90%×2%), хотя код считал ТРИ исхода — цель, выход по стопу и срок без цели
    со своим средним результатом. При флаге показываем все три и итоговое ожидание после издержек (числа — код)."""
    ratio = str(round(bet["отношение"], 1)).replace(".", ",")
    keys = ("p", "p_выход", "p_срок", "срок_средний_результат", "E")
    if three and all(isinstance(bet.get(k), (int, float)) for k in keys):
        return (f"Ставка — три исхода: цель {_pct(bet['W'])} — около {bet['p'] * 100:.0f}%; выход по стопу "
                f"{_pct(-bet['L'])} — около {bet['p_выход'] * 100:.0f}%; к {end} без цели — около "
                f"{bet['p_срок'] * 100:.0f}%, в среднем {_pct1(bet['срок_средний_результат'])}. "
                f"В среднем на ставку после издержек {_pct1(bet['E'])}. Выигрыш больше потери в {ratio} раза.")
    return (f"Ставка: шанс около {bet['p'] * 100:.0f}%. Выигрыш {_pct(bet['W'])}, потеря {_pct(-bet['L'])}. "
            f"Выигрыш больше потери в {ratio} раза.")


def card_text(day, pick, ideas, counts, spent, *, words=None, economy=False, journal=None, mode=None,
              three_outcomes=None):
    """Карточка дня (ТЗ «Что получает Максим»). Числа — код; фразы — редактор (words) или запасной текст кода."""
    if three_outcomes is None:
        three_outcomes = three_outcomes_on()
    k, bet, grade, word = pick
    st = ideas[k]
    c = st["c"]
    w = words or {}
    sym = c["бумага"].split(".")[0]
    side = "рост" if c["направление"] == A.LONG else "падение"
    end = END_MARK                                     # заполняется fill_card по фактической сессии входа
    lv = bet["уровни_ориентир"]
    court = st.get("суд") or {}
    judge_line = as_text(w.get("судья")) or (as_text(court.get("почему_возможность")) if court.get("исход") == "УСТОЯЛА"
                                             else as_text((st.get("промсудья") or {}).get("почему_возражение_не_разбило"))
                                             ) or "судья не проверял"
    objection = (as_text(w.get("возражение")) or as_text((st.get("критик") or {}).get("главное_возражение"))
                 or "критик не привлекался (идея прошла только разведку)")
    unknown = as_list(w.get("неизвестно")) or as_list((st.get("разведка") or {}).get("неизвестно")) or ["нет данных"]
    why = as_text(w.get("почему")) or as_text((st.get("разведка") or {}).get("тезис")) or as_text(c["событие"]) or "нет данных"
    what = as_text(w.get("что_за_бумага")) or "нет данных о компании"
    lines = [
        f"Идея дня, {_ru_date(day)}. Оценка: {grade} из 10, {word}.",
        "",
        f"Что: ставка на {side} {sym} ({what}). Срок до {end}.",
        f"Почему: {_sent(why)}",
        bet_line(bet, end, three_outcomes),
        f"Выход: цена {'упадёт' if c['направление'] == A.LONG else 'вырастет'} на {bet['L'] * 100:.0f}% от цены входа "
        f"(по последнему закрытию это около ${lv['выход']:.2f}) или тезис не сработал до {end}.",
        f"Главное возражение: {_sent(objection)} Судья: {_sent(judge_line)}",
        "Чего не знаем: " + "; ".join(str(x).strip().rstrip(".;") for x in unknown[:2]) + ".",   # без «нет.;» и «..»
        f"Как искал: просмотрено {counts['просмотрено']} {_plural(counts['просмотрено'], 'кандидат', 'кандидата', 'кандидатов')}, "
        f"{counts['разведка']} {_plural(counts['разведка'], 'изучен', 'изучены', 'изучено')}, "
        f"{counts['прочность']} {_plural(counts['прочность'], 'проверен', 'проверены', 'проверено')} на прочность, "
        f"{counts['суд']} {_plural(counts['суд'], 'дошёл', 'дошли', 'дошло')} до суда. Потрачено ${spent:.0f}.",
        "",
        f"Записано на бумагу по цене закрытия {ENTRY_MARK}. Делать ничего не нужно.",
        "Не согласен — ответь «против» и одной фразой почему. Ответ пойдёт в сверку.",
    ]
    line = budget_line(mode or ("экономный" if economy else "обычный"))
    if line:
        lines.append(line)
    lines += ["", open_line(journal, day), FRAME]
    return "\n".join(lines)


def _named(sym):
    """«CLF (Cleveland-Cliffs)» — тикер владельцу только с именем (испытатель 15.12: «Ближе всех была CLF / UUP /
    EWW» без названий). Имя — из курируемого словаря и фундаментала (ops/bot_reports), не выдумывается."""
    base = str(sym or "").split("_")[0]
    short = base.split(".")[0]
    full = base if "." in base else base + ".US"
    try:
        try:
            from ops import bot_reports as _BR
        except ImportError:
            import bot_reports as _BR
        name = _BR._asset_human(full)[0]
    except Exception:                                      # noqa: BLE001
        name = None
    if not name or name in (full, short):
        return f"{short} (компанию не опознал)"
    return f"{short} ({name})"


def no_bet_text(day, counts, closest, reason, journal=None, mode=None):
    n = counts["просмотрено"]
    s = (f"Идея дня, {_ru_date(day)}: ставки нет. Просмотрено {n} {_plural(n, 'кандидат', 'кандидата', 'кандидатов')}, "
         f"изучено {counts['разведка']}.\n")
    s += (f"Ближе всех была {_named(closest)}: {human_reason(reason)}.\n" if closest else
          "Ни один кандидат не дошёл до расчёта ставки.\n")
    s += "Ставка с отрицательным ожиданием не записывается даже на бумагу.\n"
    line = budget_line(mode)
    if line:
        s += line + "\n"
    s += open_line(journal, day) + "\n" + FRAME
    return s


def narrow_search_line(journal=None, cfg=None, day=None, pending_no_bet=False):
    """ТЗ: «если дней без ставки больше трёх за десять торговых — сообщить, что поиск слишком узкий, и предложить
    расширить источники; смягчать требования запрещено». Считается по журналу (включая текущий день, если записан)."""
    import autopilot_journal as J
    cfg = cfg or load_cfg()
    w = cfg.get("watch") or {}
    _, days = J.state(journal)
    win = int(w.get("narrow_search_window", 10))
    last = [days[d] for d in sorted(days) if not day or d < day]
    if pending_no_bet:
        last = last[-(win - 1):] + [{"статус": "без ставки"}]       # сегодняшний день ещё не записан
    else:
        last = last[-win:]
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
            "W_сред": bet.get("W_сред"), "L_сред": bet.get("L_сред"), "p_выход": bet.get("p_выход"),
            "p_срок": bet.get("p_срок"), "срок_средний_результат": bet.get("срок_средний_результат"),
            "σ_дневн": bet.get("σ_дневн"), "надёжность_сдвига": bet.get("надёжность_сдвига"),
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


class DayBusy(RuntimeError):
    """Этот день уже обрабатывает другой процесс (бот или ручной запуск)."""


def _day_lock(out):
    """Межпроцессный лок на дату — берётся ДО любых трат (ревью Codex 08.12: бот и ручной запуск тратили дважды)."""
    import fcntl
    out.mkdir(parents=True, exist_ok=True)
    fh = open(out / ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        raise DayBusy("день уже обрабатывается другим процессом")
    return fh


def finalize(decision, *, day, journal, out, cfg):
    """Довести сохранённое решение до конца: печать основной ставки → тени → запись дня → карточка. Каждый шаг
    идемпотентен, поэтому после обрыва процесса перезапуск завершает день ТЕМ ЖЕ решением, без нового отбора."""
    import autopilot_journal as J
    have = {r.get("id"): r for r in J.read(journal) if r.get("тип") == "ставка"}
    main = decision.get("ставка")
    if not decision.get("ts_историческое"):
        # время печати = момент фактической записи (после обрыва — время дозаписи, не время решения): без «задним числом»
        real = _now().isoformat(timespec="seconds")
        decision = dict(decision, ts=real)
        if main:
            main = dict(main, ts=real)
        decision["тени"] = [dict(sh, ts=real) for sh in decision.get("тени") or []]
    sealed = None
    if main and main["id"] not in have:
        # обещанная сессия входа — по фактическому времени печати и календарю NYSE, хранится в самой ставке
        main = dict(main, сессия_входа=A.entry_session(main["ts"], lambda d: is_trading_day(d, cfg),
                                                       (cfg.get("schedule") or {}).get("nyse_half_days") or []))
    if main:
        sealed = have.get(main["id"]) or J.seal_bet(main, path=journal)       # СНАЧАЛА печать, ПОТОМ карточка
    for sh in decision.get("тени") or []:
        if sh["id"] not in have:
            try:
                J.seal_bet(sh, path=journal)
            except ValueError:
                pass
    _, days = J.state(journal)
    if day not in days:
        extra = dict(decision.get("день") or {})
        if sealed is not None:
            extra["hash"] = sealed[J.HASH]
        J.seal_day(day, decision["статус"], path=journal, ts=decision.get("ts"), **extra)
    if not (out / "card.json").exists():
        text = decision["текст"]
        if main and sealed is not None:
            ed = sealed.get("сессия_входа") or A.entry_session(sealed["ts"], lambda d: is_trading_day(d, cfg),
                                 (cfg.get("schedule") or {}).get("nyse_half_days") or []) or day
            text = fill_card(text, ed, main["срок_дней"], cfg)
        max_len = int((cfg.get("card") or {}).get("max_len", 1800))
        text = _trim(text, max_len)
        problems = lint_card(text, max_len)
        if problems and decision.get("текст_запасной"):
            alt = decision["текст_запасной"]
            if main and sealed is not None:
                alt = fill_card(alt, ed, main["срок_дней"], cfg)
            alt = _trim(alt, max_len)
            if not lint_card(alt, max_len):
                text, problems = alt, []
        _write_card(out, {"дата": day, "статус": decision["статус"], "текст": text,
                          "ставка": main["id"] if main else None, "линт": problems})


def run_day(day=None, *, cfg=None, llm=None, budget=None, scan_fn=None, court_fn=None, fetch=None, journal=None,
            out_dir=None, seal=True, card_words_fn=None, money_seal_fn=None, now=None, log=print, estimate=None,
            facts_db=None):
    """Один день автопилота. Всегда заканчивается записью: ставка / без ставки / сбой (сбой не маскируется).
    seal=False — сухой прогон: ни журнала, ни карточки, ни скамейки, ни листа ожидания."""
    import autopilot_journal as J
    cfg = cfg or load_cfg()
    fully_stubbed = llm is not None and scan_fn is not None and court_fn is not None
    if now is not None and not fully_stubbed:
        now = None                                 # боевой путь всегда живёт в реальном времени (ревью Codex р.3)
    explicit_now = now is not None                 # ретро-проверка/тест: печать датируется историческим утром
    now = now or _now()
    day = day or now.date().isoformat()
    base = pathlib.Path(out_dir or OUT)
    out = base / day
    result = {"дата": day, "начато": now.isoformat(timespec="seconds")}
    if not is_trading_day(day, cfg):
        result["статус"] = "не торговый день"
        return result
    if seal:
        result["дозавершены"] = recover_pending(base, journal, cfg, skip=day)
    pending = out / "decision.json"
    live_parts = llm is None or scan_fn is None or court_fn is None
    if live_parts and day != _now().date().isoformat() and not (seal and pending.exists()):
        # боевой скан, модели и суд видят только сегодняшний мир — новый отбор за прошлую дату смешал бы эпохи
        # (дозавершение уже принятого решения — можно: оно без моделей)
        result["статус"] = "отказ: новый боевой отбор возможен только за сегодня (для истории — ops/autopilot_retro.py)"
        return result
    lock = None
    try:
        lock = _day_lock(out)                         # и сухой прогон под тем же локом: не тратит остаток боевого
    except DayBusy as e:
        result["статус"] = f"пропуск: {e}"
        return result
    try:
        _, days = J.state(journal)
        complete = day in days and (out / "card.json").exists()
        if seal and pending.exists() and not complete:
            dec = json.loads(pending.read_text(encoding="utf-8"))
            finalize(dec, day=day, journal=journal, out=out, cfg=cfg)
            try:
                card_text_now = json.loads((out / "card.json").read_text(encoding="utf-8")).get("текст")
            except (OSError, ValueError):
                card_text_now = None
            result.update(статус=dec["статус"], возобновлено=True, карточка=card_text_now)
            return result
        if day in days:
            result["статус"] = "день уже записан"
            result["запись"] = days[day]
            return result
        return _run_day_body(day, cfg=cfg, llm=llm, budget=budget, scan_fn=scan_fn, court_fn=court_fn, fetch=fetch,
                             journal=journal, base=base, out=out, seal=seal, card_words_fn=card_words_fn, now=now,
                             explicit_now=explicit_now, result=result, estimate=estimate, facts_db=facts_db)
    finally:
        if lock is not None:
            lock.close()


def recover_pending(base, journal, cfg, skip=None, days_back=7):
    """Дозавершить решения прошлых дней, оборванные между сохранением решения и карточкой (ревью Codex р.2:
    вчерашнюю запечатанную ставку без карточки иначе было не завершить). Без моделей, под локом своего дня."""
    import autopilot_journal as J
    done = []
    base = pathlib.Path(base)
    if not base.exists():
        return done
    _, days = J.state(journal)
    lim = (_now().date() - _dt.timedelta(days=days_back)).isoformat()
    for d in sorted(p.name for p in base.iterdir() if p.is_dir() and re.match(r"\d{4}-\d{2}-\d{2}$", p.name)):
        if d == skip or d < lim:
            continue
        out = base / d
        if not (out / "decision.json").exists() or (d in days and (out / "card.json").exists()):
            continue
        try:
            lock = _day_lock(out)
        except DayBusy:
            continue
        try:
            dec = json.loads((out / "decision.json").read_text(encoding="utf-8"))
            finalize(dec, day=d, journal=journal, out=out, cfg=cfg)
            done.append(d)
        finally:
            lock.close()
    return done


def _decision_save(out, dec):
    _write(out / "decision.json", dec)


def _run_day_body(day, *, cfg, llm, budget, scan_fn, court_fn, fetch, journal, base, out, seal, card_words_fn, now,
                  explicit_now, result, estimate, facts_db=None):
    import autopilot_journal as J
    half = (cfg.get("schedule") or {}).get("nyse_half_days") or []
    try:
        if budget is None:
            budget = Budget(cfg, day, reserve_path=base / "state" / f"reserve_{day}.jsonl")
            budget.clock_check = not explicit_now
        budget.now_iso = now.isoformat(timespec="seconds") if explicit_now else None
        caller = Caller(budget, llm, day, estimate=estimate)
        open_b = [b["ставка"] for b in J.open_bets(journal)]
        D = Day(day, cfg, budget, caller, fetch=fetch, scan_fn=scan_fn, court_fn=court_fn, journal=journal,
                out_dir=base, open_bets=open_b, now=now, seal=seal, facts_db=facts_db)
        ranked = D.run()
    except Exception as e:                                       # noqa: BLE001 — сбой не маскируем
        reason = f"{type(e).__name__}: {e}"
        result.update(статус="сбой", причина=reason, трасса=traceback.format_exc()[-2000:])
        text = failure_text(day, _human_failure(e))
        result["карточка"] = text
        if seal:
            dec = {"статус": "сбой", "текст": text, "ts": budget_ts(budget), "ts_историческое": explicit_now,
                   "день": {"причина": reason}}
            _decision_save(out, dec)
            finalize(dec, day=day, journal=journal, out=out, cfg=cfg)
        _write(out / ("day.json" if seal else "dry.json"), result)
        return result

    result["счёт"] = D.counts
    result["кругов"] = D.circles_done
    result["идеи"] = {k: _brief(st) for k, st in D.ideas.items()}
    broken = [k for k, st in D.ideas.items()
              if st.get("вердикт_прочности") == "разбит" or (st.get("суд") or {}).get("исход") == "РАЗБИТА"]
    vetoed = [k for k, st in D.ideas.items() if (st.get("суд") or {}).get("исход") == "ВЕТО"]
    picked = ranked[0] if ranked else None
    pk = picked[2] if picked else None
    # тени — ВСЕ прошедшие разведку и не выбранные (и в день без ставки), с тем же финальным шансом, что у выбранной
    shadows = []
    for k2, st2 in D.ideas.items():
        if k2 == pk or not st2.get("прошла_разведку"):
            continue
        b2, g2, w2, _t2 = D.final(k2)
        shadows.append(bet_record(day, k2, st2, b2, g2, w2, shadow=True, budget=budget, models=caller.models_used,
                                  circle=st2["круг"]))
    day_fields = {"счёт": D.counts, "разбиты": broken, "вето_суда": vetoed,
                  "кругов": D.circles_done, "денежный_трек": MONEY_TRACK_NOTE}

    if seal:                                                     # скамейка и лист ожидания — только в боевом дне
        bench = [e for e in _load_state("bench", base) if _trading_days_between(e["дата"], day) <= cfg["ladder"]["bench_days"]]
        wait = [e for e in _load_state("waitlist", base) if _trading_days_between(e["дата"], day) <= 20]
        for k, st in D.ideas.items():
            if st.get("лист_ожидания") and st.get("mf") and not any(w["key"] == k for w in wait):
                wait.append({"key": k, "дата": day, "c": st["c"], "цена": st["mf"]["last_close"]})
            if st.get("прошла_разведку") and k != pk and not st.get("со_скамейки") and k not in broken \
                    and not st.get("запрет") and not any(b["key"] == k for b in bench):
                bench.append({"key": k, "дата": day, "c": st["c"], "цена": st["mf"]["last_close"], "W": st["bet"]["W"],
                              "разведка": st.get("разведка"), "модель_разведки": (st.get("модели") or {}).get("разведка")})
        _save_state("bench", bench, base)
        _save_state("waitlist", wait, base)

    if not picked:
        closest, reason = _closest(D.ideas)
        text = no_bet_text(day, D.counts, closest, reason, journal, mode=getattr(budget, "mode", None))
        result.update(статус="без ставки", ближе_всех=closest, почему=reason, бюджет=budget.summary(), журнал_хода=D.log)
        if seal:
            narrow = narrow_search_line(journal, cfg, day=day, pending_no_bet=True)
            if narrow:
                text = text.replace(FRAME, narrow + "\n" + FRAME)
                result["узкий_поиск"] = narrow
            dec = {"статус": "без ставки", "текст": text, "ts": budget_ts(budget), "ts_историческое": explicit_now,
                   "тени": shadows,
                   "день": dict(day_fields, ближе_всех=closest, почему=reason, потрачено_usd=round(budget.spent_day, 4))}
            _decision_save(out, dec)
            finalize(dec, day=day, journal=journal, out=out, cfg=cfg)
        result["карточка"] = text
        _write(out / ("day.json" if seal else "dry.json"), result)
        return result

    _t, _n, k, bet, grade, word, total = picked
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
    ts = budget_ts(budget)
    entry_day = A.entry_session(ts, lambda d: is_trading_day(d, cfg), half) or day
    build = lambda w: card_text(day, (k, bet, grade, word), D.ideas, D.counts, budget.spent_day, words=w,   # noqa: E731
                                economy=budget.economy, journal=journal, mode=getattr(budget, "mode", None))
    template = build(words)
    text = _trim(fill_card(template, entry_day, bet["срок_дней"], cfg), cfg["card"]["max_len"])
    problems = lint_card(text, cfg["card"]["max_len"])
    if problems and words:
        template = build(None)
        text = _trim(fill_card(template, entry_day, bet["срок_дней"], cfg), cfg["card"]["max_len"])
        problems = lint_card(text, cfg["card"]["max_len"])
    day_fields["потрачено_usd"] = round(budget.spent_day, 4)      # ПОСЛЕ платного редактора карточки
    result.update(статус="ставка", ставка=rec["id"], оценка=grade, слово=word, линт=problems, бюджет=budget.summary(),
                  журнал_хода=D.log)
    if seal:
        rec["ts"] = ts
        dec = {"статус": "ставка", "текст": template, "текст_запасной": build(None), "ts": ts,
               "ts_историческое": explicit_now, "ставка": rec,
               "тени": shadows, "линт": problems, "день": dict(day_fields, ставка=rec["id"])}
        _decision_save(out, dec)
        finalize(dec, day=day, journal=journal, out=out, cfg=cfg)
    result["карточка"] = text
    _write(out / ("day.json" if seal else "dry.json"), result)
    return result


def _card_words(D, st, bet):
    d = dossier(st["c"], bet)
    d.update({"тезис": (st.get("разведка") or {}).get("тезис"),
              "возражение_критика": (st.get("критик") or {}).get("главное_возражение"),
              "промежуточный_судья": (st.get("промсудья") or {}).get("почему_возражение_не_разбило"),
              "суд": {k: v for k, v in (st.get("суд") or {}).items() if k in ("исход", "почему_возможность", "кто_против")},
              "неизвестно": (st.get("разведка") or {}).get("неизвестно"),
              "компания": facts_pack(st["c"], st["mf"], db=D.db, day=D.day, cutoff=D.now).get("компания")})
    words, _m = D.caller.ask("autopilot_card", "autopilot_card", d, stage="card", idea=idea_key(st["c"]))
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
            "к_суду": st.get("к_суду"), "запрет": st.get("запрет"),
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
