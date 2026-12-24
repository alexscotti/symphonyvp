#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""asprec.py <outbase>: record tonemap.ko's aspect readings and switches until killed.
<outbase>.reads: "<seq> <t> <b> <l> <r>" / "<seq> black", every reading once
<outbase>.events: wall time + aspect_next / aspect_now / in_state whenever they change
<outbase>.marks: "<wall> <last seq>" every poll (seq -> time)"""
import sys, time
P = '/sys/module/tonemap/parameters/'
def rd(n):
    try:
        return open(P + n).read().strip()
    except OSError:
        return ''
base = sys.argv[1]
reads = open(base + '.reads', 'a'); events = open(base + '.events', 'a'); marks = open(base + '.marks', 'a')
last_seq, last_key, n = None, None, 0
while True:
    lines = rd('aspect_reads').splitlines()
    new = []
    for ln in lines:
        try:
            s = int(ln.split()[0])
        except (ValueError, IndexError):
            continue
        if last_seq is None or 0 < ((s - last_seq) & 0xffffffff) < 0x80000000 or s + 100000 < last_seq:
            new.append(ln); last_seq = s
    if new:
        reads.write('\n'.join(new) + '\n'); reads.flush()
    nx, st, hold = rd('aspect_next').split(), rd('in_state'), rd('aspect_hold')
    key = (tuple(nx[:3]), st, hold)
    now = time.time()
    if key != last_key:
        last_key = key
        events.write('%.1f %s next=%s now=%s in_state=%s hold=%s in_bars=%s\n' % (
            now, time.strftime('%H:%M:%S'), ' '.join(nx), rd('aspect_now'), st, hold, rd('in_bars')))
        events.flush()
    n += 1
    if n % 5 == 0:
        marks.write('%.1f %s %d\n' % (now, last_seq, len(new))); marks.flush()
    time.sleep(1.0)
