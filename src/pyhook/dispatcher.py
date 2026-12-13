"""The dispatcher: moves due deliveries into PyQueue, and sweeps stuck ones back to pending.

Run it with `python -m pyhook.dispatcher`. Any number of copies can run side by side.
"""

import asyncio
import time

from pyhook.config import logs
from pyhook.db import run_statement
from pyhook.worker import deliver

DISPATCH_INTERVAL_SECONDS = 0.2
SWEEP_INTERVAL_SECONDS = 30
BATCH_SIZE = 100


async def dispatch_due_deliveries() -> int:
    """Mark up to BATCH_SIZE due deliveries as queued, commit, then hand each one to PyQueue."""
    # SKIP LOCKED: a row another dispatcher has locked is skipped, not waited on, so each row goes to exactly one
    rows = await run_statement(
        """
        WITH due AS (
          SELECT id FROM deliveries
          WHERE status = 'pending' AND next_attempt_at <= now()
          ORDER BY next_attempt_at
          LIMIT :batch_size
          FOR UPDATE SKIP LOCKED
        )
        UPDATE deliveries d
        SET status = 'queued', queued_at = now(), updated_at = now()
        FROM due WHERE d.id = due.id
        RETURNING d.id
        """,
        batch_size=BATCH_SIZE,
    )
    # run_statement has committed by now. A crash before the push leaves rows in queued,
    # which the sweep recovers; pushing first could send work that never committed.
    for row in rows:
        deliver.delay(str(row["id"]))
        logs.info("delivery_queued", delivery_id=str(row["id"]))
    return len(rows)


async def sweep_stuck_deliveries() -> int:
    """Return deliveries that sat in queued for over five minutes to pending."""
    # no live attempt can last five minutes (the POST times out at 10 s), so these are lost:
    # a dispatcher died before pushing, a worker died mid-POST, or Redis was flushed
    rows = await run_statement(
        """
        UPDATE deliveries
        SET status = 'pending', claimed_at = NULL, queued_at = NULL, updated_at = now()
        WHERE status = 'queued' AND queued_at < now() - interval '5 minutes'
        RETURNING id
        """
    )
    for row in rows:
        logs.warning("delivery_swept", delivery_id=str(row["id"]))
    return len(rows)


async def run_forever() -> None:
    logs.info("dispatcher_started")
    last_sweep_at = 0.0
    while True:
        try:
            if time.monotonic() - last_sweep_at >= SWEEP_INTERVAL_SECONDS:
                await sweep_stuck_deliveries()
                last_sweep_at = time.monotonic()
            await dispatch_due_deliveries()
        except Exception as error:
            # Postgres or Redis being down must not end the loop; the next tick tries again
            logs.error("dispatcher_tick_failed", error=str(error))
        await asyncio.sleep(DISPATCH_INTERVAL_SECONDS)


if __name__ == "__main__":
    asyncio.run(run_forever())
