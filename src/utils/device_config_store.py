"""
MeshForge Device Config Store

Persists device-level Meshtastic settings (modem preset, channels, owner name,
etc.) to a MeshForge-managed YAML file. These settings are NOT supported by
meshtasticd's config.d/ YAML overlay — they can only be applied via the
meshtastic CLI or protobuf admin API after the daemon starts.

After meshtasticd restarts, this store enables MeshForge to re-apply saved
settings automatically so the user doesn't lose their configuration.

Usage:
    from utils.device_config_store import save_device_setting, apply_saved_config

    # Save a setting after successful CLI apply
    save_device_setting('lora', 'modem_preset', 'LONG_FAST')

    # Re-apply all saved settings after meshtasticd restart
    ok, msg = apply_saved_config(cli)
"""

import logging
import os
import time
import yaml
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from utils.paths import MeshForgePaths, atomic_write_text, path_present

logger = logging.getLogger(__name__)

DEVICE_CONFIG_FILE = 'device_config.yaml'
DEVICE_CONFIG_HEADER = (
    "# MeshForge saved device settings\n"
    "# Re-applied automatically after meshtasticd restart\n"
    "# Edit via MeshForge TUI, not directly\n"
)


def _get_config_path() -> Path:
    """Get path to device config file."""
    return MeshForgePaths.get_config_dir() / DEVICE_CONFIG_FILE


def load_device_config() -> Dict[str, Any]:
    """Load saved device settings from disk — tri-state, ONE reader.

    Absent (or empty) -> {}; present -> the mapping; present-and-unreadable
    -> RAISES (DeviceConfigUnreadable for a parse/shape fault, OSError when
    the path cannot be probed or read). It used to answer {} for all three,
    so a restart replayed a damaged store as "no saved settings" and the
    operator's lora/owner settings were silently never re-applied (hfm #1/#2).
    """
    return _load_strict()


class DeviceConfigUnreadable(OSError):
    """The store file EXISTS but does not parse: its contents are unknown —
    never read as "nothing stored" (hfm #1/#2)."""


def _load_strict() -> Dict[str, Any]:
    """The store's one reader (load_device_config is its public name): a
    present-and-unreadable file RAISES. path_present, not exists(): Python 3.14's exists() returns False on
    EACCES, which read an untraversable store as "nothing stored"."""
    path = _get_config_path()
    if not path_present(path):
        return {}
    try:
        data = yaml.safe_load(path.read_text())
    except Exception as e:
        raise DeviceConfigUnreadable(f"{path}: {type(e).__name__}") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise DeviceConfigUnreadable(f"{path}: not a mapping")
    return data


def _rewrite(config: Dict[str, Any]) -> None:
    content = DEVICE_CONFIG_HEADER + "\n" + yaml.dump(
        config, default_flow_style=False, sort_keys=False)
    atomic_write_text(_get_config_path(), content)
    _fix_file_ownership(_get_config_path())


def save_device_setting(section: str, key: str, value: Any) -> bool:
    """Save a single device setting to the config store.

    Args:
        section: Config section (e.g., 'lora', 'owner', 'mqtt')
        key: Setting key (e.g., 'modem_preset', 'long_name')
        value: Setting value

    Returns:
        True if saved successfully.
    """
    try:
        # strict: a damaged store is never overwritten from a {} read (r2,
        # pre_existing data loss: lora/owner settings wiped, "saved" said)
        config = _load_strict()
        if section not in config:
            config[section] = {}
        config[section][key] = value

        content = DEVICE_CONFIG_HEADER + "\n" + yaml.dump(
            config, default_flow_style=False, sort_keys=False
        )
        atomic_write_text(_get_config_path(), content)

        # Fix ownership if running under sudo
        _fix_file_ownership(_get_config_path())

        from utils.secret_scrub import is_secret_key
        logger.info("Saved device setting: %s.%s = %s", section, key,
                    "<hidden>" if is_secret_key(key) else value)   # never log a secret
        return True
    except Exception as e:
        logger.error("Failed to save device setting %s.%s: %s", section, key, e)
        return False


def save_device_settings(settings: Dict[str, Dict[str, Any]]) -> bool:
    """Save multiple device settings at once.

    Args:
        settings: Nested dict like {'lora': {'modem_preset': 'LONG_FAST'}}

    Returns:
        True if saved successfully.
    """
    try:
        config = _load_strict()        # never overwrite a damaged store (r2)
        for section, values in settings.items():
            if section not in config:
                config[section] = {}
            config[section].update(values)

        content = DEVICE_CONFIG_HEADER + "\n" + yaml.dump(
            config, default_flow_style=False, sort_keys=False
        )
        atomic_write_text(_get_config_path(), content)
        _fix_file_ownership(_get_config_path())

        logger.info("Saved device settings: %s", list(settings.keys()))
        return True
    except Exception as e:
        logger.error("Failed to save device settings: %s", e)
        return False


def forget_device_settings(section: str, keys) -> List[str]:
    """Remove ``keys`` from ``section``; the keys actually removed (``[]`` =
    nothing stored). Writes ONLY when something was removed: an unreadable
    store is never overwritten here. Raises DeviceConfigUnreadable when the
    file exists but does not parse (its contents are unknown — r1: it was
    read as "nothing stored"), OSError if the rewrite fails."""
    config = _load_strict()
    values = config.get(section)
    if not isinstance(values, dict):
        return []
    removed = [k for k in keys if k in values]
    if not removed:
        return []
    for k in removed:
        values.pop(k)
    if not values:
        config.pop(section)
    _rewrite(config)
    logger.info("Forgot device settings: %s.%s", section, removed)
    return removed


def forget_secret_settings() -> List[str]:
    """Remove EVERY stored secret (``is_secret_key``) from every section —
    MeshForge keeps none (operator 11-24): ``["mqtt.password", ...]``.
    Same write/raise rules as forget_device_settings."""
    from utils.secret_scrub import is_secret_key
    config = _load_strict()
    removed = []
    for section, values in list(config.items()):
        if not isinstance(values, dict):
            continue
        for k in [k for k in values if is_secret_key(k)]:
            values.pop(k)
            removed.append(f"{section}.{k}")
        if not values:
            config.pop(section)
    if removed:
        _rewrite(config)
        logger.info("Forgot stored secrets: %s", removed)
    return removed


def _replay_section(config: Dict[str, Any], name: str,
                    results: List[str]) -> Tuple[Dict[str, Any], bool]:
    """A section to replay: absent/bare -> ({}, True); a mapping -> itself;
    any other shape is NAMED in results and fails the replay (it raised
    AttributeError, read by the TUI as "Restart failed")."""
    section = config.get(name)
    if section is None:
        return {}, True
    if isinstance(section, dict):
        return section, True
    results.append(f"{name}: not a settings list — NOT re-applied")
    return {}, False


def apply_saved_config(cli=None) -> Tuple[bool, str]:
    """Re-apply all saved device settings via meshtastic CLI.

    Should be called after meshtasticd restart to restore device config.

    Args:
        cli: MeshtasticCLI instance (auto-created if None)

    Returns:
        Tuple of (all_succeeded: bool, summary_message: str)
    """
    try:
        config = load_device_config()
    except DeviceConfigUnreadable as e:
        return False, f"Saved device settings could not be read ({e}) — NOT re-applied"
    except OSError as e:
        return False, (f"Saved device settings could not be read "
                       f"({type(e).__name__}) — NOT re-applied")
    if not config:
        return True, "No saved device settings to apply"

    if cli is None:
        try:
            from core.meshtastic_cli import get_cli
            cli = get_cli()
        except Exception as e:
            return False, f"Cannot create CLI: {e}"

    results = []
    all_ok = True

    # LoRa and MQTT in ONE write, read back: a second write would land in the
    # radio's own restart. (result line, radio key, value)
    prefs = []
    lora, ok = _replay_section(config, 'lora', results)
    all_ok = all_ok and ok
    for name in ('modem_preset', 'channel_num', 'region', 'hop_limit'):
        if name in lora and (lora[name] or name in ('channel_num', 'hop_limit')):
            prefs.append((name, f'lora.{name}', str(lora[name])))
    mqtt, ok = _replay_section(config, 'mqtt', results)
    all_ok = all_ok and ok
    if 'enabled' in mqtt:
        prefs.append(('mqtt.enabled', 'mqtt.enabled', 'true' if mqtt['enabled'] else 'false'))
    if mqtt.get('address'):
        prefs.append(('mqtt.address', 'mqtt.address', str(mqtt['address'])))

    # Apply owner settings
    owner, ok = _replay_section(config, 'owner', results)
    all_ok = all_ok and ok
    if owner.get('long_name'):
        ok = _apply_owner(cli, owner['long_name'], short=False)
        results.append(f"long_name={owner['long_name']}: {'OK' if ok else 'FAILED'}")
        all_ok = all_ok and ok

    if owner.get('short_name'):
        ok = _apply_owner(cli, owner['short_name'], short=True)
        results.append(f"short_name={owner['short_name']}: {'OK' if ok else 'FAILED'}")
        all_ok = all_ok and ok

    if prefs:
        from utils.radio_config_write import NOT_STORED, STORED, cli_runner, write_prefs
        try:
            write = write_prefs(cli_runner(cli), [(key, value) for _, key, value in prefs],
                                wait_for_radio=True)
        except KeyboardInterrupt:
            results.append("Stopped: the LoRa and MQTT settings may or may not be on the radio")
            return False, "\n".join(results)
        word = {STORED: "OK", NOT_STORED: "FAILED (the radio has something else)"}
        for (label, _, value), row in zip(prefs, write.rows):
            results.append(f"{label}={value}: "
                           f"{word.get(row.state, 'UNKNOWN (could not be read back)')}")
        if write.error and not write.stored:
            results.append(f"The meshtastic program said: {write.error}")
        all_ok = all_ok and write.stored

    summary = "\n".join(results) if results else "No settings to apply"
    return all_ok, summary


def _apply_owner(cli, name: str, short: bool = False) -> bool:
    """Apply owner name setting."""
    flag = '--set-owner-short' if short else '--set-owner'
    for attempt in range(2):
        result = cli.run([flag, name])
        if result.success:
            time.sleep(0.3)
            return True
        if attempt == 0:
            time.sleep(1)
    return False


def _fix_file_ownership(path: Path) -> None:
    """Fix ownership of config file when running under sudo."""
    sudo_user = os.environ.get('SUDO_USER', '')
    if not sudo_user or sudo_user == 'root' or '/' in sudo_user or '..' in sudo_user:
        return
    try:
        import pwd
        pw = pwd.getpwnam(sudo_user)
        if path.exists() and path.stat().st_uid == 0:
            os.chown(str(path), pw.pw_uid, pw.pw_gid)
    except (KeyError, OSError):
        pass
