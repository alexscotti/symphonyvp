# SPDX-License-Identifier: GPL-2.0-or-later
"""The TV's power over HDMI-CEC, from the box's own output.

The box is a source of its own to everything after it, and presents a
physical address of its own, so a controller that turned the TV on through a
player's or a computer's CEC asks the box instead (GET / POST /api/tv). (The
Cube's input has CEC too, on the one pin its controller uses, so the two
ports are taken to be one wire: avrdelay.py. Not tested with a TV.)

Uses libCEC's cec-client on the SoC's CEC (its AOCEC adapter). cec-client
exits 0 whatever happened, and drops a command without a word when the TV
does not acknowledge its address, so whether the TV took it is read from the
log of what went over the wire.
"""
import contextlib
import re
import subprocess
import threading

ADAPTER = 'AOCEC'
TIMEOUT_S = 15
IMAGE_VIEW_ON, STANDBY = 0x04, 0x36     # CEC opcodes
LOG_LEVEL = '31'                        # errors, warnings, notices, traffic, debug


class CecError(Exception):
    """CEC could not be used at all (no adapter, no cec-client, stuck)."""


def cec_client(command):
    """One cec-client command; its log. A playback device: the kind of source
    that may wake a TV and become the active source."""
    try:
        r = subprocess.run(['cec-client', '-s', '-d', LOG_LEVEL, '-t', 'p', '-o', 'SymphonyVP', ADAPTER],
                           input=command + '\n', stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, errors='replace', timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise CecError(f'cec-client did not finish in {TIMEOUT_S} s')
    except OSError as e:
        raise CecError(f'cec-client could not be run: {e}')
    if 'connection opened' not in r.stdout:
        raise CecError('the CEC adapter could not be opened')
    return r.stdout


def acknowledged(log, opcode):
    """Whether the TV (address 0) acknowledged a message with this opcode:
    it was put on the wire, and its last try did not fail."""
    sent = False
    current = False             # the frame last put on the wire is ours
    for line in log.splitlines():
        m = re.search(r'TRAFFIC:.*<<\s*([0-9a-f]{2}(?::[0-9a-f]{2})*)\s*$', line, re.I)
        if m:
            f = [int(b, 16) for b in m.group(1).split(':')]
            current = len(f) > 1 and f[0] & 0x0F == 0 and f[1] == opcode
            sent = sent or current
        elif current and 'write failed' in line:
            sent = current = False
    return sent


def power_status(log):
    """'on', 'standby', 'in transition from standby to on' ...; None when the
    TV did not answer."""
    m = re.search(r'^power status:\s*(.+?)\s*$', log, re.M)
    return None if not m or m.group(1) == 'unknown' else m.group(1)


class TvPower:
    def __init__(self, client=cec_client, adapter=contextlib.nullcontext):
        self.client = client
        self.adapter = adapter          # held around cec-client: frees the CEC adapter (avrdelay.py)
        self.lock = threading.Lock()    # one cec-client at a time: the adapter takes one

    def view(self):
        with self.lock, self.adapter():
            return {'power': power_status(self.client('pow 0'))}

    def set(self, body):
        """{"power": "on" | "standby", "active_source": bool (default true)}.
        `acknowledged`: the TV took the command (not that it is on yet)."""
        power, source = body.get('power'), body.get('active_source', True)
        if power not in ('on', 'standby'):
            raise ValueError('power: "on" or "standby"')
        if not isinstance(source, bool):
            raise ValueError('active_source: true or false')
        with self.lock, self.adapter():
            if power == 'standby':
                ok = acknowledged(self.client('standby 0'), STANDBY)
            else:
                ok = acknowledged(self.client('on 0'), IMAGE_VIEW_ON)
                if ok and source:       # the TV turns to the input the box is on
                    self.client('as')
        print(f"vpapi: TV {power} over CEC: {'acknowledged' if ok else 'no TV answered'}", flush=True)
        return {'power': power, 'acknowledged': ok}
