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
