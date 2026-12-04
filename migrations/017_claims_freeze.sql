-- Step 11 security review: once a claim is prepared, what it points to cannot be changed, and
-- once it is sent, what was sent cannot be changed (the ledger also records both hashes).
CREATE FUNCTION claims_freeze() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'OPEN' AND (NEW.pack_sha256 IS DISTINCT FROM OLD.pack_sha256
            OR NEW.pack_url IS DISTINCT FROM OLD.pack_url
            OR NEW.letter_draft IS DISTINCT FROM OLD.letter_draft) THEN
        RAISE EXCEPTION 'a prepared claim pack cannot be changed';
    END IF;
    IF OLD.sent_at IS NOT NULL AND (NEW.letter_sent IS DISTINCT FROM OLD.letter_sent
            OR NEW.sent_to IS DISTINCT FROM OLD.sent_to OR NEW.sent_by IS DISTINCT FROM OLD.sent_by
            OR NEW.sent_at IS DISTINCT FROM OLD.sent_at) THEN
        RAISE EXCEPTION 'a sent claim cannot be changed';
    END IF;
    IF NEW.id <> OLD.id OR NEW.shipment_id <> OLD.shipment_id OR NEW.leg <> OLD.leg
            OR NEW.bearer <> OLD.bearer OR NEW.against <> OLD.against THEN
        RAISE EXCEPTION 'claim identity is fixed';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER claims_freeze BEFORE UPDATE ON claims FOR EACH ROW EXECUTE FUNCTION claims_freeze();
REVOKE DELETE, TRUNCATE ON claims FROM coldproof_app;
