# -*- coding: utf-8 -*-
"""Тесты data/: сеть EODHD закрыта — выплаты (/div) по умолчанию пустые, тест подставляет свои при нужде."""
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def _no_eodhd_network(monkeypatch):
    from data import eodhd as E
    monkeypatch.setattr(E, "fetch_distributions", lambda *a, **k: [])
    yield
