"""回测引擎的正确性测试。用合成价格，不碰网络。

重点守五条：T+1、费用真的扣了、不允许杠杆、weight_fn 看不到未来、熔断真的降仓。
这五条任何一条错了，回测收益就是假的，而假回测比没有回测更危险。
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.backtest.engine import CostModel, compute_metrics, run_backtest
from thsquant.strategy.rotation import Breaker, RotationStrategy


def make_prices(n=60, codes=("A", "B"), seed=1, drift=0.001):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-01", periods=n)
    data = {}
    for j, c in enumerate(codes):
        rets = rng.normal(drift, 0.02, n)
        data[c] = 100 * np.cumprod(1 + rets)
    return pd.DataFrame(data, index=idx)


def const_weights(w):
    def f(date, hist, ctx=None):
        return dict(w)
    return f


# ------------------------------------------------------------------ T+1

def test_no_same_day_round_trip():
    """同一天买入的标的当天不能被卖出。"""
    px = make_prices()
    seen = {}

    def f(date, hist, ctx=None):
        i = len(hist)
        if i == 5:
            return {"A": 1.0}
        if i == 6:
            return {}          # 次日清仓，应当允许
        return None if i < 5 else {}

    res = run_backtest(px, f, rebalance_every=1)
    buys = res.trades[res.trades["side"] == "buy"]
    sells = res.trades[res.trades["side"] == "sell"]
    assert len(buys) == 1
    assert len(sells) == 1
    assert sells.iloc[0]["date"] > buys.iloc[0]["date"], "T+1：不能当日买当日卖"


# ------------------------------------------------------------------ 费用

def test_fees_reduce_equity():
    """一次完整往返后，权益必须低于初始资金（费用+滑点真的扣了）。"""
    px = make_prices(drift=0.0)  # 零漂移，纯费用效应
    px[:] = 100.0               # 价格恒定，收益只来自费用

    def f(date, hist, ctx=None):
        i = len(hist)
        if i == 2:
            return {"A": 1.0}
        if i == 10:
            return {}
        return None if i < 2 else {}

    res = run_backtest(px, f, rebalance_every=1, costs=CostModel(), initial=1_000_000)
    assert res.equity.iloc[-1] < 1_000_000
    loss = 1_000_000 - res.equity.iloc[-1]
    assert loss > 0
    assert res.trades["fee"].sum() == pytest.approx(loss, rel=1e-6)


def test_etf_slippage_lower_than_stock():
    cm = CostModel()
    assert cm.slippage(1e6, is_stock=False) < cm.slippage(1e6, is_stock=True)


def test_stamp_duty_only_on_stock_sell():
    cm = CostModel()
    assert cm.sell_cost(1e6, is_stock=True) > cm.sell_cost(1e6, is_stock=False)
    assert cm.buy_cost(1e6, is_stock=True) == cm.buy_cost(1e6, is_stock=False)


# ------------------------------------------------------------------ 杠杆 / 权重

def test_no_leverage_weights_capped():
    px = make_prices()
    res = run_backtest(px, const_weights({"A": 0.8, "B": 0.8}), rebalance_every=5)
    risky = res.weights[["A", "B"]].sum(axis=1)
    assert risky.max() <= 1.0 + 1e-6, f"权重和 {risky.max()} 超过 1，出现杠杆"


def test_cash_residual_recorded():
    px = make_prices()
    res = run_backtest(px, const_weights({"A": 0.5}), rebalance_every=5)
    tot = res.weights[["A", "cash"]].sum(axis=1)
    assert np.allclose(tot, 1.0, atol=1e-6)


# ------------------------------------------------------------------ 无未来函数

def test_weight_fn_sees_no_future():
    px = make_prices(n=40)

    def f(date, hist, ctx=None):
        assert hist.index.max() == date, f"weight_fn 看到了 {hist.index.max()} > {date}"
        return {"A": 0.5}

    run_backtest(px, f, rebalance_every=3)


# ------------------------------------------------------------------ 熔断

def test_breaker_exposure_ladder():
    b = Breaker()
    assert b.exposure(0.0) == 1.0
    assert b.exposure(-0.04) == 1.0
    assert b.exposure(-0.05) == 0.6
    assert b.exposure(-0.07) == 0.6
    assert b.exposure(-0.08) == 0.3
    assert b.exposure(-0.11) == 0.3
    assert b.exposure(-0.12) == 0.0
    assert b.exposure(-0.30) == 0.0


def _rise_then_crash(n_up=40, n_dn=40):
    """先涨后崩。涨段让动量/均线转多（策略会持仓），崩段触发熔断。"""
    n = n_up + n_dn
    idx = pd.bdate_range("2024-01-01", periods=n)
    a = np.concatenate([np.linspace(100, 150, n_up), np.linspace(150, 60, n_dn)])
    b = np.concatenate([np.linspace(50, 60, n_up), np.linspace(60, 58, n_dn)])
    return pd.DataFrame({"A": a, "B": b}, index=idx)


def test_breaker_caps_exposure_in_backtest():
    """崩盘把权益打穿熔断线后，风险仓位应被压到 0。"""
    px = _rise_then_crash()
    strat = RotationStrategy(risky=["A"], defensive=["B"], anchor="A",
                             k=1, kd=1, risk_ma=5, use_breaker=True, use_rsi=False)
    res = run_backtest(px, strat, rebalance_every=5)
    assert "A" in res.weights.columns, "涨段应当持有过 A，否则测试无意义"
    tail = res.weights["A"].tail(10).fillna(0.0)   # 未持有的日子权重列是 NaN
    assert tail.abs().max() < 1e-9, f"深度回撤后仍持有风险资产: {tail.max()}"
    # 熔断应当真的少亏：对比无熔断版本
    strat_nb = RotationStrategy(risky=["A"], defensive=["B"], anchor="A",
                                k=1, kd=1, risk_ma=5, use_breaker=False, use_rsi=False)
    res_nb = run_backtest(px, strat_nb, rebalance_every=5)
    assert res.equity.iloc[-1] > res_nb.equity.iloc[-1], "熔断在崩盘里应当保住更多本金"


def test_no_breaker_keeps_exposure():
    px = _rise_then_crash()
    strat = RotationStrategy(risky=["A"], defensive=["B"], anchor="A",
                             k=1, kd=1, risk_ma=5, use_breaker=False, use_rsi=False)
    res = run_backtest(px, strat, rebalance_every=5)
    assert res.weights["A"].abs().max() > 0.1, "无熔断时应当仍持有风险资产"


# ------------------------------------------------------------------ 指标

def test_metrics_semester_window():
    idx = pd.bdate_range("2023-01-01", periods=400)
    eq = pd.Series(np.linspace(1e6, 1.5e6, 400), index=idx)
    m = compute_metrics(eq)
    assert m["total_return"] == pytest.approx(0.5, rel=1e-6)
    assert not np.isnan(m["semester_median"])
    assert m["max_drawdown"] == pytest.approx(0.0, abs=1e-9), "单调上涨不应有回撤"


def test_metrics_max_drawdown():
    idx = pd.bdate_range("2024-01-01", periods=5)
    eq = pd.Series([100, 120, 90, 108, 108], index=idx, dtype=float)
    m = compute_metrics(eq)
    assert m["max_drawdown"] == pytest.approx(90 / 120 - 1)


# ------------------------------------------------------------------ 停牌 / 缺失价

def test_nan_price_does_not_crash():
    px = make_prices(n=40)
    px.loc[px.index[10:15], "A"] = np.nan
    res = run_backtest(px, const_weights({"A": 0.6, "B": 0.4}), rebalance_every=5)
    assert len(res.equity) == 40
    assert res.equity.notna().all()
