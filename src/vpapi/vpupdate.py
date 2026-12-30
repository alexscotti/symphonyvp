#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpupdate - install SymphonyVP updates into the Cube's A/B slots.

An update file (symphonyvp-cube-<version>.vpupdate, made by image/build) is an
uncompressed tar of:

  MANIFEST      PRODUCT=symphonyvp-cube, VERSION=..., the kernel/SYSTEM md5s
  SHA256SUMS    "<sha256>  <name>" for every other member
  kernel.img, SYSTEM          the slot (the boot partition, /flash)
  vp.tar                      the processor (/storage/.vp)
  symphony.tar  (optional)    an extension layer (/storage/.symphony): services
                              an integrator adds (image/build --symphony-tar)
  oemsplash-1080.png (optional) the start-up picture, put on /flash (shared)
  dtb.img       (optional)    must equal the installed one (a device tree change
                              is a tools/vpdeploy --dtb job: both slots boot it)

A slot is kernel_<S>.img + SYSTEM_<S> + SLOT_<S>.manifest + LAYERS_<S>.tar on
/flash. LAYERS holds the .vp and .symphony that go with that kernel (tonemap.ko
is built for it), so going back to a slot puts its own layers back in /storage.

Installing writes the slot that is not running (the running one is never
touched), puts the update's layers in /storage, points slot.ini at the new slot,
marks it on trial (/flash/trial.ini) and reboots. On the next boot `check`
(symphonyvp-update-check.service) waits for the box to be healthy on the new
version (vpapi answering with it, the input service running): then the slot is
kept; else slot.ini goes back to the previous slot, its layers are restored and
the box reboots into it. A kernel that does not boot at all never reaches
`check`: then put the boot stick in a computer and set slot.ini to the other
slot (vpslot=A or vpslot=B).

A slot whose version failed its trial is remembered (SLOT_<S>.failed, until
an install writes the slot again): going back to it starts it on trial again.

  vpupdate.py sync     at boot, first: /storage's layers match the running slot
  vpupdate.py check    at boot, last: keep a slot on trial, or go back
  vpupdate.py status
  vpupdate.py snapshot <A|B>   /storage's software becomes that slot's LAYERS
                               (tools/vpdeploy, which writes /storage itself)
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request

PRODUCT = 'symphonyvp-cube'
MEMBERS = {'MANIFEST', 'SHA256SUMS', 'kernel.img', 'SYSTEM', 'vp.tar', 'symphony.tar', 'dtb.img',
           'oemsplash-1080.png'}
REQUIRED = {'MANIFEST', 'SHA256SUMS', 'kernel.img', 'SYSTEM', 'vp.tar'}
LAYERS = ('.vp', '.symphony')
CHUNK = 1 << 20
SYNC_EVERY = 8 << 20     # written data is put on the stick this often (a slow stick never has much waiting)
TRIAL_S = 330            # check's own limit (the unit's TimeoutStartSec=300) and a little
MARGIN = 32 << 20        # space left over after an update's files
HEALTH_SAMPLES = 7       # healthy(): this many good samples in a row (30 s at its 5 s step)


class UpdateError(Exception):
    pass


def tree_size(path):
    n = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                n += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return n


def read_back(path):
    """The sha256 of `path` as the disk holds it: the file's pages are dropped
    from the cache first (it was fsynced, so they are clean), or the read
    would only return what was just written from memory. Where the system
    has no posix_fadvise (a test host) the read is the cache's."""
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        if hasattr(os, 'posix_fadvise'):
            try:
                os.posix_fadvise(fh.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError:
                pass
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class _Paced:
    """A file written through, with the sha256 of what went in, and put on the
    disk every SYNC_EVERY bytes: a whole SYSTEM left to one fsync is minutes of
    waiting writes on a slow stick."""

    def __init__(self, fh):
        self.fh, self.sha, self.waiting = fh, hashlib.sha256(), 0

    def write(self, data):
        self.sha.update(data)
        n = self.fh.write(data)
        self.waiting += len(data)
        if self.waiting >= SYNC_EVERY:
            self.sync()
        return n

    def sync(self):
        self.fh.flush()
        os.fsync(self.fh.fileno())
        self.waiting = 0


def tar_verified(dest, root, names):
    """`dest`: a tar of the directories `names` of `root` that are there,
    written beside it, read back from the disk and only then put in place."""
    tmp = dest + '.tmp'
    with open(tmp, 'wb') as fh:
        out = _Paced(fh)
        with tarfile.open(fileobj=out, mode='w|') as t:
            for name in names:
                p = os.path.join(root, name)
                if os.path.isdir(p):
                    t.add(p, arcname=name)
        out.sync()
    if read_back(tmp) != out.sha.hexdigest():
        os.remove(tmp)
        raise UpdateError(f'{os.path.basename(dest)} did not read back as written: the boot stick may be failing')
    os.replace(tmp, dest)


def parse_kv(text):
    out = {}
    for line in text.splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            k, v = line.split('=', 1)
            out[k.strip()] = v.strip()
    return out


class Box:
    """The paths and actions of a box; tests give temporary ones."""

    def __init__(self, flash='/flash', storage='/storage', cmdline='/proc/cmdline',
                 remount=True, reboot=None, api='http://127.0.0.1/api/info',
                 hung_panic='/proc/sys/kernel/hung_task_panic'):
        self.flash, self.storage, self.cmdline, self.api = flash, storage, cmdline, api
        self.remount = remount
        self.hung_panic = hung_panic
        self.reboot = reboot or (lambda: subprocess.run(['systemctl', 'reboot'], check=False))
        self.stage = os.path.join(storage, '.update')
        self.result_path = os.path.join(storage, 'symphonyvp', 'update.json')

    # -- facts -------------------------------------------------------------------
    def running_slot(self):
        try:
            with open(self.cmdline, 'rb') as f:          # the Cube's holds non-UTF-8 bytes
                for a in f.read().decode('ascii', 'replace').split():
                    if a.startswith('SYSTEM_IMAGE=') and a[-2:] in ('_A', '_B'):
                        return a[-1]
        except OSError:
            pass
        return None

    def other(self, slot):
        return 'B' if slot == 'A' else 'A'

    def f(self, name):
        return os.path.join(self.flash, name)

    def manifest(self, slot):
        try:
            with open(self.f(f'SLOT_{slot}.manifest')) as fh:
                return parse_kv(fh.read())
        except OSError:
            return None

    def next_slot(self):
        try:
            with open(self.f('slot.ini')) as fh:
                v = parse_kv(fh.read()).get('vpslot')
            return v if v in ('A', 'B') else 'A'
        except OSError:
            return 'A'

    def trial(self):
        """{trial, previous, version} of a slot on trial, or None. The file's
        keys carry a vp prefix: the bootloader imports them into its environment."""
        try:
            with open(self.f('trial.ini')) as fh:
                kv = parse_kv(fh.read())
        except OSError:
            return None
        return {'trial': kv.get('vptrial'), 'previous': kv.get('vpprevious'), 'version': kv.get('vpversion')}

    def boot_arg(self, name):
        try:
            with open(self.cmdline, 'rb') as f:
                for a in f.read().decode('ascii', 'replace').split():
                    if a.startswith(name + '='):
                        return a.split('=', 1)[1]
        except OSError:
            pass
        return None

    def layers_version(self):
        try:
            with open(os.path.join(self.storage, '.layers-version')) as fh:
                return fh.read().strip()
        except OSError:
            return None

    def uptime(self):
        try:
            with open('/proc/uptime') as fh:
                return float(fh.read().split()[0])
        except (OSError, ValueError, IndexError):
            return 1e9

    def on_trial(self):
        """Is the running slot still being checked (vpupdate check, at most
        TRIAL_S after the start)? Its fallback slot must not be written then."""
        tr = self.trial()
        return bool(tr and tr.get('trial') == self.running_slot() and self.uptime() < TRIAL_S)

    def failed(self, slot):
        """Did this slot's version fail its trial (SLOT_<slot>.failed, written
        when it did; an install into the slot removes it)? Also true when the
        last result recorded is that failure (a box from before the file)."""
        r = self.last_result() or {}
        return os.path.exists(self.f(f'SLOT_{slot}.failed')) or (r.get('result') == 'failed' and r.get('slot') == slot)

    def mark_failed(self, slot, version):
        if slot in ('A', 'B'):
            self.write_text(self.f(f'SLOT_{slot}.failed'), f'VERSION={version}\n')

    def last_result(self):
        try:
            with open(self.result_path) as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def status(self):
        run = self.running_slot()
        slots = {}
        for s in ('A', 'B'):
            m = self.manifest(s)
            slots[s] = {'version': m.get('VERSION') if m else None,
                        'kernel': m.get('KERNEL') if m else None,
                        'layers': os.path.exists(self.f(f'LAYERS_{s}.tar')),
                        'running': s == run, 'next': s == self.next_slot()}
        return {'running_slot': run, 'next_slot': self.next_slot(), 'slots': slots,
                'trial': self.trial(), 'last_result': self.last_result()}

    # -- writing -------------------------------------------------------------------
    def flash_rw(self, rw):
        if self.remount:
            subprocess.run(['mount', '-o', 'remount,' + ('rw' if rw else 'ro'), self.flash], check=True)

    def hold_hung_panic(self):
        """Stop the kernel panicking on a task blocked for 60 s
        (symphonyvp-watchdog sets that): a slow stick blocks the kernel's
        writeback that long during an update, and the restart cuts the update
        off. The hardware watchdog stays on. True if it was on (the caller then
        gives it back with release_hung_panic)."""
        try:
            with open(self.hung_panic) as fh:
                if fh.read().strip() != '1':
                    return False
            with open(self.hung_panic, 'w') as fh:
                fh.write('0\n')
            return True
        except OSError as e:
            print(f'vpupdate: the hung task panic could not be held: {e}', flush=True)
            return False

    def release_hung_panic(self):
        try:
            with open(self.hung_panic, 'w') as fh:
                fh.write('1\n')
        except OSError as e:
            print(f'vpupdate: the hung task panic could not be put back: {e}', flush=True)

    def write_text(self, path, text):
        with open(path + '.tmp', 'w') as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(path + '.tmp', path)

    def set_next(self, slot):
        self.write_text(self.f('slot.ini'), f'vpslot={slot}\n')

    def record(self, **kw):
        os.makedirs(os.path.dirname(self.result_path), exist_ok=True)
        self.write_text(self.result_path, json.dumps(dict(kw, time=int(time.time()))))

    def snapshot_layers(self, dest):
        """A tar of /storage's layers now (for a slot installed before LAYERS existed)."""
        tar_verified(dest, self.storage, LAYERS)

    def apply_layers(self, tar_path, version):
        """Put a slot's layers in /storage (whole directories swapped) and
        install their units. Running processes keep the files they have open."""
        new = os.path.join(self.storage, '.layers-new')
        shutil.rmtree(new, ignore_errors=True)
        for name in LAYERS:                # the copies before the last change: their space is needed now
            shutil.rmtree(os.path.join(self.storage, name + '.old'), ignore_errors=True)
        os.makedirs(new)
        with tarfile.open(tar_path) as t:
            for m in t.getmembers():
                top = m.name.split('/', 1)[0]
                if top not in LAYERS or m.name.startswith('/') or '..' in m.name.split('/'):
                    raise UpdateError(f'unexpected entry {m.name} in the layers')
            t.extractall(new)
        # From here /storage is neither version: say so, so that a start in
        # between (a power cut) puts the running slot's layers back (sync).
        self.write_text(os.path.join(self.storage, '.layers-version'), 'changing\n')
        for name in LAYERS:
            src = os.path.join(new, name)
            if not os.path.isdir(src):
                continue
            dst, old = os.path.join(self.storage, name), os.path.join(self.storage, name + '.old')
            shutil.rmtree(old, ignore_errors=True)
            if os.path.exists(dst):
                os.rename(dst, old)
            os.rename(src, dst)
        shutil.rmtree(new, ignore_errors=True)
        self.install_units()
        self.write_text(os.path.join(self.storage, '.layers-version'), version + '\n')

    def install_units(self):
        sysd = os.path.join(self.storage, '.config', 'system.d')
        wants = os.path.join(sysd, 'multi-user.target.wants')
        os.makedirs(wants, exist_ok=True)
        units = os.path.join(self.storage, '.vp', 'units')
        for u in sorted(os.listdir(units)) if os.path.isdir(units) else []:
            if u.endswith('.service'):
                shutil.copy(os.path.join(units, u), os.path.join(sysd, u))
                link = os.path.join(wants, u)
                if not os.path.lexists(link):
                    os.symlink('../' + u, link)
        kodi = os.path.join(sysd, 'kodi.service')
        if not os.path.lexists(kodi):
            os.symlink('/dev/null', kodi)
        iu = os.path.join(self.storage, '.symphony', 'current', 'bin', 'install-units')
        if os.path.exists(iu):
            subprocess.run(['bash', iu, self.storage], check=False, stdout=subprocess.DEVNULL)


# ---- the update file --------------------------------------------------------------

def read_update(path):
    """Check an update file; answer (manifest, {member: TarInfo}). Every member's
    sha256 is checked against SHA256SUMS."""
    try:
        t = tarfile.open(path)
    except (tarfile.TarError, OSError):
        raise UpdateError('not an update file (choose the .vpupdate file of a SymphonyVP version)')
    with t:
        members = {}
        for m in t.getmembers():
            if m.name not in MEMBERS or not m.isfile():
                raise UpdateError(f'not an update file (it has {m.name!r})')
            members[m.name] = m
        missing = REQUIRED - set(members)
        if missing:
            raise UpdateError(f"not a complete update file (no {', '.join(sorted(missing))})")
        man = parse_kv(t.extractfile(members['MANIFEST']).read().decode('utf-8', 'replace'))
        if man.get('PRODUCT') != PRODUCT:
            raise UpdateError(f"this update is for {man.get('PRODUCT') or 'an unknown product'}, not a {PRODUCT}")
        if not man.get('VERSION'):
            raise UpdateError('the update has no version')
        sums = {}
        for line in t.extractfile(members['SHA256SUMS']).read().decode().splitlines():
            if line.strip():
                h, name = line.split(None, 1)
                sums[name.lstrip('*').strip()] = h.lower()
        for name, m in members.items():
            if name in ('SHA256SUMS',):
                continue
            if name not in sums:
                raise UpdateError(f'{name} has no checksum in the update')
            h = hashlib.sha256()
            src = t.extractfile(m)
            while True:
                b = src.read(CHUNK)
                if not b:
                    break
                h.update(b)
            if h.hexdigest() != sums[name]:
                raise UpdateError(f'{name} is damaged (checksum mismatch): download the update again')
        return man, members


class Updater:
    """One update at a time; vpapi serves its progress."""

    def __init__(self, box=None):
        self.box = box or Box()
        self.lock = threading.Lock()
        self.held = False        # the hung task panic is off, to be put back with the lock
        self.state = {'phase': 'idle', 'message': '', 'version': None, 'received': 0, 'total': 0}

    def set(self, **kw):
        self.state = dict(self.state, **kw)

    def busy(self):
        return self.state['phase'] not in ('idle', 'failed', 'done')

    def take(self):
        """The lock, and with it no hung task panic; False if an update has it."""
        if not self.lock.acquire(blocking=False):
            return False
        self.held = self.box.hold_hung_panic()
        return True

    def give(self):
        if self.held:
            self.held = False
            self.box.release_hung_panic()
        self.lock.release()

    def begin(self, length):
        """Take the lock for an upload of `length` bytes, or say why not; nothing
        is read. The lock is held until install() ends (or receive() fails)."""
        if not self.take():
            raise UpdateError('an update is already in progress')
        try:
            if self.box.on_trial():
                raise UpdateError('the version just installed is still being checked (an update is in progress): '
                                  'try again in a few minutes')
            shutil.rmtree(self.box.stage, ignore_errors=True)     # what a stopped upload left
            os.makedirs(self.box.stage, exist_ok=True)
            free = shutil.disk_usage(self.box.stage).free
            if length + MARGIN > free:
                raise UpdateError(f'not enough space on the box for the update ({free >> 20} MB free, '
                                  f'{(length + MARGIN) >> 20} MB needed)')
        except BaseException as e:
            self.set(phase='failed', message=str(e))
            self.give()
            raise

    def abandon(self, why):
        self.set(phase='failed', message=why)
        self.give()

    def receive(self, stream, length, begun=False):
        """Store an upload (length bytes from stream) in /storage/.update, under
        begin()'s lock (taken here unless the caller has)."""
        if not begun:
            self.begin(length)
        try:
            path = os.path.join(self.box.stage, 'upload.vpupdate')
            self.set(phase='receiving', message='Receiving the update', received=0, total=length, version=None)
            got = 0
            with open(path, 'wb') as fh:
                out = _Paced(fh)
                while got < length:
                    b = stream.read(min(CHUNK, length - got))
                    if not b:
                        raise UpdateError('the upload stopped before the end')
                    out.write(b)
                    got += len(b)
                    self.state['received'] = got
                out.sync()
            return path
        except BaseException as e:
            self.set(phase='failed', message=str(e))
            self.give()
            raise

    def install(self, path, reboot=True):
        """Check and install an update received by receive() (which took the
        lock); runs in its own thread from vpapi."""
        b = self.box
        try:
            self.set(phase='checking', message='Checking the update')
            man, members = read_update(path)
            ver = man['VERSION']
            self.set(version=ver)
            run = b.running_slot()
            if run is None:
                raise UpdateError('the box is not running from an A/B slot')
            o = b.other(run)
            if b.on_trial():
                raise UpdateError('the version just installed is still being checked: try again in a few minutes')
            if 'dtb.img' in members:
                with tarfile.open(path) as t, open(b.f('dtb.img'), 'rb') as cur:
                    if t.extractfile(members['dtb.img']).read() != cur.read():
                        raise UpdateError('this update changes the device tree: install it with tools/vpdeploy --dtb')
            self.set(phase='writing', message=f'Writing version {ver} to slot {o}')
            b.flash_rw(True)
            try:
                if not os.path.exists(b.f(f'LAYERS_{run}.tar')):
                    # the running slot predates per-slot layers: keep what runs now with it
                    b.snapshot_layers(b.f(f'LAYERS_{run}.tar'))
                # Nothing may send the next start to the other slot while it is taken
                # apart (a power cut would start half of it): slot.ini names the running
                # slot, and a trial that check never settled (it names the running slot,
                # long after the start, and a start from power-on then goes to the
                # other one) is closed. In this order: slot.ini first.
                if b.next_slot() != run:
                    b.set_next(run)
                    os.sync()
                if os.path.exists(b.f('trial.ini')):
                    os.remove(b.f('trial.ini'))
                    os.sync()
                for n in (f'kernel_{o}.img', f'SYSTEM_{o}', f'SLOT_{o}.manifest', f'LAYERS_{o}.tar', f'SLOT_{o}.failed'):
                    for leftover in (n, n + '.vpnew', n + '.tmp'):
                        if os.path.exists(b.f(leftover)):
                            os.remove(b.f(leftover))
                # the layers once unpacked (first to make the slot's tar, then again for /storage)
                unpacked = members['vp.tar'].size + (members['symphony.tar'].size if 'symphony.tar' in members
                                                     else tree_size(os.path.join(b.storage, '.symphony')))
                for where, need in ((b.flash, members['kernel.img'].size + members['SYSTEM'].size + unpacked + MARGIN),
                                    (b.storage, unpacked + MARGIN)):
                    free = shutil.disk_usage(where).free
                    if need > free:
                        raise UpdateError(f'not enough space on {where} ({free >> 20} MB free, {need >> 20} MB needed)')
                with tarfile.open(path) as t:
                    for name, dest in (('kernel.img', f'kernel_{o}.img'), ('SYSTEM', f'SYSTEM_{o}')):
                        self.copy_verified(t, members[name], b.f(dest))
                    layers = self.layers_tar(t, members, b.f(f'LAYERS_{o}.tar'))
                with tarfile.open(path) as t:
                    b.write_text(b.f(f'SLOT_{o}.manifest'), t.extractfile(members['MANIFEST']).read().decode())
                    if 'oemsplash-1080.png' in members:      # the start-up picture (both slots show it)
                        self.copy_verified(t, members['oemsplash-1080.png'], b.f('oemsplash-1080.png'))
                os.sync()
            finally:
                b.flash_rw(False)
            # /storage's layers before the switch: the step most likely to fail (space) can
            # then fail with the box still set to start what it runs.
            self.set(phase='writing', message='Installing the processor software')
            try:
                b.apply_layers(layers, ver)
            except Exception:
                self.restore_layers(run)
                raise
            b.flash_rw(True)
            try:
                b.write_text(b.f('trial.ini'), f'vptrial={o}\nvpprevious={run}\nvpversion={ver}\n')
                b.set_next(o)                         # the switch: everything else is in place
                os.sync()
            finally:
                b.flash_rw(False)
            b.record(result='installed', version=ver, slot=o, message=f'Version {ver} installed in slot {o}; on trial until it starts')
            shutil.rmtree(b.stage, ignore_errors=True)
            self.set(phase='rebooting', message=f'Restarting into version {ver}')
            if reboot:
                threading.Timer(2.0, b.reboot).start()
        except Exception as e:
            self.set(phase='failed', message=str(e))
            shutil.rmtree(b.stage, ignore_errors=True)
            raise
        finally:
            self.give()

    def restore_layers(self, slot):
        """After a failed change of /storage's layers: the running slot's again
        (best effort; sync does it at the next start otherwise)."""
        b = self.box
        try:
            m = b.manifest(slot) or {}
            if os.path.exists(b.f(f'LAYERS_{slot}.tar')):
                b.apply_layers(b.f(f'LAYERS_{slot}.tar'), m.get('VERSION', ''))
        except Exception as e:
            print(f'vpupdate: the running slot\'s layers could not be put back now: {e}', flush=True)

    def copy_verified(self, t, member, dest):
        src = t.extractfile(member)
        tmp = dest + '.vpnew'
        with open(tmp, 'wb') as fh:
            out = _Paced(fh)
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                out.write(chunk)
            out.sync()
        # read back what the stick now holds
        if read_back(tmp) != out.sha.hexdigest():
            os.remove(tmp)
            raise UpdateError(f'{os.path.basename(dest)} did not read back as written: the boot stick may be failing')
        os.replace(tmp, dest)

    def layers_tar(self, t, members, dest):
        """LAYERS_<slot>.tar: the update's .vp, and its .symphony or else the
        one installed now."""
        work = os.path.join(self.box.stage, 'layers')
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work)
        for name, layer in (('vp.tar', '.vp'), ('symphony.tar', '.symphony')):
            if name in members:
                inner = tarfile.open(fileobj=t.extractfile(members[name]))
                for m in inner.getmembers():
                    if m.name.split('/', 1)[0] != layer:
                        raise UpdateError(f'{name} holds {m.name}, not {layer}')
                    if m.name.startswith('/') or '..' in m.name.split('/'):
                        raise UpdateError(f'{name}: unsafe path {m.name}')
                inner.extractall(work)
        if not os.path.isdir(os.path.join(work, '.symphony')):
            cur = os.path.join(self.box.storage, '.symphony')
            if os.path.isdir(cur):
                shutil.copytree(cur, os.path.join(work, '.symphony'), symlinks=True)
        tar_verified(dest, work, LAYERS)
        shutil.rmtree(work, ignore_errors=True)
        return dest

    def go_back(self, reboot=True):
        """Start the other slot's version (kept, not on trial) and restart."""
        b = self.box
        if not self.take():
            raise UpdateError('an update is in progress')
        try:
            run = b.running_slot()
            if run is None:
                raise UpdateError('the box is not running from an A/B slot')
            o = b.other(run)
            m = b.manifest(o)
            if not m or not os.path.exists(b.f(f'kernel_{o}.img')):
                raise UpdateError(f'slot {o} holds no version')
            if not os.path.exists(b.f(f'LAYERS_{o}.tar')):
                raise UpdateError(f'slot {o} predates per-slot software; go back with tools/vpdeploy goback')
            if not os.path.exists(b.f(f'LAYERS_{run}.tar')):
                b.flash_rw(True)
                try:
                    b.snapshot_layers(b.f(f'LAYERS_{run}.tar'))
                    os.sync()
                finally:
                    b.flash_rw(False)
            try:
                b.apply_layers(b.f(f'LAYERS_{o}.tar'), m.get('VERSION', ''))
            except Exception as e:
                self.restore_layers(run)
                raise UpdateError(f'could not go back to slot {o}: {e}')
            # A slot whose version failed its trial is started on trial again, so a
            # start that fails still comes back here (cfgload starts vpprevious, check
            # goes back). The version is the one vpapi will answer with: the layers'.
            tr = b.trial()
            guard = b.failed(o) and not (tr and tr.get('trial') == o)
            try:
                with open(os.path.join(b.storage, '.vp', 'VERSION')) as fh:
                    lv = fh.read().strip()
            except OSError:
                lv = ''
            b.flash_rw(True)
            try:
                if tr and tr.get('trial') == o:
                    pass                              # just installed, its restart pending: its trial stays
                elif guard and lv:
                    b.write_text(b.f('trial.ini'), f'vptrial={o}\nvpprevious={run}\nvpversion={lv}\n')
                elif os.path.exists(b.f('trial.ini')):
                    os.remove(b.f('trial.ini'))
                b.set_next(o)                         # the switch, last
                os.sync()
            finally:
                b.flash_rw(False)
            b.record(result='went_back', version=m.get('VERSION'), slot=o, message=f"Went back to version {m.get('VERSION')} (slot {o})")
            self.set(phase='rebooting', message=f"Restarting into version {m.get('VERSION')}", version=m.get('VERSION'))
            if reboot:
                threading.Timer(2.0, b.reboot).start()
        finally:
            self.give()


# ---- boot ----------------------------------------------------------------------------

def settle_failed_trial(box):
    """A slot on trial that is not the one running did not come up: the
    bootloader started the previous slot (a panic, a power cut) or could not
    load it. Point slot.ini at the running slot and close the trial, before
    anything restarts the box (a normal restart would start the trial again)."""
    tr = box.trial()
    run = box.running_slot()
    if not tr or not run or tr.get('trial') == run:
        return None
    ver = tr.get('version') or ''
    why = {'kernel_panic': 'its kernel stopped with a panic',
           'cold_boot': 'the box was switched off and on before it had started',
           'watchdog_reboot': 'the watchdog restarted the box'}.get(box.boot_arg('vp_reboot_mode') or '', 'it did not start')
    box.flash_rw(True)
    try:
        box.set_next(run)
        box.mark_failed(tr.get('trial'), ver)
        os.remove(box.f('trial.ini'))
        os.sync()
    finally:
        box.flash_rw(False)
    box.record(result='failed', version=ver, slot=tr.get('trial'),
               message=f'Version {ver} did not come up ({why}); the box went back to slot {run}')
    return f'{ver} did not boot ({why}); running {run}'


def sync(box):
    """At boot, before the processor: /storage's layers are the running slot's.
    They differ only when the box came up in a slot nobody prepared for (a
    fallback, a hand-edited slot.ini): then they are put back and the box
    restarts once (units are already loaded for this boot)."""
    settled = settle_failed_trial(box)
    run = box.running_slot()
    m = box.manifest(run) if run else None
    lay = box.f(f'LAYERS_{run}.tar') if run else None
    if settled:
        print('vpupdate:', settled, flush=True)
    if not m or not lay or not os.path.exists(lay):
        return 'nothing to do (no per-slot layers for this slot)'
    want = m.get('VERSION', '')
    if box.layers_version() == want:
        return f'layers match {want}'
    box.apply_layers(lay, want)
    if not settled:                     # a failed trial's message says more
        box.record(result='layers_restored', version=want, slot=run,
                   message=f'Slot {run} started with another version\'s software; {want}\'s was put back')
    box.reboot()
    return f'layers of {want} restored; restarting'


def health_sample(box):
    """(vpapi's version, the input service's state, how often systemd has
    restarted the two services); raises while vpapi does not answer."""
    with urllib.request.urlopen(box.api, timeout=5) as r:
        info = json.load(r)
    inp = subprocess.run(['systemctl', 'is-active', 'symphonyvp-input'], capture_output=True, text=True)
    n = subprocess.run(['systemctl', 'show', '-p', 'NRestarts', 'symphonyvp-input', 'symphonyvp-api'],
                       capture_output=True, text=True)
    return info.get('version'), inp.stdout.strip(), ' '.join(n.stdout.split())


def healthy(box, version, timeout=180, step=5, need=HEALTH_SAMPLES, sample=health_sample,
            clock=time.time, sleep=time.sleep):
    """Healthy: `need` samples in a row, `step` apart, each with vpapi
    answering as `version` and the input service active, and neither service
    restarted between them (a service that starts, stops and is started
    again reads active most of the time). Within `timeout`, which with the
    going back after it stays inside the check unit's TimeoutStartSec."""
    end = clock() + timeout
    good, first, why = 0, None, ''
    while clock() < end:
        try:
            ver, state, restarts = sample(box)
            if ver == version and state == 'active':
                if good and restarts != first:
                    good, why = 0, 'a service was restarted'
                if not good:
                    first = restarts
                good += 1
                if good >= need:
                    return True, ''
            else:
                good, why = 0, f"running {ver}, input service {state}"
        except Exception as e:
            good, why = 0, f'the web service does not answer ({e})'
        sleep(step)
    return False, why or 'not steady yet'


def check(box, health=healthy):
    """At boot, last: keep a slot on trial if the box is healthy on it, else
    go back to the previous slot."""
    tr = box.trial()
    if not tr:
        return 'no update on trial'
    settled = settle_failed_trial(box)
    if settled:
        return settled
    run, slot, prev, ver = box.running_slot(), tr.get('trial'), tr.get('previous'), tr.get('version', '')
    ok, why = health(box, ver)
    if prev not in ('A', 'B'):
        prev = box.other(run)
    box.flash_rw(True)
    try:
        if not ok:
            # slot.ini first: a power cut between the two then starts the previous
            # slot with the trial still named, which sync settles. The other way
            # round it would start the failed slot, on no trial, for good.
            box.set_next(prev)
            box.mark_failed(slot, ver)
            os.sync()
        os.remove(box.f('trial.ini'))
        if ok and os.path.exists(box.f(f'SLOT_{slot}.failed')):
            os.remove(box.f(f'SLOT_{slot}.failed'))     # an earlier try of this slot
        os.sync()
    finally:
        box.flash_rw(False)
    if ok:
        box.record(result='ok', version=ver, slot=slot, message=f'Version {ver} started and is kept')
        return f'{ver} kept'
    pm = box.manifest(prev) or {}
    if os.path.exists(box.f(f'LAYERS_{prev}.tar')):
        box.apply_layers(box.f(f'LAYERS_{prev}.tar'), pm.get('VERSION', ''))
    box.record(result='failed', version=ver, slot=slot,
               message=f"Version {ver} did not come up ({why}); back to {pm.get('VERSION')}")
    box.reboot()
    return f'{ver} failed ({why}); going back to slot {prev}'


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'
    box = Box()
    if cmd == 'sync':
        print('vpupdate:', sync(box), flush=True)
    elif cmd == 'check':
        print('vpupdate:', check(box), flush=True)
    elif cmd == 'snapshot' and len(sys.argv) > 2 and sys.argv[2] in ('A', 'B'):
        slot = sys.argv[2]
        m = box.manifest(slot) or {}
        box.flash_rw(True)
        try:
            box.snapshot_layers(box.f(f'LAYERS_{slot}.tar'))
        finally:
            box.flash_rw(False)
        box.write_text(os.path.join(box.storage, '.layers-version'), m.get('VERSION', '') + '\n')
        print(f"vpupdate: /storage's software saved as slot {slot}'s ({m.get('VERSION')})")
    elif cmd == 'status':
        print(json.dumps(box.status(), indent=1))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
