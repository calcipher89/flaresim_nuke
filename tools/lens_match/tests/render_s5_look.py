"""Stages 5-6 of the lens-from-flare matcher: render the Fujinon-based APL 50 lens with a
look (global knobs only, plus a colour-only ghost override) at each reference frame's
light position, field of view and stop, and save a compare script.

Usage (Windows, from the folder holding the FujiAPL50_*.lens files and the look):
  "C:\\Program Files\\Nuke15.1v3\\Nuke15.1.exe" -t render_s5_look.py [LOOK.json] [TAG] [lens1,lens2]
Reads  ..\\..\\hawk_refs\\hawk_lenses_v001_####.png  (only for the compare script)
Writes <TAG>\\<c0|c1>_<frame>.exr (1920x800, rgba + flare/haze/starburst/dirt layers),
       <TAG>\\<TAG>_log.txt, hawk_<TAG>_compare.nk
A look's optional "_per_frame" {"58": {knob: value, "_dirt_image": "x.exr"}} holds per-shot
settings (frame 58's wide veil and border flare; make the image with make_border_flare.py).
The look is looks/hawk_apl50_fujinon_starter.json.
"""
import os, sys, time, traceback
import json
import nuke

HERE = os.path.dirname(os.path.abspath(__file__))
LOOKF = sys.argv[1] if len(sys.argv) > 1 else 'look_pass1.json'
TAG = sys.argv[2] if len(sys.argv) > 2 else 'p1'
OUT = os.path.join(HERE, TAG)
REFS = os.path.normpath(os.path.join(HERE, '..', '..', 'hawk_refs'))
for d in (os.path.join(os.path.expanduser('~'), '.nuke', 'plugins', 'FlareSim'),
          os.path.join(os.path.expanduser('~'), '.nuke', 'FlareSim')):
    if os.path.isdir(d) and d not in sys.path:
        sys.path.insert(0, d)
import FlareSimPlus_Looks as Looks  # noqa: E402
os.makedirs(OUT, exist_ok=True)
log_fh = open(os.path.join(OUT, TAG + '_log.txt'), 'w', encoding='utf-8')
def log(m=''):
    print(m); log_fh.write(m + '\n'); log_fh.flush()

FOV = 54.8
# frame, light-off frame, light px in the 1920x1080 PNG (y down), stop
FRAMES = [(47, 50, (956.9, 389.0), 2.8), (58, 60, (1009.4, 437.4), 4),
          (45, None, (1319.7, 591.8), 2.2), (70, None, (1266.0, 604.0), 4)]
LENSES = [l for l in (sys.argv[3].split(',') if len(sys.argv) > 3 else ['FujiAPL50_c0', 'FujiAPL50_c1'])]
PIC_TOP = 140   # picture rows 140-939 of the PNG = the 1920x800 render

def set_knobs(node, pairs):
    for k, v in pairs:
        kn = node.knobs().get(k)
        if kn is None:
            log('  (no knob %s)' % k); continue
        kn.setValue(v)

def main():
    log('render_s6 %s %s' % (LOOKF, TAG)); log('  %s Nuke %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), nuke.NUKE_VERSION_STRING))
    nuke.addFormat('1920 800 1.0 Hawk_2x40'); nuke.root()['format'].setValue('Hawk_2x40')
    for layer in ('flare', 'haze', 'starburst', 'dirt'):
        nuke.Layer(layer, ['%s.%s' % (layer, c) for c in ('red', 'green', 'blue')])
    x0 = 0
    for li, lens in enumerate(LENSES):
        for fi, (on, off, (lx, ly), stop) in enumerate(FRAMES):
            lens_path = os.path.join(HERE, '%s_T%g.lens' % (lens, stop)).replace('\\', '/')
            key = '%s_%d' % (lens.split('_')[1], on)
            log('=== %s frame %d T%g  %s' % (lens, on, stop, os.path.basename(lens_path)))
            const = nuke.nodes.Constant(format='Hawk_2x40', color=0)
            node = nuke.nodes.FlareSimPlus(name='Flare_' + key, inputs=[const])
            look = json.load(open(os.path.join(HERE, LOOKF), encoding='utf-8'))
            look['lens'] = lens_path
            warn = Looks.apply_look(look, [node])
            if warn: log('  apply_look: %s' % warn)
            nuke_xy = [lx, (PIC_TOP + 800) - ly]     # Nuke y is up from the bottom of the 1920x800 picture
            set_knobs(node, [('lens_file', lens_path), ('show_advanced', True),
                             ('source_mode', 'Manual XY'), ('manual_xy', nuke_xy),
                             ('light_color', [1.0, 1.0, 1.0]), ('use_camera', False),
                             ('fov_use_sensor', False), ('fov_auto_v', True), ('fov_h', FOV),
                             ('ghost_render', 'Smooth'), ('quality', 'High'),
                             ('output_layers', True)])
            # Per-shot settings (e.g. frame 58's wide veil and border flare): knobs, plus an
            # optional dirt image (Read into the dirt input) for the border flare.
            pf = dict(look.get('_per_frame', {}).get(str(on), {}))
            dimg = pf.pop('_dirt_image', None)
            if pf:
                set_knobs(node, sorted(pf.items())); log('  per-shot: %s' % pf)
            if dimg:
                rd = nuke.nodes.Read(file=os.path.join(HERE, dimg).replace('\\', '/'), name='Dirt_' + key)
                node.setInput(3, rd); log('  dirt image %s' % dimg)
            log('  flare_gain %s haze %s starburst %s overrides %r' % (node['flare_gain'].value(),
                node['haze_gain'].value(), node['starburst_gain'].value(), node['ghost_overrides'].value()))
            node.setXYpos(x0 + 220 * fi, 300 + 400 * li)
            w = nuke.nodes.Write(inputs=[node])
            w['file_type'].setValue('exr'); w['channels'].setValue('all')
            w['datatype'].setValue('32 bit float'); w['compression'].setValue('Zip (1 scanline)')
            path = os.path.join(OUT, key + '.exr').replace('\\', '/')
            w['file'].setValue(path)
            nuke.clearRAMCache(); t0 = time.time()
            try:
                nuke.execute(w, 1, 1); log('  -> %s  %.1f s' % (os.path.basename(path), time.time() - t0))
            except Exception:
                log('  RENDER ERROR\n' + traceback.format_exc())
            nuke.delete(w)
            # Compare branch for the artist: reference over the flare-free plate + our flare.
            ref = nuke.nodes.Read(file=os.path.join(REFS, 'hawk_lenses_v001_%04d.png' % on).replace('\\', '/'),
                                  name='Ref_%s' % key)
            ref.setXYpos(x0 + 220 * fi, 150 + 400 * li)
            crop = nuke.nodes.Crop(inputs=[ref], name='RefPic_%s' % key)
            crop['box'].setValue([0, 1080 - PIC_TOP - 800, 1920, 1080 - PIC_TOP]); crop['reformat'].setValue(True)
            plate = crop
            if off:
                roff = nuke.nodes.Read(file=os.path.join(REFS, 'hawk_lenses_v001_%04d.png' % off).replace('\\', '/'),
                                       name='LightOff_%s' % key)
                coff = nuke.nodes.Crop(inputs=[roff]); coff['box'].setValue(crop['box'].value()); coff['reformat'].setValue(True)
                plate = coff
            comp = nuke.nodes.Merge2(inputs=[plate, node], operation='plus', name='Comp_%s' % key)
            nuke.nodes.ContactSheet(inputs=[crop, comp], width=1920, height=1600, rows=2, columns=1,
                                    name='Compare_%s' % key)
    nk = os.path.join(HERE, 'hawk_%s_compare.nk' % TAG)
    nuke.scriptSaveAs(nk, overwrite=1)
    log('saved %s' % nk)

try:
    main()
except Exception:
    log('FATAL\n' + traceback.format_exc())
finally:
    log_fh.close()
