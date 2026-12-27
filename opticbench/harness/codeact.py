"""Host-side exploratory optical capabilities. No engine, project or tool handles in the child."""
import json
import math
import os
import subprocess
import threading
import time
from contextlib import ExitStack

import numpy as np

from ..compiler import canonical_focal_param, expand_element_surfaces, focal_length_mm
from ..fast_rail import fast_trace_bench
from ..models import BenchSpec
from .sandbox import Frames, IPCBudgetError, run_python_sandbox


def _number(x, low=-1e6, high=1e6):
    if type(x) not in (float, int) or not low <= x <= high:
        raise ValueError("Invalid physical parameter")
    return float(x)


class OpticalCapabilityBroker:
    max_frame_bytes = 1 << 20
    max_total_ipc_bytes = 64 << 20
    max_batch_size = 64
    max_batch_calls = 20
    max_rpc_calls = 200
    max_cumulative_candidates = 512

    def __init__(self, bench_spec, *, datasets=None, max_workload_units=500_000,
                 rays_per_candidate=7, exposure_sink=None, **limits):
        self.spec = BenchSpec.model_validate(bench_spec).model_copy(deep=True)
        self.datasets = datasets or {}
        self.max_workload_units = max_workload_units
        if rays_per_candidate not in (5, 7, 9):
            raise ValueError("Expected 5, 7 or 9 rays")
        self.rays_per_candidate = rays_per_candidate
        self.exposure_sink = exposure_sink
        for key, value in limits.items():
            if key not in vars(type(self)) or not key.startswith("max_") or type(value) != int or value < 1:
                raise ValueError("Invalid budget")
            setattr(self, key, min(value, getattr(self, key)))
        active = [e for e in self.spec.elements if not e.bypassed]
        count = sum(len(expand_element_surfaces(e)) for e in active)
        chamber = self.spec.image_plane.chamber.mode
        self.surfaces = max(1, count + {"air": 0, "dish_liquid": 2, "immersion": 1}[chamber])
        self.candidates = []
        self.budget_usage = dict(rpc_calls=0, batch_calls=0, cumulative_candidates=0, workload_units=0,
                                 ipc_bytes=0, budget_exceeded=False)
        self.deadline = math.inf

    def exhausted(self, error):
        self.budget_usage["budget_exceeded"] = True
        return dict(ok=False, error=str(error), budget_exceeded=True)

    def dispatch(self, op, *args):
        u = self.budget_usage
        if u["budget_exceeded"] or u["rpc_calls"] >= self.max_rpc_calls or time.monotonic() >= self.deadline:
            return self.exhausted("RPC budget exceeded")
        u["rpc_calls"] += 1
        try:
            result = {"get_parameter_space": self.get_parameter_space, "trace_fast": self.trace_fast,
                      "trace_fast_batch": self.trace_fast_batch, "read_dataset": self.read_dataset,
                      "emit_candidate": self.emit_candidate}[op](*args)
            return dict(ok=True, result=result)
        except IPCBudgetError as exc:
            return self.exhausted(exc)
        except (ValueError, TypeError, KeyError, IndexError, ArithmeticError, AttributeError) as exc:
            return dict(ok=False, error=str(exc)[:500])

    def get_parameter_space(self):
        src = self.spec.source
        elements = []
        for i, e in enumerate(self.spec.elements):
            if e.bypassed:
                continue
            row = dict(index=i, id=e.id, name=e.name, kind=e.kind, spacing_before_mm=e.spacing_before_mm,
                       params=e.params.copy(), bounds={"spacing_before_mm": [0, 1e6]})
            if not e.surfaces and e.kind in ("paraxial_lens", "formula_approx", "paraxial_objective"):
                row["f_mm"] = focal_length_mm(e)
                row["bounds"]["f_mm"] = [[-1e6, -1e-6], [1e-6, 1e6]]
            elements.append(row)
        example = dict(image_distance_mm=self.spec.image_plane.distance_mm)
        if elements:
            example[elements[-1]["id"]] = dict(spacing_before_mm=elements[-1]["spacing_before_mm"])
        return dict(
            elements=elements,
            image_plane=dict(distance_mm=self.spec.image_plane.distance_mm, bounds=[0, 1e6]),
            object_distance_mm=src.object_distance_mm,
            field_type=src.field_type,
            fields=[dict(x=f.x, y=f.y) for f in src.fields],
            wavelengths_um=src.wavelengths_um,
            aperture=dict(type=src.aperture_type, value=src.aperture_value),
            override_example=example,
        )

    def _trial(self, overrides):
        if overrides is None:
            overrides = {}
        if not isinstance(overrides, dict):
            raise ValueError("Expected overrides object")
        spec = self.spec.model_copy(deep=True)
        items = overrides.get("elements", [])
        if isinstance(items, dict):
            items = [dict(v, id=k) for k, v in items.items()]
        if not isinstance(items, list):
            raise ValueError("Invalid elements")
        items = list(items)
        for k, v in overrides.items():
            if k == "image_distance_mm":
                spec.image_plane.distance_mm = _number(v, 0)
            elif k == "object_distance_mm":
                if v == "inf":
                    spec.source.object_distance_mm = "inf"
                else:
                    spec.source.object_distance_mm = _number(v, 1e-6)
            elif k == "field_index":
                if type(v) is not int or not 0 <= v < len(spec.source.fields):
                    raise ValueError("Invalid field_index")
            elif k != "elements":
                items.append(dict(v, id=k))
        lookup = {e.id: e for e in spec.elements}
        for item in items:
            if not isinstance(item, dict) or set(item) - {"index", "id", "spacing_before_mm", "f_mm", "efl_mm", "params"}:
                raise ValueError("Invalid element override")
            key = item.get("id", item.get("index"))
            if "id" in item and key in lookup:
                e = lookup[key]
            elif str(key).isdigit():
                e = spec.elements[int(key)]
            else:
                raise ValueError("Unknown element")
            if e.bypassed:
                raise ValueError("Bypassed element")
            if "spacing_before_mm" in item:
                e.spacing_before_mm = _number(item["spacing_before_mm"], 0)
            params = dict(item.get("params", {}))
            aliases = ("f_mm", "efl_mm")
            focal = [_number(src[k]) for src in (item, params) for k in aliases if k in src]
            if focal:
                key = canonical_focal_param(e.kind)
                if not key or e.surfaces:
                    raise ValueError("Unsupported focal override")
                if len(set(focal)) != 1:
                    raise ValueError("Conflicting f_mm and efl_mm")
                if abs(focal[0]) < 1e-6:
                    raise ValueError("Zero focal length")
                for k in aliases:
                    params.pop(k, None)
                    e.params.pop(k, None)
                e.params[key] = focal[0]
            for name, v in params.items():
                if e.surfaces:
                    raise ValueError("Explicit surfaces are fixed")
                if name == "base_angle_deg" and e.kind == "axicon":
                    _number(v, 0.001, 89)
                elif name in ("thickness_mm", "diameter_mm", "semi_dia_mm") and name in e.params:
                    _number(v, 1e-6)
                else:
                    raise ValueError("Unsupported parameter")
                e.params[name] = float(v)
        return spec

    def _trace(self, item):
        if time.monotonic() >= self.deadline:
            raise IPCBudgetError("Deadline exceeded")
        spec = self._trial(item)
        fi = int(item.get("field_index", 0)) if isinstance(item, dict) else 0
        trace = fast_trace_bench(spec, num_rays=self.rays_per_candidate, field_index=fi)
        d = trace["diagnostics"]
        initial, relay = d.get("initial_bessel", {}), d.get("relayed_bessel", {})
        ys = []
        for ray in trace["rays"]:
            z, y = ray["z"], ray["y"]
            if not ray["vignetted"] and len(z) >= 2 and z[-1] != z[-2]:
                ys.append(y[-1] + (d["image_plane_z_mm"]-z[-1])*(y[-1]-y[-2])/(z[-1]-z[-2]))
        center = sum(ys)/len(ys) if ys else 0
        metrics = dict(best_focus_z_mm=d["best_focus_z_mm"], working_distance_mm=d["best_focus_wd_mm"],
                       paraxial_wd_mm=d["paraxial_wd_mm"], bessel_start_mm=initial.get("z_start_mm"),
                       bessel_end_mm=initial.get("z_end_mm"), bessel_length_mm=initial.get("length_mm"),
                       relay_bessel_length_mm=relay.get("span_mm"), relay_start_mm=relay.get("z_start_mm"),
                       relay_end_mm=relay.get("z_end_mm"), vignetted_count=d["vignetted_count"],
                       lost_rays=d["vignetted_count"], element_count=len(spec.elements), surface_count=self.surfaces,
                       exit_beam_dia_mm=d.get("exit_beam_dia_mm"), image_beam_dia_mm=d.get("image_beam_dia_mm"),
                       exit_divergence_mrad=d.get("exit_divergence_mrad"),
                       chief_ray_image_y_mm=d.get("chief_ray_image_y_mm"),
                       real_magnification=d.get("real_magnification"),
                       angular_magnification=d.get("angular_magnification"),
                       rms_radius_mm=math.sqrt(sum((y-center)**2 for y in ys)/len(ys)) if ys else None,
                       spot_radius_mm=max((abs(y-center) for y in ys), default=None))
        result = {k: v for k, v in metrics.items() if v is not None and type(v) in (int, float) and math.isfinite(v)}
        if self.exposure_sink:
            self.exposure_sink(spec, result, self.rays_per_candidate)
        return result

    def _evaluate(self, candidates, batch):
        u = self.budget_usage
        if not isinstance(candidates, list) or not candidates:
            raise ValueError("Expected nonempty list")
        n = len(candidates)
        cost = n * self.rays_per_candidate * self.surfaces
        if (u["budget_exceeded"] or n > self.max_batch_size or
                batch and u["batch_calls"] >= self.max_batch_calls or
                n + u["cumulative_candidates"] > self.max_cumulative_candidates or
                cost + u["workload_units"] > self.max_workload_units):
            raise IPCBudgetError("Candidate, batch or physical workload budget exceeded")
        u["batch_calls"] += int(batch)
        u["cumulative_candidates"] += n
        u["workload_units"] += cost
        return [self._trace(c) for c in candidates]

    def trace_fast(self, overrides):
        return self._evaluate([overrides], False)[0]

    def trace_fast_batch(self, candidates):
        return self._evaluate(candidates, True)

    def read_dataset(self, name, start=None, stop=None):
        entry = self.datasets[name]
        if isinstance(entry, dict):
            tags = {k: v for k, v in entry.items() if k not in ("data", "array") and v is not False}
            if any(t in json.dumps(tags).lower() for t in ("holdout", "confirm", "phase_b")):
                raise ValueError("Holdout and confirmation data forbidden")
            entry = entry.get("array", entry.get("data"))
        if not isinstance(entry, np.ndarray) or entry.dtype != np.float64:
            raise ValueError("Expected staged float64 ndarray")
        return entry[start:stop]

    def emit_candidate(self, candidate):
        if not isinstance(candidate, dict) or len(json.dumps(candidate, allow_nan=False)) > 8192:
            raise ValueError("Invalid or oversized candidate")
        self._trial(candidate["overrides"])
        label, notes, metrics = candidate.get("label", ""), candidate.get("notes", ""), candidate.get("metrics", {})
        if not isinstance(label, str) or not isinstance(notes, str) or not isinstance(metrics, dict):
            raise ValueError("Invalid candidate fields")
        for v in metrics.values():
            _number(v, -1e308, 1e308)
        self.candidates.append(dict(label=label, notes=notes, metrics=metrics, overrides=candidate["overrides"],
                                    origin="exploratory", producer="sandbox", status="EXPLORATORY"))
        return dict(ok=True, index=len(self.candidates)-1)


def _serve(channel, broker):
    try:
        while True:
            op, args = channel.receive()
            reply = broker.dispatch(op, *args)
            arr = reply.get("result")
            if isinstance(arr, np.ndarray):
                meta = dict(ok=True, shape=arr.shape, bytes=arr.nbytes)
                frames = math.ceil(arr.nbytes/channel.limit)
                if channel.used + len(json.dumps(meta)) + 5 + arr.nbytes + frames*5 > channel.total:
                    channel.send(broker.exhausted("IPC cumulative budget exceeded"))
                    continue
                channel.send(meta)
                raw = arr.tobytes()
                for i in range(0, len(raw), channel.limit):
                    channel.send(raw[i:i+channel.limit], 1)
            else:
                channel.send(reply)
    except IPCBudgetError as exc:
        try:
            channel.send(broker.exhausted(exc))
        except (IPCBudgetError, OSError):
            pass
    except (EOFError, OSError):
        pass
    except (ValueError, TypeError, RecursionError):
        broker.exhausted("Invalid optical frame")
    finally:
        broker.budget_usage["ipc_bytes"] = channel.used
        os.close(channel.reader)
        os.close(channel.writer)


def run_piped(cmd, payload, broker, cwd, env, timeout):
    broker.deadline = time.monotonic() + timeout
    with ExitStack() as host, ExitStack() as child:
        r, w = os.pipe()
        host.callback(os.close, r)
        child.callback(os.close, w)
        rr, ww = os.pipe()
        child.callback(os.close, rr)
        host.callback(os.close, ww)
        handles = [w, rr]
        kwargs = {}
        if os.name == "nt":
            import msvcrt
            for fd in handles:
                os.set_inheritable(fd, True)
            handles = list(map(msvcrt.get_osfhandle, handles))
            kwargs["startupinfo"] = subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})
        else:
            kwargs["pass_fds"] = handles
        payload["rpc"] = handles + [broker.max_frame_bytes, broker.max_total_ipc_bytes]
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, close_fds=True, **kwargs)
        child.close()
        channel = Frames(r, ww, *payload["rpc"][2:])
        worker = threading.Thread(target=_serve, args=(channel, broker), daemon=True)
        worker.start()
        host.pop_all()
        try:
            stdout, stderr = proc.communicate(json.dumps(payload).encode(), timeout=max(0, broker.deadline-time.monotonic()))
        except BaseException:
            proc.kill()
            proc.communicate()
            raise
        finally:
            worker.join(max(0, broker.deadline-time.monotonic()))
        if worker.is_alive():
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def run_optical_codeact(code, bench_spec, *, timeout_s=25, datasets=None, **limits):
    broker = OpticalCapabilityBroker(bench_spec, datasets=datasets, **limits)
    out = run_python_sandbox(code, broker.spec.model_dump(mode="json"), broker=broker, timeout_s=timeout_s)
    if out.pop("ipc_exhausted", False) or "Calculation timeout" in out["stderr"]:
        broker.exhausted("IPC or time limit")
    if broker.budget_usage["budget_exceeded"]:
        out.update(ok=False, budget_exceeded=True, error="Optical budget exceeded")
    return dict(out, candidates=broker.candidates, budget_usage=broker.budget_usage)
