-- Reference data for multi-country lanes + traceable geofence places (step 2).
-- Places are only used by the geofence when verified_at is set, and every place records where its
-- polygon came from (source + source_ref, e.g. 'osm' / 'way/254094568').

CREATE TABLE airports (
    iata             char(3) PRIMARY KEY,
    name             text NOT NULL,
    city             text NOT NULL,
    country          char(2) NOT NULL,
    lat_e7           integer NOT NULL,
    lng_e7           integer NOT NULL,
    source           text NOT NULL,
    source_ref       text
);

-- Airline by AWB prefix: decides which cargo terminal handles the AWB at each airport.
CREATE TABLE airlines (
    awb_prefix  char(3) PRIMARY KEY,
    iata_code   char(2) NOT NULL,
    name        text NOT NULL,
    verified    boolean NOT NULL DEFAULT false
);

-- Flight plausibility window for G8 (block time = off-blocks to on-blocks).
CREATE TABLE routes (
    origin_iata     char(3) NOT NULL REFERENCES airports(iata),
    dest_iata       char(3) NOT NULL REFERENCES airports(iata),
    min_block_s     integer NOT NULL CHECK (min_block_s > 0),
    typical_block_s integer NOT NULL,
    max_block_s     integer NOT NULL,
    operators_json  jsonb NOT NULL DEFAULT '[]',
    source          text NOT NULL,
    checked_on      date NOT NULL,
    verified        boolean NOT NULL DEFAULT false,
    PRIMARY KEY (origin_iata, dest_iata),
    CHECK (min_block_s <= typical_block_s AND typical_block_s <= max_block_s)
);

-- A trade lane shown on the dashboard. payments_enabled = this build can take card payments on it
-- (exporter on a Stripe account we can use). Other lanes are evidence-only references.
CREATE TABLE lanes (
    id                text PRIMARY KEY,
    origin_country    char(2) NOT NULL,
    origin_iata       char(3) NOT NULL REFERENCES airports(iata),
    dest_country      char(2) NOT NULL,
    dest_iata         char(3) NOT NULL REFERENCES airports(iata),
    product           text NOT NULL,
    payments_enabled  boolean NOT NULL DEFAULT false,
    note              text,
    UNIQUE (origin_iata, dest_iata, product)
);

-- Places: replace the 4 fixed kinds with roles that work for any airport.
-- Step-1 seed places were rough rectangles with no source; remove them rather than carry them over.
DELETE FROM places WHERE kind IN ('origin_terminal', 'destination_terminal')
                      OR id IN ('plc_packhouse', 'plc_importer_store');
ALTER TABLE places DROP CONSTRAINT places_kind_check;
ALTER TABLE places ADD CONSTRAINT places_kind_check
    CHECK (kind IN ('packhouse', 'cargo_terminal', 'importer_store'));
ALTER TABLE places
    ADD COLUMN airport_iata      char(3) REFERENCES airports(iata),
    ADD COLUMN org_id            text,              -- owner of premises (exporter / importer id)
    ADD COLUMN direction         text CHECK (direction IN ('export', 'import', 'both')),
    ADD COLUMN airline_prefixes  text[],            -- NULL = handles every airline
    ADD COLUMN buffer_m          integer NOT NULL DEFAULT 150 CHECK (buffer_m BETWEEN 0 AND 1000),
    ADD COLUMN source            text NOT NULL DEFAULT 'unknown',
    ADD COLUMN source_ref        text,
    ADD COLUMN verified_at       timestamptz,
    ADD COLUMN verified_by       text,
    ADD COLUMN notes             text;
ALTER TABLE places ADD CONSTRAINT places_terminal_has_airport
    CHECK (kind <> 'cargo_terminal' OR (airport_iata IS NOT NULL AND direction IS NOT NULL));
ALTER TABLE places ADD CONSTRAINT places_premises_have_owner
    CHECK (kind = 'cargo_terminal' OR org_id IS NOT NULL);

ALTER TABLE exporters
    ADD COLUMN country char(2) NOT NULL DEFAULT 'IN',
    ADD COLUMN city    text;
ALTER TABLE importers ADD COLUMN city text;

ALTER TABLE shipments
    ADD COLUMN lane_id      text REFERENCES lanes(id),
    ADD COLUMN origin_iata  char(3) REFERENCES airports(iata),
    ADD COLUMN dest_iata    char(3) REFERENCES airports(iata);

GRANT SELECT, INSERT, UPDATE, DELETE ON airports, airlines, routes, lanes TO coldproof_app;
