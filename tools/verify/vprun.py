#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vprun - one check from end to end, on the capture PC: have a Kodi player
play a clip into the box, record what goes in and what comes out, measure.

  vprun.py --clip-json cuts.json --kodi http://player:8080 --kodi-file smb://nas/vp/cuts.mkv
           --box http://symphonyvp.local --ref 0 --out 1 --dir /tmp/run1
           [--frames N] [--checks frames,latency,patches] [--expect-frames F]
           [--settle SECONDS] [--vpcap PATH] [--kodi-user U --kodi-password P]

--kodi-file is the clip as the player reaches it; --clip-json is the .json
vppattern wrote beside the clip. With no --kodi the clip is taken to be
playing already (any source). The box's status before the recording goes into
the verdict, so a result says what the box was set to. The verdict is JSON on
standard output; the exit code is 0 when every check passed.
"""
import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vpcapture  # noqa: E402
import vpcheck    # noqa: E402

STATUS_KEYS = ('version', 'processing', 'lookahead', 'input', 'output', 'geometry', 'source_direct')


def http_json(url, body=None, user=None, password=None, timeout=10):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={'Content-Type': 'application/json'})
    if user is not None:
        req.add_header('Authorization', 'Basic ' + base64.b64encode(f'{user}:{password or ""}'.encode()).decode())
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b'null')


class Kodi:
    def __init__(self, url, user=None, password=None):
        self.url, self.user, self.password = url.rstrip('/') + '/jsonrpc', user, password

    def call(self, method, **params):
        r = http_json(self.url, {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}, self.user, self.password)
        if 'error' in r:
            raise RuntimeError(f'Kodi {method}: {r["error"]}')
        return r.get('result')

    def play(self, path, wait=30):
        """Start the file, repeating; return once its time is moving."""
        self.call('Player.Open', item={'file': path}, options={'repeat': 'one'})
        end = time.time() + wait
        while time.time() < end:
            for p in self.call('Player.GetActivePlayers') or []:
                if p.get('type') == 'video':
                    t = self.call('Player.GetProperties', playerid=p['playerid'], properties=['time', 'speed'])
                    if t['speed'] == 1 and any(t['time'].values()):
                        return p['playerid']
            time.sleep(0.5)
        raise RuntimeError('the player did not start the clip')

    def stop(self):
        for p in self.call('Player.GetActivePlayers') or []:
            self.call('Player.Stop', playerid=p['playerid'])


def run(a):
    with open(a.clip_json) as f:
        clip = json.load(f)
    verdict = {'clip': clip['clip'], 'clip_size': [clip['width'], clip['height']], 'clip_rate': clip['rate'], 'checks': {}}
    kodi = Kodi(a.kodi, a.kodi_user, a.kodi_password) if a.kodi else None
    try:
        if kodi:
            if not a.kodi_file:
                raise RuntimeError('--kodi needs --kodi-file')
            kodi.play(a.kodi_file)
        time.sleep(a.settle)
        if a.box:
            st = http_json(a.box.rstrip('/') + '/api/status')
            verdict['box'] = {k: st.get(k) for k in STATUS_KEYS}
        frames = a.frames or clip['frames']
        inputs = sorted({a.ref, a.out} - {None})
        os.makedirs(a.dir, exist_ok=True)
        cmd = [a.vpcap, 'capture', '-d', ','.join(map(str, inputs)), '-o', a.dir, '-n', str(frames)]
        r = subprocess.run(cmd, capture_output=True, text=True)
        verdict['vpcap'] = {'result': r.returncode, 'said': (r.stderr or '').strip()[-500:]}
        if r.returncode:
            verdict['pass'] = False
            return verdict
    finally:
        if kodi and not a.keep_playing:
            try:
                kodi.stop()
            except Exception as e:                       # the recording is made; say so and go on
                verdict['kodi_stop'] = str(e)
    out = vpcapture.Capture(a.dir, a.out)
    ref = vpcapture.Capture(a.dir, a.ref) if a.ref is not None else None
    seg = out.segments[0] if out.segments else {}
    verdict['out_format'] = {k: seg.get(k) for k in ('width', 'height', 'pixel_format', 'mode')}
    verdict['out_hdr'] = out.hdr(0) if len(out) else None
    for name in a.checks.split(','):
        if name == 'frames':
            rep = vpcheck.check_frames(out, a.out_rect)
            if ref is not None:
                verdict['checks']['frames_ref'] = vpcheck.check_frames(ref)
        elif name == 'latency':
            rep = vpcheck.check_latency(ref, out, None, a.out_rect, a.expect_frames)
        elif name == 'same':
            rep = vpcheck.check_same(ref, out, a.tolerance, None, a.out_rect)
        elif name == 'patches':
            rep = vpcheck.check_patches(out, clip, a.out_rect)
            rep.pop('levels')
        else:
            raise SystemExit(f'no check named {name}')
        verdict['checks'][name] = rep
    # a fault on the way in is the source's, not the box's: it fails the run, under its own name
    verdict['pass'] = all(c['pass'] for c in verdict['checks'].values())
    return verdict


def main(argv=None):
    ap = argparse.ArgumentParser(description='One check from end to end on the capture PC.')
    ap.add_argument('--clip-json', required=True)
    ap.add_argument('--kodi')
    ap.add_argument('--kodi-file')
    ap.add_argument('--kodi-user')
    ap.add_argument('--kodi-password')
    ap.add_argument('--keep-playing', action='store_true')
    ap.add_argument('--box')
    ap.add_argument('--ref', type=int)
    ap.add_argument('--out', type=int, required=True)
    ap.add_argument('--out-rect', type=vpcheck.parse_rect)
    ap.add_argument('--dir', required=True)
    ap.add_argument('--frames', type=int)
    ap.add_argument('--checks', default='frames,latency')
    ap.add_argument('--expect-frames', type=float)
    ap.add_argument('--tolerance', type=int, default=1)
    ap.add_argument('--settle', type=float, default=3, help='seconds between the clip starting and the recording')
    ap.add_argument('--vpcap', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'build', 'vpcap'))
    a = ap.parse_args(argv)
    if a.ref is None and any(c in a.checks.split(',') for c in ('latency', 'same')):
        ap.error('latency and same need --ref')
    try:
        verdict = run(a)
    except (RuntimeError, OSError) as e:
        verdict = {'pass': False, 'error': str(e)}
    print(json.dumps(verdict))
    return 0 if verdict['pass'] else 1


if __name__ == '__main__':
    sys.exit(main())
