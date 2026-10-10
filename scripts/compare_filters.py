"""A/B 回测：缝合 MyTT 指标过滤 vs 基线。

基线 = 月频、20日动量、MA20风控、k=3、熔断。
变体 = 叠加 MACD 趋势 / RSI 超买过滤 / 两者。
结论用数据说话，谁跑得好留谁，都不好就保持基线——不加回测就上线等于在赌。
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
        "基线 MA20+动量": dict(),
        "MACD趋势": dict(use_macd=True),
        "RSI超买过滤": dict(use_rsi=True, rsi_max=70),
        "MACD+RSI": dict(use_macd=True, use_rsi=True, rsi_max=70),
        "RSI宽松(75)": dict(use_rsi=True, rsi_max=75),
    }

    for start, label in [("20210101", "全区间"), ("20240101", "近期")]:
        px = build_prices(md, universe, start)
        print(f"\n########## {label} ({len(px)}d) ##########")
        print(f"{'变体':<14} {'总收益':>8} {'年化':>7} {'maxDD':>8} {'Sharpe':>6} {'学期中位':>8} {'≥20%':>5} {'笔数':>5}")
        for name, kw in variants.items():
            strat = RotationStrategy(k=3, mom_window=20, risk_ma=20, **kw)
            res = run_backtest(px, strat, rebalance_every=20, costs=CostModel())
            m = res.metrics
            print(f"{name:<14} {m['total_return']:>+8.2%} {m['annual_return']:>+7.2%} "
                  f"{m['max_drawdown']:>8.2%} {m['sharpe']:>6.2f} {m['semester_median']:>+8.2%} "
                  f"{m['semester_ge20']:>5.1%} {len(res.trades):>5}")


if __name__ == "__main__":
    main()
