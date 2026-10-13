"""周报生成（供 CLI 与调度器复用）：刷新纸面荐股 → 组 HTML → 存盘 →（可选）PDF。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from loguru import logger

from ..agent import paper_picks
from ..agent.llm import LLM
from ..config import load_settings
from ..data.market import MarketData
from .builders import weekly_html
from .render import html_to_pdf, save_html

OUT = Path("report")


def generate_paper(md: MarketData | None = None, llm: LLM | None = None) -> None:
    s = load_settings()
    md = md or MarketData()
    llm = llm or LLM(base_url=s.llm_base_url, api_key=s.llm_api_key,
                     model=s.llm_model_for("paper"))
    track = paper_picks.track_previous(md)
    if track:
        Path("memory/paper_last_week.md").write_text(track, encoding="utf-8")
    paper_picks.generate(md, llm)


def generate_weekly(*, pdf: bool = False, md: MarketData | None = None) -> Path:
    """生成周报 HTML（+可选 PDF），返回 HTML 路径。调度器周五收盘后调它。"""
    generate_paper(md)
    html = weekly_html(md=md)
    OUT.mkdir(parents=True, exist_ok=True)
    name = f"weekly-{datetime.now():%Y%m%d}"
    hp = save_html(html, OUT / f"{name}.html")
    logger.info("周报 -> {}", hp)
    if pdf:
        pp = html_to_pdf(html, OUT / f"{name}.pdf")
        logger.info("PDF -> {}", pp)
    return hp
