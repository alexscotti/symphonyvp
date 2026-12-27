#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for tvpower.py: what is read from cec-client's log, and /api/tv.

  python3 tests/test_tvpower.py
"""
import json
import os
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..', 'src', 'vpapi'))
import tvpower  # noqa: E402
import vpapi  # noqa: E402

# cec-client 8.1.7 on the Cube with nothing at the TV's address
NO_TV = '''using osd name SymphonyVP
opening a connection to the CEC adapter...
NOTICE:  [               0]\tconnection opened
DEBUG:   [             316]\t<< Playback 1 (4) -> TV (0): POLL
TRAFFIC: [             316]\t<< 40
WARNING: [             356]\tWrite: write failed
TRAFFIC: [             356]\t<< 40
power status: unknown
WARNING: [             395]\tWrite: write failed
DEBUG:   [             395]\t>> POLL not sent
'''


def log(*wire, answer=''):
    """A log with these frames; a trailing ! is a try that failed."""
    out = ['NOTICE:  [   0]\tconnection opened']
    for f in wire:
        out.append('TRAFFIC: [  10]\t<< ' + f.rstrip('!'))
        if f.endswith('!'):
            out.append('WARNING: [  20]\tWrite: write failed')
    return '\n'.join(out + ([answer] if answer else [])) + '\n'


class LogTest(unittest.TestCase):
    def test_acknowledged(self):
        on, standby = tvpower.IMAGE_VIEW_ON, tvpower.STANDBY
        for text, op, want in (
                (log('40', '40:04'), on, True),
                (log('40', '40:36'), standby, True),
                (log('40:04!', '40:04'), on, True),            # the retry was taken
                (log('40:04!', '40:04!'), on, False),
                (log('40:04', '4f:82:11:00!'), on, True),      # another frame's failure
                (log('40', '40:36'), on, False),
                (log('45:04'), on, False),                     # not to the TV
                (log('40!', '40!'), on, False),                # dropped: the TV did not answer
                (NO_TV, on, False)):
            self.assertEqual(tvpower.acknowledged(text, op), want, text)

    def test_power_status(self):
        self.assertIsNone(tvpower.power_status(NO_TV))
        self.assertIsNone(tvpower.power_status(''))
        self.assertEqual(tvpower.power_status(log(answer='power status: standby')), 'standby')
        self.assertEqual(tvpower.power_status(log(answer='power status: in transition from standby to on')),
                         'in transition from standby to on')

    def test_cec_client_failures(self):
        for effect, words in ((FileNotFoundError('cec-client'), 'could not be run'),
                              (subprocess.TimeoutExpired('cec-client', 15), 'did not finish')):
            with mock.patch('subprocess.run', side_effect=effect):
                with self.assertRaisesRegex(tvpower.CecError, words):
                    tvpower.cec_client('pow 0')
        with mock.patch('subprocess.run', return_value=mock.Mock(stdout='unable to open the device')):
            with self.assertRaisesRegex(tvpower.CecError, 'could not be opened'):
                tvpower.cec_client('pow 0')


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.sent, self.log = [], log('40:04', '40:36', answer='power status: on')

        def client(command):
            self.sent.append(command)
            if isinstance(self.log, Exception):
                raise self.log
            return self.log
        self.srv = vpapi.Server(('127.0.0.1', 0), vpapi.Handler)
        self.srv.tv = tvpower.TvPower(client)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def call(self, method, body=None):
        req = urllib.request.Request(f'http://127.0.0.1:{self.srv.server_address[1]}/api/tv', method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_commands(self):
        self.assertEqual(self.call('GET'), (200, {'power': 'on'}))
        self.assertEqual(self.call('POST', {'power': 'on'}), (200, {'power': 'on', 'acknowledged': True}))
        self.assertEqual(self.call('POST', {'power': 'on', 'active_source': False})[0], 200)
        self.assertEqual(self.call('POST', {'power': 'standby'}), (200, {'power': 'standby', 'acknowledged': True}))
        self.assertEqual(self.sent, ['pow 0', 'on 0', 'as', 'on 0', 'standby 0'])

    def test_no_tv(self):
        self.log = NO_TV
        self.assertEqual(self.call('GET'), (200, {'power': None}))
        self.assertEqual(self.call('POST', {'power': 'on'}), (200, {'power': 'on', 'acknowledged': False}))
        self.assertEqual(self.sent, ['pow 0', 'on 0'], 'no active source for a TV that is not there')

    def test_errors(self):
        for body in ({}, {'power': 'off'}, {'power': 'on', 'active_source': 1}, [1]):
            self.assertEqual(self.call('POST', body)[0], 400, body)
        self.assertEqual(self.sent, [])
        self.log = tvpower.CecError('no adapter')
        self.assertEqual(self.call('GET'), (500, {'error': 'no adapter'}))
        self.assertEqual(self.call('POST', {'power': 'standby'}), (500, {'error': 'no adapter'}))


if __name__ == '__main__':
    unittest.main()
