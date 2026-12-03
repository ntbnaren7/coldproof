-- Step 8: finalise, settle, seller's adjustments, platform meters (HANDOFF 12.2-12.4, 13.1).
-- Everything a person decides here (a formal query, a sign-off, a seller's adjustment) is append-only:
-- the decision trail can be extended, never rewritten.

ALTER TABLE stripe_refs
    ADD COLUMN review_ends_at        timestamptz,     -- set when the rules land (terms review_window_s)
    ADD COLUMN adjustment_minor      bigint CHECK (adjustment_minor >= 0),
    ADD COLUMN invoice_status        text,            -- as re-fetched from Stripe
    ADD COLUMN invoice_number        text,
    ADD COLUMN hosted_invoice_url    text,
    ADD COLUMN invoice_pdf           text,
    ADD COLUMN finalized_at          timestamptz,
    ADD COLUMN sent_at               timestamptz,
    ADD COLUMN paid_at               timestamptz,
    ADD COLUMN amount_paid_minor     bigint CHECK (amount_paid_minor >= 0);

-- Formal query in the review window: pauses finalisation (IN_REVIEW_WINDOW -> MANUAL_REVIEW).
CREATE TABLE review_queries (
    id           text PRIMARY KEY,
    shipment_id  text NOT NULL REFERENCES shipments(id),
    party        text NOT NULL CHECK (party IN ('exporter', 'importer')),
    user_id      text NOT NULL REFERENCES users(id),
    reason       text NOT NULL CHECK (length(reason) BETWEEN 5 AND 2000),
    created_at   timestamptz NOT NULL DEFAULT now()
);

-- MANUAL_REVIEW -> FINALISED needs BOTH parties to sign off on the exact amount shown to them.
CREATE TABLE review_signoffs (
    id              text PRIMARY KEY,
    shipment_id     text NOT NULL REFERENCES shipments(id),
    party           text NOT NULL CHECK (party IN ('exporter', 'importer')),
    user_id         text NOT NULL REFERENCES users(id),
    amount_seen_minor bigint NOT NULL CHECK (amount_seen_minor >= 0),
    basis_hash      text NOT NULL,                    -- hash of what the party was shown
    note            text CHECK (note IS NULL OR length(note) <= 2000),
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (shipment_id, party, basis_hash)
);

-- Seller's adjustment: before the invoice is issued, the exporter (the seller) may reduce the
-- price, e.g. after the importer's formal query. It becomes its own line on the draft. Nothing
-- reduces an invoice after it is issued (decision 2026-12-04: no credit notes).
CREATE TABLE seller_adjustments (
    id            text PRIMARY KEY,
    shipment_id   text NOT NULL REFERENCES shipments(id),
    amount_minor  bigint NOT NULL CHECK (amount_minor > 0),
    reason        text NOT NULL CHECK (length(reason) BETWEEN 5 AND 300),
    created_by    text NOT NULL REFERENCES users(id),
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- Our own usage billing (sandbox B). One row per billable fact; identifier is unique, so a
-- retried webhook can never bill the exporter twice. `sent_at` is set once Stripe took it.
CREATE TABLE meter_events (
    identifier    text PRIMARY KEY,                  -- e.g. shipments_settled:shp_42
    meter         text NOT NULL CHECK (meter IN ('shipments_settled', 'claim_packs_sent')),
    shipment_id   text NOT NULL REFERENCES shipments(id),
    exporter_id   text NOT NULL REFERENCES exporters(id),
    created_at    timestamptz NOT NULL DEFAULT now(),
    sent_at       timestamptz,
    last_error    text
);

ALTER TABLE exporters
    ADD COLUMN platform_customer_id text;              -- the exporter as OUR customer (sandbox B)

REVOKE UPDATE, DELETE, TRUNCATE ON review_queries, review_signoffs, seller_adjustments
    FROM coldproof_app;
CREATE TRIGGER review_queries_append_only BEFORE UPDATE OR DELETE ON review_queries
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER review_signoffs_append_only BEFORE UPDATE OR DELETE ON review_signoffs
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER seller_adjustments_append_only BEFORE UPDATE OR DELETE ON seller_adjustments
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
-- meter_events: rows are never deleted; only sent_at / last_error change after insert.
REVOKE DELETE, TRUNCATE ON meter_events FROM coldproof_app;

-- Labelled demo replay (decision log 2026-12-03): a scenario-timed scan through the same
-- pipeline. The server time is the scenario's; the real wall clock is kept in G3's detail and
-- the audit entry. Allowed ONLY on demo shipments, enforced here as well as in code.
ALTER TABLE checkpoints ADD COLUMN replay boolean NOT NULL DEFAULT false;
CREATE FUNCTION checkpoints_replay_demo_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.replay AND NOT (SELECT is_demo FROM shipments WHERE id = NEW.shipment_id) THEN
        RAISE EXCEPTION 'replayed scans are allowed on demo shipments only';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER checkpoints_replay_guard BEFORE INSERT OR UPDATE ON checkpoints
    FOR EACH ROW EXECUTE FUNCTION checkpoints_replay_demo_only();
