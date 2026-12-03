-- Location integrity (G6b): demo shipments and per-scan location evidence.

ALTER TABLE shipments ADD COLUMN is_demo boolean NOT NULL DEFAULT false;

ALTER TABLE checkpoints
    ADD COLUMN location_source  text NOT NULL DEFAULT 'device_gps'
                                CHECK (location_source IN ('device_gps', 'simulated')),
    ADD COLUMN gps_trace_json   jsonb,      -- every fix the phone sent (lat_e7, lng_e7, accuracy_m, t_ms)
    ADD COLUMN integrity_json   jsonb,      -- signals S1..S7 with results
    ADD COLUMN geofence_json    jsonb;      -- geofence decision (place, distance, result)

-- A simulated scan can never exist on a non-demo shipment, whatever the application does.
CREATE FUNCTION checkpoints_simulation_only_on_demo() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.location_source = 'simulated'
       AND NOT (SELECT is_demo FROM shipments WHERE id = NEW.shipment_id) THEN
        RAISE EXCEPTION 'simulated location on non-demo shipment %', NEW.shipment_id;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER checkpoints_simulation_guard BEFORE INSERT OR UPDATE ON checkpoints
    FOR EACH ROW EXECUTE FUNCTION checkpoints_simulation_only_on_demo();

-- is_demo can be set only at creation; flipping a real shipment to demo would unlock simulation.
CREATE FUNCTION shipments_is_demo_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.is_demo IS DISTINCT FROM OLD.is_demo THEN
        RAISE EXCEPTION 'is_demo cannot change after creation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER shipments_is_demo_fixed BEFORE UPDATE ON shipments
    FOR EACH ROW EXECUTE FUNCTION shipments_is_demo_immutable();
