/* SPDX-License-Identifier: GPL-2.0-or-later */
/* Host stand-in for linux/ioctl.h (tonemap_uapi.h's request numbers), for
 * hosts without the kernel's headers (tests/test_tonemap_logic.py). */
#ifndef VP_HOST_IOCTL_H
#define VP_HOST_IOCTL_H
#ifndef _IOC
#define _IOC(dir, type, nr, size) (((dir) << 30) | ((size) << 16) | ((type) << 8) | (nr))
#define _IOW(type, nr, t) _IOC(1U, (type), (nr), sizeof(t))
#define _IOR(type, nr, t) _IOC(2U, (type), (nr), sizeof(t))
#define _IOWR(type, nr, t) _IOC(3U, (type), (nr), sizeof(t))
#endif
#endif
