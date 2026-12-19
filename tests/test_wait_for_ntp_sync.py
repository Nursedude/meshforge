"""Tests for scripts/wait_for_ntp_sync.sh — the meshtasticd clock-quality gate.

Portduino meshtasticd asks `timedatectl status` ONCE at startup. Not yet
NTP-synced, it rates its clock RTCQualityDevice; Router.cpp then stamps every
received packet rx_time 0 and NodeDB never moves last_heard, so every node
reads offline for the life of the process. Measured 2026-10-02: moc4 0 of 374
online for 5.8 days (started 15 s after boot), moc2 0 of 6 (7 s); a restart
after sync fixed moc4 within 4 minutes.

Every test stubs `timedatectl` on PATH, so nothing here depends on the host's
real clock state.
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

REPO = Path(__file__).parent.parent
SCRIPT = REPO / "scripts" / "wait_for_ntp_sync.sh"
CONF = REPO / "templates" / "systemd" / "meshtasticd.service.d" / "20-wait-for-ntp-sync.conf"

# Real `timedatectl status` shapes (systemd 252/257).
SYNCED = """               Local time: Fri 2026-10-02 23:24:43 HST
           Universal time: Sat 2026-10-03 09:24:43 UTC
System clock synchronized: yes
              NTP service: active
          RTC in local TZ: no"""
UNSYNCED = SYNCED.replace("synchronized: yes", "synchronized: no")


def _stub(tmp_path: Path, body: str) -> dict:
    stub = tmp_path / "timedatectl"
    stub.write_text("#!/bin/sh\ncat <<'OUT'\n" + body + "\nOUT\n", encoding="utf-8")
    stub.chmod(0o755)
    return {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}


def run(tmp_path, body, budget=2):
    env = _stub(tmp_path, body)
    t0 = time.monotonic()
    p = subprocess.run(["sh", str(SCRIPT), str(budget)], capture_output=True,
                       text=True, timeout=60, env=env)
    return p.returncode, p.stderr, time.monotonic() - t0


class TestGate:
    def test_a_synced_clock_returns_immediately(self, tmp_path):
        rc, err, elapsed = run(tmp_path, SYNCED, budget=10)
        assert rc == 0
        assert elapsed < 3          # 1 s LINGER after speaking (r2 F1), no wait
        assert "TIMEOUT" not in err
        # 2026-11-09: the gate speaks on EVERY run, so a start with no gate
        # line means the gate did not run (meshtasticd_clock_unrated reads
        # that absence as unknown, never as clean).
        assert "wait_for_ntp_sync: clock synchronized after 0s" in err

    def test_an_unsynced_clock_waits_the_budget_then_fails_open(self, tmp_path):
        """THE case this exists for."""
        rc, err, elapsed = run(tmp_path, UNSYNCED, budget=2)
        assert rc == 0
        assert elapsed >= 2
        assert "TIMEOUT" in err

    def test_a_clock_that_syncs_mid_wait_releases_the_gate(self, tmp_path):
        flag = tmp_path / "synced"
        stub = tmp_path / "timedatectl"
        stub.write_text(
            "#!/bin/sh\n"
            f"if [ -f '{flag}' ]; then echo 'System clock synchronized: yes';"
            " else echo 'System clock synchronized: no'; fi\n")
        stub.chmod(0o755)
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
        p = subprocess.Popen(["sh", str(SCRIPT), "20"], stderr=subprocess.PIPE,
                             text=True, env=env)
        time.sleep(1.5)
        flag.touch()
        t0 = time.monotonic()
        _, err = p.communicate(timeout=10)
        assert p.returncode == 0
        assert time.monotonic() - t0 < 5
        assert "synchronized after" in err and "TIMEOUT" not in err

    def test_timedatectl_missing_fails_open_with_a_witness(self, tmp_path):
        env = {"PATH": f"{tmp_path}", "HOME": str(tmp_path)}  # no timedatectl, no grep
        p = subprocess.run(["/bin/sh", str(SCRIPT), "1"], capture_output=True,
                           text=True, timeout=30, env=env)
        assert p.returncode == 0
        assert "WITNESS" in p.stderr

    def test_it_never_exits_nonzero(self, tmp_path):
        for body in (SYNCED, UNSYNCED, ""):
            rc, _, _ = run(tmp_path, body, budget=1)
            assert rc == 0, f"non-zero exit for {body[:30]!r}"

    def test_the_witness_names_the_consequence_and_the_fix(self, tmp_path):
        _, err, _ = run(tmp_path, UNSYNCED, budget=1)
        assert "sudo systemctl restart meshtasticd" in err
        # 2026-11-09: the consequence is a RISK, not a certainty — lehua's gate
        # timed out and its radio read 33 nodes online. The witness says MAY
        # and names the check that tells the two apart (the one the
        # meshtasticd_clock_unrated probe reads).
        assert "may" in err
        assert "will advance" not in err
        assert "num_online_nodes" in err
        # The probe keys on this exact mark (hfm #5; test_watchdog_clock_unrated).
        assert "wait_for_ntp_sync: TIMEOUT" in err

    def test_predicate_is_meshtasticds_own_command(self):
        """Gate and consumer must agree on 'synchronized' (hfm #5). The firmware
        runs: timedatectl status | grep synchronized | grep yes -c."""
        text = SCRIPT.read_text()
        assert "timedatectl status" in text
        assert "grep synchronized" in text


class TestDropIn:
    def test_the_drop_in_ships_and_points_at_the_script(self):
        assert CONF.exists()
        assert "wait_for_ntp_sync.sh" in CONF.read_text()

    def test_no_percent_signs_in_execstartpre(self):
        for line in CONF.read_text().splitlines():
            if line.startswith("ExecStartPre="):
                assert "%" not in line, line

    def test_start_timeout_exceeds_the_gate_budget(self):
        budget = timeout_s = None
        for line in CONF.read_text().splitlines():
            if line.startswith("ExecStartPre="):
                budget = int(line.strip().split()[-1])
            if line.startswith("TimeoutStartSec="):
                timeout_s = int(line.split("=", 1)[1].strip())
        assert budget is not None and timeout_s is not None
        assert timeout_s > budget


class TestDropInIsDeployed:
    """Runs the REAL update.sh block with its unit dirs pointed at a sandbox."""

    START = "# Deploy the meshtasticd NTP-sync wait drop-in."

    def _block(self) -> str:
        text = (REPO / "scripts" / "update.sh").read_text()
        i = text.index(self.START)
        j = text.index("\nfi\n", i) + len("\nfi\n")
        return text[i:j]

    def _run(self, tmp_path: Path, unit_in: str = "etc"):
        dirs = {k: tmp_path / k for k in ("etc", "libsd", "usrlibsd")}
        for d in dirs.values():
            d.mkdir(exist_ok=True)
        if unit_in:
            (dirs[unit_in] / "meshtasticd.service").write_text("[Service]\n")
        block = (self._block()
                 .replace("/usr/lib/systemd/system", str(dirs["usrlibsd"]))
                 .replace("/etc/systemd/system", str(dirs["etc"]))
                 .replace("/lib/systemd/system", str(dirs["libsd"])))
        script = (f'GREEN=""; NC=""; SVC_UPDATED=false; INSTALL_DIR="{REPO}"\n'
                  f'{block}\necho "SVC_UPDATED=$SVC_UPDATED"\n')
        p = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30)
        return p, dirs["etc"] / "meshtasticd.service.d" / CONF.name

    def test_installs_byte_for_byte_then_is_idempotent(self, tmp_path):
        first, dst = self._run(tmp_path)
        assert first.returncode == 0, first.stderr
        assert dst.read_text() == CONF.read_text().replace("/opt/meshforge/", f"{REPO}/")
        assert "SVC_UPDATED=true" in first.stdout
        second, _ = self._run(tmp_path)
        assert "already current" in second.stdout
        assert "SVC_UPDATED=false" in second.stdout

    def test_the_apt_packages_unit_location_counts(self, tmp_path):
        """meshtasticd from the apt package lives in /usr/lib/systemd/system."""
        p, dst = self._run(tmp_path, unit_in="usrlibsd")
        assert p.returncode == 0, p.stderr
        assert dst.exists()

    def test_a_box_without_meshtasticd_gets_nothing(self, tmp_path):
        p, dst = self._run(tmp_path, unit_in="")
        assert p.returncode == 0, p.stderr
        assert not dst.exists()
        assert "SVC_UPDATED=false" in p.stdout


class TestLinger:
    def test_the_gate_outlives_its_own_line(self, tmp_path):
        """Fable 5.2 review r2 F1 (11-09): journald reads ``_COMM`` from
        /proc/<pid> lazily — a gate that exits right after ``echo`` lost it on
        11/30 and 22/30 lines (0 s path), 0/30 with a 0.3 s linger. The probe
        authenticates the gate by ``_COMM``, so the gate must still be alive
        after it speaks, on BOTH paths."""
        for body, budget in ((SYNCED, 10), (UNSYNCED, 1)):
            env = _stub(tmp_path, body)
            p = subprocess.Popen(["sh", str(SCRIPT), str(budget)],
                                 stderr=subprocess.PIPE, text=True, env=env)
            line = p.stderr.readline()
            assert line.startswith("wait_for_ntp_sync:"), line
            time.sleep(0.5)
            assert p.poll() is None, "the gate exited right after speaking"
            p.communicate(timeout=10)
            assert p.returncode == 0


class TestReviewR5:
    def test_the_gate_is_directly_executable(self, tmp_path):
        """r5 #5: systemd EXECUTES it (ExecStartPre=-/opt/.../wait_for_ntp_sync.sh);
        every other test runs `sh SCRIPT`, so a lost exec bit passed 132/132 —
        and `-` swallows the 203/EXEC, so the gate would silently never run."""
        assert os.access(SCRIPT, os.X_OK), "wait_for_ntp_sync.sh lost its exec bit"
        env = _stub(tmp_path, SYNCED)
        p = subprocess.run([str(SCRIPT), "5"], capture_output=True, text=True,
                           timeout=30, env=env)
        assert p.returncode == 0 and "clock synchronized after" in p.stderr

    def test_the_probe_comm_is_this_scripts_kernel_comm(self):
        """The probe authenticates gate lines by journald _COMM — the kernel's
        15-char comm of THIS file's name. Renaming the script breaks it."""
        import utils.watchdog_probes_clock as wc
        assert wc.GATE_COMM == os.path.basename(str(SCRIPT))[:15]

    def test_a_slow_timedatectl_cannot_outrun_the_budget(self, tmp_path):
        """r5 #4: the budget is WALL time on the monotonic clock, not loop
        iterations: a 1.5 s timedatectl, budget 4 -> done well under 4 x 2.5 s."""
        stub = tmp_path / "timedatectl"
        stub.write_text("#!/bin/sh\nsleep 1.5\necho 'System clock synchronized: no'\n")
        stub.chmod(0o755)
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
        t0 = time.monotonic()
        p = subprocess.run(["sh", str(SCRIPT), "4"], capture_output=True, text=True,
                           timeout=60, env=env)
        elapsed = time.monotonic() - t0
        assert p.returncode == 0 and "TIMEOUT after" in p.stderr
        assert elapsed < 4 + 2.5 + 1 + 1.5, elapsed     # budget + one call + linger + slack

    def test_a_hung_timedatectl_is_cut_off_per_call(self, tmp_path):
        """r5 #4: a timedatectl that never answers (D-Bus wedged at boot) is
        cut at 5 s per call, so the gate still speaks before TimeoutStartSec."""
        stub = tmp_path / "timedatectl"
        # `exec`: the stub IS the hung process (real timedatectl is one
        # process) — a forked child would outlive the kill and hold the
        # $(...) pipe open, a fixture artefact (CI c8e503d0 hung 30 s).
        stub.write_text("#!/bin/sh\nexec sleep 30\n")
        stub.chmod(0o755)
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
        t0 = time.monotonic()
        p = subprocess.run(["sh", str(SCRIPT), "2"], capture_output=True, text=True,
                           timeout=60, env=env)
        elapsed = time.monotonic() - t0
        assert p.returncode == 0 and "TIMEOUT after" in p.stderr
        assert elapsed < 2 + 5 + 1 + 2, elapsed     # budget + one cut call + linger + slack


class TestReviewR6:
    def test_the_timeout_line_reports_wall_seconds(self, tmp_path):
        """r6 C1: the elapsed number is pinned (a `${BUDGET}s` mutant survived)."""
        stub = tmp_path / "timedatectl"
        stub.write_text("#!/bin/sh\nsleep 2.5\necho 'System clock synchronized: no'\n")
        stub.chmod(0o755)
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
        p = subprocess.run(["sh", str(SCRIPT), "2"], capture_output=True, text=True,
                           timeout=60, env=env)
        import re
        n = int(re.search(r"TIMEOUT after (\d+)s", p.stderr).group(1))
        # one 2.5 s call + 1 s sleep overshoots a budget of 2: the WALL number
        # (>= 3) differs from the budget (a `${BUDGET}s` mutant survived r6)
        assert 3 <= n <= 6, p.stderr

    def test_a_timedatectl_ignoring_term_is_killed(self, tmp_path):
        """r6 F4: `timeout -k`: a child that ignores SIGTERM is still cut."""
        stub = tmp_path / "timedatectl"
        # `exec` keeps the ignored TERM on the ONE process timeout watches
        # (see the hung test above: a forked child is a fixture artefact).
        stub.write_text("#!/bin/sh\ntrap '' TERM\nexec sleep 30\n")
        stub.chmod(0o755)
        env = {"PATH": f"{tmp_path}:/usr/bin:/bin", "HOME": str(tmp_path)}
        t0 = time.monotonic()
        p = subprocess.run(["sh", str(SCRIPT), "2"], capture_output=True, text=True,
                           timeout=60, env=env)
        elapsed = time.monotonic() - t0
        assert p.returncode == 0 and "TIMEOUT after" in p.stderr
        assert elapsed < 2 + 7 + 1 + 1 + 2, elapsed

    def test_no_timeout_binary_still_asks_timedatectl(self, tmp_path):
        """r6 F5: without `timeout` on PATH, "cannot ask" must not read as
        "not synchronized" — the gate asks timedatectl directly."""
        import shutil
        bindir = tmp_path / "bin"
        bindir.mkdir()
        for tool in ("grep", "sleep"):
            (bindir / tool).symlink_to(shutil.which(tool))
        stub = bindir / "timedatectl"
        stub.write_text("#!/bin/sh\necho 'System clock synchronized: yes'\n")
        stub.chmod(0o755)
        sh = shutil.which("sh")
        p = subprocess.run([sh, str(SCRIPT), "4"], capture_output=True, text=True,
                           timeout=30, env={"PATH": str(bindir), "HOME": str(tmp_path)})
        assert p.returncode == 0
        assert "clock synchronized after 0s" in p.stderr, p.stderr




# ---------------------------------------------------------------------------
# 2026-12-18 AUTO-CURE (operator decision (c), 12-18 ~23:00): a TIMED-OUT gate
# arms ONE re-rate waiter; once timedatectl syncs it try-restarts meshtasticd
# ONCE — the start RUNNING at sync, judged by that start's own authenticated
# gate line (the r2 seam; r1 I-1's poll-based takeover is gone) — and claims
# RESTARTED only when the InvocationID changed (r1 I-2). Measured motive: moc3 + moc2 read 0 online for 7 days
# (12-11 -> 12-18) after a 12-11 start whose gate logged TIMEOUT. Every
# external command is a STUB first on PATH that logs its argv; the systemctl
# stub keeps unit state in a file (try-restart of a non-active unit is a
# no-op that exits 0, like the real one) — nothing here touches real systemd.
# ---------------------------------------------------------------------------

def _logging_stub(bindir: Path, name: str, body: str = "") -> Path:
    log = bindir / f"{name}.argv"
    stub = bindir / name
    stub.write_text(f"#!/bin/sh\necho \"$*\" >> '{log}'\n{body}\n", encoding="utf-8")
    stub.chmod(0o755)
    return log


def _set_unit(c: dict, state: str = "active", inv: str = "inv-armed") -> None:
    """The stub unit's state: ``state``/``inv`` may be "" (property missing)."""
    lines = []
    if state:
        lines.append(f"ActiveState={state}")
    if inv:
        lines.append(f"InvocationID={inv}")
    c["unit"].write_text("\n".join(lines) + "\n")


def _cure_env(tmp_path: Path, synced: str, invocation: str = "inv-armed",
              state: str = "active", current: str = "inv-armed",
              run_rc: int = 0, restart_rc: int = 0) -> dict:
    """timedatectl answers ``synced`` ("yes"/"no", or a FILE path whose
    existence means yes). systemctl show prints the unit file; try-restart
    gives an ACTIVE unit a new InvocationID ("inv-restarted") and is a no-op
    otherwise, exiting ``restart_rc``. systemd-run exits ``run_rc``."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    if synced in ("yes", "no"):
        tdc = f"echo 'System clock synchronized: {synced}'"
    else:
        tdc = (f"if [ -f '{synced}' ]; then echo 'System clock synchronized: yes';"
               " else echo 'System clock synchronized: no'; fi")
    (bindir / "timedatectl").write_text(f"#!/bin/sh\n{tdc}\n")
    (bindir / "timedatectl").chmod(0o755)
    unit = tmp_path / "unit.state"
    sc_body = (
        'case "$1" in\n'
        f"  show) cat '{unit}';;\n"
        "  try-restart)\n"
        f"    if grep -q '^ActiveState=active$' '{unit}' && [ {restart_rc} -eq 0 ]; then\n"
        f"      printf 'ActiveState=active\\nInvocationID=inv-restarted\\n' > '{unit}'\n"
        "    fi\n"
        f"    exit {restart_rc};;\n"
        "esac\nexit 0")
    sc_log = _logging_stub(bindir, "systemctl", sc_body)
    run_log = _logging_stub(bindir, "systemd-run", f"exit {run_rc}")
    # journalctl: prints the gate lines recorded for the requested
    # invocation ONLY when the query carries the gate's trusted _COMM (the
    # authentication the waiter must ask for); argv logged.
    gates = tmp_path / "gates"
    gates.mkdir(exist_ok=True)
    # ``-n N`` is honoured like journald (the NEWEST N): r3 M28, a waiter
    # asking ``-n 1`` sees only the ARMED line after TIMEOUT and never cures.
    jc_body = (
        'inv=""; comm=""; n=""; prev=""\n'
        'for a in "$@"; do\n'
        '  [ "$prev" = "-n" ] && n="$a"\n'
        '  case "$a" in\n'
        '    _SYSTEMD_INVOCATION_ID=*) inv="${a#_SYSTEMD_INVOCATION_ID=}";;\n'
        '    _COMM=*) comm="${a#_COMM=}";;\n'
        '  esac; prev="$a"\n'
        'done\n'
        f'[ "$comm" = "wait_for_ntp_sy" ] && [ -f "{gates}/$inv" ] || exit 0\n'
        f'if [ -n "$n" ]; then tail -n "$n" "{gates}/$inv"; else cat "{gates}/$inv"; fi\n'
        "exit 0")
    jc_log = _logging_stub(bindir, "journalctl", jc_body)
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "HOME": str(tmp_path)}
    if invocation:
        env["INVOCATION_ID"] = invocation
    c = {"env": env, "systemctl": sc_log, "systemd_run": run_log, "unit": unit,
         "journalctl": jc_log, "gates": gates}
    _set_unit(c, state, current)
    # Defaults: the armed start's gate timed out; a restarted start synced.
    _set_gate(c, "inv-armed", GATE_TIMEOUT)
    _set_gate(c, "inv-restarted", GATE_SYNCED)
    return c


GATE_TIMEOUT = ("wait_for_ntp_sync: TIMEOUT after 60s — system clock not NTP-synchronized.\n"
                "wait_for_ntp_sync: re-rate ARMED — meshtasticd-ntp-rerate.service will "
                "try-restart meshtasticd ONCE")
GATE_SYNCED = "wait_for_ntp_sync: clock synchronized after 0s"


def _set_gate(c: dict, inv: str, text) -> None:
    """What start ``inv``'s gate logged (None = no readable line)."""
    p = c["gates"] / inv
    if text is None:
        p.unlink(missing_ok=True)
    else:
        p.write_text(text + "\n")


def _lines(log: Path):
    return log.read_text().splitlines() if log.exists() else []


def _restarts(c):
    return [x for x in _lines(c["systemctl"]) if "restart" in x]


class TestAutoCureArming:
    def test_a_timed_out_gate_arms_exactly_one_rerate_waiter(self, tmp_path):
        """RED on the 12-18 tree: the gate printed the cure and armed nothing."""
        c = _cure_env(tmp_path, "no")
        p = subprocess.run(["sh", str(SCRIPT), "1"], capture_output=True,
                           text=True, timeout=30, env=c["env"])
        assert p.returncode == 0
        calls = _lines(c["systemd_run"])
        assert len(calls) == 1, calls
        argv = calls[0]
        assert "--unit=meshtasticd-ntp-rerate" in argv      # fixed name = one waiter
        assert "--no-block" in argv                          # never delays the radio
        # r1 N-2: without --collect a FAILED/RuntimeMax-killed waiter holds the
        # name forever and every later arm is refused.
        assert "--collect" in argv
        assert "--property=RuntimeMaxSec=" in argv           # the waiter is bounded
        assert "--rerate inv-armed" in argv                  # targets THIS invocation
        assert str(SCRIPT.resolve()) in argv                 # same script, one predicate
        assert "wait_for_ntp_sync: re-rate ARMED" in p.stderr

    def test_a_synced_gate_arms_nothing(self, tmp_path):
        c = _cure_env(tmp_path, "yes")
        p = subprocess.run(["sh", str(SCRIPT), "5"], capture_output=True,
                           text=True, timeout=30, env=c["env"])
        assert p.returncode == 0
        assert _lines(c["systemd_run"]) == []
        assert "ARMED" not in p.stderr

    def test_no_invocation_id_refuses_to_arm_loudly(self, tmp_path):
        """Without INVOCATION_ID (a hand run, not systemd) the waiter could not
        tell which start to cure: it refuses and SAYS so."""
        c = _cure_env(tmp_path, "no", invocation="")
        p = subprocess.run(["sh", str(SCRIPT), "1"], capture_output=True,
                           text=True, timeout=30, env=c["env"])
        assert p.returncode == 0
        assert _lines(c["systemd_run"]) == []
        assert "re-rate NOT armed" in p.stderr and "INVOCATION_ID" in p.stderr

    def test_a_failed_arm_is_named_and_still_fails_open(self, tmp_path):
        """systemd-run refuses a second unit of the same name (the rate limit)
        or fails outright — the gate says NOT armed, names its rc and the
        check, and still exits 0."""
        c = _cure_env(tmp_path, "no", run_rc=3)
        p = subprocess.run(["sh", str(SCRIPT), "1"], capture_output=True,
                           text=True, timeout=30, env=c["env"])
        assert p.returncode == 0
        assert "re-rate NOT armed" in p.stderr and "rc=3" in p.stderr
        assert "systemctl status meshtasticd-ntp-rerate" in p.stderr
        assert "TIMEOUT" in p.stderr


class TestAutoCureWaiter:
    """THE SEAM (Fable r2, the same defect kind twice): at sync the waiter
    judges the start RUNNING then by that start's OWN authenticated gate line
    — never by what its polls happened to see."""

    def _rerate(self, c, *extra, timeout=30):
        return subprocess.run(["sh", str(SCRIPT), "--rerate", "inv-armed", *extra],
                              capture_output=True, text=True, timeout=timeout,
                              env=c["env"])

    def test_synced_and_the_timed_out_start_still_active_restarts_once(self, tmp_path):
        c = _cure_env(tmp_path, "yes")
        p = self._rerate(c)
        assert p.returncode == 0
        # try-restart, never restart: a deliberately STOPPED radio stays
        # stopped (memory: a restart STARTS inactive units).
        assert _restarts(c) == ["try-restart meshtasticd.service"], _lines(c["systemctl"])
        assert ("re-rate RESTARTED meshtasticd: start inv-armed (gate TIMEOUT) -> "
                "inv-restarted (new gate: synced)") in p.stderr

    def test_the_verdict_is_found_behind_the_lines_the_gate_prints_after_it(self, tmp_path):
        """r3 M28: the TIMEOUT line is NOT the gate's newest line — the arm
        line (and on a slow box more) follows it. A read of only the newest
        line(s) sees ARMED, judges "unknown" and never cures. Pinned with a
        stub that honours -n like journald."""
        c = _cure_env(tmp_path, "yes")
        _set_gate(c, "inv-armed", GATE_TIMEOUT + "\n" + "\n".join(
            f"wait_for_ntp_sync: re-rate note {i}" for i in range(5)))
        p = self._rerate(c)
        assert _restarts(c) == ["try-restart meshtasticd.service"], p.stderr
        q = _lines(c["journalctl"])
        n = [x.split()[x.split().index("-n") + 1] for x in q if "-n" in x.split()]
        assert n and all(int(v) >= 20 for v in n), q

    def test_the_gate_line_read_is_authenticated_by_comm(self, tmp_path):
        """The journal is mesh-writable: the waiter must ask for the gate's
        trusted _COMM, scoped to the one invocation."""
        c = _cure_env(tmp_path, "yes")
        self._rerate(c)
        q = _lines(c["journalctl"])
        assert q and all("_COMM=wait_for_ntp_sy" in x for x in q), q
        assert "_SYSTEMD_INVOCATION_ID=inv-armed" in q[0]

    def test_gate_comm_is_the_probes_one_value(self):
        """hfm #5: the script and the watchdog probe authenticate the gate by
        ONE _COMM value."""
        import utils.watchdog_probes_clock as wc
        assert f'GATE_COMM="{wc.GATE_COMM}"' in SCRIPT.read_text()

    def test_a_later_start_that_timed_out_is_cured(self, tmp_path):
        """r1 I-1 / r2 I-A: start B restarted while the clock was still
        unsynced; its gate timed out and its arm was refused (name held).
        Whenever B went active — even between polls — its own gate says
        TIMEOUT, so B is restarted."""
        c = _cure_env(tmp_path, "yes", current="inv-b")
        _set_gate(c, "inv-b", GATE_TIMEOUT)
        p = self._rerate(c)
        assert _restarts(c) == ["try-restart meshtasticd.service"]
        assert "RESTARTED meshtasticd: start inv-b (gate TIMEOUT)" in p.stderr

    def test_a_start_whose_own_gate_synced_is_never_restarted(self, tmp_path):
        """r2 I-B: a sync flap or a slow timedatectl in the waiter made a
        healthy start look unsynced and it was restarted. Its own gate said
        synchronized — healthy, left alone, said."""
        c = _cure_env(tmp_path, "yes", current="inv-b")
        _set_gate(c, "inv-b", GATE_SYNCED)
        p = self._rerate(c)
        assert _restarts(c) == []
        assert "passed its own gate synchronized" in p.stderr

    def test_a_flapping_clock_never_restarts_a_healthy_start(self, tmp_path):
        """r2 I-B end to end: unsynced -> B starts with a clean gate -> sync
        drops (B active, waiter sees unsynced) -> sync returns. No restart."""
        flag = tmp_path / "synced"
        c = _cure_env(tmp_path, str(flag))
        proc = subprocess.Popen(["sh", str(SCRIPT), "--rerate", "inv-armed", "60", "1"],
                                stderr=subprocess.PIPE, text=True, env=c["env"])
        time.sleep(1.5)
        _set_unit(c, "active", "inv-b")
        _set_gate(c, "inv-b", GATE_SYNCED)
        time.sleep(2.0)
        flag.touch()
        _, err = proc.communicate(timeout=15)
        assert proc.returncode == 0
        assert _restarts(c) == []
        assert "RESTARTED" not in err

    def test_an_unreadable_gate_line_is_unknown_never_a_restart(self, tmp_path):
        c = _cure_env(tmp_path, "yes")
        _set_gate(c, "inv-armed", None)
        p = self._rerate(c)
        assert _restarts(c) == []
        assert "NOT restarted: UNKNOWN whether start inv-armed timed out" in p.stderr

    def test_a_forged_gate_line_under_another_comm_is_not_read(self, tmp_path):
        """Only the _COMM-scoped query returns lines; a stub that would
        answer an unscoped query must never be asked one."""
        c = _cure_env(tmp_path, "yes")
        self._rerate(c)
        assert not [x for x in _lines(c["journalctl"]) if "_COMM=" not in x]

    def test_a_stopped_radio_is_never_restarted_or_claimed(self, tmp_path):
        """r1 I-2: inactive units KEEP their InvocationID (measured: tmpfiles-
        clean, apt-daily, logrotate) — no try-restart, no RESTARTED line."""
        c = _cure_env(tmp_path, "yes", state="inactive")
        p = self._rerate(c)
        assert _restarts(c) == []
        assert "RESTARTED" not in p.stderr
        assert "NOT restarted" in p.stderr and "inactive" in p.stderr

    def test_a_start_still_activating_is_left_to_its_own_gate(self, tmp_path):
        """r2 N-d: a start in ExecStartPre is not a stopped radio — its gate
        is running and sees the synchronized clock."""
        c = _cure_env(tmp_path, "yes", state="activating", current="inv-b")
        p = self._rerate(c)
        assert _restarts(c) == []
        assert "still starting" in p.stderr and "stopped radio" not in p.stderr

    def test_a_no_op_try_restart_is_never_claimed(self, tmp_path):
        """r1 I-2: try-restart exits 0 but the id did not change."""
        c = _cure_env(tmp_path, "yes")
        (tmp_path / "bin" / "systemctl").write_text(
            f"#!/bin/sh\necho \"$*\" >> '{c['systemctl']}'\n"
            f"case \"$1\" in show) cat '{c['unit']}';; esac\nexit 0\n")
        p = self._rerate(c)
        assert _restarts(c) == ["try-restart meshtasticd.service"]
        assert "RESTARTED" not in p.stderr and "NOT restarted" in p.stderr

    def test_an_unreadable_id_after_restart_is_unknown(self, tmp_path):
        """r2 N-a / N-b M12: the restart very likely happened — never assert
        either way; never print "-> _"."""
        c = _cure_env(tmp_path, "yes")
        unit = c["unit"]
        (tmp_path / "bin" / "systemctl").write_text(
            f"#!/bin/sh\necho \"$*\" >> '{c['systemctl']}'\n"
            f"case \"$1\" in show) cat '{unit}';;\n"
            f"  try-restart) printf 'ActiveState=active\\n' > '{unit}';; esac\nexit 0\n")
        p = self._rerate(c)
        assert "UNKNOWN whether restarted" in p.stderr
        assert "RESTARTED" not in p.stderr and "-> _" not in p.stderr

    def test_a_failed_try_restart_is_named_even_if_the_id_moved(self, tmp_path):
        """r2 N-b M10: rc != 0 is FAILED, whatever the id did."""
        c = _cure_env(tmp_path, "yes")
        unit = c["unit"]
        (tmp_path / "bin" / "systemctl").write_text(
            f"#!/bin/sh\necho \"$*\" >> '{c['systemctl']}'\n"
            f"case \"$1\" in show) cat '{unit}';;\n"
            f"  try-restart) printf 'ActiveState=active\\nInvocationID=inv-x\\n' > '{unit}';"
            " exit 1;; esac\nexit 0\n")
        p = self._rerate(c)
        assert "FAILED rc=1" in p.stderr and "RESTARTED" not in p.stderr

    def test_a_new_start_that_also_timed_out_is_said_not_cured(self, tmp_path):
        """r2 N-e: the restarted start's own gate timed out too (sync lost);
        its arm is refused while this waiter holds the name — say NOT cured."""
        c = _cure_env(tmp_path, "yes")
        _set_gate(c, "inv-restarted", GATE_TIMEOUT)
        p = self._rerate(c)
        assert "ALSO timed out" in p.stderr and "NOT" in p.stderr

    def test_an_unreadable_current_invocation_never_restarts(self, tmp_path):
        c = _cure_env(tmp_path, "yes", current="")
        p = self._rerate(c)
        assert _restarts(c) == []
        assert "UNKNOWN" in p.stderr and "unreadable" in p.stderr

    def test_an_empty_active_state_never_shifts_the_id(self, tmp_path):
        c = _cure_env(tmp_path, "yes", state="")
        p = self._rerate(c)
        assert _restarts(c) == []
        assert "NOT restarted" in p.stderr and "unknown" in p.stderr

    def test_a_glob_or_junk_in_systemd_output_is_never_an_id(self, tmp_path):
        """r2 N-c: `set -- $(...)` globbed `*` into a filename."""
        c = _cure_env(tmp_path, "yes")
        c["unit"].write_text("ActiveState=*\nInvocationID=*\n")
        (tmp_path / "inv-armed").write_text("")        # a file a glob could hit
        p = subprocess.run(["sh", str(SCRIPT), "--rerate", "inv-armed"],
                           capture_output=True, text=True, timeout=30,
                           env=c["env"], cwd=tmp_path)
        assert _restarts(c) == []
        assert "UNKNOWN" in p.stderr

    def test_it_waits_for_a_measured_sync_before_acting(self, tmp_path):
        flag = tmp_path / "synced"
        c = _cure_env(tmp_path, str(flag))
        proc = subprocess.Popen(
            ["sh", str(SCRIPT), "--rerate", "inv-armed", "30", "1"],
            stderr=subprocess.PIPE, text=True, env=c["env"])
        time.sleep(2.5)
        assert proc.poll() is None, "acted before the clock synced"
        assert _restarts(c) == [] and _lines(c["journalctl"]) == []
        flag.touch()
        _, err = proc.communicate(timeout=15)
        assert proc.returncode == 0
        assert _restarts(c) == ["try-restart meshtasticd.service"]
        assert "RESTARTED" in err

    def test_never_synced_means_never_restarted_and_says_so(self, tmp_path):
        c = _cure_env(tmp_path, "no")
        p = self._rerate(c, "2", "1")
        assert p.returncode == 0
        assert _restarts(c) == []
        assert "NOT restarted" in p.stderr and "never synchronized" in p.stderr

    def test_a_zero_or_zero_padded_poll_is_not_a_tight_loop(self, tmp_path):
        """r1 N-2: count timedatectl spawns over a 2 s budget."""
        c = _cure_env(tmp_path, "no")
        tdc = tmp_path / "bin" / "timedatectl"
        count = tmp_path / "tdc.count"
        tdc.write_text(f"#!/bin/sh\necho x >> '{count}'\n"
                       "echo 'System clock synchronized: no'\n")
        for poll in ("0", "00"):
            count.write_text("")
            p = self._rerate(c, "2", poll)
            assert p.returncode == 0 and "never synchronized" in p.stderr
            assert len(count.read_text().splitlines()) <= 4, poll

    def test_a_bad_invocation_argument_refuses(self, tmp_path):
        c = _cure_env(tmp_path, "yes")
        for bad in ("", "a b", "x;reboot", "../x"):
            p = subprocess.run(["sh", str(SCRIPT), "--rerate", bad],
                               capture_output=True, text=True, timeout=30, env=c["env"])
            assert p.returncode == 0
            assert "NOT restarted" in p.stderr, (bad, p.stderr)
        assert _restarts(c) == []


class TestAutoCurePrivilege:
    def test_the_gate_runs_privileged_whatever_user_meshtasticd_runs_as(self):
        """MEASURED 12-18: moc2, moc4 and lehua run meshtasticd with
        User=meshtasticd. ExecStartPre inherits User=, and an unprivileged
        systemd-run to the system manager is refused — the cure would only
        ever print "NOT armed", on moc2 among others (one of the two boxes
        frozen 12-11 -> 12-18). The `+` prefix runs this one command with full
        privileges; `-` still keeps a missing script from blocking the radio."""
        lines = [l for l in CONF.read_text().splitlines()
                 if l.startswith("ExecStartPre=")]
        assert len(lines) == 1, lines
        prefix = lines[0].split("=", 1)[1].split("/", 1)[0]
        assert set(prefix) == {"-", "+"}, f"ExecStartPre prefix {prefix!r}"
