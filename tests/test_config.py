"""Settings 的 LLM 分角色模型配置测试。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.config import LLM_ROLES, Settings, load_settings


def test_llm_model_for_prefers_role_override():
    s = Settings(llm_model="base-model", llm_models={"research": "strong", "retro": "cheap"})
    assert s.llm_model_for("research") == "strong"
    assert s.llm_model_for("retro") == "cheap"
    assert s.llm_model_for("plan") == "base-model", "未单独配置的角色回落默认模型"
    assert s.llm_model_for("review") == "base-model"
    assert s.llm_model_for("paper") == "base-model"


def test_llm_model_for_unknown_role_falls_back():
    s = Settings(llm_model="base")
    assert s.llm_model_for("whatever") == "base"


def test_roles_cover_all_agent_call_sites():
    """agent 层现有 5 个 LLM 调用点，一个都不能漏配。"""
    assert set(LLM_ROLES) == {"research", "plan", "review", "retro", "paper"}


def test_load_settings_reads_role_env(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://x/v1")
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_MODEL", "base")
    monkeypatch.setenv("LLM_MODEL_RESEARCH", "strong")
    monkeypatch.setenv("LLM_MODEL_PAPER", "cheap")
    for r in ("PLAN", "REVIEW", "RETRO"):
        monkeypatch.delenv(f"LLM_MODEL_{r}", raising=False)
    s = load_settings()
    assert s.llm_models == {"research": "strong", "paper": "cheap"}
    assert s.llm_model_for("research") == "strong"
    assert s.llm_model_for("plan") == "base"
