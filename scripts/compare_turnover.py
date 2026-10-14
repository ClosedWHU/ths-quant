"""A/B 回测：防御池口径 x 跨资产双动量 x 排名滞后缓冲。

2026-10-13 干净数据（东财 qfq 单一口径重建缓存后）的结论：
  采纳 = 老防御口径（RSI 过滤 + 等权）+ 双动量，不要排名缓冲。
    全区间 2021-2026：+66.4%、maxDD -15.1%、Sharpe 0.70（全矩阵最优）
    近期   2024-2026：+54.2%、Sharpe 1.01
  排名缓冲在干净数据上明确有害（全区间 +53.6%→+34.1%）——此前"缓冲有效"
  是混口径污染数据的假跳变被缓冲躲开造成的假象（见 pitfalls #23）。
重要教训：**A/B 结论必须在单一复权口径的数据上测**，跑之前先核对缓存来源。
"""
from __future__ import annotations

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

# 当前采纳配置（= config/risk.yaml strategy 段）
ADOPTED = dict(defensive_rsi_filter=True, defensive_top_weight=0.5,
               dual_momentum=True, rank_buffer=0)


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

    variants = {
        "采纳(老防御+双动量)": dict(ADOPTED),
        "关双动量": dict(ADOPTED, dual_momentum=False),
        "关防御RSI过滤": dict(ADOPTED, defensive_rsi_filter=False),
        "防御80/20权重": dict(ADOPTED, defensive_top_weight=0.8),
        "加排名缓冲2": dict(ADOPTED, rank_buffer=2),
        "全默认(对照)": dict(),
    }

    for start, label in [("20210101", "全区间 2021-2026(熊+牛)"), ("20240101", "近期 2024-2026")]:
        px = build_prices(md, universe, start)
        print(f"\n########## {label} ({len(px)}d) ##########")
        print(f"{'变体':<16} {'总收益':>9} {'年化':>8} {'maxDD':>8} {'Sharpe':>7} "
              f"{'学期中位':>8} {'≥20%':>6} {'笔数':>5} {'费用':>9}")
        for name, kw in variants.items():
            strat = RotationStrategy(k=3, mom_window=20, risk_ma=20, **kw)
            res = run_backtest(px, strat, rebalance_every=20, costs=CostModel())
            m = res.metrics
            fee = res.trades["fee"].sum() if len(res.trades) else 0.0
            print(f"{name:<16} {m['total_return']:>+9.2%} {m['annual_return']:>+8.2%} "
                  f"{m['max_drawdown']:>8.2%} {m['sharpe']:>7.2f} {m['semester_median']:>+8.2%} "
                  f"{m['semester_ge20']:>6.1%} {len(res.trades):>5} {fee:>9,.0f}")


if __name__ == "__main__":
    main()
