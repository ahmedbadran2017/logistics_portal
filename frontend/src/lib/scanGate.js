// A camera sees the same barcode ten times a second; a scan happens once.
// Counting a piece twice posts wrong stock, so the gate decides which
// sightings are a scan:
//   - a code is believed on its second sighting in a row, never the first;
//   - after it fires it is spent, and fires again only once it has really
//     left the picture: unseen for `gap` ms AND over `misses` frames. The
//     frames matter because a paused camera (a dialog over it, the app in the
//     background) lets time pass while the piece never moved;
//   - every code in view is tracked, not just the aimed one, so two labels
//     side by side cannot take turns.
export function scanGate({ confirm = 2, between = 700, gap = 1800, misses = 4, cooldown = 500 } = {}) {
  const spent = new Map(); // code -> { at, miss }
  let cand = "", n = 0, candAt = 0, firedAt = -Infinity;
  return {
    /** `codes`: everything read in this frame, the aimed ones first;
     *  `aimed` of them may fire. The rest only prove they are still there.
     *  Returns { fire } | { again } (still the piece just scanned) | {}. */
    see(codes, now, aimed = codes.length) {
      for (const [c, s] of spent) {
        if (codes.includes(c)) {
          if (now - s.at > gap && s.miss >= misses) spent.delete(c);
          else { s.at = now; s.miss = 0; }
        } else s.miss++;
      }
      const best = aimed > 0 ? codes[0] : undefined;
      if (!best) return {};
      if (spent.has(best)) { cand = ""; n = 0; return { again: best }; }
      if (best === cand && now - candAt <= between) n++;
      else { cand = best; n = 1; }
      candAt = now;
      if (n < confirm || now - firedAt < cooldown) return {};
      spent.set(best, { at: now, miss: 0 });
      firedAt = now; cand = ""; n = 0;
      return { fire: best };
    },
  };
}

/** What the PDA would have sent for the same label. Its scanner reports a
 *  UPC-A as 12 digits; the camera engines may call the same bars an EAN-13
 *  with a leading zero, and the item would not be found. */
export function asWedge(value, format) {
  const v = String(value || "").replace(/[\r\n\t]+/g, "").trim();
  return format === "ean_13" && /^0\d{12}$/.test(v) ? v.slice(1) : v;
}
