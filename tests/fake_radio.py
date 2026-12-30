"""A fake meshtasticd on a loopback socket (SEND-2).

It keeps every text packet it TOOK, so a test compares what the radio has with
what the sender claims. Modes: ``ok``; ``busy`` (503, keeps nothing);
``silent`` (takes the PUT, never answers); ``reset`` (takes it, then resets);
a number (takes it, then answers that HTTP status).
"""
import socket
import struct
import threading


class FakeRadio:
    def __init__(self, mode="ok"):
        self.mode, self.took, self.reads = mode, [], 0
        self._quit = threading.Event()
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._quit.set()
        try:                      # wakes accept(); close() alone does not
            socket.create_connection(("127.0.0.1", self.port), 1).close()
        except OSError:
            pass
        self._thread.join(5)
        self._srv.close()

    @property
    def texts(self):
        return [p.decoded.payload.decode() for p in self.took]

    def _serve(self):
        while not self._quit.is_set():
            conn, _ = self._srv.accept()
            if self._quit.is_set():
                conn.close()
                return
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        from meshtastic.protobuf import mesh_pb2
        with conn:
            f = conn.makefile("rb")
            verb = f.readline().split(b" ")[0]
            size = 0
            while (line := f.readline()) not in (b"\r\n", b""):
                if line.lower().startswith(b"content-length:"):
                    size = int(line.split(b":")[1])
            if verb != b"PUT":
                self.reads += 1
                conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n")
                return
            body = f.read(size)
            if self.mode == "busy":
                conn.sendall(b"HTTP/1.0 503 Busy\r\nContent-Length: 0\r\n\r\n")
                return
            msg = mesh_pb2.ToRadio.FromString(body)
            if msg.HasField("packet"):
                self.took.append(msg.packet)
            if self.mode == "silent":
                self._quit.wait(20)
            elif self.mode == "reset":
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                struct.pack("ii", 1, 0))
                f.close()
            elif isinstance(self.mode, int):
                conn.sendall(b"HTTP/1.0 %d X\r\nContent-Length: 0\r\n\r\n" % self.mode)
            else:
                conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n")


def dead_port():
    """A loopback port nobody listens on."""
    with socket.create_server(("127.0.0.1", 0)) as s:
        return s.getsockname()[1]
