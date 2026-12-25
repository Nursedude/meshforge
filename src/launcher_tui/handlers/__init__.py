"""
TUI Command Handlers — Registry-based dispatch replacements for mixins.

Each module in this package contains one handler class that implements
the CommandHandler protocol from handler_protocol.py.

Usage:
    from handlers import get_all_handlers
    for handler_cls in get_all_handlers():
        registry.register(handler_cls())
"""

from typing import List, Type


def get_all_handlers() -> List[Type]:
    """Return all handler classes for registration.

    New handlers are added here as mixins are converted.
    Import is deferred to avoid circular dependencies.
    """
    handlers: List[Type] = []

    # Phase 1 pilot handlers
    from handlers.latency import LatencyHandler
    from handlers.amateur_radio import AmateurRadioHandler
    from handlers.analytics import AnalyticsHandler
    from handlers.rf_tools import RFToolsHandler
    from handlers.moc_analysis import MOCAnalysisHandler
    handlers.extend([
        LatencyHandler,
        AmateurRadioHandler,
        AnalyticsHandler,
        RFToolsHandler,
        MOCAnalysisHandler,
    ])

    # Batch 1 handlers
    from handlers.node_health import NodeHealthHandler
    from handlers.propagation import PropagationHandler
    from handlers.site_planner import SitePlannerHandler
    from handlers.sdr import SDRHandler
    from handlers.sdr_watch import SDRWatchHandler
    from handlers.link_quality import LinkQualityHandler
    from handlers.webhooks import WebhooksHandler
    from handlers.network_tools import NetworkToolsHandler
    # NanoVNA antenna analyzer (2026-09-15). Its driver spent months in the
    # unloaded plugins/ tree; this registration is what makes it reachable.
    from handlers.nanovna import NanoVNAHandler
    handlers.extend([
        NanoVNAHandler,
        NodeHealthHandler,
        PropagationHandler,
        SitePlannerHandler,
        SDRHandler,
        SDRWatchHandler,
        LinkQualityHandler,
        WebhooksHandler,
        NetworkToolsHandler,
    ])

    # Batch 2 handlers
    from handlers.favorites import FavoritesHandler
    from handlers.messaging import MessagingHandler
    from handlers.aredn import AREDNHandler
    from handlers.rnode import RNodeHandler
    from handlers.device_backup import BackupHandler
    from handlers.logs import LogsHandler
    from handlers.hardware import HardwareHandler
    from handlers.service_discovery import ServiceDiscoveryHandler
    handlers.extend([
        FavoritesHandler,
        MessagingHandler,
        AREDNHandler,
        RNodeHandler,
        BackupHandler,
        LogsHandler,
        HardwareHandler,
        ServiceDiscoveryHandler,
    ])

    # Batch 3 — previously converted handlers, now registered
    from handlers.channel_config import ChannelConfigHandler
    from handlers.gateway import GatewayHandler
    from handlers.radio_menu import RadioMenuHandler
    from handlers.settings import SettingsHandler
    from handlers.meshcore import MeshCoreHandler
    from handlers.updates import UpdatesHandler
    handlers.extend([
        ChannelConfigHandler,
        GatewayHandler,
        RadioMenuHandler,
        SettingsHandler,
        MeshCoreHandler,
        UpdatesHandler,
    ])

    # Batch 4 — dashboard, quick actions, emergency mode
    from handlers.dashboard import DashboardHandler
    from handlers.quick_actions import QuickActionsHandler
    from handlers.emergency_mode import EmergencyModeHandler
    handlers.extend([
        DashboardHandler,
        QuickActionsHandler,
        EmergencyModeHandler,
    ])

    # Batch 5 — topology, traffic inspector, tactical ops
    from handlers.topology import TopologyHandler
    from handlers.traffic_inspector import TrafficInspectorHandler
    from handlers.tactical_ops import TacticalOpsHandler
    handlers.extend([
        TopologyHandler,
        TrafficInspectorHandler,
        TacticalOpsHandler,
    ])

    # Batch 6 — RNS handlers (5 sub-handlers + thin dispatcher)
    from handlers.rns_config import RNSConfigHandler
    from handlers.rns_diagnostics import RNSDiagnosticsHandler
    from handlers.rns_interfaces import RNSInterfacesHandler
    from handlers.rns_monitor import RNSMonitorHandler
    from handlers.rns_sniffer import RNSSnifferHandler
    from handlers.rns_tools import RNSToolsHandler
    from handlers.rns_menu import RNSMenuHandler
    handlers.extend([
        RNSConfigHandler,
        RNSDiagnosticsHandler,
        RNSInterfacesHandler,
        RNSMonitorHandler,
        RNSSnifferHandler,
        RNSToolsHandler,
        RNSMenuHandler,
    ])

    # Batch 7 — service menu, MQTT, broker, web client
    from handlers.service_menu import ServiceMenuHandler
    from handlers.mqtt import MQTTHandler
    from handlers.broker import BrokerHandler
    from handlers.web_client import WebClientHandler
    handlers.extend([
        ServiceMenuHandler,
        MQTTHandler,
        BrokerHandler,
        WebClientHandler,
    ])

    # Batch 8 — AI tools, system tools, NomadNet, first run
    from handlers.ai_tools import AIToolsHandler
    from handlers.auto_review import AutoReviewHandler
    from handlers.db_audit import DBAuditHandler
    from handlers.security_check import SecurityCheckHandler
    from handlers.radio_account import RadioAccountHandler
    from handlers.compute_workers import ComputeWorkersHandler
    from handlers.platform_posture import PlatformPostureHandler
    from handlers.delivery import DeliveryHandler
    from handlers.system_tools import SystemToolsHandler
    from handlers.nomadnet import NomadNetHandler
    from handlers.first_run import FirstRunHandler
    handlers.extend([
        AIToolsHandler,
        AutoReviewHandler,
        DBAuditHandler,
        SecurityCheckHandler,
        RadioAccountHandler,
        ComputeWorkersHandler,
        PlatformPostureHandler,
        DeliveryHandler,
        SystemToolsHandler,
        NomadNetHandler,
        FirstRunHandler,
    ])

    # Batch 9 — meshtasticd service + radio (split) + inheritance cleanup
    from handlers.meshtasticd_config import MeshtasticdConfigHandler
    from handlers.meshtasticd_radio import MeshtasticdRadioHandler
    from handlers.meshtasticd_lora import MeshtasticdLoRaHandler
    from handlers.meshtasticd_mqtt import MeshtasticdDeviceMQTTHandler
    from handlers.meshtasticd_nodedb import MeshtasticdNodeDBHandler
    from handlers.meshtasticd_txpower import MeshtasticdTxPowerHandler
    from handlers.meshtasticd_channel_load import MeshtasticdChannelLoadHandler
    from handlers.rns_rnode_interference import RNodeInterferenceHandler
    handlers.extend([
        MeshtasticdConfigHandler,
        MeshtasticdRadioHandler,
        MeshtasticdLoRaHandler,
        MeshtasticdDeviceMQTTHandler,
        MeshtasticdNodeDBHandler,
        MeshtasticdTxPowerHandler,
        MeshtasticdChannelLoadHandler,
        RNodeInterferenceHandler,
    ])

    # Batch 10 — QA cleanup: about, daemon, reboot, diagnostics, config API
    from handlers.about import AboutHandler
    from handlers.daemon import DaemonHandler
    from handlers.reboot import RebootHandler
    from handlers.diagnostics import DiagnosticsHandler
    from handlers.config_api import ConfigAPIHandler
    handlers.extend([
        AboutHandler,
        DaemonHandler,
        RebootHandler,
        DiagnosticsHandler,
        ConfigAPIHandler,
    ])

    # Batch 11 — automation (auto-ping, auto-traceroute, auto-welcome)
    from handlers.automation import AutomationHandler
    handlers.append(AutomationHandler)

    # Batch 12 — TX load balancer (dual-radio)
    from handlers.load_balancer import LoadBalancerHandler
    handlers.append(LoadBalancerHandler)

    # Batch 13 — dual-radio failover setup
    from handlers.dual_radio_failover import DualRadioFailoverHandler
    handlers.append(DualRadioFailoverHandler)

    # Batch 14 — startup health (extracted from main.py for dispatcher principle)
    from handlers.startup_health import StartupHealthHandler
    handlers.append(StartupHealthHandler)

    # Batch 15 — mesh alerts + demo mode (meshing_around integration)
    from handlers.mesh_alerts import MeshAlertsHandler
    from handlers.demo import DemoHandler
    handlers.extend([
        MeshAlertsHandler,
        DemoHandler,
    ])

    # Batch 16 — extension management (meshing_around, future extensions)
    from handlers.extensions import ExtensionsHandler
    handlers.append(ExtensionsHandler)

    # Batch 17 — fleet backup & disaster recovery
    from handlers.fleet_backup import FleetBackupHandler
    handlers.append(FleetBackupHandler)

    # Batch 18 — gateway bridge pre-flight diagnostic
    from handlers.gateway_preflight import GatewayPreflightHandler
    handlers.append(GatewayPreflightHandler)

    # Batch 19 — end-to-end gateway RX test (MQTT probe -> RNS -> NomadNet)
    from handlers.test_gateway_rx import TestGatewayRxHandler
    handlers.append(TestGatewayRxHandler)

    # Batch 20 — Config Doctor (read-only per-box config drift audit)
    from handlers.config_doctor import ConfigDoctorHandler
    handlers.append(ConfigDoctorHandler)

    # Batch 21 — Fleet Health (T0 of cmd/diag/analyzer triad)
    from handlers.fleet_health import FleetHealthHandler, FleetWatchersHandler
    handlers.append(FleetHealthHandler)
    handlers.append(FleetWatchersHandler)

    # Batch 21b — Fleet Posture (declared state; declare/power off via fleet_power.py)
    from handlers.fleet_posture import FleetPostureHandler
    handlers.append(FleetPostureHandler)

    # Batch 21c — NOC Read Grants (2nd acting carve-out: box_truth_grant.py, typed confirm)
    from handlers.noc_grants import NocGrantsHandler
    handlers.append(NocGrantsHandler)

    # Batch 22 — mini-dudeai findings → in-app fixes (In-Domain loop-closer)
    from handlers.mini_dudeai import MiniDudeaiHandler
    handlers.append(MiniDudeaiHandler)

    # Batch 23 — NOC Home landing (transports + health + one-touch fixes)
    from handlers.noc_home import NocHomeHandler
    handlers.append(NocHomeHandler)

    # Batch 24 — Traffic Heartbeat (live flow pulse: telemetry/RF/dups/QA)
    from handlers.traffic_pulse import TrafficPulseHandler
    handlers.append(TrafficPulseHandler)

    # Batch 25 — Fleet Architecture (reproduce a box to a lab-hardened preset, dry-run)
    from handlers.fleet_provision import FleetProvisionHandler
    handlers.append(FleetProvisionHandler)

    # Batch 26 — Offline oracle (ask the on-disk fleet lore in-app; W3)
    from handlers.offline_oracle import OfflineOracleHandler
    handlers.append(OfflineOracleHandler)

    # Batch 27 — Gateway Wizard (guided SF↔MeshForge↔RNS setup; MF018 — no shell eject)
    from handlers.gateway_wizard import GatewayWizardHandler
    handlers.append(GatewayWizardHandler)

    # Batch 28 — Starlink dish telemetry (read-only; names WHY an uplink degraded)
    from handlers.starlink import StarlinkHandler
    handlers.append(StarlinkHandler)

    return handlers
