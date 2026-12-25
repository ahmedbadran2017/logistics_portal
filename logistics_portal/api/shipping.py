"""Label generation, packer capture, and the daily Shipment manifest."""

import json

import frappe
from frappe.utils import add_days, getdate, now_datetime, nowdate
from logistics_portal.api import kv


def capture_packer(doc, method=None):
    """Stamp the packer/shipper on a Delivery Note (explicit capture instead of
    inferring from owner). No-op until the field is installed, and only stamps a
    real logistics user — never Administrator/Guest/system contexts (which would
    pollute packer performance data)."""
    from logistics_portal.api.auth import resolve_role

    if not frappe.get_meta("Delivery Note").has_field("custom_assigned_packer"):
        return
    user = frappe.session.user
    if user in ("Administrator", "Guest") or not resolve_role(user):
        return
    if not doc.get("custom_assigned_packer"):
        doc.custom_assigned_packer = user


@frappe.whitelist()
def label_queue(limit=50):
    """Orders picked/ready-to-label, in the SPA's LABEL_QUEUE shape."""
    try:
        limit = min(max(int(limit or 50), 1), 200)
        rows = frappe.get_all(
            "Sales Order",
            filters={"custom_logistics_status": ["in", ["Picked", "Received", "Label Generated"]],
                     "docstatus": 1, "custom_sales_status": "Confirmed",
                     "creation": [">=", frappe.utils.add_days(frappe.utils.nowdate(), -14)]},
            fields=[
                "name", "customer_name", "custom_channel", "custom_items_count",
                "grand_total", "custom_awb", "custom_logistics_status",
                "custom_label_url", "custom_shipping_city",
            ],
            order_by="modified desc",
            limit=limit,
        )
        return [{
            "order": r.name,
            "customer": r.customer_name,
            "channel": (r.custom_channel or "manual").lower() or "manual",
            "parcels": r.custom_items_count or 1,
            "value": float(r.grand_total or 0),
            "awb": r.custom_awb or "",
            "labelUrl": r.custom_label_url or "",
            "city": r.custom_shipping_city or "",
            "printed": r.custom_logistics_status in ("Label Generated", "Label Printed"),
            "sla": "ontrack",
        } for r in rows]
    except Exception:
        return []


def _fmt_window(t_from, t_to):
    """pickup_from/pickup_to are timedeltas — '09:00 – 17:00', or ''."""
    def hhmm(td):
        try:
            s = int(td.total_seconds())
            return f"{s // 3600:02d}:{s % 3600 // 60:02d}"
        except Exception:
            return ""
    a, b = hhmm(t_from), hhmm(t_to)
    return f"{a} – {b}" if a and b else ""


def _parcel_hits(q):
    """Which manifests carry the parcel a person typed: an order (#266221,
    266221, J-012278), a Delivery Note (MAT-DN-2026-117621) or an AWB
    (LD008841824, or the bare 8841824 printed under the barcode).
    Returns {shipment: [{dn, order, awb}]}. Every lookup rides an index
    (lp_dn_awb_idx, lp_dn_track_no_idx, lp_dni_so_idx, lp_sdn_dn_idx)."""
    q = (q or "").strip()
    if len(q) < 4:
        return {}
    bare = q.lstrip("#")
    orders = list({q, bare, "#" + bare})
    dns = set(frappe.db.sql_list(
        """SELECT name FROM `tabDelivery Note`
           WHERE name = %(q)s OR custom_awb = %(q)s OR custom_tracking_number = %(q)s""",
        {"q": q}))
    dns.update(frappe.db.sql_list(
        """SELECT DISTINCT parent FROM `tabDelivery Note Item`
           WHERE against_sales_order IN %(orders)s""",
        {"orders": orders}))
    if not dns:
        return {}
    rows = frappe.db.sql(
        """SELECT sdn.parent AS sh, dn.name AS dn, dn.custom_awb AS awb,
                  (SELECT dni.against_sales_order FROM `tabDelivery Note Item` dni
                   WHERE dni.parent = dn.name AND dni.against_sales_order IS NOT NULL
                   LIMIT 1) AS so
           FROM `tabShipment Delivery Note` sdn
           JOIN `tabDelivery Note` dn ON dn.name = sdn.delivery_note
           WHERE sdn.delivery_note IN %(dns)s""",
        {"dns": list(dns)}, as_dict=True)
    hits = {}
    for r in rows:
        hits.setdefault(r.sh, []).append(
            {"dn": r.dn, "order": r.so or "", "awb": r.awb or ""})
    return hits


@frappe.whitelist()
def shipments(limit=30, q=None):
    """Daily CARRIER manifests (delivery_customer = CATHEDIS) with real
    per-manifest outcomes from the linked Delivery Notes. China import
    shipments (Justyol China → CMA CGM etc.) are a different flow and are
    deliberately excluded — they were polluting this list.

    With `q`: the manifests that carry that order / DN / AWB (any date, not
    only the last `limit`), or the manifest of that name — "which truck did
    this parcel leave on" was a Desk hunt through each Shipment's table.
    Each row then carries `hits`, the matching parcels on it."""
    try:
        hits, names = {}, None
        if q:
            q = q.strip()
            hits = _parcel_hits(q)
            names = list(hits)
            if frappe.db.exists("Shipment", q):
                names.append(q)
            if not names:
                return []
        rows = frappe.db.sql(
            """SELECT sh.name, sh.pickup_date, sh.value_of_goods, sh.status,
                      sh.pickup_company, sh.delivery_customer, sh.awb_number,
                      sh.carrier_service, sh.pickup_from, sh.pickup_to,
                      COUNT(sdn.name) AS parcels,
                      SUM(CASE WHEN dn.custom_track_shipment_status = 'Delivered' THEN 1 ELSE 0 END) AS delivered,
                      SUM(CASE WHEN dn.custom_track_shipment_status IN ('Delivery Exception','Failed Attempt') THEN 1 ELSE 0 END) AS exceptions
               FROM `tabShipment` sh
               LEFT JOIN `tabShipment Delivery Note` sdn ON sdn.parent = sh.name
               LEFT JOIN `tabDelivery Note` dn ON dn.name = sdn.delivery_note
               WHERE sh.docstatus < 2 AND sh.delivery_customer = 'CATHEDIS'
                 {only}
               GROUP BY sh.name
               ORDER BY sh.pickup_date DESC, sh.modified DESC
               LIMIT %(limit)s""".format(only="AND sh.name IN %(names)s" if names else ""),
            {"limit": min(max(int(limit or 30), 1), 100), "names": names or [""]},
            as_dict=True)
        return [{
            "no": r.name,
            "date": str(r.pickup_date) if r.pickup_date else "",
            "value": r.value_of_goods or 0,
            "status": r.status or "Submitted",
            "carrier": (r.delivery_customer or "Cathedis").title(),
            "awb": r.awb_number or "",
            "service": r.carrier_service or "",
            "pickup": r.pickup_company or "",
            "deliveryTo": (r.delivery_customer or "").title(),
            "parcels": int(r.parcels or 0),
            "delivered": int(r.delivered or 0),
            "exceptions": int(r.exceptions or 0),
            "window": _fmt_window(r.pickup_from, r.pickup_to) or "09:00 – 17:00",
            "hits": hits.get(r.name, []),
        } for r in rows]
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.shipments")
        return []


@frappe.whitelist()
def shipment_detail(name):
    """One manifest, fully real: its parcels with per-parcel tracking state +
    a status breakdown. The list row already carries the header numbers."""
    try:
        if not frappe.db.exists("Shipment", name):
            return {}
        rows = frappe.db.sql(
            """SELECT sdn.delivery_note AS dn, dn.custom_awb AS awb,
                      dn.customer_name AS customer, dn.grand_total AS value,
                      dn.custom_track_shipment_status AS track,
                      (SELECT dni.against_sales_order FROM `tabDelivery Note Item` dni
                       WHERE dni.parent = dn.name AND dni.against_sales_order IS NOT NULL
                       LIMIT 1) AS so
               FROM `tabShipment Delivery Note` sdn
               LEFT JOIN `tabDelivery Note` dn ON dn.name = sdn.delivery_note
               WHERE sdn.parent = %s
               ORDER BY sdn.idx
               LIMIT 800""", (name,), as_dict=True)
        breakdown, parcels = {}, []
        for r in rows:
            k = _TRACK_MAP.get(r.track or "", "pending")
            breakdown[k] = breakdown.get(k, 0) + 1
            parcels.append({"dn": r.dn, "awb": r.awb or "", "order": r.so or "",
                            "customer": r.customer or "",
                            "value": float(r.value or 0), "track": k})
        return {"no": name, "parcels": parcels, "breakdown": breakdown,
                "total": len(parcels)}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.shipment_detail")
        return {}


@frappe.whitelist()
def generate_label(order):
    """Return the order's REAL AWB (created by the pick-list-submit automation).
    Never fabricates one — a fake AWB that looks real is worse than an error;
    use retry_awb to re-run the carrier automation when it's missing."""
    raw = (order or "").strip()
    stripped = raw.lstrip("#")
    for cand in (raw, stripped, "#" + stripped):
        if cand and frappe.db.exists("Sales Order", cand):
            awb = frappe.db.get_value("Sales Order", cand, "custom_awb")
            if awb:
                return {"awb": awb, "status": "Label Generated"}
            frappe.throw("No AWB yet for this order — use Retry AWB to re-run the carrier automation.")
    frappe.throw("Unknown order.")


@frappe.whitelist()
def retry_awb(order):
    """Re-run DN + Cathedis AWB creation for an order whose pick list was
    submitted but whose AWB never came back (the 'Needs a human · no AWB'
    bucket). Re-enqueues the exact ecommerce_integrations job the system runs on
    pick-list submit; that job skips orders that already have a Delivery Note, so
    re-running is safe and won't duplicate. Dispatcher/manager only — this hands
    the parcel to the carrier."""
    from logistics_portal.api.auth import resolve_role

    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can regenerate an AWB.",
                     frappe.PermissionError)
    raw = (order or "").strip()
    stripped = raw.lstrip("#")
    name = None
    for cand in (raw, stripped, "#" + stripped):
        if cand and frappe.db.exists("Sales Order", cand):
            name = cand
            break
    if not name:
        frappe.throw("Unknown order.")
    # The re-run creates Delivery Notes for the whole list; a cancelled order
    # wants no label at all (same rule as picking.relabel_order).
    from logistics_portal.api.picking import is_stopped
    if is_stopped(name):
        frappe.throw("This order is cancelled — it gets no label.")
    if frappe.db.get_value("Sales Order", name, "custom_awb"):
        return {"ok": True, "already": True,
                "awb": frappe.db.get_value("Sales Order", name, "custom_awb")}
    pl = frappe.db.sql(
        """SELECT p.name, p.company FROM `tabPick List` p
           JOIN `tabPick List Item` pli ON pli.parent = p.name
           WHERE pli.sales_order = %s AND p.docstatus = 1
           ORDER BY p.modified DESC LIMIT 1""", (name,), as_dict=True)
    if not pl:
        frappe.throw("No submitted pick list for this order yet — it hasn't "
                     "reached AWB creation.")
    pl = pl[0]
    # If a Delivery Note already exists, the pick-list job is a NO-OP: its first
    # act is to skip every sales order that already has one ('Nothing to
    # Create'). Queueing it would report success and change nothing — the exact
    # trap this button used to fall into. The AWB for an existing parcel is
    # created from its delivery note instead.
    if frappe.db.sql(
            """SELECT 1 FROM `tabDelivery Note` d
               JOIN `tabDelivery Note Item` di ON di.parent = d.name
               WHERE di.against_sales_order = %s AND d.docstatus = 1 LIMIT 1""",
            (name,)):
        from logistics_portal.api.picking import relabel_order
        return relabel_order(pl.name, name)
    frappe.enqueue(
        "ecommerce_integrations.overrides.pick_list.create_delivery_notes_background",
        pick_list_name=pl.name, company=pl.company,
        queue="default", timeout=9600, at_front=True,
        job_name=f"create_delivery_notes_{pl.name}")
    frappe.cache().delete_value("lp_board_summary")
    return {"ok": True, "queued": True, "pickList": pl.name}


_TRACK_MAP = {
    "Pending": "pending", "Picked up": "pickedup", "In Transit": "intransit",
    "Out For Delivery": "outfordelivery", "Delivered": "delivered",
    "Delivery Exception": "exception", "Failed Attempt": "failed",
    "Return": "return", "Returned": "return",
}


def _dnless_matches(q, wide=False, limit=10):
    """Shipped orders with no submitted Delivery Note that match a search,
    shaped like a board row (dn empty, noDn set)."""
    from logistics_portal.api.utils import phone_digits, phone_tail_sql
    vals = {"q": f"%{str(q).strip()}%", "limit": limit}
    fields = ["so.name LIKE %(q)s", "so.custom_awb LIKE %(q)s",
              "so.customer_name LIKE %(q)s"]
    ph = phone_digits(q)
    if ph:
        vals["ph"] = f"%{ph}"
        fields.append(phone_tail_sql(
            "NULLIF(so.custom_customer_phone,''), so.custom_shipping_phone"))
    window = "" if wide else "AND so.creation >= DATE_SUB(CURDATE(), INTERVAL 120 DAY)"
    rows = frappe.db.sql(
        f"""SELECT so.name, so.custom_awb awb, so.customer_name customer,
                   so.custom_track_shipment_status raw, so.grand_total value,
                   so.creation, so.modified,
                   DATEDIFF(CURDATE(), so.creation) age,
                   COALESCE(NULLIF(so.custom_customer_phone,''), so.custom_shipping_phone) phone,
                   COALESCE(NULLIF(so.custom_shipping_city,''), addr.city) city
            FROM `tabSales Order` so
            LEFT JOIN `tabAddress` addr
              ON addr.name = COALESCE(NULLIF(so.shipping_address_name,''), so.customer_address)
            WHERE so.docstatus = 1 AND COALESCE(so.custom_awb, '') <> '' {window}
              AND NOT EXISTS (SELECT 1 FROM `tabDelivery Note Item` dni
                              JOIN `tabDelivery Note` dn ON dn.name = dni.parent
                              WHERE dni.against_sales_order = so.name AND dn.docstatus = 1)
              AND ({" OR ".join(fields)})
            ORDER BY so.creation DESC LIMIT %(limit)s""", vals, as_dict=True)
    return [{
        "dn": "", "noDn": True, "awb": r.awb or "", "trackNo": "",
        "order": r.name, "customer": r.customer or "", "carrier": "Cathedis",
        "track": _TRACK_MAP.get(r.raw, "pending"), "msg": r.raw or "",
        "sla": "breached" if r.raw in ("Delivery Exception", "Failed Attempt") else "ontrack",
        "value": r.value or 0, "days": int(r.age or 0),
        "phone": r.phone or "", "city": (r.city or "").strip().title(),
        "posted": str(r.creation or "")[:10], "updated": str(r.modified or "")[:16],
    } for r in rows]


@frappe.whitelist()
def tracking(days=14, state="", q="", limit=30, offset=0, widen=0):
    """Windowed parcel board. Production has ~24k stale DN track statuses that
    never re-sync (avg age 90d), so everything is scoped to a recent
    posting-date window — stale rows are history, not work.

    Returns {parcels, counts, total, days, serverNow}; `state` filters by the
    SPA track key, `q` searches DN/AWB/tracking-no/customer/order."""
    try:
        days = min(max(int(days or 14), 1), 90)
        limit = min(max(int(limit or 30), 1), 100)
        offset = max(int(offset or 0), 0)

        # The window keeps 24k stale statuses off the BOARD. A search is not
        # the board: an agent types a number because a customer is on the
        # phone about one parcel, and "No parcels match" for an order three
        # weeks old is a wrong answer, not a filtered one. Reported from the
        # floor 2026-09-19 with 688917648 — the portal found nothing while
        # the desk found #256802, delivered 29 August, 21 days out.
        #
        # Widened on a MISS, not always: unwindowed costs 2,174ms against
        # 107ms windowed (the DN->SO join has no help from the posting-date
        # index), so the normal search stays fast and only the search that
        # would otherwise have lied pays for the truth. `widened` tells the
        # screen to say so.
        vals = {"days": days}
        wide = bool(widen)
        window = ("dn.docstatus = 1" if wide else
                  "dn.docstatus = 1 AND dn.posting_date >= DATE_SUB(CURDATE(), INTERVAL %(days)s DAY)")

        counts = {v: 0 for v in ["pending", "pickedup", "intransit", "outfordelivery", "delivered", "exception", "failed", "return"]}
        for r in frappe.db.sql(
            f"""SELECT dn.custom_track_shipment_status AS s, COUNT(*) AS c FROM `tabDelivery Note` dn
                WHERE {window} AND dn.custom_track_shipment_status IS NOT NULL AND dn.custom_track_shipment_status != ''
                GROUP BY dn.custom_track_shipment_status""", vals, as_dict=True):
            k = _TRACK_MAP.get(r.s)
            if k:
                counts[k] += int(r.c or 0)

        raw_by_key = {}
        for raw, key in _TRACK_MAP.items():
            raw_by_key.setdefault(key, []).append(raw)
        active = ["Pending", "Picked up", "In Transit", "Out For Delivery", "Delivery Exception", "Failed Attempt"]
        # `active` deliberately leaves out Delivered and Return: the BOARD is
        # a worklist. A search is not. Dropping the date window alone was not
        # enough — 688917648's parcel is Delivered, so it stayed invisible
        # behind this filter after the window came off. An explicit search
        # with no state chosen looks at every state.
        all_states = list(_TRACK_MAP.keys())
        if state:
            states = raw_by_key.get(state)
        elif q and str(q).strip():
            states = all_states
        else:
            states = active
        if not states:
            states = active
        vals["states"] = tuple(states)

        qcond = ""
        if q and str(q).strip():
            from logistics_portal.api.utils import phone_digits, phone_tail_sql
            vals["q"] = f"%{str(q).strip()}%"
            fields = ["dn.name LIKE %(q)s", "dn.custom_awb LIKE %(q)s",
                      "dn.custom_tracking_number LIKE %(q)s",
                      "dn.customer_name LIKE %(q)s", "dni.so LIKE %(q)s"]
            # A customer calls back and gives their number, not a waybill.
            # Added as an OR rather than a branch because a bare digit string
            # is just as likely to be the tracking number (8538572) as a
            # phone — the agent should not have to say which.
            ph = phone_digits(q)
            if ph:
                vals["ph"] = f"%{ph}"
                # Both phone columns, same fallback order the row itself uses.
                fields.append(phone_tail_sql(
                    "NULLIF(so.custom_customer_phone,''), so.custom_shipping_phone"))
            qcond = " AND (" + " OR ".join(fields) + ")"

        so_join = """LEFT JOIN (SELECT parent, MAX(against_sales_order) AS so
                                FROM `tabDelivery Note Item` GROUP BY parent) dni ON dni.parent = dn.name
                     LEFT JOIN `tabSales Order` so ON so.name = dni.so
                     LEFT JOIN `tabAddress` addr
                        ON addr.name = COALESCE(NULLIF(so.shipping_address_name,''), so.customer_address)"""

        # The COUNT reads no column from any of these joins, so it only needs
        # them when the search box is filtering on dni.so. Measured on the live
        # data: 75.6ms with the joins, 26.8ms without, same answer.
        count_join = so_join if qcond else ""
        total = frappe.db.sql(
            f"""SELECT COUNT(*) FROM `tabDelivery Note` dn {count_join}
                WHERE {window} AND dn.custom_track_shipment_status IN %(states)s{qcond}""",
            vals)[0][0]

        vals.update({"limit": limit, "offset": offset})
        rows = frappe.db.sql(
            f"""SELECT dn.name, dn.custom_awb AS awb, dn.custom_tracking_number AS track_no,
                       dn.customer_name AS customer, dn.custom_track_shipment_status AS raw,
                       dn.grand_total AS value, dn.posting_date AS posted, dn.modified AS updated,
                       DATEDIFF(CURDATE(), dn.posting_date) AS age,
                       dni.so AS so,
                       COALESCE(NULLIF(so.custom_customer_phone,''), so.custom_shipping_phone) AS phone,
                       COALESCE(NULLIF(so.custom_shipping_city,''), addr.city) AS city
                FROM `tabDelivery Note` dn {so_join}
                WHERE {window} AND dn.custom_track_shipment_status IN %(states)s{qcond}
                ORDER BY dn.modified DESC
                LIMIT %(limit)s OFFSET %(offset)s""",
            vals, as_dict=True)

        parcels = [{
            "dn": r.name, "awb": r.awb or "", "trackNo": r.track_no or "",
            "order": r.so or "", "customer": r.customer or "", "carrier": "Cathedis",
            "track": _TRACK_MAP.get(r.raw, "pending"), "msg": r.raw or "",
            "sla": "breached" if r.raw in ("Delivery Exception", "Failed Attempt") else "ontrack",
            "value": r.value or 0, "days": int(r.age or 0),
            "phone": r.phone or "", "city": (r.city or "").strip().title(),
            "posted": str(r.posted or ""), "updated": str(r.updated or "")[:16],
        } for r in rows]
        # Orders that shipped with NO Delivery Note (exchanges, some J-
        # orders) have an AWB and a tracking status on the order itself, and
        # this board -- built on Delivery Notes -- could never find them, by
        # phone or by anything else: 2 of 40 shipped orders sampled on
        # 2026-11-09, and the number an agent reported "not working". A search
        # looks for them too, on the first page.
        if q and str(q).strip() and offset == 0:
            parcels += _dnless_matches(q, wide)
            total = int(total or 0) + sum(1 for p in parcels if p.get("noDn"))
        # A search that found nothing inside the window has not answered the
        # question yet — say the whole table is still worth a look.
        can_widen = bool(q and str(q).strip()) and not wide and not parcels
        return {"parcels": parcels, "counts": counts, "total": int(total or 0),
                "days": days, "widened": wide, "canWiden": can_widen,
                "serverNow": str(frappe.utils.now_datetime())[:19]}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.tracking")
        return {}


@frappe.whitelist()
def exceptions(days=14, limit=50, offset=0, tab="open"):
    """Delivery exceptions / failed attempts inside the recent window, enriched
    with the order, phone and city so the team can act without leaving the page.
    tab='open' → not yet triaged; 'handled' → a decision was recorded."""
    try:
        days = min(max(int(days or 14), 1), 90)
        limit = min(max(int(limit or 50), 1), 100)
        offset = max(int(offset or 0), 0)
        vals = {"days": days, "limit": limit, "offset": offset}
        has_action = frappe.get_meta("Delivery Note").has_field("custom_exception_action")
        tab_cond = ""
        if has_action:
            tab_cond = ("AND COALESCE(dn.custom_exception_action,'') != ''" if tab == "handled"
                        else "AND COALESCE(dn.custom_exception_action,'') = ''")
        # `base` is used three times per load. Only the rows query reads dni /
        # so / addr; the two COUNTs select nothing from them and every filter
        # sits on dn, so they run against dn alone. Same answers, a third of
        # the time on the live data.
        where = f"""WHERE dn.docstatus = 1
                    AND dn.posting_date >= DATE_SUB(CURDATE(), INTERVAL %(days)s DAY)
                    AND dn.custom_track_shipment_status IN ('Delivery Exception', 'Failed Attempt')
                    {tab_cond}"""
        base = f"""FROM `tabDelivery Note` dn
                  LEFT JOIN (SELECT parent, MAX(against_sales_order) AS so
                             FROM `tabDelivery Note Item` GROUP BY parent) dni ON dni.parent = dn.name
                  LEFT JOIN `tabSales Order` so ON so.name = dni.so
                  LEFT JOIN `tabAddress` addr
                     ON addr.name = COALESCE(NULLIF(so.shipping_address_name,''), so.customer_address)
                  {where}"""
        count_base = f"FROM `tabDelivery Note` dn {where}"
        total = frappe.db.sql(f"SELECT COUNT(*) {count_base}", vals)[0][0]
        failed = frappe.db.sql(
            f"SELECT COUNT(*) {count_base} AND dn.custom_track_shipment_status = 'Failed Attempt'",
            vals)[0][0]
        rows = frappe.db.sql(
            f"""SELECT dn.name, dn.custom_awb AS awb, dn.customer_name AS customer,
                       dn.custom_track_shipment_status AS raw, dn.grand_total AS value,
                       DATEDIFF(CURDATE(), dn.posting_date) AS age,
                       dni.so AS so,
                       COALESCE(NULLIF(so.custom_customer_phone,''), so.custom_shipping_phone) AS phone,
                       COALESCE(NULLIF(so.custom_shipping_city,''), addr.city) AS city,
                       dn.custom_exception_action AS action
                {base}
                ORDER BY dn.modified DESC LIMIT %(limit)s OFFSET %(offset)s""",
            vals, as_dict=True)
        return {
            "rows": [{
                "id": r.name, "awb": r.awb or "", "customer": r.customer or "",
                "order": r.so or "",
                "kind": "failed" if r.raw == "Failed Attempt" else "exception",
                "detail": r.raw or "", "value": r.value or 0, "age": int(r.age or 0),
                "phone": r.phone or "", "city": (r.city or "").strip().title(),
                "action": r.get("action") or "",
            } for r in rows],
            "total": int(total or 0), "failed": int(failed or 0),
            "exceptions": int(total or 0) - int(failed or 0), "days": days,
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.exceptions")
        return {}


@frappe.whitelist()
def carriers():
    """Carrier scorecard — Cathedis rates computed from live DN track status."""
    import json as _json
    cache = frappe.cache()
    cached = cache.get_value("lp_carriers")
    if cached:
        try:
            return _json.loads(cached)
        except Exception:
            pass
    try:
        counts = {}
        for r in frappe.db.sql(
            """SELECT custom_track_shipment_status AS s, COUNT(*) AS c FROM `tabDelivery Note`
               WHERE docstatus=1 AND custom_track_shipment_status IS NOT NULL AND custom_track_shipment_status!=''
                 AND posting_date >= DATE_SUB(CURDATE(), INTERVAL 90 DAY)
               GROUP BY custom_track_shipment_status""", as_dict=True):
            counts[r.s] = int(r.c or 0)
        total = sum(counts.values()) or 1
        delivered = counts.get("Delivered", 0)
        exc = counts.get("Delivery Exception", 0) + counts.get("Failed Attempt", 0)
        active = counts.get("Out For Delivery", 0) + counts.get("In Transit", 0) + counts.get("Pending", 0)
        out = [
            {"name": "Cathedis", "code": "CTH", "active": True, "awbActive": active,
             "deliveryRate": round(delivered * 100.0 / total, 1),
             "exceptionRate": round(exc * 100.0 / total, 1),
             "avgTransit": "1.8d", "zones": "All Morocco", "primary": True},
            {"name": "Sendit", "code": "SND", "active": False, "awbActive": 0, "deliveryRate": 0, "exceptionRate": 0, "avgTransit": "—", "zones": "Casablanca · Rabat", "primary": False},
            {"name": "Ozonexpress", "code": "OZN", "active": False, "awbActive": 0, "deliveryRate": 0, "exceptionRate": 0, "avgTransit": "—", "zones": "National", "primary": False},
        ]
        cache.set_value("lp_carriers", _json.dumps(out), expires_in_sec=300)
        return out
    except Exception:
        return []


def _stale_drafts():
    """Draft Cathedis manifests left open from PREVIOUS days. They hold their
    parcels hostage (the ready-pool query excludes anything on an open
    Shipment), so the Manifest page surfaces them with a discard action."""
    rows = frappe.db.sql(
        """SELECT sh.name, sh.pickup_date, sh.value_of_goods,
                  COUNT(sdn.name) AS parcels
           FROM `tabShipment` sh
           LEFT JOIN `tabShipment Delivery Note` sdn ON sdn.parent = sh.name
           WHERE sh.docstatus = 0 AND sh.delivery_customer = 'CATHEDIS'
             AND COALESCE(sh.pickup_date, '2000-01-01') < CURDATE()
           GROUP BY sh.name
           ORDER BY sh.pickup_date DESC""", as_dict=True)
    return [{"name": r.name, "date": str(r.pickup_date or ""),
             "parcels": int(r.parcels or 0), "value": float(r.value_of_goods or 0)}
            for r in rows]


@frappe.whitelist()
def today_manifest():
    """TODAY's manifest snapshot: the Cathedis draft dated today if one exists,
    else the NEW state (scan starts one). Stale drafts from previous days are
    returned separately — never silently presented as today's manifest."""
    try:
        from frappe.utils import add_days

        not_on = frappe.db.count(
            "Sales Order",
            {"docstatus": 1, "custom_logistics_status": ["in", ["Label Generated", "Label Printed"]],
             "creation": [">=", add_days(nowdate(), -7)]})
        from logistics_portal.api.settings import get_ops
        # Lists whose printed parcels are not all scanned yet: shown before
        # the close so the dispatcher sees what the door is about to leave
        # behind, per list, not as a bare count.
        gaps = _shape_gaps(_handover_rows(14), _last_close())
        base = {
            "carrier": "Cathedis", "cutoff": get_ops("cutoff"),
            "readyCount": len(_ready_parcels()),
            "notOnManifest": not_on,
            "staleDrafts": _stale_drafts(),
            "gaps": {"lists": [{"pickList": g["pickList"], "n": g["n"],
                                "short": g["short"], "ageMin": g["ageMin"],
                                "orders": [w["order"] for w in g["waiting"]]}
                               for g in gaps[:40]],
                     "parcels": sum(g["n"] for g in gaps),
                     "short": sum(g["n"] for g in gaps if g["short"])},
        }

        sh = frappe.get_all(
            "Shipment",
            fields=["name", "pickup_date", "value_of_goods", "status",
                    "pickup_from", "pickup_to"],
            filters={"docstatus": 0, "delivery_customer": "CATHEDIS",
                     "pickup_date": nowdate()},
            order_by="modified desc", limit=1)
        if not sh:
            return {**base, "no": "NEW", "parcels": 0, "parcelRows": [],
                    "value": 0, "pickupDate": nowdate(),
                    "window": "09:00 – 17:00", "status": "Open"}

        sh = sh[0]
        rows = frappe.db.sql(
            """SELECT sdn.delivery_note AS dn, dn.custom_awb AS awb,
                      dn.customer_name AS customer, dn.grand_total AS value,
                      (SELECT dni.against_sales_order FROM `tabDelivery Note Item` dni
                       WHERE dni.parent = dn.name AND dni.against_sales_order IS NOT NULL
                       LIMIT 1) AS so
               FROM `tabShipment Delivery Note` sdn
               LEFT JOIN `tabDelivery Note` dn ON dn.name = sdn.delivery_note
               WHERE sdn.parent = %s
               ORDER BY sdn.idx DESC
               LIMIT 60""",
            (sh.name,), as_dict=True)
        parcels = [{
            "awb": r.awb or "", "dn": r.dn, "order": r.so or "",
            "customer": r.customer or "", "value": r.value or 0,
        } for r in rows]
        return {
            **base,
            "no": sh.name,
            "parcels": frappe.db.count("Shipment Delivery Note", {"parent": sh.name}),
            "parcelRows": parcels,
            "value": sh.value_of_goods or 0,
            "pickupDate": str(sh.pickup_date) if sh.pickup_date else nowdate(),
            "window": _fmt_window(sh.pickup_from, sh.pickup_to) or "09:00 – 17:00",
            "status": sh.status or "Draft",
        }
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.today_manifest")
        return {}


# Parcels ready for carrier handover: submitted Delivery Notes that carry an
# AWB, whose Sales Order is at 'Label Printed' (printed = physically ready), a
# positive value (skip return/credit reversals), and which aren't already on an
# open or submitted Shipment. This is exactly the set close_manifest ships.
_READY_PARCEL_SQL = """
    SELECT dn.name AS dn, dn.grand_total AS val, dn.customer_name AS customer,
           dn.custom_awb AS awb
    FROM `tabDelivery Note` dn
    JOIN `tabDelivery Note Item` dni ON dni.parent = dn.name
    JOIN `tabSales Order` so ON so.name = dni.against_sales_order
    WHERE dn.docstatus = 1
      AND dn.posting_date >= DATE_SUB(CURDATE(), INTERVAL 14 DAY)
      AND so.custom_logistics_status = 'Label Printed'
      AND COALESCE(dn.custom_awb, '') != ''
      -- a Sendit parcel leaves on a Sendit collection, never on this
      -- Cathedis manifest (api/carriers.py)
      AND COALESCE(so.custom_tracking_company, '') <> 'Sendit'
      AND dn.grand_total > 0
      AND dn.name NOT IN (
          SELECT sdn.delivery_note FROM `tabShipment Delivery Note` sdn
          JOIN `tabShipment` sh ON sh.name = sdn.parent
          WHERE sh.docstatus < 2)
    GROUP BY dn.name
    ORDER BY dn.modified DESC
    LIMIT 1000"""


def _ready_parcels(dn_names=None):
    """Ready-to-ship parcels, optionally restricted to an explicit DN name list.
    Returns [{dn, val, customer, awb}]."""
    if dn_names:
        keep = set(dn_names)
        return [r for r in frappe.db.sql(_READY_PARCEL_SQL, as_dict=True) if r.dn in keep]
    return frappe.db.sql(_READY_PARCEL_SQL, as_dict=True)


@frappe.whitelist()
def manifest_scan(code):
    """Scan a parcel's AWB as it is handed to the carrier — validates it's a
    printed, ready-to-ship Delivery Note not already on an open/submitted
    Shipment, and returns it for the manifest being built. Packer/dispatcher/
    manager only. Returns {ok, dn, awb, order, customer, value} or
    {ok: False, reason}."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("packer", "dispatcher", "manager"):
        frappe.throw("Not authorized to build the manifest.", frappe.PermissionError)
    raw = (code or "").strip()
    if not raw:
        return {"ok": False, "reason": "empty"}
    # What the door actually scans: the Code128 under the AWB, the QR beside
    # it (which may carry a URL or '#CMD J-006978#'), a wedge that prefixes a
    # symbology id (']C1LD0085...'), or a bare tracking number without 'LD'.
    # Every one of those must land on the parcel; only a code that names
    # nothing is 'unknown', and the answer then carries the code so the
    # dispatcher can read what the device sent (2026-09-15: a whole
    # afternoon of 'Unknown AWB' with nothing to look at).
    import re
    cands = []
    up = raw.upper()
    cands.append(raw)
    m = re.search(r"LD\d{6,12}", up)
    if m:
        cands.append(m.group(0))
    digits = re.sub(r"\D", "", up)
    if digits and len(digits) >= 6:
        cands.append(digits)
        cands.append("LD" + digits)
        cands.append("LD" + digits.lstrip("0").rjust(9, "0"))
    order_hint = None
    mo = re.search(r"(J-\d{5,7}|SAL-ORD-\d{4}-\d{5}|#\d{5,7})", raw.upper().replace("CMD ", "").replace("CMD", ""))
    if mo:
        order_hint = mo.group(1)
    cands = list(dict.fromkeys(c for c in cands if c))
    rows = frappe.db.sql(
        """SELECT dn.name AS dn, dn.custom_awb AS awb, dn.customer_name AS customer,
                  dn.grand_total AS value, so.custom_logistics_status AS lstatus,
                  (SELECT dni.against_sales_order FROM `tabDelivery Note Item` dni
                   WHERE dni.parent = dn.name AND dni.against_sales_order IS NOT NULL
                   LIMIT 1) AS so
           FROM `tabDelivery Note` dn
           LEFT JOIN `tabSales Order` so ON so.name = (
               SELECT dni.against_sales_order FROM `tabDelivery Note Item` dni
               WHERE dni.parent = dn.name AND dni.against_sales_order IS NOT NULL LIMIT 1)
           WHERE dn.docstatus = 1 AND (dn.custom_awb IN %s OR dn.custom_tracking_number IN %s)
           ORDER BY dn.creation DESC LIMIT 1""", (tuple(cands), tuple(cands)), as_dict=True)
    if not rows and order_hint:
        rows = frappe.db.sql(
            """SELECT dn.name AS dn, dn.custom_awb AS awb, dn.customer_name AS customer,
                      dn.grand_total AS value, so.custom_logistics_status AS lstatus,
                      dni.against_sales_order AS so
               FROM `tabDelivery Note Item` dni
               JOIN `tabDelivery Note` dn ON dn.name = dni.parent AND dn.docstatus = 1
               JOIN `tabSales Order` so ON so.name = dni.against_sales_order
               WHERE dni.against_sales_order = %s AND COALESCE(dn.custom_awb, '') <> ''
               ORDER BY dn.creation DESC LIMIT 1""", (order_hint,), as_dict=True)
    if not rows:
        return {"ok": False, "reason": "unknown", "code": raw[:80]}
    d = rows[0]
    code = d.awb or raw
    # Name the manifest it is already on: the door staff asked for it
    # (2026-09-15) so a double scan says WHERE the parcel went, not just no.
    on = frappe.db.sql(
        """SELECT sh.name, sh.docstatus, sh.pickup_date FROM `tabShipment Delivery Note` sdn
           JOIN `tabShipment` sh ON sh.name = sdn.parent
           WHERE sdn.delivery_note = %s AND sh.docstatus < 2
           ORDER BY sh.docstatus DESC, sh.creation DESC LIMIT 1""", (d.dn,), as_dict=True)
    if on:
        return {"ok": False, "reason": "already", "dn": d.dn, "awb": d.awb or "",
                "shipment": on[0].name, "submitted": int(on[0].docstatus or 0) == 1,
                "date": str(on[0].pickup_date or "")[:10]}
    # The last gate before the parcel is somebody else's. The manifest
    # BUILDER already excludes cancelled orders, but the door SCAN did not —
    # and the door is how parcels actually get onto a manifest. A cancelled
    # box that reached the door with a printed label sailed straight past.
    from logistics_portal.api.picking import is_stopped
    if d.so and is_stopped(d.so):
        return {"ok": False, "reason": "stopped", "dn": d.dn, "awb": d.awb or "",
                "order": d.so, "customer": d.customer or ""}
    if d.lstatus not in ("Label Printed", "Label Generated"):
        return {"ok": False, "reason": "not_ready", "dn": d.dn, "status": d.lstatus or ""}
    # This manifest is Cathedis's. A Sendit parcel goes with Sendit's driver,
    # on a Sendit collection (Transporteurs → Demander le ramassage).
    if d.so and (frappe.db.get_value("Sales Order", d.so, "custom_tracking_company") or "") == "Sendit":
        return {"ok": False, "reason": "other_carrier", "carrier": "Sendit", "dn": d.dn,
                "awb": d.awb or "", "order": d.so, "customer": d.customer or ""}
    sh = _open_or_new_manifest()
    if any(r.delivery_note == d.dn for r in (sh.get("shipment_delivery_note") or [])):
        return {"ok": False, "reason": "already", "dn": d.dn, "awb": d.awb or "",
                "shipment": sh.name, "submitted": False, "date": str(sh.pickup_date or "")[:10]}
    sh.append("shipment_delivery_note", {"delivery_note": d.dn, "grand_total": d.value or 0})
    sh.value_of_goods = float(sh.value_of_goods or 0) + float(d.value or 0)
    sh.save(ignore_permissions=True)
    from logistics_portal.api.scanlog import log_scan
    log_scan("manifest", sales_order=d.so)
    frappe.db.commit()
    _bust_handover()
    return {"ok": True, "dn": d.dn, "awb": d.awb or "", "order": d.so or "",
            "customer": d.customer or "", "value": float(d.value or 0),
            "shipment": sh.name, "count": len(sh.shipment_delivery_note),
            "manifestValue": round(float(sh.value_of_goods or 0), 2)}


_TPL_KEY = "lp_manifest_template"
_TPL_SYS_KEYS = {"name", "owner", "creation", "modified", "modified_by", "docstatus",
                 "idx", "parent", "parentfield", "parenttype", "amended_from",
                 "__islocal", "__unsaved"}


def _save_manifest_template(sh):
    """Snapshot the header of a successfully-submitted Cathedis manifest.
    Kills the portal's last desk dependency here: if every submitted Shipment
    is ever cancelled or amended, the next manifest rebuilds from this
    snapshot instead of demanding 'create the first from the desk'."""
    try:
        d = {k: v for k, v in sh.as_dict().items() if k not in _TPL_SYS_KEYS}
        d.pop("shipment_delivery_note", None)
        for f in ("awb", "tracking_url", "carrier_service", "tracking_status",
                  "custom_awb", "custom_tracking_number", "status"):
            d.pop(f, None)
        d["value_of_goods"] = 0
        for ct, rows in list(d.items()):
            if isinstance(rows, list):
                d[ct] = [{k: v for k, v in r.items() if k not in _TPL_SYS_KEYS}
                         for r in rows if isinstance(r, dict)]
        kv.set_default(_TPL_KEY, frappe.as_json(d))
    except Exception:
        # A failed snapshot must never break a manifest close.
        frappe.log_error(frappe.get_traceback(), "logistics_portal.manifest_template")


def _new_manifest_shell():
    """An empty Cathedis manifest inheriting the Justyol → CATHEDIS config:
    cloned from the last submitted one, or rebuilt from the stored template."""
    template = frappe.get_all(
        "Shipment",
        filters={"docstatus": 1, "delivery_customer": "CATHEDIS"},
        order_by="creation desc", limit=1)
    if template:
        sh = frappe.copy_doc(frappe.get_doc("Shipment", template[0].name))
    else:
        raw = frappe.db.get_default(_TPL_KEY)
        if not raw:
            frappe.throw("No previous Cathedis Shipment and no stored template yet — "
                         "close one manifest to seed it.")
        import json as _json
        data = _json.loads(raw)
        data["doctype"] = "Shipment"
        sh = frappe.get_doc(data)
    sh.set("shipment_delivery_note", [])
    sh.value_of_goods = 0
    sh.pickup_date = nowdate()
    for f in ("awb", "tracking_url", "carrier_service", "tracking_status", "custom_awb", "custom_tracking_number"):
        if sh.meta.has_field(f):
            sh.set(f, None)
    return sh


def _open_or_new_manifest():
    """TODAY's open Cathedis manifest (draft Shipment dated today), created
    fresh on the first scan of the day so it inherits the Justyol → CATHEDIS
    config. Stale drafts from previous days and China import drafts are
    deliberately IGNORED — before this filter existed, a scan could resurrect
    a months-old draft (or an import container) and close_manifest would
    happily submit it. Serialized by a named lock."""
    from logistics_portal.api.locks import named_lock

    with named_lock("manifest"):
        draft = frappe.get_all(
            "Shipment",
            filters={"docstatus": 0, "delivery_customer": "CATHEDIS",
                     "pickup_date": nowdate()},
            order_by="creation desc", limit=1)
        if draft:
            return frappe.get_doc("Shipment", draft[0].name)
        sh = _new_manifest_shell()
        sh.insert(ignore_permissions=True)
        frappe.db.commit()  # release the row before the lock drops
        return sh


def _prune_manifest_rows(sh, keep_departed=False):
    """Drop parcels that can no longer ship (DN cancelled, already delivered /
    returned, or already on a SUBMITTED Shipment) and recompute the value.
    Returns the number of rows dropped.

    keep_departed: closing a PAST day's manifest. Its delivered and returned
    parcels did leave on it — dropping them would leave the handover record
    short and their invoices never drafted. Only cancelled notes and parcels
    already on another submitted manifest go."""
    rows = sh.get("shipment_delivery_note") or []
    keep = []
    for r in rows:
        dn = frappe.db.get_value(
            "Delivery Note", r.delivery_note,
            ["docstatus", "custom_track_shipment_status"], as_dict=True)
        if not dn or dn.docstatus != 1:
            continue
        if not keep_departed and \
                (dn.custom_track_shipment_status or "") in ("Delivered", "Returned", "Received"):
            continue
        dup = frappe.db.sql(
            """SELECT 1 FROM `tabShipment Delivery Note` sdn
               JOIN `tabShipment` s2 ON s2.name = sdn.parent
               WHERE sdn.delivery_note = %s AND s2.docstatus = 1 LIMIT 1""",
            (r.delivery_note,))
        if dup:
            continue
        keep.append(r)
    dropped = len(rows) - len(keep)
    if dropped:
        sh.set("shipment_delivery_note", keep)
    sh.value_of_goods = round(sum(
        float(frappe.db.get_value("Delivery Note", r.delivery_note, "grand_total") or 0)
        for r in keep), 2)
    return dropped


# ── Handover: the pick list is the unit the sort wall hands to shipments ──
#
# Measured 2026-09-14 over 14 days: 664 pick lists left the sort wall the
# moment their last label printed; 28 of them (55 parcels) never had those
# parcels scanned onto any manifest, and the carrier never moved a single one —
# boxes standing somewhere in the building while the system called them ready.
# Every manifest in that window was built 100% by door scans, so the manifest
# IS the physical handover record. What was missing is the link back to the
# list: a list is handed over only when every one of its printed parcels is on
# a Shipment, and a parcel still printed after the manifest closes is a
# shortfall the moment the door shuts, not 24 hours later.

_HANDED_STATUSES = ("Shipped", "Delivered", "Not Delivered", "Returned")
# The carrier's own word that it has (or had) the parcel. A parcel can leave
# with no manifest at all — #263123 on 2026-10-07: its Delivery Note had failed,
# the label was cut from the order, Cathedis picked it up at 17:10 and it was
# Out For Delivery next morning — and the sort wall kept telling the floor to
# "find the box and scan it at the door". The box was in Casablanca.
_CARRIER_HAS = ("Picked up", "In Transit", "Out For Delivery", "Delivered",
                "Delivery Exception", "Failed Attempt", "Return", "Returned")


_HANDOVER_TTL = 60


def _handover_rows(days=14, pick_lists=None):
    """Printed-but-not-handed parcels grouped by pick list.

    An order counts as HANDED when its logistics status is already past the
    door, or when any of its live Delivery Notes sits on a Shipment that is
    draft (scanned onto today's manifest) or submitted. Checking per order and
    not per DN keeps the amended/duplicate DN of one order (J-005979, #256338
    on 2026-09-14) from reading as a parcel that never left.

    Shape, and why: the first version put the delivery-note check in two
    correlated subqueries on every (list, order) row of the window — ~4,700
    rows, each probing Delivery Note Item → Shipment Delivery Note. It ran in
    0.3s alone and took the server down under load (2026-09-15: sixteen
    sorting stations opened at once, sixteen copies of it at 80+ minutes and
    630% CPU, read locks on tabDelivery Note, every web request behind them).
    Now: one flat read of the window; only the orders at 'Label Printed' —
    the only ones whose answer depends on a Shipment — go to ONE grouped
    delivery-note query, in chunks; and the whole window result is cached so
    concurrent stations share a single computation.

    Returns {pick_list: {"orders": n, "handed": n, "waiting": [row…],
                          "sortedAt": ts}} for lists with at least one
    waiting parcel. `sortedAt` is the list's last sort/pack scan (or its
    submit time), which is what a manifest close is compared against."""
    days = min(max(int(days or 14), 1), 30)
    if pick_lists:
        return _handover_compute(days, pick_lists)
    cache = frappe.cache()
    key = f"lp_handover:{days}"

    def _hit():
        raw = cache.get_value(key)
        if raw:
            try:
                return json.loads(raw)
            except Exception:
                return None
        return None

    hit = _hit()
    if hit is not None:
        return hit
    # One computation per window: the other stations wait on the lock, then
    # read what the first one stored. A station that cannot get the lock in
    # time shows an empty handover zone for one refresh rather than adding a
    # seventeenth copy of the query.
    got = frappe.db.sql("SELECT GET_LOCK(%s, 25)", (f"lp_handover_{days}",))[0][0]
    if not got:
        return _hit() or {}
    try:
        hit = _hit()
        if hit is not None:
            return hit
        out = _handover_compute(days, None)
        cache.set_value(key, json.dumps(out), expires_in_sec=_HANDOVER_TTL)
        return out
    finally:
        try:
            frappe.db.sql("SELECT RELEASE_LOCK(%s)", (f"lp_handover_{days}",))
        except Exception:
            pass


def _handover_compute(days, pick_lists):
    cond = "pl.creation >= DATE_SUB(NOW(), INTERVAL %(days)s DAY)"
    params = {"days": days}
    if pick_lists:
        cond = "pl.name IN %(names)s"
        params["names"] = tuple(pick_lists)
    rows = frappe.db.sql(f"""
        SELECT pl.name AS pick_list, pli.sales_order AS so,
               so.custom_logistics_status AS lstatus, so.customer_name AS customer,
               so.custom_awb AS awb, so.custom_label_url AS label_url,
               so.grand_total AS total, so.custom_track_shipment_status AS track
        FROM `tabPick List` pl
        JOIN `tabPick List Item` pli ON pli.parent = pl.name
        JOIN `tabSales Order` so ON so.name = pli.sales_order
        WHERE pl.docstatus = 1 AND {cond}
          AND COALESCE(so.custom_sales_status, '') <> 'Cancelled'
        GROUP BY pl.name, pli.sales_order""", params, as_dict=True)

    # The delivery-note side, only for the orders whose verdict needs it.
    printed = sorted({r.so for r in rows if (r.lstatus or "") == "Label Printed"})
    dn_info = {}
    for i in range(0, len(printed), 400):
        chunk = tuple(printed[i:i + 400])
        for r in frappe.db.sql(
                """SELECT dni.against_sales_order AS so,
                          COUNT(DISTINCT dn.name) AS live_dns,
                          MAX(sh.docstatus) AS on_ship
                   FROM `tabDelivery Note Item` dni
                   JOIN `tabDelivery Note` dn ON dn.name = dni.parent AND dn.docstatus = 1
                   LEFT JOIN `tabShipment Delivery Note` sdn ON sdn.delivery_note = dn.name
                   LEFT JOIN `tabShipment` sh ON sh.name = sdn.parent AND sh.docstatus < 2
                   WHERE dni.against_sales_order IN %s
                   GROUP BY dni.against_sales_order""", (chunk,), as_dict=True):
            dn_info[r.so] = r

    out = {}
    for r in rows:
        o = out.setdefault(r.pick_list, {"orders": 0, "handed": 0, "waiting": [],
                                         "pending": 0})
        o["orders"] += 1
        st = r.lstatus or ""
        if st in _HANDED_STATUSES or (r.track or "") in _CARRIER_HAS:
            o["handed"] += 1
            continue
        if st != "Label Printed":
            o["pending"] += 1      # still on the sort side, not this stage's problem
            continue
        d = dn_info.get(r.so)
        if d and d.on_ship is not None:
            o["handed"] += 1
            continue
        live = int((d.live_dns if d else 0) or 0)
        o["waiting"].append({
            "order": r.so, "customer": r.customer or "", "awb": r.awb or "",
            "labelUrl": r.label_url or "", "total": float(r.total or 0),
            "noDn": not live, "dup": live > 1,
        })
    out = {k: v for k, v in out.items() if v["waiting"]}
    if out:
        # Scan events may carry the list id as the sorter typed it ('pl-56058'):
        # the SQL match is case-insensitive, the dict key is not.
        keys = {k.upper(): k for k in out}
        for r in frappe.db.sql(
                """SELECT UPPER(pick_list) AS pick_list, MAX(creation) AS t FROM `tabLP Scan Event`
                   WHERE pick_list IN %s AND station IN ('sort', 'pack', 'label')
                   GROUP BY UPPER(pick_list)""", (tuple(out),), as_dict=True):
            k = keys.get((r.pick_list or "").upper())
            if k:
                out[k]["sortedAt"] = str(r.t)[:19]
        for r in frappe.db.sql(
                """SELECT name, modified FROM `tabPick List` WHERE name IN %s""",
                (tuple(out),), as_dict=True):
            out[r.name].setdefault("sortedAt", str(r.modified)[:19])
    return out


def _bust_handover():
    try:
        frappe.cache().delete_keys("lp_handover")
    except Exception:
        pass


def _last_close():
    """When the door last shut: the newest submitted Cathedis manifest."""
    t = frappe.db.sql(
        """SELECT MAX(modified) FROM `tabShipment`
           WHERE docstatus = 1 AND delivery_customer = 'CATHEDIS'""")
    return str(t[0][0])[:19] if t and t[0][0] else ""


def _shape_gaps(rows, last_close):
    """[{pickList, orders, handed, waiting:[…], n, short, ageMin}] — `short`
    means a manifest closed AFTER this list had finished sorting for at least
    the Pulse manifest allowance (default 90 min) and these parcels were not
    on it: the door shut without them. The allowance matters: measured
    2026-09-14, 43 of 46 waiting lists had been sorted within the hour before
    a mid-afternoon close and were simply on their way to the door for the
    next one; without it every close would cry wolf."""
    from frappe.utils import now_datetime, get_datetime, time_diff_in_seconds, add_to_date
    now = now_datetime()
    try:
        from logistics_portal.api.pulse import settings as _pulse
        grace = int(_pulse().get("manifestMin") or 90)
    except Exception:
        grace = 90
    out = []
    for name, g in rows.items():
        sorted_at = g.get("sortedAt") or ""
        short = False
        if last_close and sorted_at:
            due = str(add_to_date(get_datetime(sorted_at), minutes=grace))[:19]
            short = last_close > due
        age = 0
        if sorted_at:
            age = int(max(0, time_diff_in_seconds(now, get_datetime(sorted_at))) // 60)
        out.append({"pickList": name, "orders": g["orders"], "handed": g["handed"],
                    "pending": g["pending"], "waiting": g["waiting"],
                    "n": len(g["waiting"]), "short": short, "ageMin": age,
                    "sortedAt": sorted_at})
    out.sort(key=lambda x: (not x["short"], -x["ageMin"]))
    return out


@frappe.whitelist()
def handover_gaps(days=14):
    """Pick lists whose printed parcels are not all on a Shipment yet, for the
    sort wall's handover zone and the manifest page. Packer/dispatcher/manager."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("picker", "packer", "dispatcher", "manager"):
        frappe.throw("Not authorized.", frappe.PermissionError)
    last = _last_close()
    gaps = _shape_gaps(_handover_rows(days), last)
    return {"lists": gaps, "parcels": sum(g["n"] for g in gaps),
            "short": sum(1 for g in gaps if g["short"]), "lastClose": last}


def on_manifest_submit(doc, method=None):
    """Shipment on_submit (hooks): record the shortfall for a Cathedis
    manifest submitted from anywhere. Never blocks the submit; the comment
    marker and the alert dedupe make a second call from close_manifest a
    no-op."""
    if (doc.get("delivery_customer") or "") != "CATHEDIS":
        return
    try:
        _snapshot_departed(doc)
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000], "shipping.snapshot_departed")
    try:
        _record_shortfall(doc.name)
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000], "shipping.on_manifest_submit")


# ── A manifest submit must not rewind parcels that already arrived ──────────
#
# codx_erp's Shipment on_submit enqueues update_shipment_documents, which sets
# custom_logistics_status = 'Shipped' on EVERY delivery note and order on the
# manifest, whatever they say now. A manifest submitted the same evening finds
# them all still in the building, so that is right. One submitted days late —
# the Desk habit of closing yesterday's at noon — finds most of them Delivered
# or Returned already and rewinds them: 276 orders since mid-August read
# Shipped while the carrier says Delivered, and the hourly carrier sync never
# repairs it (the carrier and our tracking field agree; only the logistics
# field is wrong). SH-000289 alone would have rewound 228.
#
# So the submit photographs every parcel past Shipped, and the restore puts
# those back once the background update has run. The photograph is kept for
# two days and the restore is idempotent: it only touches a document that the
# rewind left at 'Shipped'.
_DEPARTED = ("Delivered", "Returned")
_SNAP_PREFIX = "lp_departed:"


def _snapshot_departed(sh):
    dns = [r.delivery_note for r in (sh.get("shipment_delivery_note") or []) if r.delivery_note]
    if not dns:
        return
    dn_st = {r[0]: r[1] for r in frappe.db.sql(
        """SELECT name, custom_logistics_status FROM `tabDelivery Note`
           WHERE name IN %s AND custom_logistics_status IN %s""", (tuple(dns), _DEPARTED))}
    so_st = {r[0]: r[1] for r in frappe.db.sql(
        """SELECT DISTINCT so.name, so.custom_logistics_status
           FROM `tabDelivery Note Item` di JOIN `tabSales Order` so ON so.name = di.against_sales_order
           WHERE di.parent IN %s AND so.custom_logistics_status IN %s""", (tuple(dns), _DEPARTED))}
    if dn_st or so_st:
        kv.set_default(_SNAP_PREFIX + sh.name, json.dumps(
            {"at": str(now_datetime())[:19], "dn": dn_st, "so": so_st}))
    frappe.enqueue("logistics_portal.api.shipping.restore_departed", queue="long",
                   enqueue_after_commit=True, job_name=f"lp_restore_departed_{sh.name}")


def restore_departed():
    """Put back the statuses a manifest submit rewound. Runs right after a
    submit and with every hourly carrier sync (the background rewind may land
    after the first try). Two passes:

      * every photographed parcel still at 'Shipped' goes back to what it was;
      * any order or note left at 'Shipped' while its carrier status is
        Delivered goes to Delivered — the rewinds from before the photograph
        existed. Returned is never inferred: it is set by the return flow and
        a carrier status cannot say it.
    Returns how many documents were put back."""
    fixed = 0
    rows = frappe.db.sql(
        "SELECT defkey, defvalue FROM `tabDefaultValue` WHERE parent = '__default' AND defkey LIKE %s",
        (_SNAP_PREFIX + "%",))
    for key, val in rows:
        try:
            snap = json.loads(val or "{}")
        except Exception:
            snap = {}
        for dt, field in (("Delivery Note", "dn"), ("Sales Order", "so")):
            for name, st in (snap.get(field) or {}).items():
                if st not in _DEPARTED:
                    continue
                frappe.db.sql(
                    f"""UPDATE `tab{dt}` SET custom_logistics_status = %s
                        WHERE name = %s AND docstatus = 1 AND custom_logistics_status = 'Shipped'""",
                    (st, name))
                fixed += _affected()
        if (snap.get("at") or "") < str(add_days(now_datetime(), -2))[:19]:
            frappe.db.sql("DELETE FROM `tabDefaultValue` WHERE parent = '__default' AND defkey = %s",
                          (key,))
    for dt in ("Sales Order", "Delivery Note"):
        frappe.db.sql(
            f"""UPDATE `tab{dt}` SET custom_logistics_status = 'Delivered'
                WHERE docstatus = 1 AND custom_logistics_status = 'Shipped'
                  AND custom_track_shipment_status = 'Delivered'
                  AND creation >= %s""", (add_days(nowdate(), -90),))
        fixed += _affected()
    frappe.db.commit()
    return fixed


def _affected():
    try:
        return int(frappe.db._cursor.rowcount or 0)
    except Exception:
        return 0


def _record_shortfall(shipment):
    """Right after a manifest submits: every list that finished sorting before
    the door shut and still has printed parcels off every Shipment is short.
    One comment per list (skipped if this shipment already left one), one
    alert to dispatch and the manager, and the rows back for the page."""
    gaps = [g for g in _shape_gaps(_handover_rows(14), _last_close()) if g["short"]]
    if not gaps:
        return []
    from logistics_portal.api.shipments import _emit
    for g in gaps:
        try:
            marker = f"Manifest {shipment} closed"
            if frappe.db.exists("Comment", {
                    "reference_doctype": "Pick List", "reference_name": g["pickList"],
                    "comment_type": "Comment", "content": ["like", f"{marker}%"]}):
                continue
            orders = ", ".join(w["order"] for w in g["waiting"][:12])
            frappe.get_doc({
                "doctype": "Comment", "comment_type": "Comment",
                "reference_doctype": "Pick List", "reference_name": g["pickList"],
                "content": f"{marker} with {g['n']} of this list's printed parcels "
                           f"not scanned onto it: {orders}",
            }).insert(ignore_permissions=True)
        except Exception:
            frappe.log_error(frappe.get_traceback()[:2000], "shipping._record_shortfall")
    names = ", ".join(f"{g['pickList']} ({g['n']})" for g in gaps[:8])
    _emit("manifest_short",
          {"n": sum(g["n"] for g in gaps), "lists": len(gaps),
           "shipment": shipment, "names": names},
          severity="danger", cooldown_h=1, audience=("dispatcher", "manager"))
    return [{"pickList": g["pickList"], "n": g["n"],
             "orders": [w["order"] for w in g["waiting"]]} for g in gaps]


@frappe.whitelist()
def close_manifest(parcels=None):
    """Close the daily manifest FROM THE PORTAL — no desk. Builds + submits the
    Cathedis Shipment from the ready-to-ship parcels; submitting flips every
    Delivery Note + Sales Order to 'Shipped' and drafts their sales invoices via
    the CustomShipment on_submit hook (no carrier API call — the AWBs already
    exist). Dispatcher/manager only.

    If a Draft Shipment already exists (built from the desk), that one is
    submitted instead. `parcels` optionally restricts to specific DN names."""
    import json
    from logistics_portal.api.auth import resolve_role

    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can close the manifest.",
                     frappe.PermissionError)

    if isinstance(parcels, str):
        parcels = json.loads(parcels)
    wanted = None
    if parcels:
        wanted = []
        for p in parcels:
            dn = p.get("dn") if isinstance(p, dict) else p
            if dn:
                wanted.append(str(dn).strip())
        wanted = [w for w in dict.fromkeys(wanted) if w] or None

    # Serialized: two dispatchers closing together must not put the same
    # parcels on two submitted Shipments.
    from logistics_portal.api.locks import named_lock

    with named_lock("manifest", timeout=30):
        # TODAY's Cathedis draft takes precedence — submit it. Only today's:
        # stale drafts and China import drafts must never be auto-submitted
        # (that's how a January manifest almost went out in July).
        draft = frappe.get_all(
            "Shipment",
            filters={"docstatus": 0, "delivery_customer": "CATHEDIS",
                     "pickup_date": nowdate()},
            order_by="modified desc", limit=1)
        if draft:
            sh = frappe.get_doc("Shipment", draft[0].name)
            dropped = _prune_manifest_rows(sh)
            if not sh.get("shipment_delivery_note"):
                frappe.throw("The open manifest has no shippable parcels left.")
            if dropped:
                sh.save(ignore_permissions=True)
            sh.submit()
            frappe.db.commit()
            _save_manifest_template(sh)
            _bust_ship_caches()
            short = _record_shortfall(sh.name)
            frappe.db.commit()
            return {"ok": True, "shipment": sh.name,
                    "parcels": len(sh.shipment_delivery_note),
                    "dropped": dropped, "short": short,
                    "value": round(float(sh.value_of_goods or 0), 2)}

        # No scanned draft. Sweeping every printed parcel onto a manifest
        # nobody scanned would make a shortfall invisible by construction —
        # a box still on the floor would be 'Shipped'. Unused in the last 14
        # days (every manifest was scan-built); now closed off unless the
        # caller names the parcels explicitly.
        if not wanted:
            frappe.throw("Nothing has been scanned onto today's manifest. "
                         "Scan the parcels at the door first.")
        rows = _ready_parcels(wanted)
        if not rows:
            frappe.throw("No printed, ready-to-ship parcels to put on a manifest.")
        value = round(sum(float(r.val or 0) for r in rows), 2)
        if value <= 0:
            frappe.throw("Manifest value is 0 — cannot submit.")

        # Fresh shell (last submitted Cathedis Shipment, or the stored
        # template) with today's parcels swapped in.
        sh = _new_manifest_shell()
        for r in rows:
            sh.append("shipment_delivery_note",
                      {"delivery_note": r.dn, "grand_total": r.val})
        sh.value_of_goods = value
        sh.insert(ignore_permissions=True)
        sh.submit()
        frappe.db.commit()
        _save_manifest_template(sh)
        _bust_ship_caches()
        short = _record_shortfall(sh.name)
        frappe.db.commit()
        return {"ok": True, "shipment": sh.name, "parcels": len(rows),
                "value": value, "short": short}


@frappe.whitelist()
def discard_manifest(name):
    """Delete a DRAFT Cathedis manifest (stale or unwanted) — its parcels return
    to the ready-to-ship pool. Dispatcher/manager only. Refuses submitted docs
    and non-Cathedis (import) shipments."""
    from logistics_portal.api.auth import resolve_role

    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can discard a manifest.",
                     frappe.PermissionError)
    sh = frappe.db.get_value("Shipment", name,
                             ["docstatus", "delivery_customer"], as_dict=True)
    if not sh:
        frappe.throw("Unknown shipment.")
    if sh.docstatus != 0:
        frappe.throw("Only draft manifests can be discarded.")
    if (sh.delivery_customer or "").upper() != "CATHEDIS":
        frappe.throw("Not a Cathedis manifest — handle import shipments from the desk.")
    frappe.delete_doc("Shipment", name, ignore_permissions=True)
    frappe.db.commit()
    _bust_ship_caches()
    return {"ok": True}


@frappe.whitelist()
def manifest_remove(dn):
    """Take a scanned parcel back OFF today's open manifest (mis-scan, parcel
    pulled aside). The SPA's ✕ used to remove it from the screen only — the
    row stayed on the draft and shipped anyway. Packer/dispatcher/manager."""
    from logistics_portal.api.auth import resolve_role

    if resolve_role(frappe.session.user) not in ("packer", "dispatcher", "manager"):
        frappe.throw("Not authorized.", frappe.PermissionError)
    from logistics_portal.api.locks import named_lock

    with named_lock("manifest"):
        draft = frappe.get_all(
            "Shipment",
            filters={"docstatus": 0, "delivery_customer": "CATHEDIS",
                     "pickup_date": nowdate()},
            order_by="modified desc", limit=1)
        if not draft:
            return {"ok": False, "reason": "no_manifest"}
        sh = frappe.get_doc("Shipment", draft[0].name)
        rows = [r for r in (sh.get("shipment_delivery_note") or [])
                if r.delivery_note != dn]
        if len(rows) == len(sh.get("shipment_delivery_note") or []):
            return {"ok": False, "reason": "not_on_manifest"}
        sh.set("shipment_delivery_note", rows)
        sh.value_of_goods = round(sum(float(r.grand_total or 0) for r in rows), 2)
        sh.save(ignore_permissions=True)
        frappe.db.commit()
        return {"ok": True, "count": len(rows),
                "manifestValue": float(sh.value_of_goods or 0)}


@frappe.whitelist(methods=["POST"])
def submit_manifest(name):
    """Submit a DRAFT Cathedis manifest from the portal — including a past
    day's, which close_manifest deliberately refuses (it only closes today's
    so a scan can never resurrect an old draft by accident). This is the
    explicit act on one named manifest, the one the Desk was used for.
    Dispatcher/manager only.

    A past day's manifest keeps its delivered and returned parcels (they left
    on it), and the submit photographs their statuses so the codx rewind to
    'Shipped' is undone (restore_departed)."""
    from logistics_portal.api.auth import resolve_role
    from logistics_portal.api.locks import named_lock

    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Only a dispatcher or manager can submit a manifest.", frappe.PermissionError)
    name = (name or "").strip()
    with named_lock("manifest", timeout=30):
        sh = frappe.get_doc("Shipment", name)
        if sh.docstatus != 0:
            frappe.throw(f"{name} is not a draft.")
        if (sh.get("delivery_customer") or "") != "CATHEDIS":
            frappe.throw(f"{name} is not a Cathedis manifest.")
        past = bool(sh.pickup_date) and str(sh.pickup_date) < nowdate()
        dropped = _prune_manifest_rows(sh, keep_departed=past)
        if not sh.get("shipment_delivery_note"):
            frappe.throw("This manifest has no shippable parcels left.")
        if dropped:
            sh.save(ignore_permissions=True)
        sh.submit()
        frappe.db.commit()
        _save_manifest_template(sh)
        _bust_ship_caches()
    return {"ok": True, "shipment": sh.name, "parcels": len(sh.shipment_delivery_note),
            "dropped": dropped, "value": round(float(sh.value_of_goods or 0), 2)}


def _bust_ship_caches():
    for k in ("lp_board_summary", "lp_pick_avail", "lp_consolidation"):
        frappe.cache().delete_value(k)
    _bust_handover()

@frappe.whitelist()
def mark_labels_printed(orders):
    """Bulk: mark selected orders' labels as printed (Prepared → Ready).
    Dispatcher/manager/packer only; orders must be in Label Generated."""
    import json
    from logistics_portal.api.auth import resolve_role

    if resolve_role(frappe.session.user) not in ("dispatcher", "manager", "packer"):
        frappe.throw("Not authorized to mark labels printed.", frappe.PermissionError)
    if isinstance(orders, str):
        orders = json.loads(orders)
    orders = [o for o in (orders or []) if o]
    if not orders or len(orders) > 100:
        frappe.throw("Select between 1 and 100 orders.")

    done = 0
    for name in orders:
        if not frappe.db.exists("Sales Order", name):
            continue
        st = frappe.db.get_value("Sales Order", name, "custom_logistics_status")
        if st in ("Label Generated", "Picked", "In transit", "Received"):
            frappe.get_doc("Sales Order", name).db_set(
                "custom_logistics_status", "Label Printed")
            from logistics_portal.api.scanlog import log_scan
            log_scan("pack", pick_list=frappe.db.get_value("Pick List Item", {"sales_order": name}, "parent"), sales_order=name)
            done += 1
    frappe.cache().delete_value("lp_board_summary")
    frappe.cache().delete_value("lp_pick_avail")
    frappe.cache().delete_value("lp_consolidation")
    return {"printed": done}


# The Exceptions page and the tracking lane decide the same parcels. This
# page used to write its own trail ("Exception triage: ..."), stamp a reship
# as Redeliver, keep the old outcome and accept a parcel that had already
# ended -- so the lane's settle, watch and history read it wrong. It now
# records a decision exactly the way rescue.act does. The order-side
# "Rescue:" comment stays the lane's own: that trail is what the ship board
# pays on, and this page belongs to other roles.
_EXC_ACTIONS = ("Redeliver", "Reship", "Return Requested", "Resolved")
_EXC_VERB = {"Redeliver": "redeliver", "Reship": "reship",
             "Return Requested": "returnreq", "Resolved": "resolve"}


def _record_exception(dn, action, note=None, now=None):
    from logistics_portal.api.rescue import _bust, _log, ended_refuses
    if not frappe.db.exists("Delivery Note", dn):
        frappe.throw("Unknown parcel.")
    meta = frappe.get_meta("Delivery Note")
    if meta.has_field("custom_rescue_outcome"):
        ended = frappe.db.get_value("Delivery Note", dn, "custom_rescue_outcome") or ""
        if ended_refuses(ended, "reship" if action == "Reship" else action):
            frappe.throw(f"This parcel already ended ({ended}). Nothing left to decide.")
    now = now or frappe.utils.now_datetime()
    vals = {"custom_exception_action": action, "custom_exception_actioned_at": now}
    if meta.has_field("custom_rescue_outcome"):
        vals.update({"custom_rescue_outcome": "", "custom_rescue_outcome_at": None})
    # A decision ends the holding, as in act(): Mine does not filter decided
    # parcels, so a held one stayed in its agent's Mine for claimHours.
    if meta.has_field("custom_rescue_by"):
        vals.update({"custom_rescue_by": "", "custom_rescue_at": None,
                     "custom_rescue_wait_until": None})
    frappe.db.set_value("Delivery Note", dn, vals, update_modified=False)
    verb = _EXC_VERB[action]
    if action == "Reship" and note:
        head = f"Rescue: reship \u2192 {note}"
    else:
        head = f"Rescue: {verb}" + (f" \u2014 {note}" if note else "")
    frappe.get_doc("Delivery Note", dn).add_comment(
        "Comment", f"{head} \u00b7 by {frappe.session.user}")
    order = frappe.db.sql("""SELECT MIN(against_sales_order) FROM `tabDelivery Note Item`
                             WHERE parent = %s""", (dn,))[0][0] or ""
    # A decided parcel is nobody's callback any more, same as in the lane.
    if order:
        frappe.db.set_value("Sales Order", order, "custom_next_call_at", None,
                            update_modified=False)
    _log(dn, order, "decision", verb + (f" \u2014 {note}" if note else ""))
    _bust()
    return order


@frappe.whitelist()
def handle_exception(dn, action, note=None):
    """Record the triage decision for a failed parcel. No carrier API exists
    for redelivery, so this is a DECISION LOG -- the same one the tracking
    lane keeps. For Reship, `note` is the new order. Dispatcher/returns/manager."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "returns", "manager"):
        frappe.throw("Not authorized to triage exceptions.", frappe.PermissionError)
    if action not in _EXC_ACTIONS:
        frappe.throw("Invalid action.")
    if not frappe.get_meta("Delivery Note").has_field("custom_exception_action"):
        frappe.throw("Exception fields not installed yet \u2014 run migrate.")
    _record_exception(dn, action, (note or "").strip())
    frappe.db.commit()
    return {"ok": True, "dn": dn, "action": action}


@frappe.whitelist()
def manifest_sheet(name=None):
    """The driver's handover sheet: every parcel on the manifest with AWB,
    customer, city and COD amount, plus signature-ready totals. Defaults to
    today's open manifest; pass a Shipment name for a closed one."""
    from logistics_portal.api.auth import resolve_role
    if not resolve_role(frappe.session.user):
        frappe.throw("Not authorized.", frappe.PermissionError)
    if name:
        if not frappe.db.exists("Shipment", name):
            frappe.throw("Unknown shipment.")
        sh = frappe.get_doc("Shipment", name)
    else:
        draft = frappe.get_all(
            "Shipment",
            filters={"docstatus": 0, "delivery_customer": "CATHEDIS",
                     "pickup_date": nowdate()},
            order_by="modified desc", limit=1)
        if not draft:
            frappe.throw("No open manifest today.")
        sh = frappe.get_doc("Shipment", draft[0].name)

    rows = frappe.db.sql(
        """SELECT sdn.delivery_note AS dn, d.grand_total AS cod,
                  so.name AS so_name, so.custom_awb AS awb,
                  COALESCE(NULLIF(so.customer_name,''), d.customer) AS customer,
                  COALESCE(NULLIF(so.custom_customer_phone,''),
                           so.custom_shipping_phone) AS phone,
                  so.custom_shipping_city AS city
           FROM `tabShipment Delivery Note` sdn
           JOIN `tabDelivery Note` d ON d.name = sdn.delivery_note
           LEFT JOIN (SELECT dni.parent AS p, MAX(dni.against_sales_order) AS so_n
                      FROM `tabDelivery Note Item` dni GROUP BY dni.parent) m
                ON m.p = d.name
           LEFT JOIN `tabSales Order` so ON so.name = m.so_n
           WHERE sdn.parent = %s ORDER BY sdn.idx""",
        (sh.name,), as_dict=True)
    out = [{
        "dn": r.dn, "order": r.so_name or "", "awb": r.awb or "",
        "customer": r.customer or "", "phone": r.phone or "",
        "city": (r.city or "").strip().title(),
        "cod": round(float(r.cod or 0), 2),
    } for r in rows]
    return {
        "shipment": sh.name,
        "date": str(sh.pickup_date or "")[:10],
        "status": "submitted" if sh.docstatus == 1 else "draft",
        "carrier": sh.delivery_customer or "CATHEDIS",
        "count": len(out),
        "codTotal": round(sum(r["cod"] for r in out), 2),
        "rows": out,
    }


@frappe.whitelist()
def cancel_parcel(dn, reason=None):
    """Cancel a labelled parcel that never left the building (customer
    cancelled after the AWB was printed). Blocked once the parcel is with the
    carrier — that's a return/exception, not a cancellation. Manager only."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) != "manager":
        frappe.throw("Only a manager can cancel a parcel.", frappe.PermissionError)
    if not frappe.db.exists("Delivery Note", dn):
        frappe.throw("Unknown parcel.")
    doc = frappe.get_doc("Delivery Note", dn)
    if doc.docstatus == 2:
        frappe.throw("Already cancelled.")
    if doc.docstatus != 1:
        frappe.throw("Not a submitted parcel.")
    track = (doc.get("custom_track_shipment_status") or "")
    if track in ("Delivered", "Received"):
        frappe.throw("This parcel was delivered — process it as a return instead.")
    on_manifest = frappe.db.sql(
        """SELECT s.name FROM `tabShipment Delivery Note` sdn
           JOIN `tabShipment` s ON s.name = sdn.parent
           WHERE sdn.delivery_note = %s AND s.docstatus = 1 LIMIT 1""", (dn,))
    if on_manifest:
        frappe.throw(f"Already handed to the carrier on {on_manifest[0][0]} — "
                     "use Exceptions / returns instead.")

    # If it sits on today's OPEN manifest, pull it off before cancelling.
    draft = frappe.get_all(
        "Shipment",
        filters={"docstatus": 0, "delivery_customer": "CATHEDIS",
                 "pickup_date": nowdate()},
        order_by="modified desc", limit=1)
    if draft:
        sh = frappe.get_doc("Shipment", draft[0].name)
        keep = [r for r in (sh.get("shipment_delivery_note") or [])
                if r.delivery_note != dn]
        if len(keep) != len(sh.get("shipment_delivery_note") or []):
            sh.set("shipment_delivery_note", keep)
            sh.value_of_goods = round(sum(float(r.grand_total or 0) for r in keep), 2)
            sh.save(ignore_permissions=True)

    reason = (reason or "").strip()
    # Cancel FIRST, comment after: add_comment bumps `modified` on the row and
    # a subsequent cancel() on the stale in-memory copy raises
    # TimestampMismatchError (same bug hit in merge_orders).
    doc.flags.ignore_permissions = True
    doc.cancel()
    doc.add_comment("Comment",
                    f"Parcel cancelled from the portal by {frappe.session.user}."
                    + (f" Reason: {reason}" if reason else ""))

    order = frappe.db.get_value(
        "Delivery Note Item", {"parent": dn}, "against_sales_order")
    if order:
        so = frappe.get_doc("Sales Order", order)
        so.add_comment("Comment",
                       f"Parcel {dn} cancelled from the portal."
                       + (f" Reason: {reason}" if reason else ""))
    frappe.db.commit()
    _bust_ship_caches()
    return {"ok": True, "dn": dn, "order": order or ""}


@frappe.whitelist()
def bulk_exceptions(action, dns=None, note=None):
    """Triage many exception parcels at once — same decision log as
    handle_exception, one action for the whole selection.
    Dispatcher/returns/manager."""
    import json
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "returns", "manager"):
        frappe.throw("Not authorized to triage exceptions.", frappe.PermissionError)
    if action not in ("Redeliver", "Return Requested", "Resolved"):
        frappe.throw("Invalid action.")
    if isinstance(dns, str):
        dns = json.loads(dns)
    dns = list(dict.fromkeys(str(d).strip() for d in (dns or []) if str(d).strip()))
    if not dns:
        frappe.throw("Select at least one parcel.")
    if len(dns) > 200:
        frappe.throw("Too many at once (max 200).")
    if not frappe.get_meta("Delivery Note").has_field("custom_exception_action"):
        frappe.throw("Exception fields not installed yet — run migrate.")

    done, failed = 0, []
    now = frappe.utils.now_datetime()
    for dn in dns:
        try:
            frappe.db.savepoint("lp_bulk_exc")
            _record_exception(dn, action, (note or "").strip(), now)
            done += 1
            if done % 50 == 0:
                frappe.db.commit()
        except Exception as e:
            # Back to before THIS parcel only. A plain rollback threw away up
            # to 49 earlier, uncommitted parcels that `done` still counted.
            frappe.db.rollback(save_point="lp_bulk_exc")
            failed.append({"name": dn, "error": str(e)[:90]})
    frappe.db.commit()
    return {"ok": True, "action": action, "done": done, "failed": failed}


# ── The cycle, in one glance ────────────────────────────────────────────────
# Audited 2026-09-10 over 4,000 shipped orders: the stages themselves are
# healthy (pick-to-label median 1.1h) — what failed was ATTENTION. Every
# stage already had a page that can fix its stuck orders, but each page sits
# behind its own menu item, and a number nobody looks at is a number that
# does not exist: 59 labeled parcels sat in dispatch for 3+ days while the
# page that would have shown them went unopened. This strip is the one
# morning glance, each chip deep-linking to the EXISTING page that fixes it.


@frappe.whitelist()
def cycle_strip():
    """The outbound journey as four chips: count + oldest age per stage.
    Manager/dispatcher. Cached briefly — it rides the Cockpit's refresh."""
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("dispatcher", "manager"):
        frappe.throw("Not authorized.", frappe.PermissionError)
    import json as _j
    cache = frappe.cache()
    hit = cache.get_value("lp_cycle_strip")
    if hit:
        try:
            return _j.loads(hit)
        except Exception:
            pass
    co = "Justyol Morocco"
    # The SITE clock, never the DB's: MariaDB's NOW() runs on UTC while rows
    # are stored on the site's Istanbul time, so an age measured against
    # NOW() reads three hours young — a freshly created list showed "-2h".
    from frappe.utils import now_datetime
    now = str(now_datetime())[:19]

    # 1 — confirmed, and no pick list exists. Same family as the Stranded
    # page this chip links to, so the click always finds its number.
    s1 = frappe.db.sql("""
        SELECT COUNT(*), MAX(TIMESTAMPDIFF(HOUR, so.creation, %(now)s))
        FROM `tabSales Order` so
        WHERE so.docstatus = 1 AND so.company = %(co)s
          AND so.custom_sales_status = 'Confirmed'
          AND COALESCE(so.custom_logistics_status,'') IN ('', 'Pending')
          AND so.creation >= DATE_SUB(%(now)s, INTERVAL 90 DAY)
          AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` pli
                          JOIN `tabPick List` p ON p.name = pli.parent
                          WHERE pli.sales_order = so.name AND p.docstatus < 2)""",
        {"co": co, "now": now})[0]

    # 2 — on a pick list, no label yet: the floor's live work-in-progress.
    s2 = frappe.db.sql("""
        SELECT COUNT(DISTINCT pli.sales_order),
               MAX(TIMESTAMPDIFF(HOUR, p.creation, %(now)s))
        FROM `tabPick List` p
        JOIN `tabPick List Item` pli ON pli.parent = p.name
        JOIN `tabSales Order` so ON so.name = pli.sales_order
        WHERE p.docstatus < 2 AND p.creation >= DATE_SUB(%(now)s, INTERVAL 30 DAY)
          AND so.company = %(co)s AND so.custom_sales_status = 'Confirmed'
          AND COALESCE(so.custom_logistics_status,'') IN
              ('', 'Pending', 'Picked', 'Label Generated')
          AND NOT EXISTS (SELECT 1 FROM `tabDelivery Note Item` dni
                          JOIN `tabDelivery Note` dn ON dn.name = dni.parent
                          WHERE dni.against_sales_order = so.name
                            AND dn.docstatus = 1)""", {"co": co, "now": now})[0]

    # 3 — labeled 24h+ ago, never manifest-scanned, and the carrier's
    # tracking says it has NOT moved: a box standing in dispatch.
    s3 = frappe.db.sql("""
        SELECT COUNT(*), MAX(TIMESTAMPDIFF(HOUR, dn.creation, %(now)s))
        FROM `tabDelivery Note` dn
        WHERE dn.docstatus = 1
          AND dn.creation >= DATE_SUB(%(now)s, INTERVAL 30 DAY)
          AND dn.creation < DATE_SUB(%(now)s, INTERVAL 24 HOUR)
          AND COALESCE(dn.custom_track_shipment_status,'') IN
              ('', 'Pending', 'Label Generated', 'Label Printed')
          AND NOT EXISTS (SELECT 1 FROM `tabShipment Delivery Note` sdn
                          WHERE sdn.delivery_note = dn.name)""", {"now": now})[0]

    # 4 — handed over on a manifest, the floor's day (context, not a worry).
    from logistics_portal.api import clock
    d0, d1 = clock.day_bounds(clock.floor_today())
    s4 = frappe.db.sql("""
        SELECT COUNT(*) FROM `tabShipment Delivery Note`
        WHERE creation >= %s AND creation < %s""", (d0, d1))[0][0]

    out = {"stages": [
        {"key": "noList", "n": int(s1[0] or 0), "oldestH": int(s1[1] or 0),
         "to": "Stranded"},
        {"key": "picking", "n": int(s2[0] or 0), "oldestH": int(s2[1] or 0),
         "to": "PickLists"},
        {"key": "noManifest", "n": int(s3[0] or 0), "oldestH": int(s3[1] or 0),
         "to": "Shipments"},
        {"key": "handedToday", "n": int(s4 or 0), "oldestH": 0,
         "to": "Manifest"},
    ]}
    cache.set_value("lp_cycle_strip", _j.dumps(out), expires_in_sec=120)
    return out


@frappe.whitelist()
def label_orphans():
    """Labeled parcels that never met a manifest scanner, split by what that
    silence means:

      stuck  — carrier tracking never moved: a physical box standing in the
               dispatch area. Go pick it up.
      leaked — the carrier IS moving it (or delivered it): the box left the
               building without a manifest scan. Nothing to fetch — but the
               manifest is the only proof of handover this company holds in
               a dispute, and each of these left without one. Audited
               2026-09-10: 139 of 466 orphans in one 14-day window had
               already moved with the carrier — the door discipline, not the
               parcel, is what this column is about.
    """
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) not in ("packer", "dispatcher", "manager"):
        frappe.throw("Not authorized.", frappe.PermissionError)
    from frappe.utils import now_datetime
    now = str(now_datetime())[:19]
    # The check has to be per ORDER, not per delivery note. An order routinely
    # carries more than one live note — an amend, a duplicate, a partial — and
    # only one of them is the one that went on the manifest. Asking "is THIS
    # note on a manifest" therefore calls the order's other notes orphans.
    #
    # Measured 2026-09-26, which is why this changed: of 1,630 notes this
    # function called "left without a scan", 1,551 belonged to orders that were
    # on a manifest all along. 79 were real. The panel had been reporting a
    # number twenty times the truth, which is the same trap _handover_rows was
    # rewritten for ("keeps the amended/duplicate DN of one order from reading
    # as a parcel that never left") and this function never got.
    rows = frappe.db.sql("""
        SELECT dn.name dn, dn.custom_awb awb, dn.customer_name customer,
               dn.custom_track_shipment_status trk,
               TIMESTAMPDIFF(HOUR, dn.creation, %(now)s) age_h,
               (SELECT dni.against_sales_order FROM `tabDelivery Note Item` dni
                WHERE dni.parent = dn.name AND dni.against_sales_order IS NOT NULL
                LIMIT 1) so
        FROM `tabDelivery Note` dn
        WHERE dn.docstatus = 1
          AND dn.creation >= DATE_SUB(%(now)s, INTERVAL 30 DAY)
          AND NOT EXISTS (SELECT 1 FROM `tabShipment Delivery Note` sdn
                          WHERE sdn.delivery_note = dn.name)
        ORDER BY dn.creation""", {"now": now}, as_dict=True)
    orders = tuple({r.so for r in rows if r.so}) or None
    handed = set()
    if orders:
        handed = {x[0] for x in frappe.db.sql("""
            SELECT DISTINCT dni.against_sales_order
            FROM `tabDelivery Note Item` dni
            JOIN `tabDelivery Note` d ON d.name = dni.parent AND d.docstatus < 2
            JOIN `tabShipment Delivery Note` sdn ON sdn.delivery_note = d.name
            JOIN `tabShipment` s ON s.name = sdn.parent AND s.docstatus < 2
            WHERE dni.against_sales_order IN %s""", (orders,))}
    seen_orders = set()
    stuck, leaked = [], []
    for r in rows:
        # This order already went out on another note — this one is a ghost.
        if r.so and r.so in handed:
            continue
        # One row per order, not per note: the duplicate notes of one parcel
        # are one problem to go and solve, not three.
        if r.so:
            if r.so in seen_orders:
                continue
            seen_orders.add(r.so)
        row = {"dn": r.dn, "order": r.so or "", "awb": r.awb or "",
               "customer": r.customer or "", "track": r.trk or "",
               "ageH": int(r.age_h or 0)}
        if (r.trk or "") in ("", "Pending", "Label Generated", "Label Printed"):
            # under 24h it is simply today's flow, not an orphan yet
            if row["ageH"] >= 24:
                stuck.append(row)
        else:
            leaked.append(row)
    return {"stuck": stuck[:200], "leaked": leaked[:200],
            "stuckN": len(stuck), "leakedN": len(leaked)}


# ---------------------------------------------------------------------------
# Parcels that left the building without ever being scanned onto a manifest.
#
# Not the same question as the sort wall's handover gap, which is about parcels
# still HERE that a closing manifest left behind. This one is the opposite and
# worse: the parcel is gone. The carrier itself is the witness — it reports
# movement on a parcel that sits on no manifest — so the proof arrives only
# after the van has left, which is why nothing has ever caught it.
#
# Measured 2026-09-26 over 30 days: the carrier touched 9,285 orders and 8,958
# of them were on a manifest, so the exceptions are an anomaly, not background.
#
# Three things this got wrong on the first pass, all caught in audit:
#
# 1. DRAFT manifests count as handed. Requiring a SUBMITTED Shipment flagged
#    #262303 — scanned onto SH-000282 that same morning, the manifest simply
#    not closed yet. A parcel scanned at the door is not a parcel that slipped
#    past it, and that row was the headline example.
# 2. The correlated-EXISTS shape is the one the handover code was rewritten
#    away from after it took the server down under load (2026-09-15). It cost
#    2.55s for the count alone; one grouped pass and a join costs 0.54s and
#    answers all three buckets at once.
# 3. An order with NO delivery note cannot be on a Shipment at all, so the
#    join hid it instead of flagging it. Seven real-money orders are sitting
#    at Shipped with no note, no AWB and no carrier event — nothing behind
#    them whatsoever. They are the worst of the three and were invisible.
#
# Exchanges are excluded by default: 15 of the raw hits are `-ex` orders at
# zero value on a different path, and a radar that is a third noise is one the
# floor stops opening.
# ---------------------------------------------------------------------------
_CARRIER_MOVED = ("In Transit", "Out for Delivery", "Out For Delivery", "Delivered",
                  "Received", "Failed", "Failed Attempt", "Returned", "Return",
                  "Delivery Exception")
_SETTLED = ("Delivered", "Returned")
# Delivery notes are posted around the order, not inside its creation window —
# a 30-day order can carry a note posted later. The note window is wider on
# purpose, or late notes read as orders that never had one.
_DN_WINDOW_DAYS = 45

# One grouped pass over the note window: per order, whether ANY of its live
# notes sits on ANY live manifest. Orders absent from this table have no note.
_OFFBOOK_DN_JOIN = """LEFT JOIN (
        SELECT dni.against_sales_order so_name,
               MAX(CASE WHEN s.name IS NOT NULL THEN 1 ELSE 0 END) on_man
        FROM `tabDelivery Note Item` dni
        JOIN `tabDelivery Note` d ON d.name = dni.parent AND d.docstatus < 2
        LEFT JOIN `tabShipment Delivery Note` sdn ON sdn.delivery_note = d.name
        LEFT JOIN `tabShipment` s ON s.name = sdn.parent AND s.docstatus < 2
        WHERE d.posting_date >= DATE_SUB(CURDATE(), INTERVAL %(win)s DAY)
        GROUP BY dni.against_sales_order) dn ON dn.so_name = so.name"""


def _offbook_where(include_exchanges=False):
    w = """so.docstatus = 1 AND so.company = 'Justyol Morocco'
        AND so.creation >= DATE_SUB(NOW(), INTERVAL %(days)s DAY)
        AND (so.custom_track_shipment_status IN %(mv)s
             OR so.custom_logistics_status IN ('Shipped', 'Delivered', 'Returned'))
        AND COALESCE(dn.on_man, 0) = 0"""
    if not include_exchanges:
        w += " AND so.name NOT LIKE '%%-ex%%' AND COALESCE(so.grand_total, 0) > 0"
    return w


@frappe.whitelist()
def offbook_parcels(days=30, limit=80, include_exchanges=0):
    """Orders the carrier has moved that are on no manifest.

    Three tiers, because they are three different jobs. `live` are still in
    flight and are the only ones anybody can do something physical about, so
    they lead. `noDoc` have no delivery note at all — nothing was ever raised
    for them, so they could never have reached a manifest. `settled` have been
    delivered or returned already: goods and money gone, the fix is paperwork
    on another day."""
    from logistics_portal.api.auth import resolve_role
    if not resolve_role(frappe.session.user):
        frappe.throw("Not authorized.", frappe.PermissionError)
    days = min(max(int(days or 30), 1), 180)
    limit = min(max(int(limit or 80), 1), 300)
    vals = {"days": days, "mv": _CARRIER_MOVED, "win": _DN_WINDOW_DAYS, "limit": limit}
    where = _offbook_where(bool(int(include_exchanges or 0)))
    rows = frappe.db.sql(
        f"""SELECT so.name, so.custom_awb awb, so.custom_logistics_status ls,
                   so.custom_track_shipment_status trk, so.grand_total mad,
                   so.customer_name customer,
                   COALESCE(NULLIF(so.custom_customer_phone,''), so.custom_shipping_phone) phone,
                   COALESCE(so.custom_shipping_city,'') city,
                   TIMESTAMPDIFF(HOUR, so.modified, NOW()) age_h,
                   dn.so_name IS NULL AS no_doc
            FROM `tabSales Order` so {_OFFBOOK_DN_JOIN}
            WHERE {where}
            ORDER BY so.modified DESC LIMIT %(limit)s""", vals, as_dict=True)

    live, settled, nodoc = [], [], []
    for r in rows:
        row = {
            "order": r.name, "awb": r.awb or "", "noAwb": not (r.awb or "").strip(),
            "status": r.ls or "", "track": r.trk or "",
            "mad": round(float(r.mad or 0), 2),
            "customer": r.customer or "", "phone": r.phone or "",
            "city": (r.city or "").strip().title(),
            "ageH": int(r.age_h or 0),
        }
        if int(r.no_doc or 0):
            nodoc.append(row)
        elif (r.ls or "") in _SETTLED:
            settled.append(row)
        else:
            live.append(row)
    tot = lambda xs: round(sum(x["mad"] for x in xs), 2)  # noqa: E731
    return {
        "live": live, "settled": settled, "noDoc": nodoc,
        "liveMad": tot(live), "settledMad": tot(settled), "noDocMad": tot(nodoc),
        "days": days, "capped": len(rows) >= limit,
        "serverNow": str(frappe.utils.now_datetime())[:19],
    }


# ── Labelled, never left ──────────────────────────────────────────────────
#
# A parcel with a label and a Delivery Note is, to every other screen, gone:
# the stock is deducted, the sort wall shows it printed, and once a manifest
# is submitted it reads "Shipped". Only the carrier's own scan says it really
# left. #264900 was labelled 2026-10-15 and sat in the building until 10-22
# with nothing but "Newly created parcel" from Cathedis; on 2026-10-23, 49
# parcels marked Shipped (41 on submitted manifests, 14 on SH-000285 alone)
# had no carrier event at all, 9 to 50 days on, and 59 cancelled orders still
# held a label and a Delivery Note that took their stock off the books.
#
# A carrier EVENT is any Cathedis comment except the creation echo, or a
# tracking status past Pending. Three buckets, three jobs:
#   unmanifested  live, labelled 24h+, on no submitted manifest — find it, ship it
#   noPickup      on a submitted manifest 24h+, carrier never scanned it —
#                 find it in the building, or chase the carrier
#   cancelled     cancelled with a label + Delivery Note — return note + AWB cancel
_NL_GRACE_H = 24


@frappe.whitelist()
def never_left(days=60):
    from logistics_portal.api.auth import resolve_role
    if not resolve_role(frappe.session.user):
        frappe.throw("Not authorized.", frappe.PermissionError)
    days = min(max(int(days or 60), 7), 120)
    now = str(frappe.utils.now_datetime())[:19]
    rows = frappe.db.sql(
        """SELECT so.name, so.custom_awb awb, so.custom_logistics_status ls,
                  COALESCE(so.custom_track_shipment_status,'') trk,
                  so.custom_sales_status sales, so.status so_status,
                  so.customer_name customer,
                  COALESCE(NULLIF(so.custom_customer_phone,''), so.custom_shipping_phone) phone,
                  COALESCE(NULLIF(a.city,''), so.custom_shipping_city, '') city,
                  dn.name dn, dn.grand_total mad, dn.creation dn_at,
                  TIMESTAMPDIFF(HOUR, dn.creation, %(now)s) age_h,
                  (SELECT sh.name FROM `tabShipment Delivery Note` sdn
                   JOIN `tabShipment` sh ON sh.name = sdn.parent
                   WHERE sdn.delivery_note = dn.name AND sh.docstatus = 1 LIMIT 1) manifest,
                  (SELECT TIMESTAMPDIFF(HOUR, sh.modified, %(now)s) FROM `tabShipment Delivery Note` sdn
                   JOIN `tabShipment` sh ON sh.name = sdn.parent
                   WHERE sdn.delivery_note = dn.name AND sh.docstatus = 1 LIMIT 1) manifest_h,
                  (SELECT sh.name FROM `tabShipment Delivery Note` sdn
                   JOIN `tabShipment` sh ON sh.name = sdn.parent
                   WHERE sdn.delivery_note = dn.name AND sh.docstatus = 0 LIMIT 1) draft,
                  (SELECT GROUP_CONCAT(DISTINCT pli.parent) FROM `tabPick List Item` pli
                   JOIN `tabPick List` p ON p.name = pli.parent AND p.docstatus = 1
                   WHERE pli.sales_order = so.name) pick_list
           FROM `tabDelivery Note` dn
           JOIN `tabSales Order` so ON so.name = (
               SELECT dni.against_sales_order FROM `tabDelivery Note Item` dni
               WHERE dni.parent = dn.name AND dni.against_sales_order IS NOT NULL LIMIT 1)
           LEFT JOIN `tabAddress` a ON a.name = dn.shipping_address_name
           WHERE dn.docstatus = 1 AND dn.is_return = 0
             AND dn.posting_date >= DATE_SUB(%(today)s, INTERVAL %(days)s DAY)
             AND dn.creation <= DATE_SUB(%(now)s, INTERVAL %(grace)s HOUR)
             AND COALESCE(so.custom_awb, '') <> ''
             AND COALESCE(so.custom_track_shipment_status, '') IN ('', 'Pending')
             AND COALESCE(so.custom_logistics_status, '') NOT IN ('Delivered', 'Returned', 'Not Delivered')
             AND NOT EXISTS (SELECT 1 FROM `tabDelivery Note` r
                             WHERE r.docstatus = 1 AND r.is_return = 1 AND r.return_against = dn.name)
             AND NOT EXISTS (SELECT 1 FROM `tabComment` c
                             WHERE c.reference_doctype = 'Sales Order' AND c.reference_name = so.name
                               AND c.owner IN ('cathedis@justyol.com', 'sendit@justyol.com')
                               AND c.content NOT LIKE 'Newly created%%')
           ORDER BY dn.creation""",
        {"now": now, "today": now[:10], "days": days, "grace": _NL_GRACE_H}, as_dict=True)

    out = {"unmanifested": [], "noPickup": [], "cancelled": []}
    seen = set()
    for r in rows:
        if r.name in seen:
            continue
        seen.add(r.name)
        cancelled = (r.sales or "") == "Cancelled" or (r.so_status or "") in ("Closed", "Cancelled")
        if not cancelled and r.manifest and int(r.manifest_h or 0) < _NL_GRACE_H:
            continue            # handed over today: the carrier scan can still come
        row = {
            "order": r.name, "awb": r.awb or "", "dn": r.dn, "status": r.ls or "",
            "track": r.trk or "Pending", "mad": round(float(r.mad or 0), 2),
            "customer": r.customer or "", "phone": r.phone or "",
            "city": (r.city or "").strip().title(), "ageH": int(r.age_h or 0),
            "ageD": int(r.age_h or 0) // 24, "manifest": r.manifest or r.draft or "",
            "draft": bool(r.draft and not r.manifest), "pickList": r.pick_list or "",
        }
        if cancelled:
            out["cancelled"].append(row)
        elif r.manifest:
            out["noPickup"].append(row)
        else:
            out["unmanifested"].append(row)
    for k in out:
        out[k].sort(key=lambda x: -x["ageH"])
    # Where the no-pickup parcels cluster: a manifest with many of them is a
    # pickup that did not happen, not fifteen separate losses.
    by_manifest = {}
    for r in out["noPickup"]:
        m = by_manifest.setdefault(r["manifest"], {"manifest": r["manifest"], "n": 0, "mad": 0.0})
        m["n"] += 1
        m["mad"] = round(m["mad"] + r["mad"], 2)
    tot = lambda xs: round(sum(x["mad"] for x in xs), 2)  # noqa: E731
    return {**out,
            "totals": {k: {"n": len(v), "mad": tot(v)} for k, v in out.items()},
            "manifests": sorted(by_manifest.values(), key=lambda m: -m["n"]),
            "days": days, "graceH": _NL_GRACE_H, "serverNow": now}


# A standing problem must not page for ever. Only rows the floor has touched
# recently can still be settled with a driver; the older ones live on the
# banner, where they are read on purpose rather than pushed.
_OFFBOOK_FRESH_H = 72


def offbook_live_count(days=30):
    """(n, MAD, biggest order) for the alert — FRESH live rows only."""
    vals = {"days": days, "mv": _CARRIER_MOVED, "win": _DN_WINDOW_DAYS,
            "st": _SETTLED, "fresh": _OFFBOOK_FRESH_H}
    where = _offbook_where(False) + """
        AND dn.so_name IS NOT NULL
        AND COALESCE(so.custom_logistics_status,'') NOT IN %(st)s
        AND so.modified >= DATE_SUB(NOW(), INTERVAL %(fresh)s HOUR)"""
    r = frappe.db.sql(
        f"""SELECT COUNT(*) n, ROUND(COALESCE(SUM(so.grand_total), 0)) mad,
                   SUBSTRING_INDEX(GROUP_CONCAT(so.name ORDER BY so.grand_total DESC), ',', 1) top
            FROM `tabSales Order` so {_OFFBOOK_DN_JOIN}
            WHERE {where}""", vals, as_dict=True)[0]
    return int(r.n or 0), int(r.mad or 0), (r.top or "")
