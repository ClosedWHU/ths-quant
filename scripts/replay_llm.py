"""LLM 否决层反事实回放：纯规则 vs 规则+LLM，同一段历史各跑一遍。

回答一个用钱才能回答的问题：**agent 层到底是加分还是减分？**

做法（借鉴 TradingAgents 的 run_backtest 决策网格 + TraderHarness 快照）：
- 取历史调仓日网格（默认近 6 个月每 20 个交易日），每个日期只用当日及之前
  的 bar 构造信号与证据（point-in-time，教训也按日期过滤，杜绝前视）；
- 同一 target 走两条 workflow：AgentWorkflow(None)=纯规则链，
  AgentWorkflow(llm)=规则+LLM 链，产出两组审核终权；
- 用后一段真实收盘价分别计净值，差值就是 LLM 层的边际贡献；
- 被 LLM 砍掉/否决的标的按置信度分桶，统计其后续相对基准的 alpha——
  置信度 0.9 的否决是否真比 0.6 的准（校准）；
- 每次 LLM 调用的完整 prompt+response 落盘 var/replay/snapshots/（可审计）。

断点续跑：结果按日期追加 var/replay/results.jsonl，重跑自动跳过已有日期。

    python scripts/replay_llm.py                    # 近 6 个月，每 20 交易日
    python scripts/replay_llm.py --start 20260101 --every 10
    python scripts/replay_llm.py --max-dates 4      # 控制 LLM 调用量
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd
from loguru import logger

from thsquant.agent import memory as agent_mem
from thsquant.agent.llm import LLM
from thsquant.agent.workflow import AgentWorkflow, Evidence, rule_chase_flag
from thsquant.config import load_settings
from thsquant.data.market import MarketData
from thsquant.strategy.rotation import DEFENSIVE, RISKY, RotationStrategy
from thsquant.strategy.universe import build_universe, by_code

REPLAY_DIR = ROOT / "var" / "replay"
RESULTS = REPLAY_DIR / "results.jsonl"
BENCH = "510300"


# ---------------------------------------------------------------- point-in-time

def build_prices(md: MarketData, codes: list[str], start: str) -> pd.DataFrame:
    frames = {}
    for c in codes:
        df = md.daily(c, start=start)
        if df is not None and len(df):
            frames[c] = df.set_index(pd.to_datetime(df["date"]))["close"]
    return pd.DataFrame(frames).sort_index()


def evidence_at(px: pd.DataFrame, codes: list[str], names: dict, d) -> list[Evidence]:
    """只用 ≤d 的 bar 构造证据。板块涨幅没有可靠历史源，留空（已知局限）。"""
    h = px.loc[:d]
    out = []
    for c in codes:
        if c not in h.columns:
            continue
        s = h[c].dropna()
        if len(s) < 26:
            continue
        price = float(s.iloc[-1])
        ev = Evidence(
            code=c, name=names.get(c, c), price=price,
            pct_chg=float(s.iloc[-1] / s.iloc[-2] - 1) if len(s) >= 2 else 0.0,
            mom20=float(s.iloc[-1] / s.iloc[-21] - 1) if len(s) >= 21 else 0.0,
            mom60=float(s.iloc[-1] / s.iloc[-61] - 1) if len(s) >= 61 else 0.0,
            off_high20=float(s.iloc[-1] / s.iloc[-20:].max() - 1),
            boards=[])
        ev.chase, ev.chase_reason = rule_chase_flag(ev)
        out.append(ev)
    return out


def lessons_as_of(d) -> str:
    """教训按日期前缀过滤到 ≤d——未来的教训不能穿回过去。"""
    cut = pd.Timestamp(d).strftime("%Y-%m-%d")
    lines = [l for l in agent_mem.read_lessons(limit=200).splitlines()
             if l.strip() and l.strip().lstrip("- ").strip()[:10] <= cut]
    return "\n".join(lines[-30:])


def fwd_ret(px: pd.DataFrame, d0, d1, weights: dict) -> float:
    r = 0.0
    for c, w in weights.items():
        s = px[c].dropna() if c in px.columns else None
        if s is None or not len(s):
            continue
        a, b = s.loc[:d0], s.loc[:d1]
        if len(a) and len(b):
            r += w * (float(b.iloc[-1]) / float(a.iloc[-1]) - 1.0)
    return r


def code_fwd(px: pd.DataFrame, code: str, d0, d1) -> float | None:
    if code not in px.columns:
        return None
    s = px[code].dropna()
    a, b = s.loc[:d0], s.loc[:d1]
    if not len(a) or not len(b):
        return None
    return float(b.iloc[-1]) / float(a.iloc[-1]) - 1.0


# ---------------------------------------------------------------- 回放主流程

def load_done() -> set[str]:
    if not RESULTS.exists():
        return set()
    done = set()
    for line in RESULTS.read_text(encoding="utf-8").splitlines():
        try:
            done.add(str(json.loads(line)["date"]))
        except (json.JSONDecodeError, KeyError):
            continue
    return done


def append_result(row: dict) -> None:
    REPLAY_DIR.mkdir(parents=True, exist_ok=True)
    with RESULTS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def replay_date(strat, wf_llm, px, names, d, d_next) -> dict:
    hist = px.loc[:d]
    target = strat(d, hist, {"drawdown": 0.0}) or {}
    # 纯规则臂：不烧 token，直接现场算（AgentWorkflow(None) 的回退链）
    wf_rules = AgentWorkflow(None)
    ev = evidence_at(px, list(target), names, d)
    f_rules = wf_rules.research(ev, "(回放：历史宽度不可得)")
    p_rules, _ = wf_rules.plan(target, f_rules)
    a_rules, _ = wf_rules.review(p_rules, f_rules)
    # LLM 臂：同一份 point-in-time 证据；教训截到当日，结算记录不注入（当时不存在）
    f_llm = wf_llm.research(ev, "(回放：历史宽度不可得)",
                            lessons=lessons_as_of(d), settled="")
    p_llm, _ = wf_llm.plan(target, f_llm)
    a_llm, _ = wf_llm.review(p_llm, f_llm)

    bench = code_fwd(px, BENCH, d, d_next) or 0.0
    cuts = []
    for c in set(a_rules) | set(target):
        wr, wl = float(a_rules.get(c, 0.0)), float(a_llm.get(c, 0.0))
        if wl < wr - 1e-9:
            fr = code_fwd(px, c, d, d_next)
            cuts.append({"code": c, "from": round(wr, 4), "to": round(wl, 4),
                         "conf": (f_llm.get(c) or {}).get("confidence"),
                         "chase": bool((f_llm.get(c) or {}).get("chase")),
                         "fwd_ret": None if fr is None else round(fr, 5),
                         "alpha": None if fr is None else round(fr - bench, 5)})
    return {"date": str(pd.Timestamp(d).date()), "next": str(pd.Timestamp(d_next).date()),
            "target": {c: round(w, 4) for c, w in target.items()},
            "approved_rules": {c: round(w, 4) for c, w in a_rules.items()},
            "approved_llm": {c: round(w, 4) for c, w in a_llm.items()},
            "r_rules": round(fwd_ret(px, d, d_next, a_rules), 6),
            "r_llm": round(fwd_ret(px, d, d_next, a_llm), 6),
            "r_bench": round(bench, 6), "cuts": cuts}


def summarize(rows: list[dict]) -> str:
    if not rows:
        return "(无回放结果)"
    nav_r = nav_l = nav_b = 1.0
    wins = ties = 0
    for r in rows:
        nav_r *= 1 + r["r_rules"]
        nav_l *= 1 + r["r_llm"]
        nav_b *= 1 + r["r_bench"]
        if r["r_llm"] > r["r_rules"] + 1e-9:
            wins += 1
        elif abs(r["r_llm"] - r["r_rules"]) <= 1e-9:
            ties += 1
    buckets = {"<0.4": [], "0.4-0.6": [], ">0.6": []}
    for r in rows:
        for c in r["cuts"]:
            if c["alpha"] is None:
                continue
            conf = c["conf"] if c["conf"] is not None else 0.5
            key = "<0.4" if conf < 0.4 else ("0.4-0.6" if conf <= 0.6 else ">0.6")
            buckets[key].append(c["alpha"])
    lines = [
        f"# LLM 否决层反事实回放（{datetime.now():%Y-%m-%d %H:%M}）",
        "",
        f"回放 {len(rows)} 个调仓日：{rows[0]['date']} → {rows[-1]['next']}",
        "",
        "| 臂 | 期末净值 | 累计收益 |",
        "|---|---|---|",
        f"| 纯规则 | {nav_r:.4f} | {nav_r - 1:+.2%} |",
        f"| 规则+LLM | {nav_l:.4f} | {nav_l - 1:+.2%} |",
        f"| 基准 {BENCH} | {nav_b:.4f} | {nav_b - 1:+.2%} |",
        "",
        f"逐日胜负：LLM 赢 {wins} / 平 {ties} / 输 {len(rows) - wins - ties}",
        "",
        "## 被砍标的的后续 alpha（置信度校准）",
        "",
        "| 置信度桶 | 砍次数 | 平均alpha | 砍对率(alpha<0) |",
        "|---|---|---|---|"]
    for k, v in buckets.items():
        if v:
            hit = sum(1 for a in v if a < 0) / len(v)
            lines.append(f"| {k} | {len(v)} | {sum(v) / len(v):+.2%} | {hit:.0%} |")
        else:
            lines.append(f"| {k} | 0 | — | — |")
    lines += ["",
              "解读：砍对率高 + 平均 alpha 为负 = 否决层真的在拦弱标的；",
              "高置信桶不比低置信桶准 = 模型的 confidence 没有信息量，仅作参考。",
              "已知局限：历史市场宽度与板块涨幅无可靠数据源，回放时留空；",
              "gate/熔断层是确定性代码，两臂相同故不在回放范围内。"]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="", help="回放起点 YYYYMMDD，默认最新 bar 往前 6 个月")
    ap.add_argument("--every", type=int, default=20, help="调仓日间隔（交易日）")
    ap.add_argument("--max-dates", type=int, default=8, help="最多回放几个日期（控 token/时长）")
    ap.add_argument("--fresh", action="store_true", help="忽略断点，全部重跑")
    args = ap.parse_args()

    s = load_settings()
    if not (s.llm_api_key and s.llm_base_url):
        logger.error("未配置 LLM，无法回放（.env 的 LLM_BASE_URL/LLM_API_KEY）")
        return 1

    md = MarketData()
    universe = build_universe(include_hk_stocks=False)
    umap = by_code(universe)
    names = {i.code: i.name for i in universe}
    px = build_prices(md, sorted(set(RISKY + DEFENSIVE)), "20220101")
    if px.empty:
        logger.error("无价格数据")
        return 1

    snap = str(REPLAY_DIR / "snapshots")
    def _llm(role):
        return LLM(base_url=s.llm_base_url, api_key=s.llm_api_key,
                   model=s.llm_model_for(role), snapshot_dir=snap)
    wf_llm = AgentWorkflow(_llm("research"), llm_plan=_llm("plan"), llm_review=_llm("review"))

    def _cfg(key, default):
        return s.risk_path("strategy", key, default=default)
    strat = RotationStrategy(
        k=int(_cfg("k", 3)), kd=int(_cfg("kd", 2)),
        mom_window=int(_cfg("mom_window", 20)), skip=int(_cfg("skip", 5)),
        risk_ma=int(_cfg("risk_ma", 20)),
        defensive_rsi_filter=bool(_cfg("defensive_rsi_filter", False)),
        defensive_top_weight=float(_cfg("defensive_top_weight", 0.8)),
        rank_buffer=int(_cfg("rank_buffer", 0)),
        dual_momentum=bool(_cfg("dual_momentum", False)))

    idx = px.index
    start_i = 0
    if args.start:
        cand = idx[idx >= pd.Timestamp(args.start)]
        start_i = idx.get_loc(cand[0]) if len(cand) else 0
    else:
        start_i = max(0, len(idx) - 6 * 21)          # 约 6 个月
    date_is = list(range(start_i, len(idx) - 1, args.every))[: args.max_dates]

    done = set() if args.fresh else load_done()
    n_new = 0
    for i in date_is:
        d = idx[i]
        d_next = idx[min(i + args.every, len(idx) - 1)]
        key = str(pd.Timestamp(d).date())
        if key in done:
            logger.info("跳过已回放 {}", key)
            continue
        logger.info("回放 {} → {} ...", key, pd.Timestamp(d_next).date())
        try:
            row = replay_date(strat, wf_llm, px, names, d, d_next)
        except Exception as e:
            logger.exception("回放 {} 失败: {!r}", key, e)
            continue
        append_result(row)
        n_new += 1
        logger.info("  规则臂 {:+.2%} vs LLM臂 {:+.2%}（基准 {:+.2%}），砍 {} 个",
                    row["r_rules"], row["r_llm"], row["r_bench"], len(row["cuts"]))

    rows = []
    if RESULTS.exists():
        for line in RESULTS.read_text(encoding="utf-8").splitlines():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    rows.sort(key=lambda r: r["date"])
    summary = summarize(rows)
    REPLAY_DIR.mkdir(parents=True, exist_ok=True)
    (REPLAY_DIR / "summary.md").write_text(summary + "\n", encoding="utf-8")
    print(summary)
    logger.info("新增 {} 个日期，汇总 -> var/replay/summary.md，快照 -> var/replay/snapshots/", n_new)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
