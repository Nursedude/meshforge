"""utils.radio_account: the radio off root, and back, without losing the node.

A whole simulated box: real folders under tmp_path, a stand-in systemctl. The
"radio" runs as the user its drop-in names, logs what it loaded and writes its
live files, as the real one does. At EVERY command and EVERY sync the box checks
what a power cut there would leave (``boots_right``).
"""
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from utils import radio_account as ra  # noqa: E402

KEY = b"\x01\x02SECRET-KEY-BYTES\x03"
OURS = "!0badf00d"
HOLD = "[Service]\n# ExecStartPre=-/not/this\nExecStartPre=-/opt/x/wait_for_ntp_sync.sh 60\n"


def device(node=OURS, extra=b""):
    """DeviceState: my_node (2), owner (3) {id (1), long_name (2)}, a message (5)."""
    owner = b"\x0a" + bytes([len(node)]) + node.encode() + b"\x12\x02hi"
    return b"\x12\x02\x08\x05\x1a" + bytes([len(owner)]) + owner + (
        b"\x2a" + bytes([len(extra)]) + extra if extra else b"")


@pytest.fixture
def box(tmp_path, monkeypatch):
    class Box:
        root_data = tmp_path / "root" / ".portduino" / "default"
        home = tmp_path / "var" / "lib" / "meshtasticd"
        target = home / ".portduino" / "default"
        dropins = tmp_path / "etc" / "meshtasticd.service.d"
        backups = tmp_path / "backups"
        running, crashes = True, 0
        needs = (("/dev/bus/usb/001/003", True), ("/dev/pts/0", True))
        ports = (4403, 9443)
        as_user = {}            # what differs once it is not root
        on_start = None         # called after each non-root start
        fail = {}               # {command prefix: rc or exception}, each once
        cannot_open, config_check, steps = (), (0, ""), HOLD
        dirty = False           # something written since the last sync
        checked = 0

        def __init__(self):
            self.calls, self.said, self.owner, self.log = [], [], {}, []

        def user(self):
            return ra.USER if ra.DROPIN.exists() else "root"

        def data(self):
            fixed = (self.dropins / "50-exec.conf").exists()        # --fsdir=
            return self.target if fixed or self.user() != "root" else self.root_data

        def make(self, folder, node=OURS):
            (folder / "prefs").mkdir(parents=True)
            for name, body in {"device": device(node), "config": b"lora" + KEY,
                               "module": b"mod", "nodes": b"heard 1"}.items():
                (folder / "prefs" / f"{name}.proto").write_bytes(body)

        def shape(self, name):
            if name == "in place":                  # kiai
                (self.dropins / "50-exec.conf").write_text("--fsdir")
                self.make(self.target)
            else:
                self.make(self.root_data)
                if name == "older target":
                    self.make(self.target, "!deadbeef")

        def tree(self):
            """Every file outside the backups; the heard list grows, so not that."""
            return {str(p.relative_to(tmp_path)): p.read_bytes() for p in sorted(tmp_path.rglob("*"))
                    if p.is_file() and self.backups not in p.parents and p.name not in ("nodes.proto", "lock")}

        def boots_right(self):
            """A power cut NOW: does the next boot start as our node, whole?"""
            if self.guard:
                self.checked += 1
                assert ra.node_id(self.data()) == OURS, "a power cut here loses the node"
                assert (self.data() / "prefs" / "config.proto").read_bytes().startswith(b"lora"), \
                    "a power cut here loses the settings"
        guard = False

        def run(self, cmd, timeout=60):
            self.boots_right()
            assert not (self.dirty and cmd[:2] == ["systemctl", "start"]), "started on unsynced files"
            self.calls.append(cmd)
            for prefix, how in list(self.fail.items()):
                if " ".join(cmd).startswith(prefix):
                    del self.fail[prefix]
                    if isinstance(how, BaseException):
                        raise how
                    if callable(how):
                        how()
                    else:
                        return how, "planted"
            if cmd[:2] == ["systemctl", "stop"]:
                self.running = False
            elif cmd[:2] == ["systemctl", "start"]:
                self.start()
            elif cmd[:2] == ["systemctl", "show"]:
                return 0, {"NRestarts": str(self.crashes), "InvocationID": "abc"}[cmd[3]]
            elif cmd[:2] == ["systemctl", "cat"]:
                return 0, "ExecStartPre=/gone\nExecStartPre=\n" + self.steps
            elif cmd[0] == "cp":
                shutil.copytree(cmd[3], cmd[4])
                self.dirty = True
            elif cmd[0] == "chown":
                self.owner[cmd[4]] = cmd[3]
            elif cmd[0] == "runuser":
                return self.config_check if cmd[4] == "find" else (int(cmd[6] in self.cannot_open), "")
            elif cmd[0] == "journalctl":
                return 0, "\n".join(self.log)
            return 0, ""

        def start(self):
            self.running, at = True, self.data()
            nodes = at / "prefs" / "nodes.proto"
            if nodes.exists():
                nodes.write_bytes(nodes.read_bytes() + b"+1")
            self.log = [f"Portduino is starting, VFS root at {at}", "INFO | init success"] + [
                f"INFO | Loaded /prefs/{p.name} successfully" for p in (at / "prefs").glob("*.proto")]
            if self.on_start and self.user() != "root":
                self.on_start(self)

        def measure(self):
            if not self.running:
                raise ra.Refused("the radio is not running")
            r = ra.Radio(self.user(), self.data(), self.needs, self.ports)
            return r._replace(**self.as_user) if r.user != "root" else r

    b = Box()
    b.dropins.mkdir(parents=True)
    b.home.mkdir(parents=True)
    (b.dropins / "20-wait-for-ntp-sync.conf").write_text(HOLD)
    for name, value in dict(ROOT_DATA=b.root_data, DROPIN=b.dropins / "70-own-user.conf",
                            BACKUPS=b.backups, LOCK=tmp_path / "lock", START_WAIT_S=0.05,
                            SETTLE_S=0, _run=b.run, measure=b.measure).items():
        monkeypatch.setattr(ra, name, value)
    # its own clock, not time.sleep itself: that is every thread's, and a waiting
    # one left by another test then spins and starves this one (CI 51900455249)
    monkeypatch.setattr(ra, "time", SimpleNamespace(
        monotonic=time.monotonic, strftime=time.strftime, sleep=lambda s: None))
    monkeypatch.setattr(ra.os, "geteuid", lambda: 0)

    def sync():
        b.dirty = False
        b.boots_right()

    def synced(real):
        def move(src, dst, **k):        # a rename must never reach the disk before what it names
            assert not b.dirty, f"{src} renamed before its bytes were synced"
            return real(src, dst, **k)
        return move
    write = Path.write_text

    def write_text(self, *a, **k):
        if b.guard and self.name.endswith(".tmp"):
            b.dirty = True
        return write(self, *a, **k)
    monkeypatch.setattr(Path, "write_text", write_text)
    monkeypatch.setattr(ra.os, "sync", sync)
    monkeypatch.setattr(ra.os, "rename", synced(os.rename))
    monkeypatch.setattr(ra.os, "replace", synced(os.replace))
    monkeypatch.setattr(ra.pwd, "getpwnam", lambda n: SimpleNamespace(pw_dir=str(b.home)))
    old = {s: signal.getsignal(s) for s in ra._SIGNALS}
    yield b
    assert {s: signal.getsignal(s) for s in ra._SIGNALS} == old     # handed back


def _keep(box):
    k, = [p for p in box.backups.iterdir() if p.is_dir()]
    return k


SHAPES = ["moves", "older target", "in place"]


# --- it works ----------------------------------------------------------------

@pytest.mark.parametrize("shape", SHAPES)
def test_the_same_node_runs_as_its_own_user(box, shape):
    box.shape(shape)
    settings, box.guard = ra.settings_of(box.data()), True
    keep = ra.apply(box.said.append)
    assert box.checked > 12
    assert box.running and box.user() == ra.USER and box.data() == box.target
    assert ra.node_id(box.target) == OURS and ra.settings_of(box.target) == settings
    assert box.owner == {str(box.target.parent): "meshtasticd:meshtasticd"}
    assert not box.root_data.exists()                           # one identity, not two
    assert ra.settings_of(keep / "data") == settings
    assert keep.stat().st_mode & 0o777 == 0o700                 # it holds the node's keys
    assert not (box.backups / ra.OPEN).exists()
    assert bool(list(keep.glob("older-target-*/default"))) == (shape == "older target")


def test_one_file_makes_the_switch_and_no_other_is_touched(box):
    box.shape("moves")
    (box.dropins / "55-restart.conf").write_text("Restart=always")
    before = {p.name: p.read_bytes() for p in box.dropins.iterdir()}
    ra.apply(box.said.append)
    after = {p.name: p.read_bytes() for p in box.dropins.iterdir()}
    own = after.pop("70-own-user.conf").decode()
    assert after == before
    assert ("[Service]\nUser=meshtasticd\nGroup=meshtasticd\nAmbientCapabilities=CAP_NET_BIND_SERVICE\n"
            "ExecStartPre=\nExecStartPre=-+/opt/x/wait_for_ntp_sync.sh 60\n") in own


@pytest.mark.parametrize("hold", [HOLD, HOLD.replace("=-/opt", "=-+/opt"), ""])
@pytest.mark.parametrize("step", ["ExecStartPre=/usr/bin/other", "ExecStartPre=-/usr/bin/other",
                                  "ExecStartPost=/usr/bin/other", "ExecStop=/usr/bin/other",
                                  "ExecStopPost=/usr/bin/other", "ExecCondition=/usr/bin/other"])
def test_a_step_that_may_need_root_is_refused(box, hold, step):
    box.shape("moves")
    box.steps = hold + step + "\n"
    with pytest.raises(ra.Refused, match="whether they can without: -?/usr/bin/other"):
        ra.apply(box.said.append)
    assert box.running and box.user() == "root"


def test_steps_that_keep_root_stay_in_their_order(box):
    box.shape("moves")
    box.steps = "ExecStartPre=+/first\n" + HOLD + "ExecStartPre=+/last\nExecStopPost=+/after\n"
    ra.apply(box.said.append)
    assert ra.DROPIN.read_text().endswith(
        "ExecStartPre=\nExecStartPre=+/first\nExecStartPre=-+/opt/x/wait_for_ntp_sync.sh 60\nExecStartPre=+/last\n")


# --- every way it can go wrong ends as root, the same node, running ----------

def _new_node(b): (b.data() / "prefs" / "device.proto").write_bytes(device("!11111111"))
def _lost_settings(b): (b.data() / "prefs" / "config.proto").write_bytes(b"lora defaults")
def _reads_elsewhere(b): b.log[0] = "Portduino is starting, VFS root at /somewhere/new"
def _did_not_load(b): b.log = [ln for ln in b.log if "config" not in ln]
def _no_chip(b): b.log.remove("INFO | init success")
def _crash(b): b.crashes = 1
def _denied(b): b.log.append("ERROR | open failed: Permission denied")


def two_signals():
    """TERM and HUP pending together, as systemd ends a session.

    Sent to THIS thread, not the process: a thread an earlier test left behind took
    them there, the handler raised before the unblock, and every later child of this
    pytest was born with TERM and HUP blocked (2026-12-28: test_run_suite, 3 failures).
    """
    both = {signal.SIGTERM, signal.SIGHUP}
    signal.pthread_sigmask(signal.SIG_BLOCK, both)
    try:
        for s in both:
            signal.pthread_kill(threading.get_ident(), s)
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, both)


FAILS = {
    "stop": dict(fail={"systemctl stop": 1}), "backup copy": dict(fail={"cp": 1}),
    "chown": dict(fail={"chown": 1}), "reload": dict(fail={"systemctl daemon-reload": 1}),
    "start": dict(fail={"systemctl start": 1}),
    "ctrl-c": dict(fail={"systemctl start": KeyboardInterrupt()}),
    "signal in the copy": dict(fail={"cp": lambda: os.kill(os.getpid(), signal.SIGHUP)}),
    "session ends": dict(fail={"systemctl start": lambda: two_signals()}),
    "signal in the start": dict(fail={"systemctl start": lambda: os.kill(os.getpid(), signal.SIGTERM)}),
    "new node": dict(on_start=_new_node), "settings lost": dict(on_start=_lost_settings),
    "reads elsewhere": dict(on_start=_reads_elsewhere), "did not load": dict(on_start=_did_not_load),
    "chip not opened": dict(on_start=_no_chip), "denied": dict(on_start=_denied),
    "no web port": dict(as_user=dict(ports=(4403,))),
    "no radio": dict(as_user=dict(needs=(("/dev/pts/0", True),))),
    "still root": dict(as_user=dict(user="root")),
}


# "session ends": Python reports the second pending signal as ignored; it is meant to be
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("how", FAILS)
def test_a_failure_puts_the_radio_back(box, how, shape):
    box.shape(shape)
    before = box.tree()
    for k, v in FAILS[how].items():
        setattr(box, k, dict(v) if k == "fail" else v)
    box.guard = how != "new node"                               # that one damages it on purpose
    with pytest.raises(ra.Failed, match="It runs as root again, the same node"):
        ra.apply(box.said.append)
    assert box.running and box.user() == "root" and box.tree() == before
    assert ra.node_id(box.data()) == OURS and not (box.backups / ra.OPEN).exists()
    assert str(ra.USER) not in box.owner.get(str(box.root_data), "")
    assert not [p for p in box.home.rglob("*") if ".part" in p.name or ".old" in p.name]
    if how == "new node" and shape == "in place":               # what it made is kept, to look at
        odd, = _keep(box).glob("rejected-*/*")
        assert ra.node_id(odd) == "!11111111"
    if how == "new node" and shape != "in place":
        odd, = _keep(box).glob("tried-*/*")
        assert ra.node_id(odd) == "!11111111"


def test_two_signals_never_leaves_them_blocked(monkeypatch):
    """The handler can raise at the first signal; the race itself is about 1 in 2,000."""
    def raises(*_):
        raise InterruptedError
    monkeypatch.setattr(signal, "pthread_kill", raises)
    monkeypatch.setattr(os, "kill", raises)
    try:
        with pytest.raises(InterruptedError):
            two_signals()
        assert not signal.pthread_sigmask(signal.SIG_BLOCK, ()) & {signal.SIGTERM, signal.SIGHUP}
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGHUP})


def test_a_crash_loop_is_a_failure(box):
    box.shape("moves")

    def once(b):
        b.crashes = 1
    box.on_start = once
    real = box.start

    def start():
        box.crashes = 0
        real()
    box.start = start
    with pytest.raises(ra.Failed, match="crashed and was started again"):
        ra.apply(box.said.append)
    assert box.running and box.user() == "root"


@pytest.mark.parametrize("nth", [1, 2])
def test_a_half_copy_is_never_taken_for_the_data(box, nth):
    """A full disk. nth 1 = the backup, 2 = the working copy: the way back must
    not restore FROM a half backup."""
    box.shape("moves")
    before, real, seen = box.tree(), box.run, []

    def run(cmd, timeout=60):
        out = real(cmd, timeout)
        if cmd[0] == "cp":
            seen.append(cmd)
            if len(seen) == nth:
                (Path(cmd[4]) / "prefs" / "config.proto").write_bytes(b"lo")
        return out
    ra._run, box.guard = run, True
    with pytest.raises(ra.Failed, match="is not identical to"):
        ra.apply(box.said.append)
    assert box.running and box.tree() == before     # no half copy left in the user's home
    ra._run, box.guard = real, False
    ra.apply(box.said.append)
    assert box.user() == ra.USER


def test_when_the_way_back_fails_too_it_says_so(box):
    box.shape("moves")
    real = box.run
    ra._run = lambda cmd, timeout=60: (1, "x") if cmd[:2] == ["systemctl", "start"] else real(cmd)
    with pytest.raises(ra.Failed, match="AND the way back failed") as e:
        ra.apply(box.said.append)
    keep = ra._unfinished()
    assert str(keep) in str(e.value)
    ra._run = real                              # the next run knows, and undo mends it
    with pytest.raises(ra.Refused, match="cut off. Put it back first"):
        ra.apply(box.said.append)
    ra.undo(keep, box.said.append)
    assert box.running and box.user() == "root" and ra._unfinished() is None


# --- killed outright (power, SIGKILL): the next run puts it right ------------

@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("at", ["cp", "chown", "systemctl daemon-reload", "systemctl start"])
def test_a_killed_run_is_seen_and_put_right(box, tmp_path, at, shape):
    box.shape(shape)
    before = box.tree()

    class Killed(BaseException):
        pass

    def die():
        raise Killed
    box.fail = {at: die}
    real, ra._put_back = ra._put_back, lambda *a: die()         # nothing runs after a kill
    try:
        with pytest.raises(ra.Failed):
            ra.apply(box.said.append)
    finally:
        ra._put_back = real
    keep = ra._unfinished()
    with pytest.raises(ra.Refused, match=str(keep)):
        ra.apply(box.said.append)
    box.guard = True
    ra.undo(keep, box.said.append)
    after = {k: v for k, v in box.tree().items() if ".part" not in k}
    assert box.running and box.user() == "root" and ra.node_id(box.data()) == OURS
    assert after == {k: v for k, v in before.items() if shape != "older target" or "var/lib" not in k}


@pytest.mark.parametrize("changed", [False, True])
def test_a_cut_off_run_that_worked_on_says_which_settings_it_took(box, changed):
    """Fable r2: it took the original and said "settings as they are now"."""
    box.shape("moves")
    real, ra._finished = ra._finished, lambda: 1 / 0            # the power goes right here
    back, ra._put_back = ra._put_back, lambda *a: 1 / 0
    aside, ra._aside = ra._aside, lambda *a: None
    try:
        with pytest.raises(ra.Failed):
            ra.apply(box.said.append)
    finally:
        ra._finished, ra._put_back, ra._aside = real, back, aside
    assert box.user() == ra.USER and box.root_data.exists()     # it boots and works
    if changed:
        (box.target / "prefs" / "config.proto").write_bytes(b"lora rotated key")
    keep = ra._unfinished()
    ra.undo(keep, box.said.append)
    assert ("ORIGINAL settings" in box.said[-1] and "config.proto" in box.said[-1]) is changed
    assert ("as they are now" in box.said[-1]) is not changed
    other, = keep.glob("was-own-user-*/*")
    assert ra.settings_of(other).keys() == ra.settings_of(box.root_data).keys()


def test_two_runs_at_once(box):
    box.shape("moves")

    def second():
        with pytest.raises(ra.Refused, match="another run"):
            ra.apply(box.said.append)
    box.fail = {"systemctl stop": second}
    ra.apply(box.said.append)
    assert box.user() == ra.USER


# --- undo, later -------------------------------------------------------------

@pytest.mark.parametrize("shape", SHAPES)
def test_undo_keeps_what_changed_since(box, shape):
    box.shape(shape)
    keep = ra.apply(box.said.append)
    (box.target / "prefs" / "nodes.proto").write_bytes(b"heard 500")
    (box.target / "prefs" / "config.proto").write_bytes(b"lora rotated key")
    box.guard = True
    ra.undo(keep, box.said.append)
    assert box.running and box.user() == "root"
    prefs = box.data() / "prefs"
    assert prefs.joinpath("config.proto").read_bytes() == b"lora rotated key"
    assert prefs.joinpath("nodes.proto").read_bytes().startswith(b"heard 500")
    if shape != "in place":
        assert box.owner[str(box.root_data)] == "root:root" and not box.target.exists()
        kept, = keep.glob("was-own-user-*/*")                   # never deleted
        assert (kept / "prefs" / "config.proto").read_bytes() == b"lora rotated key"
        old, = keep.glob("old-root-data-*/*")
        assert (old / "prefs" / "config.proto").read_bytes() == b"lora" + KEY
    ra.undo(keep, box.said.append)                              # twice: the same
    assert box.running and box.user() == "root"


def test_undo_of_another_node_or_a_wrong_folder_changes_nothing(box, tmp_path):
    box.shape("moves")
    keep = ra.apply(box.said.append)
    calls = len(box.calls)
    with pytest.raises(ra.Refused, match="not a backup of this tool"):
        ra.undo(tmp_path, box.said.append)
    _new_node(box)
    with pytest.raises(ra.Refused, match="but this backup is of !0badf00d"):
        ra.undo(keep, box.said.append)
    assert box.running and len(box.calls) == calls


@pytest.mark.parametrize("step", ["cp", "chown"])
def test_an_undo_that_fails_midway_leaves_the_switched_radio_running(box, step):
    box.shape("moves")
    keep = ra.apply(box.said.append)
    box.fail, box.guard = {step: 1}, True
    with pytest.raises(ra.Failed, match="still switched and running"):
        ra.undo(keep, box.said.append)
    assert box.running and box.user() == ra.USER and ra.node_id(box.data()) == OURS
    ra.undo(keep, box.said.append)
    assert box.running and box.user() == "root"


def test_a_signal_while_putting_back_or_finishing_is_ignored(box):
    box.shape("moves")
    hup = lambda: os.kill(os.getpid(), signal.SIGHUP)           # noqa: E731
    box.fail = {"chown": 1, "systemctl start": hup}             # the start of the way back
    with pytest.raises(ra.Failed, match="It runs as root again"):
        ra.apply(box.said.append)
    assert box.running
    real, ra._aside = ra._aside, lambda *a: (hup(), real(*a))   # after the proof
    try:
        keep = ra.apply(box.said.append)
    finally:
        ra._aside = real
    assert box.user() == ra.USER and not box.root_data.exists()
    box.fail = {"systemctl stop": hup}
    ra.undo(keep, box.said.append)
    assert box.running and box.user() == "root"


def test_a_signal_before_anything_changed_says_so(box, capsys):
    box.shape("moves")
    box.fail = {"systemctl cat": lambda: os.kill(os.getpid(), signal.SIGTERM)}
    assert ra.main(["apply"]) == 2
    assert "Nothing changed: SIGTERM" in capsys.readouterr().err and box.running


def test_one_unanswered_question_does_not_fail_a_good_switch(box):
    box.shape("moves")
    first = []

    def later(b):
        if not first:
            first.append(1)
            b.fail = {"journalctl": 1, "systemctl show": 1}
    box.on_start = later
    ra.apply(box.said.append)
    assert box.user() == ra.USER and not box.fail


def test_proof_has_to_last(box):
    """Up at the first look, gone at the second."""
    box.shape("moves")
    real, looks = box.measure, []

    def measure():
        out = real()
        if out.user != "root":
            looks.append(1)
            if len(looks) > 1:
                return out._replace(ports=())
        return out
    ra.measure = measure
    with pytest.raises(ra.Failed, match="not open: port 4403"):
        ra.apply(box.said.append)


def test_the_way_back_is_proven_too(box):
    """Up as root again, but listening on nothing: that is not "back"."""
    box.shape("moves")
    box.fail = {"chown": lambda: setattr(box, "ports", ()) or 1 / 0}
    with pytest.raises(ra.Failed, match="AND the way back failed: not proven .* port 4403"):
        ra.apply(box.said.append)


def test_data_that_turns_into_another_node_at_the_stop_is_never_switched(box):
    box.shape("moves")
    box.fail = {"systemctl stop": lambda: _new_node(box)}
    with pytest.raises(ra.Failed) as e:
        ra.apply(box.said.append)
    assert "another node than before it stopped" in str(e.value)
    assert "the way back failed: it came back as !11111111" in str(e.value)
    assert box.user() == "root" and box.running


def test_undo_of_an_older_backup_while_another_run_is_cut_off(box):
    box.shape("moves")
    keep = ra.apply(box.said.append)
    other = box.backups / "other"
    (box.backups / ra.OPEN).write_text(str(other))
    with pytest.raises(ra.Refused, match=f"Put that one back first: undo {other}"):
        ra.undo(keep, box.said.append)
    assert box.running and box.user() == ra.USER


def test_the_backup_can_be_named_from_where_you_stand(box, monkeypatch):
    box.shape("moves")
    real = ra._put_back
    ra._put_back = lambda *a: 1 / 0
    box.fail = {"systemctl start": 1}
    try:
        with pytest.raises(ra.Failed):
            ra.apply(box.said.append)
    finally:
        ra._put_back = real
    monkeypatch.chdir(box.backups)
    ra.undo(Path(ra._unfinished().name), box.said.append)
    assert box.running and ra._unfinished() is None


def test_an_undo_that_cannot_start_is_a_failure_never_nothing_changed(box, capsys):
    box.shape("moves")
    keep = ra.apply(box.said.append)
    box.fail = {"systemctl start": 1}
    assert ra.main(["undo", str(keep)]) == 1
    assert "FAILED" in capsys.readouterr().err


def test_after_a_kill_the_original_is_trusted_never_the_unproven_copy(box):
    """The first start as its own user damaged the copy; then the power went."""
    box.shape("moves")
    before = box.tree()
    box.on_start = _new_node
    real, ra._put_back = ra._put_back, lambda *a: 1 / 0
    try:
        with pytest.raises(ra.Failed):
            ra.apply(box.said.append)
    finally:
        ra._put_back = real
    ra.undo(ra._unfinished(), box.said.append)
    assert box.user() == "root" and box.tree() == before


def test_an_undo_stopped_by_bad_data_is_a_failure_and_says_where(box, capsys):
    """A refusal AFTER the stop must never read "Nothing changed"."""
    box.shape("moves")
    keep = ra.apply(box.said.append)
    box.fail = {"systemctl stop": lambda: (box.target / "prefs" / "x").symlink_to("/etc/hostname")}
    assert ra.main(["undo", str(keep)]) == 1
    err = capsys.readouterr().err
    assert "FAILED" in err and str(keep) in err and "Nothing changed" not in err


def test_an_undo_is_done_only_when_the_radio_is_up(box):
    box.shape("moves")
    keep = ra.apply(box.said.append)
    box.ports = ()                              # up as root, but it listens on nothing
    with pytest.raises(ra.Failed, match="not open: port 4403"):
        ra.undo(keep, box.said.append)


# --- refusals change nothing -------------------------------------------------

def _unreadable(b): b.cannot_open = ("/dev/bus/usb/001/003",)
def _stopped(b): b.running = False
def _own_user_now(b): ra.DROPIN.write_text("x"); b.make(b.target)
def _damaged(b): (b.root_data / "prefs" / "device.proto").write_bytes(b"\x00" * 40)
def _no_settings(b): [p.unlink() for p in (b.root_data / "prefs").glob("[cm]*.proto")]
def _link(b): (b.root_data / "prefs" / "x.proto").symlink_to("/etc/hostname")
def _home_link(b): (b.home / ".portduino").symlink_to("/tmp")
def _no_hardware(b): b.needs = (("/dev/pts/0", True),)
def _config(b): b.config_check = (0, "/etc/meshtasticd/ssl/private_key.pem")
def _config_error(b): b.config_check = (1, "")
def _never_loaded(b): (b.root_data / "prefs" / "ringtone.proto").write_bytes(b"x"); b.log = ["VFS root at " + str(b.root_data)]


@pytest.mark.parametrize("why,words", [
    (_unreadable, "cannot open what the radio has open: /dev/bus"), (_stopped, "not running"),
    (_own_user_now, "already runs as meshtasticd"), (_damaged, "does not say which node"),
    (_no_settings, "no settings files"), (_link, "not a plain file"), (_home_link, "is a link"),
    (_no_hardware, "no radio hardware"), (_config, "cannot read all of"),
    (_config_error, "cannot read all of"),
    (_never_loaded, "could not be proven"),
])
def test_refusals(box, why, words):
    box.shape("moves")
    why(box)
    before, was = box.tree(), box.running
    with pytest.raises(ra.Refused, match=words):
        ra.apply(box.said.append)
    assert box.tree() == before and box.running == was and not box.backups.exists()
    assert not [c for c in box.calls if c[:2] in (["systemctl", "stop"], ["systemctl", "start"])]


def test_data_in_an_unknown_place_is_refused(box, tmp_path):
    box.make(tmp_path / "usb")
    ra.measure = lambda: ra.Radio("root", tmp_path / "usb", box.needs, box.ports)
    with pytest.raises(ra.Refused, match="does not know how to move"):
        ra.apply(box.said.append)


def test_not_admin_and_no_account(box, monkeypatch):
    def nobody(name):
        raise KeyError(name)
    monkeypatch.setattr(ra.pwd, "getpwnam", nobody)
    with pytest.raises(ra.Refused, match="Debian package makes it"):
        ra.plan()
    monkeypatch.setattr(ra.os, "geteuid", lambda: 1000)
    for do in (ra.plan, ra.apply, lambda: ra.undo(Path("/x"))):
        with pytest.raises(ra.Refused, match="Admin mode"):
            do()


# --- what is read, and what is said ------------------------------------------

def test_a_message_naming_another_node_does_not_confuse_the_id(tmp_path):
    (tmp_path / "prefs").mkdir()
    (tmp_path / "prefs" / "device.proto").write_bytes(device(extra=b"hello !deadbeef"))
    assert ra.node_id(tmp_path) == OURS


def test_a_text_from_the_mesh_is_not_a_denial(box):
    box.shape("moves")
    box.on_start = lambda b: b.log.append("INFO | [Router] Received text msg from=0x1, msg=permission denied")
    ra.apply(box.said.append)
    assert box.user() == ra.USER


def test_nothing_secret_is_said_or_recorded(box, capsys):
    box.shape("moves")
    assert ra.main(["check"]) == 0
    box.on_start = lambda b: b.log.append("msg=PRIVATE-TEXT")
    keep = ra.apply(box.said.append)
    out = capsys.readouterr()
    said = " ".join(box.said) + out.out + out.err + (keep / "record.json").read_text()
    assert "SECRET" not in said and "PRIVATE" not in said and OURS in said
    assert json.loads((keep / "record.json").read_text())["node"] == OURS


def test_a_lost_gps_terminal_is_said(box):
    box.shape("moves")
    box.as_user = dict(needs=(("/dev/bus/usb/001/009", True),))     # USB number changed: fine
    ra.apply(box.said.append)
    assert any("terminal open (a GPS?)" in s for s in box.said)


def test_exit_codes(box, capsys):
    box.shape("moves")
    assert ra.main(["undo"]) == 2
    box.fail = {"systemctl start": 1}
    assert ra.main(["apply"]) == 1 and "FAILED:" in capsys.readouterr().err
    assert ra.main(["apply"]) == 0


# --- the measuring half, on a real process -----------------------------------

@pytest.fixture
def daemon(tmp_path, monkeypatch):
    """A real process whose program is called meshtasticd, under a shell. A copy
    of bash: coreutils' `sleep` may be one program with many names, which does
    not run under a new one (CI, 2026-12-25)."""
    exe = tmp_path / "meshtasticd-patched"
    shutil.copy(shutil.which("bash"), exe)
    held = tmp_path / "held"
    held.write_text("x")
    p = subprocess.Popen(["bash", "-c", f"{exe} -c 'read -t 60 x' 3<>{held}; true"],
                         stdin=subprocess.PIPE)
    for _ in range(200):
        kids = Path(f"/proc/{p.pid}/task/{p.pid}/children").read_text().split()
        if kids and os.path.realpath(f"/proc/{kids[0]}/exe") == str(exe):
            break
        time.sleep(0.02)
    yield SimpleNamespace(shell=p.pid, pid=int(kids[0]), held=held)
    p.stdin.close()                         # both end by themselves
    p.wait(timeout=10)


def test_the_radio_is_found_under_its_start_script(daemon, monkeypatch, tmp_path):
    real = Path.read_text
    monkeypatch.setattr(ra, "_show", lambda prop: "/x")
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: f"{daemon.shell}\n{daemon.pid}\n"
                        if self.name == "cgroup.procs" else real(self, *a, **k))
    assert ra._daemon_pid(daemon.shell) == daemon.pid
    files, _ = ra._open_files(daemon.pid)
    assert files[str(daemon.held)] is True
    assert ra._process_user(daemon.pid) == ra.pwd.getpwuid(os.getuid()).pw_name


def test_a_service_that_is_not_the_radio_is_refused(monkeypatch):
    monkeypatch.setattr(ra, "_show", lambda prop: "")
    with pytest.raises(ra.Refused, match="no meshtasticd process"):
        ra._daemon_pid(os.getpid())


def test_our_own_listening_port_is_found():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        assert s.getsockname()[1] in ra._ports(ra._open_files(os.getpid())[1])


def test_run_never_uses_our_folder_or_our_terminal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert ra._run(["pwd"]) == (0, "/")
    assert ra._run(["cat"]) == (0, "")
    assert ra._run(["/no/such"])[0] == 127


def test_check_beside_a_working_run_does_not_call_it_cut_off(box):
    """Else the next step it names is undoing a switch that is going well."""
    box.shape("moves")
    seen = []

    def look(b):
        with pytest.raises(ra.Refused) as e:
            ra.check()
        seen.append(str(e.value))
    box.on_start = look
    ra.apply(box.said.append)
    assert seen == ["another run is working on this radio"]
    assert box.user() == ra.USER
