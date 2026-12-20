#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vplogs' numbering of the saved restarts (src/wdt/vplogs --next), run under
every shell the host has of sh, dash, bash and busybox sh (the box's is
busybox ash). The rest of vplogs moves the journal and reads the crash store,
and is checked on the box.

  python3 tests/test_vplogs.py
"""
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
VPLOGS = os.path.join(HERE, '..', 'src', 'wdt', 'vplogs')


def shells():
    out = [[s] for s in ('sh', 'dash', 'bash') if shutil.which(s)]
    if shutil.which('busybox'):
        out.append(['busybox', 'sh'])
    return out


class VplogsNumberingTest(unittest.TestCase):
    def next(self, shell, d, reason='kernel_panic'):
        r = subprocess.run(shell + [VPLOGS, '--next', d, reason], capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stderr), (0, ''))
        return os.path.basename(r.stdout.strip())

    def test_one_above_the_highest(self):
        """0008 and 0009 are not octal numbers: the ninth record and the tenth."""
        for shell in shells():
            for have in (0, 7, 8, 9, 99):
                with self.subTest(shell=shell, have=have), tempfile.TemporaryDirectory() as d:
                    for i in range(1, have + 1):
                        os.mkdir(os.path.join(d, '%04d-watchdog_reboot' % i))
                    open(os.path.join(d, 'boots.log'), 'w').close()
                    open(os.path.join(d, 'dismissed'), 'w').close()
                    self.assertEqual(self.next(shell, d), '%04d-kernel_panic' % (have + 1))

    def test_every_record_in_turn(self):
        """Thirty restarts one after the other: thirty records, numbered 1 to 30."""
        for shell in shells():
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as d:
                for i in range(1, 31):
                    name = self.next(shell, d)
                    self.assertEqual(name, '%04d-kernel_panic' % i)
                    os.mkdir(os.path.join(d, name))

    def test_unnumbered_records_get_numbers(self):
        """What the octal numbering left as "-<reason>" after the eighth record."""
        for shell in shells():
            with self.subTest(shell=shell), tempfile.TemporaryDirectory() as d:
                for i in range(1, 9):
                    os.mkdir(os.path.join(d, '%04d-kernel_panic' % i))
                for reason in ('kernel_panic', 'watchdog_reboot'):
                    os.mkdir(os.path.join(d, '-' + reason))
                    with open(os.path.join(d, '-' + reason, 'README'), 'w') as f:
                        f.write(reason)
                self.assertEqual(self.next(shell, d, 'watchdog_reboot'), '0011-watchdog_reboot')
                names = sorted(n for n in os.listdir(d))
                self.assertEqual(names[8:], ['0009-kernel_panic', '0010-watchdog_reboot'])
                for n in names[8:]:
                    with open(os.path.join(d, n, 'README')) as f:
                        self.assertEqual(f.read(), n.split('-', 1)[1])


if __name__ == '__main__':
    unittest.main(verbosity=1)
