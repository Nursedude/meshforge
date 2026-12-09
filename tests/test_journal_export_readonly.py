"""scripts/journal_export_readonly.sh — the JOURNAL pull key's forced command.

SSH-pull slice (operator 12-08: journal history sink = pro, transport = SSH
PULL from pro, no new listener). The wrapper is what keeps a pull key a pull
key: exactly two requests reach journalctl, with ONE fixed argv; everything
else exits 126 and never reaches a program; every request is audited before
the exec, and an unwritable audit refuses.

The wrapper's journalctl path is FIXED (never from the environment), so each
test runs a COPY of it with that one line pointed at a recorder. HOME is a
tmp dir; nothing here touches the real box's journal.
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "journal_export_readonly.sh"
FIXED = "JOURNALCTL=/usr/bin/journalctl\n"
FP = "SHA256:" + "A" * 43
BASE = ["-o", "export", "--follow", "--no-tail", "--no-pager", "--boot=0"]


@pytest.fixture
def box(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    calls = tmp_path / "calls"
    rec = tmp_path / "journalctl"
    rec.write_text('#!/bin/bash\nfor a in "$@"; do printf "%s\\n" "$a"; done > '
                   f'"{calls}"\necho EXPORTED\n')
    rec.chmod(rec.stat().st_mode | stat.S_IXUSR)
    src = SCRIPT.read_text()
    assert src.count(FIXED) == 1, "the fixed journalctl line moved — update the test"
    copy = tmp_path / "wrapper.sh"
    copy.write_text(src.replace(FIXED, f"JOURNALCTL={rec}\n"))
    log = home / ".local/state/meshforge/journal_export_readonly.log"

    def run(request, args=("--grant", FP), env_extra=None, home_=None):
        env = {"HOME": str(home if home_ is None else home_), "PATH": "/usr/bin:/bin"}
        if request is not None:
            env["SSH_ORIGINAL_COMMAND"] = request
        env.update(env_extra or {})
        if calls.exists():
            calls.unlink()
        proc = subprocess.run(["/bin/bash", str(copy), *args], env=env,
                              capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL)
        called = calls.read_text().splitlines() if calls.exists() else None
        logged = log.read_text().splitlines() if log.exists() else []
        return proc, called, logged

    run.log = log
    run.rec = rec
    return run


def test_shipped_wrapper_execs_the_absolute_journalctl():
    assert FIXED in SCRIPT.read_text()
    assert "JOURNAL_EXPORT" not in SCRIPT.read_text(), "no env override of any path"


@pytest.mark.parametrize("request_", [None, ""])
def test_empty_request_exports_everything_then_follows(box, request_):
    proc, called, logged = box(request_)
    assert proc.returncode == 0, proc.stderr
    assert called == BASE
    assert proc.stdout == "EXPORTED\n"
    assert len(logged) == 1
    ts, verdict, req, grant, argv = logged[0].split("\t")
    assert (verdict, req, grant) == ("ALLOWED", "", FP)
    assert argv == " ".join([str(box.rec), *BASE])


CUR = ("s=4da582e163274c8188d20e8cd6cbd450;i=1396ecb;b=6dfbadfa6b5a404687e767b032c354bb;"
       "m=6a9131d18d;t=662354f2b171c;x=fea966dfa426c539")


def test_after_cursor_request_is_passed_as_one_word(box):
    """The resume request (operator 12-09): exact box cursor, one argv word —
    its `;` never reaches a shell."""
    proc, called, logged = box("--after-cursor=" + CUR)
    assert proc.returncode == 0, proc.stderr
    assert called == BASE + ["--after-cursor=" + CUR]
    assert logged[0].split("\t")[1:3] == ["ALLOWED", "--after-cursor=" + CUR]


def _cur(**over):
    parts = dict(p.split("=", 1) for p in CUR.split(";"))
    parts.update(over)
    return ";".join(f"{k}={v}" for k, v in parts.items())


REFUSED = [
    "id",
    "bash",
    "journalctl -o export",
    # the realtime form is GONE (Fable r5: --since seeks, it does not filter)
    "--since=@1796814346.902586",
    "--after-cursor=s=1",
    "--after-cursor=" + CUR + " ",              # trailing space
    " --after-cursor=" + CUR,                   # leading space
    "--after-cursor=" + CUR + ";id",
    "--after-cursor=" + CUR + "\nid",
    "--after-cursor=" + CUR + " -u rnsd",       # a filter rides along
    "--after-cursor=" + CUR + " --output=json",
    "--after-cursor='" + CUR + "'",
    "--after-cursor " + CUR,
    "--cursor=" + CUR,                          # inclusive form: not ours
    "--after-cursor=" + CUR.upper(),
    "--after-cursor=" + _cur(s="4da582e1"),     # short journal id
    "--after-cursor=" + _cur(i="1" * 17),       # 17-hex seqnum
    "--after-cursor=" + _cur(x=""),
    "--after-cursor=" + _cur(t="662354f2b171c$(id)"),
    "--after-cursor=" + CUR.replace(";", "&"),
    "--after-cursor=" + CUR.replace("i=1396ecb", "i=１３９"),   # fullwidth
    "--after-cursor=" + ";".join(CUR.split(";")[:5]),          # x= missing
    "--after-cursor=" + CUR + ";x=1",                          # extra part
    "--until=@1796814346.902586",
    "-n 10",
    "--file=/etc/shadow",
    "--directory=/root",
    "--vacuum-size=1M",
    "-D /var/log/journal",
    "--merge",
    " ",
]


@pytest.mark.parametrize("request_", REFUSED)
def test_everything_else_is_refused_and_never_execs(box, request_):
    proc, called, logged = box(request_)
    assert proc.returncode == 126
    assert called is None, "journalctl must never run for a refused request"
    assert proc.stdout == ""
    assert len(logged) == 1 and logged[0].split("\t")[1].startswith("REFUSED:")
    assert all(0x20 <= ord(c) <= 0x7E or c == "\t" for c in logged[0])


@pytest.mark.parametrize("args", [
    (),                                         # no --grant (a typed command line)
    ("--grant",),
    ("--grant", "SHA256:short"),
    ("--grant", FP, "extra"),
    ("--after-cursor=" + CUR,),                 # argv is not the request channel
])
def test_unexpected_wrapper_args_refuse(box, args):
    proc, called, _ = box("", args=args)
    if args == ():
        # invoked with no argv at all is how a local operator test would run
        # it — allowed, but audited with grant '-'
        assert proc.returncode == 0 and called == BASE
        return
    assert proc.returncode == 126 and called is None


def test_unwritable_audit_log_refuses(box, tmp_path):
    box.log.parent.mkdir(parents=True)
    box.log.parent.chmod(0o500)
    try:
        if os.access(box.log.parent, os.W_OK):
            pytest.skip("running as root: directory modes do not bind")
        proc, called, _ = box("")
    finally:
        box.log.parent.chmod(0o700)
    assert proc.returncode == 126 and called is None
    assert "audit log" in proc.stderr


@pytest.mark.parametrize("home_", ["", "relative", "/"])
def test_bad_home_refuses(box, home_):
    proc, called, _ = box("", home_=home_)
    assert proc.returncode == 126 and called is None


def test_client_env_cannot_move_the_program_or_the_log(box, tmp_path):
    evil = tmp_path / "evil"
    proc, called, logged = box("", env_extra={
        "JOURNALCTL": str(evil), "LOG": str(tmp_path / "x.log"),
        "JOURNAL_EXPORT_LOG": "/dev/null", "LC_ALL": "en_US.UTF-8"})
    assert proc.returncode == 0 and called == BASE
    assert len(logged) == 1
    assert not (tmp_path / "x.log").exists()


def test_wrapper_cursor_pattern_is_the_relay_pattern():
    """hfm #5: the relay builds the request, the wrapper admits it — ONE
    pattern, pinned equal (both say so in a comment)."""
    import importlib.util
    import re
    import sys
    spec = importlib.util.spec_from_file_location("journal_pull", REPO / "scripts" / "journal_pull.py")
    jp = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("journal_pull", jp)
    spec.loader.exec_module(jp)
    m = re.search(r"^CURSOR_RE='([^']*)'$", SCRIPT.read_text(), re.M)
    assert m and m.group(1) == jp.CURSOR_PATTERN
    assert jp.request_for_cursor(CUR.encode()) == "--after-cursor=" + CUR


def test_the_current_boot_is_explicit_on_every_systemd():
    """Fable r9 #2: --follow implies --boot=0 only on journalctl >= 254; on
    252 the empty request replayed a converted box's disk-era journal."""
    assert '--no-pager --boot=0)' in SCRIPT.read_text()
