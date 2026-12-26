<template>
  <!-- The camera in place of the scan field, for the people who work from
       their own phone (2026-12-26). It stays open: scan after scan, with the
       page's list still visible under it. -->
  <div ref="box" class="relative w-full overflow-hidden rounded-[10px] bg-stone-950 text-white select-none"
       style="height:clamp(150px,25vh,230px)">
    <video ref="videoEl" class="absolute inset-0 w-full h-full object-cover" playsinline muted autoplay />

    <!-- the band that is actually read: only what sits inside it counts -->
    <div v-if="live && !idle" class="absolute inset-x-[7%] top-1/2 -translate-y-1/2 rounded-xl ring-2 transition-colors duration-150 pointer-events-none"
         :class="tone === 'success' ? 'ring-emerald-400' : tone === 'error' ? 'ring-rose-500' : 'ring-white/80'"
         style="height:58%;box-shadow:0 0 0 9999px rgba(0,0,0,.35)" />

    <button v-if="idle || problem" type="button" class="absolute inset-0 flex flex-col items-center justify-center gap-2 px-6 text-center bg-stone-950/75"
            @click="wake">
      <Icon :name="problem ? 'alert-triangle' : 'camera'" :size="24" />
      <span class="text-[13px] font-semibold leading-relaxed">{{ problem ? t('scn.' + problem) : t('scn.idle') }}</span>
    </button>
    <div v-else-if="!live" class="absolute inset-0 flex items-center justify-center text-[13px] text-white/80">{{ t('scn.opening') }}</div>

    <div v-if="live && !idle && note" class="absolute inset-x-0 bottom-2 flex justify-center px-3 pointer-events-none">
      <span class="max-w-full truncate rounded-full bg-black/70 px-3 py-1 text-[12.5px] font-semibold" dir="auto">{{ note }}</span>
    </div>

    <div class="absolute top-1.5 inset-x-1.5 flex items-center gap-1.5">
      <button type="button" class="cam-btn" :aria-label="t('scn.close')" @click="$emit('close')"><Icon name="x" :size="18" /></button>
      <span class="flex-1" />
      <button v-if="torchable" type="button" class="cam-btn" :class="{ 'cam-on': torch }" :aria-label="t('scn.torch')" :aria-pressed="torch" @click="flipTorch"><Icon name="zap" :size="17" /></button>
      <button type="button" class="cam-btn" :class="{ 'cam-on': typing }" :aria-label="t('scn.type')" :aria-pressed="typing" @click="$emit('type')"><Icon name="keyboard" :size="18" /></button>
    </div>
  </div>
</template>

<script setup>
import { ref, onMounted, onBeforeUnmount } from "vue";
import Icon from "./Icon.vue";
import { useI18n } from "@/composables/useI18n";
import { makeReader } from "@/lib/barcodeReader";
import { openCamera, closeCamera, hasCamera } from "@/lib/camera";
import { scanGate, asWedge } from "@/lib/scanGate";

defineProps({ tone: { type: String, default: "idle" }, typing: Boolean });
const emit = defineEmits(["code", "close", "type", "live"]);
const { t } = useI18n();

// No ITF: a cut or tilted code reads as a shorter valid one, and a wrong
// number is worse than no number.
const FORMATS = ["code_128", "ean_13", "ean_8", "upc_a", "code_39", "qr_code"];
const IDLE_MS = 60000;   // nothing read for a minute: rest the battery
const PACE_MS = 90;

const box = ref(null);
const videoEl = ref(null);
const live = ref(false);
const idle = ref(false);
const problem = ref("");
const note = ref("");
const torch = ref(false);
const torchable = ref(false);

const gate = scanGate();
const canvas = document.createElement("canvas");
let ctx = null;
let reader = null;
let run = 0;          // the current start; an older one that wakes up late quits
let held = false;     // this component has the camera open
let timer = null;
let lastUse = 0;
let noteTimer = null;

function say(msg, ms = 1600) {
  note.value = msg;
  clearTimeout(noteTimer);
  noteTimer = setTimeout(() => (note.value = ""), ms);
}

function stop() {
  run++;
  clearTimeout(timer);
  if (torch.value) setTorch(false);
  live.value = false;
  torchable.value = false;
  if (videoEl.value) videoEl.value.srcObject = null;
  if (held) { held = false; closeCamera(); }
}

async function start() {
  stop();
  const me = run;
  problem.value = ""; idle.value = false;
  if (!hasCamera()) { problem.value = "none"; return; }
  let stream;
  try {
    stream = await openCamera();
  } catch (e) {
    if (me === run) problem.value = e && e.name === "NotAllowedError" ? "denied" : e && e.name === "NotReadableError" ? "busy" : "none";
    return;
  }
  if (me !== run) { closeCamera(); return; }
  held = true;
  const v = videoEl.value;
  v.srcObject = stream;
  try { await v.play(); } catch (_) { /* muted autoplay */ }
  const track = stream.getVideoTracks()[0];
  try {
    const caps = track.getCapabilities ? track.getCapabilities() : {};
    torchable.value = !!caps.torch;
    if ((caps.focusMode || []).includes("continuous"))
      await track.applyConstraints({ advanced: [{ focusMode: "continuous" }] });
  } catch (_) { /* a camera that reports nothing still reads */ }
  // Another app (a call) can take the camera away without a word.
  track.onended = () => { if (me === run) { stop(); idle.value = true; } };
  if (!reader) reader = await makeReader(FORMATS);
  if (me !== run) return;
  if (!reader) { stop(); problem.value = "reader"; return; }
  live.value = true;
  emit("live");
  lastUse = Date.now();
  tick(me);
}

// A dialog over the page, or the page scrolled away: a camera has no trigger
// to release, so it must not go on scanning behind what the person is doing.
function covered() {
  const r = videoEl.value.getBoundingClientRect();
  const at = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  return !at || !box.value.contains(at);
}

// Only the band is read, cut out of the frame as `object-cover` shows it.
function band(v) {
  const W = v.videoWidth, H = v.videoHeight, bw = v.clientWidth, bh = v.clientHeight;
  const k = Math.max(bw / W, bh / H);
  const w = Math.min(W, (bw * 0.9) / k), h = Math.min(H, (bh * 0.62) / k);
  const out = Math.min(1, 1280 / w);
  canvas.width = Math.round(w * out); canvas.height = Math.round(h * out);
  ctx = ctx || canvas.getContext("2d", { willReadFrequently: true });
  ctx.drawImage(v, (W - w) / 2, (H - h) / 2, w, h, 0, 0, canvas.width, canvas.height);
  return canvas;
}

async function tick(me) {
  if (me !== run) return;
  const v = videoEl.value;
  if (v && v.videoWidth && !document.hidden && !covered()) {
    const src = band(v);
    const cx = src.width / 2, cy = src.height / 2;
    const found = (await reader.detect(src))
      .map((f) => {
        const b = f.boundingBox || {};
        const dx = (b.x || 0) + (b.width || 0) / 2 - cx, dy = (b.y || 0) + (b.height || 0) / 2 - cy;
        // A sliver of the next label's bars at the edge is enough to read
        // it. Its middle has to be in the frame to count as aimed at.
        return { code: asWedge(f.rawValue, f.format), aimed: Math.abs(dy) < cy * 0.8, d: dx * dx + dy * dy };
      })
      .filter((f) => f.code)
      .sort((a, b) => b.aimed - a.aimed || a.d - b.d);
    if (me !== run) return;
    if (reader.dead()) { stop(); reader = null; problem.value = "reader"; return; }
    const r = gate.see(found.map((f) => f.code), Date.now(), found.filter((f) => f.aimed).length);
    if (found.length) lastUse = Date.now();
    if (r.fire) { say(r.fire); emit("code", r.fire); }
    else if (r.again && !note.value) say(t("scn.again"), 900);
    if (Date.now() - lastUse > IDLE_MS) { stop(); idle.value = true; return; }
  }
  timer = setTimeout(() => tick(me), PACE_MS);
}

async function setTorch(on) {
  try {
    const s = videoEl.value && videoEl.value.srcObject;
    if (s) await s.getVideoTracks()[0].applyConstraints({ advanced: [{ torch: on }] });
    torch.value = on;
  } catch (_) { torch.value = false; }
}
const flipTorch = () => setTorch(!torch.value);
const wake = () => start();

// Leaving the app gives the camera back; returning picks it up again.
function onHide() {
  if (document.hidden) { if (held) { stop(); idle.value = true; } }
  else if (idle.value) start();
}

onMounted(() => {
  document.addEventListener("visibilitychange", onHide);
  start();
});
onBeforeUnmount(() => {
  document.removeEventListener("visibilitychange", onHide);
  clearTimeout(noteTimer);
  stop();
});
</script>

<style scoped>
.cam-btn { width: 44px; height: 40px; border-radius: 10px; background: rgba(0,0,0,.55); color: #fff; display: inline-flex; align-items: center; justify-content: center; }
.cam-on { background: #fff; color: #1c1917; }
</style>
