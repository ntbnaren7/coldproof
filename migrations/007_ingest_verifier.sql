-- Ingest + verifier core (step 4).

-- Equivocation: the device key signed two DIFFERENT records for the same (shipment, device, seq).
-- Only validly signed records reach this table (an unsigned edit is refused at ingest), so a row
-- here means the logger or its key misbehaved -> verifier HARD FAIL.
CREATE TABLE reading_conflicts (
    id            bigserial PRIMARY KEY,
    shipment_id   text NOT NULL REFERENCES shipments(id),
    device_id     text NOT NULL REFERENCES devices(id),
    seq           bigint NOT NULL,
    stored_hash   text NOT NULL,
    offered_hash  text NOT NULL,
    raw_bytes     bytea NOT NULL,
    at            timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shipment_id, device_id, seq, offered_hash)
);

-- Uploads refused at the door (bad signature, altered record, wrong shipment...). Kept so the
-- evidence page can show that altered data was presented. Nothing in here is ever evidence.
CREATE TABLE ingest_rejections (
    id             bigserial PRIMARY KEY,
    shipment_id    text NOT NULL REFERENCES shipments(id),
    device_id      text NOT NULL REFERENCES devices(id),
    batch_sha256   text NOT NULL,
    records        integer NOT NULL,
    problems_json  jsonb NOT NULL,
    at             timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shipment_id, device_id, batch_sha256)
);

-- Verification runs keep the full report and a hash of exactly what was verified (rule 9).
ALTER TABLE verifications
    ADD COLUMN checks_json  jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN gaps_json    jsonb NOT NULL DEFAULT '[]',
    ADD COLUMN input_hash   text NOT NULL DEFAULT '';

REVOKE UPDATE, DELETE, TRUNCATE ON reading_conflicts, ingest_rejections, verifications
    FROM coldproof_app;
CREATE TRIGGER reading_conflicts_append_only BEFORE UPDATE OR DELETE ON reading_conflicts
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER ingest_rejections_append_only BEFORE UPDATE OR DELETE ON ingest_rejections
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER verifications_append_only BEFORE UPDATE OR DELETE ON verifications
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- A logger can be paired only before dispatch: swapping loggers mid-trip would let a party
-- replace an inconvenient chain.
CREATE FUNCTION shipment_devices_before_dispatch() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE st text;
BEGIN
    SELECT state INTO st FROM shipments WHERE id = COALESCE(NEW.shipment_id, OLD.shipment_id);
    IF st NOT IN ('DRAFT', 'TERMS_PROPOSED', 'TERMS_APPROVED', 'QUOTED', 'ACCEPTED',
                  'DEPOSIT_PAID') THEN
        RAISE EXCEPTION 'loggers can only be paired before dispatch (shipment is %)', st;
    END IF;
    RETURN COALESCE(NEW, OLD);
END $$;

CREATE TRIGGER shipment_devices_pairing_window BEFORE INSERT OR UPDATE OR DELETE
    ON shipment_devices FOR EACH ROW EXECUTE FUNCTION shipment_devices_before_dispatch();
ALTER TABLE shipment_devices ADD CONSTRAINT shipment_devices_position_unique
    UNIQUE (shipment_id, position);

-- Revocation is one-way.
CREATE FUNCTION devices_revocation_final() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'revoked' AND NEW.status <> 'revoked' THEN
        RAISE EXCEPTION 'a revoked device cannot be reactivated; register a new key';
    END IF;
    IF NEW.public_key_pem IS DISTINCT FROM OLD.public_key_pem OR NEW.id IS DISTINCT FROM OLD.id THEN
        RAISE EXCEPTION 'device key and id are fixed; register a new device';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER devices_key_fixed BEFORE UPDATE ON devices
    FOR EACH ROW EXECUTE FUNCTION devices_revocation_final();
CREATE TRIGGER devices_no_delete BEFORE DELETE ON devices
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
