-- Step 10: AI gateway log, source documents, terms proposals (HANDOFF 11.1, 11.2, rule 26).
-- AI proposes, rules decide, people approve: a proposal never becomes terms by itself; the
-- exporter freezes terms (recording which proposal they started from) and the importer accepts.

ALTER TABLE ai_calls
    ADD COLUMN shipment_id  text REFERENCES shipments(id),
    ADD COLUMN attempt      integer NOT NULL DEFAULT 1,
    ADD COLUMN stop_reason  text,
    ADD COLUMN error        text;          -- e.g. timeout / refusal / schema: never the API key

ALTER TABLE source_documents
    ADD COLUMN media_type   text,
    ADD COLUMN size_bytes   integer CHECK (size_bytes BETWEEN 1 AND 2000000),
    ADD CONSTRAINT source_documents_text_len CHECK (length(extracted_text) <= 60000),
    ADD CONSTRAINT source_documents_sha_format CHECK (sha256 ~ '^[0-9a-f]{64}$');
CREATE UNIQUE INDEX source_documents_once ON source_documents (shipment_id, sha256);

ALTER TABLE term_proposals
    ADD COLUMN document_ids  jsonb,        -- the exact documents (by id) the model saw
    ADD COLUMN ai_call_id    text REFERENCES ai_calls(id),
    ADD COLUMN created_by    text REFERENCES users(id);
ALTER TABLE term_proposals DROP CONSTRAINT term_proposals_status_check;
ALTER TABLE term_proposals ADD CONSTRAINT term_proposals_status_check
    CHECK (status IN ('proposed', 'failed'));          -- approval is recorded on terms.proposal_id

ALTER TABLE terms ADD COLUMN proposal_id text REFERENCES term_proposals(id);

REVOKE UPDATE, DELETE, TRUNCATE ON ai_calls, source_documents, term_proposals FROM coldproof_app;
CREATE TRIGGER ai_calls_append_only BEFORE UPDATE OR DELETE ON ai_calls
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER source_documents_append_only BEFORE UPDATE OR DELETE ON source_documents
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER term_proposals_append_only BEFORE UPDATE OR DELETE ON term_proposals
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
