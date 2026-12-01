"""Souk performance (/souk/performance): what the souk buys, how it sells,
where it is stuck, and what to buy again.

One row per product we bought through the souk: every Purchase Order to a
stall in the "Souk Suppliers" group, or carrying custom_souk_product (a
rebuy). A souk card (LP Souk Product) groups its variants; an item bought
again with no card is its own row.

The numbers, and where each one comes from:
- bought / received: the souk POs (qty, received_qty); a PO not yet fully
  received is "on the way" and counts toward the restock.
- ordered / cancelled / shipped: Sales Order Items since the first souk PO.
  Cancelled = a cancelled SO (docstatus 2) or custom_sales_status Cancelled
  or Duplicated, the same fence slotting uses. Shipped = delivered_qty.
- returned: Delivery Note returns for the item.
- free: the availability contract's sellable total (picking.availability,
  scope "sell") less the live orders still waiting to ship: the pieces
  nobody has been promised (see _stock for why not the contract's free()).
- daily rate: live orders over the last RATE_DAYS days, or since the first
  sale when that is shorter. Demand, not shipments: an order waiting on
  stock still asks for a piece.
- cover = free / rate. The restock buys what lead time plus COVER_DAYS of
  selling need, less what is free and what is still on the way:
      qty = ceil(rate × (lead + COVER_DAYS) − free − onTheWay)
- Shopify: status and publishedAt per product, one batched query, cached.
  A product with stock that Shopify does not sell is the first thing shown
  (JY104 was archived on 2026-12-01 with 85 pieces on the shelf).

run_alert() pages the buyers and managers at 09:00 with what to buy again
and what sits unsellable.
"""

import json
import math

import frappe
from frappe.utils import add_days, cint, flt, getdate, now_datetime, nowdate

from logistics_portal.api import souk as S

COVER_DAYS = 5          # Ahmed, 2026-12-01: five days of selling on the shelf.
LEAD_DAYS = 1           # Derb Omar: bought one day, on the shelf the next.
RATE_DAYS = 7
SLOW_COVER = 30         # more than a month of stock at today's pace
NEW_DAYS = 3            # a product live for less than this is not "stale" yet
CACHE_KEY = "lp_souk_perf_shopify"
CANCELLED = ("Cancelled", "Duplicated")


def _gate():
    if S._role() not in ("manager", "sourcing", "accountant") and not S._is_accountant():
        frappe.throw("Not authorized for souk performance.", frappe.PermissionError)


# --- the rows -----------------------------------------------------------------

def _po_lines():
    return frappe.db.sql(
        """SELECT po.name po, po.supplier, po.owner, po.transaction_date d, po.status,
                  IFNULL(po.custom_souk_product, '') product,
                  poi.item_code, poi.qty, poi.received_qty, poi.rate, poi.amount
           FROM `tabPurchase Order` po
           JOIN `tabPurchase Order Item` poi ON poi.parent = po.name
           JOIN `tabSupplier` s ON s.name = po.supplier
           WHERE po.docstatus = 1
             AND (s.supplier_group = %s OR IFNULL(po.custom_souk_product, '') != '')
           ORDER BY po.transaction_date, po.creation""", (S.SUPPLIER_GROUP,), as_dict=True)


def _sales(codes, since):
    """item → ordered / cancelled / shipped / open / money, and live orders
    per day for the rate."""
    out = {c: {"ordered": 0.0, "cancelled": 0.0, "shipped": 0.0, "open": 0.0, "money": 0.0,
               "orders": 0, "first": None, "recent": 0.0} for c in codes}
    rows = frappe.db.sql(
        """SELECT soi.item_code ic, so.docstatus ds, IFNULL(so.custom_sales_status, '') st,
                  so.status, so.creation, soi.qty, soi.delivered_qty dq, soi.base_net_rate rate
           FROM `tabSales Order Item` soi JOIN `tabSales Order` so ON so.name = soi.parent
           WHERE soi.item_code IN %s AND so.creation >= %s AND so.docstatus > 0""",
        (tuple(codes), str(since)), as_dict=True)
    recent_from = add_days(now_datetime(), -RATE_DAYS)
    for r in rows:
        o = out[r.ic]
        q = flt(r.qty)
        if r.ds == 2 or r.st in CANCELLED:
            o["cancelled"] += q
            continue
        o["ordered"] += q
        o["orders"] += 1
        o["shipped"] += flt(r.dq)
        o["money"] += flt(r.dq) * flt(r.rate)
        if r.status not in ("Closed", "Completed"):
            o["open"] += max(0.0, q - flt(r.dq))
        if not o["first"] or r.creation < o["first"]:
            o["first"] = r.creation
        if r.creation >= recent_from:
            o["recent"] += q
    for r in frappe.db.sql(
            """SELECT dni.item_code ic, SUM(ABS(dni.qty)) q FROM `tabDelivery Note Item` dni
               JOIN `tabDelivery Note` dn ON dn.name = dni.parent
               WHERE dn.docstatus = 1 AND dn.is_return = 1 AND dni.item_code IN %s
                 AND dn.posting_date >= %s GROUP BY dni.item_code""",
            (tuple(codes), str(getdate(since))), as_dict=True):
        out[r.ic]["returned"] = flt(r.q)
    return out


def _stock(codes, open_qty):
    """item → free (not promised to anyone), on hand, and where the pieces
    physically are: shelf / receiving / studio / elsewhere.

    Free starts from the availability contract's sellable total (shelf stock
    less Bin reservations and open pick drafts), then takes off every live
    order still waiting to ship. The contract answers "may THIS order take a
    piece", which hands a waiting order's piece back to it; the restock asks
    "how many are nobody's yet". Measured 2026-12-01 on JY104: 85 sellable,
    4 under SREs, 16 waiting in orders. The contract said 81, the truth for
    cover is 69. SREs belong to those same waiting orders, so they are not
    subtracted a second time."""
    from logistics_portal.api.picking import availability
    totals, _sre, _free = availability(codes, scope="sell")
    out = {c: {"free": max(0.0, flt(totals.get(c)) - flt(open_qty.get(c))), "onHand": 0.0,
               "receiving": 0.0, "studio": 0.0, "shelf": 0.0} for c in codes}
    for r in frappe.db.sql(
            """SELECT item_code ic, warehouse wh, actual_qty q FROM `tabBin`
               WHERE item_code IN %s AND actual_qty > 0""", (tuple(codes),), as_dict=True):
        o = out[r.ic]
        q = flt(r.q)
        o["onHand"] += q
        if r.wh == S.RECEIVING_WH:
            o["receiving"] += q
        elif r.wh == S.STUDIO_WH:
            o["studio"] += q
        else:
            o["shelf"] += q
    return out


def _landed(codes):
    """item → cost with transport: the receipt rows' valuation rate (it
    carries the Landed Cost Voucher), weighted by qty."""
    return {r.ic: flt(r.v) for r in frappe.db.sql(
        """SELECT pri.item_code ic, SUM(pri.valuation_rate * pri.stock_qty) / SUM(pri.stock_qty) v
           FROM `tabPurchase Receipt Item` pri JOIN `tabPurchase Receipt` pr ON pr.name = pri.parent
           WHERE pr.docstatus = 1 AND pri.item_code IN %s AND pri.stock_qty > 0
           GROUP BY pri.item_code""", (tuple(codes),), as_dict=True)}


_STATUS_Q = """
query($ids: [ID!]!) { nodes(ids: $ids) { ... on Product { id status publishedAt totalInventory } } }
"""


def _shopify(ids, fresh=False):
    """shopify product id → {status, publishedAt}. Cached 10 minutes; a
    Shopify that does not answer leaves the status unknown, never wrong."""
    ids = sorted({str(i) for i in ids if i})
    if not ids:
        return {}
    cache = frappe.cache()
    if not fresh:
        hit = cache.get_value(CACHE_KEY)
        if hit and set(ids) <= set(hit):
            return hit
    out = {}
    try:
        for i in range(0, len(ids), 50):
            gids = [f"gid://shopify/Product/{x}" for x in ids[i:i + 50]]
            for n in ((S._gql()(_STATUS_Q, {"ids": gids}).get("data") or {}).get("nodes") or []):
                if n and n.get("id"):
                    out[n["id"].rsplit("/", 1)[-1]] = {"status": n.get("status"),
                                                       "publishedAt": n.get("publishedAt")}
    except Exception:
        frappe.log_error(frappe.get_traceback()[:2000], "souk_perf shopify")
        return {}
    cache.set_value(CACHE_KEY, out, expires_in_sec=600)
    return out


def _status(p, lead):
    """The one word the row is read by."""
    if p["stockAny"] > 0 and p["shopify"] not in ("ACTIVE", None):
        return "offline"
    if p["rate"] > 0:
        if p["cover"] < lead + COVER_DAYS:
            return "buyNow"
        if p["cover"] > SLOW_COVER:
            return "slow"
        return "selling"
    if p["liveDays"] is not None and p["liveDays"] < NEW_DAYS:
        return "new"
    return "stale"


def compute(lead=LEAD_DAYS, fresh=False):
    lead = max(0, min(30, cint(lead)))
    lines = _po_lines()
    if not lines:
        return {"products": [], "totals": {}, "stalls": [], "buyers": [], "lead": lead,
                "coverDays": COVER_DAYS}
    codes = sorted({l.item_code for l in lines})
    since = min(getdate(l.d) for l in lines)

    # item → card: the card's variants first, then the PO's own link.
    cards = {c.name: c for c in frappe.get_all(
        S.DT_PRODUCT, filters={"stage": ["!=", "dropped"]},
        fields=["name", "title", "stage", "shopify_product_id", "variants_json", "ref_image", "published_at"],
        limit_page_length=0)}
    card_of = {}
    for c in cards.values():
        for v in (S._loads(c.variants_json) or []):
            if v.get("itemCode"):
                card_of[v["itemCode"]] = c.name
    for l in lines:
        if l.product and l.product in cards:
            card_of.setdefault(l.item_code, l.product)

    meta = {r.name: r for r in frappe.db.sql(
        """SELECT name, item_name, custom_sku, image FROM `tabItem` WHERE name IN %s""",
        (tuple(codes),), as_dict=True)}
    sales = _sales(codes, since)
    stock = _stock(codes, {c: sales[c]["open"] for c in codes})
    landed = _landed(codes)

    items = {}
    for l in lines:
        it = items.setdefault(l.item_code, {"bought": 0.0, "received": 0.0, "onTheWay": 0.0, "spent": 0.0,
                                            "batches": []})
        it["bought"] += flt(l.qty)
        it["received"] += flt(l.received_qty)
        if l.status not in ("Closed", "Completed"):
            it["onTheWay"] += max(0.0, flt(l.qty) - flt(l.received_qty))
        it["spent"] += flt(l.amount)
        it["batches"].append({"po": l.po, "date": str(l.d), "stall": l.supplier, "by": l.owner,
                              "qty": flt(l.qty), "received": flt(l.received_qty), "rate": flt(l.rate)})

    shop = _shopify([c.shopify_product_id for c in cards.values() if c.shopify_product_id], fresh)
    today = getdate(nowdate())
    groups = {}
    for code, it in items.items():
        key = card_of.get(code) or code
        g = groups.setdefault(key, {"key": key, "card": key if key in cards else "", "variants": []})
        m = meta.get(code) or {}
        s, k = sales[code], stock[code]
        g["variants"].append({
            "itemCode": code, "sku": (m.get("custom_sku") or code), "name": m.get("item_name") or code,
            "image": m.get("image") or "", **it, **{x: s.get(x, 0) for x in
                                                    ("ordered", "cancelled", "shipped", "open", "money",
                                                     "returned", "recent", "orders")},
            "firstSale": str(s["first"])[:19] if s["first"] else None,
            **k, "landed": landed.get(code) or 0.0})

    products = []
    for g in groups.values():
        vs = g["variants"]
        c = cards.get(g["card"]) if g["card"] else None
        sumv = lambda f: sum(flt(v.get(f)) for v in vs)  # noqa: E731
        first_buy = min(b["date"] for v in vs for b in v["batches"])
        first_sale = min((v["firstSale"] for v in vs if v["firstSale"]), default=None)
        # The rate's window: the last RATE_DAYS days, or since the first sale
        # when that is shorter (a product live for two days is not judged on
        # seven).
        win = RATE_DAYS
        if first_sale:
            win = max(1, min(RATE_DAYS, (today - getdate(first_sale)).days + 1))
        sh = shop.get(str(c.shopify_product_id)) if c and c.shopify_product_id else None
        published = (sh or {}).get("publishedAt") or (str(c.published_at) if c and c.published_at else None)
        live_from = first_sale or published
        p = {
            "key": g["key"], "card": g["card"],
            "title": (c.title if c else None) or vs[0]["name"],
            "sku": vs[0]["sku"].split("-")[0] if len(vs) > 1 else vs[0]["sku"],
            "image": next((v["image"] for v in vs if v["image"]), "") or (c.ref_image if c else ""),
            "stage": c.stage if c else "",
            "shopify": (sh or {}).get("status") if c and c.shopify_product_id else None,
            "shopifyId": c.shopify_product_id if c else "",
            "shopifyUrl": S._shopify_admin_url(c.shopify_product_id) if c else "",
            "firstBuy": first_buy, "firstSale": first_sale,
            "liveDays": (today - getdate(str(live_from)[:10])).days if live_from else None,
            "variants": sorted(vs, key=lambda v: -flt(v["recent"])),
        }
        for f in ("bought", "received", "onTheWay", "spent", "ordered", "cancelled", "shipped", "open",
                  "money", "returned", "free", "onHand", "receiving", "studio", "shelf", "orders"):
            p[f] = sumv(f)
        p["stockAny"] = p["onHand"]
        p["rate"] = round(sumv("recent") / win, 2)
        p["cover"] = round(p["free"] / p["rate"], 1) if p["rate"] > 0 else None
        cost = sum(flt(v["landed"] or (v["spent"] / v["bought"] if v["bought"] else 0)) * flt(v["shipped"])
                   for v in vs)
        p["margin"] = round((p["money"] - cost) / p["money"] * 100) if p["money"] > 0 else None
        p["cancelRate"] = round(p["cancelled"] / (p["ordered"] + p["cancelled"]) * 100) \
            if (p["ordered"] + p["cancelled"]) else None
        p["sellThrough"] = round(p["shipped"] / p["received"] * 100) if p["received"] else None
        p["status"] = _status(p, lead)
        # The restock, per variant (a colour that sells is bought, one that
        # does not is not dragged along by the product's total).
        p["restock"] = []
        for v in vs:
            vr = flt(v["recent"]) / win
            need = math.ceil(vr * (lead + COVER_DAYS) - flt(v["free"]) - flt(v["onTheWay"])) if vr > 0 else 0
            if need > 0:
                unit = v["batches"][-1]["rate"]
                p["restock"].append({"itemCode": v["itemCode"], "sku": v["sku"], "qty": need,
                                     "cost": round(need * unit), "stall": v["batches"][-1]["stall"]})
        p["restockQty"] = sum(r["qty"] for r in p["restock"])
        p["restockCost"] = sum(r["cost"] for r in p["restock"])
        p["batches"] = sorted([dict(b, sku=v["sku"]) for v in vs for b in v["batches"]],
                              key=lambda b: b["date"], reverse=True)
        products.append(p)

    order = {"offline": 0, "buyNow": 1, "selling": 2, "new": 3, "slow": 4, "stale": 5}
    products.sort(key=lambda p: (order.get(p["status"], 9), -p["rate"], -p["spent"]))

    t = lambda f: round(sum(flt(p[f]) for p in products), 2)  # noqa: E731
    totals = {f: t(f) for f in ("spent", "bought", "received", "onTheWay", "ordered", "cancelled", "shipped",
                                 "open", "money", "returned", "onHand", "free", "receiving", "studio",
                                 "restockQty", "restockCost")}
    totals["products"] = len(products)
    totals["cancelRate"] = round(totals["cancelled"] / (totals["ordered"] + totals["cancelled"]) * 100) \
        if (totals["ordered"] + totals["cancelled"]) else None
    totals["stockValue"] = round(sum(flt(v["onHand"]) * flt(v["landed"] or (v["spent"] / v["bought"] if v["bought"] else 0))
                                     for p in products for v in p["variants"]))
    totals["byStatus"] = {}
    for p in products:
        totals["byStatus"][p["status"]] = totals["byStatus"].get(p["status"], 0) + 1

    stalls, buyers = {}, {}
    for p in products:
        for v in p["variants"]:
            share = {}
            for b in v["batches"]:
                share[b["stall"]] = share.get(b["stall"], 0) + b["qty"]
            for stall, q in share.items():
                s = stalls.setdefault(stall, {"stall": stall, "spent": 0.0, "bought": 0.0, "shipped": 0.0,
                                              "cancelled": 0.0, "pos": set(), "products": set()})
                f = q / v["bought"] if v["bought"] else 0
                s["bought"] += q
                s["shipped"] += flt(v["shipped"]) * f
                s["cancelled"] += flt(v["cancelled"]) * f
                s["products"].add(p["key"])
            for b in v["batches"]:
                s = stalls[b["stall"]]
                s["spent"] += b["qty"] * b["rate"]
                s["pos"].add(b["po"])
                u = buyers.setdefault(b["by"], {"user": b["by"], "spent": 0.0, "pos": set(), "products": set()})
                u["spent"] += b["qty"] * b["rate"]
                u["pos"].add(b["po"])
                u["products"].add(p["key"])
    for s in stalls.values():
        s["pos"], s["products"] = len(s["pos"]), len(s["products"])
        s["sellThrough"] = round(s["shipped"] / s["bought"] * 100) if s["bought"] else None
        s["label"] = frappe.db.get_value("Supplier", s["stall"], "supplier_name") or s["stall"]
    names = {r.name: r.full_name for r in frappe.get_all(
        "User", filters={"name": ["in", list(buyers) or [""]]}, fields=["name", "full_name"])}
    for u in buyers.values():
        u["pos"], u["products"] = len(u["pos"]), len(u["products"])
        u["name"] = names.get(u["user"]) or u["user"]

    return {"products": products, "totals": totals, "lead": lead, "coverDays": COVER_DAYS,
            "rateDays": RATE_DAYS, "since": str(since),
            "stalls": sorted(stalls.values(), key=lambda s: -s["spent"]),
            "buyers": sorted(buyers.values(), key=lambda u: -u["spent"]),
            "canBuy": S._role() in ("manager", "sourcing"),
            "at": str(now_datetime())[:16]}


@frappe.whitelist()
def performance(lead=LEAD_DAYS, fresh=0):
    _gate()
    return compute(lead, fresh=cint(fresh))


# --- 09:00 --------------------------------------------------------------------

def run_alert():
    """Daily at 09:00 Casablanca: the buyers and the managers hear what to buy
    again (cover under lead + COVER_DAYS) and what sits unsellable on Shopify.
    Once a day per person, like the late alerts."""
    if not frappe.db.exists("DocType", S.DT_PRODUCT):
        return
    d = compute(LEAD_DAYS, fresh=True)
    buy = [p for p in d["products"] if p["restock"]]
    off = [p for p in d["products"] if p["status"] == "offline"]
    if not (buy or off):
        return
    lines = []
    for p in off:
        lines.append(f"NOT ON SALE · {p['sku']} · {frappe.utils.escape_html(p['title'] or '')} · "
                     f"Shopify {p['shopify'] or '—'} · {int(p['onHand'])} in stock")
    for p in buy:
        cover = "out" if not p["free"] else f"{p['cover']} d"
        lines.append(f"BUY {int(p['restockQty'])} · {p['sku']} · {frappe.utils.escape_html(p['title'] or '')} · "
                     f"{p['rate']}/day · cover {cover} · ≈{int(p['restockCost'])} MAD")
    parts = []
    if buy:
        parts.append(f"{len(buy)} to buy again")
    if off:
        parts.append(f"{len(off)} not on sale")
    subject = "Souk restock: " + " · ".join(parts) + " · " + ", ".join(p["sku"] for p in (off + buy)[:4])
    today = nowdate()
    for user in set(S._users_with(("manager", "sourcing"))):
        if frappe.db.sql("""SELECT 1 FROM `tabNotification Log` WHERE for_user = %s AND subject LIKE %s
                            AND creation >= %s LIMIT 1""", (user, "Souk restock:%", today + " 00:00:00")):
            continue
        try:
            frappe.get_doc({"doctype": "Notification Log", "for_user": user, "type": "Alert",
                            "subject": subject[:140], "email_content": "<br>".join(lines[:40]),
                            "document_type": S.DT_PRODUCT,
                            "document_name": (off + buy)[0]["card"] or None}).insert(ignore_permissions=True)
        except Exception:
            frappe.log_error(frappe.get_traceback()[:2000], "souk_perf.run_alert")
    frappe.db.commit()
