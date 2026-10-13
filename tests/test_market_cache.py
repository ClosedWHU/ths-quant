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
    assert fetcher.calls[1]["beg"] == "20261012"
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
