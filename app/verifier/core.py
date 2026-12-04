"""Evidence verifier (HANDOFF 8.4). Pure: same inputs -> same report, no DB, no clock.

It never trusts stored columns: every record is rebuilt from the exact signed bytes kept at
ingest, re-hashed and re-verified with the device public key, then compared with the columns
the rest of the app reads. The ledger's record of what was accepted at ingest is checked too,
so rows deleted after the fact (by anyone, including the platform) are caught.

Severity per finding:
    fail    -> HARD FAIL (verdict fail, manual review, never a payout)
    review  -> verdict review (manual review)
    gap     -> no verdict change; the rules engine applies the terms' gap rule (step 5)
    pending -> expected later (shipment not delivered yet); only in previews
    notice  -> shown on the evidence page, no effect
Verdict: any fail -> fail; else any review -> review; else any pending -> pending; else pass.
"""

import json
from dataclasses import asdict, dataclass, field
from typing import Any

from app import chain, crypto
from app.canonical import canonical_hash, sha256_hex

RULES_VERSION = "verifier-3"      # 2: scan safeguards force review; 3: airline records (G7/G8)
KINDS = ("dispatch", "handover", "collection", "delivery")

# Display order + plain-language names for the evidence page.
CHECKS = {
    "device": "Device registered and active",
    "signature": "Every record signed by the device key",
    "chain": "Hash chain intact from genesis",
    "stored_copy": "Stored rows match signed bytes and the ledger",
    "checkpoints": "All four scans are in the logger chain",
    "checkpoint_order": "Scans in order",
    "sequence": "No missing records",
    "interval": "Reading interval",
    "clock": "Logger clock sane",
    "rate_of_change": "Physically plausible temperature changes",
    "flatline": "Not a flat or synthetic trace",
    "two_logger": "Two loggers agree",
    "coverage": "Log covers dispatch to delivery",
    "scan_guards": "Scan safeguards (code, logger, photo, location)",
}
SEVERITY_RANK = {"fail": 4, "review": 3, "pending": 2, "gap": 1, "notice": 0}


@dataclass(frozen=True)
class Config:
    """Thresholds (8.4 starting values). Overridden from the frozen terms where present."""
    interval_s: int = 300
    max_gap_s: int = 900
    checkpoint_drift_s: int = 600      # |logger ts - server scan time| on checkpoint records
    future_drift_s: int = 600          # a record may not claim a time after it was received
    rate_limit_mC: int = 2000          # > 2 C ...
    rate_window_s: int = 300           # ... per 5 minutes
    flatline_s: int = 3 * 3600         # identical readings for longer than this
    two_logger_mC: int = 1500
    two_logger_s: int = 1800
    coverage_bp: int = 9500
    min_coverage_bp: int = 5000        # below this the log cannot be priced at all -> review

    @classmethod
    def from_terms(cls, body: dict[str, Any] | None) -> "Config":
        if not body:
            return cls()
        over: dict[str, int] = {}
        iv = body.get("interval_s")
        if isinstance(iv, int) and not isinstance(iv, bool) and iv > 0:
            over["interval_s"] = iv
        gap = body.get("gap_rule")
        if isinstance(gap, dict) and isinstance(gap.get("max_gap_s"), int) \
                and not isinstance(gap["max_gap_s"], bool) and gap["max_gap_s"] > 0:
            over["max_gap_s"] = gap["max_gap_s"]
        extra = body.get("verifier")
        if isinstance(extra, dict):
            for k in cls.__dataclass_fields__:
                v = extra.get(k)
                if isinstance(v, int) and not isinstance(v, bool) and v > 0:
                    over[k] = v
        return cls(**over)


@dataclass
class StoredRow:
    """One row of `readings` as stored (columns + the exact signed bytes)."""
    seq: int
    ts: int
    type: str
    temp_mc: int | None
    challenge_code: str | None
    prev_hash: str
    hash: str
    sig: str
    raw_bytes: bytes
    received_ts: int


@dataclass
class DeviceInput:
    device_id: str
    status: str | None            # None = not registered
    public_key_pem: str | None
    position: str
    rows: list[StoredRow]
    conflicts: list[int] = field(default_factory=list)                 # seqs signed twice
    ledger: list[dict[str, Any]] = field(default_factory=list)         # readings.ingested payloads
    rejected_uploads: int = 0


@dataclass
class Scan:
    kind: str
    device_id: str
    chain_seq: int
    chain_head: str
    challenge_code: str
    logger_ts: int
    server_ts: int


@dataclass
class Inputs:
    shipment_id: str
    delivered: bool
    devices: list[DeviceInput]
    scans: list[Scan]
    config: Config = field(default_factory=Config)
    ledger_intact: bool = True         # the audit hash chain verified (service checks it)
    guardrails: list[dict[str, Any]] = field(default_factory=list)   # guardrail_results rows


@dataclass(frozen=True)
class Finding:
    check: str
    severity: str
    detail: str
    device_id: str | None = None
    seq: int | None = None


@dataclass
class Report:
    shipment_id: str
    verdict: str
    final: bool
    findings: list[Finding]
    checks: dict[str, str]                 # check -> worst severity, or "pass"
    gaps: list[dict[str, Any]]             # {device_id, start_ts, end_ts, seconds, reason}
    window: dict[str, Any]                 # {start_ts, end_ts, source}
    records: dict[str, int]                # device_id -> stored records
    input_hash: str
    rules_version: str = RULES_VERSION
    config: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["findings"] = [asdict(f) for f in self.findings]
        return d


# --- helpers ------------------------------------------------------------------------------

def _envelope_from_row(row: StoredRow) -> tuple[dict | None, str | None]:
    """Rebuild the signed envelope from the exact bytes; compare with the columns."""
    try:
        env = json.loads(row.raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, "stored bytes are not valid JSON"
    rec = env.get("record") if isinstance(env, dict) else None
    if not isinstance(rec, dict):
        return None, "stored bytes hold no record"
    cols = {"seq": row.seq, "ts": row.ts, "type": row.type, "temp_mC": row.temp_mc,
            "challenge_code": row.challenge_code, "prev_hash": row.prev_hash}
    diff = sorted(k for k, v in cols.items() if rec.get(k) != v)
    if env.get("hash") != row.hash:
        diff.append("hash")
    if env.get("sig") != row.sig:
        diff.append("sig")
    if diff:
        return env, "stored columns differ from the signed bytes: " + ", ".join(diff)
    return env, None


def _runs(flags: list[bool]) -> list[tuple[int, int]]:
    """Index ranges [i, j] of consecutive True values."""
    out, start = [], None
    for i, f in enumerate(flags + [False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            out.append((start, i - 1))
            start = None
    return out


# --- the verifier -------------------------------------------------------------------------

def verify(inp: Inputs) -> Report:
    cfg = inp.config
    F: list[Finding] = []
    gaps: list[dict[str, Any]] = []

    def add(check, severity, detail, device_id=None, seq=None):
        F.append(Finding(check, severity, detail, device_id, seq))

    if not inp.ledger_intact:
        add("stored_copy", "fail", "the audit ledger hash chain does not verify; "
            "ingest records cannot be trusted")
    if not inp.devices:
        add("device", "fail" if inp.delivered else "pending", "no logger paired to this shipment")

    chains: dict[str, list[dict]] = {}          # device -> envelopes in seq order (verified)
    received: dict[str, dict[int, int]] = {}
    for dev in inp.devices:
        did = dev.device_id
        if dev.status is None or not dev.public_key_pem:
            add("device", "fail", "logger is not registered", did)
            continue
        if dev.status != "active":
            add("device", "fail", "logger key is revoked; its records do not count", did)

        rows = sorted(dev.rows, key=lambda r: r.seq)
        envs: list[dict] = []
        for r in rows:
            env, problem = _envelope_from_row(r)
            if problem:
                add("stored_copy", "fail", problem, did, r.seq)
            if env is not None:
                envs.append(env)
        received[did] = {r.seq: r.received_ts for r in rows}

        # Ledger: every record accepted at ingest must still be stored, unchanged, and every
        # stored record must have come through ingest (catches inserts that bypass it and
        # ledger entries removed from the tail, which the hash chain alone cannot see).
        stored_hash = {r.seq: r.hash for r in rows}
        in_ledger = {s for b in dev.ledger for s in (b.get("seqs") or [])}
        stray = [s for s in sorted(stored_hash) if s not in in_ledger]
        if stray:
            add("stored_copy", "fail", f"{len(stray)} stored record(s) have no ingest entry in the "
                f"ledger (first seq {stray[0]})", did, stray[0])
        for batch in dev.ledger:
            seqs = batch.get("seqs") or []
            missing = [s for s in seqs if s not in stored_hash]
            if missing:
                add("stored_copy", "fail",
                    f"{len(missing)} record(s) accepted at ingest are no longer stored "
                    f"(first seq {missing[0]})", did, missing[0])
                continue
            digest = sha256_hex("\n".join(stored_hash[s] for s in seqs).encode())
            if digest != batch.get("hashes_sha256"):
                add("stored_copy", "fail", "stored records differ from those accepted at ingest",
                    did)

        for s in dev.conflicts:
            add("chain", "fail", f"the device signed two different records for seq {s}", did, s)
        if dev.rejected_uploads:
            add("signature", "notice",
                f"{dev.rejected_uploads} upload(s) with altered or unsigned records were refused "
                "at ingest; none of them is evidence", did)

        if not envs:
            add("chain", "fail" if inp.delivered else "pending", "no records uploaded yet", did)
            continue

        res = chain.verify(envs, dev.public_key_pem, shipment_id=inp.shipment_id, device_id=did)
        gap_at = {p.index for p in res.problems if p.code == "seq_gap"}
        for p in res.problems:
            if p.code in ("bad_shape", "bad_hash", "bad_signature"):
                add("signature", "fail", p.detail, did, p.seq)
            elif p.code == "seq_gap":
                add("sequence", "gap", p.detail, did, p.seq)
            elif p.code == "broken_link" and p.index in gap_at:
                pass        # consequence of the missing records, already a gap
            elif p.code == "ts_backwards":
                add("clock", "review", p.detail, did, p.seq)
            else:           # genesis_mismatch, broken_link, wrong_*, seq_repeat/backwards
                add("chain", "fail", p.detail, did, p.seq)
        chains[did] = envs

        for e in envs:
            r = e["record"]
            rts = received[did].get(r["seq"])
            if rts is not None and r["ts"] > rts + cfg.future_drift_s:
                add("clock", "review", "record claims a time after the server received it",
                    did, r["seq"])
                break

    # --- scans: presence, binding to the chain, order, clock ---------------------------------
    by_kind = {s.kind: s for s in inp.scans}
    for kind in KINDS:
        sc = by_kind.get(kind)
        if sc is None:
            add("checkpoints", "fail" if inp.delivered else "pending", f"no {kind} scan recorded")
            continue
        envs = chains.get(sc.device_id)
        if envs is None:
            if sc.device_id not in {d.device_id for d in inp.devices}:
                add("checkpoints", "fail", f"{kind} scan names a logger not paired to this shipment",
                    sc.device_id, sc.chain_seq)
            else:
                add("checkpoints", "fail", f"{kind} scan points into a chain that failed to load",
                    sc.device_id, sc.chain_seq)
            continue
        hit = next((e for e in envs if e["record"]["seq"] == sc.chain_seq), None)
        if hit is None:
            add("checkpoints", "fail", f"{kind} checkpoint record (seq {sc.chain_seq}) is not in "
                "the uploaded chain", sc.device_id, sc.chain_seq)
            continue
        r = hit["record"]
        if r["type"] != "checkpoint" or hit["hash"] != sc.chain_head:
            add("checkpoints", "fail", f"{kind} scan head does not match the chain record",
                sc.device_id, sc.chain_seq)
        elif r["challenge_code"] != sc.challenge_code:
            add("checkpoints", "fail", f"{kind} code in the chain differs from the scan",
                sc.device_id, sc.chain_seq)
        elif r["ts"] != sc.logger_ts:
            add("checkpoints", "fail", f"{kind} logger time differs from the scan record",
                sc.device_id, sc.chain_seq)
        if abs(sc.logger_ts - sc.server_ts) > cfg.checkpoint_drift_s:
            add("clock", "review", f"{kind}: logger clock is {abs(sc.logger_ts - sc.server_ts)} s "
                f"from server time (limit {cfg.checkpoint_drift_s} s)", sc.device_id, sc.chain_seq)

    present = [by_kind[k] for k in KINDS if k in by_kind]
    for a, b in zip(present, present[1:]):
        if not a.server_ts < b.server_ts:
            add("checkpoint_order", "fail", f"{b.kind} scanned before {a.kind} (server time)")
        if a.logger_ts >= b.logger_ts:
            add("checkpoint_order", "fail", f"{b.kind} before {a.kind} on the logger clock")
        if a.device_id == b.device_id and not a.chain_seq < b.chain_seq:
            add("checkpoint_order", "fail", f"{b.kind} is earlier in the chain than {a.kind}")

    # --- window: dispatch -> delivery on the logger clock (rule 12, decision log) ------------
    all_ts = [e["record"]["ts"] for envs in chains.values() for e in envs]
    if "dispatch" in by_kind and "delivery" in by_kind:
        w_start, w_end, w_src = by_kind["dispatch"].logger_ts, by_kind["delivery"].logger_ts, "scans"
    elif all_ts:
        w_start = by_kind["dispatch"].logger_ts if "dispatch" in by_kind else min(all_ts)
        w_end = max(all_ts)
        w_src = "chain (preview: not delivered yet)"
    else:
        w_start = w_end = None
        w_src = "none"

    # --- per-device readings checks inside the window ----------------------------------------
    series: dict[str, list[tuple[int, int, int]]] = {}       # device -> [(ts, temp, seq)]
    for did, envs in chains.items():
        pts = [(e["record"]["ts"], e["record"]["temp_mC"], e["record"]["seq"]) for e in envs
               if e["record"]["type"] == "reading"
               and w_start is not None and w_start <= e["record"]["ts"] <= w_end]
        series[did] = pts
        if not pts:
            if w_start is not None and w_end > w_start:
                add("coverage", "review", "no readings inside the dispatch-delivery window", did)
                gaps.append({"device_id": did, "start_ts": w_start, "end_ts": w_end,
                             "seconds": w_end - w_start, "reason": "no readings"})
            continue

        hi, lo = cfg.interval_s * 3 // 2, cfg.interval_s // 2
        uncovered = 0
        edges = [(w_start, pts[0][0], "before first reading")]
        edges += [(a[0], b[0], "between readings") for a, b in zip(pts, pts[1:])]
        edges += [(pts[-1][0], w_end, "after last reading")]
        for i, (t0, t1, why) in enumerate(edges):
            dt = t1 - t0
            if dt > hi:
                gaps.append({"device_id": did, "start_ts": t0, "end_ts": t1, "seconds": dt,
                             "reason": why})
                uncovered += dt - cfg.interval_s
                add("interval", "gap", f"{dt} s without a reading ({why})", did)
            elif why == "between readings" and dt < lo:
                add("interval", "review", f"readings only {dt} s apart (expected "
                    f"{cfg.interval_s} s)", did, pts[i][2])

        span = w_end - w_start
        if span > 0:
            cov_bp = max(0, (span - uncovered) * 10000 // span)
            if cov_bp < cfg.min_coverage_bp:
                # Withholding most of a log must not slip through as "just gaps".
                add("coverage", "review", f"log covers only {cov_bp / 100:.1f}% of the window "
                    f"(below {cfg.min_coverage_bp / 100:.0f}%, cannot be priced)", did)
            elif cov_bp < cfg.coverage_bp:
                add("coverage", "gap", f"log covers {cov_bp / 100:.1f}% of the window "
                    f"(minimum {cfg.coverage_bp / 100:.0f}%)", did)

        for (t0, v0, _), (t1, v1, s1) in zip(pts, pts[1:]):
            dt = t1 - t0
            if dt > 0 and abs(v1 - v0) * cfg.rate_window_s > cfg.rate_limit_mC * dt:
                add("rate_of_change", "review", f"{abs(v1 - v0) / 1000:.1f} °C change in {dt} s "
                    f"(limit {cfg.rate_limit_mC / 1000:.1f} °C per {cfg.rate_window_s // 60} min)",
                    did, s1)

        same = [False] + [pts[i][1] == pts[i - 1][1] for i in range(1, len(pts))]
        for i, j in _runs(same):
            dur = pts[j][0] - pts[i - 1][0]
            if dur > cfg.flatline_s:
                add("flatline", "review", f"identical readings for {dur // 60} min", did, pts[i][2])
        if len(pts) >= 3 and len({p[1] for p in pts}) == 1:
            add("flatline", "review", "zero variance over the whole transit", did)

    # --- two loggers ---------------------------------------------------------------------------
    ids = sorted(series)
    for a_i in range(len(ids)):
        for b_i in range(a_i + 1, len(ids)):
            A, B = series[ids[a_i]], series[ids[b_i]]
            if not A or not B:
                continue
            j, aligned = 0, []
            for t, v, _ in A:
                while j + 1 < len(B) and abs(B[j + 1][0] - t) <= abs(B[j][0] - t):
                    j += 1
                if abs(B[j][0] - t) <= cfg.interval_s // 2:
                    aligned.append((t, abs(v - B[j][1]) > cfg.two_logger_mC))
            for i, k in _runs([x[1] for x in aligned]):
                dur = aligned[k][0] - aligned[i][0]
                if dur > cfg.two_logger_s:
                    add("two_logger", "review", f"{ids[a_i]} and {ids[b_i]} differ by more than "
                        f"{cfg.two_logger_mC / 1000:.1f} °C for {dur // 60} min")

    # --- scan safeguards (rule 31, G14): any flag or fail -> manual review, never a payout ----
    for g in sorted(inp.guardrails, key=lambda g: (g.get("kind") or "", g["guardrail"])):
        if g["result"] in ("flag", "fail"):
            what = {"G5": "photo reuse", "G6": "location", "G7": "airline records",
                    "G8": "flight timing", "G9": "physics"}.get(g["guardrail"], g["guardrail"])
            add("scan_guards", "review",
                f"{(g.get('kind') or 'scan').title()} scan: {g['guardrail']} {what} "
                f"{g['result']}" + (f" ({g['why']})" if g.get("why") else ""))

    # --- verdict ------------------------------------------------------------------------------
    checks: dict[str, str] = {c: "pass" for c in CHECKS}
    for f in F:
        if f.severity == "notice":
            continue
        cur = checks[f.check]
        if cur == "pass" or SEVERITY_RANK[f.severity] > SEVERITY_RANK[cur]:
            checks[f.check] = f.severity
    if len(chains) < 2:
        checks["two_logger"] = "n/a"
    sev = {f.severity for f in F}
    verdict = ("fail" if "fail" in sev else "review" if "review" in sev
               else "pending" if "pending" in sev else "pass")

    input_hash = canonical_hash({
        "rules_version": RULES_VERSION,
        "shipment_id": inp.shipment_id,
        "delivered": inp.delivered,
        "ledger_intact": inp.ledger_intact,
        "guardrails": sorted([[g.get("checkpoint_id") or "", g["guardrail"], g["result"]]
                              for g in inp.guardrails]),
        "config": asdict(cfg),
        "devices": [{"device_id": d.device_id, "status": d.status,
                     "key_sha256": sha256_hex((d.public_key_pem or "").encode()),
                     "records_sha256": sha256_hex(b"".join(
                         r.raw_bytes for r in sorted(d.rows, key=lambda r: r.seq))),
                     "conflicts": sorted(d.conflicts)}
                    for d in sorted(inp.devices, key=lambda d: d.device_id)],
        "scans": [{"kind": s.kind, "device_id": s.device_id, "chain_seq": s.chain_seq,
                   "chain_head": s.chain_head, "logger_ts": s.logger_ts, "server_ts": s.server_ts}
                  for s in sorted(inp.scans, key=lambda s: KINDS.index(s.kind))],
    })
    F.sort(key=lambda f: (-SEVERITY_RANK[f.severity], list(CHECKS).index(f.check)))
    return Report(
        shipment_id=inp.shipment_id, verdict=verdict, final=inp.delivered, findings=F,
        checks=checks, gaps=gaps,
        window={"start_ts": w_start, "end_ts": w_end, "source": w_src},
        records={d.device_id: len(d.rows) for d in inp.devices},
        input_hash=input_hash, config=asdict(cfg))
