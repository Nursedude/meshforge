"""scripts/fleet_os_upgrade.sh `upgrade` — the wait leg, driven for real.

The script runs with `ssh` and `sleep` stubbed on PATH, so nothing leaves
this process. Found by adversarial review 2026-09-22 (Opus 5.5): the wait
loop polled EVERY box named — including one it had just refused — with no
deadline. A refused box carrying a PRIOR run's /var/log/mf_osupgrade.log
answered `MF_UPGRADE_RC=0` and was reported as this run's success (the
stale-marker class launch_upgrade's own comment says it prevents); a
launched box that never wrote its marker hung the script forever.
"""

import os
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "fleet_os_upgrade.sh"

# A stub ssh that plays three boxes. The host is the first argument that is
# neither an option nor an option's value; the remote command follows it.
SSH_STUB = r"""#!/bin/bash
args=("$@"); i=0
while [ $i -lt ${#args[@]} ]; do
  case "${args[$i]}" in -o) i=$((i+2)) ;; -*) i=$((i+1)) ;; *) break ;; esac
done
host="${args[$i]}"; cmd="${args[*]:$((i+1))}"
state="$STUB_STATE"
case "$cmd" in
  *"apt-get -s full-upgrade"*)
    # 4th field = the simulation's own exit code
    case "$host" in
      refusedbox) echo "1|pcmanfm|meshtasticd|0" ;;
      simfailbox) echo "0||meshtasticd|100" ;;
      *) echo "0||meshtasticd|0" ;;
    esac
    exit 0 ;;
  *"systemctl reboot"*)
    touch "$state/rebooted_$host"; exit 0 ;;
  *"random/boot_id"*)
    [ -e "$state/rebooted_$host" ] && echo new-boot || echo old-boot; exit 0 ;;
  *"list-units --type=service"*)
    [ "$host" = blindbox ] && exit 0     # snapshot failed: no lines, no error
    if [ "$host" = halfbox ]; then       # system leg failed, user leg answered
      echo "sys:FAIL"; echo "usr:nomadnet.service"; exit 0
    fi
    echo "sys:rnsd.service"; echo "sys:meshtasticd.service"
    if [ ! -e "$state/rebooted_$host" ]; then
      echo "sys:colord.service"    # on-demand desktop daemon: must not count
      echo "sys:polkit.service"    # D-Bus activated: up only if something asked
      [ "$host" = lostsvcbox ] && echo "sys:wayvnc.service"
    fi
    exit 0 ;;
  *"ss -xnpl"*)
    # run the script's REAL owner pipeline over a fake ss table, so the
    # parsing is tested, not a token the stub chose
    rows='u_str LISTEN 0 0 @rns/default/rpc 1 * 0 users:(("rnsd",pid=10,fd=5))'
    if [ -e "$state/rebooted_$host" ] && [ "$host" = squatbox ]; then
      rows='u_str LISTEN 0 0 @rns/default 2 * 0 users:(("rnsd",pid=10,fd=4))
u_str LISTEN 0 0 @rns/default/rpc 3 * 0 users:(("python3",pid=11,fd=6))'
    fi
    [ "$host" = nosudobox ] && [ -e "$state/rebooted_$host" ] && { echo SUDO_REFUSED; exit 0; }
    pipeline="${cmd#*grep \"@rns/\"}"
    printf '%s\n' "$rows" | grep "@rns/" | bash -c "cat ${pipeline}"
    exit 0 ;;
  *"PKB="*)
    # raw pre-reboot polkit state (SNAP_NOISE hides it from the snapshot)
    case "$host" in
      vanishedpolkitbox) echo "PKB=active" ;;
      blindbeforebox) ;;                   # the read failed: no answer
      noisybeforebox) echo "welcome"; echo "PKB=active"; echo "bye" ;;
      *) echo "PKB=inactive" ;;
    esac
    exit 0 ;;
  *"pkaction"*)
    # the post-reboot polkit FUNCTION check (kiai 12-03: polkit was active
    # before, not after -- it starts on demand; presence proves nothing).
    # Like the ss leg, this runs the script's REAL remote command -- against
    # fake pkaction/pkexec on a per-host PATH, the policy path redirected --
    # so the command is tested, not a token the stub chose (r2 finding 2).
    [ "$host" = blindpolkitbox ] && exit 0     # ssh answered nothing
    fb="$state/pkbin_$host"; mkdir -p "$fb"; policy="$state/nopolicy_$host"
    ln -sf "$(command -v timeout)" "$fb/timeout"
    n=0; [ -e "$state/pk_n_$host" ] && n=$(cat "$state/pk_n_$host")
    n=$((n+1)); echo "$n" > "$state/pk_n_$host"
    mk() { printf '#!/bin/bash\n%s\n' "$1" > "$fb/$2"; chmod +x "$fb/$2"; }
    case "$host" in
      nopolkitbox|vanishedpolkitbox|blindbeforebox|noisybeforebox) ;;  # no pkaction
      deadpolkitbox) mk 'exit 1' pkaction ;;
      slowpolkitbox) mk "[ $n -ge 3 ]" pkaction ;;   # activates on the 3rd try
      launcherbox|nopkexecbox|nopolicybox|hungpolkitbox)
        policy="$state/policy_$host"; touch "$policy"
        case "$host" in
          nopolicybox) mk 'exit 1' pkaction ;;
          hungpolkitbox) mk 'exit 124' pkaction ;;
          *) mk '[ "$*" = "--action-id org.meshforge.run" ]' pkaction ;;
        esac
        [ "$host" = nopkexecbox ] || mk 'exit 0' pkexec ;;
      *) mk 'exit 0' pkaction ;;
    esac
    remote="${cmd//\/usr\/share\/polkit-1\/actions\/org.meshforge.policy/$policy}"
    [ "$host" = noisypolkitbox ] && echo "welcome from .bashrc"
    PATH="$fb" /bin/bash -c "$remote"
    [ "$host" = noisypolkitbox ] && echo "logout noise"
    exit 0 ;;
  *"rm -f /var/log/mf_osupgrade.log"*)
    touch "$state/launched_$host"
    case "$host" in
      racebox|stuckbox)
        # lehua 12-11: the remote has written MF_UPGRADE_RC but is still
        # inside `apt-mark showhold` -- MF_HOLD_AFTER and the END marker
        # are not on disk yet.
        printf 'MF_UPGRADE_START=x host=%s\nMF_UPGRADE_RC=0\n' "$host" \
          > "$state/log_$host" ;;
    esac
    exit 0 ;;
  "sudo grep "*"/var/log/mf_osupgrade.log")
    # racebox/stuckbox: run the script's REAL remote grep against a real
    # file, so the marker it waits on is tested, not a token the stub chose.
    # ONLY the reader's `sudo grep ... LOG` lines: the launch heredoc also
    # names the log, and executing THAT here would run the remote upgrade
    # script on the test machine (caught in authoring, 12-11).
    case "$host" in
      racebox|stuckbox)
        remote="${cmd//\/var\/log\/mf_osupgrade.log/$state/log_$host}"
        remote="${remote//sudo /}"
        /bin/bash -c "$remote"; rc=$?
        # racebox finishes writing only after the SECOND read -- so a reader
        # that waits on the RC line does its result read (read 2) inside the
        # window; stuckbox never finishes.
        n=0; [ -e "$state/reads_$host" ] && n=$(cat "$state/reads_$host")
        n=$((n+1)); echo "$n" > "$state/reads_$host"
        if [ "$host" = racebox ] && [ "$n" -ge 2 ] && ! grep -q MF_UPGRADE_END "$state/log_$host"; then
          printf 'MF_HOLD_AFTER=meshtasticd \nMF_REBOOT_REQUIRED=no\nMF_KERNEL_RUNNING=k\nMF_UPGRADE_END=y\n' \
            >> "$state/log_$host"
        fi
        exit $rc ;;
    esac ;;&
  *"grep -q MF_UPGRADE_END"*)
    # the waiter's poll (it waits on the LAST marker -- see racebox above)
    # refusedbox: a PRIOR run's log is still on disk — never cleared,
    # because this run never launched there.
    [ "$host" = refusedbox ] && exit 0
    [ "$host" = goodbox ] && [ -e "$state/launched_$host" ] && exit 0
    exit 1 ;;
  *"grep -E"*)
    printf 'MF_UPGRADE_RC=0\nMF_HOLD_AFTER=meshtasticd \n'; exit 0 ;;
esac
exit 0
"""


@pytest.fixture
def stubbed(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in (("ssh", SSH_STUB), ("sleep", "#!/bin/bash\nexit 0\n")):
        p = bindir / name
        p.write_text(body)
        p.chmod(p.stat().st_mode | stat.S_IEXEC)
    state = tmp_path / "state"
    state.mkdir()

    def run(*boxes, deadline="2", mode="upgrade"):
        env = dict(os.environ,
                   PATH=f"{bindir}:{os.environ['PATH']}",
                   STUB_STATE=str(state),
                   MF_UPGRADE_DEADLINE_S=deadline,
                   MF_REBOOT_POLLS="4")
        try:
            return subprocess.run(["bash", str(SCRIPT), mode, *boxes],
                                  capture_output=True, text=True, env=env,
                                  timeout=30)
        except subprocess.TimeoutExpired:
            pytest.fail("the upgrade wait never returned — no deadline")
    return run


def test_a_refused_box_is_never_waited_on_or_reported(stubbed):
    r = stubbed("refusedbox", "goodbox")
    assert "refusedbox: REFUSING" in r.stdout
    # A stale MF_UPGRADE_RC from an earlier run must not be read as ours.
    assert "refusedbox: MF_UPGRADE_RC" not in r.stdout, r.stdout
    assert "goodbox: MF_UPGRADE_RC=0" in r.stdout, r.stdout
    assert r.returncode == 1, "a refusal is not a clean run"


def test_a_box_that_never_finishes_ends_as_unknown_not_a_hang(stubbed):
    r = stubbed("hangbox", deadline="1")
    assert "hangbox" in r.stdout and "UNKNOWN" in r.stdout, r.stdout
    assert "hangbox: MF_UPGRADE_RC" not in r.stdout
    assert r.returncode == 1


def test_the_clean_path_still_exits_zero(stubbed):
    r = stubbed("goodbox")
    assert "goodbox: MF_UPGRADE_RC=0" in r.stdout, r.stdout
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)


def test_a_failed_simulation_is_refused_not_read_as_zero_removals(stubbed):
    # review 2026-09-22 residual (5): an empty sim file grep-counts 0 Remv,
    # and the detached run would then remove whatever it liked.
    r = stubbed("simfailbox")
    assert "simfailbox: REFUSING" in r.stdout and "simulation" in r.stdout, r.stdout
    assert "simfailbox: launching" not in r.stdout
    assert r.returncode == 1


# reboot — 2026-10-25 fleet OS roll. /var/run/reboot-required was absent on
# all 10 boxes after 71-121 upgrades incl. firmware (on Pi OS it is written by
# unattended-upgrades, kernel-only), so the old gate skipped every one.
def test_reboot_does_not_need_the_reboot_required_marker(stubbed):
    r = stubbed("nomarkerbox", mode="reboot")
    assert "SKIP" not in r.stdout, r.stdout
    assert "RECOVERED" in r.stdout, r.stdout
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)


def test_a_service_that_did_not_come_back_is_named(stubbed):
    # lehua 10-25: wayvnc was running (runtime-only start), disabled at boot.
    r = stubbed("lostsvcbox", mode="reboot")
    assert "NOT RECOVERED" in r.stdout and "wayvnc.service" in r.stdout, r.stdout
    assert "colord" not in r.stdout.split("NOT RECOVERED", 1)[1]
    assert r.returncode == 1


def test_rns_owned_by_a_squatter_is_not_recovered(stubbed):
    # #69: the @rns socket present is not the socket owned by rnsd.
    r = stubbed("squatbox", mode="reboot")
    assert "NOT RECOVERED" in r.stdout and "python3" in r.stdout, r.stdout
    assert r.returncode == 1


def test_a_failed_service_snapshot_never_reads_recovered(stubbed):
    # review 2026-10-25 (Fable), CONFIRMED: empty pre == empty post read as
    # RECOVERED, and the empty set also switched the rnsd check off.
    r = stubbed("blindbox", mode="reboot")
    assert "RECOVERED" not in r.stdout.replace("NOT RECOVERED", ""), r.stdout
    assert "UNKNOWN" in r.stdout, r.stdout
    assert r.returncode == 1


def test_a_half_failed_snapshot_is_unknown_not_recovered(stubbed):
    # review of e37da0ca (Fable), CONFIRMED: the system leg failing while the
    # user leg answered left a non-empty set, read RECOVERED, rnsd unchecked.
    r = stubbed("halfbox", mode="reboot")
    assert "RECOVERED" not in r.stdout.replace("NOT RECOVERED", ""), r.stdout
    assert "UNKNOWN" in r.stdout and r.returncode == 1, r.stdout


def test_a_sudo_refusal_is_unobservable_not_a_squatter(stubbed):
    # the #69 hint says restart rnsd -- the race trigger -- so a refusal
    # that only blinded THIS script must never wear it.
    r = stubbed("nosudobox", mode="reboot")
    assert "UNOBSERVABLE" in r.stdout and "(#69)" not in r.stdout, r.stdout
    assert r.returncode == 1


# polkit — 2026-12-03 fleet OS roll: kiai read NOT RECOVERED because
# polkit.service (static, D-Bus activated) was active before the reboot and
# not after. Its pre-reboot state only says whether something had asked.
# The snapshot ignores it; a pkaction call proves it ACTIVATES (the pkexec
# desktop launcher depends on it), so a dead polkit still fails the box.
def test_polkit_not_yet_activated_is_not_a_lost_service(stubbed):
    r = stubbed("goodbox", mode="reboot")
    assert "NOT RECOVERED" not in r.stdout, r.stdout
    assert "polkit: activates (pkaction rc 0)" in r.stdout, r.stdout
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)


def test_polkit_that_will_not_activate_fails_the_box(stubbed):
    r = stubbed("deadpolkitbox", mode="reboot")
    assert "NOT RECOVERED" in r.stdout and "did NOT activate" in r.stdout, r.stdout
    assert r.returncode == 1


def test_a_box_without_polkit_says_so_and_passes(stubbed):
    r = stubbed("nopolkitbox", mode="reboot")
    assert "polkit: not installed" in r.stdout, r.stdout
    assert r.returncode == 0, (r.returncode, r.stdout)


def test_an_unanswered_polkit_check_is_unknown_not_a_pass(stubbed):
    r = stubbed("blindpolkitbox", mode="reboot")
    assert "polkit: UNKNOWN" in r.stdout, r.stdout
    assert r.returncode == 1


# review 12-03 r1 folds
def test_polkit_running_before_and_gone_after_is_not_not_installed(stubbed):
    # SNAP_NOISE hides polkit from the comparison, so without the raw
    # pre-reboot state an upgrade that removed polkitd read "not installed".
    r = stubbed("vanishedpolkitbox", mode="reboot")
    assert "NOT RECOVERED" in r.stdout and "polkit: GONE" in r.stdout, r.stdout
    assert "not installed" not in r.stdout
    assert r.returncode == 1


def test_the_launcher_box_checks_its_own_action_and_pkexec(stubbed):
    r = stubbed("launcherbox", mode="reboot")
    assert "org.meshforge.run resolves, pkexec present" in r.stdout, r.stdout
    assert r.returncode == 0, (r.returncode, r.stdout)
    for box in ("nopkexecbox", "nopolicybox"):
        r = stubbed(box, mode="reboot")
        assert "NOT RECOVERED" in r.stdout and "launcher BROKEN" in r.stdout, (box, r.stdout)
        assert r.returncode == 1, box


def test_profile_noise_on_ssh_does_not_fail_a_healthy_box(stubbed):
    r = stubbed("noisypolkitbox", mode="reboot")
    assert "polkit: activates" in r.stdout and r.returncode == 0, r.stdout


def test_a_slow_polkit_activation_is_retried(stubbed):
    r = stubbed("slowpolkitbox", mode="reboot")
    assert "polkit: activates" in r.stdout and r.returncode == 0, r.stdout


# review 12-03 r2 folds
def test_an_unobserved_pre_reboot_state_is_unknown_not_not_installed(stubbed):
    r = stubbed("blindbeforebox", mode="reboot")
    assert "polkit: UNKNOWN" in r.stdout and "not observed" in r.stdout, r.stdout
    assert "not installed" not in r.stdout
    assert r.returncode == 1


def test_profile_noise_around_the_pre_reboot_state_is_still_read(stubbed):
    r = stubbed("noisybeforebox", mode="reboot")
    assert "polkit: GONE" in r.stdout and r.returncode == 1, r.stdout


def test_a_polkitd_that_never_answers_is_not_called_a_broken_launcher(stubbed):
    r = stubbed("hungpolkitbox", mode="reboot")
    assert "no answer from polkitd" in r.stdout, r.stdout
    assert "launcher BROKEN" not in r.stdout
    assert r.returncode == 1


def test_a_recovered_box_failing_elsewhere_still_prints_its_polkit_line(stubbed):
    r = stubbed("squatbox", mode="reboot")
    assert "NOT RECOVERED" in r.stdout and "polkit: activates" in r.stdout, r.stdout


def test_a_log_read_between_the_rc_and_hold_lines_is_not_a_hold_change(stubbed):
    # lehua 12-11 (Zero 2W): the waiter saw MF_UPGRADE_RC, read the log
    # before `apt-mark showhold` had written MF_HOLD_AFTER, and cried
    # "HOLD CHANGED ... now ''" while the hold was intact on the box.
    r = stubbed("racebox", deadline="5")
    assert "HOLD CHANGED" not in r.stdout, r.stdout
    assert "MF_HOLD_AFTER=meshtasticd" in r.stdout, r.stdout
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)


def test_a_log_that_never_reaches_its_end_marker_is_unknown(stubbed):
    # The RC line alone is not a finished run: the hold verdict needs the
    # lines after it. Never finishing = UNKNOWN, never a hold verdict.
    r = stubbed("stuckbox", deadline="1")
    assert "stuckbox" in r.stdout and "UNKNOWN" in r.stdout, r.stdout
    assert "HOLD CHANGED" not in r.stdout, r.stdout
    assert r.returncode == 1
