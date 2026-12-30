# SPDX-License-Identifier: GPL-2.0-or-later
"""Light modulation on a JVC projector, driven by the box itself: over RS-232C
or over the network.

RS-232C: a USB to serial adaptor in one of the box's USB ports (or a hub on
one), a cross (null modem) cable from it to the projector's socket: 19200 bps,
8 bits, no parity, 1 stop bit, no flow control. The box finds the adaptor
(/dev/ttyUSB*) and asks who is there. Network (jvcnet.py): only when turned on
(`network`), as another controller in the house may use the projector's one
connection; the box connects while it needs the light and lets go after.

While a JVC answers the box is the light's controller (GET /api/light
`controller`): it sets the iris (lamp models: Lens Aperture, PMLA, with the
dynamic aperture PMDI off) or the laser (PMCV, with the dimming PMDC off) to
the share of full light the tone mapper wants. Another controller is then not
needed, and its reports are left aside.

Wire (JVC External Command Communication Specification):
  operation  21 89 01 <command> <data> 0A   answered  06 89 01 <2 of command> 0A
  reference  3F 89 01 <command> 0A          answered by that, then
                                            40 89 01 <2 of command> <data> 0A
  a Numeric value: 4 upper case hex characters, 16 bit, signed.

How the light is moved is projector_light.py's, the same for every controller;
what this projector does (its table, measured by the box's Light levels test,
its limits) is configuration: PUT /api/light/projector. Here are the serial
wire, the JVC's commands, and what is kept. The projector's own setting (its
mode and value, kept for each picture mode) is put back when the box stops
asking, and is remembered on the box's storage until then.
"""
import glob
import json
import os
import re
import select
import termios
import threading
import time

import jvc_login
import jvcnet
import projector_light
from projector_light import LightController, Table

UNIT, END = b'\x89\x01', b'\n'
CLASSES = {
    # class: (value command, the projector's own dynamic control, the device's values)
    'iris': (b'PMLA', b'PMDI', [-15, 0]),
    'laser': (b'PMCV', b'PMDC', None),
}


def numeric(value):
    return f'{value & 0xFFFF:04X}'.encode('ascii')


def numeric_value(data):
    v = int(data.decode('ascii', 'replace').strip()[-4:], 16)
    return v - 0x10000 if v & 0x8000 else v


class Wire:
    """A serial port in raw mode, one JVC command at a time."""
    WAIT_S = 0.02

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

    def frame(self, until, waiting=None):
        """The next frame (to its 0A), or None when none came in time.
        waiting() is called every WAIT_S meanwhile."""
        while END not in self.buf:
            left = until - time.monotonic()
            if left <= 0:
                return None
            if not select.select([self.fd], [], [], min(left, self.WAIT_S) if waiting else left)[0]:
                if waiting:
                    waiting()
                continue
            got = os.read(self.fd, 64)
            if not got:
                raise OSError('the serial adaptor is gone')
            self.buf += got
        f, self.buf = self.buf.split(END, 1)
        return f + END

    def command(self, kind, body, timeout=1.0, on_sent=None, waiting=None):
        """Send an operation (b'!') or a reference (b'?'). The answer's data
        (b'' for an operation), or None when the projector did not answer.
        on_sent() is called when the last byte has left the port, waiting() over
        and over until the answer is there (it must not use the wire)."""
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
            f = self.frame(until, waiting)
            if f is None:
                return None
            if f.startswith(want[0]):
                data = f[len(want.pop(0)):-1]
        return data


class Jvc:
    """The projector's commands the light needs, on a Wire: projector_light's io.
    waiting: called while an acknowledgement is awaited (an iris takes seconds)."""

    def __init__(self, wire, waiting=None):
        self.wire, self.waiting = wire, waiting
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
        d = (self.wire.command(b'?', b'PMPM') or b'').decode('ascii', 'replace')
        if not re.fullmatch('[0-9A-F]{2}', d):
            raise RuntimeError(f'the projector did not tell its picture mode ({d!r})')
        return d

    def read_mode(self):
        d = (self.wire.command(b'?', self.mode_cmd) or b'').decode('ascii', 'replace')
        if not re.fullmatch('[0-9A-F]', d):          # what cannot be put back is not taken
            raise RuntimeError(f'{self.mode_cmd.decode()} not answered ({d!r})')
        return d

    def write_mode(self, mode):
        """`mode`: as read_mode gave it, or "off"."""
        mode = '0' if mode == 'off' else mode
        return self.wire.command(b'!', self.mode_cmd + mode.encode('ascii'), 3.0) is not None

    def read_value(self):
        d = self.wire.command(b'?', self.value_cmd)
        if d is None:
            raise RuntimeError(f'{self.value_cmd.decode()} not answered')
        return numeric_value(d)

    def write_value(self, value, on_sent=None):
        # a JVC acknowledges an iris move late: ~0.25 s a unit (RS500: 3.5 s for all 15)
        return self.wire.command(b'!', self.value_cmd + numeric(value), 10.0, on_sent, self.waiting) is not None


# projector_light's CONFIG, what is let in of it
LIMITS = (('min_interval_s', 0, 10), ('max_step', 0, 1000), ('unit_ms', 0, 5000), ('open_slack_ms', 0, 2000),
          ('fast_limit', -32768, 32767), ('deep_step', 0, 1000), ('deep_open_ms', 0, 5000))


def check_config(cfg):
    """A configuration as kept (PUT /api/light/projector), or ValueError."""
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
    for key, lo, hi in LIMITS:
        v = cfg.get(key)
        if v is not None:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f'{key}: {lo} to {hi}')
            out[key] = int(v) if key in ('max_step', 'fast_limit', 'deep_step') else v
    if cfg.get('network') is not None:
        if not isinstance(cfg['network'], str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,252}', cfg['network']):
            raise ValueError('network: "off", "auto" (found on the LAN) or the projector\'s address')
        out['network'] = cfg['network']
    if cfg.get('mac') is not None:
        if not isinstance(cfg['mac'], str) or not re.fullmatch(r'([0-9a-f]{2}(:[0-9a-f]{2}){5})?', cfg['mac']):
            raise ValueError('mac: the projector found on the LAN that is meant, as aa:bb:cc:dd:ee:ff ("": any)')
        out['mac'] = cfg['mac']
    if cfg.get('password') is not None:
        if not isinstance(cfg['password'], str) or not re.fullmatch(r'[ -~]{0,64}', cfg['password']):
            raise ValueError('password: the projector\'s network password ("" for none)')
        out['password'] = cfg['password']
    if isinstance(cfg.get('saved'), dict):
        out['saved'] = {}
        for k, v in cfg['saved'].items():
            try:                                 # one that cannot be read is left out, not refused
                mode, value = str(v[0]), int(v[1])
            except (TypeError, ValueError, IndexError, KeyError):
                continue
            if isinstance(k, str) and re.fullmatch('[0-9A-F]{2}', k) and re.fullmatch('[0-9A-F]', mode):
                out['saved'][k] = [mode, value]
    return out


def read_config(raw, log=print):
    """What is kept, as far as it can be used: a part that cannot is left out
    alone (the table, the password and what is owed to the projector do not go
    with it)."""
    try:
        return check_config(raw)
    except (ValueError, TypeError, KeyError, IndexError):
        pass
    out = {}
    for k in raw if isinstance(raw, dict) else ():
        try:
            out.update(check_config({k: raw[k]}))
        except (ValueError, TypeError, KeyError, IndexError) as e:
            log(f'light: the kept configuration\'s {k!r} left out: {e}', flush=True)
    try:
        return check_config(out)                 # the table within the range
    except ValueError:
        out.pop('table', None)
        return out


# What a model was measured to be, to start from (its lens, its lamp and its
# zoom make each projector's own levels a little different): the light at each
# step, the limits, and the timing at 60 Hz.
PRESETS = {
    'XHP3': {
        'name': 'JVC DLA-X7000 / X9000, RS500 / RS600',
        'config': {'class': 'iris', 'range': [-15, 0], 'open_slack_ms': 95, 'fast_limit': -11, 'deep_open_ms': 450,
                   'table': [[0, 1.0], [-1, 0.955], [-2, 0.9175], [-3, 0.87], [-4, 0.832], [-5, 0.7755], [-6, 0.708],
                             [-7, 0.637], [-8, 0.62], [-9, 0.592], [-10, 0.5405], [-11, 0.507], [-12, 0.438],
                             [-13, 0.41], [-14, 0.279], [-15, 0.271]]},
        'settings': {'light_delay': -90, 'light_delay_frames': 4, 'light_ramp': 50},
    },
}


class JvcLight:
    """The box's own light controller: step() is called over and over (run()).

    light: vpapi's Light (what is wanted; where the reports go). settings():
    (light_mode, Light Delay ms). path: where the configuration is kept."""

    FIND_S, POWER_S, GIVE_BACK_S, REPORT_S = 5.0, 2.0, 5.0, 1.0
    KEEP_S = 5.0                    # the same level asked for again (projector_light's watchdog)
    QUIET_S = 0.5                   # nothing else on the wire this long before a command is due
    # After a projector is found the light is not taken for this long: a
    # network controller that held it sees `controller` and gives it back
    # first (else what it had set would be taken for the projector's own).
    TAKE_AFTER_S = 10.0
    # Over the network: not while another controller reports (Light.other_at),
    # and not in the first seconds light is wanted, for it to have a chance to.
    OTHER_S, FIRST_S = 15.0, 5.0
    NET_RETRY_S, SEARCH_S, LOGIN_RETRY_S = 5.0, 60.0, 60.0
    # Only a setting owed to the projector, the light not wanted: looked at
    # after this long, then twice as long each time, up to OWED_MAX_S. A JVC
    # takes one connection and refuses others for a while after it: a
    # projector in standby must not be asked every few seconds.
    OWED_S, OWED_MAX_S = 60.0, 3600.0

    def __init__(self, light, settings, path, ports=lambda: sorted(glob.glob('/dev/ttyUSB*')), wire=Wire,
                 net_wire=jvcnet.NetWire, discover=jvcnet.discover, clock=time.monotonic, log=print):
        self.light, self.settings, self.path = light, settings, path
        self.ports, self.open_wire, self.clock, self.log = ports, wire, clock, log
        self.net_wire, self.discover = net_wire, discover
        self.kind = None                        # serial or network, once found
        self.login = None                       # jvc_login's, which remembers what form the password has
        self.found = None                       # the address found on the LAN
        self.net_at = self.search_at = -1e9     # not tried again before this
        self.owed_wait = self.OWED_S
        self.net_changed = False
        self.asks = []                          # look_for() for the web page: [what, done, answer]
        self.wake = threading.Event()           # something to do now, not at the next step
        self.seen = {}                          # address: (model, class) of those found
        self.since = None                       # since when the light is wanted
        try:
            with open(path) as f:
                self.cfg = read_config(json.load(f), log)
        except (OSError, ValueError):
            self.cfg = {}
        self.jvc = self.port = self.model = self.cls = None
        self.state, self.note = 'none', ''      # none, silent, standby, ready, driving, holding
        self.ctl = None                         # projector_light's, while the light is taken
        self.pm = None                          # the picture mode it was taken in
        self.off_since = None
        self.checked = -1e9
        self.asked = (None, -1e9)               # what, when
        self.reported = (None, -1e9, False)     # the level, when, announced only
        self.retry = 0.0
        self.settle = False                     # look for a setting still owed to the projector
        self.hold_vals = None

    @property
    def enabled(self):
        return self.ctl is not None and self.ctl.enabled

    # -- configuration ---------------------------------------------------------
    def conf(self):
        return dict({'range': CLASSES[self.cls][2]}, **self.cfg)

    def table(self):
        try:
            return Table(self.cfg['table'])
        except (KeyError, ValueError):
            return None

    def keep(self):
        tmp = f'{self.path}.tmp'
        os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
        with open(tmp, 'w') as f:
            os.fchmod(f.fileno(), 0o600)          # the projector's password is in it
            json.dump(self.cfg, f)
        os.replace(tmp, self.path)

    def configure(self, body):
        """Used from the next time the light is taken: at once, when it is held."""
        new = check_config(body)
        new.pop('saved', None)
        cfg = dict(self.cfg, **new)
        check_config(cfg)
        if 'table' in new and self.cfg.get('table') and new['table'] != self.cfg['table'] and 'table_before' not in new:
            cfg['table_before'] = self.cfg['table']
        changed = {k for k in cfg if cfg[k] != self.cfg.get(k)}
        self.cfg = cfg
        self.keep()
        if changed & {'network', 'password', 'mac'}:
            self.net_changed = True
            at = next((ip for ip, x in self.seen.items() if ip == cfg.get('network') or (cfg.get('mac') and x[2] == cfg['mac'])), None)
            self.model, self.known = self.seen[at][:2] if at else (None, None)
        self.wake.set()
        if changed - {'network', 'password', 'mac', 'table_before'}:
            self.renew = True

    known = None                    # the class of the projector chosen, before it is driven
    renew = False                   # the configuration changed while the light was held

    def active(self):
        """A JVC answers on the wire: the box is the light's controller."""
        return self.jvc is not None

    def view(self):
        t, i = self.table(), self.ctl.info() if self.enabled else {}
        return {'kind': self.kind, 'port': self.port, 'state': self.state, 'model': self.model, 'class': self.cls or self.known or self.cfg.get('class'),
                'calibrated': t is not None, 'value': i.get('value'), 'target': i.get('target'),
                'applied': i.get('applied'), 'lowest': t.lowest if t else None, 'note': self.note or i.get('note', ''),
                'preset': PRESETS.get((self.model or '')[-4:]), 'mac': self.cfg.get('mac') or None,
                'network': self.cfg.get('network', 'off'), 'has_password': bool(self.cfg.get('password')),
                'config': {k: v for k, v in self.cfg.items() if k not in ('saved', 'password')}}

    # -- the wire --------------------------------------------------------------
    def drop(self, why):
        """The wire lost (adaptor pulled, projector off or silent)."""
        if self.jvc:
            self.jvc.wire.close()
        if self.jvc or why != self.note:
            self.log(f'light: {why}', flush=True)
        self.jvc = self.ctl = self.hold_vals = None
        self.state, self.note = 'none' if not self.ports() else 'silent', why

    def release(self):
        """The network's one connection let go of: the light is not wanted."""
        self.jvc.wire.close()
        self.jvc = self.ctl = self.hold_vals = None
        self.state = 'ready'

    def answered(self, wire, kind, port):
        """Is there a JVC on this wire? Then it is the one driven."""
        jvc = Jvc(wire, self.waiting)
        if jvc.power() is None:
            wire.close()
            return False
        new = (kind, port) != (self.kind, self.port)
        self.jvc, self.kind, self.port, self.cls = jvc, kind, port, None
        self.model = jvc.model()
        self.state, self.note, self.checked = 'standby', '', -1e9
        self.retry = self.clock() + (self.TAKE_AFTER_S if kind == 'serial' else 0)
        if new:
            self.log(f'light: a JVC ({self.model}) answers on {port}', flush=True)
        return True

    def find(self, v):
        """A projector on a serial adaptor, else on the network when that is
        on and there is something to do."""
        ports = self.ports()
        note = ''
        for p in ports:
            try:
                if self.answered(self.open_wire(p), 'serial', p):
                    return
            except (OSError, termios.error) as e:
                note = f'{p}: {e}'
        if self.cfg.get('network', 'off') != 'off':
            return self.find_net(v)
        self.state, self.kind, self.port = 'silent' if ports else 'none', None, None
        self.note = note or ('no projector answers (off with ECO Mode on, or the cable: it must be a cross one)' if ports else '')

    def find_net(self, v):
        now, net = self.clock(), self.cfg['network']
        self.kind = 'network'
        if self.state in ('none', 'silent'):
            self.state = 'ready'
        wanted = v['hold'] is not None or self.wanted(v)
        self.since = None if not wanted else self.since if self.since is not None else now
        if not wanted and not self.cfg.get('saved'):
            return
        other = getattr(self.light, 'other_at', None)
        if other is not None and self.light.clock() - other < self.OTHER_S:
            self.note = 'another controller drives the light'
            return
        if now < self.net_at or (wanted and v['hold'] is None and now - self.since < self.FIRST_S):
            return
        if wanted:
            self.net_at, self.owed_wait = now + self.NET_RETRY_S, self.OWED_S
        else:
            self.net_at, self.owed_wait = now + self.owed_wait, min(self.OWED_MAX_S, self.owed_wait * 2)
        if self.login is None:
            self.login = jvc_login.Login(self.cfg.get('password'))
        hosts = [net] if net != 'auto' else [self.found] if self.found else []
        if not hosts:
            if now < self.search_at:
                return
            self.search_at = now + self.SEARCH_S
            mac = self.cfg.get('mac')               # the one chosen, wherever it is now
            hosts = [ip for ip, m in self.discover() if not mac or m == mac]
        self.state, self.note = 'silent', ('the projector chosen is not on the network' if net == 'auto' and self.cfg.get('mac')
                                           else 'no JVC projector found on the network')
        for h in hosts:
            try:
                if self.answered(self.net_wire(h, self.login), 'network', h):
                    self.found = h
                    return
                self.note = f'{h}: no answer'
            except jvc_login.LoginError as e:
                self.note, self.net_at = f'{h}: {e}', now + self.LOGIN_RETRY_S
            except OSError as e:
                self.note = f'{h}: {e}'
        self.found = None

    # -- for the web page ---------------------------------------------------------
    def look_for(self, body, timeout=60.0):
        """The JVC projectors there are, asked who they are: those on the LAN, or
        the one at `address`. {"found": [{"address", "mac", "model", "power",
        "class", "error"}]}. Done by the controller's own thread, between two
        steps, as it may hold a projector's one connection."""
        if not isinstance(body, dict):
            raise ValueError('a JSON object is needed')
        check_config({'network': body.get('address'), 'password': body.get('password')})
        a = [dict(body), threading.Event(), None]
        self.asks.append(a)
        self.wake.set()
        if not a[1].wait(timeout):
            raise RuntimeError('no answer in time: try again')
        return a[2]

    def answer_asks(self):
        while self.asks:
            body, done, _ = a = self.asks.pop(0)
            try:
                a[2] = {'found': self.who(body.get('address'), body.get('password'))}
            except Exception as e:
                a[2] = {'found': [], 'error': str(e)}
            done.set()

    def who(self, address, password):
        out = []
        for ip, mac in [(address, None)] if address else self.discover():
            x = {'address': ip, 'mac': mac, 'model': None, 'name': None, 'power': None, 'class': None, 'error': None}
            out.append(x)
            if self.jvc and self.kind == 'network' and self.port == ip:
                x.update(model=self.model, power=True, **{'class': self.cls})
            else:
                wire = None
                try:
                    wire = self.net_wire(ip, jvc_login.Login(self.cfg.get('password') if password is None else password))
                    jvc = Jvc(wire)
                    pw = jvc.power()
                    if pw is None:
                        x['error'] = 'no answer'
                    else:
                        x.update(model=jvc.model(), power=pw == b'1')
                        x['class'] = jvc.find_class() if x['power'] else None
                except ConnectionRefusedError:
                    x['error'] = 'busy: something else is connected to it, or its network control is off'
                except (OSError, jvc_login.LoginError) as e:
                    x['error'] = str(e)
                finally:
                    if wire:
                        wire.close()
            x['mac'] = x['mac'] or jvcnet.mac_of(ip)
            self.seen[ip] = (x['model'], x['class'], x['mac'])
            x['name'] = (PRESETS.get((x['model'] or '')[-4:]) or {}).get('name')
        return out

    def know_class(self):
        if self.cls is None:
            self.cls = self.cfg.get('class') or self.jvc.find_class()
        if self.cls:
            self.jvc.use(self.cls)
        return self.cls

    def take(self, calibrating=False):
        """The projector's own mode and value remembered (for its picture
        mode), its dynamic control off."""
        if self.know_class() is None:
            raise RuntimeError('the projector knows neither laser dimming nor a dynamic aperture')
        if not calibrating and self.table() is None:
            raise RuntimeError('no light table yet: measure the light at each step (Projector page), or PUT /api/light/projector')
        cfg = self.conf()
        if cfg['range'] is None:
            raise RuntimeError('no range of device values: PUT /api/light/projector {"range": [lowest, highest]}')
        pm = self.jvc.picture_mode()
        ctl = LightController.from_config(self.cls, cfg, table=not calibrating, clock=self.clock)
        ctl.enable(self.jvc, calibrating=calibrating)
        owed = self.cfg.get('saved', {}).get(pm)      # from before a restart: that is the projector's own
        if owed:
            ctl.saved = (owed[0], owed[1])
        self.cfg.setdefault('saved', {})[pm] = list(ctl.saved)
        self.keep()
        self.ctl, self.pm, self.off_since, self.renew = ctl, pm, None, False
        self.asked, self.reported = (None, -1e9), (None, -1e9, False)
        self.log(f'light: taken in picture mode {pm} ({self.cls}, its own: mode {ctl.saved[0]}, value '
                 f'{ctl.saved[1]})', flush=True)

    def give_back(self, why):
        if not self.enabled:
            return
        ctl, self.ctl, self.hold_vals = self.ctl, None, None
        pm = self.jvc.picture_mode()
        if pm != self.pm:
            # that mode shows its own settings; the old one's stays owed
            self.note = f'{why}: picture mode is {pm}, not {self.pm}, whose setting is still owed'
        else:
            ctl.disable(self.jvc, why)
            self.note = ctl.note
            if 'not acknowledged' not in ctl.note:
                self.cfg.get('saved', {}).pop(pm, None)
                self.keep()
        self.log(f'light: given back: {self.note}', flush=True)

    def pay_owed(self):
        """A setting taken before a restart and never given back: put back
        when the projector is in that picture mode and the light is not wanted."""
        pm = self.jvc.picture_mode()
        owed = self.cfg.get('saved', {}).get(pm)
        if not owed or self.know_class() is None:
            return
        # the mode off first: a value is not taken while the dynamic control is on
        if self.jvc.write_mode('off') and self.jvc.write_value(owed[1]) and self.jvc.write_mode(owed[0]):
            self.cfg['saved'].pop(pm)
            self.keep()
            self.log(f'light: picture mode {pm} has its own setting again (mode {owed[0]}, value {owed[1]})',
                     flush=True)

    # -- what is wanted, and what is told ----------------------------------------
    def waiting(self):
        """While an acknowledgement is awaited: the next level is planned and
        told meanwhile, or it would come late by all of an iris's move."""
        if self.enabled:
            self.ask(self.light.view(self.settings()[0]))

    @staticmethod
    def wanted(v):
        return v['mode'] == 'on' and v['wanted'] is not None and v['wanted_age_s'] is not None and v['wanted_age_s'] < 3

    def ask(self, v):
        """Passes the newest wanted level (or the test's position) on, and
        reports the one applied, or announced."""
        ctl, now = self.ctl, self.clock()
        if self.hold_vals is not None:
            pos = v['hold']
            if pos is None or not 0 <= pos < len(self.hold_vals[0]):
                return
            what = ('hold', pos)
        elif self.wanted(v):
            what = (max(float(v['wanted']), 1e-6), bool(v.get('deep')))
        else:
            return
        if what != self.asked[0] or now - self.asked[1] >= self.KEEP_S:
            new = what != self.asked[0]
            self.asked = (what, now)
            ctl.lead_s = max(0, v.get('lead_ms') or 0) / 1000
            if what[0] == 'hold':
                ctl.hold(self.hold_vals[0][what[1]])
            else:
                due = v.get('due_ms') if new else None
                ctl.want(min(1.0, what[0]), what[1], None if not due else due / 1000)
        i = ctl.info()
        if what[0] == 'hold':
            if i['value'] == self.hold_vals[0][what[1]]:
                self.light.levels.report({'hold': what[1], 'positions': self.hold_vals[0], 'shares': self.hold_vals[1],
                                          'age_ms': min(i['applied_age_ms'] or 0, 5000)})
        elif i['applied'] is not None and (i['applied'] != self.reported[0] or i['planned'] != self.reported[2]
                                           or now - self.reported[1] >= self.REPORT_S):
            # (announced, then gone out: told again, with the moment it really went)
            self.reported = (i['applied'], now, i['planned'])
            body = {'applied': i['applied'], 'device': self.cls, 'planned': i['planned']}
            if i['applied_age_ms'] is not None:
                body['age_ms'] = i['applied_age_ms']
            self.light.set_applied(body, self.settings()[1])

    # -- one step ---------------------------------------------------------------
    def step(self):
        """Do what is due; the seconds to sleep before the next step."""
        try:
            return self._step()
        except (OSError, termios.error, jvc_login.LoginError) as e:
            self.drop(f'{self.port}: {e}')
        except (RuntimeError, ValueError) as e:
            self.note, self.retry = str(e), self.clock() + self.FIND_S
            if self.light.levels.hold is not None:
                self.light.levels.report({'error': self.note})
            if self.kind == 'network' and self.jvc and not self.enabled:
                self.release()                       # nothing to drive: others may have it
                self.net_at = self.retry
        return 1.0

    def look(self):
        """Is the projector on, and in the same picture mode? False: not on."""
        pw = self.jvc.power()
        if pw is None:
            self.drop('the projector answers no more')
            return False
        if pw != b'1':
            self.ctl = self.hold_vals = None         # its setting stays owed for that picture mode
            self.state, self.note = 'standby', 'the projector is not on'
            return False
        if self.state == 'standby':
            self.state, self.note = 'ready', ''
        self.settle = not self.enabled and bool(self.cfg.get('saved'))
        if self.enabled and self.jvc.picture_mode() != self.pm:
            self.log('light: the picture mode changed: taken again in the new one', flush=True)
            self.ctl = None                          # the old mode's setting stays owed
            self.take(calibrating=self.hold_vals is not None)
        return True

    def _step(self):
        due = self.ctl.due_in() if self.enabled else None
        if self.asks and (due is None or due > 5):
            self.answer_asks()
        now = self.clock()
        if self.net_changed:
            self.net_changed = False
            if self.jvc and self.kind == 'network':
                self.give_back('the network settings changed')
                self.release()
            self.login = self.found = None
            self.net_at = self.search_at = -1e9
            if self.jvc is None:
                self.state, self.note = 'none', ''
        if self.jvc is None:
            self.find(self.light.view(self.settings()[0]))
            if self.jvc is None:
                return self.FIND_S if self.cfg.get('network', 'off') == 'off' else 1.0
        due = self.ctl.due_in() if self.enabled else None
        if now - self.checked >= self.POWER_S and (due is None or due > self.QUIET_S):
            self.checked = now
            if not self.look():
                if self.jvc and self.kind == 'network':     # it is off: its connection is for others meanwhile
                    self.release()
                    self.state, self.net_at = 'standby', max(self.net_at, now + self.TAKE_AFTER_S)
                return self.POWER_S
        if self.state == 'standby' or now < self.retry:
            return 0.5
        v = self.light.view(self.settings()[0])
        if v['hold'] is not None:
            if self.hold_vals is None:
                self.give_back('light levels test')
                self.take(calibrating=True)
                self.hold_vals = projector_light.positions(self.conf()['range'], self.table())
                self.state = 'holding'
            return self.drive(v)
        if self.hold_vals is not None:           # the test over: its own table again
            self.give_back('light levels measured')
        new = v.get('table')
        if new and new.get('taken') is False:
            self.configure(dict({'table': [[p, s] for p, s in zip(new['positions'], new['shares'])]},
                                **{k: new[k] for k in ('fast_limit',) if new.get(k) is not None}))
            self.light.levels.report({'table': new['id']})
            self.log(f'light: the measured table kept: {self.cfg["table"]}', flush=True)
        if not self.wanted(v):
            if self.enabled:
                self.off_since = now if self.off_since is None else self.off_since
                if now - self.off_since >= self.GIVE_BACK_S:
                    self.give_back('light modulation stopped')
            elif self.settle:
                self.settle = False
                self.pay_owed()
            self.state = 'driving' if self.enabled else 'ready'
            if self.kind == 'network' and not self.enabled:
                self.release()
            return 0.25
        self.off_since = None
        if self.enabled and self.renew:
            self.give_back('a new configuration')
        if not self.enabled:
            self.take()
            self.note = ''
        self.state = 'driving'
        return self.drive(v)

    def drive(self, v):
        """The level asked for, and its command when it is due."""
        self.ask(v)
        if self.ctl.due():
            before = self.ctl.note
            self.ctl.tick(self.jvc)
            if self.ctl.note != before:
                self.log(f'light: {self.ctl.note}', flush=True)
                if self.hold_vals is not None:
                    raise RuntimeError(self.ctl.note)
            self.ask(v)
        due = self.ctl.due_in()
        return 0.02 if due is None else max(0.0, min(0.02, due))

    def run(self):
        while True:
            try:
                self.wake.wait(self.step())
                self.wake.clear()
            except Exception as e:           # keep going whatever happens
                self.log(f'light: {e!r}', flush=True)
                time.sleep(1)
