"""Stage 4 of the lens-from-flare matcher: render the stage 3 APL 50 lenses in Nuke
with the STOCK engine (no look, no ghost overrides, white light) at each reference
frame's light position, field of view and stop, and save a compare script.

Usage (Windows):  "C:\\Program Files\\Nuke15.1v3\\Nuke15.1.exe" -t render_s4.py
Reads  ..\\..\\hawk_refs\\hawk_lenses_v001_####.png  (only for the compare script)
Writes s4\\<lens>_<frame>.exr (1920x800, rgba + flare/haze/starburst layers),
       s4\\s4_log.txt, hawk_s4_compare.nk
"""
import os, sys, time, traceback
import nuke

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 's4')
REFS = os.path.normpath(os.path.join(HERE, '..', '..', 'hawk_refs'))
os.makedirs(OUT, exist_ok=True)
log_fh = open(os.path.join(OUT, 's4_log.txt'), 'w', encoding='utf-8')
def log(m=''):
    print(m); log_fh.write(m + '\n'); log_fh.flush()

FOV = 54.8
# frame, light-off frame, light px in the 1920x1080 PNG (y down), stop
FRAMES = [(47, 50, (956.9, 389.0), 2.8), (58, 60, (1009.4, 437.4), 4),
          (45, None, (1319.7, 591.8), 2.2), (70, None, (1266.0, 604.0), 4)]
LENSES = ['APL50_Nikon_52mm_F1_4__c', 'APL50_Fujifilm_45mm_F4__']
PIC_TOP = 140   # picture rows 140-939 of the PNG = the 1920x800 render

def set_knobs(node, pairs):
    for k, v in pairs:
        kn = node.knobs().get(k)
        if kn is None:
            log('  (no knob %s)' % k); continue
        kn.setValue(v)

def main():
    log('render_s4 %s Nuke %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), nuke.NUKE_VERSION_STRING))
    nuke.addFormat('1920 800 1.0 Hawk_2x40'); nuke.root()['format'].setValue('Hawk_2x40')
    for layer in ('flare', 'haze', 'starburst'):
        nuke.Layer(layer, ['%s.%s' % (layer, c) for c in ('red', 'green', 'blue')])
    x0 = 0
    for li, lens in enumerate(LENSES):
        for fi, (on, off, (lx, ly), stop) in enumerate(FRAMES):
            lens_path = os.path.join(HERE, '%s_T%g.lens' % (lens, stop)).replace('\\', '/')
            key = '%s_%d' % (lens.split('_')[1], on)
            log('=== %s frame %d T%g  %s' % (lens, on, stop, os.path.basename(lens_path)))
            const = nuke.nodes.Constant(format='Hawk_2x40', color=0)
            node = nuke.nodes.FlareSimPlus(name='Flare_' + key, inputs=[const])
            nuke_xy = [lx, (PIC_TOP + 800) - ly]     # Nuke y is up from the bottom of the 1920x800 picture
            set_knobs(node, [('lens_file', lens_path), ('show_advanced', True),
                             ('source_mode', 'Manual XY'), ('manual_xy', nuke_xy),
                             ('light_color', [1.0, 1.0, 1.0]), ('use_camera', False),
                             ('fov_use_sensor', False), ('fov_auto_v', True), ('fov_h', FOV),
                             ('ghost_render', 'Smooth'), ('quality', 'High'),
                             ('ghost_overrides', ''), ('output_layers', True)])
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
    nk = os.path.join(HERE, 'hawk_s4_compare.nk')
    nuke.scriptSaveAs(nk, overwrite=1)
    log('saved %s' % nk)

try:
    main()
except Exception:
    log('FATAL\n' + traceback.format_exc())
finally:
    log_fh.close()
