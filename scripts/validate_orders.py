"""下单链路验证：按 (mkcode, gdzh) 配对挂不可能成交的低价限价单 → 撤单。

mkcode 是 gddm 下拉框 value：'1'=深A '2'=沪A '8'=沪HK '9'=深HK。
gdzh 必须取同一 option 的股东代码串（gddm_map[mkcode]），单发任一个都会报
「此股东帐户不存在」。

买价远低于市价 → 限价买单不可能成交 → 撤掉即无痕（留一条"已撤"记录）。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

from thsquant.config import load_settings
from thsquant.session.refresh import SessionManager

# (code, 安全低价, 候选 mkcode 列表, 说明)
CASES = [
    ("600519", 100.00, ["2"], "沪A股票"),
    ("000001", 5.00, ["1"], "深A股票"),
    ("513130", 0.100, ["2"], "港股ETF(沪)"),
    ("159915", 0.500, ["1"], "创业板ETF(深)"),
    ("00700", 100.00, ["9", "8"], "港股通个股(先深HK后沪HK)"),
]

s = load_settings()
sm = SessionManager(store_path=str(s.store_path), profile_dir=str(s.profile_dir),
                    max_age_h=s.cookie_max_age_h, username=s.username,
                    password=s.password, competition=s.competition, zjzh=s.zjzh)
rep = sm.ensure()
if not rep.ok:
    logger.error("会话不可用: {}", rep.detail)
    raise SystemExit(1)
c = sm.client(with_market=False)
logger.info("gddm_map={}", c.gddm_map)

placed: list[str] = []
results = {}
for code, low, mks, label in CASES:
    done = False
    for mk in mks:
        gd = c.gddm_map.get(mk, "")
        if not gd:
            logger.warning("{} 无 mkcode={} 对应 gdzh，跳过", code, mk)
            continue
        r = c.buy(code, 100, price=low, mkcode=mk, gdzh=gd)
        if r.ok:
            logger.info("✅ {} ({}) mkcode={} gdzh={} 委托已接受: {}", code, label, mk, gd, r.msg)
            placed.append(code)
            results[code] = mk
            done = True
            break
        logger.warning("❌ {} ({}) mkcode={} gdzh={} 被拒: {} {}", code, label, mk, gd, r.code, r.msg)
        time.sleep(1.0)
    if not done:
        results[code] = None
    time.sleep(1.0)

time.sleep(1.5)
logger.info("--- 撤单 ---")
for o in c.orders():
    if o.code in placed and o.cancellable:
        rc = c.cancel(o)
        logger.info("{} 合同{} 撤单 {}", o.code, o.contract_no, "✅" if rc.ok else f"❌ {rc.msg}")
    time.sleep(0.8)

time.sleep(1.0)
left = [o for o in c.orders() if o.code in placed and o.cancellable]
if left:
    logger.error("仍有未撤委托: {}", [(o.code, o.contract_no) for o in left])
    raise SystemExit(1)
logger.info("全部委托已撤净")

ok = [k for k, v in results.items() if v]
bad = [k for k, v in results.items() if not v]
logger.info("=== 验证结论 ===")
logger.info("可用: {}", {k: results[k] for k in ok})
if bad:
    logger.warning("不可用: {}", bad)
logger.info("{}", "下单链路可用，可以 live" if ok else "仍不可用，保持 dry-run")
raise SystemExit(0 if ok else 1)
