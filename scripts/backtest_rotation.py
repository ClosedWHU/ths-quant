"""轮动策略回测。回答一个问题：4 个月 20% 到底可不可达。

    python scripts/backtest_rotation.py                 # 默认：risk.yaml 实盘配置
    python scripts/backtest_rotation.py --start 20190101
    python scripts/backtest_rotation.py --every 10      # 双周频（覆盖 yaml）

策略参数默认从 config/risk.yaml 读取——与 scripts/run.py 实盘完全同一份配置，
杜绝"回测一套参数、实盘另一套"的漂移。CLI 参数只做临时覆盖。
输出里最关键的一行是「学期(84d)收益」的分布与 ≥20% 的占比——
那才是"期末 20%"这个作业目标的真实概率，而不是年化收益。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
from loguru import logger

from thsquant.backtest.engine import CostModel, run_backtest
from thsquant.config import load_settings
from thsquant.data.market import MarketData
from thsquant.strategy.rotation import DEFENSIVE, RISKY, RotationStrategy


def build_prices(md: MarketData, codes: list[str], start: str) -> pd.DataFrame:
    frames = {}
    for c in codes:
        try:
            df = md.daily(c, start=start)
        except Exception as e:
            logger.warning("{} 历史获取失败，跳过: {!r}", c, e)
            continue
        if df is None or df.empty:
            logger.warning("{} 无历史，跳过", c)
            continue
        frames[c] = df.set_index("date")["close"]
    px = pd.DataFrame(frames).sort_index()
    logger.info("价格矩阵 {} 行 x {} 列, {} → {}", len(px), px.shape[1],
                px.index[0].date(), px.index[-1].date())
    return px


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="20210101")
    ap.add_argument("--every", type=int, default=None,
                    help="调仓间隔（交易日）。默认取 risk.yaml（20≈月频，扫描显示最平衡）")
    ap.add_argument("--k", type=int, default=None)
    ap.add_argument("--mom", type=int, default=None)
    ap.add_argument("--risk-ma", type=int, default=None)
    ap.add_argument("--no-breaker", action="store_true", help="关闭组合熔断，用于对照")
    ap.add_argument("--initial", type=float, default=1_000_000)
    args = ap.parse_args()

    s = load_settings()

    def _cfg(key: str, default):
        return s.risk_path("strategy", key, default=default)

    md = MarketData()
    universe = sorted(set(RISKY + DEFENSIVE))
    px = build_prices(md, universe, args.start)
    if px.empty:
        logger.error("没有可用价格数据")
        return 1

    every = args.every or int(_cfg("rebalance_every", 20))
    strat = RotationStrategy(
        k=args.k or int(_cfg("k", 3)),
        kd=int(_cfg("kd", 2)),
        mom_window=args.mom or int(_cfg("mom_window", 20)),
        skip=int(_cfg("skip", 5)),
        risk_ma=args.risk_ma or int(_cfg("risk_ma", 20)),
        defensive_rsi_filter=bool(_cfg("defensive_rsi_filter", False)),
        defensive_top_weight=float(_cfg("defensive_top_weight", 0.8)),
        rank_buffer=int(_cfg("rank_buffer", 0)),
        dual_momentum=bool(_cfg("dual_momentum", False)),
        use_breaker=not args.no_breaker,
    )
    res = run_backtest(px, strat, rebalance_every=every,
                       costs=CostModel(), initial=args.initial)

    print("\n================ 轮动策略 ================")
    print(res.summary())
    print(f"\n调仓 {len(res.trades)} 笔, 总费用 {res.trades['fee'].sum():,.0f} 元"
          if len(res.trades) else "\n无成交")

    # 风控开关占比
    on = [strat.regime_on(px.loc[:d]) for d in px.index]
    from thsquant.strategy.rotation import describe
    print(describe(pd.Series(on, index=px.index)))

    # 基准：买入持有沪深300ETF
    anchor = "510300"
    if anchor in px.columns:
        bh = px[anchor].dropna()
        bh_eq = bh / bh.iloc[0] * args.initial
        from thsquant.backtest.engine import compute_metrics
        m = compute_metrics(bh_eq)
        print(f"\n---------------- 基准 买入持有 {anchor} ----------------")
        print(f"总收益 {m['total_return']:+.2%}  年化 {m['annual_return']:+.2%}  "
              f"最大回撤 {m['max_drawdown']:.2%}")
        print(f"学期(84d)收益 中位 {m['semester_median']:+.2%}  ≥20%占比 {m['semester_ge20']:.1%}")

    # 期末权益曲线落盘，供报告用
    out = Path("var/backtest_equity.csv")
    res.equity.to_csv(out, header=["equity"])
    logger.info("权益曲线 -> {}", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
