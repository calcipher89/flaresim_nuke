"""
add_look_column.py - add the refined Hawk look to the Lens Search demo script.

    nuke -t add_look_column.py SCRIPT.nk REPO_DIR

For each KEY with a Flare_KEY node (from make_lens_search_demo.py), adds
Look_KEY: FlareSimPlus with the repo's looks/Hawk_*.json look (the hand-tuned
Hawk v7 look: Hawk lens plus overrides, streaks, haze, starburst), the same
keyed light as Flare_KEY, comped over the light-off plate (CompLook_KEY).
Compare_KEY becomes three columns: reference | refined look | Lens Search
lens on stock settings.  Saves the script in place.
"""

import json
import os
import sys

import nuke

script, repo = sys.argv[1], sys.argv[2]
sys.path.insert(0, os.path.join(repo, 'nuke'))
import FlareSimPlus_Looks as Looks  # noqa: E402

LOOKS = {'APL50': ('Hawk_APL_Style_50mm_2x', 54.8), 'VL55': ('Hawk_VLite_Style_55mm_2x', 50.4),
         'VL35': ('Hawk_VLite_Style_35mm_2x', 73.0)}

nuke.scriptOpen(script)
for key, (look_name, fov) in LOOKS.items():
    flare = nuke.toNode('Flare_' + key)
    if flare is None:
        continue
    for old in ('Look_' + key, 'CompLook_' + key):
        n = nuke.toNode(old)
        if n is not None:
            nuke.delete(n)
    look = json.load(open(os.path.join(repo, 'looks', look_name + '.json'), encoding='utf-8'))
    node = nuke.nodes.FlareSimPlus(name='Look_' + key, inputs=[flare.input(0)])
    node.setXYpos(flare.xpos() + 150, flare.ypos())
    warn = Looks.apply_look(look, [node])
    lens = os.path.join(repo, 'lenses', look['lens']).replace('\\', '/')
    if os.path.isfile(lens):
        node['lens_file'].setValue(lens)
    print(key, look_name, 'warnings:', warn or 'none', 'lens:', node['lens_file'].value())
    for k, v in [('show_advanced', True), ('source_mode', 'Manual XY'), ('light_color', list(flare['light_color'].value())),
                 ('use_camera', False), ('fov_use_sensor', False), ('fov_auto_v', True), ('fov_h', fov),
                 ('ghost_render', 'Smooth'), ('quality', 'High')]:
        kn = node.knobs().get(k)
        if kn is not None:
            try:
                kn.setValue(v)
            except Exception as e:
                print('  %s: %s' % (k, e))
    node['manual_xy'].fromScript(flare['manual_xy'].toScript())
    plate = nuke.toNode('LightOff_' + key)
    comp = nuke.nodes.Merge2(name='CompLook_' + key, operation='plus', inputs=[plate, node])
    comp.setXYpos(node.xpos(), node.ypos() + 120)
    cs = nuke.toNode('Compare_' + key)
    ls, flare_comp = cs.input(0), cs.input(1) if cs.input(2) is None else cs.input(2)
    cs.setInput(0, ls)
    cs.setInput(1, comp)
    cs.setInput(2, flare_comp)
    cs['columns'].setValue(3)
    cs['width'].setValue(5760)
for bd in nuke.allNodes('BackdropNode'):
    lab = bd['label'].value()
    if 'right: FlareSim+ with the found lens' in lab:
        bd['label'].setValue(lab.replace('left: reference + overlay   right: FlareSim+ with the found lens',
                                         'left: reference   middle: refined Hawk v7 look   right: Lens Search lens, stock settings'))
        bd['bdwidth'].setValue(780)
nuke.scriptSaveAs(script, overwrite=1)
print('saved', script)
