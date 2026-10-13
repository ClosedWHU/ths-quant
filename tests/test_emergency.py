"""盘中兜底处置测试。纯函数，全部离线。"""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.risk.emergency import compute_emergency, forced_total_pct
from thsquant.strategy.universe import Instrument
from thsquant.trade.models import Order, Position

RISK = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" / "risk.yaml").read_text(encoding="utf-8"))


def pos(code, balance=1000, available=1000, cost=10.0, pnl_ratio=0.0):
    return Position(code=code, name=code, gdzh="G", mkcode="1", balance=balance,
                    available=available, market_value=balance * cost, cost_price=cost,
                    pnl=balance * cost * pnl_ratio, pnl_ratio=pnl_ratio)


def order(contract_no, date, time, code="600519", status="已报"):
    return Order(contract_no=contract_no, date=date, time=time, code=code, name=code,
                 side="买入", price=10.0, amount=100, status=status)


# A 股 T+1（股票型）；T+0（跨境/港股 ETF）
U = {"600519": Instrument("600519", "茅台", "broad", t_plus=1),
     "513130": Instrument("513130", "恒生科技", "cross", t_plus=0)}


def em(**kw):
    kw.setdefault("risk", RISK)
    kw.setdefault("universe", U)
    kw.setdefault("equity", 1_000_000)
    kw.setdefault("drawdown", 0.0)
    return compute_emergency(**kw)


# ------------------------------------------------------------------ 止损

def test_stop_loss_sells_available():
    e = em(positions=[pos("600519", balance=1000, available=1000, cost=10.0)],
           prices={"600519": 9.3})  # -7%
    assert len(e.sells) == 1
    s = e.sells[0]
    assert s.code == "600519" and s.side == "sell" and s.shares == 1000
    assert any("止损" in r for r in e.reasons)


def test_stop_loss_respects_t_plus_1():
    e = em(positions=[pos("600519", balance=1000, available=300, cost=10.0)],
           prices={"600519": 9.0})
    assert e.sells[0].shares == 300, "T+1 当日买入部分不可卖"


def test_stop_loss_t0_can_sell_full():
    e = em(positions=[pos("513130", balance=1000, available=0, cost=1.0)],
           prices={"513130": 0.9})
    assert e.sells[0].shares == 1000, "T+0 品种可卖全部"


def test_no_stop_loss_when_price_ok():
    e = em(positions=[pos("600519", cost=10.0)], prices={"600519": 10.2})
    assert e.empty


def test_stop_loss_lot_rounding():
    e = em(positions=[pos("600519", balance=250, available=250, cost=10.0)],
           prices={"600519": 9.0})
    assert e.sells[0].shares == 200, "向下取整到 100 股"


# ------------------------------------------------------------------ 熔断

def test_forced_total_pct_ladder():
    assert forced_total_pct(RISK, 0.0) == 1.0
    assert forced_total_pct(RISK, -0.05) == 0.60
    assert forced_total_pct(RISK, -0.08) == 0.30
    assert forced_total_pct(RISK, -0.12) == 0.0
    assert forced_total_pct(RISK, -0.30) == 0.0


def test_breaker_sells_down_to_target():
    # 持仓市值 10000，权益 20000，回撤 -8% → 仓位压到 30% = 6000，需卖 4000 = 400 股
    e = em(positions=[pos("600519", balance=1000, available=1000, cost=10.0)],
           prices={"600519": 10.0}, equity=20_000, drawdown=-0.08)
    assert e.sells and e.sells[0].shares == 400
    assert any("熔断" in r for r in e.reasons)


def test_breaker_clear_all_at_deep_drawdown():
    e = em(positions=[pos("600519", balance=1000, available=1000, cost=10.0)],
           prices={"600519": 10.0}, equity=20_000, drawdown=-0.13)
    assert e.sells[0].shares == 1000, "清仓档卖全部"


def test_breaker_skips_already_stopped():
    # 已止损的持仓不再被熔断重复卖
    e = em(positions=[pos("600519", balance=1000, available=1000, cost=10.0)],
           prices={"600519": 9.0}, equity=20_000, drawdown=-0.08)
    assert len(e.sells) == 1, "止损已触发，熔断不应重复卖同一只"


# ------------------------------------------------------------------ 废单

def test_stale_order_cancelled():
    now = datetime(2026, 10, 10, 11, 0, 0)
    e = em(orders=[order("1", "20261010", "09:00:00")], now=now, positions=[], prices={})
    assert len(e.cancels) == 1 and e.cancels[0].contract_no == "1"


def test_fresh_order_kept():
    now = datetime(2026, 10, 10, 11, 0, 0)
    e = em(orders=[order("1", "20261010", "10:50:00")], now=now, positions=[], prices={})
    assert not e.cancels


def test_filled_order_not_cancelled():
    now = datetime(2026, 10, 10, 11, 0, 0)
    e = em(orders=[order("1", "20261010", "09:00:00", status="已成")], now=now, positions=[], prices={})
    assert not e.cancels, "已成/已撤的委托不该再撤"


def test_empty_when_no_positions_or_orders():
    assert em(positions=[], prices={}, orders=[]).empty


def test_sells_only_never_buys():
    e = em(positions=[pos("600519", cost=10.0)], prices={"600519": 9.0})
    assert all(o.side == "sell" for o in e.sells), "兜底轮询只能卖不能买"


# ------------------------------------------------------------------ 卖单重报

def sell_order(contract_no, date, time, code="600519", status="已报", amount=100):
    return Order(contract_no=contract_no, date=date, time=time, code=code, name=code,
                 side="卖出", price=10.0, amount=amount, status=status)


def test_pending_sell_repriced_after_10min():
    """卖单挂 10 分钟没成交 → 撤了按对手价重报，而不是干等废单清理。"""
    now = datetime(2026, 10, 10, 9, 46, 0)
    e = em(orders=[sell_order("1", "20261010", "09:35:00")], now=now, positions=[], prices={})
    assert [o.contract_no for o in e.reprices] == ["1"]
    assert not e.cancels
    assert not e.empty


def test_fresh_sell_not_repriced():
    now = datetime(2026, 10, 10, 9, 40, 0)
    e = em(orders=[sell_order("1", "20261010", "09:35:00")], now=now, positions=[], prices={})
    assert not e.reprices and not e.cancels


def test_buy_orders_never_repriced():
    now = datetime(2026, 10, 10, 9, 46, 0)
    e = em(orders=[order("1", "20261010", "09:35:00")], now=now, positions=[], prices={})
    assert not e.reprices, "买单不追价，超时走废单清理"


def test_reprice_exhausted_falls_back_to_stale_cancel():
    now = datetime(2026, 10, 10, 11, 0, 0)          # 挂 2h，早已过废单线
    e = em(orders=[sell_order("1", "20261010", "09:00:00")], now=now, positions=[], prices={},
           reprice_counts={"20261010|600519": 2})
    assert not e.reprices, "当日重报额度用完不再重报"
    assert [x.contract_no for x in e.cancels] == ["1"], "改走废单清理，释放冻结"


def test_partial_fill_sell_not_repriced():
    """部成的单不能按全量重报——柜台查不到已成数量，会超卖。"""
    now = datetime(2026, 10, 10, 9, 46, 0)
    e = em(orders=[sell_order("1", "20261010", "09:35:00", status="部成")],
           now=now, positions=[], prices={})
    assert not e.reprices


def test_partial_fill_sell_still_stale_cancelled():
    now = datetime(2026, 10, 10, 11, 0, 0)
    e = em(orders=[sell_order("1", "20261010", "09:00:00", status="部成")],
           now=now, positions=[], prices={})
    assert [x.contract_no for x in e.cancels] == ["1"], "部成可撤剩余部分"


def test_reprice_counts_are_per_day_and_code():
    now = datetime(2026, 10, 10, 9, 46, 0)
    e = em(orders=[sell_order("1", "20261010", "09:35:00"),
                   sell_order("2", "20261010", "09:35:00", code="511010")],
           now=now, positions=[], prices={},
           reprice_counts={"20261010|511010": 1})
    assert [o.contract_no for o in e.reprices] == ["1", "2"], "未达上限(2次)都还可重报"
