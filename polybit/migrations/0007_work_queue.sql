-- A leased work queue for extensions (polybit/workqueue.py).
--
-- Items wait in a named queue. Workers claim them under a lease and renew it while
-- they run; an item whose lease runs out goes back to the queue. Nothing here moves
-- PB: an extension that charges for work settles in the same transaction as
-- complete() / cancel() / the reaper's on_failed hook.
CREATE TABLE work_items (
    id               BIGSERIAL   PRIMARY KEY,
    queue            TEXT        NOT NULL CHECK (queue ~ '^[a-z0-9][a-z0-9_.:-]{0,63}$'),
    lane             TEXT        NOT NULL DEFAULT '' CHECK (char_length(lane) <= 64),
    owner_id         BIGINT      NOT NULL,
    size             SMALLINT    NOT NULL DEFAULT 1 CHECK (size BETWEEN 1 AND 1024),
    payload          JSONB       NOT NULL DEFAULT '{}'::jsonb CHECK (octet_length(payload::text) <= 16384),
    status           TEXT        NOT NULL DEFAULT 'queued'
                                 CHECK (status IN ('queued', 'leased', 'done', 'failed', 'cancelled')),
    worker           TEXT        CHECK (char_length(worker) BETWEEN 1 AND 128),
    attempts         SMALLINT    NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts     SMALLINT    NOT NULL CHECK (max_attempts >= 1),
    lease_until      TIMESTAMPTZ,
    idempotency_key  TEXT        UNIQUE,
    result           JSONB       CHECK (result IS NULL OR octet_length(result::text) <= 16384),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    queued_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at       TIMESTAMPTZ,
    finished_at      TIMESTAMPTZ,
    CONSTRAINT work_items_lease_shape CHECK (
        (status = 'leased') = (lease_until IS NOT NULL)
        AND (status <> 'leased' OR (worker IS NOT NULL AND started_at IS NOT NULL))
    )
);

CREATE INDEX work_items_queued_idx ON work_items (queue, lane, id) WHERE status = 'queued';
CREATE INDEX work_items_worker_idx ON work_items (queue, worker) WHERE status = 'leased';
CREATE INDEX work_items_lease_idx ON work_items (lease_until) WHERE status = 'leased';
CREATE INDEX work_items_owner_leased_idx ON work_items (queue, owner_id) WHERE status = 'leased';
CREATE INDEX work_items_owner_queued_idx ON work_items (queue, owner_id) WHERE status = 'queued';
CREATE INDEX work_items_owner_idx ON work_items (owner_id, id DESC);
