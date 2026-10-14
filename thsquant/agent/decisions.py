"""决策台账：把安全链的每次收缩记成结构化条目，T+N 自动结算。

LLM 否决层一直是"信它在用"，而不是"证明它有用"。本模块给每个
research→plan→review 决策记账：决策日写下权重收缩链与理由，T+5 个交易日后
用收盘价自动补上标的自身收益与相对基准（510300）的 alpha——砍/否决得对不对，
看它后续是否真的跑输基准。

产出：
- memory/decisions.jsonl   只增不改的决策流水（可审计，课程报告素材）
- memory/decision_stats.md 否决质量统计（砍对了率、平均 alpha、区分度 edge）
- recent_for_prompt()      回灌调研 prompt：让模型看到自己上次判断的真实后果

借鉴 TradingAgents 的 memory settle 机制。alpha 用相对基准而非绝对收益：
熊市里"砍了但还是跌"不算砍错，跑输基准才算。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd
from loguru import logger

MEMORY_DIR = Path("memory")
BENCH = "510300"     # alpha 基准：沪深300ETF
HORIZON = 5          # 结算窗口（交易日）
EPS = 1e-9

_ACTION_CN = {"veto": "否决", "trim": "减仓", "keep": "保留"}


def _path() -> Path:
    MEMORY_DIR.mkdir(parents=True, exist_ok=True)
    return MEMORY_DIR / "decisions.jsonl"


def classify_action(w_signal: float, w_review: float) -> str:
    """按信号权重与审核终权的收缩幅度归类（gate 层收缩另记在 gate 字段）。"""
    if w_signal > EPS and w_review <= EPS:
        return "veto"
    if w_review < w_signal - EPS:
        return "trim"
    return "keep"


def record(*, target: dict, planned: dict, approved: dict,
           findings: dict | None = None, prices: dict | None = None,
           names: dict | None = None, audit: list[str] | None = None,
           gate_rejections: list[str] | None = None,
           date: str | None = None) -> int:
    """每个调仓周期记一次：target(信号)→planned(计划)→approved(审核) 全链。"""
    findings = findings or {}
    prices = prices or {}
    names = names or {}
    audit = audit or []
    gate_rejections = gate_rejections or []
    date = date or datetime.now().strftime("%Y-%m-%d")

    rows = []
    for code in sorted(set(target) | set(approved)):
        ws = float(target.get(code, 0.0))
        wp = float(planned.get(code, ws))
        wr = float(approved.get(code, 0.0))
        f = findings.get(code) or {}
        rows.append({
            "date": date, "code": code, "name": names.get(code, ""),
            "w_signal": round(ws, 4), "w_plan": round(wp, 4), "w_review": round(wr, 4),
            "action": classify_action(ws, wr),
            "reason": next((a for a in audit if code in a), "")[:80],
            "confidence": f.get("confidence"),
            "chase": bool(f.get("chase")), "event_risk": bool(f.get("event_risk")),
            "price": float(prices.get(code, 0.0) or 0.0),
            "gate": [r for r in gate_rejections if code in r][:3],
            "settled": False,
        })
    if not rows:
        return 0
    with _path().open("a", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    return len(rows)


def _load() -> list[dict]:
    p = _path()
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def _save_all(rows: list[dict]) -> None:
    p = _path()
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    p.write_text(text, encoding="utf-8")


def settle(md, *, horizon: int = HORIZON, bench: str = BENCH) -> int:
    """结算满 T+horizon 个交易日的决策，返回本次结算条数。

    用收盘价（不是决策时的实时价）：p0=决策日收盘，p1=之后第 horizon 根收盘。
    价格拿不到的跳过，下轮再试——结算宁可迟到不能算错。
    """
    rows = _load()
    pend = [r for r in rows if not r.get("settled")]
    if not pend:
        return 0

    codes = sorted({r["code"] for r in pend} | {bench})
    series: dict[str, pd.Series] = {}
    for c in codes:
        try:
            df = md.daily(c, start="20200101")
            if df is not None and len(df):
                s = df.set_index(pd.to_datetime(df["date"]))["close"].astype(float)
                series[c] = s[~s.index.duplicated()].sort_index()
        except Exception as e:
            logger.debug("决策结算取价失败 {}: {!r}", c, e)

    n = 0
    for r in rows:
        if r.get("settled"):
            continue
        s = series.get(r["code"])
        if s is None:
            continue
        d0 = pd.Timestamp(r["date"])
        base, after = s[s.index <= d0], s[s.index > d0]
        if len(after) < horizon:
            continue                       # 未满 T+N，下轮再结算
        p0 = float(base.iloc[-1]) if len(base) else float(r.get("price") or 0.0)
        p1 = float(after.iloc[horizon - 1])
        ret = (p1 / p0 - 1.0) if p0 > 0 else None

        b_ret = None
        b = series.get(bench)
        if b is not None and ret is not None:
            bb, ba = b[b.index <= d0], b[b.index > d0]
            if len(bb) and len(ba) >= horizon:
                q0, q1 = float(bb.iloc[-1]), float(ba.iloc[horizon - 1])
                b_ret = (q1 / q0 - 1.0) if q0 > 0 else None

        r["settled"] = True
        r["settle_date"] = str(after.index[horizon - 1].date())
        r["ret"] = None if ret is None else round(ret, 5)
        r["bench_ret"] = None if b_ret is None else round(b_ret, 5)
        r["alpha"] = None if (ret is None or b_ret is None) else round(ret - b_ret, 5)
        a = r["alpha"]
        if a is None:
            r["verdict"] = None
        elif r["action"] in ("veto", "trim"):
            r["verdict"] = "correct" if a < 0 else "wrong"   # 砍掉的跑输基准=砍对
        else:
            r["verdict"] = "correct" if a > 0 else "wrong"   # 保留的跑赢基准=留对
        n += 1

    if n:
        _save_all(rows)
    return n


def stats() -> dict:
    """否决质量统计。edge = keep 平均 alpha − 砍类平均 alpha，>0 说明否决层
    真的挑出了更弱的标的（而不是无差别乱砍）。"""
    rows = [r for r in _load() if r.get("settled") and r.get("alpha") is not None]
    out: dict = {"n_settled": len(rows), "horizon": HORIZON, "bench": BENCH}
    for act in ("veto", "trim", "keep"):
        g = [r for r in rows if r.get("action") == act]
        out[act] = {
            "n": len(g),
            "correct": sum(1 for r in g if r.get("verdict") == "correct"),
            "avg_alpha": round(sum(r["alpha"] for r in g) / len(g), 5) if g else None,
        }
    cut = [r for r in rows if r.get("action") in ("veto", "trim")]
    keep = [r for r in rows if r.get("action") == "keep"]
    out["edge"] = (round(sum(r["alpha"] for r in keep) / len(keep)
                         - sum(r["alpha"] for r in cut) / len(cut), 5)
                   if keep and cut else None)
    return out


def write_stats() -> Path:
    st = stats()
    lines = [f"# 决策质量台账（更新 {datetime.now():%Y-%m-%d %H:%M}）", "",
             f"已结算 {st['n_settled']} 条 · T+{st['horizon']} 交易日 · alpha 基准 {st['bench']}", "",
             "| 动作 | 条数 | 判对 | 平均alpha |", "|---|---|---|---|"]
    for act in ("veto", "trim", "keep"):
        g = st[act]
        aa = "—" if g["avg_alpha"] is None else f"{g['avg_alpha']:+.2%}"
        lines.append(f"| {_ACTION_CN[act]} | {g['n']} | {g['correct']}/{g['n']} | {aa} |")
    edge = "—" if st["edge"] is None else f"{st['edge']:+.2%}"
    lines += ["",
              f"否决层区分度 edge = 保留平均alpha − 砍类平均alpha = **{edge}**。",
              ">0 说明被砍的标的后续确实更弱，否决层在创造价值；<0 说明它在拦错东西，",
              "该回头查 prompt 或干脆降级为纯规则。样本 <10 条时只做参考不下结论。"]
    p = MEMORY_DIR / "decision_stats.md"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def recent_for_prompt(limit: int = 10) -> str:
    """最近已结算的决策，回灌调研 prompt——让模型看到自己判断的真实后果。"""
    rows = [r for r in _load() if r.get("settled") and r.get("alpha") is not None]
    rows.sort(key=lambda r: (r.get("settle_date") or "", r.get("date") or ""), reverse=True)
    lines = []
    for r in rows[:limit]:
        vd = {"correct": "判对", "wrong": "判错"}.get(r.get("verdict") or "", "")
        act = _ACTION_CN.get(r.get("action"), r.get("action", ""))
        line = (f"- {r['date']} {r['code']} {act}"
                f"（{r.get('w_signal', 0):.0%}→{r.get('w_review', 0):.0%}）"
                f"后 {HORIZON} 日 alpha {r['alpha']:+.2%} {vd}")
        if r.get("reason"):
            line += f"｜当时理由: {r['reason'][:40]}"
        lines.append(line)
    return "\n".join(lines)
