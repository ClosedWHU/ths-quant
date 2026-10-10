"""可投资宇宙：A股 ETF / 跨境·港股 ETF / 防御资产 / 港股通个股（默认关闭）。

T+0 / T+1 规则（影响实盘当日能否离场，回测周频下差异不大但 gate 要用）：
    A股股票、A股股票型ETF      T+1
    跨境/港股/债券/黄金 ETF     T+0   （QDII 与债券、货币、黄金 ETF 当日可卖）
    港股通个股                 T+0

港股通个股的 gdzh（沪HK/深HK）与下单路径**尚未用真实委托验证**，
所以默认 enable_hk_stocks=False。要开请先用一笔不会成交的低价限价单验证 mkcode/gdzh。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Instrument:
    code: str
    name: str
    category: str          # broad / sector / cross / defensive / hk_stock
    t_plus: int = 1
    is_stock: bool = False

    @property
    def is_etf(self) -> bool:
        return not self.is_stock


# 宽基
BROAD = [
    Instrument("510300", "沪深300ETF", "broad"),
    Instrument("510500", "中证500ETF", "broad"),
    Instrument("512100", "中证1000ETF", "broad"),
    Instrument("159915", "创业板ETF", "broad"),
    Instrument("588000", "科创50ETF", "broad"),
]
# 行业
SECTOR = [
    Instrument("512880", "证券ETF", "sector"),
    Instrument("512660", "军工ETF", "sector"),
    Instrument("512690", "酒ETF", "sector"),
    Instrument("512010", "医药ETF", "sector"),
    Instrument("512480", "半导体ETF", "sector"),
    Instrument("515790", "光伏ETF", "sector"),
    Instrument("512400", "有色ETF", "sector"),
    Instrument("512980", "传媒ETF", "sector"),
]
# 跨境 / 港股 ETF（T+0）
CROSS = [
    Instrument("513100", "纳指ETF", "cross", t_plus=0),
    Instrument("513500", "标普500ETF", "cross", t_plus=0),
    Instrument("513130", "恒生科技ETF", "cross", t_plus=0),
    Instrument("513050", "中概互联ETF", "cross", t_plus=0),
    Instrument("510900", "H股ETF", "cross", t_plus=0),
    Instrument("159920", "恒生ETF", "cross", t_plus=0),
]
# 防御（T+0）
DEFENSIVE = [
    Instrument("518880", "黄金ETF", "defensive", t_plus=0),
    Instrument("511010", "国债ETF", "defensive", t_plus=0),
    Instrument("511880", "货币ETF", "defensive", t_plus=0),
]
# 港股通个股（T+0，默认关闭）
HK_STOCKS = [
    Instrument("00700", "腾讯控股", "hk_stock", t_plus=0, is_stock=True),
    Instrument("00981", "中芯国际", "hk_stock", t_plus=0, is_stock=True),
    Instrument("03690", "美团-W", "hk_stock", t_plus=0, is_stock=True),
    Instrument("09988", "阿里巴巴-W", "hk_stock", t_plus=0, is_stock=True),
    Instrument("01810", "小米集团-W", "hk_stock", t_plus=0, is_stock=True),
]

RISKY_CATEGORIES = ("broad", "sector", "cross")


def build_universe(include_hk_stocks: bool = False,
                   categories: tuple[str, ...] | None = None,
                   ) -> list[Instrument]:
    """组装可投资宇宙。

    include_hk_stocks  是否纳入港股通个股（默认否，见模块 docstring）
    categories         只保留这些类别；None 表示 broad+sector+cross+defensive
    """
    pool = BROAD + SECTOR + CROSS + DEFENSIVE
    if include_hk_stocks:
        pool = pool + HK_STOCKS
    if categories is not None:
        pool = [i for i in pool if i.category in categories]
    seen, out = set(), []
    for i in pool:
        if i.code not in seen:
            seen.add(i.code)
            out.append(i)
    return out


def risky_codes(universe: list[Instrument]) -> list[str]:
    return [i.code for i in universe if i.category in RISKY_CATEGORIES
            or (i.category == "hk_stock")]


def defensive_codes(universe: list[Instrument]) -> list[str]:
    return [i.code for i in universe if i.category == "defensive"]


def by_code(universe: list[Instrument]) -> dict[str, Instrument]:
    return {i.code: i for i in universe}
