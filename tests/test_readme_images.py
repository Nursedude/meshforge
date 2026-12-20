"""DOC-IMG guard — every image the README shows exists, is small, and says what it is.

ROADMAP DOC-SHOW slice 2 (operator 12-08 README grilling,
`.claude/plans/doc_show_grilling_2026_12_08.md`): "a guard before the first
image: every image the README references exists, is <=500 KB (hero <=1 MB)
and has non-empty alt text. It must fail on a planted broken link first."

The image list is DERIVED from README.md (markdown ``![alt](path)`` and HTML
``<img src= alt=>``), never typed here. Remote images are refused unless they
are a status badge: a picture hosted elsewhere is a picture this guard cannot
see, and an unobservable image is not a passing one.
"""
import re
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"

MAX_BYTES = 500 * 1024
HERO_MAX_BYTES = 1024 * 1024
HERO_PREFIX = "docs/img/readme/hero"

_MD_IMG = re.compile(r'!\[([^\]]*)\]\(\s*<?([^)\s>]+)>?(?:\s+"[^"]*")?\s*\)')
_HTML_IMG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_ATTR = re.compile(r'([A-Za-z_:][-\w:.]*)\s*=\s*(?:"([^"]*)"|\'([^\']*)\')')

# Badges are status pictures rendered by a service, not repo images.
_BADGE_HOSTS = {"img.shields.io"}


def readme_images(text):
    """Every (src, alt, line) the README text references, in order.

    ``alt`` is None when an HTML <img> has no alt attribute at all.
    """
    # Whole-text scan, not per line: an <img> tag wrapped over two lines
    # (the gallery's is) would otherwise be invisible to the guard.
    found = []
    for m in _MD_IMG.finditer(text):
        found.append((m.start(), m.group(2), m.group(1)))
    for m in _HTML_IMG.finditer(text):
        attrs = {k.lower(): (a if a is not None else b)
                 for k, a, b in _ATTR.findall(m.group(0))}
        found.append((m.start(), attrs.get("src", ""), attrs.get("alt")))
    found.sort()
    return [(src, alt, text.count("\n", 0, pos) + 1) for pos, src, alt in found]


def _is_badge(url):
    u = urlparse(url)
    if u.hostname in _BADGE_HOSTS:
        return True
    # GitHub Actions status badge: github.com/<o>/<r>/actions/workflows/<f>/badge.svg
    return (u.hostname == "github.com" and "/actions/workflows/" in u.path
            and u.path.endswith("/badge.svg"))


def check_readme_images(text, root):
    """Problems with the README's images; [] means every image passes."""
    root = Path(root).resolve()
    problems = []
    images = readme_images(text)
    hero_seen = False
    for src, alt, n in images:
        where = f"README.md:{n} {src!r}"
        if alt is None or not alt.strip():
            problems.append(f"{where}: empty or missing alt text")
        if not src:
            problems.append(f"{where}: <img> with no src")
            continue
        if re.match(r"^[a-z][a-z0-9+.-]*:", src, re.IGNORECASE) or src.startswith("//"):
            if not _is_badge(src):
                problems.append(f"{where}: remote image — commit it under "
                                f"docs/img/readme/ so this guard can see it")
            continue
        rel = src.split("#", 1)[0].split("?", 1)[0]
        if rel.startswith("./"):
            rel = rel[2:]
        path = (root / rel).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            problems.append(f"{where}: path escapes the repo")
            continue
        if not path.is_file():
            problems.append(f"{where}: file does not exist")
            continue
        limit = MAX_BYTES
        if not hero_seen and rel.startswith(HERO_PREFIX):
            hero_seen = True          # the FIRST hero* image is the hero
            limit = HERO_MAX_BYTES
        size = path.stat().st_size
        if size > limit:
            problems.append(f"{where}: {size} bytes > {limit} limit")
    return problems


# ------------------------------------------------------------ live README

def test_readme_references_images_at_all():
    # A scan that finds nothing passes by seeing nothing.
    assert readme_images(README.read_text(encoding="utf-8"))


def test_wrapped_html_img_is_seen(tmp_path):
    # Found writing the gallery: a per-line scan never saw a two-line <img>.
    text = '<img src="docs/img/readme/gone.svg" width="640"\n     alt="">'
    problems = check_readme_images(text, _repo(tmp_path, {}))
    assert any("does not exist" in p for p in problems), problems
    assert any("alt text" in p for p in problems), problems


def test_readme_gallery_capture_is_guarded():
    srcs = [s for s, _a, _n in readme_images(README.read_text(encoding="utf-8"))]
    assert "docs/img/readme/tui_main_menu.svg" in srcs


def test_every_readme_image_passes():
    problems = check_readme_images(README.read_text(encoding="utf-8"), ROOT)
    assert not problems, "\n".join(problems)


# ------------------------------------------------- planted violations

def _repo(tmp_path, files):
    for rel, size in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
    return tmp_path


def test_planted_broken_link_fails(tmp_path):
    root = _repo(tmp_path, {})
    problems = check_readme_images("![The main menu](docs/img/readme/gone.svg)", root)
    assert any("does not exist" in p for p in problems), problems


def test_planted_broken_html_link_fails(tmp_path):
    root = _repo(tmp_path, {})
    problems = check_readme_images('<img src="assets/gone.svg" alt="Shaka">', root)
    assert any("does not exist" in p for p in problems), problems


def test_planted_oversize_image_fails(tmp_path):
    root = _repo(tmp_path, {"docs/img/readme/big.png": MAX_BYTES + 1})
    problems = check_readme_images("![A big picture](docs/img/readme/big.png)", root)
    assert any("> 512000 limit" in p for p in problems), problems


def test_planted_empty_alt_fails(tmp_path):
    root = _repo(tmp_path, {"docs/img/readme/a.svg": 10})
    for text in ("![](docs/img/readme/a.svg)",
                 "![   ](docs/img/readme/a.svg)",
                 '<img src="docs/img/readme/a.svg" alt="">',
                 '<img src="docs/img/readme/a.svg">'):
        problems = check_readme_images(text, root)
        assert any("alt text" in p for p in problems), (text, problems)


def test_planted_remote_non_badge_image_fails(tmp_path):
    problems = check_readme_images(
        "![A map](https://example.com/map.png)", _repo(tmp_path, {}))
    assert any("remote image" in p for p in problems), problems


def test_planted_path_escape_fails(tmp_path):
    root = _repo(tmp_path / "repo", {})
    (tmp_path / "outside.svg").write_bytes(b"x")
    problems = check_readme_images("![Out](../outside.svg)", root)
    assert any("escapes the repo" in p for p in problems), problems


def test_hero_gets_one_megabyte_and_only_the_first_hero(tmp_path):
    root = _repo(tmp_path, {
        "docs/img/readme/hero.png": MAX_BYTES + 1,       # first hero: 1 MB cap
        "docs/img/readme/hero_2.png": MAX_BYTES + 1,     # second: ordinary cap
    })
    ok = check_readme_images("![Island map](docs/img/readme/hero.png)", root)
    assert ok == []
    both = check_readme_images(
        "![Island map](docs/img/readme/hero.png)\n"
        "![Another](docs/img/readme/hero_2.png)", root)
    assert len(both) == 1 and "hero_2.png" in both[0], both


def test_hero_over_one_megabyte_fails(tmp_path):
    root = _repo(tmp_path, {"docs/img/readme/hero.png": HERO_MAX_BYTES + 1})
    problems = check_readme_images("![Island map](docs/img/readme/hero.png)", root)
    assert any("> 1048576 limit" in p for p in problems), problems


@pytest.mark.parametrize("url", [
    "https://img.shields.io/badge/version-0.7.0--beta-blue.svg",
    "https://github.com/Nursedude/meshforge/actions/workflows/ci.yml/badge.svg?branch=main",
])
def test_badges_are_exempt_from_the_file_checks(tmp_path, url):
    assert check_readme_images(f'<img src="{url}" alt="CI">', _repo(tmp_path, {})) == []


def test_clean_image_passes(tmp_path):
    # The control: a checker that fails everything would pass the plants.
    root = _repo(tmp_path, {"docs/img/readme/ok.svg": MAX_BYTES})
    assert check_readme_images(
        '![The main menu](docs/img/readme/ok.svg)\n'
        '<img src="docs/img/readme/ok.svg" alt="The main menu" width="64"/>', root) == []
