/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host stand-in for the kernel's linux/types.h and the helpers the module's
 * pure headers use (tests/test_tonemap_logic.py). */
#ifndef VP_HOST_TYPES_H
#define VP_HOST_TYPES_H
#include <stdint.h>
#include <stdbool.h>
typedef uint8_t u8, __u8;
typedef uint16_t u16, __u16;
typedef uint32_t u32, __u32;
typedef uint64_t u64, __u64;
typedef int8_t s8, __s8;
typedef int16_t s16, __s16;
typedef int32_t s32, __s32;
typedef int64_t s64, __s64;
#define min(a, b) ((a) < (b) ? (a) : (b))
#define max(a, b) ((a) > (b) ? (a) : (b))
#define min_t(t, a, b) ((t)(a) < (t)(b) ? (t)(a) : (t)(b))
#define max_t(t, a, b) ((t)(a) > (t)(b) ? (t)(a) : (t)(b))
#define clamp(v, lo, hi) min(max(v, lo), hi)
#define fls vp_host_fls		/* the C library of some hosts has its own */
static inline int fls(unsigned int x) { return x ? 32 - __builtin_clz(x) : 0; }
#endif
