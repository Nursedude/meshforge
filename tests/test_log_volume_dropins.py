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

import pytest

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
    # `set -e`: update.sh's real option set (its line 29) -- a block that only
    # survives without it must fail HERE (Fable r3 #4, slice B)
    script = (f'set -e\nGREEN=""; YELLOW=""; NC=""; SVC_UPDATED=false; INSTALL_DIR="{REPO}"\n'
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
RAMCAP = REPO / "templates" / "systemd" / "journald.conf.d" / "97-meshforge-journal-ram-cap.conf"


class TestJournalInRam:
    """2026-12-08: a persistent journal cost ~95 KB of SD writes per entry
    (4.3 GB/day on a Pi 5) against a 1-2 GB/day per-box budget. The product
    default is the journal in RAM; a box must get it from update.sh, not by hand."""
    START = "# Deploy the journald in-RAM drop-in."
    BIG = 796_012_544        # /run on every 4 GB fleet Pi (MEASURED 12-10)

    def _run(self, tmp_path: Path, run_bytes="796012544", ramcap_tmpl=None, with_95=True,
             flush="echo FLUSHED_JOURNAL"):
        # /run size is INJECTED: the real box's df must never decide a test
        d = tmp_path / "journald.conf.d"
        d.mkdir(parents=True, exist_ok=True)
        if with_95 and not (d / CAP.name).exists():
            (d / CAP.name).write_text(CAP.read_text())
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d))
                 .replace("df -B1 --output=size /run", f"printf '%s\\n' '{run_bytes}'")
                 .replace("journalctl --flush", flush)
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        if ramcap_tmpl is not None:
            block = block.replace(str(RAMCAP.relative_to(REPO)), ramcap_tmpl)
        return _run(block), d

    def test_installs_restarts_journald_once_then_is_idempotent(self, tmp_path):
        first, d = self._run(tmp_path)
        assert first.returncode == 0, first.stderr
        assert (d / VOLATILE.name).read_text() == VOLATILE.read_text()
        assert (d / RAMCAP.name).read_text() == RAMCAP.read_text()
        assert first.stdout.count("RESTARTED_JOURNALD") == 1
        second, _ = self._run(tmp_path)
        assert "RESTARTED_JOURNALD" not in second.stdout and "already current" in second.stdout

    def test_withdrawn_template_removes_the_installed_files(self, tmp_path):
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text("[Journal]\nStorage=volatile\n")
        (d / RAMCAP.name).write_text("[Journal]\nRuntimeMaxUse=160M\n")
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d))
                 .replace(str(VOLATILE.relative_to(REPO)), "templates/none.conf")
                 .replace("df -B1 --output=size /run", f"echo '{self.BIG}'")
                 .replace("journalctl --flush", "echo FLUSHED_JOURNAL")
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        p = _run(block)
        assert p.returncode == 0, p.stderr
        assert not (d / VOLATILE.name).exists() and not (d / RAMCAP.name).exists()
        assert p.stdout.count("RESTARTED_JOURNALD") == 1
        assert "FLUSHED_JOURNAL" in p.stdout        # r1 #1, same assumption

    # --- slice B (12-10): the class rule. Operator 12-09: floor 7 h; raise
    # the RAM cap up to 25 % of /run, else REFUSE and keep the SD journal.

    # --- slice B r2 (Fable by running) ----------------------------------------

    def test_the_df_stub_is_always_hit(self):
        # r2: if the df string drifts, the stub stops matching and the HOST's
        # real df decides the test -- pin that the replace target exists
        assert "df -B1 --output=size /run" in _block(self.START)
        assert "journalctl --flush" in _block(self.START)

    def test_the_class_line_is_one_number_in_both_tools(self):
        # r2 m03 (hfm #5): journal pull names the SAME line update.sh uses
        import re
        mib = re.search(r"JD_RAM_MIN_RUN_MIB=(\d+)", UPDATE.read_text()).group(1)
        src = (REPO / "scripts" / "journal_pull_key_install.py").read_text()
        assert f"/run >= {mib} MiB" in src
        assert mib == "640"

    @pytest.mark.parametrize("mib", [380, 500, 639])
    def test_a_mid_size_box_is_not_told_a_false_seven_hours(self, tmp_path, mib):
        # r2 #1: 25 % of a 322-639 MiB /run WOULD reach 7 h; the class line
        # refuses such a box (the safe direction: SD writes, never a short
        # journal) and must say why truthfully, not "would hold < 7 h"
        p, _ = self._run(tmp_path, run_bytes=str(mib * 1048576))
        assert "< 7 h" not in p.stdout
        assert "class line" in p.stdout and f"/run is {mib} MiB" in p.stdout

    @pytest.mark.parametrize("run", ["08", "0796012544", "１２３", "12 34", "0",
                                     "9223372036854775808", "99999999999999999999"])
    def test_numeric_garbage_is_unreadable_and_changes_nothing(self, tmp_path, run):
        # r2 #2: an arithmetic error must never fall through to INSTALL, and
        # odd digits must never REMOVE + restart (hfm #1)
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text("hand placed\n")
        p, _ = self._run(tmp_path, run_bytes=run)
        assert p.returncode == 0, p.stderr
        assert (d / VOLATILE.name).read_text() == "hand placed\n"
        assert "RESTARTED_JOURNALD" not in p.stdout and "unreadable" in p.stdout

    def test_a_df_header_line_is_skipped(self, tmp_path):
        # r2 m38: real `df --output=size` prints a header then the number
        p, d = self._run(tmp_path, run_bytes="   1B-blocks\n796012544")
        assert (d / RAMCAP.name).exists()

    def test_a_small_box_revert_is_announced_with_the_flush_result(self, tmp_path):
        # r2 #3 + m07: both files pre-placed; both go; the line SAYS so
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text(VOLATILE.read_text())
        (d / RAMCAP.name).write_text(RAMCAP.read_text())
        p, _ = self._run(tmp_path, run_bytes="189788160")
        assert not (d / VOLATILE.name).exists() and not (d / RAMCAP.name).exists()
        assert "moved back" in p.stdout and "flush rc=0" in p.stdout
        assert "/run is 180 MiB" in p.stdout     # r2 m41: the number (189788160 // 1048576)

    def test_a_colon_in_the_install_dir_still_installs(self, tmp_path):
        # r2 #4: no src:dst string split
        inst = tmp_path / "inst:colon"
        (inst / "templates" / "systemd").mkdir(parents=True)
        import shutil
        shutil.copytree(VOLATILE.parent, inst / "templates" / "systemd" / "journald.conf.d")
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / CAP.name).write_text(CAP.read_text())
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d))
                 .replace("df -B1 --output=size /run", f"echo '{self.BIG}'")
                 .replace("journalctl --flush", "echo FLUSHED_JOURNAL")
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        script = (f'GREEN=""; YELLOW=""; NC=""; SVC_UPDATED=false; INSTALL_DIR="{inst}"\n'
                  f'{block}\n')
        p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        assert (d / VOLATILE.name).exists() and (d / RAMCAP.name).exists(), p.stdout

    def test_stale_installed_content_is_replaced_and_mode_set(self, tmp_path):
        # r2 m40 + m23
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / RAMCAP.name).write_text("[Journal]\nRuntimeMaxUse=9M\n")
        p, _ = self._run(tmp_path)
        assert (d / RAMCAP.name).read_text() == RAMCAP.read_text()
        assert oct((d / RAMCAP.name).stat().st_mode & 0o777) == "0o644"
        assert "FLUSHED_JOURNAL" not in p.stdout            # r2 m27: no flush going TO RAM

    def test_a_withdrawn_97_alone_restarts_even_with_96_current(self, tmp_path):
        # r2 m20: 96 already current, so only the 97 removal can cause the restart
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text(VOLATILE.read_text())
        (d / RAMCAP.name).write_text(RAMCAP.read_text())
        p, _ = self._run(tmp_path, ramcap_tmpl="templates/none.conf")
        assert not (d / RAMCAP.name).exists()
        assert p.stdout.count("RESTARTED_JOURNALD") == 1

    def test_withdrawn_96_with_only_97_installed_reverts_and_flushes_after(self, tmp_path):
        # r2 m28 + m32
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / RAMCAP.name).write_text(RAMCAP.read_text())
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d))
                 .replace(str(VOLATILE.relative_to(REPO)), "templates/none.conf")
                 .replace("df -B1 --output=size /run", f"echo '{self.BIG}'")
                 .replace("journalctl --flush", "echo FLUSHED_JOURNAL")
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        out = _run(block).stdout
        assert not (d / RAMCAP.name).exists()
        assert out.index("RESTARTED_JOURNALD") < out.index("FLUSHED_JOURNAL")

    def test_unreadable_never_touches_a_present_97(self, tmp_path):
        # r2 m33
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / RAMCAP.name).write_text("hand\n")
        self._run(tmp_path, run_bytes="abc")
        assert (d / RAMCAP.name).read_text() == "hand\n"

    # --- slice B r3 (Fable by running, qualified CLEAN; folded) ---------------

    @pytest.mark.parametrize("run", [" 87052288", "87052288 ", "\t87052288\t"])
    def test_df_right_alignment_is_trimmed(self, tmp_path, run):
        # r3 #3 (m10/m09): df right-aligns the size, so the 83 MiB box's
        # 8-digit /run arrives as " 87052288" -- it must read as 83 MiB
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text(VOLATILE.read_text())
        p, _ = self._run(tmp_path, run_bytes=run)
        assert "/run is 83 MiB" in p.stdout and not (d / VOLATILE.name).exists()

    @pytest.mark.parametrize("digits,ok", [("1" + "0" * 15, True), ("1" + "0" * 16, False)])
    def test_the_sixteen_digit_edge(self, tmp_path, digits, ok):
        # r3 m01/m30/m49: 16 digits is a size (installs), 17 is unreadable
        p, d = self._run(tmp_path, run_bytes=digits)
        assert (d / RAMCAP.name).exists() is ok
        assert ("unreadable" in p.stdout) is (not ok)

    def test_a_small_box_without_95_still_announces_the_revert(self, tmp_path):
        # r3 #1: the 95-absent line dropped what was removed/restarted
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text(VOLATILE.read_text())
        p, _ = self._run(tmp_path, run_bytes="87052288", with_95=False)
        assert "96/97 removed" in p.stdout and "flush rc=0" in p.stdout

    def test_a_failing_flush_is_said_with_its_rc(self, tmp_path):
        # r3 #2 (m27/m28/m43/m51): the rc is the real one, in both arms
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text(VOLATILE.read_text())
        p, _ = self._run(tmp_path, run_bytes="87052288", flush="(exit 3)")
        assert p.returncode == 0 and "flush rc=3" in p.stdout
        d2 = tmp_path / "w" / "journald.conf.d"
        d2.mkdir(parents=True)
        (d2 / RAMCAP.name).write_text(RAMCAP.read_text())
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d2))
                 .replace(str(VOLATILE.relative_to(REPO)), "templates/none.conf")
                 .replace("df -B1 --output=size /run", f"echo '{self.BIG}'")
                 .replace("journalctl --flush", "(exit 4)")
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        out = _run(block)
        assert out.returncode == 0 and "flush rc=4" in out.stdout

    def test_withdrawn_without_95_does_not_claim_persistent(self, tmp_path):
        # r3 nit 7: same 95 check as the small arm
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text(VOLATILE.read_text())
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d))
                 .replace(str(VOLATILE.relative_to(REPO)), "templates/none.conf")
                 .replace("df -B1 --output=size /run", f"echo '{self.BIG}'")
                 .replace("journalctl --flush", "echo FLUSHED_JOURNAL")
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        out = _run(block).stdout
        assert "back to the persistent journal" not in out and "OS" in out

    def test_the_cap_message_reads_the_installed_file(self, tmp_path):
        # r3 m29/m21: installed file decides; no file -> the default named
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        p, _ = self._run(tmp_path, ramcap_tmpl="templates/none.conf")
        assert "RuntimeMaxUse at the journald default" in p.stdout

    def test_a_missing_conf_dir_is_created(self, tmp_path):
        # r3 m33
        d = tmp_path / "fresh"
        block = (_block(self.START)
                 .replace("/etc/systemd/journald.conf.d", str(d / "journald.conf.d"))
                 .replace("df -B1 --output=size /run", f"echo '{self.BIG}'")
                 .replace("journalctl --flush", "echo FLUSHED_JOURNAL")
                 .replace("systemctl restart systemd-journald", "echo RESTARTED_JOURNALD"))
        out = _run(block)
        assert out.returncode == 0 and (d / "journald.conf.d" / RAMCAP.name).exists()

    def test_journal_pull_never_advises_storage_volatile_against_the_class_rule(self):
        # r3 #5: the same wording class r1 #2 removed from the installer
        for f in ("journal_pull.py", "journal_pull_key_install.py"):
            assert "set Storage=volatile there" not in (REPO / "scripts" / f).read_text(), f

    def test_the_95_absent_message_names_journal_pull(self, tmp_path):
        # r2 m15
        p, _ = self._run(tmp_path, run_bytes="87052288", with_95=False)
        assert "journal pull" in p.stdout

    @pytest.mark.parametrize("run", ["189788160", "87052288"])   # moc3, lehua (MEASURED)
    def test_a_small_run_box_stays_on_the_sd_journal(self, tmp_path, run):
        p, d = self._run(tmp_path, run_bytes=run)
        assert p.returncode == 0, p.stderr
        assert not (d / VOLATILE.name).exists() and not (d / RAMCAP.name).exists()
        assert "RESTARTED_JOURNALD" not in p.stdout       # nothing was there: no restart
        assert "SD journal" in p.stdout and "MiB" in p.stdout

    def test_a_small_run_box_already_in_ram_is_put_back_on_sd(self, tmp_path):
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text(VOLATILE.read_text())
        p, _ = self._run(tmp_path, run_bytes="189788160")
        assert not (d / VOLATILE.name).exists()
        assert p.stdout.count("RESTARTED_JOURNALD") == 1
        # r1 #1: a restart alone may keep writing /run until a flush -- the
        # runtime journal is flushed to disk AFTER the restart
        out = p.stdout
        assert "FLUSHED_JOURNAL" in out and out.index("RESTARTED_JOURNALD") < out.index(
            "FLUSHED_JOURNAL")

    def test_an_sd_box_says_it_is_out_of_journal_pull(self, tmp_path):
        # r1 #2: journal pull takes RAM-journal boxes only -- one rule named in
        # both tools, never "make Storage=volatile win" against update.sh
        p, _ = self._run(tmp_path, run_bytes="87052288")
        assert "journal pull" in p.stdout
        src = (REPO / "scripts" / "journal_pull_key_install.py").read_text()
        assert "Make Storage=volatile win there" not in src
        assert "640 MiB" in src or "JD_RAM_MIN_RUN_MIB" in src

    def test_without_the_95_file_sd_is_not_claimed(self, tmp_path):
        # r1 nit: with no 95 (Storage=persistent) the OS's own drop-ins decide
        p, _ = self._run(tmp_path, run_bytes="87052288", with_95=False)
        assert "stays on the SD journal" not in p.stdout
        assert "OS" in p.stdout

    def test_a_withdrawn_97_alone_is_removed(self, tmp_path):
        # r1 #3: the cap template withdrawn while 96 stays
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / RAMCAP.name).write_text("[Journal]\nRuntimeMaxUse=160M\n")
        p, _ = self._run(tmp_path, ramcap_tmpl="templates/none.conf")
        assert (d / VOLATILE.name).exists() and not (d / RAMCAP.name).exists()
        assert p.stdout.count("RESTARTED_JOURNALD") == 1
        assert "160M" not in p.stdout          # r1 nit: never claims a cap it did not install

    def test_the_message_names_the_installed_cap(self, tmp_path):
        p, _ = self._run(tmp_path)
        assert "RuntimeMaxUse=160M" in p.stdout

    @pytest.mark.parametrize("run", ["", "abc", "8,0M", "-5"])
    def test_an_unreadable_run_size_changes_nothing(self, tmp_path, run):
        # hfm #2: never install on a guess, never revert on a blind read
        d = tmp_path / "journald.conf.d"
        d.mkdir()
        (d / VOLATILE.name).write_text("hand placed\n")
        p, _ = self._run(tmp_path, run_bytes=run)
        assert p.returncode == 0, p.stderr
        assert (d / VOLATILE.name).read_text() == "hand placed\n"
        assert not (d / RAMCAP.name).exists()
        assert "RESTARTED_JOURNALD" not in p.stdout and "unreadable" in p.stdout

    def test_the_cap_respects_the_ceiling_and_holds_the_floor(self):
        # 160M must be <= 25 % of the smallest /run that gets it, and hold
        # >= 7 h at the WORST rate measured on the fleet (moc 12-10 12:33,
        # 9.2 MiB/h -- an upper bound incl. preallocation + boot burst),
        # with journald's rotation margin (0.8)
        import re
        text = UPDATE.read_text()
        min_run_mib = int(re.search(r"JD_RAM_MIN_RUN_MIB=(\d+)", text).group(1))
        cap = int(re.search(r"^RuntimeMaxUse=(\d+)M$", RAMCAP.read_text(), re.M).group(1))
        assert cap <= 0.25 * min_run_mib
        assert cap * 0.8 / 9.2 >= 7.0
        # and every 4 GB fleet box qualifies
        assert self.BIG / 1048576 >= min_run_mib

    def test_the_boundary(self, tmp_path):
        import re
        mib = int(re.search(r"JD_RAM_MIN_RUN_MIB=(\d+)", UPDATE.read_text()).group(1))
        below, _ = self._run(tmp_path / "a", run_bytes=str(mib * 1048576 - 1))
        at, d = self._run(tmp_path / "b", run_bytes=str(mib * 1048576))
        assert "SD journal" in below.stdout
        assert (d / RAMCAP.name).exists()

    def test_effective_storage_is_volatile(self):
        """The LAST Storage= across every drop-in we ship (filename order) is volatile."""
        shipped = sorted(VOLATILE.parent.glob("*.conf"))
        storage = [ln.split("=", 1)[1].strip() for f in shipped
                   for ln in f.read_text().splitlines() if ln.startswith("Storage=")]
        assert storage and storage[-1] == "volatile", storage

    def test_sorts_after_the_cap_and_every_file_found_on_the_fleet(self):
        for found in (CAP.name, "40-rpi-volatile-storage.conf", "90-meshforge-persistent.conf"):
            assert VOLATILE.name > found, found

    def test_the_cap_lives_in_97_never_in_96(self):
        # The cap lives in 97 (160M), never in 96: 96 + 97 go ONLY to a box
        # with /run >= 640 MiB (slice B), so a 415 MB Zero gets neither.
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
