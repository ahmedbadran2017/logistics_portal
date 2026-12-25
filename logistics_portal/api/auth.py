"""Authentication & logistics-role resolution for the portal SPA."""

import frappe
from logistics_portal.api import kv

# Seed role map — used until User.custom_logistics_role is populated.
# Roles are emergent from the stage a person touches, not their ERPNext title
# (the whole Logistics - JM team shares the "Logistics Agent" designation).
SEED_ROLES = {
    "anaskarrassi@gmail.com": "dispatcher",
    "mouakkalanass@gmail.com": "dispatcher",
    "marouaneelmessaoudi07@gmail.com": "picker",
    "saidnakri65@gmail.com": "picker",
    "asmaazirary7@gmail.com": "picker",
    "lamdanisaad12@gmail.com": "picker",
    "redazaari47@gmail.com": "packer",
    "operation@justyol.com": "manager",
    # Confirmation agents — the humans behind the 14-day Version counts on
    # custom_sales_status in production (the WhatsApp automation runs as
    # Administrator and stays untouched).
    "hjustyol@gmail.com": "confirmation",
    "amaljustyol@gmail.com": "confirmation",
    "salmaseffariii@gmail.com": "confirmation",
    "aithammou.justyol@gmail.com": "confirmation",
    "basbousalina@gmail.com": "confirmation",
    "cakhadija34@gmail.com": "confirmation",
    "oumaima.asri.19@gmail.com": "confirmation",
    "youssrajustyol@gmail.com": "confirmation",
    # The rest of the floor, read off custom_allocated_to on the live site
    # (17 agents worked orders in 30 days; the first 8 were only the loudest).
    "belfrouh.justyol@gmail.com": "confirmation",
    "chaimaa.safin@gmail.com": "confirmation",
    "bouugadoumaima@gmail.com": "confirmation",
    "imanejustyol@gmail.com": "confirmation",
    "akilbasma05@gmail.com": "confirmation",
    "justyolm@gmail.com": "confirmation",
    "boukanounoumeriem@gmail.com": "confirmation",
    "elabdouny99@gmail.com": "confirmation",
    "hammouchisoukaina63@gmail.com": "confirmation",
}

# cs = customer service & complaints (tickets lane); tracking = shipment
# follow-up (rescue lane + tracking). Both live in the /confirmation portal.
# sourcing = souk buyer; accountant = hands out and counts the buyer's custody;
# marketing = the souk products' final photos; content = their pages, and
# reviews others'; scout = registers the markets' shops on the round
# (souk_scout, 2026-11-25). All five live in the /souk portal (2026-11-17).
VALID_ROLES = {"manager", "dispatcher", "picker", "packer", "returns",
               "confirmation", "cs", "tracking", "sourcing", "accountant", "marketing", "content",
               "scout"}


def resolve_role(user):
    """Resolve a user's logistics role, in priority order:
    1. explicit custom_logistics_role field, 2. seed map, 3. heuristic."""
    if not user or user == "Guest":
        return None

    # 1) Explicit field (added by this app's fixtures). "none" is an explicit
    # block — it must beat the seed map, or a seeded person can't be removed.
    role = frappe.db.get_value("User", user, "custom_logistics_role")
    if role == "none":
        return None
    if role in VALID_ROLES:
        return role

    # 2) Seed map for the known team.
    if user in SEED_ROLES:
        return SEED_ROLES[user]

    # 3) Heuristics — deliberately narrow. Manager comes ONLY from real ERPNext
    # roles; membership in the logistics department grants floor access; anyone
    # else gets NO portal role. (The old fallback made every logged-in user a
    # picker and any "…Operations…" department a manager.)
    roles = set(frappe.get_roles(user))
    if {"System Manager", "Logistics Manager"} & roles:
        return "manager"

    dept = frappe.db.get_value("Employee", {"user_id": user}, "department") or ""
    if dept.startswith("Logistics"):
        return "picker"  # safe default for floor staff
    return None


def resolve_zone(user):
    return frappe.db.get_value("User", user, "custom_logistics_zone") or ""


def site_utc_offset_min():
    """Minutes the SITE clock runs ahead of UTC — Istanbul answers +180.

    Every timestamp the portal stores and hands to the SPA is written on this
    clock, while the floor reads it in Morocco (+60). Printed raw, a carrier
    event said 21:30 next to a header clock reading 19:30: the same instant,
    two hours apart, on one screen. The SPA needs this number to put stored
    times back on the reader's own clock — and it must come from the server,
    because a hard-coded "minus two" breaks in Ramadan (Morocco shifts, the
    site's Istanbul does not) and on any laptop that travels.

    Rounded to the nearest quarter hour: every real-world offset is a
    multiple of 15, and the two clock reads are microseconds apart."""
    import datetime as _dt
    try:
        delta = frappe.utils.now_datetime() - _dt.datetime.utcnow()
        return int(round(delta.total_seconds() / 900.0)) * 15
    except Exception:
        return None


@frappe.whitelist(allow_guest=True)
def get_boot():
    """Return the session user's identity + resolved logistics role for the SPA.
    allow_guest so the pre-login boot returns a clean Guest stub instead of 403."""
    user = frappe.session.user
    if user == "Guest":
        return {"user": "Guest", "role": None, "roles": [], "full_name": "",
                "zone": "", "tzOffsetMin": site_utc_offset_min()}

    # The page template can't reliably inject the CSRF token (sandboxed Jinja),
    # so the SPA fetches it here over GET and uses it for POST writes.
    try:
        csrf = frappe.sessions.get_csrf_token()
    except Exception:
        csrf = ""

    role = resolve_role(user)

    # Which contact-center sections this user administers — the SPA hides the
    # section dashboard/reports/settings tabs (team-level data) from plain
    # agents; the backend gates already reject them, this stops the tabs from
    # even rendering. Manager administers all three.
    cc_admin = {"cf": False, "rs": False, "cs": False}
    if role == "manager":
        cc_admin = {"cf": True, "rs": True, "cs": True}
    elif role in ("confirmation", "cs", "tracking"):
        try:
            from logistics_portal.api.confirmation import _cf_settings
            from logistics_portal.api.rescue import _rs_settings
            from logistics_portal.api.tickets import _cs_settings
            cc_admin = {
                "cf": user in (_cf_settings().get("admins") or []),
                "rs": user in (_rs_settings().get("admins") or []),
                "cs": user in (_cs_settings().get("admins") or []),
            }
        except Exception:
            pass

    return {
        "user": user,
        "full_name": frappe.db.get_value("User", user, "full_name") or user,
        "role": role,
        "roles": [role] if role else [],
        "zone": resolve_zone(user),
        "hiddenPages": hidden_pages(user),
        "ccAdmin": cc_admin,
        "csrf_token": csrf,
        "tzOffsetMin": site_utc_offset_min(),
    }


# ── per-user page visibility (on top of the role) ──────────────────────────
# The role decides the DEFAULT nav; the manager can then hide individual
# pages per user. Stored as {email: [routeNames]} in one JSON default;
# enforced in the SPA (nav filter + router guard) via get_boot.
_PAGES_KEY = "lp_user_pages"


def _user_pages_map():
    import json as _json
    raw = frappe.db.get_default(_PAGES_KEY)
    if raw:
        try:
            v = _json.loads(raw)
            if isinstance(v, dict):
                return v
        except Exception:
            pass
    return {}


def hidden_pages(user):
    return [str(x) for x in _user_pages_map().get(user, [])]


@frappe.whitelist(methods=["POST"])
def set_member_pages(user, hidden=None):
    """Manager: hide specific portal pages from one user (empty = full role nav)."""
    import json as _json
    _require_manager()
    if not frappe.db.exists("User", user):
        frappe.throw("Unknown user.")
    if isinstance(hidden, str):
        hidden = _json.loads(hidden)
    hidden = sorted({str(x).strip() for x in (hidden or []) if str(x).strip()})
    if user == frappe.session.user and "Team" in hidden:
        frappe.throw("You can't hide the Team page from yourself — it's how you'd undo this.")
    m = _user_pages_map()
    if hidden:
        m[user] = hidden
    else:
        m.pop(user, None)
    kv.set_default(_PAGES_KEY, _json.dumps(m))
    frappe.db.commit()
    return {"ok": True, "user": user, "hidden": hidden}


# ---------------------------------------------------------------------------
# Team management — the manager controls WHO has WHICH portal role from the
# Team page, instead of the hardcoded SEED_ROLES map. The explicit
# User.custom_logistics_role always wins ("none" = explicitly blocked).
# ---------------------------------------------------------------------------
def _require_manager():
    if resolve_role(frappe.session.user) != "manager":
        frappe.throw("Only a manager can manage the team.", frappe.PermissionError)


# Which roles belong to which portal surface. The Team page on /tracking is
# about the tracking team, not the floor or the contact centre.
SURFACE_ROLES = {"ship": {"tracking"}, "cc": {"confirmation", "cs"},
                 "souk": {"sourcing", "accountant", "marketing", "content", "scout"}}


@frappe.whitelist()
def team_members(q="", surface=""):
    """The portal roster (everyone with a role, and where the role comes from:
    set / seed) + search matches over the remaining system users so the
    manager can grant access. Includes each member's last submitted pick.
    `surface` narrows the roster to that portal's roles; the search then also
    finds people who currently hold another role, so they can be moved."""
    _require_manager()
    only = SURFACE_ROLES.get((surface or "").strip().lower())
    users = frappe.get_all(
        "User", filters={"enabled": 1, "user_type": "System User"},
        fields=["name", "full_name", "custom_logistics_role"],
        limit_page_length=0)

    last_pick = dict(frappe.db.sql(
        """SELECT COALESCE(NULLIF(custom_assigned_picker, ''), owner), MAX(creation)
           FROM `tabPick List` WHERE docstatus = 1
           GROUP BY COALESCE(NULLIF(custom_assigned_picker, ''), owner)"""))

    ql = (q or "").strip().lower()
    pages_map = _user_pages_map()
    members, matches = [], []
    for u in users:
        if u.name in ("Administrator", "Guest"):
            continue
        explicit = u.custom_logistics_role or ""
        if explicit == "none":
            role, source = "", "blocked"
        elif explicit in VALID_ROLES:
            role, source = explicit, "set"
        elif u.name in SEED_ROLES:
            role, source = SEED_ROLES[u.name], "seed"
        else:
            role, source = "", ""
        row = {"user": u.name, "name": u.full_name or u.name,
               "role": role, "source": source,
               "hidden": pages_map.get(u.name, []),
               "lastPick": str(last_pick.get(u.name) or "")[:10]}
        hit = ql and (ql in u.name.lower() or ql in (u.full_name or "").lower())
        if only is not None:
            if role in only:
                members.append(row)
            elif hit:
                matches.append(row)  # carries the role they hold now, if any
        elif role or source == "blocked":
            members.append(row)
        elif hit:
            matches.append(row)

    order = {"manager": 0, "dispatcher": 1, "picker": 2, "packer": 3, "returns": 4, "": 5}
    members.sort(key=lambda r: (order.get(r["role"], 9), r["name"]))
    return {"members": members, "matches": matches[:8],
            "roles": sorted(VALID_ROLES),
            "target": int(frappe.db.get_default("lp_day_target") or 320)}


@frappe.whitelist(methods=["POST"])
def set_member_role(user, role=""):
    """Assign / change / remove a portal role. Empty role = remove access
    (stored as the explicit 'none' so it also overrides the seed map)."""
    _require_manager()
    role = (role or "").strip().lower()
    if role and role not in VALID_ROLES:
        frappe.throw("Unknown role.")
    if not frappe.db.exists("User", user):
        frappe.throw("Unknown user.")
    if user == frappe.session.user and role != "manager":
        frappe.throw("You can't remove your own manager role.")
    frappe.db.set_value("User", user, "custom_logistics_role", role or "none",
                        update_modified=False)
    frappe.db.commit()
    return {"ok": True, "user": user, "role": role}


@frappe.whitelist(methods=["POST"])
def set_floor_target(value):
    """The per-person orders-shipped-per-DAY target — the picker scorecard and
    team leaderboard measure each person against it. (The floor board's hourly
    pace is a separate knob, hourlyStandard, edited on the Settings page.)"""
    _require_manager()
    try:
        v = int(value)
    except Exception:
        frappe.throw("Target must be a number.")
    if not (1 <= v <= 2000):
        frappe.throw("Target must be between 1 and 2000.")
    kv.set_default("lp_day_target", v)
    # Same caches settings.save_ops forgets for dayTarget (kv.set_default no
    # longer wipes the whole site cache).
    for k in ("lp_leaderboard", "lp_board_summary", "lp_problem_radar"):
        frappe.cache().delete_value(k)
    return {"ok": True, "target": v}


@frappe.whitelist(methods=["POST"])
def invite_member(email, full_name=None, role="picker"):
    """Create the ERPNext User FROM THE PORTAL (welcome email lets them set a
    password) and assign their portal role in one step — onboarding without
    the desk. If the user already exists, just assigns the role."""
    _require_manager()
    from frappe.utils import validate_email_address
    email = (email or "").strip().lower()
    validate_email_address(email, throw=True)
    role = (role or "").strip().lower()
    if role not in VALID_ROLES:
        frappe.throw("Unknown role.")

    if frappe.db.exists("User", email):
        frappe.db.set_value("User", email, "custom_logistics_role", role,
                            update_modified=False)
        if not frappe.db.get_value("User", email, "enabled"):
            frappe.db.set_value("User", email, "enabled", 1, update_modified=False)
        frappe.db.commit()
        return {"ok": True, "user": email, "role": role, "existing": True}

    user = frappe.get_doc({
        "doctype": "User",
        "email": email,
        "first_name": (full_name or email.split("@")[0]).strip() or email,
        "user_type": "System User",
        "send_welcome_email": 1,
        "custom_logistics_role": role,
    })
    user.flags.ignore_permissions = True
    user.insert(ignore_permissions=True)
    frappe.db.commit()
    return {"ok": True, "user": email, "role": role, "existing": False}

