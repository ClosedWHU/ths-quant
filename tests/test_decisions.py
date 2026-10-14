"""决策台账测试：记录、T+N 结算、否决质量统计、prompt 回灌。"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.agent import decisions


class FakeMD:
    def __init__(self, frames: dict[str, pd.DataFrame]):
        self.frames = frames

    def daily(self, code, start=None, **kw):
        return self.frames.get(code)


def _frame(closes: list[float], start="2026-09-25") -> pd.DataFrame:
    idx = pd.bdate_range(start, periods=len(closes))
    return pd.DataFrame({"date": idx.strftime("%Y-%m-%d"), "close": closes})


# 2026-10-01 是决策日（索引 4，bdate_range 从 09-25 起：9/25,28,29,30,10/1,2,5,6,7,8）
# 511010（被否决）之后 5 个交易日跌 2%；511880（保留）涨 1%；基准 510300 走平。
FRAMES = {
    "511010": _frame([100, 100, 100, 100, 100, 99.6, 99.2, 98.8, 98.4, 98.0]),
    "511880": _frame([100, 100, 100, 100, 100, 100.2, 100.4, 100.6, 100.8, 101.0]),
    "510300": _frame([100] * 10),
}


@pytest.fixture()
def in_tmp(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def test_classify_action():
    assert decisions.classify_action(0.8, 0.0) == "veto"
    assert decisions.classify_action(0.8, 0.4) == "trim"
    assert decisions.classify_action(0.8, 0.8) == "keep"
    assert decisions.classify_action(0.0, 0.0) == "keep", "信号本来就没有的不算否决"


def test_record_writes_jsonl(in_tmp):
    n = decisions.record(
        target={"511010": 0.8, "511880": 0.2}, planned={"511010": 0.8, "511880": 0.2},
        approved={"511880": 0.2}, findings={"511010": {"chase": True, "confidence": 0.6}},
        prices={"511010": 140.8}, names={"511010": "国债ETF"},
        audit=["511010 追涨，否决"], gate_rejections=["市场宽度退潮，禁新开风险仓"],
        date="2026-10-01")
    assert n == 2
    rows = decisions._load()
    v = next(r for r in rows if r["code"] == "511010")
    assert v["action"] == "veto" and v["chase"] is True
    assert "否决" in v["reason"] and v["settled"] is False
    k = next(r for r in rows if r["code"] == "511880")
    assert k["action"] == "keep"


def test_settle_computes_alpha_and_verdict(in_tmp):
    decisions.record(target={"511010": 0.8, "511880": 0.2},
                     planned={"511010": 0.8, "511880": 0.2},
                     approved={"511880": 0.2}, date="2026-10-01")
    n = decisions.settle(FakeMD(FRAMES), horizon=5)
    assert n == 2
    rows = {r["code"]: r for r in decisions._load()}
    assert rows["511010"]["ret"] == pytest.approx(-0.02)
    assert rows["511010"]["alpha"] == pytest.approx(-0.02)
    assert rows["511010"]["verdict"] == "correct", "否决的标的跑输基准=砍对"
    assert rows["511880"]["alpha"] == pytest.approx(0.01)
    assert rows["511880"]["verdict"] == "correct", "保留的标的跑赢基准=留对"


def test_settle_waits_for_horizon(in_tmp):
    """未满 T+N 的决策不结算，等下一轮。"""
    decisions.record(target={"511010": 0.8}, planned={}, approved={}, date="2026-10-07")
    assert decisions.settle(FakeMD(FRAMES), horizon=5) == 0
    assert decisions._load()[0]["settled"] is False


def test_stats_and_edge(in_tmp):
    decisions.record(target={"511010": 0.8, "511880": 0.2},
                     planned={"511010": 0.8, "511880": 0.2},
                     approved={"511880": 0.2}, date="2026-10-01")
    decisions.settle(FakeMD(FRAMES), horizon=5)
    st = decisions.stats()
    assert st["n_settled"] == 2
    assert st["veto"] == {"n": 1, "correct": 1, "avg_alpha": pytest.approx(-0.02)}
    assert st["keep"]["avg_alpha"] == pytest.approx(0.01)
    assert st["edge"] == pytest.approx(0.03), "保留比否决的 alpha 高 3pp → 否决层有区分度"
    p = decisions.write_stats()
    text = p.read_text(encoding="utf-8")
    assert "否决" in text and "+3.00%" in text


def test_recent_for_prompt(in_tmp):
    decisions.record(target={"511010": 0.8, "511880": 0.2},
                     planned={"511010": 0.8, "511880": 0.2},
                     approved={"511880": 0.2}, audit=["511010 追涨否决"],
                     date="2026-10-01")
    decisions.settle(FakeMD(FRAMES), horizon=5)
    text = decisions.recent_for_prompt()
    assert "511010 否决" in text and "alpha -2.00%" in text and "判对" in text
    assert "511880 保留" in text and "判对" in text
