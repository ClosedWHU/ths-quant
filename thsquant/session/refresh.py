"""会话保活。

系统里有**两套互不相干的凭据**，必须分别续：

1. 交易 cookie（mncg.10jqka.com.cn/cgiwt/*）
   ticket / user / userid / PHPSESSID / v。纯 cookie 鉴权，无签名。
   其中 v 是 Chameleon 动态算出来的，所以续期方式是「用浏览器重新访问一次交易页」，
   让 chameleon.js 自己把新 v 写进 cookie —— 比逆向它便宜得多。

2. 大赛平台 token（moni.10jqka.com.cn/simulation-competition/*）
   accessToken / refreshToken，走请求头 competitionAccessToken，响应码 333 = 过期。
   排行榜、持仓记录、收益统计走这套。下单不走它。

保活策略按代价从低到高：

    cookie 还新鲜   → 什么都不做
    cookie 变旧     → 无头访问交易页收割新 cookie（不碰密码、不碰滑块）
    profile 登录态死 → 账密登录（可能触发滑块，自动解）
    滑块解不过      → headful 手动一次，profile 记住，回到上一档

关键设计：**正常情况下永远走不到滑块那一步**。persistent profile 里的 upass 登录态
能活很久，日常只是无头访问一次页面收割 cookie。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import requests
from loguru import logger

from ..trade.client import ThsClient
from ..trade.models import SessionExpired
from .cookies import CookieStore

SCHOOL_API = "https://moni.10jqka.com.cn/simulation-competition"
EP_CHECK_COOKIE = f"{SCHOOL_API}/login/checkCookieInfo"
EP_REFRESH_TOKEN = f"{SCHOOL_API}/login/refreshToken"

CODE_TOKEN_EXPIRED = 333
STORE_PATH = "var/cookies.json"


@dataclass
class KeepAliveReport:
    ok: bool
    action: str
    detail: str = ""


class SessionManager:
    """持有 cookie 与客户端，负责让它们一直可用。"""

    def __init__(self,
                 store_path: str = STORE_PATH,
                 max_age_h: float = 6.0,
                 username: str = "",
                 password: str = "",
                 headless: bool = True,
                 profile_dir: str = "var/browser-profile",
                 competition: str = "",
                 zjzh: str = "",
                 ) -> None:
        self.store_path = store_path
        self.max_age_h = max_age_h
        self.username = username
        self.password = password
        self.headless = headless
        self.profile_dir = profile_dir
        self.competition = competition
        self.zjzh = zjzh
        self.store = CookieStore.load(store_path)

    # ---------------------------------------------------------------- 客户端

    def client(self, *, with_market: bool = True, **kw) -> ThsClient:
        """按当前 cookie 造一个交易客户端。cookie 变了要重新调。

        默认注入行情 price_source：柜台 qrystock 对部分标的返回 -99（按股票禁用），
        下单价格必须从外部行情拿。不想要就传 with_market=False。
        """
        if with_market and "price_source" not in kw:
            try:
                from ..data.market import MarketData
                kw["price_source"] = MarketData().price
            except Exception as e:
                logger.warning("行情层不可用，price_source 未注入: {!r}", e)
        return ThsClient(cookies=self.store.cookies,
                         gdzh=self.store.gdzh,
                         gdzh_map=self.store.gdzh_map,
                         gddm_map=self.store.gddm_map,
                         **kw)

    # ---------------------------------------------------------------- 保活

    def ensure(self, *, force: bool = False) -> KeepAliveReport:
        """保证会话可用。调度器每轮开盘前调一次。"""
        if not force and self.store.usable() and not self.store.stale(self.max_age_h):
            # cookie 新鲜不等于服务器端资金账号绑定还活着：trade.php 的绑定是
            # 短时效的，会独立过期（表现为 -1011 资金账号不存在）。所以新鲜分支
            # 也实际探一次资金查询，绑定死了就强制重新绑定。
            try:
                self.client(with_market=False).fund()
                return KeepAliveReport(True, "fresh", self.store.summary())
            except SessionExpired:
                logger.warning("cookie 新鲜但资金账号绑定已过期，强制重新绑定")
            except Exception as e:
                logger.warning("会话探活异常，按失效处理: {!r}", e)

        if not self.store.usable():
            logger.warning("cookie 缺少必需字段 {}，需要浏览器介入", self.store.missing())

        # 第一档：profile 里还有登录态，无头访问交易页收割即可
        report = self._reharvest()
        if report.ok:
            return report

        # 第二档：账密登录
        if self.username and self.password:
            report = self._relogin()
            if report.ok:
                return report
            return report

        return KeepAliveReport(False, "no-credential",
                               "cookie 已失效且未配置账号密码。请跑 scripts/login.py（headful）手工登录一次。")

    def _reharvest(self) -> KeepAliveReport:
        try:
            from .browser import BrowserSession
        except Exception as e:
            return KeepAliveReport(False, "no-playwright", repr(e))

        try:
            with BrowserSession(profile_dir=self.profile_dir, headless=True) as bs:
                if not bs.is_logged_in():
                    return KeepAliveReport(False, "profile-dead", "浏览器 profile 里的登录态已失效")

                # 关键一步：绑定资金账号。cgiwt 的会话只有走过
                # trade.php?usrid=&token= 才绑定到某个资金账号，否则一律 -1011。
                # 一个账号下可能有多个资金账号（个人练习 + 各比赛），必须选对。
                try:
                    info = bs.bind_trade_account(keyword=self.competition, usrid=self.zjzh)
                    self.store.zjzh = info["usrid"]
                    self.store.zjzh_name = info["text"]
                    if info["gdzh_map"]:
                        self.store.gdzh_map = {**self.store.gdzh_map, **info["gdzh_map"]}
                    if info.get("gddm_map"):
                        self.store.gddm_map = {**self.store.gddm_map, **info["gddm_map"]}
                except Exception as e:
                    logger.warning("绑定资金账号失败（cookie 仍会更新，但交易可能 -1011）: {!r}", e)

                jar = bs.harvest()
                if not all(jar.get(k) for k in ("userid", "ticket")):
                    return KeepAliveReport(False, "harvest-incomplete", f"收割到 {len(jar)} 个 cookie 但缺关键字段")
                self.store.cookies = jar
                self.store.harvested_at = time.time()
                acc, ref = bs.harvest_tokens()
                if acc:
                    self.store.access_token, self.store.refresh_token = acc, ref
                self.store.save(self.store_path)
                return KeepAliveReport(True, "reharvest", self.store.summary())
        except Exception as e:
            logger.error("reharvest failed: {!r}", e)
            return KeepAliveReport(False, "reharvest-error", repr(e))

    def _relogin(self) -> KeepAliveReport:
        from .browser import BrowserSession

        for headless in ([True, False] if not self.headless else [True]):
            try:
                with BrowserSession(profile_dir=self.profile_dir, headless=headless) as bs:
                    ok = bs.login(self.username, self.password)
                    if not ok:
                        continue
                    # 登录只是拿到 cookie；交易还必须绑定资金账号（trade.php），
                    # 否则查资金照样 -1011。_reharvest 有这步，_relogin 之前漏了。
                    try:
                        info = bs.bind_trade_account(keyword=self.competition, usrid=self.zjzh)
                        self.store.zjzh = info["usrid"]
                        self.store.zjzh_name = info["text"]
                        if info["gdzh_map"]:
                            self.store.gdzh_map = {**self.store.gdzh_map, **info["gdzh_map"]}
                        if info.get("gddm_map"):
                            self.store.gddm_map = {**self.store.gddm_map, **info["gddm_map"]}
                    except Exception as e:
                        logger.warning("绑定资金账号失败: {!r}", e)

                    self.store.cookies = bs.harvest()
                    self.store.harvested_at = time.time()
                    acc, ref = bs.harvest_tokens()
                    if acc:
                        self.store.access_token, self.store.refresh_token = acc, ref
                    self.store.save(self.store_path)
                    return KeepAliveReport(True, f"relogin(headless={headless})", self.store.summary())
            except Exception as e:
                logger.error("relogin(headless={}) failed: {!r}", headless, e)
        return KeepAliveReport(False, "relogin-failed", "账密登录未成功，检查账号密码或手工登录一次")

    # ---------------------------------------------------------------- 大赛平台 token

    def refresh_competition_token(self) -> bool:
        """刷新大赛平台 accessToken。只在需要读排行榜/收益统计时才用得到。"""
        if not self.store.refresh_token:
            logger.debug("无 refreshToken，跳过大赛平台续期")
            return False
        try:
            r = requests.post(EP_REFRESH_TOKEN,
                              json={"refreshToken": self.store.refresh_token},
                              headers=self._school_headers(),
                              timeout=15)
            j = r.json()
        except Exception as e:
            logger.warning("refreshToken 请求失败: {!r}", e)
            return False

        if j.get("code") == CODE_TOKEN_EXPIRED:
            logger.warning("refreshToken 也过期了，需要重新登录")
            self.store.access_token = self.store.refresh_token = ""
            self.store.save(self.store_path)
            return False

        new_acc = r.headers.get("accesstoken") or ""
        new_ref = r.headers.get("refreshtoken") or ""
        if new_acc:
            self.store.access_token = new_acc
        if new_ref:
            self.store.refresh_token = new_ref
        if new_acc or new_ref:
            self.store.save(self.store_path)
            logger.info("大赛平台 token 已续期")
            return True
        logger.debug("refreshToken 返回 {} 但未带新 token 头", j.get("code"))
        return False

    def check_cookie_info(self) -> bool:
        """用交易 cookie 换大赛平台 token（对应 SPA 的 checkCookieInfo）。

        成功后 accesstoken / refreshtoken 在**响应头**里，不在 body —— 这点很容易看漏。
        """
        c = self.store.cookies
        need = ("ticket", "u_name", "user", "userid")
        if not all(c.get(k) for k in need):
            logger.warning("checkCookieInfo 缺字段: {}", [k for k in need if not c.get(k)])
            return False
        try:
            r = requests.post(EP_CHECK_COOKIE,
                              json={"ticket": c["ticket"], "uname": c["u_name"],
                                    "user": c["user"], "userid": c["userid"]},
                              headers=self._school_headers(with_token=False),
                              cookies=c, timeout=15)
            j = r.json()
        except Exception as e:
            logger.warning("checkCookieInfo 失败: {!r}", e)
            return False

        if j.get("code") != 1:
            logger.warning("checkCookieInfo code={} msg={}", j.get("code"), j.get("msg"))
            return False
        self.store.access_token = r.headers.get("accesstoken", "") or self.store.access_token
        self.store.refresh_token = r.headers.get("refreshtoken", "") or self.store.refresh_token
        self.store.save(self.store_path)
        logger.info("大赛平台 token 换取成功 (realName={})", j.get("msg"))
        return True

    def _school_headers(self, with_token: bool = True) -> dict:
        h = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"),
            "Content-Type": "application/json",
            "Origin": "https://moni.10jqka.com.cn",
            "Referer": "https://moni.10jqka.com.cn/simulatedstock/mncg_school/",
        }
        if with_token and self.store.access_token:
            # SPA 的 axios 拦截器给每个非 kvps 请求都加这个头
            h["competitionAccessToken"] = self.store.access_token
        return h
