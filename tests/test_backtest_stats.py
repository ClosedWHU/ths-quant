"""回测统计模块测试：bootstrap / 蒙特卡洛 / walk-forward，全部合成数据。"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.backtest.stats import bootstrap_excess, monte_carlo_dd, walk_forward


def _series(values, start="2024-01-01"):
    idx = pd.bdate_range(start, periods=len(values))
    return pd.Series(values, index=idx, dtype=float)


# ------------------------------------------------------------------ bootstrap

def test_bootstrap_positive_excess_significant():
    rng = np.random.default_rng(1)
    bench = _series(rng.normal(0.0002, 0.01, 300))
    strat = bench + 0.001 + rng.normal(0, 0.0005, 300)   # 稳定日均超额 +0.1%
    out = bootstrap_excess(strat, bench, n=500)
    assert out["p_value"] == 0.0
    assert out["ci95"][0] > 0
    assert out["annual_excess"] == pytest.approx(0.001 * 244, rel=0.01)


def test_bootstrap_no_excess_not_significant():
    rng = np.random.default_rng(2)
    bench = _series(rng.normal(0, 0.01, 300))
    out = bootstrap_excess(bench, bench, n=500)          # 完全相同 → 超额恒 0
    assert out["p_value"] == 1.0, "零超额的 p 值应为 1（means<=0 恒成立）"


def test_bootstrap_too_short():
    out = bootstrap_excess(_series([0.01] * 10), _series([0.0] * 10))
    assert out["p_value"] is None and out["n"] == 10


# ------------------------------------------------------------------ 蒙特卡洛

def test_monte_carlo_dd_crash_clustering():
    """崩盘聚集的真实路径，回撤应差于绝大多数乱序路径（分位接近 1）。"""
    mild = [0.002] * 90
    crash = [-0.03] * 10
    r = _series(mild + crash + mild)
    out = monte_carlo_dd(r, n=200)
    assert out["actual_max_dd"] == pytest.approx(-0.26, abs=0.02)
    assert out["percentile_of_actual"] > 0.9
    assert out["mc_median_dd"] > out["actual_max_dd"], "乱序中位回撤应更浅"


def test_monte_carlo_dd_fields():
    rng = np.random.default_rng(3)
    out = monte_carlo_dd(_series(rng.normal(0.0005, 0.01, 200)), n=100)
    assert out["n_paths"] == 100
    assert 0.0 <= out["percentile_of_actual"] <= 1.0


# ------------------------------------------------------------------ walk-forward

def test_walk_forward_stitches_oos_returns():
    rng = np.random.default_rng(4)
    idx = pd.bdate_range("2024-01-01", periods=100)
    px = pd.DataFrame({
        "A": 100 * np.cumprod(1 + rng.normal(0.001, 0.01, 100)),
        "B": 100 * np.cumprod(1 + rng.normal(0.0005, 0.005, 100)),
    }, index=idx)

    def factory(params):
        w = {"A": params["wa"], "B": 1 - params["wa"]}

        def strat(date, hist, ctx=None):
            return dict(w)
        return strat

    grid = [{"wa": 1.0}, {"wa": 0.0}]
    out = walk_forward(px, grid, factory, train_days=40, test_days=15,
                       rebalance_every=5)
    # 100 根 bar：折数 = floor((100-40)/15) = 4
    assert len(out.folds) == 4
    assert len(out.stitched_equity) > 0
    assert "total_return" in out.metrics
    stab = out.param_stability()
    assert set(stab) == {"wa"} and len(stab["wa"]) == 4
    for f in out.folds:
        assert f.best_params["wa"] in (0.0, 1.0)
        assert f.train_return >= -1.0
