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
import json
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
    def replay(self, lookahead):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(os.path.join(OUT, 'bin', 'vpd'), d)
            shutil.copytree(os.path.join(OUT, 'lib'), os.path.join(d, 'lib'))
            recording(os.path.join(d, 'rec.jsonl'))
            with open(os.path.join(d, 'e.conf'), 'w') as f:
                f.write(f'smoothing=20\nscene_low=1\nscene_high=3\nlookahead={lookahead}\n')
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
        self.assertAlmostEqual(sp[35], sp[30], delta=1, msg='before the window reaches it: unchanged')
        rise = [sp[i + 1] - sp[i] for i in range(35, 48)]
        self.assertTrue(all(r > 0 for r in rise), 'rises on every frame before the highlight')
        self.assertLess(max(rise), 0.15 * sp[48], 'no step')
        self.assertTrue(all(abs(sp[i] - sp[48]) < 1 for i in range(48, 60)), 'holds through the highlight')
        self.assertGreater(sp[48], 1000)
        fall = [sp[i] - sp[i + 1] for i in range(59, 100)]
        self.assertTrue(all(f >= -0.5 for f in fall) and max(fall) < 0.12 * sp[59], 'falls without a step')
        self.assertEqual((la[110]['cut'], round(la[110]['sp'])), (1, round(react[110]['sp'])), 'the cut on its frame')


if __name__ == '__main__':
    unittest.main(verbosity=1)
