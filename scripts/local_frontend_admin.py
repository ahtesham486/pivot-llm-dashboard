"""Explicit local admin grant: python -m scripts.local_frontend_admin creator@example.test."""

import asyncio
import sys

from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import Session
from app.models.engine import UserRole
from app.models.entities import User


async def main(email):
    if get_settings().environment != "development":
        raise SystemExit("This helper is development-only.")
    async with Session() as db:
        user = await db.scalar(select(User).where(User.email == email.strip().lower()))
        if not user:
            raise SystemExit("Create this account from the local web app first.")
        exists = await db.scalar(
            select(UserRole.id).where(UserRole.user_id == user.id, UserRole.role == "admin")
        )
        if not exists:
            db.add(UserRole(user_id=user.id, role="admin"))
            await db.commit()
        print("Local administrator role granted. Sign in again or refresh the app.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Supply the email of the intended local administrator.")
    asyncio.run(main(sys.argv[1]))
