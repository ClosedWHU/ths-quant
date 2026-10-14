"""排名滞后缓冲 + 跨资产双动量测试。全部确定性数据，离线。

动量 = close[-1-skip]/close[-1-skip-window]-1，用等比数列造价格可以让
动量严格按增长率排序，不受窗口位置影响。
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.backtest.engine import run_backtest
from thsquant.strategy.rotation import RotationStrategy

N = 60


def _geo(g: float, p0: float = 100.0) -> np.ndarray:
    """日增长率 g 的等比价格序列，动量排序严格随 g。"""
    return p0 * (1.0 + g) ** np.arange(N)


def _hist(**series: float) -> pd.DataFrame:
    idx = pd.bdate_range("2026-01-01", periods=N)
    return pd.DataFrame({c: _geo(g) for c, g in series.items()}, index=idx)


def _strat(**kw) -> RotationStrategy:
    kw.setdefault("use_rsi", False)     # 等比上涨 RSI 恒 100，测试里关掉
    kw.setdefault("use_breaker", False)
    return RotationStrategy(**kw)


# ------------------------------------------------------------------ 排名缓冲

def test_buffer_keeps_held_within_zone():
    """持仓排名跌出 top-k 但仍在缓冲带内 → 不换仓。"""
    hist = _hist(A=0.001, B=0.006, C=0.004, D=0.002)   # 动量 B>C>D>A，A 是锚
    base = _strat(risky=["A", "B", "C", "D"], defensive=["A"], anchor="A", k=2)

    picks_no_buf = base(hist.index[-1], hist, {"drawdown": 0.0})
    assert set(picks_no_buf) == {"B", "C"}, "无缓冲时应持有动量前二"

    buf = _strat(risky=["A", "B", "C", "D"], defensive=["A"], anchor="A",
                 k=2, rank_buffer=2)
    picks_buf = buf(hist.index[-1], hist, {"drawdown": 0.0, "held": ["C", "D"]})
    assert set(picks_buf) == {"C", "D"}, "C(第2)在 top-k、D(第3)在缓冲带内，都不该换"


def test_buffer_drops_held_outside_zone():
    """持仓跌出缓冲带 → 让位给排名靠前者。"""
    hist = _hist(A=0.001, B=0.006, C=0.004, D=0.002, E=0.0005)
    strat = _strat(risky=["A", "B", "C", "D", "E"], defensive=["A"], anchor="A",
                   k=2, rank_buffer=1)                    # 缓冲带 = top3 = B,C,D
    picks = strat(hist.index[-1], hist, {"drawdown": 0.0, "held": ["D", "E"]})
    assert set(picks) == {"B", "D"}, "E(第5)跌出缓冲带被 B 顶替，D(第3)保留"


def test_buffer_never_keeps_negative_momentum():
    """缓冲只影响名次边界，不放松绝对动量过滤：负动量持仓照样剔除。"""
    hist = _hist(A=0.001, B=0.006, C=0.004, D=-0.002)
    strat = _strat(risky=["A", "B", "C", "D"], defensive=["A"], anchor="A",
                   k=2, rank_buffer=2)
    picks = strat(hist.index[-1], hist, {"drawdown": 0.0, "held": ["C", "D"]})
    assert set(picks) == {"B", "C"}, "D 动量转负，缓冲带保不住它"


def test_buffer_without_held_falls_back_to_topk():
    hist = _hist(A=0.001, B=0.006, C=0.004, D=0.002)
    strat = _strat(risky=["A", "B", "C", "D"], defensive=["A"], anchor="A",
                   k=2, rank_buffer=2)
    assert set(strat(hist.index[-1], hist, {"drawdown": 0.0})) == {"B", "C"}


# ------------------------------------------------------------------ 双动量

def test_dual_momentum_switches_to_defensive():
    """risk-on 但股票最强动量跑不赢防御资产 → 整体转防御。"""
    hist = _hist(A=0.001, B=0.0005, G=0.003)   # A 锚上行=风险开启；G(防御)动量最强
    risky_kw = dict(risky=["A", "B"], defensive=["G"], anchor="A", k=1, kd=1)

    plain = _strat(**risky_kw)(hist.index[-1], hist, {"drawdown": 0.0})
    assert set(plain) == {"A"}, "无双动量时按 regime 持有风险资产"

    dual = _strat(dual_momentum=True, **risky_kw)(hist.index[-1], hist, {"drawdown": 0.0})
    assert set(dual) == {"G"}, "股票跑不赢债券时应转防御"


def test_dual_momentum_stays_risky_when_stronger():
    hist = _hist(A=0.001, B=0.006, G=0.003)    # B 动量 > G
    strat = _strat(dual_momentum=True, risky=["A", "B"], defensive=["G"],
                   anchor="A", k=1, kd=1)
    assert set(strat(hist.index[-1], hist, {"drawdown": 0.0})) == {"B"}


# ------------------------------------------------------------------ 引擎接线

def test_engine_passes_held_in_ctx():
    """回测引擎调仓时必须把当前持仓放进 ctx['held']，否则缓冲永远不生效。"""
    idx = pd.bdate_range("2026-01-01", periods=30)
    px = pd.DataFrame({"A": np.linspace(100, 110, 30), "B": np.linspace(50, 51, 30)},
                      index=idx)
    seen: list[list] = []

    def wf(date, hist, ctx=None):
        seen.append(sorted((ctx or {}).get("held", [])))
        return {"A": 1.0} if len(seen) == 1 else {"A": 1.0}

    run_backtest(px, wf, rebalance_every=5)
    assert seen[0] == [], "首次调仓时无持仓"
    assert all("A" in h for h in seen[1:]), "建仓后每次调仓都应看到持仓 A"
