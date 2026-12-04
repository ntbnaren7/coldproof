"""The one door to the model (HANDOFF 11.1, rule 26).

call(...) sends a system prompt + untrusted data, asks for JSON matching `schema` (structured
outputs), checks the result against the same schema in code, retries once on a schema failure,
and logs every attempt to `ai_calls` (model, prompt version, input hash, output, validity,
latency). The model has no tools. If the model is unavailable, refuses, times out or keeps
returning invalid output, the caller gets `ok=False` and degrades (manual form).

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

DEFAULT_MODEL = "claude-opus-5-5"
TIMEOUT_S = 60.0          # 11.1 said 30 s; adaptive thinking on long documents needs more
MAX_TOKENS = 16000


def model() -> str:
    return os.environ.get("AI_MODEL") or DEFAULT_MODEL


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
         shipment_id, attempt, stop_reason, error) -> str:
    cid = new_id("aic")
    if conn is None:                        # offline evaluation run: nothing to log into
        return cid
    conn.execute(
        "INSERT INTO ai_calls (id, purpose, model, prompt_version, input_hash, output_json,"
        " schema_valid, latency_ms, shipment_id, attempt, stop_reason, error)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (cid, purpose, mdl, prompt_version, input_hash,
         Jsonb(output) if output is not None else None, valid, latency_ms, shipment_id,
         attempt, stop_reason, (error or None) and error[:300]))
    return cid


def call(conn, *, purpose: str, prompt_version: str, system: str, user: str, schema: dict,
         shipment_id: str | None = None, effort: str = "medium") -> Result:
    import anthropic
    input_hash = canonical_hash({"purpose": purpose, "prompt_version": prompt_version,
                                 "system": system, "user": user})
    res = Result(ok=False)
    for attempt in (1, 2):                      # one retry on schema failure / transient error
        t0 = time.monotonic()
        out, valid, stop, err, mdl = None, False, None, None, model()
        try:
            msg = _client().beta.messages.create(
                model=model(), max_tokens=MAX_TOKENS, system=system,
                messages=[{"role": "user", "content": user}],
                output_config={"effort": effort,
                               "format": {"type": "json_schema", "schema": schema}},
                betas=["server-side-fallback-2026-07-01"], fallbacks="default")
            stop, mdl = msg.stop_reason, getattr(msg, "model", None) or mdl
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
                   attempt=attempt, stop_reason=stop, error=err)
        res.call_ids.append(cid)
        res.model = mdl
        if valid:
            res.ok, res.data, res.reason = True, out, None
            return res
        res.reason = err
        if stop == "refusal":
            break                               # a decline is not retried
    return res
