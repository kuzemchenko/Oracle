#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ops/autopilot_retro.py — проверка автопилота на исторических днях (ТЗ 08.12, просьба Максима «на ретроданных»).

ЧТО проверяется честно (П16 + §23.1): всё, что считает КОД, — ставка (цель, выход, срок, шанс), минимальные
требования, отбор, вход без заглядывания вперёд, сверка исхода; и механика дня (журнал, тени, скамейка).
ЧТО НЕ проверяется: суждения моделей (разведка, критик, судьи) — модель помнит, чем кончилась история (П16);
здесь они заменены нейтральными заглушками, которые всё пропускают. Значит итог = качество слоя КОДА.

Вход: настоящие боевые протоколы скана event_first (journal/funnel_logs/ef_*.json) — что система видела в тот день.
Цены — только до даты дня (ohlc(before=день)); исход — по закрытиям после входа. Журнал — во временной папке.

    python3 ops/autopilot_retro.py run [--out reports/autopilot/retro]
"""
import argparse
import datetime as dt
import json
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

from mathlib import autopilot as A        # noqa: E402
from orchestrator import autopilot as AP  # noqa: E402
import autopilot_journal as J             # noqa: E402

LOGS = ROOT / "journal" / "funnel_logs"
DB = ROOT / "storage" / "oracle.db"
ZERO_LIMITS = {"budget": {"tokens_usd_month": 500, "total_usd_month": 700}, "per_run_token_budget_usd": {"autopilot": 20.0}}


def stub_llm(role, system, user, run_id, exclude):
    pay = json.loads(user)
    facts = pay.get("факты") or {}
    news = [n.get("адрес") for n in facts.get("новости") or [] if n.get("адрес")]
    comp = (facts.get("компания") or {}).get("адрес")
    links = pay.get("звенья") or []
    last = max([z["номер"] for z in links] or [0])

    def addr(no):                       # заглушка ссылается только на РЕАЛЬНЫЕ адреса пакета (исторические новости)
        if no == 1:
            return news[0] if news else None
        if no == last:
            return news[0] if news else comp
        return news[0] if news else None
    review = [{"номер": z["номер"], "ключевое": z.get("ключевое"), "подтверждение": "источник" if addr(z["номер"]) else
               "нет данных", "адрес": addr(z["номер"])} for z in links]
    body = {"autopilot_recon": {"тезис": "заглушка ретро-проверки", "кто_продаёт": "заглушка: модель не вызывалась (П16)",
                                "макродрайвер": json.loads(user).get("событие", "")[:40], "что_опровергнет": "нет данных",
                                "неизвестно": ["нет данных"]},
            "autopilot_reviewer": {"звенья": review, "вердикт": "OK"},
            "autopilot_critic": {"главное_возражение": "заглушка", "уже_в_цене": "нет данных", "манип_балл": 0},
            "autopilot_midjudge": {"вердикт": "устоял", "почему": "заглушка", "почему_возражение_не_разбило": "заглушка"},
            "autopilot_card": {}}[role]
    fam = {"autopilot_recon": "stub-a/x", "autopilot_reviewer": "stub-b/x", "autopilot_critic": "stub-c/x",
           "autopilot_midjudge": "stub-d/x", "autopilot_card": "stub-a/y"}[role]
    return {"text": json.dumps(body, ensure_ascii=False), "model": fam, "cost": 0.0}


def no_court(day, st, key):
    return {"исход": "ПРОПУСК", "примечание": "ретро: суд моделей не проводится (П16)"}


class Prices:
    """Все бары нужных бумаг из боевой базы — один раз в память (только чтение)."""

    def __init__(self, db=DB):
        self.con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
        self.cache = {}

    def _rows(self, sym):
        if sym not in self.cache:
            self.cache[sym] = [tuple(r) for r in self.con.execute(
                "SELECT date, high, low, close, volume, adjusted_close FROM quotes WHERE symbol=? AND close IS NOT NULL "
                "ORDER BY date", (sym,))]
        return self.cache[sym]

    def ohlc(self, sym):
        return [AP._one_scale(r) for r in self._rows(sym)]      # одна шкала цен, как в боевом отборе

    def closes(self, sym, since):
        """(дата, сырое закрытие, скорректированное) — как в боевой сверке."""
        return [(r[0], float(r[3]), (float(r[5]) if r[5] is not None else None)) for r in self._rows(sym) if r[0] >= since]


def protocols():
    """Самый РАННИЙ непустой протокол скана за день и момент его готовности (по времени в имени + 30 мин на прогон).
    Ревью Codex 08.12: раньше брался последний протокол дня и датировался утром — вечерний скан становился «утренним»."""
    out = {}
    for f in sorted(LOGS.glob("ef_*.json")):
        if "swaps" in f.name or "__" in f.name:
            continue
        stamp = f.name[3:-5]                                  # YYYYMMDDTHHMMSSZ
        try:
            t = dt.datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        day = t.date().isoformat()
        if day in out:
            continue                                          # уже есть более ранний
        try:
            p = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (p.get("граф_отбор") or {}).get("провизорный_трек") or (p.get("граф_отбор") or {}).get("money_трек"):
            # готовность = момент записи файла протокола (конец прогона), но не раньше старта
            ready = dt.datetime.fromtimestamp(f.stat().st_mtime, tz=dt.timezone.utc)
            if ready < t or ready.date() != t.date():
                continue                                      # время окончания неизвестно — день не используем (не угадываем)
            out[day] = (p, ready)
    return out


def run(out_dir):
    """Рабочие папки дней — во временной папке (иначе вечерний чекпоинт унёс бы сотни файлов в git); в out_dir —
    только журнал ретро-проверки и итог."""
    import shutil
    import tempfile
    final = pathlib.Path(out_dir)
    final.mkdir(parents=True, exist_ok=True)
    out = pathlib.Path(tempfile.mkdtemp(prefix="ap_retro_"))
    res, journal = _run_in(out)
    for name in ("ap_retro.jsonl", "ap_retro.jsonl.anchor.json"):
        if (out / name).exists():
            shutil.copy2(out / name, final / name)
    shutil.rmtree(out, ignore_errors=True)
    return res, final / "ap_retro.jsonl"


def _run_in(out):
    journal = out / "ap_retro.jsonl"
    for f in (journal, pathlib.Path(str(journal) + ".anchor.json")):
        if f.exists():
            f.unlink()                                       # временный журнал ретро-проверки, не боевой
    state = out / "state"
    for f in state.glob("*.json") if state.exists() else []:
        f.unlink()
    cfg = AP.load_cfg()
    px = Prices()
    days = protocols()
    res = {"дней_с_протоколом": len(days), "дней": 0, "ставок": 0, "без_ставки": 0, "сбоев": 0, "ступени": {}, "допущены_к_суду": 0}
    for day, (p, ready) in sorted(days.items()):
        if not AP.is_trading_day(day, cfg):
            continue
        # перед решением дня — сверка по уже известным закрытиям (строго до этого дня): закрытая ставка не блокирует вход
        half = (cfg.get("schedule") or {}).get("nyse_half_days") or []
        known_until = (day if ready > A.session_close_utc(day, half)
                       else (dt.date.fromisoformat(day) - dt.timedelta(days=1)).isoformat())
        J.resolve_all(path=journal, fetch=lambda s, since, k=known_until: [b for b in px.closes(s, since) if b[0] <= k],
                      log=lambda *a: None)
        b = AP.Budget(cfg, day, limits=ZERO_LIMITS, month_total=0, spent_day=0, spent_month_ap=0)
        r = AP.run_day(day, cfg=cfg, llm=stub_llm, budget=b, scan_fn=lambda d, p=p: p, court_fn=no_court,
                       fetch=px.ohlc, journal=journal, out_dir=out, card_words_fn=lambda D, st, bet: None, now=ready,
                       log=lambda *a: None, estimate=lambda *a: 0.0, facts_db=DB)
        for st in (r.get("идеи") or {}).values():
            res["ступени"][st.get("ступень") or 0] = res["ступени"].get(st.get("ступень") or 0, 0) + 1
            res["допущены_к_суду"] += 1 if st.get("к_суду") else 0
        res["дней"] += 1
        res[{"ставка": "ставок", "без ставки": "без_ставки"}.get(r.get("статус"), "сбоев")] += 1
    J.resolve_all(path=journal, fetch=px.closes, log=lambda *a: None)
    return res, journal


def analyse(journal):
    bets, days = J.state(journal)
    closed = [b for b in bets.values() if b["исход"]]
    main = [b for b in closed if not b["ставка"].get("shadow")]
    sh = [b for b in closed if b["ставка"].get("shadow")]
    res = lambda bs: [{"результат": b["исход"]["результат"]} for b in bs]   # noqa: E731
    hit = lambda bs: [(b["ставка"]["p_кода"], 1 if b["исход"]["исход"] == "цель" else 0) for b in bs]   # noqa: E731
    bins = {}
    for p, y in hit(main + sh):
        k = min(int(p * 10), 9) / 10
        n, s = bins.get(k, (0, 0))
        bins[k] = (n + 1, s + y)
    kinds = {}
    for b in main:
        kinds[b["исход"]["исход"]] = kinds.get(b["исход"]["исход"], 0) + 1
    reasons = {}
    for d in days.values():
        if d["статус"] == "без ставки":
            why = (d.get("почему") or "нет кандидатов").split(";")[0].strip()
            why = why.split(" ")[0:4]
            reasons[" ".join(why)] = reasons.get(" ".join(why), 0) + 1
    return {"закрыто_ставок": len(main), "открыто_ставок": sum(1 for b in bets.values() if not b["ставка"].get("shadow") and not b["исход"]),
            "ставки": A.summarize(res(main)), "тени": A.summarize(res(sh)), "исходы_ставок": kinds,
            "заявленный_шанс_средний": round(sum(p for p, _ in hit(main)) / len(main), 4) if main else None,
            "brier_ставок": A.brier(hit(main)), "brier_теней": A.brier(hit(sh)),
            "калибровка_по_корзинам": {f"{k:.1f}": {"n": n, "доля_целей": round(s / n, 3)} for k, (n, s) in sorted(bins.items())},
            "причины_дней_без_ставки": dict(sorted(reasons.items(), key=lambda t: -t[1])[:8])}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run"])
    ap.add_argument("--out", default=str(ROOT / "reports" / "autopilot" / "retro"))
    a = ap.parse_args(argv)
    r, journal = run(a.out)
    an = analyse(journal)
    rep = {"прогон": r, "итог": an, "проверено": "слой кода (ставка, требования, отбор, вход, исход); модели — заглушки (П16)"}
    (pathlib.Path(a.out) / "retro_summary.json").write_text(json.dumps(rep, ensure_ascii=False, indent=1), encoding="utf-8")
    print(json.dumps(rep, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
