# SPDX-License-Identifier: GPL-2.0-or-later
"""edid.py - the EDID SymphonyVP's HDMI input presents to a source.

Four modes (vpapi's processor setting edid_mode):

  follow   (default) a copy of the display's EDID, read from HDMI OUT,
           with 4K added for a display that has none. Nothing is removed:
           what the display advertises beyond what the input takes (above
           4K60 / 600 MHz, HDMI 2.1 FRL) is advertised too.
  follow_strict  the display's EDID exactly: nothing added, edid_dv and
           edid_hdr10plus not applied.
  builtin  SymphonyVP's own EDID (edid/make_edid.py): everything the input takes.
  custom   an uploaded EDID.

In any mode but follow_strict, vpapi's setting edid_dv then puts our Dolby Vision block in
it (standard + low latency by default; standard only; low latency only), or leaves it as it
is (edid).

The kernel takes up to 4 blocks per slot (1.4 and 2.0, written the same), and
loads the EDID as written (rpt_edid_selection=1, hdr_priority 0).
"""
import fcntl
import os

BLOCK = 128
HEADER = bytes([0, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0])
MAX_BLOCKS = 4
HDMI_IOC_EDID_UPDATE_WITH_PORT = 0x40014813    # _IOW('H', 0x13, unsigned char)
EDID_TYPE_512_PLUS_512 = 1

OUI_HDMI = 0x000C03         # HDMI 1.4 VSDB
OUI_HF = 0xC45DD8           # HDMI Forum VSDB
OUI_DV = 0x00D046           # Dolby Vision VSVDB
OUI_HDR10P = 0x90848B       # HDR10+ VSVDB

# CTA-861 VICs: (width, height, Hz, interlaced), for the summary.
_V = {}
def _r(vics, w, h, hz, i=False):
    for v in vics:
        _V[v] = (w, h, hz, i)
_r([1], 640, 480, 60); _r([2, 3, 14, 15, 35, 36], 720, 480, 60); _r([4, 69], 1280, 720, 60)
_r([5], 1920, 1080, 60, True); _r([6, 7, 10, 11], 720, 480, 60, True); _r([8, 9, 12, 13], 720, 240, 60)
_r([16, 76], 1920, 1080, 60); _r([17, 18, 29, 30, 37, 38], 720, 576, 50); _r([19, 68], 1280, 720, 50)
_r([20, 39], 1920, 1080, 50, True); _r([21, 22, 25, 26], 720, 576, 50, True); _r([23, 24, 27, 28], 720, 288, 50)
_r([31, 75], 1920, 1080, 50); _r([32, 72], 1920, 1080, 24); _r([33, 73], 1920, 1080, 25)
_r([34, 74], 1920, 1080, 30); _r([60, 65], 1280, 720, 24); _r([61, 66], 1280, 720, 25)
_r([62, 67], 1280, 720, 30); _r([79], 1680, 720, 24); _r([80], 1680, 720, 25); _r([81], 1680, 720, 30)
_r([82], 1680, 720, 50); _r([83], 1680, 720, 60); _r([86], 2560, 1080, 24); _r([87], 2560, 1080, 25)
_r([88], 2560, 1080, 30); _r([89], 2560, 1080, 50); _r([90], 2560, 1080, 60)
for _i, _hz in enumerate((24, 25, 30, 50, 60)):
    _r([93 + _i, 103 + _i], 3840, 2160, _hz); _r([98 + _i], 4096, 2160, _hz)
_r([108, 109], 1280, 720, 48); _r([110], 1680, 720, 48); _r([111, 112], 1920, 1080, 48)
_r([113], 2560, 1080, 48); _r([114, 116], 3840, 2160, 48); _r([115], 4096, 2160, 48)
_r([40], 1920, 1080, 100, True); _r([41, 70], 1280, 720, 100); _r([42, 43], 720, 576, 100)
_r([44, 45], 720, 576, 100, True); _r([46], 1920, 1080, 120, True); _r([47, 71], 1280, 720, 120)
_r([48, 49], 720, 480, 120); _r([50, 51], 720, 480, 120, True); _r([52, 53], 720, 576, 200)
_r([54, 55], 720, 576, 200, True); _r([56, 57], 720, 480, 240); _r([58, 59], 720, 480, 240, True)
_r([63, 78], 1920, 1080, 120); _r([64, 77], 1920, 1080, 100); _r([84], 1680, 720, 100)
_r([85], 1680, 720, 120); _r([91], 2560, 1080, 100); _r([92], 2560, 1080, 120)
_r([117, 119], 3840, 2160, 100); _r([118, 120], 3840, 2160, 120)
for _i, _hz in enumerate((24, 25, 30, 48, 50, 60, 100)):
    _r([121 + _i], 5120, 2160, _hz)
_r([193], 5120, 2160, 120)
for _i, _hz in enumerate((24, 25, 30, 48, 50, 60, 100, 120)):
    _r([194 + _i, 202 + _i], 7680, 4320, _hz); _r([210 + _i], 10240, 4320, _hz)
_r([218], 4096, 2160, 100); _r([219], 4096, 2160, 120)


def svd_vic(b):
    return b & 0x7f if 129 <= b <= 192 else b


class EdidError(ValueError):
    pass


def checksum_ok(blk):
    return sum(blk) & 0xff == 0


def fix_checksum(blk):
    blk[127] = (-sum(blk[:127])) & 0xff


def block_count(data):
    """The blocks an EDID has: the base block's count, or the HDMI Forum EEODB's
    (the first data block of block 1: it overrides the count, HDMI 2.1) when
    the bytes are there."""
    n = data[126] + 1
    e = data[BLOCK:2 * BLOCK]
    if n == 2 and len(e) == BLOCK and e[0] == 0x02 and e[1] >= 3 and e[4] == 0xE2 and e[5] == 0x78 \
            and len(data) >= (e[6] + 1) * BLOCK:
        n = max(n, e[6] + 1)
    return n


def without_ycbcr422(data):
    """`data` with YCbCr 4:2:2 withdrawn: bit 4 of byte 3 of every CTA-861
    extension cleared, checksums fixed. Nothing else changes (4:4:4 stays, so
    a source sends 4:4:4 or RGB instead)."""
    d = bytearray(data)
    for b in range(1, len(d) // BLOCK):
        blk = memoryview(d)[b * BLOCK:(b + 1) * BLOCK]
        if blk[0] == 0x02 and blk[3] & 0x10:
            blk[3] &= ~0x10 & 0xff
            fix_checksum(blk)
    return bytes(d)


def validate(data):
    """Raise EdidError unless data is a whole, checksummed EDID of 1-4 blocks."""
    if len(data) < BLOCK or len(data) % BLOCK:
        raise EdidError(f'an EDID is 128-byte blocks; this is {len(data)} bytes')
    if data[:8] != bytes([0, 255, 255, 255, 255, 255, 255, 0]):
        raise EdidError('no EDID header')
    n = block_count(data)
    if n > MAX_BLOCKS:
        raise EdidError(f'{n} blocks; the input takes at most {MAX_BLOCKS}')
    if len(data) < n * BLOCK:
        raise EdidError(f'the EDID says {n} blocks but has {len(data) // BLOCK}')
    for i in range(n):
        if not checksum_ok(data[i * BLOCK:(i + 1) * BLOCK]):
            raise EdidError(f'block {i}: bad checksum')
    return bytes(data[:n * BLOCK])


# ---- CTA-861 extension blocks ------------------------------------------------

def cta_blocks(blk):
    """The data blocks of a CTA extension as a list of bytearrays (header byte
    included), and its DTDs as a list of 18-byte bytearrays."""
    d = blk[2]
    out, i = [], 4
    # A DTD offset past the block, or a data block running past where the
    # collection ends (an Anthem AVM 70's EDID, 2026-12-31: offset 132, its
    # last data block cut off by the checksum): what fits is taken.
    end = d if 4 <= d <= 127 else 127
    while i < end:
        ln = blk[i] & 0x1f
        if i + 1 + ln > end:
            break
        out.append(bytearray(blk[i:i + 1 + ln]))
        i += 1 + ln
    dtds = []
    if 4 <= d <= 127:
        j = d
        while j + 18 <= 127 and (blk[j] or blk[j + 1]):
            dtds.append(bytearray(blk[j:j + 18]))
            j += 18
    return out, dtds


def cta_build(head, dbs, dtds):
    """An extension block from its header bytes (tag, rev, flags), data blocks
    and DTDs; DTDs that do not fit are dropped."""
    body = b''.join(bytes(x) for x in dbs)
    if 4 + len(body) > 127:
        raise EdidError('the data blocks do not fit one extension')
    blk = bytearray(128)
    blk[0], blk[1], blk[3] = head[0], head[1], head[2]
    blk[4:4 + len(body)] = body
    j = 4 + len(body)
    blk[2] = j
    for t in dtds:
        if j + 18 > 127:
            break
        blk[j:j + 18] = t
        j += 18
    fix_checksum(blk)
    return blk


def db_tag(db):
    t = db[0] >> 5
    return (7, db[1]) if t == 7 and len(db) > 1 else (t, None)


def db_oui(db):
    """The OUI of a vendor-specific block (tag 3) or extended VSVDB (7/1)."""
    t, ext = db_tag(db)
    p = db[1:] if t == 3 else db[2:] if (t, ext) == (7, 1) else None
    if p is None or len(p) < 3:
        return None
    return p[0] | (p[1] << 8) | (p[2] << 16)


def mk_db(tag, payload, ext=None):
    p = bytes([ext]) + bytes(payload) if ext is not None else bytes(payload)
    if len(p) > 31:
        raise EdidError('data block too long')
    return bytearray([(tag << 5) | len(p)]) + bytearray(p)


# ---- detailed timings ------------------------------------------------------------

def dtd_info(t):
    clk = (t[0] | (t[1] << 8)) * 10          # kHz
    if not clk:
        return None
    ha = t[2] | ((t[4] & 0xf0) << 4); hb = t[3] | ((t[4] & 0x0f) << 8)
    va = t[5] | ((t[7] & 0xf0) << 4); vb = t[6] | ((t[7] & 0x0f) << 8)
    il = bool(t[17] & 0x80)
    tot = (ha + hb) * (va + vb)
    hz = clk * 1000 / tot if tot else 0       # interlaced: the field rate, as in "1080i60"
    if il:
        va *= 2
    return {'clock_khz': clk, 'w': ha, 'h': va, 'hz': hz, 'interlaced': il}


# HDMI 1.4's own 4K modes (HDMI_VIC, in the HDMI VSDB): (width, height, Hz).
_HDMI_VIC = {1: (3840, 2160, 30), 2: (3840, 2160, 25), 3: (3840, 2160, 24), 4: (4096, 2160, 24)}


def hdmi_vics(db):
    """The HDMI_VICs of an HDMI VSDB (the data block, header byte included)."""
    if len(db) < 9 or not db[8] & 0x20:           # no HDMI_Video_present
        return []
    i = 9 + (2 if db[8] & 0x80 else 0) + (2 if db[8] & 0xC0 == 0xC0 else 0)    # past the latencies
    if len(db) < i + 2:
        return []
    return list(db[i + 2:i + 2 + (db[i + 1] >> 5)])


def hf_version_at(t):
    """Where the version byte is in an HF-VSDB (after the OUI) / HF-SCDB payload."""
    return 3 if t == 3 else 2


# ---- a summary for UIs --------------------------------------------------------------

def summary(data):
    """What an EDID advertises, for people: name, video modes, HDR, colour."""
    try:
        data = validate(data)
    except EdidError as e:
        return {'valid': False, 'error': str(e)}
    base = data[:BLOCK]
    m = (base[8] << 8) | base[9]
    mfr = ''.join(chr(((m >> s) & 0x1f) + 64) for s in (10, 5, 0))
    name = ''
    for off in (54, 72, 90, 108):
        d = base[off:off + 18]
        if d[0] == 0 and d[1] == 0 and d[3] == 0xFC:
            name = bytes(d[5:18]).split(b'\n')[0].decode('ascii', 'replace').strip()
    modes = {}
    def add(w, h, hz, il=False):
        k = f"{w}x{h}{'i' if il else 'p'}"
        modes.setdefault(k, set()).add(round(hz, 2) if hz % 1 else int(hz))
    for off in (54, 72, 90, 108):
        i = dtd_info(base[off:off + 18])
        if i:
            add(i['w'], i['h'], round(i['hz'], 2), i['interlaced'])
    hdr, dv, hdr10p, bt2020, ycc, max_tmds, frl = [], False, False, False, [], None, 0
    for i in range(1, len(data) // BLOCK):
        blk = data[i * BLOCK:(i + 1) * BLOCK]
        if blk[0] != 0x02:
            continue
        if blk[3] & 0x20: ycc.append('4:4:4')
        if blk[3] & 0x10: ycc.append('4:2:2')
        dbs, dtds = cta_blocks(blk)
        for t in dtds:
            x = dtd_info(t)
            if x:
                add(x['w'], x['h'], round(x['hz'], 2), x['interlaced'])
        for db in dbs:
            t, ext = db_tag(db)
            oui = db_oui(db)
            if t == 2 or (t, ext) == (7, 14):
                for b in (db[1:] if t == 2 else db[2:]):
                    v = _V.get(svd_vic(b))
                    if v:
                        add(v[0], v[1], v[2], v[3])
                if (t, ext) == (7, 14):
                    ycc.append('4:2:0')
            elif (t, ext) == (7, 6) and len(db) > 2:
                e = db[2]
                hdr += [n for bit, n in ((0, 'SDR'), (2, 'HDR10'), (3, 'HLG')) if e & (1 << bit)]
            elif (t, ext) == (7, 1):
                dv |= oui == OUI_DV
                hdr10p |= oui == OUI_HDR10P
            elif (t, ext) == (7, 5) and len(db) > 2:
                bt2020 = bool(db[2] & 0xC0)
            elif (t == 3 and oui == OUI_HF) or (t, ext) == (7, 0x79):
                p, v = (db[1:] if t == 3 else db[2:]), hf_version_at(t)
                if len(p) > v + 1: max_tmds = p[v + 1] * 5 or None
                if len(p) > v + 3: frl = p[v + 3] >> 4
            elif t == 3 and oui == OUI_HDMI:
                if max_tmds is None and len(db) > 7:
                    max_tmds = db[7] * 5
                for v in hdmi_vics(db):
                    if v in _HDMI_VIC:
                        add(*_HDMI_VIC[v])
    if dv: hdr.append('Dolby Vision')
    if hdr10p: hdr.append('HDR10+')
    order = lambda k: (-int(k.split('x')[1][:-1]), -int(k.split('x')[0]), k)
    return {'valid': True, 'manufacturer': mfr, 'name': name, 'blocks': len(data) // BLOCK,
            'modes': [{'mode': k, 'rates': sorted(modes[k])} for k in sorted(modes, key=order)],
            'hdr': hdr or ['SDR'], 'bt2020': bt2020, 'ycbcr': sorted(set(ycc)),
            'max_tmds_mhz': max_tmds, 'frl': frl}


# ---- the box ---------------------------------------------------------------------

HDMITX = '/sys/class/amhdmitx/amhdmitx0'


def read_display(path='/sys/class/drm/card0-HDMI-A-1/edid', raw=HDMITX + '/rawedid',
                 hpd=HDMITX + '/hpd_state'):
    """The display's EDID as read (not validated), or None: no display, or not read yet.

    The transmitter's own copy (rawedid, hex text) first: it is read again at
    every plug-in. The DRM connector's copy is refreshed only when DRM probes
    the connector, and on 2026-12-18 it kept a splitter's EDID after the
    display behind the Cube was changed twice (HPD pulses of 1-5 s): the
    input went on following a display that was no longer there until
    `echo detect > .../status`. The DRM copy is the fallback where the
    transmitter's is missing or not an EDID."""
    try:
        with open(hpd) as f:
            if f.read().strip() == '0':
                return None
    except OSError:
        pass
    try:
        with open(raw) as f:
            data = bytes.fromhex(f.read().strip())
        if len(data) >= BLOCK and data[:8] == HEADER:
            return data
    except (OSError, ValueError):
        pass
    try:
        with open(path, 'rb') as f:
            return f.read() or None
    except OSError:
        return None


def port_file(edid):
    """The bytes for /sys/class/hdmirx/hdmirx0/edid_with_port: type 512+512,
    port 1 (port 0 of the box), the same EDID in the 1.4 and 2.0 slots."""
    e = bytes(edid).ljust(MAX_BLOCKS * BLOCK, b'\0')
    return bytes([(EDID_TYPE_512_PLUS_512 << 4) | 1]) + e + e


def load(edid, sysfs='/sys/class/hdmirx/hdmirx0/edid_with_port', dev='/dev/hdmirx0'):
    """Give the input a new EDID and re-announce it (a hot-plug pulse to the
    source, which then reads the new EDID)."""
    with open(sysfs, 'wb') as f:
        f.write(port_file(edid))
    reannounce(dev)


def reannounce(dev='/dev/hdmirx0'):
    """Re-announce the input with the EDID it already holds: hot-plug low, the
    receiver restarted, and the source handshakes again (it reads the EDID)."""
    fd = os.open(dev, os.O_RDWR)
    try:
        fcntl.ioctl(fd, HDMI_IOC_EDID_UPDATE_WITH_PORT, bytes([1]))
    finally:
        os.close(fd)
