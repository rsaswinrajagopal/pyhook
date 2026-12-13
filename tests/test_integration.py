"""The happy paths, end to end: API, Postgres, dispatcher, PyQueue, worker, receiver."""

import json
import subprocess

import httpx

from conftest import assert_nothing_stuck, wait_for_status
from pyhook.config import MOCK_RECEIVER_URL
from pyhook.db import run_statement
from pyhook.signing import verify


async def register(api: httpx.AsyncClient, name: str, event_types: list[str]) -> dict:
    url = f"{MOCK_RECEIVER_URL}/webhook/{name}"
    response = await api.post("/v1/endpoints", json={"url": url, "event_types": event_types})
    assert response.status_code == 201
    return response.json()


async def publish(api: httpx.AsyncClient, event_type: str, idempotency_key: str = "") -> dict:
    headers = {"Idempotency-Key": idempotency_key} if idempotency_key else {}
    body = {"event_type": event_type, "payload": {"order_id": 42}}
    response = await api.post("/v1/events", json=body, headers=headers)
    assert response.status_code == 202
    return response.json()


async def delivery_ids(api: httpx.AsyncClient) -> list[str]:
    page = (await api.get("/v1/deliveries")).json()
    return [delivery["id"] for delivery in page["deliveries"]]


async def test_publish_is_delivered_with_a_valid_signature(
    client: httpx.AsyncClient, worker: subprocess.Popen
) -> None:
    created = await register(client, "shop", ["order.created"])
    event = await publish(client, "order.created")
    [delivery_id] = await delivery_ids(client)
    await wait_for_status(delivery_id, "succeeded")

    [request] = httpx.get(f"{MOCK_RECEIVER_URL}/received").json()
    headers = request["headers"]
    body = request["body"].encode()
    assert headers["webhook-id"] == event["event_id"]
    assert verify(
        created["secret"], body, headers["webhook-timestamp"], headers["webhook-signature"]
    )
    assert json.loads(body)["data"] == {"order_id": 42}
    await assert_nothing_stuck()


async def test_fan_out_reaches_exactly_the_subscribed_endpoints(
    client: httpx.AsyncClient, worker: subprocess.Popen
) -> None:
    await register(client, "orders", ["order.created"])
    await register(client, "everything", ["order.created", "order.paid"])
    await register(client, "payments", ["order.paid"])
    event = await publish(client, "order.created")
    assert event["deliveries_created"] == 2

    for delivery_id in await delivery_ids(client):
        await wait_for_status(delivery_id, "succeeded")
    received = httpx.get(f"{MOCK_RECEIVER_URL}/received").json()
    assert sorted(request["name"] for request in received) == ["everything", "orders"]
    await assert_nothing_stuck()


async def test_same_idempotency_key_twice_is_one_event(client: httpx.AsyncClient) -> None:
    await register(client, "shop", ["order.created"])
    first = await publish(client, "order.created", idempotency_key="order-42")
    second = await publish(client, "order.created", idempotency_key="order-42")
    assert second["event_id"] == first["event_id"]
    assert first["deliveries_created"] == 1
    assert second["deliveries_created"] == 0
    rows = await run_statement("SELECT count(*) AS events FROM events")
    assert rows[0]["events"] == 1


async def test_dead_delivery_can_be_replayed(
    client: httpx.AsyncClient, worker: subprocess.Popen
) -> None:
    httpx.put(f"{MOCK_RECEIVER_URL}/behaviour", params={"status_code": 503})
    await register(client, "shop", ["order.created"])
    await publish(client, "order.created")
    [delivery_id] = await delivery_ids(client)
    await wait_for_status(delivery_id, "dead", skipping_backoff=True)

    httpx.put(f"{MOCK_RECEIVER_URL}/behaviour", params={"status_code": 200})
    replay = await client.post(f"/v1/deliveries/{delivery_id}/replay")
    assert replay.status_code == 200
    await wait_for_status(delivery_id, "succeeded")

    detail = (await client.get(f"/v1/deliveries/{delivery_id}")).json()
    assert [attempt["status_code"] for attempt in detail["attempts"]] == [503] * 5 + [200]
    await assert_nothing_stuck()
