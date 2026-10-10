"""一次性登录，收割 cookie。

    python scripts/login.py                 # headful，能看到页面，滑块可手工兜底
    python scripts/login.py --headless      # 无头（profile 里还有登录态时才好用）
    python scripts/login.py --harvest-only  # 不输密码，只用已有 profile 收割

推荐第一次跑 headful：即使自动滑块没解过，你手工拖一下，profile 就记住登录态了，
之后 scripts/refresh_session.py 可以一直无头续期，再也不用碰密码和验证码。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

from thsquant.config import load_settings
from thsquant.session.browser import BrowserSession
from thsquant.session.cookies import CookieStore
from thsquant.session.refresh import SessionManager


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--headless", action="store_true", help="无头模式（默认 headful）")
    ap.add_argument("--harvest-only", action="store_true", help="只用已有 profile 收割，不登录")
    ap.add_argument("--no-school-token", action="store_true", help="跳过大赛平台 token 换取")
    args = ap.parse_args()

    s = load_settings()
    store_path = str(s.store_path)

    if args.harvest_only:
        sm = SessionManager(store_path=store_path, profile_dir=str(s.profile_dir),
                            max_age_h=s.cookie_max_age_h,
                            competition=s.competition, zjzh=s.zjzh)
        rep = sm._reharvest()
        logger.info("harvest-only: ok={} action={} detail={}", rep.ok, rep.action, rep.detail)
        return 0 if rep.ok else 1

    if not s.username or not s.password:
        logger.error("未配置 THS_USERNAME / THS_PASSWORD。请在 .env 里填写，"
                     "或用 --harvest-only 依赖已有浏览器 profile。")
        return 2

    with BrowserSession(profile_dir=s.profile_dir, headless=args.headless) as bs:
        ok = bs.login(s.username, s.password)
        if not ok:
            logger.error("登录失败。截图见 {}", s.shot_dir)
            if args.headless:
                logger.error("建议去掉 --headless 再跑一次，手工过一次验证码。")
            return 1

        # 绑定资金账号。不绑定的话 cgiwt 一律 -1011 资金账号不存在。
        # 一个账号下可能有多个资金账号（个人练习 + 各比赛），按 .env 的关键字选。
        store = CookieStore()
        try:
            info = bs.bind_trade_account(keyword=s.competition, usrid=s.zjzh)
            store.zjzh = info["usrid"]
            store.zjzh_name = info["text"]
            store.gdzh_map = dict(info["gdzh_map"])
            store.gddm_map = dict(info.get("gddm_map") or {})
            logger.info("已绑定资金账号 {} ({}) 股东账号 {} gddm {}",
                        info["usrid"], info["text"], info["gdzh_map"], info.get("gddm_map"))
        except Exception as e:
            logger.warning("绑定资金账号失败: {!r}", e)

        jar = bs.harvest()
        logger.info("收割到 {} 个 cookie", len(jar))
        store.cookies = jar

        if not args.no_school_token:
            acc, ref = bs.harvest_tokens()
            store.access_token, store.refresh_token = acc, ref

        store.save(store_path)
        logger.info("saved -> {}", store_path)
        logger.info("{}", store.summary())

        if store.missing():
            logger.warning("缺少必需 cookie {}，交易接口可能不可用", store.missing())

    # 换取大赛平台 token（读排行榜/收益统计用，下单不需要）
    if not args.no_school_token:
        sm = SessionManager(store_path=store_path, competition=s.competition, zjzh=s.zjzh)
        if sm.check_cookie_info():
            logger.info("大赛平台 token 换取成功")

    # 立刻验证交易接口
    sm = SessionManager(store_path=store_path, competition=s.competition, zjzh=s.zjzh)
    c = sm.client()
    if c.alive():
        snap = c.snapshot()
        logger.info("交易接口可用。可用资金={:.2f} 持仓={}只 委托={}笔",
                    snap["fund"].available, len(snap["positions"]), len(snap["orders"]))
        for p in snap["positions"]:
            logger.info("  {} {} 余额={} 可用={} 市值={:.2f} 盈亏={:.2f}({:.2%})",
                        p.code, p.name, p.balance, p.available, p.market_value, p.pnl, p.pnl_ratio)
        if not sm.store.gdzh_map:
            logger.warning("未学到股东账号(gdzh)。若当前空仓，请在 .env 填 THS_GDZH_SH/THS_GDZH_SZ，"
                           "或先手工买 100 股让系统 learn。")
        return 0

    logger.error("交易接口自检失败，cookie 可能不完整")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
