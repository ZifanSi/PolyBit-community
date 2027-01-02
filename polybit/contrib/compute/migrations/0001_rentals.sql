CREATE TABLE rigs (
    id            BIGSERIAL   PRIMARY KEY,
    owner_id      BIGINT      NOT NULL REFERENCES users (discord_id),
    pubkey        BYTEA       NOT NULL UNIQUE CHECK (octet_length(pubkey) = 32),
    label         TEXT        CHECK (char_length(label) <= 40),
    active        BOOLEAN     NOT NULL DEFAULT TRUE,
    last_call_ms  BIGINT      NOT NULL DEFAULT 0,  -- newest signed request seen; older ones are replays
    agreed        INTEGER     NOT NULL DEFAULT 0,
    disagreed     INTEGER     NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX rigs_owner_idx ON rigs (owner_id);

-- hold_id is the ledger entry that paid for it: one payment, one rental.
CREATE TABLE rentals (
    id          BIGSERIAL   PRIMARY KEY,
    renter_id   BIGINT      NOT NULL REFERENCES users (discord_id),
    hold_id     BIGINT      NOT NULL UNIQUE REFERENCES journal (id),
    task        TEXT        NOT NULL,
    args        JSONB       NOT NULL,
    copies      SMALLINT    NOT NULL CHECK (copies >= 3 AND copies % 2 = 1),
    price       BIGINT      NOT NULL CHECK (price > 0),  -- per copy
    status      TEXT        NOT NULL DEFAULT 'open'
                            CHECK (status IN ('open', 'done', 'failed', 'cancelled')),
    answer      JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    settled_at  TIMESTAMPTZ
);
CREATE INDEX rentals_renter_idx ON rentals (renter_id, id DESC);
