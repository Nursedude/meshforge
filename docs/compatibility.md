# Compatibility record

Which versions of the domain's four repos are known to work together — measured,
not promised. A row here says "this combination ran together on the reference
fleet and passed the named check on this date". Anything not in a row is
**untested**, not "incompatible".

## Release tags

Each tag sits on the commit where that version was set, not on a later HEAD.

### How a release is cut (when it is ready)

There is no release date. We expect about one a quarter, and quality decides, not
the calendar or the version number. (Until 2026-12-24 this page said monthly;
v0.7.0 to the first possible v0.8.0 took 11 weeks.)

MeshForge commits straight to `main` and the reference fleet runs `main`, so
HEAD has soaked nowhere and no single commit stays on the fleet for a week.
A release therefore tags a commit **X** whose code has *soaked as an
ancestor*:

1. **Pick X** on `main`, at least 7 days old, with CI green for that exact SHA.
2. **Soak:** for the 7 days after X reached the fleet, every deploy carried X
   (X or later commits), and `scripts/honest_status.sh` exited 0 on them.
3. **List the known issues (operator 2026-12-01):** every `fix:` or
   `security:` commit on `main` after X, up to the day the release is cut,
   that rewrites shipped lines X already had (`git blame` on the fix's
   parent) — call them K. Shipped means everything except tests, harness
   config and prose Markdown (`ships()` in the script is the rule). K is NOT
   cherry-picked: X ships as it ran. Each entry names the `main` commit
   that fixes it and **how many of that fix's own lines are still on
   `main`** ("k of N of its lines remain") — the measurement only, never
   the word "fixed". Half or fewer → "check"; none → "STILL OPEN?"
   (reverted or rewritten since). "Remain" measures the fix's text, not
   that it still guards the same code: a block moved within its file can
   still read as remaining.
   `scripts/release_known_issues.py <X>` prints the list; a human reads it,
   settles every "check", and may drop an entry only with a written reason
   (e.g. the old line was moved, not wrong). Fixes that only insert lines
   (a missing guard), and reverts, have nothing to blame; the script lists
   them under "judge by hand", and a human decides whether X carried that
   defect.
4. **Build the release commit:** X, then one commit that changes only the
   version and the changelog: `src/__version__.py`, the places
   `scripts/version_consistency_check.py` pins to it (`pyproject.toml`, the
   README badge and heading), what `scripts/readme_stats.py --update`
   rewrites, the "Known gaps (as of ...)" heading in `SECURITY.md`, and
   `CHANGELOG.md`. The changelog's **"Known issues
   in this release"** section lists K. CI must be green for that exact SHA.
   Apart from the version string, this is the code the fleet ran.
5. **Stranger drill:** the virtual install drill (1.0 gate 5) passes on the
   release commit. The drill installs the commit it is dispatched on, and the
   release commit is on no branch, so push a candidate tag first and run
   `gh workflow run stranger_drill.yml --ref <candidate-tag>`; delete the
   candidate tag once the real one is pushed.
   **Upgrade drill (operator 2026-12-28), a condition for the tag:**
   `gh workflow run upgrade_drill.yml --ref <candidate-tag> -f from=<last release>`
   passes too. It installs the last release on throwaway boxes, upgrades them
   the two ways [install.md](install.md) names, and needs every promise the
   notes make about an upgrade to hold and a mesh text to arrive. A promise
   that does not hold is fixed, or the notes say what really happens. The
   summary also says if the old box bridged only after help: put that in the
   notes too.
6. **Tag, then merge (operator 2026-12-28):** the tag points at the release
   commit. Right after it is pushed, merge the tag into `main`
   (`git merge --no-ff <tag>`) and push. That brings `main` the version bump
   and the changelog, and it is the one merge this trunk takes. Check it with
   `git merge-base --is-ancestor <tag> origin/main`. Without the merge, a box
   installed from the tag cannot update: `update.sh` keeps the old code and
   the app refuses. With it, updating moves that box to `main`. The release's
   date goes in the table below, and a "Tested together" row records the
   checks.
7. **Nothing qualifies → no release yet.** Waiting is an honest result; a forced
   tag is not.

A release says "this exact code ran for a week on real radios, and here is
every later fix on `main` that touched its shipped code, and whether that
fix is still in place" — not "bug-free", and not every defect: one fixed
under another commit type, or not fixed yet, is not on the list. If a known issue matters to you, run `main` or wait for the next
release. 1.0 has no date; its gates are separate.

*Why not cherry-pick the fixes onto X (the 2026-11-28 rule)?* Measured
2026-12-01: for X on 11-14 and 11-17, 9 and 20 of the shipped fixes to X's
own code conflicted in code when cherry-picked, because each sat on later
feature commits. At 10–19 fixes a day no X could qualify, and the cherry-picked
combination would never have run anywhere. November shipped nothing under it.

| Repo | Tag | Commit | Date |
|---|---|---|---|
| [meshforge](https://github.com/Nursedude/meshforge) | `v0.7.0-beta` | `13b9a739` | 2026-10-15 |
| [meshanchor](https://github.com/Nursedude/meshanchor) | `v0.3.0-beta` | `8d59f000` | 2026-10-15 |
| [meshforge-maps](https://github.com/Nursedude/meshforge-maps) | `v0.7.4-beta` | `d13dde4` | 2026-04-14 |
| [meshing_around_meshforge](https://github.com/Nursedude/meshing_around_meshforge) | `v0.6.0` | `e33911b` | 2026-07-07 |

## Tested together

| As of | meshforge | meshanchor | meshforge-maps | meshing_around_meshforge | Check |
|---|---|---|---|---|---|
| 2026-10-18 | `12c39388` (0.7.0-beta + 71) | `3fd84b20` (0.3.0-beta + 30) | `b20a93a1` (0.7.4-beta + 77) | `b17ca52` deployed on the field node — **not checked** against MeshForge | MeshForge 9/9 fleet boxes and MeshAnchor 1/1 at those SHAs, maps on all 4 boxes that run it (`fleet_pull`); CI green for each SHA; `scripts/honest_status.sh` full run exit 0 on the last code change (`ff94052a`) and every fleet leg PASS at `12c39388` (`--quick`: suite leg skipped, covered by CI); maps CI runs its core-health contract test against MeshForge's real `SharedHealthState` |

## What is pinned by a test, not by this table

- **meshforge-maps ⇄ meshforge (health DB):** `tests/test_core_health_contract.py` in
  meshforge-maps builds the DB with MeshForge's own producer on every CI run. A
  schema change in MeshForge fails maps CI the same day.
- **meshforge ⇄ meshanchor (shared files):** `scripts/parity_check.py` in meshforge
  byte-locks the twinned files (RNS init, canonical message, the queue outage mixin, …).

## Known gaps

- meshforge-maps' `manifest.json` declares `min_meshforge_version: 0.5.0`; nothing
  has tested maps against MeshForge older than the row above.
- meshing_around_meshforge has no automated check against MeshForge.
