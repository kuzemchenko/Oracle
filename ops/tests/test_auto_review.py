# -*- coding: utf-8 -*-
"""Тесты автопетли §25 (ops/auto_review.py): числа разбора, дозор с дедупом, канал заметок.
Герметично: все пути — во временном каталоге, боевые журналы не читаются и не пишутся."""
import datetime
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "ops"))

import auto_review as AR                      # noqa: E402

NOW = datetime.datetime(2026, 7, 9, 21, 15, tzinfo=datetime.timezone.utc)


def _write_jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    return path


def _journals(tmp_path, money_seal_day="2026-06-28"):
    """Минимальные журналы: money-печать (давняя), провизорная + её исход, edge_forward печать."""
    preds = _write_jsonl(tmp_path / "predictions.jsonl", [
        {"hash": "m1", "kind": "cascade_money", "asset": "OXY.US",
         "sealed_at": f"{money_seal_day}T09:00:00+00:00", "probability": 0.8},
        {"hash": "p1", "kind": "cascade_provisional", "asset": "FRO.US",
         "sealed_at": "2026-07-05T09:00:00+00:00", "probability": 0.9},
        {"hash": "e1", "kind": "edge_forward", "asset": "GEV.US",
         "sealed_at": "2026-07-05T07:30:00+00:00", "probability": 0.6},
    ])
    outs = _write_jsonl(tmp_path / "outcomes.jsonl", [
        {"hash": "p1", "kind": "cascade_provisional", "asset": "FRO.US", "probability": 0.9,
         "outcome": 0, "direction": "лонг", "resolve_by": "2026-07-08",
         "resolved_at": "2026-07-08T21:00:00+00:00"},
    ])
    funnel = tmp_path / "funnel_logs"
    _write_jsonl(funnel / "ef_1.json", [])  # создаём каталог
    (funnel / "ef_1.json").write_text(json.dumps({
        "ts": "2026-07-08T09:00:01+00:00",
        "внимание_покрытие": {"покрытие": 0.5},
        "граф_отбор": {"запечатано": {"money": 0},
                       "money_трек": [{"актив": "EEM.US"}],
                       "суд_money": {"EEM.US": {"исход": "РАЗБИТА", "балл": 0.83,
                                                "почему_возможность": "r2=0"}}},
    }, ensure_ascii=False), encoding="utf-8")
    promo = tmp_path / "promotions" / "report.json"
    promo.parent.mkdir(parents=True, exist_ok=True)
    promo.write_text(json.dumps({"n_edges": 3, "n_promote": 0, "promotions": {},
                                 "stats": {}}), encoding="utf-8")
    return {"predictions_path": preds, "outcomes_path": outs,
            "funnel_glob": str(funnel / "ef_*.json"), "promo_path": promo}


def test_compute_review_числа(tmp_path, monkeypatch):
    monkeypatch.setattr(AR.SEAL, "read_predictions",
                        lambda p=None: [json.loads(l) for l in open(p, encoding="utf-8")])
    j = _journals(tmp_path)
    r = AR.compute_review(now=NOW, **j)
    assert r["треки"]["money"]["запечатано"] == 1
    assert r["треки"]["money"]["исходов"] == 0
    assert r["треки"]["provisional"]["исходов"] == 1
    assert r["треки"]["provisional"]["brier"] == 0.81      # (0.9-0)^2
    assert r["треки"]["edge_forward"]["запечатано"] == 1 and r["треки"]["edge_forward"]["зреет"] == 1
    assert r["money_засуха_дней"] == 11                     # 28.06 → 09.07
    assert r["суд_7д"]["судов"] == 1 and r["суд_7д"]["разбито"] == 1
    assert r["худшие_промахи_7д"][0]["актив"] == "FRO.US"
    assert r["внимание_покрытие_7д"] == 0.5
    assert r["промоушен"]["n_promote"] == 0


def test_weekly_пишет_отчёт_и_заметку(tmp_path, monkeypatch):
    monkeypatch.setattr(AR.SEAL, "read_predictions",
                        lambda p=None: [json.loads(l) for l in open(p, encoding="utf-8")])
    j = _journals(tmp_path)
    notices = tmp_path / "notices.jsonl"
    AR.run_weekly(notices_path=notices, reports_dir=tmp_path / "rep", now=NOW, **j)
    md = list((tmp_path / "rep").glob("review_*.md"))
    assert md and "Авторазбор §25" in md[0].read_text(encoding="utf-8")
    notice = json.loads(notices.read_text(encoding="utf-8").splitlines()[0])
    assert "пятничный разбор" in notice["text"].lower() and "до точки б1" in notice["text"].lower()   # аудит 03.11: сводка про продукт
    assert "постоянного прогноза" in notice["text"]          # расшифровка: сравнение с базой трека (ре-гейт №2)


def test_watch_дедуп_состояний(tmp_path, monkeypatch):
    """Дозор: засуха ≥7 дн. алертит ОДИН раз на ступень; суд <4 судов молчит; повтор — тишина."""
    monkeypatch.setattr(AR.SEAL, "read_predictions",
                        lambda p=None: [json.loads(l) for l in open(p, encoding="utf-8")])
    j = _journals(tmp_path)                                 # засуха 11 дн., судов 1 (<4)
    # испытатель 15.12: без этого тест читал БОЕВУЮ дорожную карту и падал, как только этап там буксует
    monkeypatch.setattr(AR, "ROADMAP_STATE", tmp_path / "нет_карты.yaml")
    notices = tmp_path / "notices.jsonl"
    state = tmp_path / "state.json"
    r1 = AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=None, **j)
    assert r1["засуха_дней"] == 11
    lines = notices.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and "ДЕНЕЖНОЙ" in json.loads(lines[0])["text"]
    assert json.loads(lines[0]).get("silent") is True          # владелец 04.11: служебное — не в Telegram
    r2 = AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=None, **j)  # повтор — дедуп
    assert len(notices.read_text(encoding="utf-8").splitlines()) == 1
    assert r2["fired"] == []


def test_watch_промоушен_доступен(tmp_path, monkeypatch):
    monkeypatch.setattr(AR.SEAL, "read_predictions",
                        lambda p=None: [json.loads(l) for l in open(p, encoding="utf-8")])
    j = _journals(tmp_path, money_seal_day="2026-07-09")    # засухи нет — изолируем сигнал
    json.dump({"n_edges": 3, "n_promote": 1,
               "promotions": {"VRT.US->GEV.US@lag30": {"promote": True}}, "stats": {}},
              open(j["promo_path"], "w", encoding="utf-8"))
    notices = tmp_path / "notices.jsonl"
    state = tmp_path / "state.json"
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=None, **j)
    lines = [json.loads(l) for l in notices.read_text(encoding="utf-8").splitlines()]
    assert any("КОРРЕКТИРОВКА ДОСТУПНА" in n["text"] for n in lines)
    assert all("--apply" in n["text"] for n in lines if "КОРРЕКТИРОВКА" in n["text"])
    # повтор без нового отчёта — тишина (дедуп по mtime)
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=None, **j)
    assert len(notices.read_text(encoding="utf-8").splitlines()) == len(lines)


def test_weekly_edge_candidates_section(tmp_path, monkeypatch):
    """Э4(ж), решение №7: недельный отчёт показывает добавленные за неделю кандидат-рёбра."""
    monkeypatch.setattr(AR.SEAL, "read_predictions",
                        lambda p=None: [json.loads(l) for l in open(p, encoding="utf-8")])
    j = _journals(tmp_path)
    cand = _write_jsonl(tmp_path / "edge_candidates.jsonl", [
        {"ts": "2026-07-05T09:00:00+00:00", "edge_key": "VRT.US->NEW.US@lag0",
         "событие": "ai_power", "сегмент": "трансформаторы"},          # в окне 7д (NOW=09.07)
        {"ts": "2026-06-01T09:00:00+00:00", "edge_key": "OLD.US->X.US@lag0",
         "событие": "старое", "сегмент": "s"},                          # вне окна
    ])
    r = AR.compute_review(now=NOW, candidates_path=cand, **j)
    ec = r["рёбра_кандидаты"]
    assert ec["всего_в_реестре"] == 2 and ec["за_7д"] == 1
    assert ec["рёбра_7д"][0]["ребро"] == "VRT.US->NEW.US@lag0"
    md = AR.render_md(r)
    assert "Добавленные рёбра за неделю" in md and "VRT.US->NEW.US@lag0" in md


def test_weekly_edge_candidates_empty_registry(tmp_path, monkeypatch):
    monkeypatch.setattr(AR.SEAL, "read_predictions",
                        lambda p=None: [json.loads(l) for l in open(p, encoding="utf-8")])
    j = _journals(tmp_path)
    r = AR.compute_review(now=NOW, candidates_path=tmp_path / "нет_файла.jsonl", **j)
    assert r["рёбра_кандидаты"]["всего_в_реестре"] == 0
    assert "Реестр кандидат-рёбер пуст" in AR.render_md(r)


def test_watch_github_тишина_и_дедуп_ступеней(tmp_path, monkeypatch):
    """v3/V1 (аудит 03.11: порог 2 дня по СЕРВЕРНОМУ чекпоинту): старше 2 дней → заметка; та же
    ступень — молчим; рост ступени — шумим снова; ожил — сброс."""
    j = _journals(tmp_path, money_seal_day="2026-07-08")   # без засухи, чтобы изолировать сигнал
    notices, state = tmp_path / "notices.jsonl", tmp_path / "st.json"
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=5, **j)
    rows = [json.loads(x) for x in notices.read_text("utf-8").splitlines()]
    assert any("не доезжали до GitHub 5 дн" in r["text"] for r in rows), "алерт тишины GitHub не ушёл"
    n1 = len(rows)
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=5, **j)
    assert len([x for x in notices.read_text("utf-8").splitlines()]) == n1, "дедуп ступени не сработал"
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=7, **j)
    rows = [json.loads(x) for x in notices.read_text("utf-8").splitlines()]
    assert any("7 дн" in r["text"] for r in rows), "новая ступень (7 дн) должна шуметь"
    # чекпоинт ожил → состояние сброшено, следующий застой шумит заново
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=0, **j)
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=2, **j)
    rows = [json.loads(x) for x in notices.read_text("utf-8").splitlines()]
    assert any("2 дн" in r["text"] for r in rows)


def test_watch_github_офлайн_не_шумит(tmp_path):
    """Нет сети (None) — дозор не падает и не алертит про GitHub."""
    j = _journals(tmp_path, money_seal_day="2026-07-08")
    notices, state = tmp_path / "notices.jsonl", tmp_path / "st.json"
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=None, **j)
    text = notices.read_text("utf-8") if notices.exists() else ""
    assert "не доезжали до GitHub" not in text


def test_watch_буксовка_этапа_вопрос_развилка(tmp_path):
    """v3/V1: stuck_count>=2 в roadmap_state → вопрос владельцу; дедуп по (этап, счётчик)."""
    j = _journals(tmp_path, money_seal_day="2026-07-08")
    notices, state = tmp_path / "notices.jsonl", tmp_path / "st.json"
    rm = tmp_path / "roadmap_state.yaml"
    rm.write_text(
        "этапы:\n"
        "  V2:\n"
        "    название: \"Кнопки и петля\"\n"
        "    stuck_count: 2\n"
        "    blocked_on: \"нужна Подпись-1: показывать идею до суда?\"\n"
        "  V0:\n"
        "    название: \"Идея дня\"\n"
        "    stuck_count: 0\n", encoding="utf-8")
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=None,
                 roadmap_path=rm, **j)
    rows = [json.loads(x) for x in notices.read_text("utf-8").splitlines()]
    boost = [r for r in rows if "буксует" in r["text"]]
    assert len(boost) == 1 and "V2" in boost[0]["text"] and "Подпись-1" in boost[0]["text"]
    # повтор при том же счётчике — молчит; счётчик вырос — шумит снова
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=None,
                 roadmap_path=rm, **j)
    assert sum("буксует" in json.loads(x)["text"] for x in notices.read_text("utf-8").splitlines()) == 1
    rm.write_text(rm.read_text(encoding="utf-8").replace("stuck_count: 2", "stuck_count: 3"), encoding="utf-8")
    AR.run_watch(notices_path=notices, state_path=state, now=NOW, push_age_days=None,
                 roadmap_path=rm, **j)
    assert sum("буксует" in json.loads(x)["text"] for x in notices.read_text("utf-8").splitlines()) == 2


def test_watch_битый_roadmap_не_роняет_дозор(tmp_path):
    j = _journals(tmp_path, money_seal_day="2026-07-08")
    rm = tmp_path / "roadmap_state.yaml"
    rm.write_text("этапы: [незакрытая: {скобка", encoding="utf-8")
    AR.run_watch(notices_path=tmp_path / "n.jsonl", state_path=tmp_path / "s.json",
                 now=NOW, push_age_days=None, roadmap_path=rm, **j)


# ── аудит 03.11: датчики V1 там, где процесс уже ломался ────────────────────────────────────────
def test_v1_sensors_crontab_queue_week_odds(tmp_path):
    import datetime as _dt
    import json as _json
    import auto_review as AR
    ct = tmp_path / "crontab.txt"
    ct.write_text("# комментарий\n5 * * * *   a  b\n0 22 * * * checkpoint\n# 10 8 * * 2,4 week_odds\n", encoding="utf-8")
    assert AR.crontab_missing(ct, installed_text="5 * * * * a b\n") == ["0 22 * * * checkpoint"]
    assert AR.crontab_missing(ct, installed_text="5 * * * * a b\n0 22 * * *  checkpoint\n") == []
    q = tmp_path / "dd.jsonl"
    q.write_text("".join(_json.dumps(r, ensure_ascii=False) + "\n" for r in [
        {"ts": "2026-11-03T07:40:00+00:00", "run_id": "h_2026-11-02_MP", "asset": "MP.US", "status": "queued"},
        {"ts": "2026-11-04T08:00:00+00:00", "run_id": "h_x", "asset": "X.US", "status": "queued"}]), encoding="utf-8")
    now = _dt.datetime(2026, 11, 4, 21, 15, tzinfo=_dt.timezone.utc)
    assert AR.deep_dive_waiting(now, queue_path=q) == [("h_2026-11-02_MP", "MP.US", "2026-11-03")]
    tue = _dt.datetime(2026, 11, 10, 21, 15, tzinfo=_dt.timezone.utc)
    wo = tmp_path / "wo"
    wo.mkdir()
    assert AR.week_odds_missed(tue, out_dir=wo, presentation={"week_odds_push": True}) is True
    (wo / "wo_20261110T081000Z.json").write_text("{}", encoding="utf-8")
    assert AR.week_odds_missed(tue, out_dir=wo, presentation={"week_odds_push": True}) is False
    assert AR.week_odds_missed(tue, out_dir=tmp_path / "none", presentation={"week_odds_push": False}) is False
    wed = _dt.datetime(2026, 11, 11, 21, 15, tzinfo=_dt.timezone.utc)
    assert AR.week_odds_missed(wed, out_dir=tmp_path / "none", presentation={"week_odds_push": True}) is False
