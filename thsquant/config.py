"""配置加载：.env（凭据）+ config/risk.yaml（风控参数）。

凭据走环境变量，参数走 YAML —— 前者不能进 git，后者要能进 git 好做版本对比。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

ROOT = Path(__file__).resolve().parent.parent
RISK_YAML = ROOT / "config" / "risk.yaml"
ENV_FILE = ROOT / ".env"


def _load_dotenv(path: Path = ENV_FILE) -> None:
    """优先用 python-dotenv，没装就自己解析。避免硬依赖。"""
    if not path.exists():
        return
    try:
        from dotenv import load_dotenv
        load_dotenv(path, override=False)
        return
    except ImportError:
        pass
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default) or default


#: agent 层的 LLM 角色，对应环境变量 LLM_MODEL_<ROLE>（未设置回落 LLM_MODEL）
LLM_ROLES = ("research", "plan", "review", "retro", "paper")


@dataclass
class Settings:
    # 凭据
    username: str = ""
    password: str = ""
    gdzh: str = ""
    gdzh_map: dict[str, str] = field(default_factory=dict)
    cookie_max_age_h: float = 6.0
    # 资金账号绑定。一个同花顺账号下可以有多个资金账号（个人练习 + 各个比赛），
    # 每个各有一条 trade.php 入口；cgiwt 会话必须绑定到其中一个才可用。
    # competition 按比赛名关键字匹配入口，zjzh 直接指定资金账号，二选一。
    competition: str = ""
    zjzh: str = ""

    # LLM
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    # 分角色模型覆盖（research/plan/review/retro/paper），未设置的角色回落 llm_model。
    # 角色职责与推理强度：research(多空对抗调研,最重) > review(对抗审核) ≈ plan(权重再分配)
    # > retro(复盘教训,重文笔) > paper(周报荐股文案,纯装饰)。
    llm_models: dict[str, str] = field(default_factory=dict)

    # 路径
    root: Path = ROOT
    store_path: Path = ROOT / "var" / "cookies.json"
    profile_dir: Path = ROOT / "var" / "browser-profile"
    shot_dir: Path = ROOT / "var" / "shots"
    cache_dir: Path = ROOT / "data_cache"

    # 风控
    risk: dict[str, Any] = field(default_factory=dict)

    @property
    def has_llm(self) -> bool:
        return bool(self.llm_api_key and self.llm_base_url)

    def llm_model_for(self, role: str) -> str:
        """按角色取模型名，未单独配置的角色回落默认 llm_model。"""
        return self.llm_models.get(role) or self.llm_model

    def risk_path(self, *keys: str, default: Any = None) -> Any:
        """按路径取风控参数，如 risk_path('stop', 'stock_stop_loss')。"""
        node: Any = self.risk
        for k in keys:
            if not isinstance(node, dict) or k not in node:
                return default
            node = node[k]
        return node


def load_settings() -> Settings:
    gdzh_map = {}
    if _env("THS_GDZH_SH"):
        gdzh_map["SH"] = _env("THS_GDZH_SH")
    if _env("THS_GDZH_SZ"):
        gdzh_map["SZ"] = _env("THS_GDZH_SZ")

    risk: dict[str, Any] = {}
    if RISK_YAML.exists():
        try:
            risk = yaml.safe_load(RISK_YAML.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as e:
            logger.error("risk.yaml 解析失败: {}", e)
    else:
        logger.warning("未找到 {}，风控将使用内置默认值", RISK_YAML)

    s = Settings(
        username=_env("THS_USERNAME"),
        password=_env("THS_PASSWORD"),
        gdzh=_env("THS_GDZH"),
        gdzh_map=gdzh_map,
        cookie_max_age_h=float(_env("THS_COOKIE_MAX_AGE_H", "6") or 6),
        competition=_env("THS_COMPETITION"),
        zjzh=_env("THS_ZJZH"),
        llm_base_url=_env("LLM_BASE_URL"),
        llm_api_key=_env("LLM_API_KEY"),
        llm_model=_env("LLM_MODEL", "deepseek-chat"),
        llm_models={r: _env(f"LLM_MODEL_{r.upper()}")
                    for r in LLM_ROLES if _env(f"LLM_MODEL_{r.upper()}")},
        risk=risk,
    )

    # 环境变量的熔断线覆盖 YAML（方便临时收紧）
    md = _env("RISK_MAX_DRAWDOWN")
    if md:
        try:
            s.risk.setdefault("circuit_breaker", {})["env_override"] = float(md)
        except ValueError:
            logger.warning("RISK_MAX_DRAWDOWN 不是合法浮点数: {}", md)

    s.store_path.parent.mkdir(parents=True, exist_ok=True)
    s.shot_dir.mkdir(parents=True, exist_ok=True)
    s.cache_dir.mkdir(parents=True, exist_ok=True)

    if not s.username:
        logger.info("未配置 THS_USERNAME，自动登录关闭，只能靠已有 cookie")
    if not s.has_llm:
        logger.info("未配置 LLM，agent 层将降级为纯规则")
    return s
