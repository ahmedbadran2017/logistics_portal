<template>
  <!-- Souk performance (أداء السوق): what we bought in the souk, how it sells,
       where it is stuck, and what to buy again before it runs out.
       Cover target: 5 days of selling (Ahmed, 2026-12-01). The restock is
         ceil(daily rate × (lead + 5) − free − on the way), per variant.
       Backend: souk_perf.performance (explains every number); the 09:00 bell
       is souk_perf.run_alert. -->
  <div class="st-live px-4 sm:px-5 pt-5 sm:pt-6 pb-10 max-w-[1240px] mx-auto flex flex-col gap-4">
    <header class="sk-hero flex flex-col gap-3">
      <div class="flex items-start gap-3">
        <span class="sk-ico sk-ico-lg sk-ico-solid"><Icon name="trending-up" :size="20" :stroke-width="2" /></span>
        <div class="min-w-0 flex-1">
          <h1 class="text-[19px] font-extrabold text-stone-900 leading-tight">{{ t('souk.perf.title') }}</h1>
          <p class="text-[12px] text-stone-600 leading-normal">{{ tt('souk.perf.sub', { d: data?.coverDays || 5 }) }}</p>
        </div>
        <button class="btn btn-line btn-sm inline-flex items-center" :disabled="loading" @click="load(true)"
                :aria-label="t('souk.perf.refresh')">
          <Icon name="refresh-cw" :size="14" :class="loading ? 'animate-spin' : ''" />
          <span class="hidden sm:inline">{{ t('souk.perf.refresh') }}</span>
        </button>
      </div>
      <div class="flex flex-wrap items-center gap-2 text-[12px] text-stone-600">
        <span>{{ t('souk.perf.lead') }}</span>
        <div class="inline-flex items-center rounded-full ring-1 ring-inset ring-stone-300 bg-white/85">
          <button class="w-9 h-9 text-[16px]" :aria-label="t('souk.perf.leadLess')" @click="setLead(lead - 1)">−</button>
          <b class="min-w-[56px] text-center text-stone-900 tabular-nums">{{ tt('souk.perf.days', { n: lead }) }}</b>
          <button class="w-9 h-9 text-[16px]" :aria-label="t('souk.perf.leadMore')" @click="setLead(lead + 1)">+</button>
        </div>
        <span v-if="data">· {{ tt('souk.perf.rateOver', { n: data.rateDays }) }} · {{ tt('souk.perf.updated', { t: (data.at || '').slice(11) }) }}</span>
      </div>
    </header>

    <div v-if="loading && !data" class="h-[260px] sk-sec animate-pulse" />

    <template v-else-if="data">
      <div v-if="!data.products.length" class="sk-sec px-5 py-10 text-center text-[14px] text-stone-600">{{ t('souk.perf.empty') }}</div>

      <template v-else>
        <!-- Stock that Shopify does not sell: first, always. -->
        <div v-for="p in offline" :key="'off' + p.key" role="alert"
             class="rounded-2xl bg-rose-50 ring-1 ring-inset ring-rose-200 px-4 py-3 flex items-start gap-3 text-rose-900">
          <Icon name="alert-triangle" :size="18" class="mt-0.5 shrink-0" />
          <div class="min-w-0 flex-1 text-[13px] leading-relaxed">
            <b dir="auto">{{ p.title }}</b> <span dir="ltr" class="text-rose-700">· {{ p.sku }}</span><br>
            {{ tt('souk.perf.offlineMsg', { s: shopWord(p.shopify), n: fmt(p.onHand) }) }}
          </div>
          <a v-if="p.shopifyUrl" :href="p.shopifyUrl" target="_blank" rel="noopener"
             class="btn btn-line btn-sm inline-flex items-center shrink-0">{{ t('souk.perf.openShopify') }}<Icon name="external-link" :size="13" /></a>
        </div>

        <!-- KPIs -->
        <div class="grid gap-2 grid-cols-2 md:grid-cols-3 lg:grid-cols-6">
          <div class="stat"><span>{{ t('souk.perf.k.spent') }}</span><b dir="ltr">{{ fmt(T.spent) }} <small>MAD</small></b></div>
          <div class="stat"><span>{{ t('souk.perf.k.money') }}</span><b dir="ltr">{{ fmt(T.money) }} <small>MAD</small></b></div>
          <div class="stat"><span>{{ t('souk.perf.k.shipped') }}</span><b>{{ fmt(T.shipped) }} <small>/ {{ fmt(T.bought) }}</small></b></div>
          <div class="stat"><span>{{ t('souk.perf.k.cancel') }}</span><b :class="T.cancelRate > 20 ? 'text-rose-700' : ''">{{ T.cancelRate ?? '—' }}%</b></div>
          <div class="stat"><span>{{ t('souk.perf.k.stock') }}</span><b>{{ fmt(T.onHand) }} <small dir="ltr">· {{ fmt(T.stockValue) }} MAD</small></b></div>
          <div class="stat"><span>{{ t('souk.perf.k.toBuy') }}</span><b :class="T.restockQty ? 'text-amber-800' : ''">{{ fmt(T.restockQty) }} <small dir="ltr">· {{ fmt(T.restockCost) }} MAD</small></b></div>
        </div>

        <!-- Restock -->
        <section v-if="restock.length" class="sk-sec st-buying">
          <div class="sk-sec-h">
            <span class="sk-ico"><Icon name="shopping-bag" :size="16" /></span>
            <div class="min-w-0 flex-1">
              <div class="sk-sec-t">{{ t('souk.perf.restockTitle') }}</div>
              <div class="sk-sec-s">{{ tt('souk.perf.restockRule', { l: lead, d: data.coverDays }) }}</div>
            </div>
          </div>
          <div v-for="(p, i) in restock" :key="'rs' + p.key" class="flex items-center gap-3 px-3.5 py-3" :class="i ? 'border-t border-stone-100' : ''">
            <img v-if="p.image" :src="p.image" alt="" class="w-11 h-11 rounded-xl object-cover ring-1 ring-stone-200 shrink-0" />
            <div class="min-w-0 flex-1">
              <div class="text-[14px] font-semibold text-stone-900 truncate" dir="auto">{{ p.title }}</div>
              <div class="text-[12px] text-stone-600">
                <span v-for="(r, j) in p.restock" :key="r.itemCode"><template v-if="j"> · </template><span dir="ltr">{{ r.sku }}</span> × <b>{{ r.qty }}</b></span>
                · {{ coverText(p) }}
              </div>
            </div>
            <div class="text-end shrink-0">
              <div class="text-[15px] font-extrabold text-stone-900 tabular-nums">{{ fmt(p.restockQty) }}</div>
              <div class="text-[12px] text-stone-600 tabular-nums" dir="ltr">≈ {{ fmt(p.restockCost) }} MAD</div>
            </div>
            <button v-if="data.canBuy" class="btn btn-st btn-sm inline-flex items-center shrink-0" @click="rebuy(p)">
              <Icon name="rotate-ccw" :size="14" />{{ t('souk.perf.rebuy') }}
            </button>
          </div>
        </section>

        <!-- Products -->
        <section class="sk-sec">
          <div class="sk-sec-h">
            <span class="sk-ico"><Icon name="package" :size="16" /></span>
            <div class="min-w-0 flex-1">
              <div class="sk-sec-t">{{ t('souk.perf.productsTitle') }}</div>
              <div class="sk-sec-s">{{ tt('souk.perf.productsSub', { n: data.products.length, d: day(data.since) }) }}</div>
            </div>
          </div>
          <div class="flex gap-1.5 overflow-x-auto px-3.5 pt-3 pb-1" role="group" :aria-label="t('souk.perf.filter')">
            <button type="button" class="cat" :aria-pressed="!filter" @click="filter = ''">{{ t('souk.perf.all') }} · {{ data.products.length }}</button>
            <button v-for="s in usedStatuses" :key="s" type="button" class="cat" :aria-pressed="filter === s"
                    @click="filter = filter === s ? '' : s">{{ t('souk.perf.s.' + s) }} · {{ T.byStatus[s] }}</button>
          </div>

          <div class="hidden lg:grid perf-row perf-head px-3.5 pt-3 pb-2 text-[12px] text-stone-500">
            <span>{{ t('souk.perf.col.product') }}</span><span>{{ t('souk.perf.col.rate') }}</span><span>{{ t('souk.perf.col.free') }}</span>
            <span>{{ t('souk.perf.col.cover') }}</span><span>{{ t('souk.perf.col.shipped') }}</span><span>{{ t('souk.perf.col.margin') }}</span>
            <span>{{ t('souk.perf.col.cancel') }}</span><span>{{ t('souk.perf.col.status') }}</span>
          </div>

          <div v-for="p in shown" :key="p.key" class="border-t border-stone-100">
            <button type="button" class="w-full text-start px-3.5 py-3 hover:bg-stone-50 grid gap-2 lg:perf-row lg:grid"
                    :aria-expanded="open === p.key" @click="open = open === p.key ? '' : p.key">
              <span class="flex items-center gap-3 min-w-0">
                <img v-if="p.image" :src="p.image" alt="" class="w-11 h-11 rounded-xl object-cover ring-1 ring-stone-200 shrink-0" />
                <span v-else class="w-11 h-11 rounded-xl st-tint st-fg flex items-center justify-center shrink-0"><Icon name="package" :size="16" /></span>
                <span class="min-w-0">
                  <span class="block text-[14px] font-semibold text-stone-900 truncate" dir="auto">{{ p.title }}</span>
                  <span class="block text-[12px] text-stone-500 truncate"><span dir="ltr">{{ p.sku }}</span>
                    <template v-if="p.variants.length > 1"> · {{ tt('souk.perf.variantsN', { n: p.variants.length }) }}</template>
                    <template v-if="p.stage && p.stage !== 'live'"> · {{ t('souk.perf.stage') }} {{ p.stage }}</template></span>
                </span>
                <span class="lg:hidden ms-auto"><span class="chip" :class="statusCls(p.status)">{{ t('souk.perf.s.' + p.status) }}</span></span>
              </span>
              <span class="grid grid-cols-4 gap-2 lg:contents text-[13px] tabular-nums">
                <span><i class="mlbl">{{ t('souk.perf.col.rate') }}</i>{{ p.rate || '—' }}</span>
                <span><i class="mlbl">{{ t('souk.perf.col.free') }}</i>{{ fmt(p.free) }}<small v-if="p.onTheWay" class="text-sky-700"> +{{ fmt(p.onTheWay) }}</small></span>
                <span :class="coverCls(p)"><i class="mlbl">{{ t('souk.perf.col.cover') }}</i>{{ p.cover == null ? '—' : tt('souk.perf.days', { n: p.cover }) }}</span>
                <span><i class="mlbl">{{ t('souk.perf.col.shipped') }}</i>{{ fmt(p.shipped) }}<small class="text-stone-500"> / {{ fmt(p.bought) }}</small></span>
                <span class="hidden lg:block">{{ p.margin == null ? '—' : p.margin + '%' }}</span>
                <span class="hidden lg:block" :class="p.cancelRate > 20 ? 'text-rose-700' : ''">{{ p.cancelRate == null ? '—' : p.cancelRate + '%' }}</span>
                <span class="hidden lg:block"><span class="chip" :class="statusCls(p.status)">{{ t('souk.perf.s.' + p.status) }}</span></span>
              </span>
            </button>

            <!-- the product, opened -->
            <div v-if="open === p.key" class="px-3.5 pb-4 flex flex-col gap-3">
              <div class="grid gap-2 grid-cols-2 sm:grid-cols-4">
                <div class="stat"><span>{{ t('souk.perf.f.received') }}</span><b>{{ fmt(p.received) }} <small>/ {{ fmt(p.bought) }}</small></b></div>
                <div class="stat"><span>{{ t('souk.perf.f.orders') }}</span><b>{{ fmt(p.ordered) }} <small>· {{ fmt(p.orders) }} {{ t('souk.perf.f.ordersWord') }}</small></b></div>
                <div class="stat"><span>{{ t('souk.perf.f.open') }}</span><b>{{ fmt(p.open) }}</b></div>
                <div class="stat"><span>{{ t('souk.perf.f.returned') }}</span><b>{{ fmt(p.returned) }} <small>· {{ t('souk.perf.f.cancelled') }} {{ fmt(p.cancelled) }}</small></b></div>
              </div>
              <div v-if="p.receiving || p.studio" class="flex flex-wrap gap-2">
                <span v-if="p.receiving" class="chip bg-amber-50 text-amber-900"><Icon name="inbox" :size="12" />{{ tt('souk.perf.inReceiving', { n: fmt(p.receiving) }) }}</span>
                <span v-if="p.studio" class="chip bg-violet-50 text-violet-800"><Icon name="camera" :size="12" />{{ tt('souk.perf.inStudio', { n: fmt(p.studio) }) }}</span>
              </div>

              <div class="overflow-x-auto">
                <table class="w-full text-[12.5px] tabular-nums">
                  <thead class="text-stone-500"><tr>
                    <th class="text-start font-medium py-1.5">{{ t('souk.perf.v.variant') }}</th>
                    <th class="font-medium">{{ t('souk.perf.col.rate') }}</th><th class="font-medium">{{ t('souk.perf.col.free') }}</th>
                    <th class="font-medium">{{ t('souk.perf.v.shelf') }}</th><th class="font-medium">{{ t('souk.perf.col.shipped') }}</th>
                    <th class="font-medium">{{ t('souk.perf.v.cost') }}</th><th class="font-medium">{{ t('souk.perf.v.toBuy') }}</th>
                  </tr></thead>
                  <tbody>
                    <tr v-for="v in p.variants" :key="v.itemCode" class="border-t border-stone-100 text-center">
                      <td class="text-start py-1.5" dir="ltr">{{ v.sku }}</td>
                      <td>{{ round1(v.recent / winOf(p)) || '—' }}</td><td>{{ fmt(v.free) }}</td><td>{{ fmt(v.shelf) }}</td>
                      <td>{{ fmt(v.shipped) }}</td><td dir="ltr">{{ fmt(v.landed || (v.spent / (v.bought || 1))) }}</td>
                      <td class="font-bold">{{ (p.restock.find((r) => r.itemCode === v.itemCode) || {}).qty || '—' }}</td>
                    </tr>
                  </tbody>
                </table>
              </div>

              <div>
                <div class="text-[12px] font-bold text-stone-700 mb-1">{{ t('souk.perf.batches') }}</div>
                <div v-for="b in p.batches" :key="b.po + b.sku" class="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[12.5px] py-1 border-t border-stone-100">
                  <span class="text-stone-500 w-[88px]">{{ day(b.date) }}</span>
                  <span dir="ltr" class="font-semibold">{{ b.sku }} × {{ fmt(b.qty) }}</span>
                  <span dir="ltr" class="text-stone-600">{{ fmt(b.rate) }} MAD</span>
                  <span class="text-stone-600 truncate">{{ b.stall }}</span>
                  <span v-if="b.received < b.qty" class="chip bg-sky-50 text-sky-800">{{ tt('souk.perf.onTheWay', { n: fmt(b.qty - b.received) }) }}</span>
                  <span class="text-stone-400 ms-auto" dir="ltr">{{ b.po }}</span>
                </div>
              </div>

              <div class="flex flex-wrap gap-2">
                <router-link v-if="p.card" :to="{ name: 'SoukProduct', params: { name: p.card } }" class="btn btn-line btn-sm inline-flex items-center">
                  <Icon name="file-text" :size="14" />{{ t('souk.perf.openCard') }}</router-link>
                <button v-if="data.canBuy" class="btn btn-line btn-sm inline-flex items-center" @click="rebuy(p)">
                  <Icon name="rotate-ccw" :size="14" />{{ t('souk.perf.rebuy') }}</button>
              </div>
            </div>
          </div>
        </section>

        <!-- The cycle in units -->
        <section class="sk-sec">
          <div class="sk-sec-h">
            <span class="sk-ico"><Icon name="route" :size="16" /></span>
            <div class="min-w-0 flex-1"><div class="sk-sec-t">{{ t('souk.perf.funnelTitle') }}</div>
              <div class="sk-sec-s">{{ t('souk.perf.funnelSub') }}</div></div>
          </div>
          <div class="sk-sec-b flex flex-col gap-2.5">
            <div v-for="f in funnel" :key="f.k" class="grid grid-cols-[120px_minmax(0,1fr)_56px] items-center gap-2 text-[13px]">
              <span class="text-stone-700">{{ t('souk.perf.fn.' + f.k) }}</span>
              <span class="h-2.5 rounded-full bg-stone-100 overflow-hidden"><i class="block h-full rounded-full" :class="f.cls"
                    :style="{ width: Math.min(100, Math.round(f.v / (T.bought || 1) * 100)) + '%' }" /></span>
              <b class="tabular-nums text-end">{{ fmt(f.v) }}</b>
            </div>
          </div>
        </section>

        <div class="grid gap-4 lg:grid-cols-2">
          <section class="sk-sec">
            <div class="sk-sec-h"><span class="sk-ico"><Icon name="store" :size="16" /></span>
              <div class="sk-sec-t flex-1">{{ t('souk.perf.stallsTitle') }}</div></div>
            <div v-for="(s, i) in data.stalls" :key="s.stall" class="flex items-center gap-3 px-3.5 py-2.5 text-[13px]" :class="i ? 'border-t border-stone-100' : ''">
              <router-link :to="{ name: 'SoukStalls', params: { name: s.stall } }" class="min-w-0 flex-1 font-semibold text-stone-900 truncate" dir="ltr">{{ s.label }}</router-link>
              <span class="text-stone-600">{{ tt('souk.perf.posN', { n: s.pos }) }}</span>
              <span class="tabular-nums" dir="ltr">{{ fmt(s.spent) }} MAD</span>
              <span class="chip bg-stone-100 text-stone-700">{{ tt('souk.perf.sold', { n: s.sellThrough ?? '—' }) }}</span>
            </div>
          </section>
          <section class="sk-sec">
            <div class="sk-sec-h"><span class="sk-ico"><Icon name="user" :size="16" /></span>
              <div class="sk-sec-t flex-1">{{ t('souk.perf.buyersTitle') }}</div></div>
            <div v-for="(u, i) in data.buyers" :key="u.user" class="flex items-center gap-3 px-3.5 py-2.5 text-[13px]" :class="i ? 'border-t border-stone-100' : ''">
              <span class="min-w-0 flex-1 font-semibold text-stone-900 truncate">{{ u.name }}</span>
              <span class="text-stone-600">{{ tt('souk.perf.posN', { n: u.pos }) }} · {{ tt('souk.perf.productsN', { n: u.products }) }}</span>
              <span class="tabular-nums" dir="ltr">{{ fmt(u.spent) }} MAD</span>
            </div>
          </section>
        </div>
      </template>
    </template>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from "vue";
import { useRouter } from "vue-router";
import Icon from "@/components/ui/Icon.vue";
import { api } from "@/lib/resource";
import { useI18n } from "@/composables/useI18n";
import { useToast } from "@/composables/useToast";

const { t, locale } = useI18n();
const { warn } = useToast();
const router = useRouter();

const tt = (k, vars = {}) => {
  let s = String(t(k));
  for (const [a, b] of Object.entries(vars)) s = s.split("{" + a + "}").join(String(b ?? ""));
  return s;
};
const fmt = (n) => Math.round(Number(n || 0)).toLocaleString("fr-FR");
const round1 = (n) => Math.round(Number(n || 0) * 10) / 10;
const day = (s) => {
  if (!s) return "";
  const d = new Date(String(s).slice(0, 10) + "T12:00:00");
  if (isNaN(d)) return String(s);
  return d.toLocaleDateString(locale.value === "ar" ? "ar-MA" : locale.value === "fr" ? "fr-FR" : "en-GB",
    { day: "numeric", month: "short" });
};

// The lead time is the viewer's own guess at the market today: kept on this
// phone, not a setting (the cover target is the setting).
const LEAD_KEY = "lp_souk_perf_lead";
const readLead = () => { try { const n = parseInt(localStorage.getItem(LEAD_KEY), 10); return isNaN(n) ? 1 : n; } catch (_) { return 1; } };
const lead = ref(readLead());

const data = ref(null);
const loading = ref(true);
const filter = ref("");
const open = ref("");

async function load(fresh = false) {
  loading.value = true;
  try {
    data.value = await api("souk_perf.performance", { lead: lead.value, fresh: fresh ? 1 : 0 });
  } catch (e) {
    warn(t("souk.failed"), String(e.message || e));
  } finally {
    loading.value = false;
  }
}
function setLead(n) {
  lead.value = Math.max(0, Math.min(14, n));
  try { localStorage.setItem(LEAD_KEY, String(lead.value)); } catch (_) { /* private mode */ }
  load();
}

const T = computed(() => data.value?.totals || {});
const offline = computed(() => (data.value?.products || []).filter((p) => p.status === "offline"));
const restock = computed(() => (data.value?.products || []).filter((p) => p.restockQty > 0));
const STATUS_ORDER = ["offline", "buyNow", "selling", "new", "slow", "stale"];
const usedStatuses = computed(() => STATUS_ORDER.filter((s) => T.value.byStatus?.[s]));
const shown = computed(() => (data.value?.products || []).filter((p) => !filter.value || p.status === filter.value));

const statusCls = (s) => ({
  offline: "bg-rose-100 text-rose-800", buyNow: "bg-amber-100 text-amber-900", selling: "bg-emerald-50 text-emerald-800",
  new: "bg-sky-50 text-sky-800", slow: "bg-stone-100 text-stone-700", stale: "bg-stone-200 text-stone-700",
}[s] || "bg-stone-100 text-stone-700");
const target = computed(() => lead.value + (data.value?.coverDays || 5));
const coverCls = (p) => (p.cover == null ? "text-stone-400" : p.cover < lead.value + 1 ? "text-rose-700 font-bold"
  : p.cover < target.value ? "text-amber-800 font-bold" : "");
const coverText = (p) => (!p.free ? t("souk.perf.out") : tt("souk.perf.coverLeft", { n: p.cover }));
const shopWord = (s) => t("souk.perf.shop." + String(s || "unknown").toLowerCase());
// The window the server divided by, to show each variant's own rate.
const winOf = (p) => {
  const days = data.value?.rateDays || 7;
  if (!p.firstSale) return days;
  const d = Math.floor((Date.now() - new Date(p.firstSale.slice(0, 10) + "T00:00:00")) / 864e5) + 1;
  return Math.max(1, Math.min(days, d));
};

const funnel = computed(() => [
  { k: "bought", v: T.value.bought, cls: "bg-emerald-600" },
  { k: "received", v: T.value.received, cls: "bg-emerald-500" },
  { k: "ordered", v: T.value.ordered, cls: "bg-sky-600" },
  { k: "shipped", v: T.value.shipped, cls: "bg-sky-500" },
  { k: "cancelled", v: T.value.cancelled, cls: "bg-rose-500" },
  { k: "returned", v: T.value.returned, cls: "bg-amber-500" },
  { k: "onHand", v: T.value.onHand, cls: "bg-stone-500" },
]);

function rebuy(p) {
  const qty = p.restock.map((r) => `${r.itemCode}:${r.qty}`).join(",");
  router.push({ name: "SoukBuy", query: { again: p.card || p.variants[0].itemCode, kind: p.card ? "souk" : "item", ...(qty ? { qty } : {}) } });
}

onMounted(() => load());
</script>

<style scoped>
.btn { flex-shrink: 0; height: 2.75rem; padding-block: 0; padding-inline: 0.875rem; border-radius: 0.75rem; font-size: 13px; font-weight: 600;
  gap: 0.375rem; white-space: nowrap; }
@media (min-width: 1024px) { .btn { height: 2.375rem; } }
.btn:disabled { opacity: .45; cursor: not-allowed; }
.btn-sm { height: 2.25rem; padding-inline: 0.625rem; font-size: 12px; }
.btn-st { background: rgb(var(--st)); color: #fff; font-weight: 700; }
.btn-st:hover { background: rgb(var(--st-ink)); }
.btn-line { background: rgb(255 255 255 / .85); color: rgb(28 25 23); box-shadow: inset 0 0 0 1px rgb(214 211 209); }
:global(html[data-theme="dark"] .st-live .btn-line) { background: #292524; color: #f5f5f4; box-shadow: inset 0 0 0 1px rgb(87 83 78); }
:global(html[data-theme="dark"] .st-live .btn-st) { color: rgb(28 25 23); }

.chip { display: inline-flex; align-items: center; gap: 4px; min-height: 26px; padding: 2px 10px; border-radius: 9999px; font-size: 12px; font-weight: 600; white-space: nowrap; }
:deep(.cat) { flex-shrink: 0; min-height: 36px; padding: 0 12px; border-radius: 9999px; font-size: 13px; font-weight: 600;
  background: #fff; color: rgb(68 64 60); box-shadow: inset 0 0 0 1px rgb(214 211 209); white-space: nowrap; }
:deep(.cat[aria-pressed="true"]) { background: rgb(var(--st) / .10); color: rgb(var(--st-ink)); box-shadow: inset 0 0 0 2px rgb(var(--st)); }
:global(html[data-theme="dark"] .st-live .cat) { background: #292524; color: #e7e5e4; box-shadow: inset 0 0 0 1px rgb(87 83 78); }

.stat { display: flex; flex-direction: column; gap: 2px; padding: 10px 12px; border-radius: 12px; background: rgb(var(--st) / .05);
  box-shadow: inset 0 0 0 1px rgb(var(--st) / .14); }
.stat span { font-size: 12px; color: rgb(87 83 78); }
.stat b { font-size: 17px; font-weight: 800; color: rgb(28 25 23); font-variant-numeric: tabular-nums; }
.stat small { font-size: 12px; font-weight: 600; color: rgb(87 83 78); }
:global(html[data-theme="dark"] .st-live .stat b) { color: #f5f5f4; }
:global(html[data-theme="dark"] .st-live .stat span), :global(html[data-theme="dark"] .st-live .stat small) { color: rgb(168 162 158); }

/* One product row: on a desk, a table line; on a phone, a card with labels. */
.mlbl { display: block; font-style: normal; font-size: 11px; color: rgb(120 113 108); }
@media (min-width: 1024px) {
  .perf-row { grid-template-columns: minmax(0, 2.6fr) 70px 80px 80px 90px 64px 64px 110px; align-items: center; gap: 8px; }
  .lg\:perf-row { grid-template-columns: minmax(0, 2.6fr) 70px 80px 80px 90px 64px 64px 110px; align-items: center; gap: 8px; }
  .mlbl { display: none; }
}
</style>
