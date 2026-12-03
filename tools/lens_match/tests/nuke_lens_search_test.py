"""
nuke_lens_search_test.py - the Lens Search node end to end in Nuke, headless.

    nuke -t nuke_lens_search_test.py REF_DIR CASE [OUT_DIR] [--plugin-dir DIR] [--mode quick|full] [--no-search]

REF_DIR holds the Hawk reference frames (hawk_lenses_v001_####.png); CASE is
VL55 or APL50 (frames, light-off frames and stops from spec_vl55.json /
spec_hawk.json).  It builds Read -> Lens Search, then:

  1. spec boxes: the hand-drawn boxes of the spec, measured in Nuke, must
     match hawk_measured.json / vl55_measured.json (measure_ref.py with
     numpy) within 0.2 % of frame width and 2 % in size;
  2. Detect Ghosts: prints what it found and whether each spec ghost is
     inside a detected box on each of its frames;
  3. Run Search (unless --no-search) on the spec boxes and prints the result;
  4. Apply to FlareSim+ when the FlareSimPlus plugin loads, then undo.

Saves OUT_DIR/lens_search_<CASE>.nk to open in the GUI.
"""

import json
import math
import os
import sys

import nuke

args = sys.argv[1:]
opts = {}
for flag in ('--plugin-dir', '--mode'):
    if flag in args:
        i = args.index(flag)
        opts[flag] = args[i + 1]
        del args[i:i + 2]
no_search = '--no-search' in args
args = [a for a in args if a != '--no-search']
ref_dir, case = args[0], args[1]
out_dir = args[2] if len(args) > 2 else os.path.join(os.path.expanduser('~'), '.nuke', 'FlareSim', 'lens_search_test')
os.makedirs(out_dir, exist_ok=True)
here = os.path.dirname(os.path.abspath(__file__))
if '--plugin-dir' in opts:
    sys.path.insert(0, opts['--plugin-dir'])
    nuke.pluginAddPath(opts['--plugin-dir'])
else:
    sys.path.insert(0, os.path.join(here, '..', '..', '..', 'nuke'))

import FlareSimPlus_LensSearch as L  # noqa: E402

spec_file, meas_file = {'VL55': ('spec_vl55.json', 'vl55_measured.json'),
                        'APL50': ('spec_hawk.json', 'hawk_measured.json')}[case]
spec = json.load(open(os.path.join(here, spec_file)))
measured_ref = {m['on']: m for m in json.load(open(os.path.join(here, meas_file)))}
info = spec['lenses'][case]
frames = info['frames']
fspec = {f['on']: f for f in spec['frames']}
fails = []


def check(name, ok, detail=''):
    print('%-60s %s %s' % (name, 'ok' if ok else 'FAIL', detail))
    if not ok:
        fails.append(name)


first, last = min(frames + [f.get('off') or f['on'] for f in spec['frames']]), \
    max(frames + [f.get('off') or f['on'] for f in spec['frames']])
rd = nuke.nodes.Read()
rd['file'].fromUserText(os.path.join(ref_dir, spec['pattern'].replace('%04d', '####')).replace('\\', '/') +
                        ' %d-%d' % (first, last))
g = nuke.nodes.Group(name='LensSearch1')
L.build(g)
g.setInput(0, rd)
g.setInput(1, rd)
g['frames'].setValue(' '.join(str(f) for f in frames))
g['off_frames'].setValue(' '.join(str(fspec[f].get('off')) if fspec[f].get('off') else '-' for f in frames))
g['stop'].setValue(' '.join('%g' % fspec[f]['stop'] for f in frames))
g['focal'].setValue(float(case[-2:]) if case[-2:].isdigit() else 50.0)
g['fov'].setValue(info['fov'])
H = rd.format().height()

# picture area
L.detect_letterbox(g)
a = L.picture_area(g)
check('letterbox detected = spec active area', a == spec['active'], '%s vs %s' % (a, spec['active']))
if a != spec['active']:
    x0, y0, x1, y1 = spec['active']
    g['picture_area'].setValue([x0, H - y1 - 1, x1 + 1, H - y0])

# 1. spec boxes measured in Nuke vs measure_ref
labels = sorted(set(k for f in frames for k in fspec[f]['ghosts'] if k not in info.get('exclude', ())))
slot_of = dict(zip(labels, L.SLOTS))
for lab, s in slot_of.items():
    g['ghost_' + s].clearAnimated()
    on = [f for f in frames if lab in fspec[f]['ghosts']]
    for f in on:
        L.set_box(g, s, f, fspec[f]['ghosts'][lab])
    g['frames_' + s].setValue(' '.join(str(f) for f in on))
    shapes = set(fspec[f].get('shape', {}).get(lab) for f in on)
    if any(lab in fspec[f].get('ellipse', {}) for f in on):
        print('note: %s has an artist ellipse in the spec; measured as %s here' % (lab, shapes))
    g['shape_' + s].setValue(1 if 'oval' in shapes else 0)
L.refresh_slots(g)
meas, spc, problems = L._measure(g, None, L._Progress('measure'))
for rec in meas:
    ref = measured_ref[rec['on']]
    dl = math.hypot(rec['light'][0] - ref['light'][0], rec['light'][1] - ref['light'][1])
    check('frame %d light matches measure_ref' % rec['on'], dl < 0.002, '%.4f of width' % dl)
    for lab, s in slot_of.items():
        if lab not in ref['ghosts']:
            continue
        r = ref['ghosts'][lab]
        if r.get('method') == 'manual ellipse' or all(abs(v - round(v)) < 1e-9 for v in r['px']):
            print('frame %d ghost %s: hand-set in measure_ref\'s data, not compared' % (rec['on'], lab))
            continue
        m = rec['ghosts'].get(s)
        if m is None:
            check('frame %d ghost %s measured' % (rec['on'], lab), False)
            continue
        dp = math.hypot(m['pos'][0] - r['pos'][0], m['pos'][1] - r['pos'][1])
        ds = abs(math.log(m['size'] / r['size'])) if r.get('size') else 0.0
        check('frame %d ghost %s (%s) matches measure_ref' % (rec['on'], lab, m['method']),
              dp < 0.002 and ds < 0.02, 'pos %.4f size %.3f' % (dp, ds))

# 2. detection
L._detect(g)
for f in frames:
    for lab in fspec[f]['ghosts']:
        if lab in info.get('exclude', ()):
            continue
        bx = fspec[f]['ghosts'][lab]
        cx, cy = (bx[0] + bx[2]) / 2.0, (bx[1] + bx[3]) / 2.0
        hit = [s for s in L.SLOTS if f in L.ghost_frames(g, s) and
               (lambda b: b[0] <= cx <= b[2] and b[1] <= cy <= b[3])(L.box_at(g, s, f))]
        print('detect: frame %d ghost %s -> %s' % (f, lab, ','.join(hit) or 'NOT FOUND'))
for s in L.SLOTS:
    if L.ghost_frames(g, s):
        print('detect: slot %s frames %s boxes %s' % (s, L.ghost_frames(g, s),
                                                     [[int(v) for v in L.box_at(g, s, f)] for f in L.ghost_frames(g, s)]))
nuke.scriptSaveAs(os.path.join(out_dir, 'lens_search_%s_detected.nk' % case), overwrite=1)

# 3. search on boxes that reproduce measure_ref's data: hand-set centres
# (whole-pixel px in the measured JSON) and the spec's artist ellipses become
# "Box is the outline" boxes, use=position ghosts "Position only".
for s in L.SLOTS:
    g['frames_' + s].setValue('')
    g['ghost_' + s].clearAnimated()
for lab, s in slot_of.items():
    on = [f for f in frames if lab in fspec[f]['ghosts']]
    shape = 0
    for f in on:
        r = measured_ref[f]['ghosts'].get(lab, {})
        ell = fspec[f].get('ellipse', {}).get(lab)
        hand = r and all(abs(v - round(v)) < 1e-9 for v in r['px'])
        if ell or hand:
            cx, cy, ax, ay = ell if ell else (r['px'][0], r['px'][1], 2 * r['sx_px'], 2 * r['sy_px'])
            L.set_box(g, s, f, [cx - ax, cy - ay, cx + ax, cy + ay])
            shape = 2
        else:
            L.set_box(g, s, f, fspec[f]['ghosts'][lab])
        if fspec[f].get('use', {}).get(lab) == 'position':
            shape = 3
    if shape == 2 and not all(fspec[f].get('ellipse', {}).get(lab) or
                              all(abs(v - round(v)) < 1e-9 for v in measured_ref[f]['ghosts'][lab]['px']) for f in on):
        print('note: ghost %s mixes hand-set and measured frames; all measured as box outlines' % lab)
        for f in on:
            r = measured_ref[f]['ghosts'][lab]
            cx, cy, ax, ay = r['px'][0], r['px'][1], 2 * r['sx_px'], 2 * r['sy_px']
            L.set_box(g, s, f, [cx - ax, cy - ay, cx + ax, cy + ay])
    g['shape_' + s].setValue(shape)
    g['frames_' + s].setValue(' '.join(str(f) for f in on))
L.refresh_slots(g)
meas, spc, problems = L._measure(g, None, L._Progress('measure'))
for rec in meas:
    for lab, s in slot_of.items():
        r = measured_ref[rec['on']]['ghosts'].get(lab)
        m = rec['ghosts'].get(s)
        if r and m:
            dp = math.hypot(m['pos'][0] - r['pos'][0], m['pos'][1] - r['pos'][1])
            ds = abs(math.log(m['size'] / r['size'])) if m.get('size') and r.get('size') else 0.0
            check('search input: frame %d ghost %s = measure_ref data' % (rec['on'], lab), dp < 0.002 and ds < 0.02,
                  'pos %.4f size %.3f' % (dp, ds))
L.LENS_DIR = os.path.join(out_dir, 'lenses')     # don't touch the user's lens folder
if not no_search:
    job = L.run_search(g, mode=opts.get('--mode', 'quick'), wait=True)
    check('search finished', job.status == 'done', job.message)
    r = L.results(g).get('result') or {}
    print(L._summary(r, job.mode))
    print('start %s, files %s, %.1f s' % (r.get('start'), [os.path.basename(f['path']) for f in r.get('files', [])],
                                         r.get('seconds', 0)))
    print(r.get('check', ''))
    print('overlay: %s' % g.node('Overlay')['file'].value())
    # 4. apply
    try:
        fs = nuke.createNode('FlareSimPlus', inpanel=False)
    except Exception as e:
        fs = None
        print('FlareSimPlus not loaded (%s): apply not tested' % e)
    if fs is not None and r:
        g['flaresim_node'].setValue(fs.fullName())
        before = fs['lens_file'].value()
        msg = L.apply_to_flaresim(g)
        print(msg)
        check('apply sets the lens', os.path.isfile(fs['lens_file'].value()) and fs['lens_file'].value() != before)
nuke.scriptSaveAs(os.path.join(out_dir, 'lens_search_%s.nk' % case), overwrite=1)
print('%d failed' % len(fails) if fails else 'all passed')
sys.exit(1 if fails else 0)
