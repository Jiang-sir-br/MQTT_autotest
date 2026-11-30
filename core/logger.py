"""日志模块：控制台 + 文件双输出，统一 logger 命名空间 ``mqtt_auto.*``。

用法::

    from core.logger import get_logger
    log = get_logger("mqtt")
    log.info("...")

日志文件：``logs/run_<YYYYmmdd_HHMMSS>.log``
"""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOG_DIR = ROOT / "logs"

_FMT = "%(asctime)s.%(msecs)03d | %(levelname)-7s | %(name)-20s | %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"
_ROOT_NAME = "mqtt_auto"
_configured = False


def setup_logging(level: str = "INFO", log_dir: Path | str = LOG_DIR, console: bool = True) -> logging.Logger:
    """配置根 logger。重复调用安全（只会生效一次）。"""
    global _configured
    root = logging.getLogger(_ROOT_NAME)
    root.setLevel(logging.DEBUG)
    if _configured:
        return root

    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)

    fmt = logging.Formatter(_FMT, datefmt=_DATEFMT)

    fh = logging.FileHandler(log_dir / f"run_{time.strftime('%Y%m%d_%H%M%S')}.log", encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    root.addHandler(fh)

    if console:
        sh = logging.StreamHandler(sys.stdout)
        sh.setLevel(getattr(logging, str(level).upper(), logging.INFO))
        sh.setFormatter(fmt)
        root.addHandler(sh)

    root.propagate = False
    _configured = True
    return root


def get_logger(name: str) -> logging.Logger:
    """获取 ``mqtt_auto.<name>``；若未初始化则先按默认配置初始化。"""
    if not _configured:
        setup_logging()
    return logging.getLogger(f"{_ROOT_NAME}.{name}")


def short(text: str, limit: int = 800) -> str:
    """日志中截断长 payload，避免刷屏。"""
    text = str(text)
    return text if len(text) <= limit else text[:limit] + f"...<+{len(text) - limit}chars>"
