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

@pytest.fixture(autouse=True)
def _no_live_verdict_history(tmp_path, monkeypatch):
    """Fix 2: main() reads honest_status's history from the real HOME by
    default — pin it so no test's verdict depends on this box's runs."""
    monkeypatch.setenv("HONEST_VERDICT_HISTORY", str(tmp_path / "no-history.jsonl"))


T0 = 1796204110        # 2026-12-01 23:35:10 HST (date -d … +%s)
NOW = T0 + 86400       # a day later: well past the newest-deploy grace
LIVE_T0 = 1798109242   # 2026-12-24 00:47:22 HST: X moved to 2956c6a6 (operator 12-24)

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
    assert src.parse_t0(text) == LIVE_T0
    assert src.parse_version(text) == "v0.8.0-beta"
    rows = src.parse_rows(text)
    assert {"3fb0ddb0", "c79e5c80", "7c0e4be1", "2956c6a6"} <= set(rows)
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


# ── 12-21: ledger-only deploys FOLD into their parent; fleet_sync's gate ──
# Operator 12-21 ("gaps are one thing being blind another. knowledge is
# power"): 11 rulings in 20 days, nearly all a docs-only/ledger commit
# superseding a deploy or the soak leg judging its own rows. A commit that
# touches ONLY the soak ledger changes no running code: it is the SAME deploy
# as its parent, and every fold is NAMED in the verdict, never skipped.

LEDGER = ".claude/plans/rel1_v080_soak.md"
FULL.update({s: s + c * 32 for s, c in [("eeeeeeee", "5"), ("ffffffff", "6"),
                                         ("99999999", "7")]})
FOLD = SOAK.replace(
    "\n## Rulings on gaps",
    "| 12-02 14:00 | `eeeeeeee` | ledger | 14:01→14:40 · **exit 0**, 9/9 PASS | |\n"
    "\n## Rulings on gaps")


def _diffs(table):
    """diff_names(older, newer) over FULL shas: table keyed by short pairs."""
    def fn(a, b):
        return table.get((a[:8], b[:8]))
    return fn


def _vd(text, *logs, diffs=None, now=NOW, before=None):
    return src.verdict(text, list(logs), tagged=False, now=now,
                       diff_names=_diffs(diffs or {}), before_deploy=before)


def test_a_ledger_only_deploy_needs_no_row_and_is_named():
    log = _reflog(("ffffffff", T0 + 900, PULL), *BASE)
    state, note = _vd(SOAK, log, diffs={("5cc604e2", "ffffffff"): [LEDGER]})
    assert state == "pass", note
    assert "ledger-only" in note and "ffffffff" in note and "5cc604e2" in note


def test_a_ledger_only_child_exit0_covers_its_code_parent():
    """The self-reference cure: dddddddd's own run could not be exit 0 (its row
    was owed); the ledger commit's FULL run judges the same code."""
    log = _reflog(("eeeeeeee", T0 + 1000, PULL), ("dddddddd", T0 + 900, PULL), *BASE)
    state, note = _vd(FOLD, log, diffs={("dddddddd", "eeeeeeee"): [LEDGER]})
    assert state == "pass", note


def test_a_code_deploy_is_never_folded():
    log = _reflog(("ffffffff", T0 + 900, PULL), *BASE)
    state, note = _vd(SOAK, log, diffs={("5cc604e2", "ffffffff"): [LEDGER, "src/x.py"]})
    assert state == "fail" and "ffffffff" in note


def test_another_ledgers_path_or_a_lookalike_is_not_ledger_only():
    for path in (".claude/plans/rel1_v080_soak.md.bak", "docs/rel1_v080_soak.md",
                 ".claude/plans/sub/rel1_x_soak.md", ".claude/plans/ROADMAP.md"):
        log = _reflog(("ffffffff", T0 + 900, PULL), *BASE)
        state, _ = _vd(SOAK, log, diffs={("5cc604e2", "ffffffff"): [path]})
        assert state == "fail", path


@pytest.mark.parametrize("names", [None, []])
def test_an_unreadable_or_empty_diff_is_not_folded_and_is_said(names):
    """hfm #1/#2: a diff that could not be read (None) or shows nothing ([])
    is never evidence of 'ledger only' — not folded, and SAID."""
    log = _reflog(("ffffffff", T0 + 900, PULL), *BASE)
    state, note = _vd(SOAK, log, diffs={("5cc604e2", "ffffffff"): names})
    assert state == "fail" and "ffffffff" in note
    if names is None:
        assert "diff unreadable" in note


def test_folds_chain_to_the_code_deploy():
    log = _reflog(("99999999", T0 + 1100, PULL), ("ffffffff", T0 + 1000, PULL), *BASE)
    state, note = _vd(SOAK, log, diffs={("5cc604e2", "ffffffff"): [LEDGER],
                                        ("ffffffff", "99999999"): [LEDGER]})
    assert state == "pass", note
    assert "99999999" in note and "ffffffff" in note


def test_grace_runs_from_the_code_deploy_not_the_ledger_commit():
    """A stream of ledger commits must not extend a code deploy's grace."""
    log = _reflog(("ffffffff", NOW - 60, PULL),
                  ("aaaaaaaa", NOW - src.NEWEST_GRACE_S - 1, PULL), *BASE)
    state, note = _vd(SOAK, log, diffs={("aaaaaaaa", "ffffffff"): [LEDGER]})
    assert state == "fail" and "aaaaaaaa" in note


def test_a_folded_newest_group_inside_grace_is_owed_by_its_code_sha():
    log = _reflog(("ffffffff", NOW - 60, PULL), ("aaaaaaaa", NOW - 600, PULL), *BASE)
    state, note = _vd(SOAK, log, diffs={("aaaaaaaa", "ffffffff"): [LEDGER]})
    assert state == "pass" and "owed" in note and "aaaaaaaa" in note


def test_without_a_diff_reader_nothing_folds():
    """The pre-12-21 contract holds for callers that pass no reader."""
    log = _reflog(("ffffffff", T0 + 900, PULL), *BASE)
    assert _v(SOAK, log)[0] == "fail"


# ── before_deploy: fleet_sync asks "would THIS deploy open a gap?" ──

def test_before_deploy_refuses_to_supersede_an_unverified_newest():
    """12-21: 87581601 was newest, in grace, row written, FULL run not yet —
    and 13ff1210 was deployed over it. In grace is not verified."""
    log = _reflog(("aaaaaaaa", NOW - 600, PULL), *BASE)
    state, note = _vd(SOAK, log, before="bbbbbbbb" + "2" * 32,
                      diffs={("aaaaaaaa", "bbbbbbbb"): ["src/x.py"]})
    assert state == "fail"
    assert "aaaaaaaa" in note and "would supersede" in note


def test_before_deploy_allows_a_ledger_only_head():
    log = _reflog(("aaaaaaaa", NOW - 600, PULL), *BASE)
    state, note = _vd(SOAK, log, before="bbbbbbbb" + "2" * 32,
                      diffs={("aaaaaaaa", "bbbbbbbb"): [LEDGER]})
    assert state == "pass", note


def test_before_deploy_allows_superseding_a_verified_newest():
    log = _reflog(("5cc604e2", NOW - 600, PULL), ("3fb0ddb0", T0, PULL))
    state, note = _vd(SOAK, log, before="bbbbbbbb" + "2" * 32,
                      diffs={("5cc604e2", "bbbbbbbb"): ["src/x.py"]})
    assert state == "pass", note


def test_before_deploy_of_the_running_sha_is_not_a_supersede():
    log = _reflog(("aaaaaaaa", NOW - 600, PULL), *BASE)
    state, _ = _vd(SOAK, log, before=FULL["aaaaaaaa"])
    assert state == "pass"


def test_before_deploy_with_an_unreadable_diff_refuses():
    log = _reflog(("aaaaaaaa", NOW - 600, PULL), *BASE)
    state, note = _vd(SOAK, log, before="bbbbbbbb" + "2" * 32,
                      diffs={("aaaaaaaa", "bbbbbbbb"): None})
    assert state == "fail" and "would supersede" in note


def test_cli_before_deploy_flag_reaches_the_verdict(monkeypatch, tmp_path, capsys):
    seen = {}
    monkeypatch.setattr(src, "fetch_reflogs", lambda hosts: [])
    real = src.verdict

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)
    monkeypatch.setattr(src, "verdict", spy)
    plans = tmp_path / ".claude" / "plans"
    plans.mkdir(parents=True)
    (plans / "rel1_v0_soak.md").write_text(SOAK, encoding="utf-8")
    monkeypatch.setattr(src, "_tagged", lambda repo, v: False)
    src.main(["--repo", str(tmp_path), "--before-deploy", "abc1234"])
    assert seen.get("before_deploy") == "abc1234" and callable(seen.get("diff_names"))


def test_a_ruling_on_a_ledger_child_never_covers_its_code_parent():
    """Self-review 12-21: an exit-0 FULL run on a ledger child judges the same
    code, but a RULING names one sha's gap — a ruling written about a docs
    commit must not silently accept code that never had an exit-0 run."""
    text = SOAK.replace("`cccccccc` ACCEPTED", "`cccccccc` and `ffffffff` ACCEPTED")
    log = _reflog(("ffffffff", T0 + 1000, PULL), ("dddddddd", T0 + 900, PULL), *BASE)
    state, note = _vd(text, log, diffs={("dddddddd", "ffffffff"): [LEDGER]})
    assert state == "fail" and "dddddddd" in note


# ── review r1 (code-review medium, 12-21): five findings, each pinned ──

def test_r1_f1_a_new_soaks_first_deploy_is_not_refused():
    """No pull since t0 on boxes that ANSWERED = nothing to supersede."""
    log = _reflog(("bbbbbbbb", T0 - 60, PULL))
    state, note = _vd(SOAK, log, before="aaaaaaaa" + "1" * 32)
    assert state == "pass" and "nothing to supersede" in note


def test_r1_f1_no_box_answered_is_still_unknown_before_a_deploy():
    state, _ = _vd(SOAK, "", before="aaaaaaaa" + "1" * 32)
    assert state == "unknown"


def test_r1_f2_a_ruling_on_a_folded_member_is_said_not_dropped():
    text = SOAK.replace("`cccccccc` ACCEPTED", "`cccccccc` and `ffffffff` ACCEPTED")
    log = _reflog(("ffffffff", T0 + 1000, PULL), ("dddddddd", T0 + 900, PULL), *BASE)
    state, note = _vd(text, log, diffs={("dddddddd", "ffffffff"): [LEDGER]})
    assert state == "fail"
    assert "ruling on folded ledger-only ffffffff does not cover code deploy dddddddd" in note


def test_r1_f5_a_re_pull_of_the_code_sha_does_not_unfold_its_ledger_child():
    """A lagging box / rollback re-pulls A after B: fold pairs follow FIRST
    pull order (deploy history), not the newest pull."""
    host1 = _reflog(("ffffffff", T0 + 1000, PULL), ("aaaaaaaa", T0 + 900, PULL), *BASE)
    host2 = _reflog(("aaaaaaaa", T0 + 1100, PULL), *BASE)
    text = SOAK.replace("\n## Rulings on gaps",
                        "| 12-02 14:00 | `aaaaaaaa` | X + | **exit 0**, 9/9 PASS | |\n"
                        "\n## Rulings on gaps")
    diffs = {("aaaaaaaa", "ffffffff"): [LEDGER]}
    state, note = _vd(text, host1, host2, diffs=diffs)
    assert state == "pass", note
    assert "ffffffff\u2192aaaaaaaa" in note


# ── review r2 (Fable, by running, 12-21) ──

def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
                           *args], capture_output=True, text=True, timeout=30, check=True
                          ).stdout.strip()


def test_r2_f1_a_rename_onto_the_ledger_path_is_not_ledger_only(tmp_path):
    """git diff --name-only detects renames and prints only the destination:
    `git mv src/x.py <ledger>` read as ledger-only and folded a code removal."""
    repo = tmp_path / "r"
    (repo / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=30)
    (repo / "src" / "x.py").write_text("print('running code')\n" * 20)
    _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "a")
    a = _git(repo, "rev-parse", "HEAD")
    (repo / ".claude" / "plans").mkdir(parents=True)
    _git(repo, "mv", "src/x.py", LEDGER); _git(repo, "commit", "-q", "-m", "b")
    b = _git(repo, "rev-parse", "HEAD")
    names = src.git_diff_names(repo)(a, b)
    assert "src/x.py" in names and src.ledger_only(names) is False


def test_r2_git_diff_names_reads_a_real_ledger_only_commit(tmp_path):
    repo = tmp_path / "r"
    (repo / ".claude" / "plans").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True, timeout=30)
    (repo / LEDGER).write_text("row 1\n")
    _git(repo, "add", "-A"); _git(repo, "commit", "-q", "-m", "a")
    a = _git(repo, "rev-parse", "HEAD")
    (repo / LEDGER).write_text("row 1\nrow 2\n")
    _git(repo, "commit", "-q", "-am", "b")
    b = _git(repo, "rev-parse", "HEAD")
    assert src.ledger_only(src.git_diff_names(repo)(a, b)) is True
    assert src.git_diff_names(repo)(a, "0" * 40) is None


def test_r2_f4_a_skewed_box_clock_cannot_make_the_ledger_commit_the_root():
    """One slow-clock box records ledger child L before code deploy A: the
    root (whose ruling counts) comes from ANCESTRY, never pull time."""
    text = SOAK.replace("`cccccccc` ACCEPTED", "`cccccccc` and `aaaaaaaa` ACCEPTED")
    skew = _reflog(("ffffffff", T0 + 700, PULL), *BASE)          # slow clock
    good = _reflog(("ffffffff", T0 + 1000, PULL), ("aaaaaaaa", T0 + 900, PULL), *BASE)
    diffs = {("ffffffff", "aaaaaaaa"): [LEDGER], ("aaaaaaaa", "ffffffff"): [LEDGER],
             ("5cc604e2", "ffffffff"): ["src/x.py"], ("5cc604e2", "aaaaaaaa"): ["src/x.py"]}

    def anc(older, newer):           # aaaaaaaa is the parent of ffffffff
        return {("aaaaaaaa", "ffffffff"): True, ("ffffffff", "aaaaaaaa"): False}.get(
            (older[:8], newer[:8]))
    state, note = src.verdict(text, [skew, good], tagged=False, now=NOW,
                              diff_names=_diffs(diffs), is_ancestor=anc)
    assert state == "pass", note                       # the ruling on code sha A counts
    assert "ffffffff\u2192aaaaaaaa" in note
    ledger_ruled = SOAK.replace("`cccccccc` ACCEPTED", "`cccccccc` and `ffffffff` ACCEPTED")
    state, note = src.verdict(ledger_ruled, [skew, good], tagged=False, now=NOW,
                              diff_names=_diffs(diffs), is_ancestor=anc)
    assert state == "fail" and "aaaaaaaa" in note       # a ledger ruling never covers A


def test_r2_f4_unreadable_ancestry_falls_back_to_pull_order_and_says_so():
    log = _reflog(("ffffffff", T0 + 1000, PULL), ("aaaaaaaa", T0 + 900, PULL), *BASE)
    text = SOAK.replace("\n## Rulings on gaps",
                        "| x | `aaaaaaaa` | X + | **exit 0**, 9/9 PASS | |\n\n## Rulings on gaps")
    state, note = src.verdict(text, [log], tagged=False, now=NOW,
                              diff_names=_diffs({("aaaaaaaa", "ffffffff"): [LEDGER]}),
                              is_ancestor=lambda a, b: None)
    assert state == "pass" and "root by pull order" in note


def test_r3_n2_no_unique_ancestry_root_is_said():
    """Diverged members (every is_ancestor False): pull-order root, SAID."""
    log = _reflog(("ffffffff", T0 + 1000, PULL), ("aaaaaaaa", T0 + 900, PULL), *BASE)
    text = SOAK.replace("\n## Rulings on gaps",
                        "| x | `aaaaaaaa` | X + | **exit 0**, 9/9 PASS | |\n\n## Rulings on gaps")
    state, note = src.verdict(text, [log], tagged=False, now=NOW,
                              diff_names=_diffs({("aaaaaaaa", "ffffffff"): [LEDGER]}),
                              is_ancestor=lambda a, b: False)
    assert state == "pass" and "root by pull order" in note


# ── Fix 2 (12-21): honest_status's OWN per-SHA record is evidence too ──
def _rec(short, rc=0, **kw):
    r = {"head_full": FULL[short], "exit_code": rc, "instrument": "honest_status",
         "ran_full_suite": True, "scope_narrowed": False, "dirty_tree": False}
    r.update(kw)
    return r


def _vr(text, *logs, records=(), now=NOW):
    return src.verdict(text, list(logs), tagged=False, now=now, records=records)


def test_fix2_a_record_alone_covers_a_deploy_with_no_row_and_is_said():
    log = _reflog(("dddddddd", T0 + 1000, PULL), *BASE)
    assert _vr(SOAK, log)[0] == "fail"                  # NONE FOUND row
    state, note = _vr(SOAK, log, records=[_rec("dddddddd")])
    assert state == "pass", note
    assert "own record" in note and "dddddddd" in note


@pytest.mark.parametrize("bad", [dict(rc=1), dict(ran_full_suite=False),
                                 dict(dirty_tree=True), dict(scope_narrowed=True)])
def test_fix2_a_record_that_is_not_a_full_clean_exit0_covers_nothing(bad):
    log = _reflog(("dddddddd", T0 + 1000, PULL), *BASE)
    rc = bad.pop("rc", 0)
    assert _vr(SOAK, log, records=[_rec("dddddddd", rc, **bad)])[0] == "fail"


def test_fix2_an_unreadable_history_makes_an_uncovered_deploy_unknown():
    """Fable r3 F-C: blind is never a gap — with the history unreadable, a
    deploy with no row MIGHT have a record: UNKNOWN (rc 2), never FAIL."""
    log = _reflog(("dddddddd", T0 + 1000, PULL), *BASE)
    state, note = _vr(SOAK, log, records=None)
    assert state == "unknown" and "verdict history UNREADABLE" in note
    assert "dddddddd" in note


def test_fable_r3_garbled_lines_make_an_uncovered_deploy_unknown_and_are_said():
    log = _reflog(("dddddddd", T0 + 1000, PULL), *BASE)
    state, note = src.verdict(SOAK, [log], tagged=False, now=NOW,
                              records=[_rec("5cc604e2")], garbled=2)
    assert state == "unknown" and "2 unreadable line(s)" in note


def test_fable_r4_n1_a_readable_record_still_covers_beside_garbled_lines():
    """Fable r4 nit 1 — F-A pinned at the CONSUMER: one torn line must not
    blind the WHOLE history (r3 F-A). Mutant `recs = () if garbled` survived
    every test; a readable record for the deploy covers it, blindness SAID."""
    log = _reflog(("dddddddd", T0 + 1000, PULL), *BASE)
    state, note = src.verdict(SOAK, [log], tagged=False, now=NOW,
                              records=[_rec("dddddddd")], garbled=1)
    assert state == "pass", note
    assert "1 unreadable line(s)" in note and "own record" in note


@pytest.mark.parametrize("kw", [dict(records=None), dict(records=[], garbled=1)])
def test_fable_r4_n2_a_blind_unknown_names_its_remedy(kw):
    """Fable r4 nit 2: UNKNOWN must say what clears it — the history PATH,
    how a garbled line is cleared, and that a row/ruling still clears the
    deploy. A blind verdict with no remedy is a page with no runbook."""
    log = _reflog(("dddddddd", T0 + 1000, PULL), *BASE)
    state, note = src.verdict(SOAK, [log], tagged=False, now=NOW,
                              history="/x/honest_verdicts.jsonl", **kw)
    assert state == "unknown", note
    assert "/x/honest_verdicts.jsonl" in note
    assert "exit-0 row or an ACCEPTED ruling" in note
    # Fable r5 nit 1: clearing a line clears the BLINDNESS, not the gate
    assert "still needs" in note
    if kw.get("garbled"):
        assert "not one plain-ASCII JSON object" in note
    else:   # Fable r5 F3: an unopenable file is not told to edit lines
        assert "make it readable" in note and "JSON object" not in note


def test_fable_r4_n2_main_hands_the_history_path_to_the_verdict(tmp_path, monkeypatch, capsys):
    h = tmp_path / "h.jsonl"
    h.write_bytes(b"\0" * 64)
    plans = tmp_path / ".claude" / "plans"
    plans.mkdir(parents=True)
    (plans / "rel1_v0.8.0_soak.md").write_text(SOAK, encoding="utf-8")
    monkeypatch.setattr(src, "fetch_reflogs",
                        lambda hosts: [_reflog(("dddddddd", T0 + 1000, PULL), *BASE)])
    monkeypatch.setattr(src, "_tagged", lambda repo, v: False)
    monkeypatch.setattr(src.time, "time", lambda: NOW)
    assert src.main(["--repo", str(tmp_path), "--verdict-history", str(h)]) == 2
    assert str(h) in capsys.readouterr().out


def test_fable_r3_a_blind_history_never_unpasses_a_fully_covered_soak():
    log = _reflog(*BASE)                                 # both deploys have exit-0 rows
    for kw in (dict(records=None), dict(records=[], garbled=3)):
        state, note = src.verdict(SOAK, [log], tagged=False, now=NOW, **kw)
        assert state == "pass", (kw, note)


@pytest.mark.parametrize("shape", ["nul_filled", "unopenable_dir"])
def test_fable_r3_g2_main_hands_a_blind_history_to_the_verdict(tmp_path, monkeypatch, shape):
    """Fable r3 G2: `read_verdict_history(...) or []` at the consumer survived
    every test — pin the WIRING: a garbled OR unopenable history + an
    uncovered deploy exits 2 through main()."""
    h = tmp_path / "h.jsonl"
    if shape == "nul_filled":
        h.write_bytes(b"\0" * 4096)
    else:
        h.mkdir()
    plans = tmp_path / ".claude" / "plans"
    plans.mkdir(parents=True)
    (plans / "rel1_v0.8.0_soak.md").write_text(SOAK, encoding="utf-8")
    monkeypatch.setattr(src, "fetch_reflogs",
                        lambda hosts: [_reflog(("dddddddd", T0 + 1000, PULL), *BASE)])
    monkeypatch.setattr(src, "_tagged", lambda repo, v: False)
    monkeypatch.setattr(src.time, "time", lambda: NOW)
    assert src.main(["--repo", str(tmp_path), "--verdict-history", str(h)]) == 2


def test_fix2_a_record_on_a_folded_member_covers_its_group():
    log = _reflog(("ffffffff", T0 + 1000, PULL), ("aaaaaaaa", T0 + 900, PULL), *BASE)
    state, note = src.verdict(SOAK, [log], tagged=False, now=NOW, records=[_rec("ffffffff")],
                              diff_names=_diffs({("aaaaaaaa", "ffffffff"): [LEDGER]}),
                              is_ancestor=lambda a, b: a == FULL["aaaaaaaa"])
    assert state == "pass", note


def test_fix2_main_reads_the_history_named_on_the_command_line(tmp_path, monkeypatch):
    import json
    h = tmp_path / "h.jsonl"
    h.write_text(json.dumps(_rec("dddddddd")) + "\n", encoding="utf-8")
    seen = {}
    real = src.verdict

    def spy(*a, **kw):
        seen["records"] = kw.get("records")
        return real(*a, **kw)
    monkeypatch.setattr(src, "verdict", spy)
    monkeypatch.setattr(src, "fetch_reflogs", lambda hosts: [])
    plans = tmp_path / ".claude" / "plans"
    plans.mkdir(parents=True)
    (plans / "rel1_v0.8.0_soak.md").write_text(SOAK, encoding="utf-8")
    monkeypatch.setattr(src, "_tagged", lambda repo, v: False)
    src.main(["--repo", str(tmp_path), "--verdict-history", str(h)])
    assert seen["records"] and seen["records"][0]["head_full"] == FULL["dddddddd"]


def test_fix2_review_an_unimportable_ledger_is_unknown_not_fail(tmp_path, monkeypatch, capsys):
    """review (12-21): the ledger import sat at module level, outside main's
    crash→UNKNOWN net — a blind reader read as 'write the rows' (rc 1)."""
    import sys
    plans = tmp_path / ".claude" / "plans"
    plans.mkdir(parents=True)
    (plans / "rel1_v0.8.0_soak.md").write_text(SOAK, encoding="utf-8")
    import mini_dudeai
    monkeypatch.setitem(sys.modules, "mini_dudeai.calibration_ledger", None)
    # `from pkg import x` reads the package ATTRIBUTE first — drop it too
    monkeypatch.delattr(mini_dudeai, "calibration_ledger", raising=False)
    # a FRESH load: the module already imported above holds the real ledger
    spec = importlib.util.spec_from_file_location("soak_rows_check_fresh", _SPEC.origin)
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)          # must not raise at import time
    monkeypatch.setattr(fresh, "fetch_reflogs", lambda hosts: [])
    assert fresh.main(["--repo", str(tmp_path)]) == 2
    assert "UNKNOWN" in capsys.readouterr().out


def test_fable_r2_f1_a_record_covers_only_its_own_sha():
    """Fable r2 F1: mutant record_verifies(r, r["head_full"]) let ONE valid
    record cover every deploy and the suite stayed green."""
    log = _reflog(("dddddddd", T0 + 1000, PULL), *BASE)
    state, note = _vr(SOAK, log, records=[_rec("5cc604e2")])
    assert state == "fail" and "dddddddd" in note
