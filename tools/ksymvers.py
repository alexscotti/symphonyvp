#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""ksymvers.py - print a running kernel's exports as a Module.symvers.

Runs ON the box, as root. Reads /proc/kallsyms for the export tables'
addresses and /proc/kcore for their contents: each __ksymtab entry (PREL32:
value, name, namespace offsets) and its modversions checksum at the same
index in __kcrctab. Used by tools/ksymvers.
"""
import struct

syms = {}
for line in open('/proc/kallsyms'):
    a, _, n = line.split()[:3]
    syms[n] = int(a, 16)

f = open('/proc/kcore', 'rb')
h = f.read(64)
phoff, = struct.unpack_from('<Q', h, 32)
phentsize, phnum = struct.unpack_from('<HH', h, 54)
f.seek(phoff)
ph = [struct.unpack('<IIQQQQQQ', f.read(phentsize)[:56]) for _ in range(phnum)]


def rd(addr, n):
    for p in ph:
        if p[0] == 1 and p[3] <= addr < p[3] + p[6]:
            f.seek(p[2] + addr - p[3])
            return f.read(n)
    raise SystemExit('ksymvers: address 0x%x not in /proc/kcore' % addr)


out = []
for start, stop, crcs, kind in (('__start___ksymtab', '__stop___ksymtab', '__start___kcrctab', 'EXPORT_SYMBOL'),
                                ('__start___ksymtab_gpl', '__stop___ksymtab_gpl', '__start___kcrctab_gpl', 'EXPORT_SYMBOL_GPL')):
    s, e, c = syms[start], syms[stop], syms[crcs]
    n = (e - s) // 12
    tab, ct = rd(s, e - s), rd(c, 4 * n)
    for i in range(n):
        _, no, ns = struct.unpack_from('<iii', tab, 12 * i)
        a = s + 12 * i
        name = rd(a + 4 + no, 128).split(b'\0')[0].decode()
        nsn = rd(a + 8 + ns, 64).split(b'\0')[0].decode() if ns else ''
        crc, = struct.unpack_from('<I', ct, 4 * i)
        out.append('0x%08x\t%s\tvmlinux\t%s\t%s' % (crc, name, kind, nsn))
print('\n'.join(sorted(out, key=lambda l: l.split('\t')[1])))
