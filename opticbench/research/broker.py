"""One point at a time on a private prescription, with no backend substitution."""

import math
import time
import tempfile

import numpy as np
from .diagnostics import diagnose

from ..compiler import compile_bench
from ..engine import apply_axis_value
from .comparison import acquisition_capability, is_normalization_allowed
from ..models import BenchSpec, SweepAxis, ZemaxHuygensRequest, ZemaxPopRequest
from . import jobs
from .store import QUOTA, checkpoint, digest, read_plane, save_plane


def dataset_capability(c, d):
    config = d.get("config", {})
    propagation = config.get("propagation", c.get("propagation"))
    backend = config.get("backend", c.get("backend"))
    ceiling = acquisition_capability(propagation, backend)
    if d.get("quantity") != "pop_irradiance" or c.get("propagation") != "pop" or c.get("backend") != "zemax":
        ceiling = "unit_integral"
    cap = d.get("normalization_capability", ceiling)
    if not is_normalization_allowed(ceiling, cap) or not is_normalization_allowed(
            cap, c.get("normalization_policy", "peak_normalized")):
        raise ValueError("normalization_incompatible: " + ceiling)
    return cap


def variant(spec, contract, value):
    axis = SweepAxis(**contract["axis"])
    if not min(axis.start, axis.stop) <= value <= max(axis.start, axis.stop):
        raise ValueError("候选点超出预注册范围")
    if (
        axis.target == "chamber"
        or axis.param.startswith("params.")
        and not any(
            e.id == axis.element_id and axis.param[7:] in e.params
            for e in spec.elements
        )
    ):
        raise ValueError("扫描参数不适用于当前处方")
    if axis.target == "element" and not any(
        e.id == axis.element_id and not e.bypassed for e in spec.elements
    ):
        raise ValueError("不存在的元件或元件已旁路")
    trial = apply_axis_value(spec, axis, value)
    if contract.get("fixed_detector"):
        original = next(
            e.spacing_before_mm for e in spec.elements if e.id == axis.element_id
        )
        trial.image_plane.distance_mm -= value - original
    trial.image_plane.auto_focus = False
    return BenchSpec.model_validate(trial.model_dump())


def backend_version(run, backend):
    if backend == "zemax":
        status = run.services.zemax_service.status()
        if not status.get("connected") or status.get("mode") != "standalone":
            raise ValueError("需先连接 standalone Zemax 并同步基线")
        if not status.get("version"):
            raise ValueError("无法识别 Zemax 版本")
        return str(status["version"])
    exe = run.services.sim_service.worker.lb_exe
    return f"{exe.name}:{exe.stat().st_size}:{exe.stat().st_mtime_ns}"


def pupil_points(rings):
    if not rings:
        return []
    return [(0.0, 0.0)] + [
        (
            0.99 * i / rings * math.cos(j * math.pi / (3 * i)),
            0.99 * i / rings * math.sin(j * math.pi / (3 * i)),
        )
        for i in range(1, rings + 1)
        for j in range(6 * i)
    ]


def _surface_indices(path):
    indices = []
    for pos, r in enumerate(path):
        raw = r.get("surface")
        if isinstance(raw, int) and not isinstance(raw, bool):
            indices.append(raw)
            continue
        text = str(raw).strip().upper()
        if text == "OBJ":
            indices.append(0)
        elif text == "IMA":
            indices.append((indices[-1] + 1) if indices else pos)
        else:
            try:
                indices.append(int(text))
            except ValueError:
                indices.append((indices[-1] + 1) if indices else pos)
    return indices


def lens_rays(points, results, *, expected_wave_um=None):
    rows = []
    surfaces = None
    for (px, py), result in zip(points, results, strict=True):
        d = result.get("data") or {}
        if expected_wave_um is not None and "wave_um" in d:
            actual = d["wave_um"]
            if (isinstance(actual, bool) or not isinstance(actual, (str, int, float))
                    or not math.isclose(float(actual), expected_wave_um, rel_tol=1e-4, abs_tol=1e-5)):
                raise ValueError(f"LensBench ray wave_um mismatch: {actual} != {expected_wave_um}")
        path = d.get("rows") or []
        if result.get("isError") or not path or len(path) > 128:
            raise ValueError("capability_missing: LensBench 逐面光线缺失")
        indices = _surface_indices(path)
        if surfaces is not None and surfaces != indices:
            raise ValueError("光线丢失，路径不完整")
        surfaces = indices
        for surf_idx, r in zip(indices, path, strict=True):
            vig = r.get("vignette", r.get("vignetted"))
            err = int(d.get("lost_at") is not None)
            rows.append(
                [
                    px,
                    py,
                    surf_idx,
                    *[float(r[k]) for k in ("x", "y", "z", "L", "M", "N")],
                    err,
                    -1 if vig is None else int(vig),
                    int(not err and not vig),
                ]
            )
    return sorted(rows, key=lambda row: row[2])


def capture(run, spec, cfg):
    n, pitch, pupil = cfg["pixels"], cfg["pitch_um"], cfg["pupil"]
    field, wave = cfg["field"], cfg["wave"]
    pts = pupil_points(cfg.get("ray_rings", 0))
    if cfg["backend"] == "zemax":
        req = ZemaxHuygensRequest(
            spec=spec,
            field_index=field,
            wave_index=wave,
            pupil_sampling=pupil,
            image_sampling=n,
            image_delta_um=pitch,
            normalize=False,
            z_scan=False,
        )
        if cfg.get("propagation") == "pop":
            req = ZemaxPopRequest(
                spec=spec,
                field_index=field,
                wave_index=wave,
                sampling=n,
                output_box_um=n * pitch,
                beam_type=cfg["beam"],
                waist_mm=cfg["waist_mm"],
                init_width_mm=cfg["input_width_mm"],
            )
        result = run.services.zemax_service.research_plane(run.spec, req, pupils=pts)
        if any(
            result["config"][k] != v
            for k, v in req.model_dump().items()
            if k
            in (
                "field_index",
                "wave_index",
                "normalize",
                "sampling",
                "data_type",
                "image_sampling",
                "pupil_sampling",
            )
        ):
            raise ValueError("引擎实际采集配置不匹配")
        plane = result["planes"][0]
        if not math.isclose(
            plane["working_distance_mm"],
            spec.image_plane.distance_mm,
            rel_tol=1e-6,
            abs_tol=1e-6,
        ):
            raise ValueError("Zemax 实际工作距离与处方不一致")
        if not plane.get("ok", True) or plane.get("messages"):
            raise ValueError(
                "引擎未确认有效波动数据：" + str(plane.get("messages"))[:300]
            )
        return (
            plane["x_um"],
            plane["y_um"],
            plane["z"],
            result.get("rays", {}).get("rows"),
        )
    wave_um = float(spec.source.wavelengths_um[wave - 1])
    worker = run.services.sim_service.worker
    with tempfile.TemporaryDirectory(dir=run.services.jobs_root) as folder:
        from pathlib import Path

        if pts and (spec.source.fields[field - 1].x or spec.source.fields[field - 1].y):
            raise ValueError("capability_missing: LensBench 光线仅确认轴上归一化坐标")
        row, *traces = worker.run_session_batch(
            compile_bench(spec).lens_text,
            Path(folder),
            [
                (
                    "huygens_psf",
                    dict(
                        field=field,
                        wave=wave,
                        sampling=pupil,
                        pixels=n,
                        delta=pitch,
                        detail="full",
                    ),
                )
            ]
            + [
                ("ray", dict(hx=0.0, hy=0.0, px=x, py=y, wave=wave_um, detail="full"))
                for x, y in pts
            ],
        )
    if row.get("isError"):
        raise ValueError(
            "LensBench 未返回完整 Huygens 网格：" + str(row.get("text", ""))[:240]
        )
    data = row["data"]
    return (
        data["x_um"],
        data["y_um"],
        data["psf"],
        lens_rays(pts, traces, expected_wave_um=wave_um) if pts else None,
    )


def check_grid(raw, cfg):
    x, y, a = (np.asarray(v, dtype=np.float64) for v in raw[:3])
    n = cfg["pixels"]
    allowed = (n, n + 1) if cfg.get("backend") == "lensbench" else (n,)
    m = x.shape[0] if x.ndim == 1 else -1
    if m not in allowed or x.shape != (m,) or y.shape != (m,) or a.shape != (m, m):
        raise ValueError("原始网格尺寸不符，不接受降采样预览")
    for axis in (x, y):
        if not np.allclose(np.diff(axis), cfg["pitch_um"], rtol=1e-4, atol=1e-8):
            raise ValueError("实际坐标轴步长与请求不符")
    if not np.isfinite(a).all() or a.min() < 0 or not 0 < a.sum() < math.inf:
        raise ValueError("强度含非有限值、负数或无通光")
    k = max(1, m // 20)
    edge = float(1 - a[k:-k, k:-k].sum() / a.sum())
    grid = dict(x_um=x, y_um=y, intensity=a)
    pts = pupil_points(cfg.get("ray_rings", 0))
    if pts:
        rays = np.asarray(raw[3], dtype=np.float64)
        if (
            rays.ndim != 2
            or rays.shape[1] != 12
            or not 0 < len(rays) <= 128 * len(pts)
            or len(rays) % len(pts)
        ):
            raise ValueError("不完整光线")
        if (
            not np.allclose(rays[:, :2].reshape(-1, len(pts), 2), pts)
            or not np.isfinite(rays[:, [2, 9, 10, 11]]).all()
        ):
            raise ValueError("光瞳点次序错误")
        if not np.isfinite(rays[rays[:, 11] == 1]).all():
            raise ValueError("有效光线坐标错误")
        grid["rays"] = rays
    return grid, max(0.0, edge)


def acquire(root, state, run, value, sampling, tag="base"):
    c = state["contract"]
    trial = variant(run.spec, c, value)
    cfg = dict(
        sampling,
        backend=c["backend"],
        version=state["version"],
        wave_um=trial.source.wavelengths_um[sampling["wave"] - 1],
        field_xy=trial.source.fields[sampling["field"] - 1].model_dump(mode="json"),
    )
    if cfg["backend"] == "lensbench" and cfg.get("ray_rings", 0) > 0:
        cfg["ray_schema_v"] = 2
    zs = cfg.pop("z_mm")
    key = digest([state["baseline"], cfg, value, zs, tag])
    dataset = state["datasets"].setdefault(
        key,
        dict(
            value=value,
            config=cfg,
            z_mm=zs,
            variant=tag,
            status="partial",
            planes=[],
            fidelity="engine_wave",
            backend_config_hash=digest([cfg, zs]),
            quantity="pop_irradiance"
            if c["propagation"] == "pop"
            else "relative_intensity",
            rays=dict(
                columns="px,py,surface,x_mm,y_mm,z_mm,L,M,N,error,vignette,valid",
                opd="unavailable",
                coordinates="surface_local"
                if c["backend"] == "zemax"
                else "LensBench native",
                unknown_vignette=-1,
            )
            if c["ray_rings"]
            else None,
            normalization_capability=acquisition_capability(c["propagation"], c["backend"]),
            normalization="native; no per-plane rescaling by OpticBench",
            layout="intensity[z,y,x]",
        ),
    )
    dataset["normalization_capability"] = dataset_capability(c, dataset)
    used = sum(p.stat().st_size for p in root.parent.glob("*/*") if p.is_file())
    grids = []
    for i, z in enumerate(zs):
        jobs.check(root, run)
        if i < len(dataset["planes"]):
            ref = dataset["planes"][i]
            grid = read_plane(root, ref["key"], ref["checksum"])
        else:
            if state.get("elapsed", 0) >= c["engine_seconds"]:
                raise ValueError("引擎时间预算耗尽")
            if (
                used
                + len(pupil_points(c["ray_rings"])) * 128 * 96
                + (cfg["pixels"] ** 2 + 2 * cfg["pixels"]) * 8
                + 4096
                > QUOTA
            ):
                raise ValueError("项目实验存储超过 512 MiB")
            if state["calls"] >= c["plane_budget"]:
                raise ValueError("采集预算已耗尽")
            spec = trial.model_copy(deep=True)
            spec.image_plane.distance_mm += z
            if spec.image_plane.distance_mm <= 0:
                raise ValueError("采集面距离必须为正")
            plane_key = digest([key, i])
            state["calls"] += 1
            state["inflight"] = plane_key
            state["intent"] = dict(
                request_id=state["job"]["request_id"],
                dataset_id=key,
                index=i,
                plane_key=plane_key,
            )
            checkpoint(root, state)
            if run.event_cb:
                run.event_cb(
                    "research_progress",
                    dict(
                        id=state["id"],
                        phase=state["phase"],
                        job=state["job"].copy(),
                        calls=state["calls"],
                        budget=c["plane_budget"],
                        value=value,
                        z_mm=z,
                    ),
                )
            start = time.monotonic()
            try:
                raw = capture(run, spec, cfg)
            except ValueError:
                state.pop("inflight")
                raise
            finally:
                state["elapsed"] = state.get("elapsed", 0) + time.monotonic() - start
            state.pop("inflight")
            grid, edge = check_grid(raw, cfg)
            fraction = None
            vignette = None
            if "rays" in grid:
                rays = grid["rays"][-len(pupil_points(c["ray_rings"])) :]
                fraction = float(rays[:, 11].mean())
                if (rays[:, 10] >= 0).all():
                    vignette = float((rays[:, 10] != 0).mean())
                if c["min_ray_fraction"] and (
                    vignette is None or fraction < c["min_ray_fraction"]
                ):
                    raise ValueError("有效光线不足或渐晕未知")
            checksum = save_plane(root, plane_key, grid)
            state.pop("intent", None)
            used += sum(a.nbytes for a in grid.values()) + 1024
            dataset["planes"].append(
                dict(
                    key=plane_key,
                    checksum=checksum,
                    edge=edge,
                    valid_fraction=fraction,
                    vignette_fraction=vignette,
                    distance_mm=spec.image_plane.distance_mm,
                    diagnostics=diagnose(grid, c).compact(),
                    health=dict(
                        finite="pass",
                        grid="pass",
                        edge="pass" if edge <= c["max_edge"] else "fail",
                        phase="not_applicable",
                        vignetting="unknown"
                        if vignette is None
                        else ("detected" if vignette else "clear"),
                        saturation="unknown",
                    ),
                    pitch_um=float(grid["x_um"][1] - grid["x_um"][0]),
                    origin_um=[float(grid["x_um"][0]), float(grid["y_um"][0])],
                    spec_hash=digest(spec.model_dump(mode="json")),
                )
            )
            checkpoint(root, state)
        if grids and any(
            not np.array_equal(grids[0][k], grid[k]) for k in ("x_um", "y_um")
        ):
            raise ValueError("轴向扫描坐标原点或步长不一致")
        grids.append(grid)
    stack = dict(x_um=grids[0]["x_um"], y_um=grids[0]["y_um"], z_mm=zs,
                 intensity=np.stack([g["intensity"] for g in grids]))
    dataset["diagnostics"] = diagnose(stack, c).compact()
    dataset["status"] = "done"
    checkpoint(root, state)
    return key


def arrays(root, data):
    if data["status"] != "done" or len(data["planes"]) != len(data["z_mm"]):
        raise ValueError("不完整数据集不能参与验收")
    planes = [read_plane(root, p["key"], p["checksum"]) for p in data["planes"]]
    return dict(
        **(
            {"rays": np.stack([p["rays"] for p in planes])}
            if "rays" in planes[0]
            else {}
        ),
        x_um=planes[0]["x_um"],
        y_um=planes[0]["y_um"],
        intensity=np.stack([p["intensity"] for p in planes]),
        z_mm=np.asarray(data["z_mm"], dtype=np.float64),
    )
