<template>
  <div v-if="loading" class="space-y-3">
    <div class="h-[92px] rounded-2xl bg-stone-100 ring-1 ring-stone-200/60 animate-pulse" />
    <div class="h-[260px] rounded-2xl bg-stone-50 ring-1 ring-stone-200/60 animate-pulse" />
  </div>
  <div v-else-if="failed" class="bg-white rounded-2xl ring-1 ring-stone-200/70 p-6 text-center">
    <div class="text-[13px] text-stone-600">{{ failed }}</div>
    <button class="mt-3 h-10 px-4 rounded-lg text-[12.5px] font-semibold bg-stone-100 text-stone-700" @click="load">{{ t('df.retry') }}</button>
  </div>
  <div v-else-if="!d.no" class="bg-white rounded-2xl ring-1 ring-stone-200/70 p-8 text-center">
    <div class="text-[15px] font-bold text-stone-900">{{ t('df.noneTitle') }}</div>
    <p class="text-[12.5px] text-stone-500 mt-1 max-w-[460px] mx-auto leading-relaxed">{{ t('df.noneBody') }}</p>
  </div>

  <div v-else class="space-y-4">
    <!-- What waits for the manager, dearest first, then the shelves that wait
         for a person: the longer a second count waits, the more has moved. -->
    <section class="bg-white rounded-2xl ring-1 overflow-hidden" :class="needs.length ? 'ring-rose-300' : 'ring-stone-200/70'">
      <div class="px-4 py-2.5 border-b border-stone-100 text-[13px] font-bold text-stone-900">{{ t('df.waiting') }} <span v-if="needs.length" class="tabular-nums text-stone-500">{{ needs.length }}</span></div>
      <div v-if="!needs.length" class="px-4 py-3 text-[12.5px] text-stone-500">{{ t('df.nothing') }}</div>
      <div v-else class="divide-y divide-stone-100 max-h-[420px] overflow-y-auto">
        <div v-for="s in needs" :key="s.id" class="px-4 py-3 flex items-center gap-x-3 gap-y-2 flex-wrap">
          <button class="font-mono text-[14px] font-bold text-stone-900 underline decoration-stone-300 underline-offset-4 h-10" @click="pick(s)">{{ ltr(s.shelf) }}</button>
          <div class="min-w-[180px] flex-1">
            <div class="text-[12.5px] text-stone-800">{{ why(s) }}</div>
            <div class="text-[11.5px] text-stone-500">{{ s.by.map(ltr).join(' · ') }}</div>
          </div>
          <template v-if="s.status === 'held' && s.reco">
            <router-link :to="{ name: 'CycleCount', query: { old: 1 } }" class="h-10 px-3 rounded-lg text-[12.5px] font-semibold bg-stone-100 text-stone-700 inline-flex items-center">{{ t('df.openQueue') }}</router-link>
          </template>
          <template v-else>
            <button v-if="!s.stuck" class="h-10 px-3 rounded-lg text-[12.5px] font-semibold disabled:opacity-50"
                    :class="arm === 're' + s.id ? 'bg-rose-600 text-white' : 'bg-stone-100 text-stone-700'"
                    :disabled="busy" @click="act('recount', s, 're')">{{ arm === 're' + s.id ? t('df.sureRecount') : t('df.recount') }}</button>
            <button v-if="s.status !== 'dispute'" class="h-10 px-3 rounded-lg text-[12.5px] font-semibold text-white disabled:opacity-50"
                    :class="arm === 'ap' + s.id ? 'bg-emerald-600' : 'bg-[var(--accent-600)]'"
                    :disabled="busy" @click="act('approve', s, 'ap')">{{ arm === 'ap' + s.id ? t('df.sure') : s.status === 'approval' ? t('df.approve') : t('df.tryAgain') }}</button>
            <button v-else class="h-10 px-3 rounded-lg text-[12.5px] font-semibold text-white bg-[var(--accent-600)]" @click="pick(s, 'wait')">{{ t('df.choose') }}</button>
          </template>
        </div>
      </div>
      <div v-for="g in late" :key="g.key" class="px-4 py-3 border-t border-stone-100">
        <div class="text-[12.5px] font-semibold text-stone-800">{{ g.title }} <span class="tabular-nums text-stone-500">{{ g.rows.length }}</span></div>
        <div class="flex flex-wrap gap-1.5 mt-2">
          <button v-for="s in g.rows.slice(0, 12)" :key="s.warehouse" class="h-9 px-2.5 rounded-lg ring-1 text-[12px] inline-flex items-center gap-1.5" :class="g.cls" :title="s.by.join(' · ')" @click="pick(s)">
            <span class="font-mono font-bold" dir="ltr">{{ s.shelf }}</span><span class="tabular-nums">{{ ago(s.wait) }}</span>
          </button>
          <span v-if="g.rows.length > 12" class="h-9 inline-flex items-center text-[12px] text-stone-500 tabular-nums">{{ ltr('+' + (g.rows.length - 12)) }}</span>
        </div>
      </div>
    </section>

    <CountBoard v-if="d.board && d.board.length" :board="d.board" :picked="shelf ? shelf.warehouse : ''" @pick="pick" />

    <!-- What the count says so far, over the lines two people agreed on -->
    <section class="bg-white rounded-2xl ring-1 ring-stone-200/70 overflow-hidden">
      <div class="grid grid-cols-2 md:grid-cols-4 gap-px bg-stone-100">
        <div v-for="k in kpis" :key="k.label" class="bg-white px-4 py-3">
          <div class="text-[22px] font-extrabold tabular-nums leading-tight" :class="k.cls">{{ k.value }}</div>
          <div class="text-[12px] font-semibold text-stone-700 mt-0.5">{{ k.label }}</div>
          <div class="text-[11.5px] text-stone-500 tabular-nums">{{ k.sub }}</div>
        </div>
      </div>
    </section>

    <!-- The differences -->
    <section ref="table" class="bg-white rounded-2xl ring-1 ring-stone-200/70 overflow-hidden scroll-mt-4">
      <div class="px-4 py-3 border-b border-stone-100 space-y-2.5">
        <!-- One shelf opened from the board: all its products, right ones too -->
        <div v-if="shelf" class="flex items-center gap-2 flex-wrap rounded-lg bg-stone-900 text-white ps-3 pe-1.5 py-1.5">
          <span class="text-[13px] font-bold">{{ t('df.shelf') }} <span class="font-mono" dir="ltr">{{ shelf.shelf }}</span></span>
          <span v-if="shelfNow" class="text-[12px] text-white/75">{{ shelfText }}</span>
          <button class="ms-auto h-9 px-3 rounded-md text-[12.5px] font-semibold bg-white/15 inline-flex items-center gap-1.5" @click="unpick"><Icon name="x" :size="14" />{{ t('df.allShelves') }}</button>
        </div>
        <!-- Count 1 against count 2, whatever the system says: green the two
             people agree, amber they do not. -->
        <div class="flex items-center gap-2 flex-wrap">
          <button v-for="a in pairs" :key="a.key" :aria-pressed="pair === a.key"
                  class="h-10 px-3 rounded-lg text-[12.5px] font-semibold ring-1 inline-flex items-center gap-1.5 transition-colors"
                  :class="pair === a.key ? a.on : a.off"
                  @click="setPair(a.key)"><Icon v-if="a.icon" :name="a.icon" :size="14" />{{ a.label }} <span v-if="a.n !== null" class="tabular-nums opacity-75">{{ fmt(a.n) }}</span></button>
          <span v-if="pulling" class="text-[11.5px] text-stone-500">{{ t('df.loadingMatched') }}</span>
        </div>
        <div class="flex items-center gap-2 flex-wrap">
          <button v-for="f in filters" :key="f.key"
                  class="h-9 px-3 rounded-lg text-[12.5px] font-semibold transition-colors"
                  :class="filter === f.key ? 'bg-stone-900 text-white' : 'bg-stone-100 text-stone-600'"
                  @click="filter = f.key">{{ f.label }} <span class="tabular-nums opacity-70">{{ f.n }}</span></button>
          <button class="ms-auto h-9 px-3 rounded-lg text-[12.5px] font-semibold text-stone-700 ring-1 ring-stone-200 inline-flex items-center gap-1.5 disabled:opacity-50"
                  :disabled="!list.length" @click="csv"><Icon name="download" :size="14" />{{ t('camp.export') }}</button>
        </div>
        <input v-model.trim="q" :placeholder="t('df.search')" class="w-full h-10 px-3 rounded-lg ring-1 ring-stone-200 text-[13px] focus:outline-none focus:ring-2" style="--tw-ring-color: var(--accent-400)" />
        <p class="text-[11.5px] text-stone-500 leading-relaxed">{{ t('df.frozen') }}</p>
      </div>
      <div v-if="!list.length" class="px-4 py-10 text-center text-[13px] text-stone-500">{{ pulling ? t('df.loadingMatched') : shelf && shelfNow && shelfNow.state === 'todo' ? t('df.b_todoHint') : shelf || d.lines.length || pair !== 'all' ? t('df.noMatch') : t('df.noDiff') }}</div>
      <div v-else class="overflow-x-auto">
        <table class="w-full text-[12.5px]">
          <thead>
            <tr class="text-[11.5px] text-stone-500 border-b border-stone-100">
              <th class="px-4 py-2 text-start font-semibold">{{ t('df.shelf') }}</th>
              <th class="px-2 py-2 text-start font-semibold">{{ t('df.item') }}</th>
              <th class="px-2 py-2 text-end font-semibold">{{ t('df.system') }}</th>
              <th v-for="n in 3" :key="n" class="px-2 py-2 text-end font-semibold whitespace-nowrap">{{ t('df.c' + n) }}</th>
              <th class="px-2 py-2 text-end font-semibold">{{ t('df.final') }}</th>
              <th class="px-2 py-2 text-end font-semibold">{{ t('df.delta') }}</th>
              <th class="px-2 py-2 text-end font-semibold">{{ t('df.value') }}</th>
              <th class="px-4 py-2 text-start font-semibold">{{ t('df.state') }}</th>
            </tr>
          </thead>
          <tbody class="divide-y divide-stone-50">
            <tr v-for="l in list.slice(0, limit)" :key="l.id + l.item" class="align-top">
              <td class="px-3 py-2.5 border-s-4 font-mono font-bold text-stone-900 whitespace-nowrap"
                  :class="l.agree === null ? 'border-s-transparent' : l.agree ? 'border-s-emerald-400' : 'border-s-amber-400'">{{ ltr(l.shelf) }}</td>
              <td class="px-2 py-2.5 min-w-[180px] max-w-[280px]">
                <div class="text-stone-800 truncate rtl:text-right" dir="auto" :title="l.name">{{ l.name }}</div>
                <div class="font-mono text-[11px] text-stone-500 truncate">{{ ltr(l.sku || l.item) }}</div>
              </td>
              <td class="px-2 py-2.5 text-end tabular-nums text-stone-600">{{ l.system }}</td>
              <td v-for="k in 3" :key="k" class="px-2 py-2.5 text-end tabular-nums whitespace-nowrap">
                <template v-if="l.counts[k - 1]">
                  <button v-if="l.state === 'dispute'" class="min-w-[44px] h-9 px-2 rounded-lg font-bold ring-1 disabled:opacity-50"
                          :class="arm === key(l, k) ? 'bg-emerald-600 text-white ring-emerald-600' : k < 3 ? PAIR.diff : 'text-[var(--accent-700)] ring-[var(--accent-300)]'"
                          :disabled="busy" :title="l.counts[k - 1].by" @click="rule(l, k)">{{ arm === key(l, k) ? t('df.sure') : l.counts[k - 1].n }}</button>
                  <span v-else class="inline-block min-w-[34px] text-center rounded-md px-1.5 py-0.5"
                        :class="k < 3 && l.agree !== null ? ['font-bold ring-1', PAIR[l.agree ? 'same' : 'diff']] : 'text-stone-700'"
                        :title="tip(l.counts[k - 1])">{{ l.counts[k - 1].n }}</span>
                  <div class="text-[10.5px] text-stone-400 truncate max-w-[84px] ms-auto" dir="auto">{{ l.counts[k - 1].by }}</div>
                </template>
                <span v-else class="text-stone-300">—</span>
              </td>
              <td class="px-2 py-2.5 text-end tabular-nums font-bold text-stone-900">{{ l.final === null ? '—' : l.final }}</td>
              <td class="px-2 py-2.5 text-end tabular-nums font-bold whitespace-nowrap" :class="tone(l)">{{ ltr(signed(l.delta)) }}</td>
              <td class="px-2 py-2.5 text-end tabular-nums whitespace-nowrap" :class="tone(l)">{{ ltr(signed(l.value)) }}</td>
              <td class="px-4 py-2.5 min-w-[150px]">
                <div class="font-semibold text-stone-800">{{ label(l) }}</div>
                <div v-if="l.agree !== null" class="text-[11px] font-semibold" :class="l.agree ? 'text-emerald-700' : 'text-amber-700'">{{ t(l.agree ? 'df.p_same' : 'df.p_diff') }}</div>
                <div v-for="(m, i) in l.moves" :key="i" class="text-[11px] text-stone-500">{{ t('df.moved').replace('{n}', m.qty).replace('{a}', ltr(sh(m.from))).replace('{b}', ltr(sh(m.to))) }}</div>
                <a v-if="l.reco" :href="'/app/stock-reconciliation/' + l.reco" target="_blank" rel="noopener" class="font-mono text-[11px] text-stone-500 underline">{{ ltr(l.reco) }}</a>
              </td>
            </tr>
          </tbody>
        </table>
        <button v-if="list.length > limit" class="w-full h-11 text-[12.5px] font-semibold text-[var(--accent-700)] border-t border-stone-100" @click="limit += 200">{{ t('df.more').replace('{n}', String(list.length - limit)) }}</button>
      </div>
    </section>

    <div class="grid md:grid-cols-2 gap-4">
      <section v-for="b in boards" :key="b.title" class="bg-white rounded-2xl ring-1 ring-stone-200/70 overflow-hidden">
        <div class="px-4 py-2.5 border-b border-stone-100">
          <div class="text-[13px] font-bold text-stone-900">{{ b.title }}</div>
          <div class="text-[11.5px] text-stone-500">{{ b.hint }}</div>
        </div>
        <div class="divide-y divide-stone-50 max-h-[320px] overflow-y-auto">
          <div v-for="r in b.rows" :key="r.name" class="px-4 py-2.5 flex items-center gap-3 text-[12.5px]">
            <span class="font-semibold text-stone-800 truncate flex-1" dir="auto">{{ r.name }}</span>
            <span class="text-[11.5px] text-stone-500 tabular-nums">{{ r.shelves }} {{ t('camp.bins') }} · {{ r.lines }} {{ t('cc.lines') }}</span>
            <span class="tabular-nums font-bold text-stone-900 w-[56px] text-end">{{ r.accuracy === null ? '—' : ltr(r.accuracy + '%') }}</span>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref } from "vue";
import Icon from "@/components/ui/Icon.vue";
import CountBoard from "@/components/CountBoard.vue";
import { api, apiPost } from "@/lib/resource";
import { downloadCsv, stampName } from "@/lib/csvExport.js";
import { useI18n } from "@/composables/useI18n";
import { useToast } from "@/composables/useToast";

const { t } = useI18n();
const { success, warn } = useToast();

const d = ref({ no: null, lines: [], shelves: [] });
const loading = ref(true);
const failed = ref("");
const busy = ref(false);
const arm = ref("");
const filter = ref("all");
const pair = ref("all");    // count 1 against count 2: all | same | diff
const pulling = ref(false); // fetching the lines nobody disagrees on
const shelf = ref(null);    // the one opened from the board: { warehouse, shelf }
const table = ref(null);
const LATE_MIN = 120;       // a second count that waits longer is chased
const q = ref("");
const limit = ref(200);

const ltr = (s) => `\u2066${s}\u2069`;
const sh = (w) => String(w || "").replace(" - JM", "");
const fmt = (v) => Number(v || 0).toLocaleString("en-US", { maximumFractionDigits: 0 });
const signed = (v) => (v > 0 ? "+" : "") + fmt(v);
const tone = (l) => (l.state !== "final" ? "text-stone-400" : l.kind === "misplaced" ? "text-sky-700" : l.delta < 0 ? "text-rose-600" : l.delta > 0 ? "text-emerald-600" : "text-stone-400");
const key = (l, k) => `${l.id}|${l.item}|${k}`;
const label = (l) => t(l.state !== "final" ? "df.s_" + l.state : l.delta ? "df.k_" + l.kind : "df.f_right");
// What was typed, when it is not the number shown: pieces in totes or movement
// between the counts moved it.
const tip = (c) => (c.raw === c.n ? c.by : t("df.raw").replace("{a}", c.by).replace("{n}", c.raw));
function serverText(s) {
  const m = /^lp:([A-Za-z0-9_]+)(?:\|(.*))?$/.exec(s || "");
  return m ? String(t("srv." + m[1], s)).replace("{0}", m[2] || "") : s;
}
function why(s) {
  // Both sides, not the net: 7,000 missing and 7,000 extra is not zero.
  if (s.status === "approval") return t("df.w_approval").replace("{a}", fmt(s.lost)).replace("{b}", fmt(s.found));
  if (s.status === "dispute") return t("df.w_dispute").replace("{n}", String(s.lines)).replace("{v}", fmt(s.stake));
  if (s.status === "posting") return t("df.w_stuck");
  const k = s.held?.kind;
  return t("df.w_held") + ": " + (k === "rate" ? t("cc.skippedRate") : k === "pair" ? t("cc.heldPair") : k === "queue" ? t("df.w_queue") : serverText(s.held?.reason) || "—");
}

const kpis = computed(() => {
  const x = d.value.totals;
  return [
    { label: t("df.missing"), value: fmt(x.missing), sub: `${fmt(x.lost)} MAD`, cls: x.missing ? "text-rose-600" : "text-stone-900" },
    { label: t("df.extra"), value: fmt(x.extra), sub: `${fmt(x.found)} MAD`, cls: x.extra ? "text-emerald-600" : "text-stone-900" },
    { label: t("df.misplaced"), value: fmt(x.misplaced), sub: t("df.misplacedSub"), cls: x.misplaced ? "text-sky-700" : "text-stone-900" },
    { label: t("df.accuracy"), value: x.accuracy === null ? "—" : ltr(x.accuracy + "%"), sub: t("df.ofLines").replace("{n}", fmt(x.lines)), cls: "text-stone-900" },
  ];
});
const PAIR = {
  same: "bg-emerald-50 text-emerald-800 ring-emerald-300",
  diff: "bg-amber-100 text-amber-900 ring-amber-400",
};
const pairs = computed(() => {
  const mine = shelf.value && d.value.lines.filter((l) => l.shelf === shelf.value.shelf);
  const n = mine ? { same: mine.filter(PAIR_TEST.same).length, diff: mine.filter(PAIR_TEST.diff).length }
    : d.value.pairs || { same: 0, diff: 0 };
  const off = "bg-white text-stone-600 ring-stone-200";
  return [
    { key: "all", label: t(shelf.value ? "df.p_whole" : "df.p_all"), n: null, on: "bg-stone-900 text-white ring-stone-900", off },
    { key: "same", icon: "check", label: t("df.p_same"), n: n.same, on: "bg-emerald-600 text-white ring-emerald-600", off: PAIR.same },
    { key: "diff", icon: "alert-triangle", label: t("df.p_diff"), n: n.diff, on: "bg-amber-400 text-stone-900 ring-amber-400", off: PAIR.diff },
  ];
});
// Nobody disagrees, the system included: listed only under "the two match".
const settledRight = (l) => l.agree === true && l.state === "final" && !l.delta;
const PAIR_TEST = { all: (l) => !settledRight(l), same: (l) => l.agree === true, diff: (l) => l.agree === false };
const inPair = computed(() => (shelf.value
  ? d.value.lines.filter((l) => l.shelf === shelf.value.shelf && (pair.value === "all" || PAIR_TEST[pair.value](l)))
  : d.value.lines.filter(PAIR_TEST[pair.value])));

// A shelf that is posting right now needs nobody; one that stopped half way does.
const needs = computed(() => d.value.shelves.filter((s) => s.status !== "posting" || s.stuck));

// ── one shelf, opened from the board or from what waits ──
const shelfNow = computed(() => shelf.value && (d.value.board || []).find((s) => s.warehouse === shelf.value.warehouse));
const shelfText = computed(() => {
  const s = shelfNow.value;
  const what = s.state === "diff" ? t(s.done ? "df.b_settled" : "df.b_third") : t("df.b_" + s.state);
  return s.by?.length ? `${what} · ${s.by.map(ltr).join(" · ")}` : what;
});
function pick(s, only) {
  shelf.value = { warehouse: s.warehouse, shelf: s.shelf };
  pair.value = "all"; filter.value = only || "all"; q.value = ""; limit.value = 200;
  pulling.value = true;
  load(true).finally(() => { pulling.value = false; });
  nextTick(() => table.value?.scrollIntoView({ behavior: "smooth", block: "start" }));
}
function unpick() { shelf.value = null; filter.value = "all"; load(true); }

// ── shelves waiting for a person, longest first ──
const ago = (m) => (m < 60 ? t("df.min") : m < 1440 ? t("df.hour") : t("df.day")).replace("{n}", String(Math.floor(m < 60 ? m : m < 1440 ? m / 60 : m / 1440)));
const late = computed(() => {
  if (!d.value.open) return [];
  const b = [...d.value.board].sort((x, y) => (y.wait || 0) - (x.wait || 0));
  return [
    { key: "third", title: t("df.lateThird"), cls: "bg-amber-100 ring-amber-300 text-amber-950", rows: b.filter((s) => s.state === "diff" && !s.done) },
    { key: "one", title: t("df.lateSecond"), cls: "bg-sky-50 ring-sky-300 text-sky-950", rows: b.filter((s) => s.state === "one" && s.wait >= LATE_MIN) },
  ].filter((g) => g.rows.length);
});
function setPair(k) {
  pair.value = k;
  limit.value = 200;
  filter.value = "all";
  if (k === "same") { pulling.value = true; load(true).finally(() => { pulling.value = false; }); }
}
const TESTS = {
  all: () => true,
  missing: (l) => l.state === "final" && l.kind === "missing",
  extra: (l) => l.state === "final" && l.kind === "extra",
  misplaced: (l) => l.kind === "misplaced",
  right: (l) => l.state === "final" && !l.delta,
  wait: (l) => l.state !== "final",
};
const filters = computed(() => Object.keys(TESTS).map((k) => ({ key: k, label: t("df.f_" + k), n: inPair.value.filter(TESTS[k]).length }))
  .filter((f) => f.key !== "right" || f.n));
const list = computed(() => {
  const s = q.value.toLowerCase();
  return inPair.value.filter((l) => TESTS[filter.value](l)
    && (!s || l.shelf.toLowerCase().startsWith(s) || l.sku.toLowerCase().includes(s) || l.item.includes(s) || l.name.toLowerCase().includes(s)));
});
const boards = computed(() => [
  { title: t("df.byAisle"), hint: t("df.byAisleHint"), rows: d.value.zones.map((z) => ({ ...z, name: z.zone })) },
  { title: t("df.byPerson"), hint: t("df.byPersonHint"), rows: d.value.people },
]);

let asked = 0;
async function load(quiet) {
  if (quiet !== true) loading.value = true;
  const mine = ++asked;
  try {
    const r = await api("blind_count.differences", { matched: pair.value === "same" ? 1 : 0, shelf: shelf.value?.warehouse || "" });
    // A slower, older answer must not take the lines just asked for away.
    if (mine === asked) { d.value = r; failed.value = ""; }
  }
  catch (e) { if (quiet !== true) failed.value = String(e.message || e); }
  finally { loading.value = false; }
}

let off = null;
function confirmFirst(k) {
  clearTimeout(off);
  if (arm.value === k) { arm.value = ""; return true; }
  arm.value = k;
  off = setTimeout(() => { arm.value = ""; }, 4000);
  return false;
}
async function run(method, args, title) {
  busy.value = true;
  try {
    const r = await apiPost("blind_count." + method, args);
    if (r.status === "held") warn(t("df.w_held"), serverText(r.held?.reason) || "");
    else success(title, "");
  } catch (e) {
    warn(t("df.actFail"), String(e.message || e));
  } finally {
    busy.value = false;
    load(true);
  }
}
function act(method, s, p) {
  if (confirmFirst(p + s.id)) run(method, { id: s.id }, t(method === "approve" ? "df.approved" : "df.recounted"));
}
function rule(l, k) {
  if (confirmFirst(key(l, k))) run("rule", { id: l.id, item: l.item, pick: k }, t("df.ruled"));
}

function csv() {
  const cols = ["shelf", "sku", "item", "name", "system", "c1", "by1", "c2", "by2", "c3", "by3", "pair", "final", "delta", "value", "state", "reco"];
  const names = { shelf: "df.shelf", name: "df.item", system: "df.system", c1: "df.c1", c2: "df.c2", c3: "df.c3", pair: "df.p_col", final: "df.final", delta: "df.delta", value: "df.value", state: "df.state", reco: "df.reco" };
  downloadCsv(stampName(`count-${d.value.no}-differences`),
    cols.map((k) => ({ key: k, label: names[k] ? t(names[k]) : k.startsWith("by") ? t("df.who") + " " + k[2] : k.toUpperCase() })),
    list.value.map((l) => ({
      ...l, state: label(l), pair: l.agree === null ? "" : t(l.agree ? "df.p_same" : "df.p_diff"),
      ...Object.fromEntries([0, 1, 2].flatMap((i) => [["c" + (i + 1), l.counts[i]?.n], ["by" + (i + 1), l.counts[i]?.by]])),
    })));
}

// Live while somebody is looking at it, and never under an armed button.
let tick = null;
onMounted(() => {
  load();
  tick = setInterval(() => { if (!document.hidden && !busy.value && !arm.value) load(true); }, 30000);
});
onBeforeUnmount(() => { clearInterval(tick); clearTimeout(off); });
</script>
