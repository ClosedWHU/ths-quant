"""下单前的硬闸。Agent/策略的建议必须过这里，任何一条不满足就砍掉或缩减。

这一层是**代码**，不是 LLM。config/risk.yaml 里 `llm_can_override_risk: false`。

职责（按顺序）：
  1. 止损      个股浮亏触及 stock_stop_loss → 清该仓（只卖可用量，守 T+1）
  2. 熔断      组合回撤触及档位 → 总仓位乘子下调
  3. 单票上限  目标市值 ≤ max_single_pct × 权益
  4. 类别上限  同一 category（当作板块代理）合计 ≤ max_sector_pct × 权益
  5. 总仓上限  风险+防御合计 ≤ max_total_pct × 权益
  6. T+1      卖出量 ≤ 可用量（T+0 品种可卖全部）
  7. 整手      股数向下取整到 100

输出 (orders, rejections)。orders 卖单在前——先腾现金再买。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from loguru import logger

from ..strategy.universe import Instrument
from ..trade.models import Position

LOT = 100


@dataclass
class OrderIntent:
    code: str
    side: str          # "buy" | "sell"
    shares: int
    price: float       # 参考价（限价用）；0 表示市价/对手价
    reason: str = ""


@dataclass
class GateResult:
    orders: list[OrderIntent] = field(default_factory=list)
    rejections: list[str] = field(default_factory=list)
    exposure: float = 0.0          # 批准后的目标总仓位
    multiplier: float = 1.0        # 熔断乘子

    def summary(self) -> str:
        buys = [o for o in self.orders if o.side == "buy"]
        sells = [o for o in self.orders if o.side == "sell"]
        return (f"orders={len(self.orders)}(buy {len(buys)}/sell {len(sells)}) "
                f"exposure={self.exposure:.1%} breaker×{self.multiplier} "
                f"rejected={len(self.rejections)}")


def _lot_down(shares: float) -> int:
    return int(shares // LOT) * LOT


class RiskGate:
    def __init__(self, risk: dict, universe: dict[str, Instrument]) -> None:
        self.r = risk
        self.u = universe

    def _p(self, *keys, default=None):
        node = self.r
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node

    def breaker_multiplier(self, drawdown: float) -> float:
        cb = self.r.get("circuit_breaker") or {}
        mult = 1.0
        breached = []
        for key, lvl in cb.items():
            if not isinstance(lvl, dict) or "drawdown" not in lvl:
                continue
            if drawdown <= float(lvl["drawdown"]):
                breached.append((float(lvl["drawdown"]), float(lvl["forced_total_pct"])))
        if breached:
            mult = min(m for _, m in breached)
        return mult

    def evaluate(self,
                 *,
                 equity: float,
                 cash: float,
                 positions: list[Position],
                 prices: dict[str, float],
                 target_weights: dict[str, float],
                 drawdown: float,
                 block_new_buys: bool = False,
                 ) -> GateResult:
        res = GateResult()
        if equity <= 0:
            res.rejections.append("权益为 0，拒绝一切")
            return res

        mult = self.breaker_multiplier(drawdown)
        res.multiplier = mult
        if mult <= 0:
            # 熔断清仓档：只出不进
            for p in positions:
                sellable = self._sellable(p)
                if sellable > 0:
                    res.orders.append(OrderIntent(p.code, "sell", sellable,
                                                  prices.get(p.code, 0.0),
                                                  "熔断清仓档"))
            res.exposure = 0.0
            logger.warning("熔断清仓档触发（drawdown={:.1%}），只生成卖单", drawdown)
            return res

        max_single = float(self._p("position", "max_single_pct", default=0.30))
        max_sector = float(self._p("position", "max_sector_pct", default=0.50))
        max_total = float(self._p("position", "max_total_pct", default=0.95))
        stop = float(self._p("stop", "stock_stop_loss", default=-0.05))

        # ---- 1. 止损：先于一切目标 ----
        stop_codes = set()
        for p in positions:
            if p.pnl_ratio <= stop:
                stop_codes.add(p.code)
                sellable = self._sellable(p)
                if sellable > 0:
                    res.orders.append(OrderIntent(p.code, "sell", sellable,
                                                  prices.get(p.code, 0.0),
                                                  f"止损 pnl={p.pnl_ratio:.1%} ≤ {stop:.0%}"))
                    res.rejections.append(f"{p.code} 触发止损，目标权重作废")
                target_weights = {k: v for k, v in target_weights.items() if k != p.code}

        # ---- 2. 目标市值，套上限 ----
        if block_new_buys:
            res.rejections.append("市场宽度退潮，禁新开风险仓")
            held_weights = {
                p.code: p.balance * prices.get(p.code, 0.0) / equity
                for p in positions if prices.get(p.code, 0.0) > 0
            }
            defensive_targets = {}
            for code, w in target_weights.items():
                inst = self.u.get(code)
                if inst is not None and inst.category == "defensive":
                    defensive_targets[code] = w
            target_weights = {**held_weights, **defensive_targets}
        # 集中度上限（单票/类别）是为了限制**个股特质风险**。防御资产（货币/国债/黄金）
        # 几乎没有特质风险，risk-off 时本来就该允许满仓防御；套 30% 帽子会把
        # "100% 防御"砍成"30% 防御 + 70% 闲现金"，白白丢掉防御仓的收益。
        cat_notional: dict[str, float] = {}
        desired: dict[str, float] = {}     # code -> 目标市值
        for code, w in target_weights.items():
            inst = self.u.get(code)
            if inst is None:
                res.rejections.append(f"{code} 不在 universe，跳过")
                continue
            notional = w * equity * mult
            if inst.category != "defensive":
                notional = min(notional, max_single * equity)
                cat = inst.category
                room = max_sector * equity - cat_notional.get(cat, 0.0)
                if notional > room:
                    res.rejections.append(f"{code} 类别 {cat} 超上限，缩减 {notional:,.0f}→{max(room,0):,.0f}")
                    notional = max(room, 0.0)
                cat_notional[cat] = cat_notional.get(cat, 0.0) + notional
            desired[code] = notional

        total_target = sum(desired.values())
        if total_target > max_total * equity:
            scale = max_total * equity / total_target
            desired = {c: v * scale for c, v in desired.items()}
            res.rejections.append(f"总仓位超 {max_total:.0%}，等比缩减 ×{scale:.2f}")
        res.exposure = sum(desired.values()) / equity

        # ---- 3. 现有持仓市值 ----
        held: dict[str, float] = {}
        for p in positions:
            px = prices.get(p.code) or p.cost_price
            held[p.code] = p.balance * px

        # ---- 4. 卖单（止损之外：超配的部分）----
        for p in positions:
            if p.code in stop_codes:
                continue
            px = prices.get(p.code) or p.cost_price
            if px <= 0:
                continue
            cur = held[p.code]
            want = desired.get(p.code, 0.0)
            if cur > want + max(px * LOT, 1.0):     # 超配超过一手才动，避免碎股 churn
                sell_notional = cur - want
                shares = _lot_down(sell_notional / px)
                shares = min(shares, self._sellable(p))
                if shares >= LOT:
                    res.orders.append(OrderIntent(p.code, "sell", shares, px, "减超配"))

        # ---- 5. 买单（用"当前现金 + 卖单回收"估算可用）----
        sell_proceeds = sum(o.shares * o.price for o in res.orders if o.side == "sell")
        avail_cash = cash + sell_proceeds
        for code, notional in sorted(desired.items(), key=lambda kv: -kv[1]):
            px = prices.get(code, 0.0)
            if px <= 0:
                res.rejections.append(f"{code} 无可用价格，跳过买入")
                continue
            cur = held.get(code, 0.0)
            if notional <= cur + px * LOT:
                continue                              # 已够或差额不足一手
            buy_notional = notional - cur
            buy_notional = min(buy_notional, avail_cash)
            shares = _lot_down(buy_notional / px)
            if shares < LOT:
                continue
            cost = shares * px
            res.orders.append(OrderIntent(code, "buy", shares, px, "建仓/加配"))
            avail_cash -= cost

        res.orders.sort(key=lambda o: 0 if o.side == "sell" else 1)
        return res

    def _sellable(self, p: Position) -> int:
        """T+1：A股股票/股票型ETF 当日买入不可卖，只能卖 available；T+0 品种可卖全部。"""
        inst = self.u.get(p.code)
        if inst is not None and inst.t_plus == 0:
            return p.balance
        return p.available
