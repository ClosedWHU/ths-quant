"""四段式 agent workflow：调研 → 计划 → 审核 →（执行走代码）→ 复盘。

安全链是**单调的**，且每一步的收缩都在代码里强制，不信任 LLM：

    规则基线(候选集) ⊇ 计划(plan，只能再分配/放弃) ⊇ 审核(review，只能砍/降) ⊇ 风控闸

LLM 任何一环失败/超时/输出不合 schema → 该环回退到规则实现，
所以 agent 是增强项，安全默认永远是纯规则。LLM 幻觉的最坏后果是少赚，不是多亏。

"追涨杀跌"防护有两道，第一道不依赖 LLM：
  1. 规则级 chase 检测（20日涨超阈值且贴新高 / 单日暴涨），fallback 直接砍一半
  2. 审核 agent 的对抗式复核（LLM 配置时）
"""

from __future__ import annotations

from dataclasses import dataclass, field

from loguru import logger

from ..data.market import MarketData
from . import decisions
from . import memory
from .llm import LLM, LLMUnavailable
from .style import STYLE

# 规则级追涨检测阈值（不依赖 LLM 的第一道防线）
CHASE_MOM = 0.10          # 20 日动量超 10% 且贴新高 → 追高
CHASE_NEAR_HIGH = 0.03    # 距 20 日高点 3% 以内视为贴新高
CHASE_DAY_SPIKE = 0.07    # 当日涨幅超 7% → 单日暴涨


@dataclass
class Evidence:
    code: str
    name: str
    price: float
    pct_chg: float
    mom20: float
    mom60: float
    off_high20: float      # 距 20 日高点回撤（负数=低于高点）
    boards: list[str] = field(default_factory=list)
    chase: bool = False
    chase_reason: str = ""

    def to_line(self) -> str:
        return (f"{self.code} {self.name} 价{self.price:.2f} 当日{self.pct_chg:+.1%} "
                f"20日动量{self.mom20:+.1%} 60日{self.mom60:+.1%} 距20日高{self.off_high20:+.1%} "
                f"板块{','.join(self.boards[:3])}")


def build_evidence(md: MarketData, codes: list[str]) -> list[Evidence]:
    """为候选标的收集证据（只用已有行情，不发外部网络）。"""
    out = []
    for code in codes:
        try:
            q = md.quote(code)
        except Exception:
            q = None
        mom20 = mom60 = off_high20 = 0.0
        name, price, pct = "", 0.0, 0.0
        if q is not None:
            name, price, pct = q.name, q.price, q.pct_chg
        try:
            d = md.daily(code, start="20220101")
            if d is not None and len(d) >= 65:
                c = d["close"]
                mom20 = c.iloc[-1] / c.iloc[-21] - 1
                mom60 = c.iloc[-1] / c.iloc[-61] - 1
                off_high20 = c.iloc[-1] / c.iloc[-20:].max() - 1
        except Exception:
            pass
        boards = []
        try:
            b = md.boards_of(code)
            if b is not None and len(b):
                boards = [f"{r.board_name}{r.board_pct_chg:+.1f}%" for _, r in
                          b.sort_values("board_pct_chg", ascending=False).head(3).iterrows()]
        except Exception:
            pass
        ev = Evidence(code=code, name=name, price=price, pct_chg=pct,
                      mom20=mom20, mom60=mom60, off_high20=off_high20, boards=boards)
        ev.chase, ev.chase_reason = rule_chase_flag(ev)
        out.append(ev)
    return out


def rule_chase_flag(ev: Evidence) -> tuple[bool, str]:
    """规则级追涨检测。不依赖 LLM。"""
    if ev.mom20 > CHASE_MOM and ev.off_high20 > -CHASE_NEAR_HIGH:
        return True, f"20日动量{ev.mom20:+.0%}且贴新高{ev.off_high20:+.1%}"
    if ev.pct_chg > CHASE_DAY_SPIKE:
        return True, f"当日暴涨{ev.pct_chg:+.1%}"
    return False, ""


def _clamp_weights(weights: dict[str, float], allowed: set[str],
                   max_single: float) -> dict[str, float]:
    """把 LLM 输出的权重收敛到合法域：只保留允许的标的、上限、非负、和≤1。"""
    out = {}
    for c, w in weights.items():
        if c not in allowed:
            continue
        w = float(w)
        if w <= 0:
            continue
        out[c] = min(w, max_single)
    s = sum(out.values())
    if s > 1.0:
        out = {c: w / s for c, w in out.items()}
    return out


class AgentWorkflow:
    """max_single 在这里应该给 1.0（不预截断）。

    集中度上限（单票/类别/总仓/熔断）是 RiskGate 的职责——只有 gate 知道哪些是
    防御资产要豁免、哪些是风险资产要卡 30%。workflow 若在这里用 30% 预截断，
    会把 risk-off 时的"100% 防御"也砍成 30%，白白漏掉防御仓收益。
    workflow 只负责追涨/事件否决与再分配，仓位上限一律交给下游 gate。
    """

    def __init__(self, llm: LLM | None = None, *, max_single: float = 1.0,
                 llm_plan: LLM | None = None, llm_review: LLM | None = None) -> None:
        self.llm = llm or LLM()
        # 分角色模型：plan/review 可各自指定，未指定回落主 llm（research 用）
        self.llm_plan = llm_plan or self.llm
        self.llm_review = llm_review or self.llm
        self.max_single = max_single

    # ------------------------------------------------------------ 调研

    def research(self, evidence: list[Evidence], breadth_desc: str = "", *,
                 lessons: str | None = None, settled: str | None = None) -> dict[str, dict]:
        """调研：给每个候选产出 thesis / chase 判定 / 置信度。失败回退规则判定。

        lessons/settled 默认读当前 memory；历史回放必须显式传 as-of 版本，
        否则未来的教训/结算会穿进过去的 prompt（前视污染，回放结论作废）。
        """
        rules = {}
        for e in evidence:
            # 现算 chase，不依赖 e.chase 是否被预置——fallback 必须自足。
            chase, reason = rule_chase_flag(e)
            rules[e.code] = {"chase": chase or e.chase,
                             "chase_reason": reason or e.chase_reason,
                             "thesis": f"{e.name} 20日动量{e.mom20:+.0%}",
                             "confidence": 0.5, "action": "keep"}
        if not self.llm.configured:
            return rules

        lessons_text = memory.read_lessons() if lessons is None else lessons
        settled_text = decisions.recent_for_prompt() if settled is None else settled
        table = "\n".join(e.to_line() for e in evidence)
        user = (
            f"候选标的与行情证据：\n{table}\n\n"
            f"当日市场宽度：{breadth_desc}\n"
            f"近期教训（务必参考，避免重犯）：\n{lessons_text or '(无)'}"
        )
        if settled_text:
            user += f"\n\n近期决策的结算结果（此前同类判断的真实后果，用于校准）：\n{settled_text}"
        system = (
            "你是 A股量化系统的研究员，同时扮演多头与空头两个角色。"
            "对每个候选给出 bull_case（看多理由，≤30字）和 bear_case（看空理由，≤30字），"
            "再判断：(1) chase 是否追涨——尤其「20日已大涨且贴新高」或「单日暴涨」，"
            "这类动量的持续性差；(2) event_risk 是否有事件风险。"
            "输出 JSON：{\"findings\": {code: {\"bull_case\": str, \"bear_case\": str, "
            "\"chase\": bool, \"chase_reason\": str, \"event_risk\": bool, "
            "\"event_reason\": str, \"confidence\": 0~1, \"thesis\": str(≤30字), "
            "\"action\": \"keep|trim|skip\"}}}。必须覆盖全部候选代码。" + STYLE
        )
        try:
            obj = self.llm.chat_json(system, user, required=("findings",), max_tokens=6000)
            findings = obj.get("findings") or {}
            merged = {}
            for e in evidence:
                f = findings.get(e.code)
                if not isinstance(f, dict):
                    merged[e.code] = rules[e.code]
                    continue
                merged[e.code] = {
                    "chase": bool(f.get("chase", e.chase)),
                    "chase_reason": str(f.get("chase_reason") or e.chase_reason),
                    "event_risk": bool(f.get("event_risk", False)),
                    "event_reason": str(f.get("event_reason") or ""),
                    "confidence": _clamp01(f.get("confidence", 0.5)),
                    "thesis": str(f.get("thesis") or e.name)[:60],
                    "action": f.get("action") if f.get("action") in ("keep", "trim", "skip") else "keep",
                    "bull": str(f.get("bull_case") or "")[:40],
                    "bear": str(f.get("bear_case") or "")[:40],
                }
            return merged
        except LLMUnavailable as e:
            logger.info("调研回退规则: {}", e)
            return rules

    # ------------------------------------------------------------ 计划

    def plan(self, baseline: dict[str, float], findings: dict[str, dict]) -> tuple[dict, str]:
        """计划：在规则候选集内再分配/放弃。LLM 只被允许缩小或倾斜，不能新增。"""
        baseline = _clamp_weights(baseline, set(baseline), self.max_single)
        if not self.llm_plan.configured:
            return baseline, "规则基线（无 LLM 计划）"

        lines = []
        for c, w in baseline.items():
            f = findings.get(c, {})
            lines.append(f"{c} 基线权重{w:.0%} chase={f.get('chase')} {f.get('chase_reason','')}"
                         f" conf={f.get('confidence')} thesis={f.get('thesis','')}")
        user = "\n".join(lines)
        system = (
            "你是组合计划员。在给定候选集内输出目标权重（dict code->float）。"
            "规则：(1) 只能使用候选集里的代码，不得新增；(2) 单个权重 ≤ "
            f"{self.max_single:.0%}；(3) 权重和 ≤ 1，剩余为现金；(4) chase=true 或 "
            "confidence 很低的标的多减仓或放弃；(5) 给出 rationale 说明每笔偏离基线的理由。"
            "输出 JSON：{\"weights\": {code: float}, \"rationale\": str}。" + STYLE
        )
        try:
            obj = self.llm_plan.chat_json(system, user, required=("weights", "rationale"),
                                          max_tokens=4000)
            w = _clamp_weights(obj.get("weights") or {}, set(baseline), self.max_single)
            if not w:  # LLM 全砍空视为异常，回退基线
                return baseline, "LLM 计划为空，回退规则基线"
            return w, str(obj.get("rationale", ""))[:200]
        except LLMUnavailable as e:
            logger.info("计划回退基线: {}", e)
            return baseline, "规则基线（LLM 不可用）"

    # ------------------------------------------------------------ 审核

    def review(self, planned: dict[str, float], findings: dict[str, dict]) -> tuple[dict, list[str]]:
        """审核：对抗式复核，只能砍/降，不能加/升。代码强制 monotone。"""
        planned = _clamp_weights(planned, set(planned), self.max_single)
        audit: list[str] = []
        # 规则级审核（第一道，不依赖 LLM）：chase 的砍一半
        approved = dict(planned)
        for c in list(approved):
            f = findings.get(c, {})
            if f.get("chase") and f.get("action") != "keep":
                approved[c] = approved[c] * 0.5
                audit.append(f"{c} 追涨，规则砍半：{f.get('chase_reason','')}")
            if f.get("event_risk") and (f.get("confidence", 0) or 0) < 0.4:
                approved[c] = approved[c] * 0.5
                audit.append(f"{c} 事件风险+低置信，规则砍半：{f.get('event_reason','')}")

        if not self.llm_review.configured:
            return approved, audit

        lines = []
        for c, w in planned.items():
            f = findings.get(c, {})
            lines.append(f"{c} 计划{w:.0%} chase={f.get('chase')} event={f.get('event_risk')} "
                         f"conf={f.get('confidence')} 多:{f.get('bull','')} 空:{f.get('bear','')} "
                         f"{f.get('chase_reason','')} {f.get('event_reason','')}")
        user = "\n".join(lines)
        system = (
            "你是风控审核员。对计划权重逐项复核，权衡多空双方理由，只可下调或否决，"
            "不可上调或新增。重点拦两类：追涨杀跌（动量已大涨仍追）、事件驱动"
            "（利好已兑现/公告风险）。输出 JSON：{\"weights\": {code: float}, \"audit\": [str]}。"
            "weights 只含你同意保留（可下调）的代码；audit 逐条写理由，每条 ≤60 字。" + STYLE
        )
        try:
            obj = self.llm_review.chat_json(system, user, required=("weights", "audit"),
                                            max_tokens=4000)
            rev = obj.get("weights") or {}
            # 单调约束：approved ≤ planned，且只能比 planned 更小
            for c, w in rev.items():
                if c in planned:
                    approved[c] = min(float(w), planned[c], self.max_single)
            for a in (obj.get("audit") or []):
                if isinstance(a, str):
                    audit.append(a[:120])
            return approved, audit
        except LLMUnavailable as e:
            logger.info("审核回退规则: {}", e)
            return approved, audit


def _clamp01(x) -> float:
    try:
        return max(0.0, min(1.0, float(x)))
    except (TypeError, ValueError):
        return 0.5
