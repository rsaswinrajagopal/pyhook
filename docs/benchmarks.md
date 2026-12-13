# Benchmarks

One machine, one run, real numbers. These say where PyHook runs out of capacity first, not how
fast it could be after tuning.

## Hardware

| | |
|---|---|
| CPU | AMD Ryzen 5 2600, 6 cores / 12 threads |
| RAM | 32 GB (Docker Desktop VM: 12 CPUs, 15.6 GB) |
| Host | Windows 10, Docker Desktop. Every container and Locust ran on this one machine |
| Stack | `docker compose up` as committed: 1 API process, 1 dispatcher, 1 worker container with 4 PyQueue processes |

## Method

1. `docker compose up -d`, then `docker compose exec api pyhook create-tenant load`.
2. `loadtest/locustfile.py` registers one endpoint (the mock receiver, answering 200 at once),
   then 50 Locust users publish `load.test` events with no wait between requests, for 60 s.
3. A second, 25 s run followed; Locust registered a second endpoint, so those events fanned out
   to two deliveries each.
4. After the publishers stopped, the backlog was left to drain. The numbers below come from Locust's
   summary, from `delivery_attempts` in Postgres, and from `docker stats` mid-run.

## Results

| Measurement | Result |
|---|---|
| Publish throughput (`POST /v1/events`) | **188 requests/s**, 0 failures (10,665 in 60 s) |
| Publish latency at 50 users | p50 250 ms · p99 **650 ms** |
| Delivery throughput, sustained | **64 deliveries/s** (19,579 attempts over 306 s of continuous backlog) |
| Delivery throughput, best second | 124 deliveries/s |
| Webhook POST time (worker → receiver) | p50 14 ms · p99 48 ms |
| Outcome | 19,599 succeeded · 0 left in `pending` or `queued` · 0 dead · attempts = deliveries, so no duplicate sends |

CPU from `docker stats` during the run:

| Container | CPU |
|---|---|
| worker (4 processes) | 206% |
| postgres | 197% |
| api | 99% |
| dispatcher | 18% |
| redis | 10% |

## Where the bottleneck was

**The workers.** The API accepted events three times faster than the workers delivered them, so the
backlog grew for the whole run and took about four minutes to drain. Nothing was lost while it waited.
The rows sat in `queued`, and their tasks sat in PyQueue's `queue:pending`.

A worker process handles one task at a time, so 4 processes at 64/s means about 62 ms per task.
Only 14 ms of that is the POST. Most of the rest is per-task setup (this split is inferred, not
profiled). PyQueue runs every async task inside a fresh `asyncio.run()`, and connections can't
outlive their event loop, so every task opens a new Postgres connection and a new HTTP client.
That is also why Postgres is busy: it starts a new backend process for every connection.

The API is the next limit. One uvicorn process sat at 100% of one core.

What would move the numbers, cheapest first: more worker processes (`--concurrency`), a
connection pooler such as PgBouncer in front of Postgres, more API processes, and finally a
long-lived event loop per PyQueue worker process (a PyQueue change).
