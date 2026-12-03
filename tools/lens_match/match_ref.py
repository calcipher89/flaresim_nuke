#!/usr/bin/env python3
"""
match_ref.py - score probed lenses against ghosts measured on real frames.

Stage 3 of the "lens from flare" matcher.  The reference comes from
measure_ref.py (one entry per frame: light position, labelled ghosts) plus
the spec (which lens, FOV, and the stop of each frame).  A label (A, B, ...)
is the same ghost seen in several frames, so it must be matched by ONE
ghost pair A-B of the candidate in every frame it appears in.

The candidate is probed with flaresim_ghost_probe at exactly the
reference's light positions and stops (--light x,y,fnum, one per frame,
in frame order), FOV and frame aspect.  ref_lights() gives those arguments.

Cost of pairing label L with candidate pair P: the mean over L's
observations of
    (position error / 3%)^2 + (log size error / log 1.25)^2
                            + 0.5 (log aspect error / log 1.2)^2
capped at UNMATCHED.  Observations marked "position" (shape unusable) or
cut by the frame edge only use the position term; "low" observations
count half.  Labels are paired with optimal assignment.  Brightness is not
compared (8-bit graded video), except for the "extra ghost" penalty: a
candidate ghost pair the reference doesn't show, more than EXTRA_RATIO x
brighter (vis) than the dimmest matched ghost of a frame and outside the
light's glare, costs SPURIOUS (at most MAX_EXTRAS of them).

check() is the revised acceptance test A4/A5: every observation of every
label within 3% of frame width, and where shape is usable size within 25%
and aspect within 20%.
"""

import json
import math

from lens_match import assign

POS_TOL = 0.03
SIZE_TOL = 1.25
ASPECT_TOL = 1.20
UNMATCHED = 25.0
FAIL_COST = 4.0     # added to an observation outside tolerance
SPURIOUS = 2.0      # per extra bright ghost pair, + log of how much brighter
EXTRA_RATIO = 3.0
PROMINENCE = 10.0   # a matched ghost may be at most this much dimmer than the
                    # frame's most visible one; extras brighter than this fail A4
R_FLOOR = 0.0015
MAX_SIZE = 0.25     # wider than this (RMS, frame widths) is a wash, not a ghost
NEAR_LIGHT = 0.08   # ghosts this close to the light hide in its glare and starburst


def load_ref(measured_path, spec_path, lens_key):
    """Reference for one lens of the spec: frames (light, fnum) and labels
    with their observations."""
    spec = json.load(open(spec_path))
    meas = {m['on']: m for m in json.load(open(measured_path))}
    info = spec['lenses'][lens_key]
    frames, labels = [], {}
    for on in info['frames']:
        fs = next(f for f in spec['frames'] if f['on'] == on)
        m = meas[on]
        fi = len(frames)
        frames.append({'on': on, 'light': m['light'], 'fnum': fs.get('stop', 0)})
        for lab, g in m['ghosts'].items():
            if lab in info.get('exclude', ()):
                continue
            use = g.get('use', 'full')
            labels.setdefault(lab, []).append({
                'fi': fi, 'pos': g['pos'],
                'size': g.get('size'), 'aspect': g.get('aspect'),
                'shape': use != 'position' and not g.get('touches_edge') and g.get('size') is not None,
                'w': 0.5 if use == 'low' else 1.0,
            })
    # Near-duplicate frames (light moved < 1.5% of width, same stop) share
    # one observation's weight, so 47 and 48 don't count twice.
    for obs in labels.values():
        for o in obs:
            L = frames[o['fi']]
            dup = [p for p in obs if frames[p['fi']]['fnum'] == L['fnum'] and
                   math.hypot(frames[p['fi']]['light'][0] - L['light'][0],
                              frames[p['fi']]['light'][1] - L['light'][1]) < 0.015]
            o['w'] /= len(dup)
    return {'lens': lens_key, 'fov': info['fov'], 'aspect': spec.get('aspect', 2.4),
            'frames': frames, 'labels': labels}


def ref_lights(ref):
    out = []
    for f in ref['frames']:
        out += ['--light', '%.5f,%.5f,%g' % (f['light'][0], f['light'][1], f['fnum'])]
    return out


def frame_tables(entry):
    """Per light: {(a, b): feature dict}."""
    tabs = []
    for L in entry['lights']:
        t = {}
        for g in L['ghosts']:
            sx, sy = max(g[4], R_FLOOR), max(g[5], R_FLOOR)
            t[(g[0], g[1])] = {'pos': (g[2], g[3]), 'size': math.sqrt(sx * sy),
                               'aspect': sx / sy, 'vis': g[9], 'rgb': g[6:9],
                               'light': (L['lx'], L['ly'])}
        tabs.append(t)
    return tabs


def _obs_cost(o, c, faint):
    """Cost of observation o against candidate ghost c; faint = c is far
    dimmer than the frame's most visible ghost, so it is not what the eye
    sees there."""
    pos = math.hypot(o['pos'][0] - c['pos'][0], o['pos'][1] - c['pos'][1]) / POS_TOL
    t = pos * pos
    if o['shape']:
        sz = math.log(c['size'] / o['size']) / math.log(SIZE_TOL)
        asp = math.log(c['aspect'] / o['aspect']) / math.log(ASPECT_TOL)
        t += sz * sz + 0.5 * asp * asp
        fail = pos > 1 or abs(sz) > 1 or abs(asp) > 1
    else:
        fail = pos > 1
    # A step for failing the acceptance check, so a lens that passes beats
    # one that is close everywhere but inside tolerance nowhere.
    if fail or faint:
        t += FAIL_COST
    return min(t, UNMATCHED)


def _visible(c):
    lx, ly = c['light']
    return (c['size'] < MAX_SIZE and
            math.hypot(c['pos'][0] - lx, c['pos'][1] - ly) > NEAR_LIGHT)


def _streak(c):
    """A flat sliver on the light's row: part of the anamorphic streak,
    which the reference shows but nobody labels as a ghost."""
    return c['aspect'] > 4.0 and abs(c['pos'][1] - c['light'][1]) < 0.03


def _seen(c):
    """Could be pointed at on the plate as a ghost of its own."""
    return _visible(c) and not _streak(c)


def frame_peaks(tabs):
    """Per frame, the vis of its most visible ghost."""
    return [max([c['vis'] for c in t.values() if _seen(c)] or [0.0]) for t in tabs]


def score(ref, entry, top=40, detail=False, labels_only=False):
    """Lower is better.  Returns cost, or (cost, details) with detail=True.

    labels_only: only the label-to-ghost cost (no prominence step, no extra
    ghost penalty).  It can only be lower than the full score, so the quick
    library pass uses it on cheap probe features to throw out lenses whose
    ghosts can't land where the reference's do."""
    tabs = frame_tables(entry)
    if len(tabs) != len(ref['frames']):
        raise ValueError('entry was probed at %d lights, reference has %d frames'
                         % (len(tabs), len(ref['frames'])))
    peaks = frame_peaks(tabs)
    # Candidate pairs: the most visible ghosts of each frame, washes left out.
    cand = set()
    for t in tabs:
        vis_sorted = sorted((k for k, c in t.items() if _visible(c)), key=lambda k: -t[k]['vis'])
        cand.update(vis_sorted[:top])
    cand = sorted(cand)
    labs = sorted(ref['labels'])
    if not cand:
        cost = UNMATCHED * len(labs)
        return (cost, None) if detail else cost
    rows = []
    for lab in labs:
        obs = ref['labels'][lab]
        wsum = sum(o['w'] for o in obs)
        row = []
        for k in cand:
            s = 0.0
            for o in obs:
                c = tabs[o['fi']].get(k)
                if c:
                    faint = not labels_only and c['vis'] * PROMINENCE < peaks[o['fi']]
                    s += o['w'] * _obs_cost(o, c, faint)
                else:
                    s += o['w'] * UNMATCHED
            row.append(s / wsum)
        rows.append(row)
    pad = max(0, len(labs) - len(cand))
    for r in rows:
        r += [UNMATCHED] * pad
    a = assign(rows)
    total = sum(rows[i][j] for i, j in enumerate(a))
    # A label whose best partner costs UNMATCHED has no partner.
    matched = {labs[i]: (cand[j] if j < len(cand) and rows[i][j] < UNMATCHED else None)
               for i, j in enumerate(a)}

    # Extra ghosts: a ghost the reference doesn't show that is clearly
    # brighter (EXTRA_RATIO x vis) than the dimmest matched ghost of a frame,
    # outside the light's glare and not part of the streak.  One per pair,
    # its worst frame; cost grows with the log of the ratio, uncapped.
    if labels_only:
        return (total, {'matched': matched, 'extras': [], 'tabs': tabs, 'peaks': peaks}) if detail else total
    used = set(k for k in matched.values() if k)
    extras = {}
    for fi, t in enumerate(tabs):
        mv = [t[k]['vis'] for lab, k in matched.items()
              if k and k in t and any(o['fi'] == fi for o in ref['labels'][lab])]
        if not mv:
            continue
        vmin = min(mv)
        for k, c in t.items():
            r = c['vis'] / vmin
            if k not in used and _seen(c) and r > EXTRA_RATIO and r > extras.get(k, (0, 0))[1]:
                extras[k] = (fi, r)
    extras = [(fi, k, r) for k, (fi, r) in extras.items()]
    total += sum(SPURIOUS * (1.0 + math.log(r / EXTRA_RATIO)) for _fi, _k, r in extras)
    if not detail:
        return total
    return total, {'matched': matched, 'extras': extras, 'tabs': tabs, 'peaks': peaks}


def check(ref, entry):
    """Revised A4/A5.  Returns (n_pass, n_obs, rows, bad_extras).

    One row per observation: (label, frame, pair, pos_err, size_ratio,
    aspect_ratio, rel_vis, ok), where rel_vis = the pair's vis / the frame's
    most visible ghost.  An observation passes when it is within 3% of
    frame width, size within 25% and aspect within 20% (where shape is
    usable), and the pair is no more than PROMINENCE x dimmer than the
    frame's most visible ghost.  bad_extras: unmatched ghosts more than
    PROMINENCE x brighter than a matched one; the lens passes A4 only with
    every observation passing and no bad extras."""
    _cost, det = score(ref, entry, detail=True)
    rows, n_ok, n = [], 0, 0
    for lab, obs in sorted(ref['labels'].items()):
        k = det['matched'].get(lab) if det else None
        for o in obs:
            n += 1
            c = det['tabs'][o['fi']].get(k) if k else None
            on = ref['frames'][o['fi']]['on']
            if not c:
                rows.append((lab, on, k, None, None, None, None, False))
                continue
            pe = math.hypot(o['pos'][0] - c['pos'][0], o['pos'][1] - c['pos'][1])
            sr = c['size'] / o['size'] if o['shape'] else None
            ar = c['aspect'] / o['aspect'] if o['shape'] else None
            pk = det['peaks'][o['fi']]
            rv = c['vis'] / pk if pk > 0 else 1.0
            ok = pe <= POS_TOL and (sr is None or 1 / SIZE_TOL <= sr <= SIZE_TOL) and \
                (ar is None or 1 / ASPECT_TOL <= ar <= ASPECT_TOL) and rv * PROMINENCE >= 1.0
            n_ok += ok
            rows.append((lab, on, k, pe, sr, ar, rv, ok))
    bad = [e for e in (det['extras'] if det else []) if e[2] > PROMINENCE]
    return n_ok, n, rows, bad


def passes(ref, entry):
    n_ok, n, _rows, bad = check(ref, entry)
    return n_ok == n and not bad


def fmt_check(ref, entry):
    n_ok, n, rows, bad = check(ref, entry)
    _c, det = score(ref, entry, detail=True)
    out = ['%d/%d observations pass, %d bright extra ghosts -> %s'
           % (n_ok, n, len(bad), 'PASS' if (n_ok == n and not bad) else 'FAIL')]
    for lab, on, k, pe, sr, ar, rv, ok in rows:
        pair = '%d-%d' % k if k else '-'
        if pe is None:
            out.append('  %s frame %d  %-6s  no ghost' % (lab, on, pair))
            continue
        out.append('  %s frame %d  %-6s  pos %.1f%%  size %s  aspect %s  vis 1/%-5.0f %s' % (
            lab, on, pair, 100 * pe,
            '%.2fx' % sr if sr else '  -  ', '%.2fx' % ar if ar else '  -  ',
            1.0 / max(rv, 1e-9), 'PASS' if ok else 'fail'))
    if det and det['extras']:
        ex = sorted(det['extras'], key=lambda e: -e[2])[:8]
        out.append('  extra ghosts (x brighter than the dimmest match): ' + ', '.join(
            'frame %d %d-%d %.0fx' % (ref['frames'][fi]['on'], k[0], k[1], r) for fi, k, r in ex))
    if det:
        near = []
        for fi, t in enumerate(det['tabs']):
            pk = det['peaks'][fi]
            for k, c in t.items():
                if c['size'] < MAX_SIZE and not _visible(c) and pk > 0 and c['vis'] > pk:
                    near.append((c['vis'] / pk, ref['frames'][fi]['on'], k))
        if near:
            near.sort(reverse=True)
            out.append('  hidden in the light\'s glare (x the brightest counted ghost): ' + ', '.join(
                'frame %d %d-%d %.0fx' % (on, k[0], k[1], r) for r, on, k in near[:5]))
    return '\n'.join(out)


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(description='Rank probed lenses against a measured reference.')
    ap.add_argument('measured')
    ap.add_argument('spec')
    ap.add_argument('lens', help='lens key in the spec, e.g. APL50')
    ap.add_argument('db', nargs='?', help='probe JSON lines; omit to print the probe arguments')
    ap.add_argument('-n', type=int, default=15)
    a = ap.parse_args()
    ref = load_ref(a.measured, a.spec, a.lens)
    if not a.db:
        print('--fov %g --aspect %g %s' % (ref['fov'], ref['aspect'], ' '.join(ref_lights(ref))))
        raise SystemExit
    res = []
    for line in open(a.db):
        e = json.loads(line)
        if 'error' in e or not e.get('lights'):
            continue
        res.append((score(ref, e), e))
    res.sort(key=lambda r: r[0])
    for s, e in res[:a.n]:
        n_ok, n, _rows, bad = check(ref, e)
        print('%7.2f  %d/%d  extras %d  %s' % (s, n_ok, n, len(bad), e['file']))
