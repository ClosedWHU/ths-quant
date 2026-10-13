from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.data.market import KLT_DAILY, _DefaultFetcher


class FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def test_tencent_history_parses_daily_rows(monkeypatch):
    payload = {"data": {"sh511010": {"qfqday": [
        ["2026-10-09", "140.688", "140.737", "140.757", "140.688", "357094.000"],
        ["2026-10-12", "140.752", "140.818", "140.824", "140.737", "455094.000"],
    ]}}}
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(payload))

    df = _DefaultFetcher()._tencent_history("511010", "qfq")

    assert list(df["日期"]) == ["2026-10-09", "2026-10-12"]
    assert float(df.iloc[-1]["收盘"]) == pytest.approx(140.818)
    assert float(df.iloc[-1]["成交量"]) == pytest.approx(455094.0)


def test_tencent_history_rejects_partial_coverage(monkeypatch):
    payload = {"data": {"sh511010": {"qfqday": [
        ["2026-10-09", "140.688", "140.737", "140.757", "140.688", "357094.000"],
        ["2026-10-12", "140.752", "140.818", "140.824", "140.737", "455094.000"],
    ]}}}
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(payload))

    with pytest.raises(LookupError):
        _DefaultFetcher()._tencent_history("511010", "qfq", beg="20220101", count=2)


def test_history_prefers_tencent_for_daily(monkeypatch):
    fetcher = _DefaultFetcher()
    expected = pd.DataFrame({"日期": ["2026-10-12"], "收盘": ["140.818"]})
    monkeypatch.setattr(fetcher, "_tencent_history", lambda code, adjust, beg="": expected)

    df = fetcher.history("511010", beg="20220101", end="20500101", klt=KLT_DAILY, adjust="qfq")

    assert df is expected
