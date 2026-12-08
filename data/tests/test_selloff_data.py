# -*- coding: utf-8 -*-
"""Тесты загрузчиков модуля «Режим распродажи» (этап 1): data/fred.py, data/selloff_data.py.
Сеть не трогаем — только чистые функции и схема во временной базе."""
import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from data import fred as F            # noqa: E402
from data import selloff_data as S    # noqa: E402


def test_fred_csv_skips_missing_dots():
    txt = "observation_date,DGS10\n2020-01-01,.\n2020-01-02,1.88\n2020-01-03,\n2020-01-06,1.81\n"
    assert F.parse_csv(txt) == [("2020-01-02", 1.88), ("2020-01-06", 1.81)]


def test_fred_api_json_skips_dots_and_rejects_error():
    obj = {"observations": [{"date": "2020-01-01", "value": "."}, {"date": "2020-01-02", "value": "1.88"}]}
    assert F.parse_api(obj) == [("2020-01-02", 1.88)]
    try:
        F.parse_api({"error_code": 400, "error_message": "Bad Request"})
    except ValueError:
        return
    raise AssertionError("ошибка API принята за данные")


def test_fred_csv_rejects_html():
    try:
        F.parse_csv("<html>blocked</html>")
    except ValueError:
        return
    raise AssertionError("HTML принят за данные")


def test_fred_tables_separate_from_quotes(tmp_path):
    con = F.db_connect(tmp_path / "t.db")
    F.upsert(con, "DGS10", [("2020-01-02", 1.88)])
    F.upsert(con, "DGS10", [("2020-01-02", 1.88)])          # идемпотентно
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "quotes" not in names
    assert F.status(con) == [("DGS10", "2020-01-02", "2020-01-02", 1)]


def test_selloff_schema_does_not_create_quotes(tmp_path):
    con = S.db_connect(tmp_path / "t.db")
    names = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"selloff_quotes", "sp500_membership", "selloff_fundamentals"} <= names
    assert "quotes" not in names


def test_ttm_fundamentals_full_and_missing():
    f = {"General": {"Name": "X", "Type": "Common Stock"},
         "Highlights": {"EBITDA": "100"},
         "Financials": {
             "Balance_Sheet": {"quarterly": {"2026-09-30": {"netDebt": None, "shortLongTermDebtTotal": "50",
                                                            "cashAndShortTermInvestments": "20"},
                                             "2026-06-30": {"netDebt": "999"}}},
             "Cash_Flow": {"quarterly": {d: {"freeCashFlow": "10"} for d in
                                         ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30"]}}}}
    t = S.ttm_fundamentals(f)
    assert t["net_debt"] == 30.0 and t["net_debt_date"] == "2026-09-30"   # самый свежий квартал, долг − деньги
    assert t["ebitda_ttm"] == 100.0
    assert t["fcf_ttm"] == 40.0 and t["fcf_quarters"] == 4                  # ровно 4 последних квартала
    e = S.ttm_fundamentals({"General": {"Type": "ETF"}})
    assert e["net_debt"] is None and e["ebitda_ttm"] is None and e["fcf_ttm"] is None   # П8: нет — None, не 0


def test_ttm_fcf_incomplete_is_none():
    f = {"Financials": {"Cash_Flow": {"quarterly": {"2026-09-30": {"freeCashFlow": "10"},
                                                    "2026-06-30": {"freeCashFlow": None}}}}}
    assert S.ttm_fundamentals(f)["fcf_ttm"] is None


def test_membership_keeps_repeated_periods(tmp_path):
    con = S.db_connect(tmp_path / "t.db")
    con.executemany("INSERT OR REPLACE INTO sp500_membership VALUES (?,?,?,?,?,?,?)",
                    [("X", "X", "2001-01-01", "2005-01-01", 0, 0, ""),
                     ("X", "X", "2010-01-01", None, 1, 0, "")])
    assert con.execute("SELECT COUNT(*) FROM sp500_membership").fetchone()[0] == 2
