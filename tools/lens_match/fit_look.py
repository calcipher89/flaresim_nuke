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
import math
import os
import sys

import numpy as np
from scipy.ndimage import map_coordinates
from scipy.optimize import nnls

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import extras  # noqa: E402
import measure_look as ml  # noqa: E402

LUM = np.array([0.2126, 0.7152, 0.0722])
HAZE_EDGES = np.array([10, 14, 19, 26, 35, 47, 63, 85, 115, 155, 210, 280, 380, 520, 700, 950])
CORE_R = np.array([4, 6, 9, 13, 18, 25, 35, 48, 64])
WEDGE_R = np.array([30, 45, 65, 90, 115, 140, 170, 200])
SPIKE_SIGMA = 4.0          # a spike direction must stand this many noise rms above the median
RAYS_COUNT = 40
VEIL_PENALTY = 25.0       # weight of the rays' lift of the all-round veil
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


def fit_haze_core(cx, aspects, spike_dirs, report):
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
    stars = {}
    for sc, ss in itertools.product([0.1, 0.15, 0.2, 0.25], [0.005, 0.01, 0.02, 0.03, 0.06]):
        img = cx.render('starburst', starburst_enable=True, starburst_gain=1.0, starburst_scale=sc,
                        starburst_softness=ss, starburst_tint=[1, 1, 1], rays_gain=0.0)
        stars[(sc, ss)] = radial_bins(img, cx.light, mask, E)
    best = None
    radii = [0.05, 0.08, 0.12, 0.18, 0.27, 0.4, 0.6]
    for r, sh, a in itertools.product(radii, [0.3, 0.6, 0.85, 0.999], aspects):
        hk = dict(haze_enable=True, haze_gain=1.0, haze_radius=r, haze_shape=sh, haze_aspect=a,
                  haze_tint=[1, 1, 1])
        H0 = radial_bins(cx.render('haze', haze_core_tint=[0, 0, 0], **hk), cx.light, mask, E)
        Hc = radial_bins(cx.render('haze', haze_core_tint=[1, 1, 1], **hk), cx.light, mask, E) - H0
        for key, S in stars.items():
            coef, err = [], 0.0
            for c in range(3):
                wt = 1.0 / np.maximum(T[ok, c], 1e-4)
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
            if best is None or err < best[0]:
                best = (err, r, sh, a, key, coef)
    err, r, sh, a, (sc, ss), coef = best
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
    targets = [main] + ([opp[0]] if opp else [])
    score, seed, angle = seed_search(targets)
    ref_w = {a: wedge(resid, cx.light, a) for a in targets}
    K = WEDGE_R <= 140
    # The haze already matches the all-round veil: rays that lift the ring
    # medians (many wide rays) are penalised.
    h, w = resid.shape[:2]
    yy = np.mgrid[:h, :w][0]
    vmask = cx.mask & (np.abs(yy - cx.light[1]) > 8)
    VE = np.array([35, 48, 64, 85, 115, 155, 210, 280])
    no_rays = cx.render('haze') + cx.render('starburst', rays_gain=0.0)
    v0 = radial_bins(no_rays, cx.light, vmask, VE)[:, 1]
    best = None
    for rg, rl, rw in itertools.product([0.5, 1, 2, 4], [0.03, 0.06, 0.1], [0.3, 0.6, 1.2, 2.5]):
        img = cx.render('starburst', rays_gain=rg, rays_count=RAYS_COUNT, rays_seed=seed,
                        rays_angle=angle, rays_length=rl, rays_width=rw, rays_spread=360,
                        rays_tint=[1, 1, 1])
        img -= cx.render('starburst', rays_gain=0.0)
        v1 = radial_bins(no_rays + img, cx.light, vmask, VE)[:, 1]
        e = VEIL_PENALTY * float(np.nansum(np.log(np.maximum(v1, 1e-6) / np.maximum(v0, 1e-6)) ** 2))
        for a in targets:
            am, wd = wedge(img, cx.light, a)
            ra, rwid = ref_w[a]
            e += np.sum(np.log(np.maximum(am[K], 1e-3) / np.maximum(ra[K], 1e-2)) ** 2)
            e += np.sum(((wd[K] - rwid[K]) / 8) ** 2)
        if best is None or e < best[0]:
            best = (e, rg, rl, rw)
    e, rg, rl, rw = best
    cx.knobs.update(rays_gain=rg, rays_count=RAYS_COUNT, rays_seed=seed, rays_angle=round(angle, 2),
                    rays_length=rl, rays_width=rw, rays_spread=360.0, rays_tint=[1.0, 1.0, 1.0])
    report['spikes'] = {'fitted': True, 'directions': targets, 'noise': float(noise), 'seed_score': score,
                        'wedge_err': float(e)}


def fit_streak(cx, pair, report, calib=None):
    """Thickness / length / colour of the light row's streak -> ghost override text."""
    resid = cx.ref - cx.base - cx.render('haze') - cx.render('starburst')
    feat = ml.features(resid, cx.light, cx.mask)['streak']
    pts = [(np.mean(f['band']), f['peak'], f['fwhm'], f['rgb']) for f in feat
           if f.get('peak') is not None and f['peak'] > 0]
    if len(pts) < 3 or not pair:
        report['streak'] = {'fitted': False, 'why': 'no streak ghost in spec' if not pair else 'streak too faint'}
        return None
    d = np.array([p[0] for p in pts])
    pk = np.array([p[1] for p in pts])
    # fall-off: peak ~ exp(-(d / L)^(edge/2)); with edge 16 the bar is flat then drops:
    # take L as the distance where the peak falls to 1/e of its inner value
    inner = pk[np.argsort(d)][:2].mean()
    order = np.argsort(d)
    L = float(d[order][-1])
    for di, pi in zip(d[order], pk[order]):
        if pi < inner / math.e:
            L = float(di)
            break
    fwhm = float(np.median([p[2] for p in pts]))
    sigma_px = max(fwhm / 2.355, 0.5)
    diag = math.hypot(*cx.size)
    rgb = np.median(np.array([p[3] for p in pts]), 0)
    col = rgb / max(rgb[1], 1e-9)
    length = round(L / cx.size[0], 4)
    thick = round(sigma_px / diag, 5)
    if calib:
        # calib: peak of a streak with g=1 at this length/thickness, from one Nuke render
        g = inner / calib
        flag = 'calibrated'
    else:
        g = 1.0
        flag = 'gain NOT calibrated: needs one Nuke render with streak g=1'
    text = '%s streak=%.4g,%.4g,%.4g,16 streak_color=%.3f,%.3f,%.3f' % (
        pair, g, length, thick, col[0], col[1], col[2])
    report['streak'] = {'fitted': True, 'override': text, 'peak_inner': float(inner), 'fwhm_px': fwhm,
                        'length_px': L, 'gain': flag}
    return text


# ---------------------------------------------------------------- main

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


def fit(spec, lens, base_dir, start, measured=None, frame=None):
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
    cx = Ctx(ref, base, light, mask, info['fov'], (w, h), fcfg.get('light_rgb', [1, 1, 1]), k)
    report = {'lens': lens, 'frame': fr, 'light': list(light), 'has_off': has_off}
    if not has_off:
        report['warning'] = 'no light-off plate: veil levels include the scene'
    peaks, _, _ = detect_spikes(ref - base, light)
    fit_haze_core(cx, fcfg.get('haze_aspect', [1.0, 1.5, 2.0]), peaks, report)
    fit_spikes(cx, report, blocked=tuple(fcfg.get('block_spikes', [])))
    text = fit_streak(cx, fcfg.get('streak_ghost'), report, fcfg.get('streak_calib'))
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
    ap.add_argument('-o', '--out', default='fitted_look.json')
    ap.add_argument('--report', default=None)
    a = ap.parse_args(argv)
    spec = json.load(open(a.spec, encoding='utf-8'))
    start = json.load(open(a.start, encoding='utf-8')) if a.start else {'knobs': {}}
    measured = None
    if a.measured:
        measured = {m['on']: m['light_px'] for m in json.load(open(a.measured, encoding='utf-8'))}
    knobs, report = fit(spec, a.lens, a.base, start, measured, a.frame)
    look = dict(start)
    look.update({'flaresim_look_version': 1, 'name': '%s fitted look' % a.lens,
                 'description': 'Fitted by tools/lens_match/fit_look.py on frame %d.' % report['frame'],
                 'knobs': knobs})
    look.pop('_per_frame', None)
    json.dump(look, open(a.out, 'w', encoding='utf-8'), indent=2)
    rep = json.dumps(report, indent=1)
    if a.report:
        open(a.report, 'w', encoding='utf-8').write(rep)
    print(rep)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
