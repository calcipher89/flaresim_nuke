# Lens from flare (stage 1, experimental)

Tools for finding a lens prescription whose flare, rendered by the stock
FlareSim+ engine, matches a reference. Nothing here changes the engine.
Plan and history: the project's `planning/lens_from_flare_handover.md`.

## Pieces

- `ghost_probe.cpp` builds `flaresim_ghost_probe` (CPU only, part of the
  normal `-DFLARESIM_BUILD_PLUGINS=OFF` build). It traces every ghost pair
  A-B of each lens with the node's ray setup (parallel rays over the front
  surface, round iris, 650/550/450 nm, the engine's area boost) and prints one
  JSON line per lens. For each light position and ghost, it records:
  - centre in frame widths from the frame centre (+y up),
  - RMS spread,
  - RGB energy,
  - a visibility score (energy / area), used to pick the ghosts a viewer notices.

  Only light that lands inside the frame is counted, because that is all a
  plate can show. A coarse 48x48 pass finds the part of the pupil that gets through, then an
  N x N pass (`--grid`, 24 by default) fills it.

  ```
  flaresim_ghost_probe --fov 40 --light 0.25,0.12 --light -0.3,0.08 --list lenses.txt > db.jsonl
  ```

- `lens_match.py` scores a candidate lens against a reference, which is a few
  ghosts, each measured at two or more light positions. The ghosts are paired
  by optimal assignment, with a cost built from:
  - position error, in units of 3% of frame width,
  - log size error (25%),
  - log aspect error (20%),
  - log brightness error (2x, after one global gain).

  Bright ghosts in the candidate that the reference doesn't have are penalised.
  `check_match()` is the pass/fail check: every reference ghost must be within
  3% of frame width at every light, with size within 25% and aspect within 20%.

- `measure_ref.py` measures ghosts on reference frames: light position,
  then per ghost box its centre, RMS size and aspect, after subtracting a
  light-off frame when there is one. Compact ghosts use the blob's moments;
  big soft ovals use a hand-placed ellipse from the spec (an automatic rim fit
  is there but not stable enough). `tests/spec_hawk.json` is the spec used
  for the Hawk APL 50 / V-Lite 35 frames (images not in the repo).

  ```
  python3 measure_ref.py spec.json --sheet ghosts.jpg > measured.json
  python3 measure_ref.py spec.json --jitter   # box-sensitivity table
  ```

- `match_ref.py` (stage 3) scores probed lenses against `measure_ref.py`
  output: each labelled ghost must be one ghost pair in every frame it was
  seen, prominent enough to be what the eye sees, with no unmatched ghost
  much brighter.  `shortlist.py` picks lenses from a coarse library pass.
- `refine.py` adjusts a lens with a front attachment (attachment power,
  glass, apertures, spacing, coating, small curvature changes) within
  plausibility limits, and writes one .lens per reference stop.

  ```
  python3 match_ref.py measured.json spec.json APL50          # probe arguments
  flaresim_ghost_probe <those> --coarse 24 --grid 12 --list lib.txt > db.jsonl
  python3 shortlist.py measured.json spec.json APL50 db.jsonl 40 > short.txt
  python3 refine.py measured.json spec.json APL50 START.lens -o out.lens --focal 50
  ```

## Lens search in one command (search.py)

`search.py` runs the whole lens search: library pass, shortlist, refine and
the final check, and writes one .lens per reference stop.

```
python3 search.py measured.json spec.json APL50 -o APL50.lens --focal 50              # quick (default)
python3 search.py measured.json spec.json APL50 -o APL50.lens --focal 50 --mode full  # original 10-20 min search
```

- **First run on a machine** makes the library's anamorphic attachment
  variants (1,370 files, a few seconds) in `~/.nuke/FlareSim/lens_match_cache`
  (`FLARESIM_LENS_MATCH_CACHE` to move it).  `--setup-only` does just that.
- The probe is found next to the scripts (installed), at
  `build/flaresim_ghost_probe[.exe]` (or `build/Release/`), or set
  `FLARESIM_GHOST_PROBE`.
- **Installed with the plugin**: `cmake --install` (and the release zips)
  put the probe, `search.py`, `refine.py`, `match_ref.py`, `lens_match.py` and
  `make_anamorphic.py` in `lens_match/` next to the plugin; the library is
  the plugin's `lenses/lens_files` (`FLARESIM_LENS_MATCH_LIBRARY` overrides
  it).  These scripts use only the Python standard library, so Nuke's own
  Python runs them.
- **For a front end**: `--progress` prints
  `@progress {"stage", "label", "stage_frac", "frac"}` lines on stdout
  (stages setup, estimate, library, shortlist, refine, final; `frac` is 0-1
  over the whole run), and `--json PATH` writes the result: `status`
  (pass / fail / error with `message`), the `.lens` per stop, one row per
  observation with the reference ghost and the lens's ghost (positions and
  sizes in frame widths, as `measure_ref.py`), extra ghosts, runner-up starts
  and per-stage times.
- **Quick mode** (default):
  1. Estimate every library lens on 3 of the reference's frames (chosen far
     apart): each ghost's pupil patch is found with a paraxial trace, then
     searched with 4 x 4 real green rays and measured with 8 x 8 on the
     patch they find.  Ghosts whose paraxial energy is within 100x of the
     lens's brightest get a closer look when that finds too little: the box
     searched again with 8 x 8 and 16 x 16 rays, a few-ray patch re-measured
     with 8 x 8 (`--hybrid 4 --hybrid-fine 8 --hybrid-retry 16 --hybrid-zoom 8
     --hybrid-gate 100 --hybrid-drop --top 80`).  Ghosts still with too few
     rays to trust are left out.
  2. The best 60 (both coatings) are probed with the fast probe below on
     every frame and scored; the best 12 are traced in full and ranked again.
  3. The best start (most passing observations, then score) is refined with
     the fast probe: every ghost estimated as in 1 (6 x 6 then 5 x 5 rays),
     then the brightest not yet traced is traced in full, again and again,
     until the 6 brightest are real and the rest under 1/30 of the brightest
     (`--hybrid 6 --hybrid-fine 5 --hybrid-retry 24 --hybrid-gate 100
     --hybrid-full 6 --full-ratio 30 --hybrid-fallback 0.5`; a lens whose
     paraxial boxes miss more than half its ghosts, such as a fisheye, is
     traced in full).  On APL 50 and VL 55 variants it gives the same scores
     as the full trace.  A phase stops after 6 generations without a gain of
     0.01, and the geometry is searched once and both coatings scored on it.
  4. The final check traces every ghost in full (grid 32), as before.
- **Full mode** (`--mode full`) is the original search: every library lens
  with both coatings traced in full, shortlist 60, the best 4 refined with
  every ghost traced in full, every generation run, once per coating.  Use it
  when the quick search doesn't find a lens that passes.

The probe also uses every core for a single lens (jobs per lens, light and,
for few lenses, ghost pairs), which speeds up the final check and refine.

Results (4-core cloud box; Rainbow-PC, i7-10700K, see the PR for its times):

| | old search | quick search |
|---|---|---|
| library pass, APL 50 (1,370 lenses, 5 frames) | 7 min 45 s (one coating) | ~35 s estimate + ~5 s fast probe |
| APL 50 end to end | 10-20 min | ~50 s: same Fujinon 45/4 start, oval A passes 5/5 frames, no bright extra ghosts |
| VL 55 end to end | 10-20 min | ~65 s: same Sigma 132 start, 5/6 observations, no bright extra ghosts |

## Findings so far (2026-12-01)

- **Measure at the real light positions.** A ghost's position is not a fixed
  multiple of the light's position. Many ghosts drift 10-30% off a straight
  line as the light moves, so candidates must be probed where the reference's
  light actually was.
- **Grid 16 is enough for the library pass.** Its median position difference
  from grid 40 is 0.2% of frame width. Run the final check at grid 32.
- **Library pass time.** About 5 minutes for 1,366 spherical lenses on 4 CPU
  cores at grid 16.
- **Hidden-lens test** (`tests/hidden_lens_test.py`, 20 spherical and 9
  anamorphic lenses). The reference had camera and light errors added: field of
  view ±5%, light position ±1.5%, one ghost missing, and per-ghost noise.
  - **Lens is in the library:** the true lens ranked #1 in 19 of 20 spherical
    cases, and the result passed all 8 ghosts. 4 of 6 anamorphic cases passed;
    the 2 misses were fisheyes with attachments.
  - **Lens is not in the library:** the closest other lens gets a median of 3
    of 8 ghosts right on spherical lenses, and about 1 of 8 on anamorphics.
  - **Attachment glass matters.** A different attachment glass alone (SF6
    instead of BK7) moves the ghosts enough that the base lens ranks #13-#494.
  - **What it means:** the search identifies lenses well, but a lens that isn't
    in the library needs the refinement step, especially of the anamorphic
    attachment.

## Stage 2 findings (2026-12-02)

- The Hawk references show only 2-4 distinct ghosts per lens, mostly with the
  light near the frame centre, so the match criterion is "all visible ghosts"
  rather than 8.
- Ghost brightness from 8-bit graded video is not usable; match position,
  size and aspect.
- The stop changes between frames (T2.2-T4), which changes ghost size, so
  each frame needs its own stop.

## Stage 3 findings (2026-12-02)

- APL 50: the big oval passes in all 5 frames, with no unwanted bright ghost,
  for two refined lenses (a 50/1.4 and a 45/4 with a ~124 mm attachment). The
  small warm spot seen in one frame does not.
- V-Lite 35: not reached; the reference measurements look inconsistent.
- A score that ignores brightness entirely matches big ghosts to faint ones;
  the matched ghost must be among the frame's most visible.

## Stage 4-5 findings (2026-12-02)

- In Nuke the oval lands inside the reference ellipses for both APL 50 lenses
  (`tests/render_s4_hawk.py`). The 45/4-based one gives the smoother oval.
- A starter look for it, global knobs only (`tests/looks/hawk_apl50_fujinon_starter.json`,
  rendered with `tests/render_s5_look.py`): tight blue-lavender haze (radius 0.08),
  blue-white starburst, a horizontal streak from two seeded rays
  (rays_seed 2386579, rays_angle 49.627 puts them at 0 and 180 degrees), and a
  colour-only tint on ghost 8-16. Fitted per layer against the on/off pair 47/50:
  veil within about 10-40 % per ring, streak within about 30 % out to 350 px.
- The uncoated attachment is needed: coated, its streak is about 25x too faint.
- Haze and Flare Gain are per shot: the reference light varies ~4x between
  takes, and frame 58 carries a wide veil (radius ~0.7) the other takes don't.
- Look v2 (pass 4): sharper, longer starburst (Scale 0.15, Softness 0.005,
  Reach 2, Gain 15). Its six spikes already sit at the reference's angles
  (45/105/165/225/285/345 degrees); they were just too soft. Frame 58 gets
  per-shot settings in the look's `_per_frame` (wide haze, radius 0.67) and a
  border flare: no ghost of the lens brightens the frame corners, so it's a
  dirt image (`tests/make_border_flare.py`) on the dirt input, Dirt Gain 0.12.
  The veil in 58 is now within about 10 % per ring.
- Look v3 (pass 5): haze refitted with Haze Shape 0.85 and Haze Core Tint so
  the veil is whiter near the light and bluer outward (radius 0.12, gain
  0.0247); frame 58 per-shot haze is the shaped glow only; border flare ramp
  refitted (now within ~8 % by frame-ellipse radius); oval override bluer with
  its own blur. Veil rings within ~15 % in 47 and 58.
- Look v4 (pass 7): the streak now comes from the lens's own on-light ghost
  (`0-1 streak=5.2,0.1875,0.001,16`: flat bar, hard end at ~400 px, within
  ~10 % of the frame-47 reference), the full-width line ghost 2-3 is off, and
  the rays (6, seed 1396273, angle 139.27) draw the dominant 45/225 degree
  spike pair plus four faint uneven spikes; starburst gain down to 5. Haze
  core tint warmer (core R/G 0.85 vs ref 0.93).
- Look v6b (pass 9, stage 9): the reference spikes are broad soft wedges
  (11-15 degrees wide), not lines, so the rays are now one wide pair (2 rays,
  seed 1920692, angle -95.376 puts them at 45/225; width 4.5, length 0.06,
  gain 3). The starburst is used as the soft white core bloom (gain 13,
  scale 0.2, softness 0.02, warm tint): frame 47's core is within ~5 % out to
  60 px. Streak colour bluer; haze core tint less red (47 mid ring R/G 0.72 vs
  ref 0.65). Spike strength is per shot (the flashlight adds to it): frame 58
  gets Flare Gain 1.2, a bigger core (starburst gain 38, softness 0.05) and a
  16-ray star (gain 4, width 2.5). Border flare image flipped
  (`make_border_flare.py --flip`) so it peaks bottom-right. Fresh review:
  ~7.5/10. Open: frame 58 core edge too hard and its star too regular, streak
  thinner and less blue than the reference, 225 wedge fades slower.
- Look v7 (pass 10): frame 47 streak back to the reference colour (within
  ~5 % in level, width and colour); frame 58 gets its own `ghost_overrides`
  per shot: a thick streak shifted left (`0-1 streak=11,0.11,0.002,16
  offset=-250,0`) like the reference's bright left bar, plus a softer core
  (starburst softness 0.06) and wider spikes. Fresh review ~7.8/10. Open: the
  frame 58 core still shows regular petal lobes, the 225 wedge fades slower
  than the reference, and two lumps sit on the streak in frames 45/70.
- Look v8 (pass 11): the reference's spikes are many fine rays, bunched at
  45/225 degrees, so the rays are now 40 thin rays (width 1.2) from a seed
  that bunches them there (rays_seed 15367, rays_angle 39; found by scoring
  value-weighted ray counts in opposite 16-degree windows). Fine angular
  detail at 90-140 px from the light now matches frame 47 (rms 0.031 vs ref
  0.032); frame 58 (per shot, rays gain 2) is about 1.5x the reference.
