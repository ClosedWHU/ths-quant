"""纸面荐股：agent 每周推荐 3-5 只个股，**不进实盘回路**。

这是"加入炒股"的正确姿势：个股的 alpha 来源（新闻/公告/资金流）不可回测，
但 agent 的信息处理优势又在个股上才存在。所以让 agent 出纸面组合、记在 memory/，
周报里展示并跟踪盈亏——满足"炒股"的需求，同时不拿模拟盘真金白银去赌个股暴雷。

评分规则（LLM 不可用时的 fallback）：动量 + RSI 不超买 + 所属板块强度。
"""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from loguru import logger

from ..data.market import MarketData
from . import memory
from .llm import LLM, LLMUnavailable
from .style import STYLE

# 候选池：A股蓝筹 + 港股通。保守选流动性好、无退市风险的，不碰 ST。
PAPER_UNIVERSE = [
    ("600519", "贵州茅台"), ("300750", "宁德时代"), ("600036", "招商银行"),
    ("601318", "中国平安"), ("000858", "五粮液"), ("002594", "比亚迪"),
    ("688111", "金山办公"), ("601012", "隆基绿能"), ("600900", "长江电力"),
    ("000333", "美的集团"), ("00700", "腾讯控股"), ("00981", "中芯国际"),
]


def _rule_score(md: MarketData, code: str) -> float:
    q = md.quote(code)
    if q is None or q.price <= 0:
        return -1.0
    d = md.daily(code, start="20220101")
    if d is None or len(d) < 65:
        return 0.0
    c = d["close"]
    mom20 = c.iloc[-1] / c.iloc[-21] - 1
    mom60 = c.iloc[-1] / c.iloc[-61] - 1
    try:
        import MyTT
        import numpy as np
        rsi = MyTT.RSI(np.asarray(c, float), 24)[-1]
        overbought = 1.0 if rsi > 70 else 0.0
    except Exception:
        overbought = 0.0
    board_strength = 0.0
    try:
        b = md.boards_of(code)
        if b is not None and len(b):
            board_strength = float(b["board_pct_chg"].mean()) / 5.0
    except Exception:
        pass
    return mom20 * 0.5 + mom60 * 0.3 + board_strength * 0.2 - overbought * 0.5


def generate(md: MarketData, llm: LLM | None = None, *, top_n: int = 4) -> list[dict]:
    """生成纸面荐股，写 memory/paper_picks.md，返回 picks。"""
    llm = llm or LLM()
    scored = []
    for code, name in PAPER_UNIVERSE:
        s = _rule_score(md, code)
        q = md.quote(code)
        price = q.price if q else 0.0
        scored.append({"code": code, "name": name, "price": price, "score": s})
    scored = [x for x in scored if x["score"] > -1.0]
    scored.sort(key=lambda x: -x["score"])
    picks = scored[:top_n]

    # LLM 增强：给理由（可选）
    if llm.configured and picks:
        table = "\n".join(f"{p['code']} {p['name']} 现价{p['price']:.2f} 规则分{p['score']:.2f}"
                          for p in picks)
        system = ("你是投研助理。为以下纸面荐股各写一条 ≤20字 的 bull 理由和一条 bear 风险，"
                  "只依据表里的价格与规则分，不做研究不下单。"
                  "输出 JSON：{\"picks\": {code: {\"bull\": str, \"bear\": str}}}。" + STYLE)
        try:
            obj = llm.chat_json(system, table, required=("picks",), max_tokens=3000)
            detail = obj.get("picks") or {}
        except LLMUnavailable:
            detail = {}
    else:
        detail = {}

    lines = [f"# 纸面荐股 {datetime.now():%Y-%m-%d}（不构成投资建议，未实际买入）", ""]
    for p in picks:
        d = detail.get(p["code"], {})
        lines.append(f"## {p['code']} {p['name']}  现价 {p['price']:.2f}")
        lines.append(f"- 规则分 {p['score']:+.2f}")
        lines.append(f"- 看多：{d.get('bull') or _rule_bull(p)}")
        lines.append(f"- 风险：{d.get('bear') or '动量/板块回调'}")
        lines.append("")
    Path("memory").mkdir(exist_ok=True)
    Path("memory/paper_picks.md").write_text("\n".join(lines), encoding="utf-8")
    logger.info("纸面荐股 {} 只 -> memory/paper_picks.md", len(picks))
    return picks


def _rule_bull(p: dict) -> str:
    if p["score"] >= 0.2:
        return "动量+板块共振"
    return "动量温和，未超买"


def track_previous(md: MarketData) -> str:
    """读上一次纸面荐股，用当前价算盈亏，返回 markdown 段落。"""
    p = Path("memory/paper_picks.md")
    if not p.exists():
        return ""
    text = p.read_text(encoding="utf-8")
    rows = []
    for code, name, price in re.findall(r"## (\d{5,6}) (\S+?)  现价 ([\d.]+)", text):
        q = md.quote(code)
        cur = q.price if q else 0.0
        entry = float(price)
        if entry > 0 and cur > 0:
            rows.append(f"- {code} {name}：{entry:.2f} → {cur:.2f}（{(cur/entry-1):+.1%}）")
    if not rows:
        return ""
    return "上周纸面荐股表现：\n\n" + "\n".join(rows) + "\n"
