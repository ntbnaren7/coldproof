"""What the AI has cost so far.  uv run python -m app.ai.usage

Reads the billed tokens logged on every model call (ai_calls) and prices them at list price
(gateway.PRICES). An estimate for planning only: Anthropic's invoice is the real number.
"""

from app.ai import gateway


def summary(conn) -> dict:
    rows = conn.execute("SELECT purpose, model, shipment_id, input_tokens, output_tokens"
                        " FROM ai_calls").fetchall()
    by_job: dict[tuple, dict] = {}
    by_ship: dict[str, float] = {}
    unpriced = 0
    for r in rows:
        j = by_job.setdefault((r["purpose"], r["model"]),
                              {"calls": 0, "input_tokens": 0, "output_tokens": 0, "usd": 0.0})
        j["calls"] += 1
        j["input_tokens"] += r["input_tokens"] or 0
        j["output_tokens"] += r["output_tokens"] or 0
        usd = gateway.cost_usd(r["model"], r["input_tokens"], r["output_tokens"])
        if usd is None:
            unpriced += r["input_tokens"] is not None      # reached the model but not priceable
            continue
        j["usd"] += usd
        if r["shipment_id"]:
            by_ship[r["shipment_id"]] = by_ship.get(r["shipment_id"], 0.0) + usd
    return {"by_job": by_job, "by_shipment": by_ship, "unpriced_calls": unpriced,
            "models": dict(gateway.MODELS) | {p: gateway.model(p) for p in gateway.MODELS}}


def main() -> int:
    import app.config  # noqa: F401  (loads .env)
    from app import db
    with db.connect() as conn:
        s = summary(conn)
    print("Models in use: " + ", ".join(f"{p} -> {m}" for p, m in s["models"].items()))
    print(f"\n{'job':14} {'model':20} {'calls':>5} {'in tok':>9} {'out tok':>9} {'est. USD':>9}")
    for (purpose, mdl), j in sorted(s["by_job"].items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
        print(f"{purpose:14} {str(mdl):20} {j['calls']:>5} {j['input_tokens']:>9} "
              f"{j['output_tokens']:>9} {j['usd']:>9.4f}")
    if s["by_shipment"]:
        costs = sorted(s["by_shipment"].values())
        print(f"\nPer shipment ({len(costs)}): average ${sum(costs) / len(costs):.4f}, "
              f"highest ${costs[-1]:.4f}")
    if s["unpriced_calls"]:
        print(f"{s['unpriced_calls']} call(s) could not be priced (model not in the price list "
              "or prompt over 100k tokens)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
