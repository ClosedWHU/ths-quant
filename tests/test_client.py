"""交易客户端的协议测试。全部离线，用录制好的真实响应体做 mock。

响应体取自 2026-10-10 对 mncg.10jqka.com.cn/cgiwt 的匿名探测，是真实线上格式。
重点是那个嵌套错误码的坑：updateclass 顶层 errorcode 恒为 0，
真正的 -1011 藏在 result.qryzijin 里。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.trade.client import ThsClient, market_of
from thsquant.trade.models import Order, ProtocolError, SessionExpired

# --- 真实录制：未登录时的返回 ---
# updateclass 顶层 errorcode=0，-1011 藏在嵌套分段里
ANON_UPDATECLASS = {
    "errorcode": 0, "errormsg": "成功",
    "result": {"qryzijin": {"errorcode": -1011, "errormsg": "资金账号不存在。   ", "result": None}},
}
ANON_TRADE = {"errorcode": -1011, "errormsg": "资金账号不存在。   ", "result": None}
# qrystock 匿名返回：顶层 -1011，但仍泄露了 mkcode（600519 → 1 即沪市）
ANON_QRYSTOCK = {"errorcode": -1011, "errormsg": "资金账号不存在。   ",
                 "result": {"data": {"mkcode": 1}}}
WAF_HTML = "<html><body><script src='//s.thsi.cn/js/chameleon/chameleon.1.7.min.js'></script></body></html>"

# --- 真实录制：qrystock 正常返回 ---
OK_QUOTE = {"errorcode": 0, "errormsg": "成功", "result": {"data": {
    "st_price": "1580.50", "canbuy": "4", "mkcode": "1",
    "mrjw1": "1580.40", "mrsl1": "3", "mrjw2": "1580.30", "mrsl2": "7",
    "mrjw3": "1580.20", "mrsl3": "1", "mrjw4": "1580.10", "mrsl4": "5",
    "mrjw5": "1580.00", "mrsl5": "2",
    "mcjw1": "1580.60", "mcsl1": "4", "mcjw2": "1580.70", "mcsl2": "6",
    "mcjw3": "1580.80", "mcsl3": "8", "mcjw4": "1580.90", "mcsl4": "1",
    "mcjw5": "1581.00", "mcsl5": "9",
}}}
OK_TRADE = {"errorcode": 0, "errormsg": "委托已提交。合同号为:3549926014", "result": None}
OK_CANCEL = {"errorcode": 0, "errormsg": "成功"}


class _Resp:
    def __init__(self, payload, status=200, text=None):
        self._p = payload
        self.status_code = status
        self.text = text if text is not None else json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._p


# updateclass 的各分段。真实接口按请求里的 updateClass 字段回对应分段，
# 所以 mock 也必须照做——否则 snapshot() 这种连查三样的调用会拿到错的分段，
# 把一个测试 fixture 的疏漏误判成生产 bug。
SECTIONS = {
    "qryzijin": {"errorcode": 0, "errormsg": "成功", "result": {"data": {"kyje": "700000.00"}}},
    "qryChicang": {"errorcode": 0, "errormsg": "成功", "result": {"list": [
        {"d_2102": "600519", "d_2103": "贵州茅台", "d_2106": "A478135763",
         "d_2108": "1", "d_2117": "200", "d_2121": "200", "d_2122": "1580.50",
         "d_2147": "12340.00", "d_2164": "336100.00", "d_2167": "1", "d_3616": "0.0381"},
        # T+1：今天买的 1000 股，balance=1000 但 available=0
        {"d_2102": "000001", "d_2103": "平安银行", "d_2106": "0123456789",
         "d_2108": "2", "d_2117": "1000", "d_2121": "0", "d_2122": "11.20",
         "d_2147": "-150.00", "d_2164": "11200.00", "d_2167": "2", "d_3616": "-0.0132"},
    ]}},
    "qryChedan": {"errorcode": 0, "errormsg": "成功", "result": {"list": [
        {"d_2102": "600519", "d_2103": "贵州茅台", "d_2105": "已报", "d_2108": "1",
         "d_2109": "买入", "d_2126": "100", "d_2127": "1580.00",
         "d_2135": "3549926014", "d_2139": "20261010", "d_2140": "09:31:05"},
        {"d_2102": "000001", "d_2103": "平安银行", "d_2105": "已成", "d_2108": "2",
         "d_2109": "卖出", "d_2126": "500", "d_2127": "11.35",
         "d_2135": "3549926015", "d_2139": "20261010", "d_2140": "10:02:11"},
    ]}},
}


def _updateclass_resp(update_class: str, anon: bool) -> _Resp:
    if anon:
        return _Resp(ANON_UPDATECLASS)
    keys = [k for k in SECTIONS if k in update_class]
    return _Resp({"errorcode": 0, "errormsg": "成功",
                  "result": {k: SECTIONS[k] for k in keys}})


class _FakeCookies:
    def __init__(self):
        self._d = {}

    def update(self, d):
        self._d.update(d)


class _FakeSession:
    """按 URL + 表单内容路由到预置响应，并记录发出的请求。"""

    def __init__(self, *, anon_updateclass=False, updateclass_html=None,
                 quote=OK_QUOTE, trade=OK_TRADE, cancel=OK_CANCEL):
        self.calls: list[tuple[str, dict]] = []
        self.headers: dict = {}
        self.cookies = _FakeCookies()
        self.anon_updateclass = anon_updateclass
        self.updateclass_html = updateclass_html
        self.quote, self.trade, self.cancel = quote, trade, cancel

    def post(self, url, data=None, timeout=None):
        d = dict(data or {})
        self.calls.append((url, d))
        if "updateclass" in url:
            if self.updateclass_html is not None:
                return _Resp({}, text=self.updateclass_html)
            return _updateclass_resp(d.get("updateClass", ""), self.anon_updateclass)
        if "qrystock" in url:
            return _Resp(self.quote)
        if "tradestock" in url:
            return _Resp(self.trade)
        if "cancelDelegated" in url:
            return _Resp(self.cancel)
        raise AssertionError(f"未预置的 URL: {url}")

    def sent(self, frag: str) -> list[dict]:
        """某个端点收到的全部表单。"""
        return [d for u, d in self.calls if frag in u]


def _client(fake: dict | None = None, **client_kw) -> tuple[ThsClient, _FakeSession]:
    client_kw.setdefault("gdzh", "A478135763")
    c = ThsClient(cookies={"userid": "1", "ticket": "t", "user": "u"},
                  min_interval=0.0, **client_kw)
    f = _FakeSession(**(fake or {}))
    f.headers.update(c.s.headers)
    c.s = f  # type: ignore[assignment]
    return c, f


# ------------------------------------------------------------------ 会话失效

def test_nested_minus_1011_raises_session_expired():
    """核心回归：顶层 errorcode=0 但嵌套 -1011 时必须抛 SessionExpired。

    只看顶层的话，cookie 失效不会触发重登，而是在 ["result"]["data"] 上炸成
    KeyError/TypeError，调度器捕获不到，系统会带着死会话一直空转。
    """
    c, _ = _client({"anon_updateclass": True})
    with pytest.raises(SessionExpired):
        c.fund()


def test_top_level_minus_1011_raises_session_expired():
    c, _ = _client({"trade": ANON_TRADE})
    with pytest.raises(SessionExpired):
        c.buy("600519", 100)


def test_html_response_raises_session_expired():
    """被 WAF 拦截时会回 HTML。必须当成会话失效，不能当成 JSON 解析错误。"""
    c, _ = _client({"updateclass_html": WAF_HTML})
    with pytest.raises(SessionExpired):
        c.fund()


def test_alive_false_when_expired():
    c, _ = _client({"anon_updateclass": True})
    assert c.alive() is False


def test_alive_true_when_ok():
    c, _ = _client()
    assert c.alive() is True


def test_missing_section_is_protocol_error_not_session_expired():
    """分段缺失 ≠ 会话失效。

    接口改字段名时，重登一百次也不会让它变回来；把它误判成 SessionExpired
    会让调度器陷入无意义的重登循环，还可能招来风控。这类错误必须停下来报警。
    """
    c, _ = _client()
    c.s.post = lambda url, data=None, timeout=None: _Resp(  # type: ignore[method-assign]
        {"errorcode": 0, "errormsg": "成功", "result": {}})
    with pytest.raises(ProtocolError):
        c.fund()
    with pytest.raises(ProtocolError):
        c.positions()


# ------------------------------------------------------------------ 解析

def test_parse_positions():
    c, _ = _client()
    pos = c.positions()
    assert len(pos) == 2
    p = pos[0]
    assert (p.code, p.name) == ("600519", "贵州茅台")
    assert p.balance == 200 and p.available == 200
    assert p.market_value == pytest.approx(336100.00)
    assert p.cost_price == pytest.approx(1580.50)
    assert p.pnl == pytest.approx(12340.00)
    assert p.pnl_ratio == pytest.approx(0.0381)
    # T+1：第二只 balance=1000 但 available=0（今天买的不能卖）
    assert pos[1].balance == 1000 and pos[1].available == 0


def test_positions_teach_gdzh_per_market():
    """沪深是两个不同的股东账号，必须分市场记住。"""
    c, _ = _client()
    c.positions()
    assert c.gdzh_map == {"SH": "A478135763", "SZ": "0123456789"}
    assert c.resolve_gdzh("600519") == "A478135763"
    assert c.resolve_gdzh("000001") == "0123456789"
    assert c.resolve_gdzh("300750") == "0123456789"
    assert c.resolve_gdzh("688111") == "A478135763"


def test_unknown_gdzh_raises_helpfully():
    """空仓且未配置 gdzh 时，错误信息要能指导用户怎么办。"""
    c = ThsClient(cookies={"userid": "1"}, gdzh="")
    with pytest.raises(RuntimeError, match="gdzh"):
        c.resolve_gdzh("600519")


def test_parse_orders_and_cancellable():
    c, _ = _client()
    orders = c.orders()
    assert len(orders) == 2
    assert orders[0].contract_no == "3549926014"
    assert orders[0].cancellable is True      # 已报 → 可撤
    assert orders[1].cancellable is False     # 已成 → 不可撤


def test_parse_quote_five_levels():
    c, _ = _client()
    q = c.quote("600519")
    assert q.price == pytest.approx(1580.50)
    assert q.can_buy == 4
    assert q.mkcode == "1"
    assert q.bid_prices[0] == pytest.approx(1580.40)
    assert q.ask_volumes[-1] == 9
    assert len(q.bid_prices) == len(q.ask_prices) == 5


def test_fund_parse():
    c, _ = _client()
    assert c.fund().available == pytest.approx(700000.00)


def test_snapshot_aggregates():
    """snapshot 连查三样，依赖 mock 按 updateClass 正确分段。"""
    c, f = _client()
    snap = c.snapshot()
    assert snap["market_value"] == pytest.approx(336100.00 + 11200.00)
    assert len(snap["positions"]) == 2
    assert len(snap["orders"]) == 2
    assert snap["fund"].available == pytest.approx(700000.00)
    assert len(f.sent("updateclass")) == 3


# ------------------------------------------------------------------ 下单

def test_buy_rounds_down_to_lot():
    c, f = _client()
    r = c.buy("600519", 250)
    assert r.ok
    sent = f.sent("tradestock")[-1]
    assert sent["amount"] == "200", "必须向下取整到 100 股整数倍"
    assert sent["type"] == "cmd_wt_mairu"
    assert sent["stockcode"] == "600519"
    assert sent["gdzh"] == "A478135763"


def test_buy_rejects_sub_lot():
    c, f = _client()
    r = c.buy("600519", 50)
    assert not r.ok
    assert f.sent("tradestock") == [], "不足一手时不应发出任何请求"


def test_buy_uses_market_price_when_none():
    c, f = _client()
    c.buy("600519", 100)
    assert f.sent("tradestock")[-1]["price"] == "1580.500"


def test_buy_uses_explicit_price():
    c, f = _client()
    c.buy("600519", 100, price=1500.0)
    assert f.sent("tradestock")[-1]["price"] == "1500.000"


def test_buy_sends_quote_first():
    """下单前必须先查行情拿 mkcode，否则柜台不知道是哪个市场。"""
    c, f = _client()
    c.buy("600519", 100)
    assert len(f.sent("qrystock")) == 1
    assert f.sent("tradestock")[-1]["mkcode"] == "1"


def test_sell_uses_target_market_gdzh():
    c, f = _client()
    c.sell("000001", 500, price=11.35)
    sent = f.sent("tradestock")[-1]
    assert sent["gdzh"] == "A478135763", "未查持仓时用默认 gdzh"
    assert sent["type"] == "cmd_wt_maichu"

    c.positions()  # 学到 SZ 的 gdzh
    c.sell("000001", 500, price=11.35)
    assert f.sent("tradestock")[-1]["gdzh"] == "0123456789"


def test_sell_clamps_to_can_buy_at_market_price():
    """市价卖出时按柜台给的可卖量截断，避免废单。"""
    c, f = _client({"quote": {"errorcode": 0, "result": {"data": {
        "st_price": "11.30", "canbuy": "300", "mkcode": "2"}}}})
    c.sell("000001", 1000)
    assert f.sent("tradestock")[-1]["amount"] == "300"


def test_market_sell_crosses_the_bid():
    """市价卖单挂"买一价减两个 tick"的可成交限价。

    2026-10-13 教训：按最新价挂的调仓卖单在弱市 35 分钟不成交，被兜底撤单，
    结果只成交了买单腿。卖出是风控动作，成交确定性优先。
    """
    c, f = _client({"quote": {"errorcode": 0, "result": {"data": {
        "st_price": "140.850", "canbuy": "0", "mkcode": "2",
        "mrjw1": "140.838", "mrsl1": "10", "mcjw1": "140.851", "mcsl1": "5"}}}})
    r = c.sell("511010", 3300)
    assert r.ok
    assert f.sent("tradestock")[-1]["price"] == "140.836", "买一 140.838 - 2 tick"


def test_market_sell_without_book_falls_back_to_discount():
    """无盘口（买一价为 0）时按最新价下浮 0.3% 保底。"""
    c, f = _client({"quote": {"errorcode": 0, "result": {"data": {
        "st_price": "11.30", "canbuy": "0", "mkcode": "2"}}}})
    r = c.sell("000001", 500)
    assert r.ok
    assert f.sent("tradestock")[-1]["price"] == "11.266"


def test_explicit_sell_price_is_respected():
    """显式传价不对手价化——验证脚本/测试要能精确控价。"""
    c, f = _client()
    c.sell("600519", 100, price=1500.0)
    assert f.sent("tradestock")[-1]["price"] == "1500.000"


def test_dry_run_sends_nothing():
    c, f = _client(dry_run=True)
    r = c.buy("600519", 100)
    assert r.ok and r.msg == "dry-run"
    assert f.sent("tradestock") == [], "dry-run 不能真的下单"


def test_receipt_parses_contract_no():
    """回执必须解析出合同号——成交确认/撤单/防双发全靠它。"""
    c, f = _client()
    r = c.buy("600519", 100)
    assert r.ok and r.contract_no == "3549926014"


def test_cancel_posts_contract_and_date():
    c, f = _client()
    o = Order(contract_no="3549926014", date="20261010", time="09:31:05",
              code="600519", name="贵州茅台", side="买入", price=1580.0,
              amount=100, status="已报")
    assert c.cancel(o).ok
    assert f.sent("cancelDelegated")[-1] == {"htbh": "3549926014", "wtrq": "20261010"}


def test_cancel_without_contract_no_is_rejected_locally():
    c, f = _client()
    o = Order(contract_no="", date="", time="", code="600519", name="", side="买入",
              price=0.0, amount=0, status="")
    assert not c.cancel(o).ok
    assert f.sent("cancelDelegated") == []


def test_cancel_all_skips_filled():
    c, f = _client()
    receipts = c.cancel_all()
    assert len(receipts) == 1, "已成的委托不该撤"
    assert len(f.sent("cancelDelegated")) == 1
    assert f.sent("cancelDelegated")[0]["htbh"] == "3549926014"


def test_failed_receipt_carries_counter_message():
    c, _ = _client({"trade": {"errorcode": -2015, "errormsg": "资金不足"}})
    r = c.buy("600519", 100)
    assert not r.ok
    assert r.code == -2015 and "资金不足" in r.msg
    assert bool(r) is False


# ------------------------------------------------------------------ 柜台行情被禁用

QUOTE_DISABLED = {"errorcode": -99,
                  "errormsg": "暂时不提供[柜台查询证券行情(B)]功能的服务，敬请谅解！   ",
                  "result": {"data": {"mkcode": 1}}}


def test_quote_minus_99_returns_partial_quote():
    """-99（限流或账号未开服务）不当作异常抛掉，返回 ok=False 的部分 Quote。

    注意 -99 响应里的 mkcode **不可信**（实测恒为 1，与真实市场无关），
    所以必须被清空，让下单走市场映射兜底。
    """
    c, _ = _client({"quote": QUOTE_DISABLED})
    q = c.quote("600519", retries=0)
    assert q.ok is False
    assert q.mkcode == "", "-99 的 mkcode 是无意义默认值，必须清空"
    assert q.price == 0.0


def test_quote_minus_99_retries_before_giving_up():
    """-99 先按限流退避重试；重试后成功就返回完整 Quote。"""
    c, f = _client()
    calls = {"n": 0}
    real_post = c.s.post

    def flaky(url, data=None, timeout=None):
        if "qrystock" in url:
            calls["n"] += 1
            if calls["n"] == 1:
                return _Resp(QUOTE_DISABLED)
        return real_post(url, data=data, timeout=timeout)

    c.s.post = flaky  # type: ignore[method-assign]
    q = c.quote("600519", retries=2)
    assert calls["n"] == 2, "第一次 -99 后应重试一次"
    assert q.ok is True and q.price == pytest.approx(1580.50)


def test_buy_without_price_fails_clearly_when_quote_disabled():
    """没价格又不能查行情时，要给出可操作的错误，而不是发一笔价格为 0 的废单。"""
    c, f = _client({"quote": QUOTE_DISABLED})
    _no_retry_quote(c)
    r = c.buy("600519", 100)
    assert not r.ok and r.code == -2
    assert "price" in r.msg or "价格" in r.msg or "行情" in r.msg
    assert f.sent("tradestock") == []


def _no_retry_quote(client: ThsClient):
    """测试里关掉 -99 退避重试，避免每条用例白等 4.5s。"""
    orig = client.quote

    def quote(code, *, side="buy", **kw):
        return orig(code, side=side, retries=0)

    client.quote = quote  # type: ignore[method-assign]
    return client


def test_buy_with_explicit_price_works_when_quote_disabled():
    """显式传价时，-99 不该挡住下单；mkcode 走 gddm 兜底（沪A=2）。"""
    c, f = _client({"quote": QUOTE_DISABLED})
    _no_retry_quote(c)
    r = c.buy("600519", 100, price=1580.0)
    assert r.ok
    sent = f.sent("tradestock")[-1]
    assert sent["price"] == "1580.000"
    assert sent["mkcode"] == "2"


def test_buy_uses_price_source_when_quote_disabled():
    c, f = _client({"quote": QUOTE_DISABLED}, price_source=lambda code: 12.34)
    _no_retry_quote(c)
    r = c.buy("000001", 200)
    assert r.ok
    assert f.sent("tradestock")[-1]["price"] == "12.340"


def test_mkcode_fallback_by_gddm_value():
    """行情拿不到时 mkcode 走 gddm value 兜底。实测：沪=2、深=1、港股通=9。"""
    c, f = _client({"quote": {"errorcode": -99, "errormsg": "x", "result": {"data": {}}}})
    _no_retry_quote(c)
    c.gdzh_map = {"SH": "A1", "SZ": "01", "HK_SH": "A1", "HK_SZ": "01"}
    c.gddm_map = {"1": "01", "2": "A1", "9": "01"}
    c.buy("600519", 100, price=10.0)
    assert f.sent("tradestock")[-1]["mkcode"] == "2", "沪A=2"
    c.buy("000001", 100, price=10.0)
    assert f.sent("tradestock")[-1]["mkcode"] == "1", "深A=1"
    c.buy("00700", 100, price=10.0)
    assert f.sent("tradestock")[-1]["mkcode"] == "9", "港股通=9(深HK)"
    c.buy("513130", 100, price=10.0)
    assert f.sent("tradestock")[-1]["mkcode"] == "2", "沪ETF=2"


def test_gdzh_paired_with_mkcode():
    """gdzh 必须取 gddm_map[mkcode]（同一 option 的股东代码串），不能单发。"""
    c, f = _client({"quote": QUOTE_DISABLED})
    _no_retry_quote(c)
    c.gddm_map = {"2": "SH_GDZH", "1": "SZ_GDZH", "9": "HK_GDZH"}
    c.buy("600519", 100, price=10.0)
    assert f.sent("tradestock")[-1]["gdzh"] == "SH_GDZH"
    c.buy("000001", 100, price=10.0)
    assert f.sent("tradestock")[-1]["gdzh"] == "SZ_GDZH"
    c.buy("00700", 100, price=10.0)
    assert f.sent("tradestock")[-1]["gdzh"] == "HK_GDZH"


def test_hk_code_routed_to_hk_gdzh():
    """五位代码识别为港股通，走 gddm 的 9(深HK)。"""
    c, f = _client({"quote": QUOTE_DISABLED})
    _no_retry_quote(c)
    c.gddm_map = {"9": "HKA546729970"}
    c.buy("00700", 100, price=400.0)
    assert f.sent("tradestock")[-1]["gdzh"] == "HKA546729970"
    assert f.sent("tradestock")[-1]["mkcode"] == "9"


# ------------------------------------------------------------------ 市场判定

@pytest.mark.parametrize("code,mk", [
    ("600519", "SH"), ("601988", "SH"), ("688111", "SH"), ("510300", "SH"),
    ("000001", "SZ"), ("300750", "SZ"), ("002594", "SZ"), ("159915", "SZ"),
    ("830799", "BJ"), ("430047", "BJ"),
])
def test_market_of(code, mk):
    assert market_of(code) == mk


# ------------------------------------------------------------------ 模型健壮性

def test_position_tolerates_garbage_fields():
    """柜台偶尔回空串、None 或带千分位的数字，不能因此崩掉整个快照。"""
    from thsquant.trade.models import Position
    p = Position.parse({"d_2102": "600519", "d_2103": None, "d_2117": "",
                        "d_2121": "abc", "d_2164": "1,234.50", "d_2122": None,
                        "d_2147": "", "d_3616": ""})
    assert p.balance == 0 and p.available == 0
    assert p.market_value == pytest.approx(1234.50), "带千分位逗号也要能解析"


def test_position_parse_competition_ambiguous_fields():
    from thsquant.trade.models import Position
    p = Position.parse({
        "d_2102": "511010", "d_2103": "国债ETF", "d_2117": "6700", "d_2121": "6700",
        "d_2122": "140.817", "d_2124": "140.818", "d_2125": "943480.600",
        "d_2147": "9.240", "d_2164": "6700", "d_3616": "0.001",
    })
    assert p.market_value == pytest.approx(943480.600)
    assert p.current_price == pytest.approx(140.818)
    assert p.pnl_ratio == pytest.approx(0.00001, abs=1e-9)


def test_position_falls_back_to_computed_market_value():
    from thsquant.trade.models import Position
    p = Position.parse({
        "d_2102": "511010", "d_2117": "6700", "d_2121": "6700",
        "d_2122": "140.817", "d_2124": "140.818", "d_2164": "6700",
    })
    assert p.market_value == pytest.approx(6700 * 140.818)


def test_order_cancellable_edge_cases():
    for status, expected in [("已报", True), ("已成", False), ("已撤", False),
                             ("废单", False), ("部成", True), ("", True)]:
        o = Order(contract_no="1", date="d", time="t", code="c", name="n",
                  side="买入", price=0.0, amount=0, status=status)
        assert o.cancellable is expected, f"状态 {status!r}"
    o = Order(contract_no="", date="d", time="t", code="c", name="n",
              side="买入", price=0.0, amount=0, status="已报")
    assert o.cancellable is False, "没有合同号就撤不了"
