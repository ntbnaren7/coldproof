-- Fallback record for rejected state transitions when the audit chain lock is held by the
-- caller's own (soon rolled-back) transaction. Append-only like audit_log.
CREATE TABLE transition_rejections (
    id           bigserial PRIMARY KEY,
    shipment_id  text,
    actor        text NOT NULL,
    action       text NOT NULL,
    payload_json jsonb NOT NULL,
    at           timestamptz NOT NULL DEFAULT now()
);
REVOKE UPDATE, DELETE, TRUNCATE ON transition_rejections FROM coldproof_app;
CREATE TRIGGER transition_rejections_append_only BEFORE UPDATE OR DELETE ON transition_rejections
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
