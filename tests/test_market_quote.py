"""实时行情单位约定测试：源是百分数，RealtimeQuote 统一成小数。

2026-10-14 修复的 bug：pct_chg 直存百分数导致下游把 +0.5% 当 +50%——
追涨阈值 CHASE_DAY_SPIKE=0.07 从 0.07% 就误触发，货币 ETF 的 ±0.02%
微动被 Evidence 行显示成 ±2%，LLM 审核据此错砍防御仓。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.data import market as market_mod
from thsquant.data.market import MarketData, _DefaultFetcher


class FakeResp:
    def __init__(self, text):
        self.text = text
        self.encoding = ""


def _tencent_payload(fields: dict[str, str]) -> str:
    f = [""] * 48
    for k, v in fields.items():
        f[int(k)] = v
    return 'v_sh511010="' + "~".join(f) + '";'


def test_tencent_parser_returns_percent(monkeypatch):
    payload = _tencent_payload({
        "1": "国债ETF", "2": "511010", "3": "140.881", "4": "140.853",
        "5": "140.86", "30": "20261014101500", "32": "0.02",
        "33": "140.90", "34": "140.80", "36": "1000", "37": "140",
    })
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp(payload))
    d = _DefaultFetcher()._tencent_one("511010")
    assert d["pct_chg"] == pytest.approx(0.02), "源字段保持百分数（0.02=0.02%）"


def test_quote_normalizes_pct_chg_to_fraction(monkeypatch, tmp_path):
    """RealtimeQuote.pct_chg 必须是小数：0.02% → 0.0002。"""
    payload = _tencent_payload({
        "1": "国债ETF", "2": "511010", "3": "140.881", "4": "140.853",
        "5": "140.86", "30": "20261014101500", "32": "0.02",
        "33": "140.90", "34": "140.80", "36": "1000", "37": "140",
    })
    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp(payload))
    md = MarketData(cache_dir=tmp_path)
    q = md.quote("511010")
    assert q is not None
    assert q.price == pytest.approx(140.881)
    assert q.pct_chg == pytest.approx(0.0002), "债券ETF日波动 0.02%，绝不能是 2%"


def test_sina_parser_percent_and_normalization(monkeypatch, tmp_path):
    fields = [""] * 33
    fields[0] = "国债ETF"
    fields[1] = "140.86"      # 今开
    fields[2] = "140.00"      # 昨收
    fields[3] = "140.028"     # 现价 (+0.02%)
    fields[4] = "140.90"
    fields[5] = "140.80"
    fields[8] = "100000"      # 股
    fields[9] = "1400000"     # 元
    fields[30] = "2026-10-14"
    fields[31] = "10:15:00"
    sina_text = 'var hq_str_sh511010="' + ",".join(fields) + '";'

    import requests

    def fake_get(url, *a, **k):
        if "sinajs" in url:
            return FakeResp(sina_text)
        raise AssertionError("应走新浪")

    monkeypatch.setattr(requests, "get", fake_get)
    fetcher = _DefaultFetcher()
    monkeypatch.setattr(fetcher, "_tencent_one", lambda code: None)  # 强制走新浪
    d = fetcher._sina_one("511010")
    assert d["pct_chg"] == pytest.approx(0.02, abs=1e-6), "新浪源也是百分数"

    md = MarketData(cache_dir=tmp_path, fetcher=fetcher)
    q = md.quote("511010")
    assert q.pct_chg == pytest.approx(0.0002, abs=1e-8)

