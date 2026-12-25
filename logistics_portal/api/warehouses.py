"""Configurable pickable-warehouse policy.

Single source of truth for "which JM warehouses can stock be pulled from" — used
by the Orders board OOS split and the pick-batching engine. Structural families
(defective / transit / correcting / old) are always excluded; the named ZONES
(Return, Receiving, Slow, PLT, Yakuplu, …) are toggled by a manager in Settings.
"""

import json
import re

import frappe
from logistics_portal.api import kv

# Always-off structural families (LIKE patterns) — transit/quarantine stock that
# is never sellable off the shelf, whatever the settings say. Goods In Transit /
# WIP / Cathedis hold stock that is physically NOT on the floor (carrier hands,
# containers at sea) — they were toggleable-by-omission before, a policy hole.
#
# "Consignment Receiving" belongs here rather than in DEFAULT_EXCLUDED: that
# default only applies when a manager has NEVER saved the zone list, and prod
# saved one long ago (28 zones), so a default would have been dead code. Goods
# sitting there have not been counted or put away into their supplier's
# section yet — promising them is promising a piece nobody has checked in.
# The `CN - … - JM` sections themselves stay pickable: that IS the pick face
# for consignment stock.
_FAMILY = ["Defective%", "Container%", "Air Freight%", "%Old%", "CORRECTING%",
           "Goods In Transit%", "Work In Progress%", "Cathedis%",
           "Consignment Receiving%", "Cross-dock Return%"]

# Configurable zones excluded by default (returned goods, per ops' new policy).
DEFAULT_EXCLUDED = ["Return Zone - JM", "Returns Adjustment - JM"]

_KEY = "lp_excluded_zones"

# ── sellable ≠ pickable ───────────────────────────────────────────────────
#
# A zone can hold perfectly good stock and still be closed to the pickers.
# SLOW ZONE is exactly that: 10,092 units on hand and 8,859 units out in the
# last 30 days, all of it feeding the pick face by hand — it is the working
# reserve. It is shut to picking so the floor never routes a picker there,
# which is a PICKING rule, and ee's controller enforces the same veto.
#
# But the confirmation agent is not asking "can a picker grab this off a
# face right now". They are asking "can we honour this order at all", and
# for that question a pallet in SLOW ZONE is stock. Answering the first
# question when the second was asked is how an agent gets told "out of
# stock" about an item with 1,500 pieces in the building — J-008094,
# 2026-09-21: 1,986 units in Morocco, 303 of them countable.
#
# Measured over 30 days: 40 of the 342 orders cancelled for "Out of stock"
# had the piece sitting in one of these zones at the moment of the cancel.
#
# SLOW ZONE only by default — the one Ahmed named. Everything else is a
# manager's decision in Settings, made against the on-hand numbers there,
# not a guess made here.
_SELL_KEY = "lp_sell_zones"
SELL_DEFAULT = ["SLOW ZONE - JM"]
_AISLE_RE = re.compile(r"^[A-Za-z]{1,2}\d{1,2}[A-Za-z]?\.?$")  # e.g. F1, H14A, B1C.


def excluded_zones():
    """The manager-configured list of excluded warehouse names (exact), or the
    default returns-zones if never set."""
    raw = frappe.db.get_default(_KEY)
    if raw:
        try:
            v = json.loads(raw)
            if isinstance(v, list):
                return [str(x) for x in v]
        except Exception:
            pass
    return list(DEFAULT_EXCLUDED)


def sell_zones():
    """Zones whose stock counts as sellable although the floor cannot pick
    from them. Never the structural families: a Defective or in-transit bin
    is not stock we can promise, whoever ticks it."""
    raw = frappe.db.get_default(_SELL_KEY)
    names = None
    if raw:
        try:
            v = json.loads(raw)
            if isinstance(v, list):
                names = [str(x) for x in v]
        except Exception:
            names = None
    if names is None:
        names = list(SELL_DEFAULT)
    return [n for n in names if n.endswith(" - JM") and not _family_excluded(n)]


def sellable_condition(col="warehouse"):
    """(sql, args) — pickable bins PLUS the sellable-but-not-pickable zones.
    The question this answers is "can we honour the order", not "can a picker
    take it off a face today"."""
    cond, args = pickable_condition(col)
    zones = sell_zones()
    if not zones:
        return cond, args
    return (f"(({cond}) OR {col} IN ({', '.join(['%s'] * len(zones))}))",
            args + list(zones))


def pickable_condition(col="warehouse"):
    """(sql, args) — a WHERE fragment on the given warehouse column selecting
    pickable JM bins: '% - JM', minus the structural families, minus the
    configured excluded zones. All values are %s params."""
    zones = excluded_zones()
    parts = [f"{col} LIKE %s"] + [f"{col} NOT LIKE %s"] * len(_FAMILY)
    args = ["% - JM"] + list(_FAMILY)
    if zones:
        parts.append(f"{col} NOT IN ({', '.join(['%s'] * len(zones))})")
        args += zones
    # Stock in a DISABLED warehouse cannot be delivered from, reserved
    # against, or moved — ERPNext refuses the transaction outright. It had
    # never been excluded here: Returns Adjustment is disabled, holds 128
    # units over 33 SKUs, and passed this filter. Nothing was oversold only
    # because ee's controller happens to veto that same warehouse — luck,
    # not design, and luck that would end the day someone re-listed it.
    parts.append(f"{col} NOT IN "
                 "(SELECT w_d.name FROM `tabWarehouse` w_d WHERE w_d.disabled = 1)")
    return " AND ".join(parts), args


def _family_excluded(name):
    n = (name or "").lower()
    # "consignment receiving" is spelled in full on purpose — "consignment"
    # alone would also swallow the CN sections, which must stay pickable.
    return any(k in n for k in ("defective", "container", "air freight", "old",
                                "correcting", "goods in transit",
                                "work in progress", "cathedis",
                                "consignment receiving"))


@frappe.whitelist()
def floor_map():
    """The REAL floor: every JM warehouse holding stock, rolled up into
    physical families — named zones as-is, lettered pick aisles grouped per
    rack letter, AG-*/BAB-* racks as one block each. No fabricated capacities
    or owners; share bars are relative to the biggest group."""
    groups = frappe.db.sql(
        """SELECT grp,
                  COUNT(DISTINCT item_code) AS skus,
                  COUNT(DISTINCT wh) AS bins,
                  ROUND(SUM(qty)) AS units,
                  ROUND(SUM(val)) AS value
           FROM (
             SELECT b.item_code, b.actual_qty AS qty,
                    b.actual_qty * b.valuation_rate AS val, b.warehouse AS wh,
                    CASE
                      WHEN TRIM(REPLACE(b.warehouse, ' - JM', ''))
                           REGEXP '^[A-Za-z][0-9]{1,2}[A-Za-z]?[.]?$'
                        THEN CONCAT('Aisles ', UPPER(LEFT(TRIM(REPLACE(b.warehouse, ' - JM', '')), 1)))
                      WHEN UPPER(b.warehouse) LIKE 'AG-%%' THEN 'AG racks'
                      WHEN UPPER(b.warehouse) LIKE 'BAB-%%' THEN 'BAB racks'
                      -- One section per supplier would list 20 near-empty
                      -- zones next to our own; the floor thinks of it as one
                      -- area, so roll it up like the racks.
                      WHEN b.warehouse LIKE 'CN - %%' THEN 'Consignment'
                      ELSE TRIM(REPLACE(b.warehouse, ' - JM', ''))
                    END AS grp
             FROM `tabBin` b
             WHERE b.warehouse LIKE '%% - JM' AND b.actual_qty > 0
           ) t
           GROUP BY grp
           ORDER BY units DESC""", as_dict=True)
    tot = frappe.db.sql(
        """SELECT COUNT(DISTINCT b.item_code), ROUND(SUM(b.actual_qty)),
                  ROUND(SUM(b.actual_qty * b.valuation_rate))
           FROM `tabBin` b
           WHERE b.warehouse LIKE '%% - JM' AND b.actual_qty > 0""")[0]
    excluded = set(excluded_zones())
    out = []
    for g in groups:
        name_jm = f"{g.grp} - JM"
        out.append({
            "key": g.grp, "label": g.grp,
            "aisleGroup": g.grp.startswith("Aisles ") or g.grp in ("AG racks", "BAB racks"),
            "bins": int(g.bins or 0), "skus": int(g.skus or 0),
            "units": int(g.units or 0), "value": int(g.value or 0),
            "offPick": name_jm in excluded or _family_excluded(name_jm),
        })
    return {
        "groups": out,
        "skus": int(tot[0] or 0), "units": int(tot[1] or 0),
        "value": int(tot[2] or 0),
        "offCount": sum(1 for g in out if g["offPick"]),
    }


@frappe.whitelist()
def warehouse_settings():
    """Manager: EVERY configurable pick zone (named, non-aisle, enabled leaf JM
    warehouse) and whether each is currently pickable. Starts from the
    Warehouse tree, not from Bins — zero-stock zones must be listed too, so a
    zone can be turned off BEFORE stock lands in it (the old Bin-based query
    hid 33 of the 62 zones). Aisle/rack shelf bins are always pickable and not
    listed; structural families show locked-off; empty locked ones (16 idle
    Containers) are noise and skipped."""
    _require_manager()
    excluded = set(excluded_zones())
    sellable = set(sell_zones())
    # NB: the SKU-count column is aliased item_count, NOT `items` — on a
    # frappe._dict row `r.items` resolves to the dict METHOD, and int(method)
    # raised TypeError on every call. That's why the Settings panel showed
    # "No configurable zones" since day one.
    rows = frappe.db.sql(
        """SELECT w.name AS warehouse,
                  COALESCE(ROUND(b.qty), 0) AS qty,
                  COALESCE(b.item_count, 0) AS item_count
           FROM `tabWarehouse` w
           LEFT JOIN (SELECT warehouse, SUM(actual_qty) qty,
                             COUNT(DISTINCT item_code) item_count
                      FROM `tabBin` GROUP BY warehouse) b ON b.warehouse = w.name
           WHERE w.name LIKE %s AND w.is_group = 0 AND w.disabled = 0""",
        ("% - JM",), as_dict=True)
    # The OTHER policy layer: ee's pick controller strips these warehouses at
    # save time no matter what the portal toggle says (measured: zero PL rows
    # from SLOW ZONE in 90 days while its toggle read ON). The page must show
    # that veto, or the toggle is a lie.
    from logistics_portal.api.picking import _ee_rejected
    vetoed = _ee_rejected()
    # A zone is closed to picking if EITHER policy says so. SLOW ZONE is the
    # case that matters: our own toggle reads ON, and ee vetoes it anyway —
    # which is why it needs the sellable tick even though it is not in the
    # excluded list.
    zones = []
    for r in rows:
        name = r.warehouse or ""
        short = (name[:-5] if name.endswith(" - JM") else name).strip()
        if _AISLE_RE.match(short) or short.upper().startswith(("AG-", "BAB-")):
            continue  # a shelf bin/rack, always pickable — not a configurable zone
        qty = int(r.qty or 0)
        if _family_excluded(name):
            if qty == 0:
                continue  # empty AND permanently locked — nothing to decide
            zones.append({"name": name, "short": short, "qty": qty,
                          "items": int(r.item_count or 0), "pickable": False,
                          "locked": True, "vetoed": name in vetoed,
                          "sellable": False, "sellLocked": True})
        else:
            # A zone can be closed to picking and still count as stock the
            # confirmation lane may promise. The two toggles are independent
            # on purpose; a zone that IS pickable is sellable by definition,
            # so its tick is locked on.
            blocked = name in excluded or name in vetoed
            zones.append({"name": name, "short": short, "qty": qty,
                          "items": int(r.item_count or 0), "pickable": name not in excluded,
                          "locked": False, "vetoed": name in vetoed,
                          "sellable": (not blocked) or name in sellable,
                          "sellLocked": not blocked})
    zones.sort(key=lambda z: (z["locked"], -z["qty"], z["short"].lower()))
    return {"zones": zones}


@frappe.whitelist()
def save_warehouse_settings(excluded=None, sellable=None):
    """Manager: persist the excluded (non-pickable) zones, and which of them
    still count as stock we can sell."""
    _require_manager()
    if isinstance(excluded, str):
        excluded = json.loads(excluded)
    excluded = [str(x).strip() for x in (excluded or []) if str(x).strip()]
    kv.set_default(_KEY, json.dumps(excluded))
    if sellable is not None:
        if isinstance(sellable, str):
            sellable = json.loads(sellable)
        # Store exactly what was ticked. An earlier draft kept only names
        # that were also in `excluded`, which silently dropped the one zone
        # this feature exists for: SLOW ZONE is not in the excluded list —
        # our pick toggle reads ON for it and ee's controller vetoes it
        # anyway. Filtering by our own list would have saved an empty
        # sellable set and quietly reverted the whole thing.
        keep = sorted({str(x).strip() for x in (sellable or []) if str(x).strip()})
        kv.set_default(_SELL_KEY, json.dumps(keep))
    # The policy scopes EVERY stock view — bust every cache built on it so a
    # toggle takes effect immediately across the portal, not after TTLs.
    # (kv.set_default above no longer wipes the whole site cache, which used
    # to hide any key missing from this list: restock zone rows, the slotting
    # plans' excluded-letter guard and the batch suggester read it too.)
    for k in ("lp_board_summary", "lp_pick_avail", "lp_consolidation",
              "lp_sku_dupes", "lp_problem_radar", "lp_restock_zone_rows"):
        frappe.cache().delete_value(k)
    for pat in ("lp_slotting_", "lp_suggest", "lp_board_sups:", "lp_board_cities:"):
        frappe.cache().delete_keys(pat)
    return {"ok": True, "excluded": excluded}


def _require_manager():
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) != "manager":
        frappe.throw("Only a manager can change pickable warehouses.", frappe.PermissionError)


# ---------------------------------------------------------------------------
# Shelf label studio — reprint SKU barcodes for stock whose labels have faded
# or were never there. Works one shelf at a time: pick a shelf, get its items
# with live piece counts, print Code-128(custom_sku) labels that the floor
# scanner reads straight back. The barcode is rendered client-side.
# ---------------------------------------------------------------------------
def _floor_gate():
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in (
            "manager", "dispatcher", "picker", "returns"):
        frappe.throw("Not authorized.", frappe.PermissionError)


# A shelf bin: single letter, 1–2 digits, optional trailing letter (e.g. H14A),
# under Justyol Morocco. Same shape the pick engine treats as a real shelf.
# The trailing `[.]?` admits shelves whose code carries a stray dot (e.g.
# "B1C. - JM", "D1C. - JM") — 23 real, stock-holding bins on prod named that
# way. Without it they vanished from the shelf-label picker (and the pick zone
# facet). inventory.py / stock_moves.py already allow the dot; this matches them.
_SHELF_REGEXP = "warehouse REGEXP '^[A-Z][0-9]{1,2}[A-Z]?[.]? - JM$'"


@frappe.whitelist()
def label_shelves():
    """Every shelf currently holding stock, grouped by zone (leading letter),
    for the shelf picker. Only shelves with stock — you can't label an empty
    one."""
    _floor_gate()
    rows = frappe.db.sql(
        f"""SELECT warehouse, COUNT(DISTINCT item_code) skus, SUM(actual_qty) units
            FROM `tabBin`
            WHERE {_SHELF_REGEXP} AND actual_qty > 0
            GROUP BY warehouse ORDER BY warehouse""", as_dict=True)
    zones = {}
    for r in rows:
        shelf = r.warehouse.replace(" - JM", "")
        zone = shelf[0]
        zones.setdefault(zone, []).append(
            {"shelf": shelf, "warehouse": r.warehouse,
             "skus": int(r.skus or 0), "units": int(r.units or 0)})
    return {"zones": [{"zone": z, "shelves": zones[z]} for z in sorted(zones)]}


# A handheld stops decoding reliably below a ~0.25mm narrow bar, and on a
# 203dpi thermal head that is 2 dots — anything finer prints as an unstable
# 1-or-2-dot bar. This is the floor every label payload is checked against.
_MIN_MODULE_MM = 0.25
_NARROWEST_STOCK_MM = 40.0   # the smallest stock in routine use
_QUIET_MODULES = 20          # 10 each side, per the Code 128 spec


def _code128_modules(text):
    """Module count of `text` in Code 128 with B/C auto-switching — the Python
    twin of frontend/src/lib/code128.js. Both must agree or the server would
    promise a width the printer does not produce."""
    t = "".join(c for c in str(text or "") if 32 <= ord(c) <= 126)
    if not t:
        return 0
    syms, i, in_c = 1, 0, False        # start symbol
    lead = len(t) - len(t.lstrip("0123456789"))
    if lead >= 4 or (lead == len(t) and lead >= 2 and lead % 2 == 0):
        in_c = True
    while i < len(t):
        run = 0
        while i + run < len(t) and t[i + run].isdigit():
            run += 1
        want = 2 if in_c else 4
        if run >= want:
            use = run if run % 2 == 0 else run - 1
            if not in_c:
                syms += 1
                in_c = True
            syms += use // 2
            i += use
            continue
        if in_c:
            syms += 1
            in_c = False
        syms += 1
        i += 1
    syms += 1                          # checksum
    return 11 * syms + 13              # + stop pattern


def _encodable(text):
    """Code 128 carries printable ASCII only. A SKU with a Turkish letter in it
    (İ, ı, Ş, ş — 143 of the 3,195 stocked SKUs) loses that character silently,
    so the printed barcode reads back as a string that matches NO item: the
    scan simply finds nothing. Such a SKU can never be the payload."""
    t = str(text or "")
    return bool(t) and all(32 <= ord(c) <= 126 for c in t)


def _fits(text, stock_mm=_NARROWEST_STOCK_MM):
    if not _encodable(text):
        return False
    n = _code128_modules(text)
    return bool(n) and stock_mm / (n + _QUIET_MODULES) >= _MIN_MODULE_MM


def _label_payloads(pairs):
    """item_code -> what to encode, and why.

    Measured 2026-08-31: of 3,195 SKUs stocked on shelves, only 918 are short
    enough to print a readable Code 128 on a 50x30mm label — the median SKU is
    16 characters and the longest is 47. Squeezing those into the label is what
    produced the bars the floor cannot scan.

    The item code is a 14-digit number, which subset C encodes in half the
    space, and resolve_scan() already accepts it (custom_sku -> Item Barcode ->
    item_code). So when the SKU will not fit, the barcode carries the item code
    while the human line still shows the SKU.

    The one trap: 9 items have a custom_sku equal to some OTHER item's item
    code. Scanning would resolve to the wrong product, because custom_sku wins.
    Those never get the fallback — they are flagged for a bigger label instead.
    """
    out = {}
    ics = [ic for ic, _sku in pairs]
    if not ics:
        return out
    clash = {r[0] for r in frappe.db.sql(
        """SELECT DISTINCT custom_sku FROM `tabItem`
           WHERE custom_sku IN %s""", (tuple(ics),))} if ics else set()

    # A SKU that names MORE THAN ONE product cannot be a barcode, however
    # short and however pretty it prints. 5,907 SKUs in this catalogue are
    # shared, and 37 of the items currently on shelves sit under one: PH10002
    # alone belongs to eighteen products - bordo, siyah, indigo, füme, grey -
    # so its label identifies a colour family, not a thing you can put away.
    # The item code always identifies exactly one product, which is what a
    # barcode is FOR. Readability is what the printed line under it is for.
    skus = [sku for _ic, sku in pairs if sku]
    unique = set()
    if skus:
        unique = {r[0] for r in frappe.db.sql(
            """SELECT custom_sku FROM `tabItem`
               WHERE custom_sku IN %s AND COALESCE(disabled, 0) = 0
               GROUP BY custom_sku HAVING COUNT(*) = 1""", (tuple(set(skus)),))}

    for ic, sku in pairs:
        if sku and sku in unique and _fits(sku):
            out[ic] = {"barcode": sku, "barcodeIsCode": False, "barcodeWide": False}
        elif ic not in clash and _fits(ic):
            out[ic] = {"barcode": ic, "barcodeIsCode": True, "barcodeWide": False,
                       # Why the code, not the SKU: too long, or shared with
                       # another product. The screen says which.
                       "barcodeShared": bool(sku and sku not in unique)}
        else:
            # Nothing safe fits the narrow stock: print the SKU, and say plainly
            # that this one needs the wide label.
            out[ic] = {"barcode": sku or ic, "barcodeIsCode": not sku,
                       "barcodeWide": True}
    return out


@frappe.whitelist()
def shelf_items(warehouse):
    """The items sitting on one shelf, with piece counts and the SKU to print.
    Items with no custom_sku are returned flagged, not dropped — the operator
    needs to see they exist and can't be labelled until a SKU is assigned."""
    _floor_gate()
    warehouse = (warehouse or "").strip()
    if not warehouse:
        frappe.throw("No shelf given.")
    # Confirm it's a real shelf bin, not an arbitrary warehouse name posted in.
    if not frappe.db.sql(
            f"SELECT 1 FROM `tabBin` WHERE warehouse = %s AND {_SHELF_REGEXP} LIMIT 1",
            (warehouse,)):
        frappe.throw("Not a shelf.")
    rows = frappe.db.sql(
        """SELECT b.item_code, b.actual_qty AS qty,
                  i.custom_sku AS sku,
                  COALESCE(NULLIF(i.item_name,''), b.item_code) AS name, i.image
           FROM `tabBin` b
           LEFT JOIN `tabItem` i ON i.name = b.item_code
           WHERE b.warehouse = %s AND b.actual_qty > 0
           ORDER BY i.custom_sku""", (warehouse,), as_dict=True)
    codes = _label_payloads([(r.item_code, (r.sku or "").strip()) for r in rows])
    items = [{
        "itemCode": r.item_code, "sku": (r.sku or "").strip(),
        "name": r.name, "qty": int(r.qty or 0), "image": r.image or "",
        "noSku": not (r.sku or "").strip(),
        # What the barcode must carry, decided here because only the server can
        # see whether a numeric fallback would collide with someone else's SKU.
        **codes.get(r.item_code, {}),
    } for r in rows]
    return {
        "shelf": warehouse.replace(" - JM", ""),
        "warehouse": warehouse,
        "items": items,
        "skus": len(items),
        "units": sum(i["qty"] for i in items),
        "noSkuCount": sum(1 for i in items if i["noSku"]),
    }


@frappe.whitelist()
def shelf_search(q="", limit=80):
    """Find a stocked item across ALL shelves by SKU / item code / name /
    barcode, so an operator can reprint one label without hunting for the shelf
    first. Returns each match with the shelf it sits on. Same shelf universe as
    the picker (_SHELF_REGEXP)."""
    _floor_gate()
    q = (q or "").strip()
    if len(q) < 2:
        return {"items": [], "shown": 0, "q": q}
    limit = min(max(int(limit or 80), 1), 200)
    like = f"%{q}%"
    rows = frappe.db.sql(
        f"""SELECT b.warehouse, b.item_code, b.actual_qty AS qty,
                   i.custom_sku AS sku,
                   COALESCE(NULLIF(i.item_name, ''), b.item_code) AS name, i.image
            FROM `tabBin` b
            JOIN `tabItem` i ON i.name = b.item_code
            WHERE {_SHELF_REGEXP} AND b.actual_qty > 0
              AND (i.custom_sku LIKE %(q)s OR b.item_code LIKE %(q)s
                   OR i.item_name LIKE %(q)s
                   OR EXISTS (SELECT 1 FROM `tabItem Barcode` bc
                              WHERE bc.parent = i.name AND bc.barcode LIKE %(q)s))
            ORDER BY (i.custom_sku = %(exact)s) DESC, b.actual_qty DESC
            LIMIT %(limit)s""",
        {"q": like, "exact": q, "limit": limit}, as_dict=True)
    items = [{
        "warehouse": r.warehouse, "shelf": (r.warehouse or "").replace(" - JM", ""),
        "itemCode": r.item_code, "sku": (r.sku or "").strip(),
        "name": r.name, "qty": int(r.qty or 0), "image": r.image or "",
        "noSku": not (r.sku or "").strip(),
    } for r in rows]
    return {"items": items, "shown": len(items), "q": q}
