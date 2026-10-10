"""浏览器会话：登录、滑块求解、cookie 收割。

为什么必须有浏览器：upass.10jqka.com.cn 由 Chameleon（瑞数系）动态令牌保护。
未带令牌的请求返回 401 + 一段挑战页（加载 chameleon.js 后 window.location.href
自重定向）。逆 chameleon.js 是数周量级的工程且每次版本升级就作废（线上同时存在
1.7 与 1.13 两个版本）。所以：**登录交给真实浏览器，登录之后的一切走纯 HTTP。**

这里用 Playwright 的 **persistent context**（固定 user-data-dir），upass 的登录态
存在 profile 里可以活很久。于是正常的续期路径是"无头打开交易页 → 收割新 cookie"，
既不碰密码也不碰滑块；只有 profile 里的登录态也死了，才回落到账密登录 + 解滑块。

滑块求解是厂商无关的：截图 → 缺口检测 → 真实鼠标拖动。不解析任何厂商协议。
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

from .slider import detect
from .track import synthesize, validate

PROFILE_DIR = Path("var/browser-profile")
SHOT_DIR = Path("var/shots")

LOGIN_URL = ("https://upass.10jqka.com.cn/login?isIframe=1&redir="
             "https%3A%2F%2Fmoni.10jqka.com.cn%2Fsimulatedstock%2Fmncg_school%2F")
TRADE_PAGE = "https://mncg.10jqka.com.cn/cgiwt/index/index"
SCHOOL_HOME = "https://moni.10jqka.com.cn/simulatedstock/mncg_school/#/home/index"
# 经典模拟炒股平台个人主页。trade.php 入口在这里渲染。
MNCg_HOME = "https://moni.10jqka.com.cn/mncg/"

# 上游 docs/04 §8 的硬限制：单次弹窗最多自动尝试 3 次，失败必须回退手动。
MAX_SLIDER_ATTEMPTS = 3

# upass.10jqka.com.cn 登录页的确定选择器，实测于 2026-10-10 的真实 DOM。
# 几个反直觉的点：
#   * 页面默认停在「短信登录」标签，账密表单是隐藏的，必须先点 #to_account_login
#   * 登录按钮是 <div class="submit_btn">登  录</div>，不是 <button>，
#     所以 button[type=submit] / input[type=submit] 这类通用选择器必然落空
#   * 「7天内免密登录」默认已勾选（checked_con），这对延长 profile 寿命是好事
#   * 图形验证码块在模板里是注释掉的，风控触发时才注入 #account_captcha
UPASS = {
    "panel": "#input_login",
    "tab_account": "#to_account_login",
    "tab_mobile": "#to_mobile_login",
    "uname": "#uname",
    "passwd": "#passwd",
    "submit": "#account_pannel .submit_btn",
    "error": "#account_pannel .error_c, #account_pannel .msg_box, .error_c",
    "agreement_wrap": "#account_agreement_wrap",
    "agreement_box": "#account_agreement_checkbox_con",
    "img_captcha_input": "#account_captcha",
    "img_captcha_img": "#account_pannel .captcha_img, img.img-code",
    "long_login": "#account_pannel .auto_login .check_box_con",
}

# 通用兜底选择器，upass 改版时用
GENERIC_USER = ["input[name=username]", "input[name=uname]", "#username",
                "input[placeholder*=用户名]", "input[placeholder*=账号]"]
GENERIC_PWD = ["input[type=password]", "#password", "#passwd"]
GENERIC_SUBMIT = ["button[type=submit]", "input[type=submit]", "[class*=submit_btn]",
                  "button:has-text('登录')", "a:has-text('登录')"]

# 常见滑块 DOM 特征。命中任意一组就认为出现了滑块，不绑定具体厂商。
# 第一项是同花顺自研的 slicaptcha（captcha.10jqka.com.cn），2026-10 实测于 upass 登录风控。
SLIDER_HINTS = [
    "#slicaptcha", "#slicaptcha-block", ".slicaptcha-box", ".sliderContainer",
    "[class*=slider] canvas", "[class*=slider] img", "[class*=slide] canvas",
    "[id*=captcha] canvas", "[class*=captcha] canvas",
    "[class*=verify] canvas", "[class*=nc_] [class*=bg]", "[class*=geetest] canvas",
    "[class*=dx_c] canvas", "[class*=puzzle]",
]
SLIDER_HANDLES = [
    "#slider", ".sliderContainer .slider",
    "[class*=slider] [class*=handle]", "[class*=slide] [class*=btn]",
    "[class*=nc_iconfont]", "[class*=geetest_btn]", "[class*=drag]",
    "[class*=handler]", "[class*=slide-btn]",
]

# 同花顺 slicaptcha 的确定选择器。它的约定（经典 slicaptcha 插件）：
#   拖动时 slider.left == block.left == moveX（css px，1:1），mouseup 提交 moveX。
#   所以手柄拖多少 css px，拼图就移动多少 css px，无需额外换算。
#   #slicaptcha-icon 是刷新按钮，失败重试时点它拿新题。
SLICAPTCHA = {
    "root": "#slicaptcha",
    "bg": "#slicaptcha-img",
    "block": "#slicaptcha-block",
    "handle": "#slider",
    "refresh": "#slicaptcha-icon",
    "text": "#slicaptcha-text",
}


@dataclass
class SliderOutcome:
    solved: bool
    attempts: int = 0
    reason: str = ""
    shots: list[str] = field(default_factory=list)


def _pw():
    """延迟导入：没装 playwright 也不影响 trade/data/strategy 等模块可用。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError(
            "需要 playwright：pip install playwright\n"
            "已检测到本机 Chrome，用 channel='chrome' 即可，不必下载浏览器。"
        ) from e
    return sync_playwright


class BrowserSession:
    """持久化浏览器会话。"""

    def __init__(self,
                 profile_dir: str | Path = PROFILE_DIR,
                 headless: bool | None = None,
                 channel: str | None = None,
                 executable_path: str = "",
                 no_sandbox: bool | None = None,
                 slow_mo: int = 0,
                 ) -> None:
        # 浏览器配置从环境变量读，Docker 里用 Playwright 自带 Chromium（无 channel）、
        # 且必须以 root 跑需要 --no-sandbox；本地默认用系统 Chrome。
        self.profile_dir = Path(profile_dir)
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        SHOT_DIR.mkdir(parents=True, exist_ok=True)
        self.headless = _env_bool("THS_BROWSER_HEADLESS", True) if headless is None else headless
        self.channel = channel if channel is not None else os.environ.get("THS_BROWSER_CHANNEL", "chrome")
        self.executable_path = executable_path or os.environ.get("THS_BROWSER_EXECUTABLE", "")
        self.no_sandbox = (_env_bool("THS_BROWSER_NO_SANDBOX", False)
                           if no_sandbox is None else no_sandbox)
        self.slow_mo = slow_mo
        self._pw = None
        self._browser = None

    # ---------------------------------------------------------------- 生命周期

    def __enter__(self) -> "BrowserSession":
        self._pw = _pw()().start()
        launch = {
            "user_data_dir": str(self.profile_dir),
            "headless": self.headless,
            "slow_mo": self.slow_mo,
            "viewport": {"width": 1366, "height": 900},
            "locale": "zh-CN",
        }
        if self.channel:
            launch["channel"] = self.channel
        if self.executable_path:
            launch["executable_path"] = self.executable_path
        args = ["--disable-blink-features=AutomationControlled"]
        if self.no_sandbox:
            args.append("--no-sandbox")
        if os.environ.get("THS_BROWSER_NO_SANDBOX") == "1" or self.no_sandbox:
            args.append("--disable-dev-shm-usage")  # Docker /dev/shm 太小会崩
        launch["args"] = args
        self._browser = self._pw.chromium.launch_persistent_context(**launch)
        return self

    def __exit__(self, *exc) -> None:
        try:
            if self._browser:
                self._browser.close()
        finally:
            if self._pw:
                self._pw.stop()
            self._browser = self._pw = None

    @property
    def page(self):
        pages = self._browser.pages
        return pages[0] if pages else self._browser.new_page()

    # ---------------------------------------------------------------- cookie 收割

    def harvest(self) -> dict[str, str]:
        """收割 .10jqka.com.cn 全域 cookie。"""
        cookies = self._browser.cookies(["https://mncg.10jqka.com.cn",
                                         "https://moni.10jqka.com.cn",
                                         "https://upass.10jqka.com.cn"])
        jar = {c["name"]: c["value"] for c in cookies if c.get("value")}
        logger.debug("harvested {} cookies", len(jar))
        return jar

    def harvest_tokens(self) -> tuple[str, str]:
        """从 localStorage 取大赛平台的 accessToken / refreshToken。"""
        try:
            self.page.goto(SCHOOL_HOME, wait_until="domcontentloaded", timeout=30000)
            self.page.wait_for_timeout(1500)
            a = self.page.evaluate("localStorage.getItem('accessToken')") or ""
            r = self.page.evaluate("localStorage.getItem('refreshToken')") or ""
            if a:
                logger.info("harvested competition tokens (access={}B refresh={}B)", len(a), len(r))
            return a, r
        except Exception as e:
            logger.warning("harvest_tokens failed: {!r}", e)
            return "", ""

    # ---------------------------------------------------------------- 资金账号绑定

    def list_trade_entries(self, page=None) -> list[dict]:
        """列出 /mncg/ 上所有 trade.php 交易入口。

        每个资金账号（个人练习 / 各个比赛）各有一条，形如
            trade.php?usrid=120223614&token=bb2e089db8c388d=
        usrid 就是资金账号，token 是一次性绑定令牌。**cgiwt 的会话只有走过这条
        URL 才会绑定到某个资金账号**，否则一律 -1011 资金账号不存在。
        """
        page = page or self.page
        page.goto(MNCg_HOME, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3000)
        raw = page.evaluate(r"""
        () => Array.from(document.querySelectorAll('a'))
            .map(a => ({ text: (a.textContent||'').trim().replace(/\s+/g,' '), href: a.href||'' }))
            .filter(x => x.href.includes('trade.php'))
        """)
        out = []
        seen = set()
        for e in raw:
            m = re.search(r"usrid=(\d+)", e["href"])
            if not m:
                continue
            usrid = m.group(1)
            if usrid in seen:
                continue
            seen.add(usrid)
            tm = re.search(r"token=([^&]+)", e["href"])
            out.append({"text": e["text"], "href": e["href"],
                        "usrid": usrid, "token": tm.group(1) if tm else ""})
        logger.debug("trade entries: {}", [(o["text"], o["usrid"]) for o in out])
        return out

    def bind_trade_account(self, page=None, *, keyword: str = "", usrid: str = "") -> dict:
        """把 cgiwt 会话绑定到指定资金账号，并解析出股东账号。

        keyword 按比赛名匹配（如「珞珈山」），usrid 直接指定资金账号；
        都不给就用第一条。绑定成功后 cgiwt 才会认这个会话。

        返回 {"usrid", "gdzh_map", "fund", "text"}。
        """
        page = page or self.page
        entries = self.list_trade_entries(page)
        if not entries:
            raise RuntimeError("/mncg/ 上没有 trade.php 入口，账号可能未开通任何模拟盘")
        pick = None
        if usrid:
            pick = next((e for e in entries if e["usrid"] == usrid), None)
        if pick is None and keyword:
            pick = next((e for e in entries if keyword in e["text"]), None)
        if pick is None:
            pick = entries[0]
            logger.warning("未匹配到 keyword={!r}/usrid={!r}，回落到第一个入口 {!r}",
                           keyword, usrid, pick["text"])
        logger.info("绑定资金账号 {} ({})", pick["usrid"], pick["text"])

        page.goto(pick["href"], wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(3500)

        zjzh = page.locator(".ui-zjzh").first.inner_text().strip() \
            if page.locator(".ui-zjzh").count() else ""
        fund_txt = page.locator(".ui-dqzc").first.inner_text().strip() \
            if page.locator(".ui-dqzc").count() else ""
        body = page.evaluate("() => document.body.innerText.replace(/\\s+/g,' ')")

        # 股东代码形如「沪A A546729970 深A 00171009627 沪HKA546729970 深HK00171009627」。
        # 沪深是两个不同的号；港股通另有沪HK/深HK 两个通道账号。
        gdzh_map = {}
        for key, pat in (("SH", r"沪A\s*([A-Z0-9]{6,})"),
                         ("SZ", r"深A\s*([0-9]{6,})"),
                         ("HK_SH", r"沪HK\s*([0-9A-Z]{6,})"),
                         ("HK_SZ", r"深HK\s*([0-9A-Z]{6,})")):
            m = re.search(pat, body)
            if m:
                gdzh_map[key] = m.group(1)

        # 关键：柜台要的是 gddm 下拉框的 (value, 股东代码串) 配对，不是单独任一。
        #   value '1'↔深A  '2'↔沪A  '8'↔沪HK  '9'↔深HK  ':'↔北京
        # mkcode=value，gdzh=该 option 文本第二段。qrystock 返回的 mkcode 就是这个 value。
        gddm_map = {}
        # gddm 下拉框的 value↔标签 配对是平台固定的（实测 2026-10）：
        #   '1'=深A  '2'=沪A  '8'=沪HK  '9'=深HK  ':'=北京Ａ股
        # 下拉框本身的 options 是 ajax 填充、时机极不稳（实测时有时无），
        # 所以**用已解析的 gdzh_map 直接构造**，select 抓取只作校验覆盖。
        for value, key in (("1", "SZ"), ("2", "SH"), ("8", "HK_SH"), ("9", "HK_SZ"), (":", "SZ")):
            if gdzh_map.get(key):
                gddm_map[value] = gdzh_map[key]
        try:
            opts = page.evaluate(
                "() => Array.from(document.querySelectorAll('select[name=gddm] option, select option'))"
                ".map(o => ({ v: o.value, t: (o.textContent||'').trim() }))")
        except Exception as e:
            logger.debug("读取 gddm 失败: {!r}", e)
            opts = []
        for o in opts:
            m = re.match(r"^(沪A|深A|沪HK|深HK|北京[ＡA]股)\s*([0-9A-Z]{6,})$",
                         (o.get("t") or "").strip())
            if o.get("v") and m:
                scraped = m.group(2)
                built = gddm_map.get(str(o["v"]))
                if built and built != scraped:
                    logger.warning("gddm value={} 构造值 {} 与页面 {} 不一致，以页面为准",
                                   o["v"], built, scraped)
                gddm_map[str(o["v"])] = scraped
        logger.info("gddm 映射: {}", gddm_map)
        if gddm_map:
            logger.info("gddm 映射: {}", gddm_map)

        fund = None
        try:
            fund = float(fund_txt.replace(",", ""))
        except (TypeError, ValueError):
            pass

        logger.info("绑定完成 zjzh={} 总资产={} gdzh={}", zjzh or pick["usrid"], fund, gdzh_map)
        return {"usrid": zjzh or pick["usrid"], "gdzh_map": gdzh_map,
                "gddm_map": gddm_map, "fund": fund, "text": pick["text"]}

    # ---------------------------------------------------------------- 会话状态

    def is_logged_in(self) -> bool:
        """profile 里是否还留着有效登录态。判定依据是交易页能否拿到 userid cookie。"""
        try:
            self.page.goto(TRADE_PAGE, wait_until="domcontentloaded", timeout=30000)
            self.page.wait_for_timeout(1200)
            jar = self.harvest()
            ok = all(jar.get(k) for k in ("userid", "ticket"))
            logger.info("profile session alive={}", ok)
            return ok
        except Exception as e:
            logger.warning("is_logged_in probe failed: {!r}", e)
            return False

    # ---------------------------------------------------------------- 登录

    def login(self, username: str, password: str, *, auto_slider: bool = True) -> bool:
        """账密登录 upass.10jqka.com.cn。

        流程按实测 DOM 写死：切到「密码登录」标签 → 填 #uname/#passwd →
        处理协议勾选 → 点 div.submit_btn → 读 .error_c 判断结果。

        失败时若 headless 则提示改用 headful 手动兜底：手工过一次验证码，
        profile 会记住登录态（页面默认勾选「7天内免密登录」），
        之后 refresh 就能一直无头续期，不用再碰密码和验证码。
        """
        page = self.page
        logger.info("opening login page")
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=45000)
        page.wait_for_timeout(2500)

        # --- 1. 切到密码登录标签。页面默认停在短信登录，账密表单是隐藏的 ---
        if not self._switch_to_account_tab(page):
            self._shot(page, "login-notab")
            return False

        # --- 2. 填表 ---
        uname_sel = UPASS["uname"] if _visible(page, UPASS["uname"]) else _first_present(page, GENERIC_USER)
        pwd_sel = UPASS["passwd"] if _visible(page, UPASS["passwd"]) else _first_present(page, GENERIC_PWD)
        if not uname_sel or not pwd_sel:
            logger.error("找不到用户名/密码输入框，页面结构可能已变")
            self._shot(page, "login-noform")
            return False

        page.fill(uname_sel, username)
        page.fill(pwd_sel, password)
        page.wait_for_timeout(300)
        logger.info("已填写用户名({} 字符)与密码", len(username))

        # --- 3. 协议勾选（默认 display:none，风控或新规时会出现）---
        self._accept_agreement(page)

        # --- 4. 提交前先看一眼有没有验证码（有些实现是填完才弹）---
        if auto_slider:
            self._handle_captcha(page)

        # --- 5. 点登录。它是 div.submit_btn，不是 button ---
        btn = UPASS["submit"] if _visible(page, UPASS["submit"]) else _first_present(page, GENERIC_SUBMIT)
        if not btn:
            logger.error("找不到登录按钮")
            self._shot(page, "login-nobtn")
            return False
        page.click(btn)
        logger.info("已点击登录，等待跳转")
        page.wait_for_timeout(5000)

        # --- 6. 提交后才触发的风控验证码 ---
        if auto_slider:
            solved = self._handle_captcha(page)
            page.wait_for_timeout(1500)
            # 滑块通过后通常要重新点击登录提交（success 回调不保证自动重发）。
            # 服务器实测：解完滑块不重提，拿不到 userid/ticket。
            if solved and _visible(page, UPASS["submit"]):
                logger.info("滑块已解，重新提交登录")
                page.click(UPASS["submit"])
                page.wait_for_timeout(6000)

        self._shot(page, "after-login")
        err = self._read_error(page)
        if err:
            logger.error("登录页报错: {}", err)

        ok = self.is_logged_in()
        if ok:
            logger.info("登录成功")
        else:
            logger.error("登录失败（{}）", err or "未拿到 userid/ticket cookie")
            if self.headless:
                logger.error("若弹了未知验证码，请去掉 headless 手动过一次，profile 会记住登录态")
        return ok

    # ---------------------------------------------------------------- 登录子步骤

    def _switch_to_account_tab(self, page) -> bool:
        """从「短信登录」切到「密码登录」。"""
        if _visible(page, UPASS["uname"]):
            logger.debug("账密表单已可见，无需切标签")
            return True
        tab = UPASS["tab_account"]
        if not _visible(page, tab):
            logger.warning("{} 不可见，尝试直接找输入框", tab)
            return _visible(page, UPASS["uname"]) or bool(_first_present(page, GENERIC_PWD))
        page.click(tab)
        page.wait_for_timeout(900)
        ok = _visible(page, UPASS["uname"])
        logger.info("切换到密码登录标签: {}", "成功" if ok else "失败")
        return ok

    def _accept_agreement(self, page) -> None:
        """协议勾选框。不勾会导致提交被拦，且报错文案常常很不明显。"""
        try:
            wrap = page.locator(UPASS["agreement_wrap"])
            if not wrap.count() or not wrap.first.is_visible():
                return
            box = page.locator(UPASS["agreement_box"])
            if box.count():
                cls = box.first.get_attribute("class") or ""
                if "checked" not in cls:
                    box.first.click()
                    page.wait_for_timeout(300)
                    logger.info("已勾选用户协议")
        except Exception as e:
            logger.warning("协议勾选处理失败（可能不需要）: {!r}", e)

    def _read_error(self, page) -> str:
        """读登录页的错误提示。诊断失败原因全靠它。

        **必须限定在账密面板内**：upass 把短信登录和账密登录两套表单同时放在 DOM 里，
        各带一个 .error_c。用未限定作用域的 .error_c 会捞到短信面板的残留报错
        （实测捞到过"抱歉，该手机格式错误"），把账密登录的失败原因彻底带偏。
        """
        # 只在账密面板里找。宁可返回空，也不要返回别的面板的错。
        for sel in ("#account_pannel .error_c", "#account_pannel .msg_box",
                    "#account_pannel .warn", "#account_pannel [class*=error]"):
            try:
                loc = page.locator(sel)
                for i in range(min(loc.count(), 4)):
                    t = (loc.nth(i).inner_text() or "").strip()
                    if t and not _is_sms_noise(t):
                        return t
            except Exception:
                continue
        return ""

    def _handle_captcha(self, page) -> bool:
        """识别并处理验证码。返回是否解开了滑块（调用方据此决定是否重新提交登录）。

        upass 有两种形态，必须分开对待：
        1. 字符图形验证码：#account_captcha + //upass.10jqka.com.cn/captcha/build?t=
           模板里注释着，风控触发时注入。这个**不是滑块**，缺口检测器对它无效，
           需要 OCR。这里只负责识别出形态并如实报告，不猜答案。
        2. 滑块：走 solve_slider()。解完后通常要**重新点击登录**提交——
           slicaptcha 的 success 回调不保证自动重发表单（服务器实测就是卡在这）。
        """
        img_in = UPASS["img_captcha_input"]
        if _visible(page, img_in):
            src = ""
            try:
                src = page.locator(UPASS["img_captcha_img"]).first.get_attribute("src") or ""
            except Exception:
                pass
            shot = self._shot(page, "img-captcha")
            logger.warning("出现**字符图形验证码**（不是滑块）：{} 截图={}", src[:90], shot)
            logger.warning("缺口检测器对它无效，需要 OCR 或人工输入。"
                           "headful 模式下请手工填写后回车继续；"
                           "或 pip install ddddocr 后在 _solve_image_captcha() 里接上。")
            if not self.headless:
                self._wait_for_human(page, img_in)
            return False

        if self._slider_present(page):
            out = self.solve_slider(page)
            if out.solved:
                logger.info("滑块已通过（第 {} 次尝试）", out.attempts)
                return True
            logger.warning("滑块未通过：{}", out.reason)
            if not self.headless:
                self._wait_for_human(page, None)
            return False

        logger.debug("未检测到验证码")
        return False

    def _solve_image_captcha(self, png: bytes) -> str:
        """字符验证码 OCR 挂载点。默认不实现——不猜答案比猜错好。

        要接的话：pip install ddddocr，然后
            import ddddocr
            return ddddocr.DdddOcr().classification(png)
        识别率通常 80-95%，配合"失败就刷新重试"够用。
        """
        raise NotImplementedError("字符图形验证码需要 OCR，见方法 docstring")

    def _wait_for_human(self, page, filled_sel: str | None) -> None:
        """headful 模式下等人手工过验证码。

        判据是"验证码元素消失"，而不是等固定秒数——固定超时要么太短要么白等。
        """
        logger.info("等待人工处理验证码（最多 120 秒）…")
        for _ in range(240):
            page.wait_for_timeout(500)
            still = False
            if filled_sel and _visible(page, filled_sel):
                still = True
            if self._slider_present(page):
                still = True
            if not still:
                logger.info("人工处理完成")
                return
        logger.warning("等待人工处理超时")

    # ---------------------------------------------------------------- 滑块

    def _slider_present(self, page) -> bool:
        for sel in SLIDER_HINTS:
            try:
                if page.locator(sel).count() > 0:
                    loc = page.locator(sel).first
                    if loc.is_visible():
                        logger.info("检测到滑块特征: {}", sel)
                        return True
            except Exception:
                continue
        return False

    def solve_slider(self, page) -> SliderOutcome:
        """滑块求解：取图 → 缺口检测 → 真实鼠标拖动。

        失败策略遵循上游 docs/04 §2：服务端拒绝后**不要**在旧图上 ±2/±4px 微调，
        那会导致对旧图重复提交、对新图用旧坐标、触发频率风控。正确做法是刷新拿新图、
        重新识别，最多 3 次，然后回退手动。slicaptcha 的刷新按钮是 #slicaptcha-icon。
        """
        shots: list[str] = []
        last_reason = "未找到滑块元素"
        for attempt in range(1, MAX_SLIDER_ATTEMPTS + 1):
            logger.info("滑块尝试 {}/{}", attempt, MAX_SLIDER_ATTEMPTS)
            view = self._locate_slider(page)
            if view is None:
                last_reason = "背景或手柄元素缺失"
                page.wait_for_timeout(1200)
                continue

            shot = self._shot(page, f"slider-a{attempt}")
            shots.append(shot)

            bg_png, piece_png = self._captcha_images(page, view)
            if bg_png is None or piece_png is None:
                last_reason = "拿不到背景/拼图原图"
                self._refresh_captcha(page, view)
                page.wait_for_timeout(1200)
                continue

            gap = detect(bg_png, piece_png)
            if gap is None or not gap.ok:
                last_reason = "缺口检测返回空"
                self._refresh_captcha(page, view)
                page.wait_for_timeout(1200)
                continue

            box = view["bg"].bounding_box()
            hbox = view["handle"].bounding_box()
            if not box or not hbox:
                last_reason = "元素无 bounding_box（不可见）"
                continue

            # 拖动距离按 显示宽/自然宽 缩放。slicaptcha 的 slider.left 与 block.left
            # 是 1:1 的 css px，所以这里算出的 css 距离可以直接喂鼠标。
            dist = gap.to_drag_distance(display_width=box["width"])
            logger.info("滑块检测 {} -> drag {:.1f} css px (显示宽 {:.0f}/自然宽 {})",
                        gap.diagnostics(), dist, box["width"], gap.bg_width)
            if dist <= 2:
                last_reason = f"拖动距离异常小 ({dist:.1f}px)，疑似检测错误"
                self._refresh_captcha(page, view)
                continue
            max_travel = max(20.0, box["width"] - hbox["width"])
            if dist > max_travel:
                last_reason = f"拖动距离 {dist:.1f} 超出行程 {max_travel:.0f}，疑似检测错误"
                self._refresh_captcha(page, view)
                continue

            # 不做置信度门控：提交错一次浪费一次尝试，跳过它去刷新也浪费一次，
            # 代价相同；门控只会导致低 margin 时永远不出手。
            self._drag(page, hbox, dist)
            page.wait_for_timeout(2500)

            if not self._slider_present(page):
                logger.info("滑块通过（第 {} 次尝试）", attempt)
                return SliderOutcome(True, attempt, "ok", shots)
            last_reason = "拖动后滑块仍在，服务端判定失败"
            # 刷新拿新图，绝不在旧图上重试
            self._refresh_captcha(page, view)
            page.wait_for_timeout(1500)

        return SliderOutcome(False, MAX_SLIDER_ATTEMPTS, last_reason, shots)

    def _refresh_captcha(self, page, view: dict) -> None:
        """失败后换新题。slicaptcha 有显式刷新按钮；没有的就等它自己换。"""
        sel = view.get("refresh")
        if not sel:
            return
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                loc.first.click()
                page.wait_for_timeout(1200)
                logger.debug("已点击刷新验证码")
        except Exception as e:
            logger.debug("刷新验证码失败: {!r}", e)

    def _captcha_images(self, page, view: dict) -> tuple[bytes | None, bytes | None]:
        """取背景与拼图的**原始**图。

        必须走浏览器上下文的请求通道（context.request 共享 cookie jar）：
        captcha.10jqka.com.cn/getImg 对裸 HTTP 客户端返回 403。
        也不能用元素截图——截图会丢掉拼图的 alpha 通道，且拿到的是显示分辨率
        而非自然分辨率，缩放换算会跟着错。
        """
        out = []
        for key in ("bg", "piece"):
            loc = view.get(key)
            src = view.get(f"{key}_src") or ""
            # slicaptcha 的 src 是协议相对的 "//captcha.10jqka.com.cn/..."，
            # 直接喂 APIRequestContext.get 会报 Invalid URL
            if src.startswith("//"):
                src = "https:" + src
            raw = None
            if src and not src.startswith("data:"):
                try:
                    resp = self._browser.request.get(src)
                    if resp.status == 200:
                        raw = resp.body()
                    else:
                        logger.warning("拉取 {} 失败 http={}", src[:70], resp.status)
                except Exception as e:
                    logger.warning("拉取 {} 异常 {!r}", src[:70], e)
            elif src.startswith("data:"):
                import base64
                try:
                    raw = base64.b64decode(src.split(",", 1)[1])
                except Exception:
                    raw = None
            if raw is None and loc is not None:
                # 兜底：元素截图。会丢 alpha，仅当拿不到原图时用
                try:
                    raw = loc.screenshot()
                    logger.warning("{} 用了元素截图兜底（alpha 可能丢失）", key)
                except Exception as e:
                    logger.warning("{} 截图也失败 {!r}", key, e)
            out.append(raw)
        return out[0], out[1]

    def _locate_slider(self, page) -> dict | None:
        """定位滑块三要素。优先同花顺 slicaptcha 的确定选择器，否则通用探测。

        返回 dict：bg / piece / handle 三个 locator，外加 *_src 与 refresh 选择器。
        """
        if _visible(page, SLICAPTCHA["bg"]):
            bg = page.locator(SLICAPTCHA["bg"]).first
            piece = page.locator(SLICAPTCHA["block"]).first
            handle = page.locator(SLICAPTCHA["handle"]).first
            if not handle.count() or not handle.is_visible():
                return None
            return {
                "vendor": "slicaptcha",
                "bg": bg,
                "piece": piece if piece.count() else None,
                "handle": handle,
                "bg_src": bg.get_attribute("src") or "",
                "piece_src": (piece.get_attribute("src") or "") if piece.count() else "",
                "refresh": SLICAPTCHA["refresh"],
            }

        # 通用兜底：任意厂商
        bg = None
        for sel in SLIDER_HINTS:
            try:
                loc = page.locator(sel)
                if loc.count() and loc.first.is_visible():
                    bg = loc.first
                    break
            except Exception:
                continue
        if bg is None:
            return None

        piece = None
        for sel in ("[class*=piece] img", "[class*=block] img", "[class*=block] canvas",
                    "[class*=puzzle] img", "[class*=jigsaw]", "[class*=cutout]",
                    "img[src^='data:']"):
            try:
                loc = page.locator(sel)
                if loc.count() and loc.first.is_visible():
                    piece = loc.first
                    break
            except Exception:
                continue

        handle = None
        for sel in SLIDER_HANDLES:
            try:
                loc = page.locator(sel)
                if loc.count() and loc.first.is_visible():
                    handle = loc.first
                    break
            except Exception:
                continue
        if handle is None:
            return None
        return {
            "vendor": "generic",
            "bg": bg,
            "piece": piece,
            "handle": handle,
            "bg_src": (bg.get_attribute("src") or "") if piece is None else "",
            "piece_src": (piece.get_attribute("src") or "") if piece is not None else "",
            "refresh": None,
        }

    def _drag(self, page, hbox: dict, distance: float) -> None:
        """用合成轨迹驱动真实鼠标。

        docs/04 §4：起点必须是手柄中心的真实坐标，第一个点 dt=0。
        """
        sx = hbox["x"] + hbox["width"] / 2
        sy = hbox["y"] + hbox["height"] / 2
        pts = synthesize(distance)
        bad = validate(pts, distance)
        if bad:
            logger.warning("轨迹自检未通过: {}", bad)

        page.mouse.move(sx, sy)
        page.mouse.down()
        try:
            prev_t = 0
            for p in pts:
                delay = p.dt - prev_t
                if delay > 0:
                    page.wait_for_timeout(min(delay, 60))
                prev_t = p.dt
                page.mouse.move(sx + p.dx, sy + p.dy)
        finally:
            page.mouse.up()

    # ---------------------------------------------------------------- 工具

    def _shot(self, page, tag: str) -> str:
        p = SHOT_DIR / f"{int(time.time())}-{tag}.png"
        try:
            page.screenshot(path=str(p), full_page=False)
        except Exception as e:
            logger.debug("screenshot {} failed: {!r}", tag, e)
            return ""
        return str(p)


def _first_present(page, selectors: list[str]) -> str | None:
    for sel in selectors:
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                return sel
        except Exception:
            continue
    return None


def _env_bool(key: str, default: bool) -> bool:
    v = os.environ.get(key)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def _visible(page, sel: str) -> bool:
    """元素存在且可见。

    必须判可见而不能只判存在：upass 登录页把账密表单和短信表单同时放在 DOM 里，
    只有一组是可见的。只判 count() 会把隐藏的 #uname 当成可用字段，
    或者反过来把手机号框当成用户名框填。
    """
    try:
        loc = page.locator(sel)
        return bool(loc.count()) and loc.first.is_visible()
    except Exception:
        return False


# 短信面板的残留报错。账密登录时看到这些要忽略，否则会误诊失败原因。
_SMS_NOISE = ("手机格式", "手机号格式", "短信验证码", "验证码错误，请重新输入",
              "请先获取验证码", "手机号不能为空")


def _is_sms_noise(text: str) -> bool:
    return any(k in text for k in _SMS_NOISE)
