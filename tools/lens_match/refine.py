#!/usr/bin/env python3
"""
refine.py - adjust a front-anamorphic lens until its ghosts match a reference.

Stage 3 of the "lens from flare" matcher.  Starts from a .lens whose first
four surfaces are a make_anamorphic.py attachment (negative cylinder, gap,
positive cylinder) and changes only physical things:

  attachment  power (both cylinders scaled together; the gap is re-solved so
              it stays afocal at the same squeeze), glass index (Abbe follows
              a crown-flint line), clear apertures, distance to the lens,
              coating (0 or 1, scored on the searched geometry)
  bends       optional curvature changes (+-BEND_MAX) of chosen surfaces of
              the taking lens; afterwards the taking lens is rescaled to its
              original focal length and the back focus re-solved, so the
              lens still focuses at infinity

The stop of each frame comes from the reference (probe --light x,y,fnum).
The optimiser is a small (1+8) evolution strategy: each generation writes
8 variants and probes them in one flaresim_ghost_probe call.  By default it
runs the quick search (fast probe: only the bright ghosts traced in full;
a phase stops after PATIENCE generations without a gain of MIN_GAIN; the
geometry is searched once and every coating scored on it).  --full-search
is the original: every ghost traced in full, every generation, once per
coating.  The final check always traces every ghost in full.  The score is
match_ref.score().  Nothing here changes the engine.

    python3 refine.py MEASURED.json SPEC.json APL50 START.lens -o OUT.lens \
        [--bends none|matched|all] [--gens 30] [--full-search]
"""

import argparse
import json
import math
import os
import random
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import match_ref  # noqa: E402

def _find_probe():
    exe = 'flaresim_ghost_probe' + ('.exe' if os.name == 'nt' else '')
    build = os.path.join(HERE, '..', '..', 'build')
    # Installed next to the plugin, the probe sits beside the scripts.
    for p in (os.path.join(HERE, exe), os.path.join(build, exe), os.path.join(build, 'Release', exe)):
        if os.path.exists(p):
            return os.path.normpath(p)
    return os.path.normpath(os.path.join(build, exe))


PROBE = os.environ.get('FLARESIM_GHOST_PROBE') or _find_probe()
BEND_MAX = 0.15     # curvature change, fraction of the original
MAX_ATTACH_LEN = 2.5   # attachment length (front surface to lens) / focal length
MAX_STOP_OPEN = 1.3    # the stop may open at most this much past the start file's
PENALTY = 1000.0       # per plausibility problem: such a lens is never kept
SA_PER_R = 0.65     # a curved surface's semi-aperture must stay under this x |R|
PATIENCE = 6        # quick search: stop a phase after this many generations without an improvement of MIN_GAIN
MIN_GAIN = 0.01     # (scores are ~1-30; one failed check costs 4)
# Fast probe during the search: every ghost is estimated from its paraxial pupil
# patch with a few real rays, then the 6 brightest and any within 30x of the
# brightest are traced in full (the final check always traces every ghost in full).
# On APL 50 and VL 55 variants this gives the same scores as the full trace.
FAST_ARGS = ['--hybrid', '6', '--hybrid-fine', '5', '--hybrid-retry', '24', '--hybrid-gate', '100',
             '--hybrid-full', '6', '--full-ratio', '30', '--hybrid-fallback', '0.5']
FAST = True


# ---------------------------------------------------------------------------
# .lens parsing / writing (keeps every column)
# ---------------------------------------------------------------------------
def parse(path):
    head, rows = {}, []
    in_s = False
    for raw in open(path, encoding='utf-8', errors='replace'):
        line = raw.split('#')[0].strip()
        if not line:
            continue
        if not in_s:
            if line.startswith('surfaces:'):
                in_s = True
            elif ':' in line:
                k, v = line.split(':', 1)
                head[k.strip()] = v.strip()
            continue
        t = line.split()
        if len(t) < 6:
            continue
        r = None if t[0].lower() == 'stop' else (0.0 if t[0].lower() == 'inf' else float(t[0]))
        rows.append({'r': r, 't': float(t[1]), 'n': float(t[2]), 'v': float(t[3]),
                     'sa': float(t[4]), 'c': int(float(t[5])),
                     'kind': t[6] if len(t) > 6 else 'sph', 'ry': float(t[7]) if len(t) > 7 else None})
    return head, rows


def write(path, head, rows, comment):
    out = ['# ' + l for l in comment.splitlines()] + ['']
    for k, v in head.items():
        out.append('%s: %s' % (k, v))
    out += ['', 'surfaces:', '# radius  thickness  ior  abbe  semi_ap  coating  type']
    for s in rows:
        r = 'stop' if s['r'] is None else ('%.4f' % s['r'])
        line = '  %-12s %-10.4f %-8.5f %-6.1f %-9.4f %-3d' % (r, s['t'], s['n'], s['v'], s['sa'], s['c'])
        if s['kind'] != 'sph' or s['ry'] is not None:
            line += ' %s' % s['kind']
        if s['ry'] is not None:
            line += ' %.4f' % s['ry']
        out.append(line)
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(out) + '\n')


def curv(s, vertical):
    r = s['r']
    if r is None or r == 0.0:
        return 0.0
    k = s['kind']
    if vertical:
        if k in ('cyl_y', 'cylinder_y'):
            return 0.0
        if k == 'toric' and s['ry'] is not None:
            return 1.0 / s['ry'] if s['ry'] else 0.0
    elif k in ('cyl_x', 'cylinder_x'):
        return 0.0
    return 1.0 / r


def paraxial(rows, vertical, y=1.0, u=0.0):
    n = 1.0
    for i, s in enumerate(rows):
        u = (n * u - y * curv(s, vertical) * (s['n'] - n)) / s['n']
        n = s['n']
        if i < len(rows) - 1:
            y += s['t'] * u
    return y, u


def focal(rows, vertical=True):
    _y, u = paraxial(rows, vertical)
    return -1.0 / u if abs(u) > 1e-12 else 0.0


def stop_index(rows):
    return next((i for i, s in enumerate(rows) if s['r'] is None), -1)


def stop_for(rows, N):
    """Stop semi-aperture for f/N, judged like the probe's --light x,y,N:
    vertical paraxial entrance pupil = f_vertical / N."""
    i = stop_index(rows)
    if i < 0:
        return None
    y, u, n = 1.0, 0.0, 1.0
    for s in rows[:i]:
        u = (n * u - y * curv(s, True) * (s['n'] - n)) / s['n']
        n = s['n']
        y += s['t'] * u
    return abs(y) * focal(rows, True) / (2.0 * N)


def a7_problems(rows, glass_rows=None, skip_sa=()):
    """Plausibility (criterion A7) of a prescription.  Glass ranges are only
    checked on glass_rows (the parts refine.py changes); the taking lens
    keeps its own glasses, which may include fluorite-like ones."""
    p = []
    for i, s in enumerate(rows):
        if glass_rows is not None and i not in glass_rows and s['n'] > 1.0001:
            s = dict(s, n=1.5, v=60)
        if s['t'] < 0:
            p.append('surface %d: negative thickness' % i)
        if s['n'] > 1.0001 and not (1.45 <= s['n'] <= 1.95 and 20 <= s['v'] <= 90):
            p.append('surface %d: glass n %.3f Abbe %.0f outside 1.45-1.95 / 20-90' % (i, s['n'], s['v']))
        if s['r'] and i not in skip_sa and s['sa'] >= 0.98 * abs(s['r']):
            p.append('surface %d: semi-aperture %.1f >= radius %.1f' % (i, s['sa'], abs(s['r'])))
    return p


# ---------------------------------------------------------------------------
# Parameterisation
# ---------------------------------------------------------------------------
def abbe_for(n):
    """A plausible Abbe number for an optical glass of index n (crown-flint line)."""
    return max(20.0, min(70.0, 64.0 - (n - 1.517) * 105.0))


class Model:
    """x = [log power scale, glass index, log aperture scale, spacing,
            bend_1 ... bend_k] for the attachment (rows 0-3) and the bent
    taking-lens surfaces."""

    def __init__(self, path, bends=(), fnum=0.0):
        self.head, self.rows = parse(path)
        self.fnum = fnum   # stop set to f/fnum (the widest reference stop)
        a = self.rows[:4]
        if not (a[0]['kind'] == 'cyl_y' and a[3]['kind'] == 'cyl_y'):
            raise ValueError('%s: first four surfaces are not a make_anamorphic attachment' % path)
        self.squeeze = abs(a[3]['r'] / a[0]['r'])
        self.base = self.rows[4:]
        self.f0 = focal(self.base, True)
        self.bends = list(bends)
        # Converted prescriptions sometimes carry a diameter in semi_ap; don't
        # blame the optimiser for surfaces that were like that at the start.
        self.skip_sa = set(4 + i for i, r in enumerate(self.base)
                           if r['r'] and r['sa'] >= 0.98 * abs(r['r']))
        si = stop_index(self.base)
        self.stop0 = self.base[si]['sa'] if si >= 0 else 0.0
        self.x0 = [0.0, a[0]['n'], 0.0, a[3]['t']] + [0.0] * len(self.bends)
        self.lo = [math.log(0.25), 1.46, math.log(0.6), 2.0] + [-BEND_MAX] * len(self.bends)
        self.hi = [math.log(4.0), 1.95, math.log(1.5), 120.0] + [BEND_MAX] * len(self.bends)
        self.step = [0.3, 0.08, 0.15, 10.0] + [0.04] * len(self.bends)

    def clip(self, x):
        return [min(max(v, lo), hi) for v, lo, hi in zip(x, self.lo, self.hi)]

    def build(self, x, coating):
        """(rows, problems) for parameters x."""
        a = [dict(s) for s in self.rows[:4]]
        n = x[1]
        n0, v0 = self.rows[0]['n'], self.rows[0]['v']
        # At the start's index keep the start's Abbe number exactly.
        v = min(90.0, max(20.0, v0 + abbe_for(n) - abbe_for(n0)))
        k0 = abs(self.rows[0]['r']) / (self.rows[0]['n'] - 1.0)   # |F1| of the start
        k = k0 * math.exp(x[0])
        a[0].update(r=-(n - 1) * k, n=n, v=v)
        a[2].update(n=n, v=v)
        a[3].update(r=-(n - 1) * self.squeeze * k, t=x[3])
        sc = math.exp(x[2])
        for s, s0 in zip(a, self.rows[:4]):
            s['sa'] = s0['sa'] * sc
            s['c'] = coating
        # Rear element thick enough for its sag.
        r2, sa2 = abs(a[3]['r']), a[3]['sa']
        problems = []
        if sa2 >= r2 or a[0]['sa'] >= abs(a[0]['r']):
            problems.append('aperture larger than cylinder radius')
            sag2 = r2
        else:
            sag2 = r2 - math.sqrt(r2 * r2 - sa2 * sa2)
        # Keep the start's centre thickness unless the edge would go thin.
        a[2]['t'] = max(self.rows[2]['t'], round(1.0 + sag2, 3))
        if sa2 > SA_PER_R * r2 or a[0]['sa'] > SA_PER_R * abs(a[0]['r']):
            problems.append('cylinder semi-aperture over %.2f x radius' % SA_PER_R)
        # Afocal gap (horizontal plane): exit angle is linear in the gap.
        def u_out(g):
            a[1]['t'] = g
            return paraxial(a, False)[1]
        g0, g1 = 5.0, 400.0
        u0, u1 = u_out(g0), u_out(g1)
        gap = g0 - u0 * (g1 - g0) / (u1 - u0) if u1 != u0 else -1
        if gap <= 1.0:
            problems.append('no room for the attachment gap')
            gap = 1.0
        a[1]['t'] = gap
        if sum(s['t'] for s in a) > MAX_ATTACH_LEN * self.f0:
            problems.append('attachment longer than %g x the focal length' % MAX_ATTACH_LEN)

        base = [dict(s) for s in self.base]
        for bi, b in zip(self.bends, x[4:]):
            s = base[bi]
            if s['r']:
                c = 1.0 / s['r'] * (1.0 + b)
                s['r'] = 1.0 / c if c else 0.0
        f = focal(base, True)
        if f <= 0:
            problems.append('taking lens lost its focus')
        else:
            g = self.f0 / f
            for s in base:
                if s['r']:
                    s['r'] *= g
                s['t'] *= g
                s['sa'] *= g
            # Back focus for infinity.
            y, u = paraxial(base, True)
            bfd = -y / u if abs(u) > 1e-12 else -1
            if bfd <= 0.5:
                problems.append('back focus behind the last surface')
            else:
                base[-1]['t'] = bfd
        if self.fnum > 0:
            i = stop_index(base)
            sa = stop_for(base, self.fnum)
            if sa:
                if sa > MAX_STOP_OPEN * self.stop0 * (base[i]['sa'] / self.base[i]['sa']):
                    problems.append('stop opened more than %gx past the start lens\'s' % MAX_STOP_OPEN)
                base[i]['sa'] = sa
        problems += a7_problems(a + base, glass_rows=range(4), skip_sa=self.skip_sa)
        return a + base, problems


def describe(model, x, coating, rows):
    a = rows[:4]
    return ('attachment: power x%.2f (F1 %.0f mm, F2 %.0f mm), glass n %.3f Abbe %.0f, '
            'apertures x%.2f, gap %.1f mm, %.1f mm to the lens, coating %d'
            % (math.exp(x[0]), a[0]['r'] / (a[0]['n'] - 1), -a[3]['r'] / (a[2]['n'] - 1),
               a[0]['n'], a[0]['v'], math.exp(x[2]), a[1]['t'], a[3]['t'], coating)
            + ('; bends ' + ', '.join('surface %d %+.0f%%' % (bi + 4, 100 * b)
                                      for bi, b in zip(model.bends, x[4:])) if model.bends else ''))


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------
def probe(paths, ref, grid, coarse, fast=False):
    cmd = [PROBE, '--fov', str(ref['fov']), '--aspect', str(ref['aspect']),
           '--grid', str(grid), '--coarse', str(coarse), '--top', '0'] + \
        (FAST_ARGS if fast else []) + match_ref.ref_lights(ref) + paths
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    return [json.loads(l) for l in out.splitlines() if l.strip()]


def evaluate(model, xs, coating, ref, tmp, grid=20, coarse=40):
    paths, built = [], []
    for i, x in enumerate(xs):
        rows, problems = model.build(x, coating)
        p = os.path.join(tmp, 'c%d.lens' % i)
        write(p, model.head, rows, 'candidate')
        paths.append(p)
        built.append(problems)
    entries = probe(paths, ref, grid, coarse, fast=FAST)
    out = []
    for e, problems in zip(entries, built):
        if 'error' in e or not e.get('lights'):
            out.append((1e9, e))
            continue
        out.append((match_ref.score(ref, e) + PENALTY * len(problems), e))
    return out


def optimise(model, ref, coating, gens, lam=8, seed=1, log=None, patience=None):
    rnd = random.Random(seed)
    with tempfile.TemporaryDirectory() as tmp:
        x = model.clip(model.x0)
        best = evaluate(model, [x], coating, ref, tmp)[0][0]
        sigma = 1.0
        stale = 0
        for g in range(gens):
            xs = [model.clip([v + sigma * s * rnd.gauss(0, 1) for v, s in zip(x, model.step)])
                  for _ in range(lam)]
            res = evaluate(model, xs, coating, ref, tmp)
            i = min(range(lam), key=lambda j: res[j][0])
            if res[i][0] < best - (MIN_GAIN if FAST else 0.0):
                best, x = res[i][0], xs[i]
                sigma = min(sigma * 1.5, 3.0)
                stale = 0
            else:
                sigma = max(sigma * 0.8, 0.05)
                stale += 1
            if log:
                log('  gen %2d  best %.2f  sigma %.2f' % (g, best, sigma))
            if stale >= (patience or PATIENCE):
                break
    return best, x


def matched_surfaces(model, ref, coating, x):
    """Taking-lens surfaces (indices into model.base) in the matched ghost pairs."""
    with tempfile.TemporaryDirectory() as tmp:
        _s, e = evaluate(model, [x], coating, ref, tmp)[0]
    _c, det = match_ref.score(ref, e, detail=True)
    surf = set()
    for k in det['matched'].values():
        if k:
            for s in k:
                if s >= 4 and model.base[s - 4]['r']:
                    surf.add(s - 4)
    return sorted(surf)


def refine(ref, start, quick=True, gens=None, bends='matched', coatings=(0, 1), seed=1, log=None):
    """Refine START against ref.  Returns (score, model, x, coating).

    quick (the default search): ghosts ranked with the cheap probe and only
    the bright ones traced in full, a phase stops after PATIENCE generations
    without improvement, and the geometry is searched once with the first
    coating, then every coating is scored on it (coating changes how bright
    the ghosts are, not where they land).
    quick=False is the original 10-20 minute search: every ghost traced in
    full, every generation run, the whole search repeated per coating."""
    global FAST
    FAST = quick
    if gens is None:
        gens = 30 if quick else 50
    patience = PATIENCE if quick else gens + 1
    stops = sorted(set(f['fnum'] for f in ref['frames'] if f['fnum'] > 0))
    fmin = stops[0] if stops else 0.0
    log = log or (lambda s: None)

    def search(coating):
        m = Model(start, fnum=fmin)
        log('coating %d: attachment only' % coating)
        s, x = optimise(m, ref, coating, gens, seed=seed, log=log, patience=patience)
        if bends != 'none':
            bl = (matched_surfaces(m, ref, coating, x) if bends == 'matched'
                  else [i for i, r in enumerate(m.base) if r['r']])
            if bl:
                m2 = Model(start, bl, fnum=fmin)
                m2.x0 = x[:4] + [0.0] * len(bl)
                log('coating %d: + bends on surfaces %s' % (coating, [b + 4 for b in bl]))
                s2, x2 = optimise(m2, ref, coating, gens, seed=seed + 1, log=log, patience=patience)
                if s2 < s:
                    m, s, x = m2, s2, x2
        return s, m, x

    best = None
    if quick:
        _s, m, x = search(coatings[0])
        with tempfile.TemporaryDirectory() as tmp:
            for c in coatings:
                sc = evaluate(m, [x], c, ref, tmp)[0][0]
                log('coating %d: score %.2f' % (c, sc))
                if best is None or sc < best[0]:
                    best = (sc, m, x, c)
    else:
        for c in coatings:
            s, m, x = search(c)
            log('coating %d: score %.2f' % (c, s))
            if best is None or s < best[0]:
                best = (s, m, x, c)
    FAST = True
    return best


def save(ref, best, start, output, lens_key, measured_name, focal_mm=0.0, run=''):
    """Write one .lens per reference stop and run the final check with the
    full, accurate trace.  Returns (paths, description, check entry, problems)."""
    s, m, x, coating = best
    stops = sorted(set(f['fnum'] for f in ref['frames'] if f['fnum'] > 0))
    rows, problems = m.build(x, coating)
    head = dict(m.head)
    f_file = float(head.get('focal_length', '0').split()[0] or 0)
    if focal_mm > 0 and f_file > 0:
        g = focal_mm / f_file
        for r in rows:
            if r['r']:
                r['r'] *= g
            if r['ry']:
                r['ry'] *= g
            r['t'] *= g
            r['sa'] *= g
        head['focal_length'] = '%g' % focal_mm
    f_out = float(head.get('focal_length', '0').split()[0] or 0)
    desc = describe(m, x, coating, rows)
    length = sum(r['t'] for r in rows[:4])
    desc += '; attachment %.0f mm long' % length
    fv, fh = focal(rows[4:], True), focal(rows, False)
    a7 = ('A7: vertical focal %.2f mm (file %g), horizontal %.2f (squeeze %.3f), '
          'focused at infinity, %s' % (fv, f_out, fh, fv / fh if fh else 0,
                                     'no problems' if not problems else '; '.join(problems)))
    import re
    name = re.sub(r'\b\d+(\.\d+)?mm\b', '%gmm' % f_out, head.get('name', 'lens')) if f_out else head.get('name', 'lens')
    base_out = output[:-5] if output.endswith('.lens') else output
    outputs = []
    for N in (stops or [0]):
        r2 = [dict(r) for r in rows]
        if N:
            si = 4 + stop_index(rows[4:])
            r2[si]['sa'] = stop_for(rows[4:], N)
        path = '%s_T%g.lens' % (base_out, N) if N else output
        h2 = dict(head)
        h2['name'] = '%s (matched to %s%s)' % (name, lens_key, ', T%g' % N if N else '')
        comment = ('%s\nRefined by tools/lens_match/refine.py against %s (%s).\n'
                   'Not a real prescription: a plausible lens whose stock FlareSim+ ghosts\n'
                   'land where the reference\'s do.  Stop baked at f/%g (the node has no\n'
                   'stop knob; use the file for the shot\'s stop).\n'
                   'Start: %s\nRun: %s\n%s\n%s\nx = %s'
                   % (h2['name'], lens_key, measured_name, N,
                      os.path.basename(start), run, desc, a7, ', '.join('%.5g' % v for v in x)))
        write(path, h2, r2, comment)
        outputs.append(path)
    # Final check: each frame against the file for its own stop, no f-number
    # override (fnum 0 in the probe = the file's stop).
    frames_by_stop = {}
    for fi, f in enumerate(ref['frames']):
        frames_by_stop.setdefault(f['fnum'], []).append(fi)
    merged = {'lights': [None] * len(ref['frames'])}
    for N, path in zip(stops or [0], outputs):
        sub = dict(ref, frames=[dict(ref['frames'][fi], fnum=0) for fi in frames_by_stop.get(N, [])])
        if not sub['frames']:
            continue
        e = probe([path], sub, 32, 48)[0]
        for fi, L in zip(frames_by_stop[N], e['lights']):
            merged['lights'][fi] = L
    return outputs, desc + '\n' + a7, merged, problems


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    ap.add_argument('measured')
    ap.add_argument('spec')
    ap.add_argument('lens_key')
    ap.add_argument('start')
    ap.add_argument('-o', '--output', required=True)
    ap.add_argument('--bends', choices=('none', 'matched', 'all'), default='matched')
    ap.add_argument('--gens', type=int, default=None,
                    help='generations per phase (default 30 quick, 50 with --full-search)')
    ap.add_argument('--coatings', default='0,1')
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--full-search', action='store_true',
                    help='the original slow search (every ghost traced in full, every generation, '
                         'once per coating); the final check always traces in full')
    ap.add_argument('--focal', type=float, default=0,
                    help='scale the result to this focal length (mm); the flare at a '
                         'given field of view does not change')
    a = ap.parse_args(argv)
    ref = match_ref.load_ref(a.measured, a.spec, a.lens_key)
    log = lambda s: print(s, file=sys.stderr, flush=True)
    coatings = [int(c) for c in a.coatings.split(',')]
    best = refine(ref, a.start, quick=not a.full_search, gens=a.gens, bends=a.bends,
                  coatings=coatings, seed=a.seed, log=log)
    run = 'seed %d, gens %s, bends %s, coatings %s, %s search' % (
        a.seed, a.gens or 'default', a.bends, a.coatings, 'full' if a.full_search else 'quick')
    outputs, desc, merged, problems = save(ref, best, a.start, a.output, a.lens_key,
                                           os.path.basename(a.measured), a.focal, run)
    print(desc)
    print('files: ' + ', '.join(os.path.basename(p) for p in outputs))
    print(match_ref.fmt_check(ref, merged))
    if problems:
        sys.exit(1)


if __name__ == '__main__':
    main()
