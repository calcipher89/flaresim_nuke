"""Hidden-lens test for the QUICK library pass (search.py's default).

Same cases and checks as hidden_lens_test.py (same seeds pick the same hidden
lenses and the same errors), but the library is searched as search.py does
it: every lens scored on the quick estimate (probe --hybrid 4 --hybrid-fine 4
--hybrid-mark, flagged ghosts left out), the best KEEP re-probed with the
refine's fast probe (bright ghosts traced in full) and ranked on that, then the
best SHORT (env, default search.SHORTLIST) re-probed with the full trace.

usage: [POOL_DB=full_db.jsonl] python3 tools/lens_match/tests/hidden_lens_quick.py EST_DB FOV MODE(sph|ana) N SEED [KEEP]
  EST_DB: flaresim_ghost_probe --fov FOV --hybrid 4 --hybrid-fine 4 --hybrid-mark --top 0
          (default lights) over the library.
Prints one line per case and a SUMMARY line in the format of hidden_lens_test.py."""
import json, math, random, sys, subprocess, time, os
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
from lens_match import *  # noqa: E402,F403
import refine  # noqa: E402
import search  # noqa: E402

PROBE = refine.PROBE
LIGHTS = [(0.25, 0.12), (-0.30, 0.08)]
est = [search.trusted(e) for e in load_db(sys.argv[1])]
fov = float(sys.argv[2]); mode = sys.argv[3]; n = int(sys.argv[4]); seed = int(sys.argv[5])
KEEP = int(sys.argv[6]) if len(sys.argv) > 6 else search.KEEP
SHORT = int(os.environ.get('SHORT', search.SHORTLIST))
rng = random.Random(seed)
tabs = [(d, ghost_table(d)) for d in est]
base = lambda f: os.path.basename(f).split('__')[0].replace('.lens', '')
# Same hidden lenses as hidden_lens_test.py with the same seed: pass its full
# library DB as POOL_DB (the pool is the lenses with >= 20 ghost pairs there).
pool_db = load_db(os.environ['POOL_DB']) if os.environ.get('POOL_DB') else est
pool = [d['file'] for d in pool_db if d['npairs'] >= 20]
hidden = rng.sample(pool, n)


def probe(files, grid, fv=fov, lights=LIGHTS, extra=()):
    a = [PROBE, '--fov', '%.4f' % fv, '--grid', str(grid)] + list(extra)
    for l in lights:
        a += ['--light', '%.4f,%.4f' % l]
    r = subprocess.run(a + files, capture_output=True, text=True)
    return {json.loads(l)['file']: json.loads(l) for l in r.stdout.splitlines()}


U = rng.uniform
out = []
for hf in hidden:
    t0 = time.time()
    fv = fov * U(.95, 1.05)
    lp = [(x + U(-.015, .015), y + U(-.015, .015)) for x, y in LIGHTS]
    e = probe([hf], 32, fv, lp)[hf]
    if 'lights' not in e:
        print('skip', hf); continue
    ref0 = reference_from_entry(e, 9)
    gs = ref0['ghosts']
    if len(gs) < 4:
        print('skip (few ghosts)', base(hf)); continue
    if len(gs) == 9:
        gs.pop(rng.randrange(9))
    ref = {'lights': [list(l) for l in LIGHTS], 'ghosts': []}
    for g in gs:
        h = dict(g)
        h['pos'] = [(x + U(-.01, .01), y + U(-.01, .01)) for x, y in g['pos']]
        h['size'] = g['size'] * math.exp(U(math.log(.85), math.log(1.18)))
        h['aspect'] = g['aspect'] * math.exp(U(-.095, .095))
        k = math.exp(U(-math.log(2), math.log(2)))
        h['energy'] = g['energy'] * k; h['vis'] = g['vis'] * math.exp(U(-math.log(2), math.log(2)))
        ref['ghosts'].append(h)
    # Quick library pass: estimate -> keep -> fast probe (bright ghosts in full).
    est_rank = sorted(((score(ref, t)[0], d['file']) for d, t in tabs), key=lambda x: x[0])
    kept = [f for _, f in est_rank[:KEEP]]
    fast = probe(kept, 16, extra=refine.FAST_ARGS + ['--top', '40'])
    scored = sorted(((score(ref, ghost_table(fast[f]))[0], f) for f in kept if 'lights' in fast.get(f, {})),
                    key=lambda x: x[0])
    # Shortlist: the best SHORT re-probed with the full trace and ranked on that.
    short = [f for _, f in scored[:SHORT]]
    if short:
        full = probe(short, 16)
        top = sorted(((score(ref, ghost_table(full[f]))[0], f) for f in short if 'lights' in full.get(f, {})),
                     key=lambda x: x[0])
        scored = top + scored[SHORT:]
    files = [f for _, f in scored]
    rank_truth = files.index(hf) + 1 if hf in files else None
    rank_base = min([i + 1 for i, f in enumerate(files) if base(f) == base(hf)] or [None])
    loo = [x for x in scored if base(x[1]) != base(hf)]
    pr = probe([hf, scored[0][1]] + [f for _, f in loo[:5]], 32)
    truth = reference_from_entry(pr[hf], 8)
    ci = check_match(truth, ghost_table(pr[scored[0][1]]))[0]
    lo = [check_match(truth, ghost_table(pr[f]))[0] for _, f in loo[:5]]
    ng = len(truth['ghosts'])
    print('%-60s truth#%s base#%s (estimate #%s) | best pass %d/%d | LOO best %d/%d top5max %d | %.0fs' % (
        base(hf)[:60], rank_truth, rank_base, next((i + 1 for i, (_s, f) in enumerate(est_rank) if f == hf), None),
        ci, ng, lo[0] if lo else 0, ng, max(lo) if lo else 0, time.time() - t0), flush=True)
    out.append(dict(file=hf, rank_truth=rank_truth, rank_base=rank_base, best=ci,
                    loo=lo[0] if lo else 0, loo5=max(lo) if lo else 0, n=ng))
ok = lambda r, k: r[k] >= r['n']
print('SUMMARY quick %s seed %d: n=%d | truth rank<=10 %d | best passes all %d | LOO passes all %d | LOO >=6/8 %d | LOO median %s/8 | LOO best-of-top5 >=6 %d' % (
    mode, seed, len(out), sum(1 for r in out if r['rank_truth'] and r['rank_truth'] <= 10), sum(ok(r, 'best') for r in out),
    sum(ok(r, 'loo') for r in out), sum(r['loo'] >= 6 for r in out), sorted(r['loo'] for r in out)[len(out) // 2] if out else '-',
    sum(r['loo5'] >= 6 for r in out)))
