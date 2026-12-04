-- Step 9b: negotiated settlement before the invoice is issued (HANDOFF 13.1 manual review).
-- Either party proposes the balance; the other accepts (= both sign-offs on that exact amount)
-- or counters. Everything is append-only: an offer is never edited, and its outcome is a
-- separate row written at most once (UNIQUE offer_id).

CREATE TABLE settlement_offers (
    id                text PRIMARY KEY,
    shipment_id       text NOT NULL REFERENCES shipments(id),
    party             text NOT NULL CHECK (party IN ('exporter', 'importer')),
    user_id           text NOT NULL REFERENCES users(id),
    balance_minor     bigint NOT NULL CHECK (balance_minor >= 0),    -- the proposed balance due
    base_total_minor  bigint NOT NULL CHECK (balance_minor <= base_total_minor),
    basis_hash        text NOT NULL,          -- the invoice basis the offer was made against
    reason            text NOT NULL CHECK (length(reason) BETWEEN 5 AND 280),
    airline_claim     boolean NOT NULL DEFAULT false,               -- "possible airline claim"
    query_id          text REFERENCES review_queries(id),
    created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX settlement_offers_shipment ON settlement_offers (shipment_id, created_at);

CREATE TABLE settlement_offer_outcomes (
    offer_id     text PRIMARY KEY REFERENCES settlement_offers(id),   -- one outcome per offer
    shipment_id  text NOT NULL REFERENCES shipments(id),
    outcome      text NOT NULL CHECK (outcome IN ('accepted', 'withdrawn', 'countered',
                                                  'outdated')),
    user_id      text REFERENCES users(id),
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE settlement_messages (
    id           text PRIMARY KEY,
    shipment_id  text NOT NULL REFERENCES shipments(id),
    party        text NOT NULL CHECK (party IN ('exporter', 'importer')),
    user_id      text NOT NULL REFERENCES users(id),
    body         text NOT NULL CHECK (length(body) BETWEEN 1 AND 2000),
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX settlement_messages_shipment ON settlement_messages (shipment_id, created_at);

-- An accepted offer becomes one invoice line through the existing seller_adjustments path.
ALTER TABLE seller_adjustments ADD COLUMN offer_id text UNIQUE REFERENCES settlement_offers(id);
ALTER TABLE review_queries ADD COLUMN airline_claim boolean NOT NULL DEFAULT false;

REVOKE UPDATE, DELETE, TRUNCATE ON settlement_offers, settlement_offer_outcomes,
    settlement_messages FROM coldproof_app;
CREATE TRIGGER settlement_offers_append_only BEFORE UPDATE OR DELETE ON settlement_offers
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER settlement_offer_outcomes_append_only BEFORE UPDATE OR DELETE
    ON settlement_offer_outcomes FOR EACH ROW EXECUTE FUNCTION forbid_change();
CREATE TRIGGER settlement_messages_append_only BEFORE UPDATE OR DELETE ON settlement_messages
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
