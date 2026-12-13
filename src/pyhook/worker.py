"""The PyQueue task that delivers one webhook: claim, sign, POST, record.

Run workers with `python -m pyqueue worker --import pyhook.worker`.
"""

import asyncio
import json
import random
import time
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from pyqueue.task import task
from sqlalchemy import text

from pyhook.config import logs
from pyhook.db import engine, run_statement
from pyhook.metrics import delivery_attempts_total, delivery_duration_seconds
from pyhook.signing import sign

BACKOFF_SECONDS = [30, 120, 600, 1800]
MAX_ATTEMPTS = 5
DISABLE_AFTER_FAILURES = 10
RETRY_AFTER_CAP_SECONDS = 60
TOTAL_TIMEOUT_SECONDS = 10
CONNECT_TIMEOUT_SECONDS = 2
SNIPPET_LENGTH = 1024
METRIC_RESULTS = {"succeeded": "success", "pending": "retry", "dead": "dead"}


@task
async def deliver(delivery_id: str) -> None:
    """What PyQueue runs. It never raises, so PyQueue always acks."""
    try:
        await deliver_once(UUID(delivery_id))
    except Exception:
        # Postgres owns retries: raising here would start PyQueue's own retry clock as well.
        # A row left in queued by this crash is picked up again by the sweep.
        logs.exception("delivery_crashed", delivery_id=delivery_id)
    finally:
        # PyQueue gives every async task a fresh event loop, and pooled connections can't outlive theirs
        await engine.dispose()


async def deliver_once(delivery_id: UUID) -> None:
    # the duplicate guard: only one claim can match, so a second copy of this task does nothing
    claimed = await run_statement(
        """
        UPDATE deliveries
        SET claimed_at = now(), updated_at = now()
        WHERE id = :delivery_id AND status = 'queued' AND claimed_at IS NULL
        RETURNING event_id, endpoint_id, attempt_count
        """,
        delivery_id=delivery_id,
    )
    if not claimed:
        logs.info("delivery_already_claimed", delivery_id=str(delivery_id))
        return
    delivery = claimed[0]

    rows = await run_statement(
        """
        SELECT endpoints.url, endpoints.secret, endpoints.status,
               events.event_type, events.payload, events.created_at
        FROM endpoints, events
        WHERE endpoints.id = :endpoint_id AND events.id = :event_id
        """,
        endpoint_id=delivery["endpoint_id"],
        event_id=delivery["event_id"],
    )
    target = rows[0]
    if target["status"] == "disabled":
        await run_statement(
            """
            UPDATE deliveries SET status = 'dead', queued_at = NULL, claimed_at = NULL, updated_at = now()
            WHERE id = :delivery_id
            """,
            delivery_id=delivery_id,
        )
        logs.info("delivery_dead", delivery_id=str(delivery_id), reason="endpoint_disabled")
        return

    event_id = str(delivery["event_id"])
    body = json.dumps(
        {
            "id": event_id,
            "type": target["event_type"],
            "created_at": target["created_at"].isoformat(),
            "data": target["payload"],  # asyncpg already decodes JSONB into a dict
        }
    ).encode()
    timestamp = int(time.time())
    headers = {
        "Content-Type": "application/json",
        "Webhook-Id": event_id,  # the same on every retry, so the receiver can drop duplicates
        "Webhook-Timestamp": str(timestamp),
        "Webhook-Signature": sign(target["secret"], timestamp, body),
    }
    attempt = await post_webhook(target["url"], body, headers)
    attempt_no = delivery["attempt_count"] + 1
    status, delay_seconds = decide_outcome(
        attempt["status_code"], attempt_no, attempt["retry_after"]
    )

    # the attempt, the delivery and the endpoint change together, or not at all
    async with engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO delivery_attempts
                  (delivery_id, attempt_no, started_at, duration_ms, status_code, error, response_snippet)
                VALUES
                  (:delivery_id, :attempt_no, :started_at, :duration_ms, :status_code, :error, :response_snippet)
            """),
            {
                "delivery_id": delivery_id,
                "attempt_no": attempt_no,
                "started_at": attempt["started_at"],
                "duration_ms": attempt["duration_ms"],
                "status_code": attempt["status_code"],
                "error": attempt["error"],
                "response_snippet": attempt["response_snippet"],
            },
        )
        await connection.execute(
            text("""
                UPDATE deliveries
                SET status = CAST(:status AS delivery_status),
                    attempt_count = attempt_count + 1,
                    next_attempt_at = now() + make_interval(secs => :delay_seconds),
                    queued_at = NULL, claimed_at = NULL, updated_at = now()
                WHERE id = :delivery_id
            """),
            {"status": status, "delay_seconds": delay_seconds, "delivery_id": delivery_id},
        )
        endpoint = {"endpoint_id": delivery["endpoint_id"], "limit": DISABLE_AFTER_FAILURES}
        if status == "succeeded":
            await connection.execute(
                text("UPDATE endpoints SET consecutive_failures = 0 WHERE id = :endpoint_id"),
                endpoint,
            )
        elif attempt["status_code"] == 410:
            # 410 Gone is the receiver telling us to stop
            await connection.execute(
                text("UPDATE endpoints SET status = 'disabled' WHERE id = :endpoint_id"), endpoint
            )
        else:
            # every other failure counts towards auto-disable at DISABLE_AFTER_FAILURES in a row
            await connection.execute(
                text("""
                    UPDATE endpoints
                    SET consecutive_failures = consecutive_failures + 1,
                        status = CASE WHEN consecutive_failures + 1 >= :limit THEN 'disabled' ELSE status END
                    WHERE id = :endpoint_id
                """),
                endpoint,
            )

    delivery_attempts_total.labels(result=METRIC_RESULTS[status]).inc()
    delivery_duration_seconds.observe(attempt["duration_ms"] / 1000)
    logs.info(
        "delivery_attempted",
        delivery_id=str(delivery_id),
        event_id=event_id,
        attempt_no=attempt_no,
        status_code=attempt["status_code"],
        error=attempt["error"],
        outcome=status,
    )


async def post_webhook(url: str, body: bytes, headers: dict[str, str]) -> dict[str, Any]:
    """POST once and describe what happened. Timeouts and connection errors are results, not exceptions."""
    started_at = datetime.now(UTC)
    clock_start = time.monotonic()
    status_code = None
    error = None
    response_snippet = None
    retry_after = None
    timeout = httpx.Timeout(TOTAL_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
    try:
        # httpx timeouts are per phase; asyncio.timeout caps the whole request at 10 s
        async with asyncio.timeout(TOTAL_TIMEOUT_SECONDS):
            # redirects are not followed: a public URL could bounce us to an internal one
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
                response = await client.post(url, content=body, headers=headers)
        status_code = response.status_code
        response_snippet = response.text[:SNIPPET_LENGTH]
        retry_after = response.headers.get("Retry-After")
    except (httpx.HTTPError, TimeoutError) as request_error:
        error = f"{type(request_error).__name__}: {request_error}"
    return {
        "started_at": started_at,
        "duration_ms": int((time.monotonic() - clock_start) * 1000),
        "status_code": status_code,
        "error": error,
        "response_snippet": response_snippet,
        "retry_after": retry_after,
    }


def decide_outcome(
    status_code: int | None, attempt_no: int, retry_after: str | None
) -> tuple[str, float]:
    """The delivery's next status, and for a retry, how many seconds to wait."""
    if status_code is not None and 200 <= status_code < 300:
        return "succeeded", 0
    if status_code == 410:
        return "dead", 0
    if attempt_no >= MAX_ATTEMPTS:
        return "dead", 0
    if status_code == 429 and retry_after is not None and retry_after.isdigit():
        return "pending", min(int(retry_after), RETRY_AFTER_CAP_SECONDS)
    # every other failure, 4xx included, retries on the same schedule
    base_seconds = BACKOFF_SECONDS[attempt_no - 1]
    # jitter, not cryptography: spreads retries so a recovering endpoint isn't hit all at once
    return "pending", base_seconds * random.uniform(0.8, 1.2)  # noqa: S311
