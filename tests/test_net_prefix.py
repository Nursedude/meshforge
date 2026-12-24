"""``@mt:`` / ``@mc:`` / ``@rns:`` name the network of a private message
(operator 2026-12-23). Identical in MeshForge and MeshAnchor."""
import pytest

from gateway import net_prefix as np


@pytest.mark.parametrize("token,expected", [
    ("mt:BORG", ("mt", "BORG")), ("MT:Borg", ("mt", "Borg")),
    ("mc:p4", ("mc", "p4")), ("Rns:" + "ab" * 16, ("rns", "ab" * 16)),
    ("mt:!b29fa244", ("mt", "!b29fa244")),
    ("mt:", ("mt", "")),                       # a prefix with nobody after it
    ("mt:mt:5", ("mt", "mt:5")),               # only the first one is a prefix
    ("BORG", (None, "BORG")), ("!b29fa244", (None, "!b29fa244")),
    ("mtx:BORG", (None, "mtx:BORG")), ("BORG:", (None, "BORG:")),
    ("mt", (None, "mt")), ("", (None, "")),
    ("rn\u017f:p4", (None, "rn\u017f:p4")),    # a long s folds to "s"; not ours
])
def test_split(token, expected):
    assert np.split_net(token) == expected


def test_the_rns_notice_says_what_to_do_and_quotes_nothing():
    good = np.rns_text("ab" * 16)
    assert "ab" * 16 in good and "directly" in good
    for wrong in ("ab" * 32, "b" * 5000):     # never advise a cut-off address
        assert "32 characters" in np.rns_text(wrong)
        assert "b" * 20 not in np.rns_text(wrong)
    bad = np.rns_text("Shawn the friend of everyone in the world")
    assert "32" in bad and "Shawn" not in bad


@pytest.mark.parametrize("text", [
    np.rns_text("ab" * 16), np.rns_text("x"), np.incomplete_text("mt"),
    np.incomplete_text("mc"), np.incomplete_text("rns"), *np.HOW_TO_LINES])
def test_no_text_of_ours_wakes_an_auto_responder(text):
    """A mesh bot answers on "ack" (MeshAnchor withholds such a notice)."""
    assert "ack" not in text.lower()


def test_the_menu_lines_fit_the_box():
    assert all(len(line) <= 56 for line in np.HOW_TO_LINES)
    shown = "\n".join(np.HOW_TO_LINES)
    assert all(f"@{p}:" in shown for p in np.NETS)
