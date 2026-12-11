"""Seed initial Indian column_aliases dictionary for bank statements, GST invoices, and receipts."""
import asyncio

from backend.app.db.session import get_session_factory
from backend.app.graph.node_normalize import seed_column_aliases


async def run_seed() -> int:
    session_factory = get_session_factory()
    async with session_factory() as session:
        inserted = await seed_column_aliases(session)
        await session.commit()
        return inserted


if __name__ == "__main__":
    count = asyncio.run(run_seed())
    print(f"Seeded {count} Indian column_aliases rows.")
