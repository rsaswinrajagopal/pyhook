"""Shared fixtures: a clean database, the background processes, and an authenticated client."""

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections.abc import AsyncGenerator, Generator

import httpx
import pytest

from pyhook.app import app
from pyhook.config import MOCK_RECEIVER_URL
from pyhook.db import create_tenant, engine, redis_client, run_statement


def start_process(*arguments: str) -> subprocess.Popen:
    # a session of its own, so one killpg reaches PyQueue's master and all its worker children
    return subprocess.Popen([sys.executable, "-m", *arguments], start_new_session=True)  # noqa: S603


def stop_process(process: subprocess.Popen, kill_signal: int = signal.SIGTERM) -> None:
    if process.poll() is None:
        os.killpg(process.pid, kill_signal)
    process.wait()


def start_worker() -> subprocess.Popen:
    return start_process("pyqueue", "worker", "--concurrency", "2", "--import", "pyhook.worker")


@pytest.fixture(scope="session")
def mock_receiver() -> Generator[None]:
    process = start_process("uvicorn", "pyhook.mock_receiver:app", "--port", "9000")
    for _ in range(50):
        try:
            httpx.get(f"{MOCK_RECEIVER_URL}/received")
            break
        except httpx.ConnectError:
            time.sleep(0.2)
    yield
    stop_process(process)


@pytest.fixture(scope="session")
def dispatcher() -> Generator[None]:
    process = start_process("pyhook.dispatcher")
    yield
    stop_process(process)


@pytest.fixture
def worker() -> Generator[subprocess.Popen]:
    process = start_worker()
    yield process
    stop_process(process)


@pytest.fixture
async def client(mock_receiver: None, dispatcher: None) -> AsyncGenerator[httpx.AsyncClient]:
    await run_statement("TRUNCATE delivery_attempts, deliveries, events, endpoints, tenants")
    await redis_client.flushdb()
    httpx.put(f"{MOCK_RECEIVER_URL}/behaviour", params={"status_code": 200})
    httpx.delete(f"{MOCK_RECEIVER_URL}/received")
    api_key = await create_tenant("test-tenant")
    transport = httpx.ASGITransport(app=app)
    headers = {"Authorization": f"Bearer {api_key}"}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as api:
        yield api
    # each test gets a new event loop, and pooled connections can't move between loops
    await engine.dispose()
    await redis_client.aclose()


async def wait_for_status(
    delivery_id: str, status: str, skipping_backoff: bool = False, timeout_seconds: float = 30
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if skipping_backoff:
            # retries are due in minutes; tests make them due now
            await run_statement(
                "UPDATE deliveries SET next_attempt_at = now() WHERE status = 'pending'"
            )
        rows = await run_statement("SELECT status FROM deliveries WHERE id = :id", id=delivery_id)
        if rows[0]["status"] == status:
            return
        await asyncio.sleep(0.2)
    raise AssertionError(f"delivery {delivery_id} never reached {status}")


async def assert_nothing_stuck() -> None:
    rows = await run_statement(
        "SELECT count(*) AS stuck FROM deliveries WHERE status IN ('pending', 'queued')"
    )
    assert rows[0]["stuck"] == 0
