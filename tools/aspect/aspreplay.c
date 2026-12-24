/* SPDX-License-Identifier: GPL-2.0-or-later */
/* aspreplay - src/tonemap/aspect_math.h over readings recorded on a box
 * (tools/aspect/asprec.py: tonemap.ko's aspect_reads, "<seq> <t> <b> <l> <r>
 * [<et> <eb> <el> <er>]" or "<seq> black" a line): every switch the look-ahead
 * decision makes on them, so a change to its rules is checked on whole films
 * without playing them again.
 *
 *   cc -O2 -I tests/tonemap_host -I src/tonemap -o aspreplay tools/aspect/aspreplay.c
 *   aspreplay <reads> <frame w> <frame h> [hold 4] [ahead 25] [narrow 0]
 *
 * A reading file starts where its picture does: the module starts again on a
 * new signal, and so does this at a count that goes back. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "linux/types.h"
#include "aspect_math.h"
int main(int c, char **v){
	FILE *f = fopen(v[1], "r"); char line[128]; struct asp_state s; u32 from, n = 0, sw = 0;
	u32 w = atoi(v[2]), h = atoi(v[3]), hold = c > 4 ? atoi(v[4]) : 4, ahead = c > 5 ? atoi(v[5]) : 25;
	u32 first = 0, last = 0;
	memset(&s, 0, sizeof(s));
	while (fgets(line, sizeof(line), f)) {
		struct asp_reading rd = { true, false, w, h, 0, 0, 0, 0 }; u32 seq, r;
		if (strstr(line, "black")) { sscanf(line, "%u", &seq); rd.black = true; }
		else { unsigned e[4] = {0,0,0,0}; int k = sscanf(line, "%u %u %u %u %u %u %u %u %u", &seq, &rd.t, &rd.b, &rd.l, &rd.r, &e[0], &e[1], &e[2], &e[3]);
			if (k < 5) continue; if (k == 9) for (int i = 0; i < 4; i++) rd.edge[i] = e[i]; }
		if (n && seq < last) { memset(&s, 0, sizeof(s)); printf("-- reset at %u\n", seq); }
		if (!n++) first = seq;
		last = seq;
		r = asp_step(&s, seq, &rd, hold, ahead, 144, c > 6 && atoi(v[6]), &from);
		if (r) { sw++; printf("switch %u from seq %u (+%u = %.1f s at 24) decided %u; reading %u %u %u %u\n", r, from, from - first, (from - first) / 23.976, seq, rd.t, rd.b, rd.l, rd.r); }
	}
	printf("%u readings, %u switches\n", n, sw);
	return 0;
}
