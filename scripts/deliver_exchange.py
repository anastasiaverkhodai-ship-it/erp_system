"""Explicit opt-in worker for queued ERP notifications, separate from the web server."""
import argparse
import asyncio


async def deliver(limit, company_id):
    from app.core.database import AsyncSessionLocal, engine
    from app.services.exchange_worker import run_one
    try:
        for _ in range(limit):
            result = await run_one(AsyncSessionLocal, company_id=company_id)
            if result is None:
                break
            print(result)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Deliver explicitly queued ERP notifications")
    parser.add_argument("--deliver", action="store_true", required=True)
    parser.add_argument("--company-id", type=int, required=True)
    parser.add_argument("--limit", type=int, default=10, choices=range(1,101), metavar="1..100")
    args = parser.parse_args()
    asyncio.run(deliver(args.limit, args.company_id))
