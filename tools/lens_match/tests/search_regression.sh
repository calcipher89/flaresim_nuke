#!/bin/sh
# Lens-search regression: the quick search on the two Hawk references.
# Expect APL50: oval A 5/5 frames PASS, 0 bright extra ghosts (B frame 58 has
# no partner, as in the stage 3 results); VL55: 5/6 observations, 0 bright
# extras.  Run from the repo root after a CPU build; add --mode full for the
# original search.  Outputs go to ${OUT:-/tmp/lens_search}.
T=tools/lens_match/tests
OUT=${OUT:-/tmp/lens_search}
mkdir -p "$OUT"
python3 tools/lens_match/search.py $T/hawk_measured.json $T/spec_hawk.json APL50 -o "$OUT/APL50.lens" --focal 50 "$@"
python3 tools/lens_match/search.py $T/vl55_measured.json $T/spec_vl55.json VL55 -o "$OUT/VL55.lens" --focal 55 "$@"
