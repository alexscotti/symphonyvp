# SPDX-License-Identifier: GPL-2.0-or-later
"""Light modulation on a JVC projector, driven by the box itself over RS-232C.

A USB to serial adaptor in one of the box's USB ports (or a hub on one), a
cross (null modem) cable from it to the projector's RS-232C socket: 19200 bps,
8 bits, no parity, 1 stop bit, no flow control. The box finds the adaptor
(/dev/ttyUSB*), asks who is there, and when a JVC answers it is the light's
controller (GET /api/light `controller`): it sets the iris (lamp models: Lens
Aperture, PMLA, with the dynamic aperture PMDI off) or the laser (PMCV, with
the dimming PMDC off) to the share of full light the tone mapper wants, and
times the picture from the moment each command has left the wire. A controller
over the network is then not needed, and its reports are left aside.

Wire (JVC External Command Communication Specification):
  operation  21 89 01 <command> <data> 0A   answered  06 89 01 <2 of command> 0A
  reference  3F 89 01 <command> 0A          answered by that, then
                                            40 89 01 <2 of command> <data> 0A
  a Numeric value: 4 upper case hex characters, 16 bit, signed.

Device values map to shares of full light through a table, [[value, share],
...], measured (the box's Light levels test; PUT /api/light/serial). A wanted
share is rounded UP to the next value: never less light than asked, and the
picture is made for the share that was set. The projector's own setting (its
mode and value, kept for each picture mode) is put back when the box stops
asking, and is remembered on the box's storage until then.
"""
import glob
import json
import os
import select
import termios
import time

UNIT, END = b'\x89\x01', b'\n'
CLASSES = {
    # class: (value command, the projector's own dynamic control, the device's values, a unit's travel in ms,
    #         the most units a command)
    'iris': (b'PMLA', b'PMDI', (-15, 0), 250, 4),
    'laser': (b'PMCV', b'PMDC', None, None, 0),
}
HOLD_MAX = 17               # a laser has more values than a test has time for


def numeric(value):
    return f'{value & 0xFFFF:04X}'.encode('ascii')


def numeric_value(data):
    v = int(data.decode('ascii', 'replace').strip()[-4:], 16)
    return v - 0x10000 if v & 0x8000 else v


class Wire:
    """A serial port in raw mode, one JVC command at a time."""

    def __init__(self, path):
        self.path, self.buf = path, b''
        self.fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            a = termios.tcgetattr(self.fd)
            a[0] = a[1] = a[3] = 0
            a[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
            a[4] = a[5] = termios.B19200
            a[6][termios.VMIN] = a[6][termios.VTIME] = 0
            termios.tcsetattr(self.fd, termios.TCSANOW, a)
        except BaseException:
            os.close(self.fd)
            raise
        try:    # FTDI: an answer handed over at once, not after its 16 ms timer
            with open(f'/sys/bus/usb-serial/devices/{os.path.basename(path)}/latency_timer', 'w') as f:
                f.write('1')
        except OSError:
            pass

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass

    def frame(self, until):
        """The next frame (to its 0A), or None when none came in time."""
        while END not in self.buf:
            left = until - time.monotonic()
            if left <= 0 or not select.select([self.fd], [], [], left)[0]:
                return None
            got = os.read(self.fd, 64)
            if not got:
                raise OSError('the serial adaptor is gone')
            self.buf += got
        f, self.buf = self.buf.split(END, 1)
        return f + END

    def command(self, kind, body, timeout=1.0, on_sent=None):
        """Send an operation (b'!') or a reference (b'?'). The answer's data
        (b'' for an operation), or None when the projector did not answer.
        on_sent() is called when the last byte has left the port."""
        termios.tcflush(self.fd, termios.TCIFLUSH)
        self.buf = b''
        out = kind + UNIT + body + END
        while out:
            select.select([], [self.fd], [], 1.0)
            out = out[os.write(self.fd, out):]
        termios.tcdrain(self.fd)
        if on_sent:
            on_sent()
        until = time.monotonic() + timeout
        want = [b'\x06' + UNIT + body[:2]] + ([b'@' + UNIT + body[:2]] if kind == b'?' else [])
        data = None
        while want:
            f = self.frame(until)
            if f is None:
                return None
            if f.startswith(want[0]):
                data = f[len(want.pop(0)):-1]
        return data


class Jvc:
    """The projector's commands the light needs, on a Wire."""

    def __init__(self, wire):
        self.wire = wire
        self.cls = None

    def power(self):
        """b'1' when on (0 standby, 2 cooling, 3 warming, 4 emergency), None: no answer."""
        return self.wire.command(b'?', b'PW', 0.5)

    def model(self):
        m = self.wire.command(b'?', b'MD', 0.5)
        return m.decode('ascii', 'replace').strip() if m else None

    def find_class(self):
        """laser when the projector knows laser dimming, else iris when it
        knows the dynamic aperture. None: neither (asked while it is on)."""
        for cls in ('laser', 'iris'):
            if self.wire.command(b'?', CLASSES[cls][1]) is not None:
                return cls
        return None

    def use(self, cls):
        self.cls = cls
        self.value_cmd, self.mode_cmd = CLASSES[cls][:2]

    def picture_mode(self):
        d = self.wire.command(b'?', b'PMPM')
        if d is None:
            raise RuntimeError('the projector did not tell its picture mode')
        return d[2:].decode('ascii', 'replace')

    def read_mode(self):
        d = self.wire.command(b'?', self.mode_cmd)
        if d is None:
            raise RuntimeError(f'{self.mode_cmd.decode()} not answered')
        return d[2:].decode('ascii', 'replace')

    def write_mode(self, mode):
        return self.wire.command(b'!', self.mode_cmd + mode.encode('ascii'), 3.0) is not None

    def read_value(self):
        d = self.wire.command(b'?', self.value_cmd)
        if d is None:
            raise RuntimeError(f'{self.value_cmd.decode()} not answered')
        return numeric_value(d)

    def write_value(self, value, on_sent, travel_s=0.0):
        # a JVC acknowledges an iris move when it is over (2.5 s for 10 units)
        return self.wire.command(b'!', self.value_cmd + numeric(value), 3.0 + 2 * travel_s, on_sent) is not None


class Table:
    """Device value <-> share of full light, from measured points."""

    def __init__(self, points):
        try:
            pts = sorted((float(s), int(v)) for v, s in points)
        except (TypeError, ValueError):
            raise ValueError('table: [[device value, share of full light], ...]')
        if len(pts) < 2:
            raise ValueError('table: at least two points')
        if any(not 0 < s <= 1 for s, _ in pts):
            raise ValueError('table: shares must be above 0 and at most 1')
        if any(b[0] <= a[0] for a, b in zip(pts, pts[1:])):
            raise ValueError('table: shares must differ')
        vals = [v for _, v in pts]
        if not (vals == sorted(vals) or vals == sorted(vals, reverse=True)) or len(set(vals)) != len(vals):
            raise ValueError('table: device values must rise or fall with the share')
        self.pts = pts
        self.values = list(range(min(vals), max(vals) + 1))

    def share(self, value):
        pts = self.pts
        for (s0, v0), (s1, v1) in zip(pts, pts[1:]):
            if min(v0, v1) <= value <= max(v0, v1):
                return s0 + (s1 - s0) * (value - v0) / (v1 - v0)
        return pts[0][0] if abs(value - pts[0][1]) < abs(value - pts[-1][1]) else pts[-1][0]

    def value_for(self, share):
        """The device value giving the least light at or above `share`."""
        ok = [v for v in self.values if self.share(v) >= share - 1e-9]
        return min(ok, key=self.share) if ok else self.pts[-1][1]

    @property
    def lowest(self):
        return self.pts[0][0]


def check_config(cfg):
    """A configuration as kept (PUT /api/light/serial), or ValueError."""
    if not isinstance(cfg, dict):
        raise ValueError('a JSON object is needed')
    out = {}
    if cfg.get('class') is not None:
        if cfg['class'] not in CLASSES:
            raise ValueError(f'class: one of {sorted(CLASSES)}')
        out['class'] = cfg['class']
    rng = cfg.get('range')
    if rng is not None:
        if not isinstance(rng, list) or len(rng) != 2 or any(isinstance(x, bool) or not isinstance(x, int) for x in rng) \
                or rng[0] == rng[1] or not all(-32768 <= x <= 32767 for x in rng):
            raise ValueError('range: [lowest, highest] device value')
        out['range'] = sorted(rng)
    for key in ('table', 'table_before'):
        if cfg.get(key) is not None:
            t = Table(cfg[key])
            if key == 'table' and rng is not None and not all(out['range'][0] <= v <= out['range'][1] for v in t.values):
                raise ValueError(f'table: outside the range {out["range"]}')
            out[key] = [[int(v), round(float(s), 4)] for v, s in cfg[key]]
    for key, lo, hi in (('max_step', 0, 1000), ('unit_ms', 0, 5000), ('min_interval_ms', 0, 10000)):
        v = cfg.get(key)
        if v is not None:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f'{key}: {lo} to {hi}')
            out[key] = v
    if isinstance(cfg.get('saved'), dict):
        out['saved'] = {str(k): [str(v[0]), int(v[1])] for k, v in cfg['saved'].items()}
    return out


class SerialLight:
    """The box's own light controller: step() is called over and over (run()).

    light: vpapi's Light (what is wanted; where the reports go). settings():
    (light_mode, light_delay ms). path: where the configuration is kept."""

    FIND_S, POWER_S, GIVE_BACK_S, REPORT_S = 5.0, 2.0, 5.0, 1.0
    # After a projector is found the light is not taken for this long: a
    # network controller that held it sees `controller` and gives it back
    # first (else what it had set would be taken for the projector's own).
    TAKE_AFTER_S = 10.0

    def __init__(self, light, settings, path, ports=lambda: sorted(glob.glob('/dev/ttyUSB*')), wire=Wire,
                 clock=time.monotonic, log=print):
        self.light, self.settings, self.path = light, settings, path
        self.ports, self.open_wire, self.clock, self.log = ports, wire, clock, log
        try:
            with open(path) as f:
                self.cfg = check_config(json.load(f))
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            self.cfg = {}
        self.jvc = self.port = self.model = self.cls = None
        self.state, self.note = 'none', ''      # none, silent, standby, ready, driving, holding
        self.enabled = False
        self.pm = None                          # the picture mode the light was taken in
        self.saved = None                       # (mode, value) to put back in it
        self.current = self.target = self.wanted = None
        self.last_want = self.off_since = None
        self.checked = self.reported = self.sent = -1e9
        self.retry = 0.0
        self.settle = False                     # look for a setting still owed to the projector
        self.hold_vals = None

    # -- configuration ---------------------------------------------------------
    def conf(self, key):
        d = CLASSES[self.cls]
        return self.cfg.get(key, {'range': d[2] and list(d[2]), 'unit_ms': d[3], 'max_step': d[4],
                                  'min_interval_ms': 100 if self.cls == 'laser' else 0}.get(key))

    def table(self):
        try:
            return Table(self.cfg['table'])
        except (KeyError, ValueError):
            return None

    def keep(self):
        tmp = f'{self.path}.tmp'
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        with open(tmp, 'w') as f:
            json.dump(self.cfg, f)
        os.replace(tmp, self.path)

    def configure(self, body):
        new = check_config(body)
        new.pop('saved', None)
        cfg = dict(self.cfg, **new)
        check_config(cfg)
        if 'table' in new and self.cfg.get('table') and new['table'] != self.cfg['table'] and 'table_before' not in new:
            cfg['table_before'] = self.cfg['table']
        self.cfg = cfg
        self.keep()

    def active(self):
        """A JVC answers on the wire: the box is the light's controller."""
        return self.jvc is not None

    def view(self):
        t = self.table()
        return {'kind': 'serial', 'port': self.port, 'state': self.state, 'model': self.model, 'class': self.cls,
                'calibrated': t is not None, 'value': self.current, 'target': self.target,
                'applied': round(t.share(self.current), 4) if t and self.current is not None and self.enabled else None,
                'lowest': t.lowest if t else None, 'note': self.note,
                'config': {k: v for k, v in self.cfg.items() if k != 'saved'}}

    # -- the wire --------------------------------------------------------------
    def drop(self, why):
        """The wire lost (adaptor pulled, projector off or silent)."""
        if self.jvc:
            self.jvc.wire.close()
        if self.jvc or why != self.note:
            self.log(f'light: serial: {why}', flush=True)
        self.jvc, self.enabled, self.state, self.note = None, False, 'none' if not self.ports() else 'silent', why
        self.hold_vals = None

    def find(self):
        ports = self.ports()
        for p in ports:
            try:
                w = self.open_wire(p)
            except (OSError, termios.error) as e:
                self.note = f'{p}: {e}'
                continue
            jvc = Jvc(w)
            try:
                if jvc.power() is not None:
                    self.jvc, self.port, self.model = jvc, p, jvc.model()
                    self.state, self.note, self.checked = 'standby', '', -1e9
                    self.retry = self.clock() + self.TAKE_AFTER_S
                    self.log(f'light: serial: a JVC ({self.model}) answers on {p}', flush=True)
                    return
            except OSError as e:
                self.note = f'{p}: {e}'
            w.close()
        self.state = 'silent' if ports else 'none'
        if ports and not self.note:
            self.note = 'no projector answers (off with ECO Mode on, or the cable: it must be a cross one)'
        if not ports:
            self.note = ''

    def take(self, calibrating=False):
        """The projector's own mode and value remembered (for its picture
        mode), its dynamic control off."""
        jvc = self.jvc
        if self.cls is None:
            self.cls = self.cfg.get('class') or jvc.find_class()
            if self.cls is None:
                raise RuntimeError('the projector knows neither laser dimming nor a dynamic aperture')
        jvc.use(self.cls)
        if not calibrating and self.table() is None:
            raise RuntimeError('no light table yet: run the Light levels test (Display), or PUT /api/light/serial')
        if self.conf('range') is None:
            raise RuntimeError('no range of device values: PUT /api/light/serial {"range": [lowest, highest]}')
        pm = jvc.picture_mode()
        # The mode off first: a JVC does not answer a read of the value while
        # its own dynamic control is on.
        mode = jvc.read_mode()
        if not jvc.write_mode('0'):
            raise RuntimeError('the dynamic control could not be turned off')
        try:
            value = jvc.read_value()
        except RuntimeError:
            jvc.write_mode(mode)
            raise
        owed = self.cfg.get('saved', {}).get(pm)      # from before a restart: that is the projector's own
        self.saved = (owed[0], owed[1]) if owed else (mode, value)
        self.cfg.setdefault('saved', {})[pm] = list(self.saved)
        self.keep()
        self.pm, self.current, self.target, self.enabled = pm, value, value, True
        self.last_want, self.off_since, self.sent = self.clock(), None, -1e9
        self.log(f'light: serial: taken in picture mode {pm} ({self.cls}, its own: mode {self.saved[0]}, value '
                 f'{self.saved[1]})', flush=True)

    def give_back(self, why):
        if not self.enabled:
            return
        self.enabled, self.hold_vals = False, None
        jvc = self.jvc
        pm = jvc.picture_mode()
        if pm != self.pm:
            # that mode shows its own settings; the old one's stays owed
            self.note = f'{why}: picture mode is {pm}, not {self.pm}, whose setting is still owed'
        else:
            ok = jvc.write_value(self.saved[1], None, self.travel(self.saved[1])) and jvc.write_mode(self.saved[0])
            self.note = why + ('' if ok else ' (not acknowledged)')
            if ok:
                self.current = self.saved[1]
                self.cfg.get('saved', {}).pop(pm, None)
                self.keep()
        self.log(f'light: serial: given back: {self.note}', flush=True)

    def pay_owed(self):
        """A setting taken before a restart and never given back: put back
        when the projector is in that picture mode and the light is not wanted."""
        jvc = self.jvc
        pm = jvc.picture_mode()
        owed = self.cfg.get('saved', {}).get(pm)
        cls = self.cls or self.cfg.get('class') or jvc.find_class()
        if not owed or cls is None:
            return
        self.cls = cls
        jvc.use(cls)
        if jvc.write_value(owed[1], None, 4.0) and jvc.write_mode(owed[0]):
            self.cfg['saved'].pop(pm)
            self.keep()
            self.log(f'light: serial: picture mode {pm} has its own setting again (mode {owed[0]}, value {owed[1]})',
                     flush=True)

    def travel(self, value):
        unit = self.conf('unit_ms')
        return abs(value - self.current) * unit / 1000 if unit and self.current is not None else 0.0

    def report(self, age_ms=None, ramp_ms=None, path=None):
        t = self.table()
        if t is None or self.current is None:
            return
        body = {'applied': round(t.share(self.current), 4), 'device': self.cls}
        if age_ms is not None:
            body['age_ms'] = age_ms
        if ramp_ms:
            body['ramp_ms'] = ramp_ms
            if path:
                body['path'] = path
        self.light.set_applied(body, self.settings()[1])
        self.reported = self.clock()

    def move(self):
        """One command toward the target; reported the moment it has gone out."""
        step = self.target - self.current
        most = self.conf('max_step')
        if most and abs(step) > most:
            step = most if step > 0 else -most
        was, value, t = self.current, self.current + step, self.table()
        unit = self.conf('unit_ms')
        ramp = round(abs(step) * unit) if unit else None

        def on_sent():
            self.current, self.sent = value, self.clock()
            if self.hold_vals is None:
                d = 1 if step > 0 else -1
                self.report(0, ramp, [round(t.share(v), 4) for v in range(was + d, value + d, d)] if ramp else None)

        if not self.jvc.write_value(value, on_sent, self.travel(value)):
            # Not taken: that target is given up, not tried again.
            self.current = self.target = was
            self.note = f'value {value} not acknowledged'
            self.log(f'light: serial: {self.note}', flush=True)
            if self.hold_vals is None:
                self.report(0)

    # -- one step ---------------------------------------------------------------
    def step(self):
        """Do what is due; the seconds to sleep before the next step."""
        try:
            return self._step()
        except (OSError, termios.error) as e:
            self.drop(f'{self.port}: {e}')
        except RuntimeError as e:
            self.note, self.retry = str(e), self.clock() + self.FIND_S
            if self.light.levels.hold is not None:
                self.light.levels.report({'error': self.note})
        return 1.0

    def _step(self):
        now = self.clock()
        if self.jvc is None:
            self.find()
            if self.jvc is None:
                return self.FIND_S
        idle = not self.enabled or self.target == self.current
        if idle and now - self.checked >= self.POWER_S:
            self.checked = now
            pw = self.jvc.power()
            if pw is None:
                return self.drop('the projector answers no more') or 1.0
            if pw != b'1':
                if self.enabled:
                    self.enabled, self.hold_vals = False, None   # its setting stays owed for that picture mode
                self.state, self.note = 'standby', 'the projector is not on'
                return self.POWER_S
            if self.state == 'standby':
                self.state, self.note = 'ready', ''
            self.settle = not self.enabled and bool(self.cfg.get('saved'))
            if self.enabled and self.jvc.picture_mode() != self.pm:
                self.log('light: serial: the picture mode changed: taken again in the new one', flush=True)
                self.enabled = False                             # the old mode's setting stays owed
                self.take(calibrating=self.hold_vals is not None)
        if self.state == 'standby' or now < self.retry:
            return 0.5
        v = self.light.view(self.settings()[0])
        if v['hold'] is not None:
            return self.hold(v['hold'])
        if self.hold_vals is not None:           # the test over: its own table again
            self.give_back('light levels measured')
        new = v.get('table')
        if new and new.get('taken') is False:
            self.configure({'table': [[p, s] for p, s in zip(new['positions'], new['shares'])]})
            self.light.levels.report({'table': new['id']})
            self.log(f'light: serial: the measured table kept: {self.cfg["table"]}', flush=True)
        on = v['mode'] == 'on' and v['wanted'] is not None and v['wanted_age_s'] is not None and v['wanted_age_s'] < 3
        if not on:
            if self.enabled:
                self.off_since = now if self.off_since is None else self.off_since
                if now - self.off_since >= self.GIVE_BACK_S:
                    self.give_back('light modulation stopped')
            elif self.settle:
                self.settle = False
                self.pay_owed()
            self.state = 'driving' if self.enabled else 'ready'
            return 0.25
        self.off_since = None
        if not self.enabled:
            self.take()
            self.note = ''
        self.state = 'driving'
        t = self.table()
        self.wanted = min(1.0, max(float(v['wanted']), t.lowest))
        self.target = t.value_for(self.wanted)
        if self.target != self.current and (v.get('due_ms') or 0) > 25:
            return 0.02                          # a move for a cut: not before its time
        if self.target != self.current and now - self.sent >= self.conf('min_interval_ms') / 1000:
            self.move()
        elif now - self.reported >= self.REPORT_S:
            self.report()
        return 0.02

    def hold(self, pos):
        """The Light levels test: the device at a position's value, told when there."""
        if self.hold_vals is None:
            if self.enabled:
                self.give_back('light levels test')
            self.take(calibrating=True)
            lo, hi = self.conf('range')
            n = min(HOLD_MAX, hi - lo + 1)
            vals = [round(hi - i * (hi - lo) / (n - 1)) for i in range(n)]
            t = self.table()
            if t and t.share(lo) > t.share(hi):
                vals.reverse()
            self.hold_vals = (vals, [round(t.share(x), 4) for x in vals] if t else [])
            self.state = 'holding'
        vals, shares = self.hold_vals
        if not 0 <= pos < len(vals):
            return 0.05
        self.target = vals[pos]
        while self.target != self.current:
            was = self.current
            self.move()
            if self.current == was:
                raise RuntimeError(self.note)
        self.light.levels.report({'hold': pos, 'positions': vals, 'shares': shares})
        return 0.05

    def run(self):
        while True:
            try:
                time.sleep(self.step())
            except Exception as e:           # keep going whatever happens
                self.log(f'light: serial: {e!r}', flush=True)
                time.sleep(1)
