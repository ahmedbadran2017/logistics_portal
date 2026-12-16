"""Move Stock — general bin-to-bin Material Transfers from the portal.

Covers the three flows the team still did from the desk (4,468 transfers in
6 months): shelf→shelf re-slotting, SLOW ZONE→shelf replenishment, and
Receiving Zone→shelf put-away. Every move is a submitted Material Transfer —
same audit trail as the desk, none of the desk.
"""

import frappe

# Movable network = every leaf JM warehouse EXCEPT transit / Turkey / archive /
# quarantine families. Unlike pickable_condition this deliberately INCLUDES the
# settings-excluded zones (SLOW, Receiving, Return) — moving stock in and out
# of them is exactly what this screen is for.
_BLOCK_LIKE = [
    "Goods In Transit%", "Work In Progress%", "Container%", "Air Freight%",
    "Cathedis%", "Turkey%", "V-Turkey%", "dsers%", "ERPNext%", "%Old%",
    "CORRECTING%", "Aria%", "ain sebaa%", "Yakuplu%", "Stores%",
    "Finished Goods%", "Rejected%", "Defective%",
]
_BLOCK_EXACT = ["Morocco - JM"]

# Warehouses stock may be pulled FROM but never pushed INTO: upstream supply
# points that live outside the Moroccan floor. Measured 2026-08-28: Yakuplu
# 1st Floor took 444 purchase receipts in 90 days and the team transferred
# from it onto Moroccan shelves 91 times (all to D3B) — from the DESK, because
# this screen blocked it. Sending Moroccan stock the other way would be a
# physical shipment, not a bin move, so the direction stays one-way.
#
# Air Freight is the same kind of lane. Eman loads it from Yakuplu on the
# Desk; the floor unloads it in Casablanca when the parcel lands. Before this
# screen existed the unloading was a Desk transfer (Reda, Khadija: 49 of them
# June–July, to Receiving or straight onto shelves). Once the screen blocked
# the family, the STE-10960 load (2026-09-22, 490 units) had no way off it:
# a towel in the hand on the Moroccan floor came back as "parked outside the
# movable network". There is one Air Freight warehouse for every flight, so
# the warehouse tree cannot say "landed" the way it does for a container.
# Holding the piece in Casablanca is the proof it landed.
_SUPPLY_ONLY_LIKE = ["Yakuplu%", "Air Freight%"]

# A container that has ARRIVED is a supply point too: it is unloaded into
# SLOW / Receiving, never loaded. Arrival is said in the warehouse tree — a
# container still under In Transit is at sea, one moved under the Moroccan
# floor (e.g. Soft Warehouse - JM) is in the building. Container 24 arrived
# in October with 2,799 units and this screen still called it "parked
# outside the movable network", so its unload (STE-13525..27, 1,737 units
# into SLOW) went through the Desk. The name pattern alone could not tell an
# arrived container from one at sea, and is_rejected_warehouse is the pick
# veto, not an arrival flag.
_CONTAINER_LIKE = "Container%"
_IN_TRANSIT_WH = "In Transit - JM"

SLOW_WH = "SLOW ZONE - JM"
_RECEIVING_LIKE = ["%receiv%", "%reception%"]

# Consignment goods are the supplier's, not ours: they live in that supplier's
# own section and may not mix into our bins. The policy — and the definition of
# "consignment" — belongs to supplier_portal; api/consignment.py is the single
# import point. See it before changing anything here.


def _movable_condition(col="name", as_source=False):
    """(sql, args) — WHERE fragment selecting warehouses stock may move
    between. `as_source=True` also admits the supply-only warehouses (pull
    from them, never push into them). Params only, no interpolated names."""
    blocked = [b for b in _BLOCK_LIKE
               if not (as_source and (b in _SUPPLY_ONLY_LIKE or b == _CONTAINER_LIKE))]
    parts = [f"{col} LIKE %s"] + [f"{col} NOT LIKE %s"] * len(blocked)
    args = ["% - JM"] + list(blocked)
    if as_source:
        # Only an arrived container (see _CONTAINER_LIKE).
        parts.append(f"({col} NOT LIKE %s OR {col} IN (SELECT w_c.name FROM `tabWarehouse` w_c "
                     "WHERE w_c.name LIKE %s AND IFNULL(w_c.parent_warehouse, '') NOT IN ('', %s)))")
        args += [_CONTAINER_LIKE, _CONTAINER_LIKE, _IN_TRANSIT_WH]
    parts.append(f"{col} NOT IN ({', '.join(['%s'] * len(_BLOCK_EXACT))})")
    args += _BLOCK_EXACT
    # A DISABLED warehouse is not a policy choice, it is a wall: ERPNext
    # refuses every stock transaction touching one ("Disabled Warehouse
    # Returns Adjustment - JM cannot be used"). The queries that read
    # tabWarehouse already said disabled = 0; the ones that read tabBin
    # never joined it, so the screen offered Returns Adjustment — 128 units
    # over 33 SKUs — as both a source and a destination, and every one of
    # those moves would have failed at submit. Said once, here, so no
    # caller has to remember it.
    parts.append(f"{col} NOT IN "
                 "(SELECT w_d.name FROM `tabWarehouse` w_d WHERE w_d.disabled = 1)")
    return " AND ".join(parts), args


def _receiving_condition(col):
    return ("(" + " OR ".join([f"LOWER({col}) LIKE %s"] * len(_RECEIVING_LIKE)) + ")",
            list(_RECEIVING_LIKE))


def _gate():
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("manager", "dispatcher", "returns", "packer"):
        frappe.throw("Not authorized to move stock.", frappe.PermissionError)


def _shelf_aisle_regexp():
    # A shelf bin: F1, H14A, B1C., AG-*, BAB-* — the sellable picking face.
    return ("(TRIM(REPLACE({c},' - JM','')) REGEXP '^[A-Za-z][0-9]{{1,2}}[A-Za-z]?[.]?$'"
            " OR UPPER({c}) LIKE 'AG-%%' OR UPPER({c}) LIKE 'BAB-%%')")


@frappe.whitelist()
def move_boot():
    """Everything the Move Stock screen needs on load: the valid warehouse
    list for the datalist, live zone KPIs, and today's transfer activity."""
    _gate()
    cond, args = _movable_condition("name")
    warehouses = [w[0] for w in frappe.db.sql(
        f"""SELECT name FROM `tabWarehouse`
            WHERE is_group = 0 AND disabled = 0 AND {cond} ORDER BY name""",
        tuple(args))]

    rcond, rargs = _receiving_condition("warehouse")
    recv = frappe.db.sql(
        f"""SELECT COUNT(DISTINCT item_code), COALESCE(SUM(actual_qty),0)
            FROM `tabBin` WHERE actual_qty > 0 AND warehouse LIKE %s AND {rcond}""",
        tuple(["% - JM", *rargs]))[0]
    slow = frappe.db.sql(
        """SELECT COUNT(DISTINCT item_code), COALESCE(SUM(actual_qty),0)
           FROM `tabBin` WHERE actual_qty > 0 AND warehouse = %s""", (SLOW_WH,))[0]
    today = frappe.db.sql(
        """SELECT COUNT(*), COALESCE(SUM(sed.qty),0)
           FROM `tabStock Entry` se
           JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
           WHERE se.purpose = 'Material Transfer' AND se.docstatus = 1
             AND se.posting_date = CURDATE()""")[0]

    return {
        "warehouses": warehouses,
        "kpis": {
            "receivingItems": int(recv[0] or 0), "receivingUnits": int(recv[1] or 0),
            "slowItems": int(slow[0] or 0), "slowUnits": int(slow[1] or 0),
            "todayMoves": int(today[0] or 0), "todayUnits": int(today[1] or 0),
        },
        "slowWh": SLOW_WH,
        "recent": _recent_moves(12),
        "atSea": _containers_at_sea(),
        "canLand": _can_land(),
    }


# --- A container lands --------------------------------------------------------
# Arrival is the warehouse tree (see _CONTAINER_LIKE): a container moves from
# under In Transit to under the Moroccan floor. Nobody remembered to do that
# on the Desk: Container 24 waited in October, and Containers 29 and 30 were
# in Casablanca on 2026-12-14 with 6,250 units this screen could not touch.
# So the screen lists the containers still at sea and a manager says "it
# arrived" here, one click, no Desk.
LANDED_PARENT = "Soft Warehouse - JM"


def _can_land():
    from logistics_portal.api.auth import resolve_role
    return resolve_role(frappe.session.user) == "manager"


def _containers_at_sea():
    """Containers still filed under In Transit that hold stock."""
    # Aliases must not be "items": on a frappe._dict, r.items is dict.items().
    return [{"warehouse": r.name, "label": r.name.replace(" - JM", ""), "items": int(r.n_items or 0),
             "units": int(r.n_units or 0)} for r in frappe.db.sql(
        """SELECT w.name, COUNT(b.name) n_items, SUM(b.actual_qty) n_units
           FROM `tabWarehouse` w JOIN `tabBin` b ON b.warehouse = w.name AND b.actual_qty > 0
           WHERE w.name LIKE %s AND w.parent_warehouse = %s AND w.is_group = 0 AND w.disabled = 0
           GROUP BY w.name ORDER BY w.name""", (_CONTAINER_LIKE, _IN_TRANSIT_WH), as_dict=True)]


@frappe.whitelist(methods=["POST"])
def container_arrived(warehouse):
    """A manager says the container is in Morocco: re-file it under the
    floor, so it becomes a source on this screen (unload only, never a
    target: Container% stays blocked as a destination)."""
    if not _can_land():
        frappe.throw("Only a manager marks a container as arrived.", frappe.PermissionError)
    warehouse = (warehouse or "").strip()
    w = frappe.db.get_value("Warehouse", warehouse, ["name", "parent_warehouse", "is_group"], as_dict=True)
    if not w or w.is_group or not warehouse.startswith("Container"):
        frappe.throw("Not a container warehouse.")
    if w.parent_warehouse != _IN_TRANSIT_WH:
        return {"ok": True, "already": True, "warehouse": warehouse}
    doc = frappe.get_doc("Warehouse", warehouse)
    doc.parent_warehouse = LANDED_PARENT
    doc.save()  # the tree (lft/rgt) follows on save
    doc.add_comment("Comment", f"Arrived in Morocco: moved from {_IN_TRANSIT_WH} to {LANDED_PARENT} "
                               f"from Move Stock by {frappe.session.user}.")
    return {"ok": True, "warehouse": warehouse, "atSea": _containers_at_sea()}


@frappe.whitelist()
def move_lookup(code):
    """Resolve a scanned/typed SKU: where it sits across the movable network
    (source candidates) — biggest holdings first."""
    _gate()
    from logistics_portal.api.picking import resolve_scan
    code = (code or "").strip()
    r = resolve_scan(code)
    item_code = r.get("itemCode")
    if not item_code:
        # A dead end helps nobody: this catalog is full of sibling SKUs that
        # differ by colour/size (…-blk-11y, …-wht/ant-12y), so a mistyped or
        # half-scanned code is the common case. Offer the family.
        head = code.split("-")[0][:12]
        near = []
        if len(head) >= 4:
            near = frappe.db.sql(
                """SELECT custom_sku, name, item_name FROM `tabItem`
                   WHERE custom_sku LIKE %s AND COALESCE(disabled, 0) = 0
                   ORDER BY custom_sku LIMIT 6""",
                (head + "%",), as_dict=True)
        return {"ok": False, "reason": "unknown_item", "code": code,
                "near": [{"sku": n.custom_sku, "itemCode": n.name,
                          "name": n.item_name or n.name} for n in near]}
    cond, args = _movable_condition("b.warehouse", as_source=True)
    bins = frappe.db.sql(
        f"""SELECT b.warehouse, b.actual_qty AS qty FROM `tabBin` b
            WHERE b.item_code = %s AND b.actual_qty > 0 AND {cond}
            ORDER BY b.actual_qty DESC LIMIT 20""",
        tuple([item_code, *args]), as_dict=True)
    if not bins:
        # "No stock anywhere" is often a lie: the piece exists but sits in a
        # warehouse this screen may not touch (Yakuplu, transit, quarantine).
        # Name the place — the operator can then decide, instead of guessing.
        parked = frappe.db.sql(
            """SELECT b.warehouse, b.actual_qty qty, w.parent_warehouse AS parent,
                      COALESCE(w.disabled, 0) AS off
               FROM `tabBin` b
               LEFT JOIN `tabWarehouse` w ON w.name = b.warehouse
               WHERE b.item_code = %s AND b.actual_qty > 0
               ORDER BY b.actual_qty DESC LIMIT 6""", (item_code,), as_dict=True)
        return {"ok": False,
                "reason": "parked" if parked else "no_stock",
                "itemCode": item_code, "name": r.get("name"), "sku": r.get("sku"),
                # `off` separates "this screen may not touch it" from
                # "nothing may touch it until the warehouse is switched back
                # on" — two different jobs for whoever reads the answer.
                "parked": [{"warehouse": b.warehouse.replace(" - JM", ""),
                            "qty": int(b.qty or 0),
                            "disabled": bool(b.off),
                            # a container still filed under In Transit: if
                            # it is in the building, re-file it to unload.
                            "atSea": b.warehouse.startswith("Container") and b.parent == _IN_TRANSIT_WH}
                           for b in parked]}
    image = frappe.db.get_value("Item", item_code, "image") or ""
    from logistics_portal.api.consignment import owner as _cn_owner
    sup, shelf = _cn_owner(item_code)
    return {"ok": True, "itemCode": item_code, "sku": r.get("sku") or "",
            "name": r.get("name") or item_code, "image": image,
            # Present => the screen fills the target in and locks it: this
            # piece has exactly one lawful destination.
            "consignment": {"supplier": sup, "warehouse": shelf} if shelf else None,
            "bins": [{"warehouse": b.warehouse, "qty": int(b.qty or 0)} for b in bins]}


@frappe.whitelist()
def move_stock(item_code, qty, source, target):
    """One submitted Material Transfer, server-validated on both ends."""
    _gate()
    qty = int(qty or 0)
    if qty <= 0:
        frappe.throw("Quantity must be at least 1.")
    if not frappe.db.exists("Item", item_code):
        frappe.throw("Unknown item.")
    source = (source or "").strip()
    target = (target or "").strip()
    if not source or not target:
        frappe.throw("Pick a source and a target bin.")
    if source == target:
        frappe.throw("Source and target are the same bin.")
    # Each end gets its own rule: a supply point may be pulled from, never
    # pushed into.
    scond, sargs = _movable_condition("name", as_source=True)
    ok_source = frappe.db.sql(
        f"""SELECT name FROM `tabWarehouse` WHERE name = %s
            AND is_group = 0 AND disabled = 0 AND {scond}""",
        tuple([source, *sargs]))
    if not ok_source:
        frappe.throw(f"{source} is not a movable bin.")
    tcond, targs = _movable_condition("name")
    ok_target = frappe.db.sql(
        f"""SELECT name FROM `tabWarehouse` WHERE name = %s
            AND is_group = 0 AND disabled = 0 AND {tcond}""",
        tuple([target, *targs]))
    if not ok_target:
        frappe.throw(f"{target} is not a valid target bin.")
    # Consignment stock answers to its owner's shelf and nowhere else — the
    # screen pre-fills it, this refuses the hand-typed alternative.
    from logistics_portal.api.consignment import owner as _cn_owner
    sup, shelf = _cn_owner(item_code)
    if shelf and target != shelf:
        frappe.throw(
            f"This piece is {sup}'s consignment stock — it may only go to "
            f"{shelf}. Mixed onto another bin, nobody can tell whose stock is "
            "whose when the supplier settles.")

    available = int(frappe.db.get_value(
        "Bin", {"warehouse": source, "item_code": item_code}, "actual_qty") or 0)
    if qty > available:
        frappe.throw(f"Only {available} in {source}.")

    # The source warehouse's company, never the global default (Maslak LTD has
    # no Stock Adjustment Account — the wrong order broke restock moves once).
    company = frappe.db.get_value("Warehouse", source, "company") \
        or frappe.defaults.get_global_default("company")
    se = frappe.get_doc({
        "doctype": "Stock Entry",
        "stock_entry_type": "Material Transfer",
        "company": company,
        "remarks": f"Portal move by {frappe.session.user}",
        "items": [{"item_code": item_code, "qty": qty,
                   "s_warehouse": source, "t_warehouse": target}],
    })
    se.flags.ignore_permissions = True
    se.insert(ignore_permissions=True)
    se.submit()
    frappe.db.commit()
    for k in ("lp_pick_avail", "lp_board_summary", "lp_consolidation"):
        frappe.cache().delete_value(k)
    return {"ok": True, "entry": se.name, "itemCode": item_code, "qty": qty,
            "source": source, "target": target,
            "remaining": max(0, available - qty)}


@frappe.whitelist()
def putaway_queue(limit=40):
    """What's sitting in the receiving zones waiting for a shelf, with the best
    target suggestion (the shelf already holding the same SKU, if any)."""
    _gate()
    limit = min(max(int(limit or 40), 1), 100)
    rcond, rargs = _receiving_condition("b.warehouse")
    shelf = _shelf_aisle_regexp().format(c="b2.warehouse")
    rows = frappe.db.sql(
        f"""SELECT b.item_code, b.warehouse AS source, b.actual_qty AS qty,
                   it.custom_sku AS sku,
                   COALESCE(NULLIF(it.item_name,''), b.item_code) AS name, it.image,
                   (SELECT b2.warehouse FROM `tabBin` b2
                     WHERE b2.item_code = b.item_code AND b2.actual_qty > 0
                       AND b2.warehouse LIKE '%% - JM' AND {shelf}
                     ORDER BY b2.actual_qty DESC LIMIT 1) AS suggest
            FROM `tabBin` b
            LEFT JOIN `tabItem` it ON it.name = b.item_code
            WHERE b.actual_qty > 0 AND b.warehouse LIKE %s AND {rcond}
            ORDER BY b.actual_qty DESC LIMIT %s""",
        tuple(["% - JM", *rargs, limit]), as_dict=True)
    # The SQL suggestion is "the shelf already holding this SKU", which for a
    # consignment piece is one of ours — the move supplier_portal refuses after
    # go-live. Swap in the owner's section rather than dropping the row: the
    # put-away is real (1,444 units were waiting on 2026-09-30) and move_stock
    # enforces the same destination anyway.
    from logistics_portal.api.consignment import sections_for
    sections = sections_for([r.item_code for r in rows])
    return {"rows": [{
        "itemCode": r.item_code, "sku": r.sku or "", "name": r.name,
        "image": r.image or "", "source": r.source, "qty": int(r.qty or 0),
        "suggest": sections.get(r.item_code) or r.suggest or "",
        "consignment": bool(sections.get(r.item_code)),
    } for r in rows]}


# --- Evacuation: what is in Receiving that the container is not ------------
# Receiving is an inbound lane, but it doubles as overflow, so when a container
# lands and the zone is vetoed while it is counted (2026-09-29: STE-11163,
# 4,413 units over 336 lines, then is_rejected_warehouse ticked the same hour)
# everything ELSE parked there freezes with it — 1,703 units over 388 items
# that have nothing to do with the container.
#
# Residue is defined by policy, not by guessing which pieces came off the
# boat: consignment and cross-dock stock should never sit in Receiving at all,
# whatever its age, and our own bulk counts once it has missed the 3-day
# put-away SLA the staleReceiving radar already uses. A freshly-landed
# container is none of those, so it stays out of this list by construction —
# no container has to be identified or tracked.
_PUTAWAY_SLA_DAYS = 3


@frappe.whitelist()
def evacuate_queue(limit=200):
    """Stock stranded in the receiving zones that has a home elsewhere, with
    that home resolved per row. Ordered by how wrong the placement is:
    someone else's goods first, then our own backlog."""
    _gate()
    limit = min(max(int(limit or 200), 1), 500)
    rcond, rargs = _receiving_condition("b.warehouse")
    shelf = _shelf_aisle_regexp().format(c="b2.warehouse")
    rows = frappe.db.sql(
        f"""SELECT b.item_code, b.warehouse AS source, b.actual_qty AS qty,
                   it.custom_sku AS sku, it.image,
                   COALESCE(NULLIF(it.item_name,''), b.item_code) AS name,
                   IFNULL(s.custom_fulfillment_model, '') AS model,
                   (SELECT MAX(sle.posting_date) FROM `tabStock Ledger Entry` sle
                     WHERE sle.item_code = b.item_code AND sle.warehouse = b.warehouse
                       AND sle.is_cancelled = 0 AND sle.actual_qty > 0) AS last_in,
                   (SELECT b2.warehouse FROM `tabBin` b2
                     WHERE b2.item_code = b.item_code AND b2.actual_qty > 0
                       AND b2.warehouse LIKE '%% - JM' AND {shelf}
                     ORDER BY b2.actual_qty DESC LIMIT 1) AS suggest
            FROM `tabBin` b
            LEFT JOIN `tabItem` it ON it.name = b.item_code
            LEFT JOIN `tabSupplier` s ON s.name = it.default_supplier
            WHERE b.actual_qty > 0 AND b.warehouse LIKE %s AND {rcond}""",
        tuple(["% - JM", *rargs]), as_dict=True)

    from logistics_portal.api.consignment import sections_for
    from logistics_portal.api.crossdock_in import CROSSDOCK_WH
    sections = sections_for([r.item_code for r in rows])
    cutoff = frappe.utils.add_days(frappe.utils.nowdate(), -_PUTAWAY_SLA_DAYS)

    out = []
    for r in rows:
        sec = sections.get(r.item_code)
        if sec:
            kind, target = "consignment", sec
        elif r.model == "Cross-dock":
            kind, target = "crossdock", CROSSDOCK_WH
        elif r.last_in and str(r.last_in) < cutoff:
            kind, target = "stale", (r.suggest or "")
        else:
            continue  # fresh stock of ours — a container mid-count lives here
        out.append({
            "itemCode": r.item_code, "sku": r.sku or "", "name": r.name,
            "image": r.image or "", "source": r.source, "qty": int(r.qty or 0),
            "kind": kind, "suggest": target,
            "days": frappe.utils.date_diff(frappe.utils.nowdate(), r.last_in)
                    if r.last_in else None,
        })
    rank = {"consignment": 0, "crossdock": 1, "stale": 2}
    out.sort(key=lambda x: (rank[x["kind"]], -x["qty"]))
    totals = {}
    for x in out:
        b = totals.setdefault(x["kind"], {"items": 0, "units": 0})
        b["items"] += 1
        b["units"] += x["qty"]
    return {"rows": out[:limit], "totals": totals,
            "items": len(out), "units": sum(x["qty"] for x in out)}


# --- A container does not belong in Receiving -------------------------------
# What actually happened on 2026-09-29 was a DESK Stock Entry, so a portal-side
# check could never have caught it — this is a doc hook for that reason.
# Measured over 340 Stock Entries into Receiving since 2026-06-01: 310 are a
# single line and the mean is 31 units. The threshold is VOLUME only, not line
# count — replaying a line rule over that history caught five entries that are
# plainly not containers (STE-07638 is 113 lines carrying 127 units, about one
# piece each: a multi-SKU correction sweep). Volume separates cleanly: four
# entries clear 500 units (4,413 / 1,000 / 987 / 931) while the largest that
# passes is 339 — the gap between 339 and 931 is empty, so 500 sits in open
# space rather than cutting through real work. Refuses 4 of 340 entries.
_CONTAINER_UNITS = 500


def guard_receiving_intake(doc, method=None):
    """Stock Entry validate: refuse a container-sized transfer INTO a receiving
    zone. Those bins are a pass-through; parking a whole container there is
    what forces someone to veto the zone, which freezes every unrelated piece
    already in it. Container warehouses exist for this and are permanently
    non-pickable, so counting in one blocks nothing."""
    try:
        rows = [i for i in (doc.get("items") or [])
                if (i.get("t_warehouse") or "") and _is_receiving(i.get("t_warehouse"))]
        if not rows:
            return
        units = sum(abs(float(i.get("transfer_qty") or i.get("qty") or 0)) for i in rows)
        if units < _CONTAINER_UNITS:
            return
        where = sorted({i.get("t_warehouse") for i in rows})
        frappe.throw(
            f"This moves {int(units)} units over {len(rows)} lines into "
            f"{', '.join(where)}. A receiving zone is a pass-through, and a load "
            "this size parked there is what forces the zone to be closed to "
            "picking — which freezes every unrelated piece already in it. Send "
            "it to a Container warehouse instead: those are permanently off "
            "picking, so it can be counted without blocking anything, and moved "
            "to shelves from there.",
            title="Send a container to a Container warehouse")
    except frappe.ValidationError:
        raise
    except Exception:
        # A guard must never be the reason a legitimate document cannot save.
        frappe.log_error(frappe.get_traceback()[:2000],
                         "stock_moves.guard_receiving_intake")


def _is_receiving(warehouse):
    n = (warehouse or "").lower()
    return any(k.strip("%") in n for k in _RECEIVING_LIKE)


@frappe.whitelist()
def replenish_queue(limit=40):
    """Shelves running dry while SLOW ZONE holds the same SKU: sold recently,
    shelf stock under the low threshold. Suggested qty = a week of cover."""
    _gate()
    from logistics_portal.api.inventory import _low_threshold
    limit = min(max(int(limit or 40), 1), 100)
    low = _low_threshold()
    shelf = _shelf_aisle_regexp().format(c="b.warehouse")
    rows = frappe.db.sql(
        f"""SELECT slow.item_code, slow.q AS slowQty,
                   COALESCE(sh.q, 0) AS shelfQty, s.sold,
                   it.custom_sku AS sku,
                   COALESCE(NULLIF(it.item_name,''), slow.item_code) AS name, it.image,
                   sh.top_wh AS suggest
            FROM (SELECT item_code, SUM(actual_qty) q FROM `tabBin`
                  WHERE warehouse = %s AND actual_qty > 0 GROUP BY item_code) slow
            JOIN (SELECT soi.item_code, SUM(soi.qty) sold FROM `tabSales Order Item` soi
                  JOIN `tabSales Order` so ON so.name = soi.parent
                  WHERE so.docstatus = 1 AND so.creation >= DATE_SUB(NOW(), INTERVAL 14 DAY)
                  GROUP BY soi.item_code) s ON s.item_code = slow.item_code
            LEFT JOIN (SELECT b.item_code, SUM(b.actual_qty) q,
                              SUBSTRING_INDEX(GROUP_CONCAT(b.warehouse ORDER BY b.actual_qty DESC), ',', 1) top_wh
                       FROM `tabBin` b
                       WHERE b.warehouse LIKE '%% - JM' AND b.actual_qty > 0 AND {shelf}
                       GROUP BY b.item_code) sh ON sh.item_code = slow.item_code
            LEFT JOIN `tabItem` it ON it.name = slow.item_code
            WHERE COALESCE(sh.q, 0) < %s
            ORDER BY s.sold DESC LIMIT %s""",
        (SLOW_WH, low, limit), as_dict=True)
    # SLOW ZONE → our pick face is by definition a move into our own bins, so
    # a consignment piece has no business in this queue at all.
    from logistics_portal.api.consignment import sections_for
    _cn = sections_for([r.item_code for r in rows])
    out = []
    for r in rows:
        if r.item_code in _cn:
            continue
        sold = float(r.sold or 0)
        week_cover = max(int(round(sold / 2.0)), low)  # 14d sales ÷ 2 = a week
        suggested = min(int(r.slowQty or 0), max(1, week_cover - int(r.shelfQty or 0)))
        out.append({
            "itemCode": r.item_code, "sku": r.sku or "", "name": r.name,
            "image": r.image or "", "slowQty": int(r.slowQty or 0),
            "shelfQty": int(r.shelfQty or 0), "sold14": int(sold),
            "suggested": suggested, "suggest": r.suggest or "",
        })
    return {"rows": out, "low": low, "slowWh": SLOW_WH}


def _recent_moves(limit=12):
    rows = frappe.db.sql(
        """SELECT se.name, se.owner, se.creation,
                  se.remarks, sed.item_code, sed.qty, sed.s_warehouse, sed.t_warehouse
           FROM `tabStock Entry` se
           JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
           WHERE se.purpose = 'Material Transfer' AND se.docstatus = 1
             AND se.creation >= CURDATE() - INTERVAL 2 DAY
           ORDER BY se.creation DESC LIMIT %s""", (limit,), as_dict=True)
    return [{
        "entry": r.name, "owner": r.owner or "", "time": str(r.creation)[5:16],
        "itemCode": r.item_code, "qty": int(r.qty or 0),
        "source": r.s_warehouse or "", "target": r.t_warehouse or "",
        "viaPortal": bool((r.remarks or "").startswith("Portal")),
    } for r in rows]


@frappe.whitelist()
def recent_moves(limit=12):
    _gate()
    return {"rows": _recent_moves(min(max(int(limit or 12), 1), 50))}


# ── Goods In (Material Receipt) ─────────────────────────────────────────────
# The desk flow this replaces: 925 Material Receipts in 6 months, avg 6 lines
# × 22 units, targets = Receiving Zone mostly but also SLOW / shelves. Rates
# are never typed by the floor — ERPNext auto-fills the item valuation, and
# zero-valuation items pass with allow_zero_valuation_rate (both observed on
# the desk entries).

RECEIVING_WH = "Receiving Zone - JM"


@frappe.whitelist()
def receive_lookup(code):
    """Resolve a scanned piece: identity only — qty is counted on the floor,
    value is ERPNext's job. Read-only, so it takes ANY portal role: the
    cycle count opened to the whole team (2026-09-11) and its
    scan-a-strange-piece flow died on a picker's PDA at the move gate —
    "Not authorized to move stock" for a person moving nothing."""
    from logistics_portal.api.auth import resolve_role
    if not resolve_role(frappe.session.user):
        frappe.throw("Portal users only.", frappe.PermissionError)
    from logistics_portal.api.picking import resolve_scan
    r = resolve_scan(code)
    item_code = r.get("itemCode")
    if not item_code:
        return {"ok": False, "reason": "unknown_item", "code": (code or "").strip()}
    image = frappe.db.get_value("Item", item_code, "image") or ""
    return {"ok": True, "itemCode": item_code, "sku": r.get("sku") or "",
            "name": r.get("name") or item_code, "image": image}


@frappe.whitelist()
def post_receipt(items=None, target=None, note=None):
    """One submitted Material Receipt for the whole session.
    items = [{item_code, qty}], target = a movable JM warehouse."""
    _gate()
    import json as _json
    if isinstance(items, str):
        items = _json.loads(items)
    items = items or []
    if not items:
        frappe.throw("Scan at least one item.")
    if len(items) > 300:
        frappe.throw("Too many lines for one receipt — post and start a new one.")
    target = (target or "").strip() or RECEIVING_WH
    cond, args = _movable_condition("name")
    ok = frappe.db.sql(
        f"""SELECT 1 FROM `tabWarehouse` WHERE name = %s
            AND is_group = 0 AND disabled = 0 AND {cond}""",
        tuple([target, *args]))
    if not ok:
        frappe.throw(f"{target} is not a valid receiving bin.")

    lines, total = [], 0
    for it in items:
        code = (it.get("item_code") or "").strip()
        qty = int(it.get("qty") or 0)
        if not code or qty <= 0:
            continue
        if not frappe.db.exists("Item", code):
            frappe.throw(f"Unknown item: {code}")
        # Rate stays empty on purpose: ERPNext fills the item valuation, and
        # allow_zero_valuation_rate lets first-ever receipts through at 0.
        lines.append({"item_code": code, "qty": qty, "t_warehouse": target,
                      "allow_zero_valuation_rate": 1})
        total += qty
    if not lines:
        frappe.throw("Scan at least one item.")

    company = frappe.db.get_value("Warehouse", target, "company") \
        or frappe.defaults.get_global_default("company")
    note = (note or "").strip()
    se = frappe.get_doc({
        "doctype": "Stock Entry",
        "stock_entry_type": "Material Receipt",
        "company": company,
        "remarks": f"Portal goods-in by {frappe.session.user}"
                   + (f" — {note}" if note else ""),
        "items": lines,
    })
    se.flags.ignore_permissions = True
    se.insert(ignore_permissions=True)
    se.submit()
    frappe.db.commit()
    for k in ("lp_pick_avail", "lp_board_summary", "lp_consolidation"):
        frappe.cache().delete_value(k)
    return {"ok": True, "entry": se.name, "lines": len(lines), "units": total,
            "target": target}


@frappe.whitelist()
def recent_receipts(limit=10):
    """Last goods-in entries (7 days) — one row per receipt, with totals."""
    _gate()
    limit = min(max(int(limit or 10), 1), 50)
    rows = frappe.db.sql(
        """SELECT se.name, se.owner, se.creation, se.remarks,
                  COUNT(*) AS ln, ROUND(SUM(sed.qty)) AS units,
                  MAX(sed.t_warehouse) AS target
           FROM `tabStock Entry` se
           JOIN `tabStock Entry Detail` sed ON sed.parent = se.name
           WHERE se.purpose = 'Material Receipt' AND se.docstatus = 1
             AND se.creation >= CURDATE() - INTERVAL 7 DAY
           GROUP BY se.name, se.owner, se.creation, se.remarks
           ORDER BY se.creation DESC LIMIT %s""", (limit,), as_dict=True)
    return {"rows": [{
        "entry": r.name, "owner": r.owner or "", "time": str(r.creation)[5:16],
        "lines": int(r.ln or 0), "units": int(r.units or 0),
        "target": r.target or "",
        "viaPortal": bool((r.remarks or "").startswith("Portal")),
    } for r in rows]}
