#!/usr/bin/env python3
"""release_known_issues.py — the "Known issues in this release" list (REL-1).

docs/compatibility.md step 3 (operator 2026-12-01): a release tags commit X
AS IT RAN on the fleet, never with fixes cherry-picked onto it (measured
infeasible: 9-20 code conflicts per candidate X). Its changelog instead names
every later fix to X's own shipped code, with the `main` commit that fixes it.

A known issue is a first-parent fix commit (`fix:` / `security:` /
`bugfix:` / `hotfix:`, any case; NOT reverts — a revert of moved code
blames to X and would list the revert itself) after X, up to
UNTIL, that rewrites or deletes a line of SHIPPED code which
`git blame -w -M10 -C10 -C10` on the fix's parent attributes to X or an
ancestor of X — the defect was in X.

"Judge by hand" (blame cannot place it; never dropped): a shipped fix with no
X-blamed removal that either inserts lines (a hunk removing nothing — a
missing guard in X's code?) or changes a shipped path with no text hunk
(mode, binary, empty file). Left out: a fix whose shipped hunks only rewrite
lines blamed after X — it fixes code X never had.

IS THE FIX STILL ON MAIN — measured from CONTENT, never from commit wording
(r3: 3 of 5 real reverts carried no "This reverts commit"): the fix's own
AUTHORED, substantive lines (not blank, not brace-only) are traced to UNTIL
with `git blame --reverse`, and the row SAYS THE COUNT (r4: one surviving
blank line read "fixed" for a fix 61/62 gone — one bit cannot stand for a
quantity). The row reports ONLY the measurement — "k of N of its lines
remain on main" — never the word "fixed" (r6: a verdict word kept outrunning
its evidence, six rounds). Half or fewer → "— check"; none → "STILL OPEN? …
check" (reverted or rewritten; a revert-of-revert also reads so, the safe
side); no authored line to trace → "check it is still on main".

Both blame walks run WITHOUT -M/-C (r5/r6: either direction let a twin line
elsewhere move lines in or out of the count); git's default whole-file
rename following still applies. How any MOVE reads — remaining or lost — is
whatever git's line alignment makes of it, and is promised neither way
(r7-r9 refuted each narrower claim). "k of N remain" measures the fix's
text, never "it still guards the same code"; a human settles that.

A REVERT commit touching shipped code goes to "judge by hand" (it may undo a
defect X shipped); it is never a listed fix (a revert of moved code blames
to X and would list the revert itself).

SHIPPED = every path EXCEPT `NOT_SHIPPED` (tests, harness config, Markdown,
docs/ prose) — but docs/ data files (fleet_*.yaml, read by src/) and the
docs/howto/ pages the TUI renders DO ship (r4). A denylist on purpose: a hand-made or reference-traced allowlist
missed installed files three rounds running (r1, r2, r3), and here a new
path defaulting to "shipped" over-counts — the accepted direction.

A human may drop an entry only with a written reason. Trunk-only: a fix
landed on a side branch under a merge subject is not seen.

Usage:
    python3 scripts/release_known_issues.py <X> [--until REF] [--repo DIR]
Exit: 0 list printed (may be empty) / 2 UNKNOWN (git failed, or X is not a
strict ancestor of UNTIL — never "none").
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

NOT_SHIPPED_PREFIXES = ("tests/", ".claude/", ".github/", ".githooks/", "evals/")
SHIPPED_MD_PREFIXES = ("docs/howto/",)  # rendered in the TUI (About → How-to Guides)
NOT_SHIPPED_FILES = (".gitignore", ".pre-commit-config.yaml", "mypy.ini", "dev_setup.sh",
                     "LICENSE", "CLAUDE.local.md.template")
REVERT_SUBJECT_RE = re.compile(r"^revert\b", re.IGNORECASE)
_SUBSTANTIVE_RE = re.compile(r"[A-Za-z0-9_]{3}")
_BLAME_LINENO_RE = re.compile(r"\s(\d+)\) ")
FIX_SUBJECT_RE = re.compile(
    r"^(?:(?:bug|hot)?fix|security)\b\s*(?:\([^)]*\))?\s*!?\s*:",
    re.IGNORECASE)
GIT_TIMEOUT = 120

# ambient config must not change what we parse (r2: diff.noprefix,
# diff.external and friends turned the list into "none found" at rc 0)
DIFF_FLAGS = ("--no-ext-diff", "--no-textconv", "--src-prefix=a/", "--dst-prefix=b/",
              "--no-color", "--no-renames", "-U0")
BLAME_PIN = ("-c", "blame.ignoreRevsFile=", "-c", "blame.markIgnoredLines=false",
             "-c", "blame.markUnblamableLines=false", "-c", "blame.blankBoundary=false")
# -M/-C thresholds at 10 (default 20/40 alnum chars): a moved one-line bug
# must still blame to X (over-count is the safe side)
BLAME_MOVES = ("-w", "-M10", "-C10", "-C10")

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class GitError(RuntimeError):
    pass


def ships(path: str) -> bool:
    if path.startswith(NOT_SHIPPED_PREFIXES) or path in NOT_SHIPPED_FILES:
        return False
    if path.endswith(".md"):
        return path.startswith(SHIPPED_MD_PREFIXES)
    return True


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                           timeout=GIT_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {args[0]}: {e}") from e
    # decode ourselves: text=True would turn a lone CR in content into a line
    # break (r6), and non-UTF-8 bytes must never crash the run (r5)
    return subprocess.CompletedProcess(p.args, p.returncode,
                                       p.stdout.decode("utf-8", "replace"),
                                       p.stderr.decode("utf-8", "replace"))


def _git(repo: Path, *args: str) -> str:
    p = _run(repo, *args)
    if p.returncode != 0:
        raise GitError(f"git {' '.join(args[:3])}: rc {p.returncode}: {p.stderr.strip()[:200]}")
    return p.stdout


Ranges = dict[str, list[tuple[int, int]]]


def parse_diff(diff: str) -> tuple[Ranges, int, set[str], Ranges]:
    """(removed {old path: [(start, n)]}, INSERTED-line count, paths with a hunk,
    added {new path: [(start, n)]}).

    Inserted = lines in hunks that remove nothing; a rewrite hunk is placed by
    blaming the lines it removes, an insertion has nothing to blame. `added`
    is every new-side line (rewrites and insertions) — the fix's own lines.
    `---`/`+++` are headers only between `diff --git` and the first `@@`; a
    removed content line reading `-- x` shows as `--- x` and is NOT a header.
    A hunk with no path for a side it changes is a parse failure, raised.
    """
    removed: Ranges = {}
    added_ranges: Ranges = {}
    hunked: set[str] = set()
    inserted = 0
    path = new_path = None
    in_header = False
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            path = new_path = None
            in_header = True
        elif in_header and line.startswith("--- "):
            # git ends a path holding a space with a TAB; quotePath is off
            path = line[6:].rstrip("\t") if line.startswith("--- a/") else None
        elif in_header and line.startswith("+++ "):
            new_path = line[6:].rstrip("\t") if line.startswith("+++ b/") else None
        elif line.startswith("@@"):
            in_header = False
            m = _HUNK_RE.match(line)
            if not m:
                raise GitError(f"unparsed hunk header: {line[:80]}")
            start, count = int(m.group(1)), int(m.group(2) or 1)
            nstart = int(m.group(3))
            new = int(m.group(4) if m.group(4) is not None else 1)
            hunked.update(p for p in (path, new_path) if p)
            if count:
                if not path:
                    raise GitError(f"removal hunk with no old path: {line[:80]}")
                removed.setdefault(path, []).append((start, count))
            else:
                inserted += new
            if new:
                if not new_path:
                    raise GitError(f"addition hunk with no new path: {line[:80]}")
                added_ranges.setdefault(new_path, []).append((nstart, new))
    return removed, inserted, hunked, added_ranges


def removed_ranges(diff: str) -> Ranges:
    return parse_diff(diff)[0]


def _first_parent_log(repo: Path, x: str, until: str) -> list[tuple[str, str, str]]:
    log = _git(repo, "log", "--first-parent", "--reverse",
               "--format=%H%x1f%ad%x1f%s%x1e", "--date=format:%Y-%m-%d", f"{x}..{until}")
    rows = []
    for rec in log.split("\x1e"):
        rec = rec.strip("\n")
        if rec:
            sha, date, subj = rec.split("\x1f", 2)
            rows.append((sha, date, subj))
    return rows


def _changed_paths(repo: Path, sha: str) -> list[str]:
    # -m --first-parent: a first-parent merge lists what it brought in;
    # -z: paths with spaces or non-ASCII come back whole, never quoted
    out = _git(repo, "diff-tree", "-z", "-m", "--first-parent", "--no-commit-id",
               "--name-only", "-r", sha)
    return [p for p in out.split("\0") if p]


def resolve(repo: Path, ref: str) -> str:
    return _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def _blame_lines(out: str) -> list[str]:
    """Per-line source commit, in line order."""
    # split("\n"), never splitlines(): content may hold U+2028/FF/CR (r5)
    return [b.split()[0].lstrip("^") for b in out.split("\n") if b.strip()]


def _blame_srcs(out: str) -> set[str]:
    return set(_blame_lines(out))


def _blame_text(out: str) -> list[str]:
    """Per-line content, in line order (after `<sha> [path] <n>) `)."""
    texts = []
    for b in out.split("\n"):
        if not b.strip():
            continue
        m = _BLAME_LINENO_RE.search(b)
        if not m:
            raise GitError(f"unparsed blame line: {b[:80]}")
        texts.append(b[m.end():])
    return texts


def substantive(text: str) -> bool:
    """A line that can carry a fix — not blank, not `}`/`)`/`fi` alone."""
    return bool(_SUBSTANTIVE_RE.search(text))


def still_on_main(repo: Path, sha: str, until: str, added: Ranges) -> tuple[int, int]:
    """(authored, kept): how many substantive lines the fix AUTHORED, and how
    many of them still exist at UNTIL.

    Authored = new-side lines a plain (-w) blame at `sha` gives to `sha`
    itself, and substantive (r4: a surviving blank line matched any blank
    line). `blame --reverse sha..until` names, per line, the LAST commit
    where it still existed; a line that reaches UNTIL names UNTIL.
    Neither walk passes -M/-C (git's default whole-file rename following
    still applies): forward -M/-C dropped a copied guard from N so its later
    loss never showed (r6), reverse -M/-C credited a twin line elsewhere as
    survival (r5). How a later move reads is up to git's alignment (module
    docstring).
    """
    authored = kept = 0
    for path, spans in added.items():
        for start, count in spans:
            rng = ("-L", f"{start},+{count}")
            out = _git(repo, *BLAME_PIN, "blame", "-w", "-s", "-l", *rng, sha, "--", path)
            fwd, text = _blame_lines(out), _blame_text(out)
            own = [i for i, src in enumerate(fwd) if src == sha and substantive(text[i])]
            if not own:
                continue
            authored += len(own)
            if sha == until:
                kept += len(own)  # the fix IS the release's end point
                continue
            rev = _blame_lines(_git(repo, *BLAME_PIN, "blame", "--reverse",
                                    f"{sha}..{until}", "-w", "-s", "-l",
                                    *rng, "--", path))
            if len(rev) != len(fwd):
                raise GitError(f"blame line counts differ for {sha[:8]} {path}")
            kept += sum(1 for i in own if rev[i] == until)
    return authored, kept


def on_main_status(authored: int, kept: int) -> str:
    if not authored:
        return "untraceable"
    if kept == authored:
        return "in_place"
    if kept == 0:
        return "gone"
    return "mostly" if kept * 2 > authored else "partial"


def known_issues(repo: Path, x: str, until: str = "HEAD") -> list[dict]:
    x = resolve(repo, x)
    until = resolve(repo, until)
    if x == until:
        raise GitError("X equals UNTIL — no range to read")
    if _run(repo, "merge-base", "--is-ancestor", x, until).returncode != 0:
        raise GitError(f"X {x[:8]} is not an ancestor of UNTIL {until[:8]} (swapped or wrong ref?)")
    ancestor: dict[str, bool] = {}

    def in_x(src: str) -> bool:
        if src not in ancestor:
            p = _run(repo, "merge-base", "--is-ancestor", src, x)
            if p.returncode not in (0, 1):
                raise GitError(f"merge-base {src[:8]}: rc {p.returncode}")
            ancestor[src] = p.returncode == 0
        return ancestor[src]

    rows = []
    for sha, date, subj in _first_parent_log(repo, x, until):
        is_revert = bool(REVERT_SUBJECT_RE.match(subj))
        if not (is_revert or FIX_SUBJECT_RE.match(subj)):
            continue
        shipped = [n for n in _changed_paths(repo, sha) if ships(n)]
        if not shipped:
            continue
        if is_revert:
            # may undo a defect X shipped (r4 N2); never a listed fix
            rows.append({"sha": sha, "date": date, "subject": subj, "kind": "revert",
                         "on_main": "untraceable", "authored": 0, "kept": 0})
            continue
        diff = _git(repo, "-c", "core.quotePath=false", "diff", *DIFF_FLAGS,
                    f"{sha}^", sha, "--", *shipped)
        ranges, inserted, hunked, added = parse_diff(diff)
        hit = False
        for path, spans in ranges.items():
            for start, count in spans:
                blame = _git(repo, *BLAME_PIN, "blame", *BLAME_MOVES, "-s", "-l",
                             "-L", f"{start},+{count}", f"{sha}^", "--", path)
                if any(in_x(s) for s in _blame_srcs(blame)):
                    hit = True
                    break
            if hit:
                break
        if hit:
            kind = "in_x"
        elif inserted or set(shipped) - hunked:
            kind = "additions"
        else:
            continue  # only rewrites lines X never had
        authored, kept = still_on_main(repo, sha, until, added)
        rows.append({"sha": sha, "date": date, "subject": subj, "kind": kind,
                     "on_main": on_main_status(authored, kept),
                     "authored": authored, "kept": kept})
    return rows


def _status(r: dict) -> str:
    """The measured state of the fix on main — the count, never a verdict word."""
    sha, date, n, k = r["sha"][:8], r["date"], r["authored"], r["kept"]
    counted = f"fix on `main`: `{sha}` ({date}) — {k} of its {n} lines remain"
    return {
        "in_place": counted,
        "mostly": counted,
        "partial": counted + " — check",
        "gone": (f"STILL OPEN? none of the {n} lines the fix `{sha}` ({date}) wrote remain "
                 "on `main` (reverted or rewritten) — check"),
        "untraceable": (f"fix `{sha}` ({date}) has no lines of its own to trace "
                        "(it deletes, moves, re-indents, or changes only short tokens) — "
                        "check it is still on `main`"),
    }[r["on_main"]]


def _line(r: dict) -> str:
    return f"- {r['subject']} — {_status(r)}"


def _judge_tag(r: dict) -> str:
    """Judge rows carry the same count as listed rows (r7): k/N, every time."""
    if r["kind"] == "revert":
        return " [revert]"
    if r["on_main"] == "untraceable":
        return " [untraceable 0/0]"
    flag = {"partial": " check", "gone": " STILL OPEN?"}.get(r["on_main"], "")
    return f" [{r['kept']}/{r['authored']} remain{flag}]"


def render(x: str, until: str, rows: list[dict]) -> str:
    found = [r for r in rows if r["kind"] == "in_x"]
    judge = [r for r in rows if r["kind"] in ("additions", "revert")]
    out = [f"### Known issues in this release (X `{x[:8]}`, fixes on `main` through `{until[:8]}`)", ""]
    out += [_line(r) for r in found]
    if not found:
        out.append("- (none found by the blame rule — the list below still needs a human)")
    out += ["", f"<!-- judge by hand: {len(judge)} fix(es) blame cannot place "
                "(insertions, a shipped path with no text hunk, or a revert) -->"]
    out += [f"<!--   {r['sha'][:8]} {r['date']} {r['subject']}{_judge_tag(r)} -->"
            for r in judge]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("x")
    ap.add_argument("--until", default="HEAD")
    ap.add_argument("--repo", default=str(ROOT))
    a = ap.parse_args(argv)
    repo = Path(a.repo)
    try:
        x, until = resolve(repo, a.x), resolve(repo, a.until)
        rows = known_issues(repo, x, until)
    except GitError as e:
        print(f"UNKNOWN — {e}", file=sys.stderr)
        return 2
    print(render(x, until, rows))
    return 0


if __name__ == "__main__":
    sys.exit(main())
