"""Logging to console/GUI plus a rotating fishtank.log file."""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler


def setup_logging(level: str, extra_handler: logging.Handler | None = None) -> None:
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    fh = RotatingFileHandler("fishtank.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    if extra_handler:
        root.addHandler(extra_handler)
    else:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
    for noisy in ("discord.gateway", "discord.client", "httpx", "httpcore", "openai", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
