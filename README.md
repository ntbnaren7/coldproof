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
