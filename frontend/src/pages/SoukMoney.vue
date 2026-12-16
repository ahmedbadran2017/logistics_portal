<template>
  <!-- Souk money (/souk/money): the accountant's desk for the market.
       To invoice → what arrived and is not in the books (one tap = the
       Purchase Invoice from the receipts, payments applied oldest first);
       stalls → the balance, pay a stall, link payments to invoices; coming
       later → pieces the stall promised, with their age and WhatsApp;
       transport → spread into the pieces' cost by weight.
       Backend: souk_money.money_boot / bill / pay / link / spread_freight,
       souk.later_to_debt, souk.allocate_transport. -->
  <div class="st-buying px-4 sm:px-5 pt-5 sm:pt-6 pb-16 max-w-[1240px] mx-auto flex flex-col gap-4">
    <div v-if="loading && !d" class="h-[220px] sk-sec animate-pulse" />

    <template v-else-if="d">
      <header class="sk-hero flex flex-col gap-3">
        <div class="flex items-start gap-3">
          <span class="sk-ico sk-ico-lg sk-ico-solid"><Icon name="wallet" :size="20" :stroke-width="2" /></span>
          <div class="min-w-0 flex-1">
            <h1 class="text-[19px] font-extrabold text-stone-900 leading-tight">{{ t('souk.money.title') }}</h1>
            <p class="text-[12px] text-stone-600 leading-normal">{{ t('souk.money.sub') }}</p>
          </div>
          <button type="button" class="shrink-0 w-11 h-11 rounded-lg hover:bg-stone-100 inline-flex items-center justify-center text-stone-600"
                  :aria-label="t('common.refresh', 'Refresh')" :disabled="loading" @click="load">
            <Icon name="refresh-cw" :size="17" :class="loading ? 'animate-spin' : ''" />
          </button>
        </div>
        <div class="grid grid-cols-2 sm:grid-cols-5 gap-2">
          <button v-for="k in kpis" :key="k.tab" type="button"
                  class="rounded-xl bg-white/85 ring-1 ring-inset px-3 py-2 text-start flex flex-col gap-0.5"
                  :class="tab === k.tab ? 'ring-[rgb(var(--st)/.5)] shadow-[inset_0_0_0_1px_rgb(var(--st)/.35)]' : 'ring-stone-200'"
                  @click="tab = k.tab">
            <span class="text-[11px] font-semibold text-stone-600 truncate">{{ t(k.label) }}</span>
            <span class="text-[16px] font-extrabold tabular-nums" :class="k.tone" dir="ltr">{{ fmt(k.value) }} <small class="text-[11px] font-semibold text-stone-500">MAD</small></span>
            <span v-if="k.sub" class="text-[11px] text-stone-500 truncate">{{ k.sub }}</span>
          </button>
        </div>
      </header>

      <nav class="flex gap-1.5 overflow-x-auto -mx-1 px-1" role="tablist">
        <button v-for="x in TABS" :key="x.key" type="button" role="tab" :aria-selected="tab === x.key"
                class="h-11 px-3.5 rounded-xl text-[13px] font-bold whitespace-nowrap inline-flex items-center gap-1.5"
                :class="tab === x.key ? 'st-solid' : 'bg-white ring-1 ring-inset ring-stone-200 text-stone-700'"
                @click="tab = x.key">
          <Icon :name="x.icon" :size="15" />{{ t(x.label) }}
          <span v-if="x.n()" class="min-w-[22px] h-[20px] px-1.5 rounded-full text-[11px] tabular-nums inline-flex items-center justify-center"
                :class="tab === x.key ? 'bg-white/25' : 'bg-stone-100'">{{ x.n() }}</span>
        </button>
      </nav>

      <!-- ── to invoice ─────────────────────────────────────────────────── -->
      <section v-if="tab === 'bill'" class="sk-sec">
        <div class="sk-sec-h">
          <span class="sk-ico"><Icon name="receipt" :size="16" /></span>
          <p class="text-[12px] text-stone-600 leading-normal flex-1 m-0">{{ t('souk.money.billHint') }}</p>
        </div>
        <div v-if="!d.toBill.length" class="px-5 py-10 text-center text-[14px] text-stone-600">{{ t('souk.money.billNone') }}</div>
        <template v-else>
          <div class="flex items-center gap-3 px-3.5 py-2.5 border-b border-stone-100 flex-wrap">
            <label class="inline-flex items-center gap-2 min-h-11 cursor-pointer text-[13px] font-semibold">
              <input type="checkbox" class="w-5 h-5 accent-[var(--accent-600)]" :checked="allPicked" @change="pickAll($event.target.checked)" />
              {{ t('souk.money.selectAll') }}
            </label>
            <select v-model="stallFilter" class="h-11 rounded-lg ring-1 ring-inset ring-stone-300 bg-white px-2 text-[13px] border-0">
              <option value="">{{ t('souk.money.colStall') }} — {{ d.toBill.length }}</option>
              <option v-for="s in billStalls" :key="s" :value="s">{{ s }}</option>
            </select>
            <button type="button" class="ms-auto btn btn-st h-11 px-4 inline-flex items-center gap-1.5" :disabled="busy || !picked.length" @click="billPicked">
              <Icon name="receipt" :size="15" />{{ tt('souk.money.billAll', { n: picked.length }) }} · <span class="tabular-nums" dir="ltr">{{ fmt(pickedAmount) }}</span>
            </button>
          </div>
          <div v-if="billMsg" class="mx-3.5 mt-3 rounded-xl bg-emerald-50 ring-1 ring-inset ring-emerald-200 p-3 text-[13px] text-emerald-900">{{ billMsg }}</div>
          <div v-if="billErrs.length" class="mx-3.5 mt-3 rounded-xl bg-rose-50 ring-1 ring-inset ring-rose-200 p-3 text-[13px] text-rose-800 flex flex-col gap-1">
            <b>{{ tt('souk.money.billErrors', { n: billErrs.length }) }}</b>
            <span v-for="e in billErrs" :key="e.po + (e.pr || '')" class="font-mono text-[12px]" dir="ltr">{{ e.po }} {{ e.pr }} — {{ e.error }}</span>
          </div>
          <div class="flex flex-col">
            <label v-for="(o, i) in billRows" :key="o.po"
                   class="flex items-center gap-3 px-3.5 py-2.5 min-h-[60px] cursor-pointer hover:bg-stone-50"
                   :class="i ? 'border-t border-stone-100' : ''">
              <input type="checkbox" class="w-5 h-5 shrink-0 accent-[var(--accent-600)]" :checked="!!pick[o.po]" @change="pick[o.po] = $event.target.checked" />
              <div class="min-w-0 flex-1 flex flex-col">
                <span class="text-[14px] font-semibold truncate">{{ o.stall }}<span v-if="o.title" class="font-normal text-stone-600"> · {{ o.title }}</span></span>
                <span class="text-[12px] text-stone-600 truncate">
                  <span class="font-mono" dir="ltr">{{ o.po }}</span> · {{ o.date }} · {{ tt('souk.money.pieces', { n: o.pieces }) }}
                  <template v-if="o.method"> · {{ t('souk.money.method_' + o.method, o.method) }}</template>
                  <template v-if="o.ref"> · {{ tt('souk.money.ref', { r: o.ref }) }}</template>
                </span>
                <span v-if="o.owed" class="text-[12px] font-semibold text-amber-800">{{ tt('souk.money.owed', { m: fmt(o.owed) + ' MAD' }) }}</span>
              </div>
              <span class="shrink-0 text-[11px] font-bold rounded-full px-2 py-0.5" :class="o.age > 7 ? 'bg-rose-50 text-rose-700' : 'bg-stone-100 text-stone-600'">{{ tt('souk.money.age', { n: o.age }) }}</span>
              <span class="shrink-0 w-[92px] text-end text-[14px] font-bold tabular-nums" dir="ltr">{{ fmt(o.amount) }}</span>
            </label>
          </div>
        </template>
      </section>

      <!-- ── stalls & payments ───────────────────────────────────────────── -->
      <template v-else-if="tab === 'stalls'">
        <section class="sk-sec">
          <div class="sk-sec-h">
            <span class="sk-ico"><Icon name="store" :size="16" /></span>
            <p class="text-[12px] text-stone-600 leading-normal flex-1 m-0">{{ t('souk.money.balanceHint') }}</p>
          </div>
          <div v-if="msg" class="mx-3.5 mt-3 rounded-xl bg-emerald-50 ring-1 ring-inset ring-emerald-200 p-3 text-[13px] text-emerald-900">{{ msg }}</div>
          <div class="flex flex-col">
            <div v-for="(r, i) in d.stalls" :key="r.stall" class="px-3.5 py-3 flex flex-col gap-2" :class="i ? 'border-t border-stone-100' : ''">
              <div class="flex items-start gap-3 flex-wrap">
                <div class="min-w-0 flex-1 flex flex-col">
                  <router-link :to="{ name: 'SoukStalls', params: { name: r.stall } }" class="text-[14px] font-bold truncate hover:underline">{{ r.stall }}</router-link>
                  <span class="text-[12px] text-stone-600 flex flex-wrap gap-x-3">
                    <span>{{ t('souk.money.colBooks') }} <b class="tabular-nums" dir="ltr">{{ fmt(r.books) }}</b></span>
                    <span v-if="r.notBilled">{{ t('souk.money.colNotBilled') }} <b class="tabular-nums" dir="ltr">{{ fmt(r.notBilled) }}</b></span>
                    <span v-if="r.openInvoices">{{ t('souk.money.colOpen') }} <b class="tabular-nums" dir="ltr">{{ r.openInvoices }} · {{ fmt(r.openAmount) }}</b></span>
                    <span v-if="r.unallocated" class="text-amber-800">{{ t('souk.money.colUnalloc') }} <b class="tabular-nums" dir="ltr">{{ fmt(r.unallocated) }}</b></span>
                  </span>
                </div>
                <div class="shrink-0 text-end flex flex-col">
                  <span class="text-[16px] font-extrabold tabular-nums" :class="r.balance < 0 ? 'text-rose-700' : 'text-stone-900'" dir="ltr">{{ fmt(Math.abs(r.balance)) }}</span>
                  <span class="text-[11px] font-semibold" :class="r.balance < 0 ? 'text-rose-700' : 'text-stone-500'">{{ r.balance < 0 ? t('souk.money.balanceTheyOwe') : t('souk.money.balanceWeOwe') }}</span>
                </div>
              </div>
              <div class="flex gap-2 flex-wrap">
                <button type="button" class="h-11 px-3.5 rounded-lg st-solid text-[13px] font-bold inline-flex items-center gap-1.5" @click="openPay(r)">
                  <Icon name="banknote" :size="15" />{{ t('souk.money.pay') }}
                </button>
                <button v-if="r.canLink" type="button" class="h-11 px-3.5 rounded-lg bg-white ring-1 ring-inset ring-stone-300 text-[13px] font-bold inline-flex items-center gap-1.5"
                        :disabled="busy" @click="linkStall(r)">
                  <Icon name="link" :size="15" />{{ t('souk.money.link') }}
                </button>
              </div>
              <!-- the payment form, under its stall -->
              <form v-if="payFor === r.stall" class="rounded-xl bg-stone-50 ring-1 ring-inset ring-stone-200 p-3 grid gap-2.5 sm:grid-cols-2" @submit.prevent="submitPay">
                <h3 class="sm:col-span-2 m-0 text-[14px] font-bold">{{ tt('souk.money.payTitle', { s: r.stall }) }}</h3>
                <label class="flex flex-col gap-1 text-[13px] font-semibold text-stone-700">{{ t('souk.money.payAmount') }}
                  <input v-model="pf.amount" type="number" inputmode="decimal" min="1" required class="h-11 rounded-lg border border-stone-300 px-3 text-[16px] tabular-nums bg-white" />
                </label>
                <label class="flex flex-col gap-1 text-[13px] font-semibold text-stone-700">{{ t('souk.money.payAccount') }}
                  <select v-model="pf.account" required class="h-11 rounded-lg border border-stone-300 px-2 text-[14px] bg-white">
                    <option value="" disabled>—</option>
                    <option v-for="a in d.accounts" :key="a.name" :value="a.name">{{ a.name }}</option>
                  </select>
                </label>
                <label class="flex flex-col gap-1 text-[13px] font-semibold text-stone-700">{{ t('souk.money.payRef') }}
                  <input v-model="pf.ref" class="h-11 rounded-lg border border-stone-300 px-3 text-[16px] bg-white" />
                </label>
                <label class="flex flex-col gap-1 text-[13px] font-semibold text-stone-700">{{ t('souk.money.payDate') }}
                  <input v-model="pf.date" type="date" :max="today" required class="h-11 rounded-lg border border-stone-300 px-3 text-[16px] bg-white" />
                </label>
                <label class="sm:col-span-2 flex flex-col gap-1 text-[13px] font-semibold text-stone-700">{{ t('souk.money.payNote') }}
                  <input v-model="pf.note" class="h-11 rounded-lg border border-stone-300 px-3 text-[16px] bg-white" />
                </label>
                <div class="sm:col-span-2 flex gap-2 justify-end">
                  <button type="button" class="h-11 px-4 rounded-lg bg-white ring-1 ring-inset ring-stone-300 text-[13px] font-bold" @click="payFor = ''">{{ t('souk.money.cancel') }}</button>
                  <button type="submit" class="h-11 px-4 rounded-lg st-solid text-[13px] font-bold" :disabled="busy">{{ t('souk.money.paySubmit') }}</button>
                </div>
              </form>
            </div>
          </div>
        </section>

        <section v-if="d.recent.length" class="sk-sec">
          <div class="sk-sec-h"><span class="sk-ico"><Icon name="banknote" :size="16" /></span><h2 class="sk-sec-t m-0">{{ t('souk.money.recent') }}</h2></div>
          <div v-for="(p, i) in d.recent" :key="p.pe" class="px-3.5 py-2 flex items-center gap-3 text-[13px]" :class="i ? 'border-t border-stone-100' : ''">
            <span class="font-mono text-[12px] text-stone-600 shrink-0" dir="ltr">{{ p.date }}</span>
            <span class="min-w-0 flex-1 truncate"><b>{{ p.stall }}</b> · <span class="text-stone-600">{{ p.ref }}</span></span>
            <span v-if="p.unallocated" class="shrink-0 text-[11px] font-bold rounded-full px-2 py-0.5 bg-amber-50 text-amber-800">{{ tt('souk.money.unlinked', { m: fmt(p.unallocated) }) }}</span>
            <span class="shrink-0 font-bold tabular-nums" dir="ltr">{{ fmt(p.amount) }}</span>
          </div>
        </section>
      </template>

      <!-- ── coming later ────────────────────────────────────────────────── -->
      <section v-else-if="tab === 'later'" class="sk-sec">
        <div class="sk-sec-h">
          <span class="sk-ico"><Icon name="clock" :size="16" /></span>
          <p class="text-[12px] text-stone-600 leading-normal flex-1 m-0">{{ tt('souk.money.laterHint', { d: d.laterDays }) }}</p>
        </div>
        <div v-if="!d.later.length" class="px-5 py-10 text-center text-[14px] text-stone-600">{{ t('souk.money.laterNone') }}</div>
        <div v-for="(x, i) in d.later" :key="x.po + x.part" class="px-3.5 py-3 flex items-center gap-3 flex-wrap" :class="i ? 'border-t border-stone-100' : ''">
          <div class="min-w-0 flex-1 flex flex-col">
            <span class="text-[14px] font-bold truncate">{{ x.stall }}
              <span v-if="x.late" class="ms-1 text-[11px] font-bold rounded-full px-2 py-0.5 bg-rose-50 text-rose-700 ring-1 ring-inset ring-rose-200">{{ t('souk.money.laterLate') }} · {{ tt('souk.money.age', { n: x.age }) }}</span>
            </span>
            <span class="text-[12px] text-stone-600 truncate"><span class="font-mono" dir="ltr">{{ x.po }}</span> · {{ tt('souk.money.since', { d: x.since }) }} · {{ x.lines.map((l) => l.n + ' × ' + l.sku).join(', ') }}</span>
          </div>
          <span class="shrink-0 font-bold tabular-nums" dir="ltr">{{ fmt(x.value) }}</span>
          <a v-if="waOf(x)" :href="waOf(x)" target="_blank" rel="noopener"
             class="h-11 px-3 rounded-lg bg-white ring-1 ring-inset ring-emerald-200 text-emerald-800 text-[13px] font-bold inline-flex items-center gap-1.5">
            <Icon name="message-circle" :size="15" />{{ t('souk.money.waAsk') }}
          </a>
          <button type="button" class="h-11 px-3 rounded-lg bg-white ring-1 ring-inset ring-rose-200 text-rose-700 text-[13px] font-bold" :disabled="busy" @click="toDebt(x)">{{ t('souk.money.toDebt') }}</button>
        </div>
      </section>

      <!-- ── transport ───────────────────────────────────────────────────── -->
      <section v-else-if="tab === 'freight'" class="sk-sec">
        <div class="sk-sec-h">
          <span class="sk-ico"><Icon name="truck" :size="16" /></span>
          <p class="text-[12px] text-stone-600 leading-normal flex-1 m-0">{{ t('souk.money.freightHint') }}</p>
        </div>
        <div v-if="msg" class="mx-3.5 mt-3 rounded-xl bg-emerald-50 ring-1 ring-inset ring-emerald-200 p-3 text-[13px] text-emerald-900">{{ msg }}</div>
        <div v-if="!d.freight.length && !d.trips.length" class="px-5 py-10 text-center text-[14px] text-stone-600">{{ t('souk.money.freightNone') }}</div>
        <div class="px-3.5 pt-3 flex items-center gap-2 flex-wrap" v-if="d.freight.length">
          <span class="text-[13px] font-semibold text-stone-700">{{ t('souk.money.spreadFrom') }}</span>
          <select v-model="freightAcct" class="h-11 min-w-0 flex-1 rounded-lg border border-stone-300 px-2 text-[13px] bg-white">
            <option value="">—</option>
            <option v-for="a in d.accounts" :key="a.name" :value="a.name">{{ a.name }}</option>
          </select>
        </div>
        <div v-for="(f, i) in d.freight" :key="f.po + f.part + f.i" class="px-3.5 py-3 flex items-center gap-3 flex-wrap" :class="i ? 'border-t border-stone-100' : 'mt-2'">
          <div class="min-w-0 flex-1 flex flex-col">
            <span class="text-[14px] font-bold truncate">{{ f.stall }}</span>
            <span class="text-[12px] text-stone-600 truncate"><span class="font-mono" dir="ltr">{{ f.po }}</span> · {{ f.at }} · {{ t('souk.money.freightBy_' + f.by, f.by) }}</span>
          </div>
          <span class="shrink-0 font-bold tabular-nums" dir="ltr">{{ fmt(f.amount) }}</span>
          <button type="button" class="h-11 px-3 rounded-lg st-solid text-[13px] font-bold" :disabled="busy" @click="spread(f)">{{ t('souk.money.spread') }}</button>
        </div>
        <div v-for="tr in d.trips" :key="'t' + tr.trip" class="px-3.5 py-3 flex items-center gap-3 flex-wrap border-t border-stone-100">
          <div class="min-w-0 flex-1 flex flex-col">
            <span class="text-[14px] font-bold truncate">{{ tt('souk.money.trip', { n: tr.trip }) }}</span>
            <span class="text-[12px] text-stone-600 truncate">{{ tr.date }} · {{ tr.status }}<template v-if="tr.status === 'Open'"> · {{ t('souk.money.tripHint') }}</template></span>
          </div>
          <span class="shrink-0 font-bold tabular-nums" dir="ltr">{{ fmt(tr.amount) }}</span>
          <button type="button" class="h-11 px-3 rounded-lg st-solid text-[13px] font-bold" :disabled="busy || tr.status === 'Open'" @click="spreadTrip(tr)">{{ t('souk.money.spread') }}</button>
        </div>
      </section>
    </template>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted } from "vue";
import Icon from "@/components/ui/Icon.vue";
import { api, apiPost } from "@/lib/resource";
import { useI18n } from "@/composables/useI18n";
import { useToast } from "@/composables/useToast";

const { t } = useI18n();
const { warn, success } = useToast();
const tt = (k, vars) => Object.entries(vars || {}).reduce((s, [a, v]) => s.split("{" + a + "}").join(String(v)), t(k));
const fmt = (n) => Math.round(Number(n || 0)).toLocaleString("fr-FR");
const today = new Date().toISOString().slice(0, 10);

const d = ref(null);
const loading = ref(true);
const busy = ref(false);
const tab = ref("bill");
const msg = ref("");
const pick = reactive({});
const stallFilter = ref("");
const billMsg = ref("");
const billErrs = ref([]);
const payFor = ref("");
const ACCT_KEY = "lp.souk.money.account";
const pf = reactive({ amount: "", account: "", ref: "", date: today, note: "" });
const freightAcct = ref("");

const TABS = [
  { key: "bill", label: "souk.money.tabBill", icon: "receipt", n: () => d.value?.toBill.length || 0 },
  { key: "stalls", label: "souk.money.tabStalls", icon: "store", n: () => d.value?.stalls.filter((s) => s.canLink).length || 0 },
  { key: "later", label: "souk.money.tabLater", icon: "clock", n: () => d.value?.later.length || 0 },
  { key: "freight", label: "souk.money.tabFreight", icon: "truck", n: () => (d.value?.freight.length || 0) + (d.value?.trips.length || 0) },
];
const kpis = computed(() => {
  const x = d.value?.totals || {};
  return [
    { tab: "bill", label: "souk.money.kToBill", value: x.toBill, sub: x.toBillN ? String(x.toBillN) : "", tone: x.toBill ? "text-amber-800" : "" },
    { tab: "stalls", label: "souk.money.kUnalloc", value: x.unallocated, tone: x.unallocated ? "text-amber-800" : "" },
    { tab: "stalls", label: "souk.money.kOpen", value: x.openInvoices },
    { tab: "later", label: "souk.money.kLater", value: x.later, sub: x.laterLate ? `${x.laterLate} ${t("souk.money.laterLate")}` : "", tone: x.laterLate ? "text-rose-700" : "" },
    { tab: "freight", label: "souk.money.kFreight", value: x.freight },
  ];
});

const billStalls = computed(() => [...new Set((d.value?.toBill || []).map((o) => o.stall))].sort());
const billRows = computed(() => (d.value?.toBill || []).filter((o) => !stallFilter.value || o.stall === stallFilter.value));
const picked = computed(() => billRows.value.filter((o) => pick[o.po]));
const pickedAmount = computed(() => picked.value.reduce((s, o) => s + o.amount, 0));
const allPicked = computed(() => billRows.value.length > 0 && billRows.value.every((o) => pick[o.po]));
function pickAll(on) { for (const o of billRows.value) pick[o.po] = on; }

async function load() {
  loading.value = true;
  try {
    d.value = await api("souk_money.money_boot");
    for (const k of Object.keys(pick)) if (!d.value.toBill.some((o) => o.po === k)) delete pick[k];
  } catch (e) {
    warn(t("souk.failed"), String(e.message || e));
  } finally {
    loading.value = false;
  }
}

async function billPicked() {
  const rows = picked.value.slice(0, 60);
  if (!rows.length) return;
  if (!window.confirm(tt("souk.money.billConfirm", { n: rows.length, m: fmt(pickedAmount.value) }))) return;
  busy.value = true;
  billMsg.value = "";
  billErrs.value = [];
  try {
    const r = await apiPost("souk_money.bill", { pos: JSON.stringify(rows.map((o) => o.po)) });
    billMsg.value = r.made.length ? tt("souk.money.billDone", { n: r.made.length, a: fmt(r.made.reduce((s, x) => s + x.advance, 0)) }) : "";
    billErrs.value = r.errors || [];
    for (const o of rows) delete pick[o.po];
    await load();
  } catch (e) {
    warn(t("souk.failed"), String(e.message || e));
  } finally {
    busy.value = false;
  }
}

function openPay(r) {
  payFor.value = r.stall;
  msg.value = "";
  let acct = "";
  try { acct = localStorage.getItem(ACCT_KEY) || ""; } catch (_) { /* private mode */ }
  Object.assign(pf, { amount: "", ref: "", note: "", date: today,
    account: d.value.accounts.some((a) => a.name === acct) ? acct : (d.value.custodyAccount || "") });
}
async function submitPay() {
  const amount = Number(pf.amount);
  if (!(amount > 0) || !pf.account) return;
  if (!window.confirm(tt("souk.money.payConfirm", { m: fmt(amount), s: payFor.value, a: pf.account }))) return;
  busy.value = true;
  try {
    const r = await apiPost("souk_money.pay", { payload: JSON.stringify({ stall: payFor.value, ...pf, amount }) });
    try { localStorage.setItem(ACCT_KEY, pf.account); } catch (_) { /* private mode */ }
    msg.value = tt("souk.money.payDone", { pe: r.pe, a: fmt(r.applied), r: fmt(r.advance) });
    payFor.value = "";
    await load();
  } catch (e) {
    warn(t("souk.failed"), String(e.message || e));
  } finally {
    busy.value = false;
  }
}

async function linkStall(r) {
  if (!window.confirm(tt("souk.money.linkConfirm", { s: r.stall }))) return;
  busy.value = true;
  try {
    const x = await apiPost("souk_money.link", { stall: r.stall });
    msg.value = x.linked ? tt("souk.money.linkDone", { n: x.linked, m: fmt(x.amount) }) : t("souk.money.linkNone");
    await load();
  } catch (e) {
    warn(t("souk.failed"), String(e.message || e));
  } finally {
    busy.value = false;
  }
}

function waOf(x) {
  const wa = x.wa;
  if (!wa) return "";
  const lines = x.lines.map((l) => `${l.n} × ${l.sku}`).join(", ");
  return `https://wa.me/${wa}?text=${encodeURIComponent(tt("souk.money.waMsg", { po: x.po, lines }))}`;
}
async function toDebt(x) {
  if (!window.confirm(tt("souk.money.toDebtConfirm", { n: x.pieces, m: fmt(x.value) }))) return;
  busy.value = true;
  try {
    const r = await apiPost("souk.later_to_debt", { po: x.po, part: x.part });
    success(tt("souk.money.toDebtDone", { m: fmt(r.owed) }));
    await load();
  } catch (e) {
    warn(t("souk.failed"), String(e.message || e));
  } finally {
    busy.value = false;
  }
}

async function spread(f) {
  if (!freightAcct.value) { warn(t("souk.money.chooseAccount")); return; }
  busy.value = true;
  try {
    const r = await apiPost("souk_money.spread_freight", { po: f.po, part: f.part, i: f.i, account: freightAcct.value });
    msg.value = tt("souk.money.spreadDone", { lcv: r.lcv, how: t(r.byWeight ? "souk.money.byWeight" : "souk.money.byValue") });
    await load();
  } catch (e) {
    warn(t("souk.failed"), String(e.message || e));
  } finally {
    busy.value = false;
  }
}
async function spreadTrip(tr) {
  busy.value = true;
  try {
    const r = await apiPost("souk.allocate_transport", { trip: tr.trip });
    msg.value = tt("souk.money.spreadDone", { lcv: r.lcv, how: t(r.byWeight ? "souk.money.byWeight" : "souk.money.byValue") });
    await load();
  } catch (e) {
    warn(t("souk.failed"), String(e.message || e));
  } finally {
    busy.value = false;
  }
}

onMounted(load);
</script>
