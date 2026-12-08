# DOC-SHOW — README design grilling (2026-12-08)

**Verdict:** operator "yes to all" (2 rounds, 18 Q, 11:1x HST). DOC-SHOW moves NEXT → NOW, capped at 3 slices.
**Design:** artifact "MeshForge + MeshAnchor — README Upgrade: Research & Design", https://claude.ai/artifact/KeTH2AVBLZnwG6yAEy69FW (12-03).
**Seed:** `plans/doc_show_2026_11_30.md` (the Pi-sizing half now lives in DOC-HW-SIZE).

## Slices (in order; MA twin follows each MF slice once it's accepted, porting the shape, not the words)

1. **DOC-STALE** — lands BEFORE the v0.8.0 tag, docs only.
   - Delete `docs/VISUAL_GUIDE.md` (v0.4.6, GTK). Nothing links it except the CHANGELOG (history).
   - Fix `docs/meshforge.1` (it ships): put its version under a STAT drift check, drop `meshforge-gtk`, list the real commands.
   - Rewrite `docs/USAGE.md` to current commands only. It stays because `src/launcher.py:286` points at it.
   - Generate the `install.md` profile table with `gen_profiles_doc.py` (it says 5 profiles; the code has 6).
   - Take the version out of the `config_templates/*.conf` headers (they say 0.4.3-beta).
   - **Accept:**
     - a regression test bans `gtk` / `0.4.6` / `Meshtasticd_interactive_UI` in `docs/` outside allowlisted history lines (e.g. the MF005 row in `development.md`);
     - a planted violation fails that test;
     - `readme_stats.py --check` exits 0;
     - a non-author `code-review medium`, then CI green for the SHA, a deploy, and `honest_status` exit 0.
   - **MA, same day:** wire MeshAnchor's static "tests-passing" badge to its real CI, or remove it.
2. **DOC-IMG** — a guard before the first image: every image the README references exists, is ≤500 KB (hero ≤1 MB) and has non-empty alt text. It must fail on a planted broken link first.
3. **SHOW** — images go in `docs/img/readme/`.
   - **Hero:** an island-zoom map with labels hidden and no per-node pins. The operator OKs the crop. Every PNG gets an MF015 eyeball.
   - **Gallery (3-up):** TUI main menu, live NOC map, a message's legs (absorbs SHOW-1).
   - **Stills only, no GIF.** TUI captures are text rendered to SVG (`tui_smoke` + `freeze`), on CI from Demo Mode, never from a live box.
   - **Captions** carry the tier and the capture date. Alt text states the numbers.
   - **Untiered features get no picture** (Tactical Ops, Emergency Mode, Fleet Truth, meshing-around) until TRUTH-1 tiers them.
   - **The message-legs still waits** for the post-cut inbox fix slice. No picture of a known v0.8.0 defect.

## Decided

- Field-Tested / Beta in both repos; MeshAnchor also keeps "Inherited".
- In-repo markdown only, no docs site (About → How-to Guides reads it offline).
- The README leads with the ONE thing; breadth appears as doors by reader, not a longer list.

## Follow-ons

- **DOC-DOORS** (folded into DOC-1): "Find your door" + `docs/start/<reader>.md` + 3 first guides, each ending in "It works when". Accept = the gate-5 virtual drill passes on the new commands.
- **DOC-TPL** (folded into DOC-1): 3 doc templates + a generated `docs/templates.md` with `--check`.
- **DOC-HW-SIZE:** see `plans/doc_show_2026_11_30.md` "Owed".
- **BOT-PLUGIN:** `src/plugins/meshing_around.py` clones upstream, not the fork. Point it at the fork, or delete it once proven unloaded (static grep 12-08: no importer, BELIEVED). After the tag.
