"""回测统计三件套 + tearsheet：显著跑赢了吗 / 回撤是运气吗 / 参数漂移吗。

    python scripts/backtest_stats.py                 # 全区间 2021 → 今
    python scripts/backtest_stats.py --start 20240101
    python scripts/backtest_stats.py --no-wf         # 跳过 walk-forward（快）

产出：
- var/backtest_stats.json          统计摘要（周报"回测统计"一节引用）
- report/tearsheet-YYYYMMDD.html   权益曲线+回撤+指标+显著性（自渲染，零额外依赖）
- report/tearsheet-qs-*.html       quantstats 扩展报告（可选依赖，装了才出）
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import sys
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
from loguru import logger

from thsquant.backtest.engine import CostModel, run_backtest
from thsquant.backtest.stats import bootstrap_excess, monte_carlo_dd, walk_forward
from thsquant.config import load_settings
from thsquant.data.market import MarketData
from thsquant.strategy.rotation import DEFENSIVE, RISKY, RotationStrategy

logger.remove()
logger.add(sys.stderr, level="WARNING")

BENCH = "510300"


def build_prices(md, codes, start) -> pd.DataFrame:
    frames = {}
    for c in codes:
        df = md.daily(c, start=start)
        if df is not None and len(df):
            frames[c] = df.set_index(pd.to_datetime(df["date"]))["close"]
    return pd.DataFrame(frames).sort_index()


def adopted_strat(s, **over) -> RotationStrategy:
    """risk.yaml 的实盘配置构造策略，over 用于 walk-forward 的网格覆盖。"""
    def cfg(k, d):
        return s.risk_path("strategy", k, default=d)

    kw = dict(k=int(cfg("k", 3)), kd=int(cfg("kd", 2)),
              mom_window=int(cfg("mom_window", 20)), skip=int(cfg("skip", 5)),
              risk_ma=int(cfg("risk_ma", 20)),
              defensive_rsi_filter=bool(cfg("defensive_rsi_filter", False)),
              defensive_top_weight=float(cfg("defensive_top_weight", 0.8)),
              rank_buffer=int(cfg("rank_buffer", 0)),
              dual_momentum=bool(cfg("dual_momentum", False)))
    kw.update(over)
    return RotationStrategy(**kw)


def equity_png(equity: pd.Series, bench: pd.Series | None) -> str:
    """权益曲线+回撤 PNG（base64）。标签用英文：容器里没有 CJK 字体，
    中文会渲染成豆腐块（实测 DejaVu Sans 缺字形告警刷屏）。"""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(10, 4.5), dpi=110)
    e = equity / equity.iloc[0]
    ax.plot(e.index, e.values, label="Rotation strategy", lw=1.4)
    if bench is not None and len(bench):
        b = bench / bench.iloc[0]
        ax.plot(b.index, b.values, label=f"{BENCH} benchmark", lw=1.0, alpha=0.75)
    dd = equity / equity.cummax() - 1
    ax2 = ax.twinx()
    ax2.fill_between(dd.index, dd.values, 0, color="tomato", alpha=0.25)
    ax2.set_ylim(min(float(dd.min()) * 2.2, -0.01), 0.02)
    ax2.set_yticks([])
    ax.legend(loc="upper left")
    ax.grid(alpha=0.25)
    ax.set_title("Equity (normalized) & drawdown")
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="png")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


def _fmt_pct(x, nd=2):
    return "—" if x is None else f"{x:+.{nd}%}"


def tearsheet_html(res, boot, mc, wf_out, png_b64) -> str:
    m = res.metrics
    css = ("body{font-family:system-ui,'Microsoft YaHei',sans-serif;margin:24px auto;"
           "max-width:960px;color:#222}table{border-collapse:collapse;width:100%;margin:8px 0}"
           "th,td{border:1px solid #ddd;padding:6px 10px;text-align:right;font-size:14px}"
           "th{background:#f6f6f6}td:first-child,th:first-child{text-align:left}"
           "h2{margin-top:28px;border-bottom:2px solid #333;padding-bottom:4px}"
           ".note{color:#666;font-size:13px}")
    ci = boot.get("ci95") or [None, None]
    rows_boot = [
        ("样本天数", str(boot.get("n", 0))),
        ("日均超额(vs 510300)", _fmt_pct(boot.get("mean_excess"), 4)),
        ("年化超额", _fmt_pct(boot.get("annual_excess"))),
        ("95% CI(日均超额)", f"[{_fmt_pct(ci[0], 4)}, {_fmt_pct(ci[1], 4)}]"),
        ("p 值(H0:无超额)", f"{boot['p_value']:.4f}" if boot.get("p_value") is not None else "—"),
    ]
    rows_mc = [
        ("真实最大回撤", _fmt_pct(mc.get("actual_max_dd"))),
        ("乱序路径中位回撤", _fmt_pct(mc.get("mc_median_dd"))),
        ("乱序路径 P5 回撤", _fmt_pct(mc.get("mc_p5_dd"))),
        ("真实回撤的分位(越浅越接近1=回撤集中于崩盘段)",
         f"{mc['percentile_of_actual']:.0%}" if mc.get("percentile_of_actual") is not None else "—"),
    ]
    html = [f"<!doctype html><html><head><meta charset='utf-8'><style>{css}</style>",
            f"<title>Tearsheet {datetime.now():%Y-%m-%d}</title></head><body>",
            f"<h1>回测 Tearsheet <small>{datetime.now():%Y-%m-%d %H:%M}</small></h1>",
            f"<img src='data:image/png;base64,{png_b64}' style='width:100%'/>",
            "<h2>点估计</h2><table><tr><th>指标</th><th>值</th></tr>",
            "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in [
                ("总收益", _fmt_pct(m.get("total_return"))),
                ("年化", _fmt_pct(m.get("annual_return"))),
                ("最大回撤", _fmt_pct(m.get("max_drawdown"))),
                ("Sharpe", f"{m.get('sharpe', 0):.2f}"),
                ("Calmar", f"{m.get('calmar', 0):.2f}"),
                ("学期(84d)≥20% 占比", _fmt_pct(m.get("semester_ge20"), 1))]),
            "</table>",
            "<h2>超额收益显著性（bootstrap 2000 次）</h2><table><tr><th>指标</th><th>值</th></tr>",
            "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in rows_boot), "</table>",
            "<h2>回撤的路径成分（蒙特卡洛乱序 1000 条）</h2><table><tr><th>指标</th><th>值</th></tr>",
            "".join(f"<tr><td>{k}</td><td>{v}</td></tr>" for k, v in rows_mc), "</table>"]
    folds = wf_out.get("folds") or []
    if folds:
        sm = wf_out.get("stitched_metrics") or {}
        html += ["<h2>Walk-forward（24个月训练选参 → 6个月样本外）</h2>",
                 "<table><tr><th>测试窗</th><th>选中参数</th><th>训练收益</th><th>样本外收益</th></tr>"]
        for f in folds:
            html.append(f"<tr><td>{f['test'][0]} → {f['test'][1]}</td>"
                        f"<td style='text-align:left'>{f['best_params']}</td>"
                        f"<td>{_fmt_pct(f['train_return'])}</td><td>{_fmt_pct(f['test_return'])}</td></tr>")
        html.append(f"<tr><th colspan='2'>拼接样本外</th><th colspan='2'>"
                    f"总收益 {_fmt_pct(sm.get('total_return'))} · Sharpe {sm.get('sharpe', 0):.2f}"
                    f" · maxDD {_fmt_pct(sm.get('max_drawdown'))}</th></tr></table>")
        stab = wf_out.get("param_stability") or {}
        if stab:
            html += ["<p class='note'>各折选中参数："
                     + "；".join(f"{k}={v}" for k, v in stab.items())
                     + "（取值频繁变动 = 参数不稳定，默认配置应按稳健选，见 pitfalls #20）</p>"]
    html += ["<p class='note'>p&lt;0.05 且 CI 不跨零 → 超额显著；样本外收益远差于训练收益 → 过拟合嫌疑。"
             "生成：scripts/backtest_stats.py</p></body></html>"]
    return "".join(html)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="20210101")
    ap.add_argument("--no-wf", action="store_true", help="跳过 walk-forward")
    args = ap.parse_args()

    s = load_settings()
    md = MarketData()
    px = build_prices(md, sorted(set(RISKY + DEFENSIVE)), args.start)
    if px.empty or BENCH not in px.columns:
        logger.error("价格数据不足")
        return 1
    every = int(s.risk_path("strategy", "rebalance_every", default=20))
    res = run_backtest(px, adopted_strat(s), rebalance_every=every, costs=CostModel())

    returns = res.equity.pct_change().dropna()
    bench_ret = px[BENCH].pct_change().reindex(returns.index).fillna(0.0)
    boot = bootstrap_excess(returns, bench_ret)
    mc = monte_carlo_dd(returns)
    print(f"bootstrap: 日均超额 {_fmt_pct(boot.get('mean_excess'), 4)} "
          f"CI95 {boot.get('ci95')} p={boot.get('p_value')}")
    print(f"蒙特卡洛: 真实DD {_fmt_pct(mc.get('actual_max_dd'))} vs 乱序中位 "
          f"{_fmt_pct(mc.get('mc_median_dd'))}（分位 {mc.get('percentile_of_actual')}）")

    wf_out: dict = {}
    if not args.no_wf:
        grid = [{"mom_window": mw, "risk_ma": ma, "k": k}
                for mw in (20, 60) for ma in (20, 60) for k in (3, 5)]
        wf = walk_forward(px, grid, lambda p: adopted_strat(s, **p),
                          train_days=504, test_days=126, rebalance_every=every)
        wf_out = {"folds": [asdict(f) for f in wf.folds],
                  "stitched_metrics": wf.metrics,
                  "param_stability": wf.param_stability()}
        for f in wf.folds:
            print(f"  WF {f.test[0]}→{f.test[1]} 选 {f.best_params} "
                  f"训练 {_fmt_pct(f.train_return)} 样本外 {_fmt_pct(f.test_return)}")
        if wf.metrics:
            print(f"拼接样本外: 总收益 {_fmt_pct(wf.metrics.get('total_return'))} "
                  f"Sharpe {wf.metrics.get('sharpe', 0):.2f} maxDD {_fmt_pct(wf.metrics.get('max_drawdown'))}")

    summary = {"generated": datetime.now().isoformat(timespec="seconds"),
               "window": [str(px.index[0].date()), str(px.index[-1].date())],
               "metrics": res.metrics, "bootstrap": boot, "monte_carlo": mc,
               "walk_forward": wf_out}
    Path("var").mkdir(exist_ok=True)
    Path("var/backtest_stats.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")

    bench_close = px[BENCH].dropna()
    png = equity_png(res.equity, bench_close.reindex(res.equity.index).ffill())
    out = Path("report") / f"tearsheet-{datetime.now():%Y%m%d}.html"
    out.parent.mkdir(exist_ok=True)
    out.write_text(tearsheet_html(res, boot, mc, wf_out, png), encoding="utf-8")
    print("tearsheet ->", out)

    try:
        import quantstats as qs
        qs_out = Path("report") / f"tearsheet-qs-{datetime.now():%Y%m%d}.html"
        # 0.0.6x 的 extend_report 在 0.0.86 换成了 reports.html(extended=True)
        qs.reports.html(returns, benchmark=bench_ret, output=str(qs_out),
                        title="ths-quant rotation",   # ASCII 标题：容器无 CJK 字体
                        extended=True)
        print("quantstats tearsheet ->", qs_out)
    except ImportError:
        print("quantstats 未安装（可选增强）：pip install quantstats")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
