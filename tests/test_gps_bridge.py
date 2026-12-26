import os, select, socket, subprocess, sys, termios, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import pytest
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "gps_bridge.py"
def nmea(body):
    c = 0
    for b in body.encode(): c ^= b
    return f"${body}*{c:02X}"
GGA = nmea("GPGGA,000000,0000.00,N,00000.00,E,2,13,0.7,1.0,M,,M,,")
RMC = nmea("GPRMC,000000,A,0000.00,N,00000.00,E,0,0,010126,,,D")

class Gpsd:
    def __init__(self, port=0):
        self.s = socket.create_server(("127.0.0.1", port)); self.port = self.s.getsockname()[1]
    def accept(self):
        self.s.settimeout(12); self.c, _ = self.s.accept(); self.c.settimeout(5)
        assert b'"nmea":true' in self.c.recv(200)
    def send(self, *l): self.c.sendall(("\r\n".join(l) + "\r\n").encode())
    def got_more(self):
        return bool(select.select([self.c], [], [], 0.6)[0])
    def close(self):
        self.c.close(); self.s.close()

@pytest.fixture
def rig(tmp_path):
    g = Gpsd(); link = tmp_path / "nmea"
    p = subprocess.Popen([sys.executable, "-u", str(SCRIPT), "--link", str(link), "--port", str(g.port)], stdout=subprocess.PIPE, text=True)
    g.accept(); yield g, link, p
    p.terminate(); p.wait(timeout=5)

def rd(fd, t=1.0):
    out = b""; end = time.time() + t
    while time.time() < end:
        if select.select([fd], [], [], 0.1)[0]: out += os.read(fd, 4096)
    return out

def test_forwards_only_good_sentences(rig):
    g, link, _ = rig; fd = os.open(link, os.O_RDWR)
    g.send('{"class":"VERSION"}', GGA + "junk", GGA, nmea("GPGSV,1,1,00"), GGA[:-2] + "ZZ", GGA.replace("13", "12"), RMC)
    assert rd(fd).decode() == f"{GGA}\r\n{RMC}\r\n"; os.close(fd)

def test_it_says_which_version_is_running(rig, tmp_path):
    import hashlib
    v = next(tmp_path.rglob("version"))
    assert v.read_text().strip() == hashlib.sha256(SCRIPT.read_bytes()).hexdigest()


def test_firmware_commands_never_reach_gpsd_and_never_echo(rig):
    g, link, _ = rig; fd = os.open(link, os.O_RDWR)
    os.set_blocking(fd, False); cmd = b"$PCAS03,0,0,0,0,0,0,0,0,0,0,,,0,0*02\r\n"; sent = 0; end = time.time() + 8
    while sent < 100_000 and time.time() < end:              # far more than the PTY holds: must be drained
        try: sent += os.write(fd, cmd)
        except BlockingIOError: time.sleep(.01)
    assert sent >= 100_000
    assert not g.got_more(); assert rd(fd, .3) == b""
    g.send(GGA); assert GGA.encode() in rd(fd); os.close(fd)

def test_reopen_between_probes_survives(rig):
    g, link, p = rig
    for _ in range(4): os.close(os.open(link, os.O_RDWR))
    fd = os.open(link, os.O_RDWR); g.send(GGA); assert GGA.encode() in rd(fd); assert p.poll() is None; os.close(fd)

def test_backlog_is_dropped_not_delivered_late(rig):
    g, link, _ = rig
    old = nmea("GPGGA,111111,0000.00,N,00000.00,E,2,13,0.7,1.0,M,,M,,"); new = nmea("GPGGA,222222,0000.00,N,00000.00,E,2,13,0.7,1.0,M,,M,,")
    for _ in range(40): g.send(*[old] * 50); time.sleep(.005)
    for _ in range(3): g.send(*[new] * 60); time.sleep(.05)
    fd = os.open(link, os.O_RDWR); out = rd(fd); os.close(fd)
    assert old.encode() not in out and out.rstrip().endswith(new.encode())

def test_gpsd_restart_is_ridden_out_and_said(rig):
    g, link, p = rig; fd = os.open(link, os.O_RDWR); g.send(GGA); assert rd(fd, .5)
    port = g.port; g.close(); g2 = Gpsd(port); g2.accept(); g2.send(RMC)
    assert RMC.encode() in rd(fd); os.close(fd); g2.close(); p.terminate(); out = p.stdout.read()
    assert "WAITING" in out and "DOWN" in out and not os.path.lexists(link)


def start(tmp_path, port, *args, **env):
    link = tmp_path / "nmea"
    cmd = [sys.executable, "-u", str(SCRIPT), "--link", str(link), "--port", str(port), *args]
    return link, cmd, subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, env={**os.environ, **env})


def stop(p):
    p.terminate(); p.wait(timeout=5); return p.stdout.read()


@pytest.mark.parametrize("how,word", [("silent", "SILENT"), ("gone", "DOWN")])
def test_when_the_feed_stops_old_data_is_dropped_and_said(tmp_path, how, word):
    g = Gpsd(); link, _, p = start(tmp_path, g.port, "--quiet-s", "0.5"); g.accept(); g.send(GGA, RMC, GGA); time.sleep(.3)
    if how == "gone": g.close()
    time.sleep(2.2); fd = os.open(link, os.O_RDWR)
    assert rd(fd, .5) == b""; os.close(fd); assert f"GPS feed {word}" in stop(p)


def test_never_reached_gpsd_is_said(tmp_path):
    s = socket.create_server(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    _, _, p = start(tmp_path, port); time.sleep(1); assert "GPS feed DOWN" in stop(p)


def feed_states(out):
    return [ln.split()[2].rstrip(":") for ln in out.splitlines() if ln.startswith("GPS feed")]


def firmware_reader(link, every, halt, size=4096):
    """Reads as LinuxSerial does: VMIN=0, take what is available, sleep."""
    fd = os.open(link, os.O_RDWR | os.O_NOCTTY); a = termios.tcgetattr(fd); a[6][termios.VMIN] = 0; a[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, a)
    while not halt.is_set():
        os.read(fd, size); halt.wait(every)
    os.close(fd)


def pattern(tmp, spacing, per_s, every, secs=5.0, unread="2", size=4096):
    """Feed per_s sentences a second, spacing apart; return the journal's states."""
    tmp.mkdir(); g = Gpsd(); link, _, p = start(tmp, g.port, "--unread-s", unread); g.accept(); halt = threading.Event()
    th = threading.Thread(target=firmware_reader, args=(link, every, halt, size)) if every else None
    if th: th.start()
    end = time.time() + secs
    while time.time() < end:
        t0 = time.time()
        for _ in range(per_s): g.send(GGA); time.sleep(spacing)
        time.sleep(max(0, 1 - (time.time() - t0)))
    halt.set()
    if th: th.join()
    return feed_states(stop(p))


def test_a_reading_radio_is_up_and_an_idle_port_never_is(tmp_path):
    """Every reader speed x sentence spacing from review r2 (run side by side)."""
    cases = [(0, 1, .2), (0, 1, .02), (.07, 3, .05), (.3, 3, .2), (.07, 3, .2), (0, 3, .2), (0, 5, 1.5), (.1, 9, .2), (.15, 6, .2), (.05, 18, .2)]
    with ThreadPoolExecutor(14) as ex:
        reading = [ex.submit(pattern, tmp_path / str(i), *c) for i, c in enumerate(cases)]
        idle = [ex.submit(pattern, tmp_path / "i1", 0, 3, None), ex.submit(pattern, tmp_path / "i2", .07, 3, None),
                ex.submit(pattern, tmp_path / "i3", .03, 30, None), ex.submit(pattern, tmp_path / "i4", 0, 60, None)]   # past the 1 KB flush
        for c, f in zip(cases, reading):
            assert f.result() in (["UP"], ["WAITING", "UP"]), c
        for f in idle:
            assert f.result() == ["WAITING", "UNREAD"]


def test_a_radio_that_stops_reading_is_said(tmp_path):
    g = Gpsd(); link, _, p = start(tmp_path, g.port, "--unread-s", "1.5"); g.accept(); halt = threading.Event()
    th = threading.Thread(target=firmware_reader, args=(link, .1, halt)); th.start()
    for i in range(24):
        if i == 10: halt.set()
        g.send(GGA); time.sleep(.15)
    th.join(); s = feed_states(stop(p)); assert s[-2:] == ["UP", "UNREAD"], s


def test_an_outage_is_not_blamed_on_the_radio(tmp_path):
    g = Gpsd(); link, _, p = start(tmp_path, g.port, "--unread-s", "1", "--quiet-s", "0.5"); g.accept(); halt = threading.Event()
    th = threading.Thread(target=firmware_reader, args=(link, .05, halt)); th.start()
    def burst():
        for _ in range(4): g.send(GGA); time.sleep(.3)
    burst(); time.sleep(2.5); burst(); halt.set(); th.join()
    s = feed_states(stop(p)); assert "UNREAD" not in s and "UP" in s[s.index("SILENT"):]


def load():
    import importlib.util
    spec = importlib.util.spec_from_file_location("gb", SCRIPT); gb = importlib.util.module_from_spec(spec); spec.loader.exec_module(gb)
    return gb


class LateKernel:
    """The port as the kernel keeps it: written bytes reach the reader's side
    late, as late as it likes, unless an EMPTY port is polled."""
    def __init__(self, gb, monkeypatch):
        from collections import deque
        self.there = self.late = 0; self.clock = 100.0
        monkeypatch.setattr(gb.time, "monotonic", lambda: self.clock)
        p = self.p = gb.Pty.__new__(gb.Pty); p.written, p.recent, p.last_read, p.waiting_since = 0, deque(), None, 100.0
        p.seen, p.wrote, p.slave, p.master = 0, False, -1, -1
        p.unread = lambda: self.there
        p.deliver = lambda: self.arrive() if not self.there else None
        monkeypatch.setattr(gb.termios, "tcflush", lambda *_: setattr(self, "there", 0))
        monkeypatch.setattr(gb.os, "write", self.write)

    def write(self, _fd, data): self.late += len(data); return len(data)
    def arrive(self, n=None):
        n = self.late if n is None else n; self.there += n; self.late -= n
    def radio_reads(self): self.there = 0

    def saw_read(self, dt=1.0):
        self.clock += dt; self.p.last_read = None; self.p.look(); return self.p.last_read is not None


def test_bytes_that_arrive_late_are_never_a_read(monkeypatch):
    """However late: seen on a loaded worker 2026-12-25 as WAITING, UNREAD, UP."""
    k = LateKernel(load(), monkeypatch)
    k.p.send(b"x" * 68); assert not k.saw_read()            # nothing there yet, long after the write
    k.p.send(b"x" * 68); assert not k.saw_read()            # one there, one late
    k.arrive(30); assert not k.saw_read()                   # half of it
    k.arrive(); assert not k.saw_read() and not k.saw_read()
    for _ in range(60):                                     # past our own flush, with bytes still late
        k.p.send(b"x" * 68); assert not k.saw_read()
        k.arrive(min(k.late, 50)); assert not k.saw_read()


def test_a_real_read_is_seen_whatever_is_late(monkeypatch):
    k = LateKernel(load(), monkeypatch)
    k.p.send(b"x" * 68); k.arrive(); k.radio_reads(); assert k.saw_read()       # gone between two looks
    assert not k.saw_read()                                                     # and only once
    k.p.send(b"x" * 68); k.arrive(); assert not k.saw_read()
    k.p.send(b"x" * 8); k.radio_reads(); k.arrive(); assert k.saw_read()        # fewer than before
    k.p.send(b"x" * 68); assert not k.saw_read()
    k.p.send(b"x" * 68); k.radio_reads(); assert k.saw_read()                   # read, with one still late
    assert not k.saw_read()


def real_pty(tmp_path):
    p = load().Pty(str(tmp_path / "nmea")); a = termios.tcgetattr(p.slave); a[6][termios.VMIN] = 0; a[6][termios.VTIME] = 0
    termios.tcsetattr(p.slave, termios.TCSANOW, a); return p


def test_an_unread_port_on_the_real_kernel(tmp_path):
    """The kernel fact `deliver` rests on. Looks right after writes are often too early."""
    p = real_pty(tmp_path); end = time.time() + 3; early = 0
    while time.time() < end:
        p.send(GGA.encode()); early += not p.unread(); p.look()
        assert p.last_read is None
        p.flush(); p.send(b"x"); p.look(); assert p.last_read is None
    p.close()


def test_a_slow_reader_of_a_dense_feed_is_seen(tmp_path):
    """Takes less than a line at a time, so the port never empties (review 12-25)."""
    s = pattern(tmp_path / "x", .1, 10, .05, secs=7.0, unread="3", size=24)
    assert s in (["UP"], ["WAITING", "UP"]), s


def test_shipped_limits_fit_the_firmware():
    gb = load()
    assert gb.UNREAD_S >= 75 and 5 <= gb.QUIET_S <= 30 and gb.BACKLOG_BYTES <= 1024   # its GPS search lasts about 60 s


LAUNCH = """import os, sys
fds = [int(x) for x in sys.argv[1].split(",") if x]
hi = [os.dup2(f, 200 + i) for i, f in enumerate(fds)]
for i, f in enumerate(hi): os.dup2(f, 3 + i)
os.environ["LISTEN_PID"] = str(os.getpid() + int(sys.argv[2]))
os.execv(sys.executable, sys.argv[3:])
"""


class Store:
    """The notify socket plus systemd's fd store."""
    def __init__(self, tmp_path):
        self.path = tmp_path / "n"; self.s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); self.s.bind(str(self.path)); self.fds = {}; self.tmp = tmp_path

    def until_ready(self):
        seen = []; self.s.settimeout(10)
        while "READY=1" not in seen:
            m, fds, _, _ = socket.recv_fds(self.s, 200, 2); m = m.decode(); seen.append(m)
            if fds: self.fds[m.split("FDNAME=")[1]] = fds[0]
        return seen

    def restart(self, cmd, names, pid_off=0):
        f = self.tmp / "launch.py"; f.write_text(LAUNCH); fds = [self.fds[n] for n in names]
        return subprocess.Popen([sys.executable, str(f), ",".join(map(str, fds)), str(pid_off)] + cmd, pass_fds=fds, stdout=subprocess.PIPE, text=True,
                                env={**os.environ, "NOTIFY_SOCKET": str(self.path), "LISTEN_FDS": str(len(fds)), "LISTEN_FDNAMES": ":".join(names)})


@pytest.fixture
def stored(tmp_path):
    st = Store(tmp_path); g = Gpsd(); link, cmd, p = start(tmp_path, g.port, NOTIFY_SOCKET=str(st.path))
    assert [m.split("\n")[0] for m in st.until_ready()] == ["FDSTORE=1", "FDSTORE=1", "READY=1"]
    g.accept(); radio = os.open(link, os.O_RDWR)
    a = termios.tcgetattr(radio); a[6][termios.VMIN] = 0; a[6][termios.VTIME] = 0; termios.tcsetattr(radio, termios.TCSANOW, a)   # as the firmware does
    g.send(GGA); assert GGA.encode() in rd(radio); stop(p); g.c.close()
    yield st, g, cmd, radio
    os.close(radio)


def test_radio_port_survives_a_restart_with_its_own_settings(stored):
    st, g, cmd, radio = stored; p = st.restart(cmd, ["pts", "ptm"])
    assert st.until_ready() == ["READY=1"]                       # nothing stored twice
    g.accept(); assert termios.tcgetattr(radio)[6][termios.VMIN] in (0, b"\x00")
    g.send(RMC); assert RMC.encode() in rd(radio); assert "kept from the previous run" in stop(p)


@pytest.mark.parametrize("names", [["ptm"], ["ptm", "ptm"]])
def test_a_broken_store_is_cleaned_so_the_next_restart_works(stored, names):
    st, g, cmd, _ = stored; p = st.restart(cmd, names); seen = st.until_ready(); g.accept()
    assert seen[0] == "FDSTOREREMOVE=1\nFDNAME=ptm" and sum(m.startswith("FDSTORE=1") for m in seen) == 2
    assert "must be restarted" in stop(p)


def test_fds_meant_for_another_process_are_ignored(stored):
    st, g, cmd, _ = stored; p = st.restart(cmd, ["ptm", "pts"], pid_off=1); seen = st.until_ready(); g.accept()
    assert not any("REMOVE" in m for m in seen) and "(new" in stop(p)
