"""Discord AI 魚缸

    python main.py                  # open the settings / control GUI
    python main.py --headless       # run the bot without GUI (e.g. on a server)
    python main.py -c other.yaml    # use another settings file (one file per character / bot)

If the settings file is missing, a blank default one is created and the GUI opens so it can be filled in.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

import tempfiles

APP_DIR = Path(__file__).resolve().parent


def run_headless(config_path: Path) -> int:
    from config import load_config

    if not config_path.exists():
        print(f"找不到設定檔 {config_path}，已建立空白設定並開啟設定視窗。", file=sys.stderr)
        return run_gui(config_path)
    cfg = load_config(config_path)
    personas = [p for p in cfg.personas if p.enabled and p.discord_token.strip()]
    if not personas:
        print(f"設定檔 {config_path} 沒有任何「已啟用且填了 Discord token」的角色，開啟設定視窗。", file=sys.stderr)
        return run_gui(config_path)

    from bot import FishtankBot, Hub, run_bot
    from llm import LLMPool
    from log_setup import setup_logging
    from store import Store
    setup_logging(cfg.log_level)

    async def main() -> int:
        store, llms = Store(cfg.memory.db_url), LLMPool()
        hub = Hub(cfg, store, llms)
        hub.start()
        try:
            bots = [FishtankBot(cfg, p, hub) for p in personas]
            errors = await asyncio.gather(*(run_bot(b, b.persona.discord_token) for b in bots))
            return 1 if all(errors) else 0
        finally:
            await hub.close()
            await llms.close()
            store.close()

    try:
        return asyncio.run(main())
    except KeyboardInterrupt:
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Discord AI 魚缸")
    parser.add_argument("-c", "--config", default=None, help="設定檔路徑 (YAML)，預設是程式旁的 config.yaml")
    parser.add_argument("--headless", action="store_true", help="不開 GUI，直接執行 bot")
    args = parser.parse_args()
    config_path = Path(args.config).resolve() if args.config else APP_DIR / "config.yaml"
    # keep config.yaml, the database and the log next to the program, wherever it is launched from
    os.chdir(APP_DIR)
    tempfiles.clean_at_start(APP_DIR / "mcp_logs")
    if args.headless:
        return run_headless(config_path)
    return run_gui(config_path)


def run_gui(config_path: Path) -> int:
    from gui import run_gui as _run_gui
    return _run_gui(config_path)


if __name__ == "__main__":
    sys.exit(main())
