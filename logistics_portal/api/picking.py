"""Picking: capture enforcement, picker queue, scan-to-complete, assignment."""

import frappe
from frappe.utils import flt
from logistics_portal.api import kv


# ---------------------------------------------------------------------------
# Document events (registered in hooks.py)
# ---------------------------------------------------------------------------
def enforce_picker_on_submit(doc, method=None):
    """Capture enforcement — no Pick List is submitted without an assigned picker.
    Closes the 34% coverage gap so performance/SLA are real. No-op on sites where
    the field isn't installed yet, so it never blocks unrelated submissions."""
    if not frappe.get_meta("Pick List").has_field("custom_assigned_picker"):
        return
    if not doc.get("custom_assigned_picker"):
        frappe.throw("Assign a picker before submitting this Pick List.")


def sync_pick_progress(doc, method=None):
    """Keep the rollup fields on Pick List in sync (items count, total qty)."""
    try:
        items = doc.get("locations") or []
        doc.db_set("custom_items_count", len(items), update_modified=False)
        doc.db_set(
            "custom_total_quantity",
            sum(flt(i.get("qty")) for i in items),
            update_modified=False,
        )
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.sync_pick_progress")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def live_pick_list(order):
    """(name, fully_picked) for a live pick list holding this order, else None.

    An order already on a list has LEFT the pool the urgent flag reorders
    (_POOL_WHERE excludes it), and the sort wall only shows SUBMITTED lists —
    so between those two states the flag is read by nobody. Whether the list
    is finished decides who to chase, which is why it comes back too."""
    r = frappe.db.sql(
        """SELECT p.name,
                  NOT EXISTS (SELECT 1 FROM `tabPick List Item` x
                              WHERE x.parent = p.name
                                AND COALESCE(x.picked_qty, 0) < x.qty) AS done
           FROM `tabPick List Item` pli
           JOIN `tabPick List` p ON p.name = pli.parent AND p.docstatus < 2
           WHERE pli.sales_order = %s
           ORDER BY p.creation DESC LIMIT 1""", (order,), as_dict=True)
    return (r[0].name, bool(r[0].done)) if r else None


def _urgent_col():
    """`custom_urgent_at`, or a literal NULL on a site that has not migrated
    yet. The pool query runs on every batch build and must not be the thing
    that breaks between a deploy and its migrate."""
    try:
        if frappe.get_meta("Sales Order").has_field("custom_urgent_at"):
            return "so.custom_urgent_at"
    except Exception:
        pass
    return "NULL"


def is_stopped(order):
    """True when this order must not move: cancelled by any route, or a live
    stop request against it. Every station that pushes a parcel one step
    further asks this — the scan, the pack finish, the label repair. One of
    them missing the check is all it takes for a cancelled box to reach a
    driver, which is how thirteen September orders shipped."""
    from logistics_portal.api.stop import stopped_sql
    row = frappe.db.sql(
        f"SELECT {stopped_sql('s')} FROM `tabSales Order` s WHERE s.name = %s",
        (order,))
    return bool(row and int(row[0][0] or 0))


def _resolve_order_name(order):
    """Return the real Sales Order name for a scanned/typed reference.

    Production SO names carry the '#' as part of the name (e.g. '#248774'),
    alongside plain series names (J-001317, SAL-ORD-...). We must not blindly
    strip '#' — try the raw value, the stripped value, and the '#'-prefixed
    value, and return whichever actually exists."""
    raw = (order or "").strip()
    stripped = raw.lstrip("#")
    for cand in (raw, stripped, "#" + stripped):
        if cand and frappe.db.exists("Sales Order", cand):
            return cand
    return None


# ---------------------------------------------------------------------------
# Whitelisted API
# ---------------------------------------------------------------------------
def _pl_life(names):
    """The pick list's LIFE STORY — picked / sorted / printed / shipped — for
    a batch of lists in two grouped reads. Ahmed 2026-09-11: the list must
    tell its whole story everywhere it appears, so the picker sees their
    scan land, the sorter sees what is left, and a parcel stuck between
    printed and shipped stops being invisible.

    Units for the floor stages (picked/sorted count pieces), orders for the
    paper stages (printed/shipped count parcels)."""
    names = [n for n in (names or []) if n]
    if not names:
        return {}
    out = {}
    for r in frappe.db.sql(
            """SELECT pli.parent, SUM(pli.qty) units,
                      SUM(LEAST(COALESCE(pli.custom_scanned_qty, pli.picked_qty, 0), pli.qty)) picked,
                      SUM(LEAST(COALESCE(pli.custom_sorted_qty, 0), pli.qty)) sorted_u
               FROM `tabPick List Item` pli
               WHERE pli.parent IN %s GROUP BY pli.parent""",
            (tuple(names),), as_dict=True):
        out[r.parent] = {"units": int(r.units or 0),
                         "picked": int(r.picked or 0),
                         "sorted": int(r.sorted_u or 0),
                         "orders": 0, "printed": 0, "shipped": 0}
    for r in frappe.db.sql(
            """SELECT pli.parent,
                      COUNT(DISTINCT pli.sales_order) orders,
                      COUNT(DISTINCT CASE WHEN so.custom_logistics_status
                              IN ('Label Printed', 'Shipped')
                            THEN pli.sales_order END) printed,
                      COUNT(DISTINCT CASE WHEN so.custom_logistics_status = 'Shipped'
                            THEN pli.sales_order END) shipped
               FROM `tabPick List Item` pli
               LEFT JOIN `tabSales Order` so ON so.name = pli.sales_order
               WHERE pli.parent IN %s AND pli.sales_order IS NOT NULL
               GROUP BY pli.parent""",
            (tuple(names),), as_dict=True):
        o = out.setdefault(r.parent, {"units": 0, "picked": 0, "sorted": 0})
        o["orders"] = int(r.orders or 0)
        o["printed"] = int(r.printed or 0)
        o["shipped"] = int(r.shipped or 0)
    return out


@frappe.whitelist()
def pl_life(pick_list):
    """One list's life story — for screens that hold a single list open."""
    life = _pl_life([(pick_list or "").strip()])
    return life.get((pick_list or "").strip()) or {}


@frappe.whitelist()
def my_queue(user=None):
    """The picker's actionable queue: DRAFT pick lists assigned to them (by the
    dispatcher or the autopilot) or created by them. Oldest first — matching the
    cutoff-first batching order."""
    user = user or frappe.session.user
    try:
        pls = frappe.db.sql(
            """SELECT pl.name, pl.custom_items_count AS items_cnt,
                      pl.custom_total_quantity AS qty, pl.creation,
                      (SELECT COUNT(DISTINCT pli.sales_order) FROM `tabPick List Item` pli
                       WHERE pli.parent = pl.name) AS orders,
                      (SELECT MAX(pli.sales_order) FROM `tabPick List Item` pli
                       WHERE pli.parent = pl.name) AS so_one,
                      (SELECT MAX(so.customer_name) FROM `tabPick List Item` pli
                       LEFT JOIN `tabSales Order` so ON so.name = pli.sales_order
                       WHERE pli.parent = pl.name) AS customer,
                      (SELECT COUNT(DISTINCT pli.sales_order) FROM `tabPick List Item` pli
                       JOIN `tabSales Order` so ON so.name = pli.sales_order
                       WHERE pli.parent = pl.name
                         AND {URGENT} IS NOT NULL) AS urgent
               FROM `tabPick List` pl
               WHERE pl.docstatus = 0
                 AND (pl.custom_assigned_picker = %(u)s OR pl.owner = %(u)s)
               ORDER BY pl.creation
               LIMIT 50""".replace("{URGENT}", _urgent_col()),
            {"u": user}, as_dict=True)
        life = _pl_life([pl.name for pl in pls])
        out = []
        for pl in pls:
            orders = int(pl.orders or 0)
            out.append({
                "life": life.get(pl.name),
                "name": pl.so_one if orders == 1 and pl.so_one else pl.name,
                "pick_list": pl.name,
                "customer": (pl.customer or "") if orders == 1 else f"Combined · {orders} orders",
                "channel": "",
                "items": int(pl.items_cnt or 0),
                "qty": int(pl.qty or 0),
                "orders": orders,
                "total": 0,
                "stage": "Pending",
                "sla": "On Track",
                "urgent": int(pl.urgent or 0),
                "created": str(pl.creation)[:16],
            })
        # A priority nobody re-orders for is a note, not a priority. Urgent
        # lists climb to the top; inside each group the cutoff-first order
        # (oldest list first) is untouched, so the batching rule still holds.
        out.sort(key=lambda x: (not x["urgent"], x["created"]))
        return out
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.my_queue")
        return []


@frappe.whitelist()
def pick_items(order):
    """The walk-ordered pick sheet for a Pick List (or an order's PL): lines
    sorted by warehouse so the picker never backtracks, with the destination
    order per line so mono-SKU batches can be labelled straight off the list."""
    try:
        pl = frappe.db.get_value(
            "Pick List", {"name": order}, "name"
        ) or _pick_list_for_order(order)
        if not pl:
            return []
        rows = frappe.db.sql(
            """SELECT COALESCE(NULLIF(pli.item_name,''), pli.item_code) AS name,
                      pli.item_code AS sku, pli.qty, pli.picked_qty,
                      pli.warehouse AS bin, pli.sales_order AS so,
                      so.customer_name AS customer, it.image
               FROM `tabPick List Item` pli
               LEFT JOIN `tabSales Order` so ON so.name = pli.sales_order
               LEFT JOIN `tabItem` it ON it.name = pli.item_code
               WHERE pli.parent = %(pl)s
               ORDER BY pli.warehouse, pli.idx""",
            {"pl": pl}, as_dict=True)
        return [{
            "name": r.name, "sku": r.sku, "qty": int(r.qty or 0),
            "bin": r.bin or "—", "so": r.so or "", "customer": r.customer or "",
            "image": r.image or "", "picked": 0,
        } for r in rows]
    except Exception:
        return []


@frappe.whitelist()
def resolve_scan(code, warehouse=None):
    """Map a scanned code to an item. The PDA reads the label, which carries the
    SKU (or a barcode alias of it) — item_code (the Shopify variant id) is never
    on a label. Priority: exact custom_sku → Item Barcode → item_code.

    One SKU can belong to SEVERAL item codes (the catalog's duplicate-item
    problem: same physical product imported twice). Picking an arbitrary twin
    made the portal say "no stock" while the piece sat on the shelf under the
    other code, so when a SKU is ambiguous the twin holding stock wins —
    in `warehouse` when one is named, anywhere otherwise.
    Returns {itemCode, sku, name} or {} if nothing matches."""
    code = (code or "").strip()
    if not code:
        return {}
    twins = frappe.db.sql(
        """SELECT name, custom_sku, item_name FROM `tabItem`
           WHERE custom_sku = %s AND COALESCE(disabled, 0) = 0
           ORDER BY modified DESC LIMIT 10""", (code,), as_dict=True)
    it = None
    ambiguous = None
    if len(twins) > 1:
        codes = tuple(t.name for t in twins)
        if warehouse:
            best = frappe.db.sql(
                """SELECT item_code FROM `tabBin`
                   WHERE item_code IN %s AND warehouse = %s AND actual_qty > 0
                   ORDER BY actual_qty DESC LIMIT 1""", (codes, warehouse))
        else:
            best = frappe.db.sql(
                """SELECT item_code FROM `tabBin`
                   WHERE item_code IN %s AND actual_qty > 0
                   ORDER BY actual_qty DESC LIMIT 1""", (codes,))
        if best:
            it = next((t for t in twins if t.name == best[0][0]), None)
        # "Most stock wins" only decides when there IS a winner. Eighteen
        # products share SKU PH10002 — bordo, siyah, indigo, füme, grey, in
        # two sizes — and when two of them each hold ONE piece in the Return
        # Zone the ORDER BY has nothing to sort on: the scan silently picked
        # a colour. The operator scanned the black poncho and the bordeaux one
        # was put away (measured on prod, 2026-09-01). Ambiguity must reach the
        # human, not be guessed at.
        holders = frappe.db.sql(
            """SELECT item_code, SUM(actual_qty) q FROM `tabBin`
               WHERE item_code IN %s AND actual_qty > 0 {wh}
               GROUP BY item_code""".format(
                   wh="AND warehouse = %s" if warehouse else ""),
            ((codes, warehouse) if warehouse else (codes,)), as_dict=True)
        if len(holders) > 1:
            qmap = {h.item_code: float(h.q or 0) for h in holders}
            cands = [{"itemCode": t.name, "sku": t.custom_sku or "",
                      "name": t.item_name or t.name,
                      "qty": int(qmap.get(t.name, 0)),
                      "image": frappe.db.get_value("Item", t.name, "image") or ""}
                     for t in twins if t.name in qmap]
            cands.sort(key=lambda c: -c["qty"])
            ambiguous = cands
    if it is None and twins:
        it = twins[0]
    if it is None:
        it = frappe.db.get_value(
            "Item", {"custom_sku": code}, ["name", "custom_sku", "item_name"], as_dict=True)
    if not it:
        parent = frappe.db.get_value("Item Barcode", {"barcode": code}, "parent")
        if parent:
            it = frappe.db.get_value(
                "Item", parent, ["name", "custom_sku", "item_name"], as_dict=True)
    if not it and frappe.db.exists("Item", code):
        it = frappe.db.get_value(
            "Item", code, ["name", "custom_sku", "item_name"], as_dict=True)
    if not it:
        return {}
    out = {"itemCode": it.name, "sku": it.custom_sku or "", "name": it.item_name or ""}
    if ambiguous:
        # The best guess still travels, so callers that cannot ask a human keep
        # working exactly as before — but now they can SEE that they guessed.
        out["ambiguous"] = ambiguous
    return out


# A pick list row whose order line no longer exists: the item was dropped from
# the order (the customer agreed to go without it) after the list was made.
# #263123, 2026-10-05: on PL-56588 at 12:05, the bag dropped at 12:23, picked
# from E3B at 13:50 and sorted into the order's slot anyway; the Delivery Note
# then failed on "Sales Order Item q9adku2gv5 not found" and the parcel left
# with no DN. 59 such rows since July. Bundle components point at their
# bundle's line through product_bundle_item, so that is the line they need.
_ROW_LINE = "COALESCE(NULLIF({t}.product_bundle_item, ''), NULLIF({t}.sales_order_item, ''))"


def _row_gone(t="pli"):
    """SQL boolean for that, on Pick List Item alias `t`."""
    line = _ROW_LINE.format(t=t)
    return (f"({line} IS NOT NULL AND NOT EXISTS (SELECT 1 FROM `tabSales Order Item` _g "
            f"WHERE _g.parent = {t}.sales_order AND _g.name = {line}))")


def dropped_lines(rows):
    """The rows of a pick list (docs or dicts) whose order line is gone."""
    keys = {}
    for l in rows:
        line = l.get("product_bundle_item") or l.get("sales_order_item")
        if l.get("sales_order") and line:
            keys.setdefault(l.get("sales_order"), set()).add(line)
    if not keys:
        return []
    live = set(frappe.db.sql_list(
        "SELECT name FROM `tabSales Order Item` WHERE parent IN %s", (tuple(keys),)))
    return [l for l in rows
            if l.get("sales_order") and (l.get("product_bundle_item") or l.get("sales_order_item"))
            and (l.get("product_bundle_item") or l.get("sales_order_item")) not in live]


@frappe.whitelist()
def scan_pick(pick_list, code):
    """Record one unit of a scanned item as picked on a draft pick list. The scan
    (SKU/barcode/item_code) is resolved to an item, then the first not-yet-full
    line of that item on the list gets its custom_scanned_qty bumped. Persisted
    so progress survives a reload. Assigned picker / owner / manager only.
    Returns {ok, itemCode, sku, name, itemScanned, itemQty, totalScanned,
    totalQty} or {ok: False, reason}."""
    from logistics_portal.api.auth import resolve_role
    if not frappe.db.exists("Pick List", pick_list):
        return {"ok": False, "reason": "unknown_list"}
    pl = frappe.db.get_value("Pick List", pick_list,
                             ["custom_assigned_picker", "owner", "docstatus"], as_dict=True)
    user, role = frappe.session.user, resolve_role(frappe.session.user)
    if role != "manager" and user not in (pl.custom_assigned_picker, pl.owner):
        frappe.throw("You are not the picker for this list.", frappe.PermissionError)

    r = resolve_scan(code)
    item_code = r.get("itemCode")
    if not item_code:
        return {"ok": False, "reason": "unknown_item"}
    # Atomic increment: two PDAs scanning the same line concurrently must not
    # read-modify-write the same value (a unit would vanish from the count).
    # The WHERE guard makes the bump conditional and the DB serializes it.
    #
    # picked_qty moves WITH the scan counter, and that is the whole point.
    # ERPNext's own before_submit -> validate_picked_items throws
    #   "Row {n} picked quantity is less than the required quantity"
    # whenever `scan_mode` is on and picked_qty < stock_qty. scan_mode defaults
    # to 1 on this site, so every list has it. We used to write only
    # custom_scanned_qty, which left picked_qty at 0 forever: the board showed
    # a full 1/1 and the submit was refused. It stayed hidden because the
    # pickers were submitting from the desk, whose form fills picked_qty for
    # them — the moment they worked a list through the portal it broke.
    #
    # Incremented by conversion_factor, not 1: picked_qty is compared against
    # stock_qty, which is qty * conversion_factor. Every row on this site has
    # a factor of 1, so this is the same number today — but if a UOM ever lands
    # with a factor, picked_qty could never reach stock_qty and the picker
    # would be locked out with no way to tell why.
    #
    # Guarded on BOTH counters: a list scanned before this shipped has
    # custom_scanned_qty set and picked_qty at 0, and guarding on picked_qty
    # alone would let those lines be scanned a second time.
    frappe.db.sql(
        """UPDATE `tabPick List Item`
           SET custom_scanned_qty = COALESCE(custom_scanned_qty,0) + 1,
               picked_qty = COALESCE(picked_qty,0) + COALESCE(conversion_factor,1)
           WHERE parent=%s AND item_code=%s
             AND COALESCE(custom_scanned_qty,0) < qty
             AND COALESCE(picked_qty,0) < stock_qty
             AND NOT """ + _row_gone("`tabPick List Item`") + """
           ORDER BY idx LIMIT 1""", (pick_list, item_code))
    if not frappe.db.sql("SELECT ROW_COUNT()")[0][0]:
        gone = frappe.db.sql(
            "SELECT sales_order FROM `tabPick List Item` pli WHERE parent=%s AND item_code=%s AND "
            + _row_gone(), (pick_list, item_code))
        if gone:
            # Dropped from the order: it stays on the shelf.
            return {"ok": False, "reason": "removed", "order": gone[0][0],
                    "itemCode": item_code, "name": r.get("name")}
        on = frappe.db.exists("Pick List Item", {"parent": pick_list, "item_code": item_code})
        return {"ok": False, "reason": "done" if on else "not_on_list",
                "itemCode": item_code, "name": r.get("name")}
    # The raw UPDATE above is deliberate and leaves no trail at all — this is
    # the trail: one witness row per scan (who/when/where), never a gate.
    from logistics_portal.api.scanlog import log_scan
    log_scan("pick", pick_list=pick_list, item_code=item_code)
    it = frappe.db.sql(
        """SELECT SUM(qty) q, SUM(COALESCE(custom_scanned_qty,0)) s FROM `tabPick List Item`
           WHERE parent=%s AND item_code=%s""", (pick_list, item_code), as_dict=True)[0]
    tot = frappe.db.sql(
        """SELECT SUM(qty) q, SUM(COALESCE(custom_scanned_qty,0)) s FROM `tabPick List Item`
           WHERE parent=%s""", (pick_list,), as_dict=True)[0]
    frappe.db.commit()
    return {"ok": True, "itemCode": item_code, "sku": r.get("sku"), "name": r.get("name"),
            "itemScanned": int(it.s or 0), "itemQty": int(it.q or 0),
            "totalScanned": int(tot.s or 0), "totalQty": int(tot.q or 0)}


# ── Product bundles: the order says 'box', the shelf says five pieces ──────
#
# A Sales Order line whose item is a Product Bundle (JUSTYOL Top 5 Box,
# 2026-09-14) carries no stock of its own: ERPNext explodes it into the
# order's Packed Items, and a Pick List holds the COMPONENT rows, each
# pointing back at the bundle's Sales Order Item through product_bundle_item
# (the Delivery Note is then rebuilt from those rows by ERPNext itself).
# Every read of "what does this order need" must see the components, or the
# bundle reads as out of stock with thousands of each piece on the shelf —
# measured: 59 confirmed bundle orders in 30 days, not one ever on a pick
# list, every one shown to confirmation as 'rupture'.
#
# SQL fragments for the queries that read `tabSales Order Item soi` under a
# `tabSales Order so`: join the packed rows, take the component code, name
# and its share of the pending quantity.
_LINE_JOIN = "LEFT JOIN `tabPacked Item` pk ON pk.parent = soi.parent AND pk.parent_detail_docname = soi.name"
_LINE_CODE = "COALESCE(pk.item_code, soi.item_code)"
_LINE_NAME = "COALESCE(NULLIF(pk.item_name,''), NULLIF(soi.item_name,''), soi.item_code)"
_LINE_NEED = "GREATEST(soi.qty - COALESCE(soi.delivered_qty, 0), 0) * COALESCE(pk.qty / NULLIF(soi.qty, 0), 1)"


def _pick_lines(so):
    """The order's lines as the floor picks them: a bundle line replaced by
    its packed components (each carrying `product_bundle_item` = the bundle's
    Sales Order Item and `name` = its Packed Item row, which is what ERPNext's
    own mapping writes into sales_order_item), every other line as is."""
    packed = {}
    for p in (so.get("packed_items") or []):
        packed.setdefault(p.parent_detail_docname, []).append(p)
    out = []
    for it in so.items:
        comps = packed.get(it.name)
        if not comps:
            out.append(it)
            continue
        qty = float(it.qty or 0)
        done = float(it.delivered_qty or 0) / qty if qty else 0.0
        for p in comps:
            pq = float(p.qty or 0)
            out.append(frappe._dict(
                name=p.name, item_code=p.item_code, item_name=p.item_name,
                qty=pq, delivered_qty=pq * done,
                uom=p.uom or it.uom, conversion_factor=p.conversion_factor or 1,
                product_bundle_item=it.name))
    return out


def _pack_order(order):
    """One order's packing view: customer, label, and every item with image + SKU
    so the packer can complete a multi-piece parcel. `single` = a one-piece order
    (the fast path: scan → label)."""
    so = frappe.db.get_value(
        "Sales Order", order,
        ["customer_name", "custom_awb", "custom_label_url", "grand_total",
         "custom_shipping_city"], as_dict=True) or {}
    # A product bundle ships as its components: the packer sees the five
    # pieces, not one line called 'box'.
    items = frappe.db.sql(
        f"""SELECT {_LINE_CODE} AS sku, it.custom_sku AS real_sku,
                  {_LINE_NAME} AS name,
                  soi.qty * COALESCE(pk.qty / NULLIF(soi.qty, 0), 1) AS qty, it.image
           FROM `tabSales Order Item` soi {_LINE_JOIN}
           LEFT JOIN `tabItem` it ON it.name = {_LINE_CODE}
           WHERE soi.parent = %s ORDER BY soi.idx, pk.idx""", (order,), as_dict=True)
    pieces = sum(int(i.qty or 0) for i in items)
    return {
        "order": order, "customer": so.get("customer_name") or "",
        "city": so.get("custom_shipping_city") or "", "awb": so.get("custom_awb") or "",
        "labelUrl": so.get("custom_label_url") or "", "total": float(so.get("grand_total") or 0),
        "single": pieces <= 1,
        "items": [{"sku": i.sku, "realSku": i.real_sku or "", "name": i.name,
                   "qty": int(i.qty or 0), "image": i.image or ""} for i in items],
    }


@frappe.whitelist()
def pack_scan(code):
    """Packer scans any item from the tote; the system finds the order it belongs
    to that still needs packing (Label Generated) and returns it with all its
    items. Single-piece orders are the fast path (scan → label). Packer /
    dispatcher / manager only."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("packer", "dispatcher", "manager"):
        frappe.throw("Not authorized to pack.", frappe.PermissionError)
    r = resolve_scan(code)
    item_code = r.get("itemCode")
    if not item_code:
        return {"ok": False, "reason": "unknown_item"}
    row = frappe.db.sql(
        """SELECT so.name FROM `tabSales Order` so
           JOIN `tabSales Order Item` soi ON soi.parent = so.name
           WHERE so.docstatus=1 AND so.custom_sales_status='Confirmed'
             AND so.custom_logistics_status='Label Generated'
             AND soi.item_code=%s
           ORDER BY so.creation ASC LIMIT 1""", (item_code,), as_dict=True)
    if not row:
        return {"ok": False, "reason": "no_order", "itemCode": item_code, "name": r.get("name")}
    return {"ok": True, "scannedItem": item_code, **_pack_order(row[0].name)}


@frappe.whitelist()
def mark_packed(order):
    """Finish an order at the pack station: Label Generated → Label Printed.
    Returns the label URL so the client can send it to the thermal printer."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("packer", "dispatcher", "manager"):
        frappe.throw("Not authorized to pack.", frappe.PermissionError)
    name = _resolve_order_name(order)
    if not name:
        frappe.throw("Unknown order.")
    if is_stopped(name):
        return {"ok": False, "reason": "stopped", "order": name}
    st = frappe.db.get_value("Sales Order", name, "custom_logistics_status")
    # J-011727, 2026-10-23: shipped 10-15, refused at the door, returned
    # 10-21 — and its slot on the old PL-56723 wall offered "Print label"
    # again, which answered here with the old AWB's label. A parcel that has
    # left (or come back) gets no outbound label from the wall.
    if st in _GONE:
        return {"ok": False, "reason": "gone", "order": name, "status": st}
    # "Printed" means a label exists. The wall's repair path called this for
    # a parcel whose AWB existed but whose label never came (Sendit
    # DH3FEEF7D5, #268446, 2026-10-28) and flipped it to Label Printed with
    # nothing to stick on the box.
    # But ask the carrier once before saying so: on 2026-10-29 Cathedis
    # answered the label render with a 504 for 11 parcels between 14:51 and
    # 15:10 (PL-56925: 9 of 12, e.g. #268558 / LD008915056). The AWB existed,
    # only the PDF was missing, and label_pdf would have fetched it -- but this
    # gate now refused first, so the Print button could never reach it.
    if not has_label(name):
        _fetch_carrier_label(name)
    if not has_label(name):
        return {"ok": False, "reason": "no_label", "order": name}
    if st in ("Label Generated", "Picked", "In transit", "Received"):
        frappe.get_doc("Sales Order", name).db_set("custom_logistics_status", "Label Printed")
        from logistics_portal.api.scanlog import log_scan
        log_scan("pack", pick_list=frappe.db.get_value("Pick List Item", {"sales_order": name}, "parent"), sales_order=name)
    frappe.cache().delete_value("lp_board_summary")
    return {"ok": True, "labelUrl": frappe.db.get_value("Sales Order", name, "custom_label_url") or ""}


@frappe.whitelist()
def complete_pick(order):
    """Mark the order Picked once all items are scanned. Only the assigned picker
    (or a logistics manager) may complete a pick."""
    from logistics_portal.api.auth import resolve_role

    name = _resolve_order_name(order)
    if not name:
        frappe.throw("Unknown order.")

    user = frappe.session.user
    assigned = frappe.db.get_value("Pick List Item", {"sales_order": name}, "parent")
    picker = frappe.db.get_value("Pick List", assigned, "custom_assigned_picker") if assigned else None
    if user != picker and resolve_role(user) != "manager":
        frappe.throw("You are not the assigned picker for this order.", frappe.PermissionError)

    frappe.get_doc("Sales Order", name).db_set("custom_logistics_status", "Picked")
    # Picked → out of the to-pick pool; refresh the board / availability / clusters.
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_keys("lp_suggest")
    frappe.cache().delete_value("lp_consolidation")
    return {"ok": True}


_PICKER_ID = {
    "marouaneelmessaoudi07@gmail.com": "marouane", "mouakkalanass@gmail.com": "anass",
    "asmaazirary7@gmail.com": "asmaa", "lamdanisaad12@gmail.com": "saad",
    "ossamanahila@gmail.com": "oussama", "saidnakri65@gmail.com": "said",
    "redazaari47@gmail.com": "reda",
}


def _picker_roster():
    """{email: short id} — everyone who can be handed a pick list.

    It used to be _PICKER_ID alone, a list typed into the code: a picker added
    on the Team page (Chaimaa, 2026-10-06) never reached the assignment
    dropdown, and Zineb — a picker since February — never had. Now: the
    people on that list (they pick whatever their portal role says), plus
    anyone whose role is picker or packer, by the field or the seed map. A
    disabled account, or one whose role was set to none, is left out."""
    from logistics_portal.api.auth import SEED_ROLES, resolve_role
    cands = dict(_PICKER_ID)
    for u in frappe.get_all("User", pluck="name", filters={
            "enabled": 1, "custom_logistics_role": ["in", ["picker", "packer"]]}):
        cands.setdefault(u, u.split("@")[0].lower())
    for u, r in SEED_ROLES.items():
        if r in ("picker", "packer"):
            cands.setdefault(u, u.split("@")[0].lower())
    enabled = set(frappe.get_all("User", pluck="name", filters={
        "enabled": 1, "name": ["in", list(cands)]}))
    return {u: pid for u, pid in cands.items() if u in enabled and resolve_role(u)}


@frappe.whitelist()
def pick_lists(status="", q="", days=7, limit=30, offset=0):
    """Windowed, paginated pick-list board (39k PLs in production — the window
    keeps it to the ~330/week the team actually works).

    Real semantics on production: pickers create their own PLs (owner is the
    picker; custom_assigned_picker is mostly empty), docstatus 1 lands
    immediately, and the work state lives in custom_logistics_status
    (Pending = picked, awaiting shipment · Shipped = handed to carrier)."""
    try:
        days = min(max(int(days or 7), 1), 90)
        limit = min(max(int(limit or 30), 1), 100)
        offset = max(int(offset or 0), 0)
        vals = {"days": days, "limit": limit, "offset": offset}

        # 'ready' is a draft whose picking is FINISHED — every line at its
        # full qty — and which has simply never been submitted. It used to
        # sit inside 'draft' with the lists a picker started ten minutes ago,
        # where nobody could tell the two apart. The difference is the whole
        # point: a fresh draft is work in progress, a finished one is a tote
        # of picked goods, stock held, and customers waiting on one click.
        # PL-56211 sat like that for a day with 50 orders in it (2026-09-22).
        derived = """CASE
            WHEN pl.docstatus = 2 THEN 'cancelled'
            WHEN pl.docstatus = 0 AND EXISTS (
                     SELECT 1 FROM `tabPick List Item` rx WHERE rx.parent = pl.name)
                 AND NOT EXISTS (
                     SELECT 1 FROM `tabPick List Item` rx2
                     WHERE rx2.parent = pl.name
                       AND COALESCE(rx2.picked_qty, 0) < rx2.qty) THEN 'ready'
            WHEN pl.docstatus = 0 THEN 'draft'
            WHEN pl.custom_logistics_status = 'Shipped' THEN 'shipped'
            WHEN pl.custom_logistics_status = 'Partially Shipped' THEN 'partial'
            ELSE 'open'
        END"""
        window = "pl.creation >= DATE_SUB(NOW(), INTERVAL %(days)s DAY)"

        counts = {"ready": 0, "draft": 0, "open": 0, "shipped": 0,
                  "partial": 0, "cancelled": 0}
        for r in frappe.db.sql(
            f"SELECT {derived} AS st, COUNT(*) AS c FROM `tabPick List` pl WHERE {window} GROUP BY st",
            vals, as_dict=True):
            counts[r.st] = int(r.c or 0)

        conds = [window]
        if status in counts:
            vals["status"] = status
            conds.append(f"{derived} = %(status)s")
        if q and str(q).strip():
            vals["q"] = f"%{str(q).strip()}%"
            conds.append("""(pl.name LIKE %(q)s OR pl.custom_assigned_picker LIKE %(q)s
                            OR pl.owner LIKE %(q)s OR EXISTS (
                                SELECT 1 FROM `tabPick List Item` pli
                                WHERE pli.parent = pl.name AND pli.sales_order LIKE %(q)s))""")
        where = " AND ".join(conds)

        total = frappe.db.sql(f"SELECT COUNT(*) FROM `tabPick List` pl WHERE {where}", vals)[0][0]

        rows = frappe.db.sql(
            f"""SELECT pl.name, pl.docstatus, pl.custom_logistics_status AS lstatus,
                       COALESCE(NULLIF(pl.custom_assigned_picker,''), pl.owner) AS picker,
                       pl.custom_items_count AS items_cnt, pl.custom_total_quantity AS qty,
                       pl.custom_shipped_percentage AS pct, pl.creation,
                       {derived} AS status,
                       (SELECT COUNT(DISTINCT pli.sales_order) FROM `tabPick List Item` pli
                        WHERE pli.parent = pl.name) AS orders,
                       (SELECT COUNT(DISTINCT pli.item_code) FROM `tabPick List Item` pli
                        WHERE pli.parent = pl.name) AS skus,
                       (SELECT MAX(pli.sales_order) FROM `tabPick List Item` pli
                        WHERE pli.parent = pl.name) AS so_one,
                       (SELECT COUNT(DISTINCT pli.sales_order) FROM `tabPick List Item` pli
                        JOIN `tabSales Order` so ON so.name = pli.sales_order
                        WHERE pli.parent = pl.name
                          AND {_urgent_col()} IS NOT NULL) AS urgent
                FROM `tabPick List` pl
                WHERE {where}
                ORDER BY urgent DESC, pl.creation DESC
                LIMIT %(limit)s OFFSET %(offset)s""",
            vals, as_dict=True)

        life = _pl_life([r.name for r in rows])
        out = []
        for r in rows:
            orders = int(r.orders or 0)
            skus = int(r.skus or 0)
            out.append({
                "no": r.name,
                "life": life.get(r.name),
                "picker": r.picker or "",
                "items": int(r.items_cnt or 0),
                "qty": int(r.qty or 0),
                "orders": orders,
                "skus": skus,
                # Mono = one product across many orders: a single shelf grab.
                "mono": skus == 1 and orders > 1,
                "order": "combined" if orders > 1 else (r.so_one or "—"),
                "customer": "",
                "status": r.status,
                "pct": int(r.pct or 0),
                "urgent": int(r.urgent or 0),
                "created": str(r.creation)[:16],
            })
        # Urgent lists lead the board. The window is paginated, so a badge
        # alone was not enough — a priority on page three is not a priority.
        # The sort is total and stable, so paging stays coherent.
        urgent_total = frappe.db.sql(
            f"""SELECT COUNT(*) FROM `tabPick List` pl
                 WHERE {where} AND EXISTS (
                     SELECT 1 FROM `tabPick List Item` pli
                     JOIN `tabSales Order` so ON so.name = pli.sales_order
                     WHERE pli.parent = pl.name
                       AND {_urgent_col()} IS NOT NULL)""", vals)[0][0]
        return {"rows": out, "counts": counts, "total": int(total or 0), "days": days,
                "urgentTotal": int(urgent_total or 0),
                "serverNow": str(frappe.utils.now_datetime())[:19]}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.pick_lists")
        return {}


@frappe.whitelist()
def pick_list_detail(name):
    """One pick list, fully real: lines (with item image + per-line pick state),
    the distinct orders on it (with customer/AWB), and honest lifecycle facts."""
    try:
        if not frappe.db.exists("Pick List", name):
            return {}
        pl = frappe.db.get_value(
            "Pick List", name,
            ["name", "docstatus", "custom_logistics_status", "custom_assigned_picker",
             "owner", "creation", "modified", "custom_items_count",
             "custom_total_quantity", "custom_shipped_percentage", "purpose", "company"],
            as_dict=True)

        lines = frappe.db.sql(
            """SELECT pli.item_code AS sku, COALESCE(NULLIF(pli.item_name,''), pli.item_code) AS name,
                      pli.warehouse AS bin, pli.qty, pli.picked_qty,
                      COALESCE(pli.custom_scanned_qty,0) AS scanned_qty, pli.uom,
                      pli.sales_order AS so, so.customer_name AS customer,
                      so.custom_awb AS awb, it.item_group AS grp, it.image,
                      it.custom_sku AS real_sku, {URGENT} AS urgent_at
               FROM `tabPick List Item` pli
               LEFT JOIN `tabSales Order` so ON so.name = pli.sales_order
               LEFT JOIN `tabItem` it ON it.name = pli.item_code
               WHERE pli.parent = %(pl)s
               ORDER BY pli.warehouse, pli.idx""".replace("{URGENT}", _urgent_col()),
            {"pl": name}, as_dict=True)

        orders, seen = [], set()
        for l in lines:
            if l.so and l.so not in seen:
                seen.add(l.so)
                orders.append({"so": l.so, "customer": l.customer or "",
                               "awb": l.awb or "", "urgent": bool(l.get("urgent_at"))})

        # Size / color for the picker's eyes: variant attributes first (81% of
        # picked items carry them), else the "-color / size" tail Shopify puts
        # at the end of the item name. On the PDA the name truncates, so the
        # variant must travel as its own field, not inside the title.
        attrs = {}
        codes = {l.sku for l in lines if l.sku}
        if codes:
            for a in frappe.db.sql(
                    """SELECT parent, attribute, attribute_value
                       FROM `tabItem Variant Attribute` WHERE parent IN %s""",
                    (tuple(codes),), as_dict=True):
                attrs.setdefault(a.parent, {})[(a.attribute or "").strip().lower()] = \
                    (a.attribute_value or "").strip()

        def _variant(l):
            a = attrs.get(l.sku) or {}
            size = a.get("size") or a.get("beden") or ""
            color = a.get("color") or a.get("colour") or a.get("renk") or ""
            if not (size or color):
                nm = l.name or ""
                tail = nm.rsplit("-", 1)[-1].strip() if "-" in nm else ""
                if "/" in tail and 0 < len(tail) <= 40:
                    c, s = tail.split("/", 1)
                    color, size = c.strip(), s.strip()
            return size, color

        for l in lines:
            l.size, l.color = _variant(l)

        # No 'ready' here, deliberately. The BOARD splits a finished draft
        # out so the dispatcher can find it; this panel does not, because
        # the actions are identical either way and Submit — the one thing a
        # finished list needs — is gated on 'draft'.
        status = ("cancelled" if pl.docstatus == 2 else "draft" if pl.docstatus == 0
                  else "shipped" if pl.custom_logistics_status == "Shipped"
                  else "partial" if pl.custom_logistics_status == "Partially Shipped" else "open")
        return {
            "no": pl.name, "status": status,
            "activity": _pick_list_activity(name, pl),
            "picker": pl.custom_assigned_picker or pl.owner or "",
            "created": str(pl.creation)[:16], "updated": str(pl.modified)[:16],
            "items": int(pl.custom_items_count or len(lines)),
            "qty": int(pl.custom_total_quantity or sum(l.qty or 0 for l in lines)),
            "pct": int(pl.custom_shipped_percentage or 0),
            "purpose": pl.purpose or "Delivery",
            "orders": orders,
            "lines": [{
                "sku": l.sku, "realSku": l.real_sku or "", "name": l.name,
                "bin": l.bin or "—", "uom": l.uom or "",
                "qty": int(l.qty or 0), "pickedQty": int(l.picked_qty or 0),
                "scannedQty": int(l.scanned_qty or 0),
                "so": l.so or "", "customer": l.customer or "", "grp": l.grp or "",
                "image": l.image or "",
                "urgent": bool(l.get("urgent_at")),
                "size": l.size, "color": l.color,
            } for l in lines],
            "urgent": sum(1 for o in orders if o["urgent"]),
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.pick_list_detail")
        return {}


def _pick_list_activity(name, pl):
    """Real timeline for the detail pane. Structured events (the SPA renders
    the labels so they translate): created / assigned / submitted / cancelled /
    status flips (mined from tabVersion) + free-text comments (short-pick
    notes etc.). `who` is the bare username part of the email. Scan counters
    are written with direct SQL (no Version rows), so per-scan noise never
    lands here — progress lives on the bar."""
    import json as _json
    import re as _re

    def who(email):
        return (email or "").split("@")[0]

    events = [{"k": "created", "who": who(pl.owner), "at": str(pl.creation)[:16]}]
    try:
        for v in frappe.get_all(
                "Version",
                filters={"ref_doctype": "Pick List", "docname": name},
                fields=["owner", "creation", "data"],
                order_by="creation asc", limit_page_length=100):
            try:
                changed = _json.loads(v.data or "{}").get("changed") or []
            except Exception:
                continue
            at = str(v.creation)[:16]
            for ch in changed:
                f, _old, new = (list(ch) + [None, None, None])[:3]
                if f == "custom_assigned_picker" and new:
                    events.append({"k": "assigned", "x": who(new), "who": who(v.owner), "at": at})
                elif f == "docstatus" and str(new) == "1":
                    events.append({"k": "submitted", "who": who(v.owner), "at": at})
                elif f == "docstatus" and str(new) == "2":
                    events.append({"k": "cancelled", "who": who(v.owner), "at": at})
                elif f == "custom_logistics_status" and new:
                    events.append({"k": "status", "x": str(new), "who": who(v.owner), "at": at})
    except Exception:
        pass
    # Submission via db_set/flags leaves no Version row — synthesize from facts.
    if pl.docstatus >= 1 and not any(e["k"] == "submitted" for e in events):
        events.append({"k": "submitted", "who": "", "at": str(pl.modified)[:16]})
    try:
        for c in frappe.get_all(
                "Comment",
                filters={"reference_doctype": "Pick List", "reference_name": name,
                         "comment_type": "Comment"},
                fields=["comment_email", "owner", "creation", "content"],
                order_by="creation asc", limit_page_length=50):
            text = _re.sub(r"<[^>]+>", " ", c.content or "")
            # de-noise desk markdown links: [user@x.com](/app/user/...) -> user@x.com
            text = _re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text).strip()
            if not text:
                continue
            at = str(c.creation)[:16]
            author = who(c.comment_email or c.owner)
            # assign_picker writes "Assigned to <email>" — render it structured
            # so the SPA translates it like the Version-sourced events.
            m = _re.match(r"^Assigned to (\S+)$", text)
            if m:
                events.append({"k": "assigned", "x": who(m.group(1)),
                               "who": author, "at": at})
            else:
                events.append({"k": "note", "x": text[:180], "who": author, "at": at})
    except Exception:
        pass
    events.sort(key=lambda e: e["at"])
    return events


# The effective shipping city: the SO field first, else the linked Address —
# 76% of the pool carries the city only on the Address, so the SO field alone
# isn't enough to judge it.
# MariaDB's TRIM() strips SPACES ONLY, so a city arriving from the order feed
# as 'Sale\n' stayed 'Sale\n' through every comparison: it never matched the
# carrier's accepted list, sat in the city queue as an unmatched town forever,
# and went to Cathedis with the newline still attached. Measured 2026-09-08:
# 134 addresses in thirty days carry a newline or tab inside the city — Sale,
# Eljadida, MARRAKECH, Beni Mellal, all perfectly valid names. Strip the
# invisible characters before anything looks at the value.
def _clean_city(expr):
    return ("TRIM(REPLACE(REPLACE(REPLACE(REPLACE({0}, '\r', ''), "
            "'\n', ''), '\t', ''), '\"', ''))").format(expr)


_EFF_CITY = ("COALESCE(NULLIF(%s, ''), "
             "(SELECT NULLIF(%s, '') FROM `tabAddress` a "
             "WHERE a.name = COALESCE(so.shipping_address_name, so.customer_address)))"
             % (_clean_city("so.custom_shipping_city"), _clean_city("a.city")))

# Explicit Arabic letters (a codepoint range isn't reliable across MariaDB
# collations; this class is verified on prod).
_ARABIC_CLASS = "[ابتثجحخدذرزسشصضطظعغفقكلمنهوىيءآأإةؤئ]"

# A city Cathedis can't turn into an AWB: empty, Arabic, or containing digits
# (a phone number typed into the city box). Measured: 79% of no-AWB orders have
# an Arabic city vs 4% of the ones that got an AWB. These are HELD OUT of the
# pick pool and routed to the City-check queue, so a label-less parcel never
# reaches a picker. Small unmatched LATIN towns are NOT blocked here — they
# usually ship; they're only warned in the queue.
_BAD_CITY = (f"({_EFF_CITY} IS NULL "
             f"OR {_EFF_CITY} REGEXP '{_ARABIC_CLASS}' "
             f"OR {_EFF_CITY} REGEXP '[0-9]')")

# A bank-transfer order waits for accounting (Ahmed, 2026-10-05). The AWB
# amount is grand_total - advance_paid, and the transfer is only on the books
# once accounting posts it as a Payment Entry on the order — which they did
# AFTER the parcel had left, so the courier collected the price again
# (#246427, #247117). Held out of the pick pool until the transfer is posted;
# then the order joins the pool by itself and its label says 0. The 1 MAD
# slack is rounding: transfers are posted in whole dirhams (186 for 186.10).
# Both spellings, the same pair accounting_portal.api.transfers lists — the
# hold and accounting's worklist must cover exactly the same orders.
TRANSFER_PAYMENTS = ("Virement bancaire", "Bank Transfer")
_TRANSFER_HELD = ("(COALESCE(so.payment_type, '') IN ('Virement bancaire', 'Bank Transfer') "
                  "AND COALESCE(so.advance_paid, 0) + 1 < so.grand_total)")

# The to-pick pool predicate, identical to suggest_batches: submitted Confirmed
# Morocco orders in Pending logistics state, not already on any open pick list,
# with a city Cathedis can actually label, and paid if paid-before-shipping.
_POOL_BASE = f"""so.docstatus = 1 AND so.custom_sales_status = 'Confirmed'
                 AND so.status NOT IN ('Closed', 'On Hold')
                 AND so.company = 'Justyol Morocco'
                 AND so.custom_logistics_status = 'Pending'
                 AND so.creation >= DATE_SUB(NOW(), INTERVAL 90 DAY)
                 AND NOT {_BAD_CITY}
                 AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` pli
                                 JOIN `tabPick List` p ON p.name = pli.parent
                                 WHERE pli.sales_order = so.name AND p.docstatus < 2)
                 AND COALESCE(so.per_picked, 0) < 100"""
_POOL_WHERE = f"""{_POOL_BASE}
                 AND NOT {_TRANSFER_HELD}"""


def transfer_held_orders(names):
    """Which of these orders are bank transfers accounting has not posted yet."""
    names = [n for n in (names or []) if n]
    if not names:
        return set()
    return {r[0] for r in frappe.db.sql(
        f"SELECT so.name FROM `tabSales Order` so WHERE so.name IN %(n)s AND {_TRANSFER_HELD}",
        {"n": tuple(names)})}


@frappe.whitelist()
def transfer_held(limit=80):
    """The board's "waiting for the transfer" chip, and accounting's worklist:
    pickable-in-every-other-way orders whose bank transfer is not posted."""
    from frappe.utils import now_datetime
    rows = frappe.db.sql(
        f"""SELECT so.name, so.customer_name customer, so.grand_total total,
                   COALESCE(so.advance_paid, 0) paid, so.custom_customer_phone phone,
                   TIMESTAMPDIFF(HOUR, so.creation, %(now)s) age_h
            FROM `tabSales Order` so
            WHERE {_POOL_BASE} AND {_TRANSFER_HELD}
            ORDER BY so.creation LIMIT %(limit)s""",
        {"now": str(now_datetime())[:19], "limit": min(max(int(limit or 80), 1), 200)},
        as_dict=True)
    return {"n": len(rows),
            "rows": [{"so": r.name, "customer": r.customer or "", "phone": r.phone or "",
                      "total": float(r.total or 0), "paid": float(r.paid or 0),
                      "ageH": int(r.age_h or 0)} for r in rows]}


_COD = "Cash on Delivery (COD)"


@frappe.whitelist(methods=["POST"])
def switch_transfer_to_cod(order, reason=None):
    """The customer will pay the courier after all: a bank-transfer order with
    no transfer on the books becomes COD, and leaves the transfer hold.

    payment_type is read-only on the Desk (it comes from Shopify), so an order
    like #269750 -- "Virement bancaire", nothing paid, 11.7 days waiting in
    2026-11 -- had no way out but a console. The label then asks the courier
    for the full price (grand_total - advance_paid), which is right only if no
    transfer is coming: hence managers and accounting only, a reason, and a
    comment naming who switched it. A transfer already (even partly) posted is
    refused -- that money must be sorted out by accounting, not overwritten."""
    from logistics_portal.api.auth import resolve_role
    user = frappe.session.user
    if resolve_role(user) != "manager" and not (
            {"Accounts Manager", "Accounts User", "System Manager"} & set(frappe.get_roles(user))):
        frappe.throw("Only a manager or accounting can change how an order is paid.",
                     frappe.PermissionError)
    name = _resolve_order_name(order)
    if not name:
        frappe.throw("Unknown order.")
    reason = (reason or "").strip()
    if len(reason) < 5:
        frappe.throw("Say why the customer pays on delivery now (what they told you).")
    so = frappe.db.get_value("Sales Order", name,
                             ["docstatus", "payment_type", "advance_paid", "grand_total"], as_dict=True)
    if so.docstatus != 1:
        frappe.throw("Only a submitted order can be switched.")
    if (so.payment_type or "") not in ("Virement bancaire", "Bank Transfer"):
        frappe.throw(f"This order is not a bank transfer ({so.payment_type or 'no payment type'}).")
    if flt(so.advance_paid) > 0:
        frappe.throw("A payment is already posted on this order — accounting must settle it "
                     "before it can change to cash on delivery.")
    if is_stopped(name):
        frappe.throw("This order is cancelled.")
    old = so.payment_type
    frappe.db.set_value("Sales Order", name, "payment_type", _COD)
    frappe.get_doc("Sales Order", name).add_comment(
        "Comment", f"Payment changed: {old} → {_COD} by {user} — {reason[:300]}. "
                   f"The courier collects {flt(so.grand_total):g} MAD.")
    for k in ("lp_board_summary", "lp_pick_avail", "lp_consolidation"):
        frappe.cache().delete_value(k)
    frappe.cache().delete_keys("lp_suggest")
    return {"ok": True, "order": name, "paymentType": _COD, "collect": flt(so.grand_total)}

# The city FENCE (2026-09-11, Ahmed's call): an order whose city Cathedis
# has refused — or that our AWB history has never successfully labeled —
# leaves the pick circle entirely until a dispatcher fixes it in City-check.
# The Azamour case: picked, packed, stock deducted, carrier rejected the
# city, label arrived 48 minutes late, parcel physically lost. Holding the
# order BEFORE the floor touches it is the only point where the fix is free.
def _city_literals():
    try:
        from logistics_portal.api.city import pool_city_literals
        return pool_city_literals()
    except Exception:
        return ""


def _city_known_clause():
    lits = _city_literals()
    if not lits:
        # A broken cache must never empty the pool — fence open.
        return ""
    return f" AND LOWER(TRIM(COALESCE({_EFF_CITY}, ''))) IN ({lits})"


def city_held(limit=80):
    """The orders the fence is holding right now — the board's own chip.
    Confirmed, pending, off any pick list, city not Arabic/junk (those are
    _BAD_CITY, on the City-check screen already) but unknown to the accepted
    list. Fixing the city in City-check releases them automatically."""
    lits = _city_literals()
    if not lits:
        return {"n": 0, "rows": []}
    from frappe.utils import now_datetime
    rows = frappe.db.sql(
        f"""SELECT so.name, so.customer_name customer, so.grand_total total,
                   {_EFF_CITY} city,
                   TIMESTAMPDIFF(HOUR, so.creation, %(now)s) age_h
            FROM `tabSales Order` so
            WHERE {_POOL_WHERE}
              AND LOWER(TRIM(COALESCE({_EFF_CITY}, ''))) NOT IN ({lits})
            ORDER BY so.creation LIMIT %(limit)s""",
        {"now": str(now_datetime())[:19], "limit": min(max(int(limit or 80), 1), 200)},
        as_dict=True)
    return {"n": len(rows),
            "rows": [{"so": r.name, "customer": r.customer or "",
                      "city": (r.city or "").strip(),
                      "total": float(r.total or 0), "ageH": int(r.age_h or 0)}
                     for r in rows]}


_CAND_CITY = ("COALESCE(NULLIF(TRIM(so.custom_shipping_city), ''), "
              "NULLIF(TRIM(addr.city), ''))")
_CAND_CITY_JOIN = ("LEFT JOIN `tabAddress` addr ON addr.name = "
                   "COALESCE(so.shipping_address_name, so.customer_address)")


@frappe.whitelist()
def pick_candidates(items="any", supplier="", city="", sku="", zone="", limit=200):
    """Orders eligible for a new pick list, filtered by size / supplier / city /
    SKU / warehouse zone, plus the facets to build those filters. The dispatcher
    builds ~45 lists a day by hand; this lets them scope a batch (single-item
    blitz, one supplier, one city, one SKU, one aisle, capped) instead of
    hand-picking rows.

    The unit is always the WHOLE order. `supplier` matches orders whose EVERY
    line is that supplier — never a subset — so an order is never split across
    two lists. `sku` keeps orders that CONTAIN that SKU; `zone` keeps orders with
    an item stocked in that shelf zone (the picker walks one aisle). Both are
    "contains", so the whole order is still picked. Dispatcher / manager only.
    """
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "manager",
                                                 "picker", "packer"):
        frappe.throw("Only the floor can create pick lists.",
                     frappe.PermissionError)
    items = (items or "any").strip()
    # `supplier` accepts one name or a JSON array of names (multi-select).
    supplier = (supplier or "").strip()
    if supplier.startswith("["):
        import json
        try:
            suppliers = {str(s).strip() for s in json.loads(supplier) if str(s).strip()}
        except Exception:
            suppliers = set()
    else:
        suppliers = {supplier} if supplier else set()
    city = (city or "").strip()
    sku = (sku or "").strip()
    zone = (zone or "").strip().upper()[:1]
    limit = min(max(int(limit or 200), 1), 500)

    # One grouped pass over the pool: per order, its line count, its supplier
    # set, its city and value, and whether it carries the searched SKU.
    rows = frappe.db.sql(
        f"""SELECT so.name, so.customer_name AS customer, so.grand_total AS total,
                   {_CAND_CITY} AS city,
                   COUNT(*) AS line_count,
                   SUM({_LINE_NEED}) AS units,
                   COUNT(DISTINCT COALESCE(NULLIF(i.default_supplier,''),'(none)')) AS sup_count,
                   MAX(COALESCE(NULLIF(i.default_supplier,''),'(none)')) AS one_supplier,
                   MAX(CASE WHEN %(sku)s <> '' AND (i.custom_sku = %(sku)s
                            OR soi.item_code = %(sku)s) THEN 1 ELSE 0 END) AS sku_hit,
                   MAX({_urgent_col()}) AS urgent_at
            FROM `tabSales Order` so
            JOIN `tabSales Order Item` soi ON soi.parent = so.name
            {_LINE_JOIN}
            JOIN `tabItem` i ON i.name = soi.item_code
            {_CAND_CITY_JOIN}
            WHERE {_POOL_WHERE}{_city_known_clause()}
            GROUP BY so.name, so.customer_name, so.grand_total, city
            ORDER BY MAX({_urgent_col()}) IS NULL, so.creation""", {"sku": sku}, as_dict=True)

    # Order -> shelf zones (leading letter of the stocked shelf bin), for the
    # zone facet and filter. One cheap pass over the pool (~0.04s on prod).
    order_zones, zone_facet = {}, {}
    for zr in frappe.db.sql(
        f"""SELECT soi.parent AS so, LEFT(b.warehouse, 1) AS zone
            FROM `tabSales Order Item` soi
            JOIN `tabSales Order` so ON so.name = soi.parent {_LINE_JOIN}
            JOIN `tabBin` b ON b.item_code = {_LINE_CODE} AND b.actual_qty > 0
                 AND b.warehouse REGEXP '^[A-Z][0-9]{{1,2}}[A-Z]?[.]? - JM$'
            WHERE {_POOL_WHERE}{_city_known_clause()}""", as_dict=True):
        order_zones.setdefault(zr.so, set()).add(zr.zone)
    for zs in order_zones.values():
        for z in zs:
            zone_facet[z] = zone_facet.get(z, 0) + 1

    # Facets over the UNFILTERED pool, so the dropdowns show everything on offer.
    sup_facet, city_facet = {}, {}
    for r in rows:
        # A supplier is offered only when it can own a whole order alone; an
        # order that mixes suppliers contributes to none (it can't be a
        # single-supplier batch anyway).
        if int(r.sup_count or 0) == 1:
            sup_facet[r.one_supplier] = sup_facet.get(r.one_supplier, 0) + 1
        if r.city:
            city_facet[r.city] = city_facet.get(r.city, 0) + 1

    def keep(r):
        lc = int(r.line_count or 0)
        if items == "single" and lc != 1:
            return False
        if items == "multi" and lc <= 1:
            return False
        if suppliers and not (int(r.sup_count or 0) == 1 and r.one_supplier in suppliers):
            return False
        if city and (r.city or "") != city:
            return False
        if sku and not int(r.sku_hit or 0):
            return False
        if zone and zone not in order_zones.get(r.name, set()):
            return False
        return True

    matched = [r for r in rows if keep(r)]
    page = matched[:limit]

    # Coverage preview — the SAME math the create runs (_available_totals is
    # ee-rejected + batch-truth aware; each order gets its own SRE back), in the
    # same greedy order. Without this the modal said "16 orders will go on the
    # list" and the create then refused all 16; now blocked rows are flagged
    # with their blocking item up front and the headline counts only pickable.
    blocked_by = {}
    page_names = [r.name for r in page]
    if page_names:
        need_rows = frappe.db.sql(
            f"""SELECT soi.parent, {_LINE_CODE} AS item_code, SUM({_LINE_NEED}) AS q
               FROM `tabSales Order Item` soi {_LINE_JOIN}
               WHERE soi.parent IN %s
               GROUP BY soi.parent, item_code HAVING q > 0""",
            (tuple(page_names),), as_dict=True)
        needs = {}
        for nr in need_rows:
            needs.setdefault(nr.parent, {})[nr.item_code] = float(nr.q or 0)
        codes = {c for m in needs.values() for c in m}
        # Mirror _allocate_and_insert EXACTLY — same two ledgers, same order of
        # spending. A preview that used different arithmetic than the create is
        # how "17 will go" became "the create refused all 17".
        totals = _available_totals(codes)
        sre = _sre_by_order(codes)
        ceiling, shared = {}, {}
        for code in codes:
            ceiling[code] = max(0.0, float(totals.get(code, 0)))
            shared[code] = ceiling[code]
        for (_so, code), q in sre.items():
            shared[code] = shared.get(code, 0) - float(q)
        for code in shared:
            if shared[code] < 0:
                shared[code] = 0.0
        used_own = {}
        for name in page_names:
            short = None
            plan = {}
            for c, q in (needs.get(name) or {}).items():
                if ceiling.get(c, 0) < q:
                    short = c
                    break
                own = max(0.0, sre.get((name, c), 0) - used_own.get((name, c), 0))
                use_own = min(q, own)
                rem = q - use_own
                if shared.get(c, 0) < rem:
                    short = c
                    break
                plan[c] = (use_own, rem)
            if short:
                blocked_by[name] = short
            else:
                for c, (use_own, rem) in plan.items():
                    used_own[(name, c)] = used_own.get((name, c), 0) + use_own
                    ceiling[c] = ceiling.get(c, 0) - (use_own + rem)
                    shared[c] = shared.get(c, 0) - rem

    pickable = [r for r in page if r.name not in blocked_by]
    return {
        "rows": [{
            "order": r.name, "customer": r.customer or "",
            "city": (r.city or "").strip().title() or "—",
            "value": float(r.total or 0),
            "lines": int(r.line_count or 0), "units": int(r.units or 0),
            "supplier": r.one_supplier if int(r.sup_count or 0) == 1 else "mixed",
            "blocked": blocked_by.get(r.name, ""),
            "urgent": bool(r.get("urgent_at")),
        } for r in page],
        "matched": len(matched), "shown": len(page),
        "urgent": sum(1 for r in matched if r.get("urgent_at")),
        "matchedUnits": sum(int(r.units or 0) for r in matched),
        "pickable": len(pickable),
        "pickableUnits": sum(int(r.units or 0) for r in pickable),
        "poolTotal": len(rows),
        "suppliers": sorted(
            [{"name": k, "orders": v} for k, v in sup_facet.items() if k != "(none)"],
            key=lambda x: -x["orders"]),
        "cities": sorted(
            [{"name": k.strip().title(), "orders": v} for k, v in city_facet.items()],
            key=lambda x: -x["orders"])[:20],
        "zones": sorted(
            [{"zone": k, "orders": v} for k, v in zone_facet.items()],
            key=lambda x: x["zone"]),
    }


@frappe.whitelist()
def create_pick_list_from_orders(orders, picker=None):
    """Create ONE draft (combined) Pick List from selected Confirmed orders.
    Mirrors the ops flow: dispatcher groups orders → picker works the list →
    submit auto-creates the AWBs. Dispatcher/manager only."""
    import json
    from logistics_portal.api.auth import resolve_role

    role = resolve_role(frappe.session.user)
    if role not in ("dispatcher", "manager", "picker", "packer"):
        frappe.throw("Only the floor can create pick lists.", frappe.PermissionError)
    # A picker/packer creates for THEMSELVES — they batch their own walk, the
    # dispatcher still assigns freely (Ahmed 2026-09-11).
    if role in ("picker", "packer"):
        picker = frappe.session.user

    if isinstance(orders, str):
        orders = json.loads(orders)
    result = _build_pick_list(orders, picker)
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_keys("lp_suggest")
    frappe.cache().delete_value("lp_consolidation")
    return result


def _pick_gate(name):
    """Why an order can't be picked right now, or None if it's good to go.
    A single stale selection must not sink the whole batch — callers skip on a
    reason instead of aborting."""
    if not frappe.db.exists("Sales Order", name):
        return "unknown order"
    so = frappe.db.get_value(
        "Sales Order", name,
        ["docstatus", "custom_sales_status", "custom_logistics_status",
         "per_picked", "status"], as_dict=True)
    if so.docstatus != 1 or so.custom_sales_status != "Confirmed":
        return "not a submitted Confirmed order"
    # ERPNext refuses a Delivery Note against a Closed (or On Hold) order, so
    # picking one only strands the parcel at the sort wall: J-010359,
    # J-011159 and #264430 on 2026-10-14 — closed from the Desk after a
    # cancel, later re-confirmed in the portal, picked, sorted, and every
    # label retry failed on "Sales Order … is Closed".
    if so.status in ("Closed", "On Hold"):
        return f"the order is {so.status} in ERPNext — reopen it first"
    if transfer_held_orders([name]):
        return "bank transfer not confirmed by accounting yet"
    if so.custom_logistics_status not in (None, "", "Pending"):
        return f"already in the flow ({so.custom_logistics_status})"
    if frappe.db.exists("Pick List Item", {"sales_order": name, "docstatus": ["<", 2]}):
        return "already on a pick list"
    # The gate that was missing, and the reason a twenty-order batch died on
    # one row. ERPNext's validate_sales_order_percentage refuses the WHOLE
    # pick list when any line's order is at per_picked = 100, and says only
    # "Row #42: item ... has been picked already" — an item nobody can act on,
    # for an order it never names. Catching it here skips that one order and
    # builds the other nineteen, which is what this gate exists to do.
    if flt(so.per_picked) >= 100:
        return "ERPNext counts it fully picked already — reset it before picking"
    # The 24h cool-down that used to live here is gone. It marked the ORDER
    # for something that was true of a SHELF: it blocked 38 of the 40 orders
    # the board called ready, while the next order carrying the same item
    # walked to the same empty shelf anyway — one item, twelve reports in a
    # single day. The mark now sits on (item, warehouse) in short_shelf and
    # is subtracted from availability, so such an order is simply not ready
    # while the piece is unfindable, and becomes ready the moment it turns up
    # in another bin or the shelf is counted — instead of serving out a fixed
    # sentence for something that was never about the order.
    return None


def _insert_one(sos, picker=None):
    """Build + insert ONE combined draft Pick List from resolved SO docs.
    Points each line at the warehouse that actually holds AVAILABLE stock (the
    resolved pickable bin) — the SO item's parent warehouse ("ERPNext - JM")
    has no leaf stock, so ecommerce_integrations' validate would strip the
    lines and 417 the create. Raises on any validation failure."""
    pl = frappe.new_doc("Pick List")
    pl.company = sos[0].company
    pl.purpose = "Delivery"
    if picker and frappe.get_meta("Pick List").has_field("custom_assigned_picker"):
        pl.custom_assigned_picker = picker
    dropped = []
    codes = {it.item_code for so in sos for it in _pick_lines(so)}
    bins = _resolve_bins(codes)
    # Running pool per (item, bin): two orders on the same list must not both be
    # written against the same single unit.
    left = {}
    for code, b in bins.items():
        for c in b.get("pool") or [b]:
            left[(code, c["bin"])] = c["qty"]
    # Cross-dock rows are written only against the order the piece came for
    # (its claim), or an unowned unit for an order not waiting on its own PO
    # for that item -- the count said "covered", but the bin a row lands on
    # is chosen here, and here it used to be any bin with stock in walk order
    # (#268660 written against SAL-ORD-2026-04550's piece, PL-56931).
    xd_claim, xd_free, xd_waiting = _crossdock_split(codes)
    xd_claim, xd_free = dict(xd_claim), dict(xd_free)
    # The same for a piece bought for one order and received into its
    # supplier's section (see _section_claims): it goes to its order; other
    # orders take only what the section holds beyond every claim.
    cn_claim, cn_free = _section_claims(codes)
    cn_claim, cn_free = dict(cn_claim), dict(cn_free)
    cn_held = {(code, wh) for (_s, code, wh) in cn_claim}

    for so in sos:
        rows_for_order, unplaceable = [], None
        for it in _pick_lines(so):
            pending = (it.qty or 0) - (it.delivered_qty or 0)
            if pending <= 0:
                continue
            b = bins.get(it.item_code)
            # Split the line across the bins that actually hold the stock, in
            # walk order. ee validates picked qty PER WAREHOUSE, so a single row
            # asking one bin for more than it holds fails the whole document.
            rows_for_line = []
            if b:
                key = (so.name, it.item_code)
                cands = list(b.get("pool") or [b])
                if xd_claim.get(key, 0) > 0:
                    # Its own piece first: taking a shelf unit instead would
                    # leave the received piece owned by nobody.
                    cands.sort(key=lambda c: c["bin"] != _CROSSDOCK_WH)
                own_cn = [wh for (s_, c_, wh), q in cn_claim.items()
                          if s_ == so.name and c_ == it.item_code and q > 0]
                if own_cn:
                    cands.sort(key=lambda c: c["bin"] not in own_cn)
                for c in cands:
                    if pending <= 0:
                        break
                    have = left.get((it.item_code, c["bin"]), 0)
                    take = min(pending, have)
                    if c["bin"] == _CROSSDOCK_WH:
                        mine = xd_claim.get(key, 0)
                        spare = 0 if key in xd_waiting else xd_free.get(it.item_code, 0)
                        take = min(take, mine + spare)
                    cn_key = (so.name, it.item_code, c["bin"])
                    if (it.item_code, c["bin"]) in cn_held:
                        take = min(take, cn_claim.get(cn_key, 0)
                                   + cn_free.get((it.item_code, c["bin"]), 0))
                    if take <= 0:
                        continue
                    if c["bin"] == _CROSSDOCK_WH:
                        from_mine = min(take, xd_claim.get(key, 0))
                        xd_claim[key] = xd_claim.get(key, 0) - from_mine
                        xd_free[it.item_code] = xd_free.get(it.item_code, 0) - (take - from_mine)
                    if (it.item_code, c["bin"]) in cn_held:
                        from_mine = min(take, cn_claim.get(cn_key, 0))
                        cn_claim[cn_key] = cn_claim.get(cn_key, 0) - from_mine
                        cn_free[(it.item_code, c["bin"])] = \
                            cn_free.get((it.item_code, c["bin"]), 0) - (take - from_mine)
                    left[(it.item_code, c["bin"])] = have - take
                    rows_for_line.append((c["bin"], take))
                    pending -= take
            # Anything still unplaced used to be written against the sales
            # order's own warehouse, "so the controller can have its say". The
            # controller does not have a say -- it THROWS. That warehouse is
            # 'ERPNext - JM' on 63% of Moroccan order lines and 'Morocco - JM'
            # on another 5%, and both hold zero stock (this function's own
            # docstring says as much), so ee answers "picked quantity 1.0 is
            # greater than available stock 0.0 in the warehouse ERPNext - JM"
            # and refuses the WHOLE combined document. Measured 2026-09-09: 77
            # shattered batches in thirty days, every one that message, all
            # traced to ten items with no pickable stock left anywhere.
            # Poisoning a thirty-order batch to keep one unpickable order is a
            # bad trade, and that order could not have shipped complete anyway.
            # Drop it here, by name, the way _allocate_and_insert drops the
            # ones it can see coming.
            if pending > 0:
                unplaceable = it.item_code
                break

            for wh, q in rows_for_line:
                rows_for_order.append({
                    "item_code": it.item_code, "qty": q, "stock_qty": q,
                    "conversion_factor": it.conversion_factor or 1,
                    "sales_order": so.name, "sales_order_item": it.name,
                    "uom": it.uom, "warehouse": wh,
                    # A bundle component points at its bundle's order line;
                    # ERPNext rebuilds the parent on the Delivery Note from it.
                    "product_bundle_item": it.get("product_bundle_item"),
                })
                # NB: item_name is deliberately NOT set here. It is a
                # fetch_from field with fetch_if_empty = 0, so Frappe's
                # _validate_links overwrites whatever we pass with the full
                # Item name (verified on prod: a value trimmed to 140 came back
                # 185 long). The length is fixed where it belongs — the field —
                # in install.ensure_pick_field_lengths().
        if unplaceable:
            # Reported by RETURN, not by appending to the caller's list: this
            # function is retried after a rollback, and a list appended to
            # mid-attempt keeps entries for work that never happened and
            # repeats them on every retry.
            dropped.append({"order": so.name,
                            "reason": f"no pickable stock ({unplaceable})"})
            continue
        for row in rows_for_order:
            pl.append("locations", row)
    if not pl.get("locations"):
        raise frappe.ValidationError("nothing pickable")
    pl.insert()
    # The controller (set_item_locations) re-resolves stock on save and strips
    # lines whose stock is locked elsewhere. A stripped-EMPTY pick list must
    # not survive — 602 of them piled up in one day when the autopilot kept
    # re-batching orders whose stock sat on earlier drafts.
    if not pl.get("locations"):
        raise frappe.ValidationError(
            "nothing pickable — stock is locked by other open pick lists")

    # A PARTIALLY-stripped order is worse than a dropped one: validate accepted
    # it with all its rows, then set_item_locations (before_save) removed a row
    # whose only stock sits somewhere ee refuses — and the draft saved covering
    # the SO incompletely, with no re-validate. That draft scans to 100% yet can
    # never submit (remove_incomplete_orders empties it at submit time —
    # PL-54830). Drop partially-covered orders NOW; the caller's soNames diff
    # reports them as skipped.
    need = {}
    # Orders we deliberately left off above are not "partially stripped" — they
    # were never on the document. Counting them here would flag every one as
    # partial and trigger a pointless re-save of a list that is already correct.
    dropped_names = {d["order"] for d in dropped}
    for so in sos:
        if so.name in dropped_names:
            continue
        for it in _pick_lines(so):
            pending = (it.qty or 0) - (it.delivered_qty or 0)
            if pending > 0:
                need[(so.name, it.item_code)] = need.get((so.name, it.item_code), 0) + pending
    got = {}
    for l in pl.locations:
        if l.sales_order:
            got[(l.sales_order, l.item_code)] = got.get((l.sales_order, l.item_code), 0) + float(l.qty or 0)
    partial = {so_name for (so_name, code), q in need.items()
               if got.get((so_name, code), 0) < q}
    if partial:
        keep = [l for l in pl.locations if l.sales_order not in partial]
        if not keep:
            # Nothing whole remains — kill the draft entirely (the caller
            # rolls back / falls back per order and records the reason).
            raise frappe.ValidationError(
                "stock validation stripped required lines — items only in "
                "excluded zones (e.g. SLOW ZONE)?")
        pl.set("locations", keep)
        pl.save()

    on_pl = {l.sales_order for l in pl.locations if l.sales_order}
    return {"pl": pl.name, "orders": len(on_pl),
            "items": len(pl.locations), "soNames": sorted(on_pl),
            "dropped": dropped}


def _short_err(e):
    msg = frappe.utils.strip_html(str(getattr(e, "message", None) or e) or "")
    return (msg.split("\n")[0][:160]).strip() or type(e).__name__


def _build_pick_list(orders, picker=None):
    """One combined draft Pick List from a batch of orders. Resilient by design:
    orders that are stale (already picked / in-flow) are gated out first, and if
    the combined insert still fails on live stock (reserved, or already locked in
    another open pick list), it falls back to per-order inserts — skipping only
    the orders that truly can't be picked. Never 417s the whole batch for one
    bad order. Returns {pl, orders, items, skipped, pls}."""
    # Coerce to trimmed strings and de-duplicate (preserve order). A repeated
    # name would otherwise append the same SO's lines twice — over-picking the
    # combined list, or spawning a second pick list for it in the fallback
    # (which bypasses _pick_gate). "Ship together" can pass repeats on double-tap.
    seen, clean = set(), []
    for o in (orders or []):
        o = str(o).strip() if o is not None else ""
        if o and o not in seen:
            seen.add(o)
            clean.append(o)
    orders = clean
    if not orders:
        frappe.throw("No orders selected.")
    if len(orders) > 120:
        frappe.throw("Too many orders for one pick list (max 120).")

    sos, skipped = [], []
    for name in orders:
        reason = _pick_gate(name)
        if reason:
            skipped.append({"order": name, "reason": reason})
        else:
            sos.append(frappe.get_doc("Sales Order", name))
    if not sos:
        detail = "; ".join(f"{s['order']} — {s['reason']}" for s in skipped[:4])
        frappe.throw("None of the selected orders can be picked (already picked or "
                     f"in the flow): {detail}")

    # Serialize allocation+insert: a manual create racing the autopilot must
    # not hand the same free stock to two batches (the loser would shrink
    # silently at save time).
    from logistics_portal.api.locks import named_lock
    with named_lock("pl_create", timeout=30):
        return _allocate_and_insert(sos, skipped, picker)


def _sre_by_order(item_codes):
    """Active Stock Reservation Entry qty per (sales_order, item_code) — stock
    ERPNext has LOCKED to a specific order. Bin.reserved_qty does NOT reflect
    these (243 (item,wh) pairs on prod hold an SRE with reserved_qty=0 on the
    bin), so availability that ignores them overstates free stock and the pick
    save then throws '{n} units of Item {x} is not available'."""
    if not item_codes:
        return {}
    m = {}
    for r in frappe.db.sql(
            """SELECT voucher_no AS so, item_code, SUM(reserved_qty - delivered_qty) AS q
               FROM `tabStock Reservation Entry`
               WHERE docstatus = 1 AND status NOT IN ('Delivered', 'Cancelled')
                 AND voucher_type = 'Sales Order' AND item_code IN %s
               GROUP BY voucher_no, item_code""",
            (tuple(item_codes),), as_dict=True):
        if float(r.q or 0) > 0:
            m[(r.so, r.item_code)] = float(r.q or 0)
    return m


_CROSSDOCK_WH = "Cross-dock - JM"


def _crossdock_claims(item_codes):
    """(sales_order, item_code) -> units in Cross-dock that are that order's
    by its own documents: received there on the order's PO, less what the
    order already shipped, less what already rides a pick list for it.

    Why not the Stock Reservation Entry alone: the reservation is cancelled
    the moment the order enters picking (_release_order_reservations — ERPNext
    cannot pick reserved batch stock even for its owner) and nothing puts it
    back when the order leaves the list again. From then on the piece was
    free stock, and the next order wanting the item took it — an order whose
    own PO was still "To Receive". Measured 2026-10-15: 14 lines since 10-01
    shipped on another order's piece; six confirmed orders (#264893,
    #264265, #263791, #265153, #264876, #264817) were left "received" with
    their piece gone, and the takers' own pieces, arriving later, matched
    nobody at Cross-dock in. The documents cannot be released by accident.

    Only live orders hold a claim (confirmed, not closed): a cancelled order's
    piece is unowned and serves whoever needs it. Claims are capped by what
    the bin really holds, oldest receipt first."""
    owed, room = _crossdock_owed(item_codes)
    claims = {}
    for so, code, q in owed:
        take = min(q, max(room.get(code, 0), 0))
        if take > 0:
            claims[(so, code)] = take
            room[code] = room.get(code, 0) - take
    return claims


def crossdock_missing(item_codes):
    """(sales_order, item_code) -> units the order's documents say are in
    Cross-dock but the bin no longer holds for it: received, not shipped, not
    on a list — and gone from the books. A count that zeroed the bin does
    this (MAT-RECO-2026-22930, 2026-10-09: mov34/mov41 counted 0 while #263791
    and #264265 were each owed a received piece; one turned up on 10-16 and
    Cross-dock in told the counter to hand it back to the supplier)."""
    claims = _crossdock_claims(item_codes)
    owed, _ = _crossdock_owed(item_codes)
    out = {}
    for so, code, q in owed:
        short = q - claims.get((so, code), 0)
        if short > 1e-9:
            out[(so, code)] = short
    return out


def _crossdock_owed(item_codes):
    """([(so, code, units owed)] oldest receipt first, {code: bin room}) — the
    uncapped side of _crossdock_claims: what each live order's documents say
    Cross-dock holds for it, and what the bin holds beyond draft lists."""
    codes = tuple({c for c in (item_codes or []) if c})
    if not codes:
        return [], {}
    room = _crossdock_room(codes)
    since = str(frappe.utils.add_days(frappe.utils.nowdate(), -60))
    rec = frappe.db.sql(
        """SELECT poi.sales_order AS so, pri.item_code AS code, SUM(pri.stock_qty) AS q,
                  MIN(pr.creation) AS at
           FROM `tabPurchase Receipt Item` pri
           JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
           JOIN `tabPurchase Order Item` poi ON poi.name = pri.purchase_order_item
           JOIN `tabSales Order` so ON so.name = poi.sales_order
           WHERE pr.docstatus = 1 AND pr.is_return = 0 AND pri.warehouse = %s
             AND pri.item_code IN %s AND pr.posting_date >= %s
             AND so.docstatus = 1 AND so.custom_sales_status = 'Confirmed'
             AND so.status NOT IN ('Closed', 'Completed', 'Cancelled', 'On Hold')
           GROUP BY poi.sales_order, pri.item_code""", (_CROSSDOCK_WH, codes, since), as_dict=True)
    if not rec:
        return [], room
    sos = tuple({r.so for r in rec})
    gone = {}
    for r in frappe.db.sql(
            """SELECT dni.against_sales_order AS so, dni.item_code AS code, SUM(dni.stock_qty) AS q
               FROM `tabDelivery Note Item` dni JOIN `tabDelivery Note` d ON d.name = dni.parent
               WHERE d.docstatus = 1 AND d.is_return = 0
                 AND dni.against_sales_order IN %s AND dni.item_code IN %s
               GROUP BY dni.against_sales_order, dni.item_code""", (sos, codes), as_dict=True):
        gone[(r.so, r.code)] = gone.get((r.so, r.code), 0) + flt(r.q)
    for r in frappe.db.sql(
            """SELECT pli.sales_order AS so, pli.item_code AS code, SUM(pli.stock_qty) AS q
               FROM `tabPick List Item` pli JOIN `tabPick List` p ON p.name = pli.parent
               WHERE p.docstatus = 0 AND pli.sales_order IN %s AND pli.item_code IN %s
               GROUP BY pli.sales_order, pli.item_code""", (sos, codes), as_dict=True):
        gone[(r.so, r.code)] = gone.get((r.so, r.code), 0) + flt(r.q)
    owed = []
    for r in sorted(rec, key=lambda x: str(x.at)):
        q = flt(r.q) - gone.get((r.so, r.code), 0)
        if q > 0:
            owed.append((r.so, r.code, q))
    return owed, room


def _crossdock_room(codes):
    """{code: units} the Cross-dock bin holds that a draft list has not
    already taken."""
    room = {r[0]: flt(r[1]) for r in frappe.db.sql(
        "SELECT item_code, actual_qty FROM `tabBin` WHERE warehouse = %s AND item_code IN %s",
        (_CROSSDOCK_WH, codes))}
    for r in frappe.db.sql(
            """SELECT pli.item_code, SUM(pli.stock_qty) FROM `tabPick List Item` pli
               JOIN `tabPick List` p ON p.name = pli.parent
               WHERE p.docstatus = 0 AND pli.warehouse = %s AND pli.item_code IN %s
               GROUP BY pli.item_code""", (_CROSSDOCK_WH, codes)):
        room[r[0]] = room.get(r[0], 0) - flt(r[1])
    return room


def _crossdock_split(item_codes):
    """(claims, unowned, waiting) for Cross-dock: who a piece there belongs
    to, and who must not be handed one that belongs to nobody.

    A Cross-dock piece is bought for one order and leaves with that order --
    the claims already said so, but a piece with NO live claim (its order
    cancelled or closed, or a unit the books hold beyond every receipt) was
    free stock, and the next order wanting the item took it. Measured
    2026-10-31: since the claims shipped (10-16) 15 lines left Cross-dock on
    an order with no receipt of its own, 14 of them orders whose OWN PO was
    still To Receive (e.g. #268660 took SAL-ORD-2026-04550's piece on 10-29
    at 19:07; 04550 is still waiting). The supplier then sends the taker's
    piece too, and it matches nobody. Today 45 of 115 units in the bin are
    unowned, 15 of them on items an order is still waiting on its PO for.

    So: claims go to their owner; an unowned unit may go only to an order
    that is NOT waiting on its own open PO line for that item.
      claims   {(so, code): units}   (see _crossdock_claims)
      unowned  {code: units}         bin room beyond every claim
      waiting  {(so, code)}          open PO line, not fully received"""
    codes = tuple({c for c in (item_codes or []) if c})
    if not codes:
        return {}, {}, set()
    owed, room = _crossdock_owed(codes)
    left = dict(room)
    claims = {}
    for so, code, q in owed:              # same capping as _crossdock_claims
        take = min(q, max(left.get(code, 0), 0))
        if take > 0:
            claims[(so, code)] = take
            left[code] = left.get(code, 0) - take
    unowned = {code: q for code, q in left.items() if q > 1e-9}
    waiting = set()
    if unowned:
        for so, code in frappe.db.sql(
                """SELECT COALESCE(NULLIF(poi.sales_order, ''), po.custom_sales_order), poi.item_code
                   FROM `tabPurchase Order Item` poi
                   JOIN `tabPurchase Order` po ON po.name = poi.parent
                   WHERE po.docstatus = 1 AND po.status NOT IN ('Closed', 'Completed', 'Cancelled')
                     AND poi.received_qty < poi.qty AND poi.item_code IN %s""",
                (tuple(unowned),)):
            if so:
                waiting.add((so, code))
    return claims, unowned, waiting


_SECTION_LIKE = "CN - %"


def _section_claims(item_codes):
    """({(so, code, section): units}, {(code, section): unowned units}) —
    the Cross-dock claim, for a piece bought for one order but received into
    its supplier's consignment section.

    A Hybrid supplier (Awani) is bought per order like Cross-dock, but Goods
    In routes the piece to its section CN - Awani - JM, and nothing there
    said whose it was: the next order wanting the item picked it. Measured
    2026-12-15: #279427's DM7730 was received on 12-02 14:38 (MAT-PRE-2026-
    06162) and left that night on #279813; the next two received for
    SAL-ORD-2026-07160 and #281771 went to #280868 and #282490. Of 112 live
    lines whose own piece was received into a section in 30 days, 40 found
    the section empty; over 60 days 86 lines are owed and only 43 still
    have their piece on the shelf. Same rule as Cross-dock, read from the documents:
    received there on the order's PO, less what the order shipped or has on
    a draft list FROM that section, capped by what the section holds, oldest
    receipt first. Only live confirmed orders hold a claim. Unowned section
    stock stays common stock — the supplier's placed goods are sold to
    anyone, so no "waiting" rule here."""
    codes = tuple({c for c in (item_codes or []) if c})
    if not codes:
        return {}, {}
    since = str(frappe.utils.add_days(frappe.utils.nowdate(), -60))
    rec = frappe.db.sql(
        """SELECT poi.sales_order AS so, pri.item_code AS code, pri.warehouse AS wh,
                  SUM(pri.stock_qty) AS q, MIN(pr.creation) AS at
           FROM `tabPurchase Receipt Item` pri
           JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
           JOIN `tabPurchase Order Item` poi ON poi.name = pri.purchase_order_item
           JOIN `tabSales Order` so ON so.name = poi.sales_order
           WHERE pr.docstatus = 1 AND pr.is_return = 0 AND pri.warehouse LIKE %s
             AND pri.item_code IN %s AND pr.posting_date >= %s
             AND so.docstatus = 1 AND so.custom_sales_status = 'Confirmed'
             AND so.status NOT IN ('Closed', 'Completed', 'Cancelled', 'On Hold')
           GROUP BY poi.sales_order, pri.item_code, pri.warehouse""",
        (_SECTION_LIKE, codes, since), as_dict=True)
    if not rec:
        return {}, {}
    sos = tuple({r.so for r in rec})
    gone = {}
    for r in frappe.db.sql(
            """SELECT dni.against_sales_order AS so, dni.item_code AS code, dni.warehouse AS wh,
                      SUM(dni.stock_qty) AS q
               FROM `tabDelivery Note Item` dni JOIN `tabDelivery Note` d ON d.name = dni.parent
               WHERE d.docstatus = 1 AND d.is_return = 0 AND dni.warehouse LIKE %s
                 AND dni.against_sales_order IN %s AND dni.item_code IN %s
               GROUP BY dni.against_sales_order, dni.item_code, dni.warehouse""",
            (_SECTION_LIKE, sos, codes), as_dict=True):
        gone[(r.so, r.code, r.wh)] = gone.get((r.so, r.code, r.wh), 0) + flt(r.q)
    for r in frappe.db.sql(
            """SELECT pli.sales_order AS so, pli.item_code AS code, pli.warehouse AS wh,
                      SUM(pli.stock_qty) AS q
               FROM `tabPick List Item` pli JOIN `tabPick List` p ON p.name = pli.parent
               WHERE p.docstatus = 0 AND pli.warehouse LIKE %s
                 AND pli.sales_order IN %s AND pli.item_code IN %s
               GROUP BY pli.sales_order, pli.item_code, pli.warehouse""",
            (_SECTION_LIKE, sos, codes), as_dict=True):
        gone[(r.so, r.code, r.wh)] = gone.get((r.so, r.code, r.wh), 0) + flt(r.q)
    pairs = {(r.code, r.wh) for r in rec}
    room = {pair: 0.0 for pair in pairs}
    for r in frappe.db.sql(
            """SELECT item_code, warehouse, actual_qty FROM `tabBin`
               WHERE warehouse LIKE %s AND item_code IN %s""", (_SECTION_LIKE, codes)):
        if (r[0], r[1]) in room:
            room[(r[0], r[1])] = flt(r[2])
    for r in frappe.db.sql(
            """SELECT pli.item_code, pli.warehouse, SUM(pli.stock_qty) FROM `tabPick List Item` pli
               JOIN `tabPick List` p ON p.name = pli.parent
               WHERE p.docstatus = 0 AND pli.warehouse LIKE %s AND pli.item_code IN %s
               GROUP BY pli.item_code, pli.warehouse""", (_SECTION_LIKE, codes)):
        if (r[0], r[1]) in room:
            room[(r[0], r[1])] -= flt(r[2])
    claims = {}
    for r in sorted(rec, key=lambda x: str(x.at)):
        q = flt(r.q) - gone.get((r.so, r.code, r.wh), 0)
        take = min(q, max(room.get((r.code, r.wh), 0), 0))
        if take > 0:
            claims[(r.so, r.code, r.wh)] = take
            room[(r.code, r.wh)] -= take
    return claims, {k: v for k, v in room.items() if v > 1e-9}


def _with_claims(sre, item_codes):
    """Reservations plus Cross-dock and section claims: one unit is one hold,
    so an order's hold on an item is the larger of its reservation and its
    claims."""
    held = dict(_crossdock_claims(item_codes))
    for (so, code, _wh), q in _section_claims(item_codes)[0].items():
        held[(so, code)] = held.get((so, code), 0) + q
    for k, q in held.items():
        if q > sre.get(k, 0):
            sre[k] = q
    return sre


def _release_order_reservations(sos):
    """A pick list is the PHYSICAL claim; the paper reservation hands over.

    Why (2026-09-11): four live orders whose only unit was reserved FOR THEM
    sat unpickable — ERPNext's batched availability nets ALL Stock
    Reservation Entries out and the pick list cannot allocate reserved batch
    stock even to the order that reserved it (verified in the v15 resolver:
    no own-reservation path for batched items). So the moment an order
    enters picking, its own active reservations are cancelled with a
    witness comment — the reservation did its job (it held the unit until
    fulfillment started) and the pick list carries the claim from here.
    Batch-truth caches for the released items are flushed so the allocator
    sees the freed unit immediately."""
    names = [so.name for so in sos]
    if not names:
        return
    rows = frappe.db.sql(
        """SELECT name, voucher_no, item_code FROM `tabStock Reservation Entry`
           WHERE docstatus = 1 AND status NOT IN ('Delivered', 'Cancelled')
             AND voucher_type = 'Sales Order' AND voucher_no IN %s""",
        (tuple(names),), as_dict=True)
    if not rows:
        return
    cache = frappe.cache()
    released = {}
    for r in rows:
        try:
            doc = frappe.get_doc("Stock Reservation Entry", r.name)
            doc.flags.ignore_permissions = True
            doc.cancel()
            released.setdefault(r.voucher_no, []).append(r.name)
            cache.delete_value(f"lp_bt_{r.item_code}")
        except Exception:
            # A reservation that will not cancel must not block the batch —
            # its order will simply drop at the coverage gate as before.
            frappe.log_error(frappe.get_traceback()[:2000],
                             "release_order_reservations")
    for so_name, sre_names in released.items():
        try:
            frappe.get_doc("Sales Order", so_name).add_comment(
                "Comment",
                "Stock reservation released on entering picking ("
                + ", ".join(sre_names) + ") — the pick list carries the claim.")
        except Exception:
            pass


def _allocate_and_insert(sos, skipped, picker):
    # Apply the controller's own rule OURSELVES, up front: an order rides the
    # combined list only if FREE stock fully covers it after the orders before
    # it took theirs (ecommerce_integrations' remove_incomplete_orders drops
    # partially-covered orders and throws when a combined doc empties out —
    # that throw is what shattered a batch into one-order lists on 2026-07-15).
    # Uncoverable orders are SKIPPED with a named reason; the rest stay merged.
    # The orders' own reservations hand over to the pick list FIRST — see
    # _release_order_reservations.
    _release_order_reservations(sos)
    item_codes = {it.item_code for so in sos for it in _pick_lines(so)}
    totals = _available_totals(item_codes)
    # Two ledgers, spent together. `ceiling` is what physically exists and can
    # be picked; `shared` is the part of it nobody has reserved. A Stock
    # Reservation Entry does not touch Bin.reserved_qty on this instance
    # (verified: all 62 live SRE bins carry reserved_qty 0), so reserved stock
    # IS inside `totals` and its owner may have it back — but only up to what
    # the ceiling says exists.
    #
    # The old code kept one number and added the order's own reservation on top
    # of it after flooring at zero, which invents a unit whenever `totals` was
    # zeroed for a reason unrelated to reservations — a draft holding the piece,
    # the batch ledger answering nothing, a shelf a picker found empty.
    # Measured 2026-09-09 on the live pool: 31 of 126 orders were told they
    # could be picked on stock that is not there. Reservations decide WHO gets
    # a unit, never how many exist.
    # The orders' own Cross-dock pieces stay theirs after the release above:
    # the claim is read from the receipts, not from the reservation.
    sre = _with_claims(_sre_by_order(item_codes), item_codes)
    # Unowned Cross-dock units: a third pool, closed to orders still waiting
    # on their own PO for the item (see _crossdock_split).
    _c, xd_left, xd_waiting = _crossdock_split(item_codes)
    xd_left = dict(xd_left)
    ceiling, shared = {}, {}
    for code in item_codes:
        ceiling[code] = max(0.0, float(totals.get(code, 0)))
        shared[code] = ceiling[code]
    for (_so, code), q in sre.items():
        shared[code] = shared.get(code, 0) - float(q)
    for code, q in xd_left.items():
        shared[code] = shared.get(code, 0) - float(q)
    for code in shared:
        if shared[code] < 0:
            shared[code] = 0.0
    used_own = {}
    covered = []
    for so in sos:
        need = {}
        for it in _pick_lines(so):
            pending = (it.qty or 0) - (it.delivered_qty or 0)
            if pending > 0:
                need[it.item_code] = need.get(it.item_code, 0) + pending
        if not need:
            skipped.append({"order": so.name, "reason": "nothing pending to pick"})
            continue
        plan, short = {}, None
        for c, q in need.items():
            if ceiling.get(c, 0) < q:
                short = c              # the pieces simply are not there
                break
            own = max(0.0, sre.get((so.name, c), 0) - used_own.get((so.name, c), 0))
            use_own = min(q, own)
            rem = q - use_own          # the part that must come from shared free stock
            from_shared = min(rem, shared.get(c, 0))
            from_xd = rem - from_shared
            if from_xd > 1e-9 and ((so.name, c) in xd_waiting or xd_left.get(c, 0) < from_xd):
                short = c              # what is left is reserved to somebody else
                break
            plan[c] = (use_own, from_shared, from_xd)
        if short:
            skipped.append({"order": so.name, "reason": f"insufficient stock ({short})"})
            continue
        for c, (use_own, from_shared, from_xd) in plan.items():
            used_own[(so.name, c)] = used_own.get((so.name, c), 0) + use_own
            # The piece leaves the building either way, so the ceiling always
            # pays the full quantity; only the shared half is spared when the
            # order draws on its own reservation.
            ceiling[c] = ceiling.get(c, 0) - (use_own + from_shared + from_xd)
            shared[c] = shared.get(c, 0) - from_shared
            xd_left[c] = xd_left.get(c, 0) - from_xd
        covered.append(so)
    sos = covered
    if not sos:
        detail = "; ".join(f"{s['order']} — {s['reason']}" for s in skipped[:4])
        frappe.throw("None of the selected orders has full stock coverage: " + detail)

    # Happy path: one combined pick list.
    combined_err = ""
    try:
        r = _insert_one(sos, picker)
        # The controller's validate may still drop an order our estimate
        # accepted (its availability source differs at the margin) — the doc
        # saves without it, SILENTLY. Diff requested vs saved and say so.
        on_pl = set(r.pop("soNames", []))
        ours = r.pop("dropped", [])
        skipped.extend(ours)
        named = {d["order"] for d in ours}
        for so in sos:
            if so.name not in on_pl and so.name not in named:
                skipped.append({"order": so.name,
                                "reason": "dropped by stock validation on save"})
        return {**r, "skipped": skipped, "pls": [r["pl"]]}
    except Exception as e:
        frappe.db.rollback()
        # This used to be swallowed silently — the 2026-07-15 mystery of
        # "why did my batch become 13 one-order lists" with zero trace.
        combined_err = _short_err(e)
        frappe.log_error(frappe.get_traceback(),
                         "logistics_portal.combined_insert_fell_back")

    # SHRINK AND RETRY — one list, minus the order that blocked it.
    #
    # This used to insert per order, which is how a batch of 30 became 30 lists
    # (measured 2026-08-31: 57 of 79 lists that day, in bursts inside a single
    # second). Splitting was never the right answer: the desk does not do it.
    # On the desk, ee's own remove_incomplete_orders quietly DROPS the orders
    # that lack full stock, warns which ones, and saves ONE list with the rest.
    # The only case it refuses outright is a document that ends up empty.
    #
    # So mirror that: find the order the failure names, drop just that one, and
    # rebuild the combined list. Each round removes at least one order, so the
    # loop is bounded by the batch size; a failure that names nobody costs one
    # extra attempt and then stops.
    attempts = 0
    pool = list(sos)
    while pool and attempts < min(len(sos), 12):
        attempts += 1
        culprit = _blamed_order(combined_err, pool)
        if culprit is None:
            # Nothing identifiable — drop the order that needs the scarcest
            # item, which is the one most likely to be starving the others.
            culprit = pool[-1]
        pool = [so for so in pool if so.name != culprit.name]
        skipped.append({"order": culprit.name,
                        "reason": f"kept off the list — {combined_err}"})
        if not pool:
            break
        try:
            r = _insert_one(pool, picker)
            on_pl = set(r.pop("soNames", []))
            ours = r.pop("dropped", [])
            skipped.extend(ours)
            named = {d["order"] for d in ours}
            for so in pool:
                if so.name not in on_pl and so.name not in named:
                    skipped.append({"order": so.name,
                                    "reason": "dropped by stock validation on save"})
            return {**r, "skipped": skipped, "pls": [r["pl"]],
                    "fellBack": f"one order kept off ({attempts} retr"
                                f"{'y' if attempts == 1 else 'ies'})"}
        except Exception as e:
            frappe.db.rollback()
            combined_err = _short_err(e)

    detail = "; ".join(f"{s['order']} — {s['reason']}" for s in skipped[:4])
    frappe.throw(f"Couldn't pick any of the selected orders — {detail}")


def _blamed_order(err, sos):
    """Which order in the batch the controller's message points at.

    ee names the item (and sometimes the sales order) in its throw; matching on
    that removes exactly the blocker instead of guessing. Returns None when the
    message identifies nobody."""
    e = err or ""
    for so in sos:
        if so.name and so.name in e:
            return so
    # Otherwise: the item code is in the message — blame the order that needs
    # the most of it, since that is the one the availability check tripped on.
    hit = None
    for so in sos:
        for it in _pick_lines(so):
            if it.item_code and str(it.item_code) in e:
                need = (it.qty or 0) - (it.delivered_qty or 0)
                if not hit or need > hit[1]:
                    hit = (so, need)
    return hit[0] if hit else None


@frappe.whitelist()
def submit_pick_list(name):
    """Submit a draft Pick List. ecommerce_integrations creates the Delivery
    Note + carrier AWB + label on submit, so this single action completes the
    whole downstream chain from the portal — no desk needed. Assigned picker,
    the list owner, or a dispatcher/manager only. Returns the DN + AWB."""
    from logistics_portal.api.auth import resolve_role
    if not frappe.db.exists("Pick List", name):
        frappe.throw("Unknown pick list.")
    pl = frappe.get_doc("Pick List", name)
    role = resolve_role(frappe.session.user)
    owner_or_picker = frappe.session.user in (pl.get("custom_assigned_picker"), pl.owner)
    if role not in ("dispatcher", "manager") and not owner_or_picker:
        frappe.throw("Only the assigned picker or a dispatcher can submit this pick list.",
                     frappe.PermissionError)
    if pl.docstatus == 1:
        frappe.throw("This pick list is already submitted.")
    if pl.docstatus == 2:
        frappe.throw("This pick list is cancelled.")
    # capture enforcement needs a picker on submit; default to the actor.
    if frappe.get_meta("Pick List").has_field("custom_assigned_picker") \
            and not pl.get("custom_assigned_picker"):
        pl.db_set("custom_assigned_picker", frappe.session.user, update_modified=False)
        pl.reload()
    # Bring picked_qty up to what was actually scanned before ERPNext checks it.
    # Two reasons this is here and not only in scan_pick:
    #   - lists scanned on a PDA before this fix shipped are sitting on the
    #     floor right now with custom_scanned_qty set and picked_qty at 0, and
    #     nobody is going to re-scan them;
    #   - report_short_pick pulls a whole order's lines off the list, so what
    #     remains at submit is by construction fully picked.
    # Never lowers anything: a line already at or above its scan count is left
    # alone, so a desk-filled picked_qty is not clawed back.
    frappe.db.sql(
        """UPDATE `tabPick List Item`
           SET picked_qty = COALESCE(custom_scanned_qty,0) * COALESCE(conversion_factor,1)
           WHERE parent = %s
             AND COALESCE(custom_scanned_qty,0) * COALESCE(conversion_factor,1)
                 > COALESCE(picked_qty,0)""", (name,))
    # An order that already shipped on ANOTHER list cannot be picked again, and
    # leaving its row here kills the whole submit: ERPNext sums picked_qty per
    # sales-order line across every list and throws "Total Picked Quantity 2.0
    # is more than ordered qty 1.0", taking the other eight orders down with it
    # (PL-55780, 2026-09-09 — J-005142 sat on this draft and on PL-55790, which
    # was submitted, labelled and delivered in the meantime).
    #
    # It happens because the portal is not the only door. _pick_gate refuses an
    # order that is already on a list, but a pick list built in the Desk never
    # meets that gate — and on the day this was found, 70 of the day's lists
    # were made there by two accounts with no portal role. Guarding at submit
    # covers every door instead of only ours.
    dupes = frappe.db.sql(
        """SELECT pli.name AS row_name, pli.sales_order AS so, pli.item_code AS code,
                  soi.qty AS ordered,
                  COALESCE((SELECT SUM(o.picked_qty) FROM `tabPick List Item` o
                            JOIN `tabPick List` op ON op.name = o.parent
                             AND op.docstatus = 1
                            WHERE o.sales_order_item = pli.sales_order_item), 0) AS elsewhere
           FROM `tabPick List Item` pli
           JOIN `tabSales Order Item` soi ON soi.name = pli.sales_order_item
           WHERE pli.parent = %s AND pli.sales_order_item IS NOT NULL
           HAVING elsewhere >= ordered AND ordered > 0""", (name,), as_dict=True)
    dropped = []
    if dupes:
        keep = [l for l in pl.get("locations")
                if l.name not in {d.row_name for d in dupes}]
        dropped = sorted({d.so for d in dupes})
        if not keep:
            frappe.throw(
                "Every order on this list was already picked on another one: "
                + ", ".join(dropped) + ". Nothing left to submit.")
        pl.set("locations", keep)
        pl.flags.ignore_permissions = True
        pl.save(ignore_permissions=True)
        pl.add_comment(
            "Comment",
            "Removed before submit — already picked on a submitted pick list: "
            + ", ".join(dropped))
        pl.reload()

    # submit() re-writes every child row from the in-memory doc, so the reload
    # is what makes the line above count for anything.
    pl.reload()
    try:
        pl.submit()
    except Exception as e:
        # The toast shows the FIRST server message, and the controller's first
        # message is always its progress note ("Cancelling stock reservation
        # for associated Sales Orders...") — so PL-56650 on 2026-10-09 failed
        # with that note as its only explanation, and nothing was logged. Keep
        # the real error: drop the queued notes, record the trace (after the
        # rollback, or the log row is rolled back with the submit).
        frappe.local.message_log = []
        frappe.db.rollback()
        frappe.log_error(frappe.get_traceback()[:6000], f"submit_pick_list {name}")
        frappe.db.commit()
        if isinstance(e, frappe.TimestampMismatchError):
            frappe.throw("Someone saved this list at the same moment (a scan or another tab). "
                         "Reload it and submit again.")
        # Say what actually went wrong. The controller msgprints "Cancelling
        # stock reservation for associated Sales Orders..." on the way past, and
        # the toast was showing THAT as the reason the submit failed — a
        # progress note presented as a diagnosis, which sent the floor looking
        # at reservations for a problem about quantities.
        frappe.throw(_short_err(e) or "The pick list could not be submitted.")
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_keys("lp_suggest")
    frappe.cache().delete_value("lp_consolidation")
    dn = frappe.db.sql(
        """SELECT MAX(dni.parent) FROM `tabDelivery Note Item` dni
           JOIN `tabPick List Item` pli ON pli.parent=%s AND pli.sales_order=dni.against_sales_order""",
        (name,))[0][0]
    awb = frappe.db.get_value("Delivery Note", dn, "custom_awb") if dn else None
    return {"ok": True, "pl": name, "dn": dn or "", "awb": awb or "",
            "dropped": dropped, "stopped": pl.flags.get("lp_stopped_dropped") or [],
            "removedLines": pl.flags.get("lp_lines_dropped") or []}


@frappe.whitelist()
def assign_picker(name, picker=None):
    """Assign / reassign the picker on a DRAFT pick list. Dispatcher/manager."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can assign pickers.", frappe.PermissionError)
    if not frappe.db.exists("Pick List", name):
        frappe.throw("Unknown pick list.")
    if not frappe.get_meta("Pick List").has_field("custom_assigned_picker"):
        frappe.throw("The assigned-picker field isn't installed.")
    if frappe.db.get_value("Pick List", name, "docstatus") != 0:
        frappe.throw("A picker can only be assigned while the pick list is a draft.")
    picker = (picker or "").strip() or None
    frappe.db.set_value("Pick List", name, "custom_assigned_picker", picker)
    # db_set leaves no Version row — record the assignment as a Comment so the
    # detail timeline (and the desk) show who assigned whom, when.
    if picker:
        try:
            frappe.get_doc({
                "doctype": "Comment", "comment_type": "Comment",
                "reference_doctype": "Pick List", "reference_name": name,
                "content": f"Assigned to {picker}",
            }).insert(ignore_permissions=True)
        except Exception:
            pass
    frappe.cache().delete_value("lp_board_summary")
    return {"ok": True, "picker": picker or ""}


@frappe.whitelist()
def cancel_pick_list(name, reason=None):
    """Delete a DRAFT pick list — frees its orders back to To Pick. Submitted
    lists (which already carry an AWB) are left to the desk. Dispatcher/manager."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can cancel pick lists.", frappe.PermissionError)
    if not frappe.db.exists("Pick List", name):
        frappe.throw("Unknown pick list.")
    ds = frappe.db.get_value("Pick List", name, "docstatus")
    if ds == 2:
        frappe.throw("This pick list is already cancelled.")
    if ds == 1:
        frappe.throw("Submitted pick lists already have an AWB — cancel them in ERPNext.")
    frappe.delete_doc("Pick List", name, ignore_permissions=False)
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_keys("lp_suggest")
    frappe.cache().delete_value("lp_consolidation")
    return {"ok": True}


@frappe.whitelist()
def bulk_pick_lists(action, names=None, picker=None):
    """Bulk operations on DRAFT pick lists: 'cancel' (delete, frees the orders
    back to the pool) or 'assign' (set the picker). Per-item failures don't
    abort the rest — the response says exactly what happened to each one.
    Dispatcher/manager only."""
    import json
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can bulk-edit pick lists.",
                     frappe.PermissionError)
    if isinstance(names, str):
        names = json.loads(names)
    names = list(dict.fromkeys(str(n).strip() for n in (names or []) if str(n).strip()))
    if not names:
        frappe.throw("Select at least one pick list.")
    if len(names) > 200:
        frappe.throw("Too many at once (max 200).")
    if action not in ("cancel", "assign"):
        frappe.throw("Unknown bulk action.")
    if action == "assign":
        picker = (picker or "").strip()
        if not picker or not frappe.db.exists("User", picker):
            frappe.throw("Pick a picker.")
        if not frappe.get_meta("Pick List").has_field("custom_assigned_picker"):
            frappe.throw("The assigned-picker field isn't installed.")

    done, failed = 0, []
    for name in names:
        try:
            ds = frappe.db.get_value("Pick List", name, "docstatus")
            if ds is None:
                raise frappe.ValidationError("unknown pick list")
            if ds != 0:
                raise frappe.ValidationError(
                    "not a draft — submitted lists already carry an AWB")
            if action == "cancel":
                frappe.delete_doc("Pick List", name, ignore_permissions=True)
            else:
                frappe.db.set_value("Pick List", name, "custom_assigned_picker",
                                    picker)
                frappe.get_doc({
                    "doctype": "Comment", "comment_type": "Comment",
                    "reference_doctype": "Pick List", "reference_name": name,
                    "content": f"Assigned to {picker} (bulk)",
                }).insert(ignore_permissions=True)
            done += 1
            if done % 50 == 0:
                frappe.db.commit()
        except Exception as e:
            frappe.db.rollback()
            failed.append({"name": name, "error": _short_err(e)})
    frappe.db.commit()
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_keys("lp_suggest")
    frappe.cache().delete_value("lp_consolidation")
    return {"ok": True, "action": action, "done": done, "failed": failed}


# ---------------------------------------------------------------------------
# Draft radar — stock a draft pick list is sitting on
# ---------------------------------------------------------------------------
# A draft holds its rows out of the pool: _available_totals subtracts exactly
# `qty - picked_qty` for every open draft, so an abandoned one quietly shrinks
# what the Orders board can call ready. Nobody was watching that number.
#
# Thresholds are measured, not guessed. Real draft lifetimes over 14 days (751
# lists, taken from the Version row that flips docstatus 0→1, because a pick
# list's `modified` keeps moving long after it is submitted): p50 67 min, p75
# 3.3h, p90 17.6h, p99 48h. Longer than 12h is one draft in eight — normal
# overnight work. Longer than 24h is one in twenty-seven, and that is the line
# where "still being picked" stops being the likely explanation.
_CO = "Justyol Morocco"
_DRAFT_WATCH_H = 12
_DRAFT_STALE_H = 24
_DRAFT_RADAR_KEY = "lp_draft_radar"


def _draft_rows():
    """Every open draft with what it is holding. Read-only.

    Age, not idleness. `scan_pick` writes picked_qty with a raw UPDATE and
    never touches the parent's `modified`, so a list being picked this minute
    looks untouched since it was created — an "idle for 6h" column built on
    that field would be fiction. What CAN be observed is progress: a draft with
    nothing picked was never started, which is a different problem from one a
    picker began and walked away from, and only the first is safe to release.
    """
    from frappe.utils import now_datetime
    # The SITE clock as a bound parameter: the DB server runs on its own
    # time zone, and NOW() there has made fresh rows read as negative-aged.
    now = str(now_datetime())[:19]
    rows = frappe.db.sql(
        """SELECT pl.name,
                  COALESCE(NULLIF(pl.custom_assigned_picker,''), pl.owner) AS picker,
                  TIMESTAMPDIFF(HOUR, pl.creation, %s) AS age_h,
                  COUNT(DISTINCT pli.sales_order) AS orders,
                  COUNT(*) AS rows_n,
                  SUM(GREATEST(pli.qty - COALESCE(pli.picked_qty,0), 0)) AS held,
                  SUM(COALESCE(pli.picked_qty,0)) AS picked
           FROM `tabPick List` pl
           JOIN `tabPick List Item` pli ON pli.parent = pl.name
           WHERE pl.docstatus = 0 AND pl.company = %s
           GROUP BY pl.name
           ORDER BY age_h DESC""", (now, _CO), as_dict=True)

    # Value at risk, per DISTINCT order. Summing grand_total over the item rows
    # would multiply every order by its basket size — the fan-out that has
    # inflated numbers on this codebase before.
    names = [r.name for r in rows]
    val = {}
    if names:
        for r in frappe.db.sql(
                """SELECT pli.parent AS pl, SUM(so.grand_total) AS v
                   FROM (SELECT DISTINCT parent, sales_order FROM `tabPick List Item`
                         WHERE parent IN %s AND sales_order IS NOT NULL) pli
                   JOIN `tabSales Order` so ON so.name = pli.sales_order
                   GROUP BY pli.parent""", (tuple(names),), as_dict=True):
            val[r.pl] = float(r.v or 0)

    out = []
    for r in rows:
        age = int(r.age_h or 0)
        out.append({
            "pl": r.name, "picker": (r.picker or "").split("@")[0],
            "ageH": age, "orders": int(r.orders or 0), "rows": int(r.rows_n or 0),
            "held": int(r.held or 0), "picked": int(r.picked or 0),
            "started": bool((r.picked or 0) > 0),
            "value": round(val.get(r.name, 0.0)),
            "tier": "stale" if age >= _DRAFT_STALE_H
                    else "watch" if age >= _DRAFT_WATCH_H else "live",
        })
    return out


def _draft_totals(rows=None):
    rows = _draft_rows() if rows is None else rows
    t = {"lists": len(rows), "held": 0, "orders": 0, "value": 0,
         "stale": 0, "staleHeld": 0, "watch": 0, "watchHeld": 0,
         "neverStarted": 0}
    for r in rows:
        t["held"] += r["held"]
        t["orders"] += r["orders"]
        t["value"] += r["value"]
        if r["tier"] == "stale":
            t["stale"] += 1
            t["staleHeld"] += r["held"]
        elif r["tier"] == "watch":
            t["watch"] += 1
            t["watchHeld"] += r["held"]
        if r["tier"] != "live" and not r["started"]:
            t["neverStarted"] += 1
    return t


def _draft_history():
    import json as _json
    raw = frappe.db.get_default(_DRAFT_RADAR_KEY)
    if not raw:
        return []
    try:
        v = _json.loads(raw)
        return v if isinstance(v, list) else []
    except Exception:
        return []


@frappe.whitelist()
def draft_radar():
    """What the drafts are holding today, and how that has moved. Read-only."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Not authorized.", frappe.PermissionError)
    rows = _draft_rows()
    now = _draft_totals(rows)
    hist = _draft_history()
    from frappe.utils import nowdate
    prev = None
    for h in reversed(hist):
        if h.get("date") != nowdate():
            prev = h
            break
    delta = None
    if prev:
        delta = {k: now[k] - int(prev.get(k) or 0)
                 for k in ("lists", "held", "orders", "stale", "staleHeld")}
        delta["since"] = prev.get("date")
    return {"now": now, "rows": rows, "history": hist[-30:], "delta": delta,
            "watchH": _DRAFT_WATCH_H, "staleH": _DRAFT_STALE_H}


def snapshot_draft_holds():
    """Daily: one row of history, so the trend is visible rather than inferred.

    Today's picture always reads as normal — measured 2026-09-09, all twenty
    open drafts were under eight hours old. The number worth knowing is whether
    that stays true, and no screenshot answers that.
    """
    import json as _json
    from frappe.utils import nowdate
    t = _draft_totals()
    t["date"] = nowdate()
    hist = [h for h in _draft_history() if h.get("date") != t["date"]]
    hist.append(t)
    kv.set_default(_DRAFT_RADAR_KEY, _json.dumps(hist[-120:]))
    frappe.db.commit()
    return t


def _empty_draft_names(limit=2000):
    """Draft pick lists with zero item rows — pure noise, safe to delete."""
    return [r[0] for r in frappe.db.sql(
        """SELECT pl.name FROM `tabPick List` pl
           WHERE pl.docstatus = 0
             AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` pli
                             WHERE pli.parent = pl.name)
           ORDER BY pl.creation LIMIT %s""", (limit,))]


@frappe.whitelist()
def cleanup_empty_drafts():
    """Bulk-delete draft pick lists that hold NO items (the stripped-empty
    drafts the 2026-07-14 autopilot runaway produced). They lock nothing and
    list nothing — deleting them is pure cleanup. Dispatcher/manager."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can clean up.", frappe.PermissionError)
    names = _empty_draft_names()
    deleted = 0
    for name in names:
        try:
            frappe.delete_doc("Pick List", name, ignore_permissions=True,
                              delete_permanently=False)
            deleted += 1
            if deleted % 200 == 0:
                frappe.db.commit()
        except Exception:
            frappe.db.rollback()
    frappe.db.commit()
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_keys("lp_suggest")
    return {"ok": True, "deleted": deleted,
            "remaining": len(_empty_draft_names(10))}


@frappe.whitelist()
def pickers():
    """The whole picking team with live load. Load counts open (unshipped,
    recent) pick lists whether assigned OR self-created (on production pickers
    create their own PLs, so owner is the real signal). Zero-load pickers are
    included — an empty assignment dropdown helps nobody."""
    try:
        loads = {}
        for r in frappe.db.sql(
            """SELECT COALESCE(NULLIF(custom_assigned_picker,''), owner) AS email,
                      COUNT(*) AS cnt
               FROM `tabPick List`
               WHERE docstatus < 2 AND custom_logistics_status != 'Shipped'
                 AND creation >= DATE_SUB(NOW(), INTERVAL 14 DAY)
               GROUP BY email""",
            as_dict=True,
        ):
            loads[r.email] = int(r.cnt or 0)
        out = []
        for email, pid in _picker_roster().items():
            out.append({
                "id": pid,
                "email": email,
                "name": frappe.db.get_value("User", email, "full_name") or pid.title(),
                "load": loads.get(email, 0),
                "capacity": 15,
            })
        out.sort(key=lambda p: p["load"])
        return out
    except Exception:
        return []


@frappe.whitelist()
def assignment_board():
    """Unassigned ready orders + per-picker live load, for the dispatcher board."""
    return {"unassigned": [], "pickers": pickers()}




# ---------------------------------------------------------------------------
# Smart batching engine — one brain for manual preview AND the autopilot.
# Waterfall: mono-SKU express → single-line aisle run → multi-line zone
# cluster → mixed sweep. Grounded in production: 75% of the to-pick pool is
# single-line, top SKUs repeat 5-10x, shelf warehouses encode aisle/rack/level
# (e.g. "H4B - JM"), and 15% of pending SKUs have no stock (excluded as OOS).
# ---------------------------------------------------------------------------
import re as _re

_SHELF_RE = _re.compile(r"^([A-Z])(\d+)([A-Z])\.? - JM$")


def _ee_rejected():
    """Warehouses ecommerce_integrations' pick controller REFUSES to allocate
    from (its get_rejected_warehouses — SLOW ZONE, STOCK ZONE, old sites...).
    The portal's pickable policy accepted SLOW ZONE, ee's set_item_locations
    then stripped that row at save, and the draft was born covering its order
    only partially — scanning to 100% yet unable to ever submit (PL-54830).
    Creation-time availability must live in the INTERSECTION of both policies."""
    try:
        fn = frappe.get_attr(
            "ecommerce_integrations.overrides.pick_list.get_rejected_warehouses")
        return set(fn() or [])
    except Exception:
        return set()


def _resolve_bins(item_codes):
    """item_code → its best pick location: a shelf bin with stock first
    (aisle-walkable), else any staging bin with stock, else None (OOS)."""
    if not item_codes:
        return {}
    # Locally-pickable only, per the configurable pickable-warehouse policy — so
    # the engine's OOS detection matches the Orders board's Ready/Partial/OOS.
    from logistics_portal.api.warehouses import pickable_condition
    cond, wargs = pickable_condition("warehouse")
    rows = frappe.db.sql(
        "SELECT item_code, warehouse, (actual_qty - reserved_qty) AS avail FROM `tabBin` "
        "WHERE (actual_qty - reserved_qty) > 0 AND item_code IN %s AND " + cond,
        tuple([tuple(item_codes)] + wargs), as_dict=True)
    # Never point a line at a warehouse ee will refuse — that row gets stripped
    # at save and poisons the draft.
    rej = _ee_rejected()
    if rej:
        rows = [r for r in rows if r.warehouse not in rej]
    # Same shelf, same answer. Routing the next picker to a bin somebody just
    # reported empty is how one shelf produced twelve reports in a day. What is
    # withheld is the quantity that was not found, not the whole bin — a pallet
    # holding hundreds does not become empty because one piece was misplaced.
    from logistics_portal.api.short_shelf import active as _short_active
    _empty = _short_active()
    if _empty:
        kept = []
        for r in rows:
            miss = float(_empty.get((r.item_code, r.warehouse), 0))
            if miss:
                r.avail = float(r.avail or 0) - miss
                if r.avail <= 0:
                    continue
            kept.append(r)
        rows = kept

    # Qty already claimed by OPEN DRAFT pick lists is NOT free — ERPNext's
    # set_item_locations subtracts it on save, so ignoring it here made the
    # engine suggest orders whose stock was locked by earlier drafts; those
    # inserts came back stripped-empty and the autopilot re-batched the same
    # orders every 15 minutes (the 602-empty-drafts runaway of 2026-07-14).
    locked = {}
    for r in frappe.db.sql(
            """SELECT pli.item_code, pli.warehouse,
                      SUM(GREATEST(pli.qty - pli.picked_qty, 0)) AS q
               FROM `tabPick List Item` pli
               JOIN `tabPick List` p ON p.name = pli.parent
               WHERE p.docstatus = 0 AND pli.item_code IN %s
               GROUP BY pli.item_code, pli.warehouse""",
            (tuple(item_codes),), as_dict=True):
        locked[(r.item_code, r.warehouse)] = float(r.q or 0)

    # A consignment piece has one lawful home: its own supplier's section. The
    # section is not an aisle bin, so on shelf-vs-staging alone it would rank
    # LAST — exactly backwards. Outrank both: after go-live supplier_portal
    # refuses a Delivery Note that ships consignment goods from anywhere else,
    # so picking from our shelf would fail at submit rather than pick wrong.
    from logistics_portal.api.consignment import sections_for
    sections = sections_for(item_codes)

    best, pool = {}, {}
    for r in rows:
        avail = float(r.avail or 0) - locked.get((r.item_code, r.warehouse), 0)
        if avail <= 0:
            continue
        m = _SHELF_RE.match(r.warehouse or "")
        cand = {
            "bin": r.warehouse,
            "section": sections.get(r.item_code) == r.warehouse,
            "shelf": bool(m),
            "aisle": m.group(1) if m else "STG",
            "walk": (m.group(1), int(m.group(2)), m.group(3)) if m else ("~", 0, ""),
            "qty": avail,
        }
        pool.setdefault(r.item_code, []).append(cand)
        cur = best.get(r.item_code)
        # the owner's section first, then shelf over staging; within the same
        # class prefer more stock
        if not cur or (cand["section"], cand["shelf"], cand["qty"]) \
                > (cur["section"], cur["shelf"], cur["qty"]):
            best[r.item_code] = cand
    # EVERY candidate bin, richest shelf first. One line pinned to one bin was
    # the bug: an item with 1 unit on the shelf and 19 in staging got its whole
    # qty written against the shelf bin, and ee's per-WAREHOUSE check threw
    # "picked quantity 2.0 is greater than available stock 1.0" — which fell the
    # whole batch back to one list per order (57 of 79 lists on 2026-08-31).
    # The batch ledger has the last word, exactly as it does in
    # _available_totals. Without this the two disagreed: the gate refused an
    # order because the batch resolver answered 0 while this function happily
    # handed out a bin for it — and a row placed on stock ee cannot allocate is
    # what it refuses at save with "picked quantity 1.0 is greater than
    # available stock 0.0". Measured 2026-09-09: 6 items in the live pool were
    # being offered bins their batch ledger says are not there.
    truth = _batch_truth(set(pool))
    for code, cands in pool.items():
        cands.sort(key=lambda c: (not c["section"], not c["shelf"],
                                  -c["qty"], c["walk"]))
        cap = truth.get(code)
        if cap is not None:
            room = max(0.0, float(cap))
            kept = []
            for c in cands:
                if room <= 0:
                    break
                take = min(float(c["qty"]), room)
                room -= take
                kept.append({**c, "qty": take})
            cands = kept
        if not cands:
            best.pop(code, None)
            continue
        if code in best:
            # The headline bin has to be one that survived the cap.
            best[code] = {**best[code], **{k: cands[0][k] for k in
                                           ("bin", "section", "shelf", "aisle",
                                            "walk", "qty")}}
            best[code]["pool"] = cands
    return best


def _batch_truth(item_codes):
    """For batch/serial-tracked items, ee's OWN availability (its batch-aware
    resolver) — the final arbiter. Bin can show shelf stock while the batch
    ledger puts the batch in China (boots on E5A: Bin 5, ee 0), so a Bin-based
    estimate passes orders ee will refuse; a whole pool of such items 417'd
    every create on 2026-08-26. Returns {item_code: qty ee will allocate}."""
    if not item_codes:
        return {}
    special = [r[0] for r in frappe.db.sql(
        "SELECT name FROM `tabItem` WHERE name IN %s AND (has_batch_no = 1 OR has_serial_no = 1)",
        (tuple(item_codes),))]
    if not special:
        return {}
    try:
        resolver = frappe.get_attr(
            "ecommerce_integrations.overrides.pick_list.get_available_item_locations")
    except Exception:
        return {}
    # 75% of the live pool is batch-tracked (520/696 measured), and the resolver
    # costs a few queries per item — cache each answer 10 min so the create
    # modal's preview and the 15-min autopilot don't re-pay it every call.
    # Staleness is safe: a stale >0 just falls back to today's throw-and-skip;
    # a stale 0 delays one order by at most one tick.
    cache = frappe.cache()
    out = {}
    for it in special:
        ck = f"lp_bt_{it}"
        hit = cache.get_value(ck)
        if hit is not None:
            out[it] = float(hit)
            continue
        try:
            locs = resolver(it, [], 1000000.0, "Justyol Morocco")
            out[it] = sum(float(l.get("qty") or 0) for l in (locs or []))
        except Exception:
            out[it] = 0.0  # if ee can't answer, it won't allocate either
        cache.set_value(ck, out[it], expires_in_sec=600)
    return out


def _available_totals(item_codes, scope="pick"):
    """item_code → total FREE qty (actual − reserved − open-draft claims).

    Codes in, codes only. Every code here becomes a bind parameter in three
    `IN %s` queries, so one dict or doc that slipped into the list does not
    return a wrong number — it raises "dict can not be used as parameter"
    from deep inside pymysql, which surfaces as a 500 with no clue in it.
    Reproduced on production. This is the single availability contract the
    whole portal reads, so the coercion belongs here rather than in each
    caller.

    `scope` is WHICH QUESTION is being asked, not a second definition of the
    answer — every subtraction below is identical for both:

      "pick"  can a picker take this off a face today? Mirrors the
              controller's full-coverage rule, so the portal can exclude
              uncoverable orders BEFORE the save rejects the whole combined
              document.
      "sell"  can we honour this order at all? Widens the warehouse universe
              to the zones that hold real stock but are shut to picking
              (SLOW ZONE), and drops ee's veto for exactly those zones —
              its veto exists to keep pickers out of them, which says
              nothing about whether the goods are ours to promise.
    """
    if not item_codes:
        return {}
    item_codes = [str(c.get("item_code") or c.get("code") or "") if isinstance(c, dict)
                  else str(c) for c in item_codes]
    item_codes = [c for c in item_codes if c]
    if not item_codes:
        return {}
    from logistics_portal.api.warehouses import (pickable_condition,
                                                 sell_zones, sellable_condition)
    selling = scope == "sell"
    cond, wargs = (sellable_condition("warehouse") if selling
                   else pickable_condition("warehouse"))
    # GREATEST(..., 0) per bin: stale SO reservations leave some bins deeply
    # negative (reserved 27k vs actual 0 on one SKU in production) — a naive
    # SUM goes negative and would flag EVERYTHING as uncoverable. Only bins
    # you can physically pick from count.
    # Per-bin rows (not a SQL SUM) so ee-rejected warehouses can be excluded:
    # stock ee's controller refuses to allocate (SLOW ZONE et al.) is NOT
    # coverage, whatever the portal's own pickable policy says.
    rej = _ee_rejected()
    if selling:
        # The veto is a picking rule. Asked whether we can sell the thing,
        # a pallet ee refuses to route a picker to is still a pallet.
        rej = rej - set(sell_zones())
    # Stock a picker went looking for and could not find is not coverage,
    # whatever the Bin says. Measured 2026-09-09: of 116 items reported empty in
    # a day, 62 still showed pickable stock here — and both the board and the
    # create believed it. The report is per BIN, so the same item in another bin
    # is untouched, and it subtracts the QUANTITY not found rather than the
    # bin's balance: emptying the bin hid all 223 units of one item in PLT
    # because a picker could not find one piece of it.
    from logistics_portal.api.short_shelf import active as _short_active
    empty = _short_active()
    totals = {}
    for r in frappe.db.sql(
            "SELECT item_code, warehouse, GREATEST(actual_qty - reserved_qty, 0) FROM `tabBin` "
            "WHERE item_code IN %s AND " + cond,
            tuple([tuple(item_codes)] + wargs)):
        if r[1] in rej:
            continue
        free = float(r[2] or 0) - float(empty.get((r[0], r[1]), 0))
        if free <= 0:
            continue
        totals[r[0]] = totals.get(r[0], 0) + free
    # Batch/serial items: cap by ee's own batch-aware availability — Bin stock
    # whose batch ledger lives elsewhere is not coverage.
    #
    # RESERVATION-BLIND on purpose (2026-09-11): ee's batch availability nets
    # out Stock Reservation Entries, but availability() subtracts SREs AGAIN
    # downstream and then credits each order its own reservation back — so a
    # piece reserved FOR an order was double-counted out and the credit died
    # on this very cap: four live orders sat in "out of stock" while their
    # own reserved unit was on the shelf. Adding the active SRE sum back
    # makes the batch ceiling mean the same thing as the non-batch one
    # (physical, un-drafted, before reservations), while genuinely-stale
    # bundle holds (which are NOT SREs) stay subtracted.
    bt = _batch_truth(item_codes)
    if bt:
        sre_sum = {r[0]: float(r[1] or 0) for r in frappe.db.sql(
            """SELECT item_code,
                      SUM(reserved_qty - COALESCE(delivered_qty, 0))
               FROM `tabStock Reservation Entry`
               WHERE docstatus = 1 AND status NOT IN ('Delivered', 'Cancelled')
                 AND item_code IN %s
               GROUP BY item_code""", (tuple(bt),))}
        for it, q in bt.items():
            totals[it] = min(totals.get(it, 0),
                             q + max(0.0, sre_sum.get(it, 0.0)))
    # Same warehouse universe on both sides of the equation: a draft row
    # parked on a non-pickable (or ee-rejected) bin must not eat into free stock.
    lcond, largs = (sellable_condition("pli.warehouse") if selling
                    else pickable_condition("pli.warehouse"))
    for r in frappe.db.sql(
            f"""SELECT pli.item_code, pli.warehouse, SUM(GREATEST(pli.qty - pli.picked_qty, 0))
               FROM `tabPick List Item` pli
               JOIN `tabPick List` p ON p.name = pli.parent
               WHERE p.docstatus = 0 AND pli.item_code IN %s AND {lcond}
               GROUP BY pli.item_code, pli.warehouse""",
            tuple([tuple(item_codes)] + largs)):
        if r[1] in rej:
            continue
        totals[r[0]] = totals.get(r[0], 0) - float(r[2] or 0)
    return totals


def availability(item_codes, scope="pick"):
    """The ONE answer to "how much of this item may THIS order take".

    `scope` picks the question ("pick" = off a face today, "sell" = ours to
    promise at all); the arithmetic below is the same either way. See
    _available_totals for why the two questions genuinely differ.

    Audited 2026-09-09: five different callers were each doing their own
    arithmetic on top of _available_totals, and they disagreed. The common
    shape was `shared = totals - every reservation, floored at zero` and then
    `free = shared + this order's own reservation` — which is right in
    principle, because a Stock Reservation Entry does NOT touch Bin.reserved_qty
    on this instance (verified: all 62 live SRE bins carry reserved_qty 0), so
    reserved stock really is still inside `totals` and an order may have its
    own back.

    It breaks when `totals` was reduced to zero for a reason that has nothing
    to do with reservations — an open draft holding the piece, the batch ledger
    answering nothing, a shelf a picker found empty. The floor hides the
    deficit, the reservation is added on top of it, and a unit that does not
    exist is handed out. Measured on the live pool: 31 of 126 orders were told
    they could be picked on stock `totals` says is not there.

    So the sum is capped by what `totals` actually reports. Reservations decide
    WHO gets a unit, never HOW MANY exist.

    Returns (totals, sre, free) where free(order, code) -> qty.
    """
    totals = _available_totals(item_codes, scope)
    sre = _with_claims(_sre_by_order(item_codes), item_codes)
    # Unowned Cross-dock units are not common stock: an order still waiting
    # on its own PO for the item must not be told it can have one.
    _c, xd_unowned, xd_waiting = _crossdock_split(item_codes)
    shared = {}
    for code in set(item_codes) | set(totals):
        shared[code] = max(0.0, float(totals.get(code, 0)))
    for (_so, code), q in sre.items():
        shared[code] = shared.get(code, 0) - float(q)
    for code, q in xd_unowned.items():
        shared[code] = shared.get(code, 0) - float(q)
    for code in shared:
        if shared[code] < 0:
            shared[code] = 0.0

    def free(order, code):
        ceiling = max(0.0, float(totals.get(code, 0)))
        xd = 0.0 if (order, code) in xd_waiting else float(xd_unowned.get(code, 0))
        return min(ceiling, shared.get(code, 0) + float(sre.get((order, code), 0)) + xd)

    return totals, sre, free


def _chunk(seq, cap_orders, cap_units, units_of):
    """Split a queue into batches respecting both caps."""
    out, cur, cur_units = [], [], 0
    for o in seq:
        u = units_of(o)
        if cur and (len(cur) >= cap_orders or cur_units + u > cap_units):
            out.append(cur)
            cur, cur_units = [], 0
        cur.append(o)
        cur_units += u
    if cur:
        out.append(cur)
    return out


@frappe.whitelist()
def suggest_batches(cap_orders=40, cap_units=None, min_mono=8, max_batches=40):
    """Batch proposal over the LIVE to-pick pool (same definition as the Orders
    board). Returns {batches, oos, poolTotal, batched, serverNow}; each batch
    carries its orders, walk-ordered lines, aisles and a time estimate."""
    try:
        from frappe.utils import now_datetime, nowdate
        cap_orders = min(max(int(cap_orders or 40), 5), 50)
        cap_units = min(max(int(cap_units or cap_orders * 2), 10), 120)
        min_mono = min(max(int(min_mono or 8), 4), 20)
        max_batches = min(max(int(max_batches or 40), 10), 100)
        # Same-product batches are one shelf grab — pulling 100 of the same SKU is
        # as easy as 10, so they get a much higher cap than mixed walks.
        cap_mono = min(max(cap_orders * 2, 80), 120)

        # Short cache: the modal re-runs this on every open and every batch-size
        # tap; the pool only changes when pick lists / orders change (those
        # paths bust it) — and 45s covers everything else.
        cache_key = f"lp_suggest:{cap_orders}:{cap_units}:{min_mono}:{max_batches}"
        cached = frappe.cache().get_value(cache_key)
        if cached:
            return cached

        # NOT EXISTS instead of a LEFT JOIN on a derived DISTINCT table: the
        # derived table full-scanned every Pick List row on each call (455ms on
        # production); the correlated probe uses lp_pli_so_idx (58ms, same rows).
        rows = frappe.db.sql(
            f"""SELECT so.name, so.customer_name AS customer, so.grand_total AS total,
                      so.creation, {_urgent_col()} AS urgent_at,
                      {_LINE_CODE} AS item_code,
                      {_LINE_NAME} AS item_name,
                      {_LINE_NEED} AS qty
               FROM `tabSales Order` so
               JOIN `tabSales Order Item` soi ON soi.parent = so.name {_LINE_JOIN}
               WHERE so.docstatus = 1 AND so.custom_sales_status = 'Confirmed'
                 AND so.custom_logistics_status = 'Pending'
                 AND so.creation >= DATE_SUB(NOW(), INTERVAL 90 DAY)
                 AND NOT {_BAD_CITY}{_city_known_clause()}
                 AND NOT {_TRANSFER_HELD}
                 AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` pli
                                 JOIN `tabPick List` p ON p.name = pli.parent
                                 WHERE pli.sales_order = so.name AND p.docstatus < 2)
               ORDER BY so.creation""",
            as_dict=True)

        orders = {}
        for r in rows:
            if r.qty <= 0:
                continue
            o = orders.setdefault(r.name, {
                "so": r.name, "customer": r.customer or "", "total": float(r.total or 0),
                "creation": str(r.creation), "lines": [],
                "urgent": bool(r.get("urgent_at")),
            })
            o["lines"].append({"sku": r.item_code, "name": r.item_name, "qty": int(r.qty)})

        # same-day cutoff flag (14:00, matching the board)
        _now = now_datetime()
        cutoff = f"{nowdate()} 14:00:00"
        day0 = f"{nowdate()} 00:00:00"
        from logistics_portal.api.settings import get_ops
        past_cutoff = str(_now)[11:16] >= get_ops("cutoff")
        for o in orders.values():
            c = o["creation"]
            o["missed"] = c < day0 or (past_cutoff and c < cutoff)
            o["units"] = sum(l["qty"] for l in o["lines"])

        all_skus = {l["sku"] for o in orders.values() for l in o["lines"]}
        bins = _resolve_bins(all_skus)

        # Full-coverage allocation in priority order (missed-cutoff first, then
        # oldest): an order joins the pool only if the FREE stock left after
        # the orders ahead of it covers EVERY line completely — the same rule
        # the save enforces (remove_incomplete_orders drops partially-covered
        # orders), applied HERE so what the modal proposes is exactly what
        # create will produce. Partially-covered orders show as OOS with the
        # short SKUs named.
        totals = _available_totals(all_skus)
        oos, pool = [], []
        # Urgent first, then missed-cutoff, then oldest. A customer who rang
        # about a late parcel outranks a cutoff nobody promised them.
        for o in sorted(orders.values(),
                        key=lambda x: (not x["urgent"], not x["missed"], x["creation"])):
            need = {}
            for l in o["lines"]:
                need[l["sku"]] = need.get(l["sku"], 0) + l["qty"]
            short = [c for c, q in need.items()
                     if c not in bins or totals.get(c, 0) < q]
            if short:
                oos.append({"so": o["so"], "customer": o["customer"],
                            "missing": short,
                            "_need": {c: need[c] for c in short}})
            else:
                for c, q in need.items():
                    totals[c] -= q
                pool.append(o)

        # The SAME items, asked the other question — but only the ones that
        # actually came up short, which is a handful rather than the whole
        # pool. An order the engine cannot cover because its stock sits in
        # SLOW ZONE is not out of stock; it is waiting for a transfer, and
        # that is a job someone can do today. Without this the confirmation
        # lane's new answer ("in stock, not on a face") would hand the
        # warehouse a confirmed order that quietly never gets picked.
        #
        # Asking over `all_skus` instead cost a measured +477 ms on this
        # modal; over the short list it is a few milliseconds.
        if oos:
            short_skus = {c for e in oos for c in e["missing"]}
            sell_totals = _available_totals(list(short_skus), "sell")
            for e in oos:
                needs = e.pop("_need", {})
                movable = [c for c in e["missing"]
                           if sell_totals.get(c, 0) >= needs.get(c, 1)]
                e["movable"] = movable
                e["needsMove"] = bool(movable) and len(movable) == len(e["missing"])
        for e in oos:
            e.pop("_need", None)

        def sort_q(q):
            return sorted(q, key=lambda o: (not o["urgent"], not o["missed"],
                                            o["creation"]))

        def walk_of(o):
            return min(bins[l["sku"]]["walk"] for l in o["lines"])

        MIN_BATCH = 5  # smaller than this folds into the next tier — no runt runs

        singles = [o for o in pool if len(o["lines"]) == 1]
        multis = [o for o in pool if len(o["lines"]) > 1]
        batches = []
        aisle_pool = []
        mixed_pool = []

        def emit(kind, label, chunk, aisle_hint=None):
            lines = {}
            for o in chunk:
                for l in o["lines"]:
                    b = bins[l["sku"]]
                    key = (l["sku"], b["bin"])
                    ln = lines.setdefault(key, {
                        "sku": l["sku"], "name": l["name"], "bin": b["bin"],
                        "walk": b["walk"], "qty": 0, "orders": 0,
                    })
                    ln["qty"] += l["qty"]
                    ln["orders"] += 1
            lns = sorted(lines.values(), key=lambda x: x["walk"])
            for ln in lns:
                ln.pop("walk", None)
            aisles = sorted({bins[l["sku"]]["aisle"] for o in chunk for l in o["lines"]})
            units = sum(o["units"] for o in chunk)
            batches.append({
                "kind": kind, "label": label,
                "orders": [{"so": o["so"], "customer": o["customer"],
                            "missed": o["missed"], "urgent": o["urgent"],
                            "units": o["units"]} for o in chunk],
                "lines": lns, "units": units, "aisles": aisles,
                "late": sum(1 for o in chunk if o["missed"]),
                "urgent": sum(1 for o in chunk if o["urgent"]),
                "est": int(round(len(lns) * 1.2 + len(aisles) * 1.5 + len(chunk) * 0.4 + 2)),
            })

        # 1 — mono-SKU express: only groups big enough to earn a dedicated
        #     one-stop run. Smaller same-SKU groups fold into the aisle pool —
        #     the walk order still lands them on the same shelf consecutively.
        by_sku = {}
        for o in singles:
            by_sku.setdefault(o["lines"][0]["sku"], []).append(o)
        for sku, grp in by_sku.items():
            if len(grp) < min_mono:
                aisle_pool.extend(grp)
                continue
            chunks = _chunk(sort_q(grp), cap_mono, cap_mono, lambda o: o["units"])
            for i, ch in enumerate(chunks):
                if len(chunks) > 1 and i == len(chunks) - 1 and len(ch) < MIN_BATCH:
                    aisle_pool.extend(ch)  # runt tail rides an aisle run instead
                else:
                    emit("mono", grp[0]["lines"][0]["name"], ch)

        # 2 — aisle runs: ALL work living in one aisle, single- and multi-line
        #     together (the old aisle/zone split just fragmented batches)
        for o in multis:
            aisles = {bins[l["sku"]]["aisle"] for l in o["lines"]}
            (aisle_pool if len(aisles) == 1 else mixed_pool).append(o)
        by_aisle = {}
        for o in aisle_pool:
            by_aisle.setdefault(bins[o["lines"][0]["sku"]]["aisle"], []).append(o)
        for aisle, grp in sorted(by_aisle.items()):
            grp = sorted(grp, key=lambda o: (not o["urgent"], not o["missed"],
                                             walk_of(o)))
            chunks = _chunk(grp, cap_orders, cap_units, lambda o: o["units"])
            for i, ch in enumerate(chunks):
                if i == len(chunks) - 1 and len(ch) < MIN_BATCH:
                    mixed_pool.extend(ch)  # runts merge into the sweep
                else:
                    emit("aisle", aisle, ch)

        # 3 — mixed sweep: nothing gets left behind (the final tail may be small)
        for chunk in _chunk(sort_q(mixed_pool), cap_orders, cap_units, lambda o: o["units"]):
            emit("mixed", "", chunk)

        kind_rank = {"mono": 0, "aisle": 1, "zone": 2, "mixed": 3}
        batches.sort(key=lambda b: (-b["late"], kind_rank[b["kind"]], -len(b["orders"])))
        for i, b in enumerate(batches):
            b["key"] = f"B{i + 1}"

        # Only ship the workable head: one run creates at most 20 lists, and a
        # deep backlog (200+ batches) freezes the browser if sent whole. The
        # rest is summarized — it resurfaces on the next open, highest priority
        # first.
        total_batches = len(batches)
        batched_all = sum(len(b["orders"]) for b in batches)
        batches = batches[:max_batches]

        result = {
            "batches": batches, "oos": oos,
            "moreBatches": max(0, total_batches - len(batches)),
            "moreOrders": batched_all - sum(len(b["orders"]) for b in batches),
            "poolTotal": len(orders), "batched": batched_all,
            "params": {"cap_orders": cap_orders, "cap_units": cap_units, "min_mono": min_mono},
            "serverNow": str(_now)[:19],
        }
        frappe.cache().set_value(cache_key, result, expires_in_sec=45)
        return result
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.suggest_batches")
        return {}


@frappe.whitelist()
def create_batches(batches):
    """Materialize approved batches as draft Pick Lists (one per batch), each
    optionally pre-assigned to a picker. Per-batch failures don't abort the
    rest. Dispatcher/manager only."""
    import json
    from logistics_portal.api.auth import resolve_role

    role = resolve_role(frappe.session.user)
    if role not in ("dispatcher", "manager", "picker", "packer"):
        frappe.throw("Only the floor can create pick lists.", frappe.PermissionError)
    if isinstance(batches, str):
        batches = json.loads(batches)
    if role in ("picker", "packer"):
        # Their batches, their name — see create_pick_list_from_orders.
        for b in (batches or []):
            if isinstance(b, dict):
                b["picker"] = frappe.session.user
    batches = batches or []
    if not batches or len(batches) > 20:
        frappe.throw("Select between 1 and 20 batches.")
    if sum(len(b.get("orders") or []) for b in batches) > 600:
        frappe.throw("Too many orders in one run (max 600).")

    results = []
    for b in batches:
        try:
            r = _build_pick_list(b.get("orders") or [], b.get("picker"))
            # commit each batch as it lands — a later failure must not roll
            # back earlier, already-reported successes
            frappe.db.commit()
            results.append({"ok": True, **r, "picker": b.get("picker") or ""})
        except Exception as e:
            frappe.db.rollback()
            results.append({"ok": False, "error": str(e),
                            "orders": len(b.get("orders") or [])})
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_keys("lp_suggest")
    frappe.cache().delete_value("lp_consolidation")
    return {"results": results,
            "created": sum(1 for r in results if r.get("ok")),
            "failed": sum(1 for r in results if not r.get("ok"))}




# ---------------------------------------------------------------------------
# Autopilot — the same batching engine on a 15-minute clock. Guard-railed:
# only runs when enabled, skips thin pools, caps batches per run, assigns by
# live load, and keeps a persisted decision log the UI shows verbatim.
# ---------------------------------------------------------------------------
_AP_ENABLED = "lp_autopilot_enabled"
_AP_LOG = "lp_autopilot_log"
_AP_MIN_ORDERS = 6     # don't bother the floor for less than this (auto runs)
_AP_MAX_BATCHES = 8    # per run — keeps every run reviewable


def _ap_runs():
    import json
    try:
        return json.loads(frappe.db.get_default(_AP_LOG) or "[]")
    except Exception:
        return []


def _ap_record(entry):
    import json
    runs = [entry] + _ap_runs()
    kv.set_default(_AP_LOG, json.dumps(runs[:30]))


@frappe.whitelist()
def autopilot_status():
    """Toggle state + the recent decision log (for the Pick Lists card)."""
    return {
        "enabled": frappe.db.get_default(_AP_ENABLED) == "1",
        "schedule": "*/15",
        "runs": _ap_runs()[:10],
        # Surfaced so the UI can offer one-tap cleanup when a runaway (or a
        # desk mishap) leaves itemless drafts behind.
        "emptyDrafts": len(_empty_draft_names(2000)),
    }


@frappe.whitelist()
def autopilot_toggle(enabled):
    from logistics_portal.api.auth import resolve_role

    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can control the autopilot.", frappe.PermissionError)
    on = str(enabled).lower() in ("1", "true", "yes")
    kv.set_default(_AP_ENABLED, "1" if on else "0")
    _ap_record({"at": str(frappe.utils.now_datetime())[:19], "trigger": "toggle",
                "note": "enabled" if on else "paused", "by": frappe.session.user})
    return {"enabled": on}


@frappe.whitelist()
def autopilot_run():
    """Manual 'Run now' from the UI (dispatcher/manager)."""
    from logistics_portal.api.auth import resolve_role

    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can run the autopilot.", frappe.PermissionError)
    return _autopilot_core(trigger="manual")


def autopilot_tick():
    """Scheduler entry (every 15 minutes) — no-op unless enabled."""
    if frappe.db.get_default(_AP_ENABLED) != "1":
        return None
    return _autopilot_core(trigger="auto")


def _autopilot_core(trigger):
    from frappe.utils import now_datetime

    sugg = suggest_batches()
    batches = (sugg or {}).get("batches") or []
    pool = sum(len(b["orders"]) for b in batches)
    entry = {"at": str(now_datetime())[:19], "trigger": trigger,
             "pool": (sugg or {}).get("poolTotal", 0), "oos": len((sugg or {}).get("oos") or [])}

    if not batches or (trigger == "auto" and pool < _AP_MIN_ORDERS):
        entry.update({"note": "skipped — pool below threshold", "created": 0, "failed": 0, "orders": 0})
        _ap_record(entry)
        return entry

    # Churn guard: creating MORE drafts while the floor sits on a pile of
    # unworked ones just buries the pickers in paper (1,259 drafts piled up in
    # one day before this guard). Auto runs wait until the backlog drains;
    # manual "Run now" still works — that's an explicit human decision.
    open_drafts = int(frappe.db.sql(
        "SELECT COUNT(*) FROM `tabPick List` WHERE docstatus = 0")[0][0])
    if trigger == "auto" and open_drafts >= 60:
        entry.update({"note": f"skipped — {open_drafts} open drafts, floor hasn't caught up",
                      "created": 0, "failed": 0, "orders": 0})
        _ap_record(entry)
        return entry

    batches = batches[:_AP_MAX_BATCHES]

    # least-loaded assignment (live open-PL load per known picker)
    team = sorted(pickers(), key=lambda p: p.get("load", 0))
    team = [p for p in team if p.get("email")]

    created, failed, placed = 0, 0, 0
    details = []
    for i, b in enumerate(batches):
        picker = team[i % len(team)]["email"] if team else None
        try:
            r = _build_pick_list([o["so"] for o in b["orders"]], picker)
            frappe.db.commit()
            created += 1
            placed += len(b["orders"])
            d = {"pl": r["pl"], "kind": b["kind"], "orders": len(b["orders"]),
                 "picker": picker or ""}
            if r.get("fellBack"):
                d["fellBack"] = r["fellBack"]
                d["pls"] = len(r.get("pls") or [])
            details.append(d)
        except Exception as e:
            frappe.db.rollback()
            failed += 1
            details.append({"error": str(e)[:120], "kind": b["kind"], "orders": len(b["orders"])})
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_keys("lp_suggest")
    frappe.cache().delete_value("lp_consolidation")

    entry.update({"created": created, "failed": failed, "orders": placed, "details": details[:8]})
    _ap_record(entry)
    return entry


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _linked_sales_order(pick_list):
    so_name = frappe.db.get_value(
        "Pick List Reference", {"parent": pick_list}, "sales_order"
    ) if frappe.db.exists("DocType", "Pick List Reference") else None
    if not so_name:
        loc = frappe.db.get_value(
            "Pick List Item", {"parent": pick_list}, "sales_order"
        )
        so_name = loc
    if not so_name:
        return None
    return frappe.db.get_value(
        "Sales Order",
        so_name,
        ["name", "customer_name", "grand_total", "custom_channel", "custom_logistics_status"],
        as_dict=True,
    )


def _pick_list_for_order(order):
    # Production SO names carry the '#'; resolve the real name first (the old
    # lstrip-only lookup returned nothing for every hash-named order).
    name = _resolve_order_name(order)
    if not name:
        return None
    return frappe.db.get_value("Pick List Item", {"sales_order": name}, "parent")


# ---------------------------------------------------------------------------
# Sorting station (الفرز) — allocate a picked tote's items to their orders,
# print each order's label the moment it completes. Bound to ONE pick list:
# the tote in front of the sorter IS a pick list, so scans only match orders
# on that list (never someone else's oldest order).
# ---------------------------------------------------------------------------
_SORT_ROLES = ("picker", "packer", "dispatcher", "manager")


def _sort_gate():
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in _SORT_ROLES:
        frappe.throw("Not authorized to sort.", frappe.PermissionError)


# A parcel is finished with the sort wall once it is labelled or gone. Anything
# else on a submitted list is still work standing in dispatch — including the
# 'Pending' orders whose AWB never came back, which is exactly the state that
# used to make a whole list vanish (PL-55740, 2026-09-08).
_SORT_DONE = ("Label Printed", "Shipped", "Delivered", "Not Delivered", "Returned")
# Past the door: the parcel left, or left and came back. Nothing on the wall
# may sort into it, print for it or relabel it.
_GONE = ("Shipped", "Delivered", "Not Delivered", "Returned")


@frappe.whitelist()
def sorting_lists(days=2, limit=30):
    """Pick lists awaiting sorting: submitted recently, with at least one order
    not yet labelled and shipped.

    The window used to be 'at least one order at Label Generated'. That reads as
    the same thing and is not: an order whose AWB never came back sits at
    **Pending**, so it was never counted, and once its list-mates printed the
    whole list dropped off this wall carrying an unshipped parcel with it.
    Measured 2026-09-08: 6 pick lists in 30 days disappeared that way, each
    holding one order whose stock had already been deducted by a submitted
    Delivery Note — the system believed it had shipped. `blocked` counts the
    ones sorted-complete with no carrier label, so they are visible as work
    rather than as an absence."""
    _sort_gate()
    days = min(max(int(days or 2), 1), 14)
    limit = min(max(int(limit or 30), 1), 100)
    rows = frappe.db.sql(
        """SELECT pl.name,
                  COALESCE(NULLIF(pl.custom_assigned_picker,''), pl.owner) AS picker,
                  COUNT(DISTINCT pli.sales_order) AS orders,
                  SUM(pli.qty) AS qty,
                  COUNT(DISTINCT CASE WHEN so.custom_logistics_status = 'Label Printed'
                                      THEN pli.sales_order END) AS printed,
                  COUNT(DISTINCT CASE WHEN COALESCE(so.custom_logistics_status,'') NOT IN %s
                                       AND COALESCE(so.custom_sales_status,'') <> 'Cancelled'
                                      THEN pli.sales_order END) AS pending,
                  COUNT(DISTINCT CASE WHEN COALESCE(so.custom_awb,'') = ''
                                       AND COALESCE(so.custom_label_url,'') = ''
                                       AND COALESCE(so.custom_logistics_status,'') NOT IN %s
                                       AND COALESCE(so.custom_sales_status,'') <> 'Cancelled'
                                      THEN pli.sales_order END) AS blocked,
                  COUNT(DISTINCT CASE WHEN {URGENT} IS NOT NULL
                                      THEN pli.sales_order END) AS urgent
           FROM `tabPick List` pl
           JOIN `tabPick List Item` pli ON pli.parent = pl.name
           LEFT JOIN `tabSales Order` so ON so.name = pli.sales_order
           WHERE pl.docstatus = 1 AND pl.creation >= DATE_SUB(NOW(), INTERVAL %s DAY)
           GROUP BY pl.name
           HAVING pending > 0
           ORDER BY urgent DESC, pl.creation DESC LIMIT %s""".replace("{URGENT}", _urgent_col()),
        (_SORT_DONE, _SORT_DONE, days, limit), as_dict=True)
    life = _pl_life([r.name for r in rows])
    active = [{"name": r.name, "picker": (r.picker or "").split("@")[0],
               "orders": int(r.orders or 0), "qty": int(r.qty or 0),
               "printed": int(r.printed or 0), "pending": int(r.pending or 0),
               "blocked": int(r.blocked or 0), "urgent": int(r.urgent or 0),
               "life": life.get(r.name)}
              for r in rows]

    # The handover zone. A list that finished sorting is not finished with the
    # wall: it stays here until every printed parcel of it is on a Shipment.
    # Ahmed 2026-09-14: "the sorting station hands over to shipments" — the
    # list leaves only when it is pulled into shipments, and pulled whole; a
    # short pull shows the difference at once. Measured before this existed:
    # 28 lists / 55 printed parcels in 14 days off every manifest, unseen.
    from logistics_portal.api.shipping import _handover_rows, _shape_gaps, _last_close
    seen = {a["name"] for a in active}
    last = _last_close()
    gaps = [g for g in _shape_gaps(_handover_rows(14), last) if g["pickList"] not in seen]
    hlife = _pl_life([g["pickList"] for g in gaps])
    pickers = {}
    if gaps:
        for r in frappe.db.sql(
                """SELECT name, COALESCE(NULLIF(custom_assigned_picker,''), owner) AS p
                   FROM `tabPick List` WHERE name IN %s""",
                (tuple(g["pickList"] for g in gaps),), as_dict=True):
            pickers[r.name] = (r.p or "").split("@")[0]
    handover = [{"name": g["pickList"], "picker": pickers.get(g["pickList"], ""),
                 "orders": g["orders"], "handed": g["handed"], "waiting": g["n"],
                 "pending": g["pending"], "short": g["short"], "ageMin": g["ageMin"],
                 "life": hlife.get(g["pickList"])}
                for g in gaps]
    return {"active": active, "handover": handover, "lastClose": last}


@frappe.whitelist()
def sorting_detail(pick_list):
    """One pick list's sort wall: every order slot with its items (image,
    real SKU, qty, sorted so far) and label state."""
    _sort_gate()
    # The canonical name: a typed 'pl-56058' opens the wall (the lookup is
    # case-insensitive) but every scan it logged carried the lowercase id.
    pick_list = frappe.db.get_value("Pick List", {"name": (pick_list or "").strip()}, "name")
    if not pick_list:
        frappe.throw("Unknown pick list.")
    rows = frappe.db.sql(
        """SELECT pli.sales_order AS so, pli.item_code, pli.qty,
                  COALESCE(pli.custom_sorted_qty, 0) AS sorted_qty,
                  COALESCE(NULLIF(pli.item_name,''), pli.item_code) AS item_name,
                  it.custom_sku AS real_sku, it.image,
                  s.customer_name AS customer, s.custom_logistics_status AS status,
                  s.custom_label_url AS label_url, s.custom_shipping_city AS city,
                  s.custom_awb AS awb, s.custom_sales_status AS sales_status,
                  s.grand_total AS total, {U} AS urgent_at
           FROM `tabPick List Item` pli
           LEFT JOIN `tabItem` it ON it.name = pli.item_code
           LEFT JOIN `tabSales Order` s ON s.name = pli.sales_order
           WHERE pli.parent = %s AND pli.sales_order IS NOT NULL
           ORDER BY pli.sales_order, pli.idx""".replace("{U}", _urgent_col().replace("so.", "s.")),
        (pick_list,), as_dict=True)
    orders = {}
    for r in rows:
        o = orders.setdefault(r.so, {
            "order": r.so, "customer": r.customer or "", "city": r.city or "",
            "status": r.status or "", "labelUrl": r.label_url or "",
            "awb": r.awb or "", "salesStatus": r.sales_status or "",
            "total": float(r.total or 0), "urgent": bool(r.get("urgent_at")),
            "items": []})
        o["items"].append({
            "itemCode": r.item_code, "sku": r.real_sku or "", "name": r.item_name,
            "qty": int(r.qty or 0), "sorted": int(r.sorted_qty or 0),
            "image": r.image or ""})
    out = list(orders.values())
    from logistics_portal.api.stop import open_orders
    stopped = open_orders([o["order"] for o in out])
    for o in out:
        o["qty"] = sum(i["qty"] for i in o["items"])
        o["sorted"] = sum(i["sorted"] for i in o["items"])
        o["done"] = o["status"] == "Label Printed" or (o["qty"] > 0 and o["sorted"] >= o["qty"])
        # Fully sorted but the carrier label never arrived — surface it at load
        # time too, not only on the completing scan (the AWB often lands MINUTES
        # late; see recheck_label for the recovery path).
        o["noLabel"] = bool(o["done"] and not o["labelUrl"]
                            and o["status"] != "Label Printed")
        # A parcel with no AWB is stuck whether or not anyone sorted it — and
        # the ones that strand are precisely the ones nobody sorted, because the
        # sorter had no box to scan. Flag it independently so the dispatcher's
        # repair is reachable; the UI holds the panel back for a few minutes so
        # a normal in-flight AWB isn't dressed up as a failure.
        o["awbMissing"] = bool(not o["awb"] and not o["labelUrl"]
                               and o["status"] not in _SORT_DONE
                               and o["salesStatus"] != "Cancelled")
        # The box is on the wall with pieces in it and must come off. Refusing
        # the scan is not enough on its own: the sorter has to be able to SEE
        # which slot to empty without scanning every piece to find out.
        o["stopped"] = o["salesStatus"] == "Cancelled" or o["order"] in stopped
        if o["stopped"]:
            o["done"] = True
            o["noLabel"] = False
            o["awbMissing"] = False
    # Why each stuck parcel is stuck, in the carrier's own words. The wall used
    # to say "often an Arabic city" for every one of them; measured 2026-11-17
    # on the ten stuck parcels the reasons were five different things (city,
    # sector, no address on the DN, a 255+ character subject, a Closed order),
    # and only two of those are cured by the city picker.
    stuck = [o["order"] for o in out if o["noLabel"] or o["awbMissing"]]
    blockers = label_blockers(stuck) if stuck else {}
    for o in out:
        o["blocker"] = blockers.get(o["order"])
    # Handover state per order: on a Shipment (draft = scanned at the door
    # today, submitted = gone), or still waiting after printing. `short` marks
    # a printed parcel that a manifest closed without.
    from logistics_portal.api.shipping import _handover_rows, _shape_gaps, _last_close, _HANDED_STATUSES
    gap = (_shape_gaps(_handover_rows(pick_lists=[pick_list]), _last_close()) or [None])[0]
    waiting = {w["order"]: w for w in (gap["waiting"] if gap else [])}
    on_ship = {}
    if out:
        for r in frappe.db.sql(
                """SELECT dni.against_sales_order AS so, MAX(sh.docstatus) AS ds,
                          MAX(sh.name) AS shipment
                   FROM `tabDelivery Note Item` dni
                   JOIN `tabDelivery Note` dn ON dn.name = dni.parent AND dn.docstatus = 1
                   JOIN `tabShipment Delivery Note` sdn ON sdn.delivery_note = dn.name
                   JOIN `tabShipment` sh ON sh.name = sdn.parent AND sh.docstatus < 2
                   WHERE dni.against_sales_order IN %s
                   GROUP BY dni.against_sales_order""",
                (tuple(o["order"] for o in out),), as_dict=True):
            on_ship[r.so] = r
    for o in out:
        s = on_ship.get(o["order"])
        o["handed"] = o["status"] in _HANDED_STATUSES or s is not None
        o["onDraft"] = bool(s is not None and int(s.ds or 0) == 0 and o["status"] not in _HANDED_STATUSES)
        o["shipment"] = s.shipment if s else ""
        w = waiting.get(o["order"])
        o["waiting"] = bool(w)
        o["short"] = bool(w and gap and gap["short"])
        o["dupDn"] = bool(w and w.get("dup"))
    out.sort(key=lambda o: (o["done"], o["order"]))
    submitted = frappe.db.get_value("Pick List", pick_list, "modified")
    age_min = 0
    if submitted:
        from frappe.utils import time_diff_in_seconds, now_datetime
        age_min = int(max(0, time_diff_in_seconds(now_datetime(), submitted)) // 60)
    return {"pickList": pick_list, "orders": out, "ageMin": age_min,
            "life": _pl_life([pick_list]).get(pick_list),
            "handed": sum(1 for o in out if o["handed"]),
            "waiting": len(waiting), "short": bool(gap and gap["short"])}


@frappe.whitelist()
def recheck_label(pick_list, order):
    """Recovery for a late AWB: an order that completed sorting while its label
    was still missing gets stuck — sort_scan correctly refused to flip it to
    'Label Printed', but when Cathedis' answer lands minutes later there was no
    path to claim it (rescanning says 'already sorted'). This re-reads the SO:
    if the label is there now, flip the status (same guarded update as
    sort_scan) and hand back the URL to print."""
    _sort_gate()
    order = (order or "").strip()
    if is_stopped(order):
        return {"ok": False, "reason": "stopped", "order": order}
    row = frappe.db.sql(
        """SELECT SUM(qty) - SUM(COALESCE(custom_sorted_qty, 0))
           FROM `tabPick List Item` WHERE parent = %s AND sales_order = %s""",
        (pick_list, order))
    if not row or row[0][0] is None:
        return {"ok": False, "reason": "not_on_list"}
    if int(row[0][0] or 0) > 0:
        return {"ok": False, "reason": "not_sorted"}
    awb, lbl = frappe.db.get_value(
        "Sales Order", order, ["custom_awb", "custom_label_url"]) or (None, None)
    if not has_label(order) and awb and \
            (frappe.db.get_value("Sales Order", order, "custom_tracking_company") or "") == "Sendit":
        # A Sendit parcel whose label download failed at creation: the parcel
        # exists, only its PDF is missing — ask Sendit for it again.
        try:
            from logistics_portal.api import sendit
            lbl = sendit.attach_label(order, awb) or lbl
            frappe.db.set_value("Sales Order", order, "custom_label_url", lbl, update_modified=False)
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
    if not has_label(order) and awb:
        # Same for Cathedis: an AWB whose label render timed out (504 on
        # 2026-10-29, 11 parcels) keeps the bare base address as its "URL".
        # Re-reading the order cannot cure that; asking Cathedis again can.
        _fetch_carrier_label(order)
    if not has_label(order):
        return {"ok": False, "reason": "no_label_yet"}
    frappe.db.sql(
        """UPDATE `tabSales Order` SET custom_logistics_status = 'Label Printed'
           WHERE name = %s AND COALESCE(custom_logistics_status,'')
                 IN ('Label Generated','Picked','Pending','')""", (order,))
    frappe.db.commit()
    frappe.cache().delete_value("lp_board_summary")
    return {"ok": True, "labelUrl": lbl or "", "awb": awb or ""}


def _carrier_lines(err):
    """The carrier's complaints in one Error Log body, as (column, reason).

    Parsed as JSON, not by regex: Cathedis escapes quotes inside a reason
    ('Secteur introuvable: Autre de ville \\" \\"' for an empty city) and the
    old regex stopped at the first escaped quote. Column is "" for a message
    that names none ("Un problème est survenu lors de l'import des livraisons",
    which is what a subject over 255 characters gets -- #266634, 2026-11).
    """
    import json, re
    err = err or ""
    out = []
    i = err.find("Response Data:")
    if i >= 0:
        try:
            data = json.loads(err[i + len("Response Data:"):].strip())
            for d in (data.get("data") or []):
                vals = (d.get("values") or {}) if isinstance(d, dict) else {}
                for ie in (vals.get("importErrors") or []):
                    out.append(((ie.get("col") or "").strip(),
                                (ie.get("reason") or "").strip()[:160]))
                msg = ((d.get("error") or {}).get("message") or "") if isinstance(d, dict) else ""
                if msg:
                    out.append(("", msg.strip()[:160]))
        except Exception:
            pass
    if not out:
        cols = re.findall(r'"col"\s*:\s*"([^"]{0,40})"', err)
        why = re.findall(r'"reason"\s*:\s*"([^"]{0,160})"', err)
        for k, w in enumerate(why):
            out.append((cols[k] if k < len(cols) else "", w))
    if not out:
        m = re.search(r"Exception in Cathedis shipping: (.{0,160})", err)
        if m:
            out.append(("", m.group(1).strip()))
    return out


def _carrier_complaint(delivery_note, since):
    """Read back what the carrier actually refused.

    ecommerce_integrations catches the Cathedis rejection and writes it to the
    Error Log rather than raising, so relabel_order's own `except` never fires
    and all it could honestly say was "no label yet". That is useless to the
    dispatcher standing at the wall: measured 2026-09-08 on the seven stuck
    parcels, the reasons were four DIFFERENT things -- a city the carrier does
    not know, a stray double-quote in the city that reached the API as a
    backslash, an Italian phone number, and a delivery note with no shipping
    address at all. Only the first is fixable with a city picker, so the screen
    has to say which one it is.
    """
    # reference_doctype is indexed and ee sets reference_name to the DN; the
    # old `error LIKE` scan over every Error Log took seconds per parcel.
    rows = frappe.db.sql(
        """SELECT error FROM `tabError Log`
           WHERE reference_doctype = 'Delivery Note' AND reference_name = %s
             AND creation >= %s
           ORDER BY creation DESC LIMIT 4""",
        (delivery_note, since))
    out, seen = [], set()
    for (err,) in rows or []:
        for col, why in _carrier_lines(err):
            line = ("%s: %s" % (col, why)) if col else why
            if line not in seen:
                seen.add(line)
                out.append(line)
    return out[:4]


# What the sorter should do about each kind, keyed for the locale files
# (sort.bk_<kind>). Order matters: the first match wins, and a missing address
# or a Closed order makes every other complaint moot.
_BLOCKER_COLS = (("ville", "city"), ("secteur", "sector"),
                 ("phone", "phone"), ("t\u00e9l\u00e9phone", "phone"), ("telephone", "phone"))


def label_blockers(orders):
    """{order: {"kind", "why": [carrier lines], "dn"}} for parcels with no label.

    kind is one of closed / no_dn / address / city / sector / phone / subject /
    carrier / "" (nothing recorded yet -- usually the AWB is still in flight).
    Read-only; called by the sort wall for the stuck slots only.
    """
    orders = [o for o in (orders or []) if o]
    if not orders:
        return {}
    res = {o: {"kind": "", "why": [], "dn": ""} for o in orders}
    closed = {r[0] for r in frappe.db.sql(
        "SELECT name FROM `tabSales Order` WHERE name IN %s AND status = 'Closed'",
        (tuple(orders),))}
    dns = {}
    for so, dn, addr in frappe.db.sql(
            """SELECT di.against_sales_order, d.name,
                      COALESCE(NULLIF(d.shipping_address_name,''), NULLIF(d.customer_address,''))
               FROM `tabDelivery Note` d
               JOIN `tabDelivery Note Item` di ON di.parent = d.name
               WHERE di.against_sales_order IN %s AND d.docstatus = 1
               ORDER BY d.creation""", (tuple(orders),)):
        dns[so] = (dn, addr)          # newest wins (ORDER BY creation)
    errs = {}
    if dns:
        for dn, err in frappe.db.sql(
                """SELECT reference_name, error FROM `tabError Log`
                   WHERE reference_doctype = 'Delivery Note' AND reference_name IN %s
                   ORDER BY creation""", (tuple(v[0] for v in dns.values()),)):
            lines = _carrier_lines(err)
            if lines:
                errs[dn] = lines      # newest wins
    for o in orders:
        b = res[o]
        dn, addr = dns.get(o, ("", None))
        b["dn"] = dn or ""
        lines = errs.get(dn, []) if dn else []
        b["why"] = [("%s: %s" % (c, w)) if c else w for c, w in lines][:4]
        if o in closed:
            b["kind"] = "closed"
        elif not dn:
            b["kind"] = "no_dn"
        elif not addr or any("Address None" in w for _, w in lines):
            # J-xxxx / SAL-ORD orders created by hand: ERPNext submitted the DN
            # with no address and Cathedis gets "Address None not found"
            # (SAL-ORD-2026-04982, MAT-DN-2026-122468).
            b["kind"] = "address"
        elif lines:
            cols = " ".join(c.lower() for c, _ in lines)
            kind = ""
            for key, k in _BLOCKER_COLS:
                if key in cols:
                    kind = k
                    break
            if not kind and any("import des livraisons" in w for _, w in lines):
                kind = "subject"
            b["kind"] = kind or "carrier"
    return res


@frappe.whitelist(methods=["POST"])
def relabel_order(pick_list, order, city=None):
    """Dispatcher repair for a parcel that finished picking with no carrier
    label: optionally correct the shipping city, then actually create the AWB.

    Why this exists rather than reusing shipping.retry_awb: that function
    re-enqueues ecommerce_integrations' pick-list job, and that job's FIRST act
    is to skip every sales order that already has a Delivery Note — 'All Sales
    Orders already have Delivery Notes for this Pick List / Nothing to Create'.
    Every order in this bucket has one (the DN is submitted, the stock is
    already deducted; that is why the system believes it shipped). So the retry
    button was a no-op on exactly the population it was written for. The AWB for
    an existing parcel is created FROM the delivery note —
    CathedisShipping.create_delivery_note_shipment — which writes custom_awb,
    custom_label_url and 'Label Generated' back to the SO and its notes.

    Two failure families, both handled: an unmatched city (Cathedis knows
    'TAMANSOURT' and 'Marrakech', not 'Marrakech tamansourt') needs `city`
    passed; a valid city whose call simply failed needs only the retry. The
    city write goes through city.set_shipping_city so the linked Address is
    updated too — that Address is the field the carrier payload reads.
    """
    # The sort-wall roles, not just dispatch: the person holding the parcel when
    # the label fails to print is the sorter, and making them fetch someone else
    # is how these boxes ended up standing for days. Same set as _SORT_ROLES.
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in _SORT_ROLES:
        frappe.throw("Not authorized to regenerate a label.",
                     frappe.PermissionError)
    order = (order or "").strip()
    if not frappe.db.exists("Pick List Item", {"parent": pick_list, "sales_order": order}):
        return {"ok": False, "reason": "not_on_list"}
    # Creating an AWB for a cancelled order books a pickup with the carrier
    # for a parcel nobody should send. This is the repair path for a MISSING
    # label, and a stopped order wants no label at all.
    if is_stopped(order):
        return {"ok": False, "reason": "stopped", "order": order}
    st = frappe.db.get_value("Sales Order", order, "custom_logistics_status")
    if st in _GONE:
        return {"ok": False, "reason": "gone", "order": order, "status": st}
    awb, lbl = frappe.db.get_value(
        "Sales Order", order, ["custom_awb", "custom_label_url"]) or (None, None)
    if awb and not has_label(order) and \
            (frappe.db.get_value("Sales Order", order, "custom_tracking_company") or "") == "Sendit":
        # The parcel exists at Sendit; only its label PDF is missing.
        try:
            from logistics_portal.api import sendit
            lbl = sendit.attach_label(order, awb) or lbl
            frappe.db.set_value("Sales Order", order, "custom_label_url", lbl, update_modified=False)
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            return {"ok": False, "reason": "carrier_error", "error": "Sendit label not available yet"}
    if awb or lbl:
        return {"ok": True, "already": True, "awb": awb or "", "labelUrl": lbl or ""}

    changed = ""
    if city:
        # apply_city, not set_shipping_city: the gated wrapper re-checks against
        # the stricter city-module roles and would refuse the sorter we just
        # authorised above.
        from logistics_portal.api.city import apply_city
        apply_city(order, city)
        changed = (city or "").strip()

    dn = frappe.db.sql(
        """SELECT d.name FROM `tabDelivery Note` d
           JOIN `tabDelivery Note Item` di ON di.parent = d.name
           WHERE di.against_sales_order = %s AND d.docstatus = 1
           ORDER BY d.creation DESC LIMIT 1""", (order,))
    if not dn:
        # No delivery note yet — the pick-list job never got that far, so
        # re-running it is the right move and is NOT a no-op here.
        from logistics_portal.api.shipping import retry_awb
        res = retry_awb(order)
        res["cityChanged"] = changed
        res["path"] = "pick_list_job"
        return res

    from frappe.utils import now_datetime
    started = str(now_datetime())[:19]
    try:
        # The carrier settings decide here too (api/carriers.py): a retry
        # goes to the carrier the order would get at pick-list submit.
        from logistics_portal.api.carriers import create_awb
        doc = frappe.get_doc("Delivery Note", dn[0][0])
        create_awb(doc)
    except Exception as e:
        frappe.db.rollback()
        return {"ok": False, "reason": "carrier_error", "error": _short_err(e),
                "why": _carrier_complaint(dn[0][0], started),
                "blocker": label_blockers([order]).get(order),
                "cityChanged": changed}

    awb, lbl = frappe.db.get_value(
        "Sales Order", order, ["custom_awb", "custom_label_url"]) or (None, None)
    if not (awb or lbl):
        # The call swallowed its own failure. Fetch the carrier's actual words
        # so the dispatcher learns whether to pick another city, phone the
        # customer, or fix an address -- not just that it "didn't work".
        return {"ok": False, "reason": "carrier_refused", "cityChanged": changed,
                "why": _carrier_complaint(dn[0][0], started),
                "blocker": label_blockers([order]).get(order)}

    frappe.get_doc("Sales Order", order).add_comment(
        "Comment", "Carrier label regenerated from delivery note "
                   f"{dn[0][0]}{(' after setting city to ' + changed) if changed else ''} "
                   f"· by {frappe.session.user}")
    frappe.db.commit()
    frappe.cache().delete_value("lp_board_summary")
    return {"ok": True, "awb": awb or "", "labelUrl": lbl or "",
            "cityChanged": changed, "path": "delivery_note",
            "deliveryNote": dn[0][0]}


def claim_late_labels():
    """Flip the parcels whose carrier label landed AFTER they were sorted.

    sort_scan is right to refuse a parcel with no AWB — handing a label-less
    box to the driver as if it were ready is worse than leaving it behind. But
    the label usually DOES arrive, a minute or three later, and until now
    nothing claimed it: recheck_label existed as a manual recovery and the
    sorter has no reason to walk back to a box they already finished.

    Measured 2026-08-31: of 107 orders sitting on 'Label Generated', 11 were
    fully sorted with a label in hand, and 10 of those had the label arrive
    after the last scan — by 1.5 minutes in the best case and 3 days in the
    worst. Every one of them was a parcel the floor had finished and the board
    still showed as unfinished.

    Runs on the scheduler, so the claim happens wherever the label came from —
    the portal, the desk, or an AWB retry. Same guarded UPDATE as sort_scan, so
    it can never overwrite a status that has already moved on.
    """
    # RETIRED as a status writer (2026-09-11, Ahmed): the silent flip meant
    # NOBODY printed the late label — a City-check retry attached the PDF,
    # this job stamped 'Label Printed', the wall showed done, and the parcel
    # stood with no physical label (19 live cases measured, 21h stuck at the
    # worst). A late label is now a PRINT QUEUE at the sort side — see
    # late_labels() and the Pack Station panel — and only a human's print
    # flips the status, exactly like every other label.
    return {"claimed": 0, "retired": True,
            "pending": len(_late_label_rows(limit=400))}


def _late_label_rows(limit=100):
    """Fully-sorted orders whose carrier label arrived AFTER sorting — the
    labels nobody printed yet. Feeds the Pack Station's late-labels panel."""
    return frappe.db.sql(
        """SELECT so.name AS so, so.customer_name AS customer,
                  so.custom_awb AS awb, so.custom_label_url AS label_url,
                  MAX(p.name) AS pick_list,
                  TIMESTAMPDIFF(MINUTE, so.modified, NOW()) AS age_min
           FROM `tabSales Order` so
           JOIN `tabPick List Item` pli ON pli.sales_order = so.name
           JOIN `tabPick List` p ON p.name = pli.parent AND p.docstatus < 2
           WHERE so.docstatus = 1 AND so.company = %s
             AND (so.custom_logistics_status = 'Label Generated'
                  OR (so.custom_logistics_status = 'Label Printed'
                      AND COALESCE(LENGTH(so.custom_label_url), 0) < %s
                      AND NOT EXISTS (SELECT 1 FROM `tabFile` f
                                      WHERE f.attached_to_doctype = 'Sales Order'
                                        AND f.attached_to_name = so.name
                                        AND f.file_name LIKE '%%.pdf')))
             AND (COALESCE(so.custom_awb, '') != ''
                  OR COALESCE(so.custom_label_url, '') != '')
           GROUP BY so.name, so.customer_name, so.custom_awb,
                    so.custom_label_url, so.modified
           HAVING SUM(pli.qty) - SUM(COALESCE(pli.custom_sorted_qty, 0)) <= 0
           ORDER BY so.modified
           LIMIT %s""", ("Justyol Morocco", _LABEL_URL_MIN, int(limit)), as_dict=True)


@frappe.whitelist()
def late_labels():
    """The sort side's print queue for labels that arrived after sorting."""
    _sort_gate()
    rows = _late_label_rows()
    return {"rows": [{"so": r.so, "customer": r.customer or "",
                      "awb": r.awb or "", "labelUrl": r.label_url or "",
                      "pickList": r.pick_list,
                      "ageMin": int(r.age_min or 0)} for r in rows],
            "n": len(rows)}


def unclaim_unprinted_labels():
    """One-time repair riding the next deploy: give back the 'Label Printed'
    stamp the retired auto-claim put on parcels nobody printed — anything
    stamped printed with no manifest and no sort scan in the witness log goes
    back to 'Label Generated', which drops it straight into the new
    late-labels print queue. Idempotent via a site default."""
    if frappe.db.get_default("lp_unclaimed_labels"):
        return
    try:
        frappe.db.sql(
            """UPDATE `tabSales Order` so
               SET so.custom_logistics_status = 'Label Generated'
               WHERE so.docstatus = 1 AND so.company = 'Justyol Morocco'
                 AND so.custom_logistics_status = 'Label Printed'
                 AND so.custom_sales_status = 'Confirmed'
                 AND COALESCE(so.custom_awb, '') != ''
                 AND so.creation >= '2026-09-10 02:00:00'
                 AND NOT EXISTS (SELECT 1 FROM `tabShipment Delivery Note` sdn
                                 JOIN `tabDelivery Note Item` dni
                                   ON dni.parent = sdn.delivery_note
                                 WHERE dni.against_sales_order = so.name)
                 AND NOT EXISTS (SELECT 1 FROM `tabLP Scan Event` e
                                 WHERE e.sales_order = so.name
                                   AND e.station IN ('sort', 'manifest'))""")
        kv.set_default("lp_unclaimed_labels", "1")
        frappe.db.commit()
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000],
                         "unclaim_unprinted_labels")


@frappe.whitelist()
def sort_scan(pick_list, code, prefer=None):
    """Allocate one scanned unit to an order ON THIS PICK LIST, so that open
    boxes CLOSE. When the scan completes an order, its status flips to Label
    Printed and the label URL is returned for immediate printing.

    Routing, in order:

    1. `prefer` — the slot the sorter is standing in (they just repaired its
       label, or the wall asked them for its next piece).
    2. A box already OPEN on this wall, before one nobody has started.
    3. The order closest to completion, then the one that already HAS a
       label (its print can fire) before one still waiting for its AWB, then
       list order.

    Rule 2 was missing and the wall dealt units out like cards. `remaining`
    counts what the WHOLE order still owes, so a 4-piece order with one
    piece in its slot (3 owed) always lost to an untouched single-piece
    neighbour (1 owed) — every time, for every item they shared. Measured
    over 7 days: 193 of 3,215 scans (6%) opened a new box while an open one
    on the same wall wanted that exact piece. PL-55956, 12:02:21-12:02:39 —
    five consecutive scans of one item went to five untouched orders while
    #259596 sat at 1/4 asking for it. Multi-piece orders held a slot for a
    median 4 minutes, one for 1h54m, with 26 other scans in between: the
    sorter walks back to the same slot three or four times and the label
    cannot print until the last piece finally arrives.

    A single-piece order loses nothing to this: it closes on its one scan
    whenever that unit turns up. Allocation is still capped by each line's
    qty, so no order can absorb a piece that is not its own.

    PL-56069, 2026-09-15 keeps its fix: two orders, one item, one scan; it
    landed on the neighbour with the label, the sorter repaired the other's
    city with the box in hand, printed, packed, and the slot stayed 0/1.
    Both were untouched there, so rule 2 ties and the label tier still
    decides."""
    _sort_gate()
    pick_list = frappe.db.get_value("Pick List", {"name": (pick_list or "").strip()}, "name")
    if not pick_list:
        return {"ok": False, "reason": "unknown_list"}
    r = resolve_scan(code)
    item_code = r.get("itemCode")
    if not item_code:
        return {"ok": False, "reason": "unknown_item", "code": (code or "").strip()}

    prefer = (prefer or "").strip()
    # A stopped order is still a row on the pick list — the paperwork does not
    # evaporate when a customer changes their mind — so it is SELECTED and then
    # excluded, never filtered out in SQL. The difference matters: filtering
    # would make the piece look like it belongs to nobody ("not on this list"),
    # and the sorter would put it back on the shelf or chase a dispatcher. What
    # they actually need to be told is that this box is cancelled and the piece
    # goes in the stop bin.
    from logistics_portal.api.stop import stopped_sql
    rows = frappe.db.sql(
        f"""SELECT pli.name, pli.sales_order AS so, pli.qty, pli.idx,
                   COALESCE(pli.custom_sorted_qty,0) AS sorted_qty,
                   (COALESCE(s.custom_awb,'') <> '' OR COALESCE(s.custom_label_url,'') <> '') AS labelled,
                   {stopped_sql('s')} AS stopped, {_row_gone()} AS removed,
                   pli.warehouse, s.customer_name AS customer
            FROM `tabPick List Item` pli
            LEFT JOIN `tabSales Order` s ON s.name = pli.sales_order
            WHERE pli.parent = %s AND pli.item_code = %s
              AND pli.sales_order IS NOT NULL
              AND COALESCE(s.custom_logistics_status,'') NOT IN %s
              AND COALESCE(pli.custom_sorted_qty,0) < pli.qty
            ORDER BY pli.idx""",
        (pick_list, item_code, _SORT_DONE), as_dict=True)
    if not rows:
        # A box whose parcel already left (or came back) takes no piece: an
        # old wall reopened a week later still shows those slots, and a
        # count that never filled would swallow a piece meant for a live
        # order. Say which parcel it was, so the sorter is not left guessing.
        gone = frappe.db.sql(
            """SELECT pli.sales_order, s.custom_logistics_status FROM `tabPick List Item` pli
               JOIN `tabSales Order` s ON s.name = pli.sales_order
               WHERE pli.parent = %s AND pli.item_code = %s
                 AND s.custom_logistics_status IN %s AND s.custom_logistics_status <> 'Label Printed'
                 AND COALESCE(pli.custom_sorted_qty,0) < pli.qty LIMIT 1""",
            (pick_list, item_code, _SORT_DONE))
        if gone:
            return {"ok": False, "reason": "gone", "order": gone[0][0], "status": gone[0][1],
                    "itemCode": item_code, "name": r.get("name"), "sku": r.get("sku")}
        on_list = frappe.db.exists(
            "Pick List Item", {"parent": pick_list, "item_code": item_code})
        return {"ok": False, "reason": "done" if on_list else "not_on_list",
                "itemCode": item_code, "name": r.get("name"), "sku": r.get("sku")}

    # Measured 2026-09-21: this check did not exist, and the wall's own
    # counter already excluded cancelled orders — so the board said an order
    # was finished while the scan kept feeding it, closed the box and printed
    # its label. Thirteen September orders were cancelled before their parcel
    # was cut and shipped regardless.
    live = [x for x in rows if not int(x.stopped or 0) and not int(x.removed or 0)]
    if not live and any(int(x.removed or 0) for x in rows):
        # Dropped from the order after it was picked: back to its shelf.
        gone = next(x for x in rows if int(x.removed or 0))
        return {"ok": False, "reason": "removed", "order": gone.so, "shelf": gone.warehouse or "",
                "itemCode": item_code, "name": r.get("name"), "sku": r.get("sku")}
    if not live:
        dead = rows[0]
        return {"ok": False, "reason": "stopped", "order": dead.so,
                "customer": dead.customer or "", "itemCode": item_code,
                "name": r.get("name"), "sku": r.get("sku")}
    # Some stopped, some not: the live boxes take the piece and the stopped
    # ones are simply not candidates. No message — nothing went wrong.
    rows = live

    # How far along each candidate order is, across ALL its lines — one
    # grouped read, not one per candidate: this runs inside the scan itself,
    # and six candidates meant six round trips before the sorter saw a slot.
    cands = sorted({x.so for x in rows})
    ph = ", ".join(["%s"] * len(cands))
    remaining, started = {}, {}
    for t in frappe.db.sql(
            f"""SELECT sales_order AS so,
                       SUM(qty) - SUM(COALESCE(custom_sorted_qty,0)) AS few,
                       SUM(COALESCE(custom_sorted_qty,0)) AS got
                FROM `tabPick List Item`
                WHERE parent = %s AND sales_order IN ({ph})
                GROUP BY sales_order""",
            [pick_list] + cands, as_dict=True):
        remaining[t.so] = int(t.few or 0)
        started[t.so] = int(t.got or 0) > 0
    rows.sort(key=lambda x: (0 if x.so == prefer else 1,
                             0 if started.get(x.so) else 1,
                             remaining.get(x.so, 9999),
                             0 if x.labelled else 1, int(x.idx or 0)))
    row = rows[0]

    # Atomic bump (two sorters, one wall): the WHERE guard means concurrent
    # scans can't both count the same unit.
    frappe.db.sql(
        """UPDATE `tabPick List Item`
           SET custom_sorted_qty = COALESCE(custom_sorted_qty,0) + 1
           WHERE name = %s AND COALESCE(custom_sorted_qty,0) < qty""", (row.name,))
    if not frappe.db.sql("SELECT ROW_COUNT()")[0][0]:
        # Someone else just filled this line — report the item as done.
        return {"ok": False, "reason": "done", "itemCode": item_code,
                "name": r.get("name"), "sku": r.get("sku")}
    from logistics_portal.api.scanlog import log_scan
    log_scan("sort", pick_list=pick_list, sales_order=row.so, item_code=item_code)

    # Re-read remaining AFTER the write so it reflects concurrent scans.
    left = int(frappe.db.sql(
        """SELECT SUM(qty) - SUM(COALESCE(custom_sorted_qty,0))
           FROM `tabPick List Item` WHERE parent = %s AND sales_order = %s""",
        (pick_list, row.so))[0][0] or 0)
    result = {"ok": True, "order": row.so, "itemCode": item_code,
              "sku": r.get("sku"), "name": r.get("name"),
              "orderRemaining": max(0, left), "orderComplete": left <= 0}
    if left <= 0:
        awb, lbl = frappe.db.get_value(
            "Sales Order", row.so, ["custom_awb", "custom_label_url"])
        # An AWB alone is not a label: the sticker is what goes on the box.
        if not has_label(row.so):
            # All items are sorted, but this parcel has NO carrier label — its
            # AWB never came back (measured root cause: a shipping CITY entered
            # in Arabic that Cathedis can't match). Do NOT flip it to 'Label
            # Printed': that would hand a label-less parcel to the driver as if
            # it were ready. Surface it so a dispatcher fixes the city / retries
            # the AWB. The item count still shows complete on the wall.
            result["orderComplete"] = True
            result["noLabel"] = True
            frappe.db.commit()
            return result
        # Conditional flip — exactly ONE scanner wins the status change, so the
        # auto-print fires once even if two devices complete the order together.
        frappe.db.sql(
            """UPDATE `tabSales Order` SET custom_logistics_status = 'Label Printed'
               WHERE name = %s AND COALESCE(custom_logistics_status,'')
                     IN ('Label Generated','Picked','Pending','')""", (row.so,))
        won = bool(frappe.db.sql("SELECT ROW_COUNT()")[0][0])
        result["orderComplete"] = won
        result["labelUrl"] = lbl or ""
        frappe.cache().delete_value("lp_board_summary")
    frappe.db.commit()
    return result


# The carrier sometimes answers the label request with nothing but its own
# base address — no report path, no PDF behind it. Measured 2026-09-17: 5 of
# 8,570 AWBs in 30 days (0.1%), every one of them already flipped to 'Label
# Printed'. The portal treated "has a URL" as "has a label", the sorter hit
# print, the endpoint threw, and the station printed the error page onto the
# label roll. A real Cathedis label URL runs ~121 characters and carries a
# report path; the useless ones are ~30 and carry none.
_LABEL_URL_MIN = 45


def _real_label_url(url):
    """A label URL you can actually fetch a label from."""
    u = (url or "").strip()
    return u if (len(u) >= _LABEL_URL_MIN and u.count("/") > 3) else ""


def _label_file(order):
    """The newest label PDF attached to this order, if any."""
    return frappe.db.get_value(
        "File", {"attached_to_doctype": "Sales Order", "attached_to_name": order,
                 "file_name": ["like", "%Label%.pdf"]},
        "name", order_by="creation desc") or frappe.db.get_value(
        "File", {"attached_to_doctype": "Sales Order", "attached_to_name": order,
                 "file_name": ["like", "%.pdf"]},
        "name", order_by="creation desc")


def has_label(order):
    """Is there a label for this parcel — a stored PDF or a fetchable URL?"""
    if _label_file(order):
        return True
    return bool(_real_label_url(frappe.db.get_value("Sales Order", order, "custom_label_url")))


@frappe.whitelist()
def label_pdf(order):
    """Stream a parcel's carrier label PDF from the portal's OWN origin so the
    sorting station can AUTO-print it in a hidden iframe.

    The label is a cross-origin Cathedis URL (custom_label_url), and a browser
    refuses to print a cross-origin frame — the old code's iframe.print() threw
    and fell back to window.open, which a post-scan callback gets popup-blocked,
    so nothing printed. But the same PDF is also saved as a private File on the
    Sales Order when the label is generated; served from here it's same-origin,
    so iframe.print() works. Gated to sorters; we read the File server-side, so
    the private-file HTTP permission check never blocks a packer."""
    _sort_gate()
    order = (order or "").strip()
    if not order:
        frappe.throw("No order.")
    fname = _label_file(order)
    content = None
    if not fname:
        # Not stored locally. If the carrier gave a real URL, fetch it once and
        # keep it, so the next print is same-origin like every other label.
        content = _fetch_carrier_label(order)
        if content is None:
            # Deliberately NOT frappe.throw: a throw renders an HTML error
            # page, and this endpoint's answer goes to a thermal printer. The
            # station checks the content type and prints nothing on this path.
            frappe.local.response.http_status_code = 404
            return {"ok": False, "order": order,
                    "reason": "No label for this parcel yet — retry the AWB from the orders board."}
    if content is None:
        content = frappe.get_doc("File", fname).get_content()
    frappe.local.response.filename = order.replace("#", "") + ".pdf"
    frappe.local.response.filecontent = content
    frappe.local.response.type = "pdf"


def _fetch_carrier_label(order):
    """Have the carrier render this parcel's label, keep it, and return it.

    Deliberately not a plain GET of custom_label_url: that URL sits behind the
    carrier's session, so an unauthenticated fetch comes back a login page and
    never a PDF. The integration's own client holds the session.

    It also holds the fix for the cause. The render call wants the delivery id
    as an INTEGER; handed the tracking number as a string, Cathedis answers
    with a Java cast error, and the integration then stores its own bare base
    address as the parcel's "label URL" — which is how five of 8,570 AWBs in
    thirty days ended up looking labelled with no label behind them
    (2026-09-17). Asking again, correctly, is all it takes.
    """
    if (frappe.db.get_value("Sales Order", order, "custom_tracking_company") or "") == "Sendit":
        try:
            from logistics_portal.api import sendit
            sendit.attach_label(order, frappe.db.get_value("Sales Order", order, "custom_awb"))
            frappe.db.commit()
        except Exception:
            frappe.db.rollback()
            return None
        fname = _label_file(order)
        return frappe.get_doc("File", fname).get_content() if fname else None
    try:
        trk = int(str(frappe.db.get_value(
            "Sales Order", order, "custom_tracking_number") or "").strip())
    except Exception:
        return None
    try:
        from ecommerce_integrations.shipping.cathedis import CathedisShipping
        carrier = CathedisShipping()
        carrier.authenticate()
        res = carrier.print_shipping_label(trk) or {}
        view = (((res.get("label_data") or {}).get("data") or [{}])[0].get("view") or {})
        views = view.get("views") or []
        path = (views[0].get("name") if views else "") or ""
        if not path:
            return None
        url = carrier.api_endpoint.rstrip("/") + "/" + path.lstrip("/")
        # The integration's own downloader: it carries the session cookie and
        # attaches the File exactly the way every other label was attached.
        carrier._download_and_attach_label(
            frappe.get_doc("Sales Order", order), url,
            f"Label-{order.replace('#', '')}.pdf")
        frappe.db.commit()
    except Exception:
        frappe.db.rollback()
        return None
    fname = _label_file(order)
    if not fname:
        return None
    try:
        return frappe.get_doc("File", fname).get_content()
    except Exception:
        return None


def _tote_for(pick_list, order):
    """What the picker is already carrying for this order, and where it came
    from. Measured 2026-09-08: 20 of the 102 orders on open drafts are
    part-picked, holding 41 pieces between them — and short-picking an order
    used to drop it off the list without ever telling anyone those pieces were
    in the tote. They then travel to packing with somebody else's order or are
    left in a corner, while the system still counts them as reserved for an
    order that is no longer being picked."""
    rows = frappe.db.sql(
        """SELECT pli.name, pli.item_code, pli.warehouse,
                  COALESCE(pli.custom_scanned_qty, 0) got
           FROM `tabPick List Item` pli
           WHERE pli.parent = %s AND pli.sales_order = %s
             AND COALESCE(pli.custom_scanned_qty, 0) > 0
           ORDER BY pli.idx""", (pick_list, order), as_dict=True)
    if not rows:
        return []
    meta = {r.name: r for r in frappe.db.sql(
        """SELECT name, custom_sku, item_name, image FROM `tabItem`
           WHERE name IN %s""", (tuple({r.item_code for r in rows}),), as_dict=True)}
    out = []
    for r in rows:
        m = meta.get(r.item_code) or {}
        out.append({"row": r.name, "itemCode": r.item_code,
                    "sku": (m.get("custom_sku") or "").strip(),
                    "name": m.get("item_name") or r.item_code,
                    "image": m.get("image") or "",
                    "shelf": (r.warehouse or "").replace(" - JM", ""),
                    "qty": int(float(r.got or 0))})
    return out


@frappe.whitelist()
def short_pick_start(pick_list, order):
    """What has to go back before this order can leave the list.

    An order must never ship incomplete (Ahmed, 2026-09-08), so when one line
    cannot be found the whole order comes off — and every piece already picked
    for it has to return to the shelf it came from. This answers 'what am I
    holding', before anything is removed.
    """
    _short_gate(pick_list)
    tote = _tote_for(pick_list, (order or "").strip())
    return {"order": order, "putBack": tote,
            "pieces": sum(t["qty"] for t in tote)}


@frappe.whitelist(methods=["POST"])
def short_pick_return(pick_list, order, code):
    """Scan one piece back onto its shelf. One scan, one piece.

    The scan is the proof. Without it the data says the piece went back and
    the shelf says otherwise — which is exactly the class of silent drift
    behind most of what this portal spends its time repairing.
    """
    _short_gate(pick_list)
    order = (order or "").strip()
    r = resolve_scan(code)
    item = r.get("itemCode")
    if not item:
        return {"ok": False, "reason": "unknown_item", "code": (code or "").strip()}
    row = frappe.db.sql(
        """SELECT name, COALESCE(custom_scanned_qty, 0) got, warehouse
           FROM `tabPick List Item`
           WHERE parent = %s AND sales_order = %s AND item_code = %s
             AND COALESCE(custom_scanned_qty, 0) > 0
           ORDER BY idx LIMIT 1""", (pick_list, order, item), as_dict=True)
    if not row:
        return {"ok": False, "reason": "not_in_tote", "itemCode": item,
                "name": r.get("name") or ""}
    # Guarded decrement: two devices on the same tote cannot double-count.
    frappe.db.sql(
        """UPDATE `tabPick List Item`
           SET custom_scanned_qty = COALESCE(custom_scanned_qty, 0) - 1
           WHERE name = %s AND COALESCE(custom_scanned_qty, 0) > 0""",
        (row[0].name,))
    if not frappe.db.sql("SELECT ROW_COUNT()")[0][0]:
        return {"ok": False, "reason": "not_in_tote", "itemCode": item}
    frappe.db.commit()
    left = _tote_for(pick_list, order)
    return {"ok": True, "itemCode": item, "name": r.get("name") or "",
            "shelf": (row[0].warehouse or "").replace(" - JM", ""),
            "putBack": left, "pieces": sum(t["qty"] for t in left)}


def _short_gate(pick_list):
    from logistics_portal.api.auth import resolve_role
    if not frappe.db.exists("Pick List", pick_list):
        frappe.throw("Unknown pick list.")
    pl = frappe.db.get_value("Pick List", pick_list,
                             ["custom_assigned_picker", "owner", "docstatus"], as_dict=True)
    user, role = frappe.session.user, resolve_role(frappe.session.user)
    if role != "manager" and user not in (pl.custom_assigned_picker, pl.owner):
        frappe.throw("You are not the picker for this list.", frappe.PermissionError)
    if pl.docstatus != 0:
        frappe.throw("This pick list is already submitted.")


def _row_item_code(rows, code):
    """The item code of the row a scanned/typed code names: the item code
    itself, or the SKU (custom_sku) of one of these rows' items."""
    code = (code or "").strip()
    if not code or any(r.item_code == code for r in rows):
        return code or None
    hit = frappe.db.get_value(
        "Item", {"name": ("in", list({r.item_code for r in rows})), "custom_sku": code}, "name")
    return hit or code


@frappe.whitelist()
def report_short_pick(pick_list, order, item_code=None, defer=0):
    """The picker can't find an item on the shelf. Chosen ops flow: pull that
    ORDER off the draft pick list (back to the problem pool, cool-down 24h so
    batching doesn't bounce it right back), notify the dispatchers, and let
    the picker keep working the rest of the list. Assigned picker / owner /
    manager only."""
    from logistics_portal.api.auth import resolve_role

    if not frappe.db.exists("Pick List", pick_list):
        frappe.throw("Unknown pick list.")
    pl = frappe.get_doc("Pick List", pick_list)
    user, role = frappe.session.user, resolve_role(frappe.session.user)
    if role != "manager" and user not in (pl.get("custom_assigned_picker"), pl.owner):
        frappe.throw("You are not the picker for this list.", frappe.PermissionError)
    if pl.docstatus != 0:
        frappe.throw("This pick list is already submitted.")

    so_name = (order or "").strip()
    rows = [r for r in (pl.get("locations") or []) if r.sales_order == so_name]
    if not rows:
        frappe.throw("That order isn't on this pick list.")
    # Pick Lists' stop removal sent the SKU on the label (custom_sku), not the
    # item code: the shelf mark below then matched no row and was never set,
    # and the comment carried a code the Short picks radar could not find
    # (PL-57055/57058/57059, 2026-11-05: "Unknown item." on Not there, and
    # "No stock in any bin" for items that had stock).
    item_code = _row_item_code(rows, item_code)

    # An order never ships incomplete, so it leaves the list whole — and so do
    # the pieces already picked for it. Letting it go while they sit in the
    # tote is how stock goes missing in a way nothing can trace: the system
    # frees the order, the shelf never gets its pieces back, and the count is
    # wrong from that moment on. The caller must either scan them back
    # (short_pick_return) or say plainly that it is doing it later.
    tote = _tote_for(pick_list, so_name)
    if tote and not int(defer or 0):
        frappe.throw(
            "Put these back first: " +
            ", ".join(f"{t['qty']}x {t['name'][:40]} to {t['shelf']}" for t in tote),
            frappe.ValidationError)

    keep = [r for r in pl.get("locations") if r.sales_order != so_name]
    deleted = False
    if keep:
        pl.set("locations", keep)
        pl.flags.ignore_permissions = True
        pl.save(ignore_permissions=True)
    else:
        # Last order on the list — the whole draft goes.
        frappe.delete_doc("Pick List", pick_list, force=1, ignore_permissions=True)
        deleted = True

    # The mark belongs on the shelf the picker was standing at, so the next
    # order carrying this item is not sent to the same empty bin. `rows` are
    # this order's lines on the list, each already pointing at the bin the
    # engine chose, which is exactly where the picker just looked.
    from logistics_portal.api.short_shelf import mark as _mark_shelf
    for _r in rows:
        if item_code and _r.item_code != item_code:
            continue
        _still = max(0.0, float(_r.qty or 0) - float(_r.picked_qty or 0))
        _mark_shelf(_r.item_code, _r.warehouse, _still or 1)

    # Kept for the audit trail and for reporting — no longer a gate.
    so = frappe.get_doc("Sales Order", so_name)
    if so.meta.has_field("custom_short_picked_at"):
        so.db_set("custom_short_picked_at", frappe.utils.now_datetime(),
                  update_modified=False)
    what = f" ({item_code})" if item_code else ""
    owed = ""
    if tote:
        # Deferred: the pieces are still on the trolley. Name them, with their
        # shelves, so somebody can close the loop instead of discovering it as
        # a stock difference weeks later.
        owed = (" STILL IN THE TOTE, to return: " +
                "; ".join(f"{t['qty']}x {t['itemCode']} -> {t['shelf']}" for t in tote))
    so.add_comment("Comment",
                   f"Short pick: item{what} not found on the shelf by {user} — "
                   f"pulled off {pick_list}; that shelf is held until it is "
                   f"counted or the belief expires.{owed}")

    # Tell the dispatchers something physical is wrong — ONCE.
    #
    # This fired per event per recipient, with none of the unread check or
    # cooldown that every other alert in the portal has. Measured 2026-09-18:
    # 3,462 short-pick notifications in seven days, 6,816 notifications in
    # total, and exactly ONE of them read. A bell that rings 200 times a week
    # per person is not a bell, and it buried every other alert with it —
    # order #259453 alone accounted for 55 rings.
    #
    # The ringing was honest: that order really was short-picked 55 times.
    # That is a floor problem, not an alert problem, and it is named in the
    # subject now so the repeat is the message rather than the noise.
    _tries = frappe.db.count("Comment", {
        "reference_doctype": "Sales Order", "reference_name": so_name,
        "comment_type": "Comment", "content": ("like", "Short pick:%")}) or 1
    _subject = (f"Short pick ×{_tries}: {so_name}" if _tries > 2
                else f"Short pick: {so_name}")
    _quiet = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-6)
    # Was SEED_ROLES alone, which reaches two dispatcher accounts and one that
    # is disabled — and never the accounts that actually cut the batches, since
    # they carry no logistics role at all. Same measured target set the urgent
    # flag uses, so both bells ring the same floor.
    from logistics_portal.api.orders import _floor_targets
    dispatchers = _floor_targets()
    for d in dispatchers:
        try:
            # Still unread, or rung in the last six hours: say nothing.
            if frappe.db.exists("Notification Log",
                                {"document_name": so_name, "for_user": d, "read": 0}):
                continue
            if frappe.db.exists("Notification Log",
                                {"document_name": so_name, "for_user": d,
                                 "creation": (">=", _quiet)}):
                continue
            frappe.get_doc({
                "doctype": "Notification Log",
                "subject": _subject,
                "email_content": f"{user} couldn't find item{what} on the shelf. "
                                 f"Order pulled off {pick_list}."
                                 + (f" This is attempt {_tries}." if _tries > 2 else "")
                                 + owed,
                "type": "Alert", "document_type": "Sales Order",
                "document_name": so_name, "for_user": d,
            }).insert(ignore_permissions=True)
        except Exception:
            pass
    frappe.publish_realtime("logistics_alert", {
        "severity": "warning", "title": f"Short pick: {so_name}",
        "detail": f"Item{what} missing on shelf — order back to the pool."})

    for k in ("lp_board_summary", "lp_pick_avail", "lp_consolidation"):
        frappe.cache().delete_value(k)
    frappe.db.commit()
    return {"ok": True, "order": so_name, "removedLines": len(rows),
            "plDeleted": deleted, "owed": tote if tote else []}


@frappe.whitelist()
def false_oos_worklist():
    """Orders shown out of stock while the pieces are on a Moroccan shelf.

    Measured 2026-09-02 on the live pile: 132 blocked orders, 135 blocking
    items. Of the stock those items DO have, 622 units sit in Justyol China
    and 11 in Maslak — another company, not a warehouse job. Only 137 units
    are in Morocco, and 82 of those are in zones that are perfectly pickable.

    The 82 are not boxes nobody noticed. Every one of them is one of exactly
    two problems, and they need opposite actions:

      batch   ERPNext's batch-aware resolver answers 0 for that item — the
              piece is on the shelf but the batch ledger puts it elsewhere.
              Moving it changes nothing; the LEDGER is what is wrong, and
              Batch Repair is what fixes it.
      draft   the stock is already committed to an OPEN DRAFT pick list.
              Nothing is lost — submit the draft, or cancel it and free the
              piece.

    Telling the floor to "go and move them" would have sent them to shelves
    for boxes ERPNext refuses either way, so the reason travels with the row.
    """
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Not authorized.", frappe.PermissionError)
    from logistics_portal.api.warehouses import excluded_zones

    rows = frappe.db.sql(
        f"""SELECT so.name so, so.customer_name customer, so.grand_total val,
                  {_LINE_CODE} c, {_LINE_NAME} nm,
                  {_LINE_NEED} need,
                  DATEDIFF(CURDATE(), DATE(so.creation)) age
           FROM `tabSales Order` so
           JOIN `tabSales Order Item` soi ON soi.parent = so.name {_LINE_JOIN}
           WHERE so.docstatus = 1 AND so.company = 'Justyol Morocco'
             AND so.custom_sales_status = 'Confirmed'
             AND COALESCE(so.custom_logistics_status, '') IN ('', 'Pending')
             AND (soi.qty - COALESCE(soi.delivered_qty, 0)) > 0""", as_dict=True)
    if not rows:
        return {"rows": [], "units": 0, "orders": 0}

    codes = sorted({r.c for r in rows})
    avail = _available_totals(set(codes))
    blocked, orders_of = set(), {}
    for r in rows:
        if avail.get(r.c, 0) < float(r.need or 0):
            blocked.add(r.c)
            orders_of.setdefault(r.c, []).append(
                {"order": r.so, "customer": r.customer or "",
                 "value": round(float(r.val or 0)), "age": int(r.age or 0),
                 "need": int(r.need or 0), "item": r.nm or r.c})
    if not blocked:
        return {"rows": [], "units": 0, "orders": 0}

    rej, ex = _ee_rejected(), set(excluded_zones())
    bins = frappe.db.sql(
        """SELECT item_code ic, warehouse wh, actual_qty a, reserved_qty rq
           FROM `tabBin` WHERE item_code IN %s AND actual_qty > 0""",
        (tuple(blocked),), as_dict=True)
    live = [b for b in bins
            if b.wh.endswith(" - JM") and b.wh not in ex and b.wh not in rej]
    if not live:
        return {"rows": [], "units": 0, "orders": 0}

    truth = _batch_truth({b.ic for b in live})
    from logistics_portal.api.short_shelf import active as _short_active
    empty_shelves = _short_active()
    # Stock already committed to a draft, per (item, bin) — the same claim
    # _resolve_bins subtracts, so the two agree on what "held" means.
    held = {}
    for r in frappe.db.sql(
            """SELECT pli.item_code, pli.warehouse, pli.parent,
                      SUM(GREATEST(pli.qty - pli.picked_qty, 0)) q
               FROM `tabPick List Item` pli
               JOIN `tabPick List` p ON p.name = pli.parent
               WHERE p.docstatus = 0 AND pli.item_code IN %s
               GROUP BY pli.item_code, pli.warehouse, pli.parent""",
            (tuple(b.ic for b in live),), as_dict=True):
        held.setdefault((r.item_code, r.warehouse), []).append(
            {"pl": r.parent, "qty": int(r.q or 0)})

    out, units = [], 0
    for b in live:
        free = float(b.a or 0) - float(b.rq or 0)
        holds = held.get((b.ic, b.wh)) or []
        # A picker who stood at this bin and found nothing is the strongest
        # evidence there is, and it outranks every ledger explanation: whatever
        # else is true of the row, the thing to do is count the shelf. Without
        # this branch such a bin fell through to "unknown" with no action —
        # measured 2026-09-09, that was the largest recoverable group in the
        # Out-of-stock pile (8 of 24 orders).
        if (b.ic, b.wh) in empty_shelves:
            why, action = "shelf", "count"
        elif free <= 0:
            why, action = "reserved", "release"
        elif b.ic in truth and truth[b.ic] <= 0:
            why, action = "batch", "batchRepair"
        elif holds:
            why, action = "draft", "openDraft"
        else:
            why, action = "unknown", ""
        units += int(b.a or 0)
        out.append({
            "itemCode": b.ic, "shelf": b.wh.replace(" - JM", ""),
            "units": int(b.a or 0), "why": why, "action": action,
            "drafts": holds[:3],
            "orders": orders_of.get(b.ic, [])[:6],
            "blockedOrders": len(orders_of.get(b.ic, [])),
        })

    meta = {r.name: r for r in frappe.db.sql(
        """SELECT name, custom_sku, item_name, image FROM `tabItem`
           WHERE name IN %s""", (tuple({o["itemCode"] for o in out}),), as_dict=True)}
    for o in out:
        m = meta.get(o["itemCode"]) or {}
        o["sku"] = (m.get("custom_sku") or "").strip()
        o["name"] = m.get("item_name") or o["itemCode"]
        o["image"] = m.get("image") or ""
    # Worst first: the row holding up the most orders, then the most stock.
    out.sort(key=lambda r: (-r["blockedOrders"], -r["units"]))
    by_why = {}
    for o in out:
        e = by_why.setdefault(o["why"], [0, 0])
        e[0] += 1
        e[1] += o["units"]
    return {"rows": out, "units": units,
            "orders": len({x["order"] for o in out for x in o["orders"]}),
            "byReason": [{"why": k, "rows": v[0], "units": v[1]}
                         for k, v in sorted(by_why.items(), key=lambda x: -x[1][1])]}
