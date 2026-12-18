"""REL-1 soak-row gate (operator 2026-12-06: "yes build the gate").

The soak ledger's rule — one row per fleet deploy, written the SAME session,
each with a FULL honest_status exit 0 or an operator ruling — lived only in
the plan file; nothing read it, and it went silent for 13 deploys
(12-04 → 12-06). This gate reads it.
"""
import importlib.util
import subprocess
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "soak_rows_check",
    Path(__file__).resolve().parent.parent / "scripts" / "soak_rows_check.py")
src = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(src)

T0 = 1796204110        # 2026-12-01 23:35:10 HST (date -d … +%s)
NOW = T0 + 86400       # a day later: well past the newest-deploy grace

SOAK = """# REL-1 v0.8.0-beta — soak record for X = `3fb0ddb0`

- **X reached the fleet:** `fleet_pull` rc 0, 10/10 @ `3fb0ddb0`, t0 2026-12-01 23:35:10 HST

| Deploy (fleet_pull time, HST) | Fleet HEAD | Carries X? | honest_status | Note |
|---|---|---|---|---|
| 12-01 23:35 | `3fb0ddb0` | = X | 12-02 00:08 · **exit 0**, 9/9 | the X deploy |
| — (no deploy, day-0 re-check) | `3fb0ddb0` | = X | exit 0 | |
| 12-02 10:29 | `5cc604e2` | X + | 10:30→11:02 · **exit 0**, 9/9 PASS | |
| 12-02 12:00 | `cccccccc` | X + | exit 1, 8/9 | ruled below |
| 12-02 13:00 | `dddddddd` | X + | **NONE FOUND** | |

## Rulings on gaps (operator words only)

- operator, verbatim: "accept it" → `cccccccc` ACCEPTED (superseded by `5cc604e2` exit 0).

## On cut day
1. something mentioning `dddddddd` is not a ruling.
"""

FULL = {s: s + c * 32 for s, c in [("5cc604e2", "0"), ("aaaaaaaa", "1"),
                                     ("bbbbbbbb", "2"), ("cccccccc", "3"),
                                     ("dddddddd", "4")]}
FULL["3fb0ddb0"] = "3fb0ddb020d54aa59bbe92f22884d6524fb6a5d8"
PULL = "pull --ff-only origin main: Fast-forward"


def _reflog(*entries):
    """newest first, as `git reflog` prints: (short, ts, subject)."""
    return "\n".join(f"{FULL[s]} HEAD@{{{ts}}} {subj}" for s, ts, subj in entries)


def _v(text, *logs, tagged=False, now=NOW):
    return src.verdict(text, list(logs), tagged=tagged, now=now)


BASE = (("5cc604e2", T0 + 500, PULL), ("3fb0ddb0", T0, PULL))


def test_t0_is_parsed_as_hst():
    assert src.parse_t0(SOAK) == T0


@pytest.mark.parametrize("bad", [
    SOAK.replace(" HST", " UTC"),            # a zone we do not know: never guessed
    SOAK.replace("t0 2026-12-01 23:35:10", "t0 sometime"),
    "# no t0 line at all\n",
])
def test_t0_unreadable_is_none(bad):
    assert src.parse_t0(bad) is None


def test_version_from_title():
    assert src.parse_version(SOAK) == "v0.8.0-beta"


def test_rulings_section_only():
    assert src.parse_ruled(SOAK) == {"cccccccc"}


@pytest.mark.parametrize("cell", [
    # 07ada94c / fcf8a105 (12-13): the SUITE's exit 0 inside an exit-1 gate run
    "11:08→11:47 · full honest_status **exit 1, 9/10** — suite 35492 passed exit 0",
    # d1e42419 (12-11): a --quick run, quoting an older full suite's exit 0
    "18:30 · **`--quick` exit 2 (suite skipped by design)** — last ran (35424 passed, exit 0)",
    "18:30 · **`--quick` exit 0, 9/9** (suite skipped by design)",
    # an unbolded exit 0 is a quote, never the verdict
    "13:01 · exit 1 then exit 0 owed on the next run",
    # review r1 #3: --quick in the verdict's own clause, outside the bold
    "18:30 · `--quick` re-run **exit 0, 9/9**",
    "18:30 · quick run **exit 0**",
    # review r1 #4: a stray ** in a code span must not re-pair the bold
    "pattern `tests/**` exit 0 quoted; **exit 1, 9/10** — suite exit 0",
])
def test_only_the_bolded_full_verdict_counts_as_exit0(cell):
    """12-14 audit: `exit 0` ANYWHERE in the honest_status cell passed three
    exit-1/--quick rows (07ada94c, fcf8a105, d1e42419). The ledger's verdict is
    the BOLDED `exit N` of a FULL run; a quoted sub-result is not the gate."""
    assert not src.row_has_exit0(cell)


@pytest.mark.parametrize("cell", [
    "12-02 00:08 · **exit 0**, 9/9",
    "12-08 · **honest_status exit 0** (fleet SHA 10/10)",
    # ce3db40e / a3246963 / adc80daf: a failed run, then a FULL re-run at exit 0
    "06:00→06:33 exit 2 (8/9: …); **06:36→07:09 exit 0, 9/9 PASS, suite 33187**",
    "09:06 · exit 1 → MA pulled → **FULL re-run 09:48→10:26 · exit 0, 10/10 PASS**",
    # a --quick EARLIER in the cell does not taint a later full re-run's clause
    "06:00 exit 2 (`--quick` re-derive PASS); **06:36→07:09 exit 0, 9/9 PASS**",
    # review r1 #4 mirror: a code-span ** must not unbold the real verdict
    "glob `a/**` named; **exit 0, 10/10 PASS**",
])
def test_a_bolded_full_exit0_counts(cell):
    assert src.row_has_exit0(cell)


def test_a_sha_only_cited_in_a_ruling_is_not_ruled():
    """12-14: `superseded by `55d0a149` exit 0` inside a ruling silently ruled
    55d0a149 (and 07ada94c by mention). Ruled = the sha that ACCEPTED follows."""
    assert "5cc604e2" not in src.parse_ruled(SOAK)
    text = SOAK.replace("## On cut day", "- **Operator ruling on `bbbbbbbb`:** ACCEPTED, "
                        "cites `aaaaaaaa` as context.\n\n## On cut day")
    assert src.parse_ruled(text) == {"cccccccc", "bbbbbbbb"}


@pytest.mark.parametrize("ruling,want", [
    ("→ `aaaaaaaa` and `bbbbbbbb` ACCEPTED.", {"aaaaaaaa", "bbbbbbbb"}),
    ("→ `aaaaaaaa`, `bbbbbbbb`, `dddddddd` ACCEPTED.", {"aaaaaaaa", "bbbbbbbb", "dddddddd"}),
    ("→ `aaaaaaaa` accepted.", {"aaaaaaaa"}),
])
def test_a_listed_or_lowercase_ruling_rules_every_named_sha(ruling, want):
    """Review r1 #5: only the LAST of a list (or nothing, lowercase) was ruled."""
    text = SOAK.replace("## On cut day", f"- operator: {ruling}\n\n## On cut day")
    assert want <= src.parse_ruled(text)


def test_a_gap_the_rulings_only_mention_is_said_loudly():
    """Review r1 #5: a ruling in a form the gate cannot read must not fail
    silently — the verdict names the sha as mentioned-but-not-ACCEPTED."""
    text = SOAK.replace("## On cut day",
                        "- operator: dddddddd is fine, see `dddddddd`.\n\n## On cut day")
    log = _reflog(("dddddddd", T0 + 900, PULL), *BASE)
    state, note = _v(text, log)
    assert state == "fail" and "dddddddd" in note and "not ACCEPTED" in note


def test_every_past_deploy_with_exit0_passes():
    state, note = _v(SOAK, _reflog(*BASE))
    assert state == "pass", note


def test_a_past_deploy_without_a_row_fails_and_is_named():
    log = _reflog(("bbbbbbbb", NOW - 60, PULL), ("aaaaaaaa", T0 + 700, PULL), *BASE)
    state, note = _v(SOAK, log)
    missing_part = note.split(";")[0]
    assert state == "fail"
    assert "aaaaaaaa" in missing_part and "bbbbbbbb" not in missing_part


def test_newest_is_exempt_only_inside_the_grace_window():
    """Review r1 I4: an exemption without an age let the LAST soak deploy
    go unrecorded forever."""
    fresh = _reflog(("aaaaaaaa", NOW - 600, PULL), *BASE)
    stale = _reflog(("aaaaaaaa", NOW - src.NEWEST_GRACE_S - 1, PULL), *BASE)
    assert _v(SOAK, fresh)[0] == "pass"
    state, note = _v(SOAK, stale)
    assert state == "fail" and "aaaaaaaa" in note


def test_a_row_with_no_exit0_and_no_ruling_fails():
    """Review r1 N6: the ledger's step-2 rule — a row is not enough."""
    log = _reflog(("dddddddd", T0 + 900, PULL), *BASE)
    state, note = _v(SOAK, log)
    assert state == "fail" and "dddddddd" in note


def test_a_ruled_gap_passes():
    log = _reflog(("cccccccc", T0 + 900, PULL), *BASE)
    assert _v(SOAK, log)[0] == "pass"


def test_deploys_before_t0_and_non_pull_moves_are_not_deploys():
    log = _reflog(("aaaaaaaa", T0 + 300, "commit: local work"),
                  ("5cc604e2", T0 + 200, PULL),
                  ("bbbbbbbb", T0 - 60, PULL))
    assert _v(SOAK, log)[0] == "pass"


def test_a_repeated_pull_of_one_sha_counts_once():
    log = _reflog(("5cc604e2", T0 + 900, PULL), ("5cc604e2", T0 + 800, PULL),
                  ("3fb0ddb0", T0, PULL))
    assert _v(SOAK, log)[0] == "pass"


def test_hosts_are_unioned_and_a_pull_less_host_is_no_evidence():
    """Review r1 I1: the first host to answer was trusted, and a reflog with
    zero pulls (the manager's — it commits, never pulls) read 0/0 PASS."""
    manager = _reflog(("aaaaaaaa", T0 + 700, "commit: work"))
    box = _reflog(("bbbbbbbb", NOW - 60, PULL), ("aaaaaaaa", T0 + 700, PULL), *BASE)
    assert _v(SOAK, manager, box)[0] == "fail"
    state, note = _v(SOAK, manager)
    assert state == "unknown", note


def test_truncated_reflog_is_unknown():
    """Review r1 N5: past -n entries, older deploys vanished as a PASS."""
    lines = [(f"{i:08x}"[:8], NOW - i, PULL) for i in range(src.REFLOG_N)]
    log = "\n".join(f"{s * 5} HEAD@{{{ts}}} {subj}" for s, ts, subj in lines)
    assert _v(SOAK, log)[0] == "unknown"


def test_tagged_release_closes_the_soak():
    log = _reflog(("bbbbbbbb", T0 + 900, PULL), ("aaaaaaaa", T0 + 700, PULL))
    state, note = _v(SOAK, log, tagged=True)
    assert state == "pass" and "closed" in note


@pytest.mark.parametrize("logs", [[], [""], ["garbage line\nmore garbage"]])
def test_no_readable_reflog_is_unknown_never_pass(logs):
    """An empty read is blindness, not a clean ledger (hfm #2)."""
    assert src.verdict(SOAK, logs, tagged=False, now=NOW)[0] == "unknown"


def test_unreadable_t0_is_unknown():
    assert _v(SOAK.replace(" HST", " UTC"), _reflog(*BASE))[0] == "unknown"


def test_a_crash_is_unknown_never_fail(monkeypatch, tmp_path, capsys):
    """Review r1 I2: python's uncaught-exception rc 1 read as 'write the rows'."""
    plans = tmp_path / ".claude" / "plans"
    plans.mkdir(parents=True)
    (plans / "rel1_v9_soak.md").write_text(SOAK)

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("git", 30)
    monkeypatch.setattr(src.subprocess, "run", boom)
    assert src.main(["--repo", str(tmp_path), "--hosts", "h1"]) == 2
    assert "UNKNOWN" in capsys.readouterr().out


def test_fetch_is_parallel_and_bounded(monkeypatch):
    """Review r1 I3: serial per-host timeouts (~270 s worst) outran
    honest_status's 120 s and read UNKNOWN with healthy peers left untried."""
    import time

    def slow(cmd, **k):
        time.sleep(0.3)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    monkeypatch.setattr(src.subprocess, "run", slow)
    t = time.monotonic()
    src.fetch_reflogs([f"h{i}" for i in range(9)])
    assert time.monotonic() - t < 1.5          # 9 × 0.3 s serial would be 2.7 s


def test_the_live_ledger_parses():
    """The real file must stay readable by the gate."""
    live = (Path(__file__).resolve().parent.parent / ".claude" / "plans"
            / "rel1_v080_soak.md")
    if not live.exists():
        pytest.skip("soak ledger not present")
    text = live.read_text(encoding="utf-8")
    assert src.parse_t0(text) == T0
    assert src.parse_version(text) == "v0.8.0-beta"
    rows = src.parse_rows(text)
    assert {"3fb0ddb0", "c79e5c80", "7c0e4be1"} <= set(rows)
    assert {"fc9aac4c", "c79e5c80"} <= src.parse_ruled(text)
    # 12-14 audit, on the real rows: the three false passes stay false and
    # the four failed-then-re-run rows stay true. Rulings are NOT pinned here
    # (review r1 #2): ruling on these shas is exactly how the gap closes.
    has0 = {s: any(src.row_has_exit0(c) for c in cells) for s, cells in rows.items()}
    assert not any(has0[s] for s in ("07ada94c", "fcf8a105", "d1e42419"))
    assert all(has0[s] for s in ("ce3db40e", "b2b72a44", "a3246963", "adc80daf"))


# ── malformed rows are SAID, never absorbed (honest_failure_modes #3) ──────
# 12-17: the 3075baef row was written with 3 columns (honest_status and
# "written by" merged into the note). parse_rows skipped it and the gate
# reported "NO row: 3075baef" while the row sat in the ledger. Review r1
# (Fable, 12-17): the first fix still read a 4-column row POSITIONALLY —
# ROW_COLUMNS is now enforced by one width rule for both parsers.
MALFORMED = SOAK.replace(
    "| 12-02 13:00 | `dddddddd` | X + | **NONE FOUND** | |",
    "| 12-02 13:00 | `dddddddd` | X + | **NONE FOUND** | |\n"
    "| 12-02 14:00 | `aaaaaaaa` | X + note with **exit 0** merged in |")


def test_parse_malformed_names_a_short_row_and_its_width():
    assert src.parse_malformed(MALFORMED) == [("aaaaaaaa", 3)]


def test_well_formed_tables_report_nothing_malformed():
    assert src.parse_malformed(SOAK) == []


def test_a_deploy_whose_only_row_is_malformed_fails_as_malformed_not_no_row():
    log = _reflog(("aaaaaaaa", T0 + 700, PULL), *BASE)
    state, note = _v(MALFORMED, log)
    assert state == "fail"
    assert "MALFORMED" in note and "aaaaaaaa" in note
    assert "NO row: aaaaaaaa" not in note


def test_a_malformed_row_is_said_even_when_the_verdict_passes():
    state, note = _v(MALFORMED, _reflog(*BASE))
    assert state == "pass"
    assert "MALFORMED" in note and "aaaaaaaa" in note


def test_the_live_ledger_has_no_malformed_rows():
    live = (Path(__file__).resolve().parent.parent / ".claude" / "plans"
            / "rel1_v080_soak.md")
    if not live.exists():
        pytest.skip("soak ledger not present")
    assert src.parse_malformed(live.read_text(encoding="utf-8")) == []


FOUR_COL = SOAK.replace(
    "| 12-02 13:00 | `dddddddd` | X + | **NONE FOUND** | |",
    "| 12-02 13:00 | `dddddddd` | X + | **NONE FOUND** | |\n"
    "| 12-02 14:00 | `aaaaaaaa` | exit 1, 8/10 | re-run later **exit 0** elsewhere |")


def test_a_four_column_row_is_not_read_positionally():
    """Review r1 C1: "Carries X?" dropped → the Note sat in the honest_status
    position and its quoted **exit 0** passed the deploy."""
    assert "aaaaaaaa" not in src.parse_rows(FOUR_COL)
    assert src.parse_malformed(FOUR_COL) == [("aaaaaaaa", 4)]
    state, note = _v(FOUR_COL, _reflog(("aaaaaaaa", T0 + 700, PULL), *BASE))
    assert state == "fail" and "MALFORMED" in note


def test_width_is_counted_without_a_trailing_pipe():
    text = SOAK + "\n| 12-02 15:00 | `aaaaaaaa` | X + | **exit 0**\n"
    assert src.parse_malformed(text) == [("aaaaaaaa", 4)]


def test_a_failing_verdict_still_names_a_malformed_row_elsewhere():
    """Review r1 M4: the fail path dropped the note unpinned."""
    log = _reflog(("bbbbbbbb", T0 + 800, PULL), *BASE)
    state, note = _v(MALFORMED, log)
    assert state == "fail" and "NO row: bbbbbbbb" in note
    assert "MALFORMED row(s) ignored" in note and "aaaaaaaa" in note


def test_a_malformed_only_deploy_counts_in_the_failure_tally():
    """Review r1 M11: the N in "N of M" must include unreadable rows."""
    log = _reflog(("bbbbbbbb", NOW - 5 * 3600, PULL),
                  ("aaaaaaaa", T0 + 700, PULL), *BASE)
    state, note = _v(MALFORMED, log)
    assert state == "fail" and "2 of 4 deploy(s)" in note


@pytest.mark.parametrize("line", [
    "see `aaaaaaaa` | not a table row",          # prose (review r1 M9)
    "| `aaaaaaaa` |",                            # one column (M12)
    "| 12-02 | text | `aaaaaaaa` |",             # sha not the Fleet HEAD cell (M7)
])
def test_only_narrow_table_rows_with_a_fleet_head_sha_are_flagged(line):
    assert src.parse_malformed(SOAK + "\n" + line + "\n") == []


# ── rows WIDER than 5 columns (review r2 P1, 12-17) ─────────────────────────
# A stray pipe inside a cell shifts every later cell right; the row was read
# positionally and column 4 (the tail of "Carries X?") could carry a quoted
# **exit 0** while the real honest_status said exit 1. Exactly 5 columns, or
# the row is MALFORMED — the same width rule on both sides.
WIDE = SOAK.replace(
    "| 12-02 13:00 | `dddddddd` | X + | **NONE FOUND** | |",
    "| 12-02 13:00 | `dddddddd` | X + | **NONE FOUND** | |\n"
    "| 12-02 14:00 | `aaaaaaaa` | X + fix for grep a | prior tree was **exit 0** "
    "| exit 1, 8/10 PASS | note |")


def test_a_wide_row_is_not_read_positionally():
    assert "aaaaaaaa" not in src.parse_rows(WIDE)
    assert src.parse_malformed(WIDE) == [("aaaaaaaa", 6)]
    state, note = _v(WIDE, _reflog(("aaaaaaaa", T0 + 700, PULL), *BASE))
    assert state == "fail" and "MALFORMED" in note


def test_a_non_table_line_with_pipes_and_a_sha_is_not_a_row():
    """Review r2 N1: the starts-with-a-pipe guard, pinned by a line whose
    second pipe-field IS a sha (the old prose case left one column)."""
    line = "x | y | `aaaaaaaa` | z | w | v"
    assert src.parse_malformed(SOAK + "\n" + line + "\n") == []
    assert "aaaaaaaa" not in src.parse_rows(SOAK + "\n" + line + "\n")
