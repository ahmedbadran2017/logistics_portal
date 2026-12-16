/**
 * Role model — mirrors the backend Logistics Role Map, styled to the Claude
 * Design handoff's grouped navigation.
 *
 * Nav is a list of SECTION groups: { section, items: [{ to, label, icon }] }.
 *   - `to`    is an EXISTING vue-router route name (each item now has its own).
 *   - `label` is an i18n key resolved via useI18n().t().
 *   - `icon`  is a name in components/ui/Icon.vue's PATHS map.
 */
export const ROLE_CONFIG = {
  manager: {
    home: "Cockpit",
    nav: [
      // Six sections, each answering ONE question, in the order a manager's
      // day actually asks them. The old "fulfillment" was a thirteen-item
      // wall that mixed the forward journey with the return loop; the split
      // follows the parcel: watch it, push it out, chase what came back,
      // keep the shelves true, fix what broke, run the people.
      {
        // Live monitoring — is today healthy?
        section: "nav.overview",
        items: [
          { to: "Cockpit", label: "nav.cockpit", icon: "gauge" },
          { to: "Pulse", label: "nav.pulse", icon: "activity" },
          { to: "FloorBoard", label: "nav.floor", icon: "trending-up" },
          { to: "SlaBoard", label: "nav.sla", icon: "shield-alert" },
          { to: "Alerts", label: "nav.alerts", icon: "bell" },
          { to: "Audit", label: "nav.audit", icon: "activity" },
          { to: "CityMatrix", label: "nav.cityMatrix", icon: "map-pin" },
        ],
      },
      {
        // The forward journey, in the order a parcel travels it.
        section: "nav.fulfillment",
        items: [
          { to: "Pipeline", label: "nav.orders", icon: "shopping-bag" },
          { to: "Consolidation", label: "nav.consolidation", icon: "git-merge" },
          { to: "PickLists", label: "nav.picklists", icon: "package" },
          { to: "Stranded", label: "nav.stranded", icon: "package-x" },
          { to: "ShortPicks", label: "nav.shortPicks", icon: "search" },
          // CityCheck left this nav (Ahmed 2026-09-22): repairing a shipping
          // city is TRACKING work — it lives on /tracking under Ship tools.
          // The route and the API stay open; only the floor menu drops it.
          { to: "PackStation", label: "nav.pack", icon: "tag" },
          { to: "PackDesk", label: "nav.packing", icon: "package-check" },
          { to: "Shipments", label: "nav.shipments", icon: "truck" },
          { to: "HandoverGaps", label: "nav.handoverGaps", icon: "alert-triangle" },
          { to: "NeverLeft", label: "nav.neverLeft", icon: "package-x" },
          { to: "Carriers", label: "nav.carriers", icon: "send" },
          { to: "CarrierSettings", label: "nav.carrierSettings", icon: "settings" },
        ],
      },
      {
        // After the truck left: track it, rescue it, take it back, reshelve.
        section: "nav.afterShip",
        items: [
          { to: "Tracking", label: "nav.tracking", icon: "map-pin" },
          { to: "Exceptions", label: "nav.exceptions", icon: "alert-circle" },
          { to: "Returns", label: "nav.returns", icon: "rotate-ccw" },
          { to: "ReturnReceiving", label: "nav.receiving", icon: "package-check" },
          { to: "ReturnShipments", label: "nav.returnShipments", icon: "clipboard-check" },
          { to: "RestockZone", label: "nav.restock", icon: "boxes" },
        ],
      },
      {
        // The shelves: what's on them, what arrives, keeping them honest.
        section: "nav.inventoryGrp",
        items: [
          { to: "Warehouse", label: "nav.warehouse", icon: "warehouse" },
          { to: "Inventory", label: "nav.stock", icon: "boxes" },
          { to: "GoodsIn", label: "nav.goodsIn", icon: "archive" },
          { to: "CrossdockIn", label: "nav.crossdockIn", icon: "truck" },
          { to: "SupplierPickup", label: "nav.supplierPickup", icon: "rotate-ccw" },
          { to: "MoveStock", label: "nav.move", icon: "route" },
          { to: "Kits", label: "nav.kits", icon: "boxes" },
          { to: "SoukReceive", label: "nav.soukReceive", icon: "package-check" },
          { to: "SoukPhoto", label: "nav.soukPhoto", icon: "camera" },
          { to: "CycleCount", label: "nav.count", icon: "list-checks" },
          { to: "ZoneSurvey", label: "nav.zoneSurvey", icon: "map-pin" },
          { to: "CountControl", label: "nav.countControl", icon: "clipboard-check" },
          { to: "Slotting", label: "nav.slotting", icon: "layout-grid" },
          { to: "VelocityBoard", label: "nav.velocity", icon: "zap" },
        ],
      },
      {
        // Souk sourcing lives in its own portal (/souk, 2026-11-17) — like
        // the contact centre. The floor's part of it (receiving the bags,
        // the in-house photos) is under inventory; this is the door out.
        section: "nav.souk",
        items: [
          { href: "/souk/home", label: "nav.soukPortal", icon: "shopping-bag" },
        ],
      },
      {
        // Utilities and repair benches — reached on purpose, not passed daily.
        section: "nav.tools",
        items: [
          { to: "SkuLookup", label: "nav.skuLookup", icon: "search" },
          { to: "ShelfLabels", label: "nav.shelfLabels", icon: "printer" },
          { to: "PrintStation", label: "nav.printStation", icon: "printer" },
          { to: "Weights", label: "nav.weights", icon: "scale" },
          { to: "CatalogHub", label: "nav.catalogHub", icon: "refresh-cw" },
          { to: "BatchRepair", label: "nav.batchRepair", icon: "unlock" },
          { to: "ReturnZoneRepair", label: "nav.returnZoneRepair", icon: "undo-2" },
        ],
      },
      {
        // The people: who they are, how they did, what they earn.
        section: "nav.team",
        items: [
          { to: "Team", label: "nav.team", icon: "users" },
          { to: "TeamPerformance", label: "nav.teamPerf", icon: "award" },
          { to: "TeamMatrix", label: "nav.teamMatrix", icon: "layout-grid" },
          { to: "FloorActivity", label: "nav.floorActivity", icon: "activity" },
          { to: "Bonus", label: "nav.bonus", icon: "wallet" },
          { to: "Settings", label: "nav.settings", icon: "settings" },
        ],
      },
    ],
  },
  dispatcher: {
    home: "Assign",
    nav: [
      {
        section: "nav.operations",
        items: [
          { to: "Assign", label: "nav.assign", icon: "layout-grid" },
          { to: "Queue", label: "nav.queue", icon: "list-checks" },
          { to: "Pipeline", label: "nav.orders", icon: "shopping-bag" },
          { to: "PickLists", label: "nav.picklists", icon: "package" },
          { to: "Stranded", label: "nav.stranded", icon: "package-x" },
          { to: "ShortPicks", label: "nav.shortPicks", icon: "search" },
          // CityCheck left this nav (Ahmed 2026-09-22): repairing a shipping
          // city is TRACKING work — it lives on /tracking under Ship tools.
          // The route and the API stay open; only the floor menu drops it.
          // The sort wall is where a parcel that finished picking with no
          // carrier label surfaces, and fixing its city + calling the carrier
          // is a DISPATCHER act (relabel_order gates on dispatcher/manager).
          // The server always allowed it; only this menu did not, which made
          // the repair look manager-only.
          { to: "PackStation", label: "nav.pack", icon: "tag" },
          // relabel_order and the handover chase are dispatcher acts; the
          // gaps API has always allowed the role, only this menu did not.
          { to: "HandoverGaps", label: "nav.handoverGaps", icon: "alert-triangle" },
          { to: "NeverLeft", label: "nav.neverLeft", icon: "package-x" },
        ],
      },
      {
        // After the truck left — a dispatcher chases parcels too. This lived
        // under "Me", which is where nobody looks for work.
        section: "nav.afterShip",
        items: [
          { to: "Tracking", label: "nav.tracking", icon: "map-pin" },
        ],
      },
      {
        section: "nav.inventoryGrp",
        items: [
          { to: "Warehouse", label: "nav.warehouse", icon: "warehouse" },
          { to: "Inventory", label: "nav.stock", icon: "boxes" },
          { to: "GoodsIn", label: "nav.goodsIn", icon: "archive" },
          { to: "SoukReceive", label: "nav.soukReceive", icon: "package-check" },
          { to: "SoukPhoto", label: "nav.soukPhoto", icon: "camera" },
          { to: "CrossdockIn", label: "nav.crossdockIn", icon: "truck" },
          { to: "SupplierPickup", label: "nav.supplierPickup", icon: "rotate-ccw" },
          { to: "MoveStock", label: "nav.move", icon: "route" },
          { to: "Kits", label: "nav.kits", icon: "boxes" },
          { to: "CycleCount", label: "nav.count", icon: "list-checks" },
          { to: "ZoneSurvey", label: "nav.zoneSurvey", icon: "map-pin" },
          { to: "Slotting", label: "nav.slotting", icon: "layout-grid" },
        ],
      },
      {
        section: "nav.tools",
        items: [
          { to: "SkuLookup", label: "nav.skuLookup", icon: "search" },
          { to: "ShelfLabels", label: "nav.shelfLabels", icon: "printer" },
          { to: "Weights", label: "nav.weights", icon: "scale" },
        ],
      },
      {
        section: "nav.me",
        items: [
          { to: "Performance", label: "nav.performance", icon: "trending-up" },
          { to: "Bonus", label: "nav.bonus", icon: "wallet" },
          { href: "/hrms", label: "nav.attendance", icon: "clock" },
        ],
      },
    ],
  },
  picker: {
    home: "Queue",
    mobile: true,
    nav: [
      {
        section: "nav.operations",
        items: [
          { to: "Queue", label: "nav.queue", icon: "list-checks" },
          { to: "CycleCount", label: "nav.count", icon: "list-checks" },
          { to: "ZoneSurvey", label: "nav.zoneSurvey", icon: "map-pin" },
          { to: "Manifest", label: "nav.manifest", icon: "package-check" },
          { to: "PackStation", label: "nav.pack", icon: "tag" },
          { to: "PackDesk", label: "nav.packing", icon: "package-check" },
          { to: "PickLists", label: "nav.picklists", icon: "package" },
          { to: "Shipments", label: "nav.shipments", icon: "truck" },
        ],
      },
      {
        section: "nav.me",
        items: [
          { to: "Performance", label: "nav.performance", icon: "trending-up" },
          { to: "Bonus", label: "nav.bonus", icon: "wallet" },
          { href: "/hrms", label: "nav.attendance", icon: "clock" },
        ],
      },
    ],
  },
  packer: {
    // Home = the sorting station: that's where the packer's real work starts
    // (scan tote → allocate → print). LabelQueue stays as the reprint queue.
    // mobile: the floor packers are hybrid (they pick and count from a PDA
    // too — Anass 2026-09-11 could not see his assigned lists because this
    // role rendered the DESKTOP shell on a Zebra). The bottom bar shows the
    // first five items, so PDA-relevant ones lead; the wall screens keep the
    // full sidebar.
    home: "PackStation",
    mobile: true,
    nav: [
      {
        section: "nav.operations",
        items: [
          { to: "PackStation", label: "nav.pack", icon: "tag" },
          { to: "PackDesk", label: "nav.packing", icon: "package-check" },
          { to: "Queue", label: "nav.queue", icon: "list-checks" },
          { to: "CycleCount", label: "nav.count", icon: "list-checks" },
          { to: "LabelQueue", label: "nav.label", icon: "printer" },
          { to: "Manifest", label: "nav.manifest", icon: "package-check" },
          { to: "Shipments", label: "nav.shipments", icon: "truck" },
          { to: "HandoverGaps", label: "nav.handoverGaps", icon: "alert-triangle" },
          { to: "NeverLeft", label: "nav.neverLeft", icon: "package-x" },
          { to: "Carriers", label: "nav.carriers", icon: "send" },
        ],
      },
      {
        // The packer is the floor's hybrid: receiving, put-away and restock
        // are packer work too (Reda: 327 receipts + 418 moves in September;
        // Asmaa: 113 moves). The API has always allowed the role on these
        // screens — only the menu hid them. After the operations section on
        // purpose: the PDA bottom bar shows the first five items, unchanged.
        section: "nav.inventoryGrp",
        items: [
          { to: "GoodsIn", label: "nav.goodsIn", icon: "archive" },
          { to: "SoukReceive", label: "nav.soukReceive", icon: "package-check" },
          { to: "SoukPhoto", label: "nav.soukPhoto", icon: "camera" },
          { to: "CrossdockIn", label: "nav.crossdockIn", icon: "truck" },
          { to: "MoveStock", label: "nav.move", icon: "route" },
          { to: "Kits", label: "nav.kits", icon: "boxes" },
        ],
      },
      {
        section: "nav.me",
        items: [
          { to: "Performance", label: "nav.performance", icon: "trending-up" },
          // Every other role could reach it; the packer could not — and the
          // launch notice tells everyone the rules live on this page.
          { to: "Bonus", label: "nav.bonus", icon: "wallet" },
          { href: "/hrms", label: "nav.attendance", icon: "clock" },
        ],
      },
    ],
  },
  confirmation: {
    // The sub-team split (2026-08-27): confirmation sees CONFIRMATION work
    // only. Rescue/Tracking belong to the tracking team, Tickets to cs —
    // their pages stay reachable to this role at the API level solely for
    // the shared Not-Delivered engine, but never in the nav.
    // Landing = My dashboard (Ahmed 2026-08-28): the agent opens on their
    // own numbers, one click into the Workspace to work.
    home: "MyDashboard",
    nav: [
      {
        section: "nav.contactSection",
        items: [
          { to: "Workspace", label: "nav.workspace", icon: "sparkles" },
          { to: "Confirmation", label: "nav.confirmation", icon: "phone" },
          { to: "Consolidation", label: "nav.consolidation", icon: "git-merge" },
          // The lane that hands the most over, and the only one that had no
          // way to hear back. The notification has been written to this
          // agent since the loop was closed on the server; there was simply
          // no screen in their menu that reads it.
          { to: "Alerts", label: "nav.alerts", icon: "bell" },
        ],
      },
      {
        section: "nav.me",
        items: [
          { to: "MyDashboard", label: "nav.myDashboard", icon: "gauge" },
          { to: "Performance", label: "nav.performance", icon: "trending-up" },
          { to: "Bonus", label: "nav.bonus", icon: "wallet" },
          { href: "/hrms", label: "nav.attendance", icon: "clock" },
        ],
      },
    ],
  },
  // Contact-center sub-teams (Ahmed 2026-08-27): كونفيرميشن / خدمة عملاء
  // وشكاوى / متابعة الشحنات — each sees only its own lane(s).
  cs: {
    // The desk IS the job, so it is the landing screen — the same call the
    // tracking portal made. The old landing was a personal dashboard sitting
    // in front of a ticket lane that collected eight tickets in a year.
    home: "CsDesk",
    nav: [
      {
        section: "nav.contactSection",
        items: [
          { to: "CsDesk", label: "nav.csDesk", icon: "message-circle" },
          { to: "CsLookup", label: "nav.csLookup", icon: "search" },
          // Where "CS closed your handover" lands. CS raises too — from the
          // lookup and from any order screen — and resolving someone else's
          // request writes a notification to THEM, not to the desk.
          { to: "Alerts", label: "nav.alerts", icon: "bell" },
          // "Do you have it?" is a question CS is asked on every other call,
          // and the only answer they had was to ring the warehouse. The page
          // is read-only and the API has always allowed any portal user —
          // only this menu did not.
          { to: "SkuLookup", label: "nav.skuLookup", icon: "scan-barcode" },
          { to: "CsSupplierOos", label: "nav.supplierOos", icon: "package-x" },
          { to: "Exchanges", label: "nav.exchanges", icon: "refresh-cw" },
          { to: "Tickets", label: "nav.tickets", icon: "ticket" },
        ],
      },
      {
        section: "nav.me",
        items: [
          { to: "MyCsDashboard", label: "nav.myDashboard", icon: "gauge" },
          { to: "Performance", label: "nav.performance", icon: "trending-up" },
          { to: "Bonus", label: "nav.bonus", icon: "wallet" },
          { href: "/hrms", label: "nav.attendance", icon: "clock" },
        ],
      },
    ],
  },
  tracking: {
    // Their own portal since 2026-09-13 (/tracking): the clock from
    // confirmation to the door, with its own cut-offs and settings. The board
    // is the landing screen because it IS the job — everything else is a
    // detour off it.
    home: "ShipBoard",
    // Today = the four questions of the day, in order. Tools = the screens
    // a question sends you to. Stranded left this nav: the clock's
    // "no pick list" lens and the blocked screen are that list, with why.
    nav: [
      {
        section: "nav.shipToday",
        items: [
          { to: "ShipBoard", label: "nav.shipBoard", icon: "gauge" },
          { to: "ShipBlocked", label: "nav.shipBlocked", icon: "package-x" },
          { to: "Rescue", label: "nav.failedDeliveries", icon: "route" },
          // The post-delivery WhatsApp loop is CUSTOMER SERVICE work — the
          // answer becomes a CS ticket and a human calls. It stays on the
          // manager's shell until the CS portal exists to carry it.
        ],
      },
      {
        section: "nav.shipTools",
        items: [
          { to: "Tracking", label: "nav.findParcel", icon: "search" },
          { to: "CityCheck", label: "nav.cityCheck", icon: "map-pin" },
          { to: "Alerts", label: "nav.alerts", icon: "bell" },
          { to: "ShipSettings", label: "nav.settings", icon: "settings" },
        ],
      },
      {
        section: "nav.me",
        items: [
          { to: "MyTrackingDashboard", label: "nav.myDashboard", icon: "gauge" },
          { to: "Performance", label: "nav.performance", icon: "trending-up" },
          { to: "Bonus", label: "nav.bonus", icon: "wallet" },
          { href: "/hrms", label: "nav.attendance", icon: "clock" },
        ],
      },
    ],
  },
  sourcing: {
    // The souk buyer, on the phone in the market (2026-11-17): the custody
    // is the landing screen because the day starts with the cash.
    home: "SoukTrip",
    mobile: true,
    nav: [
      {
        section: "nav.souk",
        items: [
          { to: "SoukTrip", label: "nav.soukCustody", icon: "wallet" },
          { to: "SoukBuy", label: "nav.soukBuy", icon: "shopping-bag" },
          { to: "SoukPicks", label: "nav.soukPicks", icon: "sparkles" },
          { to: "SoukStalls", label: "nav.soukStalls", icon: "store" },
          { to: "SoukScout", label: "nav.soukScout", icon: "map-pin" },
          { to: "SoukBoard", label: "nav.soukBoard", icon: "kanban" },
          { to: "SoukPerformance", label: "nav.soukPerformance", icon: "trending-up" },
        ],
      },
    ],
  },
  scout: {
    // Walks the wholesale markets and registers each shop: storefront, GPS,
    // business card, Telegram (souk_scout.py, 2026-11-25). This screen only.
    home: "SoukScout",
    mobile: true,
    nav: [
      {
        section: "nav.souk",
        items: [
          { to: "SoukScout", label: "nav.soukScout", icon: "map-pin" },
        ],
      },
    ],
  },
  accountant: {
    // The money desk first (2026-12-16): what arrived waits to be invoiced,
    // the stalls wait to be paid. Also hands out and counts the custody.
    home: "SoukMoney",
    nav: [
      {
        section: "nav.souk",
        items: [
          { to: "SoukMoney", label: "nav.soukMoney", icon: "receipt" },
          { to: "SoukTrip", label: "nav.soukCustody", icon: "wallet" },
          { to: "SoukStalls", label: "nav.soukStalls", icon: "store" },
          { to: "SoukBoard", label: "nav.soukBoard", icon: "kanban" },
          { to: "SoukPerformance", label: "nav.soukPerformance", icon: "trending-up" },
          // Only the accounts section is theirs (custody cash, loss accounts).
          { to: "SoukSettings", label: "nav.settings", icon: "settings" },
        ],
      },
    ],
  },
  marketing: {
    // Shoots or retouches the finals of new souk products and hands them to
    // content (2026-11-17).
    home: "SoukStudio",
    nav: [
      {
        section: "nav.souk",
        items: [
          { to: "SoukStudio", label: "nav.soukStudio", icon: "image" },
          { to: "SoukContent", label: "nav.soukContent", icon: "notebook-pen" },
          { to: "SoukReview", label: "nav.soukReview", icon: "clipboard-check" },
          { to: "SoukBoard", label: "nav.soukBoard", icon: "kanban" },
          { to: "SoukPicks", label: "nav.soukPicks", icon: "sparkles" },
        ],
      },
    ],
  },
  content: {
    // Writes the souk products' pages (FR/AR, SEO, price) and reviews the
    // pages somebody else wrote (2026-11-17).
    home: "SoukContent",
    nav: [
      {
        section: "nav.souk",
        items: [
          { to: "SoukContent", label: "nav.soukContent", icon: "notebook-pen" },
          { to: "SoukReview", label: "nav.soukReview", icon: "clipboard-check" },
          { to: "SoukBoard", label: "nav.soukBoard", icon: "kanban" },
          { to: "SoukPicks", label: "nav.soukPicks", icon: "sparkles" },
        ],
      },
    ],
  },
  returns: {
    home: "Returns",
    nav: [
      {
        // The return loop in the order a parcel travels it: it comes back,
        // gets received, goes back on a shelf — and Tracking to see what is
        // still on the road toward this desk.
        section: "nav.operations",
        items: [
          { to: "Returns", label: "nav.returns", icon: "rotate-ccw" },
          { to: "ReturnReceiving", label: "nav.receiving", icon: "package-check" },
          { to: "ReturnShipments", label: "nav.returnShipments", icon: "clipboard-check" },
          { to: "RestockZone", label: "nav.restock", icon: "boxes" },
          { to: "Tracking", label: "nav.tracking", icon: "map-pin" },
        ],
      },
      {
        section: "nav.inventoryGrp",
        items: [
          { to: "GoodsIn", label: "nav.goodsIn", icon: "archive" },
          { to: "SoukReceive", label: "nav.soukReceive", icon: "package-check" },
          { to: "SoukPhoto", label: "nav.soukPhoto", icon: "camera" },
          { to: "CrossdockIn", label: "nav.crossdockIn", icon: "truck" },
          { to: "SupplierPickup", label: "nav.supplierPickup", icon: "rotate-ccw" },
          { to: "MoveStock", label: "nav.move", icon: "route" },
          { to: "Kits", label: "nav.kits", icon: "boxes" },
          { to: "CycleCount", label: "nav.count", icon: "list-checks" },
          { to: "ShelfLabels", label: "nav.shelfLabels", icon: "printer" },
          { to: "Weights", label: "nav.weights", icon: "scale" },
        ],
      },
      {
        section: "nav.me",
        items: [
          { to: "Performance", label: "nav.performance", icon: "trending-up" },
          { href: "/hrms", label: "nav.attendance", icon: "clock" },
        ],
      },
    ],
  },
};

// The contact-center portal (/confirmation) is a separate surface: the
// confirmation role's config IS its nav; a manager entering it gets this
// dedicated shell instead of the logistics one. Conversely the logistics
// manager nav below holds NO contact-center entries any more — the lanes
// moved out of /logistics entirely (Ahmed, 2026-08-27).
const CC_MANAGER = {
  home: "CCDashboard",
  nav: [
    {
      section: "nav.overview",
      items: [
        { to: "CCDashboard", label: "nav.ccDashboard", icon: "gauge" },
      ],
    },
    {
      section: "nav.contactSection",
      items: [
        { to: "Workspace", label: "nav.workspace", icon: "sparkles" },
        { to: "Confirmation", label: "nav.confirmation", icon: "phone" },
        { to: "Rescue", label: "nav.rescue", icon: "route" },
        { to: "CsDesk", label: "nav.csDesk", icon: "message-circle" },
        { to: "Tickets", label: "nav.tickets", icon: "ticket" },
      ],
    },
    {
      section: "nav.operations",
      items: [
        { to: "Consolidation", label: "nav.consolidation", icon: "git-merge" },
        { to: "Stranded", label: "nav.stranded", icon: "package-x" },
        { to: "Tracking", label: "nav.tracking", icon: "map-pin" },
      ],
    },
    {
      section: "nav.team",
      items: [
        { to: "Team", label: "nav.team", icon: "users" },
        { to: "Performance", label: "nav.performance", icon: "trending-up" },
        { to: "Bonus", label: "nav.bonus", icon: "wallet" },
        { to: "Settings", label: "nav.settings", icon: "settings" },
        { href: "/hrms", label: "nav.attendance", icon: "clock" },
      ],
    },
  ],
};

// The tracking portal (/tracking): the tracking role's config is its nav; a
// manager entering it gets this shell — the clock, the blocked screen, the
// feedback loop, and the after-shipping tools — never the floor's menu.
const SHIP_MANAGER = {
  home: "ShipBoard",
  nav: [
    {
      section: "nav.shipToday",
      items: [
        { to: "ShipBoard", label: "nav.shipBoard", icon: "gauge" },
        { to: "ShipBlocked", label: "nav.shipBlocked", icon: "package-x" },
        { to: "Rescue", label: "nav.failedDeliveries", icon: "route" },
        { to: "ShipFeedback", label: "nav.shipFeedback", icon: "message-circle" },
      ],
    },
    {
      section: "nav.shipTools",
      items: [
        { to: "Tracking", label: "nav.findParcel", icon: "search" },
        { to: "CityCheck", label: "nav.cityCheck", icon: "map-pin" },
        { to: "CityMatrix", label: "nav.cityMatrix", icon: "layout-grid" },
        { to: "Alerts", label: "nav.alerts", icon: "bell" },
      ],
    },
    {
      section: "nav.team",
      items: [
        { to: "Team", label: "nav.team", icon: "users" },
        { to: "ShipTeam", label: "nav.teamPerf", icon: "award" },
        { to: "Bonus", label: "nav.bonus", icon: "wallet" },
        { to: "ShipSettings", label: "nav.settings", icon: "settings" },
        { href: "/hrms", label: "nav.attendance", icon: "clock" },
      ],
    },
  ],
};

// The souk portal (/souk): the sourcing / accountant / marketing / content
// configs above are its navs; a manager entering it gets the whole cycle in
// the order a product travels it — bought, received, shot, written, Live.
const SOUK_MANAGER = {
  home: "SoukBoard",
  nav: [
    {
      section: "nav.soukBuying",
      items: [
        { to: "SoukBoard", label: "nav.soukBoard", icon: "kanban" },
        { to: "SoukPerformance", label: "nav.soukPerformance", icon: "trending-up" },
        { to: "SoukPicks", label: "nav.soukPicks", icon: "sparkles" },
        { to: "SoukTrip", label: "nav.soukCustody", icon: "wallet" },
        { to: "SoukBuy", label: "nav.soukBuy", icon: "shopping-bag" },
        { to: "SoukStalls", label: "nav.soukStalls", icon: "store" },
        { to: "SoukMoney", label: "nav.soukMoney", icon: "receipt" },
        { to: "SoukScout", label: "nav.soukScout", icon: "map-pin" },
      ],
    },
    {
      section: "nav.soukWarehouse",
      items: [
        { to: "SoukReceive", label: "nav.soukReceive", icon: "package-check" },
        { to: "SoukPhoto", label: "nav.soukPhoto", icon: "camera" },
      ],
    },
    {
      section: "nav.soukPublish",
      items: [
        { to: "SoukStudio", label: "nav.soukStudio", icon: "image" },
        { to: "SoukContent", label: "nav.soukContent", icon: "notebook-pen" },
        { to: "SoukReview", label: "nav.soukReview", icon: "clipboard-check" },
      ],
    },
    {
      section: "nav.team",
      items: [
        { to: "Team", label: "nav.team", icon: "users" },
        { to: "SoukSettings", label: "nav.settings", icon: "settings" },
        { href: "/logistics/home", label: "nav.backToLogistics", icon: "warehouse" },
      ],
    },
  ],
};

// `surface`: "cc" (or true, the old boolean) | "ship" | "souk" | false for the floor.
function configFor(role, surface) {
  if (surface === "souk") {
    if (role === "manager") return SOUK_MANAGER;
    return ROLE_CONFIG[role] || ROLE_CONFIG.sourcing;
  }
  if (surface === "ship") {
    if (role === "manager") return SHIP_MANAGER;
    return ROLE_CONFIG[role] || ROLE_CONFIG.tracking;
  }
  if (surface) {
    if (role === "manager") return CC_MANAGER;
    return ROLE_CONFIG[role] || ROLE_CONFIG.confirmation;
  }
  return ROLE_CONFIG[role] || ROLE_CONFIG.picker;
}

/** Grouped nav for a role, minus the pages a manager hid for this user. */
export function navFor(role, hidden, cc = false) {
  const nav = configFor(role, cc).nav;
  if (!hidden || !hidden.length) return nav;
  const h = new Set(hidden);
  return nav
    .map((g) => ({ ...g, items: g.items.filter((i) => !h.has(i.to)) }))
    .filter((g) => g.items.length);
}

/** Flat list of nav items (for the command palette / route guard). */
export function navItemsFor(role, hidden, cc = false) {
  return navFor(role, hidden, cc).flatMap((g) => g.items);
}

export function homeRouteFor(role, hidden, cc = false) {
  const home = configFor(role, cc).home;
  if (hidden && hidden.includes(home)) {
    const first = navItemsFor(role, hidden, cc)[0];
    return first ? first.to : home;
  }
  return home;
}

export function isMobileRole(role) {
  return !!(ROLE_CONFIG[role] && ROLE_CONFIG[role].mobile);
}
