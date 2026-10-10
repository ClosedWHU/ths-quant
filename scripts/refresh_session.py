"""会话保活。建议每个交易日开盘前跑一次（或交给调度器）。

    python scripts/refresh_session.py               # 按需续期（cookie 还新鲜就什么都不做）
    python scripts/refresh_session.py --force       # 强制重新收割
    python scripts/refresh_session.py --check       # 只检查，不续期
    python scripts/refresh_session.py --login       # 强制走账密登录

正常路径是「无头访问交易页 → 收割新 cookie」，不碰密码也不碰滑块：
persistent profile 里的 upass 登录态能活很久，日常只是让 chameleon.js
自己把新的 v 写进 cookie。只有 profile 里的登录态也死了，才回落到账密登录。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

from thsquant.config import load_settings
from thsquant.session.refresh import SessionManager
from thsquant.trade.models import ProtocolError, SessionExpired


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true", help="忽略新鲜度，强制重新收割")
    ap.add_argument("--check", action="store_true", help="只检查会话是否可用，不做任何续期")
    ap.add_argument("--login", action="store_true", help="直接走账密登录，跳过收割档")
    ap.add_argument("--headful", action="store_true", help="登录时用有头浏览器（滑块可手工兜底）")
    ap.add_argument("--school-token", action="store_true", help="顺带换取/刷新大赛平台 token")
    args = ap.parse_args()

    s = load_settings()
    sm = SessionManager(store_path=str(s.store_path),
                        profile_dir=str(s.profile_dir),
                        max_age_h=s.cookie_max_age_h,
                        username=s.username,
                        password=s.password,
                        headless=not args.headful,
                        competition=s.competition,
                        zjzh=s.zjzh)

    logger.info("当前会话: {}", sm.store.summary())

    if args.check:
        c = sm.client()
        ok = c.alive()
        logger.info("交易接口可用={}", ok)
        return 0 if ok else 1

    if args.login:
        rep = sm._relogin()
    else:
        rep = sm.ensure(force=args.force)
    logger.info("保活结果: ok={} action={} detail={}", rep.ok, rep.action, rep.detail)

    if not rep.ok:
        if rep.action in ("profile-dead", "no-credential", "relogin-failed"):
            logger.error("需要人工介入：python scripts/login.py  （去掉 --headless 可手工过验证码）")
        return 1

    if args.school_token:
        if sm.store.access_token:
            sm.refresh_competition_token()
        else:
            sm.check_cookie_info()

    # 续期后立刻验证交易接口，别等下单时才发现
    c = sm.client()
    try:
        if not c.alive():
            logger.error("cookie 已刷新但交易接口仍不可用，可能缺字段或账号未开通模拟盘")
            return 1
        snap = c.snapshot()
    except SessionExpired as e:
        logger.error("会话失效: {}", e)
        return 1
    except ProtocolError as e:
        # 这类错误重登没用，必须停下来看
        logger.error("接口形状变了，不要重试，需要人工核对协议: {}", e)
        return 2

    total = snap.get("equity") or (snap["fund"].available + snap["market_value"])
    logger.info("可用 {:,.2f} | 持仓市值 {:,.2f} | 总资产 {:,.2f} | 持仓 {} 只 | 委托 {} 笔",
                snap["fund"].available, snap["market_value"], total,
                len(snap["positions"]), len(snap["orders"]))
    if not sm.store.gdzh_map and not snap["positions"]:
        logger.warning("未学到股东账号(gdzh)。空仓时无法自动发现，"
                       "请在 .env 填 THS_GDZH_SH/THS_GDZH_SZ，或先手工买 100 股。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
