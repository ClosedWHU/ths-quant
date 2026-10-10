"""headless 全链路验证：只用无头浏览器完成 绑定资金账号 + 收割 cookie + 生成 PDF。

不触发登录（避免再解滑块），只验证"服务器上无显示环境下能跑的那部分"。
若失败，说明 headless 链路有缺口，Docker 里也跑不起来。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

from thsquant.config import load_settings
from thsquant.report.render import html_to_pdf
from thsquant.session.browser import BrowserSession
from thsquant.session.cookies import CookieStore
import time

s = load_settings()
import os
logger.info("channel={!r} headless={} no_sandbox={}",
            os.environ.get("THS_BROWSER_CHANNEL", "chrome"),
            os.environ.get("THS_BROWSER_HEADLESS", "1"),
            os.environ.get("THS_BROWSER_NO_SANDBOX", "0"))

# 1. headless 绑定 + 收割
with BrowserSession(profile_dir=s.profile_dir) as bs:
    info = bs.bind_trade_account(keyword=s.competition, usrid=s.zjzh)
    jar = bs.harvest()
    logger.info("headless 绑定 OK: zjzh={} gdzh={} cookies={}",
                info["usrid"], info.get("gdzh_map"), len(jar))
    st = CookieStore.load(str(s.store_path))
    st.gdzh_map = info["gdzh_map"]
    st.gddm_map = info.get("gddm_map") or {}
    st.zjzh = info["usrid"]
    st.zjzh_name = info["text"]
    st.cookies = jar
    st.harvested_at = time.time()
    st.save(str(s.store_path))

# 2. headless PDF
html = "<html><body><h1>headless test</h1><p>无头 PDF 生成验证</p></body></html>"
p = html_to_pdf(html, "var/_headless_test.pdf")
logger.info("headless PDF OK: {} ({}B)", p, p.stat().st_size)
Path("var/_headless_test.pdf").unlink(missing_ok=True)

logger.info("HEADLESS VERIFY DONE")
