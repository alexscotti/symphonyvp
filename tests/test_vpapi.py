#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for src/vpapi/vpapi.py: the store, the schema checks and the HTTP API.

  python3 tests/test_vpapi.py
"""
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src', 'vpapi'))
import remote  # noqa: E402
import vpapi  # noqa: E402


def engine(run_dir):
    with open(os.path.join(run_dir, 'engine.conf')) as f:
        return dict(l.strip().split('=', 1) for l in f if '=' in l and not l.startswith('#'))


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.settings = os.path.join(self.tmp.name, 'st', 'settings.json')
        self.run = os.path.join(self.tmp.name, 'run')
        self.params = os.path.join(self.tmp.name, 'params')   # stands in for /sys/module/aml_media/parameters

    def tearDown(self):
        self.tmp.cleanup()

    def test_fresh_box_has_one_profile_and_an_engine_file(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        self.assertEqual(len(s.data['profiles']), 1)
        e = engine(self.run)
        self.assertEqual(e['display_peak'], '200')
        self.assertEqual(e['curve'], 'spline')
        self.assertEqual(e['fixed_peak'], '0')

    def test_scaling_defaults_to_the_gpu_and_custom_at_its_sharpest(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        p = s.data['processor']
        self.assertEqual((p['scaler'], p['scaling'], p['scaling_sharpness_v'], p['scaling_sharpness_h']),
                         ('gpu', 'custom', 6, 5))
        self.assertEqual(s.data['defaults_applied'], ['scaling_custom'])

    def test_a_box_already_set_up_takes_the_new_scaling_default_once(self):
        """A store from before the default changed (no `defaults_applied`)
        gets the GPU scaler and Custom at its sharpest whatever it held; after
        that what it holds is the owner's choice and stays."""
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.change(lambda d: d['processor'].update(scaler='hardware', scaling='auto', scaling_sharpness_v=8,
                                                 scaling_sharpness_h=0, osd_timeout=20))
        sid = s.data['store_id']
        with open(self.settings) as f:
            old = json.load(f)
        del old['defaults_applied']                     # as an earlier release saved it
        with open(self.settings, 'w') as f:
            json.dump(old, f)
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        p = s.data['processor']
        self.assertEqual((p['scaler'], p['scaling'], p['scaling_sharpness_v'], p['scaling_sharpness_h']),
                         ('gpu', 'custom', 6, 5))
        self.assertEqual((p['osd_timeout'], s.data['store_id']), (20, sid), 'nothing else changes')
        with open(self.settings) as f:
            self.assertEqual(json.load(f)['defaults_applied'], ['scaling_custom'], 'kept at once')
        # the owner goes back to Automatic: the next start (and release) leaves it
        s.change(lambda d: d['processor'].update(scaler='hardware', scaling='auto', scaling_sharpness_v=3))
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        p = s.data['processor']
        self.assertEqual((p['scaler'], p['scaling'], p['scaling_sharpness_v'], p['scaling_sharpness_h']),
                         ('hardware', 'auto', 3, 5))

    def test_engine_file_is_rewritten_only_when_it_changes(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        path = os.path.join(self.run, 'engine.conf')
        ino = os.stat(path).st_ino
        s.change(lambda d: d['processor'].update(osd_timeout=20))      # not the engine's
        self.assertEqual(os.stat(path).st_ino, ino)
        s.change(lambda d: d['profiles'][0].update(display_peak=300))
        self.assertNotEqual(os.stat(path).st_ino, ino)
        self.assertEqual(engine(self.run)['display_peak'], '300')

    def test_settings_of_the_wrong_shape_fall_back_to_the_previous_copy(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.change(lambda d: d['profiles'][0].update(display_peak=300))
        s.change(lambda d: d['profiles'][0].update(display_peak=400))
        with open(self.settings, 'w') as f:
            json.dump({'schema_version': vpapi.SCHEMA_VERSION, 'profiles': [1]}, f)
        self.assertEqual(vpapi.Store(self.settings, self.run, kernel_params=self.params).active()['display_peak'], 300)

    def test_when_keys_are_choices_of_the_same_list(self):
        # the web page redraws a form when a setting others' `when` names changes; it can only do so
        # without rebuilding a slider mid-drag because every such setting is a choice
        for schema in (vpapi.PROFILE_SCHEMA, vpapi.PROCESSOR_SCHEMA):
            by_key = {e['key']: e for e in schema}
            for e in schema:
                for k in e.get('when') or {}:
                    self.assertIn(k, by_key, f"{e['key']}: when {k}")
                    self.assertEqual(by_key[k]['type'], 'choice', f"{e['key']}: when {k}")

    def test_bad_file_falls_back_to_the_previous_good_copy(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.change(lambda d: d['profiles'][0].update(display_peak=300))
        s.change(lambda d: d['profiles'][0].update(display_peak=400))
        with open(self.settings, 'w') as f:
            f.write('{broken')
        s2 = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        self.assertEqual(s2.active()['display_peak'], 300)

    def test_unknown_or_bad_values_are_repaired_on_load(self):
        os.makedirs(os.path.dirname(self.settings))
        with open(self.settings, 'w') as f:
            json.dump({'schema_version': 1, 'processor': {'name': 'Box'},
                       'profiles': [{'id': 'a', 'name': 'A', 'display_peak': 99999, 'curve': 'nope',
                                     'contrast': 0.3}], 'active_profile': 'zzz'}, f)
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        p = s.active()
        self.assertEqual((p['id'], p['display_peak'], p['curve'], p['contrast']), ('a', 200, 'spline', 0.3))

    def test_mode_and_scene_cut_reach_the_engine(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.change(lambda d: d['profiles'][0].update(mode='fixed', fixed_source_peak=4000, scene_cut='off',
                                                   knee='high'))
        e = engine(self.run)
        self.assertEqual((e['fixed_peak'], e['scene_low'], e['scene_high'], e['knee']), ('4000', '0', '0', '0.7'))

    def test_curve_shape_and_dark_boost_reach_the_engine(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        e = engine(self.run)     # the defaults are libplacebo's, and no boost
        self.assertEqual((e['knee_default'], e['knee_min'], e['knee_max'], e['slope_tuning'], e['dark_boost']),
                         ('0.4', '0.1', '0.8', '1.5', '0'))
        s.change(lambda d: d['profiles'][0].update(knee_position=0.3, knee_range='wide', highlight_slope=2.5,
                                                   dark_boost='medium'))
        e = engine(self.run)
        self.assertEqual((e['knee_default'], e['knee_min'], e['knee_max'], e['slope_tuning'], e['dark_boost']),
                         ('0.3', '0.05', '0.9', '2.5', '0.5'))

    def test_picture_and_dynamics_settings_reach_the_engine_and_the_module(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        keys = ('shadow_lift', 'index_luma', 'peak_mix', 'peak_limit', 'la_cut', 'knee_offset', 'linear_knee',
                'slope_offset', 'light_min', 'shadow_depth')
        e = engine(self.run)
        self.assertEqual([e[k] for k in keys], ['0', '0', '1', '0', '1.0', '1.0', '0.3', '0.2', '0.0', '0.0'])
        s.change(lambda d: (d['profiles'][0].update(shadow_lift=0.5, highlight_colour='balanced',
                                                    peak_limit='maxcll', lookahead_cut=0.6, curve='bt2390',
                                                    bt2390_knee=1.4, shadow_depth=70),
                            d['processor'].update(light_mode='on', light_min=35)))
        e = engine(self.run)
        self.assertEqual([e[k] for k in keys], ['0.5', '1', '0.5', '1', '0.6', '1.4', '0.3', '0.2', '0.35', '0.7'])
        self.assertEqual(e['curve'], 'bt2390')
        s.change(lambda d: d['profiles'][0].update(highlight_colour='luminance', curve='mobius'))
        e = engine(self.run)
        self.assertEqual((e['index_luma'], e['peak_mix'], e['curve']), ('1', '0', 'mobius'))

    def test_dolby_vision_curve_reaches_the_engine(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        self.assertEqual(engine(self.run)['dv_curve'], '1', "Dolby's Own by default")
        s.change(lambda d: d['profiles'][0].update(dv_curve='curve'))
        self.assertEqual(engine(self.run)['dv_curve'], '0')
        self.assertEqual(engine(self.run)['dv_top'], '0', "Dolby Vision Highlights: As the Film Says by default")
        s.change(lambda d: d['profiles'][0].update(dv_highlights='picture'))
        self.assertEqual(engine(self.run)['dv_top'], '1')

    def test_hdr10plus_curve_reaches_the_engine(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        self.assertEqual(engine(self.run)['hp_curve'], '2', 'HDR10+ Throughout by default')
        s.change(lambda d: d['profiles'][0].update(hdr10plus_curve='film'))
        self.assertEqual(engine(self.run)['hp_curve'], '1')
        s.change(lambda d: d['profiles'][0].update(hdr10plus_curve='curve'))
        self.assertEqual(engine(self.run)['hp_curve'], '0')

    def test_lldv_target_reaches_the_engine_only_for_an_lldv_input(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.change(lambda d: d['processor'].update(lldv_mode='shared'))
        self.assertEqual(engine(self.run)['lldv_target'], '0', 'HDR10 or SDR in: no ceiling')
        s.follow_lldv(True)
        self.assertEqual(engine(self.run)['lldv_target'], '1037', 'Shared, at 1000')
        s.change(lambda d: d['processor'].update(lldv_shared=500))
        self.assertEqual(engine(self.run)['lldv_target'], '499')
        s.change(lambda d: d['processor'].update(lldv_mode='processor'))
        self.assertEqual(engine(self.run)['lldv_target'], '9434')
        # Static mode: the target is the source peak, whatever Fixed Source Peak says
        s.change(lambda d: d['profiles'][0].update(mode='fixed', fixed_source_peak=4000))
        self.assertEqual(engine(self.run)['fixed_peak'], '9434')
        s.follow_lldv(False)
        e = engine(self.run)
        self.assertEqual((e['lldv_target'], e['fixed_peak']), ('0', '4000'))

    def test_a_profile_saved_before_a_setting_existed_gets_its_default(self):
        os.makedirs(os.path.dirname(self.settings))
        with open(self.settings, 'w') as f:
            json.dump({'schema_version': 1, 'processor': {'name': 'Box'},
                       'profiles': [{'id': 'a', 'name': 'A', 'display_peak': 140}], 'active_profile': 'a'}, f)
        p = vpapi.Store(self.settings, self.run, kernel_params=self.params).active()
        self.assertEqual((p['dark_boost'], p['knee_position'], p['knee_range'], p['highlight_slope']),
                         ('off', 0.4, 'normal', 1.5))

    def test_output_signal_names_dolby_vision_passed_on(self):
        """The transmitter's own report reads SDR, YUV444 while Source Direct
        passes Dolby Vision on: the output is named by what the display is told."""
        files = {'/sys/class/display/mode': '2160p24hz\n',
                 '/sys/class/amhdmitx/amhdmitx0/config':
                     'VIC: 93\nColour depth: 8-bit\nColourspace: YUV444\nEOTF: SDR\nColourimetry: BT.2020\n',
                 '/sys/class/amhdmitx/amhdmitx0/stereo_mode': '0\n'}
        real = vpapi.read_text
        vpapi.read_text = lambda p: files.get(p)
        try:
            out = vpapi.output_signal()
            self.assertEqual((out['signal'], out['colour_format'], out['depth']), ('SDR', 'YUV444', 8))
            files[vpapi.PASSING] = 'dolby_vision\n'
            out = vpapi.output_signal()
            self.assertEqual((out['signal'], out['colour_format'], out['depth'], out['colorimetry']),
                             ('Dolby Vision', 'RGB', 8, 'BT.2020'))
            files[vpapi.PASSING] = 'none\n'
            self.assertEqual(vpapi.output_signal()['signal'], 'SDR')
        finally:
            vpapi.read_text = real

    def test_source_direct_all(self):
        """Source Direct All: nothing forced to SDR, the chip's own curve, no GPU
        scaler, HDR10+ packets sent on, vpin told (and not while bypassed);
        the look-ahead stays."""
        params = os.path.join(self.tmp.name, 'params')
        tm = os.path.join(self.tmp.name, 'tm')
        os.makedirs(params)
        os.makedirs(tm)
        for d, names in ((params, ('force_sdr_out', 'hdr10_tm_sel')), (tm, ('pass_hp', 'gs', 'lookahead'))):
            for n in names:
                with open(os.path.join(d, n), 'w') as f:
                    f.write('9\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=params, tonemap_params=tm)
        rd = lambda d, n: open(os.path.join(d, n)).read().strip()
        self.assertEqual((rd(params, 'force_sdr_out'), rd(params, 'hdr10_tm_sel'), rd(tm, 'pass_hp')), ('1', '2', '0'))
        self.assertEqual(rd(self.run, 'source_direct'), 'none')
        self.assertIsNone(s.source_direct_view({'present': True}))
        s.change(lambda d: d['processor'].update(lookahead_unit='frames', lookahead=8))
        s.change(lambda d: d['profiles'][0].update(source_direct='all', output_mode='sdr709'))
        self.assertEqual((rd(params, 'force_sdr_out'), rd(params, 'hdr10_tm_sel'), rd(tm, 'pass_hp'), rd(tm, 'gs')),
                         ('0', '1', '1', '0'))
        self.assertEqual(rd(tm, 'lookahead'), '8')
        self.assertEqual(rd(self.run, 'source_direct'), 'dv hdr10plus hdr10 lldv')
        self.assertEqual(rd(self.run, 'scaler'), 'hardware')      # the chip's storage: 12 bits kept
        self.assertEqual(vpapi.gamut_of(s.active())[0], 'bt2020')
        # what the picture is sent as
        self.assertEqual(s.source_direct_view({'present': False}), 'none')
        self.assertEqual(s.source_direct_view({'present': True}), 'as_input')
        self.assertEqual(s.source_direct_view({'present': True, 'hdr10plus': True}), 'hdr10plus')
        self.assertEqual(s.source_direct_view({'present': True, 'dolby_vision': True, 'lldv': False}), 'as_input')
        with open(os.path.join(self.run, 'passing'), 'w') as f:
            f.write('dolby_vision\n')
        self.assertEqual(s.source_direct_view({'present': True, 'dolby_vision': True, 'lldv': False}), 'dolby_vision')
        # a Compare: nothing of ours in the path
        s.compare({'seconds': 30})
        self.assertEqual((rd(tm, 'pass_hp'), rd(self.run, 'source_direct')), ('0', 'none'))
        self.assertIsNone(s.source_direct_view({'present': True}))
        s.compare({'seconds': 0})
        self.assertEqual(rd(self.run, 'source_direct'), 'dv hdr10plus hdr10 lldv')

    def test_bypass_sends_everything_on(self):
        """Processing on Bypass: Source Direct All with nothing held, whatever
        the profile and the processor settings say, and those kept."""
        params, tm = os.path.join(self.tmp.name, 'params'), os.path.join(self.tmp.name, 'tm')
        for d, names in ((params, ('force_sdr_out', 'hdr10_tm_sel', 'vp_sdr_map', 'super_scaler')),
                         (tm, ('pass_hp', 'pass_exact', 'gs', 'lookahead', 'aspect_hold'))):
            os.makedirs(d)
            for n in names:
                with open(os.path.join(d, n), 'w') as f:
                    f.write('N\n' if n == 'super_scaler' else '9\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=params, tonemap_params=tm)
        rd = lambda d, n: open(os.path.join(d, n)).read().strip()
        now = lambda: ([rd(params, n) for n in ('force_sdr_out', 'hdr10_tm_sel', 'vp_sdr_map', 'super_scaler')],
                       [rd(tm, n) for n in ('pass_hp', 'pass_exact', 'gs', 'lookahead', 'aspect_hold')],
                       [rd(self.run, n) for n in ('source_direct', 'bypass', 'scaler', 'panel', 'stereo',
                                                  'output_depth', 'output_format')])
        s.change(lambda d: (d['processor'].update(screen_mode='ratio', screen_panel='17:9', stereo='2d',
                                                  super_resolution='on'),
                            d['profiles'][0].update(output_mode='sdr2020_p3', sdr_input='output', output_depth=12,
                                                    output_format='422')))
        on = now()
        self.assertEqual((on[1][1], on[1][2], on[2][1]), ('0', '1', 'off'))
        self.assertNotEqual((on[1][3], on[1][4]), ('0', '0'))
        kept = json.loads(json.dumps(s.data))
        s.change(lambda d: d['processor'].update(processing='bypass'))
        self.assertEqual(now(), (['0', '1', '0', '0'], ['1', '1', '0', '0', '0'],
                                 ['dv hdr10plus hdr10 lldv', 'on', 'hardware', '16:9', 'auto', '0', 'auto']))
        self.assertEqual(vpapi.gamut_of(s.profile())[0], 'bt2020')
        self.assertEqual(s.source_direct_view({'present': True, 'hdr10plus': True}), 'hdr10plus')
        self.assertEqual(s.compare({'seconds': 30})['processing'], 'bypass')
        self.assertEqual(rd(self.run, 'source_direct'), 'dv hdr10plus hdr10 lldv', 'a Compare changes nothing')
        s.compare({'seconds': 0})
        s.change(lambda d: d['processor'].update(processing='on'))
        self.assertEqual(now(), on)
        self.assertEqual(s.data, kept)

    def test_source_direct_by_format(self):
        """One format sent on, the others tone mapped as Video Output Format says."""
        params, tm = os.path.join(self.tmp.name, 'params'), os.path.join(self.tmp.name, 'tm')
        for d, names in ((params, ('force_sdr_out', 'hdr10_tm_sel')), (tm, ('pass_hp', 'gs'))):
            os.makedirs(d)
            for n in names:
                with open(os.path.join(d, n), 'w') as f:
                    f.write('9\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=params, tonemap_params=tm)
        rd = lambda d, n: open(os.path.join(d, n)).read().strip()
        now = lambda: (rd(params, 'force_sdr_out'), rd(params, 'hdr10_tm_sel'), rd(tm, 'pass_hp'))
        base = {'present': True, 'eotf': 'PQ', 'dolby_vision': False, 'lldv': False, 'hdr10plus': False}
        hp = dict(base, hdr10plus=True, hdr10plus_figures='ok')
        bad = dict(hp, hdr10plus_figures='unusable')
        sdr = dict(base, eotf='SDR')
        dv = dict(base, dolby_vision=True)
        def settle(sig):
            for _ in range(vpapi.HDR_KIND_GONE_READINGS):
                s.follow_direct(sig)
            return now(), s.source_direct_view(sig)
        choose = lambda v: s.change(lambda d: d['profiles'][0].update(source_direct=v, output_mode='hdr10'))
        mapped, sent = ('4', '2', '0'), ('0', '1', '1')
        self.assertEqual(s.active()['source_direct'], 'none')
        choose('none')
        self.assertEqual(settle(hp), (mapped, None))

        choose('hdr10plus')
        self.assertEqual(rd(self.run, 'source_direct'), 'hdr10plus')
        self.assertEqual(rd(self.run, 'scaler'), 'gpu')           # the tone mapped formats keep it
        self.assertEqual(settle(hp), (sent, 'hdr10plus'))
        self.assertEqual(rd(tm, 'gs'), '0')
        s.follow_direct(base)                                      # a wrong reading: the display is not switched
        self.assertEqual(now(), sent)
        for sig in (base, bad, sdr, dv):
            self.assertEqual(settle(sig), (mapped, 'processed'), sig)
        s.follow_direct(hp)                                        # HDR10+ at its first reading
        self.assertEqual(now(), sent)

        choose('hdr10')
        self.assertEqual(rd(self.run, 'source_direct'), 'hdr10')
        for sig in (base, bad):                                    # HDR10+ that never adds up is HDR10
            self.assertEqual(settle(sig), (('0', '1', '0'), 'as_input'))
        for sig in (hp, sdr, dv):
            self.assertEqual(settle(sig), (mapped, 'processed'), sig)

        for v, words in (('dv', 'dv'), ('dv_hdr10plus', 'dv hdr10plus')):
            choose(v)
            self.assertEqual(rd(self.run, 'source_direct'), words)
            self.assertEqual(settle(dv), (mapped, 'processed'))    # vpin does not pass it (yet)
            with open(os.path.join(self.run, 'passing'), 'w') as f:
                f.write('dolby_vision\n')
            got, view = settle(dv)                                 # the signal after it stays as set; our curve is out
            self.assertEqual((got[:2], view), (('4', '1'), 'dolby_vision'))
            with open(os.path.join(self.run, 'passing'), 'w') as f:
                f.write('none\n')
            self.assertEqual(settle(base), (mapped, 'processed'))
            self.assertEqual(settle(hp), (sent, 'hdr10plus') if v == 'dv_hdr10plus' else (mapped, 'processed'))

    def test_source_direct_was_an_output_format(self):
        os.makedirs(os.path.dirname(self.settings), exist_ok=True)
        with open(self.settings, 'w') as f:
            json.dump({'schema_version': 1, 'processor': {'name': 'Box'}, 'active_profile': 'a',
                       'profiles': [{'id': 'a', 'name': 'A', 'output_mode': 'source'},
                                    {'id': 'b', 'name': 'B', 'output_mode': 'hdr10'}]}, f)
        a, b = vpapi.Store(self.settings, self.run, kernel_params=self.params).data['profiles']
        self.assertEqual((a['source_direct'], a['output_mode']), ('all', 'sdr2020'))
        self.assertEqual((b['source_direct'], b['output_mode']), ('none', 'hdr10'))

    def test_output_mode_sets_the_kernel_parameter(self):
        params = os.path.join(self.tmp.name, 'params')
        os.makedirs(params)
        path = os.path.join(params, 'force_sdr_out')
        with open(path, 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=params)
        self.assertEqual(s.active()['output_mode'], 'sdr2020')        # the default
        with open(path) as f:
            self.assertEqual(f.read().strip(), '1')
        self.assertEqual((engine(self.run)['gamut'], engine(self.run)['gamut_map']), ('bt2020', 'perceptual'))
        # BT.709: BT.2020 processing labelled BT.709, the 3D table making it BT.709
        s.change(lambda d: d['profiles'][0].update(output_mode='sdr709'))
        with open(path) as f:
            self.assertEqual(f.read().strip(), '3')
        self.assertEqual((engine(self.run)['gamut'], engine(self.run)['gamut_map']), ('bt709', 'perceptual'))
        # ... or the kernel's own matrix, and no table
        s.change(lambda d: d['profiles'][0].update(gamut_mapping='matrix'))
        with open(path) as f:
            self.assertEqual(f.read().strip(), '2')
        self.assertEqual(engine(self.run)['gamut'], 'bt2020')
        # P3 inside the BT.2020 signal (Matrix has no meaning there: Clip)
        s.change(lambda d: d['profiles'][0].update(output_mode='sdr2020_p3'))
        with open(path) as f:
            self.assertEqual(f.read().strip(), '1')
        self.assertEqual((engine(self.run)['gamut'], engine(self.run)['gamut_map']), ('p3', 'clip'))
        s.change(lambda d: d['profiles'][0].update(gamut_mapping='relative'))
        self.assertEqual((engine(self.run)['gamut'], engine(self.run)['gamut_map']), ('p3', 'relative'))
        # HDR10: the same processing labelled HDR10, a PQ output curve, the display as the metadata
        hdr = os.path.join(params, 'vp_hdr10_out')
        with open(hdr, 'w') as f:
            f.write('1000,50,1000,0\n')
        s.change(lambda d: d['profiles'][0].update(output_mode='hdr10', display_peak=600, display_black=0.005,
                                                   display_gamma='2.4'))
        with open(path) as f:
            self.assertEqual(f.read().strip(), '4')
        with open(hdr) as f:
            self.assertEqual(f.read().strip(), '600,50,600,0')
        e = engine(self.run)
        self.assertEqual((e['gamma'], e['gamut']), ('pq', 'bt2020'))
        s.change(lambda d: d['profiles'][0].update(output_mode='sdr2020'))
        self.assertEqual(engine(self.run)['gamma'], '2.4')
        # the colour depth goes to vpin
        self.assertEqual(open(os.path.join(self.run, 'output_depth')).read(), '0\n')
        s.change(lambda d: d['profiles'][0].update(output_depth=12))
        self.assertEqual(open(os.path.join(self.run, 'output_depth')).read(), '12\n')
        # and the colour format
        self.assertEqual(open(os.path.join(self.run, 'output_format')).read(), 'auto\n')
        s.change(lambda d: d['profiles'][0].update(output_format='422'))
        self.assertEqual(open(os.path.join(self.run, 'output_format')).read(), '422\n')
        self.assertRaises(ValueError, vpapi.check_value, vpapi.SCHEMA_BY_KEY['output_format'], '444')
        self.assertRaises(ValueError, vpapi.check_value, vpapi.SCHEMA_BY_KEY['output_mode'], 'hdr')

    def test_display_gamma_reaches_the_engine(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        self.assertEqual(engine(self.run)['gamma'], '2.2', 'the default: the kernel\'s own curve')
        s.change(lambda d: d['profiles'][0].update(display_gamma='bt1886'))
        self.assertEqual(engine(self.run)['gamma'], 'bt1886')
        self.assertRaises(ValueError, vpapi.check_value, vpapi.SCHEMA_BY_KEY['display_gamma'], '2.6')

    def test_measure_sets_the_tonemap_window_mode(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        path = os.path.join(tm, 'window_mode')
        with open(path, 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)
        with open(path) as f:
            self.assertEqual(f.read().strip(), '1', 'the default: the picture without bars')
        s.change(lambda d: d['profiles'][0].update(measure='bars_subs'))
        with open(path) as f:
            self.assertEqual(f.read().strip(), '2')
        s.change(lambda d: d['profiles'][0].update(measure='frame'))
        with open(path) as f:
            self.assertEqual(f.read().strip(), '4', 'the whole frame, the bars still found')

    def test_lookahead_as_a_time_follows_the_frame_rate(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        hold = os.path.join(tm, 'lookahead')
        with open(hold, 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)
        s.change(lambda d: d['processor'].update(lookahead_ms=150))
        held = lambda: (open(hold).read().strip(), engine(self.run)['lookahead'])
        self.assertEqual(held(), ('4', '4'), 'no input seen yet: 24 Hz assumed')
        for rate, frames in ((59.94, '9'), (50, '8'), (30, '5'), (23.976, '4')):
            s.follow_rate(rate)
            self.assertEqual(held(), (frames, frames), rate)
            self.assertLessEqual(abs(int(frames) * 1000 / rate - 150), 17, 'about the same time at every rate')
        s.follow_rate(None)
        self.assertEqual(held(), ('4', '4'), 'no signal: the last rate kept')
        s.change(lambda d: d['processor'].update(lookahead_ms=0))
        self.assertEqual(held(), ('0', '0'))

    def test_audio_delay_follows_the_picture(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        with open(os.path.join(tm, 'lookahead'), 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)

        def audio():
            with open(os.path.join(self.run, 'audio.conf')) as f:
                d = dict(l.strip().split('=', 1) for l in f)
            return int(d['enabled']), int(d['delay_ms'])
        self.assertEqual(audio(), (1, 271), "on by default; no input seen yet: the default 150 ms "
                         "look-ahead (4 frames) and the box's 2.5 frames at 24 Hz")
        s.follow_rate(60)
        self.assertEqual(audio(), (1, 192), '9 frames of look-ahead and 2.5 of the box at 60 Hz')
        s.change(lambda d: d['processor'].update(lookahead_ms=0))
        self.assertEqual((audio(), s.picture_delay_ms(60)), ((1, 20), 4),
                         "nothing held: the picture the clock's 4 ms lead, the sound no less than vpaudio holds it")
        s.change(lambda d: d['processor'].update(lookahead_ms=150))
        self.assertEqual(audio(), (1, 192), '9 frames of look-ahead and 2.5 of the box at 60 Hz')
        self.assertEqual(s.picture_delay_ms(60), 192)
        s.low_latency({'seconds': 60})
        self.assertEqual(audio(), (1, 20), "no look-ahead: the sound is not held for it either (vpaudio's least)")
        s.low_latency({'seconds': 0})
        self.assertEqual(audio(), (1, 192))
        s.change(lambda d: d['processor'].update(audio_offset=20))
        self.assertEqual(audio(), (1, 212))
        s.change(lambda d: d['processor'].update(audio_offset=-200, lookahead_ms=0))
        self.assertEqual(audio(), (1, 20), "never less than vpaudio's least")
        self.assertEqual(s.audio_delay_ms(), vpapi.AUDIO_DELAY_MIN_MS, 'what the status reports is what is held')
        s.change(lambda d: d['processor'].update(audio='off', audio_offset=0))
        self.assertEqual(audio(), (0, 20))
        path = os.path.join(self.run, 'audio.conf')
        ino = os.stat(path).st_ino
        s.change(lambda d: d['processor'].update(osd_timeout=20))
        self.assertEqual(os.stat(path).st_ino, ino, 'not rewritten when nothing in it changed')

    def test_the_displays_own_delay_is_added_when_asked(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        with open(os.path.join(tm, 'lookahead'), 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)

        def held():
            with open(os.path.join(self.run, 'audio.conf')) as f:
                return int(dict(l.strip().split('=', 1) for l in f)['delay_ms'])
        self.assertEqual(held(), 271)
        s.follow_display(80)
        self.assertEqual((held(), s.display_delay_added()), (271, 0), 'off by default: the display says 80 ms, not added')
        s.change(lambda d: d['processor'].update(audio_display_delay='on'))
        self.assertEqual((held(), s.display_delay_added()), (351, 80))
        s.follow_display(0)
        self.assertEqual(held(), 271, 'another display, which says none: at once')
        s.follow_display(80)
        s.change(lambda d: d['processor'].update(audio_offset=-30))
        self.assertEqual(held(), 321, 'with the Audio Offset')

    def test_audio_delay_follows_the_measured_picture(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        with open(os.path.join(tm, 'lookahead'), 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)
        s.change(lambda d: d['processor'].update(lookahead_ms=0))
        s.follow_rate(23.976)

        def audio():
            with open(os.path.join(self.run, 'audio.conf')) as f:
                return int(dict(l.strip().split('=', 1) for l in f)['delay_ms'])
        self.assertEqual((audio(), s.picture_delay_ms()), (20, 4), "not measured yet, nothing held: the clock's 4 ms lead; the sound vpaudio's least")
        s.follow_picture(159412)
        self.assertEqual((audio(), s.picture_delay_ms(), s.picture_delay_ms(23.976)), (159, 159, 159),
                         'the delay measured for the input playing')
        self.assertEqual(s.picture_delay_ms(60), 4, 'another rate: worked out')
        s.follow_picture(160300)
        self.assertEqual(audio(), 159, 'a 1 ms waver is not followed')
        s.follow_picture(138900)
        self.assertEqual(audio(), 139, 'a new start, a new phase')
        s.change(lambda d: d['processor'].update(audio_offset=-20))
        self.assertEqual(audio(), 119, 'the offset on top')
        with open(os.path.join(self.run, 'audio.conf')) as f:
            self.assertIn('offset_ms=-20\n', f.read(), "vpaudio is told the user's part")
        s.follow_picture(None)
        self.assertEqual(audio(), 20, 'no frames going through: worked out again')

    def test_sdr_held_like_hdr_no_lookahead_on_bypass(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        hold = os.path.join(tm, 'lookahead')
        with open(hold, 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)
        s.change(lambda d: d['processor'].update(lookahead_unit='frames', lookahead=24))
        s.follow_rate(24)
        held = lambda: (open(hold).read().strip(), engine(self.run)['lookahead'])

        def audio():
            with open(os.path.join(self.run, 'audio.conf')) as f:
                return int(dict(l.strip().split('=', 1) for l in f)['delay_ms'])
        self.assertEqual((held(), audio()), (('24', '24'), 1104), 'the input not known yet: as set')
        self.assertEqual(s.lookahead_frames(24), 24, 'an SDR picture is held the same: only its tone mapping is skipped')
        s.change(lambda d: d['processor'].update(processing='bypass'))
        self.assertEqual((held(), audio()), (('0', '0'), 20), 'Bypass: nothing held')
        s.change(lambda d: d['processor'].update(processing='on'))
        self.assertEqual(held(), ('24', '24'))
        s.compare({'seconds': 30})
        self.assertEqual(held(), ('24', '24'), 'a Compare keeps the delay')
        self.assertEqual(s.data['processor']['lookahead'], 24, 'the setting is unchanged')

    def test_low_latency_for_sdr(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        hold = os.path.join(tm, 'lookahead')
        for name in ('lookahead', 'aspect_hold', 'gs'):
            with open(os.path.join(tm, name), 'w') as f:
                f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)
        s.follow_rate(60)
        held = lambda: (open(hold).read().strip(), engine(self.run)['lookahead'])
        rd = lambda name: open(os.path.join(tm, name)).read().strip()
        sdr = {'present': True, 'eotf': 'SDR', 'height': 1080, 'three_d': False, 'colorimetry': 'bt709'}
        hdr = dict(sdr, eotf='PQ')

        def see(sig, n=1):
            for _ in range(n):
                s.follow_sdr(sig)
            return held()
        self.assertEqual(s.data['processor']['sdr_low_latency'], 'off', 'off by default')
        self.assertEqual(see(sdr, 5), ('9', '9'), 'off: SDR is held like HDR')
        s.change(lambda d: d['processor'].update(sdr_low_latency='all', screen_mode='ratio'))
        self.assertEqual(held(), ('0', '0'), 'on: at once for the SDR input playing')
        self.assertTrue(s.sdr_low_latency())
        self.assertEqual(s.lookahead_frames(60), 0, 'what the status reports, for the lip sync')
        with open(os.path.join(self.run, 'audio.conf')) as f:
            self.assertIn('delay_ms=20\n', f.read(), 'the sound follows')
        self.assertNotEqual(rd('aspect_hold'), '0', 'the bars are still read, frame by frame')
        self.assertEqual(rd('gs'), '0', 'no frames for the GPU scaler')
        with open(os.path.join(self.run, 'scaler')) as f:
            self.assertEqual(f.read(), 'gpu\n', 'frames stay stored whole: the capture is not started again')
        for sig in (hdr, {'present': True, 'eotf': 'HLG'}, {'present': False}):
            self.assertEqual(see(sig), ('9', '9'), f'{sig}: held at once')
            self.assertEqual(see(sdr, vpapi.SDR_READINGS - 1), ('9', '9'), 'SDR for a moment is not believed')
            self.assertEqual(see(sdr), ('0', '0'))
        # which pictures each choice takes, the input changing between them with no loss of signal
        kinds = {'2d709': sdr, '2d2020': dict(sdr, colorimetry='bt2020'), '3d': dict(sdr, three_d=True),
                 'unknown': dict(sdr, three_d=None, colorimetry=None), 'hdr': hdr,
                 '60': dict(sdr, rate=60.0), '59.94': dict(sdr, rate=59.94), '3d60': dict(sdr, rate=60.0, three_d=True),
                 '24': dict(sdr, rate=24.04), '25': dict(sdr, rate=24.97), '50': dict(sdr, rate=50.0), 'hdr60': dict(hdr, rate=60.0)}
        flat = ('2d709', '60', '59.94', '24', '25', '50')
        for choice, taken in (('off', ()), ('all', flat + ('2d2020', '3d', 'unknown', '3d60')), ('2d', flat + ('2d2020',)),
                              ('2d_bt709', flat), ('60hz', ('60', '59.94', '3d60')),
                              ('above24', ('60', '59.94', '3d60', '50', '25'))):
            s.change(lambda d: d['processor'].update(sdr_low_latency=choice))
            for name, sig in kinds.items():
                self.assertEqual(see(sig, vpapi.SDR_READINGS)[0], '0' if name in taken else '9', (choice, name))
        for colour, height, want in (('none', 1080, True), ('none', 540, True), ('none', 576, False), ('none', 480, False), ('bt601', 480, False),
                                     ('xvycc709', 1080, True), ('oprgb', 1080, False)):
            self.assertEqual('2d_bt709' in vpapi.sdr_kinds(dict(sdr, colorimetry=colour, height=height)), want,
                             (colour, height))
        s.change(lambda d: d['processor'].update(sdr_low_latency='all'))
        see(sdr, vpapi.SDR_READINGS)
        s.follow_rate(24)
        self.assertEqual(held(), ('0', '0'), 'a rate change keeps it')
        s.low_latency({'seconds': 60})
        s.low_latency({'seconds': 0})
        self.assertEqual(held(), ('0', '0'), "a controller's low latency ending leaves it")
        s.change(lambda d: d['processor'].update(sdr_low_latency='off'))
        self.assertEqual(held(), ('4', '4'), 'off: held again')
        self.assertEqual(s.data['processor']['lookahead_ms'], 150, 'the Look-ahead setting is unchanged')

    def test_input_kind(self):
        real = vpapi.read_text
        try:
            for text, height, want in (('2d bt709\n', 1080, (False, 'bt709')), ('3d none\n', 1080, (True, 'none')),
                                       ('2d bt709\n', 2205, (True, 'bt709')), (None, 1080, (None, None)),
                                       ('', 2205, (True, None))):
                vpapi.read_text = lambda p, text=text: text
                k = vpapi.input_kind(height)
                self.assertEqual((k['three_d'], k['colorimetry']), want, (text, height))
        finally:
            vpapi.read_text = real

    def test_low_latency_holds_nothing_for_a_while(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        hold = os.path.join(tm, 'lookahead')
        with open(hold, 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)
        s.change(lambda d: d['processor'].update(lookahead_ms=150))
        s.follow_rate(60)
        held = lambda: (open(hold).read().strip(), engine(self.run)['lookahead'])
        self.assertEqual(held(), ('9', '9'))
        self.assertEqual(s.low_latency({'seconds': 0.3})['low_latency_s'], 0.3)
        self.assertEqual(held(), ('0', '0'), 'no look-ahead while it runs')
        self.assertEqual(s.lookahead_frames(60), 0, 'what the status reports, for the lip sync')
        self.assertEqual(s.data['processor']['lookahead_ms'], 150, 'the setting is unchanged')
        time.sleep(0.6)
        self.assertEqual(held(), ('9', '9'), 'ends by itself')
        s.low_latency({'seconds': 60})
        s.follow_rate(24)
        self.assertEqual(held(), ('0', '0'), 'a rate change keeps it')
        self.assertEqual(s.low_latency({'seconds': 0})['low_latency_s'], 0, '0 ends it at once')
        self.assertEqual(held(), ('4', '4'))
        for bad in ({'seconds': 601}, {'seconds': -1}, {'seconds': 'x'}, {'seconds': True}, {}, None):
            with self.assertRaises(ValueError):
                s.low_latency(bad)

    def test_a_period_renewed_as_its_timer_fires_is_kept(self):
        # the old period's timer has fired and waits for the lock while the renewal holds it
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.low_latency({'seconds': 0.1})
        s.compare({'seconds': 1})
        with s.lock:
            time.sleep(1.3)
            s.low_latency({'seconds': 60})
            s.compare({'seconds': 60})
        time.sleep(0.2)
        self.assertGreater(s.low_latency_left(), 50, 'the renewal, not the old timer, decides')
        self.assertGreater(s.compare_left(), 50)
        self.assertIsNotNone(s.low_latency_timer)
        self.assertIsNotNone(s.compare_timer)
        s.low_latency({'seconds': 0})
        s.compare({'seconds': 0})
        self.assertEqual((s.low_latency_left(), s.compare_left()), (0, 0))

    def old_store(self, **screen):
        """A settings file as a box of before 2026-12-18 left it: today's
        Screen settings gone, the old ones in their place."""
        for path in (self.settings, self.settings + '.prev'):
            if os.path.exists(path):
                os.unlink(path)
        d = vpapi.Store(self.settings, self.run, kernel_params=self.params).data
        for k in ('screen_ratio', 'screen_narrower', 'screen_shift'):
            del d['processor'][k]
        d['processor'].update({'screen_reference': 1.78, 'screen_align': 'bottom', **screen})
        with open(self.settings, 'w') as f:
            json.dump(d, f)
        return d

    def screen_of(self, proc):
        return tuple(proc[k] for k in ('screen_mode', 'screen_ratio', 'screen_narrower', 'screen_shift',
                                       'screen_trim', 'screen_zoom'))

    def test_old_screen_modes_are_read_as_todays_settings(self):
        load = lambda: vpapi.Store(self.settings, self.run, kernel_params=self.params).data['processor']
        for mode in ('stretch', 'panorama'):
            self.old_store(screen_mode=mode, screen_trim=2, screen_zoom=90)
            self.assertEqual(self.screen_of(load()), ('ratio', 1.78, mode, 'off', 0, 100),
                             'Screen Ratio 1.78; the old mode had no Trim or Zoom')
        self.old_store(screen_mode='anamorphic', screen_lens=1.25)
        proc = load()
        self.assertEqual((proc['screen_mode'], proc['screen_lens']), ('anamorphic', 1.25), 'as it was')
        self.old_store(screen_mode='off', screen_reference=2.35)
        self.assertEqual(self.screen_of(load()), ('off', 1.78, 'pillarbox', 'off', 0, 100),
                         'the old settings of a mode not in use change nothing')

    def test_a_stored_image_shift_mode_reads_as_off(self):
        # as decided when Image Shift became a setting: the old mode is not carried over
        self.old_store(screen_mode='shift', screen_reference=2.35, screen_align='top', screen_trim=0.5,
                       screen_zoom=97)
        proc = vpapi.Store(self.settings, self.run, kernel_params=self.params).data['processor']
        self.assertEqual(self.screen_of(proc), ('off', 1.78, 'pillarbox', 'off', 0.5, 97))

    def test_lookahead_no_more_than_the_buffers_carry(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        hold = os.path.join(tm, 'lookahead')
        with open(hold, 'w') as f:
            f.write('0\n')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params, tonemap_params=tm)
        s.change(lambda d: d['processor'].update(lookahead_unit='frames', lookahead=10))
        held = lambda: (open(hold).read().strip(), engine(self.run)['lookahead'])
        self.assertEqual(held(), ('10', '10'), 'the count not known: as set')
        s.follow_buffers('15\n')
        self.assertEqual(held(), ('10', '10'), '15 buffers hold 10 (measured)')
        s.change(lambda d: d['processor'].update(lookahead=12))
        self.assertEqual(held(), ('10', '10'), '15 buffers do not hold 12')
        s.follow_buffers('18\n')
        self.assertEqual(held(), ('12', '12'), '18 buffers do')
        s.change(lambda d: d['processor'].update(lookahead=24))
        self.assertEqual(held(), ('13', '13'), '18 buffers carry 13')
        s.follow_buffers('30\n')
        self.assertEqual(held(), ('24', '24'), '30 buffers (the device tree and kernel since 2026-12-09) carry 24')
        s.change(lambda d: d['processor'].update(lookahead=12))
        s.follow_buffers('18\n')
        s.follow_buffers('12\n')
        self.assertEqual(held(), ('7', '7'), 'a 2160p 12-bit input gets fewer, bigger buffers')
        self.assertEqual(s.lookahead_frames(60), 7, 'what the status reports, for the lip sync')
        for junk in (None, '', 'x', '0\n', '-3'):
            s.follow_buffers(junk)
            self.assertEqual(held(), ('7', '7'), repr(junk))
        s.follow_buffers('4')
        self.assertEqual(held(), ('0', '0'), 'fewer than vdin needs for itself: nothing held')
        s.follow_buffers('16')
        self.assertEqual(held(), ('11', '11'), '12 set: 16 buffers carry 11')
        p = {'lookahead_unit': 'time', 'lookahead_ms': 150}
        self.assertEqual(vpapi.lookahead_frames_of(p, 60, 12), 7)
        self.assertEqual(vpapi.lookahead_frames_of(p, 24, 12), 4, 'a time that fits is kept')
        self.assertEqual(vpapi.lookahead_frames_of(dict(p, lookahead_ms=0), 60, 12), 0)
        longest = dict(p, lookahead_ms=max(vpapi.LOOKAHEAD_MS))
        self.assertEqual(vpapi.lookahead_frames_of(longest, 60, 26), 18, 'the longest time fits a 2160p '
                         '12-bit input at 60 Hz: the same delay at every rate')
        self.assertEqual(vpapi.lookahead_frames_of(longest, 24, 26), 7)

    def test_lookahead_in_frames(self):
        p = {'lookahead_unit': 'frames', 'lookahead': 10, 'lookahead_ms': 50}
        self.assertEqual(vpapi.lookahead_frames_of(p, 60), 10, 'frames, whatever the rate')
        self.assertEqual(vpapi.lookahead_frames_of(p, 24), 10)
        self.assertEqual(vpapi.lookahead_frames_of(dict(p, lookahead_unit='time'), 60), 3, 'the time')
        keys = [e['key'] for e in vpapi.PROCESSOR_SCHEMA]
        self.assertTrue({'lookahead', 'lookahead_unit', 'lookahead_ms'} <= set(keys))

    def test_light_settings_reach_the_engine(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        self.assertEqual(engine(self.run)['light'], '0', 'off by default')
        s.change(lambda d: d['processor'].update(light_mode='on', light_max_area=2, light_strength=1))
        e = engine(self.run)
        self.assertEqual((e['light'], e['light_max_area'], e['light_strength']), ('1', '2', '1'))
        self.assertEqual((e['light_fall'], e['light_hold']), ('0.3', '0.3'), 'Light Speed slow by default')
        self.assertEqual((e['light_delay_ms'], e['light_ramp_ms']), ('150', '400'), 'RS540-tuned defaults')
        self.assertEqual((e['light_wait_s'], e['light_margin']), ('0', '0.05'))
        self.assertEqual(e['light_dark'], '1.0', 'any scene by default')
        s.change(lambda d: d['processor'].update(light_speed='very_slow', light_dark=40))
        self.assertEqual(engine(self.run)['light_dark'], '0.4')
        self.assertEqual(engine(self.run)['light_deep'], '1', 'a fade to black dims it by default')
        s.change(lambda d: d['processor'].update(light_deep='off'))
        self.assertEqual(engine(self.run)['light_deep'], '0')
        self.assertEqual((engine(self.run)['light_cut_gap_s'], engine(self.run)['light_cut_dark_s']), ('5', '8'))
        s.change(lambda d: d['processor'].update(light_speed='fast'))
        self.assertEqual((engine(self.run)['light_cut_gap_s'], engine(self.run)['light_hold']), ('3', '0.2'))
        s.change(lambda d: d['processor'].update(light_delay=200, light_ramp=300))
        self.assertEqual((engine(self.run)['light_delay_ms'], engine(self.run)['light_ramp_ms']), ('200', '300'))

    def test_light_delay_follows_the_frame_rate(self):
        self.assertEqual([vpapi.light_delay_at(-90, 4, r) for r in (60, 59.94, 50, 30, 25, 24, 23.976, None)],
                         [-90, -90, -103, -157, -183, -190, -190, -90])
        self.assertEqual(vpapi.light_delay_at(-90, 0, 24), -90, 'not set: one delay for all')
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.change(lambda d: d['processor'].update(light_mode='on', light_delay=-90, light_delay_frames=4,
                                                 lookahead_unit='frames', lookahead=24))
        s.follow_rate(59.94)
        self.assertEqual((engine(self.run)['light_delay_ms'], engine(self.run)['light_lead_ms']), ('-90', '200'))
        s.follow_rate(23.976)
        self.assertEqual((engine(self.run)['light_delay_ms'], engine(self.run)['light_lead_ms']), ('-190', '200'))
        self.assertEqual(engine(self.run)['light_cut_ahead_ms'], '400')

    def test_a_setting_that_cannot_be_saved_is_used(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.change(lambda d: d['processor'].update(light_mode='on', light_speed='slowest'))
        replace = os.replace

        def gone(a, b):
            if str(b) == self.settings:
                raise OSError(5, 'Input/output error')
            return replace(a, b)
        os.replace = gone
        try:
            s.change(lambda d: d['processor'].update(light_speed='fast'))
        finally:
            os.replace = replace
        self.assertEqual(engine(self.run)['light_cut_dark_s'], '0')
        self.assertIn('Input/output error', s.save_error)
        s.change(lambda d: d['processor'].update(light_speed='medium'))
        self.assertIsNone(s.save_error)
        self.assertEqual((engine(self.run)['light_cut_gap_s'], engine(self.run)['light_cut_dark_s']), ('9', '0'))

    def test_light_of_an_iris_and_of_a_laser(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=self.params)
        s.change(lambda d: d['processor'].update(light_mode='on', light_speed='slowest'))
        e = engine(self.run)
        self.assertEqual((e['light_cuts'], e['light_cut_gap_s'], e['light_cut_dark_s']), ('1', '10', '16'),
                         'not said: as an iris, at scene changes only')
        s.follow_light('iris')
        self.assertEqual(engine(self.run), e)
        s.follow_light('laser')
        e = engine(self.run)
        self.assertEqual((e['light_cuts'], e['light_wait_s'], e['light_big'], e['light_cut_dark_s']), ('0', '8', '0.25', '0'),
                         'a laser as the curve does, within a scene for large changes only')
        self.assertEqual(set(vpapi.LIGHT_SPEED), set(vpapi.LASER_SPEED))
        self.assertEqual(set(vpapi.LIGHT_SPEED), {c[0] for c in vpapi.PROC_BY_KEY['light_speed']['choices']})

    def test_light_device_as_the_controller_says(self):
        os.makedirs(self.run, exist_ok=True)
        lt, said = vpapi.Light(self.run), []
        lt.on_device = said.append
        lt.set_applied({'applied': 1.0})
        self.assertIsNone(lt.view('on')['device'])
        lt.set_applied({'applied': 0.9, 'device': 'iris'})
        lt.set_applied({'applied': 0.8, 'device': 'iris'})
        lt.set_applied({'applied': 0.7})
        self.assertEqual((said, lt.view('on')['device']), (['iris'], 'iris'))
        with self.assertRaises(ValueError):
            lt.set_applied({'applied': 0.5, 'device': 'lamp'})

    def test_light_due_for_a_cut(self):
        os.makedirs(self.run, exist_ok=True)
        lt = vpapi.Light(self.run, clock=lambda: 1000.0)
        lt.delay = lambda: -190
        def wanted(text):
            with open(os.path.join(self.run, 'light_wanted'), 'w') as f:
                f.write(text)
            return lt.view('on')
        v = wanted('0.5 1000.000 0 1000.350\n')
        self.assertEqual((v['due_ms'], v['lead_ms'], v['wanted']), (540, 390, 0.5))
        self.assertIsNone(wanted('0.5 1000.000 0 0.000\n')['due_ms'], 'for no cut')
        self.assertIsNone(wanted('0.5 1000.000 0 999.000\n')['due_ms'], 'past')
        self.assertIsNone(wanted('0.5 1000.000 0\n')['due_ms'])

    def test_light_exchange(self):
        lt = vpapi.Light(self.run)
        self.assertEqual(lt.view('off')['wanted'], None)
        os.makedirs(self.run, exist_ok=True)
        with open(os.path.join(self.run, 'light_wanted'), 'w') as f:
            f.write(f'0.4200 {time.time():.3f}\n')
        lt.set_applied({'applied': 0.45})
        v = lt.view('on')
        self.assertEqual((v['mode'], v['wanted'], v['applied']), ('on', 0.42, 0.45))
        for bad in ({'applied': 0}, {'applied': 1.5}, {'applied': True}, {}, 'x'):
            with self.assertRaises(ValueError):
                lt.set_applied(bad)
        with open(os.path.join(self.run, 'light_applied'), 'w') as f:
            f.write(f'0.5000 {time.time() - 10:.3f}\n')
        self.assertIsNone(lt.view('on')['applied'], 'an old report does not count')
        self.assertIsNone(lt.view('on')['timing'])
        self.assertFalse(lt.view('on')['deep'])
        with open(os.path.join(self.run, 'light_wanted'), 'w') as f:
            f.write(f'0.1429 {time.time():.3f} 1\n')
        self.assertEqual((lt.view('on')['deep'], lt.view('on')['wanted']), (True, 0.1429), 'a black picture')

    def applied_file(self):
        with open(os.path.join(self.run, 'light_applied')) as f:
            return [float(x) for x in f.read().split()]

    def test_light_report_age(self):
        os.makedirs(self.run, exist_ok=True)
        now = [1000.0]
        lt = vpapi.Light(self.run, clock=lambda: now[0])
        lt.set_applied({'applied': 1.0})
        self.assertEqual(self.applied_file(), [1.0, 1000.0, 1000.0], 'no age: taken when reported')
        now[0] = 1001.0
        lt.set_applied({'applied': 0.5, 'age_ms': 60})
        self.assertEqual(self.applied_file(), [0.5, 1001.0, 1000.94], 'taken 60 ms before the report')
        now[0] = 1001.25
        lt.set_applied({'applied': 0.5})
        self.assertEqual(self.applied_file(), [0.5, 1001.25, 1000.94], 'reported again: still taken then')
        # announced 300 ms ahead, then gone out 120 ms later than planned: the real moment counts
        now[0] = 1002.0
        lt.set_applied({'applied': 0.8, 'age_ms': -300, 'planned': True})
        self.assertEqual(self.applied_file()[2], 1002.3, 'announced')
        now[0] = 1002.35
        lt.set_applied({'applied': 0.8, 'age_ms': 50, 'planned': True})
        self.assertEqual(self.applied_file()[2], 1002.3, 'late, not gone out yet: still as announced')
        now[0] = 1002.45
        lt.set_applied({'applied': 0.8, 'age_ms': 30, 'planned': False})
        self.assertEqual(self.applied_file()[2], 1002.42, 'gone out: when it really did')
        now[0] = 1003.0
        lt.set_applied({'applied': 0.8, 'age_ms': 500})
        self.assertEqual(self.applied_file()[2], 1002.42, 'and that stays')
        with self.assertRaises(ValueError):
            lt.set_applied({'applied': 0.8, 'planned': 1})
        lt.set_applied({'applied': 0.7, 'ramp_ms': 750})
        self.assertEqual(self.applied_file()[3], 750, 'the travel time the controller says')
        lt.set_applied({'applied': 0.6, 'ramp_ms': 500, 'path': [0.65, 0.6]})
        self.assertEqual(self.applied_file()[3:], [500, 0.65, 0.6], 'and the steps on the way')
        for bad in ([], [0], 'x', [0.5] * 17):
            with self.assertRaises(ValueError):
                lt.set_applied({'applied': 0.5, 'ramp_ms': 500, 'path': bad})
        for bad in (-1, True, '5', float('nan')):
            for k in ('age_ms', 'ramp_ms'):
                with self.assertRaises(ValueError):
                    lt.set_applied({'applied': 0.5, k: -6000 if bad == -1 else bad})
        lt.set_applied({'applied': 0.9, 'age_ms': -300})
        self.assertAlmostEqual(self.applied_file()[2], now[0] + .3, msg='a command announced before it goes out')
        lt.delay = lambda: -125
        self.assertEqual(lt.view('on')['lead_ms'], 325)

    def test_light_levels(self):
        os.makedirs(self.run, exist_ok=True)
        now = [1000.0]
        lt = vpapi.Light(self.run, clock=lambda: now[0])
        lv, sent, pos = lt.levels, [], [0, -1, -2]

        def sleep(s):                    # the controller, polled as the time goes by
            now[0] += s
            v = lt.view('off')
            if v['hold'] is not None:
                self.assertEqual((v['mode'], v['wanted']), ('off', None))
                if v['hold'] != lv.at:
                    lt.set_applied({'hold': v['hold'], 'positions': pos, 'shares': [1, .9, .8], 'age_ms': 30})
                    sent.append((v['hold'], now[0] - .03))
        lv.sleep = sleep
        lt.pattern.set({'kind': 'light_levels'})
        with unittest.mock.patch.object(vpapi.threading, 'Thread') as th:
            lv.begin(2.2, 145, 100)
        lv.run(*th.call_args.kwargs['args'])
        v = lv.view()
        self.assertEqual((v['state'], v['error'], v['positions'], len(v['marks'])), ('done', None, pos, v['parts']))
        order = [(b, [m[2] for m in v['marks'] if m[4] == b]) for b in dict.fromkeys(m[4] for m in v['marks']) if b]
        self.assertEqual([b for b, _ in order], ['n0', 's0', 'n1', 's1', 'n2'])
        self.assertEqual(order[1][1], [0, 1] * lv.CYCLES + [0], 'back and forth')
        k = len(lv.SYNC_S)
        self.assertEqual([m[0] for m in v['marks'][:k]], [1, 0] * (k // 2), 'the colours at the start')
        self.assertEqual([m[0] for m in v['marks'][-k:]], [1, 0] * (k // 2), 'and at the end')
        for _, _, p, c, b in v['marks']:    # as bright as at full light, but for the nudges
            self.assertTrue(any(abs((c / lv.REF) ** 2.2 * [1, .9, .8][p] - f) < .012 for f in (1, lv.NUDGE)), (p, c, b))
        self.assertEqual((lt.view('off')['hold'], lt.pattern.view()), (None, {'kind': None}), 'the light and the picture given back')
        for bad in ([1, .9], [1, .9, .95], [.9, .8, .7], [1, .5, 0]):
            with self.assertRaises(ValueError):
                lv.set_table({'shares': bad})
        lv.set_table({'shares': [1, .91, .77]})
        t = lt.view('off')['table']
        self.assertEqual((t['positions'], t['shares'], t['taken']), (pos, [1, .91, .77], False))
        lt.set_applied({'table': t['id']})
        self.assertTrue(lt.view('off')['table']['taken'])

    def test_light_levels_without_a_controller(self):
        os.makedirs(self.run, exist_ok=True)
        now = [1000.0]
        lt = vpapi.Light(self.run, clock=lambda: now[0])
        lt.levels.sleep = lambda s: now.__setitem__(0, now[0] + s)
        lt.pattern.set({'kind': 'light_levels'})
        with unittest.mock.patch.object(vpapi.threading, 'Thread'):
            lt.levels.begin()
        lt.levels.run(1)
        self.assertEqual(lt.levels.view()['state'], 'failed')
        self.assertIn('No controller', lt.levels.view()['error'])
        self.assertEqual(lt.pattern.view(), {'kind': None})

    def test_light_delay_in_steps_of_5(self):
        e = vpapi.PROC_BY_KEY['light_delay']
        self.assertEqual(vpapi.check_value(e, 183), 185)
        self.assertEqual([vpapi.check_value(e, n) for n in range(0, 650, 50)], list(range(0, 650, 50)),
                         'every value stored before is still one')
        with self.assertRaises(ValueError):
            vpapi.check_value(e, 1005)

    def test_light_timing(self):
        os.makedirs(self.run, exist_ok=True)
        now = [1000.0]
        lt = vpapi.Light(self.run, clock=lambda: now[0])
        flip = os.path.join(self.run, 'light_flip')

        def flipped():
            with open(flip) as f:
                return f.read().split()
        with open(flip, 'w') as f:
            f.write('1 5.0\n')
        lt.pattern.set({'kind': 'light_timing', 'every_s': 3, 'low': 40})
        self.assertFalse(os.path.exists(flip), 'an earlier test leaves no colour behind')
        v = lt.view('off')
        self.assertEqual((v['mode'], v['wanted'], v['wanted_age_s']), ('on', 1.0, 0), 'asked for with the setting off')
        lt.set_applied({'applied': 1.0}, 150)
        now[0] = 1003.1
        self.assertEqual(lt.view('off')['wanted'], 0.4)
        now[0] = 1003.2
        lt.set_applied({'applied': 0.44, 'age_ms': 50}, 150)
        self.assertEqual(flipped(), ['1', '1003.300'], 'Light Delay after the projector took it')
        self.assertEqual(lt.view('off')['timing']['report_ms'], 50)
        now[0] = 1003.5
        lt.set_applied({'applied': 0.44, 'age_ms': 350}, 700)
        self.assertEqual(flipped(), ['1', '1003.300'], 'the same level again changes nothing')
        lt.set_applied({'applied': 0.4}, 700)
        self.assertEqual(flipped(), ['1', '1003.300'], 'an iris step further: the first one counts')
        now[0] = 1006.1
        self.assertEqual(lt.view('off')['wanted'], 1.0)
        lt.set_applied({'applied': 1.0, 'age_ms': 20}, 700)
        self.assertEqual(flipped(), ['0', '1006.780'], 'the delay as set now')
        self.assertEqual(lt.view('off')['flips'], [[1, 1003.3, 150], [0, 1006.78, 700]], 'kept for a video of the test')
        lt.pattern.clear()
        v = lt.view('off')
        self.assertEqual((v['mode'], v['timing']), ('off', None), 'over: the controller gives the light back')
        lt.set_applied({'applied': 0.4}, 150)
        self.assertEqual(flipped()[0], '0', 'no colour change without the pattern')
        for bad in ({'every_s': 1}, {'low': 95}, {'low': True}):
            with self.assertRaises(ValueError):
                lt.pattern.set(dict(bad, kind='light_timing'))

    def test_kernel_without_the_parameter_is_tolerated(self):
        s = vpapi.Store(self.settings, self.run, kernel_params=os.path.join(self.tmp.name, 'none'))
        s.change(lambda d: d['profiles'][0].update(output_mode='sdr709'))
        self.assertEqual(s.active()['output_mode'], 'sdr709')
        self.assertEqual(engine(self.run)['display_peak'], '200')

    def test_store_id_is_stable_and_old_files_get_one(self):
        s = vpapi.Store(self.settings, self.run)
        sid = s.data['store_id']
        s.change(lambda d: d['profiles'][0].update(display_peak=300))
        self.assertEqual(vpapi.Store(self.settings, self.run).data['store_id'], sid, 'kept across saves and loads')
        with open(self.settings) as f:
            d = json.load(f)
        del d['store_id']
        with open(self.settings, 'w') as f:
            json.dump(d, f)
        s2 = vpapi.Store(self.settings, self.run)
        new = s2.data['store_id']
        self.assertRegex(new, r'^[0-9a-f]{32}$')
        self.assertEqual(vpapi.Store(self.settings, self.run).data['store_id'], new, 'an old file gets one, saved')

    def test_a_new_store_gets_a_new_id(self):
        a = vpapi.Store(self.settings, self.run).data['store_id']
        os.remove(self.settings)
        b = vpapi.Store(self.settings, self.run).data['store_id']
        self.assertNotEqual(a, b)

    def test_check_value(self):
        n = vpapi.SCHEMA_BY_KEY['brightness']
        self.assertEqual(vpapi.check_value(n, 0.3), 0.25)
        self.assertRaises(ValueError, vpapi.check_value, n, 3)
        self.assertRaises(ValueError, vpapi.check_value, n, True)
        c = vpapi.SCHEMA_BY_KEY['peak_percentile']
        self.assertEqual(vpapi.check_value(c, 100), 100.0)
        self.assertRaises(ValueError, vpapi.check_value, c, 98)


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run = os.path.join(self.tmp.name, 'run')
        web = os.path.join(self.tmp.name, 'web')
        os.makedirs(web)
        with open(os.path.join(web, 'index.html'), 'w') as f:
            f.write('<html>vp</html>')
        self.srv = vpapi.Server(('127.0.0.1', 0), vpapi.Handler)
        self.srv.store = vpapi.Store(os.path.join(self.tmp.name, 'settings.json'), self.run,
                                     kernel_params=os.path.join(self.tmp.name, 'params'))
        self.srv.live = vpapi.Live(self.run, 'test')
        self.srv.light = vpapi.Light(self.run)
        self.srv.web_dir = web
        self.srv.version = 'test'
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def call(self, method, path, body=None):
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                raw = r.read()
                return r.status, json.loads(raw) if raw.startswith(b'{') else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_schema_and_settings(self):
        code, s = self.call('GET', '/api/schema')
        self.assertEqual(code, 200)
        self.assertIn('display_peak', [e['key'] for e in s['profile']])
        self.assertEqual(s['groups'], ['DISPLAY', 'OUTPUT', 'PICTURE', 'CURVE SHAPE', 'DYNAMICS', 'MEASUREMENT'])
        self.assertTrue(all(e['group'] in s['groups'] for e in s['profile']))
        self.assertEqual(s['processor_groups'], ['PROCESSING', 'AUDIO', 'INPUT', 'SCREEN', 'SCALING', '3D', 'LIGHT'])
        for e in s['processor']:
            self.assertIn(e['group'], s['processor_groups'], f"{e['key']}: a client drawing the groups shows it")
        code, st = self.call('GET', '/api/settings')
        self.assertEqual(code, 200)
        self.assertEqual(st['active_profile'], st['profiles'][0]['id'])
        self.assertFalse(st['can_undo'])

    def test_the_source_names_itself_in_its_spd_infoframe(self):
        pkt = bytes.fromhex('8301199342726f6164636f6d566964656f636f72650000000000000009000000')
        self.assertEqual(vpapi.parse_spd(pkt), {'vendor': 'Broadcom', 'product': 'Videocore', 'type': 9})
        own = bytes([0x83, 1, 25, 0]) + b'Symphony' + b'CE 0123456789abc' + bytes([1, 0, 0, 0])
        self.assertEqual(vpapi.parse_spd(own), {'vendor': 'Symphony', 'product': 'CE 0123456789abc', 'type': 1})
        self.assertIsNone(vpapi.parse_spd(bytes(32)), 'none received')
        self.assertIsNone(vpapi.parse_spd(bytes([0x83, 1, 25, 0]) + bytes(28)), 'an empty one')
        self.assertIsNone(vpapi.parse_spd(bytes([0x82]) + bytes(31)), 'another infoframe')
        self.assertIsNone(vpapi.input_source(os.path.join(self.tmp.name, 'no-such-device')))

    def test_the_source_name_rides_over_an_empty_reading(self):
        now, said = [0.0], [None]
        n = vpapi.SourceName(read=lambda: said[0], clock=lambda: now[0])
        self.assertIsNone(n(), 'none yet')
        said[0] = {'vendor': 'Symphony', 'product': 'CE-1', 'type': 1}
        self.assertEqual(n()['product'], 'CE-1')
        said[0], now[0] = None, 2.9
        self.assertEqual(n()['product'], 'CE-1', 'the gap in the receiver\'s copy')
        said[0], now[0] = {'vendor': 'Broadcom', 'product': 'Videocore', 'type': 9}, 3.0
        self.assertEqual(n()['product'], 'Videocore', 'another source: at once')
        said[0], now[0] = None, 6.1
        self.assertIsNone(n(), 'a source that names itself no more')

    def test_a_film_after_the_menus_starts_the_ratio_search_again(self):
        live = vpapi.Live(self.run, 'v')
        live.followers = vpapi.Followers()

        class Rec:
            def __init__(self):
                self.menus, self.again_n = False, 0

            def follow_source(self, playing):
                was, self.menus = self.menus, playing is False
                return was != self.menus

            def again(self):
                self.again_n += 1
        screen = live.aspect = Rec()
        sig = {'source': {'product': 'CE-1'}}
        for playing, menus, n in ((False, True, 0), (False, True, 0), (True, False, 1), (True, False, 1), (False, True, 1)):
            live.followers.follow({'product': 'CE-1', 'playing': playing})
            live.follow_player(screen, sig)
            self.assertEqual((screen.menus, screen.again_n), (menus, n))
        live.follow_player(screen, {'source': {'product': 'Videocore'}})
        self.assertEqual((screen.menus, screen.again_n), (False, 2), 'the input at another source')

    def test_a_player_that_follows_the_box_and_is_at_its_input_is_paired(self):
        now = [100.0]
        f = vpapi.Followers(clock=lambda: now[0])
        self.assertEqual(f.name_of('CE-0123456789ab'), (False, None))
        self.assertEqual(f.follow({'product': 'CE-0123456789ab', 'name': 'Symphony CoreELEC'}), {'lease_s': 20.0})
        self.assertEqual(f.name_of('CE-0123456789ab'), (True, 'Symphony CoreELEC'))
        self.assertEqual(f.name_of('CE-ffffffffffff'), (False, None), 'another player')
        now[0] += 21
        self.assertEqual(f.name_of('CE-0123456789ab'), (False, None), 'it stopped saying so')
        for bad in (None, {}, {'product': ''}, {'product': 'x' * 17}, {'product': 5}, {'product': 'a', 'name': 'n' * 41}):
            with self.assertRaises(ValueError):
                f.follow(bad)
        f.follow({'product': 'CE-0123456789ab', 'playing': True})
        self.assertIs(f.playing_of('CE-0123456789ab'), True)
        self.assertIsNone(f.playing_of('CE-ffffffffffff'), 'another player')
        f.follow({'product': 'CE-0123456789ab', 'playing': False})
        self.assertIs(f.playing_of('CE-0123456789ab'), False)
        now[0] += 21
        self.assertIsNone(f.playing_of('CE-0123456789ab'), 'it stopped saying so')
        f.follow({'product': 'CE-0123456789ab'})
        self.assertIsNone(f.playing_of('CE-0123456789ab'), 'a player that does not say')
        with self.assertRaises(ValueError):
            f.follow({'product': 'CE-0123456789ab', 'playing': 'no'})
        self.srv.live.followers = vpapi.Followers()
        self.assertEqual(self.call('POST', '/api/source/follow', {'product': 'CE-0123456789ab'})[0], 200)
        self.assertEqual(self.call('POST', '/api/source/follow', {'name': 'x'})[0], 400)

        code, h = self.call('GET', '/api/source_hints')
        self.assertEqual(code, 200)
        self.assertEqual(h, {'version': 1, 'scaling': 'none', 'conversion': 'none', 'picture_shift': 'none',
                             'dolby_vision': 'standard', 'dolby_vision_direct': True, 'dolby_vision_film': True,
                             'stereo': 'frame_packing', 'processing': 'on'})
        self.call('PATCH', '/api/processor', {'edid_dv': 'lldv'})
        h = self.call('GET', '/api/source_hints')[1]
        self.assertEqual((h['dolby_vision'], h['dolby_vision_direct'], h['dolby_vision_film']), ('lldv', False, False))
        self.call('PATCH', '/api/processor', {'edid_dv': 'standard_only'})
        h = self.call('GET', '/api/source_hints')[1]
        self.assertEqual((h['dolby_vision'], h['dolby_vision_direct'], h['dolby_vision_film']), ('standard', True, True))
        # an EDID the box adds nothing to: it cannot say which Dolby Vision is offered
        self.call('PATCH', '/api/processor', {'edid_dv': 'standard', 'edid_mode': 'follow_strict'})
        h = self.call('GET', '/api/source_hints')[1]
        self.assertEqual((h['dolby_vision'], h['dolby_vision_direct']), (None, False))
        # bypassed: the picture goes on as it arrives, so the metadata must be the usual kind;
        # which Dolby Vision is the display's own EDID's to say
        self.call('PATCH', '/api/processor', {'edid_mode': 'follow', 'processing': 'bypass', 'stereo': '2d'})
        h = self.call('GET', '/api/source_hints')[1]
        self.assertEqual((h['dolby_vision'], h['dolby_vision_direct'], h['dolby_vision_film'], h['processing'], h['stereo']),
                         (None, False, False, 'bypass', 'frame_packing'))
        # ... but a display that takes standard Dolby Vision itself is sent standard,
        # so a player that sent it before Bypass came on does not change what it sends
        self.srv.edid = type('Edid', (), {'hotplug': lambda self: None, 'display_takes_standard_dv': lambda self: True})()
        h = self.call('GET', '/api/source_hints')[1]
        self.assertEqual((h['dolby_vision'], h['dolby_vision_direct'], h['dolby_vision_film'], h['processing']),
                         ('standard', False, False, 'bypass'))

    def test_patch_undo_and_errors(self):
        pid = self.call('GET', '/api/settings')[1]['profiles'][0]['id']
        code, st = self.call('PATCH', f'/api/profiles/{pid}', {'display_peak': 120, 'curve': 'bt2390'})
        self.assertEqual(code, 200)
        self.assertEqual(engine(self.run)['display_peak'], '120')
        self.assertTrue(st['can_undo'])
        self.assertEqual(self.call('PATCH', f'/api/profiles/{pid}', {'display_peak': 5})[0], 400)
        self.assertEqual(self.call('PATCH', f'/api/profiles/{pid}', {'bogus': 1})[0], 400)
        self.assertEqual(self.call('PATCH', '/api/profiles/nope', {'display_peak': 120})[0], 404)
        self.assertEqual(engine(self.run)['display_peak'], '120')      # failed changes change nothing
        self.call('POST', '/api/undo', {})
        self.assertEqual(engine(self.run)['display_peak'], '200')
        self.assertEqual(self.call('POST', '/api/undo', {})[0], 400)
        self.assertEqual(self.call('PATCH', '/api/processor', {'lookahead_unit': 'frames', 'lookahead': 24})[0], 200)
        self.assertEqual(self.call('PATCH', '/api/processor', {'lookahead': 26})[0], 400)
        self.assertEqual(self.call('PUT', '/api/light', {'applied': 0.5})[1]['applied'], 0.5)
        self.assertEqual(self.call('PUT', '/api/light', {'applied': 2})[0], 400)
        self.assertEqual(self.call('GET', '/api/light')[1]['mode'], 'off')
        self.assertEqual(self.call('PATCH', '/api/processor', {'lookahead_ms': 100})[0], 200)
        self.assertEqual(self.call('PATCH', '/api/processor', {'lookahead_ms': 120})[0], 400)

    def test_profiles_lifecycle(self):
        first = self.call('GET', '/api/settings')[1]['profiles'][0]['id']
        self.call('PATCH', f'/api/profiles/{first}', {'display_peak': 300})
        code, st = self.call('POST', '/api/profiles', {'copy_from': first, 'name': 'Night'})
        self.assertEqual(code, 201)
        new = st['created']
        self.assertEqual([p['display_peak'] for p in st['profiles'] if p['id'] == new], [300])
        self.call('POST', '/api/active', {'id': new})
        self.call('PATCH', f'/api/profiles/{new}', {'display_peak': 150})
        self.assertEqual(engine(self.run)['display_peak'], '150')
        self.call('POST', '/api/profiles/order', {'ids': [new, first]})
        code, st = self.call('DELETE', f'/api/profiles/{new}')
        self.assertEqual(code, 200)
        self.assertEqual(st['active_profile'], first)                  # deleting the active one
        self.assertEqual(engine(self.run)['display_peak'], '300')
        self.assertEqual(self.call('DELETE', f'/api/profiles/{first}')[0], 400)   # never the last

    def test_aspect(self):
        tm = os.path.join(self.tmp.name, 'tonemap')
        os.makedirs(tm)
        self.srv.aspect = self.srv.live.aspect = vpapi.Aspect(tonemap_params=tm)
        code, a = self.call('GET', '/api/aspect')
        self.assertEqual((code, a['state'], a['ratio']), (200, 'unavailable', None))
        self.assertEqual(self.call('GET', '/api/status')[1]['aspect']['state'], 'unavailable')

    def test_clock_of(self):
        c = vpapi.clock_of('locked phase 31507 want 31281 period 41708 trim 4520 ppb frac 0xe17c base 0xe10e '
                           'steps 1 last 100025 us gap 116693 us held 1')
        self.assertEqual(c, {'state': 'locked', 'trim_ppm': 4.5, 'phase_ms': 31.5, 'held_ms': 31.3, 'steps': 1})
        self.assertEqual(vpapi.clock_of('idle phase 0 want 0 period 0 trim 0 ppb frac 0x0 base 0x0 steps 0 '
                                        'last 0 us gap 0 us held 0')['state'], 'idle')
        self.assertEqual(vpapi.clock_of('limit phase 1 want 2 period 3 trim -100000 ppb steps 4')['trim_ppm'], -100.0)
        for text in (None, '', 'idle', 'locked phase x want 1 trim 2 steps 3', 'something else'):
            self.assertIsNone(vpapi.clock_of(text), text)

    def test_status_without_engine(self):
        self.srv.live.store = self.srv.store       # as main() joins them
        code, s = self.call('GET', '/api/status')
        self.assertEqual(code, 200)
        self.assertFalse(s['engine_running'])
        self.assertEqual(s['audio']['setting'], 'on')
        self.assertEqual(s['audio']['state'], 'not_running', 'no audio.json: vpaudio is not there')
        self.assertEqual(s['audio']['delay_ms'], s['audio']['picture_ms'])
        with open(os.path.join(self.run, 'audio.json'), 'w') as f:
            json.dump({'state': 'running', 'rate': 48000, 'channels': 2, 'hbr': False, 'kind': 'ac3',
                       'output': 'spdif', 'delay_ms': 125, 'measured_ms': 125.2, 'trim_ppm': 3.0, 'restarts': 0}, f)
        a = self.call('GET', '/api/status')[1]['audio']
        self.assertEqual((a['state'], a['kind'], a['rate']), ('running', 'ac3', 48000))
        self.assertEqual(self.call('PATCH', '/api/processor', {'audio_offset': 40})[0], 200)
        a = self.call('GET', '/api/status')[1]['audio']
        self.assertEqual(a['delay_ms'], a['picture_ms'] + 40)
        self.assertEqual(self.call('PATCH', '/api/processor', {'audio_offset': -200, 'lookahead_ms': 50})[0], 200)
        a = self.call('GET', '/api/status')[1]['audio']
        self.assertEqual((a['picture_ms'], a['delay_ms']), (146, 20), "vpaudio's least, not less")
        self.assertEqual(self.call('PATCH', '/api/processor', {'audio_offset': 900})[0], 400)

    def test_export_import_round_trip(self):
        pid = self.call('GET', '/api/settings')[1]['profiles'][0]['id']
        self.call('PATCH', f'/api/profiles/{pid}', {'brightness': 0.5})
        code, raw = self.call('GET', '/api/export')
        data = json.loads(raw) if isinstance(raw, bytes) else raw
        self.call('PATCH', f'/api/profiles/{pid}', {'brightness': -1})
        code, st = self.call('POST', '/api/import', data)
        self.assertEqual(code, 200)
        self.assertEqual(st['profiles'][0]['brightness'], 0.5)

    def test_import_of_an_export_with_an_old_screen_mode(self):
        code, raw = self.call('GET', '/api/export')
        data = json.loads(raw) if isinstance(raw, bytes) else raw
        for k in ('screen_ratio', 'screen_narrower', 'screen_shift'):
            del data['processor'][k]
        data['processor'].update(screen_mode='panorama', screen_reference=2.39, screen_align='bottom')
        code, st = self.call('POST', '/api/import', data)
        proc = st['processor']
        self.assertEqual((code, proc['screen_mode'], proc['screen_ratio'], proc['screen_narrower'],
                          proc['screen_shift']), (200, 'ratio', 1.78, 'panorama', 'off'))
        data['processor'].update(screen_mode='shift')
        proc = self.call('POST', '/api/import', data)[1]['processor']
        self.assertEqual(proc['screen_mode'], 'off', 'the old Image Shift mode reads as Off')

    def test_import_keeps_the_store_id(self):
        sid = self.call('GET', '/api/settings')[1]['store_id']
        code, raw = self.call('GET', '/api/export')
        data = json.loads(raw) if isinstance(raw, bytes) else raw
        data['store_id'] = 'f' * 32
        code, st = self.call('POST', '/api/import', data)
        self.assertEqual((code, st['store_id']), (200, sid))

    def test_an_extension_has_its_own_main_page(self):
        f = self.srv.home_port_file = os.path.join(self.tmp.name, 'home_port')

        def root(path='/', host='box.local'):
            c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            c.request('GET', path, headers={'Host': host})
            resp = c.getresponse()
            resp.read()
            c.close()
            return resp.status, resp.getheader('Location')
        self.assertEqual(root(), (200, None), 'no extension')
        with socket.create_server(('127.0.0.1', 0)) as page:
            port = page.getsockname()[1]
            with open(f, 'w') as h:
                h.write(f'{port}\n')
            self.assertEqual(root(), (302, f'http://box.local:{port}/'))
            self.assertEqual(root(host='box.local:80'), (302, f'http://box.local:{port}/'))
            self.assertEqual(root(host='[fe80::1]:80'), (302, f'http://[fe80::1]:{port}/'))
            self.assertEqual(root(host='a/b'), (200, None))
            self.assertEqual(root('/index.html'), (200, None), 'this UI keeps an address')
            self.assertEqual(root('/api/info'), (200, None))
        self.assertEqual(root(), (200, None), 'the page is down: this UI')
        with open(f, 'w') as h:
            h.write('nonsense')
        self.assertEqual(root(), (200, None))

    def test_static_files_and_traversal(self):
        code, body = self.call('GET', '/')
        self.assertEqual((code, body), (200, b'<html>vp</html>'))
        self.assertEqual(self.call('GET', '/../vpapi.py')[0], 404)



class RobustnessTest(ApiTest):
    """Requests of the wrong shape answer 400 with a reason; a handler that
    fails answers 500; the store survives a settings file of the wrong shape."""

    def raw(self, method, path, data):
        req = urllib.request.Request(f'http://127.0.0.1:{self.port}{path}', method=method, data=data,
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read() or b'{}')
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_bodies_that_are_not_objects(self):
        pid = self.call('GET', '/api/settings')[1]['profiles'][0]['id']
        for method, path in (('PATCH', f'/api/profiles/{pid}'), ('PATCH', '/api/processor'),
                             ('POST', '/api/profiles'), ('PUT', '/api/light'), ('POST', '/api/import')):
            for body in (b'[1, 2]', b'"text"', b'3', b'null'):
                code, d = self.raw(method, path, body)
                self.assertEqual(code, 400, f'{method} {path} {body}')
                self.assertIn('error', d)

    def test_a_handler_that_fails_answers_500(self):
        def boom(*a, **k):
            raise RuntimeError('broken on purpose')
        orig = vpapi.Handler.settings_view
        vpapi.Handler.settings_view = boom
        try:
            code, d = self.call('GET', '/api/settings')
        finally:
            vpapi.Handler.settings_view = orig
        self.assertEqual(code, 500)
        self.assertIn('broken on purpose', d['error'])
        self.assertEqual(self.call('GET', '/api/schema')[0], 200, 'the server still answers')

    def test_a_body_not_read_does_not_break_the_next_request(self):
        # a client that sends {} to an endpoint taking no body, on a connection it keeps
        self.srv.edid = type('Edid', (), {'hotplug': lambda self: None})()
        pid = self.call('GET', '/api/settings')[1]['profiles'][0]['id']
        for method, path, want in (('POST', '/api/hotplug', 200), ('PUT', '/api/nothing', 404),
                                   ('DELETE', f'/api/profiles/{pid}', 400), ('GET', '/api/schema', 200),
                                   ('PATCH', '/api/nothing', 404)):
            c = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
            c.request(method, path, body=b'{"a": 1}', headers={'Content-Type': 'application/json'})
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, want, f'{method} {path}')
            c.request('GET', '/api/settings')
            r = c.getresponse()
            self.assertEqual((r.status, json.loads(r.read())['active_profile']), (200, pid),
                             f'the request after {method} {path}, on the same connection')
            c.close()

    def test_a_long_body_not_read_ends_the_connection(self):
        # more than is worth reading to drop it: answered, then the connection closed
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as sk:
            sk.sendall(b'PUT /api/nothing HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n'
                       % (vpapi.DRAIN_MAX + 1))
            got = b''
            while True:
                b = sk.recv(4096)
                if not b:
                    break
                got += b
        self.assertTrue(got.startswith(b'HTTP/1.1 404'), got[:40])

    def test_import_of_the_wrong_shape(self):
        code, d = self.call('POST', '/api/import', {'schema_version': vpapi.SCHEMA_VERSION, 'profiles': [1]})
        self.assertEqual(code, 400)

    def test_profile_ids_are_unique_and_addressable(self):
        code, exp = self.call('GET', '/api/export')
        prof = exp['profiles'][0]
        exp['profiles'] = [dict(prof, id='a', name='A'), dict(prof, id='a', name='A2'), dict(prof, id='b/c', name=' C ')]
        exp['active_profile'] = 'a'
        self.assertEqual(self.call('POST', '/api/import', exp)[0], 200)
        st = self.call('GET', '/api/settings')[1]
        ids = [p['id'] for p in st['profiles']]
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(ids[0], 'a')
        self.assertEqual(st['active_profile'], 'a')
        self.assertEqual(st['profiles'][2]['name'], 'C')
        for pid in ids:
            self.assertEqual(self.call('PATCH', f'/api/profiles/{pid}', {'display_peak': 150})[0], 200, pid)
        self.assertEqual(self.call('POST', '/api/profiles', {'copy_from': 'nope'})[0], 404)
        self.assertEqual(self.call('POST', '/api/profiles', {'name': '   '})[0], 400)


class RemoteScanTest(unittest.TestCase):
    """POST /api/remote/scan answers as GET /api/remote does, a search running or not."""

    def setUp(self):
        self.saved = remote.devices, remote.info, remote.btctl
        remote.devices = lambda which='': []
        remote.info = lambda mac: {'mac': mac, 'hid': False, 'amazon': False}
        remote.btctl = lambda *a, **k: ''

    def tearDown(self):
        remote.devices, remote.info, remote.btctl = self.saved

    def test_a_second_scan_answers_the_whole_view(self):
        r = remote.Remotes()
        r.scan_until = time.monotonic() + 60       # a search is running
        r.message = 'searching'
        before = r.scan_id
        v = r.scan()
        self.assertEqual(set(v), set(r.view()), 'the fields the web page draws (paired, found) are there')
        self.assertEqual((v['paired'], v['found'], v['scanning_s'], v['message']), ([], [], 60, 'searching'))
        self.assertEqual(r.scan_id, before, 'no second search started')
        r.scan_until, r.pairing = 0.0, 'AA:BB:CC:DD:EE:FF'
        v = r.scan()
        self.assertEqual((v['pairing'], v['scanning_s'], r.scan_id), (True, 1, before), 'nor while a remote is paired')


class AtomicWriteTest(unittest.TestCase):
    def test_writers_at_once_do_not_collide(self):
        with tempfile.TemporaryDirectory() as d:
            light = vpapi.Light(d)
            errors = []

            def run():
                for _ in range(200):
                    try:
                        light.set_applied({'applied': 0.5})
                    except Exception as e:
                        errors.append(e)
            ts = [threading.Thread(target=run) for _ in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual([f for f in os.listdir(os.path.dirname(light.applied_path)) if f.endswith('.tmp')], [])


class MaintenanceTest(unittest.TestCase):
    def test_factory_reset(self):
        with tempfile.TemporaryDirectory() as d:
            st = vpapi.Store(os.path.join(d, 'settings.json'), os.path.join(d, 'run'),
                             kernel_params=os.path.join(d, 'params'))
            old = st.data['store_id']
            st.change(lambda x: x['profiles'][0].update(display_peak=900))
            st.factory_reset()
            self.assertEqual(st.active()['display_peak'], vpapi.profile_defaults()['display_peak'])
            self.assertNotEqual(st.data['store_id'], old, 'a new store')
            self.assertEqual(st.undo, [])

    def test_support_bundle_has_the_restarts(self):
        import io as _io, tarfile as _tar
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, 'settings.json')
            with open(sp, 'w') as f:
                f.write('{}')
            crash = os.path.join(d, 'crash')
            os.makedirs(os.path.join(crash, '0001-kernel_panic'))
            with open(os.path.join(crash, '0001-kernel_panic', 'dmesg-ramoops-0'), 'w') as f:
                f.write('Kernel panic - not syncing\n')
            with open(os.path.join(crash, 'boots.log'), 'w') as f:
                f.write('abc kernel_panic\n')
            data = vpapi.support_bundle(vpapi.Live(d, 'test'), sp, d, vpapi.Restarts(crash))
            t = _tar.open(fileobj=_io.BytesIO(data))
            names = t.getnames()
            for n in ('journal_previous_boot.txt', 'boots.txt', 'crash/0001-kernel_panic/dmesg-ramoops-0'):
                self.assertIn('symphonyvp-support/' + n, names)
            self.assertIn(b'abc kernel_panic', t.extractfile('symphonyvp-support/boots.txt').read())

    def test_support_bundle(self):
        import io as _io, tarfile as _tar
        with tempfile.TemporaryDirectory() as d:
            sp = os.path.join(d, 'settings.json')
            with open(sp, 'w') as f:
                f.write('{}')
            live = vpapi.Live(d, 'test')
            data = vpapi.support_bundle(live, sp, d)
            names = _tar.open(fileobj=_io.BytesIO(data)).getnames()
            for n in ('status.json', 'logs.txt', 'versions.txt', 'settings.json'):
                self.assertIn('symphonyvp-support/' + n, names)


class RestartsTest(unittest.TestCase):
    """The box restarting by itself: vplogs' records, shown until dismissed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r = vpapi.Restarts(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def save(self, rid, crashed_at='1765682502', panic=False):
        d = os.path.join(self.tmp.name, rid)
        os.makedirs(d)
        with open(os.path.join(d, 'README'), 'w') as f:
            f.write(f'reason: {rid.split("-", 1)[1]}\ncrashed at: {crashed_at}\n'
                    f'found by boot: {"b" * 32}\nprevious boot: {"a" * 32}\n')
        if panic:
            with open(os.path.join(d, 'dmesg-ramoops-0'), 'w') as f:
                f.write('panic\n')

    def test_none_saved(self):
        self.assertEqual(vpapi.Restarts(os.path.join(self.tmp.name, 'missing')).view(),
                         {'restart': None, 'saved': 0, 'email': vpapi.SUPPORT_EMAIL})

    def test_newest_shown_until_dismissed(self):
        self.save('0001-kernel_panic', panic=True)
        self.save('0002-watchdog_reboot')
        c = self.r.current()
        self.assertEqual((c['id'], c['reason'], c['time'], c['panic_log']),
                         ('0002-watchdog_reboot', 'watchdog_reboot', 1765682502, False))
        self.assertEqual(c['message'], 'The box restarted itself: it stopped responding, and the watchdog restarted it.')
        self.assertIsNone(self.r.dismiss('0002-watchdog_reboot')['restart'])
        self.assertIsNone(vpapi.Restarts(self.tmp.name).current(), 'dismissed stays dismissed')
        self.save('0003-kernel_panic', crashed_at='', panic=True)
        c = self.r.current()
        self.assertEqual((c['id'], c['time'], c['panic_log']), ('0003-kernel_panic', None, True), 'a new one shows')
        self.assertEqual(c['why'], 'its system stopped with an error (a kernel panic)')

    def test_other_reason_and_bad_ids(self):
        self.save('0001-unknown')
        self.assertEqual(self.r.current()['why'], 'it restarted unexpectedly (unknown)')
        os.makedirs(os.path.join(self.tmp.name, 'stray'))
        self.assertEqual([x['id'] for x in self.r.records()], ['0001-unknown'])
        for bad in (None, '../x', '1-a', 5):
            with self.assertRaises(ValueError):
                self.r.dismiss(bad)

    def test_api(self):
        import socket
        import subprocess
        self.save('0001-watchdog_reboot')
        with socket.socket() as sk:
            sk.bind(('127.0.0.1', 0))
            port = sk.getsockname()[1]
        proc = subprocess.Popen(
            [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'src', 'vpapi', 'vpapi.py'),
             '--port', str(port), '--settings', os.path.join(self.tmp.name, 'st', 'settings.json'),
             '--run-dir', os.path.join(self.tmp.name, 'run'), '--no-edid', '--crash-dir', self.tmp.name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        base = f'http://127.0.0.1:{port}'

        def call(method, path, body=None):
            req = urllib.request.Request(base + path, method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.load(r)
        try:
            v = None
            for _ in range(50):
                try:
                    v = call('GET', '/api/restart')
                    break
                except OSError:
                    time.sleep(0.1)
            self.assertEqual(v['restart']['id'], '0001-watchdog_reboot')
            self.assertEqual(call('GET', '/api/status')['restart']['reason'], 'watchdog_reboot')
            with self.assertRaises(urllib.error.HTTPError) as e:
                call('POST', '/api/restart/dismiss', {'id': '../etc'})
            self.assertEqual(e.exception.code, 400)
            self.assertIsNone(call('POST', '/api/restart/dismiss', {'id': '0001-watchdog_reboot'})['restart'])
            self.assertIsNone(call('GET', '/api/status')['restart'])
        finally:
            proc.terminate()
            proc.wait()


if __name__ == '__main__':
    unittest.main(verbosity=1)


def test_input_depth_of_422_is_the_links_12_bits(monkeypatch):
    """The receiver reports its deep colour mode (8 for 4:2:2, which HDMI
    carries at 12 bits a component): the status gives 12, and the receiver's
    figure for the other formats."""
    import vpapi
    info = ('Color Space: %s\nHactive: 3840\nVactive: 2160\nColor Depth: %s\n'
            'Frame Rate: 2397\nHDR EOTF: SDR\nDolby Vision: 1\n')
    files = {}
    monkeypatch.setattr(vpapi, 'read_text', lambda path: files.get(path))
    monkeypatch.setattr(vpapi, 'hdr_metadata', lambda: {})
    files['/sys/class/hdmirx/hdmirx0/info'] = info % ('1-YUV422', '8')
    assert vpapi.input_signal()['depth'] == 12
    files['/sys/class/hdmirx/hdmirx0/info'] = info % ('2-YUV444', '10')
    assert vpapi.input_signal()['depth'] == 10
    files['/sys/class/hdmirx/hdmirx0/info'] = info % ('0-RGB', '8')
    assert vpapi.input_signal()['depth'] == 8
    # the receiver still names the last picture after its signal has gone: vpin's word decides
    files['/run/symphonyvp/input_present'] = '0\n'
    assert vpapi.input_signal() == {'present': False}
    files['/run/symphonyvp/input_present'] = '1\n'
    assert vpapi.input_signal()['present'] is True


def test_an_sdr_input_has_no_hdr_metadata(monkeypatch):
    """tonemap.ko keeps the last HDR film's MaxCLL and mastering figures after
    the input goes SDR (seen 2026-12-13: an SDR menu after an HDR10 film read 1000 nits):
    an SDR input reports none, a PQ or HLG input what tonemap.ko has."""
    info = ('Color Space: 2-YUV444\nHactive: 3840\nVactive: 2160\nColor Depth: 10\n'
            'Frame Rate: 2397\nHDR EOTF: %s\nDolby Vision: 0\n')
    files = {}
    monkeypatch.setattr(vpapi, 'LLDV_REREAD_S', 0)
    monkeypatch.setattr(vpapi, 'read_text', lambda path: files.get(path))
    monkeypatch.setattr(vpapi, 'hdr_metadata', lambda: {'max_cll': 439, 'max_fall': 106, 'mastering_peak': 1000})
    files['/sys/class/hdmirx/hdmirx0/info'] = info % 'SDR'
    sig = vpapi.input_signal()
    assert sig['eotf'] == 'SDR' and 'max_cll' not in sig and 'mastering_peak' not in sig
    for eotf, kind in (('HDR10-GAMMA_ST2084', 'PQ'), ('HDR10-GAMMA_HLG', 'HLG')):
        files['/sys/class/hdmirx/hdmirx0/info'] = info % eotf
        sig = vpapi.input_signal()
        assert sig['eotf'] == kind and sig['mastering_peak'] == 1000 and sig['max_cll'] == 439


def test_dolby_vision_picture_in_the_status(monkeypatch):
    """vpin's word on a standard Dolby Vision input's picture reaches the status
    as it is; anything else in the file, or no file, adds nothing."""
    info = 'Hactive: 3840\nVactive: 2160\nFrame Rate: 2397\nColor Space: 2-YUV444\nColor Depth: 8\nDolby Vision: 1\n'
    monkeypatch.setattr(vpapi, 'LLDV_REREAD_S', 0)
    for text, want in (('ok\n', 'ok'), ('damaged\n', 'damaged'), ('', None), (None, None), ('checking', None)):
        monkeypatch.setattr(vpapi, 'read_text', lambda path, text=text: text if path == vpapi.DV_PICTURE else
                            'DolbyVision-Std' if path == vpapi.RX_HDR_STATUS else
                            info if path.endswith('hdmirx0/info') else None)
        sig = vpapi.input_signal()
        assert sig.get('dolby_vision_picture') == want, text
        assert sig['dolby_vision'] and not sig['lldv']
        assert sig['eotf'] == 'PQ', 'standard Dolby Vision is PQ, whatever the receiver reads without an HDR infoframe'


def test_input_lldv_survives_the_receivers_flag_gap(monkeypatch):
    """The receiver's status reads SDR for a moment about every ten frames of
    an LLDV input: one such reading must not make the input non-LLDV."""
    info = 'Hactive: 3840\nVactive: 2160\nFrame Rate: 2397\nColor Space: 3-YUV422\nColor Depth: 8\nDolby Vision: 0\n'
    reads = []
    def fake(path, seq):
        if path == vpapi.RX_HDR_STATUS:
            reads.append(1)
            return seq[min(len(reads), len(seq)) - 1]
        return info if path.endswith('hdmirx0/info') else None
    monkeypatch.setattr(vpapi, 'LLDV_REREAD_S', 0)
    for seq, want, n in ((['DolbyVision-Lowlatency'], True, 1), (['SDR', 'DolbyVision-Lowlatency'], True, 2),
                         (['SDR', 'SDR', 'DolbyVision-Lowlatency'], True, 3), (['SDR'], False, 3), (['HDR10'], False, 3)):
        reads.clear()
        monkeypatch.setattr(vpapi, 'read_text', lambda path, seq=seq: fake(path, seq))
        sig = vpapi.input_signal()
        assert (sig['lldv'], sig['dolby_vision'], len(reads)) == (want, want, n), seq
        assert sig['eotf'] == ('PQ' if want else 'SDR')


def test_hdr10plus_figures_from_tonemaps_counts(monkeypatch):
    """hdr10plus_figures follows tonemap.ko's counts: 'ok' while frames with
    figures are counted, 'unusable' while only frames without are (a Dune Real
    Vision 4K's packets, which never add up), nothing until the counts move."""
    state = {'t': 'ok 10 none 5 sig 0x1: 00'}
    monkeypatch.setattr(vpapi, 'read_text', lambda path: state['t'] if path == vpapi.HP_STATE else None)
    monkeypatch.setattr(vpapi, '_hp_seen', {'ok': None, 'none': None, 't_ok': 0.0, 't_none': 0.0})
    assert vpapi.hdr10plus_figures(now=1000.0) == {}, 'one reading says nothing'
    state['t'] = 'ok 34 none 5 sig 0x1: 00'
    assert vpapi.hdr10plus_figures(now=1001.0) == {'hdr10plus_figures': 'ok'}
    state['t'] = 'ok 34 none 29 sig 0x1: 00'
    assert vpapi.hdr10plus_figures(now=1003.0) == {'hdr10plus_figures': 'ok'}, 'figures within the last 5 s'
    state['t'] = 'ok 34 none 53 sig 0x1: 00'
    assert vpapi.hdr10plus_figures(now=1007.0) == {'hdr10plus_figures': 'unusable'}
    assert vpapi.hdr10plus_figures(now=1020.0) == {}, 'neither count moving: not known'
    state['t'] = None
    assert vpapi.hdr10plus_figures(now=1021.0) == {}


def test_input_eotf_survives_the_receivers_flag_gap(monkeypatch):
    """The receiver's HDR EOTF reads SDR for a moment about every ten frames of
    an HDR10 input: one such reading must not make the input SDR."""
    info = 'Hactive: 3840\nVactive: 2160\nFrame Rate: 2397\nColor Space: 2-YUV444\nColor Depth: 10\nDolby Vision: 0\nHDR EOTF: %s\n'
    reads = []
    def fake(path, seq):
        if path.endswith('hdmirx0/info'):
            reads.append(1)
            return info % seq[min(len(reads), len(seq)) - 1]
        return None
    monkeypatch.setattr(vpapi, 'LLDV_REREAD_S', 0)
    monkeypatch.setattr(vpapi, 'hdr_metadata', lambda: {})
    for seq, want, n in ((['SMPTE_ST_2048'], 'PQ', 1), (['SDR', 'SMPTE_ST_2048'], 'PQ', 2),
                         (['SDR', 'SDR', 'HLG'], 'HLG', 3), (['SDR'], 'SDR', 3)):
        reads.clear()
        monkeypatch.setattr(vpapi, 'read_text', lambda path, seq=seq: fake(path, seq))
        assert (vpapi.input_signal()['eotf'], len(reads)) == (want, n), seq


def test_standard_dolby_vision_survives_the_receivers_flag_gap(monkeypatch):
    """The receiver's Dolby Vision flag reads 0 for a moment about every ten
    frames, and a standard Dolby Vision input has no HDR infoframe: one such
    reading must not make the input SDR."""
    info = ('Hactive: 3840\nVactive: 2160\nFrame Rate: 2397\nColor Space: 0-RGB\nColor Depth: 8\n'
            'HDR EOTF: SDR\nDolby Vision: %s\n')
    reads = []
    def fake(path, seq):
        if path.endswith('hdmirx0/info'):
            reads.append(1)
            return info % seq[min(len(reads), len(seq)) - 1]
        return 'DolbyVision-Std' if path == vpapi.RX_HDR_STATUS else None
    monkeypatch.setattr(vpapi, 'LLDV_REREAD_S', 0)
    monkeypatch.setattr(vpapi, 'hdr_metadata', lambda: {})
    for seq, want, n in ((['1'], True, 1), (['0', '1'], True, 2), (['0', '0', '2'], True, 3), (['0'], False, 3)):
        reads.clear()
        monkeypatch.setattr(vpapi, 'read_text', lambda path, seq=seq: fake(path, seq))
        sig = vpapi.input_signal()
        assert (sig['dolby_vision'], sig['eotf'], len(reads)) == (want, 'PQ' if want else 'SDR', n), seq
        assert not sig['lldv'] and sig['depth'] == 8 and sig['colour_format'] == 'RGB'
