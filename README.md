# ColdProof

**Signed temperature evidence and automatic billing for chilled air cargo.**

> AI writes the terms and the paperwork; signed evidence decides the money.

ColdProof follows a box of chilled seafood from a packhouse in Kochi (COK) to a cold store in
Dubai (DXB). A logger in the box signs every temperature reading into a hash chain. Four live
scans split the trip into the exporter's leg, the airline's leg and the importer's leg. When the
box arrives, the log is verified and each warm spell is placed on the leg where it happened. Then:

- if the exporter's leg was warm, the exporter's Stripe invoice is reduced by the agreed tier;
- if the airline's leg was warm, the invoice stays whole and a claim pack against the airline is
  prepared before the deadline;
- if anything about the evidence is doubtful, nothing is billed automatically and the shipment
  goes to a person.

Built for the Stripe "Make It Count" hackathon (Track 1, usage-based billing). Everything runs in
Stripe test mode; no real money moves.

---

## Contents

1. [The problem](#1-the-problem)
2. [Why this problem](#2-why-this-problem)
3. [What ColdProof does](#3-what-coldproof-does)
4. [How it works (diagrams)](#4-how-it-works)
5. [Trust: what makes the evidence hard to fake](#5-trust-what-makes-the-evidence-hard-to-fake)
6. [Where AI is used, and where it is not](#6-where-ai-is-used-and-where-it-is-not)
7. [Stripe products used](#7-stripe-products-used)
8. [Setup](#8-setup)
9. [Using the app](#9-using-the-app)
10. [Running the demo](#10-running-the-demo)
11. [Command reference](#11-command-reference)
12. [Project layout](#12-project-layout)
13. [Limits and honest caveats](#13-limits-and-honest-caveats)
14. [License](#14-license)

---

## 1. The problem

An Indian exporter sells chilled seafood by air to an importer in the Gulf. The box passes
through at least four hands: the exporter's packhouse and truck, the forwarder, the airline and
its ground handlers, and the importer's truck. When the importer opens a warm box, today:

- the importer deducts or withholds payment, and the exporter disputes it;
- a passive logger, read days later, shows a spike, but not **who held the box** at the time;
- everyone blames the next party, and the airline's complaint deadline passes during the
  argument;
- a new importer hesitates to place a first order with an exporter they don't know.

The reading itself is rarely the problem. The problem is that nobody trusts it, nobody can say
whose leg it happened on, and nobody acts on it in time.

## 2. Why this problem

- **The law already decides who pays; it just needs proof.** Under FCA terms, risk passes to the
  importer when the goods are handed to the airline. A warm spell before that is the exporter's;
  after it, it is a claim against the airline. Knowing *when* the box got warm settles *who*
  pays.
- **Airline claims have hard deadlines.** Under the Montreal Convention 1999 (Art. 31), damage
  must be complained of in writing within **14 days** of receipt. Liability is limited to
  **26 SDR per kg** since 28 December 2024 (ICAO revision). The airline escapes liability if it
  proves the damage came from the goods' own nature or from someone else's packing (Art. 18).
- **Records win cases.** In *Wealmoor v KLM* [2025] EWHC 1706 (Comm), the cargo owner's claim
  for heat-damaged produce succeeded. Condition at acceptance was agreed, and logger data placed
  each warm spell on a leg in the airline's care. In 5 of the 7 court cases collected in the app,
  a logger or temperature recorder was part of the evidence.
- **The other side attacks unsigned loggers.** Carriers' insurers advise members to consider
  making "shipper's data logger information inadmissible as evidence of product abuse"
  (Britannia P&I). A log that anyone could have edited is weak evidence.
- **It fits usage-based billing.** The exporter pays per unit of work: per settled shipment and
  per claim pack sent.

Every legal and regulatory point in the app carries its source. See the **Real cases**, **Why a
logger** and **Loggers in the cases** pages, with links to the primary texts.

## 3. What ColdProof does

| Step | Who | What happens |
|---|---|---|
| Terms | Exporter, then importer | AI reads the buyer's purchase order and drafts the temperature terms (range, tolerance, discount tiers, Incoterm, who bears each leg), each item quoting its source line. People edit and approve; the terms are hashed and frozen. |
| Quote and deposit | Importer | A Stripe quote carries the terms hash. The importer accepts and pays a deposit by card through Stripe Checkout (3-D Secure). |
| Logger | Exporter | A logger is paired to the shipment and signs every reading into a hash chain. |
| Four scans | Exporter, forwarder, importer | Dispatch, handover to the airline (with the air waybill), collection at the destination, delivery. Each is a live scan bound to the logger chain, a one-time code, the phone's key, a photo and the location. |
| Verify | System | Signature, chain, scans, airline record, flight timing, photo reuse, location and physics are checked. Any failure → manual review. |
| Split by leg | System | The log is cut at the handover and collection scans. Only warmth on the exporter's legs is priced. |
| Money | System, then people | Exporter's leg warm → discount line on the Stripe invoice. Airline's leg warm → invoice whole, claim pack with deadline countdown. Importer's leg warm → recorded only. |
| Review window | Both | Both parties see the result and a plain-words explanation before the invoice is finalised. |
| Settle | Importer | The importer pays the balance on the Stripe hosted invoice; `invoice.paid` settles the shipment and meters our fee. |

**Pricing (estimate, to be validated with exporters):** USD 25 per settled shipment and
USD 10 per claim pack sent, billed to the exporter monthly through Stripe Billing meters.

## 4. How it works

### 4.1 System overview

```mermaid
flowchart LR
    subgraph Field
        L[Logger<br/>signs and chains readings]
        P[Phones<br/>exporter, forwarder, importer<br/>live scans]
    end
    subgraph ColdProof["ColdProof (one service + Postgres)"]
        I[Ingest API<br/>checks every signature]
        V[Verifier<br/>chain, scans, guardrails G1–G14]
        R[Rules engine<br/>legs, Incoterm, tiers]
        B[Billing orchestrator<br/>only code that calls Stripe]
        A[(Hash-chained<br/>audit ledger)]
        G[Model gateway<br/>AI drafts and explains,<br/>never sets an amount]
    end
    subgraph Stripe
        SE[Exporter's account<br/>quote, deposit, invoice]
        SP[ColdProof's account<br/>usage meters]
    end
    AL[Airline status feed<br/>mocked for the demo]

    L --> I --> V
    P --> V
    AL --> V
    V --> R --> B
    B --> SE
    B --> SP
    SE -- webhooks --> B
    G -. proposals and drafts .-> R
    V --> A
    B --> A
```

Three trust boundaries: the **verifier** alone decides whether evidence counts, the **billing
orchestrator** alone writes to Stripe, and the **model gateway** alone calls the AI model. The
model has no tools, and its output is only ever a proposal that a validator and a person accept.

### 4.2 The trip: three legs, four scans

```mermaid
flowchart LR
    PH([Packhouse<br/>Kochi]) -- "Exporter's leg<br/>truck to airport" --> COK([Airline acceptance<br/>COK cargo terminal])
    COK -- "Airline's leg<br/>wait, flight, unload" --> DXB([Destination terminal<br/>DXB])
    DXB -- "Importer's leg<br/>truck to cold store" --> CS([Cold store<br/>Dubai])

    PH -. "1. Dispatch scan<br/>(exporter)" .- PH
    COK -. "2. Handover scan + AWB<br/>(forwarder) · risk passes under FCA" .- COK
    DXB -. "3. Collection scan<br/>(importer)" .- DXB
    CS -. "4. Delivery scan<br/>(importer)" .- CS
```

### 4.3 End-to-end sequence

```mermaid
sequenceDiagram
    autonumber
    actor E as Exporter
    actor I as Importer
    actor F as Forwarder
    participant C as ColdProof
    participant S as Stripe (exporter's account)

    E->>C: Upload purchase order
    C->>C: AI drafts terms, each item cited
    E->>C: Edit and freeze terms (hashed)
    C->>S: Create quote with terms hash
    I->>C: Accept terms (same hash)
    C->>S: Accept quote, create Checkout for deposit
    I->>S: Pay deposit (card, 3-D Secure)
    S-->>C: checkout.session.completed (webhook)
    E->>C: Start logger, dispatch scan
    F->>C: Handover scan with air waybill
    I->>C: Collection scan
    I->>C: Delivery scan
    C->>C: Verify evidence, split by leg, apply tiers
    C->>S: Add adjustment line to draft invoice
    Note over E,I: Review window: both see the result and explanation
    C->>S: Finalise and send invoice
    I->>S: Pay balance
    S-->>C: invoice.paid (webhook) → SETTLED
    C->>C: Meter event to ColdProof's own billing
```

### 4.4 Who pays: the money decision

```mermaid
flowchart TD
    D[Delivered] --> V{Evidence verifies?<br/>signature, chain,<br/>scans, guardrails}
    V -- No, or any guardrail fails --> MR[Manual review<br/>nothing billed automatically]
    MR --> BS[Both parties sign off<br/>an agreed amount]
    BS --> INV
    V -- Yes --> W{Where was it warm?}
    W -- "Exporter's leg" --> T[Tier from degree-minutes<br/>discount line on invoice]
    W -- "Airline's leg (FCA)" --> CL[Invoice whole<br/>claim pack + 14-day countdown]
    W -- "Importer's leg" --> RO[Recorded only<br/>no discount, no claim]
    W -- "Nowhere" --> FULL[Full price]
    T --> INV[Review window → invoice finalised]
    CL --> INV
    RO --> INV
    FULL --> INV
    INV --> PAID[Importer pays → Settled]
```

The discount is worked out in **degree-minutes**: how far above the limit, multiplied by how
long. A spell shorter than the tolerance counts as zero, and a data gap longer than the limit
counts as out of range, against whoever bears that leg. The **Discount rules** page in the app
shows the tiers and has a calculator. Worked example (Case A): 95 minutes averaging 2.1 °C above
the limit is 199.5 degree-minutes, the 8 % tier, USD 640 off a USD 8,000 shipment.

### 4.5 Shipment states

```mermaid
stateDiagram-v2
    [*] --> DRAFT
    DRAFT --> TERMS_PROPOSED: AI draft passes checks
    TERMS_PROPOSED --> TERMS_APPROVED: exporter approves (hash)
    TERMS_APPROVED --> QUOTED: Stripe quote finalised
    QUOTED --> ACCEPTED: importer accepts same hash
    ACCEPTED --> DEPOSIT_PAID: checkout.session.completed
    DEPOSIT_PAID --> IN_EXPORTER_LEG: dispatch scan
    IN_EXPORTER_LEG --> IN_CARRIER_LEG: handover scan + AWB
    IN_CARRIER_LEG --> IN_IMPORTER_LEG: collection scan
    IN_IMPORTER_LEG --> DELIVERED: delivery scan
    DELIVERED --> VERIFIED: all checks pass
    DELIVERED --> MANUAL_REVIEW: any check fails
    VERIFIED --> IN_REVIEW_WINDOW: rules + explanation
    IN_REVIEW_WINDOW --> FINALISED: window ends
    IN_REVIEW_WINDOW --> MANUAL_REVIEW: formal query
    MANUAL_REVIEW --> FINALISED: both parties sign off
    FINALISED --> SETTLED: invoice.paid
    SETTLED --> [*]
```

Every transition writes one entry to the hash-chained audit ledger. A transition not in this
diagram is rejected and logged.

## 5. Trust: what makes the evidence hard to fake

**Signed log.** Every reading is canonically encoded, hashed, linked to the previous record and
signed with the logger's own key (ECDSA P-256, SHA-256). Ingest stores a batch only if every record verifies against
the registered key; one bad record refuses the whole batch.

**Live, bound scans.** A scan is accepted only with all of these:

| | Guardrail | | Guardrail |
|---|---|---|---|
| G1 | One-time code, fresh | G8 | Flight timing plausible |
| G2 | Code signed into the logger chain | G9 | Weather plausible |
| G3 | Server time | G10 | Logger paired |
| G4 | Photo fingerprint signed | G11 | Both parties notified |
| G5 | Photo not reused | G12 | Ledger anchored |
| G6 | Location at the verified place | G13 | Right party scanned |
| G7 | Matches the airline record | G14 | Phone key registered |

**Fail closed.** Any guardrail failure sends the shipment to manual review. Money then moves only
after both parties sign off on an amount. A clean signature never overrides a held shipment.

**Anyone can check.** Each invoice carries the terms hash, the chain head, the logger key
fingerprint and a link to a public evidence page. That page offers the signed log as JSON and a
small offline checker (`tools/verify_evidence.py`, Python standard library plus the `cryptography`
package) that re-verifies the log without trusting ColdProof:

```bash
python verify.py shp_xxx-records.json
# VERIFIED: ...                             exit 0
# NOT VERIFIED: ...                         exit 1 (broken chain, bad signature, wrong terms)
# SIGNED LOG INTACT, BUT NOT CLEARED: ...   exit 3 (shipment held for review)
```

**Secrets.** The exporter's Stripe key is a restricted key, encrypted at rest (Fernet), never
logged and never sent to a browser. Logger private keys stay on the device (`logger_sim/keys/`,
git-ignored).

## 6. Where AI is used, and where it is not

| Job | Model | What it does | What it cannot do |
|---|---|---|---|
| Terms drafter | Claude Sonnet 5.5 | Reads the PO and spec, proposes terms; each item quotes its source sentence. | Set terms by itself. A validator checks every quote exists in the documents; a person approves. Instructions hidden in a document are flagged, not followed. |
| Explainer | Claude Haiku 5.5 | Turns the verified facts into plain words for both parties. | Change a number. Every number in the text is checked against the facts sheet. |
| Claim letter | Claude Haiku 5.5 | Drafts the complaint letter for the airline. | Send it. Code builds the evidence pack; a person sends it. |

The model has **no tools** and never sets an amount. Measured cost is about **USD 0.015 per
shipment**. Without an API key, the app still works: terms are filled in by hand and the
explanation falls back to the facts sheet.

## 7. Stripe products used

| Product | Used for |
|---|---|
| Quotes | Terms hash and goods value, accepted by the importer |
| Checkout | Card deposit with 3-D Secure |
| Invoicing | Balance invoice with the temperature adjustment line and evidence link; hosted invoice page |
| Credit notes / refunds | Corrections after manual review, cancellations |
| Billing meters + subscription | ColdProof's own fee: `shipments_settled`, `claim_packs_sent` |
| Webhooks | `checkout.session.completed`, `quote.*`, `invoice.*`, `credit_note.created`, `charge.refunded` drive the state machine |

Two sandboxes stand in for two companies: the **exporter's** account (quotes, deposits,
invoices), accessed with a restricted key, and **ColdProof's** account (meters and our own
invoice). ColdProof never holds or passes on money: it is not escrow.

## 8. Setup

**Needs:** Python 3.12 with [uv](https://docs.astral.sh/uv/), Docker, the
[Stripe CLI](https://docs.stripe.com/stripe-cli), and optionally an Anthropic API key.

```bash
cp .env.example .env                    # then fill in the keys (see below)
docker compose up -d --wait             # Postgres 16: owner + restricted app role + test DB
uv sync                                 # Python dependencies
uv run python -m app.db migrate         # apply migrations/*.sql
uv run python seed.py                   # demo exporter, importer, users, places, lanes
uv run pytest                           # full test suite (uses the coldproof_test database)
```

**`.env` keys:**

| Key | What to put |
|---|---|
| `DATABASE_URL`, `MIGRATION_DATABASE_URL`, `TEST_*` | Defaults work with `docker-compose.yml` |
| `APP_BASE_URL` | `http://localhost:8000`, or a public https address if phones on other networks must reach it |
| `SECRET_KEY`, `FERNET_KEY` | Generate fresh values; never reuse the examples |
| `EXPORTER_STRIPE_RESTRICTED_KEY`, `EXPORTER_STRIPE_WEBHOOK_SECRET` | Sandbox playing the exporter |
| `PLATFORM_STRIPE_SECRET_KEY`, `PLATFORM_STRIPE_WEBHOOK_SECRET` | ColdProof's own sandbox |
| `STRIPE_API_VERSION` | The version pinned in your Stripe dashboard |
| `ANTHROPIC_API_KEY` | Optional; without it the AI cards show "unavailable" |
| `DEMO_MODE` | `true` only on a demo server (see below) |
| `DASHBOARD_PASSWORD` | Optional extra gate for the whole portal |

**Run it** (three terminals):

```bash
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
stripe listen --api-key "$PLATFORM_STRIPE_SECRET_KEY" \
  --forward-to localhost:8000/webhooks/stripe/exporter \
  --events checkout.session.completed,checkout.session.async_payment_succeeded,checkout.session.expired,quote.finalized,quote.accepted,invoice.finalized,invoice.sent,invoice.paid,invoice.payment_failed,credit_note.created,charge.refunded
uv run python -m app.demo.preflight     # checks database, ledger, Stripe, webhooks, AI, demo run
```

Then open `http://localhost:8000`. Phone scans need the phone to reach the app over https, so
for scanning from a phone, put the app behind a public https address of your own and set
`APP_BASE_URL` to it.

## 9. Using the app

### Signing in

- **Normal mode:** sign in with an account's e-mail and password.
- **Demo mode** (`DEMO_MODE=true`): no passwords. The sign-in page offers **Continue as**
  Exporter, Importer, Forwarder or Admin, and a **View as** switch in the sidebar (top bar on
  phones) changes user instantly. Turn demo mode off anywhere real people's data lives.

### Pages

| Page | For | What it shows |
|---|---|---|
| Dashboard | Everyone | Shipments by state, what needs your action |
| Shipments | Everyone | All shipments; **New shipment** (exporter, admin) starts a trade on a registered lane |
| Shipment | Parties to it | Tabs: Agreement (AI terms, freeze, quote, accept, deposit), Scans, Evidence (chart by leg), Invoice, Claims |
| Scan | Exporter, forwarder, importer | The live scan for your next checkpoint |
| Lanes / Places | Admin | Registered routes and the verified places they need |
| Discount rules | Everyone | Tiers, tolerance, cap, and a calculator |
| Real cases | Everyone | Court cases and fraud cases about cold-chain losses, with sources |
| Why a logger / Loggers in the cases | Everyone | Rules that need time–temperature records, and the role a logger played in each case |
| Billing | Exporter | ColdProof's own Stripe bill: settled shipments and claim packs |
| Outbox / Audit | Admin | Messages as sent; the hash-chained ledger |

### A shipment, step by step

1. **Exporter:** Shipments → **New shipment**, pick the lane (e.g. COK → DXB) and goods value.
2. **Exporter:** Agreement → upload the purchase order → **Draft terms with AI** → edit →
   **Freeze terms** → **Create quote in Stripe**.
3. **Importer:** **Accept terms** (compare the hash) → **Pay deposit**.
4. **Exporter:** **Start the demo logger** (demo mode) or pair a logger, then the **dispatch scan**.
5. **Forwarder:** **handover scan** with the air waybill number. In demo mode the shipment's own
   valid demo air waybill is filled in for you.
6. **Importer:** **collection scan**, then **delivery scan**.
7. **Admin:** **Run final verification**. The result, the leg chart and the explanation appear
   for both parties.
8. After the review window: the invoice is finalised in Stripe and the **importer pays** it.
   If the airline's leg was warm, the importer opens **Claims → Prepare the claim pack** and
   sends it.

## 10. Running the demo

The full runbook is in [DEMO.md](DEMO.md). In short:

```bash
uv run python -m app.demo.stage --tag run1   # five shipments: _a, _a_backup, _b, _tamper, _forged
# as Importer, pay the deposit on _a_backup, _b, _tamper and _forged
uv run python -m app.demo.preflight          # must end in READY
```

| Shipment | Replay | Outcome |
|---|---|---|
| `_a` / `_a_backup` | `case_a` | Warm on the exporter's truck → 8 % tier, USD 640 off |
| `_b` | `case_b` | Warm on the apron → invoice whole, claim pack against the airline |
| `_tamper` | `tampered` | One reading edited → chain broken → manual review, nothing billed |
| `_forged` | `forged_handover` | Reused photo and a time that contradicts the airline record → manual review |

**Replays and simulated locations** exist only in demo mode, only on demo shipments, and are
labelled "demo replay" or "simulated location" on every page and on the invoice. A live trip
made in minutes always ends in manual review: no real airline record matches it, which is the
system working as designed.

**Test cards:** `4000 0027 6000 3184` (asks for 3-D Secure; click Complete) or
`4242 4242 4242 4242`; any future expiry, any CVC.

## 11. Command reference

```bash
# Logger simulator: a stand-in for a signing temperature logger
uv run python -m logger_sim.logger scenario logger_sim/scenarios/case_a.yaml
uv run python -m logger_sim.logger verify --device lg-0007 --shipment shp_demo
uv run python -m logger_sim.logger tamper --device lg-0007 --shipment shp_demo --seq 14 --temp-mc 3500
# scenarios: clean, case_a, case_b, case_c, tampered, forged_handover

# Offline evidence check (what an importer or court would run)
python tools/verify_evidence.py shp_xxx-records.json

# AI
uv run python -m eval.run_eval              # terms drafter eval, incl. a prompt-injection document
uv run python -m app.ai.usage               # tokens and cost per job

# Demo
uv run python -m app.demo.stage --tag runN  # stage a fresh set (older runs are archived, not deleted)
uv run python -m app.demo.preflight
```

## 12. Project layout

```
app/
  ai/          model gateway, terms drafter, validator, explainer, numbers check
  billing/     billing orchestrator: the only code that calls Stripe
  carrier/     mocked airline status feed
  claims/      claim pack and letter
  ingest/      logger record ingest (signature and chain checks)
  verifier/    pure verifier: rebuilds every record, runs the checks
  rules/       terms, legs, degree-minutes, tiers
  scans/       live scans and guardrails G1–G14
  webhooks/    Stripe webhook handler (signature, dedupe, re-read from Stripe)
  demo/        stage, replay, preflight
  web/         pages, templates, static files
  state_machine.py, audit.py, chain.py, canonical.py, crypto.py
logger_sim/    logger simulator and trip scenarios
tools/         offline evidence checker
eval/          drafter eval documents and results
migrations/    SQL migrations
tests/         pytest suite
HANDOFF.md     full specification and decisions
DEMO.md        demo runbook
```

## 13. Limits and honest caveats

- **Software cannot stop everything.** A logger moved to a colder spot, or a box swapped before
  dispatch, is not detectable by software alone. ColdProof makes such tricks visible where it can
  (placement photo, physics checks, airline timeline) and sends doubtful cases to a person.
- **The airline feed is mocked** for the demo. A real deployment needs a carrier data source.
- **The logger is a simulator.** The signing scheme is designed for a real logger that holds its
  own key.
- **A claim pack preserves the right to claim; it doesn't guarantee recovery.** Recovery is capped
  and takes weeks.
- **Prices are estimates** to be validated with exporters.
- **Not legal advice.** The legal pages explain why records matter.

## 14. License

[MIT](LICENSE) © 2026 ColdProof contributors.
