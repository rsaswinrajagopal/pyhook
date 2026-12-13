"""The whole schema: two enums, five tables, one partial index.

Revision ID: 0001
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # one statement per execute: asyncpg runs each one as a prepared statement
    op.execute("CREATE TYPE delivery_status AS ENUM ('pending', 'queued', 'succeeded', 'dead')")
    op.execute("CREATE TYPE endpoint_status AS ENUM ('active', 'disabled')")

    op.execute("""
        CREATE TABLE tenants (
          id           UUID PRIMARY KEY,
          name         TEXT NOT NULL,
          api_key_hash TEXT NOT NULL UNIQUE,          -- hash only, never the key
          created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)

    op.execute("""
        CREATE TABLE endpoints (
          id                   UUID PRIMARY KEY,
          tenant_id            UUID NOT NULL REFERENCES tenants(id),
          url                  TEXT NOT NULL,
          secret               TEXT NOT NULL,          -- HMAC key, stored plaintext
          event_types          TEXT[] NOT NULL,
          status               endpoint_status NOT NULL DEFAULT 'active',
          consecutive_failures INT NOT NULL DEFAULT 0,
          created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)

    op.execute("""
        CREATE TABLE events (
          id              UUID PRIMARY KEY,
          tenant_id       UUID NOT NULL REFERENCES tenants(id),
          event_type      TEXT NOT NULL,
          payload         JSONB NOT NULL,
          idempotency_key TEXT,
          created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
          UNIQUE (tenant_id, idempotency_key)          -- NULL keys are distinct, so the header stays optional
        )
    """)

    op.execute("""
        CREATE TABLE deliveries (
          id              UUID PRIMARY KEY,
          event_id        UUID NOT NULL REFERENCES events(id),
          endpoint_id     UUID NOT NULL REFERENCES endpoints(id),
          status          delivery_status NOT NULL DEFAULT 'pending',
          attempt_count   INT NOT NULL DEFAULT 0,
          next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
          queued_at       TIMESTAMPTZ,                 -- set by the dispatcher
          claimed_at      TIMESTAMPTZ,                 -- set by the worker; NULL = nobody has it
          created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
          updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
          UNIQUE (event_id, endpoint_id)               -- exactly one delivery per event per endpoint
        )
    """)

    # the only index that matters: the dispatcher scans pending rows, already ordered by due time
    op.execute(
        "CREATE INDEX deliveries_due_idx ON deliveries (next_attempt_at) WHERE status = 'pending'"
    )

    op.execute("""
        CREATE TABLE delivery_attempts (
          id               BIGSERIAL PRIMARY KEY,
          delivery_id      UUID NOT NULL REFERENCES deliveries(id),
          attempt_no       INT NOT NULL,
          started_at       TIMESTAMPTZ NOT NULL,
          duration_ms      INT,
          status_code      INT,                        -- NULL on timeout or connection error
          error            TEXT,
          response_snippet TEXT                        -- first 1 KB only
        )
    """)


def downgrade() -> None:
    op.execute("DROP TABLE delivery_attempts")
    op.execute("DROP TABLE deliveries")
    op.execute("DROP TABLE events")
    op.execute("DROP TABLE endpoints")
    op.execute("DROP TABLE tenants")
    op.execute("DROP TYPE endpoint_status")
    op.execute("DROP TYPE delivery_status")
