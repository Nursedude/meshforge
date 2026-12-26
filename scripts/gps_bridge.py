#!/usr/bin/env python3
"""Share one GPS between gpsd (chrony's time source) and meshtasticd.

gpsd owns the receiver. meshtasticd <= 2.7 can only open a serial path, and
two readers of one tty steal bytes from each other, so this copies gpsd's NMEA
stream into a PTY that meshtasticd opens as its GPS (GPS: SerialPath).

- ONE WAY. The firmware probes a GPS with commands that turn NMEA off
  ($PCAS03, $PUBX,40): everything it writes is read and DISCARDED. Forwarding
  it would blind gpsd and the clock.
- Fresh or nothing: old sentences are dropped when nobody reads and whenever
  the feed stops, never delivered late as a current position.
- It says what it can see: DOWN (no gpsd), SILENT (gpsd, no data), UNREAD
  (data, but the radio is not taking it), WAITING (too early to tell), UP
  (the radio was SEEN reading it).
- We hold the PTY's other end open, so the firmware's close/reopen between
  baud probes never hangs it up.

- systemd keeps the PTY open across a restart of THIS process (FDSTORE), so a
  deploy or crash here never leaves the radio holding a dead port. Only an
  explicit `systemctl stop` drops it; meshtasticd then needs a restart.
"""
import argparse
import errno
import fcntl
import hashlib
import os
import select
import signal
import socket
import struct
import sys
import termios
import time
import tty

try:                                # at load: a later pull may replace the file
    with open(__file__, "rb") as _f:
        VERSION = hashlib.sha256(_f.read()).hexdigest()
except OSError:
    VERSION = ""                    # unstated; never a reason not to feed the radio
TYPES = ("GGA", "RMC", "GSA")       # all the firmware parses
QUIET_S = 15.0                      # gpsd sends every second; past this = no data
RETRY_S = 5.0
UNREAD_S = 90.0                     # the firmware reads at least every 5 s once running
BACKLOG_BYTES = 1024                # about 5 s of sentences
WATCH = b'?WATCH={"enable":true,"nmea":true}\n'


def wanted(line: bytes) -> bool:
    """A whole NMEA sentence of a type the firmware reads, checksum good."""
    if len(line) > 100 or not line.startswith(b"$") or line[3:6].decode("ascii", "replace") not in TYPES:
        return False
    body, star, given = line[1:].partition(b"*")
    if not star or len(given) != 2:
        return False
    calc = 0
    for b in body:
        calc ^= b
    try:
        return int(given, 16) == calc
    except ValueError:
        return False


def log(msg: str) -> None:
    print(msg, flush=True)


def sd_notify(state: str, fds=()) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.connect("\0" + addr[1:] if addr.startswith("@") else addr)
        if fds:
            socket.send_fds(s, [state.encode()], list(fds))
        else:
            s.sendall(state.encode())


def stored_pty():
    """(master, slave) that systemd kept from our previous run, or None.

    An incomplete or dead pair is dropped from the store: left there it would
    fill FileDescriptorStoreMax and every later restart would lose the PTY."""
    if os.environ.get("LISTEN_PID") != str(os.getpid()):
        return None
    names = os.environ.get("LISTEN_FDNAMES", "").split(":")
    fds = {n: 3 + i for i, n in enumerate(names)}
    try:
        if sorted(names) == ["ptm", "pts"]:
            os.ttyname(fds["pts"])
            return fds["ptm"], fds["pts"]
        why = f"systemd kept {names}"
    except OSError as e:
        why = str(e)
    log(f"kept PTY is unusable ({why})")
    for name in set(names):
        sd_notify(f"FDSTOREREMOVE=1\nFDNAME={name}")
    return None


class Pty:
    def __init__(self, link: str) -> None:
        kept = stored_pty()
        self.kept = kept is not None
        self.master, self.slave = kept or os.openpty()
        if not self.kept:
            # Never on a kept PTY: the radio has it open with its own settings,
            # and setraw's VMIN=1 would make the radio's next read block.
            tty.setraw(self.slave)                  # no echo: NMEA must not loop back
        self.seen = 0                               # bytes unread at the last look
        self.wrote = False                          # wrote since the port was last known empty
        self.reset_reader()
        os.set_blocking(self.master, False)
        self.link = link
        tmp = f"{link}.{os.getpid()}"
        os.symlink(os.ttyname(self.slave), tmp)
        os.replace(tmp, link)
        if not self.kept:
            sd_notify("FDSTORE=1\nFDNAME=ptm", [self.master])
            sd_notify("FDSTORE=1\nFDNAME=pts", [self.slave])

    def unread(self) -> int:
        return struct.unpack("i", fcntl.ioctl(self.slave, termios.FIONREAD, b"\0" * 4))[0]

    def deliver(self) -> None:
        """Polling an EMPTY tty makes the kernel hand over what it still holds
        for it (n_tty_poll; measured 2026-12-25 on 6.12, 6.18, 7.3: 330,987 late
        writes, none missing after it). A tty with data in it is not helped."""
        poll = select.poll()
        poll.register(self.slave, select.POLLIN)
        poll.poll(0)

    def flush(self) -> None:
        termios.tcflush(self.slave, termios.TCIFLUSH)
        self.seen, self.wrote = 0, False

    def reset_reader(self) -> None:
        """Forget old evidence: the radio is judged from here on."""
        self.last_read = None
        self.waiting_since = time.monotonic()

    def look(self) -> None:
        """Did the radio take anything? The kernel hands bytes to the reader's
        side when it likes, so bytes that are not there prove nothing by
        themselves. Two things do, however late it is: fewer unread than at
        the last look (late bytes only add), or a port we wrote to that is
        empty after `deliver`."""
        unread = self.unread()
        took = unread < self.seen
        if not unread:
            self.deliver()
            unread = self.unread()
            took = took or (self.wrote and not unread)
            self.wrote = self.wrote and bool(unread)
        self.seen = unread
        if took:
            self.last_read = time.monotonic()

    def reader(self, unread_s: float) -> str:
        now = time.monotonic()
        if self.last_read is not None and now - self.last_read <= unread_s:
            return "UP"
        since = self.waiting_since if self.last_read is None else self.last_read
        return "UNREAD" if now - since > unread_s else "WAITING"

    def send(self, line: bytes) -> None:
        data = line + b"\r\n"
        self.look()
        # The kernel holds far more than the tty's 4 KB; bound it ourselves.
        if self.unread() > BACKLOG_BYTES:
            self.flush()
        try:
            os.write(self.master, data)
            self.wrote = True
        except OSError as e:
            if e.errno != errno.EAGAIN:
                raise
            self.flush()                                # nobody reading: drop the backlog

    def discard(self) -> int:
        try:
            return len(os.read(self.master, 4096))
        except OSError as e:
            if e.errno in (errno.EAGAIN, errno.EIO):
                return 0
            raise

    def close(self) -> None:
        try:
            if os.readlink(self.link) == os.ttyname(self.slave):
                os.unlink(self.link)
        except OSError as e:
            log(f"could not remove {self.link}: {e}")


WHY = {
    "UP": "the radio is reading gpsd's data",
    "WAITING": "GPS data is flowing, waiting for the radio to read it",
    "UNREAD": "GPS data is flowing but the radio is not reading it: restart meshtasticd; if that "
              "does not help, check that its GPS mode is ENABLED and fixed position is off",
}


def say_version(link: str) -> None:
    """Which code is RUNNING, for gps_bridge_setup.sh: a start time cannot say
    it on a box with no clock. A bridge without this file predates it."""
    path = os.path.join(os.path.dirname(link), "version")
    try:
        with open(path, "w", encoding="ascii") as f:
            f.write(VERSION + "\n")
    except OSError as e:
        log(f"cannot record the running version: {e}")


def run(link: str, host: str, port: int, stop, quiet_s: float = QUIET_S,
        unread_s: float = UNREAD_S) -> None:
    pty = Pty(link)
    log(f"PTY ready at {link} ("
        + ("kept from the previous run" if pty.kept else "new: a running meshtasticd must be restarted") + ")")
    say_version(link)
    sd_notify("READY=1")
    sock, buf, last, state, retry_at = None, b"", time.monotonic(), None, 0.0
    fed = False                         # data since the last DOWN/SILENT
    sent = False                        # wrote to the radio in the last round

    def say(new: str, why: str) -> None:
        nonlocal state, fed
        if new != state:
            state = new
            if new in ("DOWN", "SILENT"):
                pty.flush()
                fed = False
            log(f"GPS feed {new}: {why}")
    try:
        while not stop():
            now = time.monotonic()
            if sock is None and now >= retry_at:
                try:
                    sock = socket.create_connection((host, port), 3)
                    sock.sendall(WATCH)
                    sock.setblocking(False)
                    buf, last = b"", now
                    pty.flush()
                except OSError as e:
                    sock, retry_at = None, now + RETRY_S
                    say("DOWN", f"gpsd at {host}:{port} not reachable ({e})")
            # Soon after a write, look once more: a radio that takes less than a
            # line at a time is seen only between two writes. How soon decides
            # what is noticed, never what counts as a read.
            ready, _, _ = select.select([pty.master] + ([sock] if sock else []), [], [], 0.02 if sent else 0.25)
            sent = False
            pty.look()
            if pty.master in ready:
                pty.discard()
            if sock and sock in ready:
                try:
                    data = sock.recv(8192)
                except OSError as e:
                    data = b""
                    say("DOWN", f"gpsd connection lost ({e})")
                if not data:
                    sock.close()
                    sock, retry_at = None, time.monotonic() + RETRY_S
                    say("DOWN", "gpsd closed the connection")
                    continue
                buf += data
                *lines, buf = buf.split(b"\n")
                buf = buf[-4096:]
                for line in (x.strip() for x in lines):
                    if wanted(line):
                        pty.send(line)
                        sent = True
                        last = time.monotonic()
                        if not fed:
                            fed = True
                            pty.reset_reader()
                        reader = pty.reader(unread_s)
                        say(reader, WHY[reader])
            if sock and time.monotonic() - last > quiet_s:
                say("SILENT", f"gpsd connected but no NMEA for {quiet_s:.0f} s (receiver unplugged?)")
    finally:
        if sock:
            sock.close()
        pty.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--link", default="/run/meshforge-gps/nmea")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=2947)
    ap.add_argument("--quiet-s", type=float, default=QUIET_S)
    ap.add_argument("--unread-s", type=float, default=UNREAD_S)
    a = ap.parse_args()
    stopped = []
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda *_: stopped.append(1))
    run(a.link, a.host, a.port, lambda: bool(stopped), a.quiet_s, a.unread_s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
