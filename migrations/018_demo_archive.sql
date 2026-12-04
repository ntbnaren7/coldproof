-- Step 13: earlier demo runs are archived, never deleted. Their evidence, ledger entries and
-- Stripe objects stay intact and reachable by link; they only leave the default lists.
ALTER TABLE shipments ADD COLUMN archived_at timestamptz;

CREATE FUNCTION shipments_archive_rules() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.archived_at IS DISTINCT FROM OLD.archived_at THEN
        IF OLD.archived_at IS NOT NULL THEN
            RAISE EXCEPTION 'an archived shipment stays archived';
        END IF;
        IF NOT OLD.is_demo THEN
            RAISE EXCEPTION 'only demo shipments can be archived';
        END IF;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER shipments_archive_rules BEFORE UPDATE ON shipments
    FOR EACH ROW EXECUTE FUNCTION shipments_archive_rules();
