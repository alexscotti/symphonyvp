# SPDX-License-Identifier: GPL-2.0-or-later
CFLAGS ?= -O2 -Wall -Wextra
vpin: vpin.c logic.h include/amlogic/tvin.h
	$(CC) $(CFLAGS) -Iinclude -I/usr/include/libdrm -static -o $@ vpin.c -lm
clean:
	rm -f vpin
