-- Step 11: explainer (numbers-checked) + claim packs (HANDOFF 11.3, 11.4, 13.2).

ALTER TABLE explanations
    ADD COLUMN legs_json    jsonb,             -- [{leg, text}] as returned (pass or fail)
    ADD COLUMN summary      text,
    ADD COLUMN ai_call_id   text REFERENCES ai_calls(id),
    ADD COLUMN failure      text;              -- why it fell back to the facts table
REVOKE UPDATE, DELETE, TRUNCATE ON explanations FROM coldproof_app;
CREATE TRIGGER explanations_append_only BEFORE UPDATE OR DELETE ON explanations
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

-- The claim pack PDF is built by code from stored evidence; kept byte for byte, hashed.
CREATE TABLE claim_packs (
    id          text PRIMARY KEY,
    claim_id    text NOT NULL REFERENCES claims(id),
    sha256      text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    pdf         bytea NOT NULL CHECK (octet_length(pdf) BETWEEN 1 AND 20000000),
    created_by  text REFERENCES users(id),
    created_at  timestamptz NOT NULL DEFAULT now()
);
REVOKE UPDATE, DELETE, TRUNCATE ON claim_packs FROM coldproof_app;
CREATE TRIGGER claim_packs_append_only BEFORE UPDATE OR DELETE ON claim_packs
    FOR EACH ROW EXECUTE FUNCTION forbid_change();

ALTER TABLE claims
    ADD COLUMN letter_sent  jsonb,             -- exactly what the person sent (after edits)
    ADD COLUMN sent_to      text;
