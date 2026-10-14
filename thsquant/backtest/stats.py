"""回测统计：bootstrap 置信区间、蒙特卡洛路径检验、walk-forward 参数稳定性。

回测点估计会骗人：+66% 可能全是路径运气，参数可能是扫描扫出来的过拟合。
本模块三个工具分别回答三个问题：

- bootstrap_excess  超额收益显著吗？——对"策略−基准"的日超额重采样，
  给均值超额的 95% CI 与单侧 p 值（H0：没有超额）。
- monte_carlo_dd    真实回撤是运气吗？——打乱日收益顺序（保留收益集合、
  破坏时序聚类）重放 n 条路径，看真实 maxDD 落在乱序分布的什么分位。
- walk_forward      参数跨时间稳吗？——滚动"训练窗选参 → 紧邻测试窗样本外"，
  拼接全部样本外收益；同时输出每折选中的参数，稳定才可信
  （pitfalls #20：参数跨窗口不稳定，别挑最优）。

全部纯 numpy/pandas，可离线单测。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np
import pandas as pd

from .engine import TRADING_DAYS_PER_YEAR, CostModel, compute_metrics, run_backtest


def _max_dd(returns: np.ndarray) -> float:
    eq = np.cumprod(1.0 + returns)
    if not len(eq):
        return 0.0
    peak = np.maximum.accumulate(eq)
    return float(np.min(eq / peak - 1.0))


def bootstrap_excess(returns: pd.Series, bench: pd.Series, n: int = 2000,
                     seed: int = 7) -> dict:
    """日超额收益（策略−基准）的 bootstrap：均值超额 CI95 + 单侧 p 值。

    p 值 = 重采样均值 ≤ 0 的比例。样本 < 20 天不出结论（返回 n 与 None）。
    """
    ex = (returns - bench).dropna().to_numpy(float)
    out: dict = {"n": int(len(ex))}
    if len(ex) < 20:
        out.update({"mean_excess": None, "ci95": None, "p_value": None,
                    "annual_excess": None})
        return out
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(ex), size=(n, len(ex)))
    means = ex[idx].mean(axis=1)
    out.update({
        "mean_excess": float(ex.mean()),
        "annual_excess": float(ex.mean() * TRADING_DAYS_PER_YEAR),
        "ci95": [float(np.percentile(means, 2.5)), float(np.percentile(means, 97.5))],
        "p_value": float((means <= 0).mean()),
    })
    return out


def monte_carlo_dd(returns: pd.Series, n: int = 1000, seed: int = 7) -> dict:
    """乱序重放收益序列，评估真实回撤的路径成分。

    percentile_of_actual = P(乱序 maxDD 比真实更浅)。接近 1 说明真实回撤
    远差于乱序中位——亏损在时间上聚集（崩盘段），不是均匀分布的噪声。
    """
    r = returns.dropna().to_numpy(float)
    if len(r) < 20:
        return {"actual_max_dd": _max_dd(r), "mc_median_dd": None,
                "mc_p5_dd": None, "percentile_of_actual": None, "n_paths": 0}
    actual = _max_dd(r)
    rng = np.random.default_rng(seed)
    dds = np.array([_max_dd(rng.permutation(r)) for _ in range(n)])
    return {"actual_max_dd": actual,
            "mc_median_dd": float(np.median(dds)),
            "mc_p5_dd": float(np.percentile(dds, 5)),
            "percentile_of_actual": float((dds > actual).mean()),
            "n_paths": n}


@dataclass
class WFFold:
    train: tuple[str, str]
    test: tuple[str, str]
    best_params: dict
    train_return: float
    test_return: float


@dataclass
class WFResult:
    folds: list[WFFold] = field(default_factory=list)
    stitched_equity: pd.Series = field(default_factory=pd.Series)
    metrics: dict = field(default_factory=dict)

    def param_stability(self) -> dict[str, list]:
        """每个参数在各折被选中的取值序列——一眼看出稳不稳。"""
        keys = sorted({k for f in self.folds for k in f.best_params})
        return {k: [f.best_params.get(k) for f in self.folds] for k in keys}


def walk_forward(px: pd.DataFrame, grid: list[dict],
                 strat_factory: Callable[[dict], Callable],
                 *, train_days: int = 504, test_days: int = 126,
                 rebalance_every: int = 20, costs: CostModel | None = None) -> WFResult:
    """滚动前推：训练窗按总收益选参，紧邻测试窗样本外验证，拼接测试段。

    train_days=504≈24个月，test_days=126≈6个月（一个学期，对应课程目标窗口）。
    选参准则用最朴素的总收益——可解释，且我们要的正是"换个窗口还行不行"。
    """
    costs = costs or CostModel()
    idx = px.index
    res_out = WFResult()
    test_rets: list[pd.Series] = []
    start = 0
    while start + train_days + test_days <= len(idx):
        tr = px.iloc[start:start + train_days]
        te = px.iloc[start + train_days:start + train_days + test_days]
        best_params, best_ret = None, -np.inf
        for params in grid:
            r_tr = run_backtest(tr, strat_factory(params), rebalance_every=rebalance_every,
                                costs=costs)
            ret = r_tr.metrics["total_return"]
            if ret > best_ret:
                best_params, best_ret = params, ret
        r_te = run_backtest(te, strat_factory(best_params), rebalance_every=rebalance_every,
                            costs=costs)
        res_out.folds.append(WFFold(
            train=(str(idx[start].date()), str(idx[start + train_days - 1].date())),
            test=(str(idx[start + train_days].date()),
                  str(idx[min(start + train_days + test_days, len(idx)) - 1].date())),
            best_params=dict(best_params), train_return=best_ret,
            test_return=r_te.metrics["total_return"]))
        test_rets.append(r_te.equity.pct_change().dropna())
        start += test_days

    if test_rets:
        stitched = pd.concat(test_rets).sort_index()
        stitched = stitched[~stitched.index.duplicated()]
        res_out.stitched_equity = (1.0 + stitched).cumprod() * 1_000_000
        res_out.metrics = compute_metrics(res_out.stitched_equity)
    return res_out
