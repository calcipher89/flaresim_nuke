#!/usr/bin/env python3
"""
lens_match.py - find the library lens whose ghosts best match a reference.

Part of the "lens from flare" matcher.  Works on the JSON lines written by
flaresim_ghost_probe (one line per lens: per light position, per ghost A-B,
centre / spread / energy).  A reference is a short list of ghosts, each
measured at two or more light positions:

    {"lights": [[lx, ly], ...],
     "ghosts": [{"pos": [[x, y], ...], "size": r, "aspect": a, "energy": e}, ...]}

positions in frame widths from the frame centre (+y up), size = RMS radius
sqrt(sx*sy) in frame widths, aspect = sx/sy, energy = mean RGB energy
(any scale: only ratios between ghosts are used).

Scoring a candidate lens: ghosts are paired with an optimal assignment on
a cost made of position error (in units of the 3% tolerance), log size
error (25%), log aspect error (20%) and log brightness error (2x, after
fitting one global gain).  Bright candidate ghosts the reference doesn't
have are penalised.  Lower is better.

Nothing here renders: it only compares numbers from the stock engine.
"""

import json
import math

POS_TOL = 0.03      # frame widths
SIZE_TOL = 1.25
ASPECT_TOL = 1.20
BRIGHT_TOL = 2.0
UNMATCHED = 25.0    # cost of a reference ghost with no partner
SPURIOUS = 4.0      # cost of a bright candidate ghost the reference lacks
R_FLOOR = 0.0015    # sizes below this are "a point"


def load_db(path):
    out = []
    with open(path) as f:
        for line in f:
            d = json.loads(line)
            if 'error' in d or not d.get('lights'):
                continue
            out.append(d)
    return out


def ghost_table(entry):
    """{(a, b): {'pos': [(x, y) per light], 'size', 'aspect', 'energy', 'vis'}}
    for ghosts seen at every light."""
    per = []
    for L in entry['lights']:
        per.append({(g[0], g[1]): g for g in L['ghosts']})
    keys = set(per[0])
    for p in per[1:]:
        keys &= set(p)
    tab = {}
    for k in keys:
        gs = [p[k] for p in per]
        sizes = [math.sqrt(max(g[4], R_FLOOR) * max(g[5], R_FLOOR)) for g in gs]
        aspects = [max(g[4], R_FLOOR) / max(g[5], R_FLOOR) for g in gs]
        energies = [max((g[6] + g[7] + g[8]) / 3.0, 1e-30) for g in gs]
        tab[k] = {
            'pos': [(g[2], g[3]) for g in gs],
            'size': math.exp(sum(map(math.log, sizes)) / len(sizes)),
            'aspect': math.exp(sum(map(math.log, aspects)) / len(aspects)),
            'energy': math.exp(sum(map(math.log, energies)) / len(energies)),
            'rgb': [sum(g[6 + c] for g in gs) / len(gs) for c in range(3)],
            'vis': max(g[9] for g in gs),
        }
    return tab


MAX_REF_SIZE = 0.25  # a ghost wider than this (RMS, frame widths) is a wash, not a ghost


def reference_from_entry(entry, k=8):
    """The k most visible ghosts of a probed lens, as a reference.  Washes
    that fill the frame are left out: nobody can point at them on a plate."""
    tab = {key: g for key, g in ghost_table(entry).items() if g['size'] < MAX_REF_SIZE}
    top = sorted(tab.items(), key=lambda kv: -kv[1]['vis'])[:k]
    return {
        'lights': [[L['lx'], L['ly']] for L in entry['lights']],
        'ghosts': [dict(v, id='%d-%d' % key) for key, v in top],
    }


# ---------------------------------------------------------------------------
# Optimal assignment (Hungarian, rows <= cols), pure Python.
# ---------------------------------------------------------------------------
def assign(cost):
    n = len(cost)
    if n == 0:
        return []
    m = len(cost[0])
    INF = float('inf')
    u = [0.0] * (n + 1)
    v = [0.0] * (m + 1)
    p = [0] * (m + 1)
    way = [0] * (m + 1)
    for i in range(1, n + 1):
        p[0] = i
        j0 = 0
        minv = [INF] * (m + 1)
        used = [False] * (m + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = INF
            j1 = 0
            for j in range(1, m + 1):
                if not used[j]:
                    cur = cost[i0 - 1][j - 1] - u[i0] - v[j]
                    if cur < minv[j]:
                        minv[j] = cur
                        way[j] = j0
                    if minv[j] < delta:
                        delta = minv[j]
                        j1 = j
            for j in range(m + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    res = [-1] * n
    for j in range(1, m + 1):
        if p[j]:
            res[p[j] - 1] = j - 1
    return res


def geo_terms(r, c):
    pos = max(math.hypot(a[0] - b[0], a[1] - b[1]) for a, b in zip(r['pos'], c['pos'])) / POS_TOL
    sz = math.log(c['size'] / r['size']) / math.log(SIZE_TOL)
    asp = math.log(c['aspect'] / r['aspect']) / math.log(ASPECT_TOL)
    return pos, sz, asp


def score(ref, tab, use_brightness=True, max_cands=30):
    """(cost, details) of a candidate ghost table against a reference."""
    rg = ref['ghosts']
    cands = sorted(tab.values(), key=lambda g: -g['vis'])[:max_cands]
    if not cands:
        return UNMATCHED * len(rg), None
    pad = max(0, len(rg) - len(cands))
    geo = []
    for r in rg:
        row = []
        for c in cands:
            pos, sz, asp = geo_terms(r, c)
            row.append(min(pos * pos + sz * sz + 0.5 * asp * asp, UNMATCHED))
        row += [UNMATCHED] * pad
        geo.append(row)

    gain = 0.0
    cost = geo
    for _ in range(2 if use_brightness else 1):
        a = assign(cost)
        pairs = [(i, j) for i, j in enumerate(a) if j < len(cands) and geo[i][j] < UNMATCHED]
        if not use_brightness or not pairs:
            break
        logs = sorted(math.log(cands[j]['energy'] / rg[i]['energy']) for i, j in pairs)
        gain = logs[len(logs) // 2]
        cost = []
        for i, r in enumerate(rg):
            row = []
            for j, c in enumerate(cands):
                b = (math.log(c['energy'] / r['energy']) - gain) / math.log(BRIGHT_TOL)
                row.append(min(geo[i][j] + 0.5 * b * b, UNMATCHED))
            row += [UNMATCHED] * pad
            cost.append(row)
    a = assign(cost)
    total = sum(cost[i][j] for i, j in enumerate(a))
    if use_brightness and rg:
        # Bright ghosts in the candidate that the reference doesn't have.
        used = set(a)
        vmin = min(r['vis'] for r in rg if 'vis' in r) if all('vis' in r for r in rg) else None
        if vmin is not None:
            for j, c in enumerate(cands):
                if j not in used and c['vis'] * math.exp(-gain) > vmin:
                    total += SPURIOUS
    return total, {'assign': a, 'cands': cands, 'gain': gain}


def check_match(ref, tab):
    """Acceptance check A4/A5 for a candidate against a (noise-free)
    reference: every reference ghost needs a partner within 3% of frame
    width at every light, size within 25% and aspect within 20%.
    Returns (n_pass, n_total, per-ghost rows)."""
    total, det = score(ref, tab, use_brightness=False)
    rows = []
    n_ok = 0
    for i, r in enumerate(ref['ghosts']):
        j = det['assign'][i] if det else -1
        if det is None or j < 0 or j >= len(det['cands']):
            rows.append((r.get('id', i), None, False))
            continue
        c = det['cands'][j]
        pos = max(math.hypot(a[0] - b[0], a[1] - b[1]) for a, b in zip(r['pos'], c['pos']))
        szr = c['size'] / r['size']
        asr = c['aspect'] / r['aspect']
        ok = pos <= POS_TOL and 1 / SIZE_TOL <= szr <= SIZE_TOL and 1 / ASPECT_TOL <= asr <= ASPECT_TOL
        n_ok += ok
        rows.append((r.get('id', i), (pos, szr, asr), ok))
    return n_ok, len(ref['ghosts']), rows
