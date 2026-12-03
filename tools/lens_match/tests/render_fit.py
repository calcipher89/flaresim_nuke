"""Render a look with the FlareSimPlus node at reference frames (lens-from-flare fit_look).

Usage (Windows):  "C:\\Program Files\\Nuke15.1v3\\Nuke15.1.exe" -t render_fit.py FRAMES.json LOOK.json TAG
FRAMES.json: {"fov": 54.8, "refs": "..\\..\\hawk_refs", "pic_top": 140,
              "lens": "FujiAPL50_c0_T{stop}.lens",
              "frames": [[47, 50, [956.9, 389.0], 2.8], ...]}   (frame, light-off frame or null,
              light px in the PNG (y down), stop)
Writes TAG\\c0_<frame>.exr (1920x800, rgba + flare/haze/starburst layers), TAG\\TAG_log.txt and
hawk_TAG_compare.nk.  Per-shot knobs: the look's "_per_frame" dict (and "_dirt_image").
"""
import os, sys, time, traceback
import json
import nuke

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, sys.argv[1]), encoding='utf-8'))
LOOKF = sys.argv[2]
TAG = sys.argv[3]
OUT = os.path.join(HERE, TAG)
REFS = os.path.normpath(os.path.join(HERE, CFG.get('refs', os.path.join('..', '..', 'hawk_refs'))))
for d in (os.path.join(os.path.expanduser('~'), '.nuke', 'plugins', 'FlareSim'),
          os.path.join(os.path.expanduser('~'), '.nuke', 'FlareSim')):
    if os.path.isdir(d) and d not in sys.path:
        sys.path.insert(0, d)
import FlareSimPlus_Looks as Looks  # noqa: E402
os.makedirs(OUT, exist_ok=True)
log_fh = open(os.path.join(OUT, TAG + '_log.txt'), 'w', encoding='utf-8')
def log(m=''):
    print(m); log_fh.write(m + '\n'); log_fh.flush()

FOV = CFG['fov']
FRAMES = [(f[0], f[1], tuple(f[2]), f[3]) for f in CFG['frames']]
LENSES = ['lens']
PIC_TOP = CFG.get('pic_top', 140)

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
            lens_path = os.path.join(HERE, CFG['lens'].format(stop='%g' % stop)).replace('\\', '/')
            key = 'c0_%d' % on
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
