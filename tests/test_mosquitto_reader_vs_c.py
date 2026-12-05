"""SEC-3/B r13 N1: the ported mosquitto line reader vs mosquitto's OWN reader,
compiled (tests/fixtures/mosquitto_reader_harness.c → the fixture, via
scripts/gen_mosquitto_buflen_fixture.py).

Every fixture row pins the final buffer, the parsed-line COUNT and the parsed
lines' CONTENT (digest) — Fable r5 F1: 14 of 89 wrong ports passed while the
fixture stored only counts. Moved here from test_broker_sibling_listeners.py
so the fixture's consumers live in one file beside its writer's check.
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

import utils.mosquitto_conf_scan as sc  # noqa: E402

_REPO = Path(__file__).resolve().parent.parent
_FIXTURE = Path(__file__).parent / "fixtures" / "mosquitto_reader_buflen.json"
_HARNESS_C = Path(__file__).parent / "fixtures" / "mosquitto_reader_harness.c"
_GEN = _REPO / "scripts" / "gen_mosquitto_buflen_fixture.py"


def _doc():
    return json.loads(_FIXTURE.read_text())


def _rows(key):
    return _doc()[key]


def _gen():
    """The generator's own recipes — writer and reader share ONE of each."""
    spec = importlib.util.spec_from_file_location("gen_mosquitto_buflen_fixture", _GEN)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _assert_like_c(gen, data: bytes, row: dict):
    """The port on ``data`` does what the compiled C did: UNKNOWN when the C
    reader returned a line through a buffer past the floor (r3 F2: the
    port's predicate, not "the line was parsed"); else the same final
    buffer, the same number of parsed lines and the same line CONTENT."""
    assert gen.input_sha(data) == row["sha"], \
        f"{row}: the recipe builds other bytes than the C measured"
    if row["returned_past"]:
        with pytest.raises(sc._ReaderOverflow):
            sc._mosquitto_read(data)
        return
    lines, buflen = sc._mosquitto_read(data)
    assert (buflen, len(lines), gen.lines_digest(lines)) == \
        (row["buflen"], row["lines"], row["digest"]), row


# --- the floor ------------------------------------------------------------------

def test_r12_the_realloc_floor_is_what_a_nul_free_max_file_reaches():
    """The floor is not a guess: the biggest NUL-free file grows the PORT's
    buflen to exactly it (r13 review: this used to pass for any floor)."""
    big = b"z" * sc._MAX_CONF_BYTES          # one unterminated line, the cap
    assert sc._mosquitto_read(big) == ([big], sc._REALLOC_SURE)


def test_r13_n1_the_port_grows_its_buffer_exactly_as_the_compiled_c():
    """Witness for the floor: final buflen + lines delivered (count AND
    content), per length, as mosquitto 2.0.21's own reader measured them."""
    gen = _gen()
    for row in _rows("cases"):
        _assert_like_c(gen, b"z" * row["len"], row)


def test_r13_n1_the_realloc_floor_is_tight():
    """Fable r13 N1: the floor is the MOST the compiled C grows the buffer on
    any NUL-free file within the cap — derived from the C fixture, not from
    the formula. One step past it only a NUL line asks: UNKNOWN."""
    within = [c["buflen"] for c in _rows("cases") if c["len"] <= sc._MAX_CONF_BYTES]
    assert sc._REALLOC_SURE == max(within) == 4_195_000


def test_r13_r2_n2_the_floor_formula_holds_at_every_measured_length():
    """Fable r13 r2 N2: pinned as GENERAL, not only at the 4 MiB cap (where
    dropping the inner +1 gives the same value): buflen is monotone in L, so
    the floor of a cap of L bytes is the C's own buflen at L."""
    for case in _rows("cases"):
        assert sc._realloc_floor(case["len"]) == case["buflen"], case


# --- the fixture is the witness these tests assume -------------------------------

_GRID_KEYS = {"nul_cases": ("lead", "first", "nulrun", "seg", "k", "tail")}
_MEASURED = ("sha", "buflen", "lines", "returned_past", "digest")


def test_r13_r3_the_fixture_was_generated_for_this_floor_and_these_grids():
    """A fixture regenerated for another floor, hand-edited off a grid, or
    missing a measured field is not the witness these tests assume."""
    doc, gen = _doc(), _gen()
    assert doc["realloc_sure"] == sc._REALLOC_SURE
    keys = _GRID_KEYS["nul_cases"]
    assert [tuple(c[k] for k in keys) for c in doc["nul_cases"]] == \
        [tuple(c[k] for k in keys) for c in gen.nul_grid()]
    assert [c["len"] for c in doc["cases"]] == list(gen.NUL_FREE_LENS)
    assert [c["seed"] for c in doc["random_cases"]] == list(gen.RANDOM_SEEDS)
    assert [{k: v for k, v in c.items() if k not in _MEASURED}
            for c in doc["boundary_cases"]] == list(gen.boundary_grid())
    for key in ("cases", "nul_cases", "random_cases", "boundary_cases"):
        for row in doc[key]:
            assert set(_MEASURED) <= set(row), (key, row)


def test_r13_r4_every_floor_block_exercises_both_sides_of_the_floor():
    doc = _doc()
    for rows in (doc["nul_cases"], doc["random_cases"],
                 [c for c in doc["boundary_cases"] if c["kind"] == "long"]):
        assert 0 < sum(c["returned_past"] for c in rows) < len(rows)


def test_r13_r5_the_digest_separates_what_a_count_cannot():
    """The digest pins CONTENT: same count, other bytes → another digest
    (a line truncated at the NUL one byte late, a CR kept)."""
    gen = _gen()
    assert gen.lines_digest([b"a"]) != gen.lines_digest([b"a\r"])
    assert gen.lines_digest([b"ab"]) != gen.lines_digest([b"a"])
    assert gen.lines_digest([b"a", b"b"]) != gen.lines_digest([b"ab"])
    assert gen.lines_digest([]) != gen.lines_digest([b""])


# --- the port vs the compiled C ------------------------------------------------

@pytest.mark.parametrize("seg", [0, 1, 998, 999, 1000, 1001, 1999, 2000, 2001])
def test_r13_r3_the_nul_fast_forward_matches_the_compiled_c(seg):
    """Fable r13 r2 N1 + r3 F1: the NUL fast-forward, swept over the grid
    (segment lengths at every 1000-byte boundary, counts straddling the
    floor, tails, a lead line, a SKIPPED `#` NUL line)."""
    gen = _gen()
    rows = [c for c in _rows("nul_cases") if c["seg"] == seg]
    assert rows
    for c in rows:
        _assert_like_c(gen, gen.nul_input(*(c[k] for k in _GRID_KEYS["nul_cases"])), c)
    assert 0 < sum(c["returned_past"] for c in rows) < len(rows)


@pytest.mark.parametrize("chunk", range(6))
def test_r13_r4_seeded_random_inputs_match_the_compiled_c(chunk):
    """Fable r13 r4 F1: seeded random inputs outside any grid — several
    NULs, a NUL past the first chunk, CR, long segments/tails/leads, a third
    near the floor. The sha proves the bytes are the ones C measured (a
    different `random` fails here, loudly)."""
    gen = _gen()
    rows = _rows("random_cases")[chunk::6]
    assert rows
    for c in rows:
        _assert_like_c(gen, gen.random_input(c["seed"]), c)


@pytest.mark.parametrize("kind,chunk", [("nulpos", i) for i in range(4)]
                         + [("eol", i) for i in range(2)] + [("nulfirst", 0)]
                         + [("long", i) for i in range(4)])
def test_r13_r5_reader_state_boundaries_match_the_compiled_c(kind, chunk):
    """Fable r13 r5 F1: shapes placed from the READER'S STATE, the entry
    buffer measured on the C first — a NUL at buflen-2/-1/0/+1 of each read,
    a pre-grown buffer, a skipped `#` NUL line; a NUL as a line's FIRST byte with
    a grown buffer carried past it (mutation-found, buffer reset per line); an LF / CRLF split across a
    read / lone CR at the same edges with the buffer carried to the next
    line; NUL-line remainders and tails ≡ 0 (mod 1000); segments and tails
    ≥ 7000 straddling the floor."""
    gen = _gen()
    rows = [c for c in _rows("boundary_cases") if c["kind"] == kind]
    n = {"nulpos": 4, "eol": 2, "nulfirst": 1, "long": 4}[kind]
    assert rows and rows[chunk::n]
    for c in rows[chunk::n]:
        params = {k: v for k, v in c.items() if k not in _MEASURED}
        _assert_like_c(gen, gen.boundary_input(params), c)


# --- the fixture is reproducible from the tree, automatically --------------------

@pytest.mark.skipif(shutil.which("gcc") is None, reason="needs gcc to compile the C reader")
def test_r13_r5_the_fixture_is_regenerated_from_the_compiled_c(tmp_path):
    """Fable r13 r5 F2: nothing automatic compiled the harness or ran
    ``--check`` — the C-measured rows (returned_past ones included) were
    trusted from the commit. Compile it here and regenerate every row."""
    gcc = shutil.which("gcc")                     # resolved once, run by path
    harness = tmp_path / "harness"
    subprocess.run([gcc, "-O1", "-o", str(harness), str(_HARNESS_C)],
                   check=True, capture_output=True, timeout=120)
    r = subprocess.run([sys.executable, str(_GEN), "--harness", str(harness), "--check"],
                       capture_output=True, text=True, timeout=600, cwd=tmp_path)
    assert r.returncode == 0 and "fixture matches the harness" in r.stdout, \
        (r.returncode, r.stdout[-2000:], r.stderr[-2000:])
