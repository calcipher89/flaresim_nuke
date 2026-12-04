"""
make_lens_search_demo.py - a Nuke script with a Lens Search node per Hawk
reference lens, already searched, and its lens on a FlareSim+ node.

    nuke -t make_lens_search_demo.py REF_DIR OUT_DIR [--keys APL50,VL55,VL35] [--mode quick|full]
          [--nuke-dir DIR]

Per lens KEY (frames, light-off frames and stops from spec_hawk.json /
spec_vl55.json; ghost boxes that reproduce measure_ref's data, as
nuke_lens_search_test.py):

  Ref_KEY          Read of the reference sequence
  LensSearch_KEY   the Lens Search node, Run Search done, results on its Results
                   tab; its output is Ref with the overlay (yellow: measured
                   ghost, cyan dashed: the found lens's ghost, red: light)
  Flare_KEY        FlareSimPlus with the found lens and FOV, stock settings, a
                   Manual XY light keyed on the measured light per frame
  Comp_KEY         Flare_KEY added over the light-off plate where the frame has
                   one (else over black)
  Compare_KEY      LensSearch_KEY | Comp_KEY side by side

The found lenses are saved in OUT_DIR/lenses, the runs and overlays in OUT_DIR/runs.  --nuke-dir (default: this
repo's nuke/ folder) is put on the script's Python path on load, so the
script works before the Lens Search is installed with the plugin.
Saves OUT_DIR/lens_search_hawk.nk.
"""

import json
import os
import sys

import nuke

args = sys.argv[1:]
opts = {}
for flag in ('--keys', '--mode', '--nuke-dir'):
    if flag in args:
        i = args.index(flag)
        opts[flag] = args[i + 1]
        del args[i:i + 2]
ref_dir, out_dir = args[0], args[1]
here = os.path.dirname(os.path.abspath(__file__))
nuke_dir = os.path.abspath(opts.get('--nuke-dir', os.path.join(here, '..', '..', '..', 'nuke')))
sys.path.insert(0, nuke_dir)
import FlareSimPlus_LensSearch as L  # noqa: E402

keys = opts.get('--keys', 'APL50,VL55,VL35').split(',')
mode = opts.get('--mode', 'quick')
os.makedirs(out_dir, exist_ok=True)
L.LENS_DIR = os.path.join(out_dir, 'lenses')
L.RUNS_DIR = os.path.join(out_dir, 'runs')        # search runs and overlays stay with the demo
# light colour = the test light's brightness in these frames (as hawk_v7_compare.nk)
LIGHT = {'APL50': (0.2025, 0.2446, 0.3698), 'VL35': (0.1435, 0.1733, 0.2620), 'VL55': (0.1199, 0.1448, 0.2189)}
FOCAL = {'APL50': 50.0, 'VL35': 35.0, 'VL55': 55.0}

nuke.addFormat('1920 1080 1.0 HD_1080_sq')
nuke.root()['format'].setValue('HD_1080_sq')
nuke.root()['onScriptLoad'].setValue(
    'import sys\nd = %r\nif d not in sys.path:\n    sys.path.insert(0, d)' % nuke_dir.replace('\\', '/'))
all_frames = []
summary = []
for col, key in enumerate(keys):
    spec_file, meas_file = ('spec_vl55.json', 'vl55_measured.json') if key == 'VL55' else \
        ('spec_hawk.json', 'hawk_measured.json')
    spec = json.load(open(os.path.join(here, spec_file)))
    measured_ref = {m['on']: m for m in json.load(open(os.path.join(here, meas_file)))}
    info = spec['lenses'][key]
    frames = info['frames']
    fspec = {f['on']: f for f in spec['frames']}
    used = frames + [fspec[f]['off'] for f in frames if fspec[f].get('off')]
    all_frames += used
    x0 = col * 700
    rd = nuke.nodes.Read(name='Ref_' + key)
    rd['file'].fromUserText(os.path.join(ref_dir, spec['pattern'].replace('%04d', '####')).replace('\\', '/') +
                            ' %d-%d' % (min(used), max(used)))
    rd.setXYpos(x0, 0)
    g = nuke.nodes.Group(name='LensSearch_' + key)
    L.build(g)
    g.setInput(0, rd)
    g.setInput(1, rd)
    g.setXYpos(x0, 150)
    g['frames'].setValue(' '.join(str(f) for f in frames))
    g['off_frames'].setValue(' '.join(str(fspec[f]['off']) if fspec[f].get('off') else '-' for f in frames))
    g['stop'].setValue(' '.join('%g' % fspec[f]['stop'] for f in frames))
    g['focal'].setValue(FOCAL[key])
    g['fov'].setValue(info['fov'])
    H = rd.format().height()
    ax0, ay0, ax1, ay1 = spec['active']
    g['picture_area'].setValue([ax0, H - ay1 - 1, ax1 + 1, H - ay0])
    # boxes reproducing measure_ref's data (see nuke_lens_search_test.py)
    labels = sorted(set(k for f in frames for k in fspec[f]['ghosts'] if k not in info.get('exclude', ())))
    for lab, s in zip(labels, L.SLOTS):
        on = [f for f in frames if lab in fspec[f]['ghosts']]
        refs = {f: measured_ref[f]['ghosts'].get(lab, {}) for f in on}
        ells = {f: fspec[f].get('ellipse', {}).get(lab) for f in on}
        hand = any(ells[f] or (refs[f] and all(abs(v - round(v)) < 1e-9 for v in refs[f]['px'])) for f in on)
        shape, toks = 0, []
        g['ghost_' + s].clearAnimated()
        for f in on:
            r = refs[f]
            if hand:
                cx, cy, ax, ay = ells[f] if ells[f] else (r['px'][0], r['px'][1], 2 * r['sx_px'], 2 * r['sy_px'])
                L.set_box(g, s, f, [cx - ax, cy - ay, cx + ax, cy + ay])
                shape = 2
            else:
                L.set_box(g, s, f, fspec[f]['ghosts'][lab])
                if fspec[f].get('shape', {}).get(lab) == 'oval':
                    shape = 1
            toks.append('%dp' % f if r.get('use') == 'position' else str(f))
        g['shape_' + s].setValue(shape)
        g['frames_' + s].setValue(' '.join(toks))
    L.refresh_slots(g)

    fs = nuke.nodes.FlareSimPlus(name='Flare_' + key, inputs=[nuke.nodes.Constant(
        name='Black_' + key, format='HD_1080_sq', color=0)])
    fs.input(0).setXYpos(x0 + 300, 150)
    fs.setXYpos(x0 + 300, 260)
    g['flaresim_node'].setValue(fs.fullName())

    job = L.run_search(g, mode=mode, wait=True)
    res = L.results(g).get('result') or {}
    print('%s: %s, %s' % (key, job.status, L._summary(res, mode)))
    summary.append((key, res))
    if job.status == 'done':
        print(L.apply_to_flaresim(g))
    for k, v in [('show_advanced', True), ('source_mode', 'Manual XY'), ('light_color', list(LIGHT[key])),
                 ('use_camera', False), ('ghost_render', 'Smooth'), ('quality', 'High')]:
        kn = fs.knobs().get(k)
        if kn is not None:
            try:
                kn.setValue(v)
            except Exception as e:
                print('  %s: %s' % (k, e))
    meas = L._load(g, 'measured')
    xy = fs['manual_xy']
    xy.setAnimated()
    for fr in meas.get('frames', []):
        lx, ly = fr['light_px']
        xy.setValueAt(lx, fr['on'], 0)
        xy.setValueAt(H - ly, fr['on'], 1)

    plate = nuke.nodes.Read(name='LightOff_' + key)
    plate['file'].fromUserText(rd['file'].value() + ' %d-%d' % (min(used), max(used)))
    offmap = [(f, fspec[f]['off']) for f in frames if fspec[f].get('off')]
    plate['frame_mode'].setValue('expression')
    expr = ' : '.join('frame==%d ? %d' % (a, b) for a, b in offmap) + (' : ' if offmap else '') + '0'
    plate['frame'].setValue(expr if offmap else '0')
    plate['on_error'].setValue('black')
    plate.setXYpos(x0 + 150, 260)
    comp = nuke.nodes.Merge2(name='Comp_' + key, operation='plus', inputs=[plate, fs])
    comp.setXYpos(x0 + 150, 380)
    cs = nuke.nodes.ContactSheet(name='Compare_' + key, inputs=[g, comp], rows=1, columns=2,
                                 width=3840, height=1080, roworder='TopBottom')
    cs.setXYpos(x0 + 75, 500)
    st = (res.get('status') or 'no result').upper()
    bd = nuke.nodes.BackdropNode(
        label='%s  frames %s\nsearch: %s %d/%d, start %s\nleft: reference + overlay   right: FlareSim+ with the found lens'
              % (key, ' '.join(str(f) for f in frames), st, res.get('n_pass', 0), res.get('n_obs', 0),
                 res.get('start', '-')),
        bdwidth=620, bdheight=640, note_font_size=14)
    bd.setXYpos(x0 - 40, -90)

nuke.root()['first_frame'].setValue(min(all_frames))
nuke.root()['last_frame'].setValue(max(all_frames))
out = os.path.join(out_dir, 'lens_search_hawk.nk')
nuke.scriptSaveAs(out, overwrite=1)
print('saved', out)
for key, res in summary:
    print('%-6s %s' % (key, L._summary(res, mode)))
    print(res.get('check', ''))
