"""Agent 记忆。

这是让四段式 workflow "越跑越懂" 的关键：复盘产出的教训会写进 lessons.md，
下一轮调研/计划会把它读进 prompt。theses.md 记录当前每笔持仓的买入逻辑，
复盘时逐条对照"当初的判断现在成立吗"。

文件都在 memory/ 下，纯文本、可手动编辑、可进 git（不含凭据）。
设计原则：记忆是**可审计的**——为什么买、为什么砍，全落在盘上，课程报告直接引用。
"""

from __future__ import annotations

from pathlib import Path

MEMORY_DIR = Path("memory")


def _dir() -> Path:
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    return MEMORY_DIR


def read_lessons(limit: int = 30) -> str:
    """读最近 N 条教训，喂给调研/计划。"""
    p = _dir() / "lessons.md"
    if not p.exists():
        return ""
    lines = [l for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    return "\n".join(lines[-limit:])


def append_lessons(lines: list[str]) -> None:
    """追加教训（每行以日期开头）。只增不改，历史可查。"""
    p = _dir() / "lessons.md"
    existing = p.read_text(encoding="utf-8") if p.exists() else ""
    block = "\n".join(lines).strip() + "\n"
    p.write_text(existing + block, encoding="utf-8")


def read_theses() -> str:
    p = _dir() / "theses.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def write_theses(text: str) -> None:
    (_dir() / "theses.md").write_text(text, encoding="utf-8")


def read_plan() -> str:
    p = _dir() / "last_plan.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def write_plan(text: str) -> None:
    (_dir() / "last_plan.md").write_text(text, encoding="utf-8")
