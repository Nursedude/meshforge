"""
Data models for unified node tracking.

Extracted from node_tracker.py to reduce file size per MeshForge guidelines.
Contains all dataclasses and type definitions for node representation.
"""

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import List, Optional, Any, Tuple, TYPE_CHECKING

from utils.battery_level import battery_text
from utils.finite_stamp import finite
from utils.safe_import import safe_import

logger = logging.getLogger(__name__)

# Freshness cutoff for deriving is_online from a Meshtastic node's `lastHeard`
# stamp. MUST equal NodeTracker.OFFLINE_THRESHOLD — they are two consumers of
# one threshold (honest_failure_modes #5). node_tracker imports this module, so
# it cannot be imported here to share the constant directly; the equality is
# test-pinned instead (tests/test_gateway_honest_failure_fixes_2026_07_23.py:93).
MESHTASTIC_ONLINE_THRESHOLD_S = 900
# A `lastHeard` in the future beyond this tolerance is a forged/skewed clock
# (RTC-less Pis, NTP steps, a hostile sender). Treat it as "unknown, heard now"
# rather than letting (now - lastHeard) go negative → "online forever".
_LASTHEARD_FUTURE_SKEW_S = 120


def valid_heard(stamp: Any) -> Optional[float]:
    """``stamp`` as an epoch a node can have been heard at, else None (absent,
    0, not a number, or in the future; milliseconds land there too)."""
    heard = finite(stamp)
    if heard is None or heard <= 0 \
            or heard > datetime.now().timestamp() + _LASTHEARD_FUTURE_SKEW_S:
        return None
    return heard


# Import node state machine (optional - graceful fallback)
(_NodeState, _NodeStateMachine, _NodeStateConfig,
 _StateTransition, _get_default_state_config,
 NODE_STATE_AVAILABLE) = safe_import(
    '.node_state',
    'NodeState', 'NodeStateMachine', 'NodeStateConfig',
    'StateTransition', 'get_default_state_config',
    package='gateway',
)

if NODE_STATE_AVAILABLE:
    NodeState = _NodeState
    NodeStateMachine = _NodeStateMachine
    NodeStateConfig = _NodeStateConfig
    StateTransition = _StateTransition
    get_default_state_config = _get_default_state_config
else:
    NodeState = None  # type: ignore
    NodeStateMachine = None  # type: ignore

# Import RNS service registry (optional - graceful fallback)
(_RNSServiceType, _ServiceInfo, _AnnounceEvent,
 _get_service_registry, _RNSServiceRegistry,
 RNS_SERVICES_AVAILABLE) = safe_import(
    '.rns_services',
    'RNSServiceType', 'ServiceInfo', 'AnnounceEvent',
    'get_service_registry', 'RNSServiceRegistry',
    package='gateway',
)

if RNS_SERVICES_AVAILABLE:
    RNSServiceType = _RNSServiceType
    ServiceInfo = _ServiceInfo
    AnnounceEvent = _AnnounceEvent
    get_service_registry = _get_service_registry
    RNSServiceRegistry = _RNSServiceRegistry
else:
    RNSServiceType = None  # type: ignore
    ServiceInfo = None  # type: ignore

# Optional msgpack for telemetry parsing
_msgpack, _HAS_MSGPACK = safe_import('msgpack')


def _dt_from_iso(val) -> Optional["datetime"]:
    """ISO string → datetime, or None on absent/garbled input (a torn cache
    line must degrade to 'unknown', never crash the whole cache load)."""
    if not val or not isinstance(val, str):
        return None
    try:
        return datetime.fromisoformat(val)
    except ValueError:
        return None


@dataclass
class Position:
    """Geographic position"""
    latitude: float = 0.0
    longitude: float = 0.0
    altitude: float = 0.0
    precision: int = 5  # decimal places
    timestamp: Optional[datetime] = None

    def is_valid(self) -> bool:
        """Check if position is valid"""
        return (self.latitude != 0.0 or self.longitude != 0.0) and \
               -90 <= self.latitude <= 90 and -180 <= self.longitude <= 180

    def to_dict(self) -> dict:
        return {
            "latitude": round(self.latitude, self.precision),
            "longitude": round(self.longitude, self.precision),
            "altitude": self.altitude,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        return cls(
            latitude=d.get("latitude", 0.0) or 0.0,
            longitude=d.get("longitude", 0.0) or 0.0,
            altitude=d.get("altitude", 0.0) or 0.0,
            timestamp=_dt_from_iso(d.get("timestamp")),
        )


class PKIKeyState(Enum):
    """
    PKI key verification state for Meshtastic 2.5+ nodes.

    Meshtastic uses TOFU (Trust On First Use) model with Curve25519 keys.
    """
    UNKNOWN = "unknown"           # No key seen yet
    TRUSTED = "trusted"           # TOFU - first key accepted
    CHANGED = "changed"           # Key changed (warning - potential MITM!)
    VERIFIED = "verified"         # Manually verified out-of-band
    LEGACY = "legacy"             # Pre-2.5 node, no PKI support


@dataclass
class PKIStatus:
    """
    PKI encryption status for a Meshtastic node.

    Tracks public key state for direct message encryption.
    See: https://meshtastic.org/docs/overview/encryption/
    """
    state: PKIKeyState = PKIKeyState.UNKNOWN
    public_key: Optional[bytes] = None       # 32-byte Curve25519 public key
    public_key_hex: Optional[str] = None     # Hex string for display
    first_seen: Optional[datetime] = None    # When key was first seen
    last_changed: Optional[datetime] = None  # When key last changed (if CHANGED)
    is_admin_trusted: bool = False           # Is in admin_key list

    def key_fingerprint(self) -> str:
        """
        6-character fingerprint for visual verification.

        Allows out-of-band key verification (e.g., compare over phone).
        """
        if not self.public_key:
            return "------"
        h = hashlib.sha256(self.public_key).hexdigest()
        return h[:6].upper()

    def to_dict(self) -> dict:
        return {
            "state": self.state.value,
            "public_key_hex": self.public_key_hex,
            "fingerprint": self.key_fingerprint(),
            "first_seen": self.first_seen.isoformat() if self.first_seen else None,
            "last_changed": self.last_changed.isoformat() if self.last_changed else None,
            "is_admin_trusted": self.is_admin_trusted
        }

    @classmethod
    def from_dict(cls, d: dict) -> "PKIStatus":
        """Rebuild the TOFU baseline from a cache entry.

        2026-07-21 review (C1): to_dict() wrote pki_status but no loader ever
        restored it — every restart erased every node's key baseline, so the
        'PKI KEY CHANGED — potential MITM' branch could never fire across a
        restart (the key was silently re-TOFU'd as first-seen). Honest guard:
        no recoverable key material → UNKNOWN (no baseline), never a
        TRUSTED-with-None-key state that would false-MITM the next observation.
        """
        key_hex = d.get("public_key_hex")
        key = None
        if isinstance(key_hex, str):
            try:
                key = bytes.fromhex(key_hex)
            except ValueError:
                key = None
        if key is None:
            return cls()
        try:
            state = PKIKeyState(d.get("state"))
        except ValueError:
            state = PKIKeyState.UNKNOWN
        if state == PKIKeyState.UNKNOWN:
            return cls()
        return cls(state=state, public_key=key, public_key_hex=key_hex,
                   first_seen=_dt_from_iso(d.get("first_seen")),
                   last_changed=_dt_from_iso(d.get("last_changed")),
                   is_admin_trusted=bool(d.get("is_admin_trusted", False)))

    @classmethod
    def from_public_key(cls, public_key: bytes, is_admin: bool = False) -> "PKIStatus":
        """Create PKIStatus from a public key (TOFU)."""
        return cls(
            state=PKIKeyState.TRUSTED,
            public_key=public_key,
            public_key_hex=public_key.hex() if public_key else None,
            first_seen=datetime.now(),
            is_admin_trusted=is_admin
        )


@dataclass
class AirQualityMetrics:
    """Air quality sensor data (e.g., PMSA003I, SCD4X)"""
    pm10_standard: Optional[int] = None   # PM1.0 standard (µg/m³)
    pm25_standard: Optional[int] = None   # PM2.5 standard (µg/m³)
    pm100_standard: Optional[int] = None  # PM10 standard (µg/m³)
    pm10_environmental: Optional[int] = None
    pm25_environmental: Optional[int] = None
    pm100_environmental: Optional[int] = None
    co2: Optional[int] = None             # CO2 in ppm (SCD4X)
    iaq: Optional[int] = None             # Indoor Air Quality index
    gas_resistance: Optional[float] = None  # BME680 gas sensor
    timestamp: Optional[datetime] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in {
            "pm10_standard": self.pm10_standard,
            "pm25_standard": self.pm25_standard,
            "pm100_standard": self.pm100_standard,
            "pm10_environmental": self.pm10_environmental,
            "pm25_environmental": self.pm25_environmental,
            "pm100_environmental": self.pm100_environmental,
            "co2": self.co2,
            "iaq": self.iaq,
            "gas_resistance": self.gas_resistance,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None
        }.items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict) -> "AirQualityMetrics":
        return cls(
            pm10_standard=d.get("pm10_standard"),
            pm25_standard=d.get("pm25_standard"),
            pm100_standard=d.get("pm100_standard"),
            pm10_environmental=d.get("pm10_environmental"),
            pm25_environmental=d.get("pm25_environmental"),
            pm100_environmental=d.get("pm100_environmental"),
            co2=d.get("co2"),
            iaq=d.get("iaq"),
            gas_resistance=d.get("gas_resistance"),
            timestamp=_dt_from_iso(d.get("timestamp")),
        )

    def has_data(self) -> bool:
        """Check if any air quality data is present"""
        return any([self.pm25_standard, self.co2, self.iaq, self.gas_resistance])


@dataclass
class HealthMetrics:
    """Health sensor data (heart rate, SpO2, temperature)"""
    heart_rate: Optional[int] = None      # BPM
    spo2: Optional[int] = None            # Blood oxygen saturation %
    body_temperature: Optional[float] = None  # Celsius
    timestamp: Optional[datetime] = None

    def to_dict(self) -> dict:
        return {k: v for k, v in {
            "heart_rate": self.heart_rate,
            "spo2": self.spo2,
            "body_temperature": self.body_temperature,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None
        }.items() if v is not None}

    @classmethod
    def from_dict(cls, d: dict) -> "HealthMetrics":
        return cls(
            heart_rate=d.get("heart_rate"),
            spo2=d.get("spo2"),
            body_temperature=d.get("body_temperature"),
            timestamp=_dt_from_iso(d.get("timestamp")),
        )


@dataclass
class DetectionSensor:
    """Detection sensor state (motion, reed switch, etc.)"""
    name: str = ""                        # Sensor name (e.g., "Motion", "Door")
    triggered: bool = False               # Current state
    gpio_pin: Optional[int] = None        # Monitored GPIO pin
    triggered_high: bool = True           # Whether HIGH means triggered
    last_triggered: Optional[datetime] = None
    trigger_count: int = 0                # Number of triggers since reset

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "triggered": self.triggered,
            "gpio_pin": self.gpio_pin,
            "triggered_high": self.triggered_high,
            "last_triggered": self.last_triggered.isoformat() if self.last_triggered else None,
            "trigger_count": self.trigger_count
        }

    @classmethod
    def from_dict(cls, d: dict) -> "DetectionSensor":
        return cls(
            name=d.get("name", "") or "",
            triggered=bool(d.get("triggered", False)),
            gpio_pin=d.get("gpio_pin"),
            triggered_high=bool(d.get("triggered_high", True)),
            last_triggered=_dt_from_iso(d.get("last_triggered")),
            trigger_count=int(d.get("trigger_count", 0) or 0),
        )


@dataclass
class SignalSample:
    """A single signal quality measurement with timestamp."""
    timestamp: datetime
    value: float

    def to_dict(self) -> dict:
        return {
            "timestamp": self.timestamp.isoformat(),
            "value": self.value
        }


@dataclass
class Telemetry:
    """
    Complete node telemetry data.

    Supports all Meshtastic telemetry types:
    - Device metrics (battery, voltage, channel utilization, airtime)
    - Environment metrics (temperature, humidity, pressure from BME280/BME680)
    - Air quality metrics (PM2.5, CO2 from PMSA003I, SCD4X)
    - Health metrics (heart rate, SpO2)
    - Detection sensors (motion, door sensors)

    Reference: https://meshtastic.org/docs/configuration/module/telemetry/
    """
    # Device Metrics
    battery_level: Optional[int] = None   # 0-100 %, 101 = powered (utils.battery_level)
    voltage: Optional[float] = None       # Battery voltage
    channel_utilization: Optional[float] = None  # 0-100% (how busy the channel is)
    air_util_tx: Optional[float] = None   # TX airtime utilization %
    uptime: Optional[int] = None          # Uptime in seconds

    # Environment Metrics (BME280, BME680, BMP280, etc.)
    temperature: Optional[float] = None   # Celsius
    humidity: Optional[float] = None      # 0-100%
    pressure: Optional[float] = None      # hPa (barometric pressure)
    gas_resistance: Optional[float] = None  # Ohms (BME680 VOC sensor)

    # Air Quality (PMSA003I, SCD4X)
    air_quality: Optional[AirQualityMetrics] = None

    # Health Metrics
    health: Optional[HealthMetrics] = None

    # Detection Sensors
    detection_sensors: List[DetectionSensor] = field(default_factory=list)

    timestamp: Optional[datetime] = None

    def to_dict(self) -> dict:
        result = {k: v for k, v in {
            "battery_level": self.battery_level,
            "voltage": self.voltage,
            "channel_utilization": self.channel_utilization,
            "air_util_tx": self.air_util_tx,
            "uptime": self.uptime,
            "temperature": self.temperature,
            "humidity": self.humidity,
            "pressure": self.pressure,
            "gas_resistance": self.gas_resistance,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None
        }.items() if v is not None}

        if self.air_quality and self.air_quality.has_data():
            result["air_quality"] = self.air_quality.to_dict()

        if self.health:
            result["health"] = self.health.to_dict()

        if self.detection_sensors:
            result["detection_sensors"] = [s.to_dict() for s in self.detection_sensors]

        return result

    @classmethod
    def from_dict(cls, d: dict) -> "Telemetry":
        t = cls(
            battery_level=d.get("battery_level"),
            voltage=d.get("voltage"),
            channel_utilization=d.get("channel_utilization"),
            air_util_tx=d.get("air_util_tx"),
            uptime=d.get("uptime"),
            temperature=d.get("temperature"),
            humidity=d.get("humidity"),
            pressure=d.get("pressure"),
            gas_resistance=d.get("gas_resistance"),
            timestamp=_dt_from_iso(d.get("timestamp")),
        )
        if isinstance(d.get("air_quality"), dict):
            t.air_quality = AirQualityMetrics.from_dict(d["air_quality"])
        if isinstance(d.get("health"), dict):
            t.health = HealthMetrics.from_dict(d["health"])
        if isinstance(d.get("detection_sensors"), list):
            t.detection_sensors = [DetectionSensor.from_dict(s)
                                   for s in d["detection_sensors"]
                                   if isinstance(s, dict)]
        return t

    def has_environment_sensors(self) -> bool:
        """Check if node has environment sensors"""
        return any([self.temperature, self.humidity, self.pressure, self.gas_resistance])

    def has_air_quality_sensors(self) -> bool:
        """Check if node has air quality sensors"""
        return self.air_quality is not None and self.air_quality.has_data()

    def has_detection_sensors(self) -> bool:
        """Check if node has detection sensors"""
        return len(self.detection_sensors) > 0

    def get_sensor_summary(self) -> str:
        """Get a summary of available sensor data"""
        parts = []
        if self.battery_level is not None:
            parts.append(f"🔋{battery_text(self.battery_level)}")
        if self.temperature is not None:
            parts.append(f"🌡️{self.temperature:.1f}°C")
        if self.humidity is not None:
            parts.append(f"💧{self.humidity:.0f}%")
        if self.air_quality and self.air_quality.pm25_standard:
            parts.append(f"AQI:{self.air_quality.pm25_standard}")
        if self.detection_sensors:
            triggered = sum(1 for s in self.detection_sensors if s.triggered)
            parts.append(f"📡{triggered}/{len(self.detection_sensors)}")
        return " ".join(parts) if parts else "No data"


@dataclass
class UnifiedNode:
    """Represents a node from either RNS or Meshtastic network"""
    # Core identity
    id: str  # Unified identifier (network prefix + hash/id)
    network: str  # "meshtastic", "rns", or "both"
    name: str = ""
    short_name: str = ""

    # Position and telemetry
    position: Position = field(default_factory=Position)
    telemetry: Telemetry = field(default_factory=Telemetry)

    # Network-specific identifiers
    meshtastic_id: Optional[str] = None  # !abcd1234
    rns_hash: Optional[bytes] = None  # 16-byte destination hash

    # Radio metrics
    snr: Optional[float] = None
    rssi: Optional[int] = None
    hops: Optional[int] = None

    # Signal quality history (for trending)
    snr_history: List[SignalSample] = field(default_factory=list)
    rssi_history: List[SignalSample] = field(default_factory=list)

    # Configuration for signal history
    MAX_SIGNAL_SAMPLES: int = field(default=100, repr=False)

    # Status
    is_online: bool = False
    is_gateway: bool = False
    is_local: bool = False  # Is this our own node
    last_seen: Optional[datetime] = None
    # When a radio really HEARD this Meshtastic node (epoch): its nodeDB's valid
    # `lastHeard`, or a packet received FROM the node. Not last_seen, which a
    # merge also stamps with now. None = not known to have been heard.
    last_heard: Optional[float] = None
    first_seen: Optional[datetime] = None

    # Relay tracking (Meshtastic 2.6+)
    discovered_via_relay: bool = False  # Node discovered by seeing it relay packets
    relay_node: Optional[int] = None  # Last byte of node that relayed to us
    next_hop: Optional[int] = None  # Last byte of expected next-hop for our packets

    # State machine for granular status tracking
    # Initialized in __post_init__ if available
    _state_machine: Optional[Any] = field(default=None, repr=False)

    # Hardware info
    hardware_model: Optional[str] = None
    firmware_version: Optional[str] = None
    role: Optional[str] = None

    # True when ``name`` is what the node reported about ITSELF in an announce,
    # as opposed to a hash-derived placeholder. Merge uses this to let a node
    # correct a stale/garbled cached name while still refusing to let a
    # placeholder overwrite a good one. Persisted since 2026-07-21: on a
    # CACHED node it records whether the name we hold came from the node
    # itself — without it a restart downgraded every good name back to
    # placeholder-grade provenance.
    name_is_self_reported: bool = False

    # RNS service info (enhanced tracking)
    service_type: Optional[str] = None  # RNS service type (LXMF_DELIVERY, NOMAD_PAGE, etc.)
    service_aspect: Optional[str] = None  # Raw aspect filter (lxmf.delivery, nomadnetwork.node, etc.)
    service_capabilities: List[str] = field(default_factory=list)  # Service capabilities

    # PKI status (Meshtastic 2.5+)
    pki_status: PKIStatus = field(default_factory=PKIStatus)

    # MeshCore-specific identifiers
    meshcore_pubkey: Optional[str] = None   # Public key prefix (hex, 12 chars)
    meshcore_role: Optional[str] = None     # client, repeater, room_server
    meshcore_hops: Optional[int] = None     # Hop count from advertisement

    # Favorites (BaseUI 2.7+)
    is_favorite: bool = False  # Marked as favorite in BaseUI
    favorite_updated: Optional[datetime] = None  # When favorite status last changed

    def __post_init__(self):
        if self.first_seen is None:
            self.first_seen = datetime.now()
        # Initialize state machine if available
        if NODE_STATE_AVAILABLE and self._state_machine is None:
            from .node_state import NodeStateMachine, NodeState
            initial = NodeState.DISCOVERED if self.is_online else NodeState.STALE_CACHE
            self._state_machine = NodeStateMachine(initial_state=initial)

    def mark_heard(self):
        """A packet FROM this node was just received."""
        self.last_heard = datetime.now().timestamp()

    def update_seen(self):
        """Update last seen timestamp and state machine"""
        self.last_seen = datetime.now()
        self.is_online = True
        # Update state machine with current signal values
        if self._state_machine is not None:
            self._state_machine.record_response(snr=self.snr, rssi=self.rssi)

    @property
    def state(self) -> Optional['NodeState']:
        """Get current node state (granular status)."""
        if self._state_machine is not None:
            return self._state_machine.state
        # Fallback: derive from is_online
        if NODE_STATE_AVAILABLE:
            from .node_state import NodeState
            return NodeState.ONLINE if self.is_online else NodeState.OFFLINE
        return None

    @property
    def state_name(self) -> str:
        """Get human-readable state name."""
        if self._state_machine is not None:
            return self._state_machine.state.display_name
        return "Online" if self.is_online else "Offline"

    @property
    def state_icon(self) -> str:
        """Get state icon for display."""
        if self._state_machine is not None:
            return self._state_machine.state.icon
        return "+" if self.is_online else "-"

    def check_timeout(self) -> bool:
        """Check for timeout and update state. Returns True if state changed."""
        if self._state_machine is not None:
            old_state = self._state_machine.state
            self._state_machine.check_timeout(self.last_seen)
            # Sync is_online with state machine
            self.is_online = self._state_machine.state.is_active()
            return old_state != self._state_machine.state
        return False

    def get_state_history(self, count: int = 10) -> List[dict]:
        """Get recent state transitions for debugging."""
        if self._state_machine is not None:
            return [t.to_dict() for t in self._state_machine.get_transitions(count)]
        return []

    def record_signal_quality(self, snr: Optional[float] = None, rssi: Optional[int] = None):
        """Record signal quality measurements with timestamp for trending.

        Args:
            snr: Signal-to-Noise Ratio in dB (can be negative)
            rssi: Received Signal Strength Indicator in dBm (typically negative)
        """
        now = datetime.now()

        if snr is not None:
            self.snr = snr
            self.snr_history.append(SignalSample(timestamp=now, value=float(snr)))
            # Trim to max size
            if len(self.snr_history) > self.MAX_SIGNAL_SAMPLES:
                self.snr_history = self.snr_history[-self.MAX_SIGNAL_SAMPLES:]

        if rssi is not None:
            self.rssi = rssi
            self.rssi_history.append(SignalSample(timestamp=now, value=float(rssi)))
            # Trim to max size
            if len(self.rssi_history) > self.MAX_SIGNAL_SAMPLES:
                self.rssi_history = self.rssi_history[-self.MAX_SIGNAL_SAMPLES:]

    def update_pki_status(self, public_key: bytes, is_admin: bool = False) -> bool:
        """
        Update PKI status with a new public key.

        Implements TOFU (Trust On First Use) model:
        - First key seen: Trusted automatically
        - Same key seen again: No change
        - Different key seen: Mark as CHANGED (warning!)

        Args:
            public_key: 32-byte Curve25519 public key
            is_admin: Whether this key is in admin_key list

        Returns:
            True if key was new or changed, False if unchanged
        """
        if not public_key or len(public_key) != 32:
            return False

        now = datetime.now()

        if self.pki_status.state == PKIKeyState.UNKNOWN:
            # First key - TOFU
            self.pki_status = PKIStatus(
                state=PKIKeyState.TRUSTED,
                public_key=public_key,
                public_key_hex=public_key.hex(),
                first_seen=now,
                is_admin_trusted=is_admin
            )
            logger.info(f"PKI: First key for {self.id}, fingerprint: {self.pki_status.key_fingerprint()}")
            return True

        elif self.pki_status.public_key != public_key:
            # Key changed - WARNING!
            old_fingerprint = self.pki_status.key_fingerprint()
            self.pki_status.state = PKIKeyState.CHANGED
            self.pki_status.last_changed = now
            # Note: Keep old key until manually verified
            new_fp = hashlib.sha256(public_key).hexdigest()[:6].upper()
            logger.warning(
                f"PKI KEY CHANGED for {self.id}! "
                f"Old: {old_fingerprint}, New: {new_fp} - Potential MITM!"
            )
            return True

        # Key unchanged
        return False

    def verify_pki_key(self):
        """Manually mark the current key as verified (out-of-band verification)."""
        if self.pki_status.state in (PKIKeyState.TRUSTED, PKIKeyState.CHANGED):
            self.pki_status.state = PKIKeyState.VERIFIED
            logger.info(f"PKI: Key verified for {self.id}")

    @property
    def snr_trend(self) -> str:
        """Calculate SNR trend from history.

        Compares average of recent samples (last 5) to older samples (previous 5).
        Requires at least 5 samples for meaningful trend.

        Returns:
            "improving": SNR increasing (better signal)
            "degrading": SNR decreasing (worse signal)
            "stable": SNR relatively constant
            "unknown": Not enough data
        """
        return self._calculate_trend(self.snr_history)

    @property
    def rssi_trend(self) -> str:
        """Calculate RSSI trend from history.

        Compares average of recent samples to older samples.
        Higher RSSI (closer to 0) = better signal.

        Returns:
            "improving": RSSI increasing (better signal)
            "degrading": RSSI decreasing (worse signal)
            "stable": RSSI relatively constant
            "unknown": Not enough data
        """
        return self._calculate_trend(self.rssi_history)

    def _calculate_trend(self, history: List[SignalSample], threshold: float = 2.0) -> str:
        """Calculate trend from signal history.

        Args:
            history: List of SignalSample objects
            threshold: Minimum delta to be considered improving/degrading (dB)

        Returns:
            Trend string: "improving", "degrading", "stable", or "unknown"
        """
        if len(history) < 5:
            return "unknown"

        # Get recent samples (last 5) and older samples (previous 5)
        recent = [s.value for s in history[-5:]]
        older_start = max(0, len(history) - 10)
        older_end = len(history) - 5
        older = [s.value for s in history[older_start:older_end]]

        if not older:
            return "unknown"

        recent_avg = sum(recent) / len(recent)
        older_avg = sum(older) / len(older)
        delta = recent_avg - older_avg

        # Higher SNR/RSSI = better signal
        if delta > threshold:
            return "improving"
        elif delta < -threshold:
            return "degrading"
        return "stable"

    def get_signal_stats(self) -> dict:
        """Get signal quality statistics.

        Returns:
            Dict with min, max, avg, current, and trend for SNR and RSSI
        """
        stats = {}

        if self.snr_history:
            snr_values = [s.value for s in self.snr_history]
            stats['snr'] = {
                'current': self.snr,
                'min': min(snr_values),
                'max': max(snr_values),
                'avg': sum(snr_values) / len(snr_values),
                'samples': len(snr_values),
                'trend': self.snr_trend
            }

        if self.rssi_history:
            rssi_values = [s.value for s in self.rssi_history]
            stats['rssi'] = {
                'current': self.rssi,
                'min': min(rssi_values),
                'max': max(rssi_values),
                'avg': sum(rssi_values) / len(rssi_values),
                'samples': len(rssi_values),
                'trend': self.rssi_trend
            }

        return stats

    def get_age_string(self) -> str:
        """Get human-readable time since last seen"""
        if not self.last_seen:
            return "Never"

        delta = datetime.now() - self.last_seen
        seconds = delta.total_seconds()

        if seconds < 60:
            return f"{int(seconds)}s ago"
        elif seconds < 3600:
            return f"{int(seconds / 60)}m ago"
        elif seconds < 86400:
            return f"{int(seconds / 3600)}h ago"
        else:
            return f"{int(seconds / 86400)}d ago"

    def to_dict(self, include_signal_history: bool = False) -> dict:
        """Convert to dictionary for JSON serialization.

        Args:
            include_signal_history: If True, include full signal history arrays.
                                   Default False to reduce payload size.
        """
        result = {
            "id": self.id,
            "network": self.network,
            "name": self.name,
            "short_name": self.short_name,
            "position": self.position.to_dict() if self.position.is_valid() else None,
            "telemetry": self.telemetry.to_dict(),
            "meshtastic_id": self.meshtastic_id,
            "rns_hash": self.rns_hash.hex() if self.rns_hash else None,
            "snr": self.snr,
            "rssi": self.rssi,
            "snr_trend": self.snr_trend if self.snr_history else None,
            "rssi_trend": self.rssi_trend if self.rssi_history else None,
            "hops": self.hops,
            "is_online": self.is_online,
            "is_gateway": self.is_gateway,
            "is_local": self.is_local,
            "last_seen": self.last_seen.isoformat() if self.last_seen else None,
            "last_seen_ago": self.get_age_string(),
            # another network's readers fall back to last_seen, as before
            "last_heard": self.last_heard if self.network == "meshtastic" else None,
            "first_seen": self.first_seen.isoformat() if self.first_seen else None,
            "hardware_model": self.hardware_model,
            "firmware_version": self.firmware_version,
            "role": self.role,
            # Name provenance (2026-07-21: without it, a restart stripped the
            # self-reported flag and a node's own rename could stop winning)
            "name_is_self_reported": self.name_is_self_reported,
            # RNS service info
            "service_type": self.service_type,
            "service_aspect": self.service_aspect,
            "service_capabilities": self.service_capabilities if self.service_capabilities else None,
            # MeshCore identity (2026-07-21 review C2: written nowhere before,
            # so get_node_by_meshcore_pubkey() was blind to every cached node)
            "meshcore_pubkey": self.meshcore_pubkey,
            "meshcore_role": self.meshcore_role,
            "meshcore_hops": self.meshcore_hops,
            # PKI status (Meshtastic 2.5+)
            "pki_status": self.pki_status.to_dict() if self.pki_status.state != PKIKeyState.UNKNOWN else None,
            # Favorites (BaseUI 2.7+)
            "is_favorite": self.is_favorite,
            "favorite_updated": self.favorite_updated.isoformat() if self.favorite_updated else None,
            # Relay-discovery provenance (07-23 audit: never written before,
            # so it silently vanished on every restart and the field-complete
            # round-trip test was structurally blind to it)
            "discovered_via_relay": self.discovered_via_relay,
            "relay_node": self.relay_node,
            "next_hop": self.next_hop,
            # Granular state
            "state": self.state.name if self.state else None,
            "state_display": self.state_name,
            "state_icon": self.state_icon,
        }

        # Optionally include full signal history (for detailed views/caching)
        if include_signal_history:
            if self.snr_history:
                result["snr_history"] = [s.to_dict() for s in self.snr_history]
            if self.rssi_history:
                result["rssi_history"] = [s.to_dict() for s in self.rssi_history]
            # Include state machine data for cache persistence
            if self._state_machine is not None:
                result["state_machine"] = self._state_machine.to_dict()

        return result

    @classmethod
    def from_meshtastic(cls, mesh_node: dict, is_local: bool = False) -> 'UnifiedNode':
        """Create from Meshtastic node data"""
        node_id = mesh_node.get('num', 0)
        user = mesh_node.get('user', {})
        position = mesh_node.get('position', {})
        metrics = mesh_node.get('deviceMetrics', {})

        meshtastic_id = f"!{node_id:08x}"

        node = cls(
            id=f"mesh_{meshtastic_id}",
            network="meshtastic",
            name=user.get('longName', meshtastic_id),
            short_name=user.get('shortName', ''),
            meshtastic_id=meshtastic_id,
            is_local=is_local,
            hardware_model=user.get('hwModel'),
            role=user.get('role'),
            # longName comes from the node's own NodeInfo — self-reported, so
            # a rename can correct a stale cached name (2026-07-21 review W1:
            # the 48f5497d fix only covered the RNS leg; a renamed Meshtastic
            # node was mis-named in the cache forever). The meshtastic_id
            # fallback is a placeholder and must never displace a good name.
            name_is_self_reported=bool(user.get('longName')),
        )

        # Position
        if position:
            node.position = Position(
                latitude=position.get('latitude', 0) or 0,
                longitude=position.get('longitude', 0) or 0,
                altitude=position.get('altitude', 0) or 0,
                timestamp=datetime.now()
            )

        # Telemetry
        if metrics:
            node.telemetry = Telemetry(
                battery_level=metrics.get('batteryLevel'),
                voltage=metrics.get('voltage'),
                uptime=metrics.get('uptimeSeconds'),
                timestamp=datetime.now()
            )

        # Radio metrics
        node.snr = mesh_node.get('snr')
        node.rssi = mesh_node.get('rssi') or mesh_node.get('rxRssi')
        node.hops = mesh_node.get('hopsAway')
        # Honour the radio's own `lastHeard` epoch. `_update_nodes` iterates the
        # WHOLE interface node DB (every node ever heard, each stamped with its
        # real lastHeard); hard-coding last_seen=now()/is_online=True here marked
        # every historically-known node as heard-this-instant, and _merge_node's
        # staleness guard (which keys off new.last_seen) then never preserved the
        # old status — a fleet-wide false "online / 0s ago" claim across
        # get_online_nodes/get_stats/to_geojson (honest_failure_modes #1).
        node.last_heard = valid_heard(mesh_node.get('lastHeard'))
        last_heard = mesh_node.get('lastHeard') or 0
        if last_heard:
            age = datetime.now().timestamp() - last_heard
            if age < -_LASTHEARD_FUTURE_SKEW_S:
                # Future stamp — forged/skewed clock; don't trust it.
                node.last_seen = datetime.now()
                node.is_online = True
            else:
                node.last_seen = datetime.fromtimestamp(last_heard)
                node.is_online = age < MESHTASTIC_ONLINE_THRESHOLD_S
        else:
            # Absent/0 lastHeard is NOT evidence of a live packet: the
            # interface node DB carries entries the radio has never heard
            # this boot, and mapping them to "heard now / online" is the
            # exact false claim this block exists to prevent (2026-07-26
            # review C4). No heard-time → cannot attribute → not online.
            # A genuinely live RX still surfaces through the tracker merge
            # (update_seen on merge) and message handling.
            node.last_seen = None
            node.is_online = False

        # Relay tracking (Meshtastic 2.6+)
        relay_node = mesh_node.get('relayNode')
        if relay_node and relay_node > 0:
            node.relay_node = relay_node
        next_hop = mesh_node.get('nextHop')
        if next_hop and next_hop > 0:
            node.next_hop = next_hop

        # PKI status (Meshtastic 2.5+)
        # Extract public_key from user dict if available
        public_key = user.get('publicKey')
        if public_key:
            # Handle different formats: bytes, base64 string
            key_bytes = None
            if isinstance(public_key, bytes) and len(public_key) == 32:
                key_bytes = public_key
            elif isinstance(public_key, str):
                try:
                    import base64
                    decoded = base64.b64decode(public_key)
                    if len(decoded) == 32:
                        key_bytes = decoded
                except Exception:
                    pass

            if key_bytes:
                # Check if this is an admin key
                is_admin = False
                admin_keys = mesh_node.get('adminKey', [])
                if admin_keys and key_bytes.hex() in [k if isinstance(k, str) else k.hex() if isinstance(k, bytes) else '' for k in admin_keys]:
                    is_admin = True

                node.update_pki_status(key_bytes, is_admin=is_admin)

        # Update state machine with live data
        if node._state_machine is not None:
            node._state_machine.record_response(snr=node.snr)

        # Favorites (BaseUI 2.7+)
        if mesh_node.get('isFavorite', False):
            node.is_favorite = True
            node.favorite_updated = datetime.now()

        return node

    @staticmethod
    def _resolve_heard(heard: Any) -> Tuple[Optional[datetime], bool]:
        """Derive ``(last_seen, is_online)`` from a source-supplied heard-time.

        Mirrors ``from_meshtastic``'s ``lastHeard`` handling (finding-C class):
        ``None`` means a LIVE event we are hearing right now → (now, True); a
        ``datetime``, epoch-seconds, or ISO-8601 string heard-time (the known
        MeshCore shape, Issue #51) is honoured, deriving ``is_online`` from
        age vs the NOC online window so a *stale* stored record is not mapped
        to "online / 0s ago" (honest_failure_modes #1). A future/forged stamp
        is treated as "unknown, heard now" rather than letting the age go
        negative → "online forever". A genuinely UNPARSEABLE heard-time is
        the can't-attribute leg → (None, False): the source claimed a
        heard-time we cannot read, which must not become "heard now"
        (2026-07-26 review C4).
        """
        if heard is None:
            return datetime.now(), True
        if isinstance(heard, datetime):
            ts = heard.timestamp()
        elif isinstance(heard, (int, float)) and not isinstance(heard, bool) and heard > 0:
            ts = float(heard)
        elif isinstance(heard, str):
            dt = _dt_from_iso(heard.strip().replace("Z", "+00:00"))
            if dt is None:
                return None, False    # garbage string — cannot attribute
            ts = dt.timestamp()
        else:
            return None, False        # unparseable → cannot attribute
        age = datetime.now().timestamp() - ts
        if age < -_LASTHEARD_FUTURE_SKEW_S:
            return datetime.now(), True    # future/skewed clock — don't trust it
        # Same single NOC "online" window every network derives against
        # (test-pinned to NodeTracker.OFFLINE_THRESHOLD, hfm #5).
        return datetime.fromtimestamp(ts), age < MESHTASTIC_ONLINE_THRESHOLD_S

    @classmethod
    def from_meshcore(cls, advertisement: Any, **kwargs) -> 'UnifiedNode':
        """
        Create from MeshCore advertisement or contact data.

        MeshCore nodes are identified by their Ed25519 public key prefix.
        Advertisements include node name, role, and optionally position.

        Args:
            advertisement: MeshCore advertisement event payload (dict or object).
                          Expected fields: adv_name/name, public_key/pubkey_prefix,
                          role, lat, lon, hops, rssi, snr, battery.
            **kwargs: Override fields (e.g., is_local=True).
        """
        # Extract fields from dict or object
        if isinstance(advertisement, dict):
            adv_name = advertisement.get('adv_name', '') or advertisement.get('name', '')
            raw_key = advertisement.get('public_key', b'') or advertisement.get('pubkey_prefix', '')
            role = advertisement.get('role', 'client')
            lat = advertisement.get('lat', 0) or advertisement.get('latitude', 0)
            lon = advertisement.get('lon', 0) or advertisement.get('longitude', 0)
            hops = advertisement.get('hops', 0)
            rssi_val = advertisement.get('rssi')
            snr_val = advertisement.get('snr')
            battery = advertisement.get('battery')
        else:
            adv_name = getattr(advertisement, 'adv_name', '') or getattr(advertisement, 'name', '')
            raw_key = getattr(advertisement, 'public_key', b'') or getattr(advertisement, 'pubkey_prefix', '')
            role = getattr(advertisement, 'role', 'client')
            lat = getattr(advertisement, 'lat', 0) or getattr(advertisement, 'latitude', 0)
            lon = getattr(advertisement, 'lon', 0) or getattr(advertisement, 'longitude', 0)
            hops = getattr(advertisement, 'hops', 0)
            rssi_val = getattr(advertisement, 'rssi', None)
            snr_val = getattr(advertisement, 'snr', None)
            battery = getattr(advertisement, 'battery', None)

        # Normalize public key to hex prefix
        if isinstance(raw_key, bytes):
            pubkey_hex = raw_key.hex()[:12]
        else:
            pubkey_hex = str(raw_key)[:12] if raw_key else ''

        if not pubkey_hex:
            pubkey_hex = 'unknown'

        node_id = f"meshcore:{pubkey_hex}"
        display_name = adv_name or f"MC-{pubkey_hex[:6]}"

        node = cls(
            id=node_id,
            network="meshcore",
            name=display_name,
            short_name=display_name[:4],
            # adv_name is the node's own advertisement — self-reported (W1,
            # same rule as the RNS/Meshtastic legs); the MC-<hash> fallback is
            # a placeholder and stays non-authoritative.
            name_is_self_reported=bool(adv_name),
            meshcore_pubkey=pubkey_hex,
            meshcore_role=str(role) if role else 'client',
            meshcore_hops=int(hops) if hops else None,
            role=str(role) if role else None,
            **kwargs,
        )

        # Position
        if lat and lon:
            node.position = Position(
                latitude=float(lat),
                longitude=float(lon),
                timestamp=datetime.now(),
            )

        # Radio metrics
        if snr_val is not None:
            node.snr = float(snr_val)
        if rssi_val is not None:
            node.rssi = int(rssi_val)
        if hops:
            node.hops = int(hops)

        # Telemetry (battery if available)
        if battery is not None:
            node.telemetry = Telemetry(
                battery_level=int(battery),
                timestamp=datetime.now(),
            )

        # Honour a heard-time when the source carries one. `from_meshcore`
        # accepts BOTH a live advertisement (no heard-time → we ARE hearing it
        # now) AND stored contact data (carries `last_seen` — e.g. the MeshCore
        # contact list). Hard-coding now()/is_online=True marked every swept
        # contact "online / 0s ago" the moment a contact-sweep caller existed —
        # finding-C's defect class (honest_failure_modes #1). No production
        # caller sweeps contacts today, so this closes it before one does.
        if isinstance(advertisement, dict):
            heard = advertisement.get('last_seen') or advertisement.get('last_heard')
        else:
            heard = (getattr(advertisement, 'last_seen', None)
                     or getattr(advertisement, 'last_heard', None))
        node.last_seen, node.is_online = cls._resolve_heard(heard)

        # Update state machine
        if node._state_machine is not None:
            node._state_machine.record_response(snr=node.snr)

        return node

    @classmethod
    def from_rns(cls, rns_hash: bytes, name: str = "", app_data: bytes = None,
                 service_info: Any = None, aspect: str = None) -> 'UnifiedNode':
        """Create from RNS announce/discovery data.

        Parses announce app_data which may contain:
        - Display name (first portion of app_data)
        - Telemetry data including position (msgpack encoded, if present)

        Supports multiple RNS service types:
        - LXMF (Sideband, NomadNet messaging)
        - Nomad Network pages
        - Generic services

        Args:
            rns_hash: 16-byte destination hash
            name: Optional display name override
            app_data: Raw announce app_data bytes
            service_info: Optional ServiceInfo from RNS service registry
            aspect: Optional aspect filter string (e.g., "lxmf.delivery")
        """
        hash_hex = rns_hash.hex()

        node = cls(
            id=f"rns_{hash_hex[:16]}",
            network="rns",
            name=name or hash_hex[:8],
            short_name=hash_hex[:4].upper(),
            rns_hash=rns_hash,
        )

        # Use service registry if available and service_info provided
        if RNS_SERVICES_AVAILABLE and service_info is not None:
            # Extract data from ServiceInfo
            if service_info.display_name:
                node.name = service_info.display_name
                # The node named itself — this outranks any cached placeholder
                # or a name recorded by an older, buggier parser. BUT only a
                # STRUCTURED parse earns that authority: a heuristic byte-scan
                # "name" (the mojibake mechanism) may fill an empty slot,
                # never correct a good one (2026-07-21 review W2).
                node.name_is_self_reported = bool(
                    getattr(service_info, "display_name_is_parsed", True))
            if service_info.latitude is not None and service_info.longitude is not None:
                lat, lon = service_info.latitude, service_info.longitude
                if -90 <= lat <= 90 and -180 <= lon <= 180:
                    node.position = Position(
                        latitude=lat,
                        longitude=lon,
                        altitude=service_info.altitude or 0.0,
                        timestamp=datetime.now()
                    )
                    logger.debug(f"RNS node {hash_hex[:8]} has position: {lat:.4f}, {lon:.4f}")
            if service_info.battery is not None:
                node.telemetry.battery_level = service_info.battery

            # Store service info
            node.service_type = service_info.service_type.name if hasattr(service_info.service_type, 'name') else str(service_info.service_type)
            node.service_aspect = service_info.aspect
            node.service_capabilities = list(service_info.capabilities)

        elif app_data and len(app_data) > 0:
            # Fallback to legacy parsing if service registry not available
            parsed = cls._parse_lxmf_app_data(app_data)
            if parsed:
                if parsed.get("display_name"):
                    node.name = parsed["display_name"]
                    # Same provenance rule as the registry path (W1): a name
                    # actually parsed from the node's own announce is
                    # self-reported even when the registry is unavailable.
                    node.name_is_self_reported = True
                if parsed.get("latitude") is not None and parsed.get("longitude") is not None:
                    lat = parsed["latitude"]
                    lon = parsed["longitude"]
                    if -90 <= lat <= 90 and -180 <= lon <= 180:
                        node.position = Position(
                            latitude=lat,
                            longitude=lon,
                            altitude=parsed.get("altitude", 0.0),
                            timestamp=datetime.now()
                        )
                        logger.debug(f"RNS node {hash_hex[:8]} has position: {lat:.4f}, {lon:.4f}")

        # Store aspect even without full service info
        if aspect and not node.service_aspect:
            node.service_aspect = aspect

        node.last_seen = datetime.now()
        return node

    @classmethod
    def _parse_lxmf_app_data(cls, app_data: bytes) -> dict:
        """Parse LXMF announce app_data to extract name and telemetry.

        LXMF app_data format (Sideband/NomadNet):
        - Display name as UTF-8 string (variable length)
        - Optional msgpack-encoded telemetry dict after the name

        Returns dict with: display_name, latitude, longitude, altitude, etc.
        """
        result = {}
        msgpack_start = -1

        try:
            # First, find where msgpack telemetry starts (if present)
            # Scan for msgpack dict marker (fixmap: 0x80-0x8f, map16: 0xde, map32: 0xdf)
            for i in range(len(app_data)):
                byte = app_data[i]
                if byte >= 0x80 and byte <= 0x8f:  # fixmap (up to 15 entries)
                    msgpack_start = i
                    break
                elif byte == 0xde or byte == 0xdf:  # map16 or map32
                    msgpack_start = i
                    break

            # Extract display name from bytes BEFORE msgpack (or entire data if no msgpack)
            name_bytes = app_data[:msgpack_start] if msgpack_start > 0 else app_data
            if len(name_bytes) > 0 and len(name_bytes) < 128:
                try:
                    decoded = name_bytes.decode('utf-8', errors='ignore').strip('\x00').strip()
                    if decoded and len(decoded) >= 2:
                        # Filter to printable characters only
                        clean_name = ''.join(c for c in decoded if c.isprintable())
                        if clean_name:
                            result["display_name"] = clean_name[:64]
                except UnicodeDecodeError:
                    pass

            # Parse msgpack telemetry if found
            if msgpack_start >= 0 and _HAS_MSGPACK:
                try:
                    telemetry = _msgpack.unpackb(app_data[msgpack_start:], raw=False, strict_map_key=False)
                    if isinstance(telemetry, dict):
                        cls._extract_telemetry(telemetry, result)
                except Exception:
                    # Invalid msgpack data - ignore
                    pass

        except Exception as e:
            logger.debug(f"Error parsing LXMF app_data: {e}")

        return result

    @classmethod
    def _extract_telemetry(cls, telemetry: dict, result: dict):
        """Extract position and other telemetry from parsed msgpack dict.

        Sideband telemetry keys (from Sideband source):
        - 'latitude' or 'lat': GPS latitude
        - 'longitude' or 'lon' or 'lng': GPS longitude
        - 'altitude' or 'alt': GPS altitude
        - 'speed': Speed in km/h
        - 'heading': Compass heading
        - 'accuracy': GPS accuracy in meters
        """
        # Position extraction with multiple key formats
        lat = telemetry.get('latitude') or telemetry.get('lat')
        lon = telemetry.get('longitude') or telemetry.get('lon') or telemetry.get('lng')
        alt = telemetry.get('altitude') or telemetry.get('alt') or 0.0

        if lat is not None and lon is not None:
            try:
                result['latitude'] = float(lat)
                result['longitude'] = float(lon)
                result['altitude'] = float(alt) if alt else 0.0
            except (TypeError, ValueError):
                pass

        # Other telemetry fields
        if 'speed' in telemetry:
            try:
                result['speed'] = float(telemetry['speed'])
            except (TypeError, ValueError):
                pass

        if 'battery' in telemetry:
            try:
                result['battery'] = int(telemetry['battery'])
            except (TypeError, ValueError):
                pass
