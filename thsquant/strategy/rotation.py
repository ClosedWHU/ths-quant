"""ETF/指数动量轮动 + 趋势风控过滤。

为什么是 ETF 轮动而不是选股：
  * 情绪宽度（涨停家数）没有可靠历史源，选股型情绪周期策略**无法回测**，
    无法回测的策略就不该上实盘。
  * ETF 无印花税、无个股暴雷、流动性好，且跨境/债券/黄金 ETF 提供了
    股票之外的收益来源——这是"4 个月 20%"在不加杠杆前提下最现实的来源。
  * 动量轮动是少数在 A股 ETF 上长期有正超额、且逻辑简单到能写进课程报告的策略。

结构（对应柚子AI 的五层里可回测的那部分）：
  风控层  锚定指数（沪深300）close > MA(risk_ma) 才允许持有风险资产，否则只拿防御资产
  择时层  动量 = close[t-skip] / close[t-skip-mom_window] - 1（跳过最近几天，减弱反转噪声）
  选股层  风险资产里动量前 K 名等权；防御资产里动量前 Kd 名
  仓位层  权重和 ≤ 1，剩余为现金；不允许杠杆

全部是价格的纯函数，回测与实盘共用同一份代码。
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

# 风险资产：宽基 + 行业 + 跨境
RISKY = [
    "510300",  # 沪深300
    "510500",  # 中证500
    "512100",  # 中证1000
    "159915",  # 创业板
    "588000",  # 科创50
    "512880",  # 证券
    "512660",  # 军工
    "512690",  # 酒
    "512010",  # 医药
    "512480",  # 半导体
    "515790",  # 光伏
    "512400",  # 有色
    "512980",  # 传媒
    "513100",  # 纳指
    "513500",  # 标普500
    "513130",  # 恒生科技
]
# 防御资产：黄金 + 国债
DEFENSIVE = [
    "518880",  # 黄金
    "511010",  # 国债
    "511880",  # 货币
]
ANCHOR = "510300"  # 风控锚定指数


@dataclass
class Breaker:
    """组合级熔断。与 config/risk.yaml 的 circuit_breaker 对齐。

    按「距自身权益高点的回撤」降总仓位。这是让进取配置变得可承受的关键：
    没有它，k=3 动量在熊市学期能亏 45%；有了它，亏到 -8% 就降到三成仓、
    -12% 清仓，把最坏情况从"腰斩"变成"可控的小亏"。
    """

    levels: tuple[tuple[float, float], ...] = ((-0.05, 0.6), (-0.08, 0.3), (-0.12, 0.0))

    def exposure(self, drawdown: float) -> float:
        """取"已击穿的最深一档"对应的仓位乘子。

        注意是**所有已击穿档里取最小乘子**，不能按顺序遍历后赋值——
        那样浅档会在循环末尾覆盖深档（-8% 时先设 0.3 又被 -5% 档改回 0.6）。
        """
        breached = [m for thr, m in self.levels if drawdown <= thr]
        return min(breached) if breached else 1.0


@dataclass
class RotationStrategy:
    """动量轮动。__call__(date, hist, ctx) -> {code: weight}，只允许看 hist(<=date)。"""

    risky: list[str] = field(default_factory=lambda: list(RISKY))
    defensive: list[str] = field(default_factory=lambda: list(DEFENSIVE))
    anchor: str = ANCHOR
    k: int = 3                    # 风险资产持有只数
    kd: int = 2                   # 防御资产持有只数（黄金+国债，别全押货币）
    defensive_top_weight: float = 0.8
    mom_window: int = 20          # 动量回看窗口
    skip: int = 5                 # 跳过最近 N 天，减弱短期反转
    risk_ma: int = 20             # 风控均线
    defensive_weight: float = 1.0  # 风控关闭时防御资产总仓位
    breaker: Breaker = field(default_factory=Breaker)
    use_breaker: bool = True
    # —— 换手与跨资产过滤 ——
    # 排名滞后缓冲：已持仓的标的排名跌出 top-k 但仍在 top-(k+buffer) 内就不换，
    # 只有跌出缓冲带才让位给新上榜者。动量排名在边界附近频繁抖动时，
    # 每次抖动都是一次双边成本；缓冲带用"名次差"换"换手率"。
    # 持仓通过 ctx["held"]（代码列表）传入——策略保持无状态纯函数。
    rank_buffer: int = 0
    # 跨资产双动量：risk-on 时若风险资产最强动量 ≤ 防御资产（黄金/国债）最强
    # 动量，本次调仓整体转防御配置。与 mom>0 的现金门槛互补：一个比现金，
    # 一个比债券——股票"涨得不如债券"时不该硬拿着股票。
    dual_momentum: bool = False
    # —— 成熟指标过滤器（MyTT，close-only）——
    # RSI 超买过滤默认开启：A/B 回测显示它是唯一在熊/牛两个窗口都改善 Sharpe 与
    # 回撤的过滤，且正是"防追涨"——涨到超买就不追。MACD 趋势是 regime 赌博
    # （2021-26 全区间 -12.9%，近期 +66.6%），默认关。
    use_macd: bool = False     # 风控改为 MACD DIF>DEA（趋势向上），替代 MA20
    use_rsi: bool = True       # 动量候选里剔除 RSI 超买（减少追涨）
    defensive_rsi_filter: bool = False
    rsi_max: float = 70.0
    rsi_period: int = 24

    def regime_on(self, hist: pd.DataFrame) -> bool:
        """锚定指数是否在均线上方（risk-on）。use_macd 时改用 MACD 趋势。"""
        if self.anchor not in hist.columns:
            return False
        s = hist[self.anchor].dropna()
        # MACD 需要更长的 EMA 热身（~60 周期才稳定），基线 MA 只需 risk_ma
        need = 60 if self.use_macd else self.risk_ma
        if len(s) < need + 1:
            return False
        if self.use_macd:
            import MyTT
            dif, dea, _ = MyTT.MACD(np.asarray(s, float), 12, 26, 9)
            return bool(dif[-1] > dea[-1])
        ma = s.rolling(self.risk_ma).mean().iloc[-1]
        return bool(s.iloc[-1] > ma)

    def _rsi_overbought(self, s: pd.Series) -> bool:
        if not self.use_rsi:
            return False
        try:
            import MyTT
            # 平盘序列（如货币ETF）SMA(ABS(DIF))=0 会除零，压制 numpy 告警
            with np.errstate(divide="ignore", invalid="ignore"):
                rsi = MyTT.RSI(np.asarray(s, float), self.rsi_period)
            return bool(np.isfinite(rsi[-1]) and rsi[-1] > self.rsi_max)
        except Exception:
            return False

    def _momentum(self, hist: pd.DataFrame, codes: list[str], *,
                  apply_rsi: bool = True) -> pd.Series:
        out = {}
        for c in codes:
            if c not in hist.columns:
                continue
            s = hist[c].dropna()
            if len(s) < self.mom_window + self.skip + 1:
                continue
            end = s.iloc[-1 - self.skip] if self.skip else s.iloc[-1]
            start = s.iloc[-1 - self.skip - self.mom_window]
            if start <= 0:
                continue
            if apply_rsi and self._rsi_overbought(s):
                continue
            out[c] = end / start - 1.0
        return pd.Series(out, dtype=float)

    def _pick_with_buffer(self, ranked: list[str], k: int, held: set[str]) -> list[str]:
        """排名滞后缓冲选股：持仓跌出 top-k 但仍在 top-(k+buffer) 内就保留。

        绝对动量过滤在调用前已完成（负动量的持仓照样被剔除——缓冲只影响
        名次边界上的换仓，不放松风控）。返回按动量名次排序的 picks。
        """
        if not self.rank_buffer or not held:
            return ranked[:k]
        zone = ranked[:k + self.rank_buffer]
        keep = sorted((c for c in zone if c in held), key=ranked.index)[:k]
        fill = [c for c in ranked if c not in keep][:k - len(keep)]
        return sorted(keep + fill, key=ranked.index)

    def __call__(self, date: pd.Timestamp, hist: pd.DataFrame, ctx: dict | None = None) -> dict[str, float]:
        on = self.regime_on(hist)

        # 跨资产双动量：股票最强动量跑不赢防御资产 → 本次整体转防御
        if on and self.dual_momentum:
            risky_best = self._best_momentum(hist, self.risky, apply_rsi=True)
            def_best = self._best_momentum(hist, self.defensive, apply_rsi=False)
            if risky_best <= max(def_best, 0.0):
                on = False

        pool = self.risky if on else self.defensive
        k = self.k if on else self.kd
        total = 1.0 if on else self.defensive_weight

        if self.use_breaker and ctx:
            total *= self.breaker.exposure(float(ctx.get("drawdown", 0.0)))
        if total <= 0:
            return {}

        mom = self._momentum(hist, pool, apply_rsi=on or self.defensive_rsi_filter)
        if mom.empty:
            return {}
        # 只持有正动量；全负则空仓（risk-on 但全线走弱时不硬接刀）
        mom = mom[mom > 0].sort_values(ascending=False)
        held = set((ctx or {}).get("held") or ())
        picks = self._pick_with_buffer(list(mom.index), k, held)
        if not picks:
            return {}
        if on:
            w = total / len(picks)
            return {c: w for c in picks}
        weights = self._defensive_weights(len(picks), total)
        return {c: w for c, w in zip(picks, weights) if w > 1e-9}

    def _best_momentum(self, hist: pd.DataFrame, codes: list[str], *,
                       apply_rsi: bool) -> float:
        mom = self._momentum(hist, codes, apply_rsi=apply_rsi)
        return float(mom.max()) if not mom.empty else 0.0

    def _defensive_weights(self, n: int, total: float) -> list[float]:
        if n <= 0:
            return []
        if n == 1:
            return [total]
        top = max(0.0, min(1.0, self.defensive_top_weight))
        rest = (1.0 - top) / (n - 1)
        return [total * top] + [total * rest] * (n - 1)


def describe(regime_series: pd.Series) -> str:
    """风控开关的时间占比，用于报告里解释策略为什么某段时间空仓。"""
    on = regime_series.astype(bool)
    return f"risk-on 占比 {on.mean():.1%}（{on.sum()}/{len(on)} 交易日）"
