-- Rules engine output (step 5). One adjustment per shipment, written once, never changed:
-- a later correction is a credit note with its own audit entry (rule 3), not an edit.

ALTER TABLE adjustments
    ADD COLUMN input_hash          text NOT NULL DEFAULT '',
    ADD COLUMN terms_hash          text NOT NULL DEFAULT '',
    ADD COLUMN verification_id     text REFERENCES verifications(id),
    ADD COLUMN deposit_minor       bigint NOT NULL DEFAULT 0 CHECK (deposit_minor >= 0),
    ADD COLUMN balance_minor       bigint NOT NULL DEFAULT 0 CHECK (balance_minor >= 0),
    ADD COLUMN exporter_mdm        bigint NOT NULL DEFAULT 0 CHECK (exporter_mdm >= 0),
    ADD COLUMN needs_manual_review boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT adjustments_one_per_shipment UNIQUE (shipment_id);

ALTER TABLE legs
    ADD COLUMN start_ts      bigint,
    ADD COLUMN end_ts        bigint,
    ADD COLUMN device_id     text REFERENCES devices(id),
    ADD COLUMN measured_mdm  bigint NOT NULL DEFAULT 0,
    ADD COLUMN gap_mdm       bigint NOT NULL DEFAULT 0,
    ADD COLUMN counted_s     bigint NOT NULL DEFAULT 0,
    ADD COLUMN peak_mc       integer;

ALTER TABLE claims
    ADD COLUMN measured_mdm  bigint NOT NULL DEFAULT 0,
    ADD COLUMN adjustment_id text REFERENCES adjustments(id);
ALTER TABLE claims ADD CONSTRAINT claims_one_per_leg UNIQUE (shipment_id, leg);

REVOKE UPDATE, DELETE, TRUNCATE ON adjustments, legs FROM coldproof_app;
CREATE TRIGGER adjustments_append_only BEFORE UPDATE OR DELETE ON adjustments
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER legs_append_only BEFORE UPDATE OR DELETE ON legs
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
