"""报告与台账测试。全部离线合成数据，不碰网络。

图表类测试只断言"能产出非空 base64 PNG"，不断言像素——
matplotlib 的渲染正确性不该由我们复测。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.report import charts, render
from thsquant.store import ledger
from thsquant.trade.models import Position


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, "EQUITY_PATH", tmp_path / "equity.jsonl")
    monkeypatch.setattr(ledger, "TRADES_PATH", tmp_path / "trades.jsonl")
    yield


# ------------------------------------------------------------------ ledger

def test_equity_append_and_load_roundtrip():
    ledger.append_equity({"date": "2026-10-09", "equity": 100.0, "cash": 50.0})
    ledger.append_equity({"date": "2026-10-10", "equity": 103.0, "cash": 51.0})
    df = ledger.load_equity()
    assert len(df) == 2
    assert df.iloc[-1]["equity"] == 103.0


def test_equity_curve_dedups_by_date_last_wins():
    ledger.append_equity({"date": "2026-10-10", "equity": 100.0, "ts": 1})
    ledger.append_equity({"date": "2026-10-10", "equity": 105.0, "ts": 2})
    s = ledger.equity_curve()
    assert len(s) == 1
    assert s.iloc[0] == 105.0, "同日应取最后一条"


def test_equity_curve_empty_when_no_data():
    assert ledger.equity_curve().empty


def test_trades_append_and_load():
    ledger.append_trades([
        {"date": "2026-10-10", "side": "buy", "code": "510300", "shares": 100, "fee": 5.0},
        {"date": "2026-10-10", "side": "sell", "code": "510300", "shares": 100, "fee": 5.0},
    ])
    t = ledger.load_trades()
    assert len(t) == 2
    assert t["fee"].sum() == 10.0


# ------------------------------------------------------------------ charts

def _series(n=120):
    idx = pd.bdate_range("2024-01-01", periods=n)
    rets = np.random.default_rng(7).normal(0.0005, 0.01, n)
    return pd.Series(100 * np.cumprod(1 + rets), index=idx)


def test_equity_drawdown_returns_base64():
    eq = _series()
    b64 = charts.equity_drawdown(eq)
    assert b64, "多点权益应产出图表"
    assert len(b64) > 200


def test_equity_drawdown_with_benchmark():
    eq = _series()
    bench = _series(60) * 1.01
    b64 = charts.equity_drawdown(eq, bench)
    assert b64


def test_equity_drawdown_empty_series():
    assert charts.equity_drawdown(pd.Series(dtype=float)) == ""


def test_positions_bar_empty():
    assert charts.positions_bar([]) == ""


def test_positions_bar_renders():
    pos = [Position(code="510300", name="沪深300ETF", gdzh="G", mkcode="2",
                    balance=1000, available=1000, market_value=4000.0,
                    cost_price=3.8, pnl=200.0, pnl_ratio=0.05)]
    b64 = charts.positions_bar(pos, {"510300": 4.0})
    assert b64


def test_trades_timeline_empty():
    assert charts.trades_timeline(pd.DataFrame()) == ""


def test_trades_timeline_renders():
    t = pd.DataFrame([
        {"date": "2026-10-09", "side": "buy", "fee": 5.0},
        {"date": "2026-10-10", "side": "sell", "fee": 5.0},
    ])
    assert charts.trades_timeline(t)


# ------------------------------------------------------------------ render

def test_render_html_contains_blocks():
    html = render.render_html(
        "标题", "副标题",
        [{"type": "kpis", "items": [("总资产", "1,000,000", "元")]},
         {"type": "md", "text": "## 章节\n\n**加粗**"},
         {"type": "table", "columns": ["A", "B"], "rows": [[1, 2]]}],
        footer="footer")
    assert "标题" in html
    assert "class=\"kpi\"" in html
    assert "<table>" in html
    assert "footer" in html


def test_render_html_image_embed():
    b64 = "a" * 40
    html = render.render_html("t", "s", [{"type": "image", "alt": "图", "b64": b64}])
    assert f"base64,{b64}" in html


def test_save_html(tmp_path):
    p = render.save_html("<html></html>", tmp_path / "r.html")
    assert p.exists()


def test_md_fallback_without_markdown_it():
    html = render.render_html("t", "s", [{"type": "md", "text": "# x\n\n- a"}])
    assert "x" in html
