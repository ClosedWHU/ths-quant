"""agent workflow 测试。守的核心是安全链的单调性与回退安全性。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.agent.llm import LLM, LLMUnavailable, _extract_json
from thsquant.agent.workflow import (AgentWorkflow, Evidence, _clamp_weights,
                                     rule_chase_flag)
from thsquant.agent.retro import PositionResult, retro
from thsquant.strategy.breadth import Breadth


# ------------------------------------------------------------------ LLM 解析

def test_extract_json_fenced():
    assert _extract_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_extract_json_with_noise():
    assert _extract_json('here is output: {"a": 1, "b": [1,2]} thanks') == {"a": 1, "b": [1, 2]}


def test_extract_json_invalid():
    assert _extract_json("not json at all") is None


def test_unconfigured_llm_raises():
    with pytest.raises(LLMUnavailable):
        LLM().chat_json("s", "u", required=("x",))


def test_chat_falls_back_to_reasoning_content(monkeypatch):
    """推理型模型把 content 烧空、JSON 留在 reasoning_content 时，仍要能抠出来。

    2026-10-13 实测：seintbe 网关的 deepseek-v4-pro 对真实 plan prompt 恒
    finish=length、content=''，JSON 只在 reasoning_content 里。
    """
    from thsquant.agent import llm as llm_mod

    class _R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {
                "content": "",
                "reasoning_content": '让我想想…… {"weights": {"A": 0.5}, "rationale": "x"}'}}]}

    monkeypatch.setattr(llm_mod.requests, "post", lambda *a, **k: _R())
    obj = llm_mod.LLM("http://x", "k", "m").chat_json("s", "u", required=("weights",))
    assert obj["weights"] == {"A": 0.5}


# ------------------------------------------------------------------ 追涨检测

def _ev(mom20=0.0, pct_chg=0.0, off_high20=-0.1):
    return Evidence(code="600519", name="茅台", price=100.0, pct_chg=pct_chg,
                    mom20=mom20, mom60=0.0, off_high20=off_high20)


def test_chase_flag_high_momentum_near_high():
    chase, reason = rule_chase_flag(_ev(mom20=0.15, off_high20=-0.01))
    assert chase and "追" in reason or "新高" in reason


def test_chase_flag_day_spike():
    chase, _ = rule_chase_flag(_ev(pct_chg=0.08))
    assert chase


def test_chase_flag_not_triggered_by_half_percent():
    """+0.5% 不是单日暴涨。旧单位 bug 把百分数(0.5)当小数，0.07% 就误触发。"""
    chase, _ = rule_chase_flag(_ev(pct_chg=0.005))
    assert not chase


def test_no_chase_when_pulled_back():
    chase, _ = rule_chase_flag(_ev(mom20=0.15, off_high20=-0.12))
    assert not chase, "大涨但已明显回调的不算追高"


# ------------------------------------------------------------------ 安全链单调性

def test_clamp_drops_foreign_and_caps():
    w = _clamp_weights({"A": 0.9, "B": 0.5, "ZZZ": 0.5}, {"A", "B"}, 0.30)
    assert set(w) == {"A", "B"}
    assert w["A"] <= 0.30 + 1e-9


def test_clamp_scales_sum_to_one():
    w = _clamp_weights({"A": 0.8, "B": 0.8, "C": 0.8}, {"A", "B", "C"}, 1.0)
    assert abs(sum(w.values()) - 1.0) < 1e-9


class _FakeLLM(LLM):
    def __init__(self, response: dict):
        super().__init__(base_url="x", api_key="x", model="x")
        self._resp = response

    def chat_json(self, system, user, *, required=(), max_tokens=1600):
        missing = [k for k in required if k not in self._resp]
        if missing:
            raise LLMUnavailable(f"缺键 {missing}")
        return self._resp


def test_plan_cannot_add_foreign_codes():
    """计划只允许在规则候选集内再分配，LLM 塞进来的陌生代码必须被丢弃。"""
    llm = _FakeLLM({"weights": {"600519": 0.4, "999999": 0.5}, "rationale": "x"})
    wf = AgentWorkflow(llm)
    w, _ = wf.plan({"600519": 0.5, "000001": 0.5}, {"600519": {}, "000001": {}})
    assert "999999" not in w
    assert set(w) <= {"600519", "000001"}


def test_review_is_monotone_never_increases():
    """审核只能砍/降，不能加/升——LLM 幻觉的最坏后果是少赚不是多亏。"""
    llm = _FakeLLM({"weights": {"600519": 0.9, "000001": 0.5}, "audit": ["ok"]})
    wf = AgentWorkflow(llm)
    planned = {"600519": 0.3, "000001": 0.3}
    approved, _ = wf.review(planned, {"600519": {}, "000001": {}})
    for c in approved:
        assert approved[c] <= planned[c] + 1e-9, f"{c} 审核后权重不降反升"


def test_review_rule_cuts_chase_by_half():
    """无 LLM 时，追涨标的被规则砍一半。这是不依赖 LLM 的第一道防线。"""
    wf = AgentWorkflow(None)
    planned = {"600519": 0.2}
    findings = {"600519": {"chase": True, "chase_reason": "追高", "action": "trim",
                           "event_risk": False, "confidence": 0.6}}
    approved, audit = wf.review(planned, findings)
    assert approved["600519"] == pytest.approx(0.1, rel=1e-6)
    assert any("追涨" in a for a in audit)


def test_fallback_research_returns_rules():
    """LLM 不可用时 research 回退规则判定，不抛异常。"""
    wf = AgentWorkflow(None)
    ev = [_ev(mom20=0.15, off_high20=-0.01)]
    findings = wf.research(ev)
    assert findings["600519"]["chase"] is True


def test_roles_can_use_separate_llms():
    """plan/review 可各自指定模型实例（不同职责配不同模型），未指定回落主 llm。"""
    research = _FakeLLM({"findings": {}})
    plan_llm = _FakeLLM({"weights": {"600519": 0.2}, "rationale": "plan"})
    review_llm = _FakeLLM({"weights": {"600519": 0.1}, "audit": ["a"]})
    wf = AgentWorkflow(research, llm_plan=plan_llm, llm_review=review_llm)
    assert wf.llm is research and wf.llm_plan is plan_llm and wf.llm_review is review_llm
    w, r = wf.plan({"600519": 0.5}, {})
    assert w == {"600519": 0.2} and r == "plan"
    approved, audit = wf.review({"600519": 0.2}, {})
    assert approved["600519"] == pytest.approx(0.1) and audit == ["a"]


# ------------------------------------------------------------------ 宽度 / 复盘

def test_breadth_risky_detection():
    assert Breadth(up=100, down=900, limit_up=5, limit_down=40, active=1000).risky
    assert not Breadth(up=600, down=400, limit_up=50, limit_down=10, active=1000).risky
    assert Breadth(up=500, down=500, limit_up=8, limit_down=8, active=1000).risky, "跌停≥涨停视为退潮"


def test_retro_fallback_gives_lessons():
    res = [PositionResult("600519", "茅台", -0.08, "追涨买入")]
    lessons = retro(res, None)
    assert any("600519" in l for l in lessons)


def test_retro_no_positions():
    assert retro([], None) == []


def test_clean_lesson_strips_hallucinated_dates():
    """LLM 不知道今天几号，让它写日期只会得到幻觉日期，必须剥掉。"""
    from thsquant.agent.retro import _clean_lesson
    assert _clean_lesson("2026-06-22 511010急拉不追") == "511010急拉不追"
    assert _clean_lesson("- 2026/6/22 教训内容") == "教训内容"
    assert _clean_lesson("2026年10月13日：教训") == "教训"
    assert _clean_lesson("正常教训不带日期") == "正常教训不带日期"


def test_retro_cleans_llm_lesson_dates():
    llm = _FakeLLM({"lessons": ["2026-06-22 急拉不追", " - 2026-01-01 第二条", ""]})
    out = retro([PositionResult("511010", "国债ETF", 0.001, "避险")], llm)
    assert out == ["急拉不追", "第二条"]


def test_retro_stores_once_per_day(monkeypatch, tmp_path):
    """同日两个周期的复盘几乎重复，只沉淀第一次，防止挤掉历史教训。"""
    monkeypatch.chdir(tmp_path)
    from thsquant.agent import retro as retro_mod
    res = [PositionResult("600519", "茅台", -0.08, "追涨买入")]
    retro_mod.run_retro_and_store(res, None)
    p = tmp_path / "memory" / "lessons.md"
    n1 = len(p.read_text(encoding="utf-8").splitlines())
    assert n1 >= 1
    retro_mod.run_retro_and_store(res, None)
    n2 = len(p.read_text(encoding="utf-8").splitlines())
    assert n2 == n1, "同日第二次复盘不应再追加"
