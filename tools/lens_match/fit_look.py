#!/usr/bin/env python3
"""
fit_look.py - fit a starter look (haze, core, spikes, streak) to a flare reference.

Stage "fit_look" of the lens-from-flare matcher.  The lens is already
chosen (stages 1-3) and its ghosts rendered once in Nuke with no haze or
starburst (the "base render", rgba = ghosts only).  This fits the CPU-side
layers on top, layer by layer, against what the ghosts leave unexplained:

  residual = (light-on - light-off) - base render

  1. haze    radius x shape x aspect grid; per channel NNLS for Haze Gain,
             Haze Tint and Haze Core Tint on log-spaced rings (relative
             error), outside the streak rows, spikes and clipped pixels.
  2. core    starburst used as the white core bloom: scale x softness grid
             on the radial profile r < 64 px; gain by least squares, tint
             from the per-channel ratios.  Scale stays <= 0.25 (larger
             scales draw a ring with a dark centre).
  3. spikes  angular profile at 40-140 px minus a running median; if it
             shows peaks well above its noise, the strongest direction (and
             its opposite, if also present) is matched by a Rays seed search
             (ray k's angle / length / value are fixed by seed and k, see
             extras.cpp compute_rays), then Rays Gain / Length / Width by a
             grid on the wedge profiles.  Otherwise rays stay off.
  4. streak  the light row's profile on both sides: thickness (FWHM),
             fall-off length, colour.  Written as a ghost override
             "<pair> streak=g,l,t,16" for the spec's streak ghost; its gain
             needs one calibration render (a streak's peak depends on the
             ghost's energy), else it is estimated and flagged.

Every layer reports what it fitted or "not fitted" and why.  Engine
unchanged: only existing knobs.

    python3 fit_look.py spec.json LENS --base DIR [--start look.json]
                        [-o look.json] [--report report.json]

spec lens entry, "fit" block (all optional except base):
    "fit": {"base": 47, "held_out": [48], "light_rgb": [1,1,1],
            "aperture_blades": 6, "aperture_rotation": 15,
            "haze_aspect": [1.0, 1.5, 2.0], "streak_ghost": "0-1"}
--base DIR holds c0_<frame>.exr renders of the base look (ghosts only).
"""

import argparse
import itertools
import json
import subprocess
import math
import os
import sys

import numpy as np
from scipy.ndimage import gaussian_filter, map_coordinates
from scipy.optimize import nnls

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import extras  # noqa: E402
import measure_look as ml  # noqa: E402

LUM = np.array([0.2126, 0.7152, 0.0722])
HAZE_EDGES = np.array([10, 14, 19, 26, 35, 47, 63, 85, 115, 155, 210, 280, 380, 520, 700, 950])
CORE_R = np.array([4, 6, 9, 13, 18, 25, 35, 48, 64])
WEDGE_R = np.array([30, 45, 65, 90, 115, 140, 170, 200, 250])
WEDGE_FIT_R = 250          # spike brightness is scored out to this radius (px)
WEDGE_WIDTH_R = (45, 170)  # spike width is scored in this radius range (px): reference
                           # spikes keep a constant pixel width while the engine's rays
                           # keep a constant angle, so they can only agree near the core
WIDTH_TOL_PX = 4.0         # spike width error scale, pixels across the spike
SPIKE_SIGMA = 4.0          # a spike direction must stand this many noise rms above the median
RAYS_COUNT = 40
RAYS_COUNTS = (4, 12, 40)   # rays counts tried by the spike fit
CLIP_R_MAX = 15.0         # px: a bigger clipped core can't be told from the haze
VEIL_PENALTY = 25.0       # weight of the rays' lift of the all-round veil
ROUND_RINGS = ((30, 60), (60, 100), (100, 160))   # px: rings where the core bloom's roundness is checked
ROUND_MIN = 0.15          # angular rms always allowed there (relative)
ROUND_SLACK = 1.5         # x the reference's own angular rms
BLOOM_R = 50              # px: rings inside this radius are the core bloom
BLOOM_WEIGHT = 3.0        # their weight in the haze/core fit
MAX_STAR_TINT = 1.3       # Starburst Tint: largest channel over smallest
MAX_HAZE_TINT = 3.0       # Haze Tint: largest channel over smallest
MAX_CORE_TINT = 5.0       # Haze Core Tint above this is treated as a wrong Haze Shape


# ---------------------------------------------------------------- helpers

def radial_bins(img, light, mask, edges):
    h, w = img.shape[:2]
    yy, xx = np.mgrid[:h, :w]
    d = np.hypot(xx - light[0], yy - light[1])
    out = []
    for a, b in zip(edges[:-1], edges[1:]):
        m = mask & (d >= a) & (d < b)
        out.append(np.median(img[m], 0) if m.sum() > 30 else np.full(3, np.nan))
    return np.array(out)


def angle_map(shape, light):
    h, w = shape[:2]
    yy, xx = np.mgrid[:h, :w]
    return np.degrees(np.arctan2(-(yy - light[1]), xx - light[0])) % 360


def angular_profile(lum, light, r0, r1, step=1.0):
    """Mean luminance per angle bin (deg, 0 = right, ccw) between radii r0..r1."""
    th = np.radians(np.arange(0, 360, step))
    rr = np.linspace(r0, r1, 12)
    T, R = np.meshgrid(th, rr)
    v = map_coordinates(lum, [light[1] - R * np.sin(T), light[0] + R * np.cos(T)], order=1, mode='nearest')
    return v.mean(0)


def running_median_wrap(b, n):
    k = n // 2
    ext = np.r_[b[-k:], b, b[:k]]
    return np.array([np.median(ext[i:i + n]) for i in range(len(b))])


def wedge(img, light, a0, radii=WEDGE_R):
    """Amplitude above the +-20-25 deg background and width (deg) of a spike at angle a0."""
    lum = img @ LUM if img.ndim == 3 else img
    amp, wid = [], []
    for r in radii:
        aa = np.radians(a0 + np.arange(-25, 25.5, 0.5))
        rr = r + np.linspace(-r * 0.08, r * 0.08, 5)
        A, RR = np.meshgrid(aa, rr)
        p = map_coordinates(lum, [light[1] - RR * np.sin(A), light[0] + RR * np.cos(A)],
                            order=1, mode='nearest').mean(0)
        bg = 0.5 * (p[:10].mean() + p[-10:].mean())
        c = p[40:61] - bg
        amp.append(c.max())
        wid.append(((p - bg) > c.max() / 2)[30:71].sum() * 0.5)
    return np.array(amp), np.array(wid)


# ---------------------------------------------------------------- rays seed search

_M32 = np.uint64(0xffffffff)


def ray_hash(s):
    """numpy port of extras.cpp ray_hash (32-bit integer hash)."""
    s = s & _M32
    s = (s ^ np.uint64(61)) ^ (s >> np.uint64(16))
    s = (s * np.uint64(9)) & _M32
    s ^= s >> np.uint64(4)
    s = (s * np.uint64(0x27d4eb2d)) & _M32
    s ^= s >> np.uint64(15)
    return s


def ray_table(seeds, n):
    """Per seed and ray k: angle offset (deg, before rays_angle), length and value factors."""
    seeds = np.asarray(seeds, np.uint64)

    def rnd(k, salt):
        return ray_hash(seeds * np.uint64(7919) + np.uint64(k * 4 + salt)).astype(np.float64) / 4294967296.0
    ang = np.stack([360.0 * (rnd(k, 0) - 0.5) for k in range(n)], 1)
    ln = np.stack([0.25 + 0.75 * rnd(k, 1) for k in range(n)], 1)
    val = np.stack([0.25 + 0.75 * rnd(k, 2) for k in range(n)], 1)
    return ang, ln, val


def seed_search(targets, n=RAYS_COUNT, n_seeds=200000, half_width=6.0, chunk=20000):
    """Seed + angle putting the most ray weight on `targets` (deg) and little elsewhere.

    The rays' angles are angle + offset_k, so for each seed every rotation is
    tried (2 deg steps); score = min over targets of the weight within
    half_width of it, minus 0.7 x the strongest other direction."""
    best = (-1e9, 1, 0.0)
    th = np.arange(0, 360, 2.0)
    rel = [(t - targets[0]) % 360 for t in targets]
    for c0 in range(0, n_seeds, chunk):
        seeds = np.arange(c0 + 1, c0 + chunk + 1, dtype=np.uint64)
        ang, ln, val = ray_table(seeds, n)
        wgt = ln * val
        d = np.abs(((ang % 360)[:, :, None] - th[None, None, :] + 180) % 360 - 180)
        W = ((d < half_width) * wgt[:, :, None]).sum(1)          # seed x direction (offset frame)
        parts = [np.roll(W, -int(round(r / 2.0)), axis=1) for r in rel]
        hit = np.minimum.reduce(parts)
        dist = np.abs((th[:, None] - th[None, :] + 180) % 360 - 180)
        far = np.ones_like(dist, bool)
        for r in rel:
            dd = np.abs((th[:, None] + r - th[None, :] + 180) % 360 - 180)
            far &= dd > 25
        other = np.stack([W[:, far[t]].max(1) for t in range(len(th))], 1)
        sc = hit - 0.7 * other
        t = sc.argmax(1)
        s = sc[np.arange(len(seeds)), t]
        i = int(np.argmax(s))
        if s[i] > best[0]:
            # rays_angle such that offset direction th[t] lands on targets[0]
            best = (float(s[i]), int(seeds[i]), float((targets[0] - th[t[i]]) % 360))
    return best


# ---------------------------------------------------------------- fitters

class Ctx:
    def __init__(self, ref, base, light, mask, fov, size, light_rgb, start):
        self.ref = ref
        self.base = base
        self.light = light
        self.mask = mask
        self.fov = fov
        self.size = size
        self.light_rgb = light_rgb
        self.knobs = dict(start)

    def render(self, layer, **over):
        k = dict(self.knobs)
        k.update(over)
        return extras.render(k, self.light, layer, size=self.size, fov=self.fov,
                             light_rgb=self.light_rgb).astype(np.float64)


JOINT_EDGES = np.array([5, 7, 9, 13, 18, 25, 35, 48, 64, 85, 115, 155, 210, 280, 380, 520, 700, 950])


def fit_haze_core(cx, aspects, spike_dirs, report, need_star=False):
    """Haze and the starburst core bloom fitted together on one set of rings.

    Each layer is linear in its gains, so every (haze radius, shape, aspect)
    x (starburst scale, softness) pair is one per-channel NNLS on
    [haze without core tint, haze core part, starburst]: Haze Gain / Tint /
    Core Tint and Starburst Gain / Tint come out of it.  Error is relative
    (each ring weighted by 1 / target), so the faint wide veil counts as much
    as the bright core."""
    target = cx.ref - cx.base
    h, w = target.shape[:2]
    yy = np.mgrid[:h, :w][0]
    mask = cx.mask & (np.abs(yy - cx.light[1]) > 8)
    ang = angle_map(target.shape, cx.light)
    for a0 in spike_dirs:
        mask &= np.abs((ang - a0 + 180) % 360 - 180) > 6
    E = JOINT_EDGES
    T = radial_bins(target, cx.light, mask, E)
    ok = ~np.isnan(T[:, 0]) & (T[:, 1] > 0)
    # The core bloom's shape (the aperture's diffraction) may be no less round than the
    # reference's glow: a sharp bloom of a 6-blade iris reads as a hexagon or square.
    rr = np.hypot(*(np.mgrid[:h, :w][::-1] - np.array(cx.light)[:, None, None]))

    def ring_stats(lum, keep):
        """Per ROUND_RINGS ring: (mean, angular std) of the 1-degree bin means."""
        out = []
        for r0, r1 in ROUND_RINGS:
            m = keep & (rr >= r0) & (rr < r1)
            a = ang[m].astype(int) % 360
            n = np.bincount(a, None, 360)
            if (n == 0).sum() > 200:
                out.append((np.nan, np.nan))
                continue
            b = np.bincount(a, lum[m], 360)[n > 0] / n[n > 0]
            out.append((float(b.mean()), float(b.std())))
        return np.array(out)
    ref_rs = ring_stats(target @ LUM, mask)
    ref_round = ref_rs[:, 1] / np.maximum(ref_rs[:, 0], 1e-9)
    allowed = np.maximum(ROUND_MIN, ROUND_SLACK * np.nan_to_num(ref_round, nan=ROUND_MIN))
    ring_mean = np.nan_to_num(ref_rs[:, 0], nan=np.inf)
    full = np.ones((h, w), bool)
    # key None = no starburst (the haze core carries the bloom)
    # need_star (spec fit "starburst": "required"): the artist wants the starburst's spikes,
    # so it is always used and its unevenness is not limited
    stars = {} if need_star else {None: (np.zeros((len(E) - 1, 3)), np.zeros(len(ROUND_RINGS)))}
    # (softness is a box blur: above ~0.02 the bloom of a 6-blade iris reads as a square in Nuke)
    for sc, ss in itertools.product([0.1, 0.15, 0.2, 0.25, 0.3, 0.4, 0.5], [0.005, 0.01, 0.02]):
        img = cx.render('starburst', starburst_enable=True, starburst_gain=1.0, starburst_scale=sc,
                        starburst_softness=ss, starburst_tint=[1, 1, 1], rays_gain=0.0)
        sd = np.nan_to_num(ring_stats(img @ LUM, full)[:, 1])
        stars[(sc, ss)] = (radial_bins(img, cx.light, mask, E), sd)
    report['core_round'] = {'ref_allowed': [float(v) for v in allowed]}
    # the bloom right around the light is what the eye reads first: its rings count more
    mid = 0.5 * (E[:-1] + E[1:])[ok]
    bloom_w = np.where(mid < BLOOM_R, BLOOM_WEIGHT, 1.0)
    best = None
    radii = [0.05, 0.08, 0.12, 0.18, 0.27, 0.4, 0.6]
    for r, sh, a in itertools.product(radii, [0.3, 0.6, 0.85, 0.999], aspects):
        hk = dict(haze_enable=True, haze_gain=1.0, haze_radius=r, haze_shape=sh, haze_aspect=a,
                  haze_tint=[1, 1, 1])
        H0 = radial_bins(cx.render('haze', haze_core_tint=[0, 0, 0], **hk), cx.light, mask, E)
        Hc = radial_bins(cx.render('haze', haze_core_tint=[1, 1, 1], **hk), cx.light, mask, E) - H0
        for key, (S, sd) in stars.items():
            coef, err = [], 0.0
            for c in range(3):
                wt = bloom_w / np.maximum(T[ok, c], 1e-4)
                A = np.stack([H0[ok, c], Hc[ok, c], S[ok, c]], 1) * wt[:, None]
                if np.isnan(A).any():
                    err = np.inf
                    break
                x, _ = nnls(A, T[ok, c] * wt)
                coef.append(x)
                err += np.mean((A @ x - T[ok, c] * wt) ** 2)
            if not np.isfinite(err):
                continue
            coef = np.array(coef)
            if np.any(coef[:, 1] > MAX_CORE_TINT * np.maximum(coef[:, 0], 1e-9)):
                continue
            # a strongly tinted core bloom turns into a coloured blob when a shot's haze is
            # weaker than the base shot's: the core's colour belongs in Haze Core Tint
            sb = coef[:, 2]
            if sb.max() > 0 and sb.max() > MAX_STAR_TINT * max(sb.min(), 1e-9):
                continue
            if coef[:, 0].max() > MAX_HAZE_TINT * max(coef[:, 0].min(), 1e-9):
                continue
            # the bloom's angular unevenness, at its fitted gain, against the reference glow
            if need_star and sb.max() <= 0:
                continue
            if not need_star and np.any(float(LUM @ sb) * sd / ring_mean > allowed):
                continue
            if best is None or err < best[0]:
                best = (err, r, sh, a, key, coef)
    err, r, sh, a, key, coef = best
    sc, ss = key if key is not None else (0.2, 0.01)
    g = max(coef[1, 0], 1e-9)
    tint = coef[:, 0] / g
    core = np.where(coef[:, 0] > 1e-9, coef[:, 1] / np.maximum(coef[:, 0], 1e-9), 0.0)
    sg = max(coef[1, 2], 1e-9)
    cx.knobs.update(haze_enable=True, haze_gain=round(float(g), 5), haze_radius=r, haze_shape=sh,
                    haze_aspect=a, haze_tint=[round(float(v), 3) for v in tint],
                    haze_core_tint=[round(float(v), 3) for v in core],
                    starburst_enable=bool(coef[1, 2] > 0), starburst_gain=round(float(coef[1, 2]), 3),
                    starburst_scale=sc, starburst_softness=ss,
                    starburst_tint=[round(float(v / sg), 3) for v in coef[:, 2]])
    report['haze'] = {'fitted': True, 'rel_rms': float(math.sqrt(err / 3)), 'radius': r, 'shape': sh,
                      'aspect': a, 'gain': float(g)}
    report['core'] = {'fitted': bool(coef[1, 2] > 0), 'scale': sc, 'softness': ss,
                      'gain': float(coef[1, 2])}


def fit_haze(cx, aspects, spike_dirs, report):
    target = cx.ref - cx.base
    if cx.knobs.get('starburst_gain', 0) > 0:
        target = target - cx.render('starburst')
    h, w = target.shape[:2]
    yy = np.mgrid[:h, :w][0]
    mask = cx.mask & (np.abs(yy - cx.light[1]) > 8)
    ang = angle_map(target.shape, cx.light)
    for a0 in spike_dirs:
        mask &= np.abs((ang - a0 + 180) % 360 - 180) > 6
    T = radial_bins(target, cx.light, mask, HAZE_EDGES)
    ok = ~np.isnan(T[:, 0])
    ok[:3] = False                       # the core belongs to the starburst
    # the bloom right around the light is what the eye reads first: its rings count more
    mid = 0.5 * (E[:-1] + E[1:])[ok]
    bloom_w = np.where(mid < BLOOM_R, BLOOM_WEIGHT, 1.0)
    best = None
    radii = [0.05, 0.08, 0.12, 0.18, 0.27, 0.4, 0.6]
    for r, s, a in itertools.product(radii, [0.3, 0.6, 0.85, 0.999], aspects):
        base = dict(haze_enable=True, haze_gain=1.0, haze_radius=r, haze_shape=s, haze_aspect=a,
                    haze_tint=[1, 1, 1])
        H0 = radial_bins(cx.render('haze', haze_core_tint=[0, 0, 0], **base), cx.light, mask, HAZE_EDGES)
        Hc = radial_bins(cx.render('haze', haze_core_tint=[1, 1, 1], **base), cx.light, mask, HAZE_EDGES) - H0
        coef, err = [], 0.0
        if np.any(np.isnan(H0[ok])) or np.any(np.isnan(Hc[ok])):
            continue
        for c in range(3):
            wt = 1.0 / np.maximum(np.abs(T[ok, c]), 1e-3)
            A = np.stack([H0[ok, c] * wt, Hc[ok, c] * wt], 1)
            x, _ = nnls(A, T[ok, c] * wt)
            coef.append(x)
            err += np.mean((A @ x - T[ok, c] * wt) ** 2)
        coef = np.array(coef)
        # Core Tint far above 1 means the shape is wrong (the tight glows carry the fit)
        if np.any(coef[:, 1] > MAX_CORE_TINT * np.maximum(coef[:, 0], 1e-9)):
            continue
        if best is None or err < best[0]:
            best = (err, r, s, a, coef)
    err, r, s, a, coef = best
    g = max(coef[1, 0], 1e-6)
    tint = coef[:, 0] / g
    core = np.where(coef[:, 0] > 1e-9, coef[:, 1] / np.maximum(coef[:, 0], 1e-9), 0.0)
    cx.knobs.update(haze_enable=True, haze_gain=round(float(g), 5), haze_radius=r, haze_shape=s,
                    haze_aspect=a, haze_tint=[round(float(v), 3) for v in tint],
                    haze_core_tint=[round(float(v), 3) for v in core])
    report['haze'] = {'fitted': True, 'rel_rms': float(math.sqrt(err / 3)), 'radius': r, 'shape': s,
                      'aspect': a, 'gain': float(g)}


def fit_core(cx, report):
    haze = cx.render('haze')
    need = cx.ref - cx.base - haze
    edges = CORE_R
    mask = cx.mask
    T = radial_bins(need, cx.light, mask, edges)
    ok = ~np.isnan(T[:, 1])
    if ok.sum() < 4 or np.nanmax(T[:, 1]) <= 0:
        report['core'] = {'fitted': False, 'why': 'no core left after ghosts and haze'}
        cx.knobs['starburst_gain'] = 0.0
        return
    best = None
    for sc, ss in itertools.product([0.12, 0.15, 0.2, 0.25], [0.01, 0.02, 0.03, 0.045, 0.06]):
        img = cx.render('starburst', starburst_enable=True, starburst_gain=1.0, starburst_scale=sc,
                        starburst_softness=ss, starburst_tint=[1, 1, 1], rays_gain=0.0)
        P = radial_bins(img, cx.light, mask, edges)
        p, n = P[ok, 1], T[ok, 1]
        g = float(p @ n / max(p @ p, 1e-12))
        e = float(np.sum(np.log(np.maximum(g * p, 1e-4) / np.maximum(n, 1e-4)) ** 2))
        if best is None or e < best[0]:
            best = (e, sc, ss, g, P)
    e, sc, ss, g, P = best
    tint = []
    for c in range(3):
        p, n = P[ok, c], T[ok, c]
        tint.append(float(p @ n / max(p @ p, 1e-12)) / max(g, 1e-12))
    cx.knobs.update(starburst_enable=True, starburst_gain=round(g, 3), starburst_scale=sc,
                    starburst_softness=ss, starburst_tint=[round(v, 3) for v in tint])
    report['core'] = {'fitted': True, 'log_rms': math.sqrt(e / ok.sum()), 'scale': sc, 'softness': ss,
                      'gain': g}


def detect_spikes(img, light, mask_img=None):
    lum = img @ LUM
    b = angular_profile(lum, light, 40, 140)
    base = running_median_wrap(b, 13)
    hp = b - base
    noise = 1.4826 * np.median(np.abs(hp - np.median(hp)))
    peaks = []
    for a in np.argsort(hp)[::-1]:
        if hp[a] < SPIKE_SIGMA * noise:
            break
        if all(abs((a - p + 180) % 360 - 180) > 15 for p in peaks):
            peaks.append(int(a))
        if len(peaks) >= 4:
            break
    return peaks, hp, noise


def fit_spikes(cx, report, blocked=()):
    resid = cx.ref - cx.base - cx.render('haze') - cx.render('starburst', rays_gain=0.0)
    peaks, hp, noise = detect_spikes(resid, cx.light)
    # streak directions (0/180) belong to the streak fitter; the spec can block others (e.g. an arm)
    peaks = [p for p in peaks if all(abs((p - b + 180) % 360 - 180) > 12 for b in (0, 180) + tuple(blocked))]
    if not peaks:
        cx.knobs['rays_gain'] = 0.0
        report['spikes'] = {'fitted': False, 'why': 'no spike direction above %g x noise' % SPIKE_SIGMA}
        return
    main = peaks[0]
    opp = [p for p in peaks[1:] if abs((p - main - 180 + 180) % 360 - 180) < 12]
    if not opp:
        # the opposite spike is often wider and softer than the main one, so
        # it can miss the peak test; keep it when its wedge is clearly there
        am, _ = wedge(resid, cx.light, main)
        ao, _ = wedge(resid, cx.light, (main + 180) % 360)
        KM = (WEDGE_R >= 45) & (WEDGE_R <= 140)
        if np.median(ao[KM]) > 0.4 * max(np.median(am[KM]), 1e-6):
            opp = [(main + 180) % 360]
    targets = [main] + ([opp[0]] if opp else [])
    # Few rays put the light on the spikes without lifting the veil; many
    # rays add fine detail.  Each count gets its own seed.
    seeds = {n: seed_search(targets, n=n) for n in RAYS_COUNTS}
    ref_w = {a: wedge(resid, cx.light, a) for a in targets}
    K = (WEDGE_R >= WEDGE_WIDTH_R[0]) & (WEDGE_R <= WEDGE_FIT_R)
    KW = (WEDGE_R >= WEDGE_WIDTH_R[0]) & (WEDGE_R <= WEDGE_WIDTH_R[1])
    # The haze already matches the all-round veil: rays that lift the ring
    # medians (many wide rays) are penalised.
    h, w = resid.shape[:2]
    yy = np.mgrid[:h, :w][0]
    vmask = cx.mask & (np.abs(yy - cx.light[1]) > 8)
    VE = np.array([35, 48, 64, 85, 115, 155, 210, 280])
    no_rays = cx.render('haze') + cx.render('starburst', rays_gain=0.0)
    v0 = radial_bins(no_rays, cx.light, vmask, VE)[:, 1]
    best = None
    for n, rg, rl, rw in itertools.product(RAYS_COUNTS, [0.5, 1, 2, 4, 8], [0.06, 0.1, 0.15, 0.25],
                                           [0.6, 1.2, 2.5, 4.0]):
        score, seed, angle = seeds[n]
        img = cx.render('starburst', rays_gain=rg, rays_count=n, rays_seed=seed,
                        rays_angle=angle, rays_length=rl, rays_width=rw, rays_spread=360,
                        rays_tint=[1, 1, 1])
        img -= cx.render('starburst', rays_gain=0.0)
        v1 = radial_bins(no_rays + img, cx.light, vmask, VE)[:, 1]
        e = VEIL_PENALTY * float(np.nansum(np.log(np.maximum(v1, 1e-6) / np.maximum(v0, 1e-6)) ** 2))
        for a in targets:
            am, wd = wedge(img, cx.light, a)
            ra, rwid = ref_w[a]
            e += np.sum(np.log(np.maximum(am[K], 1e-3) / np.maximum(ra[K], 1e-2)) ** 2)
            px = np.radians(1.0) * WEDGE_R[KW]         # degrees -> pixels across at each radius
            e += np.sum(((wd[KW] - rwid[KW]) * px / WIDTH_TOL_PX) ** 2)
        if best is None or e < best[0]:
            best = (e, n, rg, rl, rw)
    e, n, rg, rl, rw = best
    score, seed, angle = seeds[n]
    cx.knobs.update(rays_gain=rg, rays_count=n, rays_seed=seed, rays_angle=round(angle, 2),
                    rays_length=rl, rays_width=rw, rays_spread=360.0, rays_tint=[1.0, 1.0, 1.0])
    report['spikes'] = {'fitted': True, 'directions': targets, 'noise': float(noise), 'seed_score': score,
                        'wedge_err': float(e)}


def streak_profile(img, light, step=20, dmax=900, half=30):
    """Streak along the light's row, both sides: distance, peak above the rows around it,
    FWHM (px) and RGB on the streak row, every `step` px."""
    lum = img @ LUM
    h, w = lum.shape
    lx, ly = light
    yl = int(round(ly))
    out = []
    if yl - half < 0 or yl + half + 1 > h:
        return out
    for d in range(40, dmax + 1, step):
        for sg in (-1, 1):
            x = int(round(lx + sg * d))
            if x - 5 < 0 or x + 6 > w:
                continue
            col = lum[yl - half:yl + half + 1, x - 5:x + 6].mean(1)
            bg = float(np.median(np.r_[col[:15], col[-15:]]))
            pk = col - bg
            i = int(np.argmax(pk[half - 12:half + 13])) + half - 12   # the streak sits near the light row
            fw = 0
            if pk[i] > 0:   # contiguous rows above half the peak (a slope elsewhere is not the streak)
                a = i
                while a > 0 and pk[a - 1] > pk[i] / 2:
                    a -= 1
                b = i
                while b < len(pk) - 1 and pk[b + 1] > pk[i] / 2:
                    b += 1
                fw = b - a + 1
            rgb = img[yl - half + i, x - 5:x + 6].mean(0)
            out.append((d, float(pk[i]), fw, rgb, i - half))
    return out


STREAK_EDGES = (2, 4, 8, 16)   # the override's 4th value: 2 = soft exponential bar, 16 = flat bar


def streak_norm(e):
    """ghost_streaks.cpp: a bar of edge e holds along(e) x length x across(e) x sigma times its peak."""
    return 2 * math.gamma(1 + 2 / e) * 2 ** (1 + 1 / e) * math.gamma(1 + 1 / e)


def streak_shape(ds, pk):
    """Edge, 1/e length (px) and peak at the light of the bar exp(-(d / L)^(e / 2)) that best
    fits the streak's peak profile (distances ds px, log error, points above zero only)."""
    ds = np.asarray(ds, float)
    pk = np.asarray(pk, float)
    ok = pk > max(pk.max() * 0.03, 1e-4)
    best = None
    for e in STREAK_EDGES:
        for L in np.geomspace(60, 3000, 80):
            m = np.exp(-(ds[ok] / L) ** (e / 2))
            la = np.log(pk[ok]) - np.log(m)
            A = float(np.exp(np.median(la)))
            err = float(np.mean((la - np.log(A)) ** 2))
            if best is None or err < best[0]:
                best = (err, e, float(L), A)
    return best[1], best[2], best[3]


def fit_streak(cx, pair, report, calib=None):
    """Thickness / length / colour of the light row's streak -> ghost override text."""
    resid = cx.ref - cx.base - cx.render('haze') - cx.render('starburst')
    prof = streak_profile(resid, cx.light)
    if not pair or len(prof) < 6:
        report['streak'] = {'fitted': False, 'why': 'no streak ghost in spec' if not pair else 'light too near the edge'}
        return None
    # both sides together: median per distance
    ds = sorted(set(p[0] for p in prof))
    pk_d = np.array([np.median([p[1] for p in prof if p[0] == d]) for d in ds])
    top = pk_d.max()
    plateau = pk_d >= top / 2
    inner = float(np.median(pk_d[plateau]))
    if inner < 5 * np.median(np.abs(pk_d[-5:])) and inner < 0.01:
        report['streak'] = {'fitted': False, 'why': 'streak too faint'}
        return None
    # along the bar: soft exponential tail or flat bar with a sharp end, whichever fits
    edge, L, peak0 = streak_shape(ds, pk_d)
    pts = [p for p in prof if p[0] in [d for d, pl in zip(ds, plateau) if pl]]
    # thickness away from the core, where the glare's slope doesn't widen the bar
    far = [p for p in prof if 100 <= p[0] <= max(L, 140) and p[1] > 0]
    fwhm = float(np.median([p[2] for p in (far if len(far) >= 4 else pts)]))
    # the streak can sit a few rows off the light's measured centre (e.g. a flashlight's
    # hot spot is not its centre): shift the bar to where the reference has it
    dy = float(np.median([p[4] for p in pts]))
    # ghost_streaks.cpp: with edge 16 the bar is flat-topped across (FWHM ~ 2.04 sigma) and
    # along it falls to 1/e at `length`; both are fractions of the diagonal.
    sigma_px = max(fwhm / (2 * (2 * math.log(2)) ** (1 / edge)), 0.5)
    diag = math.hypot(*cx.size)
    rgb = np.median(np.array([p[3] for p in pts]), 0)
    col = rgb / max(rgb[1], 1e-9)
    length = round(L / diag, 4)
    thick = round(sigma_px / diag, 5)
    if calib:
        # calib = peak x length_px x sigma_px of a streak with g = 1 (one Nuke render): the
        # streak keeps the ghost's light, so peak is proportional to g / (length x sigma).
        # the calibration bar has edge 16; another edge spreads the light differently
        g = peak0 * (length * diag) * max(thick * diag, 0.5) / calib * streak_norm(edge) / streak_norm(16)
        flag = 'calibrated'
    else:
        g = 1.0
        flag = 'gain NOT calibrated: needs one Nuke render with streak g=1'
    text = '%s streak=%.4g,%.4g,%.4g,%d streak_color=%.3f,%.3f,%.3f' % (
        pair, g, length, thick, edge, col[0], col[1], col[2])
    if abs(dy) >= 2:
        text += ' offset=0,%g' % -dy        # the override's offset is +y up
    report['streak'] = {'fitted': True, 'override': text, 'peak_inner': float(inner), 'fwhm_px': fwhm,
                        'dy_px': dy, 'length_px': L, 'edge': edge, 'peak0': peak0, 'gain': flag}
    return text


# ---------------------------------------------------------------- ghost levels

GHOST_MIN_CONTRAST = 0.03   # base-render ghosts fainter than this (linear) are left alone
GHOST_DIM_BELOW = 0.6       # a ghost the reference shows at < this x ours is dimmed to match
GHOST_MIN_GAIN = 0.05


def find_probe():
    env = os.environ.get('FLARESIM_GHOST_PROBE')
    if env:
        return env
    root = os.path.normpath(os.path.join(HERE, '..', '..'))
    for d in ('build', os.path.join('build', 'Release')):
        for n in ('flaresim_ghost_probe', 'flaresim_ghost_probe.exe'):
            q = os.path.join(root, d, n)
            if os.path.isfile(q):
                return q
    raise FileNotFoundError('flaresim_ghost_probe not found (build the repo or set FLARESIM_GHOST_PROBE)')


def probe_ghosts(lens_file, light, size, fov, top=25):
    """The lens's most visible ghosts for a light (px, y down): [(pair, x, y, sx, sy)] in px."""
    w, h = size
    lx = (light[0] - w / 2) / w
    ly = (h / 2 - light[1]) / w
    out = subprocess.run([find_probe(), '--fov', '%g' % fov, '--aspect', '%g' % (w / h), '--top', str(top),
                          '--coarse', '24', '--light', '%.5f,%.5f' % (lx, ly), lens_file],
                         check=True, capture_output=True, text=True).stdout
    d = json.loads(out.splitlines()[0])
    res = []
    for a, b, cx, cy, sx, sy, *_ in d['lights'][0]['ghosts']:
        res.append(('%d-%d' % (a, b), w / 2 + cx * w, h / 2 - cy * w, max(sx * w, 2.0), max(sy * w, 2.0)))
    return res


def _blob(lum, x, y, sx, sy):
    """A ghost's window, its rim level and its contrast above the rim (max in the window)."""
    h, w = lum.shape
    R = int(3 * max(sx, sy) + 6)
    x0, x1 = max(0, int(x) - R), min(w, int(x) + R + 1)
    y0, y1 = max(0, int(y) - R), min(h, int(y) + R + 1)
    if x1 - x0 < 5 or y1 - y0 < 5:
        return None
    win = lum[y0:y1, x0:x1]
    rim = float(np.median(np.r_[win[0], win[-1], win[:, 0], win[:, -1]]))
    # the ghost's level: the brightest smoothed pixel within one sigma of its centre
    rc = max(2, int(min(sx, sy)))
    cy, cx = int(y) - y0, int(x) - x0
    core = gaussian_filter(win, 1.5)[max(0, cy - rc):cy + rc + 1, max(0, cx - rc):cx + rc + 1]
    return (y0, y1, x0, x1), rim, float(core.max() - rim) if core.size else 0.0


def apply_ghost_gains(base, light, gains, ghosts):
    """base with each listed ghost scaled about its window's rim level (a ghost-only render)."""
    out = base.copy()
    lum = base @ LUM
    for pair, x, y, sx, sy in ghosts:
        if pair not in gains:
            continue
        b = _blob(lum, x, y, sx, sy)
        if b is None:
            continue
        (y0, y1, x0, x1), rim, _ = b
        win = out[y0:y1, x0:x1]
        rimc = np.median(np.r_[win[0], win[-1], win[:, 0], win[:, -1]], axis=0)
        out[y0:y1, x0:x1] = rimc + gains[pair] * np.maximum(win - rimc, 0) + np.minimum(win - rimc, 0)
    return out


def override_gains(text, skip=()):
    """{pair: gain} of the plain 'A-B gain=x' overrides in a ghost_overrides text."""
    g = {}
    for part in (text or '').split(';'):
        f = part.split()
        if len(f) >= 2 and f[0] not in skip and f[1].startswith('gain=') and ' streak=' not in part:
            g[f[0]] = float(f[1][5:])
    return g


def fit_ghost_levels(ref, base, light, mask, lens_file, size, fov, report, protect=()):
    """Ghosts the render shows much brighter than the reference are dimmed (gain override).

    Each of the lens's visible ghosts (ghost probe) is compared by its contrast above its own
    window's rim, in the base render and in the reference at the same place."""
    ghosts = probe_ghosts(lens_file, light, size, fov)
    lb, lr = base @ LUM, ref @ LUM
    gains, rows, seen = {}, [], []
    # smallest first: a broad ghost whose centre holds a smaller one's peak is not measured
    for pair, x, y, sx, sy in sorted(ghosts, key=lambda g: max(g[3], g[4])):
        if any(math.hypot(x - u, y - v) <= max(2, min(sx, sy)) + 3 for u, v in seen):
            continue
        # a ghost whose window takes in the light's own glow can't be measured
        if pair in protect or math.hypot(x - light[0], y - light[1]) < 3 * max(sx, sy) + 12:
            continue
        bb = _blob(lb, x, y, sx, sy)
        if bb is None or bb[2] < GHOST_MIN_CONTRAST:
            continue
        (y0, y1, x0, x1), _, cb = bb
        if mask[y0:y1, x0:x1].mean() < 0.7:
            continue
        seen.append((x, y))
        cr = max(_blob(lr, x, y, sx, sy)[2], 0.0)
        k = cr / cb
        rows.append({'pair': pair, 'xy': [round(x), round(y)], 'ours': cb, 'ref': cr})
        if k < GHOST_DIM_BELOW:
            gains[pair] = round(max(k, GHOST_MIN_GAIN), 3)
    report['ghost_levels'] = {'checked': rows, 'gains': gains}
    return gains, ghosts


# ---------------------------------------------------------------- per shot

SHOT_RADIUS_STEPS = (1.0, 1.5, 2.5, 4.0)   # Haze Radius tried per shot, x the look's


def streak_inner(img, light):
    """Plateau level of the light-row streak (median of the points above half its max)."""
    prof = streak_profile(img, light)
    if not prof:
        return None
    ds = sorted(set(p[0] for p in prof))
    pk = np.array([np.median([p[1] for p in prof if p[0] == d]) for d in ds])
    if pk.max() <= 0:
        return None
    return float(np.median(pk[pk >= pk.max() / 2]))


def fit_shot(look_knobs, ref, base, cal, light, mask, fov, size, light_rgb, base_flare_gain, report,
             has_off=True):
    """Per-shot knobs on top of a look: flare_gain, haze_gain, haze_radius, starburst_gain,
    rays_gain (the per-shot list agreed for fit_look).  Everything except the haze radius is
    linear, so: flare gain from the streak's level (the streak is a ghost: it scales with
    flare_gain), then NNLS of haze / core / rays gains on the rings, per haze radius."""
    cx = Ctx(ref, base, light, mask, fov, size, light_rgb, look_knobs)
    out = {}
    # 1. flare gain from the streak (the look's streak scaled from the calibration render)
    fg = look_knobs.get('flare_gain', base_flare_gain)
    k_streak = 1.0
    # Without a light-off plate the streak's level holds the scene and the glare of a big
    # clipped light, so the look's flare gain is kept.
    if cal is not None and has_off:
        ref_in = streak_inner(ref - base, light)
        pred_in = None
        ov = look_knobs.get('ghost_overrides', '')
        for part in ov.split(';'):
            part = part.strip()
            if ' streak=' in part:
                v = [float(x) for x in part.split(' streak=')[1].split()[0].split(',')]
                g, l, t = v[0], v[1], v[2]
                e = v[3] if len(v) > 3 else 16
                diag = math.hypot(*size)
                C = streak_calibration(base, cal, size)
                p0 = g * C / ((l * diag) * max(t * diag, 0.5)) * streak_norm(16) / streak_norm(e)
                # the same plateau measure as streak_inner(), on the model's profile
                ds = np.arange(40, 901, 20.0)
                pk = p0 * np.exp(-(ds / (l * diag)) ** (e / 2))
                pred_in = float(np.median(pk[pk >= pk.max() / 2])) * fg / base_flare_gain
        if ref_in and pred_in:
            k_streak = ref_in / pred_in
            out['flare_gain'] = round(fg * k_streak, 3)
    ghosts = base * (out.get('flare_gain', fg) / base_flare_gain)
    # 2. haze / core / rays gains on the rings (+ the spike wedges)
    target = ref - ghosts
    h, w = target.shape[:2]
    yy = np.mgrid[:h, :w][0]
    rmask = mask & (np.abs(yy - light[1]) > 8)
    E = JOINT_EDGES
    T = radial_bins(target, light, rmask, E)[:, 1]
    star = radial_bins(cx.render('starburst', rays_gain=0.0), light, rmask, E)[:, 1]
    rays_on = look_knobs.get('rays_gain', 0) > 0
    if rays_on:
        rays_img = cx.render('starburst') - cx.render('starburst', rays_gain=0.0)
    best = None
    r0 = look_knobs.get('haze_radius', 0.15)
    # Without a light-off plate the outer rings hold the scene: keep the look's radius and
    # use the rings near the light only.
    steps = SHOT_RADIUS_STEPS if has_off else (1.0,)
    if not has_off:
        T = np.where(E[:-1] < 155, T, np.nan)
    # A clipped core leaves too few rings to tell the core bloom from the haze: the
    # starburst then follows the haze.
    n_core = int(np.sum(~np.isnan(T[:8])))
    # Clipped core: radius of a disc as big as the clipped pixels near the light.
    clip_r = report.get('clip_r', 0.0)
    core_ok = n_core >= 3 and clip_r <= CLIP_R_MAX
    for m in steps:
        hz = radial_bins(cx.render('haze', haze_radius=r0 * m), light, rmask, E)[:, 1]
        ok = ~np.isnan(T) & ~np.isnan(hz) & ~np.isnan(star) & (T > 0)
        wt = 1.0 / np.maximum(T[ok], 1e-4)
        if core_ok:
            A = np.stack([hz[ok], star[ok]], 1) * wt[:, None]
            b = T[ok] * wt
            x, _ = nnls(A, b)
            err = float(np.mean((A @ x - b) ** 2))
        else:
            # starburst fixed at the light's level, haze fitted on what is left
            A = hz[ok][:, None] * wt[:, None]
            b = (T[ok] - k_streak * star[ok]) * wt
            x1, _ = nnls(A, b)
            err = float(np.mean((A @ x1 - b) ** 2))
            x = np.array([x1[0], np.nan])
        if best is None or err < best[0]:
            best = (err, m, x)
    err, m, x = best
    out['haze_gain'] = round(look_knobs.get('haze_gain', 0) * x[0], 5)
    if m != 1.0:
        out['haze_radius'] = round(r0 * m, 4)
    # Without a measurable core the bloom follows the light's level (the streak's scale).
    sb_scale = x[1] if np.isfinite(x[1]) else k_streak
    out['starburst_gain'] = round(look_knobs.get('starburst_gain', 0) * sb_scale, 3)
    # Haze colour per shot (the veil of a brighter, wider haze can be a different hue):
    # per-channel gains at the chosen radius, with the core bloom held.
    if has_off:
        hzc = radial_bins(cx.render('haze', haze_radius=r0 * m), light, rmask, E)
        Tc = radial_bins(target, light, rmask, E)
        stc = radial_bins(cx.render('starburst', rays_gain=0.0), light, rmask, E) * sb_scale
        okc = ~np.isnan(Tc).any(1) & ~np.isnan(hzc).any(1) & (Tc[:, 1] > 0) & (E[:-1] >= 35)
        gains = []
        for c in range(3):
            wt = 1.0 / np.maximum(Tc[okc, c], 1e-4)
            xc, _ = nnls((hzc[okc, c] * wt)[:, None], (Tc[okc, c] - stc[okc, c]) * wt)
            gains.append(xc[0])
        gains = np.array(gains)
        if gains[1] > 0:
            rel = gains / gains[1]
            if np.max(np.abs(np.log(np.maximum(rel, 1e-3)))) > math.log(1.05):
                base_tint = np.array(look_knobs.get('haze_tint', [1, 1, 1]), float)
                out['haze_tint'] = [round(float(v), 3) for v in base_tint * rel]
                out['haze_gain'] = round(look_knobs.get('haze_gain', 0) * gains[1], 5)
    shot_k = dict(look_knobs)
    shot_k.update(out)
    scx = Ctx(ref, ghosts, light, mask, fov, size, light_rgb, shot_k)
    if rays_on:
        # rays gain and length on the main spike wedges
        resid = ref - ghosts - scx.render('haze') - scx.render('starburst', rays_gain=0.0)
        a0 = report.get('spike_dirs') or []
        K = (WEDGE_R >= WEDGE_WIDTH_R[0]) & (WEDGE_R <= WEDGE_FIT_R)
        refw = {a: wedge(resid, light, a) for a in a0}
        bestr = None
        for gm, lm in itertools.product((0.25, 0.5, 1, 2, 4, 8), (1.0, 1.5, 2.5, 4.0)):
            img = scx.render('starburst', rays_gain=look_knobs['rays_gain'] * gm,
                             rays_length=look_knobs['rays_length'] * lm) \
                - scx.render('starburst', rays_gain=0.0)
            e = 0.0
            for a in a0:
                am, _ = wedge(img, light, a)
                ra, _ = refw[a]
                e += np.sum(np.log(np.maximum(am[K], 1e-3) / np.maximum(ra[K], 1e-2)) ** 2)
            if bestr is None or e < bestr[0]:
                bestr = (e, gm, lm)
        if a0:
            _, gm, lm = bestr
            out['rays_gain'] = round(look_knobs['rays_gain'] * gm, 3)
            if lm != 1.0:
                out['rays_length'] = round(look_knobs['rays_length'] * lm, 4)
            shot_k.update(out)
            scx = Ctx(ref, ghosts, light, mask, fov, size, light_rgb, shot_k)
    # The streak per shot (thickness / length / level change with the light), from this
    # frame's own calibration render.
    pair = report.get('streak_ghost')
    if pair and cal is not None and has_off:
        srep = {}
        C = streak_calibration(base, cal, size)
        text = fit_streak(scx, pair, srep, C * out.get('flare_gain', fg) / base_flare_gain)
        if text:
            # keep the look's streak colour: a bright shot's streak row is mostly clipped
            ov = look_knobs.get('ghost_overrides', '')
            old = [q.strip() for q in ov.split(';') if q.strip().startswith(pair + ' ')]
            if old and 'streak_color=' in old[0]:
                text = text.split(' streak_color=')[0] + ' streak_color=' + \
                    old[0].split('streak_color=')[1].split()[0]
            keep = [q.strip() for q in ov.split(';') if q.strip() and not q.strip().startswith(pair + ' ')]
            out['ghost_overrides'] = '; '.join(keep + [text])
        report['streak'] = srep.get('streak')
    report['shot'] = {'rel_rms': math.sqrt(err), 'haze_radius_x': m, 'streak_scale': k_streak,
                      'clip_r': clip_r, 'core_fitted': bool(core_ok),
                      'core_rings': n_core, 'has_off': has_off}
    return out

# ---------------------------------------------------------------- main

CAL_STREAK = (1.0, 0.15, 0.001)   # g, length, thickness of the calibration render's streak


def streak_calibration(base, cal, size):
    """peak x length_px x sigma_px per unit gain, from a render with the streak ghost's
    override 'streak=1,0.15,0.001,16' (cal) and the same render without it (base)."""
    d = (cal - base) @ LUM
    peak = float(np.percentile(d, 99.995))
    diag = math.hypot(*size)
    g, l, t = CAL_STREAK
    return peak * (l * diag) * max(t * diag, 0.5) / g


def load_frame(spec, lens, fr, base_dir, measured):
    img, light, mask, has_off = ml.reference(spec, fr)
    if measured and fr in measured:
        x0, y0 = (spec.get('active') or [0, 0])[:2]
        light = (measured[fr][0] - x0, measured[fr][1] - y0)
    # clipped pixels say nothing about the flare's level
    pat = spec['image_dir'].rstrip('/') + '/' + spec['pattern']
    on = ml.load_png(pat % fr, spec.get('active'))
    mask &= on.max(-1) < 0.97
    path = os.path.join(base_dir, 'c0_%d.exr' % fr)
    try:   # the ghosts' own layer when the render has output layers, else rgba
        base = ml.load_exr(path, 'flare', size=img.shape[1::-1])
    except KeyError:
        base = ml.load_exr(path, size=img.shape[1::-1])
    return img, base, light, mask, has_off


def fit(spec, lens, base_dir, start, measured=None, frame=None, cal_dir=None):
    info = spec['lenses'][lens]
    fcfg = info.get('fit', {})
    fr = frame or fcfg.get('base') or info['frames'][0]
    ref, base, light, mask, has_off = load_frame(spec, lens, fr, base_dir, measured)
    k = dict(start.get('knobs', {}))
    for key in ('aperture_blades', 'aperture_rotation'):
        if key in fcfg:
            k[key] = fcfg[key]
    for key in ('haze_enable', 'starburst_enable'):
        k[key] = True
    k.setdefault('starburst_reach', 1.2)
    k.setdefault('starburst_fringe', 0.2)
    k['haze_gain'] = 0.0
    k['starburst_gain'] = 0.0
    k['rays_gain'] = 0.0
    h, w = ref.shape[:2]
    report = {'lens': lens, 'frame': fr, 'light': list(light), 'has_off': has_off}
    ghost_gains = {}
    if fcfg.get('lens_file') and has_off:
        ghost_gains, ghosts = fit_ghost_levels(ref, base, light, mask, fcfg['lens_file'], (w, h),
                                               info['fov'], report, protect=(fcfg.get('streak_ghost'),))
        base = apply_ghost_gains(base, light, ghost_gains, ghosts)
        if ghost_gains:
            old = [p.strip() for p in k.get('ghost_overrides', '').split(';') if p.strip()]
            old = [p for p in old if p.split()[0] not in ghost_gains]
            k['ghost_overrides'] = '; '.join(old + ['%s gain=%g' % kv for kv in sorted(ghost_gains.items())])
    cx = Ctx(ref, base, light, mask, info['fov'], (w, h), fcfg.get('light_rgb', [1, 1, 1]), k)
    if not has_off:
        report['warning'] = 'no light-off plate: veil levels include the scene'
    peaks, _, _ = detect_spikes(ref - base, light)
    fit_haze_core(cx, fcfg.get('haze_aspect', [1.0, 1.5, 2.0]), peaks, report,
                  need_star=fcfg.get('starburst') == 'required')
    fit_spikes(cx, report, blocked=tuple(fcfg.get('block_spikes', [])))
    calib = fcfg.get('streak_calib')
    if cal_dir:
        path = os.path.join(cal_dir, 'c0_%d.exr' % fr)
        cal = ml.load_exr(path, 'flare', size=(w, h))
        if ghost_gains:
            cal = apply_ghost_gains(cal, light, ghost_gains, ghosts)
        calib = streak_calibration(base, cal, (w, h))
        report['streak_calib'] = calib
    text = fit_streak(cx, fcfg.get('streak_ghost'), report, calib)
    if text:
        old = cx.knobs.get('ghost_overrides', '').strip()
        keep = [p.strip() for p in old.split(';') if p.strip() and not p.strip().startswith(fcfg['streak_ghost'] + ' ')]
        cx.knobs['ghost_overrides'] = '; '.join(keep + [text])
    return cx.knobs, report


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('spec')
    ap.add_argument('lens')
    ap.add_argument('--base', required=True, help='folder with c0_<frame>.exr base renders')
    ap.add_argument('--start', help='look JSON to start from (lens traits, ghost overrides)')
    ap.add_argument('--measured', help='measure_ref.py output (exact light positions)')
    ap.add_argument('--frame', type=int)
    ap.add_argument('--cal', help='folder with c0_<frame>.exr renders with the streak ghost at '
                                  'streak=1,0.15,0.001,16 (streak gain calibration)')
    ap.add_argument('--shots', default='', help='frames to fit per-shot knobs for, e.g. 48,58,45,70')
    ap.add_argument('--look', help='skip the base-shot fit: take this look and only fit --shots')
    ap.add_argument('-o', '--out', default='fitted_look.json')
    ap.add_argument('--report', default=None)
    a = ap.parse_args(argv)
    spec = json.load(open(a.spec, encoding='utf-8'))
    start = json.load(open(a.start, encoding='utf-8')) if a.start else {'knobs': {}}
    measured = None
    if a.measured:
        measured = {m['on']: m['light_px'] for m in json.load(open(a.measured, encoding='utf-8'))}
    if a.look:
        look = json.load(open(a.look, encoding='utf-8'))
        knobs = look['knobs']
        report = json.load(open(a.report, encoding='utf-8')) if a.report and os.path.exists(a.report) else {}
    else:
        knobs, report = fit(spec, a.lens, a.base, start, measured, a.frame, a.cal)
        look = dict(start)
        look.update({'flaresim_look_version': 1, 'name': '%s fitted look' % a.lens,
                     'description': 'Fitted by tools/lens_match/fit_look.py on frame %d.' % report['frame'],
                     'knobs': knobs})
        look.pop('_per_frame', None)
    if a.shots:
        info = spec['lenses'][a.lens]
        fcfg = info.get('fit', {})
        bfg = start.get('knobs', {}).get('flare_gain', knobs.get('flare_gain', 1.0))
        report['spike_dirs'] = report.get('spikes', {}).get('directions', [])
        per = look.setdefault('_per_frame', {})
        for fr in [int(v) for v in a.shots.split(',')]:
            ref, base, light, mask, has_off = load_frame(spec, a.lens, fr, a.base, measured)
            h, w = ref.shape[:2]
            cal = ml.load_exr(os.path.join(a.cal, 'c0_%d.exr' % fr), 'flare', size=(w, h)) if a.cal else None
            gg = override_gains(knobs.get('ghost_overrides', ''), skip=(fcfg.get('streak_ghost'),))
            if gg and fcfg.get('lens_file'):
                # the look's ghost dimming, on this frame's base renders (made without it)
                ghosts = probe_ghosts(fcfg['lens_file'], light, (w, h), info['fov'])
                base = apply_ghost_gains(base, light, gg, ghosts)
                if cal is not None:
                    cal = apply_ghost_gains(cal, light, gg, ghosts)
            pat = spec['image_dir'].rstrip('/') + '/' + spec['pattern']
            on = ml.load_png(pat % fr, spec.get('active'))
            yy, xx = np.mgrid[:h, :w]
            near = np.hypot(xx - light[0], yy - light[1]) < 200
            clip_r = float(np.sqrt((near & (on.max(-1) >= 0.97)).sum() / np.pi))
            rep = {'spike_dirs': report['spike_dirs'], 'clip_r': clip_r,
                   'streak_ghost': fcfg.get('streak_ghost')}
            per[str(fr)] = fit_shot(knobs, ref, base, cal, light, mask, info['fov'], (w, h),
                                    fcfg.get('light_rgb', [1, 1, 1]), bfg, rep, has_off)
            report.setdefault('shots', {})[str(fr)] = dict(rep['shot'], knobs=per[str(fr)], has_off=has_off,
                                                          streak=rep.get('streak'))
    json.dump(look, open(a.out, 'w', encoding='utf-8'), indent=2)
    rep = json.dumps(report, indent=1)
    if a.report:
        open(a.report, 'w', encoding='utf-8').write(rep)
    print(rep)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
