#!/usr/bin/env python3
"""Regenerate tests/fixtures/mosquitto_reader_buflen.json from mosquitto's
OWN line reader, compiled — never hand-pick the shapes (SEC-3/B r13: two
review rounds found the same gap because the fixture's shapes were chosen,
not swept).

The harness is ``fgets_extending`` (mosquitto 2.0.21 lib/misc_mosq.c:247-282)
copied verbatim, plus a main() that walks the conf.c:750-761 loop over one
file and prints ``<final buflen> <parsed lines> <returned_past>`` where
returned_past = the reader returned a line while buflen > argv[2]. Usage:

    gcc -O1 -o harness harness.c
    scripts/gen_mosquitto_buflen_fixture.py --harness ./harness

What the grid sweeps (the NUL fast-forward's whole input space, by class):
segment length at every 1000-byte boundary (0, 1, 998..1001, 1999..2001),
segment counts straddling the realloc floor, tails at the same boundaries,
a lead line that pre-grows the buffer, and a NUL line the parser SKIPS
(``#``) next to one it parses (``a``).
"""
import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import utils.mosquitto_conf_scan as sc  # noqa: E402

OUT = REPO / "tests" / "fixtures" / "mosquitto_reader_buflen.json"
SURE = sc._REALLOC_SURE
STEP = sc._BUF_STEP

NUL_FREE_LENS = (list(range(0, 6)) + list(range(995, 1006)) + list(range(1995, 2006))
                 + list(range(2995, 3006)) + list(range(3095, 3101))
                 + [4193998, 4193999, 4194000, 4194303, 4194304, 4194998, 4194999])
SEGS = (0, 1, 998, 999, 1000, 1001, 1999, 2000, 2001)
TAILS = (0, 999, 1000, 1001, 2000, 2001, 3001)


def nul_input(lead: int, first: str, nulrun: int, seg: int, k: int, tail: int) -> bytes:
    """THE one recipe — the test imports this, so writer and reader share it."""
    head = b"y" * lead + b"\n" if lead else b""
    body = (b"z" * seg + b"\n") * k
    return head + first.encode() + b"\x00" + b"z" * nulrun + b"\n" + body + b"x" * tail


def nul_grid():
    for lead in (0, 1500):
        for first in ("a", "#"):
            for nulrun in ((0, 999) if (lead, first) == (0, "a") else (0,)):
                for seg in SEGS:
                    start = STEP * 2 if lead else STEP
                    k_ok = (SURE - start) // (STEP * ((seg + STEP) // STEP))
                    for k in (1, k_ok - 2, k_ok - 1, k_ok, k_ok + 1):
                        for tail in TAILS:
                            yield dict(lead=lead, first=first, nulrun=nulrun,
                                       seg=seg, k=k, tail=tail)


def measure(harness: str, data: bytes, tmp: Path):
    f = tmp / "in.conf"
    f.write_bytes(data)
    out = subprocess.run([harness, str(f), str(SURE)], capture_output=True,
                         text=True, timeout=60, check=True).stdout.split()
    buflen, lines, past = (int(x) for x in out)
    return buflen, lines, past


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--harness", required=True, help="compiled fgets_extending harness")
    a = ap.parse_args()
    cases, nul_cases = [], []
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for n in NUL_FREE_LENS:
            b, ln, _ = measure(a.harness, b"z" * n, tmp)
            cases.append(dict(len=n, buflen=b, lines=ln))
        for c in nul_grid():
            b, ln, past = measure(a.harness, nul_input(**c), tmp)
            nul_cases.append(dict(c, buflen=b, lines=ln, returned_past=past))
    doc = {
        "_source": ("mosquitto 2.0.21 lib/misc_mosq.c fgets_extending + conf.c:750-761 "
                    "loop, compiled verbatim (gcc/glibc), via "
                    "scripts/gen_mosquitto_buflen_fixture.py. cases: one unterminated "
                    "NUL-free line of L bytes. nul_cases: gen script nul_input(). "
                    "buflen = final buffer, lines = lines parsed, returned_past = the "
                    "reader returned a line through a buffer past _REALLOC_SURE."),
        "realloc_sure": SURE,
        "cases": cases,
        "nul_cases": nul_cases,
    }
    lines = ["{"]
    for i, (k, v) in enumerate(doc.items()):
        end = "," if i < len(doc) - 1 else ""
        if isinstance(v, list):
            body = ",\n".join("    " + json.dumps(x) for x in v)
            lines.append(f'  "{k}": [\n{body}\n  ]{end}')
        else:
            lines.append(f"  {json.dumps(k)}: {json.dumps(v)}{end}")
    lines.append("}")
    OUT.write_text("\n".join(lines) + "\n")
    past = sum(c["returned_past"] for c in nul_cases)
    print(f"{len(cases)} NUL-free + {len(nul_cases)} NUL cases "
          f"({past} returned past the floor) -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
