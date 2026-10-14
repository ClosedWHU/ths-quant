"""极简 LLM 客户端（OpenAI 兼容协议）。

设计原则：**LLM 是增强项，不是依赖项**。任何调用失败、超时、输出不合 schema，
调用方都必须能回退到纯规则路径。所以这里只负责"尽力拿到一个符合键集合的 dict"，
拿不到就抛 LLMUnavailable，由 workflow 层决定回退。

不做的事：不做工具调用循环、不做多轮对话、不做流式。
调研/计划/审核/复盘都是单轮结构化输出，多轮只会增加不确定性和成本。

预算策略：网关配额近乎免费，max_tokens 一律给足（4000-6000）——推理型模型
思考烧穿预算会导致 content 空串（见坑 #22）；预算给足让它"想完再答"，
content 优先返回、reasoning_content 只做兜底，推理过程不进结果。
超时 120s 封顶（实测思考充分的 deepseek-v4-pro 约 34s、qwen3.8-max 约 17s）。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import requests
from loguru import logger


class LLMUnavailable(RuntimeError):
    """未配置、网络失败、或输出不合 schema。调用方应回退规则路径。"""


class LLM:
    def __init__(self, base_url: str = "", api_key: str = "", model: str = "",
                 timeout: float = 120.0, temperature: float = 0.2,
                 snapshot_dir: str = "") -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self.model = model or ""
        self.timeout = timeout
        self.temperature = temperature
        # 审计快照：每次调用的完整 prompt+response 落盘（TraderHarness 做法），
        # 回放评估/事后复盘时决策才可复现。生产默认不开，replay 脚本开。
        self.snapshot_dir = Path(snapshot_dir) if snapshot_dir else None

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def chat(self, system: str, user: str, *, max_tokens: int = 4000) -> str:
        if not self.configured:
            raise LLMUnavailable("LLM 未配置（LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）")
        url = f"{self.base_url}/chat/completions"
        payload = {
            "model": self.model,
            "temperature": self.temperature,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        try:
            r = requests.post(url, json=payload, timeout=self.timeout,
                              headers={"Authorization": f"Bearer {self.api_key}"})
            r.raise_for_status()
            body = r.json()
            msg = body["choices"][0]["message"] or {}
            # 推理型模型（deepseek-v4-pro / gpt-5.5 等）可能把 max_tokens 烧在
            # reasoning_content 上，content 返回空串而 JSON 藏在思考文本里——
            # 拿 reasoning_content 兜底，_extract_json 照样能抠出来。
            content = msg.get("content") or msg.get("reasoning_content") or ""
            self._snapshot(system, user, body, content)
            return content
        except Exception as e:
            raise LLMUnavailable(f"LLM 调用失败: {type(e).__name__}: {str(e)[:160]}") from e

    def _snapshot(self, system: str, user: str, body: dict, content: str) -> None:
        if not self.snapshot_dir:
            return
        try:
            self.snapshot_dir.mkdir(parents=True, exist_ok=True)
            ts = time.strftime("%Y%m%d-%H%M%S")
            p = self.snapshot_dir / f"{ts}_{self.model}_{abs(hash(system)) % 10000:04d}.json"
            ch = (body.get("choices") or [{}])[0]
            p.write_text(json.dumps({
                "ts": ts, "model": self.model, "temperature": self.temperature,
                "system": system, "user": user,
                "content": content,
                "reasoning_content": (ch.get("message") or {}).get("reasoning_content") or "",
                "finish_reason": ch.get("finish_reason"),
                "usage": body.get("usage", {}),
            }, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as e:                      # 快照失败不影响主流程
            logger.debug("LLM 快照写入失败: {!r}", e)

    def chat_json(self, system: str, user: str, *, required: tuple[str, ...],
                  max_tokens: int = 4000) -> dict:
        """单轮结构化输出。校验必需键，缺任何一个都视为不可用（回退规则）。"""
        raw = self.chat(system, user, max_tokens=max_tokens)
        obj = _extract_json(raw)
        if obj is None:
            raise LLMUnavailable(f"LLM 输出不是 JSON: {raw[:160]!r}")
        missing = [k for k in required if k not in obj]
        if missing:
            raise LLMUnavailable(f"LLM 输出缺键 {missing}: {raw[:160]!r}")
        return obj


def _extract_json(raw: str) -> dict | None:
    """从可能带 ```json 围栏或前后废话的文本里抠出第一个 JSON 对象。"""
    raw = raw.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.S)
    if m:
        raw = m.group(1)
    else:
        start, end = raw.find("{"), raw.rfind("}")
        if start == -1 or end <= start:
            return None
        raw = raw[start:end + 1]
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None
