-- Stripe money path (step 6). India export rules: every foreign-card charge needs the buyer's
-- name, a billing address outside India and a description; goods also need a shipping address.

ALTER TABLE importers
    ADD COLUMN address_line1  text,
    ADD COLUMN address_line2  text,
    ADD COLUMN postal_code    text,
    ADD COLUMN state          text;
-- Delivery (shipping) address = the importer's registered premises for this build.

ALTER TABLE exporters
    ADD COLUMN stripe_product_id text,
    ADD COLUMN iec_code          text;          -- India Import Export Code (shown on invoices)

ALTER TABLE stripe_refs
    ADD COLUMN customer_id             text,
    ADD COLUMN quote_status            text,
    ADD COLUMN deposit_minor           bigint CHECK (deposit_minor >= 0),
    ADD COLUMN deposit_payment_intent  text,
    ADD COLUMN deposit_paid_at         timestamptz,
    ADD COLUMN invoice_total_minor     bigint,          -- as re-fetched from Stripe, never computed
    ADD COLUMN invoice_checked_at      timestamptz,
    ADD COLUMN updated_at              timestamptz NOT NULL DEFAULT now();

-- One deposit per shipment, ever (edge case: double deposit).
CREATE UNIQUE INDEX stripe_refs_one_deposit_intent ON stripe_refs (deposit_payment_intent)
    WHERE deposit_payment_intent IS NOT NULL;

ALTER TABLE stripe_events
    ADD COLUMN object_id   text,
    ADD COLUMN outcome     text NOT NULL DEFAULT 'processed';
REVOKE UPDATE, DELETE, TRUNCATE ON stripe_events FROM coldproof_app;
CREATE TRIGGER stripe_events_append_only BEFORE UPDATE OR DELETE ON stripe_events
    FOR EACH ROW EXECUTE FUNCTION forbid_change();
