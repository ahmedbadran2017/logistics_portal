"""Returns: the awaiting-return queue (carrier-flagged, parcel not yet back)
and the RET receiving batches (barcode-scanned Return Shipment docs)."""

import frappe

from logistics_portal.api import kv

# ── One definition of "the parcel is back" ───────────────────────────────────
#
# Audited 2026-09-21. The portal used to answer this from the order's own
# custom_logistics_status field, and that field has been broken since July:
# of the 981 orders whose parcels physically came back in the last 30 days it
# named only 64. 917 of them were still counted as open orders. The rate fell
# off a cliff -- 99% of May's returns were marked, 94% of June's, then 10% in
# July, 7% in August, 9% in September -- and nothing in any installed app
# writes that field, so whatever used to set it stopped and said nothing.
#
# There is no better answer to be had from the carrier. Cathedis has never
# once reported a return on the 17,598 orders that came back this year; the
# status value exists but sits on 11 orders out of 257,000, and the one real
# carrier return feed ("Parcel return - parcel processed in central hub")
# stopped in February 2025.
#
# So the scan at our own receiving dock is the truth, and this is the only
# place that says what it means. Checked two ways that do not share a key:
# all 22,490 scanned lines resolve to a delivery line by id, and 22,485 of
# them (99.98%) independently agree on the AWB. No line belongs to the wrong
# note, and only 3 lines were ever scanned into two shipments.
#
# Keyed on the document link rather than the AWB: the scan stores the bare
# number and the note stores it with the carrier's LD00 prefix, so the AWB
# only matches after normalising, and 4 lines match on neither.

def back_in_house_sql(so_col="so.name"):
    """SQL predicate: this order's parcel was physically scanned back in.

    A submitted Return Shipment with a counted quantity is a person at the
    dock holding the parcel -- the hardest evidence in the system."""
    return f"""EXISTS (SELECT 1
        FROM `tabReturn Shipment Item` rsi
        JOIN `tabReturn Shipment` rs ON rs.name = rsi.parent
        JOIN `tabDelivery Note Item` rdni ON rdni.name = rsi.delivery_note_item
        WHERE rs.docstatus = 1 AND rs.status = 'Returned'
          AND rsi.actual_qty > 0 AND rdni.against_sales_order = {so_col})"""


def back_in_house_join(so_col="so.name", alias="bk"):
    """The same fact as a LEFT JOIN, for queries that aggregate.

    Inside a SUM() the EXISTS form is re-evaluated per row and cannot be
    folded into a semi-join -- measured 2026-09-21, the agent scorecard with
    EXISTS in two SUM()s never returned at all, while this join answers the
    same question over the same month in half a second. Test the result with
    `{alias}.so_name IS NOT NULL`."""
    return f"""LEFT JOIN (SELECT DISTINCT rdni.against_sales_order so_name
        FROM `tabReturn Shipment Item` rsi
        JOIN `tabReturn Shipment` rs ON rs.name = rsi.parent
        JOIN `tabDelivery Note Item` rdni ON rdni.name = rsi.delivery_note_item
        WHERE rs.docstatus = 1 AND rs.status = 'Returned'
          AND rsi.actual_qty > 0) {alias} ON {alias}.so_name = {so_col}"""


def returned_sql(so_col="so.name", lstat_col="so.custom_logistics_status"):
    """Returned by either witness: our own field, or the parcel in our hands.

    The field is kept in the test rather than replaced -- it still carries the
    returns nobody scanned, and dropping it would trade one blind spot for
    another."""
    return f"(COALESCE({lstat_col},'') = 'Returned' OR {back_in_house_sql(so_col)})"


def back_in_house(orders):
    """{order: the day its parcel was scanned back in} for the rows on screen."""
    orders = [o for o in (orders or []) if o]
    if not orders:
        return {}
    ph = ", ".join(["%s"] * len(orders))
    rows = frappe.db.sql(
        f"""SELECT rdni.against_sales_order so, MAX(rs.posting_date) at
            FROM `tabReturn Shipment Item` rsi
            JOIN `tabReturn Shipment` rs ON rs.name = rsi.parent
            JOIN `tabDelivery Note Item` rdni ON rdni.name = rsi.delivery_note_item
            WHERE rs.docstatus = 1 AND rs.status = 'Returned' AND rsi.actual_qty > 0
              AND rdni.against_sales_order IN ({ph})
            GROUP BY rdni.against_sales_order""", tuple(orders), as_dict=True)
    return {r.so: str(r.at)[:10] for r in rows}


# ── Writing the fact back onto the order ─────────────────────────────────────
#
# Phase 1 taught every portal reader to ask the scan directly. This puts the
# answer back on the order as well, because the portal is not the only reader:
# the Desk, ops_dashboard and the accounting side all read
# custom_logistics_status and cannot be taught anything from here.
#
# The order's field is a CACHE of the scan, never a rival to it. The scan
# decides; this only copies. That is why it is safe to re-run and why it never
# clears a value it did not set.

_RET_STATUS = "Returned"


def _reconcile(days=0, limit=500, apply=0, include_delivered=0):
    """Copy 'the parcel is back' onto the orders that do not say so yet.

    Returns what it did, or would do. `days` limits to recent return
    shipments, by submission date (0 = all of history). Orders already
    reading Delivered are held back unless asked for: the parcel did reach
    the customer and came
    back afterwards, and flipping those silently would move money out of
    every delivered-revenue figure in the other apps. They are counted and
    reported separately so that stays a decision, not a side effect."""
    limit = min(max(int(limit or 500), 1), 5000)
    apply = int(apply or 0)
    include_delivered = int(include_delivered or 0)
    # Windowed on when the batch was SUBMITTED, not on its posting date: the
    # posting date is typed by a person and is routinely backdated, and a
    # batch can sit in draft before anyone submits it. A window on
    # posting_date would let a late or backdated batch fall through
    # permanently, which is the exact failure this whole job exists to undo.
    window = ("AND rs.modified >= DATE_SUB(NOW(), INTERVAL %d DAY)"
              % int(days)) if int(days or 0) > 0 else ""
    skip = "" if include_delivered else \
        "AND COALESCE(so.custom_logistics_status,'') <> 'Delivered'"
    rows = frappe.db.sql(
        f"""SELECT so.name, COALESCE(so.custom_logistics_status,'') lstat,
                   MAX(rs.posting_date) back_at
            FROM `tabSales Order` so
            JOIN `tabDelivery Note Item` rdni ON rdni.against_sales_order = so.name
            JOIN `tabReturn Shipment Item` rsi ON rsi.delivery_note_item = rdni.name
            JOIN `tabReturn Shipment` rs ON rs.name = rsi.parent
            WHERE so.docstatus = 1 AND so.company = %(co)s
              AND rs.docstatus = 1 AND rs.status = 'Returned' AND rsi.actual_qty > 0
              AND COALESCE(so.custom_logistics_status,'') <> %(ret)s
              {skip} {window}
            GROUP BY so.name
            ORDER BY back_at DESC
            LIMIT {limit}""",
        {"co": _CO, "ret": _RET_STATUS}, as_dict=True)

    held = frappe.db.sql(
        f"""SELECT COUNT(DISTINCT so.name)
            FROM `tabSales Order` so
            JOIN `tabDelivery Note Item` rdni ON rdni.against_sales_order = so.name
            JOIN `tabReturn Shipment Item` rsi ON rsi.delivery_note_item = rdni.name
            JOIN `tabReturn Shipment` rs ON rs.name = rsi.parent
            WHERE so.docstatus = 1 AND so.company = %(co)s
              AND rs.docstatus = 1 AND rs.status = 'Returned' AND rsi.actual_qty > 0
              AND COALESCE(so.custom_logistics_status,'') = 'Delivered' {window}""",
        {"co": _CO})[0][0] if not include_delivered else 0

    done = 0
    if apply:
        stamp = frappe.get_meta("Sales Order").has_field("custom_returned_at")
        for r in rows:
            vals = {"custom_logistics_status": _RET_STATUS}
            if stamp:
                vals["custom_returned_at"] = r.back_at
            # No hooks and no timestamp bump: this is a correction of the
            # record, not a change to the order, and 6k touched `modified`
            # values would look like 6k edits to everything downstream.
            frappe.db.set_value("Sales Order", r.name, vals, update_modified=False)
            done += 1
        if done:
            frappe.db.commit()
    return {"applied": bool(apply), "matched": len(rows), "written": done,
            "held_back_delivered": int(held or 0),
            "sample": [[r.name, r.lstat, str(r.back_at)] for r in rows[:5]]}


@frappe.whitelist()
def reconcile_returned(days=0, limit=500, apply=0, include_delivered=0):
    """Manual reconcile. Dry by default -- it reports and writes nothing
    until apply=1, so the number can be read before anything moves."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) != "manager":
        frappe.throw("Reconciling returned orders is manager-only.",
                     frappe.PermissionError)
    return _reconcile(days=days, limit=limit, apply=apply,
                      include_delivered=include_delivered)


def reconcile_recent():
    """Scheduled: keep new returns honest, without ever touching history.

    Bounded to batches submitted in the last 30 days so a scheduled writer
    can never quietly rewrite the past -- the backlog is a decision someone
    makes once, on purpose, through reconcile_returned. Thirty days and not
    seven because the floor submits a batch every one to five days but has
    gone twelve without one, and a window tighter than the gap is a window
    that misses whole batches."""
    try:
        return _reconcile(days=30, limit=300, apply=1)
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000], "returns.reconcile_recent")


@frappe.whitelist()
def board(tab="awaiting", days=30, q="", limit=30, offset=0):
    """Returns workspace. tab=awaiting → orders flagged Returned with no parcel
    received yet; tab=batches → Return Shipment receiving sessions. KPIs and the
    top-missing-SKUs analytic ride along on every response."""
    try:
        days = min(max(int(days or 30), 1), 180)
        limit = min(max(int(limit or 30), 1), 100)
        offset = max(int(offset or 0), 0)
        vals = {"days": days, "limit": limit, "offset": offset}

        dn_join = """LEFT JOIN (SELECT dni.against_sales_order so_name,
                            MAX(d.custom_return_shipment) ret, MAX(d.name) dn_name
                        FROM `tabDelivery Note Item` dni
                        JOIN `tabDelivery Note` d ON d.name = dni.parent
                        WHERE d.docstatus = 1 AND d.posting_date >= DATE_SUB(CURDATE(), INTERVAL 90 DAY)
                        GROUP BY dni.against_sales_order) dn
                     ON dn.so_name = so.name"""
        addr_join = """LEFT JOIN `tabAddress` addr
                     ON addr.name = COALESCE(NULLIF(so.shipping_address_name,''), so.customer_address)"""
        # Awaiting means flagged and NOT yet here. The arrival test is the scan
        # itself, not the return-shipment link on the note: that link is set on
        # barely half the notes, so it called parcels missing that were already
        # on the shelf.
        awaiting_where = f"""so.docstatus = 1 AND so.custom_sales_status = 'Confirmed'
                    AND so.custom_logistics_status = 'Returned'
                    AND so.creation >= DATE_SUB(NOW(), INTERVAL %(days)s DAY)
                    AND NOT {back_in_house_sql()}"""

        # ── KPIs (window-scoped) ──
        k = frappe.db.sql(
            f"""SELECT COUNT(*) c, COALESCE(SUM(so.grand_total),0) v
                FROM `tabSales Order` so {dn_join} WHERE {awaiting_where}""",
            vals, as_dict=True)[0]
        b = frappe.db.sql(
            """SELECT COUNT(*) c, COALESCE(SUM(total_orders),0) orders,
                      COALESCE(SUM(total_missing_qty),0) missing,
                      COALESCE(AVG(return_percentage),0) pct
               FROM `tabReturn Shipment`
               WHERE posting_date >= DATE_SUB(CURDATE(), INTERVAL %(days)s DAY)""",
            vals, as_dict=True)[0]
        top_missing = frappe.db.sql(
            """SELECT rsi.sku, COALESCE(NULLIF(rsi.item_name,''), rsi.item_code) AS name,
                      SUM(rsi.missing_qty) AS qty
               FROM `tabReturn Shipment Item` rsi
               JOIN `tabReturn Shipment` rs ON rs.name = rsi.parent
               WHERE rs.posting_date >= DATE_SUB(CURDATE(), INTERVAL %(days)s DAY)
                 AND rsi.missing_qty > 0
               GROUP BY rsi.sku, name ORDER BY qty DESC LIMIT 6""",
            vals, as_dict=True)
        kpis = {
            "awaiting": int(k.c or 0), "awaitingValue": round(float(k.v or 0)),
            "batches": int(b.c or 0), "receivedOrders": int(b.orders or 0),
            "missingQty": int(b.missing or 0), "avgPct": round(float(b.pct or 0), 1),
            "topMissing": [{"sku": r.sku or "—", "name": r.name or r.sku or "—",
                            "qty": int(r.qty or 0)} for r in top_missing],
        }

        # ── rows for the active tab ──
        if tab == "batches":
            bconds = ["rs.posting_date >= DATE_SUB(CURDATE(), INTERVAL %(days)s DAY)"]
            if q and str(q).strip():
                vals["q"] = f"%{str(q).strip()}%"
                bconds.append("(rs.name LIKE %(q)s OR rs.owner LIKE %(q)s)")
            bwhere = " AND ".join(bconds)
            total = frappe.db.sql(
                f"SELECT COUNT(*) FROM `tabReturn Shipment` rs WHERE {bwhere}", vals)[0][0]
            rows = frappe.db.sql(
                f"""SELECT rs.name, rs.posting_date, rs.status, rs.owner,
                           rs.total_orders, rs.total_ordered_qty, rs.total_actual_qty,
                           rs.total_missing_qty, rs.return_percentage, rs.sales_returns_created
                    FROM `tabReturn Shipment` rs WHERE {bwhere}
                    ORDER BY rs.posting_date DESC, rs.modified DESC
                    LIMIT %(limit)s OFFSET %(offset)s""",
                vals, as_dict=True)
            out = [{
                "no": r.name, "date": str(r.posting_date or ""), "status": r.status or "Draft",
                "owner": r.owner or "", "orders": int(r.total_orders or 0),
                "ordered": int(r.total_ordered_qty or 0), "actual": int(r.total_actual_qty or 0),
                "missing": int(r.total_missing_qty or 0),
                "pct": round(float(r.return_percentage or 0), 1),
                "srCreated": bool(r.sales_returns_created),
            } for r in rows]
        else:
            aconds = [awaiting_where]
            if q and str(q).strip():
                vals["q"] = f"%{str(q).strip()}%"
                aconds.append("""(so.name LIKE %(q)s OR so.customer_name LIKE %(q)s
                                 OR so.custom_awb LIKE %(q)s)""")
            awhere = " AND ".join(aconds)
            total = frappe.db.sql(
                f"SELECT COUNT(*) FROM `tabSales Order` so {dn_join} WHERE {awhere}",
                vals)[0][0]
            rows = frappe.db.sql(
                f"""SELECT so.name, so.customer_name AS customer, so.grand_total AS value,
                           so.custom_awb AS awb, dn.dn_name AS dn,
                           DATEDIFF(CURDATE(), DATE(so.modified)) AS age,
                           COALESCE(NULLIF(so.custom_customer_phone,''), so.custom_shipping_phone) AS phone,
                           COALESCE(NULLIF(so.custom_shipping_city,''), addr.city) AS city
                    FROM `tabSales Order` so {dn_join} {addr_join}
                    WHERE {awhere}
                    ORDER BY so.modified DESC
                    LIMIT %(limit)s OFFSET %(offset)s""",
                vals, as_dict=True)
            out = [{
                "order": r.name, "customer": r.customer or "", "value": r.value or 0,
                "awb": r.awb or "", "dn": r.dn or "", "age": int(r.age or 0),
                "phone": r.phone or "", "city": (r.city or "").strip().title(),
            } for r in rows]

        return {"rows": out, "tab": tab, "total": int(total or 0), "kpis": kpis,
                "days": days, "serverNow": str(frappe.utils.now_datetime())[:19]}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.returns_board")
        return {}


@frappe.whitelist()
def batch_detail(name):
    """One RET receiving batch: header totals + every scanned line with its
    complete/missing state, plus the free-text missing-SKUs note."""
    try:
        if not frappe.db.exists("Return Shipment", name):
            return {}
        rs = frappe.db.get_value(
            "Return Shipment", name,
            ["name", "posting_date", "status", "owner", "shipping_company",
             "total_orders", "total_ordered_qty", "total_actual_qty",
             "total_missing_qty", "return_percentage", "sales_returns_created",
             "missing_skus", "creation", "modified"],
            as_dict=True)
        items = frappe.db.sql(
            """SELECT rsi.awb, rsi.sku, COALESCE(NULLIF(rsi.item_name,''), rsi.item_code) AS name,
                      rsi.ordered_qty, rsi.actual_qty, rsi.missing_qty,
                      rsi.is_complete, rsi.item_rate, rsi.delivery_note
               FROM `tabReturn Shipment Item` rsi
               WHERE rsi.parent = %(rs)s
               ORDER BY rsi.is_complete ASC, rsi.idx""",
            {"rs": name}, as_dict=True)
        return {
            "no": rs.name, "date": str(rs.posting_date or ""), "status": rs.status or "Draft",
            "owner": rs.owner or "", "carrier": (rs.shipping_company or "Cathedis").title(),
            "orders": int(rs.total_orders or 0), "ordered": int(rs.total_ordered_qty or 0),
            "actual": int(rs.total_actual_qty or 0), "missing": int(rs.total_missing_qty or 0),
            "pct": round(float(rs.return_percentage or 0), 1),
            "srCreated": bool(rs.sales_returns_created),
            "missingSkus": rs.missing_skus or "",
            "created": str(rs.creation)[:16], "updated": str(rs.modified)[:16],
            "items": [{
                "awb": i.awb or "", "sku": i.sku or "", "name": i.name or "",
                "ordered": int(i.ordered_qty or 0), "actual": int(i.actual_qty or 0),
                "missing": int(i.missing_qty or 0), "complete": bool(i.is_complete),
                "rate": i.item_rate or 0, "dn": i.delivery_note or "",
            } for i in items],
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.batch_detail")
        return {}


# ── kept for compatibility (legacy queue shape + inspection comments) ──────
_STATE_MAP = {"Draft": "open", "AWB Scanning": "inspect", "Item Scanning": "inspect",
              "Ready for Return": "restock", "Returned": "closed", "Cancelled": "closed"}


@frappe.whitelist()
def queue(limit=50):
    """Legacy list shape (superseded by `board`)."""
    try:
        rows = frappe.get_all(
            "Return Shipment",
            fields=["name", "status"],
            order_by="modified desc",
            limit=int(limit),
        )
        return [{
            "no": r.name, "order": "", "customer": "", "reason": "",
            "sku": "", "value": 0, "awb": "",
            "state": _STATE_MAP.get(r.status, "open"),
        } for r in rows]
    except Exception:
        return []


VALID_OUTCOMES = {"Restock", "Defective", "Re-ship"}


@frappe.whitelist()
def process(return_shipment, outcome, reason, notes=None):
    """Record the inspection outcome for a returned parcel.
    outcome: Restock | Defective | Re-ship. Only a returns/manager user may act,
    and only on a real Return Shipment."""
    from logistics_portal.api.auth import resolve_role

    if not frappe.db.exists("Return Shipment", return_shipment):
        frappe.throw("Unknown return shipment.")
    if outcome not in VALID_OUTCOMES:
        frappe.throw("Invalid outcome.")
    if resolve_role(frappe.session.user) not in ("returns", "manager"):
        frappe.throw("You are not authorized to process returns.", frappe.PermissionError)

    frappe.get_doc({
        "doctype": "Comment",
        "comment_type": "Comment",
        "reference_doctype": "Return Shipment",
        "reference_name": return_shipment,
        "content": f"Processed: {outcome} — {reason}. {notes or ''}",
    }).insert()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Shipment-return receiving (استلام المرتجع) — the stage where refused parcels
# come BACK from the carrier. Wraps the existing codx_erp Return Shipment
# engine (scan_awb / scan_sku / on_submit→sales returns into Return Zone - JM)
# so the whole session runs from the portal instead of the desk.
# ---------------------------------------------------------------------------
_CODX = "codx_erp.codx_erp.doctype.return_shipment.return_shipment"


def _recv_gate():
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("returns", "manager"):
        frappe.throw("Not authorized to receive returns.", frappe.PermissionError)


def _batch_state(name):
    """The receiving screen's full state: parcels grouped by AWB + totals."""
    doc = frappe.get_doc("Return Shipment", name)
    parcels, order = {}, []
    for it in doc.items:
        key = it.awb or it.delivery_note
        if key not in parcels:
            order.append(key)
            parcels[key] = {"key": key, "awb": it.awb or "", "dn": it.delivery_note or "",
                            "items": [], "ordered": 0, "actual": 0}
        p = parcels[key]
        p["items"].append({
            "sku": it.sku or it.item_code or "", "name": it.item_name or it.item_code or "",
            "ordered": int(it.ordered_qty or 0), "actual": int(it.actual_qty or 0),
            "complete": bool(it.is_complete)})
        p["ordered"] += int(it.ordered_qty or 0)
        p["actual"] += int(it.actual_qty or 0)
    out = []
    for key in reversed(order):  # newest scan first
        p = parcels[key]
        p["done"] = p["ordered"] > 0 and p["actual"] >= p["ordered"]
        out.append(p)
    return {
        "batch": doc.name, "status": doc.status or "Draft",
        "date": str(doc.posting_date or "")[:10],
        "docstatus": int(doc.docstatus),
        "parcels": out,
        "orders": int(doc.total_orders or 0),
        "ordered": int(doc.total_ordered_qty or 0),
        "actual": int(doc.total_actual_qty or 0),
        "missing": int(doc.total_missing_qty or 0),
        "pct": round(float(doc.return_percentage or 0), 1),
    }


def _stale_batches():
    """Open receiving batches left over from PREVIOUS days — never silently
    resumed as 'today's batch' (production had a fully-scanned 53/53 batch
    from January that was never submitted, so its stock never posted).
    Empty leftovers are deleted on the spot; the rest surface in the banner."""
    rows = frappe.get_all(
        "Return Shipment",
        filters={"docstatus": 0, "posting_date": ["<", frappe.utils.nowdate()]},
        fields=["name", "posting_date", "owner", "total_orders",
                "total_ordered_qty", "total_actual_qty"],
        order_by="posting_date desc", limit_page_length=20)
    out = []
    for r in rows:
        if not int(r.total_orders or 0):
            # A day-old batch nobody scanned onto — self-heal, no ceremony.
            try:
                frappe.delete_doc("Return Shipment", r.name, ignore_permissions=True)
                frappe.db.commit()
            except Exception:
                pass
            continue
        out.append({
            "name": r.name, "date": str(r.posting_date or ""),
            "by": (r.owner or "").split("@")[0],
            "parcels": int(r.total_orders or 0),
            "units": int(r.total_actual_qty or 0),
            "ordered": int(r.total_ordered_qty or 0),
        })
    return out


@frappe.whitelist()
def open_batch():
    """TODAY's receiving batch — resume today's draft if one exists, else start
    a new Return Shipment. Batches from previous days come back separately as
    staleBatches (close & post, or explicitly resume) — never as 'today'."""
    _recv_gate()
    stale = _stale_batches()
    # The Return Zone warehouse's company (Justyol Morocco) — the site default
    # is Maslak LTD, whose missing Stock Adjustment Account breaks the posting.
    company = frappe.db.get_value("Warehouse", RETURN_ZONE, "company") \
        or frappe.defaults.get_global_default("company")
    draft = frappe.get_all(
        "Return Shipment",
        filters={"docstatus": 0, "posting_date": frappe.utils.nowdate()},
        fields=["name", "company", "total_orders"],
        order_by="creation desc", limit=1)
    if draft and draft[0].company != company and not int(draft[0].total_orders or 0):
        # Self-heal: an empty draft created under the wrong company (earlier
        # bug) would fail at close — replace it.
        frappe.delete_doc("Return Shipment", draft[0].name, ignore_permissions=True)
        frappe.db.commit()
        draft = None
    if draft:
        st = _batch_state(draft[0].name)
    else:
        doc = frappe.get_doc({
            "doctype": "Return Shipment", "company": company,
            "posting_date": frappe.utils.nowdate(), "shipping_company": "cathedis",
        }).insert(ignore_permissions=True)
        frappe.db.commit()
        st = _batch_state(doc.name)
    st["staleBatches"] = stale
    return st


@frappe.whitelist()
def resume_batch(name):
    """Explicitly continue scanning a stale open batch (the banner's action —
    for when yesterday's delivery is genuinely still being worked)."""
    _recv_gate()
    if not frappe.db.exists("Return Shipment", name):
        frappe.throw("Unknown batch.")
    if frappe.db.get_value("Return Shipment", name, "docstatus") != 0:
        frappe.throw("This batch is already closed.")
    st = _batch_state(name)
    st["staleBatches"] = [b for b in _stale_batches() if b["name"] != name]
    return st


@frappe.whitelist()
def receive_scan(batch, code):
    """One scan, auto-detected: an AWB pulls the parcel's items into the batch
    (single-piece parcels auto-complete); anything else is treated as a SKU
    and bumps the matching line's received qty."""
    _recv_gate()
    code = (code or "").strip()
    if not code:
        return {"ok": False, "reason": "empty"}
    if not frappe.db.exists("Return Shipment", batch):
        return {"ok": False, "reason": "unknown_batch"}

    # Cross-batch duplicate guard (codx only checks within the same doc).
    dup = frappe.db.sql(
        """SELECT rs.name FROM `tabReturn Shipment Item` rsi
           JOIN `tabReturn Shipment` rs ON rs.name = rsi.parent
           WHERE rsi.awb = %s AND rs.docstatus < 2 AND rs.name != %s LIMIT 1""",
        (code, batch))
    if dup:
        return {"ok": False, "reason": "in_other_batch", "batch": dup[0][0], "code": code}

    # AWB first: does a delivery note carry this code?
    dn = frappe.get_attr(_CODX + ".find_delivery_note_by_awb")(code)
    if dn:
        res = frappe.get_attr(_CODX + ".scan_awb")(batch, code)
        frappe.db.commit()
        if not res.get("success"):
            return {"ok": False, "reason": "awb_rejected", "message": res.get("message") or ""}
        return {"ok": True, "kind": "awb", "dn": res.get("delivery_note") or "",
                "single": bool(res.get("is_single_item_order")),
                "state": _batch_state(batch)}

    # Otherwise: a SKU/barcode being verified out of an opened parcel.
    res = frappe.get_attr(_CODX + ".scan_sku")(batch, code)
    frappe.db.commit()
    if not res.get("success"):
        return {"ok": False, "reason": "unknown", "message": res.get("message") or "", "code": code}
    return {"ok": True, "kind": "sku", "sku": res.get("sku") or code,
            "actual": int(res.get("actual_qty") or 0),
            "ordered": int(res.get("ordered_qty") or 0),
            "allComplete": bool(res.get("all_complete")),
            "state": _batch_state(batch)}


@frappe.whitelist()
def receive_parcel(batch, key):
    """Mark a WHOLE parcel as physically received — set every still-short line of
    that parcel up to its ordered qty.

    The deliberate escape hatch the piece-by-piece scan flow was missing: a
    multi-item parcel only auto-completes the single-item case, so its lines sit
    at actual=0 until each barcode is scanned — and an item with no barcode can
    never be scanned at all. Both then masquerade as 'missing' and get closed
    out silently. This makes receiving a parcel an explicit, per-parcel act with
    the same effect as scanning each item (codx validate recomputes the line
    state on save), never a silent gap."""
    from frappe.utils import flt
    _recv_gate()
    key = (key or "").strip()
    if not frappe.db.exists("Return Shipment", batch):
        return {"ok": False, "reason": "unknown_batch"}
    doc = frappe.get_doc("Return Shipment", batch)
    if doc.docstatus != 0:
        frappe.throw("This batch is already closed.")
    touched = 0
    for it in doc.items:
        if (it.awb or it.delivery_note) == key and flt(it.actual_qty) < flt(it.ordered_qty):
            it.actual_qty = it.ordered_qty
            touched += 1
    if not touched:
        return {"ok": False, "reason": "nothing_pending", "state": _batch_state(batch)}
    doc.save()  # codx validate → recompute actual/missing/is_complete + summary
    frappe.db.commit()
    return {"ok": True, "key": key, "lines": touched, "state": _batch_state(batch)}


@frappe.whitelist()
def close_batch(batch):
    """Submit the receiving batch: codx on_submit creates the sales returns
    (stock re-enters Return Zone - JM, one return DN per parcel)."""
    _recv_gate()
    doc = frappe.get_doc("Return Shipment", batch)
    if doc.docstatus != 0:
        frappe.throw("This batch is already closed.")
    doc.submit()
    frappe.db.commit()
    # Fresh pieces just entered the Return Zone — drop the priced snapshot.
    frappe.cache().delete_value(_ZONE_CACHE_KEY)
    state = _batch_state(batch)
    state["salesReturns"] = len((doc.sales_returns_created or "").splitlines())
    return state


# ---------------------------------------------------------------------------
# Return-Zone restock (إعادة التخزين) — the step AFTER receiving: inspect each
# returned piece and either put it back on a sellable shelf (Material Transfer
# to a pickable warehouse) or park it as defective (Returns Adjustment). This
# is what un-strands the stock sitting in Return Zone - JM.
# ---------------------------------------------------------------------------
RETURN_ZONE = "Return Zone - JM"
ADJUST_WH = "Returns Adjustment - JM"

# Restock put-away targets = sellable LOCAL shelves/zones only. On top of the
# pickable policy, exclude transit / receiving / other-country / virtual
# warehouses — before this filter the dropdown offered 'Turkey - JM' and
# 'Goods In Transit - JM' as restock destinations, and the server accepted them.
_NOT_PUTAWAY_LIKE = [
    "Goods In Transit%", "Work In Progress%", "Cathedis%", "%receiving%",
    "%reception%", "Turkey%", "V-Turkey%", "Yakuplu%", "Air Freight%", "Container%", "dsers%", "ERPNext%",
    "Stores%", "Finished Goods%", "Rejected%", "Return%", "Aria%", "ain sebaa%",
]
_NOT_PUTAWAY_EXACT = ["Morocco - JM", RETURN_ZONE, ADJUST_WH]

# THE root guard: this is a Morocco tool, and the item catalog is shared with
# the other companies. Averaging every company's order lines pulled Maslak
# prices into a Moroccan screen — the three items that showed 60M/26M/11M
# each carry sane Moroccan rates (280 / 264 / 198 MAD) and one Maslak line at
# ~420,000,000. Measured 2026-08-28: scoping alone takes the Return Zone from
# 97.6M to 84,847 MAD.
_CO = "Justyol Morocco"
# Belt to the company braces: no real piece here is worth this much, so a
# future typo inside Morocco's own books can't reprice the zone either.
_SANE_RATE = 50000


def _putaway_condition(col):
    """(sql, args) — WHERE fragment selecting valid restock shelves."""
    from logistics_portal.api.warehouses import pickable_condition
    cond, args = pickable_condition(col)
    parts = [cond] + [f"{col} NOT LIKE %s" for _ in _NOT_PUTAWAY_LIKE]
    args = list(args) + list(_NOT_PUTAWAY_LIKE)
    parts.append(f"{col} NOT IN ({', '.join(['%s'] * len(_NOT_PUTAWAY_EXACT))})")
    args += _NOT_PUTAWAY_EXACT
    return " AND ".join(parts), args


_ZONE_CACHE_KEY = "lp_restock_zone_rows"


def _zone_priced_rows():
    """Every Return-Zone item with its sane-band average selling rate.

    Per-item selling rate = the average line rate the item has actually sold
    at, inside a SANE BAND. Guarding only the bottom (rate > 0) was half a
    guard: three corrupt order lines carried rates of 60,000,240 /
    26,250,248 / 11,341,566 MAD, and those three pieces alone priced the
    Return Zone at 97.6M against a real ~88k (measured 2026-08-28)."""
    return frappe.db.sql(
        """SELECT b.item_code, b.actual_qty AS qty,
                  it.custom_sku AS sku,
                  COALESCE(NULLIF(it.item_name,''), b.item_code) AS name, it.image,
                  COALESCE((SELECT AVG(soi.rate) FROM `tabSales Order Item` soi
                            JOIN `tabSales Order` so2 ON so2.name = soi.parent
                            WHERE soi.item_code = b.item_code
                              AND so2.company = %s
                              AND soi.rate > 0 AND soi.rate <= %s), 0) AS sell_rate
           FROM `tabBin` b
           LEFT JOIN `tabItem` it ON it.name = b.item_code
           WHERE b.warehouse = %s AND b.actual_qty > 0""",
        (_CO, _SANE_RATE, RETURN_ZONE), as_dict=True)


@frappe.whitelist()
def restock_summary(limit=500, q=""):
    """What's sitting in the Return Zone right now: totals + EVERY item (most
    valuable first), plus the list of valid shelf targets for the move dropdown.

    Units are the headline number — they're exact (a straight SUM of actual_qty)
    and they're what drives the restock work. The MAD figure is secondary and
    priced at the item's SELLING rate, not Bin.stock_value: on the live data
    stock_value is unreliable here — 35% of the pieces carry zero valuation
    (dropship items never got a purchase cost), and where it is set it runs to
    ~2x the selling price. Selling rate covers every piece and reflects what
    the returned stock is actually worth to recover. It's approximate by
    nature, so it's labelled as an estimate, not banked as fact.

    The list used to be capped at the top 30 by value, so on the live zone 207
    of 237 items (every cheap or never-sold return) were invisible unless
    scanned — they piled up unrestocked. It now returns the whole zone, with an
    optional `q` filter (SKU / name / code) for the operator to jump to one.
    """
    _recv_gate()
    limit = min(max(int(limit or 500), 1), 1000)
    q = (q or "").strip().lower()

    # The priced snapshot costs ~1.1s (a correlated AVG over the sales lines
    # per zone item) and does not depend on `q` — the operator's search only
    # narrows it in Python. Cache it briefly so typing in the search box and
    # the reload after every move stop re-paying that price; both write paths
    # into the zone (receiving close and restock_move) drop the key.
    cached = frappe.cache().get_value(_ZONE_CACHE_KEY)
    if cached is not None:
        rows = [frappe._dict(r) for r in cached]
    else:
        rows = _zone_priced_rows()
        frappe.cache().set_value(
            _ZONE_CACHE_KEY, [dict(r) for r in rows], expires_in_sec=120)

    total_qty = sum(int(r.qty or 0) for r in rows)
        
    for r in rows:
        r["est_value"] = round(float(r.sell_rate or 0) * int(r.qty or 0))
    total_value = sum(r["est_value"] for r in rows)
    # Priced = pieces we could put a selling rate on; the rest have never sold,
    # so their value is genuinely unknown rather than zero — surface the gap
    # instead of hiding it in the total.
    unpriced_units = sum(int(r.qty or 0) for r in rows if not (r.sell_rate or 0))

    rows.sort(key=lambda r: -r["est_value"])
    # Totals (items / qty / value / unpriced) describe the WHOLE zone; the list
    # can be narrowed by the operator's search without changing the headline.
    listed = rows
    if q:
        listed = [r for r in rows
                  if q in (r.sku or "").lower()
                  or q in (r.name or "").lower()
                  or q in (r.item_code or "").lower()]
    matched = len(listed)
    top = listed[:limit]

    cond, args = _putaway_condition("name")
    targets = [w[0] for w in frappe.db.sql(
        f"SELECT name FROM `tabWarehouse` WHERE is_group = 0 AND {cond} ORDER BY name",
        tuple(args))]

    return {
        "items": len(rows), "qty": int(total_qty),
        "value": int(total_value), "valueEstimated": True,
        "unpricedUnits": int(unpriced_units),
        "matched": matched, "shown": len(top),
        "rows": [{"itemCode": r.item_code, "sku": r.sku or "", "name": r.name,
                  "qty": int(r.qty or 0), "value": r["est_value"],
                  "image": r.image or ""} for r in top],
        "targets": targets,
        "adjustWh": ADJUST_WH,
    }


@frappe.whitelist()
def restock_scan(code):
    """Resolve a scanned returned piece: its Return-Zone qty and where its
    siblings live (best shelf suggestions, by existing stock)."""
    _recv_gate()
    from logistics_portal.api.picking import resolve_scan
    # Duplicate SKUs: prefer the twin that actually holds the returned piece.
    r = resolve_scan(code, warehouse=RETURN_ZONE)
    item_code = r.get("itemCode")
    if not item_code:
        return {"ok": False, "reason": "unknown_item", "code": (code or "").strip()}
    # Two different products with the same SKU are both sitting in the zone —
    # nothing in the data says which one is in the operator's hand. Guessing
    # here puts the wrong colour on the shelf and leaves the right one lost, so
    # the screen asks. The pieces are physically in front of them; a picture
    # and a name is all the question needs.
    if r.get("ambiguous"):
        return {"ok": False, "reason": "ambiguous",
                "code": (code or "").strip(), "choices": r["ambiguous"]}
    in_zone = int(frappe.db.get_value(
        "Bin", {"warehouse": RETURN_ZONE, "item_code": item_code}, "actual_qty") or 0)
    if in_zone <= 0:
        # "No stock here" alone reads as lost data when returns WERE posted —
        # measured case (MCH09177): a colleague had already restocked every
        # return, Return Zone → PLT, batch by batch. Tell the story: the last
        # movements in and out of the zone, who made them, and where they went.
        trail = frappe.db.sql(
            """SELECT sle.posting_date, sle.actual_qty, sle.voucher_type,
                      sle.voucher_no
               FROM `tabStock Ledger Entry` sle
               WHERE sle.item_code = %s AND sle.warehouse = 'Return Zone - JM'
                 AND sle.is_cancelled = 0
               ORDER BY sle.posting_date DESC, sle.posting_time DESC,
                        sle.creation DESC
               LIMIT 6""", (item_code,), as_dict=True)
        moves = []
        for t2 in trail:
            m = {"date": str(t2.posting_date), "qty": int(t2.actual_qty or 0),
                 "voucher": t2.voucher_no, "kind": t2.voucher_type,
                 "to": "", "by": ""}
            if t2.voucher_type == "Stock Entry":
                m["by"] = (frappe.db.get_value(
                    "Stock Entry", t2.voucher_no, "owner") or "").split("@")[0]
                m["to"] = (frappe.db.get_value(
                    "Stock Entry Detail",
                    {"parent": t2.voucher_no, "item_code": item_code,
                     "s_warehouse": "Return Zone - JM"},
                    "t_warehouse") or "").replace(" - JM", "")
            moves.append(m)
        return {"ok": False, "reason": "not_in_zone", "itemCode": item_code,
                "name": r.get("name"), "sku": r.get("sku"), "trail": moves}
    cond, args = _putaway_condition("b.warehouse")
    suggestions = frappe.db.sql(
        f"""SELECT b.warehouse, b.actual_qty AS qty FROM `tabBin` b
            WHERE b.item_code = %s AND b.actual_qty > 0 AND {cond}
            ORDER BY b.actual_qty DESC LIMIT 3""",
        tuple([item_code, *args]), as_dict=True)
    image = frappe.db.get_value("Item", item_code, "image") or ""
    return {"ok": True, "itemCode": item_code, "sku": r.get("sku") or "",
            "name": r.get("name") or item_code, "image": image,
            "inZone": in_zone,
            "suggestions": [{"warehouse": s.warehouse, "qty": int(s.qty or 0)}
                            for s in suggestions]}


class _as_system:
    """Run a block as Administrator, then hand the request back untouched.

    _recv_gate has already decided who may move returned stock; ERPNext then
    asks again, per doctype, with the desk roles. For a batch-tracked item
    the Stock Entry builds a Serial and Batch Bundle with a plain save()
    (no ignore_permissions to pass), so a returns-floor account that only
    holds Employee is refused. Measured 2026-12-04: hamza.alien@outlook.fr
    moved 115 non-batch items in two weeks, then "does not have doctype
    access ... Serial and Batch Bundle" on a batch item; mestapha.lbiad has
    the same roles. 33 batch items sit in the Return Zone.

    frappe.set_user also wipes the session's sid, data and form_dict in
    place, so those are put back as they were."""

    def __enter__(self):
        s = frappe.local.session
        self._keep = (s.user, s.sid, s.data, frappe.local.form_dict)
        frappe.set_user("Administrator")

    def __exit__(self, *exc):
        user, sid, data, form = self._keep
        frappe.set_user(user)
        s = frappe.local.session
        s.sid, s.data = sid, data
        frappe.local.form_dict = form
        return False


@frappe.whitelist()
def restock_move(item_code, qty, target=None, disposition="restock"):
    """Move inspected pieces out of the Return Zone: 'restock' → the chosen
    shelf warehouse (sellable again); 'defective' → Returns Adjustment. One
    submitted Material Transfer per action — fully auditable stock ledger."""
    _recv_gate()
    qty = int(qty or 0)
    if qty <= 0:
        frappe.throw("Quantity must be at least 1.")
    if not frappe.db.exists("Item", item_code):
        frappe.throw("Unknown item.")
    available = int(frappe.db.get_value(
        "Bin", {"warehouse": RETURN_ZONE, "item_code": item_code}, "actual_qty") or 0)
    if qty > available:
        frappe.throw(f"Only {available} in the Return Zone.")

    # A returned consignment piece is still the supplier's: it goes back to
    # their section, never onto one of our shelves and never to Returns
    # Adjustment (writing off someone else's stock is not ours to do). The
    # section overrides whatever the dropdown sent.
    from logistics_portal.api.consignment import owner as _cn_owner
    _cn_sup, _cn_section = _cn_owner(item_code)
    if _cn_section:
        target = _cn_section
        disposition = "restock"
    elif disposition == "defective":
        target = ADJUST_WH
    else:
        if not target or not frappe.db.exists("Warehouse", target):
            frappe.throw("Pick a target shelf.")
        # Server-side gate, not just a filtered dropdown: the target must be a
        # valid put-away shelf (local, sellable, not transit/receiving/returns).
        cond, args = _putaway_condition("name")
        ok = frappe.db.sql(
            f"SELECT 1 FROM `tabWarehouse` WHERE name = %s AND is_group = 0 AND {cond}",
            tuple([target, *args]))
        if not ok:
            frappe.throw(f"{target} is not a valid restock shelf.")

    # The WAREHOUSE's company, not the site default: the global default is
    # Maslak LTD (no Stock Adjustment Account) while every JM warehouse belongs
    # to Justyol Morocco — the wrong order made every move throw
    # "set default Stock Adjustment Account for company Maslak LTD".
    company = frappe.db.get_value("Warehouse", RETURN_ZONE, "company") \
        or frappe.defaults.get_global_default("company")
    se = frappe.get_doc({
        "doctype": "Stock Entry",
        "stock_entry_type": "Material Transfer",
        "company": company,
        "remarks": f"Portal restock ({disposition}) by {frappe.session.user}",
        "items": [{
            "item_code": item_code, "qty": qty,
            "s_warehouse": RETURN_ZONE, "t_warehouse": target,
        }],
    })
    se.flags.ignore_permissions = True
    mover = frappe.session.user
    with _as_system():
        se.insert(ignore_permissions=True)
        se.submit()
    # insert() stamps the session user as owner; the floor reports count
    # moves per owner, so the entry goes back to the person who made it.
    se.db_set({"owner": mover, "modified_by": mover}, update_modified=False)
    frappe.db.commit()
    # Stock moved — availability, OOS buckets and the zone snapshot changed.
    for k in ("lp_pick_avail", "lp_board_summary", "lp_consolidation",
              _ZONE_CACHE_KEY):
        frappe.cache().delete_value(k)
    return {"ok": True, "entry": se.name, "itemCode": item_code, "qty": qty,
            "target": target, "disposition": disposition,
            "remaining": max(0, available - qty)}


# ---------------------------------------------------------------------------
# Ghost-return repair — the 2026-09-09 double-posting event.
#
# The same wave of sales returns was created TWICE ~85 seconds apart (600
# return DNs into the zone that day, duplicate pairs ~200 document numbers
# apart, e.g. MAT-DN-2026-103507 / -103707). Each duplicated parcel put a
# second BOOK copy of a physically-single piece into the Return Zone, so the
# zone reads fatter than the shelf. The scan below proves each ghost from the
# paper trail alone: per (original DN, item), returns exceeding what was ever
# delivered — or the same original returned into the zone twice — capped at
# what still sits in the zone today. `ghost_apply` turns the proven list into
# ONE DRAFT Stock Reconciliation for the manager to inspect and submit; this
# module never submits it.
# ---------------------------------------------------------------------------

def _ghost_scan_rows():
    """[{item, zoneNow, ghost, cases:[...]}] — the provable double-returns
    still inflating the Return Zone book."""
    zone = {r.item_code: int(r.actual_qty) for r in frappe.db.sql(
        "SELECT item_code, actual_qty FROM `tabBin` WHERE warehouse=%s AND actual_qty>0",
        (RETURN_ZONE,), as_dict=True)}
    if not zone:
        return []
    codes = list(zone)
    ph = ", ".join(["%s"] * len(codes))
    rets = frappe.db.sql(
        f"""SELECT dn.name AS dn, dn.return_against AS orig, dn.posting_date AS d,
                   dni.item_code AS item, -dni.qty AS q, dni.warehouse AS wh
            FROM `tabDelivery Note Item` dni
            JOIN `tabDelivery Note` dn ON dn.name = dni.parent
            WHERE dn.is_return = 1 AND dn.docstatus = 1
              AND dni.item_code IN ({ph})""",
        tuple(codes), as_dict=True)
    origs = list({r.orig for r in rets if r.orig})
    delivered = {}
    if origs:
        ph2 = ", ".join(["%s"] * len(origs))
        for r in frappe.db.sql(
                f"""SELECT parent, item_code, SUM(qty) FROM `tabDelivery Note Item`
                    WHERE parent IN ({ph2}) GROUP BY parent, item_code""",
                tuple(origs)):
            delivered[(r[0], r[1])] = float(r[2] or 0)

    grp = {}
    for r in rets:
        k = (r.orig or "NO_REF:" + r.dn, r.item)
        g = grp.setdefault(k, {"q": 0.0, "zone_q": 0.0, "other_q": 0.0, "dns": []})
        g["q"] += float(r.q or 0)
        if r.wh == RETURN_ZONE:
            g["zone_q"] += float(r.q or 0)
        else:
            g["other_q"] += float(r.q or 0)
        g["dns"].append({"dn": r.dn, "wh": (r.wh or "").replace(" - JM", ""),
                         "qty": float(r.q or 0), "date": str(r.d)})

    ghost, cases = {}, {}
    for (orig, item), g in grp.items():
        del_q = delivered.get((orig, item))
        # more came back than ever went out — the surplus is paper, not cloth
        over = max(0.0, g["q"] - del_q) if del_q is not None else 0.0
        # the same original returned into the zone AND somewhere else: one
        # physical piece, two book copies — the overlap is the ghost
        dbl = min(g["zone_q"], g["other_q"])
        bad = min(max(over, dbl), g["zone_q"])
        if bad > 0:
            ghost[item] = ghost.get(item, 0) + bad
            cases.setdefault(item, []).append(
                {"orig": orig if not orig.startswith("NO_REF:") else "",
                 "delivered": del_q, "returned": g["q"], "ghost": bad,
                 "dns": g["dns"][:4]})

    if not ghost:
        return []
    gcodes = list(ghost)
    ph3 = ", ".join(["%s"] * len(gcodes))
    names = {r[0]: {"sku": r[1] or "", "name": r[2] or r[0]} for r in frappe.db.sql(
        f"""SELECT name, custom_sku, LEFT(COALESCE(NULLIF(item_name,''), name), 60)
            FROM `tabItem` WHERE name IN ({ph3})""", tuple(gcodes))}
    rows = []
    for item, gq in ghost.items():
        take = min(int(gq), zone.get(item, 0))
        if take <= 0:
            continue
        rows.append({"item": item, **names.get(item, {"sku": "", "name": item}),
                     "zoneNow": zone[item], "ghost": take,
                     "after": zone[item] - take,
                     "cases": sorted(cases[item], key=lambda c: -c["ghost"])[:3]})
    rows.sort(key=lambda r: -r["ghost"])
    return rows


@frappe.whitelist()
def ghost_scan():
    """Preview: every provable ghost unit, with the duplicate DNs as evidence."""
    from logistics_portal.api.permissions import require_portal_admin
    require_portal_admin()
    rows = _ghost_scan_rows()
    existing = frappe.defaults.get_global_default("lp_ghost_reco") or ""
    if existing and frappe.db.get_value("Stock Reconciliation", existing, "docstatus") != 0:
        existing = ""  # submitted or cancelled — a new draft is allowed again
    return {"rows": rows, "items": len(rows),
            "units": sum(r["ghost"] for r in rows),
            "zoneUnits": int(frappe.db.sql(
                "SELECT COALESCE(SUM(actual_qty),0) FROM `tabBin` WHERE warehouse=%s AND actual_qty>0",
                (RETURN_ZONE,))[0][0]),
            "draft": existing}


@frappe.whitelist()
def ghost_apply():
    """Materialise the scan into ONE DRAFT Stock Reconciliation on the Return
    Zone (each ghost item set to zoneNow − ghost). Draft only — the manager
    reviews and submits it on the Desk; running twice returns the same draft."""
    from logistics_portal.api.permissions import require_portal_admin
    require_portal_admin()
    existing = frappe.defaults.get_global_default("lp_ghost_reco") or ""
    if existing and frappe.db.get_value("Stock Reconciliation", existing, "docstatus") == 0:
        return {"ok": True, "reco": existing, "existing": True}
    rows = _ghost_scan_rows()
    if not rows:
        frappe.throw("Nothing to repair — no provable ghost units in the zone.")

    company = frappe.db.get_value("Warehouse", RETURN_ZONE, "company") \
        or frappe.defaults.get_global_default("company")
    from logistics_portal.api.cycle_count import _batch_bundle
    items, made = [], []
    try:
        for r in rows:
            rate = float(frappe.db.get_value(
                "Bin", {"warehouse": RETURN_ZONE, "item_code": r["item"]},
                "valuation_rate") or 0) \
                or float(frappe.db.get_value("Item", r["item"], "valuation_rate") or 0)
            row = {"item_code": r["item"], "warehouse": RETURN_ZONE,
                   "qty": r["after"], "valuation_rate": rate}
            if not rate:
                row["allow_zero_valuation_rate"] = 1
            b = _batch_bundle(r["item"], RETURN_ZONE, r["after"], company)
            if b:
                made.append(b)
                row["serial_and_batch_bundle"] = b
            items.append(row)
        doc = frappe.get_doc({
            "doctype": "Stock Reconciliation",
            "purpose": "Stock Reconciliation",
            "posting_date": frappe.utils.nowdate(), "posting_time": frappe.utils.nowtime(),
            "company": company,
            "expense_account": frappe.db.get_value("Company", company, "stock_adjustment_account"),
            "cost_center": frappe.db.get_value("Company", company, "cost_center"),
            "items": items,
        })
        doc.flags.ignore_permissions = True
        doc.insert(ignore_permissions=True)
    except Exception:
        for b in made:
            try:
                frappe.delete_doc("Serial and Batch Bundle", b,
                                  force=1, ignore_permissions=True)
            except Exception:
                pass
        raise
    doc.add_comment("Comment",
                    "Ghost-return repair: removes the book copies double-posted "
                    "on 2026-09-09 (duplicate return DNs against the same "
                    f"original deliveries). {len(rows)} items, "
                    f"{sum(r['ghost'] for r in rows)} units. Draft created by "
                    f"{frappe.session.user} from the RestockZone repair panel.")
    kv.set_default("lp_ghost_reco", doc.name)
    frappe.db.commit()
    return {"ok": True, "reco": doc.name, "existing": False,
            "items": len(rows), "units": sum(r["ghost"] for r in rows)}


def fix_return_shipment_rows(doc, method=None):
    """Give each row of a Return Shipment's sales return its OWN counted qty.

    codx_erp's ReturnShipment.create_sales_returns builds the return with
    make_return_doc and then looks up each row's counted quantity by
    item_code. When the original DN carries the same item on two rows, every
    row gets the qty of the first matching Return Shipment row. Measured
    2026-12-04: MAT-DN-2026-127947 (#274028) has item 48635993653502 on two
    rows (5 + 1 = 6). RET-26-5234292 and then RET-26-5388008 (rows 5 and 1,
    each tied to its own DN line) built a return above 6, and
    guard_over_return refused it. Before that guard existed the same lookup
    silently under- or over-returned.

    The Return Shipment row already knows its exact DN line
    (delivery_note_item), so set each return row from the row that points at
    its dn_detail. before_validate runs ahead of ERPNext's own validate, so
    stock_qty, amounts and totals are worked out from the corrected qty.
    Only touches items that appear on more than one row: one row per item is
    the case codx already gets right."""
    rs = doc.get("custom_return_shipment")
    if not rs or not doc.get("is_return") or doc.docstatus != 0:
        return
    rows = doc.get("items") or []
    seen = {}
    for it in rows:
        seen[it.item_code] = seen.get(it.item_code, 0) + 1
    dup = [it for it in rows if seen[it.item_code] > 1 and it.get("dn_detail")]
    dup_ids = {id(it) for it in dup}
    if not dup:
        return
    counted = {r[0]: float(r[1] or 0) for r in frappe.db.sql(
        """SELECT delivery_note_item, SUM(actual_qty)
           FROM `tabReturn Shipment Item`
           WHERE parent = %s AND delivery_note = %s
             AND IFNULL(delivery_note_item, '') != ''
           GROUP BY delivery_note_item""", (rs, doc.return_against))}
    for it in dup:
        if it.dn_detail in counted:
            it.qty = -abs(counted[it.dn_detail])
    # A DN line the batch counted at 0 must not ride along as a 0-qty row.
    doc.items = [it for it in rows if not (id(it) in dup_ids and not it.qty)]
    for i, it in enumerate(doc.items, 1):
        it.idx = i


def guard_over_return(doc, method=None):
    """A returned piece can only come back as many times as it went out.

    The 2026-09-09 incident: the same return wave was posted twice, so every
    parcel's stock re-entered the book twice while one piece of cloth came
    back. ERPNext did not stop the second wave. This validate hook does:
    for a return Delivery Note with a reference, the CUMULATIVE returned
    quantity per item across every submitted return against that original —
    plus this document — must not exceed what the original delivered."""
    if not doc.get("is_return") or not doc.get("return_against") or doc.docstatus == 2:
        return
    orig = doc.return_against
    delivered = {r[0]: float(r[1] or 0) for r in frappe.db.sql(
        """SELECT item_code, SUM(qty) FROM `tabDelivery Note Item`
           WHERE parent = %s GROUP BY item_code""", (orig,))}
    already = {r[0]: float(r[1] or 0) for r in frappe.db.sql(
        """SELECT dni.item_code, SUM(-dni.qty)
           FROM `tabDelivery Note Item` dni
           JOIN `tabDelivery Note` dn ON dn.name = dni.parent
           WHERE dn.is_return = 1 AND dn.docstatus = 1
             AND dn.return_against = %s AND dn.name != %s
           GROUP BY dni.item_code""", (orig, doc.name or ""))}
    mine = {}
    for it in doc.get("items") or []:
        mine[it.item_code] = mine.get(it.item_code, 0) + abs(float(it.qty or 0))
    for code, q in mine.items():
        total = already.get(code, 0) + q
        limit = delivered.get(code)
        if limit is not None and total > limit + 0.001:
            frappe.throw(
                f"Over-return blocked: {orig} delivered {int(limit)} of {code} "
                f"but {int(already.get(code, 0))} already returned and this "
                f"document adds {int(q)}. A piece can only come back as many "
                "times as it went out.")


@frappe.whitelist()
def return_sheet(name=None):
    """The carrier handover sheet for a receiving batch, parcel by parcel.

    The counterpart of shipping.manifest_sheet, and the missing half of the
    return loop: the floor signs for what the driver brings back, but until now
    it had nothing on paper to sign. A scanned batch lives only on a screen, so
    a short delivery is a memory against the driver's own list.

    Prints for a DRAFT on purpose — that is the moment it is needed, with the
    driver standing there — and says so on the page. `missing` is the count the
    argument is actually about: ordered by the return, not in the van.

    Defaults to today's open batch."""
    _recv_gate()
    if name:
        if not frappe.db.exists("Return Shipment", name):
            frappe.throw("Unknown return batch.")
    else:
        draft = frappe.get_all("Return Shipment",
                               filters={"docstatus": 0,
                                        "posting_date": frappe.utils.nowdate()},
                               order_by="creation desc", limit=1)
        if not draft:
            frappe.throw("No open return batch today.")
        name = draft[0].name
    doc = frappe.get_doc("Return Shipment", name)

    # One row per PARCEL (the unit the driver hands over), its lines beneath.
    parcels, order = {}, []
    for it in doc.items:
        key = it.awb or it.delivery_note or "—"
        if key not in parcels:
            order.append(key)
            parcels[key] = {"awb": it.awb or "", "dn": it.delivery_note or "",
                            "order": "", "customer": "", "city": "",
                            "lines": [], "ordered": 0, "actual": 0, "missing": 0,
                            "value": 0.0}
        p = parcels[key]
        o_qty, a_qty = int(it.ordered_qty or 0), int(it.actual_qty or 0)
        p["lines"].append({
            "sku": it.sku or it.item_code or "",
            "name": (it.item_name or it.item_code or "")[:60],
            "ordered": o_qty, "actual": a_qty,
            "missing": max(0, o_qty - a_qty)})
        p["ordered"] += o_qty
        p["actual"] += a_qty
        p["missing"] += max(0, o_qty - a_qty)
        p["value"] += float(it.item_rate or 0) * a_qty

    # Customer/city per parcel, from the delivery note's order. One pass.
    dns = [p["dn"] for p in parcels.values() if p["dn"]]
    if dns:
        for r in frappe.db.sql(
                """SELECT dni.parent dn, MAX(dni.against_sales_order) so_name
                   FROM `tabDelivery Note Item` dni
                   WHERE dni.parent IN %s GROUP BY dni.parent""",
                (tuple(dns),), as_dict=True):
            so = frappe.db.get_value(
                "Sales Order", r.so_name,
                ["customer_name", "custom_shipping_city"], as_dict=True) or {}
            for p in parcels.values():
                if p["dn"] == r.dn:
                    p["order"] = r.so_name or ""
                    p["customer"] = so.get("customer_name") or ""
                    p["city"] = (so.get("custom_shipping_city") or "").strip().title()

    rows = [parcels[k] for k in order]
    return {
        "batch": doc.name,
        "date": str(doc.posting_date or "")[:10],
        "status": "submitted" if doc.docstatus == 1 else "draft",
        "carrier": (doc.shipping_company or "cathedis").upper(),
        "parcels": len(rows),
        "ordered": sum(r["ordered"] for r in rows),
        "actual": sum(r["actual"] for r in rows),
        "missing": sum(r["missing"] for r in rows),
        "value": round(sum(r["value"] for r in rows), 2),
        "rows": rows,
    }


@frappe.whitelist()
def shipments(days=30, q="", limit=30, offset=0, only_short=0):
    """The Return Shipments board — every receiving batch, newest first.

    The batches existed as a tab inside the returns workspace, which is where a
    document with its own money, its own shortages and its own paper trail goes
    to be overlooked. `only_short` is the filter the whole screen is for: the
    batches where what came back did not match what was expected."""
    _recv_gate()
    days = min(max(int(days or 30), 1), 365)
    limit = min(max(int(limit or 30), 1), 100)
    offset = max(int(offset or 0), 0)
    vals = {"days": days, "limit": limit, "offset": offset}
    conds = ["rs.posting_date >= DATE_SUB(CURDATE(), INTERVAL %(days)s DAY)"]
    if int(only_short or 0):
        conds.append("rs.total_missing_qty > 0")
    if q and str(q).strip():
        vals["q"] = f"%{str(q).strip()}%"
        conds.append("""(rs.name LIKE %(q)s OR rs.owner LIKE %(q)s
                         OR EXISTS (SELECT 1 FROM `tabReturn Shipment Item` ri
                                    WHERE ri.parent = rs.name
                                      AND (ri.awb LIKE %(q)s OR ri.sku LIKE %(q)s)))""")
    where = " AND ".join(conds)

    k = frappe.db.sql(
        f"""SELECT COUNT(*) batches,
                   COALESCE(SUM(rs.total_orders), 0) orders,
                   COALESCE(SUM(rs.total_actual_qty), 0) units,
                   COALESCE(SUM(rs.total_missing_qty), 0) missing,
                   SUM(rs.total_missing_qty > 0) shortBatches,
                   SUM(rs.docstatus = 0) openDrafts
            FROM `tabReturn Shipment` rs WHERE {where}""", vals, as_dict=True)[0]
    total = frappe.db.sql(
        f"SELECT COUNT(*) FROM `tabReturn Shipment` rs WHERE {where}", vals)[0][0]
    rows = frappe.db.sql(
        f"""SELECT rs.name, rs.posting_date, rs.docstatus, rs.status, rs.owner,
                   rs.total_orders, rs.total_ordered_qty, rs.total_actual_qty,
                   rs.total_missing_qty, rs.return_percentage,
                   rs.sales_returns_created, rs.shipping_company,
                   (SELECT COUNT(DISTINCT COALESCE(NULLIF(ri.awb,''), ri.delivery_note))
                    FROM `tabReturn Shipment Item` ri WHERE ri.parent = rs.name) parcels
            FROM `tabReturn Shipment` rs WHERE {where}
            ORDER BY rs.posting_date DESC, rs.modified DESC
            LIMIT %(limit)s OFFSET %(offset)s""", vals, as_dict=True)
    return {
        "rows": [{
            "no": r.name, "date": str(r.posting_date or "")[:10],
            "status": "draft" if r.docstatus == 0 else (r.status or "Returned"),
            "draft": r.docstatus == 0,
            "carrier": (r.shipping_company or "cathedis").upper(),
            "owner": (r.owner or "").split("@")[0],
            "parcels": int(r.parcels or 0),
            "orders": int(r.total_orders or 0),
            "ordered": int(r.total_ordered_qty or 0),
            "actual": int(r.total_actual_qty or 0),
            "missing": int(r.total_missing_qty or 0),
            "pct": round(float(r.return_percentage or 0), 1),
            "srCreated": bool(r.sales_returns_created),
        } for r in rows],
        "total": int(total or 0), "days": days,
        "kpis": {
            "batches": int(k.batches or 0), "orders": int(k.orders or 0),
            "units": int(k.units or 0), "missing": int(k.missing or 0),
            "shortBatches": int(k.shortBatches or 0),
            "openDrafts": int(k.openDrafts or 0),
        },
        "serverNow": str(frappe.utils.now_datetime())[:19],
    }
