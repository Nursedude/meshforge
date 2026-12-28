"""
Propagation Handler — Space weather, HF band conditions, DX spots, ionosonde.

Converted from propagation_mixin.py as part of the mixin-to-registry migration.
"""

import re

from commands import propagation
from commands.propagation import DataSource
from handler_protocol import BaseHandler

# Has a digit, ends in a letter, optional prefix and suffixes: VE3/K1ABC, K1ABC-2,
# and special event calls such as GB100RSGB.
_CALLSIGN = re.compile(
    r"(?:[A-Z0-9]{1,4}/)?[A-Z0-9]{1,3}[0-9][A-Z0-9]{0,6}[A-Z](?:[/-][A-Z0-9]{1,4}){0,2}")


class PropagationHandler(BaseHandler):
    """TUI handler for space weather & HF propagation tools."""

    handler_id = "propagation"
    menu_section = "rf_sdr"

    def menu_items(self):
        return [
            ("weather", "Space Weather       Propagation & HF bands", None),
        ]

    def execute(self, action):
        if action == "weather":
            self._propagation_menu()

    def _propagation_menu(self):
        """Space Weather & Propagation submenu."""
        while True:
            choices = [
                ("summary", "Propagation Summary   Quick overview"),
                ("weather", "Space Weather         SFI, Kp, A-index"),
                ("bands", "Band Conditions       HF band assessment"),
                ("alerts", "NOAA Alerts           Latest messages issued"),
                ("dx", "DX Spots              Reverse Beacon Network"),
                ("ionosonde", "Ionosonde Data        foF2 & MUF"),
                ("sources", "Configure Sources     Data source setup"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "Space Weather & Propagation",
                "HF propagation and space weather tools:",
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "summary": ("Propagation Summary", self._show_propagation_summary),
                "weather": ("Space Weather", self._show_space_weather),
                "bands": ("Band Conditions", self._show_band_conditions),
                "alerts": ("NOAA Alerts", self._show_noaa_alerts),
                "dx": ("DX Spots", self._show_dx_spots),
                "ionosonde": ("Ionosonde Data", self._show_ionosonde),
                "sources": ("Configure Sources", self._configure_prop_sources),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "PropagationHandler._propagation_menu")

    def _show_propagation_summary(self):
        result = propagation.get_propagation_summary()
        if not result.success:
            self.ctx.dialog.msgbox("Error", result.message)
            return
        d = result.data
        lines = [
            result.message, "",
            f"Overall:      {d.get('overall', 'Unknown')}",
            f"Solar Flux:   {_sfu(d.get('solar_flux'))}",
            f"K-index:      {_or_unavailable(d.get('k_index'))}",
            f"A-index:      {_or_unavailable(d.get('a_index'))}",
            f"Geomag:       {_or_unavailable(d.get('geomag_storm'))}",
            "", f"Source: {d.get('source', 'NOAA SWPC')}",
        ]
        self.ctx.dialog.msgbox("Propagation Summary", "\n".join(lines))

    def _show_space_weather(self):
        result = propagation.get_space_weather()
        if not result.success:
            self.ctx.dialog.msgbox("Error", result.message)
            return
        d = result.data
        lines = [
            "Current Space Weather Conditions", "=" * 40, "",
            f"Solar Flux Index (SFI):  {_sfu(d.get('solar_flux'))}",
            f"  measured:              {noaa_time(d.get('solar_flux_time'))}",
            f"Sunspot Number (SESC):   {_or_unavailable(d.get('sunspot_number'))}",
            f"K-index (Kp):            {_or_unavailable(d.get('k_index'))}",
            f"  measured:              {noaa_time(d.get('k_index_time'))}",
            f"A-index:                 {_or_unavailable(d.get('a_index'))}",
            f"X-ray Flux:              {_or_unavailable(d.get('xray_flux'))}",
            f"Geomagnetic Storm:       {_or_unavailable(d.get('geomag_storm'))}",
        ]
        updated = d.get('updated')
        if updated:
            # This is when WE fetched, not when NOAA measured.
            lines.extend(["", f"Fetched: {str(updated)[:19].replace('T', ' ')} (this box's clock)"])
        lines.extend(["", f"Source: {d.get('source', 'NOAA SWPC')}"])
        self.ctx.dialog.msgbox("Space Weather", "\n".join(lines))

    def _show_band_conditions(self):
        result = propagation.get_band_conditions()
        if not result.success:
            self.ctx.dialog.msgbox("Error", result.message)
            return
        d = result.data
        bands = d.get('bands', {})
        lines = [
            f"Overall: {d.get('overall', 'Unknown')}",
            f"SFI={_or_unavailable(d.get('solar_flux'))}  Kp={_or_unavailable(d.get('k_index'))}  A={_or_unavailable(d.get('a_index'))}",
            "", "Band        Condition", "-" * 30,
        ]
        band_order = ['10m', '12m', '15m', '17m', '20m', '30m', '40m', '60m', '80m', '160m']
        for band in band_order:
            if band in bands:
                lines.append(f"{band:<12}{bands[band]}")
        for band, cond in sorted(bands.items()):
            if band not in band_order:
                lines.append(f"{band:<12}{cond}")
        lines.extend(["", f"Source: {d.get('source', 'NOAA SWPC')}"])
        self.ctx.dialog.msgbox("HF Band Conditions", "\n".join(lines))

    def _show_noaa_alerts(self):
        result = propagation.get_alerts()
        if not result.success:
            self.ctx.dialog.msgbox("Error", result.message)
            return
        d = result.data
        alerts = d.get('alerts', [])
        if not alerts:
            self.ctx.dialog.msgbox("NOAA Alerts", "NOAA lists no space weather messages.")
            return
        lines = [f"The latest {d.get('count', 0)} messages NOAA issued, newest first.",
                 "Older ones may be over: read the times in each message.", ""]
        for i, alert in enumerate(alerts, 1):
            msg = (alert.get('message') or '(no text)').replace('\r', '').strip()
            issued = alert.get('issue_datetime', '')
            if len(msg) > 500:
                msg = msg[:500] + "..."
            lines.append(f"--- {i}. issued {noaa_time(issued)} ---")
            lines.append(msg)
            lines.append("")
        self.ctx.dialog.textbox("NOAA Space Weather Messages", "\n".join(lines), width=76)

    def _show_dx_spots(self):
        typed = self.ctx.dialog.inputbox(
            "DX Spots",
            "Stations heard right now by the Reverse Beacon Network\n"
            "(automatic receivers, CW and RTTY).\n\n"
            "Your callsign is sent to that server as the login:", "")
        typed = (typed or "").strip()
        if not typed:
            return
        callsign = typed.upper()
        if not typed.isascii() or callsign == "N0CALL" or not _CALLSIGN.fullmatch(callsign):
            self.ctx.dialog.msgbox("DX Spots", "That is not a callsign. Nothing was sent.")
            return
        result = propagation.get_dx_spots_telnet(callsign=callsign)
        if not result.success:
            self.ctx.dialog.msgbox("DX Spots", result.message)
            return
        d = result.data
        spots = d.get('spots', [])
        lines = [
            f"{d.get('count', 0)} spots from {d.get('server', 'DX Cluster')}", "",
            f"{'Freq':>10}  {'DX Call':<12} {'Spotter':<12} {'Comment'}", "-" * 60,
        ]
        for spot in spots:
            line = f"{spot.get('frequency', ''):>10}  {spot.get('dx_call', ''):<12} {spot.get('spotter', ''):<12} {spot.get('comment', '')}"
            time_z = spot.get('time', '')
            if time_z:
                line += f" {time_z}"
            lines.append(line)
        self.ctx.dialog.textbox("DX Spots", "\n".join(lines), width=76)

    def _show_ionosonde(self):
        result = propagation.get_ionosonde_data()
        if not result.success:
            self.ctx.dialog.msgbox("Error", result.message)
            return
        d = result.data
        lines = [result.message, "",
                 f"{'Station':<26} {'foF2':>6} {'MUF':>6}  {'Heard':>10}", "-" * 52]
        for stn in d.get('stations', []):
            fof2 = f"{stn['fof2']:.1f}" if stn.get('fof2') else "--"
            muf = f"{stn['muf']:.1f}" if stn.get('muf') else "--"
            lines.append(f"{(stn.get('name') or '?')[:26]:<26} {fof2:>6} {muf:>6}  {stn['age_min']:>3} min ago")
        lines.extend(["", "MHz. MUF is for a 3000 km path near that station.",
                      f"Source: {d.get('source', 'prop.kc2g.com')}"])
        self.ctx.dialog.textbox("Ionosonde Data", "\n".join(lines), width=76)

    def _configure_prop_sources(self):
        while True:
            src_result = propagation.get_sources()
            sources = src_result.data.get('sources', {}) if src_result.success else {}
            noaa_status = "ON (always)"
            ohc = sources.get('openhamclock', {})
            ohc_status = "ON" if ohc.get('enabled') else "OFF"
            hc = sources.get('hamclock', {})
            hc_status = "ON" if hc.get('enabled') else "OFF"
            pskr = sources.get('pskreporter', {})
            pskr_status = "ON" if pskr.get('enabled') else "OFF"
            choices = [
                ("noaa", f"NOAA SWPC           {noaa_status}"),
                ("ohc", f"OpenHamClock        {ohc_status}"),
                ("hc", f"HamClock (legacy)   {hc_status}"),
                ("pskr", f"PSK Reporter        {pskr_status}"),
                ("test", "Test Connectivity    Check all sources"),
                ("back", "Back"),
            ]
            choice = self.ctx.dialog.menu("Propagation Sources", "Configure data sources (NOAA is always primary):", choices)
            if choice is None or choice == "back":
                break
            if choice == "noaa":
                self.ctx.dialog.msgbox("NOAA SWPC", "NOAA Space Weather Prediction Center is the primary\ndata source and is always enabled.\n\nNo configuration needed — uses public API.")
            elif choice == "ohc":
                self._toggle_rest_source(DataSource.OPENHAMCLOCK, "OpenHamClock", 3000)
            elif choice == "hc":
                self._toggle_rest_source(DataSource.HAMCLOCK, "HamClock", 8080)
            elif choice == "pskr":
                self._toggle_psk_reporter()
            elif choice == "test":
                self._test_prop_sources()

    def _toggle_rest_source(self, source, name, default_port):
        src_result = propagation.get_sources()
        sources = src_result.data.get('sources', {}) if src_result.success else {}
        current = sources.get(source.value, {})
        is_enabled = current.get('enabled', False)
        if is_enabled:
            # configure_source returns ok even when the disk write fails — the
            # truth is in data['persisted'], so reflect it (#74-#77).
            result = propagation.configure_source(source, enabled=False)
            persisted = bool(result.data.get('persisted', True)) if result and result.data else True
            self.ctx.dialog.msgbox(
                name,
                f"{name} disabled." if persisted else
                f"{name} disabled for this session, but the change could NOT "
                "be saved to disk."
            )
        else:
            host = self.ctx.dialog.inputbox(name, f"{name} host:", current.get('host', 'localhost'))
            if host is None:
                return
            if not self.ctx.validate_hostname(host):
                self.ctx.dialog.msgbox(
                    "Invalid Host",
                    f"'{host}' is not a valid hostname or IP."
                )
                return
            port = self.ctx.dialog.inputbox(name, f"{name} port:", str(current.get('port', default_port)))
            if port is None:
                return
            try:
                result = propagation.configure_source(source, host=host, port=int(port), enabled=True)
                persisted = bool(result.data.get('persisted', True)) if result.data else True
                msg = result.message
                if not persisted:
                    msg += "\n\nWARNING: change NOT saved to disk — it will be lost on restart."
                self.ctx.dialog.msgbox(name, msg)
            except ValueError:
                self.ctx.dialog.msgbox("Error", "Invalid port number.")

    def _toggle_psk_reporter(self):
        src_result = propagation.get_sources()
        sources = src_result.data.get('sources', {}) if src_result.success else {}
        current = sources.get('pskreporter', {})
        is_enabled = current.get('enabled', False)
        if is_enabled:
            propagation.configure_source(DataSource.PSKREPORTER, enabled=False)
            self.ctx.dialog.msgbox("PSK Reporter", "PSK Reporter disabled.")
        else:
            callsign = self.ctx.dialog.inputbox("PSK Reporter", "Your callsign (optional filter):", "")
            if callsign is None:
                return
            result = propagation.configure_source(DataSource.PSKREPORTER, enabled=True, callsign=callsign)
            self.ctx.dialog.msgbox("PSK Reporter", result.message)

    def _test_prop_sources(self):
        lines = ["Testing data sources...", ""]
        for source, name in [
            (DataSource.NOAA, "NOAA SWPC"),
            (DataSource.OPENHAMCLOCK, "OpenHamClock"),
            (DataSource.HAMCLOCK, "HamClock"),
            (DataSource.PSKREPORTER, "PSK Reporter"),
        ]:
            result = propagation.check_source(source)
            status = "OK" if result.success else "FAIL"
            lines.append(f"  {name:<20} [{status}] {result.message}")
        self.ctx.dialog.msgbox("Source Connectivity", "\n".join(lines))


def _or_unavailable(value):
    """A key present with None rendered as the word "None" on screen (sunspot,
    until 2026-09-25). Absent or None both read "unavailable"."""
    return "unavailable" if value is None else value


def noaa_time(value):
    """NOAA's own time stamp, to the minute; they are all UTC."""
    return f"{str(value)[:16].replace('T', ' ')} UTC" if value else "time unknown"


def _sfu(value):
    return "unavailable" if value is None else f"{value} SFU"
