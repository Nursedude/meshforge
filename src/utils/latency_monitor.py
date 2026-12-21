"""
Network Latency Monitor for MeshForge NOC.

Monitors TCP response times to mesh network services, tracks jitter,
and flags degradation. Used by diagnostics and AI assistant for
real-time network health assessment.

Services monitored:
- meshtasticd PhoneAPI (4403) - LISTEN table only, never connected (#17)
- meshtasticd HTTPS (9443) - web client
- rnsd - NOT probed (unix socket; see NOT_TCP_PROBED)
- MQTT (1883) - message broker
"""

import logging
import socket
import time
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

#: Witness channel for probes that could not be made (see ProbeUnobservable).
logger = logging.getLogger(__name__)


@dataclass
class LatencySample:
    """Single latency measurement."""
    timestamp: float
    rtt_ms: float
    success: bool


@dataclass
class ServiceHealth:
    """Health summary for a monitored service."""
    name: str
    host: str
    port: int
    samples: deque = field(default_factory=lambda: deque(maxlen=120))
    #: Wall-clock of the first probe that could not be MADE since the last
    #: real observation; None while probes are being made. While set, the
    #: samples above are history, not the present — `status` says UNKNOWN
    #: rather than holding the last verdict silently (hfm #2, review
    #: 2026-09-23: an EMFILE box read HEALTHY forever on one old sample).
    unobservable_since: Optional[float] = None

    @property
    def is_reachable(self) -> bool:
        """Service responded to last probe."""
        if not self.samples:
            return False
        return self.samples[-1].success

    @property
    def avg_rtt_ms(self) -> float:
        """Average RTT over recent samples."""
        successful = [s.rtt_ms for s in self.samples if s.success]
        if not successful:
            return 0.0
        return sum(successful) / len(successful)

    @property
    def jitter_ms(self) -> float:
        """Jitter: standard deviation of RTT."""
        successful = [s.rtt_ms for s in self.samples if s.success]
        if len(successful) < 2:
            return 0.0
        avg = sum(successful) / len(successful)
        variance = sum((x - avg) ** 2 for x in successful) / len(successful)
        return variance ** 0.5

    @property
    def packet_loss_pct(self) -> float:
        """Percentage of failed probes."""
        if not self.samples:
            return 100.0
        failed = sum(1 for s in self.samples if not s.success)
        return (failed / len(self.samples)) * 100.0

    @property
    def status(self) -> str:
        """HEALTHY, DEGRADED, DOWN — or UNKNOWN when there is no sample, or
        the probe currently cannot be made (the samples are stale history)."""
        if not self.samples or self.unobservable_since is not None:
            return "UNKNOWN"
        if not self.is_reachable:
            return "DOWN"
        if self.jitter_ms > 50 or self.avg_rtt_ms > 200 or self.packet_loss_pct > 10:
            return "DEGRADED"
        return "HEALTHY"

    def summary(self) -> Dict:
        """Dict summary for JSON/AI consumption."""
        return {
            'name': self.name,
            'host': self.host,
            'port': self.port,
            'status': self.status,
            'reachable': self.is_reachable,
            'avg_rtt_ms': round(self.avg_rtt_ms, 1),
            'jitter_ms': round(self.jitter_ms, 1),
            'packet_loss_pct': round(self.packet_loss_pct, 1),
            'samples': len(self.samples),
            'unobservable_since': self.unobservable_since,
        }


# Default services to monitor — TCP listeners only.
# Corrected 2026-09-25 (non-author review of the MeshAnchor port, VERIFIED on
# a fleet box): `meshtasticd_http` probed 4403, the SAME port as
# `meshtasticd_tcp`, so ":9443" was never checked and "2 up" was one listener;
# and rnsd's shared instance listens on ABSTRACT UNIX sockets (`@rns/...`),
# not TCP — `ss -ltn` shows nothing on 37428 while rnsd runs — so the probe
# read rnsd DOWN on every healthy box and the pane offered an rnsd restart
# (the #69 race trigger) as the cure. rnsd is judged by systemd + its @rns
# owner (service_check / the watchdog), never by a TCP connect.
from utils.ports import MESHTASTICD_PORT, MESHTASTICD_WEB_PORT  # noqa: E402
from utils._port_detection import tcp_listen_state  # noqa: E402

# meshtasticd's PhoneAPI (MESHTASTICD_PORT) is NOT here (2026-12-20, deferred
# tui-latency-probe-connects-phoneapi-4403): it is a SINGLE-consumer stream
# (#17/#75) — a connect IS a PhoneAPI client, and meshtasticd force-closes
# whoever held the stream (on a gateway box: the gateway). It is observed from
# the kernel LISTEN table instead — see LISTEN_OBSERVED / listener_state().
DEFAULT_SERVICES = [
    ('meshtasticd_http', 'localhost', MESHTASTICD_WEB_PORT),
    ('mqtt', 'localhost', 1883),
]

#: Ports observed WITHOUT a connect: (name, port, why). No RTT exists for
#: these — a listen-table read measures presence of a listener, not latency.
LISTEN_OBSERVED = (
    ('meshtasticd_tcp', MESHTASTICD_PORT,
     "PhoneAPI is single-consumer — a connect would force-close the "
     "gateway's stream; read from the kernel LISTEN table, no RTT"),
)

#: What the TCP probe deliberately does NOT cover, and where its truth lives.
NOT_TCP_PROBED = (
    ("rnsd", "shared instance listens on a unix socket (@rns/...), not TCP — "
             "see System › Service Status"),
)

_PROC_TCP = ('/proc/net/tcp', '/proc/net/tcp6')


class ProbeUnobservable(OSError):
    """The probe could not be MADE (no socket could be opened). Distinct from
    a refused/timed-out connect: that is an observation that nothing
    answered; this is no observation at all, and must never read as
    CLOSED/DOWN (honest_failure_modes #1; TUI truth sweep 2026-09-22)."""


class PhoneAPIProbeRefused(ValueError):
    """A TCP connect to meshtasticd's PhoneAPI port was requested. Refused
    before any socket opens: the connect itself is the harm (#17)."""


def listener_state(port: int, proc_paths: tuple = _PROC_TCP) -> Optional[bool]:
    """Tri-state LISTEN read for a localhost-reachable listener on ``port``.

    True = listening, False = the table was read and nothing listens,
    None = no socket table could be READ (UNKNOWN — never "not listening").
    """
    return tcp_listen_state(port, proc_paths=proc_paths, loopback_reachable=True)


#: Display word per listen state — shared by every consumer so they agree.
LISTEN_WORDS = {True: "LISTENING", False: "NOT LISTENING", None: "UNKNOWN"}


def listen_observed_states() -> List[Dict]:
    """The LISTEN_OBSERVED rows with their state NOW — the ONE reader every
    consumer of the monitor uses (status, probe-now, degraded panes, node
    health, the AI context). Moving :4403 out of DEFAULT_SERVICES hid it from
    get_degraded(); each consumer listing it by hand missed two (review
    2026-12-20), so they read this instead.

    Each row: name, port, why, state (True/False/None), word.
    """
    rows = []
    for name, port, why in LISTEN_OBSERVED:
        state = listener_state(port)
        rows.append({"name": name, "port": port, "why": why,
                     "state": state, "word": LISTEN_WORDS[state]})
    return rows


def probe_tcp(host: str, port: int, timeout: float = 2.0) -> Tuple[bool, float]:
    """
    Measure TCP connection time to a service.

    Returns:
        (success, rtt_ms) - Whether connection succeeded and round-trip time

    Raises:
        ProbeUnobservable: a socket could not be created at all.
        PhoneAPIProbeRefused: ``port`` is the meshtasticd PhoneAPI port (any
            host — a remote :4403 is that box's single-consumer stream).
    """
    if port == MESHTASTICD_PORT:
        raise PhoneAPIProbeRefused(
            f"refusing a TCP connect to {host}:{port} (meshtasticd PhoneAPI, "
            f"single-consumer) — use listener_state()")
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except OSError as e:
        raise ProbeUnobservable(f"cannot open a socket: {e}") from e
    sock.settimeout(timeout)
    start = time.monotonic()
    try:
        sock.connect((host, port))
        rtt = (time.monotonic() - start) * 1000
        return True, rtt
    except (socket.timeout, ConnectionRefusedError, OSError):
        rtt = (time.monotonic() - start) * 1000
        return False, rtt
    finally:
        sock.close()


class LatencyMonitor:
    """
    Continuous network latency monitor for NOC services.

    Probes services at configurable intervals and maintains
    rolling history for trend analysis.

    Usage:
        monitor = LatencyMonitor()
        monitor.start()  # Background thread

        # Query anytime
        health = monitor.get_health()
        for name, svc in health.items():
            print(f"{name}: {svc.status} ({svc.avg_rtt_ms:.1f}ms)")

        monitor.stop()
    """

    def __init__(self, services: Optional[List[Tuple[str, str, int]]] = None,
                 interval_sec: float = 10.0):
        """
        Args:
            services: List of (name, host, port) tuples to monitor
            interval_sec: Seconds between probe cycles
        """
        self._services: Dict[str, ServiceHealth] = {}
        self._interval = interval_sec
        self._running = False
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self.unobservable_probes = 0  # witness: probes that could not be made

        for name, host, port in (services or DEFAULT_SERVICES):
            if port == MESHTASTICD_PORT:
                # Fail at the authoring boundary, not on the first probe
                # cycle (honest_failure_modes #3).
                raise ValueError(
                    f"latency service {name!r} targets the PhoneAPI port "
                    f"{port}; it is listen-observed only (LISTEN_OBSERVED)")
            self._services[name] = ServiceHealth(name=name, host=host, port=port)

    def probe_once(self) -> Dict[str, ServiceHealth]:
        """Run one probe cycle across all services. Thread-safe."""
        with self._lock:
            for svc in self._services.values():
                try:
                    success, rtt = probe_tcp(svc.host, svc.port)
                except ProbeUnobservable as e:
                    # No sample: an unmade probe is unknown, not a failure
                    # (and must not kill the monitor thread). Witnessed on
                    # the monitor AND on the service, so its status stops
                    # holding the last verdict while nothing is observed.
                    self.unobservable_probes += 1
                    if svc.unobservable_since is None:
                        svc.unobservable_since = time.time()
                    logger.debug("latency probe %s unobservable: %s", svc.name, e)
                    continue
                svc.unobservable_since = None
                svc.samples.append(LatencySample(
                    timestamp=time.time(),
                    rtt_ms=rtt,
                    success=success,
                ))
            return dict(self._services)

    def get_health(self) -> Dict[str, ServiceHealth]:
        """Get current health status for all services."""
        with self._lock:
            return dict(self._services)

    def get_summary(self) -> List[Dict]:
        """Get JSON-serializable summary for all services."""
        with self._lock:
            return [svc.summary() for svc in self._services.values()]

    def get_degraded(self) -> List[str]:
        """Get names of services that are DEGRADED or DOWN."""
        with self._lock:
            return [
                svc.name for svc in self._services.values()
                if svc.status in ('DEGRADED', 'DOWN')
            ]

    def start(self):
        """Start background monitoring thread."""
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        """Stop background monitoring."""
        self._running = False
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self):
        """Background probe loop."""
        while self._running and not self._stop_event.is_set():
            self.probe_once()
            self._stop_event.wait(self._interval)


# Module-level singleton for shared access
_monitor: Optional[LatencyMonitor] = None


def get_latency_monitor(auto_start: bool = True) -> LatencyMonitor:
    """Get or create the shared latency monitor singleton."""
    global _monitor
    if _monitor is None:
        _monitor = LatencyMonitor()
        if auto_start:
            _monitor.start()
    return _monitor
