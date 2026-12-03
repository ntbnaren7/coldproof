# ColdProof

Cold-chain billing with signed evidence. Spec and decisions: [HANDOFF.md](HANDOFF.md).

```bash
cp .env.example .env
docker compose up -d --wait          # Postgres 16 (owner + restricted app role, + test DB)
uv sync                              # Python 3.12
uv run python -m app.db migrate      # apply migrations/*.sql
uv run python seed.py                # demo exporter, importer, users, places, AWB
uv run pytest                        # tests use the coldproof_test database
uv run uvicorn app.main:app --reload # http://localhost:8000/healthz
```

## Script logger (step 3)

A stand-in for a signing temperature logger. Private keys stay in `logger_sim/keys/` (git-ignored, mode 0600).

```bash
uv run python -m logger_sim.logger scenario logger_sim/scenarios/case_a.yaml   # full signed trip
uv run python -m logger_sim.logger verify --device lg-0007 --shipment shp_demo # anyone can re-verify
uv run python -m logger_sim.logger tamper --device lg-0007 --shipment shp_demo --seq 14 --temp-mc 3500
uv run python -m logger_sim.logger verify --device lg-0007 --shipment shp_demo # -> FAIL
```

Scenarios: `clean`, `case_a` (exporter's leg), `case_b` (carrier's leg), `case_c` (importer's leg), `tampered`.
All follow AWB 176-12345675 (EK531): dispatch 22:30Z, handover 00:45Z (RCS 00:40Z), collection 11:25Z (DLV 11:20Z).

## Ingest + verifier (step 4)

```bash
uv run python -m logger_sim.logger scenario logger_sim/scenarios/case_a.yaml --end-at now
uv run python -m logger_sim.logger register --device lg-0007 --url http://localhost:8000   # public key only
curl -u x:$DASHBOARD_PASSWORD -X POST localhost:8000/shipments/shp_demo/devices \
     -H 'Content-Type: application/json' -d '{"device_id":"lg-0007","position":"core"}'
uv run python -m logger_sim.logger upload --device lg-0007 --shipment shp_demo --url http://localhost:8000
```

- Ingest stores a record only if its hash and signature verify with the registered, active key
  paired to the shipment. One bad record refuses the whole batch (kept in `ingest_rejections`).
- The verifier (`app/verifier/core.py`, pure) rebuilds every record from the signed bytes, checks
  them against the columns and the ledger, then runs the 8.4 checks. Verdict `pass`/`review`/`fail`
  on delivered shipments (stored, moves to VERIFIED or MANUAL_REVIEW); `pending` preview before.
