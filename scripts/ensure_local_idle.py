"""Protect running creator work before a deliberate local development restart."""

import asyncio

from sqlalchemy import func, select

from app.db.session import Session
from app.models.entities import AuditRun


async def check():
    async with Session() as db:
        count = await db.scalar(
            select(func.count()).select_from(AuditRun).where(AuditRun.status == "running")
        )
        if count:
            raise SystemExit("Wait for running jobs before restarting local services.")


if __name__ == "__main__":
    asyncio.run(check())
