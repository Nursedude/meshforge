"""THE one guard: nothing an operator, a session or the code acts on reads a
USER unit's log through journalctl's per-user mode (`--user`) — only through
`--user-unit=<unit>`, and never as an argv element run under sudo.

Measured 2026-12-18 on kiai (a `96-meshforge-journal-volatile.conf` box): the
per-user form's newest mini line was 12-09 08:01 — frozen at the RAM-journal
roll, nine days stale — while `--user-unit=` returned today's. On a persistent
box (moc3) both forms agree, which is why a stale hint survives casual checks.
First measured on the lab Pi 2026-12-08 (a fresh line from a transient user
unit read [] the per-user way).

One guard, not two (Fable r1 12-18 IMP-1): `test_log_volume_dropins.py` held a
second copy with a different regex and scope (code files only, `#` lines
skipped) — the two contradicted each other on one docstring, and its skipped
`#` lines are exactly where the stale template hints lived. Its forms live
here now. MeshAnchor's twin is `test_user_unit_journal_viewers.py`.
"""
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

#: Every tree whose text an operator or a session ACTS on. History
#: (.claude/audits, foundations archives, research) records what was, and is
#: deliberately not scanned.
SCANNED = ("src", "scripts", "templates", "configs",
           ".claude/prompts", ".claude/skills")

#: An argv ALLOWLIST (what an eval key may run), not a reader — its own
#: review owns it (PRE-EXISTING 12-18: it refuses `--user-unit=X` and allows
#: the stale form; a separate slice).
EXEMPT = {"scripts/eval_pf_readonly.sh"}

_STALE_RULES = (
    # `journalctl` then, later in the same command, a bare `--user` (not
    # `--user-unit`) after whitespace or a quote. The command ends where
    # systemctl/loginctl begin: a one-line JSON annotation reads "journalctl
    # --user-unit=x -n 50; systemctl --user status x" (Fable r1 NIT-3 — a
    # separator class `[;|&]` missed `-g 'a|b' --user -u x`).
    re.compile(r"journalctl\b(?:(?!systemctl|loginctl)[^\n])*?[\s\"']--user(?![-\w])"),
    # a "journalctl" literal followed, within the same list, by "--user"
    # (spans newlines — the multi-line argv form)
    re.compile(r"[\"']journalctl[\"']"
               r"(?:\s*,\s*(?:f?[\"'][^\"'\n]*[\"']|[\w.]+))*?"
               r"\s*,\s*[\"']--user[\"']"),
    # an argv pair on its own
    re.compile(r"""(['"])--user\1\s*,\s*(['"])-u\2"""),
    # EXEC-form `--user-unit` (an argv element): under sudo it filters on
    # ROOT's uid (r4 12-08). A printed hint "journalctl --user-unit=X" is legal.
    re.compile(r"""['"]--user-unit"""),
    # the audit's scope-variable form (r5 12-08)
    re.compile(r"""journalctl\s+"?\$\{?\w*scope"""),
)


def _stale_hits(text):
    hits = set()
    for rule in _STALE_RULES:
        for m in rule.finditer(text):
            hits.add(text.count("\n", 0, m.start()) + 1)
    return sorted(hits)


def test_no_stale_user_journal_command_left_in_tree():
    hits = []
    for top in SCANNED:
        root = REPO_ROOT / top
        assert root.is_dir(), f"scanned tree vanished: {top}"
        for path in sorted(root.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel in EXEMPT:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            lines = text.splitlines()
            for n in _stale_hits(text):
                hits.append(f"{rel}:{n}: {lines[n - 1].strip()[:160]}")
    assert not hits, (
        "journalctl's per-user mode reads journal files that a "
        "Storage=volatile box stopped writing — use "
        "`journalctl --user-unit=<unit>` (printed), or the system journal "
        "with the operator's _UID (exec under sudo):\n" + "\n".join(hits)
    )


def test_exemptions_still_exist():
    """An exemption for a file that is gone hides nothing — and invites a
    rename to slip past. Fail so it is removed."""
    for rel in EXEMPT:
        assert (REPO_ROOT / rel).is_file(), rel


@pytest.mark.parametrize("text", [
    'print("  journalctl --user -u nomadnet -n 50")',
    "argv += ['journalctl', '--user', '-u', 'x']",
    'argv += [\n    "journalctl",\n    "--user",\n    "-u",\n    "x",\n]',
    "journalctl -u x --user",
    "journalctl --user --unit=x",
    "journalctl --user -n 50 -u x",
    "journalctl --user -fu x",
    'journalctl "--user" -u x',
    '"annotation": "Check: journalctl --user -u <unit> -n 50; systemctl"',
    "#   journalctl --user -u meshforge-echo --since \"1 min ago\" \\",
    "Check: journalctl --user -u nomadnet -n 50; systemctl --user status x",
    "systemctl --user status x; journalctl --user -u x",
    # NIT-3 plants that slipped a separator-bounded rule
    "journalctl -g 'err|fail' --user -u x",
    'journalctl --since "1 min ago; now" --user -u x',
    "journalctl -t 'a&b' --user -u x",
    "journalctl --output-fields=MESSAGE;PRIORITY --user -u x",
    # the old test_log_volume_dropins guard's forms
    "cmd = ['--user', '-u', unit]",
    '["sudo", "journalctl", "--user-unit", unit]',
    "subprocess.run(['journalctl', '--user-unit=' + u])",
    'journalctl "$scope" -u x',
    "journalctl ${user_scope} -u x",
    "``journalctl --user`` there reports",
])
def test_guard_catches_stale_form(text):
    """The guard above is only evidence if it can fail."""
    assert _stale_hits(text)


@pytest.mark.parametrize("text", [
    "journalctl --user-unit=meshchatx -n 50",
    "journalctl's per-user mode (``--user``) there reports",
    '["systemctl", "--user", "restart", "x"]',
    "journalctl -u rnsd\nsystemctl --user status x",
    "Check: journalctl --user-unit=nomadnet -n 50; systemctl --user status x",
    "journalctl -u rnsd | grep x && systemctl --user restart y",
    "journalctl --user-unit=x -n 50 then systemctl --user status x",
    "run `journalctl --user-unit=x` and `systemctl --user restart x`",
])
def test_guard_passes_sound_form(text):
    assert not _stale_hits(text)
