#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpd's curve for one source peak and average, through `vpd --dump-curve`
(the aarch64 build, run in an arm64 container; skipped without Docker or a
build of src/vpd/out). Each LUT point: the input (nits), the gain, the signal
and the light a display of the profile's gamma, white and black makes of it.

  Brightness re-maps: brighter compresses the highlights more and clips none;
  darker lowers the picture.
  Display black is counted once: gamma 2.2 and 2.4 show the same light as
  BT.1886 near black.
  Gains below 64 (attenuation): with the output curve scaled, the highlights
  above 10000 / out_scale nits keep their steps (gain_min 64: all white).

  python3 tests/test_vpd_curve.py
"""
import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, '..', 'src', 'vpd', 'out')


@unittest.skipUnless(shutil.which('docker') and os.path.exists(os.path.join(OUT, 'bin', 'vpd')),
                     'needs Docker and src/vpd/build')
class CurveTest(unittest.TestCase):
    def dump(self, peak, avg, **settings):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(os.path.join(OUT, 'bin', 'vpd'), d)
            shutil.copytree(os.path.join(OUT, 'lib'), os.path.join(d, 'lib'))
            with open(os.path.join(d, 'e.conf'), 'w') as f:
                f.write(''.join(f'{k}={v}\n' for k, v in settings.items()))
            r = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/arm64', '-v', f'{d}:/w', '-w', '/w',
                                'debian:bookworm-slim', 'sh', '-c',
                                f'LD_LIBRARY_PATH=/w/lib ./vpd --dump-curve {peak},{avg} --config e.conf'],
                               capture_output=True, text=True, timeout=300)
            self.assertEqual(r.returncode, 0, r.stderr)
        rows = [json.loads(line) for line in r.stdout.splitlines()]
        return rows[0], [p for p in rows[1:] if 'x' in p]

    @staticmethod
    def point(points, nits):
        """The LUT point nearest `nits` of input."""
        return min(points, key=lambda p: abs(p['x'] - nits))

    @classmethod
    def at(cls, points, nits):
        """The display's light at the LUT point nearest `nits` of input."""
        return cls.point(points, nits)['nits']

    def test_hdr10plus_film_curve(self):
        """An HDR10+ scene's own curve (a knee and Bezier anchors for a display of a named peak)
        is what the picture is mapped with (libplacebo's ST 2094-40, adapted to this display),
        whatever curve the settings name."""
        base = dict(display_peak=140, display_black=0.005, gamma='2.2')
        def film(target, kx, ky, anchors):
            d = dict(hpc_n=len(anchors), hpc_target=target, hpc_kx=kx / 1023, hpc_ky=ky / 1023)
            d.update({f'hpc_a{i + 1}': a / 255 for i, a in enumerate(anchors)})
            return d
        # a scene of 624 nits as a film sent it (seen 2026-12-15), for a 416-nit display
        real = film(416, 40, 60, [35, 70, 106, 141, 173, 197, 208, 221, 233])
        _, own = self.dump(624, 3, curve='st2094-40', **base)
        _, got = self.dump(624, 3, curve='st2094-40', **base, **real)
        self.assertAlmostEqual(self.at(got, 100), 66.2, delta=1.0)
        self.assertAlmostEqual(self.at(own, 100), 60.0, delta=1.0)
        self.assertAlmostEqual(self.at(got, 624), 140, delta=0.5)
        light = [p['nits'] for p in got if 0.5 <= p['x'] <= 624]
        self.assertTrue(all(b >= a - 0.02 * a for a, b in zip(light, light[1:])), 'the curve rises')
        # the same curve for a display at its own target: the film's curve as it is, the knee
        # (40, 60 of 1023: 24.4 nits of the scene to 24.4 of the display) scaled in a straight line
        # (a display with no black of its own: its black lifts the shadows of any curve)
        _, at = self.dump(624, 3, curve='st2094-40', **dict(base, display_peak=416, display_black=0), **real)
        self.assertAlmostEqual(self.point(at, 12)['want'] / self.point(at, 12)['x'], 60 / 1023 * 416 / (40 / 1023 * 624), delta=0.03)
        # whatever curve the settings name, the film's is the one used
        _, other = self.dump(624, 3, curve='bt2390', **base, **real)
        for x in (3, 30, 100, 300):
            self.assertAlmostEqual(self.point(other, x)['want'], self.point(got, x)['want'], delta=0.01)
        # the settings' curve, which the film's replaces, has no say in the picture: the same
        # gains and light whatever it is, down to the shadows (the room kept for them is the
        # film's curve's own), and the lift the film's curve asks for is reached from ten times
        # the display's black up
        ref = [(p['gain'], p['nits']) for p in got]
        for cv in ('clip', 'spline', 'bt2390'):
            _, o = self.dump(624, 3, curve=cv, **base, **real)
            self.assertEqual([(p['gain'], p['nits']) for p in o], ref, f'Curve {cv}')
        for x in (0.05, 0.1, 0.2, 1):
            p = self.point(got, x)
            self.assertAlmostEqual(p['nits'], p['want'], delta=0.01 * p['want'], msg=f'{x} nits in')
        # a scene without a curve of its own, while the film's others hold their room: the
        # picture an HDR10 film gets with that settings' curve
        for cv in ('clip', 'bt2390'):
            _, hdr10 = self.dump(624, 3, curve=cv, **base)
            _, held = self.dump(624, 3, curve=cv, hp_room=1.8, **base)
            for a, b in zip(hdr10, held):
                if a['x'] >= 0.01:
                    self.assertAlmostEqual(a['nits'], b['nits'], delta=0.02 * a['nits'], msg=f'Curve {cv}, {a["x"]} nits in')
        # a scene of the film that sends no curve (hp_plain, as hp_curve 2 marks it): the curve
        # ST 2094-40 makes itself, the same gains and light whatever curve the settings name
        _, form = self.dump(624, 3, curve='st2094-40', **base)
        _, ref = self.dump(624, 3, curve='spline', hp_plain=1, **base)
        for a, b in zip(ref, form):
            self.assertAlmostEqual(a['want'], b['want'], delta=1e-4 * max(b['want'], 1e-3))
        for cv in ('clip', 'bt2390'):
            _, o = self.dump(624, 3, curve=cv, hp_plain=1, **base)
            self.assertEqual([(p['gain'], p['nits']) for p in o], [(p['gain'], p['nits']) for p in ref], f'Curve {cv}')
        # a film's "as it is" curve (no knee, anchors in a straight line) for a scene below its target
        line = film(416, 0, 0, [26, 51, 77, 103, 128, 154, 179, 205, 231])
        _, lin = self.dump(176, 3, curve='st2094-40', **base, **line)
        self.assertAlmostEqual(self.at(lin, 176), 140, delta=0.5)
        self.assertGreater(self.at(lin, 30), 30)
        self.assertLess(self.at(lin, 30), 40)

    @staticmethod
    def pq(nits):
        m1, m2, c1, c2, c3 = 2610 / 16384, 2523 / 4096 * 128, 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
        y = (max(nits, 0) / 10000) ** m1
        return ((c1 + c2 * y) / (1 + c3 * y)) ** m2

    @staticmethod
    def hermite(x, X, Y, S):
        """Dolby's curve: two Hermite segments through three anchors, straight beyond (PQ)."""
        if x <= X[0]:
            return Y[0] + S[0] * (x - X[0])
        if x >= X[2]:
            return Y[2] + S[2] * (x - X[2])
        g = 1 if x > X[1] else 0
        h = X[g + 1] - X[g]
        t = (x - X[g]) / h
        return (Y[g] * (2 * t ** 3 - 3 * t ** 2 + 1) + h * (t - 2 * t ** 2 + t ** 3) * S[g] +
                Y[g + 1] * (3 * t ** 2 - 2 * t ** 3) + h * (t ** 3 - t ** 2) * S[g + 1])

    def test_dolby_vision_curve(self):
        """A standard Dolby Vision shot is mapped with Dolby's own curve for it, whatever curve
        the settings name: the reference anchors and slopes for that shot's level 1 and that
        display (CM v2.9), within 1 of 4096 PQ codes."""
        cases = [  # level 1 (min, max, avg), display peak, display black; the reference x, y, slopes
            ((62, 3079, 1200), 93.8379, 0.0, (0.015137, 0.292969, 0.751709), (0.000000, 0.250683, 0.501709),
             (0.814114, 0.957714, 0.299436)),
            ((0, 3400, 1700), 319.8025, 0.012933, (0.000000, 0.415039, 0.830078), (0.024414, 0.351070, 0.628662),
             (0.619445, 0.936031, 0.447339)),
            # a shot whose darkest part is well above black: its contrast below the average kept
            ((347, 3071, 850), 319.8025, 0.0, (0.084717, 0.207520, 0.749756), (0.076943, 0.199746, 0.628662),
             (1.000000, 0.992227, 0.625701)),
            # dark shots on a display with a black of its own: lifted by it
            ((0, 2500, 150), 319.8025, 0.004732, (0.000000, 0.036621, 0.610352), (0.014648, 0.051270, 0.625000),
             (1.000000, 1.014648, 1.000000)),
            ((30, 1500, 200), 174.9223, 0.004732, (0.007324, 0.048828, 0.366211), (0.014648, 0.056152, 0.373535),
             (1.000000, 1.007324, 1.000000)),
            # a shot inside the display's range: as it is
            ((0, 2400, 1000), 319.8025, 0.0, (0.0, 0.244141, 0.585938), (0.0, 0.244141, 0.585938), (1, 1, 1)),
        ]
        for (mn, mx, avg), peak, black, X, Y, S in cases:
            dv = dict(dvc_min=mn, dvc_max=mx, dvc_avg=avg, display_peak=peak, display_black=black)
            _, pts = self.dump(1000, 10, curve='bt2390', **dv)
            for p in pts:
                if p['x'] < 0.05:
                    continue
                want = min(self.hermite(self.pq(p['x']), X, Y, S), self.pq(peak))
                self.assertAlmostEqual(self.pq(p["want"]) * 4096, want * 4096, delta=1,
                                       msg=f'level 1 {mn} {mx} {avg}, {peak} nits: {p["x"]:.3f} nits in')
            # As Curve, or a picture without level 1: the settings' curve
            _, off = self.dump(1000, 10, curve='bt2390', **dict(dv, dv_curve=0))
            _, plain = self.dump(1000, 10, curve='bt2390', display_peak=peak, display_black=black)
            self.assertEqual([p['want'] for p in off], [p['want'] for p in plain])
            # the settings' curve, which Dolby's replaces, has no say in the picture: the same
            # gains and light whatever it is, down to the shadows (the room kept for them is
            # this curve's own)
            ref = [(p['gain'], p['nits']) for p in pts]
            for other in ('clip', 'spline'):
                _, got = self.dump(1000, 10, curve=other, **dv)
                self.assertEqual([(p['gain'], p['nits']) for p in got], ref, f'Curve {other}')

    def test_rounding_stays_within_a_gain_step(self):
        # The gain is a whole number rounded to nearest, so on dim displays and with a large lift the
        # light may step DOWN between neighbouring points (each point can be half a gain step off, in
        # opposite directions). A rounding that never steps down was tried and ratchets the highlights
        # up by 17 to 100 % in light: worse. This pins the bound so it cannot grow unnoticed: a drop is
        # at most one gain step (1 / gain) of the lower point's light. Measured worst today: 0.67.
        for peak in (20, 48, 100, 200):
            for src in (1000, 4000, 10000):
                for settings in ({}, {'light': 1}, {'brightness': 2, 'shadow_lift': 1, 'dark_boost': 0.75}):
                    _, pts = self.dump(src, 20, display_peak=peak, **settings)
                    for a, b in zip(pts, pts[1:]):
                        if b['nits'] < a['nits']:
                            self.assertLessEqual((a['nits'] - b['nits']) / b['nits'] * b['gain'], 1.0,
                                                 f'{peak} {src} {settings}: {a} {b}')

    def test_monotonic(self):
        for settings in ({}, {'brightness': 1}, {'brightness': -1}, {'gamma': '2.4'}, {'gamma': 'bt1886'},
                         {'display_peak': 50}):
            _, pts = self.dump(1000, 20, **settings)
            out = [p['nits'] for p in pts]
            # the gain is a whole number: at white a step of it is up to 0.5 % of the light
            self.assertTrue(all(b >= a * 0.995 - 1e-3 for a, b in zip(out, out[1:])), settings)

    def test_brightness_remaps(self):
        _, flat = self.dump(1000, 20, display_peak=200)
        _, up = self.dump(1000, 20, display_peak=200, brightness=1)
        _, down = self.dump(1000, 20, display_peak=200, brightness=-1)
        # brighter: the midtones rise, and the highlights below the peak stay apart and below white
        self.assertGreater(self.at(up, 20), 1.3 * self.at(flat, 20))
        self.assertLess(self.at(up, 600), self.at(up, 900) - 2)
        self.assertLess(self.at(up, 600), 195)
        self.assertAlmostEqual(self.at(up, 1000), 200, delta=2)
        # darker: lower everywhere, and the scene's peak still reaches white (500 nits > the display's 200)
        self.assertLess(self.at(down, 20), 0.8 * self.at(flat, 20))
        self.assertAlmostEqual(self.at(down, 1000), 200, delta=2)

    def test_display_black_once(self):
        ref = self.dump(1000, 20, display_peak=200, display_black=0.005, gamma='bt1886')[1]
        for gamma in ('2.2', '2.4'):
            pts = self.dump(1000, 20, display_peak=200, display_black=0.005, gamma=gamma)[1]
            for nits in (0.01, 0.02, 0.05, 0.2, 1, 20, 500):
                want = self.at(ref, nits)
                self.assertAlmostEqual(self.at(pts, nits), want, delta=max(0.02 * want, 0.001),
                                       msg=f'gamma {gamma} at {nits} nits')

    def test_black_zero_is_the_kernels_table(self):
        # no black, no scale: gamma 2.2 is the kernel's own curve; the picture is as before
        pts = self.dump(1000, 20, display_peak=200, display_black=0, gamma='2.2')[1]
        self.assertAlmostEqual(self.at(pts, 1000), 200, delta=1)
        self.assertLess(self.at(pts, 0.01), 0.02)

    def test_gain_floor(self):
        # light modulation on: the output curve is scaled for the 20-nit floor (out_scale 8),
        # so white sits at 1250 nits of its input: the highlights above it need gains below 64
        head, pts = self.dump(4000, 50, display_peak=100, light=1, display_black=0)
        self.assertAlmostEqual(head['out_scale'], 8, delta=0.01)   # 156.25 / 20, on a point of the curve
        self.assertLess(self.at(pts, 1500), self.at(pts, 2500) - 1)
        self.assertLess(self.at(pts, 2500), self.at(pts, 4000) - 1)
        self.assertAlmostEqual(self.at(pts, 4000), 100, delta=3)   # a gain near 20: steps of 2.5 %
        # gain_min 64 (the engine before): white from 1274 nits up
        _, old = self.dump(4000, 50, display_peak=100, light=1, gain_min=64, display_black=0)
        self.assertEqual(self.at(old, 1500), self.at(old, 2500))
        # a display above 157 nits without light modulation never needed them: the same curve
        # (with no black: a display's black brings room for the curve's lift, and gains below 64 with it)
        _, a = self.dump(4000, 50, display_peak=200, display_black=0)
        _, b = self.dump(4000, 50, display_peak=200, gain_min=64, display_black=0)
        self.assertEqual([p['gain'] for p in a], [p['gain'] for p in b])
    def test_room_for_the_curves_lift_in_any_scene(self):
        # the spline lifts the shadows most in a scene that fits the display: the gains reach it there
        # too (they did for a scene of 1000 nits alone, and this one came out 14 % dark at 0.1 nits)
        for peak in (150, 1000, 4000):
            _, pts = self.dump(peak, 10, display_peak=200, display_black=0.005, curve='spline')
            for x in (0.06, 0.1, 0.2):
                p = self.point(pts, x)
                self.assertAlmostEqual(p['nits'], p['want'], delta=0.03 * p['want'], msg=f'scene {peak}, {x} nits')

    def test_a_darkening_trim_needs_no_room(self):
        # a trim that only darkens asks for no room in the shadows, whatever the display's black
        for black in (0.005, 0.02, 0.05):
            plain, _ = self.dump(1000, 10, display_peak=140, display_black=black)
            trim, _ = self.dump(1000, 10, display_peak=140, display_black=black, trim_s=0.95)
            self.assertEqual(trim['out_scale'], plain['out_scale'], f'black {black}')

    def test_trim_before_the_limit_with_room(self):
        # Dolby's curve above the shot's max, with a trim that needs room in the shadows (an offset) and
        # darkens the top (a slope): the trim comes before the display's limit, so the curve goes on to
        # white as it does without the room (it stopped at the trimmed peak, 153 nits of 200)
        shot = dict(display_peak=200, display_black=0.005, dv_curve=1, dvc_min=0, dvc_max=2600, dvc_avg=1500)
        for own in (0, 1):
            head, pts = self.dump(1000, 10, trim_s=0.9, trim_o=0.03, trim_own=own, **shot)
            plain, _ = self.dump(1000, 10, **shot)
            self.assertGreater(head['out_scale'], plain['out_scale'] * 1.5, 'the trim holds room')
            self.assertAlmostEqual(self.at(pts, 5000), 200, delta=2, msg=f'own {own}')
            self.assertGreater(self.at(pts, 940), self.at(pts, 312) + 20, msg=f'own {own}')

    def test_dolby_highlights_from_the_picture(self):
        # Dolby's curve for a shot whose max (code 2650, about 380 nits) the picture goes above, to PQ 0.70
        # (about 620 nits): with that level given, white is reached there and not at the film's max; the
        # shot's average and below stay where they were, what lies between comes down. A level under
        # the film's max changes nothing.
        shot = dict(display_peak=140, display_black=0.005, dv_curve=1, dvc_min=0, dvc_max=2650, dvc_avg=1400)
        _, film = self.dump(1000, 10, **shot)
        _, pic = self.dump(1000, 10, dv_over=0.70, **shot)
        self.assertAlmostEqual(self.at(film, 391), 140, delta=1)            # white from the film's max
        self.assertLess(self.at(pic, 391), 120)
        self.assertLess(self.at(pic, 469), 130)
        self.assertGreater(self.at(pic, 469), self.at(pic, 391) + 5)        # detail above the film's max
        self.assertAlmostEqual(self.at(pic, 625), 140, delta=1.5)
        for x in (1, 5, 16):
            self.assertAlmostEqual(self.at(pic, x), self.at(film, x), delta=0.01 * self.at(film, x), msg=f'{x} nits')
        self.assertLess(self.at(pic, 98), self.at(film, 98))
        self.assertGreater(self.at(pic, 98), 0.85 * self.at(film, 98))
        light = [p['nits'] for p in pic]
        self.assertTrue(all(b >= a - 1e-6 for a, b in zip(light, light[1:])), 'rises throughout')
        _, under = self.dump(1000, 10, dv_over=0.60, **shot)
        self.assertEqual([p['gain'] for p in under], [p['gain'] for p in film])

    def test_white_is_exact_on_a_dim_display(self):
        # white sits on a point of the output curve: the peak comes out at the display's peak
        for peak in (40, 60, 100, 140):
            head, pts = self.dump(1000, 20, display_peak=peak, display_black=0)
            self.assertAlmostEqual(self.at(pts, 1000), peak, delta=0.004 * peak, msg=f'display {peak}')
            self.assertGreaterEqual(head['out_scale'], 156.25 / peak - 1e-3)

    def test_shadow_headroom(self):
        # a display at or below 157 nits could show no shadow brighter than its input; Brightness asks for more
        _, flat = self.dump(1000, 20, display_peak=100, display_black=0)
        _, up = self.dump(1000, 20, display_peak=100, display_black=0, brightness=1)
        for nits in (0.5, 2, 5):
            self.assertGreater(self.at(up, nits), 1.5 * self.at(flat, nits), f'at {nits} nits')

    def test_trim_room_in_the_shadows(self):
        # A Dolby Vision trim that lifts the shadows: the gains reach it (measured on the Cube
        # 2026-12-15 without the room: the picture below 2 nits was left as it was). The trim is
        # the one read from a disc, as it comes out for a 140-nit display.
        m1, m2, c1, c2, c3 = 2610 / 16384, 2523 / 4096 * 128, 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
        def pq(n):
            y = (max(n, 0) / 10000) ** m1
            return ((c1 + c2 * y) / (1 + c3 * y)) ** m2
        def nits(e):
            x = e ** (1 / m2)
            return 10000 * (max(x - c1, 0) / (c2 - c3 * x)) ** (1 / m1)
        sl, of, pw = 0.8514, 0.0047, 0.9025
        base = dict(display_peak=140, display_black=0.005, shadow_lift=0.25)
        h0, off = self.dump(1200, 5, **base)
        h1, on = self.dump(1200, 5, trim_s=sl, trim_o=of, trim_p=pw, **base)
        self.assertGreater(h1['out_scale'], 1.9 * h0['out_scale'])
        self.assertLessEqual(h1['out_scale'], 4 * h0['out_scale'] + 1e-6)
        for a, b in zip(off, on):
            if not 0.02 <= a['x'] <= 1200:
                continue
            want = min(140, nits(min(1, max(0, pq(a['nits']) * sl + of)) ** pw))
            self.assertAlmostEqual(b['nits'], want, delta=0.04 * want + 0.002, msg=f"at {a['x']} nits of input")
        self.assertGreater(self.at(on, 0.15), 1.4 * self.at(off, 0.15))
        # the room is the trim's alone: a trim that asks for next to nothing (but gets room) leaves
        # the picture as it is without one, also where the gains are at their ceiling
        h3, same = self.dump(1200, 5, trim_p=0.9999, **base)
        self.assertGreater(h3['out_scale'], h0['out_scale'])
        for a, b in zip(off, same):
            if 0.02 <= a['x'] <= 1200:
                self.assertAlmostEqual(b['nits'], a['nits'], delta=0.02 * a['nits'] + 0.001, msg=f"at {a['x']} nits of input")
        # a trim that only darkens needs no room: the output curve is the one without it
        h2, _ = self.dump(1200, 5, trim_s=0.9, trim_o=0, trim_p=1.1, **base)
        self.assertEqual(h2['out_scale'], h0['out_scale'])

    def test_room_for_the_lift_toward_black(self):
        # a display's black above zero lifts the curve's shadows; the gains reach it from ten
        # times the black up (they did not: the output scale took the settings' lifts alone)
        for peak in (48, 140, 200):
            for black, lift in ((0.005, 0), (0.005, 0.25), (0.02, 0)):
                head, pts = self.dump(1000, 5, display_peak=peak, display_black=black, shadow_lift=lift)
                for p in pts:
                    if 10 * black <= p['x'] <= 100:
                        self.assertAlmostEqual(p['nits'], p['want'], delta=0.03 * p['want'] + 0.002,
                                               msg=f"display {peak}, black {black}, lift {lift}: at {p['x']} nits of input")
        # no black, no lift: no room taken (the output curve as before)
        h0, _ = self.dump(1000, 5, display_peak=140, display_black=0)
        self.assertAlmostEqual(h0['out_scale'], 156.25 / 140, delta=0.03)
        # the room is at most 2: a very high black is reached only so far
        h1, _ = self.dump(1000, 5, display_peak=140, display_black=0.005)
        h2, _ = self.dump(1000, 5, display_peak=140, display_black=0.5)
        self.assertGreater(h1['out_scale'], 1.1 * h0['out_scale'])
        self.assertLessEqual(h2['out_scale'], 2.4 * h0['out_scale'])

    def test_peak_floor_on_a_dim_display(self):
        # a scene that fits a 50-nit display is shown as it is (the 92-nit floor compressed it)
        _, pts = self.dump(45, 5, display_peak=50, display_black=0)
        for nits in (1, 10, 30, 44):
            p = self.point(pts, nits)
            self.assertAlmostEqual(p['nits'], p['x'], delta=0.03 * p['x'], msg=f'at {nits} nits')

    def test_dark_scene_boost(self):
        head, off = self.dump(30, 3, display_peak=100, display_black=0)
        self.assertEqual(head['boost_ev'], 0)
        head, on = self.dump(30, 3, display_peak=100, display_black=0, dark_boost=0.5)
        self.assertAlmostEqual(head['boost_ev'], 0.5 * 1.737, delta=0.01)   # half of log2(100 / 30)
        for nits in (1, 5, 20):
            self.assertAlmostEqual(self.at(on, nits) / self.at(off, nits), 2 ** head['boost_ev'], delta=0.12,
                                   msg=f'at {nits} nits')
        # brighter than its input: only with the output curve's headroom (a 100-nit display showed at most 1x)
        p = self.point(on, 5)
        self.assertGreater(p['nits'], 1.7 * p['x'])
        self.assertLess(self.at(on, 30), 100)
        out = [p['nits'] for p in on]
        self.assertTrue(all(b >= a * 0.995 - 1e-3 for a, b in zip(out, out[1:])))
        # at most 2 stops x the setting; none for a scene at or above the display's peak
        self.assertAlmostEqual(self.dump(2, 0.5, display_peak=100, dark_boost=0.5)[0]['boost_ev'], 1.0, delta=0.001)
        self.assertEqual(self.dump(400, 20, display_peak=100, dark_boost=1)[0]['boost_ev'], 0)

    def test_knee_settings(self):
        base = [p['nits'] for p in self.dump(1000, 20, display_peak=200)[1]]
        for settings in ({'slope_tuning': 3}, {'knee_min': 0.2, 'knee_max': 0.7}, {'knee_default': 0.6}):
            out = [p['nits'] for p in self.dump(1000, 20, display_peak=200, **settings)[1]]
            self.assertTrue(all(b >= a * 0.995 - 1e-3 for a, b in zip(out, out[1:])), settings)
            self.assertAlmostEqual(out[-1], 200, delta=2, msg=settings)
        steep = [p['nits'] for p in self.dump(1000, 20, display_peak=200, slope_tuning=3)[1]]
        self.assertNotEqual(base, steep)

    def test_hdr10_output_curve_is_pq(self):
        # gamma pq: the signal is SMPTE ST 2084 of the tone mapped light, to the display's peak
        m1, m2 = 2610 / 16384, 2523 / 4096 * 128
        c1, c2, c3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32

        def pq(nits):
            y = (max(nits, 0) / 10000) ** m1
            return ((c1 + c2 * y) / (1 + c3 * y)) ** m2
        for peak, src in ((600, 4000), (1000, 4000), (150, 1000)):
            _, sdr = self.dump(src, 20, display_peak=peak, display_black=0, gamma='2.4')
            _, hdr = self.dump(src, 20, display_peak=peak, display_black=0, gamma='pq')
            for a, b in zip(sdr, hdr):
                # the same light on the display either way: only the encoding differs
                self.assertAlmostEqual(b['nits'], a['nits'], delta=max(0.03 * a['nits'], 0.01),
                                       msg=f"display {peak}, {a['x']:.3g} nits in")
                if a['nits'] > 0.05:
                    self.assertAlmostEqual(b['v'], pq(b['nits']), delta=0.004, msg=f"display {peak}")
            self.assertAlmostEqual(hdr[-1]['v'], pq(peak), delta=0.003, msg='the peak is the display\'s, in PQ')
            self.assertAlmostEqual(self.at(hdr, src), peak, delta=0.01 * peak)

    def test_shadow_lift(self):
        _, flat = self.dump(1000, 20, display_peak=200, display_black=0)
        _, up = self.dump(1000, 20, display_peak=200, display_black=0, shadow_lift=1)
        for nits in (0.05, 0.3, 0.9):     # in full below 1 nit
            self.assertAlmostEqual(self.at(up, nits) / self.at(flat, nits), 2, delta=0.08, msg=f'at {nits} nits')
        mid = self.at(up, 2.2) / self.at(flat, 2.2)
        self.assertTrue(1.1 < mid < 1.9, f'tapering between 1 and 5 nits: {mid}')
        for nits in (6, 50, 900):         # none from 5 nits
            self.assertAlmostEqual(self.at(up, nits), self.at(flat, nits), delta=0.01 * self.at(flat, nits))
        out = [p['nits'] for p in up]
        self.assertTrue(all(b >= a * 0.995 - 1e-4 for a, b in zip(out, out[1:])), 'still increasing')
        # on a dim display too: the output curve's headroom grows with the setting
        _, dflat = self.dump(60, 5, display_peak=60, display_black=0)
        _, dup = self.dump(60, 5, display_peak=60, display_black=0, shadow_lift=1)
        self.assertAlmostEqual(self.at(dup, 0.5) / self.at(dflat, 0.5), 2, delta=0.08)

    def test_cm40_mid_contrast_and_clip(self):
        # Dolby's own curve for a 4.0 shot: the slope at the middle anchor moves by trim_mid, the
        # anchors stay; the clip trim moves the shot's max (dvc_max as the engine makes it)
        base = dict(display_peak=94, display_black=0, dv_curve=1, dvc_min=6, dvc_max=3400, dvc_avg=1500)
        pq = lambda n: ((3424 / 4096 + 2413 / 128 * (n / 1e4) ** (2610 / 16384)) / (1 + 2392 / 128 * (n / 1e4) ** (2610 / 16384))) ** (2523 / 32)
        def slope(pts, code):
            i = min(range(len(pts)), key=lambda k: abs(pq(pts[k]['x']) * 4096 - code))
            a, b = pts[i - 1], pts[i + 1]
            return (pq(b['want']) - pq(a['want'])) / (pq(b['x']) - pq(a['x']))
        plain, low = self.dump(1000, 20, **base)[1], self.dump(1000, 20, **base, trim_mid=-0.365)[1]
        self.assertAlmostEqual(slope(low, 1500) - slope(plain, 1500), -0.365, delta=0.05)
        for code in (1500, 3400):
            at = lambda pts: min(pts, key=lambda p: abs(pq(p['x']) * 4096 - code))['want']
            self.assertAlmostEqual(pq(at(low)), pq(at(plain)), delta=0.004, msg=f'the anchor at {code}')

    def test_shadow_depth(self):
        for curve in ('bt2390', 'spline'):
            base = dict(display_peak=140, display_black=0.005, curve=curve)
            plain, half, deep = (self.dump(1000, 20, **base, **s)[1]
                                 for s in ({}, {'shadow_depth': 0.5}, {'shadow_depth': 1}))
            none = self.dump(1000, 20, display_peak=140, display_black=0, curve=curve)[1]
            for nits in (0.05, 0.1, 0.3):
                a, b, c = (self.at(x, nits) for x in (plain, half, deep))
                self.assertTrue(a > b > c, f'{curve} at {nits} nits: {a} {b} {c}')
                # in full: the light of the curve for a display with no black of its own
                self.assertAlmostEqual(c / self.at(none, nits), 1, delta=0.05, msg=f'{curve} at {nits} nits')
            # the rest of the picture stays: the spline's middle goes down by some 3 % (its slope
            # follows the display's range), BT.2390's by less than 1 %
            for nits in (50, 200, 1000):
                self.assertAlmostEqual(self.at(deep, nits) / self.at(plain, nits), 1,
                                       delta=0.04 if curve == 'spline' else 0.01, msg=f'{curve} at {nits} nits')
            out = [p['nits'] for p in deep]
            self.assertTrue(all(b >= a * 0.995 - 1e-4 for a, b in zip(out, out[1:])), 'never falling')
            _, lift = self.dump(1000, 20, **base, shadow_depth=1, shadow_lift=1)
            self.assertGreater(self.at(lift, 0.3), 1.7 * self.at(deep, 0.3), 'Shadow Lift still works')

    def test_curve_knobs_reach_their_curves(self):
        def curve(**settings):
            return [p['nits'] for p in self.dump(1000, 20, display_peak=200, **settings)[1]]
        for name, knob, a, b in (('reinhard', 'contrast', 0.2, 0.8), ('bt2390', 'knee_offset', 0.6, 1.6),
                                 ('mobius', 'linear_knee', 0.15, 0.6), ('spline', 'slope_offset', 0.05, 0.8)):
            lo, hi = curve(curve=name, **{knob: a}), curve(curve=name, **{knob: b})
            self.assertNotEqual(lo, hi, f'{name}: {knob} changes the curve')
            for out in (lo, hi):
                self.assertTrue(all(y >= x * 0.995 - 1e-3 for x, y in zip(out, out[1:])), f'{name} {knob}')
                self.assertAlmostEqual(out[-1], 200, delta=2, msg=f'{name} {knob}')
        for name in ('st2094-10', 'mobius'):
            self.assertAlmostEqual(curve(curve=name)[-1], 200, delta=2, msg=name)


if __name__ == '__main__':
    unittest.main(verbosity=1)
