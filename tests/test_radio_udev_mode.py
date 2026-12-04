"""SEC-3/A (2026-12-04): radio udev rules must be GROUP-scoped, never world-open.

Two of the three writers of 99-meshtastic.rules — the installer heredoc and
DeviceScanner.generate_udev_rules() — granted MODE="0666" (the third,
setup_permissions.sh, was already 0660 and is pinned here too): any local user could
open the radio (TX on the air, read its traffic, reflash an ESP32 over USB).
The 99- file also runs AFTER the meshtasticd package's 60-meshtasticd.rules
(spidev GROUP="spi" MODE="0660"), so it WIDENED a correct stock default.

Measured 2026-12-04 across 11 boxes before tightening (ls -l /dev + ps + id):
every opener is root, the package's `meshtasticd` user (in dialout AND spi), or
the operator user running rnsd for RNodes (in dialout; the installer grants
dialout,plugdev). moc4/lehua already ran 0660 with no 0666 file. So 0660 +
GROUP loses no consumer — and the group-grant pin below keeps it that way.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT / "src"))

INSTALL = _ROOT / "scripts" / "install_noc.sh"

_MODE = re.compile(r'MODE="([0-7]{3,4})"')
_GROUP = re.compile(r'GROUP="([^"]+)"')


def _installer_rules() -> list[str]:
    lines = INSTALL.read_text().splitlines()
    i = next(n for n, l in enumerate(lines) if "<< 'UDEV_RULES'" in l)
    j = next(n for n in range(i + 1, len(lines)) if lines[n] == "UDEV_RULES")
    return [l for l in lines[i + 1:j] if l.strip() and not l.lstrip().startswith("#")]


def _scanner_rules() -> list[str]:
    from utils.device_scanner import DeviceScanner
    text = DeviceScanner().generate_udev_rules()
    return [l for l in text.splitlines() if l.strip() and not l.lstrip().startswith("#")]


def _assert_group_scoped(rules: list[str], who: str) -> None:
    assert rules, f"{who}: no rules found — the extractor is blind, not the rules clean"
    for rule in rules:
        m = _MODE.search(rule)
        assert m, f"{who}: rule without MODE (inherits who-knows-what): {rule}"
        mode = int(m.group(1), 8)
        assert mode & 0o007 == 0, f"{who}: grants OTHER access ({m.group(1)}): {rule}"
        assert mode & 0o060 == 0o060, f"{who}: group cannot read+write ({m.group(1)}): {rule}"
        assert _GROUP.search(rule), f"{who}: MODE without GROUP: {rule}"


def test_installer_udev_rules_are_group_scoped():
    _assert_group_scoped(_installer_rules(), "install_noc.sh")


def test_device_scanner_udev_rules_are_group_scoped():
    _assert_group_scoped(_scanner_rules(), "DeviceScanner.generate_udev_rules")


def test_installer_spidev_rule_matches_the_meshtasticd_package():
    """meshtasticd's own 60-meshtasticd.rules says spidev GROUP="spi"; ours
    runs later and must not move the device to a group its user lacks."""
    spi = [r for r in _installer_rules() if 'SUBSYSTEM=="spidev"' in r]
    assert spi, "installer no longer writes a spidev rule — update this pin deliberately"
    for r in spi:
        assert 'GROUP="spi"' in r, r


def _phase4_preview(tmp_path, *extra, scrub_user=False) -> tuple[int, str]:
    """The REAL installer's --dry-run, cut to phase 4 (meshtasticd). Behaviour,
    not text: a text match passed with the grant commented out or prefixed by
    `$INSTALL_RNS &&` (Fable r2, 2026-12-04, both reproduced)."""
    from tests.test_honesty_invariants import _run_installer_dry_run
    p = _run_installer_dry_run(tmp_path, *extra, scrub_user=scrub_user)
    out = p.stdout
    i = out.find("[4/8]")
    j = out.find("[5/8]", i)
    return p.returncode, out[i:j if j != -1 else len(out)] if i != -1 else ""


def test_installer_grants_and_creates_groups_before_rules_even_without_rns(tmp_path):
    """0660 is only safe if (a) the operator is IN every serial group the
    rules use, whatever the RNS flag says (review r1: the grant lived only in
    `if $INSTALL_RNS`), and (b) every other group EXISTS before the rules —
    udev drops an unknown GROUP and the SPI HAT goes root-only."""
    import pwd, os
    rc, phase4 = _phase4_preview(tmp_path, "--skip-rns")
    assert rc == 0, f"dry-run aborted: {phase4[-400:]}"
    assert phase4, "dry-run never reached phase 4 — the preview is blind, not clean"
    # "Before the rules" is judged STRUCTURALLY: the grants must be phase 4's
    # LEADING actions, ahead of every other line. A marker-based order was
    # blind on any box that already has 99-meshtastic.rules (the write is then
    # not previewed) — Fable r3 reproduced a moved-after-the-rules grant
    # passing here. The leading run may hold only grant actions and warnings.
    body = [re.sub(r"\x1b\[[0-9;]*m", "", l).strip()
            for l in phase4.splitlines()[1:]]
    body = [l for l in body if l]
    lead = []
    for l in body:
        if "would: groupadd" in l or "would: usermod" in l or l.startswith("⚠"):
            lead.append(l)
        else:
            break
    assert len(lead) < len(body), f"phase 4 shows nothing after the grants: {body}"
    # The rules block prints in BOTH branches ("Creating udev rules" when the
    # file is absent, "Keeping existing …" when present), so "the grants lead
    # phase 4" means "the grants precede the rules" on every box, whatever
    # /etc holds — the order is no longer box-dependent (Fable r3/r4).
    block = next((n for n, l in enumerate(body)
                  if l.startswith("Creating udev rules") or l.startswith("Keeping existing")), None)
    assert block is not None, f"rules block printed nothing: {body[:10]}"
    assert block >= len(lead), "rules block inside the grant lead?"
    me = pwd.getpwuid(os.getuid()).pw_name
    groups = {_GROUP.search(r).group(1) for r in _installer_rules()}
    serial = {_GROUP.search(r).group(1) for r in _installer_rules()
              if 'SUBSYSTEM=="tty"' in r or 'SUBSYSTEM=="usb"' in r}
    for g in serial:
        assert any(re.search(rf"would: usermod -aG {g} {me}$", l) for l in lead), \
            f"operator not granted {g!r} before anything else in phase 4: {body[:8]}"
    for g in groups - serial:
        assert any(re.search(rf"would: groupadd .*\b{g}$", l) for l in lead), \
            f"group {g!r} not created before anything else in phase 4: {body[:8]}"


def test_preview_branches_like_the_real_box_and_names_a_kept_open_file(tmp_path):
    """The preview must say what a real run on THIS box will do: write when the
    file is absent; otherwise keep it — and, if the kept file is world-open,
    say so (an upgraded box was silently left at 0666; a sandboxed path made
    the preview promise a rewrite that never happens — Fable r4). Correct in
    both ambient states: the assertion follows the real /etc, not a guess."""
    rc, phase4 = _phase4_preview(tmp_path, "--skip-rns")
    assert rc == 0, phase4[-400:]
    real = Path("/etc/udev/rules.d/99-meshtastic.rules")
    if real.exists():
        assert f"Keeping existing {real} (not rewritten)" in phase4
        assert "Creating udev rules" not in phase4, "previewed a rewrite a real run skips"
        is_open = "0666" in real.read_text(errors="replace")
        assert ("opens radios to every local user" in phase4) == is_open, \
            "kept-file warning must fire exactly when the kept file is world-open"
    else:
        assert "Creating udev rules" in phase4 and "Keeping existing" not in phase4


def test_rules_path_is_the_real_udev_dir_and_written_only_when_absent():
    """Text pins for two CONSTANTS no preview can see (Fable r4 survivors): a
    typo'd dir never reaches udev; `${VAR:-…}` would let the environment
    redirect a root write; an unconditional write breaks SECURITY.md's
    "never rewrites an existing file"."""
    text = INSTALL.read_text()
    assert re.search(r'^UDEV_RULES_FILE="/etc/udev/rules\.d/99-meshtastic\.rules"(\s|$)',
                     text, re.M), "rules path changed or made env-overridable"
    assert len(re.findall(r"^\s*UDEV_RULES_FILE=", text, re.M)) == 1, \
        "UDEV_RULES_FILE reassigned (sandboxing it made the preview lie)"
    assert 'if [[ ! -f "$UDEV_RULES_FILE" ]]; then' in text, "absent-only guard gone"


def test_unresolvable_operator_stops_before_any_rule_is_written(tmp_path):
    """`exit 1` inside "$(resolve_operator_user)" only killed the subshell:
    the preview printed `would: usermod -aG dialout ` (empty user) and
    carried on into the rules (Fable r2, reproduced with USER=root)."""
    import subprocess, os
    env = dict(os.environ, HOME=str(tmp_path), USER="root")
    env.pop("SUDO_USER", None)
    env.pop("MF_DRY_RUN", None)
    p = subprocess.run(["bash", str(INSTALL), "--dry-run", "--skip-rns"],
                       capture_output=True, text=True, timeout=240,
                       stdin=subprocess.DEVNULL, cwd=str(_ROOT), env=env)
    phase4 = p.stdout[p.stdout.find("[4/8]"):] if "[4/8]" in p.stdout else ""
    assert phase4, f"never reached phase 4 (rc={p.returncode}) — cannot judge: {p.stdout[-400:]}"
    assert p.returncode != 0, "an unresolvable operator must stop the install"
    assert "would:" not in phase4, "phase 4 acted with no operator resolved"


def test_no_world_open_mode_anywhere_in_a_udev_writer():
    """The heredoc scan only sees ONE heredoc: a second writer elsewhere in the
    installer passed every test (Fable r2, reproduced). Ban the literal in
    every MeshForge file that writes udev rules."""
    for f in (INSTALL, _ROOT / "scripts" / "setup_permissions.sh",
              _ROOT / "src" / "utils" / "device_scanner.py"):
        hits = [n for n, l in enumerate(f.read_text().splitlines(), 1)
                # `:=` is udev's final assignment; `\"` is a rule echoed
                # from a shell double-quoted string (Fable r3, both reproduced)
                for m in re.finditer(r'MODE\s*:?=\s*\\?"([0-7]{3,4})\\?"', l)
                if int(m.group(1), 8) & 0o007]
        assert not hits, f"{f.name}: world-accessible MODE at lines {hits}"


def test_setup_permissions_udev_rules_are_group_scoped():
    """The THIRD writer of 99-meshtastic.rules (src/installer/meshtasticd.py
    runs it). Already 0660 — pinned so it cannot regress unseen."""
    lines = (_ROOT / "scripts" / "setup_permissions.sh").read_text().splitlines()
    i = next(n for n, l in enumerate(lines) if "99-meshtastic.rules << 'EOF'" in l)
    j = next(n for n in range(i + 1, len(lines)) if lines[n] == "EOF")
    _assert_group_scoped(
        [l for l in lines[i + 1:j] if l.strip() and not l.lstrip().startswith("#")],
        "setup_permissions.sh")


def test_setup_permissions_creates_groups_before_granting_or_writing_rules():
    """It created gpio/spi/i2c LAST: the usermod (fails whole on one missing
    group, swallowed by `|| true`) and the udev trigger ran first (Fable r3).
    Executable lines only, so a commented-out groupadd cannot satisfy it."""
    code = [l.strip() for l in
            (_ROOT / "scripts" / "setup_permissions.sh").read_text().splitlines()
            if l.strip() and not l.lstrip().startswith("#")]
    first = {k: next((n for n, l in enumerate(code) if l.startswith(k)), None)
             for k in ("usermod", "cat > /etc/udev", "udevadm trigger")}
    assert None not in first.values(), f"setup_permissions.sh changed shape: {first}"
    for g in ("gpio", "spi", "i2c"):
        at = next((n for n, l in enumerate(code)
                   if re.match(rf"groupadd\b.*\b{g}$", l)), None)
        assert at is not None and at < min(first.values()), \
            f"group {g!r} not created before usermod/rules/trigger"
