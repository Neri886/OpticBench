"""Few-pupil, sequential ray tracing in the meridional (Z, Y) plane."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from time import perf_counter
from typing import Any

import numpy as np

from .compiler import GLASS_ALIASES, expand_element_surfaces, flip_surfaces_segment_wise, normalize_material
from .models import BenchSpec, SurfaceSegment
from .zemax_service import _compute_spec_sha256


# SCHOTT optical catalog (refractiveindex.info); B, C pairs with C in µm².
_SELLMEIER = {
    "N-BK7": (0.30, 2.5, (1.03961212, .00600069867, .231792344, .0200179144, 1.01046945, 103.560653)),
    "N-SF11": (.37, 2.5, (1.73759695, .013188707, .313747346, .0623068142, 1.89878101, 155.23629)),
    "SF11": (.39, 2.5, (1.73848403, .0136068604, .311168974, .0615960463, 1.17490871, 121.922711)),
    "N-SF5": (.37, 2.5, (1.52481889, .011254756, .187085527, .0588995392, 1.42729015, 129.141675)),
    "SF5": (.35, 2.5, (1.46141885, .0111826126, .247713019, .0508594669, .949995832, 112.041888)),
    "N-SF2": (.365, 2.5, (1.47343127, .0109019098, .163681849, .0585683687, 1.36920899, 127.404933)),
    "SF2": (.35, 2.5, (1.40301821, .0105795466, .231767504, .0493226978, .939056586, 112.405955)),
    "N-SF6": (.37, 2.5, (1.77931763, .0133714182, .338149866, .0617533621, 2.08734474, 174.01759)),
    "SF6": (.37, 2.5, (1.72448482, .0134871947, .390104889, .0569318095, 1.04572858, 118.557185)),
    "N-F2": (.365, 2.5, (1.39757037, .00995906143, .159201403, .0546931752, 1.2686543, 119.248346)),
    "F2": (.32, 2.5, (1.34533359, .00997743871, .209073176, .0470450767, .937357162, 111.886764)),
    "N-LAK22": (.31, 2.5, (1.14229781, .00585778594, .535138441, .0198546147, 1.04088385, 100.834017)),
    "N-BAF10": (.35, 2.5, (1.5851495, .00926681282, .143559385, .0424489805, 1.08521269, 105.613573)),
    "N-SK16": (.31, 2.5, (1.34317774, .00704687339, .241144399, .0229005, .994317969, 92.7508526)),
    "N-LAF2": (.35, 2.5, (1.80984227, .0101711622, .15729555, .0442431765, 1.0930037, 100.687748)),
    "N-LASF9": (.365, 2.5, (2.00029547, .0121426017, .298926886, .0538736236, 1.80691843, 156.530829)),
    # CDGM optical glass catalog: use its dispersion, not the nearest Schott equivalent.
    "H-K9L": (.302, 2.325, (.614555251, .0145987884, .656775017, .00287769588, 1.02699346, 107.653051)),
    "H-ZF52": (.4047, 2.325, (.409982615, .0621421199, 2.37517176, 185.055134, 1.83913582, .0136093459)),
    # Malitson (silica, CaF2, sapphire); Dodge (MgF2); Li (LiF); Salzberg & Villa (Si); Connolly et al. (ZnSe).
    "SILICA": (.21, 6.7, (.6961663, .0684043**2, .4079426, .1162414**2, .8974794, 9.896161**2)),
    "CAF2": (.23, 9.7, (.5675888, .050263605**2, .4710914, .1003909**2, 3.8484723, 34.649040**2)),
    "SAPPHIRE": (.26, 5.5, (1.4313493, .0726631**2, .65054713, .1193242**2, 5.3414021, 18.028251**2)),
    "MGF2": (.20, 7.0, (.48755108, .04338408**2, .39875031, .09461442**2, 2.3120353, 23.793604**2)),
    "LIF": (.19, 6.0, (.92549, .07376**2, 6.96747, 32.79**2)),
    "SILICON": (1.36, 11.0, (10.6684293, .301516485**2, .0030434748, 1.13475115**2, 1.54133408, 1104.0**2)),
    "ZNSE": (.54, 18.2, (4.45813734, .200859853**2, .467216334, .391371166**2, 2.89566290, 47.1362108**2)),
}
# Verified (nd, Vd) dispersion constants for major SCHOTT / OHARA / CDGM / HOYA / polymer catalog glasses.
_CAUCHY_GLASSES: dict[str, tuple[float, float]] = {
    "S-BSL7": (1.51633, 64.14), "N-SF10": (1.72828, 28.53), "SF10": (1.72825, 28.41),
    "B270": (1.52300, 58.77), "S-TIM22": (1.64769, 33.79), "N-K5": (1.52249, 59.48),
    "N-SK11": (1.56384, 60.80), "N-SSK8": (1.61773, 49.83), "S-LAH64": (1.78800, 47.37),
    "N-BAK4": (1.56883, 55.98), "BAF2": (1.56970, 49.44), "L-BAL35": (1.58913, 61.15),
    "N-SF56": (1.78470, 26.10), "F4": (1.62005, 36.36), "N-SF57": (1.84666, 23.78),
    "N-LASF44": (1.80420, 46.50), "N-SF8": (1.68894, 31.31), "N-BAK1": (1.57250, 57.55),
    "S-BAH11": (1.66672, 48.33), "POLYCARB": (1.58476, 27.86), "POLYSTYR": (1.59048, 30.87),
    "E48R": (1.53052, 51.79), "N-FK5": (1.48749, 70.41), "N-PSK53A": (1.61800, 63.39),
    "BAFN11": (1.66672, 48.42), "N-SK2": (1.60738, 56.65), "S-TIH53": (1.84666, 23.78),
    "N-SF15": (1.69892, 30.20), "SF15": (1.69895, 30.07), "SSK4A": (1.61765, 55.14),
    "S-LAH79": (2.00330, 28.27), "D263TECO": (1.52330, 54.52), "N-BASF64": (1.70400, 39.38),
    "F1": (1.60342, 38.01), "SK5": (1.58913, 61.27), "N-SF66": (1.92286, 20.88),
    "H-ZBAF52": (1.67003, 47.20), "SSKN8": (1.61772, 49.77), "N-SSK2": (1.62229, 53.27),
    "S-LAL54": (1.65100, 56.16), "S-TIH6": (1.80518, 25.43), "S-NSL5": (1.52249, 59.84),
    "BAF5": (1.60562, 43.89), "H-LAF10LA": (1.78800, 47.49), "TAC4": (1.73400, 51.05),
    "S-TIH4": (1.75520, 27.51), "S-LAL8": (1.71299, 53.87), "N-LAK14": (1.69680, 55.41),
    "H-ZF2": (1.67270, 32.17), "N-SF4": (1.75513, 27.38), "SF4": (1.75520, 27.58),
    "H-BAK7": (1.56883, 56.04), "H-LAK2A": (1.69211, 54.54), "H-ZLAF55C": (1.83481, 42.71),
    "H-ZF6": (1.75520, 27.53), "BALKN3": (1.51849, 60.26), "N-SF1": (1.71736, 29.62),
    "BACD9": (1.61405, 55.12), "H-ZK3": (1.58913, 61.25), "H-ZF52A": (1.84667, 23.79),
    "FK5": (1.48749, 70.41), "S-TIL25": (1.58144, 40.75), "S-BAL12": (1.53996, 59.46),
    "S-NPH3": (1.95906, 17.47), "FN11": (1.62096, 36.18), "F3": (1.61659, 36.63),
    "LASFN30": (1.80318, 46.38), "N-LAK10": (1.72003, 50.62), "D-ZK3M": (1.58913, 61.25),
    "D-ZLAF52LA_M": (1.81000, 40.90), "D-ZLAF52LAM": (1.81000, 40.90),
    "H-LAK54_MOLD": (1.73400, 51.47), "ECO550": (1.60265, 60.64),
    "ECO550_E": (1.60265, 60.64), "ECO550M": (1.60265, 60.64),
    "BD2": (2.60000, 12.00), "SF12": (1.64831, 33.84), "BAK2": (1.53996, 59.71),
    "K3": (1.51823, 58.90), "H-ZF4": (1.72825, 28.41),
}
_ALIASES = {
    **GLASS_ALIASES,
    "FS": "SILICA", "BK7": "N-BK7", "LAK22": "N-LAK22", "BAF10": "N-BAF10",
    "BAFN10": "N-BAF10", "N-SF6HT": "N-SF6", "SFL6": "N-SF6", "SFL57": "N-SF57",
    "SFL56": "N-SF56", "F2HT": "F2", "LAKN22": "N-LAK22", "LASFN9": "N-LASF9",
    "SF8": "N-SF8", "BAK4": "N-BAK4", "SK11": "N-SK11",
}
# Adachi & Taguchi: real index near the ZnSe absorption edge (absorption itself is not traced).
_ZNSE_UV = (
    (.35015, 2.9247), (.37005, 2.9085), (.38042, 2.9039), (.39810, 2.8767), (.40005, 2.8901),
    (.40503, 2.9577), (.42073, 2.9005), (.44006, 2.8701), (.45866, 2.7966), (.46257, 2.8512),
    (.46654, 2.9398), (.47059, 2.9221), (.47470, 2.8821), (.48031, 2.8383),
)
_MODEL_GLASS = re.compile(r"(model|custom|ideal)\s*(?::\s*([^()]+)|\(\s*([^()]+)\s*\))", re.I)
_PUPILS = {
    5: (-1.0, -.5, 0.0, .5, 1.0),
    7: (-1.0, -.5, -.001, 0.0, .001, .5, 1.0),
    9: (-1.0, -.75, -.5, -.001, 0.0, .001, .5, .75, 1.0),
}
_PROFILE = np.linspace(-1.0, 1.0, 25).tolist()
_EPS = 1e-11


def _cauchy(n: float, v: float, wave: float, ref: float, blue: float, red: float) -> float:
    b = (n - 1) / v / (blue**-2 - red**-2)
    return n + b * (wave**-2 - ref**-2)


def glass_refractive_index(material: str | None, wave_um: float) -> tuple[float, bool]:
    """Return (real index, approximate), tagging aliases/extrapolations when appropriate."""
    name = " ".join((material or "").upper().split())
    name = _ALIASES.get(name, name)
    if name in ("", "AIR"):
        return 1.0, False
    if not math.isfinite(wave_um) or wave_um <= 0:
        return 1.5168, True
    try:
        if name in _SELLMEIER:
            lo, hi, bc = _SELLMEIER[name]
            # Do not extrapolate across a resonance; return the nearest fitted edge.
            w = max(lo, min(hi, wave_um))
            # Marple bridges the IR fit toward the absorption edge where Snell is only a preview.
            if name == "ZNSE" and wave_um < lo:
                edge, n_edge = _ZNSE_UV[-1]
                if wave_um < edge:
                    knots, n = zip(*_ZNSE_UV)
                    return float(np.interp(wave_um, knots, n)), True
                w2 = wave_um**2
                marple = math.sqrt(4 + 1.90*w2/(w2-.113))
                offset = n_edge-math.sqrt(4 + 1.90*edge**2/(edge**2-.113))
                return marple + offset*(lo-wave_um)/(lo-edge), True
            # Glass fits may be extrapolated a little into the UV, with an approximation flag.
            w2 = (wave_um if .35 <= wave_um < lo else w)**2
            n2 = 1 + sum(bc[i] * w2 / (w2 - bc[i+1]) for i in range(0, len(bc), 2))
            return math.sqrt(n2), w != wave_um
        if name == "GERMANIUM":
            # Icenogle / Li (2.0-14.0 µm IR Sellmeier fit).
            w = max(2.0, min(14.0, wave_um))
            w2 = w * w
            n2 = 9.28156 + 6.72880 * w2 / (w2 - 0.44105) + 0.21307 * w2 / (w2 - 3870.1)
            return math.sqrt(n2), w != wave_um
        if name in _CAUCHY_GLASSES:
            nd, vd = _CAUCHY_GLASSES[name]
            w = max(0.35, min(2.0, wave_um))
            n = _cauchy(nd, vd, w, 0.5875618, 0.4861327, 0.6562725)
            return (n, not (0.38 <= wave_um <= 1.2)) if math.isfinite(n) and n >= 1.0 else (nd, True)
        if name == "WATER":
            # IAPWS R9-97 at 20 °C, 998.2 kg/m³.
            w2 = (max(.2, min(2.5, wave_um)) / .589)**2
            rho, temp = .9982, 293.15 / 273.15
            a = rho * (.244257733 + .00974634476*rho - .00373234996*temp
                       + .000268678472*w2*temp + .00158920570/w2
                       + .00245934259/(w2 - .2292020**2) + .900704920/(w2 - 5.432937**2)
                       - .0166626219*rho*rho)
            return math.sqrt((1 + 2*a) / (1 - a)), not .2 <= wave_um <= 1.9
        if name == "GLYCEROL":
            # Jakubczyk et al., two-pole Sellmeier fit at 20 °C.
            w2 = max(.32, min(2.0, wave_um))**2
            n2 = 1.6062 + .0622*w2/(w2 - 7.99) + .53803*w2/(w2 - .0181)
            return math.sqrt(n2), not .39 <= wave_um <= 1.07
        if name == "PMMA":
            # Extended Schott fit; outside the fitted band the index is only an estimate.
            w2 = max(.35, min(2.0, wave_um))**2
            q = 1 / w2
            n2 = 2.18645820 - .000244753480*w2 + q*(.0141557870 + q*(-.000443297810
                 + q*(.0000776642590 - q*.00000299363820)))
            return math.sqrt(n2), not .42 <= wave_um <= 1.62
        if name == "IMMOIL_ISO8036":
            # ISO specifies n_e and V_e, not an oil-specific dispersion curve.
            return _cauchy(1.518, 43, max(.35, min(2.0, wave_um)), .546074, .479991, .643847), True
        match = _MODEL_GLASS.fullmatch(name)
        if match:
            values = [float(v) for v in (match[2] or match[3]).split(",")]
            if 1 <= len(values) <= 2 and all(map(math.isfinite, values)) and 1 <= values[0] <= 5:
                nd, vd = values[0], values[1] if len(values) == 2 else 0.0
                if match[1] == "IDEAL":
                    return nd, False
                n = _cauchy(nd, vd, wave_um, .5875618, .4861327, .6562725) if vd > 0 else nd
                return (n, True) if math.isfinite(n) and n >= 1 else (nd, True)
    except (ValueError, OverflowError, ZeroDivisionError):
        pass
    return 1.5168, True


@dataclass(slots=True)
class _Surface:
    # The sag frame follows the surface pose, not the direction of propagation.
    z: float
    y: float
    co: float
    si: float
    c: float
    conic_term: float
    coeffs: tuple[tuple[int, float], ...]
    tilt: float
    focal: float | None
    semi: float | None
    n: float
    mirror: bool
    surf_type: str
    material: str | None

    def point(self, z: float, y: float) -> tuple[float, float]:
        return (self.z + self.co*z + self.si*y, self.y - self.si*z + self.co*y)

    def sag(self, y: float) -> tuple[float, float] | None:
        rad = 1 - self.conic_term*y*y
        if rad < -_EPS:
            return None
        root = math.sqrt(max(0.0, rad))
        z = self.c*y*y / (1 + root)
        slope = self.c*y / max(_EPS, root)
        r = abs(y)
        side = (y > 0) - (y < 0)
        for power, coef in self.coeffs:
            term = coef * r**(power-1)
            z += term*r
            slope += side*power*term
        return z + self.tilt*y, slope + self.tilt

    def outline(self, default_semi: float) -> dict[str, Any]:
        semi = self.semi if self.semi is not None else default_semi
        if self.conic_term > 0:
            semi = min(semi, 1 / math.sqrt(self.conic_term))
        points = []
        for fraction in _PROFILE:
            y = fraction*semi
            sag = self.sag(y)
            if sag is not None:
                points.append(self.point(sag[0], y))
        z, y = zip(*points)
        return {"z": list(z), "y": list(y), "glass_after": self.material, "surf_type": self.surf_type}


# Ray is (z, y, dz, dy) with a unit direction in the laboratory frame.
_Ray = tuple[float, float, float, float]


def _intersect(ray: _Ray, s: _Surface) -> tuple[float, float, float, float, float] | None:
    z, y, dz, dy = ray
    z, y = z-s.z, y-s.y
    z, y = s.co*z - s.si*y, s.si*z + s.co*y
    dz, dy = s.co*dz - s.si*dy, s.si*dz + s.co*dy
    if not s.coeffs:
        if not s.c:
            denom = dz - s.tilt*dy
            if abs(denom) < _EPS:
                return None
            t = (s.tilt*y-z)/denom
            return (t, z+t*dz, y+t*dy, dz, dy) if t >= -_EPS else None
        # A plain conic has a closed-form intersection. Reject its opposite sag branch.
        k = s.conic_term / s.c
        a = k*dz*dz + s.c*dy*dy
        b = k*z*dz + s.c*y*dy - dz
        c = k*z*z + s.c*y*y - 2*z
        if abs(a) < 1e-20:
            roots = (-c/(2*b),) if abs(b) > _EPS else ()
        else:
            disc = b*b-a*c
            if disc < 0:
                return None
            q = -b - math.copysign(math.sqrt(disc), b)
            roots = sorted((q/a, c/q)) if q else (0.0,)
        for t in roots:
            hit_z = z+t*dz
            if t >= -_EPS and 1-k*hit_z >= -_EPS:
                return t, hit_z, y+t*dy, dz, dy
        return None

    t = max(0.0, -z/dz) if abs(dz) > _EPS else 0.0
    if s.conic_term > 0 and abs(dy) > _EPS:
        edge = (1-1e-12) / math.sqrt(s.conic_term)
        lo, hi = sorted(((-edge-y)/dy, (edge-y)/dy))
        if hi < 0:
            return None
        t = min(hi, max(lo, t))
    for _ in range(12):
        hit_z, hit_y = z+t*dz, y+t*dy
        sag = s.sag(hit_y)
        if sag is None:
            break
        error = hit_z-sag[0]
        if abs(error) < _EPS:
            return t, hit_z, hit_y, dz, dy
        jac = dz-sag[1]*dy
        if abs(jac) < _EPS:
            break
        step = error/jac
        for _ in range(7):
            candidate = max(-_EPS, t-step)
            trial = s.sag(y+candidate*dy)
            if trial is not None and abs(z+candidate*dz-trial[0]) < abs(error):
                t = candidate
                break
            step *= .5
        else:
            break
    return None


def _trace_surface(ray: _Ray, s: _Surface, n: float) -> tuple[_Ray, str | None]:
    hit = _intersect(ray, s)
    if hit is None:
        return ray, "miss"
    _, z, y, dz, dy = hit
    gz, gy = s.point(z, y)
    blocked = (gz, gy, ray[2], ray[3])
    if s.semi is not None and abs(y) > s.semi*1.001:
        return blocked, "aperture"
    if s.focal is not None:
        if abs(dz) < _EPS:
            return blocked, "miss"
        slope = dy/dz - math.copysign(1.0, dz)*y/s.focal
        dz = math.copysign(1 / math.hypot(1, slope), dz)
        dy = slope*dz
    if s.mirror or n != s.n:
        sag = s.sag(y)
        if sag is None:
            return blocked, "miss"
        slope = sag[1]
        # The tangent component is conserved by Snell after scaling by n_in/n_out.
        norm = math.hypot(1, slope)
        normal_z, normal_y = -1/norm, slope/norm
        dot = dz*normal_z + dy*normal_y
        if s.mirror:
            dz, dy = dz-2*dot*normal_z, dy-2*dot*normal_y
        else:
            tangent = (n/s.n)*(dz*normal_y - dy*normal_z)
            if abs(tangent) > 1 + 1e-14:
                return blocked, "tir"
            cosine = math.copysign(math.sqrt(max(0.0, 1-tangent*tangent)), dot)
            dz, dy = tangent*normal_y + cosine*normal_z, -tangent*normal_z + cosine*normal_y
    return (gz, gy, s.co*dz + s.si*dy, -s.si*dz + s.co*dy), None


def _signed_cross(ray: _Ray, chief_ray: _Ray) -> float | None:
    z, y, dz, dy = ray
    cz, cy, cdz, cdy = chief_ray
    if abs(dz) <= _EPS or abs(cdz) <= _EPS:
        return None
    chief_slope = cdy/cdz
    diff = dy/dz-chief_slope
    if abs(diff) <= _EPS:
        return None
    crossing = z-(y-cy-(z-cz)*chief_slope)/diff
    return crossing if math.isfinite(crossing) else None


def _cross_chief(ray: _Ray, chief_ray: _Ray) -> float | None:
    cross = _signed_cross(ray, chief_ray)
    return cross if cross is not None and (cross-ray[0])*ray[2] > 0 else None


def _bessel_cross(py: float, ray: _Ray, chief: _Ray, vertex: float, sign: float) -> float | None:
    cross = _cross_chief(ray, chief)
    if cross is None and abs(py) == .001:
        # A flipped axicon can cross the chief inside the glass, before the exit face.
        cross = _signed_cross(ray, chief)
        if cross is not None and sign*(cross-vertex) >= 0:
            return None
    return cross


def _pupil_cross(crossings: dict[float, float], py: float) -> float | None:
    return crossings.get(py, crossings.get(-py))


def _bessel_start(crossings: dict[float, float], default: float | None) -> float | None:
    near, mid, marginal = (_pupil_cross(crossings, py) for py in (.001, .5, 1.0))
    if near is not None:
        return near
    return marginal - 2*(marginal-mid) if marginal is not None and mid is not None else default


def _best_focus(rays: dict[float, _Ray], vertex: float, sign: float) -> float | None:
    lines = [(y+(vertex-z)*dy/dz, sign*dy/dz) for z, y, dz, dy in rays.values() if abs(dz) > _EPS]
    if len(lines) < 2:
        return None
    heights, slopes = np.asarray(lines).T
    slopes = slopes - slopes.mean()
    variance = float(slopes @ slopes)
    if variance <= _EPS**2:
        return None
    wd = -float(heights @ slopes)/variance
    return vertex + sign*wd if wd >= 0 and math.isfinite(wd) else None


def fast_trace_bench(
    spec: BenchSpec, num_rays: int = 7, wave_index: int | None = None, field_index: int = 0,
) -> dict[str, Any]:
    """Trace the selected zero-based field and wavelength (default: first field, primary wavelength)."""
    start = perf_counter()
    source = spec.source
    ip = spec.image_plane
    chamber = ip.chamber
    wi = source.primary_index if wave_index is None else wave_index
    if not 0 <= wi < len(source.wavelengths_um):
        raise ValueError("波长索引超出范围")
    if num_rays not in _PUPILS:
        raise ValueError("光瞳采样只支持 5、7 或 9 条")
    if field_index < 0:
        raise ValueError("视场索引超出范围")
    fi = min(field_index, len(source.fields)-1)
    field = source.fields[fi]
    wave = source.wavelengths_um[wi]
    approx: set[str] = set()
    notes: set[str] = set()
    indices: dict[str | None, float] = {}

    def index(material: str | None) -> float:
        if material not in indices:
            n, approximate = glass_refractive_index(material, wave)
            indices[material] = n
            if approximate and material:
                approx.add(material)
        return indices[material]

    def surface(seg: SurfaceSegment, z: float, y: float, co: float, si: float) -> _Surface:
        kind = seg.surf_type
        radius = seg.radius_mm if kind not in ("paraxial", "tilted") else None
        c = 1/radius if radius and abs(radius) < 1e9 else 0.0
        coeffs: dict[int, float] = {}
        if kind in ("evenasph", "oddasph"):
            for key, value in seg.asphere_coeffs.items():
                key = str(key).strip().lower()
                if not value:
                    continue
                if key[:1] in ("a", "c") and key[1:].isdigit():
                    power = int(key[1:])
                elif key.isdigit():
                    power = int(key)
                else:
                    continue
                if power > 0 and (kind == "oddasph" or power % 2 == 0):
                    coeffs[power] = value
        if kind == "toroidal" or (kind == "tilted" and seg.tilt_tanx):
            notes.add("仅显示 YZ 截面")
        material = seg.glass_after
        mirror = (material or "").strip().upper() == "MIRROR"
        focal = (seg.paraxial_f_mm or 100.0) if kind == "paraxial" else None
        return _Surface(z, y, co, si, c, (1+seg.conic)*c*c, tuple(coeffs.items()),
                        (seg.tilt_tany or 0.0) if kind == "tilted" else 0.0, focal,
                        seg.semi_dia_mm, 1.0 if mirror else index(material), mirror, kind, material)

    elements = []
    surfaces: list[_Surface] = []
    sign, z, total = 1.0, 0.0, 0.0
    axicon_exit = next_entrance = None
    axicon_vertex = axicon_sign = 0.0
    obj_dist = None if source.object_distance_mm == "inf" else float(source.object_distance_mm)
    field_y = field.y
    semi_ep = source.aperture_value/2
    if source.aperture_type == "NA" and obj_dist is not None:
        semi_ep = obj_dist*math.tan(math.asin(min(source.aperture_value, .999999)))
    elif source.aperture_type == "float":
        stop = next(el for el in spec.elements if el.is_stop and not el.bypassed)
        semi_ep = stop.clear_semi_dia_mm or float(stop.params["semi_dia_mm"])
        first_active = next((el for el in spec.elements if not el.bypassed), None)
        if first_active is not stop:
            notes.add("未精确瞄准内部光阑")
    elif source.aperture_type == "FNO":
        focal = next((abs(s.paraxial_f_mm) for el in spec.elements if not el.bypassed for s in el.surfaces if s.paraxial_f_mm), None)
        focal = focal or next((abs(float(f)) for el in spec.elements if
                               (f := el.params.get("f_mm") or el.params.get("efl_mm"))), None)
        semi_ep = (focal or obj_dist or ip.distance_mm or 50)/(2*source.aperture_value)
        notes.add("按焦距估算 F/# 入瞳")
    if source.ray_aim != "off":
        notes.add("未执行光阑瞄准")
    if field.x or source.field_type not in ("angle", "object_height"):
        notes.add("仅显示所选视场 YZ 截面；不反解像高")
    if source.telecentric:
        notes.add("物方远心由精密体检复核")

    for i, el in enumerate(spec.elements):
        if axicon_exit == len(surfaces)-1 and next_entrance is None:
            next_entrance = len(surfaces)
        segments = expand_element_surfaces(el)
        if el.flipped:
            segments = flip_surfaces_segment_wise(segments, el.id)
        # The leading gap is a physical offset on this rail, even though the compiler uses L1 as datum.
        z += sign*el.spacing_before_mm
        total += abs(el.spacing_before_mm)
        z_start, entry_sign = z, sign
        axial_len = sum(abs(s.thickness_after_mm or 0.0) for s in segments[:-1])
        pose = el.pose
        if pose.dx_mm or pose.ty_deg or pose.tz_deg:
            notes.add("轴外位姿由精密体检复核")
        angle = math.radians(pose.tx_deg)
        co, si = math.cos(angle), math.sin(angle)
        pivot = axial_len/2 if pose.pivot == "element_center" else 0.0
        z_offset, y_offset = ((pose.dy_mm*si, pose.dy_mm*co)
                              if pose.order == "tilt_then_decenter" else (0.0, pose.dy_mm))
        outline = []
        diameters = []
        for j, seg in enumerate(segments):
            along = (z-z_start)*entry_sign-pivot
            face = surface(seg, z_start + entry_sign*(pivot + along*co) + z_offset,
                           y_offset-entry_sign*along*si, co, si)
            if face.semi is None or len(segments) == 1 and el.clear_semi_dia_mm is not None:
                face.semi = el.clear_semi_dia_mm
            if not el.bypassed:
                surfaces.append(face)
            diameters.append(face.semi or semi_ep)
            outline.append(face.outline(semi_ep))
            if not el.bypassed and face.mirror:
                sign *= -1
            if j < len(segments)-1:
                gap = seg.thickness_after_mm or 0.0
                z += sign*gap
                total += abs(gap)
        el_data = {
            "index": i, "id": el.id, "name": el.name, "kind": el.kind, "spacing_before_mm": el.spacing_before_mm,
            "bypassed": bool(el.bypassed),
            "z_start_mm": z_start, "z_end_mm": z, "center_z_mm": (z_start+z)/2,
            "thickness_mm": axial_len, "semi_dia_mm": max(diameters), "surfaces": outline,
            "propagation_sign": entry_sign,
        }
        if len(outline) > 1:
            el_data["polygon"] = {key: outline[0][key] + outline[-1][key][::-1] for key in ("z", "y")}
        elements.append(el_data)
        if el.bypassed:
            notes.add(f"已旁路 {sum(1 for e in spec.elements if e.bypassed)} 个元件")
            continue
        is_axicon = el.kind == "axicon" or any(
            s.surf_type == "oddasph" and (s.asphere_coeffs.get("a1") or s.asphere_coeffs.get("1"))
            for s in segments
        )
        if axicon_exit is None and is_axicon:
            axicon_exit, axicon_vertex, axicon_sign = len(surfaces)-1, z, sign

    last_z, last_idx = z, len(surfaces)-1
    chamber_outline = []
    image_distance = ip.distance_mm
    liquid_origin = last_z
    if chamber.mode != "air":
        med = normalize_material(chamber.medium, custom_nd=chamber.custom_medium_nd, custom_vd=chamber.custom_medium_vd)
        image_distance = chamber.depth_in_medium_mm
        if chamber.mode == "immersion":
            if surfaces and not surfaces[-1].mirror:
                surfaces[-1].n = index(med)
            else:
                surfaces.append(surface(SurfaceSegment(glass_after=med), z, 0.0, 1.0, 0.0))
        else:
            wall = chamber.wall
            mat = normalize_material(wall.material, custom_nd=wall.custom_nd, custom_vd=wall.custom_vd)
            r1 = wall.radius_mm if wall.radius_mm and abs(wall.radius_mm) > 1e-6 else None
            r2 = r1 - math.copysign(wall.thickness_mm, r1) if r1 and abs(r1) > wall.thickness_mm else r1
            if wall.tilt_y_deg:
                notes.add("皿壁轴外倾斜由精密体检复核")
            angle = math.radians(wall.tilt_x_deg)
            co, si = math.cos(angle), math.sin(angle)
            front = last_z + sign*chamber.air_gap_before_mm
            for offset, radius, glass in ((0.0, r1, mat), (wall.thickness_mm, r2, med)):
                face = surface(SurfaceSegment(radius_mm=radius, glass_after=glass, semi_dia_mm=wall.semi_dia_mm),
                               front+sign*offset*co, -sign*offset*si, co, si)
                surfaces.append(face)
                chamber_outline.append(face.outline(semi_ep))
            liquid_origin = front + sign*wall.thickness_mm
            total += chamber.air_gap_before_mm + wall.thickness_mm
    image_z = liquid_origin + sign*image_distance
    total += abs(image_distance)
    first_z = elements[0]["z_start_mm"] if elements else 0.0
    z_launch = min(-5.0, -.05*total) if obj_dist is None else first_z-obj_dist
    # A positive Zemax field angle corresponds to a negative finite object height.
    field_slope = math.tan(math.radians(field_y)) if source.field_type == "angle" else 0.0
    object_y = field_y if source.field_type == "object_height" else -(obj_dist or 0.0)*field_slope
    sensor = ip.sensor
    image_semi = sensor.pixel_um*sensor.res_y/2000 if sensor else semi_ep
    rays = []
    axicon_rays: dict[float, _Ray] = {}
    air_exits: dict[float, _Ray] = {}
    exits: dict[float, _Ray] = {}
    crossings: dict[float, float] = {}
    chief_segments: dict[int, tuple[_Ray, float]] = {}
    # Trace the chief first so chamber crossings use the chief segment in the same medium.
    for py in (0.0, *(p for p in _PUPILS[num_rays] if p != 0)):
        y_launch = py*semi_ep + (z_launch-first_z)*field_slope if obj_dist is None else object_y
        slope = field_slope if obj_dist is None else (py*semi_ep-object_y)/max(_EPS, first_z-z_launch)
        dz = 1/math.hypot(1, slope)
        ray = z_launch, y_launch, dz, slope*dz
        rz, ry, n = [z_launch], [y_launch], 1.0
        reason = None
        crossing = None
        air_exit = None
        for j, s in enumerate(surfaces):
            previous = ray
            ray, reason = _trace_surface(ray, s, n)
            if j > last_idx and reason is None:
                if py == 0:
                    chief_segments[j] = previous, ray[0]
                elif crossing is None and j in chief_segments:
                    chief, chief_end = chief_segments[j]
                    candidate = _cross_chief(previous, chief)
                    if (candidate is not None and previous[2]*(ray[0]-candidate) >= 0
                            and min(chief[0], chief_end) <= candidate <= max(chief[0], chief_end)):
                        crossing = candidate
            if ray is not previous:
                rz.append(ray[0])
                ry.append(ray[1])
            if reason is not None:
                break
            if not s.mirror:
                n = s.n
            if j == axicon_exit:
                axicon_rays[py] = ray
            if j == last_idx and chamber_outline:
                air_exit = ray
        if reason is None:
            exits[py] = ray
            if air_exit is not None:
                air_exits[py] = air_exit
            if py != 0 and crossing is None and (chief := exits.get(0.0)) is not None:
                crossing = (_bessel_cross(py, ray, chief, last_z, sign) if axicon_exit is not None
                            else _cross_chief(ray, chief))
            if crossing is not None:
                crossings[py] = crossing
        a = abs(py)
        rays.append({"py": py, "z": rz, "y": ry, "vignetted": reason is not None, "reason": reason,
                     "color_group": "chief" if a == 0 else "near_axis" if a < .01 else "mid" if a < 1 else "marginal"})
    rays.sort(key=lambda ray: ray["py"])

    best = _best_focus(exits, liquid_origin, sign) if spec.elements else None
    if air_exits:
        air_focus = _best_focus(air_exits, last_z, sign)
        if air_focus is not None and sign*(air_focus-last_z) <= chamber.air_gap_before_mm:
            best = air_focus
    plot_limit = max(sign*(image_z-last_z), 0.0)
    plot_cap = max(600.0, plot_limit)
    for cross in (*crossings.values(), best):
        if cross is not None and 0 <= (wd := sign*(cross-last_z)) <= plot_cap:
            plot_limit = max(plot_limit, min(plot_cap, wd+10))
    plot_z = last_z + sign*plot_limit
    for r in rays:
        if r["vignetted"]:
            continue
        z0, y0, dz, dy = exits[r["py"]]
        if abs(dz) > _EPS and (plot_z-z0)*dz > _EPS:
            r["z"].append(plot_z)
            r["y"].append(y0+(plot_z-z0)*dy/dz)

    def wd_at(pos: float | None) -> float | None:
        return None if pos is None else sign*(pos-last_z)

    marginal, mid, near = (_pupil_cross(crossings, py) for py in (1.0, .5, .001))
    vignetted = num_rays-len(exits)
    active_els = [e for e in elements if not e.get("bypassed")]
    last_active_el = active_els[-1] if active_els else (elements[-1] if elements else None)
    def _y_at(ray: _Ray, target_z: float) -> float | None:
        z0, y0, dz, dy = ray
        if abs(dz) <= _EPS:
            return None
        return y0 + (target_z - z0) * dy / dz

    exit_beam_dia_mm: float | None = None
    image_beam_dia_mm: float | None = None
    exit_divergence_mrad: float | None = None
    is_collimated: bool | None = None
    chief_ray_image_y_mm: float | None = None
    real_magnification: float | None = None
    angular_magnification: float | None = None

    chief_exit = exits.get(0.0)
    if chief_exit is not None:
        chief_y_img = _y_at(chief_exit, image_z)
        if chief_y_img is not None and math.isfinite(chief_y_img):
            chief_ray_image_y_mm = round(chief_y_img, 6)
            if source.field_type == "object_height" and abs(field_y) > 1e-9:
                real_magnification = round(chief_y_img / field_y, 6)
        if source.field_type == "angle" and abs(field_y) > 1e-9 and abs(chief_exit[2]) > _EPS:
            chief_out_deg = math.degrees(math.atan2(chief_exit[3], chief_exit[2] * sign))
            angular_magnification = round(chief_out_deg / field_y, 6)

    pos_marg, neg_marg = exits.get(1.0), exits.get(-1.0)
    if pos_marg is not None and neg_marg is not None:
        yp_last, yn_last = _y_at(pos_marg, last_z), _y_at(neg_marg, last_z)
        if yp_last is not None and yn_last is not None:
            exit_beam_dia_mm = round(abs(yp_last - yn_last), 6)
        yp_img, yn_img = _y_at(pos_marg, image_z), _y_at(neg_marg, image_z)
        if yp_img is not None and yn_img is not None:
            image_beam_dia_mm = round(abs(yp_img - yn_img), 6)
        if abs(pos_marg[2]) > _EPS and abs(neg_marg[2]) > _EPS:
            ang_p = math.atan2(pos_marg[3], pos_marg[2] * sign)
            ang_n = math.atan2(neg_marg[3], neg_marg[2] * sign)
            # Half-angle spread between +1 and -1 marginal rays (mrad): 0 = collimated
            exit_divergence_mrad = round(abs(ang_p - ang_n) * 500.0, 6)
            is_collimated = (exit_divergence_mrad < 0.2) and (best is None)

    d = {
        "last_element_name": last_active_el["name"] if last_active_el else None,
        "last_element_z_end_mm": last_z, "image_plane_z_mm": image_z, "total_length_mm": total,
        "marginal_focus_z_mm": marginal, "marginal_wd_mm": wd_at(marginal),
        "mid_focus_z_mm": mid, "mid_wd_mm": wd_at(mid),
        "paraxial_focus_z_mm": near, "paraxial_wd_mm": wd_at(near),
        "best_focus_z_mm": best, "best_focus_wd_mm": wd_at(best),
        "exit_beam_dia_mm": exit_beam_dia_mm,
        "image_beam_dia_mm": image_beam_dia_mm,
        "exit_divergence_mrad": exit_divergence_mrad,
        "is_collimated": is_collimated,
        "chief_ray_image_y_mm": chief_ray_image_y_mm,
        "real_magnification": real_magnification,
        "angular_magnification": angular_magnification,
        "has_axicon": axicon_exit is not None, "traced_count": num_rays, "vignetted_count": vignetted,
        "approx_glasses": sorted(approx),
    }
    status = [f"最佳焦点 WD {wd_at(best):.2f} mm" if best is not None else "未见实焦点"]
    if axicon_exit is not None:
        chief = axicon_rays.get(0.0)
        initial = {
            py: v for py, ray in axicon_rays.items() if py != 0 and chief is not None
            and (v := _bessel_cross(py, ray, chief, axicon_vertex, axicon_sign)) is not None
        }
        zi = _bessel_start(initial, min(initial.values(), key=lambda v: axicon_sign*v, default=None))
        ze = max(initial.values(), key=lambda v: axicon_sign*v, default=None)
        d["initial_bessel"] = {"z_start_mm": zi, "z_end_mm": ze, "axicon_exit_z_mm": axicon_vertex,
                               "length_mm": abs(ze-zi) if ze is not None and zi is not None else None}
        next_face = surfaces[next_entrance] if next_entrance is not None else None
        next_z = next_face.z if next_face is not None else None
        is_ring = next_z is not None and ze is not None and axicon_sign*(next_z-ze) > _EPS
        radii = []
        if is_ring and next_face is not None:
            for py, ray in axicon_rays.items():
                if py == 0:
                    continue
                hit = _intersect(ray, next_face)
                if hit is not None:
                    radii.append(abs(next_face.point(hit[1], hit[2])[1]))
        inner, outer = (min(radii), max(radii)) if radii else (None, None)
        d["ring_zone"] = {"starts_at_z_mm": ze, "next_element_z_mm": next_z, "is_ring_at_next_element": is_ring,
                          "ring_inner_r_mm": inner, "ring_outer_r_mm": outer,
                          "ring_mean_r_mm": (inner+outer)/2 if inner is not None and outer is not None else None}
        ordered = sorted(crossings.values(), key=lambda v: sign*v)
        first = _bessel_start(crossings, ordered[0] if ordered else None)
        end = marginal if marginal is not None else ordered[-1] if ordered else None
        start_wd, end_wd = wd_at(first), wd_at(end)
        if start_wd is not None and end_wd is not None:
            span, centered = abs(end_wd-start_wd), (end_wd+start_wd)/2
            status = [f"贝塞尔区 WD {min(start_wd, end_wd):.2f}–{max(start_wd, end_wd):.2f} mm"]
        else:
            span = centered = None
        d["relayed_bessel"] = {
            "converging": any(sign*(v-last_z) >= 0 for v in ordered), "z_start_mm": first, "z_end_mm": end,
            "start_wd_mm": start_wd, "end_wd_mm": end_wd, "span_mm": span, "mid_wd_mm": centered,
            "mid_ray_wd_mm": wd_at(mid), "marginal_wd_mm": wd_at(marginal), "paraxial_wd_mm": wd_at(near),
            "span_2x_half_mm": 2*abs(marginal-mid) if marginal is not None and mid is not None else None,
        }
        if is_ring:
            status.append("下一元件处为环形光束")
        elif next_z is not None and ze is not None:
            status.append("下一元件尚未进入成环区")
    if vignetted:
        status.append(f"截光 {vignetted}/{num_rays}")
    status.extend(sorted(notes))
    d["status_text"] = " · ".join(status)

    z_values = [z_launch, image_z, plot_z, 0.0]
    y_max = max(1.0, image_semi)
    for item in [*(s for e in elements for s in e["surfaces"]), *chamber_outline, *rays]:
        z_values.extend(item["z"])
        y_max = max(y_max, *(abs(y) for y in item["y"]))
    d["elapsed_ms"] = (perf_counter()-start)*1000
    return {
        "spec_sha256": _compute_spec_sha256(spec), "field_index": fi,
        "elements": elements, "rays": rays, "diagnostics": d, "chamber_surfaces": chamber_outline,
        "image_plane": {"z_mm": image_z, "distance_mm": image_distance, "semi_dia_mm": image_semi,
                        "propagation_sign": sign},
        "z_bounds": [min(z_values), max(z_values)], "y_max_mm": y_max,
    }


def analyze_axicon_huygens_guard(
    spec: BenchSpec | None,
    pupil_sampling: int,
    image_sampling: int,
    image_delta_um: float = 0.0,
    wave_index: int = 1,
) -> dict[str, Any]:
    """Estimate axicon half-pupil OPD cycles N_lambda and warn on Nyquist aliasing or small PSF windows."""
    result: dict[str, Any] = {
        "has_axicon": False,
        "opd_cycles": 0.0,
        "min_pupil_sampling": 32,
        "exceeds_256": False,
        "window_box_um": round(float(image_sampling) * float(image_delta_um), 3) if image_delta_um > 0 else None,
        "warnings": [],
    }
    if spec is None:
        return result

    waves = spec.source.wavelengths_um or [0.532]
    wi = max(0, min(len(waves) - 1, int(wave_index) - 1))
    wave_um = max(0.05, float(waves[wi]))
    half_ap_mm = (
        float(spec.source.aperture_value) / 2.0
        if spec.source.aperture_type == "EPD" and spec.source.aperture_value > 0
        else None
    )

    max_cycles = 0.0
    for el in spec.elements:
        if el.bypassed:
            continue
        segments = expand_element_surfaces(el)
        prev_glass: str | None = None
        for seg in segments:
            a1 = abs(float(seg.asphere_coeffs.get("a1") or seg.asphere_coeffs.get("1") or 0.0))
            if seg.surf_type == "oddasph" and a1 > 1e-5:
                result["has_axicon"] = True
                mat = seg.glass_after or prev_glass or "F_SILICA"
                n_val, _ = glass_refractive_index(normalize_material(mat), wave_um)
                if n_val <= 1.01:
                    n_val = 1.46
                r_mm = half_ap_mm if half_ap_mm is not None else float(seg.semi_dia_mm or el.clear_semi_dia_mm or 1.0)
                cycles = (n_val - 1.0) * (r_mm * 1000.0 / wave_um) * a1
                if cycles > max_cycles:
                    max_cycles = cycles
            prev_glass = seg.glass_after

    if not result["has_axicon"]:
        return result

    result["opd_cycles"] = round(max_cycles, 2)
    req_grid = max(32.0, 4.0 * max_cycles)
    min_p = 32
    for cand in (32, 64, 128, 256):
        min_p = cand
        if cand >= req_grid:
            break
    exceeds_256 = req_grid > 256.0
    result["min_pupil_sampling"] = min_p
    result["exceeds_256"] = exceeds_256

    warnings: list[str] = []
    if pupil_sampling < min_p:
        warnings.append(
            f"轴锥镜半光瞳相位变化约 N_λ≈{max_cycles:.1f} 周期，当前 pupil_sampling={pupil_sampling} 低于 Nyquist 安全下限（建议 ≥ {min_p}），可能导致高频混叠失真。"
        )
    if exceeds_256:
        warnings.append(
            f"轴锥镜半光瞳相位周期 N_λ≈{max_cycles:.1f}（4·N_λ≈{req_grid:.0f} > 256），即便 P=256 也接近采样极限，建议结合减小入瞳或解析波动模型复核。"
        )
    box_um = result["window_box_um"]
    if box_um is not None and box_um < 50.0:
        warnings.append(
            f"轴锥镜惠更斯 PSF 窗口仅 {box_um:.1f} µm（< 50 µm），未归一化模式下可能触发 Zemax Strehl 校准量级跳变，建议窗宽 ≥ 50 µm（例如 256 × 0.2 µm）。"
        )
    result["warnings"] = warnings
    return result
