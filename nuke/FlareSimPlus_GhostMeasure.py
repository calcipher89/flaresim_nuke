"""
FlareSimPlus_GhostMeasure.py - find and measure lens-flare ghosts on
reference frames, for the FlareSim+ Lens Search node.

Pure Python (standard library only), so it runs in Nuke's own Python, which
has no numpy.  The measuring is a port of tools/lens_match/measure_ref.py and
gives the same numbers (tools/lens_match/tests/test_ghost_measure.py checks
that); the ghost detection is new: measure_ref needs a box drawn around every
ghost, this finds them.

Images come from Nuke as uncompressed float EXRs (read_exr) and are handled
as Image objects: three flat float arrays, top row first, linear light.

    light  = find_light(on_image)                      # the light's centre
    cands  = find_ghosts(diff_image, light, area)      # ghost boxes, one frame
    tracks = match_frames(frames)                      # the same ghost across frames
    m      = measure_box(diff_image, box, area)        # centre, size, colour
    m.update(fit_oval(diff_image, box, area))          # oval ghosts: rim fit

Positions handed to the search are in frame widths from the centre of the
picture area, +y up (measure_ref.to_frame).
"""

import array
import math
import struct
import zlib

LUMA = (0.2126, 0.7152, 0.0722)


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------
class Image:
    """w x h RGB image, linear float, three flat arrays, row 0 at the top."""

    def __init__(self, w, h, r=None, g=None, b=None):
        self.w, self.h = w, h
        n = w * h
        self.r = r if r is not None else array.array('f', bytes(4 * n))
        self.g = g if g is not None else array.array('f', bytes(4 * n))
        self.b = b if b is not None else array.array('f', bytes(4 * n))

    def lum(self):
        lr, lg, lb = LUMA
        return array.array('f', (lr * r + lg * g + lb * b for r, g, b in zip(self.r, self.g, self.b)))

    def maxc(self):
        return array.array('f', (max(r, g, b) for r, g, b in zip(self.r, self.g, self.b)))

    def minus(self, other):
        """max(self - other, 0) per channel (light-on minus light-off)."""
        if other is None:
            return self
        if (other.w, other.h) != (self.w, self.h):
            raise ValueError('light-off frame is %dx%d, the reference %dx%d' % (other.w, other.h, self.w, self.h))
        def sub(a, b):
            return array.array('f', (x - y if x > y else 0.0 for x, y in zip(a, b)))
        return Image(self.w, self.h, sub(self.r, other.r), sub(self.g, other.g), sub(self.b, other.b))

    def crop(self, x0, y0, x1, y1):
        """Pixels x0..x1, y0..y1 (inclusive) as [r, g, b] lists of rows."""
        out = []
        for ch in (self.r, self.g, self.b):
            rows = []
            for y in range(y0, y1 + 1):
                o = y * self.w
                rows.append(ch[o + x0:o + x1 + 1].tolist())
            out.append(rows)
        return out


def read_exr(path):
    """Scanline OpenEXR, compression none, half or float channels.  Returns
    an Image the size of the display window (outside the data window is
    black); R, G and B are read, other channels ignored."""
    with open(path, 'rb') as f:
        data = f.read()
    if data[:4] != b'\x76\x2f\x31\x01':
        raise ValueError('%s is not an OpenEXR file' % path)
    version = struct.unpack_from('<I', data, 4)[0]
    if version & 0x200 or version & 0x1000:
        raise ValueError('%s: tiled or multi-part EXR (write scanline EXRs)' % path)
    pos = 8
    attrs = {}
    while True:
        end = data.index(b'\0', pos)
        name = data[pos:end].decode()
        pos = end + 1
        if not name:
            break
        end = data.index(b'\0', pos)
        typ = data[pos:end].decode()
        pos = end + 1
        size = struct.unpack_from('<i', data, pos)[0]
        pos += 4
        attrs[name] = (typ, data[pos:pos + size])
        pos += size
    comp = attrs['compression'][1][0]
    if comp != 0:
        raise ValueError('%s: EXR compression %d; the Lens Search writes uncompressed EXRs' % (path, comp))
    chans = []
    raw = attrs['channels'][1]
    p = 0
    while raw[p:p + 1] != b'\0':
        end = raw.index(b'\0', p)
        cname = raw[p:end].decode()
        ptype, _plin, xs, ys = struct.unpack_from('<iB3xii', raw, end + 1)
        if xs != 1 or ys != 1:
            raise ValueError('%s: subsampled channel %s' % (path, cname))
        chans.append((cname, ptype))
        p = end + 1 + 16
    dx0, dy0, dx1, dy1 = struct.unpack('<4i', attrs['dataWindow'][1])
    wx0, wy0, wx1, wy1 = struct.unpack('<4i', attrs['displayWindow'][1])
    W, H = wx1 - wx0 + 1, wy1 - wy0 + 1
    dw = dx1 - dx0 + 1
    nlines = dy1 - dy0 + 1
    img = Image(W, H)
    dest = {'R': img.r, 'G': img.g, 'B': img.b}
    offsets = struct.unpack_from('<%dQ' % nlines, data, pos)
    bpp = {0: 4, 1: 2, 2: 4}
    # columns of the data window that fall inside the display window
    cx0, cx1 = max(dx0, wx0), min(dx1, wx1)
    for off in offsets:
        y = struct.unpack_from('<i', data, off)[0]
        q = off + 8
        for cname, ptype in chans:
            n = dw * bpp[ptype]
            if cname in dest and wy0 <= y <= wy1 and cx0 <= cx1:
                if ptype == 2:
                    row = array.array('f')
                    row.frombytes(data[q:q + n])
                elif ptype == 1:
                    row = array.array('f', struct.unpack_from('<%de' % dw, data, q))
                else:
                    row = array.array('f', struct.unpack_from('<%dI' % dw, data, q))
                if row.itemsize == 4 and struct.pack('=f', 1.0) != struct.pack('<f', 1.0):
                    row.byteswap()
                o = (y - wy0) * W + (cx0 - wx0)
                dest[cname][o:o + (cx1 - cx0 + 1)] = row[cx0 - dx0:cx1 - dx0 + 1]
            q += n
    return img


def write_png(path, w, h, rgba):
    """8-bit RGBA PNG from a bytearray of w*h*4 bytes (row 0 at the top)."""
    def chunk(tag, body):
        c = tag + body
        return struct.pack('>I', len(body)) + c + struct.pack('>I', zlib.crc32(c) & 0xffffffff)
    stride = 4 * w
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        raw += rgba[y * stride:(y + 1) * stride]
    png = b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 6, 0, 0, 0)) + \
        chunk(b'IDAT', zlib.compress(bytes(raw), 1)) + chunk(b'IEND', b'')
    with open(path, 'wb') as f:
        f.write(png)


# ---------------------------------------------------------------------------
# Small helpers on 2D data (lists of rows)
# ---------------------------------------------------------------------------
def _blur_rows(rows, r):
    """Box blur, radius r, edges clamped (as measure_ref._blur's 'edge' pad)."""
    if r <= 0:
        return [list(row) for row in rows]
    k = 2 * r + 1

    def run(line):
        # running sum over k samples of the line padded with r+1 copies of
        # its first value in front and r of its last behind
        n = len(line)
        pad = [line[0]] * (r + 1) + list(line) + [line[-1]] * r
        acc = sum(pad[1:k + 1])
        out = [acc / k]
        for i in range(1, n):
            acc += pad[i + k] - pad[i]
            out.append(acc / k)
        return out
    tmp = [run(row) for row in rows]
    cols = [run([tmp[y][x] for y in range(len(tmp))]) for x in range(len(tmp[0]))]
    return [[cols[x][y] for x in range(len(cols))] for y in range(len(tmp))]


def _percentile(vals, q):
    """numpy.percentile with linear interpolation."""
    v = sorted(vals)
    if not v:
        return 0.0
    pos = (len(v) - 1) * q / 100.0
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (pos - lo)


def _median(vals):
    return _percentile(vals, 50)


def _components(mask_rows):
    """4-connected components of a boolean mask (lists of rows): list of
    pixel lists [(x, y), ...] in label order (as measure_ref._components)."""
    h = len(mask_rows)
    w = len(mask_rows[0]) if h else 0
    seen = [[False] * w for _ in range(h)]
    comps = []
    for y0 in range(h):
        row = mask_rows[y0]
        for x0 in range(w):
            if not row[x0] or seen[y0][x0]:
                continue
            seen[y0][x0] = True
            stack = [(x0, y0)]
            pix = []
            while stack:
                x, y = stack.pop()
                pix.append((x, y))
                for nx, ny in ((x, y - 1), (x, y + 1), (x - 1, y), (x + 1, y)):
                    if 0 <= nx < w and 0 <= ny < h and mask_rows[ny][nx] and not seen[ny][nx]:
                        seen[ny][nx] = True
                        stack.append((nx, ny))
            comps.append(pix)
    return comps


def _solve3(m, v):
    """Solve a 3x3 linear system (Cramer's rule); m rows, v vector."""
    def det(a):
        return (a[0][0] * (a[1][1] * a[2][2] - a[1][2] * a[2][1]) -
                a[0][1] * (a[1][0] * a[2][2] - a[1][2] * a[2][0]) +
                a[0][2] * (a[1][0] * a[2][1] - a[1][1] * a[2][0]))
    d = det(m)
    if abs(d) < 1e-12:
        return [sum(v) / 3.0, 0.0, 0.0]
    out = []
    for i in range(3):
        a = [list(r) for r in m]
        for j in range(3):
            a[j][i] = v[j]
        out.append(det(a) / d)
    return out


# ---------------------------------------------------------------------------
# The light
# ---------------------------------------------------------------------------
def _clip_threshold(peak):
    """Clipped display values reach ~1; an HDR plate: the top 5 % of the peak."""
    return 0.97 if peak <= 1.5 else 0.95 * peak


def locate_light(img, area=None, off=None):
    """Rough centre (x, y) of the light with no hint: the biggest compact
    blob of clipped pixels in the picture area (a practical lamp or a
    reflection is smaller, a streak is thin).  With a light-off image, only
    pixels that are dark there count: the light is what the light-off frame
    doesn't have."""
    W, H = img.w, img.h
    ax0, ay0, ax1, ay1 = area or (0, 0, W - 1, H - 1)
    mc = img.maxc()
    moff = off.maxc() if off is not None else None
    peak = max(max(mc[y * W + ax0:y * W + ax1 + 1]) for y in range(ay0, ay1 + 1))
    if peak <= 0:
        return None
    thr = _clip_threshold(peak)
    rows = []
    for y in range(ay0, ay1 + 1):
        o = y * W
        row = mc[o + ax0:o + ax1 + 1]
        if moff is None:
            rows.append([v >= thr for v in row])
        else:
            ro = moff[o + ax0:o + ax1 + 1]
            rows.append([v >= thr and u < 0.5 * thr for v, u in zip(row, ro)])
    best, best_score = None, -1.0
    for comp in _components(rows):
        n = len(comp)
        xs = [p[0] for p in comp]
        ys = [p[1] for p in comp]
        span = max(max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)
        score = n * min(1.0, 1.27 * n / float(span * span))   # big and round
        if score > best_score:
            best, best_score = comp, score
    if best is None:
        if off is not None:          # nothing new and clipped: fall back to the brightest blob
            return locate_light(img, area)
        return None
    return (sum(p[0] for p in best) / float(len(best)) + ax0, sum(p[1] for p in best) / float(len(best)) + ay0)


def find_light(img, hint=None, r=None, area=None, off=None):
    """Centre of the clipped blob nearest the hint (the light's disc, not an
    attached streak), as measure_ref.find_light.  With no hint, the hint is
    locate_light(img, area, off).  Returns (x, y, n_pixels) in pixels, or None."""
    W, H = img.w, img.h
    if r is None:
        r = max(20, int(round(80 * W / 1920.0)))
    mc = img.maxc()
    if hint is None:
        hint = locate_light(img, area, off)
        if hint is None:
            return None
    x, y = int(hint[0]), int(hint[1])
    y0, y1 = max(0, y - r), min(H, y + r + 1)
    x0, x1 = max(0, x - r), min(W, x + r + 1)
    sub = [mc[yy * W + x0:yy * W + x1].tolist() for yy in range(y0, y1)]
    peak = max(max(row) for row in sub)
    if peak <= 0:
        return None
    thr = 0.97
    m = [[v >= thr for v in row] for row in sub]
    if sum(sum(row) for row in m) < 3 or peak > 1.5:
        # not clipped display values (or an HDR plate): the top 5 % of the peak
        thr = peak * 0.95
        m = [[v >= thr for v in row] for row in sub]
    best, best_score = None, -1
    for comp in _components(m):
        xs = [p[0] for p in comp]
        ys = [p[1] for p in comp]
        span = max(max(xs) - min(xs) + 1, max(ys) - min(ys) + 1)
        score = len(xs) / float(span)
        if score > best_score:
            best, best_score = (xs, ys), score
    xs, ys = best
    hgt = max(ys) - min(ys) + 1
    mn = min(xs)
    cols = [0] * (max(xs) - mn + 1)
    for v in xs:
        cols[v - mn] += 1
    xc = mn + max(range(len(cols)), key=cols.__getitem__)
    keep = [(px, py) for px, py in zip(xs, ys) if abs(px - xc) <= hgt]
    return (sum(p[0] for p in keep) / float(len(keep)) + x0,
            sum(p[1] for p in keep) / float(len(keep)) + y0, len(keep))


def detect_picture_area(img):
    """Picture area inside letterbox / pillarbox bars: [x0, y0, x1, y1]
    pixels, inclusive.  Rows (columns) belong to the picture while their
    mean brightness is at least a fifth of the middle rows' median, walking
    out from the centre; a few dark rows inside the picture don't end it."""
    W, H = img.w, img.h
    lum = img.lum()
    rows = [sum(lum[y * W:(y + 1) * W]) / W for y in range(H)]
    cols = [0.0] * W
    for y in range(H):
        row = lum[y * W:(y + 1) * W]
        for x in range(W):
            cols[x] += row[x]
    cols = [c / H for c in cols]

    def extent(m):
        n = len(m)
        mid = sorted(m[n // 4:3 * n // 4])
        ref = mid[len(mid) // 2] if mid else 0.0
        if ref <= 0:
            return 0, n - 1
        thr = 0.2 * ref
        ends = []
        for step in (-1, 1):
            i, last, gap = n // 2, n // 2, 0
            while 0 <= i < n:
                if m[i] >= thr:
                    last, gap = i, 0
                else:
                    gap += 1
                    if gap > max(3, n // 200):
                        break
                i += step
            ends.append(last)
        return ends[0], ends[1]
    y0, y1 = extent(rows)
    x0, x1 = extent(cols)
    return [x0, y0, x1, y1]


# ---------------------------------------------------------------------------
# Measuring one ghost (measure_ref.measure_box / fit_oval)
# ---------------------------------------------------------------------------
def _box_px(box, active):
    ax0, ay0, ax1, ay1 = active
    x0, y0, x1, y1 = [int(round(v)) for v in box]
    return max(x0, ax0), max(y0, ay0), min(x1, ax1), min(y1, ay1)


def _plane_residual(img, box, active, band):
    """Crop of box with the local haze (a plane fitted to a band along the
    box sides that aren't on the picture edge) subtracted, per channel.
    Returns (x0, y0, w, h, [r, g, b] rows, edge mask rows) or None."""
    ax0, ay0, ax1, ay1 = active
    x0, y0, x1, y1 = _box_px(box, active)
    w, h = x1 - x0 + 1, y1 - y0 + 1
    if h < 2 * band + 3 or w < 2 * band + 3:
        return None
    use = (y0 > ay0, y1 < ay1, x0 > ax0, x1 < ax1)   # top, bottom, left, right
    edge = [[(use[0] and yy < band) or (use[1] and yy >= h - band) or
             (use[2] and xx < band) or (use[3] and xx >= w - band) for xx in range(w)] for yy in range(h)]
    pts = [(xx, yy) for yy in range(h) for xx in range(w) if edge[yy][xx]]
    if len(pts) < 10:
        return None
    chans = img.crop(x0, y0, x1, y1)
    # normal equations for v = c0 + c1 x + c2 y
    n = float(len(pts))
    sx = sum(p[0] for p in pts)
    sy = sum(p[1] for p in pts)
    sxx = sum(p[0] * p[0] for p in pts)
    syy = sum(p[1] * p[1] for p in pts)
    sxy = sum(p[0] * p[1] for p in pts)
    M = [[n, sx, sy], [sx, sxx, sxy], [sy, sxy, syy]]
    res = []
    for rows in chans:
        sv = sum(rows[p[1]][p[0]] for p in pts)
        sxv = sum(p[0] * rows[p[1]][p[0]] for p in pts)
        syv = sum(p[1] * rows[p[1]][p[0]] for p in pts)
        c0, c1, c2 = _solve3(M, [sv, sxv, syv])
        res.append([[rows[yy][xx] - (c0 + c1 * xx + c2 * yy) for xx in range(w)] for yy in range(h)])
    return x0, y0, w, h, res, edge


def measure_box(img, box, active, frac=0.3, band=4, blur=4):
    """Shape of one ghost inside box (pixels, inclusive), clipped to the
    picture area: the connected part, nearest the box centre, of the
    haze-subtracted, lightly blurred luminance above frac x its 99th
    percentile.  Centre and RMS size are the footprint's moments.  Same as
    measure_ref.measure_box; returns its dict or None."""
    ax0, ay0, ax1, ay1 = active
    pr = _plane_residual(img, box, active, band)
    if pr is None:
        return None
    x0, y0, w, h, res, edge = pr
    x1, y1 = x0 + w - 1, y0 + h - 1
    d = [[[v if v > 0 else 0.0 for v in row] for row in ch] for ch in res]
    lr, lg, lb = LUMA
    lum = [[lr * a + lg * b + lb * c for a, b, c in zip(ra, rb, rc)] for ra, rb, rc in zip(*d)]
    lum = _blur_rows(lum, blur)
    inner = [lum[yy][xx] for yy in range(h) for xx in range(w) if not edge[yy][xx]]
    peak = _percentile(inner, 99)
    if peak <= 0:
        return None
    thr = frac * peak
    mask = [[lum[yy][xx] > thr and not edge[yy][xx] for xx in range(w)] for yy in range(h)]
    comps = _components(mask)
    if not comps:
        return None
    cyb, cxb = (h - 1) / 2.0, (w - 1) / 2.0
    best, best_d = None, None
    for comp in comps:
        if len(comp) < 6:
            continue
        dist = min((px - cxb) ** 2 + (py - cyb) ** 2 for px, py in comp) - 1e-3 * len(comp)
        if best_d is None or dist < best_d:
            best, best_d = comp, dist
    if best is None:
        return None
    cnt = len(best)
    cx = sum(p[0] for p in best) / float(cnt)
    cy = sum(p[1] for p in best) / float(cnt)
    sx = math.sqrt(max(sum((p[0] - cx) ** 2 for p in best) / cnt, 0.25))
    sy = math.sqrt(max(sum((p[1] - cy) ** 2 for p in best) / cnt, 0.25))
    rgb = [sum(ch[py][px] for px, py in best) for ch in d]
    tot = max(sum(rgb), 1e-12)
    energy = sum(lr * d[0][py][px] + lg * d[1][py][px] + lb * d[2][py][px] for px, py in best)
    xs = set(p[0] for p in best)
    ys = set(p[1] for p in best)
    touches = (0 in xs and x0 == ax0) or (w - 1 in xs and x1 == ax1) or \
        (0 in ys and y0 == ay0) or (h - 1 in ys and y1 == ay1)
    return {'px': [cx + x0, cy + y0], 'sx_px': sx, 'sy_px': sy, 'pixels': cnt,
            'energy': float(energy), 'peak': float(peak), 'touches_edge': bool(touches),
            'rgb': [c / tot for c in rgb]}


def _nelder_mead(f, x0, step, iters=400, tol=1e-6):
    n = len(x0)
    pts = [list(map(float, x0))]
    for i in range(n):
        p = list(map(float, x0))
        p[i] += step[i]
        pts.append(p)
    vals = [f(p) for p in pts]

    def comb(a, b, t):   # a + t (b - a)
        return [ai + t * (bi - ai) for ai, bi in zip(a, b)]
    for _ in range(iters):
        order = sorted(range(len(pts)), key=lambda i: vals[i])
        pts = [pts[i] for i in order]
        vals = [vals[i] for i in order]
        if abs(vals[-1] - vals[0]) <= tol * (abs(vals[0]) + 1e-12):
            break
        c = [sum(p[k] for p in pts[:-1]) / n for k in range(n)]
        xr = comb(pts[-1], c, 2.0)
        fr = f(xr)
        if fr < vals[0]:
            xe = comb(pts[-1], c, 3.0)
            fe = f(xe)
            pts[-1], vals[-1] = (xe, fe) if fe < fr else (xr, fr)
        elif fr < vals[-2]:
            pts[-1], vals[-1] = xr, fr
        else:
            xc = comb(c, pts[-1], 0.5)
            fc = f(xc)
            if fc < vals[-1]:
                pts[-1], vals[-1] = xc, fc
            else:
                for i in range(1, len(pts)):
                    pts[i] = comb(pts[0], pts[i], 0.5)
                    vals[i] = f(pts[i])
    i = min(range(len(vals)), key=lambda j: vals[j])
    return pts[i], vals[i]


_TH = [2 * math.pi * i / 96 for i in range(96)]
_COS = [math.cos(t) for t in _TH]
_SIN = [math.sin(t) for t in _TH]


def fit_oval(img, box, active, band=4):
    """Ellipse fitted to an oval ghost's rim (contrast between thin rings
    just inside and just outside, medians over 96 angles), started from the
    box at three sizes.  Same as measure_ref.fit_oval: returns centre and
    RMS size (semi-axis / 2)."""
    pr = _plane_residual(img, box, active, band)
    if pr is None:
        return {}
    x0, y0, w, h, res, _edge = pr
    lr, lg, lb = LUMA
    lum = [[lr * a + lg * b + lb * c for a, b, c in zip(ra, rb, rc)] for ra, rb, rc in zip(*res)]
    lum = _blur_rows(lum, 3)

    def ring(cx, cy, a, b, r):
        vals = []
        for c, s in zip(_COS, _SIN):
            X = int(cx + r * a * c)
            Y = int(cy + r * b * s)
            X = 0 if X < 0 else (w - 1 if X > w - 1 else X)
            Y = 0 if Y < 0 else (h - 1 if Y > h - 1 else Y)
            vals.append(lum[Y][X])
        vals.sort()
        return 0.5 * (vals[47] + vals[48])

    def loss(p):
        cx, cy, a, b = p
        if a < 5 or b < 5:
            return 1e9
        ins = sum(ring(cx, cy, a, b, r) for r in (0.86, 0.90, 0.94)) / 3.0
        out = sum(ring(cx, cy, a, b, r) for r in (1.06, 1.10, 1.14)) / 3.0
        return -(ins - out)

    best, val = None, None
    for f in (0.25, 0.35, 0.45):
        st = [(w - 1) / 2.0, (h - 1) / 2.0, f * w, f * h]
        p, v = _nelder_mead(loss, st, [0.1 * st[2], 0.1 * st[3], 0.15 * st[2], 0.15 * st[3]])
        if val is None or v < val:
            best, val = p, v
    cx, cy, a, b = best
    return {'px': [cx + x0, cy + y0], 'sx_px': a / 2, 'sy_px': b / 2, 'rim_contrast': float(-val)}


def to_frame(active, x, y):
    """Pixels -> frame widths from the picture centre, +y up."""
    ax0, ay0, ax1, ay1 = active
    w = ax1 - ax0 + 1
    cx, cy = (ax0 + ax1) / 2.0, (ay0 + ay1) / 2.0
    return (x - cx) / w, -(y - cy) / w


def from_frame(active, fx, fy):
    ax0, ay0, ax1, ay1 = active
    w = ax1 - ax0 + 1
    cx, cy = (ax0 + ax1) / 2.0, (ay0 + ay1) / 2.0
    return cx + fx * w, cy - fy * w


def measure_ghost(img, box, active, shape='auto', position_only=False):
    """One ghost as measure_ref.measure writes it.  shape: 'auto'
    (footprint), 'oval' (rim fit), 'box' (the box is the ghost's outline,
    as measure_ref's artist ellipse) or 'position' (footprint centre only,
    as measure_ref's use=position; position_only=True does the same with
    any shape).  None when nothing is there."""
    m = measure_box(img, box, active)
    if m is None and shape != 'box':
        return None
    if m is None:
        m = {'energy': 0.0, 'rgb': [1 / 3.0] * 3, 'touches_edge': False}
    if shape == 'box':
        x0, y0, x1, y1 = box
        m.update({'px': [(x0 + x1) / 2.0, (y0 + y1) / 2.0], 'sx_px': (x1 - x0) / 4.0,
                  'sy_px': (y1 - y0) / 4.0, 'method': 'manual ellipse'})
    elif shape == 'oval':
        m.update(fit_oval(img, box, active))
        m['method'] = 'rim fit'
    else:
        m['method'] = 'footprint'
    w = active[2] - active[0] + 1
    fx, fy = to_frame(active, *m['px'])
    m.update({'pos': [fx, fy], 'sx': m['sx_px'] / w, 'sy': m['sy_px'] / w,
              'size': math.sqrt(m['sx_px'] * m['sy_px']) / w,
              'aspect': m['sx_px'] / m['sy_px'], 'box': [float(v) for v in box], 'use': 'full'})
    if shape == 'position' or position_only:
        m['use'] = 'position'
        for k in ('sx', 'sy', 'size', 'aspect'):
            m[k] = None
    return m


# ---------------------------------------------------------------------------
# Finding ghosts
# ---------------------------------------------------------------------------
def downsample(lum, W, H, k):
    """k x k box average of a flat luminance array -> rows."""
    w, h = W // k, H // k
    out = []
    inv = 1.0 / (k * k)
    for y in range(h):
        acc = [0.0] * w
        for dy in range(k):
            o = (y * k + dy) * W
            row = lum[o:o + w * k]
            for x in range(w):
                acc[x] += sum(row[x * k:(x + 1) * k])
        out.append([v * inv for v in acc])
    return out


def find_ghosts(diff, light_px, active, sensitivity=1.0, max_ghosts=10, work_width=480):
    """Ghost candidates on one frame (light-on minus light-off, or the
    light-on frame alone): blobs that stand out from the smooth haze, away
    from the light itself (a blob around the light is its glow and is
    left out).  Returns [{'box': [x0, y0, x1, y1] (pixels),
    'pos': (fx, fy) frame widths, 'energy', 'size'}], brightest first.

    The luminance is reduced to about work_width pixels across, the haze
    removed with a wide blur (the light's core clamped first so it doesn't
    spread), and what is left above a noise-based threshold split into
    blobs; blobs within a few pixels of each other are merged (an oval's rim
    can break into pieces)."""
    ax0, ay0, ax1, ay1 = active
    k = max(1, int(round((ax1 - ax0 + 1) / float(work_width))))
    lum = diff.lum()
    rows = downsample(lum, diff.w, diff.h, k)
    h, w = len(rows), len(rows[0])
    bx0, by0 = int(math.ceil(ax0 / float(k))), int(math.ceil(ay0 / float(k)))
    bx1, by1 = min(w - 1, (ax1 + 1) // k - 1), min(h - 1, (ay1 + 1) // k - 1)
    lx, ly = light_px[0] / k, light_px[1] / k
    pw = bx1 - bx0 + 1
    core_r = max(3.0, 0.035 * pw)      # the light's own glow: not searched

    def in_core(x, y):
        return (x - lx) ** 2 + (y - ly) ** 2 < core_r * core_r
    area = [(x, y) for y in range(by0, by1 + 1) for x in range(bx0, bx1 + 1)]
    outside = [rows[y][x] for x, y in area if not in_core(x, y)]
    cap = _percentile(outside, 99.5) if outside else 0.0
    clamped = [[min(v, cap) for v in row] for row in rows]
    big = _blur_rows(clamped, max(4, int(pw / 14)))
    small = _blur_rows(rows, 1)
    resid = [[small[y][x] - big[y][x] for x in range(w)] for y in range(h)]
    vals = [resid[y][x] for x, y in area if not in_core(x, y)]
    if not vals:
        return []
    med = _median(vals)
    mad = _median([abs(v - med) for v in vals]) * 1.4826
    top = _percentile(vals, 99.9)
    thr = med + max(6.0 * mad, 0.04 * (top - med)) / max(sensitivity, 1e-3)
    mask = [[False] * w for _ in range(h)]
    for x, y in area:
        if resid[y][x] > thr and not in_core(x, y):
            mask[y][x] = True
    comps = _components(mask)
    min_px = max(4, int((pw / 160.0) ** 2))
    blobs = []
    for c in comps:
        if len(c) < min_px:
            continue
        xs = [p[0] for p in c]
        ys = [p[1] for p in c]
        e = sum(resid[p[1]][p[0]] for p in c)
        blobs.append([min(xs), min(ys), max(xs), max(ys), e, len(c)])
    # merge blobs closer than a few pixels (rim pieces of one oval)
    gap = max(2, int(pw / 120))
    merged = True
    while merged:
        merged = False
        for i in range(len(blobs)):
            for j in range(i + 1, len(blobs)):
                a, b = blobs[i], blobs[j]
                if a[0] - gap <= b[2] and b[0] - gap <= a[2] and a[1] - gap <= b[3] and b[1] - gap <= a[3]:
                    blobs[i] = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]),
                                a[4] + b[4], a[5] + b[5]]
                    del blobs[j]
                    merged = True
                    break
            if merged:
                break
    out = []
    for x0, y0, x1, y1, e, n in blobs:
        bw, bh = x1 - x0 + 1, y1 - y0 + 1
        # a long thin blob through the light's row is the anamorphic streak
        if bw > 6 * bh and y0 - 2 <= ly <= y1 + 2:
            continue
        # glare and set lights: very big blobs, or big ones running into the frame edge
        ph = by1 - by0 + 1
        edge = x0 <= bx0 + 1 or x1 >= bx1 - 1 or y0 <= by0 + 1 or y1 >= by1 - 1
        if bw > 0.3 * pw or bh > 0.45 * ph or (edge and (bw > 0.12 * pw or bh > 0.2 * ph)):
            continue
        pad_x, pad_y = max(3, 0.35 * bw), max(3, 0.35 * bh)
        box = [max(ax0, (x0 - pad_x) * k), max(ay0, (y0 - pad_y) * k),
               min(ax1, (x1 + 1 + pad_x) * k - 1), min(ay1, (y1 + 1 + pad_y) * k - 1)]
        if box[0] <= light_px[0] <= box[2] and box[1] <= light_px[1] <= box[3]:
            continue    # the light's own glow (a ghost on top of the light can't be measured either)
        cx, cy = (box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0
        out.append({'box': [float(round(v)) for v in box], 'pos': to_frame(active, cx, cy),
                    'energy': e * k * k, 'size': math.sqrt(bw * bh) * k / (ax1 - ax0 + 1)})
    out.sort(key=lambda c: -c['energy'])
    if out:
        keep = [c for c in out if c['energy'] >= 0.01 * out[0]['energy']]
        out = keep[:max_ghosts]
    return out


def _pred(t, L):
    """Where track t's ghost should be with the light at L (frame widths)."""
    ln = math.hypot(*L)
    if t['m'] is not None and ln > 0.02:
        return (t['m'] * L[0] - t['perp'] * L[1] / ln, t['m'] * L[1] + t['perp'] * L[0] / ln)
    return t['pos']


def match_frames(frames, max_tracks=8):
    """Link each frame's candidates into ghosts seen across frames.

    frames: [{'light': (fx, fy) frame widths, 'cands': [find_ghosts
    entries], 'reliable': bool}] - reliable frames had a light-off frame
    subtracted, so their candidates are mostly real ghosts.
    A ghost sits on the line through the picture centre and the light, at a
    roughly fixed multiple m of the light's position, so a candidate joins
    the track whose m predicts its position best (within 4 % of frame width
    plus 15 % of its distance from the centre).  With the light near the
    centre, the nearest track wins.  When some frames are reliable, only
    tracks seen on one of them are kept (candidates on the other frames are
    mostly the set's own lights).  Returns tracks, best first:
    [{'label': 'A', 'members': {frame index: candidate}, 'm', 'perp'}]."""
    tracks = []
    allc = [(bool(f.get('reliable')), c['energy'], fi, c) for fi, f in enumerate(frames) for c in f['cands']]
    allc.sort(key=lambda t: (not t[0], -t[1]))
    for _r, _e, fi, c in allc:
        L = frames[fi]['light']
        p = c['pos']
        best, best_err = None, None
        for t in tracks:
            if fi in t['members']:
                continue
            pred = _pred(t, L)
            err = math.hypot(p[0] - pred[0], p[1] - pred[1])
            if err < 0.04 + 0.15 * math.hypot(*p) and (best_err is None or err < best_err):
                best, best_err = t, err
        ln = math.hypot(*L)
        if ln > 0.02:
            m = (p[0] * L[0] + p[1] * L[1]) / (ln * ln)
            perp = (p[1] * L[0] - p[0] * L[1]) / ln
        else:
            m, perp = None, 0.0
        if best is None:
            tracks.append({'members': {fi: c}, 'm': m, 'perp': perp, 'pos': p, 'energy': c['energy'],
                           'reliable': int(bool(frames[fi].get('reliable')))})
        else:
            best['members'][fi] = c
            best['energy'] += c['energy']
            best['reliable'] += int(bool(frames[fi].get('reliable')))
            if best['m'] is None:
                best['m'], best['perp'] = m, perp
    if any(f.get('reliable') for f in frames):
        tracks = [t for t in tracks if t['reliable']]
    tracks.sort(key=lambda t: (-t['reliable'], -len(t['members']), -t['energy']))
    tracks = tracks[:max_tracks]
    for i, t in enumerate(tracks):
        t['label'] = chr(ord('A') + i)
    return tracks


def predict_missing(tracks, frames, active):
    """Boxes for each track on the frames it wasn't found on, where its m
    puts it, the size of its found boxes; marked 'predicted'.  A track that
    can't be placed (light at the centre, or off the picture) is left out
    on that frame."""
    ax0, ay0, ax1, ay1 = active
    for t in tracks:
        if t['m'] is None:
            continue
        ws = [c['box'][2] - c['box'][0] for c in t['members'].values()]
        hs = [c['box'][3] - c['box'][1] for c in t['members'].values()]
        bw, bh = sorted(ws)[len(ws) // 2], sorted(hs)[len(hs) // 2]
        for fi, f in enumerate(frames):
            if fi in t['members'] or math.hypot(*f['light']) <= 0.02:
                continue
            fx, fy = _pred(t, f['light'])
            cx, cy = from_frame(active, fx, fy)
            box = [cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0]
            if box[2] < ax0 + 0.25 * bw or box[0] > ax1 - 0.25 * bw or box[3] < ay0 + 0.25 * bh or box[1] > ay1 - 0.25 * bh:
                continue
            box = [max(ax0, box[0]), max(ay0, box[1]), min(ax1, box[2]), min(ay1, box[3])]
            t['members'][fi] = {'box': [float(round(v)) for v in box], 'pos': (fx, fy), 'energy': 0.0,
                                'size': 0.0, 'predicted': True}
    return tracks


# ---------------------------------------------------------------------------
# Overlay drawing
# ---------------------------------------------------------------------------
_FONT = {   # 5 x 7 bitmap letters for the overlay labels
    'A': '01110100011000111111100011000110001', 'B': '11110100011000111110100011000111110',
    'C': '01110100011000010000100001000101110', 'D': '11110100011000110001100011000111110',
    'E': '11111100001000011110100001000011111', 'F': '11111100001000011110100001000010000',
    'G': '01110100011000010111100011000101111', 'H': '10001100011000111111100011000110001',
}


class Canvas:
    """RGBA overlay drawn into a bytearray, written with write_png."""

    def __init__(self, w, h):
        self.w, self.h = w, h
        self.buf = bytearray(4 * w * h)

    def dot(self, x, y, rgb, t=2):
        xi, yi = int(round(x)), int(round(y))
        for yy in range(yi - t // 2, yi - t // 2 + t):
            if 0 <= yy < self.h:
                for xx in range(xi - t // 2, xi - t // 2 + t):
                    if 0 <= xx < self.w:
                        o = 4 * (yy * self.w + xx)
                        self.buf[o:o + 4] = bytes((rgb[0], rgb[1], rgb[2], 255))

    def ellipse(self, cx, cy, rx, ry, rgb, t=2, dashed=False):
        n = max(48, int(2 * math.pi * max(rx, ry)))
        for i in range(n):
            if dashed and (i * 12 // n) % 2:
                continue
            a = 2 * math.pi * i / n
            self.dot(cx + rx * math.cos(a), cy + ry * math.sin(a), rgb, t)

    def rect(self, x0, y0, x1, y1, rgb, t=1):
        for x in range(int(x0), int(x1) + 1):
            self.dot(x, y0, rgb, t)
            self.dot(x, y1, rgb, t)
        for y in range(int(y0), int(y1) + 1):
            self.dot(x0, y, rgb, t)
            self.dot(x1, y, rgb, t)

    def cross(self, x, y, r, rgb, t=2):
        for d in range(-r, r + 1):
            self.dot(x + d, y, rgb, t)
            self.dot(x, y + d, rgb, t)

    def text(self, x, y, s, rgb, scale=3):
        for ch in s:
            bits = _FONT.get(ch.upper())
            if bits:
                for i, b in enumerate(bits):
                    if b == '1':
                        for sy in range(scale):
                            for sx in range(scale):
                                self.dot(x + (i % 5) * scale + sx, y + (i // 5) * scale + sy, rgb, 1)
            x += 6 * scale

    def save(self, path):
        write_png(path, self.w, self.h, self.buf)
