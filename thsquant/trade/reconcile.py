"""下单对账闭环：成交确认、unknown 显式化、当日三方对账。

HTTP 200 ≠ 成交，提交成功 ≠ 委托还在。本模块把柜台当唯一事实来源：

- confirm_orders  提交后轮询委托状态到终态。柜台查不到合同号的标 **unknown**
  （既不算成功也不算失败——"以为失败实际成功"会导致重复下单，比漏单更贵）。
  超时仍非终态的标 pending，交给盘中兜底（卖单重报 / 废单清理）。
- reconcile_day   每个周期开始时对「台账当日 live 提交 vs 柜台当日委托」做
  对账，输出差异提示。差异不自动处置——手工单是合法的，先审计后动手。

2026-10-13 的教训（卖单挂 35 分钟被兜底撤掉、无人知道）说明：提交之后
没有人盯着委托的余生，就等于没有闭环。

纯函数 + 可注入 client/sleep，可离线测试。
"""

from __future__ import annotations

import time
from datetime import datetime

from loguru import logger

from .models import TERMINAL_ORDER_STATES, Order, Receipt

SIDE_CN = {"buy": "买入", "sell": "卖出"}

# 柜台查无此合同号
UNKNOWN = "unknown"


def is_terminal_status(status: str) -> bool:
    s = (status or "").strip()
    return bool(s) and any(t in s for t in TERMINAL_ORDER_STATES)


def classify(status: str) -> str:
    """把柜台状态原文归成报告用大类。"""
    if status == UNKNOWN:
        return "unknown"
    s = (status or "").strip()
    if "废" in s:
        return "rejected"
    if "部成" in s:
        return "cancelled" if "撤" in s else "pending"   # 部成且剩余还活着=未终态
    if "已成" in s:
        return "filled"
    if "撤" in s:
        return "cancelled"
    return "pending"                                     # 已报/未成/正报/已确认…


def confirm_orders(client, contracts: dict[str, str], timeout: float = 90.0,
                   interval: float = 5.0, sleep=time.sleep) -> dict[str, str]:
    """轮询委托状态直到全部终态或超时。

    contracts: {合同号: 日志标签}。返回 {合同号: 状态}——柜台状态原文，
    或 UNKNOWN（始终查不到）。查询本身失败不判死，继续轮到超时。
    """
    status: dict[str, str] = {}
    deadline = time.monotonic() + timeout
    while True:
        try:
            orders = client.orders()
        except Exception as e:
            logger.warning("成交确认查委托失败: {!r}", e)
            orders = []
        by_no = {o.contract_no: o for o in orders if o.contract_no}
        for c in contracts:
            o = by_no.get(c)
            if o is not None:
                status[c] = (o.status or "").strip() or "已报"
        if all(c in status and is_terminal_status(status[c]) for c in contracts):
            break
        if time.monotonic() >= deadline:
            break
        sleep(interval)
    return {c: status.get(c, UNKNOWN) for c in contracts}


def reconcile_day(trades: list[dict], orders: list[Order], today: str,
                  fills: list[dict] | None = None,
                  suppress_ledger_only: bool = False) -> list[str]:
    """台账当日 live 提交 vs 柜台当日 委托+成交，按 (代码, 方向) 计数对账。

    柜台语义（2026-10-14 实测）：qryChedan 只含活动委托，已成/已撤盘中即消失，
    所以成交要另查 qryChengjiao（fills，原始行）合并计数；收盘清算后两者都会
    清空——盘外调用必须 suppress_ledger_only=True，否则"台账有柜台无"全是误报。

    trades 里 result 必须是 live/live-watch（dry-run 不算提交过）。
    柜台多于台账：手工单、或系统提交后宕机没记上。台账多于柜台（盘中）：
    提交被拒但记了账。都只提示，不自动处置。
    """
    issues: list[str] = []
    ledger: dict[tuple[str, str], int] = {}
    for t in trades:
        if str(t.get("date", "")) != today or t.get("result") not in ("live", "live-watch"):
            continue
        k = (str(t.get("code", "")), SIDE_CN.get(str(t.get("side", "")), str(t.get("side", ""))))
        ledger[k] = ledger.get(k, 0) + 1

    counter: dict[tuple[str, str], int] = {}
    for o in orders:
        k = (o.code, (o.side or "").strip())
        counter[k] = counter.get(k, 0) + 1
    for row in fills or []:
        code = str(row.get("d_2102", ""))
        side = str(row.get("d_2109", "")).strip()
        if not code:
            continue
        k = (code, side if side in ("买入", "卖出") else "*")   # 方向字段未知时按任意方向计
        counter[k] = counter.get(k, 0) + 1

    def _counter_for(code: str, side: str) -> int:
        return counter.get((code, side), 0) + counter.get((code, "*"), 0)

    if not suppress_ledger_only:
        for k, n in sorted(ledger.items()):
            m = _counter_for(*k)
            if m < n:
                issues.append(f"台账今日 {n} 笔 live {k[1]} {k[0]}，柜台委托+成交仅 {m} 笔——疑似提交被拒但已记账，需人工核对")
    for k, n in sorted(counter.items()):
        if k[1] == "*":
            continue
        m = ledger.get(k, 0)
        if m < n:
            issues.append(f"柜台今日 {n} 笔 {k[1]} {k[0]}，台账仅 {m} 笔——手工单或宕机窗口内提交，需人工核对")
    return issues


def has_live_order(orders: list[Order], code: str, side_en: str,
                   within_sec: float = 180.0, now: datetime | None = None) -> Order | None:
    """柜台是否已有该 (代码, 方向) 的活跃委托，且是 within_sec 内刚下的。

    掉线重试前的查重：SessionExpired 可能发生在"柜台已受理、响应没回来"的
    窗口，盲目重发就是双倍下单。只认最近几分钟的单，避免误吞早上还活着的旧单。
    """
    now = now or datetime.now()
    want = SIDE_CN.get(side_en, side_en)
    for o in orders:
        if o.code != code or (o.side or "").strip() != want:
            continue
        if "撤" in (o.status or "") or "废" in (o.status or ""):
            continue
        try:
            t = datetime.strptime(f"{o.date} {o.time}", "%Y%m%d %H:%M:%S")
        except (TypeError, ValueError):
            continue
        if 0 <= (now - t).total_seconds() <= within_sec:
            return o
    return None
