"""DOC-STALE guard — docs must not describe a UI that no longer exists.

ROADMAP DOC-SHOW slice 1 (operator 12-08 README grilling,
`.claude/plans/doc_show_grilling_2026_12_08.md`). Found 12-03: the
README design audit measured four docs still describing the removed GTK app,
the 0.4.6 era and the pre-rename repo — `docs/VISUAL_GUIDE.md` (a GTK4 menu),
`docs/meshforge.1` (ships with the release, said 0.4.6-beta and listed
`meshforge-gtk`), `docs/USAGE.md` (cloned `Meshtasticd_interactive_UI` and
ran `src/main.py`), and `docs/install.md` ("5 deployment profiles" against
6 in code). A stranger's first click on any of them fails the gate-5 stranger
test before a single picture is added.

Each check reads a SOURCE OF TRUTH, never a number typed here:
version from `src/__version__.py`, installed commands from the
`ln -sfn ... /usr/local/bin/<cmd>` lines in `scripts/install_noc.sh`,
profiles from the `ProfileName` enum in `utils.deployment_profiles`.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

# Every pattern DOC-STALE removed: the GTK app, the 0.4.6 era, the pre-rename
# repo, the old entry points (src/main.py, main_web.py, meshforge-cli) and the
# dead web dashboard port.
STALE_RE = re.compile(
    r"gtk|0\.4\.6|Meshtasticd_interactive_UI|src/main\.py|main_web\.py|:8880\b|meshforge-cli",
    re.IGNORECASE)

# (relative path, substring that marks the ONE allowed historical line).
# A line is exempt only when it says the thing is gone — history, not a how-to.
ALLOWED_HISTORY = {
    ("docs/development.md", "MF005"),  # lint table: "*(Removed)* — ... GTK4 removed in v0.5.x"
}

TEXT_SUFFIXES = {".md", ".1", ".txt", ".html", ".yaml", ".yml", ".json", ".rst"}


def iter_doc_files():
    """Every text doc under docs/ — the ONE walker both doc guards share
    (tests/test_knowledge_snr_truth.py imports it; honest_failure_modes #5)."""
    files = [p for p in sorted(DOCS.rglob("*")) if p.is_file() and p.suffix in TEXT_SUFFIXES]
    assert files, "docs/ has no text files — a scan would pass by seeing nothing"
    return files


def _stale_hits():
    hits = []
    for p in iter_doc_files():
        rel = p.relative_to(ROOT).as_posix()
        for n, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if not STALE_RE.search(line):
                continue
            if any(rel == f and mark in line for f, mark in ALLOWED_HISTORY):
                continue
            hits.append(f"{rel}:{n}: {line.strip()[:100]}")
    return hits


def test_docs_have_no_stale_ui_references():
    hits = _stale_hits()
    assert not hits, (
        "docs/ describes a UI that no longer exists (GTK, 0.4.6, the old repo). "
        "Fix the doc, or — only for a line that records the REMOVAL — add it "
        "to ALLOWED_HISTORY:\n" + "\n".join(hits))


def test_allowed_history_entries_still_match_something():
    """An allowlist row whose line is gone is dead weight that could later
    exempt a real regression — every row must still match exactly one line."""
    for rel, mark in ALLOWED_HISTORY:
        text = (ROOT / rel).read_text(encoding="utf-8")
        matching = [ln for ln in text.splitlines() if mark in ln and STALE_RE.search(ln)]
        assert len(matching) == 1, f"{rel}: allowlist mark {mark!r} matches {len(matching)} stale lines"


def _version():
    m = re.search(r'__version__\s*=\s*"([^"]+)"', (ROOT / "src" / "__version__.py").read_text())
    assert m, "src/__version__.py has no __version__"
    return m.group(1)


def _installed_commands():
    text = (ROOT / "scripts" / "install_noc.sh").read_text()
    cmds = set(re.findall(r"^ln -sfn \S+ /usr/local/bin/(meshforge[\w-]*)\s*$", text, re.M))
    assert "meshforge" in cmds, "install_noc.sh no longer links /usr/local/bin/meshforge — parser or installer changed"
    return cmds


def test_man_page_version_is_the_package_version():
    th = (DOCS / "meshforge.1").read_text().splitlines()[0]
    assert th.startswith(".TH MESHFORGE 1"), th
    assert f'"MeshForge {_version()}"' in th, (
        f"docs/meshforge.1 .TH says {th!r}; src/__version__.py says {_version()} — "
        "bump the man page with the version")


def test_man_page_names_only_installed_commands():
    """Every `.B meshforge*` command the man page documents is one the
    installer actually links. (It listed meshforge-gtk / meshforge-cli, which
    cleanup_old_install.sh REMOVES.)"""
    text = (DOCS / "meshforge.1").read_text()
    named = set(re.findall(r"^\.B (meshforge[\w-]*)\b", text, re.M))
    assert named, "man page documents no meshforge command"
    installed = _installed_commands()
    unknown = named - installed
    assert not unknown, f"docs/meshforge.1 documents commands the installer does not provide: {sorted(unknown)}"
    missing = installed - named
    assert not missing, f"install_noc.sh links commands docs/meshforge.1 never documents: {sorted(missing)}"


def _profile_names():
    src = (ROOT / "src" / "utils" / "deployment_profiles.py").read_text()
    body = src.split("class ProfileName", 1)[1].split("\nclass ", 1)[0]
    names = re.findall(r'^\s+[A-Z_]+\s*=\s*"([a-z_]+)"', body, re.M)
    assert len(names) >= 5, f"ProfileName parse found {names}"
    return names


def test_install_md_lists_every_deployment_profile():
    text = (DOCS / "install.md").read_text()
    section = text.split("### Deployment Profiles", 1)[1].split("\n### ", 1)[0]
    rows = set(re.findall(r"^\| `([a-z_]+)` \|", section, re.M))
    names = _profile_names()
    assert rows == set(names), f"install.md profile table {sorted(rows)} != code {sorted(names)}"
    counts = re.findall(r"supports (\d+) deployment profiles", section)
    assert counts == [str(len(names))], f"install.md profile count sentence {counts} != {len(names)}"


# A MeshForge release version anywhere in a template ("Version: 0.4.3-beta",
# "MeshForge v0.7.0-beta", ...). Bare x.y.z elsewhere (an RNS pin) is not ours.
TEMPLATE_VERSION_RE = re.compile(
    r"(?:version|meshforge)\W{0,3}v?\d+\.\d+\.\d+(?:-beta)?", re.IGNORECASE)


def test_config_templates_carry_no_version_header():
    """A version typed into a template header can only go stale (they said
    0.4.3-beta in the 0.7 era). The repo version is the one SSOT."""
    for p in sorted((ROOT / "config_templates").glob("*")):
        if p.is_file():
            bad = [ln for ln in p.read_text(errors="ignore").splitlines()
                   if TEMPLATE_VERSION_RE.search(ln)]
            assert not bad, f"{p.relative_to(ROOT)} header carries a version: {bad}"
