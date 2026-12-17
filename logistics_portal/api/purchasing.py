"""PO-first receiving — Goods In.

The audit that led here: a hand-typed valuation rate on a loose Material Receipt
put 676M MAD into Aisles E. Rates must come from Purchase Orders, never keyboards.

Model (replaced the old supplier-first FIFO): a receiving session is against ONE
Purchase Order. A container arrives against a known PO, so pinning the PO makes
one Purchase Receipt map cleanly to one PO — correct rates, one currency, and a
clean landed-cost base (freight distributes over exactly that shipment). The PO
is opened either by scanning/typing its number, or by scanning the first piece:
84% of stocked items sit on exactly one open PO, so that piece auto-pins its PO;
the rest offer a short chooser.

Over-receipt (a piece not on the PO, or beyond its pending) still rides the same
receipt as an unlinked row — manager only.
"""

import json

import frappe

from logistics_portal.api.stock_moves import RECEIVING_WH, _movable_condition

COMPANY = "Justyol Morocco"
_OPEN_PO = ("po.docstatus = 1 AND po.company = %(company)s "
            "AND po.status NOT IN ('Closed', 'Completed', 'Cancelled')")


# --- Cross-dock POs belong to their own lane ---------------------------------
# A Cross-dock supplier's PO is per-order, and its goods must land in
# Cross-dock - JM: a pickable staging bin the order's own reservation protects
# (crossdock_in). Received through Goods In instead, they went to the default
# target Receiving Zone - JM, which ee's pick controller vetoes — so the order
# starved with its goods already on site. Measured 2026-09-30: 2,352 receipts /
# 2,946u of cross-dock stock sat in Receiving, and one is_rejected_warehouse
# tick on 2026-09-29 took 714 items / 6,116u dark at once. One person was
# posting through both doors, so closing this one is a gate, not training.
#
# The test is the Cross-dock lane's OWN condition, imported rather than copied,
# so the two can never drift apart. It deliberately blocks only what that lane
# can actually receive: a cross-dock PO whose order already shipped or closed
# is invisible to it, and blocking that one would leave it receivable nowhere.


def _crossdock_ready():
    return (frappe.db.has_column("Supplier", "custom_fulfillment_model")
            and frappe.db.has_column("Purchase Order", "custom_sales_order"))


def _not_lane_owned():
    """SQL tail for the PO lists: hide every PO the Cross-dock in lane shows.
    Correlated on the OUTER `po`/`poi` aliases; `s` and `so` are subquery-local,
    and the fragment needs the %(company)s arg every caller already passes."""
    if not _crossdock_ready():
        return ""
    from logistics_portal.api.crossdock_in import _EXPECTED
    return f"""
              AND NOT EXISTS (
                  SELECT 1 FROM `tabSupplier` s
                  JOIN `tabSales Order` so ON so.name = po.custom_sales_order
                  WHERE s.name = po.supplier AND {_EXPECTED})"""


def _lane_owns(po):
    """Is this exact PO one the Cross-dock in lane is waiting at the door for?"""
    if not _crossdock_ready():
        return False
    so = frappe.db.get_value("Purchase Order", po, "custom_sales_order") or ""
    if not so:
        return False
    from logistics_portal.api.crossdock_in import _expected_lines
    return any(l.po == po for l in _expected_lines(so=so))


# --- Souk purchases have their own lane too -----------------------------------
# A souk PO is a NEW product bought in the market (api/souk.py). Its receiving
# is more than a receipt: one sample goes to the studio, a piece is weighed,
# the shelf must be a sellable bin on Shopify, and the product card moves on
# to the photos. Received here instead it lands in Receiving Zone (not on
# Shopify), unweighed, and the card waits at "Bought" for ever — the same
# second-door bug the cross-dock lane had. Same people, one door: Goods In
# hides these POs and sends the scan to Souk receiving (Ahmed, 2026-11-19).

def _souk_ready():
    return frappe.db.has_column("Purchase Order", "custom_souk_trip")


def _not_souk():
    """SQL tail for the PO lists: hide the souk lane's POs (outer alias po)."""
    if not _souk_ready():
        return ""
    from logistics_portal.api.souk import _souk_po_sql
    return f" AND NOT {_souk_po_sql('po')}"


def _souk_owns(po):
    if not _souk_ready():
        return False
    from logistics_portal.api.souk import _is_souk_po
    fields = ["custom_souk_trip"] + (["custom_souk_buyer"] if frappe.db.has_column(
        "Purchase Order", "custom_souk_buyer") else [])
    h = frappe.db.get_value("Purchase Order", po, fields, as_dict=True)
    return bool(h and _is_souk_po(h))


def souk_pos_waiting():
    """The souk lane's strip on Goods In: what came from the market and waits."""
    if not _souk_ready():
        return []
    try:
        from logistics_portal.api.souk import receive_queue
        return receive_queue().get("rows", [])
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000], "purchasing.souk_pos_waiting")
        return []


# --- A cross-dock order that has already left ------------------------------
# The Cross-dock in lane receives goods for orders still waiting. Most of this
# lane's history runs the other way: the order shipped and its PO was never
# received — 922 such POs open on 2026-10-01.
#
# Receiving one is NOT paperwork. This site does not allow negative stock, so
# the parcel that went out took a piece that was already on the books — very
# often another order's piece: one Awani board shipped with #262269 was the
# one received for #261946, and #262269's own piece then went out with
# #262762. Post #262762's PO with nothing in hand and a piece appears in a bin
# pickers are sent to. The first version of this guard said the receipt "nets
# to zero" and steered it to the bin the Delivery Note shipped from; that was
# wrong, and it is gone.
#
# So the only honest receipt is a piece physically at the counter. It is
# allowed — and needed: it is usually owed to a waiting order whose own piece
# left with someone else (#261946 above, PO "received", nothing to pick). The
# person posting must confirm the piece is in front of them, and the screen
# names the orders it is owed to. Without a piece, the supplier delivered
# fewer pieces than orders and the PO is purchasing's to close.


def _paperwork(po):
    """None for an ordinary PO; {so, status} for a Cross-dock PO whose order
    has already left the floor."""
    if not _crossdock_ready():
        return None
    r = frappe.db.sql(
        """SELECT po.custom_sales_order AS so, s.custom_fulfillment_model AS model,
                  IFNULL(so.custom_logistics_status, '') AS status
           FROM `tabPurchase Order` po
           JOIN `tabSupplier` s ON s.name = po.supplier
           LEFT JOIN `tabSales Order` so ON so.name = po.custom_sales_order
           WHERE po.name = %s""", (po,), as_dict=True)
    if not r:
        return None
    r = r[0]
    # Still waiting = the Cross-dock in lane's business.
    if not r.so or r.model != "Cross-dock" or r.status in ("", "Pending"):
        return None
    return {"so": r.so, "status": r.status}


def _waiting_for(item_codes):
    """Waiting-order lines for the items nothing on the floor can currently
    cover, oldest order first: [{code, so, soi, pending}]. `soi` is set for a
    plain Sales Order line (reservable) and None for a bundle component —
    ERPNext reserves Sales Order lines, not Packed Items."""
    codes = [c for c in set(item_codes or []) if c]
    if not codes:
        return []
    from logistics_portal.api.picking import availability
    free = (availability(codes) or [{}])[0] or {}
    starving = tuple(c for c in codes if float(free.get(c) or 0) <= 0)
    if not starving:
        return []
    # Two indexed lookups (plain lines, then bundle components) instead of one
    # COALESCE over a join: same rows, 1 ms against 305 ms on prod.
    waiting = """so.docstatus = 1 AND so.custom_sales_status = 'Confirmed'
                 AND IFNULL(so.custom_logistics_status, '') IN ('', 'Pending')
                 AND so.status NOT IN ('Closed', 'Completed', 'Cancelled')"""
    return frappe.db.sql(
        f"""SELECT code, so, soi, pending FROM (
              SELECT soi.item_code AS code, so.name AS so, soi.name AS soi,
                     soi.stock_qty - IFNULL(soi.delivered_qty, 0) * IFNULL(soi.conversion_factor, 1)
                       AS pending, so.creation
              FROM `tabSales Order Item` soi JOIN `tabSales Order` so ON so.name = soi.parent
              WHERE soi.item_code IN %(c)s AND soi.qty > IFNULL(soi.delivered_qty, 0)
                AND {waiting}
              UNION ALL
              SELECT pk.item_code, so.name, NULL,
                     pk.qty * (soi.qty - IFNULL(soi.delivered_qty, 0)) / soi.qty, so.creation
              FROM `tabPacked Item` pk JOIN `tabSales Order` so ON so.name = pk.parent
              JOIN `tabSales Order Item` soi ON soi.name = pk.parent_detail_docname
              WHERE pk.item_code IN %(c)s AND pk.parenttype = 'Sales Order'
                AND soi.qty > IFNULL(soi.delivered_qty, 0) AND {waiting}
            ) t ORDER BY creation""", {"c": starving}, as_dict=True)


# A Cross-dock piece whose order was cancelled is received — it is in the
# building, so it belongs on the books — but into Cross-dock Return - JM, not
# Receiving: Receiving is pickable, and #262830's Digitronics piece sat there
# as free stock after the customer cancelled (09-29). That bin is off picking
# and holds nothing else, so it is purchasing's list of pieces to return
# (crossdock_in.CROSSDOCK_RETURN_WH, created on first use).
from logistics_portal.api.crossdock_in import CROSSDOCK_RETURN_WH as RETURN_WH


def _cancelled(po):
    """The order's name when this is a Cross-dock PO for a cancelled order."""
    if not _crossdock_ready():
        return None
    r = frappe.db.sql(
        """SELECT so.name FROM `tabPurchase Order` po
           JOIN `tabSupplier` s ON s.name = po.supplier
           JOIN `tabSales Order` so ON so.name = po.custom_sales_order
           WHERE po.name = %s AND s.custom_fulfillment_model = 'Cross-dock'
             AND (so.custom_sales_status = 'Cancelled' OR so.docstatus = 2
                  OR so.status IN ('Closed', 'Cancelled'))""", (po,))
    return r[0][0] if r else None


def _owed_to(item_codes, waiting=None):
    """{item_code: [waiting orders, oldest first]} for items nothing on the
    floor can currently cover — the orders a late piece should serve."""
    out = {}
    for r in (_waiting_for(item_codes) if waiting is None else waiting):
        lst = out.setdefault(r.code, [])
        if r.so not in lst:
            lst.append(r.so)
    return {k: v[:5] for k, v in out.items()}


# --- Where a piece lands ----------------------------------------------------
# The screen's target is a default for OUR stock. Two kinds of piece have a
# home of their own, and the server decides it — a typed target cannot.
#
# Consignment: the supplier's goods, kept on the supplier's own section
# (`CN - <supplier> - JM`, api/consignment.py). Goods In knew nothing of it, so
# from 2026-08-01 to 2026-10-01 1,271u were received into Receiving Zone and
# 989u straight onto our own shelves (D3C, D2C, C4C, H12B) — mixed with our
# stock, where no one can say whose piece sold at settlement. Owner = the
# ITEM's default_supplier, the same rule Move Stock enforces (it matched the
# PO's supplier on every one of those rows), so the two screens cannot
# disagree about where a piece belongs.
#
# A late cross-dock piece that a waiting order is owed: received into
# Cross-dock - JM and reserved for the oldest waiting order, exactly as the
# Cross-dock in lane does. In Receiving it was free stock, and the next order
# to come along took it — which is how #261946 lost its board the first time.


def _routes(item_codes, waiting=None):
    """{item_code: warehouse} for every item with a fixed home."""
    from logistics_portal.api.consignment import sections_for
    out = dict(sections_for(item_codes))
    if waiting:
        from logistics_portal.api.crossdock_in import CROSSDOCK_WH
        if frappe.db.exists("Warehouse", CROSSDOCK_WH):
            for r in waiting:
                if r.soi and r.code not in out:
                    out[r.code] = CROSSDOCK_WH
    return out


def _reserve_late(pr, waiting):
    """Hold a late piece received into Cross-dock - JM for the orders it is
    owed to, oldest first. A bundle component on the way consumes its unit
    unreserved (Packed Items cannot be reserved) rather than letting a younger
    order jump the queue. Returns the orders reserved for."""
    from logistics_portal.api.crossdock_in import CROSSDOCK_WH, _reserve
    left, first_row = {}, {}
    for it in pr.items:
        if it.warehouse == CROSSDOCK_WH:
            left[it.item_code] = left.get(it.item_code, 0) + float(it.stock_qty or it.qty or 0)
            first_row.setdefault(it.item_code, it.name)
    rows, orders = [], []
    for r in waiting:
        n = min(left.get(r.code, 0), float(r.pending or 0))
        if n <= 0:
            continue
        left[r.code] -= n
        if r.soi:
            rows.append({"sales_order_item": r.soi, "qty": n, "pr_item": first_row[r.code]})
            orders.append(r.so)
    if rows:
        _reserve(pr, rows)
    return orders


def _gate():
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("manager", "dispatcher", "returns", "packer"):
        frappe.throw("Not authorized to receive stock.", frappe.PermissionError)


def _is_manager():
    from logistics_portal.api.auth import resolve_role
    return resolve_role(frappe.session.user) == "manager"


def _po_card(r):
    return {"po": r.name, "supplier": r.supplier or "", "currency": r.currency or "MAD",
            "pending": int(r.pending or 0), "lines": int(r.nlines or 0),
            "date": str(r.transaction_date or "")}


@frappe.whitelist()
def receive_boot():
    """Open POs to receive against (biggest pending first) + target zones + recent
    receipts. The PO list is a suggestion strip; a session usually opens by
    scanning the PO or the first piece."""
    _gate()
    pos = frappe.db.sql(
        f"""SELECT po.name, po.supplier, po.currency, po.transaction_date,
                   ROUND(SUM(poi.qty - poi.received_qty)) AS pending,
                   COUNT(*) AS nlines
            FROM `tabPurchase Order` po
            JOIN `tabPurchase Order Item` poi ON poi.parent = po.name
            WHERE {_OPEN_PO} AND poi.qty > poi.received_qty{_not_lane_owned()}{_not_souk()}
            GROUP BY po.name
            ORDER BY pending DESC LIMIT 24""",
        {"company": COMPANY}, as_dict=True)
    cond, args = _movable_condition("name")
    # A supplier's consignment section is never a target to type: its goods
    # are routed there by themselves (see consignment.sections_for), and
    # anything else is refused there.
    from logistics_portal.api.consignment import is_consignment_warehouse
    warehouses = [w[0] for w in frappe.db.sql(
        f"""SELECT name FROM `tabWarehouse`
            WHERE is_group = 0 AND disabled = 0 AND {cond} ORDER BY name""",
        tuple(args)) if not is_consignment_warehouse(w[0])]
    return {
        "openPos": [_po_card(r) for r in pos],
        "warehouses": warehouses,
        "defaultTarget": RECEIVING_WH,
        "isManager": _is_manager(),
        "recent": _recent_prs(10),
        "soukPos": souk_pos_waiting(),
    }


@frappe.whitelist()
def find_po(q=""):
    """Search open POs by number, supplier, or the order they were bought for.

    A per-order PO made by purchasing from the Desk is named PUR-ORD-…, not
    after its order: SAL-ORD-2026-07613's pieces sit on PUR-ORD-2026-00435
    (2026-12-17), and the floor, typing the order number they were given,
    found nothing to receive against."""
    _gate()
    q = (q or "").strip()
    if len(q) < 2:
        return {"rows": []}
    like = f"%{q}%"
    rows = frappe.db.sql(
        f"""SELECT po.name, po.supplier, po.currency, po.transaction_date,
                   ROUND(SUM(poi.qty - poi.received_qty)) AS pending, COUNT(*) AS nlines
            FROM `tabPurchase Order` po
            JOIN `tabPurchase Order Item` poi ON poi.parent = po.name
            WHERE {_OPEN_PO} AND poi.qty > poi.received_qty
              AND (po.name LIKE %(q)s OR po.supplier LIKE %(q)s
                   OR IFNULL(po.custom_sales_order, '') LIKE %(q)s){_not_lane_owned()}{_not_souk()}
            GROUP BY po.name ORDER BY pending DESC LIMIT 20""",
        {"company": COMPANY, "q": like}, as_dict=True)
    return {"rows": [_po_card(r) for r in rows]}


def _po_lines(po):
    """One PO's still-open lines, with the item card fields the screen shows."""
    return frappe.db.sql(
        """SELECT poi.name AS po_item, poi.item_code, i.custom_sku AS sku,
                  i.item_name, i.image, poi.qty AS ordered, poi.received_qty AS received,
                  (poi.qty - poi.received_qty) AS pending, poi.rate, poi.uom,
                  COALESCE(poi.conversion_factor, 1) AS cf
           FROM `tabPurchase Order Item` poi
           JOIN `tabItem` i ON i.name = poi.item_code
           WHERE poi.parent = %s AND poi.qty > poi.received_qty
           ORDER BY poi.idx""", po, as_dict=True)


def _po_head(po):
    return frappe.db.get_value(
        "Purchase Order", po,
        ["name", "supplier", "currency", "conversion_rate", "docstatus", "status", "company"],
        as_dict=True)


@frappe.whitelist()
def open_po(po):
    """Load a receiving session for one PO — its open lines + header."""
    _gate()
    po = (po or "").strip()
    h = _po_head(po)
    if not h or h.docstatus != 1 or h.company != COMPANY \
            or h.status in ("Closed", "Completed", "Cancelled"):
        return {"ok": False, "reason": "not_open", "po": po}
    if _lane_owns(po):
        return {"ok": False, "reason": "crossdock", "po": po,
                "so": frappe.db.get_value("Purchase Order", po, "custom_sales_order") or ""}
    if _souk_owns(po):
        return {"ok": False, "reason": "souk", "po": po}
    dead = _cancelled(po)
    pw = None if dead else _paperwork(po)
    lines = _po_lines(po)
    codes = [l.item_code for l in lines]
    waiting = _waiting_for(codes) if pw else None
    return {
        # Present => the order was cancelled: every piece goes to Return Zone
        # to go back to the supplier, and only with the piece in hand.
        "cancelled": ({"so": dead, "bin": RETURN_WH} if dead else None),
        # Present => the order already left: post only with the piece in hand.
        "paperwork": ({"so": pw["so"], "status": pw["status"],
                       "owedTo": _owed_to(codes, waiting)} if pw else None),
        # Items whose bin the server fixes, whatever the target says.
        "routes": ({c: RETURN_WH for c in codes} if dead else _routes(codes, waiting)),
        "ok": True, "po": po, "supplier": h.supplier or "",
        "currency": h.currency or "MAD",
        "pending": int(round(sum(float(l.pending) for l in lines))),
        "ordered": int(round(sum(float(l.ordered) for l in lines))),
        "lines": [{
            "itemCode": l.item_code, "sku": (l.sku or "").strip(),
            "name": l.item_name or l.item_code, "image": l.image or "",
            "ordered": int(l.ordered or 0), "received": int(l.received or 0),
            "pending": int(l.pending or 0),
        } for l in lines],
    }


@frappe.whitelist()
def resolve_piece(code):
    """Scan a piece with no PO chosen yet: which open PO(s) is it on? Exactly one
    (the 84% case) lets the screen auto-open that PO; several offer a chooser."""
    _gate()
    from logistics_portal.api.picking import resolve_scan
    r = resolve_scan(code)
    item_code = r.get("itemCode")
    if not item_code:
        return {"ok": False, "reason": "unknown_item", "code": (code or "").strip()}
    pos = frappe.db.sql(
        f"""SELECT po.name, po.supplier, po.currency, po.transaction_date,
                   (poi.qty - poi.received_qty) AS pending, 1 AS nlines
            FROM `tabPurchase Order` po
            JOIN `tabPurchase Order Item` poi ON poi.parent = po.name
            WHERE {_OPEN_PO} AND poi.item_code = %(item)s AND poi.qty > poi.received_qty{_not_lane_owned()}{_not_souk()}
            ORDER BY po.transaction_date DESC, po.creation DESC""",
        {"company": COMPANY, "item": item_code}, as_dict=True)
    return {
        "ok": True, "itemCode": item_code, "sku": r.get("sku") or "",
        "name": r.get("name") or item_code,
        "image": frappe.db.get_value("Item", item_code, "image") or "",
        "pos": [_po_card(p) for p in pos],
    }


@frappe.whitelist()
def receive_scan(po, code):
    """Scan a piece inside an open PO session — is it on this PO, and how much is
    still pending on it."""
    _gate()
    from logistics_portal.api.picking import resolve_scan
    r = resolve_scan(code)
    item_code = r.get("itemCode")
    if not item_code:
        return {"ok": False, "reason": "unknown_item", "code": (code or "").strip()}
    pending = frappe.db.sql(
        """SELECT ROUND(SUM(poi.qty - poi.received_qty))
           FROM `tabPurchase Order Item` poi
           WHERE poi.parent = %s AND poi.item_code = %s AND poi.qty > poi.received_qty""",
        (po, item_code))
    pend = int(pending[0][0] or 0) if pending and pending[0][0] else 0
    return {"ok": True, "itemCode": item_code, "sku": r.get("sku") or "",
            "name": r.get("name") or item_code,
            "image": frappe.db.get_value("Item", item_code, "image") or "",
            "pending": pend, "onPo": pend > 0}


@frappe.whitelist()
def post_purchase_receipt(po, items=None, target=None, note=None, piece_in_hand=0):
    """One PO session -> one submitted Purchase Receipt. Scanned qty is allocated
    against that PO's open lines (rate/currency from the PO). Qty beyond the PO's
    pending, or a piece not on the PO, becomes an unlinked over-receipt row —
    manager only."""
    _gate()
    po = (po or "").strip()
    h = _po_head(po)
    if not h or h.docstatus != 1 or h.company != COMPANY \
            or h.status in ("Closed", "Completed", "Cancelled"):
        frappe.throw("That PO is not open.")
    if _souk_owns(po):
        frappe.throw(
            "This is a souk purchase — receive it on Souk receiving: a sample goes to the "
            "studio, a piece is weighed and the shelf must be on Shopify. Posted here it "
            "lands in Receiving Zone and the product never reaches the photos.")
    if _lane_owns(po):
        frappe.throw(
            "This is a Cross-dock order — receive it on the Cross-dock in screen. "
            "Posted here the goods land in Receiving Zone, which picking vetoes, "
            f"and order {frappe.db.get_value('Purchase Order', po, 'custom_sales_order')} "
            "would starve with its stock already in the building.")

    dead = _cancelled(po)
    if dead and not frappe.utils.cint(piece_in_hand):
        frappe.throw(f"Order {dead} was cancelled. Receive this only with the piece in front "
                     f"of you — it goes to {RETURN_WH} to be returned to the supplier.")
    if dead:
        from logistics_portal.api.crossdock_in import ensure_return_warehouse
        ensure_return_warehouse()

    if isinstance(items, str):
        items = json.loads(items)
    items = items or []
    if not items:
        frappe.throw("Scan at least one item.")
    if len(items) > 300:
        frappe.throw("Too many lines for one receipt — post and start a new one.")

    pw = None if dead else _paperwork(po)
    if pw and not frappe.utils.cint(piece_in_hand):
        frappe.throw(
            f"Order {pw['so']} has already left ({pw['status']}). Its parcel shipped with "
            "a piece that was already on the books, so receiving this PO creates stock. "
            "Post it only with the piece physically in front of you — if it isn't, the "
            "supplier delivered fewer pieces than orders, and purchasing should close "
            "this PO.")
    wanted = {}
    for it in items:
        code = (it.get("item_code") or "").strip()
        qty = int(it.get("qty") or 0)
        if not code or qty <= 0:
            continue
        wanted[code] = wanted.get(code, 0) + qty
    if not wanted:
        frappe.throw("Scan at least one item.")

    waiting = _waiting_for(list(wanted)) if pw else None
    routes = ({c: RETURN_WH for c in wanted} if dead
              else _routes(list(wanted), waiting))
    target = (target or "").strip() or RECEIVING_WH
    if any(c not in routes for c in wanted):
        cond, args = _movable_condition("name")
        if not frappe.db.sql(
                f"""SELECT 1 FROM `tabWarehouse` WHERE name = %s
                    AND is_group = 0 AND disabled = 0 AND {cond}""", tuple([target, *args])):
            frappe.throw(f"{target} is not a valid receiving bin.")
        # A supplier's section holds that supplier's goods and nothing else.
        from logistics_portal.api.consignment import is_consignment_warehouse
        if is_consignment_warehouse(target):
            frappe.throw(f"{target} holds one consignment supplier's goods only — "
                         "these items are not that supplier's consignment, receive them "
                         f"into {RECEIVING_WH} or one of our shelves.")

    # This PO's open lines, per item (a piece can span two lines of the same PO).
    by_item = {}
    for l in _po_lines(po):
        by_item.setdefault(l.item_code, []).append(l)

    rows, extras = [], []
    for code, qty in wanted.items():
        remaining = qty
        for l in by_item.get(code, []):
            if remaining <= 0:
                break
            take = min(remaining, int(l.pending))
            if take <= 0:
                continue
            row = {"item_code": code, "qty": take, "warehouse": routes.get(code, target),
                   "rate": float(l.rate or 0), "uom": l.uom,
                   "conversion_factor": float(l.cf or 1),
                   "purchase_order": po, "purchase_order_item": l.po_item}
            if not row["rate"]:
                row["allow_zero_valuation_rate"] = 1
            rows.append(row)
            remaining -= take
        if remaining > 0:
            extras.append({"item_code": code, "qty": remaining})

    if extras and not _is_manager():
        detail = ", ".join(f"{e['item_code']} ×{e['qty']}" for e in extras[:5])
        frappe.throw("These pieces are not on this PO (or beyond its pending) — "
                     f"only a manager can post an over-receipt: {detail}")
    is_mad = (h.currency or "MAD") == "MAD"
    for e in extras:
        rate = float(frappe.db.get_value("Item", e["item_code"], "valuation_rate") or 0) if is_mad else 0
        row = {"item_code": e["item_code"], "qty": e["qty"],
               "warehouse": routes.get(e["item_code"], target), "rate": rate}
        if not rate:
            row["allow_zero_valuation_rate"] = 1  # foreign-currency PO: value later
        rows.append(row)
    if not rows:
        frappe.throw("Nothing to receive.")

    note = (note or "").strip()
    bins = sorted({r["warehouse"] for r in rows})
    pr = frappe.get_doc({
        "doctype": "Purchase Receipt", "supplier": h.supplier, "company": COMPANY,
        "currency": h.currency or "MAD", "conversion_rate": float(h.conversion_rate or 1),
        # Only when every row agrees: a header warehouse must not suggest one
        # bin for a receipt that was split across several.
        "set_warehouse": bins[0] if len(bins) == 1 else None,
        "remarks": f"Portal goods-in by {frappe.session.user} — PO {po}"
                   + (f" — late piece: order {pw['so']} had already left ({pw['status']}); "
                      "piece confirmed in hand" if pw else "")
                   + (f" — order {dead} cancelled: held in {RETURN_WH} for return "
                      "to the supplier" if dead else "")
                   + (f" — {note}" if note else "")
                   + (f" — over-receipt: {len(extras)} lines" if extras else ""),
        "items": rows,
    })
    pr.flags.ignore_permissions = True
    pr.insert(ignore_permissions=True)
    pr.submit()
    if dead:
        frappe.get_doc("Purchase Order", po).add_comment(
            "Comment", f"Order {dead} was cancelled. Piece received into {RETURN_WH} "
                       f"({pr.name}) — purchasing: post the purchase return to the supplier.")
    reserved_for = []
    if pw and waiting:
        try:
            reserved_for = _reserve_late(pr, waiting)
        except Exception:
            # The receipt stands; a missed hold is a radar item, not a lost piece.
            frappe.log_error(frappe.get_traceback()[:2000], f"purchasing.reserve_late {pr.name}")
        if reserved_for:
            pr.add_comment("Comment", "Late cross-dock piece reserved for "
                           + ", ".join(dict.fromkeys(reserved_for)))
    frappe.db.commit()
    for k in ("lp_pick_avail", "lp_board_summary", "lp_consolidation"):
        frappe.cache().delete_value(k)
    frappe.cache().delete_keys("lp_suggest")
    total = sum(int(r["qty"]) for r in rows)
    extra_units = sum(e["qty"] for e in extras)
    return {"ok": True, "receipt": pr.name, "receipts": [pr.name], "units": total,
            "matched": total - extra_units, "extras": extra_units,
            "target": ", ".join(bins), "latePiece": bool(pw), "forReturn": bool(dead),
            "reservedFor": list(dict.fromkeys(reserved_for))}


def _recent_prs(limit=10):
    rows = frappe.db.sql(
        """SELECT pr.name, pr.supplier, pr.owner, pr.creation, pr.remarks,
                  COUNT(*) AS ln, ROUND(SUM(pri.qty)) AS units,
                  MAX(pri.warehouse) AS target
           FROM `tabPurchase Receipt` pr
           JOIN `tabPurchase Receipt Item` pri ON pri.parent = pr.name
           WHERE pr.docstatus = 1 AND pr.creation >= CURDATE() - INTERVAL 7 DAY
           GROUP BY pr.name, pr.supplier, pr.owner, pr.creation, pr.remarks
           ORDER BY pr.creation DESC LIMIT %s""", (limit,), as_dict=True)
    return [{
        "receipt": r.name, "supplier": r.supplier or "", "owner": r.owner or "",
        "time": str(r.creation)[5:16], "lines": int(r.ln or 0),
        "units": int(r.units or 0), "target": r.target or "",
        "viaPortal": bool((r.remarks or "").startswith("Portal")),
    } for r in rows]


@frappe.whitelist()
def recent_purchase_receipts(limit=10):
    _gate()
    return {"rows": _recent_prs(min(max(int(limit or 10), 1), 50))}
