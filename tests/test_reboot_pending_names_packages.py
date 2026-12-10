"""kernel_reboot_pending must SAY what wants the reboot (2026-12-09).

Every box on the fleet read "Kernel reboot pending" for days while the kernel
was already the newest installed: the Debian flag was set by a dbus update
(/var/run/reboot-required.pkgs = "dbus", verified per box 12-09). A label
that says "kernel" when it is dbus sends the operator to the wrong fix, and
a dbus reboot needs a spaced, rnsd-aware plan (#69) that a kernel note does
not suggest. The probe now reads the flag's `.pkgs` companion (tri-state:
listed / absent / unreadable) and only says "Kernel" when leg B saw a newer
kernel. Class and subject are unchanged (closed enum + dedup key).
"""

from pathlib import Path

from utils.watchdog_probes_env import probe_kernel_reboot_pending

RUN = "6.18.65+rpt-rpi-2712"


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
    assert sig.subject == RUN                              # dedup key unchanged
    return sig


def test_a_dbus_flag_is_not_called_a_kernel_reboot(tmp_path):
    sig = _fire(_setup(tmp_path, pkgs="dbus\n"))
    assert not sig.detail.startswith("Kernel reboot pending")
    assert sig.detail.startswith("Reboot pending")
    assert "dbus" in sig.detail
    assert "newest of its flavor" in sig.detail               # kernel leg SAW it
    assert sig.extra["reboot_required_pkgs"] == ["dbus"]
    assert sig.extra["reboot_required_pkgs_state"] == "listed"


def test_packages_are_deduped_and_sorted(tmp_path):
    sig = _fire(_setup(tmp_path, pkgs="libc6\n\ndbus\nlibc6\n  \n"))
    assert sig.extra["reboot_required_pkgs"] == ["dbus", "libc6"]
    assert "dbus, libc6" in sig.detail


def test_a_long_list_is_capped_in_the_detail_not_hidden(tmp_path):
    names = [f"pkg{i:02d}" for i in range(20)]
    sig = _fire(_setup(tmp_path, pkgs="\n".join(names) + "\n"))
    assert "+12 more" in sig.detail
    assert sig.extra["reboot_required_pkgs"] == names     # full list kept


def test_no_pkgs_file_is_said_not_invented(tmp_path):
    sig = _fire(_setup(tmp_path, pkgs=None))
    assert sig.extra["reboot_required_pkgs"] is None
    assert sig.extra["reboot_required_pkgs_state"] == "absent"
    assert "packages not listed" in sig.detail


def test_an_unreadable_pkgs_file_is_its_own_state(tmp_path):
    kw = _setup(tmp_path, pkgs=None)
    Path(kw["reboot_required_path"] + ".pkgs").mkdir()     # read → OSError
    sig = _fire(kw)
    assert sig.extra["reboot_required_pkgs"] is None
    assert sig.extra["reboot_required_pkgs_state"] == "unreadable"
    assert "unreadable" in sig.detail


def test_a_newer_kernel_keeps_the_kernel_label_and_lists_pkgs(tmp_path):
    newer = "6.18.70+rpt-rpi-2712"
    sig = _fire(_setup(tmp_path, modules=(RUN, newer),
                       pkgs="linux-image-rpi-2712\n"))
    assert sig.detail.startswith("Kernel reboot pending")
    assert newer in sig.detail
    assert "linux-image-rpi-2712" in sig.detail


def test_a_blind_kernel_leg_never_claims_the_kernel_is_current(tmp_path):
    # modules + boot both empty → leg B indeterminate; the flag still fires.
    sig = _fire(_setup(tmp_path, modules=(), pkgs="dbus\n"))
    assert sig.detail.startswith("Reboot pending")
    assert "newest installed" not in sig.detail
    assert "kernel not observed" in sig.detail


# ── review r1 (code-review medium on e6c7a4d3) ──────────────────────────────

def test_r1_an_unparseable_running_release_is_named_as_the_reason(tmp_path):
    kw = _setup(tmp_path, pkgs="dbus\n")
    kw["running_release"] = "weird-custom"
    assert probe_kernel_reboot_pending(**kw) is None
    sig = probe_kernel_reboot_pending(**kw)
    assert "running kernel release unparseable" in sig.detail
    assert "no same-flavor kernel entries readable" not in sig.detail


def test_r1_a_flag_only_reboot_gets_flag_advice_not_the_kernel_story(tmp_path):
    sig = _fire(_setup(tmp_path, pkgs="dbus\n"))
    assert "stale kernel" not in sig.detail
    assert "one box at a time" in sig.detail             # spaced, not fleet-wide
    assert "#69" in sig.detail                           # the @rns race


def test_r1_a_newer_kernel_keeps_the_kernel_story(tmp_path):
    sig = _fire(_setup(tmp_path, modules=(RUN, "6.18.70+rpt-rpi-2712"), pkgs=None))
    assert "stale kernel" in sig.detail


def test_r1_an_empty_pkgs_file_is_its_own_state(tmp_path):
    sig = _fire(_setup(tmp_path, pkgs="\n  \n"))
    assert sig.extra["reboot_required_pkgs_state"] == "empty"
    assert sig.extra["reboot_required_pkgs"] is None
    assert "present but empty" in sig.detail
