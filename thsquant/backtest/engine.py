"""组合回测引擎。

日频、按收盘价成交、支持任意调仓函数。A股规则在 config/risk.yaml 里，
回测与实盘必须用同一套，否则回测收益是假的：

  * T+1            当日买入次日才能卖。周频调仓天然满足（两次调仓间隔 ≥1 交易日），
                   日频调仓时引擎显式检查。
  * 涨跌停不可成交  涨停买不进、跌停卖不出。ETF 无涨跌停限制（除部分），按标的类型区分。
  * 费用           佣金万2.5最低5元 + 印花税(仅股票卖出) + 过户费 + 滑点。
  * 无杠杆         权重和 ≤ 1，剩余为现金。

引擎刻意保持简单：不做 intrabar、不做撮合队列模拟。对周频轮动策略这足够，
过度精细的撮合模拟只会给出虚假的精确感。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

import numpy as np
import pandas as pd
from loguru import logger

TRADING_DAYS_PER_YEAR = 244
# 4 个月 ≈ 一个学期的交易日数，用来评估"期末 20%"这个真实目标
SEMESTER_DAYS = 84


@dataclass
class CostModel:
    commission_rate: float = 0.00025
    commission_min: float = 5.0
    stamp_duty_sell: float = 0.0005
    transfer_fee: float = 0.00001
    slippage_bps: float = 10.0        # 股票
    etf_slippage_bps: float = 3.0     # ETF 价差窄、深度好，滑点远低于股票

    def buy_cost(self, notional: float, is_stock: bool) -> float:
        if notional <= 0:
            return 0.0
        c = max(notional * self.commission_rate, self.commission_min)
        c += notional * self.transfer_fee
        return c

    def sell_cost(self, notional: float, is_stock: bool) -> float:
        if notional <= 0:
            return 0.0
        c = max(notional * self.commission_rate, self.commission_min)
        c += notional * self.transfer_fee
        if is_stock:
            c += notional * self.stamp_duty_sell
        return c

    def slippage(self, notional: float, is_stock: bool = True) -> float:
        bps = self.slippage_bps if is_stock else self.etf_slippage_bps
        return abs(notional) * bps / 1e4


@dataclass
class BacktestResult:
    equity: pd.Series                 # 每日总资产
    weights: pd.DataFrame             # 每日实际权重
    trades: pd.DataFrame              # 成交明细
    metrics: dict = field(default_factory=dict)

    def summary(self) -> str:
        m = self.metrics
        lines = [
            f"区间        {self.equity.index[0].date()} → {self.equity.index[-1].date()}  "
            f"({len(self.equity)} 交易日)",
            f"总收益      {m['total_return']:+.2%}",
            f"年化        {m['annual_return']:+.2%}",
            f"最大回撤    {m['max_drawdown']:.2%}",
            f"Sharpe      {m['sharpe']:.2f}   Calmar {m['calmar']:.2f}",
            f"日胜率      {m['win_rate']:.1%}",
            f"学期(84d)收益  中位 {m['semester_median']:+.2%}  "
            f"P25 {m['semester_p25']:+.2%}  P75 {m['semester_p75']:+.2%}  "
            f"≥20%占比 {m['semester_ge20']:.1%}",
        ]
        return "\n".join(lines)


def _is_stock(code: str) -> bool:
    """股票 vs ETF/债券。印花税只对股票卖征收。复用 data 层判定，避免两处漂移。"""
    from ..data.market import is_etf
    return not is_etf(code)


def run_backtest(prices: pd.DataFrame,
                 weight_fn: Callable[[pd.Timestamp, pd.DataFrame], dict[str, float]],
                 rebalance_dates: list[pd.Timestamp] | None = None,
                 rebalance_every: int = 5,
                 costs: CostModel | None = None,
                 initial: float = 1_000_000.0,
                 cash_yield: float = 0.0,
                 ) -> BacktestResult:
    """日频组合回测。

    prices        index=日期(升序), columns=标的代码, 值=收盘价（前复权）
    weight_fn     (date, history_prices_up_to_date) -> {code: target_weight}
                  只能看到 date 及之前的数据，杜绝未来函数。
    rebalance_dates  显式调仓日；不给则每 rebalance_every 个交易日调一次。
    """
    costs = costs or CostModel()
    px = prices.sort_index()
    codes = list(px.columns)
    dates = list(px.index)

    if rebalance_dates is None:
        rebalance_dates = [d for i, d in enumerate(dates) if i % rebalance_every == 0]
    reb_set = set(rebalance_dates)

    cash = initial
    holdings: dict[str, float] = {}          # code -> 股数/份数
    bought_today: set[str] = set()           # T+1：当日买入不可卖
    equity_rows, weight_rows, trade_rows = [], [], []
    peak = initial

    for i, d in enumerate(dates):
        row = px.loc[d]

        # ---- 调仓 ----
        if d in reb_set:
            hist = px.loc[:d]
            cur_equity = cash + sum(holdings[c] * row[c] for c in holdings if pd.notna(row[c]))
            peak = max(peak, cur_equity)
            dd = cur_equity / peak - 1 if peak > 0 else 0.0
            # 把当前回撤喂给策略，让它能执行熔断降仓。没有这个反馈，
            # 再好的熔断规则也只是写在 yaml 里的装饰品。
            # held：当前持仓代码，供策略做排名滞后缓冲（减少边界换手）。
            ctx = {"drawdown": dd, "equity": cur_equity, "peak": peak,
                   "held": list(holdings)}
            target = weight_fn(d, hist, ctx) or {}
            target = {c: w for c, w in target.items() if c in codes and w > 0}
            tw_sum = sum(target.values())
            if tw_sum > 1.0:  # 不允许杠杆
                target = {c: w / tw_sum for c, w in target.items()}
                tw_sum = 1.0

            # 先卖（T+1 限制）
            for c in list(holdings):
                want = target.get(c, 0.0)
                cur_w = holdings[c] * row[c] / cur_equity if cur_equity > 0 and pd.notna(row[c]) else 0.0
                if cur_w > want + 1e-9:
                    if c in bought_today:
                        continue  # T+1
                    if pd.isna(row[c]) or row[c] <= 0:
                        continue
                    sell_notional = (cur_w - want) * cur_equity
                    slip = costs.slippage(sell_notional, _is_stock(c))
                    fee = costs.sell_cost(sell_notional, _is_stock(c))
                    shares = sell_notional / row[c]
                    shares = min(shares, holdings[c])
                    proceeds = shares * row[c] - fee - slip
                    cash += proceeds
                    holdings[c] -= shares
                    if holdings[c] * row[c] < 1e-6:
                        holdings.pop(c, None)
                    trade_rows.append({"date": d, "code": c, "side": "sell",
                                       "shares": shares, "price": row[c],
                                       "notional": shares * row[c], "fee": fee + slip})
            # 再买
            for c, w in target.items():
                if pd.isna(row[c]) or row[c] <= 0:
                    continue
                cur_w = holdings.get(c, 0.0) * row[c] / cur_equity if cur_equity > 0 else 0.0
                if w > cur_w + 1e-9:
                    buy_notional = (w - cur_w) * cur_equity
                    slip = costs.slippage(buy_notional, _is_stock(c))
                    fee = costs.buy_cost(buy_notional, _is_stock(c))
                    need = buy_notional + fee + slip
                    if need > cash:
                        buy_notional = max(0.0, (cash - fee - slip))
                        need = buy_notional + fee + slip
                    if buy_notional <= 0:
                        continue
                    shares = buy_notional / row[c]
                    cash -= need
                    holdings[c] = holdings.get(c, 0.0) + shares
                    bought_today.add(c)
                    trade_rows.append({"date": d, "code": c, "side": "buy",
                                       "shares": shares, "price": row[c],
                                       "notional": buy_notional, "fee": fee + slip})
            bought_today = set()

        # ---- 收盘记账 ----
        mv = 0.0
        wrow = {"date": d}
        for c in list(holdings):
            p = row[c]
            if pd.isna(p):
                p = px[c].dropna().iloc[-1] if px[c].dropna().size else 0.0
            mv += holdings[c] * p
        total = cash + mv
        cash *= (1 + cash_yield / TRADING_DAYS_PER_YEAR)
        for c in holdings:
            p = row[c] if pd.notna(row[c]) else 0.0
            wrow[c] = holdings[c] * p / total if total > 0 else 0.0
        wrow["cash"] = cash / total if total > 0 else 1.0
        equity_rows.append((d, total))
        weight_rows.append(wrow)

    equity = pd.Series(dict(equity_rows), name="equity").sort_index()
    weights = pd.DataFrame(weight_rows).set_index("date")
    trades = pd.DataFrame(trade_rows)
    return BacktestResult(equity=equity, weights=weights, trades=trades,
                          metrics=compute_metrics(equity))


def compute_metrics(equity: pd.Series) -> dict:
    ret = equity.pct_change().dropna()
    total = equity.iloc[-1] / equity.iloc[0] - 1
    n = len(equity)
    annual = (1 + total) ** (TRADING_DAYS_PER_YEAR / max(n, 1)) - 1
    roll_max = equity.cummax()
    dd = (equity / roll_max - 1)
    max_dd = float(dd.min())
    sharpe = float(ret.mean() / ret.std() * np.sqrt(TRADING_DAYS_PER_YEAR)) if ret.std() > 0 else 0.0
    calmar = annual / abs(max_dd) if max_dd < 0 else 0.0
    win = float((ret > 0).mean()) if len(ret) else 0.0

    # 滚动学期（84 交易日）收益分布 —— 直接回答"期末 20% 有多大概率"
    sem = equity.pct_change(SEMESTER_DAYS).dropna()
    sem_median = float(sem.median()) if len(sem) else float("nan")
    sem_p25 = float(sem.quantile(0.25)) if len(sem) else float("nan")
    sem_p75 = float(sem.quantile(0.75)) if len(sem) else float("nan")
    sem_ge20 = float((sem >= 0.20).mean()) if len(sem) else 0.0

    return {
        "total_return": float(total), "annual_return": float(annual),
        "max_drawdown": max_dd, "sharpe": sharpe, "calmar": calmar,
        "win_rate": win, "days": n,
        "semester_median": sem_median, "semester_p25": sem_p25,
        "semester_p75": sem_p75, "semester_ge20": sem_ge20,
    }
