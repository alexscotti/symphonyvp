#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The verification tools (tools/verify): the frame stamp, the raw frame
layout and the pattern clips, without a capture card. The clip test encodes
with ffmpeg + libx265 and is skipped where they are missing."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'tools', 'verify'))
import vpframe    # noqa: E402
import vppattern  # noqa: E402
import vpcapture  # noqa: E402
import vpcheck    # noqa: E402
import vprun      # noqa: E402


class Stamp(unittest.TestCase):
    def test_round_trip(self):
        for w, h in ((1920, 1080), (3840, 2160), (1280, 720)):
            for counter, scene in ((0, 0), (1, 0), (0xffff, 0xff), (0x5aa5, 0x3c), (40000, 7)):
                y = np.full((h, w), 300, dtype=np.uint16)
                vpframe.draw_stamp(y, counter, scene)
                self.assertEqual(vpframe.read_stamp(y), (counter, scene))

    def test_survives_a_tone_curve_and_noise(self):
        y = np.full((1080, 1920), 300, dtype=np.uint16)
        vpframe.draw_stamp(y, 1234, 5)
        rng = np.random.default_rng(1)
        out = (64 + (y - 64.0) * 0.4 + rng.normal(0, 4, y.shape)).clip(0, 1023)
        self.assertEqual(vpframe.read_stamp(out), (1234, 5))

    def test_no_stamp_is_none(self):
        y = np.full((1080, 1920), 300, dtype=np.uint16)
        self.assertIsNone(vpframe.read_stamp(y))
        vpframe.draw_stamp(y, 77, 1)
        x0, y0, b = vpframe.stamp_geometry(1920, 1080)
        y[y0:y0 + b, x0 + 3 * b:x0 + 4 * b] ^= (vpframe.STAMP_DARK ^ vpframe.STAMP_LIGHT)   # one block flipped
        self.assertIsNone(vpframe.read_stamp(y))

    def test_moved_and_scaled_picture(self):
        src = np.full((1080, 1920), 300, dtype=np.uint16)
        vpframe.draw_stamp(src, 4321, 9)
        out = np.full((2160, 3840), 64, dtype=np.uint16)
        small = src[::2, ::2]                                   # 960x540, put at 1000, 700
        out[700:700 + 540, 1000:1000 + 960] = small
        self.assertEqual(vpframe.read_stamp(out, rect=(1000, 700, 960, 540, 1920, 1080)), (4321, 9))

    def test_sequence(self):
        c = vpframe.unwrap([65534, 65535, 0, 1, 1, None, 2, 5])
        self.assertEqual(c, [65534, 65535, 65536, 65537, 65537, None, 65538, 65541])
        r = vpframe.sequence_report(c)
        self.assertEqual((r['repeats'], r['drops'], r['unreadable']), (1, 2, 1))

    def test_pairs(self):
        self.assertEqual(vpframe.pair_by_counter([5, 6, 6, 7, None, 9], [3, 4, 5, 6, 7, 8, 9]),
                         [(0, 2), (1, 3), (3, 4), (5, 6)])


class Layouts(unittest.TestCase):
    def test_v210(self):
        rng = np.random.default_rng(2)
        for w in (1920, 1280, 50):
            y = rng.integers(4, 1020, (3, w)).astype(np.uint16)
            cb = rng.integers(4, 1020, (3, (w + 1) // 2)).astype(np.uint16)
            cr = rng.integers(4, 1020, (3, (w + 1) // 2)).astype(np.uint16)
            buf = vpframe.v210_pack(y, cb, cr)
            self.assertEqual(len(buf), vpframe.v210_row_bytes(w) * 3)
            a, b, c = vpframe.v210_unpack(buf, w, 3)
            self.assertTrue((a == y).all() and (b == cb).all() and (c == cr).all())

    def test_v210_known_word(self):
        """The first word of a line is Cb0, Y0, Cr0 from its low bits up."""
        import struct
        buf = struct.pack('<4I', 0x200 | (0x040 << 10) | (0x3ac << 20), 0, 0, 0) + bytes(112)
        y, cb, cr = vpframe.v210_unpack(buf, 6, 1)
        self.assertEqual((int(y[0, 0]), int(cb[0, 0]), int(cr[0, 0])), (0x040, 0x200, 0x3ac))

    def test_pq(self):
        for nits, signal in ((0, 0.0), (100, 0.5081), (1000, 0.7518), (10000, 1.0)):
            self.assertAlmostEqual(float(vpframe.pq_encode(nits)), signal, places=3)
            self.assertAlmostEqual(float(vpframe.pq_decode(vpframe.pq_encode(nits))), nits, delta=nits * 1e-6 + 1e-9)


class Clips(unittest.TestCase):
    def test_every_clip_is_stamped_and_described(self):
        for name in ('counter', 'cuts', 'flash', 'letterbox'):
            c = vppattern.Clip(name, 1920, 1080, '23.976', 5)
            d = c.describe()
            self.assertEqual(sum(s['frames'] for s in d['scenes']), c.frames)
            n = 0
            for scene in d['scenes']:
                self.assertEqual(scene['first'], n)
                n += scene['frames']
            for i, y in enumerate(c.luma_frames()):
                counter, scene = vpframe.read_stamp(y)
                self.assertEqual(counter, i)
            self.assertEqual(i, c.frames - 1)

    def test_cuts_levels(self):
        c = vppattern.Clip('cuts', 1920, 1080, '24', 8)
        frames = c.luma_frames()
        for scene in c.scenes:
            y = next(frames)
            self.assertEqual(vpframe.patch_mean(y, *c.patches['reference']), vpframe.nits_code(20))
            self.assertEqual(vpframe.patch_mean(y, *c.patches['peak']), vpframe.nits_code(scene['peak_nits']))
            self.assertEqual(vpframe.read_stamp(y)[1], scene['id'])
            for _ in range(scene['frames'] - 1):
                next(frames)

    def test_letterbox_bars(self):
        c = vppattern.Clip('letterbox', 3840, 2160, '23.976', 1)
        x, top, w, h = c.patches['picture']
        self.assertAlmostEqual(w / h, 2.39, delta=0.01)
        frames = list(c.luma_frames())
        self.assertTrue((frames[0][:top] == 64).all() and (frames[0][top + h:] == 64).all())
        self.assertEqual([s['subtitle'] for s in c.scenes], ['none', 'in_picture', 'in_bar'])
        self.assertGreater(vpframe.patch_mean(frames[-1], *c.patches['subtitle_in_bar']), 64)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'needs ffmpeg')
    def test_encoded_clip_reads_back(self):
        enc = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], capture_output=True, text=True).stdout
        if 'libx265' not in enc:
            self.skipTest('ffmpeg has no libx265')
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, 'cuts.mkv')
            c = vppattern.Clip('cuts', 1920, 1080, '23.976', 3)
            c.write(path)
            with open(os.path.join(d, 'cuts.json')) as f:
                self.assertEqual(json.load(f)['frames'], c.frames)
            raw = subprocess.run(['ffmpeg', '-loglevel', 'error', '-i', path, '-f', 'rawvideo',
                                  '-pix_fmt', 'yuv420p10le', '-'], capture_output=True, check=True).stdout
            size = 1920 * 1080 * 3
            self.assertEqual(len(raw) // size, c.frames)
            scene_of = [s['id'] for s in c.scenes for _ in range(s['frames'])]
            for i in range(c.frames):
                y = np.frombuffer(raw, '<u2', 1920 * 1080, i * size).reshape(1080, 1920)
                self.assertEqual(vpframe.read_stamp(y), (i, scene_of[i]))
                self.assertAlmostEqual(vpframe.patch_mean(y, *c.patches['reference']), vpframe.nits_code(20), delta=1)
            probe = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                                    'stream=color_transfer,color_primaries,pix_fmt,r_frame_rate', '-of', 'json', path],
                                   capture_output=True, text=True).stdout
            s = json.loads(probe)['streams'][0]
            self.assertEqual((s['color_transfer'], s['color_primaries'], s['pix_fmt'], s['r_frame_rate']),
                             ('smpte2084', 'bt2020', 'yuv420p10le', '24000/1001'))


def as422(luma):
    """A clip's luma frame as (Y, Cb, Cr) 4:2:2 with neutral chroma."""
    c = np.full((luma.shape[0], luma.shape[1] // 2), 512, dtype=np.uint16)
    return luma.copy(), c, c


class Checks(unittest.TestCase):
    """vpcheck on recordings written by write_capture in vpcap's format."""
    FRAME_NS = 41708333

    def record(self, d, index, clip, delay_frames=0, drop=(), repeat=(), curve=None, skew_ns=0):
        frames, times = [], []
        for n, y in enumerate(clip.luma_frames()):
            if n in drop:
                continue
            if curve:
                y = curve(n, y)
            for _ in range(2 if n in repeat else 1):
                frames.append(as422(y))
                times.append((len(times) + delay_frames) * self.FRAME_NS + skew_ns)
        vpcapture.write_capture(d, index, frames, times, self.FRAME_NS)
        return vpcapture.Capture(d, index)

    def test_frames_clean_and_faulty(self):
        clip = vppattern.Clip('counter', 1280, 720, '23.976', 2)
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(vpcheck.check_frames(self.record(d, 0, clip))['pass'])
            r = vpcheck.check_frames(self.record(d, 1, clip, drop={10, 11}, repeat={20}))
            self.assertFalse(r['pass'])
            self.assertEqual((r['drops'], r['repeats']), (2, 1))
            self.assertEqual(vpcheck.main(['frames', d, '--input', '0']), 0)
            self.assertEqual(vpcheck.main(['frames', d, '--input', '1']), 1)

    def test_latency(self):
        clip = vppattern.Clip('counter', 1280, 720, '23.976', 2)
        with tempfile.TemporaryDirectory() as d:
            ref = self.record(d, 0, clip)
            out = self.record(d, 1, clip, delay_frames=4, skew_ns=1500)
            r = vpcheck.check_latency(ref, out, expect_frames=4)
            self.assertTrue(r['pass'])
            self.assertEqual(r['ns_median'], 4 * self.FRAME_NS + 1500)
            self.assertEqual(r['frames_median'], 4.0)
            self.assertFalse(vpcheck.check_latency(ref, out, expect_frames=6)['pass'])
            unsteady = self.record(d, 2, clip, delay_frames=4, repeat={15})    # a repeat shifts every later frame
            self.assertFalse(vpcheck.check_latency(ref, unsteady)['pass'])

    def test_same(self):
        clip = vppattern.Clip('cuts', 1280, 720, '23.976', 2)
        with tempfile.TemporaryDirectory() as d:
            ref = self.record(d, 0, clip)
            self.assertTrue(vpcheck.check_same(ref, self.record(d, 1, clip, delay_frames=3))['pass'])
            self.assertTrue(vpcheck.check_same(ref, self.record(d, 2, clip, curve=lambda n, y: y + 1))['pass'])
            r = vpcheck.check_same(ref, self.record(d, 3, clip, curve=lambda n, y: y + (3 if n == 7 else 0)))
            self.assertFalse(r['pass'])
            self.assertEqual((r['worst'], r['worst_frame'], r['differing_frames']), (3, [7, 7], 1))

    def test_patches_curve_on_the_cut_and_late(self):
        clip = vppattern.Clip('cuts', 1280, 720, '23.976', 6)
        cut = clip.scenes[1]['first']
        bright = {s['first'] + k for s in clip.scenes if s['ground_nits'] > 10 for k in range(s['frames'])}

        def box(late):
            # a stand-in for the box: bright scenes get a curve that halves the signal above black
            return lambda n, y: (64 + (y - 64) // 2).astype(np.uint16) if (n - late) in bright else y

        with tempfile.TemporaryDirectory() as d:
            r = vpcheck.check_patches(self.record(d, 0, clip, curve=box(0)), clip.describe())
            self.assertTrue(r['pass'])
            self.assertEqual(r['cuts'][0]['frame'], cut)
            self.assertEqual([c['reference_moved_at'] for c in r['cuts']], [0] * len(r['cuts']))
            r = vpcheck.check_patches(self.record(d, 1, clip, curve=box(2)), clip.describe())
            self.assertFalse(r['pass'])
            self.assertEqual(r['cuts'][0]['reference_moved_at'], 2)

    def test_kept_lines_only(self):
        """A recording that kept only the stamp's lines (vpcap --rows) still reads."""
        clip = vppattern.Clip('counter', 1280, 720, '23.976', 1)
        x0, y0, b = vpframe.stamp_geometry(1280, 720)
        with tempfile.TemporaryDirectory() as d:
            self.record(d, 0, clip)
            info = json.load(open(os.path.join(d, 'in0.json')))
            seg = info['segments'][0]
            raw = np.fromfile(os.path.join(d, seg['file']), np.uint8).reshape(len(info['frames']), 720, seg['row_bytes'])
            raw[:, y0:y0 + 2 * b].tofile(os.path.join(d, seg['file']))
            seg.update(row_first=y0, rows=2 * b, frame_bytes=2 * b * seg['row_bytes'])
            json.dump(info, open(os.path.join(d, 'in0.json'), 'w'))
            self.assertTrue(vpcheck.check_frames(vpcapture.Capture(d, 0))['pass'])

    def test_r210(self):
        import struct
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, 'in0.s0.raw'), 'wb').write(struct.pack('>2I', (940 << 20) | (64 << 10) | 512, 0))
            json.dump({'segments': [{'file': 'in0.s0.raw', 'width': 2, 'height': 1, 'row_bytes': 8, 'row_first': 0, 'rows': 1,
                                     'pixel_format': 'r210', 'frame_bytes': 8}], 'frames': [[0, 0, 0, 0, 0, '', -1]], 'hdr': []},
                      open(os.path.join(d, 'in0.json'), 'w'))
            r, g, b = vpcapture.Capture(d, 0).planes(0)
            self.assertEqual((int(r[0, 0]), int(g[0, 0]), int(b[0, 0])), (940, 64, 512))


FAKE_VPCAP = r"""#!/usr/bin/env python3
# stands in for vpcap: "records" the clip on input 0 and, 3 frames later, on input 1
import json, os, sys
sys.path.insert(0, {tools!r})
import numpy as np, vpcapture, vppattern
a = sys.argv[1:]
d, n, inputs = a[a.index('-o') + 1], int(a[a.index('-n') + 1]), a[a.index('-d') + 1].split(',')
clip = vppattern.Clip('cuts', 1280, 720, '23.976', 3)
frames = []
for y in clip.luma_frames():
    c = np.full((720, 640), 512, dtype=np.uint16)
    frames.append((y.copy(), c, c))
frames = frames[:n]
for k, i in enumerate(inputs):
    vpcapture.write_capture(d, int(i), frames, [(j + 3 * k) * 41708333 for j in range(len(frames))], 41708333)
"""


class Run(unittest.TestCase):
    def test_end_to_end_with_stand_ins(self):
        """vprun against a stand-in player, box and vpcap."""
        import http.server
        import threading
        calls = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self, obj):
                body = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                calls.append(self.path)
                self.answer({'version': 'test', 'processing': 'on', 'lookahead': {'frames': 3}, 'secret': 1})

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                calls.append(req['method'])
                result = {'Player.GetActivePlayers': [{'playerid': 1, 'type': 'video'}],
                          'Player.GetProperties': {'speed': 1, 'time': {'hours': 0, 'minutes': 0, 'seconds': 1, 'milliseconds': 0}}
                          }.get(req['method'], 'OK')
                self.answer({'id': 1, 'jsonrpc': '2.0', 'result': result})

        srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{srv.server_address[1]}'
        try:
            with tempfile.TemporaryDirectory() as d:
                fake = os.path.join(d, 'vpcap')
                with open(fake, 'w') as f:
                    f.write(FAKE_VPCAP.format(tools=os.path.join(HERE, '..', 'tools', 'verify')))
                os.chmod(fake, 0o755)
                clip = vppattern.Clip('cuts', 1280, 720, '23.976', 3)
                cj = os.path.join(d, 'cuts.json')
                json.dump(clip.describe(), open(cj, 'w'))
                r = subprocess.run([sys.executable, os.path.join(HERE, '..', 'tools', 'verify', 'vprun.py'),
                                    '--clip-json', cj, '--kodi', url, '--kodi-file', 'smb://nas/cuts.mkv', '--box', url,
                                    '--ref', '0', '--out', '1', '--dir', os.path.join(d, 'run'), '--settle', '0',
                                    '--checks', 'frames,latency,same', '--expect-frames', '3', '--vpcap', fake],
                                   capture_output=True, text=True)
                v = json.loads(r.stdout)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(v['pass'])
                self.assertEqual(v['checks']['latency']['frames_median'], 3.0)
                self.assertEqual(v['box'], {'version': 'test', 'processing': 'on', 'lookahead': {'frames': 3}, 'input': None,
                                            'output': None, 'geometry': None, 'source_direct': None})
                self.assertEqual(calls[0], 'Player.Open')
                self.assertIn('Player.Stop', calls)
                self.assertEqual(v['out_format']['pixel_format'], 'v210')
        finally:
            srv.shutdown()


if __name__ == '__main__':
    unittest.main()
