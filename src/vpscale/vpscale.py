#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpscale - the GPU scaler's daemon.

tonemap.ko (gs.c) gives it each frame that is about to be made taller, while
the frame waits in the look-ahead hold; it makes the picture's shown lines at
the output's height on the Mali (eight source lines a line, the chip's own
scaler has four) into a buffer the video layer then shows in the frame's
place. Frames stay in the capture's own storage, 10-bit 4:2:2 full pack, from
end to end, so the video layer reads the result as it reads a captured frame.

Three passes a frame, all in whole numbers but the filter's weights:

  unpack   the packed frame's bytes -> a texture of pixel pairs (Y0 C0 Y1 C1)
  resize   eight lines of pairs -> one line, weights by the line's phase
  pack     pairs -> the out buffer's bytes

How a frame is stored (seen on the box 2026-12-24, a stored frame read back
against the output's capture): the line is a stream of 10-bit numbers, Y C Y
C ..., most significant bit first, cut into 64-bit words, each word stored
least significant byte first. The chroma after an even pixel's luma and the
one after an odd pixel's are the two colour differences of the pair; they are
only ever copied here, so which is which does not matter.

No compiler on the box and nothing to link: Python and ctypes on libMali
(EGL on a GBM device, off screen). A frame costs some forty calls.

  vpscale.py [--conf /run/symphonyvp/scale.conf] [--status /run/symphonyvp/scale.json]
"""
import argparse
import ctypes as C
import fcntl
import json
import os
import struct
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'vpapi'))
sys.path.insert(0, '/storage/.vp/vpapi')
import scalefilter  # noqa: E402

DEVICE = '/dev/symphonyvp_gs'
VERSION = 1
OUTS = 8                             # the most the kernel takes (VP_GS_OUTS)
# The out buffers registered: three frames are at the GPU or made and waiting,
# and the video layer has up to two. They come out of the memory the capture's
# own buffers do (a 2160p frame is 20.7 MB), so no more than are needed.
USE_OUTS = max(4, min(OUTS, int(os.environ.get('VPSCALE_OUTS', '6'))))
JOB, NEED, RESET = 1, 2, 3
JOB_FMT = '18I'                      # struct vp_gs_job (y0 is signed: see job())
JOB_SIZE = struct.calcsize(JOB_FMT)
IOC_SRC = 0x40044701                 # _IOW('G', 1, __u32)
IOC_OUT = 0x40084702                 # _IOW('G', 2, struct vp_gs_out)
IOC_DONE = 0x40104703                # _IOW('G', 3, struct vp_gs_done)
HEAPS = ('heap-codecmm', 'heap-fb', 'heap-gfx', 'heap-cached-codecmm')
DMA_HEAP_ALLOC = 0xc0184800          # _IOWR('H', 0, struct dma_heap_allocation_data)
PHASES = 1024                        # the weights' table: a line's phase to this many steps
TAPS = 8

vp, i32, u32, f32 = C.c_void_p, C.c_int, C.c_uint, C.c_float
LIBC = C.CDLL(None, use_errno=True)
PROF = bool(os.environ.get('VPSCALE_PROF'))     # time each pass (a glFinish after each: slower)
EGL_NONE = 0x3038
GL_TEXTURE_2D, GL_RGBA, GL_NEAREST, GL_CLAMP = 0x0DE1, 0x1908, 0x2600, 0x812F
GL_RGBA16UI, GL_RGBA_INTEGER, GL_USHORT = 0x8D76, 0x8D99, 0x1403
GL_RGBA32F, GL_FLOAT = 0x8814, 0x1406
GL_FRAMEBUFFER, GL_COLOR0 = 0x8D40, 0x8CE0
FOURCC_AB24 = 0x34324241             # DRM_FORMAT_ABGR8888: memory bytes R G B A

VERT = '''#version 300 es
void main() { vec2 p = vec2(float((gl_VertexID << 1) & 2), float(gl_VertexID & 2)); gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0); }'''

HEAD = '''#version 300 es
precision highp float; precision highp int; precision highp sampler2D; precision highp usampler2D;
'''

# A line's stream in 32-bit units: unit u is the stream's bits 32u .. 32u + 31,
# first bit highest. A 64-bit word is stored least significant byte first, so
# unit u is the memory's four-byte texel u ^ 1, its first byte (R) lowest.
WORD = '''uint word(sampler2D t, int u, int y, int off4, int width) {
  int x = (u ^ 1) + off4;
  if (x >= width) { x -= width; y += 1; }
  uvec4 b = uvec4(texelFetch(t, ivec2(x, y), 0) * 255.0 + 0.5);
  return b.r | (b.g << 8) | (b.b << 16) | (b.a << 24);
}
'''

# Pair p is the stream's bits 40p .. 40p + 39: four 10-bit numbers.
UNPACK = HEAD + WORD + '''uniform sampler2D src;      // the frame's bytes, four a texel
uniform int off4, width;    // the picture's first texel in the buffer, the texels a line
out uvec4 o;
void main() {
  int p = int(gl_FragCoord.x), y = int(gl_FragCoord.y);
  int u = p + (p >> 2);       // 40p / 32 (written as (5 * p) >> 2 the Mali compiler gave p: seen 2026-12-24)
  uint ob = uint(8 * (p & 3));
  uint v0 = word(src, u, y, off4, width), v1 = word(src, u + 1, y, off4, width);
  uint x = ob == 0u ? v0 : (v0 << ob) | (v1 >> (32u - ob));       // the pair's first 32 bits
  uint last = (v1 >> (24u - ob)) & 255u;                           // and its last 8
  o = uvec4(x >> 22, (x >> 12) & 1023u, (x >> 2) & 1023u, ((x & 3u) << 8) | last);
}'''

# out line j's centre is over source line y0 + j * dy (lines counted at their centres)
RESIZE = HEAD + '''uniform usampler2D pairs; uniform sampler2D lut;
uniform float y0, dy; uniform int rows;
out uvec4 o;
void main() {
  int p = int(gl_FragCoord.x);
  float c = y0 + (gl_FragCoord.y - 0.5) * dy, fl = floor(c);
  int base = int(fl), ph = min(int((c - fl) * %d.0), %d);
  vec4 wa = texelFetch(lut, ivec2(ph, 0), 0), wb = texelFetch(lut, ivec2(ph, 1), 0);
  vec4 a = vec4(0.0);
  for (int k = 0; k < 4; k++) {
    a += wa[k] * vec4(texelFetch(pairs, ivec2(p, clamp(base + k - 3, 0, rows - 1)), 0));
    a += wb[k] * vec4(texelFetch(pairs, ivec2(p, clamp(base + k + 1, 0, rows - 1)), 0));
  }
  o = uvec4(clamp(a, 0.0, 1023.0) * 32.0 + 0.5);      // five more bits kept for the rounding in pack
}''' % (PHASES, PHASES - 1)

# Out texel t is unit u = t ^ 1: bits 32u .. 32u + 31 of the line's stream, which
# are the end of number f, numbers f + 1 and f + 2, and the start of f + 3.
PACK = HEAD + '''uniform usampler2D pairs; uniform int npairs;
out vec4 o;
void main() {
  int y = int(gl_FragCoord.y), u = int(gl_FragCoord.x) ^ 1;
  int f = (16 * u) / 5;                   // 32u / 10
  uint oa = uint(32 * u - 10 * f);        // the bits of number f before this unit: 0, 2, 4, 6 or 8
  int pa = f >> 2, c = f & 3;
  uvec4 A = texelFetch(pairs, ivec2(min(pa, npairs - 1), y), 0), B = texelFetch(pairs, ivec2(min(pa + 1, npairs - 1), y), 0);
  uvec4 n = c == 0 ? A : c == 1 ? uvec4(A.yzw, B.x) : c == 2 ? uvec4(A.zw, B.xy) : uvec4(A.w, B.xyz);
  n = min((n + 16u) >> 5, uvec4(1023u));  // to 10 bits
  uint v = (n.x << (22u + oa)) | (n.y << (12u + oa)) | (n.z << (2u + oa)) | (n.w >> (8u - oa));
  o = vec4(float(v & 255u), float((v >> 8) & 255u), float((v >> 16) & 255u), float(v >> 24)) / 255.0;
}'''


def log(msg):
    print('vpscale: ' + msg, flush=True)


class GL:
    """libMali: EGL on a GBM device, a GLES 3 context with no surface."""

    def __init__(self):
        m = self.m = C.CDLL('/usr/lib/libMali.so', mode=C.RTLD_GLOBAL)

        def fn(name, res, *args):
            f = getattr(m, name)
            f.restype, f.argtypes = res, list(args)
            setattr(self, name, f)
        fn('gbm_create_device', vp, i32)
        fn('eglGetPlatformDisplay', vp, u32, vp, vp)
        fn('eglInitialize', u32, vp, C.POINTER(i32), C.POINTER(i32))
        fn('eglBindAPI', u32, u32)
        fn('eglChooseConfig', u32, vp, C.POINTER(i32), C.POINTER(vp), i32, C.POINTER(i32))
        fn('eglCreateContext', vp, vp, vp, vp, C.POINTER(i32))
        fn('eglMakeCurrent', u32, vp, vp, vp, vp)
        fn('eglGetError', i32)
        fn('eglCreateImageKHR', vp, vp, vp, u32, vp, C.POINTER(i32))
        fn('eglDestroyImageKHR', u32, vp, vp)
        fn('glEGLImageTargetTexture2DOES', None, u32, vp)
        fn('glGetString', C.c_char_p, u32)
        fn('glGetError', u32)
        fn('glGenTextures', None, i32, C.POINTER(u32))
        fn('glDeleteTextures', None, i32, C.POINTER(u32))
        fn('glBindTexture', None, u32, u32)
        fn('glTexImage2D', None, u32, i32, i32, i32, i32, i32, u32, u32, vp)
        fn('glTexStorage2D', None, u32, i32, u32, i32, i32)
        fn('glTexParameteri', None, u32, u32, i32)
        fn('glGenFramebuffers', None, i32, C.POINTER(u32))
        fn('glDeleteFramebuffers', None, i32, C.POINTER(u32))
        fn('glBindFramebuffer', None, u32, u32)
        fn('glFramebufferTexture2D', None, u32, u32, u32, u32, i32)
        fn('glCheckFramebufferStatus', u32, u32)
        fn('glViewport', None, i32, i32, i32, i32)
        fn('glScissor', None, i32, i32, i32, i32)
        fn('glEnable', None, u32)
        fn('glDisable', None, u32)
        fn('glCreateShader', u32, u32)
        fn('glShaderSource', None, u32, i32, C.POINTER(C.c_char_p), C.POINTER(i32))
        fn('glCompileShader', None, u32)
        fn('glGetShaderiv', None, u32, u32, C.POINTER(i32))
        fn('glGetShaderInfoLog', None, u32, i32, C.POINTER(i32), C.c_char_p)
        fn('glCreateProgram', u32)
        fn('glAttachShader', None, u32, u32)
        fn('glLinkProgram', None, u32)
        fn('glGetProgramiv', None, u32, u32, C.POINTER(i32))
        fn('glGetProgramInfoLog', None, u32, i32, C.POINTER(i32), C.c_char_p)
        fn('glUseProgram', None, u32)
        fn('glGetUniformLocation', i32, u32, C.c_char_p)
        fn('glUniform1i', None, i32, i32)
        fn('glUniform1f', None, i32, f32)
        fn('glActiveTexture', None, u32)
        fn('glGenVertexArrays', None, i32, C.POINTER(u32))
        fn('glBindVertexArray', None, u32)
        fn('glDrawArrays', None, u32, i32, i32)
        fn('glFinish', None)
        fn('glReadPixels', None, i32, i32, i32, i32, u32, u32, vp)
        fd = os.open('/dev/dri/renderD128', os.O_RDWR)
        gbm = self.gbm_create_device(fd)
        # eglGetDisplay refuses a GBM device here; EGL_PLATFORM_GBM_KHR
        self.dpy = self.eglGetPlatformDisplay(0x31D7, gbm, None)
        if not self.dpy or not self.eglInitialize(self.dpy, None, None):
            raise RuntimeError('EGL: no display (0x%x)' % self.eglGetError())
        self.eglBindAPI(0x30A0)
        cfg, n = vp(), i32()
        if not self.eglChooseConfig(self.dpy, ints(0x3040, 0x40, EGL_NONE), C.byref(cfg), 1, C.byref(n)) or not n.value:
            raise RuntimeError('EGL: no GLES 3 config')
        ctx = self.eglCreateContext(self.dpy, cfg, None, ints(0x3098, 3, EGL_NONE))
        if not ctx or not self.eglMakeCurrent(self.dpy, None, None, ctx):
            raise RuntimeError('EGL: no context without a surface (0x%x)' % self.eglGetError())
        vao = u32()
        self.glGenVertexArrays(1, C.byref(vao))
        self.glBindVertexArray(vao)

    def program(self, frag):
        def sh(kind, src):
            s = self.glCreateShader(kind)
            self.glShaderSource(s, 1, C.byref(C.c_char_p(src.encode())), None)
            self.glCompileShader(s)
            ok = i32()
            self.glGetShaderiv(s, 0x8B81, C.byref(ok))
            if not ok.value:
                buf = C.create_string_buffer(4096)
                self.glGetShaderInfoLog(s, 4096, None, buf)
                raise RuntimeError('shader: ' + buf.value.decode())
            return s
        p = self.glCreateProgram()
        self.glAttachShader(p, sh(0x8B31, VERT))
        self.glAttachShader(p, sh(0x8B30, frag))
        self.glLinkProgram(p)
        ok = i32()
        self.glGetProgramiv(p, 0x8B82, C.byref(ok))
        if not ok.value:
            buf = C.create_string_buffer(4096)
            self.glGetProgramInfoLog(p, 4096, None, buf)
            raise RuntimeError('link: ' + buf.value.decode())
        return p

    def texture(self):
        t = u32()
        self.glGenTextures(1, C.byref(t))
        self.glBindTexture(GL_TEXTURE_2D, t)
        for k, v in ((0x2801, GL_NEAREST), (0x2800, GL_NEAREST), (0x2802, GL_CLAMP), (0x2803, GL_CLAMP)):
            self.glTexParameteri(GL_TEXTURE_2D, k, v)
        return t

    def fbo(self, t):
        f = u32()
        self.glGenFramebuffers(1, C.byref(f))
        self.glBindFramebuffer(GL_FRAMEBUFFER, f)
        self.glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR0, GL_TEXTURE_2D, t, 0)
        st = self.glCheckFramebufferStatus(GL_FRAMEBUFFER)
        if st != 0x8CD5:
            raise RuntimeError('framebuffer incomplete (0x%x)' % st)
        return f

    def image(self, fd, width, height, pitch, offset=0):
        """A dma-buf's bytes as a texture, four a texel."""
        img = self.eglCreateImageKHR(self.dpy, None, 0x3270, None,
                                     ints(0x3057, width, 0x3056, height, 0x3271, FOURCC_AB24, 0x3272, fd,
                                          0x3273, offset, 0x3274, pitch, EGL_NONE))
        if not img:
            raise RuntimeError('EGL: dma-buf not taken (0x%x): %d x %d, pitch %d' % (self.eglGetError(), width, height, pitch))
        t = self.texture()
        self.glEGLImageTargetTexture2DOES(GL_TEXTURE_2D, img)
        err = self.glGetError()
        if err:
            raise RuntimeError('GL: image not a texture (0x%x)' % err)
        return img, t


def ints(*v):
    return (i32 * len(v))(*v)


def heap_alloc(nbytes):
    """A dma-buf of one piece, from the first heap that has one. (fd, heap)."""
    size = (nbytes + 4095) & ~4095
    for name in HEAPS:
        try:
            h = os.open('/dev/dma_heap/' + name, os.O_RDWR)
        except OSError:
            continue
        data = bytearray(struct.pack('QIIQ', size, 0, os.O_RDWR | os.O_CLOEXEC, 0))
        try:
            fcntl.ioctl(h, DMA_HEAP_ALLOC, data)
        except OSError:
            continue
        finally:
            os.close(h)
        yield struct.unpack('QIIQ', data)[1], name


def weights(sharpness):
    """The eight weights for each of PHASES phases of a line, 0 .. 1 of a
    source line: scalefilter's horizontal kind (Lanczos 4 at 0, the
    least-squares design at 10), not rounded to the chip's steps."""
    half = scalefilter._blend(scalefilter.kernel_rows(scalefilter.lanczos(4), TAPS),
                              scalefilter.fitted_rows(scalefilter.H_CUTOFF, TAPS), sharpness)
    full = half + [r[::-1] for r in half[-2::-1]]            # phases 0, 1/64 .. 1
    rows = []
    for p in range(PHASES):
        x = p / PHASES * 64             # phase 0 exactly: a line that falls on a source line is that line
        i = min(int(x), 63)
        t = x - i
        if i + 1 < len(full):
            a, b = full[i], full[i + 1]
        else:
            a = b = full[i]
        w = [(1 - t) * u + t * v for u, v in zip(a, b)]
        s = sum(w)
        rows.append([v / s for v in w])
    # phase 1 of the table's rows is the next source line's phase 0: its taps sit one line on
    return rows


class Scaler:
    def __init__(self, gl, dev, conf, status):
        self.gl, self.dev, self.conf, self.status_path = gl, dev, conf, status
        self.unpack, self.resize, self.pack = gl.program(UNPACK), gl.program(RESIZE), gl.program(PACK)
        self.srcs = {}                   # src_id -> (fd, image, texture, key)
        self.outs = {}                   # idx -> [fd, bytes, image, texture, fbo, key]
        self.pairs = None                # (key, texture, fbo): the unpacked source
        self.lines = None                # (key, texture, fbo): the resized pairs
        self.lut = None
        self.sharp = None
        self.conf_mtime = None
        self.gen = None
        self.n = self.ms_sum = 0
        self.ms_max = 0.0
        self.status_at = 0
        self.prof = [0, 0, 0, 0]
        self.last = ''
        self.read_conf()

    def read_conf(self):
        try:
            mt = os.stat(self.conf).st_mtime
        except OSError:
            mt = None
        if mt == self.conf_mtime and self.lut is not None:
            return
        self.conf_mtime = mt
        sharp = 0.0
        try:
            for line in open(self.conf):
                k, _, v = line.partition('=')
                if k.strip() == 'sharpness':
                    sharp = max(0.0, min(10.0, float(v)))
        except (OSError, ValueError):
            pass
        if sharp == self.sharp:
            return
        gl = self.gl
        rows = weights(sharp)
        data = struct.pack('%df' % (PHASES * 8), *([v for r in rows for v in r[:4]] + [v for r in rows for v in r[4:]]))
        if self.lut is None:
            self.lut = gl.texture()
        gl.glBindTexture(GL_TEXTURE_2D, self.lut)
        gl.glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA32F, PHASES, 2, 0, GL_RGBA, GL_FLOAT, data)
        self.sharp = sharp
        log('vertical filter: sharpness %g' % sharp)

    def drop_srcs(self):
        gl = self.gl
        for fd, img, tex, _ in self.srcs.values():
            gl.glDeleteTextures(1, C.byref(tex))
            gl.eglDestroyImageKHR(gl.dpy, img)
            os.close(fd)
        self.srcs = {}

    def drop_out(self, idx):
        o = self.outs.pop(idx, None)
        if not o:
            return
        gl = self.gl
        if o[4] is not None:
            gl.glDeleteFramebuffers(1, C.byref(o[4]))
            gl.glDeleteTextures(1, C.byref(o[3]))
            gl.eglDestroyImageKHR(gl.dpy, o[2])
        os.close(o[0])

    def need(self, nbytes):
        """Out buffers of at least nbytes each: those the kernel lets go of are replaced."""
        made = 0
        for idx in range(USE_OUTS):
            o = self.outs.get(idx)
            if o and o[1] >= nbytes:
                made += 1
                continue
            try:
                fcntl.ioctl(self.dev, IOC_OUT, struct.pack('Ii', idx, -1))
            except OSError:
                continue                     # the video layer has it: next time
            self.drop_out(idx)
            for fd, heap in heap_alloc(nbytes):
                try:
                    fcntl.ioctl(self.dev, IOC_OUT, struct.pack('Ii', idx, fd))
                except OSError as e:
                    os.close(fd)
                    self.last = 'out buffer from %s not taken: %s' % (heap, e)
                    continue
                self.outs[idx] = [fd, (nbytes + 4095) & ~4095, None, None, None, None]
                made += 1
                break
        log('out buffers: %d of %d bytes%s' % (made, nbytes, '' if made else ' (' + self.last + ')'))

    def target(self, which, w, h):
        """An intermediate texture of pairs, w x h, kept while the size holds."""
        cur = getattr(self, which)
        if cur and cur[0] == (w, h):
            return cur
        gl = self.gl
        if cur:
            gl.glDeleteFramebuffers(1, C.byref(cur[2]))
            gl.glDeleteTextures(1, C.byref(cur[1]))
        t = gl.texture()
        gl.glTexStorage2D(GL_TEXTURE_2D, 1, GL_RGBA16UI, w, h)
        cur = ((w, h), t, gl.fbo(t))
        setattr(self, which, cur)
        return cur

    def passes(self, src_tex, src_off, src_stride, pairs, lines, out_fbo, npairs, src_h, out_h, out_stride, f0, fstep,
               first, last):
        gl = self.gl
        gl.glEnable(0x0C11)                          # scissor: only the source lines the picture needs
        gl.glBindFramebuffer(GL_FRAMEBUFFER, pairs[2])
        gl.glViewport(0, 0, npairs, src_h)
        gl.glScissor(0, first, npairs, last - first)
        gl.glUseProgram(self.unpack)
        gl.glActiveTexture(0x84C0)
        gl.glBindTexture(GL_TEXTURE_2D, src_tex)
        gl.glUniform1i(gl.glGetUniformLocation(self.unpack, b'src'), 0)
        gl.glUniform1i(gl.glGetUniformLocation(self.unpack, b'off4'), src_off // 4)
        gl.glUniform1i(gl.glGetUniformLocation(self.unpack, b'width'), src_stride // 4)
        gl.glDrawArrays(4, 0, 3)
        gl.glDisable(0x0C11)
        if PROF:
            gl.glFinish()
            self.t1 = time.perf_counter()

        gl.glBindFramebuffer(GL_FRAMEBUFFER, lines[2])
        gl.glViewport(0, 0, npairs, out_h)
        gl.glUseProgram(self.resize)
        gl.glBindTexture(GL_TEXTURE_2D, pairs[1])
        gl.glActiveTexture(0x84C1)
        gl.glBindTexture(GL_TEXTURE_2D, self.lut)
        gl.glUniform1i(gl.glGetUniformLocation(self.resize, b'pairs'), 0)
        gl.glUniform1i(gl.glGetUniformLocation(self.resize, b'lut'), 1)
        gl.glUniform1f(gl.glGetUniformLocation(self.resize, b'y0'), f0)
        gl.glUniform1f(gl.glGetUniformLocation(self.resize, b'dy'), fstep)
        gl.glUniform1i(gl.glGetUniformLocation(self.resize, b'rows'), src_h)
        gl.glDrawArrays(4, 0, 3)
        if PROF:
            gl.glFinish()
            self.t2 = time.perf_counter()

        gl.glBindFramebuffer(GL_FRAMEBUFFER, out_fbo)
        gl.glViewport(0, 0, out_stride // 4, out_h)
        gl.glUseProgram(self.pack)
        gl.glActiveTexture(0x84C0)
        gl.glBindTexture(GL_TEXTURE_2D, lines[1])
        gl.glUniform1i(gl.glGetUniformLocation(self.pack, b'pairs'), 0)
        gl.glUniform1i(gl.glGetUniformLocation(self.pack, b'npairs'), npairs)
        gl.glDrawArrays(4, 0, 3)

    def job(self, j):
        (_, _, gen, seq, src_id, src_off, src_w, src_h, src_stride, _, _, y0, step, out_idx, out_w, out_h,
         out_stride, out_bytes) = j
        if y0 & 0x80000000:
            y0 -= 1 << 32
        gl = self.gl
        t0 = time.perf_counter()
        o = self.outs.get(out_idx)
        if not o or o[1] < out_bytes or src_off & 3 or src_stride & 3 or out_stride & 3:
            return
        key = (src_w, src_h, src_stride, src_off)
        s = self.srcs.get(src_id)
        if s and s[3] != key:
            gl.glDeleteTextures(1, C.byref(s[2]))
            gl.eglDestroyImageKHR(gl.dpy, s[1])
            os.close(s[0])
            s = None
        if not s:
            fd = LIBC.ioctl(self.dev, IOC_SRC, C.byref(C.c_uint(src_id)))     # the fd is the call's result
            if fd < 0:
                raise OSError(C.get_errno(), 'source buffer %d: %s' % (src_id, os.strerror(C.get_errno())))
            # the texture starts at the buffer's first byte: the picture's offset is added in the shader
            img, tex = gl.image(fd, src_stride // 4, src_h + (src_off + src_stride - 1) // src_stride, src_stride)
            s = self.srcs[src_id] = (fd, img, tex, key)
        okey = (out_stride, out_h)
        if o[5] != okey:
            if o[4] is not None:
                gl.glDeleteFramebuffers(1, C.byref(o[4]))
                gl.glDeleteTextures(1, C.byref(o[3]))
                gl.eglDestroyImageKHR(gl.dpy, o[2])
            o[2], o[3] = gl.image(o[0], out_stride // 4, out_h, out_stride)
            o[4] = gl.fbo(o[3])
            o[5] = okey
        npairs = (src_w + 1) // 2
        f0, fstep = y0 / 65536.0, step / 65536.0
        first = max(0, int(f0) - 4)
        last = min(src_h, int(f0 + (out_h - 1) * fstep) + 6)
        pairs = self.target('pairs', npairs, src_h)
        lines = self.target('lines', npairs, out_h)

        self.passes(s[2], src_off, src_stride, pairs, lines, o[4], npairs, src_h, out_h, out_stride, f0, fstep, first, last)
        gl.glFinish()
        err = gl.glGetError()
        if err:
            self.last = 'GL error 0x%x' % err
            return
        ms = (time.perf_counter() - t0) * 1000
        if PROF:
            self.prof = [a + b for a, b in zip(self.prof, (self.t1 - t0, self.t2 - self.t1, time.perf_counter() - self.t2, 1))]
            if self.prof[3] >= 120:
                log('passes: unpack %.1f resize %.1f pack %.1f ms' % tuple(1000 * v / self.prof[3] for v in self.prof[:3]))
                self.prof = [0, 0, 0, 0]
        fcntl.ioctl(self.dev, IOC_DONE, struct.pack('4I', gen, seq, out_idx, int(ms * 1000)))
        self.n += 1
        self.ms_sum += ms
        self.ms_max = max(self.ms_max, ms)
        self.last = '%d x %d -> %d lines, %.1f ms' % (src_w, src_h, out_h, ms)

    def write_status(self):
        now = time.monotonic()
        if now - self.status_at < 1:
            return
        self.status_at = now
        st = {'frames': self.n, 'mean_ms': round(self.ms_sum / self.n, 2) if self.n else None,
              'max_ms': round(self.ms_max, 2), 'sharpness': self.sharp, 'last': self.last,
              'out_buffers': len(self.outs), 'source_buffers': len(self.srcs)}
        try:
            with open(self.status_path + '.tmp', 'w') as f:
                json.dump(st, f)
            os.replace(self.status_path + '.tmp', self.status_path)
        except OSError:
            pass
        self.read_conf()

    def run(self):
        while True:
            j = struct.unpack(JOB_FMT, os.read(self.dev, JOB_SIZE))
            if j[0] != VERSION:
                raise RuntimeError('tonemap.ko speaks version %d, this is %d' % (j[0], VERSION))
            kind = j[1]
            try:
                if kind == JOB:
                    self.job(j)
                elif kind == NEED:
                    self.need(j[17])
                elif kind == RESET:         # the capture stopped: its memory is to be free for the next
                    self.drop_srcs()
                    for idx in list(self.outs):
                        self.drop_out(idx)
            except (OSError, RuntimeError) as e:
                if str(e) != self.last:
                    log('frame not made: %s' % e)
                self.last = str(e)
            self.write_status()


# ---- the passes checked against plain arithmetic, on the GPU that will run them ----

def model_unpack(line, npairs):
    """A stored line's pairs, by the layout's definition (see the top of the file)."""
    out = []
    for p in range(npairs):
        v = 0
        for s in range(5 * p, 5 * p + 5):
            v = (v << 8) | line[(s & ~7) | (7 - (s & 7))]
        out.append(((v >> 30) & 1023, (v >> 20) & 1023, (v >> 10) & 1023, v & 1023))
    return out


def model_pack(pairs, nbytes):
    bits = 0
    n = 0
    stream = bytearray()
    for pr in pairs:
        for f in pr:
            bits = (bits << 10) | f
            n += 10
            while n >= 8:
                stream.append((bits >> (n - 8)) & 255)
                n -= 8
            bits &= (1 << n) - 1
    stream += bytes(nbytes)
    return bytes(stream[(m & ~7) | (7 - (m & 7))] for m in range(nbytes))


def selftest(gl):
    """Random lines through unpack, a resize that changes nothing, and pack:
    each pass's result read back and compared. True when all three agree."""
    w, h = 64, 24                       # pixels, lines: 160 bytes a line
    stride, npairs = 160, 32
    src = os.urandom(stride * h)
    sc = Scaler(gl, -1, '/nonexistent', '/dev/null')
    t = gl.texture()
    gl.glTexImage2D(GL_TEXTURE_2D, 0, 0x8058, stride // 4, h, 0, GL_RGBA, 0x1401, src)
    pairs = sc.target('pairs', npairs, h)
    lines = sc.target('lines', npairs, h)
    ot = gl.texture()
    gl.glTexImage2D(GL_TEXTURE_2D, 0, 0x8058, stride // 4, h, 0, GL_RGBA, 0x1401, None)
    ofbo = gl.fbo(ot)
    sc.passes(t, 0, stride, pairs, lines, ofbo, npairs, h, h, stride, 0.0, 1.0, 0, h)
    gl.glFinish()
    ok = True

    def read_u16(fbo):
        buf = (C.c_uint * (npairs * h * 4))()
        gl.glBindFramebuffer(GL_FRAMEBUFFER, fbo)
        gl.glReadPixels(0, 0, npairs, h, GL_RGBA_INTEGER, 0x1405, buf)
        return list(buf)
    want = [f for y in range(h) for pr in model_unpack(src[y * stride:(y + 1) * stride], npairs) for f in pr]
    got = read_u16(pairs[2])
    if got != want:
        ok = False
        log('selftest: unpack differs at %d of %d numbers' % (sum(a != b for a, b in zip(got, want)), len(want)))
    got = read_u16(lines[2])
    if got != [v * 32 for v in want]:
        ok = False
        log('selftest: resize by 1 differs at %d numbers' % sum(a != b * 32 for a, b in zip(got, want)))
    buf = (C.c_ubyte * (stride * h))()
    gl.glBindFramebuffer(GL_FRAMEBUFFER, ofbo)
    gl.glReadPixels(0, 0, stride // 4, h, GL_RGBA, 0x1401, buf)
    if bytes(buf) != src:
        ok = False
        log('selftest: pack differs at %d of %d bytes' % (sum(a != b for a, b in zip(bytes(buf), src)), len(src)))
    want_pack = b''.join(model_pack(model_unpack(src[y * stride:(y + 1) * stride], npairs), stride) for y in range(h))
    if want_pack != src:
        ok = False
        log('selftest: the model does not give a line back')
    log('selftest: %s' % ('passed' if ok else 'FAILED'))
    return ok


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--conf', default='/run/symphonyvp/scale.conf')
    ap.add_argument('--status', default='/run/symphonyvp/scale.json')
    ap.add_argument('--selftest', action='store_true', help='check the passes on this GPU and leave')
    a = ap.parse_args()
    if a.selftest:
        sys.exit(0 if selftest(GL()) else 1)
    dev = os.open(DEVICE, os.O_RDWR)
    gl = GL()
    log('%s, %s' % (gl.glGetString(0x1F01).decode(), gl.glGetString(0x1F02).decode().split()[2]))
    Scaler(gl, dev, a.conf, a.status).run()


if __name__ == '__main__':
    main()
