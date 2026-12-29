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
    let last = performance.now(), waiting = false;
    await new Promise((ok, no) => {
      const frame = (_, meta) => {
        last = performance.now();
        const t = meta.mediaTime * 1000, n = film.t.length;
        if (!n || t > film.t[n - 1]) {
          ctx.drawImage(video, 0, 0, film.w, film.h);
          const d = ctx.getImageData(0, 0, film.w, film.h).data, px = new Uint8Array(film.w * film.h * 3);
          for (let i = 0, j = 0; i < d.length; i += 4) { px[j++] = d[i]; px[j++] = d[i + 1]; px[j++] = d[i + 2]; }
          film.t.push(t); film.px.push(px);
          if (n === 8) {
            const gap = median(film.t.slice(1).map((x, i) => x - film.t[i]));
            video.playbackRate = Math.min(2, Math.max(0.0625, 0.045 * gap));   // about 45 frames a second shown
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
function regions(film) {
  const { w, h, px } = film, N = w * h, step = Math.max(1, Math.floor(px.length / 240));
  const some = px.filter((_, i) => i % step === 0);
  if (some.length < 30) throw new Error('The video is too short: record about 30 seconds.');
  const range = new Float64Array(N), bright = new Float64Array(N);
  for (let k = 0; k < N; k++) {
    const q = some.map(p => tint(p, 3 * k));
    range[k] = quantile(q, 0.9) - quantile(q, 0.1);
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
export function changes(t, patch) {
  const lo = quantile(patch, 0.1), hi = quantile(patch, 0.9), at = f => lo + f * (hi - lo), out = [];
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
  r.delay = Math.min(1000, Math.max(0, 5 * Math.round(mean(x => x.delay) / 5)));
  r.ramp = RAMPS.reduce((a, b) => (Math.abs(b - mean(x => x.rise)) < Math.abs(a - mean(x => x.rise)) ? b : a));
  if (r.fps < 100) warn.push(`Only ${Math.round(r.fps)} frames a second: slow motion at 240 is more exact.`);
  if (both.length < 2) warn.push(`Only ${r.down ? 'closing' : 'opening'} was measured: a longer video has both.`);
  else if (Math.abs(r.down.delay - r.up.delay) > 25) warn.push('Closing and opening differ by more than 25 ms: this value is between them.');
  if (mean(x => x.delay) < 0) warn.push('The light moves before the picture can: 0 is the least.');
  return r;
}

// ---- the light at each of the projector's steps (vpapi's LightLevels) ----------------

/** The parts of the test in the video: when each starts (video ms), and the
 *  video's speed. `marks`: [[colour, when (s), kind, what], ...]. A change that
 *  is not seen (before the recording, after it, or missed) is placed by the
 *  others: all of them lie on one line of time. */
function parts(seen, marks) {
  const y = marks.map(m => m[1] * 1000), NEAR = 450;
  let best = { n: 0 };
  for (const slow of [1, 8, 4, 2]) {
    for (const s0 of seen) for (let j = 0; j < marks.length; j++) {
      if (marks[j][0] !== s0.low) continue;
      const off = s0.t / slow - y[j], pairs = [];
      let sum = 0, k = 0;
      for (const s of seen) {
        const t = s.t / slow - off;
        while (k < y.length && y[k] < t - NEAR) k++;
        if (k < y.length && Math.abs(y[k] - t) <= NEAR && marks[k][0] === s.low) { pairs.push([s.t, y[k]]); sum += Math.abs(y[k] - t); k++; }
      }
      if (pairs.length > best.n || (pairs.length === best.n && sum < best.sum)) best = { n: pairs.length, sum, slow, pairs };
    }
  }
  if (best.n < 0.5 * marks.length) {
    throw new Error(`Only ${best.n} of the test's ${marks.length} colour changes were recognised in the video (${seen.length} seen): is it of the last level test, with the whole screen in view?`);
  }
  // The changes are drawn up to a third of a second late: the middle of that.
  const off = median(best.pairs.map(([t, w]) => t / best.slow - w));
  const by = new Map(best.pairs.map(([t, w]) => [w, t]));
  return { slow: best.slow, found: best.n, t: y.map(w => by.get(w) ?? (w + off) * best.slow) };
}

/** Each position's share of the full light, from a video of the whole test:
 *  the grey that looked the same with the light full (`gamma`: the display's). */
export function analyseLevels(film, test, gamma) {
  const { marks, positions, shares: now, ref } = test, { w, h, greyAt, tints } = regions(film), grey = [];
  for (let y = 2; y < h - 2; y++) for (let x = 2; x < w - 2; x++) {
    const k = y * w + x;
    if ([-2, -1, 0, 1, 2].every(d => greyAt(k + d) && greyAt(k + d * w))) grey.push(k);
  }
  if (grey.length < 20) throw new Error('The grey was not found. Have the whole screen in view, larger.');
  const code = film.px.map(p => { let s = 0; for (const k of grey) s += p[3 * k] + p[3 * k + 1] + p[3 * k + 2]; return s / grey.length / 3; });
  const seen = changes(film.t, tints), at = parts(seen, marks), end = film.t[film.t.length - 1], details = { seen: seen.length, found: at.found };
  // Read from 0.25 to 0.95 s into each part: the light and the picture stand still.
  const all = marks.map(([, , kind, what], i) => {
    const a = at.t[i] + 250 * at.slow, b = at.t[i] + 950 * at.slow, v = code.filter((_, k) => film.t[k] >= a && film.t[k] <= b);
    const inside = a >= film.t[0] && b <= end && kind !== 'end';
    if (inside && v.length < 5) throw new Error('Too few frames were read: choose the video again, with nothing else running on this device.');
    return { kind, what, t: at.t[i], v: inside ? v.reduce((s, x) => s + x, 0) / v.length : null };
  });
  const read = all.filter(r => r.v !== null);
  details.read = read.map(r => `${r.kind[0]}${r.what}:${r.v.toFixed(1)}`).join(' ');
  try { return { ...levelsOf(read, test, gamma), details }; } catch (err) { err.details = details; throw err; }
}

/** The shares from the camera's reading of each part. */
function levelsOf(read, { positions, shares: now, ref }, gamma) {
  if (!read.some(r => r.kind === 'step')) throw new Error('The steps are not in the video.');
  const first = read.findIndex(r => r.kind === 'step'), last = read.length - 1 - [...read].reverse().findIndex(r => r.kind === 'step');
  // How the camera shows each grey at full light, before and after the steps.
  const curve = list => {
    const by = {};
    const has = new Set(list.filter(r => r.kind === 'grey').map(r => r.what));
    if (has.size < 7 || !has.has(ref)) return null;
    for (const r of list) if (r.kind === 'grey') (by[r.what] ||= []).push(r.v);
    const c = Object.entries(by).map(([g, v]) => [v.reduce((a, b) => a + b) / v.length, Math.log(+g / ref)]).sort((a, b) => a[1] - b[1]);
    if (c.some((p, i) => i && p[0] <= c[i - 1][0] + 0.3)) throw new Error('The greys cannot be told apart in the video: the phone may be adjusting its exposure, or it is too dark or too bright.');
    return { t: list.reduce((s, r) => s + r.t, 0) / list.length, share: v => {
      let i = 1;
      while (i < c.length - 1 && v > c[i][0]) i++;
      const [a, b] = [c[i - 1], c[i]];
      return Math.exp(gamma * (a[1] + (Math.log(v) - Math.log(a[0])) / (Math.log(b[0]) - Math.log(a[0])) * (b[1] - a[1])));
    } };
  };
  let before = curve(read.slice(0, first)), after = curve(read.slice(last + 1));
  const one = !before || !after;
  before ||= after; after ||= before;
  if (!before) throw new Error('Neither the greys at the start nor those at the end are whole in the video: record from the start to the end.');
  const refs = read.filter(r => r.kind === 'grey' && r.what === ref);
  if (refs.some(r => r.v > 247)) throw new Error('The grey is white in the video. Lower the exposure and record again.');
  if (Math.min(...read.map(r => r.v)) < 8) throw new Error('The darkest steps are black in the video. Raise the exposure and record again.');
  const drift = before.share(refs[refs.length - 1].v) / before.share(refs[0].v) - 1;
  if (Math.abs(drift) > 0.08) throw new Error(`The same grey looks ${Math.round(Math.abs(drift) * 100)} % ${drift > 0 ? 'brighter' : 'darker'} at the end: the phone changed its exposure, or the lamp was still warming up. Lock focus and exposure and record again.`);
  const got = positions.map(() => []);
  for (const r of read.slice(first, last + 1)) {
    const f = one ? 0 : Math.min(1, Math.max(0, (r.t - before.t) / (after.t - before.t)));
    got[r.what].push(before.share(r.v) ** (1 - f) * after.share(r.v) ** f);
  }
  const miss = positions.filter((_, i) => i && !got[i].length);
  if (miss.length) throw new Error(`Position ${miss.join(', ')} is not in the video: record from the start to the end.`);
  const full = got[0].length ? got[0][0] : before.share(refs[0].v), rows = positions.map((p, i) => {
    const s = i ? got[i].reduce((a, b) => a + b) / got[i].length / full : 1;
    return { position: p, share: +s.toFixed(4), now: now[i] ?? null, apart: i && got[i].length > 1 ? Math.abs(got[i][0] - got[i][1]) / full / s : 0 };
  });
  const warn = one ? ['Only one of the two sets of greys is in the video, so a drift of the phone or lamp is not corrected.'] : [], bad = rows.findIndex((r, i) => i && r.share >= rows[i - 1].share), apart = Math.max(...rows.map(r => r.apart));
  if (bad > 0) throw new Error(`Position ${rows[bad].position} did not come out darker than ${rows[bad - 1].position}: the video is too noisy. Use a steadier phone and a darker room.`);
  if (apart > 0.05) warn.push(`Down and up differ by up to ${Math.round(apart * 100)} %: the light may not stop at the same place both ways.`);
  return { rows, drift, apart, warn };
}
