"""The HTTP API: the ten routes, the tenant auth, and the one error shape."""

import json
import secrets
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, cast
from uuid import UUID, uuid7

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST
from sqlalchemy import text

from pyhook import schemas
from pyhook.config import ENVIRONMENT, logs
from pyhook.db import engine, hash_api_key, redis_client, run_statement
from pyhook.metrics import deliveries_pending, events_published_total, render_metrics
from pyhook.ssrf import is_public_url


class AppError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message


def handle_app_error(request: Request, error: Exception) -> JSONResponse:
    app_error = cast(AppError, error)  # registered for AppError only
    return JSONResponse(
        status_code=app_error.status_code,
        content={"error": {"code": app_error.code, "message": app_error.message}},
    )


def handle_validation_error(request: Request, error: Exception) -> JSONResponse:
    # FastAPI's own 422 body has a different shape; turn it into ours
    problem = cast(RequestValidationError, error).errors()[0]
    message = f"{'.'.join(str(part) for part in problem['loc'])}: {problem['msg']}"
    return handle_app_error(request, AppError(422, "invalid_request", message))


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    logs.info("api_started", environment=ENVIRONMENT)
    yield
    await redis_client.aclose()
    await engine.dispose()
    logs.info("api_stopped")


app = FastAPI(title="PyHook", version="0.1.0", lifespan=lifespan)
app.add_exception_handler(AppError, handle_app_error)
app.add_exception_handler(RequestValidationError, handle_validation_error)


async def current_tenant(authorization: Annotated[str, Header()] = "") -> UUID:
    api_key = authorization.removeprefix("Bearer ")
    rows = await run_statement(
        "SELECT id FROM tenants WHERE api_key_hash = :api_key_hash",
        api_key_hash=hash_api_key(api_key),
    )
    if not rows:
        raise AppError(401, "unauthorized", "missing or invalid API key")
    return rows[0]["id"]


TenantId = Annotated[UUID, Depends(current_tenant)]


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> dict[str, str]:
    try:
        await run_statement("SELECT 1")
        await redis_client.ping()
    except Exception as error:
        logs.warning("readiness_failed", error=str(error))
        raise AppError(503, "not_ready", "postgres or redis is unreachable") from error
    return {"status": "ok"}


@app.get("/metrics")
async def metrics() -> Response:
    # read at scrape time, because Postgres is where the real backlog lives
    rows = await run_statement(
        "SELECT count(*) AS pending FROM deliveries WHERE status = 'pending'"
    )
    deliveries_pending.set(rows[0]["pending"])
    return Response(render_metrics(), media_type=CONTENT_TYPE_LATEST)


@app.post("/v1/endpoints", status_code=201)
async def create_endpoint(
    body: schemas.EndpointCreate, tenant_id: TenantId
) -> schemas.EndpointCreated:
    if not await is_public_url(body.url):
        raise AppError(422, "url_not_allowed", "URL must be https and resolve to a public address")
    secret = "whsec_" + secrets.token_hex(32)
    rows = await run_statement(
        """
        INSERT INTO endpoints (id, tenant_id, url, secret, event_types)
        VALUES (:id, :tenant_id, :url, :secret, :event_types)
        RETURNING *
        """,
        id=uuid7(),
        tenant_id=tenant_id,
        url=body.url,
        secret=secret,
        event_types=body.event_types,
    )
    logs.info("endpoint_created", endpoint_id=str(rows[0]["id"]), tenant_id=str(tenant_id))
    return schemas.EndpointCreated(endpoint=schemas.EndpointOut(**rows[0]), secret=secret)


@app.get("/v1/endpoints")
async def list_endpoints(tenant_id: TenantId) -> list[schemas.EndpointOut]:
    rows = await run_statement(
        "SELECT * FROM endpoints WHERE tenant_id = :tenant_id ORDER BY created_at",
        tenant_id=tenant_id,
    )
    return [schemas.EndpointOut(**row) for row in rows]


@app.delete("/v1/endpoints/{endpoint_id}", status_code=204)
async def disable_endpoint(endpoint_id: UUID, tenant_id: TenantId) -> None:
    rows = await run_statement(
        """
        UPDATE endpoints SET status = 'disabled'
        WHERE id = :endpoint_id AND tenant_id = :tenant_id
        RETURNING id
        """,
        endpoint_id=endpoint_id,
        tenant_id=tenant_id,
    )
    if not rows:
        raise AppError(404, "endpoint_not_found", "no such endpoint")


@app.post("/v1/events", status_code=202)
async def publish_event(
    body: schemas.EventCreate,
    tenant_id: TenantId,
    idempotency_key: Annotated[str | None, Header()] = None,
) -> schemas.EventAccepted:
    # one transaction: the event and all its deliveries exist together, or not at all
    async with engine.begin() as connection:
        inserted = await connection.execute(
            text("""
                INSERT INTO events (id, tenant_id, event_type, payload, idempotency_key)
                VALUES (:id, :tenant_id, :event_type, CAST(:payload AS JSONB), :idempotency_key)
                ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                RETURNING id
            """),
            {
                "id": uuid7(),
                "tenant_id": tenant_id,
                "event_type": body.event_type,
                "payload": json.dumps(body.payload),
                "idempotency_key": idempotency_key,
            },
        )
        event_id = inserted.scalar()
        if event_id is None:
            # the unique constraint says this key was used before: same key, same event
            existing = await connection.execute(
                text("""
                    SELECT id FROM events
                    WHERE tenant_id = :tenant_id AND idempotency_key = :idempotency_key
                """),
                {"tenant_id": tenant_id, "idempotency_key": idempotency_key},
            )
            return schemas.EventAccepted(event_id=existing.scalar_one(), deliveries_created=0)

        # the fan-out: one delivery row per active endpoint subscribed to this event type
        fanned_out = await connection.execute(
            text("""
                INSERT INTO deliveries (id, event_id, endpoint_id)
                SELECT gen_random_uuid(), :event_id, id FROM endpoints
                WHERE tenant_id = :tenant_id AND status = 'active' AND :event_type = ANY(event_types)
            """),
            {"event_id": event_id, "tenant_id": tenant_id, "event_type": body.event_type},
        )

    events_published_total.labels(event_type=body.event_type).inc()
    logs.info("event_published", event_id=str(event_id), deliveries=fanned_out.rowcount)
    return schemas.EventAccepted(event_id=event_id, deliveries_created=fanned_out.rowcount)


@app.get("/v1/deliveries")
async def list_deliveries(
    tenant_id: TenantId,
    status: schemas.DeliveryStatus | None = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before: str | None = None,
) -> schemas.DeliveryPage:
    before_created_at = None
    before_id = None
    if before is not None:
        try:
            created_at_text, id_text = before.split(",")
            before_created_at = datetime.fromisoformat(created_at_text)
            before_id = UUID(id_text)
        except ValueError as error:
            raise AppError(422, "invalid_cursor", "before must be <created_at>,<id>") from error

    # keyset pagination: "rows older than the last one I saw", which stays fast on page 1,000
    rows = await run_statement(
        """
        SELECT d.* FROM deliveries d JOIN endpoints e ON e.id = d.endpoint_id
        WHERE e.tenant_id = :tenant_id
          AND (CAST(:status AS delivery_status) IS NULL OR d.status = CAST(:status AS delivery_status))
          AND (CAST(:before_created_at AS TIMESTAMPTZ) IS NULL
               OR (d.created_at, d.id) < (CAST(:before_created_at AS TIMESTAMPTZ), CAST(:before_id AS UUID)))
        ORDER BY d.created_at DESC, d.id DESC
        LIMIT :limit
        """,
        tenant_id=tenant_id,
        status=status,
        before_created_at=before_created_at,
        before_id=before_id,
        limit=limit,
    )
    next_cursor = None
    if len(rows) == limit:
        next_cursor = f"{rows[-1]['created_at'].isoformat()},{rows[-1]['id']}"
    deliveries = [schemas.DeliveryOut(**row) for row in rows]
    return schemas.DeliveryPage(deliveries=deliveries, next_cursor=next_cursor)


@app.get("/v1/deliveries/{delivery_id}")
async def get_delivery(delivery_id: UUID, tenant_id: TenantId) -> schemas.DeliveryDetail:
    rows = await run_statement(
        """
        SELECT d.* FROM deliveries d JOIN endpoints e ON e.id = d.endpoint_id
        WHERE d.id = :delivery_id AND e.tenant_id = :tenant_id
        """,
        delivery_id=delivery_id,
        tenant_id=tenant_id,
    )
    if not rows:
        raise AppError(404, "delivery_not_found", "no such delivery")
    attempts = await run_statement(
        "SELECT * FROM delivery_attempts WHERE delivery_id = :delivery_id ORDER BY attempt_no",
        delivery_id=delivery_id,
    )
    return schemas.DeliveryDetail(
        delivery=schemas.DeliveryOut(**rows[0]),
        attempts=[schemas.AttemptOut(**attempt) for attempt in attempts],
    )


@app.post("/v1/deliveries/{delivery_id}/replay")
async def replay_delivery(delivery_id: UUID, tenant_id: TenantId) -> schemas.DeliveryOut:
    # attempt_count is kept: the history keeps counting across replays
    rows = await run_statement(
        """
        UPDATE deliveries d
        SET status = 'pending', next_attempt_at = now(), claimed_at = NULL, queued_at = NULL,
            updated_at = now()
        FROM endpoints e
        WHERE d.id = :delivery_id AND e.id = d.endpoint_id AND e.tenant_id = :tenant_id
          AND d.status IN ('succeeded', 'dead')
        RETURNING d.*
        """,
        delivery_id=delivery_id,
        tenant_id=tenant_id,
    )
    if not rows:
        raise AppError(409, "not_replayable", "only a succeeded or dead delivery can be replayed")
    logs.info("delivery_replayed", delivery_id=str(delivery_id))
    return schemas.DeliveryOut(**rows[0])
