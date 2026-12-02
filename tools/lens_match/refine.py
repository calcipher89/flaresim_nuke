#!/usr/bin/env python3
"""
refine.py - adjust a front-anamorphic lens until its ghosts match a reference.

Stage 3 of the "lens from flare" matcher.  Starts from a .lens whose first
four surfaces are a make_anamorphic.py attachment (negative cylinder, gap,
positive cylinder) and changes only physical things:

  attachment  power (both cylinders scaled together; the gap is re-solved so
              it stays afocal at the same squeeze), glass index (Abbe follows
              a crown-flint line), clear apertures, distance to the lens,
              coating (0 or 1, tried separately)
  bends       optional curvature changes (+-BEND_MAX) of chosen surfaces of
              the taking lens; afterwards the taking lens is rescaled to its
              original focal length and the back focus re-solved, so the
              lens still focuses at infinity

The stop of each frame comes from the reference (probe --light x,y,fnum).
The optimiser is a small (1+8) evolution strategy: each generation writes
8 variants and probes them in one flaresim_ghost_probe call (one thread per
file).  The score is match_ref.score().  Nothing here changes the engine.

    python3 refine.py MEASURED.json SPEC.json APL50 START.lens -o OUT.lens \
        [--bends none|matched|all] [--gens 60]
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

PROBE = os.path.join(HERE, '..', '..', 'build', 'flaresim_ghost_probe')
BEND_MAX = 0.15     # curvature change, fraction of the original
MAX_ATTACH_LEN = 4.0   # attachment length (front surface to lens) / focal length
SA_PER_R = 0.65     # a curved surface's semi-aperture must stay under this x |R|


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

    def __init__(self, path, bends=()):
        self.head, self.rows = parse(path)
        a = self.rows[:4]
        if not (a[0]['kind'] == 'cyl_y' and a[3]['kind'] == 'cyl_y'):
            raise ValueError('%s: first four surfaces are not a make_anamorphic attachment' % path)
        self.squeeze = abs(a[3]['r'] / a[0]['r'])
        self.base = self.rows[4:]
        self.f0 = focal(self.base, True)
        self.bends = list(bends)
        self.x0 = [0.0, a[0]['n'], 0.0, a[3]['t']] + [0.0] * len(self.bends)
        self.lo = [math.log(0.25), 1.46, math.log(0.6), 2.0] + [-BEND_MAX] * len(self.bends)
        self.hi = [math.log(4.0), 1.95, math.log(2.0), 120.0] + [BEND_MAX] * len(self.bends)
        self.step = [0.3, 0.08, 0.15, 10.0] + [0.04] * len(self.bends)

    def clip(self, x):
        return [min(max(v, lo), hi) for v, lo, hi in zip(x, self.lo, self.hi)]

    def build(self, x, coating):
        """(rows, problems) for parameters x."""
        a = [dict(s) for s in self.rows[:4]]
        n = x[1]
        v = abbe_for(n)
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
        a[2]['t'] = round(2.5 + sag2, 3)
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
        for s in a + base:
            if s['t'] < 0:
                problems.append('negative thickness')
                break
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
def probe(paths, ref, grid, coarse):
    cmd = [PROBE, '--fov', str(ref['fov']), '--aspect', str(ref['aspect']),
           '--grid', str(grid), '--coarse', str(coarse), '--top', '40'] + \
        match_ref.ref_lights(ref) + paths
    out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    return [json.loads(l) for l in out.splitlines() if l.strip()]


def evaluate(model, xs, coating, ref, tmp, grid=16, coarse=32):
    paths, built = [], []
    for i, x in enumerate(xs):
        rows, problems = model.build(x, coating)
        p = os.path.join(tmp, 'c%d.lens' % i)
        write(p, model.head, rows, 'candidate')
        paths.append(p)
        built.append(problems)
    entries = probe(paths, ref, grid, coarse)
    out = []
    for e, problems in zip(entries, built):
        if 'error' in e or not e.get('lights'):
            out.append((1e9, e))
            continue
        out.append((match_ref.score(ref, e) + 50.0 * len(problems), e))
    return out


def optimise(model, ref, coating, gens, lam=8, seed=1, log=None):
    rnd = random.Random(seed)
    with tempfile.TemporaryDirectory() as tmp:
        x = model.clip(model.x0)
        best = evaluate(model, [x], coating, ref, tmp)[0][0]
        sigma = 1.0
        for g in range(gens):
            xs = [model.clip([v + sigma * s * rnd.gauss(0, 1) for v, s in zip(x, model.step)])
                  for _ in range(lam)]
            res = evaluate(model, xs, coating, ref, tmp)
            i = min(range(lam), key=lambda j: res[j][0])
            if res[i][0] < best:
                best, x = res[i][0], xs[i]
                sigma = min(sigma * 1.5, 3.0)
            else:
                sigma = max(sigma * 0.8, 0.05)
            if log:
                log('  gen %2d  best %.2f  sigma %.2f' % (g, best, sigma))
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


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    ap.add_argument('measured')
    ap.add_argument('spec')
    ap.add_argument('lens_key')
    ap.add_argument('start')
    ap.add_argument('-o', '--output', required=True)
    ap.add_argument('--bends', choices=('none', 'matched', 'all'), default='matched')
    ap.add_argument('--gens', type=int, default=50)
    ap.add_argument('--coatings', default='0,1')
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--focal', type=float, default=0,
                    help='scale the result to this focal length (mm); the flare at a '
                         'given field of view does not change')
    a = ap.parse_args(argv)
    ref = match_ref.load_ref(a.measured, a.spec, a.lens_key)
    log = lambda s: print(s, file=sys.stderr, flush=True)

    best = None
    for coating in [int(c) for c in a.coatings.split(',')]:
        m = Model(a.start)
        log('coating %d: attachment only' % coating)
        s, x = optimise(m, ref, coating, a.gens, seed=a.seed, log=log)
        if a.bends != 'none':
            bends = (matched_surfaces(m, ref, coating, x) if a.bends == 'matched'
                     else [i for i, r in enumerate(m.base) if r['r']])
            if bends:
                m2 = Model(a.start, bends)
                m2.x0 = x[:4] + [0.0] * len(bends)
                log('coating %d: + bends on surfaces %s' % (coating, [b + 4 for b in bends]))
                s2, x2 = optimise(m2, ref, coating, a.gens, seed=a.seed + 1, log=log)
                if s2 < s:
                    m, s, x = m2, s2, x2
        log('coating %d: score %.2f' % (coating, s))
        if best is None or s < best[0]:
            best = (s, m, x, coating)

    s, m, x, coating = best
    rows, problems = m.build(x, coating)
    head = dict(m.head)
    f_file = float(head.get('focal_length', '0').split()[0] or 0)
    if a.focal > 0 and f_file > 0:
        g = a.focal / f_file
        for r in rows:
            if r['r']:
                r['r'] *= g
            if r['ry']:
                r['ry'] *= g
            r['t'] *= g
            r['sa'] *= g
        head['focal_length'] = '%g' % a.focal
    desc = describe(m, x, coating, rows)
    length = sum(r['t'] for r in rows[:4])
    desc += '; attachment %.0f mm long' % length
    comment = ('%s, refined by tools/lens_match/refine.py\n'
               'against %s (%s).  Not a real prescription: a plausible lens\n'
               'whose stock FlareSim+ ghosts land where the reference\'s do.\n'
               'Start: %s\n%s\nScore %.2f%s'
               % (m.head.get('name', ''), a.lens_key, os.path.basename(a.measured),
                  os.path.basename(a.start), desc, s,
                  ('\nProblems: ' + '; '.join(problems)) if problems else ''))
    head['name'] = head.get('name', 'lens') + ' (matched to %s)' % a.lens_key
    write(a.output, head, rows, comment)
    # Final check at full probe quality.
    e = probe([a.output], ref, 32, 48)[0]
    print(desc)
    print(match_ref.fmt_check(ref, e))


if __name__ == '__main__':
    main()
