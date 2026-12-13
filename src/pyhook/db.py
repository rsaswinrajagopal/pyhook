"""The database engine and the Redis client, created once per process."""

import hashlib
import secrets
import uuid
from typing import Any

import redis.asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from pyhook.config import DATABASE_URL, REDIS_URL

engine = create_async_engine(
    DATABASE_URL,
    pool_size=10,
    max_overflow=10,
    pool_pre_ping=True,
)

redis_client = redis.asyncio.from_url(REDIS_URL, decode_responses=True)


async def run_statement(statement: str, **parameters: Any) -> list[dict[str, Any]]:
    """Run one statement in its own transaction and return any rows."""
    async with engine.begin() as connection:
        result = await connection.execute(text(statement), parameters)
        if not result.returns_rows:
            return []
        return [dict(row) for row in result.mappings()]


def hash_api_key(api_key: str) -> str:
    # API keys are long random strings, so a fast hash is enough; slow hashes are for human passwords
    return hashlib.sha256(api_key.encode()).hexdigest()


async def create_tenant(name: str) -> str:
    """Insert a tenant and return its API key. Only the hash is stored, so the key is shown once."""
    api_key = "pyhook_" + secrets.token_urlsafe(32)
    await run_statement(
        "INSERT INTO tenants (id, name, api_key_hash) VALUES (:id, :name, :api_key_hash)",
        id=uuid.uuid7(),
        name=name,
        api_key_hash=hash_api_key(api_key),
    )
    return api_key
