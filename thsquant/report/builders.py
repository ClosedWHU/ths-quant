"""日报 / 周报的组装。把一次运行周期的状态，拼成老师能看的报告。

日报 = 调研/计划/审核/复盘 的"总结版"：信号、审核意见、指令、持仓、宽度、教训 + 权益图。
周报 = 聚合本周权益曲线、成交台账、持仓快照、教训、纸面荐股 + 数据报表。
两者都输出自包含 HTML，可再转 PDF。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from ..store import ledger
from . import charts
from .render import render_html

REPORT_DIR = Path("report")
FOOTER = "ths-quant 模拟炒股 Agent · 仅供学习研究，不构成投资建议"


def _fmt_pct(x) -> str:
    try:
        return f"{float(x):+.2%}"
    except (TypeError, ValueError):
        return "-"


def _fmt_money(x) -> str:
    try:
        return f"{float(x):,.2f}"
    except (TypeError, ValueError):
        return "-"


def daily_html(*, equity: float, cash: float, market_value: float, frozen: float,
               drawdown: float, peak: float, multiplier: float,
               breadth_desc: str, signal: dict, approved: dict, audit: list[str],
               orders: list, positions: list, block_new: bool,
               ) -> str:
    eq_curve = ledger.equity_curve()
    bench = _benchmark(eq_curve)
    now = datetime.now()

    kpis = [
        ("总资产", _fmt_money(equity), "含冻结与市值"),
        ("可用资金", _fmt_money(cash), ""),
        ("冻结", _fmt_money(frozen), "在途委托"),
        ("持仓市值", _fmt_money(market_value), ""),
        ("历史高点", _fmt_money(peak), ""),
        ("当前回撤", _fmt_pct(drawdown), ""),
        ("熔断乘子", f"×{multiplier}", ""),
        ("持仓数", str(len(positions)), ""),
    ]
    blocks: list = [{"type": "kpis", "items": kpis}]

    blocks.append({"type": "md", "text": (
        "## 一、市场宽度\n\n"
        f"{breadth_desc}\n\n"
        + ("**退潮日：已禁新开仓。**\n\n" if block_new else "")
        + "## 二、信号 → 审核\n\n"
        f"规则信号：`{_wfmt(signal)}`\n\n"
        f"审核后权重：`{_wfmt(approved)}`\n\n"
    )})
    if audit:
        blocks.append({"type": "md", "text": "**审核意见**\n\n" + "\n".join(f"- {a}" for a in audit)})

    if orders:
        blocks.append({"type": "table",
                       "columns": ["方向", "代码", "名称", "股数", "价格", "理由"],
                       "rows": [[o.side, o.code, _name(o.code, positions), o.shares,
                                 f"{o.price:.3f}", o.reason] for o in orders]})
    else:
        blocks.append({"type": "md", "text": "**本轮无指令。**"})

    if positions:
        blocks.append({"type": "table",
                       "columns": ["代码", "名称", "余额", "可用", "市值", "盈亏", "盈亏%"],
                       "rows": [[p.code, p.name, p.balance, p.available,
                                 _fmt_money(p.market_value), _fmt_money(p.pnl),
                                 _fmt_pct(p.pnl_ratio)] for p in positions]})

    lessons = _recent_lessons()
    if lessons:
        blocks.append({"type": "md", "text": "## 三、近期教训\n\n" + lessons})

    if len(eq_curve) >= 2:
        blocks.append({"type": "image", "alt": "权益曲线与回撤",
                       "b64": charts.equity_drawdown(eq_curve, bench)})
    if positions:
        blocks.append({"type": "image", "alt": "当前持仓",
                       "b64": charts.positions_bar(positions)})

    title = f"投资日报 {now:%Y-%m-%d}"
    subtitle = f"生成于 {now:%H:%M:%S} · 模拟盘 · 资金账号已绑定"
    return render_html(title, subtitle, blocks, FOOTER)


def weekly_html(*, md=None, include_paper: bool = True) -> str:
    eq = ledger.equity_curve()
    trades = ledger.load_trades()
    now = datetime.now()
    week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)

    # 本周 vs 累计
    wk = eq[eq.index >= week_start] if not eq.empty else eq
    week_ret = _pct(wk)
    total_ret = _pct(eq)
    m = _metrics(eq)
    wk_trades = trades[trades["date"].astype(str).str[:10] >= week_start.strftime("%Y-%m-%d")] \
        if not trades.empty and "date" in trades.columns else trades

    kpis = [
        ("本周收益", _fmt_pct(week_ret), f"自 {week_start:%m-%d}"),
        ("累计收益", _fmt_pct(total_ret), "全期"),
        ("年化", _fmt_pct(m.get("annual")), ""),
        ("最大回撤", _fmt_pct(m.get("max_dd")), ""),
        ("Sharpe", f"{m.get('sharpe', 0):.2f}", ""),
        ("本周成交", str(len(wk_trades)), "笔"),
        ("本周费用", _fmt_money(wk_trades["fee"].sum() if len(wk_trades) and "fee" in wk_trades else 0), ""),
        ("期末资产", _fmt_money(eq.iloc[-1]) if len(eq) else "-", ""),
    ]
    blocks: list = [{"type": "kpis", "items": kpis}]

    if len(eq) >= 2:
        blocks.append({"type": "image", "alt": "权益曲线与回撤",
                       "b64": charts.equity_drawdown(eq, _benchmark(eq), title=f"权益曲线（{eq.index[0].date()} → {eq.index[-1].date()}）")})

    if len(trades):
        blocks.append({"type": "image", "alt": "成交与费用时序", "b64": charts.trades_timeline(trades)})
        blocks.append({"type": "table", "columns": ["日期", "方向", "代码", "股数", "价格", "费用"],
                       "rows": [[r.get("date", ""), r.get("side", ""), r.get("code", ""),
                                 r.get("shares", ""), r.get("price", ""), _fmt_money(r.get("fee"))]
                                for _, r in trades.tail(30).iterrows()]})

    lessons = _recent_lessons(limit=12)
    if lessons:
        blocks.append({"type": "md", "text": "## 本周教训\n\n" + lessons})

    if include_paper:
        pp = _paper_picks_text()
        if pp:
            blocks.append({"type": "md", "text": "## 纸面荐股（不进实盘）\n\n" + pp})

    bts = _backtest_stats_md()
    if bts:
        blocks.append({"type": "md", "text": bts})

    dec = _read("decision_stats.md", "决策质量")
    if dec:
        blocks.append({"type": "md", "text": dec})

    blocks.append({"type": "md", "text": "## 复盘结论\n\n" + (_read("last_plan.md", "本周计划") or "（暂无）")})

    title = f"投资周报 {week_start:%Y-%m-%d} ~ {now:%Y-%m-%d}"
    subtitle = f"生成于 {now:%H:%M:%S} · 模拟盘"
    return render_html(title, subtitle, blocks, FOOTER)


# ---------------------------------------------------------------- helpers

def _wfmt(w: dict) -> str:
    if not w:
        return "（空仓）"
    return ", ".join(f"{k} {v:.0%}" for k, v in w.items())


def _name(code: str, positions: list) -> str:
    for p in positions:
        if p.code == code:
            return p.name
    return ""


def _pct(s: pd.Series) -> float | None:
    if len(s) < 2:
        return None
    return float(s.iloc[-1] / s.iloc[0] - 1)


def _metrics(eq: pd.Series) -> dict:
    import numpy as np
    if len(eq) < 3:
        return {"annual": None, "max_dd": None, "sharpe": 0.0}
    ret = eq.pct_change().dropna()
    n = len(eq)
    total = eq.iloc[-1] / eq.iloc[0] - 1
    annual = (1 + total) ** (244 / n) - 1
    max_dd = float((eq / eq.cummax() - 1).min())
    sharpe = float(ret.mean() / ret.std() * np.sqrt(244)) if ret.std() > 0 else 0.0
    return {"annual": annual, "max_dd": max_dd, "sharpe": sharpe}


def _benchmark(eq: pd.Series) -> pd.Series | None:
    """用 510300 ETF 作基准（本地缓存），对齐到权益区间。"""
    if eq.empty:
        return None
    try:
        from ..data.market import MarketData
        d = MarketData().daily("510300", start=eq.index[0].strftime("%Y%m%d"))
        if d is None or d.empty:
            return None
        s = d.set_index("date")["close"]
        s.index = pd.to_datetime(s.index)
        return s[s.index >= eq.index[0]]
    except Exception:
        return None


def _recent_lessons(limit: int = 8) -> str:
    from ..agent import memory
    return memory.read_lessons(limit=limit)


def _read(name: str, label: str) -> str:
    from ..agent import memory
    p = Path("memory") / name
    if not p.exists():
        return ""
    return p.read_text(encoding="utf-8")[:800]


def _paper_picks_text() -> str:
    p = Path("memory") / "paper_picks.md"
    return p.read_text(encoding="utf-8")[:2000] if p.exists() else ""


def _backtest_stats_md() -> str:
    """var/backtest_stats.json 的显著性摘要（scripts/backtest_stats.py 产出）。

    周报里只放结论行；完整表格在 report/tearsheet-*.html。文件缺失就跳过
    ——统计是增强项，不该让周报因为它挂掉。
    """
    import json
    p = Path("var") / "backtest_stats.json"
    if not p.exists():
        return ""
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return ""
    b = d.get("bootstrap") or {}
    mc = d.get("monte_carlo") or {}
    wf = d.get("walk_forward") or {}
    lines = [f"## 回测统计（{str(d.get('generated', ''))[:10]}）", ""]
    if b.get("p_value") is not None:
        ci = b.get("ci95") or [0, 0]
        lines.append(f"- 超额 vs 510300：日均 {b.get('mean_excess', 0):+.3%}，"
                     f"95%CI [{ci[0]:+.3%}, {ci[1]:+.3%}]，p={b.get('p_value'):.3f}")
    if mc.get("percentile_of_actual") is not None:
        lines.append(f"- 最大回撤 {mc.get('actual_max_dd', 0):.1%}（乱序路径中位 "
                     f"{mc.get('mc_median_dd', 0):.1%}，真实处于 {mc['percentile_of_actual']:.0%} 分位）")
    sm = wf.get("stitched_metrics") or {}
    if sm:
        lines.append(f"- walk-forward 样本外：收益 {sm.get('total_return', 0):+.1%}，"
                     f"Sharpe {sm.get('sharpe', 0):.2f}，回撤 {sm.get('max_drawdown', 0):.1%}")
    stab = wf.get("param_stability") or {}
    if stab:
        lines.append("- 各折选参：" + "；".join(f"{k}={v}" for k, v in stab.items()))
    return "\n".join(lines) if len(lines) > 2 else ""
