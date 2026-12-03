-- Live scans (step 7): sign-in, phone keys, one-time codes, photos, notifier, demo simulation.

ALTER TABLE users ADD COLUMN password_hash text;            -- scrypt; NULL = cannot sign in

-- The forwarder organisation assigned to a shipment: only its users may make the handover scan.
ALTER TABLE shipments ADD COLUMN forwarder_id text;

-- Phone keys (G4, G13): one ECDSA P-256 key per phone, non-extractable in the browser.
ALTER TABLE scanner_devices
    ADD COLUMN jwk_thumbprint text,
    ADD COLUMN revoked_at     timestamptz;
CREATE UNIQUE INDEX scanner_devices_thumbprint ON scanner_devices (jwk_thumbprint);

-- One-time scan codes (G1): who used it, when; a code is consumed exactly once.
ALTER TABLE scan_challenges ADD COLUMN used_by_checkpoint text;
CREATE INDEX scan_challenges_open ON scan_challenges (shipment_id, kind) WHERE used_at IS NULL;

-- Photos (G4/G5): stored by content hash; the bundle signs the hash.
ALTER TABLE photos ADD COLUMN content_type text, ADD COLUMN bytes integer;
CREATE UNIQUE INDEX photos_checkpoint ON photos (checkpoint_id) WHERE checkpoint_id IS NOT NULL;

ALTER TABLE checkpoints
    ADD COLUMN photo_sha256    text,
    ADD COLUMN bundle_sha256   text,
    ADD COLUMN simulation_grant_id text;

-- Demo-only simulated locations: an ADMIN arms one simulated scan for (shipment, kind); the
-- party who must scan (G13) then uses it once. Only with DEMO_MODE on and on is_demo shipments.
CREATE TABLE simulation_grants (
    id           text PRIMARY KEY,
    shipment_id  text NOT NULL REFERENCES shipments(id),
    kind         text NOT NULL CHECK (kind IN ('dispatch', 'handover', 'collection', 'delivery')),
    place_id     text NOT NULL REFERENCES places(id),
    granted_by   text NOT NULL REFERENCES users(id),
    granted_at   timestamptz NOT NULL DEFAULT now(),
    expires_at   timestamptz NOT NULL,
    used_at      timestamptz
);

CREATE FUNCTION simulation_grants_demo_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT (SELECT is_demo FROM shipments WHERE id = NEW.shipment_id) THEN
        RAISE EXCEPTION 'simulation grants only on demo shipments';
    END IF;
    IF (SELECT party FROM users WHERE id = NEW.granted_by) <> 'admin' THEN
        RAISE EXCEPTION 'only an admin can arm a simulated location';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER simulation_grants_guard BEFORE INSERT ON simulation_grants
    FOR EACH ROW EXECUTE FUNCTION simulation_grants_demo_only();

-- G11: heads e-mailed to both parties (demo mailbox).
ALTER TABLE outbox ADD COLUMN to_email text, ADD COLUMN kind text;

REVOKE UPDATE, DELETE, TRUNCATE ON outbox FROM coldproof_app;
CREATE TRIGGER outbox_append_only BEFORE UPDATE OR DELETE ON outbox
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
REVOKE DELETE, TRUNCATE ON checkpoints, photos FROM coldproof_app;
