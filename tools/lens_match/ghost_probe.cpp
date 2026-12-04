// ============================================================================
// ghost_probe.cpp — measure every ghost of a lens with the stock optics core
//
// Part of the "lens from flare" matcher (tools/lens_match/).  For each lens
// and each light position it traces every ghost pair A-B with the same ray
// setup as the node and the Lens Browser preview (parallel rays across the
// front surface, round iris, three wavelengths, the engine's own area boost)
// and prints one JSON line per lens with per-ghost features:
//
//   cx, cy   energy-weighted centre, in frame widths from the frame centre
//            (+x right, +y up)
//   sx, sy   RMS spread (one sigma) in frame widths
//   e        R, G, B energy, as rendered (Fresnel weight x area boost),
//            relative to a white light of intensity 1
//   vis      peak-ish brightness = mean(e) / ellipse area, the number used
//            to decide which ghosts a viewer would notice
//   valid    fraction of the pupil whose green ray landed in the frame
//
// Only rays that land inside the frame are counted, since that is all a
// plate can show (frame: |x| <= 0.5, |y| <= 0.5 / aspect, in frame widths).
//
// Nothing here changes the engine: it links lens.cpp, trace.cpp, ghost.cpp.
//
// Usage:
//   flaresim_ghost_probe [--fov DEG] [--aspect W/H] [--grid N] [--top K]
//                        [--coarse N] [--light x,y[,fnum]]... lens1.lens [lens2.lens ...]
//   light x,y are frame positions in frame widths from the centre (+y up),
//   e.g. --light 0.25,0.12 --light -0.3,0.08
//   --fov 0 uses each lens's natural field on a Super 35 width (24.89 mm).
//   --top K keeps the K most visible ghosts per light (0 = all).
//   --coarse N: grid of the pass that finds the pupil patch (48; 24 is
//   about 3x faster and fine for a library search).
//   --light x,y,N also sets the stop to f/N for that light: the stop
//   surface's semi-aperture is scaled so the vertical (unsqueezed) paraxial
//   entrance pupil is f_vertical / N wide, but never opened past the file's
//   own stop.  Each light's JSON carries the f-number actually used ("fnum").
//
// Faster modes for the lens search (tools/lens_match/search.py, refine.py);
// the default above is the full trace and is what the final check uses:
//   --hybrid C   estimate every ghost: its pupil patch is found with a
//                paraxial trace (box from the aperture constraints, 25 %
//                margin), then C x C real green rays search that box and
//                --hybrid-fine n x n (default 6) measure the patch they find.
//   --hybrid-mark  ghosts with fewer than 6 rays in the frame are flagged
//                (valid < 0) instead of zoomed in on (the library estimate
//                leaves them out); otherwise they get a second 8 x 8 pass.
//   --hybrid-drop  as --hybrid-mark, but flagged ghosts are left out of the output.
//   --hybrid-retry M  a box where the C x C rays find nothing is searched
//                again with 2C, 4C, ... rays up to M (patches can be slivers).
//   --hybrid-zoom N  a ghost with too few rays is re-measured with N x N rays
//                on its own patch before it is flagged.
//   --hybrid-gate R  retry and zoom only ghosts whose paraxial energy (on-axis
//                Fresnel weight x box area) is within R of the lens's brightest.
//   --hybrid-full K  then trace in full the brightest ghost not yet traced,
//                again and again, until K traced ghosts outshine every
//                estimate left and those are under 1/--full-ratio of the
//                brightest traced one (few-ray estimates count --unsure-mult
//                x brighter, since they can be far off either way).
//   --hybrid-fallback F  a lens whose paraxial boxes find nothing for more
//                than F of its ghosts (fisheyes, ultra-wides) is traced in full.
//   --paraxial N, --prune R, --cheap N, --pupil-box: experiments kept for
//                comparison (see the README); not used by the search.
//   --profile    time split to stderr (summed over threads).
//   --progress   "progress <done> <total>" lines on stderr while it runs.
// Work is split into (lens, light) jobs, and for the full trace of few lenses
// also into chunks of ghost pairs, so every core is used.
// ============================================================================

#include "fresnel.h"
#include "ghost.h"
#include "lens.h"
#include "trace.h"

#include <algorithm>
#include <atomic>
#include <cstdint>
#include <memory>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <string>
#include <thread>
#include <vector>

namespace {

int g_coarse = 48;   // --coarse: pupil search grid
int g_cheap = 0;      // --cheap N: rank every pair with an N x N green pass ...
int g_full = 12;      // --full K: ... then fully measure at least the K most visible per light
float g_full_ratio = 100.0f;   // --full-ratio R: ... and every pair within R x of the most visible
bool g_profile = false;   // --profile: time split to stderr
float g_prune = 0.0f;    // --prune R: trace in full only the ghosts the paraxial estimate says could be within R x of the brightest
float g_prune_safety = 10.0f;   // --prune-safety S: how much the paraxial estimate may under-rate a ghost
int g_paraxial = 0;
int g_hybrid = 0;          // --hybrid C: real rays on a C x C grid inside each ghost's paraxial pupil box
int g_hybrid_fine = 6;     // --hybrid-fine n: grid over the patch found
int g_hybrid_full = 0;     // --hybrid-full K: then trace the K brightest (and those within --full-ratio) in full
bool g_hybrid_exact = false;   // --hybrid-exact: re-measure few-ray ghosts with the full measure (experiment)
bool g_hybrid_mark = false;    // --hybrid-mark: flag few-ray ghosts (valid < 0) instead of re-measuring
bool g_hybrid_mark_keep = true;   // false with --hybrid-drop: flagged ghosts are left out of the output
int g_hybrid_retry = 0;    // --hybrid-retry M: box found nothing: search it again with 2C, 4C, ... up to M across
int g_hybrid_zoom = 0;     // --hybrid-zoom N: few-ray ghost: N x N rays on its own patch before flagging it
float g_hybrid_gate = 0.0f;   // --hybrid-gate R: retry/zoom only ghosts with paraxial energy within R of the brightest
int g_hybrid_fine_low = 0;    // --hybrid-fine-low n: fine grid for the ghosts --hybrid-gate leaves out (experiment)
float g_hybrid_fallback = 0.0f;   // --hybrid-fallback F: trace a lens in full when more than F of its boxes find nothing
float g_unsure_mult = 10.0f;  // --unsure-mult: few-ray estimates rank this much brighter for --hybrid-full
bool g_progress = false;   // --progress: done/total jobs on stderr for a progress bar
std::atomic<long long> g_done{0}, g_total{0};
bool g_pupil_box = false; // --pupil-box: search each ghost's pupil patch only where light reaches the stop
std::atomic<long long> g_ns_filter{0}, g_ns_coarse{0}, g_ns_fine{0}, g_traces_coarse{0}, g_traces_fine{0};
std::atomic<long long> g_pairs{0}, g_pairs_hit{0};
inline long long now_ns() { return std::chrono::duration_cast<std::chrono::nanoseconds>(std::chrono::steady_clock::now().time_since_epoch()).count(); }

struct Light { float x, y, fnum; };   // fnum 0 = the lens file's own stop

struct GhostFeat
{
    int a, b;
    float cx, cy, sx, sy;
    float e[3];
    float vis;
    float valid;
};

std::string json_escape(const std::string& s)
{
    std::string o;
    for (char c : s)
    {
        if (c == '"' || c == '\\') { o += '\\'; o += c; }
        else if ((unsigned char)c < 0x20) o += ' ';
        else o += c;
    }
    return o;
}

// Measure one ghost pair for one light.  shw/shh: sensor half size (mm),
// frame_w_mm = 2*shw.
//
// The engine fires a uniform grid of parallel rays across the whole front
// surface; for most pairs only a small patch of it gets through the iris,
// so a plain grid leaves a handful of rays.  This does the same integral
// adaptively: a coarse grid finds the patch, then a fine grid fills it.
// Energy = sum(weight * cell area) / pi (unit-disc pupil), which is what
// the engine's sum(weight) / n_inside converges to.
// Scale the aperture stop so the lens works at f/N, judged in the vertical
// plane (the base lens's plane for a front anamorphic).  Paraxial: trace a
// ray parallel to the axis at height 1 to the stop; the entrance pupil
// radius is stop_sa / h.  Returns false if the lens has no stop.
bool set_fnumber(LensSystem& lens, float N, float* achieved = nullptr)
{
    int stop = -1;
    for (int i = 0; i < lens.num_surfaces(); ++i)
        if (lens.surfaces[i].is_stop) { stop = i; break; }
    if (stop < 0 || N <= 0) return false;
    double y = 1.0, u = 0.0, n = 1.0;
    for (int i = 0; i < stop; ++i)
    {
        const Surface& s = lens.surfaces[i];
        double r = s.radius;
        if (s.surface_type == SURF_CYLINDER_Y) r = 0.0;
        else if (s.surface_type == SURF_TORIC) r = s.radius_y;
        const double c = (r != 0.0) ? 1.0 / r : 0.0;
        u = (n * u - y * c * (s.ior - n)) / s.ior;
        n = s.ior;
        y += s.thickness * u;
    }
    const float fv = std::fabs(lens.paraxial_focal(false));
    if (!(std::fabs(y) > 1e-6) || !(fv > 0)) return false;
    // Never open the stop past the file's own (its maximum aperture): the
    // lens would be a different, faster design.  *achieved reports the
    // f-number actually used.
    const float want = (float)std::fabs(y) * fv / (2.0f * N);
    const float have = lens.surfaces[stop].semi_aperture;
    lens.surfaces[stop].semi_aperture = std::min(want, have);
    if (achieved) *achieved = N * want / lens.surfaces[stop].semi_aperture;
    return true;
}

// Where on the front surface light can reach the aperture stop, for one
// light direction: the bounding box (u0, u1, v0, v1, in units of the front
// semi-aperture) of a 40 x 40 green grid traced forward to the stop.  Every
// ghost whose second bounce is at or behind the stop passes the stop on its
// way in, so its pupil patch lies inside this box (one cell of margin).
// Searching that box instead of the whole front surface finds small patches
// that a coarse grid over a big front element (an anamorphic attachment)
// steps over.  Returns false when nothing reaches the stop.
struct Box { float u0 = -1, u1 = 1, v0 = -1, v1 = 1; };
int stop_index(const LensSystem& lens)
{
    for (int i = 0; i < lens.num_surfaces(); ++i)
        if (lens.surfaces[i].is_stop) return i;
    return -1;
}
bool pupil_box(const LensSystem& lens, const Vec3f& dir, Box& box)
{
    const int stop = stop_index(lens);
    if (stop < 0) return false;
    const float lambda = 550.0f;
    const float front_R = lens.surfaces[0].semi_aperture;
    const float start_z = lens.surfaces[0].z - 20.0f;
    const int G = 40;
    float u0 = 2, u1 = -2, v0 = 2, v1 = -2;
    for (int j = 0; j < G; ++j)
        for (int i = 0; i < G; ++i)
        {
            const float u = ((i + 0.5f) / G) * 2.0f - 1.0f, v = ((j + 0.5f) / G) * 2.0f - 1.0f;
            if (u * u + v * v > 1.0f) continue;
            Ray ray;
            ray.origin = Vec3f(u * front_R, v * front_R, start_z);
            ray.dir = dir;
            float n1 = 1.0f;
            bool ok = true;
            for (int k = 0; k <= stop && ok; ++k)
            {
                Vec3f hit, nrm;
                if (!intersect_surface(ray, lens.surfaces[k], hit, nrm)) { ok = false; break; }
                if (k == stop) break;
                ray.origin = hit;
                const float n2 = lens.surfaces[k].ior_at(lambda);
                // Snell, normal oriented against the ray.
                Vec3f nn = nrm;
                float ci = -dot(nn, ray.dir);
                if (ci < 0) { nn = nn * -1.0f; ci = -ci; }
                const float eta = n1 / n2;
                const float k2 = 1.0f - eta * eta * (1.0f - ci * ci);
                if (k2 < 0) { ok = false; break; }
                ray.dir = ray.dir * eta + nn * (eta * ci - std::sqrt(k2));
                n1 = n2;
            }
            if (!ok) continue;
            u0 = std::min(u0, u); u1 = std::max(u1, u);
            v0 = std::min(v0, v); v1 = std::max(v1, v);
        }
    if (u1 < u0) return false;
    const float cell = 2.0f / G;
    box.u0 = std::max(-1.0f, u0 - cell); box.u1 = std::min(1.0f, u1 + cell);
    box.v0 = std::max(-1.0f, v0 - cell); box.v1 = std::min(1.0f, v1 + cell);
    return true;
}

bool measure(const LensSystem& lens, const GhostPair& p, float boost,
             const Vec3f& dir, int n, float shw, float shh, float aspect, GhostFeat& out,
             const Box& box = Box())
{
    static const float kLambda[3] = { 650.0f, 550.0f, 450.0f };
    const float front_R = lens.surfaces[0].semi_aperture;
    const float start_z = lens.surfaces[0].z - 20.0f;
    // Sensor mm -> frame widths.  x spans 2*shw per frame width; y spans
    // 2*shh per frame height = 2*shh*aspect per frame width (shw is already
    // divided by the squeeze, shh is not).
    const float fx = 2.0f * shw, fy = 2.0f * shh * aspect;
    const float half_h = 0.5f / aspect;

    auto trace = [&](float u, float v, int c, float& x, float& y, float& w) -> bool
    {
        Ray ray;
        ray.origin = Vec3f(u * front_R, v * front_R, start_z);
        ray.dir    = dir;
        const TraceResult tr = trace_ghost_ray(ray, lens, p.surf_a, p.surf_b, kLambda[c]);
        if (!tr.valid || !(tr.weight > 0.0f)) return false;
        x = tr.position.x / fx; y = tr.position.y / fy; w = tr.weight;
        return std::isfinite(x) && std::isfinite(y) && std::fabs(x) < 50 && std::fabs(y) < 50;
    };

    // Coarse pass (green): bounding box of the pupil patch that gets through.
    const int C = g_coarse;
    long long t0 = g_profile ? now_ns() : 0, nc = 0;
    float u0 = 2, u1 = -2, v0 = 2, v1 = -2;
    int hits = 0;
    const float bu = (box.u1 - box.u0) / C, bv = (box.v1 - box.v0) / C;
    for (int j = 0; j < C; ++j)
        for (int i = 0; i < C; ++i)
        {
            // Same expression as the original whole-disc search (box -1..1),
            // so default output stays bit-identical.
            const float u = ((i + 0.5f) / C) * (box.u1 - box.u0) + box.u0;
            const float v = ((j + 0.5f) / C) * (box.v1 - box.v0) + box.v0;
            if (u * u + v * v > 1.0f) continue;
            float x, y, w;
            ++nc;
            if (!trace(u, v, 1, x, y, w) && (++nc, !trace(u, v, 0, x, y, w)) && (++nc, !trace(u, v, 2, x, y, w)))
                continue;
            ++hits;
            u0 = std::min(u0, u); u1 = std::max(u1, u);
            v0 = std::min(v0, v); v1 = std::max(v1, v);
        }
    if (g_profile) { g_ns_coarse += now_ns() - t0; g_traces_coarse += nc; ++g_pairs; t0 = now_ns(); }
    if (hits == 0) return false;
    if (g_profile) ++g_pairs_hit;
    u0 = std::max(-1.0f, u0 - bu); u1 = std::min(1.0f, u1 + bu);
    v0 = std::max(-1.0f, v0 - bv); v1 = std::min(1.0f, v1 + bv);

    // Fine pass over the patch, n x n, all three wavelengths.
    const float du = (u1 - u0) / n, dv = (v1 - v0) / n, dA = du * dv;
    double sw = 0, sx = 0, sy = 0, sxx = 0, syy = 0;
    double e[3] = { 0, 0, 0 };
    int ok_g = 0;
    for (int j = 0; j < n; ++j)
        for (int i = 0; i < n; ++i)
        {
            const float u = u0 + (i + 0.5f) * du;
            const float v = v0 + (j + 0.5f) * dv;
            if (u * u + v * v > 1.0f) continue;
            for (int c = 0; c < 3; ++c)
            {
                float x, y, w;
                if (!trace(u, v, c, x, y, w)) continue;
                // Only light that lands in the frame can be measured on a plate.
                if (std::fabs(x) > 0.5f || std::fabs(y) > half_h) continue;
                e[c] += w * dA;
                sw += w; sx += w * x; sy += w * y; sxx += w * x * x; syy += w * y * y;
                if (c == 1) ++ok_g;
            }
        }
    if (g_profile) { g_ns_fine += now_ns() - t0; g_traces_fine += 3LL * n * n; }
    if (sw <= 0) return false;
    out.a = p.surf_a; out.b = p.surf_b;
    out.cx = (float)(sx / sw);
    out.cy = (float)(sy / sw);
    out.sx = (float)std::sqrt(std::max(0.0, sxx / sw - (sx / sw) * (sx / sw)));
    out.sy = (float)std::sqrt(std::max(0.0, syy / sw - (sy / sw) * (sy / sw)));
    for (int c = 0; c < 3; ++c) out.e[c] = (float)(e[c] / 3.14159265) * boost;
    const float emean = (out.e[0] + out.e[1] + out.e[2]) / 3.0f;
    // Ellipse area (2 sigma radii), floored at a ~0.4%-of-width spot so
    // focused ghosts don't get infinite brightness.
    const float rx = std::max(2.0f * out.sx, 0.004f), ry = std::max(2.0f * out.sy, 0.004f);
    out.vis = emean / (3.14159265f * rx * ry);
    out.valid = (float)ok_g * dA / 3.14159265f;   // fraction of the full pupil
    return true;
}

// Quick measure for the library pass: as measure(), but green only, the
// patch search confined to `box` (from the paraxial estimate) with a C x C
// grid, then an n x n grid over the patch it finds.
bool measure_lite(const LensSystem& lens, const GhostPair& p, float boost, const Vec3f& dir,
                  int C, int n, float shw, float shh, float aspect, const Box& box, GhostFeat& out,
                  int* n_ok = nullptr, Box* patch = nullptr)
{
    const float front_R = lens.surfaces[0].semi_aperture;
    const float start_z = lens.surfaces[0].z - 20.0f;
    const float fx = 2.0f * shw, fy = 2.0f * shh * aspect, half_h = 0.5f / aspect;
    auto trace = [&](float u, float v, float& x, float& y, float& w) -> bool
    {
        Ray ray;
        ray.origin = Vec3f(u * front_R, v * front_R, start_z);
        ray.dir = dir;
        const TraceResult tr = trace_ghost_ray(ray, lens, p.surf_a, p.surf_b, 550.0f);
        if (!tr.valid || !(tr.weight > 0.0f)) return false;
        x = tr.position.x / fx; y = tr.position.y / fy; w = tr.weight;
        return std::isfinite(x) && std::isfinite(y) && std::fabs(x) < 50 && std::fabs(y) < 50;
    };
    const float bu = (box.u1 - box.u0) / C, bv = (box.v1 - box.v0) / C;
    float u0 = 2, u1 = -2, v0 = 2, v1 = -2;
    int hits = 0;
    for (int j = 0; j < C; ++j)
        for (int i = 0; i < C; ++i)
        {
            const float u = box.u0 + (i + 0.5f) * bu, v = box.v0 + (j + 0.5f) * bv;
            if (u * u + v * v > 1.0f) continue;
            float x, y, w;
            if (!trace(u, v, x, y, w)) continue;
            ++hits;
            u0 = std::min(u0, u); u1 = std::max(u1, u);
            v0 = std::min(v0, v); v1 = std::max(v1, v);
        }
    if (hits == 0) return false;
    u0 = std::max(-1.0f, u0 - bu); u1 = std::min(1.0f, u1 + bu);
    v0 = std::max(-1.0f, v0 - bv); v1 = std::min(1.0f, v1 + bv);
    if (patch) { patch->u0 = u0; patch->u1 = u1; patch->v0 = v0; patch->v1 = v1; }
    if (n_ok) *n_ok = 0;
    const float du = (u1 - u0) / n, dv = (v1 - v0) / n, dA = du * dv;
    double sw = 0, sx = 0, sy = 0, sxx = 0, syy = 0, e = 0;
    int ok = 0;
    for (int j = 0; j < n; ++j)
        for (int i = 0; i < n; ++i)
        {
            const float u = u0 + (i + 0.5f) * du, v = v0 + (j + 0.5f) * dv;
            if (u * u + v * v > 1.0f) continue;
            float x, y, w;
            if (!trace(u, v, x, y, w)) continue;
            if (std::fabs(x) > 0.5f || std::fabs(y) > half_h) continue;
            e += w * dA; sw += w; sx += w * x; sy += w * y; sxx += w * x * x; syy += w * y * y; ++ok;
        }
    if (sw <= 0) return false;
    out.a = p.surf_a; out.b = p.surf_b;
    out.cx = (float)(sx / sw); out.cy = (float)(sy / sw);
    out.sx = (float)std::sqrt(std::max(0.0, sxx / sw - (sx / sw) * (sx / sw)));
    out.sy = (float)std::sqrt(std::max(0.0, syy / sw - (sy / sw) * (sy / sw)));
    for (int c = 0; c < 3; ++c) out.e[c] = (float)(e / 3.14159265) * boost;
    const float rx = std::max(2.0f * out.sx, 0.004f), ry = std::max(2.0f * out.sy, 0.004f);
    out.vis = out.e[1] / (3.14159265f * rx * ry);
    out.valid = (float)ok * dA / 3.14159265f;
    if (n_ok) *n_ok = ok;
    return true;
}

// Cheap estimate for ranking: one green n x n pass over the whole pupil,
// no patch search.  Same features; e is green copied to R and B.
bool measure_cheap(const LensSystem& lens, const GhostPair& p, float boost,
                   const Vec3f& dir, int n, float shw, float shh, float aspect, GhostFeat& out,
                   const Box& box = Box())
{
    const float front_R = lens.surfaces[0].semi_aperture;
    const float start_z = lens.surfaces[0].z - 20.0f;
    const float fx = 2.0f * shw, fy = 2.0f * shh * aspect;
    const float half_h = 0.5f / aspect;
    const float du = (box.u1 - box.u0) / n, dv = (box.v1 - box.v0) / n, dA = du * dv;
    double sw = 0, sx = 0, sy = 0, sxx = 0, syy = 0, e = 0;
    int ok = 0;
    for (int j = 0; j < n; ++j)
        for (int i = 0; i < n; ++i)
        {
            const float u = box.u0 + (i + 0.5f) * du, v = box.v0 + (j + 0.5f) * dv;
            if (u * u + v * v > 1.0f) continue;
            Ray ray;
            ray.origin = Vec3f(u * front_R, v * front_R, start_z);
            ray.dir = dir;
            const TraceResult tr = trace_ghost_ray(ray, lens, p.surf_a, p.surf_b, 550.0f);
            if (!tr.valid || !(tr.weight > 0.0f)) continue;
            const float x = tr.position.x / fx, y = tr.position.y / fy, w = tr.weight;
            if (!std::isfinite(x) || !std::isfinite(y) || std::fabs(x) > 0.5f || std::fabs(y) > half_h) continue;
            e += w * dA; sw += w; sx += w * x; sy += w * y; sxx += w * x * x; syy += w * y * y; ++ok;
        }
    if (sw <= 0) return false;
    out.a = p.surf_a; out.b = p.surf_b;
    out.cx = (float)(sx / sw); out.cy = (float)(sy / sw);
    out.sx = (float)std::sqrt(std::max(0.0, sxx / sw - (sx / sw) * (sx / sw)));
    out.sy = (float)std::sqrt(std::max(0.0, syy / sw - (sy / sw) * (sy / sw)));
    for (int c = 0; c < 3; ++c) out.e[c] = (float)(e / 3.14159265) * boost;
    const float rx = std::max(2.0f * out.sx, 0.004f), ry = std::max(2.0f * out.sy, 0.004f);
    out.vis = out.e[1] / (3.14159265f * rx * ry);
    out.valid = (float)ok * dA / 3.14159265f;
    return true;
}

// The engine's pre-filter (ghost.cpp: estimate_ghost_intensity and
// estimate_ghost_spread, copied here so --prune can run them per pair, only
// for the ghosts it traces).  Keep in step with ghost.cpp.
bool engine_keep(const LensSystem& lens, int a, int b)
{
    if (std::fabs(lens.ior_before(a) - lens.surfaces[a].ior) < 0.001f ||
        std::fabs(lens.ior_before(b) - lens.surfaces[b].ior) < 0.001f)
        return false;
    const GhostConfig cfg;
    Ray ray;
    ray.origin = Vec3f(0, 0, lens.surfaces[0].z - 20.0f);
    ray.dir = Vec3f(0, 0, 1);
    float total = 0;
    for (int ch = 0; ch < 3; ++ch)
    {
        const TraceResult r = trace_ghost_ray(ray, lens, a, b, cfg.wavelengths[ch]);
        if (r.valid) total += r.weight;
    }
    return total / 3.0f >= cfg.min_intensity;
}

float engine_boost(const LensSystem& lens, int a, int b, float shw, float shh)
{
    const GhostConfig cfg;
    constexpr int G = 8;
    const float front_R = lens.surfaces[0].semi_aperture;
    const float start_z = lens.surfaces[0].z - 20.0f;
    float min_x = 1e30f, max_x = -1e30f, min_y = 1e30f, max_y = -1e30f;
    int valid_count = 0;
    for (int gy = 0; gy < G; ++gy)
        for (int gx = 0; gx < G; ++gx)
        {
            const float u = ((gx + 0.5f) / G) * 2.0f - 1.0f;
            const float v = ((gy + 0.5f) / G) * 2.0f - 1.0f;
            if (u * u + v * v > 1.0f) continue;
            Ray ray;
            ray.origin = Vec3f(u * front_R, v * front_R, start_z);
            ray.dir = Vec3f(0, 0, 1);
            const TraceResult res = trace_ghost_ray(ray, lens, a, b, cfg.wavelengths[1]);
            if (!res.valid) continue;
            min_x = std::min(min_x, res.position.x); max_x = std::max(max_x, res.position.x);
            min_y = std::min(min_y, res.position.y); max_y = std::max(max_y, res.position.y);
            ++valid_count;
        }
    if (valid_count < 2) return 1.0f;
    const float ghost_w = std::max(max_x - min_x, 0.01f), ghost_h = std::max(max_y - min_y, 0.01f);
    const float area_ratio = (ghost_w * ghost_h) / (2.0f * shw * 2.0f * shh);
    return std::clamp(area_ratio, 1.0f, cfg.max_area_boost);
}

// ---------------------------------------------------------------------------
// Paraxial (first-order) estimate of a ghost, for ranking the whole library
// in a few seconds.  Two paraxial rays per plane (x and y, so cylinders and
// torics are handled) follow the ghost's path: forward to B (reflect), back
// to A (reflect), forward to the sensor.  Everything is linear in the front
// height h and the field slope t, so each surface pass gives a constraint
// |p h + q t| <= semi-aperture; the patch of the pupil that gets through is
// sampled on an N x N grid inside the box those constraints allow.  Energy
// is the on-axis Fresnel weight (per wavelength) x the patch area, and the
// area boost is the engine's (ghost extent on axis / sensor area, 1-100).
// No aberrations: a ghost that focuses comes out as a sharp point, which the
// scorer's size floor (R_FLOOR) and the vis floor already limit.
// ---------------------------------------------------------------------------
struct ParaxPair
{
    int a = 0, b = 0;
    // Surface passes k = 0..K-1 live in the variant's flat buffer at
    // off + 5 k: p_x, q_x, p_y, q_y, semi-aperture (y = p h + q t).
    uint32_t off = 0, K = 0;
    float PX = 0, QX = 0, PY = 0, QY = 0;   // sensor
    float W[3] = { 0, 0, 0 };               // on-axis Fresnel weight R, G, B
    float boost = 0.0f;                     // 0 = not computed yet (see boost_of)
};

float curv_plane(const Surface& s, bool yplane)
{
    float r = s.radius;
    if (r == 0.0f) return 0.0f;
    switch (s.surface_type)
    {
    case SURF_CYLINDER_X: return yplane ? 1.0f / r : 0.0f;
    case SURF_CYLINDER_Y: return yplane ? 0.0f : 1.0f / r;
    case SURF_TORIC: return yplane ? (s.radius_y != 0.0f ? 1.0f / s.radius_y : 0.0f) : 1.0f / r;
    default: return 1.0f / r;
    }
}

// Paraxial ghost path for one plane.  Two rays: (h=1, t=0) and (h=0, t=1)
// at the first vertex.  Slopes are line slopes dy/dz; for a surface of
// curvature c the normal's slope is -c y, refraction keeps n (u - nu) and
// reflection mirrors u about nu.
bool parax_plane(const LensSystem& lens, int A, int B, bool yplane, float lambda,
                 std::vector<float>& P, std::vector<float>& Q, float& Ps, float& Qs)
{
    const int N = lens.num_surfaces();
    double y[2] = { 1, 0 }, u[2] = { 0, 1 };
    double z = lens.surfaces[0].z, n = 1.0;
    P.clear(); Q.clear();
    auto at = [&](int k)
    {
        const double dz = lens.surfaces[k].z - z;
        for (int r = 0; r < 2; ++r) y[r] += u[r] * dz;
        z = lens.surfaces[k].z;
        P.push_back((float)y[0]); Q.push_back((float)y[1]);
    };
    auto refract = [&](int k, double n2)
    {
        const double c = curv_plane(lens.surfaces[k], yplane);
        for (int r = 0; r < 2; ++r)
        {
            const double nu = -c * y[r];
            u[r] = nu + (n / n2) * (u[r] - nu);
        }
        n = n2;
    };
    auto reflect = [&](int k)
    {
        const double c = curv_plane(lens.surfaces[k], yplane);
        for (int r = 0; r < 2; ++r) u[r] = 2.0 * (-c * y[r]) - u[r];
    };
    for (int k = 0; k <= B; ++k)
    {
        at(k);
        if (k == B) reflect(k); else refract(k, lens.surfaces[k].ior_at(lambda));
    }
    for (int k = B - 1; k >= A; --k)
    {
        at(k);
        if (k == A) { reflect(k); n = lens.surfaces[A].ior_at(lambda); }
        else refract(k, lens.ior_before(k, lambda));
    }
    for (int k = A + 1; k < N; ++k) { at(k); refract(k, lens.surfaces[k].ior_at(lambda)); }
    const double dz = lens.sensor_z - z;
    Ps = (float)(y[0] + u[0] * dz); Qs = (float)(y[1] + u[1] * dz);
    return std::isfinite(Ps) && std::isfinite(Qs);
}

// On-axis Fresnel weight of the ghost path (as the engine's pre-filter: a
// central ray at normal incidence everywhere).
float parax_weight(const LensSystem& lens, int A, int B, float lambda)
{
    const int N = lens.num_surfaces();
    double w = 1.0, n = 1.0;
    for (int k = 0; k <= B; ++k)
    {
        const float n2 = lens.surfaces[k].ior_at(lambda);
        const float R = surface_reflectance(1.0f, (float)n, n2, lens.surfaces[k].coating, lambda);
        if (k == B) w *= R; else { w *= (1.0f - R); n = n2; }
    }
    for (int k = B - 1; k >= A; --k)
    {
        const float n2 = lens.ior_before(k, lambda);
        const float R = surface_reflectance(1.0f, (float)n, n2, lens.surfaces[k].coating, lambda);
        if (k == A) { w *= R; n = lens.surfaces[A].ior_at(lambda); }
        else { w *= (1.0f - R); n = n2; }
    }
    for (int k = A + 1; k < N; ++k)
    {
        const float n2 = lens.surfaces[k].ior_at(lambda);
        const float R = surface_reflectance(1.0f, (float)n, n2, lens.surfaces[k].coating, lambda);
        w *= (1.0f - R); n = n2;
    }
    return (float)w;
}

// Patch of the pupil (h in front-semi-aperture units, field slopes tx, ty)
// that passes every aperture; accumulates the in-frame samples.
struct ParaxAcc { double sw = 0, sx = 0, sy = 0, sxx = 0, syy = 0; double area = 0; double ext[4] = { 1e30, -1e30, 1e30, -1e30 }; };
void parax_patch(const ParaxPair& G, const float* buf, float front_R, float tx, float ty, int n,
                 float fx, float fy, float half_h, bool clip, ParaxAcc& acc, Box* box_out = nullptr)
{
    const float* C = buf + G.off;
    // Box from each pass, treated as |p h + q t| <= sa per plane.
    double lo[2] = { -1, -1 }, hi[2] = { 1, 1 };
    const size_t K = G.K;
    for (size_t k = 0; k < K; ++k)
    {
        const float* c = C + 5 * k;
        const double sa = c[4];
        if (!(sa > 0)) continue;
        const double p[2] = { c[0] * front_R, c[2] * front_R };
        const double q[2] = { c[1] * tx, c[3] * ty };
        for (int d = 0; d < 2; ++d)
        {
            if (std::fabs(p[d]) < 1e-9) { if (std::fabs(q[d]) > sa) { lo[d] = 1; hi[d] = -1; } continue; }
            double l = (-sa - q[d]) / p[d], h = (sa - q[d]) / p[d];
            if (l > h) std::swap(l, h);
            lo[d] = std::max(lo[d], l); hi[d] = std::min(hi[d], h);
        }
        if (lo[0] >= hi[0] || lo[1] >= hi[1]) return;
    }
    if (box_out) { box_out->u0 = (float)lo[0]; box_out->u1 = (float)hi[0]; box_out->v0 = (float)lo[1]; box_out->v1 = (float)hi[1]; }
    if (n <= 0) return;
    const double du = (hi[0] - lo[0]) / n, dv = (hi[1] - lo[1]) / n, dA = du * dv;
    for (int j = 0; j < n; ++j)
        for (int i = 0; i < n; ++i)
        {
            const double hu = lo[0] + (i + 0.5) * du, hv = lo[1] + (j + 0.5) * dv;
            if (hu * hu + hv * hv > 1.0) continue;
            bool ok = true;
            for (size_t k = 0; k < K && ok; ++k)
            {
                const float* c = C + 5 * k;
                const double sa = c[4];
                if (!(sa > 0)) continue;
                const double X = c[0] * front_R * hu + c[1] * tx;
                const double Y = c[2] * front_R * hv + c[3] * ty;
                ok = X * X + Y * Y <= sa * sa;
            }
            if (!ok) continue;
            const double X = (G.PX * front_R * hu + G.QX * tx) / fx;
            const double Y = (G.PY * front_R * hv + G.QY * ty) / fy;
            acc.ext[0] = std::min(acc.ext[0], X); acc.ext[1] = std::max(acc.ext[1], X);
            acc.ext[2] = std::min(acc.ext[2], Y); acc.ext[3] = std::max(acc.ext[3], Y);
            if (clip && (std::fabs(X) > 0.5 || std::fabs(Y) > half_h)) continue;
            acc.area += dA;
            acc.sw += 1; acc.sx += X; acc.sy += Y; acc.sxx += X * X; acc.syy += Y * Y;
        }
}

void parax_prepare(const LensSystem& lens, float shw, float shh, std::vector<ParaxPair>& out,
                   std::vector<float>& buf, bool lazy_boost)
{
    const int N = lens.num_surfaces();
    const float max_boost = GhostConfig().max_area_boost;
    const float lam[3] = { 650.0f, 550.0f, 450.0f };
    out.clear(); buf.clear();
    std::vector<float> px, qx, py, qy;
    for (int a = 0; a < N; ++a)
        for (int b = a + 1; b < N; ++b)
        {
            if (!engine_keep(lens, a, b)) continue;   // the engine's own pair filter
            ParaxPair G;
            G.a = a; G.b = b;
            for (int c = 0; c < 3; ++c) G.W[c] = parax_weight(lens, a, b, lam[c]);
            if (!parax_plane(lens, a, b, false, 550.0f, px, qx, G.PX, G.QX)) continue;
            if (!parax_plane(lens, a, b, true, 550.0f, py, qy, G.PY, G.QY)) continue;
            // Surface passes, in the same order as px: forward 0..b, back b-1..a, forward a+1..N-1.
            G.off = (uint32_t)buf.size();
            G.K = (uint32_t)px.size();
            size_t k = 0;
            auto put = [&](int s) {
                buf.insert(buf.end(), { px[k], qx[k], py[k], qy[k], lens.surfaces[s].semi_aperture });
                ++k;
            };
            for (int s = 0; s <= b; ++s) put(s);
            for (int s = b - 1; s >= a; --s) put(s);
            for (int s = a + 1; s < N; ++s) put(s);
            if (!lazy_boost)
            {
                // Area boost estimated paraxially: on-axis ghost extent / sensor area (mm).
                ParaxAcc on;
                parax_patch(G, buf.data(), lens.surfaces[0].semi_aperture, 0.0f, 0.0f, 8, 1.0f, 1.0f, 1e9f, false, on);
                G.boost = 1.0f;
                if (on.sw >= 2)
                {
                    const double gw = std::max(on.ext[1] - on.ext[0], 0.01), gh = std::max(on.ext[3] - on.ext[2], 0.01);
                    G.boost = (float)std::clamp(gw * gh / (4.0 * shw * shh), 1.0, (double)max_boost);
                }
            }
            out.push_back(G);
        }
}

bool parax_measure(const ParaxPair& G, const float* buf, float front_R, const Vec3f& dir, int n,
                   float shw, float shh, float aspect, GhostFeat& out)
{
    const float fx = 2.0f * shw, fy = 2.0f * shh * aspect, half_h = 0.5f / aspect;
    ParaxAcc acc;
    parax_patch(G, buf, front_R, dir.x / dir.z, dir.y / dir.z, n, fx, fy, half_h, true, acc);
    if (acc.sw <= 0) return false;
    out.a = G.a; out.b = G.b;
    out.cx = (float)(acc.sx / acc.sw); out.cy = (float)(acc.sy / acc.sw);
    // A sampled box of a sharp ghost has zero spread: floor at one cell.
    out.sx = (float)std::sqrt(std::max(0.0, acc.sxx / acc.sw - (double)out.cx * out.cx));
    out.sy = (float)std::sqrt(std::max(0.0, acc.syy / acc.sw - (double)out.cy * out.cy));
    const double frac = acc.area / 3.14159265;
    for (int c = 0; c < 3; ++c) out.e[c] = (float)(G.W[c] * frac) * G.boost;
    const float emean = (out.e[0] + out.e[1] + out.e[2]) / 3.0f;
    const float rx = std::max(2.0f * out.sx, 0.004f), ry = std::max(2.0f * out.sy, 0.004f);
    out.vis = emean / (3.14159265f * rx * ry);
    out.valid = (float)frac;
    return true;
}

} // namespace

int main(int argc, char** argv)
{
    float fov = 0.0f, aspect = 1.896f;   // 1.896 ~ DCI 4K / Alexa 35 open-ish
    int grid = 24, top = 40;
    std::vector<Light> lights;
    std::vector<std::string> files;
    for (int i = 1; i < argc; ++i)
    {
        std::string a = argv[i];
        if (a == "--fov" && i + 1 < argc) fov = (float)atof(argv[++i]);
        else if (a == "--aspect" && i + 1 < argc) aspect = (float)atof(argv[++i]);
        else if (a == "--grid" && i + 1 < argc) grid = atoi(argv[++i]);
        else if (a == "--top" && i + 1 < argc) top = atoi(argv[++i]);
        else if (a == "--profile") g_profile = true;
        else if (a == "--progress") g_progress = true;
        else if (a == "--pupil-box") g_pupil_box = true;
        else if (a == "--paraxial" && i + 1 < argc) g_paraxial = atoi(argv[++i]);
        else if (a == "--hybrid" && i + 1 < argc) g_hybrid = atoi(argv[++i]);
        else if (a == "--hybrid-exact") g_hybrid_exact = true;
        else if (a == "--hybrid-fine-low" && i + 1 < argc) g_hybrid_fine_low = atoi(argv[++i]);
        else if (a == "--hybrid-gate" && i + 1 < argc) g_hybrid_gate = (float)atof(argv[++i]);
        else if (a == "--hybrid-zoom" && i + 1 < argc) g_hybrid_zoom = atoi(argv[++i]);
        else if (a == "--hybrid-fallback" && i + 1 < argc) g_hybrid_fallback = (float)atof(argv[++i]);
        else if (a == "--hybrid-retry" && i + 1 < argc) g_hybrid_retry = atoi(argv[++i]);
        else if (a == "--unsure-mult" && i + 1 < argc) g_unsure_mult = (float)atof(argv[++i]);
        else if (a == "--hybrid-mark") g_hybrid_mark = true;
        else if (a == "--hybrid-drop") g_hybrid_mark = true, g_hybrid_mark_keep = false;
        else if (a == "--hybrid-full" && i + 1 < argc) g_hybrid_full = atoi(argv[++i]);
        else if (a == "--hybrid-fine" && i + 1 < argc) g_hybrid_fine = atoi(argv[++i]);
        else if (a == "--prune" && i + 1 < argc) g_prune = (float)atof(argv[++i]);
        else if (a == "--prune-safety" && i + 1 < argc) g_prune_safety = (float)atof(argv[++i]);
        else if (a == "--cheap" && i + 1 < argc) g_cheap = atoi(argv[++i]);
        else if (a == "--full" && i + 1 < argc) g_full = atoi(argv[++i]);
        else if (a == "--full-ratio" && i + 1 < argc) g_full_ratio = (float)atof(argv[++i]);
        else if (a == "--coarse" && i + 1 < argc) g_coarse = std::max(8, atoi(argv[++i]));
        else if (a == "--light" && i + 1 < argc)
        {
            Light l{};
            if (sscanf(argv[++i], "%f,%f,%f", &l.x, &l.y, &l.fnum) >= 2) lights.push_back(l);
        }
        else if (a == "--list" && i + 1 < argc)
        {
            FILE* f = fopen(argv[++i], "r");
            char buf[4096];
            while (f && fgets(buf, sizeof buf, f))
            {
                std::string s(buf);
                while (!s.empty() && (s.back() == '\n' || s.back() == '\r')) s.pop_back();
                if (!s.empty()) files.push_back(s);
            }
            if (f) fclose(f);
        }
        else files.push_back(a);
    }
    if (lights.empty()) lights = { { 0.25f, 0.12f, 0.0f }, { -0.30f, 0.08f, 0.0f } };
    if (files.empty())
    {
        fprintf(stderr, "usage: %s [--fov DEG] [--aspect W/H] [--grid N] [--coarse N] [--top K (0 = all)] "
                        "[--light x,y[,fnum]]... [--list FILE] lens.lens...\n", argv[0]);
        return 2;
    }

    // Work is split into (lens, light) jobs, and for a full trace of few
    // lenses also into chunks of ghost pairs, so a single-lens check uses
    // every core too.  Output is identical to a serial run.
    struct Variant
    {
        LensSystem lens; std::vector<GhostPair> pairs; std::vector<float> boosts; float fnum_used = 0;
        std::vector<ParaxPair> px; std::vector<float> pbuf;
        std::unique_ptr<std::atomic<float>[]> boost;   // engine area boost per px entry, 0 = not yet
        float shw = 0, shh = 0;
    };
    const bool lazy = g_hybrid > 0 || g_prune > 0;
    auto prep_parax = [&](Variant& V, float shw, float shh)
    {
        V.shw = shw; V.shh = shh;
        parax_prepare(V.lens, shw, shh, V.px, V.pbuf, lazy);
        V.boost.reset(new std::atomic<float>[V.px.size()]);
        for (size_t i = 0; i < V.px.size(); ++i) V.boost[i] = 0.0f;
    };
    // The engine's area boost for one ghost, computed the first time a job needs it.
    auto boost_of = [&](const Variant& V, size_t i) -> float
    {
        float b = V.boost[i].load(std::memory_order_relaxed);
        if (b <= 0.0f)
        {
            b = lazy ? engine_boost(V.lens, V.px[i].a, V.px[i].b, V.shw, V.shh) : V.px[i].boost;
            V.boost[i].store(b, std::memory_order_relaxed);
        }
        return b;
    };
    struct LensJob
    {
        bool ok = false;
        std::string head;
        float th = 0, shw = 0, shh = 0;
        std::vector<Variant> var;     // [0] = the file's own stop
        std::vector<int> light_var;   // per light: index into var
    };
    const int nt = std::max(1u, std::thread::hardware_concurrency());
    auto parallel = [&](size_t n, const std::function<void(size_t)>& fn)
    {
        std::atomic<size_t> next{0};
        auto run = [&]() { for (size_t k; (k = next++) < n;) { fn(k); ++g_done; } };
        std::vector<std::thread> th;
        for (int t = 1; t < std::min<int>(nt, (int)n); ++t) th.emplace_back(run);
        run();
        for (auto& t : th) t.join();
    };

    // --progress: "progress <done> <total>" on stderr every quarter second
    // (lens setups, then (lens, light) jobs), for the Nuke node's progress bar.
    std::atomic<bool> finished{false};
    std::thread reporter;
    if (g_progress)
    {
        g_total = files.size() * (1 + lights.size());
        reporter = std::thread([&]() {
            while (!finished)
            {
                fprintf(stderr, "progress %lld %lld\n", (long long)g_done.load(), (long long)g_total.load());
                fflush(stderr);
                for (int i = 0; i < 25 && !finished; ++i) std::this_thread::sleep_for(std::chrono::milliseconds(10));
            }
        });
    }
    struct StopReporter { std::atomic<bool>& f; std::thread& t; ~StopReporter() { f = true; if (t.joinable()) t.join(); } } stop_reporter{ finished, reporter };

    std::vector<LensJob> jobs(files.size());
    parallel(files.size(), [&](size_t fi)
    {
        LensJob& J = jobs[fi];
        LensSystem lens;
        if (!lens.load(files[fi].c_str()) || lens.num_surfaces() < 2 || lens.focal_length <= 0)
        {
            J.head = "{\"file\":\"" + json_escape(files[fi]) + "\",\"error\":\"load\"}";
            return;
        }
        float f_h = fov;
        if (f_h <= 0.0f)   // natural field on a Super 35 width, desqueezed
            f_h = 2.0f * std::atan(12.445f * lens.squeeze / lens.focal_length) * 180.0f / 3.14159265f;
        f_h = std::clamp(f_h, 1.0f, 170.0f);
        J.th = std::tan(f_h * 0.5f * 3.14159265f / 180.0f);
        J.shw = lens.focal_length * J.th / lens.squeeze;
        J.shh = lens.focal_length * J.th / aspect;
        GhostConfig cfg;
        J.var.emplace_back();
        J.var[0].lens = lens;
        long long tf = g_profile ? now_ns() : 0;
        if (g_paraxial > 0 || g_prune > 0 || g_hybrid > 0) prep_parax(J.var[0], J.shw, J.shh);
        else filter_ghost_pairs(lens, J.shw, J.shh, cfg, J.var[0].pairs, J.var[0].boosts);
        // Lenses re-stopped for lights that ask for an f-number (one per
        // distinct f-number; a lens without a stop keeps its own).
        std::vector<std::pair<float, int>> by_fnum;
        for (const Light& L : lights)
        {
            int v = 0;
            if (L.fnum > 0.0f)
            {
                auto it = std::find_if(by_fnum.begin(), by_fnum.end(), [&](const auto& q) { return q.first == L.fnum; });
                if (it != by_fnum.end()) v = it->second;
                else
                {
                    Variant S;
                    S.lens = lens;
                    if (set_fnumber(S.lens, L.fnum, &S.fnum_used))
                    {
                        if (g_paraxial > 0 || g_prune > 0 || g_hybrid > 0) prep_parax(S, J.shw, J.shh);
                        else filter_ghost_pairs(S.lens, J.shw, J.shh, cfg, S.pairs, S.boosts);
                        J.var.push_back(std::move(S));
                        v = (int)J.var.size() - 1;
                    }
                    by_fnum.push_back({ L.fnum, v });
                }
            }
            J.light_var.push_back(v);
        }
        if (g_profile) g_ns_filter += now_ns() - tf;
        size_t np = (g_paraxial > 0 || g_prune > 0 || g_hybrid > 0) ? J.var[0].px.size() : J.var[0].pairs.size();
        J.head = "{\"file\":\"" + json_escape(files[fi]) + "\",\"name\":\"" +
                 json_escape(lens.name) + "\",\"f\":" + std::to_string(lens.focal_length) +
                 ",\"squeeze\":" + std::to_string(lens.squeeze) +
                 ",\"fov\":" + std::to_string(f_h) +
                 ",\"nsurf\":" + std::to_string(lens.num_surfaces()) +
                 ",\"npairs\":" + std::to_string(np) + ",\"lights\":[";
        J.ok = true;
    });

    // (lens, light, chunk) jobs.
    const size_t NL = lights.size();
    size_t chunks = 1;
    if (g_cheap <= 0 && g_paraxial <= 0 && g_prune <= 0 && g_hybrid <= 0)
    {
        const size_t units = files.size() * NL;
        chunks = std::max<size_t>(1, std::min<size_t>(64, (4 * (size_t)nt + units - 1) / units));
    }
    std::vector<std::vector<GhostFeat>> res(files.size() * NL * chunks);
    g_total = files.size() + res.size();
    parallel(res.size(), [&](size_t k)
    {
        const size_t fi = k / (NL * chunks), li = (k / chunks) % NL, ch = k % chunks;
        const LensJob& J = jobs[fi];
        if (!J.ok) return;
        const Variant& V = J.var[J.light_var[li]];
        // Light position (frame widths) -> field angle, as make_optics.
        const float ax = std::atan(lights[li].x * 2.0f * J.th);
        const float ay = std::atan(lights[li].y * 2.0f * J.th);   // y in widths too
        const float bx = std::tan(ax), by = std::tan(ay);
        const float inv = 1.0f / std::sqrt(bx * bx + by * by + 1.0f);
        const Vec3f dir(bx * inv, by * inv, inv);
        const LensSystem& L = V.lens;
        const std::vector<GhostPair>& P = V.pairs;
        const std::vector<float>& B = V.boosts;
        std::vector<GhostFeat>& g = res[k];
        Box pbox;
        const int stop = stop_index(L);
        const bool have_box = g_pupil_box && pupil_box(L, dir, pbox);
        const Box whole;
        auto box_for = [&](const GhostPair& gp) -> const Box& {
            return (have_box && gp.surf_b >= stop) ? pbox : whole;
        };
        if (g_hybrid > 0)
        {
            // Quick library estimate: the paraxial path finds where on the
            // front surface the ghost's light gets through; real (green) rays
            // on a small grid there measure it.  Boost is the paraxial one.
            const float front_R = L.surfaces[0].semi_aperture;
            const float fxm = 2.0f * J.shw, fym = 2.0f * J.shh * aspect;
            std::vector<char> unsure;   // measured with too few rays: its brightness may be far off
            int n_boxed = 0, n_found = 0;
            // Paraxial boxes first: with the on-axis Fresnel weight, the box
            // area gives a rough energy that decides which ghosts are worth
            // a closer look when the first rays find too little (--hybrid-gate).
            std::vector<Box> boxes(V.px.size());
            std::vector<float> pe(V.px.size(), 0.0f);
            float pe_max = 0.0f;
            for (size_t gi = 0; gi < V.px.size(); ++gi)
            {
                ParaxAcc acc;
                Box& b = boxes[gi];
                b.u0 = 2; b.u1 = -2;
                parax_patch(V.px[gi], V.pbuf.data(), front_R, dir.x / dir.z, dir.y / dir.z, 0, fxm, fym, 0.5f / aspect, false, acc, &b);
                if (b.u1 > b.u0 && b.v1 > b.v0)
                {
                    pe[gi] = V.px[gi].W[1] * (b.u1 - b.u0) * (b.v1 - b.v0);
                    pe_max = std::max(pe_max, pe[gi]);
                }
            }
            for (size_t gi = 0; gi < V.px.size(); ++gi)
            {
                const bool worth = g_hybrid_gate <= 0.0f || pe[gi] * g_hybrid_gate >= pe_max;
                const ParaxPair& G = V.px[gi];
                // Energies scale with the engine's area boost: measure with 1, scale after.
                auto add = [&](GhostFeat f, bool few = false) {
                    const float bst = boost_of(V, gi);
                    for (float& e : f.e) e *= bst;
                    f.vis *= bst;
                    g.push_back(f);
                    unsure.push_back(few);
                };
                Box b = boxes[gi];
                const bool box_ok = b.u1 > b.u0 && b.v1 > b.v0;
                if (!box_ok) continue;
                ++n_boxed;
                // 25 % margin each side: the real patch is not exactly the paraxial one.
                const float mu = 0.25f * (b.u1 - b.u0) + 0.02f, mv = 0.25f * (b.v1 - b.v0) + 0.02f;
                b.u0 = std::max(-1.0f, b.u0 - mu); b.u1 = std::min(1.0f, b.u1 + mu);
                b.v0 = std::max(-1.0f, b.v0 - mv); b.v1 = std::min(1.0f, b.v1 + mv);
                GhostFeat gf;
                int nok = 0;
                Box patch;
                const GhostPair gp{ G.a, G.b };
                const int fine = worth || g_hybrid_fine_low <= 0 ? g_hybrid_fine : g_hybrid_fine_low;
                bool got = measure_lite(L, gp, 1.0f, dir, g_hybrid, fine, J.shw, J.shh, aspect, b, gf, &nok, &patch);
                // Nothing found: the real patch can be a sliver of the
                // paraxial box (wide-angle and compact lenses).  Look again,
                // finer, up to --hybrid-retry rays across.
                for (int c2 = 2 * g_hybrid; !got && worth && c2 <= g_hybrid_retry; c2 *= 2)
                {
                    if (g_profile) ++g_pairs_hit;
                    got = measure_lite(L, gp, 1.0f, dir, c2, g_hybrid_fine, J.shw, J.shh, aspect, b, gf, &nok, &patch);
                }
                // Too few rays to trust its size (a sliver of a patch, or a
                // ghost mostly outside the frame): zoom in on the patch found.
                if (got) ++n_found;
                if (nok < 6 && g_hybrid_zoom > 0 && worth && got && patch.u1 > patch.u0)
                {
                    // A few rays only: zoom in on the patch they found.
                    if (g_profile) ++g_pairs_hit;
                    GhostFeat zf;
                    int zn = 0;
                    if (measure_lite(L, gp, 1.0f, dir, g_hybrid_zoom, g_hybrid_zoom, J.shw, J.shh, aspect, patch, zf, &zn) && zn > nok)
                        gf = zf, nok = zn;
                }
                if (nok < 6 && g_hybrid_mark)
                {
                    // Too few rays to trust its size: report it, flagged (valid < 0).
                    if (got && g_hybrid_mark_keep) { gf.valid = -std::max(gf.valid, 1e-6f); add(gf); }
                    continue;
                }
                if (nok < 6 && g_hybrid_exact)
                {
                    if (g_profile) ++g_pairs_hit;
                    if (measure(L, gp, 1.0f, dir, grid, J.shw, J.shh, aspect, gf)) add(gf);
                    continue;
                }
                if (nok < 6 && patch.u1 > patch.u0)
                {
                    if (g_profile) ++g_pairs_hit;
                    if (measure_lite(L, gp, 1.0f, dir, 8, 8, J.shw, J.shh, aspect, patch, gf, &nok)) { add(gf, nok < 6); continue; }
                }
                if (got) add(gf, nok < 6);
            }
            if (g_hybrid_fallback > 0.0f && n_boxed > 0 && 1.0f - (float)n_found / n_boxed > g_hybrid_fallback)
            {
                // The paraxial path misses too many ghosts of this lens
                // (fisheyes, ultra-wides): trace every pair in full instead.
                g.clear();
                for (size_t gi = 0; gi < V.px.size(); ++gi)
                {
                    GhostFeat gf;
                    if (measure(L, GhostPair{ V.px[gi].a, V.px[gi].b }, boost_of(V, gi), dir, grid, J.shw, J.shh, aspect, gf))
                        g.push_back(gf);
                }
                return;
            }
            if (g_hybrid_full > 0)
            {
                // Then trace in full the ghosts that decide the score: the
                // g_hybrid_full brightest and any within g_full_ratio of the
                // brightest (by the estimate).
                // Greedy: always trace the brightest ghost not yet traced, and
                // stop once g_hybrid_full traced ghosts are brighter than every
                // estimate left and those are under 1/g_full_ratio of the
                // brightest traced one.  Estimates that were too bright (a
                // sliver of rays) drop out as they are traced.
                // A few-ray estimate can be off either way: rank it as if
                // g_unsure_mult brighter.
                std::vector<char> done(g.size(), 0);
                auto key = [&](size_t q) { return unsure[q] ? g[q].vis * g_unsure_mult : g[q].vis; };
                float top_vis = 0.0f;
                for (;;)
                {
                    size_t r = g.size();
                    for (size_t q = 0; q < g.size(); ++q)
                        if (!done[q] && (r == g.size() || key(q) > key(r))) r = q;
                    if (r == g.size() || !(key(r) > 0.0f)) break;
                    int above = 0;
                    for (size_t q = 0; q < g.size(); ++q)
                        if (done[q] && g[q].vis >= key(r)) ++above;
                    if (above >= g_hybrid_full && key(r) * g_full_ratio < top_vis) break;
                    size_t gi = 0;
                    while (gi < V.px.size() && !(V.px[gi].a == g[r].a && V.px[gi].b == g[r].b)) ++gi;
                    GhostFeat gf;
                    if (measure(L, GhostPair{ g[r].a, g[r].b }, boost_of(V, gi), dir, grid, J.shw, J.shh, aspect, gf))
                        g[r] = gf;
                    else
                        g[r].vis = 0.0f, g[r].e[0] = g[r].e[1] = g[r].e[2] = 0.0f;   // no light in the full trace
                    done[r] = 1;
                    top_vis = std::max(top_vis, g[r].vis);
                }
                g.erase(std::remove_if(g.begin(), g.end(), [](const GhostFeat& q) { return !(q.vis > 0.0f); }), g.end());
            }
            return;
        }
        if (g_prune > 0)
        {
            // Rank every ghost by its paraxial brightness, then trace them in
            // full, brightest first, until the estimate (allowed to be off by
            // g_prune_safety) can no longer reach 1/g_prune of the brightest
            // ghost found so far that the scorer would count (not in the
            // light's glare, not a wash, not part of the streak).
            std::vector<std::pair<float, size_t>> order;
            for (size_t gi = 0; gi < V.px.size(); ++gi)
            {
                GhostFeat pf;
                if (parax_measure(V.px[gi], V.pbuf.data(), L.surfaces[0].semi_aperture, dir, 8, J.shw, J.shh, aspect, pf))
                    order.push_back({ pf.vis, gi });
            }
            std::sort(order.begin(), order.end(), [](const auto& p, const auto& q) { return p.first > q.first; });
            float peak = 0.0f;
            const float lx = lights[li].x, ly = lights[li].y;
            for (const auto& o : order)
            {
                if (peak > 0.0f && o.first * g_prune_safety * g_prune < peak) break;
                const ParaxPair& G = V.px[o.second];
                const GhostPair gp{ G.a, G.b };
                GhostFeat gf;
                if (!measure(L, gp, boost_of(V, o.second), dir, grid, J.shw, J.shh, aspect, gf))
                    continue;
                g.push_back(gf);
                const float sx = std::max(gf.sx, 0.0015f), sy = std::max(gf.sy, 0.0015f);
                const bool seen = std::sqrt(sx * sy) < 0.25f &&
                                  std::hypot(gf.cx - lx, gf.cy - ly) > 0.08f &&
                                  !(sx / sy > 4.0f && std::fabs(gf.cy - ly) < 0.03f);
                if (seen) peak = std::max(peak, gf.vis);
            }
            return;
        }
        if (g_paraxial > 0)
        {
            for (const ParaxPair& G : V.px)
            {
                GhostFeat gf;
                if (parax_measure(G, V.pbuf.data(), L.surfaces[0].semi_aperture, dir, g_paraxial, J.shw, J.shh, aspect, gf)) g.push_back(gf);
            }
            return;
        }
        if (g_cheap > 0)
        {
            std::vector<std::pair<GhostFeat, size_t>> cg;
            for (size_t pi = 0; pi < P.size(); ++pi)
            {
                GhostFeat gf;
                if (measure_cheap(L, P[pi], B[pi], dir, g_cheap, J.shw, J.shh, aspect, gf, box_for(P[pi]))) cg.push_back({ gf, pi });
            }
            std::sort(cg.begin(), cg.end(), [](const auto& p, const auto& q) { return p.first.vis > q.first.vis; });
            for (size_t r = 0; r < cg.size(); ++r)
            {
                GhostFeat gf;
                if ((int)r < g_full || cg[r].first.vis * g_full_ratio >= cg[0].first.vis)
                {
                    const size_t pi = cg[r].second;
                    if (measure(L, P[pi], B[pi], dir, grid, J.shw, J.shh, aspect, gf, box_for(P[pi]))) g.push_back(gf);
                }
                else g.push_back(cg[r].first);
            }
            return;
        }
        const size_t a = P.size() * ch / chunks, b = P.size() * (ch + 1) / chunks;
        for (size_t pi = a; pi < b; ++pi)
        {
            GhostFeat gf;
            if (measure(L, P[pi], B[pi], dir, grid, J.shw, J.shh, aspect, gf, box_for(P[pi]))) g.push_back(gf);
        }
    });

    char buf[512];
    for (size_t fi = 0; fi < files.size(); ++fi)
    {
        const LensJob& J = jobs[fi];
        std::string s = J.head;
        if (J.ok)
        {
            for (size_t li = 0; li < NL; ++li)
            {
                std::vector<GhostFeat> g;
                for (size_t ch = 0; ch < chunks; ++ch)
                {
                    const auto& r = res[(fi * NL + li) * chunks + ch];
                    g.insert(g.end(), r.begin(), r.end());
                }
                std::stable_sort(g.begin(), g.end(), [](const GhostFeat& p, const GhostFeat& q) { return p.vis > q.vis; });
                if (top > 0 && (int)g.size() > top) g.resize(top);
                const Variant& V = J.var[J.light_var[li]];
                snprintf(buf, sizeof buf, "%s{\"lx\":%.4f,\"ly\":%.4f,\"fnum\":%.3g,\"ghosts\":[",
                         li ? "," : "", lights[li].x, lights[li].y, J.light_var[li] ? V.fnum_used : 0.0f);
                s += buf;
                for (size_t q = 0; q < g.size(); ++q)
                {
                    const GhostFeat& e = g[q];
                    snprintf(buf, sizeof buf,
                             "%s[%d,%d,%.5f,%.5f,%.5f,%.5f,%.4g,%.4g,%.4g,%.4g,%.3f]", q ? "," : "",
                             e.a, e.b, e.cx, e.cy, e.sx, e.sy, e.e[0], e.e[1], e.e[2], e.vis, e.valid);
                    s += buf;
                }
                s += "]}";
            }
            s += "]}";
        }
        printf("%s\n", s.c_str());
    }
    if (g_profile)
        fprintf(stderr, "profile: filter %.2f s, coarse %.2f s (%lld traces), fine %.2f s (%lld traces), "
                        "pair-lights %lld (%lld with light through)\n",
                g_ns_filter * 1e-9, g_ns_coarse * 1e-9, (long long)g_traces_coarse, g_ns_fine * 1e-9,
                (long long)g_traces_fine, (long long)g_pairs, (long long)g_pairs_hit);
    return 0;
}
