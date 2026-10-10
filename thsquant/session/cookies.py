"""Cookie 持久化。

同花顺的交易接口是纯 cookie 鉴权，所以 cookie 就是这个系统唯一的凭据。
两条原则：

1. **落盘但不进 git**。var/ 已在 .gitignore 里；文件权限收到 0600。
2. **不要指望它长生不老**。ticket / PHPSESSID / v 各有寿命，v 还是 Chameleon
   动态算出来的。所以这里记录 harvested_at，由 refresh 模块定期用浏览器
   重新访问交易页来续，而不是等失效了再去解滑块重登。
"""

from __future__ import annotations

import json
import os
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from loguru import logger

# 交易必需的 cookie。缺任何一个都直接判定会话不可用，省得发一次注定失败的请求。
REQUIRED = ("userid", "ticket", "user")
# 有更好、没有也能跑的
OPTIONAL = ("u_name", "u_ukey", "u_did", "u_dpass", "v", "utk", "PHPSESSID", "escapename")

DEFAULT_MAX_AGE_H = 6.0


@dataclass
class CookieStore:
    """一份可落盘的会话快照。"""

    cookies: dict[str, str] = field(default_factory=dict)
    gdzh: str = ""
    gdzh_map: dict[str, str] = field(default_factory=dict)
    # gddm 下拉框 value→股东代码串 配对。柜台要的是这一对（mkcode=value, gdzh=串），缺一不可。
    gddm_map: dict[str, str] = field(default_factory=dict)
    # 当前绑定的资金账号（usrid）。一个同花顺账号下可以有多个：个人练习 + 各比赛。
    zjzh: str = ""
    zjzh_name: str = ""
    # 大赛平台（moni.10jqka.com.cn/simulation-competition）的 token，
    # 与交易 cookie 是两套东西，分别续期。
    access_token: str = ""
    refresh_token: str = ""
    harvested_at: float = 0.0
    path: Path | None = None

    # ------------------------------------------------------------ 判定

    def missing(self) -> list[str]:
        return [k for k in REQUIRED if not self.cookies.get(k)]

    def usable(self) -> bool:
        return not self.missing()

    def stale(self, max_age_h: float = DEFAULT_MAX_AGE_H) -> bool:
        """是否该主动续期了。注意"该续"不等于"已失效"。"""
        if not self.harvested_at:
            return True
        return (time.time() - self.harvested_at) > max_age_h * 3600

    def age_h(self) -> float:
        return (time.time() - self.harvested_at) / 3600 if self.harvested_at else float("inf")

    def summary(self) -> str:
        ids = {k: (v[:6] + "…" if len(v) > 6 else v) for k, v in self.cookies.items() if k in REQUIRED}
        return (f"cookies={len(self.cookies)} required_ok={self.usable()} "
                f"age={self.age_h():.1f}h zjzh={self.zjzh or '-'}({self.zjzh_name or '-'}) "
                f"gdzh={self.gdzh_map or self.gdzh or '-'} ids={ids}")

    # ------------------------------------------------------------ 落盘

    def save(self, path: str | Path | None = None) -> Path:
        p = Path(path or self.path or "var/cookies.json")
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "cookies": self.cookies,
            "gdzh": self.gdzh,
            "gdzh_map": self.gdzh_map,
            "gddm_map": self.gddm_map,
            "zjzh": self.zjzh,
            "zjzh_name": self.zjzh_name,
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "harvested_at": self.harvested_at or time.time(),
        }
        # 先写临时文件再替换，避免进程被杀时留下半截 JSON
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        _harden(p)
        self.path = p
        self.harvested_at = payload["harvested_at"]
        logger.debug("cookie saved -> {} ({})", p, self.summary())
        return p

    @classmethod
    def load(cls, path: str | Path) -> "CookieStore":
        p = Path(path)
        if not p.exists():
            logger.warning("cookie 文件不存在: {}", p)
            return cls(path=p)
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as e:
            logger.error("cookie 文件损坏 {}: {}", p, e)
            return cls(path=p)
        store = cls(
            cookies=d.get("cookies") or {},
            gdzh=d.get("gdzh", ""),
            gdzh_map=d.get("gdzh_map") or {},
            gddm_map=d.get("gddm_map") or {},
            zjzh=d.get("zjzh", ""),
            zjzh_name=d.get("zjzh_name", ""),
            access_token=d.get("access_token", ""),
            refresh_token=d.get("refresh_token", ""),
            harvested_at=float(d.get("harvested_at") or 0.0),
            path=p,
        )
        logger.info("cookie loaded: {}", store.summary())
        return store


def _harden(p: Path) -> None:
    """收到仅当前用户可读写。Windows 上 chmod 语义有限，尽力而为。"""
    try:
        os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:
        pass
