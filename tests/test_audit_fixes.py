"""Offline regression test suite verifying ALL 9 Codex Audit fixes (#1 through #9)."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from opticbench.compiler import compile_bench_to_zmx
from opticbench.credentials import AiCredentialStore
from opticbench.models import (
    BenchSpec, ElementSpec, FieldPoint, ImagePlaneSpec, SourceSpec, SurfaceSegment,
    ZemaxCoreRequest, ZemaxHuygensRequest, ZemaxPopRequest,
)
from opticbench.server import APP_INSTANCE_ID, SESSION_TOKEN, app, sim_service
from opticbench.web_catalog import _read_zip_member_bounded, _safe_stream_get
from opticbench.zemax_service import ZemaxService, _compute_spec_sha256
from opticbench.zmf_parser import parse_zmx_as_system

_SIGNING_SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
_SIGNING_PUBLIC = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"


def _sample_spec(title: str, r1: float, *, ap_type: str = "NA", ap_val: float = 0.3, afocal: bool = True) -> BenchSpec:
    return BenchSpec(
        title=title,
        source=SourceSpec(
            wavelengths_um=[0.4861, 0.550],
            primary_index=1,  # Real 0.550um primary wavelength!
            aperture_type=ap_type,  # type: ignore[arg-type]
            aperture_value=ap_val,
            object_distance_mm=100.0 if ap_type == "NA" else "inf",
            field_type="object_height" if ap_type == "NA" else "angle",
            fields=[FieldPoint(x=0.0, y=0.0, weight=1.0), FieldPoint(x=0.0, y=2.0, weight=0.25)],
            telecentric=True if ap_type == "NA" else False,
            afocal_image=afocal,
        ),
        elements=[
            ElementSpec(
                id="el_1",
                name=title,
                kind="stock_zmf",
                fidelity="exact_vendor",
                spacing_before_mm=0.0,
                surfaces=[
                    SurfaceSegment(surf_type="standard", radius_mm=r1, thickness_mm=4.0, material="N-BK7", semi_diameter_mm=12.7),
                    SurfaceSegment(surf_type="standard", radius_mm=None, thickness_mm=0.0, material="AIR", semi_diameter_mm=12.7),
                ],
                catalogs=["SCHOTT"],
            )
        ],
        image_plane=ImagePlaneSpec(distance_mm=80.0, auto_focus=False),
    )


def test_1_zmx_roundtrip_fidelity() -> None:
    orig = _sample_spec("RoundTrip_NA_Afocal_550nm", 51.5, ap_type="NA", ap_val=0.3, afocal=True)
    zmx_txt = compile_bench_to_zmx(orig)
    parsed = parse_zmx_as_system(zmx_txt, filename="rt.zmx")
    rt = BenchSpec.model_validate(parsed["spec"])

    assert rt.source.aperture_type == "NA", f"Expected NA, got {rt.source.aperture_type}"
    assert abs(rt.source.aperture_value - 0.3) < 1e-6, f"Expected 0.3, got {rt.source.aperture_value}"
    assert rt.source.afocal_image is True, "Afocal flag was lost on round-trip!"
    assert rt.source.telecentric is True, "Telecentric flag was lost on round-trip!"
    assert len(rt.source.fields) == 2 and abs(rt.source.fields[1].weight - 0.25) < 1e-6, f"Weight lost: {rt.source.fields}"
    assert rt.source.wavelengths_um == [0.4861, 0.55], f"Real 0.550um wave dropped: {rt.source.wavelengths_um}"
    assert rt.source.primary_index == 1, f"Primary wave index lost: {rt.source.primary_index}"
    print("[PASS] Audit #1: ZMX export -> import preserves NA, afocal, telecentric, weights & 0.550um primary wave.")


def test_2_and_6_zemax_concurrency_and_timeout() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="ob_zmx_audit_"))
    svc = ZemaxService(sim_service=sim_service, jobs_root=tmp_dir)

    # Mock connected worker recording load_zmx -> core_analysis pairing!
    loaded_by_worker = {"path": None}

    def _fake_rpc(cmd: str, params=None, on_progress=None, timeout_s=90.0):
        if cmd == "load_zmx":
            loaded_by_worker["path"] = params["path"]
            time.sleep(0.08)
            return {"connected": True, "label": params["label"]}
        if cmd == "core_analysis":
            time.sleep(0.08)
            txt = Path(loaded_by_worker["path"]).read_text(encoding="utf-8")
            # Return the NAME line from the actually loaded .zmx file!
            name_line = next(ln for ln in txt.splitlines() if ln.startswith("NAME "))
            return {"summary": {"loaded_name": name_line[5:].strip()}}
        return {"connected": True}

    svc._connected = True
    svc._rpc_locked = _fake_rpc  # type: ignore[method-assign]

    spec_a = _sample_spec("MODEL_ALPHA", 50.0, ap_type="EPD", ap_val=10.0, afocal=False)
    spec_b = _sample_spec("MODEL_BETA", 80.0, ap_type="EPD", ap_val=12.0, afocal=False)
    results: dict[str, dict] = {}

    def _run(tag: str, sp: BenchSpec) -> None:
        req = ZemaxCoreRequest(spec=sp, sync_from_spec=True, compare_lensbench=False)
        results[tag] = svc.run_core_analysis(req)

    t1 = threading.Thread(target=_run, args=("A", spec_a))
    t2 = threading.Thread(target=_run, args=("B", spec_b))
    t1.start()
    time.sleep(0.02)
    t2.start()
    t1.join()
    t2.join()

    assert results["A"]["summary"]["loaded_name"] == "MODEL_ALPHA", f"Cross-contamination! A got: {results['A']}"
    assert results["B"]["summary"]["loaded_name"] == "MODEL_BETA", f"Cross-contamination! B got: {results['B']}"
    assert results["A"]["spec_sha256"] == _compute_spec_sha256(spec_a)
    assert results["B"]["spec_sha256"] == _compute_spec_sha256(spec_b)
    # Verify unique files were created (not shared synced_bench.zmx)
    zmx_files = list((tmp_dir / "zemax").glob("synced_*.zmx"))
    assert len(zmx_files) == 2
    print("[PASS] Audit #2: Concurrent Zemax calls are strictly atomic with unique .zmx files & spec_sha256.")

    # Audit #6: Verify bounded RPC timeout kills wedged worker and disconnects cleanly
    svc2 = ZemaxService(sim_service=sim_service, jobs_root=tmp_dir)
    import subprocess
    hang_proc = subprocess.Popen(
        [sys.executable, "-u", "-c", "import time, sys; print('{\"event\":\"ready\"}', flush=True); time.sleep(30)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    import queue
    q: queue.Queue[str | None] = queue.Queue()
    def _pump():
        assert hang_proc.stdout is not None
        for ln in hang_proc.stdout:
            q.put(ln)
        q.put(None)
    threading.Thread(target=_pump, daemon=True).start()
    assert json.loads(q.get(timeout=5))["event"] == "ready"
    svc2._proc = hang_proc
    svc2._out_q = q
    svc2._connected = True
    try:
        svc2._rpc_locked("core_analysis", {}, timeout_s=1.2)
        assert False, "Expected timeout RuntimeError"
    except RuntimeError as exc:
        assert "超时" in str(exc) and "OB-ZMX-500" in str(exc)
    assert not svc2._connected and svc2._proc is None
    print("[PASS] Audit #6: Hung Zemax worker times out cleanly and is killed/invalidated.")


def test_3_and_4_security_auth_dpapi_and_xss() -> None:
    client = TestClient(app)

    # Audit #7: /api/health returns genuine app identity
    h = client.get("/api/health").json()
    assert h["app"] == "OpticBench" and h["instance_id"] == APP_INSTANCE_ID

    # Audit #3: Cross-origin rejected, missing session token rejected on mutating & sensitive GETs
    r_origin = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert r_origin.status_code == 403
    r_host = client.get("/api/health", headers={"Host": "evil.example:8765"})
    assert r_host.status_code == 403
    r_no_tok = client.get("/api/harness/sessions")
    assert r_no_tok.status_code == 403
    r_no_tok_post = client.post("/api/harness/plugins/reload")
    assert r_no_tok_post.status_code == 403

    # Valid token succeeds and GET / injects meta token
    html_home = client.get("/").text
    assert f'<meta name="ob-session-token" content="{SESSION_TOKEN}" />' in html_home
    r_ok = client.get("/api/harness/sessions", headers={"X-OpticBench-Token": SESSION_TOKEN})
    assert r_ok.status_code == 200
    print("[PASS] Audit #3 & #7: Loopback Host/Origin guard, session token auth & /api/health identity verified.")

    # Audit #4: Windows DPAPI credential store never leaks plaintext key via get_public_config
    tmp_store = AiCredentialStore(Path(tempfile.mkdtemp(prefix="ob_cred_")) / "creds.dpapi.json")
    pub = tmp_store.save_config(api_base="https://api.deepseek.com/v1", model="deepseek-chat", api_key="sk-super-secret-123456")
    assert pub["has_api_key"] is True and "super-secret" not in json.dumps(pub)
    raw_disk = tmp_store.store_path.read_text(encoding="utf-8")
    assert "sk-super-secret-123456" not in raw_disk, "Plaintext key must NOT be stored on disk!"
    assert tmp_store.get_plaintext_key() == "sk-super-secret-123456"
    print("[PASS] Audit #4: DPAPI encrypted credential store hides plaintext key from disk & browser.")


def test_5_ssrf_redirect_stream_and_zip_bomb() -> None:
    # Hop-by-hop redirect from public IP to 127.0.0.1 MUST be blocked on hop 2!
    seen_hops: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_hops.append(str(request.url))
        if request.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"Location": "http://127.0.0.1:8765/api/health"})
        return httpx.Response(200, content=b"should never reach loopback")

    transport = httpx.MockTransport(_handler)
    with httpx.Client(transport=transport, follow_redirects=False) as mock_cli:
        try:
            _safe_stream_get("https://93.184.216.34/lens.zmx", max_bytes=1024, client=mock_cli)
            assert False, "Redirect to 127.0.0.1 should have been blocked!"
        except ValueError as exc:
            assert "禁止抓取" in str(exc) or "已拦截" in str(exc)
    assert len(seen_hops) == 1 and "93.184.216.34" in seen_hops[0], f"Must block before contacting loopback! {seen_hops}"

    # Oversized streaming response MUST abort immediately!
    def _big_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"A" * 50000)

    with httpx.Client(transport=httpx.MockTransport(_big_handler), follow_redirects=False) as mock_cli:
        try:
            _safe_stream_get("https://93.184.216.34/huge.zmx", max_bytes=4096, client=mock_cli)
            assert False, "Oversized stream should have been rejected!"
        except ValueError as exc:
            assert "上限" in str(exc)

    # ZIP bomb extraction MUST abort on bounded member limit!
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.zmx", b"0" * (2 * 1024 * 1024))
    with zipfile.ZipFile(io.BytesIO(buf.getvalue()), "r") as zf:
        try:
            _read_zip_member_bounded(zf, "bomb.zmx", max_member_bytes=64 * 1024, max_remaining_total=128 * 1024)
            assert False, "Zip bomb should have been blocked!"
        except ValueError as exc:
            assert "上限" in str(exc) or "超限" in str(exc)
    print("[PASS] Audit #5: Hop-by-hop SSRF redirect block, streaming byte cap & ZIP bomb guard verified.")


def test_6_zemax_integration_toggle() -> None:
    import os
    from fastapi.testclient import TestClient
    from opticbench.settings import AppSettingsStore
    from opticbench import server as srv

    # 1. Unit test AppSettingsStore auto-detect, persistence & env override
    with tempfile.TemporaryDirectory() as td:
        cfg_path = Path(td) / "app_settings.json"
        store_no_z = AppSettingsStore(
            cfg_path,
            detector=lambda: {"installed": False, "detected_path": None, "reason": "not installed"},
        )
        st0 = store_no_z.get_zemax_settings()
        assert st0["enabled"] is False and st0["source"] == "auto" and st0["installed"] is False

        # Manual override to True persists across reload
        st1 = store_no_z.set_zemax_enabled(True)
        assert st1["enabled"] is True and st1["source"] == "user"
        store_reload = AppSettingsStore(
            cfg_path,
            detector=lambda: {"installed": False, "detected_path": None, "reason": "not installed"},
        )
        assert store_reload.get_zemax_settings()["enabled"] is True

        # Env override wins over both auto and user setting
        old_env = os.environ.get("OPTICBENCH_ENABLE_ZEMAX")
        try:
            os.environ["OPTICBENCH_ENABLE_ZEMAX"] = "0"
            st_env = store_reload.get_zemax_settings()
            assert st_env["enabled"] is False and st_env["source"] == "env"
        finally:
            if old_env is None:
                os.environ.pop("OPTICBENCH_ENABLE_ZEMAX", None)
            else:
                os.environ["OPTICBENCH_ENABLE_ZEMAX"] = old_env

        # Resetting to None falls back to auto-detect (False here)
        st_auto = store_reload.set_zemax_enabled(None)
        assert st_auto["enabled"] is False and st_auto["source"] == "auto"

    # 2. End-to-end FastAPI + ZemaxService + HarnessKernel + Sweep guard test
    client = TestClient(srv.app)
    tok = srv.SESSION_TOKEN
    headers = {"X-OpticBench-Token": tok}
    orig_user_override = srv.app_settings.get_zemax_settings().get("user_override")
    try:
        # Turn Zemax OFF via API
        r_off = client.post("/api/settings/zemax", json={"enabled": False}, headers=headers)
        assert r_off.status_code == 200, r_off.text
        d_off = r_off.json()
        assert d_off["enabled"] is False
        assert d_off["zemax_status"]["mode"] == "disabled"

        # Health endpoint reflects disabled state
        r_h = client.get("/api/health")
        assert r_h.status_code == 200 and r_h.json()["zemax_enabled"] is False

        # Zemax API endpoints are cleanly blocked with OB-ZMX-403 (HTTP 400)
        r_conn = client.post("/api/zemax/connect", json={"mode": "standalone"}, headers=headers)
        assert r_conn.status_code == 400 and "OB-ZMX-403" in r_conn.text, r_conn.text

        # Harness unmounted zemax-zosapi-plugin -> 3 Zemax tools disappear
        tools_off = {t["name"] for t in srv.harness.kernel.list_tools_meta()}
        assert "zemax_core_analysis" not in tools_off
        assert "zemax_run_pop" not in tools_off
        assert "zemax_connect_and_sync" not in tools_off

        # Sweep service refuses explicit Zemax engine when switch is OFF
        assert srv.sim_service._is_zemax_enabled() is False
        try:
            srv.sim_service._ensure_zemax_ready_for_sweep()
            assert False, "Sweep should reject Zemax when switch is OFF!"
        except RuntimeError as exc:
            assert "已关闭" in str(exc)

        # Turn Zemax back ON via Harness plugin toggle (bidirectional sync!)
        r_plug = client.post(
            "/api/harness/plugins/zemax-zosapi-plugin/toggle",
            json={"enabled": True},
            headers=headers,
        )
        assert r_plug.status_code == 200, r_plug.text
        assert r_plug.json()["zemax_enabled"] is True
        assert srv.zemax_service.enabled is True
        tools_on = {t["name"] for t in srv.harness.kernel.list_tools_meta()}
        assert {"zemax_connect_and_sync", "zemax_core_analysis", "zemax_run_pop"} <= tools_on
    finally:
        # Restore original user override cleanly
        cfg_restore = srv.app_settings.set_zemax_enabled(orig_user_override)
        srv._apply_zemax_settings(cfg_restore)

    print("[PASS] Feature: Zemax integration switch (auto-detect, API guard, Harness sync, sweep guard) verified.")


def test_7_lensbench_breaker_and_ai_cancel() -> None:
    from fastapi.testclient import TestClient
    from opticbench.engine import LensBenchMcpWorker
    from opticbench.ai_tools import AgentRunContext, execute_optical_tool
    from opticbench.models import AiChatRequest
    from opticbench import server as srv

    # 1. LensBench circuit breaker fast-fails subsequent calls in milliseconds
    with tempfile.TemporaryDirectory() as td:
        missing_exe = Path(td) / "nonexistent_lb.exe"
        w = LensBenchMcpWorker(workspace_root=Path(td), lb_exe=missing_exe, breaker_cooldown_s=30.0, init_timeout_s=2.0)
        try:
            w.call_tool_raw("paraxial", {})
            assert False, "Expected missing lb.exe failure"
        except RuntimeError as exc:
            assert "未找到 LensBench" in str(exc)

        tripped, reason = w.is_breaker_open()
        assert tripped is True and "熔断" in reason

        t0 = time.perf_counter()
        for _ in range(10):
            try:
                w.call_tool_raw("paraxial", {})
                assert False
            except RuntimeError as exc:
                assert "熔断" in str(exc)
        elapsed = time.perf_counter() - t0
        assert elapsed < 0.2, f"Breaker should fast-fail 10 calls in <0.2s, got {elapsed:.3f}s"

        w.reset_breaker()
        assert w.is_breaker_open()[0] is False

    # 2. AI tools fast-fail immediately when worker breaker is open (no 280s avalanche!)
    old_until = srv.worker._breaker_until
    old_reason = srv.worker._breaker_reason
    try:
        srv.worker._breaker_until = time.monotonic() + 30.0
        srv.worker._breaker_reason = "simulated offline timeout"
        ctx = AgentRunContext(spec=BenchSpec(), services=srv.agent_services)
        t0 = time.perf_counter()
        for tname, targs in (
            ("run_lensbench_analyze", {"include_plots": False}),
            ("run_chromatic_analysis", {"wmin_nm": 405, "wmax_nm": 660, "step_nm": 5}),
            ("list_and_evaluate_metrics", {"evaluate_now": True, "enable_wave_layer": True, "wave_z_planes": 9}),
        ):
            r = execute_optical_tool(tname, targs, ctx)
            assert r.get("ok") is False and r.get("lensbench_breaker_open") is True, (tname, r)
        assert (time.perf_counter() - t0) < 0.2, "Breaker-guarded AI tools must return immediately!"
    finally:
        srv.worker._breaker_until = old_until
        srv.worker._breaker_reason = old_reason

    # 3. Live AI status polling & cancel endpoint gracefully stop in-flight loop
    client = TestClient(srv.app)
    headers = {"X-OpticBench-Token": srv.SESSION_TOKEN}
    run_id = "airun-test-cancel-01"
    orig_chat = srv.harness.loop.adapter.chat_completion
    entered = threading.Event()
    release = threading.Event()

    def _fake_chat_completion(**kwargs):
        entered.set()
        release.wait(timeout=3.0)
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": "",
                        "tool_calls": [
                            {
                                "id": "tc1",
                                "type": "function",
                                "function": {"name": "search_catalog", "arguments": '{"query": "axicon"}'},
                            }
                        ],
                    }
                }
            ]
        }

    result_holder: list[dict] = []
    srv.harness.loop.adapter.chat_completion = _fake_chat_completion  # type: ignore[method-assign]
    try:
        req = AiChatRequest(
            message="测试取消",
            spec=BenchSpec(),
            api_base="http://127.0.0.1:11434/v1",
            model="mock-model",
            run_id=run_id,
        )
        t = threading.Thread(target=lambda: result_holder.append(srv.harness.run_chat(req)))
        t.start()
        assert entered.wait(timeout=3.0), "Mock model call should have started"

        st_r = client.get(f"/api/ai/chat/status/{run_id}")
        assert st_r.status_code == 200
        st_j = st_r.json()
        assert st_j["found"] is True and st_j["status"] == "running" and st_j["step"] == 1

        c_r = client.post(f"/api/ai/chat/cancel/{run_id}", headers=headers)
        assert c_r.status_code == 200 and c_r.json()["ok"] is True
        release.set()
        t.join(timeout=5.0)
        assert not t.is_alive() and len(result_holder) == 1
        assert result_holder[0]["cancelled"] is True
        assert "中止" in result_holder[0]["reply"]
    finally:
        srv.harness.loop.adapter.chat_completion = orig_chat  # type: ignore[method-assign]

    print("[PASS] Feature: LensBench fast-fail circuit breaker & AI live status/cancel verified.")


def test_8_metric_rules_field_types_and_clean_copy() -> None:
    from fastapi.testclient import TestClient
    from opticbench.ai_tools import AgentRunContext, execute_optical_tool
    from opticbench.compiler import compile_bench_to_zmx
    from opticbench.zmf_parser import parse_zmx_as_system
    from opticbench import server as srv

    client = TestClient(srv.app)

    # 1. Metric rules JSON & Python export endpoints cover general + bessel packs with symbol glossary
    r_all = client.get("/api/metrics/rules")
    assert r_all.status_code == 200 and r_all.json()["count"] >= 30, r_all.text
    for item in r_all.json()["rules"]:
        syms = item.get("symbols") or []
        assert len(syms) >= 2, f"Metric {item['metric_id']} missing symbol glossary"
        for s in syms:
            assert s.get("symbol") and s.get("meaning") and s.get("unit"), (item["metric_id"], s)
        assert "#" in item["python_code"] or '"""' in item["python_code"], f"Metric {item['metric_id']} code lacks annotations"

    r_one = client.get("/api/metrics/rules", params={"metric_id": "bessel_geo_span_mm"})
    assert r_one.status_code == 200
    rule = r_one.json()["rule"]
    assert "z(py=1.0" in rule["formula"] or "0.001" in rule["formula"]
    assert "def calc_bessel_geo_span_mm" in rule["python_code"]
    assert any("z_001" in s["symbol"] for s in rule["symbols"])

    r_exp_all = client.get("/api/metrics/rules/export")
    assert r_exp_all.status_code == 200 and "# 变量与物理量释义:" in r_exp_all.text
    compile(r_exp_all.text, "opticbench_metric_rules_export.py", "exec")

    r_exp = client.get("/api/metrics/rules/export", params={"pack_id": "general"})
    assert r_exp.status_code == 200 and "def calc_effl_mm" in r_exp.text and "def calc_rms_spot_um" in r_exp.text

    # 2. LLM tool `inspect_metric_rules` is mounted and returns readable Python rules + symbol glossary
    tools = {t["name"] for t in srv.harness.kernel.list_tools_meta()}
    assert "inspect_metric_rules" in tools
    ctx = AgentRunContext(spec=BenchSpec(), services=srv.agent_services)
    t_res = execute_optical_tool("inspect_metric_rules", {"metric_ids": ["effl_mm", "bessel_geo_start_mm"]}, ctx)
    assert t_res["ok"] is True and t_res["count"] == 2
    assert all("python_code" in item and len(item.get("symbols") or []) >= 2 for item in t_res["rules"])

    # 3. No personal legacy script filenames (`untitled.m` / `analysis.m`) in user-facing metric metadata
    packs_json = client.get("/api/metrics/packs").text.lower()
    assert "untitled.m" not in packs_json and "analysis.m" not in packs_json

    # 4. All 4 Zemax field types round-trip cleanly through ZMX export -> parse
    for ftype, obj_d, expected_code in (
        ("angle", "inf", "0"),
        ("object_height", 100.0, "1"),
        ("paraxial_image_height", "inf", "2"),
        ("real_image_height", "inf", "3"),
    ):
        sp = BenchSpec(
            title=f"FieldType-{ftype}",
            source=SourceSpec(
                wavelengths_um=[0.532],
                primary_index=0,
                aperture_type="EPD",
                aperture_value=10.0,
                object_distance_mm=obj_d,
                field_type=ftype,  # type: ignore[arg-type]
                fields=[FieldPoint(x=0.0, y=0.0), FieldPoint(x=0.0, y=2.5)],
            ),
            elements=[
                ElementSpec(
                    id="el1",
                    name="Singlet",
                    kind="stock_zmf",
                    spacing_before_mm=10.0,
                    surfaces=[
                        SurfaceSegment(surf_type="standard", radius_mm=50.0, semi_dia_mm=12.7, thickness_after_mm=4.0, glass_after="N-BK7"),
                        SurfaceSegment(surf_type="standard", radius_mm=None, semi_dia_mm=12.7),
                    ],
                )
            ],
        )
        zmx = compile_bench_to_zmx(sp)
        assert f"\nFTYP {expected_code} " in zmx, f"Expected FTYP {expected_code} for {ftype}"
        parsed = parse_zmx_as_system(zmx, f"{ftype}.zmx")
        parsed_ft = parsed["spec"]["source"]["field_type"]
        assert parsed_ft == ftype, f"Expected {ftype}, got {parsed_ft}"

    print("[PASS] Feature: Metric rules API/export/LLM tool, clean copy & 4 Zemax field types verified.")


def test_9_codex_v3_re_audit_fixes() -> None:
    import socket
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from opticbench.compiler import compile_bench_to_zmx
    from opticbench.zmf_parser import parse_zmx_as_system
    from opticbench.metrics.packs.bessel_pack import compute_bessel_geo_interval
    from opticbench import server as srv

    # 1. Prescription fidelity: spectral weights round-trip & non-MM linear field unit scaling
    sp_wt = BenchSpec(
        title="SpectralWeights-Roundtrip",
        source=SourceSpec(
            wavelengths_um=[0.48613, 0.58756, 0.65627],
            wavelength_weights=[0.25, 1.0, 0.5],
            primary_index=1,
            aperture_type="EPD",
            aperture_value=12.0,
            object_distance_mm="inf",
            field_type="angle",
            fields=[FieldPoint(x=0.0, y=0.0), FieldPoint(x=0.0, y=5.0)],
        ),
        elements=[
            ElementSpec(
                id="e1",
                name="Singlet",
                kind="stock_zmf",
                spacing_before_mm=10.0,
                surfaces=[
                    SurfaceSegment(surf_type="standard", radius_mm=50.0, semi_dia_mm=12.7, thickness_after_mm=4.0, glass_after="N-BK7"),
                    SurfaceSegment(surf_type="standard", radius_mm=None, semi_dia_mm=12.7),
                ],
            )
        ],
    )
    zmx_wt = compile_bench_to_zmx(sp_wt)
    assert "WAVM 1 0.48613 0.25" in zmx_wt and "WAVM 3 0.65627 0.5" in zmx_wt, zmx_wt
    parsed_wt = parse_zmx_as_system(zmx_wt, "wt.zmx")
    assert parsed_wt["spec"]["source"]["wavelength_weights"] == [0.25, 1.0, 0.5]

    # CM-unit ZMX with object height 2 cm -> must import as 20.0 mm (NOT 2.0 mm!)
    zmx_cm = "\n".join([
        "VERS 190513 80 12345",
        "MODE SEQ",
        "NAME CM_ObjHeight_Test",
        "UNIT CM W X W CM MR AF",
        "ENPD 1.0",
        "FTYP 1 0 2 2 0 0 0",
        "XFLN 0 0.5",
        "YFLN 0 2",
        "FWGN 1 0.8",
        "PWAV 1",
        "WAVM 1 0.55 0.25",
        "WAVM 2 0.65 1.0",
        "SURF 0",
        "  TYPE STANDARD",
        "  DISZ 10",
        "SURF 1",
        "  TYPE STANDARD",
        "  STOP",
        "  CURV 0.2",
        "  DISZ 0.4",
        "  GLAS N-BK7",
        "  DIAM 1.27",
        "SURF 2",
        "  TYPE STANDARD",
        "  CURV 0",
        "  DISZ 5",
        "  DIAM 1.27",
        "SURF 3",
        "  TYPE STANDARD",
        "  DISZ 0",
    ])
    parsed_cm = parse_zmx_as_system(zmx_cm, "cm_obj.zmx")
    cm_src = parsed_cm["spec"]["source"]
    assert cm_src["field_type"] == "object_height"
    assert abs(cm_src["object_distance_mm"] - 100.0) < 1e-4
    assert abs(cm_src["fields"][1]["x"] - 5.0) < 1e-4 and abs(cm_src["fields"][1]["y"] - 20.0) < 1e-4
    assert cm_src["wavelength_weights"] == [0.25, 1.0]

    # Angle fields in CM-unit file must stay in degrees (NOT scaled by 10!)
    zmx_cm_ang = zmx_cm.replace("FTYP 1 0 2 2 0 0 0", "FTYP 0 0 2 2 0 0 0").replace("DISZ 10", "DISZ INFINITY")
    parsed_cm_ang = parse_zmx_as_system(zmx_cm_ang, "cm_ang.zmx")
    assert parsed_cm_ang["spec"]["source"]["field_type"] == "angle"
    assert abs(parsed_cm_ang["spec"]["source"]["fields"][1]["y"] - 2.0) < 1e-4

    # 2. Credential binding: changing api_base MUST NOT leak or carry over old provider key
    tmp_store = AiCredentialStore(Path(tempfile.mkdtemp(prefix="ob_cred_bind_")) / "creds.dpapi.json")
    tmp_store.save_config(api_base="https://api.deepseek.com/v1", model="deepseek-chat", api_key="sk-ds-only-999999")
    # Different provider with empty key -> eff_key MUST be empty!
    b_diff, k_diff, _ = tmp_store.resolve_runtime_credentials("https://api.openai.com/v1", "", "gpt-4o")
    assert b_diff == "https://api.openai.com/v1" and k_diff == "", f"Key leaked across providers: {k_diff!r}"
    # Same provider (ignoring trailing slash & host case) -> key reused safely
    _, k_same, _ = tmp_store.resolve_runtime_credentials("HTTPS://API.DEEPSEEK.COM/v1/", "", "deepseek-chat")
    assert k_same == "sk-ds-only-999999"
    # save_config with new api_base + keep_existing_key=True MUST drop old key
    pub_new = tmp_store.save_config(
        api_base="https://api.openai.com/v1",
        model="gpt-4o",
        api_key=None,
        keep_existing_key=True,
    )
    assert pub_new["has_api_key"] is False and tmp_store.get_plaintext_key() == ""

    # 3. AI cancel isolation: completed run cancel & unrelated run cancel NEVER kill another job's worker
    class _FakeProc:
        def __init__(self) -> None:
            self.terminated = False

        def poll(self):
            return 0 if self.terminated else None

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout=None) -> int:
            return 0

        def kill(self) -> None:
            self.terminated = True

    loop = srv.harness.loop
    orig_proc = srv.worker._proc
    orig_owner = srv.worker._active_owner
    orig_warming = srv.worker._warming
    fake_sweep_proc = _FakeProc()
    try:
        srv.worker._proc = fake_sweep_proc  # type: ignore[assignment]
        srv.worker._warming = False
        srv.worker._active_owner = "independent-sweep-job"

        # Case A: completed AI run cancelled -> strict no-op, sweep worker untouched
        loop._register_run("airun-done-1")
        loop._update_run("airun-done-1", status="done", phase="done")
        c_done = loop.cancel_run("airun-done-1")
        assert c_done["ok"] is True and c_done.get("already_finished") is True
        assert fake_sweep_proc.terminated is False, "Completed run cancel must NOT kill active sweep worker!"

        # Case B: running AI run NOT owning worker -> sweep worker untouched
        loop._register_run("airun-running-other")
        c_other = loop.cancel_run("airun-running-other")
        assert c_other["ok"] is True
        assert fake_sweep_proc.terminated is False, "Unrelated AI cancel must NOT kill sweep worker!"

        # Case C: running AI run THAT OWNS worker -> terminates its own wedged proc cleanly
        srv.worker._active_owner = "airun-owner-1"
        loop._register_run("airun-owner-1")
        c_own = loop.cancel_run("airun-owner-1")
        assert c_own["ok"] is True
        assert fake_sweep_proc.terminated is True, "Owner cancel should abort its own inflight worker!"
    finally:
        srv.worker._proc = orig_proc
        srv.worker._active_owner = orig_owner
        srv.worker._warming = orig_warming

    # 4. Local security boundary: exact-port Origin check, no wildcard loopback CORS, POST-only Zemax refresh & DNS pinning
    client = TestClient(srv.app)
    r_xport = client.get(
        "/api/health",
        headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:9999"},
    )
    assert r_xport.status_code == 403, f"Cross-port loopback Origin must be blocked, got {r_xport.status_code}"
    r_same = client.get(
        "/api/health",
        headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
    )
    assert r_same.status_code == 200
    assert "access-control-allow-origin" not in {k.lower() for k in r_same.headers.keys()}
    assert r_same.headers.get("x-frame-options") == "DENY"

    # Zemax refresh requires POST + token (GET is strictly read-only)
    r_ref_no_tok = client.post("/api/settings/zemax/refresh")
    assert r_ref_no_tok.status_code == 403
    r_ref_ok = client.post("/api/settings/zemax/refresh", headers={"X-OpticBench-Token": srv.SESSION_TOKEN})
    assert r_ref_ok.status_code == 200 and r_ref_ok.json()["ok"] is True

    # DNS pinning: outbound stream connects to verified IP with preserved Host & TLS SNI
    captured_reqs: list[httpx.Request] = []

    def _dns_pin_handler(request: httpx.Request) -> httpx.Response:
        captured_reqs.append(request)
        return httpx.Response(200, content=b"NAME PinnedOK\n", headers={"Content-Type": "text/plain"})

    fake_addrinfo = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    with patch("opticbench.web_catalog.socket.getaddrinfo", return_value=fake_addrinfo):
        with httpx.Client(transport=httpx.MockTransport(_dns_pin_handler), follow_redirects=False) as pin_cli:
            final_u, _, _, body = _safe_stream_get("https://optics.example/lens.zmx", max_bytes=4096, client=pin_cli)
    assert final_u == "https://optics.example/lens.zmx" and body == b"NAME PinnedOK\n"
    assert len(captured_reqs) == 1
    assert captured_reqs[0].url.host == "93.184.216.34", f"Expected pinned IP connection, got {captured_reqs[0].url}"
    assert captured_reqs[0].headers.get("host") == "optics.example"
    assert captured_reqs[0].extensions.get("sni_hostname") == "optics.example"

    # 5. Exported Python metric rules execute cleanly and match runtime calculations numerically (including fallbacks!)
    exp_py = client.get("/api/metrics/rules/export").text
    ns: dict = {}
    exec(compile(exp_py, "exported_rules.py", "exec"), ns)
    for z001, z100, z050, rings in (
        (10.0, 30.0, 20.0, {0.001: 10.0, 0.5: 20.0, 1.0: 30.0}),
        (None, 30.0, 20.0, {0.5: 20.0, 1.0: 30.0}),
        (None, None, None, {0.2: 12.0, 0.8: 27.5}),
        (None, None, None, {0.5: 20.0}),
    ):
        _, _, rt_span, _ = compute_bessel_geo_interval(z001, z100, z050, ring_crossings=rings)
        exp_span = ns["calc_bessel_geo_span_mm"](z001, z100, z050, ring_crossings=rings)
        assert rt_span == exp_span, f"Mismatch for {(z001, z100, z050, rings)}: runtime={rt_span} vs exported={exp_span}"

    print("[PASS] Codex v3 Re-Audit: All 5 findings (fidelity, key binding, cancel isolation, security/DNS pin, rule parity) verified.")


def test_10_web_catalog_plan_a_extraction() -> None:
    import zlib
    from opticbench.web_catalog import (
        _extract_embedded_json_specs,
        _extract_model_links,
        _extract_optical_hints,
        _extract_pdf_links,
        _extract_pdf_text_fallback,
        web_fetch_page,
    )

    # 1. Embedded JSON specs + escaped script links (.zmx/.zip & .pdf) extracted BEFORE stripping <script>
    spa_html = """<!doctype html><html><head>
      <script type="application/ld+json">
        {"@type": "Product", "name": "LA1433", "additionalProperty": [
          {"name": "Effective Focal Length", "value": "150.0 mm"},
          {"name": "Radius of Curvature R1", "value": "77.3 mm"},
          {"name": "Center Thickness", "value": "3.6 mm"},
          {"name": "Substrate", "value": "N-BK7"}
        ]}
      </script>
      <script id="__NEXT_DATA__" type="application/json">
        {"props":{"downloads":{"zemax":"https:\\/\\/93.184.216.34\\/thorcat\\/LA1433-Zemax(ZMX).zip","drawing":"\\/documents\\/LA1433-AutoCADPDF.pdf"}}}
      </script>
    </head><body><div id="root"></div></body></html>"""

    models = _extract_model_links(spa_html, "https://93.184.216.34/thorproduct.cfm?partnumber=LA1433")
    pdfs = _extract_pdf_links(spa_html, "https://93.184.216.34/thorproduct.cfm?partnumber=LA1433")
    specs = _extract_embedded_json_specs(spa_html)
    assert any("LA1433-Zemax(ZMX).zip" in u for u in models), models
    assert any("LA1433-AutoCADPDF.pdf" in u for u in pdfs), pdfs
    assert any("77.3 mm" in s for s in specs) and any("N-BK7" in s for s in specs), specs

    # 2. Static PDF datasheet extraction (both full pipeline & zero-dependency fallback)
    stream_body = zlib.compress(
        b"BT /F1 12 Tf (Part LA1433 Plano-Convex Lens) Tj "
        b"(Diameter: 25.4 mm  EFL: 150.0 mm  R1: 77.3 mm  Center Thickness: 3.6 mm  Material: N-BK7) Tj ET"
    )
    minimal_pdf = (
        b"%PDF-1.4\n1 0 obj << /Length "
        + str(len(stream_body)).encode()
        + b" /Filter /FlateDecode >>\nstream\n"
        + stream_body
        + b"\nendstream\nendobj\n%%EOF\n"
    )
    fb_txt = _extract_pdf_text_fallback(minimal_pdf)
    assert "77.3 mm" in fb_txt and "N-BK7" in fb_txt, fb_txt
    hints = _extract_optical_hints(fb_txt)
    assert "N-BK7" in (hints.get("materials") or [])
    assert hints.get("radius_matches") and hints.get("thickness_matches") and hints.get("efl_matches"), hints

    # 3. web_fetch_page handles SPA JSON page, PDF datasheet, and empty JS/bot-blocked shell cleanly
    def _mock_web(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p.endswith(".pdf"):
            return httpx.Response(200, content=minimal_pdf, headers={"Content-Type": "application/pdf"})
        if "spa" in p:
            return httpx.Response(200, content=spa_html.encode("utf-8"), headers={"Content-Type": "text/html"})
        if "cf" in p:
            return httpx.Response(
                200,
                content=b"<html><body><h1>Just a moment...</h1><p>Checking your browser</p></body></html>",
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(
            200,
            content=b'<html><body><noscript>Please enable JavaScript</noscript><a href="/docs/spec.pdf">PDF</a></body></html>',
            headers={"Content-Type": "text/html"},
        )

    with httpx.Client(transport=httpx.MockTransport(_mock_web), follow_redirects=False) as cli:
        res_spa = web_fetch_page("https://93.184.216.34/spa", client=cli)
        assert res_spa["ok"] and res_spa["is_js_shell"] is False
        assert any("LA1433-Zemax(ZMX).zip" in u for u in res_spa["model_links"])
        assert "77.3 mm" in res_spa["text_preview"]

        res_pdf = web_fetch_page("https://93.184.216.34/LA1433.pdf", client=cli)
        assert res_pdf["ok"] and res_pdf["is_pdf"] is True
        assert "77.3 mm" in res_pdf["text_preview"] and "N-BK7" in (res_pdf["optical_hints"].get("materials") or [])

        res_js = web_fetch_page("https://93.184.216.34/empty", client=cli)
        assert res_js["ok"] and res_js["is_js_shell"] is True
        assert any(u.endswith("/docs/spec.pdf") for u in res_js["pdf_links"])
        assert "PDF" in res_js["hint"]

        res_cf = web_fetch_page("https://93.184.216.34/cf", client=cli)
        assert res_cf["ok"] and res_cf["is_bot_blocked"] is True and "禁止绕过" in res_cf["hint"]

    print("[PASS] Plan A Web Catalog: Embedded JSON specs, script .zmx/.pdf links, PDF parsing & JS/bot shell hints verified.")


def test_11_self_updater_and_security() -> None:
    import os
    import subprocess
    from fastapi.testclient import TestClient
    from opticbench.updater import UpdateManager, _sanitize_remote_url
    from opticbench import server as srv

    # 1. Remote URL credential sanitizer never leaks PAT/password
    assert _sanitize_remote_url("https://user:ghp_secret123@github.com/Neri886/OpticBench.git") == "https://github.com/Neri886/OpticBench"
    assert _sanitize_remote_url("git@github.com:Neri886/OpticBench.git") == "https://github.com/Neri886/OpticBench"

    # 2. Archive mode (no .git) reports cleanly without crashing
    with tempfile.TemporaryDirectory(prefix="ob_upd_arch_") as td:
        mgr_arch = UpdateManager(Path(td))
        st_arch = mgr_arch.get_status()
        assert st_arch["ok"] is True and st_arch["local"]["mode"] == "archive"
        chk_arch = mgr_arch.check_for_updates()
        assert chk_arch["ok"] is True and chk_arch["has_update"] is False and chk_arch["can_auto_update"] is False
        app_arch = mgr_arch.apply_update()
        assert app_arch["ok"] is False

    # 3. Full local bare-repo Git check -> dirty-tree block -> clean ff-only pull -> data/ preserved
    with tempfile.TemporaryDirectory(prefix="ob_upd_git_") as td:
        td_p = Path(td)
        bare = td_p / "origin.git"
        work_a = td_p / "work_a"
        work_b = td_p / "work_b"
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }

        def _g(args: list[str], cwd: Path) -> None:
            r = subprocess.run(["git", *args], cwd=str(cwd), env=git_env, capture_output=True, text=True)
            assert r.returncode == 0, f"git {args} failed: {r.stderr}"

        bare.mkdir()
        _g(["init", "--bare", "-b", "main"], bare)
        _g(["clone", str(bare), str(work_a)], td_p)
        _g(["checkout", "-b", "main"], work_a)
        (work_a / ".gitignore").write_text("data/\n", encoding="utf-8")
        (work_a / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
        _g(["add", "."], work_a)
        _g(["commit", "-m", "initial commit"], work_a)
        _g(["push", "-u", "origin", "main"], work_a)

        _g(["clone", str(bare), str(work_b)], td_p)
        # Create local user data/ file that MUST survive update untouched
        (work_b / "data").mkdir()
        (work_b / "data" / "catalog.sqlite").write_text("LOCAL_CATALOG_DATA", encoding="utf-8")

        # Push a new commit from work_a to bare origin
        (work_a / "app.py").write_text("VERSION = 2\n", encoding="utf-8")
        _g(["add", "app.py"], work_a)
        _g(["commit", "-m", "feat: upgrade to v2"], work_a)
        _g(["push", "origin", "main"], work_a)

        mgr = UpdateManager(work_b)
        # Dirty working tree must detect update but BLOCK auto-update
        (work_b / "app.py").write_text("VERSION = 999\n", encoding="utf-8")
        chk_dirty = mgr.check_for_updates()
        assert chk_dirty["ok"] is True and chk_dirty["has_update"] is True and chk_dirty["behind_count"] == 1
        assert chk_dirty["can_auto_update"] is False and "未提交" in chk_dirty["block_reason"]
        app_dirty = mgr.apply_update(install_deps=False)
        assert app_dirty["ok"] is False and "未提交" in app_dirty["error"]

        # Clean tree -> check & apply succeeds cleanly, sets restart_required=True, keeps data/ intact
        _g(["checkout", "--", "app.py"], work_b)
        chk_clean = mgr.check_for_updates()
        assert chk_clean["ok"] is True and chk_clean["can_auto_update"] is True
        assert chk_clean["pending_commits"][0]["subject"] == "feat: upgrade to v2"

        app_ok = mgr.apply_update(install_deps=False)
        assert app_ok["ok"] is True and app_ok["updated"] is True
        assert app_ok["restart_required"] is True and "app.py" in app_ok["changed_files"]
        assert (work_b / "app.py").read_text(encoding="utf-8") == "VERSION = 2\n"
        assert (work_b / "data" / "catalog.sqlite").read_text(encoding="utf-8") == "LOCAL_CATALOG_DATA"

    # 4. API security: GET status is read-only; POST check/apply/restart require session token
    client = TestClient(srv.app)
    r_st = client.get("/api/system/update/status")
    assert r_st.status_code == 200 and r_st.json()["ok"] is True
    for ep in ("/api/system/update/check", "/api/system/update/apply", "/api/system/restart"):
        r_no_tok = client.post(ep)
        assert r_no_tok.status_code == 403, f"{ep} must require session token, got {r_no_tok.status_code}"

    print("[PASS] Feature: Self-updater (git ff-only, dirty guard, data/ preservation, archive mode & token auth) verified.")


def test_12_lensbench_discovery_and_universal_updater() -> None:
    import hashlib
    import io
    import json
    import zipfile
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    from opticbench import server as srv
    from opticbench.settings import AppSettingsStore, discover_lensbench_executables
    from opticbench.updater import UpdateManager

    # 1. Whole-disk discovery prioritizes complete bridge/ bundle over incomplete lone lb.exe
    with tempfile.TemporaryDirectory(prefix="ob_lb_scan_") as td:
        root = Path(td)
        # Incomplete copy (shallow)
        inc_dir = root / "alone"
        inc_dir.mkdir(parents=True)
        (inc_dir / "lb.exe").write_bytes(b"MZ")
        # Complete copy (nested)
        comp_dir = root / "LabTools" / "Optics" / "LensBench" / "bridge"
        (comp_dir / "engine").mkdir(parents=True)
        (comp_dir / "lb.exe").write_bytes(b"MZ")
        (comp_dir / "python311.dll").write_bytes(b"DLL")

        res = discover_lensbench_executables(extra_roots=[root], deep_scan=True, timeout_s=5.0)
        assert res["found"] is True and len(res["candidates"]) == 2
        assert Path(res["best_path"]).resolve() == (comp_dir / "lb.exe").resolve()
        assert res["candidates"][0]["complete"] is True
        assert res["candidates"][1]["complete"] is False

        # AppSettingsStore scan, persist, override & reset
        st_path = root / "app_settings.json"
        store = AppSettingsStore(st_path, root_dir=root)
        scanned = store.scan_and_resolve_lensbench(deep_scan=True, apply_best=True, extra_roots=[root])
        assert scanned["exists"] is True and scanned["complete"] is True
        assert Path(scanned["exe_path"]).resolve() == (comp_dir / "lb.exe").resolve()
        # Manual directory path auto-resolves to lb.exe
        manual = store.set_lensbench_exe(str(comp_dir))
        assert manual["source"] == "user" and Path(manual["exe_path"]).resolve() == (comp_dir / "lb.exe").resolve()
        # Clear override falls back to remembered auto path
        cleared = store.set_lensbench_exe(None)
        assert cleared["source"] == "auto" and cleared["exists"] is True

        # Feed URL validation
        assert store.set_update_feed_url("https://releases.example.org/opticbench/latest.json").startswith("https://")
        try:
            store.set_update_feed_url("file:///etc/passwd")
            raise AssertionError("Non-HTTP feed URL must be rejected")
        except ValueError:
            pass

    # 2. Offline ZIP upgrade + GitHub wrapper strip + Zip-Slip rejection + data/.venv preservation
    def _make_zip(entries: dict[str, bytes]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in entries.items():
                zf.writestr(name, content)
        return buf.getvalue()

    with tempfile.TemporaryDirectory(prefix="ob_zip_upd_") as td:
        app_root = Path(td)
        (app_root / "opticbench").mkdir(parents=True)
        (app_root / "web").mkdir(parents=True)
        (app_root / "data").mkdir(parents=True)
        (app_root / ".venv").mkdir(parents=True)
        (app_root / "opticbench" / "server.py").write_text("# v1\n", encoding="utf-8")
        (app_root / "opticbench" / "version.json").write_text(json.dumps({"version": "0.3.0"}), encoding="utf-8")
        (app_root / "web" / "index.html").write_text("<h1>v1</h1>", encoding="utf-8")
        (app_root / "data" / "catalog.sqlite").write_text("USER_CATALOG_KEEP", encoding="utf-8")
        (app_root / ".venv" / "marker.txt").write_text("USER_VENV_KEEP", encoding="utf-8")

        mgr = UpdateManager(app_root)

        # Reject Zip-Slip
        evil_zip = _make_zip({"../escape.txt": b"pwn", "opticbench/server.py": b"x", "web/index.html": b"x"})
        r_evil = mgr.apply_zip_package(evil_zip, install_deps=False)
        assert r_evil["ok"] is False and "越界" in r_evil["error"]

        # Reject non-OpticBench ZIP
        bad_zip = _make_zip({"readme.txt": b"hello"})
        r_bad = mgr.apply_zip_package(bad_zip, install_deps=False)
        assert r_bad["ok"] is False and "缺少核心文件" in r_bad["error"]

        # Valid wrapped ZIP (like OpticBench-main/...) updates code & version while NEVER overwriting data/ or .venv/
        good_zip = _make_zip(
            {
                "OpticBench-v0.3.1/opticbench/server.py": b"# v2\n",
                "OpticBench-v0.3.1/opticbench/version.json": json.dumps({"version": "0.3.1", "notes": "New"}).encode("utf-8"),
                "OpticBench-v0.3.1/web/index.html": b"<h1>v2</h1>",
                "OpticBench-v0.3.1/data/catalog.sqlite": b"SHOULD_BE_IGNORED",
                "OpticBench-v0.3.1/.venv/marker.txt": b"SHOULD_BE_IGNORED",
            }
        )
        r_good = mgr.apply_zip_package(good_zip, filename="OpticBench-update-v0.3.1.zip", install_deps=False)
        assert r_good["ok"] is True and r_good["updated"] is True
        assert r_good["new_version"] == "0.3.1" and r_good["restart_required"] is True
        assert (app_root / "opticbench" / "server.py").read_text(encoding="utf-8") == "# v2\n"
        assert (app_root / "data" / "catalog.sqlite").read_text(encoding="utf-8") == "USER_CATALOG_KEEP"
        assert (app_root / ".venv" / "marker.txt").read_text(encoding="utf-8") == "USER_VENV_KEEP"

        # 3. Static read-only HTTP manifest feed (`latest.json`) with SHA-256 tamper rejection & valid upgrade
        v32_zip = _make_zip(
            {
                "opticbench/server.py": b"# v3\n",
                "opticbench/version.json": json.dumps({"version": "0.3.2"}).encode("utf-8"),
                "web/index.html": b"<h1>v3</h1>",
            }
        )
        v32_sha = hashlib.sha256(v32_zip).hexdigest()
        feed_url = "https://updates.example.org/opticbench/latest.json"
        mgr_feed = UpdateManager(app_root, feed_url_getter=lambda: feed_url)

        bad_manifest = json.dumps(
            {
                "version": "0.3.2",
                "package_url": "OpticBench-update-v0.3.2.zip",
                "sha256": "0" * 64,
            }
        ).encode("utf-8")

        def _fake_get_bad(url: str, *, max_bytes: int, timeout_s: float = 25.0) -> bytes:
            return bad_manifest if url.endswith("latest.json") else v32_zip

        with patch("opticbench.updater._http_get_bounded", side_effect=_fake_get_bad):
            chk = mgr_feed.check_for_updates()
            assert chk["ok"] is True and chk["mode"] == "feed" and chk["has_update"] is True
            app_tampered = mgr_feed.apply_update(install_deps=False)
            assert app_tampered["ok"] is False and "SHA-256" in app_tampered["error"]

        good_manifest = json.dumps(
            {
                "version": "0.3.2",
                "released_at": "2026-12-10",
                "notes": "Static feed upgrade",
                "package_url": "OpticBench-update-v0.3.2.zip",
                "sha256": v32_sha,
            }
        ).encode("utf-8")

        def _fake_get_good(url: str, *, max_bytes: int, timeout_s: float = 25.0) -> bytes:
            return good_manifest if url.endswith("latest.json") else v32_zip

        with patch("opticbench.updater._http_get_bounded", side_effect=_fake_get_good):
            app_ok = mgr_feed.apply_update(install_deps=False)
            assert app_ok["ok"] is True and app_ok["updated"] is True and app_ok["new_version"] == "0.3.2"
            assert (app_root / "opticbench" / "server.py").read_text(encoding="utf-8") == "# v3\n"
            assert (app_root / "data" / "catalog.sqlite").read_text(encoding="utf-8") == "USER_CATALOG_KEEP"

        # 3b. Mirrors can serve ZIPs protected by a trusted direct or signed manifest.
        from scripts.build_release import _sign_manifest

        version_file = app_root / "opticbench" / "version.json"
        release_metadata = {"version": "0.3.2", "release_repo": "example/OpticBench"}
        version_file.write_text(json.dumps(release_metadata), encoding="utf-8")
        v33_zip = _make_zip(
            {
                "opticbench/server.py": b"# v4-mirror\n",
                "opticbench/version.json": json.dumps({"version": "0.3.3", "release_repo": "example/OpticBench"}).encode("utf-8"),
                "web/index.html": b"<h1>v4</h1>",
            }
        )
        v33_sha = hashlib.sha256(v33_zip).hexdigest()
        v33_manifest = {
            "version": "0.3.3", "tag": "v0.3.3", "release_date": "2026-12-11",
            "package_name": "OpticBench-update-v0.3.3.zip", "download_url": "OpticBench-update-v0.3.3.zip",
            "sha256": v33_sha, "size_bytes": len(v33_zip),
        }
        tried_urls: list[str] = []
        direct_manifest = False

        def _fake_mirror_get(url: str, *, max_bytes: int, timeout_s: float = 25.0, github_repo: str = "") -> bytes:
            tried_urls.append(url)
            if url.endswith("latest.json"):
                if url.startswith("https://github.com/"):
                    assert github_repo == "example/OpticBench"
                    if not direct_manifest:
                        raise RuntimeError("timed out")
                return json.dumps(v33_manifest).encode("utf-8")
            if "ghfast.top" in url:
                return b"CORRUPTED_PROXY_HTML"
            if "gh-proxy.com" in url:
                return v33_zip
            raise RuntimeError("unreachable")

        mgr_rel = UpdateManager(app_root)
        assert mgr_rel.get_local_info()["mode"] == "release"
        with patch.dict(os.environ, {"OPTICBENCH_GH_MIRRORS": ""}), \
             patch("opticbench.updater._http_get_bounded", side_effect=_fake_mirror_get):
            refused = mgr_rel.apply_update(install_deps=False)
            assert not refused["ok"] and "拒绝第三方镜像" in refused["error"] and "离线上传 ZIP" in refused["error"]
            assert all(u.endswith("latest.json") for u in tried_urls)
            version_file.write_text(json.dumps({**release_metadata, "release_public_key": _SIGNING_PUBLIC}), encoding="utf-8")
            assert not mgr_rel.check_for_updates()["ok"]  # Pinning alone does not authenticate an unsigned response.
            v33_manifest["signature_ed25519"] = _sign_manifest(v33_manifest, _SIGNING_SEED, _SIGNING_PUBLIC)
            chk_m = mgr_rel.check_for_updates()
            assert chk_m["ok"] is True and chk_m["mode"] == "release" and chk_m["has_update"] is True
            assert "ghfast.top" in chk_m["channel_label"]

            # Unpinned trusted direct manifest: only the ZIP is downloaded via mirrors.
            version_file.write_text(json.dumps(release_metadata), encoding="utf-8")
            del v33_manifest["signature_ed25519"]
            direct_manifest = True
            tried_urls.clear()
            app_m = mgr_rel.apply_update(install_deps=False)
            assert app_m["ok"] is True and app_m["updated"] is True and app_m["new_version"] == "0.3.3"
            assert "gh-proxy.com" in app_m["source"]
            assert (app_root / "opticbench" / "server.py").read_text(encoding="utf-8") == "# v4-mirror\n"
            assert (app_root / "data" / "catalog.sqlite").read_text(encoding="utf-8") == "USER_CATALOG_KEEP"
        assert [httpx.URL(u).host for u in tried_urls] == ["github.com", "github.com", "ghfast.top", "gh-proxy.com"]

        # 3c. Current real repo (.git + version.json with release_repo) must auto-select 'git' mode for team/private collaboration
        assert srv.update_manager.get_local_info()["mode"] == "git"

    # 4. API token enforcement for new LensBench & universal updater endpoints
    client = TestClient(srv.app)
    r_lb_get = client.get("/api/settings/lensbench")
    assert r_lb_get.status_code == 200 and r_lb_get.json()["ok"] is True
    for ep in ("/api/settings/lensbench", "/api/settings/lensbench/scan", "/api/system/update/config", "/api/system/update/upload"):
        r_no_tok = client.post(ep)
        assert r_no_tok.status_code == 403, f"{ep} must require session token, got {r_no_tok.status_code}"

    print("[PASS] Feature: LensBench whole-disk discovery, static feed SHA-256 check & offline ZIP upgrade verified.")


def test_13_atomic_credential_snapshot() -> None:
    from opticbench.credentials import _normalize_api_base

    reached = threading.Event()
    switched = threading.Event()
    provider_a, provider_b = "https://a.example/v1", "https://b.example/v1"

    def _normalize(url):
        # Pause the resolver after the read and allow a real save_config to replace it.
        reached.set()
        if not switched.wait(3):
            raise TimeoutError("test did not complete provider switch")
        return _normalize_api_base(url)

    with tempfile.TemporaryDirectory() as td, \
         patch("opticbench.credentials._dpapi_protect", side_effect=lambda b: b), \
         patch("opticbench.credentials._dpapi_unprotect", side_effect=lambda b: b), \
         ThreadPoolExecutor(max_workers=1) as pool:
        store = AiCredentialStore(Path(td) / "creds.json")
        store.save_config(api_base=provider_a, model="model-a", api_key="key-a")
        with patch("opticbench.credentials._normalize_api_base", side_effect=_normalize), \
             patch.object(store, "_read_raw", wraps=store._read_raw) as reads:
            resolve = pool.submit(store.resolve_runtime_credentials, provider_a, None, None)
            try:
                assert reached.wait(3)
                store.save_config(api_base=provider_b, model="model-b", api_key="key-b")
                reads_after_save = reads.call_count
            finally:
                switched.set()
            assert resolve.result(timeout=3) == (provider_a, "key-a", "model-a")
            assert reads.call_count == reads_after_save == 3  # One resolver read, two save/public reads.
        assert store.resolve_runtime_credentials(None, None, None) == (provider_b, "key-b", "model-b")
        assert store.resolve_runtime_credentials(provider_a, None, None)[1] == ""


def test_14_manifest_signature_build_and_trusted_redirect() -> None:
    from opticbench import updater
    from scripts import build_release

    # Signature generated independently with OpenSSL Ed25519 for these canonical bytes.
    manifest = {
        "version": "1.2.3", "tag": "v1.2.3", "release_date": "2026-12-10", "package_name": "OpticBench.zip",
        "sha256": "a" * 64, "size_bytes": 123, "download_url": "https://example.org/发布/OpticBench.zip",
        "signature_ed25519": "9d067b6791480be44c4af76693fa87daf5adf60fdc98ffe73eede3dfb1db30e0f6"
        "91bca9036eef1f1a13f724445d425c9a039c3cbe847ff0a2d32f761024ca0b",
    }
    verify = updater.verify_manifest_signature
    assert verify(manifest, _SIGNING_PUBLIC)
    assert build_release._sign_manifest(manifest, _SIGNING_SEED, _SIGNING_PUBLIC) == manifest["signature_ed25519"]
    for field in ("version", "tag", "release_date", "package_name", "sha256", "size_bytes", "download_url"):
        assert not verify({**manifest, field: 124 if field == "size_bytes" else "changed"}, _SIGNING_PUBLIC)
    assert not verify({**manifest, "signature_ed25519": "bad-hex"}, _SIGNING_PUBLIC)
    assert not verify({**manifest, "signature_ed25519": manifest["signature_ed25519"][:64] + "ff" * 32}, _SIGNING_PUBLIC)
    assert not verify(manifest, "01" + "00" * 31)  # Identity is not an acceptable release key.

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "opticbench").mkdir()
        (root / "opticbench" / "version.json").write_text(
            json.dumps({"version": "0.3.0", "release_repo": "example/OpticBench", "release_public_key": _SIGNING_PUBLIC}),
            encoding="utf-8",
        )
        out = root / "release-out"
        with patch.object(build_release, "ROOT", root), patch.object(build_release, "DIST_DIR", out), \
             patch.object(build_release, "_git_tracked_files", return_value=["opticbench/version.json"]), \
             patch.object(build_release, "_recent_changelog", return_value=[]):
            for env_key, cli in (("", ["--sign-key-hex", _SIGNING_SEED.hex()]), (_SIGNING_SEED.hex(), [])):
                with patch.dict(os.environ, {"OPTICBENCH_RELEASE_SIGNING_KEY": env_key}), \
                     patch.object(sys, "argv", ["build_release.py", "--no-catalog", *cli]):
                    build_release.main()
                built = json.loads((out / "latest.json").read_text(encoding="utf-8"))
                assert verify(built, _SIGNING_PUBLIC)
        repo = updater.UpdateManager(root, feed_url_getter=lambda: "")
        feed = updater.UpdateManager(root, feed_url_getter=lambda: "https://example.org/latest.json")
        with patch.dict(os.environ, {"OPTICBENCH_GH_MIRRORS": ""}), \
             patch.object(updater, "_http_get_bounded", return_value=json.dumps(
                 {**manifest, "package_url": "https://unexpected.example/archive.zip"},
             ).encode("utf-8")):
            assert repo.check_for_updates()["ok"]
            checked = feed.check_for_updates()
            assert checked["ok"] and checked["package_url"] == manifest["download_url"]
        with patch.object(updater, "_http_get_bounded", return_value=json.dumps(
            {**manifest, "signature_ed25519": ""},
        ).encode("utf-8")):
            assert not repo.check_for_updates()["ok"]
            assert not feed.check_for_updates()["ok"]

    url = "https://github.com/example/OpticBench/releases/latest/download/latest.json"
    hops = []
    target = "https://ghfast.top/untrusted/latest.json"

    def handle(req):
        hops.append(req.url.host)
        return httpx.Response(302, headers={"Location": target}) if req.url.host == "github.com" else httpx.Response(200, content=b"ok")

    client_type = httpx.Client
    with patch.object(updater.httpx, "Client", side_effect=lambda **kw: client_type(transport=httpx.MockTransport(handle), **kw)):
        try:
            updater._http_get_bounded(url, max_bytes=16, github_repo="example/OpticBench")
        except ValueError as exc:
            assert "重定向" in str(exc)
        else:
            raise AssertionError("Unsigned direct manifest cannot be redirected to a third-party mirror")
        assert hops == ["github.com"]
        target = "https://release-assets.githubusercontent.com/signed-asset"
        assert updater._http_get_bounded(url, max_bytes=16, github_repo="example/OpticBench") == b"ok"
        assert hops[-2:] == ["github.com", "release-assets.githubusercontent.com"]


def _wait_scan(getter, job_id: str) -> dict:
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        job = getter(job_id)
        if job["status"] in ("done", "cancelled", "error"):
            return job
        time.sleep(.01)
    raise AssertionError(f"scan {job_id} never reached a terminal status")


def test_15_scan_admission_and_retention() -> None:
    from opticbench import server as srv
    from opticbench.zemax_service import MAX_TERMINAL_SCAN_JOBS

    with tempfile.TemporaryDirectory() as td:
        svc = ZemaxService(sim_service, Path(td))
        svc._connected = True
        with patch.object(svc, "_rpc_locked", return_value={"planes": []}) as rpc, \
             patch.object(srv, "zemax_service", svc), ThreadPoolExecutor(max_workers=2) as pool:
            client = TestClient(app)
            headers = {"X-OpticBench-Token": SESSION_TOKEN}
            with svc._lock:
                futures = (
                    pool.submit(svc.start_pop_job, ZemaxPopRequest()),
                    pool.submit(svc.start_huygens_job, ZemaxHuygensRequest()),
                )
                pop, huygens = [f.result(timeout=2)["job_id"] for f in futures]
                for endpoint in ("pop", "huygens-psf"):
                    refused = client.post(f"/api/zemax/{endpoint}", json={}, headers=headers)
                    assert refused.status_code == 429 and "OB-ZMX-429" in refused.json()["detail"]
                svc.cancel_huygens_job(huygens)
                rpc.assert_not_called()
            assert _wait_scan(svc.get_pop_job, pop)["status"] == "done"
            assert _wait_scan(svc.get_huygens_job, huygens)["status"] == "cancelled"
            assert [call.args[0] for call in rpc.call_args_list] == ["run_pop"]
            for start, get, req, jobs, original in (
                (svc.start_pop_job, svc.get_pop_job, ZemaxPopRequest(), svc._pop_jobs, pop),
                (svc.start_huygens_job, svc.get_huygens_job, ZemaxHuygensRequest(), svc._huygens_jobs, huygens),
            ):
                recent = []
                for _ in range(MAX_TERMINAL_SCAN_JOBS + 1):
                    jid = start(req)["job_id"]
                    assert _wait_scan(get, jid)["status"] == "done"
                    recent.append(jid)
                assert list(jobs) == recent[-MAX_TERMINAL_SCAN_JOBS:] and original not in jobs
            assert not list(svc.jobs_root.glob("*.cancel"))


def test_16_scan_model_identity_and_diagnostic_sanitization() -> None:
    with tempfile.TemporaryDirectory() as td:
        svc = ZemaxService(sim_service, Path(td))
        svc._connected = True
        a, b = _sample_spec("Model A", 50), _sample_spec("Model B", 80)
        with patch.object(svc, "_rpc_locked") as rpc, \
             patch("opticbench.zemax_service.record_error", return_value={"trace_id": "TESTID"}) as record:
            rpc.side_effect = lambda cmd, *args, **kwargs: (
                {"connected": True} if cmd == "load_zmx" else {
                    "axial_summary": {"best_plane_index": 0}, "planes": [{"box_um": 32}],
                }
            )
            identity_a = svc.sync_bench(a)
            sha_a, sha_b = _compute_spec_sha256(a), _compute_spec_sha256(b)
            assert identity_a["spec_sha256"] == sha_a
            with svc._lock:
                stale_pop = svc.start_pop_job(ZemaxPopRequest(expected_spec_sha256=sha_a))["job_id"]
                stale_huygens = svc.start_huygens_job(ZemaxHuygensRequest(expected_spec_sha256=sha_a))["job_id"]
                svc._sync_bench_locked(b)
            for get, jid in ((svc.get_pop_job, stale_pop), (svc.get_huygens_job, stale_huygens)):
                job = _wait_scan(get, jid)
                assert job["status"] == "error" and "OB-ZMX-409" in job["error"]
            assert [call.args[0] for call in rpc.call_args_list] == ["load_zmx", "load_zmx"]
            for start, get, req in (
                (svc.start_pop_job, svc.get_pop_job, ZemaxPopRequest(expected_spec_sha256=sha_b)),
                (svc.start_huygens_job, svc.get_huygens_job, ZemaxHuygensRequest(expected_spec_sha256=sha_b)),
            ):
                good = _wait_scan(get, start(req)["job_id"])["result"]
                assert good["spec_sha256"] == sha_b and good["model_revision"] == svc._model_revision
                assert good["model_revision"] != identity_a["model_revision"]
                assert good["config"]["window_um"] == 32
                assert "expected_spec_sha256" not in rpc.call_args.args[1]

            uploaded = svc.load_uploaded_file("file.zmx", b"NAME Uploaded")
            assert uploaded["spec_sha256"] is None and uploaded["model_revision"] != good["model_revision"]
            unsynced = _wait_scan(svc.get_pop_job, svc.start_pop_job(ZemaxPopRequest())["job_id"])["result"]
            assert unsynced["spec_sha256"] is None and unsynced["model_revision"] == uploaded["model_revision"]
            svc.disconnect()
            assert svc._loaded_spec_sha256 is None and svc._model_revision != uploaded["model_revision"]

            svc._connected = True
            internal = RuntimeError(r"Traceback: C:\internal\zemax\secret.zmx")
            rpc.side_effect = internal
            failure = _wait_scan(svc.get_huygens_job, svc.start_huygens_job(ZemaxHuygensRequest())["job_id"])
            record.assert_called_with("OB-ZMX-500", str(internal), exc=internal, context={"job_id": failure["job_id"]})
            assert failure["status"] == "error" and failure["error_id"] == "TESTID"
            assert "TESTID" in failure["error"] and "secret.zmx" not in json.dumps(failure)


def test_17_snapshot_limits_provenance_tokens_and_fast_rail_field() -> None:
    from opticbench import server as srv
    from opticbench.compare import SchemeCompareStore

    store = SchemeCompareStore()
    client = TestClient(app)
    base = "/api/compare/snapshots"
    headers = {"X-OpticBench-Token": SESSION_TOKEN}
    spec = _sample_spec("Snapshot", 50)
    sha = _compute_spec_sha256(spec)
    request = {"name": "test", "spec": spec.model_dump(mode="json")}
    for endpoint in (base, "/api/zemax/huygens-psf/h1", "/api/zemax/pop/p1"):
        assert client.get(endpoint).status_code == 403
    rail = {"spec_sha256": sha, "diagnostics": {"server": True}}
    with patch.object(srv, "compare_store", store), patch.object(srv, "fast_trace_bench", return_value=rail) as trace, \
         patch.object(srv.zemax_service, "get_huygens_job", return_value={"job_id": "h1"}) as get_huygens, \
         patch.object(srv.zemax_service, "get_pop_job", return_value={"job_id": "p1"}) as get_pop:
        assert client.get(base, headers=headers).status_code == 200
        assert client.get("/api/zemax/huygens-psf/h1", headers=headers).json()["job_id"] == "h1"
        assert client.get("/api/zemax/pop/p1", headers=headers).json()["job_id"] == "p1"
        get_huygens.assert_called_once_with("h1")
        get_pop.assert_called_once_with("p1")
        assert client.post("/api/fast-rail/trace", json={"spec": request["spec"], "field_index": 1}, headers=headers).status_code == 200
        assert trace.call_args.kwargs["field_index"] == 1
        trace.reset_mock()

        for extra in ({"name": "x" * 121}, {"notes": "x" * 2001}):
            assert client.post(base, json={**request, **extra}, headers=headers).status_code == 422
        oversized = iter([b'{"notes":"', b"x" * (1024 * 1024), b"x" * (1024 * 1024), b'"}'])
        assert client.post(base, content=oversized, headers=headers).status_code == 413
        trace.assert_not_called()
        assert store.list_snapshots() == []

        for wrong_hash in ({}, {"spec_sha256": ""}, {"spec_sha256": "wrong"}):
            snapshot = client.post(base, json={**request,
                "huygens": {**wrong_hash, "config": {"wave_index": 1}},
                "pop": {**wrong_hash, "config": {"wave_index": 1}},
                "fast_rail": {**wrong_hash, "diagnostics": {"server": False}},
            }, headers=headers).json()["snapshot"]
            assert snapshot["summary"]["wave_source"] is None
            assert snapshot["summary"]["fast_rail"]["diagnostics"] == {"server": True}
        assert trace.call_count == 3
        assert trace.call_args.args[0] == spec
        trace.reset_mock()
        curve = list(range(1300))
        for source in ("huygens", "pop"):
            checked = client.post(base, json={**request, "fast_rail": rail, source: {
                "spec_sha256": sha, "axial_summary": {"best_plane_index": 0, "axial_dz_mm": curve},
                "planes": [{"profile": {"radial_r_um": curve, "radial_profile_norm": curve}}],
            }}, headers=headers)
            assert checked.status_code == 200, checked.text
            snapshot = checked.json()["snapshot"]
            assert snapshot["summary"]["wave_source"] == source
            for key in ("axial_dz_mm", "radial_r_um", "radial_profile_norm"):
                retained = snapshot["wave"][key]
                assert len(retained) == 1024 and retained[0] == 0 and retained[-1] == curve[-1]
        trace.assert_not_called()
        assert client.post(base, json=request, headers=headers).status_code == 200
        trace.assert_called_once_with(spec)


def main() -> None:
    test_1_zmx_roundtrip_fidelity()
    test_2_and_6_zemax_concurrency_and_timeout()
    test_3_and_4_security_auth_dpapi_and_xss()
    test_5_ssrf_redirect_stream_and_zip_bomb()
    test_6_zemax_integration_toggle()
    test_7_lensbench_breaker_and_ai_cancel()
    test_8_metric_rules_field_types_and_clean_copy()
    test_9_codex_v3_re_audit_fixes()
    test_10_web_catalog_plan_a_extraction()
    test_11_self_updater_and_security()
    test_12_lensbench_discovery_and_universal_updater()
    test_13_atomic_credential_snapshot()
    test_14_manifest_signature_build_and_trusted_redirect()
    test_15_scan_admission_and_retention()
    test_16_scan_model_identity_and_diagnostic_sanitization()
    test_17_snapshot_limits_provenance_tokens_and_fast_rail_field()
    print("\nALL REGRESSION CHECKS PASSED!")


if __name__ == "__main__":
    main()
