-- Database-level protections. Two layers:
--  1. Grants: the app role (coldproof_app) gets no UPDATE/DELETE/TRUNCATE on append-only
--     tables (rule 20, readings "never updated").
--  2. Triggers: block UPDATE/DELETE on append-only tables for everyone, and freeze terms
--     once hashed (rule 7). A superuser can still disable a trigger; the audit hash chain
--     is what detects that kind of insider edit (and G12 timestamping later).

GRANT USAGE ON SCHEMA public TO coldproof_app;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO coldproof_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO coldproof_app;
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log, readings FROM coldproof_app;
-- Tables added by later migrations get the same default grants; append-only ones must REVOKE.
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO coldproof_app;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO coldproof_app;

CREATE FUNCTION forbid_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % not allowed', TG_TABLE_NAME, TG_OP;
END $$;

CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER readings_append_only BEFORE UPDATE OR DELETE ON readings
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- Terms: body and hash never change; approval and acceptance can each be set once.
CREATE FUNCTION terms_freeze() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'terms cannot be deleted';
    END IF;
    IF NEW.body_json IS DISTINCT FROM OLD.body_json
       OR NEW.body_canonical IS DISTINCT FROM OLD.body_canonical
       OR NEW.canonical_hash IS DISTINCT FROM OLD.canonical_hash
       OR NEW.shipment_id IS DISTINCT FROM OLD.shipment_id
       OR NEW.version IS DISTINCT FROM OLD.version THEN
        RAISE EXCEPTION 'terms body is frozen; create a new version instead';
    END IF;
    IF OLD.approved_at IS NOT NULL AND (NEW.approved_at IS DISTINCT FROM OLD.approved_at
                                        OR NEW.approved_by IS DISTINCT FROM OLD.approved_by) THEN
        RAISE EXCEPTION 'terms approval already recorded';
    END IF;
    IF OLD.accepted_at IS NOT NULL AND (NEW.accepted_at IS DISTINCT FROM OLD.accepted_at
                                        OR NEW.accepted_by IS DISTINCT FROM OLD.accepted_by
                                        OR NEW.accepted_hash IS DISTINCT FROM OLD.accepted_hash) THEN
        RAISE EXCEPTION 'terms acceptance already recorded';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER terms_frozen BEFORE UPDATE OR DELETE ON terms
    FOR EACH ROW EXECUTE FUNCTION terms_freeze();
