#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The GPU scaler's daemon (src/vpscale/vpscale.py): what can be checked
without a GPU. Its three passes are checked on the box by `vpscale.py
--selftest`, against the same model of a stored line that is checked here."""
import os
import struct
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpscale'))
import scalefilter  # noqa: E402
import vpscale      # noqa: E402


def uapi():
    with open(os.path.join(HERE, '..', 'src', 'tonemap', 'tonemap_uapi.h')) as f:
        return f.read()


class Layout(unittest.TestCase):
    def test_a_stored_line(self):
        """10-bit numbers Y Cb Y Cr, most significant bit first, in 64-bit
        words stored last byte first (capture_math.h's p10_px; measured on the
        box 2026-12-18 with patches: limited RGB 512/300/800 read Y 385 Cb 737
        Cr 600): that pair twice, as the bytes of a line."""
        v = (385 << 30) | (737 << 20) | (385 << 10) | 600        # 40 bits
        stream = v.to_bytes(5, 'big') * 2 + bytes(6)
        line = bytes(stream[(m & ~7) | (7 - (m & 7))] for m in range(16))
        self.assertEqual(vpscale.model_unpack(line, 2), [(385, 737, 385, 600)] * 2)
        self.assertEqual(vpscale.model_pack([(385, 737, 385, 600)] * 2, 16)[:8], line[:8])

    def test_pack_undoes_unpack(self):
        line = bytes((i * 89 + 7) & 255 for i in range(160))     # 64 pixels: whole words
        pairs = vpscale.model_unpack(line, 32)
        self.assertTrue(all(0 <= f <= 1023 for pr in pairs for f in pr))
        self.assertEqual(vpscale.model_pack(pairs, 160), line)

    def test_the_shaders_word_arithmetic(self):
        """What UNPACK and PACK compute, in Python: a line's 32-bit unit u is
        its texel u ^ 1; pair p starts in unit p + (p >> 2) at bit 8 * (p & 3)."""
        line = bytes((i * 151 + 3) & 255 for i in range(160))
        tex = [struct.unpack_from('<I', line, 4 * i)[0] for i in range(40)]
        m = 0xffffffff
        got = []
        for p in range(31):
            u, ob = p + (p >> 2), 8 * (p & 3)
            v0, v1 = tex[u ^ 1], tex[(u + 1) ^ 1]
            x = v0 if ob == 0 else ((v0 << ob) & m) | (v1 >> (32 - ob))
            got.append((x >> 22, (x >> 12) & 1023, (x >> 2) & 1023, ((x & 3) << 8) | ((v1 >> (24 - ob)) & 255)))
        want = vpscale.model_unpack(line, 31)
        self.assertEqual(got, want)
        pairs = vpscale.model_unpack(line, 32)
        out = bytearray()
        for t in range(40):
            u = t ^ 1
            f = (16 * u) // 5
            oa = 32 * u - 10 * f
            n = (pairs[min(f >> 2, 31)] + pairs[min((f >> 2) + 1, 31)])[f & 3:(f & 3) + 4]
            v = ((n[0] << (22 + oa)) | (n[1] << (12 + oa)) | (n[2] << (2 + oa)) | (n[3] >> (8 - oa))) & m
            out += struct.pack('<I', v)
        self.assertEqual(bytes(out), line)


class Weights(unittest.TestCase):
    def test_table(self):
        for sharp in (0, 10):
            rows = vpscale.weights(sharp)
            self.assertEqual(len(rows), vpscale.PHASES)
            for r in rows:
                self.assertEqual(len(r), 8)
                self.assertAlmostEqual(sum(r), 1.0, places=9)
            # a line that falls on a source line is that line
            self.assertEqual([round(v, 9) for v in rows[0]], [0, 0, 0, 1, 0, 0, 0, 0])
            # half way between two lines: the two halves alike
            mid = rows[vpscale.PHASES // 2]
            for a, b in zip(mid, mid[::-1]):
                self.assertAlmostEqual(a, b, places=6)

    def test_sharpness_0_is_lanczos_4(self):
        rows = vpscale.weights(0)
        ideal = scalefilter.kernel_rows(scalefilter.lanczos(4), 8)[16]      # phase 1/4
        for a, b in zip(rows[vpscale.PHASES // 4], ideal):
            self.assertAlmostEqual(a, b, places=6)


class Interface(unittest.TestCase):
    """The daemon's numbers against tonemap_uapi.h."""

    def test_constants(self):
        text = uapi()
        for name, val in (('VP_GS_VERSION', vpscale.VERSION), ('VP_GS_OUTS', vpscale.OUTS), ('VP_GS_JOB', vpscale.JOB),
                          ('VP_GS_NEED', vpscale.NEED), ('VP_GS_RESET', vpscale.RESET)):
            self.assertRegex(text, r'#define %s %d\b' % (name, val))
        self.assertIn('#define VP_GS_DEVICE "%s"' % vpscale.DEVICE, text)

    def test_job_fields(self):
        text = uapi()
        body = text[text.index('struct vp_gs_job {'):text.index('};', text.index('struct vp_gs_job {'))]
        fields = []
        for line in body.splitlines()[1:]:
            line = line.split('/*')[0].strip().rstrip(';')
            if line.startswith(('__u32', '__s32')):
                fields += [f.strip() for f in line.split(None, 1)[1].split(',')]
        self.assertEqual(fields, ['version', 'kind', 'gen', 'seq', 'src_id', 'src_off', 'src_w', 'src_h', 'src_stride',
                                  'src_type', 'src_bits', 'y0', 'step', 'out_idx', 'out_w', 'out_h', 'out_stride',
                                  'out_bytes'])
        self.assertEqual(vpscale.JOB_SIZE, 4 * len(fields))

    def test_request_numbers(self):
        def iow(nr, size):
            return (1 << 30) | (size << 16) | (ord('G') << 8) | nr
        self.assertEqual(vpscale.IOC_SRC, iow(1, 4))
        self.assertEqual(vpscale.IOC_OUT, iow(2, 8))
        self.assertEqual(vpscale.IOC_DONE, iow(3, 16))


if __name__ == '__main__':
    unittest.main()
