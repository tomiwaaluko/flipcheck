"""CLI entrypoint for running the unified Flipcheck API + worker or reconciling timeout spend."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from decimal import Decimal

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


async def _reconcile_cmd(reservation_id: int, actual_usd: str) -> None:
    from flipcheck_api.db import Database
    from flipcheck_api.spend_guard import SpendGuard

    dsn = os.environ["DATABASE_URL"]
    db = Database(dsn, min_size=1, max_size=2)
    await db.open()
    try:
        guard = SpendGuard(db)
        row = await guard.reconcile_timeout_spend(
            reservation_id=reservation_id,
            actual_usd=Decimal(actual_usd),
        )
        print(json.dumps(row, default=str))
    finally:
        await db.close()


async def _list_timeouts_cmd() -> None:
    from flipcheck_api.db import Database
    from flipcheck_api.spend_guard import SpendGuard

    dsn = os.environ["DATABASE_URL"]
    db = Database(dsn, min_size=1, max_size=2)
    await db.open()
    try:
        rows = await SpendGuard(db).list_unknown_timeouts()
        print(json.dumps(rows, default=str, indent=2))
    finally:
        await db.close()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m flipcheck_api")
    sub = parser.add_subparsers(dest="command")

    serve_p = sub.add_parser("serve", help="Run unified FastAPI + engine worker server")
    serve_p.add_argument("--host", default="0.0.0.0")
    serve_p.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))

    sub.add_parser("list-timeouts", help="List UNKNOWN_TIMEOUT spend_ledger rows")

    rec_p = sub.add_parser("reconcile-timeout", help="Settle an UNKNOWN_TIMEOUT spend_ledger row (M13)")
    rec_p.add_argument("--id", type=int, required=True, dest="reservation_id")
    rec_p.add_argument("--actual-usd", required=True)

    args = parser.parse_args(argv)
    if args.command == "list-timeouts":
        asyncio.run(_list_timeouts_cmd())
        return
    if args.command == "reconcile-timeout":
        asyncio.run(_reconcile_cmd(args.reservation_id, args.actual_usd))
        return

    import uvicorn

    host = getattr(args, "host", "0.0.0.0")
    port = getattr(args, "port", int(os.environ.get("PORT", "8000")))
    uvicorn.run("flipcheck_api.app:create_app", factory=True, host=host, port=port, workers=1, loop="asyncio")


if __name__ == "__main__":
    main()
