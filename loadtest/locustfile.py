"""Load test: publish events as fast as PyHook accepts them.

docker compose exec api pyhook create-tenant load     # prints the API key
PYHOOK_API_KEY=<key> uv run locust -f loadtest/locustfile.py --host http://localhost:8000
"""

import os

import httpx
from locust import HttpUser, constant, events, task
from locust.env import Environment

API_KEY = os.environ["PYHOOK_API_KEY"]
HEADERS = {"Authorization": f"Bearer {API_KEY}"}
# the URL as the worker sees it, inside the compose network
RECEIVER_URL = os.getenv("RECEIVER_URL", "http://mock-receiver:9000/webhook/load")


@events.test_start.add_listener
def register_endpoint(environment: Environment, **kwargs: object) -> None:
    # one endpoint, so every published event fans out to exactly one delivery
    body = {"url": RECEIVER_URL, "event_types": ["load.test"]}
    response = httpx.post(f"{environment.host}/v1/endpoints", json=body, headers=HEADERS)
    response.raise_for_status()


class Publisher(HttpUser):
    wait_time = constant(0)

    @task
    def publish(self) -> None:
        body = {"event_type": "load.test", "payload": {"order_id": 42, "amount": 1999}}
        self.client.post("/v1/events", json=body, headers=HEADERS)
