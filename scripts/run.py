"""低频交易调度器。

一天只醒两次（默认 09:35 开盘分析+交易、14:50 尾盘检查），其余时间睡觉。
信号用**昨日及之前的收盘 bar** 计算、当日执行——杜绝未来函数，也符合低频定位。

    python scripts/run.py --once                 # 跑一个周期（dry-run，不真下单）
    python scripts/run.py --once --live          # 真下单（模拟盘）
    python scripts/run.py --loop                 # 常驻，按时刻表醒
    python scripts/run.py --loop --times 09:35,14:50

每次醒来做：保活 → 快照 → 行情 → 信号 → 风控闸 → 执行 → 写报告。
权益高点记在 var/state.json，供熔断算回撤。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
from loguru import logger

from thsquant.config import load_settings
from thsquant.data.market import MarketData
from thsquant.risk.gate import RiskGate
from thsquant.risk.emergency import WATCH_CLOSE, WATCH_OPEN, compute_emergency, reprice_key
from thsquant.session.refresh import SessionManager
from thsquant.trade.models import Receipt, SessionExpired
from thsquant.trade.reconcile import (UNKNOWN, classify, confirm_orders,
                                      has_live_order, reconcile_day)
from thsquant.strategy.rotation import RotationStrategy
from thsquant.strategy.universe import build_universe, by_code, defensive_codes, risky_codes
from thsquant.strategy.breadth import breadth_from_market
from thsquant.agent.llm import LLM
from thsquant.agent import workflow as agent_wf
from thsquant.agent import memory as agent_mem
from thsquant.agent import retro as agent_retro
from thsquant.agent import decisions as agent_dec
from thsquant.store import ledger
from thsquant.report import builders as report_builders
from thsquant.report.render import save_html as report_save_html

STATE_PATH = Path("var/state.json")
REPORT_DIR = Path("report")
DEFAULT_TIMES = ("09:35", "14:50")


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"peak": 0.0}


def save_state(st: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def is_trading_day(d: datetime) -> bool:
    # 周末一定休市；节假日靠"当天没有新 bar"自然兜底（信号用昨日 bar，无 bar 就不动）
    return d.weekday() < 5


def build_history(md: MarketData, codes: list[str], start: str) -> pd.DataFrame:
    frames = {}
    for c in codes:
        try:
            df = md.daily(c, start=start)
        except Exception as e:
            logger.warning("{} 历史失败: {!r}", c, e)
            continue
        if df is not None and len(df):
            frames[c] = df.set_index("date")["close"]
    return pd.DataFrame(frames).sort_index()


def history_close_time(now: datetime, codes: list[str]) -> datetime:
    if any(len(c.strip()) == 5 and c.strip().isdigit() for c in codes):
        return now.replace(hour=16, minute=10, second=0, microsecond=0)
    return now.replace(hour=15, minute=5, second=0, microsecond=0)


def drop_incomplete_bar(hist: pd.DataFrame, codes: list[str],
                        now: datetime | None = None) -> pd.DataFrame:
    if hist.empty:
        return hist
    now = now or datetime.now()
    last = pd.Timestamp(hist.index[-1])
    if last.date() != now.date():
        return hist
    if now < history_close_time(now, codes):
        return hist.iloc[:-1]
    return hist


def wait_for_available_cash(client, amount: float, timeout: float = 30.0,
                            interval: float = 2.0) -> float:
    deadline = time.monotonic() + timeout
    latest = -1.0
    while True:
        try:
            latest = client.fund().available
        except Exception as e:
            logger.warning("查询可用资金失败: {!r}", e)
            return -1.0
        if latest >= amount:
            return latest
        if time.monotonic() >= deadline:
            return latest
        time.sleep(interval)


def lot_down(shares: float) -> int:
    return int(shares // 100) * 100


def submit_order(sm, client, o):
    """下单；会话失效时强制重绑后重试一次，重试前查重防双发。

    SessionExpired 可能发生在"柜台已受理、响应没回来"的窗口，盲目重发就是
    双倍下单。先找最近 3 分钟内同代码同方向的活跃委托，找到就复用其合同号，
    找不到才重发。返回 (可能已更新的 client, Receipt)。
    """
    def _send(c):
        # 卖单不传价：client 按买一价减两 tick 挂可成交限价（2026-10-13 教训：
        # 按最新价挂的卖单在弱市 35 分钟没成交，被兜底撤单，只成交了买单腿）
        return c.buy(o.code, o.shares, o.price) if o.side == "buy" \
            else c.sell(o.code, o.shares)

    try:
        return client, _send(client)
    except SessionExpired as e:
        logger.warning("下单时会话失效（{}），重绑后重试", e)
        rep = sm.ensure(force=True)
        if not rep.ok:
            return client, Receipt(ok=False, code=-99,
                                   msg=f"会话失效且重绑失败: {rep.action} {rep.detail}", raw={})
        client = sm.client()
        try:
            dup = has_live_order(client.orders(), o.code, o.side)
        except Exception as qe:
            logger.warning("重试前查重失败: {!r}", qe)
            dup = None
        if dup is not None:
            logger.warning("柜台已有活跃委托 {} {}（合同 {}），复用不重发",
                           dup.side, dup.code, dup.contract_no)
            return client, Receipt(ok=True, code=0, contract_no=dup.contract_no,
                                   msg=f"查重拦截重复单，复用合同 {dup.contract_no}", raw={})
        return client, _send(client)


def reconcile_today(client, orders) -> list[str]:
    """台账当日 live 提交 vs 柜台委托+成交。

    柜台 qryChedan 只含活动委托（已成/已撤盘中即消失），成交另查 qryChengjiao；
    收盘清算后两个列表都清空——盘外抑制"台账有柜台无"的单向提示，防误报。
    """
    try:
        td = ledger.load_trades()
        trades = td.to_dict("records") if len(td) else []
    except Exception as e:
        logger.warning("对账读台账失败: {!r}", e)
        return []
    now = datetime.now()
    in_session = now.weekday() < 5 and (9, 25) <= (now.hour, now.minute) <= (15, 5)
    fills = []
    if in_session:
        try:
            fills = client.trades_today()
        except Exception as e:
            logger.warning("对账查成交失败: {!r}", e)
    return reconcile_day(trades, orders, now.strftime("%Y-%m-%d"),
                         fills=fills, suppress_ledger_only=not in_session)


def infer_trade_fees(client, executed: list, cash_before: float) -> dict[int, float]:
    fees = {i: 0.0 for i in range(len(executed))}
    if not executed:
        return fees
    try:
        time.sleep(2.0)
        post = client.snapshot()
    except Exception as e:
        logger.warning("费用回查失败: {!r}", e)
        return fees

    codes = {o.code for o in executed}
    if any(o.cancellable and o.code in codes for o in post["orders"]):
        logger.warning("存在未终态委托，本轮不推断费用")
        return fees

    expected = cash_before
    for o in executed:
        notional = o.shares * o.price
        expected += notional if o.side == "sell" else -notional
    total_fee = expected - post["fund"].available
    if total_fee <= 0:
        return fees

    notionals = [max(o.shares * o.price, 0.0) for o in executed]
    denom = sum(notionals)
    if denom <= 0:
        return fees
    for i, notional in enumerate(notionals):
        fees[i] = total_fee * notional / denom
    return fees


def run_cycle(*, live: bool, times_note: str) -> int:
    s = load_settings()
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    md = MarketData()

    # 1. 保活
    sm = SessionManager(store_path=str(s.store_path), profile_dir=str(s.profile_dir),
                        max_age_h=s.cookie_max_age_h, username=s.username,
                        password=s.password, competition=s.competition, zjzh=s.zjzh)
    rep = sm.ensure()
    if not rep.ok:
        logger.error("会话不可用: {} {}", rep.action, rep.detail)
        return 1
    client = sm.client()

    # 2. 快照
    snap = client.snapshot()
    cash = snap["fund"].available
    positions = snap["positions"]
    equity = snap["equity"]     # 总资产(zzc)，含冻结资金与市值，别用 available+市值

    # 2b. 当日对账：台账 live 提交 vs 柜台委托+成交（差异只提示，人工核对）
    rec_issues = reconcile_today(client, snap["orders"])
    for i in rec_issues:
        logger.warning("对账: {}", i)

    # 3. 行情
    universe = build_universe(include_hk_stocks=bool(s.risk_path("universe", "enable_hk_stocks", default=False)))
    umap = by_code(universe)
    prices: dict[str, float] = {}
    for inst in universe:
        try:
            q = md.quote(inst.code)
            if q and q.price > 0:
                prices[inst.code] = q.price
        except Exception as e:
            logger.debug("行情 {} 失败 {!r}", inst.code, e)
    # 持仓里可能有你手工买的、不在 universe 的标的，也要给价格（用于止损/市值）
    for p in positions:
        if p.code not in prices:
            try:
                q = md.quote(p.code)
                if q and q.price > 0:
                    prices[p.code] = q.price
            except Exception:
                prices[p.code] = p.cost_price

    # 4. 信号（只用已收盘 bar）
    hist = build_history(md, [i.code for i in universe], start="20220101")
    hist = drop_incomplete_bar(hist, [i.code for i in universe])
    strat = RotationStrategy(
        k=int(s.risk_path("strategy", "k", default=3)),
        kd=int(s.risk_path("strategy", "kd", default=2)),
        mom_window=int(s.risk_path("strategy", "mom_window", default=20)),
        skip=int(s.risk_path("strategy", "skip", default=5)),
        risk_ma=int(s.risk_path("strategy", "risk_ma", default=20)),
        defensive_rsi_filter=bool(s.risk_path("strategy", "defensive_rsi_filter", default=False)),
        defensive_top_weight=float(s.risk_path("strategy", "defensive_top_weight", default=0.8)),
        rank_buffer=int(s.risk_path("strategy", "rank_buffer", default=0)),
        dual_momentum=bool(s.risk_path("strategy", "dual_momentum", default=False)),
    )
    if len(hist):
        last_bar = hist.index[-1]
        # held：当前持仓喂给策略做排名滞后缓冲（回测引擎同样传法，实盘回测一致）
        target = strat(last_bar, hist, {"drawdown": 0.0,
                                        "held": [p.code for p in positions if p.balance > 0]})
    else:
        logger.warning("无历史数据，本轮不产生信号")
        target = {}
    logger.info("信号(bar={}): {}", hist.index[-1].date() if len(hist) else "-",
                {k: round(v, 3) for k, v in target.items()})

    # 4b. 市场宽度（同日风控，不依赖历史）
    breadth = breadth_from_market(md)
    block_new = breadth.risky
    logger.info("市场宽度: {}", breadth.describe())

    # 4c. Agent workflow：调研 → 计划 → 审核。安全链单调收缩，LLM 只砍不增。
    def _llm(role: str) -> LLM:
        return LLM(base_url=s.llm_base_url, api_key=s.llm_api_key,
                   model=s.llm_model_for(role))

    # max_single 交给下游 gate 管（gate 才知道防御资产要豁免），workflow 不预截断
    wf = agent_wf.AgentWorkflow(_llm("research"), llm_plan=_llm("plan"),
                                llm_review=_llm("review"))
    approved, audit = target, []
    planned, findings = target, {}
    if target:
        evidence = agent_wf.build_evidence(md, list(target.keys()))
        findings = wf.research(evidence, breadth.describe())
        planned, rationale = wf.plan(target, findings)
        approved, audit = wf.review(planned, findings)
        # 计划/审核产出落盘，供复盘与报告引用
        agent_mem.write_plan(
            f"# 计划 {datetime.now():%Y-%m-%d %H:%M}\n\n" + rationale + "\n\n" +
            "".join(f"- {c} {w:.0%}\n" for c, w in approved.items()))
        theses = "\n".join(f"- {c} {findings.get(c, {}).get('thesis', '')}"
                           for c in approved)
        agent_mem.write_theses(f"# 持仓逻辑 {datetime.now():%Y-%m-%d}\n\n{theses}\n")
    logger.info("审核后权重: {}", {k: round(v, 3) for k, v in approved.items()} or "(空)")

    # 5. 回撤（权益高点记在 state）
    st = load_state()
    peak = max(float(st.get("peak", 0.0)), equity)
    drawdown = equity / peak - 1 if peak > 0 else 0.0

    # 6. 风控闸（agent 输出也必须过这一道，且宽度退潮禁新开仓）
    gate = RiskGate(s.risk, umap)
    gr = gate.evaluate(equity=equity, cash=cash, positions=positions,
                       prices=prices, target_weights=approved, drawdown=drawdown,
                       block_new_buys=block_new)
    logger.info("风控闸: {}", gr.summary())
    for rj in gr.rejections:
        logger.info("  拒绝/缩减: {}", rj)
    for a in audit:
        logger.info("  审核意见: {}", a)

    # 6b. 决策台账：记录安全链每次收缩，T+5 自动结算——否决层质量可量化
    try:
        agent_dec.record(target=target, planned=planned, approved=approved,
                         findings=findings, prices=prices,
                         names={i.code: i.name for i in universe},
                         audit=audit, gate_rejections=gr.rejections)
    except Exception as e:
        logger.warning("决策台账记录失败: {!r}", e)

    # 7. 执行
    executed, failed = [], []
    submitted: list[tuple] = []          # (OrderIntent, Receipt)，供成交确认与台账
    for o in gr.orders:
        if not live:
            logger.info("[dry-run] {} {} {} 股 @ {:.3f}  ({})", o.side, o.code, o.shares, o.price, o.reason)
            executed.append(o)
            continue
        if o.side == "buy" and o.price > 0:
            required = o.shares * o.price * 1.002
            available = wait_for_available_cash(client, required)
            if available >= 0:
                affordable = lot_down(available / (o.price * 1.002))
                if affordable < o.shares:
                    logger.warning("可用资金不足，{} 买入从 {} 股缩到 {} 股", o.code, o.shares, affordable)
                    o.shares = affordable
            if o.shares <= 0:
                logger.error("跳过买入 {}：等待资金后仍不足一手", o.code)
                failed.append((o, None))
                continue
        client, rc = submit_order(sm, client, o)
        if rc.ok:
            executed.append(o)
            submitted.append((o, rc))
            logger.info("已提交 {} {} {} 股 @ {:.3f}: {}", o.side, o.code, o.shares, o.price, rc.msg)
        else:
            failed.append((o, rc))
            logger.error("下单失败 {} {} {} 股: {} {}", o.side, o.code, o.shares, rc.code, rc.msg)

    # 7b. 成交确认：HTTP 200 ≠ 成交。轮询到终态；柜台查不到合同号 = unknown，
    #     既不记成功也不记失败，交给盘中兜底与下一轮对账。
    confirm: dict[int, str] = {}
    if live and submitted:
        contracts = {rc.contract_no: f"{o.side} {o.code} {o.shares} 股"
                     for o, rc in submitted if rc.contract_no}
        st_map = confirm_orders(client, contracts, timeout=90.0) if contracts else {}
        for cno, st in st_map.items():
            logger.info("成交确认 {} [{}]: {}", contracts[cno], cno, st)
        for o, rc in submitted:
            confirm[id(o)] = classify(st_map.get(rc.contract_no, UNKNOWN)) if rc.contract_no else UNKNOWN

    fees = infer_trade_fees(client, executed, cash) if live else {}

    # 8. 更新权益高点 + 台账 + 报告
    st["peak"] = peak
    st["last_run"] = datetime.now().isoformat(timespec="seconds")
    st["last_equity"] = equity
    save_state(st)

    # 台账持久化：权益曲线与成交，供周报/图表回放/次日对账
    ledger.append_equity({"date": datetime.now().strftime("%Y-%m-%d"), "equity": equity,
                          "cash": cash, "market_value": snap["market_value"],
                          "frozen": snap.get("frozen", 0.0), "drawdown": drawdown,
                          "exposure": gr.exposure, "n_positions": len(positions)})
    trade_rows = []
    for i, o in enumerate(executed):
        rc = next((r for oo, r in submitted if oo is o), None)
        trade_rows.append({
            "date": datetime.now().strftime("%Y-%m-%d"), "side": o.side, "code": o.code,
            "shares": o.shares, "price": o.price, "fee": fees.get(i, 0.0), "reason": o.reason,
            "result": "live" if live else "dry-run",
            "contract_no": rc.contract_no if rc else "", "status": confirm.get(id(o), "")})
    ledger.append_trades(trade_rows)

    lines = [
        f"# 运行报告 {datetime.now():%Y-%m-%d %H:%M} ({times_note}, {'LIVE' if live else 'dry-run'})",
        "",
        f"- 权益 **{equity:,.2f}**（现金 {cash:,.2f} + 市值 {snap['market_value']:,.2f}）",
        f"- 历史高点 {peak:,.2f}，当前回撤 {drawdown:.2%}，熔断乘子 ×{gr.multiplier}",
        f"- 信号 bar={hist.index[-1].date() if len(hist) else '-'}: "
        + (", ".join(f"{k} {v:.0%}" for k, v in target.items()) or "(空仓)"),
        f"- 风控闸: {gr.summary()}",
        "",
        "## 指令",
    ]
    STATUS_TAG = {"filled": "✅已成", "cancelled": "🚫已撤", "rejected": "❌废单",
                  "pending": "⏳未终态", "unknown": "❓待核", "": "✅已提交", "dry-run": "✅"}
    for o in gr.orders:
        if o in executed:
            st = confirm.get(id(o), "dry-run" if not live else "")
            tag = STATUS_TAG.get(st, f"✅{st}")
        else:
            tag = "❌失败"
        lines.append(f"- {tag} {o.side} {o.code} {o.shares} 股 @ {o.price:.3f} — {o.reason}")
    if not gr.orders:
        lines.append("- (本轮无指令)")
    if rec_issues:
        lines += ["", "## 对账提示（需人工核对）"] + [f"- {i}" for i in rec_issues]
    lines += ["", "## 持仓"]
    for p in positions:
        lines.append(f"- {p.code} {p.name} 余额{p.balance} 可用{p.available} "
                     f"市值{p.market_value:,.2f} 盈亏{p.pnl_ratio:+.2%}")
    if not positions:
        lines.append("- (空仓)")
    rpt = REPORT_DIR / f"{datetime.now():%Y%m%d-%H%M}.md"
    rpt.write_text("\n".join(lines), encoding="utf-8")
    logger.info("报告 -> {}", rpt)

    # 日报 HTML（调研/计划/审核/复盘总结版 + 图表）
    try:
        html = report_builders.daily_html(
            equity=equity, cash=cash, market_value=snap["market_value"],
            frozen=snap.get("frozen", 0.0), drawdown=drawdown, peak=peak,
            multiplier=gr.multiplier, breadth_desc=breadth.describe(),
            signal=target, approved=approved, audit=audit,
            orders=gr.orders, positions=positions, block_new=block_new)
        hp = report_save_html(html, REPORT_DIR / f"daily-{datetime.now():%Y%m%d}.html")
        logger.info("日报 -> {}", hp)
    except Exception as e:
        logger.warning("日报生成失败: {!r}", e)

    # 9. 复盘：只在有持仓时沉淀教训（空仓无归因对象）
    if positions:
        theses = agent_mem.read_theses()
        results = [
            agent_retro.PositionResult(code=p.code, name=p.name, pnl_ratio=p.pnl_ratio,
                                       thesis=_thesis_for(theses, p.code))
            for p in positions
        ]
        agent_retro.run_retro_and_store(results, _llm("retro"))

    # 9b. 决策结算：满 T+5 交易日的决策补上真实后果，更新否决质量统计
    try:
        n_settled = agent_dec.settle(md)
        if n_settled:
            agent_dec.write_stats()
            logger.info("决策结算 {} 条 -> memory/decision_stats.md", n_settled)
    except Exception as e:
        logger.warning("决策结算失败: {!r}", e)

    return 0 if not failed else 2


def _thesis_for(theses: str, code: str) -> str:
    for line in theses.splitlines():
        if code in line:
            return line.split(code, 1)[1].strip().lstrip("- ").strip()
    return ""


def watch_cycle(live: bool, times_note: str = "watch") -> int:
    """盘中兜底轮询：只做止损/熔断/废单，不追信号、不开新仓。"""
    s = load_settings()
    md = MarketData()
    universe = build_universe(include_hk_stocks=bool(s.risk_path("universe", "enable_hk_stocks", default=False)))
    umap = by_code(universe)

    sm = SessionManager(store_path=str(s.store_path), profile_dir=str(s.profile_dir),
                        max_age_h=s.cookie_max_age_h, username=s.username,
                        password=s.password, competition=s.competition, zjzh=s.zjzh)
    rep = sm.ensure()
    if not rep.ok:
        logger.warning("watch 会话不可用: {} {}", rep.action, rep.detail)
        return 1
    client = sm.client()

    snap = client.snapshot()
    positions = snap["positions"]
    equity = snap["equity"]
    if not positions and not snap["orders"]:
        return 0

    prices: dict[str, float] = {}
    for p in positions:
        try:
            q = md.quote(p.code)
            if q and q.price > 0:
                prices[p.code] = q.price
        except Exception:
            pass

    st = load_state()
    peak = max(float(st.get("peak", 0.0)), equity)
    drawdown = equity / peak - 1 if peak > 0 else 0.0

    # 卖单重报次数按天记账（var/state.json），防止撤了重报→又不成交→无限循环
    today = datetime.now().strftime("%Y%m%d")
    rp = st.get("reprice") or {}
    if rp.get("date") != today:
        rp = {"date": today, "counts": {}}
    counts: dict = rp.setdefault("counts", {})

    em = compute_emergency(positions=positions, prices=prices, equity=equity,
                           drawdown=drawdown, risk=s.risk, universe=umap,
                           orders=snap["orders"], reprice_counts=counts)
    if em.empty:
        return 0

    for r in em.reasons:
        logger.warning("watch 兜底: {}", r)

    def _watch_ledger(code: str, shares: int, price: float, reason: str, rc) -> None:
        """watch 的实盘卖出/重报也进台账——否则次日对账会把它们标成来历不明。"""
        try:
            ledger.append_trades([{
                "date": datetime.now().strftime("%Y-%m-%d"), "side": "sell", "code": code,
                "shares": shares, "price": price, "fee": 0.0, "reason": reason,
                "result": "live-watch", "contract_no": getattr(rc, "contract_no", ""),
                "status": ""}])
        except Exception as e:
            logger.warning("watch 台账写入失败: {!r}", e)

    for o in em.cancels:
        if not live:
            logger.info("[dry-run] watch 撤单 {} {}", o.code, o.contract_no)
            continue
        rc = client.cancel(o)
        logger.info("watch 撤单 {} {}: {}", o.code, o.contract_no, "ok" if rc.ok else rc.msg)

    for o in em.reprices:
        key = reprice_key(o)
        if not live:
            counts[key] = counts.get(key, 0) + 1
            logger.info("[dry-run] watch 重报卖单 {} {} 股（撤 {}）", o.code, o.amount, o.contract_no)
            continue
        rc = client.cancel(o)
        if not rc.ok:
            logger.error("watch 重报撤单失败 {} {}: {} {}", o.code, o.contract_no, rc.code, rc.msg)
            continue
        counts[key] = counts.get(key, 0) + 1
        time.sleep(3)                       # 等撤单解冻到账再重报
        rc = client.sell(o.code, o.amount)  # 不传价：按对手价挂可成交限价
        if not rc.ok:
            time.sleep(5)
            rc = client.sell(o.code, o.amount)
        if rc.ok:
            logger.info("watch 重报卖单已提交 {} {} 股: {}", o.code, o.amount, rc.msg)
            _watch_ledger(o.code, o.amount, o.price, "盘中重报卖单", rc)
        else:
            logger.error("watch 重报卖单失败 {} {}: {} {}", o.code, o.amount, rc.code, rc.msg)

    for o in em.sells:
        if not live:
            logger.info("[dry-run] watch {} {} {} 股 @ {:.3f} ({})", o.side, o.code, o.shares, o.price, o.reason)
            continue
        rc = client.sell(o.code, o.shares)  # 可成交限价，止损/熔断必须出去
        if rc.ok:
            logger.info("watch 已提交 {} {} {} 股: {}", o.side, o.code, o.shares, rc.msg)
            _watch_ledger(o.code, o.shares, o.price, o.reason, rc)
        else:
            logger.error("watch 卖出失败 {} {}: {} {}", o.code, o.shares, rc.code, rc.msg)

    if em.reprices:
        st["reprice"] = rp
        save_state(st)

    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--once", action="store_true", help="只跑一个周期")
    ap.add_argument("--loop", action="store_true", help="常驻按时刻表")
    ap.add_argument("--live", action="store_true", help="真下单（模拟盘）")
    ap.add_argument("--dry", action="store_true", help="强制 dry-run，覆盖 THS_LIVE")
    ap.add_argument("--times", default=",".join(DEFAULT_TIMES), help="唤醒时刻，逗号分隔")
    ap.add_argument("--weekly-time", default="15:30", help="周五收盘后生成周报的时刻")
    args = ap.parse_args()

    # live 总开关：.env 里 THS_LIVE=1 才真下单；--dry 可临时强制回 dry-run。
    # 这样"是否真交易"是一个显式、可见、可随时关掉的开关，而不是靠记得加参数。
    s = load_settings()
    import os
    live = (args.live or os.environ.get("THS_LIVE", "") == "1") and not args.dry
    if live:
        logger.warning("LIVE 模式：将真实提交委托到模拟盘")
    else:
        logger.info("dry-run 模式：只打印指令不下单（.env 设 THS_LIVE=1 或加 --live 开启真交易）")

    times = [t.strip() for t in args.times.split(",") if t.strip()]
    if not args.loop:
        return run_cycle(live=live, times_note="once")

    weekly_time = args.weekly_time
    watch_interval = int(s.risk_path("session", "watch_interval_sec", default=300))
    last_weekly_date = None
    last_cycle_key = None
    logger.info("低频调度启动，交易时刻 {}，盘中兜底每 {}s 轮询，周五周报 {}，模式={}",
                times, watch_interval, weekly_time, "LIVE" if live else "dry-run")
    while True:
        now = datetime.now()
        active_cycle = _active_cycle_time(times, now) if is_trading_day(now) else None
        in_cycle = active_cycle is not None
        wt = _parse_time(weekly_time, now)
        in_weekly = (now.weekday() == 4 and now >= wt and now < wt + timedelta(minutes=30)
                     and last_weekly_date != now.date())
        in_watch = _in_trading_hours(now) and not in_cycle

        if in_cycle:
            cycle_key = (now.date(), active_cycle.strftime("%H:%M"))
            if last_cycle_key != cycle_key:
                last_cycle_key = cycle_key
                try:
                    run_cycle(live=live, times_note="scheduled")
                except Exception as e:
                    logger.exception("周期异常: {!r}", e)
        elif in_weekly:
            try:
                from thsquant.report.weekly import generate_weekly
                generate_weekly(pdf=True)
                last_weekly_date = now.date()
            except Exception as e:
                logger.exception("周报生成异常: {!r}", e)
        elif in_watch:
            try:
                watch_cycle(live=live)
            except Exception as e:
                logger.exception("盘中兜底异常: {!r}", e)

        wake = _next_wake(times, weekly_time, watch_interval, now)
        sleep_s = (wake - datetime.now()).total_seconds()
        logger.info("下次唤醒 {} ({:.1f} 分钟后)", wake, sleep_s / 60)
        time.sleep(max(sleep_s, 5))


def _day_times(times: list[str], now: datetime) -> list[datetime]:
    return [now.replace(hour=int(t.split(':')[0]), minute=int(t.split(':')[1]),
                        second=0, microsecond=0) for t in times]


def _active_cycle_time(times: list[str], now: datetime,
                       window_minutes: int = 30) -> datetime | None:
    for t in _day_times(times, now):
        if t <= now < t + timedelta(minutes=window_minutes):
            return t
    return None


def _parse_time(hhmm: str, now: datetime) -> datetime:
    hh, mm = hhmm.split(':')
    return now.replace(hour=int(hh), minute=int(mm), second=0, microsecond=0)


def _in_trading_hours(now: datetime) -> bool:
    """A 股交易时段（9:30-15:00，含午休；午休行情冻结，轮询无副作用）。"""
    if now.weekday() >= 5:
        return False
    return WATCH_OPEN <= (now.hour, now.minute) < WATCH_CLOSE


def _next_trading_open(now: datetime) -> datetime:
    """下一个交易日开盘时刻（9:30）。"""
    base = now.replace(hour=WATCH_OPEN[0], minute=WATCH_OPEN[1], second=0, microsecond=0)
    if base <= now:
        base += timedelta(days=1)
    while base.weekday() >= 5:
        base += timedelta(days=1)
    return base


def _next_wake(times: list[str], weekly_time: str, watch_interval: int, now: datetime) -> datetime:
    """下一个唤醒点 = min(全周期时刻, 周五周报, 盘中轮询/下个开盘)。"""
    cands = list(_day_times(times, now))
    if now.weekday() == 4:
        cands.append(_parse_time(weekly_time, now))
    if _in_trading_hours(now):
        cands.append(now + timedelta(seconds=watch_interval))
    else:
        cands.append(_next_trading_open(now))
    fut = [c for c in cands if c > now]
    return min(fut) if fut else _next_trading_open(now)


if __name__ == "__main__":
    raise SystemExit(main())
