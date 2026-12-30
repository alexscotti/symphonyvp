#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The web page's analysis of a slow motion video of the light timing test
(src/vpapi/web/film.js) on made-up frames whose timing is known, in Chromium.
Skipped without Playwright."""
import functools
import http.server
import os
import threading
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

WEB = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src', 'vpapi', 'web')
RUN = r'''async o => {
  const m = await import('/film.js');
  let seed = 7; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const lv = [1, .9594, .9187, .8781, .83, .7819, .7338, .6948, .6559, .6169, .558], flips = [];
  for (let i = 0, w = 100, low = 1; i < 12; i++) { flips.push([low, w, 145]); w += 6 + .2 * (rnd() - .5); low ^= 1; }
  const W = 64, H = 36, f = { w: W, h: H, t: [], px: [] }, t0 = flips[1][1] + 3.2;
  for (let i = 0; i < o.secs * 240; i += o.skip ? 1 + Math.floor(rnd() * o.skip) : 1) {
    const t = t0 + i / 240; let L = 1, st = 0;
    for (const [low, when] of flips) {
      if (t >= when) st = low;
      const a = low ? lv : [...lv].reverse(), s0 = when + (low ? o.down : o.up) / 1000;
      for (let k = 1; k < 11; k++) { const s = s0 + .25 * (k - 1); if (t >= s) L = a[k - 1] + (a[k] - a[k - 1]) * Math.min(1, (t - s) / (o.rise / 1000)); }
    }
    if (o.still) L = 1;
    L *= 1 + .03 * Math.sin(2 * Math.PI * 120 * t);
    const p = new Uint8Array(W * H * 3), c = st ? [.01, .16, .95] : [.6, .19, .01];
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const scr = x > 10 && x < 56 && y > 8 && y < 33, pat = x > 23 && x < 42 && y > 15 && y < 26;
      for (let q = 0; q < 3; q++) p[3 * (y * W + x) + q] = Math.min(255, Math.max(0,
        Math.pow((pat ? c[q] : scr ? .27 * o.expose : .012 * c[q]) * L * 1.6, 1 / 2.2) * 255 + 3 * (rnd() - .5)));
    }
    f.t.push(i * 1000 / 240 * o.slow); f.px.push(p);
  }
  try { return m.analyseFilm(f, o.other ? flips.map(([l, w, d], i) => [l, w + i * i, d]) : flips); } catch (e) { return e.message; }
}'''


# One jump of the light, an ordinary video at 60 frames a second, a camera that
# takes some of the change back, a projector whose own refresh flickers.
JUMP = r'''async o => {
  const m = await import('/film.js');
  let seed = o.seed; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const flips = [], W = 64, H = 36, f = { w: W, h: H, t: [], px: [] };
  for (let i = 0, w = 100, low = 1; i < 12; i++) { flips.push([low, w, -90, o.rate]); w += 6 + .1 * (rnd() - .5); low ^= 1; }
  const shown = flips.map(([low, w]) => [low, Math.ceil((w + .004) * o.rate * .999) / (o.rate * .999)]), wait = .5 / o.rate;
  let light = 1, gain = 1;
  for (let at = 97; at < 100 + 12 * 6 - 1; at += 1 / 60) {
    let L = 1, st = 0;
    flips.forEach(([low, w], i) => {
      if (at >= shown[i][1]) st = low;
      const e = w + wait + (low ? o.down : o.up) / 1000, a = Math.min(1, Math.max(0, (at - e) / .06 + .5));
      L += ((low ? .5 : 1) - L) * a;
    });
    light = L; gain += (Math.pow(light, -.5) - gain) / 60 / .4;
    const beat = 1 + o.flicker * Math.sin(2 * Math.PI * o.rate * .999 * at) + .5 * o.flicker * Math.sin(4 * Math.PI * o.rate * .999 * at + 1);
    const p = new Uint8Array(W * H * 3), c = st ? [.01, .16, .95] : [.6, .19, .01];
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const scr = x > 10 && x < 56 && y > 8 && y < 33, pat = x > 23 && x < 42 && y > 15 && y < 26;
      for (let q = 0; q < 3; q++) p[3 * (y * W + x) + q] = Math.min(255, Math.max(0, Math.pow((pat ? c[q] : scr ? .27 : .012 * c[q]) * light * gain * beat, 1 / 2.2) * 255 + 3 * (rnd() - .5)));
    }
    f.t.push((at - 97) * 1000); f.px.push(p);
  }
  return m.analyseJump(f, flips);
}'''
LEVELS = r'''async o => {
  const m = await import('/film.js');
  let seed = o.seed; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const now = o.now, truth = o.shares, pos = now.map((_, i) => -i), n = pos.length, REF = 122, marks = [], ev = [];
  let t = 100;
  const put = (p, c, patch, len, block = null) => {
    marks.push([patch, t, p, c, block]);
    ev.push({ at: t + .017 * rnd(), c, patch, p, move: t + o.apart - .05 + .02 * (rnd() - .5) }); t += len;
  };
  const part = (b, p, f = 1) => put(p, Math.min(255, Math.round(REF * Math.pow(f / now[p], 1 / 2.2))), null, 1.05 + .1 * rnd(), b);
  const sync = () => [1, .8, 1.2, .9, 1.1, 1, .8, 1.2].forEach((s, i) => put(0, REF, (i + 1) % 2, s));
  sync(); put(0, REF, null, 3);
  for (let p = 0; p < n; p++) {
    if ([0, 5, 10, n - 1].includes(p)) for (let i = 0; i < 9; i++) part('n' + p, p, i % 2 ? .9 : 1);
    if (p < n - 1) for (let i = 0; i < 9; i++) part('s' + p, p + i % 2);
  }
  put(0, REF, null, 6); sync(); t += 2;
  const W = 64, H = 36, f = { w: W, h: H, t: [], px: [] }, start = 92;
  // A phone that makes up for the picture's brightness (most of it, within a
  // second or so), with a tone curve that flattens the bright end.
  let gain = 0, i = 0, light = truth[0], code = REF, patch = 0, tone = 0, first = true;
  for (let at = start; at < t; at += 1 / 30) {
    while (i < ev.length && ev[i].at <= at) { code = ev[i].c; patch = ev[i].patch; i++; }
    let want = truth[0]; for (const e of ev) if (e.move <= at) want = truth[e.p];
    light += (want - light) * (Math.abs(want - light) < .002 ? 1 : .5);
    const lamp = 1 + o.drift * (at - start) / 180, g = Math.pow(code / 255, 2.2) * light * lamp, meter = Math.log(g / (Math.pow(REF / 255, 2.2)));
    gain += (-o.auto * meter - gain) * (first ? 1 : (1 / 30) / o.tau); first = false;
    const wander = .02 * Math.sin(at / 23), k = Math.exp(gain + tone + wander) * o.expose;
    tone += ((patch === null ? 0 : patch ? -.15 : .15) - tone) * (1 / 30) / .5;                         // it follows colours too
    const cam = l => 255 * Math.min(1, .02 + .98 * Math.pow(1 - Math.exp(-5 * l * k), .5));
    const p = new Uint8Array(W * H * 3), s = Math.pow(code / 255, 2.2), c = patch === null ? [s, s, s] : (patch ? [.01, .16, .95] : [.6, .19, .01]).map(v => v * s);
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const scr = x > 8 && x < 57 && y > 5 && y < 33, pat = x > 27 && x < 38 && y > 14 && y < 23, v = 1 - .2 * Math.hypot(x / W - .5, y / H - .5);
      for (let q = 0; q < 3; q++) p[3 * (y * W + x) + q] = Math.max(0, Math.min(255, cam((pat ? c[q] : scr ? s : .01 * c[q]) * light * lamp * v) + o.noise * (rnd() - .5)));
    }
    f.t.push((at - start) * 1000); f.px.push(p);
  }
  if (o.from || o.to) { f.t = f.t.slice(o.from, o.to || undefined); f.px = f.px.slice(o.from, o.to || undefined); }
  try { return m.analyseLevels(f, { marks, positions: pos, shares: now, gamma: 2.2, delay_ms: 145 }); } catch (e) { return e.message; }
}'''
SHARES = [1, .9594, .9187, .8781, .83, .7819, .7338, .6948, .6559, .6169, .558, .4992, .4403, .3814, .3226, .2637]


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):
        pass


@unittest.skipIf(sync_playwright is None, 'Playwright not installed')
class FilmTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), functools.partial(Quiet, directory=WEB))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        try:
            cls.browser = cls.pw.chromium.launch()
        except Exception as e:
            cls.pw.stop(); cls.srv.shutdown(); cls.srv.server_close()
            raise unittest.SkipTest(f'no Chromium: {e}')
        cls.page = cls.browser.new_page()
        cls.page.route('**/blank', lambda r: r.fulfill(body='<p>', content_type='text/html'))
        cls.page.goto(f'http://127.0.0.1:{cls.srv.server_port}/blank')

    @classmethod
    def tearDownClass(cls):
        cls.browser.close(); cls.pw.stop(); cls.srv.shutdown(); cls.srv.server_close()

    def film(self, **o):
        return self.page.evaluate(RUN, dict(dict(secs=30, skip=0, slow=1, down=35, up=35, rise=100, expose=1, still=False, other=False), **o))

    def near(self, r, down, up, rise, within):
        self.assertIsInstance(r, dict, r)
        self.assertAlmostEqual(r['down']['start'], down, delta=within)
        self.assertAlmostEqual(r['up']['start'], up, delta=within)
        self.assertAlmostEqual(r['down']['rise'], rise, delta=20)
        self.assertAlmostEqual(r['down']['unit'], 250, delta=12)

    def test_one_jump_at_60_and_at_24_hz(self):
        for o in (dict(rate=60, down=35, up=35, flicker=0), dict(rate=60, down=65, up=-20, flicker=.02),
                  dict(rate=24, down=-60, up=-60, flicker=.15), dict(rate=24, down=20, up=-40, flicker=.25)):
            r = self.page.evaluate(JUMP, dict(o, seed=5))
            self.assertIsNotNone(r, o)
            self.assertAlmostEqual(r['down']['mid'], o['down'], delta=20, msg=(o, r))
            self.assertAlmostEqual(r['up']['mid'], o['up'], delta=20, msg=(o, r))
            self.assertAlmostEqual(r['delay'], -90 + (o['down'] + o['up']) / 2 - 25, delta=15, msg=(o, r))

    def test_steps_are_not_one_jump(self):
        self.assertIsNone(self.page.evaluate(RUN.replace('m.analyseFilm(', 'm.analyseJump('), dict(secs=60, skip=0, slow=1, down=35, up=35, rise=100, expose=1, still=False, other=False)))

    def test_every_frame(self):
        r = self.film()
        self.near(r, 35, 35, 100, 10)
        self.assertEqual((r['slow'], r['ramp'], r['delayThen']), (1, 100, 145))
        self.assertAlmostEqual(r['delay'], 180, delta=10)

    def test_slowed_and_frames_skipped_unevenly(self):
        r = self.film(slow=8, skip=3, down=-25, up=60, rise=50)
        self.near(r, -25, 60, 50, 15)
        self.assertEqual(r['slow'], 8)
        self.assertTrue(any('differ' in w for w in r['warn']))

    def test_what_cannot_be_measured_says_why(self):
        for o, word in ((dict(still=True), 'did not change'), (dict(expose=3), 'exposure'),
                        (dict(other=True), 'one speed'), (dict(secs=8), 'at least 3')):
            r = self.film(**o)
            self.assertIsInstance(r, str, o)
            self.assertIn(word, r)

    # A table with errors of up to 8 %, as one measured at a few positions has.
    NOW = [round(s * (1 + .08 * e), 4) for s, e in zip(SHARES, (0, .1, .3, .5, .2, -.3, -.6, -1, -.7, -.2, .4, 1, .8, .5, .3, .6))]

    def levels(self, **o):
        return self.page.evaluate(LEVELS, dict(dict(shares=SHARES, now=self.NOW, seed=11, auto=.75, drift=.02, noise=4, expose=1, apart=.01, tau=.6,
                                                    to=0, **{'from': 0}), **o))

    def worst(self, r):
        self.assertIsInstance(r, dict, r)
        return max(abs(x['share'] / s - 1) for x, s in zip(r['rows'], SHARES))

    def test_levels_with_a_phone_that_adjusts_itself(self):
        for auto, seed, tau in ((0, 11, 1), (.75, 11, .6), (.75, 5, .6), (.9, 7, .25), (.9, 7, 1.5)):
            r = self.levels(auto=auto, seed=seed, tau=tau)
            first = self.worst(r)
            again = self.worst(self.levels(auto=auto, seed=seed + 1, tau=tau, now=[x['share'] for x in r['rows']]))
            self.assertLess(max(first, again), 0.04)
            print(f'auto {auto}: {100 * first:.1f} %, a second time {100 * again:.1f} %, said {100 * r["sure"]:.1f} %, response {r["response"]:.2f}')

    def test_levels_of_part_of_the_video(self):
        for o in ({'from': 400}, dict(to=6300)):       # one end's colours are missing
            self.assertLess(self.worst(self.levels(**o)), 0.04, o)

    def test_light_and_picture_apart(self):
        for ms in (-280, 220):
            r = self.levels(apart=ms / 1000 + .01)
            self.assertIsInstance(r, str, r)
            self.assertIn('before the picture' if ms < 0 else 'after the picture', r)
            self.assertAlmostEqual(int(r.split('about ')[1].split(' ms')[0]), 145 + ms, delta=30, msg=r)

    def test_levels_that_cannot_be_measured(self):
        for o, word in ((dict(expose=30), 'white'), (dict(to=250), 'recognised'), (dict(to=2500), 'from the start to the end')):
            r = self.levels(**o)
            self.assertIsInstance(r, str, (o, r))
            self.assertIn(word, r)


if __name__ == '__main__':
    unittest.main()
