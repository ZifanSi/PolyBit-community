-- The node's Ed25519 signature on each block it seals (PB_BLOCK_KEY, see polybit/chain.py).
-- Blocks sealed without a key have no row here.
CREATE TABLE block_signatures (
    height     BIGINT      PRIMARY KEY REFERENCES blocks (height),
    network    TEXT        NOT NULL,
    signer     BYTEA       NOT NULL CHECK (octet_length(signer) = 32),
    signature  BYTEA       NOT NULL CHECK (octet_length(signature) = 64)
);

CREATE TRIGGER block_signatures_append_only
    BEFORE UPDATE OR DELETE ON block_signatures
    FOR EACH ROW EXECUTE FUNCTION pb_forbid_ledger_mutation();
