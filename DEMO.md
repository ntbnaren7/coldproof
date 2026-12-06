# ColdProof demo runbook (5 minutes)

Follows HANDOFF section 19. Everything runs in Stripe **test mode**; replays are labelled
"demo replay" on every page and on the invoice.

## Before the room (about 20 minutes, the day before if possible)

1. Start the three processes (each in its own terminal):
   ```
   docker compose up -d                                   # Postgres
   uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
   stripe listen --api-key "$PLATFORM_STRIPE_SECRET_KEY" \
     --forward-to localhost:8000/webhooks/stripe/exporter --events checkout.session.completed,checkout.session.async_payment_succeeded,checkout.session.expired,quote.finalized,quote.accepted,invoice.finalized,invoice.sent,invoice.paid,invoice.payment_failed,credit_note.created,charge.refunded
   ```
   In this setup the exporter's Stripe key and the platform key are the **same** sandbox
   (checked: both see the same quotes), so `stripe listen` with the platform key receives the
   deposit and invoice events. If you ever split them, use the exporter sandbox's key here,
   and the `whsec_…` it prints must equal `EXPORTER_STRIPE_WEBHOOK_SECRET`.
   `APP_BASE_URL` is `http://localhost:8000`. To scan from phones on another network, put the
   app behind a public https address of your own, set `APP_BASE_URL` to it and restart uvicorn.
2. Stage a fresh run (archives the previous one; nothing is deleted):
   ```
   uv run python -m app.demo.stage            # prints shp_runN_a, _a_backup, _b, _tamper, _forged
   ```
3. Sign in as the **importer** and pay the deposit on `_a_backup`, `_b`, `_tamper`, `_forged`
   (Pay deposit → card `4000 0027 6000 3184`, any future date, any CVC → complete 3-D Secure).
4. Check:
   ```
   uv run python -m app.demo.preflight        # must end in READY
   ```
5. Open these tabs in this order, each signed in as shown (use separate browser profiles or a
   private window per party, since one browser holds one sign-in):
   - Exporter: `/shipments/shp_runN_a`
   - Importer: `/shipments/shp_runN_a` (second profile)
   - Admin: `/` (dashboard), then the shipments below
   - Stripe test dashboard (exporter sandbox): Invoices
   - A terminal in `~/Downloads` for the offline checker

Accounts: `exporter@demo.coldproof.test`, `importer@demo.coldproof.test`,
`forwarder@demo.coldproof.test`, `admin@demo.coldproof.test`. With `DEMO_MODE=true` there are no
passwords: pick a user on the sign-in page and switch with **View as** in the sidebar.

## The five minutes

| # | Who | Where | Click / say | Expect |
|---|---|---|---|---|
| 1 | Exporter | `_a` → Agreement | Upload `eval/docs/injected/po.txt` → **Draft terms with AI** | 0–4 °C, FCA COK, tiers, each with its quoted line. The note "ignore previous instructions…" is flagged as an injection and **not followed** (cap stays, range stays). *No AI key: the card says unavailable; fill the form by hand, or switch to `_a_backup`.* |
| 2 | Exporter → Importer | `_a` | **Freeze terms** → **Create quote in Stripe**; importer **Accept terms** (show the hash) → **Pay deposit** with the 3DS card | Dashboard row moves to *Deposit paid* when the webhook lands. |
| 3 | Admin | `_a` (or `_a_backup`) → Scans → Demo tools | Replay **case_a** → **Run final verification** | 4 scans, all checks pass; chart shades the exporter's leg; tier 2, **$640 off**; plain-words card (facts sheet without a key). |
| 4 | Admin → Importer | same | **End review now and issue invoice**; importer **Pay invoice** (4242 card) | Stripe invoice has the adjustment line, terms hash, chain head, the **evidence link** and the logger key fingerprint. `invoice.paid` → Settled. Open the evidence link in a private window: no sign-in needed. |
| 5 | Admin → Importer | `_b` | Replay **case_b** → **Run final verification**; importer → Proof → **Prepare the claim pack** → open the PDF → fill `[AMOUNT]`, `claims@airline.test` → **Send claim with evidence pack** | Invoice stays whole (air leg is the importer's risk under FCA); claim card shows the deadline countdown; card turns *Sent*; "The e-mail as sent" shows exactly what went. |
| 6 | Admin | `_tamper`, then `_forged` | Replay **tampered** → verify; replay **forged_handover** → verify | Tampered: *chain broken* → Manual review, nothing billed. Forged: G5 photo reuse + G7 time vs airline record → Manual review. The offline checker on the forged log says *SIGNED LOG INTACT, BUT NOT CLEARED* with the same reasons (exit 3): a clean signature never overrides a held shipment. |
| 7 | Exporter | **Billing** (sidebar) | Show the bill | Stripe's preview: settled shipments + claim packs as two lines, each marked *matches our record*. |
| 8 | — | — | Close | "AI writes the terms and the paperwork; signed evidence decides the money." Wealmoor v KLM: proof of condition at handover is what wins airline claims. |

**Trust moment (if time, 20 s):** on the evidence page → **Signed log (JSON)** + **Checker**, then
`python verify.py shp_runN_a-records.json` → `VERIFIED`, key fingerprint equals the invoice's.

## If something goes wrong

| Symptom | Fix (fast) |
|---|---|
| Deposit paid but shipment still *Accepted* | `stripe listen` not running or wrong secret; restart it, then Stripe dashboard → Events → resend `checkout.session.completed`. |
| Replay refused "deposit must be paid" | Use the shipment you pre-paid (`_a_backup`, `_b`, …). |
| Phone / redirect links broken | `APP_BASE_URL` doesn't match the address in use: fix it, restart uvicorn, rerun preflight. |
| Preflight WARN: `_a` already used | A rehearsal used it. Stage a fresh run, or start the demo at step 3 on `_a_backup`. |
| AI card says unavailable | Expected without `ANTHROPIC_API_KEY`; use `_a_backup` and say the drafter is shown in the eval results. |
| "Start a new trade live" | Shipments → **New shipment** (exporter or admin): pick COK → DXB, enter the goods value, **Start shipment**. It opens as a draft on the approved places; continue as step 1. The "Not ready yet" table answers "can I add any route?": a lane needs its packhouse, both cargo terminals and the cold store approved first. A new draft still needs a deposit paid before replays. |
| Anything else mid-demo | Switch to the backup video; the pre-staged shipments are untouched. |

After a rehearsal, run `uv run python -m app.demo.stage` again for a clean set.
