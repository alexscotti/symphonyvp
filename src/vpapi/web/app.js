// SPDX-License-Identifier: GPL-2.0-or-later
// SymphonyVP web UI: a client of the box's public API (docs/api.md), nothing more.
// Every setting is drawn from /api/schema; every change applies at once (Undo is
// the safety net); live data comes from /api/live and stops while the tab is hidden.

import { analyseFilm, analyseJump, analyseLevels, JUMP_RAMP, readFilm } from './film.js';

const $ = (s, el = document) => el.querySelector(s);
const el = (tag, attrs = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) e.setAttribute(k, v === true ? '' : v);
  }
  for (const k of kids.flat()) if (k !== null && k !== undefined) e.append(k.nodeType ? k : String(k));
  return e;
};
const SVG = 'http://www.w3.org/2000/svg';
const sv = (tag, attrs = {}) => {
  const e = document.createElementNS(SVG, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  return e;
};

const state = { schema: null, settings: null, status: null, page: 'dashboard', live: null };

async function api(method, path, body) {
  const r = await fetch(path, {
    method, headers: body !== undefined ? { 'Content-Type': 'application/json' } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.error || `${r.status}`);
  return data;
}

function toast(msg) {
  const t = $('#toast');
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { t.hidden = true; }, 3000);
}

function confirmDialog(text, okLabel) {
  return new Promise(resolve => {
    const d = $('#confirm');
    $('#confirm-text').textContent = text;
    $('#confirm-ok').textContent = okLabel;
    d.returnValue = 'cancel';
    d.addEventListener('close', () => resolve(d.returnValue === 'ok'), { once: true });
    d.showModal();
  });
}

const activeProfile = () => state.settings.profiles.find(p => p.id === state.settings.active_profile);

// ---- PQ helpers (the charts' x axis is PQ: even steps in perceived brightness) --
const M1 = 2610 / 16384, M2 = 2523 / 4096 * 128, C1 = 3424 / 4096, C2 = 2413 / 4096 * 32, C3 = 2392 / 4096 * 32;
const pq = nits => { const y = Math.pow(Math.max(nits, 0) / 10000, M1); return Math.pow((C1 + C2 * y) / (1 + C3 * y), M2); };
const nitsOf = e => { const p = Math.pow(Math.max(e, 0), 1 / M2); return 10000 * Math.pow(Math.max(p - C1, 0) / (C2 - C3 * p), 1 / M1); };
const fmtNits = n => n >= 100 ? Math.round(n).toLocaleString() : n >= 10 ? n.toFixed(0) : n >= 1 ? n.toFixed(1) : n.toFixed(2);

// ---- pages ---------------------------------------------------------------------
function showPage() {
  const page = (location.hash || '#dashboard').slice(1);
  state.page = ['dashboard', 'tune', 'profiles', 'setup', 'display', 'light', 'recorder', 'system', 'edid'].includes(page) ? page : 'dashboard';
  for (const s of document.querySelectorAll('.page')) s.hidden = s.id !== `page-${state.page}`;
  for (const a of document.querySelectorAll('nav a')) a.classList.toggle('active', a.dataset.page === (state.page === 'edid' ? 'setup' : state.page));
  if (state.page === 'edid') edEnter();
  render();
}

function render() {
  if (!state.settings || !state.schema) return;
  if (state.page === 'dashboard') renderDashboardStatic();
  if (state.page === 'tune') renderTune();
  if (state.page === 'profiles') renderProfiles();
  if (state.page === 'setup') renderSetup();
  if (state.page === 'system') renderSystem();
  if (state.page === 'display') { loadPattern(); loadOsd(); }
  if (state.page === 'light') { loadTiming(); loadScreen(); }
  if (state.page === 'recorder') { loadRecord(); if (state.replay) drawReplay(state.replay); }
}

// Recorder ---------------------------------------------------------------------------
async function loadRecord() {
  let r;
  try { r = await api('GET', '/api/record'); } catch { return; }
  const kb = Math.round(r.bytes / 1024);
  $('#rec-state').textContent = r.recording
    ? `Recording: ${r.left_s} s left, ${r.frames} frames so far.`
    : (r.frames ? `Last recording: ${r.frames} frames (${kb} KB).`
      : 'No recording yet. Play an HDR or Dolby Vision film, then Record.');
  $('#rec-download').hidden = !r.frames;
  $('#rec-replay').disabled = !r.frames;
  $('#rec-start').disabled = r.recording;
  $('#rec-stop').disabled = !r.recording;
}

async function replay(body) {
  try {
    const r = await fetch('/api/replay', { method: 'POST', body: body || undefined });
    const j = await r.json();
    if (!r.ok) throw new Error(j.error || `replay failed (${r.status})`);
    state.replay = j;
    drawReplay(j);
  } catch (err) { toast(err.message); }
}

function drawReplay(d) {
  const rs = d.recorded_settings || {}, cs = d.current_settings || {};
  const diff = Object.keys(cs).filter(k => String(cs[k]) !== String(rs[k]))
    .map(k => `${k} ${rs[k] ?? '?'} -> ${cs[k]}`);
  kv($('#rep-info'), [
    ['Frames', `${d.frames} (${d.seconds} s)`],
    ['Scene cuts', `recorded ${d.recorded.cuts.length}, current settings ${d.replayed.cuts.length}`],
    ['Settings changed since', d.recorded_settings ? (diff.length ? diff.join(', ') : 'none') : 'unknown (the file has no settings line)'],
  ]);
  $('#rep-legend').hidden = false;
  const svg = $('#rep-chart');
  const w = svg.clientWidth || 700, h = svg.clientHeight || 260;
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
  svg.replaceChildren();
  const T = d.t, tMax = Math.max(T[T.length - 1] || 1, 0.001);
  const all = [...d.recorded.peak, ...d.recorded.smoothed, ...d.replayed.smoothed].filter(v => v > 0);
  const yTop = Math.max(100, ...all);
  const step = [100, 200, 250, 500, 1000, 2000, 2500, 5000].find(s => yTop / s <= 5) || 2000;
  const yMax = Math.ceil(yTop / step) * step;
  const x = t => PAD.l + (t / tMax) * (w - PAD.l - PAD.r);
  const y = v => h - PAD.b - (Math.min(v, yMax) / yMax) * (h - PAD.t - PAD.b - 10);
  const grid = sv('g', { class: 'grid' }), axis = sv('g', { class: 'axis' });
  for (let v = 0; v <= yMax; v += step) {
    grid.append(sv('line', { x1: PAD.l, x2: w - PAD.r, y1: y(v), y2: y(v) }));
    const t = sv('text', { x: PAD.l - 6, y: y(v) + 4, 'text-anchor': 'end' });
    t.textContent = v >= 1000 ? `${v / 1000}k` : `${v}`;
    axis.append(t);
  }
  const tStep = [1, 2, 5, 10, 15, 30, 60].find(s => tMax / s <= 8) || 60;
  for (let t = 0; t <= tMax; t += tStep) {
    const tx = sv('text', { x: x(t), y: h - 6, 'text-anchor': 'middle' });
    tx.textContent = `${t}s`;
    axis.append(tx);
  }
  svg.append(grid, axis);
  const line = (vals, cls) => {
    const pts = vals.map((v, i) => (v == null ? null : `${x(T[i]).toFixed(1)},${y(v).toFixed(1)}`)).filter(Boolean);
    if (pts.length) svg.append(sv('polyline', { class: cls, points: pts.join(' ') }));
  };
  line(d.recorded.peak, 'line-ctx');
  line(d.recorded.smoothed, 'line-1');
  line(d.replayed.smoothed, 'line-2');
  d.recorded.cuts.forEach(t => svg.append(sv('line', { class: 'cut-1', x1: x(t), x2: x(t), y1: PAD.t, y2: PAD.t + 7 })));
  d.replayed.cuts.forEach(t => svg.append(sv('line', { class: 'cut-2', x1: x(t), x2: x(t), y1: PAD.t + 8, y2: PAD.t + 15 })));
  // Hover: a crosshair and the three values at that moment.
  const cross = sv('line', { class: 'cross', y1: PAD.t, y2: h - PAD.b, visibility: 'hidden' });
  svg.append(cross);
  svg.onmousemove = evt => {
    const r = svg.getBoundingClientRect();
    const t = ((evt.clientX - r.left) * (w / r.width) - PAD.l) / (w - PAD.l - PAD.r) * tMax;
    let i = 0;
    while (i < T.length - 1 && T[i + 1] <= t) i++;
    if (t < 0 || t > tMax) { cross.setAttribute('visibility', 'hidden'); return tip(evt, null); }
    cross.setAttribute('x1', x(T[i])); cross.setAttribute('x2', x(T[i]));
    cross.setAttribute('visibility', 'visible');
    const n = v => (v == null ? '-' : `${Math.round(v)} nits`);
    tip(evt, `${T[i].toFixed(2)} s: frame peak ${n(d.recorded.peak[i])}, recorded ${n(d.recorded.smoothed[i])}, current ${n(d.replayed.smoothed[i])}`);
  };
  svg.onmouseleave = evt => { cross.setAttribute('visibility', 'hidden'); tip(evt, null); };
}

// Test patterns (Display page).
async function loadPattern() {
  try { renderPattern(await api('GET', '/api/pattern')); } catch { /* the box is not answering */ }
}

function renderPattern(p) {
  const names = { window: 'Window', field: 'Full field', ramp: 'Grey ramp', bars: 'Colour bars', light_timing: 'Light timing', light_levels: 'Light levels' };
  const on = p && p.kind;
  $('#pat-state').hidden = !on;
  $('#pat-state').textContent = on ? `Showing: ${names[p.kind]}${p.kind === 'window' || p.kind === 'field' ? `, level ${p.level} %` : ''}` +
    `${p.kind === 'window' ? `, ${p.size} % of the screen` : ''} (ends in ${Math.ceil(p.left_s / 60)} min)` : '';
}

async function showPattern(body) {
  try { renderPattern(await api('PUT', '/api/pattern', body)); } catch (err) { toast(err.message); }
}

// Light timing (Projector page): the light_timing pattern, and Light Delay set while it runs.
async function loadTiming() {
  try { renderTiming(await api('GET', '/api/light')); } catch { /* the box is not answering */ }
}

function timingDelay() { return state.ltDelay ?? state.settings.processor.light_delay; }

function renderTiming(lt) {
  if (lt) state.light = lt;
  const t = state.light?.timing, v = timingDelay();
  $('#lt-range').value = v;
  if (state.light?.hold != null || state.levelsOn) loadLevels();
  if (document.activeElement !== $('#lt-delay')) $('#lt-delay').value = v;
  $('#lt-stop').disabled = !t && state.light?.hold == null && !state.levelsOn;
  const box = $('#lt-state');
  box.hidden = !t;
  if (!t) return;
  const words = [], now = state.light.delay_ms;
  if (now != null && now !== state.settings.processor.light_delay) words.push(`At this frame rate the delay is ${now} ms (Projector Picture Delay).`);
  if (state.light.applied == null) words.push('Waiting for the projector: no controller has reported a light level yet.');
  else {
    words.push(`Running. Projector light: ${Math.round(state.light.applied * 100)} %.`);
    if (t.report_ms != null && (now ?? v) < t.report_ms) {
      words.push(`The box hears of each change ${t.report_ms} ms after the projector takes it, so a latency below that has no effect.`);
    }
  }
  if (state.settings.processor.light_mode !== 'on') words.push('Light Modulation is Off in Setup: the latency is used once it is On.');
  words.push(`Ends in ${Math.ceil(t.left_s / 60)} min.`);
  box.textContent = words.join(' ');
}

// One save at a time, the newest value last, however fast the slider moves.
async function setTiming(value) {
  const v = Math.max(-500, Math.min(1000, Math.round(Number(value) / 5) * 5));
  if (!Number.isFinite(v)) return;
  state.ltDelay = v;
  renderTiming();
  if (state.ltSaving) return;
  state.ltSaving = true;
  try {
    let sent;
    do {
      sent = state.ltDelay;
      state.settings = await api('PATCH', '/api/processor', { light_delay: sent });
    } while (state.ltDelay !== sent);
  } catch (err) { toast(err.message); }
  state.ltSaving = false;
  state.ltDelay = null;
  renderTiming();
}

// A browser that starts no video by itself needs a tap for it.
const tapToRead = id => play => {
  const b = $(`${id}-tap`);
  b.hidden = false;
  $(`${id}-msg`).textContent = 'Ready: tap to read the video.';
  b.onclick = () => { b.hidden = true; play(); };
};

// The light timing test measured from a phone's slow motion video of it.
async function measureVideo(file) {
  const show = (id, on) => { $(id).hidden = !on; };
  show('#lv-error', false); show('#lv-result', false); show('#lv-work', true);
  $('#lv-file').disabled = true;
  try {
    const { flips, delay_ms } = await api('GET', '/api/light');
    if (!flips?.length) throw new Error('The box has no test to compare with: press Run the phone test, then record it.');
    const film = await readFilm($('#lv-video'), file, (part, text) => { $('#lv-bar').value = part * 100; $('#lv-msg').textContent = text; }, tapToRead('#lv'));
    const jump = analyseJump(film, flips), rate = flips[0][3] || 60;
    if (jump) { renderJump(jump, rate); return; }
    // not one jump: a light that goes in steps, or one that travels
    const r = analyseFilm(film, flips), own = state.settings.processor.light_delay;
    // the setting is for 60 Hz: what the frame rate makes of it is taken off again
    renderMeasured({ ...r, set: Math.round((r.delay - ((delay_ms ?? own) - own)) / 5) * 5 });
  } catch (err) { $('#lv-error').textContent = err.message; show('#lv-error', true); } finally {
    show('#lv-work', false);
    $('#lv-file').disabled = false;
  }
}

/** The light in one jump: this rate's delay is kept, and with another's gives all rates'. */
function renderJump(r, rate) {
  const runs = { ...timingRuns(), [rate]: r.delay }, both = Object.keys(runs).length > 1, p = state.settings.processor;
  localStorage.setItem('lightRuns', JSON.stringify(runs));
  const { frames, delay } = timingOf(runs, p.light_delay_frames), from = v => `${Math.abs(v)} ms ${v < 0 ? 'before' : 'after'} the colour`;
  kv($('#lv-info'), [['Video', `${Math.round(r.fps)} frames a second read, at ${rate} Hz`], ['Closing', `${from(r.down.mid)} (${r.down.n} seen)`], ['Opening', `${from(r.up.mid)} (${r.up.n} seen)`],
    ['Light Delay at 60 Hz', `${delay} ms`], ['Projector Picture Delay', both ? `${frames} frames` : `${frames || 'not known'}: measure at a second frame rate, 24 and 60 Hz are best`]]);
  $('#lv-chart').closest('.viz-root').hidden = true;
  $('#lv-result').hidden = false;
  const use = $('#lv-use'), j = state.jvc, slack = Math.round(((j?.config?.open_slack_ms || 0) + r.slack) / 5) * 5;
  use.textContent = both ? `Use ${delay} ms and ${frames} frames` : `Use ${delay} ms`;
  use.disabled = false;
  use.onclick = async () => {
    if (!await lightSettings({ light_delay: delay, light_delay_frames: frames, light_ramp: JUMP_RAMP }, 'Set')) return;
    use.disabled = true;
    // Closing from full light later than opening: told to the box's own controller.
    if (j && (j.network !== 'off' || j.kind) && r.slack > 60) await jvcPut({ open_slack_ms: Math.min(2000, slack) }, 'Set');
  };
  renderRuns();
}

function renderMeasured(r) {
  $('#lv-chart').closest('.viz-root').hidden = false;
  const ms = v => `${Math.round(v)} ms`;
  const line = x => x && `the light starts ${ms(Math.abs(x.start))} ${x.start > 0 ? 'after' : 'before'} the colour` +
    (x.smooth ? `, one smooth move of ${ms(x.rise)}` : `, in steps of ${ms(x.rise)}${x.unit ? `, ${ms(x.unit)} apart` : ''}`) +
    ` (${x.n} seen, alike within ${ms(x.spread)}): Light Delay ${ms(x.delay)}`;
  kv($('#lv-info'), [
    ['Video', `${Math.round(r.fps)} frames a second read` + (r.slow > 1.05 ? `, slowed ${r.slow.toFixed(r.slow > 1.9 ? 0 : 1)} times` : '')],
    ['Closing', line(r.down)], ['Opening', line(r.up)],
    ['Light Delay', `${ms(r.delay)} (was ${ms(r.delayThen)} in the video)`], ['Light Ramp', ms(r.ramp)],
    r.warn.length ? ['Note', r.warn.join(' ')] : null].filter(Boolean));
  $('#lv-result').hidden = false;
  const svg = $('#lv-chart'), W = svg.clientWidth || 900, H = 170, x = t => (t + 300) / 3300 * W, y = v => 12 + (1 - v) * (H - 36);
  svg.setAttribute('viewBox', `0 0 ${W} ${H}`);
  const path = c => c && c.map(([t, v], i) => `${i ? 'L' : 'M'}${x(t).toFixed(1)} ${y(v).toFixed(1)}`).join('');
  svg.innerHTML = `<g class="axis">${[0, 1000, 2000].map(t =>
    `<text x="${x(t)}" y="${H - 6}" text-anchor="middle">${t} ms</text>`).join('')}</g>` +
    `<line class="cross" x1="${x(0)}" x2="${x(0)}" y1="8" y2="${H - 22}"/>` +
    (r.down ? `<path class="line-1" d="${path(r.down.curve)}"/>` : '') + (r.up ? `<path class="line-2" d="${path(r.up.curve)}"/>` : '');
  const use = $('#lv-use');
  use.textContent = `Use Light Delay ${r.set} ms and Light Ramp ${r.ramp} ms`;
  use.disabled = false;
  use.onclick = async () => {
    try {
      state.settings = await api('PATCH', '/api/processor', { light_delay: r.set, light_ramp: r.ramp });
      use.disabled = true; toast('Set'); renderTiming();
    } catch (err) { toast(err.message); }
  };
}

// The light at each of the projector's steps, measured from a phone's video.
async function loadLevels() {
  let v; try { v = await api('GET', '/api/light/levels'); } catch { return; }
  const box = $('#ll-state');
  state.levelsOn = v.state === 'lead' || v.state === 'running';
  $('#ll-run').disabled = state.levelsOn;
  box.hidden = !v.state;
  box.textContent = v.state === 'lead' ? (v.lead_s ? `Start recording now: the test begins in ${v.lead_s} s.` : 'Waiting for the projector.') + (v.error ? ` ${v.error}` : '')
    : v.state === 'running' ? `Measuring: ${v.marks.length} of ${v.parts}. Keep recording.`
      : v.state === 'done' ? 'The test is over. Stop recording, then choose the video.' : `The test failed: ${v.error}`;
}

async function measureLevels(file) {
  const show = (id, on) => { $(id).hidden = !on; };
  show('#ll-error', false); show('#ll-delay', false); show('#ll-result', false); show('#ll-work', true);
  $('#ll-file').disabled = true;
  try {
    const test = await api('GET', '/api/light/levels');
    if (test.state !== 'done') throw new Error('The box has no finished level test to compare with: run it to its end while recording.');
    const film = await readFilm($('#ll-video'), file, (part, text) => { $('#ll-bar').value = part * 100; $('#ll-msg').textContent = text; }, tapToRead('#ll'));
    renderLevels(analyseLevels(film, test));
  } catch (err) {
    $('#ll-delay').hidden = err.delay === undefined;
    $('#ll-delay').textContent = `Set Light Delay ${err.delay} ms`;
    $('#ll-delay').onclick = async () => { $('#ll-delay').hidden = true; await setTiming(err.delay); toast('Set'); };
    $('#ll-error').textContent = err.message + (err.details ? ` Details: ${JSON.stringify(err.details)}` : '');
    show('#ll-error', true);
  }
  show('#ll-work', false);
  $('#ll-file').disabled = false;
}

function renderLevels(r) {
  const pct = v => (v == null ? '' : `${(100 * v).toFixed(1)} %`);
  $('#ll-table').replaceChildren(el('tr', {}, ...['Position', 'Measured', 'In use', 'Difference'].map(h => el('th', {}, h))),
    ...r.rows.map(x => el('tr', {}, el('td', {}, String(x.position)), el('td', {}, pct(x.share)), el('td', {}, pct(x.now)),
      el('td', {}, x.now == null ? '' : `${x.share >= x.now ? '+' : '\u2212'}${Math.abs(100 * (x.share / x.now - 1)).toFixed(1)} %`))));
  $('#ll-note').textContent = `Known to within about ${(100 * r.sure).toFixed(1)} %; the largest difference is ${(100 * r.off).toFixed(1)} %. ${r.warn.join(' ')}`
    + (r.limit == null ? '' : ` A second iris was seen past ${r.limit}: it is used for a black picture only.`);
  const use = $('#ll-use');
  use.disabled = false;
  use.onclick = async () => {
    use.disabled = true;
    try {
      let lt = await api('PUT', '/api/light/table', { shares: r.rows.map(x => x.share), ...(r.limit == null ? {} : { fast_limit: r.limit }) });
      for (let i = 0; i < 20 && !lt.table?.taken; i++) { await new Promise(ok => setTimeout(ok, 1000)); lt = await api('GET', '/api/light'); }
      toast(lt.table?.taken ? 'The controller has taken the new levels' : 'The controller has not taken the levels: is it running and up to date?');
      use.disabled = !!lt.table?.taken;
    } catch (err) { toast(err.message); use.disabled = false; }
  };
  $('#ll-result').hidden = false;
}

// On-screen messages (Display page): the box's areas and what they show.
const OSD_WORDS = {
  anchor: ['Position', { 'top-left': 'Top left', top: 'Top', 'top-right': 'Top right', left: 'Left', center: 'Centre',
    right: 'Right', 'bottom-left': 'Bottom left', bottom: 'Bottom', 'bottom-right': 'Bottom right' }],
  within: ['Inside', { picture: 'The picture (out of its black bars)', screen: 'The whole screen' }],
  x: ['Across from the edge (%)', 0, 50, 0.5], y: ['Down/up from the edge (%)', 0, 50, 0.5],
  width: ['Width (% of the picture; 0: the text\'s)', 0, 100, 1], lines: ['Lines at most', 1, 10, 1],
  font_size: ['Text size (px on 1080 lines)', 12, 160, 1], align: ['Text alignment', { left: 'Left', center: 'Centre', right: 'Right' }],
  text_color: ['Text colour'], background: ['Background colour'], opacity: ['Background opacity (%)', 0, 100, 5],
  padding: ['Padding (px)', 0, 80, 1], radius: ['Corner radius (px)', 0, 80, 1],
  seconds: ['Seconds on screen (0: until cleared)', 0, 3600, 0.5],
};

async function loadOsd() {
  try { renderOsd(await api('GET', '/api/osd')); } catch { /* the box is not answering */ }
}

function renderOsd(v) {
  state.osd = v;
  const sel = $('#osd-area'), want = state.osdArea && v.areas.some(a => a.name === state.osdArea) ? state.osdArea : v.areas[0]?.name;
  state.osdArea = want;
  if (document.activeElement?.closest('#osd-fields') || document.activeElement === sel) { renderOsdState(v); return; }
  sel.replaceChildren(...v.areas.map(a => el('option', { value: a.name, selected: a.name === want }, a.name)));
  const area = v.areas.find(a => a.name === want);
  $('#osd-fields').replaceChildren(...(area ? Object.entries(OSD_WORDS).map(([k, w]) => {
    let input;
    if (typeof w[1] === 'object') {
      input = el('select', {}, ...Object.entries(w[1]).map(([val, lab]) => el('option', { value: val, selected: area[k] === val }, lab)));
    } else if (w.length === 1) {
      input = el('input', { type: 'color', value: area[k] });
    } else {
      input = el('input', { type: 'number', min: w[1], max: w[2], step: w[3], value: area[k] });
    }
    input.addEventListener('change', () => setOsdArea(want, { [k]: input.type === 'number' ? Number(input.value) : input.value }));
    return el('label', { class: 'field' }, el('span', {}, w[0]), input);
  }) : []));
  $('#osd-delete').disabled = $('#osd-show').disabled = !area;
  $('#osd-none').hidden = !!area;
  $('#osd-area').closest('.field').hidden = !area;
  renderOsdState(v);
}

function renderOsdState(v) {
  const on = Object.entries(v.showing || {});
  $('#osd-state').hidden = !on.length;
  $('#osd-state').textContent = on.map(([n, m]) =>
    `Showing in ${n}: "${m.text}"${m.left_s == null ? ' (until cleared)' : ` (${Math.ceil(m.left_s)} s)`}`).join('; ');
}

async function setOsdArea(name, body) {
  try { renderOsd(await api('PUT', `/api/osd/areas/${encodeURIComponent(name)}`, body)); } catch (err) { toast(err.message); loadOsd(); }
}

function profileSelect(sel) {
  sel.replaceChildren(...state.settings.profiles.map(p =>
    el('option', { value: p.id, selected: p.id === state.settings.active_profile }, p.name)));
}

async function setActive(id) {
  state.settings = await api('POST', '/api/active', { id });
  render();
}

// Bypass and Compare: shown in the header on every page while active (W5).
function renderTags() {
  const s = state.status || {};
  const tags = [];
  if (s.compare_s > 0) tags.push(`COMPARE: BYPASS ${Math.ceil(s.compare_s)} s`);
  else if (s.processing === 'bypass') tags.push('BYPASS');
  $('#header-tags').replaceChildren(...tags.map(t => el('span', { class: 'tag' }, t)));
  const b = $('#dash-compare');
  if (b) b.textContent = s.compare_s > 0 ? `End compare (${Math.ceil(s.compare_s)} s)` : 'Compare';
}

async function compare() {
  const on = (state.status?.compare_s || 0) > 0;
  try {
    const v = await api('POST', '/api/compare', { seconds: on ? 0 : 30 });
    state.status = { ...(state.status || {}), ...v };
    renderTags();
  } catch (err) { toast(err.message); }
}

// Dashboard ---------------------------------------------------------------------
function renderDashboardStatic() {
  profileSelect($('#dash-profile'));
  const ps = $('#dash-processing');
  if (document.activeElement !== ps) ps.value = state.settings.processor.processing || 'on';
  renderLive();
}

function kv(dl, rows) {
  dl.replaceChildren(...rows.flatMap(([k, v]) => [el('dt', {}, k), el('dd', {}, v ?? 'unknown')]));
}

// The part of the frame the brightness is measured in, and the bars found.
// GET /api/status `scaler`: the setting, and what the GPU scaler is doing
function scalerText(sc) {
  if (!sc) return null;
  if (sc.setting !== 'gpu') return 'Hardware';
  if (sc.lookahead_short) return 'Hardware (GPU needs a Look-ahead of 150 ms or 4 frames at least)';
  if (sc.daemon === false) return 'GPU: its service is not running (resized by the chip)';
  if (sc.given === undefined) return 'GPU';
  const ms = sc.shown ? `, ${sc.mean_ms} ms a frame` : '';
  const late = sc.late ? `, ${sc.late} late` : '';
  return `GPU: ${sc.shown} frames shown from it${ms}${late}; the newest: ${sc.last}`;
}

// The source: a player that follows the box (paired) by its own name, any
// other by what its SPD InfoFrame says.
function sourceText(src) {
  if (!src) return null;
  if (src.paired) return `${src.player || src.product || 'a player'}, paired`;
  return [src.vendor, src.product].filter(Boolean).join(' ') || null;
}

function measuredText(m) {
  if (!m) return null;
  const b = m.bars || {};
  const found = [['top', b.top], ['bottom', b.bottom], ['left', b.left], ['right', b.right]].filter(([, v]) => v > 0);
  return `${m.width}x${m.height}` + (found.length ? ` (bars: ${found.map(([k, v]) => `${k} ${v}`).join(', ')})` : ' (no bars)');
}

function renderLive() {
  const s = state.status;
  $('#save-notice').hidden = !s?.save_error;
  $('#save-notice').textContent = s?.save_error || '';
  if (!s || state.page !== 'dashboard') return;
  const i = s.input;
  kv($('#input-info'), i.present ? [
    ['HDR format', i.lldv ? `Dolby Vision low latency${i.lldv_target_nits ? ` (mapped to ${i.lldv_target_nits} nits by the source)` : ''}`
                          : i.dolby_vision ? 'Dolby Vision' : i.eotf === 'PQ' ? (i.hdr10plus ? 'HDR10+' : 'HDR10') : (i.eotf ?? '?')],
    ['Signal', `${i.width}x${i.height} ${i.rate ?? '?'} Hz`],
    ['Format', `${i.colour_format ?? '?'}, ${i.depth ?? '?'}-bit`],
    ['Measured', measuredText(s.measured)],
    ...(sourceText(i.source) ? [['Source', sourceText(i.source)]] : []),
  ] : [['Signal', 'none']]);
  const o = s.output;
  // an HDR10 output is PQ: Display Gamma is for the SDR outputs
  const direct = ['dolby_vision', 'hdr10plus', 'as_input'].includes(s.source_direct);     // sent on as it came
  const g = direct ? null : activeProfile()?.output_mode === 'hdr10' ? 'HDR10 (PQ)'
    : { '2.2': 'gamma 2.2', '2.4': 'gamma 2.4', bt1886: 'BT.1886' }[activeProfile()?.display_gamma];
  const la = s.lookahead || {};
  kv($('#output-info'), [['Mode', o.mode], ['Format', o.colour_format ? `${o.colour_format}, ${o.depth}-bit` : null],
    ['Audio', audioText(s.audio)],
    ['Look-ahead', la.frames ? `${la.ms} ms (${la.frames} frames at this rate)` +
      (s.engine?.lookahead_active ? '' : '; not yet in use (frames are not measured at capture)')
      : la.sdr_low_latency ? 'off (Auto Low Latency)' : 'off'],
    ['Scaler', scalerText(s.scaler)],
    ['Signal', o.signal], ['For a display set to', g ? `${g}, ${activeProfile().display_peak} nits` : null]]);
  $('#no-signal').hidden = i.present;
  $('#engine-off').hidden = s.engine_running || !i.present;
  const e = s.engine;
  const tiles = e ? [
    ['Measured peak', `${fmtNits(e.smoothed_peak_nits)} nits`],
    ['Frame peak', `${fmtNits(e.frame_peak_nits)} nits`],
    ['Frame average', `${fmtNits(e.frame_avg_nits)} nits`],
    ['Display white', `${fmtNits(e.display_peak)} nits`],
    ['Frames', `${e.fps.toFixed(1)}/s, ${e.lost} lost`],
  ] : [];
  $('#now-tiles').replaceChildren(...tiles.map(([l, v]) => el('div', { class: 'tile' }, el('div', { class: 'v' }, v), el('div', { class: 'l' }, l))));
  drawCharts(e);
}

const PAD = { l: 44, r: 10, t: 8, b: 22 };
const NIT_TICKS = [0.1, 1, 10, 100, 1000, 10000];

function frame(svg, yTicks, yFmt) {
  const w = svg.clientWidth || 600, h = svg.clientHeight || 170;
  svg.setAttribute('viewBox', `0 0 ${w} ${h}`);
  svg.replaceChildren();
  const x = e => PAD.l + e * (w - PAD.l - PAD.r);
  const y = v => h - PAD.b - v * (h - PAD.t - PAD.b);
  const grid = sv('g', { class: 'grid' }), axis = sv('g', { class: 'axis' });
  for (const n of NIT_TICKS) {
    const X = x(pq(n));
    grid.append(sv('line', { x1: X, x2: X, y1: PAD.t, y2: h - PAD.b }));
    const t = sv('text', { x: X, y: h - 6, 'text-anchor': 'middle' });
    t.textContent = n >= 1000 ? `${n / 1000}k` : `${n}`;
    axis.append(t);
  }
  const unit = sv('text', { x: 2, y: h - 6, 'text-anchor': 'start' });
  unit.textContent = 'nits';
  axis.append(unit);
  for (const v of yTicks) {
    grid.append(sv('line', { x1: PAD.l, x2: w - PAD.r, y1: y(v), y2: y(v) }));
    const t = sv('text', { x: PAD.l - 6, y: y(v) + 4, 'text-anchor': 'end' });
    t.textContent = yFmt(v);
    axis.append(t);
  }
  svg.append(grid, axis);
  return { w, h, x, y };
}

function tip(evt, text) {
  const t = $('#chart-tip');
  if (!text) { t.hidden = true; return; }
  t.textContent = text;
  t.hidden = false;
  t.style.left = `${evt.clientX + 12}px`;
  t.style.top = `${evt.clientY + 12}px`;
}

function drawCharts(e) {
  const hs = $('#hist-chart'), cs = $('#curve-chart');
  if (!e) { hs.replaceChildren(); cs.replaceChildren(); $('#curve-table').replaceChildren(); return; }
  // Histogram: share of pixels per PQ bin. Bin 0 (black, incl. letterbox bars)
  // is left out of the scale so it does not flatten everything else.
  const hist = e.hist, total = hist.reduce((a, b) => a + b, 0) || 1;
  const share = hist.map(n => n / total);
  const top = Math.max(0.001, ...share.slice(1));
  const yMax = Math.ceil(top * 100 / 2) * 2 / 100;
  const pct = v => `${(v * yMax * 100).toFixed(yMax * 100 < 10 ? 1 : 0)}%`;
  const f = frame(hs, [0, 0.5, 1], pct);
  const bw = (f.x(1) - f.x(0)) / hist.length;
  const g = sv('g');
  share.forEach((v, i) => {
    if (i === 0 || v <= 0) return;
    const h = Math.max(1, (Math.min(v, yMax) / yMax) * (f.h - PAD.t - PAD.b));
    g.append(sv('rect', { class: 'bar', x: f.x(i / hist.length) + 0.5, y: f.h - PAD.b - h,
      width: Math.max(1, bw - 1), height: h, rx: Math.min(2, bw / 3) }));
  });
  hs.append(g);
  hs.onmousemove = evt => {
    const r = hs.getBoundingClientRect();
    const fx = (evt.clientX - r.left - PAD.l) / (r.width - PAD.l - PAD.r);
    const i = Math.floor(fx * hist.length);
    if (i < 0 || i >= hist.length) return tip(evt, null);
    tip(evt, `${fmtNits(nitsOf(i / 128))}-${fmtNits(nitsOf((i + 1) / 128))} nits: ${(share[i] * 100).toFixed(2)}% of pixels${i === 0 ? ' (black)' : ''}`);
  };
  hs.onmouseleave = evt => tip(evt, null);

  // Curve: output as a share of display white, for each LUT input point.
  const xs = e.lut_in_nits, ys = e.lut_out;
  const c = frame(cs, [0, 0.5, 1], v => `${v * 100}%`);
  let d = '';
  xs.forEach((n, i) => { if (n > 0) d += `${d ? 'L' : 'M'}${c.x(pq(n)).toFixed(1)},${c.y(ys[i]).toFixed(1)}`; });
  cs.append(sv('path', { class: 'curve', d }));
  const cross = sv('line', { class: 'cross', y1: PAD.t, y2: c.h - PAD.b, visibility: 'hidden' });
  const dot = sv('circle', { class: 'dot', r: 4, visibility: 'hidden' });
  cs.append(cross, dot);
  cs.onmousemove = evt => {
    const r = cs.getBoundingClientRect();
    const fx = (evt.clientX - r.left - PAD.l) / (r.width - PAD.l - PAD.r);
    if (fx < 0 || fx > 1) { cross.setAttribute('visibility', 'hidden'); dot.setAttribute('visibility', 'hidden'); return tip(evt, null); }
    const n = nitsOf(fx);
    let j = xs.findIndex(v => v >= n);
    if (j < 1) j = 1;
    const t = (n - xs[j - 1]) / (xs[j] - xs[j - 1] || 1);
    const out = ys[j - 1] + (ys[j] - ys[j - 1]) * Math.min(1, Math.max(0, t));
    cross.setAttribute('x1', c.x(fx)); cross.setAttribute('x2', c.x(fx));
    dot.setAttribute('cx', c.x(fx)); dot.setAttribute('cy', c.y(out));
    cross.setAttribute('visibility', 'visible'); dot.setAttribute('visibility', 'visible');
    tip(evt, `${fmtNits(n)} nits in: ${(out * 100).toFixed(1)}% of white (${fmtNits(out * e.display_peak)} nits)`);
  };
  cs.onmouseleave = evt => { cross.setAttribute('visibility', 'hidden'); dot.setAttribute('visibility', 'hidden'); tip(evt, null); };

  if ($('#curve-table').closest('details').open) {
    const rows = [0.1, 1, 10, 50, 100, 200, 400, 1000, 2000, 4000, 10000].map(n => {
      let j = xs.findIndex(v => v >= n); if (j < 1) j = 1;
      const t = (n - xs[j - 1]) / (xs[j] - xs[j - 1] || 1);
      const out = ys[j - 1] + (ys[j] - ys[j - 1]) * Math.min(1, Math.max(0, t));
      return el('tr', {}, el('td', {}, fmtNits(n)), el('td', {}, `${(out * 100).toFixed(1)}%`), el('td', {}, fmtNits(out * e.display_peak)));
    });
    $('#curve-table').replaceChildren(el('tr', {}, el('th', {}, 'Input nits'), el('th', {}, 'Output % of white'), el('th', {}, 'Output nits')), ...rows);
  }
}

// Tune ------------------------------------------------------------------------------
function visible(entry, p) {
  return !entry.when || Object.entries(entry.when).every(([k, v]) => (Array.isArray(v) ? v.includes(p[k]) : p[k] === v));
}

function control(entry, value, onchange) {
  if (entry.type === 'choice') {
    const s = el('select', { onchange: () => onchange(entry.choices[s.selectedIndex][0]) },
      entry.choices.map(([v, l]) => el('option', { selected: v === value }, l + (entry.unit && /^[\d.,]+$/.test(l) ? ` ${entry.unit}` : ''))));
    return s;
  }
  if (entry.type === 'number') {
    // Entries with stops (e.g. display peak) span a wide range: the slider is
    // logarithmic there, so every part of the range gets the same travel.
    const log = !!entry.stops && entry.min > 0;
    const toPos = v => log ? Math.log(v / entry.min) / Math.log(entry.max / entry.min) * 1000 : v;
    const fromPos = x => {
      if (!log) return Number(x);
      const v = entry.min * Math.pow(entry.max / entry.min, x / 1000);
      const st = entry.step || 1;
      return Math.round(v / st) * st;
    };
    const label = v => `${v}${entry.unit ? ' ' + entry.unit : ''}`;
    const out = el('output', {}, label(value));
    const r = log ? el('input', { type: 'range', min: 0, max: 1000, step: 1, value: toPos(value) })
                  : el('input', { type: 'range', min: entry.min, max: entry.max, step: entry.step || 1, value });
    let timer;
    r.addEventListener('input', () => {
      const v = fromPos(r.value);
      out.textContent = label(v);
      clearTimeout(timer);
      timer = setTimeout(() => onchange(v), 120);   // live, without flooding
    });
    return el('div', { class: 'slider' }, r, out);
  }
  return el('input', { value, maxlength: entry.max_length, onchange: e => onchange(e.target.value) });
}

function renderTune() {
  const p = activeProfile();
  $('#tune-name').textContent = p.name;
  $('#tune-undo').disabled = !state.settings.can_undo;
  const form = $('#tune-form');
  const kids = [];
  for (const group of state.schema.groups) {
    const entries = state.schema.profile.filter(e => e.group === group && visible(e, p));
    if (!entries.length) continue;
    kids.push(el('div', { class: 'group-title' }, group));
    for (const e of entries) {
      kids.push(el('label', { class: 'field' }, el('span', {}, e.label),
        control(e, p[e.key], async v => {
          try {
            state.settings = await api('PATCH', `/api/profiles/${p.id}`, { [e.key]: v });
            if (state.whenProfile.has(e.key)) renderTune(); else $('#tune-undo').disabled = !state.settings.can_undo;
          } catch (err) { toast(err.message); renderTune(); }
        }),
        e.help ? el('span', { class: 'help' }, e.help) : null));
    }
  }
  form.replaceChildren(...kids);
}

async function undo() {
  try { state.settings = await api('POST', '/api/undo', {}); render(); toast('Undone'); }
  catch (err) { toast(err.message); }
}

// Profiles --------------------------------------------------------------------------
function renderProfiles() {
  $('#prof-undo').disabled = !state.settings.can_undo;
  const ps = state.settings.profiles;
  $('#prof-list').replaceChildren(...ps.map((p, i) => {
    const active = p.id === state.settings.active_profile;
    const name = el('input', { class: 'name', value: p.name, maxlength: 40, 'aria-label': 'Profile name',
      onchange: async e => { try { state.settings = await api('PATCH', `/api/profiles/${p.id}`, { name: e.target.value }); render(); } catch (err) { toast(err.message); render(); } } });
    return el('li', {}, name,
      active ? el('span', { class: 'badge' }, 'Active') : el('button', { class: 'btn', onclick: () => setActive(p.id) }, 'Use'),
      el('button', { class: 'btn', disabled: i === 0, 'aria-label': 'Move up', onclick: () => move(i, -1) }, '↑'),
      el('button', { class: 'btn', disabled: i === ps.length - 1, 'aria-label': 'Move down', onclick: () => move(i, 1) }, '↓'),
      el('button', { class: 'btn', onclick: () => copyProfile(p) }, 'Copy'),
      ps.length > 1 ? el('button', { class: 'btn danger', onclick: () => deleteProfile(p) }, 'Delete') : null);
  }));
}

async function move(i, d) {
  const ids = state.settings.profiles.map(p => p.id);
  [ids[i], ids[i + d]] = [ids[i + d], ids[i]];
  state.settings = await api('POST', '/api/profiles/order', { ids });
  renderProfiles();
}

async function copyProfile(p) {
  // a name is 40 characters at most: a long one is cut so " copy" still fits
  try { state.settings = await api('POST', '/api/profiles', { copy_from: p.id, name: `${p.name.slice(0, 35).trim()} copy` }); }
  catch (err) { toast(err.message); }
  renderProfiles();
}

async function deleteProfile(p) {
  const active = p.id === state.settings.active_profile;
  if (!await confirmDialog(`Delete the profile "${p.name}"? Its settings are lost.` +
    (active ? ' It is the active profile: the first remaining one takes over.' : ''), 'Delete')) return;
  try { state.settings = await api('DELETE', `/api/profiles/${p.id}`); render(); } catch (err) { toast(err.message); }
}

// System: the box itself (version, maintenance, software) -----------------------------
function renderSystem() {
  const s = state.status;
  kv($('#sys-info'), [['Version', s?.version], ['API', s ? `v${s.api_version}` : null], ['Address', location.host]]);
  renderUpdate();
}

// Setup: the processor settings, for every profile ------------------------------------
function renderSetup() {
  renderEdid();
  renderScreen();
  renderRemote();
}

// The input EDID: its settings come from the schema (processor entries, group INPUT).
async function loadEdid() {
  try { state.edid = await api('GET', '/api/edid'); } catch { state.edid = null; }
  if (state.page === 'setup') renderEdid();
}

function edidModes(s) {
  return s.modes.filter(m => /p$/.test(m.mode)).slice(0, 6)
    .map(m => `${m.mode} ${m.rates.map(r => Math.round(r * 100) / 100).join('/')}`).join(', ');
}

function renderEdid() {
  const proc = state.settings.processor;
  const form = $('#edid-form');
  if (!form.contains(document.activeElement)) {
    form.replaceChildren(...state.schema.processor.filter(e => e.group === 'INPUT' && visible(e, proc)).map(e =>
      el('label', { class: 'field' }, el('span', {}, e.label),
        control(e, proc[e.key], async v => {
          try {
            state.settings = await api('PATCH', '/api/processor', { [e.key]: v });
            if (state.whenProc.has(e.key)) document.activeElement?.blur();   // others follow it: redraw
            render(); loadEdid();
          }
          catch (err) { toast(err.message); }
        }),
        e.help ? el('div', { class: 'help' }, e.help) : null)));
  }
  const x = state.edid;
  const note = $('#edid-note');
  note.hidden = !x?.note; note.textContent = x?.note || '';
  const cols = [['Display', x?.display], ['Input (sent to the source)', x?.advertised]];
  if (proc.edid_mode === 'custom' || x?.custom) cols.push(['Custom (uploaded)', x?.custom]);
  const rows = [
    ['Name', s => s.name || s.manufacturer],
    ['Video', edidModes],
    ['HDR', s => s.hdr.join(', ')],
    ['BT.2020', s => (s.bt2020 ? 'yes' : 'no')],
    ['YCbCr', s => s.ycbcr.join(', ') || 'RGB only'],
    ['Max TMDS', s => (s.max_tmds_mhz ? `${s.max_tmds_mhz} MHz` : '')],
  ];
  const t = $('#edid-table');
  t.replaceChildren(
    el('tr', {}, el('th', {}, ''), ...cols.map(([h]) => el('th', {}, h))),
    ...rows.map(([label, f]) => el('tr', {}, el('th', {}, label),
      ...cols.map(([, s]) => el('td', {}, !s ? (label === 'Name' ? 'none' : '') : s.valid ? f(s) : s.error)))));
  $('#edid-dl-display').hidden = !x?.display;
  // The custom EDID's controls belong to the Custom choice.
  $('#edid-upload-btn').hidden = proc.edid_mode !== 'custom';
  $('#edid-remove').hidden = proc.edid_mode !== 'custom' || !x?.custom;
}

// The processor settings of one group, drawn from the schema.
function procForm(el_, group) {
  const proc = state.settings.processor;
  if (el_.contains(document.activeElement)) return;
  el_.replaceChildren(...state.schema.processor.filter(e => e.group === group && visible(e, proc)).map(e =>
    el('label', { class: 'field' }, el('span', {}, e.label),
      control(e, proc[e.key], async v => {
        try {
          state.settings = await api('PATCH', '/api/processor', { [e.key]: v });
          if (state.whenProc.has(e.key)) document.activeElement?.blur();     // others follow it: redraw
          render(); loadScreen();
        }
        catch (err) { toast(err.message); }
      }),
      e.help ? el('div', { class: 'help' }, e.help) : null)));
}

// The sound as the box carries it now (status.audio).
const AUDIO_KIND = { pcm: 'PCM', ac3: 'Dolby Digital', eac3: 'Dolby Digital Plus', dts: 'DTS', dtshd: 'DTS-HD', truehd: 'Dolby TrueHD' };
function audioText(a) {
  if (!a) return null;
  if (a.setting === 'off' || a.state === 'off') return 'off' + avrText(a.avr);
  if (a.state === 'not_running') return 'the audio service is not running';
  if (a.state === 'no_input') return 'no sound at the input';
  const what = `${AUDIO_KIND[a.kind] ?? a.kind}, ${a.rate / 1000} kHz` + (a.kind === 'pcm' ? `, ${a.channels} channels` : '');
  // the display's own delay, as its EDID says it: in the sound's or not (Add the Display's Delay)
  const disp = a.display_ms ? `, the display: ${a.display_ms} ms${a.display_added ? '' : ', not added'}` : '';
  return a.state === 'running' ? `${what}, ${a.delay_ms} ms late (the picture: ${a.picture_ms} ms${disp})` : `${what}, starting`;
}

// The delay told to the AVR (status.audio.avr), when the box is after it.
function avrText(v) {
  if (!v || v.method === 'off') return '';
  const by = v.method === 'edid' ? 'EDID' : 'CEC';
  if (v.state === 'active') {
    const asked = v.method !== 'cec' ? '' : v.requests ? ', and it asks for it' : '; no AVR has asked for it yet';
    return `; the AVR is told ${v.ms} ms (${by})${asked}`;
  }
  return '; the AVR is not told the delay: ' + ({
    tv_present: 'your TV has CEC on and answers the AVR instead of the box. Use EDID, or set the AVR by hand',
    no_cec: "the box's CEC cannot be used",
    no_room: 'it does not fit in this EDID',
    strict: 'Input EDID is strict',
  }[v.state] ?? 'starting');
}

async function loadScreen() {
  try { state.screen = await api('GET', '/api/screen'); } catch { state.screen = null; }
  try { state.light = await api('GET', '/api/light'); } catch { state.light = null; }
  try { state.jvc = await api('GET', '/api/light/projector'); } catch { state.jvc = null; }
  if (state.page === 'setup' || state.page === 'light') renderScreen();
  if (state.page === 'light') renderLight();
}

// The Projector page: the steps, in order, and what is still to do.
function lightClass() { return state.jvc?.class || state.light?.device || null; }

function renderLight() {
  const j = state.jvc, lt = state.light, p = state.settings.processor, other = lt && !lt.controller && lt.device;
  const now = { none: 'Not in use', silent: 'No projector answers', standby: 'The projector is not on', ready: 'Ready: connects when the light is wanted',
    driving: 'Drives the light', holding: 'Holds the light for the level test' };
  const net = j && j.network !== 'off', used = net || j?.kind === 'serial';
  $('#lj').hidden = !j;
  $('#lj-off').hidden = !net;
  $('#lj-pw').placeholder = j?.has_password ? 'set (type a new one, or a space for none)' : 'none';
  if (j) {
    kv($('#lj-info'), [['Now', used ? (now[j.state] || j.state) + (j.note ? ` (${j.note})` : '') : other ? 'Another controller sets the light' : 'Not connected'],
      ...(used && j.model ? [['Projector', `${j.preset?.name || j.model}${j.port ? ` at ${j.port}` : ''}`]] : []),
      ...(net && j.mac ? [['Followed', 'by its hardware address: found again when its address changes']] : [])]);
  }
  const cls = lightClass(), on = p.light_mode === 'on', runs = timingRuns(), rates = Object.keys(runs);
  const table = j?.calibrated || (other && lt.applied != null);
  $('#pl-laser').hidden = cls === 'iris';
  $('#pl-use-iris').hidden = cls === 'laser';
  $('#pl-use-laser').hidden = cls === 'iris';
  $('#pl-preset').hidden = !(used && j.preset);
  if (used && j.preset) {
    $('#pl-preset-text').textContent = `Measured on a ${j.preset.name}: the light at each step, its limits and its timing. A good start, and you can stop here; ` +
      'steps 3 and 4 measure your own, which differs a little.';
  }
  const suits = on && (cls === 'laser' || p.light_dark <= 60) && (p.lookahead_unit === 'frames' ? p.lookahead >= 12 : false);
  const tick = (ok, yes, no) => (ok ? `\u2713 ${yes}` : no);
  kv($('#pl-steps'), [
    ['1. Connect', tick(used && !['silent', 'none'].includes(j.state), 'Projector chosen', '') || tick(other, `Another controller sets the ${lt?.device || 'light'}`, 'To do')],
    ['2. Settings', tick(suits, 'Set', on ? 'On, with settings of your own' : 'To do')],
    ['3. Light at each step', tick(table, 'Known', 'To do')],
    ['4. Timing', tick(p.light_delay_frames > 0, `Light Delay ${p.light_delay} ms at 60 Hz, picture ${p.light_delay_frames} frames late`,
      rates.length === 1 ? `Measured at ${rates[0]} Hz; one more rate to do` : 'To do')],
  ]);
  renderRuns();
}

async function jvcFind(address) {
  const msg = $('#lj-msg'), pw = $('#lj-pw').value, body = {};
  if (address) body.address = address;
  if (pw) body.password = pw.trim();
  $('#lj-find').disabled = $('#lj-try').disabled = true;
  msg.hidden = false; msg.textContent = 'Looking for projectors. This takes up to 20 seconds.';
  try {
    const { found, error } = await api('POST', '/api/light/projector/find', body);
    msg.textContent = error || (found.length ? (found.length > 1 ? 'Choose the one this box is connected to.' : 'Is this yours?')
      : 'No JVC projector was found on this network. Is it plugged in, on the same network as the box, and is its network control on?');
    $('#lj-found').replaceChildren(...(found.length ? [el('tr', {}, ...['Projector', 'Address', 'State', ''].map(h => el('th', {}, h)))] : []),
      ...found.map(x => el('tr', {}, el('td', {}, x.name || x.model || 'JVC'), el('td', {}, x.address),
        el('td', {}, x.error || (x.power ? `On${x.class ? `, ${x.class}` : ''}` : 'In standby')),
        el('td', {}, el('button', { class: 'btn primary', onclick: () => jvcUse(x, address, pw) }, 'Use this one')))));
  } catch (err) { msg.textContent = err.message; }
  $('#lj-find').disabled = $('#lj-try').disabled = false;
}

// Found on the LAN: followed by its MAC address. An address given by hand stays.
async function jvcUse(x, address, pw) {
  const body = address ? { network: address, mac: '' } : { network: 'auto', mac: x.mac || '' };
  if (pw) body.password = pw.trim();
  if (await jvcPut(body, 'This projector is used')) {
    $('#lj-found').replaceChildren(); $('#lj-msg').hidden = true; $('#lj-pw').value = '';
  }
}

async function jvcPut(body, said) {
  try { state.jvc = await api('PUT', '/api/light/projector', body); toast(said); } catch (err) { toast(err.message); return false; }
  loadScreen();
  return true;
}

async function lightSettings(body, said) {
  try { state.settings = await api('PATCH', '/api/processor', body); toast(said); } catch (err) { toast(err.message); return false; }
  render(); loadScreen();
  return true;
}

const LIGHT_START = { light_mode: 'on', light_deep: 'on', light_ramp: 50, lookahead_unit: 'frames', lookahead: 24 };

async function useLaser() {
  const lo = Number($('#pl-lo').value), hi = Number($('#pl-hi').value);
  if ($('#pl-lo').value === '' || $('#pl-hi').value === '' || !(lo < hi)) return toast('Give the lowest and the highest value of its laser setting first.');
  if (await jvcPut({ class: 'laser', range: [lo, hi] }, 'Set')) lightSettings({ ...LIGHT_START, light_speed: 'slow', light_dark: 100 }, 'Set for a laser');
}

// The timing measured at each frame rate, kept in this browser until both are there.
function timingRuns() { try { return JSON.parse(localStorage.getItem('lightRuns') || '{}'); } catch { return {}; } }

/** Light Delay (for 60 Hz) and the picture's delay in frames, from what was
 *  measured at one rate or more. One rate says nothing of the frames. */
function timingOf(runs, framesNow) {
  const ms = r => 1000 / r, at = Object.entries(runs).map(([r, d]) => [Number(r), d]).sort((a, b) => a[0] - b[0]);
  let frames = framesNow;
  const [a, b] = [at[0], at[at.length - 1]];
  if (at.length > 1 && ms(a[0]) - ms(b[0]) > 5) frames = Math.min(8, Math.max(0, Math.round((b[1] - a[1]) / (ms(a[0]) - ms(b[0])))));
  const delay = at.reduce((s, [r, d]) => s + d + frames * (ms(r) - ms(60)), 0) / at.length;
  return { frames, delay: Math.max(-500, Math.min(1000, 5 * Math.round(delay / 5))) };
}

function renderRuns() {
  const runs = timingRuns(), rates = Object.keys(runs);
  kv($('#lv-runs'), rates.map(r => [`At ${r} Hz`, `${Math.round(runs[r])} ms`]));
}

function renderScreen() {
  procForm($('#proc-form'), 'PROCESSING');
  procForm($('#light-form'), 'LIGHT');
  procForm($('#audio-form'), 'AUDIO');
  kv($('#audio-info'), [['Now', audioText(state.status?.audio)]]);
  const lt = state.light;
  const pctOf = v => (v == null ? null : `${Math.round(v * 100)}%`);
  const sc = lt?.controller;
  const scText = sc && `${sc.model || 'a JVC'} ${sc.kind === 'network' ? `at ${sc.port}` : 'on the box\'s serial adaptor'}: ` + ({
    standby: 'the projector is not on', ready: 'ready', driving: 'driven by the box', holding: 'held for the level test',
  }[sc.state] || sc.state) + (sc.calibrated ? '' : '; no light table yet (step 3)')
    + (sc.note ? ` (${sc.note})` : '');
  kv($('#light-info'), [
    ...(sc ? [['Controller', scText]] : []),
    ...(lt && lt.mode === 'on' ? [
      ['Wanted', pctOf(lt.wanted)],
      ['Reached', lt.applied == null ? 'no controller reporting: the picture is made for full light'
        : pctOf(lt.applied)],
    ] : []),
  ]);
  procForm($('#screen-form'), 'SCREEN');
  const s = state.screen;
  const src = { controller: 'set by a controller', detected: 'found from the black bars', player_menus: 'the player\'s own menus', frame: 'none set or found: the whole frame' };
  const g = s?.geometry;
  const pct = v => `${Math.round(v * 1000) / 10}%`;
  let shown = null;
  if (g) {
    const c = g.crop, w = g.window, parts = [];
    if (c.top || c.bottom) parts.push(`${pct(c.top)} top / ${pct(c.bottom)} bottom cropped`);
    if (c.left || c.right) parts.push(`${pct(c.left)} left / ${pct(c.right)} right cropped`);
    if (w.width !== 1 || w.height !== 1) parts.push(`${pct(w.width)} wide, ${pct(w.height)} high`);
    if (g.shift) parts.push(`moved ${pct(Math.abs(g.shift))} ${g.shift > 0 ? 'down' : 'up'}`);
    if (g.stretch === 'non-linear') parts.push('stretched at the sides');
    shown = (parts.join(', ') || 'the whole picture on the whole screen') +
      (g.source === 'manual' && parts.length ? ' (set by a controller)' : '');
  }
  kv($('#screen-info'), s ? [
    ['Picture', `${Number(s.picture_ratio).toFixed(2)}:1, ${src[s.source] || s.source}`],
    ['Shown', shown],
  ] : []);
  procForm($('#scaling-form'), 'SCALING');
  procForm($('#stereo-form'), '3D');
  const st = state.status;
  kv($('#stereo-info'), st ? [
    ['Input', st.input?.present ? (st.input.frame_packed ? '3D (frame packing)' : '2D') : 'no signal'],
    ['Output', st.output?.frame_packing ? '3D (frame packing)' : '2D'],
  ] : []);
}

// Bluetooth remotes (the on-screen menu).
async function loadRemote() {
  try { state.remote = await api('GET', '/api/remote'); } catch { state.remote = null; }
  if (state.page === 'setup') renderRemote();
}

function renderRemote() {
  const r = state.remote;
  if (!r) return;
  $('#remote-paired').replaceChildren(...(r.paired.length ? r.paired.map(p => el('tr', {},
    el('td', {}, p.name), el('td', {}, p.connected ? 'connected' : 'paired, not connected'),
    el('td', {}, el('button', { class: 'btn danger', onclick: async () => {
      if (!await confirmDialog(`Forget ${p.name}? Its keys stop working until it is paired again.`, 'Forget')) return;
      state.remote = await api('DELETE', `/api/remote/${p.mac}`); renderRemote();
    } }, 'Forget')))) : [el('tr', {}, el('td', {}, 'No remote paired.'))]));
  const msg = r.scanning_s > 0 ? `${r.message || ''} Looking for remotes: ${r.scanning_s} s` : r.message;
  $('#remote-msg').hidden = !msg;
  $('#remote-msg').textContent = msg || '';
  $('#remote-found').replaceChildren(...(r.found || []).map(f => el('tr', {},
    el('td', {}, f.name), el('td', {}, f.amazon ? 'Amazon remote' : 'other device'),
    el('td', {}, el('button', { class: 'btn', onclick: async () => {
      try { state.remote = await api('POST', '/api/remote/pair', { mac: f.mac }); renderRemote(); }
      catch (err) { toast(err.message); }
    } }, 'Pair')))));
  $('#remote-scan').disabled = r.scanning_s > 0;
}

async function uploadEdid(file) {
  const body = new Uint8Array(await file.arrayBuffer());
  const r = await fetch('/api/edid/custom', { method: 'PUT', body, headers: { 'Content-Type': 'application/octet-stream' } });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return toast(j.error || `upload failed (${r.status})`);
  state.edid = j; renderEdid();
  toast('Custom EDID loaded');
}

// The box restarted itself (a hang or a kernel panic): shown on every page until hidden.
async function loadRestart() {
  let v; try { v = await api('GET', '/api/restart'); } catch { return; }
  const r = v.restart, box = $('#restart-notice');
  box.hidden = !r;
  if (!r) return;
  box.dataset.id = r.id;
  $('#restart-when').textContent = r.time ? `on ${new Date(r.time * 1000).toLocaleString()}` : '';
  $('#restart-why').textContent = r.why;
  const mail = $('#restart-email');
  mail.textContent = v.email;
  mail.href = `mailto:${v.email}?subject=${encodeURIComponent(`SymphonyVP restarted itself (${r.reason}, ${r.id})`)}` +
    `&body=${encodeURIComponent('The support bundle is attached.\n\nWhat was playing, and what I saw:\n')}`;
}

// Software updates: two slots (A/B); an update goes into the one not running.
async function loadUpdate() {
  try { state.update = await api('GET', '/api/update'); } catch { return; }
  if (state.page === 'system') renderUpdate();
}

function renderUpdate() {
  const u = state.update;
  if (!u) return;
  const rows = ['A', 'B'].map(k => {
    const s = u.slots[k];
    const tags = [s.running ? 'running' : '', s.next && !s.running ? 'starts next' : ''].filter(Boolean).join(', ');
    return el('tr', {}, el('th', {}, `Slot ${k}`), el('td', {}, s.version || 'empty'), el('td', {}, tags));
  });
  $('#upd-slots').replaceChildren(el('tr', {}, el('th', {}, ''), el('th', {}, 'Version'), el('th', {}, '')), ...rows);
  const r = u.last_result;
  const res = $('#upd-result');
  res.hidden = !r; res.textContent = r ? `${r.message} (${new Date(r.time * 1000).toLocaleString()})` : '';
  const other = u.slots[u.running_slot === 'A' ? 'B' : 'A'];
  const gb = $('#upd-goback');
  gb.hidden = !(other && other.version && other.layers) || state.updating;
  gb.textContent = other ? `Go back to ${other.version}` : '';
  const p = u.progress;
  const busy = state.updating || ['receiving', 'checking', 'writing', 'rebooting'].includes(p.phase);
  $('#upd-upload-btn').hidden = busy;
  const box = $('#upd-progress');
  box.hidden = !busy && p.phase !== 'failed';
  if (p.phase === 'failed') { $('#upd-msg').textContent = `Update failed: ${p.message}`; $('#upd-bar').hidden = true; }
  else if (!state.updating) { $('#upd-msg').textContent = p.message; $('#upd-bar').hidden = p.phase !== 'receiving'; }
}

async function uploadUpdate(file) {
  if (!await confirmDialog(`Install ${file.name}? The box restarts into it (about a minute without picture); the version running now stays installed to go back to.`, 'Install')) return;
  state.updating = true;
  const bar = $('#upd-bar'), msg = $('#upd-msg');
  $('#upd-progress').hidden = false; $('#upd-upload-btn').hidden = true; $('#upd-goback').hidden = true;
  bar.hidden = false; bar.value = 0;
  const xhr = new XMLHttpRequest();
  xhr.open('POST', '/api/update');
  xhr.upload.onprogress = e => { if (e.lengthComputable) { bar.value = 100 * e.loaded / e.total; msg.textContent = `Sending ${file.name}: ${Math.round(bar.value)}%`; } };
  xhr.onload = () => {
    let j = {}; try { j = JSON.parse(xhr.responseText); } catch {}
    if (xhr.status !== 202) { state.updating = false; toast(j.error || `Update refused (${xhr.status})`); loadUpdate(); return; }
    bar.hidden = true;
    followUpdate(state.update?.version);
  };
  xhr.onerror = () => { state.updating = false; toast('The upload did not reach the box'); loadUpdate(); };
  xhr.send(file);
}

// Follow an install through the restart: progress, then wait for the box to answer again.
async function followUpdate(oldVersion) {
  state.updating = true;
  const msg = $('#upd-msg');
  $('#upd-progress').hidden = false; $('#upd-upload-btn').hidden = true; $('#upd-goback').hidden = true;
  let down = false;
  for (let i = 0; i < 200; i++) {
    await new Promise(r => setTimeout(r, 3000));
    let u = null;
    try { u = await api('GET', '/api/update'); } catch { down = true; }
    if (!u) { msg.textContent = 'Restarting…'; continue; }
    const p = u.progress;
    if (p.phase === 'failed') { state.updating = false; state.update = u; renderUpdate(); return; }
    if (!down) { msg.textContent = p.message; continue; }
    // back up after the restart
    state.updating = false;
    toast(u.version !== oldVersion ? `Now running ${u.version}` : `Still running ${u.version}`);
    location.reload();
    return;
  }
  state.updating = false;
  msg.textContent = 'The box has not come back after 10 minutes. Check that it is on.';
}

// EDID editor ------------------------------------------------------------------------
// The EDID as edidjson's JSON (byte-exact both ways), plus feature toggles and a
// Dolby Vision v2 panel.
const ED_FEATURES = [['hdr10', 'HDR10 (PQ)'], ['hlg', 'HLG'], ['bt2020', 'BT.2020 colour'],
  ['hdr10plus', 'HDR10+'], ['dolbyvision', 'Dolby Vision'], ['threed', '3D']];
const ed = { loaded: false, source: '' };

function edStatus(msg, bad) {
  const n = $('#ed-status');
  n.hidden = !msg; n.textContent = msg || ''; n.classList.toggle('bad', !!bad);
}

function edFeatures(f) {
  $('#ed-features-card').hidden = false;
  $('#ed-features').replaceChildren(...ED_FEATURES.map(([k, label]) => {
    const off = !f.cta || (k === 'threed' && !f.hdmi && !f.threed);
    const cb = el('input', { type: 'checkbox', checked: f[k], disabled: off, onchange: () => edEdit('features', { [k]: cb.checked }) });
    return el('label', { class: off ? 'off' : '' }, cb, label);
  }));
}

function edShow(v, source) {
  if (source !== undefined) ed.source = source;
  ed.loaded = true;
  $('#ed-json').value = v.json;
  const s = v.summary || {};
  kv($('#ed-summary'), [['From', ed.source], ['Name', s.name || s.manufacturer],
    ['Video', s.valid ? edidModes(s) : s.error], ['HDR', s.valid ? s.hdr.join(', ') : ''],
    ['Size', `${v.bytes} bytes (${v.bytes / 128} blocks)`]]);
  ed.last = v;
  edFeatures(v.features);
  const dv = v.dv;
  $('#ed-dv-card').hidden = !dv;
  if (dv) {
    for (const k of ['max_cdm2', 'min_pq', 'backlt_cdm2', 'dm_version', 'interface', 's444'])
      $('#dv_' + k).value = dv[k] ?? '';
    for (const k of ['yuv422', 'backlight_control', 'global_dimming']) $('#dv_' + k).checked = !!dv[k];
    for (const k of ['Rx', 'Ry', 'Gx', 'Gy', 'Bx', 'By']) $('#dv_' + k).value = typeof dv[k] === 'number' ? dv[k].toFixed(4) : '';
    $('#dv-hint').textContent = `stored: PQ ${dv.max_pq} (${dv.max_cdm2} cd/m²), DM ${dv.dm_version_str}`;
  }
}

async function edLoad(which) {
  try { edShow(await api('GET', `/api/edid/${which}.json`), { display: 'the display', advertised: 'the input now', builtin: 'built-in', custom: 'the custom EDID' }[which]); edStatus(''); }
  catch (err) { edStatus(err.message, true); }
}

async function edEdit(op, set) {
  try { edShow(await api('POST', '/api/edid/edit', { json: $('#ed-json').value, op, set })); edStatus(op === 'validate' ? 'Valid.' : ''); }
  catch (err) { edStatus(err.message, true); if (op === 'features' && ed.last) edFeatures(ed.last.features); }   // the text is left as typed
}

function edEnter() {
  $('#ed-load-custom').hidden = !state.edid?.custom;
  if (!ed.loaded) edLoad(state.edid?.custom && state.settings.processor.edid_mode === 'custom' ? 'custom' : 'display');
}

async function edUse() {
  if (!await confirmDialog('Use this EDID as the custom EDID, and switch the input to Custom? The source re-reads it (a moment without picture).', 'Use it')) return;
  try {
    const r = await fetch('/api/edid/custom', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ json: $('#ed-json').value }) });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) return edStatus(j.error || `refused (${r.status})`, true);
    state.edid = j;
    if (state.settings.processor.edid_mode !== 'custom') state.settings = await api('PATCH', '/api/processor', { edid_mode: 'custom' });
    edStatus('The input now presents this EDID (Custom).');
    loadEdid();
  } catch (err) { edStatus(err.message, true); }
}

async function edSave() {
  const r = await fetch('/api/edid/encode', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ json: $('#ed-json').value }) });
  if (!r.ok) { const j = await r.json().catch(() => ({})); return edStatus(j.error || `${r.status}`, true); }
  const a = el('a', { href: URL.createObjectURL(await r.blob()), download: 'edid.bin' });
  document.body.append(a); a.click(); a.remove();
}

async function edFile(file) {
  const r = await fetch('/api/edid/decode', { method: 'POST', body: new Uint8Array(await file.arrayBuffer()) });
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return edStatus(j.error || `${r.status}`, true);
  edShow(j, file.name); edStatus('');
}

async function importFile(file) {
  let data;
  try { data = JSON.parse(await file.text()); } catch { return toast('That file is not a settings file.'); }
  if (!await confirmDialog('Restore settings from this file? Every current profile and setting is replaced.', 'Restore')) return;
  try { state.settings = await api('POST', '/api/import', data); render(); toast('Settings restored'); }
  catch (err) { toast(err.message); }
}

// Live data -------------------------------------------------------------------------
function startLive() {
  if (state.live) return;
  state.live = new EventSource('/api/live');
  state.live.onmessage = m => {
    state.status = JSON.parse(m.data);
    renderTags();
    renderLive();
  };
}
function stopLive() {
  if (state.live) { state.live.close(); state.live = null; }
}

async function main() {
  [state.schema, state.settings, state.status] = await Promise.all([
    api('GET', '/api/schema'), api('GET', '/api/settings'), api('GET', '/api/status')]);
  // the settings other settings' `when` depends on: a change of one redraws its form
  const whenKeys = list => new Set(list.flatMap(e => Object.keys(e.when || {})));
  state.whenProfile = whenKeys(state.schema.profile);
  state.whenProc = whenKeys(state.schema.processor);
  $('#dash-profile').addEventListener('change', e => setActive(e.target.value));
  $('#dash-processing').addEventListener('change', async e => {
    try { state.settings = await api('PATCH', '/api/processor', { processing: e.target.value }); render(); }
    catch (err) { toast(err.message); }
  });
  $('#dash-compare').addEventListener('click', compare);
  renderTags();
  $('#tune-undo').addEventListener('click', undo);
  $('#prof-undo').addEventListener('click', undo);
  $('#prof-new').addEventListener('click', () => copyProfile(activeProfile()));
  $('#sys-import').addEventListener('change', e => { if (e.target.files[0]) importFile(e.target.files[0]); e.target.value = ''; });
  $('#edid-upload').addEventListener('change', e => { if (e.target.files[0]) uploadEdid(e.target.files[0]); e.target.value = ''; });
  $('#edid-remove').addEventListener('click', async () => {
    if (!await confirmDialog('Remove the uploaded EDID?', 'Remove')) return;
    try { state.edid = await api('DELETE', '/api/edid/custom'); renderEdid(); } catch (err) { toast(err.message); }
  });
  setInterval(() => { if (!document.hidden && state.page === 'setup') { loadEdid(); loadScreen(); loadRemote(); } }, 3000);
  setInterval(() => { if (!document.hidden && state.page === 'light') loadScreen(); }, 3000);
  setInterval(() => { if (!document.hidden && state.page === 'system' && !state.updating) loadUpdate(); }, 3000);
  $('#rec-start').addEventListener('click', async () => {
    try { await api('POST', '/api/record', { seconds: Number($('#rec-seconds').value) }); loadRecord(); } catch (err) { toast(err.message); }
  });
  $('#rec-stop').addEventListener('click', async () => { await api('DELETE', '/api/record').catch(() => null); loadRecord(); });
  $('#rec-replay').addEventListener('click', () => replay(null));
  $('#rec-upload').addEventListener('change', e => { const f = e.target.files[0]; if (f) replay(f); e.target.value = ''; });
  setInterval(() => { if (!document.hidden && state.page === 'recorder') loadRecord(); }, 2000);
  setInterval(() => { if (!document.hidden && state.page === 'display') loadOsd(); }, 2000);
  $('#pat-show').addEventListener('click', () => showPattern({
    kind: $('#pat-kind').value, level: Number($('#pat-level').value), size: Number($('#pat-size').value) }));
  $('#pat-black').addEventListener('click', () => showPattern({ kind: 'field', level: 0 }));
  $('#osd-area').addEventListener('change', e => { state.osdArea = e.target.value; e.target.blur(); renderOsd(state.osd); });
  $('#osd-show').addEventListener('click', async () => {
    try { renderOsd(await api('POST', '/api/osd/show', { area: state.osdArea, text: $('#osd-text').value })); } catch (err) { toast(err.message); }
  });
  $('#osd-clear').addEventListener('click', async () => { renderOsd(await api('DELETE', '/api/osd/show').catch(() => state.osd)); });
  $('#osd-new').addEventListener('click', async () => {
    const name = (prompt('A name for the new area (a-z, 0-9, - and _):') || '').trim().toLowerCase();
    if (!name) return;
    state.osdArea = name;
    setOsdArea(name, {});
  });
  $('#osd-delete').addEventListener('click', async () => {
    if (!await confirmDialog(`Delete the area "${state.osdArea}"? A controller showing text in it gets an error.`, 'Delete')) return;
    try { state.osdArea = null; renderOsd(await api('DELETE', `/api/osd/areas/${encodeURIComponent($('#osd-area').value)}`)); } catch (err) { toast(err.message); }
  });
  $('#lj-find').addEventListener('click', () => jvcFind(null));
  $('#lj-try').addEventListener('click', () => { const a = $('#lj-host').value.trim(); if (a) jvcFind(a); });
  $('#lj-off').addEventListener('click', () => jvcPut({ network: 'off' }, 'The network is no longer used'));
  $('#pl-use-iris').addEventListener('click', () => lightSettings({ ...LIGHT_START, light_speed: 'medium', light_dark: 50 }, 'Set for an iris'));
  $('#pl-use-laser').addEventListener('click', useLaser);
  $('#pl-use-preset').addEventListener('click', async () => {
    const q = state.jvc.preset;
    if (await jvcPut(q.config, 'Set')) lightSettings(q.settings, 'The measured values are used');
  });
  $('#lt-start').addEventListener('click', async () => {
    await showPattern({ kind: 'light_timing', every_s: Number($('#lt-every').value), low: Number($('#lt-low').value) });
    loadTiming();
  });
  $('#lv-run').addEventListener('click', async () => {
    $('#lt-every').value = 6;
    await showPattern({ kind: 'light_timing', every_s: 6, low: Number($('#lt-low').value) });
    loadTiming(); toast('Running: record it now');
  });
  $('#lv-file').addEventListener('change', e => { if (e.target.files[0]) measureVideo(e.target.files[0]); e.target.value = ''; });
  $('#ll-run').addEventListener('click', async () => {
    if (state.status?.output?.signal && state.status.output.signal !== 'SDR') return toast('This test needs an SDR output (Video Output Format).');
    await showPattern({ kind: 'light_levels' });
    state.levelsOn = true; loadLevels();
  });
  $('#ll-file').addEventListener('change', e => { if (e.target.files[0]) measureLevels(e.target.files[0]); e.target.value = ''; });
  $('#lt-stop').addEventListener('click', async () => { renderPattern(await api('DELETE', '/api/pattern').catch(() => null)); loadTiming(); });
  $('#lt-range').addEventListener('input', e => setTiming(e.target.value));
  $('#lt-delay').addEventListener('change', e => { setTiming(e.target.value); e.target.value = timingDelay(); });
  $('#lt-less').addEventListener('click', () => setTiming(timingDelay() - 5));
  $('#lt-more').addEventListener('click', () => setTiming(timingDelay() + 5));
  setInterval(() => { if (!document.hidden && state.page === 'light') loadTiming(); }, 1000);
  $('#pat-stop').addEventListener('click', async () => { renderPattern(await api('DELETE', '/api/pattern').catch(() => null)); });
  $('#sys-reboot').addEventListener('click', async () => {
    if (!await confirmDialog('Restart the box? The picture stops for about a minute.', 'Restart')) return;
    try { await api('POST', '/api/reboot'); toast('Restarting'); } catch (err) { toast(err.message); }
  });
  $('#sys-reset').addEventListener('click', async () => {
    if (!await confirmDialog('Reset every setting to its default? All profiles, the processor settings, the picture position and ' +
      'the uploaded EDID are lost (download a backup from Profiles first if you may want them back). The network and the remote stay.', 'Reset')) return;
    try { state.settings = await api('POST', '/api/factory-reset'); render(); toast('Settings reset'); } catch (err) { toast(err.message); }
  });
  $('#remote-scan').addEventListener('click', async () => {
    try { state.remote = await api('POST', '/api/remote/scan'); renderRemote(); } catch (err) { toast(err.message); }
  });
  loadRemote();
  loadScreen();
  loadEdid();
  loadUpdate();
  loadRestart();
  setInterval(() => { if (!document.hidden) loadRestart(); }, 60000);
  $('#restart-hide').addEventListener('click', async () => {
    try { await api('POST', '/api/restart/dismiss', { id: $('#restart-notice').dataset.id }); } catch (err) { return toast(err.message); }
    loadRestart();
  });
  for (const b of document.querySelectorAll('[data-load]')) b.addEventListener('click', () => edLoad(b.dataset.load));
  $('#ed-file').addEventListener('change', e => { if (e.target.files[0]) edFile(e.target.files[0]); e.target.value = ''; });
  $('#ed-validate').addEventListener('click', () => edEdit('validate'));
  $('#ed-save').addEventListener('click', edSave);
  $('#ed-use').addEventListener('click', edUse);
  $('#dv-apply').addEventListener('click', () => {
    const set = {};
    for (const k of ['max_cdm2', 'min_pq', 'backlt_cdm2', 'dm_version', 'Rx', 'Ry', 'Gx', 'Gy', 'Bx', 'By']) { const v = $('#dv_' + k).value; if (v !== '') set[k] = Number(v); }
    for (const k of ['interface', 's444']) set[k] = $('#dv_' + k).value;
    for (const k of ['yuv422', 'backlight_control', 'global_dimming']) set[k] = $('#dv_' + k).checked;
    edEdit('dv', set);
  });
  $('#upd-upload').addEventListener('change', e => { if (e.target.files[0]) uploadUpdate(e.target.files[0]); e.target.value = ''; });
  $('#upd-goback').addEventListener('click', async () => {
    const o = state.update.slots[state.update.running_slot === 'A' ? 'B' : 'A'];
    if (!await confirmDialog(`Go back to version ${o.version}? The box restarts (about a minute without picture).`, 'Go back')) return;
    try { await api('POST', '/api/update/goback'); followUpdate(state.update.version); } catch (err) { toast(err.message); }
  });
  $('#curve-table').closest('details').addEventListener('toggle', renderLive);
  window.addEventListener('hashchange', showPage);
  window.addEventListener('resize', renderLive);
  document.addEventListener('visibilitychange', () => (document.hidden ? stopLive() : startLive()));
  // Other clients (the TV, another browser) change settings too: refresh them now and then.
  setInterval(async () => {
    if (document.hidden || document.activeElement?.matches('input, select')) return;
    const s = await api('GET', '/api/settings').catch(() => null);
    if (s && JSON.stringify(s) !== JSON.stringify(state.settings)) { state.settings = s; render(); }
  }, 3000);
  showPage();
  if (!document.hidden) startLive();
}

main().catch(err => { document.body.prepend(el('div', { class: 'notice' }, `Cannot reach the box: ${err.message}`)); });
