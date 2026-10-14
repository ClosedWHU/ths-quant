"""同花顺模拟炒股（虚拟交易所）交易客户端。

协议实测于 2026-10-10：匿名 POST 各端点均返回结构化 JSON
（`{"errorcode":-1011,"errormsg":"资金账号不存在。"}`），确认**纯 cookie 鉴权，
无 WAF、无签名、无 token**。这与 upass.10jqka.com.cn 的 Chameleon(瑞数系) 动态
令牌保护形成对比——登录必须走真实浏览器，但登录之后的全部交易都能纯 HTTP 完成。

端点：
    POST /cgiwt/delegate/tradestock/      买入 / 卖出（type 区分）
    POST /cgiwt/delegate/cancelDelegated/ 撤单
    POST /cgiwt/delegate/updateclass      查资金 / 持仓 / 委托（updateClass 组合）
    POST /cgiwt/delegate/qrystock/        查现价、可买量、市场代码、五档

用法：
    from thsquant.trade.client import ThsClient
    c = ThsClient.from_cookie_file("var/cookies.json")
    print(c.fund(), c.positions())
    c.buy("600519", 100)          # 市价（对手价）
    c.sell("600519", 100, 1680.0) # 限价
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Iterable

import requests
from loguru import logger

from .models import Fund, Order, Position, ProtocolError, Quote, Receipt, SessionExpired

BASE = "https://mncg.10jqka.com.cn"
EP_TRADE = f"{BASE}/cgiwt/delegate/tradestock/"
EP_CANCEL = f"{BASE}/cgiwt/delegate/cancelDelegated/"
EP_QUERY = f"{BASE}/cgiwt/delegate/updateclass"
EP_QRYSTOCK = f"{BASE}/cgiwt/delegate/qrystock/"
PAGE_INDEX = f"{BASE}/cgiwt/index/index"

CMD_BUY = "cmd_wt_mairu"
CMD_SELL = "cmd_wt_maichu"

# 柜台返回这个码说明 cookie 没带上/已失效，或 gdzh 不属于当前账号
CODE_NO_ACCOUNT = -1011

DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36")


def market_of(code: str) -> str:
    """按代码判市场。

    6/5/9 开头→沪；0/1/2/3 开头六位→深；4/8→北；
    **五位数字→港股通**（00700/00981/03690），这是和 A股六位代码最可靠的区分。
    """
    c = code.strip()
    if len(c) == 5 and c.isdigit():
        return "HK"
    if c[:1] in ("5", "6", "9"):
        return "SH"
    if c[:1] in ("0", "1", "2", "3"):
        return "SZ"
    if c[:1] in ("4", "8"):
        return "BJ"
    return "SH"


# 柜台的市场/品种代码见 _fallback_mkcode() 与 gddm 配对逻辑。
# 早期以为 mkcode 按品种（股票=1/基金=2），实测是 gddm 下拉框 value：
#   '1'=深A  '2'=沪A  '8'=沪HK  '9'=深HK  ':'=北京
# qrystock 返回的 mkcode 就是这个 value；qrystock 不可用时按代码前缀兜底。


# 柜台行情查询被限流/禁用时的错误码。
# 注意 -99 是**突发限流**（实测 ~5 连查后触发），不是按股票永久禁用，
# 所以缓存 TTL 必须短，否则会把它当永久禁用而污染判断。
CODE_NO_QUOTE_SERVICE = -99
QUOTE_DISABLED_TTL_S = 60.0


class ThsClient:
    """模拟盘交易客户端。线程安全（串行化请求 + 最小间隔限流）。"""

    def __init__(self,
                 cookies: dict[str, str] | None = None,
                 gdzh: str = "",
                 gdzh_map: dict[str, str] | None = None,
                 gddm_map: dict[str, str] | None = None,
                 min_interval: float = 1.5,
                 timeout: float = 15.0,
                 user_agent: str = DEFAULT_UA,
                 dry_run: bool = False,
                 price_source=None,
                 ) -> None:
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": user_agent,
            "Origin": BASE,
            "Referer": PAGE_INDEX,
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "*/*",
        })
        if cookies:
            self.s.cookies.update(cookies)
        # gdzh = 股东账号串。模拟盘沪/深/港股通是不同的号。
        self.gdzh = gdzh
        self.gdzh_map: dict[str, str] = dict(gdzh_map or {})
        # gddm 下拉框 value→股东代码串。柜台要 (mkcode=value, gdzh=串) 配对，
        # 单发 gdzh 串会报「此股东帐户不存在」。见 README「gddm 配对」。
        self.gddm_map: dict[str, str] = dict(gddm_map or {})
        self.min_interval = min_interval
        self.timeout = timeout
        self.dry_run = dry_run
        # 柜台行情被限流(-99)时的价格来源，签名 (code) -> float。
        # W2 的 data 层（akshare/efinance 实时行情）会注入进来。
        self.price_source = price_source
        self._lock = threading.Lock()
        self._last_call = 0.0
        # code -> monotonic 截止时刻。-99 是突发限流，短 TTL 内跳过重试。
        self._quote_disabled_until: dict[str, float] = {}

    # ---------------------------------------------------------------- 构造

    @classmethod
    def from_cookie_file(cls, path: str | Path, **kw) -> "ThsClient":
        p = Path(path)
        data = json.loads(p.read_text(encoding="utf-8"))
        cookies = data.get("cookies") or data
        gdzh = data.get("gdzh", "")
        gdzh_map = data.get("gdzh_map") or {}
        gddm_map = data.get("gddm_map") or {}
        logger.info("loaded {} cookies from {}", len(cookies), p)
        return cls(cookies=cookies, gdzh=gdzh, gdzh_map=gdzh_map, gddm_map=gddm_map, **kw)

    def export_cookies(self) -> dict[str, str]:
        return {c.name: c.value for c in self.s.cookies}

    # ---------------------------------------------------------------- 底层

    def _post(self, url: str, data: dict, *, what: str) -> dict:
        with self._lock:
            wait = self.min_interval - (time.monotonic() - self._last_call)
            if wait > 0:
                time.sleep(wait)
            try:
                r = self.s.post(url, data=data, timeout=self.timeout)
            finally:
                self._last_call = time.monotonic()

        if r.status_code != 200:
            raise SessionExpired(f"{what} HTTP {r.status_code}")
        body = r.text.strip()
        # WAF 拦截时会回 HTML 而不是 JSON
        if not body.startswith("{"):
            raise SessionExpired(f"{what} 返回非 JSON（可能被 WAF 拦截或 cookie 失效）：{body[:120]}")
        try:
            j = r.json()
        except ValueError as e:
            raise SessionExpired(f"{what} JSON 解析失败：{e}") from e

        code = int(j.get("errorcode", 0))
        if code == CODE_NO_ACCOUNT:
            raise SessionExpired(f"{what} 柜台返回 {CODE_NO_ACCOUNT} 资金账号不存在 —— cookie 已失效")
        return j

    @staticmethod
    def _receipt(j: dict, what: str) -> Receipt:
        code = int(j.get("errorcode", 0))
        msg = str(j.get("errormsg", "")).strip()
        ok = code == 0
        m = re.search(r"合同号[为是]?\s*[:：]\s*(\d+)", msg)
        if not ok:
            logger.warning("{} 失败: {} {}", what, code, msg)
        return Receipt(ok=ok, code=code, msg=msg, contract_no=m.group(1) if m else "", raw=j)

    def _section(self, j: dict, key: str, what: str) -> dict:
        """取 updateclass 的嵌套分段，并把嵌套层的 -1011 翻译成 SessionExpired。

        这是个容易漏的坑：updateclass 的**顶层 errorcode 恒为 0**，真正的错误码
        藏在 result.qryzijin / result.qryChicang 里。只看顶层的话，cookie 失效时
        不会触发重新登录，而是会在 ["result"]["data"] 上炸成 KeyError/TypeError。
        实测（2026-10-10 匿名请求）：
            {"errorcode":0,"errormsg":"成功",
             "result":{"qryzijin":{"errorcode":-1011,"errormsg":"资金账号不存在。","result":null}}}
        """
        sec = (j.get("result") or {}).get(key) or {}
        code = int(sec.get("errorcode", 0) or 0)
        if code == CODE_NO_ACCOUNT:
            raise SessionExpired(f"{what} 柜台返回 {CODE_NO_ACCOUNT} 资金账号不存在 —— cookie 已失效")
        if code not in (0,):
            raise ProtocolError(f"{what} 分段 {key} 返回 {code}: {sec.get('errormsg')}")
        res = sec.get("result")
        if not isinstance(res, dict):
            # 这不是会话失效——重登不会让字段名变回来。停下来报警。
            raise ProtocolError(f"{what} 分段 {key} 缺少 result，接口形状可能已变：{str(j)[:200]}")
        return res

    # ---------------------------------------------------------------- 查询

    def fund(self) -> Fund:
        j = self._post(EP_QUERY, {"type": CMD_BUY, "updateClass": "qryzijin|"}, what="查资金")
        return Fund.parse(self._section(j, "qryzijin", "查资金").get("data") or {})

    def positions(self) -> list[Position]:
        j = self._post(EP_QUERY, {"type": CMD_BUY, "updateClass": "qryzijin|qryChicang|"}, what="查持仓")
        rows = self._section(j, "qryChicang", "查持仓").get("list") or []
        out = [Position.parse(d) for d in rows]
        self._learn_gdzh(out)
        return out

    def orders(self) -> list[Order]:
        j = self._post(EP_QUERY, {"type": "cmd_qu_chedan", "updateClass": "qryzijin|qryChedan|"}, what="查委托")
        rows = self._section(j, "qryChedan", "查委托").get("list") or []
        return [Order.parse(d) for d in rows]

    def trades_today(self) -> list[dict]:
        """当日成交查询（qryChengjiao 分段，2026-10-14 实测存在且 errorcode=0）。

        模拟盘柜台的 qryChedan **只含活动委托**——已成/已撤盘中即从列表消失，
        所以对账必须 委托+成交 两个来源合看。收盘清算后成交列表也会清空，
        盘外调用返回空是正常现象，别当异常。返回原始行（d_21xx 字段），
        字段语义待盘中带数据核实，目前只按 代码=d_2102 / 方向=d_2109 取用。
        """
        j = self._post(EP_QUERY, {"type": "cmd_qu_chengjiao",
                                  "updateClass": "qryzijin|qryChengjiao|"}, what="查成交")
        return self._section(j, "qryChengjiao", "查成交").get("list") or []

    def quote(self, code: str, *, side: str = "buy", retries: int = 1) -> Quote:
        """查现价/可买量/mkcode/五档。

        -99「暂时不提供[柜台查询证券行情(B)]功能的服务」有两种成因，必须区分：
          1. **限流**：请求太密时柜台临时拒服务。先退避重试一次。
          2. **按股票禁用**：实测 600519/000001 一次成功，300750/601988 重试仍 -99。
             即柜台行情只对部分标的开放。这类记入短 TTL 缓存，后续直接跳过重试。

        无论哪种，**-99 响应里的 mkcode 都不可信**（实测恒为 1，与真实市场无关），
        所以 ok=False 时把 mkcode 清空，让 _trade 走市场映射兜底；价格由调用方
        通过 price_source（W2 的 data 层）提供。
        """
        cmd = CMD_BUY if side == "buy" else CMD_SELL
        known_bad = self._quote_disabled_until.get(code, 0.0) > time.monotonic()
        attempts = 0 if known_bad else retries
        last: dict = {}
        for attempt in range(attempts + 1):
            j = self._post(EP_QRYSTOCK, {"type": cmd, "stockcode": code}, what=f"查行情 {code}")
            code_ = int(j.get("errorcode", 0))
            if code_ != CODE_NO_QUOTE_SERVICE:
                d = ((j.get("result") or {}).get("data")) or {}
                if not d:
                    raise ProtocolError(f"qrystock {code} 无 data：{str(j)[:200]}")
                if code_ != 0:
                    raise ProtocolError(f"qrystock {code} 返回 {code_}: {j.get('errormsg')}")
                self._quote_disabled_until.pop(code, None)
                return Quote.parse(code, d, ok=True)
            last = j
            if attempt < attempts:
                wait = 1.5 * (attempt + 1)
                logger.debug("qrystock {} 遇 -99（疑似限流），{:.1f}s 后重试 {}/{}",
                             code, wait, attempt + 1, attempts)
                time.sleep(wait)

        self._quote_disabled_until[code] = time.monotonic() + QUOTE_DISABLED_TTL_S
        logger.debug("qrystock {} 记入柜台行情禁用缓存 {}s", code, QUOTE_DISABLED_TTL_S)
        return Quote(code=code, price=0.0, can_buy=0, mkcode="", ok=False)

    def snapshot(self) -> dict:
        """一次性拉全套，供风控与复盘使用。

        equity 用柜台的总资产(zzc)：包含冻结资金与持仓市值。
        只加 available+market_value 会在有大挂单时把回撤误判成腰斩。
        """
        f = self.fund()
        pos = self.positions()
        mv = sum(p.market_value for p in pos)
        return {
            "ts": time.time(),
            "fund": f,
            "positions": pos,
            "orders": self.orders(),
            "market_value": mv,
            "frozen": f.frozen,
            "equity": f.total_assets or (f.available + mv),
        }

    # ---------------------------------------------------------------- 股东账号

    def _learn_gdzh(self, positions: Iterable[Position]) -> None:
        """从持仓反推各市场的股东账号。空仓时学不到，需要 config 里显式给。"""
        for p in positions:
            if p.gdzh:
                mk = market_of(p.code)
                if self.gdzh_map.get(mk) != p.gdzh:
                    self.gdzh_map[mk] = p.gdzh
                    logger.info("learned gdzh {} -> {}", mk, p.gdzh)
                if not self.gdzh:
                    self.gdzh = p.gdzh

    def resolve_gdzh(self, code: str) -> str:
        mk = market_of(code)
        if mk == "HK":
            # 港股通有沪/深两个通道账号，重叠标的两边都能报；先沪后深。
            # 注意：港股通个股的下单路径尚未用真实委托验证过，
            # universe 里默认关闭，见 strategy/universe.py 的 enable_hk_stocks。
            gdzh = self.gdzh_map.get("HK_SH") or self.gdzh_map.get("HK_SZ") or self.gdzh
        else:
            gdzh = self.gdzh_map.get(mk) or self.gdzh
        if not gdzh:
            raise RuntimeError(
                f"缺少 {mk} 市场股东账号(gdzh)。空仓时无法自动发现，"
                f"请在 config 里显式填写，或先手工买 100 股再让系统学习。"
            )
        return gdzh

    # ---------------------------------------------------------------- 交易

    def buy(self, code: str, amount: int, price: float | None = None,
            *, mkcode: str = "", gdzh: str = "") -> Receipt:
        """买入。price=None 时按现价（对手价）。amount 自动向下取整到 100 股。

        mkcode/gdzh 覆盖参数只给验证脚本用；正常路径由柜台/映射自动配对。
        """
        return self._trade(CMD_BUY, code, amount, price, "买入", mkcode, gdzh)

    def sell(self, code: str, amount: int, price: float | None = None,
             *, mkcode: str = "", gdzh: str = "") -> Receipt:
        """卖出。amount 超过可用余额时由调用方负责截断（这里不改，避免掩盖风控错误）。

        price=None 时做成可成交限价（买一价减两个 tick，见 _marketable_sell_px）；
        策略路径一律传 None——卖出必须优先保证成交。显式 price 只留给验证脚本。
        """
        return self._trade(CMD_SELL, code, amount, price, "卖出", mkcode, gdzh)

    def _fallback_mkcode(self, code: str) -> str:
        """qrystock 不可用时按代码前缀猜 gddm value。

        实测（2026-10-10 安全限价单验证）：沪A/沪ETF=2、深A/深ETF=1、港股通=9(深HK)。
        """
        return {"SH": "2", "SZ": "1", "BJ": ":", "HK": "9"}.get(market_of(code), "")

    #: A股/ETF 最小报价变动
    TICK = 0.001

    @classmethod
    def _marketable_sell_px(cls, q: Quote, px: float) -> float:
        """市价卖单的可成交限价：买一价减两个 tick；无盘口时按参考价打折。

        教训（2026-10-13）：511010 的调仓卖单按行情快照的最新价 140.839 挂出，
        弱市里价格下行，限价始终高于买盘，挂了 35 分钟没成交，被盘中兜底当废单
        撤掉；而买单腿（缩到 500 股）却成交了——只买不卖，仓位卡死在九成债券。
        卖出是风控动作，成交确定性优先于几个 bp 的价格改善：限价打在买一价下方
        两个 tick，按撮合规则仍以买一价（或更优）成交，两个 tick 只是深度保险。
        """
        if q.ok and q.bid_prices:
            bid1 = float(q.bid_prices[0] or 0.0)
            if bid1 > 0:
                return round(max(bid1 - 2 * cls.TICK, bid1 * 0.99), 3)
        # 无盘口（柜台行情禁用/跌停无买盘）：参考价下浮 0.3%，宁可让价也要出去
        return round(px * 0.997, 3) if px > 0 else px

    def _trade(self, cmd: str, code: str, amount: int, price: float | None, label: str,
               mkcode_ov: str = "", gdzh_ov: str = "") -> Receipt:
        lots = (int(amount) // 100) * 100
        if lots <= 0:
            return Receipt(ok=False, code=-1, msg=f"{label} {code} 数量 {amount} 不足一手", raw={})
        q = self.quote(code, side="buy" if cmd == CMD_BUY else "sell")

        px = float(price) if price else 0.0
        if not px:
            if q.ok and q.price > 0:
                px = q.price
            elif self.price_source is not None:
                px = float(self.price_source(code))
            else:
                return Receipt(
                    ok=False, code=-2,
                    msg=(f"{label} {code} 需要价格：柜台行情不可用且未配置行情数据源。"
                         f"请显式传 price，或给 ThsClient 注入 price_source"),
                    raw={})
        if px <= 0:
            return Receipt(ok=False, code=-3, msg=f"{label} {code} 价格非法 {px}", raw={})

        # 市价卖单必须做成"可成交限价"：挂最新价在弱市会一直不成交（见 _marketable_sell_px）
        if cmd == CMD_SELL and not price:
            px = self._marketable_sell_px(q, px)

        # (mkcode, gdzh) 必须是 gddm 下拉框里配对的一对。
        mkcode = mkcode_ov or (q.mkcode if q.ok else self._fallback_mkcode(code))
        if not mkcode:
            return Receipt(ok=False, code=-4,
                           msg=f"{label} {code} 无法确定 mkcode（港股通需柜台行情或显式覆盖）", raw={})
        gdzh = gdzh_ov or self.gddm_map.get(mkcode) or self.gdzh_map.get(market_of(code)) or self.gdzh
        if not gdzh:
            return Receipt(ok=False, code=-5,
                           msg=f"{label} {code} 缺少 mkcode={mkcode} 对应的股东账号", raw={})

        if cmd == CMD_SELL and not price and q.ok and lots > q.can_buy > 0:
            lots = (q.can_buy // 100) * 100

        if self.dry_run:
            logger.info("[dry-run] {} {} {} 股 @ {}", label, code, lots, px)
            return Receipt(ok=True, code=0, msg="dry-run", raw={})

        logger.info("{} {} {} 股 @ {} (mkcode={} gdzh={} quote_ok={})",
                    label, code, lots, px, mkcode, gdzh, q.ok)
        j = self._post(EP_TRADE, {
            "type": cmd,
            "mkcode": mkcode,
            "gdzh": gdzh,
            "stockcode": code,
            "price": f"{px:.3f}",
            "amount": str(lots),
        }, what=f"{label} {code}")
        return self._receipt(j, f"{label} {code}")

    def cancel(self, order: Order) -> Receipt:
        if not order.contract_no:
            return Receipt(ok=False, code=-1, msg="委托缺少合同号，无法撤单", raw={})
        j = self._post(EP_CANCEL, {"htbh": order.contract_no, "wtrq": order.date},
                       what=f"撤单 {order.code}")
        return self._receipt(j, f"撤单 {order.code}")

    def cancel_all(self) -> list[Receipt]:
        out = []
        for o in self.orders():
            if o.cancellable:
                out.append(self.cancel(o))
        return out

    # ---------------------------------------------------------------- 会话自检

    def alive(self) -> bool:
        """会话是否有效。调度器每轮开盘前调一次，False 就触发重新登录。"""
        try:
            self.fund()
            return True
        except SessionExpired as e:
            logger.warning("会话失效: {}", e)
            return False
        except Exception as e:
            logger.error("会话自检异常: {!r}", e)
            return False
