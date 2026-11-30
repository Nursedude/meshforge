"""The /tmp cap drop-in (operator 2026-11-30): its Options line REPLACES the
stock tmp.mount Options, so it must keep every stock option and set the size.
A drop-in that silently dropped ``nosuid``/``nodev`` would weaken /tmp."""
import configparser
from pathlib import Path

TMPL = (Path(__file__).resolve().parent.parent / "templates" / "systemd" /
        "tmp.mount.d" / "meshforge-size.conf")
#: systemd's stock /usr/lib/systemd/system/tmp.mount Options (Debian trixie),
#: read on the lab Pi 2026-11-30 -- the size is the only intended change
STOCK = {"mode=1777", "strictatime", "nosuid", "nodev", "nr_inodes=1m"}


def _options():
    cp = configparser.ConfigParser(interpolation=None, strict=True)
    cp.read_string(TMPL.read_text())
    return cp["Mount"]["Options"].split(",")


def test_keeps_every_stock_option_and_only_changes_size():
    opts = _options()
    assert STOCK <= set(opts)
    assert set(opts) - STOCK == {"size=3G"}


def test_one_size_and_it_is_absolute_not_a_percent():
    sizes = [o for o in _options() if o.startswith("size=")]
    assert sizes == ["size=3G"]          # a % of RAM is what let /tmp reach the slice cap


def test_says_how_to_apply_without_unmounting_tmp():
    text = TMPL.read_text()
    assert "mount -o remount,size=3G /tmp" in text and "daemon-reload" in text
    assert "NEVER `systemctl restart tmp.mount`" in text
