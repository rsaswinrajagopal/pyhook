"""Break things on purpose, then prove no delivery was lost or left stuck."""

import asyncio
import signal
import subprocess

import httpx

from conftest import (
    assert_nothing_stuck,
    start_worker,
    stop_process,
    wait_for_status,
)
from pyhook.config import MOCK_RECEIVER_URL
from pyhook.db import redis_client, run_statement
from pyhook.dispatcher import sweep_stuck_deliveries


async def setup_one_delivery(api: httpx.AsyncClient) -> str:
    url = f"{MOCK_RECEIVER_URL}/webhook/shop"
    await api.post("/v1/endpoints", json={"url": url, "event_types": ["order.created"]})
    await api.post("/v1/events", json={"event_type": "order.created", "payload": {"order_id": 1}})
    page = (await api.get("/v1/deliveries")).json()
    return page["deliveries"][0]["id"]


async def sweep_as_if_five_minutes_passed() -> None:
    """Age every queued row past the sweep threshold, then run the dispatcher's real sweep."""
    await run_statement(
        "UPDATE deliveries SET queued_at = now() - interval '6 minutes' WHERE status = 'queued'"
    )
    assert await sweep_stuck_deliveries() > 0


async def test_receiver_500_retries_until_dead(
    client: httpx.AsyncClient, worker: subprocess.Popen
) -> None:
    httpx.put(f"{MOCK_RECEIVER_URL}/behaviour", params={"status_code": 500})
    delivery_id = await setup_one_delivery(client)
    await wait_for_status(delivery_id, "dead", skipping_backoff=True)

    detail = (await client.get(f"/v1/deliveries/{delivery_id}")).json()
    assert detail["delivery"]["attempt_count"] == 5
    assert [attempt["status_code"] for attempt in detail["attempts"]] == [500] * 5
    endpoints = (await client.get("/v1/endpoints")).json()
    assert endpoints[0]["consecutive_failures"] == 5
    await assert_nothing_stuck()


async def test_sigkill_worker_mid_delivery_loses_nothing(
    client: httpx.AsyncClient, worker: subprocess.Popen
) -> None:
    httpx.put(f"{MOCK_RECEIVER_URL}/behaviour", params={"delay_seconds": 5})
    delivery_id = await setup_one_delivery(client)
    for _ in range(100):
        if httpx.get(f"{MOCK_RECEIVER_URL}/received").json():
            break
        await asyncio.sleep(0.1)

    # the POST is in flight: kill the worker with no chance to record anything
    stop_process(worker, signal.SIGKILL)
    rows = await run_statement("SELECT status FROM deliveries WHERE id = :id", id=delivery_id)
    assert rows[0]["status"] == "queued"

    httpx.put(f"{MOCK_RECEIVER_URL}/behaviour", params={"delay_seconds": 0})
    replacement = start_worker()
    try:
        await sweep_as_if_five_minutes_passed()
        await wait_for_status(delivery_id, "succeeded")
    finally:
        stop_process(replacement)

    # at-least-once: the receiver saw it twice, under one Webhook-Id it can dedupe on
    received = httpx.get(f"{MOCK_RECEIVER_URL}/received").json()
    assert len(received) == 2
    assert received[0]["headers"]["webhook-id"] == received[1]["headers"]["webhook-id"]
    await assert_nothing_stuck()


async def test_redis_flush_loses_nothing(client: httpx.AsyncClient) -> None:
    url = f"{MOCK_RECEIVER_URL}/webhook/shop"
    await client.post("/v1/endpoints", json={"url": url, "event_types": ["order.created"]})
    for order_id in range(5):
        body = {"event_type": "order.created", "payload": {"order_id": order_id}}
        await client.post("/v1/events", json=body)
    # no worker is running yet, so the five tasks sit in Redis until we wipe them
    for _ in range(50):
        rows = await run_statement(
            "SELECT count(*) AS queued FROM deliveries WHERE status = 'queued'"
        )
        if rows[0]["queued"] == 5:
            break
        await asyncio.sleep(0.2)
    await redis_client.flushall()

    worker = start_worker()
    try:
        await sweep_as_if_five_minutes_passed()
        page = (await client.get("/v1/deliveries")).json()
        for delivery in page["deliveries"]:
            await wait_for_status(delivery["id"], "succeeded")
    finally:
        stop_process(worker)
    assert len(httpx.get(f"{MOCK_RECEIVER_URL}/received").json()) == 5
    await assert_nothing_stuck()
