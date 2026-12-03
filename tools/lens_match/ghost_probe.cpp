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
// ============================================================================

#include "ghost.h"
#include "lens.h"
#include "trace.h"

#include <algorithm>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <thread>
#include <vector>

namespace {

int g_coarse = 48;   // --coarse: pupil search grid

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

bool measure(const LensSystem& lens, const GhostPair& p, float boost,
             const Vec3f& dir, int n, float shw, float shh, float aspect, GhostFeat& out)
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
    float u0 = 2, u1 = -2, v0 = 2, v1 = -2;
    int hits = 0;
    for (int j = 0; j < C; ++j)
        for (int i = 0; i < C; ++i)
        {
            const float u = ((i + 0.5f) / C) * 2.0f - 1.0f;
            const float v = ((j + 0.5f) / C) * 2.0f - 1.0f;
            if (u * u + v * v > 1.0f) continue;
            float x, y, w;
            if (!trace(u, v, 1, x, y, w) && !trace(u, v, 0, x, y, w) && !trace(u, v, 2, x, y, w))
                continue;
            ++hits;
            u0 = std::min(u0, u); u1 = std::max(u1, u);
            v0 = std::min(v0, v); v1 = std::max(v1, v);
        }
    if (hits == 0) return false;
    const float cell = 2.0f / C;
    u0 = std::max(-1.0f, u0 - cell); u1 = std::min(1.0f, u1 + cell);
    v0 = std::max(-1.0f, v0 - cell); v1 = std::min(1.0f, v1 + cell);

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

    std::vector<std::string> out(files.size());
    const int nt = std::max(1u, std::thread::hardware_concurrency());
    auto work = [&](int t)
    {
        for (size_t fi = t; fi < files.size(); fi += nt)
        {
            LensSystem lens;
            if (!lens.load(files[fi].c_str()) || lens.num_surfaces() < 2 || lens.focal_length <= 0)
            {
                out[fi] = "{\"file\":\"" + json_escape(files[fi]) + "\",\"error\":\"load\"}";
                continue;
            }
            float f_h = fov;
            if (f_h <= 0.0f)   // natural field on a Super 35 width, desqueezed
                f_h = 2.0f * std::atan(12.445f * lens.squeeze / lens.focal_length) * 180.0f / 3.14159265f;
            f_h = std::clamp(f_h, 1.0f, 170.0f);
            const float th = std::tan(f_h * 0.5f * 3.14159265f / 180.0f);
            const float shw = lens.focal_length * th / lens.squeeze;
            const float shh = lens.focal_length * th / aspect;

            GhostConfig cfg;
            std::vector<GhostPair> pairs;
            std::vector<float> boosts;
            filter_ghost_pairs(lens, shw, shh, cfg, pairs, boosts);
            // Lenses re-stopped for lights that ask for an f-number.
            float cur_fnum = 0.0f, got_fnum = 0.0f;
            LensSystem stopped;
            std::vector<GhostPair> spairs;
            std::vector<float> sboosts;

            std::string s = "{\"file\":\"" + json_escape(files[fi]) + "\",\"name\":\"" +
                            json_escape(lens.name) + "\",\"f\":" + std::to_string(lens.focal_length) +
                            ",\"squeeze\":" + std::to_string(lens.squeeze) +
                            ",\"fov\":" + std::to_string(f_h) +
                            ",\"nsurf\":" + std::to_string(lens.num_surfaces()) +
                            ",\"npairs\":" + std::to_string(pairs.size()) + ",\"lights\":[";
            char buf[512];
            for (size_t li = 0; li < lights.size(); ++li)
            {
                // Light position (frame widths) -> field angle, as make_optics.
                const float ax = std::atan(lights[li].x * 2.0f * th);
                const float ay = std::atan(lights[li].y * 2.0f * th);   // y in widths too
                const float bx = std::tan(ax), by = std::tan(ay);
                const float inv = 1.0f / std::sqrt(bx * bx + by * by + 1.0f);
                const Vec3f dir(bx * inv, by * inv, inv);
                const float N = lights[li].fnum;
                bool use_stopped = false;
                if (N > 0.0f)
                {
                    if (N != cur_fnum)
                    {
                        stopped = lens;
                        if (set_fnumber(stopped, N, &got_fnum))
                        {
                            spairs.clear(); sboosts.clear();
                            filter_ghost_pairs(stopped, shw, shh, cfg, spairs, sboosts);
                            cur_fnum = N;
                        }
                        else cur_fnum = -1.0f;
                    }
                    use_stopped = cur_fnum > 0.0f;
                }
                const LensSystem& L = use_stopped ? stopped : lens;
                const std::vector<GhostPair>& P = use_stopped ? spairs : pairs;
                const std::vector<float>& B = use_stopped ? sboosts : boosts;
                std::vector<GhostFeat> g;
                for (size_t pi = 0; pi < P.size(); ++pi)
                {
                    GhostFeat gf;
                    if (measure(L, P[pi], B[pi], dir, grid, shw, shh, aspect, gf)) g.push_back(gf);
                }
                std::sort(g.begin(), g.end(), [](const GhostFeat& p, const GhostFeat& q) { return p.vis > q.vis; });
                if (top > 0 && (int)g.size() > top) g.resize(top);
                snprintf(buf, sizeof buf, "%s{\"lx\":%.4f,\"ly\":%.4f,\"fnum\":%.3g,\"ghosts\":[",
                         li ? "," : "", lights[li].x, lights[li].y, use_stopped ? got_fnum : 0.0f);
                s += buf;
                for (size_t k = 0; k < g.size(); ++k)
                {
                    const GhostFeat& q = g[k];
                    snprintf(buf, sizeof buf,
                             "%s[%d,%d,%.5f,%.5f,%.5f,%.5f,%.4g,%.4g,%.4g,%.4g,%.3f]", k ? "," : "",
                             q.a, q.b, q.cx, q.cy, q.sx, q.sy, q.e[0], q.e[1], q.e[2], q.vis, q.valid);
                    s += buf;
                }
                s += "]}";
            }
            s += "]}";
            out[fi] = s;
        }
    };
    std::vector<std::thread> th;
    for (int t = 1; t < nt; ++t) th.emplace_back(work, t);
    work(0);
    for (auto& t : th) t.join();
    for (auto& s : out) printf("%s\n", s.c_str());
    return 0;
}
