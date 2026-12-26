"""Blind count — two people, no numbers, then the truth.

The ordinary count shows the book beside every line and posts after one walk.
That finds a shelf somebody already suspects; it cannot measure a warehouse,
because the eye settles on the number it was given. Ahmed, 2026-12-25: scan
the shelf, see what is on it, never how many, and let two people do it one
after the other.

    first → second → agree                      → posted
                   → differ → third (only the
                              lines that differ) → posted
                                                 → dispute (manager picks)
    a large difference                           → approval (manager)
    something ERPNext refuses                    → held (manager)

Which pass a count is gets decided when it is SUBMITTED, under a row lock: two
people who opened the same shelf together simply become first and second. The
server sends neither the book quantity nor the fact that it withheld one.

Every count is normalised before it is compared, because picking never stops:

  * A piece scanned onto a pick list is in a tote while the ledger still has
    it on the shelf, until its Delivery Note posts — 30 to 70 minutes on
    average (measured 2026-12-18..25). Counted naively, every shelf walked
    while a list is open reads short. So what a count SAYS about the ledger is
    `counted + in totes`.
  * Between two walks the ledger moves (picks out, put-aways in). `moved` is
    that movement since the first walk, our own relocations and any
    reconciliation excluded, because those change paper and not the shelf.

`n = counted + tote − moved` is therefore the same number for every honest
walk of the same line, and the only thing that is ever compared.
"""

import hashlib
import json

import frappe
from frappe.utils import cint, now_datetime

DT = "LP Blind Count"
CAMPAIGN_DT = "LP Count Campaign"

FIRST, SECOND, THIRD = "first", "second", "third"
DISPUTE, APPROVAL, POSTING, HELD, POSTED = "dispute", "approval", "posting", "held", "posted"
_WAITS_FOR_MANAGER = (DISPUTE, APPROVAL, HELD, POSTING)


def ensure_doctype():
    """One row per shelf per campaign. Custom: lives in the DB, on migrate."""
    try:
        if not frappe.db.exists("DocType", DT):
            frappe.get_doc({
                "doctype": "DocType", "name": DT, "module": "Core",
                "custom": 1, "naming_rule": "Autoincrement", "autoname": "autoincrement",
                "fields": [
                    {"fieldname": "campaign_no", "fieldtype": "Int", "label": "Campaign",
                     "in_standard_filter": 1},
                    {"fieldname": "warehouse", "fieldtype": "Data", "label": "Bin",
                     "in_standard_filter": 1},
                    {"fieldname": "status", "fieldtype": "Data", "label": "Status",
                     "in_standard_filter": 1},
                    {"fieldname": "reco", "fieldtype": "Data", "label": "Reconciliation"},
                    {"fieldname": "data", "fieldtype": "Long Text", "label": "Passes (JSON)"},
                ],
                "permissions": [{"role": "System Manager", "read": 1}],
            }).insert(ignore_permissions=True)
            frappe.db.commit()
        # Two first counts landing together must become one row. Asked on every
        # migrate: a doctype created by a run that died here would lack it.
        frappe.db.add_unique(DT, ["campaign_no", "warehouse"], "lp_blind_shelf")
        if frappe.db.exists("DocType", CAMPAIGN_DT) \
                and not frappe.get_meta(CAMPAIGN_DT).has_field("blind"):
            frappe.get_doc({"doctype": "Custom Field", "dt": CAMPAIGN_DT, "fieldname": "blind",
                            "fieldtype": "Check", "label": "Blind, two people"}).insert(
                ignore_permissions=True)
            frappe.clear_cache(doctype=CAMPAIGN_DT)
        frappe.db.commit()
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000], "blind_count.ensure_doctype")


def ready():
    """The migrate that ships this has run."""
    return bool(frappe.db.exists("DocType", DT)
                and frappe.get_meta(CAMPAIGN_DT).has_field("blind"))


def active():
    """The open campaign when it is a blind one, else None."""
    if not ready():
        return None
    from logistics_portal.api import campaign
    doc = campaign.active()
    return doc if doc and cint(doc.get("blind")) else None


def guard():
    """While a blind campaign runs, the numbers belong to the manager. Called
    by every older count endpoint that would show or post one."""
    from logistics_portal.api.cycle_count import _is_manager
    if frappe.flags.lp_blind_post or _is_manager():
        return
    if active():
        frappe.throw("lp:blindOnly", frappe.PermissionError)


def hides_numbers():
    from logistics_portal.api.cycle_count import _is_manager
    return not _is_manager() and bool(active())


# ── rows ──────────────────────────────────────────────────────────────────

def _data(raw):
    try:
        d = json.loads(raw or "{}")
    except Exception:
        d = {}
    d.setdefault("passes", [])
    return d


def _rows(no):
    return frappe.db.sql(
        f"SELECT name, warehouse, status, reco, data, modified FROM `tab{DT}` WHERE campaign_no = %s",
        (int(no),), as_dict=True)


def _lock(no, warehouse):
    """The shelf's row, held until commit. FOR UPDATE reads the committed
    truth, so the pass number is decided on what is there, not on a snapshot."""
    r = frappe.db.sql(
        f"""SELECT name, warehouse, status, reco, data, modified FROM `tab{DT}`
            WHERE campaign_no = %s AND warehouse = %s FOR UPDATE""",
        (int(no), warehouse), as_dict=True)
    return r[0] if r else None


def _ensure_row(no, warehouse):
    """Created and committed BEFORE it is locked. Locking a row that is not
    there yet locks the gap around it, and two first counts of neighbouring
    shelves would then deadlock on each other's insert."""
    if frappe.db.exists(DT, {"campaign_no": int(no), "warehouse": warehouse}):
        return
    try:
        frappe.get_doc({"doctype": DT, "campaign_no": int(no), "warehouse": warehouse,
                        "status": FIRST, "data": "{}"}).insert(ignore_permissions=True)
        frappe.db.commit()
    except Exception:
        # Somebody else's first count created it a moment ago. If it was
        # anything else, the lock below finds no row and says so.
        frappe.db.rollback()
        frappe.clear_messages()


def _save(row, data, status, reco=None):
    vals = {"data": json.dumps(data, ensure_ascii=False, default=str), "status": status}
    if reco is not None:
        vals["reco"] = reco
    frappe.db.set_value(DT, row.name, vals)
    row.status, row.data = status, vals["data"]
    if reco is not None:
        row.reco = reco


def started_shelves():
    """Shelves a blind count has begun and not posted. Somebody has touched
    every piece on them, so their book is no longer an unverified source to
    pull another shelf's found units from."""
    doc = active()
    if not doc:
        return set()
    return {r[0] for r in frappe.db.sql(
        f"SELECT warehouse FROM `tab{DT}` WHERE campaign_no = %s AND status <> %s",
        (int(doc.campaign_no), FIRST))}


def extra_shelves(no, scope):
    """Shelves outside the frozen scope that somebody counted anyway (stock
    nobody had recorded). One walk is no result, so they join the campaign:
    otherwise the second person never sees them and the count just sits there."""
    keep = set(scope)
    return sorted(r[0] for r in frappe.db.sql(
        f"SELECT warehouse FROM `tab{DT}` WHERE campaign_no = %s AND status <> %s",
        (int(no), FIRST)) if r[0] not in keep)


def _canon(warehouse):
    """The shelf's own spelling. MariaDB matches "b1c - jm"; the campaign's
    scope, a Python set, does not."""
    warehouse = (warehouse or "").strip()
    return frappe.db.get_value("Warehouse", warehouse, "name") or warehouse


# ── what the system knew at the moment of a count ─────────────────────────

def _book(warehouse):
    return {r[0]: int(r[1] or 0) for r in frappe.db.sql(
        "SELECT item_code, actual_qty FROM `tabBin` WHERE warehouse = %s AND actual_qty <> 0",
        (warehouse,))}


def _totes(warehouse):
    """Pieces scanned off this shelf whose Delivery Note has not posted. Only
    portal scans count (a desk list fills picked_qty with nobody at the shelf),
    and only lists of the last three days: an abandoned one holds no tote.

    A list turns Completed on its FIRST Delivery Note, so the orders after it
    are asked one by one. Two hours later an order still without one is not
    late, it is never getting one (exchanges ship without a Delivery Note)."""
    return {r[0]: int(r[1] or 0) for r in frappe.db.sql(
        """SELECT pli.item_code, SUM(pli.custom_scanned_qty * COALESCE(pli.conversion_factor, 1))
           FROM `tabPick List Item` pli
           JOIN `tabPick List` pl ON pl.name = pli.parent
           WHERE pli.warehouse = %s AND pli.custom_scanned_qty > 0
             AND pl.creation >= DATE_SUB(%s, INTERVAL 3 DAY)
             AND (pl.docstatus = 0
                  OR (pl.docstatus = 1
                      AND (COALESCE(pl.status, '') <> 'Completed'
                           OR pl.modified >= DATE_SUB(%s, INTERVAL 2 HOUR))
                      AND NOT EXISTS (
                          SELECT 1 FROM `tabDelivery Note` dn
                          JOIN `tabDelivery Note Item` dni ON dni.parent = dn.name
                          WHERE dn.pick_list = pl.name AND dn.docstatus = 1
                            AND dni.against_sales_order = pli.sales_order)))
           GROUP BY pli.item_code""", (warehouse, now_datetime(), now_datetime())) if int(r[1] or 0)}


def _moved(warehouse, since):
    """Net ledger movement on the shelf after `since`, real pieces only."""
    from logistics_portal.api.cycle_count import _own_sql
    return {r[0]: int(r[1] or 0) for r in frappe.db.sql(
        f"""SELECT item_code, SUM(actual_qty) FROM `tabStock Ledger Entry`
            WHERE warehouse = %s AND is_cancelled = 0
              AND voucher_type != 'Stock Reconciliation' AND voucher_no NOT IN {_own_sql()}
              AND TIMESTAMP(posting_date, posting_time) > %s
            GROUP BY item_code""", (warehouse, since)) if int(r[1] or 0)}


def _salt():
    return str(frappe.local.conf.get("encryption_key") or frappe.local.site)


def _seal(warehouse, item, book, totes):
    """A stamp of what should be standing on the shelf, sent with the sheet and
    returned with the count. Equal stamps mean nothing moved while the person
    was counting; the number itself cannot be read out of it."""
    n = int(book.get(item, 0)) - int(totes.get(item, 0))
    return hashlib.sha256(f"{_salt()}|{warehouse}|{item}|{n}".encode()).hexdigest()[:12]


# ── the comparison ────────────────────────────────────────────────────────

def _n(p, item):
    """What pass `p` says the ledger should have held at the first walk."""
    return (int(p["counts"].get(item, 0)) + int(p["tote"].get(item, 0))
            - int(p["moved"].get(item, 0)))


def _b(p, item):
    """What the ledger did hold, brought back to the same moment."""
    return int(p["book"].get(item, 0)) - int(p["moved"].get(item, 0))


def _items(data):
    out = {}
    for p in data["passes"][:2]:
        for i in p["counts"]:
            out[i] = 1
    return [*out]


def _disputed(data):
    a, b = data["passes"][:2]
    return [i for i in _items(data) if _n(a, i) != _n(b, i)]


def _final(data, item):
    """The agreed number, or None while there is not one."""
    ps = data["passes"]
    ruled = (data.get("ruled") or {}).get(item)
    if ruled:
        return _n(ps[int(ruled["pass"]) - 1], item)
    if len(ps) < 2:
        return None
    vals = [_n(ps[0], item), _n(ps[1], item)]
    if vals[0] == vals[1]:
        return vals[0]
    if len(ps) > 2 and _n(ps[2], item) in vals:
        return _n(ps[2], item)
    return None


def _undecided(data):
    return [i for i in _items(data) if _final(data, i) is None]


def _price(data, warehouse):
    """Cost of every item the count and the book disagree on, kept once so the
    differences screen never prices a thousand lines at read time."""
    from logistics_portal.api.cycle_count import _rate_for
    rates = data.setdefault("rate", {})
    want = {i for i in _items(data) if i not in rates
            and len({x for p in data["passes"] for x in (_n(p, i), _b(p, i))}) > 1}
    if not want:
        return
    bins = {r.item_code: r for r in frappe.db.sql(
        "SELECT item_code, valuation_rate FROM `tabBin` WHERE warehouse = %s AND item_code IN %s",
        (warehouse, tuple(want)), as_dict=True)}
    for i in want:
        rates[i] = round(float(_rate_for(i, bins.get(i))[0] or 0), 2)


def _value(data):
    """(lost, found) in MAD over the agreed lines."""
    lost = found = 0.0
    for i in _items(data):
        n = _final(data, i)
        if n is None:
            continue
        v = (n - _b(data["passes"][1], i)) * float((data.get("rate") or {}).get(i, 0))
        if v < 0:
            lost -= v
        else:
            found += v
    return lost, found


# ── posting ───────────────────────────────────────────────────────────────

def _settle(row, data, approved=False):
    """Everything counted: decide what happens to the shelf next. Commits."""
    if _undecided(data):
        _save(row, data, DISPUTE if len(data["passes"]) > 2 else THIRD)
        frappe.db.commit()
        return
    from logistics_portal.api.cycle_count import big_threshold
    if not approved and max(_value(data)) > big_threshold():
        _save(row, data, APPROVAL)
        frappe.db.commit()
        return
    _save(row, data, POSTING)
    frappe.db.commit()
    _post(row, data)


def _post(row, data):
    """Hand the agreed quantities to the ordinary count, which knows batches,
    pulls, reservations and rates. The walk is already saved: whatever happens
    here, nobody has to count the shelf again."""
    from logistics_portal.api import campaign, cycle_count
    wh = row.warehouse
    moved = _moved(wh, data["passes"][0]["at"])
    counts = [{"item_code": i, "qty": max(0, _final(data, i) + moved.get(i, 0))}
              for i in _items(data)]
    status, reco = POSTED, ""
    data["held"] = None
    was = frappe.flags.lp_blind_post
    frappe.flags.lp_blind_post = True
    try:
        res = {"clean": True}
        if counts:
            res = cycle_count.submit_count(wh, counts=counts, note="blind count")
        reco = res.get("draft") or ""
        data["moves"] = [{"item": m.get("item"), "qty": int(m.get("qty") or 0),
                          "from": m.get("from"), "to": m.get("to"),
                          "pulled": bool(m.get("pulled"))}
                         for m in [*(res.get("pulled") or []), *(res.get("moveList") or [])]]
        if reco and not res.get("posted"):
            if frappe.db.get_value("Stock Reconciliation", reco, "docstatus") == 0:
                status = HELD
                data["held"] = {"kind": res.get("held") or "queue",
                                "reason": res.get("heldReason") or ""}
            else:
                reco = ""        # moves covered every difference; nothing was left to post
    except Exception as e:
        frappe.db.rollback()
        frappe.log_error(f"{e}\n\n{frappe.get_traceback()[-1800:]}", f"blind_count._post {wh}")
        status = HELD
        data["held"] = {"kind": "error", "reason": cycle_count._reason(e)}
    finally:
        frappe.flags.lp_blind_post = was
    try:
        frappe.clear_messages()   # a refusal is the manager's to read, not the counter's
    except Exception:
        pass
    data["done_at"] = str(now_datetime())[:19]
    _save(row, data, status, reco)
    frappe.db.commit()
    if status == POSTED:
        campaign.maybe_close()


# ── the counter's screen ──────────────────────────────────────────────────

def _open_or_throw():
    from logistics_portal.api.cycle_count import _gate
    _gate()
    doc = active()
    if not doc:
        frappe.throw("lp:blindClosed")
    return doc


def _stage_for(row, user):
    """What this person can do on this shelf: first | second | third | mine |
    done. `mine` comes first and never changes: a shelf that turned "done" for
    its counter, or failed to, would be telling them whether they matched."""
    if not row:
        return FIRST
    if user in [p["by"] for p in _data(row.data)["passes"]]:
        return "mine"
    return row.status if row.status in (FIRST, SECOND, THIRD) else "done"


@frappe.whitelist()
def boot():
    """Is a blind campaign running, and what is left for ME on it."""
    from logistics_portal.api.campaign import _disabled, _walk_scope
    from logistics_portal.api.cycle_count import _gate, _is_manager, _zone_of
    _gate()
    doc = active()
    if not doc:
        return {"active": False, "canSeeBook": _is_manager()}
    rows = {r.warehouse: r for r in _rows(doc.campaign_no)}
    scope = _walk_scope(doc)
    off = _disabled(scope)
    scope = [w for w in scope if w not in off]
    walk = {}
    if scope and frappe.get_meta("Warehouse").has_field("custom_walk_order"):
        walk = dict(frappe.db.sql(
            "SELECT name, COALESCE(custom_walk_order, 0) FROM `tabWarehouse` WHERE name IN %s",
            (tuple(scope),)))
    user = frappe.session.user
    return {
        "active": True, "no": doc.campaign_no, "canSeeBook": _is_manager(),
        "shelves": [{"warehouse": w, "short": w.replace(" - JM", ""), "zone": _zone_of(w),
                     "walk": int(walk.get(w) or 0), "stage": _stage_for(rows.get(w), user)}
                    for w in scope],
    }


def _sheet_items(codes, warehouse, book, totes):
    """Identity only, and the seal. Sorted by SKU: any other order (the old sheet is sorted
    by quantity) would whisper the number that was withheld."""
    if not codes:
        return []
    rows = frappe.db.sql(
        """SELECT name, custom_sku, item_name, image FROM `tabItem` WHERE name IN %s""",
        (tuple(codes),), as_dict=True)
    out = [{"itemCode": r.name, "sku": r.custom_sku or "", "name": r.item_name or r.name,
            "image": r.image or "", "seal": _seal(warehouse, r.name, book, totes)} for r in rows]
    out.sort(key=lambda r: (r["sku"] or r["itemCode"]).lower())
    return out


@frappe.whitelist(methods=["POST"])
def open_shelf(warehouse):
    """The sheet: what is on the shelf, never how many."""
    from logistics_portal.api.cycle_count import _valid_bin
    doc = _open_or_throw()
    warehouse = _canon(warehouse)
    if not _valid_bin(warehouse):
        frappe.throw(f"{warehouse} is not a countable bin.")
    row = frappe.db.sql(
        f"SELECT name, warehouse, status, reco, data FROM `tab{DT}` WHERE campaign_no = %s AND warehouse = %s",
        (int(doc.campaign_no), warehouse), as_dict=True)
    row = row[0] if row else None
    stage = _stage_for(row, frappe.session.user)
    if stage in ("mine", "done"):
        return {"ok": False, "reason": stage, "warehouse": warehouse}
    book, totes = _book(warehouse), _totes(warehouse)
    codes = _disputed(_data(row.data)) if stage == THIRD else [*book]
    return {"ok": True, "warehouse": warehouse, "stage": stage, "no": doc.campaign_no,
            "rows": _sheet_items(codes, warehouse, book, totes)}


@frappe.whitelist(methods=["POST"])
def submit(warehouse, counts, note=None):
    """One person's count. The answer says it was recorded, and never whether
    it matched: that is the one thing the next person must not hear."""
    from logistics_portal.api.cycle_count import _valid_bin
    doc = _open_or_throw()
    warehouse = _canon(warehouse)
    if not _valid_bin(warehouse):
        frappe.throw(f"{warehouse} is not a countable bin.")
    if isinstance(counts, str):
        counts = json.loads(counts)
    got, seals = {}, {}
    for c in counts or []:
        code = (c.get("item_code") or "").strip()
        q = c.get("qty")
        if not code or q in (None, "") or float(q) != int(float(q)) or not 0 <= int(float(q)) <= 100000:
            frappe.throw("lp:blindBadLine")
        got[code] = int(float(q))
        seals[code] = c.get("seal") or ""
    if len(got) > 500:
        frappe.throw("Too many lines for one count.")
    if got:
        known = {r[0] for r in frappe.db.sql("SELECT name FROM `tabItem` WHERE name IN %s", (tuple(got),))}
        if set(got) - known:
            frappe.throw(f"Unknown item: {sorted(set(got) - known)[0]}")

    _ensure_row(doc.campaign_no, warehouse)
    row = _lock(doc.campaign_no, warehouse)
    if not row:
        frappe.throw("Could not open this shelf's count. Try again.")
    data = _data(row.data)
    stage = _stage_for(row, frappe.session.user)
    if stage in ("mine", "done"):
        # A retry after a lost answer lands here too: the count is in.
        frappe.db.rollback()
        return {"ok": False, "reason": stage, "warehouse": warehouse}

    book, totes = _book(warehouse), _totes(warehouse)
    need = _disputed(data) if stage == THIRD else [*book]
    missing = [i for i in need if i not in got]
    if missing:
        # A line the sheet did not have (a put-away landed meanwhile): ask for
        # it, rather than read silence as zero.
        frappe.db.rollback()
        return {"ok": False, "reason": "missing",
                "rows": _sheet_items(missing, warehouse, book, totes)}
    if stage == THIRD:
        got = {i: got[i] for i in need}
    # Something left or reached the shelf after this person opened it: nobody
    # can say whether they counted it before or after, so those lines are
    # counted again. A line they added themselves had nothing on the books.
    stirred = [i for i in got
               if (seals[i] or _seal(warehouse, i, {}, {})) != _seal(warehouse, i, book, totes)]
    if stirred:
        frappe.db.rollback()
        return {"ok": False, "reason": "moved",
                "rows": _sheet_items(stirred, warehouse, book, totes)}

    at = str(now_datetime())
    data["passes"].append({
        "by": frappe.session.user, "at": at, "counts": got,
        "book": {i: book[i] for i in book},
        "tote": totes,
        "moved": _moved(warehouse, data["passes"][0]["at"]) if data["passes"] else {},
        "note": (note or "").strip()[:200],
    })
    _price(data, warehouse)
    if len(data["passes"]) == 1:
        _save(row, data, SECOND)
        frappe.db.commit()
    else:
        _settle(row, data)
    return {"ok": True, "warehouse": warehouse}


# ── campaign progress ─────────────────────────────────────────────────────

def campaign_counts(no, scope):
    """The campaign's {bin: {at, by, team, reco, pending}} for a blind run. A
    shelf counts as done when two people's agreed number has posted, so a
    one-line fix no longer passes for a walked shelf."""
    keep, out = set(scope), {}
    for r in _rows(no):
        if r.warehouse not in keep or r.status in (FIRST, SECOND, THIRD):
            continue
        ps = _data(r.data)["passes"]
        status, reco = _live(r)
        out[r.warehouse] = {
            "at": str(ps[-1]["at"])[:16], "by": ps[-1]["by"], "team": [p["by"] for p in ps],
            "reco": reco, "pending": status != POSTED}
    return out


def _live(row):
    """(status, reconciliation) as they stand now. A held shelf's draft can be
    approved, or thrown away, from the ordinary queue, so what became of it is
    read instead of trusting the last word written here."""
    if row.status == HELD and row.reco:
        ds = frappe.db.get_value("Stock Reconciliation", row.reco, "docstatus")
        # A thrown-away draft's number is given to the next count, which can be
        # another shelf's: that document says nothing about this one.
        if ds is not None and not frappe.db.exists(
                "Stock Reconciliation Item", {"parent": row.reco, "warehouse": row.warehouse}):
            ds = None
        if ds != 0:
            return POSTED, row.reco if ds == 1 else ""
    return row.status, row.reco or ""


# ── the manager's differences ─────────────────────────────────────────────

def _name_of(users):
    if not users:
        return {}
    names = dict(frappe.db.sql(
        "SELECT name, COALESCE(NULLIF(full_name, ''), name) FROM `tabUser` WHERE name IN %s",
        (tuple(users),)))
    return {u: names.get(u) or u.split("@")[0] for u in users}


def _stuck(row):
    """Left in the middle of posting (a restart): nothing will move it on."""
    return (row.status == POSTING
            and frappe.utils.time_diff_in_seconds(now_datetime(), row.modified) > 600)


def _stake(data):
    """MAD the manager's decision is about: the larger side of a difference,
    plus how far apart the counts are on the lines nobody has settled."""
    open_ = sum((max(v) - min(v)) * float((data.get("rate") or {}).get(i, 0))
                for i in _undecided(data)
                for v in [[_n(p, i) for k, p in enumerate(data["passes"])
                           if k < 2 or i in p["counts"]]])
    return round(max(_value(data)) + open_) if len(data["passes"]) > 1 else 0


def _board(no, walked):
    """Every shelf of the campaign in walking order, whatever state it is in.

    todo → one (waits for the second person) → same | diff, and `need` while
    it waits for the manager. `diff` says the two counts differed and stays
    after a third settles it: `done` tells the two apart."""
    from logistics_portal.api.campaign import _disabled, _walk_scope
    from logistics_portal.api.cycle_count import _zone_of
    name = frappe.db.get_value(CAMPAIGN_DT, {"campaign_no": no}, "name")
    if not name:
        return [], False
    doc = frappe.get_doc(CAMPAIGN_DT, name)
    scope = _walk_scope(doc)
    off = _disabled(scope)
    scope = [w for w in scope if w in walked or w not in off]
    order = {}
    if scope and frappe.get_meta("Warehouse").has_field("custom_walk_order"):
        order = dict(frappe.db.sql(
            "SELECT name, COALESCE(custom_walk_order, 0) FROM `tabWarehouse` WHERE name IN %s",
            (tuple(scope),)))
    return [{"warehouse": w, "shelf": w.replace(" - JM", ""), "zone": _zone_of(w),
             "walk": int(order.get(w) or 0), **(walked.get(w) or {"state": "todo"})}
            for w in scope], doc.status == "Open"


@frappe.whitelist()
def differences(no=None, matched=0, shelf=None):
    """Every line where the shelf and the system disagree, or the two counters
    do, live. All numbers of a line are brought to the moment of its first
    count, so they can be read against each other; `raw` keeps what each person
    actually typed. `agree` is count 1 against count 2, whatever the system
    says (None before the second). Lines where all three agree are most of a
    warehouse: they are only counted, and listed when `matched` asks, or for
    the one `shelf` (its full warehouse name) somebody opened on the board."""
    from logistics_portal.api.cycle_count import _control_gate, _zone_of, big_threshold
    _control_gate()
    if not ready():
        return {"no": None, "lines": [], "shelves": []}
    no = cint(no) or cint((frappe.db.sql(
        f"SELECT MAX(campaign_no) FROM `tab{CAMPAIGN_DT}` WHERE blind = 1")[0][0]) or 0)
    if not no:
        return {"no": None, "lines": [], "shelves": []}

    lines, shelves, zones, people = [], [], {}, {}
    plus, minus, pulled, cost = {}, {}, {}, {}
    matched, pairs, walked, now = cint(matched), {"same": 0, "diff": 0}, {}, now_datetime()
    for r in _rows(no):
        data = _data(r.data)
        ps = data["passes"]
        if not ps:
            continue
        status, reco = _live(r)
        short, zone = r.warehouse.replace(" - JM", ""), _zone_of(r.warehouse)
        whole = matched or r.warehouse == shelf
        apart = _disputed(data) if len(ps) > 1 else []
        walked[r.warehouse] = {
            "id": r.name, "by": [p["by"] for p in ps], "lines": len(_items(data)),
            "diff": len(apart), "done": status == POSTED,
            "wait": int(frappe.utils.time_diff_in_seconds(now, ps[-1]["at"]) // 60),
            "state": ("one" if status == SECOND else
                      "need" if status in (DISPUTE, APPROVAL, HELD) or _stuck(r) else
                      "diff" if apart else "same")}
        for p in ps:
            w = people.setdefault(p["by"], {"user": p["by"], "shelves": 0, "lines": 0, "right": 0, "judged": 0})
            w["shelves"] += 1
            w["lines"] += len(p["counts"])
        z = zones.setdefault(zone, {"zone": zone, "shelves": 0, "lines": 0, "exact": 0})
        rates = data.get("rate") or {}
        moved_in = {}
        for m in data.get("moves") or []:
            moved_in.setdefault(m["item"], []).append(m)
            if m.get("pulled"):
                pulled[m["item"]] = pulled.get(m["item"], 0) + int(m["qty"])
        net = 0.0
        for i in _items(data):
            fin = _final(data, i)
            tote = int(ps[0]["tote"].get(i, 0))
            ref = ps[1] if len(ps) > 1 else ps[0]
            system = _b(ref, i)
            shown = fin if fin is not None else _n(ps[0], i)
            delta = shown - system
            if fin is not None:
                z["lines"] += 1
                z["exact"] += 0 if delta else 1
                for k, p in enumerate(ps):
                    # An unlisted piece one of them walked past is a miss too.
                    if k < 2 or i in p["counts"]:
                        people[p["by"]]["judged"] += 1
                        people[p["by"]]["right"] += 1 if _n(p, i) == fin else 0
                if delta > 0:
                    plus[i] = plus.get(i, 0) + delta
                elif delta < 0:
                    minus[i] = minus.get(i, 0) - delta
                net += delta * float(rates.get(i, 0))
                if delta:
                    cost[i] = max(cost.get(i, 0.0), float(rates.get(i, 0)))
            agree = _n(ps[0], i) == _n(ps[1], i) if len(ps) > 1 else None
            if agree is not None:
                pairs["same" if agree else "diff"] += 1
            if fin is not None and not delta and agree and not whole:
                continue
            if fin is None and len(ps) < 2 and not delta and not whole:
                continue
            state = ("final" if fin is not None else
                     "second" if len(ps) < 2 else "third" if len(ps) < 3 else "dispute")
            lines.append({
                "id": r.name, "shelf": short, "zone": zone, "item": i, "state": state,
                "status": status, "agree": agree, "system": system - tote,
                "counts": [{"n": _n(p, i) - tote, "raw": int(p["counts"].get(i, 0)),
                            "by": p["by"]} if (k < 2 or i in p["counts"]) else None
                           for k, p in enumerate(ps)],
                "final": fin - tote if fin is not None else None,
                "delta": delta, "rate": float(rates.get(i, 0)),
                "value": round(delta * float(rates.get(i, 0))),
                "reco": reco, "ruled": (data.get("ruled") or {}).get(i),
                "moves": moved_in.get(i) or [],
            })
        z["shelves"] += 1
        if status in _WAITS_FOR_MANAGER:
            lost_v, found_v = _value(data)
            shelves.append({"id": r.name, "shelf": short, "warehouse": r.warehouse,
                            "status": status, "reco": reco, "stuck": _stuck(r),
                            "value": round(net), "stake": _stake(data),
                            "lost": round(lost_v), "found": round(found_v), "lines": len(_undecided(data)) if status == DISPUTE else 0,
                            "held": data.get("held") or None,
                            "by": [p["by"] for p in ps]})

    # A piece missing here and extra there was put down in the wrong place. It
    # can only be known across shelves, so it is said here and not at posting.
    # What the posting already pulled from another shelf is the same thing with
    # the other shelf's side settled in advance.
    both = {i: min(plus.get(i, 0), minus.get(i, 0)) for i in set(plus) & set(minus)}
    lost = {i: q - both.get(i, 0) for i, q in minus.items()}
    found = {i: max(0, q - both.get(i, 0) - pulled.get(i, 0)) for i, q in plus.items()}
    codes = {l["item"] for l in lines}
    info = {}
    if codes:
        info = {r.name: r for r in frappe.db.sql(
            "SELECT name, custom_sku, item_name, image FROM `tabItem` WHERE name IN %s",
            (tuple(codes),), as_dict=True)}
    names = _name_of([*people])
    for l in lines:
        it = info.get(l["item"]) or {}
        l["sku"], l["name"], l["image"] = it.get("custom_sku") or "", it.get("item_name") or l["item"], it.get("image") or ""
        l["kind"] = ("misplaced" if l["state"] == "final" and l["delta"] and (both.get(l["item"]) or l["moves"])
                     else "missing" if l["delta"] < 0 else "extra" if l["delta"] > 0 else "open")
        for c in l["counts"]:
            if c:
                c["by"] = names.get(c["by"], c["by"])
    shelves.sort(key=lambda s: -s["stake"])
    board, is_open = _board(no, walked)
    for s in [*shelves, *walked.values()]:
        s["by"] = [names.get(u, u) for u in s["by"]]
    for s in board:
        s.update(walked.get(s["warehouse"]) or {})
    lines.sort(key=lambda l: (-abs(l["value"]), -abs(l["delta"])))
    who = sorted(people.values(), key=lambda p: -p["lines"])
    for p in who:
        p["name"] = names.get(p["user"], p["user"])
        p["accuracy"] = round(100.0 * p["right"] / p["judged"], 1) if p["judged"] else None
        p.pop("user")
    for z in zones.values():
        z["accuracy"] = round(100.0 * z["exact"] / z["lines"], 1) if z["lines"] else None
    total = sum(z["lines"] for z in zones.values())
    return {
        "no": no, "lines": lines, "shelves": shelves, "people": who,
        "zones": sorted(zones.values(), key=lambda z: z["zone"]),
        "threshold": big_threshold(), "pairs": pairs, "board": board, "open": is_open,
        "totals": {
            "lines": total,
            "accuracy": round(100.0 * sum(z["exact"] for z in zones.values()) / total, 1) if total else None,
            "missing": sum(lost.values()), "extra": sum(found.values()),
            "misplaced": sum(both.values()) + sum(pulled.values()),
            "lost": round(sum(q * cost.get(i, 0) for i, q in lost.items())),
            "found": round(sum(q * cost.get(i, 0) for i, q in found.items()))},
    }


def _manager_row(id, statuses):
    from logistics_portal.api.cycle_count import _control_gate
    _control_gate()
    r = frappe.db.sql(
        f"""SELECT name, campaign_no, warehouse, status, reco, data, modified FROM `tab{DT}`
            WHERE name = %s FOR UPDATE""", (cint(id),), as_dict=True)
    if not r:
        frappe.throw("lp:blindGone")
    r = r[0]
    if r.status not in statuses and not (_stuck(r) and HELD in statuses):
        frappe.throw("lp:blindGone")
    return r


@frappe.whitelist(methods=["POST"])
def rule(id, item, pick):
    """Three counts, no two alike: the manager says which one stands."""
    row = _manager_row(id, (DISPUTE,))
    data = _data(row.data)
    if item not in _undecided(data) or not 1 <= cint(pick) <= len(data["passes"]):
        frappe.throw("lp:blindGone")
    data.setdefault("ruled", {})[item] = {"pass": cint(pick), "by": frappe.session.user}
    if _undecided(data):
        _save(row, data, DISPUTE)
        frappe.db.commit()
    else:
        _settle(row, data)
    return {"ok": True}


@frappe.whitelist(methods=["POST"])
def approve(id):
    """A large difference the manager accepts, or a refused posting retried."""
    row = _manager_row(id, (APPROVAL, HELD))
    data = _data(row.data)
    if row.status == HELD and row.reco:
        # Its draft is alive in the ordinary queue, which knows what it needs
        # (a rate, a pair). Two drafts of one shelf would post it twice.
        frappe.throw("lp:blindInQueue")
    data["approved"] = {"by": frappe.session.user, "at": str(now_datetime())[:19]}
    _settle(row, data, approved=True)
    row = frappe.db.get_value(DT, row.name, ["status", "data"], as_dict=True)
    return {"ok": True, "status": row.status, "held": _data(row.data).get("held")}


@frappe.whitelist(methods=["POST"])
def recount(id):
    """Send a shelf back to its first count. What was counted is kept aside."""
    row = _manager_row(id, (SECOND, THIRD, DISPUTE, APPROVAL, HELD))
    if row.status == HELD and row.reco:
        frappe.throw("lp:blindInQueue")
    data = _data(row.data)
    keep = [*(data.get("voided") or []),
            {"at": str(now_datetime())[:19], "by": frappe.session.user, "passes": data["passes"]}]
    _save(row, {"passes": [], "voided": keep[-3:]}, FIRST, "")
    frappe.db.commit()
    return {"ok": True}
