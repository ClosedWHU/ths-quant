"""市场宽度信号。

乐咕只给**当日**宽度（涨停/跌停/涨跌家数），没有可靠历史源，所以它不能进回测，
只能做**同日风控否决**——这不依赖历史，反而是它最该用的地方：

  上涨家数占比过低  → 今天不新增任何买入（只允许减仓/持有）
  跌停数 ≥ 涨停数    → 同上

这就是对"追涨杀跌"的第一道同日护栏：情绪退潮的日子，规则信号再强也不开新仓。
历史回测测不了这一条，但它的方向性收益是显然的（避开退潮日的接盘）。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Breadth:
    up: float
    down: float
    limit_up: float
    limit_down: float
    active: float = 0.0

    @property
    def up_ratio(self) -> float:
        total = self.up + self.down
        return self.up / total if total > 0 else 0.5

    @property
    def risky(self) -> bool:
        """情绪退潮：上涨占比 < 35% 或 跌停 ≥ 涨停（且非全市场停牌）。"""
        if self.active < 30:
            return False
        return self.up_ratio < 0.35 or (self.limit_down > 0 and self.limit_down >= self.limit_up)

    def describe(self) -> str:
        return (f"涨{self.up:.0f} 跌{self.down:.0f} 涨停{self.limit_up:.0f} "
                f"跌停{self.limit_down:.0f} 上涨占比{self.up_ratio:.0%} "
                f"{'[退潮-禁新开仓]' if self.risky else '[正常]'}")


def breadth_from_market(md) -> Breadth:
    """从 data 层拉当日宽度。失败时返回中性 Breadth（不否决）。"""
    try:
        b = md.market_breadth()
        return Breadth(
            up=float(b.get("上涨", 0)), down=float(b.get("下跌", 0)),
            limit_up=float(b.get("涨停", 0)), limit_down=float(b.get("跌停", 0)),
            active=float(b.get("上涨", 0)) + float(b.get("下跌", 0)),
        )
    except Exception:
        return _neutral_breadth()


def _neutral_breadth() -> Breadth:
    return Breadth(up=3000, down=2000, limit_up=50, limit_down=10, active=5000)
