"""
FlareSimPlus_LensSearch.py - the FlareSim+ Lens Search node.

Finds a .lens whose FlareSim+ ghosts land where the ghosts of a reference
flare do, and puts it on a FlareSim+ node.  It is a Group node (made by
create(), Filter > FlareSim+ Lens Search) with:

  inputs   Ref       the reference frames: a light moving around a dark set
           LightOff  optional: the same set with the light off (a still or
                     a sequence), subtracted so only the flare is measured
  output   Ref, with the measurements drawn over it (Show Overlay); nothing
           is drawn outside the GUI, so a render farm sees Ref unchanged.

Workflow:
  1. List the reference frames, set the lens (T-stop, focal length, sensor
     width, squeeze) and pick the FlareSim+ node to link.
  2. Detect Ghosts: on every frame the light is found (brightest compact
     blob), the ghosts are found in light-on minus light-off and linked
     across frames, and each ghost (A, B, ...) gets a box in the Viewer,
     keyed per frame.  Move, resize, add or remove ghosts by hand; each
     ghost's Frames list says which frames it is measured on.
  3. Run Search: the boxes are measured (FlareSimPlus_GhostMeasure, the same
     numbers as tools/lens_match/measure_ref.py) and tools/lens_match/search.py
     runs in the background with Nuke's own Python, with a progress bar and
     Cancel.  Quick takes about a minute; Full is the original 10-20 minute
     search, offered when Quick doesn't find a lens that passes.
  4. Results tab: pass or fail per observation, the lens's ghosts drawn next
     to the reference's in the Viewer, Apply to FlareSim+ (one Ctrl+Z undoes
     it) and Save Lens.

The search scripts and flaresim_ghost_probe are installed in lens_match/
next to this file (FLARESIM_LENS_MATCH_DIR overrides; in a source checkout
tools/lens_match and build/ are used).  Runs are kept in
~/.nuke/FlareSim/lens_search/<script>_<node>/.  FLARESIM_PYTHON names the
Python to run the search with when Nuke's own can't be found.
"""

import base64
import datetime
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
import zlib

import nuke

import FlareSimPlus_GhostMeasure as gm

try:
    import FlareSimPlus_Log as _log
except Exception:      # logging is optional
    _log = None

try:
    from PySide6 import QtCore, QtGui, QtWidgets
except ImportError:
    try:
        from PySide2 import QtCore, QtGui, QtWidgets
    except ImportError:          # nuke -t without Qt
        QtCore = QtGui = QtWidgets = None

TAG = 'fsp_lens_search'          # knob that marks a Lens Search group
NODE_LABEL = 'FlareSim+ Lens Search'
SLOTS = 'ABCDEFGH'
SHAPES = ['auto', 'oval', 'box', 'position']
SHAPE_LABELS = ['Auto (footprint)', 'Oval (rim fit)', 'Box is the outline', 'Position only']
MODES = ['quick', 'full']
MODE_LABELS = ['Quick (about a minute)', 'Full (10-20 minutes)']
USER_DIR = os.path.join(os.path.expanduser('~'), '.nuke', 'FlareSim')
RUNS_DIR = os.path.join(USER_DIR, 'lens_search')
LENS_DIR = os.path.join(USER_DIR, 'lenses')
HERE = os.path.dirname(os.path.abspath(__file__))
REF_KEY = 'REF'

# colours of the Viewer overlay (8-bit sRGB)
C_LIGHT = (255, 60, 60)
C_BOX = (150, 150, 150)
C_REF = (255, 220, 0)
C_LENS = (0, 230, 255)
C_EXTRA = (255, 0, 200)


def _host():
    try:
        return socket.gethostname().split('.')[0]
    except Exception:
        return 'this machine'


def _debug(fmt, *args):
    if _log:
        _log.debug('lens_search', fmt, *args)


def _error(fmt, *args):
    if _log:
        _log.error('lens_search', fmt, *args)


class SearchError(Exception):
    pass


# ---------------------------------------------------------------------------
# Where things are
# ---------------------------------------------------------------------------
def lens_match_dir():
    """Folder with search.py (and the probe, when installed)."""
    cands = [os.environ.get('FLARESIM_LENS_MATCH_DIR', ''),
             os.path.join(HERE, 'lens_match'),
             os.path.join(HERE, '..', 'tools', 'lens_match')]
    for d in cands:
        if d and os.path.isfile(os.path.join(d, 'search.py')):
            return os.path.normpath(d)
    raise SearchError('The lens search scripts are not installed on %s: no lens_match/search.py next to %s '
                      '(set FLARESIM_LENS_MATCH_DIR).' % (_host(), HERE))


def probe_path():
    exe = 'flaresim_ghost_probe' + ('.exe' if os.name == 'nt' else '')
    env = os.environ.get('FLARESIM_GHOST_PROBE')
    if env:
        if os.path.isfile(env):
            return env
        raise SearchError('FLARESIM_GHOST_PROBE is set to %s, which does not exist on %s.' % (env, _host()))
    d = lens_match_dir()
    for p in (os.path.join(d, exe), os.path.join(d, '..', '..', 'build', exe),
              os.path.join(d, '..', '..', 'build', 'Release', exe)):
        if os.path.isfile(p):
            return os.path.normpath(p)
    raise SearchError('%s is missing on %s (it is installed in lens_match/ next to the plugin).' % (exe, _host()))


def python_exe():
    """Nuke's own Python (search.py needs only the standard library)."""
    env = os.environ.get('FLARESIM_PYTHON')
    if env:
        return env
    exe = sys.executable or ''
    base = os.path.basename(exe).lower()
    if base.startswith('python'):
        return exe
    d = os.path.dirname(exe)
    names = (['python.exe', 'python3.exe'] if os.name == 'nt' else
             ['python3', 'python', 'python%d.%d' % sys.version_info[:2]])
    for sub in ('', 'bin'):
        for n in names:
            p = os.path.join(d, sub, n)
            if os.path.isfile(p):
                return p
    raise SearchError("Nuke's Python was not found next to %s on %s; set FLARESIM_PYTHON to a Python %d.%d."
                      % (exe, _host(), sys.version_info[0], sys.version_info[1]))


def _safe(s):
    return re.sub(r'[^A-Za-z0-9_.-]+', '_', s).strip('_') or 'untitled'


def node_dir(node):
    """~/.nuke/FlareSim/lens_search/<script>_<node>_<id>/"""
    script = os.path.splitext(os.path.basename(nuke.root().name() or ''))[0]
    if not script or script == 'Root':
        script = 'untitled'
    return os.path.join(RUNS_DIR, '%s_%s_%s' % (_safe(script), _safe(node.name()), node[TAG].value()[:8]))


# ---------------------------------------------------------------------------
# Building the node
# ---------------------------------------------------------------------------
def _k(node, name):
    return node.knobs().get(name)


def is_lens_search(node):
    return node is not None and TAG in node.knobs()


def create():
    """Filter > FlareSim+ Lens Search."""
    g = nuke.createNode('Group', inpanel=False)
    g.setName('LensSearch1' if nuke.toNode('LensSearch1') is None else 'LensSearch')
    build(g)
    g.showControlPanel()
    return g


def build(g):
    """Inside nodes and knobs of a Lens Search group."""
    with g:
        ref = nuke.nodes.Input(name='Ref')
        off = nuke.nodes.Input(name='LightOff')
        off['number'].setValue(1)
        ref['number'].setValue(0)
        ov = nuke.nodes.Read(name='Overlay')
        for kn, v in (('on_error', 'black'), ('before', 'black'), ('after', 'black'), ('premultiplied', True)):
            if kn in ov.knobs():
                try:
                    ov[kn].setValue(v)
                except Exception:
                    pass
        mg = nuke.nodes.Merge2(name='OverlayOver', inputs=[ref, ov])
        mg['operation'].setValue('over')
        sw = nuke.nodes.Switch(name='OverlaySwitch', inputs=[ref, mg])
        sw['which'].setExpression('parent.show_overlay && $gui && [string length [value Overlay.file]] > 0')
        out = nuke.nodes.Output(inputs=[sw])
        # tidy layout: Ref trunk down the middle
        ref.setXYpos(0, 0)
        off.setXYpos(-200, 0)
        ov.setXYpos(200, 60)
        mg.setXYpos(0, 160)
        sw.setXYpos(0, 240)
        out.setXYpos(0, 320)

    g['label'].setValue('[value ghost_count] ghosts\n[value result_short]')
    g['tile_color'].setValue(0x3a2d5cff)
    g.addKnob(nuke.Tab_Knob('lens_search_tab', 'Lens Search'))
    k = nuke.String_Knob(TAG, 'id')
    k.setValue(uuid.uuid4().hex)
    k.setFlag(nuke.INVISIBLE)
    g.addKnob(k)
    g.addKnob(nuke.Text_Knob('title', '', '<b>FlareSim+ Lens Search</b>  find a lens whose ghosts match a reference flare'))

    g.addKnob(nuke.Text_Knob('div_ref', 'Reference'))
    k = nuke.String_Knob('frames', 'Frames')
    k.setTooltip('Reference frames to measure, e.g. "47 48 58 45 70" or "101-109x2".  Frames far apart '
                 '(the light in different places) tell the search the most.')
    g.addKnob(k)
    k = nuke.PyScript_Knob('add_frame', 'Add Current Frame', 'import FlareSimPlus_LensSearch as L; L.add_current_frame(nuke.thisNode())')
    g.addKnob(k)
    k = nuke.String_Knob('off_frames', 'Light-off Frame')
    k.setTooltip('Frame of the LightOff input subtracted from each reference frame: empty = the same frame number, '
                 'one number = that frame for all, or one per reference frame ("-" = none for that frame).  '
                 'Ignored when LightOff is not connected.')
    g.addKnob(k)
    k = nuke.BBox_Knob('picture_area', 'Picture Area')
    k.setTooltip('The picture inside any letterbox bars, in pixels; all zeros = the whole frame.  Positions are '
                 'measured in widths of this area.  Detect Letterbox sets it from the first reference frame.')
    g.addKnob(k)
    k = nuke.PyScript_Knob('detect_letterbox', 'Detect Letterbox', 'import FlareSimPlus_LensSearch as L; L.detect_letterbox(nuke.thisNode())')
    g.addKnob(k)

    g.addKnob(nuke.Text_Knob('div_lens', 'Lens'))
    k = nuke.String_Knob('stop', 'T-stop')
    k.setValue('2.8')
    k.setTooltip('The stop the reference was shot at: one value, or one per reference frame.  The result has a '
                 '.lens per stop (FlareSim+ has no stop knob; the stop is in the file).')
    g.addKnob(k)
    for name, label, val, tip in (
            ('focal', 'Focal Length (mm)', 50.0, 'The lens\'s focal length; the result is scaled to it.'),
            ('sensor_w', 'Sensor Width (mm)', 24.89, 'Width of the camera gate that the picture area covers.'),
            ('squeeze', 'Anamorphic Squeeze', 2.0, '2 for a 2x anamorphic, 1 for a spherical lens.'),
            ('fov', 'FOV H (deg)', 0.0, 'Horizontal field of view of the de-squeezed picture.  Follows focal length, '
             'sensor width and squeeze; type a value to override.')):
        k = nuke.Double_Knob(name, label)
        k.setValue(val)
        k.setTooltip(tip)
        g.addKnob(k)
    update_fov(g)

    g.addKnob(nuke.Text_Knob('div_ghosts', 'Ghosts'))
    k = nuke.PyScript_Knob('detect', 'Detect Ghosts', 'import FlareSimPlus_LensSearch as L; L.detect(nuke.thisNode())')
    k.setTooltip('Find the light and the ghosts on every reference frame and give each ghost a box (A, B, ...).  '
                 'Replaces the current boxes.')
    g.addKnob(k)
    k = nuke.Double_Knob('sensitivity', 'Sensitivity')
    k.setValue(1.0)
    k.setRange(0.25, 4)
    k.clearFlag(nuke.STARTLINE)
    k.setTooltip('Higher finds fainter ghosts (and more junk).')
    g.addKnob(k)
    k = nuke.PyScript_Knob('measure', 'Measure', 'import FlareSimPlus_LensSearch as L; L.measure(nuke.thisNode())')
    k.setTooltip('Measure the boxes as they are now and draw the result in the Viewer (yellow: the measured ghost, '
                 'red: the light).')
    g.addKnob(k)
    k = nuke.PyScript_Knob('add_ghost', 'Add Ghost', 'import FlareSimPlus_LensSearch as L; L.add_ghost(nuke.thisNode())')
    k.setTooltip('A new ghost box on the current frame; drag it over the ghost in the Viewer.')
    g.addKnob(k)
    k = nuke.Int_Knob('ghost_count', '')
    k.setFlag(nuke.INVISIBLE)
    g.addKnob(k)
    for s in SLOTS:
        k = nuke.BBox_Knob('ghost_' + s, s)
        k.setTooltip('Ghost %s: a box around it, keyed per frame (move it on each frame it is on).' % s)
        g.addKnob(k)
        k = nuke.Enumeration_Knob('shape_' + s, '', SHAPE_LABELS)
        k.clearFlag(nuke.STARTLINE)
        k.setTooltip('Auto: the bright footprint in the box.  Oval: fits the rim of a ring-shaped ghost.  '
                     'Box is the outline: the box itself is the ghost (draw it tight around the ghost when the '
                     'fits get it wrong, e.g. over a person or a lamp).  Position only: only the centre counts '
                     '(a ghost whose shape you can\'t see well).')
        g.addKnob(k)
        k = nuke.String_Knob('frames_' + s, 'frames')
        k.clearFlag(nuke.STARTLINE)
        k.setTooltip('Reference frames ghost %s is measured on, e.g. "47 48 58".  Add "p" to a frame (58p) to use '
                     'only its position there (the shape is hidden or unclear on that frame).  Empty removes '
                     'the ghost.' % s)
        g.addKnob(k)
        k = nuke.PyScript_Knob('remove_' + s, 'Off Here',
                               'import FlareSimPlus_LensSearch as L; L.remove_here(nuke.thisNode(), %r)' % s)
        k.clearFlag(nuke.STARTLINE)
        k.setTooltip('Stop measuring ghost %s on the current frame.' % s)
        g.addKnob(k)
    k = nuke.Boolean_Knob('show_overlay', 'Show Overlay')
    k.setValue(True)
    k.setFlag(nuke.STARTLINE)
    k.setTooltip('Draw the measurements (and after a search, the lens\'s ghosts) over Ref in the Viewer.  '
                 'Never drawn in a render outside the GUI.')
    g.addKnob(k)

    g.addKnob(nuke.Text_Knob('div_search', 'Search'))
    k = nuke.String_Knob('flaresim_node', 'FlareSim+ Node')
    k.setTooltip('The FlareSim+ node the result is applied to.')
    g.addKnob(k)
    k = nuke.PyScript_Knob('pick_flaresim', 'Use Selected', 'import FlareSimPlus_LensSearch as L; L.pick_flaresim(nuke.thisNode())')
    k.setTooltip('Link the selected FlareSim+ node (or the only one in the script).')
    g.addKnob(k)
    k = nuke.Enumeration_Knob('mode', 'Search', MODE_LABELS)
    k.setTooltip('Quick: about a minute.  Full: the original 10-20 minute search, which looks at every lens in '
                 'more detail; use it when Quick doesn\'t find a lens that passes.')
    g.addKnob(k)
    g.addKnob(nuke.PyCustom_Knob('search_ui', '', '__import__("FlareSimPlus_LensSearch").SearchKnob()'))

    g.addKnob(nuke.Tab_Knob('results_tab', 'Results'))
    g.addKnob(nuke.PyCustom_Knob('results_ui', '', '__import__("FlareSimPlus_LensSearch").ResultsKnob()'))
    k = nuke.Boolean_Knob('apply_fov', 'Apply also sets FOV H')
    k.setValue(True)
    k.setTooltip('Apply to FlareSim+ also sets the node\'s FOV H to this search\'s (a Camera on its cam input '
                 'still overrides it).')
    g.addKnob(k)
    for name in ('results', 'result_short', 'run_dir', 'measured'):
        k = nuke.String_Knob(name, name)
        k.setFlag(nuke.INVISIBLE)
        g.addKnob(k)
    # A script with this node must still open (and render on a farm) where the
    # Lens Search isn't installed: the callbacks skip when the module is missing.
    g['knobChanged'].setValue('try:\n    import FlareSimPlus_LensSearch as L\nexcept ImportError:\n    L = None\n'
                              'if L:\n    L.knob_changed()')
    g['onCreate'].setValue('try:\n    import FlareSimPlus_LensSearch as L\nexcept ImportError:\n    L = None\n'
                           'if L:\n    L.on_create()')
    refresh_slots(g)


def update_fov(node):
    f, w, sq = node['focal'].value(), node['sensor_w'].value(), node['squeeze'].value()
    if f > 0 and w > 0 and sq > 0:
        node['fov'].setValue(round(math.degrees(2 * math.atan(w * sq / (2.0 * f))), 3))


def knob_changed():
    node, k = nuke.thisNode(), nuke.thisKnob()
    if not is_lens_search(node):
        return
    n = k.name()
    if n in ('focal', 'sensor_w', 'squeeze'):
        update_fov(node)
    elif n.startswith('frames_') or n == 'showPanel':
        refresh_slots(node)


def on_create():
    """A copied node gets its own id (so its runs and jobs are its own)."""
    node = nuke.thisNode()
    if not is_lens_search(node):
        return
    me = node[TAG].value()
    for n in nuke.allNodes(recurseGroups=True):
        if n is not node and is_lens_search(n) and n[TAG].value() == me and n.fullName() != node.fullName():
            node[TAG].setValue(uuid.uuid4().hex)
            break


def refresh_slots(node):
    """Show the ghost rows in use (plus none spare: Add Ghost adds one)."""
    used = 0
    for s in SLOTS:
        on = bool(node['frames_' + s].value().strip())
        for kn in ('ghost_', 'shape_', 'frames_', 'remove_'):
            node[kn + s].setVisible(on)
        used += on
    node['ghost_count'].setValue(used)


# ---------------------------------------------------------------------------
# Frames and boxes
# ---------------------------------------------------------------------------
def parse_frames(text, marked=None):
    """'47 48 58', '101-109', '101-109x2', commas allowed -> unique ints in
    the order given.  A single frame may end in "p" (a ghost measured for
    its position only on that frame); those frames are added to the set
    `marked` when it is given."""
    out = []
    for tok in re.split(r'[\s,]+', text.strip()):
        if not tok:
            continue
        if re.match(r'^-?\d+p$', tok, re.I):
            if marked is not None:
                marked.add(int(tok[:-1]))
            tok = tok[:-1]
        m = re.match(r'^(-?\d+)(?:-(-?\d+)(?:x(\d+))?)?$', tok)
        if not m:
            raise SearchError('Frames: "%s" is not a frame number or range.' % tok)
        a = int(m.group(1))
        b = int(m.group(2)) if m.group(2) else a
        step = int(m.group(3) or 1)
        for f in range(a, b + 1, max(1, step)):
            if f not in out:
                out.append(f)
    return out


def ref_frames(node):
    fr = parse_frames(node['frames'].value())
    if not fr:
        raise SearchError('List the reference frames first (Frames).')
    return fr


def off_frame_for(node, frames):
    """{reference frame: light-off frame or None}."""
    if node.input(1) is None:
        return {f: None for f in frames}
    return _per_frame(node['off_frames'].value(), frames, 'Light-off Frame', int, default='same')


def stops_for(node, frames):
    """{reference frame: T-stop}."""
    out = _per_frame(node['stop'].value(), frames, 'T-stop', float, default=None)
    for f, v in out.items():
        if v is None or v <= 0:
            raise SearchError('Set the T-stop (one value, or one per reference frame).')
    return out


def _per_frame(text, frames, what, conv, default):
    """'' -> default ('same' = the frame itself), one value -> all frames,
    else one per frame; '-' = None."""
    toks = [t for t in re.split(r'[\s,]+', text.strip()) if t]
    if not toks:
        return {f: (f if default == 'same' else default) for f in frames}
    try:
        vals = [None if t == '-' else conv(t) for t in toks]
    except ValueError:
        raise SearchError('%s: "%s" is not a number.' % (what, text.strip()))
    if len(vals) == 1:
        return {f: vals[0] for f in frames}
    if len(vals) != len(frames):
        raise SearchError('%s lists %d values for %d reference frames.' % (what, len(vals), len(frames)))
    return dict(zip(frames, vals))


def add_current_frame(node):
    f = int(nuke.frame())
    fr = parse_frames(node['frames'].value())
    if f not in fr:
        fr.append(f)
    node['frames'].setValue(' '.join(str(v) for v in fr))


def ghost_frames(node, s, position_only=None):
    """Frames ghost s is measured on; frames marked "p" go into the set
    position_only when given."""
    try:
        return parse_frames(node['frames_' + s].value(), position_only)
    except SearchError:
        return []


def _height(node):
    src = node.input(0)
    return (src.format() if src is not None else node.format()).height()


def box_at(node, s, frame):
    """Ghost s's box at frame, in image pixels (row 0 at the top)."""
    k = node['ghost_' + s]
    x0, y0, x1, y1 = [k.valueAt(frame, i) for i in range(4)]
    H = _height(node)
    return [min(x0, x1), H - max(y0, y1), max(x0, x1) - 1, H - min(y0, y1) - 1]


def set_box(node, s, frame, box):
    """Key ghost s's box (image pixels, inclusive) at frame."""
    H = _height(node)
    k = node['ghost_' + s]
    if not k.isAnimated():
        k.setAnimated()
    vals = [box[0], H - box[3] - 1, box[2] + 1, H - box[1]]
    for i, v in enumerate(vals):
        k.setValueAt(float(v), frame, i)


def picture_area(node):
    """Picture area in image pixels (inclusive), row 0 at the top."""
    x0, y0, x1, y1 = node['picture_area'].value()
    H = _height(node)
    if x1 <= x0 or y1 <= y0:
        src = node.input(0)
        fmt = src.format() if src is not None else node.format()
        return [0, 0, fmt.width() - 1, fmt.height() - 1]
    return [int(round(x0)), int(round(H - y1)), int(round(x1)) - 1, int(round(H - y0)) - 1]


def add_ghost(node):
    for s in SLOTS:
        if not node['frames_' + s].value().strip():
            break
    else:
        nuke.message('All %d ghost slots are in use.' % len(SLOTS))
        return
    f = int(nuke.frame())
    a = picture_area(node)
    cx, cy = (a[0] + a[2]) / 2.0, (a[1] + a[3]) / 2.0
    r = (a[2] - a[0]) * 0.05
    node['ghost_' + s].clearAnimated()
    set_box(node, s, f, [cx - r, cy - r, cx + r, cy + r])
    node['frames_' + s].setValue(str(f))
    node['shape_' + s].setValue(0)
    refresh_slots(node)


def remove_here(node, s):
    f = int(nuke.frame())
    p = set()
    fr = [v for v in ghost_frames(node, s, p) if v != f]
    node['frames_' + s].setValue(' '.join('%d%s' % (v, 'p' if v in p else '') for v in fr))
    refresh_slots(node)


def pick_flaresim(node):
    sel = [n for n in nuke.selectedNodes() if n.Class().startswith('FlareSimPlus') and 'lens_file' in n.knobs()]
    if not sel:
        sel = [n for n in nuke.allNodes(recurseGroups=True)
               if n.Class().startswith('FlareSimPlus') and 'lens_file' in n.knobs()]
        if len(sel) != 1:
            nuke.message('Select the FlareSim+ node to link, then press Use Selected.')
            return
    node['flaresim_node'].setValue(sel[0].fullName())


def linked_flaresim(node):
    name = node['flaresim_node'].value().strip()
    if not name:
        return None
    n = nuke.toNode(name)
    if n is None or 'lens_file' not in n.knobs():
        return None
    return n


# ---------------------------------------------------------------------------
# Pixels from Nuke
# ---------------------------------------------------------------------------
def render_frame(node, which, frame, path):
    """Input `which` (0 Ref, 1 LightOff) at frame -> uncompressed float EXR -> gm.Image."""
    src = node.input(which)
    if src is None:
        raise SearchError('The %s input is not connected.' % ('Ref' if which == 0 else 'LightOff'))
    with node:
        inp = nuke.toNode('Ref' if which == 0 else 'LightOff')
        w = nuke.nodes.Write(inputs=[inp])
        try:
            w['file'].setValue(path.replace('\\', '/'))
            w['file_type'].setValue('exr')
            w['datatype'].setValue('32 bit float')
            w['compression'].setValue('none')
            w['channels'].setValue('rgb')
            if 'raw' in w.knobs():
                w['raw'].setValue(True)
            if 'metadata' in w.knobs():
                try:
                    w['metadata'].setValue('no metadata')
                except Exception:
                    pass
            if 'create_directories' in w.knobs():
                w['create_directories'].setValue(True)
            proxy = nuke.root()['proxy']
            was = proxy.value()
            if was:
                proxy.setValue(False)      # measure full-size pixels
            try:
                nuke.execute(w, frame, frame)
            finally:
                if was:
                    proxy.setValue(True)
        finally:
            nuke.delete(w)
    try:
        return gm.read_exr(path)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


class _Progress:
    def __init__(self, title):
        self.t = None
        try:
            if nuke.GUI:
                self.t = nuke.ProgressTask(title)
        except Exception:
            self.t = None

    def set(self, frac, msg):
        if self.t is not None:
            self.t.setProgress(int(100 * frac))
            self.t.setMessage(msg)
            if self.t.isCancelled():
                raise SearchError('Cancelled.')
        else:
            print('[lens search] %3d%% %s' % (100 * frac, msg))

    def done(self):
        self.t = None


def load_frames(node, frames, progress=None):
    """{frame: (light-on minus light-off image, light (x, y, n) in pixels)}."""
    offs = off_frame_for(node, frames)
    area = picture_area(node)
    tmp = os.path.join(node_dir(node), 'pixels')
    os.makedirs(tmp, exist_ok=True)
    out = {}
    off_cache = {}
    for i, f in enumerate(frames):
        if progress:
            progress.set(0.5 * i / len(frames), 'Reading frame %d' % f)
        on = render_frame(node, 0, f, os.path.join(tmp, 'on_%d.exr' % f))
        off = None
        if offs[f] is not None:
            if offs[f] not in off_cache:   # one light-off frame is often shared
                off_cache[offs[f]] = render_frame(node, 1, offs[f], os.path.join(tmp, 'off_%d.exr' % offs[f]))
            off = off_cache[offs[f]]
        L = gm.find_light(on, area=area, off=off)
        if L is None:
            raise SearchError('No light found on frame %d (the frame is black).' % f)
        out[f] = (on.minus(off), L)
    return out


def detect_letterbox(node):
    frames = ref_frames(node)
    img = render_frame(node, 0, frames[0], os.path.join(node_dir(node), 'pixels', 'lb.exr'))
    H = img.h
    x0, y0, x1, y1 = gm.detect_picture_area(img)
    node['picture_area'].setValue([x0, H - y1 - 1, x1 + 1, H - y0])


# ---------------------------------------------------------------------------
# Detect and measure
# ---------------------------------------------------------------------------
def detect(node):
    try:
        _detect(node)
    except SearchError as e:
        nuke.message(str(e))


def _detect(node):
    frames = ref_frames(node)
    area = picture_area(node)
    offs = off_frame_for(node, frames)
    prog = _Progress('Lens Search: detecting ghosts')
    try:
        imgs = load_frames(node, frames, prog)
        found = []
        for i, f in enumerate(frames):
            prog.set(0.5 + 0.4 * i / len(frames), 'Finding ghosts on frame %d' % f)
            diff, L = imgs[f]
            cands = gm.find_ghosts(diff, L[:2], area, sensitivity=node['sensitivity'].value())
            found.append({'frame': f, 'light': gm.to_frame(area, L[0], L[1]), 'light_px': L, 'cands': cands,
                          'reliable': offs[f] is not None})
        tracks = gm.match_frames(found, max_tracks=len(SLOTS))
        if any(fd['reliable'] for fd in found):
            gm.predict_missing(tracks, found, area)
        n_pred = sum(1 for t in tracks for c in t['members'].values() if c.get('predicted'))
        undo = nuke.Undo()
        undo.begin('Detect Ghosts')
        try:
            for s in SLOTS:
                node['ghost_' + s].clearAnimated()
                node['ghost_' + s].setValue([0, 0, 0, 0])
                node['frames_' + s].setValue('')
                node['shape_' + s].setValue(0)
            for t, s in zip(tracks, SLOTS):
                fr = []
                for fi, c in sorted(t['members'].items()):
                    set_box(node, s, found[fi]['frame'], c['box'])
                    fr.append(found[fi]['frame'])
                node['frames_' + s].setValue(' '.join(str(v) for v in fr))
        finally:
            undo.end()
        refresh_slots(node)
        prog.set(0.9, 'Measuring')
        _measure(node, imgs, prog)
    finally:
        prog.done()
    n = len(tracks)
    msg = 'Found %d ghost%s on %d frames.' % (n, '' if n == 1 else 's', len(frames))
    if n_pred:
        msg += ('  %d box%s placed where the ghost should be (no light-off frame to find it on): check those '
                'first.' % (n_pred, '' if n_pred == 1 else 'es'))
    if not any(offs.values()):
        msg += ('  Without a light-off frame the set\'s own lights look like ghosts too: connect LightOff '
                'if you have one.')
    if not n:
        msg += '  Try a higher Sensitivity, or add ghosts by hand (Add Ghost).'
    _debug(msg)
    if nuke.GUI:
        nuke.message(msg + '\n\nCheck the boxes in the Viewer on each frame; move, add or remove ghosts as needed.')


def measure(node):
    try:
        prog = _Progress('Lens Search: measuring')
        try:
            _measure(node, None, prog)
        finally:
            prog.done()
    except SearchError as e:
        nuke.message(str(e))


def _measure(node, imgs, prog):
    """Measure every ghost box; writes measured.json / spec.json in the node's
    folder and the overlay.  Returns (measured, spec, problems)."""
    frames = ref_frames(node)
    area = picture_area(node)
    if imgs is None:
        imgs = load_frames(node, frames, prog)
    offs = off_frame_for(node, frames)
    measured, problems = [], []
    shapes = {s: SHAPES[int(node['shape_' + s].getValue())] for s in SLOTS}
    for i, f in enumerate(frames):
        if prog:
            prog.set(0.5 + 0.5 * i / len(frames), 'Measuring frame %d' % f)
        diff, L = imgs[f]
        rec = {'on': f, 'off': offs[f], 'light_px': [L[0], L[1]], 'light_sat_px': L[2],
               'light': list(gm.to_frame(area, L[0], L[1])), 'ghosts': {}}
        for s in SLOTS:
            pos_only = set()
            if f not in ghost_frames(node, s, pos_only):
                continue
            box = box_at(node, s, f)
            m = gm.measure_ghost(diff, box, area, shapes[s], position_only=f in pos_only)
            if m is None:
                problems.append('ghost %s on frame %d: nothing measurable in the box' % (s, f))
                continue
            rec['ghosts'][s] = m
        measured.append(rec)
    nobs = sum(len(r['ghosts']) for r in measured)
    if not nobs:
        raise SearchError('No ghosts to measure: Detect Ghosts, or Add Ghost and draw a box.')
    W = area[2] - area[0] + 1
    Hh = area[3] - area[1] + 1
    stops = stops_for(node, frames)
    spec = {'active': area, 'aspect': W / float(Hh),
            'lenses': {REF_KEY: {'fov': node['fov'].value(), 'frames': frames}},
            'frames': [{'on': f, 'off': offs[f], 'stop': stops[f],
                        'shape': {s: shapes[s] for s in SLOTS if shapes[s] == 'oval'}} for f in frames]}
    d = node_dir(node)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, 'measured.json'), 'w') as fh:
        json.dump(measured, fh, indent=1)
    with open(os.path.join(d, 'spec.json'), 'w') as fh:
        json.dump(spec, fh, indent=1)
    _store(node, 'measured', {'frames': [{'on': r['on'], 'light_px': r['light_px'],
                                                      'ghosts': {s: {'px': g['px'], 'sx_px': g['sx_px'],
                                                                     'sy_px': g['sy_px'], 'box': g['box']}
                                                                 for s, g in r['ghosts'].items()}}
                                                     for r in measured], 'area': area})
    draw_overlay(node)
    if problems:
        nuke.warning('Lens Search: ' + '; '.join(problems))
    return measured, spec, problems


# ---------------------------------------------------------------------------
# Overlay
# ---------------------------------------------------------------------------
def draw_overlay(node):
    """overlay_####.png per reference frame: light (red), measured ghosts
    (yellow, 2-sigma ellipse), boxes (grey) and, after a search, the lens's
    ghosts (cyan, dashed) and bright extra ghosts (magenta)."""
    meas = _load(node, 'measured')
    if not meas.get('frames'):
        return
    res = results(node).get('result') or {}
    src = node.input(0)
    fmt = src.format() if src is not None else node.format()
    W, H = fmt.width(), fmt.height()
    area = meas['area']
    aw = area[2] - area[0] + 1
    # A new folder each time: the Overlay Read holds the previous files open
    # (Windows won't delete or overwrite them); older folders go when they can.
    top = os.path.join(node_dir(node), 'overlay')
    os.makedirs(top, exist_ok=True)
    d = os.path.join(top, 'v%s' % datetime.datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    os.makedirs(d)
    for old in os.listdir(top):
        if old != os.path.basename(d):
            shutil.rmtree(os.path.join(top, old), ignore_errors=True)
    t = max(2, int(round(W / 960.0)))
    sc = max(2, int(round(W / 640.0)))
    for fr in meas['frames']:
        c = gm.Canvas(W, H)
        lx, ly = fr['light_px']
        c.cross(lx, ly, 6 * t, C_LIGHT, t)
        for s, g in sorted(fr['ghosts'].items()):
            b = g['box']
            c.rect(b[0], b[1], b[2], b[3], C_BOX, 1)
            c.ellipse(g['px'][0], g['px'][1], 2 * g['sx_px'], 2 * g['sy_px'], C_REF, t)
            c.text(b[0] + 3 * t, b[1] + 3 * t, s, C_REF, sc)
        for o in res.get('observations', []):
            if o['frame'] != fr['on'] or not o.get('lens'):
                continue
            ln = o['lens']
            x, y = gm.from_frame(area, ln['pos'][0], ln['pos'][1])
            sx = ln['size'] * math.sqrt(ln['aspect']) * aw
            sy = ln['size'] / math.sqrt(ln['aspect']) * aw
            c.ellipse(x, y, 2 * sx, 2 * sy, C_LENS if o['ok'] else C_EXTRA, t, dashed=True)
        for e in res.get('extras', []):
            if e['frame'] != fr['on'] or not e.get('bright') or not e.get('pos'):
                continue
            x, y = gm.from_frame(area, e['pos'][0], e['pos'][1])
            for dd in range(-8 * t, 8 * t + 1):
                c.dot(x + dd, y + dd, C_EXTRA, t)
                c.dot(x + dd, y - dd, C_EXTRA, t)
        c.save(os.path.join(d, 'overlay_%04d.png' % fr['on']))
    with node:
        rd = nuke.toNode('Overlay')
        frames = [fr['on'] for fr in meas['frames']]
        rd['file'].fromUserText(os.path.join(d, 'overlay_####.png').replace('\\', '/') +
                                ' %d-%d' % (min(frames), max(frames)))
        for kn, v in (('on_error', 'black'), ('before', 'black'), ('after', 'black'), ('premultiplied', True)):
            if kn in rd.knobs():
                try:
                    rd[kn].setValue(v)
                except Exception:
                    pass
        if 'reload' in rd.knobs():
            try:
                rd['reload'].execute()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# The background search
# ---------------------------------------------------------------------------
STAGE_NAMES = {'setup': 'One-time setup', 'estimate': 'Estimate', 'library': 'Library',
               'shortlist': 'Shortlist', 'refine': 'Refine', 'final': 'Final check'}


class Job:
    """One search.py run.  Threads read its output; the state is polled
    from the main thread (Qt timer in the GUI, a loop in nuke -t)."""

    def __init__(self, node_id, run_dir, mode, cmd, env):
        self.node_id, self.run_dir, self.mode = node_id, run_dir, mode
        self.cmd, self.env = cmd, env
        self.frac, self.stage, self.label = 0.0, 'start', 'Starting'
        self.started = time.time()
        self.finished = None
        self.status = 'running'          # running, done, failed, cancelled
        self.message = ''
        self.result = None
        self.log_tail = []
        self.lock = threading.Lock()
        self.proc = None
        self.handled = False

    def start(self):
        kw = {}
        if os.name == 'nt':
            kw['creationflags'] = 0x08000000 | 0x00000200   # no console window, own process group
        else:
            kw['start_new_session'] = True
        self.log_file = open(os.path.join(self.run_dir, 'search.log'), 'w')
        self.log_file.write('%s\n%s\n\n' % (datetime.datetime.now().isoformat(), ' '.join(self.cmd)))
        self.proc = subprocess.Popen(self.cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     env=self.env, cwd=self.run_dir, universal_newlines=True, bufsize=1, **kw)
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        threading.Thread(target=self._wait, daemon=True).start()

    def _read_out(self):
        for line in self.proc.stdout:
            if line.startswith('@progress '):
                try:
                    p = json.loads(line[10:])
                except ValueError:
                    continue
                with self.lock:
                    self.frac = max(self.frac, float(p.get('frac', 0)))
                    self.stage = p.get('stage', self.stage)
                    self.label = p.get('label') or STAGE_NAMES.get(self.stage, self.stage)
                    if self.stage == 'setup':
                        self.frac = float(p.get('stage_frac', 0))
            else:
                self._log(line)

    def _read_err(self):
        for line in self.proc.stderr:
            self._log(line)

    def _log(self, line):
        with self.lock:
            try:
                self.log_file.write(line)
                self.log_file.flush()
            except Exception:
                pass
            if line.strip():
                self.log_tail = (self.log_tail + [line.rstrip()])[-40:]

    def _wait(self):
        rc = self.proc.wait()
        time.sleep(0.2)     # let the readers finish
        res = None
        try:
            with open(os.path.join(self.run_dir, 'result.json')) as f:
                res = json.load(f)
        except Exception:
            res = None
        with self.lock:
            if self.status == 'cancelled':
                pass
            elif res and res.get('status') in ('pass', 'fail'):
                self.status, self.result = 'done', res
            else:
                self.status = 'failed'
                self.message = (res or {}).get('message') or 'the search stopped (exit code %s)' % rc
            self.finished = time.time()
            try:
                self.log_file.write('\nexit code %s, %s\n' % (rc, self.status))
                self.log_file.close()
            except Exception:
                pass

    def cancel(self):
        with self.lock:
            if self.status != 'running':
                return
            self.status = 'cancelled'
        p = self.proc
        try:
            if os.name == 'nt':
                subprocess.call(['taskkill', '/F', '/T', '/PID', str(p.pid)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
            else:
                os.killpg(p.pid, signal.SIGTERM)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass

    def elapsed(self):
        return (self.finished or time.time()) - self.started


_jobs = {}          # node id -> Job
_widgets = []       # open SearchWidget / ResultsWidget instances
_timer = [None]


def job_for(node):
    return _jobs.get(node[TAG].value())


def _find_node(node_id):
    for n in nuke.allNodes(recurseGroups=True):
        if is_lens_search(n) and n[TAG].value() == node_id:
            return n
    return None


def run_search(node, mode=None, wait=None):
    """Measure the boxes and start search.py.  In the GUI it runs in the
    background (wait=False); in nuke -t it waits.  Returns the Job."""
    j = job_for(node)
    if j and j.status == 'running':
        raise SearchError('A search is already running for this node.')
    mode = mode or MODES[int(node['mode'].getValue())]
    if node['fov'].value() <= 0:
        raise SearchError('Set the lens: FOV H is 0 (set Focal Length and Sensor Width).')
    script = os.path.join(lens_match_dir(), 'search.py')
    probe = probe_path()
    py = python_exe()
    prog = _Progress('Lens Search: measuring')
    try:
        _measure(node, None, prog)
    finally:
        prog.done()
    nd = node_dir(node)
    run_dir = os.path.join(nd, 'run_%s_%s' % (datetime.datetime.now().strftime('%Y%m%d_%H%M%S'), mode))
    os.makedirs(run_dir, exist_ok=True)
    for fn in ('measured.json', 'spec.json'):
        shutil.copyfile(os.path.join(nd, fn), os.path.join(run_dir, fn))
    cmd = [py, script, os.path.join(run_dir, 'measured.json'), os.path.join(run_dir, 'spec.json'), REF_KEY,
           '-o', os.path.join(run_dir, 'result.lens'), '--mode', mode,
           '--squeeze', '%g' % node['squeeze'].value(), '--focal', '%g' % node['focal'].value(),
           '--progress', '--json', os.path.join(run_dir, 'result.json')]
    env = dict(os.environ)
    env['FLARESIM_GHOST_PROBE'] = probe
    env['PYTHONUNBUFFERED'] = '1'
    job = Job(node[TAG].value(), run_dir, mode, cmd, env)
    _jobs[job.node_id] = job
    _debug('search: %s', ' '.join(cmd))
    job.start()
    if wait is None:
        wait = not nuke.GUI
    if wait:
        last = None
        while True:
            with job.lock:
                st, fr, lb = job.status, job.frac, job.label
            if (lb, int(fr * 20)) != last:
                print('[lens search] %3d%% %s' % (100 * fr, lb))
                last = (lb, int(fr * 20))
            if st != 'running' or job.finished:
                if job.finished:
                    break
            time.sleep(0.2)
        _finish(job, node)
    else:
        _ensure_timer()
    return job


def _ensure_timer():
    if QtCore is None or _timer[0] is not None:
        return
    t = QtCore.QTimer()
    t.setInterval(200)
    t.timeout.connect(_tick)
    t.start()
    _timer[0] = t


def _tick():
    for j in list(_jobs.values()):
        if j.finished and not j.handled:
            node = _find_node(j.node_id)
            if node is not None:
                try:
                    _finish(j, node)
                except Exception as e:
                    _error('finishing a search: %s', e)
            j.handled = True
    for w in list(_widgets):
        try:
            w.refresh()
        except (RuntimeError, ValueError):   # widget deleted with its panel, or its node deleted
            _widgets.remove(w)
    if not any(j.status == 'running' for j in _jobs.values()) and not _widgets and _timer[0] is not None:
        _timer[0].stop()
        _timer[0] = None


def _finish(job, node):
    """A finished search's result goes into the node (kept with the script)."""
    job.handled = True
    if job.status == 'done':
        r = job.result
        n_ok, n = r.get('n_pass', 0), r.get('n_obs', 0)
        short = '%s %d/%d' % ('PASS' if r['status'] == 'pass' else 'close', n_ok, n)
        _store(node, 'results', {'run_dir': job.run_dir, 'mode': job.mode,
                                 'finished': datetime.datetime.now().isoformat(timespec='seconds'), 'result': r})
        node['run_dir'].setValue(job.run_dir)
        node['result_short'].setValue(short)
        draw_overlay(node)
    elif job.status == 'failed':
        _error('search failed on %s: %s (log: %s)', _host(), job.message, os.path.join(job.run_dir, 'search.log'))


def _store(node, knob, data):
    """JSON kept in a hidden knob, base64 so the .nk never has to quote it."""
    node[knob].setValue(base64.b64encode(zlib.compress(json.dumps(data).encode('utf-8'))).decode('ascii'))


def _load(node, knob):
    v = node[knob].value() if knob in node.knobs() else ''
    if not v:
        return {}
    try:
        return json.loads(zlib.decompress(base64.b64decode(v)).decode('utf-8'))
    except Exception:
        return {}


def results(node):
    return _load(node, 'results')


# ---------------------------------------------------------------------------
# Using the result
# ---------------------------------------------------------------------------
def result_file(node, stop=None):
    r = results(node).get('result') or {}
    files = r.get('files') or []
    if not files:
        raise SearchError('No search result yet.')
    if stop is not None:
        for f in files:
            if f.get('stop') is not None and abs(f['stop'] - stop) < 1e-6:
                return f['path']
    return files[0]['path']


def _lens_name(node, src):
    r = results(node).get('result') or {}
    stem = os.path.splitext(os.path.basename(src))[0]
    stop = stem.rsplit('_T', 1)[1] if '_T' in stem else ''
    base = 'LensSearch_%s_%s' % (_safe(node.name()), _safe(r.get('start', 'lens'))[:40])
    return base + ('_T%s' % stop if stop else '')


def save_lens(node, stop=None, path=None):
    """Copy the result to path (default ~/.nuke/FlareSim/lenses/<name>.lens).
    Returns the path."""
    src = result_file(node, stop)
    if not os.path.isfile(src):
        raise SearchError('The result file is gone: %s' % src)
    if path is None:
        os.makedirs(LENS_DIR, exist_ok=True)
        name = _lens_name(node, src)
        path = os.path.join(LENS_DIR, name + '.lens')
        k = 2
        while os.path.exists(path) and open(path, 'rb').read() != open(src, 'rb').read():
            path = os.path.join(LENS_DIR, '%s_%d.lens' % (name, k))
            k += 1
    if not path.lower().endswith('.lens'):
        path += '.lens'
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    shutil.copyfile(src, path)
    return path.replace('\\', '/')


def apply_to_flaresim(node, stop=None):
    """Save the lens and put it on the linked FlareSim+ node (one undo step).
    Returns a message."""
    target = linked_flaresim(node)
    if target is None:
        raise SearchError('Link a FlareSim+ node first (FlareSim+ Node, Use Selected).')
    path = save_lens(node, stop)
    r = results(node).get('result') or {}
    undo = nuke.Undo()
    undo.begin('Apply Lens Search result')
    msg = 'Lens set on %s: %s' % (target.name(), os.path.basename(path))
    try:
        target['lens_file'].setValue(path)
        if node['apply_fov'].value() and 'fov_h' in target.knobs():
            fov = node['fov'].value()
            if 'fov_use_sensor' in target.knobs():
                target['fov_use_sensor'].setValue(False)
            target['fov_h'].setValue(fov)
            if 'fov_auto_v' in target.knobs():
                target['fov_auto_v'].setValue(True)
            msg += ', FOV H %.2f' % fov
    finally:
        undo.end()
    if r.get('status') != 'pass':
        msg += '  (the closest lens found; not every ghost matches)'
    return msg


# ---------------------------------------------------------------------------
# Panel widgets (PyCustom_Knob)
# ---------------------------------------------------------------------------
def _this_node():
    try:
        n = nuke.thisNode()
        if is_lens_search(n):
            return n
    except Exception:
        pass
    try:
        return nuke.thisKnob().node()
    except Exception:
        return None


class _KnobBase(object):
    widget_class = None

    def __init__(self):
        self.node = _this_node()
        self.widget = None

    def makeUI(self):
        if self.node is None:
            self.node = _this_node()
        self.widget = self.widget_class(self.node)
        _widgets.append(self.widget)
        _ensure_timer()
        return self.widget

    def updateValue(self):
        if self.widget is not None:
            try:
                self.widget.refresh()
            except RuntimeError:
                pass


if QtWidgets is not None:
    class SearchWidget(QtWidgets.QWidget):
        """Run / Cancel, progress bar and status line."""

        def __init__(self, node):
            super(SearchWidget, self).__init__()
            self.node = node
            lay = QtWidgets.QVBoxLayout(self)
            lay.setContentsMargins(0, 4, 0, 4)
            row = QtWidgets.QHBoxLayout()
            self.run = QtWidgets.QPushButton('Run Search')
            self.run.setToolTip('Measure the ghost boxes and search the lens library in the background.')
            self.run.clicked.connect(self._run)
            self.cancel = QtWidgets.QPushButton('Cancel')
            self.cancel.clicked.connect(self._cancel)
            self.log = QtWidgets.QPushButton('Log')
            self.log.setToolTip('Open the search log')
            self.log.clicked.connect(self._open_log)
            row.addWidget(self.run)
            row.addWidget(self.cancel)
            row.addWidget(self.log)
            row.addStretch(1)
            lay.addLayout(row)
            self.bar = QtWidgets.QProgressBar()
            self.bar.setRange(0, 1000)
            self.bar.setTextVisible(False)
            self.bar.setFixedHeight(10)
            lay.addWidget(self.bar)
            self.status = QtWidgets.QLabel('')
            self.status.setWordWrap(True)
            lay.addWidget(self.status)
            self.refresh()

        def _run(self):
            try:
                run_search(self.node, wait=False)
            except SearchError as e:
                nuke.message(str(e))
            except Exception as e:
                _error('starting the search: %s', e)
                nuke.message('The search could not start on %s:\n%s' % (_host(), e))
            self.refresh()

        def _cancel(self):
            j = job_for(self.node)
            if j:
                j.cancel()
            self.refresh()

        def _open_log(self):
            j = job_for(self.node)
            d = j.run_dir if j else results(self.node).get('run_dir')
            if d and os.path.isfile(os.path.join(d, 'search.log')):
                QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(os.path.join(d, 'search.log')))

        def refresh(self):
            j = job_for(self.node)
            running = bool(j and j.status == 'running')
            self.run.setEnabled(not running)
            self.cancel.setEnabled(running)
            self.log.setEnabled(bool(j) or bool(results(self.node).get('run_dir')))
            if j is None:
                r = results(self.node)
                res = r.get('result') or {}
                self.bar.setValue(1000 if res else 0)
                self.status.setText(_summary(res, r.get('mode')) + ('  (see the Results tab)' if res else '')
                                    if res else 'Detect the ghosts (or add them), then Run Search.')
                return
            with j.lock:
                frac, label, st, msg = j.frac, j.label, j.status, j.message
            self.bar.setValue(int(1000 * frac))
            el = j.elapsed()
            if st == 'running':
                txt = '%s  %d%%  %d:%02d' % (label, 100 * frac, el // 60, el % 60)
                if j.mode == 'full':
                    txt += '  (full search: 10-20 min)'
                self.status.setText(txt)
            elif st == 'done':
                self.status.setText(_summary(j.result, j.mode) + '  in %d:%02d (see the Results tab)' % (el // 60, el % 60))
            elif st == 'cancelled':
                self.status.setText('Cancelled.')
            else:
                self.status.setText('<span style="color:#e66">Search failed on %s: %s</span>' % (_host(), msg))

    class ResultsWidget(QtWidgets.QWidget):
        """Verdict, per-observation table, runner-ups, Apply / Save."""

        COLS = ['Ghost', 'Frame', 'Lens ghost', 'Position', 'Size', 'Aspect', 'Brightness', '']

        def __init__(self, node):
            super(ResultsWidget, self).__init__()
            self.node = node
            self._shown = None
            lay = QtWidgets.QVBoxLayout(self)
            lay.setContentsMargins(0, 4, 0, 4)
            self.verdict = QtWidgets.QLabel('')
            self.verdict.setWordWrap(True)
            self.verdict.setTextFormat(QtCore.Qt.RichText)
            lay.addWidget(self.verdict)
            self.table = QtWidgets.QTableWidget(0, len(self.COLS))
            self.table.setHorizontalHeaderLabels(self.COLS)
            self.table.verticalHeader().setVisible(False)
            self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
            self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
            self.table.itemDoubleClicked.connect(self._goto_frame)
            self.table.setMinimumHeight(160)
            self.table.setToolTip('Each reference ghost on each frame and the lens ghost matched to it.  '
                                  'A pass needs position within 3% of picture width, size within 25%, aspect '
                                  'within 20%.  Double-click to go to the frame.')
            lay.addWidget(self.table)
            self.extra = QtWidgets.QLabel('')
            self.extra.setWordWrap(True)
            lay.addWidget(self.extra)
            row = QtWidgets.QHBoxLayout()
            row.addWidget(QtWidgets.QLabel('Stop'))
            self.stop = QtWidgets.QComboBox()
            self.stop.setToolTip('The result has one lens file per T-stop of the reference.')
            row.addWidget(self.stop)
            self.apply = QtWidgets.QPushButton('Apply to FlareSim+')
            self.apply.setToolTip('Save the lens to ~/.nuke/FlareSim/lenses and set it on the linked FlareSim+ '
                                  'node (Ctrl+Z undoes it).')
            self.apply.clicked.connect(self._apply)
            self.save = QtWidgets.QPushButton('Save Lens...')
            self.save.setToolTip('Save the .lens somewhere else, e.g. a shared lens folder the render farm can see '
                                 '(FLARESIM_LENS_PATH).')
            self.save.clicked.connect(self._save)
            self.folder = QtWidgets.QPushButton('Show Files')
            self.folder.clicked.connect(self._folder)
            self.full = QtWidgets.QPushButton('Run Full Search')
            self.full.setToolTip('The original 10-20 minute search: every lens in more detail, the best 4 refined.')
            self.full.clicked.connect(self._full)
            for b in (self.apply, self.save, self.folder, self.full):
                row.addWidget(b)
            row.addStretch(1)
            lay.addLayout(row)
            self.details = QtWidgets.QPlainTextEdit()
            self.details.setReadOnly(True)
            self.details.setMaximumHeight(130)
            self.details.setToolTip('The lens: start lens, front attachment, bends; and the runner-up starts.')
            lay.addWidget(self.details)
            self.refresh()

        def _stop(self):
            v = self.stop.currentData()
            return v if v is not None else None

        def refresh(self):
            r = results(self.node)
            key = (r.get('finished'), r.get('run_dir'))
            if key == self._shown:
                j = job_for(self.node)
                self.full.setEnabled(not (j and j.status == 'running'))
                return
            self._shown = key
            res = r.get('result') or {}
            has = bool(res)
            for b in (self.apply, self.save, self.folder, self.stop):
                b.setEnabled(has)
            self.full.setVisible(has and r.get('mode') == 'quick' and res.get('status') != 'pass')
            if not has:
                self.verdict.setText('No result yet: run a search on the Lens Search tab.')
                self.table.setRowCount(0)
                self.extra.setText('')
                self.details.setPlainText('')
                return
            col = '#6c6' if res['status'] == 'pass' else '#e8b34a'
            self.verdict.setText('<b style="color:%s">%s</b><br>%s' % (
                col, _summary(res, r.get('mode')), 'Lens: %s (from %s), %s search, %s' % (
                    os.path.basename((res.get('files') or [{}])[0].get('path', '')), res.get('start', ''),
                    r.get('mode', ''), r.get('finished', ''))))
            obs = res.get('observations', [])
            self.table.setRowCount(len(obs))
            for i, o in enumerate(obs):
                vals = [o['label'], str(o['frame']), o.get('pair') or '-',
                        '%.1f%%' % (100 * o['pos_err']) if o.get('pos_err') is not None else 'no ghost',
                        '%.2fx' % o['size_ratio'] if o.get('size_ratio') else '-',
                        '%.2fx' % o['aspect_ratio'] if o.get('aspect_ratio') else '-',
                        '1/%.0f' % (1.0 / max(o['rel_vis'], 1e-9)) if o.get('rel_vis') else '-',
                        'pass' if o['ok'] else 'fail']
                for c, v in enumerate(vals):
                    it = QtWidgets.QTableWidgetItem(v)
                    if c == 7:
                        it.setForeground(QtGui.QColor('#6c6' if o['ok'] else '#e66'))
                    it.setData(QtCore.Qt.UserRole, o['frame'])
                    self.table.setItem(i, c, it)
            self.table.resizeColumnsToContents()
            ex = [e for e in res.get('extras', []) if e.get('bright')]
            self.extra.setText(('Bright extra ghosts the reference doesn\'t have: ' + ', '.join(
                'frame %d %s (%.0fx)' % (e['frame'], e['pair'], e['brighter']) for e in ex[:6])) if ex else
                'No bright extra ghosts.')
            self.stop.clear()
            for f in res.get('files', []):
                self.stop.addItem('T%g' % f['stop'] if f.get('stop') else os.path.basename(f['path']), f.get('stop'))
            seen, ru = set(), []
            for u in res.get('runner_ups', []):
                if u['lens'] not in seen:
                    seen.add(u['lens'])
                    ru.append(u)
            self.details.setPlainText(res.get('description', '') + '\n\nBest starts (lower score is closer): ' +
                                      ', '.join('%s (%.2f)' % (u['lens'], u['score']) for u in ru[:6]))

        def _goto_frame(self, item):
            f = item.data(QtCore.Qt.UserRole)
            if f is not None:
                nuke.frame(int(f))

        def _apply(self):
            try:
                msg = apply_to_flaresim(self.node, self._stop())
                nuke.message(msg)
            except SearchError as e:
                nuke.message(str(e))

        def _save(self):
            try:
                src = result_file(self.node, self._stop())
            except SearchError as e:
                nuke.message(str(e))
                return
            os.makedirs(LENS_DIR, exist_ok=True)
            default = os.path.join(LENS_DIR, _lens_name(self.node, src) + '.lens').replace('\\', '/')
            p = nuke.getFilename('Save Lens', '*.lens', default=default, type='save')
            if p:
                try:
                    nuke.message('Saved %s' % save_lens(self.node, self._stop(), p))
                except (SearchError, OSError) as e:
                    nuke.message(str(e))

        def _folder(self):
            d = results(self.node).get('run_dir')
            if d and os.path.isdir(d):
                QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(d))

        def _full(self):
            try:
                run_search(self.node, mode='full', wait=False)
            except SearchError as e:
                nuke.message(str(e))

    class SearchKnob(_KnobBase):
        widget_class = SearchWidget

    class ResultsKnob(_KnobBase):
        widget_class = ResultsWidget
else:
    class SearchKnob(object):
        def makeUI(self):
            return None

        def updateValue(self):
            pass

    ResultsKnob = SearchKnob


def _summary(res, mode=None):
    if not res:
        return ''
    n_ok, n, ex = res.get('n_pass', 0), res.get('n_obs', 0), res.get('bright_extras', 0)
    if res.get('status') == 'pass':
        head = 'PASS: every ghost matches (%d/%d observations, no bright extra ghosts)' % (n_ok, n)
    else:
        head = 'Closest lens: %d/%d observations match, %d bright extra ghost%s' % (n_ok, n, ex, '' if ex == 1 else 's')
        if mode == 'quick':
            head += '; try Run Full Search'
    return head
