#!/usr/bin/env python3
"""eval_look.py - score a look on a reference frame without Nuke (base render + CPU layers).

    python3 eval_look.py spec.json LENS FRAME --base DIR look.json [look2.json ...] [--measured m.json]
Prints the measure_look comparison summary per look: veil/core ring ratios, streak peak ratios,
spike rms ratio and the veil+core log rms (0 = exact)."""
import argparse, json, math, os, sys
import numpy as np
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE)
import extras, measure_look as ml, fit_look as fl  # noqa: E402


def compose(look, spec, lens, fr, base_dir, measured=None):
    ref, base, light, mask, has_off = fl.load_frame(spec, lens, fr, base_dir, measured)
    k = dict(look['knobs']); k.update({a: b for a, b in look.get('_per_frame', {}).get(str(fr), {}).items()
                                       if not a.startswith('_')})
    info = spec['lenses'][lens]
    h, w = ref.shape[:2]
    rgb = info.get('fit', {}).get('light_rgb', [1, 1, 1])
    img = base.copy()
    for layer in ('haze', 'starburst'):
        img += extras.render(k, light, layer, size=(w, h), fov=info['fov'], light_rgb=rgb)
    return ref, img, light, mask


def score(look, spec, lens, fr, base_dir, measured=None):
    ref, img, light, mask = compose(look, spec, lens, fr, base_dir, measured)
    c = ml.compare(ml.features(ref, light, mask), ml.features(img, light, mask))
    return c


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument('spec'); ap.add_argument('lens'); ap.add_argument('frame', type=int)
    ap.add_argument('--base', required=True); ap.add_argument('--measured')
    ap.add_argument('looks', nargs='+')
    a = ap.parse_args(argv)
    spec = json.load(open(a.spec))
    meas = {m['on']: m['light_px'] for m in json.load(open(a.measured))} if a.measured else None
    for lp in a.looks:
        c = score(json.load(open(lp)), spec, a.lens, a.frame, a.base, meas)
        print('==', os.path.basename(lp), 'veil+core log rms %.3f' % c['summary']['veil_core_log_rms'])
        print('  veil', ' '.join('%d:%.2f' % (v['r'][0], v['lum_ratio']) for v in c['veil']),
              '| core', ' '.join('%d:%.2f' % (v['r'][0], v['lum_ratio']) for v in c['core']))
        print('  B/G ref', ' '.join('%.2f' % v['bg_ref'] for v in c['veil'] + c['core']),
              '| ours', ' '.join('%.2f' % v['bg_ours'] for v in c['veil'] + c['core']))
        print('  streak', ' '.join('%s%d:%.2f' % (v['side'][0], v['band'][0], v['peak_ratio']) for v in c['streak']))
        print('  spikes', ' '.join('%d:%.2f' % (v['r'][0], v['rms_ratio']) for v in c['spikes']))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
