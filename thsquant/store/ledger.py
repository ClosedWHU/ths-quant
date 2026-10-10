"""本地台账：权益历史与成交记录，报告的数据源。

JSONL 追加写，永不覆盖——报告可回溯任意时点，课程报告/周报直接读这里。
两个文件都在 var/ 下（.gitignore 已排除，但若想留档可自行纳入 git）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pandas as pd

VAR = Path(__file__).resolve().parents[2] / "var"
EQUITY_PATH = VAR / "equity.jsonl"
TRADES_PATH = VAR / "trades.jsonl"


def append_equity(record: dict) -> None:
    record = dict(record)
    record.setdefault("ts", time.time())
    with EQUITY_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def append_trades(records: list[dict]) -> None:
    if not records:
        return
    with TRADES_PATH.open("a", encoding="utf-8") as f:
        for r in records:
            r = dict(r)
            r.setdefault("ts", time.time())
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _load(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return pd.DataFrame(rows)


def load_equity() -> pd.DataFrame:
    df = _load(EQUITY_PATH)
    if len(df) and "date" in df.columns:
        df["date"] = pd.to_datetime(df["date"])
    return df


def load_trades() -> pd.DataFrame:
    return _load(TRADES_PATH)


def equity_curve() -> pd.Series:
    """按日期去重取每日最后一条权益，返回 date 索引的 Series。"""
    df = load_equity()
    if df.empty or "date" not in df.columns or "equity" not in df.columns:
        return pd.Series(dtype=float)
    df = df.sort_values(["date", "ts"])
    return df.groupby("date")["equity"].last()
