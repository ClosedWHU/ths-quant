"""复盘：归因 + 教训沉淀。

每个周期末尾跑一次（或 21:00 盘后）：把持仓盈亏与当初的 thesis 对照，
产出 1-3 条教训写进 memory/lessons.md，被下一轮调研/计划读取。

关键设计：复盘**不改交易**，只改下一次的判断。它是把"这次追涨亏了"变成
"下次调研会多看一眼追涨标记"的闭环。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from loguru import logger

from . import memory
from .llm import LLM, LLMUnavailable
from .style import STYLE


@dataclass
class PositionResult:
    code: str
    name: str
    pnl_ratio: float
    thesis: str


# LLM 不知道今天几号，让它写日期前缀只会得到幻觉日期（实测输出过"2026-06-22"）。
# 日期由 run_retro_and_store 统一加，这里把模型自作主张写上的剥掉。
_DATE_PREFIX = re.compile(r"^[\s\-•*]*\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?[\s:：]*")


def _clean_lesson(s: str) -> str:
    s = _DATE_PREFIX.sub("", s.strip())
    return s.strip("-•* ").strip()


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
        "你是交易复盘员。根据持仓盈亏与当初买入逻辑，产出 1-3 条教训，每条一行，"
        "写清楚：哪类信号这次错了、下次怎么避开。不要写空话（如'注意风险'），"
        "也不要发明输入里没有的指标或阈值——只依据给出的代码、盈亏和 thesis 归因。"
        "不要在教训里写日期（日期由系统统一加）。"
        "输出 JSON：{\"lessons\": [str]}。" + STYLE
    )
    try:
        obj = llm.chat_json(system, rows, required=("lessons",), max_tokens=3000)
        ll = [_clean_lesson(s) for s in (obj.get("lessons") or [])
              if isinstance(s, str) and s.strip()]
        return rule_lessons + [s for s in ll if s][:3]
    except LLMUnavailable as e:
        logger.info("复盘回退规则: {}", e)
        return rule_lessons


def run_retro_and_store(results: list[PositionResult], llm: LLM | None = None) -> None:
    from datetime import date
    today = date.today().isoformat()
    # 一天只沉淀一次：09:35 / 14:50 两个周期看到的持仓几乎相同，
    # 各写一遍会产生近似重复的教训，把 memory 里真正的历史教训挤出去
    if today in memory.read_lessons(limit=200):
        logger.info("今日教训已沉淀过，跳过复盘")
        return
    lessons = retro(results, llm)
    if lessons:
        dated = [f"- {today} {s}" for s in lessons]
        memory.append_lessons(dated)
        logger.info("复盘沉淀 {} 条教训", len(dated))
