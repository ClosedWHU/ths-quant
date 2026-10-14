"""同花顺模拟炒股（虚拟交易所）数据模型。

字段名对应 mncg.10jqka.com.cn/cgiwt 接口返回的混淆键，映射关系实测自
Cfu4536/ths_simulated_API 与本仓库 2026-10 的匿名探测（返回 -1011 资金账号不存在，
说明协议未变）。

    d_2102 证券代码      d_2103 证券名称      d_2106 股东账号
    d_2108 市场类型      d_2109 委托类别      d_2105 委托状态
    d_2117 股票余额      d_2121 可用余额      d_2122 成本价
    d_2124 现价          d_2125 持仓市值      d_2126 委托数量
    d_2127 委托价格      d_2135 合同编号      d_2139 委托日期
    d_2140 委托时间      d_2147 浮动盈亏      d_2164 市值/余额（接口口径不一）
    d_2167 市场代码      d_3616 盈亏比例（可能为小数，也可能为百分数）
    kyje   可用金额
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 委托终态：进入这些状态就撤不了了。
# 注意"部成"不在此列——部分成交的剩余部分仍可撤，只有"部成后已撤"才是终态。
TERMINAL_ORDER_STATES = ("已成", "已撤", "废单", "已废", "部成后已撤", "部成已撤", "已确认")


@dataclass(frozen=True)
class Fund:
    """资金。柜台返回多个口径，务必分清（实测 2026-10）：

      kyje 可用金额 —— 挂单未成交时会被冻结，不等于全部
      djje 冻结金额 —— 在途委托占用的钱
      zjye 资金余额 —— 可用 + 冻结
      zzc  总资产   —— 资金 + 持仓市值。**算回撤/权益必须用这个**，
                      否则一笔大挂单会让"可用资金"骤降、回撤被误判成腰斩。
    """

    available: float
    frozen: float = 0.0
    balance: float = 0.0
    total_assets: float = 0.0

    @staticmethod
    def parse(data: dict) -> "Fund":
        kyje = _f(data.get("kyje"))
        return Fund(
            available=kyje,
            frozen=_f(data.get("djje")),
            balance=_f(data.get("zjye")),
            total_assets=_f(data.get("zzc")) or _f(data.get("zjye")) or kyje,
        )


@dataclass(frozen=True)
class Quote:
    """qry_stock 返回的单只标的快照 + 五档。

    ok=False 表示柜台行情服务被禁用（比赛账号常见，返回 -99
    「暂时不提供[柜台查询证券行情(B)]功能的服务」）。此时 **mkcode 仍然可用**
    （-99 的响应里也带 result.data.mkcode），但 price/can_buy/五档 全空。
    下单时的价格必须改从行情数据源（akshare/efinance）拿。
    """

    code: str
    price: float
    can_buy: int
    mkcode: str
    bid_prices: tuple = ()
    bid_volumes: tuple = ()
    ask_prices: tuple = ()
    ask_volumes: tuple = ()
    ok: bool = True

    @staticmethod
    def parse(code: str, d: dict, ok: bool = True) -> "Quote":
        return Quote(
            code=code,
            price=_f(d.get("st_price")),
            can_buy=_i(d.get("canbuy")),
            mkcode=str(d.get("mkcode", "")),
            bid_prices=tuple(_f(d.get(f"mrjw{i}")) for i in range(1, 6)),
            bid_volumes=tuple(_i(d.get(f"mrsl{i}")) for i in range(1, 6)),
            ask_prices=tuple(_f(d.get(f"mcjw{i}")) for i in range(1, 6)),
            ask_volumes=tuple(_i(d.get(f"mcsl{i}")) for i in range(1, 6)),
            ok=ok,
        )


@dataclass(frozen=True)
class Position:
    """持仓。A股 T+1：available 才是今天能卖的量，balance 是总持有量。"""

    code: str
    name: str
    gdzh: str
    mkcode: str
    balance: int
    available: int
    market_value: float
    cost_price: float
    pnl: float
    pnl_ratio: float
    mktype: str = ""
    current_price: float = 0.0

    @staticmethod
    def parse(d: dict) -> "Position":
        balance = _i(d.get("d_2117"))
        cost_price = _f(d.get("d_2122"))
        current_price = _f(d.get("d_2124"))
        pnl = _f(d.get("d_2147"))
        return Position(
            code=str(d.get("d_2102", "")),
            name=str(d.get("d_2103", "")),
            gdzh=str(d.get("d_2106", "")),
            mkcode=str(d.get("d_2167", "")),
            balance=balance,
            available=_i(d.get("d_2121")),
            market_value=_parse_market_value(d, balance, cost_price, current_price),
            cost_price=cost_price,
            pnl=pnl,
            pnl_ratio=_parse_pnl_ratio(d, balance, cost_price, current_price, pnl),
            mktype=str(d.get("d_2108", "")),
            current_price=current_price,
        )


@dataclass(frozen=True)
class Order:
    """委托。htbh(合同编号) + wtrq(委托日期) 是撤单的唯一凭据。"""

    contract_no: str
    date: str
    time: str
    code: str
    name: str
    side: str
    price: float
    amount: int
    status: str
    mktype: str = ""

    @staticmethod
    def parse(d: dict) -> "Order":
        return Order(
            contract_no=str(d.get("d_2135", "")),
            date=str(d.get("d_2139", "")),
            time=str(d.get("d_2140", "")),
            code=str(d.get("d_2102", "")),
            name=str(d.get("d_2103", "")),
            side=str(d.get("d_2109", "")),
            price=_f(d.get("d_2127")),
            amount=_i(d.get("d_2126")),
            status=str(d.get("d_2105", "")),
            mktype=str(d.get("d_2108", "")),
        )

    @property
    def cancellable(self) -> bool:
        """是否还能撤。

        用显式终态集合，不要用「包含'成'/'撤'就不可撤」这种子串启发式——
        **部成（部分成交）是可以撤剩余部分的**，但它含有"成"字，会被误杀。
        而 `部成后已撤` 才是终态（guling-trader 的 query_order 也是按这两个
        cancel_state 判撤单是否被柜台确认的）。
        """
        s = self.status.strip()
        if not self.contract_no:
            return False
        if not s:
            # 状态字段缺失时按可撤处理，交给柜台判——本地猜错的成本更高
            return True
        return not any(t in s for t in TERMINAL_ORDER_STATES)


@dataclass
class Receipt:
    """下单/撤单回执。

    ok=False 时 code/msg 携带柜台原因，常见的：
      -1011 资金账号不存在（cookie 失效或 gdzh 错）
      其余为风控/价格笼子/资金不足
    """

    ok: bool
    code: int
    msg: str
    contract_no: str = ""      # 柜台合同号（从"合同号为:xxx"回执解析），成交确认/撤单凭据
    raw: dict = field(default_factory=dict)

    def __bool__(self) -> bool:
        return self.ok


class SessionExpired(RuntimeError):
    """cookie 失效。调用方应触发重新登录而不是重试下单。"""


class ProtocolError(RuntimeError):
    """接口形状与预期不符（分段缺失、字段改名、返回结构变化）。

    必须与 SessionExpired 区分开：会话失效的正确反应是重新登录，
    协议变更的正确反应是**停下来报警**——重登一百次也不会让字段名变回来，
    而盲目重试只会把风控招惹上。
    """


def _f(v) -> float:
    try:
        return float(str(v).replace(",", "").strip() or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _i(v) -> int:
    try:
        return int(float(str(v).replace(",", "").strip() or 0))
    except (TypeError, ValueError):
        return 0


def _parse_market_value(d: dict, balance: int, cost_price: float,
                        current_price: float) -> float:
    candidates = [v for v in (_f(d.get("d_2125")), _f(d.get("d_2164"))) if v > 0]
    if current_price > 0:
        computed = balance * current_price
        candidates.append(computed)
        if candidates:
            return min(candidates, key=lambda v: abs(v - computed))
    if candidates:
        return candidates[0]
    if cost_price > 0:
        return balance * cost_price
    return 0.0


def _parse_pnl_ratio(d: dict, balance: int, cost_price: float,
                     current_price: float, pnl: float) -> float:
    raw = _f(d.get("d_3616"))
    cost_value = balance * cost_price
    computed: float | None = None
    if cost_value > 0 and pnl:
        computed = pnl / cost_value
    elif current_price > 0 and cost_price > 0:
        computed = current_price / cost_price - 1.0

    if computed is None:
        return raw / 100.0 if abs(raw) > 1.0 else raw
    if raw:
        return raw if abs(raw - computed) <= abs(raw / 100.0 - computed) else raw / 100.0
    return computed
