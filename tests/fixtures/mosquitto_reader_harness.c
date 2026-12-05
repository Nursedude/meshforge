/*
 * mosquitto line-reader harness — the WRITER of
 * tests/fixtures/mosquitto_reader_buflen.json (scripts/gen_mosquitto_buflen_fixture.py).
 *
 * fgets_extending() below is copied verbatim from eclipse-mosquitto v2.0.21
 * lib/misc_mosq.c:247-282 — Copyright (c) 2009-2020 Roger Light and others,
 * dual-licensed EPL-2.0 / EDL-1.0 (BSD-3-Clause). Do NOT edit it; re-copy it
 * from the pinned tag if mosquitto is re-pinned.
 * main() is ours: the src/conf.c:750-761 loop over ONE file, printing
 *   "<final buflen> <parsed lines> <returned_past>"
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

/* instrumented main: stdout "<buflen> <parsed_lines> <returned_past>" where
   returned_past = fgets_extending returned non-NULL while buflen > argv[2] */
int main(int argc, char **argv){
	FILE *fptr = fopen(argv[1], "rt");
	long floor_ = atol(argv[2]);
	int buflen = 1000; char *b = malloc(buflen); char **buf=&b; size_t slen;
	int lines = 0, past = 0;
	if(!fptr){ printf("E\n"); return 1; }
	while(fgets_extending(buf, &buflen, fptr)){
		if(buflen > floor_) past = 1;
		if((*buf)[0] != '#' && (*buf)[0] != 10 && (*buf)[0] != 13){
			slen = strlen(*buf);
			if(slen == 0){ continue; }
			while((*buf)[slen-1] == 10 || (*buf)[slen-1] == 13){
				(*buf)[slen-1] = 0; slen = strlen(*buf); if(slen == 0){ break; }
			}
			if(slen) lines++;
		}
	}
	printf("%d %d %d\n", buflen, lines, past);
	fclose(fptr); free(b);
	return 0;
}
