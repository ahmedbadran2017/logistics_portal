"""Contact Center — the manager's one-glance view across the three lanes.

Queues, today's decisions, SLA breaches and the cross-lane leaderboard in a
single call. Gated to the portal manager and the sections' own admins (a team
lead follows her floor without portal-manager powers).
"""

import frappe
from frappe.utils import now_datetime
from logistics_portal.api import kv


def _gate():
    from logistics_portal.api.auth import resolve_role
    if resolve_role(frappe.session.user) == "manager":
        return
    from logistics_portal.api.confirmation import _is_cf_admin
    from logistics_portal.api.rescue import _is_rs_admin
    from logistics_portal.api.tickets import _is_cs_admin
    if _is_cf_admin() or _is_rs_admin() or _is_cs_admin():
        return
    frappe.throw("The Contact Center overview is for the portal manager or a "
                 "section admin.", frappe.PermissionError)


def _today_by_prefix(prefix, doctypes=("Sales Order",)):
    """Today's decision tallies from the Comment trail: {action: n, ...}.

    "Today" is the FLOOR's day (api/clock): on the site's Istanbul clock the
    date rolls at 22:00 Moroccan time, and every tally in this lane zeroed
    itself two hours before the evening shift ended.
    """
    from logistics_portal.api import clock as _clock
    _d0, _d1 = _clock.day_bounds(_clock.floor_today())
    out = {}
    for r in frappe.db.sql(
            """SELECT c.content, COUNT(*) n FROM `tabComment` c
               WHERE c.reference_doctype IN %(dts)s
                 AND c.creation >= %(since)s AND c.creation < %(until)s
                 AND c.content LIKE %(pfx)s
               GROUP BY c.content""",
            {"dts": tuple(doctypes), "since": _d0, "until": _d1,
             "pfx": prefix + ": %"}, as_dict=True):
        action = (r.content.split(": ", 1)[1] or "").split(" ", 1)[0].strip("()—-→ ")
        out[action] = out.get(action, 0) + int(r.n or 0)
    return out


# ── Bonus system ─────────────────────────────────────────────────────────
# Points per unit of work, straight from the trail the work itself writes.
# Bulk actions never score, so mass triage can't farm points.
#
# Two GROUPS, because comparing a picker to a confirmation agent is comparing
# nothing: the floor moves thousands of orders a month, the contact centre
# makes tens of decisions a day. Each group has its own target and its own
# board; a manager can look at either.
#   cc     contact centre — confirmation / rescue / tickets decisions
#   floor  picking — distinct orders on submitted pick lists
# Packing/dispatch have no per-person attribution in the data (the label's
# custom_allocated_to holds the CONFIRMATION agent, not the packer), so they
# get no scheme rather than a scheme of zeros.
_BONUS_KEY = "lp_bonus_settings"
# The scheme went live for September 2026. Months before it are not history —
# they are the era the corrected basis can't fully reconstruct and nobody was
# playing by these rules; showing them would put unearned zeros and unearned
# heroes on the same board. Every month FROM here on stays browsable forever.
SCHEME_START = "2026-09"
# The first PAID month, per board (Ahmed 2026-09-30). The contact centre was
# measured AND priced from the scheme's start and is paid for September. The
# floor and the ship lane are paid from October: September was their trial —
# points stay visible so people can see how the scheme reads their work, but
# nothing before this month is priced. A single site-wide date first erased
# September's money from the one team that is owed it.
PAY_START = {"cc": "2026-09", "floor": "2026-10", "ship": "2026-10"}
GROUPS = ("cc", "floor", "ship")
# The rescue lane had no board at all: bonus_group_for("tracking") returned
# None, so the two agents who made 89% of its decisions opened the Bonus page
# and read "not available". Measured 2026-09-30 over their first five weeks --
# 1,565 and 796 actions each — against a scoring table that priced three of
# their action types and none of the rest.
# Dispatchers, packers and returns are floor too: the approved floor month
# pays them (October: Mouakkal and Asmaa dispatch, Hamza runs returns), and
# without a group they could never open the month they were paid for.
_ROLE_GROUP = {"confirmation": "cc", "picker": "floor", "dispatcher": "floor",
               "packer": "floor", "returns": "floor",
               "tracking": "ship", "cs": "ship"}
# What a point is WORTH. The old handoff design paid money and gated it on
# quality — a much better idea than bare points, so it comes back here, wired
# to real numbers. Every figure below is a default for the manager to tune in
# Settings; none of it is a business decision this code gets to make.
#
# Calibrated against production, not invented:
#   floor  top picker moves ~3,124 orders/month -> 0.4 MAD each = ~1,250 MAD
#   cc     a busy agent works ~2,000 orders/month -> 0.5 MAD each = ~1,000 MAD
#   kicker the floor's real same-day rate is 41%, so the old design's 90% team
#          target could never once have paid out. 55% is a reachable stretch.
_MONEY_DEFAULTS = {
    "on": 0,                  # off until the manager sets the numbers
    "currency": "MAD",
    # cc re-priced 2026-09-09 against the CORRECTED board (both trails +
    # confirmed-by-me outcome): the best complete month is ~335 points, the
    # median regular ~200. At 4.0 the top lands ~1,340 MAD under the 1,500
    # cap and the middle ~800. The old 1.0 was priced on a basis that scored
    # 2% of the work.
    "perPoint": {"cc": 4.0, "floor": 4.0, "ship": 0.0},   # MAD per point earned
    "monthlyCap": {"cc": 1500, "floor": 1500, "ship": 0},
    # Quality gate: no payout above the base until the agent clears it.
    # cc is gated on DELIVERY rate (see _quality_pct) — of what the agent
    # confirmed and shipped, what actually stuck. Confirm rate would reward
    # the opposite: confirm everything and score 100%.
    # floor has NO honest per-person quality signal yet (same-day measures the
    # dispatcher's list timing, not the picker's work), so it stays off.
    "gateOn": {"cc": 1, "floor": 0, "ship": 0},
    # Re-measured 2026-09-09 on the corrected per-agent basis: real delivery
    # rates run 46-85%, the working regulars 60-71%. A 60 gate would fail an
    # agent sitting exactly on the busiest cohort's floor; 55 sits under every
    # regular with margin while still refusing carelessness.
    "gatePct": {"cc": 55, "floor": 0, "ship": 0},
    # Streak: +N% per 5 consecutive working days, capped.
    "streakStepPct": 10,
    "streakCapPct": 30,
    # Team kicker: every member of the group gets this if the floor's same-day
    # rate clears the target. Collective, so the team pulls together.
    "kickerOn": 0,
    "kickerAmount": 120,
    "kickerTargetPct": 55,
    "weeklyTop": [200, 100, 50],
}

_BONUS_DEFAULTS = {
    # cc re-priced 2026-09-09: 1200 was calibrated against the broken basis
    # (portal trail only + allocated outcome). On the corrected board the best
    # COMPLETE month anyone has produced is ~335 points — so 1200 was a bar
    # nobody could ever reach, and the hero card read "0% of target" forever.
    # 250 is just under the best real month: reachable by the strongest,
    # aspirational for the middle.
    # ship has NO target yet, and 0 is the honest placeholder rather than a
    # guess: its weights are priced on a complete month the way cc's were
    # priced on June, and this lane's shape changed fivefold in its last two
    # weeks (421 actions to 2,325). A target invented before that month is a
    # bar set against a learning curve.
    "targets": {"cc": 250, "floor": 300, "ship": 0},
    "money": dict(_MONEY_DEFAULTS),
    # Weights, priced against a real completed month (June): the top agent
    # lands near the cap and the rest spread out beneath. The first cut of
    # these was ~13x too generous — every single agent hit the 1,500 cap,
    # including the one delivering 50.4%, and a cap everybody reaches is not a
    # cap, it is a salary. One point ≈ one MAD at the default perPoint.
    "points": {
        # The work. Cancels earn NOTHING by decision (Ahmed 2026-09-09): a
        # cancel is sometimes the right call, but paying for it — even 0.05 —
        # buys end-of-day sweeps, and this team demonstrably sweeps (416
        # cancels in one measured minute). Right calls that kill an order are
        # their own reward: they protect the delivery rate the gate reads.
        # cf.onhold is GONE, not zero: the state itself was retired, and a
        # key absent from this table is invisible to the board, the receipt
        # and the recipe alike — stored settings merge over these keys, so
        # deleting it here deletes it everywhere.
        "cf.confirm": 0.1, "cf.cancel": 0.0, "cf.duplicate": 0.05,
        # dna/followup pay NOTHING (Ahmed 2026-09-10) — and deliberately not
        # a NEGATIVE either: these are log entries the agent writes with
        # their own hand, and taxing the log teaches people to stop keeping
        # it — unrecorded no-answers get no retry timer and the queue goes
        # dark. Measured before zeroing: the top agent's 242 no-answers were
        # 5.5% of her points, logged at a human pace (max 3/minute), and 46%
        # of those orders later CONVERTED — the follow-through the log
        # exists to drive.
        "cf.dna": 0.0, "cf.followup": 0.0,
        # The rescue lane, re-priced 2026-09-30 onto its OUTCOMES.
        #
        # These paid for the click: redeliver 0.5 whether or not the parcel
        # ever arrived, and returnreq 0.1 for giving up — which was the
        # commonest action on the board, 1,195 of them, and 53% of the top
        # agent's points. The lane's own delivered/failed ledger did not
        # exist when they were set. It does now, so the money moves to it,
        # exactly as cf.confirm 0.1 / cf.delivered 0.4 / cf.returned -0.2
        # already do on the confirmation side.
        "rs.redeliver": 0.1, "rs.reship": 0.1,
        # Giving up is often the RIGHT call and must cost nothing, but it
        # must not pay either: at 0.1 it bought end-of-day sweeps, which is
        # the same trap cf.cancel was zeroed for.
        "rs.returnreq": 0.0, "rs.dna": 0.0, "rs.cancel": 0.0, "rs.resolve": 0.1,
        # THE OUTCOMES, all four written by the carrier or by our own
        # receiving dock — never by the agent, so none of them can be typed
        # into existence.
        "rs.landed": 0.4,          # the promise held: the parcel arrived
        "rs.failed_again": -0.2,   # it broke: the carrier failed a second time
        "rs.recovered": 0.15,      # a requested return reached our shelves
        "rs.never_came_back": 0.0, # the carrier lost it — not the agent's fault
        # The customer cancelled after we promised a redelivery. It ends the
        # promise, so it must leave the Watching list, but it is neither a
        # failure of the call nor a win: zero, on purpose, not by omission.
        "rs.cancelled": 0.0,
        # The corrections that stop a delivery failing in the first place.
        # 761 city fixes and 1,003 address fixes in three weeks scored
        # nothing at all, on either board — including 1,002 made by
        # confirmation agents who DO have one.
        "city.fix": 0.1, "contact.fix": 0.1,
        "cs.resolve": 0.3, "cs.reply": 0.05, "cs.create": 0.05,
        "cs.take": 0.02, "cs.hold": 0.0, "cs.reopen": 0.0,
        # THE OUTCOME. A confirm is a promise; a delivered parcel is the money.
        # Paying most of the reward here aligns the agent by construction:
        # confirm carelessly and the parcel comes back — no point. Cancel
        # carelessly and no parcel ships — no point. The only way to earn is
        # orders that actually arrive. Measured on 90 days of live data, agents
        # range from 71.0% delivered to 58.1% on comparable volumes and basket
        # sizes — a 13-point spread worth real money.
        # Credited in the month the parcel LANDED, not the month of the call:
        # that is when the cash arrived.
        # Four times a confirm: the outcome is what the company is buying.
        "cf.delivered": 0.4,
        # THE NEGATIVE (Ahmed 2026-09-10): a parcel that bounced from an
        # order you confirmed COSTS points. This is the one penalty that
        # cannot be gamed, because the carrier writes it, not the agent —
        # every penalty on a logged action just teaches people to stop
        # logging. Half the delivered rate, so the net outcome of a careless
        # confirm is firmly negative while one bad parcel never erases two
        # good ones. The earlier fear — "fining returns pushes agents to
        # cancel anything doubtful" — is defused by cancel itself paying
        # zero: when in doubt, a cancel now costs nothing and a forced
        # confirm risks -0.2.
        "cf.returned": -0.2,
        # Floor: the live top picker moves ~3,100 orders a month.
        "pick.picked": 0.1,
    },
}


def _portal_gate():
    from logistics_portal.api.auth import resolve_role
    role = resolve_role(frappe.session.user)
    if not role:
        frappe.throw("Not authorized.", frappe.PermissionError)
    return role


def bonus_group_for(role):
    """Which board this role competes on — None if their work isn't scorable."""
    if role == "manager":
        return "cc"
    return _ROLE_GROUP.get(role)


def _bonus_settings():
    import json as _json
    raw = frappe.db.get_default(_BONUS_KEY)
    out = {"targets": dict(_BONUS_DEFAULTS["targets"]),
           "points": dict(_BONUS_DEFAULTS["points"]),
           # Deep: the nested perPoint/monthlyCap dicts were the module's own,
           # so a save that wrote into them changed the defaults of that worker.
           "money": _json.loads(_json.dumps(_MONEY_DEFAULTS))}
    if raw:
        try:
            saved = _json.loads(raw)
            if isinstance(saved, dict):
                # Pre-groups schemes stored one flat monthlyTarget.
                if "monthlyTarget" in saved:
                    out["targets"]["cc"] = int(saved["monthlyTarget"])
                if isinstance(saved.get("targets"), dict):
                    for g in GROUPS:
                        if g in saved["targets"]:
                            out["targets"][g] = int(saved["targets"][g])
                if isinstance(saved.get("points"), dict):
                    for k in out["points"]:
                        if k in saved["points"]:
                            out["points"][k] = float(saved["points"][k])
                if isinstance(saved.get("money"), dict):
                    m = saved["money"]
                    for k, v in _MONEY_DEFAULTS.items():
                        if k not in m:
                            continue
                        if isinstance(v, dict):
                            out["money"][k] = {g: m[k].get(g, v[g]) for g in v}
                        else:
                            out["money"][k] = m[k]
        except Exception:
            pass
    return out


# The rescue weights that were re-priced from the click to the outcome on
# 2026-09-30, mapped OLD -> NEW. Settings saved before that date carry the old
# numbers, and saved settings override these defaults key by key — so on
# production the lane was being scored on a mix: the old click prices (a
# redeliver 0.5, giving up 0.1) PLUS the new outcome prices (landed 0.4). A
# redeliver that landed was paid twice, and "Request return" kept paying.
_RESCUE_REPRICE = {"rs.redeliver": (0.5, 0.1), "rs.reship": (0.5, 0.1),
                   "rs.returnreq": (0.1, 0.0)}


def reprice_stale_rescue_weights():
    """after_migrate: carry stored settings onto the re-priced rescue weights.

    Touches a key only while it still holds its OLD default exactly. A value a
    manager set deliberately — anything else — is theirs and is left alone.
    Idempotent: once corrected, nothing matches and nothing is written."""
    import json as _json
    try:
        raw = frappe.db.get_default(_BONUS_KEY)
        if not raw:
            return
        saved = _json.loads(raw)
        pts = saved.get("points") if isinstance(saved, dict) else None
        if not isinstance(pts, dict):
            return
        changed = []
        for k, (old, new) in _RESCUE_REPRICE.items():
            if k in pts and abs(float(pts[k]) - old) < 1e-9:
                pts[k] = new
                changed.append(f"{k} {old}->{new}")
        if changed:
            kv.set_default(_BONUS_KEY, _json.dumps(saved))
            frappe.db.commit()
            frappe.logger().info("bonus: re-priced stale rescue weights: "
                                 + ", ".join(changed))
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000],
                         "contact_center.reprice_stale_rescue_weights")


@frappe.whitelist()
def bonus_settings():
    role = _portal_gate()
    return {**_bonus_settings(), "canEdit": _scheme_editor(),
            "group": bonus_group_for(role), "groups": list(GROUPS)}


# Who may change what the bonus pays. A named list, not the "manager" role:
# 18 enabled users resolved to manager on 2026-11-06, four of them floor
# workers whose own pay this scheme sets (Ahmed: "me and Khadija only").
_SCHEME_EDITORS = {"Administrator", "ahmed@justyol.com", "khadija@justyol.com"}


def _scheme_editor(user=None):
    return (user or frappe.session.user) in _SCHEME_EDITORS


@frappe.whitelist(methods=["POST"])
def save_bonus_settings(settings=None):
    import json as _json
    if not _scheme_editor():
        frappe.throw("Only Ahmed and Khadija can change the bonus scheme.",
                     frappe.PermissionError)
    if isinstance(settings, str):
        settings = _json.loads(settings)
    settings = settings or {}
    out = _bonus_settings()
    if isinstance(settings.get("targets"), dict):
        for g in GROUPS:
            if g in settings["targets"]:
                v = int(settings["targets"][g])
                # 0 is "no target yet" -- the ship lane's default. Refusing it
                # made every save of the page fail, since the page posts back
                # what it was given.
                if not (0 <= v <= 100000):
                    frappe.throw(f"{g} target must be between 0 and 100000.")
                out["targets"][g] = v
    if isinstance(settings.get("points"), dict):
        for k in out["points"]:
            if k in settings["points"]:
                v = float(settings["points"][k])
                # Only the carrier-written outcome may go negative; a stray
                # minus on any hand-logged action would quietly teach the
                # team to stop logging (see the points table).
                # rs.failed_again is the other one: it ships at -0.2, and
                # refusing a minus there failed every save of the page.
                lo = -100 if (k == "cf.returned"
                              or float(_BONUS_DEFAULTS["points"].get(k) or 0) < 0) else 0
                if not (lo <= v <= 100):
                    frappe.throw(f"{k}: points must be between {lo} and 100.")
                out["points"][k] = v
    if isinstance(settings.get("money"), dict):
        m = settings["money"]
        mo = out["money"]
        for flag in ("on", "kickerOn"):
            if flag in m:
                mo[flag] = 1 if m[flag] else 0
        for grp_key, lo, hi in (("perPoint", 0, 1000), ("monthlyCap", 0, 100000),
                                ("gatePct", 0, 100)):
            if isinstance(m.get(grp_key), dict):
                for g in GROUPS:
                    if g in m[grp_key]:
                        v = float(m[grp_key][g])
                        if not (lo <= v <= hi):
                            frappe.throw(f"{grp_key}.{g} must be between {lo} and {hi}.")
                        mo[grp_key][g] = v
        if isinstance(m.get("gateOn"), dict):
            for g in GROUPS:
                if g in m["gateOn"]:
                    mo["gateOn"][g] = 1 if m["gateOn"][g] else 0
        for k, lo, hi in (("streakStepPct", 0, 50), ("streakCapPct", 0, 200),
                          ("kickerAmount", 0, 10000), ("kickerTargetPct", 0, 100)):
            if k in m:
                v = float(m[k])
                if not (lo <= v <= hi):
                    frappe.throw(f"{k} must be between {lo} and {hi}.")
                mo[k] = v
        if isinstance(m.get("weeklyTop"), list):
            mo["weeklyTop"] = [max(0, float(x)) for x in m["weeklyTop"][:3]]
    kv.set_default(_BONUS_KEY, _json.dumps(out))
    frappe.db.commit()
    return {"ok": True, **out}


# Boards that list only the people whose ROLE belongs to them (Ahmed
# 2026-09-30). A board is built from the action trail, and the trail does not
# care who you are: September's contact-centre board carried two tracking
# agents, four CS agents and two managers alongside the three confirmation
# agents, all priced. Those people are paid on another board — or none — and
# their own Bonus page says so, so the manager paying from this one must not
# see an amount beside their name. The floor is not locked yet: two of its
# busiest pickers hold the manager role, and that is still Ahmed's call.
_ROLE_LOCKED = {"cc"}


# ── Manual approval before a board shows to its own team ─────────────────
#
# Ahmed, 2026-11-02: the floor's October — its first paid month — is reviewed
# and approved by hand before anyone on the floor sees a number. Measured that
# day: 755 picked orders credited to someone other than the scanner (338 of
# them Mohamed's under Anass Mouakkal's name), and the board pays picking only
# while sorting, the manifest, packing, receiving and stock moves earn nothing
# (Reda: 3,056 parcels manifested, 805 receipts, 968 moves -> 0 MAD).
#
# Until a month is approved its board, points and amounts are withheld from
# everyone but the approvers. Approvers are a named list, NOT a role: the
# portal "manager" role is held by Chaimaa, Reda, Anass Karrassi and others on
# the floor, and System Manager by 17 users that day — Anass Karrassi and
# three CC agents among them. Either would let someone approve their own pay.
# The approved amounts are final — they replace the computed ones on the
# page, people the board missed included.
_NEEDS_APPROVAL = {"floor"}
_APPROVAL_KEY = "lp_bonus_approval:{group}:{month}"
# Khadija reviews the floor's month (Ahmed, 2026-11-02).
_APPROVERS = {"Administrator", "ahmed@justyol.com", "khadija@justyol.com"}


def _approver(user=None):
    """Ahmed and Khadija, nobody else (Ahmed, 2026-11-06: "lock it to me and
    Khadija, block anyone else"). The `lp_bonus_approvers` default that could
    extend this was empty on prod and is no longer read."""
    return (user or frappe.session.user) in _APPROVERS


def _approval(group, month):
    import json as _json
    raw = frappe.db.get_default(_APPROVAL_KEY.format(group=group, month=month))
    try:
        v = _json.loads(raw) if raw else None
        return v if isinstance(v, dict) else None
    except Exception:
        return None


def _withheld(group, month, user=None):
    """True while this board's month must stay hidden from `user`."""
    if group not in _NEEDS_APPROVAL or month < PAY_START.get(group, "2026-10"):
        return False
    if _approver(user):
        return False
    a = _approval(group, month)
    return not (a and a.get("state") == "approved")


@frappe.whitelist(methods=["POST"])
def set_bonus_approval(group, month, amounts=None, note="", state="approved"):
    """Save the reviewed amounts for one board's month, as a draft or
    approved (which publishes them to the team). Approvers only."""
    import json as _json
    import re as _re
    if not _approver():
        frappe.throw("Only a bonus approver can approve bonuses.", frappe.PermissionError)
    if group not in _NEEDS_APPROVAL or not _re.match(r"^\d{4}-\d{2}$", month or ""):
        frappe.throw("Nothing to approve for this board.")
    if state not in ("draft", "approved"):
        frappe.throw("Unknown state.")
    amounts = _json.loads(amounts) if isinstance(amounts, str) else (amounts or {})
    clean = {}
    for u, v in amounts.items():
        if not u or not frappe.db.exists("User", u):
            continue
        clean[u] = max(0, round(float(v or 0)))
    # The approver may appear on the board (Ahmed, October: one pick list,
    # 0.1 points) — only a non-zero amount to themselves is refused.
    if clean.get(frappe.session.user, 0) > 0:
        frappe.throw("You cannot approve a month that pays you — ask another approver.")
    s = _bonus_settings()
    board = _priced_board(group, month, s)
    system = {a["user"]: (a.get("pay") or {}).get("total") for a in board}
    pool = sum(v or 0 for v in system.values())
    raw_cap = (s["money"].get("monthlyCap") or {}).get(group)
    cap = float(raw_cap) if raw_cap is not None and str(raw_cap) != "" else None
    prev = _approval(group, month) or {}
    suggestion = (prev.get("suggestion") if prev.get("state") == "approved"
                  else _floor_worktime(month, pool, cap))
    rec = {"state": state, "amounts": clean, "note": (note or "")[:1000],
           "by": frappe.session.user, "at": str(now_datetime())[:19], "system": system,
           "suggestion": suggestion,
           "total": sum(clean.values())}
    kv.set_default(_APPROVAL_KEY.format(group=group, month=month), _json.dumps(rec))
    frappe.get_doc({"doctype": "Comment", "comment_type": "Info", "reference_doctype": "User",
                    "reference_name": frappe.session.user,
                    "content": f"Bonus {group} {month} {state}: {len(clean)} people, "
                               f"{rec['total']} MAD"}).insert(ignore_permissions=True)
    frappe.db.commit()
    return {"ok": True, **rec}


@frappe.whitelist(methods=["POST"])
def reopen_bonus_approval(group, month):
    """Take an approved month back to draft: the team stops seeing it."""
    import json as _json
    if not _approver():
        frappe.throw("Only a bonus approver can reopen bonuses.", frappe.PermissionError)
    a = _approval(group, month) or {}
    a["state"] = "draft"
    a["reopenedBy"] = frappe.session.user
    a["reopenedAt"] = str(now_datetime())[:19]
    kv.set_default(_APPROVAL_KEY.format(group=group, month=month), _json.dumps(a))
    frappe.db.commit()
    return {"ok": True, **a}


# Seconds of standard work per task, measured on the floor's own scan gaps
# (trimmed mean of in-session gaps <= 3 min; pick/sort/manifest on 10-30 Sep,
# pack/move/receipt on October). A shelf visit is one (pick list, item) pair.
_FLOOR_STD_SEC = {"visit": 33.3, "unit": 0.8, "sort": 12.0, "manifest": 9.7,
                  "pack": 8.7, "move": 69.1, "receipt": 73.2}


def _floor_worktime(month, pool, cap=None):
    """The approver's suggestion for a floor month: everyone's standard hours
    across ALL floor work — picking, sorting, the manifest, packing, stock
    moves, receipts — sharing the computed pool in proportion. Budget-neutral:
    it moves the same money, it does not add any.

    The board pays picking only (Pick List assignment), so in October Reda —
    3,056 parcels manifested, 968 moves, 805 receipts — scored 0, while picking
    paid 0.4 MAD an order whatever else the picker did. Only people with a
    logistics role count; desk users who post a receipt are not the floor."""
    start = f"{month}-01"
    per = {}

    def row(u):
        return per.setdefault(u, {"visit": 0, "unit": 0, "sort": 0, "manifest": 0,
                                  "pack": 0, "move": 0, "receipt": 0})
    win = "creation >= %(s)s AND creation < DATE_ADD(%(s)s, INTERVAL 1 MONTH)"
    for r in frappe.db.sql(
            f"""SELECT owner u, COUNT(DISTINCT pick_list, item_code) v, COUNT(*) n
                FROM `tabLP Scan Event` WHERE station = 'pick' AND {win}
                GROUP BY owner""", {"s": start}, as_dict=True):
        row(r.u)["visit"] = int(r.v or 0)
        row(r.u)["unit"] = max(int(r.n or 0) - int(r.v or 0), 0)
    for r in frappe.db.sql(
            f"""SELECT owner u, SUM(station = 'sort') so,
                       COUNT(DISTINCT CASE WHEN station = 'manifest' THEN sales_order END) m,
                       SUM(station = 'pack' AND IFNULL(item_code, '') <> '') pk
                FROM `tabLP Scan Event`
                WHERE station IN ('sort', 'manifest', 'pack') AND {win}
                GROUP BY owner""", {"s": start}, as_dict=True):
        p = row(r.u)
        p["sort"], p["manifest"], p["pack"] = int(r.so or 0), int(r.m or 0), int(r.pk or 0)
    pwin = "posting_date >= %(s)s AND posting_date < DATE_ADD(%(s)s, INTERVAL 1 MONTH)"
    for r in frappe.db.sql(
            f"""SELECT owner u, COUNT(*) n FROM `tabStock Entry`
                WHERE docstatus = 1 AND purpose = 'Material Transfer' AND {pwin}
                GROUP BY owner""", {"s": start}, as_dict=True):
        row(r.u)["move"] = int(r.n or 0)
    for r in frappe.db.sql(
            f"""SELECT owner u, COUNT(*) n FROM `tabPurchase Receipt`
                WHERE docstatus = 1 AND company = 'Justyol Morocco' AND {pwin}
                GROUP BY owner""", {"s": start}, as_dict=True):
        row(r.u)["receipt"] = int(r.n or 0)
    if not per:
        return {}
    floor = {r.name: r.full_name for r in frappe.db.sql(
        """SELECT name, full_name FROM `tabUser` WHERE name IN %(u)s
           AND IFNULL(custom_logistics_role, '') <> ''""", {"u": tuple(per)}, as_dict=True)}
    hours = {u: sum(p[k] * _FLOOR_STD_SEC[k] for k in p) / 3600
             for u, p in per.items() if u in floor}
    total_h = sum(hours.values())
    rate = (float(pool or 0) / total_h) if total_h else 0
    out = {}
    for u, h in hours.items():
        amt = round(h * rate)
        if cap is not None and amt > cap:
            amt = round(cap)
        out[u] = {"agent": floor[u] or u.split("@")[0], "hours": round(h, 1),
                  "amount": amt, "work": per[u]}
    return {"rate": round(rate, 1), "hours": round(total_h, 1), "people": out}


def _priced_board(group, month, s):
    """The board with the scheme's computed pay on each row (no approval)."""
    agents = _board(group, month, s["points"])
    money = s["money"]
    priced = float((money.get("perPoint") or {}).get(group) or 0) > 0
    if money["on"] and month >= PAY_START.get(group, "2026-10") and priced:
        for a in agents:
            a["pay"] = _payout(a, group, s, month, False)
    return agents


def _board(group, month, pts):
    """The board for `group`, limited to its own role where that is the rule.
    The filter runs AFTER the cache, so a role change shows at once instead of
    after the cached board expires — and costs one role lookup per row."""
    rows = _board_raw(group, month, pts)
    if group not in _ROLE_LOCKED:
        return rows
    from logistics_portal.api.auth import resolve_role
    return [r for r in rows if _ROLE_GROUP.get(resolve_role(r.get("user"))) == group]


def _board_raw(group, month, pts):
    """Cached board. The uncached board is 3 full-month tabComment GROUP BYs
    plus a month-wide SO/DNI/DN join, and it is recomputed by the confirmation
    board and My Performance on EVERY load just to read one agent's row. The
    numbers move at the speed of a phone call, so 120s of staleness is free.
    Keyed on the points too: change a weight in settings and the board is new.
    """
    import hashlib
    import json as _json
    # md5, not hash(): python string hashing is salted per process, so every
    # gunicorn/RQ worker wrote its own key and the 120s cache mostly missed.
    key = "lp_bonus_board:" + group + ":" + month + ":" + hashlib.md5(
        _json.dumps(pts, sort_keys=True).encode()).hexdigest()[:12]
    cache = frappe.cache()
    hit = cache.get_value(key)
    if hit is not None:
        try:
            return _json.loads(hit)
        except Exception:
            pass
    rows = {"cc": _cc_board, "ship": _ship_board}.get(group, _floor_board)(month, pts)
    try:
        # 900s, not 120: the warmer below recomputes every 10 minutes, so a
        # TTL longer than the warm interval means no human ever pays the cold
        # price — 120s guaranteed the opposite, a cold hit every two minutes.
        cache.set_value(key, _json.dumps(rows), expires_in_sec=900)
    except Exception:
        pass
    return rows


# The status a decision LANDED on -> the action that was taken. The Desk
# writes no comment, so this is the only way to read desk work.
_ST_TO_ACTION = {"Confirmed": "confirm", "Cancelled": "cancel",
                 "Did not Answer": "dna", "Follow Up": "followup",
                 "On Hold": "onhold", "Duplicated": "duplicate"}


def _desk_confirmation_work(month):
    """{(user, order, action)} taken in the DESK this month.

    The board used to read the `Confirmation: …` comment trail alone. That
    trail is written by the portal's act() and by nothing else, while the Desk
    writes a Version row and no comment — the two are disjoint (verified: 0 of
    39 portal decisions in a day also left a Version row). Measured for
    2026-09: 49 actions in the comment trail against 2,132 in the Version
    trail, so the board was scoring **2%** of the lane's work. Five of the
    eight agents scored exactly zero, including the two who had made 763 and
    735 decisions. Turning money on against that would have paid the person
    who did least the most.

    Same de-duplication as the comment side — one point per (agent, order,
    action), so a status flipped back and forth cannot farm points.
    """
    import json as _j
    from logistics_portal.api.confirmation import _AUTOMATION_USERS, _CO
    # Cached, because THREE things read it and the raw read is the single
    # heaviest piece of this lane: a full month of Version rows parsed in
    # Python — measured 7.0s. Uncached, every receipt expansion on the Bonus
    # page cost 6.8s, the bonus board's 120s cache expiry handed some agent a
    # 7s confirmation-board load every two minutes, and the recipe explainer
    # paid it again. The set only grows at the speed of the team's decisions,
    # so ten minutes of staleness costs a point or two of display, not money
    # — month-end payout math always lands long after the cache has turned.
    _ck = "lp_desk_cf_work:" + month
    _hit = frappe.cache().get_value(_ck)
    if _hit:
        try:
            return {(a, b, c) for a, b, c in _j.loads(_hit)}
        except Exception:
            pass
    out = set()
    for r in frappe.db.sql(
            """SELECT v.owner u, v.docname, v.data FROM `tabVersion` v
               JOIN `tabSales Order` so ON so.name = v.docname
               WHERE v.ref_doctype = 'Sales Order' AND so.company = %(co)s
                 AND v.creation >= %(start)s
                 AND v.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
                 AND v.data LIKE '%%custom_sales_status%%'""",
            {"co": _CO, "start": f"{month}-01 00:00:00"}, as_dict=True):
        if r.u in _AUTOMATION_USERS:
            continue
        try:
            changed = _j.loads(r.data or "{}").get("changed") or []
        except Exception:
            continue
        for f in changed:
            if f and f[0] == "custom_sales_status" and _ST_TO_ACTION.get(f[2]):
                out.add((r.u, r.docname, _ST_TO_ACTION[f[2]]))
    try:
        frappe.cache().set_value(_ck, _j.dumps([list(x) for x in out]),
                                 expires_in_sec=600)
    except Exception:
        pass
    return out


# ── Outcomes by the month they HAPPENED (Ahmed, 2026-11-06) ──────────────
#
# Until October a delivery was credited by the month its parcel SHIPPED,
# read at its CURRENT status, and only for orders confirmed in that same
# month. So an order confirmed on the 31st and shipped on the 1st scored in
# neither month (174 October parcels), and a closed month kept moving as
# late parcels landed (364 of October's after it closed).
#
# From November an outcome is credited in the month it happened:
#   delivered   the month of the delivery (Sales Order custom_delivered_at,
#               present on 6,929 of 6,929 October deliveries)
#   returned    the month it came back (its first return note), or 30 days
#               after shipping if it never did -- charged once, whichever
#               comes first
# to whoever last confirmed the order, by time, whenever they confirmed it.
# Only parcels shipped from OUTCOME_FROM: an October parcel delivered in
# November was already counted on October's board, and stays there.
OUTCOME_FROM = "2026-11"
_RETURN_CHARGE_D = 30


def _cc_outcomes(month):
    """[(order, kind)] -- kind 'd' delivered or 'f' returned -- one per
    parcel whose outcome happened in `month`. Measured 0.6 s for a month."""
    start = f"{month}-01"
    args = {"s": start, "frm": f"{OUTCOME_FROM}-01", "co": "Justyol Morocco",
            "g": _RETURN_CHARGE_D}
    out = [(r[0], "d") for r in frappe.db.sql(
        """SELECT MIN(dni.against_sales_order)
           FROM `tabDelivery Note` dn
           JOIN `tabDelivery Note Item` dni ON dni.parent = dn.name
           JOIN `tabSales Order` so ON so.name = dni.against_sales_order
           WHERE dn.docstatus = 1 AND dn.is_return = 0 AND dn.company = %(co)s
             AND dn.posting_date >= %(frm)s
             AND dn.custom_track_shipment_status = 'Delivered'
             AND so.custom_delivered_at >= %(s)s
             AND so.custom_delivered_at < DATE_ADD(%(s)s, INTERVAL 1 MONTH)
           GROUP BY dn.name""", args)]
    out += [(r[0], "f") for r in frappe.db.sql(
        """SELECT x.so FROM (
             SELECT MIN(dni.against_sales_order) so,
                    dn.custom_track_shipment_status st,
                    LEAST(COALESCE(
                        (SELECT MIN(r.posting_date) FROM `tabDelivery Note` r
                          WHERE r.is_return = 1 AND r.docstatus = 1
                            AND r.return_against = dn.name),
                        DATE_ADD(dn.posting_date, INTERVAL %(g)s DAY)),
                      DATE_ADD(dn.posting_date, INTERVAL %(g)s DAY)) charge_at,
                    EXISTS (SELECT 1 FROM `tabDelivery Note` r
                             WHERE r.is_return = 1 AND r.docstatus = 1
                               AND r.return_against = dn.name) has_ret
             FROM `tabDelivery Note` dn
             JOIN `tabDelivery Note Item` dni ON dni.parent = dn.name
             WHERE dn.docstatus = 1 AND dn.is_return = 0 AND dn.company = %(co)s
               AND dn.posting_date >= %(frm)s
               AND dn.posting_date < DATE_ADD(%(s)s, INTERVAL 1 MONTH)
               AND COALESCE(dn.custom_track_shipment_status, '') <> 'Delivered'
             GROUP BY dn.name) x
           WHERE (x.has_ret OR x.st IN ('Delivery Exception', 'Failed Attempt'))
             AND x.charge_at >= %(s)s
             AND x.charge_at < DATE_ADD(%(s)s, INTERVAL 1 MONTH)""", args)]
    return [(o, k) for o, k in out if o]


def _confirmers(orders):
    """{order: user} -- the LAST human confirm of each order, by time, from
    both trails (the portal's comment and the Desk's Version row). The
    month-scoped sets the board used before resolved two confirmers of one
    order by set iteration order, which is not the same between workers."""
    from logistics_portal.api.confirmation import _AUTOMATION_USERS
    orders = list({o for o in (orders or []) if o})
    best = {}

    def keep(so, t, u):
        if not u or u in _AUTOMATION_USERS or u in ("Administrator", "Guest"):
            return
        if so not in best or t > best[so][0]:
            best[so] = (t, u)
    for i in range(0, len(orders), 500):
        chunk = tuple(orders[i:i + 500])
        for r in frappe.db.sql(
                """SELECT reference_name so, owner u, creation t, content
                   FROM `tabComment`
                   WHERE reference_doctype = 'Sales Order' AND reference_name IN %(o)s
                     AND comment_type = 'Comment'
                     AND content LIKE 'Confirmation: confirm%%'""",
                {"o": chunk}, as_dict=True):
            if " bulk " in (r.content or "") or "(bulk)" in (r.content or ""):
                continue
            keep(r.so, r.t, r.u)
        for r in frappe.db.sql(
                """SELECT docname so, owner u, creation t, data FROM `tabVersion`
                   WHERE ref_doctype = 'Sales Order' AND docname IN %(o)s
                     AND data LIKE '%%custom_sales_status%%'""",
                {"o": chunk}, as_dict=True):
            changed = (frappe.parse_json(r.data or "{}") or {}).get("changed") or []
            if any(f and f[0] == "custom_sales_status" and f[2] == "Confirmed"
                   for f in changed):
                keep(r.so, r.t, r.u)
    return {so: tu[1] for so, tu in best.items()}


def _cc_board(month, pts):
    per_agent = {}
    # One point per (agent, document, action) — NOT per comment. The trail
    # appends a comment on every call, and reopen→confirm is an allowed cycle,
    # so counting raw comments let one order farm cf.confirm indefinitely
    # (same shape on cs.resolve via resolve→reopen→resolve).
    seen = set()
    for prefix, lane, dts in (("Confirmation", "cf", ("Sales Order",)),
                              ("Rescue", "rs", ("Sales Order",)),
                              ("CS", "cs", ("Issue",))):
        for r in frappe.db.sql(
                """SELECT c.owner, c.content, c.reference_name rn FROM `tabComment` c
                   WHERE c.reference_doctype IN %(dts)s
                     AND c.creation >= %(start)s
                     AND c.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
                     AND c.content LIKE %(pfx)s""",
                {"dts": dts, "start": f"{month}-01 00:00:00",
                 "pfx": prefix + ": %"}, as_dict=True):
            if " bulk " in r.content or "(bulk)" in r.content:
                continue
            action = (r.content.split(": ", 1)[1] or "").split(" ", 1)[0].strip("()—-→ ")
            key = f"{lane}.{action}"
            if key not in pts:
                continue
            dedupe = (r.owner, r.rn or "", key)
            if dedupe in seen:
                continue
            seen.add(dedupe)
            a = per_agent.setdefault(r.owner, {"cf": 0.0, "rs": 0.0, "cs": 0.0,
                                               "actions": 0})
            a[lane] += pts[key]
            a["actions"] += 1
    # ...and the same work taken in the Desk, scored identically. `seen`
    # is shared, so an order decided in both places counts once.
    confirmed_by = {}
    for u, order, action in _desk_confirmation_work(month):
        if action == "confirm":
            confirmed_by.setdefault(u, set()).add(order)
        key = "cf." + action
        if key not in pts:
            continue
        dedupe = (u, order, key)
        if dedupe in seen:
            continue
        seen.add(dedupe)
        a = per_agent.setdefault(u, {"cf": 0.0, "rs": 0.0, "cs": 0.0,
                                     "actions": 0})
        a["cf"] += pts[key]
        a["actions"] += 1
    # Confirms taken through the portal belong to the same set.
    for u, order, key in seen:
        if key == "cf.confirm":
            confirmed_by.setdefault(u, set()).add(order)

    # The outcome points: parcels that LANDED this month, per agent. Credited
    # to the month of delivery — that is when the money arrived, whenever the
    # call happened.
    # Credited to whoever CONFIRMED the order, not to whoever it is allocated
    # to. Allocation is a queue assignment: the WhatsApp automation closes most
    # of an agent's cohort without them, so the allocated basis paid for the
    # bot's work. Measured for 2026-09: 1,042 delivered parcels across the
    # allocated cohorts against 108 the agents had actually confirmed — 9.6x,
    # and four agents whose entire delivered count was the bot's (45x, 35x,
    # 27x, 25x). At 0.4 points a parcel that is most of the money in the
    # scheme going to nobody's work.
    d_rate = pts.get("cf.delivered", 0)
    outcome = {}
    if d_rate and month >= OUTCOME_FROM:
        evs = _cc_outcomes(month)
        owner_of = _confirmers([o for o, _k in evs])
        rescued = _rescuers([o for o, k in evs if k == "d"])
        for so, k in evs:
            u = owner_of.get(so)
            if not u:
                continue
            o2 = outcome.setdefault(u, {"delivered": 0, "returned": 0, "shared": 0})
            if k == "d":
                o2["delivered"] += 1
                rescuer = rescued.get(so)
                if rescuer and rescuer != u:
                    o2["shared"] += 1
            else:
                o2["returned"] += 1
        for u in outcome:
            per_agent.setdefault(u, {"cf": 0.0, "rs": 0.0, "cs": 0.0,
                                     "actions": 0})
    elif d_rate and confirmed_by:
        owner_of = {}
        for u, orders in confirmed_by.items():
            for name in orders:
                owner_of[name] = u          # last confirm wins, as the SLE does
        rescued = _rescuers(list(owner_of))
        for r in frappe.db.sql(
                # COUNT(DISTINCT dn.name), never SUM/COUNT(*): the DN Item join
                # fans out one row PER LINE, so a 3-item parcel counted 3× —
                # and unevenly, since the inflation IS the basket size. An agent
                # selling 3-packs earned 3× a colleague's points for the same
                # parcel, which is the one thing the points table is designed
                # not to do. A fifth of delivery notes carry 2+ lines, so this
                # was never a rounding error.
                """SELECT so.name AS so,
                          COUNT(DISTINCT CASE WHEN dn.custom_track_shipment_status
                                = 'Delivered' THEN dn.name END) d,
                          COUNT(DISTINCT CASE WHEN dn.custom_track_shipment_status IN
                                ('Delivery Exception', 'Failed Attempt') THEN dn.name END) f
                   FROM `tabSales Order` so
                   JOIN `tabDelivery Note Item` dni
                     ON dni.against_sales_order = so.name AND dni.docstatus = 1
                   JOIN `tabDelivery Note` dn ON dn.name = dni.parent AND dn.docstatus = 1
                   WHERE so.docstatus = 1 AND so.name IN %(names)s
                     AND dn.posting_date >= %(start)s
                     AND dn.posting_date < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
                     AND dn.custom_track_shipment_status IN
                         ('Delivered', 'Delivery Exception', 'Failed Attempt')
                   GROUP BY so.name""",
                {"start": f"{month}-01", "names": tuple(owner_of)}, as_dict=True):
            u = owner_of.get(r.so)
            if not u:
                continue
            o2 = outcome.setdefault(u, {"delivered": 0, "returned": 0, "shared": 0})
            o2["delivered"] += int(r.d or 0)
            o2["returned"] += int(r.f or 0)
            # Saved by someone ELSE in the rescue lane: this delivery's
            # commission is shared. Rescuing your own confirmation shares
            # nothing — it was your delivery twice over.
            rescuer = rescued.get(r.so)
            if r.d and rescuer and rescuer != u:
                o2["shared"] += int(r.d or 0)
        for u in outcome:
            per_agent.setdefault(u, {"cf": 0.0, "rs": 0.0, "cs": 0.0,
                                     "actions": 0})

    rows = []
    r_rate = pts.get("cf.returned", 0)
    for u, a in per_agent.items():
        o = outcome.get(u, {"delivered": 0, "returned": 0, "shared": 0})
        shipped = o["delivered"] + o["returned"]
        # NET outcome: what landed earns, what bounced deducts — so the four
        # columns still sum to the points column. The receipt itemises the
        # two halves. Floor at zero: the scheme punishes a careless month by
        # paying nothing, never by billing anybody.
        shared = o.get("shared", 0)
        dpts = ((o["delivered"] - shared) * d_rate
                + shared * d_rate * (1 - RESCUE_SHARE)
                + o["returned"] * r_rate)
        rows.append({
            "agent": u.split("@")[0], "user": u,
            "cols": [round(a["cf"], 1), round(a["rs"], 1), round(a["cs"], 1),
                     round(dpts, 1)],
            "points": round(max(0.0, a["cf"] + a["rs"] + a["cs"] + dpts), 1),
            "actions": a["actions"],
            # The two numbers the agent has to see. A careless confirm is a
            # return, and a return is a round trip paid for nothing.
            "delivered": o["delivered"], "returned": o["returned"],
            # Delivered, but saved by the rescue lane: half the commission.
            "sharedDelivered": o.get("shared", 0),
            "deliveryRate": round(o["delivered"] * 100.0 / shipped, 1) if shipped else None,
            "returnRate": round(o["returned"] * 100.0 / shipped, 1) if shipped else None,
        })
    return sorted(rows, key=lambda x: -x["points"])


# ── One commission per delivered order ───────────────────────────────────
#
# Ahmed 2026-11-02. A parcel that failed and was then SAVED by the rescue lane
# used to pay twice: cf.delivered 0.4 to whoever confirmed it, and rs.landed
# 0.4 to whoever rescued it — 0.8 for one delivery against 0.4 for any other,
# and the confirmer took full credit for a delivery that would otherwise
# have cost them cf.returned. From November it is ONE commission, shared:
#
#   rescuer      always RESCUE_SHARE of it, whoever confirmed the order —
#                the same work earns the same pay. 222 of October's 384
#                rescued deliveries were confirmed by the WhatsApp bot, and
#                a rescuer cannot choose who confirmed their parcel.
#   confirmer    the rest, when a human confirmed it. The bot's half is
#                paid to nobody.
#
# Decided per ORDER by the date of the rescue decision, by both boards alike,
# so a parcel saved on the 30th and delivered on the 2nd cannot fall between
# two months and be paid in full on one side and halved on the other.
# October is untouched: it was measured and promised under the old rule.
RESCUE_SHARE = 0.5
SPLIT_FROM = "2026-11-01 00:00:00"


def _rescuers(orders):
    """{sales order: rescuer} — orders a ship-lane agent SAVED, from SPLIT_FROM.

    Strict on purpose: the carrier failed it, a ship-lane agent then decided
    Redeliver or Reship, and it was delivered. A city fix or a no-answer log
    on the way takes nobody's commission. The rescuer is whoever made the
    last redeliver/reship before it landed."""
    orders = [o for o in (orders or []) if o]
    if not orders:
        return {}
    rows = frappe.db.sql(
        """SELECT dni.against_sales_order so,
                  (SELECT SUBSTRING_INDEX(c.content, '\u00b7 by ', -1)
                     FROM `tabComment` c
                    WHERE c.reference_doctype = 'Sales Order'
                      AND c.reference_name = dni.against_sales_order
                      AND c.comment_type = 'Comment'
                      AND (c.content LIKE 'Rescue: redeliver%%'
                           OR c.content LIKE 'Rescue: reship%%')
                      AND c.creation <= dn.custom_rescue_outcome_at
                    ORDER BY c.creation DESC LIMIT 1) u
           FROM `tabDelivery Note` dn
           JOIN `tabDelivery Note Item` dni ON dni.parent = dn.name
           WHERE dn.docstatus = 1 AND dn.custom_rescue_outcome = 'landed'
             AND dn.custom_exception_actioned_at >= %(f)s
             AND dni.against_sales_order IN %(o)s
           GROUP BY dn.name""", {"f": SPLIT_FROM, "o": tuple(orders)}, as_dict=True)
    from logistics_portal.api.auth import resolve_role
    out, ship = {}, {}
    for r in rows:
        u = str(r.u or "").split(" ")[0].strip()
        if not u or "@" not in u:
            continue
        if u not in ship:
            try:
                ship[u] = _ROLE_GROUP.get(resolve_role(u) or "") == "ship"
            except Exception:
                ship[u] = False
        if ship[u]:
            out[r.so] = u
    return out


def _ship_board(month, pts):
    """The rescue lane's month: what each agent decided, and how it ended.

    Two halves, and the split is the whole point. The ACTIONS are what the
    agent did; the OUTCOMES are what the carrier and our own receiving dock
    then did about it, and they carry most of the weight — the same shape as
    the cc board, for the same reason. An agent cannot type an outcome.

    Every trail the lane leaves is read, not just the rescue one. Measured
    2026-09-30: 761 city fixes and 1,003 address corrections in three weeks
    scored zero on any board, and four people with 250-500 actions each would
    have ranked at or near nothing — the exact failure the confirmation board
    already had once, when it scored 2% of its lane's work.

    One point per (agent, parcel, action), so a decision flipped back and
    forth cannot be farmed.
    """
    # _CO was used below without this import: the ship board raised
    # NameError on every call, so the tracking lane's Bonus page and the
    # manager's October board were both empty (found 2026-11-02).
    from logistics_portal.api.confirmation import _CO
    start = f"{month}-01 00:00:00"
    args = {"start": start}
    # ── what they did ──
    acts = frappe.db.sql(
        """SELECT SUBSTRING_INDEX(c.content, '\u00b7 by ', -1) u,
                  c.reference_name so,
                  CASE WHEN c.content LIKE 'Rescue:%%'
                         THEN CONCAT('rs.', SUBSTRING_INDEX(
                              SUBSTRING_INDEX(c.content, 'Rescue: ', -1), ' ', 1))
                       WHEN c.content LIKE 'Shipping city set to%%' THEN 'city.fix'
                       WHEN c.content LIKE 'Contact updated:%%' THEN 'contact.fix'
                       ELSE '' END act
           FROM `tabComment` c
           WHERE c.reference_doctype = 'Sales Order' AND c.comment_type = 'Comment'
             AND c.creation >= %(start)s
             AND c.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
             AND c.content LIKE '%%\u00b7 by %%'
             -- Bulk triage is housekeeping on a backlog, not a decision
             -- anyone made about a parcel; the cc and floor boards already
             -- leave it out.
             AND c.content NOT LIKE '%%(bulk)%%'
             AND (c.content LIKE 'Rescue:%%' OR c.content LIKE 'Shipping city set to%%'
                  OR c.content LIKE 'Contact updated:%%')""",
        args, as_dict=True)
    # ── how it ended, credited to whoever made the last call on that parcel ──
    outs = frappe.db.sql(
        """SELECT dn.custom_rescue_outcome o, dni.against_sales_order so,
                  dn.custom_exception_actioned_at act_at,
                  (SELECT CASE WHEN c2.content LIKE '%%(bulk)%%' THEN ''
                               ELSE SUBSTRING_INDEX(c2.content, '\u00b7 by ', -1) END
                     FROM `tabComment` c2
                    WHERE c2.reference_doctype = 'Sales Order'
                      AND c2.reference_name = dni.against_sales_order
                      AND c2.comment_type = 'Comment'
                      AND c2.content LIKE 'Rescue:%%'
                      AND c2.creation <= dn.custom_rescue_outcome_at
                    ORDER BY c2.creation DESC LIMIT 1) u
           FROM `tabDelivery Note` dn
           JOIN `tabDelivery Note Item` dni ON dni.parent = dn.name
           WHERE dn.docstatus = 1 AND dn.company = %(co)s
             AND COALESCE(dn.custom_rescue_outcome, '') NOT IN ('', 'failed_again')
             AND dn.custom_rescue_outcome_at >= %(start)s
             AND dn.custom_rescue_outcome_at < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
             -- Only decisions made once the lane was being paid. An outcome
             -- is credited in the month it LANDS, which is right in steady
             -- state, but the first run settled a September backlog inside
             -- October: 664 returns asked in September, 513 of them one
             -- agent's, would have been paid as October work (Ahmed
             -- 2026-11-02: October without September).
             AND dn.custom_exception_actioned_at >= %(paid_from)s
           GROUP BY dn.name""",
        dict(args, co=_CO, paid_from=f"{PAY_START.get('ship', '2026-10')}-01 00:00:00"),
        as_dict=True)
    # ── promises that broke, read from the trail ──
    #
    # Not from custom_rescue_outcome. That field holds how a parcel ENDED,
    # and a new decision blanks it: a redeliver fails, the parcel comes back
    # to the queue, an agent decides again inside the hour — before the
    # hourly settle ever sees the failure — and the break vanishes. Measured
    # for October: 283 orders failed after a redeliver, 9 were recorded. The
    # penalty was catching 3% of what it exists for, and the kept-rate read
    # ~98% when the truth was 67-75%.
    #
    # So a break is counted where it happened: a failure that follows a
    # redeliver or reship and comes before the next decision on that order.
    # Charged to whoever made the decision it broke — once per order, the
    # same one-per-parcel rule every other column follows.
    #
    # A reship is watched on the order it SENT ("Rescue: reship → <order>"),
    # not on the original: the old parcel failing on its expected way home
    # charged the agent -0.2 for a promise nobody had made about it.
    #
    # From OUTCOME_FROM a break is charged in the month the carrier FAILED,
    # like every other outcome, not the month of the decision: 29 of
    # October's 335 failures came in November and moved October's board
    # after it closed. Decisions are read from 60 days back (and never from
    # before OUTCOME_FROM, whose breaks October already charged).
    if month >= OUTCOME_FROM:
        breaks = frappe.db.sql(
            """SELECT DISTINCT r.u, r.so FROM (
                 SELECT d.u, d.so,
                        (SELECT MIN(f.creation) FROM `tabComment` f
                          WHERE f.reference_doctype = 'Sales Order'
                            AND f.reference_name = d.tgt
                            AND f.comment_type = 'Comment'
                            AND f.content LIKE 'Customer unreachable%%'
                            AND f.creation > d.t) ft,
                        d.t, d.tgt
                 FROM (SELECT SUBSTRING_INDEX(c.content, '\u00b7 by ', -1) u,
                              c.reference_name so, c.creation t,
                              CASE WHEN c.content LIKE 'Rescue: reship%%'
                                   THEN TRIM(SUBSTRING_INDEX(TRIM(SUBSTRING_INDEX(
                                        c.content, '\u2192', -1)), ' ', 1))
                                   ELSE c.reference_name END tgt
                         FROM `tabComment` c
                        WHERE c.reference_doctype = 'Sales Order' AND c.comment_type = 'Comment'
                          AND (c.content LIKE 'Rescue: redeliver%%' OR c.content LIKE 'Rescue: reship%%')
                          AND c.creation >= GREATEST(%(ofrom)s, DATE_SUB(%(start)s, INTERVAL 60 DAY))
                          AND c.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)) d) r
               WHERE r.ft >= %(start)s
                 AND r.ft < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
                 AND NOT EXISTS (
                   SELECT 1 FROM `tabComment` n
                    WHERE n.reference_doctype = 'Sales Order'
                      AND n.reference_name = r.tgt
                      AND n.comment_type = 'Comment'
                      AND n.content LIKE 'Rescue:%%'
                      AND n.creation > r.t AND n.creation < r.ft)""",
            dict(args, ofrom=f"{OUTCOME_FROM}-01 00:00:00"), as_dict=True)
    else:
        breaks = frappe.db.sql(
            """SELECT DISTINCT r.u, r.so
               FROM (SELECT SUBSTRING_INDEX(c.content, '\u00b7 by ', -1) u,
                            c.reference_name so, c.creation t,
                            CASE WHEN c.content LIKE 'Rescue: reship%%'
                                 THEN TRIM(SUBSTRING_INDEX(TRIM(SUBSTRING_INDEX(
                                      c.content, '\u2192', -1)), ' ', 1))
                                 ELSE c.reference_name END tgt
                       FROM `tabComment` c
                      WHERE c.reference_doctype = 'Sales Order' AND c.comment_type = 'Comment'
                        AND (c.content LIKE 'Rescue: redeliver%%' OR c.content LIKE 'Rescue: reship%%')
                        AND c.creation >= %(start)s
                        AND c.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)) r
               WHERE EXISTS (
                   SELECT 1 FROM `tabComment` f
                    WHERE f.reference_doctype = 'Sales Order'
                      AND f.reference_name = r.tgt
                      AND f.comment_type = 'Comment'
                      AND f.content LIKE 'Customer unreachable%%'
                      AND f.creation > r.t
                      AND NOT EXISTS (
                        SELECT 1 FROM `tabComment` n
                         WHERE n.reference_doctype = 'Sales Order'
                           AND n.reference_name = r.tgt
                           AND n.comment_type = 'Comment'
                           AND n.content LIKE 'Rescue:%%'
                           AND n.creation > r.t AND n.creation < f.creation))""",
            args, as_dict=True)

    # Only this lane's people. Without the test the board fills with whoever
    # left a trail on an order: run for September it put a manager and a
    # confirmation agent in the top two seats, on 614 and 457 address/city
    # fixes, above both tracking agents — work that belongs to the cc board,
    # where those two already are and where the same fixes now score.
    from logistics_portal.api.auth import resolve_role
    ok = {}
    def mine(user):
        u = str(user or "").split(" ")[0].strip()
        if not u or "@" not in u or u in ("Administrator", "Guest"):
            return ""
        if u not in ok:
            try:
                ok[u] = _ROLE_GROUP.get(resolve_role(u) or "") == "ship"
            except Exception:
                ok[u] = False
        return u if ok[u] else ""

    seen, tally = set(), {}
    def add(user, key, n=1):
        u = mine(user)
        if not u:
            return
        d = tally.setdefault(u, {})
        d[key] = d.get(key, 0) + n

    for r in acts:
        if not r.act:
            continue
        u = mine(r.u)
        if not u:
            continue
        k = (u, r.so, r.act)
        if k in seen:
            continue
        seen.add(k)
        add(r.u, r.act)
    # From SPLIT_FROM a saved delivery is half of ONE commission, credited to
    # whoever made the redeliver/reship that saved it — the same rescuer the
    # confirmation board halves its confirmer's share for.
    rescued = _rescuers([r.so for r in outs if r.o == "landed"
                         and str(r.act_at or "") >= SPLIT_FROM])
    for r in outs:
        if r.o == "landed" and str(r.act_at or "") >= SPLIT_FROM:
            if r.so in rescued:
                add(rescued[r.so], "rs.landed_shared")
            continue
        add(r.u, "rs." + str(r.o or ""))
    for r in breaks:
        add(r.u, "rs.failed_again")
    pts = dict(pts)
    pts["rs.landed_shared"] = float(pts.get("cf.delivered", 0) or 0) * RESCUE_SHARE

    rows = []
    for u, d in tally.items():
        pts_total = sum(float(pts.get(k, 0) or 0) * n for k, n in d.items())
        rows.append({
            "agent": u.split("@")[0], "user": u,
            "cols": [d.get("rs.redeliver", 0) + d.get("rs.reship", 0),
                     d.get("rs.returnreq", 0), d.get("rs.dna", 0),
                     d.get("city.fix", 0) + d.get("contact.fix", 0),
                     d.get("rs.landed", 0) + d.get("rs.landed_shared", 0),
                     d.get("rs.failed_again", 0),
                     d.get("rs.recovered", 0)],
            "points": round(pts_total, 1),
            "actions": sum(d.values()),
            "counts": dict(d), "each": {k: pts.get(k, 0) for k in d},
        })
    return sorted(rows, key=lambda x: -x["points"])


def _floor_board(month, pts):
    rate = pts.get("pick.picked", 0)
    rows = frappe.db.sql(
        """SELECT COALESCE(NULLIF(pl.custom_assigned_picker, ''), pl.owner) u,
                  COUNT(DISTINCT pli.sales_order) n
           FROM `tabPick List` pl
           JOIN `tabPick List Item` pli ON pli.parent = pl.name
           WHERE pl.docstatus = 1 AND pl.creation >= %(start)s
             AND pl.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
             AND COALESCE(NULLIF(pl.custom_assigned_picker, ''), pl.owner)
                 NOT IN ('Administrator', 'Guest')
           GROUP BY u""",
        {"start": f"{month}-01 00:00:00"}, as_dict=True)
    return sorted(
        ({"agent": (r.u or "").split("@")[0], "user": r.u,
          "cols": [int(r.n or 0)],
          "points": round(int(r.n or 0) * rate, 1),
          "actions": int(r.n or 0)} for r in rows),
        key=lambda x: -x["points"])


def _floor_sameday_pct(month):
    """The floor's same-day rate for the month — what the team kicker rides on.
    Measured baseline: 41%."""
    r = frappe.db.sql(
        """SELECT COUNT(DISTINCT pli.sales_order) n,
                  COUNT(DISTINCT CASE WHEN DATE(pl.creation) = DATE(so.creation)
                                      THEN pli.sales_order END) same
           FROM `tabPick List` pl
           JOIN `tabPick List Item` pli ON pli.parent = pl.name
           LEFT JOIN `tabSales Order` so ON so.name = pli.sales_order
           WHERE pl.docstatus = 1 AND pl.creation >= %(start)s
             AND pl.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)""",
        {"start": f"{month}-01 00:00:00"})[0]
    n = int(r[0] or 0)
    return round(int(r[1] or 0) * 100.0 / n, 1) if n else 0.0


def delivery_rate(user, month=None):
    """Of the parcels this agent's orders produced, how many were actually
    taken. THE quality number for a confirmation agent — and the one they
    should see: a careless confirm becomes a return, and a return costs the
    round trip.

    Not confirm rate, which rewards the opposite of quality: an agent who
    confirms everything scores 100%.

    Fenced to the orders this agent actually CONFIRMED, not merely the ones
    allocated to them. The automation closes most of an allocated cohort by
    itself, so the allocated basis measured the bot and called it the agent's
    quality — and this number gates their pay.
    """
    where = "AND dn.posting_date >= %(start)s AND dn.posting_date < DATE_ADD(%(start)s, INTERVAL 1 MONTH)" if month else ""
    vals = {"u": user}
    if month:
        vals["start"] = f"{month}-01"
    r = frappe.db.sql(
        # DISTINCT dn.name — the DN Item join fans out per line, so without it
        # a multi-item parcel counts once per item and the rate is weighted by
        # basket size instead of by outcome. See _cc_board.
        f"""SELECT COUNT(DISTINCT CASE WHEN dn.custom_track_shipment_status
                         = 'Delivered' THEN dn.name END) d,
                   COUNT(DISTINCT CASE WHEN dn.custom_track_shipment_status IN
                         ('Delivery Exception', 'Failed Attempt') THEN dn.name END) f
            FROM `tabSales Order` so
            JOIN `tabDelivery Note Item` dni
              ON dni.against_sales_order = so.name AND dni.docstatus = 1
            JOIN `tabDelivery Note` dn ON dn.name = dni.parent AND dn.docstatus = 1
            WHERE so.docstatus = 1 AND so.custom_allocated_to = %(u)s
              AND (EXISTS (SELECT 1 FROM `tabComment` c
                           WHERE c.reference_doctype = 'Sales Order'
                             AND c.reference_name = so.name AND c.owner = %(u)s
                             AND c.content LIKE 'Confirmation: confirm%%')
                OR EXISTS (SELECT 1 FROM `tabVersion` v
                           WHERE v.ref_doctype = 'Sales Order'
                             AND v.docname = so.name AND v.owner = %(u)s
                             AND v.data LIKE '%%"Confirmed"%%'))
              AND dn.custom_track_shipment_status IN
                  ('Delivered', 'Delivery Exception', 'Failed Attempt')
              {where}""", vals, as_dict=True)[0]
    d, f = int(r.d or 0), int(r.f or 0)
    n = d + f
    return {"delivered": d, "returned": f, "shipped": n,
            "rate": round(d * 100.0 / n, 1) if n else None,
            "returnRate": round(f * 100.0 / n, 1) if n else None}


def _quality_pct(user, group, month):
    """The number the gate reads. Only where the person actually controls it.

    cc: DELIVERY rate — of what they confirmed and shipped, what stuck.
    floor: None. Same-day would be the obvious candidate and it is NOT honest:
    the dispatcher creates the pick lists, so same-day measures HIS timing.
    Gating a picker's pay on it would dock them for someone else's work.
    """
    if group != "cc":
        return None
    return delivery_rate(user, month)["rate"]


def _streak_days(user, group, month):
    """Consecutive working days ending at the last day worked this month."""
    # The tracking lane works the same comment trail (Rescue: …), not pick
    # lists: read as floor, every tracking agent's streak paid 0% while their
    # receipt printed 11 days.
    if group in ("cc", "ship"):
        # BOTH trails. A day worked entirely in the Desk leaves no comment, so
        # reading comments alone broke the run on every such day — and the
        # Desk is where most of this lane's work still happens.
        # Days are the FLOOR's days: on the site's Istanbul clock, an evening
        # decision after 22:00 Morocco lands on the next date and can invent
        # or split a worked day. This feeds a pay multiplier, so it uses the
        # same clock the person lives in.
        from logistics_portal.api import clock as _clk
        _day_c = _clk.sql_local("c.creation")
        _day_v = _clk.sql_local("v.creation")
        rows = frappe.db.sql(
            f"""SELECT DISTINCT d FROM (
                 SELECT {_day_c} d FROM `tabComment` c
                 WHERE c.owner = %(u)s AND c.creation >= %(start)s
                   AND c.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
                   AND (c.content LIKE 'Confirmation: %%' OR c.content LIKE 'Rescue: %%'
                        OR c.content LIKE 'CS: %%')
                 UNION
                 SELECT {_day_v} d FROM `tabVersion` v
                 WHERE v.ref_doctype = 'Sales Order' AND v.owner = %(u)s
                   AND v.creation >= %(start)s
                   AND v.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
                   AND v.data LIKE '%%custom_sales_status%%'
               ) x ORDER BY d""", {"u": user, "start": f"{month}-01 00:00:00"})
    else:
        rows = frappe.db.sql(
            """SELECT DISTINCT DATE(pl.creation) d FROM `tabPick List` pl
               WHERE pl.docstatus = 1
                 AND COALESCE(NULLIF(pl.custom_assigned_picker, ''), pl.owner) = %(u)s
                 AND pl.creation >= %(start)s
                 AND pl.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
               ORDER BY d""", {"u": user, "start": f"{month}-01 00:00:00"})
    days = [str(r[0]) for r in rows]
    if not days:
        return 0
    from datetime import date as _date, timedelta as _td
    run = 1
    prev = _date.fromisoformat(days[0])
    for d in days[1:]:
        cur = _date.fromisoformat(d)
        # ≤2-day gaps keep the run alive: strictly-consecutive calendar days
        # reset every streak at the weekend, making the cap unreachable for a
        # normal working week — the bonus was rewarding weekend work, not
        # consistency. Same slack the anchor check below already used.
        run = run + 1 if (cur - prev).days <= 2 else 1
        prev = cur
    # A streak is only a streak if it reaches the end of the period being
    # looked at. Returning the run that ends at the last day worked paid a 20%
    # "streak" bonus to someone who worked the 1st to the 10th and then went on
    # leave for three weeks. Two days' slack so a weekend or a day off doesn't
    # wipe it out.
    # For a PAST month the anchor is that month's last day, not today —
    # otherwise reviewing March in July would show every streak as broken.
    from logistics_portal.api import clock as _clk3
    today = _date.fromisoformat(_clk3.floor_today())
    if month == str(now_datetime())[:7]:
        anchor = today
    else:
        y, m = (int(x) for x in month.split("-"))
        anchor = (_date(y + (m == 12), (m % 12) + 1, 1) - _td(days=1))
    if (anchor - prev).days > 2:
        return 0
    return run   # the streak they're ON, not their best ever


def _payout(agent, group, s, month, kicker_on):
    """Points -> money. Every knob is a setting; nothing here is hardcoded
    business policy."""
    m = s["money"]
    if not m["on"]:
        return None
    pts = agent["points"]
    rate = float(m["perPoint"].get(group, 0))
    base = pts * rate

    gate_pct = None
    gate_pass = True
    if m["gateOn"].get(group):
        # The board row already carries this agent's delivery rate on the ONE
        # correct basis (parcels from orders they confirmed, both trails).
        # The first activation read delivery_rate() here instead — a looser
        # fence that also swept in automation-confirmed orders the agent had
        # merely touched and rescue reships (which drag failed parcels along
        # by construction) — and the same screen said "Quality gate 45.3%"
        # on the hero while the receipt underneath said 80.0%. Two answers to
        # one question, and the wrong one was deciding money. One source now.
        gate_pct = agent.get("deliveryRate", None)
        if gate_pct is None and "deliveryRate" not in agent:
            gate_pct = _quality_pct(agent["user"], group, month)
        # No measurement yet = no penalty. Silence is not failure.
        gate_pass = gate_pct is None or gate_pct >= float(m["gatePct"].get(group, 0))

    streak = _streak_days(agent["user"], group, month)
    streak_pct = min(float(m["streakCapPct"]),
                     (streak // 5) * float(m["streakStepPct"]))

    gross = base * (1 + streak_pct / 100) if gate_pass else base
    kicker = float(m["kickerAmount"]) if (kicker_on and gate_pass) else 0
    # `or None` here read a cap of 0 as "no cap" and paid out UNBOUNDED — the
    # one knob where the fail-safe was inverted. A manager setting the cap to 0
    # means "pay nothing this month", which is exactly what 0 now does. The
    # settings validator already permits 0, and the input allows min="0".
    raw_cap = m["monthlyCap"].get(group)
    cap = float(raw_cap) if raw_cap is not None and str(raw_cap) != "" else None
    total = gross + kicker
    capped = bool(cap is not None and total > cap)
    if capped:
        total = cap
    return {
        "base": round(base), "streakDays": streak, "streakPct": streak_pct,
        "gatePct": gate_pct, "gatePass": gate_pass,
        "kicker": round(kicker), "capped": capped,
        "total": round(total), "currency": m["currency"],
    }


def bonus_points_for(user, group, month):
    """One person's points this month — used by My Performance too."""
    if not group:
        return None
    if _withheld(group, month):
        return None     # under review: the tile waits for the approval too
    s = _bonus_settings()
    board = _board(group, month, s["points"])
    for a in board:
        if a["user"] == user:
            return {"month": a["points"], "target": s["targets"][group]}
    return {"month": 0.0, "target": s["targets"][group]}


@frappe.whitelist()
def bonus(month=None, group=None):
    """The month's points for a group, ranked — plus the caller's own card."""
    role = _portal_gate()
    import re as _re
    month = (month or "").strip()
    if not _re.match(r"^\d{4}-\d{2}$", month):
        month = str(now_datetime())[:7]
    if month < SCHEME_START:
        month = SCHEME_START

    my_group = bonus_group_for(role)
    group = (group or "").strip() or my_group
    if group not in GROUPS:
        # Packing / dispatch / returns: no honest per-person source yet.
        return {"available": False, "month": month, "group": None,
                "agents": [], "me": {"points": 0, "rank": 0, "actions": 0},
                "target": 0, "meUser": frappe.session.user}
    if role != "manager" and group != my_group:
        frappe.throw("You can only see your own board.", frappe.PermissionError)

    if _withheld(group, month):
        # Under review: nothing of this month reaches the team — no rank, no
        # points, no amount — until an approver publishes it.
        return {"available": True, "pending": True, "month": month, "group": group, "of": 0,
                # The same switch as an open month: a manager landing on a
                # pending floor month had no way back to the CC or ship board.
                "scoped": True, "cols": [],
                "groups": list(GROUPS) if role == "manager" else ([my_group] if my_group else []),
                "target": 0, "agents": [], "me": {"points": 0, "rank": 0, "actions": 0, "pay": None},
                "meUser": frappe.session.user, "trial": False,
                "payStart": PAY_START.get(group, "2026-10"),
                "money": {"on": False, "currency": "MAD", "pool": None},
                "serverNow": str(now_datetime())[:19]}

    s = _bonus_settings()
    agents = _board(group, month, s["points"])

    # Money, if the manager has switched the scheme on.
    money = s["money"]
    sameday = pool = None
    kicker_on = False
    trial = month < PAY_START.get(group, "2026-10")
    # A board with no price is not "paying zero" — it is not priced yet. The
    # ship lane is measured from October at 0 MAD a point, and pricing it
    # anyway handed every CS agent a pay card reading "0 MAD" under a notice
    # that told them the month is paid on results.
    priced = float((money.get("perPoint") or {}).get(group) or 0) > 0
    if money["on"] and not trial and priced:
        if money["kickerOn"]:
            sameday = _floor_sameday_pct(month)
            kicker_on = sameday >= float(money["kickerTargetPct"])
        for a in agents:
            a["pay"] = _payout(a, group, s, month, kicker_on)
        pool = sum(a["pay"]["total"] for a in agents if a.get("pay"))
        # The weekly-top prizes ride on the same board, top three by points.
        for i, a in enumerate(agents[:3]):
            prize = (money["weeklyTop"] or [0, 0, 0])[i] if i < 3 else 0
            if prize:
                a["prize"] = round(float(prize))

    # The approver's suggestion, from the computed pool before any approval
    # replaces it (an approved month keeps the one saved with it).
    suggestion = None
    if (group == "floor" and _approver() and not trial and pool
            and not (_approval(group, month) or {}).get("state") == "approved"):
        raw_cap = (money.get("monthlyCap") or {}).get(group)
        cap = float(raw_cap) if raw_cap is not None and str(raw_cap) != "" else None
        suggestion = _floor_worktime(month, pool, cap)

    # An approved month pays what the approver decided, for every person on
    # it — the computed amount is replaced, and someone the board missed
    # (Reda, October: no picks credited, 3,056 parcels manifested) appears.
    approval = _approval(group, month) if group in _NEEDS_APPROVAL else None
    if approval and approval.get("state") == "approved":
        amounts = approval.get("amounts") or {}
        on_board = {a["user"] for a in agents}
        for u in amounts:
            if u not in on_board:
                agents.append({"agent": frappe.db.get_value("User", u, "full_name") or u.split("@")[0],
                               "user": u, "cols": [0] * (1 if group != "cc" else 4),
                               "points": 0.0, "actions": 0})
        for a in agents:
            a.pop("prize", None)
            a["pay"] = {"total": int(amounts.get(a["user"], 0)), "approved": True, "currency": "MAD",
                        "base": int(amounts.get(a["user"], 0)), "streakPct": 0, "streakDays": 0,
                        "gatePct": None, "gatePass": True, "kicker": 0, "capped": False}
        agents.sort(key=lambda a: (-a["pay"]["total"], -a["points"]))
        pool = sum(a["pay"]["total"] for a in agents)

    me = {"points": 0.0, "rank": 0, "actions": 0, "pay": None}
    for i, a in enumerate(agents):
        if a["user"] == frappe.session.user:
            me = {"points": a["points"], "rank": i + 1, "actions": a["actions"],
                  "pay": a.get("pay")}
            break

    cols = (["nav.confirmation", "nav.rescue", "nav.tickets", "bn.colDelivered"]
            if group == "cc" else
            ["bn.colRedeliver", "bn.colReturnReq", "bn.colNoAnswer", "bn.colFixes",
             "bn.colLanded", "bn.colFailedAgain", "bn.colRecovered"]
            if group == "ship" else ["bn.colOrders"])
    for a in agents:
        a.pop("counts", None)
        a.pop("each", None)
    # A plain agent sees THEIR numbers, not the team's: the leaderboard rows
    # collapse to their own row (rank and group size stay, so the context
    # survives without exposing colleagues' pay).
    total_agents = len(agents)
    # An approved board is pay, person by person: everyone but its approvers
    # sees their own row — the portal "manager" role is held on the floor
    # itself (Ossama, Reda, Lamdani, Anass Karrassi) and must not open
    # colleagues' amounts.
    #
    # Colleagues' points and pay are Ahmed's and Khadija's to see, on every
    # board (Ahmed, 2026-11-06). Section admins and the manager role saw
    # them: 18 users resolved to manager, four of them floor workers.
    scoped = not _scheme_editor()
    if scoped:
        agents = [a for a in agents if a["user"] == frappe.session.user]
        # The team payout pool ÷ team size = everyone's average pay — a
        # scoped agent gets their own numbers, not the team's purse.
        pool = None
    return {"available": True, "month": month, "group": group, "of": total_agents,
            "scoped": scoped,
            "groups": list(GROUPS) if role == "manager" else [my_group],
            "cols": cols, "target": s["targets"][group], "agents": agents,
            "me": me, "meUser": frappe.session.user,
            "trial": trial, "payStart": PAY_START.get(group, "2026-10"),
            # The review state, for approvers only (the team is withheld above).
            "approval": ({**(approval or {}), "needed": True, "canApprove": True,
                          **({"suggestion": suggestion} if suggestion else {})}
                         if group in _NEEDS_APPROVAL and _approver()
                         and month >= PAY_START.get(group, "2026-10") else None),
            "approved": bool(approval and approval.get("state") == "approved"),
            "money": {"on": bool((money["on"] and not trial and priced)
                                 or (approval and approval.get("state") == "approved")),
                      "currency": money["currency"],
                      "pool": round(pool) if pool is not None else None,
                      "kickerOn": money["kickerOn"], "kickerHit": kicker_on,
                      "kickerAmount": money["kickerAmount"],
                      "kickerTargetPct": money["kickerTargetPct"],
                      "sameday": sameday},
            "serverNow": str(now_datetime())[:19]}


@frappe.whitelist()
def overview():
    _gate()
    from logistics_portal.api.confirmation import QUEUES, _cf_settings
    from logistics_portal.api.rescue import _rs_settings, _BACKLOG_TRACKS
    from logistics_portal.api.tickets import _cs_settings, _has_wa, _OPEN_STATUSES

    cf_s, rs_s, cs_s = _cf_settings(), _rs_settings(), _cs_settings()

    # ── Lane 1: confirmation ────────────────────────────────────────────
    cf_counts = {k: 0 for k in QUEUES}
    for r in frappe.db.sql(
            """SELECT custom_sales_status s, COUNT(*) n FROM `tabSales Order`
               WHERE docstatus = 1 AND company = 'Justyol Morocco'
                 AND custom_sales_status IN %(sts)s
                 AND creation >= DATE_SUB(NOW(), INTERVAL 30 DAY)
               GROUP BY custom_sales_status""",
            {"sts": tuple(QUEUES.values())}, as_dict=True):
        for k, v in QUEUES.items():
            if v == r.s:
                cf_counts[k] = int(r.n or 0)
    cf_breached = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabSales Order`
           WHERE docstatus = 1 AND company = 'Justyol Morocco'
             AND custom_sales_status = 'Pending'
             AND creation >= DATE_SUB(NOW(), INTERVAL 30 DAY)
             AND creation < DATE_SUB(%(snow)s, INTERVAL %(h)s HOUR)
             AND COALESCE(custom_call_attempts, 0) = 0""",
        # creation is on the site clock (UTC+3) and NOW() is the DB's UTC:
        # against NOW() a 6h SLA only counted as breached after 9h.
        {"h": cf_s.get("slaFirstCallH", 6), "snow": now_datetime()})[0][0])

    # ── Lane 2: rescue ──────────────────────────────────────────────────
    rs_counts = {}
    for key, track in (("exceptions", "Delivery Exception"),
                       ("failed", "Failed Attempt")):
        rs_counts[key] = int(frappe.db.sql(
            """SELECT COUNT(*) FROM `tabDelivery Note` dn
               WHERE dn.docstatus = 1 AND dn.company = 'Justyol Morocco' AND COALESCE(dn.custom_exception_action,'') = ''
                 AND dn.custom_track_shipment_status = %(t)s
                 AND dn.posting_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)""",
            {"t": track})[0][0])
    rs_counts["backlog"] = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabDelivery Note` dn
           WHERE dn.docstatus = 1 AND dn.company = 'Justyol Morocco' AND COALESCE(dn.custom_exception_action,'') = ''
             AND dn.custom_track_shipment_status IN %(tracks)s
             AND dn.posting_date < DATE_SUB(CURDATE(), INTERVAL 30 DAY)""",
        {"tracks": _BACKLOG_TRACKS})[0][0])
    rs_breached = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabDelivery Note` dn
           LEFT JOIN `tabSales Order` so
             ON so.name = (SELECT MIN(dni.against_sales_order)
                           FROM `tabDelivery Note Item` dni WHERE dni.parent = dn.name)
           WHERE dn.docstatus = 1 AND dn.company = 'Justyol Morocco'
             AND COALESCE(dn.custom_exception_action,'') = ''
             AND dn.custom_track_shipment_status IN ('Delivery Exception', 'Failed Attempt')
             AND dn.posting_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)
             AND dn.posting_date < DATE_SUB(CURDATE(), INTERVAL CEIL(%(h)s / 24) DAY)
             AND COALESCE(so.custom_call_attempts, 0) = 0""",
        {"h": rs_s.get("slaTriageH", 24)})[0][0])

    # ── Lane 3: tickets ─────────────────────────────────────────────────
    cs_open = int(frappe.db.sql(
        "SELECT COUNT(*) FROM `tabIssue` WHERE company = 'Justyol Morocco' "
        "AND status IN %s", (_OPEN_STATUSES,))[0][0])
    cs_resolved7 = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabIssue`
           WHERE company = 'Justyol Morocco' AND status IN ('Resolved', 'Closed')
             AND modified >= DATE_SUB(NOW(), INTERVAL 7 DAY)""")[0][0])
    cs_breached = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabIssue`
           WHERE company = 'Justyol Morocco'
             AND status IN %(sts)s AND first_responded_on IS NULL
             AND creation < DATE_SUB(%(snow)s, INTERVAL %(h)s HOUR)""",
        {"sts": _OPEN_STATUSES, "h": cs_s.get("firstResponseH", 4),
         "snow": now_datetime()})[0][0])
    cs_inbox = 0
    if _has_wa():
        cs_inbox = int(frappe.db.sql(
            """SELECT COUNT(DISTINCT wm.`from`) FROM `tabWhatsApp Message` wm
               WHERE wm.type = 'Incoming' AND COALESCE(wm.custom_lp_handled, 0) = 0
                 AND wm.creation >= DATE_SUB(NOW(), INTERVAL 7 DAY)
                 AND (wm.content_type IN ('text', 'image')
                      OR (wm.content_type = 'button' AND wm.message LIKE %(b)s))""",
            {"b": "%خدمة العملاء%"})[0][0])

    # ── Cross-lane leaderboard, 7 days ──────────────────────────────────
    board = {}
    for prefix, dts in (("Confirmation", ("Sales Order",)),
                        ("Rescue", ("Sales Order",)),
                        ("CS", ("Issue",))):
        for r in frappe.db.sql(
                """SELECT c.owner, c.content FROM `tabComment` c
                   WHERE c.reference_doctype IN %(dts)s
                     AND c.creation >= DATE_SUB(NOW(), INTERVAL 7 DAY)
                     AND c.content LIKE %(pfx)s""",
                {"dts": dts, "pfx": prefix + ": %"}, as_dict=True):
            action = (r.content.split(": ", 1)[1] or "").split(" ", 1)[0].strip("()—-→ ")
            a = board.setdefault(r.owner, {"cf": 0, "rs": 0, "cs": 0, "wins": 0})
            lane = {"Confirmation": "cf", "Rescue": "rs", "CS": "cs"}[prefix]
            a[lane] += 1
            if (prefix == "Confirmation" and action == "confirm") \
                    or (prefix == "Rescue" and action in ("redeliver", "reship")) \
                    or (prefix == "CS" and action == "resolve"):
                a["wins"] += 1
    leaderboard = sorted(
        ({"agent": u.split("@")[0], "user": u, **a,
          "total": a["cf"] + a["rs"] + a["cs"]} for u, a in board.items()),
        key=lambda x: -x["wins"])[:8]

    return {
        "cf": {"counts": cf_counts, "breached": cf_breached,
               "today": _today_by_prefix("Confirmation"),
               "slaH": cf_s.get("slaFirstCallH", 6)},
        "rs": {"counts": rs_counts, "breached": rs_breached,
               "today": _today_by_prefix("Rescue"),
               "slaH": rs_s.get("slaTriageH", 24)},
        "cs": {"open": cs_open, "inbox": cs_inbox, "resolved7": cs_resolved7,
               "breached": cs_breached,
               "today": _today_by_prefix("CS", ("Issue",)),
               "slaH": cs_s.get("firstResponseH", 4)},
        "leaderboard": leaderboard,
        "serverNow": str(now_datetime())[:19],
    }


@frappe.whitelist()
def lane_counts(as_user=None):
    """One light call for the lane tab badges: how deep is each lane's working
    queue RIGHT NOW. Cached 60s per scope — the agent reading Reports must see
    the queue growing behind them without paying for a full board load."""
    from logistics_portal.api.auth import resolve_role
    role = resolve_role(frappe.session.user)
    if role not in ("confirmation", "cs", "tracking", "manager"):
        frappe.throw("Not authorized.", frappe.PermissionError)
    import json as _json
    from logistics_portal.api.confirmation import _IN_HAND, _is_cf_admin
    mine = role != "manager" and not _is_cf_admin()
    scope_user = frappe.session.user
    as_user = (as_user or "").strip()
    if as_user and not mine:
        scope_user = as_user
        mine = True
    ck = "lp_lane_counts_" + (scope_user if mine else "all")
    hit = frappe.cache().get_value(ck)
    if hit:
        try:
            return _json.loads(hit)
        except Exception:
            pass
    me_q = ""
    vals = {"co": "Justyol Morocco"}
    if mine:
        vals["me_like"] = f'%"{scope_user}"%'
        me_q = " AND _assign LIKE %(me_like)s"
    in_hand = _IN_HAND.replace("so.", "")
    cf = int(frappe.db.sql(
        f"""SELECT COUNT(*) FROM `tabSales Order`
            WHERE docstatus = 1 AND company = %(co)s
              AND custom_sales_status = 'Pending' AND {in_hand}{me_q}
              AND creation >= DATE_SUB(NOW(), INTERVAL 30 DAY)""", vals)[0][0])
    rs = int(frappe.db.sql(
        """SELECT COUNT(*) FROM `tabDelivery Note` dn
           WHERE dn.docstatus = 1 AND dn.company = %(co)s
             AND COALESCE(dn.custom_exception_action,'') = ''
             AND dn.custom_track_shipment_status IN
                 ('Delivery Exception', 'Failed Attempt')
             AND dn.posting_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)""",
        vals)[0][0])
    cs = 0
    try:
        from logistics_portal.api.tickets import _OPEN_STATUSES, _has_wa
        cs = int(frappe.db.sql(
            """SELECT COUNT(*) FROM `tabIssue`
               WHERE company = %(co)s AND status IN %(sts)s""",
            {**vals, "sts": _OPEN_STATUSES})[0][0])
        if _has_wa():
            cs += int(frappe.db.sql(
                """SELECT COUNT(DISTINCT wm.`from`) FROM `tabWhatsApp Message` wm
                   WHERE wm.type = 'Incoming'
                     AND COALESCE(wm.custom_lp_handled, 0) = 0
                     AND wm.creation >= DATE_SUB(NOW(), INTERVAL 7 DAY)""")[0][0])
    except Exception:
        pass
    out = {"confirmation": cf, "rescue": rs, "tickets": cs}
    frappe.cache().set_value(ck, _json.dumps(out), expires_in_sec=60)
    return out


@frappe.whitelist()
def speed_dashboard():
    """The manager's landing screen for the contact-center portal. Three
    questions, nothing else: how fast is the first touch (today vs 7d, with a
    14-day trend), who is working right now and at what rate (Version-based,
    so desk AND portal work both count), and where is the fire (queues, due
    call-backs, unhandled WhatsApp). Heavy pieces cached 15 minutes."""
    from logistics_portal.api.auth import resolve_role
    from logistics_portal.api.confirmation import _IN_HAND, _is_cf_admin, _cf_settings
    role = resolve_role(frappe.session.user)
    if role != "manager" and not _is_cf_admin():
        frappe.throw("Managers and section admins only.", frappe.PermissionError)
    import json as _json
    cache = frappe.cache()
    co = "Justyol Morocco"
    in_hand = _IN_HAND.replace("so.", "")

    # ── speed: first touch (cached — tabVersion group-bys are the heavy part)
    speed = None
    hit = cache.get_value("lp_cc_speed")
    if hit:
        try:
            speed = _json.loads(hit)
        except Exception:
            speed = None
    if speed is None:
        from logistics_portal.api import clock as _clk0
        _day_so = _clk0.sql_local("so.creation")
        trend = frappe.db.sql(f"""
            SELECT {_day_so} d,
                   ROUND(AVG(TIMESTAMPDIFF(MINUTE, so.creation, v.first_v))) m,
                   COUNT(*) n
            FROM (SELECT docname, MIN(creation) first_v FROM `tabVersion`
                  WHERE ref_doctype = 'Sales Order'
                    AND creation >= DATE_SUB(NOW(), INTERVAL 14 DAY)
                    AND data LIKE '%%custom_sales_status%%'
                  GROUP BY docname) v
            JOIN `tabSales Order` so ON so.name = v.docname
            WHERE so.company = %s
              AND so.creation >= DATE_SUB(NOW(), INTERVAL 14 DAY)
            GROUP BY d ORDER BY d""", (co,), as_dict=True)
        days = [{"d": str(r.d), "min": int(r.m or 0), "n": int(r.n or 0)}
                for r in trend]
        from logistics_portal.api import clock as _clock
        today = _clock.floor_today()
        t_row = [r for r in days if r["d"] == today]
        week = [r for r in days if r["d"] != today]
        wn = sum(r["n"] for r in week)
        speed = {
            "todayMin": t_row[0]["min"] if t_row else None,
            "todayN": t_row[0]["n"] if t_row else 0,
            "weekMin": round(sum(r["min"] * r["n"] for r in week) / wn) if wn else None,
            "trend": days,
        }
        cache.set_value("lp_cc_speed", _json.dumps(speed), expires_in_sec=900)

    # ── who is working right now (today, Version flips — desk + portal alike)
    from logistics_portal.api import clock as _clk
    _fd0 = _clk.day_bounds(_clk.floor_today())[0]
    agents = frappe.db.sql("""
        SELECT owner, COUNT(*) n, MAX(creation) last_at, MIN(creation) first_at
        FROM `tabVersion`
        WHERE ref_doctype = 'Sales Order' AND creation >= %(d0)s
          AND data LIKE '%%custom_sales_status%%'
        GROUP BY owner ORDER BY n DESC LIMIT 20""",
        {"d0": _fd0}, as_dict=True)
    team, automation = [], 0
    for a in agents:
        if a.owner in ("Administrator", "Guest"):
            automation += int(a.n or 0)
            continue
        hours = max(0.25, (now_datetime() - a.first_at).total_seconds() / 3600)
        team.append({
            "user": a.owner, "agent": a.owner.split("@")[0],
            "today": int(a.n or 0),
            "perHour": round(int(a.n or 0) / hours, 1),
            "lastAt": str(a.last_at)[11:16],
            "activeNow": (now_datetime() - a.last_at).total_seconds() < 900,
        })

    # ── the fire
    sla_h = _cf_settings().get("slaFirstCallH", 6)
    fire = {}
    fire["pending"] = int(frappe.db.sql(f"""
        SELECT COUNT(*) FROM `tabSales Order`
        WHERE docstatus = 1 AND company = %s AND custom_sales_status = 'Pending'
          AND {in_hand} AND creation >= DATE_SUB(NOW(), INTERVAL 30 DAY)""",
        (co,))[0][0])
    fire["pendingLate"] = int(frappe.db.sql(f"""
        SELECT COUNT(*) FROM `tabSales Order`
        WHERE docstatus = 1 AND company = %s AND custom_sales_status = 'Pending'
          AND {in_hand} AND creation >= DATE_SUB(NOW(), INTERVAL 30 DAY)
          AND creation < DATE_SUB(%s, INTERVAL %s HOUR)
          AND COALESCE(custom_call_attempts, 0) = 0""", (co, now_datetime(), sla_h))[0][0])
    # creation and next_call_at are on the site clock (UTC+3), NOW() is the
    # DB's UTC: against NOW() "late" read 0 while 40 orders were late.
    fire["dueRetries"] = int(frappe.db.sql(f"""
        SELECT COUNT(*) FROM `tabSales Order` so
        WHERE so.docstatus = 1 AND so.company = %s
          AND so.custom_sales_status IN ('Did not Answer', 'Follow Up', 'On Hold')
          AND {_IN_HAND} AND so.custom_next_call_at IS NOT NULL
          AND so.custom_next_call_at <= %s""", (co, now_datetime()))[0][0])
    # Confirmed orders the warehouse hasn't touched — the silent-death bucket
    # the stranded audit found. 4h grace keeps the fresh flow out.
    fire["stranded"] = int(frappe.db.sql("""
        SELECT COUNT(*) FROM `tabSales Order` so
        WHERE so.docstatus = 1 AND so.company = %s
          AND so.custom_sales_status = 'Confirmed'
          AND (so.custom_logistics_status IS NULL
               OR so.custom_logistics_status IN ('', 'Pending'))
          AND so.creation >= DATE_SUB(NOW(), INTERVAL 60 DAY)
          AND so.modified <= DATE_SUB(NOW(), INTERVAL 4 HOUR)
          AND NOT EXISTS (SELECT 1 FROM `tabPick List Item` pli
                          JOIN `tabPick List` pl ON pl.name = pli.parent
                          WHERE pli.sales_order = so.name AND pl.docstatus < 2)""",
        ("Justyol Morocco",))[0][0])
    fire["rescueOpen"] = int(frappe.db.sql("""
        SELECT COUNT(*) FROM `tabDelivery Note` dn
        WHERE dn.docstatus = 1 AND dn.company = %s
          AND COALESCE(dn.custom_exception_action,'') = ''
          AND dn.custom_track_shipment_status IN
              ('Delivery Exception', 'Failed Attempt')
          AND dn.posting_date >= DATE_SUB(CURDATE(), INTERVAL 30 DAY)""",
        (co,))[0][0])
    try:
        from logistics_portal.api.tickets import _has_wa
        fire["waUnhandled"] = int(frappe.db.sql("""
            SELECT COUNT(DISTINCT wm.`from`) FROM `tabWhatsApp Message` wm
            WHERE wm.type = 'Incoming' AND COALESCE(wm.custom_lp_handled, 0) = 0
              AND wm.creation >= DATE_SUB(NOW(), INTERVAL 7 DAY)""")[0][0]) \
            if _has_wa() else 0
    except Exception:
        fire["waUnhandled"] = 0

    # today's outcomes — the floor's today
    from logistics_portal.api import clock as _clk2
    today0 = _clk2.day_bounds(_clk2.floor_today())[0]
    r = frappe.db.sql("""
        SELECT SUM(data LIKE '%%"Confirmed"%%'), SUM(data LIKE '%%"Cancelled"%%')
        FROM `tabVersion`
        WHERE ref_doctype = 'Sales Order' AND creation >= %s
          AND data LIKE '%%custom_sales_status%%'""", (today0,))[0]
    outcomes = {"confirmed": int(r[0] or 0), "cancelled": int(r[1] or 0)}

    return {"speed": speed, "team": team, "automationToday": automation,
            "fire": fire, "outcomes": outcomes, "slaH": sla_h,
            "serverNow": str(now_datetime())[:19]}


def _is_any_cc_admin():
    from logistics_portal.api.auth import resolve_role
    role = resolve_role(frappe.session.user)
    if role == "manager":
        return True
    # Same rule as the per-lane twins: an admin listing is a capability, not
    # a role — losing the CC role (or moving to the floor) revokes it even if
    # the lists are stale.
    if role not in ("confirmation", "cs", "tracking"):
        return False
    u = frappe.session.user
    try:
        from logistics_portal.api.confirmation import _cf_settings
        from logistics_portal.api.rescue import _rs_settings
        from logistics_portal.api.tickets import _cs_settings
        return (u in (_cf_settings().get("admins") or [])
                or u in (_rs_settings().get("admins") or [])
                or u in (_cs_settings().get("admins") or []))
    except Exception:
        return False


@frappe.whitelist()
def bonus_breakdown(user=None, month=None, group="cc"):
    """HOW the points happened, line by line — the agent's own receipt, or any
    agent's when a manager/section admin asks. Same dedupe rules as the board:
    one point per (document, action), bulk excluded."""
    import re as _re
    role = _portal_gate()
    me = frappe.session.user
    user = (user or "").strip() or me
    if user != me and not _scheme_editor():
        frappe.throw("You can only see your own breakdown.",
                     frappe.PermissionError)
    month = (month or "").strip()
    if not _re.match(r"^\d{4}-\d{2}$", month):
        month = str(now_datetime())[:7]
    if month < SCHEME_START:
        month = SCHEME_START
    s = _bonus_settings()
    pts = s["points"]
    if group == "ship":
        return _ship_receipt(user, month, s)
    if group == "floor":
        return _floor_receipt(user, month, s)

    rows = {}
    seen = set()
    confirmed_orders = set()
    for prefix, lane, dts in (("Confirmation", "cf", ("Sales Order",)),
                              ("Rescue", "rs", ("Sales Order",)),
                              ("CS", "cs", ("Issue",))):
        for r in frappe.db.sql(
                """SELECT c.content, c.reference_name rn FROM `tabComment` c
                   WHERE c.owner = %(u)s AND c.reference_doctype IN %(dts)s
                     AND c.creation >= %(start)s
                     AND c.creation < DATE_ADD(%(start)s, INTERVAL 1 MONTH)
                     AND c.content LIKE %(pfx)s""",
                {"u": user, "dts": dts, "start": f"{month}-01 00:00:00",
                 "pfx": prefix + ": %"}, as_dict=True):
            if " bulk " in r.content or "(bulk)" in r.content:
                continue
            action = (r.content.split(": ", 1)[1] or "").split(" ", 1)[0].strip("()—-→ ")
            key = f"{lane}.{action}"
            if key not in pts:
                continue
            dd = (r.rn or "", key)
            if dd in seen:
                continue
            seen.add(dd)
            rows[key] = rows.get(key, 0) + 1
            if key == "cf.confirm":
                confirmed_orders.add(r.rn or "")
    # The Desk half of the same work — the receipt must match the board, and
    # the board reads both trails (49 portal vs 2,132 desk actions in one
    # month; a receipt that showed the 49 would convince every agent the
    # scheme is broken on day one).
    for u2, order, action in _desk_confirmation_work(month):
        if u2 != user:
            continue
        key = "cf." + action
        if key not in pts or (order, key) in seen:
            continue
        seen.add((order, key))
        rows[key] = rows.get(key, 0) + 1
        if key == "cf.confirm":
            confirmed_orders.add(order)

    # Delivered outcome (parcel grain, same query family as the board).
    d_rate = pts.get("cf.delivered", 0)
    delivered = returned = 0
    # Same basis as the board: parcels from the orders THIS person confirmed,
    # not from everything allocated to them (the allocated basis credited the
    # automation's parcels — 9.6x too many, measured).
    delivered = returned = 0
    if confirmed_orders:
        r = frappe.db.sql(
            """SELECT COUNT(DISTINCT CASE WHEN dn.custom_track_shipment_status
                     = 'Delivered' THEN dn.name END),
                      COUNT(DISTINCT CASE WHEN dn.custom_track_shipment_status IN
                     ('Delivery Exception', 'Failed Attempt') THEN dn.name END)
               FROM `tabSales Order` so
               JOIN `tabDelivery Note Item` dni
                 ON dni.against_sales_order = so.name AND dni.docstatus = 1
               JOIN `tabDelivery Note` dn ON dn.name = dni.parent AND dn.docstatus = 1
               WHERE so.docstatus = 1 AND so.name IN %(names)s
                 AND dn.posting_date >= %(start)s
                 AND dn.posting_date < DATE_ADD(%(start)s, INTERVAL 1 MONTH)""",
            {"names": tuple(confirmed_orders), "start": f"{month}-01"})[0]
        delivered, returned = int(r[0] or 0), int(r[1] or 0)

    # The receipt must match the board, so it shares the same deliveries the
    # board shares: saved by someone else in the rescue lane, from SPLIT_FROM.
    shared = 0
    if month >= OUTCOME_FROM:
        # The board's own row: outcomes are no longer tied to this month's
        # confirms, so recomputing them here would be a second definition.
        row = next((r for r in _board_raw("cc", month, pts) if r["user"] == user), None) or {}
        delivered = int(row.get("delivered") or 0)
        returned = int(row.get("returned") or 0)
        shared = int(row.get("sharedDelivered") or 0)
    elif confirmed_orders and delivered:
        saved = [o for o, who in _rescuers(list(confirmed_orders)).items() if who != user]
        if saved:
            shared = int(frappe.db.sql(
                """SELECT COUNT(DISTINCT dn.name)
                   FROM `tabSales Order` so
                   JOIN `tabDelivery Note Item` dni
                     ON dni.against_sales_order = so.name AND dni.docstatus = 1
                   JOIN `tabDelivery Note` dn ON dn.name = dni.parent AND dn.docstatus = 1
                   WHERE so.docstatus = 1 AND so.name IN %(names)s
                     AND dn.custom_track_shipment_status = 'Delivered'
                     AND dn.posting_date >= %(start)s
                     AND dn.posting_date < DATE_ADD(%(start)s, INTERVAL 1 MONTH)""",
                {"names": tuple(saved), "start": f"{month}-01"})[0][0] or 0)

    lines = [{"key": k, "count": n, "each": pts[k],
              "subtotal": round(n * pts[k], 1)}
             for k, n in sorted(rows.items(), key=lambda x: -x[1] * pts[x[0]])]
    dpts = round((delivered - shared) * d_rate
                 + shared * d_rate * (1 - RESCUE_SHARE), 1)
    r_rate = pts.get("cf.returned", 0)
    rpts = round(returned * r_rate, 1)
    total = round(max(0.0, sum(x["subtotal"] for x in lines) + dpts + rpts), 1)
    streak = _streak_days(user, "cc", month)
    # Everything the "how does this work" explainer needs, from the LIVE
    # scheme — the page must never restate a rule in prose that settings can
    # change out from under it.
    m = s["money"]
    shipped = delivered + returned
    return {"user": user, "month": month, "lines": lines,
            "delivered": delivered, "returned": returned,
            "sharedDelivered": shared, "sharedEach": round(d_rate * (1 - RESCUE_SHARE), 2),
            "deliveredEach": d_rate, "deliveredPts": dpts,
            "returnedEach": r_rate, "returnedPts": rpts,
            "streakDays": streak, "total": total,
            "target": s["targets"].get(group, 0),
            "scheme": {
                "moneyOn": int(m.get("on") or 0),
                "currency": m.get("currency") or "MAD",
                "perPoint": float((m.get("perPoint") or {}).get(group, 0)),
                "cap": float((m.get("monthlyCap") or {}).get(group, 0)),
                "gateOn": int((m.get("gateOn") or {}).get(group, 0)),
                "gatePct": float((m.get("gatePct") or {}).get(group, 0)),
                "streakStepPct": float(m.get("streakStepPct") or 0),
                "streakCapPct": float(m.get("streakCapPct") or 0),
                "confirmEach": float(pts.get("cf.confirm", 0)),
                "deliveryRate": round(100.0 * delivered / shipped, 1) if shipped else None,
            }}


def _ship_receipt(user, month, s):
    """The rescue lane's receipt. It is the board's own row for this person,
    priced line by line — a second query family here is how the first one
    showed 35.5 under a board that said 201.8: it priced only the decisions
    and never read an outcome."""
    # The cached board first — the very rows the leaderboard just drew. A row
    # cached before the board carried its tally falls through to a fresh one.
    row = next((r for r in _board_raw("ship", month, s["points"]) if r["user"] == user), None)
    if row is not None and "counts" not in row:
        row = next((r for r in _ship_board(month, s["points"]) if r["user"] == user), None)
    counts, each = (row or {}).get("counts") or {}, (row or {}).get("each") or {}
    lines = [{"key": k, "count": n, "each": round(float(each.get(k, 0) or 0), 2),
              "subtotal": round(n * float(each.get(k, 0) or 0), 1)}
             for k, n in counts.items()
             # a trail word the scheme never priced is not a line of pay
             if k in s["points"] or k == "rs.landed_shared"]
    lines.sort(key=lambda x: (x["subtotal"] < 0, -x["subtotal"], -x["count"]))
    m = s["money"]
    return {"user": user, "month": month, "lines": lines, "outcomes": False,
            "delivered": 0, "returned": 0, "sharedDelivered": 0,
            "deliveredEach": 0, "deliveredPts": 0, "returnedEach": 0, "returnedPts": 0,
            "streakDays": _streak_days(user, "ship", month),
            "total": (row or {}).get("points", 0.0),
            "target": s["targets"].get("ship", 0),
            "scheme": {
                "moneyOn": int(m.get("on") or 0),
                "currency": m.get("currency") or "MAD",
                "perPoint": float((m.get("perPoint") or {}).get("ship", 0)),
                "cap": float((m.get("monthlyCap") or {}).get("ship", 0)),
                "gateOn": int((m.get("gateOn") or {}).get("ship", 0)),
                "gatePct": float((m.get("gatePct") or {}).get("ship", 0)),
                "streakStepPct": float(m.get("streakStepPct") or 0),
                "streakCapPct": float(m.get("streakCapPct") or 0),
                "confirmEach": 0.0, "deliveryRate": None,
            }}


def _floor_receipt(user, month, s):
    """The floor's receipt: its board pays picked orders, so that is its one
    line. It fell through to the contact-centre receipt before, and a picker
    with 300+ points opened "Delivered parcels 0 x 0.4 = 0, total 0"."""
    # The month stays hidden until approved, the receipt included.
    if _withheld("floor", month, frappe.session.user):
        frappe.throw("This month is waiting for approval.", frappe.PermissionError)
    row = next((r for r in _board_raw("floor", month, s["points"]) if r["user"] == user), None)
    rate = float(s["points"].get("pick.picked", 0) or 0)
    n = int((row or {}).get("actions") or 0)
    lines = [{"key": "pick.picked", "count": n, "each": round(rate, 2),
              "subtotal": round(n * rate, 1)}] if n else []
    m = s["money"]
    return {"user": user, "month": month, "lines": lines, "outcomes": False,
            "delivered": 0, "returned": 0, "sharedDelivered": 0,
            "deliveredEach": 0, "deliveredPts": 0, "returnedEach": 0, "returnedPts": 0,
            "streakDays": _streak_days(user, "floor", month),
            "total": (row or {}).get("points", 0.0),
            "target": s["targets"].get("floor", 0),
            "scheme": {
                "moneyOn": int(m.get("on") or 0),
                "currency": m.get("currency") or "MAD",
                "perPoint": float((m.get("perPoint") or {}).get("floor", 0)),
                "cap": float((m.get("monthlyCap") or {}).get("floor", 0)),
                "gateOn": int((m.get("gateOn") or {}).get("floor", 0)),
                "gatePct": float((m.get("gatePct") or {}).get("floor", 0)),
                "streakStepPct": float(m.get("streakStepPct") or 0),
                "streakCapPct": float(m.get("streakCapPct") or 0),
                "confirmEach": 0.0, "deliveryRate": None,
            }}


def warm_cc_caches():
    """Scheduler (every 10 min): precompute the heavy caches so no human ever
    pays the cold price. Measured cold costs at build time: speed_dashboard
    13.7s (the manager's LANDING page), first-touch 5s+, risky_phones ~2.5s.
    All are TTL-cached; warming faster than they expire keeps them always hot.
    Runs as Administrator (manager-resolved), never throws."""
    for fn in ("logistics_portal.api.contact_center.speed_dashboard",
               "logistics_portal.api.customers.risky_phones"):
        try:
            frappe.get_attr(fn)()
        except Exception:
            frappe.log_error(frappe.get_traceback(), "warm_cc_caches")
    # The bonus board rides under EVERY confirmation-board load (the points
    # chip) and under the Bonus page; its cold path is the 7s desk-trail
    # read. Warm both groups for the running month.
    try:
        month = str(now_datetime())[:7]
        pts = _bonus_settings()["points"]
        for g in GROUPS:
            _board_raw(g, month, pts)   # the cache holds the raw board
    except Exception:
        frappe.log_error(frappe.get_traceback(), "warm_cc_caches")
    try:
        # dashboard(mine=0) computes + caches the first-touch block too.
        frappe.get_attr("logistics_portal.api.confirmation.dashboard")(days=30)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "warm_cc_caches")


# ── the team's day, made visible ───────────────────────────────────────────
# The floor got its activity board (scanlog.floor_activity) and the manager
# immediately asked the obvious next question: where is the same board for
# the people on the phones? Their "scan" is a decision, and it lives on TWO
# disjoint trails — the portal's `Confirmation:/Rescue:/CS:` comments and the
# Desk's Version rows (0/39 overlap, measured) — so this reads both, exactly
# like the bonus board learned to.

def _cc_activity_events(d0, d1):
    """[(owner, creation, station, order)] for one day, both trails."""
    from logistics_portal.api.confirmation import _AUTOMATION_USERS, _CO
    events = []
    for prefix, dts in (("Confirmation", ("Sales Order",)),
                        ("Rescue", ("Sales Order",)),
                        ("CS", ("Issue",))):
        for r in frappe.db.sql(
                """SELECT c.owner, c.creation, c.content, c.reference_name rn
                   FROM `tabComment` c
                   WHERE c.reference_doctype IN %(dts)s
                     AND c.creation >= %(d0)s AND c.creation < %(d1)s
                     AND c.content LIKE %(pfx)s""",
                {"dts": dts, "d0": d0, "d1": d1, "pfx": prefix + ": %"},
                as_dict=True):
            if r.owner in _AUTOMATION_USERS:
                continue
            if prefix == "Rescue":
                st = "rescue"
            elif prefix == "CS":
                st = "cs"
            else:
                a = (r.content.split(": ", 1)[1] or "") \
                    .split(" ", 1)[0].strip("()—-→ ").lower()
                st = a if a in ("confirm", "cancel", "dna", "followup") \
                    else "other"
            events.append((r.owner, r.creation, st, r.rn or ""))
    # The Desk trail: a Version row is the only witness a Desk decision
    # leaves. A status change is a decision; any other save by the agent
    # (phone fixed, address corrected) is still work — labelled "edit" so
    # the board never confuses touching with deciding.
    for r in frappe.db.sql(
            """SELECT v.owner, v.creation, v.docname,
                      (v.data LIKE '%%custom_sales_status%%') is_dec
               FROM `tabVersion` v
               JOIN `tabSales Order` so ON so.name = v.docname
               WHERE v.ref_doctype = 'Sales Order' AND so.company = %(co)s
                 AND v.creation >= %(d0)s AND v.creation < %(d1)s""",
            {"co": _CO, "d0": d0, "d1": d1}, as_dict=True):
        if r.owner in _AUTOMATION_USERS:
            continue
        events.append((r.owner, r.creation,
                       "desk" if r.is_dec else "edit", r.docname))
    events.sort(key=lambda e: (e[0], e[1]))
    return events


@frappe.whitelist()
def team_activity(day=None):
    """Per-agent movement for one contact-centre day — the confirmation
    admin's answer to "who is actually on the phones, and when". Same shape
    as scanlog.floor_activity so the two boards read as one language:
    timeline at 30-minute grain, actions/hour, longest silent gap, live
    pulse, and the admin's margin notes.

    Slower pulse than the floor on purpose: a call is longer than a scan,
    so the frontend colours on 10/30 minutes where the floor uses 5/20.
    """
    if not _is_any_cc_admin():
        frappe.throw("Section admins only.", frappe.PermissionError)
    from logistics_portal.api import clock
    from logistics_portal.api.auth import resolve_role
    day = (day or clock.floor_today())[:10]
    d0, d1 = clock.day_bounds(day)

    roles = {}

    def _lane_role(u):
        if u not in roles:
            try:
                roles[u] = resolve_role(u) or "none"
            except Exception:
                roles[u] = "none"
        return roles[u]

    out = {}
    total = 0
    for owner, at_raw, st, order in _cc_activity_events(d0, d1):
        # Only the lanes themselves: a manager poking an order, or a floor
        # role editing one, is not this team's day.
        if _lane_role(owner) not in ("confirmation", "cs", "tracking"):
            continue
        at = clock.to_floor(at_raw)
        p = out.setdefault(owner, {
            "user": owner, "actions": 0, "orders": set(),
            "stations": {}, "first": None, "last": None,
            "slots": {}, "maxGapMin": 0, "_prev": None})
        total += 1
        p["actions"] += 1
        if order:
            p["orders"].add(order)
        p["stations"][st] = p["stations"].get(st, 0) + 1
        t = str(at)[11:16]
        if p["first"] is None:
            p["first"] = t
        p["last"] = t
        slot = "%02d:%02d" % (at.hour, 0 if at.minute < 30 else 30)
        p["slots"][slot] = p["slots"].get(slot, 0) + 1
        if p["_prev"] is not None:
            gap = (at - p["_prev"]).total_seconds() / 60.0
            if gap > p["maxGapMin"]:
                p["maxGapMin"] = int(gap)
        p["_prev"] = at

    # Punched in, zero actions — the loudest row on the board, and the whole
    # reason it exists. HR's punch is the only witness before the first call.
    punch = {}
    for r in frappe.db.sql(
            """SELECT e.user_id, MIN(c.time) t
               FROM `tabEmployee Checkin` c
               JOIN `tabEmployee` e ON e.name = c.employee
               WHERE c.log_type = 'IN' AND c.time >= %s AND c.time < %s
                 AND e.user_id IS NOT NULL AND e.user_id != ''
               GROUP BY e.user_id""", (d0, d1), as_dict=True):
        if _lane_role(r.user_id) not in ("confirmation", "cs", "tracking"):
            continue
        punch[r.user_id] = str(clock.to_floor(r.t))[11:16]
        if r.user_id not in out:
            out[r.user_id] = {"user": r.user_id, "actions": 0,
                              "orders": set(), "stations": {},
                              "first": None, "last": None, "slots": {},
                              "maxGapMin": 0, "_prev": None}

    users = tuple(out) or ("",)
    emp = {r.user_id: r for r in frappe.db.sql(
        """SELECT user_id, name emp, employee_name FROM `tabEmployee`
           WHERE user_id IN %s""", (users,), as_dict=True)}
    full = {}
    missing = [u for u in out if u not in emp]
    if missing:
        full = {r[0]: r[1] for r in frappe.db.sql(
            """SELECT name, full_name FROM `tabUser` WHERE name IN %s""",
            (tuple(missing),))}

    # The admin's margin notes — "was on the WhatsApp queue 14:00-15:00" —
    # kept on the Employee record with the writer's name, same as the floor.
    notes = {}
    emp_users = {v["emp"]: k for k, v in emp.items()}
    if emp:
        for r in frappe.db.sql(
                """SELECT c.reference_name emp, c.owner, c.creation, c.content
                   FROM `tabComment` c
                   WHERE c.reference_doctype = 'Employee'
                     AND c.reference_name IN %s
                     AND c.content LIKE %s
                   ORDER BY c.creation""",
                (tuple(v["emp"] for v in emp.values()), f"CC {day}:%"),
                as_dict=True):
            u = emp_users.get(r.emp)
            if u:
                notes.setdefault(u, []).append({
                    "by": (r.owner or "").split("@")[0],
                    "at": str(clock.to_floor(r.creation))[11:16],
                    "text": (r.content or "").split(":", 2)[-1].strip()})

    fnow = clock.floor_now()
    people = []
    for p in out.values():
        prev_at = p.pop("_prev", None)
        p["orders"] = len(p["orders"])
        p["maxGapMin"] = int(p["maxGapMin"])
        p["name"] = (emp.get(p["user"], {}) or {}).get("employee_name") \
            or full.get(p["user"]) or p["user"].split("@")[0]
        p["punchIn"] = punch.get(p["user"])
        p["lastAgoMin"] = int((fnow - prev_at).total_seconds() // 60) \
            if prev_at else None
        p["role"] = roles.get(p["user"], "")
        p["notes"] = notes.get(p["user"], [])
        people.append(p)
    people.sort(key=lambda x: -x["actions"])

    # Whole working day, like the floor's axis — a silent morning must be a
    # visible hole. The phones run later than the floor: default 09..21,
    # widened by anything that actually happened, today capped at now.
    from logistics_portal.api.settings import get_ops
    lo = int(get_ops("ccStart") or get_ops("floorStart") or 9) * 2
    hi = int(get_ops("ccEnd") or 21) * 2
    slots_all = [int(k[:2]) * 2 + (1 if k[3:] == "30" else 0)
                 for p in people for k in p["slots"]]
    if slots_all:
        lo = min(lo, min(slots_all))
        hi = max(hi, max(slots_all) + 1)
    if day == str(fnow)[:10]:
        hi = min(hi, fnow.hour * 2 + (1 if fnow.minute >= 30 else 0) + 1)
    axis = ["%02d:%s" % (x // 2, "30" if x % 2 else "00")
            for x in range(lo, max(hi, lo + 1))]
    return {"day": day, "people": people, "totalActions": total,
            "axis": axis, "floorNow": str(fnow)[11:16]}


@frappe.whitelist()
def team_history(days=14):
    """The shape of the last fortnight: actions per day, and each agent's own
    line inside it.

    team_activity answers "how did today run". A date picker on top of it
    still hands back one day at a time with nothing to compare it against,
    which is not history — this is: the run of days, so a dip or a climb is
    visible before anyone clicks into a single one.

    Deliberately an aggregate. The day board pulls every event row because it
    draws a 30-minute timeline; a fortnight of that is thousands of rows to
    produce two numbers a day, so the counting happens in SQL. Day buckets use
    the floor's clock, not the site's — the same seam the day board reads.
    """
    if not _is_any_cc_admin():
        frappe.throw("Section admins only.", frappe.PermissionError)
    from logistics_portal.api import clock
    from logistics_portal.api.auth import resolve_role
    from logistics_portal.api.confirmation import _AUTOMATION_USERS, _CO

    days = min(max(int(days or 14), 2), 60)
    today = clock.floor_today()[:10]
    first = str(frappe.utils.add_days(today, -(days - 1)))[:10]
    d0 = clock.day_bounds(first)[0]
    d1 = clock.day_bounds(today)[1]
    local = clock.sql_local("creation")

    counts = {}   # user -> {day: actions}

    def bump(owner, day_str, n):
        if owner in _AUTOMATION_USERS:
            return
        counts.setdefault(owner, {})
        counts[owner][day_str] = counts[owner].get(day_str, 0) + int(n or 0)

    for r in frappe.db.sql(
            f"""SELECT owner, {local} AS d, COUNT(*) AS n
                FROM `tabComment`
                WHERE reference_doctype IN ('Sales Order', 'Issue')
                  AND creation >= %(d0)s AND creation < %(d1)s
                  AND (content LIKE 'Confirmation: %%'
                       OR content LIKE 'Rescue: %%' OR content LIKE 'CS: %%')
                GROUP BY owner, d""",
            {"d0": d0, "d1": d1}, as_dict=True):
        bump(r.owner, str(r.d), r.n)

    for r in frappe.db.sql(
            f"""SELECT v.owner, {clock.sql_local("v.creation")} AS d,
                       COUNT(*) AS n
                FROM `tabVersion` v
                JOIN `tabSales Order` so ON so.name = v.docname
                WHERE v.ref_doctype = 'Sales Order' AND so.company = %(co)s
                  AND v.creation >= %(d0)s AND v.creation < %(d1)s
                GROUP BY v.owner, d""",
            {"co": _CO, "d0": d0, "d1": d1}, as_dict=True):
        bump(r.owner, str(r.d), r.n)

    axis = [str(frappe.utils.add_days(first, i))[:10] for i in range(days)]
    people, totals = [], {d: {"actions": 0, "people": 0} for d in axis}
    for user, by_day in counts.items():
        try:
            role = resolve_role(user) or "none"
        except Exception:
            role = "none"
        if role not in ("confirmation", "cs", "tracking"):
            continue
        by_day = {d: n for d, n in by_day.items() if d in totals}
        if not by_day:
            continue
        for d, n in by_day.items():
            totals[d]["actions"] += n
            totals[d]["people"] += 1
        people.append({
            "user": user, "role": role,
            "name": frappe.db.get_value("User", user, "full_name") or user,
            "total": sum(by_day.values()), "byDay": by_day,
        })
    people.sort(key=lambda p: -p["total"])
    return {
        "days": axis, "today": today,
        "totals": [{"day": d, "actions": totals[d]["actions"],
                    "people": totals[d]["people"]} for d in axis],
        "people": people,
    }


@frappe.whitelist(methods=["POST"])
def team_note(user=None, day=None, text=None):
    """The section admin's margin note on an agent's day — twin of
    scanlog.floor_note, under its own `CC {day}:` prefix so the two boards
    never read each other's margins."""
    if not _is_any_cc_admin():
        frappe.throw("Section admins only.", frappe.PermissionError)
    user = (user or "").strip()
    text = (text or "").strip()[:280]
    day = (day or "").strip()[:10]
    if not (user and text and day):
        frappe.throw("Missing note details.")
    emp = frappe.db.get_value("Employee", {"user_id": user}, "name")
    if not emp:
        frappe.throw("No employee record for that user.")
    frappe.get_doc("Employee", emp).add_comment("Comment", f"CC {day}: {text}")
    frappe.db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# Agent × city matrix — what the AGENT is responsible for, with the city's own
# difficulty held constant.
#
# A raw delivered-rate per agent is unfair in both directions: whoever works
# Casablanca looks careless and whoever works Agadir looks gifted, because the
# cities differ by seven points on their own (see city.matrix). Comparing
# INSIDE a column removes that, which is the whole reason this is a matrix and
# not a leaderboard. The same two rates as the city screen, so a manager reads
# one language on both: how many an agent confirms, and how many of those the
# customer actually took.
# ---------------------------------------------------------------------------

@frappe.whitelist()
def agent_matrix(weeks=12, basis="deliver", cities=8, min_orders=25,
                 frm=None, to=None):
    """Per agent per city: confirm rate, delivered rate, and a shrunk score.

    `weeks` is the rolling default; an explicit from/to overrides it, so the
    two halves of the Team matrix answer the same question over the same
    window instead of one reading weeks and the other days."""
    if not _is_any_cc_admin():
        frappe.throw("Section admins only.", frappe.PermissionError)
    from logistics_portal.api.city import canon_city, _RESOLVED, _shrink
    from logistics_portal.api.confirmation import _CO
    from logistics_portal.api import clock
    weeks = min(max(int(weeks or 12), 2), 52)
    cities = min(max(int(cities or 8), 3), 14)
    min_orders = max(int(min_orders or 25), 5)
    basis = basis if basis in ("overall", "confirm", "deliver") else "deliver"
    # Boundaries, not a function on the column: `creation >= a AND < b` keeps
    # the index the way DATE_SUB(NOW()) did.
    _d0, _d1, _first, _last = clock.span(weeks * 7, frm, to, cap=400)

    rows = frappe.db.sql(
        """SELECT so.custom_allocated_to AS agent,
                  COALESCE(NULLIF(so.custom_shipping_city, ''), addr.city, '') AS raw,
                  COUNT(*) AS touched,
                  SUM(CASE WHEN so.custom_sales_status = 'Confirmed' THEN 1 ELSE 0 END) AS confirmed,
                  SUM(CASE WHEN so.custom_sales_status = 'Cancelled' THEN 1 ELSE 0 END) AS cancelled,
                  SUM(CASE WHEN dn.st = 'Delivered' THEN 1 ELSE 0 END) AS delivered,
                  SUM(CASE WHEN dn.st IN %(done)s THEN 1 ELSE 0 END) AS resolved
           FROM `tabSales Order` so
           LEFT JOIN `tabAddress` addr
                  ON addr.name = COALESCE(NULLIF(so.shipping_address_name, ''),
                                          so.customer_address)
           LEFT JOIN (SELECT dni.against_sales_order AS so_name,
                             MAX(d.custom_track_shipment_status) AS st
                      FROM `tabDelivery Note Item` dni
                      JOIN `tabDelivery Note` d ON d.name = dni.parent
                      WHERE d.docstatus = 1 AND d.is_return = 0
                      GROUP BY dni.against_sales_order) dn ON dn.so_name = so.name
           WHERE so.company = %(co)s AND so.docstatus = 1
             AND COALESCE(so.custom_allocated_to, '') != ''
             AND so.creation >= %(d0)s AND so.creation < %(d1)s
             AND so.custom_sales_status IN ('Confirmed', 'Cancelled')
           GROUP BY agent, raw""",
        {"co": _CO, "d0": _d0, "d1": _d1, "done": _RESOLVED}, as_dict=True)

    agents, cells, city_vol = {}, {}, {}
    for r in rows:
        c = canon_city(r.raw)
        if not c:
            continue
        dec = int(r.confirmed or 0) + int(r.cancelled or 0)
        pack = ("dec", dec), ("conf", int(r.confirmed or 0)), \
               ("res", int(r.resolved or 0)), ("del", int(r.delivered or 0))
        a = agents.setdefault(r.agent, {"dec": 0, "conf": 0, "res": 0, "del": 0})
        w = cells.setdefault((r.agent, c), {"dec": 0, "conf": 0, "res": 0, "del": 0})
        for k, v in pack:
            a[k] += v
            w[k] += v
        city_vol[c] = city_vol.get(c, 0) + dec

    def rate(h, t):
        return round(100.0 * h / t, 1) if t else None

    def score_of(d):
        cf, dl = rate(d["conf"], d["dec"]), rate(d["del"], d["res"])
        if basis == "confirm":
            return cf, d["dec"]
        if basis == "deliver":
            return dl, d["res"]
        if cf is None:
            return dl, d["res"]
        if dl is None:
            return cf, d["dec"]
        return round(dl * 0.6 + cf * 0.4, 1), min(d["dec"], d["res"]) or d["dec"]

    net = {"dec": 0, "conf": 0, "res": 0, "del": 0}
    for d in agents.values():
        for k in net:
            net[k] += d[k]
    net_score = score_of(net)[0] or 0.0

    col = [c for c, _ in sorted(city_vol.items(), key=lambda kv: -kv[1])[:cities]]
    out = []
    for user, d in sorted(agents.items(), key=lambda kv: -kv[1]["dec"]):
        if d["dec"] < min_orders:
            continue
        raw_s, n = score_of(d)
        row_cells = []
        for c in col:
            cd = cells.get((user, c))
            if not cd or not cd["dec"]:
                row_cells.append({"covered": False})
                continue
            cs, cn = score_of(cd)
            if cs is None:
                row_cells.append({"covered": False})
                continue
            row_cells.append({"covered": True, "n": cd["dec"], "raw": cs,
                              "score": _shrink(cs, cn, net_score),
                              "conf": "high" if cn >= 40 else "low"})
        out.append({
            "user": user,
            "name": frappe.db.get_value("User", user, "full_name") or user.split("@")[0],
            "orders": d["dec"], "confirmPct": rate(d["conf"], d["dec"]),
            "deliveredPct": rate(d["del"], d["res"]),
            "score": _shrink(raw_s, n, net_score), "cells": row_cells,
        })
    return {"basis": basis, "frm": _first, "to": _last, "columns": col, "rows": out,
            "netScore": round(net_score, 1),
            "netConfirm": rate(net["conf"], net["dec"]),
            "netDeliver": rate(net["del"], net["res"]), "weeks": weeks}
