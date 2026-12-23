from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import get_settings

_s = get_settings()
_is_sqlite = _s.database_url.startswith("sqlite")
# Explicit bounded pool + recycle: defaults (5+10, no recycle, no statement
# timeout) let long-running processes accumulate stale/hung connections until
# every request queues behind pool_timeout — a classic multi-day slowdown.
engine = create_async_engine(
    _s.database_url,
    pool_pre_ping=True,
    **(
        {}
        if _is_sqlite
        else {
            "pool_size": _s.db_pool_size,
            "max_overflow": _s.db_max_overflow,
            "pool_recycle": _s.db_pool_recycle_seconds,
            "pool_timeout": _s.db_pool_timeout_seconds,
            "connect_args": {
                "server_settings": {
                    "statement_timeout": str(_s.db_statement_timeout_ms),
                    "idle_in_transaction_session_timeout": "300000",
                }
            },
        }
    ),
)
Session = async_sessionmaker(engine, expire_on_commit=False)


async def get_db():
    async with Session() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
