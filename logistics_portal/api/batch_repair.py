"""Batch Repair — release stale Pick List batch holds.

The forensic chain (2026-08-26, item 47249811374334 @ E5A): the item's SLE
history at the shelf is perfectly consistent with Bin (+5), yet ee's batch-aware
availability said 0. The gap was SEVEN live Outward `Serial and Batch Bundle`
docs belonging to SUBMITTED Pick Lists whose orders had long shipped. A Pick
List submit reserves batches with an Outward bundle; the Delivery Note that ee
creates in the background consumes the stock with a FRESH bundle of its own, so
the Pick List's hold is never released — every shipped batched unit is counted
twice at batch level, forever.

Site-wide at discovery: 21,896 live PL bundles holding −33,836 units; 9,203 of
them (−20,950 units) belonged to fully-delivered pick lists. That is what made
physically-stocked items unpickable (37 items, 444 pending orders touched).

Safety model:
  * Only bundles with ZERO Stock Ledger references are touched — a PL hold never
    posts stock, so releasing it moves NO stock; Bin is untouched by design.
  * Only bundles whose Pick List's orders are ALL fully delivered (or whose PL
    was cancelled/deleted) qualify — active flows keep their holds.
  * Release = the framework's own cancel; falls back to flagging is_cancelled
    when links block it. Each release is audited with a Comment on the PL.
"""

import json

import frappe
from frappe.utils import nowdate
from logistics_portal.api import kv

# A bundle qualifies when: it is a live Outward PL hold, it never touched the
# stock ledger, and its pick list is finished (all orders fully delivered) or
# gone (cancelled/deleted).
_STALE_FROM = """
    FROM `tabSerial and Batch Bundle` sbb
    LEFT JOIN `tabPick List` pl ON pl.name = sbb.voucher_no
    WHERE sbb.voucher_type = 'Pick List' AND sbb.docstatus = 1
      AND sbb.is_cancelled = 0
      AND NOT EXISTS (SELECT 1 FROM `tabStock Ledger Entry` sle
                      WHERE sle.serial_and_batch_bundle = sbb.name
                        AND sle.is_cancelled = 0)
      AND (pl.name IS NULL OR pl.docstatus = 2
           OR (pl.docstatus = 1 AND NOT EXISTS (
                 SELECT 1 FROM `tabPick List Item` pli
                 JOIN `tabSales Order` so ON so.name = pli.sales_order
                 WHERE pli.parent = pl.name
                   AND COALESCE(so.per_delivered, 0) < 100)))
"""


def _gate():
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) != "manager":
        frappe.throw("Only a manager can run batch repair.", frappe.PermissionError)


@frappe.whitelist()
def scan():
    """The evidence: how many stale holds exist, how many units they eat, and
    which stocked items they currently block."""
    _gate()
    stale = frappe.db.sql(
        f"""SELECT COUNT(DISTINCT sbb.name),
                   ROUND(COALESCE(SUM(sbe.qty), 0))
            {_STALE_FROM.replace('WHERE', 'JOIN `tabSerial and Batch Entry` sbe ON sbe.parent = sbb.name WHERE', 1)}""")[0]
    all_holds = frappe.db.sql(
        """SELECT COUNT(DISTINCT sbb.name), ROUND(COALESCE(SUM(sbe.qty), 0))
           FROM `tabSerial and Batch Bundle` sbb
           JOIN `tabSerial and Batch Entry` sbe ON sbe.parent = sbb.name
           WHERE sbb.voucher_type = 'Pick List' AND sbb.docstatus = 1
             AND sbb.is_cancelled = 0""")[0]
    return {
        "staleBundles": int(stale[0] or 0),
        "staleUnits": abs(int(stale[1] or 0)),
        "allHoldBundles": int(all_holds[0] or 0),
        "allHoldUnits": abs(int(all_holds[1] or 0)),
    }


@frappe.whitelist(methods=["POST"])
def release(limit=50):
    """Release up to `limit` stale holds (oldest first). Framework cancel with a
    raw-flag fallback; every release leaves an audit Comment on the pick list.
    Returns what was freed so the manager can verify item availability jumped."""
    _gate()
    limit = min(max(int(limit or 50), 1), 1000)
    names = [r[0] for r in frappe.db.sql(
        f"SELECT DISTINCT sbb.name {_STALE_FROM} ORDER BY sbb.creation LIMIT %s",
        (limit,))]
    if not names:
        return {"released": 0, "unitsFreed": 0, "failed": 0, "items": []}

    released, failed = 0, 0
    items_touched = {}
    for nm in names:
        try:
            doc = frappe.get_doc("Serial and Batch Bundle", nm)
            pl_name = doc.voucher_no
            qty = abs(sum(float(e.qty or 0) for e in (doc.entries or [])))
            for e in (doc.entries or []):
                items_touched[doc.item_code] = items_touched.get(doc.item_code, 0) + abs(float(e.qty or 0))
            try:
                doc.flags.ignore_permissions = True
                doc.cancel()
            except Exception:
                # Links can block a formal cancel; the hold has no SLE (query
                # guard), so flagging it cancelled only affects availability.
                frappe.db.set_value("Serial and Batch Bundle", nm,
                                    {"is_cancelled": 1}, update_modified=False)
            if pl_name and frappe.db.exists("Pick List", pl_name):
                try:
                    frappe.get_doc("Pick List", pl_name).add_comment(
                        "Comment",
                        f"Batch hold {nm} released ({qty:g}u) — orders delivered, "
                        f"hold was double-counting batch stock · by {frappe.session.user}")
                except Exception:
                    pass
            released += 1
        except Exception:
            failed += 1
            frappe.log_error(frappe.get_traceback(), "batch_repair.release")
    frappe.db.commit()

    # The availability caches these holds poisoned.
    cache = frappe.cache()
    for it in items_touched:
        cache.delete_value(f"lp_bt_{it}")
    for k in ("lp_pick_avail", "lp_board_summary", "lp_problem_radar"):
        cache.delete_value(k)

    top = sorted(items_touched.items(), key=lambda x: -x[1])[:10]
    return {"released": released, "failed": failed,
            "unitsFreed": round(sum(items_touched.values())),
            "items": [{"itemCode": k, "units": round(v)} for k, v in top]}


# ── The SRE sibling (found 2026-08-28, item 45779760283902): the sales flow
# flips custom_sales_status to Cancelled WITHOUT cancelling the Sales Order
# document, so ERPNext never releases its Stock Reservation Entries. Measured:
# 497 live SREs on Cancelled orders holding 539 units across 212 items — each
# one a false-OOS in the pick pool (the pool subtracts every active SRE).
#
# Widened 2026-11-16 to orders the Desk CLOSED (status Closed) — closing does
# not release a reservation either, and that was most of what blocked
# PL-57236: 11 of 15 units of MCH09045 on PLT held by ten dead orders.
_SRE_STALE = """
    FROM `tabStock Reservation Entry` sre
    JOIN `tabSales Order` so ON so.name = sre.voucher_no
    WHERE sre.docstatus = 1
      AND sre.status IN ('Reserved', 'Partially Reserved', 'Partially Delivered')
      AND (so.custom_sales_status IN ('Cancelled', 'Duplicated')
           OR so.status IN ('Closed', 'Cancelled') OR so.docstatus = 2)
"""


def _release(names, why):
    """Cancel these reservations with the framework's own cancel (ERPNext
    keeps Bin.reserved_stock right), one Comment per order. Never raises."""
    released, failed, items = 0, 0, {}
    for nm in names:
        try:
            doc = frappe.get_doc("Stock Reservation Entry", nm)
            if doc.docstatus != 1:
                continue
            qty = float(doc.reserved_qty or 0) - float(doc.delivered_qty or 0)
            doc.flags.ignore_permissions = True
            doc.cancel()
            items[doc.item_code] = items.get(doc.item_code, 0) + qty
            if doc.voucher_no and frappe.db.exists("Sales Order", doc.voucher_no):
                try:
                    frappe.get_doc("Sales Order", doc.voucher_no).add_comment(
                        "Comment", f"Stock reservation {nm} released ({qty:g} × {doc.item_code} in "
                                   f"{doc.warehouse}) — {why} · by {frappe.session.user}")
                except Exception:
                    pass
            released += 1
        except Exception:
            failed += 1
            frappe.log_error(frappe.get_traceback()[:2000], f"batch_repair release {nm}")
    if released:
        cache = frappe.cache()
        for k in ("lp_pick_avail", "lp_board_summary", "lp_problem_radar"):
            cache.delete_value(k)
    return released, failed, items


def release_on_order_end(doc, method=None):
    """Sales Order hook (on_update_after_submit, on_cancel): the moment an
    order is cancelled, duplicated or closed, its reservations go back to
    the pool — they hold nothing a dead order will ever ship. Before this
    they stayed until someone ran Batch Repair (123 reservations, 133 units,
    82 items on 2026-11-16) and every one was a false out-of-stock."""
    try:
        dead = (doc.docstatus == 2 or doc.get("status") in ("Closed", "Cancelled")
                or doc.get("custom_sales_status") in ("Cancelled", "Duplicated"))
        if not dead:
            return
        names = [r[0] for r in frappe.db.sql(
            f"SELECT sre.name {_SRE_STALE} AND sre.voucher_no = %s", (doc.name,))]
        if names:
            _release(names, "the order is cancelled or closed")
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000], f"release_on_order_end {doc.name}")


def sweep_stale_reservations():
    """Scheduler, every 15 min: the paths no hook sees — the WhatsApp flow
    and the sales screens write custom_sales_status with db_set, and the
    Desk's Close button sets status without a save — so nothing stays held
    by a dead order for more than a quarter of an hour."""
    names = [r[0] for r in frappe.db.sql(
        f"SELECT sre.name {_SRE_STALE} ORDER BY sre.creation LIMIT 300")]
    if names:
        _release(names, "the order is cancelled or closed (scheduled sweep)")
        frappe.db.commit()


@frappe.whitelist()
def sre_scan():
    """The evidence: reservations still alive on orders sales already killed."""
    _gate()
    tot = frappe.db.sql(
        f"""SELECT COUNT(*), COALESCE(SUM(sre.reserved_qty - sre.delivered_qty), 0),
                   COUNT(DISTINCT sre.item_code) {_SRE_STALE}""")[0]
    sample = frappe.db.sql(
        f"""SELECT sre.item_code, sre.voucher_no,
                   (sre.reserved_qty - sre.delivered_qty), DATE(sre.creation)
            {_SRE_STALE} ORDER BY sre.creation LIMIT 12""")
    return {
        "staleRes": int(tot[0] or 0),
        "staleResUnits": round(float(tot[1] or 0)),
        "staleResItems": int(tot[2] or 0),
        "sample": [{"item": r[0], "order": r[1], "qty": round(float(r[2] or 0)),
                    "since": str(r[3])} for r in sample],
    }


@frappe.whitelist(methods=["POST"])
def sre_release(limit=50):
    """Cancel up to `limit` stale reservations (oldest first) — the framework's
    own cancel, so ERPNext updates Bin.reserved_qty itself. Audited with a
    Comment on each order."""
    _gate()
    limit = min(max(int(limit or 50), 1), 1000)
    names = [r[0] for r in frappe.db.sql(
        f"SELECT sre.name {_SRE_STALE} ORDER BY sre.creation LIMIT %s", (limit,))]
    if not names:
        return {"released": 0, "unitsFreed": 0, "failed": 0, "items": []}
    released, failed, items_touched = _release(
        names, "the order is cancelled or closed, the reservation was blocking live orders")
    frappe.db.commit()
    top = sorted(items_touched.items(), key=lambda x: -x[1])[:10]
    return {"released": released, "failed": failed,
            "unitsFreed": round(sum(items_touched.values())),
            "items": [{"itemCode": k, "units": round(v)} for k, v in top]}


@frappe.whitelist()
def probe(item_code):
    """Before/after check for one item: Bin on shelves vs ee's batch-aware
    availability — after a release the two should converge."""
    _gate()
    item_code = (item_code or "").strip()
    binq = frappe.db.sql(
        """SELECT ROUND(COALESCE(SUM(GREATEST(actual_qty - reserved_qty, 0)), 0))
           FROM `tabBin`
           WHERE item_code = %s
             AND warehouse REGEXP '^[A-Z][0-9]{1,2}[A-Z]?[.]? - JM$'""",
        (item_code,))[0][0]
    try:
        resolver = frappe.get_attr(
            "ecommerce_integrations.overrides.pick_list.get_available_item_locations")
        locs = resolver(item_code, [], 1000000.0, "Justyol Morocco")
        ee = sum(float(l.get("qty") or 0) for l in (locs or []))
    except Exception:
        ee = 0
    return {"itemCode": item_code, "shelfBin": int(binq or 0), "eeAvailable": round(ee)}


# ---------------------------------------------------------------------------
# Radar — the hold count is not a one-off mess, it grows with every parcel.
# ---------------------------------------------------------------------------
_RADAR_KEY = "lp_batch_hold_radar"


def _hold_totals():
    """What the stale pick-list batch holds add up to, right now.

    The disease, traced 2026-09-02 on one item's full batch history: a pick
    list takes a batch hold, the delivery note that ships the piece deducts
    the SAME batch again, and the pick list's hold is never released. Every
    shipped unit is therefore subtracted TWICE from the batch sub-ledger and
    once from the Bin. The Bin stays right; the batch ledger drifts negative
    until ERPNext's batch-aware resolver refuses to allocate, and the item
    reads out of stock with the piece sitting on the shelf.

    Measured that day: 12,694 hold entries over 2,124 already-submitted pick
    lists, 930 items, 12,887 units still deducted.

    It does NOT leak on every shipment — I assumed that before measuring and
    it is wrong. Over six months, 871 of 10,221 submitted pick lists left a
    hold behind: about 9%, and only one to three new entries a day lately. So
    the bulk is a historical backlog to clear once, with a slow drip on top.
    That is still worth a radar — a slow leak is the kind nobody notices until
    an order stops — but it is not an emergency, and the alert only fires when
    the number actually moves.
    """
    r = frappe.db.sql(
        """SELECT COUNT(*) entries,
                  COUNT(DISTINCT sbb.voucher_no) picklists,
                  COUNT(DISTINCT sbb.item_code) items,
                  COALESCE(-SUM(sabe.qty), 0) units
           FROM `tabSerial and Batch Bundle` sbb
           JOIN `tabSerial and Batch Entry` sabe ON sabe.parent = sbb.name
           JOIN `tabPick List` p ON p.name = sbb.voucher_no
           WHERE sbb.voucher_type = 'Pick List' AND sbb.docstatus = 1
             AND p.docstatus = 1 AND sabe.qty < 0""", as_dict=True)[0]
    return {"entries": int(r.entries or 0), "picklists": int(r.picklists or 0),
            "items": int(r.get("items") or 0), "units": int(r.units or 0)}


def _radar_history():
    raw = frappe.db.get_default(_RADAR_KEY)
    if not raw:
        return []
    try:
        v = json.loads(raw)
        return v if isinstance(v, list) else []
    except Exception:
        return []


@frappe.whitelist()
def hold_radar():
    """Today's hold total, and how it has moved. Read-only."""
    _gate()
    now = _hold_totals()
    hist = _radar_history()
    prev = None
    for h in reversed(hist):
        if h.get("date") != nowdate():
            prev = h
            break
    delta = None
    if prev:
        delta = {k: now[k] - int(prev.get(k) or 0)
                 for k in ("entries", "picklists", "items", "units")}
        delta["since"] = prev.get("date")
    return {"now": now, "history": hist[-30:], "delta": delta}


def snapshot_batch_holds():
    """Scheduled daily: record the total and say so when it grows.

    A number that only appears when somebody goes looking is a number nobody
    looks at. One line a day, and an alert only when today is worse than the
    last reading — a flat day is the normal, healthy case here.
    """
    try:
        now = _hold_totals()
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000],
                         "logistics_portal.batch_repair.snapshot")
        return
    hist = [h for h in _radar_history() if h.get("date") != nowdate()]
    prev = hist[-1] if hist else None
    hist.append({"date": nowdate(), **now})
    kv.set_default(_RADAR_KEY, json.dumps(hist[-120:]))
    frappe.db.commit()

    if not prev:
        return
    grew = now["units"] - int(prev.get("units") or 0)
    if grew <= 0:
        return
    from logistics_portal.api.audit import _emit
    _emit({
        "severity": "warning",
        # The date keeps the dedup key rolling daily instead of muting forever.
        "title": (f"Batch holds grew by {grew} units "
                  f"(now {now['units']} on {now['picklists']} shipped pick "
                  f"lists) ({nowdate()})"),
        "detail": ("A pick list's batch hold is not released when the "
                   "delivery note ships, so that unit is deducted twice from "
                   "the batch ledger and the item reads out of stock with the "
                   "piece on the shelf. It happens on roughly 9% of pick "
                   "lists. Batch Repair releases the dead holds; the leak "
                   "itself lives in the pick-list app."),
        "audience": "manager",
    })


# ── Ledger-chain repair ─────────────────────────────────────────────────────
# Found 2026-09-10 from a restock that refused to move a piece the Bin said
# was there. Three answers to "how many are in the Return Zone" for one item:
# the SLE SUM said 2, the Bin said 1, and the running-balance chain
# (qty_after_transaction — the number ERPNext's negative-stock validation
# actually reads) said 0. Two return receipts had posted one minute apart and
# the second wrote "after = 0" on a +1 — a posting race snapped the chain.
# Measured across the Return Zone: 754 of 3,617 items disagree with
# themselves, 749 with the chain BELOW the sum, which refuses every move of
# stock that physically exists. ERPNext's own cure is Repost Item Valuation:
# it rebuilds the chain and the Bin from the vouchers. This bench creates
# those repost jobs — scan first, repair with limit=1, verify, then the rest.


@frappe.whitelist()
def ledger_chain_scan(warehouse="Return Zone - JM"):
    """Items whose ledger disagrees with itself in one warehouse:
    SUM(actual_qty) vs the chain tail vs the Bin. Read-only."""
    _gate()
    rows = frappe.db.sql("""
        SELECT sle.item_code,
               SUM(sle.actual_qty) AS s,
               SUBSTRING_INDEX(GROUP_CONCAT(sle.qty_after_transaction
                   ORDER BY sle.posting_date DESC, sle.posting_time DESC,
                            sle.creation DESC), ',', 1) AS tail,
               COALESCE(b.actual_qty, 0) AS bin_q,
               MIN(sle.posting_date) AS first_d
        FROM `tabStock Ledger Entry` sle
        LEFT JOIN `tabBin` b ON b.item_code = sle.item_code
                             AND b.warehouse = sle.warehouse
        WHERE sle.warehouse = %s AND sle.is_cancelled = 0
        GROUP BY sle.item_code, b.actual_qty""", (warehouse,), as_dict=True)
    names = {}
    broken = []
    for r in rows:
        s, tail, bq = float(r.s or 0), float(r.tail or 0), float(r.bin_q or 0)
        # Broken = the CHAIN disagrees with the BIN — the only mismatch that
        # refuses a move (validation reads the chain, the screen shows the
        # Bin). SUM(actual_qty) was originally part of this test and it was
        # WRONG: a Stock Reconciliation row carries actual_qty=0 while
        # setting qty_after_transaction to an absolute count, so the additive
        # relationship breaks legitimately at every reco and never recovers.
        # Verified 2026-09-11 on prod: the sum-based test held "726 broken"
        # forever (every repaired item still flagged), while the chain-vs-bin
        # test showed the warehouse fully healed. sum stays in the row as
        # context only.
        if abs(tail - bq) > 0.001:
            broken.append({"item": r.item_code, "sum": s, "chain": tail,
                           "bin": bq, "firstDate": str(r.first_d or "")[:10],
                           "gap": round(abs(tail - bq), 1)})
    if broken:
        for r in frappe.db.sql(
                """SELECT name, item_name, custom_sku FROM `tabItem`
                   WHERE name IN %s""",
                (tuple(x["item"] for x in broken),), as_dict=True):
            names[r.name] = (r.item_name or r.name, r.custom_sku or "")
    for x in broken:
        x["name"], x["sku"] = names.get(x["item"], (x["item"], ""))
    broken.sort(key=lambda x: -x["gap"])
    # An open repost already covers a pair — show it so repair isn't doubled.
    open_riv = {r[0] for r in frappe.db.sql(
        """SELECT item_code FROM `tabRepost Item Valuation`
           WHERE warehouse = %s AND docstatus = 1
             AND status IN ('Queued', 'In Progress')""", (warehouse,))}
    for x in broken:
        x["queued"] = x["item"] in open_riv
    return {"warehouse": warehouse, "scanned": len(rows),
            "broken": len(broken), "rows": broken[:300],
            "alreadyQueued": len(open_riv)}


@frappe.whitelist(methods=["POST"])
def ledger_chain_repair(warehouse="Return Zone - JM", limit=1):
    """Queue Repost Item Valuation for the worst N broken pairs. The repost
    scheduler does the actual rebuild in the background; this only files the
    jobs — idempotent, skips pairs already queued. Start with limit=1."""
    _gate()
    limit = min(max(int(limit or 1), 1), 100)
    scan = ledger_chain_scan(warehouse)
    made, skipped = [], 0
    for x in scan["rows"]:
        if len(made) >= limit:
            break
        if x["queued"]:
            skipped += 1
            continue
        try:
            riv = frappe.get_doc({
                "doctype": "Repost Item Valuation",
                "based_on": "Item and Warehouse",
                "item_code": x["item"],
                "warehouse": warehouse,
                # From the pair's FIRST movement, so the whole chain is
                # rebuilt, not just the tail.
                "posting_date": x["firstDate"] or frappe.utils.nowdate(),
                "posting_time": "00:00:00",
                "allow_negative_stock": 1,
            })
            riv.flags.ignore_permissions = True
            riv.insert(ignore_permissions=True)
            riv.submit()
            made.append({"item": x["item"], "sku": x["sku"], "riv": riv.name})
        except Exception:
            frappe.log_error(frappe.get_traceback()[:2000],
                             f"ledger_chain_repair {x['item']}")
    frappe.db.commit()
    return {"ok": True, "queued": made, "skippedAlreadyQueued": skipped,
            "note": "Reposts run in the background scheduler; re-scan in a "
                    "few minutes to watch the broken count fall."}


# ---------------------------------------------------------------------------
# Orders ERPNext counts as fully picked that are on no pick list.
#
# frappe.copy_doc takes ignore_no_copy=True by default ("No_copy fields also
# get copied"), so a reship inherits the ORIGINAL parcel's per_picked and
# picked_qty and is born at 100%. ERPNext's validate_sales_order_percentage
# then refuses any pick list containing it — the whole list, naming only an
# item — so one such order destroys the batch a dispatcher just built, and the
# order itself can never be picked. The copy is fixed at source; this clears
# the ones already written.
#
# The fence is deliberately tight. Zeroing a fulfilment counter on an order
# that really WAS picked would let the floor pick it a second time, so this
# touches only orders that are still waiting at the start of the journey:
# Pending, on no live list, nothing delivered, and no Delivery Note anywhere.
# Reships already at Label Generated are NOT in scope — they are moving, and
# their counters are not blocking anything.
# ---------------------------------------------------------------------------
_PICKED_STUCK = """
    FROM `tabSales Order` so
    WHERE so.docstatus = 1
      AND so.custom_sales_status = 'Confirmed'
      AND COALESCE(so.custom_logistics_status, '') IN ('', 'Pending')
      AND so.per_picked >= 100
      AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` pli
                      JOIN `tabPick List` p ON p.name = pli.parent AND p.docstatus < 2
                      WHERE pli.sales_order = so.name)
      AND NOT EXISTS (SELECT 1 FROM `tabSales Order Item` si
                      WHERE si.parent = so.name AND COALESCE(si.delivered_qty, 0) > 0)
      AND NOT EXISTS (SELECT 1 FROM `tabDelivery Note Item` dni
                      JOIN `tabDelivery Note` dn ON dn.name = dni.parent AND dn.docstatus < 2
                      WHERE dni.against_sales_order = so.name)
"""


@frappe.whitelist()
def picked_scan():
    """The evidence: orders the pick list will refuse, that nothing has picked."""
    _gate()
    tot = frappe.db.sql(
        f"SELECT COUNT(*), COALESCE(SUM(so.grand_total), 0) {_PICKED_STUCK}")[0]
    sample = frappe.db.sql(
        f"""SELECT so.name, so.per_picked, so.grand_total, DATE(so.creation),
                   COALESCE(so.custom_shipping_city, '')
            {_PICKED_STUCK} ORDER BY so.creation LIMIT 20""")
    return {
        "stuck": int(tot[0] or 0),
        "mad": round(float(tot[1] or 0), 2),
        "sample": [{"order": r[0], "perPicked": round(float(r[1] or 0)),
                    "mad": round(float(r[2] or 0), 2), "since": str(r[3]),
                    "city": (r[4] or "").title()} for r in sample],
    }


@frappe.whitelist(methods=["POST"])
def picked_reset(limit=50):
    """Zero picked_qty / per_picked on up to `limit` of them (oldest first).

    Direct SQL: the orders are submitted, so a save() is not available, and
    ERPNext recomputes per_picked from the rows on the next pick anyway. Each
    order gets a Comment, because a counter that changes with no trail is how
    the next person loses a day."""
    _gate()
    limit = min(max(int(limit or 50), 1), 500)
    names = [r[0] for r in frappe.db.sql(
        f"SELECT so.name {_PICKED_STUCK} ORDER BY so.creation LIMIT %s", (limit,))]
    if not names:
        return {"reset": 0, "failed": 0, "orders": []}
    done, failed = [], 0
    for nm in names:
        try:
            frappe.db.sql(
                """UPDATE `tabSales Order Item`
                      SET picked_qty = 0, stock_reserved_qty = 0
                    WHERE parent = %s""", (nm,))
            frappe.db.sql(
                "UPDATE `tabSales Order` SET per_picked = 0 WHERE name = %s", (nm,))
            try:
                frappe.get_doc("Sales Order", nm).add_comment(
                    "Comment",
                    "Pick counters reset: the order was copied from one that had "
                    "already shipped, so ERPNext counted it fully picked and "
                    "refused every pick list it was put on. Nothing was ever "
                    f"picked for it · by {frappe.session.user}")
            except Exception:
                pass
            done.append(nm)
        except Exception:
            failed += 1
            frappe.log_error(frappe.get_traceback(), "batch_repair.picked_reset")
    frappe.db.commit()
    cache = frappe.cache()
    for k in ("lp_pick_avail", "lp_board_summary", "lp_consolidation"):
        cache.delete_value(k)
    cache.delete_keys("lp_suggest")
    return {"reset": len(done), "failed": failed, "orders": done[:20]}
