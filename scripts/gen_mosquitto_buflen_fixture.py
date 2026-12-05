#!/usr/bin/env python3
"""Regenerate tests/fixtures/mosquitto_reader_buflen.json from mosquitto's
OWN line reader, compiled — never hand-pick the shapes (SEC-3/B r13: four
review rounds found the same gap — a bounded, chosen set of shapes leaves the
port unpinned one step past its edge).

    gcc -O1 -o /tmp/harness tests/fixtures/mosquitto_reader_harness.c
    scripts/gen_mosquitto_buflen_fixture.py --harness /tmp/harness          # write
    scripts/gen_mosquitto_buflen_fixture.py --harness /tmp/harness --check  # diff only

The harness (committed beside the fixture) is ``fgets_extending`` verbatim
from mosquitto 2.0.21 + the conf.c:750-761 loop; it prints
``<final buflen> <parsed lines> <returned_past>`` and then every parsed line.
tests/test_mosquitto_reader_vs_c.py compiles it and runs ``--check`` (gcc
present), so the fixture can never drift from the C silently.

EVERY row stores, measured on the harness: ``buflen``, ``lines``,
``returned_past`` and ``digest`` — the parsed lines' CONTENT (Fable r5 F1:
14 wrong ports passed a fixture that stored only line counts) — plus the
input's ``sha`` (a recipe or a ``random`` that builds other bytes fails
loudly, never tests unmeasured input). Four blocks:
- ``cases``: one NUL-free unterminated line per length (the floor's witness).
- ``nul_cases``: a grid over the NUL fast-forward — segment lengths at the
  1000-byte boundaries, counts straddling the floor, tails, a pre-grown
  buffer, a skipped ``#`` NUL line.
- ``random_cases``: seeded random inputs OUTSIDE any grid.
- ``boundary_cases`` (r5 F1): shapes placed from the READER'S STATE, not
  from lengths — the buffer each line enters with is MEASURED first, then a
  NUL at buflen-2/-1/0/+1 of each read; a NUL as a line's first byte with a
  grown buffer carried past it; EOLs (LF, CRLF split across a read,
  lone CR) at the same edges; NUL-line remainders and tails ≡ 0 (mod 1000);
  segments and tails ≥ 7000 straddling the floor.
"""
import argparse
import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
import utils.mosquitto_conf_scan as sc  # noqa: E402

OUT = REPO / "tests" / "fixtures" / "mosquitto_reader_buflen.json"
SURE = sc._REALLOC_SURE
STEP = sc._BUF_STEP
CAP = sc._MAX_CONF_BYTES

NUL_FREE_LENS = (list(range(0, 6)) + list(range(995, 1006)) + list(range(1995, 2006))
                 + list(range(2995, 3006)) + list(range(3095, 3101))
                 + [4193998, 4193999, 4194000, 4194303, 4194304, 4194998, 4194999])
SEGS = (0, 1, 998, 999, 1000, 1001, 1999, 2000, 2001)
TAILS = (0, 999, 1000, 1001, 2000, 2001, 3001)
RANDOM_SEEDS = range(1, 301)

#: boundary block — a lead line and the buffer mosquitto enters the NEXT line
#: with. The generator MEASURES each entry buffer on the harness before
#: placing anything on it (a wrong value here refuses; nothing is written).
LEAD_ENTRY = {0: 1000, 999: 2000, 6500: 7000}
READS = (0, 1, 2, 6)                 # which fgets of the line the edge belongs to
EDGE = (-2, -1, 0, 1)                # byte offset from that read's last byte + 1
NUL_RUNS = (0, 999, 1000, 7000)      # bytes between the NUL and the line's LF
NUL_BODIES = ("end", "open", "lines", "crlf")
EOL_FIRST = (0, 1, 6)
EOL_ENDS = ("\n", "\r\n", "\r", "")
EOL_NEXT = (0, 999, 1000)
EOL_NEXT_ENDS = ("\n", "\r\n", "")
LONG_SEGS = (7000, 7998, 7999, 8000, 9999, 10000, 20999)
LONG_TAILS = (0, 7000, 7001, 9999, 10000)
NULFIRST_NEXT = ("", "q", "q\n", "b" * 1500 + "\nq", "a\x00\n" + "x" * 999)


def lines_digest(lines) -> str:
    """THE content digest (writer + test share it): every parsed line + LF,
    sha256, 16 hex. A parsed line never holds a NUL or an LF, so it is exact."""
    return hashlib.sha256(b"".join(ln + b"\n" for ln in lines)).hexdigest()[:16]


def input_sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


#: harness self-check: (input, (buflen, lines, past), parsed lines) from the
#: mosquitto reader's arithmetic; a harness that disagrees writes nothing
_KNOWN = [(b"z" * 999, (2000, 0, 0), []),
          (b"z" * 998, (1000, 1, 0), [b"z" * 998]),
          (b"#c\nab\r\n\r\nq \x00r\nzz", (2000, 2, 0), [b"ab", b"q "]),
          (b"a\x00\n" + b"\n" * 4194 + b"x", (4196000, 1, 1), [b"a"])]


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
    """THE random recipe (writer + reader share it; sha pins the bytes)."""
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
        if reads + cost > target // STEP or len(out) + n > CAP - 8000:
            break
        out += _segment(r, n) + b"\n"
        reads += cost
    out += _segment(r, r.choice((0, r.randint(0, 6000),
                                 max(0, r.randint(0, 5) * STEP + r.choice((-1, 0, 1))))))
    return bytes(out)


def _lead(lead: int) -> bytes:
    return b"y" * lead + b"\n" if lead else b""


def _edge(lead: int, j: int, d: int) -> int:
    """Offset in the line of read j's last byte + 1 + d. The line's first
    fgets reads entry-1 bytes, every later one 1000 (misc_mosq.c:263,273-274)."""
    return LEAD_ENTRY[lead] - 1 + STEP * j + d


def _long_k(seg: int) -> int:
    """Placement only: the segment count that brings the reads to the floor."""
    return (SURE - STEP) // (STEP * ((seg + STEP) // STEP))


def boundary_input(c: dict) -> bytes:
    """THE boundary recipe (writer + test share it) — one row's bytes."""
    kind = c["kind"]
    if kind == "nulpos":                    # a NUL at an edge of the reader's buffer
        p = _edge(c["lead"], c["j"], c["d"])
        line = (c["first"].encode() + b"a" * (p - 1) if p else b"") + b"\x00" + b"z" * c["r"]
        body = {"end": b"\n", "open": b"",
                "lines": b"\nq\n" + b"z" * 999 + b"\n" + b"x" * 1000,
                "crlf": b"\n" + b"z" * 998 + b"\r\n" + b"x" * 999}[c["body"]]
        return _lead(c["lead"]) + line + body
    if kind == "nulfirst":                  # a NUL as a line's FIRST byte: slen 0, the
        #                                     buffer carried on unchanged (mutation, r5 fold)
        return (_lead(c["lead"]) + b"\x00" + b"z" * c["r"] + (b"\n" if c["eol"] else b"")
                + c["next"].encode())
    if kind == "eol":                       # an EOL at an edge, the buffer carried on
        n = _edge(0, c["j"], c["d"])
        out = b"b" * n + c["e1"].encode()
        if c["e1"]:
            out += b"c" * c["n2"] + c["e2"].encode()
            if c["nul"]:
                out += b"a\x00\n" + b"x" * 999
        return out
    if kind == "long":                      # segments / tails >= 7000 around the floor
        return b"a\x00\n" + (b"z" * c["seg"] + b"\n") * c["k"] + b"x" * c["tail"]
    raise ValueError(kind)


def boundary_grid():
    for lead in LEAD_ENTRY:
        for first in (("a", "#") if lead == 0 else ("a",)):
            for j in READS:
                for d in EDGE:
                    for r in NUL_RUNS:
                        for body in NUL_BODIES:
                            yield dict(kind="nulpos", lead=lead, first=first, j=j, d=d,
                                       r=r, body=body)
    for lead in LEAD_ENTRY:
        for r in NUL_RUNS:
            for eol in (0, 1):
                for nxt in (NULFIRST_NEXT if eol else ("",)):
                    yield dict(kind="nulfirst", lead=lead, r=r, eol=eol, next=nxt)
    for j in EOL_FIRST:
        for d in EDGE:
            for e1 in EOL_ENDS:
                if not e1:
                    yield dict(kind="eol", j=j, d=d, e1=e1, n2=0, e2="", nul=0)
                    continue
                for n2 in EOL_NEXT:
                    for e2 in EOL_NEXT_ENDS:
                        for nul in (0, 1):
                            yield dict(kind="eol", j=j, d=d, e1=e1, n2=n2, e2=e2, nul=nul)
    for seg in LONG_SEGS:
        k_ok = _long_k(seg)
        for k in (1, k_ok - 1, k_ok, k_ok + 1):
            for tail in LONG_TAILS:
                c = dict(kind="long", seg=seg, k=k, tail=tail)
                if len(boundary_input(c)) <= CAP:      # past the cap the scan never reads
                    yield c


def _measure(harness: str, data: bytes, path: Path):
    """(buflen, lines, returned_past, digest) — the parsed lines are the
    harness's own output, framed by LF; their count must match its header."""
    path.write_bytes(data)
    try:
        out = subprocess.run([harness, str(path), str(SURE)], capture_output=True,
                             timeout=120, check=True).stdout
    finally:
        path.unlink()                   # thousands of inputs, up to 4 MiB each: never kept
    head, _, body = out.partition(b"\n")
    nums = head.split()
    if len(nums) != 3:
        raise SystemExit(f"harness printed {head!r}, want 3 integers — nothing written")
    buflen, n, past = (int(x) for x in nums)
    if body and not body.endswith(b"\n"):
        raise SystemExit("harness line output not LF-terminated — nothing written")
    lines = body[:-1].split(b"\n") if body else []
    if len(lines) != n or any(b"\x00" in ln for ln in lines):
        raise SystemExit(f"harness printed {len(lines)} lines, header says {n} — nothing written")
    return buflen, n, past, lines


def _row(params: dict, data: bytes, m) -> dict:
    buflen, n, past, lines = m
    return dict(params, sha=input_sha(data), buflen=buflen, lines=n,
                returned_past=past, digest=lines_digest(lines))


def build(harness: str) -> str:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        def run(inputs):
            """Measure every input, in order, a private file per input."""
            def one(ix):
                return _measure(harness, inputs[ix], tmp / f"in{ix}.conf")
            with ThreadPoolExecutor(max_workers=os.cpu_count() or 2) as ex:
                return list(ex.map(one, range(len(inputs))))

        for (data, want, lines), got in zip(_KNOWN, run([k[0] for k in _KNOWN])):
            if got != (*want, lines):
                raise SystemExit(f"harness self-check failed: {got[:3]} != {want} — nothing written")
        for lead, entry in LEAD_ENTRY.items():   # the boundary block's placement, measured
            got = run([_lead(lead) + b"q"])[0][0]
            if got != entry:
                raise SystemExit(f"lead {lead}: entry buffer {got} != {entry} — nothing written")

        def block(params_list, recipe):
            inputs = [recipe(p) for p in params_list]
            return [_row(p, d, m) for p, d, m in zip(params_list, inputs, run(inputs))]

        cases = block([dict(len=n) for n in NUL_FREE_LENS], lambda p: b"z" * p["len"])
        nul_cases = block(list(nul_grid()), lambda p: nul_input(**p))
        random_cases = block([dict(seed=s) for s in RANDOM_SEEDS],
                             lambda p: random_input(p["seed"]))
        boundary_cases = block(list(boundary_grid()), boundary_input)
    long_rows = [c for c in boundary_cases if c["kind"] == "long"]
    for name, rows in (("nul_cases", nul_cases), ("random_cases", random_cases),
                       ("boundary_cases long", long_rows)):
        past = sum(c["returned_past"] for c in rows)
        if not 0 < past < len(rows):
            raise SystemExit(f"{name}: {past}/{len(rows)} past the floor — "
                             "one side of the floor unexercised; nothing written")
    doc = {
        "_source": ("mosquitto 2.0.21 lib/misc_mosq.c fgets_extending + conf.c:750-761 "
                    "loop, compiled verbatim: tests/fixtures/mosquitto_reader_harness.c, "
                    "via scripts/gen_mosquitto_buflen_fixture.py. sha = the input's "
                    "sha256 (16 hex), buflen = final buffer, lines = lines parsed, "
                    "returned_past = the reader returned a line through a buffer past "
                    "_REALLOC_SURE, digest = lines_digest(the parsed lines)."),
        "realloc_sure": SURE,
        "cases": cases,
        "nul_cases": nul_cases,
        "random_cases": random_cases,
        "boundary_cases": boundary_cases,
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
    tmp = OUT.with_name(OUT.name + f".tmp{os.getpid()}")
    tmp.write_text(text)
    os.replace(tmp, OUT)                                # never a half-written fixture
    doc = json.loads(text)
    print(" + ".join(f"{len(doc[k])} {k}" for k in
                     ("cases", "nul_cases", "random_cases", "boundary_cases")) + f" -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
