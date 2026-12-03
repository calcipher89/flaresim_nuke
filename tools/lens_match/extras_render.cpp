// flaresim_extras_render: render the CPU-side flare layers (haze, starburst
// with rays and ring, light on the lens dirt) of one light exactly as the
// Nuke node draws them, without Nuke.  Used by the look fitter
// (tools/lens_match/fit_look.py) to try knob values quickly.
//
//   flaresim_extras_render --size 1920,800 --fov 54.8 --light 956.9,249
//       [--light-rgb 1,1,1] [--intensity 8] --layer haze|starburst|dirt
//       [knob=value ...] -o out.raw
//
// --light is in pixels, y down from the top of the picture (as an image
// viewer shows it); it is snapped to the nearest pixel as the node does.  Knob names are the node's / a look's knob names
// (haze_gain, haze_tint=r,g,b, starburst_reach, rays_seed, ...); unknown
// names are an error.  The output is float32, 3 planes (R, G, B), rows top
// to bottom: numpy.fromfile(p, numpy.float32).reshape(3, h, w).
// "dirt" is the light reaching the lens dirt; multiply it by the dirt image.
//
// The node maps Light Colour x Source Intensity (default 8) to the light's
// value, so --light-rgb is the node's Light Colour.
#include "extras.h"

#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <functional>
#include <map>
#include <string>
#include <vector>

using namespace flaresim;

namespace {

[[noreturn]] void die(const std::string& m)
{
    std::fprintf(stderr, "flaresim_extras_render: %s\n", m.c_str());
    std::exit(2);
}

std::vector<float> floats(const std::string& s)
{
    std::vector<float> v;
    const char* p = s.c_str();
    while (*p) {
        char* end = nullptr;
        float f = std::strtof(p, &end);
        if (end == p) die("bad number list '" + s + "'");
        v.push_back(f);
        p = end;
        if (*p == ',') ++p;
    }
    return v;
}

using Setter = std::function<void(ExtrasConfig&, const std::vector<float>&)>;

std::map<std::string, Setter> knob_table()
{
    std::map<std::string, Setter> t;
    auto f1 = [&](const char* n, float ExtrasConfig::*m) {
        t[n] = [m, n](ExtrasConfig& c, const std::vector<float>& v) {
            if (v.size() != 1) die(std::string(n) + " takes one value");
            c.*m = v[0];
        };
    };
    auto i1 = [&](const char* n, int ExtrasConfig::*m) {
        t[n] = [m, n](ExtrasConfig& c, const std::vector<float>& v) {
            if (v.size() != 1) die(std::string(n) + " takes one value");
            c.*m = (int)std::lround(v[0]);
        };
    };
    auto f3 = [&](const char* n, float (ExtrasConfig::*m)[3]) {
        t[n] = [m, n](ExtrasConfig& c, const std::vector<float>& v) {
            if (v.size() != 3) die(std::string(n) + " takes r,g,b");
            for (int i = 0; i < 3; ++i) (c.*m)[i] = v[i];
        };
    };
    f1("haze_gain", &ExtrasConfig::haze_gain);
    f1("haze_radius", &ExtrasConfig::haze_radius);
    i1("haze_passes", &ExtrasConfig::haze_passes);
    f1("haze_shape", &ExtrasConfig::haze_shape);
    f3("haze_tint", &ExtrasConfig::haze_tint);
    f1("haze_aspect", &ExtrasConfig::haze_aspect);
    f3("haze_core_tint", &ExtrasConfig::haze_core_tint);
    f1("starburst_gain", &ExtrasConfig::starburst_gain);
    f1("starburst_scale", &ExtrasConfig::starburst_scale);
    f3("starburst_tint", &ExtrasConfig::starburst_tint);
    f1("starburst_fringe", &ExtrasConfig::starburst_fringe);
    f1("starburst_softness", &ExtrasConfig::starburst_softness);
    f1("starburst_reach", &ExtrasConfig::starburst_reach);
    f1("rays_gain", &ExtrasConfig::rays_gain);
    i1("rays_count", &ExtrasConfig::rays_count);
    f1("rays_length", &ExtrasConfig::rays_length);
    f1("rays_width", &ExtrasConfig::rays_width);
    f1("rays_spread", &ExtrasConfig::rays_spread);
    f1("rays_angle", &ExtrasConfig::rays_angle);
    i1("rays_seed", &ExtrasConfig::rays_seed);
    f3("rays_tint", &ExtrasConfig::rays_tint);
    f1("ring_gain", &ExtrasConfig::ring_gain);
    f1("ring_radius", &ExtrasConfig::ring_radius);
    f1("ring_aspect", &ExtrasConfig::ring_aspect);
    f1("ring_width", &ExtrasConfig::ring_width);
    f1("ring_rainbow", &ExtrasConfig::ring_rainbow);
    f1("ring_arc", &ExtrasConfig::ring_arc);
    f1("ring_angle", &ExtrasConfig::ring_angle);
    f3("ring_tint", &ExtrasConfig::ring_tint);
    f1("ring_streaks", &ExtrasConfig::ring_streaks);
    i1("ring_streak_count", &ExtrasConfig::ring_streak_count);
    f1("ring_streak_width", &ExtrasConfig::ring_streak_width);
    f1("ring_jitter", &ExtrasConfig::ring_jitter);
    f1("ring_jitter_size", &ExtrasConfig::ring_jitter_size);
    i1("aperture_blades", &ExtrasConfig::aperture_blades);
    f1("aperture_rotation", &ExtrasConfig::aperture_rotation);
    f1("dirt_gain", &ExtrasConfig::dirt_gain);
    f1("dirt_spread", &ExtrasConfig::dirt_spread);
    return t;
}

} // namespace

int main(int argc, char** argv)
{
    int w = 1920, h = 800;
    float fov = 54.8f, lx = -1, ly = -1, intensity = 8.0f;
    float rgb[3] = { 1, 1, 1 };
    std::string layer, out;
    ExtrasConfig c;
    const auto table = knob_table();
    bool have_light = false;

    for (int i = 1; i < argc; ++i) {
        std::string a = argv[i];
        auto next = [&]() -> std::string {
            if (i + 1 >= argc) die(a + " needs a value");
            return argv[++i];
        };
        if (a == "--size") {
            auto v = floats(next());
            if (v.size() != 2) die("--size W,H");
            w = (int)v[0]; h = (int)v[1];
        } else if (a == "--fov") fov = std::strtof(next().c_str(), nullptr);
        else if (a == "--light") {
            auto v = floats(next());
            if (v.size() != 2) die("--light x,y");
            lx = v[0]; ly = v[1]; have_light = true;
        } else if (a == "--light-rgb") {
            auto v = floats(next());
            if (v.size() != 3) die("--light-rgb r,g,b");
            for (int k = 0; k < 3; ++k) rgb[k] = v[k];
        } else if (a == "--intensity") intensity = std::strtof(next().c_str(), nullptr);
        else if (a == "--layer") layer = next();
        else if (a == "-o") out = next();
        else {
            auto eq = a.find('=');
            if (eq == std::string::npos) die("unknown argument '" + a + "'");
            auto it = table.find(a.substr(0, eq));
            if (it == table.end()) die("unknown knob '" + a.substr(0, eq) + "'");
            it->second(c, floats(a.substr(eq + 1)));
        }
    }
    if (!have_light || out.empty() || w < 2 || h < 2)
        die("usage: --size W,H --fov DEG --light X,Y --layer haze|starburst|dirt [knob=value ...] -o out.raw");
    if (layer != "haze" && layer != "starburst" && layer != "dirt")
        die("--layer must be haze, starburst or dirt");

    ExtrasFrame fr;
    fr.buf_w = fr.fmt_w = w;
    fr.buf_h = fr.fmt_h = h;
    fr.tan_half_h = std::tan(fov * (float)M_PI / 360.0f);
    fr.tan_half_v = fr.tan_half_h * h / w;
    fr.diag = std::sqrt((float)w * w + (float)h * h);

    // The node's Manual XY snaps the light to the nearest pixel (FlareSim.cpp),
    // in its own y-up coordinates.
    lx = std::round(lx);
    const float by = std::round(h - ly);   // buffer y is up from the bottom
    BrightPixel bp;
    bp.angle_x = std::atan((lx - w * 0.5f) / w * 2 * fr.tan_half_h);
    bp.angle_y = std::atan((by - h * 0.5f) / h * 2 * fr.tan_half_v);
    bp.r = rgb[0] * intensity; bp.g = rgb[1] * intensity; bp.b = rgb[2] * intensity;

    // Only the requested layer.
    if (layer != "haze") c.haze_gain = 0;
    if (layer != "starburst") { c.starburst_gain = 0; c.rays_gain = 0; c.ring_gain = 0; }
    if (layer != "dirt") c.dirt_gain = 0;
    else if (c.dirt_gain <= 0) c.dirt_gain = 1;

    FlareExtras fx;
    fx.compute(c, fr, { bp });

    FILE* f = std::fopen(out.c_str(), "wb");
    if (!f) die("cannot write " + out);
    std::vector<float> row(w);
    for (int ch = 0; ch < 3; ++ch)
        for (int y = h - 1; y >= 0; --y) {
            std::fill(row.begin(), row.end(), 0.0f);
            if (layer == "haze" && fx.has_haze()) fx.add_haze_row(ch, y, 0, w, row.data());
            if (layer == "starburst" && fx.has_starburst()) fx.add_starburst_row(ch, y, 0, w, row.data());
            if (layer == "dirt" && fx.has_dirt()) fx.add_dirt_light_row(ch, y, 0, w, row.data());
            if (std::fwrite(row.data(), 4, w, f) != (size_t)w) die("write failed: " + out);
        }
    std::fclose(f);
    return 0;
}
