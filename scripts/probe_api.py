"""接口自检。不需要账号也能跑一半。

    python scripts/probe_api.py            # 匿名探测：确认协议与端点存活
    python scripts/probe_api.py --auth     # 带 cookie：拉全套快照

匿名探测的预期结果是 `-1011 资金账号不存在`——这是**好消息**，说明：
  * 端点活着、协议未变
  * 纯 cookie 鉴权，没有签名/token/WAF 参与
  * 返回是结构化 JSON，可以直接解析

如果哪天返回变成 HTML 或 401，说明同花顺上了 WAF，执行层要重新评估。
这个脚本因此也是系统的"协议哨兵"，建议放进每日调度开头。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from loguru import logger

from thsquant.trade.client import (BASE, EP_CANCEL, EP_QRYSTOCK, EP_QUERY,
                                   EP_TRADE, PAGE_INDEX)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36")

# 期望的匿名返回。-1011 = 协议正常但没登录。
EXPECTED_ANON = -1011


def probe_anon() -> int:
    h = {"User-Agent": UA, "Origin": BASE, "Referer": PAGE_INDEX,
         "X-Requested-With": "XMLHttpRequest",
         "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}
    cases = [
        ("查资金", EP_QUERY, {"type": "cmd_wt_mairu", "updateClass": "qryzijin|"}),
        ("查持仓", EP_QUERY, {"type": "cmd_wt_mairu", "updateClass": "qryzijin|qryChicang|"}),
        ("查委托", EP_QUERY, {"type": "cmd_qu_chedan", "updateClass": "qryzijin|qryChedan|"}),
        ("下单口", EP_TRADE, {"type": "cmd_wt_mairu"}),
        ("撤单口", EP_CANCEL, {"htbh": "0", "wtrq": "0"}),
        ("查行情", EP_QRYSTOCK, {"type": "cmd_wt_mairu", "stockcode": "600519"}),
    ]
    bad = 0
    for label, url, data in cases:
        try:
            r = requests.post(url, data=data, headers=h, timeout=15)
        except Exception as e:
            logger.error("{:<6} 请求异常 {!r}", label, e)
            bad += 1
            continue
        ct = r.headers.get("Content-Type", "")
        body = r.text.strip()
        is_json = body.startswith("{")
        waf = ("chameleon" in body) or (r.status_code == 401)
        code = None
        if is_json:
            try:
                code = r.json().get("errorcode")
            except ValueError:
                pass
        verdict = "OK " if (is_json and not waf) else "!! "
        if not is_json or waf:
            bad += 1
        logger.info("{}{:<6} http={} json={} waf={} errorcode={} ct={}",
                    verdict, label, r.status_code, is_json, waf, code, ct[:40])
        if is_json:
            logger.debug("   body={}", body[:200])
        else:
            logger.warning("   非 JSON 响应，前 200 字符：{}", body[:200])

    logger.info("匿名探测：{}/{} 端点协议正常", len(cases) - bad, len(cases))
    return 0 if bad == 0 else 1


def probe_auth() -> int:
    from thsquant.config import load_settings
    from thsquant.session.refresh import SessionManager

    s = load_settings()
    sm = SessionManager(store_path=str(s.store_path), profile_dir=str(s.profile_dir),
                        max_age_h=s.cookie_max_age_h,
                        username=s.username, password=s.password)
    rep = sm.ensure()
    logger.info("会话保活: ok={} action={} detail={}", rep.ok, rep.action, rep.detail)
    if not rep.ok:
        logger.error("会话不可用，先跑 scripts/login.py")
        return 1

    c = sm.client()
    snap = c.snapshot()
    f, pos, orders = snap["fund"], snap["positions"], snap["orders"]
    total = snap.get("equity") or (f.available + snap["market_value"])
    logger.info("可用资金 {:>14,.2f}", f.available)
    logger.info("持仓市值 {:>14,.2f}", snap["market_value"])
    logger.info("总资产   {:>14,.2f}", total)
    logger.info("股东账号 {}", sm.store.gdzh_map or sm.store.gdzh or "(未知)")
    if pos:
        logger.info("--- 持仓 {} 只 ---", len(pos))
        for p in pos:
            logger.info("  {} {:<8} 余额={:>6} 可用={:>6} 市值={:>12,.2f} 盈亏={:>10,.2f} ({:>7.2%})",
                        p.code, p.name, p.balance, p.available, p.market_value, p.pnl, p.pnl_ratio)
    if orders:
        logger.info("--- 委托 {} 笔 ---", len(orders))
        for o in orders:
            logger.info("  {} {} {} {}股 @{:.2f} 状态={} 可撤={}",
                        o.time, o.code, o.name, o.side, o.amount, o.price, o.status, o.cancellable)

    # 行情口单测
    try:
        q = c.quote("600519")
        logger.info("行情自检 600519 现价={:.2f} 可买={} mkcode={} 买一={}/{}",
                    q.price, q.can_buy, q.mkcode,
                    q.bid_prices[0] if q.bid_prices else "-",
                    q.bid_volumes[0] if q.bid_volumes else "-")
    except Exception as e:
        logger.error("行情自检失败: {!r}", e)
        return 1
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--auth", action="store_true", help="带 cookie 拉真实快照")
    args = ap.parse_args()
    rc = probe_anon()
    if args.auth:
        rc |= probe_auth()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
