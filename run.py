#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""一键运行入口。

等价于手动执行::

    python -m pytest tests --html=reports/report.html --self-contained-html <自定义参数>

额外做两件事：
1. 自动准备 logs/ 与 reports/ 目录；
2. 检测 pytest-html 是否安装，未安装时自动去掉 HTML 参数，避免 pytest 直接报错退出。

用法::

    python run.py
    python run.py --env test --device yunka_zte_001
    python run.py --env stag -m command
    python run.py --env prod --allow-dangerous -m "not e2e"
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
REPORTS = ROOT / "reports"
LOGS = ROOT / "logs"


def _html_available() -> bool:
    return importlib.util.find_spec("pytest_html") is not None


def main(argv: list[str]) -> int:
    REPORTS.mkdir(exist_ok=True)
    LOGS.mkdir(exist_ok=True)

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    html_args = []
    if _html_available():
        html_args = [f"--html={REPORTS / f'report_{stamp}.html'}", "--self-contained-html"]
    else:
        print("[warn] 未检测到 pytest-html，本次不生成 HTML 报告（pip install pytest-html 后可生成）")

    cmd = [sys.executable, "-m", "pytest", "tests", *html_args, *argv]
    print("[run]", " ".join(cmd))
    code = subprocess.call(cmd, cwd=str(ROOT))

    if html_args:
        report = REPORTS / f"report_{stamp}.html"
        if report.exists():
            print(f"\n[report] {report}")
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
