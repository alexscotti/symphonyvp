#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpd's look-ahead engine on a synthetic recording, through `vpd --replay`
(the aarch64 build, run in an arm64 container; skipped without Docker or a
build of src/vpd/out):

  a dim scene (peak ~213 nits), a highlight (~1055 nits) in frames 48-59 of
  the same scene, a cut to a bright scene at frame 110.

With lookahead 12 the curve's peak rises across the 12 frames before the
highlight with no step, holds at the highlight's level from its first frame
to its last, falls without a step after it, and the cut changes it on the cut
frame; with lookahead 0 (the reactive engine) it lags the highlight.

  python3 tests/test_vpd_lookahead.py
"""
import gzip
import json
import math
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, '..', 'src', 'vpd', 'out')


def recording(path):
    with open(path, 'w') as f:
        for i in range(130):
            h = [0] * 128
            if i < 110:
                h[30], h[74] = 1000000, 2000
                if 48 <= i < 60:
                    h[96] = 3000
            else:
                h[60], h[90] = 1000000, 4000
            f.write(json.dumps({'f': i, 't': i / 24, 'h': h}) + '\n')


@unittest.skipUnless(shutil.which('docker') and os.path.exists(os.path.join(OUT, 'bin', 'vpd')),
                     'needs Docker and src/vpd/build')
class LookaheadTest(unittest.TestCase):
    def replay(self, lookahead, frames=None, **settings):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(os.path.join(OUT, 'bin', 'vpd'), d)
            shutil.copytree(os.path.join(OUT, 'lib'), os.path.join(d, 'lib'))
            if frames is None:
                recording(os.path.join(d, 'rec.jsonl'))
            else:
                with open(os.path.join(d, 'rec.jsonl'), 'w') as f:
                    f.write(''.join(json.dumps(x) + '\n' for x in frames))
            with open(os.path.join(d, 'e.conf'), 'w') as f:
                f.write(f'smoothing=20\nscene_low=1\nscene_high=3\nlookahead={lookahead}\n')
                f.write(''.join(f'{k}={v}\n' for k, v in settings.items()))
            r = subprocess.run(['docker', 'run', '--rm', '--platform', 'linux/arm64', '-v', f'{d}:/w', '-w', '/w',
                                'debian:bookworm-slim', 'sh', '-c',
                                'LD_LIBRARY_PATH=/w/lib ./vpd --replay rec.jsonl --config e.conf'],
                               capture_output=True, text=True, timeout=300)
            self.assertEqual(r.returncode, 0, r.stderr)
        return {d['f']: d for d in map(json.loads, r.stdout.splitlines()) if 'f' in d}

    def test_lookahead(self):
        react, la = self.replay(0), self.replay(12)
        self.assertEqual(len(la), 130, 'every frame comes out (the window is flushed)')
        sp = [la[i]['sp'] for i in range(130)]
        self.assertLess(react[48]['sp'], 300, 'reactive: lags the highlight')
        # risen to over the frames whose opened peak is known: lookahead less la_open - 1 (12 - 2)
        self.assertAlmostEqual(sp[37], sp[30], delta=1, msg='before the window reaches it: unchanged')
        rise = [sp[i + 1] - sp[i] for i in range(37, 48)]
        self.assertTrue(all(r > 0 for r in rise), 'rises on every frame before the highlight')
        self.assertLess(max(rise), 0.15 * sp[48], 'no step')
        self.assertTrue(all(abs(sp[i] - sp[48]) < 1 for i in range(48, 60)), 'holds through the highlight')
        self.assertGreater(sp[48], 1000)
        fall = [sp[i] - sp[i + 1] for i in range(59, 100)]
        self.assertTrue(all(f >= -0.5 for f in fall) and max(fall) < 0.12 * sp[59], 'falls without a step')
        self.assertEqual((la[110]['cut'], round(la[110]['sp'])), (1, round(react[110]['sp'])), 'the cut on its frame')

    @staticmethod
    def hist(**bins):
        h = [0] * 128
        for b, n in bins.items():
            h[int(b[1:])] = n
        return h

    def test_scene_break_threshold(self):
        # a change of brightness that is not a full cut (2.3 % PQ of average), with a brighter highlight after it
        # the picture spread over 24 bins, so moving it 3 bins is no picture cut (vpd's PICTURE_CUT)
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b74=3000, **{f'b{b}': 40000 for b in range(20, 44)}) if i < 60
                   else self.hist(b96=3000, **{f'b{b}': 40000 for b in range(23, 47)})} for i in range(100)]
        whole = self.replay(12, frames)                 # la_cut 1: one scene, the curve rises to the highlight
        self.assertEqual(sum(whole[i]['cut'] for i in range(100)), 0, 'not a full cut')
        self.assertGreater(whole[57]['sp'], whole[40]['sp'] * 1.3)
        broken = self.replay(12, frames, la_cut=0.5)    # a new scene: nothing before it, all of it on its frame
        self.assertAlmostEqual(broken[57]['sp'], broken[40]['sp'], delta=1)
        self.assertGreater(broken[60]['sp'], broken[59]['sp'] * 2)
        self.assertAlmostEqual(broken[60]['sp'], whole[60]['sp'], delta=0.02 * whole[60]['sp'])

    def test_picture_cut_same_average(self):
        # a cut between two pictures of the same average (bins 30, and 20 + 40) and unlike highlights
        # (bin 100, then 74): the average alone sees no change; the histograms do, so it is a cut and
        # the curve is the new shot's on its first frame, not eased to over the next second
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, b100=3000) if i < 60
                   else self.hist(b20=500000, b40=500000, b74=3000)} for i in range(120)]
        for la in (0, 12):
            got = self.replay(la, frames)
            self.assertEqual(got[60]['cut'], 1, f'lookahead {la}')
            self.assertEqual(sum(got[i]['cut'] for i in range(120)), 1, f'lookahead {la}')
            self.assertAlmostEqual(got[60]['sp'], got[100]['sp'], delta=0.02 * got[100]['sp'], msg=f'lookahead {la}')
            self.assertGreater(got[59]['sp'], 2 * got[60]['sp'], f'lookahead {la}: the old shot keeps its own')
        off = self.replay(0, frames, scene_low=0, scene_high=0)     # Scene Cut Off: no cuts at all
        self.assertEqual(sum(off[i]['cut'] for i in range(120)), 0)

    def test_fade_is_not_a_cut_every_frame(self):
        # a fade to black and back, the picture (12 bins wide) gathering speed as a real fade does,
        # to 4 bins a frame (0.33, as far
        # as a picture cut each time): not a cut on every such frame. The average's own test still makes
        # two cuts of the 4-bin steps on the way out (as before the picture cut), and the first frame
        # back from black is one.
        steps = [1, 1, 2, 2, 3, 3] + [4] * 13
        out = [60]
        for d in steps:
            out.append(max(out[-1] - d, 1))
        back = list(reversed(out))
        def pic(lo):
            return self.hist(b100=3000, **{f'b{lo + k}': 80000 for k in range(12)})
        frames = [pic(60)] * 40 + [pic(x) for x in out[1:]] + [self.hist(b0=1000000)] * 20 + \
                 [pic(x) for x in back] + [pic(60)] * 30
        frames = [{'f': i, 't': i / 24, 'h': h} for i, h in enumerate(frames)]
        n, black = len(frames), 40 + len(steps)
        for la in (0, 12):
            got = self.replay(la, frames)
            cuts = [i for i in range(n) if got[i]['cut']]
            self.assertLessEqual(len([i for i in cuts if i < black]), 2, f'lookahead {la}: fading out {cuts}')
            self.assertLessEqual(len([i for i in cuts if i >= black + 20]), 3, f'lookahead {la}: fading in {cuts}')

    def test_short_spikes_are_not_risen_to(self):
        # a spike in the peak (bin 100) lasting 1 or 2 frames is not risen to or fallen from: the curve
        # holds (vpd's LA_OPEN 3); one lasting 3 frames is, as before
        def shot(length):
            return [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, **{f'b{100 if 50 <= i < 50 + length else 74}': 3000})}
                    for i in range(100)]
        for length in (1, 2):
            got = self.replay(12, shot(length))
            sp = [got[i]['sp'] for i in range(100)]
            self.assertLess(max(sp) - min(sp[20:]), 1, f'{length} frame(s): {sp[40:60]}')
        got = self.replay(12, shot(3))
        self.assertGreater(got[50]['sp'], 3 * got[30]['sp'], '3 frames: risen to')

    def test_flare_is_risen_to_ahead(self):
        # a dim shot (bin 60 highlight) into which a flare (bin 110, a small area) bursts at frame 60: no
        # cut, and the curve rises to it across the window, never stepping in one frame. Stepping on
        # the flare's own frame instead makes the whole picture jump.
        def shot(hi):
            return [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, **{f'b{hi if i >= 60 else 60}': 3000})}
                    for i in range(100)]
        got = self.replay(12, shot(110))
        sp = [got[i]['sp'] for i in range(100)]
        self.assertEqual(sum(got[i]['cut'] for i in range(100)), 0)
        self.assertGreater(sp[57], 2 * sp[40], f'risen to ahead: {sp[40:61]}')
        steps = [sp[i + 1] / sp[i] for i in range(99)]
        self.assertLess(max(steps), 1.6, f'a step: {sp[40:61]}')

    def test_governor(self):
        # inside a shot (no cut) the highlight jumps from bin 60 to bin 110 with no look-ahead: the
        # curve sent changes by at most `governor` % a frame at the levels shown, and catches up;
        # off (0), it follows the engine. A cut is taken at once.
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, **{f'b{110 if i >= 60 else 60}': 3000})}
                  for i in range(160)]
        for g in (3, 5):
            got = self.replay(0, frames, governor=g)
            self.assertEqual(sum(got[i]['cut'] for i in range(160)), 0)
            steps = [got[i]['gstep'] for i in range(1, 160)]
            self.assertLessEqual(max(steps), 1.0001 * __import__('math').log1p(g / 100) + 0.002, f'governor {g}')
            self.assertGreater(max(got[i]['graw'] for i in range(160)), 2 * __import__('math').log1p(g / 100))
        off = self.replay(0, frames, governor=0)
        self.assertGreater(max(off[i]['gstep'] for i in range(160)), 0.1, 'off: the engine as it is')
        on = self.replay(0, frames, governor=3)
        self.assertAlmostEqual(on[159]['g50'], off[159]['g50'], delta=0.01 * off[159]['g50'], msg='caught up')
        cut = [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, b100=3000) if i < 60
                else self.hist(b20=500000, b40=500000, b74=3000)} for i in range(120)]
        got, off = self.replay(0, cut, governor=3), self.replay(0, cut, governor=0)
        self.assertEqual(got[60]['cut'], 1)
        self.assertAlmostEqual(got[60]['g50'], off[60]['g50'], delta=1e-4, msg='a cut: at once')

    def test_average_alone_is_no_cut(self):
        # a shot whose sky (bin 60) leaves the frame over two seconds, then one frame where a fifth of the
        # picture turns dark at once (something dark entering the shot): the average walks away
        # from the smoothed one and that frame crossed Scene Cut's line. No cut: the picture never moved
        # as far as a cut's (PICTURE_CUT), and the curve sent moves no more than the governor's rate.
        frames = []
        for i in range(120):
            sky = 450000 - 300000 * min(i, 100) / 100
            h = {'b60': int(sky), 'b30': int(1000000 - sky), 'b100': 3000 if 20 <= i < 26 else 0}
            if i >= 100:
                h['b30'] -= 200000
                h['b5'] = 200000
            frames.append({'f': i, 't': i / 24, 'h': self.hist(**{k: v for k, v in h.items() if v})})
        for la in (0, 21):
            got = self.replay(la, frames, governor=3)
            self.assertEqual([i for i in range(1, 120) if got[i]['cut']], [], f'lookahead {la}')
            self.assertLessEqual(max(got[i]['gstep'] for i in range(1, 120)), math.log1p(0.03) + 0.002, f'lookahead {la}')

    # 14 stretches of 21 frames, each after a gap (judged alone), and the cuts in them. Cuts between shots
    # of like histograms, cuts beside fast motion, through a dark frame and into motion; no cut at a
    # subtitle, light changing in a shot or through a fade, nor where PICTURE_CUT alone made one.
    FAST_CUTS = [10, 31, 52, 73, 94, 115, 121, 175, 184, 195, 203, 237, 262, 283]

    def test_cuts_from_the_frames_after(self):
        with gzip.open(os.path.join(HERE, 'data', 'cuts_fast.jsonl.gz'), 'rt') as f:
            frames = [json.loads(x) for x in f]
        def cuts(got):		# each stretch's first frame is a cut (the gap)
            return [i for i in sorted(got) if got[i]['cut'] and i % 21]
        self.assertEqual(cuts(self.replay(21, frames)), self.FAST_CUTS)
        # PICTURE_CUT, one frame against the one before, cannot
        self.assertNotEqual(cuts(self.replay(0, frames)), self.FAST_CUTS)

    def test_metadata_scenes(self):
        # standard Dolby Vision: one shot figure (L1 max) over a picture cut at frame 40, a new one at 80.
        # By default the metadata's cut alone; with meta_detect the picture's too. Without the figures
        # (Dolby Vision Peak off: no shots named) the picture's cut is found either way.
        frames = []
        for i in range(120):
            b = 30 if i < 40 else 70
            frames.append({'f': i, 't': i / 24, 'h': self.hist(**{f'b{b}': 1000000, f'b{b + 20}': 3000}),
                           'z': [b * 512 + (k % 16) * 900 * (1 if i < 40 else -1) + 20000 for k in range(144)],
                           'dvmax': 2800 if i < 80 else 3200})
        for la in (0, 21):
            def cuts(**kw):
                got = self.replay(la, frames, **kw)
                return [i for i in sorted(got) if got[i]['cut']]
            self.assertEqual(cuts(), [80], f'lookahead {la}')
            self.assertEqual(cuts(meta_detect=1), [40, 80], f'lookahead {la}')
            self.assertEqual(cuts(dv_peak=0), [40], f'lookahead {la}')

    def test_dolby_shot_with_the_same_max(self):
        # a new Dolby Vision shot whose level 1 max is the last shot's is a cut too: another average at
        # frame 30, other trims at frame 60 (the max alone told neither from the shot before)
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b70=3000), 'dvmin': 10, 'dvmax': 2800,
                   'dvavg': 1200 if i < 30 else 1500, 'dvsm': 3079,
                   'dvtr': [2081, 2048 if i < 60 else 1900, 2048, 2048, 2048, 2048]} for i in range(90)]
        for la in (0, 21):
            got = self.replay(la, frames)
            self.assertEqual([i for i in sorted(got) if got[i]['cut']], [30, 60], f'lookahead {la}')

    def test_dolby_highlights_from_the_picture(self):
        # Standard Dolby Vision, three shots with a level 1 max of code 2650 (bin 82). In the first, 0.5 % of the
        # picture is brighter (bin 90), brighter still (bin 94) in frames 30 to 44; in the second none is; the
        # third is as the first with the brighter frames 5 to 9 after its cut, inside the look-ahead of 10.
        # Dolby Vision Highlights, From the Picture (dv_top): a shot's curve is made for the picture's level
        # as the look-ahead has it at the shot's first frame, the same to the shot's end: brighter frames later
        # in the first shot do not move it (the curve would change inside the shot), the third shot's is the
        # brighter frames' from its first frame. The second shot's curve is the film's. Off: the film's for all.
        def frame(i):
            if i < 60 or i >= 120:
                bright = 30 <= i < 45 or 125 <= i < 130
                h = self.hist(b40=1000000, b80=20000, **{f'b{94 if bright else 90}': 5000})
            else:
                h = self.hist(b45=1000000, b80=20000)
            return {'f': i, 't': i / 24, 'h': h, 'dvmin': 10, 'dvmax': 2650, 'dvavg': 1450 if 60 <= i < 120 else 1300}
        frames = [frame(i) for i in range(180)]
        on, off = self.replay(10, frames, dv_top=1), self.replay(10, frames, dv_top=0)
        self.assertTrue(all('dvo' not in off[i] for i in off))
        film = 2650 / 4096
        self.assertAlmostEqual(on[0]['dvo'], 91 / 128 - 0.004, delta=0.006)       # the picture's level, 99.9 %
        self.assertGreater(on[0]['dvo'], film + 0.04)
        self.assertEqual({on[i]['dvo'] for i in range(60)}, {on[0]['dvo']}, 'one level for the whole shot')
        self.assertEqual({on[i]['c50'] for i in range(60)}, {on[0]['c50']}, 'and one curve')
        self.assertLess(on[10]['c50'], off[10]['c50'])                            # room made below white
        self.assertGreater(on[10]['c50'], 0.8 * off[10]['c50'])
        self.assertEqual(on[60]['cut'], 1)
        for i in (60, 90):                                                        # the second shot: the film's
            self.assertLess(on[i].get('dvo', 0), film)
            self.assertEqual(on[i]['c50'], off[i]['c50'])
        self.assertEqual(on[120]['cut'], 1)
        self.assertGreater(on[120]['dvo'], on[0]['dvo'] + 0.02)                   # the brighter frames, in reach at the cut
        self.assertEqual({on[i]['dvo'] for i in range(120, 180)}, {on[120]['dvo']})
        self.assertEqual({on[i]['c50'] for i in range(120, 180)}, {on[120]['c50']})

    def test_peak_from_the_picture_shown(self):
        # The capture reads a shot's peak short (bin 80 where the whole picture's is bin 86). The chip's
        # count of each frame comes with the frame shown two after it ("k": 0): the curve's peak goes up
        # to the picture's. The next shot, read right, is counted afresh: back to its own peak.
        def nits(e):
            m1, m2, c1, c2, c3 = 2610 / 16384, 2523 / 4096 * 128, 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
            x = e ** (1 / m2)
            return 10000 * (max(x - c1, 0) / (c2 - c3 * x)) ** (1 / m1)
        cap = lambda i: self.hist(b30=1000000, b80=3000) if i < 80 else self.hist(b50=1000000, b84=3000)
        full = lambda i: self.hist(b30=1000000, b86=3000) if i < 80 else self.hist(b50=1000000, b84=3000)
        frames = []
        for i in range(160):
            frames.append({'f': i, 't': i / 24, 'k': 1, 's': 1000 + i, 'h': cap(i)})
            if i >= 12:         # frame i - 10 is shown, with the count of frame i - 12
                frames.append({'f': i, 't': i / 24, 'k': 0, 's': 990 + i, 'h': full(i - 12)})
        got = self.replay(10, frames)
        self.assertEqual(sorted(got), list(range(160)), 'the shown records are not frames of their own')
        self.assertAlmostEqual(got[0]['sp'], nits(81 / 128), delta=0.02 * nits(81 / 128))   # no count yet
        self.assertAlmostEqual(got[60]['sp'], nits(87 / 128), delta=0.02 * nits(87 / 128))
        self.assertEqual(got[80]['cut'], 1)
        self.assertAlmostEqual(got[100]['sp'], nits(85 / 128), delta=0.02 * nits(85 / 128))
        # the captured frames alone, as before: the capture's peak
        alone = self.replay(10, [x for x in frames if x['k'] == 1])
        self.assertAlmostEqual(alone[60]['sp'], nits(81 / 128), delta=0.02 * nits(81 / 128))

    def test_black_is_measured(self):
        # a shot fades to black, holds, and fades back in: black frames' zones are all 0 and measured;
        # no cut (taken as not measured, the fade-in fell back to PICTURE_CUT, a cut out of black)
        frames = []
        for i in range(80):
            lv = 1 if i < 20 else max(0, 1 - (i - 20) / 8) if i < 40 else min(1, (i - 50) / 8) if i >= 50 else 0
            b = int(round(40 * lv))
            h = self.hist(**{f'b{b}': 1000000}) if b else self.hist(b0=1000000)
            z = [int(b * 512 * (0.5 + (k % 16) / 30)) for k in range(144)]
            frames.append({'f': i, 't': i / 24, 'h': h, 'z': z})
        got = self.replay(21, frames)
        self.assertEqual([i for i in sorted(got) if got[i]['cut']], [])

    def test_fade_without_zones_is_not_a_cut_on_every_frame(self):
        # the same fade to black and back with no zones (no look-ahead, or a module that sends none): the
        # frame the fade begins on may be a cut (one frame against the one before cannot tell), the
        # frames inside it are not (the average made every one of them a cut: the curve followed the fade)
        frames = []
        for i in range(80):
            lv = 1 if i < 20 else max(0, 1 - (i - 20) / 8) if i < 40 else min(1, (i - 50) / 8) if i >= 50 else 0
            b = int(round(40 * lv))
            frames.append({'f': i, 't': i / 24, 'h': self.hist(**{f'b{b}': 1000000}) if b else self.hist(b0=1000000)})
        for la in (0, 21):
            got = self.replay(la, frames)
            cuts = [i for i in sorted(got) if got[i]['cut']]
            self.assertLessEqual(len(cuts), 2, f'lookahead {la}: {cuts}')
            self.assertTrue(set(cuts) <= {21, 51}, f'lookahead {la}: {cuts}')

    def test_no_rise_to_a_frame_not_yet_decided(self):
        # a cut to a brighter shot, zones on every frame: the cut is decided three frames after it is
        # captured, and until then its frames are not taken for the shot before's (the one frame that
        # had the cut in reach and not yet decided rose toward it: a step down and back in the
        # picture ten frames before the cut)
        def zones(b, up):
            return [int(b * 512 * (0.6 + 0.8 * ((k % 16) if up else 15 - (k % 16)) / 15)) for k in range(144)]
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, b74=3000), 'z': zones(30, True)} if i < 60 else
                  {'f': i, 't': i / 24, 'h': self.hist(b60=1000000, b100=4000), 'z': zones(60, False)}
                  for i in range(120)]
        for g in (0, 3):
            got = self.replay(12, frames, governor=g)
            self.assertEqual([i for i in sorted(got) if got[i]['cut']], [60])
            for k in ('sp', 'g50'):
                v = [got[i][k] for i in range(30, 60)]
                self.assertLess(max(v) - min(v), 1e-3 * v[0], f'governor {g}: {k} steady up to the cut')

    def test_governor_follows_the_output_scale(self):
        # a steady picture and the output scale doubled, then put back (a room in the shadows beginning
        # and ending: "osx", for this test): the gains halve and double at once and the picture stays
        # (held to the governor's rate, it was twice too bright, then too dark, for most of a second).
        # Only the darkest levels move, where the gain is the most there is at either scale.
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, b74=3000), 'osx': 2 if 40 <= i < 80 else 1}
                  for i in range(120)]
        for la in (0, 12):
            got = self.replay(la, frames, governor=3)
            g50 = [got[i]['g50'] for i in range(20, 120)]
            self.assertLess(max(g50) - min(g50), 0.01 * g50[0], f'lookahead {la}')

    def test_area_measured_changes_is_not_a_cut(self):
        # a steady shot; from frame 40 it is measured over another area (the bars lost: a quarter of the
        # histogram's pixels now black). The module says so on that frame ("an": area_new) and sends it
        # without zones: no cut, with the look-ahead or without. Not said, it is a picture cut (the
        # histogram moved a quarter): as it was before the module said.
        def frame(i, said):
            x = {'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b70=3000) if i < 40 else
                 self.hist(b0=250000, b40=750000, b70=3000)}
            if i != 40:
                x['z'] = [int(40 * 512 * (0.6 + 0.8 * (k % 16) / 15)) for k in range(144)]
            elif said:
                x['an'] = 1
            return x
        for la in (0, 12):
            for said in (True, False):
                got = self.replay(la, [frame(i, said) for i in range(80)])
                self.assertEqual([i for i in sorted(got) if got[i]['cut']], [] if said else [40],
                                 f'lookahead {la}, area_new {said}')

    def test_scene_cut_off(self):
        # Scene Cut Off (0/0): a small wobble of the average and a peak that keeps moving: no frame is a
        # cut (smoothstep(0, 0, x) made every one a cut), and the curve's peak moves far less than the
        # frame's own: smoothed (reacting), or held near the highest ahead (look-ahead)
        peaks = (74, 80, 86, 92)
        frames = [{'f': i, 't': i / 24, 'h': self.hist(**{f'b{30 + i % 2}': 1000000, f'b{peaks[i % 4]}': 3000})}
                  for i in range(60)]
        for la in (0, 6):
            got = self.replay(la, frames, scene_low=0, scene_high=0)
            self.assertEqual(sum(got[i]['cut'] for i in got), 0, f'lookahead {la}: no cuts')
            pk = [got[i]['pk'] for i in range(20, 40)]
            sp = [got[i]['sp'] for i in range(20, 40)]
            self.assertLess(max(sp) - min(sp), 0.25 * (max(pk) - min(pk)), f'lookahead {la}: {sp}')

    def test_fall_outlasts_the_window(self):
        # a highlight (bin 115) in frames 20-29, then the scene's own peak (bin 74): with Smoothing 80 the
        # fall lasts longer than the 64 frames kept behind; it must not step down when it reaches them
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, b74=3000, **({'b115': 3000} if 20 <= i < 30 else {}))}
                  for i in range(160)]
        got = self.replay(10, frames, smoothing=80)
        sp = [got[i]['sp'] for i in range(160)]
        steps = [(i, sp[i - 1], sp[i]) for i in range(31, 160) if sp[i] < sp[i - 1] * 0.95]
        self.assertEqual(steps, [], 'no step down')
        self.assertGreater(sp[100], sp[130])
        self.assertGreater(sp[130], 213)

    def test_gap_starts_afresh(self):
        # one stream, then another a minute later with the same average and a brighter peak: nothing is
        # carried over the gap (the smoothed peak starts at the new frame's, a cut), and with look-ahead
        # the old stream's last frames do not rise toward the new one's highlight
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b30=1000000, b74=3000)} for i in range(40)]
        frames += [{'f': 40 + i, 't': 60 + i / 24, 'h': self.hist(b30=1000000, b110=3000)} for i in range(40)]
        for la in (0, 10):
            got = self.replay(la, frames, smoothing=80)
            self.assertEqual(got[40]['cut'], 1, f'lookahead {la}')
            self.assertAlmostEqual(got[40]['sp'], got[40]['pk'], delta=0.01 * got[40]['pk'], msg=f'lookahead {la}')
            self.assertAlmostEqual(got[39]['sp'], got[20]['sp'], delta=1, msg=f'lookahead {la}')

    def test_source_peak_limit(self):
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b100=3000), 'cll': 600, 'mmax': 1000}
                  for i in range(30)]
        for la in (0, 6):
            free = self.replay(la, frames)[20]['sp']
            self.assertGreater(free, 1200, 'the measured peak (bin 100: about 1300 nits)')
            self.assertAlmostEqual(self.replay(la, frames, peak_limit=1)[20]['sp'], 600, delta=2)
            self.assertAlmostEqual(self.replay(la, frames, peak_limit=2)[20]['sp'], 1000, delta=2)
        absurd = [dict(x, cll=20) for x in frames]      # a figure nobody believes is ignored
        self.assertGreater(self.replay(0, absurd, peak_limit=1)[20]['sp'], 1200)

    def test_dolby_vision_shot_peak(self):
        """A standard Dolby Vision picture's own shot peak is the peak: steady through
        the shot whatever each frame measures, changed at once when the figure changes."""
        def code(nits):                       # 12-bit PQ
            m1, m2, c1, c2, c3 = 2610 / 16384, 2523 / 4096 * 128, 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
            y = (nits / 10000) ** m1
            return round(((c1 + c2 * y) / (1 + c3 * y)) ** m2 * 4095)
        dim, bright = self.hist(b40=1000000, b70=3000), self.hist(b40=1000000, b100=3000)   # peaks ~170 and ~1300 nits
        frames = [{'f': i, 't': i / 24, 'h': bright if i % 7 == 3 else dim,
                   'dvmax': code(600) if i < 40 else code(2000)} for i in range(80)]
        for la in (0, 6):
            got = self.replay(la, frames)
            for i in (0, 3, 4, 20, 39):
                self.assertAlmostEqual(got[i]['sp'], 600, delta=6, msg=f'lookahead {la}, frame {i}: the first shot')
            for i in (40, 41, 45, 79):
                self.assertAlmostEqual(got[i]['sp'], 2000, delta=20, msg=f'lookahead {la}, frame {i}: the second shot')
            self.assertEqual(got[40]['cut'], 1, f'lookahead {la}: the change is a cut')
            self.assertEqual(sum(got[i]['cut'] for i in range(1, 80) if i != 40), 0,
                             f'lookahead {la}: no cut inside a shot')
        # switched off, or a picture without the figure: the measured peak, moving with the frames
        off = self.replay(0, frames, dv_peak=0)
        sps = [off[i]['sp'] for i in range(5, 40)]
        self.assertGreater(max(sps) - min(sps), 20)
        plain = self.replay(0, [{k: v for k, v in x.items() if k != 'dvmax'} for x in frames])
        self.assertEqual([round(plain[i]['sp'], 1) for i in range(80)], [round(off[i]['sp'], 1) for i in range(80)])
        # a shot darker than the engine's floor is mapped from the floor, as a measured one is
        low = self.replay(0, [dict(x, dvmax=code(30)) for x in frames[:20]])
        self.assertAlmostEqual(low[10]['sp'], 92, delta=3)

    def test_dolby_vision_curve(self):
        """A standard Dolby Vision shot is mapped with Dolby's own curve, made from the shot's
        level 1 (min, max, avg) as the frames carry it, whatever each frame measures; the next
        shot gets its own from its first frame. The reference, for these figures and a display of
        93.8 nits (CM v2.9): 50 nits in, 22.46 out for the first shot (avg 1200);
        14.59 for the second (avg 1700, max 3400). Dolby Vision Curve off: the settings' curve."""
        dim, bright = self.hist(b40=1000000, b70=3000), self.hist(b40=1000000, b100=3000)
        frames = [{'f': i, 't': i / 24, 'h': bright if i % 7 == 3 else dim,
                   'dvmin': 62 if i < 40 else 0, 'dvmax': 3079 if i < 40 else 3400,
                   'dvavg': 1200 if i < 40 else 1700} for i in range(80)]
        s = dict(display_peak=93.8379, display_black=0, curve='bt2390')
        for la in (2, 6):
            got = self.replay(la, frames, **s)
            for i in (0, 3, 20, 39):
                self.assertAlmostEqual(got[i]['c50'] * 93.8379, 22.46, delta=0.3, msg=f'lookahead {la}, frame {i}')
            for i in (40, 43, 79):
                self.assertAlmostEqual(got[i]['c50'] * 93.8379, 14.59, delta=0.3, msg=f'lookahead {la}, frame {i}')
        off = self.replay(2, frames, dv_curve=0, **s)
        self.assertGreater(abs(off[20]["c50"] * 93.8379 - 22.46), 1)

    # ---- HDR10+ ---------------------------------------------------------------------------
    @staticmethod
    def hp(peak, curve=False, flags=5):
        """struct vp_tm_hp's figures: flags peak avg target dist[9] knee x y anchors anchor[9]."""
        tail = [40, 60, 9, 35, 70, 106, 141, 173, 197, 208, 221, 233] if curve else [0] * 12
        return [flags, peak, 32, 416 if curve else 0, 0, peak, 93, 0, 0, 16, 64, 112, peak - 96] + tail

    def shots(self, peaks, late, length=30, curve=lambda k: False, extra=None):
        """Shots of `length` frames whose pictures differ (a cut between them), each with its
        own figures, the figures arriving `late` frames after the picture they belong to.
        extra: {frame: figures} changes of figures inside a shot, as they arrive."""
        looks = (self.hist(b40=1000000, b70=3000), self.hist(b30=1000000, b100=3000))   # peaks ~170 and ~1300 nits
        frames, cur = [], self.hp(peaks[0], curve(0))
        for i in range(length * len(peaks)):
            k = (i - late) // length
            if i >= late and (i - late) % length == 0:
                cur = self.hp(peaks[k], curve(k))
            if extra and i in extra:
                cur = extra[i]
            frames.append({'f': i, 't': i / 24, 'h': looks[(i // length) % 2], 'hp': cur})
        return frames

    def test_hdr10plus_figures_on_the_frames_they_belong_to(self):
        """An HDR10+ input's figures reach the box some frames after the picture they describe
        (8 with one player, measured). The engine finds how many from the cuts, and from then
        on a shot has its own figures from its first frame: its own peak, steady through it."""
        peaks = [592, 1200, 400, 800, 592, 1200, 400, 800, 592, 1200]
        for late in (0, 5, 8):
            frames = self.shots(peaks, late)
            got = self.replay(12, frames, hp_peak=1)
            off = self.replay(12, frames, hp_peak=0, hp_curve=0)
            self.assertEqual(len(got), len(frames))
            for k in range(5, len(peaks)):              # the delay is known from the third change on
                sp = [got[i]['sp'] for i in range(30 * k, 30 * k + 30)]
                self.assertAlmostEqual(sp[0], peaks[k] + 8, delta=0.02 * peaks[k],
                                       msg=f'{late} frames late: shot {k} has its own peak on its first frame')
                self.assertLess(max(sp) - min(sp), 0.01 * peaks[k], f'{late} frames late: shot {k} steady')
                self.assertEqual(got[30 * k]['cut'], 1)
                self.assertEqual(sum(got[i]['cut'] for i in range(30 * k + 1, 30 * k + 30)), 0)
            # before that, and with it off: the measured peak, as for HDR10
            self.assertEqual([round(got[i]['sp'], 1) for i in range(60)], [round(off[i]['sp'], 1) for i in range(60)])
            self.assertTrue(any(abs(off[i]['sp'] - got[i]['sp']) > 50 for i in range(150, 300)))

    def test_hdr10plus_figures_need_the_look_ahead(self):
        """Figures that come later than the look-ahead reaches, or with no look-ahead at all,
        cannot be put on their own frames: the picture is mapped as HDR10 is."""
        frames = self.shots([592, 1200, 400, 800, 592, 1200, 400, 800], late=8)
        for la in (0, 5):
            got, off = self.replay(la, frames, hp_peak=1, hp_curve=1), self.replay(la, frames, hp_peak=0, hp_curve=0)
            self.assertEqual([round(v['sp'], 1) for v in got.values()], [round(v['sp'], 1) for v in off.values()], f'look-ahead {la}')

    def test_hdr10plus_a_frame_without_figures(self):
        """A frame that comes without figures inside a film's (a packet lost, or one whose
        checksum fails) carries the last ones, two such frames in a row too: nothing changes
        (one ended the figures for the frames held and until the next cut, in the middle of a
        shot). Three in a row: the figures have stopped, and the frames leave without them
        from the one they stopped for, as far before the last packet's as they come late."""
        peaks = [592, 1200, 400, 800, 592, 1200, 400, 800, 592, 1200]
        late, at = 8, 30 * 7 + 20                       # inside shot 7, no change of figures near

        def without(n):
            return [{k: v for k, v in x.items() if k != 'hp'} if at <= i < at + n else x
                    for i, x in enumerate(frames)]

        def key(got):
            return [(round(got[i]['sp'], 1), got[i]['cut']) for i in range(len(frames))]

        frames = self.shots(peaks, late)
        whole = key(self.replay(12, frames, hp_peak=1))
        for n in (1, 2):
            self.assertEqual(key(self.replay(12, without(n), hp_peak=1)), whole, f'{n} without figures')
        self.assertNotEqual(key(self.replay(12, without(3), hp_peak=1)), whole)
        ended = self.replay(12, without(len(frames)), hp_peak=1)
        self.assertEqual(key(ended)[:at - late], whole[:at - late], 'its figures up to the frame they stopped for')
        self.assertEqual(ended[at - late]['cut'], 1, 'and none from it on')
        self.assertEqual(sum(ended[i]['cut'] for i in range(at - late + 1, 30 * 8)), 0)

    def test_hdr10plus_film_curve(self):
        """A shot that sends its own curve is mapped with it from its first frame, whatever curve
        the settings name; a shot without one, or hp_curve off, with the settings' curve."""
        peaks = [592, 1200, 400, 800, 592, 624, 400, 624, 592, 624]
        frames = self.shots(peaks, late=8, curve=lambda k: k >= 5 and peaks[k] == 624)
        for name in ('st2094-40', 'bt2390'):
            s = dict(curve=name, display_peak=140, hp_peak=1)
            got, off = self.replay(12, frames, hp_curve=1, **s), self.replay(12, frames, hp_curve=0, **s)
            for k in (5, 7, 9):
                c = [got[i]['c50'] for i in range(30 * k, 30 * k + 30)]
                # (the curve ST 2094-40 makes itself is close to the film's: a 400-nit curve brought to 140)
                self.assertGreater(abs(c[0] - off[30 * k]['c50']), 0.01 if name == 'bt2390' else 0.002,
                                   f'{name}: shot {k}, the film\'s curve')
                self.assertLess(max(c) - min(c), 1e-3, f'{name}: shot {k}, one curve through the shot')
            for k in (6, 8):
                for i in (30 * k, 30 * k + 15, 30 * k + 29):
                    self.assertAlmostEqual(got[i]['c50'], off[i]['c50'], delta=1e-4, msg=f'{name}: shot {k} sends none')
        # hp_curve 2 (the default): a shot of the film that sends no curve gets one of the same form
        # (the curve ST 2094-40 makes itself), whatever curve the settings name; a shot with its own
        # keeps its own
        s = dict(display_peak=140, hp_peak=1)
        form = self.replay(12, frames, hp_curve=1, curve='st2094-40', **s)
        film = self.replay(12, frames, hp_curve=1, curve='bt2390', **s)
        both = self.replay(12, frames, curve='bt2390', **s)
        for k in (6, 8):
            for i in (30 * k, 30 * k + 15, 30 * k + 29):
                self.assertAlmostEqual(both[i]['c50'], form[i]['c50'], delta=1e-4, msg=f'shot {k}: the form')
                self.assertGreater(abs(both[i]['c50'] - film[i]['c50']), 0.005, f'shot {k}: not the settings\' curve')
        for k in (5, 7, 9):
            for i in (30 * k, 30 * k + 29):
                self.assertAlmostEqual(both[i]['c50'], film[i]['c50'], delta=1e-4, msg=f'shot {k}: its own')
        # a film that is not HDR10+ keeps the settings' curve
        plain = [{k: v for k, v in x.items() if k != 'hp'} for x in frames[:60]]
        a, b = self.replay(12, plain, curve='bt2390', **s), self.replay(12, plain, curve='bt2390', hp_curve=0, **s)
        self.assertEqual([a[i]['c50'] for i in sorted(a)], [b[i]['c50'] for i in sorted(b)])
        film = self.replay(12, frames, hp_curve=1, curve='st2094-40', display_peak=140, hp_peak=1)
        self.assertAlmostEqual(got[30 * 7 + 10]['c50'], film[30 * 7 + 10]['c50'], delta=1e-4, msg='the same curve under either setting')

    def test_hdr10plus_change_inside_a_shot_is_eased(self):
        """Figures that change inside a shot (no cut in the picture) are not a cut: the curve
        moves to them over frames, with no step."""
        peaks = [592, 1200, 400, 800, 592, 624, 400, 624]
        late = 8
        mid = 30 * 6 + 22 + late                       # arrives as a change 22 frames into shot 6
        frames = self.shots(peaks, late, curve=lambda k: True, extra={mid: self.hp(1200, True)})
        # ... and stays until shot 7's own arrive
        for i in range(mid, 30 * 7 + late):
            frames[i]['hp'] = self.hp(1200, True)
        got = self.replay(12, frames, hp_peak=1, hp_curve=1, curve='bt2390', display_peak=140)
        c = [got[i]['c50'] for i in range(30 * 6, 30 * 7)]
        self.assertGreater(abs(c[-1] - c[0]), 0.02, 'the curve does move')
        self.assertLess(max(abs(b - a) for a, b in zip(c, c[1:])), 0.25 * abs(c[-1] - c[0]), 'never in one step')
        self.assertEqual(sum(got[i]['cut'] for i in range(30 * 6 + 1, 30 * 7)), 0)

    def test_dolby_vision_trims(self):
        """A standard Dolby Vision picture's trims, off by default: slope, offset and power on
        the PQ value of the curve's output (0 to 1, as Dolby's own curve applies them), kept
        within the display's range; whole at the trim's own target, mixed toward none for a
        brighter display, none at the source's peak."""
        m1, m2, c1, c2, c3 = 2610 / 16384, 2523 / 4096 * 128, 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
        def pq(n):
            y = (max(n, 0) / 10000) ** m1
            return ((c1 + c2 * y) / (1 + c3 * y)) ** m2
        def nits(e):
            x = e ** (1 / m2)
            return 10000 * (max(x - c1, 0) / (c2 - c3 * x)) ** (1 / m1)
        code = lambda n: round(pq(n) * 4095)
        trim = [code(100), 1382, 2069, 1611, 2048, 1935]          # read from a disc: slope .837, offset +.005, power .893
        s_, o_, p_ = 1382 / 4096 + 0.5, 2069 / 4096 - 0.5, 1611 / 4096 + 0.5
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b90=3000), 'dvmax': code(1000),
                   'dvsm': code(4000), 'dvtr': trim} for i in range(30)]
        def expect(omax_off, peak, black, w):
            sl, of, pw = 1 + w * (s_ - 1), w * o_, 1 + w * (p_ - 1)
            x = min(1, max(0, pq(omax_off * peak) * sl + of)) ** pw
            return min(peak, max(black, nits(x))) / peak
        for la in (0, 6):
            for peak, w in ((100, 1.0), (60, 1.0), (1000, (pq(4000) - pq(1000)) / (pq(4000) - pq(100))), (4000, 0.0)):
                off = self.replay(la, frames, display_peak=peak, display_black=0.005)[20]['omax']
                on = self.replay(la, frames, display_peak=peak, display_black=0.005, dv_trim=1)[20]['omax']
                self.assertAlmostEqual(on, expect(off, peak, 0.005, w), delta=0.004,
                                       msg=f'lookahead {la}, display {peak}: off {off}, on {on}')
                if w > 0.5:
                    self.assertLess(on, off - 0.01, f'display {peak}: this trim darkens')
        # no trim in the picture, or one that says "none": the setting changes nothing
        none = [dict(x, dvtr=[code(100), 2048, 2048, 2048, 2048, 2048]) for x in frames]
        bare = [{k: v for k, v in x.items() if k not in ('dvtr', 'dvsm')} for x in frames]
        for fr in (none, bare):
            a_ = self.replay(0, fr, display_peak=100)[20]['omax']
            b_ = self.replay(0, fr, display_peak=100, dv_trim=1)[20]['omax']
            self.assertAlmostEqual(a_, b_, delta=1e-4)
        # a picture that names bars (dvfl 1): an offset above 0 counts as none, one below stays
        for la in (0, 6):
            get = lambda fr: self.replay(la, fr, display_peak=100, display_black=0.005, dv_trim=1)[20]['omax']
            shot = lambda offset, bars: [dict(x, dvtr=trim[:2] + [offset] + trim[3:], dvfl=bars) for x in frames]
            self.assertAlmostEqual(get(shot(2069, 1)), get(shot(2048, 0)), delta=1e-6)
            self.assertGreater(get(shot(2069, 0)), get(shot(2069, 1)) + 0.005)
            self.assertAlmostEqual(get(shot(1990, 1)), get(shot(1990, 0)), delta=1e-6)
        # a film made with content mapping 4.0 (dvfl 2) with none of its own: these are not its trims
        for la in (0, 6):
            cm40 = self.replay(la, [dict(x, dvfl=2) for x in frames], display_peak=100, dv_trim=1)[20]
            off = self.replay(la, frames, display_peak=100)[20]
            self.assertNotEqual(self.replay(la, frames, display_peak=100, dv_trim=1)[20]['omax'], off['omax'])
            self.assertEqual([cm40.get(k) for k in ('omax', 'sat', 'cw')], [off.get(k) for k in ('omax', 'sat', 'cw')])
        # its own (level 8: index 1 is 100 nits), on the output's place in the display's range,
        # twice level 2's scale; faded toward the source's peak for a brighter display
        def cm40(la, peak, l8, fl=2, black=0.005, **kw):
            fr = [dict(x, dvfl=fl, dvsm8=code(4000), dvl8=l8) for x in frames]
            return self.replay(la, fr, display_peak=peak, display_black=black, dv_trim=1, **kw)[20]
        one = lambda i=1, s=2048, o=2048, p=2048, cw=2048, sat=2048, mid=2048, clip=2048: [i, s, o, p, cw, sat, mid, clip]
        def expect40(omax_off, peak, black, w, s, o, p):
            lo, hi = pq(black), pq(peak)
            x = (pq(omax_off * peak) - lo) / (hi - lo) * (1 + w * (s - 2048) / 2048) + w * (o - 2048) / 2048
            return min(peak, max(black, nits(lo + (hi - lo) * min(1, max(0, x)) ** (1 + w * (p - 2048) / 2048)))) / peak
        for la in (0, 6):
            for peak, w in ((100, 1.0), (60, 1.0), (1000, (pq(4000) - pq(1000)) / (pq(4000) - pq(100)))):
                off = self.replay(la, frames, display_peak=peak, display_black=0.005)[20]['omax']
                self.assertAlmostEqual(cm40(la, peak, one(s=1800, o=2030, p=2200))['omax'],
                                       expect40(off, peak, 0.005, w, 1800, 2030, 2200), delta=0.004, msg=f'{la} {peak}')
            # bars: no offset above 0; an index not known: no trim
            self.assertEqual(cm40(la, 100, one(s=1800, o=2100), 3)['omax'], cm40(la, 100, one(s=1800))['omax'])
            self.assertEqual(cm40(la, 100, one(9, s=1800))['omax'], cm40(la, 100, one())['omax'])
        # two targets, in either order: mixed by the display's place between them in PQ
        off = self.replay(0, frames, display_peak=250, display_black=0.005)[20]['omax']
        w = (pq(600) - pq(250)) / (pq(600) - pq(100))
        for l8 in (one(s=1700) + one(27), one(27) + one(s=1700)):
            self.assertAlmostEqual(cm40(0, 250, l8)['omax'], expect40(off, 250, 0.005, w, 1700, 2048, 2048), delta=0.004)
        # two trims: a display between their targets gets them mixed
        two = [dict(x, dvtr=trim + [code(600), 2048, 2048, 2048, 2048, 2048]) for x in frames]
        off = self.replay(0, two, display_peak=250, display_black=0.005)[20]['omax']
        on = self.replay(0, two, display_peak=250, display_black=0.005, dv_trim=1)[20]['omax']
        w = (pq(600) - pq(250)) / (pq(600) - pq(100))
        self.assertAlmostEqual(on, expect(off, 250, 0.005, w), delta=0.004)

    def test_dolby_vision_saturation_gain(self):
        """The trims' saturation gain, with the Dolby Vision Trims setting: the trim with the
        highest target alone, (v - 2048) / 4096 times a weight by the display's peak, the trim's
        target and the source's peak. The weights here are the reference (CM v2.9)."""
        m1, m2, c1, c2, c3 = 2610 / 16384, 2523 / 4096 * 128, 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
        def nits(code):
            x = (code / 4095) ** (1 / m2)
            return 10000 * (max(x - c1, 0) / (c2 - c3 * x)) ** (1 / m1)
        def frames(trims, src=3696):
            return [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b90=3000), 'dvmax': 3079,
                     'dvsm': src, 'dvtr': trims} for i in range(30)]
        def sat(la, fr, display_code, **kw):
            return self.replay(la, fr, display_peak=round(nits(display_code), 3), display_black=0.005,
                               **kw)[20].get('sat', 1.0)
        one = [2081, 2048, 2048, 2048, 2048, 2048 - 1000]
        # (display, target, source peak) -> weight, as measured
        for display, target, src, w in ((2055, 2081, 3696, 0.559), (2315, 2081, 3696, 0.374), (2575, 2081, 3696, 0.218),
                                        (2315, 2575, 3696, 0.511), (2315, 3079, 3696, 0.685), (3095, 2081, 3696, 0.0),
                                        (2315, 2081, 3079, 0.267), (2575, 2851, 3079, 0.152), (2315, 2081, 4095, 0.384)):
            for la in (0, 6):
                got = sat(la, frames([target] + one[1:], src), display, dv_trim=1)
                self.assertAlmostEqual(got, 1 - 1000 / 4096 * w, delta=0.004,
                                       msg=f'lookahead {la}, display {display}, target {target}, source {src}')
        # the figure read from a disc (1935): a little less saturation on a 100-nit display
        disc = sat(0, frames([2081, 1382, 2069, 1611, 2048, 1935]), 2081, dv_trim=1)
        self.assertAlmostEqual(disc, 1 - 113 / 4096 * 0.54, delta=0.002)
        # raised as well as lowered, by the same amount
        up = sat(0, frames([2081, 2048, 2048, 2048, 2048, 2048 + 1000]), 2315, dv_trim=1)
        self.assertAlmostEqual(up, 1 + 1000 / 4096 * 0.374, delta=0.004)
        # a 4.0 film's: mixed between its targets and toward the source's peak (its weights, measured)
        def sat40(l8, display, src=3696):
            fr = [{k: v for k, v in dict(x, dvfl=2, dvsm8=src, dvl8=l8).items() if k != 'dvtr'} for x in frames(one)]
            return (sat(0, fr, display, dv_trim=1) - 1) * 4096 / 400
        n8 = lambda i, s=2048: [i, 2048, 2048, 2048, 2048, s, 2048, 2048]
        for l8, src, want in ((n8(1, 2448), 3696, {2055: .557, 2315: .372, 2575: .215, 3095: 0}),
                              (n8(27, 2448), 3696, {2055: 1, 2445: 1, 2705: .634, 2965: .151}),
                              (n8(1, 2448), 3079, {2055: .483, 2315: .264, 2705: .005}),
                              (n8(1, 2448) + n8(48), 3696, {2055: .483, 2315: .264}),
                              (n8(1) + n8(48, 2448), 3696, {2055: .517, 2315: .732, 2835: .614}),
                              (n8(1) + n8(27, 2448) + n8(48), 3696, {2055: .579, 2575: .794, 2770: 0})):
            for display, w in want.items():
                self.assertAlmostEqual(sat40(l8, display, src), w, delta=0.025, msg=f'{l8} {src} {display}')
        # two trims: the one with the highest target alone, in either order
        for two in (one + [2851, 2048, 2048, 2048, 2048, 2048 + 400], [2851, 2048, 2048, 2048, 2048, 2048 + 400] + one):
            self.assertAlmostEqual(sat(0, frames(two), 2315, dv_trim=1), 1 + 400 / 4096 * 0.604, delta=0.004)
        # the setting off, no trim, or a trim that says "none": the picture's own saturation
        self.assertEqual(sat(0, frames(one), 2315), 1.0)
        self.assertEqual(sat(0, frames([2081, 1382, 2069, 1611, 2048, 2048]), 2315, dv_trim=1), 1.0)
        bare = [{k: v for k, v in x.items() if k not in ('dvtr', 'dvsm')} for x in frames(one)]
        self.assertEqual(sat(0, bare, 2315, dv_trim=1), 1.0)
        # a display dimmer than any measured: more of it, never more than the whole figure
        dim = sat(0, frames(one), 1800, dv_trim=1)
        self.assertLess(dim, 1 - 1000 / 4096 * 0.559)
        self.assertGreaterEqual(dim, 1 - 1000 / 4096 - 0.001)

    def test_dolby_vision_chroma_weight(self):
        """The trims' chroma weight, with the Dolby Vision Trims setting: the figure the 3D table is
        made with (intensity times 1 + a x chroma). k x (v - 2048) / 4096 x the weight of the
        saturation gain, of the trim with the highest target alone. As a chart through a player's own
        processing gave it, 2026-12-15: 0.145 for +400 on a 93-nit display (weight 0.484, k 3.04);
        k 3.33 at 128 nits and 3.6 from 150 nits up."""
        m1, m2, c1, c2, c3 = 2610 / 16384, 2523 / 4096 * 128, 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
        def nits(code):
            x = (code / 4095) ** (1 / m2)
            return 10000 * (max(x - c1, 0) / (c2 - c3 * x)) ** (1 / m1)
        def frames(trims, src=3079):
            return [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b90=3000), 'dvmax': 3079,
                     'dvsm': src, 'dvtr': trims} for i in range(30)]
        def cw(la, fr, display_code, **kw):
            return self.replay(la, fr, display_peak=round(nits(display_code), 3), display_black=0.005,
                               **kw)[20].get('cw', 0.0)
        def trim(target, v):
            return [target, 2048, 2048, 2048, 2048 + v, 2048]
        for la in (0, 6):
            self.assertAlmostEqual(cw(la, frames(trim(2081, 400)), 2055, dv_trim=1), 0.145, delta=0.004)
            self.assertAlmostEqual(cw(la, frames(trim(2081, -400)), 2055, dv_trim=1), -0.145, delta=0.004)
        # 128 nits as measured (0.117 and 0.127 for +400 and -400), and 140 between the measured displays
        self.assertAlmostEqual(self.replay(0, frames(trim(2081, 400)), display_peak=128, display_black=0.005, dv_trim=1)[20]['cw'],
                               0.121, delta=0.006)
        self.assertAlmostEqual(self.replay(0, frames(trim(2081, 400)), display_peak=140, display_black=0.005, dv_trim=1)[20]['cw'],
                               0.116, delta=0.006)
        # by the display and the trim's target as the saturation gain (source 4000 nits: 0.374, 0.685)
        self.assertAlmostEqual(cw(0, frames(trim(2081, 1000), 3696), 2315, dv_trim=1), 3.6 * 1000 / 4096 * 0.374, delta=0.006)
        self.assertAlmostEqual(cw(0, frames(trim(3079, 1000), 3696), 2315, dv_trim=1), 3.6 * 1000 / 4096 * 0.685, delta=0.006)
        self.assertEqual(cw(0, frames(trim(2081, 1000), 3696), 3095, dv_trim=1), 0.0)
        # two trims: the one with the highest target alone
        two = trim(2081, -1000) + trim(2851, 400)
        self.assertAlmostEqual(cw(0, frames(two, 3696), 2315, dv_trim=1), 3.6 * 400 / 4096 * 0.604, delta=0.006)
        self.assertEqual(cw(0, frames(trim(2081, -1000) + trim(2851, 0), 3696), 2315, dv_trim=1), 0.0)
        # the setting off, or no trim: none
        self.assertEqual(cw(0, frames(trim(2081, 400)), 2055), 0.0)
        bare = [{k: v for k, v in x.items() if k not in ('dvtr', 'dvsm')} for x in frames(trim(2081, 400))]
        self.assertEqual(cw(0, bare, 2055, dv_trim=1), 0.0)

    def test_lldv_target_is_a_ceiling(self):
        # the player mapped the picture to 1037 nits; a few pixels read above it (bin 100: about 1300)
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b100=3000)} for i in range(30)]
        for la in (0, 6):
            self.assertGreater(self.replay(la, frames)[20]['sp'], 1200)
            self.assertAlmostEqual(self.replay(la, frames, lldv_target=1037)[20]['sp'], 1037 * 1.05, delta=3)
        # a player that maps to another EDID's target (a switch in between with its own): the picture
        # keeps reading well above ours, which is then dropped, and the measured peak is used again
        long = [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b100=3000)} for i in range(180)]
        got = self.replay(0, long, lldv_target=320)
        self.assertAlmostEqual(got[10]['sp'], 320 * 1.05, delta=3, msg='believed at first')
        self.assertGreater(got[179]['sp'], 1200, 'dropped: the measured peak')
        # dropped, then within the target for 7200 frames in a row: believed again; one frame over restarts the run
        # (bin 82, about 370 nits: above the target's 5 % to spare, inside its quarter)
        within = [{'f': 180 + i, 't': (180 + i) / 24, 'h': self.hist(b40=1000000, b82=3000)} for i in range(7300)]
        got = self.replay(0, long + within, lldv_target=320)
        self.assertGreater(got[180 + 7100]['sp'], 320 * 1.05 + 3, 'not yet: the measured peak, above the target')
        self.assertAlmostEqual(got[180 + 7299]['sp'], 320 * 1.05, delta=3, msg='believed again')
        broken = within[:3000] + [dict(long[0], f=3180, t=3180 / 24)] + within[3001:]
        got = self.replay(0, long + broken, lldv_target=320)
        self.assertGreater(got[180 + 7299]['sp'], 320 * 1.05 + 3, 'the run restarted at the frame over')
        # bright moments scattered through a film do not add up: 60 frames over, 200 inside, 60 over
        bright, inside = self.hist(b40=1000000, b100=3000), self.hist(b40=1000000, b70=3000)
        mixed = [{'f': i, 't': i / 24, 'h': bright if i < 60 or i >= 260 else inside} for i in range(320)]
        got = self.replay(0, mixed, lldv_target=320)
        self.assertLessEqual(got[319]['sp'], 320 * 1.05 + 3, 'still believed')
        # a scene below the target is measured as it is
        dim = [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b80=3000)} for i in range(30)]
        self.assertAlmostEqual(self.replay(6, dim, lldv_target=1037)[20]['sp'], self.replay(6, dim)[20]['sp'], delta=1)

    def test_luminance_statistics(self):
        # a saturated highlight: its largest channel in bin 100, its luminance in bin 84
        frames = [{'f': i, 't': i / 24, 'h': self.hist(b40=1000000, b100=3000),
                   'lh': self.hist(b36=250000, b84=750)} for i in range(30)]
        hue = self.replay(6, frames)[20]['sp']
        luma = self.replay(6, frames, index_luma=1, peak_mix=0)[20]['sp']
        mid = self.replay(6, frames, index_luma=1, peak_mix=0.5)[20]['sp']
        self.assertGreater(hue, 1200)
        self.assertTrue(350 < luma < 520, f'the luminance peak (bin 84: about 430 nits): {luma}')
        self.assertTrue(luma * 1.2 < mid < hue / 1.2, f'between the two: {mid}')
        # frames with no luminance histogram (shown frames, an older module): as Preserve hue
        plain = [{k: v for k, v in x.items() if k != 'lh'} for x in frames]
        self.assertAlmostEqual(self.replay(6, plain, index_luma=1, peak_mix=0)[20]['sp'], hue, delta=1)


if __name__ == '__main__':
    unittest.main(verbosity=1)
