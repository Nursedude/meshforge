#!/usr/bin/env python3
"""
Gateway Bridge CLI

Simple command-line interface to run the RNS-Meshtastic bridge.
Used by launcher_tui.py and can be run directly.
"""

import sys
import signal
import logging
import time
from pathlib import Path

# Add parent directory to path for imports
sys.path.insert(0, str(Path(__file__).parent.parent))

from gateway import (
    RNSMeshtasticBridge,
    GatewayConfig,
    MeshtasticPresetBridge,
    create_mesh_bridge,
)
from utils.service_check import check_service, check_port
from gateway.config import RNS_TRANSPORT_REMOVED  # shared with validate_bridge_mode
from gateway.mqtt_downlink_inject import format_downlink_line  # one line format (TUI reads it)
from utils.sandbox_check import assert_writable_or_exit, meshforge_writable_paths

# Setup logging — use canonical logging_config (avoids basicConfig conflicts)
from utils.logging_config import setup_logging, get_logger
setup_logging(level=logging.INFO)
logger = get_logger('gateway.cli')

# Exit code for "the config itself is wrong" (refused load, bridge conflicts):
# retrying cannot fix it, so contrib/systemd/meshforge-gateway.service.in
# lists it in RestartPreventExitStatus= (test-pinned together).
EXIT_CONFIG_REFUSED = 2

# Metrics server instance (auto-started with gateway)
_metrics_server = None


def migrate_legacy_bridge_mode(config: GatewayConfig) -> list:
    """Reconcile a legacy bridge_mode-as-gate config to the composable-bridges model.

    Pre-refactor, ``bridge_mode`` was a single-choice selector that the CLI
    used to pick which bridge to instantiate. The post-refactor model gates
    each bridge on its own section (``mesh_bridge.enabled`` etc.) plus
    ``rns_bridge_enabled`` for the default RNS<->Meshtastic bridge.

    Existing deployments have e.g. ``bridge_mode="mesh_bridge"`` with
    ``mesh_bridge.enabled=False`` — previously the CLI auto-corrected at
    runtime. This helper migrates forward: if the user's stated mode
    implies a section they haven't explicitly enabled, enable it in-place
    and return a human-readable warning so they see the migration happened.

    Returns a list of warning strings (empty if nothing to migrate).
    """
    warnings_out = []
    mode = (config.bridge_mode or "").lower()

    # Legacy "mesh_bridge" mode: the user meant to run the Meshtastic preset
    # bridge. If they haven't flipped mesh_bridge.enabled, do it for them.
    if mode == "mesh_bridge" and not config.mesh_bridge.enabled:
        config.mesh_bridge.enabled = True
        warnings_out.append(
            "bridge_mode='mesh_bridge' but mesh_bridge.enabled=false — "
            "auto-enabled. (Composable-bridges migration: prefer setting "
            "mesh_bridge.enabled=true explicitly in gateway.json.)"
        )

    # "rns_transport" mode is NOT auto-enabled any more: the transport was
    # removed (see RNS_TRANSPORT_REMOVED) and validate_bridge_conflicts
    # refuses a config that still asks for it.

    # Pure mesh_bridge deployments that want to run WITHOUT the RNS bridge
    # have to opt out explicitly via rns_bridge_enabled=false. We don't
    # infer that from bridge_mode because "mesh_bridge" alone doesn't say
    # whether the user also wants RNS — keep both enabled by default.

    return warnings_out




def resolve_bridges(config: GatewayConfig) -> list:
    """Return the ordered list of bridges this gateway should run.

    Each entry is a dict ``{name, label, builder}`` where ``builder`` is a
    zero-arg callable returning a started-ready bridge instance. The order
    matters for startup (we start earlier entries first) and for shutdown
    (we stop in reverse).
    """
    bridges = []

    if config.rns_bridge_enabled:
        bridges.append({
            "name": "rns_bridge",
            "label": "RNS <-> Meshtastic Message Bridge",
            "builder": lambda cfg=config: RNSMeshtasticBridge(cfg),
        })

    if config.mesh_bridge.enabled:
        bridges.append({
            "name": "mesh_bridge",
            "label": "Meshtastic Preset Bridge (cross-preset)",
            "builder": lambda cfg=config: create_mesh_bridge(cfg),
        })

    return bridges


def validate_bridge_conflicts(config: GatewayConfig, bridges: list) -> list:
    """Return list of human-readable config-error strings — empty list means OK.

    Design goal (per operator request): the gateway refuses to start if the
    config is internally inconsistent. No silent fallback, no "auto-correct
    to message_bridge" surprises — the operator either fixes the config or
    the service exits.
    """
    errs = []

    # Checked BEFORE the empty-bridges return: a config whose only leg was
    # rns_transport must say WHY it has no bridge, not just that it has none.
    mode = (config.bridge_mode or "").lower()
    if config.rns_transport_legacy_enabled or mode == "rns_transport":
        errs.append(RNS_TRANSPORT_REMOVED)

    if not bridges:
        errs.append(
            "No bridges enabled. At least one of: rns_bridge_enabled=true "
            "or mesh_bridge.enabled=true must be set in gateway.json."
        )
        return errs  # nothing else to validate

    # Self-conflict inside mesh_bridge: two serial interfaces on the same
    # device path would try to open /dev/ttyUSB0 twice and the second fails.
    if config.mesh_bridge.enabled:
        p = config.mesh_bridge.primary
        s = config.mesh_bridge.secondary
        p_ct = (p.connection_type or "").lower()
        s_ct = (s.connection_type or "").lower()
        if (p_ct == "serial" and s_ct == "serial"
                and p.serial_device and p.serial_device == s.serial_device):
            errs.append(
                f"mesh_bridge primary and secondary both point to "
                f"serial_device={p.serial_device}. Each radio must have a "
                "distinct device path."
            )

    # Secondary serial device that does not exist: caught here as a hard
    # refusal rather than at runtime.
    if config.mesh_bridge.enabled:
        import os
        s = config.mesh_bridge.secondary
        s_ct = (s.connection_type or "").lower()
        if s_ct == "serial" and s.serial_device and not os.path.exists(s.serial_device):
            errs.append(
                f"mesh_bridge.secondary.serial_device={s.serial_device} does "
                "not exist. Attach the USB Meshtastic device or fix the path."
            )

    # Malformed channel allow-list: a typo here would silently bridge the
    # wrong channels (e.g. a secondary's ch0 onto the primary's public ch0),
    # so refuse to start rather than guess.
    if config.mesh_bridge.enabled:
        from gateway.config import validate_channel_list
        for err in validate_channel_list(
                config.mesh_bridge.channels, "mesh_bridge.channels"):
            errs.append(str(err))

    return errs


def preflight_checks(config: GatewayConfig) -> bool:
    """
    Run pre-flight service checks before starting the bridge.
    Returns True if all required services are available.
    """
    print("\n--- Pre-flight Checks ---")
    all_ok = True

    # Check Meshtastic daemon
    mesh_host = config.meshtastic.host if config else "localhost"
    mesh_port = config.meshtastic.port if config else 4403

    print(f"Checking meshtasticd ({mesh_host}:{mesh_port})...", end=" ")
    if check_port(mesh_port, mesh_host, timeout=2.0):
        print("✓ Available")
    else:
        print("✗ NOT AVAILABLE")
        status = check_service('meshtasticd')
        print(f"  {status.message}")
        print(f"  Fix: {status.fix_hint}")
        all_ok = False

    # Check RNS daemon (if RNS mode enabled)
    bridge_mode = config.bridge_mode if config else "message_bridge"
    if bridge_mode == "message_bridge":
        print("Checking rnsd...", end=" ")
        rns_status = check_service('rnsd')
        if rns_status.available:
            print("✓ Available")
        else:
            print("✗ NOT AVAILABLE")
            print(f"  {rns_status.message}")
            print(f"  Fix: {rns_status.fix_hint}")
            all_ok = False

    # Check second Meshtastic if mesh_bridge mode
    if bridge_mode == "mesh_bridge" and config and config.mesh_bridge.enabled:
        sec = config.mesh_bridge.secondary
        if (sec.connection_type or "").lower() == "serial":
            device = sec.serial_device or "(auto-detect)"
            print(f"Checking secondary Meshtastic (serial {device})...", end=" ")
            import os
            if not sec.serial_device or os.path.exists(sec.serial_device):
                print("✓ Available")
            else:
                print("✗ NOT AVAILABLE")
                print(f"  Device path missing: {sec.serial_device}")
                print(f"  Fix: attach USB Meshtastic device; confirm /dev path")
                all_ok = False
        else:
            print(f"Checking secondary meshtasticd ({sec.host}:{sec.port})...", end=" ")
            if check_port(sec.port, sec.host, timeout=2.0):
                print("✓ Available")
            else:
                print("✗ NOT AVAILABLE")
                print(f"  Secondary Meshtastic daemon not reachable")
                print(f"  Fix: Start second meshtasticd on port {sec.port}")
                all_ok = False

    print("-------------------------\n")
    return all_ok


def _is_mesh_dialect(status: dict) -> bool:
    """True when this status speaks MeshBridge's primary/secondary vocabulary."""
    return (isinstance(status.get("primary"), dict)
            and isinstance(status.get("secondary"), dict))


def _is_rns_dialect(status: dict) -> bool:
    """True when this status speaks RNSMeshtasticBridge's vocabulary.

    Membership, not truthiness — a present-and-False key is a reading, an
    absent key is not.
    """
    return ("meshtastic_connected" in status
            or "rns_connected" in status
            or "rns_via_rnsd" in status)


def _link_legs(status: dict):
    """``[(label, connected)]`` in the bridge's OWN dialect, or None if unknown.

    ``None`` means CANNOT OBSERVE — never "down".

    Bridges do not share a status vocabulary: RNSMeshtasticBridge reports
    ``meshtastic_connected``/``rns_connected``, MeshBridge reports
    ``primary``/``secondary`` sub-dicts. Reading one dialect against the other
    turns a MISSING key into False and prints "disconnected" — a fault claim
    manufactured out of absence (honest_failure_modes #1). Measured on moc
    2026-08-03: the cross-preset bridge reported "Meshtastic: disconnected /
    Messages bridged: 0" while its journal showed both legs connected and real
    SHORT_TURBO traffic crossing.

    Every branch below is reachable only from a key that is actually PRESENT.
    """
    if _is_mesh_dialect(status):
        out = []
        for leg in ("primary", "secondary"):
            info = status.get(leg) or {}
            out.append((str(info.get("preset") or leg), bool(info.get("connected"))))
        return out

    legs = []
    if "meshtastic_connected" in status:
        legs.append(("Meshtastic", bool(status.get("meshtastic_connected"))))
    if "rns_connected" in status or "rns_via_rnsd" in status:
        legs.append(("RNS", bool(status.get("rns_connected")
                                 or status.get("rns_via_rnsd"))))
    return legs or None


def _format_counts(stats: dict) -> list:
    """Bridged-message lines in the stats' own dialect; [] if unreadable.

    Printing 0 for a counter you cannot read is the same lie as printing
    "disconnected" for a link you cannot see — say nothing instead.
    """
    if ("messages_primary_to_secondary" in stats
            or "messages_secondary_to_primary" in stats):
        p2s = stats.get("messages_primary_to_secondary", 0)
        s2p = stats.get("messages_secondary_to_primary", 0)
        return [f"Messages bridged: {p2s + s2p} (P->S: {p2s}, S->P: {s2p})"]

    if "messages_mesh_to_rns" in stats or "messages_rns_to_mesh" in stats:
        m2r = stats.get('messages_mesh_to_rns', 0)
        r2m = stats.get('messages_rns_to_mesh', 0)
        lines = [f"Messages bridged: {m2r + r2m} (M->R: {m2r}, R->M: {r2m})"]
        # Hardening D triplet — surfaces "tried but didn't deliver" so a
        # silent stall (queue full / channel deployment gap) doesn't hide
        # behind the legacy single delivered counter.
        m2r_a = stats.get('mesh_to_rns_attempted', 0)
        m2r_d = stats.get('mesh_to_rns_dropped', 0)
        r2m_a = stats.get('rns_to_mesh_attempted', 0)
        r2m_d = stats.get('rns_to_mesh_dropped', 0)
        if m2r_a or r2m_a:
            # A requeued M->R message is PENDING until the queue reports its
            # outcome (_m2r_accounting) — name the gap, never leave it bare.
            # Appended AFTER the R->M triplet: two parsers anchor on it.
            m2r_pending = max(0, m2r_a - stats.get('mesh_to_rns_delivered', m2r)
                              - m2r_d)
            lines.append(
                f"  attempted/delivered/dropped — "
                f"M->R: {m2r_a}/{m2r}/{m2r_d}  "
                f"R->M: {r2m_a}/{r2m}/{r2m_d}"
                + (f"  (M->R pending: {m2r_pending})" if m2r_pending else "")
            )
        return lines

    return []


def _meshtastic_leg(status: dict) -> str:
    """The Meshtastic leg word(s) for an RNS-dialect status.

    ``meshtastic_connected`` alone is the MQTT BROKER session in mqtt_bridge
    mode; it read "connected" for 30 min while moc3's meshtasticd was stopped
    (2026-10-02). When the handler also reports ``meshtastic_radio``, the leg
    is connected only if BOTH answer. Leading word stays connected|disconnected
    so line consumers keep parsing.
    """
    if not status.get('meshtastic_connected'):
        return "disconnected"
    radio = status.get('meshtastic_radio')
    if not isinstance(radio, dict):
        return "connected"
    endpoint = radio.get('endpoint', '?')
    if radio.get('reachable') is True:
        return "connected"
    if radio.get('reachable') is False:
        return f"disconnected (MQTT broker up; meshtasticd not answering at {endpoint})"
    return f"connected to MQTT broker; meshtasticd UNKNOWN at {endpoint}"


def print_status(status: dict):
    """Print bridge status."""
    running = status.get('running', False)

    print(f"\n{'='*50}")
    print(f"Gateway Status: {'RUNNING' if running else 'STOPPED'}")

    if _is_mesh_dialect(status):
        for label, ok in _link_legs(status):
            print(f"{label}: {'connected' if ok else 'disconnected'}")
    elif _is_rns_dialect(status):
        # Legacy wording preserved verbatim — field tooling and log consumers
        # match on these exact lines.
        mesh = _meshtastic_leg(status)
        if status.get('rns_connected'):
            rns = "connected"
        elif status.get('rns_via_rnsd'):
            rns = "via rnsd (transport handled by rnsd)"
        else:
            rns = "disconnected"
        print(f"Meshtastic: {mesh}")
        print(f"RNS: {rns}")
    else:
        print("Link state: unknown (unrecognized bridge status shape)")

    stats = status.get('statistics', {})
    if stats:
        for line in _format_counts(stats):
            print(line)
    if status.get('downlink'):
        print(format_downlink_line(status['downlink']))

    node_stats = status.get('node_stats', {})
    if node_stats:
        print(f"Nodes tracked: {node_stats.get('total', 0)}")

    print(f"{'='*50}")
    print("Press Ctrl+C to stop and return to menu\n")


def _bridge_is_ready(instance) -> bool:
    """Return True when every link this bridge actually reports is up.

    Reads the bridge's own dialect via _link_legs, so a bridge with no RNS
    side is judged on the legs it HAS rather than on an RNS key it never
    emits. Before 2026-08-03 this read ``meshtastic_connected`` unconditionally,
    so MeshBridge — which reports primary/secondary — evaluated bool(None) and
    could never become ready. On moc that was masked by the ``any()`` at the
    call site (rns_bridge reported ready); a pure cross-preset box waited out
    the full startup window every start.

    An unrecognized status shape stays not-ready: the caller's wait is bounded,
    and claiming readiness for a bridge we cannot observe would be the same
    absence-as-fact error in the other direction.
    """
    if not hasattr(instance, "get_status"):
        return True
    status = instance.get_status() or {}
    legs = _link_legs(status)
    if legs is None:
        return False
    return all(ok for _, ok in legs)


def print_multi_status(instances):
    """Print per-bridge status block(s). Falls back to the legacy
    print_status() when only one bridge is running to keep existing
    log consumers/field-testing tooling working."""
    if len(instances) == 1:
        print_status(instances[0].get_status())
        return

    print(f"\n{'='*50}")
    print(f"Gateway Status: RUNNING ({len(instances)} bridges)")
    for inst in instances:
        status = inst.get_status() if hasattr(inst, "get_status") else {}
        label = getattr(inst, "_bridge_label", getattr(inst, "_bridge_name", "bridge"))
        print(f"  [{label}]")
        if _is_mesh_dialect(status):
            legs = "   ".join(
                f"{leg_label}: {'connected' if ok else 'disconnected'}"
                for leg_label, ok in _link_legs(status)
            )
            print(f"    {legs}")
        elif _is_rns_dialect(status):
            mesh = _meshtastic_leg(status)
            if status.get("rns_connected"):
                rns = "connected"
            elif status.get("rns_via_rnsd"):
                rns = "via rnsd"
            else:
                rns = "disconnected"
            print(f"    Meshtastic: {mesh}   RNS: {rns}")
        else:
            print("    Link state: unknown (unrecognized bridge status shape)")
        stats = status.get("statistics", {}) or {}
        if stats:
            # Same renderer as print_status — one counter vocabulary, not two
            # copies to drift (honest_failure_modes #5). Continuation lines
            # carry their own leading spaces, so a flat 4-space prefix keeps
            # the relative indent.
            for line in _format_counts(stats):
                print(f"    {line}")
        if status.get("downlink"):
            print(f"    {format_downlink_line(status['downlink'])}")
    print(f"{'='*50}")
    print("Press Ctrl+C to stop and return to menu\n")


def on_message(msg):
    """Callback for each message the bridge took in. It runs BEFORE the
    routing: a message refused a moment later logged "Message bridged", with
    a private text's first words (live 2026-12-23). So: received, no text.

    Handles both message shapes: rns_bridge's BridgedMessage
    (source_network) and mesh_bridge's BridgedMeshMessage (source_preset).
    """
    source = (getattr(msg, "source_network", None)
              or getattr(msg, "source_preset", None) or "?")
    logger.info(f"Message received: from {source}, "
                f"{len(msg.content or '')} characters")


def main():
    """Main entry point."""
    global _metrics_server

    print("\n" + "="*50)
    print("  MeshForge Gateway Bridge")
    print("="*50)

    # Heap-attribution diagnostic (2026-08-02 gateway memory-growth arc).
    # Inert unless MESHFORGE_TRACEMALLOC is set (see utils/tracemalloc_probe).
    # Armed here — before any bridge is constructed — so construction-time
    # allocations are traced too.
    from utils.tracemalloc_probe import maybe_start_from_env
    if maybe_start_from_env():
        print("  tracemalloc probe: ACTIVE (MESHFORGE_TRACEMALLOC set)")

    # Sandbox preflight (Issue #58/#60 class). When systemd's
    # ProtectHome=read-only + ReadWritePaths= drift from the directories the
    # gateway actually writes, we want to fail at startup with a precise
    # operator-actionable error rather than hours later in an LXMF callback
    # exception. rns_client=True probes /etc/reticulum/storage too — the
    # gateway is a shared-instance RNS client and writes assembled Resources
    # there; the 2026-06-20 wx-total-loss EROFS slipped past this very preflight
    # (D2) because it probed only the home buckets, blind to the RNS write
    # target. Deriving that path from the ReticulumPaths SSOT closes the class.
    # See utils/sandbox_check.py and persistent_issues #58/#60.
    assert_writable_or_exit(
        "meshforge-gateway", meshforge_writable_paths(rns_client=True))

    # No gateway.json at all is the same class as a refused one: load() would
    # hand back DEFAULTS (no load_error) and this unit would run a bridge the
    # operator never configured. REL-1 stranger drill 46821821539 (12-02):
    # configure_gateway.sh had failed, the unit started anyway, the journal
    # said "Config loaded from" a file that did not exist, and systemd
    # restarted it every 5 s. EXIT_CONFIG_REFUSED stops that loop.
    config_path = GatewayConfig.get_config_path()
    if not config_path.exists():
        msg = (f"REFUSING to start: no gateway config at {config_path}. "
               f"Run: sudo scripts/configure_gateway.sh (or the TUI: Gateway "
               f"Bridge > Save Configuration), then restart meshforge-gateway.")
        logger.error(msg)
        print(f"\nCONFIG ERROR — gateway will not start:\n  {msg}")
        sys.exit(EXIT_CONFIG_REFUSED)

    # Load config
    loaded = False
    try:
        config = GatewayConfig.load()
        loaded = True
    except Exception as e:
        print(f"\nWarning: Could not load config, using defaults: {e}")
        config = GatewayConfig()  # Use default config, not None

    # load() returns DEFAULTS marked with load_error when gateway.json exists
    # but was refused (unparseable, or written by a newer MeshForge — 1.0
    # gate 2). Starting on those runs a bridge the operator never configured
    # (no legs, default PSK). The launcher refuses since review S3
    # (2026-09-28); this is the path systemd actually runs.
    if config.load_error:
        msg = (f"REFUSING to start: {GatewayConfig.get_config_path()} was not "
               f"loaded ({config.load_error}). Fix or restore the file, or "
               f"reset it from the TUI: Gateway Bridge > Save Configuration.")
        logger.error(msg)
        print(f"\nCONFIG ERROR — gateway will not start:\n  {msg}")
        sys.exit(EXIT_CONFIG_REFUSED)
    # Only now is "loaded" true — printed earlier, the journal claimed a
    # refused file loaded one line before refusing it (2026-10-06 drill).
    if loaded:
        print(f"\nConfig loaded from: {GatewayConfig.get_config_path()}")

    # Migrate legacy bridge_mode-as-gate configs to the composable-bridges
    # model in-place, announcing any rewrites so operators see them.
    for warn_msg in migrate_legacy_bridge_mode(config):
        logger.warning(warn_msg)
        print(f"\nMIGRATION: {warn_msg}")

    # Resolve which bridges to start, validate conflicts before spinning
    # up any threads. Per operator request, refuse to start on any
    # inconsistency — no silent fallback.
    bridge_specs = resolve_bridges(config)
    conflicts = validate_bridge_conflicts(config, bridge_specs)
    if conflicts:
        print("\nCONFIG ERRORS — gateway will not start:")
        for c in conflicts:
            print(f"  - {c}")
        print("\nEdit ~/.config/meshforge/gateway.json and restart.")
        sys.exit(EXIT_CONFIG_REFUSED)

    bridge_names = [b["name"] for b in bridge_specs]
    print(f"  Bridges enabled: {', '.join(bridge_names)}")
    for spec in bridge_specs:
        print(f"    - {spec['label']}")

    # Pre-flight service checks (honors all enabled sections)
    if not preflight_checks(config):
        print("Pre-flight checks FAILED")
        print("Please start required services and try again.")
        sys.exit(1)

    # Instantiate all bridges. Short-circuit on any builder failure so we
    # don't end up with a half-built gateway where one bridge starts and
    # another crashed.
    instances = []
    for spec in bridge_specs:
        try:
            inst = spec["builder"]()
            inst._bridge_name = spec["name"]
            inst._bridge_label = spec["label"]
            instances.append(inst)
            logger.info(f"Created bridge: {spec['name']} ({spec['label']})")
        except Exception as e:
            logger.error(f"Failed to construct bridge {spec['name']}: {e}")
            print(f"\nERROR: could not construct bridge '{spec['name']}': {e}")
            sys.exit(1)

    # Register message callback on any bridge that supports it
    for inst in instances:
        if hasattr(inst, 'register_message_callback'):
            inst.register_message_callback(on_message)

    # Alias so the rest of main() (status / shutdown loops) can still
    # reference a single "bridge" when operating on the primary.
    bridge = instances[0]

    # Handle Ctrl+C
    import threading
    _stop_event = threading.Event()
    running = True

    def signal_handler(sig, frame):
        nonlocal running
        print("\n\nShutting down gateway...")
        running = False
        _stop_event.set()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Start every enabled bridge. If any fails, unwind and exit — we never
    # leave the process running with a partial bridge set.
    print("Starting gateway bridges...")
    started = []
    try:
        for inst in instances:
            if inst.start():
                started.append(inst)
                logger.info(f"Bridge started: {inst._bridge_name}")
            else:
                logger.error(f"Bridge failed to start: {inst._bridge_name}")
                print(f"Failed to start bridge: {inst._bridge_name}")
                print("Pre-flight passed but bridge failed - check logs for details")
                # Unwind the already-started ones before exiting
                for prev in reversed(started):
                    try:
                        prev.stop()
                    except Exception:
                        pass
                sys.exit(1)

        print(f"Gateway started successfully! ({len(started)} bridge(s) running)")

        # Publish the running bridges to the observation registry so the
        # :9090 status API (utils.meshcore_status_api) and any in-process
        # reader can see them. Before this, the live gateway shape never
        # set gateway_cli's singleton, so "is the bridge running?" read
        # False from inside the very process running it (roadmap 1e).
        from gateway.gateway_cli import register_bridges
        register_bridges(started)

        # RECLAIM the signal handlers. RNS.Reticulum.__init__ installs its own
        # SIGINT/SIGTERM handlers (RNS/Reticulum.py), and it is constructed
        # inside inst.start() above — i.e. AFTER the registration near the top
        # of main(). RNS's SIGTERM handler spawns its own shutdown and exits
        # the process, so this function's main loop never breaks and the
        # `finally:` block below — the only thing that calls inst.stop() —
        # never ran. Measured 2026-08-03: zero "Stopping bridge" lines across
        # 24 gateway starts in a day, and a direct SIGTERM killed the process
        # in under a second with no shutdown output at all.
        #
        # Consequence: no clean bridge shutdown, and the node cache was never
        # flushed on restart, so up to CACHE_SAVE_INTERVAL of node state was
        # lost every time.
        #
        # The handler stays deliberately trivial — it sets a flag and an event,
        # nothing more. Issue #61 was a SIGTERM deadlock caused by doing the
        # shutdown work on the signal path; the work belongs on the main
        # thread, in the finally block.
        signal.signal(signal.SIGINT, signal_handler)
        signal.signal(signal.SIGTERM, signal_handler)
        logger.debug("Signal handlers reclaimed after bridge start (RNS "
                     "installs its own during Reticulum init)")

        # Auto-start the Prometheus metrics server
        try:
            from utils.metrics_export import start_metrics_server
            _metrics_server = start_metrics_server(port=9090)
            print("Metrics server started on http://localhost:9090/metrics")
        except Exception as e:
            logger.debug(f"Metrics server not started: {e}")

        print("Press Ctrl+C to stop\n")

        # Wait for connections before showing initial status. We're ready
        # as soon as ANY bridge reports both its meshtastic and RNS sides
        # up — waiting for every bridge can hang startup on a slow radio.
        print("Waiting for connections...", end="", flush=True)
        for _ in range(10):
            if not running:
                break
            if any(_bridge_is_ready(inst) for inst in started):
                break
            time.sleep(1)
            print(".", end="", flush=True)
        print()

        # Print initial status for every bridge
        print_multi_status(started)

        # Main loop - print status every 30 seconds
        last_status = time.time()
        while running:
            _stop_event.wait(1)
            if _stop_event.is_set():
                break

            if time.time() - last_status > 30:
                print_multi_status(started)
                last_status = time.time()

    except Exception as e:
        logger.error(f"Bridge error: {e}")
        import traceback
        traceback.print_exc()

    finally:
        # Registry first: a reader that races the shutdown must see "no
        # bridge" rather than a half-stopped one.
        try:
            from gateway.gateway_cli import clear_registered_bridges
            clear_registered_bridges()
        except Exception:
            pass

        # Stop metrics server if running
        if _metrics_server:
            try:
                _metrics_server.stop()
                logger.debug("Metrics server stopped")
            except Exception:
                pass
            _metrics_server = None

        # Stop all bridges that successfully started, in reverse order.
        if started:
            print("Stopping gateway bridges...")
            for inst in reversed(started):
                try:
                    inst.stop()
                    logger.info(f"Bridge stopped: {inst._bridge_name}")
                except Exception as e:
                    logger.debug(f"stop({inst._bridge_name}) error: {e}")
            print("Gateway stopped.")
        else:
            print("Gateway was not started.")


if __name__ == '__main__':
    main()
