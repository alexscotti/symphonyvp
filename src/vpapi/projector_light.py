# SPDX-License-Identifier: GPL-2.0-or-later
"""Light modulation on a projector: the level the box asks for, sent to the
projector's laser or iris within its limits. The one set of rules for it: the
box's own controller (jvclight.py) uses this file, and so can any other (it
needs nothing but Python; Symphony has a copy of it).

The box asks for a light level as a share of full light (0..1) and makes the
picture for the share the projector actually reached (docs/api.md, LIGHT).
WHEN the light moves is the box's to say (vpd); this is HOW. Free of any
wire: the caller gives it an `io` with

    read_value() -> int        the device's light value (laser level, aperture)
    write_value(v, on_sent) -> bool   set it (True: acknowledged); calls
                               on_sent() when the command has gone out
    read_mode() -> str         the projector's own dynamic control (laser
                               dimming, dynamic aperture), e.g. "auto1"
    write_mode(name) -> bool   set it ("off" while the box drives)

Device values map to shares through a measured table, [[value, share], ...]
(share: light at that value over light at full). A wanted share is rounded UP
to the next device value: never less light than asked, and the picture is made
for the share applied anyway.

A command goes out at most every min_interval_s, and not before the projector
is done with the last one; it holds the target itself, or with max_step > 0 at
most that many units toward it; only the newest wanted level counts. It is
announced before it goes out (lead_s), or timed to a cut (want's due_s). The
watchdog gives control back (the projector's own mode and value) when no level
has been asked for watchdog_s: a box that stops never leaves the light low.
"""
import threading
import time

CLASSES = {
    # class: (value command, mode command, the mode that leaves the value alone)
    "iris": ("lens_aperture", "aperture", "off"),
    "laser": ("laser_value", "laser_mode", "off"),
}

# Starting points, to tune on the projector.
DEFAULTS = {
    # One command is one jump of the light, in ~50 ms however far, though the
    # projector takes ~0.25 s a unit to acknowledge it (unit_ms) and hears
    # nothing meanwhile (JVC RS500, filmed 2026-12-29): so the whole way in one.
    "iris": {"min_interval_s": 0.0, "max_step": 0, "watchdog_s": 15.0, "unit_ms": 250},
    "laser": {"min_interval_s": 0.1, "max_step": 0, "watchdog_s": 15.0, "unit_ms": None},   # 0: no step limit
}


def class_for_model(model):
    """The light class of a JVC model family (jvc_projector._get_modelfamily):
    the NZ / NP laser projectors drive their laser, the lamp ones (X, NX) their
    lens aperture. None: unknown."""
    m = (model or "").upper()
    if m.startswith(("NZ", "NP")):
        return "laser"
    if m.startswith(("X", "NX", "RS")):
        return "iris"
    return None


HOLD_MAX = 17        # a laser has more values than a test of each has time for


def positions(value_range, table=None):
    """The device values a test of the light at each step goes through, the
    most light first, and the present table's shares of them ([]: no table)."""
    lo, hi = sorted(int(v) for v in value_range)
    n = min(HOLD_MAX, hi - lo + 1)
    vals = [round(hi - i * (hi - lo) / (n - 1)) for i in range(n)]
    if table is None:
        return vals, []
    if table.share(lo) > table.share(hi):
        vals.reverse()
    return vals, [round(table.share(v), 4) for v in vals]


class Table:
    """Device value <-> share of full light, from measured points."""

    def __init__(self, points):
        try:
            pts = sorted((float(s), int(v)) for v, s in points)
        except TypeError:
            raise ValueError("a light table is [[device value, share of full light], ...]")
        if len(pts) < 2:
            raise ValueError("a light table needs at least two points")
        if any(not 0 < s <= 1 for s, _ in pts):
            raise ValueError("shares must be in (0, 1]")
        if any(b[0] <= a[0] for a, b in zip(pts, pts[1:])):
            raise ValueError("shares must differ")
        vals = [v for _, v in pts]
        if not (vals == sorted(vals) or vals == sorted(vals, reverse=True)) or len(set(vals)) != len(vals):
            raise ValueError("device values must rise or fall with the share")
        self.pts = pts
        lo, hi = min(vals), max(vals)
        self.values = list(range(lo, hi + 1))

    def share(self, value):
        """The share a device value gives (linear between calibration points)."""
        pts = self.pts
        for (s0, v0), (s1, v1) in zip(pts, pts[1:]):
            if min(v0, v1) <= value <= max(v0, v1):
                return s0 if v1 == v0 else s0 + (s1 - s0) * (value - v0) / (v1 - v0)
        return pts[0][0] if abs(value - pts[0][1]) < abs(value - pts[-1][1]) else pts[-1][0]

    def value_for(self, share):
        """The device value giving the least light at or above `share`."""
        ok = [v for v in self.values if self.share(v) >= share - 1e-9]
        if not ok:
            return self.pts[-1][1]
        return min(ok, key=lambda v: self.share(v))

    @property
    def lowest(self):
        return self.pts[0][0]


class LightController:
    def __init__(self, cls, table=None, min_interval_s=None, max_step=None, watchdog_s=None,
                 clock=time.monotonic, value_range=None, unit_ms=None, open_slack_ms=None,
                 fast_limit=None, deep_step=3, deep_open_ms=0):
        if cls not in CLASSES:
            raise ValueError(f"light class must be one of {sorted(CLASSES)}")
        d = DEFAULTS[cls]
        self.cls = cls
        self.value_cmd, self.mode_cmd, self.off_mode = CLASSES[cls]
        self.table = Table(table) if table else None
        self.min_interval_s = d["min_interval_s"] if min_interval_s is None else float(min_interval_s)
        self.max_step = d["max_step"] if max_step is None else int(max_step)
        self.watchdog_s = d["watchdog_s"] if watchdog_s is None else float(watchdog_s)
        self.clock = clock
        self.unit_ms = d["unit_ms"] if unit_ms is None else float(unit_ms)
        # Leaving full light the iris answers this much later than from anywhere
        # else (RS500: 95 ms, five of five, filmed 2026-12-29).
        self.open_slack_s = float(open_slack_ms or 0) / 1000
        # The RS500 has two irises. The second is seen to step at -12 and
        # -14, 0.21 s a unit after the command, so up to 3 s late (filmed
        # 2026-12-29; down to -11 nothing comes late). fast_limit: the last value that leaves it alone; past it
        # only for a black picture (want deep), in commands of deep_step: one
        # sent before the last is acknowledged (~0.23 s a unit) is not heard,
        # and the picture can come back any time. deep_open_ms: from past the
        # limit the light is back this much later.
        self.fast_limit = None if fast_limit is None else int(fast_limit)
        self.deep_step, self.deep_open_s = int(deep_step), float(deep_open_ms or 0) / 1000
        self.deep = False
        self.busy_s = 0.0            # how long the last command keeps the projector from another
        # The device values the projector takes ([lo, hi]): nothing outside is
        # ever sent (the RS540 drops the connection on an aperture below -15).
        self.value_range = tuple(sorted(int(v) for v in value_range)) if value_range else None
        if self.table and self.value_range and not all(
                self.value_range[0] <= v <= self.value_range[1] for v in self.table.values):
            raise ValueError(f"the table goes outside the range {list(self.value_range)}")
        self.enabled = False
        self.saved = None            # (mode, value) to put back
        self.current = None          # the device value last acknowledged
        self.target = None
        self.wanted = None
        self.last_sent = -1e9
        # The light moves when the command goes out; the acknowledgement can
        # come seconds later (RS500 PMLA: ~2.7 s, 2026-12-28). So a level
        # counts as applied from the send, and is taken back if refused.
        self.sending = None          # the value sent, not acknowledged yet
        self.taken_at = None         # when the command for the applied value went out
        # A command is announced before it goes out (info: its value, and an
        # age below 0), by as much as the processor asks for (lead_s): its
        # picture reaches the screen later than the light moves, so it must
        # start first (RS500: ~0.12 s, measured 2026-12-29).
        self.lead_s = 0.0
        self.due_at = None           # when the command wanted now should go out (a move for a cut), or None: at once
        self.plan = None             # (value, when to send it, slack s, busy s)
        self.lock = threading.Lock() # info and want come while a command waits for its acknowledgement
        self.ack_ms = None           # how long the last acknowledgement took
        self.last_want = -1e9
        self.note = ""

    # A controller's configuration: the keys that say how the projector behaves.
    # The projector's own figures belong there, never in this file.
    CONFIG = ("min_interval_s", "max_step", "watchdog_s", "unit_ms", "open_slack_ms", "fast_limit", "deep_step",
              "deep_open_ms")

    @classmethod
    def from_config(cls, light_class, cfg, table=True, clock=time.monotonic):
        """The controller a configuration describes: {"table", "range"} and
        CONFIG's keys, each optional. table False: for hold() only."""
        kw = {k: cfg[k] for k in cls.CONFIG if cfg.get(k) is not None}
        return cls(light_class, cfg.get("table") if table else None, value_range=cfg.get("range"), clock=clock, **kw)

    # -- control ---------------------------------------------------------------
    def enable(self, io, calibrating=False):
        """Take the light: remember the projector's own mode and value, switch
        its dynamic control off. calibrating: without a table, for hold() only
        (measuring the table)."""
        if self.table is None and not calibrating:
            raise RuntimeError("no light table: measure the light at each step first")
        if self.enabled:
            return
        # The mode off first: a JVC does not answer a read of the value while
        # its own dynamic control is on (RS500 PMLA, 2026-12-28).
        mode = io.read_mode()
        if not io.write_mode(self.off_mode):
            raise RuntimeError(f"{self.mode_cmd} {self.off_mode} not acknowledged")
        try:
            value = io.read_value()
        except Exception:
            io.write_mode(mode)
            raise
        self.saved, self.current, self.target = (mode, value), value, value
        self.enabled, self.last_want, self.note = True, self.clock(), ""

    def disable(self, io, why=""):
        """Give the light back: the saved value, then the saved mode (the
        projector's Auto modes start from the manual value)."""
        if not self.enabled:
            return
        mode, value = self.saved
        self.enabled, self.plan = False, None
        ok_v = io.write_value(value, lambda: None)
        ok_m = io.write_mode(mode)
        self.current = value if ok_v else self.current
        self.note = why + ("" if ok_v and ok_m else " (restore not acknowledged)")

    def hold(self, value):
        """Calibration: drive the device to this exact value (same rate limits
        and watchdog: send it again to keep holding)."""
        if not self.enabled:
            raise RuntimeError("light control is off")
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("value: a device value (int)")
        if self.value_range and not self.value_range[0] <= value <= self.value_range[1]:
            raise ValueError(f"value {value} is outside the range {list(self.value_range)}")
        with self.lock:              # tick() reads these from another thread
            self.wanted = self.due_at = None
            self.target = value
            self.last_want = self.clock()
            if not self.lead_s:
                self.plan = None     # nobody was told of it
        self.next_command()

    def past_limit(self, value):
        """Does this value bring in the second iris? (The limit is on the full light's side.)"""
        if self.fast_limit is None or self.table is None:
            return False
        full = self.table.pts[-1][1]
        return abs(value - full) > abs(self.fast_limit - full)

    def want(self, share, deep=False, due_s=None):
        """The processor's newest wanted share; sent by tick() within the limits."""
        if not self.enabled:
            raise RuntimeError("light control is off")
        if self.table is None:
            raise RuntimeError("no light table: calibrating, hold() only")
        share = float(share)
        if not 0 < share <= 1:
            raise ValueError("share must be in (0, 1]")
        target = self.table.value_for(share)
        if not deep and self.past_limit(target):
            target = self.fast_limit
        with self.lock:              # tick() reads these from another thread
            self.wanted, self.deep = share, bool(deep)
            self.due_at = None if due_s is None else self.clock() + due_s
            self.target = target
            self.last_want = self.clock()
            if not self.lead_s:
                self.plan = None     # nobody was told of it
        self.next_command()

    def next_command(self):
        """Plans the next command toward the target, when none is planned."""
        with self.lock:
            sending = self.sending
            base = self.current if sending is None else sending
            if not self.enabled or self.plan or self.target == base:
                return
            step = self.target - base
            most = self.deep_step if self.deep else self.max_step
            if most and abs(step) > most:
                step = most if step > 0 else -most
            value, now = base + step, self.clock()
            at = max(now + self.lead_s, self.last_sent + self.min_interval_s)
            if sending is not None:      # after the one under way is acknowledged, as far as can be told
                at = max(at, self.last_sent + self.busy_s + 0.3)
            full = self.table.pts[-1][1] if self.table else self.value_range[1] if self.value_range else None
            slack = self.open_slack_s if base == full else \
                self.deep_open_s if self.past_limit(base) and not self.past_limit(value) else 0.0
            if self.due_at is not None:  # with the cut: a light slow to start goes out sooner
                at = max(at, self.due_at - slack)
            self.plan = (value, at, slack,
                         abs(step) * (self.unit_ms or 0) / 1000)

    def due_in(self):
        """Seconds to the planned command, or None."""
        plan = self.plan
        return None if plan is None else plan[1] - self.clock()

    def due(self):
        """True when tick() has something to do now (the driver takes the wire
        only then)."""
        now = self.clock()
        if not self.enabled:
            return False
        if now - self.last_want > self.watchdog_s:
            return True
        self.next_command()
        plan = self.plan                 # want() may take it away meanwhile
        return plan is not None and now >= plan[1]

    def tick(self, io):
        """One step: the watchdog, or one command toward the target."""
        now = self.clock()
        if not self.enabled:
            return
        if now - self.last_want > self.watchdog_s:
            self.disable(io, f"watchdog: no level asked for {self.watchdog_s:g} s")
            return
        self.next_command()
        plan = self.plan                 # want() may take it away meanwhile
        if plan is None or now < plan[1]:
            return
        value, _, slack, busy = plan
        self.last_sent = now

        def on_sent():
            with self.lock:
                self.last_sent = self.clock()
                self.taken_at, self.busy_s = self.last_sent + slack, busy
                self.sending, self.plan = value, None

        ok = False
        try:
            ok = io.write_value(value, on_sent)
        finally:
            with self.lock:
                sent, self.sending = self.sending, None
                if ok:
                    self.current = value
                    if sent is None:         # an io that never said so
                        self.plan = None
                else:
                    self.plan = None         # and one planned to follow it
        if ok:
            if sent is not None:
                self.ack_ms = round((self.clock() - self.last_sent) * 1000)
        else:
            self.taken_at = self.clock()     # the applied level is the old one again, from now
            # Not taken: give that target up rather than retry it (each
            # unacknowledged JVC command holds the wire for ~36 s).
            self.note = f"{self.value_cmd} {value} not acknowledged: target dropped"
            self.target = self.current

    # -- state -----------------------------------------------------------------
    def info(self):
        self.next_command()
        with self.lock:
            t, plan, taken = self.table, self.plan, self.taken_at
            value = self.current if self.sending is None else self.sending
            if plan:                         # announced: counted from when it will go out
                value, taken = plan[0], plan[1] + plan[2]
        return {
            "class": self.cls, "enabled": self.enabled, "calibrated": t is not None,
            "wanted": self.wanted,
            "applied": round(t.share(value), 4) if t and value is not None else None,
            "applied_age_ms": round((self.clock() - taken) * 1000) if taken is not None else None,
            "ack_ms": self.ack_ms,
            # announced, not gone out yet: when it has, the same level is told
            # again with the moment it really went
            "planned": plan is not None,
            "value": value, "target": self.target, "deep": self.deep, "fast_limit": self.fast_limit,
            "pending": self.enabled and self.target != self.current,
            "lowest": t.lowest if t else None,
            "min_interval_s": self.min_interval_s, "max_step": self.max_step,
            "watchdog_s": self.watchdog_s, "range": list(self.value_range) if self.value_range else None,
            "note": self.note,
        }
