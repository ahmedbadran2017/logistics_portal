"""Audit & alerts — deterministic rule engine + periodic LLM insight digest.

- run_rule_engine (every 10 min): scans recent docs against thresholds, writes
  Notification Log entries and pushes realtime toasts. Severity-tiered, targeted
  (workers get their own nudges; managers get systemic alerts).
- generate_daily_digest (daily): narrative observations for the manager.
"""

import frappe
from frappe.utils import nowdate
from logistics_portal.api import kv


def run_rule_engine():
    """Scheduled deterministic scan. Safe/no-op-friendly."""
    try:
        alerts = _detect()
        for a in alerts:
            _emit(a)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.run_rule_engine")


def _detect():
    """Alerts = the problem radar's CRITICAL findings (one scan, one truth —
    the Audit page and the notifications can never disagree)."""
    frappe.cache().delete_value("lp_problem_radar")  # scheduled tick = fresh scan
    radar = problem_radar()
    alerts = []
    for f in radar.get("findings", []):
        if f.get("sev") != "critical":
            continue
        alerts.append({
            "severity": "critical",
            "title": f"{f['count']} · {f['title']}",
            "detail": f.get("detail", ""),
            "audience": "manager",
        })
    return alerts


def _emit(alert):
    """Write to Notification Log (audit trail) + push a realtime toast.
    Dedup: skip if an identical unread alert already exists (the engine runs
    every 10 minutes — without this it spammed a fresh row each tick). The
    scheduler runs as Administrator, so the log rows target the real portal
    managers, not the session user."""
    from logistics_portal.api.auth import SEED_ROLES

    try:
        # Titles carry the live count ("2020 · Open SLA breaches"), which
        # changes every tick, so an exact-subject check never matched and a
        # standing breach wrote a new row every ten minutes (four in one
        # night, observed 2026-09-13). Dedup on the title without its
        # number, and once read, wait four hours before saying it again.
        import re as _re
        stable = _re.sub(r"^\d+\s*·\s*", "", alert["title"] or "").strip()
        if stable and frappe.db.sql(
                """SELECT 1 FROM `tabNotification Log`
                   WHERE type = 'Alert' AND subject LIKE %s
                     AND (`read` = 0 OR creation >= DATE_SUB(NOW(), INTERVAL 4 HOUR)) LIMIT 1""",
                ("%" + stable,)):
            return
        managers = [u for u, r in SEED_ROLES.items() if r == "manager"] or [frappe.session.user]
        for user in managers:
            frappe.get_doc(
                {
                    "doctype": "Notification Log",
                    "subject": alert["title"],
                    "email_content": alert.get("detail", ""),
                    "type": "Alert",
                    "document_type": "Delivery Note",
                    "for_user": user,
                }
            ).insert(ignore_permissions=True)
    except Exception:
        pass
    frappe.publish_realtime("logistics_alert", alert)


# ---------------------------------------------------------------------------
# Layer B — LLM daily digest. Reads the Anthropic key from site_config
# (`anthropic_api_key`, the same key the JoyAgent uses). The key never leaves
# the server and is never returned by any endpoint.
# ---------------------------------------------------------------------------
DIGEST_KEY = "lp_daily_digest"

DIGEST_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "detail": {"type": "string"},
                    "sev": {"type": "string", "enum": ["act", "watch", "good"]},
                },
                "required": ["title", "detail", "sev"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "items"],
    "additionalProperties": False,
}


def _llm_status():
    """(ok, reason) — is the LLM layer usable on this server?"""
    if not frappe.conf.get("anthropic_api_key"):
        return False, "no_key"
    try:
        import anthropic  # noqa: F401
    except ImportError:
        # bench pip install anthropic && bench restart
        return False, "sdk_missing"
    return True, None


def _digest_payload():
    """Compact JSON snapshot the model reasons over — scalars + the radar,
    a few KB at most. Every source is optional so one broken board can't
    kill the digest."""
    payload = {"date": nowdate(), "warehouse": "Justyol Morocco", "carrier": "Cathedis"}
    try:
        radar = problem_radar()
        payload["openProblems"] = [
            {k: f.get(k) for k in ("key", "sev", "count", "value", "title") if f.get(k) is not None}
            for f in radar.get("findings", [])
        ]
    except Exception:
        payload["openProblems"] = []
    try:
        from logistics_portal.api.performance import cockpit
        c = cockpit(nowdate()) or {}
        payload["today"] = {k: v for k, v in c.items() if isinstance(v, (int, float, str))}
    except Exception:
        pass
    try:
        from logistics_portal.api.sla import board
        b = board(days=14) or {}
        payload["sla14d"] = {k: v for k, v in b.items() if isinstance(v, (int, float))}
    except Exception:
        pass
    return payload


def _run_digest():
    """Call Claude over the snapshot and persist the digest. Raises on failure."""
    import json as _json
    import anthropic

    payload = _digest_payload()
    system = (
        "أنت مدير عمليات لوجستية خبير في مستودع تجارة إلكترونية بالدفع عند الاستلام في المغرب "
        "(شركة الشحن Cathedis). ستستلم لقطة JSON بأرقام اليوم والمشاكل المفتوحة في المستودع. "
        "اكتب الخلاصة اليومية للمدير: ملخص من جملة أو جملتين، ثم 3 إلى 6 ملاحظات مرتبة بالأهمية. "
        "كل ملاحظة: عنوان قصير وتفصيل عملي يقول ماذا يفعل الفريق غدًا صباحًا ولماذا. "
        "sev: act = تحرك الآن، watch = راقب، good = تحسن يستحق الإشادة. "
        "حلّل الأنماط ولا تتهم أشخاصًا بالاسم، ولا تخترع أرقامًا غير موجودة في اللقطة."
    )
    client = anthropic.Anthropic(api_key=frappe.conf.get("anthropic_api_key"))
    resp = client.messages.create(
        model="claude-opus-4-8",
        max_tokens=2048,
        thinking={"type": "adaptive"},
        system=system,
        output_config={"format": {"type": "json_schema", "schema": DIGEST_SCHEMA}},
        messages=[{"role": "user", "content": _json.dumps(payload, ensure_ascii=False)}],
    )
    text = next(b.text for b in resp.content if b.type == "text")
    data = _json.loads(text)
    data["generatedAt"] = str(frappe.utils.now_datetime())[:19]
    data["model"] = resp.model
    kv.set_default(DIGEST_KEY, _json.dumps(data, ensure_ascii=False))
    frappe.db.commit()
    return data


def generate_daily_digest():
    """Scheduled (daily_long): end-of-shift LLM digest for the manager.
    Silently no-ops when the key or SDK is missing — the Audit page shows
    the setup hint instead."""
    ok, reason = _llm_status()
    if not ok:
        return {"ok": False, "reason": reason}
    try:
        _run_digest()
        return {"ok": True}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.generate_daily_digest")
        return {"ok": False, "reason": "error"}


@frappe.whitelist()
def daily_insights():
    """Audit page Layer B: the stored digest + whether the layer is usable."""
    import json as _json

    ok, reason = _llm_status()
    digest = None
    raw = frappe.db.get_default(DIGEST_KEY)
    if raw:
        try:
            digest = _json.loads(raw)
        except Exception:
            digest = None
    return {"configured": ok, "reason": reason, "digest": digest}


@frappe.whitelist()
def run_daily_digest():
    """Manager button: generate the digest now (synchronous, ~20-40s)."""
    from logistics_portal.api.auth import resolve_role

    if resolve_role(frappe.session.user) != "manager":
        frappe.throw("Only a manager can generate the digest.", frappe.PermissionError)
    ok, reason = _llm_status()
    if not ok:
        return {"configured": False, "reason": reason, "digest": None}
    try:
        return {"configured": True, "reason": None, "digest": _run_digest()}
    except Exception:
        frappe.log_error(frappe.get_traceback(), "logistics_portal.run_daily_digest")
        frappe.throw("Digest generation failed — check the Error Log.")


@frappe.whitelist()
def recent_alerts():
    """Recent alerts for the Audit/Alerts screens, in the SPA's AUDIT item shape
    (sev/kind/t/title/body). Sourced from Notification Log entries written by the
    rule engine — empty until it has run at least once."""
    from frappe.utils import pretty_date

    try:
        rows = frappe.get_all(
            "Notification Log",
            # Scoped to THIS user's logistics alerts. document_type keeps system
            # noise (failed HR emails etc.) out of the operations feed.
            filters={"type": "Alert", "for_user": frappe.session.user,
                     "document_type": ["in", ["Delivery Note", "Sales Order", "Pick List"]]},
            fields=["name", "subject", "email_content", "creation", "read",
                    "document_type", "document_name"],
            order_by="creation desc",
            limit=30,
        )
        import json as _json
        out = []
        for r in rows:
            title = r.subject or ""
            sev = "red" if ("breach" in title.lower() or "sla" in title.lower()) else "yellow"
            body = r.email_content or ""
            i18n = None
            # Portal-emitted alerts carry their three renderings as JSON; the
            # page shows the reader's language, the desk sees plain English.
            if "<!--lp-i18n " in body:
                try:
                    head, tail = body.split("<!--lp-i18n ", 1)
                    packed = _json.loads(tail.rsplit("-->", 1)[0].strip())
                    if isinstance(packed, dict) and isinstance(packed.get("lp"), dict):
                        i18n = packed["lp"]
                        body = head.strip() or (i18n.get("en") or {}).get("b") or ""
                        sev = {"critical": "red", "warning": "orange"}.get(packed.get("sev"), sev)
                except Exception:
                    pass
            out.append({
                "id": r.name,
                "read": bool(r.read),
                "sev": sev,
                "kind": "alert",
                "t": pretty_date(r.creation),
                "title": title,
                "body": body,
                "i18n": i18n,
                "action": None,
                "order": r.document_name if r.document_type == "Sales Order" else None,
                "pickList": r.document_name if r.document_type == "Pick List" else None,
            })
        return out
    except Exception:
        return []


@frappe.whitelist()
def unread_count():
    """Bell badge: this user's unread logistics alerts (polled by the shell)."""
    try:
        return frappe.db.count("Notification Log", {
            "type": "Alert", "for_user": frappe.session.user, "read": 0,
            "document_type": ["in", ["Delivery Note", "Sales Order", "Pick List"]],
        })
    except Exception:
        return 0


# The portal's own alerts, and only those. Everything else in the table
# belongs to HR, email, workflow and the apps around us; pruning site-wide
# would be their policy decision, not ours.
_MINE = ("Delivery Note", "Sales Order", "Pick List")

# How long one of our alerts is worth reading — two windows, because the
# alerts are not alike. A short pick says "a picker could not find this on
# the shelf right now"; by next week the order has been repooled, repicked
# or cancelled and the message is archaeology. Everything else here is a
# standing condition worth a longer look.
#
# One window at 21 days was tried first and measured: it cleared 2,204 rows
# and left three floor accounts still showing 1,500+ unread, which is not a
# badge anyone would ever empty. Splitting it clears 6,465 and takes the
# worst account from 2,691 to 354.
_ALERT_KEEP_D = 21
_SHORT_PICK_KEEP_D = 7
_SHORT_PICK_LIKE = "Short pick%"


def _expired_sql():
    """(where, args) for "one of ours, and past its own window"."""
    now = frappe.utils.now_datetime()
    return ("""type = 'Alert' AND document_type IN %(dt)s
               AND ((subject LIKE %(sp)s AND creation < %(cs)s)
                 OR (subject NOT LIKE %(sp)s AND creation < %(co)s))""",
            {"dt": _MINE, "sp": _SHORT_PICK_LIKE,
             "cs": frappe.utils.add_to_date(now, days=-_SHORT_PICK_KEEP_D),
             "co": frappe.utils.add_to_date(now, days=-_ALERT_KEEP_D)})


@frappe.whitelist()
def prune_alerts(days=None, apply=0):
    """Delete the portal's expired alerts. Dry run unless apply=1.

    Why this exists. Nothing prunes Notification Log on this site — Log
    Settings is empty and Frappe does not clear this doctype by default — so
    every alert the portal has ever written is still there. Measured
    2026-10-01: 6,535 short-pick rows since 24 August, 6,274 of them unread.

    The duplicate flood behind most of that was fixed on 19 September, and
    the fix works: before it, one order produced 10-17 rows a day per
    recipient (#259117 reached 186); since it, exactly one row per order per
    recipient. 5,628 of the unread rows are from before that fix and 646
    after. So this is not a second attempt at the dedup — it is clearing the
    debris the dedup left behind, and making sure a bell that nobody empties
    cannot silently grow forever again.

    It matters more now than it did last week: the Alerts page just gained an
    unread badge in the confirmation and CS menus. A badge counting a
    three-week-old short pick is a badge people learn to ignore."""
    from logistics_portal.api.permissions import require_portal_admin
    require_portal_admin()
    where, args = _expired_sql()
    rows = frappe.db.sql(
        f"""SELECT COUNT(*) n, SUM(CASE WHEN `read` = 0 THEN 1 ELSE 0 END) unread
            FROM `tabNotification Log` WHERE {where}""", args, as_dict=True)[0]
    out = {"keepDays": _ALERT_KEEP_D, "keepShortPickDays": _SHORT_PICK_KEEP_D,
           "found": int(rows.n or 0), "unread": int(rows.unread or 0),
           "applied": False}
    if not int(apply or 0):
        return out
    # Chunked: the backlog is small today, but a delete that can time out on
    # a bad day is a delete that leaves the table half-pruned and the number
    # on the badge wrong in a new way.
    out["applied"] = True
    out["deleted"] = _delete_expired()
    return out


def _delete_expired(cap=50000):
    """Chunked delete. The backlog is small today, but a statement that can
    time out on a bad day leaves the table half-pruned and the badge wrong in
    a new way."""
    where, args = _expired_sql()
    deleted = 0
    while deleted < cap:
        names = [r[0] for r in frappe.db.sql(
            f"SELECT name FROM `tabNotification Log` WHERE {where} LIMIT 500", args)]
        if not names:
            break
        frappe.db.delete("Notification Log", {"name": ("in", names)})
        frappe.db.commit()
        deleted += len(names)
    return deleted


def prune_alerts_daily():
    """Scheduled: keep the bell inside its own window, every day, quietly."""
    try:
        _delete_expired()
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000], "logistics_portal.prune_alerts_daily")


@frappe.whitelist()
def mark_read(names=None):
    """Mark alerts read — a list of ids, or everything for this user."""
    import json as _json
    if isinstance(names, str):
        try:
            names = _json.loads(names)
        except Exception:
            names = [names]
    user = frappe.session.user
    if names:
        for n in names:
            # Ownership check: only your own rows.
            if frappe.db.get_value("Notification Log", n, "for_user") == user:
                frappe.db.set_value("Notification Log", n, "read", 1,
                                    update_modified=False)
    else:
        frappe.db.sql(
            """UPDATE `tabNotification Log` SET `read` = 1
               WHERE for_user = %s AND `read` = 0 AND type = 'Alert'
                 AND document_type IN ('Delivery Note', 'Sales Order')""",
            (user,))
    frappe.db.commit()
    return {"ok": True}


@frappe.whitelist()
def copilot_chat(message):
    """Placeholder for the docked AI copilot. Wire to an LLM over live data."""
    # TODO: assemble live logistics context + call the model.
    return {"reply": "The copilot backend is not wired yet."}


# ---------------------------------------------------------------------------
# Problem radar — the "active agent" of the Audit page. One scan, every known
# operational failure mode, all real SQL over indexed/windowed tables, cached
# 120s. Each finding carries a severity + a route to the screen that fixes it.
# The 10-min rule engine reuses the same scan to emit alerts for criticals.
# ---------------------------------------------------------------------------
@frappe.whitelist()
def problem_radar():
    """Every open operational problem, one call. Cached 120s."""
    import json as _json
    from frappe.utils import add_days, nowdate

    cache = frappe.cache()
    cached = cache.get_value("lp_problem_radar")
    if cached:
        try:
            return _json.loads(cached)
        except Exception:
            pass

    findings = []

    def check(fn):
        try:
            fn()
        except Exception:
            frappe.log_error(frappe.get_traceback(), f"logistics_portal.radar:{fn.__name__}")

    def one(sql, args=()):
        r = frappe.db.sql(sql, args)
        return (int(r[0][0] or 0), float(r[0][1] or 0) if len(r[0]) > 1 else 0)

    since14 = add_days(nowdate(), -14)

    def open_breaches():
        n, _ = one("""SELECT COUNT(*) FROM `tabDelivery Note`
            WHERE custom_sla_status='Breached' AND posting_date >= %s
              AND COALESCE(custom_track_shipment_status,'') <> 'Delivered'""", (since14,))
        if n:
            findings.append({"key": "breaches", "sev": "critical", "count": n,
                "title": "Open SLA breaches",
                "detail": "Past the delivery promise and still not delivered.",
                "route": "/logistics/sla"})

    def at_risk_today():
        n, _ = one("""SELECT COUNT(*) FROM `tabDelivery Note`
            WHERE custom_sla_status='At Risk' AND posting_date >= %s
              AND COALESCE(custom_track_shipment_status,'') <> 'Delivered'""", (since14,))
        if n:
            findings.append({"key": "atRisk", "sev": "warning", "count": n,
                "title": "Parcels at risk",
                "detail": "Due within a day — still moving.",
                "route": "/logistics/sla"})

    def stuck_to_pick():
        n, v = one("""SELECT COUNT(*), COALESCE(SUM(grand_total),0) FROM `tabSales Order`
            WHERE docstatus=1 AND custom_sales_status='Confirmed'
              AND COALESCE(custom_logistics_status,'Pending')='Pending'
              AND creation BETWEEN DATE_SUB(NOW(), INTERVAL 60 DAY)
                               AND DATE_SUB(NOW(), INTERVAL 48 HOUR)
              AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` pli
                              JOIN `tabPick List` p ON p.name = pli.parent
                              WHERE pli.sales_order = `tabSales Order`.name
                                AND p.docstatus < 2)""")
        if n:
            findings.append({"key": "stuckToPick", "sev": "critical", "count": n,
                "value": round(v),
                "title": "Orders stuck before picking (48h+)",
                "detail": "Confirmed, no pick list — usually out-of-stock or forgotten.",
                "route": "/logistics/pipeline?stage=to_pick"})

    def no_awb():
        n, _ = one("""SELECT COUNT(DISTINCT pli.sales_order) FROM `tabPick List` p
            JOIN `tabPick List Item` pli ON pli.parent = p.name
            JOIN `tabSales Order` so ON so.name = pli.sales_order
            WHERE p.docstatus = 1 AND p.creation >= DATE_SUB(NOW(), INTERVAL 7 DAY)
              AND p.modified < DATE_SUB(NOW(), INTERVAL 2 HOUR)
              AND so.custom_sales_status='Confirmed'
              AND COALESCE(so.custom_awb,'') = ''""")
        if n:
            findings.append({"key": "noAwb", "sev": "critical", "count": n,
                "title": "Picked but no AWB (2h+)",
                "detail": "The carrier automation failed — retry AWB from the Orders board.",
                "route": "/logistics/pipeline"})

    def unprinted_aging():
        n, _ = one("""SELECT COUNT(*) FROM `tabSales Order`
            WHERE docstatus=1 AND custom_sales_status='Confirmed'
              AND custom_logistics_status='Label Generated'
              AND modified < DATE_SUB(NOW(), INTERVAL 24 HOUR)
              AND creation >= DATE_SUB(NOW(), INTERVAL 14 DAY)""")
        if n:
            findings.append({"key": "unprinted", "sev": "warning", "count": n,
                "title": "Labels generated, never printed (24h+)",
                "detail": "Sorted or skipped? They're not moving toward the truck.",
                "route": "/logistics/labels"})

    def missed_manifest():
        n, v = one("""SELECT COUNT(*), COALESCE(SUM(dn.grand_total),0)
            FROM `tabDelivery Note` dn
            JOIN `tabDelivery Note Item` dni ON dni.parent = dn.name
            JOIN `tabSales Order` so ON so.name = dni.against_sales_order
            WHERE dn.docstatus = 1 AND dn.posting_date >= %s
              AND dn.posting_date < CURDATE()
              AND so.custom_logistics_status = 'Label Printed'
              AND COALESCE(dn.custom_awb,'') != ''
              AND NOT EXISTS (SELECT 1 FROM `tabShipment Delivery Note` sdn
                              WHERE sdn.delivery_note = dn.name)""", (since14,))
        if n:
            findings.append({"key": "missedManifest", "sev": "critical", "count": n,
                "value": round(v),
                "title": "Printed parcels that missed the truck",
                "detail": "Label printed before today and never scanned onto a manifest.",
                "route": "/logistics/manifest"})

    def exceptions_open():
        has_action = frappe.get_meta("Delivery Note").has_field("custom_exception_action")
        cond = "AND COALESCE(custom_exception_action,'') = ''" if has_action else ""
        n, _ = one(f"""SELECT COUNT(*) FROM `tabDelivery Note`
            WHERE docstatus=1 AND posting_date >= %s
              AND custom_track_shipment_status IN ('Delivery Exception','Failed Attempt')
              {cond}""", (since14,))
        if n:
            findings.append({"key": "exceptions", "sev": "warning", "count": n,
                "title": "Exceptions waiting for a decision",
                "detail": "Failed deliveries with no triage recorded yet.",
                "route": "/logistics/exceptions"})

    def return_zone():
        n, v = one("""SELECT COALESCE(SUM(actual_qty),0), COALESCE(SUM(stock_value),0)
            FROM `tabBin` WHERE warehouse = 'Return Zone - JM' AND actual_qty > 0""")
        if n:
            findings.append({"key": "returnZone", "sev": "warning", "count": n,
                "value": round(v),
                "title": "Stock stranded in the Return Zone",
                "detail": "Inspect and restock — it counts as OOS while it sits there.",
                "route": "/logistics/returns/restock"})

    def short_picked():
        if not frappe.get_meta("Sales Order").has_field("custom_short_picked_at"):
            return
        n, _ = one("""SELECT COUNT(*) FROM `tabSales Order`
            WHERE custom_short_picked_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR)""")
        if n:
            findings.append({"key": "shortPicked", "sev": "warning", "count": n,
                "title": "Short-picked in the last 24h",
                "detail": "Shelf was empty though Bin says in stock — check the shelf/stock mismatch.",
                "route": "/logistics/pipeline?stage=to_pick"})

    def stale_ret_batch():
        n, _ = one("""SELECT COUNT(*) FROM `tabReturn Shipment`
            WHERE docstatus = 0 AND creation < DATE_SUB(NOW(), INTERVAL 24 HOUR)""")
        if n:
            findings.append({"key": "staleRet", "sev": "warning", "count": n,
                "title": "Receiving batch left open (24h+)",
                "detail": "Close it so the stock returns actually post.",
                "route": "/logistics/returns/receive"})

    def consol_waiting():
        from logistics_portal.api.orders import consolidation_groups
        groups = consolidation_groups(limit=60) or []
        extra = sum(max(0, (g.get("count") or 0) - 1) for g in groups)
        if groups:
            findings.append({"key": "consol", "sev": "info", "count": len(groups),
                "value": extra,
                "title": "Same-customer clusters to merge",
                "detail": f"{extra} extra parcels will ship if they're merged/combined.",
                "route": "/logistics/consolidation"})

    def poison_drafts():
        # A draft pick list whose rows DON'T fully cover one of its orders can
        # never submit: ee's remove_incomplete_orders throws "Cannot save an
        # empty Pick List" AFTER the picker scanned everything (PL-54830, 8
        # such orders found on 2026-08-26 — SLOW ZONE / SRE / batch variants).
        # The create-time guard should make this impossible; this watches for
        # any variant that still slips through.
        n, _ = one("""SELECT COUNT(*) FROM (
              SELECT DISTINCT pli.parent, pli.sales_order
              FROM `tabPick List Item` pli
              JOIN `tabPick List` p ON p.name = pli.parent
              WHERE p.docstatus = 0 AND COALESCE(pli.sales_order, '') != ''
            ) ps
            WHERE EXISTS (
              SELECT 1 FROM `tabSales Order Item` soi
              WHERE soi.parent = ps.sales_order
              GROUP BY soi.item_code
              HAVING SUM(soi.qty - soi.delivered_qty) > 0
                 AND SUM(soi.qty - soi.delivered_qty) > COALESCE((
                   SELECT SUM(pli2.qty) FROM `tabPick List Item` pli2
                   WHERE pli2.parent = ps.parent
                     AND pli2.sales_order = ps.sales_order
                     AND pli2.item_code = soi.item_code), 0)
            )""")
        if n:
            findings.append({"key": "poisonDrafts", "sev": "critical", "count": n,
                "title": "Draft pick lists that can never submit",
                "detail": "An order on the draft isn't fully covered by its rows — "
                          "submit will throw 'Cannot save an empty Pick List'. "
                          "Cancel the draft and recreate it.",
                "route": "/logistics/picklists"})

    def stale_receiving():
        # Receiving Zone is a pass-through, and it IS pickable (dropship orders
        # ship straight from it) — so anything parked there for days is either
        # a put-away backlog or PHANTOM stock (e.g. a cancelled dropship order
        # whose received pieces vanished without a document: item
        # 47439676768510, 2026-08-27 — a picker was sent to an empty zone).
        # At discovery: 545 items / 2,066 units untouched for 3+ days.
        n, units = one("""SELECT COUNT(*), ROUND(COALESCE(SUM(b.actual_qty),0))
            FROM `tabBin` b
            JOIN (SELECT item_code,
                         MAX(CONCAT(posting_date, ' ', posting_time)) AS last_move
                  FROM `tabStock Ledger Entry`
                  WHERE warehouse = 'Receiving Zone - JM' AND is_cancelled = 0
                  GROUP BY item_code) sle ON sle.item_code = b.item_code
            WHERE b.warehouse = 'Receiving Zone - JM' AND b.actual_qty > 0
              AND sle.last_move < DATE_SUB(NOW(), INTERVAL 3 DAY)""")
        if n:
            findings.append({"key": "staleReceiving", "sev": "warning", "count": n,
                "value": int(units or 0),
                "title": "Stock parked in Receiving Zone (3d+)",
                "detail": "Put it away via the Move Stock put-away queue — or cycle-count it: "
                          "picks allocate from Receiving, and stale rows there send pickers to ghosts.",
                "route": "/logistics/move"})

    def cycle_aging():
        """The two cycle stages the 2026-09-10 audit caught rotting unseen:
        a confirmed order with no pick list for 3 days, and a labeled box
        that never met the manifest scanner. The Cockpit strip shows them
        every morning; this makes them impossible to miss on a morning
        nobody opened the Cockpit. Ages measured against the SITE clock —
        MariaDB's NOW() runs on UTC and reads three hours young."""
        from frappe.utils import now_datetime
        now = str(now_datetime())[:19]
        n, _ = one("""SELECT COUNT(*) FROM `tabSales Order` so
            WHERE so.docstatus = 1 AND so.company = 'Justyol Morocco'
              AND so.custom_sales_status = 'Confirmed'
              AND COALESCE(so.custom_logistics_status,'') IN ('', 'Pending')
              AND so.creation < DATE_SUB(%s, INTERVAL 72 HOUR)
              AND so.creation >= DATE_SUB(%s, INTERVAL 90 DAY)
              AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` pli
                              JOIN `tabPick List` p ON p.name = pli.parent
                              WHERE pli.sales_order = so.name AND p.docstatus < 2)""",
            (now, now))
        if n:
            findings.append({"key": "cycleNoList", "sev": "critical", "count": n,
                "title": "Confirmed 3d+ with no pick list",
                "detail": "The customer said yes days ago and the floor has "
                          "never heard of the order.",
                "route": "/logistics/stranded"})
        n, _ = one("""SELECT COUNT(*) FROM `tabDelivery Note` dn
            WHERE dn.docstatus = 1
              AND dn.creation < DATE_SUB(%s, INTERVAL 72 HOUR)
              AND dn.creation >= DATE_SUB(%s, INTERVAL 30 DAY)
              AND COALESCE(dn.custom_track_shipment_status,'') IN
                  ('', 'Pending', 'Label Generated', 'Label Printed')
              AND NOT EXISTS (SELECT 1 FROM `tabShipment Delivery Note` sdn
                              WHERE sdn.delivery_note = dn.name)""", (now, now))
        if n:
            findings.append({"key": "cycleOrphans", "sev": "critical", "count": n,
                "title": "Labeled 3d+ and never on a manifest",
                "detail": "Boxes standing in dispatch that no carrier scan "
                          "ever took — the silent-parcel family.",
                "route": "/logistics/shipments?orphans=1"})

    def floor_silence():
        """Scanner-station people punched in and silent 15+ minutes, inside
        the working window only. ONE aggregated finding with the names — a
        per-person alert would page the manager three times for one lunch
        conversation. The floor-activity page (where this routes) carries
        the manager-note margin that records the legitimate exceptions."""
        from logistics_portal.api.scanlog import silent_now
        # 20 minutes (Ahmed 2026-09-10, tuned up from 15 after the first
        # live day) — the zero-scan grace after punching in is double that.
        rows = silent_now(20)
        if rows:
            findings.append({"key": "floorSilence", "sev": "critical",
                "count": len(rows),
                "title": "Silent on the floor 20+ min",
                "detail": " · ".join("%s (%d min%s)" % (
                    r["name"], r["min"],
                    ", " + r["station"] if r["station"] else "")
                    for r in rows[:6]),
                "route": "/logistics/floor-activity"})

    for fn in (open_breaches, at_risk_today, stuck_to_pick, no_awb, unprinted_aging,
               missed_manifest, exceptions_open, return_zone, short_picked,
               stale_ret_batch, consol_waiting, poison_drafts, stale_receiving,
               cycle_aging, floor_silence):
        check(fn)

    sev_rank = {"critical": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda f: (sev_rank.get(f["sev"], 3), -f["count"]))
    out = {"findings": findings,
           "scannedAt": str(frappe.utils.now_datetime())[:19],
           "critical": sum(1 for f in findings if f["sev"] == "critical"),
           "warning": sum(1 for f in findings if f["sev"] == "warning"),
           "info": sum(1 for f in findings if f["sev"] == "info")}
    cache.set_value("lp_problem_radar", _json.dumps(out), expires_in_sec=120)
    return out
