#!/usr/bin/env python3
"""shortlist.py MEASURED SPEC LENS DB N > list.txt

Lenses worth a closer look after a coarse library pass: the N best by
score plus the N/2 with the most passing observations (ties by score)."""
import json
import sys

sys.path.insert(0, __import__('os').path.dirname(__file__))
from match_ref import load_ref, score, check  # noqa: E402

meas, spec, lens, db, n = sys.argv[1:6]
n = int(n)
ref = load_ref(meas, spec, lens)
res = []
for line in open(db):
    e = json.loads(line)
    if 'error' in e or not e.get('lights'):
        continue
    res.append((score(ref, e), check(ref, e)[0] - 3 * len(check(ref, e)[3]), e['file']))
by_score = sorted(res)[:n]
by_pass = sorted(res, key=lambda r: (-r[1], r[0]))[:n // 2]
seen = []
for r in by_score + by_pass:
    if r[2] not in seen:
        seen.append(r[2])
print('\n'.join(seen))
