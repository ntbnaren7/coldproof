"""The one door to the model (HANDOFF 11.1, rule 26).

call(...) sends a system prompt + untrusted data, asks for JSON matching `schema` (structured
outputs), checks the result against the same schema in code, retries once on a schema failure,
and logs every attempt to `ai_calls` (model, prompt version, input hash, output, validity,
latency, billed tokens). The model has no tools. If the model is unavailable, refuses, times out
or keeps returning invalid output, the caller gets `ok=False` and degrades (manual form).

Current models take no sampling parameters (temperature is rejected), so "temperature 0" is
replaced by: a strict output schema, a pinned prompt version, and a deterministic validator that
every value must pass afterwards.
"""

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any

from psycopg.types.json import Jsonb

from app import config  # noqa: F401  (loads .env: the API key is read from the environment)
from app.canonical import canonical_hash
from app.ids import new_id

# Which model does which job. The terms drafter reads messy commercial documents, must quote
# them word for word and must not follow planted instructions: Sonnet. The explainer and the
# claim letter write short text from a facts sheet we supply, every number is checked in code
# and both fall back to plain text: Haiku. One job can be switched for an eval comparison with
# AI_MODEL_<PURPOSE>, e.g. AI_MODEL_TERMS_DRAFT=claude-opus-5-5.
MODELS = {
    "terms_draft": "claude-sonnet-5-5",
    "explain": "claude-haiku-5-5",
    "claim_letter": "claude-haiku-5-5",
}
TIMEOUT_S = 60.0          # 11.1 said 30 s; adaptive thinking on long documents needs more
MAX_TOKENS = 16000

# USD per million tokens (input, output), list prices for prompts up to 100k tokens
# (platform.claude.com/docs/en/about-claude/pricing, checked 2026-12-04). Used only to estimate
# what the AI costs per shipment; Stripe and the settlement never read it.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
}
PRICED_UP_TO_TOKENS = 100_000


def model(purpose: str) -> str:
    return os.environ.get(f"AI_MODEL_{purpose.upper()}") or MODELS[purpose]


def cost_usd(mdl: str | None, input_tokens: int | None, output_tokens: int | None) -> float | None:
    """Estimated list-price cost of one call, or None when it cannot be priced here."""
    price = PRICES.get(mdl or "")
    if price is None or input_tokens is None or output_tokens is None \
            or input_tokens > PRICED_UP_TO_TOKENS:
        return None
    return (input_tokens * price[0] + output_tokens * price[1]) / 1_000_000


def _client():
    """Real Anthropic client (credentials from the environment). Tests replace this."""
    import anthropic
    return anthropic.Anthropic(timeout=TIMEOUT_S, max_retries=1)


@dataclass
class Result:
    ok: bool
    data: dict | None = None
    reason: str | None = None              # why it degraded (shown to the user, no secrets)
    call_ids: list[str] = field(default_factory=list)
    model: str | None = None


# --- schema check in code (the subset of JSON Schema we use) ---------------------------------

def schema_errors(value: Any, schema: dict, path: str = "$") -> list[str]:
    if "anyOf" in schema:
        if any(not schema_errors(value, s, path) for s in schema["anyOf"]):
            return []
        return [f"{path}: matches none of the allowed shapes"]
    t = schema.get("type")
    types = t if isinstance(t, list) else [t]
    ok_type = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
        "null": lambda v: v is None,
    }
    if t is not None and not any(ok_type[x](value) for x in types):
        return [f"{path}: expected {t}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: not one of {schema['enum']}"]
    errs: list[str] = []
    if isinstance(value, dict) and "properties" in schema:
        props = schema["properties"]
        for k in schema.get("required", []):
            if k not in value:
                errs.append(f"{path}.{k}: missing")
        if schema.get("additionalProperties") is False:
            errs += [f"{path}.{k}: not allowed" for k in value if k not in props]
        for k, v in value.items():
            if k in props:
                errs += schema_errors(v, props[k], f"{path}.{k}")
    if isinstance(value, list) and "items" in schema:
        for i, v in enumerate(value):
            errs += schema_errors(v, schema["items"], f"{path}[{i}]")
    return errs


# --- the call -----------------------------------------------------------------------------------

def _log(conn, *, purpose, prompt_version, input_hash, mdl, output, valid, latency_ms,
         shipment_id, attempt, stop_reason, error, input_tokens=None, output_tokens=None) -> str:
    cid = new_id("aic")
    if conn is None:                        # offline evaluation run: nothing to log into
        return cid
    conn.execute(
        "INSERT INTO ai_calls (id, purpose, model, prompt_version, input_hash, output_json,"
        " schema_valid, latency_ms, shipment_id, attempt, stop_reason, error, input_tokens,"
        " output_tokens) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (cid, purpose, mdl, prompt_version, input_hash,
         Jsonb(output) if output is not None else None, valid, latency_ms, shipment_id,
         attempt, stop_reason, (error or None) and error[:300], input_tokens, output_tokens))
    return cid


def call(conn, *, purpose: str, prompt_version: str, system: str, user: str, schema: dict,
         shipment_id: str | None = None, effort: str = "medium") -> Result:
    import anthropic
    input_hash = canonical_hash({"purpose": purpose, "prompt_version": prompt_version,
                                 "system": system, "user": user})
    res = Result(ok=False)
    for attempt in (1, 2):                      # one retry on schema failure / transient error
        t0 = time.monotonic()
        out, valid, stop, err, mdl = None, False, None, None, model(purpose)
        tin = tout = None
        try:
            msg = _client().beta.messages.create(
                model=mdl, max_tokens=MAX_TOKENS, system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": effort,
                               "format": {"type": "json_schema", "schema": schema}},
                betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            stop, mdl = msg.stop_reason, getattr(msg, "model", None) or mdl   # after a fallback
            usage = getattr(msg, "usage", None)                 # billed tokens, thinking included
            tin = getattr(usage, "input_tokens", None)
            tout = getattr(usage, "output_tokens", None)
            if stop == "refusal":
                err = "the model declined this request"
            elif stop == "max_tokens":
                err = "output cut off"
            else:
                text = next((b.text for b in msg.content if b.type == "text"), "")
                try:
                    out = json.loads(text)
                except json.JSONDecodeError:
                    err = "output was not JSON"
                else:
                    problems = schema_errors(out, schema)
                    valid = not problems
                    err = None if valid else "schema: " + "; ".join(problems[:5])
        except anthropic.APITimeoutError:
            err = "timed out"
        except anthropic.APIConnectionError:
            err = "could not reach the model"
        except anthropic.RateLimitError:
            err = "rate limited"
        except anthropic.APIStatusError as e:
            err = f"model API error {e.status_code}"
        except Exception as e:  # noqa: BLE001 - never let an AI failure break the money path
            err = f"unexpected {type(e).__name__}"
        cid = _log(conn, purpose=purpose, prompt_version=prompt_version, input_hash=input_hash,
                   mdl=mdl, output=out, valid=valid,
                   latency_ms=int((time.monotonic() - t0) * 1000), shipment_id=shipment_id,
                   attempt=attempt, stop_reason=stop, error=err, input_tokens=tin,
                   output_tokens=tout)
        res.call_ids.append(cid)
        res.model = mdl
        if valid:
            res.ok, res.data, res.reason = True, out, None
            return res
        res.reason = err
        if stop == "refusal":
            break                               # a decline is not retried
    return res
