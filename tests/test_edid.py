#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for the input EDID: src/vpapi/edid.py (checks, summary, the input's
file format) and vpapi's InputEdid (keeping the input's EDID what the settings
say: follow = an exact copy of the display's) and /api/edid.

  python3 tests/test_edid.py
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
import edidedit as D  # noqa: E402
import vpapi  # noqa: E402

SAMSUNG = open(os.path.join(HERE, 'data', 'edid_samsung_1080p_sdr.bin'), 'rb').read()


def follow_of(raw):
    """What Follow Display presents for `raw` with nothing else added: 4K for
    a display that has none."""
    import edidedit
    return edidedit.add_4k(raw)


def mode_names(raw, drop_added_4k_of=None):
    """The EDID's modes by name; with `drop_added_4k_of`, less the 2160p that
    Follow adds when that display has none."""
    names = {m['mode'] for m in E.summary(raw)['modes']}
    if drop_added_4k_of is not None and '3840x2160p' not in mode_names(drop_added_4k_of):
        names.discard('3840x2160p')
    return names
BUILTIN = open(os.path.join(HERE, '..', 'edid', 'symphonyvp.bin'), 'rb').read()


def with_blocks(edid, extra):
    """edid with data blocks added to its first CTA extension."""
    d = bytearray(edid)
    blk = d[128:256]
    dbs, dtds = E.cta_blocks(blk)
    d[128:256] = E.cta_build((blk[0], blk[1], blk[3]), dbs + extra, dtds)
    return bytes(d)


# A 4K120 HDMI 2.1 Dolby Vision TV, made from the Samsung: VICs 97 (4K60) and
# 118 (4K120), DV, an HF-VSDB with 1200 MHz / FRL 6, FreeSync, HDR luminance.
TV21 = with_blocks(SAMSUNG, [
    E.mk_db(2, [97, 118, 63]),
    E.mk_db(7, [0x46, 0xD0, 0x00, 0x48, 0x03, 0x76, 0x82, 0x5E, 0x6D, 0x95], 1),
    E.mk_db(3, [0xD8, 0x5D, 0xC4, 0x01, 0xF0, 0xFA, 0x6B, 0x01, 0x10, 0x3B, 0x00]),
    E.mk_db(3, [0x1A, 0x00, 0x00, 0x01, 0x01, 0x30, 0x78]),
    E.mk_db(7, [0x05, 0x01, 0x8A, 0x60, 0x40], 6),
])


def edid_of(base, exts):
    """An EDID of `base`'s first block and the extension blocks `exts`."""
    b = bytearray(base[:128])
    b[126] = len(exts)
    E.fix_checksum(b)
    return bytes(b) + b''.join(bytes(x) for x in exts)


def eeodb(base, n_ext):
    """`base` (two blocks) with an HDMI Forum EEODB saying it has `n_ext`
    extensions, and that many: the base block still says 1."""
    blk = SAMSUNG[128:256]
    dbs, dtds = E.cta_blocks(blk)
    first = E.cta_build((blk[0], blk[1], blk[3]), [E.mk_db(7, [n_ext], 0x78)] + dbs, dtds)
    more = [E.cta_build((2, 3, 0), [E.mk_db(7, [0x05, 0x01], 6)], []) for _ in range(n_ext - 1)]
    d = bytearray(edid_of(base, [first] + more))
    d[126] = 1
    E.fix_checksum(memoryview(d)[:128])
    return bytes(d)


def vpapi_engine(d):
    with open(os.path.join(d, 'run', 'engine.conf')) as f:
        return dict(line.strip().split('=', 1) for line in f if '=' in line and not line.startswith('#'))


class EdidTest(unittest.TestCase):
    def test_validate(self):
        self.assertEqual(E.validate(SAMSUNG), SAMSUNG)
        with self.assertRaises(E.EdidError):
            E.validate(SAMSUNG[:200])
        bad = bytearray(SAMSUNG); bad[20] ^= 1
        with self.assertRaises(E.EdidError):
            E.validate(bytes(bad))

    def test_summary(self):
        s = E.summary(SAMSUNG)
        self.assertEqual(s['name'], 'SAMSUNG')
        self.assertEqual(s['hdr'], ['SDR'])
        self.assertIn({'mode': '1920x1080i', 'rates': [60, 60.05]}, s['modes'])
        t = E.summary(TV21)
        self.assertEqual(t['hdr'], ['SDR', 'HDR10', 'Dolby Vision'])
        self.assertEqual((t['frl'], t['max_tmds_mhz']), (6, 1200))
        self.assertIn(120, next(m['rates'] for m in t['modes'] if m['mode'] == '3840x2160p'))
        self.assertEqual(E.summary(b'nope')['valid'], False)

    def test_hdmi_forum_block_count_override(self):
        three = eeodb(SAMSUNG, 2)
        self.assertEqual(len(E.validate(three)), 384)
        self.assertEqual(E.summary(three)['blocks'], 3)
        self.assertIn('HDR10', E.summary(three)['hdr'], 'the third block is read')
        with self.assertRaisesRegex(E.EdidError, '5 blocks; the input takes at most 4'):
            E.validate(eeodb(SAMSUNG, 4))
        self.assertEqual(len(E.validate(three[:256])), 256, 'a short read: the base count')

    def test_port_file(self):
        f = E.port_file(SAMSUNG)
        self.assertEqual(len(f), 1025)
        self.assertEqual(f[0], 0x11)
        self.assertEqual(f[1:257], SAMSUNG)
        self.assertEqual(f[513:769], SAMSUNG)


class InputEdidTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.builtin = os.path.join(self.dir, 'builtin.bin')
        open(self.builtin, 'wb').write(BUILTIN)
        self.store = vpapi.Store(os.path.join(self.dir, 'settings.json'), os.path.join(self.dir, 'run'),
                                 kernel_params=os.path.join(self.dir, 'params'))
        self.display = SAMSUNG
        self.loads = []

    def tearDown(self):
        self.tmp.cleanup()

    def make(self):
        x = vpapi.InputEdid(self.store, self.dir, self.builtin, read_display=lambda: self.display,
                            loader=self.loads.append)
        self.store.on_change = x.refresh
        return x

    def test_follow_is_the_default_and_loads_once(self):
        self.store.change(lambda d: d['processor'].update(edid_dv='edid', edid_hdr10plus='edid'))   # exact copies: nothing added
        x = self.make()
        self.assertTrue(x.refresh())
        self.assertEqual(self.loads, [follow_of(SAMSUNG)], 'a copy, with 4K for a 1080p display')
        self.assertFalse(x.refresh(), 'unchanged: the input is not re-announced')
        self.assertEqual(len(self.loads), 1)
        self.assertEqual(x.state['source'], 'follow')

    def test_source_direct_offers_the_displays_own_formats(self):
        """Source Direct All: the display's EDID (4K added), whatever Input EDID,
        Dolby Vision and HDR10+ say; the settings' EDID again with None,
        and while the test's flag file exists."""
        x = self.make()
        x.refresh()
        added = self.loads[-1]
        self.assertNotEqual(added, follow_of(SAMSUNG), 'the defaults add Dolby Vision and HDR10+')
        self.store.change(lambda d: d['profiles'][0].update(source_direct='all'))
        self.assertEqual(self.loads[-1], follow_of(SAMSUNG), "the display's own, with 4K")
        self.assertEqual(x.state['source'], 'source_direct')
        self.assertIn('Source Direct', x.state['note'])
        for mode in ('builtin', 'custom'):
            self.store.change(lambda d: d['processor'].update(edid_mode=mode))
            self.assertEqual(self.loads[-1], follow_of(SAMSUNG), mode)
        self.store.change(lambda d: d['processor'].update(edid_mode='follow_strict'))
        self.assertEqual(self.loads[-1], SAMSUNG, 'strict: not even 4K added')
        self.store.change(lambda d: d['processor'].update(edid_mode='follow'))
        open(os.path.join(self.store.run_dir, vpapi.EDID_AS_SET_FLAG), 'w').close()
        x.refresh()
        self.assertEqual(self.loads[-1], added, "a test's flag: the settings' EDID")
        os.remove(os.path.join(self.store.run_dir, vpapi.EDID_AS_SET_FLAG))
        x.refresh()
        self.assertEqual(self.loads[-1], follow_of(SAMSUNG))
        self.store.change(lambda d: d['profiles'][0].update(source_direct='none'))
        self.assertEqual(self.loads[-1], added)

    def test_source_direct_by_format_offers_the_displays_own_of_it(self):
        """One format sent on: of that one what the display takes, the rest as set."""
        x = self.make()
        # (HLG aside: the built-in EDID offers it, the displays here do not)
        hdr = lambda: [k for k in E.summary(self.loads[-1])['hdr'] if k != 'HLG']
        choose = lambda v, mode='follow': self.store.change(
            lambda d: (d['profiles'][0].update(source_direct=v), d['processor'].update(edid_mode=mode)))
        x.refresh()
        self.assertEqual(hdr(), ['SDR', 'HDR10', 'Dolby Vision', 'HDR10+'])
        for mode in ('follow', 'builtin'):                         # an SDR display: that format is withheld
            choose('dv', mode)
            self.assertEqual(hdr(), ['SDR', 'HDR10', 'HDR10+'], mode)
            self.assertIn('takes no Dolby Vision', x.state['note'])
            choose('hdr10plus', mode)
            self.assertEqual(hdr(), ['SDR', 'HDR10', 'Dolby Vision'], mode)
            choose('dv_hdr10plus', mode)
            self.assertEqual(hdr(), ['SDR', 'HDR10'], mode)
            choose('hdr10', mode)
            self.assertNotIn('HDR10', hdr(), mode)
        self.display = TV21                                        # HDR10 and Dolby Vision, no HDR10+
        choose('none')
        theirs = D.find(D.parse(D.to_json(TV21)), kind='dolby_vision')
        for mode in ('follow', 'builtin'):
            choose('dv_hdr10plus', mode)
            x.refresh()
            self.assertEqual(hdr(), ['SDR', 'HDR10', 'Dolby Vision'], mode)
            self.assertEqual(D.find(D.parse(D.to_json(self.loads[-1])), kind='dolby_vision'), theirs, mode)
            choose('hdr10', mode)
            self.assertIn('HDR10', hdr(), mode)
        choose('dv', 'follow_strict')
        self.assertEqual(self.loads[-1], TV21, 'strict: byte for byte')

    def test_follow_strict_is_the_display_exactly(self):
        # Default Dolby Vision and HDR10+ settings: strict adds neither, nor 4K.
        self.store.change(lambda d: d['processor'].update(edid_mode='follow_strict'))
        x = self.make()
        self.assertTrue(x.refresh())
        self.assertEqual(self.loads, [SAMSUNG], 'the 1080p SDR display byte for byte')
        self.assertEqual(x.state['source'], 'follow_strict')
        self.display = TV21
        self.assertTrue(x.refresh())
        self.assertEqual(self.loads[-1], TV21)
        self.store.change(lambda d: d['processor'].update(edid_mode='follow'))
        self.assertNotEqual(self.loads[-1], SAMSUNG)
        self.store.change(lambda d: d['processor'].update(edid_mode='follow_strict'))
        self.assertEqual(self.loads[-1], TV21)

    def test_follow_strict_with_no_display_seen_is_the_builtin_as_usual(self):
        self.display = None
        self.store.change(lambda d: d['processor'].update(edid_mode='follow_strict'))
        x = self.make(); x.refresh()
        self.assertEqual(x.state['source'], 'builtin')
        self.assertIn('Dolby Vision', E.summary(self.loads[-1])['hdr'], 'the built-in one gets the settings')

    def test_strict_hides_what_it_does_not_use(self):
        by_key = {e['key']: e for e in vpapi.PROCESSOR_SCHEMA}
        for k in ('edid_dv', 'lldv_mode', 'lldv_shared', 'edid_lldv_nits', 'edid_hdr10plus'):
            self.assertNotIn('follow_strict', by_key[k]['when']['edid_mode'], k)
            self.assertIn('follow', by_key[k]['when']['edid_mode'], k)
        self.assertIn('follow_strict', [c[0] for c in by_key['edid_mode']['choices']])

    def test_restart_does_not_reannounce(self):
        self.make().refresh()
        y = self.make()
        self.assertFalse(y.refresh(), 'what was loaded before is what boot loads')

    def test_display_change_and_absence(self):
        self.store.change(lambda d: d['processor'].update(edid_dv='edid', edid_hdr10plus='edid'))   # exact copies: nothing added
        x = self.make(); x.refresh()
        self.display = TV21
        self.assertTrue(x.refresh())
        self.assertEqual(self.loads[-1], TV21, 'exact, Dolby Vision and 4K120 included')
        self.display = None
        self.assertFalse(x.refresh(), 'display off: keeps following the last one seen')
        self.assertIn('not connected', x.state['note'])

    def test_modes_and_custom(self):
        self.store.change(lambda d: d['processor'].update(edid_dv='edid', edid_hdr10plus='edid'))   # exact copies: nothing added
        x = self.make(); x.refresh()
        self.store.change(lambda d: d['processor'].update(edid_mode='builtin'))
        self.assertEqual(self.loads[-1], BUILTIN)
        self.store.change(lambda d: d['processor'].update(edid_mode='custom'))
        self.assertEqual(x.state['source'], 'builtin')
        self.assertIn('No custom EDID', x.state['note'])
        x.set_custom(TV21)
        self.assertEqual(self.loads[-1], TV21, 'custom: exactly as uploaded')
        x.delete_custom()
        self.assertEqual(self.loads[-1], BUILTIN)
        self.store.change(lambda d: d['processor'].update(edid_mode='follow'))
        self.assertEqual(self.loads[-1], follow_of(SAMSUNG))
        self.store.undo_last()
        self.assertEqual(self.loads[-1], BUILTIN, 'undo restores the EDID too')

    def test_display_edid_too_big(self):
        self.store.change(lambda d: d['processor'].update(edid_dv='edid', edid_hdr10plus='edid'))   # exact copies: nothing added
        big = bytearray(SAMSUNG); big[126] = 4
        b0 = bytearray(big[:128]); E.fix_checksum(b0); big[:128] = b0
        self.display = bytes(big) + bytes(128 * 3)
        x = self.make()
        self.assertFalse(x.refresh(), 'stays on the built-in EDID boot loaded')
        self.assertEqual(x.state['source'], 'builtin')
        self.assertIn('at most 4', x.state['note'])

    def test_dolby_vision_standard_and_low_latency_by_default(self):
        import edidedit as X
        for mode, display, base in (('follow', SAMSUNG, SAMSUNG), ('builtin', SAMSUNG, BUILTIN),
                                    ('follow', TV21, TV21)):
            self.loads.clear()
            self.display = display
            self.store.change(lambda d: d['processor'].update(edid_mode=mode))
            x = self.make(); x.refresh()
            got = self.loads[-1]
            self.assertIn('Dolby Vision', E.summary(got)['hdr'], mode)
            self.assertEqual(mode_names(got, base if mode == 'follow' else None), mode_names(base),
                             'the modes, untouched (but for 4K added)')
            dvs = [db for e in X.parse(X.to_json(got))['extensions'] for db in e.get('data_blocks', [])
                   if db.get('kind') == 'dolby_vision']
            self.assertEqual(len(dvs), 1, 'one Dolby Vision block')
            dv = X.handle({'json': X.to_json(got), 'op': 'validate'})['dv']
            self.assertEqual((dv['interface'], dv['max_cdm2']), ('standard+low_latency', 1037),
                             'standard (TV-led) and low latency at the Shared level')

    def test_lldv_tone_mapping_sets_the_target(self):
        import edidedit as X
        x = self.make(); x.refresh()

        def target():
            return X.handle({'json': X.to_json(self.loads[-1]), 'op': 'validate'})['dv']['max_cdm2']
        self.assertEqual(target(), 1037, 'Shared, the default, at 1000: the value the block holds nearest it')
        for level, held in ((300, 320), (500, 499), (700, 669), (1500, 1604), (1000, 1037)):
            self.store.change(lambda d: d['processor'].update(lldv_shared=level))
            self.assertEqual(target(), held, f'Shared Level {level}')
        self.store.change(lambda d: d['processor'].update(lldv_mode='processor'))
        self.assertEqual(target(), 9434)
        # Player maps: the active profile's Display Peak, the nearest value below it
        self.store.change(lambda d: (d['processor'].update(lldv_mode='player'),
                                     d['profiles'][0].update(display_peak=140)))
        self.assertEqual(target(), 128)
        self.store.change(lambda d: d['profiles'][0].update(display_peak=600))     # follows the profile
        self.assertEqual(target(), 578)
        self.store.change(lambda d: d['profiles'][0].update(display_peak=40))      # below the lowest: the lowest
        self.assertEqual(target(), 93)
        self.store.change(lambda d: d['processor'].update(lldv_mode='custom', edid_lldv_nits=2484))
        self.assertEqual(target(), 2484)
        # the block names BT.2020 primaries: the player leaves the colours to the processor (Video Output Format)
        dv = [db for db in X.parse(X.to_json(self.loads[-1]))['extensions'][0]['data_blocks']
              if db.get('kind') == 'dolby_vision'][0]
        prim = {k: base + dv[key] / 256 for k, key, base, hi in X.PRIMARIES}
        for k, want in (('Rx', 0.708), ('Ry', 0.292), ('Gx', 0.170), ('Gy', 0.797), ('Bx', 0.131), ('By', 0.046)):
            self.assertAlmostEqual(prim[k], want, delta=0.004, msg=k)

    def test_add_lldv_on_top_of_follow(self):
        import edidedit as X
        x = self.make(); x.refresh()
        self.store.change(lambda d: d['processor'].update(edid_dv='lldv', lldv_mode='custom', edid_lldv_nits=3857))
        got = self.loads[-1]
        self.assertIn('Dolby Vision', E.summary(got)['hdr'])
        self.assertEqual(mode_names(got, SAMSUNG), mode_names(SAMSUNG), 'the display\'s modes, untouched')
        dv = X.handle({'json': X.to_json(got), 'op': 'validate'})['dv']
        self.assertEqual((dv['max_cdm2'], dv['interface']), (3857, 'low_latency'))
        self.store.change(lambda d: d['processor'].update(edid_lldv_nits=203))
        self.assertEqual(X.handle({'json': X.to_json(self.loads[-1]), 'op': 'validate'})['dv']['max_cdm2'], 203)
        self.store.change(lambda d: d['processor'].update(edid_dv='edid', edid_hdr10plus='edid'))
        self.assertEqual(self.loads[-1], follow_of(SAMSUNG), 'as the EDID has it, with 4K: the copy again')
        self.store.change(lambda d: d['processor'].update(edid_hdr10plus='on'))
        self.display = TV21                            # a TV with its own Dolby Vision block
        self.store.change(lambda d: d['processor'].update(edid_dv='lldv'))
        dvs = [db for db in X.parse(X.to_json(self.loads[-1]))['extensions'][0]['data_blocks'] if db.get('kind') == 'dolby_vision']
        self.assertEqual(len(dvs), 1, 'one Dolby Vision block, not two')
        self.assertEqual(dvs[0]['interface'], 'low_latency')
        expect = {k: v for k, v in X.DEFAULT_DV.items() if k not in ('target_max_pq_raw',)}
        self.assertEqual({k: dvs[0].get(k) for k in expect}, expect, 'the TV\'s block is replaced by ours')

    def test_dolby_vision_standard_only(self):
        # a player that sends low latency whenever it is offered (a Kaleidescape): a version 1 block,
        # which can say standard only (a version 2 block always offers low latency)
        import edidedit as X
        for display in (SAMSUNG, TV21):                # without and with a Dolby Vision block of its own
            self.display = display
            x = self.make(); x.refresh()
            self.store.change(lambda d: d['processor'].update(edid_dv='standard_only'))
            got = self.loads[-1]
            self.assertIn('Dolby Vision', E.summary(got)['hdr'])
            self.assertEqual(mode_names(got, display), mode_names(display), 'the display\'s modes, untouched')
            dvs = [db for e in X.parse(X.to_json(got))['extensions'] for db in e.get('data_blocks', [])
                   if db.get('kind') == 'dolby_vision']
            self.assertEqual(len(dvs), 1, 'one Dolby Vision block')
            self.assertEqual((dvs[0]['version'], dvs[0]['low_latency']), (1, 0), 'standard only')
            self.assertEqual({k: dvs[0].get(k) for k in X.DEFAULT_DV_STANDARD}, X.DEFAULT_DV_STANDARD)
            self.assertIsNone(x.dv_target(), 'no low latency target')
            self.store.change(lambda d: d['processor'].update(edid_dv='standard'))
            dv = X.handle({'json': X.to_json(self.loads[-1]), 'op': 'validate'})['dv']
            self.assertEqual(dv['interface'], 'standard+low_latency', 'and back')

    def test_hdr10plus_offered_on_top(self):
        import edidedit as X
        self.display = TV21                            # a TV with HDR10
        x = self.make(); x.refresh()
        got = self.loads[-1]                           # offered by default
        self.store.change(lambda d: d['processor'].update(edid_hdr10plus='edid'))
        self.assertNotIn('HDR10+', E.summary(self.loads[-1])['hdr'])
        self.store.change(lambda d: d['processor'].update(edid_hdr10plus='on'))
        self.assertEqual(self.loads[-1], got)
        self.assertEqual(E.summary(got)['hdr'][-1], 'HDR10+')
        self.assertIn('Dolby Vision', E.summary(got)['hdr'], 'beside the Dolby Vision block')
        self.assertEqual(E.summary(got)['modes'], E.summary(TV21)['modes'], 'the display\'s modes, untouched')
        self.assertEqual(X.add_hdr10plus(got), got, 'one block, not two')
        self.store.change(lambda d: d['processor'].update(edid_hdr10plus='edid', edid_dv='edid'))
        self.assertEqual(self.loads[-1], TV21, 'as the EDID has it: the exact copy again')
        # an EDID without HDR10 is left alone: HDR10+ is HDR10 with more
        self.assertNotIn('HDR10', E.summary(SAMSUNG)['hdr'])
        self.assertEqual(X.add_hdr10plus(SAMSUNG), SAMSUNG)

    def test_hdr10_offered_for_an_sdr_display(self):
        import edidedit as X
        self.display = SAMSUNG                         # an SDR TV: no HDR10
        x = self.make(); x.refresh()
        got = self.loads[-1]
        for h in ('HDR10', 'HDR10+', 'Dolby Vision'):
            self.assertIn(h, E.summary(got)['hdr'], 'HDR10, and HDR10+ and Dolby Vision on it')
        f = X.features(X.parse(X.to_json(got)))
        self.assertTrue(f['hdr10'] and f['bt2020'])
        self.assertFalse(f['hlg'], 'only HDR10 is added')
        modes = {m['mode']: m['rates'] for m in E.summary(got)['modes']}
        self.assertEqual(modes.pop('3840x2160p'), [24, 25, 30, 50, 60], '4K added for a 1080p display')
        self.assertEqual(set(modes), mode_names(SAMSUNG), 'the display\'s own modes kept')
        self.assertEqual(E.summary(got)['max_tmds_mhz'], 600)
        self.assertEqual(X.add_hdr10(got), got, 'offered once')
        self.assertEqual(X.add_4k(got), got, '4K offered once')
        # the display's 3D modes stay its own: the mask names the same SVDs
        self.assertEqual(X.hdmi_block(X.parse(X.to_json(got)))['hdmi_video_hex'],
                         X.hdmi_block(X.parse(X.to_json(SAMSUNG)))['hdmi_video_hex'])
        self.store.change(lambda d: d['processor'].update(edid_hdr10plus='edid', edid_dv='edid'))
        self.assertIn('3840x2160p', [m['mode'] for m in E.summary(self.loads[-1])['modes']],
                      'Follow adds 4K whatever the HDR settings')
        self.assertEqual(self.loads[-1], X.add_4k(SAMSUNG))
        self.assertEqual(X.add_hdr10(TV21), TV21, 'a display with HDR10 is left as it is')
        self.store.change(lambda d: d['processor'].update(edid_mode='custom'))
        x.set_custom(SAMSUNG)
        self.assertEqual(self.loads[-1], SAMSUNG, 'a custom EDID is presented as uploaded: no 4K added')

    def test_add_4k_3d_for_all_made_a_mask(self):
        import edidedit as X
        obj = X.parse(X.to_json(SAMSUNG))
        h = X.hdmi_block(obj)
        v = bytearray(bytes.fromhex(h['hdmi_video_hex']))
        # 3D_Multi_present 01: the structures apply to all of the first 16 SVDs
        at = 2 + (v[1] >> 5)
        del v[at + 2:at + 4]
        v[0] = (v[0] & ~0x60 & 0xFF) | 0x20
        v[1] -= 2
        h['hdmi_video_hex'] = v.hex()
        raw, _ = X.normalize(obj)
        got = X.parse(X.to_json(X.add_4k(raw)))
        g = bytes.fromhex(X.hdmi_block(got)['hdmi_video_hex'])
        self.assertEqual(g[0] & 0x60, 0x40, 'now a mask')
        n = len(X.find(X.parse(X.to_json(SAMSUNG)), block='video')['svds'])
        self.assertEqual(int.from_bytes(g[at + 2:at + 4], 'big'), (1 << n) - 1, 'the display\'s own SVDs only')

    def test_engine_lldv_target_is_the_one_served(self):
        import edidedit as X
        x = self.make(); x.refresh()
        self.store.follow_lldv(True)
        target = lambda: vpapi_engine(self.dir)['lldv_target']
        self.store.change(lambda d: d['processor'].update(lldv_shared=500))
        self.assertEqual(target(), '499', 'our block: the Shared level it holds')
        # a custom EDID with its own Dolby Vision block, presented as it is: that block's target
        dv = X.add_dv(SAMSUNG, 3857, 'low_latency')
        self.store.change(lambda d: d['processor'].update(edid_dv='edid', edid_mode='custom'))
        x.set_custom(dv)
        self.assertEqual(target(), '3857')
        self.store.change(lambda d: d['profiles'][0].update(mode='fixed'))
        self.assertEqual(vpapi_engine(self.dir)['fixed_peak'], '3857')
        # no Dolby Vision block: nothing known, no ceiling
        self.store.change(lambda d: d['processor'].update(edid_mode='follow'))
        self.assertEqual(target(), '0')
        # the default again: our block on the display's EDID
        self.store.change(lambda d: d['processor'].update(edid_dv='standard'))
        self.assertEqual(target(), '499')

    def test_3d_422_withdrawn_while_flagged(self):
        # vpin flags a frame packed 3D input arriving as 4:2:2: 4:2:2 is withdrawn, nothing else changes
        x = self.make(); x.refresh()
        plain = self.loads[-1]
        self.assertTrue(plain[131] & 0x10, 'the display offers 4:2:2')
        flag = os.path.join(self.dir, 'run', vpapi.FP422_FLAG)
        os.makedirs(os.path.dirname(flag), exist_ok=True)
        open(flag, 'w').write('1')
        self.assertTrue(x.refresh(), 're-announced')
        got = self.loads[-1]
        self.assertFalse(got[131] & 0x10)
        self.assertTrue(got[131] & 0x20, '4:4:4 still offered')
        self.assertEqual(E.validate(got), got, 'checksums right')
        self.assertEqual(bytes(b for i, b in enumerate(got) if i not in (131, 255)),
                         bytes(b for i, b in enumerate(plain) if i not in (131, 255)), 'nothing else changed')
        self.assertTrue(x.view()['no_ycbcr422_for_3d'])
        os.unlink(flag)
        self.assertTrue(x.refresh())
        self.assertEqual(self.loads[-1], plain, 'back exactly')
        self.assertFalse(x.refresh(), 'and not again')

    def test_never_seen_a_display(self):
        self.store.change(lambda d: d['processor'].update(edid_dv='edid', edid_hdr10plus='edid'))   # exact copies: nothing added
        self.display = None
        x = self.make()
        self.assertFalse(x.refresh(), 'the built-in EDID is what boot loaded')
        self.assertEqual(x.state['source'], 'builtin')



class ReadDisplayTest(unittest.TestCase):
    """edid.read_display: the transmitter's copy first, gated by hot-plug."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.drm = os.path.join(self.dir, 'drm_edid')
        self.raw = os.path.join(self.dir, 'rawedid')
        self.hpd = os.path.join(self.dir, 'hpd_state')

    def put(self, path, data, mode='w'):
        with open(path, mode) as f:
            f.write(data)

    def read(self):
        return E.read_display(self.drm, self.raw, self.hpd)

    def test_raw_copy_wins_over_a_stale_drm_copy(self):
        # 2026-12-18: the DRM node kept a splitter's EDID after the display changed
        stale = SAMSUNG[:128]
        self.put(self.drm, stale, 'wb')
        self.put(self.raw, SAMSUNG.hex() + '\n')
        self.put(self.hpd, '1\n')
        self.assertEqual(self.read(), SAMSUNG)

    def test_no_display_when_hot_plug_is_low(self):
        self.put(self.drm, SAMSUNG, 'wb')
        self.put(self.raw, SAMSUNG.hex())
        self.put(self.hpd, '0\n')
        self.assertIsNone(self.read())

    def test_drm_copy_when_the_raw_one_is_not_an_edid(self):
        self.put(self.drm, SAMSUNG, 'wb')
        self.put(self.raw, '00' * 256)
        self.put(self.hpd, '1')
        self.assertEqual(self.read(), SAMSUNG)

    def test_drm_copy_when_the_transmitter_has_no_files(self):
        self.put(self.drm, SAMSUNG, 'wb')
        self.assertEqual(self.read(), SAMSUNG)

    def test_nothing_anywhere(self):
        self.assertIsNone(self.read())

class EdidApiTest(unittest.TestCase):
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
                                        read_display=lambda: SAMSUNG, loader=self.loads.append,
                                        reannouncer=lambda: self.pulses.append(1))
        self.pulses = []
        self.srv.store.on_change = self.srv.edid.refresh
        self.srv.edid.refresh()
        self.srv.live = vpapi.Live(os.path.join(d, 'run'), 'test')
        self.srv.web_dir = d
        self.srv.version = 'test'
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None, raw=False):
        data = body if raw else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', method=method, data=data)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                b = r.read()
                return r.status, json.loads(b) if b.startswith(b'{') else b
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_hotplug(self):
        loads = len(self.loads)
        self.assertEqual(self.call('POST', '/api/hotplug', {}), (200, {'hotplug': True}))
        self.assertEqual(self.pulses, [1])
        self.assertEqual(len(self.loads), loads, 'the EDID is not loaded again')
        def fail():
            raise OSError('no receiver')
        self.srv.edid.reannouncer = fail
        code, e = self.call('POST', '/api/hotplug', {})
        self.assertEqual(code, 500)
        self.assertIn('no receiver', json.dumps(e))

    def test_edid_endpoints(self):
        code, v = self.call('GET', '/api/edid')
        self.assertEqual(code, 200)
        self.assertEqual(v['mode'], 'follow')
        self.assertEqual(v['display']['name'], 'SAMSUNG')
        self.assertEqual([m['mode'] for m in v['advertised']['modes']],
                         ['3840x2160p'] + [m['mode'] for m in v['display']['modes']], 'with 4K added')
        code, b = self.call('GET', '/api/edid/advertised.bin')
        self.assertEqual(b, follow_of(SAMSUNG))
        self.assertEqual(self.call('GET', '/api/edid/custom.bin')[0], 404)
        self.assertEqual(self.call('PUT', '/api/edid/custom', b'nope', raw=True)[0], 400)
        code, v = self.call('PUT', '/api/edid/custom', TV21, raw=True)
        self.assertEqual(code, 200)
        self.assertIn('Dolby Vision', v['custom']['hdr'])
        self.assertEqual(self.loads[-1], follow_of(SAMSUNG), 'saved, not used until Custom is chosen')
        code, s = self.call('PATCH', '/api/processor', {'edid_mode': 'custom'})
        self.assertEqual(code, 200)
        self.assertEqual(self.loads[-1], TV21)
        code, s = self.call('GET', '/api/schema')
        self.assertEqual([e['key'] for e in s['processor'] if e.get('group') == 'INPUT'], ['edid_mode', 'edid_dv', 'lldv_mode', 'lldv_shared', 'edid_lldv_nits', 'edid_hdr10plus'])
        self.assertEqual(self.call('DELETE', '/api/edid/custom')[1]['custom'], None)
        self.assertEqual(self.loads[-1], BUILTIN)


if __name__ == '__main__':
    unittest.main(verbosity=1)


def test_cta_blocks_of_an_overlong_extension():
    """A DTD offset past the block and a last data block cut off by the
    checksum (an Anthem AVM 70's EDID): the blocks that fit, no DTDs, no error."""
    e = E
    blk = bytearray(128)
    blk[0:4] = bytes([0x02, 0x03, 132, 0x70])
    blk[4:8] = bytes([0x43, 0x10, 0x1f, 0x05])          # a video block of three
    blk[8:124] = bytes([0x00] * 116)                    # empty blocks up to the cut one
    blk[124:127] = bytes([0xe3, 0x0f, 0xff])            # says three bytes, has two
    dbs, dtds = e.cta_blocks(blk)
    assert dbs[0] == bytearray([0x43, 0x10, 0x1f, 0x05])
    assert all(len(b) == (b[0] & 0x1f) + 1 for b in dbs)
    assert bytearray([0xe3, 0x0f, 0xff]) not in dbs
    assert dtds == []
