"""盘中兜底处置：止损、熔断降仓、卖单重报、废单清理。

正常周期（09:35 / 14:50）做完整调仓；盘中轮询只做这些"兜底"，且**只卖不买**——
既能在极端行情下更快反应，又不会因为频繁轮询去追涨杀跌、增加换手。

卖单挂出超时未成交的，撤销后按对手价重报（每天每标的限 MAX_REPRICE_PER_DAY 次）；
重报额度用完或部成的单，退回废单清理逻辑撤销。2026-10-13 的教训：调仓卖单
挂在最新价上 35 分钟没成交，被兜底一撤了之，结果只成交了买单腿。

所有逻辑都是纯函数（吃数据、吐指令），可离线单测。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from ..trade.models import Order, Position
from .gate import OrderIntent

# 挂单超过这个秒数仍未成交，视为废单，撤销释放冻结资金
STALE_ORDER_SECONDS = 1800

# 卖单挂这么久还没成交就先撤了按对手价重报（比废单清理更积极——卖出必须成交）
REPRICE_AFTER_SECONDS = 600
MAX_REPRICE_PER_DAY = 2

# 盘中轮询的交易时段（A 股 9:30-15:00，含午休，午休时行情冻结、轮询无副作用）
WATCH_OPEN = (9, 30)
WATCH_CLOSE = (15, 0)


@dataclass
class Emergency:
    sells: list[OrderIntent] = field(default_factory=list)
    cancels: list[Order] = field(default_factory=list)
    reprices: list[Order] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.sells and not self.cancels and not self.reprices


def forced_total_pct(risk: dict, drawdown: float) -> float:
    """按回撤取应保留的最高仓位（取已击穿各档的最小值）。"""
    cb = risk.get("circuit_breaker") or {}
    pct = 1.0
    for lvl in cb.values():
        if isinstance(lvl, dict) and "drawdown" in lvl and drawdown <= float(lvl["drawdown"]):
            pct = min(pct, float(lvl.get("forced_total_pct", 1.0)))
    return pct


def _sellable(p: Position, universe: dict) -> int:
    inst = universe.get(p.code)
    return p.balance if (inst is not None and inst.t_plus == 0) else p.available


def _lots(n: int) -> int:
    return (int(n) // 100) * 100


def _order_dt(o: Order) -> datetime | None:
    try:
        return datetime.strptime(f"{o.date} {o.time}", "%Y%m%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def reprice_key(o: Order) -> str:
    """重报次数按 日期|代码 记账（同一天同一标的的卖单共享重试额度）。"""
    return f"{o.date}|{o.code}"


def compute_emergency(*,
                      positions: list[Position],
                      prices: dict[str, float],
                      equity: float,
                      drawdown: float,
                      risk: dict,
                      universe: dict,
                      orders: list[Order] | None = None,
                      now: datetime | None = None,
                      stale_seconds: int = STALE_ORDER_SECONDS,
                      reprice_after_sec: int = REPRICE_AFTER_SECONDS,
                      reprice_counts: dict[str, int] | None = None,
                      max_reprice: int = MAX_REPRICE_PER_DAY,
                      ) -> Emergency:
    """产出盘中兜底指令。只卖不买，绝不追信号。"""
    em = Emergency()
    if equity <= 0:
        return em

    stop = float((risk.get("stop") or {}).get("stock_stop_loss", -0.05))
    stopped: set[str] = set()

    # 1. 个股止损（用实时价对成本价，不等柜台返回的盈亏字段，那个可能是昨收口径）
    for p in positions:
        px = prices.get(p.code, 0.0) or p.cost_price
        if p.cost_price <= 0 or px <= 0:
            continue
        pnl = px / p.cost_price - 1.0
        if pnl <= stop:
            lots = _lots(_sellable(p, universe))
            if lots > 0:
                em.sells.append(OrderIntent(p.code, "sell", lots, px, f"盘中止损 {pnl:.1%}"))
                em.reasons.append(f"{p.code} 止损：{pnl:.1%}（≤{stop:.0%}）")
                stopped.add(p.code)

    # 2. 熔断降仓（回撤越过档位 → 减到 forced_total_pct）
    forced = forced_total_pct(risk, drawdown)
    if forced < 1.0:
        mv = sum(p.balance * (prices.get(p.code, 0.0) or p.cost_price) for p in positions)
        target_mv = equity * forced
        if mv > target_mv and mv > 0:
            scale = target_mv / mv
            for p in positions:
                if p.code in stopped:
                    continue
                px = prices.get(p.code, 0.0) or p.cost_price
                if px <= 0:
                    continue
                want_sell = p.balance * (1.0 - scale)
                lots = _lots(min(want_sell, _sellable(p, universe)))
                if lots > 0:
                    em.sells.append(OrderIntent(p.code, "sell", lots, px,
                                                f"熔断降仓 {drawdown:.1%}"))
            em.reasons.append(f"熔断：回撤 {drawdown:.1%} → 仓位压到 {forced:.0%}")

    # 3. 挂单处置：卖单先"撤了重报"（成交优先），其余超时才当废单撤掉
    if orders:
        now = now or datetime.now()
        counts = reprice_counts or {}
        for o in orders:
            if not o.cancellable:
                continue
            dt = _order_dt(o)
            if dt is None:
                continue
            age = (now - dt).total_seconds()
            # 部成的单不自动重报（柜台查不到已成数量，重报全量会超卖），留给废单清理
            if (o.side == "卖出" and "部成" not in o.status
                    and age > reprice_after_sec
                    and counts.get(reprice_key(o), 0) < max_reprice):
                em.reprices.append(o)
                em.reasons.append(
                    f"卖单重报 {o.code} {o.contract_no}（挂 {age / 60:.0f} 分钟未成交，撤后按对手价重报）")
                continue
            if age > stale_seconds:
                em.cancels.append(o)
                em.reasons.append(f"撤废单 {o.code} {o.contract_no}（挂单超时）")

    return em
