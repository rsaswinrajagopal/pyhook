# ADR 0002: Retries live in Postgres, and PyQueue always acks

**Status:** accepted

## Context

PyQueue has its own retry logic: a task that raises goes to `queue:delayed` and runs again after
`2 ** retries` seconds, then lands in `queue:dead_letter`. A webhook delivery needs a different
schedule (30 s, 2 min, 10 min, 30 min), has to honour `Retry-After`, and has to show its history
to the tenant.

If both mechanisms are live, one failure starts two retry clocks that disagree, and the receiver
gets duplicate sends that no table records.

## Decision

The worker's PyQueue handler never raises. Success, HTTP failure, timeout and unexpected
exception all end with the handler returning normally, so PyQueue acks. The outcome is written
to Postgres instead: an append-only `delivery_attempts` row, and the delivery goes to
`succeeded`, `dead`, or back to `pending` with `next_attempt_at` set by the backoff (±20%
jitter). The dispatcher picks it up again when it is due.

Every non-2xx answer except 410 is retried, 4xx included. Telling "bad request" apart from "your
endpoint is briefly broken" is guesswork, and one rule is easier to explain to a customer.

## Consequences

- There is one retry clock, and it is visible: `GET /v1/deliveries/{id}` shows every attempt.
- `queue:dead_letter` is only a safety net for bugs. `deliveries.status = 'dead'` is the real end.
- A crash inside the handler leaves the row in `queued`; the sweep recovers it.
