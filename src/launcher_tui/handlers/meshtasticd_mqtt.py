"""
Meshtasticd MQTT Device Handler — Configure radio MQTT uplink/downlink.

Converted from meshtasticd_config_mixin.py (lines 1681-2016) as part of
the mixin-to-registry migration (Batch 9).

Sub-handler registered in section "meshtasticd", dispatched from
MeshtasticdConfigHandler's unified meshtasticd menu.
"""

import logging
import subprocess

from handler_protocol import BaseHandler
from backend import ARGV_SECRET_POSTURE, blank_secret, clear_screen
from utils.radio_config_write import argv_runner, write_channel, write_prefs
from utils.secret_scrub import redact_password_lines
logger = logging.getLogger(__name__)

from utils.broker_profiles import get_active_profile as _get_active_profile


#: ONE number for the CLI's timeout= AND the timeout message it shows (hfm #5)
_CLI_TIMEOUT_S = 15


class MeshtasticdDeviceMQTTHandler(BaseHandler):
    """TUI handler for Meshtastic radio MQTT uplink/downlink configuration."""

    handler_id = "meshtasticd_device_mqtt"
    menu_section = "meshtasticd"

    def menu_items(self):
        return [
            ("mqtt", "MQTT Uplink/Downlink", None),
        ]

    def execute(self, action):
        if action == "mqtt":
            self._mqtt_device_config()

    def _mqtt_device_config(self):
        """Configure MQTT uplink/downlink for the Meshtastic radio."""
        while True:
            choices = [
                ("view", "View Current Settings"),
                ("enable", "Enable MQTT Uplink"),
                ("disable", "Disable MQTT"),
                ("broker", "Set Broker Address"),
                ("credentials", "Set Username/Password"),
                ("topic", "Set Root Topic"),
                ("encryption", "Encryption Key (PKC)"),
                ("uplink", "Configure Uplink Channels"),
                ("downlink", "Configure Downlink Channels"),
                ("back", "Back"),
            ]

            choice = self.ctx.dialog.menu(
                "MQTT Device Config",
                "Configure radio MQTT uplink/downlink:\n\n"
                "This sends mesh traffic to an MQTT broker.\n\n"
                + ARGV_SECRET_POSTURE,   # the one posture line (operator 11-24)
                choices
            )

            if choice is None or choice == "back":
                break

            dispatch = {
                "view": ("MQTT View Settings", self._mqtt_view_settings),
                "enable": ("Enable MQTT", lambda: self._mqtt_set_enabled(True)),
                "disable": ("Disable MQTT", lambda: self._mqtt_set_enabled(False)),
                "broker": ("Set MQTT Broker", self._mqtt_set_broker),
                "credentials": ("Set MQTT Credentials", self._mqtt_set_credentials),
                "topic": ("Set MQTT Topic", self._mqtt_set_topic),
                "encryption": ("Set MQTT Encryption", self._mqtt_set_encryption),
                "uplink": ("Configure Uplink", self._mqtt_configure_uplink),
                "downlink": ("Configure Downlink", self._mqtt_configure_downlink),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "MeshtasticdDeviceMQTTHandler._mqtt_device_config")

    def _mqtt_view_settings(self):
        """View current MQTT settings."""
        clear_screen()
        print("=== MQTT Settings ===\n")
        cli = self.ctx.get_meshtastic_cli()
        try:
            result = subprocess.run(
                [cli, '--host', 'localhost', '--get', 'mqtt'],
                capture_output=True, text=True, timeout=15
            )
            if result.returncode == 0:
                # --get mqtt prints the radio's stored password (review r1)
                print(redact_password_lines(result.stdout.strip()) or "(no output)")
            else:
                print("\nFailed to get MQTT settings.")
                print("Is meshtasticd running?")
                if result.stderr:
                    print(f"\n{result.stderr.strip()[:500]}")
        except FileNotFoundError:
            print("meshtastic CLI not found. Install via Radio Tools menu.")
        except subprocess.TimeoutExpired:
            print("\nCommand timed out.")
        except KeyboardInterrupt:
            print("\nAborted.")
        self.ctx.wait_for_enter()

    def _write_radio(self, heading: str, write, note=None):
        """Save to the radio, read it back, show which of the three it was.

        ``write``: runner -> RadioWrite. ``note``: called ONLY when the radio has
        the setting; returns a line to add (a refused value must not be saved
        for the replay after a restart)."""
        clear_screen()
        print(f"=== {heading} ===\n")
        print("Sending, then reading it back from the radio (up to about two minutes)...")
        try:
            result = write(argv_runner(
                [self.ctx.get_meshtastic_cli(), '--host', 'localhost'],
                timeout=_CLI_TIMEOUT_S))
        except FileNotFoundError:
            self.ctx.dialog.msgbox("Error", "meshtastic CLI not found, nothing was "
                                            "sent. Install it from Radio Tools.")
            return
        except KeyboardInterrupt:
            self.ctx.dialog.msgbox("Unknown", "Stopped before the radio was read back: "
                                              "the setting may or may not be there.")
            return
        except Exception as e:  # never str(e): it can carry the argv, a password in it
            logger.warning("radio config write failed: %s", type(e).__name__)
            self.ctx.dialog.msgbox("Unknown", f"Stopped by an error ({type(e).__name__}): "
                                              "the setting may or may not be there.")
            return
        text = result.text()
        if result.stored and note:
            text += "\n\n" + note()
        self.ctx.dialog.msgbox(result.title, text)

    @staticmethod
    def _keep_for_restart(name: str, value):
        """A ``note``: save one mqtt setting for the replay after a restart."""
        def note():
            from utils.device_config_store import save_device_setting
            if save_device_setting('mqtt', name, value):
                return "Saved for restart persistence."
            return ("WARNING: Failed to save for restart persistence. This setting "
                    "will be lost if meshtasticd comes back with its old settings.")
        return note

    def _mqtt_set_enabled(self, enabled: bool):
        """Enable or disable MQTT."""
        if not self.ctx.dialog.yesno(
            f"{'Enable' if enabled else 'Disable'} MQTT",
            f"{'Enable' if enabled else 'Disable'} MQTT uplink/downlink?\n\n"
            f"{'This will start sending mesh traffic to the MQTT broker.' if enabled else 'This will stop MQTT traffic.'}"
        ):
            return

        self._write_radio(
            f"{'Enabling' if enabled else 'Disabling'} MQTT",
            lambda run: write_prefs(run, [('mqtt.enabled', str(enabled).lower())]),
            note=self._keep_for_restart('enabled', enabled))

    def _mqtt_set_broker(self):
        """Set MQTT broker address."""
        default_broker = "mqtt.meshtastic.org"
        try:
            active = _get_active_profile()
            if active:
                default_broker = active.host
        except Exception:
            pass

        broker = self.ctx.dialog.inputbox(
            "MQTT Broker",
            "Enter MQTT broker address:\n\n"
            "Examples:\n"
            "  localhost (private broker on this machine)\n"
            "  192.168.1.100 (private broker on LAN)\n"
            "  mqtt.meshtastic.org (public)",
            init=default_broker
        )

        if not broker:
            return

        if not self.ctx.validate_hostname(broker):
            self.ctx.dialog.msgbox(
                "Invalid Host",
                f"'{broker}' is not a valid broker hostname or IP."
            )
            return

        broker = broker.strip()
        self._write_radio(
            "Setting MQTT Broker",
            lambda run: write_prefs(run, [('mqtt.address', broker)]),
            note=self._keep_for_restart('address', broker))

    def _mqtt_set_credentials(self):
        """Set MQTT username and password."""
        username = self.ctx.dialog.inputbox(
            "MQTT Username",
            "Enter MQTT username (blank for anonymous):",
            init=""
        )

        if username is None:
            return

        password = self.ctx.dialog.passwordbox(
            "MQTT Password",
            "Enter MQTT password (blank for none):",
        )

        if password is None:
            return
        password = blank_secret(password)   # blank/whitespace = none
        # The CLI takes the password in argv (no stdin form): SAID once, in this
        # menu's header (ARGV_SECRET_POSTURE, operator 11-24).

        prefs = [(f"mqtt.{k}", v) for k, v in
                 (("username", username), ("password", password)) if v]
        if not prefs:
            self.ctx.dialog.msgbox("MQTT Credentials",
                                   "Both were blank: nothing was sent to the radio.")
            return
        self._write_radio("Setting MQTT Credentials",
                          lambda run: write_prefs(run, prefs),
                          note=self._drop_saved_credentials)

    @staticmethod
    def _drop_saved_credentials() -> str:
        """MeshForge keeps NO copy (review r2, 11-24): the saved one was never
        re-applied after a restart (apply_saved_config replays only
        mqtt.enabled/address), a plaintext password stored for no consumer."""
        from utils.device_config_store import (
            DeviceConfigUnreadable, forget_device_settings)
        text = "MeshForge stores no copy."
        try:
            if forget_device_settings("mqtt", ["username", "password"]):
                text += "\n\nMeshForge removed the copy an older version had saved."
        except DeviceConfigUnreadable as e:
            # unknown contents are never "no copy" (r1)
            text += (f"\n\nWARNING: the saved-settings file could not be read ({e}); "
                     f"an older copy of the password may still be in it.")
        except OSError as e:
            text += (f"\n\nWARNING: an older saved copy could not be removed "
                     f"({type(e).__name__}).")
        return text

    def _mqtt_set_topic(self):
        """Set MQTT root topic.

        Pre-fills the radio's CURRENT root and writes only a confirmed change.
        It used to pre-fill "msh" and write on one Enter — turning a declared
        root like msh/US/HI into msh, i.e. manufacturing mqtt_root_drift
        (sandbox journey mqtt_root_one_enter, 2026-09-27).
        """
        from core.meshtastic_cli import get_cli
        current = get_cli().get_pref('mqtt.root')
        shown = current if current is not None else "UNKNOWN — could not read the radio"
        topic = self.ctx.dialog.inputbox(
            "MQTT Root Topic",
            "Enter MQTT root topic:\n\n"
            f"Current: {shown}\n"
            "Firmware default: msh\n"
            "Full topic pattern: {root}/{region}/2/e/{channel}/...\n\n"
            "The gateway's declared root lives in gateway.json\n"
            "(mqtt_bridge.root_topic) — they should match.",
            init=current or ""
        )

        if topic is None:
            return
        topic = topic.strip()
        if not topic or (current is not None and topic == current):
            self.ctx.dialog.msgbox("MQTT Root Topic",
                                   "No change — the MQTT root topic was not written.")
            return
        if not self.ctx.dialog.yesno(
                "Change MQTT Root",
                f"Change the radio's MQTT root topic?\n\n  {shown}  ->  {topic}",
                default_no=True):
            return

        self._write_radio(
            "Setting MQTT Topic",
            lambda run: write_prefs(run, [('mqtt.root', topic)]),
            note=self._keep_for_restart('root_topic', topic))

    def _mqtt_set_encryption(self):
        """Configure MQTT encryption key (Public Key Cryptography)."""
        self.ctx.dialog.msgbox(
            "MQTT Encryption",
            "MQTT Encryption Options:\n\n"
            "1. JSON mode (default): Messages sent as plaintext JSON\n"
            "2. PKC mode: Messages encrypted with channel key\n\n"
            "PKC mode requires:\n"
            "  - encryption_enabled = true\n"
            "  - A valid channel PSK\n\n"
            "Configure encryption via:\n"
            "  --set mqtt.encryption_enabled true\n"
            "  --set mqtt.json_enabled false"
        )

        choices = [
            ("json", "JSON Mode (plaintext, human-readable)"),
            ("encrypted", "Encrypted Mode (PKC, secure)"),
            ("back", "Back"),
        ]

        choice = self.ctx.dialog.menu(
            "MQTT Encryption Mode",
            "Select MQTT message format:",
            choices
        )

        if choice is None or choice == "back":
            return

        json_on = choice == "json"
        self._write_radio(
            "Setting JSON Mode" if json_on else "Setting Encrypted Mode",
            lambda run: write_prefs(run, [
                ('mqtt.json_enabled', str(json_on).lower()),
                ('mqtt.encryption_enabled', str(not json_on).lower())]))

    def _mqtt_configure_uplink(self):
        """Configure which channels uplink to MQTT."""
        self.ctx.dialog.msgbox(
            "MQTT Uplink",
            "MQTT Uplink sends local mesh messages to the broker.\n\n"
            "Per-channel uplink is configured via:\n"
            "  Channel Config > Edit Channel > Uplink Enabled\n\n"
            "Or via CLI:\n"
            "  meshtastic --ch-index 0 --ch-set uplink_enabled true"
        )

        if self.ctx.dialog.yesno(
            "Enable Primary Uplink",
            "Enable MQTT uplink on primary channel (index 0)?",
            default_no=True
        ):
            self._write_radio(
                "Enabling Uplink",
                lambda run: write_channel(run, 0, [('uplink_enabled', 'true')]))

    def _mqtt_configure_downlink(self):
        """Configure which channels downlink from MQTT."""
        self.ctx.dialog.msgbox(
            "MQTT Downlink",
            "MQTT Downlink receives broker messages to local mesh.\n\n"
            "Per-channel downlink is configured via:\n"
            "  Channel Config > Edit Channel > Downlink Enabled\n\n"
            "Or via CLI:\n"
            "  meshtastic --ch-index 0 --ch-set downlink_enabled true"
        )

        if self.ctx.dialog.yesno(
            "Enable Primary Downlink",
            "Enable MQTT downlink on primary channel (index 0)?",
            default_no=True
        ):
            self._write_radio(
                "Enabling Downlink",
                lambda run: write_channel(run, 0, [('downlink_enabled', 'true')]))
