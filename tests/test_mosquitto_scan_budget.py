"""SEC-3/B r13 N2 — the config scan's TIME is bounded, per file and across files.

MEASURED 2026-12-05 on the manager box (Pi 5), before this fix: 8 conf.d files of
4 MiB ``\\n`` each made ``port_claim`` take 26.89 s (one file 3.36 s; 2M ``#``
lines 1.7 s; a single 4 MiB comment line 0.01 s) — one ``fgets`` per skipped
line, which ``_MAX_CONF_LINES`` (PARSED lines) never counts, nor anything
across files.

Two review rounds then found the same KIND of hole three more ways — work the
budget did not see: reads COUNTED after a NUL (r1: 8 files, 3.80 s, clear),
bytes/tokens of in-budget files (r2: 8.04 s, 1.94 GB, clear), directory
entries (r2: 99,990 empty files, 3.65 s, clear) and include_dir targets (r2:
19,990 dirs, 38.96 s, clear, quadratic). The seam (r2): ONE work meter per
scan, ``_ScanBudget``, charged at EVERY loop an input can size — fgets, bytes,
entries, include targets — and the guard is the HOSTILE-SHAPE TABLE below:
every shape any round measured, each must end fast and never read clear.
Spent = an UNREADABLE hit (UNKNOWN); a clash read before that still wins.
"""
# compute-suite: alone
import gc
import os
import re
import sys
import time
import warnings
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))

import utils.mosquitto_conf_scan as sc  # noqa: E402

MIB = 1024 * 1024


def _etc(tmp_path):
    etc = tmp_path / "etc-mosquitto"
    (etc / "conf.d").mkdir(parents=True)
    (etc / "mosquitto.conf").write_text(f"include_dir {etc / 'conf.d'}\n")
    return etc, etc / "conf.d"


def _budget_hits(hits):
    return [h for h in hits if "scan budget" in h[1]]


@contextmanager
def reads_only(units=50):
    """Isolate the READ meter: a tiny budget, entries/targets/bytes free."""
    with patch.object(sc, "_SCAN_BUDGET", units), \
            patch.object(sc, "_ENTRY_COST", 0), \
            patch.object(sc, "_LIST_COST", 0), \
            patch.object(sc, "_TARGET_COST", 0), \
            patch.object(sc, "_BYTES_PER_UNIT", 1 << 40):
        yield


@contextmanager
def spy_opened():
    opened = []
    real = sc._read_conf

    def spy(path, *a, **k):
        opened.append(Path(path).name)
        return real(path, *a, **k)
    with patch.object(sc, "_read_conf", spy):
        yield opened


# ── the cost model, pinned ───────────────────────────────────────────────

def test_n2_the_cost_model_is_pinned():
    """Every value is a measured trade (see the module); a change is a decision."""
    assert (sc._SCAN_BUDGET, sc._BYTES_PER_UNIT, sc._LIST_COST, sc._ENTRY_COST,
            sc._TARGET_COST) == (100_000, 50, 1, 50, 50)


def test_n2_a_real_commented_config_fits_with_room(tmp_path):
    """mosquitto's shipped example config is ~900 lines, mostly comments; a
    budget that fails real files would make every install UNKNOWN."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(
        "# comment\n\n" * 5000 + f"include_dir {confd}\n")
    (confd / "01-meshanchor.conf").write_text("# x\n" * 5000 + "listener 1883 127.0.0.1\n")
    for i in range(20):
        (confd / f"1{i:02d}.conf").write_text("# x\npersistence true\n" * 50)
    assert sc.port_claim(1883, confd)[0] == "clash"
    assert sc.port_claim(1884, confd) == ("clear", [])


def test_n2_the_ported_reader_is_unchanged_without_a_budget():
    """The differential tests call _mosquitto_read with no budget — it must
    still read past any budget (it is the port, not the policy)."""
    lines, _ = sc._mosquitto_read(b"\n" * (sc._SCAN_BUDGET * 2) + b"port 1\n")
    assert lines == [b"port 1"]


# ── each meter, isolated ─────────────────────────────────────────────────

def test_n2_reads_are_counted_in_fgets_calls_exactly(tmp_path):
    """k blank lines = k fgets + the NULL read at EOF = k + 1 reads."""
    etc, confd = _etc(tmp_path)
    with reads_only(50):
        main_reads = 2                   # "include_dir …\n" + the NULL read
        (confd / "a.conf").write_bytes(b"\n" * (50 - main_reads - 1))   # exactly 50
        assert sc.port_claim(1883, confd) == ("clear", [])
        (confd / "a.conf").write_bytes(b"\n" * (50 - main_reads))       # 51
        state, hits = sc.port_claim(1883, confd)
        assert state == "unknown" and _budget_hits(hits), hits


def test_n2_an_exactly_spent_budget_opens_no_further_file(tmp_path):
    etc, confd = _etc(tmp_path)
    with reads_only(50):
        (confd / "a.conf").write_bytes(b"\n" * (50 - 2 - 1))   # exactly 50
        (confd / "b.conf").write_text("persistence true\n")
        with spy_opened() as opened:
            state, hits = sc.port_claim(1883, confd)
        why = sc._budget_why()
    assert opened == ["mosquitto.conf", "a.conf"], opened
    assert state == "unknown"
    assert hits == [(str(confd), f"{sc.UNREADABLE}1 more file(s) not opened: {why})")], hits


def test_n2_the_budget_spans_files(tmp_path):
    etc, confd = _etc(tmp_path)
    with reads_only(50):
        (confd / "a.conf").write_bytes(b"\n" * 30)
        assert sc.port_claim(1883, confd) == ("clear", [])
        (confd / "b.conf").write_bytes(b"\n" * 30)
        state, hits = sc.port_claim(1883, confd)
        assert state == "unknown" and _budget_hits(hits), hits


def test_n2_the_budget_spans_a_second_include_dir(tmp_path):
    """r2 F5: an extra include_dir directory read with its own (or no) budget
    survived every test — the budget is the SCAN's, not conf.d's."""
    etc, confd = _etc(tmp_path)
    extra = tmp_path / "extra"
    extra.mkdir()
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ninclude_dir {extra}\n")
    with reads_only(60):
        (confd / "a.conf").write_bytes(b"\n" * 40)
        (extra / "z.conf").write_bytes(b"\n" * 40)
        with spy_opened() as opened:
            state, hits = sc.port_claim(1883, confd)
    assert state == "unknown" and _budget_hits(hits), hits
    assert opened[:2] == ["mosquitto.conf", "a.conf"], opened


def test_n2_files_after_the_budget_is_spent_are_named_not_opened(tmp_path):
    etc, confd = _etc(tmp_path)
    with reads_only(50):
        (confd / "a.conf").write_bytes(b"\n" * 100)
        for n in "bcd":
            (confd / f"{n}.conf").write_text("listener 1883\n")
        with spy_opened() as opened:
            state, hits = sc.port_claim(1883, confd)
    assert state == "unknown"
    assert opened == ["mosquitto.conf", "a.conf"], opened
    assert any("3 more" in h[1] and h[1].startswith(sc.UNREADABLE) for h in hits), hits


def test_n2_a_clash_read_before_the_budget_ran_out_still_wins(tmp_path):
    etc, confd = _etc(tmp_path)
    with reads_only(50):
        (confd / "00.conf").write_text("listener 1883\n")
        (confd / "01.conf").write_bytes(b"\n" * 100)
        state, hits = sc.port_claim(1883, confd)
    assert state == "clash"
    assert (str(confd / "00.conf"), "listener 1883") in hits


def test_n2_a_spent_budget_in_main_never_reads_conf_d_as_unloaded(tmp_path):
    etc, confd = _etc(tmp_path)
    with reads_only(50):
        (etc / "mosquitto.conf").write_bytes(
            f"include_dir {confd}\n".encode() + b"\n" * 100)
        (confd / "a.conf").write_text("listener 1883\n")
        state, hits = sc.port_claim(1883, confd)
    assert state == "unknown", hits
    assert _budget_hits(hits)
    assert not any("never loads" in h[1] for h in hits), hits


def test_n2_r1_reads_counted_after_a_nul_are_charged(tmp_path):
    """r1 (measured 3.80 s, clear): after a NUL the reader COUNTS the rest of
    the fgets calls instead of making them — charged all the same."""
    etc, confd = _etc(tmp_path)
    with reads_only(50):
        (confd / "a.conf").write_bytes(b"x\x00" + b"\n" * 100)
        state, hits = sc.port_claim(1883, confd)
        assert state == "unknown" and _budget_hits(hits), hits
        b = sc._ScanBudget()
        sc._mosquitto_read(b"x\x00" + b"\n" * 10, b)
        # "x\0\n" = 1 fgets; then 9 one-byte "\n" reads + the NULL read
        assert 50 - b.left == 1 + 9 + 1


def test_n2_r2_a_budget_that_runs_out_after_a_nul_stays_spent():
    """r2 F1: the post-NUL pre-check raised WITHOUT charging, so 'spent' read
    False and the next file was opened anyway (1500 links: 10.01 s)."""
    with reads_only(50):
        b = sc._ScanBudget()
        with pytest.raises(sc._BudgetSpent):
            sc._mosquitto_read(b"x\x00" + b"\n" * 200, b)
        assert b.spent
        # r3 F3: the pre-check charges the 199 "\n" it counted (C-speed) BEFORE
        # the per-segment sum; without it the sum runs and charges 199 + NULL
        assert b.left == 50 - 1 - 199


def test_n2_r2_bytes_are_charged(tmp_path):
    """r2 F3: 23 in-budget 4 MiB files of short tokens took 8.04 s / 1.94 GB."""
    etc, confd = _etc(tmp_path)
    with reads_only(50), patch.object(sc, "_BYTES_PER_UNIT", 10):
        (confd / "a.conf").write_bytes(b"#" + b"a" * 300 + b"\n")       # 1 read, 30 units
        assert sc.port_claim(1883, confd) == ("clear", [])
        (confd / "a.conf").write_bytes(b"#" + b"a" * 600 + b"\n")       # 1 read, 60 units
        state, hits = sc.port_claim(1883, confd)
        assert state == "unknown" and _budget_hits(hits), hits


def test_n2_r2_directory_entries_are_charged(tmp_path):
    """r2 F4: 99,990 empty .conf files took 3.65 s and read clear."""
    etc, confd = _etc(tmp_path)
    with reads_only(50), patch.object(sc, "_ENTRY_COST", 9), \
            patch.object(sc, "_LIST_COST", 1):
        for i in range(3):
            (confd / f"{i}.conf").write_bytes(b"")
        assert sc.port_claim(1883, confd) == ("clear", [])     # 2 + 3 × (1 + 9 + 1)
        for i in range(3, 6):
            (confd / f"{i}.conf").write_bytes(b"")
        state, hits = sc.port_claim(1883, confd)
        assert state == "unknown" and _budget_hits(hits), hits


def test_n2_r2_entries_that_are_not_conf_files_are_charged_too(tmp_path):
    etc, confd = _etc(tmp_path)
    with reads_only(50), patch.object(sc, "_LIST_COST", 1):
        for i in range(60):
            (confd / f"README{i}").write_bytes(b"")
        state, hits = sc.port_claim(1883, confd)
    assert state == "unknown" and _budget_hits(hits), hits


def test_n2_r2_include_targets_are_charged(tmp_path):
    """r2 F2: 19,990 include_dir targets took 38.96 s and read clear."""
    etc, confd = _etc(tmp_path)
    dirs = []
    for i in range(6):
        d = tmp_path / f"inc{i}"
        d.mkdir()
        dirs.append(d)
    with reads_only(50), patch.object(sc, "_TARGET_COST", 10):
        (etc / "mosquitto.conf").write_text(
            f"include_dir {confd}\n" + "".join(f"include_dir {d}\n" for d in dirs[:3]))
        assert sc.port_claim(1883, confd) == ("clear", [])     # 5 reads + 4 × 10
        (etc / "mosquitto.conf").write_text(
            f"include_dir {confd}\n" + "".join(f"include_dir {d}\n" for d in dirs))
        state, hits = sc.port_claim(1883, confd)
        assert state == "unknown" and _budget_hits(hits), hits


def test_n2_r3_a_duplicate_include_target_is_charged_each_time(tmp_path):
    etc, confd = _etc(tmp_path)
    extra = tmp_path / "extra"
    extra.mkdir()
    with reads_only(50), patch.object(sc, "_TARGET_COST", 10):
        (etc / "mosquitto.conf").write_text(f"include_dir {confd}\n" + f"include_dir {extra}\n" * 2)
        assert sc.port_claim(1883, confd) == ("clear", [])     # 4 reads + 3 × 10
        (etc / "mosquitto.conf").write_text(f"include_dir {confd}\n" + f"include_dir {extra}\n" * 6)
        state, hits = sc.port_claim(1883, confd)
        assert state == "unknown" and _budget_hits(hits), hits


def test_n2_r3_hits_past_the_kept_cap_are_counted_truly(tmp_path):
    """r3 F1: formatting is per hit — hits past _MAX_KEPT_HITS per class are
    COUNTED in one row of the same class, never formatted; MeshAnchor first."""
    etc, confd = _etc(tmp_path)
    (confd / "00.conf").write_text("".join(f"listener 1883 h{j}\n" for j in range(500)))
    (confd / sc.MESHANCHOR_CONF_NAME).write_text("listener 1883 127.0.0.1\n")
    (confd / "02.conf").write_text("".join(f"listener\t{j}\n" for j in range(500)))
    hits = sc.sibling_listeners(1883, confd)
    half = sc._MAX_KEPT_HITS // 2
    clash = [h for h in hits if not h[1].startswith(sc.UNREADABLE)]
    unread = [h for h in hits if h[1].startswith(sc.UNREADABLE)]
    assert clash[0] == (str(confd / sc.MESHANCHOR_CONF_NAME), "listener 1883 127.0.0.1")
    assert len(clash) == half + 1 and clash[-1] == ("…", f"and {501 - half} more")
    assert len(unread) == half + 1
    assert unread[-1] == ("…", f"{sc.UNREADABLE}and {500 - half} more)")
    # port_claim's own cap sums what the kept rows stand for: the TRUE count
    state, shown = sc.port_claim(1883, confd)
    assert state == "clash" and shown[-1] == ("…", f"and {501 - sc._MAX_HITS} more")


def test_n2_r3_shown_text_is_escaped_clipped_and_counted_in_raw_chars():
    assert sc._shown("a\x00b") == "a\\x00b"
    s = "\x01" * 1000                       # each escapes to 4 chars: 75 fit
    assert sc._shown(s) == "\\x01" * 75 + "… (+925 chars)"
    # an escape that would straddle the clip is left out whole, never split
    assert sc._shown("x" * (sc._CLIP - 2) + "\x01") == "x" * (sc._CLIP - 2) + "… (+1 chars)"
    assert sc._shown("x" * sc._CLIP) == "x" * sc._CLIP
    assert sc._shown("x" * (sc._CLIP + 1)) == "x" * sc._CLIP + "… (+1 chars)"


def test_n2_installed_listener_is_budgeted_too(tmp_path):
    etc, confd = _etc(tmp_path)
    p = confd / "meshforge.conf"
    p.write_bytes(b"listener 1883 127.0.0.1\n" + b"\n" * (sc._SCAN_BUDGET + 1))
    state, detail = sc.installed_listener(p)
    assert state == "unreadable" and "scan budget" in detail, detail
    p.write_bytes(b"listener 1883 127.0.0.1\n" + b"\n" * 10)
    assert sc.installed_listener(p)[0] == "loopback"


# ── THE guard: every hostile shape any round measured ────────────────────
# (name, builder(etc, confd, tmp_path), measured before) — real constants.

def _many_newlines(etc, confd, tmp):
    for i in range(8):
        (confd / f"0{i}.conf").write_bytes(b"\n" * (4 * MIB))


def _many_nul_files(etc, confd, tmp):
    for i in range(8):
        (confd / f"0{i}.conf").write_bytes(b"x\x00" + b"\n" * (4 * MIB - 3))


def _hardlinked_nul_files(etc, confd, tmp):
    src = tmp / "nul.bin"
    src.write_bytes(b"x\x00" + b"\n" * (4 * MIB - 3))
    for i in range(1500):
        os.link(src, confd / f"{i:05d}.conf")


def _many_include_targets(etc, confd, tmp):
    lines = [f"include_dir {confd}\n"]
    for i in range(19990):              # under _MAX_CONF_LINES: main is READ
        d = tmp / "inc" / f"d{i}"
        d.mkdir(parents=True)
        lines.append(f"include_dir {d}\n")
    (etc / "mosquitto.conf").write_text("".join(lines))


def _token_heavy_files(etc, confd, tmp):
    line = b"ab " * 332 + b"\n"
    for i in range(6):
        (confd / f"0{i}.conf").write_bytes(line * (4 * MIB // len(line)))


def _many_empty_files(etc, confd, tmp):
    for i in range(20000):
        (confd / f"{i:05d}.conf").write_bytes(b"")


def _many_conf_dirs(etc, confd, tmp):
    for i in range(50000):
        (confd / f"{i:05d}.conf").mkdir()


def _deep_dir(etc, confd, tmp):
    """An include_dir target ~3,500 chars deep (r3 F1): every hit carries it."""
    deep = tmp / "deep"
    for i in range(14):
        deep = deep / (chr(ord("a") + i) * 249)
    deep.mkdir(parents=True)
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ninclude_dir {deep}\n")
    return deep


def _deep_same_listeners(etc, confd, tmp):
    deep = _deep_dir(etc, confd, tmp)
    for i in range(4):
        (deep / (str(i) * 244 + ".conf")).write_bytes(b"listener 1883\n" * 20000)


def _deep_distinct_listeners(etc, confd, tmp):
    deep = _deep_dir(etc, confd, tmp)
    for i in range(4):
        (deep / (str(i) * 244 + ".conf")).write_text(
            "".join(f"listener 1883 h{j}\n" for j in range(20000)))


def _one_4mib_control_host(etc, confd, tmp):
    """r3 F2: one 4 MiB token of control bytes — escaped in full before clip."""
    (confd / "a.conf").write_bytes(b"listener 1883 " + b"\x01" * (4 * MIB - 20) + b"\n")


def _slow_chain(tmp, leaf_is_dir):
    """r4 F1: a symlink whose target walks a ~4,000-char d/../d/.. path,
    chained 39 hops, each hop padded — ~3.5 ms of kernel path walk per stat."""
    base = tmp / "chain"
    (base / "d").mkdir(parents=True)
    leaf = base / "leaf"
    if leaf_is_dir:
        leaf.mkdir()
    else:
        leaf.write_text("persistence true\n")
    pad = str(base) + "/" + "d/../" * ((4000 - len(str(base))) // 5)
    prev = base / "L0"
    os.symlink(pad + "leaf", prev)
    for i in range(1, 39):                  # EVERY hop walks the pad (measured:
        cur = base / f"L{i}"                # one padded hop alone is 0.09 ms)
        os.symlink(pad + prev.name, cur)
        prev = cur
    return prev


def _chain_entries(etc, confd, tmp):
    top = _slow_chain(tmp, leaf_is_dir=False)
    for i in range(1900):
        os.symlink(top, confd / f"{i:05d}.conf")


def _chain_targets(etc, confd, tmp):
    top = _slow_chain(tmp, leaf_is_dir=True)
    (tmp / "t").mkdir()
    lines = [f"include_dir {confd}\n"]
    for i in range(1900):
        t = tmp / "t" / f"T{i}"
        os.symlink(top, t)
        lines.append(f"include_dir {t}\n")
    (etc / "mosquitto.conf").write_text("".join(lines))
    # an EMPTY leaf dir: "clear" was the right answer, in 6.60 s


def _chain_distinct_dirs(etc, confd, tmp):
    """r5 F1: DISTINCT empty dirs behind the chain — scandir ran before any
    charge, so a spent budget still paid one slow walk per dir (2.00 s ×3)."""
    top = _slow_chain(tmp, leaf_is_dir=True)
    leaf = tmp / "chain" / "leaf"           # the chain's REAL target
    lines = [f"include_dir {confd}\n"]
    for i in range(1900):
        # Build through the real path, never through the 39-hop chain: the
        # kernel allows 40 follows, and 1900 fixture mkdirs through it threw
        # an intermittent ELOOP (12-14, 4th sighting, ~1/5 with a long
        # TMPDIR). Only the SCAN must walk the chain — that is the subject.
        (leaf / f"s{i}").mkdir()
        lines.append(f"include_dir {top}/s{i}\n")
    (etc / "mosquitto.conf").write_text("".join(lines))


def _huge_include_path(etc, confd, tmp):
    """r7 F1: one 3.7 MiB target of raw \x80 bytes (under the 4 MiB cap)."""
    (etc / "mosquitto.conf").write_bytes(
        f"include_dir {confd}\ninclude_dir /".encode() + b"\x80/" * 1_850_000 + b"\n")


HOSTILE = [
    ("8x4MiB-newlines", _many_newlines, "unknown", "26.89 s clear"),
    ("8x4MiB-nul", _many_nul_files, "unknown", "r1: 3.80 s clear"),
    ("1500-hardlinked-nul", _hardlinked_nul_files, "unknown", "r2: 10.01 s"),
    ("19990-include-targets", _many_include_targets, "unknown", "r2: 38.96 s clear"),
    ("6x4MiB-short-tokens", _token_heavy_files, "unknown", "r2: 23 files 8.04 s 1.94 GB clear"),
    ("20k-empty-conf", _many_empty_files, "unknown", "r2: 99,990 = 3.65 s clear"),
    ("50k-conf-dirs", _many_conf_dirs, "unknown", "r2: 200k = 5.33 s"),
    ("deep-path-same-hits", _deep_same_listeners, "clash", "r3: 24.8 s (×3)"),
    ("deep-path-distinct-hits", _deep_distinct_listeners, "clash", "r3 shape, raw dedupe defeated"),
    ("4MiB-control-host", _one_4mib_control_host, "clash", "r3: 1.27 s, 256 MB"),
    ("1900-symlink-chain-entries", _chain_entries, "unknown", "r4: 13.47 s / 13.59 s"),
    ("1900-symlink-chain-targets", _chain_targets, "unknown", "r4: 6.60 s"),
    ("3.7MiB-include-path", _huge_include_path, "unknown", "r7: 0.50 s for one target"),
    ("1900-chain-distinct-dirs", _chain_distinct_dirs, "unknown", "r5: 2.00 s (2× the deadline)"),
]


def _mount_of(path):
    """(fstype, options) of the mount holding ``path`` — the deepest mount
    point that is a PATH ancestor (not a string prefix); /proc/self/mounts
    octal-escapes space, tab, newline and backslash."""
    p, best = str(path), ("?", "?", "")
    try:
        with open("/proc/self/mounts") as f:
            for line in f:
                _dev, mnt, fstype, opts = line.split()[:4]
                mnt = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), mnt)
                under = p == mnt or p.startswith(mnt.rstrip("/") + "/")
                if under and len(mnt) >= len(best[2]):
                    best = (fstype, opts, mnt)
    except OSError as e:
        return (f"unreadable: {type(e).__name__}", "")
    return best[:2]


@contextmanager
def runner_heap_frozen():
    """Keep the test RUNNER's heap out of a timed scan. gc.freeze() moves
    every object alive now to the permanent generation, which no collection
    walks; what the scan allocates is still collected and still timed.
    MEASURED: gen2 over 4 M objects 0.518 s -> 0.0 s frozen (Pi 5, 3.13); on
    CI one unfrozen gen2 cost 2.2611 s inside the 20k-empty-conf scan. No
    gc.collect() first: on CI that is the same ~2 s, per case; garbage frozen
    here is collected after unfreeze(). Never unfreezes what someone else
    froze: inside an existing freeze it adds to it and leaves it in place.

    NOT covered (named residual): a PRODUCT caller scans with its own heap
    unfrozen, so a gen2 pause there is still one uninterruptible step the
    deadline cannot cut. Its size is the caller's heap, not the scan's; the
    TUI/install callers' heap size is UNMEASURED here."""
    owned = gc.get_freeze_count() == 0
    gc.freeze()
    try:
        yield
    finally:
        if owned:
            gc.unfreeze()


@contextmanager
def scan_timeline():
    """Where a scan's wall time went, for the failure message (CI flake
    2026-12-07: 20k-empty-conf 1.634 s / 1.598 s on CI only — local 3.13 on
    tmpfs scans it in 0.08 s; the deadline is checked before every entry, so
    ~0.6 s sat in ONE step). Records every budget clock read, so the longest
    gap between deadline checks is named, plus each GC pause by generation:
    gc_max == max_gap wall is a GC pause; cpu far below wall is a filesystem
    or scheduler stall. One monotonic read per budget read (the per-read CPU
    clock it first carried cost ~35 ms on a 0.08 s scan, measured)."""
    reads, pauses, started = [], [], {}

    def clock():
        t = time.monotonic()
        reads.append(t)
        return t

    def on_gc(phase, info):
        if phase == "start":
            started["t"] = time.monotonic()
        elif "t" in started:
            pauses.append((info["generation"], time.monotonic() - started.pop("t")))
    out = {}
    gc.callbacks.append(on_gc)
    w0, c0 = time.monotonic(), time.process_time()
    try:
        with patch.object(sc, "_now", clock):
            yield out
    finally:
        end = time.monotonic()
        gc.callbacks.remove(on_gc)
        out["wall"] = round(end - w0, 4)
        out["cpu"] = round(time.process_time() - c0, 4)
        gaps = [(b - a, i) for i, (a, b) in enumerate(zip(reads, reads[1:]))]
        if gaps:
            w, i = max(gaps)
            out["max_gap"] = {"wall": round(w, 4), "at_read": i, "of_reads": len(reads)}
        if reads:
            out["before_first_read"] = round(reads[0] - w0, 4)
            out["after_last_read"] = round(end - reads[-1], 4)
        out["gc"] = {g: (sum(1 for x, _ in pauses if x == g),
                         round(sum(p for x, p in pauses if x == g), 4))
                     for g in (0, 1, 2)}
        out["gc_max"] = round(max((p for _, p in pauses), default=0.0), 4)


@pytest.mark.parametrize("name,build,want,before", HOSTILE, ids=[h[0] for h in HOSTILE])
def test_n2_every_hostile_shape_ends_fast_and_never_clear(tmp_path, name, build, want, before):
    etc, confd = _etc(tmp_path)
    b0 = time.monotonic()
    build(etc, confd, tmp_path)
    built = round(time.monotonic() - b0, 3)
    with runner_heap_frozen():          # the bound is the SCAN's, not pytest's heap
        t0 = time.monotonic()
        with scan_timeline() as tl:
            state, hits = sc.port_claim(1883, confd)
        elapsed = time.monotonic() - t0
    assert state == want, (name, before, state, hits[:3])
    # the 1 s deadline + one uninterruptible step; 2.00 s was r5's 2× case
    # a str message: pytest saferepr-truncates a tuple/dict one to "..."
    report = f"{name} ({before}): {elapsed:.3f} s — " + repr(
        {"build_s": built, **tl, "fs": _mount_of(tmp_path)})
    # a PASSING near miss is a measurement too: CI passed 20k-empty-conf
    # under the bound at a ~2.1 s test total (run 47904802602) and printed
    # nothing. Past the deadline by more than the chain cases overshoot it
    # by design (1.005-1.009 s, measured locally), the timeline rides the
    # warnings summary, which CI prints on a green run.
    if elapsed > sc._SCAN_DEADLINE_S + 0.15:
        warnings.warn(f"slow hostile-shape scan: {report}", stacklevel=1)
    assert elapsed < 1.5, report
    assert all(len(a) + len(b) < 2 * sc._CLIP + 100 for a, b in hits)


def _planted_full_collection_s(confd):
    """Seconds of the ONE gen2 collection planted inside a scan of confd."""
    real, planted = sc._probe, []

    def probe(p):
        if not planted:
            planted.append(True)
            gc.collect()
        return real(p)
    with patch.object(sc, "_probe", probe), scan_timeline() as tl:
        sc.port_claim(1883, confd)
    assert planted and tl["gc"][2][0] >= 1, tl
    return tl["gc"][2][1]


def test_n2_the_timed_scan_never_pays_for_the_runners_heap(tmp_path):
    """CI 2026-12-07 (run 47911590104): ONE gen2 collection over pytest's
    mid-suite heap took 2.2611 s inside the 20k-empty-conf scan — the whole
    of its longest gap between budget reads; the scan's own work was ms. The
    hostile-shape bound measures the SCAN, so the timed window freezes the
    heap the runner built before it; collections of what the scan allocates
    still count."""
    etc, confd = _etc(tmp_path)
    for i in range(5):
        (confd / f"{i}.conf").write_text("persistence true\n")
    # stands in for the runner's heap: ~40 MB; a full collection over it is
    # 0.074 s on a Pi 5 (measured), so the 10 ms floor leaves room for a
    # runner several times faster
    ballast = [[] for _ in range(500_000)]
    try:
        unfrozen = _planted_full_collection_s(confd)
        assert unfrozen >= 0.01, ("control: the ballast must make a full "
                                  "collection measurable", unfrozen)
        with runner_heap_frozen():
            frozen = _planted_full_collection_s(confd)
    finally:
        del ballast
    assert frozen < unfrozen / 10, (frozen, unfrozen)


def test_n2_r2_targets_not_judged_never_read_as_conf_d_unloaded(tmp_path):
    """The budget runs out BEFORE main's include_dir of conf.d: whether conf.d
    loads is UNKNOWN — never 'mosquitto never loads it' (hfm #2)."""
    etc, confd = _etc(tmp_path)
    dirs = []
    for i in range(6):
        d = tmp_path / f"inc{i}"
        d.mkdir()
        dirs.append(d)
    (etc / "mosquitto.conf").write_text(
        "".join(f"include_dir {d}\n" for d in dirs) + f"include_dir {confd}\n")
    with reads_only(50), patch.object(sc, "_TARGET_COST", 10):
        state, hits = sc.port_claim(1883, confd)
    assert state == "unknown" and _budget_hits(hits), hits
    assert not any("never loads" in h[1] for h in hits), hits


# ── r4: the deadline backstop (operator 2026-12-05: "Add 1 s deadline") ──

class _Clock:
    """A fake monotonic clock: advances `step` seconds per read."""
    def __init__(self, step):
        self.t, self.step = 1000.0, step

    def __call__(self):
        self.t += self.step
        return self.t


def test_n2_r4_the_deadline_is_pinned():
    assert sc._SCAN_DEADLINE_S == 1.0
    # monotonic, never wall time: RTC-less Pis step their clocks (hfm #6)
    assert sc._now is time.monotonic


def test_n2_r4_a_scan_past_its_deadline_is_unknown_and_stays_spent(tmp_path):
    """r4 F1: kernel path walks (symlink chains, ~3.5 ms a stat) are work the
    units cannot see — the deadline ends the scan UNKNOWN, never clear."""
    etc, confd = _etc(tmp_path)
    for i in range(5):
        (confd / f"{i}.conf").write_text("persistence true\n")
    with patch.object(sc, "_now", _Clock(0.0)):
        assert sc.port_claim(1883, confd) == ("clear", [])
    with patch.object(sc, "_now", _Clock(0.3)), spy_opened() as opened:
        state, hits = sc.port_claim(1883, confd)
    assert state == "unknown" and _budget_hits(hits), hits
    assert len(opened) < 6, opened      # stopped, not read to the end
    b = sc._ScanBudget()
    with patch.object(sc, "_now", lambda: b.deadline + 1):
        with pytest.raises(sc._BudgetSpent):
            b.take(0)
    assert b.spent


def test_n2_r4_include_targets_past_the_deadline_are_not_judged(tmp_path):
    etc, confd = _etc(tmp_path)
    dirs = []
    for i in range(8):
        d = tmp_path / f"inc{i}"
        d.mkdir()
        dirs.append(d)
    (etc / "mosquitto.conf").write_text(
        "".join(f"include_dir {d}\n" for d in dirs) + f"include_dir {confd}\n")
    with patch.object(sc, "_now", _Clock(0.2)):
        state, hits = sc.port_claim(1883, confd)
    assert state == "unknown" and _budget_hits(hits), hits
    assert not any("never loads" in h[1] for h in hits), hits


# ── r4 nits: true counts, pinned dedupe, pinned formatting cost ──────────

def test_n2_r4_rows_that_render_alike_are_still_counted(tmp_path):
    """r4 N1: a dedupe AFTER clipping merged 500 distinct lines into 1 row +
    'and 450 more' (implies 451). Counts stay true."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("".join(
        f"listener 1883 {'x' * 400}{j}\n" for j in range(500)))
    hits = sc.sibling_listeners(1883, confd)
    assert sum(sc._more_count(h) for h in hits) == 500, hits[-1]


def test_n2_r4_identical_lines_are_one_hit(tmp_path):
    """r4 N2: the RAW dedupe in _kept was unpinned (80k identical lines would
    read 'and 79,950 more')."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("listener 1883\n" * 300)
    assert sc.sibling_listeners(1883, confd) == [(str(confd / "a.conf"), "listener 1883")]


def test_n2_r4_an_unknown_states_count_is_true_too(tmp_path):
    """r4 N2: only the clash state's count was pinned."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"".join(b"listener\t%d\n" % i for i in range(601)))
    state, hits = sc.port_claim(1883, confd)
    assert state == "unknown"
    assert hits[-1] == ("…", f"{sc.UNREADABLE}and {601 - sc._MAX_HITS} more)")


def test_n2_r4_installed_listener_never_escapes_the_whole_text(tmp_path):
    """r4 N2: reverting installed_listener to _clip(_printable(...)) survived
    (0.97 s / 271 MB per r3). Nothing input-sized reaches the full escaper."""
    etc, confd = _etc(tmp_path)
    p = confd / "meshforge.conf"
    p.write_bytes(b"listener 1883 " + b"\x01" * (1 * MIB) + b"\n")
    real = sc._printable

    def guarded(s):
        assert len(s) < 10_000, len(s)
        return real(s)
    with patch.object(sc, "_printable", guarded):
        assert sc.installed_listener(p)[0] == "lan"


# ── r6 (operator 2026-12-05: "Fold both, then round 7") ──────────────────

def _partial_tree(etc, confd, main_extra=""):
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ncertfile /a\n{main_extra}")
    (confd / "01.conf").write_text("port 1884\nbind_address 127.0.0.1\n")


def test_n2_r6_an_unread_file_never_makes_an_assumed_port_a_clash(tmp_path):
    """r6 F2: the default listener's port was ASSUMED (1883: no `port` read)
    while a file went unread — that file may set it. Truth here is clear;
    the budgeted scan said 'another config already uses port 1883'."""
    etc, confd = _etc(tmp_path)
    _partial_tree(etc, confd)
    (confd / "00.conf").write_text("\n")
    assert sc.port_claim(1883, confd) == ("clear", [])          # the truth
    (confd / "00.conf").write_bytes(b"\n" * 100)
    with reads_only(50):
        state, hits = sc.port_claim(1883, confd)
    assert state == "unknown", hits
    assert any("default listener" in h[1] and h[1].startswith(sc.UNREADABLE)
               for h in hits), hits


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_n2_r6_an_unreadable_file_never_makes_an_assumed_port_a_clash(tmp_path):
    """r6 F2, the road that predates the budget: a mode-000 sibling."""
    etc, confd = _etc(tmp_path)
    _partial_tree(etc, confd)
    (confd / "01.conf").chmod(0o000)
    try:
        state, hits = sc.port_claim(1883, confd)
    finally:
        (confd / "01.conf").chmod(0o644)
    assert state == "unknown", hits


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_n2_r6_a_measured_port_with_an_unread_file_is_still_a_candidate(tmp_path):
    """A `port 1883` that WAS read stays a clash candidate (the r5 I-2 safe
    side) — worded as conditional, since the unread file may name another."""
    etc, confd = _etc(tmp_path)
    _partial_tree(etc, confd, "port 1883\n")
    (confd / "01.conf").chmod(0o000)
    try:
        state, hits = sc.port_claim(1883, confd)
    finally:
        (confd / "01.conf").chmod(0o644)
    assert state == "clash", hits
    row = [h for h in hits if "default listener" in h[1]]
    assert row and "if it is the last 'port'" in row[0][1], hits


def test_n2_r6_each_file_is_parsed_as_it_is_read(tmp_path):
    """r6 F1: parsing ran AFTER the deadline, unseen (1 s + ~0.45 s). Parsed
    inside the charged loop, the next charge's deadline check sees it."""
    etc, confd = _etc(tmp_path)
    for n in "ab":
        (confd / f"{n}.conf").write_text("persistence true\n")
    events = []
    real_read, real_parse = sc._read_conf, sc._conf_lines

    def read(path, *a, **k):
        events.append(("read", Path(path).name))
        return real_read(path, *a, **k)

    def parse(text):
        events.append(("parse",))
        return real_parse(text)
    with patch.object(sc, "_read_conf", read), patch.object(sc, "_conf_lines", parse):
        assert sc.port_claim(1883, confd) == ("clear", [])
    assert events == [("read", "mosquitto.conf"), ("parse",),
                      ("read", "a.conf"), ("parse",),
                      ("read", "b.conf"), ("parse",)], events


def test_n2_r6_the_deadline_is_one_second_from_construction():
    with patch.object(sc, "_now", lambda: 500.0):
        assert sc._ScanBudget().deadline == 501.0


def test_n2_r6_a_past_deadline_budget_never_walks_a_directory(tmp_path):
    """r5 F1's fix (charge BEFORE os.scandir) was pinned only by wall time."""
    etc, confd = _etc(tmp_path)
    calls = []
    real = os.scandir

    def spy(p):
        calls.append(p)
        return real(p)
    b = sc._ScanBudget()
    with patch.object(sc, "_now", lambda: b.deadline + 1), patch.object(sc.os, "scandir", spy):
        hits, texts = sc._scan_dir(confd, None, b)
    assert calls == [] and texts == [] and _budget_hits(hits), hits


def test_n2_r6_every_fgets_charge_checks_the_deadline():
    b = sc._ScanBudget()
    with patch.object(sc, "_now", lambda: b.deadline + 1):
        with pytest.raises(sc._BudgetSpent):
            sc._mosquitto_read(b"persistence true\n", b)


def test_n2_r6_sibling_hits_never_escape_whole_text(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_bytes(b"listener 1883 " + b"\x01" * MIB + b"\n")
    real = sc._printable

    def guarded(s):
        assert len(s) < 10_000, len(s)
        return real(s)
    with patch.object(sc, "_printable", guarded):
        assert sc.port_claim(1883, confd)[0] == "clash"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_n2_r6_an_unreadable_main_never_makes_an_assumed_port_a_clash(tmp_path):
    """r6 F2 via main: unread main = conf.d scanned (safe side), but main may
    hold the `port` line — the opener in conf.d is not a measured clash."""
    etc, confd = _etc(tmp_path)
    (confd / "00.conf").write_text("certfile /a\n")
    (etc / "mosquitto.conf").chmod(0o000)
    try:
        state, hits = sc.port_claim(1883, confd)
    finally:
        (etc / "mosquitto.conf").chmod(0o644)
    assert state == "unknown", hits


def test_n2_r6_an_unjudged_include_never_makes_an_assumed_port_a_clash(tmp_path):
    """r6 F2 via an include_dir the scan cannot judge (relative path)."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(
        f"include_dir {confd}\ninclude_dir rel/x\ncertfile /a\n")
    state, hits = sc.port_claim(1883, confd)
    assert state == "unknown", hits


# ── r7 (operator 2026-12-05: "Fold all 3, ship") ─────────────────────────

def test_n2_r7_an_include_path_past_path_max_is_refused_before_any_work(tmp_path):
    """r7 F1: a 3.7 MiB include_dir path cost 0.50 s of uncharged str/strip/
    regex/Path/_probe work AFTER its charge (1.50-1.54 s total). mosquitto's
    opendir gets ENAMETOOLONG: refuse by LENGTH before anything else."""
    etc, confd = _etc(tmp_path)
    long_path = "/" + "a/" * 2048                       # 4097 bytes
    (etc / "mosquitto.conf").write_text(f"include_dir {long_path}\ninclude_dir {confd}\n")
    probed = []
    real = sc._probe

    def spy(p):
        probed.append(len(str(p)))
        return real(p)
    with patch.object(sc, "_probe", spy):
        state, hits = sc.port_claim(1883, confd)
    assert state == "unknown", hits
    assert any("PATH_MAX" in h[1] and h[1].startswith(sc.UNREADABLE) for h in hits), hits
    assert max(probed) < 4096, max(probed)
    assert not any("never loads" in h[1] for h in hits), hits


def test_n2_r7_path_max_is_measured_in_bytes_at_the_kernel_limit(tmp_path):
    """PATH_MAX = 4096 counts the NUL: 4095 bytes is a path, 4096 is not."""
    etc, confd = _etc(tmp_path)
    for n, refused in ((4095, False), (4096, True)):
        p = "/" + "é" * ((n - 1) // 2) + "x" * ((n - 1) % 2)   # 2-byte chars
        assert len(os.fsencode(p)) == n
        (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ninclude_dir {p}\n")
        hits = sc.sibling_listeners(1883, confd)
        assert any("PATH_MAX" in h[1] for h in hits) is refused, (n, hits)


def test_n2_r7_a_torn_port_never_makes_an_assumed_port_a_clash(tmp_path):
    """r7 F2: `port 1884<TAB>x` is read but not judged (mosquitto takes 1884);
    the opener's 1883 was ASSUMED, so it is not a measured clash."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("cafile /x\nport 1884\tx\n")
    state, hits = sc.port_claim(1883, confd)
    assert state == "unknown", hits
    assert sc.port_claim(1884, confd)[0] == "unknown"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_n2_r7_every_interface_is_not_claimed_over_a_partial_set(tmp_path):
    """r7 F3: an unread file may hold the bind_address."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("port 1883\n")
    (confd / "b.conf").write_text("bind_address 127.0.0.1\n")
    (confd / "b.conf").chmod(0o000)
    try:
        state, hits = sc.port_claim(1883, confd)
    finally:
        (confd / "b.conf").chmod(0o644)
    assert state == "clash"
    row = [h for h in hits if "default listener" in h[1]][0][1]
    assert "every interface as far as read" in row, row


def test_n2_r7_a_too_long_only_include_never_reads_as_conf_d_unloaded(tmp_path):
    """The refused path may BE conf.d by another spelling: undecided, never
    'mosquitto never loads it' (hfm #2)."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text("include_dir /" + "a/" * 2048 + "\n")
    hits = sc.sibling_listeners(1883, confd)
    assert not any("never loads" in h[1] for h in hits), hits
    assert any("could not be judged" in h[1] for h in hits), hits


# ── non-author read of the r7 fold (operator 2026-12-05: "Fix, re-read, then deploy")

@pytest.mark.parametrize("body", [
    "bind_address 0.0.0.0\nmount_point a\tb\n",      # torn OPENER beside a clean one
    "cafile /x\ncertfile /a\x0bb\n",
    "cafile /x\nbind_address 1.2.3.4\tx\n",           # torn bind_address: not the port
], ids=["torn-opener", "torn-opener-vt", "torn-bind-address"])
def test_n2_r7b_only_a_torn_port_line_makes_the_port_partial(tmp_path, body):
    """Every file read, no `port` anywhere: 1883 is not in doubt — a torn
    opener / bind_address cannot move it. The clash is MEASURED."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text(body)
    state, hits = sc.port_claim(1883, confd)
    assert state == "clash", hits
    assert not any("could not read" in h[1] for h in hits), hits
    # …but the HOSTS are not fully known: a torn line may be the bind_address
    row = [h for h in hits if "default listener" in h[1]][0][1]
    assert row.endswith(" as far as read)"), row


def test_n2_r7b_one_measured_port_beside_a_torn_opener_is_definite(tmp_path):
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("port 1883\ncafile /x\nmount_point a\tb\n")
    state, hits = sc.port_claim(1883, confd)
    row = [h for h in hits if "default listener" in h[1]][0][1]
    assert state == "clash" and "port 1883, " in row and "if it is the last" not in row, row


def test_n2_r7b_a_too_long_target_never_becomes_a_path(tmp_path):
    """'Refused before ANY work' — moving the check after Path()/strip passed
    every test (non-author read, NIT 3)."""
    etc, confd = _etc(tmp_path)
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ninclude_dir /" + "a/" * 2048 + "\n")
    real = sc.Path

    def guarded(*a):
        assert all(len(str(x)) < 4096 for x in a), "a PATH_MAX+ target became a Path"
        return real(*a)
    with patch.object(sc, "Path", guarded):
        hits = sc.sibling_listeners(1883, confd)
    assert any("PATH_MAX" in h[1] for h in hits), hits


def test_n2_r7b_a_refused_targets_shown_count_is_true(tmp_path):
    """NIT 4: the path was clipped BEFORE _shown, so '+N chars' undercounted."""
    etc, confd = _etc(tmp_path)
    raw = "/" + "a/" * 2048
    (etc / "mosquitto.conf").write_text(f"include_dir {confd}\ninclude_dir {raw}\n")
    main = etc / "mosquitto.conf"
    full = f"{main}: include_dir {raw}"
    hit = [h for h in sc.sibling_listeners(1883, confd) if "PATH_MAX" in h[1]][0]
    assert hit[0] == full[:sc._CLIP] + f"… (+{len(full) - sc._CLIP} chars)", hit[0][-30:]


def test_n2_r7b_a_torn_port_in_an_earlier_file_still_counts(tmp_path):
    """Second non-author read: 'last file wins' (port_torn = dl.torn_port)
    passed every test yet read a false 1883 clash for this two-file shape."""
    etc, confd = _etc(tmp_path)
    (confd / "a.conf").write_text("port 1884\tx\n")
    (confd / "b.conf").write_text("cafile /x\n")
    assert sc.port_claim(1883, confd)[0] == "unknown"
