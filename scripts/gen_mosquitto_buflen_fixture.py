#!/usr/bin/env python3
"""Regenerate tests/fixtures/mosquitto_reader_buflen.json from mosquitto's
OWN line reader, compiled — never hand-pick the shapes (SEC-3/B r13: three
review rounds found the same gap — a bounded, chosen set of shapes leaves the
port's counting unpinned one step past its edge).

    gcc -O1 -o /tmp/harness tests/fixtures/mosquitto_reader_harness.c
    scripts/gen_mosquitto_buflen_fixture.py --harness /tmp/harness          # write
    scripts/gen_mosquitto_buflen_fixture.py --harness /tmp/harness --check  # diff only

The harness (committed beside the fixture) is ``fgets_extending`` verbatim
from mosquitto 2.0.21 + the conf.c:750-761 loop; it prints
``<final buflen> <parsed lines> <returned_past>``.

Three blocks, every value measured on the harness:
- ``cases``: one NUL-free unterminated line per length (the floor's witness).
- ``nul_cases``: a grid over the NUL fast-forward — segment lengths at the
  1000-byte boundaries, counts straddling the floor, tails, a pre-grown
  buffer, a skipped ``#`` NUL line.
- ``random_cases``: seeded random inputs OUTSIDE any grid — several NULs,
  a NUL past the first chunk, CR, mixed and long segments/tails/leads; a
  third placed near the floor. Each stores its seed and the input's sha256,
  so a Python whose ``random`` differs fails LOUDLY, never tests other bytes.
"""
import argparse
import hashlib
import json
import random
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
RANDOM_SEEDS = range(1, 301)
#: harness self-check vectors (input, floor) -> expected output, from the
#: mosquitto reader's arithmetic; a harness that disagrees writes nothing
_KNOWN = [(b"z" * 999, (2000, 0, 0)), (b"z" * 998, (1000, 1, 0)),
          (b"a\x00\n" + b"\n" * 4194 + b"x", (4196000, 1, 1))]


def nul_input(lead: int, first: str, nulrun: int, seg: int, k: int, tail: int) -> bytes:
    """THE grid recipe — the test imports this, so writer and reader share it."""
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


def _seg_len(r: random.Random) -> int:
    if r.random() < 0.5:
        return max(0, r.randint(0, 6) * STEP + r.choice((-2, -1, 0, 1, 2)))
    return r.randint(0, 6500)


def _segment(r: random.Random, n: int) -> bytes:
    """n bytes of segment, sometimes with a CR or an extra NUL inside."""
    s = bytearray(b"z" * n)
    for _ in range(r.choice((0, 0, 1, 2))):
        if n:
            s[r.randrange(n)] = r.choice((0x00, 0x0D))
    return bytes(s)


def random_input(seed: int) -> bytes:
    """THE random recipe (writer + reader share it; sha256 pins the bytes)."""
    r = random.Random(seed)
    out = bytearray()
    for _ in range(r.choice((0, 0, 1, 2, 3))):            # lead lines, any length
        out += _segment(r, r.choice((r.randint(0, 900), r.randint(900, 6000)))) + b"\n"
    out += r.choice((b"a", b"#", b"\r", b"b")) + b"z" * r.choice((0, r.randint(0, 3500)))
    out += b"\x00" + _segment(r, r.randint(0, 3500)) + b"\n"   # NUL possibly past chunk 1
    near = seed % 3 == 0                                       # a third near the floor
    target = SURE + r.randint(-6000, 6000) if near else r.randint(2000, 60000)
    reads = 0
    while True:
        n = _seg_len(r)
        cost = (n + STEP) // STEP                              # placement only (r4 F4)
        if reads + cost > target // STEP or len(out) + n > sc._MAX_CONF_BYTES - 8000:
            break
        out += _segment(r, n) + b"\n"
        reads += cost
    out += _segment(r, r.choice((0, r.randint(0, 6000),
                                 max(0, r.randint(0, 5) * STEP + r.choice((-1, 0, 1))))))
    return bytes(out)


def _measure(harness: str, data: bytes, tmp: Path):
    f = tmp / "in.conf"
    f.write_bytes(data)
    out = subprocess.run([harness, str(f), str(SURE)], capture_output=True,
                         text=True, timeout=60, check=True).stdout.split()
    if len(out) != 3:
        raise SystemExit(f"harness printed {out!r}, want 3 integers — nothing written")
    return tuple(int(x) for x in out)


def build(harness: str) -> str:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        for data, want in _KNOWN:
            got = _measure(harness, data, tmp)
            if got != want:
                raise SystemExit(f"harness self-check failed: {got} != {want} — nothing written")
        cases = []
        for n in NUL_FREE_LENS:
            b, ln, _ = _measure(harness, b"z" * n, tmp)
            cases.append(dict(len=n, buflen=b, lines=ln))
        nul_cases = []
        for c in nul_grid():
            b, ln, past = _measure(harness, nul_input(**c), tmp)
            nul_cases.append(dict(c, buflen=b, lines=ln, returned_past=past))
        random_cases = []
        for seed in RANDOM_SEEDS:
            data = random_input(seed)
            b, ln, past = _measure(harness, data, tmp)
            random_cases.append(dict(seed=seed, sha256=hashlib.sha256(data).hexdigest(),
                                     buflen=b, lines=ln, returned_past=past))
    for name, block in (("nul_cases", nul_cases), ("random_cases", random_cases)):
        past = sum(c["returned_past"] for c in block)
        if not 0 < past < len(block):
            raise SystemExit(f"{name}: {past}/{len(block)} past the floor — "
                             "one side of the floor unexercised; nothing written")
    doc = {
        "_source": ("mosquitto 2.0.21 lib/misc_mosq.c fgets_extending + conf.c:750-761 "
                    "loop, compiled verbatim: tests/fixtures/mosquitto_reader_harness.c, "
                    "via scripts/gen_mosquitto_buflen_fixture.py. buflen = final buffer, "
                    "lines = lines parsed, returned_past = the reader returned a line "
                    "through a buffer past _REALLOC_SURE."),
        "realloc_sure": SURE,
        "cases": cases,
        "nul_cases": nul_cases,
        "random_cases": random_cases,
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
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--harness", required=True, help="path to the compiled harness")
    ap.add_argument("--check", action="store_true",
                    help="regenerate and compare with the committed fixture; write nothing")
    a = ap.parse_args()
    harness = str(Path(a.harness).resolve())           # never a PATH lookup (r4 F5)
    text = build(harness)
    if a.check:
        same = OUT.read_text() == text
        print("fixture matches the harness" if same else "fixture DIFFERS from the harness")
        return 0 if same else 1
    OUT.write_text(text)
    doc = json.loads(text)
    print(f"{len(doc['cases'])} NUL-free + {len(doc['nul_cases'])} grid + "
          f"{len(doc['random_cases'])} random cases -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
