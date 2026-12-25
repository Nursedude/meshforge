"""
Broker Handler — MQTT broker profile management for the TUI.

Converted from broker_mixin.py as part of the mixin-to-registry migration.
Provides broker profiles (private/public/custom), mosquitto service management,
radio MQTT setup, and connection testing.

Applies profiles through the MQTT edit lease (handlers._mqtt_config_form) for cross-handler
config access.
"""

import logging
import os
import subprocess
from backend import ARGV_SECRET_POSTURE, blank_secret

from dataclasses import replace as replace_profile
from typing import Optional

from handler_protocol import BaseHandler
from utils.secret_scrub import scrub_secret
from utils.safe_import import safe_import

logger = logging.getLogger(__name__)

# Import broker profiles
(BrokerProfile, BrokerType, create_private_profile, create_public_profile,
 create_custom_profile, load_profiles, save_profiles, set_active_profile,
 get_active_profile, create_default_profiles, generate_mosquitto_conf,
 generate_mosquitto_acl, install_mosquitto_config, check_mosquitto_installed,
 check_mosquitto_running, restart_mosquitto, enable_mosquitto_at_boot,
 get_meshtastic_mqtt_setup_commands, profile_store_status,
 reset_unreadable_profile_store, DEFAULTS_WRITE_FAILED,
 _HAS_BROKER_PROFILES) = safe_import(
    'utils.broker_profiles',
    'BrokerProfile', 'BrokerType', 'create_private_profile', 'create_public_profile',
    'create_custom_profile', 'load_profiles', 'save_profiles', 'set_active_profile',
    'get_active_profile', 'create_default_profiles', 'generate_mosquitto_conf',
    'generate_mosquitto_acl', 'install_mosquitto_config', 'check_mosquitto_installed',
    'check_mosquitto_running', 'restart_mosquitto', 'enable_mosquitto_at_boot',
    'get_meshtastic_mqtt_setup_commands', 'profile_store_status',
    'reset_unreadable_profile_store', 'DEFAULTS_WRITE_FAILED',
)

#: ONE number each for a child's timeout= AND the timeout message it shows (hfm #5)
_MOSQ_PUB_TIMEOUT_S = 10
_APPLY_CLI_TIMEOUT_S = 60


class BrokerHandler(BaseHandler):
    """TUI handler for MQTT broker profile management."""

    handler_id = "broker"
    menu_section = "mesh_networks"

    def menu_items(self):
        return [
            ("broker-menu", "Broker Manager      MQTT broker setup", None),
        ]

    def execute(self, action):
        if action == "broker-menu":
            self._broker_menu()

    def _broker_menu(self):
        """MQTT Broker management menu."""
        if not _HAS_BROKER_PROFILES:
            self.ctx.dialog.msgbox(
                "Module Unavailable",
                "Broker profiles module not found.\n\n"
                "Ensure utils/broker_profiles.py exists."
            )
            return

        while True:
            store = profile_store_status()
            # r10 (r9 F1/F2, V13): opening a screen WRITES NOTHING — the
            # defaults are an explicit item below, never an auto-write
            profiles = load_profiles()
            active = get_active_profile(profiles)
            if active:
                active_name = active.display_name[:20]
            elif store.active and store.active in store.skipped:
                active_name = f"⚠ {store.active[:12]} (did not load)"   # r9 #5
            else:
                active_name = "None"

            installed, _ = check_mosquitto_installed()
            running, _ = check_mosquitto_running()

            mosquitto_status = "Not installed"
            if installed and running:
                mosquitto_status = "Running"
            elif installed:
                mosquitto_status = "Installed (stopped)"

            choices = [
                ("profiles", f"Broker Profiles     Active: {active_name}"),
                ("private", "Setup Private Broker  MeshForge mosquitto"),
                ("public", "Use Public Broker     mqtt.meshtastic.org"),
                ("custom", "Add Custom Broker     Your own server"),
                ("mosquitto", f"Mosquitto Service    {mosquitto_status}"),
                ("radio", "Radio MQTT Setup      Configure device uplink"),
            ]
            header = ("Manage MQTT broker for Meshtastic <-> RNS bridging.\n\n"
                      "A private broker enables MeshForge as the central\n"
                      "message hub between mesh networks.")
            # F8 v2 r7/r8: the store's real state, never an empty list that
            # reads as "no profiles"; Reset ONLY for unreadable (r8 F6)
            if store.state == "unreadable":
                choices.insert(0, ("reset", "Reset Profile Store  UNREADABLE — keeps a backup"))
            if self._store_is_empty(store, profiles):
                choices.insert(0, self._DEFAULTS_ITEM)
            note = self._store_note(store, profiles)
            if note:
                header = note + "\n\n" + header
            choices.append(("back", "Back"))

            header += "\n\n" + ARGV_SECRET_POSTURE   # the one posture line (operator 11-24)
            choice = self.ctx.dialog.menu("MQTT Broker Manager", header, choices)

            if choice is None or choice == "back":
                break

            dispatch = {
                "reset": ("Reset Profile Store", self._reset_profile_store),
                "defaults": ("Create Default Profiles", self._create_default_profiles),
                "profiles": ("Broker Profiles", self._broker_profiles_menu),
                "private": ("Private Broker Setup", self._setup_private_broker),
                "public": ("Public Broker Setup", self._setup_public_broker),
                "custom": ("Custom Broker Setup", self._setup_custom_broker),
                "mosquitto": ("Mosquitto Service", self._mosquitto_service_menu),
                "radio": ("Radio MQTT Setup", self._radio_mqtt_setup),
            }
            entry = dispatch.get(choice)
            if entry:
                self.ctx.safe_call(*entry)
            else:
                self.ctx.notify_unwired(choice, "BrokerHandler._broker_menu")

    _DEFAULTS_ITEM = ("defaults", "Create Default Profiles  private + public — asks first")

    @staticmethod
    def _store_is_empty(store, profiles) -> bool:
        """A readable store with no profiles at all (loaded or not)."""
        return store.state in ("absent", "ok") and not profiles and not store.skipped

    def _create_default_profiles(self):
        """Write the two defaults on an explicit Yes (r10; Esc/No = nothing, Q5)."""
        if self.ctx.dialog.yesno(
                "Create Default Profiles?",
                "Adds two broker profiles to the store:\n\n"
                "  meshforge_private  PRIVATE  localhost:1883\n"
                "      user meshforge — a NEW random password is generated\n"
                "      and saved (file mode 600)\n"
                "  meshtastic_public  PUBLIC   mqtt.meshtastic.org\n"
                "      the public read-only credentials\n\n"
                "Neither is made active. Nothing is written if you say No.") is not True:
            return
        ok, why = create_default_profiles()
        # r10b F1: over a READABLE store a refusal wrote nothing and the
        # write-failure text would be false — only a real write failure (or
        # an unreadable/denied store, whose text names the remedy) adds it
        state = profile_store_status().state
        refused_unwritten = (not ok and state in ("absent", "ok")
                             and why != DEFAULTS_WRITE_FAILED)
        self.ctx.report_action(
            ok,
            "Defaults Created",
            "Saved: meshforge_private, meshtastic_public.\n"
            "Broker Profiles → select one → Set as Active Profile.",
            "Create Failed",
            # r10b F1: a refusal that wrote nothing never adds write-failure text
            f"Default profiles NOT created — {why}." if refused_unwritten
            else f"Default profiles NOT created — {why}.\n\n" + self._save_failed_text(),
        )

    def _store_note(self, store, profiles, screen: str = "manager") -> str:
        """One warning line for the store's real state ('' when healthy).
        Every screen that lists profiles shows it (r7, r8 F5/F6/F11)."""
        if store.state == "unreadable":
            return (f"⚠ PROFILE STORE UNREADABLE — {store.detail}\n"
                    "Saves are refused so nothing is overwritten.")
        if store.state == "denied":
            return (f"⚠ PROFILE STORE NOT ACCESSIBLE — {store.detail}\n"
                    "Saves are refused; the file is NOT reset (it may be fine).\n"
                    "Open Broker Manager once in Admin mode (sudo) — it hands "  # in-domain-ok: privilege separation — a root-owned store needs root to chown; the Admin-mode TUI does it on open (in_domain_principle.md)
                    "the file back to your user.")
        if not profiles and not store.skipped:
            # r10 (r9 F1): nothing auto-writes any more, so empty is a fact
            # to state, not a failure to infer
            if screen == "profiles":   # r10b F3: name only what THIS screen offers
                return ("No broker profiles saved yet — use Create Default Profiles\n"
                        "here, or a setup item on Broker Manager.")
            return ("No broker profiles saved yet — use Create Default Profiles\n"
                    "or a setup item below.")
        if store.skipped:
            return (f"⚠ {len(store.skipped)} profile(s) on disk did not load "
                    f"({', '.join(store.skipped)}) — kept untouched.")
        return ""

    def _save_failed_text(self) -> str:
        """The failure body for every profile save — names WHY when it can."""
        store = profile_store_status()
        if store.state == "denied":
            return ("The broker profile store is NOT ACCESSIBLE\n"
                    f"({store.detail}).\n\n"
                    "Nothing was written — the file is untouched and may be fine.\n"
                    "Open Broker Manager once in Admin mode (sudo) — it hands "  # in-domain-ok: privilege separation — a root-owned store needs root to chown; the Admin-mode TUI does it on open (in_domain_principle.md)
                    "the file back to your user.")
        if store.state == "unreadable":
            return ("The broker profile store is UNREADABLE\n"
                    f"({store.detail}).\n\n"
                    "Nothing was written — the file is untouched.\n"
                    "Broker Manager → Reset Profile Store keeps it as a\n"
                    "backup and starts fresh.")
        return "Could not write the broker profile to disk — change NOT saved."

    def _reset_profile_store(self):
        """Move an unreadable store aside (never deleted) — in-app remedy (MF018)."""
        store = profile_store_status()
        if store.state != "unreadable":
            self.ctx.dialog.msgbox("Nothing to Reset",
                                   "The broker profile store is readable — not reset.")
            return
        if self.ctx.dialog.yesno(
                "Reset Profile Store?",
                f"The broker profile store cannot be read:\n  {store.detail}\n\n"
                "Reset moves it aside as a backup (it is NOT deleted) and\n"
                "starts an empty store (add profiles afterwards).\n\n"
                "Saved broker passwords inside it will need re-entering\n"
                "unless you recover them from the backup.") is not True:
            return
        try:
            backup = reset_unreadable_profile_store()
        except OSError as e:
            backup, err = None, str(e)
        else:
            err = "store was not unreadable when reset ran"
        self.ctx.report_action(
            backup is not None,
            "Profile Store Reset",
            f"Unreadable store kept at:\n  {backup}\n\n"
            "The store is now empty — Create Default Profiles or a\n"
            "setup item adds profiles.",
            "Reset Failed",
            f"Could not move the store aside — nothing changed.\n{err}",
        )

    def _broker_profiles_menu(self):
        """View and manage broker profiles."""
        profiles = load_profiles()

        while True:
            store = profile_store_status()
            note = self._store_note(store, profiles, screen="profiles")
            choices = []
            if self._store_is_empty(store, profiles):
                choices.append(self._DEFAULTS_ITEM)
            for name, profile in profiles.items():
                active_marker = " [ACTIVE]" if profile.is_active else ""
                ptype = profile.broker_type.upper()[:4]
                choices.append(
                    (name, f"[{ptype}] {profile.host}:{profile.port}{active_marker}")
                )
            choices.append(("back", "Back"))

            choice = self.ctx.dialog.menu(
                f"Broker Profiles ({len(profiles)})",
                (note + "\n\n" if note else "") + "Select a profile to view/activate:",
                choices
            )

            if choice is None or choice == "back":
                break

            # r10b F2: a profile's own name wins — the `defaults` tag is only
            # offered when the store is empty, so no profile can shadow it
            if choice in profiles:
                self._profile_detail_menu(choice, profiles)
                profiles = load_profiles()
            elif choice == "defaults":
                self._create_default_profiles()
                profiles = load_profiles()

    def _profile_detail_menu(self, name: str, profiles: dict):
        """Show profile details and management options."""
        profile = profiles[name]

        while True:
            lines = [
                f"Profile: {name}",
                f"Type: {profile.broker_type}",
                f"Host: {profile.host}:{profile.port}",
                f"Username: {profile.username or '(anonymous)'}",
                f"TLS: {'Yes' if profile.use_tls else 'No'}",
                f"Channel: {profile.channel}",
                f"Region: {profile.region}",
                f"Topic: {profile.topic_filter}",
                f"Active: {'Yes' if profile.is_active else 'No'}",
            ]
            if profile.broker_type == BrokerType.PRIVATE.value:
                lines.append(self._listener_line(profile))
                from utils.broker_exposure import exposure_warning
                lines.append(self._installed_line(profile))
                lines += exposure_warning(profile.port)
            lines += ["", profile.description]

            choices = [
                ("activate", "Set as Active Profile"),
                ("apply", "Apply to MQTT Subscriber"),
                ("radio", "Show Radio Setup Commands"),
            ]

            if profile.broker_type == BrokerType.PRIVATE.value:
                choices.append(("install", "Install Mosquitto Config"))
                choices.append(("conf", "View mosquitto.conf"))
                choices.append(("lan", "LAN listener: turn "
                                + ("OFF" if profile.lan_listener else "ON")))

            choices.extend([
                ("delete", "Delete Profile"),
                ("back", "Back"),
            ])

            choice = self.ctx.dialog.menu(
                f"Profile: {name}",
                "\n".join(lines),
                choices
            )

            if choice is None or choice == "back":
                break

            if choice == "activate":
                ok = set_active_profile(name, profiles)
                if ok:
                    profile.is_active = True
                self.ctx.report_action(
                    ok,
                    "Activated", f"Profile '{name}' is now active.",
                    "Save Failed",
                    self._save_failed_text(),
                )

            elif choice == "apply":
                self._apply_profile_to_mqtt(profile)

            elif choice == "radio":
                self._apply_mqtt_to_radio(profile)

            elif choice == "install":
                self._install_broker_config(profile)

            elif choice == "conf":
                from utils.broker_profiles import BrokerConfigRefused
                try:
                    conf = generate_mosquitto_conf(profile)
                except BrokerConfigRefused as e:
                    self.ctx.dialog.msgbox("mosquitto.conf Refused", str(e))
                else:
                    self.ctx.dialog.msgbox(
                        "mosquitto.conf Preview",
                        conf,
                        width=70
                    )

            elif choice == "lan":
                self._toggle_lan_listener(name, profile, profiles)

            elif choice == "delete":
                if profile.is_active:
                    self.ctx.dialog.msgbox(
                        "Cannot Delete",
                        "Cannot delete the active profile.\n"
                        "Activate a different profile first."
                    )
                elif self.ctx.dialog.yesno("Confirm Delete", f"Delete profile '{name}'?"):
                    del profiles[name]
                    ok = save_profiles(profiles)
                    self.ctx.report_action(
                        ok,
                        "Deleted", f"Profile '{name}' deleted.",
                        "Save Failed",
                        self._save_failed_text(),
                    )
                    break

    @staticmethod
    def _listener_line(profile) -> str:
        """The profile SETTING only — never a reach claim (r3 #1: this line
        said 'WiFi radios cannot reach it' under an installed LAN broker).
        Reach is _reach_lines / _installed_line, read from the file."""
        if profile.lan_listener:
            return "Profile setting: LAN listener ON (password required)"
        return "Profile setting: LAN listener OFF"

    @staticmethod
    def _installed_line(profile, installed=None, claim=None) -> str:
        """The INSTALLED listener, read from the file (review r1 #2) — the
        profile's lan_listener is only intent. Unobservable says UNKNOWN,
        never loopback (hfm #2). ``claim`` = port_claim(): who ELSE holds the
        port — a clash says so in every state; a read failure says UNKNOWN,
        never a clash."""
        from utils.broker_profiles import installed_listener, port_claim
        state, detail = installed if installed is not None else installed_listener()
        cstate, hits = claim if claim is not None else port_claim(profile.port)
        path, what = hits[0] if hits else ("", "")
        if state == "absent":
            if cstate == "clash":   # e.g. MeshAnchor's 01-meshanchor.conf owns the port
                return (f"Installed: no MeshForge broker config — but {path} "
                        f"already uses port {profile.port} ({what}); Install "
                        "on this port is refused")
            if cstate == "unknown":
                return (f"Installed: no MeshForge broker config — UNKNOWN "
                        f"whether port {profile.port} is free ({path} could "
                        f"not be checked: {what})")
            return "Installed: no MeshForge broker config yet"
        if state in ("unreadable", "unknown"):
            line = f"Installed: UNKNOWN ({detail})"
        else:
            line = ("Installed: LAN (every interface)" if state == "lan"
                    else "Installed: loopback only")
            if (state == "lan") != bool(profile.lan_listener):
                line += " — differs from the profile"
                if cstate == "clear":       # Install refuses otherwise (r3 N-2)
                    line += "; Install Mosquitto Config to apply the profile"
        if cstate == "clash":   # r2 I-3: bind addresses are not compared
            line += (f" — but {path} ALSO claims port {profile.port} ({what}): "
                     "mosquitto may not start (bind addresses not compared)")
        elif cstate == "unknown":
            line += (f" — {path} could not be checked ({what}): whether it "
                     f"also claims port {profile.port} is UNKNOWN")
        return line

    def _reach_lines(self, profile) -> list:
        """THE reach rule for every screen that tells the operator whether
        OTHER nodes can reach this box's broker (r2 #1: the Radio MQTT Setup
        screen said LOOPBACK ONLY from intent under 'Installed: LAN'). Read
        ONCE — the installed file and the port claim — and handed to the
        Installed line, so the two never disagree; intent never stands in."""
        from utils.broker_profiles import installed_listener, port_claim
        installed = installed_listener()
        claim = port_claim(profile.port)
        state, detail = installed
        cstate = claim[0]
        lines = [self._installed_line(profile, installed, claim)]
        if cstate == "clash" and state != "absent":
            lines += ["!! Another mosquitto config ALSO claims this port (above) — if",
                      "   both bind the same address the broker cannot start and nothing",
                      "   serves these commands. See Broker > Mosquitto Service (Running?)."]
        if state == "loopback":   # the FACT always (r4 I-2); the advice only when clear
            lines += ["!! The installed config listens on LOOPBACK ONLY — radios on other",
                      "   nodes cannot reach it."]
            if cstate == "clear":               # r3 N-2: Install refuses otherwise
                lines += ["   Turn on 'LAN listener' in this profile's menu, then",
                          "   Install Mosquitto Config again."]
        elif state == "absent":
            if cstate == "clash":   # the installed line named it
                lines += ["!! Port is claimed by another mosquitto config (above), not by",
                          "   this profile's — whether other nodes reach it, and with",
                          "   which login, is that file's: check it before using these."]
            elif cstate == "unknown":
                lines += ["!! No MeshForge broker config is installed, and whether another",
                          "   config serves this port is UNKNOWN (unchecked item above)."]
            else:
                lines += ["!! No MeshForge broker config is installed yet — nothing",
                          "   here serves these commands. Install Mosquitto Config first."]
        elif state in ("unknown", "unreadable"):
            lines += ["!! Whether other nodes can reach this broker is UNKNOWN —",
                      "   the installed config could not be read."]
        from utils.broker_exposure import exposure_lines
        return lines + exposure_lines(profile.port)

    def _toggle_lan_listener(self, name, profile, profiles) -> bool:
        """Flip a profile's LAN listener on the operator's Yes
        (grill S1). Returns True when the profile was saved in the new state.
        The running broker changes only when its config is (re)installed —
        said every time, never implied."""
        from utils.broker_profiles import listener_refusal
        target = not profile.lan_listener
        if target:
            probe = replace_profile(profile, lan_listener=True)
            refusal = listener_refusal(probe)
            if refusal:
                self.ctx.dialog.msgbox("LAN Listener Refused", refusal)
                return False
            question = (
                f"Turn ON the LAN listener for '{name}'?\n\n"
                f"mosquitto will accept connections on port {profile.port} "
                "from EVERY interface (WiFi radios on your LAN), with the "
                "profile's username and password. Plain TCP: the password "
                "crosses the LAN unencrypted.")
        else:
            question = (
                f"Turn OFF the LAN listener for '{name}'?\n\n"
                "Only programs on this box (and a meshtasticd radio here) "
                "will reach the broker; WiFi radios on the LAN will not.")
        if not self.ctx.dialog.yesno("LAN Listener", question, default_no=True):
            return False
        profile.lan_listener = target
        profiles[name] = profile
        ok = save_profiles(profiles)
        self.ctx.report_action(
            ok,
            "LAN Listener",
            f"Profile '{name}': {self._listener_line(profile)}.\n\n"
            "The running broker is unchanged until you Install Mosquitto "
            "Config again and restart mosquitto.",
            "Save Failed",
            self._save_failed_text(),
        )
        if not ok:
            profile.lan_listener = not target
        return ok

    def _setup_private_broker(self):
        """Guided setup for MeshForge private broker."""
        installed, msg = check_mosquitto_installed()

        if not installed:
            self.ctx.dialog.msgbox(
                "Mosquitto Required",
                f"{msg}\n\nAfter installing, re-run this setup."
            )
            if self.ctx.dialog.yesno(
                "Install Now?",
                "Attempt to install mosquitto?\n\n"
                "This requires an internet connection."
            ):
                self._install_mosquitto()
            return

        channel = self._ask(
            "Channel Name",
            "Meshtastic channel for this broker:\n\n"
            "  LongFast    (default Meshtastic)\n"
            "  ShortTurbo  (short range, high speed)\n"
            "  YourChannel (custom name)\n\n"
            "Must match your radio's primary channel.",
            init="LongFast"
        )
        if channel is None:
            return

        region = self._ask(
            "Region",
            "Meshtastic region code:\n\n"
            "  US      (902-928 MHz)\n"
            "  EU_868  (863-870 MHz)\n"
            "  ANZ     (915-928 MHz)\n"
            "  Other supported regions as configured",
            init="US"
        )
        if region is None:
            return

        username = self._ask(
            "MQTT Username",
            "Username for broker authentication:\n\n"
            "This is used by MeshForge and your gateway\n"
            "nodes to connect to the private broker.",
            init="meshforge"
        )
        if username is None:
            return

        from utils.broker_profiles import generate_password
        default_pw = generate_password(12)

        # Masked, and the generated one is never shown or put in argv (`ps`):
        # blank takes it (the r6 #4 blank-takes-the-default rule, without
        # displaying the default). Radio MQTT Setup reveals it on an explicit Yes.
        typed = self.ctx.dialog.passwordbox(
            "MQTT Password",
            "Password for broker authentication:\n\n"
            "Type your own, or leave blank to use a generated\n"
            "random one (not shown here; Radio MQTT Setup can\n"
            "reveal it).")
        if typed is None:
            return
        generated = blank_secret(typed) == ""   # the one blank rule; blank = generated here
        password = default_pw if generated else typed
        pw_said = ("generated (not shown — reveal it in Radio MQTT Setup)"
                   if generated else "set (not shown — the one you just entered)")

        profile = create_private_profile(
            name="meshforge_private",
            channel=channel,
            region=region,
            username=username,
            password=password,
        )

        profiles = load_profiles()
        prev = profiles.get("meshforge_private")
        if prev is not None:   # r1 #3: a re-run keeps an earlier LAN choice
            profile.lan_listener = bool(prev.lan_listener)
        for p in profiles.values():
            p.is_active = False
        profile.is_active = True
        if not self._confirm_replace(
                profiles, "meshforge_private",
                f"user {username} and the password just {'generated' if generated else 'entered'}"):
            return
        verb = self._verb(profiles, "meshforge_private")
        profiles["meshforge_private"] = profile
        saved_ok = save_profiles(profiles)

        if not saved_ok:
            pass          # r8 F2: never install mosquitto for an unsaved profile
        elif os.geteuid() == 0:
            if self.ctx.dialog.yesno(
                "Install Config",
                "Install mosquitto configuration now?\n\n"
                "This will create:\n"
                "  /etc/mosquitto/conf.d/meshforge.conf\n"
                "  /etc/mosquitto/meshforge_passwd\n"
                "  /etc/mosquitto/meshforge_acl\n\n"
                "And restart mosquitto."
            ):
                self._install_broker_config(profile)
        else:
            self.ctx.dialog.msgbox(
                "Manual Install Required",
                "Run MeshForge with sudo to install the broker config "  # in-domain-ok: privilege separation — writing /etc/mosquitto needs root; the in-app installer does it in Admin mode (in_domain_principle.md)
                "(it writes to /etc/mosquitto); the in-app installer does it "
                "for you in Admin mode.\n\n"
                "Use 'View mosquitto.conf' to see the template first."
            )

        cmds = get_meshtastic_mqtt_setup_commands(profile)
        self.ctx.report_action(
            saved_ok,
            "Setup Complete",
            f"Private broker profile {verb} and activated!\n\n"
            f"Broker: localhost:{profile.port}\n"
            f"User: {username}\n"
            f"Password: {pw_said}\n"
            f"Channel: {channel}\n"
            f"Region: {region}\n"
            + "\n".join([self._listener_line(profile)] + self._reach_lines(profile))
            + "\n\n"
            f"Configure your Meshtastic radio:\n\n{cmds}",
            "Save Failed",
            self._save_failed_text(),
        )

        if saved_ok:      # r4 #3: a profile reported NOT saved is not applied
            self._apply_profile_to_mqtt(profile)

    def _setup_public_broker(self):
        """Quick setup for Meshtastic public broker."""
        region = self._ask(
            "Region",
            "Meshtastic region:\n\n  US, EU_868, ANZ, etc.",
            init="US"
        )
        if region is None:
            return

        channel = self._ask(
            "Channel",
            "Channel to monitor:\n\n  LongFast (default, highest traffic)",
            init="LongFast"
        )
        if channel is None:
            return

        profile = create_public_profile(region=region, channel=channel)

        profiles = load_profiles()
        if not self._confirm_replace(               # r8 F9
                profiles, "meshtastic_public",
                f"the public broker on {region}/{channel}"):
            return
        for p in profiles.values():
            p.is_active = False
        profile.is_active = True
        verb = self._verb(profiles, "meshtastic_public")
        profiles["meshtastic_public"] = profile
        ok = save_profiles(profiles)

        self.ctx.report_action(
            ok,
            "Public Broker Set",
            f"Configured for Meshtastic public broker "
            f"(profile 'meshtastic_public' {verb}).\n\n"
            f"Broker: mqtt.meshtastic.org:8883 (TLS)\n"
            f"Channel: {channel}\n"
            f"Region: {region}\n\n"
            "This is read-only nodeless monitoring.\n"
            "No local radio needed.\n\n"
            "Public broker enforces zero-hop policy\n"
            "(downlinked messages don't re-enter mesh).",
            "Save Failed",
            self._save_failed_text(),
        )

        if ok:            # r4 #3: a profile reported NOT saved is not applied
            self._apply_profile_to_mqtt(profile)

    def _ask(self, title: str, text: str, init: str = "") -> Optional[str]:
        """One setup prompt under the r6 #4 rule (operator 2026-11-03):
        None = Esc/Cancel = abandon the flow; BLANK (or whitespace) takes the
        value shown pre-filled. Every setup flow asks through here."""
        got = self.ctx.dialog.inputbox(title, text, init=init)
        if got is None:
            return None
        return got.strip() or init

    def _verb(self, profiles, name: str) -> str:
        """created/replaced — counting a profile on disk that did not load
        (r8 F1: replacing one said 'created')."""
        if name in profiles or name in profile_store_status().skipped:
            return "replaced"
        return "created"

    def _confirm_replace(self, profiles, name: str, what: str) -> bool:
        """r6 #2: an existing profile is replaced only on an explicit Yes —
        it carries an account (and maybe a password other nodes use)."""
        old = profiles.get(name)
        if old is None:
            # r8 F1: a profile on disk that did not LOAD is still a profile —
            # replacing it destroys it (and maybe a password nodes use)
            if name not in profile_store_status().skipped:
                return True
            return self.ctx.dialog.yesno(
                "Replace Profile?",
                f"A broker profile named '{name}' is on disk but\n"
                "could not be loaded by this version (a newer MeshForge\n"
                "may have written it).\n"
                "It may carry a saved password other nodes use.\n\n"
                f"Replace it with {what}?\n\nNo = keep it; nothing is written.",
            ) is True
        who = f"{old.username}@{old.host}" if old.username else f"anonymous@{old.host}"
        return self.ctx.dialog.yesno(
            "Replace Profile?",
            f"A broker profile named '{name}' already exists:\n\n"
            f"  Broker: {old.host}:{old.port}\n"
            f"  Account: {who}\n"
            f"  Password: {'set' if old.password else 'none'}\n\n"
            f"Replace it with {what}?\n"
            "Its saved password is replaced too — nodes using it must be "
            "reconfigured.\n\nNo = keep it; nothing is written.",
        ) is True

    def _setup_custom_broker(self):
        """Guided setup for a custom MQTT broker."""
        name = self._ask(
            "Profile Name", "Name for this broker profile:", init="my_broker")
        if not name:
            return
        if not self._confirm_replace(load_profiles(), name, "this new setup"):
            return

        host = self._ask(
            "Broker Host",
            "MQTT broker hostname or IP:\n\n"
            "Examples:\n  mqtt.example.com\n  192.168.1.100\n  gt.wildc.net",
        )
        if not host:
            return
        if not self.ctx.validate_hostname(host):
            self.ctx.dialog.msgbox(
                "Invalid Host",
                f"'{host}' is not a valid hostname or IP."
            )
            return

        port = self._ask(
            "Port",
            "MQTT port:\n\n  1883 = Plain TCP\n  8883 = TLS encrypted",
            init="1883"
        )
        if not port:
            return
        if not self.ctx.validate_port(port):
            self.ctx.dialog.msgbox(
                "Invalid Port",
                "Port must be a number between 1 and 65535."
            )
            return

        # r5 #1 / r6 #4: None = Esc = abandon, nothing saved; only a BLANK
        # answer takes the value shown (was `or "US"`, so Esc saved)
        username = self._ask("Username", "MQTT username (blank for anonymous):")
        if username is None:
            return

        password = ""
        if username:
            # not via _ask: blank here means NO password, never a default
            password = self.ctx.dialog.passwordbox("Password", "MQTT password:")
            if password is None:
                return
            password = blank_secret(password)   # blank/whitespace = NO password

        region = self._ask("Region", "Meshtastic region code:", init="US")
        if region is None:
            return

        channel = self._ask("Channel", "Meshtastic channel name:", init="LongFast")
        if channel is None:
            return

        root_topic = self._ask(
            "Root Topic",
            "MQTT root topic (must end in /e):\n\n"
            "  msh/{region}/2/e  (standard)\n"
            "  msh/2/e          (a local radio with no region prefix)",
            init=f"msh/{region}/2/e"
        )
        if root_topic is None:
            return

        # S2 (grill 2026-11-03): a password over plain TCP to a broker off
        # this box ASKS, default No — not a refusal
        from utils.broker_profiles import is_loopback_host
        use_tls = int(port) == 8883          # the one TLS rule for this flow
        if password and not use_tls and not is_loopback_host(host) and \
                not self.ctx.dialog.yesno(
                    "Password Sent Unencrypted",
                    f"TLS is off (port {port}), so this profile sends your MQTT "
                    f"password unencrypted to {host}:{port} — anyone on the path "
                    "can read it.\n\nSave anyway?\n\n"
                    "No = nothing saved (use port 8883 for TLS).",
                    default_no=True):
            return

        profile = create_custom_profile(
            name=name,
            host=host,
            port=int(port),
            username=username or "",
            password=password,
            use_tls=use_tls,
            root_topic=root_topic,
            channel=channel,
            region=region,
        )

        profiles = load_profiles()
        for p in profiles.values():
            p.is_active = False
        profile.is_active = True
        verb = self._verb(profiles, name)
        profiles[name] = profile
        ok = save_profiles(profiles)

        # r6 #1: name every field the profile carries — the account and the
        # TLS flag DERIVED from the port were written but never shown
        who = f"{username}@{host}" if username else "anonymous"
        self.ctx.report_action(
            ok,
            "Custom Broker Saved",
            f"Profile '{name}' {verb} and activated.\n\n"
            f"Broker: {host}:{port}\n"
            f"TLS: {'on' if profile.use_tls else 'off'} (from port {port})\n"
            f"Account: {who}\n"
            f"Password: {'set' if password else 'none'}\n"
            f"Channel: {channel}\n"
            f"Topic: {profile.topic_filter}",
            "Save Failed",
            self._save_failed_text(),
        )

        if ok:            # r4 #3: a profile reported NOT saved is not applied
            self._apply_profile_to_mqtt(profile)

    def _mosquitto_service_menu(self):
        """Manage the local mosquitto service."""
        while True:
            installed, inst_msg = check_mosquitto_installed()
            running, run_msg = check_mosquitto_running()

            if not installed:
                choices = [
                    ("install", "Install Mosquitto"),
                    ("back", "Back"),
                ]
                subtitle = f"Status: {inst_msg}"
            else:
                status = "Running" if running else "Stopped"
                choices = [
                    ("status", f"Status: {status}"),
                    ("start", "Start Mosquitto"),
                    ("stop", "Stop Mosquitto"),
                    ("restart", "Restart Mosquitto"),
                    ("enable", "Enable at Boot"),
                    ("logs", "View Logs"),
                    ("test", "Test Connection"),
                    ("back", "Back"),
                ]
                subtitle = f"Mosquitto: {status}"

            choice = self.ctx.dialog.menu("Mosquitto Service", subtitle, choices)

            if choice is None or choice == "back":
                break

            if choice == "install":
                self._install_mosquitto()
            elif choice == "status":
                self._show_mosquitto_status()
            elif choice == "start":
                self._mosquitto_action("start")
            elif choice == "stop":
                self._mosquitto_action("stop")
            elif choice == "restart":
                success, msg = restart_mosquitto()
                self.ctx.dialog.msgbox("Restart" if success else "Error", msg)
            elif choice == "enable":
                success, msg = enable_mosquitto_at_boot()
                self.ctx.dialog.msgbox("Enabled" if success else "Error", msg)
            elif choice == "logs":
                self._show_mosquitto_logs()
            elif choice == "test":
                self._test_mosquitto_connection()

    def _install_mosquitto(self):
        """Install mosquitto via apt."""
        if os.geteuid() != 0:
            self.ctx.dialog.msgbox(
                "Root Required",
                "Run MeshForge with sudo to install the mosquitto packages — "  # in-domain-ok: privilege separation — apt install needs root; the in-app installer runs apt in Admin mode (in_domain_principle.md)
                "the in-app installer runs apt for you in Admin mode."
            )
            return

        if not self.ctx.dialog.yesno(
            "Install Mosquitto",
            "Install mosquitto MQTT broker?\n\n"
            "This will run:\n  apt-get install -y mosquitto mosquitto-clients\n"
            "(an existing mosquitto config file is kept)"
        ):
            return

        self.ctx.dialog.infobox("Installing",
                                "Installing mosquitto (this can take a few minutes)...")

        # The shared installer (never raises): was a private 120 s `apt
        # install` here — no sudo, no stale-index retry, and a timeout that
        # could kill dpkg mid-configure (review r1, 12-08).
        from utils.apt_packages import apt_install
        ok, out = apt_install("mosquitto", "mosquitto-clients")
        if ok:
            self.ctx.dialog.msgbox(
                "Installed",
                "Mosquitto installed successfully.\n\n"
                "Use 'Setup Private Broker' to configure it."
            )
        else:
            self.ctx.dialog.msgbox(
                "Install Failed",
                f"apt-get install failed:\n{out[-500:]}"
            )

    def _install_broker_config(self, profile):
        """Install mosquitto config for a profile."""
        from utils.broker_profiles import installed_listener
        state, detail = installed_listener()
        # r2 #2: an unobservable install may be LAN — ask then too
        now = ({"lan": f"listens on the LAN ({detail})"}.get(state)
               or f"could not be read ({detail}) — it may listen on the LAN")
        if state in ("lan", "unknown", "unreadable") and not profile.lan_listener \
                and not self.ctx.dialog.yesno(
                "Broker Leaves the LAN",
                f"The installed broker {now}. This "
                f"profile's config listens on loopback only, so after the "
                f"restart radios and gateways on OTHER boxes lose MQTT.\n\n"
                f"Install anyway?\n\nNo = nothing written. To keep the LAN, "
                f"turn on 'LAN listener' in the profile first.",
                default_no=True):
            return
        success, msg = install_mosquitto_config(profile)

        if success:
            self.ctx.dialog.msgbox("Config Installed", msg)
            if self.ctx.dialog.yesno(
                "Restart Mosquitto",
                "Restart mosquitto to apply the new configuration?"
            ):
                rsuccess, rmsg = restart_mosquitto()
                self.ctx.dialog.msgbox("Restarted" if rsuccess else "Error", rmsg)
        else:
            self.ctx.dialog.msgbox("Error", msg)

    def _show_mosquitto_status(self):
        """Show detailed mosquitto status."""
        lines = ["MOSQUITTO STATUS", "=" * 40, ""]

        installed, inst_msg = check_mosquitto_installed()
        lines.append(f"Installed: {'Yes' if installed else 'No'}")

        if installed:
            running, run_msg = check_mosquitto_running()
            lines.append(f"Running: {'Yes' if running else 'No'}")

            # FIRST, above systemd's lines: a box clips from the bottom (r1 I-1)
            from utils.broker_exposure import exposure_lines
            active = get_active_profile()
            port = (active.port if active
                    and active.broker_type == BrokerType.PRIVATE.value else 1883)
            lines += ["", "WHO CAN GET IN:"]
            lines += exposure_lines(port, claim_shown=False)

            try:
                result = subprocess.run(
                    ["systemctl", "status", "mosquitto", "--no-pager", "-l"],
                    capture_output=True, text=True, timeout=10
                )
                status_lines = result.stdout.strip().split('\n')[:8]
                lines.append("")
                lines.append("SYSTEMD STATUS:")
                lines.extend(f"  {l}" for l in status_lines)
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass

            from utils import mosquitto_conf_scan as _scan   # r3 #8: ONE path (hfm #5)
            state, detail = _scan.installed_listener(_scan.MESHFORGE_CONF_PATH)
            shown = {"absent": "Not installed",     # unreadable: e.g. a dangling link
                     "unreadable": f"UNKNOWN ({detail})"}.get(state, "Installed")
            lines.append("")
            lines.append(f"MeshForge config: {shown}")

        self.ctx.dialog.textbox("Mosquitto Status", "\n".join(lines), width=72)

    def _mosquitto_action(self, action: str):
        """Start/stop mosquitto service."""
        if os.geteuid() != 0:
            self.ctx.dialog.msgbox("Root Required", f"Run MeshForge with sudo to {action} services.")  # in-domain-ok: privilege separation — systemctl service control needs root (in_domain_principle.md)
            return

        try:
            result = subprocess.run(
                ["systemctl", action, "mosquitto"],
                capture_output=True, text=True, timeout=30
            )
            if result.returncode == 0:
                self.ctx.dialog.msgbox(action.title(), f"Mosquitto {action}ed successfully.")
            else:
                self.ctx.dialog.msgbox(
                    "Error", f"Failed to {action} mosquitto:\n{result.stderr.strip()}")
        except subprocess.TimeoutExpired:
            self.ctx.dialog.msgbox("Timeout", "Command timed out.")
        except FileNotFoundError:
            self.ctx.dialog.msgbox("Error", "systemctl not found.")

    def _show_mosquitto_logs(self):
        """Show recent mosquitto logs."""
        from ._service_ops_common import journal_tail_text
        self.ctx.dialog.msgbox(
            "Mosquitto Logs (last 30 lines)",
            journal_tail_text('mosquitto', lines=30,
                              empty_text="No mosquitto log entries found."),
            width=76)

    def _test_mosquitto_connection(self):
        """Test MQTT connection to the active broker."""
        profiles = load_profiles()
        active = get_active_profile(profiles)

        if not active:
            self.ctx.dialog.msgbox("No Active Profile", self._no_active_text())
            return

        self.ctx.dialog.infobox("Testing", f"Connecting to {active.host}:{active.port}...")

        try:
            cmd = [
                "mosquitto_pub",
                "-h", active.host,
                "-p", str(active.port),
                "-t", "meshforge/test",
                "-m", "MeshForge connection test",
            ]
            if active.username:
                cmd.extend(["-u", active.username])
            if active.password:
                cmd.extend(["-P", active.password])

            result = subprocess.run(cmd, capture_output=True, text=True,
                                    timeout=_MOSQ_PUB_TIMEOUT_S)

            if result.returncode == 0:
                self.ctx.dialog.msgbox(
                    "Connection OK",
                    f"Successfully connected to {active.host}:{active.port}\n\n"
                    f"Published test message to meshforge/test topic."
                )
            else:
                self.ctx.dialog.msgbox(
                    "Connection Failed",
                    f"Could not connect to {active.host}:{active.port}\n\n"
                    f"Error: {scrub_secret(result.stderr.strip(), active.password)[:300]}\n\n"
                    "Check:\n"
                    "  1. Mosquitto is running\n"
                    "  2. Credentials are correct\n"
                    "  3. Firewall allows port " + str(active.port)
                )
        except FileNotFoundError:
            # In-Domain: offer the in-app installer instead of a shell command.
            if self.ctx.dialog.yesno(
                "Tool Missing",
                "mosquitto_pub (mosquitto-clients) is not installed.\n\n"
                "Install the mosquitto packages now, in-app?",
            ):
                self._install_mosquitto()
        except subprocess.TimeoutExpired:
            self.ctx.dialog.msgbox(
                "Connection Timeout",
                f"Connection to {active.host}:{active.port} timed out "
                f"after {_MOSQ_PUB_TIMEOUT_S} s."
            )

    def _no_active_text(self) -> str:
        """Why there is no active profile — never 'none' when the store is
        blind or the active one did not load (r8 F10)."""
        store = profile_store_status()
        if store.active and store.active in store.skipped:
            return (f"The active profile '{store.active}' is on disk but\n"
                    "could not be loaded by this version — kept untouched.\n"
                    "Activate another profile, or update MeshForge.")
        note = self._store_note(store, {})
        if store.state in ("unreadable", "denied"):
            return note
        return "No broker profile is active.\nSet up a broker profile first."

    def _radio_mqtt_setup(self):
        """Show Meshtastic radio MQTT configuration commands."""
        profiles = load_profiles()
        active = get_active_profile(profiles)

        if not active:
            self.ctx.dialog.msgbox("No Active Profile", self._no_active_text())
            return

        # r6 #3 (operator 2026-11-03): the stored password renders only on an
        # explicit Yes — Esc / No show the placeholder
        reveal = bool(active.password) and self.ctx.dialog.yesno(
            "Show Password?",
            f"Profile '{active.name}' has a saved MQTT password.\n\n"
            "Show it in plain text in the commands?\n\n"
            "No = show <MQTT_PASSWORD> in its place.",
        ) is True
        cmds = get_meshtastic_mqtt_setup_commands(active, reveal_password=reveal)

        lines = [
            "MESHTASTIC RADIO MQTT SETUP",
            "=" * 50,
            "",
            f"Active Profile: {active.display_name}",
            f"Broker: {active.host}:{active.port}",
        ]
        if active.broker_type == BrokerType.PRIVATE.value:
            # SEC-3/B: these commands are for OTHER nodes' radios — say what
            # the INSTALLED broker lets them reach, before the commands
            lines += [""] + self._reach_lines(active)
        lines += [
            "",
            "Run these commands on each gateway node to connect",  # in-domain-ok: cross-node — these configure OTHER gateway nodes' radios (over WiFi), not this box; this box's radio uses 'Apply to radio' (in_domain_principle.md)
            "the radio to your MQTT broker:",
            "",
            cmds,
            "",
            "IMPORTANT NOTES:",
            "- The radio connects to the broker directly via WiFi",
            "- Set mqtt.address to the broker's LAN IP (not localhost)",
            "- Enable uplink on channels you want to bridge",
            "- Enable downlink to receive MQTT messages on mesh",
            "",
            "For private brokers: do NOT use the default AQ== key",
            "on your mesh channel. Use a custom PSK for security.",
        ]

        self.ctx.dialog.msgbox("Radio MQTT Setup", "\n".join(lines), width=70)

    def _apply_profile_to_mqtt(self, profile):
        """Apply a broker profile to the MQTT subscriber configuration.

        Not opened from MQTT Configuration, so it takes its OWN short edit
        lease (F8 v2, V5): refused view-only while another session edits;
        a profile that would replace or clear the saved password asks
        first (Q19); every refusal is answered by the shared save prompts."""
        from ._mqtt_config_form import (
            REFUSED, SAVED, confirm_password_change, open_edit_lease,
            save_with_prompts,
        )
        from monitoring import mqtt_settings

        lease = open_edit_lease(self.ctx, "Apply Broker Profile")
        if lease is None:
            logger.warning("Broker profile '%s' NOT applied — could not take the "
                           "MQTT edit lease (busy or error; the view-only screen "
                           "said which)", profile.name)
            return
        with lease:
            # never "was saved": Apply from the profile menu saves nothing
            # (review F1 #5)
            note = (f"Broker profile '{profile.name}' was NOT applied to the "
                    "MQTT subscriber")
            unreadable = lease.loaded_state == "unreadable"
            existing = lease.view
            intent = {**profile.to_intent(),
                      'auto_start': existing['auto_start'],
                      'auto_start_telemetry': existing['auto_start_telemetry']}
            # V15 (r4 #1): no profile screen shows a channel key and every
            # factory writes the default — so a default/blank profile key
            # KEEPS the saved one; only a key the profile really carries
            # replaces it, and the summary below names which.
            if intent.get('key') in (None, "", mqtt_settings.defaults()['key']):
                intent['key'] = existing['key']
            errs = mqtt_settings.validate(intent)
            if errs:
                # refuse at the boundary, naming the field (MQTT-CFG) — a profile
                # whose root/channel cannot be subscribed is not "applied"
                self.ctx.dialog.msgbox("Not Applied",
                                       f"{note}:\n\n" + "\n".join(errs))
                return
            # r2 F1: over a file that did not load, this screen cannot offer
            # Reset (it shows no settings) — so no password question either:
            # save() without reset refuses BEFORE any write and says which
            # case it is (`newer` vs damaged, review F1 #1), and the default
            # settings_screen=False turns that into the one refusal text.
            if not unreadable and not confirm_password_change(
                    self.ctx, lease, intent['password'],
                    f"Broker profile '{profile.name}'"):
                logger.info("Broker profile '%s' NOT applied — the operator "
                            "declined the saved-password question", profile.name)
                return
            # r4 #2: show what was written (account, key kind, TLS, topics)
            outcome = save_with_prompts(
                self.ctx, lease, intent, "Profile Applied",
                f"Broker profile '{profile.name}' applied to the MQTT "
                "subscriber.\nRestart the subscriber for changes to take effect.",
                fail_title="Apply Failed", fail_note=note)
        if outcome == SAVED:
            logger.info("Applied broker profile '%s' to MQTT subscriber config", profile.name)
        else:
            logger.error("Broker profile '%s' NOT applied to the MQTT subscriber "
                         "config (%s)", profile.name,
                         "settings file did not load at open" if unreadable
                         else "refused" if outcome == REFUSED
                         else "changed elsewhere")

    def _apply_mqtt_to_radio(self, profile):
        """Apply this broker's MQTT settings to the LOCAL radio IN-APP
        (In-Domain/MF018) — replaces a shell-command block the operator used to
        copy out and type to configure the radio.

        It configures meshtasticd on THIS box (`--host localhost`), whose MQTT
        client reaches a local broker at localhost — no LAN-IP prompt (SEC-3/B).
        The device write goes through the
        remediation surface (ratify -> apply -> honest report): each meshtastic
        CLI command runs with a timeout, and a nonzero exit is reported as a
        REAL failure — never a silent "configured". Commands are built from the
        broker_profiles SSOT (no drift with the displayed command block).
        """
        from utils.broker_profiles import (
            get_meshtastic_mqtt_setup_argv,
        )

        # SEC-3/B: this writes through `--host localhost` = meshtasticd on
        # THIS box, whose MQTT client runs here — a local broker is reached
        # at localhost (measured 2026-12-04: journal "Connecting directly to
        # MQTT server localhost" -> "MQTT connected" against a 127.0.0.1-only
        # broker). No LAN IP, no LAN listener; OTHER nodes' radios are the
        # Radio MQTT Setup screen's job.
        # r2 #7: the argv sets mqtt.address only — name the host, never a
        # port the radio is not given
        target = profile.host
        cli = self.ctx.get_meshtastic_cli()
        if not cli:
            self.ctx.dialog.msgbox(
                "Radio MQTT Setup",
                "The meshtastic CLI is not available. Install it from "
                "Radio Tools, then retry — the radio settings were NOT applied.")
            return

        argv_cmds = get_meshtastic_mqtt_setup_argv(profile, host=None)

        from remediation import RemediationAction, propose_remediation

        def _apply():
            import subprocess
            for cmd in argv_cmds:
                # cmd[0] is the literal 'meshtastic'; run via the resolved CLI.
                full = [cli] + list(cmd[1:])
                try:
                    r = subprocess.run(full, capture_output=True, text=True,
                                       timeout=_APPLY_CLI_TIMEOUT_S)
                except subprocess.TimeoutExpired:
                    # never str(e): TimeoutExpired embeds the whole argv,
                    # password included (r2, CONFIRMED)
                    return (False, f"Radio command timed out after "
                                   f"{_APPLY_CLI_TIMEOUT_S} s (the radio did not answer).")
                except subprocess.SubprocessError as e:
                    return (False, f"Radio command failed to run: {type(e).__name__}")
                except OSError as e:
                    return (False, f"Radio command failed to run: {e}")
                if r.returncode != 0:
                    # the CLI echoes "Set mqtt.password to <value>" (r3)
                    detail = scrub_secret((r.stderr or r.stdout or "").strip(),
                                          profile.password)[:200]
                    return (False,
                            f"Radio rejected: {scrub_secret(' '.join(cmd[3:6]), profile.password)}…\n{detail}")
            return (True, f"Radio MQTT settings applied — the radio will "
                          f"connect to the broker at {target}.")

        propose_remediation(
            self.ctx, "Apply MQTT to Radio",
            f"Apply broker '{profile.name}' MQTT settings to the LOCAL radio "
            f"(meshtasticd on this box) now? Its MQTT client will connect to "
            f"{target}. Writes mqtt.* + channel uplink/downlink to the radio.",
            [RemediationAction(
                label="Apply to radio now",
                description="meshtastic --set mqtt.* + --ch-set uplink/downlink",
                apply=_apply,
            )],
        )
