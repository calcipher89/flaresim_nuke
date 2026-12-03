#!/usr/bin/env python3
"""
search.py - find a lens whose stock ghosts match a measured reference, in one command.

Library pass + refine + final check, end to end (the steps that used to be
run by hand with flaresim_ghost_probe, shortlist.py and refine.py):

  1. Library: every spherical lens in lenses/lens_files with a make_anamorphic
     front attachment at the reference's squeeze.  The attachment variants are
     made once per machine and cached (FLARESIM_LENS_MATCH_CACHE, default
     ~/.nuke/FlareSim/lens_match_cache).
  2. Library pass.
       quick (default): every lens is probed with a cheap pass (one wavelength,
         16 x 16 rays over the pupil) and scored on its labelled ghosts only,
         which can only under-estimate the real score.  The best --keep are
         then probed with the full trace (both coatings) and scored in full.
       full (--mode full): the original search: every lens with both coatings
         probed with the full trace (10-20 minutes with the refine).
  3. Shortlist: best by score plus most passing observations, re-probed at
     higher quality; the best --refine distinct lenses are refined (refine.py).
  4. Final check: one .lens per reference stop, checked with the full,
     accurate trace (grid 32), whatever the mode.  The best passing result
     is written to -o.

    python3 search.py MEASURED.json SPEC.json APL50 -o APL50.lens --focal 50
    python3 search.py MEASURED.json SPEC.json APL50 -o APL50.lens --mode full

Nothing here changes the engine or the plugin.
"""

import argparse
import concurrent.futures as cf
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.normpath(os.path.join(HERE, '..', '..'))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(REPO, 'lenses'))
import match_ref  # noqa: E402
import refine  # noqa: E402

# Quick-mode settings (see the README for how they were chosen).
# Library estimate: each ghost's pupil patch located paraxially, then 4 x 4
# real green rays there, zoomed onto the patch with 4 x 4 more; ghosts with
# too few rays to trust are left out, and only each frame's 80 most visible
# ghosts are written (fainter ones can't change the score).
QUICK_ARGS = ['--hybrid', '4', '--hybrid-fine', '8', '--hybrid-retry', '16', '--hybrid-zoom', '8', '--hybrid-gate', '100',
              '--hybrid-drop', '--top', '80']
ESTIMATE_FRAMES = 3  # the estimate scores this many frames, chosen far apart (estimate_ref)
KEEP = 60            # lenses that go from the estimate to the fast probe
SHORTLIST = 12       # re-probed at higher quality before choosing starts
# Full-mode settings: the original stage 3 recipe.
FULL_SHORTLIST = 60
FULL_REFINE = 4


def log(s):
    print(s, file=sys.stderr, flush=True)


def cache_dir():
    d = os.environ.get('FLARESIM_LENS_MATCH_CACHE')
    if not d:
        d = os.path.join(os.path.expanduser('~'), '.nuke', 'FlareSim', 'lens_match_cache')
    return d


def _make_one(job):
    src, dst, squeeze, coating = job
    import make_anamorphic
    try:
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()):
            make_anamorphic.make(src, squeeze, dst + '.tmp', coating=coating)
        os.replace(dst + '.tmp', dst)
        return dst
    except Exception:   # a lens make_anamorphic can't take (no room, odd file): skip
        try:
            os.remove(dst + '.tmp')
        except OSError:
            pass
        return None


def library(squeeze, coatings, sources=None, workers=None):
    """Anamorphic variants of the library lenses, made on first use and cached.
    Returns {coating: [paths]} in library order."""
    src_dir = os.path.join(REPO, 'lenses', 'lens_files')
    sources = sources or sorted(os.path.join(src_dir, f) for f in os.listdir(src_dir) if f.endswith('.lens'))
    d = os.path.join(cache_dir(), 'ana_sq%g' % squeeze)
    os.makedirs(d, exist_ok=True)
    skip_path = os.path.join(d, 'skipped.txt')
    skipped = set(open(skip_path).read().split('\n')) if os.path.exists(skip_path) else set()
    out, todo = {}, []
    for c in coatings:
        out[c] = []
        for s in sources:
            dst = os.path.join(d, '%s__c%d.lens' % (os.path.basename(s)[:-5], c))
            out[c].append(dst)
            if not os.path.exists(dst) and dst not in skipped:
                todo.append((s, dst, squeeze, c))
    if todo:
        t0 = time.time()
        log('one-time setup: making %d attachment variants in %s ...' % (len(todo), d))
        with cf.ProcessPoolExecutor(max_workers=workers) as ex:
            done = list(ex.map(_make_one, todo, chunksize=16))
        bad = [j[1] for j, r in zip(todo, done) if r is None]
        if bad:
            with open(skip_path, 'a') as f:
                f.write('\n'.join(bad) + '\n')
        log('  done in %.0f s (%d skipped: no room for an attachment)' % (time.time() - t0, len(bad)))
    return {c: [p for p in ps if os.path.exists(p)] for c, ps in out.items()}


def probe(paths, ref, args):
    """flaresim_ghost_probe at the reference's lights; returns entries in order."""
    if not paths:
        return []
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False) as f:
        f.write('\n'.join(paths) + '\n')
        lst = f.name
    try:
        cmd = [refine.PROBE, '--fov', str(ref['fov']), '--aspect', str(ref['aspect']), '--top', '0'] + \
            args + match_ref.ref_lights(ref) + ['--list', lst]
        out = subprocess.run(cmd, capture_output=True, text=True, check=True).stdout
    finally:
        os.remove(lst)
    return [json.loads(l) for l in out.splitlines() if l.strip()]


def trusted(e):
    """Entry without the ghosts the quick estimate flagged as unreliable."""
    if 'lights' not in e:
        return e
    e = dict(e)
    # Flagged ghosts carry a negative valid (it can print as -0).
    e['lights'] = [dict(L, ghosts=[g for g in L['ghosts'] if math.copysign(1.0, g[10]) > 0]) for L in e['lights']]
    return e


def probe_dedup(paths, ref, args):
    """probe() for the estimate only: a frame with the same stop as an earlier
    one and its light within 1 % of frame width of it (APL 50 frames 47 and
    48) reuses that frame's probe.  Its ghosts move by well under the 3 %
    position tolerance."""
    frames = ref['frames']
    uniq, idx = [], []
    for f in frames:
        for j, u in enumerate(uniq):
            if u['fnum'] == f['fnum'] and abs(u['light'][0] - f['light'][0]) < 0.01 and \
                    abs(u['light'][1] - f['light'][1]) < 0.01:
                idx.append(j)
                break
        else:
            idx.append(len(uniq))
            uniq.append(f)
    if len(uniq) == len(frames):
        return probe(paths, ref, args)
    out = probe(paths, dict(ref, frames=uniq), args)
    for e in out:
        if e.get('lights'):
            e['lights'] = [e['lights'][j] for j in idx]
    return out


def estimate_ref(ref, n):
    """The reference cut to n frames for the estimate: frames far apart
    (light position, and a different stop counts as 0.05 of frame width
    further) so the ghosts are seen moving; ties go to the frame with the
    most observations.  The fast probe and everything after use every frame."""
    frames = ref['frames']
    if len(frames) <= n:
        return ref
    nobs = [sum(1 for obs in ref['labels'].values() for o in obs if o['fi'] == i) for i in range(len(frames))]

    def dist(i, j):
        a, b = frames[i], frames[j]
        return math.hypot(a['light'][0] - b['light'][0], a['light'][1] - b['light'][1]) + \
            (0.05 if a['fnum'] != b['fnum'] else 0.0)
    keep = [max(range(len(frames)), key=lambda i: nobs[i])]
    while len(keep) < n:
        keep.append(max((i for i in range(len(frames)) if i not in keep),
                        key=lambda i: (min(dist(i, j) for j in keep), nobs[i])))
    keep.sort()
    remap = {old: new for new, old in enumerate(keep)}
    labels = {}
    for lab, obs in ref['labels'].items():
        sub = [dict(o, fi=remap[o['fi']]) for o in obs if o['fi'] in remap]
        if sub:
            labels[lab] = sub
    return dict(ref, frames=[frames[i] for i in keep], labels=labels)


def ranked(ref, entries, labels_only=False, score_only=False):
    """[(score, n_pass - 3 * bright extras, file)] best first."""
    res = []
    for e in entries:
        if 'error' in e or not e.get('lights'):
            continue
        if score_only:
            res.append((match_ref.score(ref, e), 0, e['file']))
        elif labels_only:
            res.append((match_ref.score(ref, e, top=10 ** 6, labels_only=True), 0, e['file']))
        else:
            n_ok, _n, _rows, bad = match_ref.check(ref, e)
            res.append((match_ref.score(ref, e), n_ok - 3 * len(bad), e['file']))
    res.sort()
    return res


def shortlist(res, n):
    """Best n by score plus the n/2 with the most passing observations
    (as shortlist.py)."""
    by_pass = sorted(res, key=lambda r: (-r[1], r[0]))[:n // 2]
    seen = []
    for r in res[:n] + by_pass:
        if r[2] not in seen:
            seen.append(r[2])
    return seen


def base_name(path):
    return os.path.basename(path).rsplit('__c', 1)[0]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[1])
    ap.add_argument('measured')
    ap.add_argument('spec')
    ap.add_argument('lens_key')
    ap.add_argument('-o', '--output', required=True)
    ap.add_argument('--mode', choices=('quick', 'full'), default='quick',
                    help='quick (default, about a minute or less) or full (the original 10-20 minute search)')
    ap.add_argument('--squeeze', type=float, default=2.0)
    ap.add_argument('--focal', type=float, default=0, help='scale the result to this focal length (mm)')
    ap.add_argument('--refine', type=int, default=None,
                    help='how many start lenses to refine (default 1 quick, 4 full)')
    ap.add_argument('--keep', type=int, default=KEEP,
                    help='quick: lenses kept from the cheap pass for the full trace (default %d)' % KEEP)
    ap.add_argument('--bends', choices=('none', 'matched', 'all'), default='matched')
    ap.add_argument('--seed', type=int, default=1)
    ap.add_argument('--setup-only', action='store_true', help='make the cached library variants and stop')
    ap.add_argument('--library-limit', type=int, default=0, help=argparse.SUPPRESS)   # testing: first N lenses
    a = ap.parse_args(argv)
    quick = a.mode == 'quick'
    t_all = time.time()
    lib = library(a.squeeze, (0, 1) if not quick else (0,))
    if a.setup_only:
        return
    if a.library_limit:
        lib = {c: p[:a.library_limit] for c, p in lib.items()}
    ref = match_ref.load_ref(a.measured, a.spec, a.lens_key)
    n_refine = a.refine if a.refine is not None else (1 if quick else FULL_REFINE)

    t0 = time.time()
    if quick:
        eref = estimate_ref(ref, ESTIMATE_FRAMES)
        est = probe_dedup(lib[0], eref, QUICK_ARGS)
        lb = ranked(eref, est, score_only=True)
        keep = [r[2] for r in lb[:a.keep]]
        log('library pass, estimate (frames %s): %d lenses in %.1f s, best %d kept'
            % (' '.join(str(f['on']) for f in eref['frames']), len(lb), time.time() - t0, len(keep)))
        t1 = time.time()
        # The full trace of the survivors, both coatings (coating changes
        # how bright ghosts are, so it matters for the extra-ghost check).
        src_dir = os.path.join(REPO, 'lenses', 'lens_files')
        c1 = library(a.squeeze, (1,), sources=[os.path.join(src_dir, base_name(p) + '.lens') for p in keep])[1]
        c1_by_base = {base_name(p): p for p in c1}
        files = keep + [c1_by_base[base_name(p)] for p in keep if base_name(p) in c1_by_base]
        # Bright ghosts traced in full, the rest estimated (refine's fast probe,
        # which scores like the full trace).
        db = probe(files, ref, refine.FAST_ARGS + ['--coarse', '24', '--grid', '12'])
        res = ranked(ref, db)
        log('library pass, bright ghosts traced in full: %d lenses in %.1f s' % (len(res), time.time() - t1))
        n_short = SHORTLIST
    else:
        files = lib[0] + lib[1]
        db = probe(files, ref, ['--coarse', '24', '--grid', '12'])
        res = ranked(ref, db)
        log('library pass, full trace: %d lenses in %.1f s' % (len(res), time.time() - t0))
        n_short = FULL_SHORTLIST

    t1 = time.time()
    short = shortlist(res, n_short)
    # The shortlist is traced in full (quick: at the library pass's quality).
    db2 = probe(short, ref, ['--coarse', '24', '--grid', '16'] if quick else ['--coarse', '40', '--grid', '20'])
    res2 = ranked(ref, db2)
    # Starts: most passing observations (minus 3 per bright extra ghost)
    # first, then score, as the stage 3 runs chose them.
    res2.sort(key=lambda r: (-r[1], r[0]))
    for s, p, f in res2[:6]:
        log('  %7.2f  %+d  %s' % (s, p, os.path.basename(f)))
    starts, seen = [], set()
    for s, _p, f in res2:
        if base_name(f) not in seen:
            seen.add(base_name(f))
            starts.append((s, f))
        if len(starts) >= n_refine:
            break
    log('shortlist: %d lenses re-probed in %.1f s; refining %s'
        % (len(short), time.time() - t1, ', '.join('%s (%.2f)' % (os.path.basename(f), s) for s, f in starts)))

    results = []
    base_out = a.output[:-5] if a.output.endswith('.lens') else a.output
    with tempfile.TemporaryDirectory() as tmp:
        for k, (s0, start) in enumerate(starts):
            t2 = time.time()
            try:
                best = refine.refine(ref, start, quick=quick, bends=a.bends, seed=a.seed, log=None)
            except ValueError as e:
                log('  skip %s: %s' % (os.path.basename(start), e))
                continue
            out = os.path.join(tmp, 'r%d.lens' % k)
            paths, desc, merged, problems = refine.save(
                ref, best, start, out, a.lens_key, os.path.basename(a.measured), a.focal,
                '%s search (search.py), seed %d, bends %s' % (a.mode, a.seed, a.bends))
            n_ok, n, _rows, bad = match_ref.check(ref, merged)
            ok = n_ok == n and not bad and not problems
            log('  refined %s: score %.2f -> %.2f, %d/%d observations, %d bright extras, %s (%.1f s)'
                % (os.path.basename(start), s0, best[0], n_ok, n, len(bad),
                   'PASS' if ok else 'fail', time.time() - t2))
            results.append(((not ok, -(n_ok - 3 * len(bad)), best[0]), k, start, paths, desc, merged, problems))
        if not results:
            log('no lens could be refined')
            sys.exit(1)
        results.sort(key=lambda r: (r[0], r[1]))
        _key, k, start, tmp_paths, desc, merged, problems = results[0]
        paths = []
        for p in tmp_paths:   # r<k>_T2.8.lens -> <output>_T2.8.lens (or <output>.lens)
            rest = os.path.basename(p)[len('r%d' % k):]
            dst = base_out + rest if rest != '.lens' else a.output
            shutil.copyfile(p, dst)
            paths.append(dst)
    print('start: %s' % os.path.basename(start))
    print(desc)
    print('files: ' + ', '.join(os.path.basename(p) for p in paths))
    print(match_ref.fmt_check(ref, merged))
    print('search time: %.1f s (%s mode)' % (time.time() - t_all, a.mode))
    if problems:
        sys.exit(1)


if __name__ == '__main__':
    main()
