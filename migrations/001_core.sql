-- Core tables (HANDOFF section 7.1).
-- Money: integer minor units. Temperature: integer millidegrees C (temp_mc).
-- Time: timestamptz, or bigint Unix seconds where it is part of a signed record.
-- GPS: integer 1e-7 degrees (lat_e7/lng_e7) so it can be hashed (no floats in canonical JSON).

CREATE TABLE exporters (
    id                         text PRIMARY KEY,
    name                       text NOT NULL,
    stripe_restricted_key_enc  text,
    created_at                 timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE importers (
    id                  text PRIMARY KEY,
    exporter_id         text NOT NULL REFERENCES exporters(id),
    name                text NOT NULL,
    email               text NOT NULL,
    country             char(2) NOT NULL,
    stripe_customer_id  text,
    created_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE users (
    id          text PRIMARY KEY,
    email       text NOT NULL UNIQUE,
    party       text NOT NULL CHECK (party IN ('exporter', 'forwarder', 'importer', 'admin')),
    org_id      text,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE shipments (
    id                 text PRIMARY KEY,
    exporter_id        text NOT NULL REFERENCES exporters(id),
    importer_id        text NOT NULL REFERENCES importers(id),
    terms_id           text,  -- FK added below (terms references shipments)
    goods_value_minor  bigint NOT NULL CHECK (goods_value_minor > 0),
    currency           char(3) NOT NULL CHECK (currency = lower(currency)),
    deposit_pct_bp     integer CHECK (deposit_pct_bp BETWEEN 0 AND 10000),
    awb_number         text,
    state              text NOT NULL DEFAULT 'DRAFT' CHECK (state IN (
                           'DRAFT', 'TERMS_PROPOSED', 'TERMS_APPROVED', 'QUOTED', 'ACCEPTED',
                           'DEPOSIT_PAID', 'IN_EXPORTER_LEG', 'IN_CARRIER_LEG', 'IN_IMPORTER_LEG',
                           'DELIVERED', 'VERIFIED', 'MANUAL_REVIEW', 'IN_REVIEW_WINDOW',
                           'FINALISED', 'SETTLED', 'CANCELLED')),
    trust_level        text NOT NULL DEFAULT 'L2' CHECK (trust_level IN ('L0', 'L1', 'L2')),
    evidence_token     text NOT NULL UNIQUE,  -- unguessable link for the evidence page (rule 19)
    created_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE source_documents (
    id              text PRIMARY KEY,
    shipment_id     text NOT NULL REFERENCES shipments(id),
    filename        text NOT NULL,
    sha256          text NOT NULL,
    extracted_text  text NOT NULL,
    uploaded_by     text NOT NULL REFERENCES users(id),
    at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE term_proposals (
    id                     text PRIMARY KEY,
    shipment_id            text NOT NULL REFERENCES shipments(id),
    proposal_json          jsonb,
    citations_json         jsonb,
    questions_json         jsonb,
    model                  text,
    prompt_version         text,
    validator_result_json  jsonb,
    status                 text NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'rejected', 'approved')),
    created_at             timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE terms (
    id              text PRIMARY KEY,
    shipment_id     text NOT NULL REFERENCES shipments(id),
    version         integer NOT NULL,
    body_json       jsonb NOT NULL,
    body_canonical  text NOT NULL,          -- exact bytes that were hashed
    canonical_hash  text NOT NULL,
    approved_by     text REFERENCES users(id),
    approved_at     timestamptz,
    accepted_by     text REFERENCES users(id),
    accepted_at     timestamptz,
    accepted_hash   text,                   -- exact hash the importer saw (rule 8)
    UNIQUE (shipment_id, version)
);

ALTER TABLE shipments ADD CONSTRAINT shipments_terms_fk FOREIGN KEY (terms_id) REFERENCES terms(id);

CREATE TABLE devices (
    id              text PRIMARY KEY,
    public_key_pem  text NOT NULL,
    status          text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    registered_at   timestamptz NOT NULL DEFAULT now(),
    revoked_at      timestamptz
);

CREATE TABLE shipment_devices (
    shipment_id  text NOT NULL REFERENCES shipments(id),
    device_id    text NOT NULL REFERENCES devices(id),
    position     text NOT NULL CHECK (position IN ('top', 'core')),
    PRIMARY KEY (shipment_id, device_id)
);

-- Each chain is bound to (shipment, device) by its genesis hash, so seq restarts per shipment.
CREATE TABLE readings (
    shipment_id     text NOT NULL REFERENCES shipments(id),
    device_id       text NOT NULL REFERENCES devices(id),
    seq             bigint NOT NULL CHECK (seq >= 0),
    ts              bigint NOT NULL,
    type            text NOT NULL CHECK (type IN ('reading', 'checkpoint')),
    temp_mc         integer,
    challenge_code  text,
    prev_hash       text NOT NULL,
    hash            text NOT NULL,
    sig             text NOT NULL,
    received_at     timestamptz NOT NULL DEFAULT now(),
    raw_bytes       bytea NOT NULL,
    UNIQUE (shipment_id, device_id, seq)
);

CREATE TABLE checkpoints (
    id                  text PRIMARY KEY,
    shipment_id         text NOT NULL REFERENCES shipments(id),
    kind                text NOT NULL CHECK (kind IN ('dispatch', 'handover', 'collection', 'delivery')),
    device_id           text NOT NULL REFERENCES devices(id),
    chain_seq           bigint NOT NULL,
    chain_head          text NOT NULL,
    logger_ts           bigint NOT NULL,     -- logger's own ts on the checkpoint record: used to cut legs
    challenge_code      text NOT NULL,
    scanner_device_id   text,
    user_id             text NOT NULL REFERENCES users(id),
    server_received_at  timestamptz NOT NULL DEFAULT now(),  -- G3/G7 checks only
    gps_lat_e7          integer,
    gps_lng_e7          integer,
    gps_accuracy_m      integer,
    network_country     char(2),
    awb_number          text,
    seal_number         text,
    bundle_json         jsonb,
    bundle_sig          text,
    UNIQUE (shipment_id, kind)
);

CREATE TABLE legs (
    shipment_id          text NOT NULL REFERENCES shipments(id),
    leg                  text NOT NULL CHECK (leg IN ('exporter', 'carrier', 'importer')),
    start_checkpoint_id  text REFERENCES checkpoints(id),
    end_checkpoint_id    text REFERENCES checkpoints(id),
    bearer               text NOT NULL CHECK (bearer IN ('exporter', 'importer')),
    PRIMARY KEY (shipment_id, leg)
);

CREATE TABLE verifications (
    id             text PRIMARY KEY,
    shipment_id    text NOT NULL REFERENCES shipments(id),
    verdict        text NOT NULL CHECK (verdict IN ('pass', 'review', 'fail')),
    failures_json  jsonb NOT NULL DEFAULT '[]',
    rules_version  text NOT NULL,
    at             timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE adjustments (
    id                      text PRIMARY KEY,
    shipment_id             text NOT NULL REFERENCES shipments(id),
    leg_metrics_json        jsonb NOT NULL,
    tier                    integer NOT NULL,
    pct_bp                  integer NOT NULL CHECK (pct_bp BETWEEN 0 AND 10000),
    discount_minor          bigint NOT NULL CHECK (discount_minor >= 0),
    explanation_facts_json  jsonb NOT NULL,
    rules_version           text NOT NULL,
    created_at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE claims (
    id            text PRIMARY KEY,
    shipment_id   text NOT NULL REFERENCES shipments(id),
    leg           text NOT NULL CHECK (leg IN ('exporter', 'carrier', 'importer')),
    bearer        text NOT NULL CHECK (bearer IN ('exporter', 'importer')),
    against       text NOT NULL CHECK (against IN ('airline', 'insurer')),
    awb_number    text,
    deadline_at   timestamptz NOT NULL,
    pack_url      text,
    pack_sha256   text,
    letter_draft  jsonb,
    status        text NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN', 'DRAFTED', 'SENT', 'CLOSED', 'EXPIRED')),
    sent_by       text REFERENCES users(id),
    sent_at       timestamptz,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE explanations (
    id              text PRIMARY KEY,
    shipment_id     text NOT NULL REFERENCES shipments(id),
    text            text NOT NULL,
    facts_hash      text NOT NULL,
    model           text,
    prompt_version  text,
    numbers_check   text NOT NULL CHECK (numbers_check IN ('pass', 'fail')),
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ai_calls (
    id              text PRIMARY KEY,
    purpose         text NOT NULL,
    model           text NOT NULL,
    prompt_version  text NOT NULL,
    input_hash      text NOT NULL,
    output_json     jsonb,
    schema_valid    boolean NOT NULL,
    latency_ms      integer,
    at              timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE stripe_refs (
    shipment_id         text PRIMARY KEY REFERENCES shipments(id),
    quote_id            text,
    invoice_id          text,
    deposit_session_id  text,
    deposit_line_id     text,
    adjustment_line_id  text,
    credit_note_ids     text[] NOT NULL DEFAULT '{}'
);

CREATE TABLE stripe_events (
    event_id      text PRIMARY KEY,
    account       text NOT NULL CHECK (account IN ('exporter', 'platform')),
    type          text NOT NULL,
    processed_at  timestamptz NOT NULL DEFAULT now()
);

-- Append-only, hash-chained (rule 20). One global chain: seq is gapless, assigned under a lock.
CREATE TABLE audit_log (
    seq           bigint PRIMARY KEY CHECK (seq >= 1),
    shipment_id   text,
    actor         text NOT NULL,
    action        text NOT NULL,
    payload_json  jsonb NOT NULL,
    payload_hash  text NOT NULL,
    prev_hash     text NOT NULL,
    hash          text NOT NULL UNIQUE,
    at            timestamptz NOT NULL
);
CREATE INDEX audit_log_shipment_idx ON audit_log (shipment_id, seq);

CREATE TABLE outbox (
    id           text PRIMARY KEY,
    shipment_id  text,
    to_party     text NOT NULL,
    subject      text NOT NULL,
    body         text NOT NULL,
    at           timestamptz NOT NULL DEFAULT now()
);
