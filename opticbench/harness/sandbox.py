"""Restricted numerical evaluator, not an OS security boundary for hostile native code."""
import ast
import base64
import builtins
import importlib
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
from types import MappingProxyType, SimpleNamespace

_CAP = 32768
# Expose numerical APIs, not the packages' filesystem, FFI or serialization machinery.
_EXPORTS = {
    "math": "*", "cmath": "*", "statistics": "*", "itertools": "*", "decimal": "*",
    "json": "loads dumps", "csv": "reader writer DictReader DictWriter",
    "fractions": "Fraction", "collections": "Counter deque defaultdict OrderedDict namedtuple",
    "functools": "partial reduce lru_cache cache wraps", "io": "StringIO BytesIO",
    "re": "match search findall finditer split sub subn escape fullmatch I M S IGNORECASE",
    "typing": "Any List Dict Tuple Optional Union Sequence Iterable Callable",
    "dataclasses": "dataclass field asdict astuple replace",
    "datetime": "date datetime time timedelta timezone",
    "numpy": """pi e inf nan newaxis ndarray array asarray asfarray zeros zeros_like ones ones_like
        full full_like empty empty_like arange linspace logspace geomspace meshgrid indices mgrid ogrid
        float32 float64 int32 int64 complex64 complex128 bool_ sin cos tan arcsin arccos arctan arctan2
        hypot sinh cosh tanh sinc exp expm1 log log2 log10 log1p sqrt square power abs absolute angle
        real imag conj conjugate unwrap sign degrees radians deg2rad rad2deg floor ceil round rint
        sum prod cumsum cumprod diff gradient mean var std median percentile quantile min max amax amin
        argmin argmax nanmean nanstd nanmin nanmax nansum average trapz trapezoid interp polyfit polyval
        poly1d roots corrcoef cov histogram histogram2d dot vdot outer inner cross matmul einsum eye diag
        stack vstack hstack concatenate split transpose reshape squeeze expand_dims broadcast_to tile repeat
        flip roll sort argsort searchsorted unique pad clip where select maximum minimum convolve correlate
        isfinite isnan isinf isclose allclose all any logical_and logical_or nonzero argwhere count_nonzero
        shape size ndim isscalar array_equal fromstring
        unravel_index ravel_multi_index take take_along_axis nanargmax nanargmin ptp nan_to_num
        nanpercentile nanquantile nanmedian nanvar atleast_1d atleast_2d column_stack row_stack dstack
        moveaxis swapaxes ravel copy fliplr flipud rot90 flatnonzero argpartition partition digitize
        bincount ediff1d isin intersect1d union1d setdiff1d around fix trunc mod remainder cbrt reciprocal
        fmax fmin add subtract multiply divide true_divide floor_divide trace tri tril triu ix_ ndindex
        apply_along_axis piecewise compress extract""",
    "numpy.fft": "*", "numpy.linalg": "*", "numpy.random": "default_rng normal uniform rand randn seed",
    "scipy": "", "scipy.special": "*", "scipy.fft": "*", "scipy.linalg": "*",
    "scipy.optimize": "curve_fit minimize minimize_scalar least_squares root root_scalar brentq bisect fsolve",
    "scipy.integrate": "quad dblquad simpson trapezoid solve_ivp cumulative_trapezoid",
    "scipy.interpolate": "interp1d CubicSpline RegularGridInterpolator griddata",
    "scipy.signal": "find_peaks fftconvolve convolve savgol_filter",
    "scipy.stats": "linregress norm pearsonr",
}
_BANNED = set("""eval exec compile __import__ open input breakpoint globals locals vars getattr setattr
    delattr ctypes tofile dump dumps_pickle fromfile memmap format format_map gi_frame gi_code cr_frame
    tb_frame f_globals f_locals f_back f_builtins ag_frame sendfile""".split())


def _validate(code):
    if len(code) > 64000:
        raise ValueError("Code exceeds 64000 characters")
    imports = set()
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
            for name in names:
                if getattr(node, "level", 0) or name not in _EXPORTS:
                    raise ValueError(f"Forbidden import: {name}")
                imports.add(name)
        if isinstance(node, ast.alias):
            keys = (node.name, node.asname or "")
        elif isinstance(node, ast.Attribute):
            keys = (node.attr,)
        elif isinstance(node, ast.Name):
            keys = (node.id,)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            keys = (node.name,)
        elif isinstance(node, ast.MatchClass):
            keys = node.kwd_attrs
        else:
            continue
        for key in keys:
            if key in _BANNED or (key.startswith("_") and key != "_") or key == "*":
                raise ValueError(f"Forbidden access: {key}")
    return sorted(imports)


def run_python_sandbox(code, bench_spec=None, *, timeout_s=15, project_store=None, project_id=None,
                       attachment_ids=None, spool_ids=None, dataset=None, broker=None,
                       strict_limits=False, require_os_limits=False):
    start = time.monotonic()
    out = dict(ok=False, os_limits_active=False, stdout="", stderr="", result=None)
    try:
        imports = _validate(code)
        timeout = max(1, min(float(timeout_s), 30 if broker else 25))
        payload = dict(require_os_limits=require_os_limits, code=code, imports=imports, bench=bench_spec or {}, attachments={}, binary={}, spools={})
        # Only explicitly requested project data crosses the pipe, never a path or store handle.
        total = 0
        blocks=[]
        if dataset is not None:
            payload["dataset"] = {}
            for name, arr in dataset.items():
                total += arr.nbytes
                if total > 64 * 1024 * 1024 or arr.dtype.name != "float64":
                    raise ValueError("Invalid or oversized research arrays")
                payload["dataset"][name] = [arr.shape, arr.nbytes]
                blocks.append(arr)
        for group, ids in (("attachments", attachment_ids), ("spools", spool_ids)):
            for key in dict.fromkeys(ids or []):
                if not project_store or not project_id:
                    raise ValueError("Project context required")
                if group == "attachments":
                    item, data = project_store.attachments.content(project_id, key)
                    total += len(data)
                    if total > 32 * 1024 * 1024:
                        raise ValueError("Staged inputs exceed 32 MB")
                    payload["binary"][key] = base64.b64encode(data).decode("ascii")
                    if item["kind"] == "image":
                        continue
                    text = project_store.attachments.text(project_id, key)
                else:
                    text = project_store.spool(project_id).text(key)
                total += len(text.encode())
                if total > 32 * 1024 * 1024:
                    raise ValueError("Staged inputs exceed 32 MB")
                payload[group][key] = text
        with tempfile.TemporaryDirectory(prefix="ob-calc-") as scratch:
            env = dict(PYTHONUTF8="1", PYTHONNOUSERSITE="1", OPENBLAS_NUM_THREADS="1",
                       OMP_NUM_THREADS="1", TEMP=scratch, TMP=scratch)
            if os.name == "nt":
                env["SystemRoot"] = os.environ["SystemRoot"]
            if dataset is not None:
                with open(Path(scratch)/"blocks.bin","xb") as stream:
                    for arr in blocks:
                        stream.write(memoryview(arr).cast("B"))
            cmd = [sys.executable, "-I", "-X", "utf8", str(Path(__file__).resolve())]
            if broker is not None:
                from .codeact import run_piped
                proc = run_piped(cmd, payload, broker, scratch, env, timeout)
            else:
                proc = subprocess.run(cmd, input=json.dumps(payload, ensure_ascii=False).encode(),
                                      capture_output=True, cwd=scratch, env=env, timeout=timeout)
        if proc.returncode:
            raise ValueError(proc.stderr[:_CAP].decode(errors="ignore") or "Calculation aborted")
        out.update(json.loads(proc.stdout))
    except subprocess.TimeoutExpired:
        out["stderr"] = f"Calculation timeout after {timeout:g}s"
    except Exception as exc:
        out["stderr"] = f"{type(exc).__name__}: {exc}".encode()[:_CAP].decode(errors="ignore")
    if not out["os_limits_active"] and (strict_limits or require_os_limits or dataset is not None):
        out.setdefault("containment_warning", "OS resource limits not confirmed")
    out["elapsed_ms"] = round((time.monotonic() - start) * 1000, 1)
    return out


class _Output(io.StringIO):
    def write(self, s):
        if self.tell() < _CAP:
            super().write(s[:_CAP - self.tell()])
        return len(s)

    def bounded(self):
        return self.getvalue().encode(errors="replace")[:_CAP].decode(errors="ignore")


def _memory_reader(reader):
    def read(source, *args, **kwargs):
        if not isinstance(source, (io.StringIO, io.BytesIO)):
            raise ValueError("Use io.StringIO(read_attachment_text(id))")
        return reader(source, *args, **kwargs)
    return read


def _modules(requested):
    modules = {}
    for name, exports in _EXPORTS.items():
        root = name.split(".")[0]
        if not any(item.split(".")[0] == root for item in requested):
            continue
        source = importlib.import_module(name)
        keys = getattr(source, "__all__", dir(source)) if exports == "*" else exports.split()
        view = SimpleNamespace()
        for key in keys:
            if key.startswith("_") or key in _BANNED or not hasattr(source, key):
                continue
            obj = getattr(source, key)
            if callable(obj) or isinstance(obj, (int, float, str, type(None))) or exports != "*":
                setattr(view, key, obj)
        if name == "json":
            def dumps(obj, **kwargs):
                kwargs.setdefault("default", _convert)
                return json.dumps(obj, **kwargs)
            view.dumps = dumps
        if name == "numpy":
            view.loadtxt = _memory_reader(source.loadtxt)
            view.genfromtxt = _memory_reader(source.genfromtxt)
            # Pre-warm lazy submodules used internally by np.nanmedian/nanpercentile/polyfit
            for lazy in ("warnings", "numpy.ma.extras"):
                try:
                    importlib.import_module(lazy)
                except Exception:
                    pass
        modules[name] = view
        if "." in name:
            setattr(modules[root], name.split(".")[1], view)

    def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
        return modules[name if fromlist else name.split(".")[0]]
    return safe_import


_SAFE_INTERNAL_IMPORT_PREFIXES = (
    "numpy.", "scipy.", "warnings", "math", "cmath", "numbers", "decimal", "fractions",
    "re", "collections", "functools", "itertools", "operator", "typing", "copy", "types",
    "weakref", "inspect", "dis", "opcode", "_opcode", "linecache", "tokenize", "token",
    "_tokenize", "importlib", "bisect", "heapq", "string", "enum", "dataclasses",
)


def _audit(event, args):
    if event == "import":
        mod = str(args[0]) if args else ""
        if mod in ("numpy", "scipy") or mod.startswith(_SAFE_INTERNAL_IMPORT_PREFIXES):
            return
        raise PermissionError(f"Forbidden operation: import ({mod})")
    if event in {"open", "compile", "sys._getframe", "sys.settrace", "sys.setprofile"} or \
            event.startswith(("os.", "socket.", "subprocess.", "ctypes.", "winreg.", "shutil.")):
        raise PermissionError(f"Forbidden operation: {event}")


def _readonly(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _readonly(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(map(_readonly, value))
    return value


def _convert(value):
    if isinstance(value, MappingProxyType):
        return dict(value)
    if isinstance(value, complex):
        return [value.real, value.imag]
    if hasattr(value, "tolist") and getattr(value, "size", 0) <= _CAP:
        return value.tolist()
    raise ValueError("Unsupported or oversized RESULT")


def _limit_probe():
    # Resource containment, not a security boundary for untrusted native extensions.
    if os.name == "nt":
        try:
            import win32api
            import win32job
        except ImportError:
            return None
        job = win32job.CreateJobObject(None, "")
        kind = win32job.JobObjectExtendedLimitInformation
        limits = win32job.QueryInformationJobObject(job, kind)
        limits["BasicLimitInformation"]["LimitFlags"] = (
            win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY | win32job.JOB_OBJECT_LIMIT_ACTIVE_PROCESS)
        limits["BasicLimitInformation"]["ActiveProcessLimit"] = 1
        limits["ProcessMemoryLimit"] = 1024 ** 3
        win32job.SetInformationJobObject(job, kind, limits)
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
        return job
    import resource
    resource.setrlimit(resource.RLIMIT_AS, (2 << 30, 2 << 30))
    return True


class IPCBudgetError(ValueError):
    pass


class Frames:
    """Same byte accounting in both directions; no buffered stdio on the RPC path."""
    def __init__(self, reader, writer, frame_limit, total_limit):
        self.reader, self.writer = reader, writer
        self.limit = min(frame_limit, 1 << 20)
        self.total = min(total_limit, 64 << 20)
        self.used = 0

    def charge(self, size):
        if size > self.limit or self.used + 5 + size > self.total:
            raise IPCBudgetError("IPC frame or cumulative budget exceeded")
        self.used += 5 + size

    def send(self, value, kind=0):
        raw = value if kind else json.dumps(value, allow_nan=False, default=_convert).encode()
        self.charge(len(raw))
        buf = memoryview(struct.pack(">BI", kind, len(raw)) + raw)
        while buf:
            buf = buf[os.write(self.writer, buf):]

    def read(self, n):
        buf = bytearray()
        while len(buf) < n:
            chunk = os.read(self.reader, n - len(buf))
            if not chunk:
                raise EOFError
            buf.extend(chunk)
        return buf

    def receive(self, expected=0):
        kind, size = struct.unpack(">BI", self.read(5))
        self.charge(size)
        if kind != expected or not size:
            raise ValueError("Invalid RPC frame")
        data = self.read(size)
        return data if kind else json.loads(data.decode("utf8"))


def _optical_scope(scope, handles):
    import numpy as np
    w, r, frame, total = handles
    if os.name == "nt":
        import msvcrt
        w = msvcrt.open_osfhandle(w, os.O_WRONLY | os.O_BINARY)
        r = msvcrt.open_osfhandle(r, os.O_RDONLY | os.O_BINARY)
    channel = Frames(r, w, frame, total)

    def call(op, *args):
        try:
            channel.send([op, args])
            reply = channel.receive()
            if not reply["ok"]:
                return reply
            if "shape" not in reply:
                return reply["result"]
            data = bytearray()
            while len(data) < reply["bytes"]:
                data.extend(channel.receive(1))
            return np.frombuffer(bytes(data), dtype=np.float64).reshape(reply["shape"])
        except (IPCBudgetError, EOFError, BrokenPipeError) as exc:
            channel.total = 0
            return dict(ok=False, budget_exceeded=True, error=str(exc) or "IPC budget exhausted")

    scope.update(get_parameter_space=lambda: call("get_parameter_space"),
                 trace_fast=lambda overrides=None: call("trace_fast", {} if overrides is None else overrides),
                 trace_fast_batch=lambda candidates: call("trace_fast_batch", candidates),
                 read_dataset=lambda name, start=None, stop=None: call("read_dataset", name, start, stop),
                 emit_candidate=lambda candidate: call("emit_candidate", candidate))
    return channel


def _child():
    payload = json.load(sys.stdin)
    channel = sys.stdout
    if "rpc" in payload:
        # Reserve the normal calculation result stream before loading native modules.
        # C-level writes to fd 1 now go to diagnostics, never to a protocol stream.
        channel = os.fdopen(os.dup(1), "w", encoding="utf8")
        os.dup2(2, 1)
    sys.stdout, sys.stderr = _Output(), _Output()
    result = None
    ok = False
    _probe_job = None
    try:
        _probe_job = _limit_probe()  # Keep the job alive until the child exits.
        if _probe_job is None and payload["require_os_limits"]:
            raise RuntimeError("Required OS resource limits unavailable")
        allowed = """abs all any bool bytes bytearray chr complex dict divmod enumerate filter float
            frozenset int isinstance issubclass iter len list map max min next ord pow print range repr
            reversed round set slice sorted str sum tuple zip Exception ValueError TypeError KeyError
            IndexError ArithmeticError RuntimeError ZeroDivisionError object __build_class__"""
        safe = {name: getattr(builtins, name) for name in allowed.split()}
        safe["__import__"] = _modules(payload["imports"] + (["numpy"] if "dataset" in payload or "rpc" in payload else []))
        scope = dict(__builtins__=safe, __name__="__main__", BENCH_SPEC=_readonly(payload["bench"]),
                     read_attachment_bytes=lambda key: base64.b64decode(payload["binary"][key]),
                     read_attachment_text=lambda key: payload["attachments"][key],
                     read_spool_text=lambda key: payload["spools"][key])
        if "dataset" in payload:
            import numpy as np
            with open("blocks.bin","rb") as stream:
                inputs={k:np.frombuffer(stream.read(size),dtype=np.float64).reshape(shape)
                        for k,(shape,size) in payload["dataset"].items()}
            os.remove("blocks.bin")
            scope["DATA"] = MappingProxyType(inputs)
            def read_dataset(name,start=None,stop=None):
                return inputs[name][start:stop]
            scope["read_dataset"]=read_dataset
        if "rpc" in payload:
            rpc = _optical_scope(scope, payload["rpc"])
        script = compile(payload["code"], "<calc>", "exec")
        sys.addaudithook(_audit)
        exec(script, scope)
        encoded = io.StringIO()
        encoder = json.JSONEncoder(default=_convert, allow_nan=False)
        for part in encoder.iterencode(scope.get("RESULT")):
            if encoded.tell() + len(part) > _CAP:
                raise ValueError("RESULT exceeds 32 KB")
            encoded.write(part)
        result = json.loads(encoded.getvalue())
        ok = True
    except BaseException as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
    out = dict(ok=ok, stdout=sys.stdout.bounded(), stderr=sys.stderr.bounded(), result=result)
    out["os_limits_active"] = _probe_job is not None
    if _probe_job is None:
        out["containment_warning"] = "OS resource limits unavailable"
    if "rpc" in payload:
        out["ipc_exhausted"] = "rpc" in locals() and not rpc.total
    channel.write(json.dumps(out))
    channel.flush()


if __name__ == "__main__":
    _child()
