"""Scene and local luminance guides for the built-in HDR mapping filters."""

from __future__ import annotations


DIFFUSE = "adaptive_diffuse"
SPECULAR = "adaptive_specular"
BRANCHES = (DIFFUSE, SPECULAR)


def _smoothstep(lo: float, hi: float, value: float) -> float:
    x = min(1.0, max(0.0, (value - lo) / (hi - lo)))
    return x * x * (3.0 - 2.0 * x)


def target_nits(y: float, r: float, g: float, b: float, params: dict, branch: str) -> float:
    """The two PQ endpoints of the mix. r/g/b are nonlinear SDR, y is linear."""
    specular = branch == SPECULAR
    lift = 0.20 if specular else 0.06
    base = params["base_nits"] * y * (1.0 + lift * (1.0 - y) / (1.0 + 20.0 * y))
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
    """GLSL counterpart to target_nits, with the same constants and smooth shoulder."""
    lift, strength = (0.20, 1.0) if branch == SPECULAR else (0.06, 0.14)
    return f"""    vec3 s = clamp(c.rgb, 0.0, 1.0);
    float skin = smoothstep(-0.025, 0.045, s.r-s.g) * smoothstep(-0.050, 0.015, s.g-s.b)
               * smoothstep(0.005, 0.090, s.r-s.b);
    float t = clamp((y - {params['knee']:.6f}) / {1.0 - params['knee']:.6f}, 0.0, 1.0);
    float shoulder = t*t*t*(4.0 - 3.0*t);
    float tn = {params['base_nits']:.6f} * y * (1.0 + {lift:.6f} * (1.0-y) / (1.0+20.0*y))
             + {params['boost_nits'] * strength:.6f} * shoulder * (1.0 - 0.90*skin);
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
