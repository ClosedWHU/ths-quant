"""行情数据层。

数据源可用性实测（2026-10-10）：

    efinance  全市场实时快照 0.6s / 日线前复权 / 分钟线 / 个股所属板块   ✅ 全通
    akshare   东财系接口（spot_em/hist/board_industry）ConnectionError  ❌ 被拒
    akshare   新浪指数日线 / 乐咕市场活跃度（涨跌家数）                   ✅ 可用

所以主源是 efinance，akshare 只用来拿它**非东财**的那几个接口（指数、市场宽度）。
这一层全部返回规范化后的英文列名 DataFrame，中文列名只在内部映射一次。

缓存策略：
    实时快照   内存 TTL（默认 10s），盘中反复取不重复打网络
    日线       parquet 落盘 data_cache/daily/{code}.parquet，只增量补到最新交易日
    分钟线     不缓存（量大且只在盘中用）

price_source(code) -> float 是给 ThsClient 的适配器：柜台行情对部分标的返回 -99，
下单价格必须从这里拿。
"""

from __future__ import annotations

import re as _re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

import pandas as pd
from loguru import logger

CACHE_DIR = Path(__file__).resolve().parents[2] / "data_cache"
REALTIME_TTL_S = 10.0
TENCENT_DAILY_COUNT = 2000

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36")

# efinance 中文列名 → 规范列名。只映射我们用得到的。
_RT_MAP = {
    "股票代码": "code", "股票名称": "name", "最新价": "price", "涨跌幅": "pct_chg",
    "涨跌额": "chg", "昨日收盘": "pre_close", "今开": "open", "最高": "high",
    "最低": "low", "成交量": "volume", "成交额": "amount", "换手率": "turnover",
    "量比": "vol_ratio", "总市值": "mktcap", "流通市值": "floatcap",
    "市场类型": "market", "更新时间": "updated_at", "最新交易日": "trade_date",
}
_HIST_MAP = {
    "股票代码": "code", "股票名称": "name", "日期": "date", "开盘": "open",
    "收盘": "close", "最高": "high", "最低": "low", "成交量": "volume",
    "成交额": "amount", "振幅": "amplitude", "涨跌幅": "pct_chg",
    "涨跌额": "chg", "换手率": "turnover",
}
_BOARD_MAP = {"板块代码": "board_code", "板块名称": "board_name", "板块涨幅": "board_pct_chg"}

# klt：101=日 102=周 103=月 1=1分 5=5分 15 30 60
KLT_DAILY = 101
KLT_MIN1 = 1


@dataclass(frozen=True)
class RealtimeQuote:
    code: str
    name: str
    price: float
    pct_chg: float        # 当日涨跌幅，小数（0.02 = +2%）；源数据的百分数在 quote() 里已归一
    pre_close: float
    high: float
    low: float
    open: float
    volume: float
    amount: float
    market: str
    trade_date: str

    @property
    def limit_up(self) -> float:
        """涨停价。主板 ±10%，创业板/科创板 ±20%，ST ±5% 由调用方按名称判断。"""
        pct = self._limit_pct()
        return round(self.pre_close * (1 + pct), 2)

    @property
    def limit_down(self) -> float:
        pct = self._limit_pct()
        return round(self.pre_close * (1 - pct), 2)

    def _limit_pct(self) -> float:
        if self.name.startswith("ST") or "*ST" in self.name:
            return 0.05
        if self.code.startswith(("300", "301", "688", "689")):
            return 0.20
        if self.code.startswith(("8", "4")):
            return 0.30
        return 0.10

    @property
    def at_limit_up(self) -> bool:
        return self.pre_close > 0 and self.price >= self.limit_up - 1e-6

    @property
    def at_limit_down(self) -> bool:
        return self.pre_close > 0 and self.price <= self.limit_down + 1e-6


def _norm(df: pd.DataFrame, mapping: dict) -> pd.DataFrame:
    cols = {k: v for k, v in mapping.items() if k in df.columns}
    out = df[list(cols)].rename(columns=cols)
    for c in ("price", "pct_chg", "chg", "pre_close", "open", "high", "low",
              "volume", "amount", "turnover", "vol_ratio", "mktcap", "floatcap",
              "close", "amplitude", "board_pct_chg"):
        if c in out.columns:
            out[c] = pd.to_numeric(out[c], errors="coerce")
    return out


class MarketData:
    """统一行情入口。fetcher 可注入，便于离线测试。"""

    def __init__(self,
                 cache_dir: str | Path = CACHE_DIR,
                 realtime_ttl: float = REALTIME_TTL_S,
                 fetcher=None,
                 ) -> None:
        self.cache_dir = Path(cache_dir)
        (self.cache_dir / "daily").mkdir(parents=True, exist_ok=True)
        self.realtime_ttl = realtime_ttl
        self._fetcher = fetcher or _DefaultFetcher()
        self._rt_cache: pd.DataFrame | None = None
        self._rt_at = 0.0
        self._q_cache: dict[str, tuple[float, RealtimeQuote | None]] = {}
        self._daily_mem: dict[tuple, pd.DataFrame] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ 实时

    def snapshot(self, force: bool = False) -> pd.DataFrame:
        """全市场实时快照（规范列名）。内存 TTL 缓存。"""
        with self._lock:
            now = time.monotonic()
            if not force and self._rt_cache is not None and (now - self._rt_at) < self.realtime_ttl:
                return self._rt_cache
            df = _norm(self._fetcher.realtime(), _RT_MAP)
            df = df[df["code"].notna()]
            self._rt_cache = df
            self._rt_at = now
            logger.debug("realtime snapshot: {} rows", len(df))
            return df

    def quote(self, code: str) -> RealtimeQuote | None:
        """单只实时行情。走 quote_one（腾讯→新浪→efinance），不依赖全市场快照。

        东财系接口从本网络是**间歇性**不可靠的（实测几分钟内从全通变成全拒），
        所以单只行情必须有多源 fallback；全市场快照才用 efinance。
        """
        with self._lock:
            now = time.monotonic()
            hit = self._q_cache.get(code)
            if hit and (now - hit[0]) < self.realtime_ttl:
                return hit[1]
        d = self._fetcher.quote_one(code)
        q = None if d is None else RealtimeQuote(
            code=str(d.get("code", code)), name=str(d.get("name", "")),
            price=float(d.get("price", 0.0)),
            # 三个实时源原生都是百分数（0.02 表示 0.02%），这里统一转成小数
            # （0.0002）。下游 Evidence/追涨阈值全按小数语义（CHASE_DAY_SPIKE=0.07）。
            # 2026-10-14 修复：此前直存百分数，+0.5% 被当成 +50%——单日暴涨
            # 追涨从 0.07% 就误触发，货币 ETF 的 ±0.02% 微动被显示成 ±2%，
            # LLM 审核据此把防御仓当追涨砍半。
            pct_chg=float(d.get("pct_chg", 0.0)) / 100.0,
            pre_close=float(d.get("pre_close", 0.0)), high=float(d.get("high", 0.0)),
            low=float(d.get("low", 0.0)), open=float(d.get("open", 0.0)),
            volume=float(d.get("volume", 0.0)), amount=float(d.get("amount", 0.0)),
            market=str(d.get("market", "")), trade_date=str(d.get("trade_date", "")),
        )
        with self._lock:
            self._q_cache[code] = (time.monotonic(), q)
        return q

    def price(self, code: str) -> float:
        """ThsClient.price_source 适配器。拿不到就抛，让调用方明确失败。"""
        q = self.quote(code)
        if q is None or q.price <= 0:
            raise LookupError(f"实时行情无 {code} 或价格非法")
        return q.price

    def price_source(self) -> Callable[[str], float]:
        return self.price

    def latest_trade_date(self) -> str:
        df = self.snapshot()
        if "trade_date" in df.columns and df["trade_date"].notna().any():
            return str(df["trade_date"].dropna().iloc[0])
        return time.strftime("%Y-%m-%d")

    # ------------------------------------------------------------ 历史

    def daily(self, code: str, start: str = "20150101", end: str = "20500101",
              adjust: str = "qfq", use_cache: bool = True) -> pd.DataFrame:
        """日线 OHLCV（前复权）。parquet 增量缓存。

        start/end 用 YYYYMMDD。返回按日期升序、date 为 datetime 的 DataFrame。
        """
        path = self.cache_dir / "daily" / f"{code}_{adjust}.parquet"
        with self._lock:
            mem = self._daily_mem.get((code, adjust, start, end))
        if mem is not None:
            return mem
        cached, cached_path = _load_cache(path) if use_cache else (None, None)

        if (cached is not None and len(cached)
                and _cache_fresh(cached["date"].max(), cached_path, code)):
            out = _slice(cached, start, end)
            with self._lock:
                self._daily_mem[(code, adjust, start, end)] = out
            return out
        need_from = start
        incomplete = False
        if cached is not None and len(cached):
            last_date = pd.Timestamp(cached["date"].max()).normalize()
            incomplete = _cache_incomplete(cached_path, last_date, code)
            # 增量永远带 OVERLAP_DAYS 重叠窗口：qfq 会随每次分红除权整体重定基
            # （东财实测 510300 同一历史日在两个时点拉取相差 6.6%），没有重叠
            # 就永远发现不了，拼接点静默漂移。重叠日交给 _basis_mismatch 校验，
            # 超差即全量重建。顺带覆盖"最后一天是不完整 bar 需重拉"的场景。
            need_from = (last_date - pd.Timedelta(days=OVERLAP_DAYS)).strftime("%Y%m%d")

        fresh = _norm(self._fetcher.history(code, beg=need_from, end=end, klt=KLT_DAILY,
                                             adjust=adjust), _HIST_MAP)
        if len(fresh):
            fresh["date"] = pd.to_datetime(fresh["date"])
            fresh = fresh.sort_values("date").drop_duplicates("date")

        if _basis_mismatch(cached, fresh, ignore_last=incomplete):
            # 增量数据与缓存复权口径不一致（换源/截断混入）。直接合并会在拼接点
            # 产生假跳变污染动量信号（2026-10-13 事故），改用单一来源全量重建。
            logger.error("daily {}: 数据源与缓存复权口径不一致，尝试全量重建", code)
            cached_min = pd.Timestamp(cached["date"].min()).strftime("%Y%m%d")
            full = _norm(self._fetcher.history(code, beg=min(str(start), cached_min),
                                               end=end, klt=KLT_DAILY, adjust=adjust),
                         _HIST_MAP)
            if len(full):
                full["date"] = pd.to_datetime(full["date"])
                full = full.sort_values("date").drop_duplicates("date")
            covers = (len(full) and
                      full["date"].min() <= pd.Timestamp(cached["date"].min()) + pd.Timedelta(days=7))
            if covers:
                cached, fresh = None, full       # 单一口径整体替换
            else:
                logger.error("daily {}: 重建未覆盖原历史范围，保留旧缓存、丢弃本次增量", code)
                fresh = fresh.iloc[0:0]

        if cached is not None and len(cached):
            merged = pd.concat([cached, fresh], ignore_index=True)
            merged = merged.sort_values("date").drop_duplicates("date", keep="last")
        else:
            merged = fresh
        if use_cache and len(merged):
            try:
                _save_df(merged, path)
            except Exception as e:
                logger.warning("写缓存失败 {}: {!r}", path, e)
        out = _slice(merged, start, end) if len(merged) else merged
        with self._lock:
            self._daily_mem[(code, adjust, start, end)] = out
        return out

    def minute(self, code: str, start: str, end: str, klt: int = KLT_MIN1) -> pd.DataFrame:
        df = _norm(self._fetcher.history(code, beg=start, end=end, klt=klt, adjust="qfq"), _HIST_MAP)
        if len(df):
            df["date"] = pd.to_datetime(df["date"])
        return df

    # ------------------------------------------------------------ 板块 / 宽度 / 指数

    def boards_of(self, code: str) -> pd.DataFrame:
        """个股所属板块及板块当日涨幅。轮动策略的输入。"""
        return _norm(self._fetcher.boards(code), _BOARD_MAP)

    def market_breadth(self) -> dict:
        """市场宽度：上涨/下跌/涨停/跌停家数。情绪周期状态机的核心输入。

        用 akshare 的乐咕源（东财系被拒）。返回 {上涨: n, 下跌: n, ...}。
        """
        return self._fetcher.breadth()

    def index_daily(self, symbol: str = "sh000300") -> pd.DataFrame:
        """指数日线（新浪源）。symbol 形如 sh000300 / sz399001 / sh000001。"""
        df = self._fetcher.index_daily(symbol)
        df = df.rename(columns={"date": "date"})
        df["date"] = pd.to_datetime(df["date"])
        return df.sort_values("date")


def _slice(df: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    if not len(df):
        return df
    s = pd.to_datetime(start, errors="coerce")
    e = pd.to_datetime(end, errors="coerce")
    out = df
    if pd.notna(s):
        out = out[out["date"] >= s]
    if pd.notna(e):
        out = out[out["date"] <= e]
    return out.reset_index(drop=True)


def _today_yyyymmdd() -> str:
    return time.strftime("%Y%m%d")


# ETF/基金/债券的代码前缀。用于选数据接口、以及印花税判定（ETF 免印花税）。
_ETF_PREFIXES = ("51", "56", "58", "15", "16", "18", "50", "52", "53", "55")


def is_etf(code: str) -> bool:
    return code.strip().startswith(_ETF_PREFIXES)


def _now() -> pd.Timestamp:
    return pd.Timestamp(datetime.now())


def _market_close(date: pd.Timestamp | datetime, code: str) -> pd.Timestamp:
    d = pd.Timestamp(date).normalize()
    c = str(code).strip()
    if len(c) == 5 and c.isdigit():
        return d.replace(hour=16, minute=10)
    return d.replace(hour=15, minute=5)


def _cache_mtime(path: Path | None) -> pd.Timestamp | None:
    if path is None or not path.exists():
        return None
    return pd.Timestamp(datetime.fromtimestamp(path.stat().st_mtime))


def _cache_complete(path: Path | None, last: pd.Timestamp, code: str) -> bool:
    close = _market_close(last, code)
    now = _now()
    if now < close:
        return False
    mtime = _cache_mtime(path)
    return mtime is None or mtime >= close


def _cache_incomplete(path: Path | None, last: pd.Timestamp, code: str) -> bool:
    return not _cache_complete(path, last, code)


# 不同源前复权收盘价在重叠日期的容差。东财 vs 腾讯对分红 ETF 的口径差实测
# 3%~7%（差值≈累计分红），而同一源两次拉取只差浮点噪声，0.5% 足够分开两者。
QFQ_BASIS_TOL = 0.005

# 增量拉取的重叠窗口（自然日）。qfq 随分红整体重定基，重叠校验才能发现。
OVERLAP_DAYS = 30


def _basis_mismatch(cached: pd.DataFrame | None, fresh: pd.DataFrame,
                    *, ignore_last: bool = False, tol: float = QFQ_BASIS_TOL) -> bool:
    """缓存与新数据的重叠日期收盘价是否超容差 → 复权口径不同，禁止直接合并。

    ignore_last=True 用于"最后一天是不完整 bar 的盘中重拉"：那天缓存值是盘中
    快照、重拉值是更新的价，差异合法，不参与口径比对；其余重叠日仍严格比。
    """
    if cached is None or not len(cached) or fresh is None or not len(fresh):
        return False
    a = cached.copy()
    b = fresh.copy()
    a["date"] = pd.to_datetime(a["date"]).dt.normalize()
    b["date"] = pd.to_datetime(b["date"]).dt.normalize()
    a = a.drop_duplicates("date").set_index("date")["close"].astype(float)
    b = b.drop_duplicates("date").set_index("date")["close"].astype(float)
    common = a.index.intersection(b.index)
    if ignore_last and len(a):
        common = common[common < a.index.max()]
    if not len(common):
        return False
    rel = (a[common] / b[common] - 1.0).abs()
    return bool((rel > tol).any())


def _cache_fresh(last: pd.Timestamp, path: Path | None = None, code: str = "") -> bool:
    """日线缓存是否还新鲜。

    不能简单比 last >= today：周末和节假日 today 不是交易日，最新一根 K 线是
    上一个工作日的，那样会每次调用都重新拉网络（回测里每只股票调一次就灾难了）。
    """
    if not _cache_complete(path, pd.Timestamp(last), code):
        return False
    now = _now()
    today = now.normalize()
    last = pd.Timestamp(last).normalize()
    if last >= today:
        return True
    if now.weekday() >= 5:
        return last >= today - pd.Timedelta(days=now.weekday() - 4)
    if now.time() < pd.Timestamp("09:30").time():
        return last >= today - pd.Timedelta(days=1)
    return False


def _parse_num(v) -> float:
    """乐咕宽度表里混着 '57.22%' 这种字符串，统一剥成浮点。"""
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("%", "")
    try:
        return float(s)
    except ValueError:
        return 0.0


def _save_df(df: pd.DataFrame, path: Path) -> None:
    """parquet 优先，缺 pyarrow/fastparquet 时退到 pickle。"""
    try:
        df.to_parquet(path, index=False)
    except (ImportError, ValueError):
        df.to_pickle(path.with_suffix(".pkl"))


def _load_cache(path: Path) -> tuple[pd.DataFrame | None, Path | None]:
    for p in (path, path.with_suffix(".pkl")):
        if not p.exists():
            continue
        try:
            df = pd.read_parquet(p) if p.suffix == ".parquet" else pd.read_pickle(p)
            return df, p
        except Exception as e:
            logger.warning("读缓存失败 {}: {!r}", p, e)
    return None, None


class _DefaultFetcher:
    """真实数据源。测试时整体替换掉。

    单只行情走 腾讯→新浪→efinance 三级 fallback：东财系（efinance/akshare-em）
    从本网络间歇性不可靠，腾讯 qt.gtimg.cn 与新浪 hq.sinajs.cn 是独立链路，稳定。
    """

    # ---------------------------------------------------------- 单只实时

    def quote_one(self, code: str) -> dict | None:
        for fn in (self._tencent_one, self._sina_one, self._efinance_one):
            try:
                d = fn(code)
                if d and d.get("price", 0) > 0:
                    return d
            except Exception as e:
                logger.debug("quote_one {} via {} 失败: {!r}", code, fn.__name__, e)
        return None

    @staticmethod
    def _prefix(code: str) -> str:
        c = code.strip()
        if len(c) == 5 and c.isdigit():
            return "hk"          # 港股通：腾讯/新浪都用 hk 前缀
        if c[:1] in ("6", "5", "9"):
            return "sh"
        if c[:1] in ("4", "8"):
            return "bj"
        return "sz"

    def _tencent_one(self, code: str) -> dict | None:
        """腾讯 qt.gtimg.cn。字段以 ~ 分隔；A股与港股关键价位索引相同。

        单位差异：A股 f[36]=手、f[37]=万元；港股 f[36]=股、f[37]=元。
        """
        import requests
        pfx = self._prefix(code)
        url = f"https://qt.gtimg.cn/q={pfx}{code}"
        r = requests.get(url, timeout=8, headers={"User-Agent": _UA})
        r.encoding = "gbk"
        m = _re.search(r'"([^"]*)"', r.text)
        if not m:
            return None
        f = m.group(1).split("~")
        if len(f) < 46:
            return None
        hk = pfx == "hk"
        return {
            "code": f[2], "name": f[1],
            "price": float(f[3] or 0), "pre_close": float(f[4] or 0),
            "open": float(f[5] or 0),
            "volume": float(f[36] or 0) if hk else float(f[36] or 0),
            "amount": float(f[37] or 0) if hk else float(f[37] or 0) * 1e4,
            "pct_chg": float(f[32] or 0),
            "high": float(f[33] or 0), "low": float(f[34] or 0),
            "market": {"sh": "沪A", "sz": "深A", "bj": "北A", "hk": "HK"}.get(pfx, ""),
            "trade_date": (f[30][:10].replace("/", "-") if len(f[30]) >= 10 else ""),
        }

    def _sina_one(self, code: str) -> dict | None:
        """新浪 hq.sinajs.cn，必须带 Referer 否则 403。港股格式不同，不走这里。"""
        if self._prefix(code) == "hk":
            return None
        import requests
        url = f"https://hq.sinajs.cn/list={self._prefix(code)}{code}"
        r = requests.get(url, timeout=8, headers={"User-Agent": _UA,
                                                  "Referer": "https://finance.sina.com.cn"})
        r.encoding = "gbk"
        m = _re.search(r'"([^"]*)"', r.text)
        if not m or not m.group(1):
            return None
        f = m.group(1).split(",")
        if len(f) < 32:
            return None
        pre_close = float(f[2] or 0)
        price = float(f[3] or 0)
        pct = (price / pre_close - 1) * 100 if pre_close else 0.0
        return {
            "code": code, "name": f[0],
            "price": price, "pre_close": pre_close, "open": float(f[1] or 0),
            "high": float(f[4] or 0), "low": float(f[5] or 0),
            "volume": float(f[8] or 0) / 100.0,   # 股 → 手
            "amount": float(f[9] or 0),
            "pct_chg": pct,
            "market": {"sh": "沪A", "sz": "深A", "bj": "北A"}.get(self._prefix(code), ""),
            "trade_date": f[30],
        }

    def _efinance_one(self, code: str) -> dict | None:
        df = _norm(self.realtime(), _RT_MAP)
        row = df[df["code"] == code]
        if row.empty:
            return None
        return row.iloc[0].to_dict()

    # ---------------------------------------------------------- 批量 / 历史

    def realtime(self) -> pd.DataFrame:
        import efinance as ef
        return ef.stock.get_realtime_quotes()

    def history(self, code: str, beg: str, end: str, klt: int, adjust: str) -> pd.DataFrame:
        """日线主源必须是东财（efinance）——历史缓存的前复权口径以东财为准。

        腾讯 fqkline 的 qfq 只回 ~640 根（约 2.6 年）且复权口径与东财不同
        （实测 2026-10-13：510300 在 2024-02-20 两家相差 +7.2%，无分红的黄金
        ETF 则完全一致——差值就是累计分红）。混源合并会在拼接点产生假跳变，
        污染所有动量信号，所以腾讯只做 fallback（带覆盖度检查），daily() 的
        合并层还有复权口径校验兜底（_basis_mismatch）。
        """
        import efinance as ef
        fqt = {"qfq": 1, "hfq": 2, "none": 0}.get(adjust, 1)
        try:
            df = ef.stock.get_quote_history(code, beg=beg, end=end, klt=klt, fqt=fqt)
            if len(df):
                return df
            logger.debug("efinance history {} 返回空", code)
        except Exception as e:
            logger.debug("efinance history {} 失败: {!r}", code, e)

        if klt == KLT_DAILY and adjust in ("qfq", "hfq"):
            try:
                df = self._tencent_history(code, adjust, beg=beg)
                if len(df):
                    return df
            except Exception as e:
                logger.debug("tencent history {} 失败，回退新浪: {!r}", code, e)
        return self._sina_history(code, adjust)

    def _tencent_history(self, code: str, adjust: str, beg: str = "",
                         count: int = TENCENT_DAILY_COUNT) -> pd.DataFrame:
        import requests
        pfx = self._prefix(code)
        symbol = f"{pfx}{code}"
        url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
               f"?param={symbol},day,,,{count},{adjust}")
        r = requests.get(url, timeout=15, headers={"User-Agent": _UA})
        r.raise_for_status()
        payload = r.json()
        data = ((payload.get("data") or {}).get(symbol) or {})
        rows = data.get(f"{adjust}day") or data.get("day") or []
        records = []
        for row in rows:
            if len(row) < 6:
                continue
            records.append({
                "日期": row[0], "开盘": row[1], "收盘": row[2], "最高": row[3],
                "最低": row[4], "成交量": row[5], "股票代码": code,
            })
        if not records:
            raise LookupError(f"tencent history {code} 无数据")
        if beg:
            first = pd.to_datetime(records[0]["日期"], errors="coerce")
            beg_dt = pd.to_datetime(beg, errors="coerce")
            if pd.notna(beg_dt) and pd.notna(first) and first > beg_dt:
                # 腾讯 qfq 日线只保留 ~640 根，覆盖不到 beg 就是被截断——必须报错
                # 换源。曾经只在 len>=count 时才报，641 行被当成全量 silently 接受，
                # 结果 2.6 年的数据冒充 6 年历史（2026-10-13 缓存污染事故根因之一）。
                raise LookupError(f"tencent history {code} 仅回到 {first.date()}，未覆盖 beg={beg}")
            cutoff = beg_dt.strftime("%Y-%m-%d") if pd.notna(beg_dt) else ""
            if cutoff:
                records = [r for r in records if str(r["日期"]) >= cutoff]
        if not records:
            raise LookupError(f"tencent history {code} beg={beg} 之后无数据")
        return pd.DataFrame(records)

    def _sina_history(self, code: str, adjust: str) -> pd.DataFrame:
        """东财被拒时的日线兜底。港股/ETF/股票三套接口。

        列名对齐成中文，交给 _norm 统一映射。
        """
        import akshare as ak
        pfx = self._prefix(code)
        if pfx == "hk":
            # 注意：ak.stock_hk_hist 是东财源（会被拒），必须用新浪的 stock_hk_daily
            df = ak.stock_hk_daily(symbol=code, adjust={"qfq": "qfq", "hfq": "hfq"}.get(adjust, ""))
        elif is_etf(code):
            df = ak.fund_etf_hist_sina(symbol=f"{pfx}{code}")
        else:
            adj = {"qfq": "qfq", "hfq": "hfq"}.get(adjust, "")
            df = ak.stock_zh_a_daily(symbol=f"{pfx}{code}", adjust=adj or None)
        df = df.rename(columns={"open": "开盘", "close": "收盘", "high": "最高",
                                 "low": "最低", "volume": "成交量", "date": "日期"})
        if pfx != "hk" and "成交量" in df.columns:
            df["成交量"] = pd.to_numeric(df["成交量"], errors="coerce") / 100.0
        df["股票代码"] = code
        return df

    def boards(self, code: str) -> pd.DataFrame:
        import efinance as ef
        return ef.stock.get_belong_board(code)

    def breadth(self) -> dict:
        import akshare as ak
        df = ak.stock_market_activity_legu()
        out = {}
        for _, r in df.iterrows():
            out[str(r["item"])] = _parse_num(r["value"])
        return out

    def index_daily(self, symbol: str) -> pd.DataFrame:
        import akshare as ak
        return ak.stock_zh_index_daily(symbol=symbol)
