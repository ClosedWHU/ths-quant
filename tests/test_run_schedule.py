from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("ths_run", ROOT / "scripts" / "run.py")
run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run)


def test_active_cycle_time():
    now = datetime(2026, 10, 12, 9, 40)
    assert run._active_cycle_time(["09:35", "14:50"], now) == datetime(2026, 10, 12, 9, 35)
    assert run._active_cycle_time(["09:35", "14:50"], datetime(2026, 10, 12, 10, 10)) is None


def test_drop_incomplete_bar_a_share():
    hist = pd.DataFrame({"511010": [1.0, 2.0]},
                        index=pd.to_datetime(["2026-10-09", "2026-10-12"]))
    now = datetime(2026, 10, 12, 14, 50)
    out = run.drop_incomplete_bar(hist, ["511010"], now=now)
    assert out.index[-1] == pd.Timestamp("2026-10-09")

    now = datetime(2026, 10, 12, 15, 10)
    out = run.drop_incomplete_bar(hist, ["511010"], now=now)
    assert out.index[-1] == pd.Timestamp("2026-10-12")


def test_drop_incomplete_bar_hk_close():
    hist = pd.DataFrame({"00700": [1.0, 2.0]},
                        index=pd.to_datetime(["2026-10-09", "2026-10-12"]))
    now = datetime(2026, 10, 12, 15, 30)
    out = run.drop_incomplete_bar(hist, ["00700"], now=now)
    assert out.index[-1] == pd.Timestamp("2026-10-09")


class FakeClient:
    def __init__(self, available, orders):
        self._available = available
        self._orders = orders

    def snapshot(self):
        return {
            "fund": SimpleNamespace(available=self._available),
            "orders": self._orders,
        }


def test_infer_trade_fees_from_cash_delta(monkeypatch):
    monkeypatch.setattr(run.time, "sleep", lambda _: None)
    order = SimpleNamespace(side="buy", code="511010", shares=6700, price=140.776)
    client = FakeClient(56528.6401, [SimpleNamespace(code="511010", cancellable=False)])
    fees = run.infer_trade_fees(client, [order], 1000000.0)
    assert fees[0] == pytest.approx(272.1599, abs=0.01)


def test_infer_trade_fees_skips_pending_orders(monkeypatch):
    monkeypatch.setattr(run.time, "sleep", lambda _: None)
    order = SimpleNamespace(side="buy", code="511010", shares=6700, price=140.776)
    client = FakeClient(56528.6401, [SimpleNamespace(code="511010", cancellable=True)])
    fees = run.infer_trade_fees(client, [order], 1000000.0)
    assert fees[0] == pytest.approx(0.0)


def test_wait_for_available_cash_polls_until_sufficient(monkeypatch):
    monkeypatch.setattr(run.time, "sleep", lambda _: None)
    funds = iter([SimpleNamespace(available=1000.0), SimpleNamespace(available=500000.0)])

    class Client:
        def fund(self):
            return next(funds)

    assert run.wait_for_available_cash(Client(), 400000.0, timeout=0.05,
                                       interval=0.0) == pytest.approx(500000.0)


def test_lot_down():
    assert run.lot_down(3399.9) == 3300
    assert run.lot_down(100) == 100
    assert run.lot_down(99) == 0
