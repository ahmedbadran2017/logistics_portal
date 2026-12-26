// The back camera, shared. Moving from "scan the shelf" to "scan its pieces"
// swaps one scan field for another; the stream is kept for a moment so the
// picture does not blink and an iPhone does not ask for permission again.
let stream = null;
let users = 0;
let off = null;

const alive = () => !!stream && stream.getVideoTracks().some((t) => t.readyState === "live");

export const hasCamera = () => !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia);

let opening = null;
export async function openCamera() {
  clearTimeout(off);
  users++;
  try {
    if (!alive()) {
      opening = opening || navigator.mediaDevices.getUserMedia({
        video: { facingMode: { ideal: "environment" }, width: { ideal: 1920 }, height: { ideal: 1080 } },
        audio: false,
      }).finally(() => { opening = null; });
      stream = await opening;
    }
    return stream;
  } catch (e) {
    users--;
    throw e;
  }
}

export function closeCamera() {
  users = Math.max(0, users - 1);
  if (users) return;
  clearTimeout(off);
  off = setTimeout(() => {
    if (users || !stream) return;
    for (const t of stream.getTracks()) t.stop();
    stream = null;
  }, 1200);
}
