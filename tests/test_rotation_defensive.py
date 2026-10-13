from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.strategy.rotation import RotationStrategy


def _hist() -> pd.DataFrame:
    idx = pd.date_range("2026-01-01", periods=60, freq="D")
    n = len(idx)
    return pd.DataFrame({
        "510300": np.linspace(5.0, 4.0, n),
        "518880": np.linspace(9.0, 8.0, n),
        "511010": np.linspace(140.0, 143.0, n),
        "511880": np.linspace(100.0, 100.5, n),
    }, index=idx)


def test_defensive_top2_ignores_rsi_by_default(monkeypatch):
    hist = _hist()
    strat = RotationStrategy(kd=2, defensive_rsi_filter=False)
    monkeypatch.setattr(strat, "_rsi_overbought", lambda s: True)

    assert strat.regime_on(hist) is False
    signal = strat(hist.index[-1], hist, {"drawdown": 0.0})

    assert set(signal) == {"511010", "511880"}
    assert signal["511010"] == pytest.approx(0.8)
    assert signal["511880"] == pytest.approx(0.2)


def test_defensive_rsi_filter_can_be_enabled(monkeypatch):
    hist = _hist()
    strat = RotationStrategy(kd=2, defensive_rsi_filter=True)
    monkeypatch.setattr(strat, "_rsi_overbought", lambda s: True)

    assert strat(hist.index[-1], hist, {"drawdown": 0.0}) == {}


def test_defensive_top_weight_is_configurable(monkeypatch):
    hist = _hist()
    strat = RotationStrategy(kd=2, defensive_rsi_filter=False, defensive_top_weight=0.7)
    monkeypatch.setattr(strat, "_rsi_overbought", lambda s: True)

    signal = strat(hist.index[-1], hist, {"drawdown": 0.0})

    assert signal["511010"] == pytest.approx(0.7)
    assert signal["511880"] == pytest.approx(0.3)


def test_single_defensive_pick_gets_full_weight(monkeypatch):
    hist = _hist()
    strat = RotationStrategy(kd=2, defensive=["511010"], defensive_rsi_filter=False)
    monkeypatch.setattr(strat, "_rsi_overbought", lambda s: True)

    assert strat(hist.index[-1], hist, {"drawdown": 0.0}) == {"511010": 1.0}
