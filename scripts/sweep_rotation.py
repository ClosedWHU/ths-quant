"""轮动参数扫描。价格走缓存，秒级。

诚实目标：找出在「控制最大回撤」前提下，学期(84d)≥20% 概率最高的配置，
而不是挑一个总收益最好看的（那是过拟合）。
"""
from __future__ import annotations

import itertools
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
from loguru import logger

from thsquant.backtest.engine import CostModel, run_backtest
from thsquant.config import load_settings
from thsquant.data.market import MarketData
from thsquant.strategy.rotation import DEFENSIVE, RISKY, RotationStrategy

logger.remove()
logger.add(sys.stderr, level="ERROR")


def build_prices(md, codes, start):
    frames = {}
    for c in codes:
        df = md.daily(c, start=start)
        if df is not None and len(df):
            frames[c] = df.set_index("date")["close"]
    return pd.DataFrame(frames).sort_index()


def main():
    load_settings()
    md = MarketData()
    universe = sorted(set(RISKY + DEFENSIVE))

    for start, label in [("20210101", "全区间 2021-2026(熊+牛)"), ("20240101", "近期 2024-2026")]:
        px = build_prices(md, universe, start)
        print(f"\n########## {label}  ({len(px)}d x {px.shape[1]}) ##########")
        print(f"{'every':>5} {'mom':>4} {'ma':>4} {'k':>2} | {'总收益':>9} {'年化':>8} {'maxDD':>8} "
              f"{'Sharpe':>7} | {'学期中位':>8} {'≥20%':>6} | {'笔数':>5} {'费用':>9}")
        rows = []
        for every, mom, ma, k in itertools.product((5, 10, 20), (20, 60), (20, 60), (3, 5)):
            strat = RotationStrategy(k=k, mom_window=mom, risk_ma=ma)
            res = run_backtest(px, strat, rebalance_every=every, costs=CostModel())
            m = res.metrics
            ntr = len(res.trades)
            fee = res.trades["fee"].sum() if ntr else 0.0
            rows.append((every, mom, ma, k, m, ntr, fee))
            print(f"{every:>5} {mom:>4} {ma:>4} {k:>2} | {m['total_return']:>+9.2%} "
                  f"{m['annual_return']:>+8.2%} {m['max_drawdown']:>8.2%} {m['sharpe']:>7.2f} | "
                  f"{m['semester_median']:>+8.2%} {m['semester_ge20']:>6.1%} | {ntr:>5} {fee:>9,.0f}")

        # 按「学期≥20%概率」排序，同时要求 maxDD > -25%
        ok = [r for r in rows if r[4]["max_drawdown"] > -0.25]
        ok.sort(key=lambda r: -r[4]["semester_ge20"])
        print(f"\n--- {label} 在 maxDD>-25% 约束下，学期≥20% 概率 Top5 ---")
        for every, mom, ma, k, m, ntr, fee in ok[:5]:
            print(f"  every={every} mom={mom} ma={ma} k={k}  "
                  f"总{m['total_return']:+.1%} DD{m['max_drawdown']:.1%} "
                  f"学期中位{m['semester_median']:+.1%} ≥20%={m['semester_ge20']:.1%} 费用{fee:,.0f}")


if __name__ == "__main__":
    main()
