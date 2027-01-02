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

    def test_dolby_vision_not_in_a_third_block_that_is_there(self):
        # the display's own third block has room, its second none: not added (docs/api.md: never in a
        # third block, which a repeater that keeps 256 bytes drops), and the editor's toggle still can
        raw = self.two_extensions(first_fill=120 - sum(len(d) for d in E.cta_blocks(SAMSUNG[128:256])[0]))
        with self.assertRaises(X.EditError) as c:
            X.add_dv(raw, 1000, 'low_latency')
        self.assertIn('first two blocks', str(c.exception))
        exts = X.parse(edit(raw, 'features', {'dolbyvision': True})['json'])['extensions']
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

    def test_dv_takes_standard(self):
        raw, _ = self.full_avr_like()
        self.assertFalse(X.dv_takes_standard(raw), 'no Dolby Vision block')
        self.assertTrue(X.dv_takes_standard(X.add_dv(raw, 1000)), 'version 2, standard + low latency')
        self.assertFalse(X.dv_takes_standard(X.add_dv(raw, 1000, 'low_latency')), 'version 2, low latency only')
        self.assertTrue(X.dv_takes_standard(X.add_dv(raw, 1000, 'standard')), 'version 1, standard only')
        self.assertFalse(X.dv_takes_standard(b'not an EDID'))

    def test_dolby_vision_standard_only_is_a_version_1_block(self):
        raw, _ = self.full_avr_like()
        got = X.add_dv(raw, 1000, 'standard')
        self.assertEqual(len(got), len(X.add_dv(raw, 1000)), 'the size of the version 2 block')
        obj = X.parse(X.to_json(got))
        dv = X.dv_block(obj)
        self.assertEqual((dv['version'], dv['low_latency'], dv['yuv422_12bit'], dv['supports_2160p60']),
                         (1, 0, False, True))         # no 12-bit 4:2:2 form: the 8-bit RGB one only
        self.assertEqual(X.normalize(obj)[1]['extensions'][0]['data_blocks'][
            obj['extensions'][0]['data_blocks'].index(dv)]['_derived']['low_latency_str'], 'Only Standard')
        self.assertIsNone(X.dv_form(obj), 'not the editor\'s version 2 form')
        again = X.add_dv(got, 1000, 'low_latency')      # and it is replaced like any other
        self.assertEqual(X.dv_form(X.parse(X.to_json(again)))['interface'], 'low_latency')
        with self.assertRaises(X.EditError):
            X.add_dv(raw, 1000, 'standard_only')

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
        # a 4:2:0 map naming the last mode: the modes stay, and with no other room the block is not added
        raw, _ = self.full_avr_like(map420=[0, 0, 0, 1 << 3])    # index 27, the last mode: byte 3, bit 3
        with self.assertRaises(X.EditError) as c:
            X.add_dv(raw, 1000)
        self.assertIn('first two blocks', str(c.exception))

    def test_never_a_third_block(self):
        # one CTA extension with no room (an AVR's, often): no extension of its own, which a repeater
        # that keeps 256 bytes (an HDFury in copy mode) cuts while block 0 still counts it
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
        with self.assertRaises(X.EditError) as c:
            X.add_dv(raw, 1000)
        self.assertIn('first two blocks', str(c.exception))

    def test_hdr10plus_after_dolby_vision_stays_in_two_blocks(self):
        # Dolby Vision takes the last room: HDR10+ is not added rather than going in a third block
        raw, _ = self.full_avr_like()
        dv = X.add_dv(raw, 1000)
        self.assertEqual(len(dv), 256)
        try:
            got = X.add_hdr10plus(dv)
        except X.EditError:
            return
        self.assertEqual(len(got), 256, 'still two blocks')

    def _avr_bits(self, lat=(65, 65, 65, 65), lum=(0, 0, 0)):
        # the Samsung EDID with what an AVR's often has besides: HDMI latencies and an HDR static block
        obj = X.parse(X.to_json(SAMSUNG))
        h = X._hdmi_vsdb(obj)
        h.update(latency_present=True, i_latency_present=True, video_latency=lat[0], audio_latency=lat[1],
                 interlaced_video_latency=lat[2], interlaced_audio_latency=lat[3])
        obj['extensions'][0]['data_blocks'].append(
            {'block': 'hdr_static_metadata', 'extended_tag': 6, 'name': 'hdr_static_metadata', 'eotf': 7, 'sm': 1,
             'max_luminance': lum[0], 'max_frame_avg_luminance': lum[1], 'min_luminance': lum[2]})
        obj['extensions'][0]['padding'] = ''
        return obj

    def test_room_from_bytes_that_say_nothing(self):
        obj = self._avr_bits()
        before = X.encode(obj)[128 + 2]                       # where the data blocks end
        self.assertTrue(X._trim_hdr_static_zeros(obj))
        self.assertTrue(X._drop_interlaced_latency_as_progressive(obj))
        self.assertTrue(X._drop_latency_that_cancels(obj))
        obj['extensions'][0]['padding'] = ''
        new, back = X.normalize(obj)
        h = X._hdmi_vsdb(back)
        self.assertEqual((h['latency_present'], h['i_latency_present']), (False, False))
        hdr = [db for db in back['extensions'][0]['data_blocks'] if db.get('block') == 'hdr_static_metadata'][0]
        self.assertEqual((hdr['eotf'], hdr['sm']), (7, 1), 'the EOTFs kept')
        self.assertNotIn('max_luminance', hdr)
        self.assertEqual(sum(new[:128]) % 256, 0)
        self.assertEqual(before - new[128 + 2], 7, 'seven bytes of room')
        self.assertEqual(E.summary(new)['hdr'], E.summary(X.encode(self._avr_bits()))['hdr'])

    def test_bytes_that_say_something_stay(self):
        obj = self._avr_bits(lat=(65, 30, 80, 30), lum=(100, 0, 0))
        self.assertFalse(X._drop_interlaced_latency_as_progressive(obj), 'interlaced latencies of their own')
        self.assertFalse(X._drop_latency_that_cancels(obj), 'interlaced ones still there')
        obj = self._avr_bits(lat=(65, 30, 65, 30))
        self.assertTrue(X._drop_interlaced_latency_as_progressive(obj))
        self.assertFalse(X._drop_latency_that_cancels(obj), 'video and audio latency differ: lip sync needs them')
        obj = self._avr_bits(lum=(100, 0, 0))
        self.assertTrue(X._trim_hdr_static_zeros(obj))
        hdr = [db for db in obj['extensions'][0]['data_blocks'] if db.get('block') == 'hdr_static_metadata'][0]
        self.assertEqual(hdr.get('max_luminance'), 100, 'a peak that is given stays')
        self.assertNotIn('max_frame_avg_luminance', hdr)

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



def filled(raw, free):
    """`raw` with its CTA extension padded with blocks that say nothing (a
    reserved extended tag) until `free` bytes are left in it."""
    o = X.parse(X.to_json(raw))
    e = o['extensions'][0]
    need = 127 - e['dtd_offset'] - 18 * len(e['dtds']) - free
    while need > 0:
        n = min(need, 32)
        if need - n == 1:
            n -= 1
        e['data_blocks'].append({'block': 'extended', 'extended_tag': 0x30, 'payload': 'aa' * (n - 2)})
        need -= n
    e['padding'] = ''
    out = X.encode(o)
    assert 127 - out[130] - 18 * len(e['dtds']) == free
    return out


class RoomTest(unittest.TestCase):
    """What fits in an extension: its data blocks and detailed timings end at
    byte 126 (byte 127 is the checksum), and a data block holds 31 bytes."""

    def test_a_block_that_would_end_on_the_checksum_is_not_added(self):
        # one byte short of the room a block needs: it used to go in, its last byte the checksum
        for free, add, what in ((11, lambda r: X.add_dv(r, 1037), 'Dolby Vision'), (5, X.add_hdr10plus, 'HDR10+')):
            with self.assertRaises(X.EditError, msg=what) as c:
                add(filled(BUILTIN, free))
            self.assertIn('first two blocks', str(c.exception))
        got = X.add_dv(filled(BUILTIN, 12), 1037)              # exactly the room: to byte 126
        self.assertEqual(got[128 + 2], 127)
        self.assertEqual(got[128 + 115:128 + 127].hex(), 'eb0146d0004500825798a953', 'the whole block, as asked')
        self.assertEqual(edit(got)['dv']['max_cdm2'], 1037)
        got = X.add_hdr10plus(filled(BUILTIN, 6))
        self.assertEqual(got[128 + 121:128 + 127].hex(), 'e5018b849001')

    def test_a_detailed_timing_is_not_written_over(self):
        raw = filled(SAMSUNG, 5)                               # three DTDs, 5 bytes free; HDR10+ takes 6
        o = X.parse(X.to_json(raw))
        with self.assertRaises(X.EditError) as c:
            X.add_block(o, dict(X.DEFAULT_HDR10PLUS))
        self.assertIn('1 byte more', str(c.exception))
        self.assertEqual(X.encode(o), raw, 'and nothing changed')

    def test_room_is_made_when_one_byte_is_missing(self):
        # the block did not fit, so fit_block's steps run: a detailed timing the video block names goes
        o = X.parse(X.to_json(SAMSUNG))
        o['extensions'][0]['data_blocks'].append(dict(X.DEFAULT_HDR_STATIC, eotf=X.EOTF_SDR | X.EOTF_PQ))
        o['extensions'][0]['padding'] = ''
        raw = filled(X.encode(o), 5)                           # offers HDR10; HDR10+ takes 6 bytes
        got = X.add_hdr10plus(raw)
        e = X.parse(X.to_json(got))['extensions'][0]
        self.assertEqual(len(e['dtds']), 2, 'one of three detailed timings made the room')
        self.assertIn('HDR10+', E.summary(got)['hdr'])
        self.assertEqual(got[128 + 127], (-sum(got[128:255])) & 0xFF)

    def test_a_data_block_over_31_bytes_is_refused(self):
        o = X.parse(X.to_json(SAMSUNG))
        v = X.find(o, block='video')
        have = {s['vic'] for s in v['svds']}
        v['svds'] += [{'vic': n, 'native': False} for n in range(60, 100) if n not in have][:32 - len(v['svds'])]
        for e in o['extensions']:
            e['padding'], e['dtds'] = '', []
        with self.assertRaises(X.EditError) as c:
            X.encode(o)
        self.assertIn('at most 31', str(c.exception))
        v['svds'].pop()                                        # 31: the most
        self.assertEqual(X.encode(o)[128 + 4], 0x40 | 31)
        o = X.parse(X.to_json(SAMSUNG))
        o['extensions'][0]['data_blocks'].append({'block': 'extended', 'extended_tag': 0x30, 'payload': 'aa' * 31})
        o['extensions'][0]['padding'] = ''
        with self.assertRaises(X.EditError):                   # an extended block: its tag byte counts
            X.encode(o)

    def many_modes(self, n, hf):
        """SAMSUNG with `n` modes in its video block, and an HDMI Forum block if `hf`."""
        o = X.parse(X.to_json(SAMSUNG))
        e = o['extensions'][0]
        v = X.find(o, block='video')
        have = {s['vic'] for s in v['svds']}
        v['svds'] += [{'vic': x, 'native': False} for x in (1, 2, 3, 6, 7, 17, 18, 21, 22, 33, 34, 39, 60, 61, 62, 63, 64,
                                                             65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79)
                      if x not in have][:n - len(v['svds'])]
        if hf:
            e['data_blocks'].append(dict(X.DEFAULT_HF_VSDB, max_tmds_char_rate_byte=0, scdc_present=False))
        e['padding'] = ''
        return X.encode(o)

    def test_4k_for_a_display_with_many_modes(self):
        got = X.add_4k(self.many_modes(26, True))              # 26 + 5: the most a video block holds
        self.assertEqual(got[128 + 4], 0x40 | 31)
        self.assertIn('3840x2160p', [m['mode'] for m in E.summary(got)['modes']])
        for hf in (False, True):                               # 27 + 5 used to go out with a length of 0
            raw = self.many_modes(27, hf)
            with self.assertRaises(X.EditError):
                X.add_4k(raw)

    def test_4k_uses_the_room_there_is(self):
        got = X.add_4k(SAMSUNG)                                # 34 bytes free: nothing has to go
        e = X.parse(X.to_json(got))['extensions'][0]
        self.assertEqual(len(e['dtds']), 3, 'every detailed timing kept')
        self.assertEqual([m for m in E.summary(got)['modes'] if not m['mode'].startswith('3840')],
                         E.summary(SAMSUNG)['modes'], "the display's own modes as they were")
        o = X.parse(X.to_json(SAMSUNG))                        # and with nothing that could go
        o['extensions'][0]['dtds'], o['extensions'][0]['flags']['native_dtd_count'] = [], 0
        o['extensions'][0]['padding'] = ''
        got = X.add_4k(X.encode(o))
        self.assertEqual(E.summary(got)['modes'][0], {'mode': '3840x2160p', 'rates': [24, 25, 30, 50, 60]})

    def short_hdmi(self):
        """SAMSUNG with an HDMI block that ends at its physical address."""
        o = X.parse(X.to_json(SAMSUNG))
        h = X.hdmi_block(o)
        for k in [k for k in h if k not in ('block', 'oui', 'vendor', 'kind', 'phys_addr')]:
            del h[k]
        o['extensions'][0]['padding'] = ''
        return X.encode(o)

    def test_4k_with_an_hdmi_block_that_ends_at_its_address(self):
        got = X.add_4k(self.short_hdmi())
        h = X.hdmi_block(X.parse(X.to_json(got)))
        self.assertEqual(h['max_tmds_clock_byte'], 60, '300 MHz written')
        self.assertEqual((h['phys_addr'], h['supports_ai'], h['dc_30bit']), ('3.0.0.0', False, False))
        self.assertEqual(E.summary(got)['max_tmds_mhz'], 600)

    def test_3d_with_an_hdmi_block_that_ends_at_its_address(self):
        v = edit(self.short_hdmi(), 'features', {'threed': True})
        self.assertTrue(v['features']['threed'])
        v = edit(v['json'], 'features', {'threed': False})
        self.assertFalse(v['features']['threed'])

    def test_4k_by_hdmi_vic_is_4k(self):
        # an HDMI 1.4 display's 2160p30 (HDMI_VIC 1, no CTA-861 VIC): it has 4K, and is copied as it is
        o = X.parse(X.to_json(SAMSUNG))
        h = X.hdmi_block(o)
        h['hdmi_video_hex'] = '002001'                          # no 3D, one HDMI_VIC: 1
        h['max_tmds_clock_byte'] = 60
        o['extensions'][0]['padding'] = ''
        raw = X.encode(o)
        self.assertIn({'mode': '3840x2160p', 'rates': [30]}, E.summary(raw)['modes'])
        self.assertEqual(X.add_4k(raw), raw)
        # after the latencies, when the block has them; none without HDMI_Video_present
        self.assertEqual(E.hdmi_vics(bytes.fromhex('6e030c001000003ca0010100400103')), [1, 3])
        self.assertEqual(E.hdmi_vics(bytes.fromhex('68030c001000003c00')), [])

    def three_blocks(self, room_in_second):
        """BUILTIN with a third block (a CTA extension with nothing in it),
        its second block full unless `room_in_second`."""
        o = X.parse(X.to_json(BUILTIN if room_in_second else filled(BUILTIN, 0)))
        o['extensions'].append({'type': 'cta-861', 'revision': 3, 'flags': dict(o['extensions'][0]['flags']),
                                'dtd_offset': 4, 'data_blocks': [], 'dtds': [], 'padding': ''})
        return X.encode(o)

    def test_never_in_a_display_s_own_third_block(self):
        raw = self.three_blocks(False)
        self.assertEqual(len(raw), 384)
        with self.assertRaises(X.EditError) as c:
            X.add_dv(raw, 1037)
        self.assertIn('first two blocks', str(c.exception))
        got = X.add_dv(self.three_blocks(True), 1037)
        self.assertIn(bytes.fromhex('46d000'), got[128:256])
        self.assertNotIn(bytes.fromhex('46d000'), got[256:])


if __name__ == '__main__':
    unittest.main(verbosity=1)


class LimitToInputTest(unittest.TestCase):
    """An EDID copied from a display that takes more than the HDMI 2.0 input:
    an Anthem AVM 70 in front of a JVC NZ9 (8K and 4K 120 modes, FRL, DSC)."""
    RAW = open(os.path.join(HERE, 'data', 'edid_anthem_avm70_nz9.bin'), 'rb').read()

    def test_modes_past_the_input_are_left_out(self):
        out = X.limit_to_input(self.RAW)
        self.assertEqual(E.validate(out), out)
        s = E.summary(out)
        self.assertNotIn('7680x4320p', [m['mode'] for m in s['modes']])
        self.assertEqual(next(m for m in s['modes'] if m['mode'] == '3840x2160p')['rates'], [24, 25, 30, 50, 60])
        self.assertEqual(s['frl'], 0, 'no FRL rate offered')
        self.assertEqual(s['hdr'], E.summary(self.RAW)['hdr'], 'its HDR formats as they were')

    def test_the_420_map_names_the_same_modes(self):
        def in_420(raw):
            obj = X.parse(X.to_json(raw))
            svds = [s['vic'] for e in X.cta_exts(obj) for db in e['data_blocks'] if db.get('block') == 'video'
                    for s in db['svds']]
            m = next(db for e in X.cta_exts(obj) for db in e['data_blocks']
                     if db.get('block') == 'ycbcr420_capability_map')
            bits = bytes.fromhex(m['map'])
            return [v for i, v in enumerate(svds) if i // 8 < len(bits) and bits[i // 8] >> (i % 8) & 1]
        before = [v for v in in_420(self.RAW) if v not in X.VIC_PAST_THE_INPUT]
        self.assertEqual(in_420(X.limit_to_input(self.RAW)), before)
        self.assertEqual(before, [101, 102, 96, 97], '4K at 50 and 60 Hz')

    def test_dolby_vision_then_fits(self):
        with self.assertRaises(X.EditError):
            X.add_dv(self.RAW, 1000, 'standard+low_latency')
        out = X.add_dv(X.limit_to_input(self.RAW), 1000, 'standard+low_latency')
        self.assertIn('Dolby Vision', E.summary(out)['hdr'])

    def test_an_edid_with_nothing_past_the_input_is_left(self):
        self.assertIs(X.limit_to_input(SAMSUNG), SAMSUNG)
