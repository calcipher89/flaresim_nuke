"""Non-circular hidden-lens test (stage 1).  Run from the repo root after a CPU build.
usage: python3 tools/lens_match/tests/hidden_lens_test.py DB FOV MODE(sph|ana) N SEED [hidden files...]
Reference: hidden lens probed at grid 32 with a shared FOV error (+-5%) and
shared light-position error (+-1.5% width), labelled with the nominal values;
top 9 eligible ghosts, one dropped at random; per-ghost noise 1% pos, size
x0.85-1.18, aspect +-10%, energy and vis x0.5-2.  Library probed at grid 16 at
the nominal values.  Pass check: noise-free truth vs candidate at grid 32."""
import json, math, random, sys, subprocess, time, os
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from lens_match import *
PROBE=os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "..", "build", "flaresim_ghost_probe")
LIGHTS=[(0.25,0.12),(-0.30,0.08)]
db=load_db(sys.argv[1]); fov=float(sys.argv[2]); mode=sys.argv[3]; n=int(sys.argv[4]); seed=int(sys.argv[5])
hidden=sys.argv[6:]
rng=random.Random(seed)
tabs=[(d, ghost_table(d)) for d in db]
base=lambda f: os.path.basename(f).split('__')[0].replace('.lens','')
if not hidden:
    pool=[d['file'] for d in db if d['npairs']>=20]
    hidden=rng.sample(pool,n)
def probe(files, grid, fv=fov, lights=LIGHTS):
    a=[PROBE,'--fov','%.4f'%fv,'--grid',str(grid)]
    for l in lights: a+=['--light','%.4f,%.4f'%l]
    r=subprocess.run(a+files, capture_output=True, text=True)
    return {json.loads(l)['file']:json.loads(l) for l in r.stdout.splitlines()}
U=rng.uniform
out=[]
for hf in hidden:
    t0=time.time()
    fv=fov*U(.95,1.05)
    lp=[(x+U(-.015,.015), y+U(-.015,.015)) for x,y in LIGHTS]
    e=probe([hf],32,fv,lp)[hf]
    if 'lights' not in e: print('skip',hf); continue
    ref0=reference_from_entry(e,9)
    gs=ref0['ghosts']
    if len(gs)<4: print('skip (few ghosts)',base(hf)); continue
    if len(gs)==9: gs.pop(rng.randrange(9))
    ref={'lights':[list(l) for l in LIGHTS],'ghosts':[]}
    for g in gs:
        h=dict(g)
        h['pos']=[(x+U(-.01,.01), y+U(-.01,.01)) for x,y in g['pos']]
        h['size']=g['size']*math.exp(U(math.log(.85),math.log(1.18)))
        h['aspect']=g['aspect']*math.exp(U(-.095,.095))
        k=math.exp(U(-math.log(2),math.log(2)))
        h['energy']=g['energy']*k; h['vis']=g['vis']*math.exp(U(-math.log(2),math.log(2)))
        ref['ghosts'].append(h)
    scored=sorted(((score(ref,t)[0], d['file']) for d,t in tabs), key=lambda x:x[0])
    files=[f for _,f in scored]
    rank_truth=files.index(hf)+1 if hf in files else None
    rank_base=min([i+1 for i,f in enumerate(files) if base(f)==base(hf)] or [None])
    loo=[x for x in scored if base(x[1])!=base(hf)]
    pr=probe([hf, scored[0][1]]+[f for _,f in loo[:5]],32)
    truth=reference_from_entry(pr[hf],8)
    ci=check_match(truth, ghost_table(pr[scored[0][1]]))[0]
    lo=[check_match(truth, ghost_table(pr[f]))[0] for _,f in loo[:5]]
    ng=len(truth['ghosts'])
    print('%-60s truth#%s base#%s | best pass %d/%d | LOO best %d/%d top5max %d | %.0fs'%(
        base(hf)[:60], rank_truth, rank_base, ci, ng, lo[0], ng, max(lo), time.time()-t0), flush=True)
    out.append(dict(file=hf, rank_truth=rank_truth, rank_base=rank_base, best=ci, loo=lo[0], loo5=max(lo), n=ng))
json.dump(out, open(os.path.join(os.path.dirname(sys.argv[1]),'t4_%s_%d.json'%(mode,seed)),'w'))
ok=lambda r,k: r[k]>=r['n'] 
print('SUMMARY %s seed %d: n=%d | truth rank<=10 %d | best passes all %d | LOO passes all %d | LOO >=6/8 %d | LOO median %s/8 | LOO best-of-top5 >=6 %d'%(
    mode, seed, len(out), sum(1 for r in out if r['rank_truth'] and r['rank_truth']<=10), sum(ok(r,'best') for r in out),
    sum(ok(r,'loo') for r in out), sum(r['loo']>=6 for r in out), sorted(r['loo'] for r in out)[len(out)//2] if out else '-', sum(r['loo5']>=6 for r in out)))
