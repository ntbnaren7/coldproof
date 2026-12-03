"""In-memory stand-in for stripe.StripeClient (the calls the money path makes).

Honours idempotency keys like Stripe: the same key returns the same object without a second
create, and reusing a key with DIFFERENT params raises (Stripe returns an error then too).
Every call is recorded so tests can count writes.
"""

import itertools
from types import SimpleNamespace
from typing import Any


class FakeStripeError(Exception):
    pass


class Obj(SimpleNamespace):
    def to_dict(self):
        return dict(self.__dict__)


class _Res:
    def __init__(self, fake: "FakeStripe", prefix: str):
        self.fake, self.prefix = fake, prefix

    def _new(self, params, options, **fields):
        return self.fake._create(self.prefix, params or {}, options or {}, **fields)


class Customers(_Res):
    def create(self, params=None, options=None):
        return self._new(params, options)


class Products(_Res):
    def create(self, params=None, options=None):
        return self._new(params, options)


class Quotes(_Res):
    def create(self, params=None, options=None):
        return self._new(params, options, status="draft", invoice=None)

    def retrieve(self, qid, params=None, options=None):
        return self.fake.objects[qid]

    def finalize_quote(self, qid, params=None, options=None):
        self.fake._log("quotes.finalize", qid, options)
        q = self.fake.objects[qid]
        if q.status != "draft":
            raise FakeStripeError("quote is not a draft")
        q.status = "open"
        return q

    def accept(self, qid, params=None, options=None):
        key = (options or {}).get("idempotency_key")
        if key and key in self.fake.idem:
            return self.fake.idem[key][1]
        self.fake._log("quotes.accept", qid, options)
        q = self.fake.objects[qid]
        if q.status != "open":
            raise FakeStripeError("quote is not open")
        q.status = "accepted"
        total = q.line_items[0]["price_data"]["unit_amount"]
        inv = self.fake._create("in", {"customer": q.customer, "metadata": {}}, {},
                                status="draft", auto_advance=False, total=total,
                                currency=q.line_items[0]["price_data"]["currency"])
        q.invoice = inv.id
        if key:
            self.fake.idem[key] = ({}, q)
        return q


class Invoices(_Res):
    def retrieve(self, iid, params=None, options=None):
        return self.fake.objects[iid]

    def update(self, iid, params=None, options=None):
        self.fake._log("invoices.update", iid, options)
        inv = self.fake.objects[iid]
        for k, v in (params or {}).items():
            setattr(inv, k, v)
        return inv


class InvoiceItems(_Res):
    def create(self, params=None, options=None):
        item = self._new(params, options)
        inv = self.fake.objects[params["invoice"]]
        if item.id not in getattr(inv, "item_ids", []):
            inv.item_ids = getattr(inv, "item_ids", []) + [item.id]
            inv.total += params["amount"]
        return item

    def list(self, params=None, options=None):
        ids = getattr(self.fake.objects[params["invoice"]], "item_ids", [])
        return Obj(data=[self.fake.objects[i] for i in ids])


class Sessions(_Res):
    def create(self, params=None, options=None):
        amount = params["line_items"][0]["price_data"]["unit_amount"]
        return self._new(params, options, status="open", payment_status="unpaid",
                         amount_total=amount, currency=params["line_items"][0]["price_data"]
                         ["currency"], payment_intent=None,
                         url="https://checkout.stripe.com/c/pay/fake")

    def retrieve(self, sid, params=None, options=None):
        return self.fake.objects[sid]


class Refunds(_Res):
    def create(self, params=None, options=None):
        return self._new(params, options, status="succeeded")


class FakeStripe:
    def __init__(self):
        self.objects: dict[str, Obj] = {}
        self.idem: dict[str, tuple[dict, Obj]] = {}
        self.calls: list[tuple[str, str, str | None]] = []
        self._n = itertools.count(1)
        self.v1 = Obj(customers=Customers(self, "cus"), products=Products(self, "prod"),
                      quotes=Quotes(self, "qt"), invoices=Invoices(self, "in"),
                      invoice_items=InvoiceItems(self, "ii"),
                      checkout=Obj(sessions=Sessions(self, "cs_test")),
                      refunds=Refunds(self, "re"))

    def _log(self, what, oid, options):
        self.calls.append((what, oid, (options or {}).get("idempotency_key")))

    def _create(self, prefix: str, params: dict, options: dict, **fields: Any) -> Obj:
        key = options.get("idempotency_key")
        if key and key in self.idem:
            prev_params, obj = self.idem[key]
            if prev_params != params:
                raise FakeStripeError(f"idempotency key {key} reused with different params")
            return obj
        oid = f"{prefix}_{next(self._n):04d}"
        md = dict(params.get("metadata") or {})
        obj = Obj(id=oid, **{k: v for k, v in params.items() if k != "metadata"},
                  metadata=md, **fields)
        self.objects[oid] = obj
        self.calls.append((f"{prefix}.create", oid, key))
        if key:
            self.idem[key] = (params, obj)
        return obj

    # --- test helpers ---------------------------------------------------------------------
    def pay_session(self, session_id: str, pi: str | None = None) -> None:
        cs = self.objects[session_id]
        cs.status, cs.payment_status = "complete", "paid"
        cs.payment_intent = pi or f"pi_{next(self._n):04d}"

    def creates(self, prefix: str) -> int:
        return sum(1 for c in self.calls if c[0] == f"{prefix}.create")
