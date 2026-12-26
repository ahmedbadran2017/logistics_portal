<template>
  <!-- Walking a zone to find out which shelves are real. One thumb, one
       question per shelf, and nothing on the screen the walker does not need
       while standing in front of it. -->
  <div class="min-h-screen bg-stone-50 flex flex-col">
    <div class="sticky top-0 z-20 bg-white border-b border-stone-200 px-4 py-3">
      <div class="flex items-center gap-2">
        <button v-if="walk || rv" class="w-9 h-9 rounded-xl bg-stone-100 text-stone-500 flex items-center justify-center"
                :aria-label="t('common.back')" @click="leave">
          <Icon name="chevron-left" :size="17" class="rtl:-scale-x-100" />
        </button>
        <h1 class="text-[15px] font-bold text-stone-900 flex items-center gap-1.5">
          <Icon name="map-pin" :size="17" />{{ walk || rv ? (walk || rv).zone.replace(' - JM', '') : t("zs.title") }}
        </h1>
        <span v-if="walk" class="text-[11px] font-bold rounded-full px-2 py-0.5 bg-stone-900 text-white">
          {{ t('zs.pass') }} {{ walk.pass }}
        </span>
        <span v-if="walk" class="ms-auto text-[13px] font-bold tabular-nums text-stone-700">{{ doneN }}/{{ walk.bins.length }}</span>
      </div>
      <p v-if="walk && walk.pass === 2" class="text-[11.5px] text-amber-700 mt-2 leading-snug">{{ t("zs.blindHint") }}</p>
    </div>

    <!-- zone picker -->
    <div v-if="!walk && !rv" class="flex-1 px-3 py-3 space-y-2">
      <p class="px-1 text-[12px] text-stone-500 leading-snug">{{ t("zs.intro") }}</p>
      <div v-if="loading" class="space-y-2">
        <div v-for="n in 6" :key="n" class="h-[62px] rounded-2xl bg-white ring-1 ring-stone-200/60 animate-pulse" />
      </div>
      <div v-for="z in zones" :key="z.zone" class="flex items-stretch gap-1.5">
      <button
              class="flex-1 min-w-0 min-h-[62px] px-4 py-3 rounded-2xl bg-white ring-1 flex items-center gap-3 text-start active:bg-stone-50"
              :class="z.stage === 'confirmed' ? 'ring-emerald-200' : z.stage === 'disputed' ? 'ring-rose-200' : 'ring-stone-200/70'"
              @click="start(z)">
        <span class="w-10 h-10 rounded-xl flex items-center justify-center flex-shrink-0 text-[13px] font-bold tabular-nums"
              :class="z.stage === 'confirmed' ? 'bg-emerald-50 text-emerald-700'
                : z.stage === 'disputed' ? 'bg-rose-50 text-rose-700'
                : z.stage === 'pass2' ? 'bg-amber-50 text-amber-700' : 'bg-stone-100 text-stone-500'">
          {{ z.bins }}
        </span>
        <span class="min-w-0 flex-1">
          <span class="block text-[13.5px] font-semibold text-stone-900 truncate">{{ z.zone.replace(' - JM', '') }}</span>
          <span class="block text-[11.5px] text-stone-400 mt-0.5">
            {{ z.withStock }} {{ t('zs.withStock') }}
            <template v-if="z.passes.length"> · {{ z.passes.map((p) => t('zs.pass') + p.pass + ' ' + p.by).join(' · ') }}</template>
          </span>
        </span>
        <span class="text-[11px] font-bold rounded-full px-2 py-0.5 flex-shrink-0"
              :class="z.stage === 'confirmed' ? 'text-emerald-700 bg-emerald-50'
                : z.stage === 'disputed' ? 'text-rose-700 bg-rose-50'
                : z.stage === 'pass2' ? 'text-amber-700 bg-amber-50'
                : z.stage === 'mine' ? 'text-stone-500 bg-stone-100' : 'text-stone-600 bg-stone-100'">
          {{ z.stamped ? t('zs.applied') : t('zs.st_' + z.stage) }}
        </span>
      </button>
      <!-- manager: start this zone over (only before it is applied) -->
      <button v-if="canReview && z.passes.length && !z.stamped"
              class="w-11 rounded-2xl bg-white ring-1 ring-stone-200/70 text-stone-400 flex items-center justify-center active:bg-rose-50 hover:text-rose-600 flex-shrink-0"
              :title="t('zs.reset')" :aria-label="t('zs.reset')" @click="resetZone(z)">
        <Icon name="rotate-ccw" :size="16" />
      </button>
      </div>
    </div>

    <!-- manager: what the two walks said, settled and applied here -->
    <div v-else-if="rv" class="flex-1 px-3 py-3 space-y-3 pb-32">
      <p class="px-1 text-[12px] text-stone-500">
        {{ t('zs.rvBy').replace('{a}', ltr(rv.by[0])).replace('{b}', ltr(rv.by[1])) }} ·
        <b class="text-emerald-700 tabular-nums">{{ rv.seen }}</b> {{ t('zs.here') }} ·
        <b class="text-stone-700 tabular-nums">{{ rv.missing }}</b> {{ t('zs.notHere') }}
      </p>
      <section v-if="rv.differ.length" class="bg-white rounded-2xl ring-1 ring-rose-200 p-3 space-y-3">
        <h2 class="text-[12.5px] font-bold text-rose-700">{{ t('zs.rvDiffer') }} ({{ rv.differ.length }})</h2>
        <div v-for="r in rv.differ" :key="r.warehouse" class="flex items-center gap-3">
          <div class="min-w-0 flex-1">
            <div class="text-[15px] font-bold text-stone-900 font-mono">{{ ltr(r.short) }}</div>
            <div class="text-[11px] text-stone-500 mt-0.5">
              {{ said(r) }}<template v-if="r.book"> · {{ t('zs.rvPieces').replace('{n}', String(r.book)) }}</template>
            </div>
          </div>
          <button class="h-11 px-3 rounded-xl text-[12.5px] font-semibold bg-emerald-50 text-emerald-700 ring-1 ring-emerald-200 disabled:opacity-40"
                  :disabled="busy" @click="settle(r, 'seen')">{{ t('zs.here') }}</button>
          <button class="h-11 px-3 rounded-xl text-[12.5px] font-semibold bg-white text-stone-600 ring-1 ring-stone-200 disabled:opacity-40"
                  :disabled="busy" @click="settle(r, 'missing')">{{ t('zs.notHere') }}</button>
        </div>
      </section>
      <section v-if="rv.emptyFirst.length" class="bg-white rounded-2xl ring-1 ring-amber-200 p-3 space-y-2">
        <h2 class="text-[12.5px] font-bold text-amber-800 leading-snug">{{ t('zs.rvStock') }} ({{ rv.emptyFirst.length }})</h2>
        <div v-for="r in rv.emptyFirst" :key="r.warehouse" class="flex items-center gap-3 text-[13px]">
          <span class="font-mono font-bold text-stone-900">{{ ltr(r.short) }}</span>
          <span class="text-stone-500 tabular-nums">{{ t('zs.rvPieces').replace('{n}', String(r.book)) }}</span>
        </div>
        <RouterLink :to="{ name: 'MoveStock' }" class="inline-flex h-11 items-center px-4 rounded-xl text-[12.5px] font-semibold bg-stone-100 text-stone-800">{{ t('zs.rvMove') }}</RouterLink>
      </section>
      <section v-if="rv.found.length" class="bg-white rounded-2xl ring-1 ring-stone-200/70 p-3">
        <h2 class="text-[12.5px] font-bold text-stone-800">{{ t('zs.rvFound') }} ({{ rv.found.length }})</h2>
        <p class="mt-1.5 text-[12.5px] font-mono text-stone-600 leading-relaxed">{{ rv.found.map(ltr).join(' · ') }}</p>
      </section>
      <section v-if="rv.closable.length" class="bg-white rounded-2xl ring-1 ring-stone-200/70 p-3">
        <h2 class="text-[12.5px] font-bold text-stone-800">{{ t('zs.rvClose') }} ({{ rv.closable.length }})</h2>
        <p class="mt-1.5 text-[12.5px] font-mono text-stone-600 leading-relaxed">{{ rv.closable.map((r) => ltr(r.short)).join(' · ') }}</p>
      </section>
    </div>

    <!-- the walk -->
    <div v-else class="flex-1 px-3 py-3 space-y-2" :class="showMust && mustLeft.length ? 'pb-72' : 'pb-32'">
      <div v-for="b in walk.bins" :key="b.warehouse" :data-bin="b.warehouse"
           class="bg-white rounded-2xl ring-1 p-3 flex items-center gap-3 transition-all"
           :class="b.mine === 'seen' ? 'ring-emerald-300 bg-emerald-50/50'
             : b.mine === 'missing' ? 'ring-stone-300 bg-stone-100/70 opacity-70'
             : showMust && b.inUse ? 'ring-rose-300' : 'ring-stone-200/70'">
        <span v-if="b.mine === 'seen'" class="w-9 h-9 rounded-xl bg-emerald-600 text-white flex items-center justify-center text-[13px] font-bold tabular-nums flex-shrink-0">{{ b.pos }}</span>
        <span v-else class="w-9 h-9 rounded-xl bg-stone-100 text-stone-400 flex items-center justify-center flex-shrink-0"><Icon name="package" :size="16" /></span>
        <div class="min-w-0 flex-1">
          <div class="text-[15px] font-bold text-stone-900 font-mono">{{ ltr(b.short) }}</div>
          <div class="text-[11px] text-stone-400 mt-0.5">
            <span v-if="b.book">{{ t('zs.book') }} {{ b.book }}</span>
            <span v-else>{{ t('zs.emptyBook') }}</span>
          </div>
          <div v-if="b.twin" class="text-[11px] text-amber-700 mt-0.5 leading-snug">
            {{ t('zs.twin').replace('{name}', ltr(b.twin)).replace('{zone}', ltr(b.twinZone)) }}
          </div>
        </div>
        <div class="flex items-center gap-2 flex-shrink-0">
          <button class="w-12 h-12 rounded-xl flex items-center justify-center transition-colors"
                  :class="b.mine === 'seen' ? 'bg-emerald-600 text-white' : 'bg-emerald-50 text-emerald-600 ring-1 ring-emerald-200'"
                  :aria-label="t('zs.here')" @click="setMark(b, 'seen')">
            <Icon name="check" :size="20" />
          </button>
          <button class="w-12 h-12 rounded-xl flex items-center justify-center transition-colors"
                  :class="b.mine === 'missing' ? 'bg-stone-700 text-white' : 'bg-white text-stone-400 ring-1 ring-stone-200'"
                  :aria-label="t('zs.notHere')" @click="setMark(b, 'missing')">
            <Icon name="x" :size="20" />
          </button>
        </div>
      </div>

      <!-- a shelf with no record: written down, created by a manager later -->
      <div class="bg-white rounded-2xl ring-1 ring-dashed ring-stone-300 p-3">
        <div class="text-[12px] font-semibold text-stone-600 mb-2">{{ t("zs.foundTitle") }}</div>
        <div v-for="f in walk.found" :key="f.warehouse" class="text-[12.5px] font-mono text-amber-700 mb-1">+ {{ f.short }}</div>
        <div class="flex items-center gap-2">
          <input v-model="newLabel" :placeholder="t('zs.foundPh')" maxlength="60"
                 class="flex-1 h-11 px-3 rounded-xl bg-stone-50 ring-1 ring-stone-200 text-[14px] font-mono uppercase focus:outline-none" />
          <button class="h-11 px-4 rounded-xl text-[13px] font-semibold text-white bg-stone-900 disabled:opacity-40"
                  :disabled="!newLabel.trim()" @click="addFound">{{ t("zs.foundAdd") }}</button>
        </div>
      </div>
    </div>

    <!-- finish dock -->
    <div v-if="walk" class="fixed inset-x-0 bottom-0 z-20 bg-white border-t border-stone-200">
      <!-- shelves in use that nobody marked: each one needs its own answer -->
      <div v-if="showMust && mustLeft.length" class="px-4 pt-3" role="alert">
        <p class="text-[12.5px] font-bold text-rose-700 leading-snug">{{ t('zs.mustMark').replace('{n}', String(mustLeft.length)) }}</p>
        <div class="mt-2 flex flex-wrap gap-1.5 max-h-[104px] overflow-y-auto">
          <button v-for="b in mustLeft" :key="b.warehouse"
                  class="h-11 px-3 rounded-xl text-[13px] font-mono font-bold bg-rose-50 text-rose-700 ring-1 ring-rose-200"
                  @click="goTo(b)">{{ ltr(b.short) }}</button>
        </div>
      </div>
    <div class="px-4 py-3 flex items-center gap-3">
      <span class="text-[12px] text-stone-500">
        <b class="text-emerald-700 tabular-nums">{{ seenN }}</b> {{ t('zs.here') }} ·
        <b class="text-stone-700 tabular-nums">{{ missingN }}</b> {{ t('zs.notHere') }}
      </span>
      <button class="ms-auto h-11 px-5 rounded-xl text-[13.5px] font-bold text-white disabled:opacity-40"
              :class="armed ? 'bg-rose-600' : 'bg-stone-900'"
              :disabled="doneN === 0 || busy" @click="onFinish">
        {{ busy ? '…' : armed ? t('zs.finishSure') : t('zs.finish') }}
      </button>
    </div>
    </div>

    <!-- apply dock -->
    <div v-if="rv && rv.canApply && !rvApplied" class="fixed inset-x-0 bottom-0 z-20 bg-white border-t border-stone-200 px-4 py-3">
      <button class="w-full h-12 rounded-xl text-[13.5px] font-bold text-white disabled:opacity-40"
              :class="armed ? 'bg-rose-600' : 'bg-stone-900'"
              :disabled="busy || rv.differ.length > 0" @click="onApply">
        {{ busy ? '…' : rv.differ.length ? t('zs.rvResolve').replace('{n}', String(rv.differ.length))
          : armed ? t('zs.rvApplySure').replace('{n}', String(rv.closable.length)) : t('zs.rvApply') }}
      </button>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted } from "vue";
import Icon from "@/components/ui/Icon.vue";
import { api, apiPost } from "@/lib/resource";
import { useI18n } from "@/composables/useI18n";
import { useToast } from "@/composables/useToast";

const { t } = useI18n();
const { success, warn } = useToast();

const zones = ref([]);
const canReview = ref(false);
const loading = ref(true);
const walk = ref(null);
const rv = ref(null);          // a zone both people have walked, open for the manager
const rvApplied = ref(false);
const newLabel = ref("");
// Shelf codes keep their own direction. In Arabic the dot of "B1C." jumped to
// the other side, and that dot is all that tells it from "B1C".
const ltr = (x) => `\u2066${x}\u2069`;
const busy = ref(false);
const armed = ref(false);
let disarm = null;

const seenN = computed(() => (walk.value?.bins || []).filter((b) => b.mine === "seen").length);
const missingN = computed(() => (walk.value?.bins || []).filter((b) => b.mine === "missing").length);
const doneN = computed(() => seenN.value + missingN.value);
// Holding stock or used this month, and still without an answer.
const mustLeft = computed(() => (walk.value?.bins || []).filter((b) => b.inUse && !b.mine && !b.disabled));
const showMust = ref(false);

function goTo(b) {
  const el = [...document.querySelectorAll("[data-bin]")].find((x) => x.dataset.bin === b.warehouse);
  el?.scrollIntoView({ block: "center", behavior: "smooth" });
}

async function load() {
  loading.value = true;
  try {
    const r = await api("zone_survey.zones");
    zones.value = r.zones || [];
    canReview.value = !!r.canReview;
  } catch (e) { warn(t("mv.loadFail"), String(e.message || e)); } finally { loading.value = false; }
}

async function start(z) {
  if (canReview.value && (z.stage === "confirmed" || z.stage === "disputed")) return openReview(z);
  try {
    const r = await apiPost("zone_survey.open_zone", { zone: z.zone });
    if (!r.ok) {
      warn(r.reason === "same_person" ? t("zs.needOther").replace("{who}", r.first || "")
        : t("zs.alreadyDone"), z.zone.replace(" - JM", ""));
      return;
    }
    walk.value = r;
    showMust.value = false;
    window.scrollTo(0, 0);
  } catch (e) { warn(t("mv.loadFail"), String(e.message || e)); }
}

async function resetZone(z) {
  const name = z.zone.replace(" - JM", "");
  if (!window.confirm(t("zs.resetConfirm").replace("{zone}", name).replace("{n}", String(z.passes.length)))) return;
  try {
    const r = await apiPost("zone_survey.reset_zone", { zone: z.zone });
    success(t("zs.resetDone").replace("{n}", String(r.removed)), name);
    load();
  } catch (e) { warn(t("mv.loadFail"), String(e.message || e)); }
}

async function openReview(z) {
  try {
    const r = await api("zone_survey.review", { zone: z.zone });
    if (!r.ready) return;
    rv.value = r;
    rvApplied.value = !!z.stamped;
    window.scrollTo(0, 0);
  } catch (e) { warn(t("mv.loadFail"), String(e.message || e)); }
}

function said(r) {
  const w = (v) => (v === "missing" ? t("zs.notHere") : v ? t("zs.here") : t("zs.rvNone"));
  return t("zs.rvSaid").replace("{a}", ltr(rv.value.by[0])).replace("{va}", w(r.a))
    .replace("{b}", ltr(rv.value.by[1])).replace("{vb}", w(r.b));
}

async function settle(r, verdict) {
  busy.value = true;
  try {
    rv.value = await apiPost("zone_survey.settle", { zone: rv.value.zone, warehouse: r.warehouse, verdict });
  } catch (e) { warn(t("cf.actFail"), String(e.message || e)); } finally { busy.value = false; }
}

function arm() {
  armed.value = true;
  clearTimeout(disarm);
  disarm = setTimeout(() => (armed.value = false), 4000);
}

async function onApply() {
  if (!armed.value) return arm();
  armed.value = false;
  busy.value = true;
  try {
    const r = await apiPost("zone_survey.apply_zone", { zone: rv.value.zone });
    success(t("zs.rvDone"), t("zs.rvDoneSub").replace("{s}", String(r.stamped)).replace("{c}", String(r.closed)));
    leave();
  } catch (e) { warn(t("cf.actFail"), String(e.message || e)); } finally { busy.value = false; }
}

// Optimistic: the tap must feel instant with a glove on, and a lost write is
// recoverable — the walk reopens exactly where it was left.
async function setMark(b, verdict) {
  const prev = b.mine;
  b.mine = verdict;
  try {
    const r = await apiPost("zone_survey.mark", {
      zone: walk.value.zone, warehouse: b.warehouse, verdict,
    });
    b.pos = r.pos;
  } catch (e) {
    b.mine = prev;
    warn(t("cf.actFail"), String(e.message || e));
  }
}

async function addFound() {
  const label = newLabel.value.trim().toUpperCase();
  if (!label) return;
  try {
    await apiPost("zone_survey.add_found", { zone: walk.value.zone, label });
    walk.value.found = [...(walk.value.found || []), { warehouse: label, short: label }];
    newLabel.value = "";
    success(t("zs.foundOk"), label);
  } catch (e) { warn(t("cf.actFail"), String(e.message || e)); }
}

async function onFinish() {
  // A pass answers for every shelf. One in use is never "the rest": it is
  // listed and marked by hand. The empty, idle ones are asked about once.
  if (mustLeft.value.length) { armed.value = false; showMust.value = true; return; }
  const left = walk.value.bins.filter((b) => !b.mine && !b.disabled).length;
  if (left) {
    if (!window.confirm(t("zs.finishLeft").replace("{n}", String(left)))) return;
  } else if (!armed.value) return arm();
  armed.value = false;
  busy.value = true;
  try {
    const r = await apiPost("zone_survey.finish", { zone: walk.value.zone, rest_missing: left ? 1 : 0 });
    if (r.ready) {
      const d = (r.differ || []).length;
      if (d) warn(t("zs.differ").replace("{n}", d), walk.value.zone.replace(" - JM", ""));
      else success(t("zs.agreed"), `${r.seen} ${t("zs.here")} · ${r.missing} ${t("zs.notHere")}`);
    } else {
      success(t("zs.passDone"), t("zs.awaitSecond"));
    }
    walk.value = null;
    load();
  } catch (e) {
    warn(t("cf.actFail"), String(e.message || e));
  } finally { busy.value = false; }
}

function leave() { walk.value = null; rv.value = null; armed.value = false; load(); }

onMounted(load);
</script>
