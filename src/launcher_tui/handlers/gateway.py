"""
Gateway Handler — RNS-Meshtastic bridge configuration.

Converted from gateway_config_mixin.py as part of the mixin-to-registry migration.
"""

import logging
import re
from pathlib import Path
from backend import blank_secret

from handler_protocol import BaseHandler
from utils.paths import get_real_user_home
from gateway.circuit_breaker import get_all_registries

logger = logging.getLogger(__name__)

from gateway.config import GatewayConfig as _GatewayConfig
from gateway.config import RoutingRule as _RoutingRule


class GatewayHandler(BaseHandler):
    """TUI handler for gateway bridge configuration."""

    handler_id = "gateway"
    menu_section = "mesh_networks"

    def menu_items(self):
        return [
            ("gateway", "Gateway Bridge      RNS-Meshtastic-MeshCore", "gateway"),
        ]

    def execute(self, action):
        if action == "gateway":
            self._gateway_config_menu()

    def _gateway_config_menu(self):
        """Gateway bridge configuration menu."""
        try:
            config = _GatewayConfig.load()
        except Exception as e:
            self.ctx.dialog.msgbox(
                "Config Load Error",
                f"Could not load gateway configuration:\n\n"
                f"{type(e).__name__}: {e}\n\n"
                f"Starting with default configuration."
            )
            try:
                config = _GatewayConfig()
            except Exception as e:
                logger.debug("Default GatewayConfig creation failed: %s", e)
                self.ctx.dialog.msgbox(
                    "Gateway Error",
                    "Cannot create gateway configuration.\n"
                    "Check that gateway/config.py is valid."
                )
                return

        if config.load_error:
            self.ctx.dialog.msgbox(
                "gateway.json NOT READABLE",
                f"{config.get_config_path()} could not be read:\n\n"
                f"  {config.load_error}\n\n"
                f"You are looking at DEFAULTS, not your configuration.\n"
                f"Save is protected: it will not overwrite your file\n"
                f"unless you choose a deliberate reset (the old file is kept)."
            )

        while True:
            status = "ENABLED" if config.enabled else "DISABLED"
            mode = config.bridge_mode

            choices = [
                ("status", f"Status              {status}"),
                ("mode", f"Bridge Mode         {mode}"),
                ("enable", "Enable Gateway" if not config.enabled else "Disable Gateway"),
            ]

            if config.bridge_mode == "mqtt_bridge":
                choices.append(("mqtt_bridge", "MQTT Bridge Settings"))
            else:
                choices.append(("meshtastic", "Meshtastic Settings"))

            choices.extend([
                ("rns", "RNS Settings"),
                ("routing", "Routing Rules"),
                ("telemetry", "Telemetry Settings"),
                ("templates", "Load Template"),
                ("validate", "Validate Config"),
                ("audit", "Delivery Audit       Recent bridged msgs + NomadNet path"),
                ("operator_line", "Operator Line        BIC-15 LXMF line: status, refusals"),
                ("save", "Save Configuration"),
                ("back", "Back"),
            ])

            choice = self.ctx.dialog.menu(
                "Gateway Configuration",
                f"RNS <-> Meshtastic Bridge Setup\n\n"
                f"Config: ~/.config/meshforge/gateway.json",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "enable":
                config.enabled = not config.enabled
                self.ctx.dialog.msgbox(
                    "Gateway " + ("Enabled" if config.enabled else "Disabled"),
                    f"Gateway is now {'enabled' if config.enabled else 'disabled'}.\n\n"
                    "Save configuration to persist."
                )
                continue
            elif choice == "save":
                if config.load_error:
                    if not self.ctx.dialog.yesno(
                        "Replace unreadable gateway.json?",
                        f"Your gateway.json could not be read:\n  {config.load_error}\n\n"
                        f"Saving now REPLACES it with what you see here.\n"
                        f"The old file is kept as gateway.json.unreadable-<time>.\n\n"
                        f"Replace it?",
                        default_no=True,
                    ):
                        continue
                    ok = config.save(replace_unreadable=True)
                else:
                    ok = config.save()
                if ok:
                    self.ctx.dialog.msgbox("Saved", "Gateway configuration saved.")
                else:
                    self.ctx.dialog.msgbox("Error", "Failed to save configuration.")
                continue

            dispatch = {
                "status": ("Gateway Status", self._show_gateway_status),
                "mode": ("Bridge Mode", self._set_bridge_mode),
                "meshtastic": ("Meshtastic Settings", self._config_meshtastic),
                "mqtt_bridge": ("MQTT Bridge Settings", self._config_mqtt_bridge),
                "rns": ("RNS Settings", self._config_rns),
                "routing": ("Routing Rules", self._config_routing),
                "telemetry": ("Telemetry Settings", self._config_telemetry),
                "templates": ("Load Template", self._load_template),
                "validate": ("Validate Config", self._validate_gateway_config),
                "audit": ("Delivery Audit", self._show_delivery_audit),
                "operator_line": ("Operator Line", self._show_operator_line),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(entry[0], entry[1], config)
            else:
                self.ctx.notify_unwired(choice, "GatewayHandler._gateway_config_menu")

    def _show_gateway_status(self, config):
        """Show detailed gateway status."""
        lines = [
            "GATEWAY CONFIGURATION STATUS",
            "=" * 40,
            "",
            f"Enabled:      {config.enabled}",
            f"Auto-start:   {config.auto_start}",
            f"Bridge Mode:  {config.bridge_mode}",
            "",
        ]

        if config.bridge_mode == "mqtt_bridge":
            lines.extend([
                "MQTT BRIDGE (zero interference):",
                f"  Broker:     {config.mqtt_bridge.broker}",
                f"  Port:       {config.mqtt_bridge.port}",
                f"  Region:     {config.mqtt_bridge.region}",
                f"  Channel:    {config.mqtt_bridge.channel}",
                f"  JSON mode:  {config.mqtt_bridge.json_enabled}",
                f"  TLS:        {config.mqtt_bridge.use_tls}",
                "",
            ])
        else:
            lines.extend([
                "MESHTASTIC (TCP - legacy):",
                f"  Host:       {config.meshtastic.host}",
                f"  Port:       {config.meshtastic.port}",
                f"  Channel:    {config.meshtastic.channel}",
                "",
            ])

        if config.mesh_bridge.enabled:
            lines.extend(self._mesh_bridge_leg_lines(config))
        lines.extend(self._downlink_lines(config))

        lines.extend([
            "RNS:",
            f"  Identity:   {config.rns.identity_name}",
            f"  Announce:   every {config.rns.announce_interval}s",
            "",
            "ROUTING:",
            f"  Default:    {config.default_route}",
            f"  Rules:      {len(config.routing_rules)}",
            "",
            "TELEMETRY:",
            f"  Position:   {config.telemetry.share_position}",
            f"  Battery:    {config.telemetry.share_battery}",
            f"  Interval:   {config.telemetry.update_interval}s",
        ])

        from gateway.net_prefix import HOW_TO_LINES
        lines.extend(["", *HOW_TO_LINES])

        # Circuit breaker status for gateway-related services
        try:
            registries = get_all_registries()
            gw_services = ["meshtastic_http", "meshtastic_protobuf", "mqtt_subscriber"]
            open_found = False
            for svc_name in gw_services:
                reg = registries.get(svc_name)
                if reg:
                    for dest, info in reg.get_open_circuits().items():
                        if not open_found:
                            lines.extend(["", "CIRCUIT BREAKERS:"])
                            open_found = True
                        lines.append(f"  ⚡ {svc_name}/{dest}: {info.get('state', 'open')}")
        except Exception as e:
            # A failed breaker read must say so, not vanish — an empty section
            # would read as "no open breakers" when we actually couldn't check
            # (S7, #74-#77).
            lines.extend(["", f"CIRCUIT BREAKERS: (status unavailable: {e})"])

        # textbox scrolls (--scrolltext): the msgbox showed ~19 rows and cut
        # every section below them (counters r1 F2).
        self.ctx.dialog.textbox("Gateway Status", "\n".join(lines), width=64, height=25)

    def _show_operator_line(self, config):
        """BIC-15: the line runs inside the gateway process; render the status
        file it publishes (utils.operator_line_view — OFF / UNKNOWN / RUNNING).
        Read-only: revoking is a gateway.json edit, shown as the knob."""
        import time
        from gateway.operator_line import default_status_path
        from utils.operator_line_view import read_status, render_lines
        path = default_status_path()
        lines = render_lines(config.operator_line.enabled is True, read_status(path),
                             now=time.time())
        lines += ["", f"status file: {path}"]
        self.ctx.dialog.msgbox("Operator Line", "\n".join(lines), width=78, height=22)

    def _downlink_lines(self, config, lines_fn=None):
        """True-origin downlink injector counters (#25), one row per injector
        this box is CONFIGURED to run. State is the running gateway's own
        status-block line, read back with the writer's regex
        (DOWNLINK_LINE_RE), so the screen and the log cannot disagree. Not
        configured = no section (absent by design); configured but no line =
        UNKNOWN, never zero."""
        from gateway.mqtt_downlink_inject import DOWNLINK_LINE_RE, downlink_label
        from utils.watchdog_probe_core import _journal_match_lines

        def _mode(leg):
            return (getattr(leg, "injection_mode", "") or "")
        expected = []
        if config.mesh_bridge.enabled and str(_mode(config.mesh_bridge.primary)).lower() == "downlink":
            expected.append("mesh-" + downlink_label(config.mesh_bridge.primary.preset))
        # The RNS bridge runs only when rns_bridge_enabled (bridge_cli
        # resolve_bridges): expecting its row otherwise = UNKNOWN forever.
        if (bool(getattr(config, "rns_bridge_enabled", False))   # writer's truthiness (r2 F5)
                and str(_mode(getattr(config, "meshtastic", None))).lower() == "downlink"):
            expected.append("rns")
        if not expected:
            return []
        window = "2min"
        if lines_fn is None:
            found = _journal_match_lines("meshforge-gateway.service",
                                         DOWNLINK_LINE_RE.pattern, window)
        else:
            found = lines_fn(DOWNLINK_LINE_RE.pattern)
        latest = {}
        for ln in found or []:  # oldest first: the last line wins
            m = DOWNLINK_LINE_RE.search(ln)
            if m:
                latest[m.group("label")] = m.group("body")
        out = ["TRUE-ORIGIN DOWNLINK (MQTT, QoS 0):"]
        for label in expected:
            if found is None:
                body = "UNKNOWN (gateway journal unreadable)"
            else:
                body = latest.get(label, f"UNKNOWN (no gateway report in {window})")
            out.append(f"  {label}:")
            out.extend(self._wrap_downlink_body(body))
        out.append("    (<=N possibly lost = an upper bound;")
        out.append("     only the radio can say what aired)")
        out.append("")
        return out

    @staticmethod
    def _wrap_downlink_body(body, width=52):
        """The status line's ' · ' fields, packed into rows that fit the
        pane (the witness fields come first in the writer's line)."""
        rows, cur = [], ""
        for part in body.split(" · "):
            cand = f"{cur} · {part}" if cur else part
            if len(cand) > width and cur:
                rows.append(cur)
                cur = part
            else:
                cur = cand
        if cur:
            rows.append(cur)
        return [f"    {r}" for r in rows]

    def _mesh_bridge_leg_lines(self, config, lines_fn=None):
        """Per-leg rows for the cross-preset bridge: real endpoint + live state.

        State is the running gateway's OWN self-report (the ``<PRESET>:
        connected|disconnected`` block it journals every ~30 s) — the same
        evidence and regex as the ``bridge_leg_down`` watchdog probe, so this
        screen and the page cannot disagree. Never opens the radio (#17).
        """
        from gateway.mesh_bridge import MeshtasticPresetBridge
        from utils.watchdog_probe_core import _journal_match_lines
        from utils.watchdog_probes_mesh_bridge import _LEG_RE

        mb = config.mesh_bridge
        legs = [("primary", mb.primary), ("secondary", mb.secondary)]
        labels = [str(leg.preset or name) for name, leg in legs]
        leg_pat = _LEG_RE.format(labels="|".join(re.escape(x) for x in labels))
        count_pat = r"P->S: \d+, S->P: \d+"
        window = "2min"
        pattern = f"{leg_pat}|{count_pat}"
        if lines_fn is None:
            found = _journal_match_lines("meshforge-gateway.service", pattern, window)
        else:
            found = lines_fn(pattern)

        latest = {}
        counts = None
        if found:
            rx = re.compile(leg_pat)
            crx = re.compile(r"P->S: (\d+), S->P: (\d+)")
            for ln in found:  # oldest first: the last match wins
                for label, state in rx.findall(ln):
                    latest[label] = state
                m = crx.search(ln)
                if m:
                    counts = (m.group(1), m.group(2))

        out = [f"MESH BRIDGE ({mb.direction}):"]
        for (name, leg), label in zip(legs, labels):
            endpoint = MeshtasticPresetBridge._leg_endpoint(leg)
            if found is None:
                state = "UNKNOWN (gateway journal unreadable)"
            elif label in latest:
                state = latest[label]
            else:
                state = f"UNKNOWN (no gateway report in {window})"
            out.append(f"  {label:<12} {state}")
            out.append(f"    via {endpoint}")
        if counts:
            out.append(f"  Handed to radio: P->S {counts[0]}, S->P {counts[1]}")
            out.append("    (radio accepted it — not proof it was heard on RF)")
        out.append("")
        return out

    def _set_bridge_mode(self, config):
        """Set the bridge operating mode."""
        choices = [
            ("mqtt_bridge", "MQTT Bridge (Recommended)  Zero interference"),
            ("message_bridge", "TCP Message Bridge         Legacy, blocks web client"),
            ("mesh_bridge", "Mesh Bridge                Bridge two Meshtastic nets"),
            ("back", "Back"),
        ]

        choice = self.ctx.dialog.menu(
            "Bridge Mode",
            "Select how the gateway should operate:\n\n"
            "MQTT Bridge: Uses MQTT for receive, CLI for send.\n"
            "  Web client on :9443 works uninterrupted.\n"
            "  Requires: mosquitto + meshtasticd mqtt.enabled\n\n"
            "TCP Bridge: Legacy mode, holds TCP connection.\n"
            "  Blocks meshtasticd web client while running.\n\n"
            "Mesh Bridge: Connect two Meshtastic presets",
            choices
        )

        if choice and choice != "back":
            config.bridge_mode = choice
            self.ctx.dialog.msgbox(
                "Mode Set",
                f"Bridge mode set to: {choice}\n\n"
                "Save configuration to persist."
            )

    def _config_mqtt_bridge(self, config):
        """Configure MQTT bridge settings."""
        while True:
            mqtt = config.mqtt_bridge
            choices = [
                ("broker", f"Broker              {mqtt.broker}"),
                ("port", f"Port                {mqtt.port}"),
                ("region", f"Region              {mqtt.region}"),
                ("channel", f"Channel             {mqtt.channel}"),
                ("tls", f"TLS                 {mqtt.use_tls}"),
                ("auth", f"Auth                {'Set' if mqtt.username else 'None'}"),
                ("setup", "Run MQTT Setup Guide"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "MQTT Bridge Settings",
                "Configure MQTT transport for zero-interference bridging.\n\n"
                "Requires: mosquitto + meshtasticd mqtt.enabled=true",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "broker":
                val = self.ctx.dialog.inputbox(
                    "MQTT Broker",
                    "Enter MQTT broker address:",
                    init=mqtt.broker
                )
                if val:
                    mqtt.broker = val.strip()

            elif choice == "port":
                val = self.ctx.dialog.inputbox(
                    "MQTT Port",
                    "Enter MQTT broker port (1883 default, 8883 TLS):",
                    init=str(mqtt.port)
                )
                if val and val.isdigit():
                    mqtt.port = int(val)

            elif choice == "region":
                val = self.ctx.dialog.inputbox(
                    "LoRa Region",
                    "Enter LoRa region code (US, EU_868, etc.):",
                    init=mqtt.region
                )
                if val:
                    mqtt.region = val.strip()

            elif choice == "channel":
                val = self.ctx.dialog.inputbox(
                    "Meshtastic Channel",
                    "Enter Meshtastic channel name:",
                    init=mqtt.channel
                )
                if val:
                    mqtt.channel = val.strip()

            elif choice == "tls":
                mqtt.use_tls = not mqtt.use_tls
                if mqtt.use_tls and mqtt.port == 1883:
                    mqtt.port = 8883

            elif choice == "auth":
                user = self.ctx.dialog.inputbox(
                    "MQTT Username",
                    "Enter MQTT username (blank for none):",
                    init=mqtt.username
                )
                if user is not None:
                    mqtt.username = user.strip()
                    if mqtt.username:
                        pw = self.ctx.dialog.passwordbox(
                            "MQTT Password",
                            "Enter MQTT password:",
                        )
                        if pw is not None:
                            mqtt.password = blank_secret(pw)   # blank/whitespace = none
                    else:
                        mqtt.password = ""

            elif choice == "setup":
                self.ctx.dialog.msgbox(
                    "MQTT Setup Guide",
                    "Step 1: Install mosquitto\n"
                    "  In-app: Mesh Networks > MQTT Broker offers the install\n\n"
                    "Step 2: Configure meshtasticd MQTT\n"
                    "  meshtastic --set mqtt.enabled true\n"
                    "  meshtastic --set mqtt.address 127.0.0.1\n"
                    "  meshtastic --set mqtt.json_enabled true\n\n"
                    "Step 3: Enable uplink on channel\n"
                    "  meshtastic --ch-index 0 --ch-set uplink_enabled true\n\n"
                    "Step 4: Downlink (only for bidirectional bridge)\n"
                    "  meshtastic --ch-index 0 --ch-set downlink_enabled true\n\n"
                    "Step 5: Verify\n"
                    "  mosquitto_sub -h localhost -t 'msh/#' -v\n\n"
                    "Or run the setup script:\n"
                    "  meshtasticd-mqtt-setup.sh --monitor  (read-only)\n"
                    "  meshtasticd-mqtt-setup.sh --bridge   (bidirectional)",
                    width=60, height=25
                )

    def _config_meshtastic(self, config):
        """Configure Meshtastic connection settings."""
        while True:
            choices = [
                ("host", f"Host                {config.meshtastic.host}"),
                ("port", f"Port                {config.meshtastic.port}"),
                ("channel", f"Channel             {config.meshtastic.channel}"),
                ("mqtt", f"Use MQTT            {config.meshtastic.use_mqtt}"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Meshtastic Settings",
                "Configure Meshtastic connection:",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "host":
                host = self.ctx.dialog.inputbox(
                    "Meshtastic Host",
                    "Enter meshtasticd host (usually localhost):",
                    init=config.meshtastic.host
                )
                if host:
                    candidate = host.strip()
                    if not self.ctx.validate_hostname(candidate):
                        self.ctx.dialog.msgbox(
                            "Invalid Host",
                            "Host must be a valid hostname or IP address "
                            "(letters, digits, '.', '-', ':' only)."
                        )
                        continue
                    config.meshtastic.host = candidate

            elif choice == "port":
                port = self.ctx.dialog.inputbox(
                    "Meshtastic Port",
                    "Enter meshtasticd TCP port (default 4403):",
                    init=str(config.meshtastic.port)
                )
                if port:
                    if not self.ctx.validate_port(port.strip()):
                        self.ctx.dialog.msgbox(
                            "Invalid Port",
                            "Port must be 1-65535."
                        )
                        continue
                    config.meshtastic.port = int(port.strip())

            elif choice == "channel":
                channel = self.ctx.dialog.inputbox(
                    "Gateway Channel",
                    "Enter channel index for gateway messages (0-7):",
                    init=str(config.meshtastic.channel)
                )
                if channel and channel.isdigit():
                    ch = int(channel)
                    if 0 <= ch <= 7:
                        config.meshtastic.channel = ch

            elif choice == "mqtt":
                config.meshtastic.use_mqtt = not config.meshtastic.use_mqtt

    def _config_rns(self, config):
        """Configure RNS settings."""
        while True:
            gw_name_display = config.rns.gateway_name or "(auto: hostname)"
            choices = [
                ("identity", f"Identity Name       {config.rns.identity_name}"),
                ("gateway_name", f"Announced Name      {gw_name_display}"),
                ("announce", f"Announce Interval   {config.rns.announce_interval}s"),
                ("config_dir", f"Config Directory    {config.rns.config_dir or 'default'}"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "RNS Settings",
                "Configure Reticulum Network Stack:",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "identity":
                name = self.ctx.dialog.inputbox(
                    "RNS Identity Name",
                    "Enter identity name for this gateway:",
                    init=config.rns.identity_name
                )
                if name:
                    config.rns.identity_name = name.strip()

            elif choice == "gateway_name":
                name = self.ctx.dialog.inputbox(
                    "Announced Name",
                    "Display name peers see in LXMF announces.\n"
                    "Blank = auto-derive as 'MeshForge Gateway ({hostname})'.\n"
                    "Changes propagate on next re-announce.",
                    init=config.rns.gateway_name
                )
                if name is not None:
                    config.rns.gateway_name = name.strip()

            elif choice == "announce":
                interval = self.ctx.dialog.inputbox(
                    "Announce Interval",
                    "Enter announce interval in seconds (60-3600):",
                    init=str(config.rns.announce_interval)
                )
                if interval and interval.isdigit():
                    val = int(interval)
                    if 60 <= val <= 3600:
                        config.rns.announce_interval = val

            elif choice == "config_dir":
                dir_path = self.ctx.dialog.inputbox(
                    "RNS Config Directory",
                    "Enter RNS config directory (blank for default ~/.reticulum):",
                    init=config.rns.config_dir
                )
                if dir_path is not None:
                    p = dir_path.strip()
                    # Blank clears the override (falls back to default ~/.reticulum).
                    if p:
                        # Require an absolute path with no '..' traversal segments.
                        # expanduser() so '~/...' is accepted (resolved then checked).
                        if '..' in Path(p).parts or not Path(p).expanduser().is_absolute():
                            self.ctx.dialog.msgbox(
                                "Invalid Path",
                                "RNS config dir must be an absolute path "
                                "with no '..' segments."
                            )
                            continue
                    config.rns.config_dir = p

    def _config_routing(self, config):
        """Configure routing rules."""
        while True:
            choices = [
                ("default", f"Default Route       {config.default_route}"),
                ("add", "Add Rule"),
            ]

            for i, rule in enumerate(config.routing_rules):
                status = "ON" if rule.enabled else "OFF"
                choices.append((f"rule_{i}", f"{rule.name:<18} [{status}] {rule.direction}"))

            choices.append(("clear", "Clear All Rules"))
            choices.append(("defaults", "Load Default Rules"))
            choices.append(("back", "Back"))

            choice = self.ctx.dialog.menu(
                f"Routing Rules ({len(config.routing_rules)})",
                "Configure message routing between networks:",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "clear":
                if self.ctx.dialog.yesno("Clear Rules", "Remove all routing rules?"):
                    config.routing_rules = []
                continue
            elif choice == "defaults":
                if self.ctx.dialog.yesno("Load Defaults", "Replace rules with defaults?"):
                    config.routing_rules = config.get_default_rules()
                continue
            elif choice.startswith("rule_"):
                idx = int(choice.split("_")[1])
                self.ctx.safe_call(f"Edit Rule {idx}", self._edit_routing_rule, config, idx)
                continue

            dispatch = {
                "default": ("Default Route", self._set_default_route),
                "add": ("Add Routing Rule", self._add_routing_rule),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(entry[0], entry[1], config)
            else:
                self.ctx.notify_unwired(choice, "GatewayHandler._config_routing")

    def _set_default_route(self, config):
        """Set the default routing direction."""
        choices = [
            ("bidirectional", "Bidirectional       Both ways"),
            ("mesh_to_rns", "Mesh to RNS         One way: Meshtastic -> RNS"),
            ("rns_to_mesh", "RNS to Mesh         One way: RNS -> Meshtastic"),
            ("back", "Back"),
        ]

        choice = self.ctx.dialog.menu(
            "Default Route",
            "Select default routing direction:",
            choices
        )

        if choice and choice != "back":
            config.default_route = choice

    def _add_routing_rule(self, config):
        """Add a new routing rule."""
        name = self.ctx.dialog.inputbox(
            "Rule Name",
            "Enter a unique name for this rule:",
            init=""
        )
        if not name:
            return

        if any(r.name == name for r in config.routing_rules):
            self.ctx.dialog.msgbox("Error", f"Rule '{name}' already exists.")
            return

        rule = _RoutingRule(name=name.strip())
        config.routing_rules.append(rule)
        self.ctx.dialog.msgbox("Rule Added", f"Rule '{name}' added.\n\nEdit it to configure.")

    def _edit_routing_rule(self, config, idx: int):
        """Edit a routing rule."""
        if idx >= len(config.routing_rules):
            return

        rule = config.routing_rules[idx]

        while True:
            choices = [
                ("enabled", f"Enabled             {rule.enabled}"),
                ("direction", f"Direction           {rule.direction}"),
                ("source", f"Source Filter       {rule.source_filter or '(any)'}"),
                ("dest", f"Dest Filter         {rule.dest_filter or '(any)'}"),
                ("message", f"Message Filter      {rule.message_filter or '(any)'}"),
                ("priority", f"Priority            {rule.priority}"),
                ("delete", "Delete Rule"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                f"Edit Rule: {rule.name}",
                "Configure routing rule:",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "enabled":
                rule.enabled = not rule.enabled
            elif choice == "direction":
                self._set_rule_direction(rule)
            elif choice == "source":
                val = self.ctx.dialog.inputbox(
                    "Source Filter",
                    "Regex pattern for source address (blank for any):",
                    init=rule.source_filter
                )
                if val is not None:
                    rule.source_filter = val.strip()
            elif choice == "dest":
                val = self.ctx.dialog.inputbox(
                    "Destination Filter",
                    "Regex pattern for destination (blank for any):",
                    init=rule.dest_filter
                )
                if val is not None:
                    rule.dest_filter = val.strip()
            elif choice == "message":
                val = self.ctx.dialog.inputbox(
                    "Message Filter",
                    "Regex pattern for message content (blank for any):",
                    init=rule.message_filter
                )
                if val is not None:
                    rule.message_filter = val.strip()
            elif choice == "priority":
                val = self.ctx.dialog.inputbox(
                    "Priority",
                    "Rule priority (higher = evaluated first):",
                    init=str(rule.priority)
                )
                if val and val.lstrip('-').isdigit():
                    rule.priority = int(val)
            elif choice == "delete":
                if self.ctx.dialog.yesno("Delete Rule", f"Delete rule '{rule.name}'?"):
                    config.routing_rules.pop(idx)
                    break

    def _set_rule_direction(self, rule):
        """Set routing rule direction."""
        choices = [
            ("bidirectional", "Bidirectional"),
            ("mesh_to_rns", "Mesh to RNS only"),
            ("rns_to_mesh", "RNS to Mesh only"),
            ("back", "Back"),
        ]

        choice = self.ctx.dialog.menu("Direction", "Select routing direction:", choices)
        if choice and choice != "back":
            rule.direction = choice

    def _config_telemetry(self, config):
        """Configure telemetry settings."""
        while True:
            choices = [
                ("position", f"Share Position      {config.telemetry.share_position}"),
                ("battery", f"Share Battery       {config.telemetry.share_battery}"),
                ("environment", f"Share Environment   {config.telemetry.share_environment}"),
                ("precision", f"Position Precision  {config.telemetry.position_precision} decimals"),
                ("interval", f"Update Interval     {config.telemetry.update_interval}s"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Telemetry Settings",
                "Configure what data is shared between networks:",
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "position":
                config.telemetry.share_position = not config.telemetry.share_position
            elif choice == "battery":
                config.telemetry.share_battery = not config.telemetry.share_battery
            elif choice == "environment":
                config.telemetry.share_environment = not config.telemetry.share_environment
            elif choice == "precision":
                val = self.ctx.dialog.inputbox(
                    "Position Precision",
                    "Decimal places for lat/lon (1-7):",
                    init=str(config.telemetry.position_precision)
                )
                if val and val.isdigit():
                    p = int(val)
                    if 1 <= p <= 7:
                        config.telemetry.position_precision = p
            elif choice == "interval":
                val = self.ctx.dialog.inputbox(
                    "Update Interval",
                    "Telemetry update interval in seconds (30-3600):",
                    init=str(config.telemetry.update_interval)
                )
                if val and val.isdigit():
                    i = int(val)
                    if 30 <= i <= 3600:
                        config.telemetry.update_interval = i

    def _load_template(self, config):
        """Load a configuration template."""
        templates = _GatewayConfig.get_available_templates()

        choices = []
        for name, desc in templates.items():
            short_desc = desc[:40] + "..." if len(desc) > 40 else desc
            choices.append((name, short_desc))
        choices.append(("back", "Back"))

        choice = self.ctx.dialog.menu(
            "Load Template",
            "Select a pre-configured template:\n\n"
            "This will replace current settings.",
            choices
        )

        if choice and choice != "back":
            if self.ctx.dialog.yesno(
                "Confirm",
                f"Load template '{choice}'?\n\n"
                f"{templates[choice]}\n\n"
                "This will replace current configuration."
            ):
                new_config = _GatewayConfig.from_template(choice)
                if new_config:
                    config.enabled = new_config.enabled
                    config.auto_start = new_config.auto_start
                    config.bridge_mode = new_config.bridge_mode
                    config.meshtastic = new_config.meshtastic
                    config.rns = new_config.rns
                    config.mqtt_bridge = new_config.mqtt_bridge
                    config.mesh_bridge = new_config.mesh_bridge
                    config.routing_rules = new_config.routing_rules
                    config.default_route = new_config.default_route
                    config.telemetry = new_config.telemetry
                    config.log_level = new_config.log_level
                    config.log_messages = new_config.log_messages

                    self.ctx.dialog.msgbox(
                        "Template Loaded",
                        f"Loaded template: {choice}\n\n"
                        "Save configuration to persist."
                    )
                else:
                    self.ctx.dialog.msgbox("Error", "Failed to load template.")

    def _validate_gateway_config(self, config):
        """Validate the gateway configuration."""
        is_valid, errors = config.validate()

        if not errors:
            self.ctx.dialog.msgbox(
                "Validation Passed",
                "Configuration is valid!\n\n"
                "No errors or warnings found."
            )
            return

        lines = ["VALIDATION RESULTS", "=" * 40, ""]

        error_count = sum(1 for e in errors if e.severity == "error")
        warn_count = sum(1 for e in errors if e.severity == "warning")
        info_count = sum(1 for e in errors if e.severity == "info")

        lines.append(f"Errors:   {error_count}")
        lines.append(f"Warnings: {warn_count}")
        lines.append(f"Info:     {info_count}")
        lines.append("")

        for err in errors:
            icon = {"error": "X", "warning": "!", "info": "i"}.get(err.severity, "?")
            lines.append(f"[{icon}] {err.field}:")
            lines.append(f"    {err.message}")
            lines.append("")

        status = "VALID" if is_valid else "INVALID"
        lines.insert(2, f"Status: {status}")

        self.ctx.dialog.msgbox("Validation Results", "\n".join(lines), width=60, height=25)

    def _show_delivery_audit(self, config):
        """Show recent gateway LXMF deliveries + the NomadNet conversation path.

        Answers the recurring operator question "I sent a message on the mesh —
        where did it land in NomadNet?" by pairing gateway log evidence with
        the conversation directory under ~/.nomadnetwork/storage/conversations/
        that the bridged messages actually land in (indexed by the GATEWAY's
        own LXMF source hash — see Issue #35 in persistent_issues.md).
        """
        home = get_real_user_home()
        log_dir = home / ".config" / "meshforge" / "logs"
        nomadnet_conv_dir = home / ".nomadnetwork" / "storage" / "conversations"

        bridge_lines = self._recent_bridge_log_lines(log_dir, max_lines=20)
        gateway_hash, hash_source = self._resolve_gateway_lxmf_hash(nomadnet_conv_dir)
        convs = self._recent_nomadnet_conversations(nomadnet_conv_dir, limit=5)

        lines = [
            "GATEWAY DELIVERY AUDIT",
            "=" * 50,
            "",
            "Recent bridged messages (from gateway log):",
        ]
        if bridge_lines:
            lines.extend(f"  {ln}" for ln in bridge_lines)
        else:
            lines.append("  (no recent 'Bridge …' / 'LXMF delivery' entries)")
            lines.append(f"  Searched: {log_dir}")

        lines.extend([
            "",
            "This gateway's address (write to it from NomadNet):",
            f"  {gateway_hash}  ({hash_source})",
            "",
            "NomadNet conversations (most recently touched first):",
        ])
        if convs:
            for conv_hash, mtime, count in convs:
                marker = "  * " if conv_hash == gateway_hash else "    "
                lines.append(f"{marker}{conv_hash[:16]}...  {mtime}  ({count} msgs)")
            lines.append("")
            lines.append("  * = your gateway; open this conversation in NomadNet to see")
            lines.append("      messages bridged FROM your mesh. The title says who wrote:")
            lines.append("      Name (!node id) via Meshtastic.")
        else:
            lines.append(f"  (none found under {nomadnet_conv_dir})")

        self.ctx.dialog.msgbox(
            "Gateway Delivery Audit", "\n".join(lines), width=70, height=25
        )

    @staticmethod
    def _recent_bridge_log_lines(log_dir: Path, max_lines: int = 20) -> list:
        """Pull the tail of the 'Bridge …' / 'LXMF delivery' log entries."""
        if not log_dir.is_dir():
            return []
        logs = sorted(log_dir.glob("meshforge_*.log"), reverse=True)[:2]
        if not logs:
            return []
        pattern = re.compile(r"(Message bridged|Bridge RNS→Mesh(?! (?:dropped|suppressed|fully))|LXMF delivery confirmed|Bridge Mesh\S+)")
        hits: list = []
        for log_path in logs:
            try:
                with log_path.open("r", errors="replace") as fh:
                    for line in fh:
                        if pattern.search(line):
                            hits.append(line.rstrip())
            except OSError as e:
                logger.debug("Audit: could not read %s: %s", log_path, e)
        compact = [
            ln.split(" | ", 2)[-1] if " | " in ln else ln
            for ln in hits[-max_lines:]
        ]
        return compact

    @staticmethod
    def _recent_nomadnet_conversations(conv_dir: Path, limit: int = 5) -> list:
        """List conversations by most-recent-file mtime. Returns (hash, time_str, count)."""
        import time
        if not conv_dir.is_dir():
            return []
        rows = []
        for child in conv_dir.iterdir():
            if not child.is_dir():
                continue
            try:
                files = [f for f in child.iterdir() if f.is_file()]
                if not files:
                    continue
                newest = max(f.stat().st_mtime for f in files)
                rows.append((child.name, newest, len(files)))
            except OSError as e:
                logger.debug("Audit: could not stat %s: %s", child, e)
        rows.sort(key=lambda r: r[1], reverse=True)
        return [
            (h, time.strftime("%Y-%m-%d %H:%M", time.localtime(t)), c)
            for h, t, c in rows[:limit]
        ]

    @staticmethod
    def _resolve_gateway_lxmf_hash(conv_dir: Path) -> tuple:
        """Best-effort resolve the gateway's LXMF (lxmf.delivery) address.

        Preferred: from the gateway_identity key file. The address is NOT the
        identity's own hash, which nobody can write to.
        Fallback: pick the conversation dir with the most files — gateway
        bridging aggregates all mesh->RNS traffic under its own hash, so
        that conversation has the highest file count on a typical NOC box.
        """
        identity_path = (
            get_real_user_home() / ".config" / "meshforge" / "gateway_identity"
        )
        if identity_path.exists():
            try:
                import RNS  # type: ignore
                ident = RNS.Identity.from_file(str(identity_path))
                if ident is not None:
                    return RNS.Destination.hash_from_name_and_identity(
                        "lxmf.delivery", ident).hex(), "from gateway_identity"
            except Exception as e:
                logger.debug("Audit: could not load identity via RNS: %s", e)
        if conv_dir.is_dir():
            try:
                candidates = []
                for child in conv_dir.iterdir():
                    if not child.is_dir():
                        continue
                    count = sum(1 for _ in child.iterdir())
                    candidates.append((count, child.name))
                if candidates:
                    candidates.sort(reverse=True)
                    return candidates[0][1], "inferred from largest conversation"
            except OSError as e:
                logger.debug("Audit: could not scan conv dir: %s", e)
        return "(unknown)", "identity not loadable, no conversations yet"
