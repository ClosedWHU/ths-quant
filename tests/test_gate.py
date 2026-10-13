"""风控闸测试。守的是"LLM/策略说了不算，代码说了才算"。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.risk.gate import RiskGate
from thsquant.strategy.universe import Instrument, build_universe, by_code
from thsquant.trade.models import Position

RISK = yaml.safe_load((Path(__file__).resolve().parents[1] / "config" / "risk.yaml").read_text(encoding="utf-8"))
U = by_code(build_universe(include_hk_stocks=True))


def pos(code, balance=1000, available=1000, cost=10.0, pnl_ratio=0.0):
    return Position(code=code, name=code, gdzh="G", mkcode="1", balance=balance,
                    available=available, market_value=balance * cost, cost_price=cost,
                    pnl=balance * cost * pnl_ratio, pnl_ratio=pnl_ratio)


def gate(**over):
    r = dict(RISK)
    r.update(over)
    return RiskGate(r, U)


def prices(**kw):
    base = {"A": 10.0, "B": 20.0, "510300": 4.0, "518880": 8.0, "00700": 400.0}
    base.update(kw)
    return base


# A/B 不在 universe 里当 ETF 用，直接造 Instrument 注入
def _u_with_ab():
    u = dict(U)
    u["A"] = Instrument("A", "甲", "sector", t_plus=1, is_stock=True)
    u["B"] = Instrument("B", "乙", "sector", t_plus=1, is_stock=True)
    return u


def test_stop_loss_sells_all_available():
    g = RiskGate(RISK, _u_with_ab())
    gr = g.evaluate(equity=1_000_000, cash=500_000,
                    positions=[pos("A", balance=1000, available=1000, cost=10.0, pnl_ratio=-0.06)],
                    prices=prices(A=9.4), target_weights={"A": 0.3}, drawdown=0.0)
    sells = [o for o in gr.orders if o.side == "sell" and o.code == "A"]
    assert sells and sells[0].shares == 1000
    assert not any(o.side == "buy" and o.code == "A" for o in gr.orders), "止损后不应再买回"


def test_t_plus_1_limits_sell():
    """A股 T+1：当日买入部分不可卖，卖单量 ≤ available。"""
    g = RiskGate(RISK, _u_with_ab())
    gr = g.evaluate(equity=1_000_000, cash=900_000,
                    positions=[pos("A", balance=1000, available=300, cost=10.0, pnl_ratio=-0.06)],
                    prices=prices(A=9.4), target_weights={}, drawdown=0.0)
    sells = [o for o in gr.orders if o.code == "A"]
    assert sells and sells[0].shares == 300


def test_t_plus_0_can_sell_full():
    """跨境/港股 T+0：可卖全部 balance。"""
    g = RiskGate(RISK, U)
    gr = g.evaluate(equity=1_000_000, cash=900_000,
                    positions=[pos("513130", balance=1000, available=0, cost=1.0, pnl_ratio=-0.06)],
                    prices={"513130": 0.94}, target_weights={}, drawdown=0.0)
    sells = [o for o in gr.orders if o.code == "513130"]
    assert sells and sells[0].shares == 1000, "T+0 品种应能卖全部"


def test_single_position_cap():
    g = RiskGate(RISK, _u_with_ab())
    gr = g.evaluate(equity=1_000_000, cash=1_000_000, positions=[],
                    prices=prices(), target_weights={"A": 0.9}, drawdown=0.0)
    buys = [o for o in gr.orders if o.code == "A"]
    assert buys
    assert buys[0].shares * 10.0 <= 0.30 * 1_000_000 + 1e-6, "单票不得超过 30%"


def test_total_exposure_cap():
    g = RiskGate(RISK, _u_with_ab())
    gr = g.evaluate(equity=1_000_000, cash=1_000_000, positions=[],
                    prices=prices(), target_weights={"A": 0.4, "B": 0.4, "510300": 0.4},
                    drawdown=0.0)
    assert gr.exposure <= 0.95 + 1e-6


def test_breaker_scales_and_clears():
    g = RiskGate(RISK, _u_with_ab())
    # -6% → ×0.6。目标故意选在单票上限(30%)以内，才能单独看出熔断的缩放效果。
    gr = g.evaluate(equity=940_000, cash=940_000, positions=[], prices=prices(),
                    target_weights={"A": 0.25, "B": 0.25}, drawdown=-0.06)
    assert gr.multiplier == pytest.approx(0.6)
    buy_a = [o for o in gr.orders if o.code == "A"][0]
    expect = 0.25 * 940_000 * 0.6
    assert buy_a.shares * 10.0 <= expect + 1e-6
    assert buy_a.shares * 10.0 > expect - 10 * 10.0, "应接近目标，只是被整手截断"

    # 对照：无回撤时同样目标应给满 0.25
    gr_nb = g.evaluate(equity=940_000, cash=940_000, positions=[], prices=prices(),
                       target_weights={"A": 0.25, "B": 0.25}, drawdown=0.0)
    buy_nb = [o for o in gr_nb.orders if o.code == "A"][0]
    assert buy_nb.shares > buy_a.shares, "熔断应当比不熔断买得少"

    # -13% → ×0 清仓档，只出卖单
    gr2 = g.evaluate(equity=870_000, cash=400_000,
                     positions=[pos("A", balance=1000, available=1000, cost=10.0)],
                     prices=prices(), target_weights={"A": 0.9}, drawdown=-0.13)
    assert gr2.multiplier == 0.0
    assert all(o.side == "sell" for o in gr2.orders)


def test_lot_rounding():
    g = RiskGate(RISK, _u_with_ab())
    gr = g.evaluate(equity=1_000_000, cash=1_000_000, positions=[],
                    prices=prices(A=3.33), target_weights={"A": 0.3}, drawdown=0.0)
    buys = [o for o in gr.orders if o.code == "A"]
    assert buys and buys[0].shares % 100 == 0


def test_sells_before_buys():
    g = RiskGate(RISK, _u_with_ab())
    gr = g.evaluate(equity=1_000_000, cash=200_000,
                    positions=[pos("A", balance=20000, available=20000, cost=10.0)],
                    prices=prices(), target_weights={"B": 0.3}, drawdown=0.0)
    sides = [o.side for o in gr.orders]
    if "sell" in sides and "buy" in sides:
        assert sides.index("sell") < sides.index("buy"), "卖单必须先于买单腾现金"


def test_defensive_exempt_from_single_cap():
    """risk-off 满仓防御不应被单票 30% 帽子砍成 30%+70% 闲现金。"""
    g = RiskGate(RISK, U)
    gr = g.evaluate(equity=1_000_000, cash=1_000_000, positions=[],
                    prices={"518880": 8.0, "511010": 140.0},
                    target_weights={"518880": 0.5, "511010": 0.5}, drawdown=0.0)
    assert gr.exposure >= 0.95 - 1e-9, f"防御应能顶到总仓上限 95%，实际 {gr.exposure:.1%}"


def test_risky_still_capped():
    """风险资产仍要受单票 30% 约束（对照上一条，确认豁免没有泄漏）。"""
    g = RiskGate(RISK, U)
    gr = g.evaluate(equity=1_000_000, cash=1_000_000, positions=[],
                    prices={"510300": 4.0}, target_weights={"510300": 1.0}, drawdown=0.0)
    buy = [o for o in gr.orders if o.code == "510300"][0]
    assert buy.shares * 4.0 <= 0.30 * 1_000_000 + 1e-6


def test_unknown_code_rejected_not_crash():
    g = RiskGate(RISK, U)
    gr = g.evaluate(equity=1_000_000, cash=1_000_000, positions=[],
                     prices=prices(), target_weights={"999999": 0.3}, drawdown=0.0)
    assert not gr.orders
    assert any("999999" in r for r in gr.rejections)


def test_block_new_buys_blocks_risky_only():
    g = RiskGate(RISK, U)
    gr = g.evaluate(equity=1_000_000, cash=1_000_000, positions=[],
                    prices={"510300": 4.0}, target_weights={"510300": 0.3},
                    drawdown=0.0, block_new_buys=True)
    assert not gr.orders
    assert any("禁新开风险仓" in r for r in gr.rejections)


def test_block_new_buys_allows_defensive_rebalance():
    g = RiskGate(RISK, U)
    gr = g.evaluate(
        equity=1_000_000, cash=60_000,
        positions=[pos("511010", balance=6700, available=6700, cost=140.0)],
        prices={"511010": 140.0, "511880": 100.0},
        target_weights={"511010": 0.5, "511880": 0.5},
        drawdown=0.0, block_new_buys=True)
    assert any(o.side == "sell" and o.code == "511010" for o in gr.orders)
    assert any(o.side == "buy" and o.code == "511880" for o in gr.orders)
