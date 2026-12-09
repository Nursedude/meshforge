"""box_truth grant kinds — the JOURNAL pull key rides the ONE grant writer.

SSH-pull slice (operator 12-08: journal sink = pro, SSH PULL, no new
listener). The journal key is a third CLOSED grant kind: its forced command
is scripts/journal_export_readonly.sh with the fingerprint bound in. Pins:
what it writes reads back as kind journal; a near-miss reads FOREIGN; a key
can never be read back as another kind; and every consumer that switches on
kind handles all of GRANT_KINDS (hfm #7 — closed enum, closed consumers).
"""

import base64
import os
import stat
from pathlib import Path

import pytest

from utils import box_truth as bt
from utils import box_truth_grants as bg

REPO = Path(__file__).resolve().parent.parent
WRAP = "/opt/meshforge/scripts/journal_export_readonly.sh"
EVAL = "/opt/meshforge/scripts/eval_pf_readonly.sh"
EXPORT = "/opt/meshforge/scripts/box_truth_export.py"
PATH_OF = {bt.KIND_NOC: EXPORT, bt.KIND_EVAL: EVAL, bt.KIND_JOURNAL: WRAP}


def _pub(comment, seed=1):
    blob = (len(b"ssh-ed25519").to_bytes(4, "big") + b"ssh-ed25519"
            + (32).to_bytes(4, "big") + bytes([seed]) * 32)
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} {comment}"


def _line(kind=bt.KIND_JOURNAL, seed=1, center="pro"):
    key = bt.parse_noc_pubkey(_pub(f"{kind}:{center}", seed), kind=kind)
    return key, bt.build_grant_line(key, PATH_OF[kind], kind=kind)


def test_kinds_are_closed_and_journal_is_one():
    assert bt.GRANT_KINDS == (bt.KIND_NOC, bt.KIND_EVAL, bt.KIND_JOURNAL)
    assert bt.KIND_JOURNAL == "journal"
    assert set(bt.GRANT_SPECS) == set(bt.GRANT_KINDS)
    assert bt.JOURNAL_BASENAME == "journal_export_readonly.sh"
    assert (REPO / "scripts" / bt.JOURNAL_BASENAME).is_file(), \
        "the forced command a journal grant names must ship"


def test_journal_line_shape_and_readback():
    key, line = _line()
    assert line == (f'restrict,command="/bin/bash {WRAP} --grant {key.fingerprint} '
                    f'</dev/null" {key.line()}')
    e = bt.parse_authorized_keys_line(line)
    assert e.is_grant and e.kind == bt.KIND_JOURNAL and not e.foreign
    assert e.grant_fp == key.fingerprint


@pytest.mark.parametrize("kind", [bt.KIND_NOC, bt.KIND_EVAL])
def test_existing_kinds_byte_identical(kind):
    """Adding a kind must not change a line any box already carries."""
    key, line = _line(kind)
    want = {bt.KIND_NOC: f"/usr/bin/python3 -I {EXPORT}",
            bt.KIND_EVAL: f"/bin/bash {EVAL}"}[kind]
    assert line == (f'restrict,command="{want} --grant {key.fingerprint} '
                    f'</dev/null" {key.line()}')
    assert bt.parse_authorized_keys_line(line).kind == kind


@pytest.mark.parametrize("comment,kind", [
    ("journal:pro", bt.KIND_NOC),
    ("journal:pro", bt.KIND_EVAL),
    ("noc:pro", bt.KIND_JOURNAL),
    ("eval-pf:pro", bt.KIND_JOURNAL),
    ("journal@pro", bt.KIND_JOURNAL),
    ("journal:", bt.KIND_JOURNAL),
    ("journal:pro box", bt.KIND_JOURNAL),
])
def test_comment_bound_to_kind(comment, kind):
    with pytest.raises(bt.KeyRejected):
        bt.parse_noc_pubkey(_pub(comment), kind=kind)


@pytest.mark.parametrize("path,kind", [
    (EVAL, bt.KIND_JOURNAL),
    (EXPORT, bt.KIND_JOURNAL),
    (WRAP, bt.KIND_EVAL),
    (WRAP, bt.KIND_NOC),
    ("relative/journal_export_readonly.sh", bt.KIND_JOURNAL),
    ("/opt/meshforge/scripts/journal_export_readonly.sh.bak", bt.KIND_JOURNAL),
    ("/opt/x y/journal_export_readonly.sh", bt.KIND_JOURNAL),
])
def test_command_path_bound_to_kind(path, kind):
    with pytest.raises(bt.KeyRejected):
        bt.export_command(path, "SHA256:" + "A" * 43, kind=kind)


@pytest.mark.parametrize("mutate", [
    lambda l: l.replace("restrict,", "restrict,pty,", 1),
    lambda l: l.replace("restrict,", "", 1),
    lambda l: l.replace("/bin/bash ", "/bin/sh ", 1),
    lambda l: l.replace(" </dev/null", "", 1),
    lambda l: l.replace("journal:pro", "eval-pf:pro"),     # comment swapped
    lambda l: l.replace("journal:pro", "noc:pro"),
    lambda l: l.replace("journal_export_readonly.sh", "journal_export_readonly.sh "),
])
def test_near_miss_journal_lines_read_as_foreign(mutate):
    _, line = _line()
    e = bt.parse_authorized_keys_line(mutate(line))
    assert e is not None and not e.is_grant and e.foreign and e.kind is None


def test_swapped_key_under_journal_command_is_not_a_grant():
    k1, line = _line(seed=1)
    k2, _ = _line(seed=2)
    e = bt.parse_authorized_keys_line(line.replace(k1.blob_b64, k2.blob_b64))
    assert not e.is_grant and e.foreign


@pytest.mark.parametrize("a,b", [(bt.KIND_JOURNAL, bt.KIND_EVAL),
                                 (bt.KIND_EVAL, bt.KIND_JOURNAL)])
def test_a_key_granted_as_one_kind_never_reads_back_as_another(a, b):
    """Same interpreter (bash) for eval and journal: only the path and the
    comment tell them apart, and BOTH must agree."""
    key, line = _line(a)
    other = line.replace(PATH_OF[a], PATH_OF[b])
    e = bt.parse_authorized_keys_line(other)
    assert not e.is_grant and e.foreign and e.kind is None


# ── consumers: every kind ──────────────────────────────────────────────────

@pytest.fixture
def home(tmp_path):
    h = tmp_path / "home"
    (h / ".ssh").mkdir(parents=True, mode=0o700)
    os.chmod(h / ".ssh", 0o700)
    return h


def _exe(tmp_path, name):
    p = tmp_path / name
    p.write_text("#!/bin/bash\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return str(p)


@pytest.mark.parametrize("kind", bt.GRANT_KINDS)
def test_plan_apply_list_revoke_every_kind(home, tmp_path, kind):
    wrap = _exe(tmp_path, bt.GRANT_SPECS[kind].basename)
    key = bt.parse_noc_pubkey(_pub(f"{kind}:pro"), kind=kind)
    env = {"XDG_STATE_HOME": str(tmp_path / "state")}
    plan = bg.plan_add(home, key.line(), center="pro", export_path=wrap,
                       shell="/bin/bash", sshd={}, kind=kind)
    assert plan.problems == [], plan.problems
    bg.apply_add(home, plan, key.fingerprint[-8:], env=env)
    rows = bg.list_grants(home, env=env)
    assert [(r["kind"], r["foreign"], r["export"]) for r in rows] == [(kind, False, wrap)]
    rp = bg.plan_revoke(home, key.fingerprint)
    assert rp.problems == []
    assert bg.apply_revoke(home, rp, key.fingerprint[-8:], env=env) == 1


@pytest.mark.parametrize("kind", bt.GRANT_KINDS)
def test_plan_add_default_path_is_the_kinds_own(home, kind):
    key = bt.parse_noc_pubkey(_pub(f"{kind}:pro"), kind=kind)
    plan = bg.plan_add(home, key.line(), center="pro", shell="/bin/bash",
                       sshd={}, kind=kind)
    assert plan.line is not None
    assert f"/scripts/{bt.GRANT_SPECS[kind].basename} --grant" in plan.line


@pytest.mark.parametrize("kind", bt.GRANT_KINDS)
def test_preflight_measures_the_kinds_own_interpreter(tmp_path, monkeypatch, kind):
    monkeypatch.setattr(bt, "BASH", str(tmp_path / "no-bash"))
    monkeypatch.setattr(bt, "PYTHON", str(tmp_path / "no-python"))
    w = _exe(tmp_path, "w")
    probs, _ = bg.preflight(tmp_path, w, shell="/bin/bash", kind=kind)
    want = "no-python" if kind == bt.KIND_NOC else "no-bash"
    other = "no-bash" if kind == bt.KIND_NOC else "no-python"
    assert any(f"{want} not executable" in p for p in probs), probs
    assert not any(other in p for p in probs), probs


@pytest.mark.parametrize("kind", bt.GRANT_KINDS)
def test_cli_add_passes_the_kinds_own_path(kind, monkeypatch, tmp_path):
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "box_truth_grant_cli", REPO / "scripts" / "box_truth_grant.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    assert cli.path_for(kind).endswith("/scripts/" + bt.GRANT_SPECS[kind].basename)
    assert os.path.isabs(cli.path_for(kind))


@pytest.mark.parametrize("kind,want", [
    (bt.KIND_JOURNAL, "reads audited in ~/.local/state/meshforge/journal_export_readonly.log"),
    (bt.KIND_EVAL, "reads audited in ~/.local/state/meshforge/eval_pf_readonly.log"),
    (bt.KIND_NOC, "last read never"),
])
def test_cli_list_names_where_each_kind_is_audited(home, tmp_path, kind, want, capsys, monkeypatch):
    """Round 1: a streaming journal grant listed as 'last read never' — the
    box_truth witness is the noc export's, not the wrappers'."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "box_truth_grant_cli2", REPO / "scripts" / "box_truth_grant.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    install = tmp_path / "opt" / "meshforge" / "scripts"      # the real layout
    install.mkdir(parents=True)
    wrap = _exe(install, bt.GRANT_SPECS[kind].basename)
    key = bt.parse_noc_pubkey(_pub(f"{kind}:pro"), kind=kind)
    plan = bg.plan_add(home, key.line(), center="pro", export_path=wrap,
                       shell="/bin/bash", sshd={}, kind=kind)
    bg.apply_add(home, plan, key.fingerprint[-8:], env={"XDG_STATE_HOME": str(tmp_path / "state")})
    assert cli.cmd_list(home, None) == 0
    out = capsys.readouterr().out
    assert out.startswith(key.fingerprint + "  ") and want in out


@pytest.mark.parametrize("kind", bt.GRANT_KINDS)
def test_a_trailing_newline_never_passes_as_a_program_path(kind):
    """Fable r3: `$` matched before a trailing newline."""
    path = "/opt/meshforge/scripts/" + bt.GRANT_SPECS[kind].basename
    bt.export_command(path, "SHA256:" + "A" * 43, kind=kind)          # the real one is fine
    with pytest.raises(bt.KeyRejected):
        bt.export_command(path + "\n", "SHA256:" + "A" * 43, kind=kind)


def test_cli_list_names_the_audit_log_of_the_WRAPPERS_app(home, tmp_path, capsys, monkeypatch):
    """Fable r3: on a dual-app box the OTHER app's list named a file nothing
    writes. The wrapper's own app (its program path) owns the log."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "box_truth_grant_cli3", REPO / "scripts" / "box_truth_grant.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    other = tmp_path / "opt" / "otherapp" / "scripts"
    other.mkdir(parents=True)
    wrap = _exe(other, bt.JOURNAL_BASENAME)
    key = bt.parse_noc_pubkey(_pub("journal:pro"), kind=bt.KIND_JOURNAL)
    env = {"XDG_STATE_HOME": str(tmp_path / "state")}
    plan = bg.plan_add(home, key.line(), center="pro", export_path=wrap,
                       shell="/bin/bash", sshd={}, kind=bt.KIND_JOURNAL)
    bg.apply_add(home, plan, key.fingerprint[-8:], env=env)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    cli.cmd_list(home, None)
    assert "~/.local/state/otherapp/journal_export_readonly.log" in capsys.readouterr().out
