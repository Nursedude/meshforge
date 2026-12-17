"""
RNS Menu Handler — Thin dispatcher for the RNS / Reticulum submenu.

Converted from rns_menu_mixin.py as part of the mixin-to-registry migration.
Routes to sub-handlers (rns_config, rns_diagnostics, rns_interfaces,
rns_monitor, rns_sniffer) via the handler registry, and handles its own
inline items (status, paths, probe, identity, nodes, positions).
"""

import json
import logging
import os
import re
import shutil
from pathlib import Path

from handler_protocol import BaseHandler
from backend import clear_screen
from utils.paths import get_real_user_home, ReticulumPaths
def _rns_cmds():
    """Deferred import: commands.rns imports the RNS library at module level
    (~180 ms) — resolved at menu time, never at TUI startup."""
    from commands import rns
    return rns

logger = logging.getLogger(__name__)

# Desired menu order for the RNS submenu.
# Sub-handler items are merged from the "rns" section; own items are inline.
_RNS_ORDERING = [
    "status", "monitor", "rnode_interference", "paths", "sniffer",
    "probe", "identity", "nodes", "positions",
    "diag", "repair", "drift",
    "ifaces", "config", "edit", "logging", "check",
    # Overlaps Status/Paths/Probe/Identity above; ordered last on purpose.
    "tools",
]


class RNSMenuHandler(BaseHandler):
    """TUI handler for the RNS / Reticulum submenu."""

    handler_id = "rns_menu"
    menu_section = "mesh_networks"

    def menu_items(self):
        return [
            ("rns", "RNS / Reticulum     Status, gateway, messaging", "rns"),
        ]

    def execute(self, action):
        if action == "rns":
            self._rns_submenu()

    # ------------------------------------------------------------------
    # Submenu dispatcher
    # ------------------------------------------------------------------

    MENU_TITLE = "RNS / Reticulum"
    MENU_SUBTITLE = "Reticulum Network Stack tools:"

    def menu_choices(self):
        """The submenu's rows — PURE (no I/O): the loop below and
        scripts/tui_smoke.py both render exactly this list (2026-10-03)."""
        # Build choices from "rns" section handlers + own items
        registry_items = {}
        if self.ctx.registry:
            for tag, desc in self.ctx.registry.get_menu_items("rns"):
                registry_items[tag] = desc

        # Own items (not from sub-handlers)
        own_items = {
            "status": "RNS Status (rnstatus)",
            "paths": "RNS Path Table (rnpath)",
            "probe": "Probe Destination (rnprobe)",
            "identity": "Identity Info (rnid)",
            "nodes": "Known Destinations",
            "positions": "Set Node Positions (for map)",
        }

        # Merge: registry items + own items
        all_items = {}
        all_items.update(own_items)
        all_items.update(registry_items)  # registry wins on conflicts

        # Build ordered choices list
        choices = []
        seen = set()
        for tag in _RNS_ORDERING:
            if tag in all_items and tag not in seen:
                choices.append((tag, all_items[tag]))
                seen.add(tag)
        # Add any items not in the ordering list
        for tag, desc in all_items.items():
            if tag not in seen:
                choices.append((tag, desc))
                seen.add(tag)
        choices.append(("back", "Back"))
        return choices

    def _rns_submenu(self):
        """RNS / Reticulum submenu — dispatches to sub-handlers and own methods."""
        while True:
            choices = self.menu_choices()

            choice = self.ctx.dialog.menu(
                self.MENU_TITLE,
                self.MENU_SUBTITLE,
                choices
            )

            if choice is None or choice == "back":
                break

            # Try sub-handler dispatch first (rns section)
            if self.ctx.registry and self.ctx.registry.dispatch("rns", choice):
                continue

            # Own inline dispatches
            own_dispatch = {
                "probe": ("Probe Destination", self._rns_probe_destination),
                "identity": ("Identity Info", self._rns_identity_info),
                "nodes": ("Known Destinations", self._rns_known_destinations),
                "positions": ("Set Node Positions", self._rns_set_node_positions),
            }
            entry = own_dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
                continue

            # Inline RNS tool commands (status, paths) — need diagnostics handler
            try:
                diag = self.ctx.registry.get_handler("rns_diagnostics") if self.ctx.registry else None
                if choice == "status":
                    clear_screen()
                    print("=== RNS Status ===\n")
                    if diag:
                        diag._run_rns_tool(['rnstatus'], 'rnstatus')
                    else:
                        print("RNS diagnostics handler not available.")
                    self.ctx.wait_for_enter()
                elif choice == "paths":
                    clear_screen()
                    print("=== RNS Path Table ===\n")
                    if diag:
                        diag._run_rns_tool(['rnpath', '-t'], 'rnpath')
                    else:
                        print("RNS diagnostics handler not available.")
                    self.ctx.wait_for_enter()
                else:
                    # Hybrid dispatch — see NetworkToolsHandler._network_menu.
                    self.ctx.notify_unwired(choice, "RNSMenuHandler._rns_submenu")
            except KeyboardInterrupt:
                pass
            except Exception as e:
                self.ctx.dialog.msgbox(
                    "RNS Error",
                    f"Operation failed:\n{type(e).__name__}: {e}\n\n"
                    f"Check that rnsd is running (Service Control)."
                )

    # ------------------------------------------------------------------
    # Own methods (from rns_menu_mixin.py)
    # ------------------------------------------------------------------

    def _rns_probe_destination(self):
        """Probe an RNS destination to test reachability."""
        clear_screen()
        print("=== Probe RNS Destination ===\n")
        print("Probe tests reachability of a destination on the RNS network.")
        print("Enter the full destination hash (32 hex chars), or a partial hash.\n")

        try:
            dest_hash = input("Destination hash (or 'q' to cancel): ").strip()
        except (KeyboardInterrupt, EOFError):
            print()
            return
        if not dest_hash or dest_hash.lower() == 'q':
            return

        # Validate hex format to prevent flag injection
        if not re.match(r'^[0-9a-fA-F]+$', dest_hash):
            print("Error: Hash must contain only hex characters (0-9, a-f).")
            self.ctx.wait_for_enter()
            return

        print(f"\nProbing {dest_hash}...\n")
        diag = self.ctx.registry.get_handler("rns_diagnostics") if self.ctx.registry else None
        if diag:
            diag._run_rns_tool(['rnprobe', dest_hash], 'rnprobe')
        else:
            print("RNS diagnostics handler not available.")
        self.ctx.wait_for_enter()

    def _rns_identity_info(self):
        """Show RNS identity information."""
        # No printed header: the dialog backend clears the screen before
        # drawing, so it was never seen (audit W12); the menu title carries it.
        while True:
            # Check identity status for menu hints
            config_dir = ReticulumPaths.get_config_dir()
            rnsd_exists = _rns_cmds().rnsd_identity_path(config_dir).exists()
            gw_exists = _rns_cmds().get_identity_path().exists()

            choices = [
                ("show", "Show local identity"),
                ("create", "Create gateway identity" + (
                    " (exists)" if gw_exists else "")),
                ("path", "Show identity file paths"),
                ("recall", "Recall identity by hash"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "RNS Identity",
                "Identity management:",
                choices
            )

            if choice is None or choice == "back":
                break

            diag = self.ctx.registry.get_handler("rns_diagnostics") if self.ctx.registry else None

            try:
                if choice == "create":
                    self._create_rns_identities()

                elif choice == "show":
                    clear_screen()
                    print("=== Local RNS Identity ===\n")

                    rnsd_identity = _rns_cmds().rnsd_identity_path(config_dir)
                    if rnsd_identity.exists():
                        print(f"rnsd identity: {rnsd_identity}")
                        if diag:
                            diag._run_rns_tool(
                                ['rnid', '-i', str(rnsd_identity), '-p'],
                                'rnid'
                            )
                    else:
                        print(f"rnsd identity: {rnsd_identity}")
                        print("  Not found — rnsd creates it when it first starts.\n")

                    gw_id = _rns_cmds().get_identity_path()
                    print(f"\nMeshForge gateway identity: {gw_id}")
                    if gw_id.exists():
                        if diag:
                            diag._run_rns_tool(
                                ['rnid', '-i', str(gw_id), '-p'],
                                'rnid'
                            )
                    else:
                        print("  Not created — use 'Create gateway identity' to generate.")
                    self.ctx.wait_for_enter()

                elif choice == "path":
                    clear_screen()
                    print("=== RNS Identity Paths ===\n")
                    identity_path = _rns_cmds().rnsd_identity_path(config_dir)
                    print(f"RNS config dir:    {config_dir}")
                    print(f"RNS identity file: {identity_path}")
                    if identity_path.exists():
                        stat = identity_path.stat()
                        print(f"  Size: {stat.st_size} bytes")
                        from datetime import datetime
                        mtime = datetime.fromtimestamp(stat.st_mtime)
                        print(f"  Modified: {mtime.strftime('%Y-%m-%d %H:%M:%S')}")
                    else:
                        print("  Not found (created on first rnsd start)")

                    gw_id = _rns_cmds().get_identity_path()
                    print(f"\nMeshForge gateway:  {gw_id}")
                    if gw_id.exists():
                        stat = gw_id.stat()
                        print(f"  Size: {stat.st_size} bytes")
                    else:
                        print("  Not created yet")
                    self.ctx.wait_for_enter()

                elif choice == "recall":
                    clear_screen()
                    print("=== Recall RNS Identity ===\n")
                    print("Look up a known identity by its destination hash.\n")
                    try:
                        dest_hash = input("Destination hash (or 'q' to cancel): ").strip()
                    except (KeyboardInterrupt, EOFError):
                        print()
                        continue
                    if dest_hash and dest_hash.lower() != 'q':
                        if not re.match(r'^[0-9a-fA-F]+$', dest_hash):
                            print("Error: Hash must contain only hex characters (0-9, a-f).")
                        elif diag:
                            diag._run_rns_tool(['rnid', '--recall', dest_hash], 'rnid')
                        else:
                            print("RNS diagnostics handler not available.")
                    self.ctx.wait_for_enter()
            except KeyboardInterrupt:
                pass
            except Exception as e:
                self.ctx.dialog.msgbox(
                    "Identity Error",
                    f"Operation failed:\n{type(e).__name__}: {e}"
                )

    def _create_rns_identities(self):
        """Create RNS and gateway identities from the TUI."""
        clear_screen()
        print("=== Create RNS Identities ===\n")

        try:
            config_dir = ReticulumPaths.get_config_dir()

            # Show current state
            rns_id = _rns_cmds().rnsd_identity_path(config_dir)
            gw_id = _rns_cmds().get_identity_path()
            print(f"rnsd identity:    {rns_id}")
            print(f"  Status: {'EXISTS' if rns_id.exists() else 'not yet created — rnsd creates it on first start'}")
            print(f"Gateway identity: {gw_id}")
            print(f"  Status: {'EXISTS' if gw_id.exists() else 'MISSING'}\n")

            if gw_id.exists():
                print("The gateway identity already exists. Nothing to create "
                      "(MeshForge never creates rnsd's identity).")
                self.ctx.wait_for_enter()
                return

            result = _rns_cmds().create_identities()
            if result.success:
                print(f"OK: {result.message}")
                created = result.data.get('created', [])
                if 'rns' in created:
                    print(f"  Created: {result.data['rns_identity']}")
                if 'gateway' in created:
                    print(f"  Created: {result.data['gateway_identity']}")
                if not created:
                    print("  Nothing was created.")
            else:
                print(f"ERROR: {result.message}")
        except Exception as e:
            print(f"ERROR: {type(e).__name__}: {e}")
        self.ctx.wait_for_enter()

    def _rns_known_destinations(self):
        """Show known RNS destinations from the running rnsd instance."""
        clear_screen()
        print("=== Known RNS Destinations ===\n")

        result = _rns_cmds().list_known_destinations()

        if result.success:
            nodes = result.data.get('nodes', [])
            count = result.data.get('count', 0)

            if count == 0:
                print("No known destinations yet.")
                print("\nNodes appear when they announce or when you request paths.")
                print("Make sure rnsd is running (Service Control).")
            else:
                print(f"Found {count} destination(s):\n")
                print(f"{'Hash':>10}  {'Hops':>5}  {'Source':<20}  {'Name'}")
                print("-" * 60)
                for node in nodes:
                    short = node.get('short_hash', '?')
                    hops = node.get('hops', -1)
                    hops_str = str(hops) if hops >= 0 else '?'
                    source = node.get('source', 'unknown')
                    name = node.get('name', '')
                    print(f"{short:>10}  {hops_str:>5}  {source:<20}  {name}")
        else:
            print(f"Error: {result.message}")
            fix_hint = (result.data or {}).get('fix_hint', '')
            if fix_hint:
                print(f"Fix: {fix_hint}")

        self.ctx.wait_for_enter()

    def _rns_set_node_positions(self):
        """Set GPS positions for RNS nodes so they appear on the map."""
        while True:
            clear_screen()
            print("=== Set RNS Node Positions ===\n")
            print("NomadNet nodes don't broadcast GPS. Set positions manually")
            print("so your RNS nodes appear on the live network map.\n")

            # Load node tracker and cache
            try:
                from gateway.node_tracker import get_node_tracker
                tracker = get_node_tracker()
                rns_nodes = tracker.get_rns_nodes()
            except Exception as e:
                print(f"Error loading node tracker: {e}")
                self.ctx.wait_for_enter()
                return

            if not rns_nodes:
                print("No RNS nodes discovered yet.")
                print("\nMake sure rnsd is running and you've exchanged announces")
                print("with other nodes (via NomadNet or Sideband).")
                self.ctx.wait_for_enter()
                return

            # Build menu of nodes
            choices = []
            print(f"{'#':<3} {'Name':<20} {'Hash':<12} {'Position'}")
            print("-" * 60)
            for i, node in enumerate(rns_nodes):
                if node.position.is_valid():
                    pos_str = f"({node.position.latitude:.4f}, {node.position.longitude:.4f})"
                else:
                    pos_str = "NOT SET"
                name = node.name[:18] if node.name else node.id[:18]
                hash_short = node.id.replace('rns_', '')[:10]
                print(f"{i+1:<3} {name:<20} {hash_short:<12} {pos_str}")
                choices.append((str(i), f"{name} - {pos_str}"))

            choices.append(("back", "Back to RNS Menu"))
            print()

            choice = self.ctx.dialog.menu(
                "Select Node",
                "Choose a node to set its position:",
                choices
            )

            if choice is None or choice == "back":
                break

            try:
                idx = int(choice)
                if 0 <= idx < len(rns_nodes):
                    self._set_single_node_position(rns_nodes[idx])
            except ValueError:
                pass

    def _set_single_node_position(self, node):
        """Set position for a single RNS node."""
        clear_screen()
        print(f"=== Set Position for {node.name} ===\n")
        print(f"Node ID: {node.id}")
        if node.position.is_valid():
            print(f"Current: ({node.position.latitude:.6f}, {node.position.longitude:.6f})")
        else:
            print("Current: NOT SET")
        print()
        print("Enter coordinates in decimal degrees (e.g., 21.3069 for latitude)")
        print("Tip: Get coords from Google Maps by right-clicking a location\n")

        try:
            lat_str = input("Latitude (e.g., 21.3069): ").strip()
            if not lat_str:
                print("Cancelled.")
                self.ctx.wait_for_enter()
                return

            lon_str = input("Longitude (e.g., -157.8583): ").strip()
            if not lon_str:
                print("Cancelled.")
                self.ctx.wait_for_enter()
                return

            lat = float(lat_str)
            lon = float(lon_str)

            # Validate
            if not (-90 <= lat <= 90):
                print(f"Invalid latitude: {lat} (must be -90 to 90)")
                self.ctx.wait_for_enter()
                return
            if not (-180 <= lon <= 180):
                print(f"Invalid longitude: {lon} (must be -180 to 180)")
                self.ctx.wait_for_enter()
                return

            # Optional: name
            name_input = input(f"Name [{node.name}]: ").strip()
            new_name = name_input if name_input else node.name

            # Save to cache
            err = self._save_rns_node_position(node.id, new_name, lat, lon)
            if err and err.startswith("saved to "):
                # The full file landed; only the hot copy did not (slice-3
                # Fable r2 #4: "NOT saved: saved to …" contradicted itself).
                print(f"\nSaved: {new_name} at ({lat:.6f}, {lon:.6f}) — but {err}")
            elif err:
                print(f"\nNOT saved: {err}")
            else:
                print(f"\nSaved: {new_name} at ({lat:.6f}, {lon:.6f})")
                print("Refresh the map to see the updated position.")

        except ValueError as e:
            print(f"Invalid input: {e}")
        except (KeyboardInterrupt, EOFError):
            print("\nCancelled.")

        self.ctx.wait_for_enter()

    def _save_rns_node_position(self, node_id: str, name: str, lat: float, lon: float):
        """Save an RNS node position to the node cache.

        Returns None on success, else why nothing was written. node_cache.json
        is the GATEWAY's shared state: an unreadable file used to be reset to
        empty and saved, wiping every node to add one position (TUI audit
        finding 9). An unreadable existing file is now refused, and the write
        is atomic.
        """
        cache_path = get_real_user_home() / '.config' / 'meshforge' / 'node_cache.json'
        cache_path.parent.mkdir(parents=True, exist_ok=True)

        # Load existing cache
        if cache_path.exists():
            try:
                with open(cache_path) as f:
                    data = json.load(f)
            except (json.JSONDecodeError, IOError) as e:
                return (f"{cache_path} exists but is unreadable ({e}); "
                        f"refusing to overwrite the gateway's node cache")
            if not isinstance(data, dict):
                return (f"{cache_path} is not a node-cache object; "
                        f"refusing to overwrite it")
        else:
            data = {'version': 1, 'nodes': []}

        if 'nodes' not in data:
            data['nodes'] = []

        # Find and update or add node
        found = False
        for node in data['nodes']:
            if node.get('id') == node_id:
                node['name'] = name
                node['position'] = {'latitude': lat, 'longitude': lon, 'altitude': 0}
                node['network'] = 'rns'
                found = True
                break

        if not found:
            data['nodes'].append({
                'id': node_id,
                'name': name,
                'network': 'rns',
                'position': {'latitude': lat, 'longitude': lon, 'altitude': 0},
                'is_online': True,
            })

        # Save — atomic, owner/mode kept (the gateway reads this file)
        from utils.paths import atomic_write_text_preserving
        try:
            atomic_write_text_preserving(cache_path, json.dumps(data, indent=2))
        except OSError as e:
            return f"could not write {cache_path}: {e}"
        return self._patch_hot_node_position(cache_path, node_id, name, lat, lon)

    @staticmethod
    def _patch_hot_node_position(cache_path, node_id, name, lat, lon):
        """Carry the edit into node_cache.hot.json too (REL-1 SD slice 3).

        Every reader overlays the hot sibling on the full file with hot
        fields winning, so a hot entry for this node — the gateway's view,
        position null — hid an edit made to the full file alone. No hot file,
        or none for this node: nothing to do. Returns None, or why the edit
        is in the full file only."""
        from utils.node_cache_reader import hot_sibling
        hot_path = hot_sibling(cache_path)
        if not hot_path.exists():
            return None
        try:
            with open(hot_path) as f:
                hot = json.load(f)
            entries = [n for n in hot.get('nodes') or []
                       if isinstance(n, dict) and n.get('id') == node_id]
        except Exception as e:  # noqa: BLE001 — the full file already landed
            # TOTAL (slice-3 Fable r1 #2): any hot file the reader would call
            # unreadable (wrong shape, bad UTF-8, 60 000-deep nesting) must
            # not raise past an edit that was saved — the caller printed
            # "Invalid input" for a UnicodeDecodeError.
            return (f"saved to {cache_path.name}, but {hot_path.name} is "
                    f"unreadable ({type(e).__name__}); readers may not show the edit")
        if not entries:
            return None
        for n in entries:
            n['name'] = name
            n['position'] = {'latitude': lat, 'longitude': lon, 'altitude': 0}
            n['network'] = 'rns'
        from utils.paths import atomic_write_text_preserving
        try:
            atomic_write_text_preserving(hot_path, json.dumps(hot))
        except OSError as e:
            return (f"saved to {cache_path.name}, but could not update "
                    f"{hot_path.name} ({e}); readers may not show the edit")
        return None
