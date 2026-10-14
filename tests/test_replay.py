"""LLM 反事实回放脚本的 point-in-time 助手测试。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("ths_replay", ROOT / "scripts" / "replay_llm.py")
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)


def test_evidence_at_uses_only_past_bars():
    """回放证据必须只用 ≤d 的 bar——未来暴跌不能穿回决策日。"""
    idx = pd.bdate_range("2026-09-01", periods=40)
    px = pd.DataFrame({"600519": [100.0] * 30 + [50.0] * 10}, index=idx)
    d = idx[29]                        # 暴跌前最后一天
    ev = replay.evidence_at(px, ["600519"], {"600519": "茅台"}, d)[0]
    assert ev.price == 100.0
    assert ev.mom20 == pytest.approx(0.0)
    assert ev.off_high20 == pytest.approx(0.0)


def test_evidence_at_chase_flag_point_in_time():
    idx = pd.bdate_range("2026-09-01", periods=40)
    rising = [100 * 1.01 ** i for i in range(30)] + [60.0] * 10
    px = pd.DataFrame({"600519": rising}, index=idx)
    ev = replay.evidence_at(px, ["600519"], {}, idx[29])[0]
    assert ev.chase, "20日大涨且贴新高，决策日当时就该判追涨"


def test_fwd_ret():
    idx = pd.bdate_range("2026-10-01", periods=6)
    px = pd.DataFrame({"A": [100, 102, 104, 106, 108, 110], "B": [50] * 6}, index=idx)
    r = replay.fwd_ret(px, idx[0], idx[2], {"A": 0.5, "B": 0.5})
    assert r == pytest.approx(0.5 * 0.04)


def test_lessons_as_of_filters_future(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "lessons.md").write_text(
        "- 2026-09-30 旧教训\n- 2026-10-05 未来教训\n", encoding="utf-8")
    out = replay.lessons_as_of(pd.Timestamp("2026-10-01"))
    assert "旧教训" in out and "未来教训" not in out


def test_append_and_resume(tmp_path, monkeypatch):
    monkeypatch.setattr(replay, "REPLAY_DIR", tmp_path)
    monkeypatch.setattr(replay, "RESULTS", tmp_path / "results.jsonl")
    replay.append_result({"date": "2026-10-01", "r_rules": 0.0, "r_llm": 0.0,
                          "r_bench": 0.0, "cuts": []})
    assert replay.load_done() == {"2026-10-01"}, "断点续跑按日期跳过"


def test_summarize_buckets_and_nav():
    rows = [
        {"date": "2026-09-01", "next": "2026-09-29", "r_rules": 0.01, "r_llm": 0.02,
         "r_bench": 0.0,
         "cuts": [{"code": "A", "from": 0.3, "to": 0.0, "conf": 0.7, "chase": True,
                   "fwd_ret": -0.02, "alpha": -0.02}]},
        {"date": "2026-09-29", "next": "2026-10-27", "r_rules": 0.0, "r_llm": -0.01,
         "r_bench": 0.005,
         "cuts": [{"code": "B", "from": 0.2, "to": 0.1, "conf": 0.3, "chase": False,
                   "fwd_ret": 0.01, "alpha": 0.005}]},
    ]
    text = replay.summarize(rows)
    assert "LLM 赢 1" in text and "+1.00%" in text          # 规则臂净值
    assert ">0.6" in text and "-2.00%" in text and "100%" in text
    assert "<0.4" in text and "+0.50%" in text
