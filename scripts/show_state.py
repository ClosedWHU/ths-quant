"""查看账户状态；--cancel-all 撤销全部可撤委托。

    python scripts/show_state.py               # 看状态
    python scripts/show_state.py --cancel-all  # 撤销全部未成交委托
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.config import load_settings
from thsquant.session.refresh import SessionManager

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--cancel-all", action="store_true", help="撤销全部可撤委托")
args = ap.parse_args()

s = load_settings()
sm = SessionManager(store_path=str(s.store_path), profile_dir=str(s.profile_dir),
                    competition=s.competition, zjzh=s.zjzh)
sm.ensure()
c = sm.client()

if args.cancel_all:
    receipts = c.cancel_all()
    if not receipts:
        print("无待撤委托")
    for r in receipts:
        print("撤单:", "ok" if r.ok else f"FAIL {r.code} {r.msg}")
    print("撤单完成，共", len(receipts), "笔")

snap = c.snapshot()
print("总资产 {:,.2f}  可用 {:,.2f}  冻结 {:,.2f}  市值 {:,.2f}".format(
    snap.get("equity", 0), snap["fund"].available, snap.get("frozen", 0), snap["market_value"]))
for o in snap["orders"]:
    print("委托:", o.time, o.code, o.name, o.side, o.amount, "股 @", o.price, o.status, "可撤=", o.cancellable)
for p in snap["positions"]:
    print("持仓:", p.code, p.name, p.balance, p.available)
print("STATE OK")
