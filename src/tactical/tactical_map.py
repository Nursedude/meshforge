"""
Tactical Map Module for MeshForge.

Writes a tactical map to one HTML file that works with no internet:
- Zone polygons and circles (from ZoneMarking messages)
- Tactical markers (incident, hazard, checkpoint, rally point, etc.)
- Check-in positions with status indicators

Export formats:
- KML/KMZ for Google Earth and ATAK
- Cursor-on-Target (CoT) XML for the TAK ecosystem

No extra dependencies: the map page is utils/saved_page.py, KML/CoT is
xml.etree.ElementTree.

Usage:
    from tactical.tactical_map import (
        generate_tactical_map, export_kml, export_cot_xml,
    )

    zones = timeline.get_active_zones()
    checkins = timeline.get_recent_checkins(minutes=60)
    generate_tactical_map(zones, checkins, [], Path("tactical_map.html"))
    export_kml(zones, [], Path("tactical.kml"))
"""

import logging
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional

from utils.saved_page import leaflet_page, on_earth

from tactical.models import CheckIn, ZoneMarking

logger = logging.getLogger(__name__)


class TacticalMarkerType(Enum):
    """Tactical marker types with display properties."""
    INCIDENT = "incident"
    RESOURCE = "resource"
    HAZARD = "hazard"
    CHECKPOINT = "checkpoint"
    RALLY_POINT = "rally"
    STAGING = "staging"
    COMMAND_POST = "command"


# Zone type colors for map display
_ZONE_COLORS: Dict[str, str] = {
    'hazard': '#FF0000',        # Red
    'exclusion': '#FF4500',     # Orange-red
    'operations': '#0000FF',    # Blue
    'staging': '#00FF00',       # Green
    'safe': '#00AA00',          # Dark green
    '': '#808080',              # Gray (default)
}

# Marker colors
_MARKER_COLORS: Dict[str, str] = {
    'incident': 'red',
    'resource': 'green',
    'hazard': 'orange',
    'checkpoint': 'blue',
    'rally': 'purple',
    'staging': 'darkgreen',
    'command': 'darkblue',
}

# Check-in status colors
_CHECKIN_COLORS: Dict[str, str] = {
    'ok': 'green',
    'needs_help': 'orange',
    'injured': 'red',
    'evacuating': 'darkred',
}


def _zone_shape(zone: ZoneMarking) -> Dict[str, Any]:
    """A polygon, a circle, or a dot for a zone with no size."""
    color = _ZONE_COLORS.get(zone.zone_type, _ZONE_COLORS[''])
    tip = f"{zone.name} ({zone.zone_type})" if zone.name else zone.zone_type or "Zone"
    if zone.is_polygon():
        return {"kind": "area", "pts": [[lat, lon] for lat, lon in zone.vertices],
                "color": color, "fill": 0.2, "tip": tip}
    at = [zone.center_lat, zone.center_lon]
    if zone.is_circle():
        return {"kind": "circle", "at": at, "m": zone.radius_m, "color": color,
                "fill": 0.15, "tip": tip}
    return {"kind": "dot", "at": at, "color": color, "tip": tip}


def generate_tactical_map(
    zones: List[ZoneMarking],
    checkins: List[CheckIn],
    markers: List[Dict[str, Any]],
    output_path: Path,
    zoom: int = 13,
) -> Path:
    """Write a tactical map to one HTML file. It opens showing everything on it.

    Args:
        zones: Zone markings to overlay.
        checkins: Check-in positions to display (those with a position).
        markers: Additional markers: dicts with 'lat', 'lon', 'type', 'name'.
        output_path: Path to write HTML file.
        zoom: The closest zoom the map opens at.

    Returns:
        Path to the generated HTML file.
    """
    drawn_zones = [_zone_shape(z) for z in zones if all(
        on_earth(lat, lon) for lat, lon in
        (z.vertices if z.is_polygon() else [(z.center_lat, z.center_lon)]))]
    drawn_markers = [
        {"kind": "dot", "at": [m['lat'], m['lon']], "r": 8,
         "color": _MARKER_COLORS.get(m.get('type', ''), 'gray'),
         "tip": str(m.get('name') or m.get('type') or 'Marker')}
        for m in markers if on_earth(m.get('lat'), m.get('lon'))]
    drawn_checkins = [
        {"kind": "dot", "at": [c.latitude, c.longitude], "r": 8,
         "color": _CHECKIN_COLORS.get(c.status, 'gray'),
         "tip": f"{c.callsign} [{c.status}] ({c.personnel_count} personnel)"}
        for c in checkins if on_earth(c.latitude, c.longitude)]
    given = len(zones) + len(markers) + len(checkins)
    drawn = len(drawn_zones) + len(drawn_markers) + len(drawn_checkins)
    about = (f"<b>Tactical map</b><br>Zones: {len(drawn_zones)}<br>"
             f"Check-ins: {len(drawn_checkins)}<br>Markers: {len(drawn_markers)}")
    if drawn < given:
        about += f"<br>Not drawn, no position: {given - drawn}"

    Path(output_path).write_text(leaflet_page(
        "Tactical Map",
        [{"name": "Zones", "show": True, "shapes": drawn_zones},
         {"name": "Markers", "show": True, "shapes": drawn_markers},
         {"name": "Check-ins", "show": True, "shapes": drawn_checkins}],
        about=about, zoom=zoom), encoding="utf-8")
    logger.info(f"Tactical map saved to {output_path}")
    return output_path


# ============================================================================
# KML Export
# ============================================================================


def export_kml(
    zones: List[ZoneMarking],
    markers: List[Dict[str, Any]],
    output_path: Path,
    document_name: str = "MeshForge Tactical",
) -> Path:
    """Export tactical data as KML for Google Earth / ATAK.

    Args:
        zones: Zone markings.
        markers: Tactical markers.
        output_path: Path to write KML file.
        document_name: KML document name.

    Returns:
        Path to the generated KML file.
    """
    kml = ET.Element('kml', xmlns='http://www.opengis.net/kml/2.2')
    doc = ET.SubElement(kml, 'Document')
    ET.SubElement(doc, 'name').text = document_name

    # Add zone styles
    for zone_type, color in _ZONE_COLORS.items():
        if not zone_type:
            continue
        style = ET.SubElement(doc, 'Style', id=f'zone_{zone_type}')
        line_style = ET.SubElement(style, 'LineStyle')
        ET.SubElement(line_style, 'color').text = _hex_to_kml_color(color, alpha='ff')
        ET.SubElement(line_style, 'width').text = '2'
        poly_style = ET.SubElement(style, 'PolyStyle')
        ET.SubElement(poly_style, 'color').text = _hex_to_kml_color(color, alpha='40')

    # Add zones
    if zones:
        zones_folder = ET.SubElement(doc, 'Folder')
        ET.SubElement(zones_folder, 'name').text = 'Zones'

        for zone in zones:
            placemark = ET.SubElement(zones_folder, 'Placemark')
            ET.SubElement(placemark, 'name').text = zone.name or zone.zone_type

            style_url = f'#zone_{zone.zone_type}' if zone.zone_type else '#zone_'
            ET.SubElement(placemark, 'styleUrl').text = style_url

            if zone.is_polygon() and zone.vertices:
                polygon = ET.SubElement(placemark, 'Polygon')
                outer = ET.SubElement(polygon, 'outerBoundaryIs')
                ring = ET.SubElement(outer, 'LinearRing')
                coords = ' '.join(
                    f'{lon},{lat},0' for lat, lon in zone.vertices
                )
                # Close the polygon
                if zone.vertices:
                    first = zone.vertices[0]
                    coords += f' {first[1]},{first[0]},0'
                ET.SubElement(ring, 'coordinates').text = coords
            else:
                # Point marker for circles (KML doesn't natively support circles)
                point = ET.SubElement(placemark, 'Point')
                ET.SubElement(point, 'coordinates').text = (
                    f'{zone.center_lon},{zone.center_lat},0'
                )
                if zone.radius_m > 0:
                    desc = f"Circle radius: {zone.radius_m:.0f}m"
                    ET.SubElement(placemark, 'description').text = desc

    # Add markers
    if markers:
        markers_folder = ET.SubElement(doc, 'Folder')
        ET.SubElement(markers_folder, 'name').text = 'Markers'

        for marker in markers:
            placemark = ET.SubElement(markers_folder, 'Placemark')
            ET.SubElement(placemark, 'name').text = marker.get('name', '')
            point = ET.SubElement(placemark, 'Point')
            ET.SubElement(point, 'coordinates').text = (
                f"{marker.get('lon', 0)},{marker.get('lat', 0)},0"
            )

    # Write file
    tree = ET.ElementTree(kml)
    ET.indent(tree, space='  ')
    tree.write(str(output_path), xml_declaration=True, encoding='UTF-8')

    logger.info(f"KML exported to {output_path}")
    return output_path


# ============================================================================
# Cursor-on-Target (CoT) XML Export
# ============================================================================


def export_cot_xml(
    checkins: List[CheckIn],
    output_path: Path,
) -> Path:
    """Export check-ins as Cursor-on-Target (CoT) XML for the TAK ecosystem.

    CoT is the standard data format for ATAK (Android Team Awareness Kit),
    WinTAK, and other TAK applications.

    Args:
        checkins: List of CheckIn objects with position data.
        output_path: Path to write CoT XML file.

    Returns:
        Path to the generated XML file.
    """
    root = ET.Element('events')

    now = datetime.now(timezone.utc)
    stale = now.replace(hour=now.hour + 1) if now.hour < 23 else now

    for checkin in checkins:
        if checkin.latitude is None or checkin.longitude is None:
            continue

        event_uid = f"meshforge-{uuid.uuid4().hex[:12]}"

        # CoT event element
        event = ET.SubElement(root, 'event')
        event.set('version', '2.0')
        event.set('uid', event_uid)
        event.set('type', _checkin_status_to_cot_type(checkin.status))
        event.set('how', 'm-g')  # machine-generated
        event.set('time', now.strftime('%Y-%m-%dT%H:%M:%SZ'))
        event.set('start', now.strftime('%Y-%m-%dT%H:%M:%SZ'))
        event.set('stale', stale.strftime('%Y-%m-%dT%H:%M:%SZ'))

        # Point element
        point = ET.SubElement(event, 'point')
        point.set('lat', str(checkin.latitude))
        point.set('lon', str(checkin.longitude))
        point.set('hae', str(checkin.altitude or 0))
        point.set('ce', '9999999')  # Circular error (unknown)
        point.set('le', '9999999')  # Linear error (unknown)

        # Detail element
        detail = ET.SubElement(event, 'detail')

        # Contact info
        contact = ET.SubElement(detail, 'contact')
        contact.set('callsign', checkin.callsign or 'Unknown')

        # Remarks
        remarks = ET.SubElement(detail, 'remarks')
        remarks.text = (
            f"Status: {checkin.status}, "
            f"Personnel: {checkin.personnel_count}"
        )
        if checkin.notes:
            remarks.text += f", Notes: {checkin.notes}"

    # Write file
    tree = ET.ElementTree(root)
    ET.indent(tree, space='  ')
    tree.write(str(output_path), xml_declaration=True, encoding='UTF-8')

    logger.info(f"CoT XML exported to {output_path} ({len(checkins)} check-ins)")
    return output_path


# ============================================================================
# Helpers
# ============================================================================


def _collect_points(
    zones: List[ZoneMarking],
    checkins: List[CheckIn],
    markers: List[Dict[str, Any]],
) -> List[tuple]:
    """Collect all lat/lon points from zones, checkins, and markers."""
    points = []

    for zone in zones:
        if zone.center_lat and zone.center_lon:
            points.append((zone.center_lat, zone.center_lon))
        for lat, lon in zone.vertices:
            points.append((lat, lon))

    for checkin in checkins:
        if checkin.latitude is not None and checkin.longitude is not None:
            points.append((checkin.latitude, checkin.longitude))

    for marker in markers:
        lat = marker.get('lat')
        lon = marker.get('lon')
        if lat is not None and lon is not None:
            points.append((lat, lon))

    return points


def _hex_to_kml_color(hex_color: str, alpha: str = 'ff') -> str:
    """Convert hex color (#RRGGBB) to KML color (aaBBGGRR)."""
    hex_color = hex_color.lstrip('#')
    if len(hex_color) != 6:
        return f'{alpha}808080'  # Default gray
    r, g, b = hex_color[0:2], hex_color[2:4], hex_color[4:6]
    return f'{alpha}{b}{g}{r}'


def _checkin_status_to_cot_type(status: str) -> str:
    """Map check-in status to CoT type string.

    CoT types follow the 2525B/C MILSTD symbology hierarchy.
    """
    mapping = {
        'ok': 'a-f-G-U-C',           # Friendly ground unit combat
        'needs_help': 'a-f-G-U-C',   # Friendly ground (flagged in remarks)
        'injured': 'a-f-G-U-H',      # Friendly ground unit medical
        'evacuating': 'a-f-G-U-H',   # Friendly ground unit medical
    }
    return mapping.get(status, 'a-f-G-U-C')
