"""The souk's money screen (/souk/money) — the accountant's desk for the
market (Ahmed's plan "close the money and the transport", 2026-12-16).

What was missing (prod 2026-12-16): 89 souk purchases received, 0 invoices;
19 payments to stalls, every one unallocated. The stall's account could only
be guessed. Here, in one place:

* To bill — what ARRIVED and is not invoiced yet. One tap makes the Purchase
  Invoice from the receipt(s): the received quantities at the price paid.
  A shortage is never invoiced, so it needs no Debit Note: what we paid for
  it stays on the stall's account (the books show the stall owing us).
  Unallocated payments to that stall are applied on submit, oldest first
  (ERPNext's "allocate advances automatically").
* Pay a stall — a Payment Entry from a cash / bank account, applied to the
  stall's open invoices, oldest first; the rest waits as an advance.
* Link — payments made AFTER the invoices (so not picked up as advances)
  matched to the open invoices, oldest first (ERPNext Payment Reconciliation).
* Coming later — pieces the stall promised to bring, with their age.
* Transport — what each delivery cost to bring (entered at receiving) and
  the trips' taxis: spread over the pieces by weight (Landed Cost Voucher),
  credited to the account the money left from.

Who: the accountant and the manager (souk._gate_accountant).
"""

import json

import frappe
from frappe.utils import cint, flt, getdate, nowdate

from logistics_portal.api import souk as S


def _payable():
    return frappe.get_cached_value("Company", S.COMPANY, "default_payable_account")


def _cash_accounts():
    rows = frappe.db.sql(
        """SELECT name, account_type FROM `tabAccount`
           WHERE company = %s AND is_group = 0 AND disabled = 0 AND account_type IN ('Cash', 'Bank')
           ORDER BY account_type DESC, name""", (S.COMPANY,), as_dict=True)
    return [{"name": r.name, "type": r.account_type} for r in rows]


def _stalls():
    return [r[0] for r in frappe.db.sql(
        "SELECT name FROM `tabSupplier` WHERE supplier_group = %s", (S.SUPPLIER_GROUP,))]


# --- to bill -------------------------------------------------------------------

def _to_bill():
    """Receipts of souk purchases with pieces not invoiced yet, by PO. Pieces
    that broke on OUR side (Defective Items) are billed too: we bought them,
    the loss is ours, not the stall's."""
    pay_cols = "".join(f", po.{c}" if S._has_col("Purchase Order", c) else f", NULL AS {c}"
                       for c in ("custom_souk_pay", "custom_souk_pay_ref", "custom_souk_pay_due"))
    rows = frappe.db.sql(
        f"""SELECT po.name AS po, po.supplier, po.transaction_date, po.custom_souk_owed AS owed,
                   po.custom_souk_product AS product, po.custom_souk_receipt_image AS receipt,
                   pr.name AS pr, pr.posting_date,
                   SUM(GREATEST(pri.qty - IFNULL(b.billed, 0), 0) * pri.rate) AS amount,
                   SUM(GREATEST(pri.qty - IFNULL(b.billed, 0), 0)) AS pieces {pay_cols}
            FROM `tabPurchase Receipt Item` pri
            JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
            JOIN `tabPurchase Order` po ON po.name = pri.purchase_order
            LEFT JOIN (SELECT pr_detail, SUM(qty) AS billed FROM `tabPurchase Invoice Item`
                       WHERE docstatus = 1 AND IFNULL(pr_detail, '') != '' GROUP BY pr_detail) b
                   ON b.pr_detail = pri.name
            WHERE pr.docstatus = 1 AND pr.is_return = 0 AND po.docstatus = 1 AND {S._souk_po_sql()}
              -- an old invoice made from the PO already bills these pieces
              AND po.per_billed < po.per_received - 0.01
            GROUP BY po.name, pr.name
            HAVING pieces > 0
            ORDER BY pr.posting_date, po.name""", as_dict=True)
    titles = {}
    prods = [r.product for r in rows if r.product]
    if prods:
        titles = dict(frappe.db.sql(f"SELECT name, title FROM `tab{S.DT_PRODUCT}` WHERE name IN %s",
                                    (tuple(set(prods)),)))
    today = getdate(nowdate())
    by_po = {}
    for r in rows:
        o = by_po.setdefault(r.po, {
            "po": r.po, "stall": r.supplier, "date": str(r.transaction_date), "prs": [], "amount": 0.0,
            "pieces": 0, "owed": flt(r.owed), "method": r.custom_souk_pay or "", "ref": r.custom_souk_pay_ref or "",
            "due": str(r.custom_souk_pay_due or "") or None, "receipt": r.receipt or "",
            "title": titles.get(r.product) or "", "age": 0})
        o["prs"].append(r.pr)
        o["amount"] += flt(r.amount)
        o["pieces"] += cint(r.pieces)
        o["age"] = max(o["age"], (today - getdate(r.posting_date)).days)
    out = list(by_po.values())
    for o in out:
        o["amount"] = round(o["amount"], 2)
    out.sort(key=lambda o: (-o["age"], o["po"]))
    return out


def _bill_receipt(pr, h):
    from erpnext.stock.doctype.purchase_receipt.purchase_receipt import make_purchase_invoice
    pi = make_purchase_invoice(pr)
    pi.posting_date = nowdate()
    pi.set_posting_time = 1
    pi.bill_date = frappe.db.get_value("Purchase Receipt", pr, "posting_date")
    # The stall's own paper number when the buyer typed one (cheque / BL).
    if h.get("custom_souk_pay_ref"):
        pi.bill_no = str(h.custom_souk_pay_ref)[:140]
    pi.allocate_advances_automatically = 1
    pi.remarks = f"Souk: {h.name} / {pr} — billed from the portal by {frappe.session.user}"
    pi.flags.ignore_permissions = True
    pi.insert(ignore_permissions=True)
    pi.submit()
    return pi


@frappe.whitelist(methods=["POST"])
def bill(pos):
    """Invoice what arrived on these purchases (one invoice per receipt)."""
    S._gate_accountant()
    names = json.loads(pos) if isinstance(pos, str) else (pos or [])
    if not names or len(names) > 60:
        frappe.throw("Choose 1 to 60 purchases.")
    queue = {o["po"]: o for o in _to_bill()}
    made, errors = [], []
    for po in names:
        o = queue.get(po)
        if not o:
            errors.append({"po": po, "error": "Nothing left to invoice."})
            continue
        h = frappe.get_doc("Purchase Order", po)
        for pr in o["prs"]:
            try:
                pi = _bill_receipt(pr, h)
                frappe.db.commit()
                made.append({"po": po, "pr": pr, "pi": pi.name, "amount": flt(pi.grand_total),
                             "advance": round(flt(pi.total_advance), 2)})
            except Exception as e:
                frappe.db.rollback()
                frappe.log_error(frappe.get_traceback()[:4000], f"souk_money.bill {po}/{pr}")
                errors.append({"po": po, "pr": pr, "error": str(e)[:300]})
    return {"made": made, "errors": errors}


# --- payments --------------------------------------------------------------------

def _open_invoices(stall):
    return frappe.db.sql(
        """SELECT name, posting_date, grand_total, outstanding_amount FROM `tabPurchase Invoice`
           WHERE supplier = %s AND company = %s AND docstatus = 1 AND is_return = 0
             AND outstanding_amount > 0.005
           ORDER BY posting_date, name""", (stall, S.COMPANY), as_dict=True)


def _unallocated(stalls):
    if not stalls:
        return {}
    return {r[0]: flt(r[1]) for r in frappe.db.sql(
        """SELECT party, SUM(unallocated_amount) FROM `tabPayment Entry`
           WHERE docstatus = 1 AND party_type = 'Supplier' AND payment_type = 'Pay'
             AND party IN %s AND unallocated_amount > 0.005 AND company = %s GROUP BY party""",
        (tuple(stalls), S.COMPANY))}


@frappe.whitelist(methods=["POST"])
def pay(payload):
    """{stall, amount, account, ref, date, note} → a submitted Payment Entry,
    applied to the stall's open invoices, oldest first."""
    S._gate_accountant()
    p = frappe.parse_json(payload) if isinstance(payload, str) else (payload or {})
    stall = p.get("stall") or ""
    if not frappe.db.exists("Supplier", {"name": stall, "supplier_group": S.SUPPLIER_GROUP}):
        frappe.throw("Unknown stall.")
    amount = round(flt(p.get("amount")), 2)
    if amount <= 0 or amount > 5_000_000:
        frappe.throw("The amount paid, in MAD.")
    account = p.get("account") or ""
    if account not in {a["name"] for a in _cash_accounts()}:
        frappe.throw("Choose the cash or bank account the money left from.")
    date = str(p.get("date") or nowdate())
    if getdate(date) > getdate(nowdate()):
        frappe.throw("A payment cannot be in the future.")
    ref = (p.get("ref") or "").strip()[:140] or f"Souk {stall}"
    from erpnext.accounts.party import get_party_account
    pe = frappe.new_doc("Payment Entry")
    pe.update({
        "payment_type": "Pay", "company": S.COMPANY, "posting_date": date,
        "party_type": "Supplier", "party": stall,
        "paid_from": account, "paid_to": get_party_account("Supplier", stall, S.COMPANY) or _payable(),
        "paid_amount": amount, "received_amount": amount,
        "source_exchange_rate": 1, "target_exchange_rate": 1,
        "reference_no": ref, "reference_date": date,
        "remarks": f"Souk payment to {stall} — {ref}" + (f" — {p['note'].strip()[:200]}" if (p.get("note") or "").strip() else "")
                   + f" (portal, {frappe.session.user})",
    })
    left = amount
    for inv in _open_invoices(stall):
        if left <= 0.005:
            break
        take = round(min(left, flt(inv.outstanding_amount)), 2)
        pe.append("references", {"reference_doctype": "Purchase Invoice", "reference_name": inv.name,
                                 "allocated_amount": take})
        left = round(left - take, 2)
    pe.setup_party_account_field()
    pe.set_missing_values()
    pe.flags.ignore_permissions = True
    pe.insert(ignore_permissions=True)
    pe.submit()
    frappe.db.commit()
    return {"pe": pe.name, "applied": round(amount - left, 2), "advance": left,
            "invoices": [r.reference_name for r in pe.references]}


@frappe.whitelist(methods=["POST"])
def link(stall):
    """Match the stall's unallocated payments to its open invoices, oldest
    first — what the accountant would do in Payment Reconciliation."""
    S._gate_accountant()
    if not frappe.db.exists("Supplier", {"name": stall, "supplier_group": S.SUPPLIER_GROUP}):
        frappe.throw("Unknown stall.")
    from erpnext.accounts.party import get_party_account
    rec = frappe.get_doc({"doctype": "Payment Reconciliation", "company": S.COMPANY,
                          "party_type": "Supplier", "party": stall,
                          "receivable_payable_account": get_party_account("Supplier", stall, S.COMPANY) or _payable()})
    rec.get_unreconciled_entries()
    invoices = sorted([x.as_dict() for x in rec.invoices], key=lambda x: (str(x.get("invoice_date")), x.get("invoice_number")))
    payments = sorted([x.as_dict() for x in rec.payments], key=lambda x: (str(x.get("posting_date")), x.get("reference_name")))
    if not invoices or not payments:
        return {"linked": 0, "amount": 0}
    rec.allocate_entries({"invoices": invoices, "payments": payments})
    n, amt = len(rec.allocation), round(sum(flt(a.allocated_amount) for a in rec.allocation), 2)
    if not n:
        return {"linked": 0, "amount": 0}
    rec.reconcile()
    frappe.db.commit()
    return {"linked": n, "amount": amt}


# --- coming later & transport --------------------------------------------------

def _souk_outcomes():
    return frappe.db.sql(
        f"""SELECT po.name, po.supplier, po.custom_souk_outcome AS outcome, po.status
            FROM `tabPurchase Order` po
            WHERE po.docstatus = 1 AND {S._souk_po_sql()} AND po.status != 'Cancelled'
              AND po.custom_souk_outcome LIKE %s""", ("%\"parts\"%",), as_dict=True)


def _later_and_freight():
    today = getdate(nowdate())
    late_days = cint(S.settings().get("laterDays") or 3)
    later, freight = [], []
    for r in _souk_outcomes():
        parts = S._parts_done(r.outcome)
        lines = None
        for key, d in parts.items():
            if S._later_open(d):
                if lines is None:
                    lines = {l.item_code: l for l in S._po_lines_for(r.name)}
                lat = {k: cint(v) for k, v in d["later"].items() if cint(v) > 0}
                since = d.get("laterSince") or ""
                age = (today - getdate(since)).days if since else 0
                later.append({"po": r.name, "part": key, "stall": r.supplier, "pieces": sum(lat.values()),
                              "value": round(sum(q * flt(lines[k].rate) for k, q in lat.items() if k in lines), 2),
                              "since": since, "age": age, "late": age >= late_days,
                              "lines": [{"sku": (lines[k].sku if k in lines else k) or k, "n": q} for k, q in lat.items()]})
            for i, f in enumerate(d.get("freight") or []):
                if not f.get("lcv"):
                    freight.append({"po": r.name, "part": key, "i": i, "stall": r.supplier,
                                    "amount": flt(f.get("amount")), "by": f.get("by") or "",
                                    "pr": f.get("pr") or "", "at": f.get("at") or ""})
    wa = {}
    for x in later:
        if x["stall"] not in wa:
            wa[x["stall"]] = S._stall_wa(x["stall"])
        x["wa"] = wa[x["stall"]]
    later.sort(key=lambda x: -x["age"])
    return later, freight


def _trips_to_spread():
    if not S._has_col(S.DT_TRIP, "transport_cost"):
        return []
    return [{"trip": r.name, "amount": flt(r.transport_cost), "date": str(r.creation)[:10], "status": r.status}
            for r in frappe.db.sql(
                f"""SELECT name, transport_cost, creation, status FROM `tab{S.DT_TRIP}`
                    WHERE IFNULL(transport_cost, 0) > 0 AND IFNULL(transport_lcv, '') = ''
                    ORDER BY creation DESC LIMIT 50""", as_dict=True)]


@frappe.whitelist(methods=["POST"])
def spread_freight(po, part, i, account):
    """Put one delivery's transport into its pieces' cost, by weight."""
    S._gate_accountant()
    if account not in {a["name"] for a in _cash_accounts()} and account != S.settings().get("custodyAccount"):
        frappe.throw("Choose the account the transport was paid from.")
    if not frappe.db.sql("SELECT name FROM `tabPurchase Order` WHERE name = %s FOR UPDATE", (po,)):
        frappe.throw("Purchase not found.")
    raw = frappe.db.get_value("Purchase Order", po, "custom_souk_outcome")
    out = S._loads(raw) or {}
    d = (out.get("parts") or {}).get(part)
    fl = (d or {}).get("freight") or []
    i = cint(i)
    if not d or i >= len(fl) or fl[i].get("lcv"):
        frappe.throw("That transport is gone or already spread.")
    f = fl[i]
    prs = [f["pr"]] if f.get("pr") else list(d.get("receipts") or [])
    prs = [x for x in prs if frappe.db.get_value("Purchase Receipt", x, "docstatus") == 1]
    if not prs:
        frappe.throw("No receipt to carry this transport (nothing of ours arrived).")
    lcv, by_weight = S._spread_lcv(prs, flt(f["amount"]), account, f"Souk transport — {po}")
    f["lcv"] = lcv.name
    frappe.db.set_value("Purchase Order", po, "custom_souk_outcome", json.dumps(out, ensure_ascii=False),
                        update_modified=False)
    frappe.db.commit()
    return {"lcv": lcv.name, "byWeight": by_weight}


# --- the screen ------------------------------------------------------------------

@frappe.whitelist()
def money_boot():
    S._gate_accountant()
    stalls = _stalls()
    from logistics_portal.api.souk_stalls import _books
    books = _books(stalls)
    unalloc = _unallocated(stalls)
    open_inv = {}
    if stalls:
        for sup, n, amt in frappe.db.sql(
                """SELECT supplier, COUNT(*), SUM(outstanding_amount) FROM `tabPurchase Invoice`
                   WHERE supplier IN %s AND company = %s AND docstatus = 1 AND is_return = 0
                     AND outstanding_amount > 0.005 GROUP BY supplier""", (tuple(stalls), S.COMPANY)):
            open_inv[sup] = {"n": cint(n), "amount": round(flt(amt), 2)}
    to_bill = _to_bill()
    later, freight = _later_and_freight()
    not_billed = {}
    for o in to_bill:
        not_billed[o["stall"]] = round(not_billed.get(o["stall"], 0) + o["amount"], 2)
    rows = []
    for n in stalls:
        b = round(books.get(n, 0.0), 2)
        nb = not_billed.get(n, 0.0)
        oi = open_inv.get(n) or {"n": 0, "amount": 0.0}
        ua = round(unalloc.get(n, 0.0), 2)
        if not (b or nb or oi["n"] or ua):
            continue
        rows.append({"stall": n, "books": b, "notBilled": nb,
                     # What we owe once everything that arrived is invoiced
                     # (negative = the stall holds our money).
                     "balance": round(b + nb, 2),
                     "openInvoices": oi["n"], "openAmount": oi["amount"], "unallocated": ua,
                     "canLink": bool(oi["n"] and ua)})
    rows.sort(key=lambda r: -abs(r["balance"]))
    recent = [{"pe": r.name, "stall": r.party, "date": str(r.posting_date), "amount": flt(r.paid_amount),
               "ref": r.reference_no or "", "unallocated": flt(r.unallocated_amount), "account": r.paid_from}
              for r in frappe.db.sql(
                  """SELECT name, party, posting_date, paid_amount, reference_no, unallocated_amount, paid_from
                     FROM `tabPayment Entry` WHERE docstatus = 1 AND party_type = 'Supplier'
                       AND party IN %s ORDER BY posting_date DESC, creation DESC LIMIT 30""",
                  (tuple(stalls) or ("-",),), as_dict=True)]
    s = S.settings()
    return {
        "toBill": to_bill, "later": later, "freight": freight, "trips": _trips_to_spread(),
        "stalls": rows, "recent": recent, "accounts": _cash_accounts(),
        "custodyAccount": s.get("custodyAccount") or "", "laterDays": cint(s.get("laterDays") or 3),
        "totals": {
            "toBill": round(sum(o["amount"] for o in to_bill), 2), "toBillN": len(to_bill),
            "unallocated": round(sum(unalloc.values()), 2),
            "openInvoices": round(sum(v["amount"] for v in open_inv.values()), 2),
            "later": round(sum(x["value"] for x in later), 2), "laterN": len(later),
            "laterLate": sum(1 for x in later if x["late"]),
            "freight": round(sum(f["amount"] for f in freight) + sum(t["amount"] for t in _trips_to_spread()), 2),
        },
    }
