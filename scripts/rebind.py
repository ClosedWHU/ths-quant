"""强制重新绑定，dump 股东代码原文 + select/option 真实值，更新 cookies.json。"""
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

from thsquant.config import load_settings
from thsquant.session.browser import BrowserSession
from thsquant.session.cookies import CookieStore

JS_BODY = "() => document.body.innerText.replace(/\\s+/g,' ')"
JS_OPTS = """() => Array.from(document.querySelectorAll('select, select option'))
    .map(e => ({ tag: e.tagName, txt: (e.textContent||'').trim().slice(0,60), val: (e.value||'').slice(0,40) }))"""

s = load_settings()
with BrowserSession(profile_dir=s.profile_dir, headless=True) as bs:
    info = bs.bind_trade_account(keyword=s.competition, usrid=s.zjzh)
    page = bs.page
    body = page.evaluate(JS_BODY)
    m = re.search(r"股东代码[:：]?(.{0,160}?)(?:证券代码|$)", body)
    print("RAW 股东代码:", repr(m.group(1) if m else body[:220]))
    print("parsed gdzh_map:", info["gdzh_map"])
    print("zjzh:", info["usrid"], "fund:", info["fund"])
    opts = page.evaluate(JS_OPTS)
    print("select/options:", opts[:24])

    st = CookieStore.load(str(s.store_path))
    st.gdzh_map = info["gdzh_map"]
    st.gddm_map = info.get("gddm_map") or {}
    st.zjzh = info["usrid"]
    st.zjzh_name = info["text"]
    st.cookies = bs.harvest()
    st.harvested_at = time.time()
    st.save(str(s.store_path))
    print("saved gdzh_map:", st.gdzh_map)
    print("saved gddm_map:", st.gddm_map)
print("REBIND DONE")
