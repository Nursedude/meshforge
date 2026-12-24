"""The mesh bot's own system account (SEC-3, operator 2026-12-24).

The bot reads text from strangers over the radio. Run under the operator's
login it can use whatever that login can, which on a Pi is usually sudo
without a password. So it gets an account of its own: no login, no sudo, no
home, code it cannot change. It writes only ``data/`` and ``logs/``.
``config.ini`` stays the operator's to edit; the bot can only read it.

First done by hand on one box and proven there (heard, answered, reply
received by four radios), then written here so every install gets it.

Two things follow the box, not a list kept here:

* The radio decides the groups: USB needs ``dialout``, Bluetooth
  ``bluetooth``, TCP none.
* The bot writes default sections into ``config.ini`` when one is missing.
  It can no longer do that, so ``fill_config`` does it first, with the
  defaults read from the INSTALLED bot's own ``modules/settings.py``.
"""
import ast
import configparser
import grp
import logging
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, NamedTuple, Optional, Tuple

logger = logging.getLogger(__name__)

ACCOUNT = "meshbot"
DROPIN_NAME = "20-own-account.conf"
WRITABLE = ("data", "logs")
UNIT_DIR = "/etc/systemd/system"
_GROUP_FOR = {"serial": "dialout", "ble": "bluetooth"}
_NO_LOGIN = {"/usr/sbin/nologin", "/sbin/nologin", "/bin/false",
             "/usr/bin/false"}
_GROUPS_LINE = re.compile(r"^SupplementaryGroups=(.*)$", re.M)
_WANTED = re.compile(r"^if '([^']+)' not in config:", re.M)
_ANY_WANTED = re.compile(r"^\s*(?:el)?if\b.*\bnot in config\b", re.M)
_DEFAULTS = re.compile(r"^\s+config\['([^']+)'\] = (\{.*\})\s*$", re.M)


class BotAccountError(RuntimeError):
    """A step failed; the message says which, in words for a dialog."""


def _run(cmd: List[str], timeout: int = 60) -> None:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise BotAccountError(f"{cmd[0]}: {e}") from e
    if r.returncode != 0:
        raise BotAccountError(
            f"{cmd[0]} failed: {(r.stderr or r.stdout).strip()[:300]}")


# ---------------------------------------------------------------- config.ini

def _read_config(path: Path) -> configparser.ConfigParser:
    cfg = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        with open(path, encoding="utf-8") as f:
            cfg.read_file(f)
    except (OSError, UnicodeDecodeError, configparser.Error) as e:
        raise BotAccountError(f"cannot read {path}: {e}") from e
    return cfg


def _refuse_links(root: Path) -> None:
    """A chown changes a link, not what it points to, and the bot cannot see
    a target under /home: say so instead of leaving it locked out."""
    for name in WRITABLE + ("config.ini",):
        if (root / name).is_symlink():
            raise BotAccountError(
                f"{root / name} is a link. The bot's account cannot use it; "
                "put the real file or folder there")


def fill_config(bot_dir: str, create: bool = False) -> List[str]:
    """Add the sections the installed bot would add itself; return them.

    Appends, so the operator's comments and values stay as they are. Only a
    move or install may ``create`` a missing or blank file from the template:
    a restart that did would put the bot on the template's radio."""
    root = Path(bot_dir)
    config, template = root / "config.ini", root / "config.template"
    _refuse_links(root)
    added: List[str] = []
    try:
        is_new = not config.exists()
        if create and template.is_file() and (
                is_new or not config.read_bytes().strip()):
            shutil.copyfile(template, config)
            if is_new:
                owner = root.stat()
                os.chown(config, owner.st_uid, owner.st_gid)
            added.append("the whole file, from config.template")
    except OSError as e:
        raise BotAccountError(f"cannot create {config}: {e}") from e
    have = set(_read_config(config).sections())
    for name in ("interface", "general"):
        if name not in have:
            raise BotAccountError(
                f"config.ini has no [{name}] section and the bot needs one; "
                "copy it from config.template")
    settings = root / "modules" / "settings.py"
    try:
        source = settings.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise BotAccountError(f"cannot read {settings}: {e}") from e
    wanted = _WANTED.findall(source)
    if len(wanted) != len(_ANY_WANTED.findall(source)):
        # Reading "nothing missing" from code we no longer understand would
        # start a bot that dies on its first missing section.
        raise BotAccountError(
            f"this version of the bot checks config.ini in a way MeshForge "
            f"does not understand ({settings})")
    missing = [s for s in dict.fromkeys(wanted) if s not in have]
    if not missing:
        return added
    defaults: Dict[str, dict] = {}
    for name, literal in _DEFAULTS.findall(source):
        if name in missing and name not in defaults:
            try:
                defaults[name] = ast.literal_eval(literal)
            except (ValueError, SyntaxError):
                continue
    unknown = [s for s in missing if s not in defaults]
    if unknown:
        raise BotAccountError(
            f"config.ini has no [{unknown[0]}] section and the bot needs one; "
            "copy it from config.template")
    text = "".join(
        f"\n[{name}]\n" + "".join(f"{k} = {v}\n"
                                  for k, v in defaults[name].items())
        for name in missing)
    try:
        with open(config, "a", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        raise BotAccountError(f"cannot write {config}: {e}") from e
    return added + missing


def _group_exists(name: str) -> bool:
    try:
        grp.getgrnam(name)
        return True
    except KeyError:
        return False


def radio_groups(config_path: Path) -> List[str]:
    """The groups the configured radios need. Raises if it cannot be read:
    "no groups" would be a guess that locks a USB radio out."""
    cfg = _read_config(config_path)
    groups = set()
    for section in cfg.sections():
        if not section.startswith("interface"):
            continue
        # [interface] is always on; [interface2..9] only when enabled.
        if section != "interface" and cfg.get(
                section, "enabled", fallback="False").strip().lower() \
                not in ("1", "yes", "true", "on"):
            continue
        kind = cfg.get(section, "type", fallback="serial").strip().lower()
        if kind in _GROUP_FOR:
            groups.add(_GROUP_FOR[kind])
    missing = sorted(g for g in groups if not _group_exists(g))
    if missing:
        raise BotAccountError(
            f"this system has no '{missing[0]}' group, which the radio needs")
    return sorted(groups)


# ------------------------------------------------------------------ the unit

def dropin_text(bot_dir: str, groups: List[str]) -> str:
    """The systemd drop-in that puts the bot in its own account."""
    extra = f"SupplementaryGroups={' '.join(groups)}\n" if groups else ""
    paths = " ".join(f"{bot_dir}/{d}" for d in WRITABLE)
    return (
        "# Written by MeshForge (Extensions > Meshing Around). The bot reads\n"
        "# text from strangers, so it runs as its own account: no sudo, no\n"
        "# home, code it cannot change. Groups follow the radio type in\n"
        "# config.ini: after changing it by hand, restart the bot from that\n"
        "# menu, not with systemctl.\n"
        "[Service]\n"
        f"User={ACCOUNT}\nGroup={ACCOUNT}\n{extra}"
        "NoNewPrivileges=yes\nCapabilityBoundingSet=\n"
        f"ProtectSystem=strict\nReadWritePaths={paths}\n"
        "ProtectHome=yes\nPrivateTmp=yes\nProtectKernelTunables=yes\n"
        "ProtectKernelModules=yes\nProtectControlGroups=yes\n"
        "RestrictSUIDSGID=yes\n")


def dropin_path(service: str, unit_dir: str = UNIT_DIR) -> Path:
    return Path(unit_dir) / f"{service}.service.d" / DROPIN_NAME


def write_dropin(bot_dir: str, service: str,
                 unit_dir: str = UNIT_DIR) -> bool:
    """Write the drop-in for the radio in config.ini. True = it changed."""
    text = dropin_text(bot_dir, radio_groups(Path(bot_dir) / "config.ini"))
    path = dropin_path(service, unit_dir)
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o644)
    _run(["systemctl", "daemon-reload"], timeout=30)
    return True


# ----------------------------------------------------- account and ownership

def ensure_account(bot_dir: str) -> None:
    """Create the account, or accept one that really has no login or sudo.

    The bot's upstream installer makes a ``meshbot`` with a login shell; that
    is not the account our dialogs describe, so it is named, not accepted."""
    try:
        entry = pwd.getpwnam(ACCOUNT)
    except KeyError:
        _run(["useradd", "--system", "--user-group", "--no-create-home",
              "--home-dir", bot_dir, "--shell", "/usr/sbin/nologin", ACCOUNT])
        return
    if entry.pw_shell not in _NO_LOGIN:
        raise BotAccountError(
            f"an account named '{ACCOUNT}' already exists and can log in "
            f"(shell {entry.pw_shell or 'default'}). Set its shell to "
            "/usr/sbin/nologin, or rename it, then try again")
    try:
        admins = grp.getgrnam("sudo").gr_mem
    except KeyError:
        admins = []
    if entry.pw_uid == 0 or ACCOUNT in admins:
        raise BotAccountError(
            f"the existing '{ACCOUNT}' account can become root. Take it out "
            "of the sudo group, then try again")


def _code_entries(root: Path) -> List[str]:
    """Everything in the bot folder that is neither its data nor its config."""
    return sorted(str(p) for p in root.iterdir()
                  if p.name not in WRITABLE + ("config.ini",))


def set_ownership(bot_dir: str, operator: str) -> None:
    """Code root's, data the bot's, config.ini the operator's.

    ``data/`` and ``logs/`` never pass through root: an update runs this on a
    live bot. ``chown -h``: the bot can plant links in there, and they must
    never redirect a chown run by root."""
    root = Path(bot_dir)
    _refuse_links(root)
    code = _code_entries(root)
    _run(["chown", "root:root", bot_dir])
    _run(["chmod", "go-w", bot_dir])
    if code:
        _run(["chown", "-hR", "root:root", "--"] + code, timeout=120)
        _run(["chmod", "-R", "go-w", "--"] + code, timeout=120)
    for d in WRITABLE:
        (root / d).mkdir(exist_ok=True)
        _run(["chown", "-hR", f"{ACCOUNT}:{ACCOUNT}", f"{bot_dir}/{d}"])
    config = root / "config.ini"
    if config.exists():
        _run(["chown", "-h", f"{_config_owner(config, operator)}:{ACCOUNT}",
              str(config)])
        _run(["chmod", "640", str(config)])


def _config_owner(config: Path, operator: str) -> str:
    """Who may edit config.ini: its present owner if that is a person, else
    the operator, else root."""
    try:
        name = pwd.getpwuid(config.lstat().st_uid).pw_name
    except KeyError:
        name = "root"
    if name not in ("root", ACCOUNT):
        return name
    try:
        pwd.getpwnam(operator)
        return operator
    except KeyError:
        return "root"


class Before(NamedTuple):
    """What the box looked like before a move, for the way back. Owners are
    kept for the folder and each entry in it, not for files deeper down."""
    owners: Dict[str, Tuple[int, int]]
    config_mode: Optional[int]
    dropin: Optional[str]
    added: Tuple[str, ...] = ()          # sections fill_config wrote


def snapshot(bot_dir: str, service: str, unit_dir: str = UNIT_DIR) -> Before:
    root, owners = Path(bot_dir), {}
    st = root.stat()
    owners[str(root)] = (st.st_uid, st.st_gid)
    for p in sorted(root.iterdir()):
        st = p.lstat()
        owners[str(p)] = (st.st_uid, st.st_gid)
    config, path = root / "config.ini", dropin_path(service, unit_dir)
    return Before(
        owners,
        config.stat().st_mode & 0o777 if config.exists() else None,
        path.read_text(encoding="utf-8") if path.exists() else None)


def restore(before: Before, bot_dir: str, service: str,
            unit_dir: str = UNIT_DIR) -> None:
    """Put back the owners, the config mode and the drop-in."""
    path = dropin_path(service, unit_dir)
    if before.dropin is None:
        path.unlink(missing_ok=True)
    else:
        path.write_text(before.dropin, encoding="utf-8")
    for name, (uid, gid) in before.owners.items():
        # The folder itself alone; each entry in it with its contents.
        flag = [] if name == bot_dir else ["-hR"]
        _run(["chown"] + flag + [f"{uid}:{gid}", "--", name], timeout=120)
    config = Path(bot_dir) / "config.ini"
    if before.config_mode is not None and config.exists():
        os.chmod(config, before.config_mode)
    _run(["systemctl", "daemon-reload"], timeout=30)


# --------------------------------------------------------------- the actions

def apply(bot_dir: str, service: str, operator: str,
          unit_dir: str = UNIT_DIR) -> Before:
    """Give the bot its account, or raise with everything put back.

    The caller stops the bot first and starts it after. Returns what
    ``restore`` needs if the bot then does not stay up."""
    try:
        before = snapshot(bot_dir, service, unit_dir)
    except OSError as e:
        raise BotAccountError(f"cannot read the bot folder: {e}") from e
    # These can refuse, and change nothing but add missing config sections.
    before = before._replace(added=tuple(fill_config(bot_dir, create=True)))
    radio_groups(Path(bot_dir) / "config.ini")
    ensure_account(bot_dir)
    try:
        set_ownership(bot_dir, operator)
        write_dropin(bot_dir, service, unit_dir)
    except (BotAccountError, OSError) as e:
        try:
            restore(before, bot_dir, service, unit_dir)
        except (BotAccountError, OSError) as undo:
            raise BotAccountError(
                f"{e}. Putting the old setup back ALSO failed: {undo}") from e
        raise BotAccountError(str(e)) from e
    return before


def refresh(bot_dir: str, service: str, unit_dir: str = UNIT_DIR) -> bool:
    """After a config change or an update: fill in new sections and match the
    groups to the radio. Leaves an install that was never moved alone."""
    if not dropin_path(service, unit_dir).exists():
        return False
    filled = fill_config(bot_dir)
    return write_dropin(bot_dir, service, unit_dir) or bool(filled)


def problem(bot_dir: str, service: str,
            unit_dir: str = UNIT_DIR) -> Optional[str]:
    """Why a moved bot cannot run, if its account is the reason."""
    path = dropin_path(service, unit_dir)
    if not path.exists():
        return None
    config = Path(bot_dir) / "config.ini"
    try:
        st = config.stat()
        gid = grp.getgrnam(ACCOUNT).gr_gid
    except (OSError, KeyError) as e:
        return f"config.ini or the bot's account is missing ({e})"
    if not (st.st_mode & 0o004 or (st.st_gid == gid and st.st_mode & 0o040)):
        return "the bot cannot read config.ini"
    try:
        have = _GROUPS_LINE.findall(path.read_text(encoding="utf-8"))
        if " ".join(have).split() != radio_groups(config):
            return "the radio type changed; the bot lacks access to it"
    except (BotAccountError, OSError) as e:
        return str(e)
    return None


def runs_as(service: str, unit_dir: str = UNIT_DIR
            ) -> Tuple[Optional[str], Optional[bool]]:
    """(user, moved by us) as systemd sees it; (None, None) = unknown.

    The name alone is not enough: upstream's installer makes a ``meshbot``
    that can rewrite the bot's code. Ours is the name AND our drop-in."""
    try:
        r = subprocess.run(
            ["systemctl", "show", service, "-p", "User", "-p", "LoadState"],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning("could not read the bot's account: %s", e)
        return None, None
    props = dict(line.split("=", 1) for line in r.stdout.splitlines()
                 if "=" in line)
    if r.returncode != 0 or props.get("LoadState") != "loaded":
        return None, None
    user = props.get("User") or "root"
    return user, user == ACCOUNT and dropin_path(service, unit_dir).exists()
