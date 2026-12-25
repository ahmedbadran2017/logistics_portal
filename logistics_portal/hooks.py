app_name = "logistics_portal"
app_title = "Justyol Logistics"
app_publisher = "Justyol"
app_description = "Logistics-team portal for the Justyol Morocco warehouse floor"
app_email = "info@justyol.com"
app_license = "MIT"

# ---------------------------------------------------------------------------
# Website routing — send every /logistics/* request to the single SPA page.
# ---------------------------------------------------------------------------
website_route_rules = [
    {"from_route": "/logistics/<path:app_path>", "to_route": "logistics"},
    # The contact center is its own portal surface (same SPA bundle, its own
    # base, shell, and nav) — fully separated from logistics.
    {"from_route": "/confirmation/<path:app_path>", "to_route": "confirmation"},
    # The shipment-tracking team is its own surface too: they watch the clock
    # from confirmation to the door, and nothing on the floor's screens is
    # their work.
    # /shipments is taken by ERPNext's own customer portal (Delivery Note
    # list), whose rule wins — so the tracking portal lives at /tracking.
    {"from_route": "/tracking/<path:app_path>", "to_route": "tracking"},
    # Souk sourcing (buy → receive → photos → content → Live) is its own
    # surface too since 2026-11-17: the buyer, the accountant, marketing and
    # content were sitting in the floor's shell.
    {"from_route": "/souk/<path:app_path>", "to_route": "souk"},
]

# ---------------------------------------------------------------------------
# Guest-accessible whitelisted methods (login screen boot only).
# ---------------------------------------------------------------------------
guest_methods = [
    "logistics_portal.api.auth.get_boot",
]

# ---------------------------------------------------------------------------
# Keep the logistics team out of the raw ERPNext Desk (/app) — they work only
# in the portal. Falling back to the Desk on a hiccup let them bypass every
# portal guard and corrupt data. This blocks /app for team members without
# touching a single role or permission (see api/deskguard).
# ---------------------------------------------------------------------------
before_request = [
    "logistics_portal.api.deskguard.block_desk_for_portal_team",
]

# ---------------------------------------------------------------------------
# Document events
#   - Capture enforcement: no Pick List submitted without an assigned picker.
#   - Stage timestamps: stamp custom_*_at on Sales Order status transitions so
#     time-in-stage and SLA are precise instead of scraped from the Version log.
#   - Packer capture on Delivery Note.
# ---------------------------------------------------------------------------
# A bundle order is picked as it was SOLD (its Packed Items), not as the
# bundle reads today. Subclasses ecommerce_integrations' CustomPickList and
# changes only those two readings; the last override wins and this app is
# installed after that one. See overrides/pick_list.py.
override_doctype_class = {
    "Pick List": "logistics_portal.overrides.pick_list.PickList",
}

# "Update Items" on a confirmed order follows where its goods are: the pick
# list follows the edit, the picker is told what to put back, and an order
# already labelled refuses it. Wraps ecommerce_integrations' own override of
# the same method (this app installs after it, so this one is called).
# See overrides/so_items.py. Restart BEFORE clear-cache after this change.
override_whitelisted_methods = {
    "erpnext.controllers.accounts_controller.update_child_qty_rate":
        "logistics_portal.overrides.so_items.update_child_qty_rate",
}

doc_events = {
    # Stock on a shelf Shopify was never told about (api/shopify_stock_guard):
    # a new consignment shelf gets its mapping row, and a mapping saved by
    # hand re-pushes the items it newly covers.
    "Warehouse": {
        "after_insert": "logistics_portal.api.shopify_stock_guard.on_warehouse_change",
        "on_update": "logistics_portal.api.shopify_stock_guard.on_warehouse_change",
    },
    "Shopify Setting": {
        "on_update": "logistics_portal.api.shopify_stock_guard.on_setting_update",
    },
    # Every Cathedis manifest, however it is submitted: the shortfall check
    # (printed parcels whose list finished sorting but are on no Shipment)
    # used to run only from the portal's close_manifest, which can submit
    # today's draft only. Most manifests are submitted from the Desk the next
    # noon, so it ran on 1 of 7 closes in late September.
    "Shipment": {
        "on_submit": "logistics_portal.api.shipping.on_manifest_submit",
    },
    # A counted shelf answers the question a picker raised by hand. Clearing it
    # here rather than waiting out the cool-down means the fix takes effect the
    # moment somebody does the work, which is the whole point of doing it.
    "Stock Reconciliation": {
        "on_submit": "logistics_portal.api.short_shelf.on_stock_reconciliation",
        "validate": [
            # Long Shopify titles overflow this table's varchar(140) item_name
            # and Frappe refuses the whole count — clamp the display copy.
            "logistics_portal.api.utils.clamp_item_names",
            # A count of Cross-dock that zeroes pieces received for waiting
            # orders warns first (MAT-RECO-2026-22930).
            "logistics_portal.api.crossdock_in.warn_crossdock_count",
            # A kit (MCH09178…) rises only through Assemble, which takes its
            # components with it — never through a count (+600 on 13–16/11).
            "logistics_portal.api.kits.warn_kit_count",
        ],
    },
    # Same overflow, built by ERPNext inside a Pick List / Delivery Note
    # submit for batch items (PL-56752).
    "Serial and Batch Bundle": {
        "validate": "logistics_portal.api.utils.clamp_item_names",
    },
    "Stock Entry": {
        "validate": [
            # Same overflow class: Stock Entry Detail is still varchar(140).
            "logistics_portal.api.utils.clamp_item_names",
            # A container parked in Receiving is what forces the zone to be
            # closed to picking, freezing everything else already in it.
            "logistics_portal.api.stock_moves.guard_receiving_intake",
        ],
    },
    # A souk PO has one door: Souk receiving (the studio sample, the weight,
    # a shelf on Shopify, the product card moving on). Goods In hides those
    # POs; this closes the Desk too.
    "Purchase Receipt": {
        "validate": "logistics_portal.api.souk.guard_souk_receipt",
    },
    "Pick List": {
        "before_submit": "logistics_portal.api.picking.enforce_picker_on_submit",
        "on_update": "logistics_portal.api.picking.sync_pick_progress",
    },
    "WhatsApp Message": {
        # Indexed phone key for conversation lookups (feedback replies).
        "after_insert": "logistics_portal.api.feedback.stamp_phone_key",
    },
    "Sales Order": {
        "on_update": [
            "logistics_portal.api.orders.stamp_stage_timestamps",
            # An urgent badge on a parcel that already left is noise, and
            # noise on a priority is how the floor stops believing the next
            # one. The flag dies at the handover, without anyone remembering.
            "logistics_portal.api.orders.drop_urgent_on_ship",
            # A call-back timer on a delivered parcel is a promise to phone
            # somebody about something that already happened.
            "logistics_portal.api.orders.drop_callback_when_done",
            # The Desk is where 12% of this lane's decisions are taken, and
            # no portal code runs there — without this those agents would
            # report as having never touched the order.
            "logistics_portal.api.orders.stamp_first_touch",
        ],
        # A cancelled, duplicated or closed order gives its reserved stock
        # back at once (the sweep below catches the writes no hook sees).
        "on_update_after_submit": "logistics_portal.api.batch_repair.release_on_order_end",
        "on_cancel": "logistics_portal.api.batch_repair.release_on_order_end",
        "validate": [
            # A cancelled order stays cancelled unless a human reopens it —
            # blocks the external WhatsApp flow's Cancelled→Follow Up
            # resurrects (TKT-2609-3709664).
            "logistics_portal.api.orders.guard_cancelled_resurrect",
            # Shopify's own source_name, copied off the raw payload the sync
            # is still holding on the doc. This is what keeps a phone sale out
            # of the cold-call queue — it has to land in the SAME save the
            # order arrives in, which is the only moment the payload exists.
            "logistics_portal.api.orders.stamp_order_source",
        ],
    },
    "Delivery Note": {
        # A Return Shipment's sales return takes each row's qty from its own
        # DN line — codx matches by item_code and doubles repeated items.
        "before_validate": "logistics_portal.api.returns.fix_return_shipment_rows",
        "validate": [
            "logistics_portal.api.shipping.capture_packer",
            # A piece can only come back as many times as it went out — blocks
            # the 2026-09-09 class of double-posted return waves at the root.
            "logistics_portal.api.returns.guard_over_return",
        ],
    },
}

# ---------------------------------------------------------------------------
# Scheduled jobs — SLA engine + audit rule engine + daily LLM digest.
# ---------------------------------------------------------------------------
# Performance indexes for the board queries (idempotent, runs on every migrate).
after_migrate = [
    # The scan witness doctype must exist BEFORE ensure_indexes tries to
    # index its table — order in this list is execution order.
    "logistics_portal.api.scanlog.ensure_doctype",
    "logistics_portal.api.labelprint.ensure_doctype",
    "logistics_portal.api.cycle_count.ensure_doctype",
    "logistics_portal.api.zone_survey.ensure_doctype",
    "logistics_portal.api.rescue.ensure_doctype",
    "logistics_portal.api.cs.ensure_doctype",
    "logistics_portal.api.stop.ensure_doctype",
    "logistics_portal.api.crossdock_pickup.ensure_doctype",
    # Souk sourcing: trips (custody), products, PO fields, stall group.
    "logistics_portal.api.souk.ensure_doctype",
    "logistics_portal.install.ensure_rescue_fields",
    # Saved bonus settings froze the rescue lane's old click prices; carry
    # them onto the outcome prices, leaving any deliberate value untouched.
    "logistics_portal.api.contact_center.reprice_stale_rescue_weights",
    "logistics_portal.api.campaign.ensure_doctype",
    "logistics_portal.api.blind_count.ensure_doctype",
    "logistics_portal.api.feedback.ensure_doctype",
    "logistics_portal.api.feedback.backfill_phone_keys",
    "logistics_portal.install.ensure_indexes",
    # Gives the first-touch stamp a past, from the trails that already hold
    # the evidence. Only fills what is empty, so it is safe every migrate.
    "logistics_portal.install.backfill_first_touch",
    # One-time: seed the manifest station's month of history from the
    # Shipment child rows that always carried the who/when.
    "logistics_portal.api.scanlog.backfill_manifest_history",
    # One-time: put the six automation-resurrected cancelled orders back to
    # Cancelled (TKT-2609-3709664); the validate guard stops new resurrects.
    "logistics_portal.api.orders.restore_resurrected_cancels",
    # One-time, second pass: the guard above never fired (it asked the
    # before-save doc for the old status and that is not always loaded), so
    # the automation kept reopening cancelled orders. Twelve that never
    # shipped go back; the 174 that did are left alone — the parcel left.
    "logistics_portal.api.orders.restore_resurrected_cancels_2",
    # One-time: un-stamp the 'Label Printed' the retired auto-claim gave to
    # parcels nobody printed — they drop into the late-labels print queue.
    "logistics_portal.api.picking.unclaim_unprinted_labels",
    "logistics_portal.install.ensure_catalog_fields",
    "logistics_portal.install.ensure_pick_fields",
    "logistics_portal.install.ensure_warehouse_fields",
    "logistics_portal.install.ensure_pick_field_lengths",
    "logistics_portal.install.ensure_cs_fields",
    "logistics_portal.install.ensure_desk_override_role",
    "logistics_portal.install.ensure_role_field_options",
    # Carry the day's short-pick reports across the move from an order-level
    # cool-down to a shelf-level one, so the knowledge is not lost exactly once
    # and the floor does not re-walk shelves it emptied this morning.
    "logistics_portal.api.short_shelf.seed_from_comments",
]

# The souk app's service worker may control /souk/ (api/souk_pwa.py).
after_request = ["logistics_portal.api.souk_pwa.after_request"]

scheduler_events = {
    "cron": {
        # Sendit: the pull behind the status webhook (api/sendit.py). No-op
        # while Sendit is off or has no keys; 150 parcels a run stays well
        # inside Sendit's 1,000 requests an hour.
        "*/30 * * * *": [
            "logistics_portal.api.sendit.pull_sync",
        ],
        # SLA engine: recompute expected dates + sla_status every 15 minutes.
        "*/15 * * * *": [
            "logistics_portal.api.sla.run_sla_engine",
            # Pick autopilot: batch + assign the to-pick pool (no-op unless enabled).
            "logistics_portal.api.picking.autopilot_tick",
            # Claim parcels whose carrier label arrived after they were sorted
            # — sort_scan correctly refuses to flip a label-less parcel, and
            # nothing came back for it once the AWB landed.
            "logistics_portal.api.picking.claim_late_labels",
            # Tracking portal: page the team about the wave that is about to
            # leave orders behind, and the parcels the carrier has lost.
            "logistics_portal.api.shipments.run_alerts",
            # Confirmation lane: Pending orders past the first-call target.
            "logistics_portal.api.confirmation.run_alerts",
        "logistics_portal.api.rescue.run_alerts",
        # A conversation the AI handed to a human is a request
        # nobody could see: 607 of them, 572 never answered.
        "logistics_portal.api.cs.intake_joyagent",
            # Post-delivery feedback: read the replies to the question we
            # asked, thank or ticket, expire the silent ones.
            "logistics_portal.api.feedback.run_replies",
            # An urgent badge on a parcel that already left teaches the floor
            # to ignore the next one. The on_update hook that was supposed to
            # remove it almost never fires — the logistics status is written
            # with db_set and raw UPDATEs, and by the carrier integration,
            # none of which run document hooks.
            "logistics_portal.api.orders.drop_stale_urgent",
            # Reservations held by cancelled / closed orders go back to the
            # pool (batch_repair.sweep_stale_reservations).
            "logistics_portal.api.batch_repair.sweep_stale_reservations",
        ],
        # Carrier status pull: the Cathedis resync the team used to run by
        # hand, hourly at :20, so 'Pending' means the carrier said so.
        # Souk: every late card pages its stage's people once a day, read or
        # not, until it moves (souk.run_late_alerts). The site clock is
        # Istanbul: 11:00 there is 09:00 on the Casablanca floor.
        "0 11 * * *": [
            "logistics_portal.api.souk.run_late_alerts",
            # ...and what to buy again before it runs out (5 days of cover),
            # plus anything Shopify stopped selling with stock on the shelf.
            "logistics_portal.api.souk_perf.run_alert",
        ],
        # Souk selection: read the wholesalers' public Telegram channels
        # every 3 hours (the work runs on the long queue), and drop the
        # posts nobody flagged after 30 days, with their thumbnails.
        "15 */3 * * *": [
            "logistics_portal.api.souk_picks.run_scrape",
        ],
        "40 4 * * *": [
            "logistics_portal.api.souk_picks.cleanup",
        ],
        "20 * * * *": [
            "logistics_portal.api.carrier_sync.run",
            # ...and copy "the parcel is back" onto the orders the carrier
            # never reported, within the last week only. History is a
            # decision someone makes on purpose, not something a cron
            # rewrites quietly at twenty past the hour.
            "logistics_portal.api.returns.reconcile_recent",
        ],
        # Audit rule engine: scan recent docs against thresholds every 10 minutes.
        "*/10 * * * *": [
            "logistics_portal.api.audit.run_rule_engine",
            # Floor Pulse: one bell per kind of stall, managers + dispatchers.
            "logistics_portal.api.pulse.run_alerts",
            # Keep the contact center's heavy caches hot (speed dashboard,
            # first-touch, risky set) — cold cost measured at up to 13.7s.
            "logistics_portal.api.contact_center.warm_cc_caches",
            # A Shopify bundle arrives as a plain stock item; copy its recipe
            # from Shopify into a Product Bundle and unstick its open orders.
            "logistics_portal.api.catalog_hub.bundles.sync_tick",
        ],
    },
    # One alert per local supplier per day: an order nobody ordered, or one
    # past the 3-day promise. Daily on purpose — a per-tick feed gets muted.
    "daily": [
        "logistics_portal.api.cs.close_stale_daily",
        "logistics_portal.api.orders.local_supply_alerts",
        # Batch holds leak with every shipment, so the count is tracked daily
        # and shouted about when it grows — not discovered from a stuck order.
        "logistics_portal.api.batch_repair.snapshot_batch_holds",
        # Same reason, one layer up: an abandoned DRAFT pick list holds its
        # rows out of the pool, so the Orders board quietly has less to offer.
        # Today's picture always looks fine; only the trend tells you.
        "logistics_portal.api.picking.snapshot_draft_holds",
        # Nothing on this site prunes Notification Log — Log Settings is empty
        # and Frappe does not clear this doctype by default — so every alert
        # the portal ever wrote is still in it. Ours only; the rest of the
        # table belongs to other apps.
        "logistics_portal.api.audit.prune_alerts_daily",
    ],
    "daily_long": [
        # End-of-day narrative digest written by the LLM reviewer.
        "logistics_portal.api.audit.generate_daily_digest",
    ],
    "hourly": [
        # A claim is a promise to finish, not a reservation: anything held
        # past the window without a decision goes back to the pool.
        "logistics_portal.api.rescue.release_stale_claims",
        # Stamp how each promise ended, so the rate can be looked back on.
        "logistics_portal.api.rescue.settle_outcomes",
        # The CS desk keeps its own promises the same way.
        "logistics_portal.api.cs.release_stale_claims",
        "logistics_portal.api.cs.wake_due",
        # Consignment shelves Shopify can't see, and items pushed before
        # their shelf was mapped (api/shopify_stock_guard).
        "logistics_portal.api.shopify_stock_guard.run",
        # Souk cards switched on in Shopify's admin, or already selling,
        # follow to "live" (souk.adopt_live).
        "logistics_portal.api.souk.adopt_live",
    ],
    "hourly_long": [
        # Post-delivery feedback: ask yesterday's deliveries how it went
        # (no-op until a tracking lead enables it with a template).
        "logistics_portal.api.feedback.run_ask",
        # Catalog Hub Phase A: whole-catalog status reconcile via Shopify Bulk
        # Operations. One async export diffed against Next; writes only what
        # drifted. Whole-catalog so zero-stock ACTIVE products (oversell taps)
        # are seen and DELETED is caught by absence. Runs unattended, never throws.
        "logistics_portal.api.catalog_hub.sync.bulk_reconcile",
    ],
}

# ---------------------------------------------------------------------------
# Fixtures — custom fields and roles this portal adds, exported on
# `bench export-fixtures` so they travel with the app.
# ---------------------------------------------------------------------------
fixtures = [
    {
        "dt": "Custom Field",
        "filters": [
            [
                "name",
                "in",
                [
                    # Sales Order — precise stage timestamps for SLA / time-in-stage.
                    "Sales Order-custom_picked_at",
                    "Sales Order-custom_labeled_at",
                    "Sales Order-custom_shipped_at",
                    "Sales Order-custom_delivered_at",
                    # Delivery Note — explicit packer/shipper capture.
                    "Delivery Note-custom_assigned_packer",
                    # User — logistics role mapping (Dispatcher/Picker/Packer/Returns/Manager).
                    "User-custom_logistics_role",
                    "User-custom_logistics_zone",
                ],
            ]
        ],
    },
    {
        "dt": "Role",
        "filters": [["name", "in", ["Logistics Portal User"]]],
    },
]
