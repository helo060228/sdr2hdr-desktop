"""Scene and local luminance guides for the built-in HDR mapping filters."""

from __future__ import annotations


DIFFUSE = "adaptive_diffuse"
SPECULAR = "adaptive_specular"
BRANCHES = (DIFFUSE, SPECULAR)
CONTRAST = 0.12
PIVOT = 0.22


def _smoothstep(lo: float, hi: float, value: float) -> float:
    x = min(1.0, max(0.0, (value - lo) / (hi - lo)))
    return x * x * (3.0 - 2.0 * x)


def target_nits(y: float, r: float, g: float, b: float, params: dict, branch: str) -> float:
    """The two PQ endpoints of the mix. r/g/b are nonlinear SDR, y is linear."""
    specular = branch == SPECULAR
    lift = 0.20 if specular else 0.06
    # Gently expand contrast around mid-grey, tapering to zero at black and white.
    gain = lift / (1.0 + 20.0 * y) + CONTRAST * (y - PIVOT)
    base = params["base_nits"] * y * (1.0 + (1.0 - y) * gain)
    if y <= params["knee"]:
        return base
    # Soft warm-colour mask, not a face detector. Avoid hard hue or brightness cutoffs.
    skin = (_smoothstep(-0.025, 0.045, r - g) * _smoothstep(-0.050, 0.015, g - b)
            * _smoothstep(0.005, 0.090, r - b))
    t = min(1.0, (y - params["knee"]) / (1.0 - params["knee"]))
    shoulder = t ** 3 * (4.0 - 3.0 * t)
    strength = 1.0 if specular else 0.14
    return base + params["boost_nits"] * strength * shoulder * (1.0 - 0.90 * skin)


def shader_mapping(params: dict, branch: str) -> str:
    """Generate either a single fallback curve or both endpoints for the GPU mixer."""
    if branch == "adaptive":
        lift, strength, dtype = "vec2(0.06, 0.20)", "vec2(0.14, 1.0)", "vec2"
    elif branch == SPECULAR:
        lift, strength, dtype = "0.20", "1.0", "float"
    else:
        lift, strength, dtype = "0.06", "0.14", "float"
    return f"""    vec3 s = clamp(c.rgb, 0.0, 1.0);
    float skin = smoothstep(-0.025, 0.045, s.r-s.g) * smoothstep(-0.050, 0.015, s.g-s.b)
               * smoothstep(0.005, 0.090, s.r-s.b);
    float t = clamp((y - {params['knee']:.6f}) / {1.0 - params['knee']:.6f}, 0.0, 1.0);
    float shoulder = t*t*t*(4.0 - 3.0*t);
    {dtype} gain = {lift} / (1.0+20.0*y) + {CONTRAST} * (y - {PIVOT});
    {dtype} tn = {params['base_nits']:.6f} * y * (1.0 + (1.0-y) * gain)
             + {params['boost_nits']:.6f} * {strength} * shoulder * (1.0 - 0.90*skin);
"""


def guide_shader(matrix: str) -> str:
    """Keep all intermediate textures small. MAIN supplies full-range nonlinear RGB."""
    luma = "0.299, 0.587, 0.114" if matrix in ("bt470bg", "smpte170m") else "0.2126, 0.7152, 0.0722"
    return f"""//!HOOK MAIN
//!BIND HOOKED
//!SAVE AREALUMA
//!WIDTH 320
//!HEIGHT 180
//!COMPONENTS 1
vec4 hook() {{
    // Average each area before decimation. At 1080p / UHD each bilinear
    // sample covers a 2x2 pixel block, including fine repeating patterns.
    vec2 cells = vec2(320.0, 180.0);
    vec2 taps = clamp(ceil(HOOKED_size / (2.0 * cells)), 1.0, 12.0);
    vec2 stepUV = 1.0 / (cells * taps);
    vec2 origin = HOOKED_pos - 0.5 * (taps - 1.0) * stepUV;
    vec3 sum = vec3(0.0);
    for (int j = 0; j < int(taps.y); ++j)
        for (int i = 0; i < int(taps.x); ++i)
            sum += HOOKED_tex(origin + vec2(i, j) * stepUV).rgb;
    return vec4(clamp(dot(sum, vec3({luma})) / (taps.x * taps.y), 0.0, 1.0));
}}

""" + _GUIDE_PASSES


# Approximate the two-step recursive Gaussian used by gblur. Bilinear reads
# combine adjacent taps. Dilation extends bright areas to avoid a rim at edges.
_GUIDE_PASSES = """//!HOOK MAIN
//!BIND AREALUMA
//!SAVE GUIDE
//!WIDTH 64
//!HEIGHT 36
//!COMPONENTS 1
vec4 hook() {
    // Three bilinear taps per axis integrate five adjacent texels.
    const float weights[3] = float[](0.4, 0.2, 0.4);
    float sum = 0.0;
    for (int j = 0; j < 3; ++j)
        for (int i = 0; i < 3; ++i)
            sum += weights[i] * weights[j] * AREALUMA_texOff(1.5 * vec2(i-1, j-1)).r;
    return vec4(sum);
}

//!HOOK MAIN
//!BIND GUIDE
//!SAVE TILEAVG
//!WIDTH 8
//!HEIGHT 6
//!COMPONENTS 1
vec4 hook() {
    float sum = 0.0;
    for (int j = -1; j <= 1; ++j)
        for (int i = 0; i < 4; ++i)
            sum += GUIDE_texOff(vec2(2*i-3, 2*j)).r;
    return vec4(sum / 12.0);
}

//!HOOK MAIN
//!BIND TILEAVG
//!SAVE FRAMEAVG
//!WIDTH 1
//!HEIGHT 1
//!COMPONENTS 1
vec4 hook() {
    float sum = 0.0;
    for (int j = -1; j <= 1; ++j)
        for (int i = 0; i < 4; ++i)
            sum += TILEAVG_texOff(vec2(2*i-3, 2*j)).r;
    return vec4(sum / 12.0);
}

//!HOOK MAIN
//!BIND GUIDE
//!SAVE SMOOTH
//!WIDTH 64
//!HEIGHT 36
//!COMPONENTS 1
vec4 hook() {
    const float offsets[7] = float[](-5.3066, -3.3197, -1.3528, 0.0, 1.3528, 3.3197, 5.3066);
    const float weights[7] = float[](0.014975, 0.071624, 0.278308, 0.270186, 0.278308, 0.071624, 0.014975);
    float sum = 0.0;
    for (int j = 0; j < 7; ++j)
        for (int i = 0; i < 7; ++i)
            sum += weights[i] * weights[j] * GUIDE_texOff(vec2(offsets[i], offsets[j])).r;
    return vec4(sum);
}

//!HOOK MAIN
//!BIND SMOOTH
//!SAVE EXPANDED
//!WIDTH 64
//!HEIGHT 36
//!COMPONENTS 1
vec4 hook() {
    float peak = 0.0;
    for (int j = -3; j <= 3; ++j)
        for (int i = -3; i <= 3; ++i)
            peak = max(peak, SMOOTH_texOff(vec2(i, j)).r);
    return vec4(peak);
}

//!HOOK MAIN
//!BIND EXPANDED
//!BIND FRAMEAVG
//!SAVE HDRMIX
//!WIDTH 64
//!HEIGHT 36
//!COMPONENTS 1
vec4 hook() {
    const float weights[3] = float[](0.142, 0.716, 0.142);
    float nearY = 0.0;
    for (int j = 0; j < 3; ++j)
        for (int i = 0; i < 3; ++i)
            nearY += weights[j] * weights[i] * EXPANDED_texOff(1.116 * vec2(i-1, j-1)).r;
    float guide = mix(nearY, FRAMEAVG_tex(vec2(0.5)).r, 0.30);
    return vec4(1.0 - smoothstep(45.0 / 255.0, 215.0 / 255.0, guide));
}

"""


def mix_filter(diffuse: str, specular: str, width: int, height: int, source_range: str) -> str:
    """Mix two synchronized 10-bit PQ images according to the SDR surroundings.

    A low-resolution area average avoids amplifying individual compression errors.
    'A' is a blurred neighbourhood and 'B' is the frame mean. The same scalar
    must reach all three maskedmerge planes, including the subsampled chroma.
    """
    return (
        "split=3[soft][spot][guide];"
        f"[soft]{diffuse},format=yuv420p10le[a];"
        f"[spot]{specular},format=yuv420p10le[b];"
        f"[guide]scale=64:36:flags=area:in_range={source_range}:out_range=full,format=gray,"
        "split[local][global];"
        # Extend the blurred support of broad highlights to their edges. Without
        # this, the dark background around a white wall creates a bright rim.
        "[local]gblur=sigma=2:steps=2,dilation,dilation,dilation,gblur=sigma=0.65[near];"
        "[global]scale=1:1:flags=area,scale=64:36:flags=neighbor[mean];"
        "[near][mean]blend=all_expr='0.7*A+0.3*B',"
        "lut=y='st(0,clip((215-val)/170,0,1));255*ld(0)*ld(0)*(3-2*ld(0))',"
        "mergeplanes=format=yuv444p:map0p=0:map1p=0:map2p=0,"
        f"scale={width}:{height}:flags=bilinear:in_range=full:out_range=full,"
        # Only change the tags. Otherwise FFmpeg may insert an RGB/range conversion
        # and turn the three equal 0..1023 weights into different luma/chroma masks.
        "format=yuv420p10le,setsar=1,"
        "setparams=range=limited:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc[weight];"
        "[a][b][weight]maskedmerge=planes=7,"
        "setparams=range=limited:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"
    )


def compare_filter(processed: str, p: dict, width: int, height: int) -> str:
    """Put the original 240-nit reference and the actual conversion on one PQ timeline."""
    return (
        "split[original][process];"
        f"[original]zscale=w={width}:h={height}:filter=bilinear:pin={p['primaries']}:"
        f"tin=bt470m:min={p['matrix']}:rin={p['range']}:t=linear:p=bt709:m=gbr:r=full,"
        "format=gbrpf32le,zscale=pin=bt709:tin=linear:min=gbr:rin=full:"
        "p=bt2020:t=smpte2084:m=bt2020nc:r=limited:npl=240,format=yuv420p10le,setsar=1[left];"
        f"[process]{processed},format=yuv420p10le[right];"
        "[left][right]hstack=inputs=2:shortest=1,setsar=1,"
        "setparams=range=limited:color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc"
    )
