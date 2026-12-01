#!/usr/bin/env bash
# Build 2x attachment variants (coating 0 and 1, BK7) of every lens in a list
# and probe them.  Usage (from the repo root, after a CPU build):
#   tools/lens_match/tests/make_anamorphic_variants.sh OK_LIST.txt WORKDIR [FOV]
# OK_LIST.txt: one .lens path per line.  Writes WORKDIR/ana/*.lens,
# WORKDIR/ana_list.txt and WORKDIR/dbana.jsonl.
set -u
list=$1; work=$2; fov=${3:-70}
mkdir -p "$work/ana"; : > "$work/ana_list.txt"; : > "$work/ana_fail.txt"
while read -r f; do
  b=$(basename "$f" .lens)
  for c in 0 1; do
    o="$work/ana/${b}__c${c}.lens"
    if python3 lenses/make_anamorphic.py "$f" --squeeze 2 --coating $c -o "$o" >/dev/null 2>&1; then
      echo "$o" >> "$work/ana_list.txt"
    else
      echo "$f" >> "$work/ana_fail.txt"
    fi
  done
done < "$list"
./build/flaresim_ghost_probe --fov "$fov" --grid 16 --top 30 --list "$work/ana_list.txt" > "$work/dbana.jsonl"
