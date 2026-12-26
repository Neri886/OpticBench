"""LensBench scalar readers shared by analysis, sweeps and snapshots."""

import math
from typing import Any


def _valid_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _first(*values):
    return next((float(v) for v in values if _valid_num(v)), None)


def _at(values, index):
    if isinstance(values, list) and 0 <= index < len(values):
        return values[index]
    return None


def _extract_ee_radius_um(d: dict[str, Any], field_index: int, fraction: float) -> float | None:
    if field_index < 0 or not _valid_num(fraction):
        return None
    fields = d.get("fields")
    entry = None
    if isinstance(fields, list) and fields:
        if any(isinstance(f, dict) and "field" in f for f in fields):
            entry = next((f for f in fields if isinstance(f, dict)
                          and _valid_num(f.get("field")) and f["field"] == field_index + 1), None)
        else:
            entry = _at(fields, field_index)
        if not isinstance(entry, dict):
            return None
        if fraction in (0.80, 0.99):
            pct = round(fraction * 100)
            exact = _first(entry.get(f"r{pct}"), entry.get(f"r{pct}_um"), entry.get(f"radius_{pct}_um"))
            if exact is not None:
                return exact

    radii = d.get("radius_um")
    curve = entry.get("ee") if entry else None
    if curve is None:
        curve = _at(d.get("ee") or d.get("energy") or d.get("curves"), field_index)
    if not isinstance(radii, list) or not isinstance(curve, list) or len(curve) != len(radii):
        return None
    for i, (r, e) in enumerate(zip(radii, curve)):
        if not _valid_num(r) or not _valid_num(e):
            return None
        if e == fraction:
            return float(r)
        if i and curve[i - 1] < fraction < e:
            r0, e0 = radii[i - 1], curve[i - 1]
            return r0 + (fraction - e0) / (e - e0) * (r - r0)
    return None


def _shift_range(values):
    if isinstance(values, list) and values and all(map(_valid_num, values)):
        return max(values) - min(values)
    return None


def successful_metrics(analysis):
    results = analysis.get("metric_results") or []
    if isinstance(results, dict):
        results = results.get("packs") or []
    for pack in results:
        if not isinstance(pack, dict) or pack.get("status") not in (None, "ok"):
            continue
        for item in pack.get("metrics", [pack]) or []:
            if isinstance(item, dict) and item.get("status") in (None, "ok") and _valid_num(item.get("value")):
                yield item


def extract_lensbench_imaging_scalars(analysis, field_index=0):
    def data(key):
        tool = analysis.get(key)
        if not isinstance(tool, dict) or tool.get("isError"):
            return {}
        payload = tool.get("data", tool)
        return payload if isinstance(payload, dict) else {}

    pack = {m.get("metric_id") or m.get("id"): m["value"] for m in successful_metrics(analysis)}
    par, spot, mtf = data("paraxial"), data("spot"), data("mtf")
    wf, psf, focus = data("wavefront"), data("psf"), data("focal_shift")
    values = {
        "effl_mm": _first(par.get("EFFL"), par.get("efl"), par.get("effl_mm"), par.get("effl"), pack.get("effl_mm")),
        "bfl_mm": _first(par.get("BFL"), par.get("bfl"), par.get("bfl_mm"), pack.get("bfl_mm")),
        "totr_mm": _first(par.get("TOTR"), par.get("totr"), par.get("totr_mm"), pack.get("totr_mm")),
        "working_fno": _first(_at(mtf.get("field_working_fno"), field_index), mtf.get("working_fno"),
                              par.get("working_fno")),
        "rms_spot_um": _first(_at(spot.get("poly_rms"), field_index), spot.get("rms_radius_um"),
                              spot.get("rms_spot_um"), pack.get("rms_spot_um")),
        "geo_spot_um": _first(_at(spot.get("poly_geo"), field_index), spot.get("geo_radius_um"),
                              spot.get("geo_spot_um"), pack.get("geo_spot_um")),
        "opd_rms_waves": _first(wf.get("rms"), wf.get("rms_waves"), wf.get("opd_rms_waves"),
                                pack.get("wavefront_rms_waves"), pack.get("opd_rms_waves")),
        "opd_pv_waves": _first(wf.get("pv"), wf.get("pv_waves"), wf.get("opd_pv_waves"),
                               pack.get("wavefront_pv_waves"), pack.get("opd_pv_waves")),
        "strehl": _first(psf.get("strehl"), pack.get("strehl"), wf.get("strehl")),
        "chromatic_shift_pv_um": _first(focus.get("max_range_um"), _shift_range(focus.get("shift_um")),
                                        pack.get("focal_shift_um"), pack.get("chromatic_focal_shift_um")),
    }
    return {key: _first(value, analysis.get(key)) for key, value in values.items()}
