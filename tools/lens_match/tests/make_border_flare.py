"""Write the border-flare dirt image used by the Hawk APL 50 look for shots like
frame 58: a streaky glow that rises toward the frame corners (outside an ellipse
touching the frame edges).  Plug it into FlareSim+'s dirt input with Lens Dirt on
(Dirt Gain ~0.18, Dirt Softness 0.002, Dirt Scatter 0).  Needs numpy, scipy, OpenEXR.
--flip turns the image 180 degrees (the look from stage 9 uses it, so the glow
peaks bottom-right as in the reference).

Usage: python3 make_border_flare.py out.exr [width height] [--flip]
"""
import sys
import numpy as np
import OpenEXR
from scipy.ndimage import gaussian_filter1d

flip = '--flip' in sys.argv
args = [a for a in sys.argv[1:] if a != '--flip']
out = args[0]
w = int(args[1]) if len(args) > 1 else 1920
h = int(args[2]) if len(args) > 2 else 800
rng = np.random.default_rng(58)
yy, xx = np.mgrid[0:h, 0:w] + 0.5
u = np.hypot((xx - w / 2) / (w / 2), (yy - h / 2) / (h / 2))      # 1 = ellipse touching the edges
th = np.arctan2(yy - h / 2, (xx - w / 2) * h / w)
# fitted on frame 58 (stage 7): smoothstep from u 0.90 over 0.48, to the power 2.83
s = np.clip((u - 0.90) / 0.48, 0, 1)
ramp = (s * s * (3 - 2 * s)) ** 2.83

def angular_noise(n, sigma):
    v = gaussian_filter1d(rng.standard_normal(n), sigma, mode='wrap')
    v = (v - v.mean()) / v.std()
    return v[((th + np.pi) / (2 * np.pi) * n).astype(int) % n]

tex = ramp * np.clip(0.75 + 0.3 * angular_noise(4096, 6) + 0.3 * angular_noise(512, 4), 0.05, None)
rgb = (tex[..., None] * np.array([0.94, 1.0, 0.73])).astype(np.float32)
if flip:
    rgb = rgb[::-1, ::-1]
rgb = np.ascontiguousarray(rgb)
OpenEXR.File({'compression': OpenEXR.ZIP_COMPRESSION, 'type': OpenEXR.scanlineimage}, {'RGB': rgb}).write(out)
