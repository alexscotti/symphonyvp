# SPDX-License-Identifier: GPL-2.0-or-later
"""A JVC projector's control port on the network (TCP 20554), as a wire for
jvclight.py, and finding the projector on the LAN.

The projector takes one connection at a time and closes one that is quiet for
about a minute, so it is held only while the light is driven. Finding it: a
JVC announces nothing, so one datagram to the discard port of each address of
the box's /24 makes the kernel ask for its MAC address (ARP), and those of
JVC's own ranges are tried.
"""
import select
import socket
import time

import jvc_login

PORT = 20554
OUIS = ('00:80:88', 'e0:da:dc')     # IEEE: Victor Company of Japan; JVC KENWOOD
UNIT, END = b'\x89\x01', b'\n'
ARP = '/proc/net/arp'


class NetWire:
    """One JVC command at a time over a connection, made when first needed and
    again when the projector has closed it. OSError when it cannot be reached,
    jvc_login.LoginError when it does not let us in."""
    WAIT_S, CONNECT_S = 0.02, 3.0

    def __init__(self, host, login, port=None):
        self.path, self.login, self.port = host, login, port or PORT
        self.sock, self.buf = None, b''
        self.connect()

    def connect(self):
        self.close()
        s = socket.create_connection((self.path, self.port), timeout=self.CONNECT_S)
        try:
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.login(s)
        except BaseException:
            s.close()
            raise
        self.sock, self.buf = s, b''

    def close(self):
        s, self.sock = self.sock, None
        if s:
            s.close()

    def alive(self):
        """Has the projector closed the connection? What it said since the last answer is dropped."""
        if self.sock is None:
            return False
        try:
            while select.select([self.sock], [], [], 0)[0]:
                if not self.sock.recv(256):
                    return False
        except OSError:
            return False
        self.buf = b''
        return True

    def frame(self, until, waiting=None):
        """The next frame (to its 0A), or None when none came in time."""
        while END not in self.buf:
            left = until - time.monotonic()
            if left <= 0:
                return None
            if not select.select([self.sock], [], [], min(left, self.WAIT_S) if waiting else left)[0]:
                if waiting:
                    waiting()
                continue
            got = self.sock.recv(256)
            if not got:
                raise ConnectionResetError('the projector closed the connection')
            self.buf += got
        f, self.buf = self.buf.split(END, 1)
        return f + END

    def command(self, kind, body, timeout=1.0, on_sent=None, waiting=None):
        """As jvclight.Wire's."""
        if not self.alive():
            self.connect()
        self.sock.sendall(kind + UNIT + body + END)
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


def own_prefix():
    """The box's own network, "192.0.2." of its /24, or None (no datagram is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(('192.0.2.1', 9))
            ip = s.getsockname()[0]
        except OSError:
            return None
    return None if ip.startswith(('127.', '0.')) else ip.rsplit('.', 1)[0] + '.'


def jvcs_in(arp, prefix):
    """[(address, MAC address)] of JVC's devices in the text of /proc/net/arp."""
    out = []
    for line in arp.splitlines()[1:]:
        c = line.split()
        if len(c) >= 4 and c[0].startswith(prefix) and c[3].lower()[:8] in OUIS:
            out.append((c[0], c[3].lower()))
    return sorted(out, key=lambda x: int(x[0].rsplit('.', 1)[1]))


def discover(wait=1.5):
    """[(address, MAC address)] of JVC devices on the box's network."""
    prefix = own_prefix()
    if prefix is None:
        return []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for i in range(1, 255):
            try:
                s.sendto(b'\0', (prefix + str(i), 9))
            except OSError:
                pass
    time.sleep(wait)
    try:
        with open(ARP) as f:
            return jvcs_in(f.read(), prefix)
    except OSError:
        return []


def mac_of(ip):
    """The MAC address of an address just talked to, or None (another network)."""
    try:
        with open(ARP) as f:
            for line in f.read().splitlines()[1:]:
                c = line.split()
                if len(c) >= 4 and c[0] == ip and c[3] != '00:00:00:00:00:00':
                    return c[3].lower()
    except OSError:
        pass
    return None
