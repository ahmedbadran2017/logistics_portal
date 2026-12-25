<template>
  <div class="space-y-4">
    <!-- 1 · Which shelf. A scan first; the list is for a shelf with no label. -->
    <template v-if="!sheet">
      <div class="bg-white rounded-2xl ring-1 ring-stone-200/70 p-4 space-y-3">
        <div class="flex items-center gap-2 flex-wrap">
          <span class="text-[14px] font-bold text-stone-900">{{ t('bc.pickTitle') }}</span>
          <span class="ms-auto text-[11.5px] text-stone-400 tabular-nums">{{ t('camp.title') }} #{{ boot.no }}</span>
        </div>
        <p class="text-[12.5px] text-stone-500 leading-relaxed">{{ t('bc.how') }}</p>
        <ScanInput ref="shelfScan" :placeholder="t('bc.scanShelf')" @scan="onShelfScan" />
      </div>

      <div class="bg-white rounded-2xl ring-1 ring-stone-200/70 overflow-hidden">
        <div class="px-4 pt-3 pb-3 border-b border-stone-100 space-y-2.5">
          <div class="flex items-center gap-1.5 flex-wrap">
            <button v-for="g in groups" :key="g.key"
                    class="h-10 px-3 rounded-lg text-[12.5px] font-semibold whitespace-nowrap transition-colors"
                    :class="stage === g.key ? 'bg-stone-900 text-white' : 'bg-stone-100 text-stone-600'"
                    @click="stage = g.key">
              {{ g.label }} <span class="tabular-nums opacity-70">{{ g.n }}</span>
            </button>
          </div>
          <div v-if="zones.length > 1" class="flex items-center gap-1.5 flex-wrap">
            <button v-for="z in ['', ...zones]" :key="z || 'all'"
                    class="h-9 min-w-[40px] px-2.5 rounded-lg text-[12px] font-semibold whitespace-nowrap ring-1 transition-colors"
                    :class="zone === z ? 'ring-[var(--accent-500)] text-[var(--accent-700)] bg-[var(--accent-50)]' : 'ring-stone-200 text-stone-500 bg-white'"
                    @click="zone = z">{{ z || t('cc.fAll') }}</button>
          </div>
        </div>
        <div v-if="!shown.length" class="px-4 py-8 text-center text-[12.5px] text-stone-400">{{ t('bc.noneHere') }}</div>
        <div v-else class="p-3 grid grid-cols-3 sm:grid-cols-5 md:grid-cols-7 gap-2 max-h-[56vh] overflow-y-auto">
          <button v-for="s in shown" :key="s.warehouse"
                  class="h-12 px-1 rounded-xl font-mono text-[13px] font-bold text-stone-800 bg-stone-50 ring-1 ring-stone-200 active:bg-stone-200 disabled:opacity-50 truncate"
                  :disabled="opening" @click="open(s.warehouse)">{{ ltr(s.short) }}</button>
        </div>
      </div>
    </template>

    <!-- 2 · The sheet. What is here, never how many. -->
    <template v-else>
      <div class="bg-white rounded-2xl ring-1 ring-[var(--accent-300)] shadow-md overflow-hidden">
        <div class="px-4 pt-3 pb-3 border-b border-stone-100 sticky top-0 bg-white z-10 space-y-2.5">
          <div class="flex items-center gap-2">
            <button class="w-10 h-10 -ms-2 rounded-lg flex items-center justify-center text-stone-500 active:bg-stone-100"
                    :title="t('bc.back')" :aria-label="t('bc.back')" @click="leave">
              <Icon name="chevron-left" :size="18" class="rtl:rotate-180" />
            </button>
            <span class="text-[18px] font-bold text-stone-900 font-mono">{{ ltr(short(sheet.warehouse)) }}</span>
            <span class="ms-auto text-[12.5px] text-stone-500 tabular-nums font-semibold">{{ filled }}/{{ rows.length }} {{ t('cc.counted') }}</span>
          </div>
          <p v-if="sheet.stage === 'third'" class="text-[12.5px] text-stone-600">{{ t('bc.thirdHint') }}</p>
          <ScanInput ref="itemScan" :placeholder="t('bc.scanItem')" @scan="onItemScan" />
        </div>

        <div v-if="!rows.length" class="px-5 py-8 text-center text-[13px] text-stone-500 leading-relaxed">{{ t('bc.emptyShelf') }}</div>
        <div class="divide-y divide-stone-100">
          <div v-for="r in rows" :key="r.itemCode" :id="'bc-' + r.itemCode" class="px-3 py-3"
               :class="needs === r.itemCode ? 'bg-amber-50' : ''">
            <div class="flex items-center gap-2.5">
              <img v-if="r.image" :src="r.image" alt="" loading="lazy" @error="hideImg"
                   class="w-14 h-14 rounded-xl object-cover ring-1 ring-stone-200 bg-stone-50 flex-shrink-0" />
              <span v-else class="w-14 h-14 rounded-xl bg-stone-100 ring-1 ring-stone-200 flex items-center justify-center flex-shrink-0 text-stone-400">
                <Icon name="package" :size="18" />
              </span>
              <div class="min-w-0 flex-1">
                <div class="text-[13px] font-semibold text-stone-900 leading-tight line-clamp-2"><bdi>{{ r.name }}</bdi></div>
                <div class="font-mono text-[11px] text-stone-500 mt-0.5 truncate">{{ ltr(r.sku || r.itemCode) }}</div>
                <button v-if="r.added" class="mt-0.5 text-[11.5px] font-semibold text-stone-500 underline" @click="drop(r)">{{ t('bc.addedRemove') }}</button>
              </div>
            </div>
            <div class="flex items-center gap-1.5 mt-2.5">
              <button class="h-11 px-3 rounded-xl text-[12.5px] font-semibold ring-1"
                      :class="r.counted === 0 ? 'bg-stone-900 text-white ring-stone-900' : 'bg-white text-stone-600 ring-stone-200'"
                      @click="put(r, 0)">{{ t('bc.zero') }}</button>
              <span class="flex-1" />
              <button class="w-12 h-11 rounded-xl bg-stone-100 text-stone-700 text-[20px] font-bold active:bg-stone-200 disabled:opacity-30"
                      :disabled="!Number(r.counted)" :aria-label="'−1'" @click="put(r, Math.max(0, (Number(r.counted) || 0) - 1))">−</button>
              <input :value="r.counted" type="number" min="0" step="1" inputmode="numeric" placeholder="—"
                     class="w-[72px] h-11 text-center text-[18px] font-extrabold tabular-nums rounded-xl ring-1 ring-stone-300 text-stone-900 focus:outline-none focus:ring-2"
                     style="--tw-ring-color: var(--accent-400)" :aria-label="r.name"
                     @input="setQty(r, $event)" @keydown.enter.prevent="itemScan?.refocus()" />
              <button class="w-12 h-11 rounded-xl text-white text-[20px] font-bold active:opacity-80 bg-[var(--accent-600)]"
                      :aria-label="'+1'" @click="put(r, (Number(r.counted) || 0) + 1)">+</button>
            </div>
          </div>
        </div>

        <div class="px-4 py-3 border-t border-stone-100 sticky bottom-0 bg-white">
          <button class="w-full h-12 rounded-xl text-[14px] font-bold text-white disabled:opacity-50 transition-colors"
                  :class="armed ? 'bg-emerald-600' : 'bg-[var(--accent-600)]'"
                  :disabled="busy" @click="send">
            {{ busy ? t('bc.sending') : armed ? t('bc.sure') : filled < rows.length ? t('bc.leftN').replace('{n}', String(rows.length - filled)) : rows.length ? t('bc.done') : t('bc.doneEmpty') }}
          </button>
        </div>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, ref, watch } from "vue";
import Icon from "@/components/ui/Icon.vue";
import ScanInput from "@/components/ui/ScanInput.vue";
import { api, apiPost } from "@/lib/resource";
import { useAuth } from "@/composables/useAuth";
import { useI18n } from "@/composables/useI18n";
import { useToast } from "@/composables/useToast";

// The blind count: one person, one shelf, no numbers from the system. This
// screen never says how a count compared with anybody else's, because the
// people using it are the ones being compared.
const props = defineProps({ initial: { type: Object, required: true }, bin: { type: String, default: "" } });

const { t } = useI18n();
const { success, warn } = useToast();
const { user } = useAuth();

const boot = ref(props.initial);
const stage = ref("first");
const zone = ref("");
const sheet = ref(null);
const rows = ref([]);
const opening = ref(false);
const busy = ref(false);
const armed = ref(false);
const needs = ref("");
const shelfScan = ref(null);
const itemScan = ref(null);

const short = (w) => String(w || "").replace(" - JM", "");
// A shelf code ends in a dot sometimes; inside Arabic the dot jumps sides.
const ltr = (s) => `\u2066${s}\u2069`;
const hideImg = (e) => { if (e?.target) e.target.style.display = "none"; };

const groups = computed(() => ["first", "second", "third"].map((k) => ({
  key: k, label: t("bc.g_" + k), n: boot.value.shelves.filter((s) => s.stage === k).length })));
const zones = computed(() => [...new Set(boot.value.shelves.filter((s) => s.stage === stage.value).map((s) => s.zone))].sort());
const shown = computed(() => boot.value.shelves
  .filter((s) => s.stage === stage.value && (!zone.value || s.zone === zone.value))
  .sort((a, b) => (a.walk || 1e9) - (b.walk || 1e9) || a.short.localeCompare(b.short, "en", { numeric: true })));
watch(zones, (z) => { if (zone.value && !z.includes(zone.value)) zone.value = ""; });

const filled = computed(() => rows.value.filter((r) => r.counted !== "").length);

// ── the draft: a PDA that dies mid-shelf must not cost the walk. Keyed by
// person, so the next one to pick the device up never sees these numbers.
const draftKey = () => `lp_bc_${boot.value.no}_${sheet.value.warehouse}_${user.value}_${sheet.value.stage}`;
function saveDraft() {
  if (!sheet.value) return;
  try { localStorage.setItem(draftKey(), JSON.stringify(rows.value.filter((r) => r.counted !== "" || r.added))); } catch { /* private mode */ }
}
function clearDraft() { try { localStorage.removeItem(draftKey()); } catch { /* same */ } }
function loadDraft() {
  try {
    for (const d of JSON.parse(localStorage.getItem(draftKey()) || "[]")) {
      const r = rows.value.find((x) => x.itemCode === d.itemCode);
      // Its old seal comes back with it: if the shelf changed since, the
      // server asks for that line again.
      if (r) { r.counted = d.counted; r.seal = d.seal; }
      else if (d.added) rows.value.push(d);
    }
  } catch { /* an unreadable draft is no draft */ }
}
watch(rows, () => { armed.value = false; saveDraft(); }, { deep: true });

async function refresh() {
  try {
    const b = await api("blind_count.boot");
    if (b.active) boot.value = b;
  } catch { /* the list on screen still works */ }
}

function onShelfScan(raw) {
  const code = String(raw || "").trim().toUpperCase().replace(/\s*-\s*JM$/, "");
  const hit = boot.value.shelves.find((s) => s.short.trim().toUpperCase() === code);
  open(hit ? hit.warehouse : `${code} - JM`);
}

async function open(warehouse) {
  if (opening.value) return;
  opening.value = true;
  try {
    const r = await apiPost("blind_count.open_shelf", { warehouse });
    if (!r.ok) {
      shelfScan.value?.showError(t("bc.r_" + r.reason));
      refresh();
      return;
    }
    sheet.value = { warehouse: r.warehouse, stage: r.stage };
    rows.value = r.rows.map((x) => ({ ...x, counted: "" }));
    needs.value = "";
    loadDraft();
  } catch (e) {
    warn(t("mv.loadFail"), String(e.message || e));
  } finally { opening.value = false; }
}

function leave() { sheet.value = null; rows.value = []; refresh(); }

// Every tap hands the focus back to the scan field: the PDA commits a scan
// into whatever is focused, and nothing at all when nothing is.
function put(r, n) { r.counted = n; itemScan.value?.refocus(); }
function setQty(r, e) {
  const v = e.target.value;
  const n = parseInt(v, 10);
  if (n > 9999) {
    // No shelf holds this many. It is a barcode, scanned into the number box.
    e.target.value = r.counted;
    itemScan.value?.showError(t("bc.scanInBox"));
    itemScan.value?.refocus();
    return;
  }
  r.counted = v === "" || Number.isNaN(n) || n < 0 ? "" : n;
}
function drop(r) { rows.value = rows.value.filter((x) => x !== r); }

async function onItemScan(raw) {
  const code = String(raw || "").trim();
  let r = rows.value.find((x) => x.sku === code || x.itemCode === code);
  if (!r) {
    let res;
    try { res = await apiPost("stock_moves.receive_lookup", { code }); }
    catch (e) { itemScan.value?.showError(String(e.message || e)); return; }
    if (!res.ok) { itemScan.value?.showError(t("pickm.unknown")); return; }
    r = rows.value.find((x) => x.itemCode === res.itemCode);
    if (!r) {
      // A third count settles the lines it was given, and only those.
      if (sheet.value.stage === "third") { itemScan.value?.showError(t("bc.notAsked")); return; }
      rows.value.unshift({ itemCode: res.itemCode, sku: res.sku, name: res.name, image: res.image, counted: 1, added: true });
      itemScan.value?.showSuccess(`${res.name} · 1`);
      return;
    }
  }
  r.counted = (Number(r.counted) || 0) + 1;
  itemScan.value?.showSuccess(`${r.name} · ${r.counted}`);
}

function goTo(code) {
  needs.value = code;
  nextTick(() => document.getElementById("bc-" + code)?.scrollIntoView({ block: "center", behavior: "smooth" }));
}

async function send() {
  const gap = rows.value.find((r) => r.counted === "");
  if (gap) { goTo(gap.itemCode); return; }
  if (!armed.value) { armed.value = true; setTimeout(() => { armed.value = false; }, 4000); return; }
  armed.value = false;
  busy.value = true;
  try {
    const r = await apiPost("blind_count.submit", {
      warehouse: sheet.value.warehouse,
      counts: rows.value.map((x) => ({ item_code: x.itemCode, qty: x.counted, seal: x.seal || "" })),
    });
    if (!r.ok && r.reason === "missing") {
      for (const x of r.rows) rows.value.unshift({ ...x, counted: "" });
      warn(t("bc.newLines"), "");
      goTo(r.rows[0].itemCode);
      return;
    }
    if (!r.ok && r.reason === "moved") {
      for (const x of r.rows) {
        const row = rows.value.find((y) => y.itemCode === x.itemCode);
        if (row) { row.counted = ""; row.seal = x.seal; }
      }
      warn(t("bc.stirred"), "");
      goTo(r.rows[0].itemCode);
      return;
    }
    clearDraft();
    if (r.ok) success(t("bc.sent"), ltr(short(r.warehouse)));
    else warn(t("bc.r_" + r.reason), "");
    leave();
  } catch (e) {
    warn(t("cc.submitFail"), String(e.message || e));
  } finally { busy.value = false; }
}

onMounted(() => {
  const g = groups.value.find((x) => x.n);
  if (g) stage.value = g.key;
  if (props.bin) open(props.bin);
});
</script>
