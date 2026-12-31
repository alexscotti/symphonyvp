# SPDX-License-Identifier: GPL-2.0-or-later
"""The picture's delay told to the AVR, for a box placed after it.

With the box between the AVR and the display, and the sound not going
through the box, the AVR must hold the sound for as long as the box holds the
picture. HDMI has two ways for a display to say so:

EDID: the HDMI block's video latency (HDMI 1.3 auto lip sync). Read once at
each hot-plug, so a new figure means the input announced again and a black
picture (EdidDelay decides when one is worth that).

CEC: Dynamic Auto Lipsync. The AVR asks the TV (Request Current Latency) and
the TV answers, or says so unasked when it changes (Report Current Latency),
with no hot-plug. The box answers as the TV, so only where no TV holds that
address: the Cube has one CEC controller on one pin, so its input and its
output are taken to be one wire, with a CEC TV after the box on it too.

Whether an AVR takes either is its own affair: `requests` in the view counts
the AVRs that asked over CEC.
"""
import contextlib
import fcntl
import os
import select
import threading
import time

MAX_MS = 500                    # both ways: one byte, ms / 2 + 1, 251 at most


def encode_ms(ms):
    """A latency as HDMI writes it (the EDID and CEC the same): 1 is 0 ms, 251 is 500 ms."""
    return int(max(0, min(MAX_MS, ms)) / 2 + 0.5) + 1


def decode_ms(n):
    """ms, or None: 0 is not known, 255 no such output, the rest reserved."""
    return (n - 1) * 2 if isinstance(n, int) and 1 <= n <= 251 else None


class EdidDelay:
    """The figure the EDID carries. Every change of it costs a black picture,
    so a new one is taken once it has held HOLD_S, differs by STEP_MS, and
    fewer than MAX_CHANGES were made in WINDOW_S (a source that changes its
    rate at every hot-plug would else go on for ever)."""
    HOLD_S, STEP_MS, MAX_CHANGES, WINDOW_S = 3.0, 20, 3, 60.0

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.ms = self.pending = None
        self.since = 0.0
        self.changes = []

    def reset(self):
        """The settings changed or it is off: the next figure is taken at once."""
        self.ms = self.pending = None

    def follow(self, ms):
        if self.ms is None:
            self.ms = ms
            return ms
        if abs(ms - self.ms) < self.STEP_MS:
            self.pending = None
            return self.ms
        now = self.clock()
        if self.pending is None or abs(ms - self.pending) >= self.STEP_MS:
            self.pending, self.since = ms, now
        if now - self.since < self.HOLD_S:
            return self.ms
        self.changes = [t for t in self.changes if now - t < self.WINDOW_S]
        if len(self.changes) >= self.MAX_CHANGES:
            return self.ms
        self.changes.append(now)
        self.ms, self.pending = ms, None
        return ms


# ---- CEC ------------------------------------------------------------------------

TV, UNREGISTERED = 0x0, 0xF     # logical addresses (15 is also broadcast)
FEATURE_ABORT, STANDBY = 0x00, 0x36
GIVE_PHYSICAL_ADDR, REPORT_PHYSICAL_ADDR = 0x83, 0x84
GIVE_OSD_NAME, SET_OSD_NAME = 0x46, 0x47
GIVE_POWER_STATUS, REPORT_POWER_STATUS = 0x8F, 0x90
GET_CEC_VERSION, CEC_VERSION = 0x9F, 0x9E
GIVE_FEATURES, REPORT_FEATURES = 0xA5, 0xA6
REQUEST_CURRENT_LATENCY, REPORT_CURRENT_LATENCY = 0xA7, 0xA8
CEC_2_0 = 0x06
OSD_NAME = b'SymphonyVP'
# Sent to a TV with no answer due (Image View On, Text View On, Set OSD Name...):
# refusing them could make a player give up.
NO_ANSWER = frozenset((FEATURE_ABORT, STANDBY, 0x04, 0x0D, SET_OSD_NAME, 0x64,
                       CEC_VERSION, REPORT_POWER_STATUS, 0x9D, 0x44, 0x45, 0x7E, 0x72))


def report_latency(ms):
    """Report Current Latency from the TV, broadcast: its physical address
    (0.0.0.0), the latency, and flags: low latency mode off, audio output
    compensated not applicable (no sound comes out of the box)."""
    return bytes((TV << 4 | UNREGISTERED, REPORT_CURRENT_LATENCY, 0, 0, encode_ms(ms), 0))


def answer(frame, ms):
    """What a TV answers to a frame received: a list of frames to send."""
    if len(frame) < 2:
        return []                                   # a poll: the controller acknowledges it
    who, to, op = frame[0] >> 4, frame[0] & 0xF, frame[1]
    if op == REQUEST_CURRENT_LATENCY:               # broadcast, for the device it names
        return [report_latency(ms)] if frame[2:4] == b'\0\0' else []
    if to != TV or who == UNREGISTERED:
        return []
    one, every = bytes((TV << 4 | who,)), bytes((TV << 4 | UNREGISTERED,))
    if op == GIVE_PHYSICAL_ADDR:
        return [every + bytes((REPORT_PHYSICAL_ADDR, 0, 0, TV))]
    if op == GIVE_OSD_NAME:
        return [one + bytes((SET_OSD_NAME,)) + OSD_NAME]
    if op == GIVE_POWER_STATUS:
        return [one + bytes((REPORT_POWER_STATUS, 0))]
    if op == GET_CEC_VERSION:
        return [one + bytes((CEC_VERSION, CEC_2_0))]
    if op == GIVE_FEATURES:                         # a TV, no remote control profile, no features
        return [every + bytes((REPORT_FEATURES, CEC_2_0, 0x80, 0, 0))]
    if op in NO_ANSWER:
        return []
    return [one + bytes((FEATURE_ABORT, op, 0))]    # unrecognized: no ARC, no system audio, no menus


class AoCec:
    """The SoC's CEC (/dev/aocec), driven as libCEC drives it. One user at a
    time: opening it takes the controller from the kernel's own handling."""
    PATH = '/dev/aocec'
    SYS_CTRL, ADD_ADDR, CLR_ADDR = (0x40044300 | n for n in (0x08, 0x0B, 0x0C))     # _IOW('C', n, u32)

    def __init__(self):
        self.fd = os.open(self.PATH, os.O_RDWR | os.O_CLOEXEC)
        try:
            fcntl.ioctl(self.fd, self.SYS_CTRL, 1)
        except OSError:
            os.close(self.fd)
            raise

    def close(self):
        for op in (self.CLR_ADDR, self.SYS_CTRL):
            try:
                fcntl.ioctl(self.fd, op, 0)
            except OSError:
                pass
        os.close(self.fd)

    def claim(self, addr):
        fcntl.ioctl(self.fd, self.ADD_ADDR, addr)

    def send(self, frame):
        """Whether it was acknowledged (the driver answers an error when not)."""
        try:
            return os.write(self.fd, frame) == len(frame)
        except OSError:
            return False

    def read(self, timeout):
        """A frame received, or None."""
        if not select.select([self.fd], [], [], timeout)[0]:
            return None
        return os.read(self.fd, 16) or None


class CecDelay:
    """The box as the TV on the CEC wire, for the latency only.

    `wanted()`: the setting asks for it. `delay()`: the figure now, ms.
    `display()`: names the display after the box; another one may be a TV with
    CEC, so its arrival lets go of the address and asks again."""
    POLL_S, RETRY_S, SETTLE_S = 0.5, 60.0, 10.0
    HOLD_S, STEP_MS = 1.0, 4    # a new figure is said once it has held, and is worth it

    def __init__(self, wanted, delay, display=lambda: None, opener=AoCec, clock=time.monotonic):
        self.wanted, self.delay, self.display = wanted, delay, display
        self.opener, self.clock = opener, clock
        self.cond = threading.Condition()
        self.paused = 0
        self.bus = None
        self.state, self.error = 'off', None
        self.retry = 0.0
        self.shown = None           # the display when the address was asked for
        self.said = self.pending = None
        self.since = 0.0
        self.requests, self.last_request = 0, None

    def view(self):
        out = {'state': self.state, 'ms': self.said if self.state == 'active' else None,
               'requests': self.requests, 'last_request': self.last_request}
        if self.error:
            out['error'] = self.error
        return out

    @contextlib.contextmanager
    def released(self):
        """The CEC controller free for another user (tvpower.py) meanwhile."""
        with self.cond:
            self.paused += 1
            self.cond.notify_all()
            self.cond.wait_for(lambda: self.bus is None, timeout=5)
        try:
            yield
        finally:
            with self.cond:
                self.paused -= 1
                self.retry = 0.0
                self.cond.notify_all()

    def _state(self, state, error=None):
        if (state, error) != (self.state, self.error):
            print(f'vpapi: latency over CEC: {state}' + (f' ({error})' if error else ''), flush=True)
        self.state, self.error = state, error

    def _let_go(self):
        with self.cond:
            if self.bus is not None:
                self.bus.close()
                self.bus = None
            self.said = self.pending = None
            self.cond.notify_all()

    def _take(self):
        """The TV's address, when no TV answers on it."""
        self.shown = self.display()
        with self.cond:
            if self.paused:
                return
            try:
                self.bus = self.opener()
            except OSError as e:
                self.retry = self.clock() + self.RETRY_S
                return self._state('no_cec', str(e))
        if self.bus.send(bytes((UNREGISTERED << 4 | TV,))):
            self._let_go()
            self.retry = self.clock() + self.RETRY_S
            return self._state('tv_present')
        self.bus.claim(TV)
        self.bus.send(bytes((TV << 4 | UNREGISTERED, REPORT_PHYSICAL_ADDR, 0, 0, TV)))
        self._say(self.delay())
        self._state('active')

    def _say(self, ms):
        self.bus.send(report_latency(ms))
        self.said, self.pending = min(MAX_MS, ms), None

    def _follow(self):
        ms = min(MAX_MS, self.delay())
        if abs(ms - self.said) < self.STEP_MS:
            self.pending = None
            return
        now = self.clock()
        if self.pending is None or abs(ms - self.pending) >= self.STEP_MS:
            self.pending, self.since = ms, now
        elif now - self.since >= self.HOLD_S:
            self._say(ms)

    def step(self):
        """One turn of the thread. Answers how long to wait before the next."""
        if self.paused or not self.wanted():
            self._let_go()
            if not self.paused:
                self.retry = 0.0
                self._state('off')
            return 1.0
        if self.bus is None:
            if self.clock() < self.retry and self.display() == self.shown:
                return 1.0
            self._take()
            return 0 if self.bus is not None else 1.0
        if self.display() != self.shown:
            self._let_go()
            self.shown = self.display()
            self.retry = self.clock() + self.SETTLE_S       # a TV starting up answers late
            self._state('waiting')
            return 1.0
        frame = self.bus.read(self.POLL_S)
        if frame:
            if frame[0] >> 4 == TV:                         # another TV on the wire: it is its address
                self._let_go()
                self.retry = self.clock() + self.RETRY_S
                self._state('tv_present')
                return 1.0
            ms = min(MAX_MS, self.delay())
            out = answer(frame, ms)
            for f in out:
                self.bus.send(f)
            if out and frame[1] == REQUEST_CURRENT_LATENCY:
                self.requests += 1
                self.last_request = {'time': int(time.time()), 'from': frame[0] >> 4, 'ms': ms}
                self.said, self.pending = ms, None
                print(f'vpapi: latency over CEC: device {frame[0] >> 4} asked, told {ms} ms', flush=True)
        self._follow()
        return 0

    def run(self):
        while True:
            try:
                wait = self.step()
            except Exception as e:          # keep going whatever happens
                self._let_go()
                self.retry = self.clock() + self.RETRY_S
                self._state('no_cec', repr(e))
                wait = 1.0
            if wait:
                with self.cond:
                    self.cond.wait(wait)
