-- Guardrail tables (HANDOFF section 7.2).

CREATE TABLE scan_challenges (
    code            text PRIMARY KEY,
    shipment_id     text NOT NULL REFERENCES shipments(id),
    kind            text NOT NULL CHECK (kind IN ('dispatch', 'handover', 'collection', 'delivery')),
    issued_to_user  text NOT NULL REFERENCES users(id),
    issued_at       timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz NOT NULL,
    used_at         timestamptz
);

CREATE TABLE scanner_devices (
    id              text PRIMARY KEY,
    user_id         text NOT NULL REFERENCES users(id),
    party           text NOT NULL CHECK (party IN ('exporter', 'forwarder', 'importer', 'admin')),
    public_key_jwk  jsonb NOT NULL,
    status          text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    registered_at   timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE checkpoints
    ADD CONSTRAINT checkpoints_scanner_fk FOREIGN KEY (scanner_device_id) REFERENCES scanner_devices(id);

CREATE TABLE photos (
    id             text PRIMARY KEY,
    checkpoint_id  text REFERENCES checkpoints(id),
    sha256         text NOT NULL,
    phash          text,
    storage_path   text,
    received_at    timestamptz NOT NULL DEFAULT now(),
    width          integer,
    height         integer
);
CREATE INDEX photos_sha256_idx ON photos (sha256);

CREATE TABLE places (
    id               text PRIMARY KEY,
    kind             text NOT NULL CHECK (kind IN ('packhouse', 'origin_terminal', 'destination_terminal', 'importer_store')),
    name             text NOT NULL,
    polygon_geojson  jsonb NOT NULL
);

CREATE TABLE carrier_events (
    id           bigserial PRIMARY KEY,
    awb_number   text NOT NULL,
    status_code  text NOT NULL,
    station      char(3) NOT NULL,
    event_at     timestamptz NOT NULL,
    source       text NOT NULL,
    UNIQUE (awb_number, status_code, station, event_at)
);

CREATE TABLE flights (
    awb_number  text NOT NULL,
    flight_no   text NOT NULL,
    sched_dep   timestamptz NOT NULL,
    sched_arr   timestamptz NOT NULL,
    actual_dep  timestamptz,
    actual_arr  timestamptz,
    PRIMARY KEY (awb_number, flight_no)
);

CREATE TABLE ambient_readings (
    station  char(3) NOT NULL,
    at       timestamptz NOT NULL,
    temp_mc  integer NOT NULL,
    source   text NOT NULL,
    PRIMARY KEY (station, at)
);

CREATE TABLE guardrail_results (
    id           bigserial PRIMARY KEY,
    shipment_id  text NOT NULL REFERENCES shipments(id),
    guardrail    text NOT NULL CHECK (guardrail ~ '^G([1-9]|1[0-4])$'),
    result       text NOT NULL CHECK (result IN ('pass', 'flag', 'fail')),
    detail_json  jsonb NOT NULL DEFAULT '{}',
    at           timestamptz NOT NULL DEFAULT now()
);
