/*
 * mosquitto line-reader harness — the WRITER of
 * tests/fixtures/mosquitto_reader_buflen.json (scripts/gen_mosquitto_buflen_fixture.py).
 *
 * fgets_extending() below is copied verbatim from eclipse-mosquitto v2.0.21
 * lib/misc_mosq.c:247-282 — Copyright (c) 2009-2020 Roger Light and others,
 * dual-licensed EPL-2.0 / EDL-1.0 (BSD-3-Clause). Do NOT edit it; re-copy it
 * from the pinned tag if mosquitto is re-pinned.
 * main() is ours: the src/conf.c:750-761 loop over ONE file, printing
 *   "<final buflen> <parsed lines> <returned_past>" + every parsed line
 * where returned_past = fgets_extending returned a line while buflen > argv[2].
 *
 *   gcc -O1 -o harness tests/fixtures/mosquitto_reader_harness.c
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
char *fgets_extending(char **buf, int *buflen, FILE *stream)
{
	char *rc;
	char endchar;
	int offset = 0;
	char *newbuf;
	size_t len;

	if(stream == NULL || buf == NULL || buflen == NULL || *buflen < 1){
		return NULL;
	}

	do{
		rc = fgets(&((*buf)[offset]), (*buflen)-offset, stream);
		if(feof(stream) || rc == NULL){
			return rc;
		}

		len = strlen(*buf);
		if(len == 0){
			return rc;
		}
		endchar = (*buf)[len-1];
		if(endchar == '\n'){
			return rc;
		}
		/* No EOL char found, so extend buffer */
		offset = (*buflen)-1;
		*buflen += 1000;
		newbuf = realloc(*buf, (size_t)*buflen);
		if(!newbuf){
			return NULL;
		}
		*buf = newbuf;
	}while(1);
}

/* instrumented main: stdout is "<buflen> <parsed_lines> <returned_past>\n"
   then every parsed line followed by "\n" (a parsed line is a C string
   stripped of trailing CR/LF, so it holds no NUL and no LF — the framing is
   exact). returned_past = fgets_extending returned non-NULL while
   buflen > argv[2]. Usage: harness <file> <floor>; rc 2 on a usage error. */
int main(int argc, char **argv){
	FILE *fptr;
	long floor_;
	int buflen = 1000; char *b; char **buf; size_t slen;
	int lines = 0, past = 0;
	char *store = NULL; size_t used = 0, cap = 0;
	if(argc != 3){ fprintf(stderr, "usage: %s <file> <floor>\n", argv[0]); return 2; }
	fptr = fopen(argv[1], "rt");
	floor_ = atol(argv[2]);
	b = malloc(buflen); buf = &b;
	if(!fptr || !b){ printf("E\n"); return 1; }
	while(fgets_extending(buf, &buflen, fptr)){
		if(buflen > floor_) past = 1;
		if((*buf)[0] != '#' && (*buf)[0] != 10 && (*buf)[0] != 13){
			slen = strlen(*buf);
			if(slen == 0){ continue; }
			while((*buf)[slen-1] == 10 || (*buf)[slen-1] == 13){
				(*buf)[slen-1] = 0; slen = strlen(*buf); if(slen == 0){ break; }
			}
			if(slen){
				lines++;
				if(used + slen + 1 > cap){
					char *grown;
					cap = (used + slen + 1) * 2;
					grown = realloc(store, cap);
					if(!grown){ printf("E\n"); return 1; }
					store = grown;
				}
				memcpy(store + used, *buf, slen);
				store[used + slen] = '\n';
				used += slen + 1;
			}
		}
	}
	printf("%d %d %d\n", buflen, lines, past);
	if(used) fwrite(store, 1, used, stdout);
	fclose(fptr); free(b); free(store);
	return 0;
}
