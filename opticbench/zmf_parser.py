"""Parser for Zemax .ZMF (v1001 stock catalogs) and standalone .zmx files."""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from struct import Struct
from typing import Any

import numpy as np

from .models import (
    BenchSpec,
    CatalogRef,
    ChamberSpec,
    ChamberWallSpec,
    ElementSpec,
    FieldPoint,
    ImagePlaneSpec,
    PoseSpec,
    SourceSpec,
    SurfaceSegment,
)

ZMF_HEADER = Struct("<100sIIIIIIIdd")
SHAPE_MAP = {0: "unknown", 1: "equi", 2: "bi", 3: "plano", 4: "meniscus"}

SUPPORTED_ZMX_TYPES = {
    "STANDARD": "standard",
    "EVENASPH": "evenasph",
    "ODDASPHE": "oddasph",
    "XOSPHERE": "oddasph",
    "TOROIDAL": "toroidal",
    "PARAXIAL": "paraxial",
    "TILTSURF": "tilted",
}


@dataclass
class ParsedLensRecord:
    vendor: str
    part_no: str
    name: str
    category: str
    shape: str
    num_elements: int
    efl_mm: float | None
    bfl_mm: float | None
    diameter_mm: float | None
    center_thickness_mm: float | None
    primary_glass: str
    glasses: list[str]
    catalogs: list[str]
    ref_wavelength_um: float
    wavelengths_um: list[float]
    surfaces: list[SurfaceSegment]
    supported: bool
    unsupported_reason: str = ""
    fidelity: str = "exact_vendor"
    source_file: str = ""
    source_sha256: str = ""
    raw_zmx: str = ""
    warnings: list[str] = field(default_factory=list)


def zmf_decode_blob(data: bytes, a: float, b: float) -> str:
    """Decode ZMF v1001 obfuscated ZMX record payload."""
    iv = np.cos(6.0 * a + 3.0 * b)
    iv = np.cos(655.0 * (np.pi / 180.0) * iv) + iv
    p = np.arange(len(data), dtype=np.float64)
    k_vals = 13.2 * (iv + np.sin(17.0 * (p + 3.0))) * (p + 1.0)
    k = np.fromiter((int(f"{val:.8e}"[4:7]) & 0xFF for val in k_vals), dtype=np.uint8, count=len(data))
    decoded = np.frombuffer(data, dtype=np.uint8) ^ k
    return decoded.tobytes().decode("latin1", errors="replace")


def read_zmx_text_file(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("latin1", errors="replace")


def _safe_float(token: str) -> float | None:
    if not token:
        return None
    u = token.strip().upper()
    if u in ("INFINITY", "INF", "NAN"):
        return None
    try:
        v = float(token)
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def _classify_category(
    name: str,
    shape: str,
    num_glass_segments: int,
    surfaces: list[SurfaceSegment],
    efl_mm: float | None,
) -> str:
    low = name.lower()
    if any(s.surf_type == "toroidal" for s in surfaces) or "cylind" in low or "柱面" in low:
        return "cylindrical"
    if any((s.glass_after or "").upper() == "MIRROR" for s in surfaces) or "mirror" in low:
        return "mirror"
    if (
        "axicon" in low
        or "轴锥" in low
        or any(
            s.surf_type == "oddasph" and abs(float((s.asphere_coeffs or {}).get("a1", 0.0))) > 1e-6
            for s in surfaces
        )
    ):
        return "axicon"
    if any(s.surf_type in ("evenasph", "oddasph") for s in surfaces) or "aspher" in low:
        return "asphere"
    if num_glass_segments >= 2 or "achrom" in low or "doublet" in low or "triplet" in low:
        return "achromat"
    if len(surfaces) == 2:
        r1 = surfaces[0].radius_mm
        r2 = surfaces[1].radius_mm
        is_flat1 = r1 is None or abs(r1) > 1e6
        is_flat2 = r2 is None or abs(r2) > 1e6
        if is_flat1 and is_flat2:
            return "window"
        if is_flat1 or is_flat2:
            if efl_mm is not None and efl_mm < 0:
                return "plano_concave"
            if efl_mm is not None and efl_mm > 0:
                return "plano_convex"
            # Infer sign from curvature if efl missing
            if (not is_flat1 and r1 > 0) or (not is_flat2 and r2 < 0):
                return "plano_convex"
            return "plano_concave"
        if r1 * r2 < 0:
            if efl_mm is not None and efl_mm < 0:
                return "biconcave"
            return "biconvex" if r1 > 0 else "biconcave"
        return "meniscus"
    if shape == "plano":
        return "plano_concave" if (efl_mm is not None and efl_mm < 0) else "plano_convex"
    if shape in ("bi", "equi"):
        return "biconcave" if (efl_mm is not None and efl_mm < 0) else "biconvex"
    if shape == "meniscus":
        return "meniscus"
    return "other"


def _estimate_paraxial_efl_bfl(
    surfaces: list[SurfaceSegment],
    approx_n: dict[str, float] | None = None,
) -> tuple[float | None, float | None]:
    """Quick thin/thick ABCD estimate when catalog header doesn't provide EFL/BFL."""
    # Common refractive indices at d-line for quick fallback when ZMF header lacks EFL
    n_map = {
        "N-BK7": 1.5168, "BK7": 1.5168, "H-K9L": 1.5168,
        "FUSED SILICA": 1.4585, "SILICA": 1.4585, "F_SILICA": 1.4585,
        "N-SF11": 1.7847, "SF11": 1.7847, "N-SF5": 1.6727, "SF5": 1.6727,
        "N-SF2": 1.6477, "N-BAF10": 1.6700, "BAF10": 1.6700,
        "N-LAK22": 1.6516, "N-SF6HT": 1.8052, "N-SF6": 1.8052,
        "N-SSK8": 1.6177, "CAF2": 1.4338, "ZNSE": 2.62, "GERMANIUM": 4.0,
        "SILICON": 3.42, "PMMA": 1.4917, "B270": 1.5229, "D-ZK3": 1.5891,
    }
    if approx_n:
        n_map.update(approx_n)
    M = np.eye(2, dtype=np.float64)
    n_prev = 1.0
    for idx, s in enumerate(surfaces):
        if s.surf_type == "paraxial" and s.paraxial_f_mm:
            M = np.array([[1.0, 0.0], [-1.0 / s.paraxial_f_mm, 1.0]]) @ M
            continue
        g = (s.glass_after or "").strip().upper()
        if g == "MIRROR":
            return None, None
        n_next = 1.0 if not g else n_map.get(g, 1.52)
        c = 0.0 if (s.radius_mm is None or abs(s.radius_mm) > 1e8) else (1.0 / s.radius_mm)
        power = (n_next - n_prev) * c
        M = np.array([[1.0, 0.0], [-power / n_next, n_prev / n_next]]) @ M
        if idx < len(surfaces) - 1 and s.thickness_after_mm:
            M = np.array([[1.0, s.thickness_after_mm], [0.0, 1.0]]) @ M
        n_prev = n_next
    C = M[1, 0]
    if abs(C) < 1e-10:
        return None, None
    efl = -1.0 / C
    bfl = -M[0, 0] / C
    return round(float(efl), 4), round(float(bfl), 4)


def parse_zmx_prescription(
    zmx_text: str,
    vendor: str,
    part_no: str,
    *,
    header_efl_mm: float | None = None,
    header_dia_mm: float | None = None,
    shape: str = "unknown",
    source_file: str = "",
    source_sha256: str = "",
    fidelity: str = "exact_vendor",
) -> ParsedLensRecord:
    """Parse sequential Zemax .zmx text into a normalized ParsedLensRecord."""
    lines = zmx_text.splitlines()
    name = part_no
    unit_scale = 1.0
    unit_code = "MM"
    catalogs: list[str] = []
    wavelengths: list[float] = []
    primary_wave_idx = 1
    enpd: float | None = None

    raw_surfs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    unsupported_reasons: list[str] = []
    warnings: list[str] = []

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        cmd = parts[0].upper()

        if cmd == "NAME" and len(parts) > 1:
            name = line[4:].strip()
        elif cmd == "UNIT" and len(parts) >= 2:
            unit_code = parts[1].upper()
            if unit_code == "MM":
                unit_scale = 1.0
            elif unit_code == "CM":
                unit_scale = 10.0
            elif unit_code == "IN":
                unit_scale = 25.4
            elif unit_code == "M":
                unit_scale = 1000.0
            else:
                unsupported_reasons.append(f"未知长度单位: {unit_code}")
        elif cmd == "GCAT" and len(parts) > 1:
            catalogs.extend(parts[1:])
        elif cmd == "WAVM" and len(parts) >= 3:
            w = _safe_float(parts[2])
            if w is not None and w > 0:
                wavelengths.append(w)
        elif cmd == "PWAV" and len(parts) >= 2:
            try:
                primary_wave_idx = int(parts[1])
            except ValueError:
                pass
        elif cmd == "ENPD" and len(parts) >= 2:
            enpd = _safe_float(parts[1])
        elif cmd == "SURF" and len(parts) >= 2:
            if cur is not None:
                raw_surfs.append(cur)
            cur = {
                "idx": int(parts[1]) if parts[1].isdigit() else len(raw_surfs),
                "type": "STANDARD",
                "curv": 0.0,
                "disz": None,
                "glas": "",
                "glas_raw": "",
                "coni": 0.0,
                "diam": None,
                "clap": None,
                "parms": {},
                "xdat": {},
                "comm": "",
                "is_stop": False,
                "has_tilt_decenter": False,
            }
        elif cur is not None:
            if cmd == "TYPE" and len(parts) >= 2:
                cur["type"] = parts[1].upper()
            elif cmd == "CURV" and len(parts) >= 2:
                v = _safe_float(parts[1])
                cur["curv"] = v if v is not None else 0.0
            elif cmd == "DISZ" and len(parts) >= 2:
                cur["disz"] = _safe_float(parts[1])
            elif cmd == "GLAS" and len(parts) >= 2:
                g = parts[1].strip()
                if g and g != "___BLANK":
                    cur["glas"] = g
                    cur["glas_raw"] = line
                    # Check if glass solve is model (col 2 == 1)
                    if len(parts) >= 6 and parts[2] == "1":
                        nd = _safe_float(parts[4])
                        vd = _safe_float(parts[5])
                        if nd and vd:
                            cur["glas"] = f"model({nd:.6g}, {vd:.6g})"
            elif cmd == "CONI" and len(parts) >= 2:
                v = _safe_float(parts[1])
                cur["coni"] = v if v is not None else 0.0
            elif cmd == "DIAM" and len(parts) >= 2:
                cur["diam"] = _safe_float(parts[1])
            elif cmd in ("CLAP", "FLAP") and len(parts) >= 3:
                cur["clap"] = _safe_float(parts[2])
            elif cmd == "PARM" and len(parts) >= 3:
                try:
                    pnum = int(parts[1])
                    pval = _safe_float(parts[2])
                    if pval is not None:
                        cur["parms"][pnum] = pval
                except ValueError:
                    pass
            elif cmd == "XDAT" and len(parts) >= 3:
                try:
                    pnum = int(parts[1])
                    pval = _safe_float(parts[2])
                    if pval is not None:
                        cur["xdat"][pnum] = pval
                except ValueError:
                    pass
            elif cmd == "COMM" and len(parts) > 1:
                cur["comm"] = line[4:].strip()
            elif cmd == "STOP":
                cur["is_stop"] = True
            elif cmd in ("SCBD", "CLAP", "OBSC", "SQAP"):
                if cmd == "SCBD":
                    cur["has_tilt_decenter"] = True

    if cur is not None:
        raw_surfs.append(cur)

    # Identify physical optical surfaces (exclude OBJ=0 and IMA=last)
    interior = raw_surfs[1:-1] if len(raw_surfs) >= 3 else raw_surfs
    active_indices = [
        i for i, s in enumerate(interior)
        if s["glas"] or abs(s["curv"]) > 1e-12 or s["type"] != "STANDARD"
    ]
    if not active_indices:
        unsupported_reasons.append("未找到有效光学表面")
        selected = []
    else:
        first_i = active_indices[0]
        last_i = active_indices[-1]
        # If the last active surface has glass (e.g. thick lens front->back), include the exit surface right after it
        if interior[last_i]["glas"] and interior[last_i]["glas"].upper() != "MIRROR" and last_i + 1 < len(interior):
            last_i += 1
        selected = interior[first_i : last_i + 1]

    surfaces: list[SurfaceSegment] = []
    max_semi = 0.0
    glasses: list[str] = []
    center_thick = 0.0
    bfl_from_zmx: float | None = None

    for idx, s in enumerate(selected):
        stype_raw = s["type"]
        if stype_raw not in SUPPORTED_ZMX_TYPES:
            unsupported_reasons.append(f"不支持的面型 {stype_raw}")
            mapped_type = "standard"
        else:
            mapped_type = SUPPORTED_ZMX_TYPES[stype_raw]

        if s["has_tilt_decenter"]:
            unsupported_reasons.append("包含单面偏心/倾斜指令 SCBD，暂未自动映射")

        curv = s["curv"] / unit_scale
        radius = (1.0 / curv) if abs(curv) > 1e-12 else None

        asph: dict[str, float] = {}
        paraxial_f = None
        toroidal_rx = None
        if mapped_type == "evenasph":
            for pnum, pval in sorted(s["parms"].items()):
                if 1 <= pnum <= 8 and abs(pval) > 0:
                    order = 2 * pnum
                    # Scale coeff a_n (unit mm^(1-n))
                    asph[f"a{order}"] = pval * (unit_scale ** (1 - order))
        elif mapped_type == "oddasph":
            if s["type"] == "XOSPHERE":
                norm_r = s["xdat"].get(2, 1.0) * unit_scale
                n_terms = int(s["xdat"].get(1, 0))
                if norm_r <= 0:
                    unsupported_reasons.append("XOSPHERE 归一化半径无效")
                else:
                    for k_ord in range(1, n_terms + 1):
                        pval = s["xdat"].get(2 + k_ord, 0.0)
                        if abs(pval) > 0:
                            asph[f"a{k_ord}"] = (pval * unit_scale) / (norm_r ** k_ord)
            else:
                for pnum, pval in sorted(s["parms"].items()):
                    if 1 <= pnum <= 8 and abs(pval) > 0:
                        asph[f"a{pnum}"] = pval * (unit_scale ** (1 - pnum))
        elif mapped_type == "paraxial":
            paraxial_f = (s["parms"].get(1, 100.0)) * unit_scale
        elif mapped_type == "toroidal":
            toroidal_rx = (s["parms"].get(2, 0.0)) * unit_scale if 2 in s["parms"] else None
            for pnum in range(3, 9):
                pval = s["parms"].get(pnum, 0.0)
                if abs(pval) > 0:
                    order = 2 * (pnum - 2)
                    asph[f"a{order}"] = pval * (unit_scale ** (1 - order))

        semi = s["clap"] if s["clap"] is not None else s["diam"]
        if semi is not None:
            semi *= unit_scale
            if semi > max_semi:
                max_semi = semi

        is_last = idx == len(selected) - 1
        disz = s["disz"] * unit_scale if s["disz"] is not None else None
        if is_last:
            bfl_from_zmx = disz
            t_after = None
            g_after = None
            if s["glas"].upper() == "MIRROR":
                g_after = "MIRROR"
        else:
            t_after = disz if disz is not None else 0.0
            center_thick += abs(t_after)
            g_after = s["glas"] or None
            if g_after and g_after.upper() != "MIRROR":
                glasses.append(g_after)

        surfaces.append(
            SurfaceSegment(
                surf_type=mapped_type,  # type: ignore[arg-type]
                radius_mm=radius,
                conic=s["coni"],
                asphere_coeffs=asph,
                paraxial_f_mm=paraxial_f,
                toroidal_rx_mm=toroidal_rx,
                semi_dia_mm=semi,
                thickness_after_mm=t_after,
                glass_after=g_after,
                comment=s["comm"],
            )
        )

    ref_wave = (
        wavelengths[primary_wave_idx - 1]
        if 1 <= primary_wave_idx <= len(wavelengths)
        else (wavelengths[0] if wavelengths else 0.5876)
    )

    est_efl, est_bfl = _estimate_paraxial_efl_bfl(surfaces) if surfaces else (None, None)
    # Try parsing EFL from name if header_efl_mm is absent/suspicious
    efl_mm = header_efl_mm if (header_efl_mm is not None and abs(header_efl_mm) > 1e-4) else est_efl
    if efl_mm is None:
        m = re.search(r"f\s*=\s*([+-]?\d+(?:\.\d+)?)\s*mm", name, re.I)
        if m:
            efl_mm = float(m.group(1))
    bfl_mm = bfl_from_zmx if bfl_from_zmx is not None else est_bfl

    diameter_mm = None
    if max_semi > 0:
        diameter_mm = round(2.0 * max_semi, 3)
    elif header_dia_mm and header_dia_mm > 0:
        diameter_mm = round(header_dia_mm, 3)
    elif enpd and enpd > 0:
        diameter_mm = round(enpd * unit_scale, 3)

    num_glass_segs = sum(1 for s in surfaces[:-1] if s.glass_after)
    category = _classify_category(name, shape, num_glass_segs, surfaces, efl_mm)
    supported = len(unsupported_reasons) == 0 and len(surfaces) > 0
    final_fidelity = fidelity if supported else "unsupported"

    return ParsedLensRecord(
        vendor=vendor,
        part_no=part_no,
        name=name,
        category=category,
        shape=shape,
        num_elements=max(1, num_glass_segs),
        efl_mm=round(efl_mm, 4) if efl_mm is not None else None,
        bfl_mm=round(bfl_mm, 4) if bfl_mm is not None else None,
        diameter_mm=diameter_mm,
        center_thickness_mm=round(center_thick, 4) if surfaces else None,
        primary_glass=glasses[0] if glasses else ("MIRROR" if category == "mirror" else ""),
        glasses=glasses,
        catalogs=catalogs,
        ref_wavelength_um=round(ref_wave, 4),
        wavelengths_um=[round(w, 4) for w in wavelengths] or [round(ref_wave, 4)],
        surfaces=surfaces,
        supported=supported,
        unsupported_reason="; ".join(sorted(set(unsupported_reasons))),
        fidelity=final_fidelity,
        source_file=source_file,
        source_sha256=source_sha256,
        raw_zmx=zmx_text,
        warnings=warnings,
    )


def parse_zmf_file(zmf_path: Path, vendor: str | None = None) -> list[ParsedLensRecord]:
    """Parse all stock lenses in a Zemax .ZMF (v1001) catalog file."""
    buf = zmf_path.read_bytes()
    if len(buf) < 4:
        return []
    ver = Struct("<I").unpack_from(buf, 0)[0]
    if ver != 1001:
        raise ValueError(f"{zmf_path.name}: 不支持的 ZMF 版本 {ver} (仅支持 1001)")

    sha = hashlib.sha256(buf).hexdigest()
    vendor_name = vendor or zmf_path.stem
    records: list[ParsedLensRecord] = []
    cur = 4
    total = len(buf)

    while cur + ZMF_HEADER.size <= total:
        vals = ZMF_HEADER.unpack_from(buf, cur)
        part_no = vals[0].split(b"\x00", 1)[0].decode("latin1", errors="replace").strip()
        shape_code = vals[3]
        size = vals[7]
        a, b = vals[8], vals[9]
        chunk_start = cur + ZMF_HEADER.size
        chunk_end = chunk_start + size
        if size <= 0 or chunk_end > total:
            break
        blob = buf[chunk_start:chunk_end]
        cur = chunk_end

        if not part_no:
            continue
        zmx_text = zmf_decode_blob(blob, a, b)
        rec = parse_zmx_prescription(
            zmx_text,
            vendor=vendor_name,
            part_no=part_no,
            header_efl_mm=a if math.isfinite(a) and abs(a) < 1e6 else None,
            header_dia_mm=b if math.isfinite(b) and 0 < b < 1e5 else None,
            shape=SHAPE_MAP.get(shape_code, "unknown"),
            source_file=zmf_path.name,
            source_sha256=sha,
            fidelity="exact_vendor",
        )
        records.append(rec)

    return records


LIQUID_MEDIA_SET = {
    "WATER", "GLYCEROL",
    "CARGILLE_TYPE_A", "CARGILLE_TYPE_B", "CARGILLE_TYPE_FF",
    "CARGILLE_TYPE_HF", "CARGILLE_TYPE_LDF", "CARGILLE_TYPE_37",
    "IMMOIL_ISO8036",
}


def _normalize_zmx_catalog_name(cat: str) -> str:
    up = cat.strip().upper()
    for base in ("SCHOTT", "CDGM", "OHARA", "HOYA", "HIKARI", "SUMITA", "CORNING", "NHG", "ZEON"):
        if up == base or up.startswith(base + "-") or up.startswith(base + "_") or up.startswith(base + "20"):
            return base
    return up


def _parse_raw_zmx_dict(zmx_text: str) -> dict[str, Any]:
    """Low-level full ZMX parse preserving system settings and all surfaces."""
    lines = zmx_text.splitlines()
    name = ""
    unit_scale = 1.0
    unit_code = "MM"
    catalogs: list[str] = []
    wavm: list[tuple[int, float, float]] = []
    pwav = 1
    enpd: float | None = None
    aperture_type: str | None = None
    aperture_value: float | None = None
    apodization: dict[str, tuple[str, str]] = {}
    afocal_cmd = False
    has_ftyp = False
    ftyp = [0, 0, 1, 1, 0, 0, 0, 1]
    xfln: list[float] = [0.0]
    yfln: list[float] = [0.0]
    fwgn: list[float] = [1.0]
    lossy_warnings: list[str] = []
    raw_surfs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        cmd = parts[0].upper()

        if cmd == "NAME" and len(parts) > 1:
            name = line[4:].strip()
        elif cmd == "UNIT" and len(parts) >= 2:
            unit_code = parts[1].upper()
            unit_scale = {"MM": 1.0, "CM": 10.0, "IN": 25.4, "M": 1000.0}.get(unit_code, 1.0)
        elif cmd == "GCAT" and len(parts) > 1:
            catalogs.extend(_normalize_zmx_catalog_name(c) for c in parts[1:])
        elif cmd == "WAVM" and len(parts) >= 3:
            try:
                slot = int(parts[1])
                w = _safe_float(parts[2])
                wt = _safe_float(parts[3]) if len(parts) >= 4 else 1.0
                if w is not None and w > 0:
                    wavm.append((slot, w, wt if wt is not None else 1.0))
            except ValueError:
                pass
        elif cmd == "PWAV" and len(parts) >= 2:
            try:
                pwav = int(parts[1])
            except ValueError:
                pass
        elif cmd == "ENPD" and len(parts) >= 2:
            enpd = _safe_float(parts[1])
            if enpd is not None and enpd > 0:
                aperture_type = "EPD"
                aperture_value = enpd
        elif cmd == "OBNA" and len(parts) >= 2:
            v = _safe_float(parts[1])
            if v is not None and v > 0:
                aperture_type = "NA"
                aperture_value = v
        elif cmd == "FNUM" and len(parts) >= 2:
            v = _safe_float(parts[1])
            if v is not None and v > 0:
                aperture_type = "FNO"
                aperture_value = v
        elif cmd == "FLOA":
            aperture_type = "FLOAT_BY_STOP"
            aperture_value = None
        elif cur is None and cmd in ("GFAC", "APOD") and len(parts) >= 3:
            apodization[cmd] = (parts[2], parts[1]) if cmd == "GFAC" else (parts[1], parts[2])
        elif cmd == "AFOC" and len(parts) >= 2:
            try:
                afocal_cmd = int(parts[1]) != 0
            except ValueError:
                afocal_cmd = True
        elif cmd == "FTYP" and len(parts) >= 5:
            has_ftyp = True
            ftyp = [int(x) if x.lstrip("-").isdigit() else 0 for x in parts[1:]]
        elif cmd == "XFLN" and len(parts) > 1:
            xfln = [_safe_float(x) or 0.0 for x in parts[1:]]
        elif cmd == "YFLN" and len(parts) > 1:
            yfln = [_safe_float(x) or 0.0 for x in parts[1:]]
        elif cmd in ("FWGN", "FWGT") and len(parts) > 1:
            fwgn = [_safe_float(x) or 1.0 for x in parts[1:]]
        elif cmd == "SURF" and len(parts) >= 2:
            if cur is not None:
                raw_surfs.append(cur)
            cur = {
                "idx": int(parts[1]) if parts[1].isdigit() else len(raw_surfs),
                "type": "STANDARD",
                "curv": 0.0,
                "disz": None,
                "glas": "",
                "coni": 0.0,
                "diam": None,
                "clap": None,
                "parms": {},
                "xdat": {},
                "comm": "",
                "is_stop": False,
            }
        elif cur is not None:
            if cmd == "TYPE" and len(parts) >= 2:
                cur["type"] = parts[1].upper()
            elif cmd == "CURV" and len(parts) >= 2:
                cur["curv"] = _safe_float(parts[1]) or 0.0
            elif cmd == "DISZ" and len(parts) >= 2:
                cur["disz"] = _safe_float(parts[1])
            elif cmd == "GLAS" and len(parts) >= 2:
                g = parts[1].strip()
                if g and g != "___BLANK":
                    cur["glas"] = g
                    if len(parts) >= 6 and parts[2] == "1":
                        nd = _safe_float(parts[4])
                        vd = _safe_float(parts[5])
                        if nd and vd:
                            cur["glas"] = f"model({nd:.6g}, {vd:.6g})"
            elif cmd == "CONI" and len(parts) >= 2:
                cur["coni"] = _safe_float(parts[1]) or 0.0
            elif cmd == "DIAM" and len(parts) >= 2:
                cur["diam"] = _safe_float(parts[1])
            elif cmd in ("CLAP", "FLAP") and len(parts) >= 3:
                cur["clap"] = _safe_float(parts[2])
            elif cmd == "PARM" and len(parts) >= 3:
                try:
                    pnum = int(parts[1])
                    pval = _safe_float(parts[2])
                    if pval is not None:
                        cur["parms"][pnum] = pval
                except ValueError:
                    pass
            elif cmd == "XDAT" and len(parts) >= 3:
                try:
                    pnum = int(parts[1])
                    pval = _safe_float(parts[2])
                    if pval is not None:
                        cur["xdat"][pnum] = pval
                except ValueError:
                    pass
            elif cmd == "COMM" and len(parts) > 1:
                cur["comm"] = line[4:].strip()
            elif cmd == "STOP":
                cur["is_stop"] = True

    if cur is not None:
        raw_surfs.append(cur)

    apod_code, apod_value = apodization.get("GFAC", apodization.get("APOD", ("0", "0")))
    apod_type = {"0": "uniform", "1": "gaussian", "2": "cosine_cubed"}.get(apod_code)
    apod_factor = _safe_float(apod_value)
    if apod_type is None or apod_factor is None or not 0 <= apod_factor <= 20:
        lossy_warnings.append("ZMX 光瞳切趾设置无效或超出支持范围，已回退为均匀切趾。")
        apod_type, apod_factor = "uniform", 0.0

    return {
        "name": name,
        "unit_scale": unit_scale,
        "unit_code": unit_code,
        "catalogs": list(dict.fromkeys(catalogs)),
        "wavm": wavm,
        "pwav": pwav,
        "enpd": enpd,
        "aperture_type": aperture_type,
        "aperture_value": aperture_value,
        "apodization_type": apod_type,
        "apodization_factor": apod_factor,
        "afocal_cmd": afocal_cmd,
        "has_ftyp": has_ftyp,
        "ftyp": ftyp,
        "xfln": xfln,
        "yfln": yfln,
        "fwgn": fwgn,
        "lossy_warnings": lossy_warnings,
        "surfs": raw_surfs,
    }


def _raw_surf_to_segment(s: dict[str, Any], unit_scale: float, *, is_last_in_group: bool) -> tuple[SurfaceSegment, str | None]:
    stype_raw = s["type"]
    err = None
    if stype_raw not in SUPPORTED_ZMX_TYPES:
        err = f"不支持的面型 {stype_raw}"
        mapped_type = "standard"
    else:
        mapped_type = SUPPORTED_ZMX_TYPES[stype_raw]

    curv = s["curv"] / unit_scale
    radius = (1.0 / curv) if abs(curv) > 1e-12 else None

    asph: dict[str, float] = {}
    paraxial_f = None
    toroidal_rx = None
    if mapped_type == "evenasph":
        for pnum, pval in sorted(s["parms"].items()):
            if 1 <= pnum <= 8 and abs(pval) > 0:
                order = 2 * pnum
                asph[f"a{order}"] = pval * (unit_scale ** (1 - order))
    elif mapped_type == "oddasph":
        if stype_raw == "XOSPHERE":
            norm_r = s["xdat"].get(2, 1.0) * unit_scale
            n_terms = int(s["xdat"].get(1, 0))
            if norm_r > 0:
                for k_ord in range(1, n_terms + 1):
                    pval = s["xdat"].get(2 + k_ord, 0.0)
                    if abs(pval) > 0:
                        asph[f"a{k_ord}"] = (pval * unit_scale) / (norm_r ** k_ord)
        else:
            for pnum, pval in sorted(s["parms"].items()):
                if 1 <= pnum <= 8 and abs(pval) > 0:
                    asph[f"a{pnum}"] = pval * (unit_scale ** (1 - pnum))
    elif mapped_type == "paraxial":
        paraxial_f = (s["parms"].get(1, 0.0)) * unit_scale
    elif mapped_type == "toroidal":
        toroidal_rx = (s["parms"].get(2, 0.0)) * unit_scale if 2 in s["parms"] else None

    semi = s["clap"] if s["clap"] is not None else s["diam"]
    if semi is not None:
        semi *= unit_scale

    disz = s["disz"] * unit_scale if s["disz"] is not None else None
    if is_last_in_group:
        t_after = None
        g_after = "MIRROR" if s["glas"].upper() == "MIRROR" else None
    else:
        t_after = disz if disz is not None else 0.0
        g_after = s["glas"] or None

    seg = SurfaceSegment(
        surf_type=mapped_type,  # type: ignore[arg-type]
        radius_mm=radius,
        conic=s["coni"],
        asphere_coeffs=asph,
        paraxial_f_mm=paraxial_f,
        toroidal_rx_mm=toroidal_rx,
        semi_dia_mm=semi,
        thickness_after_mm=t_after,
        glass_after=g_after,
        comment=s["comm"],
    )
    return seg, err


def parse_zmx_as_system(zmx_text: str, filename: str = "imported.zmx", source_sha256: str = "") -> dict[str, Any]:
    """Recognize and split a full Zemax .zmx optical system into Source + individual Elements + optional Sample Chamber."""
    raw = _parse_raw_zmx_dict(zmx_text)
    unit_scale = raw["unit_scale"]
    surfs = raw["surfs"]
    if len(surfs) < 3:
        raise ValueError("该 .zmx 文件表面数少于 3，无法作为完整系统解析")

    ftyp = raw["ftyp"]
    field_code = ftyp[0] if len(ftyp) > 0 else 0
    telecentric = bool(ftyp[1]) if len(ftyp) > 1 else False
    n_fields = max(1, ftyp[2]) if len(ftyp) > 2 else 1
    n_waves_decl = ftyp[3] if (raw.get("has_ftyp") and len(ftyp) > 3 and ftyp[3] >= 1) else None
    afocal = bool(raw.get("afocal_cmd")) or (bool(ftyp[6]) if len(ftyp) > 6 else False)

    # 1. Source extraction (respect FTYP active wavelength count so real 0.550um waves are NEVER dropped)
    wavm = sorted(raw["wavm"], key=lambda x: x[0])
    if n_waves_decl is not None:
        wavm = wavm[:n_waves_decl]
    elif len(wavm) >= 12:
        # Only strip trailing Zemax 24-slot 0.55um padding when FTYP was absent
        while len(wavm) > 1 and abs(wavm[-1][1] - 0.55) < 1e-6:
            wavm.pop()
    waves: list[float] = []
    wave_weights: list[float] = []
    for _, w, wt in wavm:
        wr = round(w, 6)
        wtr = round(float(wt), 6) if (wt is not None and float(wt) > 0) else 1.0
        if wr not in waves:
            waves.append(wr)
            wave_weights.append(wtr)
    if not waves:
        waves = [0.532]
        wave_weights = [1.0]
    p_idx = min(max(raw["pwav"] - 1, 0), len(waves) - 1)

    obj_disz = surfs[0]["disz"]
    obj_dist: float | str = "inf" if (obj_disz is None or abs(obj_disz) > 1e9) else round(obj_disz * unit_scale, 4)
    if field_code == 1 and obj_dist != "inf":
        field_type = "object_height"
    elif field_code == 2:
        field_type = "paraxial_image_height"
    elif field_code == 3:
        field_type = "real_image_height"
    else:
        field_type = "angle"

    # Linear field types (object/image heights) use the ZMX file's UNIT; convert to mm.
    field_unit_scale = unit_scale if field_type != "angle" else 1.0
    fields: list[FieldPoint] = []
    for i in range(min(n_fields, max(len(raw["xfln"]), len(raw["yfln"])))):
        fx = raw["xfln"][i] if i < len(raw["xfln"]) else 0.0
        fy = raw["yfln"][i] if i < len(raw["yfln"]) else 0.0
        fw = raw["fwgn"][i] if i < len(raw["fwgn"]) else 1.0
        fields.append(
            FieldPoint(
                x=round(fx * field_unit_scale, 6),
                y=round(fy * field_unit_scale, 6),
                weight=fw if fw > 0 else 1.0,
            )
        )
    if not fields:
        fields = [FieldPoint(x=0.0, y=0.0, weight=1.0)]

    parsed_ap_type = raw.get("aperture_type") or "EPD"
    raw_ap_val = raw.get("aperture_value")
    if parsed_ap_type == "EPD":
        ap_val = round(((raw_ap_val if raw_ap_val is not None else raw.get("enpd")) or 10.0) * unit_scale, 4)
    elif parsed_ap_type in ("NA", "FNO"):
        ap_val = round(float(raw_ap_val or (0.2 if parsed_ap_type == "NA" else 4.0)), 6)
    else:
        # FLOAT_BY_STOP: infer stop diameter if present
        stop_d = next((s["diam"] for s in surfs if s.get("is_stop") and s.get("diam")), None)
        ap_val = round((stop_d * 2.0 * unit_scale) if stop_d else 10.0, 4)

    # Object-space NA requires finite object distance; if OBJ is infinity, preserve warning cleanly
    if parsed_ap_type == "NA" and obj_dist == "inf":
        raw["lossy_warnings"].append("ZMX 声明了物方 NA 但物距为无穷远，已回退为 EPD=10mm")
        parsed_ap_type = "EPD"
        ap_val = 10.0

    source = SourceSpec(
        wavelengths_um=waves,
        wavelength_weights=wave_weights,
        primary_index=p_idx,
        aperture_type=parsed_ap_type,  # type: ignore[arg-type]
        aperture_value=ap_val,
        apodization_type=raw["apodization_type"],
        apodization_factor=raw["apodization_factor"],
        object_distance_mm=obj_dist,  # type: ignore[arg-type]
        field_type=field_type,  # type: ignore[arg-type]
        fields=fields,
        telecentric=telecentric and obj_dist != "inf",
        afocal_image=afocal,
    )

    # 2. Detect trailing Sample Chamber (dish wall + liquid medium, or direct liquid immersion)
    interior = list(surfs[1:-1])
    chamber = ChamberSpec(mode="air")
    image_dist_mm = 50.0
    detected_chamber_note = ""

    # Zemax DISZ follows the global axis; the bench stores propagation distances.
    sign = 1
    for surface in interior:
        if surface["glas"].upper() == "MIRROR":
            sign *= -1
        if surface["disz"] is not None:
            surface["disz"] *= sign

    def is_wall(surface):
        glass = surface["glas"].upper()
        return glass and glass != "MIRROR" and glass not in LIQUID_MEDIA_SET

    tx = ty = 0.0
    if len(interior) >= 4 and interior[-1]["type"] == "COORDBRK":
        ent, wall, liq, ret = interior[-4:]
        a, b = ent["parms"], ret["parms"]
        if (ent["type"] == "COORDBRK" and a.get(6, 0) == 0 and b.get(6) == 1
                and ent["disz"] == 0 and liq["disz"] == 0
                and is_wall(wall) and liq["glas"].upper() in LIQUID_MEDIA_SET
                and all(abs(a.get(k, 0) + b.get(k, 0)) < 1e-9 for k in (3, 4))
                and not any(p.get(k) for p in (a, b) for k in (1, 2, 5))):
            tx, ty = a.get(3, 0), a.get(4, 0)
            interior[-4:] = [wall, dict(liq, disz=ret["disz"])]

    if interior and interior[-1]["glas"].upper() in LIQUID_MEDIA_SET:
        liquid_name = interior[-1]["glas"].upper()
        liquid_depth = 0.0
        while interior and interior[-1]["glas"].upper() == liquid_name:
            liquid_depth += (interior.pop()["disz"] or 0.0) * unit_scale

        if interior and is_wall(interior[-1]) and (
            len(interior) == 1 or interior[-2]["glas"].upper() in ("", "MIRROR") or tx or ty
        ):
            s_wall = interior.pop()
            wall_t = (s_wall["disz"] or 0.0) * unit_scale
            wall_curv = s_wall["curv"] / unit_scale
            wall_r = (1.0 / wall_curv) if abs(wall_curv) > 1e-12 else None
            wall_mat = s_wall["glas"].upper()
            if wall_mat in ("F_SILICA", "FUSED SILICA", "SIO2"):
                wall_mat = "SILICA"

            # A planar glass-to-air exit is not an air dummy.
            air_gap = 0.0
            while interior:
                last = interior[-1]
                if not (not last["glas"] and abs(last["curv"]) < 1e-12
                        and last["type"] == "STANDARD" and not last["is_stop"]
                        and (len(interior) == 1 or not interior[-2]["glas"])):
                    break
                air_gap += (interior.pop()["disz"] or 0.0) * unit_scale
            if interior and interior[-1]["glas"].upper() in ("", "MIRROR"):
                air_gap += (interior[-1]["disz"] or 0.0) * unit_scale
            chamber = ChamberSpec(
                mode="dish_liquid",
                air_gap_before_mm=round(max(0.0, air_gap), 4),
                wall=ChamberWallSpec(
                    material=wall_mat, tilt_x_deg=tx, tilt_y_deg=ty,
                    thickness_mm=round(max(0.0, wall_t), 4),
                    radius_mm=round(wall_r, 4) if wall_r is not None else None,
                ),
                medium=liquid_name,
                depth_in_medium_mm=round(max(0.0, liquid_depth), 4),
            )
            detected_chamber_note = f"已自动识别样品环境：{wall_mat} 皿壁 ({wall_t:.2f}mm) + {liquid_name} 溶液 (深度 {liquid_depth:.2f}mm)"
        else:
            chamber = ChamberSpec(
                mode="immersion",
                medium=liquid_name,
                depth_in_medium_mm=round(max(0.0, liquid_depth), 4),
            )
            detected_chamber_note = f"已自动识别直浸液体环境：{liquid_name} (深度 {liquid_depth:.2f}mm)"

    # 3. Group remaining interior surfaces into independent optical elements separated by air gaps
    elements: list[ElementSpec] = []
    warnings: list[str] = []
    pending_gap = 0.0
    i = 0
    n = len(interior)
    el_idx = 0

    def _is_pure_air_dummy(s: dict[str, Any]) -> bool:
        if s["glas"]:
            return False
        if s["type"] == "PARAXIAL":
            # Inactive tunable paraxial lens with f == 0 acts as air dummy
            return abs(s["parms"].get(1, 0.0)) < 1e-9
        if s["type"] != "STANDARD":
            return False
        if abs(s["curv"]) > 1e-12:
            return False
        if s["is_stop"]:
            return False
        return True

    while i < n:
        s = interior[i]
        if _is_pure_air_dummy(s):
            pending_gap += (s["disz"] or 0.0) * unit_scale
            i += 1
            continue

        # Start a new physical element group
        group = [s]
        j = i
        if s["glas"] and s["glas"].upper() != "MIRROR":
            # Follow cemented/thick glass chain until we hit an air exit surface
            while j + 1 < n:
                j += 1
                group.append(interior[j])
                if not interior[j]["glas"] or interior[j]["glas"].upper() == "MIRROR":
                    break
        i = j + 1

        # Build SurfaceSegments for this group
        segs: list[SurfaceSegment] = []
        has_stop = any(g["is_stop"] for g in group)
        comms = [g["comm"] for g in group if g["comm"]]
        glasses = [g["glas"] for g in group[:-1] if g["glas"]]
        max_semi = 0.0
        for gi, gs in enumerate(group):
            seg, err = _raw_surf_to_segment(gs, unit_scale, is_last_in_group=(gi == len(group) - 1))
            if err:
                warnings.append(f"面 {gs['idx']}: {err}")
            if seg.semi_dia_mm and seg.semi_dia_mm > max_semi:
                max_semi = seg.semi_dia_mm
            segs.append(seg)

        el_idx += 1
        # Smart element naming & classification
        has_axicon = any(sg.surf_type == "oddasph" and abs(sg.asphere_coeffs.get("a1", 0.0)) > 1e-6 for sg in segs)
        is_mirror = any((sg.glass_after or "").upper() == "MIRROR" for sg in segs)
        is_paraxial = len(segs) == 1 and segs[0].surf_type == "paraxial"
        is_stop_only = len(segs) == 1 and not segs[0].glass_after and segs[0].surf_type == "standard" and segs[0].radius_mm is None

        est_efl, est_bfl = _estimate_paraxial_efl_bfl(segs) if not has_axicon and not is_mirror and not is_stop_only else (None, None)
        dia_str = f"Ø{2 * max_semi:.1f}mm" if max_semi > 0 else ""
        glass_str = "/".join(glasses) if glasses else ""
        comm_prefix = f"{comms[0]} · " if comms else ""

        if is_stop_only:
            el_kind = "stop"
            el_name = f"{comm_prefix}孔径光阑 {dia_str}".strip()
        elif is_paraxial:
            el_kind = "paraxial_lens"
            el_name = f"{comm_prefix}理想透镜 f={segs[0].paraxial_f_mm:.1f}mm"
        elif is_mirror:
            el_kind = "mirror"
            el_name = f"{comm_prefix}反射镜 {dia_str}".strip()
        elif has_axicon:
            el_kind = "custom_zmx"
            n_g = len(glasses)
            prefix_type = f"{n_g}片胶合轴锥镜" if n_g >= 2 else "轴锥镜"
            el_name = f"{comm_prefix}{prefix_type} ({glass_str}) {dia_str}".strip()
        else:
            el_kind = "custom_zmx"
            cat_code = _classify_category(comm_prefix, "unknown", len(glasses), segs, est_efl)
            cat_zh = {
                "plano_convex": "平凸透镜", "biconvex": "双凸透镜",
                "plano_concave": "平凹透镜", "biconcave": "双凹透镜",
                "meniscus": "弯月透镜", "achromat": "消色差双胶合",
                "asphere": "非球面透镜", "cylindrical": "柱面透镜", "window": "平板窗片",
            }.get(cat_code, "光学元件")
            f_txt = f"f≈{est_efl:.1f}mm " if est_efl is not None else ""
            el_name = f"{comm_prefix}{cat_zh} {f_txt}{dia_str} ({glass_str})".strip()

        elements.append(
            ElementSpec(
                id=f"zmx_el_{el_idx}",
                name=el_name,
                kind=el_kind,  # type: ignore[arg-type]
                fidelity="paraxial_ideal" if is_paraxial else "user_zmx",
                catalog_ref=CatalogRef(
                    vendor="IMPORTED_ZMX",
                    part_no=comms[0] if comms else f"{Path(filename).stem}_el{el_idx}",
                    source_file=filename,
                    source_sha256=source_sha256,
                    ref_wavelength_um=waves[p_idx],
                    catalog_efl_mm=est_efl,
                    catalog_bfl_mm=est_bfl,
                ),
                spacing_before_mm=round(pending_gap, 4),
                flipped=False,
                is_stop=has_stop,
                clear_semi_dia_mm=round(max_semi, 4) if is_stop_only and max_semi > 0 else None,
                pose=PoseSpec(),
                surfaces=segs,
                catalogs=raw["catalogs"],
            )
        )
        # Trailing thickness of exit surface becomes start of next air gap
        pending_gap = (group[-1]["disz"] or 0.0) * unit_scale

    if chamber.mode == "air":
        image_dist_mm = round(max(0.0, pending_gap), 4)

    spec = BenchSpec(
        title=raw["name"] or Path(filename).stem,
        source=source,
        elements=elements,
        image_plane=ImagePlaneSpec(
            distance_mm=image_dist_mm,
            auto_focus=False,  # Preserve imported system's exact image plane position!
            chamber=chamber,
        ),
    )

    return {
        "spec": spec.model_dump(mode="json"),
        "element_count": len(elements),
        "chamber_mode": chamber.mode,
        "detected_chamber_note": detected_chamber_note,
        "warnings": list(raw.get("lossy_warnings") or []) + warnings,
        "summary": [
            {
                "id": e.id,
                "name": e.name,
                "surfaces": len(e.surfaces),
                "spacing_before_mm": e.spacing_before_mm,
                "is_stop": e.is_stop,
            }
            for e in elements
        ],
    }

