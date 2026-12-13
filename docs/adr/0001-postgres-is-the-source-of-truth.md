# ADR 0001: Postgres is the source of truth, Redis is the execution layer

**Status:** accepted

## Context

A webhook service has to remember every delivery it owes, even while things crash. PyQueue already
moves work between processes over Redis, and it is fast. But Redis holds that work in memory, and
a flush, a failover or a lost task list removes it without a trace.

## Decision

Every delivery is a row in Postgres before anything else happens. The publish request writes the
event and one `deliveries` row per subscribed endpoint in one transaction, and never touches
Redis. A separate dispatcher moves due rows to `queued`, **commits**, and only then pushes their
IDs to PyQueue. A task carries one field, `delivery_id`; the worker loads everything else from
Postgres.

A row left in `queued` for five minutes is swept back to `pending`. No live attempt can take
that long (the POST times out at 10 s), so such a row is provably lost.

## Consequences

- Losing Redis costs speed, not deliveries. The flush-Redis chaos test proves it.
- The `deliveries` table *is* the outbox. There is no dual write to keep in sync.
- A task can arrive twice (PyQueue reclaims, the sweep re-queues). The claim `UPDATE ... WHERE
  claimed_at IS NULL` makes the second copy do nothing.
- Recovery of a lost task takes up to five minutes. That is slow, but it is simple and it is
  always correct.
