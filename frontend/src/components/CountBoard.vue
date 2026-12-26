<template>
  <!-- The whole campaign at a glance: one tile per shelf, in walking order.
       The five states are the legend and the filter at the same time. -->
  <section class="bg-white rounded-2xl ring-1 ring-stone-200/70 overflow-hidden">
    <div class="px-4 py-3 border-b border-stone-100 space-y-2.5">
      <div class="flex items-baseline gap-2">
        <h2 class="text-[13px] font-bold text-stone-900">{{ t('df.board') }}</h2>
        <span class="text-[12px] text-stone-500 tabular-nums">{{ t('df.boardDone').replace('{a}', String(posted)).replace('{b}', String(board.length)) }}</span>
      </div>
      <div class="h-2.5 rounded-full bg-stone-100 overflow-hidden flex" aria-hidden="true">
        <div v-for="k in ['same', 'diff', 'need', 'one']" :key="k" :class="BAR[k]" :style="{ width: (board.length ? n[k] / board.length * 100 : 0) + '%' }" />
      </div>
      <div class="flex items-center gap-1.5 flex-wrap">
        <button v-for="k in STATES" :key="k" :aria-pressed="only === k" :disabled="!n[k] && only !== k"
                class="h-9 px-2.5 rounded-lg text-[12.5px] font-semibold ring-1 inline-flex items-center gap-1.5 disabled:opacity-45"
                :class="only === k ? 'bg-stone-900 text-white ring-stone-900' : 'bg-white text-stone-700 ring-stone-200'"
                @click="only = only === k ? '' : k">
          <span class="w-3 h-3 rounded-[4px] ring-1" :class="TILE[k]" />{{ t('df.b_' + k) }} <span class="tabular-nums opacity-70">{{ n[k] }}</span>
        </button>
      </div>
    </div>
    <div class="divide-y divide-stone-50">
      <div v-for="z in zones" :key="z.zone" class="px-4 py-2.5 flex gap-3">
        <div class="w-[58px] flex-shrink-0 pt-1">
          <div class="text-[12.5px] font-bold text-stone-900 break-words" dir="auto">{{ z.zone }}</div>
          <div class="text-[11px] text-stone-500 tabular-nums" dir="ltr">{{ z.done }}/{{ z.total }}</div>
        </div>
        <div class="flex flex-wrap gap-1.5 flex-1 min-w-0">
          <button v-for="s in z.shelves" :key="s.warehouse" :title="hint(s)" :aria-label="s.shelf + ': ' + hint(s)"
                  class="h-9 min-w-[46px] px-2 rounded-lg font-mono text-[12px] font-bold ring-1 inline-flex items-center justify-center gap-1"
                  :class="[TILE[s.state], picked === s.warehouse ? 'outline outline-2 outline-offset-2 outline-stone-900' : '']"
                  @click="$emit('pick', s)">
            <span dir="ltr">{{ s.shelf }}</span>
            <span v-if="s.state === 'diff' && !s.done" class="min-w-[18px] h-[18px] px-1 rounded-full bg-stone-900 text-white text-[10.5px] leading-[18px] tabular-nums">{{ s.diff }}</span>
            <Icon v-else-if="s.state === 'diff'" name="check" :size="12" />
          </button>
        </div>
      </div>
    </div>
  </section>
</template>

<script setup>
import { computed, ref } from "vue";
import Icon from "@/components/ui/Icon.vue";
import { useI18n } from "@/composables/useI18n";

const props = defineProps({ board: { type: Array, default: () => [] }, picked: { type: String, default: "" } });
defineEmits(["pick"]);
const { t } = useI18n();

const STATES = ["need", "diff", "one", "todo", "same"];
const TILE = {
  todo: "bg-white text-stone-500 ring-stone-200",
  one: "bg-sky-200 text-sky-950 ring-sky-300",
  same: "bg-emerald-200 text-emerald-950 ring-emerald-300",
  diff: "bg-amber-300 text-stone-900 ring-amber-400",
  need: "bg-rose-600 text-white ring-rose-700",
};
const BAR = { same: "bg-emerald-400", diff: "bg-amber-400", need: "bg-rose-600", one: "bg-sky-300" };
const only = ref("");

const n = computed(() => {
  const o = { todo: 0, one: 0, same: 0, diff: 0, need: 0 };
  for (const s of props.board) o[s.state]++;
  return o;
});
const posted = computed(() => props.board.filter((s) => s.done).length);
const zones = computed(() => {
  const by = new Map();
  for (const s of props.board) {
    if (!by.has(s.zone)) by.set(s.zone, { zone: s.zone, total: 0, done: 0, shelves: [] });
    const z = by.get(s.zone);
    z.total++;
    if (s.done) z.done++;
    if (!only.value || s.state === only.value) z.shelves.push(s);
  }
  const near = (a, b) => a.localeCompare(b, "en", { numeric: true });
  for (const z of by.values()) z.shelves.sort((a, b) => (a.walk || 1e9) - (b.walk || 1e9) || near(a.shelf, b.shelf));
  return [...by.values()].filter((z) => z.shelves.length).sort((a, b) => near(a.zone, b.zone));
});
function hint(s) {
  const what = s.state === "diff" ? t(s.done ? "df.b_settled" : "df.b_third") : t("df.b_" + s.state);
  return s.by?.length ? what + " · " + s.by.join(" · ") : what;
}
</script>
