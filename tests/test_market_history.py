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


def test_tencent_history_rejects_truncation_even_with_few_rows(monkeypatch):
    """覆盖不到 beg 就必须报错，跟返回行数多少无关。

    旧守卫要求 len>=count 才报错：腾讯 qfq 实际只回 ~641 根（<2000），
    截断被静默接受，2.6 年数据冒充全量——2026-10-13 缓存污染事故根因之一。
    """
    payload = {"data": {"sh511010": {"qfqday": [
        ["2024-02-20", "130.038", "130.092", "130.200", "129.900", "1000"],
        ["2024-02-21", "130.100", "130.200", "130.300", "130.000", "1000"],
    ]}}}
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(payload))

    with pytest.raises(LookupError):
        _DefaultFetcher()._tencent_history("511010", "qfq", beg="20210101")  # count 默认 2000


def test_tencent_history_filters_rows_before_beg(monkeypatch):
    """增量拉取只保留 beg 之后的行，防止旧口径历史被整段覆盖。"""
    payload = {"data": {"sh511010": {"qfqday": [
        ["2026-10-09", "140.688", "140.737", "140.757", "140.688", "357094.000"],
        ["2026-10-12", "140.752", "140.818", "140.824", "140.737", "455094.000"],
        ["2026-10-13", "140.800", "140.860", "140.900", "140.780", "400000.000"],
    ]}}}
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResponse(payload))

    df = _DefaultFetcher()._tencent_history("511010", "qfq", beg="20261012")
    assert list(df["日期"]) == ["2026-10-12", "2026-10-13"]


def test_history_prefers_efinance_for_daily(monkeypatch):
    """日线主源必须是东财：历史缓存的前复权口径以东财为准，混源会污染信号。"""
    import efinance as ef
    fetcher = _DefaultFetcher()
    expected = pd.DataFrame({"日期": ["2026-10-12"], "收盘": ["140.818"]})
    monkeypatch.setattr(ef.stock, "get_quote_history", lambda *a, **k: expected)
    called = []
    monkeypatch.setattr(fetcher, "_tencent_history",
                        lambda *a, **k: called.append(1) or expected)

    df = fetcher.history("511010", beg="20220101", end="20500101", klt=KLT_DAILY, adjust="qfq")

    assert df is expected
    assert not called, "东财可用时不该碰腾讯"


def test_history_falls_back_to_tencent_when_efinance_fails(monkeypatch):
    import efinance as ef

    def boom(*a, **k):
        raise RuntimeError("东财被拒")

    fetcher = _DefaultFetcher()
    expected = pd.DataFrame({"日期": ["2026-10-12"], "收盘": ["140.818"]})
    monkeypatch.setattr(ef.stock, "get_quote_history", boom)
    monkeypatch.setattr(fetcher, "_tencent_history", lambda code, adjust, beg="": expected)

    df = fetcher.history("511010", beg="20261012", end="20500101", klt=KLT_DAILY, adjust="qfq")

    assert df is expected
