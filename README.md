# PyHook

**A multi-tenant webhook delivery service where Postgres is the source of truth and Redis is only the
execution layer, so losing Redis costs speed, not deliveries.**

Tenants register HTTPS endpoints and publish events over a REST API. Each event fans out to one
delivery per subscribed endpoint. Deliveries are signed, POSTed, retried with backoff, swept back
when stuck, and can be replayed. Built with FastAPI, PostgreSQL, SQLAlchemy Core and
[PyQueue](https://github.com/rsaswinrajagopal/pyqueue), my Redis task queue.

```mermaid
flowchart LR
    Client["Tenant"] -->|POST /v1/events| API
    API -->|"one transaction:<br/>event + deliveries"| PG[(Postgres)]
    Dispatcher -->|"pending → queued<br/>SKIP LOCKED"| PG
    Dispatcher -->|"delivery_id<br/>(after commit)"| Redis[(Redis / PyQueue)]
    Redis --> Worker
    Worker -->|"claim, record attempt"| PG
    Worker -->|"signed POST"| Receiver["Tenant endpoint"]
    Sweep["Sweep (in dispatcher)"] -->|"queued > 5 min → pending"| PG
```

## How a delivery moves

```
pending ──dispatcher──► queued ──worker──► succeeded
   ▲                       ├──► dead      (410, 5 attempts used, or endpoint disabled)
   │                       └──► pending   (retryable failure, next_attempt_at set)
   └──── sweep: queued for over 5 minutes
succeeded / dead ──replay──► pending
```

1. **Publish.** One transaction inserts the event and one `deliveries` row per subscribed endpoint.
   The request never touches Redis. The deliveries table *is* the outbox, so a commit means every
   delivery exists.
2. **Dispatch.** Every 200 ms the dispatcher marks up to 100 due rows `queued` with
   `FOR UPDATE SKIP LOCKED`, so several dispatchers never grab the same row. It **commits first**,
   then pushes each `delivery_id` to PyQueue.
3. **Claim.** The worker runs `UPDATE ... SET claimed_at = now() WHERE status = 'queued' AND
   claimed_at IS NULL`. Zero rows means another copy already has it, so a duplicate task does nothing.
4. **Send.** It signs the body, POSTs with a 2 s connect / 10 s total timeout, records an
   append-only `delivery_attempts` row, and moves the delivery on, all in one transaction.
5. **Retry.** Postgres owns the retry clock: 30 s, 2 min, 10 min, 30 min (±20% jitter), and `dead`
   after 5 attempts. 429 honours `Retry-After`, capped at 60 s. 410 kills the delivery and disables
   the endpoint. Ten failures in a row disable it too. The PyQueue handler **always acks**, so
   PyQueue's own retries never start ([ADR 0002](docs/adr/0002-retries-live-in-postgres.md)).
6. **Sweep.** Every 30 s, anything `queued` for over 5 minutes goes back to `pending`. No live
   attempt lasts that long, so this one statement recovers a dead dispatcher, a worker killed
   mid-POST, and a flushed Redis ([ADR 0001](docs/adr/0001-postgres-is-the-source-of-truth.md)).

Delivery is **at-least-once**. Exactly-once is impossible over a network: a worker can die after
the receiver answered but before the result was saved. Every request therefore carries a stable
`Webhook-Id` (the event ID), and receivers dedupe on it.

## Verifying a webhook

Each request carries three headers:

| Header | Value |
|---|---|
| `Webhook-Id` | the event ID, the same on every retry |
| `Webhook-Timestamp` | unix seconds when this attempt was signed |
| `Webhook-Signature` | `v1=` + hex HMAC-SHA256 of `"{timestamp}.{raw body}"`, keyed by the endpoint secret |

```python
from pyhook.signing import verify

ok = verify(secret, raw_body, headers["Webhook-Timestamp"], headers["Webhook-Signature"])
```

The timestamp is inside the signature and must be under five minutes old, which stops replay
attacks. The comparison uses `hmac.compare_digest`, which stops timing attacks.

## Quick start

```bash
docker compose up -d --build                        # 8 services; migrations run on API start
docker compose exec api pyhook create-tenant acme   # prints an API key, once
export KEY=pyhook_...

curl -X POST localhost:8000/v1/endpoints -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -d '{"url": "http://mock-receiver:9000/webhook/acme", "event_types": ["order.created"]}'

curl -X POST localhost:8000/v1/events -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -H "Idempotency-Key: order-42" \
  -d '{"event_type": "order.created", "payload": {"order_id": 42}}'

curl localhost:8000/v1/deliveries -H "Authorization: Bearer $KEY"
docker compose logs mock-receiver                   # the signed POST arrived
```

Grafana is on [localhost:3000](http://localhost:3000) (admin / admin) with the PyHook dashboard
already loaded, and Prometheus is on [localhost:9090](http://localhost:9090). Plain `http://` is
accepted only for the mock receiver, and only when `PYHOOK_ENVIRONMENT=dev`.

## API

Every `/v1` route needs `Authorization: Bearer <key>` and only sees the caller's own data.
Errors always look like `{"error": {"code": "...", "message": "..."}}`.

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/endpoints` | Register an endpoint. SSRF-checked. Returns the signing secret **once** |
| GET | `/v1/endpoints` | List endpoints |
| DELETE | `/v1/endpoints/{id}` | Soft delete: `status = 'disabled'` |
| POST | `/v1/events` | Publish. Optional `Idempotency-Key`. **202** with `event_id` and delivery count |
| GET | `/v1/deliveries` | `?status=`, `?limit=`, keyset cursor `?before=<created_at>,<id>` |
| GET | `/v1/deliveries/{id}` | One delivery with every attempt |
| POST | `/v1/deliveries/{id}/replay` | From `succeeded` or `dead` only, else 409 |
| GET | `/healthz` · `/readyz` · `/metrics` | Up · Postgres and Redis reachable · Prometheus |

**Idempotency** is the `UNIQUE (tenant_id, idempotency_key)` constraint with `ON CONFLICT DO
NOTHING`. Two racing requests cannot both win, because the database decides, not application code.

**SSRF.** Endpoint URLs must be `https://`, and every address the host resolves to must be outside
`10/8`, `172.16/12`, `192.168/16`, `127/8`, `169.254/16`, `::1` and `fc00::/7`. Redirects are never
followed.

## Tests

```bash
docker compose up -d postgres redis
uv sync && uv run alembic upgrade head
uv run pytest            # Linux or macOS: the chaos tests use SIGKILL
```

| File | Proves |
|---|---|
| `test_unit.py` | signature round trip · tampered body rejected · stale timestamp rejected · SSRF ranges |
| `test_integration.py` | publish → signed delivery · fan-out to exactly the subscribed endpoints · same idempotency key → one event · replay from `dead` |
| `test_chaos.py` | receiver 500 → retries → `dead` · SIGKILL a worker mid-POST → delivered anyway · flush Redis → nothing lost |

Every end-to-end test finishes with `assert_nothing_stuck()`: no delivery left in `pending` or
`queued`. The tests run the real dispatcher, PyQueue workers and mock receiver as subprocesses.

## Load test (Locust)

The whole stack (all eight containers plus Locust) on one desktop: AMD Ryzen 5 2600 (6 cores /
12 threads), 32 GB RAM, Docker Desktop. 50 Locust users published events with no wait between
requests for 60 s, then 25 s more. Every event fanned out to the mock receiver, which answered 200.

| Measurement | Result |
|---|---|
| Publish throughput (`POST /v1/events`) | **188 requests/s**, 0 failures (10,665 in 60 s) |
| Publish latency at 50 users | p50 250 ms · p99 **650 ms** |
| Delivery throughput, sustained | **64 deliveries/s** (4 worker processes) |
| Delivery throughput, best second | 124 deliveries/s |
| Webhook POST time | p50 14 ms · p99 48 ms |
| Outcome | **19,599 / 19,599 succeeded**, 0 stuck, 0 dead, 0 duplicate sends |

| Container | CPU during the run |
|---|---|
| worker | 206% |
| postgres | 197% |
| api | 99% (one uvicorn process, one core) |
| dispatcher | 18% |
| redis | 10% |

**The bottleneck was the workers.** The API accepted events three times faster than the workers
delivered them, so a backlog built up and took about four minutes to drain. Nothing was lost while
it waited: the rows sat in `queued` and their tasks in PyQueue's `queue:pending`. Each task takes
about 62 ms, but the POST is only 14 ms of that. The rest is mostly per-task setup: PyQueue runs
every async task in a fresh `asyncio.run()`, so each task opens a new Postgres connection, and
Postgres starts a new backend process for each one. More worker processes or a connection pooler
(PgBouncer) are the cheapest fixes. Full method and notes: [docs/benchmarks.md](docs/benchmarks.md).

To run it yourself:

```bash
docker compose up -d
docker compose exec api pyhook create-tenant load        # prints the API key
PYHOOK_API_KEY=<key> uv run locust -f loadtest/locustfile.py --host http://localhost:8000 \
  --headless -u 50 -r 25 -t 60s
```

## Known gaps

- **One slow endpoint can starve the worker pool.** Per-endpoint queues or a concurrency cap would fix it.
- **Endpoints that keep failing are auto-disabled after ten failures in a row.** A circuit breaker is the proper version.
- **SSRF is checked at registration, not at delivery time,** so DNS rebinding is still open.

## Layout

```
src/pyhook/
  app.py            the ten routes, tenant auth, the one error shape
  dispatcher.py     pending → queued → PyQueue, and the stuck sweep
  worker.py         the PyQueue task: claim → sign → POST → record
  signing.py        sign() and verify()
  ssrf.py           is_public_url()
  schemas.py        request and response models
  db.py             the engine, the Redis client, create_tenant()
  metrics.py        the four Prometheus metrics
  config.py         settings from the environment, logging
  mock_receiver.py  a fake customer endpoint whose answers can be changed at runtime
alembic/            the schema, as raw SQL
tests/  loadtest/  ops/  docs/adr/
```
