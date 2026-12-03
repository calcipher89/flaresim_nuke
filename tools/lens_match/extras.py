#!/usr/bin/env python3
"""
extras.py - render the CPU-side flare layers of a look without Nuke.

Thin wrapper around flaresim_extras_render (tools/lens_match/extras_render.cpp,
built with the CPU-only CMake build).  It reproduces the node's haze and
starburst (+ rays, ring) layers of one Manual XY light; checked against Nuke
15.1 renders of the APL 50 look: energy within 0.2 %, per-pixel within
0.6 % (starburst) and 1-3 % (haze).

    from extras import render
    img = render(look['knobs'], (956.9, 249.0), 'starburst', fov=54.8)
    # float32 (h, w, 3), rows top to bottom, light value = Light Colour x 8

The light is given in picture pixels, y down (as measure_ref.py reports it);
it is snapped to the nearest pixel, as the node's Manual XY does.
"""

import os
import subprocess
import tempfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, '..', '..'))

# The knobs the renderer understands (same names as the node and looks).
KNOBS = (
    'haze_gain', 'haze_radius', 'haze_passes', 'haze_shape', 'haze_tint', 'haze_aspect',
    'haze_core_tint', 'starburst_gain', 'starburst_scale', 'starburst_tint',
    'starburst_fringe', 'starburst_softness', 'starburst_reach', 'rays_gain', 'rays_count',
    'rays_length', 'rays_width', 'rays_spread', 'rays_angle', 'rays_seed', 'rays_tint',
    'ring_gain', 'ring_radius', 'ring_aspect', 'ring_width', 'ring_rainbow', 'ring_arc',
    'ring_angle', 'ring_tint', 'ring_streaks', 'ring_streak_count', 'ring_streak_width',
    'ring_jitter', 'ring_jitter_size', 'aperture_blades', 'aperture_rotation',
    'dirt_gain', 'dirt_spread')

# Look knobs that switch a layer off when false.
_ENABLE = {'haze': 'haze_enable', 'starburst': 'starburst_enable', 'dirt': 'dirt_enable'}


def find_binary():
    """The renderer: $FLARESIM_EXTRAS_RENDER, else build/ under the repo."""
    env = os.environ.get('FLARESIM_EXTRAS_RENDER')
    if env:
        return env
    for d in ('build', os.path.join('build', 'Release'), os.path.join('build', 'Debug')):
        for name in ('flaresim_extras_render', 'flaresim_extras_render.exe'):
            p = os.path.join(ROOT, d, name)
            if os.path.isfile(p):
                return p
    raise FileNotFoundError('flaresim_extras_render not found: build the repo with '
                            '-DFLARESIM_BUILD_PLUGINS=OFF or set FLARESIM_EXTRAS_RENDER')


def _fmt(v):
    if isinstance(v, bool):
        return '1' if v else '0'
    if isinstance(v, (list, tuple)):
        return ','.join('%.9g' % float(x) for x in v)
    return '%.9g' % float(v)


def knob_args(knobs):
    """knob=value arguments for the knobs the renderer knows (others ignored)."""
    return ['%s=%s' % (k, _fmt(knobs[k])) for k in KNOBS if k in knobs]


def render(knobs, light, layer, size=(1920, 800), fov=54.8, light_rgb=(1.0, 1.0, 1.0),
           binary=None):
    """Render one layer ('haze', 'starburst' or 'dirt') of one light.

    Returns float32 (h, w, 3), rows top to bottom.  A layer whose *_enable
    knob is false comes back black.  'dirt' is the light reaching the lens
    dirt: multiply by the dirt image (dirt_gain applied)."""
    w, h = size
    if layer not in _ENABLE:
        raise ValueError('layer must be haze, starburst or dirt')
    if knobs.get(_ENABLE[layer], layer != 'dirt') is False:
        return np.zeros((h, w, 3), np.float32)
    binary = binary or find_binary()
    fd, path = tempfile.mkstemp(suffix='.raw')
    os.close(fd)
    try:
        cmd = [binary, '--size', '%d,%d' % (w, h), '--fov', '%.9g' % fov,
               '--light', '%.9g,%.9g' % (light[0], light[1]),
               '--light-rgb', _fmt(light_rgb), '--layer', layer] + knob_args(knobs) + ['-o', path]
        subprocess.run(cmd, check=True)
        img = np.fromfile(path, np.float32).reshape(3, h, w).transpose(1, 2, 0)
        return np.ascontiguousarray(img)
    finally:
        os.remove(path)


if __name__ == '__main__':
    import json
    import sys
    if len(sys.argv) < 4:
        print('usage: extras.py LOOK.json X,Y LAYER [FOV] [out.npy]')
        sys.exit(1)
    look = json.load(open(sys.argv[1], encoding='utf-8'))
    xy = [float(v) for v in sys.argv[2].split(',')]
    fov = float(sys.argv[4]) if len(sys.argv) > 4 else 54.8
    img = render(look['knobs'], xy, sys.argv[3], fov=fov)
    print('sum %.6g  max %.6g' % (img.sum(), img.max()))
    if len(sys.argv) > 5:
        np.save(sys.argv[5], img)
