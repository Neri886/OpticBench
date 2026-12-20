"""Optionally persisted scheme snapshots and flexible A/B comparisons with selectable & custom metrics."""

from __future__ import annotations

import json
import math
import os
import re
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import RLock
from typing import Any
from uuid import uuid4

from .models import BenchSpec

_RADIAL_KEYS = (
    "radial_r_um", "radial_profile_norm", "encircled_energy_r_um", "encircled_energy_frac",
)
_AXIAL_KEYS = (
    "axial_dz_mm", "axial_working_distance_mm", "axial_center_irradiance", "axial_fwhm_um",
    "axial_first_sidelobe_ratio", "axial_main_lobe_energy_fraction",
)
_CLIPPING_KEYS = ("clipped_low", "clipped_high", "clipped_1e2_low", "clipped_1e2_high")
_LENGTH_CLIPPING = {
    "bessel_fwhm_length_mm": _CLIPPING_KEYS[:2],
    "bessel_1e2_length_mm": _CLIPPING_KEYS[2:],
}
_MAX_CURVE_POINTS = 1024
_MAX_CUSTOM_METRICS = 64
_KEY_SLUG_RE = re.compile(r"[^0-9A-Za-z_\u4e00-\u9fff.-]+")

# Grouped built-in comparison metrics (mirrors automated sweep selectable metrics).
# Order of default Bessel/wave IDs matches historical default order for full compatibility.
COMPARE_METRIC_GROUPS: tuple[dict[str, str], ...] = (
    {"id": "bessel_geom", "name": "贝塞尔几何（滑轨追迹）"},
    {"id": "wave_energy", "name": "波动能量分布（Zemax 惠更斯 PSF / POP）"},
    {"id": "geom", "name": "几何焦位与结构（滑轨追迹）"},
    {"id": "imaging", "name": "成像与像差体检（LensBench / Zemax）"},
    {"id": "pack", "name": "专项评价包指标（体检快照）"},
    {"id": "custom", "name": "自定义 / AI 写入指标"},
)

BUILTIN_COMPARE_METRICS: tuple[dict[str, Any], ...] = (
    # --- Bessel geometric (fast_rail) ---
    {"id": "initial_bessel_length_mm", "label": "初始贝塞尔几何长度", "unit": "mm",
     "group": "bessel_geom", "source": "initial_bessel", "key": "length_mm", "default_bessel": True},
    {"id": "relayed_bessel_span_mm", "label": "中继贝塞尔几何跨度", "unit": "mm",
     "group": "bessel_geom", "source": "relayed_bessel", "key": "span_mm", "default_bessel": True},
    {"id": "relayed_bessel_mid_wd_mm", "label": "中继贝塞尔中点距末件", "unit": "mm",
     "group": "bessel_geom", "source": "relayed_bessel", "key": "mid_wd_mm", "default_bessel": False},
    {"id": "ring_mean_r_mm", "label": "下一元件处成环平均半径", "unit": "mm",
     "group": "bessel_geom", "source": "ring_zone", "key": "ring_mean_r_mm", "default_bessel": False},

    # --- Wave optics / energy distribution (Huygens PSF / POP) ---
    {"id": "bessel_fwhm_length_mm", "label": "波动贝塞尔有效长度 (FWHM)", "unit": "mm",
     "group": "wave_energy", "source": "axial_summary", "key": "bessel_fwhm_length_mm", "default_bessel": True},
    {"id": "bessel_1e2_length_mm", "label": "波动贝塞尔有效长度 (1/e²)", "unit": "mm",
     "group": "wave_energy", "source": "axial_summary", "key": "bessel_1e2_length_mm", "default_bessel": True},
    {"id": "best_main_lobe_fwhm_um", "label": "主瓣半高全宽 (FWHM)", "unit": "µm",
     "group": "wave_energy", "source": "axial_summary", "key": "best_main_lobe_fwhm_um", "default_bessel": True},
    {"id": "best_first_dark_ring_um", "label": "第一暗环半径 (r₀)", "unit": "µm",
     "group": "wave_energy", "source": "axial_summary", "key": "best_first_dark_ring_um", "default_bessel": True},
    {"id": "best_first_sidelobe_ratio", "label": "第一旁瓣峰值比", "unit": "%",
     "group": "wave_energy", "source": "axial_summary", "key": "best_first_sidelobe_ratio", "default_bessel": True},
    {"id": "best_main_lobe_energy_fraction", "label": "主瓣包围能量占比", "unit": "%",
     "group": "wave_energy", "source": "axial_summary", "key": "best_main_lobe_energy_fraction", "default_bessel": True},
    {"id": "best_sidelobe_energy_fraction", "label": "旁瓣总能量占比", "unit": "%",
     "group": "wave_energy", "source": "axial_summary", "key": "best_sidelobe_energy_fraction", "default_bessel": True},
    {"id": "best_center_irradiance", "label": "最佳面轴上峰值强度", "unit": "",
     "group": "wave_energy", "source": "axial_summary", "key": "best_center_irradiance", "default_bessel": True},

    # --- General geometric rail ---
    {"id": "best_focus_wd_mm", "label": "最佳几何焦点距末件", "unit": "mm",
     "group": "geom", "source": "fast_rail_diag", "key": "best_focus_wd_mm", "default_imaging": True},
    {"id": "best_focus_z_mm", "label": "最佳几何焦点位置 Z", "unit": "mm",
     "group": "geom", "source": "fast_rail_diag", "key": "best_focus_z_mm", "default_imaging": False},
    {"id": "paraxial_wd_mm", "label": "近轴焦点距末件", "unit": "mm",
     "group": "geom", "source": "fast_rail_diag", "key": "paraxial_wd_mm", "default_imaging": False},
    {"id": "marginal_wd_mm", "label": "边缘光线焦点距末件", "unit": "mm",
     "group": "geom", "source": "fast_rail_diag", "key": "marginal_wd_mm", "default_imaging": False},
    {"id": "total_length_mm", "label": "系统总长 (TOTR)", "unit": "mm",
     "group": "geom", "source": "fast_rail_diag", "key": "total_length_mm", "default_imaging": True},
    {"id": "vignetted_count", "label": "滑轨截光光线数", "unit": "条",
     "group": "geom", "source": "fast_rail_diag", "key": "vignetted_count", "default_imaging": False},

    # --- Imaging / aberration analysis (LensBench or Zemax Core) ---
    {"id": "effl_mm", "label": "有效焦距 (EFFL)", "unit": "mm",
     "group": "imaging", "source": "analysis", "key": "effl_mm", "default_imaging": True},
    {"id": "bfl_mm", "label": "后工作距 (BFL)", "unit": "mm",
     "group": "imaging", "source": "analysis", "key": "bfl_mm", "default_imaging": True},
    {"id": "working_fno", "label": "工作 F/# (WFNO)", "unit": "",
     "group": "imaging", "source": "analysis", "key": "working_fno", "default_imaging": False},
    {"id": "rms_spot_um", "label": "RMS 光斑半径", "unit": "µm",
     "group": "imaging", "source": "analysis", "key": "rms_spot_um", "default_imaging": True},
    {"id": "geo_spot_um", "label": "几何光斑半径 (GEO)", "unit": "µm",
     "group": "imaging", "source": "analysis", "key": "geo_spot_um", "default_imaging": False},
    {"id": "opd_rms_waves", "label": "波前 RMS", "unit": "λ",
     "group": "imaging", "source": "analysis", "key": "opd_rms_waves", "default_imaging": True},
    {"id": "opd_pv_waves", "label": "波前 PV", "unit": "λ",
     "group": "imaging", "source": "analysis", "key": "opd_pv_waves", "default_imaging": False},
    {"id": "strehl", "label": "斯特利尔率 (Strehl)", "unit": "",
     "group": "imaging", "source": "analysis", "key": "strehl", "default_imaging": True},
)

_BUILTIN_BY_ID: dict[str, dict[str, Any]] = {m["id"]: m for m in BUILTIN_COMPARE_METRICS}
_DEFAULT_BESSEL_IDS: tuple[str, ...] = tuple(m["id"] for m in BUILTIN_COMPARE_METRICS if m.get("default_bessel"))
_DEFAULT_IMAGING_IDS: tuple[str, ...] = tuple(m["id"] for m in BUILTIN_COMPARE_METRICS if m.get("default_imaging"))


def _number(value: Any) -> float | None:
    try:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None
    except (OverflowError, TypeError, ValueError):
        return None


def _series(data: dict[str, Any], key: str) -> list[float | None]:
    values = data.get(key)
    if not isinstance(values, list):
        return []
    if len(values) > _MAX_CURVE_POINTS:
        last = _MAX_CURVE_POINTS - 1
        return [_number(values[i * (len(values) - 1) // last]) for i in range(_MAX_CURVE_POINTS)]
    return [_number(v) for v in values]


def _slugify_metric_key(raw: str) -> str:
    cleaned = _KEY_SLUG_RE.sub("_", (raw or "").strip()).strip("_")
    return cleaned[:64]


def _normalize_custom_metrics(
    raw: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    default_source: str = "ai",
) -> dict[str, dict[str, Any]]:
    """Validate and normalize custom metrics into {key: {key, label, value, unit, description, source}}."""
    if not raw:
        return {}
    items: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            if isinstance(v, dict):
                items.append({"key": v.get("key") or k, **v})
            else:
                items.append({"key": str(k), "label": str(k), "value": v})
    elif isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                items.append(entry)
    else:
        raise ValueError("custom_metrics 必须为对象列表或键值字典。")

    out: dict[str, dict[str, Any]] = {}
    for entry in items:
        label = str(entry.get("label") or entry.get("name") or entry.get("key") or "").strip()
        raw_key = str(entry.get("key") or entry.get("id") or label).strip()
        if raw_key.startswith("custom:"):
            raw_key = raw_key[len("custom:"):]
        key = _slugify_metric_key(raw_key)
        if not key:
            continue
        if not label:
            label = key
        if len(label) > 80:
            label = label[:80]
        unit = str(entry.get("unit") or "").strip()[:24]
        desc = str(entry.get("description") or entry.get("note") or entry.get("formula") or "").strip()[:300]
        source = str(entry.get("source") or default_source).strip()[:24] or default_source
        val = _number(entry.get("value"))
        if val is None and entry.get("value") is not None:
            raise ValueError(f"自定义指标「{label}」的数值必须为有限实数。")
        out[key] = {
            "key": key,
            "label": label,
            "value": val,
            "unit": unit,
            "description": desc,
            "source": source,
        }
        if len(out) > _MAX_CUSTOM_METRICS:
            raise ValueError(f"单方案自定义指标数量不能超过 {_MAX_CUSTOM_METRICS} 项。")
    return out


def _extract_analysis_scalars(
    analysis: dict[str, Any] | None,
    zemax_core: dict[str, Any] | None,
) -> tuple[dict[str, float | None], dict[str, dict[str, Any]]]:
    """Extract standardized imaging scalars and metric-pack scalars from LensBench/Zemax analyses."""
    scalars: dict[str, float | None] = {}
    pack_metrics: dict[str, dict[str, Any]] = {}

    if isinstance(analysis, dict):
        par = (analysis.get("paraxial") or {}).get("data") if isinstance(analysis.get("paraxial"), dict) else analysis.get("paraxial")
        spot = (analysis.get("spot") or {}).get("data") if isinstance(analysis.get("spot"), dict) else analysis.get("spot")
        wf = (analysis.get("wavefront") or {}).get("data") if isinstance(analysis.get("wavefront"), dict) else analysis.get("wavefront")
        if isinstance(par, dict):
            scalars["effl_mm"] = _number(par.get("efl") if "efl" in par else par.get("effl_mm"))
            scalars["bfl_mm"] = _number(par.get("bfl") if "bfl" in par else par.get("bfl_mm"))
            scalars["working_fno"] = _number(par.get("working_fno") if "working_fno" in par else par.get("fno"))
        if isinstance(spot, dict):
            scalars["rms_spot_um"] = _number(spot.get("rms_radius_um") if "rms_radius_um" in spot else spot.get("rms_spot_um"))
            scalars["geo_spot_um"] = _number(spot.get("geo_radius_um") if "geo_radius_um" in spot else spot.get("geo_spot_um"))
        if isinstance(wf, dict):
            scalars["opd_rms_waves"] = _number(wf.get("rms_waves") if "rms_waves" in wf else wf.get("opd_rms_waves"))
            scalars["opd_pv_waves"] = _number(wf.get("pv_waves") if "pv_waves" in wf else wf.get("opd_pv_waves"))
            scalars["strehl"] = _number(wf.get("strehl"))
        for key in ("effl_mm", "bfl_mm", "working_fno", "rms_spot_um", "geo_spot_um", "opd_rms_waves", "opd_pv_waves", "strehl"):
            if scalars.get(key) is None and key in analysis:
                scalars[key] = _number(analysis.get(key))
        # Metric pack results (e.g., bessel_pack or other loaded packs)
        for m in (analysis.get("metric_results") or []):
            if not isinstance(m, dict):
                continue
            mid = _slugify_metric_key(str(m.get("id") or m.get("metric_id") or ""))
            val = _number(m.get("value"))
            if not mid or val is None:
                continue
            pack_metrics[mid] = {
                "key": mid,
                "label": str(m.get("name") or mid)[:80],
                "value": val,
                "unit": str(m.get("unit") or "")[:24],
                "pack_id": str(m.get("pack_id") or "pack"),
                "description": str(m.get("description") or "")[:240],
            }

    if isinstance(zemax_core, dict):
        zs = zemax_core.get("summary") if isinstance(zemax_core.get("summary"), dict) else zemax_core
        if isinstance(zs, dict):
            mapping = (
                ("effl_mm", ("effl_mm", "efl_mm")),
                ("bfl_mm", ("bfl_mm", "working_distance_mm")),
                ("working_fno", ("wfno", "working_fno")),
                ("rms_spot_um", ("rms_spot_um",)),
                ("geo_spot_um", ("geo_spot_um",)),
                ("opd_rms_waves", ("opd_rms_waves",)),
                ("opd_pv_waves", ("opd_pv_waves",)),
                ("strehl", ("strehl",)),
            )
            for target_k, candidates in mapping:
                for ck in candidates:
                    v = _number(zs.get(ck))
                    if v is not None:
                        scalars[target_k] = v
                        break

    return {k: v for k, v in scalars.items() if v is not None}, pack_metrics


def atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False), encoding="utf-8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class SchemeCompareStore:
    """Retain the latest 16 saves in FIFO order; exact names resolve newest first."""

    def __init__(self, storage_path: Path | None = None) -> None:
        self._lock = RLock()
        self.bind_storage(storage_path)

    def bind_storage(self, path: Path | None) -> None:
        with self._lock:
            snapshots = json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else []
            self._snapshots = {s["id"]: s for s in snapshots[-16:]}
            self.storage_path = path

    def _persist(self) -> None:
        if self.storage_path is not None:
            try:
                atomic_json(self.storage_path, list(self._snapshots.values()))
            except Exception:
                self.bind_storage(self.storage_path)
                raise

    def save_snapshot(
        self, name: str, spec: BenchSpec | dict[str, Any], *,
        fast_rail: dict[str, Any] | None = None, huygens: dict[str, Any] | None = None,
        pop: dict[str, Any] | None = None, analysis: dict[str, Any] | None = None,
        zemax_core: dict[str, Any] | None = None,
        custom_metrics: list[dict[str, Any]] | dict[str, Any] | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        if len(name) > 120 or len(notes) > 2000:
            raise ValueError("方案名称或备注超过长度上限（名称 120 字，备注 2000 字）。")
        bench = spec if isinstance(spec, BenchSpec) else BenchSpec.model_validate(spec)
        wave_source = "huygens" if huygens else "pop" if pop else None
        wave = huygens or pop or {}
        axial = wave.get("axial_summary") or {}
        best = axial.get("best_plane_index", wave.get("best_plane_index"))
        planes = wave.get("planes") or []
        plane = planes[best] if type(best) is int and 0 <= best < len(planes) else {}
        profile = plane.get("profile") or {}
        config = wave.get("config") or {}
        source = bench.source
        wavelength = _number(config.get("wavelength_um", wave.get("wavelength_um")))
        if wavelength is None and (wave_nm := _number(config.get("wave_nm"))) is not None:
            wavelength = wave_nm / 1000
        if wave_source and wavelength is None:
            wave_index = config.get("wave_index")
            idx = wave_index - 1 if type(wave_index) is int and 1 <= wave_index <= len(source.wavelengths_um) else source.primary_index
            wavelength = _number(source.wavelengths_um[idx])
        normalize = config.get("normalize")
        analysis_scalars, pack_metrics = _extract_analysis_scalars(analysis, zemax_core)
        custom_map = _normalize_custom_metrics(custom_metrics, default_source="ai")

        summary = {
            "element_count": len(bench.elements),
            "element_names": [e.name for e in bench.elements],
            "wavelengths_um": list(source.wavelengths_um),
            "epd_mm": source.aperture_value if source.aperture_type == "EPD" else None,
            "apodization": {"type": source.apodization_type, "factor": source.apodization_factor},
            "fast_rail": {"diagnostics": deepcopy((fast_rail or {}).get("diagnostics") or {})},
            "wave_source": wave_source,
            "wavelength_um": wavelength,
            "normalize": normalize if isinstance(normalize, bool) else False if wave_source == "pop" else None,
            "image_delta_um": _number(config.get("image_delta_um", plane.get("dx_um"))),
            "window_um": _number(plane.get("box_um", config.get("window_um"))),
            **{k: axial.get(k) is True for k in _CLIPPING_KEYS},
            "axial_summary": {k: v for k, v in axial.items() if v is None or isinstance(v, bool) or _number(v) is not None},
            "wave_config": {k: config[k] for k in ("wave_index", "field_index", "image_delta_um", "normalize", "use_centroid")
                            if k in config and (isinstance(config[k], bool) or _number(config[k]) is not None)},
            "analysis": analysis_scalars,
            "pack_metrics": pack_metrics,
            "custom_metrics": custom_map,
        }
        with self._lock:
            sid = f"snap_{uuid4().hex[:8]}"
            while sid in self._snapshots:
                sid = f"snap_{uuid4().hex[:8]}"
            snapshot = {
                "id": sid, "created_at": datetime.now(timezone.utc).isoformat(),
                "name": name, "notes": notes, "spec": bench.model_dump(mode="json"),
                "summary": summary,
                "wave": {**{k: _series(profile, k) for k in _RADIAL_KEYS},
                         **{k: _series(axial, k) for k in _AXIAL_KEYS}},
            }
            self._snapshots[sid] = snapshot
            if len(self._snapshots) > 16:
                del self._snapshots[next(iter(self._snapshots))]
            self._persist()
            return deepcopy(snapshot)

    def set_custom_metrics(
        self,
        ref: str,
        custom_metrics: list[dict[str, Any]] | dict[str, Any],
        *,
        replace: bool = False,
        remove_keys: list[str] | None = None,
        default_source: str = "ai",
    ) -> dict[str, Any]:
        """Add, update, or remove custom metrics on an existing snapshot."""
        normalized = _normalize_custom_metrics(custom_metrics, default_source=default_source)
        with self._lock:
            snap = self._find(ref)
            if snap is None:
                raise KeyError(ref)
            existing = {} if replace else dict(snap["summary"].get("custom_metrics") or {})
            for rk in (remove_keys or []):
                k = str(rk).strip()
                if k.startswith("custom:"):
                    k = k[len("custom:"):]
                existing.pop(k, None)
            existing.update(normalized)
            if len(existing) > _MAX_CUSTOM_METRICS:
                raise ValueError(f"单方案自定义指标数量不能超过 {_MAX_CUSTOM_METRICS} 项。")
            snap["summary"]["custom_metrics"] = existing
            self._persist()
            return deepcopy(snap)

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            return deepcopy([{k: s[k] for k in ("id", "created_at", "name", "notes", "summary")}
                             for s in self._snapshots.values()])

    def _find(self, ref: str) -> dict[str, Any] | None:
        return self._snapshots.get(ref) or next(
            (s for s in reversed(self._snapshots.values()) if s["name"] == ref), None,
        )

    def get_snapshot(self, ref: str) -> dict[str, Any] | None:
        with self._lock:
            return deepcopy(self._find(ref))

    def delete_snapshot(self, ref: str) -> bool:
        with self._lock:
            snapshot = self._find(ref)
            if snapshot is None:
                return False
            del self._snapshots[snapshot["id"]]
            self._persist()
            return True

    def clear(self) -> None:
        with self._lock:
            self._snapshots.clear()
            self._persist()

    def metric_catalog(self, ref_a: str | None = None, ref_b: str | None = None) -> dict[str, Any]:
        """Return grouped selectable metrics (built-ins + pack metrics + custom metrics from snapshots)."""
        with self._lock:
            if ref_a or ref_b:
                snaps = [s for s in (self._find(ref_a) if ref_a else None, self._find(ref_b) if ref_b else None) if s]
            else:
                snaps = list(self._snapshots.values())
            snaps_copy = deepcopy([s["summary"] for s in snaps])

        has_bessel_context = any(_summary_has_bessel_or_wave(s) for s in snaps_copy) if snaps_copy else True
        items: list[dict[str, Any]] = []
        for m in BUILTIN_COMPARE_METRICS:
            default_on = bool(m.get("default_bessel")) if has_bessel_context else bool(m.get("default_imaging"))
            has_data = any(_extract_builtin_value(s, m) is not None for s in snaps_copy)
            items.append({
                "id": m["id"],
                "label": m["label"],
                "unit": m["unit"],
                "group": m["group"],
                "default_on": default_on,
                "has_data": has_data,
                "custom": False,
            })

        # Dynamic pack metrics present on snapshots
        pack_seen: dict[str, dict[str, Any]] = {}
        for s in snaps_copy:
            for k, pm in (s.get("pack_metrics") or {}).items():
                if k not in pack_seen:
                    pack_seen[k] = pm
        for k, pm in pack_seen.items():
            items.append({
                "id": f"pack:{k}",
                "label": pm["label"],
                "unit": pm.get("unit", ""),
                "group": "pack",
                "default_on": False,
                "has_data": True,
                "custom": False,
                "description": pm.get("description", ""),
            })

        # Dynamic custom / AI-written metrics present on snapshots
        custom_seen: dict[str, dict[str, Any]] = {}
        for s in snaps_copy:
            for k, cm in (s.get("custom_metrics") or {}).items():
                if k not in custom_seen:
                    custom_seen[k] = cm
        for k, cm in custom_seen.items():
            items.append({
                "id": f"custom:{k}",
                "label": cm["label"],
                "unit": cm.get("unit", ""),
                "group": "custom",
                "default_on": True,
                "has_data": True,
                "custom": True,
                "source": cm.get("source", "ai"),
                "description": cm.get("description", ""),
            })

        return {
            "groups": list(COMPARE_METRIC_GROUPS),
            "metrics": items,
            "recommended_ids": [m["id"] for m in items if m["default_on"]],
        }

    def compare_snapshots(
        self,
        ref_a: str,
        ref_b: str,
        *,
        metrics: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            a, b = self._find(ref_a), self._find(ref_b)
        if a is None:
            raise KeyError(ref_a)
        if b is None:
            raise KeyError(ref_b)

        sa, sb = a["summary"], b["summary"]
        selected_specs = _resolve_selected_metrics(sa, sb, metrics)
        rows = [_metric_row(sa, sb, spec) for spec in selected_specs]
        wa, wb = sa["wave_source"], sb["wave_source"]
        warnings = list(dict.fromkeys(
            row["incomparable_reason"] for row in rows if row["incomparable_reason"]
        ))
        needs_wave = any(spec.get("source") == "axial_summary" for spec in selected_specs)
        if needs_wave and (not wa or not wb):
            warnings.append("至少一组缺少波动仿真结果；空白波动指标不可比较。")

        highlights = [f"不可直接比较：{reason}" for reason in warnings]
        by_id = {row["id"]: row for row in rows}
        if (r := by_id.get("relayed_bessel_span_mm")) and r["pct_diff"] is not None:
            highlights.append(f"中继几何跨度：B 相对 A 变化 {r['pct_diff']:+.1f}%。")
        if (r := by_id.get("bessel_fwhm_length_mm")) and r["pct_diff"] is not None:
            highlights.append(f"轴向半高有效长度：B 相对 A 变化 {r['pct_diff']:+.1f}%。")
        for mid in ("best_main_lobe_fwhm_um", "best_first_sidelobe_ratio"):
            if (r := by_id.get(mid)) and r["ratio_b_over_a"] is not None:
                highlights.append(f"{r['label']}：B 为 A 的 {r['ratio_b_over_a']:.2f} 倍。")
        main, side = by_id.get("best_main_lobe_energy_fraction"), by_id.get("best_sidelobe_energy_fraction")
        if main and side and main["comparable"] and side["comparable"]:
            highlights.append(f"主瓣 / 旁瓣能量：A 为 {main['val_a']:.1f}% / {side['val_a']:.1f}%，"
                              f"B 为 {main['val_b']:.1f}% / {side['val_b']:.1f}%。")
        for mid in ("best_focus_wd_mm", "rms_spot_um", "strehl"):
            if (r := by_id.get(mid)) and r["comparable"] and r["delta"] is not None:
                unit = f" {r['unit']}" if r["unit"] else ""
                highlights.append(f"{r['label']}：A = {r['val_a']:.4g}{unit}，B = {r['val_b']:.4g}{unit}（差值 {r['delta']:+.4g}{unit}）。")
        for r in rows:
            if r.get("custom") and r["comparable"] and r["delta"] is not None:
                unit = f" {r['unit']}" if r["unit"] else ""
                highlights.append(f"自定义指标「{r['label']}」：A = {r['val_a']:.4g}{unit}，B = {r['val_b']:.4g}{unit}（差值 {r['delta']:+.4g}{unit}）。")

        return deepcopy({
            "id_a": a["id"], "id_b": b["id"], "name_a": a["name"], "name_b": b["name"],
            "summary_a": sa, "summary_b": sb,
            "selected_metric_ids": [spec["id"] for spec in selected_specs],
            "metrics_table": rows,
            "overlays": {
                "radial": {k: {"name": s["name"], "r_um": s["wave"]["radial_r_um"],
                               "intensity_norm": s["wave"]["radial_profile_norm"]} for k, s in (("a", a), ("b", b))},
                "encircled": {k: {"name": s["name"], "r_um": s["wave"]["encircled_energy_r_um"],
                                  "ee_frac": s["wave"]["encircled_energy_frac"]} for k, s in (("a", a), ("b", b))},
                "axial": {"a": _axial_overlay(a), "b": _axial_overlay(b)},
            },
            "highlights": highlights,
            "compatibility_warnings": warnings,
        })


def _summary_has_bessel_or_wave(summary: dict[str, Any]) -> bool:
    diag = (summary.get("fast_rail") or {}).get("diagnostics") or {}
    if diag.get("has_axicon") or diag.get("initial_bessel") or diag.get("relayed_bessel"):
        return True
    if summary.get("wave_source"):
        return True
    return False


def _collect_custom_specs(sa: dict[str, Any], sb: dict[str, Any]) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for summary in (sa, sb):
        for k, cm in (summary.get("custom_metrics") or {}).items():
            if k not in merged:
                merged[k] = {
                    "id": f"custom:{k}",
                    "key": k,
                    "label": cm.get("label") or k,
                    "unit": cm.get("unit") or "",
                    "group": "custom",
                    "source": "custom",
                    "custom": True,
                    "metric_source": cm.get("source") or "ai",
                    "description": cm.get("description") or "",
                }
            else:
                if not merged[k]["unit"] and cm.get("unit"):
                    merged[k]["unit"] = cm["unit"]
                if not merged[k]["description"] and cm.get("description"):
                    merged[k]["description"] = cm["description"]
    return merged


def _collect_pack_specs(sa: dict[str, Any], sb: dict[str, Any]) -> dict[str, dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for summary in (sa, sb):
        for k, pm in (summary.get("pack_metrics") or {}).items():
            if k not in merged:
                merged[k] = {
                    "id": f"pack:{k}",
                    "key": k,
                    "label": pm.get("label") or k,
                    "unit": pm.get("unit") or "",
                    "group": "pack",
                    "source": "pack",
                    "custom": False,
                    "description": pm.get("description") or "",
                }
    return merged


def _resolve_selected_metrics(
    sa: dict[str, Any],
    sb: dict[str, Any],
    requested: list[str] | None,
) -> list[dict[str, Any]]:
    custom_specs = _collect_custom_specs(sa, sb)
    pack_specs = _collect_pack_specs(sa, sb)

    if requested is None:
        has_bessel = _summary_has_bessel_or_wave(sa) or _summary_has_bessel_or_wave(sb)
        base_ids = _DEFAULT_BESSEL_IDS if has_bessel else _DEFAULT_IMAGING_IDS
        specs = [_BUILTIN_BY_ID[mid] for mid in base_ids]
        # Always append any custom / AI-written metrics present on either snapshot.
        specs.extend(custom_specs.values())
        return specs

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_id in requested:
        mid = str(raw_id or "").strip()
        if not mid:
            continue
        spec: dict[str, Any] | None = None
        if mid in _BUILTIN_BY_ID:
            spec = _BUILTIN_BY_ID[mid]
        elif mid.startswith("custom:"):
            ck = mid[len("custom:"):]
            spec = custom_specs.get(ck) or {
                "id": mid, "key": ck, "label": ck, "unit": "",
                "group": "custom", "source": "custom", "custom": True, "description": "",
            }
        elif mid.startswith("pack:"):
            pk = mid[len("pack:"):]
            spec = pack_specs.get(pk) or {
                "id": mid, "key": pk, "label": pk, "unit": "",
                "group": "pack", "source": "pack", "custom": False, "description": "",
            }
        elif mid in custom_specs:
            spec = custom_specs[mid]
        elif mid in pack_specs:
            spec = pack_specs[mid]
        if spec is not None and spec["id"] not in seen:
            seen.add(spec["id"])
            out.append(spec)
    return out


def _extract_builtin_value(summary: dict[str, Any], spec: dict[str, Any]) -> float | None:
    src = spec["source"]
    key = spec["key"]
    if src == "axial_summary":
        raw = _number((summary.get("axial_summary") or {}).get(key))
    elif src == "fast_rail_diag":
        diag = (summary.get("fast_rail") or {}).get("diagnostics") or {}
        raw = _number(diag.get(key))
    elif src == "analysis":
        raw = _number((summary.get("analysis") or {}).get(key))
    elif src == "pack":
        pm = (summary.get("pack_metrics") or {}).get(key)
        raw = _number(pm.get("value")) if isinstance(pm, dict) else None
    elif src == "custom":
        cm = (summary.get("custom_metrics") or {}).get(key)
        raw = _number(cm.get("value")) if isinstance(cm, dict) else None
    else:
        diag = (summary.get("fast_rail") or {}).get("diagnostics") or {}
        sub = diag.get(src)
        raw = _number(sub.get(key)) if isinstance(sub, dict) else None
    if raw is not None and spec.get("unit") == "%" and src == "axial_summary":
        return raw * 100.0
    return raw


def _wave_incompatibility(a: dict[str, Any], b: dict[str, Any], key: str) -> str | None:
    if a["wave_source"] and b["wave_source"] and a["wave_source"] != b["wave_source"]:
        return "物理光学引擎不同"
    wa, wb = a["wavelength_um"], b["wavelength_um"]
    if wa is not None and wb is not None and abs(wa - wb) > 1e-4:
        return "分析波长不同"
    if key in _LENGTH_CLIPPING or key == "best_center_irradiance":
        na, nb = a["normalize"], b["normalize"]
        if na is not None and nb is not None and na != nb:
            return "归一化口径不同"
    if key in ("best_main_lobe_energy_fraction", "best_sidelobe_energy_fraction"):
        xa, xb = a["window_um"], b["window_um"]
        da, db = a["image_delta_um"], b["image_delta_um"]
        if (xa and xb and max(xa, xb) > 1.05 * min(xa, xb)) or (da and db and da != db):
            return "像面窗口尺寸不同，能量占比不可直接对比"
    if any(a[k] or b[k] for k in _LENGTH_CLIPPING.get(key, ())):
        return "轴向扫描范围存在截断（仅下界）"
    return None


def _metric_row(a: dict[str, Any], b: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    va = _extract_builtin_value(a, spec)
    vb = _extract_builtin_value(b, spec)
    reason = _wave_incompatibility(a, b, spec["key"]) if spec["source"] == "axial_summary" else None
    comparable = reason is None and va is not None and vb is not None
    delta = vb - va if comparable else None
    ratio = vb / va if comparable and va else None
    return {
        "id": spec["id"],
        "group": spec.get("group", ""),
        "label": spec["label"],
        "unit": spec.get("unit", ""),
        "custom": bool(spec.get("custom")),
        "source": spec.get("metric_source") or spec.get("source", ""),
        "description": spec.get("description", ""),
        "val_a": va,
        "val_b": vb,
        "delta": delta,
        "ratio_b_over_a": ratio,
        "pct_diff": (ratio - 1) * 100 if ratio is not None else None,
        "comparable": comparable,
        "incomparable_reason": reason,
    }


def _axial_overlay(snapshot: dict[str, Any]) -> dict[str, Any]:
    wave = snapshot["wave"]
    peak_z = snapshot["summary"]["axial_summary"].get("best_working_distance_mm")
    z = wave["axial_working_distance_mm"]
    if not z:
        z = wave["axial_dz_mm"]
        peak_z = snapshot["summary"]["axial_summary"].get("best_dz_mm")
    points = sorted(((x, y) for x, y in zip(z, wave["axial_center_irradiance"]) if x is not None), key=lambda p: p[0])
    peak = max((y for _, y in points if y is not None), default=0.0)
    if peak_z is None or peak <= 0:
        points = []
    return {
        "name": snapshot["name"], "dz_centered_mm": [x - peak_z for x, _ in points],
        "center_irradiance_norm": [y / peak if y is not None else None for _, y in points],
    }
