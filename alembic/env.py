"""Alembic runs migrations through the app's own async engine, so there is one database URL."""

import asyncio

from alembic import context
from sqlalchemy.engine import Connection

from pyhook.db import engine


def run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    async with engine.connect() as connection:
        await connection.run_sync(run_migrations)
    await engine.dispose()


asyncio.run(run_async_migrations())
