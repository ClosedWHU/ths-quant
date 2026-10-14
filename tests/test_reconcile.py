"""下单对账闭环测试：成交确认 / unknown 显式化 / 当日对账 / 掉线自愈防双发。"""

from __future__ import annotations

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from thsquant.trade.models import Order, Receipt, SessionExpired
from thsquant.trade.reconcile import (UNKNOWN, classify, confirm_orders,
                                      has_live_order, is_terminal_status,
                                      reconcile_day)

spec = importlib.util.spec_from_file_location("ths_run", ROOT / "scripts" / "run.py")
run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run)

TODAY = "20261014"


def _ord(cno="C1", code="511010", side="卖出", status="已成",
         date=TODAY, time="09:35:20"):
    return Order(contract_no=cno, date=date, time=time, code=code, name="",
                 side=side, price=140.8, amount=3300, status=status)


# ------------------------------------------------------------------ 状态归类

def test_classify():
    assert classify("已成") == "filled"
    assert classify("已撤") == "cancelled"
    assert classify("部成后已撤") == "cancelled"
    assert classify("废单") == "rejected"
    assert classify("已报") == "pending"
    assert classify("部成") == "pending", "部成且剩余活着=未终态"
    assert classify(UNKNOWN) == "unknown"


def test_is_terminal_status():
    assert is_terminal_status("已成") and is_terminal_status("部成后已撤")
    assert not is_terminal_status("已报") and not is_terminal_status("部成")


# ------------------------------------------------------------------ 成交确认

class _SeqClient:
    """orders() 按调用次数返回预置序列（耗尽后停在最后一个）。"""

    def __init__(self, seq):
        self.seq = list(seq)
        self.n = 0

    def orders(self):
        i = min(self.n, len(self.seq) - 1)
        self.n += 1
        return self.seq[i]


def test_confirm_orders_waits_for_terminal():
    c = _SeqClient([[], [_ord(status="已成")]])
    st = confirm_orders(c, {"C1": "sell 511010"}, timeout=5, interval=0, sleep=lambda s: None)
    assert st == {"C1": "已成"}
    assert classify(st["C1"]) == "filled"


def test_confirm_orders_unknown_when_never_found():
    """柜台始终查不到合同号 → unknown，绝不默认为成功或失败。"""
    c = _SeqClient([[]])
    st = confirm_orders(c, {"C1": "sell"}, timeout=0.05, interval=0.01, sleep=lambda s: None)
    assert st == {"C1": UNKNOWN}


def test_confirm_orders_timeout_keeps_raw_status():
    c = _SeqClient([[_ord(status="已报")]])
    st = confirm_orders(c, {"C1": "sell"}, timeout=0.05, interval=0.01, sleep=lambda s: None)
    assert st == {"C1": "已报"}
    assert classify(st["C1"]) == "pending"


# ------------------------------------------------------------------ 当日对账

def test_reconcile_all_matched():
    trades = [{"date": "2026-10-14", "side": "sell", "code": "511010", "result": "live"},
              {"date": "2026-10-14", "side": "buy", "code": "511880", "result": "live"}]
    orders = [_ord(code="511010", side="卖出"), _ord(cno="C2", code="511880", side="买入")]
    assert reconcile_day(trades, orders, "2026-10-14") == []


def test_reconcile_ignores_dry_run_and_other_days():
    trades = [{"date": "2026-10-14", "side": "sell", "code": "511010", "result": "dry-run"},
              {"date": "2026-10-13", "side": "sell", "code": "511010", "result": "live"}]
    assert reconcile_day(trades, [], "2026-10-14") == []


def test_reconcile_flags_ledger_only():
    trades = [{"date": "2026-10-14", "side": "sell", "code": "511010", "result": "live"}]
    issues = reconcile_day(trades, [], "2026-10-14")
    assert len(issues) == 1 and "仅 0 笔" in issues[0]


def test_reconcile_flags_counter_only():
    issues = reconcile_day([], [_ord()], "2026-10-14")
    assert len(issues) == 1 and "台账仅 0 笔" in issues[0]


def test_reconcile_counts_live_watch():
    """watch 的重报/止损卖出记 live-watch，对账时算台账侧。"""
    trades = [{"date": "2026-10-14", "side": "sell", "code": "511010", "result": "live-watch"}]
    assert reconcile_day(trades, [_ord()], "2026-10-14") == []


def test_reconcile_counts_fills():
    """柜台委托列表只含活动单——已成的要靠成交查询补计数。"""
    trades = [{"date": "2026-10-14", "side": "sell", "code": "511010", "result": "live"}]
    fills = [{"d_2102": "511010", "d_2109": "卖出"}]
    assert reconcile_day(trades, [], "2026-10-14", fills=fills) == []


def test_reconcile_fills_unknown_side_matches_any():
    trades = [{"date": "2026-10-14", "side": "sell", "code": "511010", "result": "live"}]
    fills = [{"d_2102": "511010"}]          # 方向字段缺失 → 按任意方向计
    assert reconcile_day(trades, [], "2026-10-14", fills=fills) == []


def test_reconcile_suppress_ledger_only_off_session():
    """收盘清算后柜台列表清空，'台账有柜台无'必须抑制，否则天天误报。"""
    trades = [{"date": "2026-10-14", "side": "sell", "code": "511010", "result": "live"}]
    assert reconcile_day(trades, [], "2026-10-14", suppress_ledger_only=True) == []
    assert len(reconcile_day(trades, [], "2026-10-14")) == 1


# ------------------------------------------------------------------ 查重防双发

def test_has_live_order_recent_only():
    now = datetime(2026, 10, 14, 9, 36, 0)
    recent = _ord(status="已报", time="09:35:20")
    old = _ord(cno="C9", status="已报", time="09:00:00")
    assert has_live_order([recent], "511010", "sell", now=now) is recent
    assert has_live_order([old], "511010", "sell", now=now) is None, "旧单不误吞"
    assert has_live_order([_ord(status="已撤", time="09:35:20")], "511010", "sell", now=now) is None
    assert has_live_order([recent], "511010", "buy", now=now) is None


# ------------------------------------------------------------------ 掉线自愈

class _DeadClient:
    def buy(self, *a, **k):
        raise SessionExpired("测试掉线")

    def sell(self, *a, **k):
        raise SessionExpired("测试掉线")


class _GoodClient:
    def __init__(self, orders=()):
        self._orders = list(orders)
        self.sent = []

    def orders(self):
        return self._orders

    def buy(self, code, shares, price=None):
        self.sent.append(("buy", code, shares))
        return Receipt(ok=True, code=0, msg="委托已提交。合同号为:999", contract_no="999")

    def sell(self, code, shares, price=None):
        self.sent.append(("sell", code, shares))
        return Receipt(ok=True, code=0, msg="委托已提交。合同号为:999", contract_no="999")


def _sm(client2, ok=True):
    return SimpleNamespace(ensure=lambda *, force=False: SimpleNamespace(
                               ok=ok, action="rebind", detail="" if ok else "滑块失败"),
                           client=lambda: client2)


def _intent(side="sell"):
    return SimpleNamespace(side=side, code="511010", shares=3300, price=140.8, reason="t")


def test_submit_rebinds_and_retries_once():
    good = _GoodClient()
    client, rc = run.submit_order(_sm(good), _DeadClient(), _intent())
    assert rc.ok and rc.contract_no == "999"
    assert good.sent == [("sell", "511010", 3300)]


def test_submit_dedup_guard_prevents_double_send():
    """重绑后柜台已有 3 分钟内的同向活跃委托 → 复用合同号，不再发单。"""
    now = datetime.now()
    live = _ord(cno="777", status="已报", date=now.strftime("%Y%m%d"),
                time=(now - timedelta(seconds=60)).strftime("%H:%M:%S"))
    good = _GoodClient(orders=[live])
    client, rc = run.submit_order(_sm(good), _DeadClient(), _intent())
    assert rc.ok and rc.contract_no == "777"
    assert good.sent == [], "绝不能重复提交"


def test_submit_rebind_failure_reports_clearly():
    client, rc = run.submit_order(_sm(_GoodClient(), ok=False), _DeadClient(), _intent())
    assert not rc.ok and rc.code == -99 and "重绑失败" in rc.msg
