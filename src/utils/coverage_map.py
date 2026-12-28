"""
Coverage Map Generator for MeshForge.

Writes maps to a file: node positions, estimated coverage circles, links, and a
heatmap of node density. One file each, everything inside it: it opens in any
browser, from a disk or a mail, with no internet and no server (see
utils/saved_page.py). Only the background pictures come from the internet;
without them the page draws a coastline and says so.

⚠️ The tile caches in this module and in utils/tile_cache.py are written and
never read back: nothing serves them, these maps included.

Usage:
    from utils.coverage_map import CoverageMapGenerator

    generator = CoverageMapGenerator()
    generator.add_nodes(nodes)
    generator.generate("coverage_map.html")
"""

import logging
import math
import urllib.request
from html import escape as html_escape
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

# Import centralized path utility for sudo compatibility
from utils.map_source_reasons import unread_sources
from utils.battery_level import battery_text
from utils.paths import get_real_user_home
from utils.saved_page import leaflet_page, on_earth

logger = logging.getLogger(__name__)


# Offline tile providers that don't require API keys
OFFLINE_TILE_PROVIDERS = {
    'openstreetmap': {
        'url': 'https://tile.openstreetmap.org/{z}/{x}/{y}.png',
        'attr': '© OpenStreetMap contributors',
        'name': 'OpenStreetMap',
    },
    'opentopomap': {
        'url': 'https://tile.opentopomap.org/{z}/{x}/{y}.png',
        'attr': '© OpenTopoMap (CC-BY-SA)',
        'name': 'OpenTopoMap',
    },
    'stamen_terrain': {
        'url': 'https://tiles.stadiamaps.com/tiles/stamen_terrain/{z}/{x}/{y}.png',
        'attr': '© Stadia Maps, Stamen Design, OpenStreetMap',
        'name': 'Terrain',
    },
}


class TileCacheManager:
    """
    Manages offline map tile caching for field use without internet.

    Inspired by meshtastic/standalone-ui FileLoader pattern.
    Provides tile download, storage, and retrieval for offline map viewing.

    Usage:
        cache = TileCacheManager()

        # Cache tiles for a location
        cache.cache_area(lat=21.3, lon=-157.8, radius_km=20)

        # Get cache statistics
        stats = cache.get_stats()
        print(f"Cached: {stats['tile_count']} tiles, {stats['size_mb']:.1f} MB")

        # Clear old tiles
        cache.clear(older_than_days=30)
    """

    # Default max cache size in MB (500 MB)
    DEFAULT_MAX_CACHE_MB = 500

    def __init__(self, provider: str = 'openstreetmap',
                 max_cache_mb: int = DEFAULT_MAX_CACHE_MB):
        self.provider = provider
        self._cache_dir = get_tile_cache_dir()
        self._max_cache_bytes = max_cache_mb * 1024 * 1024
        self._provider_info = OFFLINE_TILE_PROVIDERS.get(
            provider, OFFLINE_TILE_PROVIDERS['openstreetmap']
        )

    @property
    def cache_dir(self) -> Path:
        """Get the cache directory for current provider."""
        return self._cache_dir / self.provider

    def cache_area(self, lat: float, lon: float, radius_km: float = 10,
                   zoom_levels: Optional[List[int]] = None,
                   progress_callback: Optional[callable] = None) -> Dict[str, Any]:
        """
        Cache tiles for an area.

        Args:
            lat: Center latitude
            lon: Center longitude
            radius_km: Radius in kilometers
            zoom_levels: Zoom levels to cache (default: [8, 10, 12, 14])
            progress_callback: Optional callback(current, total, tile_path)

        Returns:
            Dict with caching results
        """
        if zoom_levels is None:
            zoom_levels = [8, 10, 12, 14]

        url_template = self._provider_info['url']
        result = {
            'tiles_cached': 0,
            'tiles_skipped': 0,
            'tiles_failed': 0,
            'total_size': 0,
            'zoom_levels': zoom_levels,
            'center': (lat, lon),
            'radius_km': radius_km
        }

        # Calculate total tiles for progress
        all_tiles = []
        for zoom in zoom_levels:
            tiles = _get_tiles_for_area(lat, lon, radius_km, zoom)
            all_tiles.extend([(zoom, x, y) for x, y in tiles])

        total = len(all_tiles)

        for i, (zoom, x, y) in enumerate(all_tiles):
            tile_path = self.cache_dir / str(zoom) / str(x) / f"{y}.png"

            if progress_callback:
                progress_callback(i + 1, total, str(tile_path))

            if tile_path.exists():
                result['tiles_skipped'] += 1
                result['total_size'] += tile_path.stat().st_size
                continue

            url = url_template.format(z=zoom, x=x, y=y)
            if download_tile(url, tile_path):
                result['tiles_cached'] += 1
                if tile_path.exists():
                    result['total_size'] += tile_path.stat().st_size
            else:
                result['tiles_failed'] += 1

        # Auto-enforce cache size limit
        self._enforce_cache_limit()

        return result

    def _enforce_cache_limit(self) -> None:
        """Remove oldest tiles if total cache exceeds max_cache_bytes.

        Prevents unbounded disk growth on resource-constrained systems.
        """
        if not self._cache_dir.exists():
            return

        try:
            # Collect all tiles with size and mtime
            tiles = []
            total_size = 0
            for tile_path in self._cache_dir.rglob("*.png"):
                try:
                    stat = tile_path.stat()
                    tiles.append((stat.st_mtime, stat.st_size, tile_path))
                    total_size += stat.st_size
                except OSError:
                    continue

            if total_size <= self._max_cache_bytes:
                return

            # Sort oldest first, remove until under limit
            tiles.sort()
            removed = 0
            for mtime, size, path in tiles:
                if total_size <= self._max_cache_bytes:
                    break
                try:
                    path.unlink()
                    total_size -= size
                    removed += 1
                except OSError:
                    continue

            if removed:
                import logging
                logging.getLogger(__name__).info(
                    f"Tile cache cleanup: removed {removed} oldest tiles "
                    f"to stay under {self._max_cache_bytes // (1024*1024)} MB limit"
                )
        except Exception:
            pass  # Cache enforcement is non-critical

    def get_stats(self) -> Dict[str, Any]:
        """
        Get cache statistics.

        Returns:
            Dict with tile_count, size_bytes, size_mb, providers, oldest_tile, newest_tile
        """
        stats = {
            'tile_count': 0,
            'size_bytes': 0,
            'size_mb': 0.0,
            'providers': [],
            'oldest_tile': None,
            'newest_tile': None,
            'zoom_levels': set()
        }

        if not self._cache_dir.exists():
            return stats

        oldest_time = None
        newest_time = None

        for provider_dir in self._cache_dir.iterdir():
            if provider_dir.is_dir():
                stats['providers'].append(provider_dir.name)

                for tile_path in provider_dir.rglob("*.png"):
                    stats['tile_count'] += 1
                    stats['size_bytes'] += tile_path.stat().st_size

                    mtime = tile_path.stat().st_mtime
                    if oldest_time is None or mtime < oldest_time:
                        oldest_time = mtime
                    if newest_time is None or mtime > newest_time:
                        newest_time = mtime

                    # Extract zoom level from path
                    try:
                        zoom = int(tile_path.parent.parent.name)
                        stats['zoom_levels'].add(zoom)
                    except (ValueError, AttributeError):
                        pass

        stats['size_mb'] = stats['size_bytes'] / (1024 * 1024)
        stats['zoom_levels'] = sorted(stats['zoom_levels'])

        if oldest_time:
            stats['oldest_tile'] = datetime.fromtimestamp(oldest_time).isoformat()
        if newest_time:
            stats['newest_tile'] = datetime.fromtimestamp(newest_time).isoformat()

        return stats

    def clear(self, older_than_days: Optional[int] = None,
              provider: Optional[str] = None) -> Dict[str, int]:
        """
        Clear cached tiles.

        Args:
            older_than_days: Only clear tiles older than N days (None = all)
            provider: Only clear specific provider (None = all)

        Returns:
            Dict with 'tiles_removed' and 'bytes_freed'
        """
        import shutil

        result = {'tiles_removed': 0, 'bytes_freed': 0}

        if not self._cache_dir.exists():
            return result

        cutoff_time = None
        if older_than_days is not None:
            cutoff_time = datetime.now().timestamp() - (older_than_days * 86400)

        dirs_to_check = []
        if provider:
            provider_dir = self._cache_dir / provider
            if provider_dir.exists():
                dirs_to_check.append(provider_dir)
        else:
            dirs_to_check = [d for d in self._cache_dir.iterdir() if d.is_dir()]

        for provider_dir in dirs_to_check:
            for tile_path in list(provider_dir.rglob("*.png")):
                should_remove = True

                if cutoff_time is not None:
                    if tile_path.stat().st_mtime >= cutoff_time:
                        should_remove = False

                if should_remove:
                    result['bytes_freed'] += tile_path.stat().st_size
                    tile_path.unlink()
                    result['tiles_removed'] += 1

            # Clean up empty directories
            for dirpath in sorted(provider_dir.rglob("*"), reverse=True):
                if dirpath.is_dir() and not any(dirpath.iterdir()):
                    dirpath.rmdir()

        return result

    def get_tile_path(self, zoom: int, x: int, y: int) -> Optional[Path]:
        """
        Get path to a cached tile, or None if not cached.

        Args:
            zoom: Zoom level
            x: Tile X coordinate
            y: Tile Y coordinate

        Returns:
            Path to tile file if cached, None otherwise
        """
        tile_path = self.cache_dir / str(zoom) / str(x) / f"{y}.png"
        return tile_path if tile_path.exists() else None

    def is_area_cached(self, lat: float, lon: float, radius_km: float = 5,
                       zoom: int = 12) -> Tuple[bool, float]:
        """
        Check if an area is cached.

        Args:
            lat: Center latitude
            lon: Center longitude
            radius_km: Radius to check
            zoom: Zoom level to check

        Returns:
            Tuple of (is_fully_cached, coverage_percent)
        """
        tiles = _get_tiles_for_area(lat, lon, radius_km, zoom)
        cached = sum(1 for x, y in tiles if self.get_tile_path(zoom, x, y))

        if not tiles:
            return True, 100.0

        coverage = (cached / len(tiles)) * 100
        return cached == len(tiles), coverage


def get_tile_cache_dir() -> Path:
    """Get the tile cache directory."""
    cache_dir = get_real_user_home() / ".cache" / "meshforge" / "tiles"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def download_tile(url: str, cache_path: Path) -> bool:
    """Download a tile to cache."""
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(url, headers={'User-Agent': 'MeshForge/1.0'})
        with urllib.request.urlopen(req, timeout=15) as response:
            cache_path.write_bytes(response.read())
        return True
    except Exception as e:
        logger.debug(f"Failed to download tile: {e}")
        return False


def cache_tiles_for_area(lat: float, lon: float, radius_km: float = 10,
                         zoom_levels: List[int] = None,
                         provider: str = 'openstreetmap') -> Dict:
    """
    Pre-cache tiles for an area for offline use.

    Args:
        lat: Center latitude
        lon: Center longitude
        radius_km: Radius in kilometers to cache
        zoom_levels: List of zoom levels to cache (default: [8, 10, 12, 14])
        provider: Tile provider name

    Returns:
        Dict with 'tiles_cached', 'tiles_failed', 'total_size' keys
    """
    if zoom_levels is None:
        zoom_levels = [8, 10, 12, 14]

    provider_info = OFFLINE_TILE_PROVIDERS.get(provider, OFFLINE_TILE_PROVIDERS['openstreetmap'])
    url_template = provider_info['url']
    cache_dir = get_tile_cache_dir() / provider

    result = {'tiles_cached': 0, 'tiles_failed': 0, 'total_size': 0}

    for zoom in zoom_levels:
        # Calculate tile range for this zoom level
        tiles = _get_tiles_for_area(lat, lon, radius_km, zoom)

        for x, y in tiles:
            tile_path = cache_dir / str(zoom) / str(x) / f"{y}.png"

            if tile_path.exists():
                result['tiles_cached'] += 1
                continue

            url = url_template.format(z=zoom, x=x, y=y)
            if download_tile(url, tile_path):
                result['tiles_cached'] += 1
                if tile_path.exists():
                    result['total_size'] += tile_path.stat().st_size
            else:
                result['tiles_failed'] += 1

    return result


def _get_tiles_for_area(lat: float, lon: float, radius_km: float, zoom: int) -> List[Tuple[int, int]]:
    """Get list of tile coordinates covering an area."""
    # Convert radius to degrees (approximate)
    lat_deg = radius_km / 111.0
    cos_lat = max(math.cos(math.radians(lat)), 0.01)
    lon_deg = radius_km / (111.0 * cos_lat)

    min_lat, max_lat = lat - lat_deg, lat + lat_deg
    min_lon, max_lon = lon - lon_deg, lon + lon_deg

    # Get tile bounds (note: y increases southward)
    x_min, _ = _latlon_to_tile(min_lat, min_lon, zoom)
    x_max, _ = _latlon_to_tile(max_lat, max_lon, zoom)
    _, y_min = _latlon_to_tile(max_lat, min_lon, zoom)
    _, y_max = _latlon_to_tile(min_lat, max_lon, zoom)

    # Ensure correct ordering
    if x_min > x_max:
        x_min, x_max = x_max, x_min
    if y_min > y_max:
        y_min, y_max = y_max, y_min

    tiles = []
    for x in range(x_min, x_max + 1):
        for y in range(y_min, y_max + 1):
            tiles.append((x, y))

    return tiles


def _latlon_to_tile(lat: float, lon: float, zoom: int) -> Tuple[int, int]:
    """Convert lat/lon to tile coordinates."""
    n = 2 ** zoom
    x = int((lon + 180) / 360 * n) % n
    # Clamp to Mercator limits to avoid math domain errors
    lat = max(-85.0511, min(85.0511, lat))
    lat_rad = math.radians(lat)
    y = int((1 - math.log(math.tan(lat_rad) + 1/math.cos(lat_rad)) / math.pi) / 2 * n)
    return x, y


@dataclass
class MapNode:
    """Node for mapping with required fields."""
    id: str
    name: str
    latitude: float
    longitude: float
    network: str = "meshtastic"  # meshtastic, rns
    is_online: bool = False
    is_gateway: bool = False
    via_mqtt: bool = False
    snr: Optional[float] = None
    rssi: Optional[int] = None
    battery: Optional[int] = None
    altitude: Optional[float] = None
    last_seen: str = ""
    hardware: str = ""
    role: str = ""


def _is_reading(value: Any) -> bool:
    """A number a radio can have measured; NaN and infinity are not."""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


class CoverageMapGenerator:
    """
    Coverage maps and heatmaps, saved as one HTML file each.
    """

    # Estimated coverage radius by LoRa preset (meters)
    PRESET_RANGES = {
        "LONG_FAST": 10000,      # ~10km typical
        "LONG_SLOW": 20000,      # ~20km
        "MEDIUM_FAST": 5000,     # ~5km
        "MEDIUM_SLOW": 8000,     # ~8km
        "SHORT_FAST": 2000,      # ~2km
        "SHORT_SLOW": 3000,      # ~3km
        "SHORT_TURBO": 1000,     # ~1km
        "DEFAULT": 5000,         # Default assumption
    }

    def __init__(self, lora_preset: str = "DEFAULT"):
        """
        Args:
            lora_preset: LoRa preset for coverage estimation
        """
        self._nodes: List[MapNode] = []
        self._links: List[Tuple[str, str, Dict]] = []  # (from_id, to_id, props)
        self._coverage_radius = self.PRESET_RANGES.get(lora_preset, 5000)
        #: what was not read when the nodes were collected; the map says it
        self.unread: List[str] = []

    def add_node(self, node: MapNode) -> None:
        """Add a single node to the map."""
        self._nodes.append(node)

    def add_nodes(self, nodes: List[MapNode]) -> None:
        """Add multiple nodes to the map."""
        self._nodes.extend(nodes)

    def add_nodes_from_geojson(self, geojson: Dict) -> None:
        """Add nodes from GeoJSON FeatureCollection, and what it says was not read."""
        self.unread += unread_sources(geojson.get("properties"))
        for feature in geojson.get("features", []):
            props = feature.get("properties", {})
            coords = (feature.get("geometry") or {}).get("coordinates") or [None, None]

            node = MapNode(
                id=props.get("id", ""),
                name=props.get("name", "Unknown"),
                longitude=coords[0],
                latitude=coords[1],
                network=props.get("network", "meshtastic"),
                is_online=props.get("is_online", False),
                is_gateway=props.get("is_gateway", False),
                via_mqtt=props.get("via_mqtt", False),
                snr=props.get("snr"),
                rssi=props.get("rssi"),
                battery=props.get("battery"),
                last_seen=props.get("last_seen", ""),
                hardware=props.get("hardware", ""),
                role=props.get("role", ""),
            )
            self._nodes.append(node)

    def add_link(self, from_id: str, to_id: str, **props) -> None:
        """Add a link between two nodes."""
        self._links.append((from_id, to_id, props))

    def add_link_with_quality(self, from_id: str, to_id: str, snr: float = None,
                               rssi: int = None, bidirectional: bool = True) -> None:
        """
        Add a link with quality-based coloring (inspired by Stridetastic).

        Args:
            from_id: Source node ID
            to_id: Destination node ID
            snr: Signal-to-noise ratio in dB
            rssi: Received signal strength indicator
            bidirectional: True if link works both ways
        """
        # SNR-based color coding
        # Excellent: > 10 dB (green)
        # Good: 5-10 dB (light green)
        # Marginal: 0-5 dB (yellow)
        # Poor: -5 to 0 dB (orange)
        # Bad: < -5 dB (red)
        if snr is not None:
            if snr > 10:
                color = '#22c55e'  # Green
                quality = 'Excellent'
            elif snr > 5:
                color = '#84cc16'  # Light green
                quality = 'Good'
            elif snr > 0:
                color = '#eab308'  # Yellow
                quality = 'Marginal'
            elif snr > -5:
                color = '#f97316'  # Orange
                quality = 'Poor'
            else:
                color = '#ef4444'  # Red
                quality = 'Bad'
        else:
            color = '#3b82f6'  # Blue (unknown)
            quality = 'Unknown'

        # Line weight based on quality
        weight = 3 if snr and snr > 5 else 2

        # Dashed line for unidirectional links
        dash_array = None if bidirectional else '5, 10'

        # Build label
        label_parts = [f"Quality: {quality}"]
        if snr is not None:
            label_parts.append(f"SNR: {snr:.1f} dB")
        if rssi is not None:
            label_parts.append(f"RSSI: {rssi} dBm")
        if not bidirectional:
            label_parts.append("(One-way)")

        self._links.append((from_id, to_id, {
            'color': color,
            'weight': weight,
            'dash_array': dash_array,
            'label': ', '.join(label_parts),
            'snr': snr,
            'rssi': rssi,
            'bidirectional': bidirectional,
        }))

    def add_links_from_neighborinfo(self, neighbor_data: List[Dict]) -> None:
        """
        Add links from Meshtastic NeighborInfo packets.

        Parses the standard NeighborInfo format from meshtastic telemetry.

        Args:
            neighbor_data: List of neighbor info dicts with structure:
                {
                    'node_id': '!abc123',
                    'neighbors': [
                        {'node_id': '!def456', 'snr': 8.5},
                        {'node_id': '!ghi789', 'snr': -2.0},
                    ]
                }
        """
        # Track which links we've seen for bidirectional detection
        seen_links = set()

        for node_info in neighbor_data:
            node_id = node_info.get('node_id', '')
            neighbors = node_info.get('neighbors', [])

            for neighbor in neighbors:
                neighbor_id = neighbor.get('node_id', '')
                snr = neighbor.get('snr')

                if node_id and neighbor_id:
                    # Check if reverse link exists
                    reverse_key = (neighbor_id, node_id)
                    forward_key = (node_id, neighbor_id)

                    bidirectional = reverse_key in seen_links
                    seen_links.add(forward_key)

                    self.add_link_with_quality(
                        from_id=node_id,
                        to_id=neighbor_id,
                        snr=snr,
                        bidirectional=bidirectional
                    )

    def set_coverage_radius(self, meters: int) -> None:
        """Set custom coverage radius in meters."""
        self._coverage_radius = meters

    def _placed(self) -> List[MapNode]:
        """The nodes that can be drawn."""
        return [n for n in self._nodes if on_earth(n.latitude, n.longitude)]

    def _output(self, output_path: Optional[str], name: str) -> Path:
        if output_path is not None:
            return Path(output_path)
        cache_dir = get_real_user_home() / ".cache" / "meshforge"
        cache_dir.mkdir(parents=True, exist_ok=True)
        return cache_dir / name

    def generate(self, output_path: str = None, show_coverage: bool = True,
                 show_links: bool = True) -> str:
        """
        Write the coverage map.

        Args:
            output_path: Output file path (default: ~/.cache/meshforge/coverage_map.html)
            show_coverage: Coverage circles are switched on when the map opens
            show_links: Links are switched on when the map opens

        Returns:
            Path to the HTML file
        """
        placed = self._placed()
        # for the links only: a node from a file may have no id, or share one
        where = {str(n.id): [n.latitude, n.longitude] for n in placed if n.id}
        online, offline, gateways = [], [], []
        for node in placed:
            # an offline gateway goes with the offline ones: on top, it hid live nodes
            group = offline if not node.is_online else gateways if node.is_gateway else online
            group.append({
                "kind": "dot", "at": [node.latitude, node.longitude], "color": self._color(node),
                "r": 8 if node.is_gateway and node.is_online else 6, "tip": str(node.name or node.id),
                "card": self._card(node),
            })
        coverage = [{
            "kind": "circle", "at": [n.latitude, n.longitude], "m": self._coverage_radius,
            "color": "purple" if n.is_gateway else "green", "weight": 1,
            "tip": f"Estimated coverage: ~{self._coverage_radius / 1000:.1f} km",
        } for n in placed if n.is_online]
        links = [{
            "kind": "line", "pts": [where[str(from_id)], where[str(to_id)]],
            "color": props.get("color", "blue"), "weight": props.get("weight", 2),
            "dash": props.get("dash_array"), "tip": props.get("label", ""),
        } for from_id, to_id, props in self._links if str(from_id) in where and str(to_id) in where]

        path = self._output(output_path, "coverage_map.html")
        path.write_text(leaflet_page(
            "MeshForge Coverage Map",
            # the last group is on top: a dot must win over its own circle
            [{"name": "Coverage Areas", "show": show_coverage, "shapes": coverage},
             {"name": "Links", "show": show_links, "shapes": links},
             {"name": "Offline Nodes", "show": True, "shapes": offline},
             {"name": "Online Nodes", "show": True, "shapes": online},
             {"name": "Gateways", "show": True, "shapes": gateways}],
            about=self._create_stats_html(len(placed))), encoding="utf-8")
        logger.info(f"Coverage map saved to: {path}")
        return str(path)

    @staticmethod
    def _color(node: MapNode) -> str:
        """The colours the box in the corner explains."""
        if not node.is_online:
            return "gray"
        return "purple" if node.is_gateway else "blue" if node.via_mqtt else "green"

    @staticmethod
    def _card(node: MapNode) -> Dict[str, Any]:
        """What a click on the node shows. Plain text: the page never reads it as HTML."""
        rows = [("Status", "Online" if node.is_online else "Offline"), ("ID", node.id),
                ("Network", str(node.network or "").upper()), ("Hardware", node.hardware),
                ("Role", node.role)]
        if _is_reading(node.snr):
            rows.append(("SNR", f"{node.snr:.1f} dB"))
        if _is_reading(node.rssi):
            rows.append(("RSSI", f"{node.rssi} dBm"))
        if node.battery is not None:
            rows.append(("Battery", battery_text(node.battery)))
        if _is_reading(node.altitude):
            rows.append(("Altitude", f"{node.altitude:.0f} m"))
        rows += [("Last seen", node.last_seen), ("Via", "MQTT" if node.via_mqtt else ""),
                 ("Position", f"{node.latitude:.6f}, {node.longitude:.6f}")]
        return {"title": str(node.name or "Unknown"), "face": str(node.id or ""),
                "rows": [(label, str(value)) for label, value in rows if value not in (None, "")]}

    def _create_stats_html(self, with_pos: int) -> str:
        """The box in the corner. Numbers and our own words only."""
        total = len(self._nodes)
        online = len([n for n in self._nodes if n.is_online])
        gateways = len([n for n in self._nodes if n.is_gateway])
        live_gateways = len([n for n in self._nodes if n.is_gateway and n.is_online])
        via_mqtt = len([n for n in self._nodes if n.via_mqtt])
        total_links = len(self._links)

        # Check if we have quality-colored links
        has_quality_links = any(props.get('snr') is not None for _, _, props in self._links)

        # Link quality legend (only if we have quality data)
        link_legend = ""
        if has_quality_links:
            link_legend = """
            <div style="margin-top: 8px; padding-top: 8px; border-top: 1px solid #ddd;">
                <div style="font-weight: bold; margin-bottom: 4px;">Link Quality (SNR)</div>
                <div><span style="color: #22c55e;">━</span> Excellent (&gt;10dB)</div>
                <div><span style="color: #84cc16;">━</span> Good (5-10dB)</div>
                <div><span style="color: #eab308;">━</span> Marginal (0-5dB)</div>
                <div><span style="color: #f97316;">━</span> Poor (-5-0dB)</div>
                <div><span style="color: #ef4444;">━</span> Bad (&lt;-5dB)</div>
                <div style="color: #888; font-size: 11px;">┄ = one-way link</div>
            </div>
            """

        return f"""
            <div style="font-weight: bold; margin-bottom: 5px;">MeshForge Network</div>
            <div>Total: {total} nodes</div>
            <div>Mapped: {with_pos}</div>
            <div style="color: green;">Online: {online}</div>
            <div style="color: gray;">Offline: {total - online}</div>
            <div style="color: purple;">Gateways: {gateways} ({live_gateways} online)</div>
            <div style="color: blue;">Via MQTT: {via_mqtt}</div>
            <div>Links: {total_links}</div>
            {link_legend}
            {self._unread_html()}
            <div style="font-size: 11px; color: #888; margin-top: 5px;">
                Generated: {datetime.now().strftime('%Y-%m-%d %H:%M')}
            </div>
        """

    def _unread_html(self) -> str:
        """A few nodes must not pass for all of them."""
        if not self.unread:
            return ""
        return ('<div style="margin-top: 8px; max-width: 240px; color: #a04000;">'
                "<b>Not everything was read when this was saved. Nodes may be missing.</b>"
                + "".join(f"<div>{html_escape(line)}</div>" for line in self.unread) + "</div>")

    def generate_heatmap(self, output_path: str = None, radius: int = 25) -> str:
        """
        Write a heatmap of node density. An offline node counts 0.3 of one online.

        Args:
            output_path: Output file path (default: ~/.cache/meshforge/coverage_heatmap.html)
            radius: Heatmap point radius

        Returns:
            Path to the HTML file
        """
        points = [[n.latitude, n.longitude, 1.0 if n.is_online else 0.3] for n in self._placed()]
        path = self._output(output_path, "coverage_heatmap.html")
        path.write_text(leaflet_page(
            "MeshForge Node Density", groups=[],
            about=f"<b>Node density</b><br>Mapped: {len(points)} of {len(self._nodes)} nodes"
                  + self._unread_html(),
            heat={"name": "Node density", "points": points, "radius": radius}), encoding="utf-8")
        logger.info(f"Heatmap saved to: {path}")
        return str(path)
