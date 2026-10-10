"""报告图表：matplotlib 出图，返回 base64 PNG，内嵌进 HTML。

非交互后端 Agg，中文字体用微软雅黑/黑体（Windows 自带），负数减号不转义。
所有函数只吃 DataFrame/Series，不碰网络——报告生成必须离线可重放。
"""

from __future__ import annotations

import base64
import io

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "Arial Unicode MS"]
plt.rcParams["axes.unicode_minus"] = False
plt.rcParams["figure.dpi"] = 120

_COLOR_UP = "#d43f3f"
_COLOR_DOWN = "#1e9e6a"
_COLOR_LINE = "#2b6cb0"


def _fig_to_b64(fig) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def equity_drawdown(equity: pd.Series, benchmark: pd.Series | None = None,
                    title: str = "权益曲线") -> str:
    """权益曲线 + 回撤双图。benchmark 归一化到同起点。"""
    if equity.empty:
        return ""
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9, 5), sharex=True,
                                   gridspec_kw={"height_ratios": [3, 1]})
    ax1.plot(equity.index, equity.values, color=_COLOR_LINE, lw=1.4, label="策略")
    if benchmark is not None and not benchmark.empty:
        b = benchmark / benchmark.iloc[0] * equity.iloc[0]
        ax1.plot(b.index, b.values, color="#9aa5b1", lw=1.0, label="基准", alpha=0.8)
    ax1.set_title(title)
    ax1.legend(loc="upper left")
    ax1.grid(alpha=0.25)

    peak = equity.cummax()
    dd = (equity / peak - 1) * 100
    ax2.fill_between(dd.index, dd.values, 0, color=_COLOR_DOWN, alpha=0.35)
    ax2.set_ylabel("回撤 %")
    ax2.grid(alpha=0.25)
    fig.tight_layout()
    return _fig_to_b64(fig)


def positions_bar(positions: list, prices: dict[str, float] | None = None) -> str:
    """当前持仓条形图：按市值降序。空仓返回空串。"""
    if not positions:
        return ""
    rows = []
    for p in positions:
        px = (prices or {}).get(p.code) or p.cost_price or 0.0
        rows.append({"name": f"{p.name}({p.code})", "mv": p.balance * px,
                     "pnl": p.pnl_ratio * 100})
    df = pd.DataFrame(rows).sort_values("mv", ascending=True)
    if df.empty:
        return ""
    fig, ax = plt.subplots(figsize=(9, max(2.2, 0.45 * len(df))))
    colors = [_COLOR_UP if v >= 0 else _COLOR_DOWN for v in df["pnl"]]
    ax.barh(df["name"], df["mv"], color=colors, alpha=0.85)
    ax.set_xlabel("市值")
    ax.set_title("当前持仓")
    for i, (_, r) in enumerate(df.iterrows()):
        ax.text(r["mv"], i, f"  {r['mv']/1e4:.1f}万 ({r['pnl']:+.1f}%)",
                va="center", fontsize=8)
    ax.grid(alpha=0.2, axis="x")
    fig.tight_layout()
    return _fig_to_b64(fig)


def trades_timeline(trades: pd.DataFrame) -> str:
    """成交与费用时序：每日买卖笔数 + 累计费用。"""
    if trades.empty:
        return ""
    t = trades.copy()
    t["date"] = pd.to_datetime(t["date"])
    daily = t.groupby("date").agg(n=("side", "size"), fee=("fee", "sum"))
    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(9, 4), sharex=True,
                                   gridspec_kw={"height_ratios": [3, 1]})
    ax1.bar(daily.index, daily["n"], color=_COLOR_LINE, alpha=0.7)
    ax1.set_title("每日成交笔数")
    ax2.plot(daily.index, daily["fee"].cumsum(), color=_COLOR_DOWN, lw=1.2)
    ax2.set_ylabel("累计费用")
    ax1.grid(alpha=0.25)
    ax2.grid(alpha=0.25)
    fig.tight_layout()
    return _fig_to_b64(fig)


def pnl_distribution(trades: pd.DataFrame) -> str:
    """单笔盈亏分布（若有 close_pnl 字段）。否则返回空。"""
    if trades.empty or "pnl" not in trades.columns:
        return ""
    pnl = trades["pnl"].dropna()
    if pnl.empty:
        return ""
    fig, ax = plt.subplots(figsize=(6, 3))
    ax.hist(pnl, bins=20, color=_COLOR_LINE, alpha=0.7)
    ax.axvline(0, color="#888", lw=0.8)
    ax.set_title(f"单笔盈亏分布（均值 {pnl.mean():+.1f}）")
    ax.grid(alpha=0.2)
    fig.tight_layout()
    return _fig_to_b64(fig)
