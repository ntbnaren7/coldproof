-- Set under the shipment lock before the first Stripe write of finalisation; a formal query
-- arriving after this point is refused (no query can slip in behind a sent invoice).
ALTER TABLE stripe_refs ADD COLUMN finalising_at timestamptz;
