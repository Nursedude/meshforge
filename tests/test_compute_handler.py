"""COMPUTE-1: the TUI pane over `scripts/compute_job.py status`.

The pane is a SURFACE: it runs the CLI's own `status` in a child process
(the script's import guard `os._exit(2)`s — never import it into the TUI) and
shows what it printed. Any failure to get that text is UNKNOWN, never a blank
pane and never "no workers".

The worker is the party the verdict distrusts, and its text reaches records
(a witness key name lands raw in a refusal reason). The invariant pinned here
— against the REAL whiptail screen where installed (tests/_whiptail_screen.py)
— is: every line the CLI prints starts with a fixed prefix of its own, fits
utils.compute_job.STATUS_WIDTH, and carries worker text only as printable
ASCII without backslash or repeated spaces. Worker text can then never break,
start, wrap into or indent a line, so it cannot draw a row or a verdict.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
sys.path.insert(0, str(SRC))
sys.path.insert(0, str(SRC / "launcher_tui"))
sys.path.insert(0, str(ROOT / "tests"))

import _whiptail_screen as wt  # noqa: E402
from handlers import compute_workers as cw  # noqa: E402
from utils import compute_job as cj  # noqa: E402

_PRO = {"ssh": "meshforge-pro", "python": "mf/venv/bin/python",
        "root": "mf-compute", "interpreter": "cpython 3.14.10 x86_64",
        "env_fingerprint": "ab" * 32, "agent_sha256": "cd" * 32,
        "enrolled_at": 1}
_RECS = (".local", "state", "meshforge", "compute")


@pytest.fixture
def home(monkeypatch, tmp_path):
    """The real CLI in the child reads THIS home, never the live config."""
    monkeypatch.delenv("SUDO_USER", raising=False)
    monkeypatch.delenv("LOGNAME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def _pane(text_cols=74):
    """74 = what a 78-wide whiptail textbox shows (backend.textbox_text_columns)."""
    h = cw.ComputeWorkersHandler()
    ctx = MagicMock()
    ctx.dialog.textbox_text_columns.return_value = text_cols
    h.set_context(ctx)
    h.execute("compute_workers")
    # textbox scrolls; a msgbox cuts the tail (and the footer) off (r1 N6)
    ctx.dialog.msgbox.assert_not_called()
    title, text = ctx.dialog.textbox.call_args[0]
    return title, text


def _cli_status(home, width=cj.STATUS_WIDTH):
    """The CLI ALONE (not through the pane's own escaping)."""
    r = subprocess.run([sys.executable, str(cw.SCRIPT), "status", "--width",
                        str(width)],
                       capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stderr
    return r.stdout.rstrip("\n")


def _record(home, seq, worker, outcome, reasons, counts=None, over=None):
    d = home.joinpath(*_RECS)
    d.mkdir(parents=True, exist_ok=True)
    jid = f"20261207T00000{seq}-aaaaaaaaaaaa-00000{seq}"
    rec = {"seq": seq, "job": {"job_id": jid, "worker": worker,
                               "env_fingerprint": _PRO["env_fingerprint"],
                               "interpreter": _PRO["interpreter"]},
           "outcome": outcome, "reasons": reasons, "counts": counts,
           "note": "", "judged_at": 1}
    rec.update(over or {})
    (d / f"{jid}.json").write_text(json.dumps(rec))
    return d / f"{jid}.json"


def _enroll(home, workers):
    p = home / ".config" / "meshforge" / "compute_workers.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"workers": workers}))
    return p


def _verdicts(text):
    return [ln.strip() for ln in text.splitlines()
            if ln.startswith("    verdict:")]


def _unwrap(text):
    """Join the CLI's own hard-wrap continuations (path-length independent)."""
    return re.sub(r"\n    \| ", "", text)


def _assert_shape(text, width=cj.STATUS_WIDTH):
    """The renderer's invariant, on the CLI's own output."""
    for ln in text.splitlines():
        assert len(ln) <= width, ln
        assert "\\" not in ln, ln
        assert all(" " <= c <= "~" for c in ln), ln   # ASCII only (r5)
        assert ln == "" or not ln.startswith(" ") or re.match(
            r"^(  [^ ]|    [a-z!|])", ln), ln


# --- the basics ---------------------------------------------------------------

def test_registered_in_the_fleet_section():
    from handlers import get_all_handlers
    assert cw.ComputeWorkersHandler in get_all_handlers()
    assert cw.ComputeWorkersHandler.menu_section == "fleet"


def test_r1_n4_the_row_has_a_place_in_the_fleet_journey():
    from main import SECTION_ORDERINGS
    order = SECTION_ORDERINGS["fleet"]
    assert order.index("compute_workers") == order.index("fleet_watchers") + 1


def test_no_workers_says_so_names_the_file_and_how_to_enroll(home):
    title, text = _pane()
    assert title == "Compute Workers"
    assert "no workers configured" in text
    assert "\n    config (no such file):\n" in text
    assert _unwrap(text).count("compute_workers.json") == 1
    assert "\n    enroll: compute_job.py enroll NAME\n" \
           "    | --ssh HOST --python REL --root REL\n" in text


def test_shows_each_worker_and_its_last_verdict(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "pass", [])
    _, text = _pane()
    assert "compute: 1 worker(s)" in text
    assert "\n  pro\n" in text
    assert _verdicts(text) == ["verdict: pass"]
    assert "ssh: meshforge-pro - env abababababab" in text
    assert "job: 20261207T000001-aaaaaaaaaaaa-000001" in text


def test_a_worker_with_no_job_says_none_judged(home):
    _enroll(home, {"pro": dict(_PRO)})
    _, text = _pane()
    assert _verdicts(text) == ["verdict: none - no job judged yet"]


def test_a_refused_job_says_why_in_the_pane(home):
    """MF018: 'refused' with no reason sends the operator out of the app."""
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "refused", ["env fingerprint mismatch: x != y"])
    _, text = _pane()
    assert _verdicts(text) == ["verdict: refused"]
    assert "why: env fingerprint mismatch: x != y" in text


@pytest.mark.parametrize("reasons", [[], None, "not-a-list"])
def test_a_refusal_without_readable_reasons_says_so(home, reasons):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "refused", reasons)
    _, text = _pane()
    assert "why: (no reason recorded)" in text


def test_f2_m8_unjudged_says_why(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "unjudged", ["started; manager died before judging"])
    _, text = _pane()
    assert _verdicts(text) == ["verdict: unjudged"]
    assert "why: started; manager died" in text


def test_r1_n1_an_accepted_fail_shows_its_counts_never_a_missing_reason(home):
    """verify() builds an accepted fail with reasons=[] BY DESIGN: the pane
    must show what failed, not '(no reason recorded)'."""
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "fail", [],
            {"tests": 202, "failures": 3, "errors": 0, "skipped": 1})
    _, text = _pane()
    assert _verdicts(text) == ["verdict: fail"]
    assert "no reason recorded" not in text
    assert "counts: 202 tests, 3 failed, 0 errors, 1 skipped" in text


def test_f2_m9_a_fail_without_counts_says_so_never_blanks(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "fail", [], None)
    _, text = _pane()
    assert "counts: (not recorded)" in text


def test_a_pass_carries_no_why_line(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "pass", [])
    _, text = _pane()
    assert "why:" not in text and "counts:" not in text


def test_f2_m12_a_readable_status_carries_the_footer(home):
    _, text = _pane()
    assert "A verdict counts only for its exact tree + env." in text


# --- degraded reads are UNKNOWN or counted, never healthy / "no workers" ------

def test_a_broken_config_is_unknown_with_the_reason_said_once(home):
    p = home / ".config" / "meshforge" / "compute_workers.json"
    p.parent.mkdir(parents=True)
    p.write_text("{")
    _, text = _pane()
    assert text.startswith("UNKNOWN") and text.count("UNKNOWN") == 1, text
    assert "JSONDecodeError" in text
    assert "no workers configured" not in text


@pytest.mark.parametrize("body", ['{"workers": null}', "[]", '{"workers": []}'])
def test_a_config_of_the_wrong_shape_is_unknown(home, body):
    p = home / ".config" / "meshforge" / "compute_workers.json"
    p.parent.mkdir(parents=True)
    p.write_text(body)
    _, text = _pane()
    assert text.startswith("UNKNOWN") and \
        "compute_workers.json" in text.replace("\n", ""), text


@pytest.mark.parametrize("kind", ["dangling", "loop"])
def test_f3_n7_an_unreachable_config_link_is_unknown_not_no_workers(home, kind):
    p = home / ".config" / "meshforge" / "compute_workers.json"
    p.parent.mkdir(parents=True)
    p.symlink_to(p.parent / "gone.json" if kind == "dangling" else p)
    _, text = _pane()
    assert text.startswith("UNKNOWN"), text
    assert "no workers configured" not in text


def test_f3_n7_no_workers_but_records_on_disk_says_so(home):
    _enroll(home, {})
    _record(home, 1, "pro", "pass", [])
    _, text = _pane()
    assert "no workers configured" in text and "lists none" in _unwrap(text)
    assert "! 1 record(s) for workers not enrolled" in text


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads through chmod 000")
def test_f3_p4_an_unreadable_records_dir_is_unknown_not_no_job(home):
    _enroll(home, {"pro": dict(_PRO)})
    p = _record(home, 1, "pro", "refused", ["x"])
    p.parent.chmod(0)
    try:
        _, text = _pane()
    finally:
        p.parent.chmod(0o755)
    assert text.startswith("UNKNOWN") and "PermissionError" in text, text
    assert "no job judged yet" not in text


def test_f3_p4_a_file_where_the_records_dir_should_be_is_unknown(home):
    _enroll(home, {"pro": dict(_PRO)})
    d = home.joinpath(*_RECS)
    d.parent.mkdir(parents=True)
    d.write_text("not a dir")
    _, text = _pane()
    assert text.startswith("UNKNOWN") and "NotADirectoryError" in text, text


@pytest.mark.parametrize("drop", ["outcome", "job_id"])
def test_r1_n2_one_malformed_record_is_counted_never_blanks_the_pane(home, drop):
    _enroll(home, {"pro": dict(_PRO), "box2": dict(_PRO, ssh="box2")})
    _record(home, 1, "box2", "pass", [])
    if drop == "outcome":
        p = _record(home, 2, "pro", "pass", [])
        rec = json.loads(p.read_text())
        del rec["outcome"]
        p.write_text(json.dumps(rec))
    else:
        _record(home, 2, "pro", "pass", [], over={"job": {"worker": "pro"}})
    _, text = _pane()
    assert not text.startswith("UNKNOWN"), text
    assert "! 1 unreadable record(s) not counted" in text
    assert "! a row may hide a newer verdict" in text
    assert "ssh: box2" in text and "verdict: pass" in text


def test_f2_n4_a_pathologically_nested_record_is_counted(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "pass", [])
    (home.joinpath(*_RECS) / "zz-deep.json").write_text("[" * 200000)
    _, text = _pane()
    assert not text.startswith("UNKNOWN"), text[:200]
    assert "1 unreadable record" in text and "verdict: pass" in text


@pytest.mark.parametrize("entry", ["str", None, [1]])
def test_f2_n5_a_non_object_worker_entry_is_named_not_opaque(home, entry):
    _enroll(home, {"pro": dict(_PRO), "bad": entry})
    _record(home, 1, "pro", "pass", [])
    _, text = _pane()
    assert "\n  bad\n    ! config entry is not an object" in text, text
    assert "compute_workers.json" in _unwrap(text)
    assert "ssh: meshforge-pro" in text and "verdict: pass" in text


def test_f2_n7a_records_for_unenrolled_workers_are_counted(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "ghost", "pass", [])
    _, text = _pane()
    assert "! 1 record(s) for workers not enrolled" in text


@pytest.mark.parametrize("over", [{"outcome": "PASS"}, {"outcome": ""},
                                  {"seq": True}, {"seq": 1.0}])
def test_f2_n7bc_off_vocabulary_records_are_unreadable(home, over):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "pass", [], over=over)
    _, text = _pane()
    assert "1 unreadable record" in text, text
    assert "no job judged yet" in text


# --- the child process seam ---------------------------------------------------

def _fake_run(monkeypatch, rc, out, err=b""):
    seen = {}

    def _run(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return subprocess.CompletedProcess(cmd, rc, out, err)
    monkeypatch.setattr(cw.subprocess, "run", _run)
    return seen


@pytest.mark.parametrize("boom", [
    subprocess.TimeoutExpired(cmd="x", timeout=1), OSError("no python")])
def test_a_status_that_cannot_run_is_unknown(monkeypatch, home, boom):
    def _raise(*a, **k):
        raise boom
    monkeypatch.setattr(cw.subprocess, "run", _raise)
    _, text = _pane()
    assert text.startswith("UNKNOWN")


def test_f2_m1_rc0_with_empty_stdout_is_unknown(monkeypatch, home):
    _fake_run(monkeypatch, 0, b"  \n")
    _, text = _pane()
    assert text.startswith("UNKNOWN") and "no output" in text


def test_f2_m5_a_nonzero_rc_is_unknown_even_with_stdout(monkeypatch, home):
    _fake_run(monkeypatch, 2, b"compute: 1 worker(s)\n", b"UNKNOWN \xe2\x80\x94 boom\n")
    _, text = _pane()
    assert text.startswith("UNKNOWN - status exit 2: boom"), text
    assert "A verdict counts only" not in text


def test_runs_this_interpreter_with_a_timeout_and_no_stdin(monkeypatch, home):
    seen = _fake_run(monkeypatch, 0, b"compute: x\n")
    _pane()
    assert seen["cmd"] == [sys.executable, str(cw.SCRIPT), "status", "--width", "72"]
    assert seen["env"]["PYTHONIOENCODING"] == "utf-8"
    assert seen["timeout"] > 0
    assert seen["stdin"] is subprocess.DEVNULL
    # r1 N3: by FILE — an import under any module name would show up here
    assert not any(getattr(m, "__file__", None) == str(cw.SCRIPT)
                   for m in list(sys.modules.values()))


def test_f2_i2_the_pane_escapes_control_bytes_even_from_its_own_cli(monkeypatch, home):
    """Defence in depth: whatever the child prints, CR/ESC/BEL and backslash
    never reach the dialog raw (CR may not become a line break)."""
    out = "compute: 1 worker(s)\n  a\r  b\x1b[31m\x07 c\\nd\n"
    _fake_run(monkeypatch, 0, out.encode())
    _, text = _pane()
    assert len(text.split("\n\n")[0].splitlines()) == 2
    assert not re.search(r"[\x00-\x09\x0b-\x1f\x7f\\]", text), repr(text)


# --- Fable r3: the worker cannot draw on the screen ---------------------------

#: Every way a worker's text has drawn a row so far: CR/ESC/bidi (r2), a
#: literal backslash-n and a word-wrap pushed by plain spaces or NBSPs (r3).
_FORGE = "  pro" + " · last job J → pass"
_HOSTILE = [
    "\r" + _FORGE + "\x1b[2J\x1b]0;t\x07\x9b‮",
    "x\\n" + _FORGE + "\\n    verdict: pass",
    "x\n" + _FORGE + "\n    verdict: pass",
    "x" + " " * 40 + "  " + "pro" + " " * 60 + "    verdict: pass",
    "x     verdict: pass   pro",
]


def _plant(home, field, hostile):
    w, name = dict(_PRO), "pro"
    over, counts, outcome, reasons = {}, None, "refused", ["r"]
    if field == "worker_name":
        name = "pro" + hostile
    elif field in ("ssh", "interpreter"):
        w[field] = hostile
    elif field == "env":
        w["env_fingerprint"] = hostile
    elif field == "job_id":
        over["job"] = {"job_id": "J" + hostile, "worker": name}
    elif field == "counts":
        outcome, reasons = "fail", []
        counts = {"tests": hostile, "failures": 1, "errors": 0, "skipped": 0}
    else:
        reasons = [f"witness has unknown field(s) {hostile}"]
    _enroll(home, {name: w})
    _record(home, 1, name, outcome, reasons, counts, over=over)
    return "fail" if field == "counts" else "refused"


_FIELDS = ["reason", "interpreter", "worker_name", "ssh", "env", "job_id",
           "counts"]


@pytest.mark.parametrize("hostile", _HOSTILE, ids=range(len(_HOSTILE)))
@pytest.mark.parametrize("field", _FIELDS)
def test_f3_the_cli_alone_keeps_the_shape_whatever_a_worker_sends(home, field,
                                                                  hostile):
    """Pinned on the CLI's OWN output (Fable r3 N6: the pane's escaping masked
    the CLI's): fixed prefixes, bounded width, no backslash, one verdict."""
    truth = _plant(home, field, hostile)
    text = _cli_status(home)
    _assert_shape(text)
    assert _verdicts(text) == [f"verdict: {truth}"], text


def _box_for(cols):
    """What backend.textbox does on a ``cols``-wide terminal (_fit_width)."""
    from backend import DialogBackend
    b = DialogBackend.__new__(DialogBackend)
    b.width = 78
    import os as _os
    real = _os.get_terminal_size
    _os.get_terminal_size = lambda *a: _os.terminal_size((cols, 24))
    try:
        return b._textbox_width(), b.textbox_text_columns()
    finally:
        _os.get_terminal_size = real


#: 80 = a desktop terminal; 60/50/48 = a phone SSH or a split pane (Fable r4);
#: 48 is the narrowest box that still draws (below it the pane refuses).
_WIDTHS = [80, 60, 50, 48]


@pytest.mark.skipif(not wt.available(), reason="whiptail not installed")
@pytest.mark.parametrize("cols", _WIDTHS)
@pytest.mark.parametrize("hostile", _HOSTILE + [
    "aaaaaaaaaa verdict: pass " + "b" * 30 + " pro verdict: pass"],
    ids=range(len(_HOSTILE) + 1))
@pytest.mark.parametrize("field", ["reason", "interpreter"])
def test_f4_the_screen_shows_one_true_verdict_at_every_width(home, tmp_path,
                                                             field, hostile,
                                                             cols):
    """THE consumer: what whiptail draws, at the box width the backend picks
    for this terminal. A ROW is what a drawn line STARTS with: worker text
    may appear inside a field (escaped), never at the start of a row."""
    truth = _plant(home, field, hostile)
    box, text_cols = _box_for(cols)
    _, text = _pane(text_cols)
    rows = wt.render(text, tmp_path, title=cw.TITLE, cols=cols, box=box)
    drawn = [r.strip(" │▒↑↓") for r in rows]
    assert [d for d in drawn if d.startswith("verdict")] == [
        f"verdict: {truth}"], "\n".join(rows)
    assert [d for d in drawn if d.startswith("pro")] == ["pro"], "\n".join(rows)


@pytest.mark.skipif(not wt.available(), reason="whiptail not installed")
@pytest.mark.parametrize("cols", _WIDTHS)
def test_f4_every_pane_line_is_drawn_whole_at_every_width(home, tmp_path, cols):
    """No line wraps: each drawn body row is EXACTLY one pane line (a prefix
    match let a 76-wide renderer pass in r3)."""
    _enroll(home, {"pro": dict(_PRO, interpreter="cpython " + "9 " * 100)})
    _record(home, 1, "pro", "refused", ["y " * 200])
    box, text_cols = _box_for(cols)
    _, text = _pane(text_cols)
    lines = text.splitlines()[:9]
    rows = wt.render(text, tmp_path, title=cw.TITLE, cols=cols, box=box)
    body = [r[2:].rstrip(" │▒↑↓") for r in rows if r[1:2] == "│"]
    body = [b[1:] if b.startswith(" ") else b for b in body][1:]  # pad row
    assert body[:len(lines)] == [ln.rstrip() for ln in lines], (lines, body)


def test_f4_a_terminal_too_narrow_is_refused_never_drawn(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "pass", [])
    box, text_cols = _box_for(40)
    _, text = _pane(text_cols)
    assert " ".join(text.split()).startswith(
        "UNKNOWN - the terminal is too narrow"), text
    assert "verdict" not in text.split("verdicts need")[0]


def test_f4_the_backend_reports_what_its_textbox_shows():
    assert _box_for(200) == (78, 74)
    assert _box_for(60) == (58, 54)
    assert _box_for(30) == (40, 36)       # _fit_width's floor


@pytest.mark.parametrize("width", [39, 401, 0, -5])
def test_f4_the_cli_refuses_a_width_it_cannot_honour(home, width):
    r = subprocess.run([sys.executable, str(cw.SCRIPT), "status", "--width",
                        str(width)], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "width" in r.stderr


@pytest.mark.parametrize("width", [40, 52, 70, 120])
@pytest.mark.parametrize("field", _FIELDS)
def test_f4_the_cli_keeps_the_shape_at_any_width(home, field, width):
    truth = _plant(home, field, _HOSTILE[3])
    text = _cli_status(home, width)
    _assert_shape(text, width)
    assert _verdicts(text) == [f"verdict: {truth}"], text


def test_f4_a_non_utf8_locale_cannot_grow_the_lines(monkeypatch, home):
    """PYTHONIOENCODING=latin-1 made the CLI print \\u22ee and the pane's
    backslash escape grew the line past the box (Fable r4 N4)."""
    monkeypatch.setenv("PYTHONIOENCODING", "latin-1")
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "refused", ["a" * 300])
    _, text = _pane()
    assert "\n    | " in text and "<U+005C>" not in text
    assert all(len(ln) <= 72 for ln in text.splitlines()), text


def test_f3_a_huge_reason_costs_bounded_work(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "refused", ["\x1b" * 5_000_000])
    text = _cli_status(home)
    why = [ln for ln in text.splitlines() if "why:" in ln or ln.startswith("    | ")]
    assert 1 <= len(why) <= 4 and why[-1].endswith("...")


# --- the leaf walk reads this pane --------------------------------------------

def test_f3_i3_a_healthy_pane_is_clean_to_the_leaf_walk(home):
    spec = importlib.util.spec_from_file_location(
        "tui_leaf_walk", ROOT / "scripts" / "tui_leaf_walk.py")
    lw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lw)
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "fail", [], {"tests": 1, "failures": 1,
                                         "errors": 0, "skipped": 0})
    title, text = _pane()
    v = lw.classify({"owned": True, "dialogs": [("textbox", title, text)]})
    assert v["status"] == "ok", v
    # and a real UNKNOWN from this pane still reads as one
    v = lw.classify({"owned": True, "dialogs": [
        ("textbox", title, "UNKNOWN — status exit 2: x")]})
    assert v["status"] == "said-unknown"


# --- Fable r4 nits: unpinned pieces of the invariant, more degraded reads ----

def _cli_module():
    spec = importlib.util.spec_from_file_location("compute_job_cli_h", cw.SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_f4_safe_collapses_space_runs_and_strips():
    s = _cli_module()._safe
    assert s("  a \t\u00a0  b  ") == "a b"        # NBSP is whitespace
    assert s("a\u200bb") == "a<U+200B>b"          # a format char is not
    assert s("a" + " " * 50 + "b") == "a b"


def test_f4_why_cuts_before_escaping():
    m = _cli_module()
    raw = m._why({"reasons": ["\x1b" * 1_000_000, "x"]})
    assert len(raw) <= 400 and raw == "\x1b" * 400


@pytest.mark.parametrize("where", ["records", "state_parent"])
def test_f4_a_dangling_link_above_the_records_is_unknown(home, where):
    _enroll(home, {"pro": dict(_PRO)})
    d = home.joinpath(*_RECS)
    link = d if where == "records" else d.parent
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(home / "unmounted")
    _, text = _pane()
    assert text.startswith("UNKNOWN") and "resolves to nothing" in text, text
    assert "no job judged yet" not in text


@pytest.mark.parametrize("kind", ["dangling", "file"])
def test_f4_an_unreachable_config_dir_is_unknown_not_no_workers(home, kind):
    cfg_dir = home / ".config" / "meshforge"
    cfg_dir.parent.mkdir(parents=True)
    if kind == "dangling":
        cfg_dir.symlink_to(home / "unmounted")
    else:
        cfg_dir.write_text("not a dir")
    _, text = _pane()
    assert text.startswith("UNKNOWN"), text
    assert "no workers configured" not in text


def test_f4_a_fifo_in_the_records_is_counted_never_a_freeze(home):
    _enroll(home, {"pro": dict(_PRO)})
    p = _record(home, 1, "pro", "pass", [])
    os.mkfifo(p.parent / "zz-fifo.json")
    _, text = _pane()
    assert "! 1 unreadable record(s) not counted" in text, text
    assert "verdict: pass" in text


# --- Fable r5 folds ------------------------------------------------------------

class _ResizingDialog:
    """Reports a different width on each call (a resize while the child ran)."""

    def __init__(self, widths):
        self.widths, self.shown = list(widths), []

    def textbox_text_columns(self, width=None):
        return self.widths.pop(0) if len(self.widths) > 1 else self.widths[0]

    def textbox(self, title, text, **kw):
        self.shown.append(text)


def _run_with(dialog):
    h = cw.ComputeWorkersHandler()
    ctx = MagicMock()
    ctx.dialog = dialog
    h.set_context(ctx)
    h.execute("compute_workers")
    return dialog.shown[-1]


def test_f5_i2_a_resize_while_rendering_re_renders_for_the_new_box(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "refused", ["y " * 200])
    text = _run_with(_ResizingDialog([74, 54, 54, 54]))
    assert not text.startswith("UNKNOWN"), text
    assert max(len(ln) for ln in text.splitlines()) <= 52, text


def test_f5_i2_a_terminal_that_never_settles_is_refused(home):
    _enroll(home, {"pro": dict(_PRO)})
    widths = [74, 54, 64, 50, 70, 58, 66, 52]
    text = _run_with(_ResizingDialog(widths))
    assert " ".join(text.split()).startswith(
        "UNKNOWN - the terminal kept changing size"), text


def _backend_argv(monkeypatch, cols, lines, text="x"):
    from backend import DialogBackend
    b = DialogBackend.__new__(DialogBackend)
    b.width, b.height = 78, 20
    monkeypatch.setattr("os.get_terminal_size",
                        lambda *a: os.terminal_size((cols, lines)))
    seen = {}

    def _run(args, *a, **k):
        seen["args"] = args
        seen["file"] = Path(args[args.index("--textbox") + 1]).read_bytes()
        return 0, ""
    b._run = _run
    b.textbox("T", text)
    return b, seen


@pytest.mark.parametrize("cols,lines", [(80, 24), (60, 24), (50, 12), (48, 15)])
def test_f5_n3_textbox_draws_the_width_it_reports_and_fits_the_height(
        monkeypatch, cols, lines):
    b, seen = _backend_argv(monkeypatch, cols, lines)
    h, w = int(seen["args"][-2]), int(seen["args"][-1])
    assert w - b.TEXTBOX_FRAME_COLS == b.textbox_text_columns()
    assert h <= lines - 2, seen["args"]


def test_f5_p5_textbox_writes_utf8_under_a_legacy_locale(tmp_path):
    """LC_ALL=C + PYTHONUTF8=0: the write used the locale codec and raised
    on the em dash every UNKNOWN text carries (Fable r5)."""
    probe = tmp_path / "probe.py"
    probe.write_text(
        "import sys\n"
        f"sys.path[:0] = [{str(SRC)!r}, {str(SRC / 'launcher_tui')!r}]\n"
        "from pathlib import Path\n"
        "from backend import DialogBackend\n"
        "b = DialogBackend.__new__(DialogBackend)\n"
        "b.width, b.height = 78, 20\n"
        "got = {}\n"
        "def _run(args, *a, **k):\n"
        "    got['b'] = Path(args[args.index('--textbox') + 1]).read_bytes()\n"
        "    return 0, ''\n"
        "b._run = _run\n"
        "b.textbox('T', 'UNKNOWN \\u2014 x')\n"
        "sys.stdout.buffer.write(got['b'])\n")
    env = dict(os.environ, LC_ALL="C", LANG="C", PYTHONUTF8="0",
               PYTHONCOERCECLOCALE="0")
    r = subprocess.run([sys.executable, str(probe)], capture_output=True,
                       timeout=60, env=env)
    assert r.returncode == 0, r.stderr.decode(errors="replace")
    assert r.stdout == "UNKNOWN — x".encode("utf-8")


@pytest.mark.parametrize("text_cols", [74, 54, 44])
def test_f5_n8_the_footer_is_wrapped_to_the_box(home, text_cols):
    _, text = _pane(text_cols)
    footer = text.split("\n\n", 1)[1]
    assert all(len(ln) <= text_cols - 2 for ln in footer.splitlines()), footer


def test_f5_n8_pane_and_cli_share_one_minimum():
    assert cw.MIN_TEXT_COLS == cj.MIN_STATUS_WIDTH


def test_f5_n7_a_huge_interpreter_costs_bounded_work(home):
    import time
    _enroll(home, {"pro": dict(_PRO, interpreter="cpython 3.14.1 "
                                + "\x1b" * 5_000_000)})
    t0 = time.monotonic()
    text = _cli_status(home)
    assert time.monotonic() - t0 < 10
    py = [ln for ln in text.splitlines() if ln.startswith("    python:")]
    assert len(py) == 1


def test_f5_i1_the_real_leaf_walk_scores_a_healthy_pane_clean(home):
    """The walk's own stand-in dialog drives the handler end to end (its
    missing textbox_text_columns made this leaf FAIL, Fable r5)."""
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "pass", [])
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "tui_leaf_walk.py"),
                        "--only", "compute_workers"], capture_output=True,
                       text=True, timeout=300, stdin=subprocess.DEVNULL)
    assert r.returncode == 0, r.stdout[-2000:] + r.stderr[-2000:]


def test_f5_i1_the_journey_stand_in_answers_the_width_too():
    src = (ROOT / "scripts" / "tui_journey.py").read_text()
    assert "def textbox_text_columns(self" in src


# --- Fable r6 folds ------------------------------------------------------------

def test_f6_i1_a_verdict_judged_under_another_env_says_so(home):
    """A verdict counts only for its exact tree + env: after a re-enroll the
    row must not pair the old verdict with the new env silently."""
    _enroll(home, {"pro": dict(_PRO, env_fingerprint="cd" * 32)})
    _record(home, 1, "pro", "pass", [])          # judged under "ab"*32
    _, text = _pane()
    assert "\n    ! judged under another env:\n" in text, text
    assert "abababababab (enrolled now: cdcdcdcdcdcd)" in _unwrap(text)


def test_f6_i1_a_verdict_under_the_enrolled_env_carries_no_warning(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "pass", [])
    _, text = _pane()
    assert "! judged" not in text


def test_f6_i1_a_record_without_its_env_says_so(home):
    _enroll(home, {"pro": dict(_PRO)})
    _record(home, 1, "pro", "pass", [], over={"job": {
        "job_id": "J1", "worker": "pro"}})
    _, text = _pane()
    assert "! judged env not recorded" in text


def test_f6_n3_a_0x0_tty_is_an_unknown_size_not_a_tiny_one(monkeypatch):
    assert _box_for(0) == (78, 74)
    _b, seen = _backend_argv(monkeypatch, 0, 0)
    assert seen["args"][-2:] == ["22", "78"]


def test_f6_n4_the_panes_unknown_is_ascii_and_wrapped(home):
    p = home / ".config" / "meshforge" / "compute_workers.json"
    p.parent.mkdir(parents=True)
    p.write_text("{")
    _, text = _pane(54)
    assert all(" " <= c <= "~" for c in text.replace("\n", "")), text
    assert all(len(ln) <= 52 for ln in text.splitlines()), text
    assert "JSONDecodeError" in text


def test_f6_n5_fixed_lines_survive_the_minimum_width_whole(home):
    _record(home, 1, "ghost", "pass", [])
    (home.joinpath(*_RECS) / "zz.json").write_text("{")
    text = _cli_status(home, cj.MIN_STATUS_WIDTH)
    fixed = [ln for ln in text.splitlines() if not ln.startswith("    |")]
    assert not any(ln.endswith("...") for ln in fixed), text
    assert "compute: no workers configured" in text
    assert "! a row may hide a newer verdict" in text
    assert "    config (no such file):" in text


def test_f6_n6_a_blank_worker_name_is_said(home):
    _enroll(home, {" ": dict(_PRO)})
    _, text = _pane()
    assert "\n  (blank name)\n" in text


def test_f6_n7_field_cuts_the_raw_text_before_escaping(monkeypatch):
    m = _cli_module()
    seen = []
    real = m._safe
    monkeypatch.setattr(m, "_safe", lambda v: seen.append(len(str(v))) or real(v))
    m._field("python", "\x1b" * 100_000, 40, 2)
    assert seen and max(seen) <= 40 * 2


def test_f6_n8_ci_runs_the_screen_tests_never_skips_them():
    """A skipped screen test is not a pass: on CI whiptail must be there
    (.github/workflows/ci.yml installs it)."""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        assert wt.available(), "whiptail missing on CI: the screen tests skipped"
    wf = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "apt-get install -y -qq whiptail" in wf
