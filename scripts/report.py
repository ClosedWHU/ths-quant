"""报告生成器。

    python scripts/report.py --week              # 生成周报 HTML（含纸面荐股刷新）
    python scripts/report.py --week --pdf        # 同时出 PDF
    python scripts/report.py --pdf report/xxx.html   # 任意 HTML 转 PDF
    python scripts/report.py --paper             # 只刷新纸面荐股

日报由 run.py 每个周期自动生成（report/*.html）；周报在这里按需/定时生成，
全部数据来自 var/ 台账与 memory/，离线可重放。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from loguru import logger

from thsquant.report.weekly import generate_paper, generate_weekly
from thsquant.report.render import html_to_pdf

OUT = Path("report")


def do_pdf(path: str) -> int:
    p = Path(path)
    if not p.exists():
        logger.error("文件不存在: {}", p)
        return 2
    html = p.read_text(encoding="utf-8")
    out = html_to_pdf(html, p.with_suffix(".pdf"))
    logger.info("PDF -> {}", out)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--week", action="store_true", help="生成周报")
    ap.add_argument("--paper", action="store_true", help="只刷新纸面荐股")
    ap.add_argument("--pdf", action="store_true", help="附加生成 PDF（配合 --week）")
    ap.add_argument("file", nargs="?", help="--pdf 时：要转换的 HTML 文件")
    args = ap.parse_args()

    if args.file and args.pdf:
        return do_pdf(args.file)
    if args.paper:
        generate_paper()
        return 0
    if args.week:
        generate_weekly(pdf=args.pdf)
        return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
