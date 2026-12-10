"""The reboot's PACKAGE rides in the headline, everywhere it is read (12-10).

Follow-up to the 12-09 dbus fix (``test_reboot_pending_names_packages``): the
probe named the package only past the headline, and mini's brief truncates a
condition line at ~150 chars — so the live brief read "Reboot pending (not
the kernel — …" and the package ("requested by: dbus") was cut off. Three
more places told the old story:

  * the headline itself → now "Reboot pending for dbus (…)";
  * the TUI Update Readiness screen (``fleet_platform.reboot_owed``) said
    "set by a package, not necessarily the kernel" without naming it — it
    now reads the SAME ``.pkgs`` reader the probe uses (one implementation,
    hfm #5);
  * the mini escalation rule annotation (both role seeds) still said "Fix:
    schedule a clean reboot" — the kernel story — under a dbus condition.
"""

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(_HERE, "..", "src", "launcher_tui"))
sys.path.insert(0, os.path.join(_HERE, "..", "src"))
sys.path.insert(0, _HERE)

import utils.fleet_platform as fp                                  # noqa: E402
import utils.watchdog_probes_env as wpe                            # noqa: E402
from utils.watchdog_probes_env import probe_kernel_reboot_pending  # noqa: E402

RUN = "6.18.65+rpt-rpi-2712"
REPO = Path(_HERE).parent
SEEDS = ("fleet_gateway", "federator")


def _setup(tmp_path, modules=(RUN,), pkgs=None):
    mods = tmp_path / "modules"
    mods.mkdir()
    for name in modules:
        (mods / name).mkdir()
    (tmp_path / "boot").mkdir()
    flag = tmp_path / "reboot-required"
    flag.write_text("*** System restart required ***\n")
    if pkgs is not None:
        Path(str(flag) + ".pkgs").write_text(pkgs)
    return {"modules_dir": str(mods), "boot_dir": str(tmp_path / "boot"),
            "reboot_required_path": str(flag),
            "state_path": str(tmp_path / "krb.json"),
            "running_release": RUN}


def _fire(kw):
    assert probe_kernel_reboot_pending(**kw) is None      # debounce tick 1
    sig = probe_kernel_reboot_pending(**kw)
    assert sig is not None and sig.cls == "kernel_reboot_pending"
    assert sig.subject == RUN
    return sig


def _headline(sig):
    return sig.detail.split(" — /", 1)[0]


# ── (a) the package is in the headline ──────────────────────────────────────

def test_the_package_is_named_in_the_headline(tmp_path):
    sig = _fire(_setup(tmp_path, pkgs="dbus\n"))
    assert sig.detail.startswith("Reboot pending for dbus (not the kernel")


def test_the_package_survives_the_brief_truncation(tmp_path):
    """The live brief cut the line at ~150 chars after the class + subject
    prefix; the package must sit well inside the first 60 chars of detail."""
    sig = _fire(_setup(tmp_path, pkgs="dbus\n"))
    assert "dbus" in sig.detail[:60]


def test_a_long_list_is_capped_in_the_headline_not_the_detail(tmp_path):
    names = [f"pkg{i:02d}" for i in range(12)]
    sig = _fire(_setup(tmp_path, pkgs="\n".join(names) + "\n"))
    head = sig.detail[:sig.detail.index("(")]
    assert head == "Reboot pending for pkg00, pkg01, pkg02 +9 more "
    # the reasons part still carries the longer list (detail cap = 8)
    assert "pkg07 +4 more" in sig.detail


@pytest.mark.parametrize("pkgs", [None, "\n \n"])
def test_no_listed_packages_means_no_for_clause(tmp_path, pkgs):
    sig = _fire(_setup(tmp_path, pkgs=pkgs))
    assert sig.detail.startswith("Reboot pending (no newer same-flavor kernel installed; requester not listed")


def test_an_unreadable_pkgs_file_means_no_for_clause(tmp_path, monkeypatch):
    kw = _setup(tmp_path, pkgs="dbus\n")
    monkeypatch.setattr(fp, "read_reboot_required_pkgs",
                        lambda path: (None, "unreadable"))
    sig = _fire(kw)
    assert sig.detail.startswith("Reboot pending (no newer same-flavor kernel installed; requester not read")
    assert ".pkgs unreadable" in sig.detail


def test_a_newer_kernel_keeps_the_kernel_headline(tmp_path):
    sig = _fire(_setup(tmp_path, modules=(RUN, "6.18.70+rpt-rpi-2712"),
                       pkgs="linux-image-rpi-2712\n"))
    assert sig.detail.startswith("Kernel reboot pending")


def test_a_blind_kernel_leg_still_names_the_package(tmp_path):
    kw = _setup(tmp_path, modules=(), pkgs="dbus\n")
    sig = _fire(kw)
    assert sig.detail.startswith("Reboot pending for dbus (kernel not observed")


# ── (c) one reader, shared by the probe and the TUI ─────────────────────────

def test_the_probe_reads_pkgs_through_the_shared_reader(tmp_path, monkeypatch):
    """hfm #5: one implementation. The probe resolves the reader off
    fleet_platform at call time, so patching it there changes the probe."""
    calls = []

    def fake(path):
        calls.append(path)
        return ["libc6"], "listed"

    monkeypatch.setattr(fp, "read_reboot_required_pkgs", fake)
    kw = _setup(tmp_path, pkgs="dbus\n")
    sig = _fire(kw)
    assert calls == [kw["reboot_required_path"]]
    assert "libc6" in _headline(sig) and "dbus" not in sig.detail
    assert not hasattr(wpe, "_read_reboot_required_pkgs")


def test_reader_is_tri_state_not_an_empty_list(tmp_path):
    flag = str(tmp_path / "reboot-required")
    assert fp.read_reboot_required_pkgs(flag) == (None, "absent")
    Path(flag + ".pkgs").write_text("\n")
    assert fp.read_reboot_required_pkgs(flag) == (None, "empty")
    Path(flag + ".pkgs").write_text("dbus\nlibc6\ndbus\n")
    assert fp.read_reboot_required_pkgs(flag) == (["dbus", "libc6"], "listed")
    os.chmod(flag + ".pkgs", 0)
    try:
        if os.access(flag + ".pkgs", os.R_OK):
            pytest.skip("running as root — chmod 0 does not deny the read")
        assert fp.read_reboot_required_pkgs(flag) == (None, "unreadable")
    finally:
        os.chmod(flag + ".pkgs", 0o644)


def test_reboot_owed_names_the_package():
    owed, why = fp.reboot_owed(reboot_required_flag=True,
                               running_kernel=RUN, installed_kernels=[RUN],
                               reboot_required_pkgs=(["dbus"], "listed"))
    assert owed is True
    assert "requested by: dbus" in why
    assert "not necessarily the kernel" not in why


@pytest.mark.parametrize("state,said", [("absent", "packages not listed"),
                                        ("empty", "present but empty"),
                                        ("unreadable", ".pkgs unreadable")])
def test_reboot_owed_says_why_it_cannot_name_one(state, said):
    owed, why = fp.reboot_owed(reboot_required_flag=True,
                               running_kernel=RUN, installed_kernels=[RUN],
                               reboot_required_pkgs=(None, state))
    assert owed is True
    assert said in why


def test_reboot_owed_without_pkgs_keeps_its_old_reason():
    owed, why = fp.reboot_owed(reboot_required_flag=True,
                               running_kernel=RUN, installed_kernels=[RUN])
    assert owed is True
    assert "set by a package, not necessarily the kernel" in why


def test_the_tui_update_screen_names_the_package(monkeypatch):
    from handler_test_utils import FakeDialog, make_handler_context
    from handlers.platform_posture import PlatformPostureHandler
    import utils.apt_lists as apt_lists

    real_exists = os.path.exists
    monkeypatch.setattr(os.path, "exists",
                        lambda p: True if p == "/var/run/reboot-required"
                        else real_exists(p))
    monkeypatch.setattr(fp, "read_reboot_required_pkgs",
                        lambda path: (["dbus"], "listed"))
    monkeypatch.setattr(apt_lists, "update_stamp_age_h", lambda path, now: 3)
    monkeypatch.setattr(apt_lists, "apt_lists_scan", lambda path, now: (2, 0))
    dialog = FakeDialog()
    h = PlatformPostureHandler()
    h.set_context(make_handler_context(dialog=dialog))
    monkeypatch.setattr(h, "_installed_kernels", lambda: [os.uname().release])
    monkeypatch.setattr(h, "_pending_count", lambda: 0)
    monkeypatch.setattr(h, "_holds", lambda: [])
    h._show_updates()
    text = dialog.last_msgbox_text
    assert "Reboot:   OWED" in text
    assert "requested by: dbus" in text


# ── (b) the mini escalation annotation tells the right story ───────────────

def _kernel_rule(seed):
    rules = json.loads((REPO / "configs" / f"mini_dudeai_rules.{seed}.json")
                       .read_text())
    rules = rules["rules"] if isinstance(rules, dict) else rules
    (rule,) = [r for r in rules if r.get("id") == "kernel_reboot_pending_any"]
    return rule["annotation"]


@pytest.mark.parametrize("seed", SEEDS)
def test_seed_annotation_does_not_prescribe_the_kernel_fix_for_any_flag(seed):
    ann = _kernel_rule(seed)
    assert "Fix: schedule a clean reboot" not in ann
    assert "one box at a time" in ann
    assert "#69" in ann
    assert "the headline names" in ann       # read the package off the line


def test_both_seeds_carry_one_annotation():
    assert _kernel_rule("fleet_gateway") == _kernel_rule("federator")


# ── review r1 (code-review medium, 12-10) ───────────────────────────────────

def test_r1_no_same_flavour_kernel_is_not_called_newest(tmp_path):
    """r1 important: newer_kernel_installed() is None both for "nothing
    newer" and "nothing comparable" — only the first may say "newest"."""
    owed, why = fp.reboot_owed(reboot_required_flag=True,
                               running_kernel=RUN,
                               installed_kernels=["6.12.75+rpt-rpi-v8"],
                               reboot_required_pkgs=(["dbus"], "listed"))
    assert owed is True
    assert "newest installed" not in why
    assert "kernel not observed" in why


def test_r1_reboot_owed_reasons_use_the_shared_flag_constant(monkeypatch):
    monkeypatch.setattr(fp, "REBOOT_REQUIRED_FLAG", "/run/reboot-required")
    for pkgs in (None, (["dbus"], "listed"), (None, "unreadable")):
        _, why = fp.reboot_owed(reboot_required_flag=True, running_kernel=RUN,
                                installed_kernels=[RUN],
                                reboot_required_pkgs=pkgs)
        assert "/var/run/" not in why, why


# ── review r2 (Fable by running, 12-10): ONE kernel comparator ──────────────
# Same defect kind as r1 (a kernel claim from a comparison that could not see
# the kernel) → the seam: the TUI compared with kernel_version_key (stops at
# the dotted head, so "6.8.0-1060-raspi" == "6.8.0-1061-raspi") while the
# probe used _parse_kernel_release. Now both use fleet_platform's parser.

UBU = "6.8.0-1060-raspi"
UBU_NEW = "6.8.0-1061-raspi"


def test_r2_one_parser_serves_both_consumers():
    assert wpe._parse_kernel_release is fp.parse_kernel_release


def test_r2_ubuntu_build_number_counts_as_newer():
    assert fp.newer_kernel_installed(UBU, [UBU, UBU_NEW]) == UBU_NEW


@pytest.mark.parametrize("pkgs", [None, ([f"linux-image-{UBU_NEW}"], "listed")])
def test_r2_tui_and_probe_agree_on_an_ubuntu_kernel(tmp_path, pkgs):
    owed, why = fp.reboot_owed(reboot_required_flag=True, running_kernel=UBU,
                               installed_kernels=[UBU, UBU_NEW],
                               reboot_required_pkgs=pkgs)
    assert owed is True and UBU_NEW in why
    assert "newest installed" not in why
    kw = _setup(tmp_path, modules=(UBU, UBU_NEW), pkgs="linux-image\n")
    kw["running_release"] = UBU
    assert probe_kernel_reboot_pending(**kw) is None
    assert probe_kernel_reboot_pending(**kw).detail.startswith(
        "Kernel reboot pending")


def test_r2_flag_absent_ubuntu_newer_is_owed_not_current():
    owed, why = fp.reboot_owed(reboot_required_flag=False, running_kernel=UBU,
                               installed_kernels=[UBU, UBU_NEW])
    assert owed is True and UBU_NEW in why


@pytest.mark.parametrize("running,installed", [
    ("weird", ["weird"]),                       # unparseable running release
    (UBU, ["6.8.0-1050-generic"]),              # no same-flavour entry
])
def test_r2_nothing_comparable_is_never_newest(running, installed):
    _, why = fp.reboot_owed(reboot_required_flag=True, running_kernel=running,
                            installed_kernels=installed,
                            reboot_required_pkgs=(["dbus"], "listed"))
    assert "newest installed" not in why
    owed, why = fp.reboot_owed(reboot_required_flag=False,
                               running_kernel=running,
                               installed_kernels=installed)
    assert owed is None, why                     # was False "newest installed"


@pytest.mark.parametrize("name", [
    "linux-image-6.18.65+rpt-rpi-2712", "linux-image-rpi-2712",
    "linux-modules-6.8.0-1060-raspi", "raspi-firmware",
])
def test_r2_a_listed_kernel_package_is_never_not_the_kernel(tmp_path, name):
    sig = _fire(_setup(tmp_path, pkgs=f"dbus\n{name}\n"))
    assert "not the kernel" not in sig.detail
    assert "kernel package listed" in sig.detail
    _, why = fp.reboot_owed(reboot_required_flag=True, running_kernel=RUN,
                            installed_kernels=[RUN],
                            reboot_required_pkgs=([name, "dbus"], "listed"))
    assert "newest installed" not in why and "kernel package listed" in why


@pytest.mark.parametrize("name", ["dbus", "libc6", "linux-base",
                                  "linux-headers-6.18.65+rpt-rpi-2712"])
def test_r2_non_kernel_packages_are_not_kernel(name):
    assert fp.is_kernel_package(name) is False


def test_r2_exactly_the_cap_has_no_plus_zero():
    assert fp.join_reboot_pkgs(["a", "b", "c"], 3) == "a, b, c"
    assert fp.join_reboot_pkgs(["a", "b", "c", "d"], 3) == "a, b, c +1 more"


def test_r2_a_newer_kernel_wins_over_pkgs_in_reboot_owed():
    owed, why = fp.reboot_owed(reboot_required_flag=True,
                               running_kernel="6.18.39+rpt-rpi-2712",
                               installed_kernels=["6.18.39+rpt-rpi-2712",
                                                  RUN],
                               reboot_required_pkgs=(["dbus"], "listed"))
    assert owed is True and RUN in why
    assert "newest installed" not in why


def test_r2_probe_default_flag_is_the_shared_constant(tmp_path, monkeypatch):
    """r3: resolved at CALL time (a def-time default ignored a patch)."""
    kw = _setup(tmp_path, pkgs="zz-test-only-pkg\n")
    monkeypatch.setattr(fp, "REBOOT_REQUIRED_FLAG", kw.pop("reboot_required_path"))
    sig = _fire(kw)
    assert "zz-test-only-pkg" in sig.detail


def test_r2_tui_reads_the_real_reader_at_the_shared_constant(tmp_path,
                                                            monkeypatch):
    """No stubbed reader, no literal path: point the ONE constant at
    tmp_path and the TUI must find the flag and its .pkgs there."""
    from handler_test_utils import FakeDialog, make_handler_context
    from handlers.platform_posture import PlatformPostureHandler
    import utils.apt_lists as apt_lists

    flag = tmp_path / "reboot-required"
    flag.write_text("*** System restart required ***\n")
    Path(str(flag) + ".pkgs").write_text("zz-test-only-pkg\n")
    monkeypatch.setattr(fp, "REBOOT_REQUIRED_FLAG", str(flag))
    monkeypatch.setattr(apt_lists, "update_stamp_age_h", lambda path, now: 3)
    monkeypatch.setattr(apt_lists, "apt_lists_scan", lambda path, now: (2, 0))
    dialog = FakeDialog()
    h = PlatformPostureHandler()
    h.set_context(make_handler_context(dialog=dialog))
    monkeypatch.setattr(h, "_installed_kernels", lambda: [os.uname().release])
    monkeypatch.setattr(h, "_pending_count", lambda: 0)
    monkeypatch.setattr(h, "_holds", lambda: [])
    h._show_updates()
    assert "requested by: zz-test-only-pkg" in dialog.last_msgbox_text
    assert "Reboot:   OWED" in dialog.last_msgbox_text


@pytest.mark.parametrize("seed", SEEDS)
def test_r2_seed_annotation_says_when_the_headline_names_it(seed):
    assert "when .pkgs lists one" in _kernel_rule(seed)


# ── review r3 (Fable by running, 12-10): ONE kernel qualifier ───────────────
# Third round, same kind: "kernel package listed — same release string" was
# chosen BEFORE asking whether the kernel leg compared anything. Seam: the
# whole kernel half of the story is fp.kernel_qualifier(), fed by ONE
# comparison (fp.kernel_comparison) that the probe and the TUI both call.

KPKG = "linux-image-6.18.70+rpt-rpi-2712"


def _blind_probe(tmp_path, **over):
    kw = _setup(tmp_path, modules=(), pkgs=f"{KPKG}\n")
    kw.update(over)
    return _fire(kw) if "running_release" not in over else _fire_any(kw)


def _fire_any(kw):
    assert probe_kernel_reboot_pending(**kw) is None
    sig = probe_kernel_reboot_pending(**kw)
    assert sig is not None
    return sig


def test_r3_blind_probe_with_a_kernel_pkg_never_says_same_release(tmp_path):
    sig = _blind_probe(tmp_path)
    assert "same release string" not in sig.detail
    assert "kernel package listed — kernel not observed" in sig.detail


def test_r3_unparseable_running_with_a_kernel_pkg(tmp_path):
    sig = _blind_probe(tmp_path, running_release="weird")
    assert "same release string" not in sig.detail
    assert "running kernel release unparseable" in sig.detail


@pytest.mark.parametrize("running,installed", [
    (RUN, None), (RUN, []), (RUN, ["6.18.65+rpt-rpi-v8"]), ("weird", [RUN]),
])
def test_r3_blind_tui_with_a_kernel_pkg_never_says_same_release(running,
                                                                installed):
    owed, why = fp.reboot_owed(reboot_required_flag=True,
                               running_kernel=running,
                               installed_kernels=installed,
                               reboot_required_pkgs=([KPKG], "listed"))
    assert owed is True
    assert "same release string" not in why
    assert "kernel not observed" in why


def test_r3_compared_with_a_kernel_pkg_says_rebuild(tmp_path):
    sig = _fire(_setup(tmp_path, pkgs=f"linux-image-{RUN}\n"))
    assert fp.KERNEL_PKG_LISTED in sig.detail
    _, why = fp.reboot_owed(reboot_required_flag=True, running_kernel=RUN,
                            installed_kernels=[RUN],
                            reboot_required_pkgs=([f"linux-image-{RUN}"],
                                                  "listed"))
    assert fp.KERNEL_PKG_LISTED in why


@pytest.mark.parametrize("installed,mods", [
    ([RUN], (RUN,)),                                   # compared
    ([], ()),                                          # blind
    (["6.18.65+rpt-rpi-v8"], ("6.18.65+rpt-rpi-v8",)),  # no same flavour
])
@pytest.mark.parametrize("pkgs", ["dbus", KPKG.replace("70", "65")])
def test_r3_probe_and_tui_say_the_same_kernel_qualifier(tmp_path, installed,
                                                         mods, pkgs):
    sig = _fire(_setup(tmp_path, modules=mods, pkgs=pkgs + "\n"))
    _, why = fp.reboot_owed(reboot_required_flag=True, running_kernel=RUN,
                            installed_kernels=installed,
                            reboot_required_pkgs=([pkgs], "listed"))
    q = sig.detail.split(" (", 1)[1].split(") — /", 1)[0]
    assert why.endswith("; " + q), (q, why)


def test_r3_probe_has_no_selection_loop_of_its_own(monkeypatch, tmp_path):
    """The probe consumes fp.kernel_comparison — patch it, the probe follows."""
    monkeypatch.setattr(fp, "kernel_comparison",
                        lambda running, installed: ("compared", RUN,
                                                    "6.99.0+rpt-rpi-2712"))
    sig = _fire(_setup(tmp_path, pkgs="dbus\n"))
    assert sig.detail.startswith("Kernel reboot pending")
    assert sig.extra["newest_installed"] == RUN


def test_r3_tui_with_newer_kernel_still_names_the_pkgs():
    _, why = fp.reboot_owed(reboot_required_flag=True,
                            running_kernel="6.18.39+rpt-rpi-2712",
                            installed_kernels=["6.18.39+rpt-rpi-2712", RUN],
                            reboot_required_pkgs=(["dbus"], "listed"))
    assert "requested by: dbus" in why
    assert RUN in why and "running 6.18.39+rpt-rpi-2712" in why


@pytest.mark.parametrize("name", ["linux-raspi", "raspberrypi-kernel",
                                  "linux-raspi-6.8.0-1061"])
def test_r3_kernel_prefixes_pinned(name):
    assert fp.is_kernel_package(name) is True


@pytest.mark.parametrize("name", ["linux-raspi-headers-6.8.0-1061",
                                  "linux-raspi-tools-6.8.0-1061",
                                  "raspberrypi-kernel-headers",
                                  "linux-image-6.8.0-1061-raspi-dbg"])
def test_r3_unbooted_kernel_side_packages_are_not_kernel(name):
    assert fp.is_kernel_package(name) is False


def test_r3_tui_no_flag_at_the_constant_is_not_owed_by_flag(tmp_path,
                                                            monkeypatch):
    """Ambient-state pin (T3): point the constant at a tmp path with NO flag;
    the real box's flag must not leak in."""
    from handler_test_utils import FakeDialog, make_handler_context
    from handlers.platform_posture import PlatformPostureHandler
    import utils.apt_lists as apt_lists

    monkeypatch.setattr(fp, "REBOOT_REQUIRED_FLAG",
                        str(tmp_path / "reboot-required"))
    monkeypatch.setattr(apt_lists, "update_stamp_age_h", lambda path, now: 3)
    monkeypatch.setattr(apt_lists, "apt_lists_scan", lambda path, now: (2, 0))
    dialog = FakeDialog()
    h = PlatformPostureHandler()
    h.set_context(make_handler_context(dialog=dialog))
    monkeypatch.setattr(h, "_installed_kernels", lambda: [os.uname().release])
    monkeypatch.setattr(h, "_pending_count", lambda: 0)
    monkeypatch.setattr(h, "_holds", lambda: [])
    h._show_updates()
    assert "requested by" not in dialog.last_msgbox_text
    assert "Reboot:   OWED" not in dialog.last_msgbox_text


def test_r3_probe_names_the_flag_path_it_read(tmp_path):
    kw = _setup(tmp_path, pkgs="\n")
    sig = _fire(kw)
    assert f"{kw['reboot_required_path']}.pkgs present but empty" in sig.detail


def test_r3_build_segment_must_be_whole():
    assert fp.parse_kernel_release("6.8.0-1057raspi") == ((6, 8, 0), "-1057raspi")
    assert fp.parse_kernel_release("  6.18.50+rpt-rpi-v8\n")[0] == (6, 18, 50)
    assert fp.parse_kernel_release(6.18) is None


def test_r3_reexports_are_the_shared_objects():
    assert wpe._KERNEL_RELEASE_RE is fp._KERNEL_RELEASE_RE
    assert wpe._KERNEL_BUILD_RE is fp._KERNEL_BUILD_RE


def test_r3_flag_unreadable_reason_uses_the_constant(monkeypatch):
    monkeypatch.setattr(fp, "REBOOT_REQUIRED_FLAG", "/run/reboot-required")
    _, why = fp.reboot_owed(reboot_required_flag=None, running_kernel=RUN,
                            installed_kernels=[RUN])
    assert "/var/run/" not in why


# ── review r4 (Fable by running, 12-10): claim only what was compared ──────
# r4 found the shared qualifier still ASSERTING: "same release string" was
# never compared against the package, and "not the kernel" was said when the
# requester list could not be read. Fold = REMOVE the unearned claims.

OLDER = "linux-image-6.12.62+rpt-rpi-2712"


@pytest.mark.parametrize("pkg", [OLDER, "raspi-firmware",
                                 f"linux-image-{RUN}"])
def test_r4_kernel_pkg_never_claims_same_release(pkg):
    q = fp.kernel_qualifier(fp.KERNEL_COMPARED, [pkg], "listed")
    assert "same release" not in q
    assert q == fp.KERNEL_PKG_LISTED


@pytest.mark.parametrize("state", ["unreadable", "absent", "empty"])
def test_r4_unknown_requester_never_rules_out_the_kernel(state):
    q = fp.kernel_qualifier(fp.KERNEL_COMPARED, None, state)
    assert "not the kernel" not in q
    assert q.startswith("no newer same-flavor kernel installed; requester not ")


@pytest.mark.parametrize("state", ["unreadable", "absent", "empty"])
def test_r4_probe_headline_with_unknown_requester(tmp_path, state):
    kw = _setup(tmp_path, pkgs=None if state == "absent" else "\n")
    if state == "unreadable":
        os.chmod(kw["reboot_required_path"] + ".pkgs", 0)
        if os.access(kw["reboot_required_path"] + ".pkgs", os.R_OK):
            pytest.skip("root reads chmod 0")
    try:
        sig = _fire(kw)
    finally:
        if state == "unreadable":
            os.chmod(kw["reboot_required_path"] + ".pkgs", 0o644)
    assert "not the kernel" not in sig.detail


def _disposition_after(monkeypatch, tmp_path, comparison):
    import utils.watchdog_probes_env as env
    seen = []
    monkeypatch.setattr(env, "note_disposition",
                        lambda cls, disp, reason=None: seen.append((disp, reason)))
    monkeypatch.setattr(fp, "kernel_comparison", lambda r, i: comparison)
    probe_kernel_reboot_pending(
        modules_dir=str(tmp_path / "m"), boot_dir=str(tmp_path / "b"),
        reboot_required_path=str(tmp_path / "no-flag"),
        state_path=str(tmp_path / "s.json"), running_release=RUN)
    return seen[-1]


@pytest.mark.parametrize("comparison,disp,why", [
    ((fp.KERNEL_COMPARED, RUN, None), "clean", None),
    ((fp.KERNEL_UNPARSEABLE, None, None), "indeterminate", "unparseable"),
    ((fp.KERNEL_NO_ENTRIES, None, None), "indeterminate", "no same-flavor"),
    (("brand_new_state", None, None), "indeterminate", "unknown kernel state"),
])
def test_r4_disposition_switch_is_closed(monkeypatch, tmp_path, comparison,
                                         disp, why):
    got_disp, reason = _disposition_after(monkeypatch, tmp_path, comparison)
    assert got_disp == disp
    if why:
        assert why in reason


def test_r4_flag_unreadable_blind_never_says_no_newer():
    owed, why = fp.reboot_owed(reboot_required_flag=None, running_kernel="weird",
                               installed_kernels=[RUN])
    assert owed is None
    assert "was not compared" in why and "no newer" not in why


def test_r4_tui_describes_the_constant_path(monkeypatch):
    monkeypatch.setattr(fp, "REBOOT_REQUIRED_FLAG", "/run/zz-flag")
    _, why = fp.reboot_owed(reboot_required_flag=True, running_kernel=RUN,
                            installed_kernels=[RUN],
                            reboot_required_pkgs=(None, "empty"))
    assert "/run/zz-flag.pkgs present but empty" in why


def test_r4_newest_installed_extra_when_flag_only(tmp_path):
    sig = _fire(_setup(tmp_path, pkgs="dbus\n"))
    assert sig.extra["newest_installed"] == RUN


# ── review r5 (Fable by running, 12-10): scope every claim to its flavour ───
# kernel_comparison sees ONLY same-flavour entries (raw remainder string), so
# "6.1.0-rpi7-rpi-2712" and "6.6.20+rpt-rpi-2712" are different flavours —
# "no newer kernel installed" denied a kernel that was on disk.

R7 = "6.1.0-rpi7-rpi-2712"
NEWER_OTHER = "6.6.20+rpt-rpi-2712"


@pytest.mark.parametrize("names,state", [
    (["dbus", "linux-image-rpi-2712"], "listed"), (["dbus"], "listed"),
    (None, "absent"), (None, "empty"), (None, "unreadable")])
def test_r5_compared_claims_are_scoped_to_the_flavour(names, state):
    q = fp.kernel_qualifier(fp.KERNEL_COMPARED, names, state)
    assert "no newer kernel installed" not in q
    assert "newest installed" not in q
    assert "flavor" in q


def test_r5_cross_flavour_newer_is_never_denied(tmp_path):
    kw = _setup(tmp_path, modules=(R7, NEWER_OTHER), pkgs="dbus\n")
    kw["running_release"] = R7
    assert probe_kernel_reboot_pending(**kw) is None
    sig = probe_kernel_reboot_pending(**kw)
    assert "newest installed" not in sig.detail
    assert "newest of its flavor" in sig.detail
    _, why = fp.reboot_owed(reboot_required_flag=True, running_kernel=R7,
                            installed_kernels=[R7, NEWER_OTHER],
                            reboot_required_pkgs=(["dbus"], "listed"))
    assert "newest installed" not in why


def test_r5_flag_unreadable_reason_is_scoped():
    _, why = fp.reboot_owed(reboot_required_flag=None, running_kernel=RUN,
                            installed_kernels=[RUN])
    assert "no newer same-flavor kernel" in why


def test_r5_unreadable_requester_says_not_read():
    q = fp.kernel_qualifier(fp.KERNEL_COMPARED, None, "unreadable")
    assert "requester not read" in q and "not listed" not in q


@pytest.mark.parametrize("state", ["absent", "empty"])
def test_r5_absent_or_empty_requester_says_not_listed(state):
    assert "requester not listed" in fp.kernel_qualifier(
        fp.KERNEL_COMPARED, None, state)


def test_r5_unmapped_pkgs_state_is_loud():
    assert "unknown .pkgs state" in fp.kernel_qualifier(
        fp.KERNEL_COMPARED, None, "bogus")
    assert "unknown .pkgs state" in fp.describe_reboot_pkgs(None, "bogus")
    assert fp.describe_reboot_pkgs(None, "absent") == "packages not listed"


def test_r5_qualifier_gate_is_closed():
    q = fp.kernel_qualifier("bogus", ["dbus"], "listed")
    assert "unknown kernel state" in q
    assert "newer" not in q and "newest" not in q


# ── review r6 (Fable by running, 12-10): r5's rewording made an r4 pin
# vacuous ("no newer kernel" no longer matched) — positive asserts now.

def test_r6_flag_unreadable_no_entries_is_not_compared_either():
    owed, why = fp.reboot_owed(reboot_required_flag=None, running_kernel=RUN,
                               installed_kernels=["6.18.70+rpt-rpi-v8"])
    assert owed is None
    assert "was not compared" in why and "no newer" not in why


def test_r6_not_it_rests_on_the_list():
    assert "(no kernel package listed)" in fp.KERNEL_NOT_IT


def test_r6_flag_absent_current_is_scoped_to_the_flavour():
    owed, why = fp.reboot_owed(reboot_required_flag=False, running_kernel=RUN,
                               installed_kernels=[RUN])
    assert owed is False
    assert "newest installed for its flavour" in why


@pytest.mark.parametrize("seed", SEEDS)
def test_r6_seed_annotation_is_scoped(seed):
    assert "no newer same-flavor kernel was found" in _kernel_rule(seed)
