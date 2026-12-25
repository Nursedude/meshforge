"""Tests for scripts/parity_check.py's pure check_parity() — the (findings, overall)
contract that watchdog probe_parity_drift consumes. The drift-handling branch is
unit-tested in test_watchdog_probes.py via an injected check_fn; here we lock the
overall-status computation and the in-sync happy path against the real repos.
"""

import importlib.util
import os
from pathlib import Path

import re
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
_HAS_MESHANCHOR = os.path.isdir("/opt/meshanchor")


def _load():
    spec = importlib.util.spec_from_file_location(
        "parity_check", ROOT / "scripts" / "parity_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_repo_missing_when_meshanchor_absent(tmp_path):
    pc = _load()
    findings, overall = pc.check_parity(str(ROOT), str(tmp_path / "nope"))
    assert overall == "repo_missing"
    assert findings and findings[0].status == "missing"


def test_main_repo_missing_exits_2(tmp_path):
    pc = _load()
    rc = pc.main(["--meshforge", str(ROOT), "--meshanchor", str(tmp_path / "nope")])
    assert rc == 2


@pytest.mark.skipif(not _HAS_MESHANCHOR, reason="/opt/meshanchor not present")
def test_in_sync_against_real_repos():
    pc = _load()
    # ROOT, not /opt/meshforge: run from a worktree or branch, the literal
    # compared MAIN and read in_sync over the change under test (2026-10-20).
    findings, overall = pc.check_parity(str(ROOT), "/opt/meshanchor")
    assert overall == "in_sync", [f.label for f in findings if f.status != "ok"]
    assert findings and all(f.status == "ok" for f in findings)


@pytest.mark.skipif(not _HAS_MESHANCHOR, reason="/opt/meshanchor not present")
def test_main_in_sync_exits_0(capsys):
    pc = _load()
    rc = pc.main(["--meshforge", str(ROOT), "--meshanchor", "/opt/meshanchor"])
    assert rc == 0
    assert "RESULT: in sync." in capsys.readouterr().out


def test_fleet_truth_module_level_imports_are_twinned_too():
    """2026-10-20 review round 4: with the twin-import tier CUT, a module-level
    first-party import added to the byte-identical fleet_truth.py would port
    byte-for-byte and crash the twin on import with every parity tier green.
    Narrow on purpose: other twinned files import per-app seams by design
    (box_truth_app, paths), so the rule is per-file, not a tier. Lazy and
    try-guarded imports degrade and are not pinned."""
    import ast
    pc = _load()
    rel = "src/utils/fleet_truth.py"
    tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
    deps = set()
    for node in tree.body:                      # module level only
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
        elif isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        else:
            continue
        for name in names:
            if name.split(".")[0] not in ("utils", "gateway", "mini_dudeai"):
                continue
            for cand in ("src/" + name.replace(".", "/") + ".py",
                         "src/" + name.replace(".", "/") + "/__init__.py"):
                if (ROOT / cand).is_file():
                    deps.add(cand)
    deps.discard("src/utils/__init__.py")       # the package itself, in both repos
    assert deps, "pin went vacuous — fleet_truth imports its registry"
    assert deps <= set(pc.BYTE_IDENTICAL), sorted(deps - set(pc.BYTE_IDENTICAL))


# ── Calibration claim-gate shared-core guard (self-audit-qa-arc §1) ──

def test_extract_literal_constant_tuple():
    pc = _load()
    assert pc._extract_literal_constant('X = ("a", "b", "c")\nY = 5\n', "X") == \
        frozenset({"a", "b", "c"})


def test_extract_literal_constant_absent_or_nonliteral():
    pc = _load()
    assert pc._extract_literal_constant("X = 1", "MISSING") is None   # absent
    assert pc._extract_literal_constant("X = foo()", "X") is None      # non-literal
    assert pc._extract_literal_constant("X = 5", "X") is None          # not a collection
    assert pc._extract_literal_constant("def (", "X") is None          # unparseable
    assert pc._extract_literal_constant(None, "X") is None             # no text


def test_extract_detects_vocab_difference():
    """The set-difference the drift finding reports (mf-only / ma-only)."""
    pc = _load()
    a = pc._extract_literal_constant('S = ("x", "y")', "S")
    b = pc._extract_literal_constant('S = ("x", "z")', "S")
    assert a != b
    assert sorted(a - b) == ["y"] and sorted(b - a) == ["z"]


@pytest.mark.skipif(not _HAS_MESHANCHOR, reason="/opt/meshanchor not present")
def test_calibgate_section_wired_and_ok():
    """The claim-gate shared-core check is wired into check_parity and the three
    detection vocabularies agree between the real repos — the guard the operator
    asked for so a future MeshForge claim_gate change can't silently skip MA."""
    pc = _load()
    findings, _ = pc.check_parity("/opt/meshforge", "/opt/meshanchor")
    cg = [f for f in findings if f.section == "calibgate"]
    assert cg, "calibgate section missing — check not wired"
    assert all(f.status == "ok" for f in cg), \
        [f.label for f in cg if f.status != "ok"]
    names = {f.label.split("::")[-1].strip() for f in cg if "::" in f.label}
    assert {"STRONG_CLAIMS", "CALIBRATION_MARKERS", "EVIDENCE_PATTERNS"} <= names


# ── Delivery-failure reason vocabulary (2026-10-24) ─────────────────────
# Both twins define DELIVERY_FAILURE_REASONS as ``DropReason.X.value``
# members, not string literals, so _extract_literal_constant reads None on
# both sides. The extractor resolves the members against the enum class in
# the same file; anything it cannot resolve is None (reported 'missing').

_ENUM_SRC = '''
class DropReason(str, Enum):
    A = "alpha"
    B = "beta"
    C = "gamma"

REASONS = frozenset({
    DropReason.A.value,
    DropReason.B.value,
    "literal",
})
'''


def test_extract_reason_set_resolves_enum_members():
    pc = _load()
    assert pc._extract_reason_set(_ENUM_SRC, "REASONS") == \
        frozenset({"alpha", "beta", "literal"})


def test_extract_reason_set_unresolvable_is_none():
    pc = _load()
    bad_member = _ENUM_SRC.replace("DropReason.B.value", "DropReason.Z.value")
    assert pc._extract_reason_set(bad_member, "REASONS") is None
    assert pc._extract_reason_set(_ENUM_SRC, "MISSING") is None
    assert pc._extract_reason_set("REASONS = frozenset(foo())", "REASONS") is None
    assert pc._extract_reason_set("def (", "REASONS") is None
    assert pc._extract_reason_set(None, "REASONS") is None


def _ma_with(tmp_path, text):
    """A fake MeshAnchor root carrying only delivery_counters.py — every OTHER
    finding reads 'missing', so assert on the reasons finding alone."""
    p = tmp_path / "ma" / "src" / "gateway" / "delivery_counters.py"
    p.parent.mkdir(parents=True)
    if text is not None:
        p.write_text(text)
    return str(tmp_path / "ma")


def _reasons(findings):
    (f,) = [f for f in findings if f.section == "reasons"]
    return f


def test_reasons_planted_drift_fires(tmp_path):
    """A guard that never failed is not evidence: drop one reason from the
    'MeshAnchor' copy and the leg must read drift, naming the reason."""
    pc = _load()
    src = (ROOT / "src" / "gateway" / "delivery_counters.py").read_text()
    planted = src.replace("    DropReason.UNSENDABLE.value,\n", "", 1)
    assert planted != src
    f = _reasons(pc.check_parity(str(ROOT), _ma_with(tmp_path, planted))[0])
    assert f.status == "drift" and "unsendable" in f.detail


def test_reasons_absent_file_is_missing(tmp_path):
    pc = _load()
    f = _reasons(pc.check_parity(str(ROOT), _ma_with(tmp_path, None))[0])
    assert f.status == "missing"


@pytest.mark.skipif(not _HAS_MESHANCHOR, reason="/opt/meshanchor not present")
def test_reasons_section_wired_and_ok():
    pc = _load()
    f = _reasons(pc.check_parity(str(ROOT), "/opt/meshanchor")[0])
    assert f.status == "ok", f.detail
    assert "DELIVERY_FAILURE_REASONS" in f.label


# ── A blind extractor must not mask another leg's drift (review #1, 10-24) ──
# 'missing' out-ranks 'drift' for the whole run, and probe_parity_drift turns
# 'missing' into indeterminate + a streak reset. A reasons leg whose file is
# PRESENT but whose members the AST cannot resolve is a limit of this tool,
# not an absent file, so it reads 'blind' and ranks BELOW drift.

def _f(section, status, label="x"):
    pc = _load()
    return pc.ParityFinding(section, label, status)


def test_reasons_unresolvable_member_is_blind_not_missing(tmp_path):
    pc = _load()
    src = (ROOT / "src" / "gateway" / "delivery_counters.py").read_text()
    planted = src.replace("DropReason.UNSENDABLE.value", "DropReason.NOPE.value", 1)
    assert planted != src
    f = _reasons(pc.check_parity(str(ROOT), _ma_with(tmp_path, planted))[0])
    assert f.status == "blind"
    assert "ma=unresolvable" in f.detail and "mf=ok" in f.detail


def test_overall_drift_outranks_blind():
    pc = _load()
    assert pc._overall([_f("reasons", "blind"), _f("byte", "drift")]) == "drift"


def test_overall_blind_alone_cannot_compare():
    pc = _load()
    assert pc._overall([_f("byte", "ok"), _f("reasons", "blind")]) == "missing"


def test_overall_missing_still_outranks_drift():
    pc = _load()
    assert pc._overall([_f("byte", "missing"), _f("shape", "drift")]) == "missing"
    assert pc._overall([_f("byte", "ok")]) == "in_sync"


def test_cli_names_a_blind_leg(monkeypatch, capsys):
    """The RESULT line must not say 'MISSING files' when nothing is missing."""
    pc = _load()
    fake = [pc.ParityFinding("reasons", "R :: S", "blind", "(mf=ok ma=unresolvable)")]
    monkeypatch.setattr(pc, "check_parity", lambda mf, ma: (fake, "missing"))
    assert pc.main(["--meshforge", "a", "--meshanchor", "b"]) == 2
    out = capsys.readouterr().out
    assert "[BLIND  ] R :: S" in out
    assert "BLIND" in out.split("RESULT:")[1] and "MISSING files" not in out


# ── None is four states, not one (review #2 of 51b02209, 10-24) ──
# 'blind' + "teach it the form" is the cure for an EXTRACTOR limit. A constant
# that is gone from a present file is the repo diverging (the shape tier's
# absent-symbol = drift precedent), and a SyntaxError is the FILE's defect —
# both were mislabelled as parser limits and the first ranked below drift.

def test_read_reason_set_names_each_state():
    pc = _load()
    assert pc._read_reason_set(_ENUM_SRC, "REASONS")[0] == "ok"
    assert pc._read_reason_set(_ENUM_SRC, "MISSING") == ("absent", None)
    assert pc._read_reason_set("def (", "REASONS") == ("unparseable", None)
    assert pc._read_reason_set("REASONS = frozenset(foo())", "REASONS") == ("unresolvable", None)
    assert pc._read_reason_set(None, "REASONS") == ("no_file", None)


def test_reasons_constant_gone_from_present_file_is_drift(tmp_path):
    pc = _load()
    src = (ROOT / "src" / "gateway" / "delivery_counters.py").read_text()
    planted = src.replace("DELIVERY_FAILURE_REASONS", "RENAMED_REASONS")
    assert planted != src
    f = _reasons(pc.check_parity(str(ROOT), _ma_with(tmp_path, planted))[0])
    assert f.status == "drift"
    assert "ma=absent" in f.detail and "teach it the form" not in f.detail


def test_reasons_syntax_error_is_blind_with_file_cure(tmp_path):
    pc = _load()
    src = (ROOT / "src" / "gateway" / "delivery_counters.py").read_text()
    f = _reasons(pc.check_parity(str(ROOT), _ma_with(tmp_path, src + "\ndef (\n"))[0])
    assert f.status == "blind"
    assert "ma=unparseable" in f.detail and "SyntaxError" in f.detail
    assert "teach it the form" not in f.detail


def test_reasons_absent_in_both_is_blind_stale_constant():
    """Neither side has it: nothing diverged, the leg's own name is stale."""
    pc = _load()
    f = pc._reasons_finding("L", ("absent", None), ("absent", None))
    assert f.status == "blind" and "REASONS_CONSTANT" in f.detail


def test_reasons_unresolvable_keeps_extractor_cure():
    pc = _load()
    f = pc._reasons_finding("L", ("ok", frozenset({"a"})), ("unresolvable", None))
    assert f.status == "blind" and "teach it the form" in f.detail


# ── 'absent' must mean NOT ASSIGNED ANYWHERE (non-author review #1 of 31a22563) ──
# The top-level loop reads only a plain module-level Assign. An annotated or
# nested assignment of the SAME constant is present and unread — the tool's
# limit (blind, "teach it the form") — never "gone or renamed; port it".

@pytest.mark.parametrize("form", [
    "if True:\n    R = frozenset({'a'})\n",
    "try:\n    R = frozenset({'a'})\nexcept Exception:\n    pass\n",
    "R, OTHER = frozenset({'a'}), 1\n",
    # bound by import / def / class — present, just not an Assign (review of 528afc79)
    "from other import R\n",
    "from other import X as R\n",
    "import other as R\n",
    "def R():\n    pass\n",
    # a later module-level rebind: reading only the first Assign would compare
    # a set the module never ends up holding — a false 'ok'
    "R = frozenset({'a'})\nR |= {'b'}\n",
    "R = frozenset({'a'})\nR = R | {'b'}\n",
    "R = frozenset({'a'})\nif True:\n    R = frozenset({'b'})\n",
    # third non-author pass (Fable, on 8fd752bc): match bodies and captures,
    # `global` inside a METHOD, and a star import all bind module scope
    "match 1:\n    case 1:\n        R = frozenset({'a'})\n",
    "match 1:\n    case R:\n        pass\n",
    "match [1]:\n    case [*R]:\n        pass\n",
    "match {}:\n    case {**R}:\n        pass\n",
    "class C:\n    def m(self):\n        global R\n        R = frozenset({'a'})\n",
    "R = frozenset({'a'})\nclass C:\n    def m(self):\n        global R\n        R = frozenset()\n",
    "from other import *\n",
])
def test_read_reason_set_present_but_unread_form_is_unresolvable(form):
    if form.startswith("match") and sys.version_info < (3, 10):
        pytest.skip("match statement is 3.10+")
    pc = _load()
    assert pc._read_reason_set(form, "R") == ("unresolvable", None)


def test_read_reason_set_truly_absent_stays_absent():
    pc = _load()
    assert pc._read_reason_set("X = frozenset({'a'})\nprint(R)\n", "R") == ("absent", None)


@pytest.mark.parametrize("form", [
    # a binding in ANOTHER scope is not the module constant: a real rename
    # must still read absent → drift, never be masked to blind
    "def f():\n    R = set()\n    return R\n",
    "class C:\n    R = frozenset({'a'})\n",
    "X = [R for R in ()]\n",
    "f = lambda R: R\n",
    # a bare annotation binds nothing at runtime
    "R: frozenset\n",
    # the discriminating half of the import / match / method-global binds:
    # binding ANOTHER name must not count, or an over-firing binds() reads a
    # real rename as blind
    "from other import X\n",
    "match 1:\n    case X:\n        pass\n",
    "class C:\n    def m(self):\n        global Q\n        Q = 1\n",
])
def test_read_reason_set_other_scope_binding_stays_absent(form):
    if form.startswith("match") and sys.version_info < (3, 10):
        pytest.skip("match statement is 3.10+")
    pc = _load()
    assert pc._read_reason_set(form, "R") == ("absent", None)


def test_read_reason_set_global_declaration_counts_as_bound():
    pc = _load()
    src = "def f():\n    global R\n    R = frozenset({'a'})\n"
    assert pc._read_reason_set(src, "R") == ("unresolvable", None)


def test_read_reason_set_reads_annotated_constant():
    pc = _load()
    assert pc._read_reason_set("R: frozenset = frozenset({'a', 'b'})\n", "R") == (
        "ok", frozenset({"a", "b"}))


def test_reasons_annotated_constant_is_read_not_blind(tmp_path):
    pc = _load()
    src = (ROOT / "src" / "gateway" / "delivery_counters.py").read_text()
    # anchored to the module-level line, so a comment mentioning the name
    # cannot absorb the plant
    planted, n = re.subn(r"^DELIVERY_FAILURE_REASONS = ",
                         "DELIVERY_FAILURE_REASONS: frozenset = ", src, count=1, flags=re.M)
    assert n == 1
    f = _reasons(pc.check_parity(str(ROOT), _ma_with(tmp_path, planted))[0])
    assert f.status == "ok", f.detail


def test_reasons_moved_to_import_is_blind_not_drift(tmp_path):
    pc = _load()
    src = (ROOT / "src" / "gateway" / "delivery_counters.py").read_text()
    planted, n = re.subn(r"^DELIVERY_FAILURE_REASONS = ",
                         "from gateway.reasons import DELIVERY_FAILURE_REASONS\n_MOVED = ",
                         src, count=1, flags=re.M)
    assert n == 1
    f = _reasons(pc.check_parity(str(ROOT), _ma_with(tmp_path, planted))[0])
    assert f.status == "blind" and "teach it the form" in f.detail


def test_reasons_rename_beside_a_local_of_the_old_name_is_drift(tmp_path):
    pc = _load()
    src = (ROOT / "src" / "gateway" / "delivery_counters.py").read_text()
    planted, n = re.subn(r"^DELIVERY_FAILURE_REASONS = ", "RENAMED_REASONS = ",
                         src, count=1, flags=re.M)
    assert n == 1
    planted += "\n\ndef _legacy():\n    DELIVERY_FAILURE_REASONS = set()\n    return DELIVERY_FAILURE_REASONS\n"
    f = _reasons(pc.check_parity(str(ROOT), _ma_with(tmp_path, planted))[0])
    assert f.status == "drift" and "ma=absent" in f.detail


def test_mesh_bridge_drain_is_byte_locked():
    """R4-F2 (Fable r4, 11-11): the drain policy file was created byte-identical
    in both twins but sat outside this tier, so a drift — a leg gate added to
    one twin's drain — would pass parity silently."""
    assert "src/gateway/_mesh_bridge_drain.py" in _load().BYTE_IDENTICAL


def test_review_provenance_check_is_byte_locked():
    """2026-11-19: MeshForge's 11-18 `_non_attached` fix ("non-author" is a
    modifier, not a denial) never reached MeshAnchor's copy, and MA's pre-push
    leg 2 refused a true "non-author Fable subagent" row. Nothing saw the
    drift because this file sat outside every tier; the twins' copies were
    byte-identical before the fix, so the gate is byte-locked (the TEST files
    stay per-repo: MF pins a ledger row only MF's ledger carries)."""
    assert "scripts/review_provenance_check.py" in _load().BYTE_IDENTICAL


def test_startup_hold_policy_is_byte_locked():
    """2026-11-19: both twins' launchers re-started a hand-stopped service on
    every TUI launch. The fix's policy lives in one module; a twin that grows
    its own hold rule would split what 'operator stop honoured' means."""
    assert "src/core/startup_hold.py" in _load().BYTE_IDENTICAL


def test_live_store_guard_is_byte_locked():
    """2026-11-19: one rule for when a session driver may write a live
    delivery/queue store, in both twins — a twin that loosens it alone lets
    fabricated rows back into that twin's truth source."""
    assert "src/utils/live_store_guard.py" in _load().BYTE_IDENTICAL


def test_wire_ids_is_byte_locked():
    """2026-11-26: the sender/destination wire rule (bbae6ee8) took 11-17 ->
    11-26 to reach MeshAnchor, and MA's port arrived as a byte copy with no
    tier holding it (review nit: MA's test said "parity_check is the gate"
    while nothing gated it). Both bridges must name a sender identically."""
    assert "src/gateway/wire_ids.py" in _load().BYTE_IDENTICAL


def test_meshcore_contact_resolver_is_byte_locked():
    """2026-12-12 (MF port of MA 1c, Fable r2 nit): the contact resolver and
    its rule tests are one twin — a drift would let the two bridges address
    one contact two ways. Deleting the entries passed every other test."""
    tier = _load().BYTE_IDENTICAL
    assert "src/gateway/meshcore_contact_match.py" in tier
    assert "tests/test_meshcore_contact_match.py" in tier


# --- renamed-twin tier (2026-12-25) ------------------------------------------

pc = _load()
_SCAN = "src/utils/mosquitto_conf_scan.py"


def _renamed(tmp_path, ma_edit):
    """The renamed finding for MeshForge's real scan vs a derived twin."""
    src = (ROOT / _SCAN).read_text(encoding="utf-8")
    twin = src
    for old, new in pc._APP_RENAMES:
        twin = twin.replace(old, new)
    for root, text in (("mf", src), ("ma", ma_edit(twin))):
        f = tmp_path / root / _SCAN
        f.parent.mkdir(parents=True)
        f.write_text(text, encoding="utf-8")
    findings, _ = pc.check_parity(str(tmp_path / "mf"), str(tmp_path / "ma"))
    return next(f for f in findings if f.section == "renamed")


def test_renamed_twin_is_ok_when_only_the_app_name_differs(tmp_path):
    assert _renamed(tmp_path, lambda s: "# a comment is free\n" + s).status == "ok"


@pytest.mark.parametrize("old,new,named", [
    ("_SCAN_DEADLINE_S = 1.0", "_SCAN_DEADLINE_S = 9.0", "_SCAN_DEADLINE_S"),
    ('return "clear", []', 'return "clear", [()]', "port_claim"),
    ("def _clip(", "def _clip2(", "_clip"),
])
def test_renamed_twin_planted_drift_names_the_definition(tmp_path, old, new, named):
    def edit(s):
        assert old in s
        return s.replace(old, new, 1)
    f = _renamed(tmp_path, edit)
    assert f.status == "drift" and named in f.detail


_ADVICE = "MESHANCHOR_CONF_ADVICE"


def test_renamed_twin_exempt_text_may_differ(tmp_path):
    def edit(s):
        assert "may be in use: " in s
        return s.replace("may be in use: ", "is yours: ")
    assert _renamed(tmp_path, edit).status == "ok"


@pytest.mark.parametrize("tail", [
    f"del {_ADVICE}", f"{_ADVICE} = ''", f"{_ADVICE} = None", f"def {_ADVICE}(): pass"])
def test_renamed_twin_exempt_text_may_not_vanish_or_be_code(tmp_path, tail):
    def edit(s):
        assert f"\n{_ADVICE} = (" in s
        return s.replace(f"\n{_ADVICE} = (", "\n_gone = (") + f"\n{tail}\n"
    f = _renamed(tmp_path, edit)
    assert f.status == "drift" and _ADVICE in f.detail


def test_renamed_twin_exempt_text_gone_from_both_is_drift(tmp_path, monkeypatch):
    monkeypatch.setattr(pc, "RENAMED_TWINS", {_SCAN: ("NO_SUCH_TEXT",)})
    f = _renamed(tmp_path, lambda s: s)
    assert f.status == "drift" and "NO_SUCH_TEXT" in f.detail


def test_renamed_twin_gutted_refusal_is_drift(tmp_path):
    f = _renamed(tmp_path, lambda s: s.replace(
        '    state, hits = claim\n    if state == "clear":\n        return None\n',
        "    return None\n"))
    assert f.status == "drift" and "port_claim_refusal" in f.detail


def test_renamed_twin_still_naming_meshforge_is_drift(tmp_path):
    """Fable r1 #1: both sides were renamed, so MeshAnchor writing MeshForge's
    own conf file read OK."""
    raw = (ROOT / _SCAN).read_text(encoding="utf-8")
    assert _renamed(tmp_path / "copy", lambda s: raw).status == "drift"
    f = _renamed(tmp_path / "path", lambda s: s.replace(
        'conf.d/meshanchor.conf")', 'conf.d/meshforge.conf")'))
    assert f.status == "drift" and "MESHANCHOR_CONF_PATH" in f.detail


def test_renamed_twin_unparseable_is_blind(tmp_path):
    assert _renamed(tmp_path, lambda s: s + "\ndef (").status == "blind"
