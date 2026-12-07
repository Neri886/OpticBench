"""End-to-end verification for:
1. Automated 1D Sweep bugfix (explicit error surfacing on LensBench failure + live Zemax engine sweep & auto-fallback)
2. DeepSeek-Harness microkernel (reversible plugin mount/unmount, hooks, external Python plugin, skills, JSONL session log)
3. Web optical search + datasheet/ZMX online import into CatalogDB
4. FastAPI routes (/api/harness/*, /api/catalog/web/*, /api/sweeps)
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient

from opticbench.ai_tools import AgentRunContext
from opticbench.models import AiChatRequest, BenchSpec, ElementSpec, ImagePlaneSpec, SourceSpec, SweepAxis, SweepRequest
from opticbench.server import SESSION_TOKEN, app, catalog_db, harness, sim_service, zemax_service
from opticbench.web_catalog import import_lens_from_datasheet, web_search_optics


def _make_la1207_spec() -> BenchSpec:
    hits = catalog_db.search(query="LA1207", limit=1)
    assert hits, "LA1207 should exist in local catalog"
    h = hits[0]
    el = ElementSpec(
        id="el_1",
        name=f"{h['vendor']} {h['part_no']}",
        kind="stock_zmf",
        fidelity=h["fidelity"],
        spacing_before_mm=0.0,
        surfaces=h["surfaces"],
        catalogs=h["catalogs"],
    )
    return BenchSpec(
        title="LA1207 Sweep Verification",
        source=SourceSpec(wavelengths_um=[0.532], aperture_value=12.7),
        elements=[el],
        image_plane=ImagePlaneSpec(distance_mm=98.0, auto_focus=True),
    )


def main() -> None:
    client = TestClient(app)
    hdrs = {"X-OpticBench-Token": SESSION_TOKEN}

    print("=== 1. Harness Microkernel: Plugins, Tools, Reversible Mount/Unmount ===")
    st = client.get("/api/harness/status").json()
    print("Harness status:", st)
    assert st["plugins_loaded"] >= 6, f"Expected >=6 plugins (5 core + 1 example external), got {st}"
    assert st["tools_total"] >= 19, f"Expected >=19 tools, got {st}"

    # Verify external example plugin tool works!
    spec = _make_la1207_spec()
    run_ctx = AgentRunContext(spec=spec, services=harness.kernel.services)
    calc_res = harness.kernel.execute_tool(
        "optical_formula_calc",
        {"mode": "axicon_bessel", "wavelength_nm": 532, "base_angle_deg": 2.0, "beam_diameter_mm": 10.0},
        run_ctx,
    )
    print("External plugin tool result:", calc_res)
    assert calc_res["ok"] and calc_res["theoretical_dof_mm"] > 100.0

    # Test Cordis-style reversible unmount -> tool disappears -> remount -> tool returns!
    r_off = client.post("/api/harness/plugins/optical-formulas-example/toggle", headers=hdrs, json={"enabled": False})
    assert r_off.status_code == 200 and not r_off.json()["plugin"]["loaded"]
    assert harness.kernel.get_tool("optical_formula_calc") is None, "Tool must be cleaned up on unmount!"
    r_on = client.post("/api/harness/plugins/optical-formulas-example/toggle", headers=hdrs, json={"enabled": True})
    assert r_on.status_code == 200 and r_on.json()["plugin"]["loaded"]
    assert harness.kernel.get_tool("optical_formula_calc") is not None, "Tool must be restored on remount!"
    print("[PASS] Reversible plugin mount/unmount verified.")

    print("\n=== 2. Open Skills Manager & Trigger Matching ===")
    sk_list = client.get("/api/harness/skills").json()["skills"]
    sk_names = {s["name"] for s in sk_list}
    print("Loaded skills:", sorted(sk_names))
    assert {"bessel-beam-design", "web-lens-sourcing", "tolerance-sweep-analysis"}.issubset(sk_names)

    # Create temporary skill via API, test trigger match, then delete it cleanly
    r_save = client.post(
        "/api/harness/skills",
        headers=hdrs,
        json={
            "name": "test-temp-skill",
            "description": "临时测试技能",
            "triggers": ["测试触发词xyz"],
            "body": "# 临时步骤\n1. 执行检查。",
        },
    )
    assert r_save.status_code == 200
    matched = harness.skill_manager.match_skills("请帮我运行测试触发词xyz")
    assert any(s.name == "test-temp-skill" for s in matched)
    r_del = client.delete("/api/harness/skills/test-temp-skill", headers=hdrs)
    assert r_del.status_code == 200
    print("[PASS] Skills CRUD & trigger matching verified.")

    print("\n=== 3. Append-Only JSONL Session Log via Harness Chat ===")
    chat_res = client.post(
        "/api/ai/chat",
        headers=hdrs,
        json={
            "message": "/bessel-beam-design 查一下本地有哪些轴锥镜",
            "spec": spec.model_dump(mode="json"),
            "session_id": "test-harness-verify",
        },
    )
    assert chat_res.status_code == 200
    cdata = chat_res.json()
    assert "bessel-beam-design" in (cdata.get("active_skills") or [])
    assert cdata.get("tool_trace"), "Offline Harness should still execute real catalog tool"
    events = client.get("/api/harness/sessions/test-harness-verify", headers=hdrs).json()["events"]
    assert any(e["type"] == "skill_loaded" for e in events)
    assert any(e["type"] == "turn_end" for e in events)
    client.delete("/api/harness/sessions/test-harness-verify", headers=hdrs)
    print("[PASS] Harness Skill activation + JSONL Session tracing verified.")

    print("\n=== 4. Web Optical Search & Datasheet Import to CatalogDB ===")
    wres = web_search_optics("Thorlabs AC254-075-A Zemax", max_results=4)
    print(f"Web search provider={wres.get('provider')}, count={wres.get('count')}")
    assert wres["ok"] and wres["count"] >= 1
    # Verify datasheet-based catalog persistence
    imp = import_lens_from_datasheet(
        catalog_db,
        vendor="WEB_TEST_VENDOR",
        part_no="TEST-WEB-AX3",
        lens_type="axicon",
        diameter_mm=25.4,
        material="N-BK7",
        center_thickness_mm=5.0,
        base_angle_deg=3.0,
        source_url="https://example.com/test-web-ax3",
    )
    assert imp["ok"] and imp["item"]["category"] == "axicon"
    found = catalog_db.search(query="TEST-WEB-AX3", limit=1)
    assert found and found[0]["part_no"] == "TEST-WEB-AX3"
    # Clean up synthetic test record from catalog
    with catalog_db._connect() as conn:
        conn.execute("DELETE FROM lenses WHERE vendor = 'WEB_TEST_VENDOR' AND part_no = 'TEST-WEB-AX3'")
        conn.commit()
    print("[PASS] Web optical search & catalog import verified.")

    print("\n=== 5. Automated 1D Parameter Sweep (Zemax Engine & Explicit Error Handling) ===")
    sw_req = SweepRequest(
        spec=spec,
        axis1=SweepAxis(target="element", element_id="el_1", param="pose.ty_deg", start=-1.0, stop=1.0, steps=3),
        metrics=["rms_spot_um", "bfl_mm", "strehl"],
        engine="auto",
    )
    job = sim_service.submit_sweep(sw_req)
    jid = job["job_id"]
    deadline = time.time() + 60.0
    while time.time() < deadline:
        st_job = sim_service.get_job(jid)
        if st_job and st_job["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(0.3)
    st_job = sim_service.get_job(jid)
    assert st_job is not None
    print(
        f"Sweep finished: status={st_job['status']}, engine_used={st_job.get('engine_used')}, "
        f"ok_points={st_job.get('ok_points')}/{st_job.get('total_points')}, notice={st_job.get('notice')}"
    )
    assert st_job["status"] == "done", f"Expected sweep done via LB or Zemax auto-fallback, got: {st_job}"
    rms_vals = st_job["result"]["metrics"]["rms_spot_um"]
    print("RMS spot across ty=[-1, 0, +1] deg:", rms_vals)
    assert all(isinstance(v, (int, float)) and v > 0 for v in rms_vals), f"Invalid RMS values: {rms_vals}"

    # Cleanly release OpticStudio if auto-fallback connected it
    zemax_service.disconnect()
    print("\nALL HARNESS, WEB SEARCH, SKILL/PLUGIN & DUAL-ENGINE SWEEP CHECKS PASSED!")


if __name__ == "__main__":
    main()
