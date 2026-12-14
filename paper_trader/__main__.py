"""CLI.

  python -m paper_trader run              start watching + paper trading
  python -m paper_trader check <MINT>     run the safety filters on one coin
  python -m paper_trader report           print the PnL scorecard
  python -m paper_trader telegram-chat    find your Telegram chat id
  python -m paper_trader linked           show which tracked wallets look like the same operator
"""
from __future__ import annotations

import argparse
import asyncio
import logging

from .config import load_config


def main() -> None:
    ap = argparse.ArgumentParser(prog="paper_trader")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    c = sub.add_parser("check")
    c.add_argument("mint")
    sub.add_parser("report")
    sub.add_parser("telegram-chat")
    sub.add_parser("linked")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = load_config(args.config)
    asyncio.run(_run(args, cfg))


async def _run(args, cfg) -> None:
    if args.cmd == "report":
        from .db import DB
        from .reports import text_report

        print(text_report(DB(cfg.database), cfg))
        return
    if args.cmd == "telegram-chat":
        from .telegram import Telegram

        if not cfg.telegram.bot_token:
            raise SystemExit("Set TELEGRAM_BOT_TOKEN in .env first, then message your bot once.")
        for cid, name in await Telegram(cfg.telegram).chat_ids():
            print(cid, name)
        return

    from .app import App

    app = App(cfg)
    try:
        if args.cmd == "run":
            await app.run()
        elif args.cmd == "check":
            res = await app.filters.run(args.mint)
            print(f"{'PASSED' if res.passed else 'FAILED'}: {args.mint}")
            print("\n".join(res.summary_lines()))
        elif args.cmd == "linked":
            await app.relations.refresh(app.rpc, max_age_days=0)
            sets = app.relations.linked_sets()
            if not sets:
                print("No linked wallets found (that doesn't prove they're unrelated).")
            for s in sets:
                print("Linked:", ", ".join(cfg.label(w) for w in s))
    finally:
        await app.rpc.close()


if __name__ == "__main__":
    main()
