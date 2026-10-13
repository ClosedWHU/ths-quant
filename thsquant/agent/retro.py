"""复盘：归因 + 教训沉淀。

每个周期末尾跑一次（或 21:00 盘后）：把持仓盈亏与当初的 thesis 对照，
产出 1-3 条教训写进 memory/lessons.md，被下一轮调研/计划读取。

关键设计：复盘**不改交易**，只改下一次的判断。它是把"这次追涨亏了"变成
"下次调研会多看一眼追涨标记"的闭环。
"""

from __future__ import annotations

from dataclasses import dataclass

from loguru import logger

from . import memory
from .llm import LLM, LLMUnavailable


@dataclass
class PositionResult:
    code: str
    name: str
    pnl_ratio: float
    thesis: str


def retro(results: list[PositionResult], llm: LLM | None = None) -> list[str]:
    """产出教训行。LLM 不可用或空仓时返回规则生成的教训。"""
    llm = llm or LLM()
    if not results:
        return []

    # 规则级教训（第一道，不依赖 LLM）：大亏且 thesis 含追涨字样 → 明确归因
    rule_lessons: list[str] = []
    losers = [r for r in results if r.pnl_ratio <= -0.05]
    if losers:
        rule_lessons.append(
            f"本轮 {len(losers)} 笔浮亏超 5%：{', '.join(f'{r.code}({r.pnl_ratio:+.1%})' for r in losers)}"
        )

    if not llm.configured:
        return rule_lessons

    rows = "\n".join(f"{r.code} {r.name} 盈亏{r.pnl_ratio:+.2%} thesis={r.thesis[:40]}"
                     for r in results)
    system = (
        "你是交易复盘员。根据持仓盈亏与当初买入逻辑，产出 1-3 条可执行的教训，"
        "每条一行、以日期前缀开头，写具体：哪类信号这次错了、下次怎么避开。"
        "不要写空话（如'注意风险'）。输出 JSON：{\"lessons\": [str]}。"
    )
    try:
        obj = llm.chat_json(system, rows, required=("lessons",), max_tokens=3000)
        ll = [s for s in (obj.get("lessons") or []) if isinstance(s, str) and s.strip()]
        return rule_lessons + ll[:3]
    except LLMUnavailable as e:
        logger.info("复盘回退规则: {}", e)
        return rule_lessons


def run_retro_and_store(results: list[PositionResult], llm: LLM | None = None) -> None:
    lessons = retro(results, llm)
    if lessons:
        from datetime import date
        dated = [f"- {date.today().isoformat()} {s}" for s in lessons]
        memory.append_lessons(dated)
        logger.info("复盘沉淀 {} 条教训", len(dated))
