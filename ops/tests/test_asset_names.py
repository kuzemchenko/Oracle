# -*- coding: utf-8 -*-
"""Q-имена-бумаг (испытатель 22.12): «OLED (компанию не опознал)» про Universal Display."""
import io
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "ops"))
import bot_reports as R          # noqa: E402
import presentation_lint as L    # noqa: E402


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _no_db(monkeypatch):
    R._fund_cache.clear()
    monkeypatch.setattr(R, "_fundamentals_human", lambda t, db_path=None: None)


def test_eodhd_name_used_and_cached(monkeypatch):
    _no_db(monkeypatch)
    monkeypatch.setenv("EODHD_API_KEY", "x")
    calls = []

    def fake(req, timeout):
        calls.append(req.full_url)
        return _Resp(json.dumps({"Name": "Universal Display Corporation", "Type": "Common Stock",
                                 "Sector": "Technology"}).encode())
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake)
    name, desc = R._asset_human("OLED.US")
    assert name == "Universal Display" and "технологии" in desc
    assert R._asset_human("OLED.US")[0] == "Universal Display" and len(calls) == 1      # второй раз — из кэша
    assert "x" not in json.dumps(json.loads(R.NAMES_CACHE.read_text()))                 # ключ в кэш не попадает


def test_no_key_or_miss_stays_honest(monkeypatch):
    _no_db(monkeypatch)
    assert "компанию пока не опознал" in R._asset_human("ZZZZ.US")[1]
    monkeypatch.setenv("EODHD_API_KEY", "x")
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Resp(b"{}"))
    assert "компанию пока не опознал" in R._asset_human("ZZZZ.US")[1]
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: (_ for _ in ()).throw(AssertionError("кэш промаха")))
    assert "компанию пока не опознал" in R._asset_human("ZZZZ.US")[1]                 # промах помнится неделю


def test_ticker_as_name_is_not_a_name():
    assert L._bare_tickers("Падение у IGOV (IGOV.US).") == ["IGOV.US"]
    assert L._bare_tickers("Фонд iShares (IGOV.US) и Nvidia (NVDA.US).") == []
