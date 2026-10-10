import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from thsquant.config import load_settings
from thsquant.session.refresh import SessionManager

s = load_settings()
sm = SessionManager(store_path=str(s.store_path), profile_dir=str(s.profile_dir),
                    competition=s.competition, zjzh=s.zjzh)
sm.ensure()
c = sm.client()
snap = c.snapshot()
print("总资产 {:,.2f}  可用 {:,.2f}  冻结 {:,.2f}  市值 {:,.2f}".format(
    snap.get("equity", 0), snap["fund"].available, snap.get("frozen", 0), snap["market_value"]))
for o in snap["orders"]:
    print("委托:", o.time, o.code, o.name, o.side, o.amount, "股 @", o.price, o.status, "可撤=", o.cancellable)
for p in snap["positions"]:
    print("持仓:", p.code, p.name, p.balance, p.available)
print("STATE OK")
