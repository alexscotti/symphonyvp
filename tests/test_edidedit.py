#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for the EDID editor: src/vpapi/edidedit.py and its endpoints.

  python3 tests/test_edidedit.py
"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import edid as E  # noqa: E402
import edidedit as X  # noqa: E402
import vpapi  # noqa: E402

SAMSUNG = open(os.path.join(HERE, 'data', 'edid_samsung_1080p_sdr.bin'), 'rb').read()
BUILTIN = open(os.path.join(HERE, '..', 'edid', 'symphonyvp.bin'), 'rb').read()


def edit(raw_or_json, op='validate', set=None):
    j = raw_or_json if isinstance(raw_or_json, str) else X.to_json(raw_or_json)
    return X.handle({'json': j, 'op': op, 'set': set})


class EditorTest(unittest.TestCase):
    def test_round_trip_byte_exact(self):
        for raw in (SAMSUNG, BUILTIN):
            self.assertEqual(X.encode(X.parse(X.to_json(raw))), raw)

    def test_features_read(self):
        f = edit(SAMSUNG)['features']
        self.assertEqual((f['hdr10'], f['hlg'], f['bt2020'], f['dolbyvision']), (False, False, False, False))
        f = edit(BUILTIN)['features']
        self.assertEqual((f['hdr10'], f['hlg'], f['bt2020']), (True, True, True))

    def test_add_hdr_to_an_sdr_display(self):
        v = edit(SAMSUNG, 'features', {'hdr10': True, 'hlg': True, 'bt2020': True})
        self.assertEqual(v['summary']['hdr'], ['SDR', 'HDR10', 'HLG'])
        self.assertTrue(v['summary']['bt2020'])
        self.assertEqual(v['summary']['modes'], E.summary(SAMSUNG)['modes'], 'video modes untouched')
        v = edit(v['json'], 'features', {'hdr10': False, 'hlg': False})
        self.assertEqual(v['summary']['hdr'], ['SDR'], 'the HDR block goes when nothing but SDR is left')
        self.assertFalse(v['features']['hdr10'])

    def test_dolby_vision(self):
        v = edit(SAMSUNG, 'features', {'dolbyvision': True})
        self.assertIn('Dolby Vision', v['summary']['hdr'])
        self.assertIsNotNone(v['dv'])
        v = edit(v['json'], 'dv', {'max_cdm2': 600, 'yuv422': False})
        self.assertLess(abs(v['dv']['max_cdm2'] - 600) / 600, 0.15, v['dv'])
        self.assertFalse(v['dv']['yuv422'])
        v = edit(v['json'], 'features', {'dolbyvision': False})
        self.assertIsNone(v['dv'])

    def test_hdr10plus_and_3d(self):
        v = edit(BUILTIN, 'features', {'hdr10plus': True, 'threed': True})
        self.assertIn('HDR10+', v['summary']['hdr'])
        self.assertTrue(v['features']['threed'])
        v = edit(v['json'], 'features', {'hdr10plus': False, 'threed': False})
        self.assertNotIn('HDR10+', v['summary']['hdr'])
        self.assertFalse(v['features']['threed'])

    def two_extensions(self, first_fill=0):
        """SAMSUNG with HDR10 and BT.2020 in a SECOND CTA extension; the first
        filled with `first_fill` bytes of a vendor block (to leave no room)."""
        blk = SAMSUNG[128:256]
        dbs, dtds = E.cta_blocks(blk)
        fill = []
        while first_fill > 0:
            n = min(31, first_fill - 1)
            fill.append(E.mk_db(3, [0x00, 0x00, 0x00] + [0] * (n - 3)))
            first_fill -= n + 1
        first = E.cta_build((blk[0], blk[1], blk[3]), dbs + fill, [] if first_fill or fill else dtds)
        second = E.cta_build((2, 3, 0), [E.mk_db(7, [0x05, 0x01], 6), E.mk_db(7, [0xC0, 0x00], 5)], [])
        b = bytearray(SAMSUNG[:128]); b[126] = 2; E.fix_checksum(b)
        return bytes(b) + bytes(first) + bytes(second)

    def test_every_cta_extension(self):
        raw = self.two_extensions()
        f = edit(raw)['features']
        self.assertEqual((f['hdr10'], f['bt2020']), (True, True), 'read from the second extension')
        v = edit(raw, 'features', {'hdr10': False})
        self.assertNotIn('HDR10', v['summary']['hdr'])
        v = edit(raw, 'features', {'hdr10': True, 'hlg': True})
        blocks = [db for e in X.parse(v['json'])['extensions'] for db in e.get('data_blocks', [])
                  if db.get('block') == 'hdr_static_metadata']
        self.assertEqual(len(blocks), 1, 'one HDR block in all')
        self.assertEqual(v['summary']['hdr'], ['SDR', 'HDR10', 'HLG'])

    def test_dolby_vision_goes_where_it_fits(self):
        raw = self.two_extensions(first_fill=120 - sum(len(d) for d in E.cta_blocks(SAMSUNG[128:256])[0]))
        got = X.add_dv(raw, 1000, 'low_latency')
        exts = X.parse(X.to_json(got))['extensions']
        self.assertTrue(any(db.get('kind') == 'dolby_vision' for db in exts[1].get('data_blocks', [])))

    def full_avr_like(self, map420=None):
        """SAMSUNG's one extension with no room left (as an AVR's often is), its
        video block ending in pixel repetition SD modes and its audio block
        offering One Bit Audio (DSD), which the box cannot carry."""
        blk = SAMSUNG[128:256]
        dbs, _ = E.cta_blocks(blk)
        video = [d for d in dbs if d[0] >> 5 == 2][0]
        audio = [d for d in dbs if d[0] >> 5 == 1][0]
        rest = [d for d in dbs if d[0] >> 5 not in (1, 2)]
        tail = [14, 15, 29, 30, 35, 36, 37, 38]
        own = list(video[1:])
        own += [v for v in (1, 2, 3, 4, 5, 16, 17, 18, 19, 20, 31, 32, 33, 34, 93, 94, 95) if v not in own]
        video = E.mk_db(2, own[:20] + tail)          # the tail past the 16 the HDMI block's 3D mask covers
        audio = E.mk_db(1, list(audio[1:]) + [(9 << 3) | 5, 0x02, 0x00])
        extra = [E.mk_db(7, map420, 15)] if map420 is not None else []
        dbs = [video, audio] + rest + extra
        room = 123 - sum(len(d) for d in dbs)
        while room >= 4:                              # a few bytes may stay free: not 12
            n = min(31, room - 1)
            dbs.append(E.mk_db(3, [0x00, 0x00, 0x00] + [0] * (n - 3)))
            room -= n + 1
        b = bytearray(SAMSUNG[:128]); b[126] = 1; E.fix_checksum(b)
        return bytes(b) + bytes(E.cta_build((blk[0], blk[1], blk[3]), dbs, [])), len(video) - 1 - len(tail)

    def test_dolby_vision_made_room_for_in_256_bytes(self):
        # a repeater that keeps 256 bytes (an HDFury) drops a third block: room is made in the first
        raw, kept = self.full_avr_like()
        got = X.add_dv(raw, 1000)
        self.assertEqual(len(got), 256, 'still two blocks')
        obj = X.parse(X.to_json(got))
        dbs = obj['extensions'][0]['data_blocks']
        self.assertEqual([db.get('kind') for db in dbs if db.get('kind') == 'dolby_vision'], ['dolby_vision'])
        self.assertEqual(X.dv_form(obj)['interface'], 'standard+low_latency')
        before = X.parse(X.to_json(raw))['extensions'][0]['data_blocks']
        vid = lambda b: [v['vic'] for db in b if db.get('block') == 'video' for v in db['svds']]
        sad = lambda b: [a['format_code'] for db in b if db.get('block') == 'audio' for a in db['sads']]
        self.assertEqual(sad(dbs), [c for c in sad(before) if c != 9], 'only One Bit Audio goes')
        self.assertEqual(vid(dbs), vid(before)[:len(vid(dbs))], 'the modes in order, from the front')
        self.assertTrue(set(vid(before)) - set(vid(dbs)) <= X.VIC_PIXEL_REPEAT, 'only pixel repetition modes go')
        self.assertGreaterEqual(len(vid(dbs)), kept, "every one of the display's own modes kept")

    def test_room_from_a_detailed_timing_the_video_block_names(self):
        # an AVR's extension full with detailed timings that repeat VICs: one goes, nothing is lost
        blk = SAMSUNG[128:256]
        dbs, _ = E.cta_blocks(blk)
        video = [d for d in dbs if d[0] >> 5 == 2][0]
        dbs = [E.mk_db(2, list(video[1:]) + [v for v in (4, 5) if v not in video[1:]])] + \
              [d for d in dbs if d[0] >> 5 != 2]
        t720 = bytes.fromhex('011d007251d01e206e285500c48e2100001e')       # 1280x720p60
        t1080i = bytes.fromhex('011d8018711c1620582c2500c48e2100009e')     # 1920x1080i60
        room = 123 - sum(len(d) for d in dbs) - 36
        while room >= 4:
            n = min(31, room - 1)
            dbs.append(E.mk_db(3, [0x00, 0x00, 0x00] + [0] * (n - 3)))
            room -= n + 1
        b = bytearray(SAMSUNG[:128]); b[126] = 1; E.fix_checksum(b)
        ext = E.cta_build((blk[0], blk[1], (blk[3] & 0xF0) | 4), dbs, [bytearray(t720), bytearray(t1080i)])
        raw = bytes(b) + bytes(ext)
        self.assertEqual(len(X.parse(X.to_json(raw))['extensions'][0]['dtds']), 2, 'fixture: two DTDs')
        got = X.add_dv(raw, 1000)
        self.assertEqual(len(got), 256)
        e = X.parse(X.to_json(got))['extensions'][0]
        self.assertEqual(len(e['dtds']), 1, 'one detailed timing gone')
        self.assertEqual([db.get('kind') for db in e['data_blocks'] if db.get('kind') == 'dolby_vision'], ['dolby_vision'])
        before = X.parse(X.to_json(raw))['extensions'][0]['data_blocks']
        self.assertEqual([db for db in e['data_blocks'] if db.get('kind') != 'dolby_vision'], before[:len(e['data_blocks']) - 1],
                         'every other block as it was')
        total = sum(1 for d in X.parse(X.to_json(got))['edid']['descriptors'] if d.get('type') == 'detailed_timing') + 1
        self.assertLessEqual(e['flags']['native_dtd_count'], total, 'no more native DTDs than DTDs')

    def test_referenced_modes_are_not_dropped(self):
        # a 4:2:0 map naming the last mode: the modes stay, and the block goes in an extension of its own
        raw, _ = self.full_avr_like(map420=[0, 0, 0, 1 << 3])    # index 27, the last mode: byte 3, bit 3
        got = X.add_dv(raw, 1000)
        self.assertEqual(len(got), 384, 'a third block')
        self.assertEqual(got[128:256], raw[128:256], 'nothing dropped from the first extension')

    def test_dolby_vision_in_its_own_extension_when_all_are_full(self):
        # one CTA extension with no room (an AVR's, often): a third block carries the Dolby Vision block
        blk = SAMSUNG[128:256]
        dbs, dtds = E.cta_blocks(blk)
        room = 123 - sum(len(d) for d in dbs)
        fill = []
        while room > 0:
            n = min(31, room - 1)
            fill.append(E.mk_db(3, [0x00, 0x00, 0x00] + [0] * (n - 3)))
            room -= n + 1
        b = bytearray(SAMSUNG[:128]); b[126] = 1; E.fix_checksum(b)
        raw = bytes(b) + bytes(E.cta_build((blk[0], blk[1], blk[3]), dbs + fill, []))
        got = X.add_dv(raw, 1000)
        self.assertEqual((len(got), got[126]), (384, 2), 'a third block, counted in block 0')
        self.assertEqual(got[:126], raw[:126], 'block 0 otherwise untouched (EDID 1.3 kept)')
        self.assertEqual(got[128:256], raw[128:256], 'the full extension untouched')
        self.assertEqual(got[256 + 3], raw[128 + 3], 'byte 3 as the first extension')
        exts = X.parse(X.to_json(got))['extensions']
        self.assertEqual([db.get('kind') for db in exts[1]['data_blocks']], ['dolby_vision'])
        self.assertEqual(X.dv_form(X.parse(X.to_json(got)))['interface'], 'standard+low_latency')
        four = bytearray(raw[:128]); four[126] = 3; E.fix_checksum(four)
        with self.assertRaises(X.EditError):        # already 4 blocks: no room for another
            X.add_dv(bytes(four) + raw[128:256] * 3, 1000)

    def test_errors(self):
        with self.assertRaises(X.EditError):
            X.handle({'json': '{nope', 'op': 'validate'})
        with self.assertRaises(X.EditError):
            X.to_json(b'not an edid')
        obj = X.parse(X.to_json(SAMSUNG))
        obj['extensions'] = obj['extensions'] * 4          # 5 blocks: more than the input takes
        with self.assertRaises(X.EditError) as c:
            X.encode(obj)
        self.assertIn('at most 4', str(c.exception))


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        open(os.path.join(d, 'builtin.bin'), 'wb').write(BUILTIN)
        self.srv = vpapi.Server(('127.0.0.1', 0), vpapi.Handler)
        self.srv.store = vpapi.Store(os.path.join(d, 'settings.json'), os.path.join(d, 'run'),
                                     kernel_params=os.path.join(d, 'params'))
        self.srv.store.change(lambda d: d['processor'].update(edid_dv='edid', edid_hdr10plus='edid'))   # exact copies
        self.loads = []
        self.srv.edid = vpapi.InputEdid(self.srv.store, d, os.path.join(d, 'builtin.bin'),
                                        read_display=lambda: SAMSUNG, loader=self.loads.append)
        self.srv.store.on_change = self.srv.edid.refresh
        self.srv.edid.refresh()
        self.srv.live = vpapi.Live(os.path.join(d, 'run'), 'test')
        self.srv.web_dir = d
        self.srv.version = 'test'
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown(); self.srv.server_close(); self.tmp.cleanup()

    def call(self, method, path, body=None, ctype='application/json'):
        data = body if isinstance(body, bytes) else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', method=method, data=data,
                                     headers={'Content-Type': ctype})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                b = r.read()
                return r.status, json.loads(b) if b.startswith(b'{') else b
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_edit_and_use(self):
        code, v = self.call('GET', '/api/edid/display.json')
        self.assertEqual((code, v['summary']['name']), (200, 'SAMSUNG'))
        code, v = self.call('POST', '/api/edid/edit', {'json': v['json'], 'op': 'features', 'set': {'hdr10': True}})
        self.assertEqual(code, 200)
        code, raw = self.call('POST', '/api/edid/encode', {'json': v['json']})
        self.assertEqual(E.summary(raw)['hdr'], ['SDR', 'HDR10'])
        code, d = self.call('POST', '/api/edid/decode', raw, 'application/octet-stream')
        self.assertEqual(d['json'], v['json'])
        code, view = self.call('PUT', '/api/edid/custom', {'json': v['json']})
        self.assertEqual((code, view['custom']['hdr']), (200, ['SDR', 'HDR10']))
        self.call('PATCH', '/api/processor', {'edid_mode': 'custom'})
        self.assertEqual(self.loads[-1], raw)
        self.assertEqual(self.call('POST', '/api/edid/edit', {'json': '{bad'})[0], 400)
        self.assertEqual(self.call('GET', '/api/edid/custom.json')[1]['features']['hdr10'], True)


if __name__ == '__main__':
    unittest.main(verbosity=1)
