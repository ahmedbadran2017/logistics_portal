<template>
  <div>
    <div
      class="relative rounded-card border-2 transition-colors duration-150 bg-card"
      :class="stateBorder"
      :style="flashStyle"
    >
      <ScanCamera v-if="camera" :tone="state === 'success' ? 'success' : state === 'idle' ? 'idle' : 'error'" :typing="softKeyboard"
                  @code="fire" @close="setCamera(false)" @type="toggleKeyboard" @live="unlockSound" />
      <!-- With the camera on, the field stays in the page, unseen and focused:
           a PDA trigger or a Bluetooth scanner still lands in it. -->
      <div class="relative" :class="{ 'scan-ghost': camera && !softKeyboard }">
        <Icon name="scan-barcode" :size="26" class="absolute top-1/2 -translate-y-1/2 text-content-3" style="inset-inline-start:.8rem" />
        <input
          ref="field"
          v-model="value"
          :placeholder="softKeyboard ? t('scn.typePh') : placeholder"
          :inputmode="softKeyboard ? 'text' : 'none'"
          class="w-full bg-transparent py-5 ps-[3.1rem] text-lg font-semibold text-content
                 placeholder:text-content-4 placeholder:text-[15px] text-ellipsis focus:outline-none"
          :style="{ paddingInlineEnd: endPad }"
          autocomplete="off"
          autocapitalize="off"
          autocorrect="off"
          spellcheck="false"
          enterkeyhint="done"
          @keydown="onKeydown"
          @input="onInput"
          @compositionend="onInput"
        />
        <div class="absolute top-1/2 -translate-y-1/2 flex items-center" style="inset-inline-end:.4rem">
          <button v-if="softKeyboard" type="button" tabindex="-1"
                  class="h-11 px-4 rounded-lg text-[14px] font-bold text-white bg-[var(--accent-600)]"
                  @click.prevent="submit">{{ t('scn.ok') }}</button>
          <button v-if="!camera" type="button" tabindex="-1"
                  class="w-10 h-11 rounded-lg flex items-center justify-center text-content-3 hover:text-content"
                  :aria-label="t('scn.type')" :title="t('scn.type')" :aria-pressed="softKeyboard"
                  @click.prevent="toggleKeyboard"><Icon name="keyboard" :size="19" /></button>
          <button v-if="canCamera && !camera" type="button" tabindex="-1"
                  class="w-11 h-11 rounded-lg flex items-center justify-center text-[var(--accent-700)] bg-[var(--accent-50)]"
                  :aria-label="t('scn.camera')" :title="t('scn.camera')"
                  @click.prevent="setCamera(true)"><Icon name="camera" :size="21" /></button>
        </div>
      </div>
    </div>
    <div class="mt-2 min-h-[20px] text-sm font-medium flex items-center gap-1.5" :style="{ color: feedbackHex }">
      <Icon v-if="feedback" :name="feedbackIcon" :size="16" />
      <span>{{ feedback }}</span>
    </div>

    <!-- ?scandebug=1 — what the device is actually sending. There is no
         console to open on a PDA. -->
    <div v-if="debug" class="mt-2 rounded-lg bg-stone-900 text-stone-100 p-2.5 font-mono text-[10.5px] leading-relaxed">
      <div class="flex items-center justify-between mb-1.5 text-stone-400">
        <span>scan debug · {{ log.length }} events</span>
        <button type="button" class="underline" tabindex="-1" @click.prevent="log = []">clear</button>
      </div>
      <!-- What the DEVICE says it is. The TC26's CSS width can't be derived
           from the spec sheet — 720px at 293ppi lands between two Android
           density buckets — so let it answer for itself. -->
      <div class="text-stone-500 mb-1.5 pb-1.5 border-b border-white/10 break-all">{{ device }}</div>
      <div v-if="!log.length" class="text-stone-500">Scan once — every raw event lands here.</div>
      <div v-for="(l, i) in log" :key="i" class="whitespace-pre-wrap break-all">{{ l }}</div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, onMounted, onBeforeUnmount } from "vue";
import Icon from "./Icon.vue";
import ScanCamera from "./ScanCamera.vue";
import { useI18n } from "@/composables/useI18n";
import { hasCamera } from "@/lib/camera";

const props = defineProps({
  placeholder: { type: String, default: "Scan SKU / parcel" },
  autofocus: { type: Boolean, default: true },
});
const emit = defineEmits(["scan"]);
const { t } = useI18n();

const field = ref(null);
const value = ref("");
const state = ref("idle"); // idle | success | error | duplicate
const feedback = ref("");
// PDA default: hardware wedge types the code, so suppress the soft keyboard
// (inputmode="none"); the keyboard button re-enables it for manual entry.
const softKeyboard = ref(false);

// ── The camera, for whoever works from a phone (2026-12-26) ──────────────
// Offered on any touch device; the phone that opened it once finds it open on
// every scan screen after that, until it is closed.
const CAM_KEY = "lp.scan.camera";
const canCamera = ref(false);
const camera = ref(false);
try {
  canCamera.value = hasCamera() && window.matchMedia("(any-pointer: coarse)").matches;
  camera.value = canCamera.value && localStorage.getItem(CAM_KEY) === "1";
} catch (_) { /* no storage: the button still works */ }
const endPad = computed(() =>
  `${(softKeyboard.value ? 4.5 : 0) + (camera.value ? 0 : 2.5) + (canCamera.value && !camera.value ? 2.75 : 0) + 0.6}rem`);

function setCamera(on) {
  camera.value = on;
  softKeyboard.value = false;
  try { localStorage.setItem(CAM_KEY, on ? "1" : "0"); } catch (_) { /* this screen only */ }
  unlockSound();
  refocus();
}
function toggleKeyboard() {
  softKeyboard.value = !softKeyboard.value;
  clearTimeout(settleTimer);
  const el = field.value;
  if (!el) return;
  // Phones pick the keyboard when a field takes focus, and an iPhone opens it
  // only inside the tap itself: set it now, and focus afresh, not next frame.
  el.setAttribute("inputmode", softKeyboard.value ? "text" : "none");
  el.blur();
  el.focus({ preventScroll: true });
}

// Scanner diagnostics: open any scanning screen with ?scandebug=1 and every
// raw event the device produces is listed under the field. On a PDA there is
// no console to open, and what the wedge actually sends is the whole question.
const debug = ref(false);
const log = ref([]);
const device = ref("");
function logEvent(type, detail) {
  if (!debug.value) return;
  const t = new Date().toISOString().slice(14, 23);
  log.value.unshift(`${t}  ${type.padEnd(15)} ${detail}`);
  if (log.value.length > 14) log.value.pop();
}

// Warehouse-standard focus recovery: an incidental tap anywhere kills focus
// silently and the next wedge scan types into the void. Any printable key
// pressed while no editable element has focus is routed back to this input.
// NB: this can only ever help the key-event path. A PDA that commits text
// through the InputConnection needs the field focused to receive anything at
// all, which is what refocus() is for.
function captureKeys(e) {
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  if (e.isComposing || e.keyCode === 229) return;
  const el = document.activeElement;
  if (el === field.value) return;
  const editable = el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA"
    || el.tagName === "SELECT" || el.isContentEditable);
  if (editable) return;
  if (e.key === "Enter" || e.keyCode === 13) {
    // A scan finished while we were unfocused — submit whatever buffered.
    if (value.value.trim()) { e.preventDefault(); submit(); }
    return;
  }
  if (e.key && e.key.length === 1) {
    sawRealKeys = true;
    value.value += e.key;
    e.preventDefault();
    refocus();
  }
}

const stateBorder = computed(() => ({
  "border-border": state.value === "idle",
  "border-success animate-success-pulse": state.value === "success",
  "border-danger animate-error-shake": state.value === "error" || state.value === "duplicate",
}));
const flashStyle = computed(() => {
  if (state.value === "success") return { boxShadow: "0 0 20px rgb(16 185 129 / .25)" };
  if (state.value === "error" || state.value === "duplicate") return { boxShadow: "0 0 20px rgb(239 68 68 / .25)" };
  return {};
});
const feedbackHex = computed(() =>
  state.value === "success" ? "#10b981" : state.value === "idle" ? "#64748b" : "#ef4444"
);
// The line outlives the flash: a good scan must not end up under an ✕.
const lastGood = ref(true);
const feedbackIcon = computed(() => (lastGood.value ? "check" : "x"));

// ── Wedge input, without assuming key events ─────────────────────────────
// The Zebra PDAs deliver a scan through DataWedge's Keystroke output, and its
// default is NOT what this component used to assume:
//
//   "Send Characters as Events"  — OFF by default. The barcode's printable
//     characters (ASCII 32-126) are committed as a STRING through Android's
//     InputConnection, not injected as key events. The field fills; no keydown
//     ever fires.
//   "Action key character"       — None / Tab / Line feed / Carriage return.
//     On None, no terminator is sent at all, so nothing ever says "scan over".
//
// On top of that, anything routed through an Android IME reports keydown as
// key="Unidentified", keyCode=229 — so `@keydown.enter` cannot match, and
// Vue's v-model suppresses model updates while a composition is open, leaving
// the ref empty while the field visibly holds the scan.
//
// Reproduced in the browser against this component: real key events submit;
// keyCode-229 keys and composition-committed text both leave the SKU sitting
// in the field doing nothing — exactly what the floor reported. So: read the
// DOM at submit time (not the composition-guarded ref), accept a terminator in
// any form it may arrive, and fall back to a settle timer when none arrives.
const SETTLE_MS = 140;
let settleTimer = null;
// Did THIS entry come from trusted, printable key events (a person typing, or
// a USB wedge on the laptop)? If so it keeps the old contract: Enter submits,
// nothing auto-fires. The settle fallback is only for input that arrived with
// no usable key events — i.e. the PDA path.
let sawRealKeys = false;
// A phone's keyboard also arrives with no usable key events, so the settle
// timer sent the first letters as a code. With the keyboard open only a burst
// no thumb can type (a trigger pulled on a PDA, a paste) submits itself; the
// rest waits for the button or Enter.
let firstAt = 0, lastAt = 0;
const isBurst = (code) => code.length >= 4 && lastAt - firstAt <= code.length * 20;

function armSettle() {
  clearTimeout(settleTimer);
  settleTimer = setTimeout(() => {
    if (sawRealKeys) return;
    if (softKeyboard.value && !isBurst(field.value ? field.value.value : value.value)) return;
    submit();
  }, SETTLE_MS);
}

function onKeydown(e) {
  logEvent("keydown", `key=${e.key} code=${e.keyCode} composing=${e.isComposing}`);
  // IME noise: no information about which key this was.
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key && e.key.length === 1) sawRealKeys = true;
  if (e.key === "Enter" || e.keyCode === 13 || e.key === "Tab" || e.keyCode === 9) {
    e.preventDefault();
    submit();
  }
}

function onInput(e) {
  logEvent(e.type, `type=${e.inputType || "-"} data=${JSON.stringify(e.data ?? null)}`);
  const el = e.target;
  // An empty field is a new entry: forget how the last one was typed. Without
  // this, someone typing by hand once and NOT pressing Enter leaves sawRealKeys
  // true forever, and every PDA scan after that silently stops auto-firing.
  if (el && !el.value) {
    sawRealKeys = false;
    firstAt = 0;
    clearTimeout(settleTimer);
    return;
  }
  lastAt = performance.now();
  if (!firstAt) firstAt = lastAt;
  // A wedge may send the terminator as a CR/LF character instead of a key.
  if (el && /[\r\n]/.test(el.value)) { submit(); return; }
  if (e.inputType === "insertLineBreak") { submit(); return; }
  armSettle();
}

function submit() {
  clearTimeout(settleTimer);
  // The DOM, never the ref: Vue's v-model skips model updates while an IME
  // composition is open, so `value` can be empty while the field shows the
  // scan. That read is why the SKU appeared and the pick never happened.
  const el = field.value;
  const raw = el ? el.value : value.value;
  const code = String(raw || "").replace(/[\r\n\t]+/g, "").trim();
  sawRealKeys = false;
  firstAt = 0;
  if (!code) return;
  fire(code);
  value.value = "";
  if (el) el.value = "";
  refocus();
}

function fire(code) {
  emit("scan", code);
}

/** Parent calls these via template ref to drive multi-sensory feedback. */
function showSuccess(msg) {
  state.value = "success";
  lastGood.value = true;
  feedback.value = msg;
  beep(880);
  vibrate(30);
  setTimeout(() => (state.value = "idle"), 700);
}
function showError(msg) {
  state.value = "error";
  lastGood.value = false;
  feedback.value = msg;
  beep(220);
  vibrate([40, 40, 40]);
  setTimeout(() => (state.value = "idle"), 900);
}
// An iPhone puts its form bar over the page for any focused field, even one
// that asks for no keyboard. It has no wedge that needs the focus either: a
// Bluetooth scanner there sends key events, which captureKeys picks up.
const IOS = /iP(hone|ad|od)/.test(navigator.userAgent)
  || (/Mac/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
function refocus() {
  if (camera.value && IOS && !softKeyboard.value) return;
  requestAnimationFrame(() => field.value && field.value.focus(camera.value ? { preventScroll: true } : undefined));
}
// One audio context for the app, not one per beep: phones cap how many a page
// may open and an iPhone starts each one muted, so the sound died after a few
// scans. The tap that opens the camera is what unlocks it.
function unlockSound() {
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) return null;
    const ctx = (window.__lpBeep = window.__lpBeep || new AC());
    if (ctx.state !== "running") ctx.resume();
    return ctx;
  } catch (_) { return null; }
}
function beep(freq) {
  try {
    const ctx = unlockSound();
    if (!ctx) return;
    const osc = ctx.createOscillator();
    const gain = ctx.createGain();
    osc.frequency.value = freq;
    gain.gain.value = 0.05;
    osc.connect(gain).connect(ctx.destination);
    osc.start();
    osc.stop(ctx.currentTime + 0.08);
  } catch (_) { /* audio not available */ }
}
function vibrate(p) {
  if (navigator.vibrate) navigator.vibrate(p);
}

onMounted(() => {
  try {
    debug.value = new URLSearchParams(window.location.search).get("scandebug") === "1";
    if (debug.value) {
      const m = /Chrome\/(\d+)/.exec(navigator.userAgent);
      device.value = [
        `css ${window.innerWidth}x${window.innerHeight}`,
        `dpr ${window.devicePixelRatio}`,
        `phys ${Math.round(window.innerWidth * window.devicePixelRatio)}px`,
        `chrome ${m ? m[1] : "?"}`,
        `standalone ${window.matchMedia("(display-mode: standalone)").matches}`,
        `coarse ${window.matchMedia("(pointer: coarse)").matches}`,
      ].join(" · ");
    }
  } catch (_) { /* no URL access, no debug */ }
  if (props.autofocus) refocus();
  document.addEventListener("keydown", captureKeys, true);
});
onBeforeUnmount(() => {
  clearTimeout(settleTimer);
  document.removeEventListener("keydown", captureKeys, true);
});
defineExpose({ showSuccess, showError, refocus });
</script>

<style scoped>
/* Present for a wedge to type into, out of sight and out of the way. */
.scan-ghost { position: absolute; inset: 0; height: 1px; overflow: hidden; opacity: 0; pointer-events: none; }
</style>
