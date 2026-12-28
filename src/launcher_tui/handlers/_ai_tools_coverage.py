"""Coverage map and node-density heatmap menus for AIToolsHandler.

Extracted from ai_tools.py for file size compliance (CLAUDE.md #6).

Host class must provide:
- self.ctx (TUIContext)
- self._open_in_browser(url)
- self._is_headless()
"""

import json
import logging
import os
import subprocess
import threading
import webbrowser

from utils.map_source_reasons import unread_sources

logger = logging.getLogger(__name__)

#: Coverage-map source choice -> the collector's `source_origin` tag
#: (utils.map_data_collector._tag_source_origin). One table, so a new origin
#: name fails a test rather than silently matching nothing.
_ORIGIN_FOR_SOURCE = {
    "meshtasticd": "local_radio",
    "mqtt": "mqtt_local",
    "rns": "rns_path_table",
}

#: ... and the sources whose failure leaves nodes out of that choice.
_REPORTS_FOR_SOURCE = {
    "meshtasticd": ("meshtasticd", "direct_radio"),
    "mqtt": ("mqtt",),
    "rns": ("rns_direct",),
}


def _load_map_data_collector():
    """Deferred import: utils.map_data_service transitively pulls the RNS/LXMF
    collector stack (~1000 modules, ~900 ms — the single largest TUI startup
    cost when this lived at module level). The cost belongs to the map menus,
    not the launcher. Returns the class, or None when the map stack is missing.
    """
    try:
        from utils.map_data_service import MapDataCollector
        return MapDataCollector
    except ImportError:
        return None


#: The running map service's merged view. Loopback is always inside its read
#: gate. 30 s: a federated box serves ~30 MB (measured 2026-09-26).
_SERVICE_GEOJSON_URL = "http://127.0.0.1:5000/api/nodes/geojson"


def _service_refusal(error):
    """Why a RUNNING map service has no nodes yet, or None: some other failure."""
    try:
        said = json.loads(error.read(65536))
    except (OSError, ValueError):
        return None
    state = said.get("state") if isinstance(said, dict) else None
    if state == "warming":
        since = said.get("elapsed_s")
        so_far = f" ({since:.0f} s so far)" if isinstance(since, (int, float)) else ""
        return f"the map service is still starting{so_far}. Try again in a minute"
    if state == "blind":
        return f"the map service cannot read its sources: {said.get('reason') or 'no reason given'}"
    return None


def _collect_geojson():
    """(geojson, via) — the running map service's collection when :5000
    answers, else an in-process MapDataCollector; (None, reason) when neither.

    Why the service first (2026-09-26): an in-process collector reads
    meshtasticd over TCP :4403 guarded only by an in-process threading lock,
    so the TUI opened a SECOND PhoneAPI client beside the map service's own
    (the #17 single-consumer class). The service already holds the merged
    answer; reading it touches no radio.
    """
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(_SERVICE_GEOJSON_URL, timeout=30) as r:
            data = json.load(r)
        if isinstance(data, dict) and isinstance(data.get("features"), list):
            return data, "running map service (:5000)"
        logger.debug("map service geojson had no feature list; collecting in-process")
    except urllib.error.HTTPError as e:
        why = _service_refusal(e)
        if why:   # it runs and holds the radio: collecting here would be a second client
            return None, why
        logger.debug("map service geojson refused (%s); collecting in-process", e)
    except (OSError, ValueError) as e:
        logger.debug("map service geojson unavailable (%s); collecting in-process", e)
    MapDataCollector = _load_map_data_collector()
    if MapDataCollector is None:
        return None, "map service not answering and the map stack is not installed"
    return MapDataCollector().collect(), "in-process collector (map service not answering)"


class CoverageMapAndHeatmapMixin:
    """Mixin: coverage map generation, source filtering, heatmap, browser opener."""

    @staticmethod
    def _unread_text(lines) -> str:
        """For the dialog: what was not read, so nodes may be missing."""
        if not lines:
            return ""
        return "\n\nNot everything was read, nodes may be missing:\n" + "\n".join(f"  {line}" for line in lines)

    def _generate_coverage_map(self):
        """Generate a coverage map and open in browser."""
        source_choices = [
            ("all", "All sources (recommended)"),
            ("live", "Live from meshtasticd only"),
            ("mqtt", "From MQTT broker"),
            ("file", "From saved node file"),
            ("back", "Back"),
        ]

        choice = self.ctx.dialog.menu(
            "Coverage Map",
            "Select node data source:",
            source_choices
        )

        if choice is None or choice == "back":
            return

        self.ctx.dialog.infobox("Generating", "Creating coverage map...")

        try:
            from utils.coverage_map import CoverageMapGenerator
            from utils.paths import get_real_user_home

            generator = CoverageMapGenerator()

            if choice == "all":
                geojson, via = _collect_geojson()
                if geojson is None:
                    self.ctx.dialog.msgbox("Error", f"No node data: {via}.")
                    return
                features = geojson.get('features', [])
                if features:
                    generator.add_nodes_from_geojson(geojson)
                    self.ctx.dialog.infobox(
                        "Generating",
                        f"Found {len(features)} nodes from all sources..."
                    )
                else:
                    self.ctx.dialog.msgbox(
                        "No Nodes",
                        "No nodes found from any source.\n\n"
                        "Check meshtasticd, MQTT, or node cache."
                        + self._unread_text(unread_sources(geojson.get("properties")))
                    )
                    return

            elif choice == "live":
                geojson = self._get_nodes_geojson_by_source("meshtasticd")
                if geojson.get("error"):
                    self.ctx.dialog.msgbox("Error", f"No node data: {geojson['error']}.")
                    return
                features = geojson.get('features', [])
                if features:
                    generator.add_nodes_from_geojson(geojson)
                    self.ctx.dialog.infobox(
                        "Generating",
                        f"Found {len(features)} nodes from meshtasticd..."
                    )
                else:
                    self.ctx.dialog.msgbox(
                        "No Nodes",
                        "No nodes found from meshtasticd.\n\n"
                        "Ensure meshtasticd is running and has nodes with GPS."
                        + self._unread_text(unread_sources(geojson.get("properties")))
                    )
                    return

            elif choice == "mqtt":
                geojson = self._get_nodes_geojson_by_source("mqtt")
                if geojson.get("error"):
                    self.ctx.dialog.msgbox("Error", f"No node data: {geojson['error']}.")
                    return
                features = geojson.get('features', [])
                if features:
                    generator.add_nodes_from_geojson(geojson)
                    self.ctx.dialog.infobox(
                        "Generating",
                        f"Found {len(features)} nodes from MQTT..."
                    )
                else:
                    self.ctx.dialog.msgbox(
                        "No Nodes",
                        "No nodes found from MQTT cache.\n\n"
                        "MQTT nodes are cached when monitoring is running."
                        + self._unread_text(unread_sources(geojson.get("properties")))
                    )
                    return

            elif choice == "file":
                file_path = self.ctx.dialog.inputbox(
                    "Node File",
                    "Enter path to node JSON file:"
                )
                if not file_path:
                    return
                try:
                    with open(file_path) as f:
                        data = json.load(f)
                    generator.add_nodes_from_geojson(data)
                except Exception as e:
                    self.ctx.dialog.msgbox("Error", f"Failed to load file: {e}")
                    return

            output_dir = get_real_user_home() / ".local" / "share" / "meshforge"
            output_dir.mkdir(parents=True, exist_ok=True)
            output_file = output_dir / "coverage_map.html"

            generator.generate(str(output_file))

            self.ctx.dialog.msgbox(
                "Map Generated",
                f"Coverage map saved to:\n{output_file}{self._unread_text(generator.unread)}\n\n"
                "Opening in browser..."
            )

            self._open_in_browser(str(output_file))

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Map generation failed: {e}")

    def _get_nodes_geojson_by_source(self, source: str) -> dict:
        """Get nodes from a specific source using MapDataCollector.

        Args:
            source: Source filter — "meshtasticd", "mqtt", or "rns".

        Filters on ``source_origin`` (the collector's own provenance tag),
        never ``source``: no feature carries ``source == "meshtasticd"`` or
        ``"mqtt"`` (measured on 5 fleet boxes 2026-09-26 — local radio nodes
        read ``source`` null / ``unified_tracker``), so both menu choices
        answered "No nodes found" beside 196 radio nodes. Federated features
        copy the PEER's origin, so they are excluded — "live from meshtasticd"
        means THIS box's radio.
        """
        origin = _ORIGIN_FOR_SOURCE.get(source)
        if origin is None:
            return {"type": "FeatureCollection", "features": []}

        try:
            geojson, via = _collect_geojson()
            if geojson is None:
                return {"type": "FeatureCollection", "features": [], "error": via}

            filtered_features = [
                f for f in geojson.get('features', [])
                if f.get('properties', {}).get('source_origin') == origin
                and f.get('properties', {}).get('source') != 'federation'
            ]

            report = (geojson.get("properties") or {}).get("source_diagnostics") or {}
            return {
                "type": "FeatureCollection",
                "features": filtered_features,
                "properties": {
                    "source_diagnostics": {k: report[k] for k in _REPORTS_FOR_SOURCE[source] if k in report},
                    "source": source,
                    "count": len(filtered_features)
                }
            }
        except Exception as e:
            logger.debug("GeoJSON collection failed: %s", e)
            return {"type": "FeatureCollection", "features": [], "error": str(e) or type(e).__name__}

    def _open_in_browser(self, url: str):
        """Open URL in browser (in background thread).

        Handles running as root by using sudo -u to run browser as real user.
        On headless/SSH sessions, shows the URL for manual access instead.
        """
        if self._is_headless():
            self.ctx.dialog.msgbox(
                "No Display",
                f"No graphical display detected (headless/SSH).\n\n"
                f"Open this URL in your local browser:\n{url}"
            )
            return

        def do_open():
            try:
                real_user = os.environ.get('SUDO_USER')
                if os.geteuid() == 0 and real_user:
                    subprocess.run(
                        ['sudo', '-u', real_user, 'xdg-open', url],
                        capture_output=True,
                        timeout=10
                    )
                else:
                    subprocess.run(
                        ['xdg-open', url],
                        capture_output=True,
                        timeout=10
                    )
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                try:
                    webbrowser.open(url)
                except (webbrowser.Error, OSError) as e:
                    logger.warning("Could not open browser: %s", e)

        threading.Thread(target=do_open, daemon=True).start()

    def _generate_heatmap(self):
        """Generate a node density heatmap and open in browser."""
        self.ctx.dialog.infobox("Generating", "Creating node density heatmap...")

        try:
            from utils.coverage_map import CoverageMapGenerator
            from utils.paths import get_real_user_home

            generator = CoverageMapGenerator()

            geojson, via = _collect_geojson()
            if geojson is None:
                self.ctx.dialog.msgbox("Error", f"No node data: {via}.")
                return
            features = geojson.get('features', [])
            if features:
                generator.add_nodes_from_geojson(geojson)
            else:
                self.ctx.dialog.msgbox(
                    "No Nodes",
                    "No nodes found from any source.\n\n"
                    "Check meshtasticd, MQTT, or node cache."
                    + self._unread_text(unread_sources(geojson.get("properties")))
                )
                return

            output_dir = get_real_user_home() / ".local" / "share" / "meshforge"
            output_dir.mkdir(parents=True, exist_ok=True)
            output_file = str(output_dir / "coverage_heatmap.html")

            result_path = generator.generate_heatmap(output_path=output_file)

            self.ctx.dialog.msgbox(
                "Heatmap Generated",
                f"Node density heatmap saved to:\n{result_path}{self._unread_text(generator.unread)}\n\n"
                "Opening in browser..."
            )
            self._open_in_browser(result_path)

        except Exception as e:
            self.ctx.dialog.msgbox("Error", f"Heatmap generation failed: {e}")
