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


LEVELS = r'''async o => {
  const m = await import('/film.js');
  let seed = 11; const rnd = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const pos = [...Array(16)].map((_, i) => -i), G = [128, 117, 107, 98, 90, 82, 75, 69], marks = [], ev = [], REF = 140;
  let t = 100, mk = 0;
  const part = (kind, what, code, s, travel = 0) => { t += travel; mk ^= 1; marks.push([mk, t, kind, what]); ev.push([t, code, kind === 'step' ? what : 0, mk]); t += s; };
  for (const g of [REF, ...G, REF]) part('grey', g, g, 1.3);
  for (const p of [...pos.keys()].slice(1).concat([...pos.keys()].slice(0, 15).reverse())) part('step', p, REF, 1.4, .4 + .1 * rnd());
  for (const g of [...G].reverse().concat([REF])) part('grey', g, g, 1.3);
  part('end', 0, REF, 3);
  const W = 64, H = 36, f = { w: W, h: H, t: [], px: [] }, end = t + 2;
  // A phone's own curve: a gamma, a knee, a lifted black; it drifts, and the lamp too.
  const cam = (l, at) => 255 * Math.min(1, .02 + .98 * Math.pow(1 - Math.exp(-2.2 * l * (1 + o.drift * (at - 90) / 120)), .55));
  for (let at = 90, i = 0; at < end; at += 1 / 30, i++) {
    let e = [0, REF, 0, 0], L = o.shares[0], n = 0;
    for (const x of ev) if (at >= x[0] + .15 * ((x[0] * 7) % 1)) { e = x; n++; }                      // drawn up to 0.15 s late
    const nx = ev[ev.indexOf(e) + 1];
    L = o.shares[e[2]]; if (nx && at > e[0] + 1.4) L = o.shares[nx[2]];                         // on its way to the next
    const p = new Uint8Array(W * H * 3), c = (n === o.missed ? !e[3] : e[3]) ? [.01, .16, .95] : [.6, .19, .01], g = Math.pow(e[1] / 255, 2.2);
    for (let y = 0; y < H; y++) for (let x = 0; x < W; x++) {
      const scr = x > 8 && x < 57 && y > 5 && y < 33, pat = x > 27 && x < 38 && y > 14 && y < 23, v = 1 - .2 * Math.hypot(x / W - .5, y / H - .5);
      for (let q = 0; q < 3; q++) p[3 * (y * W + x) + q] = Math.max(0, Math.min(255, cam((pat ? c[q] : scr ? g : .01 * c[q]) * L * v * o.expose, at) + 4 * (rnd() - .5)));
    }
    f.t.push((at - 90) * 1000); f.px.push(p);
  }
  if (o.from || o.to) { f.t = f.t.slice(o.from, o.to || undefined); f.px = f.px.slice(o.from, o.to || undefined); }
  try { return m.analyseLevels(f, { marks, positions: pos, shares: [], ref: REF }, 2.2); } catch (e) { return e.message; }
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

    def levels(self, **o):
        return self.page.evaluate(LEVELS, dict(dict(shares=SHARES, drift=0, expose=1, missed=0, to=0, **{'from': 0}), **o))

    def test_levels_through_a_phones_own_curve(self):
        for drift in (0, 0.03):
            r = self.levels(drift=drift)
            self.assertIsInstance(r, dict, r)
            worst = max(abs(x['share'] / s - 1) for x, s in zip(r['rows'], SHARES))
            self.assertLess(worst, 0.02, (drift, [x['share'] for x in r['rows']]))

    def test_levels_with_changes_missing(self):
        for o in (dict(missed=20), dict(missed=5), {'from': 390}, {'from': 750}, dict(to=2650)):
            r = self.levels(**o)
            self.assertIsInstance(r, dict, (o, r))
            self.assertLess(max(abs(x['share'] / s - 1) for x, s in zip(r['rows'], SHARES)), 0.02, (o, [x['share'] for x in r['rows']]))

    def test_levels_that_cannot_be_measured(self):
        for o, word in ((dict(drift=0.4), 'exposure'), (dict(expose=12), 'white'),
                        (dict(to=2330, **{'from': 720}), 'greys'), (dict(to=900), 'recognised')):
            r = self.levels(**o)
            self.assertIsInstance(r, str, (o, r))
            self.assertIn(word, r)


if __name__ == '__main__':
    unittest.main()
