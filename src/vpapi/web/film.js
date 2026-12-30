// SPDX-License-Identifier: GPL-2.0-or-later
// The light timing test measured from a slow motion video of the screen: the
// grey around the patch shows the projector's light, the patch the picture.
// Both are in one frame, side by side, so the camera's own timing drops out.
// Phones keep slow motion as 240 frames a second or slowed to 30: the box's
// record of the colour changes (`flips`) says how fast the video really runs.

const W = 64;                                   // each frame is kept this small
const RAMPS = [0, 50, 100, 150, 200, 300, 400]; // Light Ramp's choices

const median = xs => { const s = Float64Array.from(xs).sort(); return s.length ? (s[(s.length - 1) >> 1] + s[s.length >> 1]) / 2 : NaN; };
const quantile = (xs, q) => { const s = Float64Array.from(xs).sort(); return s[Math.round(q * (s.length - 1))]; };

/** Plays the video once, slowly enough for every frame to be seen, and keeps
 *  each small: { w, h, t: [ms], px: [Uint8Array rgb] }. `tap`: asks for a tap,
 *  for a browser that plays nothing by itself (an iPhone in Low Power Mode). */
export async function readFilm(video, file, progress = () => {}, tap = null) {
  if (!('requestVideoFrameCallback' in HTMLVideoElement.prototype)) {
    throw new Error('This browser cannot read a video frame by frame. Use a current Chrome, Edge or Safari.');
  }
  const url = URL.createObjectURL(file);
  const film = { t: [], px: [] };
  try {
    await new Promise((ok, no) => {
      video.onloadeddata = ok;
      video.onerror = () => no(new Error('This browser cannot play the video. Try Chrome or Safari on the phone that recorded it.'));
      video.muted = true;
      video.src = url;
      video.load();
    });
    film.w = W;
    film.h = Math.max(8, Math.round(W * video.videoHeight / video.videoWidth));
    const cv = document.createElement('canvas');
    cv.width = film.w; cv.height = film.h;
    const ctx = cv.getContext('2d', { willReadFrequently: true });
    video.playbackRate = 0.1;                   // until the frame rate is known
    let last = performance.now(), waiting = false, least = 1000;
    await new Promise((ok, no) => {
      const frame = (_, meta) => {
        last = performance.now();
        const t = meta.mediaTime * 1000, n = film.t.length;
        if (!n || t > film.t[n - 1]) {
          ctx.drawImage(video, 0, 0, film.w, film.h);
          const d = ctx.getImageData(0, 0, film.w, film.h).data, px = new Uint8Array(film.w * film.h * 3);
          for (let i = 0, j = 0; i < d.length; i += 4) { px[j++] = d[i]; px[j++] = d[i + 1]; px[j++] = d[i + 2]; }
          film.t.push(t); film.px.push(px);
          // The film's own frame gap is the smallest seen: this browser may skip some.
          if (n) least = Math.min(least, Math.max(2, t - film.t[n - 1]));
          if (n === 12) video.playbackRate = Math.min(2, Math.max(0.0625, 0.025 * least));   // about 25 frames a second shown
          else if (n > 12 && n % 40 === 0) {
            // Too many skipped: slower (a phone saving its battery shows half as many).
            const gap = median(film.t.slice(-40).map((x, i, a) => (i ? x - a[i - 1] : least)));
            if (gap > 2.5 * least && gap > 12) video.playbackRate = Math.max(0.0625, video.playbackRate * 0.6);
          }
        }
        if (!waiting) progress(t / 1000 / video.duration, `Reading the video: ${Math.round(100 * t / 1000 / video.duration)} %`);
        if (film.t.length > 30000) return no(new Error('The video is too long: record about 30 seconds.'));
        video.requestVideoFrameCallback(frame);
      };
      video.requestVideoFrameCallback(frame);
      video.onended = ok;
      video.onerror = () => no(new Error('The video stopped being readable part way.'));
      video.play().catch(async err => {
        if (err.name !== 'NotAllowedError' || !tap) return no(err);
        waiting = true;
        await tap(() => video.play().then(() => { waiting = false; last = performance.now(); }, no));
      });
      const watch = setInterval(() => {
        if (video.ended || !video.src) return clearInterval(watch);
        if (document.hidden || waiting) { last = performance.now(); return; }
        if (video.paused) video.play().catch(() => {});
        if (performance.now() - last > 20000) { clearInterval(watch); no(new Error('The video stopped playing. Keep this page open and try again.')); }
      }, 1000);
    });
  } finally {
    video.pause(); video.onerror = video.onended = null;
    video.removeAttribute('src'); video.load();
    URL.revokeObjectURL(url);
  }
  return film;
}

const tint = (p, i) => (p[i] - p[i + 2]) / (p[i] + p[i + 1] + p[i + 2] + 30);

/** Where the patch is in the picture, and the lit grey around it. */
function regions(film, rare = 0.1) {
  const { w, h, px } = film, N = w * h, step = Math.max(1, Math.floor(px.length / (rare < 0.1 ? 700 : 240)));
  const some = px.filter((_, i) => i % step === 0);
  if (some.length < 30) throw new Error('The video is too short: record about 30 seconds.');
  const range = new Float64Array(N), bright = new Float64Array(N);
  for (let k = 0; k < N; k++) {
    const q = some.map(p => tint(p, 3 * k));
    range[k] = quantile(q, 1 - rare) - quantile(q, rare);
    bright[k] = quantile(some.map(p => (p[3 * k] + p[3 * k + 1] + p[3 * k + 2]) / 3), 0.9);
  }
  // The room glows in the patch's colour too, but dimly.
  const top = quantile(bright, 0.98), lit = k => bright[k] > 0.35 * top;
  const most = Math.max(...Array.from(range).filter((_, k) => lit(k)));
  const isPatch = k => lit(k) && range[k] > 0.6 * most;
  const inside = [], rows = new Set();
  for (let y = 1; y < h - 1; y++) for (let x = 1; x < w - 1; x++) {
    const k = y * w + x;
    if ([k, k - 1, k + 1, k - w, k + w].every(isPatch)) { inside.push(k); rows.add(y); }
  }
  if (most < 0.08 || inside.length < 6) throw new Error('No patch changing colour was found. Have the whole screen in view, larger, with the test running.');
  const greyAt = k => lit(k) && range[k] < 0.3 * most;
  return { w, h, inside, rows, bright, top, greyAt, tints: film.px.map(p => { let s = 0; for (const k of inside) s += tint(p, 3 * k); return s / inside.length; }) };
}

/** The light (linear, by the grey) and the patch's tint, frame by frame. */
export function signals(film) {
  const { px } = film, { w, rows, greyAt, tints: patch } = regions(film);
  // The same rows as the patch: a phone reads its picture line by line.
  const grey = [];
  for (const y of rows) for (let x = 2; x < w - 2; x++) {
    const k = y * w + x;
    if ([-2, -1, 0, 1, 2].every(d => greyAt(k + d))) grey.push(k);
  }
  if (grey.length < 6) throw new Error('The grey beside the patch was not found. Have the whole width of the screen in view.');
  const light = px.map(p => { let s = 0; for (const k of grey) s += ((p[3 * k] + p[3 * k + 1] + p[3 * k + 2]) / 765) ** 2.2; return s / grey.length; });
  if (quantile(light, 0.9) > (247 / 255) ** 2.2) throw new Error('The grey is white in the video, so its changes are lost. Lower the exposure and record again.');
  return { light, patch };
}

/** When the patch changed: [{ t, low }], in the video's time. */
export function changes(t, patch, rare = 0.1) {
  const lo = quantile(patch, rare), hi = quantile(patch, 1 - rare), at = f => lo + f * (hi - lo), out = [];
  let state = null;
  for (let i = 0; i < t.length; i++) {
    const now = patch[i] > at(0.7) ? 0 : patch[i] < at(0.3) ? 1 : state;
    if (state !== null && now !== state) {
      let j = i;
      while (j > 0 && (patch[j - 1] > at(0.5)) === (patch[i] > at(0.5))) j--;
      const a = patch[j - 1], b = patch[j];
      out.push({ t: t[j - 1] + (at(0.5) - a) / (b - a) * (t[j] - t[j - 1]), low: now });
    }
    state = now;
  }
  return out;
}

/** The lamp's own flicker taken off: the strongest few steady waves from 20 to
 *  130 Hz, fitted at the frames' true times (a camera folds a faster flicker
 *  into that range; a browser skips frames unevenly), as a share of the light. */
export function deflicker(t, light) {
  const slow = [], out = Float64Array.from(light), gap = median(t.slice(1).map((v, i) => v - t[i]));
  const half = Math.max(2, Math.round(30 / gap));
  for (let i = 0; i < out.length; i++) {
    let s = 0, n = 0;
    for (let k = Math.max(0, i - half); k <= Math.min(out.length - 1, i + half); k++) { s += out[k]; n++; }
    slow.push(s / n);
  }
  const wave = (rest, f) => {                   // least squares: a cos + b sin
    // (the start: a wave the frames cannot tell from none must not come out large)
    let cc = 0.01 * t.length, ss = cc, cs = 0, rc = 0, rs = 0;
    for (let i = 0; i < t.length; i++) {
      const p = 2 * Math.PI * f * t[i] / 1000, c = Math.cos(p), q = Math.sin(p);
      cc += c * c; ss += q * q; cs += c * q; rc += rest[i] * c; rs += rest[i] * q;
    }
    const det = cc * ss - cs * cs;
    return [(rc * ss - rs * cs) / det, (rs * cc - rc * cs) / det];
  };
  const fine = 250 / (t[t.length - 1] - t[0]);
  for (let round = 0; round < 3; round++) {
    // The steps themselves are left out of the search: only the usual sizes count.
    const rest = out.map((v, i) => v / slow[i] - 1), most = 3 * median(rest.map(Math.abs)) + 1e-9;
    for (let i = 0; i < rest.length; i++) rest[i] = Math.max(-most, Math.min(most, rest[i]));
    let best = [0, 0];
    for (let f = 20; f <= 130; f += fine) { const [a, b] = wave(rest, f), p = Math.hypot(a, b); if (p > best[0]) best = [p, f]; }
    if (best[0] < 0.002) break;
    const [a, b] = wave(rest, best[1]);
    for (let i = 0; i < out.length; i++) {
      const p = 2 * Math.PI * best[1] * t[i] / 1000;
      out[i] /= 1 + a * Math.cos(p) + b * Math.sin(p);
    }
  }
  return out;
}

/** How many times the video is slowed, and the Light Delay it was recorded at. */
export function speed(seen, flips) {
  if (seen.length < 3) throw new Error(`Only ${seen.length} colour changes are in the video: at least 3 are needed. Record 30 seconds or more.`);
  let best = null;
  for (let j = 0; j + seen.length <= flips.length; j++) {
    if (!seen.every((s, i) => s.low === flips[i + j][0])) continue;
    const x = seen.map(s => s.t), y = seen.map((_, i) => flips[i + j][1] * 1000), n = x.length;
    const mx = x.reduce((a, b) => a + b) / n, my = y.reduce((a, b) => a + b) / n;
    const k = x.reduce((a, v, i) => a + (v - mx) * (y[i] - my), 0) / x.reduce((a, v) => a + (v - mx) ** 2, 0);
    const rms = Math.sqrt(x.reduce((a, v, i) => a + (y[i] - my - k * (v - mx)) ** 2, 0) / n);
    if (!best || rms < best.rms) best = { slow: 1 / k, rms, delays: flips.slice(j, j + n).map(f => f[2]) };
  }
  if (!best) throw new Error('The colour changes in the video are not those of the box\'s last test. Run the phone test and record that one.');
  if (best.rms > 80) throw new Error('The video does not run at one speed, or is not of the box\'s last test. Choose the original, not an edited or shared copy.');
  if (new Set(best.delays).size > 1) throw new Error('Light Delay was changed during the recording. Record again and leave it.');
  const whole = Math.round(best.slow);
  return { slow: whole && Math.abs(best.slow / whole - 1) < 0.02 ? whole : best.slow, delay: best.delays[0] };
}

const FROM = -1700, TO = 4300;                  // around a change, ms

function smooth(x, n) {
  const out = new Float64Array(x.length), h = n >> 1;
  for (let i = 0; i < x.length; i++) {
    let s = 0;
    for (let k = i - h; k < i - h + n; k++) s += x[Math.min(x.length - 1, Math.max(0, k))];
    out[i] = s / n;
  }
  return out;
}

/** The light's steps in one averaged change (a sample a ms from FROM). */
export function steps(raw, width) {
  const a = smooth(raw, width), n = a.length, pre = median(a.slice(0, 350)), post = median(a.slice(-350));
  const x = a.map(v => (v - pre) / (post - pre)), v = new Float64Array(n);
  for (let i = 8; i < n - 8; i++) v[i] = x[i + 8] - x[i - 8];
  const quiet = v.slice(8, 1000), m = quiet.reduce((p, c) => p + c) / quiet.length;
  const noise = Math.sqrt(quiet.reduce((p, c) => p + (c - m) ** 2, 0) / quiet.length);
  const least = Math.max(5 * noise, 0.12 * Math.max(...v)), segs = [];
  for (let i = 0; i < n; i++) if (v[i] > least) {
    const l = segs[segs.length - 1];
    if (l && i - l[1] < 12) l[1] = i + 1; else segs.push([i, i + 1]);
  }
  let out = [];
  segs.forEach(([s, e], k) => {
    const p0 = k ? segs[k - 1][1] : Math.max(0, s - 60), p1 = k + 1 < segs.length ? segs[k + 1][0] : Math.min(n, e + 60);
    const lo = median(x.slice(Math.max(p0, s - 40), s + 1)), hi = median(x.slice(e - 1, Math.max(e, Math.min(p1, e + 40))));
    if (hi - lo < 0.03) return;
    const cross = f => { let i = Math.max(0, s - 20); while (i < n - 1 && x[i] < lo + f * (hi - lo)) i++; return i + FROM; };
    out.push({ t10: cross(0.1), t50: cross(0.5), t90: cross(0.9), size: hi - lo });
  });
  // One smooth move lies on a curve; steps stand off it.
  const i0 = x.findIndex(q => q >= 0.1), i1 = x.findIndex(q => q >= 0.9);
  if (i1 - i0 > 300) {
    const seg = smooth(x.slice(i0, i1), 25), L = seg.length, B = 5;
    let off = 0;                                // from the line between points 5 parts of the way apart
    for (let i = 0; i < L; i++) {
      const p = i / (L - 1) * B, k = Math.min(B - 1, Math.floor(p)), at = q => seg[Math.round(q / B * (L - 1))];
      off += (seg[i] - at(k) - (p - k) * (at(k + 1) - at(k))) ** 2;
    }
    if (Math.sqrt(off / L) < 0.01) out = [{ t10: i0 + FROM, t50: x.findIndex(q => q >= 0.5) + FROM, t90: i1 + FROM, size: 0.8 }];
  }
  return { out, x };
}

/** Light Delay and Light Ramp from a film of the test and the box's `flips`. */
export function analyseFilm(film, flips) {
  const { light, patch } = signals(film), seen = changes(film.t, patch), { slow, delay } = speed(seen, flips);
  const t = film.t.map(v => v / slow), gap = median(t.slice(1).map((v, i) => v - t[i])), even = deflicker(t, light);
  if (gap > 22) throw new Error(`Only ${Math.round(1000 / gap)} frames a second could be read, too few to time the light. Turn Low Power Mode off and choose the video again, or choose it on a computer.`);
  const width = Math.max(17, Math.round(3 * gap)), groups = { down: [], up: [] }, warn = [];
  for (const c of seen) {
    const tp = c.t / slow;
    if (tp + FROM < t[0] || tp + TO > t[t.length - 1]) continue;
    const x = new Float64Array(TO - FROM);
    let i = 1;
    for (let k = 0; k < x.length; k++) {
      const at = tp + FROM + k;
      while (i < t.length - 1 && t[i] < at) i++;
      x[k] = even[i - 1] + (even[i] - even[i - 1]) * (at - t[i - 1]) / (t[i] - t[i - 1]);
    }
    const pre = median(x.slice(0, 350)), post = median(x.slice(-350));
    if (Math.abs(post - pre) > 0.05 * Math.max(pre, post) && (post < pre) === !!c.low) groups[c.low ? 'down' : 'up'].push(x.map(v => (v - pre) / (post - pre)));
  }
  const r = { fps: 1000 / gap, slow, delayThen: delay, warn };
  for (const [d, g] of Object.entries(groups)) {
    if (!g.length) continue;
    const mean = g[0].map((_, k) => g.reduce((s, x) => s + x[k], 0) / g.length), { out, x } = steps(mean, width);
    if (!out.length) continue;
    const f = out[0], rise = Math.sqrt(Math.max(0, (f.t90 - f.t10) ** 2 - (0.8 * width) ** 2)) / 0.8;
    const gaps = out.slice(1, 4).map((s, i) => s.t50 - out[i].t50);
    const third = g.map(one => smooth(one, 25).findIndex(v => v > 1 / 3));
    r[d] = { n: g.length, start: f.t50 - rise / 2, rise, steps: out.length, unit: gaps.length ? median(gaps) : null,
      smooth: out.length === 1 && f.size > 0.6, spread: Math.max(...third) - Math.min(...third), delay: delay + f.t50 - rise / 2,
      curve: Array.from({ length: 331 }, (_, i) => [i * 10 - 300, d === 'down' ? 1 - x[i * 10 - 300 - FROM] : x[i * 10 - 300 - FROM]]) };
  }
  const both = [r.down, r.up].filter(Boolean);
  if (!both.length) {
    throw new Error(seen.length < 4 ? 'Too little of the test is in the video: record 30 seconds or more.'
      : 'The projector\'s light did not change with the colour. Is Reached going up and down above, and was the exposure locked?');
  }
  const mean = f => both.reduce((s, x) => s + f(x), 0) / both.length;
  r.delay = Math.min(1000, Math.max(-500, 5 * Math.round(mean(x => x.delay) / 5)));
  r.ramp = RAMPS.reduce((a, b) => (Math.abs(b - mean(x => x.rise)) < Math.abs(a - mean(x => x.rise)) ? b : a));
  if (r.fps < 100) warn.push(`Only ${Math.round(r.fps)} frames a second: slow motion at 240 is more exact.`);
  if (both.length < 2) warn.push(`Only ${r.down ? 'closing' : 'opening'} was measured: a longer video has both.`);
  else if (Math.abs(r.down.delay - r.up.delay) > 25) warn.push('Closing and opening differ by more than 25 ms: this value is between them.');
  return r;
}

// ---- the light at each of the projector's steps (vpapi's LightLevels) ----------------

/** The parts of the test in the video: when each starts (video ms), and the
 *  video's speed. `marks`: [[colour, when (s), position's number, grey code, block], ...]. A change that
 *  is not seen (before the recording, after it, or missed) is placed by the
 *  others: all of them lie on one line of time. */
function parts(seen, marks) {
  const sync = marks.filter(m => m[0] !== null), y = sync.map(m => m[1] * 1000), NEAR = 250;
  let best = { n: 0 };
  for (const slow of [1, 8, 4, 2]) {
    for (const s0 of seen) for (let j = 0; j < y.length; j++) {
      if (sync[j][0] !== s0.low) continue;
      const off = s0.t / slow - y[j], pairs = [];
      let sum = 0, k = 0;
      for (const s of seen) {
        const t = s.t / slow - off;
        while (k < y.length && y[k] < t - NEAR) k++;
        if (k < y.length && Math.abs(y[k] - t) <= NEAR && sync[k][0] === s.low) { pairs.push([s.t, y[k]]); sum += Math.abs(y[k] - t); k++; }
      }
      if (pairs.length > best.n || (pairs.length === best.n && sum < best.sum)) best = { n: pairs.length, sum, slow, pairs };
    }
  }
  // One end's colours are enough: the video's clock and the box's run alike.
  if (best.n < 5) {
    throw new Error(`The patch's colour changes at the start and the end of the test were not recognised (${best.n} of ${y.length}): is it the video of the last level test, with the middle of the screen in view?`);
  }
  const off = median(best.pairs.map(([t, w]) => t / best.slow - w));
  return { slow: best.slow, found: best.n, of: y.length, t: marks.map(m => (m[1] * 1000 + off) * best.slow) };
}

/** The light timing test when the light goes in one jump, from an ordinary
 *  video too (60 frames a second, everything locked), and through a flicker
 *  that repeats every few frames (a projector at 24 Hz): each change is fitted
 *  whole, as that flicker, a jump, and the camera's own answer to it.
 *  -> { down, up: ms from the colour to the middle of the light's move, delay,
 *  slack }, or null when that is not what the light does. */
export function analyseJump(film, flips) {
  const { light, patch } = signals(film), on = align(changes(film.t, patch), flips);
  if (!on) return null;
  const { slow, off, delay } = on;
  const t = film.t.map(v => v / slow), y = light.map(v => Math.log(Math.max(v, 1e-6)));
  const moves = flips.map(f => ({ at: f[1] * 1000 + off, low: f[0] })).filter(m => m.at - 2500 > t[0] && m.at + 2500 < t[t.length - 1]);
  if (moves.filter(m => m.low).length < 2 || moves.filter(m => !m.low).length < 2) return null;
  const span = (a, b) => { const o = []; for (let i = lower(t, a); i < t.length && t[i] < b; i++) o.push(i); return o; };
  const base = (N, idx, at) => idx.map(i => { const q = Array((1 + QD) * N).fill(0), u = (t[i] - at) / HALF; for (let p = 0; p <= QD; p++) q[p * N + i % N] = u ** p; return q; });
  // After how many frames the flicker repeats, where the light stands still.
  let N = 1, least = Infinity;
  for (let k = 1; k <= 12; k++) {
    let sum = 0, n = 0;
    for (const m of moves) {
      const idx = span(m.at + 3800 - HALF, m.at + 3800 + HALF);
      if (idx.length < 3 * (1 + QD) * k) continue;
      const { rms } = solve(base(k, idx, m.at + 3800), idx.map(i => y[i]), Array((1 + QD) * k).fill(1e-9));
      sum += rms * rms; n++;
    }
    if (n && Math.sqrt(sum / n) < 0.85 * least) { least = Math.sqrt(sum / n); N = k; }
  }
  const out = {}, WAYS = [10, 40, 80, 120, 160, 200], AT = Array.from({ length: 89 }, (_, i) => 5 * i - 220);
  let left = 0, all = 0, noise = 0;
  for (const [name, low] of [['down', 1], ['up', 0]]) {
    const cost = AT.map(() => WAYS.map(() => 0)), alone = [];
    let least1 = 0, whole1 = 0;
    for (const m of moves.filter(v => v.low === low)) {
      const idx = span(m.at - HALF, m.at + HALF), rows = base(N, idx, m.at), basis = orthogonal(rows);
      const y0 = basis.free(idx.map(i => y[i])), whole = y0.reduce((a, v) => a + v * v, 0), one = AT.map(() => WAYS.map(() => 0));
      AT.forEach((e, a) => WAYS.forEach((w, b) => {
        const h = idx.map(i => Math.min(1, Math.max(0, (t[i] - m.at - e) / w + 0.5))), past = idx.map(i => Math.max(0, t[i] - m.at - e));
        const cols = [h, h.map((v, i) => v * Math.exp(-past[i] / 120)), h.map((v, i) => v * Math.exp(-past[i] / 450))].map(basis.free);
        const { rms } = solve(idx.map((_, i) => cols.map(c => c[i])), y0, [1e-9, 1e-9, 1e-9]);
        one[a][b] = rms * rms * idx.length;
      }));
      const best = Math.min(...one.flat());
      one.forEach((q, a) => q.forEach((v, b) => { cost[a][b] += v / best; }));
      alone.push(AT[one.findIndex(q => q.includes(best))]);
      least1 += best; whole1 += whole; noise += least * least * idx.length;
    }
    const best = Math.min(...cost.flat()), a = cost.findIndex(q => q.includes(best));
    out[name] = { mid: AT[a], rise: WAYS[cost[a].indexOf(best)], n: alone.length, spread: Math.max(...alone) - Math.min(...alone) };
    left += least1; all += whole1;
  }
  // Of what moves there, beside the noise with the light still.
  const explained = (all - left) / Math.max(1e-12, all - noise);
  const edge = [out.down, out.up].some(x => x.mid <= AT[0] || x.mid >= AT[AT.length - 1]);
  if (!(explained > 0.9 && all > 1.5 * noise) || edge) return null;
  const mid = (out.down.mid + out.up.mid) / 2;
  return { ...out, repeats: N, explained, fps: 1000 / median(t.slice(1).map((v, i) => v - t[i])), slow, delayThen: delay,
    delay: Math.min(1000, Math.max(-500, Math.round(delay + mid - JUMP_RAMP / 2))), slack: Math.max(0, out.down.mid - out.up.mid) };
}
const HALF = 1500, QD = 2;               // the stretch fitted around a change (ms), and how its flicker may drift
export const JUMP_RAMP = 50;            // the picture's own change, Light Ramp, for such a light

/** The box's changes laid on the colours seen, whatever else is in the video
 *  before, after and between them: { slow, off (ms: video / slow = box + off), delay }. */
function align(seen, flips) {
  let best = { n: 0 };
  for (const slow of [1, 2, 4, 8]) for (const s0 of seen) for (const f0 of flips) {
    if (s0.low !== f0[0]) continue;
    const first = s0.t / slow - f0[1] * 1000, gaps = [];
    for (const f of flips) {
      const d = seen.filter(s => s.low === f[0]).map(s => s.t / slow - f[1] * 1000 - first).filter(v => Math.abs(v) < 90);
      if (d.length) gaps.push(d.reduce((a, b) => (Math.abs(b) < Math.abs(a) ? b : a)));
    }
    const off = first + gaps.reduce((a, b) => a + b, 0) / gaps.length, rough = gaps.reduce((a, b) => a + Math.abs(b), 0);
    if (gaps.length > best.n || (gaps.length === best.n && rough < best.rough)) best = { n: gaps.length, rough, slow, off };
  }
  if (best.n < 4) return null;
  const delays = new Set(flips.map(f => f[2]));
  if (delays.size > 1) throw new Error('Light Delay was changed during the test. Run it again and leave it.');
  return { ...best, delay: flips[0][2] };
}

/** What is left of a series once the rows' columns are taken out. */
function orthogonal(rows) {
  const q = [];
  for (let c = 0; c < rows[0].length; c++) {
    let v = rows.map(r => r[c]);
    for (const u of q) { const d = v.reduce((s, x, i) => s + x * u[i], 0); v = v.map((x, i) => x - d * u[i]); }
    const n = Math.sqrt(v.reduce((s, x) => s + x * x, 0));
    if (n > 1e-6) q.push(v.map(x => x / n));
  }
  return { free: y => q.reduce((v, u) => { const d = v.reduce((s, x, i) => s + x * u[i], 0); return v.map((x, i) => x - d * u[i]); }, y) };
}

/** Least squares: the x that makes rows * x nearest to y, and its variances. */
function solve(rows, y, ridge) {
  const n = rows[0].length, A = Array.from({ length: n }, (_, i) => [...Array(n)].map((__, j) => (i === j ? ridge[i] : 0)).concat(0, ...Array(n).fill(0)));
  rows.forEach((r, k) => { for (let i = 0; i < n; i++) { if (r[i]) { for (let j = 0; j < n; j++) A[i][j] += r[i] * r[j]; A[i][n] += r[i] * y[k]; } } });
  for (let i = 0; i < n; i++) A[i][n + 1 + i] = 1;
  for (let c = 0; c < n; c++) {
    let p = c;
    for (let i = c + 1; i < n; i++) if (Math.abs(A[i][c]) > Math.abs(A[p][c])) p = i;
    [A[c], A[p]] = [A[p], A[c]];
    const d = A[c][c];
    if (Math.abs(d) < 1e-12) throw new Error('Too little of the test is in the video: record from the start to the end.');
    for (let j = c; j < 2 * n + 1; j++) A[c][j] /= d;
    for (let i = 0; i < n; i++) if (i !== c && A[i][c]) { const f = A[i][c]; for (let j = c; j < 2 * n + 1; j++) A[i][j] -= f * A[c][j]; }
  }
  const x = A.map(r => r[n]), left = y.map((v, k) => v - rows[k].reduce((s, r, i) => s + r * x[i], 0));
  const s2 = left.reduce((s, v) => s + v * v, 0) / Math.max(1, y.length - n);
  return { x, err: A.map((r, i) => Math.sqrt(s2 * Math.abs(r[n + 1 + i]))), rms: Math.sqrt(s2) };
}

/** Each position's share of the full light, from a video of the test. The
 *  picture was made brighter as the light went down, so the screen stays
 *  nearly the same: what the camera still shows is how far the present table
 *  is off, as large as it shows the test's nudges. */
export function analyseLevels(film, test) {
  const { marks, positions, shares: now, gamma } = test, { w, h, greyAt, tints } = regions(film, 0.02), grey = [];
  for (let y = 2; y < h - 2; y++) for (let x = 2; x < w - 2; x++) {
    const k = y * w + x;
    if ([-2, -1, 0, 1, 2].every(d => greyAt(k + d) && greyAt(k + d * w))) grey.push(k);
  }
  if (grey.length < 20) throw new Error('The grey was not found. Have the whole screen in view, larger.');
  const code = film.px.map(p => { let s = 0; for (const k of grey) s += p[3 * k] + p[3 * k + 1] + p[3 * k + 2]; return s / grey.length / 3; });
  const seen = changes(film.t, tints, 0.02), at = parts(seen, marks), end = film.t[film.t.length - 1];
  const blocks = new Map();
  marks.forEach(([patch, , pos, c, block], i) => {
    if (patch !== null || !block) return;
    // The second half of each part: the light has arrived, the next change has not begun.
    const a = at.t[i] + 450 * at.slow, b = at.t[i] + 900 * at.slow;
    const v = a < film.t[0] || b > end ? [] : code.filter((_, k) => film.t[k] >= a && film.t[k] < b);
    if (!blocks.has(block)) blocks.set(block, []);
    blocks.get(block).push({ pos, c, at: at.t[i] / at.slow, t: (a + b) / 2 / at.slow, v: v.length >= 4 ? v.reduce((s, x) => s + x, 0) / v.length : null });
  });
  const details = { seen: seen.length, found: at.found, of: at.of,
    read: [...blocks].map(([b, r]) => `${b}:${r.map(x => (x.v === null ? '-' : x.v.toFixed(1))).join(',')}`).join(' ') };
  try {
    const values = [...blocks.values()].flat().map(p => p.v).filter(v => v !== null);
    if (!values.length) throw new Error('The measured part of the test is not in the video: record from the start to the end.');
    if (Math.max(...values) > 246) throw new Error('The grey is white in the video. Lower the exposure and record again.');
    if (Math.min(...values) < 12) throw new Error('The grey is black in the video. Raise the exposure and record again.');
    const a = apart(film.t.map(t => t / at.slow), code, blocks, now, gamma);
    if (a) {
      const delay = Math.min(1000, Math.max(-500, 5 * Math.round((test.delay_ms + a.ms) / 5)));
      const err = new Error(`The light changes ${Math.abs(a.ms)} ms ${a.ms < 0 ? 'before' : 'after'} the picture, so the levels cannot be measured. Light Delay should be about ${delay} ms (it was ${test.delay_ms}): set it, or run the timing test, then run this one again.`);
      err.delay = delay;
      throw err;
    }
    return { ...levelsOf(film.t.map(t => t / at.slow), code, blocks, positions, now, gamma), details };
  } catch (err) { err.details = details; throw err; }
}

/** How long after the picture the light changes (ms, below 0: before it), or
 *  null when the two cannot be told apart, which is what is wanted: they undo
 *  each other. `sharp`: the light's own edge against what its size would show. */
export function apart(times, code, blocks, now, gamma) {
  const at = (a, b) => { let s = 0, n = 0; for (let i = lower(times, a); i < times.length && times[i] < b; i++) { s += Math.log(code[i]); n++; } return n ? s / n : NaN; };
  const moves = [];
  for (const [b, r] of blocks) if (b[0] === 's') for (let i = 1; i < r.length; i++) {
    const step = Math.log((now[r[i].pos] ?? 1) / (now[r[i - 1].pos] ?? 1));
    if (step) moves.push([r[i].at, Math.sign(step), Math.abs(step)]);
  }
  const edge = (l, list) => median(list.map(([t, s]) => s * (at(t + l + 45, t + l + 130) - at(t + l - 130, t + l - 45))).filter(Number.isFinite));
  // What an edge of the test's own nudges shows, measured the same way.
  const nudges = [...blocks].filter(([b]) => b[0] === 'n').flatMap(([, r]) => r.slice(1).map((p, i) => [p.at, Math.sign(p.c - r[i].c), gamma * Math.abs(Math.log(p.c / r[i].c))]));
  const K = edge(0, nudges) / median(nudges.map(m => m[2])), size = median(moves.map(m => m[2]));
  let best = { v: 0 };
  for (let l = -600; l <= 500; l += 10) {
    const v = edge(l, moves);
    if (v > best.v) best = { v, l };
  }
  const sharp = best.v / (K * size);
  return sharp > 0.55 && Math.abs(best.l) > 60 ? { ms: best.l, sharp } : null;
}

const lower = (xs, v) => { let a = 0, b = xs.length; while (a < b) { const m = (a + b) >> 1; if (xs[m] < v) a = m + 1; else b = m; } return a; };

/** What the camera shows `s` ms after a change of 1: all of it at first, and
 *  `back` of it taken away again over `tau` ms. The change itself is on its way
 *  for `rise` ms around then (a picture's: none), an exposure lasts ~20. */
const shown = (s, back, tau, rise = 0) => {
  let y = 0;
  const parts = rise ? [-0.4, -0.2, 0, 0.2, 0.4] : [0];
  for (const f of parts) { const u = s - f * rise + 10; if (u > 0) y += (1 - back * (1 - Math.exp(-u / tau))) * Math.min(1, u / 20); }
  return y / parts.length;
};

/** The levels: each block is fitted whole, frame by frame, as a slow drift, the
 *  picture's changes (known), and the light's (not known), each with its own
 *  time of arrival out and back: a JVC's iris is ~0.2 s later at some
 *  positions. The nudges say what the camera shows of a change (K) and how it
 *  takes it back (one tone curve for all: filmed 2026-12-29, 70 % in 0.3 s). */
function levelsOf(times, code, blocks, positions, now, gamma) {
  const n = positions.length, y = code.map(v => Math.log(v)), get = b => {
    const r = blocks.get(b);
    if (!r || r[0].at < times[0] || r[r.length - 1].at + 800 > times[times.length - 1]) return null;
    const from = lower(times, r[0].at + 400), to = lower(times, r[r.length - 1].at + 800), t = times.slice(from, to), mid = (t[0] + t[t.length - 1]) / 2;
    return { t, y: y.slice(from, to), drift: t.map(v => { const u = (v - mid) / 5000; return [1, u, u * u, u ** 3]; }),
      moves: r.slice(1).map((p, i) => ({ at: p.at, picture: gamma * Math.log(p.c / r[i].c), light: Math.sign(p.pos - r[i].pos) })) };
  };
  const sum = (d, list, f) => d.t.map(v => list.reduce((s, m) => s + f(m) * shown(v - m.at, best.back, best.tau, 0), 0));
  const none = [0, 0, 0, 0, 0], names = [...blocks.keys()].filter(b => b[0] === 'n'), nudges = names.map(get);
  const at = names.filter((_, i) => nudges[i]).map(b => +b.slice(1)), seen = nudges.filter(Boolean);
  if (seen.length < 2) throw new Error('Too little of the test is in the video: record from the start to the end.');
  let best = null, top = null;
  const attempt = (back, tau) => {
    best = { back, tau };
    let cost = 0;
    const ks = seen.map(d => {
      const f = sum(d, d.moves, m => m.picture), { x, err, rms } = solve(d.drift.map((r, i) => [f[i], ...r]), d.y, none);
      cost += rms * rms * d.t.length;
      return { k: x[0], err: err[0] };
    });
    if (!top || cost < top.cost) top = { cost, back, tau, ks };
  };
  attempt(0, 100);                              // nothing taken back: tau says nothing
  for (let back = 0.1; back < 1.05; back += 0.1) for (const tau of [100, 150, 200, 300, 400, 550, 750, 1000, 1500]) attempt(back, tau);
  for (const fine of [1, 0.5]) {                // and closer around the best
    const { back, tau } = top;
    for (const b of [-0.05, 0, 0.05]) for (const t of [-0.2, 0, 0.2]) attempt(Math.min(1, Math.max(0, back + b * fine)), tau * (1 + t * fine));
  }
  best = top;
  const K = median(top.ks.map(k => k.k)), spread = Math.sqrt(top.ks.reduce((s, k) => s + (k.k / K - 1) ** 2, 0) / Math.max(1, top.ks.length - 1) / top.ks.length);
  if (!(K > 0.03) || spread > 0.25) {
    throw new Error('The test\'s small known changes of brightness do not show clearly in the video. Make the grey clearly grey (not white), keep the phone still and the room dark.');
  }
  const kAt = i => { let j = 0; while (j < at.length - 2 && i > at[j + 1]) j++; const f = Math.min(1, Math.max(0, (i - at[j]) / (at[j + 1] - at[j]))); return top.ks[j].k + f * (top.ks[j + 1].k - top.ks[j].k); };
  let off = 0, var_ = 0, moved = 0;
  const rows = [{ position: positions[0], share: 1, now: now[0] ?? null, sure: 0 }], LAGS = [];
  for (let l = -100; l <= 340; l += 20) LAGS.push(l);
  const steps = [], late = [];
  for (let i = 1; i < n; i++) {
    const d = get(`s${i - 1}`);
    if (!d) throw new Error(`Position ${positions[i]} is not in the video: record from the start to the end.`);
    const k = kAt(i - 0.5), known = sum(d, d.moves, m => k * m.picture);
    steps.push({ d, k, left: d.y.map((v, j) => v - known[j]) });
  }
  /** The light's change of a block, with its times of arrival, when it takes `rise` ms. */
  const change = ({ d, k, left }, rise) => {
    const side = sign => LAGS.map(l => d.t.map(v => d.moves.reduce((s, m) => (m.light * sign > 0 ? s + sign * k * shown(v - m.at - l, best.back, best.tau, rise) : s), 0)));
    let fit = null;
    const out = side(1), home = side(-1);
    for (const a of out) for (const b of home) {
      const r = solve(d.drift.map((q, j) => [a[j] + b[j], ...q]), left, none);
      if (!fit || r.rms < fit.rms) fit = { ...r, lags: [LAGS[out.indexOf(a)], LAGS[home.indexOf(b)]] };
    }
    return fit;
  };
  // How long the light takes is the projector's: one for all steps, the least of
  // a parabola through the best and its neighbours.
  const RISES = [0, 50, 100, 150, 200, 250, 300], costs = RISES.map(r => steps.reduce((s, x) => s + change(x, r).rms ** 2, 0));
  const m = costs.indexOf(Math.min(...costs));
  let rise = RISES[m];
  if (m > 0 && m < costs.length - 1) rise += 25 * (costs[m - 1] - costs[m + 1]) / (costs[m - 1] - 2 * costs[m] + costs[m + 1]);
  for (let i = 1; i < n; i++) {
    const fit = change(steps[i - 1], rise);
    late.push(Math.min(...fit.lags));
    off += fit.x[0]; var_ += (2.5 * fit.err[0]) ** 2; moved += Math.abs(fit.x[0]);
    rows.push({ position: positions[i], share: +Math.exp(off).toFixed(4), now: now[i] ?? null, sure: 2 * Math.sqrt(var_ + (moved * spread / 2) ** 2) });
  }
  const worst = Math.max(...rows.map(r => r.sure)), far = Math.max(...rows.map(r => (r.now ? Math.abs(r.share / r.now - 1) : 1))), warn = [];
  if (worst > 0.15) throw new Error(`The levels are only known to within ${Math.round(worst * 100)} %, too rough to use. Keep the phone still, the room dark, and nothing moving in view.`);
  const bad = rows.findIndex((r, i) => i && r.share >= rows[i - 1].share);
  if (bad > 0) throw new Error(`Position ${positions[bad]} came out no darker than ${positions[bad - 1]}: the video is too rough to use.`);
  if (far > 0.05) warn.push('The present levels were well off: use these, then run the test once more for a finer result.');
  // A second iris moves after the first: from the first step whose light comes
  // well later than the others', both ways, one before it is as far as goes in time.
  const usual = median(late), slow = late.findIndex((v, i) => v > usual + 90 && Math.abs(Math.log(rows[i + 1].share / rows[i].share)) > 0.05);
  const limit = slow > n / 3 ? positions[slow] : null;
  return { rows, sure: worst, off: far, late, limit, response: K, back: best.back, tau: best.tau, rise, warn };
}
