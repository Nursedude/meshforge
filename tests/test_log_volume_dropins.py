"""update.sh installs the two log-volume drop-ins, so neither lives only as a
hand-placed file on a box.

2026-10-13: every box was found capped at 200M by hand-placed journald files
nobody remembered (2.5-4.7 days of history; a weekly timer could never be
judged). The 1G cap and the meshtasticd noise filter were rolled by hand the
same day; these blocks make a rebuilt or new box get them too.

Both tests run the REAL update.sh block with its paths pointed at a sandbox.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

REPO = Path(__file__).parent.parent
UPDATE = REPO / "scripts" / "update.sh"
FILTER = REPO / "templates" / "systemd" / "meshtasticd.service.d" / "30-log-filter.conf"
CAP = REPO / "templates" / "systemd" / "journald.conf.d" / "95-meshforge-journal-cap.conf"


def _block(start: str) -> str:
    text = UPDATE.read_text()
    i = text.index(start)
    j = text.index("\nfi\n", i) + len("\nfi\n")
    return text[i:j]


def _run(block: str) -> subprocess.CompletedProcess:
    script = (f'GREEN=""; YELLOW=""; NC=""; SVC_UPDATED=false; INSTALL_DIR="{REPO}"\n'
              f'{block}\necho "SVC_UPDATED=$SVC_UPDATED"\n')
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)


class TestMeshtasticdLogFilter:
    START = "# Deploy the meshtasticd log filter drop-in."

    def _run(self, tmp_path: Path, systemd_ver: str = "257", unit: bool = True):
        etc = tmp_path / "etc"
        etc.mkdir(exist_ok=True)
        if unit:
            (etc / "meshtasticd.service").write_text("[Service]\n")
        block = (_block(self.START)
                 .replace("/usr/lib/systemd/system", str(tmp_path / "none1"))
                 .replace("/etc/systemd/system", str(etc))
                 .replace("/lib/systemd/system", str(tmp_path / "none2"))
                 .replace("systemctl --version", f"echo systemd {systemd_ver}"))
        return _run(block), etc / "meshtasticd.service.d" / FILTER.name

    def test_installs_byte_for_byte_then_is_idempotent(self, tmp_path):
        first, dst = self._run(tmp_path)
        assert first.returncode == 0, first.stderr
        assert dst.read_text() == FILTER.read_text()
        assert "SVC_UPDATED=true" in first.stdout
        second, _ = self._run(tmp_path)
        assert "already current" in second.stdout and "SVC_UPDATED=false" in second.stdout

    def test_systemd_without_logfilterpatterns_gets_nothing_and_says_so(self, tmp_path):
        p, dst = self._run(tmp_path, systemd_ver="252")
        assert p.returncode == 0, p.stderr
        assert not dst.exists()
        assert "252" in p.stdout and "SVC_UPDATED=false" in p.stdout

    def test_a_box_without_meshtasticd_gets_nothing(self, tmp_path):
        p, dst = self._run(tmp_path, unit=False)
        assert p.returncode == 0, p.stderr
        assert not dst.exists()

    def test_never_restarts_the_radio(self):
        # The filter applies at meshtasticd's next start; update.sh must not
        # restart a radio to apply a log filter.
        assert "restart meshtasticd" not in _block(self.START)

    def test_filters_only_lines_nothing_reads(self):
        """Every pattern the drop-in drops must be absent from src/ and scripts/."""
        pats = [ln.split("=~", 1)[1].strip() for ln in FILTER.read_text().splitlines()
                if ln.startswith("LogFilterPatterns=~")]
        assert pats, "no deny patterns found"
        for pat in pats:
            for root in ("src", "scripts"):
                for f in (REPO / root).rglob("*"):
                    if f.suffix in (".py", ".sh") and f.is_file() and f != UPDATE:  # the installer, not a reader
                        assert pat not in f.read_text(errors="ignore"), f"{f} reads {pat!r}"


class TestJournalCap:
    START = "# Deploy the journald size cap drop-in."

    def _run(self, tmp_path: Path):
        d = tmp_path / "journald.conf.d"
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d))
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        return _run(block), d

    def test_installs_restarts_journald_once_then_is_idempotent(self, tmp_path):
        first, d = self._run(tmp_path)
        assert first.returncode == 0, first.stderr
        assert (d / CAP.name).read_text() == CAP.read_text()
        assert first.stdout.count("RESTARTED_JOURNALD") == 1
        second, _ = self._run(tmp_path)
        assert "RESTARTED_JOURNALD" not in second.stdout and "already current" in second.stdout

    def test_leaves_hand_placed_files_alone(self, tmp_path):
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        old = d / "90-meshforge-persistent.conf"
        old.write_text("[Journal]\nSystemMaxUse=200M\n")
        p, _ = self._run(tmp_path)
        assert p.returncode == 0, p.stderr
        assert old.read_text() == "[Journal]\nSystemMaxUse=200M\n"

    def test_sorts_after_every_200M_file_found_on_the_fleet(self):
        # journald applies drop-ins in filename order; the last one wins.
        for found in ("40-rpi-volatile-storage.conf", "90-meshforge-persistent.conf"):
            assert CAP.name > found, found


VOLATILE = REPO / "templates" / "systemd" / "journald.conf.d" / "96-meshforge-journal-volatile.conf"


class TestJournalInRam:
    """2026-12-08: a persistent journal cost ~95 KB of SD writes per entry
    (4.3 GB/day on a Pi 5) against a 1-2 GB/day per-box budget. The product
    default is the journal in RAM; a box must get it from update.sh, not by hand."""
    START = "# Deploy the journald in-RAM drop-in."

    def _run(self, tmp_path: Path):
        d = tmp_path / "journald.conf.d"
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d))
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        return _run(block), d

    def test_installs_restarts_journald_once_then_is_idempotent(self, tmp_path):
        first, d = self._run(tmp_path)
        assert first.returncode == 0, first.stderr
        assert (d / VOLATILE.name).read_text() == VOLATILE.read_text()
        assert first.stdout.count("RESTARTED_JOURNALD") == 1
        second, _ = self._run(tmp_path)
        assert "RESTARTED_JOURNALD" not in second.stdout and "already current" in second.stdout

    def test_withdrawn_template_removes_the_installed_file(self, tmp_path):
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text("[Journal]\nStorage=volatile\n")
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d))
                 .replace(str(VOLATILE.relative_to(REPO)), "templates/none.conf")
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        p = _run(block)
        assert p.returncode == 0, p.stderr
        assert not (d / VOLATILE.name).exists()
        assert p.stdout.count("RESTARTED_JOURNALD") == 1

    def test_effective_storage_is_volatile(self):
        """The LAST Storage= across every drop-in we ship (filename order) is volatile."""
        shipped = sorted(VOLATILE.parent.glob("*.conf"))
        storage = [ln.split("=", 1)[1].strip() for f in shipped
                   for ln in f.read_text().splitlines() if ln.startswith("Storage=")]
        assert storage and storage[-1] == "volatile", storage

    def test_sorts_after_the_cap_and_every_file_found_on_the_fleet(self):
        for found in (CAP.name, "40-rpi-volatile-storage.conf", "90-meshforge-persistent.conf"):
            assert VOLATILE.name > found, found

    def test_runtime_size_scales_with_ram(self):
        # A fixed RuntimeMaxUse sized for a 4 GB Pi takes most of /run on a
        # 415 MB Zero; journald's default (10% of /run) scales per box.
        assert "RuntimeMaxUse" not in "".join(
            ln for ln in VOLATILE.read_text().splitlines() if not ln.startswith("#"))

    def test_no_code_reads_a_user_unit_with_dash_dash_user(self):
        """`journalctl --user -u X` opens only user-<uid> files, which a
        journal in RAM never writes: measured on the lab Pi 2026-12-08, a
        fresh line from a transient user unit read [] that way and was found
        by `--user-unit=X`. Every reader and every printed hint uses the latter."""
        import re
        # r4 widened it: any `journalctl ... --user` (not --user-unit), and an
        # EXEC-form `--user-unit` (an argv element: under sudo it filters on
        # root's uid). A printed hint "journalctl --user-unit=X" stays legal.
        bad = re.compile(r"journalctl\b[^#\n]*--user(?![-\w])|'--user',\s*'-u'"
                         r"|\"--user\",\s*\"-u\"|['\"]--user-unit"
                         r"|journalctl\s+\"?\$\{?\w*scope")   # r5: the audit's form
        # Known blind spots (r5, recorded): an argv built by append
        # (`cmd.append('--user')`) or split across lines — those readers are
        # pinned by behaviour tests, not by this text guard.
        hits = []
        for root in ("src", "scripts", "templates"):
            for f in (REPO / root).rglob("*"):
                if f.suffix in (".py", ".sh", ".service") and f.is_file() \
                        and f.name != "eval_pf_readonly.sh":   # an argv allowlist, not a reader
                    for n, ln in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                        if bad.search(ln) and not ln.lstrip().startswith("#") \
                                and "``journalctl" not in ln:   # docstring prose
                            hits.append(f"{f.relative_to(REPO)}:{n}")
        assert not hits, hits

    def test_tui_journal_helper_reads_a_user_unit_without_dash_dash_user(self):
        import sys
        from unittest.mock import patch
        sys.path.insert(0, str(REPO / "src" / "launcher_tui"))
        from handlers import _service_ops_common as soc
        seen = []

        def fake(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "x\n", "")
        # Under sudo (the normal TUI launch) the match must carry the
        # OPERATOR's uid, never root's (r4: --user-unit= filtered on _UID=0).
        with patch.object(soc.os, "geteuid", lambda: 0), \
                patch.dict(soc.os.environ, {"SUDO_USER": "op"}), \
                patch("pwd.getpwnam", lambda n: type("P", (), {"pw_uid": 4321})()), \
                patch.object(soc.subprocess, "run", fake):
            soc.journal_tail_text("nomadnet", user=True)
            soc.journal_tail_text(user=True)
        assert not any(a.startswith("--user") for a in seen[0]), seen[0]
        assert "_SYSTEMD_USER_UNIT=nomadnet.service" in seen[0]
        assert "_UID=4321" in seen[0] and "_UID=0" not in seen[0][:5], seen[0]
        assert "_UID=4321" in seen[1] and not any(a.startswith("--user") for a in seen[1])

    def test_nomadnet_pane_reads_the_operators_unit_under_sudo(self):
        import sys
        from unittest.mock import patch
        sys.path.insert(0, str(REPO / "src" / "launcher_tui"))
        sys.path.insert(0, str(REPO / "src"))
        from handlers import _nomadnet_io_ops as nio
        from handlers import _service_ops_common as soc
        cls = next(c for c in vars(nio).values()
                   if isinstance(c, type) and hasattr(c, "_capture_user_journal"))
        seen = []

        def fake(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "line\n", "")
        with patch.object(soc.os, "geteuid", lambda: 0), \
                patch.dict(soc.os.environ, {"SUDO_USER": "op"}), \
                patch("pwd.getpwnam", lambda n: type("P", (), {"pw_uid": 4321})()), \
                patch.object(nio.subprocess, "run", fake):
            assert cls._capture_user_journal(object.__new__(cls)) == "line"
        assert "_SYSTEMD_USER_UNIT=nomadnet.service" in seen[0] and "_UID=4321" in seen[0]
        assert not any(a.startswith("--user") for a in seen[0]), seen[0]

    def test_runs_after_the_cap_block(self):
        # Both blocks restart journald; the in-RAM one must be installed last
        # so a fresh box never ends a run on the persistent setting.
        text = UPDATE.read_text()
        assert text.index(TestJournalCap.START) < text.index(self.START)
