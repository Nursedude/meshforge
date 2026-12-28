"""
AREDN Handler — AREDN mesh network tools.

Converted from aredn_mixin.py as part of the mixin-to-registry migration.
"""

import logging
import subprocess

from backend import clear_screen
from handler_protocol import BaseHandler
from utils.safe_import import safe_import

logger = logging.getLogger(__name__)

get_aredn_node, AREDNClient, AREDNScanner, _HAS_AREDN = safe_import(
    'utils.aredn', 'get_aredn_node', 'AREDNClient', 'AREDNScanner'
)

#: Tried after the configured nodes: the names an AREDN node answers to on
#: its own LAN (DHCP from the node).
_DEFAULT_AREDN_HOSTS = ('localnode.local.mesh', '10.0.0.1', 'localnode')


def _map_settings_path():
    from utils.common import CONFIG_DIR
    return CONFIG_DIR / "map_settings.json"


def _configured_aredn_targets_state():
    """``(targets, problem)`` — ``aredn_node_ips`` from map_settings.json,
    translated by the map's OWN reader (``configured_aredn_targets``).

    READ-ONLY: a plain json read, never SettingsManager — its load moves a
    corrupt file aside, which a TUI read must not do (Fable review r2
    2026-12-20: the watchdog then read the map config as ABSENT).
    ``problem`` is None when the file is absent (nothing configured) or
    well-formed; otherwise a sentence the screen SHOWS — an unreadable or
    mistyped config is not "not configured" (honest_failure_modes #1).
    Deferred tui-aredn-node-ip-ignores-config 12-01: the TUI ignored this
    list, so a LAN-IP hAP the map collected read "No AREDN node found".
    """
    import json
    path = _map_settings_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return [], None
    except OSError as e:
        return [], f"{path} unreadable: {e}"
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError as e:
        return [], f"{path} unreadable (not valid JSON): {e}"
    if not isinstance(data, dict):
        return [], f"{path} unreadable: top level is not a JSON object"
    raw = data.get("aredn_node_ips", [])
    if raw is not None and not isinstance(raw, (str, list)):
        return [], (f"aredn_node_ips in {path} must be a list of IPs/names, "
                    f"not {type(raw).__name__}")
    from utils._map_collector_aredn import configured_aredn_targets
    return configured_aredn_targets(data), None


def _configured_aredn_targets():
    return _configured_aredn_targets_state()[0]


def _aredn_candidates():
    configured = _configured_aredn_targets()
    return configured + [h for h in _DEFAULT_AREDN_HOSTS if h not in configured]


def _mhz(value):
    """The node sends bare numbers in MHz; anything else is shown as sent."""
    if isinstance(value, (int, float)):
        return f"{value} MHz"
    return value or "not reported"


def _not_found_lines():
    tried = ", ".join(_aredn_candidates())
    _targets, problem = _configured_aredn_targets_state()
    return ([f"⚠ {problem}"] if problem else []) + [
        f"Tried: {tried}",
        "Set your node in ~/.config/meshforge/map_settings.json:",
        '  "aredn_node_ips": ["<node ip or name>"]  (the map reads the same list)',
    ]


class AREDNHandler(BaseHandler):
    """TUI handler for AREDN mesh network tools."""

    handler_id = "aredn"
    menu_section = "mesh_networks"

    def menu_items(self):
        return [
            ("aredn", "AREDN Mesh          AREDN integration", None),
        ]

    def execute(self, action):
        if action == "aredn":
            self._aredn_menu()

    def _aredn_menu(self):
        while True:
            choices = [
                ("status", "Node Status"),
                ("neighbors", "Neighbors & Links"),
                ("services", "Advertised Services"),
                ("map", "Show on Map"),
                ("web", "Open AREDN Web UI"),
                ("scan", "Scan Network"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "AREDN Mesh",
                "AREDN mesh network tools:",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "status": ("AREDN Status", self._aredn_node_status),
                "neighbors": ("Neighbors & Links", self._aredn_neighbors),
                "services": ("AREDN Services", self._aredn_services),
                "map": ("Show on Map", self._aredn_map),
                "web": ("AREDN Web UI", self._aredn_web),
                "scan": ("Scan Network", self._aredn_scan),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "AREDNHandler._aredn_menu")

    def _aredn_get_node_ip(self) -> str:
        from utils.service_check import check_port
        for host in _aredn_candidates():
            if check_port(8080, host=host, timeout=2):
                return host
        return ""

    def _aredn_node_status(self):
        clear_screen()
        print("=== AREDN Node Status ===\n")

        if not _HAS_AREDN:
            print("AREDN utilities not available.")
            print("Check: src/utils/aredn.py")
            self.ctx.wait_for_enter()
            return

        try:
            node_ip = self._aredn_get_node_ip()
            if not node_ip:
                print("No AREDN node found on local network.\n")
                print("\n".join(_not_found_lines()))
                print("\nIs your AREDN node connected?")
                self.ctx.wait_for_enter()
                return

            print(f"Connecting to {node_ip}...\n")
            node = get_aredn_node(node_ip)

            if node:
                print(f"  Hostname:  {node.hostname}")
                print(f"  IP:        {node.ip}")
                print(f"  Model:     {node.model}")
                print(f"  Firmware:  {node.firmware_version}")
                print(f"  SSID:      {node.ssid}")
                print(f"  Channel:   {node.channel} ({_mhz(node.frequency)})")
                print(f"  Width:     {_mhz(node.channel_width)}")
                print(f"  Status:    {node.mesh_status}")
                print(f"  Uptime:    {node.uptime}")
                print(f"  Tunnels:   {node.tunnel_count}")
                if node.loads:
                    print(f"  Load:      {', '.join(str(l) for l in node.loads)}")
            else:
                print(f"Connected to {node_ip} but couldn't parse node info.")
                print(f"Check: http://{node_ip}:8080/a/sysinfo")

        except Exception as e:
            print(f"Error: {e}")

        self.ctx.wait_for_enter()

    def _aredn_neighbors(self):
        clear_screen()
        print("=== AREDN Neighbors ===\n")

        if not _HAS_AREDN:
            print("AREDN utilities not available.")
            self.ctx.wait_for_enter()
            return

        try:
            node_ip = self._aredn_get_node_ip()
            if not node_ip:
                print("No AREDN node found. Is it connected?\n")
                print("\n".join(_not_found_lines()))
                self.ctx.wait_for_enter()
                return

            client = AREDNClient(node_ip)
            neighbors = client.get_neighbors()

            if neighbors is None:
                # A failed read is not "no neighbours" (MAP-H H5).
                why = getattr(client, "last_error", None) or "unknown error"
                print(f"Could not read neighbors from {node_ip} ({why}).")
                if why in ("timeout", "unreachable"):
                    print("The node's sysinfo API did not answer; links are UNKNOWN, not zero.")
                else:
                    print("The node answered, but not with readable sysinfo; links are UNKNOWN, not zero.")
            elif neighbors:
                def _v(x):
                    return "?" if x is None else x
                print(f"Found {len(neighbors)} neighbor(s):\n")
                for link in neighbors:
                    snr_str = f"SNR:{link.snr}dB" if link.snr is not None else "SNR:?"
                    print(f"  {link.link_type.value:4s} {(link.hostname or '?'):<30s} {snr_str}")
                    if any(v is not None for v in (link.signal, link.noise, link.tx_rate)):
                        print(f"       Signal:{_v(link.signal)} Noise:{_v(link.noise)} "
                              f"Rate:{_v(link.tx_rate)}Mbps")
            else:
                print("No neighbors found.")
                print("Check that your AREDN node has active RF links.")

        except Exception as e:
            print(f"Error: {e}")

        self.ctx.wait_for_enter()

    def _aredn_services(self):
        clear_screen()
        print("=== AREDN Services ===\n")

        if not _HAS_AREDN:
            print("AREDN utilities not available.")
            self.ctx.wait_for_enter()
            return

        try:
            node_ip = self._aredn_get_node_ip()
            if not node_ip:
                print("No AREDN node found.\n")
                print("\n".join(_not_found_lines()))
                self.ctx.wait_for_enter()
                return

            client = AREDNClient(node_ip)
            sysinfo = client.get_sysinfo(services=True)

            if sysinfo and 'services' in sysinfo:
                services = sysinfo['services']
                if services:
                    print(f"Found {len(services)} service(s):\n")
                    for svc in services:
                        name = svc.get('name', 'Unknown')
                        protocol = svc.get('protocol', '')
                        url = svc.get('link') or svc.get('url', '')
                        print(f"  {name} ({protocol})")
                        if url:
                            print(f"    {url}")
                else:
                    print("No services advertised.")
            else:
                print("Could not retrieve services.")

        except Exception as e:
            print(f"Error: {e}")

        self.ctx.wait_for_enter()

    def _aredn_web(self):
        node_ip = self._aredn_get_node_ip()
        if node_ip:
            msg = (
                f"AREDN Node Web UI\n\n"
                f"  URL: http://{node_ip}:8080\n\n"
                f"Open in any browser on your network.\n\n"
                f"Provides: configuration, neighbor map,\n"
                f"  services, firmware updates"
            )
        else:
            msg = (
                "No AREDN node found on local network.\n\n"
                + "\n".join(_not_found_lines()) + "\n\n"
                "Make sure your AREDN node is connected\n"
                "and accessible from this machine."
            )
        self.ctx.dialog.msgbox("AREDN Web UI", msg)

    def _aredn_scan(self):
        clear_screen()
        print("=== AREDN Network Scan ===\n")
        print("Scanning 10.0.0.0/24 for AREDN nodes...\n")

        if not _HAS_AREDN:
            print("AREDN utilities not available.")
            self.ctx.wait_for_enter()
            return

        try:
            scanner = AREDNScanner()
            nodes = scanner.scan_subnet("10.0.0.0/24")

            if nodes:
                print(f"Found {len(nodes)} node(s):\n")
                for node in nodes:
                    print(f"  {node.hostname:<30s} {node.ip:<15s} {node.model}")
            else:
                print("No AREDN nodes found on 10.0.0.0/24")
                print("\nYour network may use a different subnet.")
                print("Check your AREDN node's IP configuration.")

        except Exception as e:
            print(f"Error: {e}")

        self.ctx.wait_for_enter()

    def _aredn_map(self):
        clear_screen()
        print("=== AREDN Network Map ===\n")

        node_ip = self._aredn_get_node_ip()
        if not node_ip:
            print("No AREDN node found on local network.\n")
            print("The map requires an AREDN node to be connected.")
            print("\n".join(_not_found_lines()))
            self.ctx.wait_for_enter()
            return

        print(f"Connecting to AREDN node at {node_ip}...\n")

        if not _HAS_AREDN:
            print("AREDN utilities not available.")
            self.ctx.wait_for_enter()
            return

        try:
            node = get_aredn_node(node_ip)
            if not node:
                print("Could not retrieve node information.")
                self.ctx.wait_for_enter()
                return

            print(f"  Local Node: {node.hostname}")
            print(f"  Model:      {node.model}")

            if node.has_location():
                print(f"  Location:   {node.latitude:.6f}, {node.longitude:.6f}")
                if node.grid_square:
                    print(f"  Grid:       {node.grid_square}")
            else:
                print(f"  Location:   Not configured")
                print("\n  Note: Configure location on your AREDN node")
                print("  to see it on the map (Setup > Basic Setup > Location)")

            if node.links_complete:
                print(f"\n  Neighbors:  {len(node.links)}")
            else:
                # A partial table is a floor, never a count (H5 r3 G2).
                print(f"\n  Neighbors:  UNKNOWN ({node.links_gap}); "
                      f"{len(node.links)} readable")

            neighbors_with_loc = 0
            print("\n  Checking neighbor locations...")
            for link in node.links[:5]:
                if link.ip:
                    try:
                        neighbor = get_aredn_node(link.ip)
                        if neighbor and neighbor.has_location():
                            neighbors_with_loc += 1
                            print(f"    + {neighbor.hostname} has location")
                    except Exception as e:
                        logger.debug("AREDN neighbor check failed: %s", e)

            if len(node.links) > 5:
                print(f"    ... and {len(node.links) - 5} more neighbors")

            print(f"\n  AREDN nodes on map: {1 if node.has_location() else 0} + {neighbors_with_loc} neighbors"
                  + ("" if node.links_complete else " (neighbor table incomplete)"))

            print("\n" + "=" * 50)
            print("\nAREDN nodes are included in the unified MeshForge map.")
            print("The map shows Meshtastic, RNS, and AREDN nodes together.")
            print("\nTo view the map:")
            print("  1. Main Menu > Maps & Viz > Coverage Map")
            print("  2. Or start the map server and open in browser")

            from utils.service_check import check_port
            if check_port(5000, timeout=1):
                print("\n  Map server is running: http://localhost:5000")

        except Exception as e:
            print(f"Error: {e}")

        self.ctx.wait_for_enter()
