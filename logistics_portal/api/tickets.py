"""Contact Center — Lane 3: customer service tickets.

Rides the stock ERPNext Issue doctype (statuses Open / Replied / On Hold /
Resolved / Closed) instead of inventing a schema — someone already tried
Issues from the desk in January (8 tickets) and gave up on the UX.

Intake:
  WHATSAPP INBOX  the store's automation ships a "contact customer service"
                  button, and customers press it — 5,661 incoming messages a
                  week land in tabWhatsApp Message with nobody watching. The
                  inbox surfaces free-text messages + that button, grouped by
                  phone, matched to the customer's latest order; one tap turns
                  a conversation into a ticket (and marks it handled).
  MANUAL          a call comes in, or an agent spots a problem mid-call in
                  lanes 1/2 — create the ticket from the same workspace.

Section pattern: settings (SLA hours, categories, admins) + reports gated to
the portal manager or the section's own admins.
"""

import frappe
from logistics_portal.api import kv


def _site_now():
    """The SITE clock as a bound param. The DB server runs on its own
    time zone, so NOW() made fresh rows read negative ages."""
    from frappe.utils import now_datetime
    return str(now_datetime())[:19]
from frappe.utils import add_to_date, flt, now_datetime

_OPEN_STATUSES = ("Open", "Replied", "On Hold")

# Morocco only. The instance carries China / Maslak / Holding orders too, and
# — critically — the China company holds 11,330 orders for Moroccan customers
# (dropship), sharing 8,349 phone keys with the Morocco company. Without this
# scope, _match_orders could link a ticket to the customer's CHINA order
# instead of their Morocco one, and the agent would be looking at the wrong
# parcel.
_CO = "Justyol Morocco"


def _gate():
    from logistics_portal.api.auth import resolve_role
    role = resolve_role(frappe.session.user)
    if role not in ("confirmation", "cs", "manager"):
        frappe.throw("Not authorized for the tickets workspace.", frappe.PermissionError)
    return role


# ── section settings + admins ──────────────────────────────────────────────
_CS_KEY = "lp_cs_settings"
_CS_DEFAULTS = {
    "firstResponseH": 4,
    "resolutionH": 48,
    "categories": ["Produit défectueux", "Colis incomplet", "Retard de livraison",
                   "Demande de remboursement", "Échange", "Question produit", "Autre"],
    # Why the customer sent it back, and who pays the pickup.
    #
    # The fee follows FAULT, not the case. Ahmed, 2026-09-23: a customer who
    # changed their mind or wants something else pays 25 MAD for the pickup;
    # a broken piece, a missing piece or an item WE picked wrong does not.
    # Wrong size is the one that splits — ours if we sent the wrong one,
    # theirs if they ordered it.
    #
    # So the reason list carries the fault in its own wording and the fee is
    # derived from it. One choice by the agent, nothing else to answer, and
    # no second field that could disagree with the first.
    #
    # Measured before writing this: difference_amount equals
    # exchange_total - original_total EXACTLY on 1,000 of 1,000 exchanges, and
    # taxes_and_shipping_total — the field built to carry exactly this — is
    # zero on every one of them. The rule has never been applied. 667 open
    # refunds are 25 MAD too generous and 92 open collections 25 MAD short.
    #
    # NEW exchanges only. Ahmed is reviewing the existing ones separately:
    # they have already been executed and a retro-fit would restate money
    # that customers were quoted.
    "pickupFee": 25,
    # Where the fee lands. The account the company already books shipping to
    # on 140,305 Sales Order tax rows — the pickup IS shipping revenue, so it
    # goes where shipping goes rather than to a new account nobody reconciles.
    "pickupFeeAccount": "600.903 - Shipping Revenue (Livraison) - JM",
    # Where the "we are replacing this at no charge" offset is labelled.
    #
    # It is a label, not a posting: Sales Exchange is not submittable and has
    # produced 0 GL Entries across 1,001 exchanges, so this row moves the
    # settlement number and touches no ledger. The chart has no sales-returns
    # or allowances account at all (checked all 30 candidates), and the value
    # of goods we give away to fix our own mistake is a write-off, so it is
    # labelled as one rather than inflating shipping revenue.
    "noChargeAccount": "78.403 - Write Off - JH - JM",
    # reason -> does the CUSTOMER pay the pickup?
    "reasonFee": {
        "Damaged on arrival": False,
        "Missing piece": False,
        "We sent the wrong item": False,
        "We sent the wrong size": False,
        "Customer ordered the wrong size": True,
        "Changed mind": True,
        "Wants a different product": True,
    },
    "admins": [],
}


def _cs_settings():
    import json as _json
    raw = frappe.db.get_default(_CS_KEY)
    out = dict(_CS_DEFAULTS)
    if raw:
        try:
            saved = _json.loads(raw)
            if isinstance(saved, dict):
                out.update({k: saved[k] for k in _CS_DEFAULTS if k in saved})
        except Exception:
            pass
    return out


def _is_cs_admin():
    from logistics_portal.api.auth import resolve_role
    role = resolve_role(frappe.session.user)
    if role == "manager":
        return True
    if role not in ("confirmation", "cs", "tracking"):
        return False
    return frappe.session.user in _cs_settings().get("admins", [])


@frappe.whitelist()
def cs_settings():
    _gate()
    return {**_cs_settings(), "canEdit": _is_cs_admin()}


@frappe.whitelist(methods=["POST"])
def save_cs_settings(settings=None):
    import json as _json
    _gate()
    if not _is_cs_admin():
        frappe.throw("Only the portal manager or a CS section admin can change "
                     "these settings.", frappe.PermissionError)
    if isinstance(settings, str):
        settings = _json.loads(settings)
    settings = settings or {}
    out = dict(_cs_settings())
    for k in ("firstResponseH", "resolutionH"):
        if k in settings:
            v = int(settings[k])
            if not (1 <= v <= 720):
                frappe.throw(f"{k} must be between 1 and 720 hours.")
            out[k] = v
    if "categories" in settings:
        cats = [str(c).strip()[:60] for c in (settings["categories"] or []) if str(c).strip()]
        if not cats:
            frappe.throw("Keep at least one category.")
        out["categories"] = cats[:20]
    if "pickupFee" in settings:
        v = flt(settings["pickupFee"])
        if not (0 <= v <= 1000):
            frappe.throw("The pickup fee must be between 0 and 1000 MAD.")
        out["pickupFee"] = v
    if "pickupFeeAccount" in settings:
        acc = str(settings["pickupFeeAccount"] or "").strip()
        if acc and not frappe.db.exists("Account", acc):
            frappe.throw(f"Unknown account: {acc}")
        out["pickupFeeAccount"] = acc
    if "noChargeAccount" in settings:
        acc = str(settings["noChargeAccount"] or "").strip()
        if acc and not frappe.db.exists("Account", acc):
            frappe.throw(f"Unknown account: {acc}")
        out["noChargeAccount"] = acc
    if "reasonFee" in settings:
        rf = settings["reasonFee"] or {}
        if not isinstance(rf, dict) or not rf:
            frappe.throw("Keep at least one reason.")
        # Values are yes/no only; an unknown reason simply carries no fee, so
        # adding one here can never silently start charging customers.
        out["reasonFee"] = {str(k).strip()[:60]: bool(v)
                            for k, v in rf.items() if str(k).strip()}
    if "admins" in settings:
        from logistics_portal.api.auth import resolve_role
        if resolve_role(frappe.session.user) != "manager":
            frappe.throw("Only the portal manager can change section admins.",
                         frappe.PermissionError)
        admins = [str(a).strip().lower() for a in (settings["admins"] or []) if str(a).strip()]
        for a in admins:
            if not frappe.db.exists("User", a):
                frappe.throw(f"Unknown user: {a}")
            # The _is_*_admin checks ignore users without a live CC role —
            # accepting one here would be a silent no-op.
            if resolve_role(a) not in ("confirmation", "cs", "tracking",
                                       "manager"):
                frappe.throw(f"{a} has no contact-center role — assign one "
                             "in Team first.")
        out["admins"] = admins[:10]
    kv.set_default(_CS_KEY, _json.dumps(out))
    frappe.db.commit()
    try:   # the contact-center lane counts read these; no site-wide wipe any more
        frappe.cache().delete_keys("lp_lane_counts_")
    except Exception:
        pass
    return {"ok": True, **out}


# ── the board ───────────────────────────────────────────────────────────────
def _has_wa():
    return bool(frappe.db.exists("DocType", "WhatsApp Message"))


def _match_orders(phones):
    """Latest order per phone, matched on the trailing 9 digits.

    One scan for the whole inbox page — the per-phone leading-wildcard LIKE
    this replaces cost ~270ms × 30 rows (~8s/page) on the live 250k-order
    table. Returns {phone: {name, customer_name}}.
    """
    digits = {}
    for p in phones:
        d = "".join(ch for ch in str(p or "") if ch.isdigit())[-9:]
        if len(d) == 9:
            digits.setdefault(d, []).append(p)
    if not digits:
        return {}
    # The SAME key as customers._KEY_SQL and confirmation._CUST_KEY: digits
    # only, last 9. RIGHT(TRIM(phone), 9) is the key customers.py documents as
    # broken, and it was still in use here: 2,292 submitted orders carry
    # punctuation like "+212 691-190596", where TRIM leaves "91-190596" while
    # the Python side of this very function strips to "691190596" — so the
    # inbox row showed no order, and the agent opened the ticket with nothing
    # linked to it.
    key = ("RIGHT(REGEXP_REPLACE(COALESCE({c}, ''), '[^0-9]', ''), 9)")
    d1 = key.format(c="custom_customer_phone")
    d2 = key.format(c="custom_shipping_phone")
    rows = frappe.db.sql(
        f"""SELECT name, customer_name, creation,
                   {d1} AS d1, {d2} AS d2
            FROM `tabSales Order`
            WHERE docstatus = 1 AND company = %(co)s
              AND ({d1} IN %(ds)s OR {d2} IN %(ds)s)""",
        {"ds": tuple(digits), "co": _CO}, as_dict=True)
    best = {}
    for r in rows:
        for d in (r.d1, r.d2):
            if d in digits and (d not in best or str(r.creation) > str(best[d].creation)):
                best[d] = r
    out = {}
    for d, plist in digits.items():
        if d in best:
            for p in plist:
                out[p] = best[d]
    return out


@frappe.whitelist()
def board(tab="inbox", days=7, q="", limit=30, offset=0):
    """inbox (unhandled WhatsApp conversations) + the ticket queues."""
    _gate()
    if tab not in ("inbox", "open", "mine", "resolved"):
        tab = "inbox"
    days = min(max(int(days or 7), 1), 30)
    limit = min(max(int(limit or 30), 1), 100)
    offset = max(int(offset or 0), 0)
    s = _cs_settings()
    now = now_datetime()

    counts = {"inbox": 0, "open": 0, "mine": 0, "resolved": 0}
    if _has_wa():
        counts["inbox"] = int(frappe.db.sql(
            """SELECT COUNT(DISTINCT wm.`from`) FROM `tabWhatsApp Message` wm
               WHERE wm.type = 'Incoming' AND COALESCE(wm.custom_lp_handled, 0) = 0
                 AND wm.creation >= DATE_SUB(NOW(), INTERVAL %(days)s DAY)
                 AND (wm.content_type IN ('text', 'image')
                      OR (wm.content_type = 'button' AND wm.message LIKE %(csbtn)s))""",
            {"days": days, "csbtn": "%خدمة العملاء%"})[0][0])
    counts["open"] = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabIssue`
           WHERE company = %(co)s AND status IN %(sts)s""",
        {"sts": _OPEN_STATUSES, "co": _CO})[0][0])
    counts["mine"] = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabIssue`
           WHERE company = %(co)s AND status IN %(sts)s AND custom_agent = %(me)s""",
        {"sts": _OPEN_STATUSES, "me": frappe.session.user, "co": _CO})[0][0])
    counts["resolved"] = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabIssue`
           WHERE company = %(co)s AND status IN ('Resolved', 'Closed')
             AND COALESCE(resolution_date, modified)
                 >= DATE_SUB(NOW(), INTERVAL %(days)s DAY)""",
        {"co": _CO, "days": days})[0][0])

    rows, total = [], 0
    if tab == "inbox" and _has_wa():
        vals = {"days": days, "limit": limit, "offset": offset,
                "csbtn": "%خدمة العملاء%"}
        conds = """wm.type = 'Incoming' AND COALESCE(wm.custom_lp_handled, 0) = 0
                 AND wm.creation >= DATE_SUB(NOW(), INTERVAL %(days)s DAY)
                 AND (wm.content_type IN ('text', 'image')
                      OR (wm.content_type = 'button' AND wm.message LIKE %(csbtn)s))"""
        total = counts["inbox"]
        convs = frappe.db.sql(
            f"""SELECT wm.`from` AS phone, MAX(wm.creation) AS last_at,
                       COUNT(*) AS n,
                       SUM(wm.content_type = 'image') AS img_n,
                       SUBSTRING_INDEX(GROUP_CONCAT(wm.message ORDER BY wm.creation DESC
                                       SEPARATOR '\\n'), '\\n', 1) AS last_msg
                FROM `tabWhatsApp Message` wm
                WHERE {conds}
                GROUP BY wm.`from`
                ORDER BY last_at DESC
                LIMIT %(limit)s OFFSET %(offset)s""", vals, as_dict=True)
        matches = _match_orders([c.phone for c in convs])
        for c in convs:
            so = matches.get(c.phone)
            rows.append({
                "id": c.phone, "phone": c.phone,
                "message": (c.last_msg or "")[:140], "msgCount": int(c.n or 0),
                "images": int(c.img_n or 0),
                "lastAt": str(c.last_at)[:16],
                "order": so.name if so else "", "customer": so.customer_name if so else "",
            })
    elif tab != "inbox":
        conds = ["i.company = %(co)s"]
        vals = {"limit": limit, "offset": offset, "me": frappe.session.user,
                "co": _CO, "days": days}
        if tab == "open":
            conds.append("i.status IN ('Open', 'Replied', 'On Hold')")
        elif tab == "mine":
            conds.append("i.status IN ('Open', 'Replied', 'On Hold')")
            conds.append("i.custom_agent = %(me)s")
        else:
            conds.append("i.status IN ('Resolved', 'Closed')")
            # Same clock as the report: the real resolution date, honoring the
            # picker — bare `modified` dragged reopened tickets back in and
            # disagreed with tickets.report on the same week.
            conds.append("COALESCE(i.resolution_date, i.modified)"
                         " >= DATE_SUB(NOW(), INTERVAL %(days)s DAY)")
        if q and str(q).strip():
            vals["q"] = f"%{str(q).strip()}%"
            conds.append("""(i.subject LIKE %(q)s OR i.custom_phone LIKE %(q)s
                            OR i.custom_order LIKE %(q)s OR i.name LIKE %(q)s)""")
        where = " AND ".join(conds)
        total = frappe.db.sql(f"SELECT COUNT(*) FROM `tabIssue` i WHERE {where}", vals)[0][0]
        data = frappe.db.sql(
            f"""SELECT i.name, i.subject, i.status, i.custom_phone AS phone,
                       i.custom_order AS so_name, i.custom_category AS category,
                       i.custom_channel AS channel, i.custom_agent AS agent,
                       i.opening_date, i.creation, i.first_responded_on,
                       TIMESTAMPDIFF(HOUR, i.creation, %(now)s) AS age_h
                FROM `tabIssue` i WHERE {where}
                ORDER BY i.creation {'DESC' if tab == 'resolved' else ''}
                LIMIT %(limit)s OFFSET %(offset)s""", {**vals, "now": _site_now()}, as_dict=True)
        for r in data:
            resp_due = add_to_date(r.creation, hours=s["firstResponseH"])
            reso_due = add_to_date(r.creation, hours=s["resolutionH"])
            rows.append({
                "id": r.name, "subject": r.subject or "", "status": r.status or "Open",
                "phone": (r.phone or "").strip(), "order": r.so_name or "",
                "category": r.category or "", "channel": r.channel or "",
                "agent": (r.agent or "").split("@")[0],
                "mine": (r.agent or "") == frappe.session.user,
                "ageH": int(r.age_h or 0),
                "respBreached": bool(tab != "resolved" and not r.first_responded_on
                                     and str(resp_due) <= str(now)),
                "resoBreached": bool(tab != "resolved" and str(reso_due) <= str(now)),
            })

    # The floor's today (api/clock): the site date rolls at 22:00 Morocco,
    # and this tally zeroed itself mid-evening-shift like the others did.
    from logistics_portal.api import clock as _clock
    _d0, _d1 = _clock.day_bounds(_clock.floor_today())
    mine_today = {"resolve": 0, "reply": 0, "create": 0}
    for r in frappe.db.sql(
            """SELECT c.content, COUNT(*) n FROM `tabComment` c
               WHERE c.reference_doctype = 'Issue' AND c.owner = %s
                 AND c.creation >= %s AND c.creation < %s
                 AND c.content LIKE 'CS: %%'
               GROUP BY c.content""",
            (frappe.session.user, _d0, _d1), as_dict=True):
        for k in mine_today:
            if r.content.startswith(f"CS: {k}"):
                mine_today[k] += int(r.n or 0)

    return {
        "tab": tab, "counts": counts, "total": int(total or 0), "rows": rows,
        "mine": mine_today,
        "categories": s.get("categories", []),
        "hasWhatsapp": _has_wa(),
        "serverNow": str(now)[:19],
    }


@frappe.whitelist()
def my_report(days=7, frm=None, to=None):
    """The CS agent's OWN numbers over a window — same DNA as the other
    personal dashboards, measured in THEIR craft: tickets resolved, how fast,
    and the daily action mix. Zero team data."""
    _gate()
    from logistics_portal.api.confirmation import _range
    me = frappe.session.user
    rng, rng_vals = _range(days, frm, to)
    rng_vals = {**rng_vals, "me": me, "co": _CO}
    c_rng = rng.format(col="c.creation")
    r_rng = rng.format(col="i.resolution_date")

    acts = {"take": 0, "reply": 0, "hold": 0, "resolve": 0, "reopen": 0,
            "create": 0, "dismissed": 0}
    daily = {}
    for r in frappe.db.sql(
            f"""SELECT DATE(c.creation) d, c.content, COUNT(*) n
                FROM `tabComment` c
                WHERE c.owner = %(me)s AND c.content LIKE 'CS: %%' AND {c_rng}
                GROUP BY DATE(c.creation), c.content""", rng_vals, as_dict=True):
        action = (r.content.split("CS: ", 1)[1] or "").split(" ", 1)[0].strip("()—-→ ")
        if action not in acts:
            continue
        n = int(r.n or 0)
        acts[action] += n
        day = daily.setdefault(str(r.d), {"resolve": 0, "reply": 0, "other": 0})
        day["resolve" if action == "resolve" else
            "reply" if action == "reply" else "other"] += n

    # Resolution outcome on MY tickets, resolved inside the window.
    res = frappe.db.sql(
        f"""SELECT COUNT(*),
                   AVG(TIMESTAMPDIFF(HOUR, i.creation, i.resolution_date)),
                   SUM(TIMESTAMPDIFF(HOUR, i.creation, i.resolution_date) <= 24)
            FROM `tabIssue` i
            WHERE i.custom_agent = %(me)s
              AND (i.company = %(co)s OR COALESCE(i.company, '') = '')
              AND i.resolution_date IS NOT NULL AND {r_rng}""", rng_vals)[0]
    open_now = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabIssue` i
           WHERE i.custom_agent = %(me)s
             AND (i.company = %(co)s OR COALESCE(i.company, '') = '')
             AND i.status NOT IN ('Resolved', 'Closed')""", rng_vals)[0][0])

    resolved_n = int(res[0] or 0)
    return {
        "acts": acts,
        "daily": [{"date": d, **v} for d, v in sorted(daily.items())],
        "resolved": resolved_n,
        "avgResH": round(float(res[1]), 1) if res[1] is not None else None,
        "res24Pct": (round(float(res[2] or 0) * 100 / resolved_n)
                     if resolved_n else None),
        "openNow": open_now,
    }


@frappe.whitelist(methods=["POST"])
def create_ticket(subject, phone=None, order=None, category=None,
                  description=None, channel="manual", wa_phone=None):
    """New ticket. When `wa_phone` is set the conversation's unhandled inbox
    messages are marked handled (the inbox row turns into this ticket)."""
    _gate()
    subject = (subject or "").strip()
    if not subject:
        frappe.throw("A ticket needs a subject.")
    doc = frappe.get_doc({
        "doctype": "Issue",
        # Every board/report query filters this company; without it a ticket
        # inherits the Global Default and can vanish the moment it's created.
        "company": _CO,
        "subject": subject[:140],
        "description": (description or "").strip() or subject,
        "custom_phone": (phone or "").strip(),
        "custom_order": (order or "").strip(),
        "custom_category": (category or "").strip(),
        "custom_channel": channel if channel in ("whatsapp", "phone", "manual") else "manual",
        "custom_agent": frappe.session.user,
        "raised_by": frappe.session.user,
    })
    doc.flags.ignore_permissions = True
    doc.insert(ignore_permissions=True)
    doc.add_comment("Comment", f"CS: create — {subject[:80]} · by {frappe.session.user}")
    if wa_phone and _has_wa():
        # Only messages that existed when the agent converted — one arriving
        # mid-click must stay unread in the inbox.
        frappe.db.sql(
            """UPDATE `tabWhatsApp Message` SET custom_lp_handled = 1
               WHERE type = 'Incoming' AND `from` = %s AND creation <= %s
                 AND COALESCE(custom_lp_handled, 0) = 0""",
            (wa_phone, now_datetime()))
    frappe.db.commit()
    return {"ok": True, "ticket": doc.name}


@frappe.whitelist()
def wa_thread(phone, limit=40):
    """The full recent conversation — read before deciding ticket vs dismiss."""
    _gate()
    if not _has_wa():
        frappe.throw("WhatsApp inbox is not available on this site.")
    phone = (phone or "").strip()
    limit = min(max(int(limit or 40), 1), 100)
    rows = frappe.db.sql(
        """SELECT wm.type, wm.message, wm.content_type, wm.creation
           FROM `tabWhatsApp Message` wm
           WHERE wm.`from` = %(p)s OR wm.`to` = %(p)s
           ORDER BY wm.creation DESC LIMIT %(limit)s""",
        {"p": phone, "limit": limit}, as_dict=True)
    return {"phone": phone, "messages": [{
        "in": r.type == "Incoming",
        "text": (r.message or "")[:500],
        "kind": r.content_type or "text",
        "at": str(r.creation)[:16],
    } for r in reversed(rows)]}


@frappe.whitelist(methods=["POST"])
def wa_dismiss(phone):
    """The conversation needs no ticket (already answered / automation noise).
    Bounded to messages that already existed when the agent looked, and audited
    on the newest message — a dismissal used to swallow messages arriving
    mid-click and leave zero trace of who dismissed the conversation."""
    _gate()
    if not _has_wa():
        frappe.throw("WhatsApp inbox is not available on this site.")
    phone = (phone or "").strip()
    cutoff = now_datetime()
    last = frappe.db.get_value(
        "WhatsApp Message",
        {"type": "Incoming", "from": phone, "creation": ["<=", cutoff]},
        "name", order_by="creation desc")
    frappe.db.sql(
        """UPDATE `tabWhatsApp Message` SET custom_lp_handled = 1
           WHERE type = 'Incoming' AND `from` = %s
             AND creation <= %s
             AND COALESCE(custom_lp_handled, 0) = 0""", (phone, cutoff))
    if last:
        try:
            frappe.get_doc("WhatsApp Message", last).add_comment(
                "Comment", f"CS: dismissed conversation · by {frappe.session.user}")
        except Exception:
            pass
    frappe.db.commit()
    return {"ok": True}


@frappe.whitelist(methods=["POST"])
def act(name, action, note=None):
    """Ticket lifecycle: take / reply / hold / resolve / reopen."""
    _gate()
    name = (name or "").strip()
    note = (note or "").strip()
    if not frappe.db.exists("Issue", name):
        frappe.throw("Unknown ticket.")
    _t_co = frappe.db.get_value("Issue", name, "company")
    if _t_co and _t_co != _CO:
        # The board only lists this company; acting must match. Legacy
        # tickets with no company at all stay actionable.
        frappe.throw("Unknown ticket.")
    if action not in ("take", "reply", "hold", "resolve", "reopen"):
        frappe.throw("Unknown action.")
    if action in ("reply", "resolve") and not note:
        frappe.throw("This action needs a note (what was said / how it was fixed).")

    doc = frappe.get_doc("Issue", name)
    updates = {}
    # Ownership moves on `take`, or when an unowned ticket is picked up by
    # whoever acts on it first — not on every touch. Reassigning on `reply`
    # meant one colleague answering one message took the ticket out of the
    # owner's "mine" tab and moved the whole ticket's credit, and its
    # resolution time, onto themselves in the section report.
    owner_now = (doc.custom_agent or "").strip()
    if action == "take":
        # Taking an OWNED ticket transfers its whole credit and its
        # resolution-time record — admin/manager reassigns; an agent can only
        # take what nobody holds.
        if owner_now and owner_now != frappe.session.user and not _is_cs_admin():
            frappe.throw(f"Held by {owner_now} — ask a section admin to reassign.",
                         frappe.PermissionError)
        updates["custom_agent"] = frappe.session.user
    elif not owner_now:
        updates["custom_agent"] = frappe.session.user
    if action == "reply":
        updates["status"] = "Replied"
        if not doc.first_responded_on:
            updates["first_responded_on"] = now_datetime()
    elif action == "hold":
        updates["status"] = "On Hold"
    elif action == "resolve":
        updates["status"] = "Resolved"
        updates["resolution_date"] = now_datetime()
        if not doc.first_responded_on:
            updates["first_responded_on"] = now_datetime()
    elif action == "reopen":
        updates["status"] = "Open"
        # Reopening un-resolves it. Leaving the old stamp would keep the
        # ticket counted as resolved on the day it first closed.
        updates["resolution_date"] = None
    for k, v in updates.items():
        doc.db_set(k, v, update_modified=True)
    doc.add_comment("Comment",
                    f"CS: {action}" + (f" — {note}" if note else "")
                    + f" · by {frappe.session.user}")
    frappe.db.commit()
    return {"ok": True, "ticket": name, "action": action,
            "status": updates.get("status", doc.status)}


@frappe.whitelist()
def report(days=7):
    """CS-section report: per-agent volume, avg first-response and resolution
    hours, category mix, opened-vs-resolved per day."""
    _gate()
    if not _is_cs_admin():
        frappe.throw("Only the portal manager or a section admin can open the "
                     "section report.", frappe.PermissionError)
    # Resolution is dated by resolution_date, never by `modified`. Every
    # action calls db_set(update_modified=True), so `modified` is "last
    # touched", not "resolved": reopening and re-resolving a ticket on Friday
    # rewrote Tuesday's 24h resolution into 96h and moved it to Friday's bar,
    # though nothing about Tuesday's work changed. confirmation.report
    # documents the same trap. COALESCE to modified for rows resolved before
    # this stamp existed -- wrong for those, but it is what they have.
    days = min(max(int(days or 7), 1), 90)
    since = f"DATE_SUB(NOW(), INTERVAL {days} DAY)"

    agents = frappe.db.sql(
        f"""SELECT COALESCE(NULLIF(i.custom_agent, ''), '—') AS user,
                   COUNT(*) AS handled,
                   SUM(i.status IN ('Resolved', 'Closed')) AS resolved,
                   ROUND(AVG(CASE WHEN i.first_responded_on IS NOT NULL
                       THEN TIMESTAMPDIFF(MINUTE, i.creation, i.first_responded_on) END) / 60, 1)
                       AS avg_first_h,
                   ROUND(AVG(CASE WHEN i.status IN ('Resolved', 'Closed')
                       THEN TIMESTAMPDIFF(MINUTE, i.creation,
                            COALESCE(i.resolution_date, i.modified)) END) / 60, 1)
                       AS avg_reso_h
            FROM `tabIssue` i
            WHERE i.company = %(co)s AND i.creation >= {since}
            GROUP BY user ORDER BY handled DESC""", {"co": _CO}, as_dict=True)

    cats = frappe.db.sql(
        f"""SELECT COALESCE(NULLIF(custom_category, ''), '(none)') AS cat, COUNT(*) n
            FROM `tabIssue` WHERE company = %(co)s AND creation >= {since}
            GROUP BY cat ORDER BY n DESC LIMIT 12""", {"co": _CO}, as_dict=True)

    funnel = frappe.db.sql(
        f"""SELECT d, SUM(opened) opened, SUM(resolved) resolved FROM (
              SELECT DATE(creation) d, 1 opened, 0 resolved FROM `tabIssue`
                WHERE company = %(co)s AND creation >= {since}
              UNION ALL
              SELECT DATE(COALESCE(resolution_date, modified)) d, 0 opened, 1 resolved
                FROM `tabIssue`
                WHERE company = %(co)s AND status IN ('Resolved', 'Closed')
                  AND COALESCE(resolution_date, modified) >= {since}
            ) x GROUP BY d ORDER BY d""", {"co": _CO}, as_dict=True)

    return {
        "days": days,
        "agents": [{
            "agent": a.user.split("@")[0], "user": a.user,
            "handled": int(a.handled or 0), "resolved": int(a.resolved or 0),
            "avgFirstH": float(a.avg_first_h or 0), "avgResoH": float(a.avg_reso_h or 0),
            "resolveRate": round(int(a.resolved or 0) * 100.0 / max(1, int(a.handled or 0)), 1),
        } for a in agents],
        "categories": [{"category": c.cat, "n": int(c.n or 0)} for c in cats],
        "funnel": [{"date": str(f.d), "opened": int(f.opened or 0),
                    "resolved": int(f.resolved or 0)} for f in funnel],
    }
