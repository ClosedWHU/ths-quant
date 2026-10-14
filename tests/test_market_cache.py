from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.data import market as market_mod
from thsquant.data.market import MarketData


class FakeFetcher:
    def __init__(self, frames):
        self.frames = frames
        self.calls = []

    def history(self, code, beg, end, klt, adjust):
        self.calls.append({"code": code, "beg": beg, "end": end, "klt": klt, "adjust": adjust})
        idx = min(len(self.calls) - 1, len(self.frames) - 1)
        return self.frames[idx].copy()


def _daily_frame(date, close, volume):
    return pd.DataFrame({
        "日期": [date.strftime("%Y-%m-%d")],
        "收盘": [close],
        "成交量": [volume],
    })


def _cache_file(tmp_path):
    _, path = market_mod._load_cache(tmp_path / "daily" / "511010_qfq.parquet")
    assert path is not None
    return path


def _set_mtime(path, ts):
    epoch = ts.to_pydatetime().timestamp()
    os.utime(path, (epoch, epoch))


def test_incomplete_today_bar_is_refetched(tmp_path, monkeypatch):
    today = pd.Timestamp("2026-10-12")
    morning = today.replace(hour=10, minute=0)
    incomplete = _daily_frame(today, 140.771, 2437)
    complete = _daily_frame(today, 140.818, 455094)
    fetcher = FakeFetcher([incomplete, complete])
    monkeypatch.setattr(market_mod, "_now", lambda: morning)

    first = MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")
    assert first.iloc[-1]["close"] == pytest.approx(140.771)
    assert len(fetcher.calls) == 1

    second = MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")
    assert len(fetcher.calls) == 2
    assert fetcher.calls[1]["beg"] == "20260912", "增量要带 30 天重叠窗口（qfq 重定基检测）"
    assert second.iloc[-1]["close"] == pytest.approx(140.818)


def test_stale_intraday_cache_is_finalized_after_close(tmp_path, monkeypatch):
    today = pd.Timestamp("2026-10-12")
    morning = today.replace(hour=10, minute=0)
    close_later = today.replace(hour=16, minute=0)
    incomplete = _daily_frame(today, 140.771, 2437)
    complete = _daily_frame(today, 140.818, 455094)
    fetcher = FakeFetcher([incomplete, complete])

    monkeypatch.setattr(market_mod, "_now", lambda: morning)
    MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")
    _set_mtime(_cache_file(tmp_path), morning)

    monkeypatch.setattr(market_mod, "_now", lambda: close_later)
    df = MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")
    assert len(fetcher.calls) == 2
    assert df.iloc[-1]["close"] == pytest.approx(140.818)


def test_completed_cache_is_not_refetched(tmp_path, monkeypatch):
    today = pd.Timestamp("2026-10-12")
    morning = today.replace(hour=10, minute=0)
    after_close = today.replace(hour=16, minute=0)
    cache_time = today.replace(hour=15, minute=10)
    incomplete = _daily_frame(today, 140.771, 2437)
    complete = _daily_frame(today, 140.818, 455094)
    fetcher = FakeFetcher([incomplete, complete])

    monkeypatch.setattr(market_mod, "_now", lambda: morning)
    MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")
    _set_mtime(_cache_file(tmp_path), cache_time)

    monkeypatch.setattr(market_mod, "_now", lambda: after_close)
    df = MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")
    assert len(fetcher.calls) == 1
    assert df.iloc[-1]["close"] == pytest.approx(140.771)


# ------------------------------------------------------------------ 复权口径

def _frame(*rows) -> pd.DataFrame:
    """rows: (Timestamp, close)。多行中文列帧，FakeFetcher 用。"""
    return pd.DataFrame({
        "日期": [r[0].strftime("%Y-%m-%d") for r in rows],
        "收盘": [str(r[1]) for r in rows],
        "成交量": ["1000"] * len(rows),
    })


def test_basis_mismatch_helper():
    d1, d2 = pd.Timestamp("2026-10-12"), pd.Timestamp("2026-10-13")
    cached = pd.DataFrame({"date": [d1, d2], "close": [100.0, 101.0]})
    same = pd.DataFrame({"date": [d1, d2], "close": [100.0, 101.2]})
    diff = pd.DataFrame({"date": [d1, d2], "close": [107.0, 108.0]})
    assert not market_mod._basis_mismatch(cached, same)
    assert market_mod._basis_mismatch(cached, diff)
    # 只有最后一天不同（盘中不完整 bar 更新）→ ignore_last 后不算冲突
    tail_only = pd.DataFrame({"date": [d1, d2], "close": [100.0, 108.0]})
    assert market_mod._basis_mismatch(cached, tail_only)
    assert not market_mod._basis_mismatch(cached, tail_only, ignore_last=True)


def test_basis_mismatch_triggers_full_rebuild(tmp_path, monkeypatch):
    """缓存是东财口径、增量是别家口径（偏差 7%）→ 禁止合并，单一来源全量重建。

    2026-10-13 事故：腾讯 qfq 增量拼进东财口径缓存，拼接点出现假跳变，
    全区间回测从 +65.6% 掉到 -2.8%，实盘信号被污染。
    """
    d1, d2 = pd.Timestamp("2026-10-12"), pd.Timestamp("2026-10-13")
    morning, after_close = d2.replace(hour=10), d2.replace(hour=16, minute=30)
    fetcher = FakeFetcher([
        _frame((d1, 100.0), (d2, 101.0)),      # #1 建缓存（东财口径）
        _frame((d1, 107.0), (d2, 108.0)),      # #2 增量（异口径，+7%）
        _frame((d1, 100.0), (d2, 101.4)),      # #3 全量重建（口径一致）
    ])
    monkeypatch.setattr(market_mod, "_now", lambda: morning)
    MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")
    _set_mtime(_cache_file(tmp_path), morning)

    monkeypatch.setattr(market_mod, "_now", lambda: after_close)
    df = MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")

    assert len(fetcher.calls) == 3, "应触发一次全量重建"
    assert fetcher.calls[2]["beg"] == "20261001", "重建要从头拉"
    assert list(df["close"]) == [pytest.approx(100.0), pytest.approx(101.4)], \
        "异口径的 107/108 绝不能进结果"


def test_intraday_last_bar_update_is_not_basis_mismatch(tmp_path, monkeypatch):
    """最后一天盘中价 → 收盘价的正常更新（差 2.4% > 容差）不该触发重建。"""
    d1, d2 = pd.Timestamp("2026-10-12"), pd.Timestamp("2026-10-13")
    morning, after_close = d2.replace(hour=10), d2.replace(hour=16, minute=30)
    fetcher = FakeFetcher([
        _frame((d1, 100.0), (d2, 101.0)),      # 盘中快照
        _frame((d2, 103.4)),                   # 同日收盘定稿（合法差异）
    ])
    monkeypatch.setattr(market_mod, "_now", lambda: morning)
    MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")
    _set_mtime(_cache_file(tmp_path), morning)

    monkeypatch.setattr(market_mod, "_now", lambda: after_close)
    df = MarketData(cache_dir=tmp_path, fetcher=fetcher).daily("511010", start="20261001")

    assert len(fetcher.calls) == 2, "不该触发重建"
    assert df.iloc[-1]["close"] == pytest.approx(103.4)
    assert df.iloc[0]["close"] == pytest.approx(100.0)
