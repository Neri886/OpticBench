"""Embedded FastAPI backend for the unified OpticBench desktop application."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from fastapi import APIRouter, Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ValidationError, ConfigDict, Field, HttpUrl, model_validator
from typing import Annotated, Literal
from starlette.concurrency import run_in_threadpool

from .ai_tools import AgentServices
from .attachments import MAX_BYTES
from .catalog import CATEGORY_LABELS_ZH, CatalogDB, PRIORITY_ZMF_FILES
from .chromatic import CHROMATIC_METRIC_CATALOG, ChromaticService
from .compare import SchemeCompareStore
from .compiler import compile_bench
from .credentials import AiCredentialStore
from .engine import LensBenchMcpWorker, SimulationService
from .errors import ERROR_CATALOG, read_recent_errors, record_error
from .fast_rail import fast_trace_bench
from .harness import OpticBenchHarness
from .harness.channels import BufferedChannel, HeadlessAgentRunner, SSEChannel
from .harness.mcp_client import McpClientManager
from .metrics import (
    CustomMetricRecipe,
    MetricContext,
    export_metric_rules_python,
    get_default_registry,
    get_metric_rule,
    list_metric_rules,
)
from .metrics.custom_store import CustomMetricStore
from .knowledge import KnowledgeEdit, KnowledgeEntry
from .models import (
    AiChatRequest,
    ApprovalDecision,
    AiConfigSaveRequest,
    AiModelsRequest,
    AiTestRequest,
    AnalyzeRequest,
    BenchSpec,
    ChromaticRequest,
    ConvertPackRequest,
    EvaluateMetricsRequest,
    FastRailRequest,
    HarnessToggleRequest,
    PlotDataRequest,
    PlotOptions,
    MemorySaveRequest,
    MemoryUpdateRequest,
    ProjectCreateRequest,
    ProjectUpdateRequest,
    SessionCompactRequest,
    UISettingsRequest,
    WorkspaceSaveRequest,
    RenderPlotRequest,
    SchemeCompareRequest,
    SchemeCustomMetricsRequest,
    SchemeSnapshotSaveRequest,
    SkillSaveRequest,
    SweepRequest,
    WebCatalogImportRequest,
    WebCatalogSearchRequest,
    ZemaxConnectRequest,
    ZemaxCoreRequest,
    ZemaxHuygensRequest,
    ZemaxPopRequest,
    ZemaxSettingUpdateRequest,
)
from .plotting import compute_layout_data, compute_spot_data
from .projects import MAX_BUNDLE_BYTES, ProjectStore
from .reporting import render_project_report_html, render_project_report_markdown
from .settings import AppSettingsStore
from .updater import MAX_UPDATE_ZIP_BYTES, UpdateManager, read_version_metadata, schedule_app_restart
from .literature import ingest_literature_to_kb, search_literature, _normalize_doi, _normalize_arxiv_id
from .web_catalog import download_and_import_lens, web_search_optics
from .zemax_service import ZemaxService, _compute_spec_sha256
from .zmf_parser import parse_zmx_as_system

ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
JOBS_DIR = DATA_DIR / "jobs"
WEB_DIR = ROOT_DIR / "web"

APP_INSTANCE_ID = uuid.uuid4().hex[:12]
SESSION_TOKEN = secrets.token_urlsafe(24)

_LOOPBACK_HOST_RE = re.compile(r"^(?:127\.0\.0\.1|localhost|\[::1\]|testserver)(?::\d+)?$", re.IGNORECASE)
_LOOPBACK_ORIGIN_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?$", re.IGNORECASE)
_SENSITIVE_GET_PREFIXES = (
    "/api/ai/approvals", "/api/harness/mcp", "/api/harness/sessions", "/api/errors/recent", "/api/ai/config",
    "/api/knowledge", "/api/literature", "/api/projects", "/api/settings/ui", "/api/compare/metrics",
    "/api/compare/snapshots", "/api/zemax/pop/", "/api/zemax/huygens-psf/",
)
_MAX_SNAPSHOT_BODY_BYTES = 2 * 1024 * 1024


async def _read_upload_bounded(file: UploadFile, max_bytes: int, label: str = "上传文件") -> bytes:
    buf = bytearray()
    while True:
        chunk = await file.read(65536)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise HTTPException(
                status_code=413,
                detail=f"{label}体积超过上限（{max_bytes // (1024 * 1024)} MB），已安全拒绝。",
            )
    return bytes(buf)


APP_VERSION = read_version_metadata(ROOT_DIR, fallback_version="0.4.0")["version"] or "0.4.0"
app = FastAPI(title="OpticBench Desktop — 统一桌面应用后端", version=APP_VERSION)


def _canonical_origin(scheme: str, host: str) -> tuple[str, str]:
    sch = (scheme or "http").lower()
    raw = (host or "").strip().lower()
    parsed = urlparse(f"{sch}://{raw}")
    hostname = (parsed.hostname or "").lower()
    port = parsed.port
    default_port = 80 if sch == "http" else (443 if sch == "https" else None)
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    netloc = f"{hostname}:{port}" if (port is not None and port != default_port) else hostname
    return sch, netloc


@app.middleware("http")
async def _local_security_middleware(request: Request, call_next):
    host = (request.headers.get("host") or "").strip()
    if host and not _LOOPBACK_HOST_RE.match(host):
        return JSONResponse(status_code=403, content={"detail": "禁止非本机回环 Host 访问。"})

    origin = (request.headers.get("origin") or "").strip()
    if origin:
        if not _LOOPBACK_ORIGIN_RE.match(origin):
            return JSONResponse(status_code=403, content={"detail": "禁止跨站 Origin 访问本地 OpticBench 接口。"})
        parsed_origin = urlparse(origin)
        orig_pair = _canonical_origin(parsed_origin.scheme, parsed_origin.netloc)
        req_pair = _canonical_origin(request.url.scheme, host or request.url.netloc)
        if orig_pair != req_pair:
            return JSONResponse(
                status_code=403,
                content={"detail": "禁止跨端口或非当前实例精确来源访问本地 OpticBench 接口。"},
            )

    path = request.url.path
    method = request.method.upper()
    if path.startswith("/api/") and method != "OPTIONS":
        needs_token = method in ("POST", "PUT", "PATCH", "DELETE") or any(
            path.startswith(pfx) for pfx in _SENSITIVE_GET_PREFIXES
        )
        if needs_token:
            supplied = (request.headers.get("x-opticbench-token") or "").strip()
            if not supplied or not secrets.compare_digest(supplied, SESSION_TOKEN):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "缺少或无效的本地会话令牌（X-OpticBench-Token），请刷新 OpticBench 页面后重试。"},
                )
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    return response


catalog_db = CatalogDB(DATA_DIR / "catalog.sqlite")
credential_store = AiCredentialStore(DATA_DIR / "ai_credentials.dpapi.json")
app_settings = AppSettingsStore(DATA_DIR / "app_settings.json", root_dir=ROOT_DIR)
_initial_zemax_cfg = app_settings.get_zemax_settings()
_initial_lb_cfg = app_settings.resolve_initial_lensbench_exe()
metric_registry = get_default_registry(DATA_DIR)
worker = LensBenchMcpWorker(
    workspace_root=DATA_DIR,
    lb_exe=Path(_initial_lb_cfg["exe_path"]) if _initial_lb_cfg.get("exe_path") else Path(""),
)
sim_service = SimulationService(worker=worker, jobs_root=JOBS_DIR, registry=metric_registry)
chromatic_service = ChromaticService(worker=worker, jobs_root=JOBS_DIR)
zemax_service = ZemaxService(
    sim_service=sim_service,
    jobs_root=JOBS_DIR,
    enabled=_initial_zemax_cfg["enabled"],
    installed=_initial_zemax_cfg["installed"],
    detected_path=_initial_zemax_cfg["detected_path"],
)
sim_service.set_zemax_service(zemax_service)
compare_store = SchemeCompareStore()
project_store = ProjectStore(DATA_DIR / "projects", compare_store=compare_store)
agent_services = AgentServices(
    catalog=catalog_db,
    registry=metric_registry,
    sim_service=sim_service,
    chromatic_service=chromatic_service,
    zemax_service=zemax_service,
    jobs_root=JOBS_DIR,
    compare_store=compare_store,
    project_store=project_store,
)
harness = OpticBenchHarness(services=agent_services, root_dir=ROOT_DIR, data_dir=DATA_DIR)
mcp_manager = McpClientManager(harness.kernel, DATA_DIR)
update_manager = UpdateManager(
    root_dir=ROOT_DIR,
    app_version=APP_VERSION,
    feed_url_getter=app_settings.get_update_feed_url,
)


class LensBenchSettingUpdateRequest(BaseModel):
    exe_path: str | None = None


class LensBenchScanRequest(BaseModel):
    deep_scan: bool = True
    apply_best: bool = True


class UpdateConfigRequest(BaseModel):
    feed_url: str = ""


def _apply_zemax_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    z_status = zemax_service.set_enabled(
        bool(cfg["enabled"]),
        installed=bool(cfg["installed"]),
        detected_path=cfg.get("detected_path"),
    )
    harness.sync_zemax_plugin(bool(cfg["enabled"]), persist=False)
    return {
        "ok": True,
        **cfg,
        "zemax_status": z_status,
        "tools_total": harness.kernel.status().get("tools_total", 0),
    }


@app.on_event("startup")
def _startup() -> None:
    threading.Thread(target=mcp_manager.start, daemon=True).start()
    # Auto-ingest priority local ZMF catalogs if DB is empty
    if catalog_db.stats()["total"] == 0:
        threading.Thread(
            target=lambda: catalog_db.ingest_stockcat_dir(only_files=PRIORITY_ZMF_FILES),
            daemon=True,
        ).start()
    # Warm up persistent LensBench MCP engine in background so first click is instant
    threading.Thread(target=_safe_warmup, daemon=True).start()


def _safe_warmup() -> None:
    try:
        # If lb.exe wasn't found during fast startup probe, run a bounded whole-machine scan once
        lb_cfg = app_settings.get_lensbench_settings()
        if not lb_cfg.get("exists"):
            scanned = app_settings.scan_and_resolve_lensbench(
                deep_scan=True,
                apply_best=True,
                timeout_s=12.0,
                stop_on_first_complete=True,
            )
            if scanned.get("exists") and scanned.get("exe_path"):
                worker.set_executable(scanned["exe_path"])
        worker.warmup()
    except Exception:
        pass


@app.on_event("shutdown")
def _shutdown() -> None:
    mcp_manager.close()
    zemax_service.disconnect()
    worker.close()


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    z_cfg = app_settings.get_zemax_settings()
    lb_cfg = app_settings.get_lensbench_settings()
    lb_tripped, lb_reason = worker.is_breaker_open()
    w_stat = worker.warmup_status()
    engine_ready = worker._proc is not None and worker._proc.poll() is None and not w_stat["warming"]
    return {
        "ok": True,
        "app": "OpticBench",
        "runtime_mode": "desktop",
        "active_project_id": project_store.get_active_project_id(),
        "instance_id": APP_INSTANCE_ID,
        "pid": os.getpid(),
        "engine_ready": engine_ready,
        "engine_warming": w_stat["warming"],
        "engine_warmup_elapsed_s": w_stat["elapsed_s"],
        "lensbench_exe": lb_cfg.get("exe_path") or "",
        "lensbench_exists": bool(lb_cfg.get("exists")),
        "lensbench_complete": bool(lb_cfg.get("complete")),
        "lensbench_source": lb_cfg.get("source") or "default",
        "lensbench_scanning": bool(lb_cfg.get("scanning")),
        "lensbench_breaker_open": lb_tripped,
        "lensbench_breaker_reason": lb_reason,
        "zemax_enabled": zemax_service.enabled,
        "zemax_installed": bool(z_cfg.get("installed")),
        "zemax_detected_path": z_cfg.get("detected_path"),
        "zemax_source": z_cfg.get("source"),
        "zemax_env_override": z_cfg.get("env_override"),
        "zemax_connected": zemax_service.enabled and zemax_service._connected,
        "server_info": worker.server_info,
        "catalog": catalog_db.stats(),
    }


@app.get("/api/settings/ui")
def api_get_ui_settings():
    return app_settings.get_ui_settings()


@app.put("/api/settings/ui")
def api_put_ui_settings(req: UISettingsRequest):
    return app_settings.set_ui_settings(req.model_dump(exclude_unset=True))


def _project_errors():
    try:
        yield
    except KeyError as exc:
        raise HTTPException(404, "未找到项目、附件或记忆") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


projects_api = APIRouter(prefix="/api/projects", dependencies=[Depends(_project_errors)])


@projects_api.get("")
def api_projects():
    return {"projects": project_store.list_projects(), "active_project_id": project_store.get_active_project_id()}


@projects_api.post("")
def api_create_project(req: ProjectCreateRequest):
    return {"ok": True, "project": project_store.create_project(**req.model_dump())}


@projects_api.post("/import")
async def api_import_project(file: UploadFile = File(...), new_name: str | None = None):
    raw = await _read_upload_bounded(file, MAX_BUNDLE_BYTES, "项目包")

    def restore():
        project = project_store.import_project_bundle(raw, new_name=new_name)
        active = project_store.switch_project(project["id"])
        return {"ok": True, "project": project, **api_projects(), "active_project": active}

    return await run_in_threadpool(restore)


def _project_download(content, mime, filename):
    return Response(content, media_type=mime, headers={
        "Content-Disposition": f'attachment; filename="{filename}"; filename*=UTF-8\'\'{quote(filename, safe="")}',
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    })


@projects_api.get("/{project_id}/export")
def api_export_project(project_id: str):
    filename, raw = project_store.export_project_bundle(project_id)
    return _project_download(raw, "application/zip", filename)


@projects_api.get("/{project_id}/report")
def api_project_report(project_id: str, format: str = "html"):
    if format not in ("html", "md"):
        raise ValueError("报告格式须为 html 或 md")
    state = project_store.get_full_project_state(project_id, for_report=True)
    ws = state["workspace"]
    rail = ws.get("last_fast_rail")
    if not rail and ws.get("bench_spec"):
        try:
            rail = fast_trace_bench(BenchSpec.model_validate(ws["bench_spec"]))
        except (ValueError, KeyError, TypeError, ArithmeticError):
            rail = {"status_text": "无法计算，请检查光路处方"}
    render, mime = ((render_project_report_html, "text/html") if format == "html"
                    else (render_project_report_markdown, "text/markdown"))
    return _project_download(render(state, fast_rail=rail), mime, f"{project_id}-report.{format}")


@projects_api.get("/{project_id}")
def api_project_state(project_id: str):
    return project_store.get_full_project_state(project_id)


@projects_api.post("/{project_id}/activate")
def api_activate_project(project_id: str):
    return project_store.switch_project(project_id)


@projects_api.patch("/{project_id}")
def api_rename_project(project_id: str, req: ProjectUpdateRequest):
    name = req.name if req.name is not None else project_store.get_project(project_id)["name"]
    return {"ok": True, "project": project_store.rename_project(project_id, name, req.description)}


@projects_api.delete("/{project_id}")
def api_delete_project(project_id: str):
    active = project_store.delete_project(project_id)
    return {"ok": True, **api_projects(), "active_project": project_store.get_full_project_state(active)}


@projects_api.get("/{project_id}/claims")
def project_claims(project_id: str):
    return project_store.build_claims_index(project_id)


@projects_api.get("/{project_id}/research")
def research_history(project_id: str):
    from .research.report import recent, brief
    return [{"id": s["id"], "phase": s["phase"], "question": s["contract"]["question"],
             "axis": s["contract"]["axis"]["param"], "unit": s["contract"]["unit"],
             "points": [{k: r[k] for k in ("field","wave","value","metric")} for r in s["results"].values()],
             "parent": s["contract"].get("parent_id"), "code":s.get("code"), "probe":s.get("probe"),
             "claim":(s.get("verdict") or {}).get("claim_id"),"published":s.get("published"),
             "job":s.get("job"),"pending":s.get("inflight"),"review_pending":bool(s.get("review_checkpoint")),
             "datasets":[dict(id=k,value=d["value"],variant=d["variant"],field=d["config"]["field"],
                              wave=d["config"]["wave"],count=len(d["planes"])) for k,d in s["datasets"].items()],
             "report": brief(s)} for s in recent(project_store, project_id)]


@projects_api.get("/{project_id}/research/{eid}/plane/{key}/{index}")
def research_plane(project_id: str, eid: str, key: str, index: int):
    from .research import store, library
    try:
        root = store.directory(project_store, project_id, eid)
        return library.preview(root, store.load(root), key, index)
    except (OSError, ValueError, KeyError, IndexError) as exc:
        raise HTTPException(400, "分片不可用或校验失败") from exc


@projects_api.post("/{project_id}/research/{eid}/pause")
def research_pause(project_id: str, eid: str, request_id: str):
    from .research import store, jobs
    try:
        jobs.request_pause(store.directory(project_store, project_id, eid), request_id)
        return {"ok": True}
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@projects_api.post("/{project_id}/research/{eid}/reviewed/{action}")
def research_reviewed(project_id: str, eid: str, action: str, probe: str, claim: str,
                      spec: BenchSpec | None = None, other: str = ""):
    from .research import store, library, broker
    try:
        root = store.directory(project_store, project_id, eid)
        s = store.load(root)
        library.checked(s)
        if s["probe"] != probe or s["verdict"]["claim_id"] != claim:
            raise ValueError("实验已变更")
        if action == "publish":
            return library.publish(project_store, project_id, eid, probe, claim)
        if action == "compare":
            return library.compare(s, store.load(store.directory(project_store, project_id, other)))
        if action == "replay" and s.get("published"):
            with store.exclusive(project_store, project_id, eid):
                return {"points":library.replay(root, s)}
        if action == "candidate" and spec and store.digest(spec.model_dump(mode="json")) == s["baseline"]:
            return dict(spec=broker.variant(spec, s["contract"], s["verdict"]["point"]),
                        axis=s["contract"]["axis"], point=s["verdict"]["point"])
        raise ValueError("画布不匹配、尚未发布或操作无效")
    except (FileNotFoundError, ValueError, KeyError) as exc:
        raise HTTPException(409, str(exc)) from exc


@projects_api.get("/{project_id}/research/{eid}/export")
def export_research(project_id: str, eid: str):
    from .research.report import archive
    from .research.store import directory
    try:
        fp = archive(directory(project_store, project_id, eid))
    except FileNotFoundError as exc:
        raise HTTPException(404, "实验或分片不存在") from exc

    def stream():
        with fp:
            yield from iter(lambda: fp.read(256 * 1024), b"")

    return StreamingResponse(stream(), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="research-{eid}.zip"'})


@projects_api.put("/{project_id}/workspace")
def api_save_workspace(project_id: str, req: WorkspaceSaveRequest):
    workspace = project_store.save_workspace(project_id, req.model_dump(exclude_unset=True))
    return {"ok": True, "workspace": workspace}


@projects_api.post("/{project_id}/session/clear")
def api_clear_project_session(project_id: str):
    project_store.clear_session(project_id)
    return {"ok": True}


@projects_api.post("/{project_id}/session/compact")
def api_compact_project_session(project_id: str, req: SessionCompactRequest = SessionCompactRequest()):
    return {"ok": True, "compaction": project_store.compact_session(project_id, **req.model_dump())}


@projects_api.get("/{project_id}/attachments")
def api_attachments(project_id: str):
    project_store.get_project(project_id)
    return {"attachments": project_store.attachments.list(project_id)}


@projects_api.post("/{project_id}/attachments")
async def api_upload_attachment(project_id: str, file: UploadFile = File(...)):
    with project_store.turn_scope(project_id):
        data = await _read_upload_bounded(file, MAX_BYTES, "附件")
        item = await run_in_threadpool(project_store.attachments.upload, project_id, file.filename, data)
        return {"ok": True, "attachment": item}


@projects_api.get("/{project_id}/attachments/{att_id}/content")
def api_attachment_content(project_id: str, att_id: str):
    project_store.get_project(project_id)
    item, data = project_store.attachments.content(project_id, att_id)
    mode = "inline" if item["kind"] == "image" else "attachment"
    return Response(data, media_type=item["media_type"], headers={
        "Content-Disposition": f"{mode}; filename*=UTF-8''{quote(item['name'])}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store",
    })


@projects_api.delete("/{project_id}/attachments/{att_id}")
def api_delete_attachment(project_id: str, att_id: str):
    project_store.get_project(project_id)
    project_store.attachments.delete(project_id, att_id)
    return {"ok": True}


@projects_api.get("/{project_id}/memories")
def api_memories(project_id: str, q: str = "", category: str | None = None, limit: int = Query(100, ge=1, le=200)):
    return {"memories": project_store.search_memories(project_id, q, limit, category)}


@projects_api.post("/{project_id}/memories")
def api_save_memory(project_id: str, req: MemorySaveRequest):
    return {"ok": True, "memory": project_store.upsert_memory(project_id, **req.model_dump(), source="user")}


@projects_api.patch("/{project_id}/memories/{memory_id}")
def api_update_memory(project_id: str, memory_id: str, req: MemoryUpdateRequest):
    memory = project_store.update_memory(project_id, memory_id, **req.model_dump(exclude_unset=True))
    return {"ok": True, "memory": memory}


@projects_api.delete("/{project_id}/memories/{memory_id}")
def api_delete_memory(project_id: str, memory_id: str):
    if not project_store.delete_memory(project_id, memory_id):
        raise HTTPException(404, "未找到记忆")
    return {"ok": True}


knowledge_api = APIRouter(dependencies=[Depends(_project_errors)])


def _knowledge(request: Request):
    pid = request.path_params.get("project_id")
    return project_store.knowledge(pid) if pid else project_store.global_knowledge


@knowledge_api.get("")
def list_knowledge(q: str = "", tag: list[str] | None = Query(None), category: str | None = None,
                   limit: int = Query(100, ge=1, le=200), kb=Depends(_knowledge)):
    return {"entries": kb.search(q, tags=tag, category=category, limit=limit), "tags": kb.tags()}


@knowledge_api.get("/tags")
def knowledge_tags(kb=Depends(_knowledge)):
    return {"tags": kb.tags()}


@knowledge_api.post("")
def add_knowledge(req: KnowledgeEntry, kb=Depends(_knowledge)):
    return {"ok": True, "entry": kb.upsert(**req.model_dump())}


class LiteratureSearchRequest(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=512)
    sources: list[Literal["openalex", "arxiv", "europepmc"]] | None = Field(None, max_length=3)
    year_from: int | None = Field(None, ge=1, le=2100)
    max_results: int = Field(8, ge=1, le=15)


_LitLabel = Annotated[str, Field(max_length=512)]


class LiteraturePaperInput(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)
    title: str = Field("", max_length=2048)
    doi: str | None = Field(None, max_length=180)
    arxiv_id: _LitLabel | None = None
    authors: list[_LitLabel] = Field(default_factory=list, max_length=64)
    keywords: list[_LitLabel] = Field(default_factory=list, max_length=64)
    year: int | None = Field(None, ge=1, le=2100)
    citation_count: int = Field(0, ge=0, le=10**12)
    abstract: str = Field("", max_length=20000)
    venue: _LitLabel = ""
    source: _LitLabel = ""
    pmid: _LitLabel | None = None
    pmcid: _LitLabel | None = None
    open_access: bool = False
    pdf_url: HttpUrl | None = None
    landing_url: HttpUrl | None = None

    @model_validator(mode="after")
    def identity(self):
        for name, normalize in (("doi", _normalize_doi), ("arxiv_id", _normalize_arxiv_id)):
            value = getattr(self, name)
            if value is not None:
                canonical = normalize(value)
                if not canonical or len(canonical) > 150:
                    raise ValueError(f"Invalid {name}")
                setattr(self, name, canonical)
        for url in (self.pdf_url, self.landing_url):
            if url and (url.username or url.password):
                raise ValueError("URL credentials not supported")
        if not (self.title or self.doi or self.arxiv_id):
            raise ValueError("Missing paper identity")
        return self


class LiteratureImportRequest(BaseModel):
    model_config = ConfigDict(strict=True, str_strip_whitespace=True)
    identifier: str = Field("", max_length=2083)
    paper: LiteraturePaperInput | None = None
    notes: str = Field("", max_length=20000)
    tags: list[_LitLabel] | None = Field(None, max_length=50)
    fetch_full_text: bool = True

    @model_validator(mode="after")
    def identity(self):
        if self.identifier:
            doi = _normalize_doi(self.identifier)
            aid = _normalize_arxiv_id(self.identifier)
            if not doi and not aid:
                url = HttpUrl(self.identifier)
                if url.username or url.password:
                    raise ValueError("URL credentials not supported")
            if self.paper and ((doi and self.paper.doi and doi != self.paper.doi)
                               or (aid and self.paper.arxiv_id and aid != self.paper.arxiv_id)):
                raise ValueError("Conflicting paper identifiers")
        elif not self.paper:
            raise ValueError("Missing paper or identifier")
        return self


@app.post("/api/literature/search")
async def api_search_literature(req: LiteratureSearchRequest):
    res = await asyncio.to_thread(
        search_literature,
        req.query,
        sources=req.sources,
        year_from=req.year_from,
        max_results=req.max_results,
    )
    return res


@knowledge_api.post("/import")
async def import_knowledge(file: UploadFile = File(...), kb=Depends(_knowledge)):
    raw = await _read_upload_bounded(file, 15 * 1024 * 1024, "文献文件")
    return {"ok": True, "entry": await asyncio.to_thread(kb.import_file, file.filename or "", raw)}


@knowledge_api.post("/import-literature")
async def import_literature_entry(req: LiteratureImportRequest, kb=Depends(_knowledge)):
    return await asyncio.to_thread(
        ingest_literature_to_kb,
        kb,
        req.identifier,
        paper=req.paper.model_dump(mode="json") if req.paper else None,
        notes=req.notes,
        extra_tags=req.tags,
        fetch_full_text=req.fetch_full_text,
    )


@knowledge_api.get("/{entry_id}")
def get_knowledge(entry_id: str, kb=Depends(_knowledge)):
    return {"entry": kb.get(entry_id)}


@knowledge_api.patch("/{entry_id}")
def edit_knowledge(entry_id: str, req: KnowledgeEdit, kb=Depends(_knowledge)):
    return {"ok": True, "entry": kb.update(entry_id, **req.model_dump(exclude_unset=True))}


@knowledge_api.delete("/{entry_id}")
def delete_knowledge(entry_id: str, kb=Depends(_knowledge)):
    if not kb.delete(entry_id):
        raise HTTPException(404, "未找到条目")
    return {"ok": True}


app.include_router(knowledge_api, prefix="/api/knowledge/global")
projects_api.include_router(knowledge_api, prefix="/{project_id}/knowledge")
app.include_router(projects_api)


@app.get("/api/settings/lensbench")
def api_get_lensbench_settings() -> dict[str, Any]:
    """Strictly read-only LensBench executable configuration and status."""
    cfg = app_settings.get_lensbench_settings()
    lb_tripped, lb_reason = worker.is_breaker_open()
    w_stat = worker.warmup_status()
    return {
        "ok": True,
        **cfg,
        "engine_ready": worker._proc is not None and worker._proc.poll() is None and not w_stat["warming"],
        "engine_warming": w_stat["warming"],
        "engine_warmup_elapsed_s": w_stat["elapsed_s"],
        "breaker_open": lb_tripped,
        "breaker_reason": lb_reason,
        "server_info": worker.server_info,
    }


@app.post("/api/settings/lensbench/scan")
def api_scan_lensbench(req: LensBenchScanRequest | None = None) -> dict[str, Any]:
    """Scan local fixed drives to auto-discover `lb.exe` and hot-switch connection (requires POST + token)."""
    deep = True if req is None else bool(req.deep_scan)
    apply_best = True if req is None else bool(req.apply_best)
    cfg = app_settings.scan_and_resolve_lensbench(
        deep_scan=deep,
        apply_best=apply_best,
        timeout_s=20.0 if deep else 4.0,
        stop_on_first_complete=False,
    )
    if apply_best and cfg.get("exists") and cfg.get("exe_path"):
        worker.set_executable(cfg["exe_path"])
        threading.Thread(target=_safe_warmup, daemon=True).start()
    return {"ok": True, **cfg}


@app.post("/api/settings/lensbench")
def api_update_lensbench_settings(req: LensBenchSettingUpdateRequest) -> dict[str, Any]:
    """Manually set or clear `lb.exe` path and hot-switch worker (requires POST + token)."""
    cfg = app_settings.set_lensbench_exe(req.exe_path)
    if not cfg.get("exists") and not req.exe_path:
        cfg = app_settings.resolve_initial_lensbench_exe()
    worker.set_executable(cfg.get("exe_path") or "")
    if cfg.get("exists") and cfg.get("exe_path"):
        threading.Thread(target=_safe_warmup, daemon=True).start()
    return {"ok": True, **cfg}


@app.get("/api/settings/zemax")
def api_get_zemax_settings() -> dict[str, Any]:
    """Strictly read-only Zemax integration status (never mutates runtime state)."""
    cfg = app_settings.get_zemax_settings()
    return {
        "ok": True,
        **cfg,
        "zemax_status": zemax_service.status(),
        "tools_total": harness.kernel.status().get("tools_total", 0),
    }


@app.post("/api/settings/zemax/refresh")
def api_refresh_zemax_settings() -> dict[str, Any]:
    """Re-detect local Zemax installation and sync runtime state (requires POST + session token)."""
    cfg = app_settings.refresh_detection()
    return _apply_zemax_settings(cfg)


@app.post("/api/settings/zemax")
def api_update_zemax_settings(req: ZemaxSettingUpdateRequest) -> dict[str, Any]:
    if req.refresh_detect:
        app_settings.refresh_detection()
    cfg = app_settings.set_zemax_enabled(req.enabled)
    return _apply_zemax_settings(cfg)


@app.get("/api/system/update/status")
def api_system_update_status() -> dict[str, Any]:
    """Read-only local version info and cached update check summary."""
    return update_manager.get_status()


@app.post("/api/system/update/config")
def api_system_update_config(req: UpdateConfigRequest) -> dict[str, Any]:
    """Save or clear optional static read-only update feed URL (`latest.json`)."""
    try:
        saved = app_settings.set_update_feed_url(req.feed_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True, "feed_url": saved, **update_manager.get_status()}


@app.post("/api/system/update/check")
def api_system_update_check() -> dict[str, Any]:
    """Check configured static feed or Git origin for updates (requires POST + local session token)."""
    return update_manager.check_for_updates()


@app.post("/api/system/update/apply")
def api_system_update_apply(install_deps: bool = True) -> dict[str, Any]:
    """Apply update via read-only static feed ZIP or Git fast-forward (requires POST + local session token)."""
    return update_manager.apply_update(install_deps=install_deps)


@app.post("/api/system/update/upload")
async def api_system_update_upload(
    file: UploadFile = File(...),
    install_deps: bool = Query(default=True),
) -> dict[str, Any]:
    """Apply an offline `.zip` update package directly without Git or network (requires POST + token)."""
    raw = await _read_upload_bounded(file, MAX_UPDATE_ZIP_BYTES, label="更新压缩包")
    res = update_manager.apply_zip_package(
        raw,
        filename=file.filename or "update.zip",
        install_deps=install_deps,
    )
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail=res.get("error") or "应用离线更新包失败")
    return res


@app.post("/api/system/restart")
def api_system_restart() -> dict[str, Any]:
    """Schedule a clean detached restart so updated Python code takes effect (requires POST + token)."""
    def _cleanup() -> None:
        try:
            zemax_service.disconnect()
        except Exception:
            pass
        try:
            worker.close()
        except Exception:
            pass
    return schedule_app_restart(ROOT_DIR, cleanup_fn=_cleanup)


@app.post("/api/engine/warmup")
def api_warmup() -> dict[str, Any]:
    try:
        return worker.warmup()
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/catalog/stats")
def api_catalog_stats() -> dict[str, Any]:
    return catalog_db.stats()


@app.get("/api/catalog/search")
def api_catalog_search(
    category: str | None = Query(default=None),
    vendor: str | None = Query(default=None),
    efl: float | None = Query(default=None),
    efl_tol_pct: float = Query(default=20.0),
    dia: float | None = Query(default=None),
    dia_tol_mm: float = Query(default=3.0),
    glass: str | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    items = catalog_db.search(
        category=category,
        vendor=vendor,
        target_efl_mm=efl,
        efl_tol_pct=efl_tol_pct,
        target_dia_mm=dia,
        dia_tol_mm=dia_tol_mm,
        glass=glass,
        query=q,
        limit=limit,
    )
    return {"items": items, "categories": CATEGORY_LABELS_ZH}


@app.post("/api/catalog/upload-zmx")
async def api_upload_zmx(file: UploadFile = File(...)) -> dict[str, Any]:
    import hashlib
    raw = await _read_upload_bounded(file, 10 * 1024 * 1024, "ZMX 文件")
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")
    fname = file.filename or "custom.zmx"
    sha = hashlib.sha256(raw).hexdigest()
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        zmx_text = raw.decode("utf-16", errors="replace")
    else:
        try:
            zmx_text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            zmx_text = raw.decode("latin1", errors="replace")

    try:
        item = catalog_db.ingest_zmx_bytes(fname, raw, vendor="USER_CUSTOM")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"解析 .zmx 失败: {exc}")

    system_info = None
    try:
        system_info = parse_zmx_as_system(zmx_text, filename=fname, source_sha256=sha)
    except Exception:
        system_info = None

    return {"ok": True, "item": item, "system": system_info}


@app.post("/api/catalog/import-all-local-zmf")
def api_import_all_zmf() -> dict[str, Any]:
    summary = catalog_db.ingest_stockcat_dir(only_files=None)
    return {"ok": True, "summary": summary, "stats": catalog_db.stats()}


@app.post("/api/catalog/upload-zmf")
async def api_upload_catalog_zmf(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await _read_upload_bounded(file, 48 * 1024 * 1024, "ZMX/ZMF/ZIP 镜头库")
    if not raw:
        raise HTTPException(status_code=400, detail="上传文件为空")
    fname = file.filename or "vendor.zmf"
    try:
        res = await run_in_threadpool(catalog_db.ingest_catalog_upload, fname, raw, DATA_DIR / "uploaded_catalogs")
        return {"ok": True, **res}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"镜头库导入失败: {exc}")


@app.post("/api/compile")
def api_compile(spec: BenchSpec) -> dict[str, Any]:
    try:
        c = compile_bench(spec)
        return {
            "ok": True,
            "spec_sha256": c.spec_sha256,
            "lens_text": c.lens_text,
            "element_surface_map": c.element_surface_map,
            "chamber_surfaces": c.chamber_surfaces,
            "image_surface": c.image_surface,
            "has_coordbreak": c.has_coordbreak,
            "warnings": c.warnings,
        }
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@app.post("/api/fast-rail/trace")
def api_fast_rail_trace(req: FastRailRequest) -> dict[str, Any]:
    try:
        return fast_trace_bench(req.spec, num_rays=req.num_rays, wave_index=req.wave_index, field_index=req.field_index)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/compare/metrics")
def api_list_compare_metrics(id_a: str | None = None, id_b: str | None = None) -> dict[str, Any]:
    return compare_store.metric_catalog(id_a, id_b)


@app.get("/api/compare/snapshots")
def api_list_scheme_snapshots() -> dict[str, Any]:
    return {
        "snapshots": compare_store.list_snapshots(),
        "catalog": compare_store.metric_catalog(),
    }


@app.post("/api/compare/snapshots")
async def api_save_scheme_snapshot(request: Request) -> dict[str, Any]:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > _MAX_SNAPSHOT_BODY_BYTES:
            raise HTTPException(status_code=413, detail="方案快照请求体超过上限（2 MB）。")
        body.extend(chunk)
    try:
        req = SchemeSnapshotSaveRequest.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_input=False, include_context=False)) from exc
    return await run_in_threadpool(_save_scheme_snapshot, req)


def _save_scheme_snapshot(req: SchemeSnapshotSaveRequest) -> dict[str, Any]:
    spec_sha = _compute_spec_sha256(req.spec)
    analysis_ok = (
        req.analysis
        if isinstance(req.analysis, dict)
        and (not req.analysis.get("spec_sha256") or req.analysis.get("spec_sha256") == spec_sha)
        else None
    )
    zcore_ok = (
        req.zemax_core
        if isinstance(req.zemax_core, dict)
        and (not req.zemax_core.get("spec_sha256") or req.zemax_core.get("spec_sha256") == spec_sha)
        else None
    )
    try:
        snapshot = compare_store.save_snapshot(
            req.name, req.spec, notes=req.notes,
            fast_rail=req.fast_rail if (req.fast_rail or {}).get("spec_sha256") == spec_sha else fast_trace_bench(req.spec),
            huygens=req.huygens if (req.huygens or {}).get("spec_sha256") == spec_sha else None,
            pop=req.pop if (req.pop or {}).get("spec_sha256") == spec_sha else None,
            analysis=analysis_ok,
            zemax_core=zcore_ok,
            custom_metrics=req.custom_metrics,
        )
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "snapshot": snapshot,
        "snapshots": compare_store.list_snapshots(),
        "catalog": compare_store.metric_catalog(),
    }


@app.patch("/api/compare/snapshots/{snap_id}/metrics")
def api_update_scheme_custom_metrics(snap_id: str, req: SchemeCustomMetricsRequest) -> dict[str, Any]:
    try:
        snapshot = compare_store.set_custom_metrics(
            snap_id,
            req.custom_metrics,
            replace=req.replace,
            remove_keys=req.remove_keys,
            default_source=req.source or "user",
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"未找到方案快照：{exc.args[0]}") from exc
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "snapshot": snapshot,
        "snapshots": compare_store.list_snapshots(),
        "catalog": compare_store.metric_catalog(),
    }


@app.get("/api/compare/snapshots/{snap_id}")
def api_get_scheme_snapshot(snap_id: str) -> dict[str, Any]:
    snap = compare_store.get_snapshot(snap_id)
    if snap is None:
        raise HTTPException(status_code=404, detail=f"未找到方案快照：{snap_id}")
    return {"ok": True, "snapshot": snap}


@app.delete("/api/compare/snapshots/{snap_id}")
def api_delete_scheme_snapshot(snap_id: str) -> dict[str, Any]:
    if not compare_store.delete_snapshot(snap_id):
        raise HTTPException(status_code=404, detail=f"未找到方案快照：{snap_id}")
    return {"ok": True, "snapshots": compare_store.list_snapshots(), "catalog": compare_store.metric_catalog()}


@app.post("/api/compare/run")
def api_run_scheme_comparison(req: SchemeCompareRequest) -> dict[str, Any]:
    try:
        return compare_store.compare_snapshots(req.id_a, req.id_b, metrics=req.metrics)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"未找到方案快照：{exc.args[0]}") from exc


@app.post("/api/analyze")
def api_analyze(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        if "spec" in payload:
            req = AnalyzeRequest(**payload)
            return sim_service.analyze_single(req.spec, include_plots=True, options=req.options)
        spec = BenchSpec(**payload)
        return sim_service.analyze_single(spec, include_plots=True, options=PlotOptions())
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/render-plot")
def api_render_plot(req: RenderPlotRequest) -> dict[str, Any]:
    try:
        return sim_service.render_single_plot(req.spec, req.kind, req.options)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/plot-data/layout")
def api_plot_data_layout(req: PlotDataRequest) -> dict[str, Any]:
    try:
        return compute_layout_data(req.spec, worker, JOBS_DIR, req.options)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/plot-data/spot")
def api_plot_data_spot(req: PlotDataRequest) -> dict[str, Any]:
    try:
        if req.options.spot_mode == "psf":
            mode = "psf"
        elif req.options.spot_mode in ("density", "spot_density"):
            mode = "density"
        else:
            mode = "scatter"
        return compute_spot_data(
            req.spec,
            worker,
            JOBS_DIR,
            req.options,
            mode=mode,
            field_index=req.options.field_index,
            box_um=req.options.spot_box_um,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/metrics/packs")
def api_list_metric_packs() -> dict[str, Any]:
    return {"packs": [p.model_dump() for p in metric_registry.list_packs()]}


@app.get("/api/metrics/rules")
def api_get_metric_rules(
    metric_id: str | None = Query(None),
    pack_id: str | None = Query(None),
) -> dict[str, Any]:
    if metric_id:
        rule = get_metric_rule(metric_registry, metric_id)
        if rule is None:
            raise HTTPException(status_code=404, detail=f"未找到指标计算规则: {metric_id}")
        return {"ok": True, "rule": rule}
    rules = list_metric_rules(metric_registry, pack_id=pack_id)
    return {"ok": True, "count": len(rules), "rules": rules}


@app.get("/api/metrics/rules/export")
def api_export_metric_rules(
    metric_id: str | None = Query(None),
    pack_id: str | None = Query(None),
) -> PlainTextResponse:
    mids = [metric_id] if metric_id else None
    code = export_metric_rules_python(metric_registry, pack_id=pack_id, metric_ids=mids)
    fname = f"metric_rule_{metric_id}.py" if metric_id else (f"metric_rules_{pack_id}.py" if pack_id else "opticbench_metric_rules.py")
    return PlainTextResponse(
        content=code,
        media_type="text/x-python; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.post("/api/metrics/evaluate")
def api_evaluate_metrics(req: EvaluateMetricsRequest) -> dict[str, Any]:
    try:
        compiled = compile_bench(req.spec)
        job_dir = JOBS_DIR / f"met-{uuid.uuid4().hex[:8]}"
        ctx = MetricContext(
            spec=req.spec,
            compiled=compiled,
            worker=worker,
            job_dir=job_dir,
            field_index=req.field_index,
            mtf_freq_lpmm=req.mtf_freq_lpmm,
            enable_wave_layer=req.enable_wave_layer,
            wave_z_planes=req.wave_z_planes,
        )
        res = metric_registry.evaluate(ctx, metric_ids=req.metric_ids, pack_ids=req.pack_ids)
        return {
            "spec_sha256": compiled.spec_sha256,
            "results": [r.model_dump() for r in res],
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/metrics/custom")
def api_add_custom_metric(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        recipe = CustomMetricRecipe(**payload["recipe"])
        spec = BenchSpec(**payload["spec"])
        save = bool(payload.get("save", True))
        compiled = compile_bench(spec)
        ctx = MetricContext(
            spec=spec,
            compiled=compiled,
            worker=worker,
            job_dir=JOBS_DIR / f"ctrial-{uuid.uuid4().hex[:8]}",
            enable_wave_layer=True,
        )
        return metric_registry.trial_and_save_custom_recipe(recipe, ctx, save=save)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/metrics/custom/{metric_id}")
def api_delete_custom_metric(metric_id: str) -> dict[str, Any]:
    remaining = metric_registry.store.delete_custom_recipe(metric_id)
    return {"ok": True, "remaining": [r.model_dump() for r in remaining]}


@app.post("/api/metrics/packs/convert")
def api_convert_custom_to_pack(req: ConvertPackRequest) -> dict[str, Any]:
    """One-click convert user/AI custom metric recipes into a shareable .obpack.json & open-source .py plugin!"""
    try:
        all_custom = metric_registry.store.load_custom_recipes()
        if req.recipe_ids:
            chosen = [r for r in all_custom if r.id in set(req.recipe_ids)]
        else:
            chosen = all_custom
        pack_obj = CustomMetricStore.build_obpack_json(
            pack_id=req.pack_id,
            pack_name=req.pack_name,
            description=req.description,
            author=req.author,
            recipes=chosen,
        )
        if req.install_locally:
            known = set(metric_registry.all_metric_specs().keys())
            metric_registry.store.import_pack_json(pack_obj, known)
        py_code = CustomMetricStore.generate_python_plugin_code(pack_obj)
        return {
            "ok": True,
            "pack_json": pack_obj,
            "python_plugin_code": py_code,
            "installed_locally": req.install_locally,
        }
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/metrics/packs/import")
async def api_import_metric_pack(file: UploadFile = File(...)) -> dict[str, Any]:
    raw = await _read_upload_bounded(file, 2 * 1024 * 1024, "专项指标包")
    try:
        data = json.loads(raw.decode("utf-8-sig"))
        known = set(metric_registry.all_metric_specs().keys())
        installed = metric_registry.store.import_pack_json(data, known)
        return {"ok": True, "pack": installed}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"导入专项包失败: {exc}")


@app.post("/api/compare-chamber")
def api_compare_chamber(spec: BenchSpec) -> dict[str, Any]:
    try:
        return sim_service.compare_air_vs_chamber(spec)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/chromatic/metrics")
def api_chromatic_metrics() -> dict[str, Any]:
    return {"metrics": CHROMATIC_METRIC_CATALOG}


@app.post("/api/chromatic")
def api_start_chromatic(req: ChromaticRequest) -> dict[str, Any]:
    try:
        return chromatic_service.submit(req)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/chromatic/{job_id}")
def api_get_chromatic(job_id: str) -> dict[str, Any]:
    try:
        return chromatic_service.get(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/chromatic/{job_id}/cancel")
def api_cancel_chromatic(job_id: str) -> dict[str, Any]:
    try:
        return chromatic_service.cancel(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.post("/api/export-zmx")
def api_export_zmx(spec: BenchSpec) -> PlainTextResponse:
    try:
        zmx_text = sim_service.export_zmx(spec)
        return PlainTextResponse(
            content=zmx_text,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="opticbench_export.zmx"'},
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/sweeps")
def api_submit_sweep(req: SweepRequest) -> dict[str, Any]:
    try:
        return sim_service.submit_sweep(req)
    except Exception as exc:
        err = record_error("OB-SWEEP-101", str(exc), exc=exc)
        raise HTTPException(status_code=422, detail=err["display"])


@app.get("/api/sweeps/{job_id}")
def api_get_sweep(job_id: str) -> dict[str, Any]:
    job = sim_service.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="未找到该扫描任务")
    return job


@app.post("/api/sweeps/{job_id}/cancel")
def api_cancel_sweep(job_id: str) -> dict[str, Any]:
    job = sim_service.cancel_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="未找到该扫描任务")
    return job


@app.get("/api/ai/tools")
def api_ai_tools() -> dict[str, Any]:
    return {"tools": harness.kernel.list_tools_meta(), "harness": harness.status()}


@app.get("/api/ai/config")
def api_ai_config_get() -> dict[str, Any]:
    return credential_store.get_public_config()


@app.post("/api/ai/config")
def api_ai_config_save(req: AiConfigSaveRequest) -> dict[str, Any]:
    return credential_store.save_config(
        api_base=req.api_base,
        model=req.model,
        api_key=req.api_key,
        keep_existing_key=req.keep_existing_key,
        model_context_window=req.model_context_window,
        reasoning_effort=req.reasoning_effort,
    )


@app.delete("/api/ai/config")
def api_ai_config_clear() -> dict[str, Any]:
    return credential_store.clear()


@app.post("/api/ai/models")
async def api_ai_models(req: AiModelsRequest) -> dict[str, Any]:
    eff_base, eff_key, _ = credential_store.resolve_runtime_credentials(req.api_base, req.api_key, None)
    return await run_in_threadpool(harness.list_models, eff_base, eff_key)


@app.post("/api/ai/test")
def api_ai_test(req: AiTestRequest) -> dict[str, Any]:
    eff_base, eff_key, eff_model = credential_store.resolve_runtime_credentials(
        req.api_base, req.api_key, req.model
    )
    return harness.test_connection(eff_base, eff_key, eff_model, req.reasoning_effort)


@app.get("/api/ai/approvals/pending")
def pending_approvals():
    return harness.loop.kernel.approval_manager.pending()


@app.post("/api/ai/approval/{approval_id}")
def resolve_approval(approval_id: str, req: ApprovalDecision):
    try:
        record = harness.loop.kernel.approval_manager.resolve(approval_id, req.decision, req.reason)
    except KeyError:
        raise HTTPException(status_code=404, detail="审批不存在或已结束")
    return {"ok": True, "approval": record}


def _run_chat(channel, req):
    runner = HeadlessAgentRunner(harness, credentials=credential_store, settings=app_settings)
    return runner.run(channel, **req.model_dump())


@app.post("/api/ai/chat")
def api_ai_chat(req: AiChatRequest) -> dict[str, Any]:
    try:
        return _run_chat(BufferedChannel(), req)
    except Exception as exc:
        err = record_error("OB-AI-500", f"{type(exc).__name__}: {exc}", exc=exc)
        raise HTTPException(status_code=400, detail=err["display"])


@app.post("/api/ai/chat/stream")
def stream_ai_chat(req: AiChatRequest):
    channel = SSEChannel()

    def run():
        try:
            _run_chat(channel, req)
        except Exception as exc:
            record_error("OB-AI-500", f"{type(exc).__name__}: {exc}", exc=exc)

    async def events():
        threading.Thread(target=run, daemon=True, name="opticbench-chat").start()
        frames = channel.iter_sse()
        try:
            while (frame := await asyncio.to_thread(next, frames, None)) is not None:
                yield frame
        finally:
            channel.close()

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/ai/chat/status/{run_id}")
def api_ai_chat_status(run_id: str, request: Request) -> dict[str, Any]:
    status = harness.get_chat_run_status(run_id)
    if not secrets.compare_digest(request.headers.get("x-opticbench-token", ""), SESSION_TOKEN):
        status.pop("pending_approval", None)
    return status


@app.post("/api/ai/chat/cancel/{run_id}")
def api_ai_chat_cancel(run_id: str) -> dict[str, Any]:
    return harness.cancel_chat_run(run_id)


@app.get("/api/errors/recent")
def api_recent_errors(limit: int = Query(20, ge=1, le=100)) -> dict[str, Any]:
    return {"catalog": ERROR_CATALOG, "errors": read_recent_errors(limit=limit)}


# ---------- Open Harness (Plugins / Skills / Sessions) API ----------
def _mcp_errors():
    try:
        yield
    except KeyError as exc:
        raise HTTPException(404, "未找到 MCP 服务") from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


mcp_api = APIRouter(prefix="/api/harness/mcp", dependencies=[Depends(_mcp_errors)])


@mcp_api.get("")
def api_mcp_servers():
    return {"servers": mcp_manager.list_servers(), "load_error": mcp_manager.load_error}


@mcp_api.post("")
def api_mcp_save(config: dict):
    return {"ok": True, "server": mcp_manager.upsert(config)}


@mcp_api.patch("/{server_id}")
def api_mcp_patch(server_id: str, config: dict):
    return {"ok": True, "server": mcp_manager.patch(server_id, config)}


@mcp_api.post("/{server_id}/reconnect")
def api_mcp_reconnect(server_id: str):
    return {"ok": True, "server": mcp_manager.reconnect(server_id)}


@mcp_api.delete("/{server_id}")
def api_mcp_delete(server_id: str):
    mcp_manager.delete(server_id)
    return {"ok": True}


app.include_router(mcp_api)


@app.get("/api/harness/status")
def api_harness_status() -> dict[str, Any]:
    return harness.status()


@app.get("/api/harness/plugins")
def api_harness_plugins() -> dict[str, Any]:
    return {
        "plugins": harness.kernel.list_plugins(),
        "tools": harness.kernel.list_tools_meta(),
        "plugins_dir": str(harness.plugin_loader.plugins_dir),
    }


@app.post("/api/harness/plugins/reload")
def api_harness_plugins_reload() -> dict[str, Any]:
    plugins = harness.reload_plugins()
    return {
        "ok": True,
        "plugins": plugins,
        "tools": harness.kernel.list_tools_meta(),
    }


@app.post("/api/harness/plugins/{plugin_id}/toggle")
def api_harness_plugin_toggle(plugin_id: str, req: HarnessToggleRequest) -> dict[str, Any]:
    try:
        if plugin_id.startswith("mcp:"):
            raise HTTPException(400, "请在 MCP 服务中管理该插件")
        if plugin_id == "zemax-zosapi-plugin":
            cfg = app_settings.set_zemax_enabled(req.enabled)
            _apply_zemax_settings(cfg)
            meta = next(
                (p for p in harness.kernel.list_plugins() if p["id"] == plugin_id),
                {"id": plugin_id, "enabled": cfg["enabled"]},
            )
            return {
                "ok": True,
                "plugin": meta,
                "tools": harness.kernel.list_tools_meta(),
                "zemax_enabled": cfg["enabled"],
            }
        meta = harness.toggle_plugin(plugin_id, req.enabled)
        return {"ok": True, "plugin": meta, "tools": harness.kernel.list_tools_meta()}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.get("/api/harness/skills")
def api_harness_skills() -> dict[str, Any]:
    return {
        "skills": harness.skill_manager.list_skills(),
        "skills_dir": str(harness.skill_manager.skills_dir),
    }


@app.post("/api/harness/skills/reload")
def api_harness_skills_reload() -> dict[str, Any]:
    return {"ok": True, "skills": harness.skill_manager.reload()}


@app.get("/api/harness/skills/{name}")
def api_harness_skill_detail(name: str) -> dict[str, Any]:
    sk = harness.skill_manager.get_skill(name)
    if sk is None:
        raise HTTPException(status_code=404, detail=f"未找到 Skill: {name}")
    return sk.to_detail()


@app.post("/api/harness/skills")
def api_harness_skill_save(req: SkillSaveRequest) -> dict[str, Any]:
    try:
        detail = harness.skill_manager.create_or_update_skill(
            name=req.name,
            description=req.description,
            body=req.body,
            triggers=req.triggers,
            tools=req.tools,
        )
        return {"ok": True, "skill": detail}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/harness/skills/{name}/toggle")
def api_harness_skill_toggle(name: str, req: HarnessToggleRequest) -> dict[str, Any]:
    try:
        return {"ok": True, "skill": harness.skill_manager.toggle_skill(name, req.enabled)}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@app.delete("/api/harness/skills/{name}")
def api_harness_skill_delete(name: str) -> dict[str, Any]:
    ok = harness.skill_manager.delete_skill(name)
    if not ok:
        raise HTTPException(status_code=404, detail=f"未找到可删除的本地 Skill: {name}")
    return {"ok": True}


@app.get("/api/harness/sessions")
def api_harness_sessions(limit: int = Query(30, ge=1, le=100)) -> dict[str, Any]:
    return {"sessions": harness.session_store.list_sessions(limit=limit)}


@app.get("/api/harness/sessions/{session_id}")
def api_harness_session_detail(session_id: str) -> dict[str, Any]:
    return {"session_id": session_id, "events": harness.session_store.read_session(session_id)}


@app.delete("/api/harness/sessions/{session_id}")
def api_harness_session_delete(session_id: str) -> dict[str, Any]:
    return {"ok": harness.session_store.delete_session(session_id)}


# ---------- Online Web Optical Search & Model Import API ----------
@app.post("/api/catalog/web/search")
def api_catalog_web_search(req: WebCatalogSearchRequest) -> dict[str, Any]:
    return web_search_optics(req.query, max_results=req.max_results, optics_bias=req.optics_bias)


@app.post("/api/catalog/web/import")
def api_catalog_web_import(req: WebCatalogImportRequest) -> dict[str, Any]:
    try:
        return download_and_import_lens(
            catalog_db,
            req.url,
            vendor=req.vendor,
            part_no=req.part_no,
            staging_dir=DATA_DIR / "web_downloads",
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/presets")
def api_presets() -> dict[str, Any]:
    """Ready-to-click lab presets (including Light-Sheet Dish+Water preset!)."""
    # Find real stock lenses from catalog for presets
    la1207 = catalog_db.search(category="plano_convex", target_efl_mm=100, target_dia_mm=12.7, vendor="THORLABS", limit=1)
    pc50 = catalog_db.search(category="plano_convex", target_efl_mm=50, target_dia_mm=25.4, vendor="THORLABS", limit=1)
    ac150 = catalog_db.search(category="achromat", target_efl_mm=150, target_dia_mm=25.4, vendor="THORLABS", limit=1)

    def _to_el(hit_list: list[dict[str, Any]], eid: str, spacing: float, fallback_f: float, fallback_d: float) -> dict[str, Any]:
        if hit_list:
            h = hit_list[0]
            return {
                "id": eid,
                "name": f"{h['vendor']} {h['part_no']} (f={h['efl_mm']}mm, Ø{h['diameter_mm']}mm)",
                "kind": "stock_zmf",
                "fidelity": h["fidelity"],
                "catalog_ref": {
                    "vendor": h["vendor"],
                    "part_no": h["part_no"],
                    "source_file": h["source_file"],
                    "source_sha256": h["source_sha256"],
                    "ref_wavelength_um": h["ref_wavelength_um"],
                    "catalog_efl_mm": h["efl_mm"],
                    "catalog_bfl_mm": h["bfl_mm"],
                },
                "spacing_before_mm": spacing,
                "flipped": False,
                "is_stop": False,
                "pose": {"dx_mm": 0, "dy_mm": 0, "tx_deg": 0, "ty_deg": 0, "tz_deg": 0, "order": "decenter_then_tilt", "pivot": "element_center"},
                "surfaces": h["surfaces"],
                "catalogs": h["catalogs"],
            }
        return {
            "id": eid,
            "name": f"近似平凸透镜 f={fallback_f}mm Ø{fallback_d}mm",
            "kind": "formula_approx",
            "fidelity": "formula_approx",
            "spacing_before_mm": spacing,
            "params": {"f_mm": fallback_f, "diameter_mm": fallback_d, "shape": "plano_convex", "material": "N-BK7"},
        }

    presets = [
        {
            "id": "single_pc_532",
            "label": "单平凸聚焦 (532nm, Ø12.7, f=100)",
            "description": "最经典的实验室入门光路：532nm 准直光 + Thorlabs f=100mm 平凸透镜聚焦",
            "spec": {
                "title": "532nm 平凸透镜聚焦",
                "source": {
                    "wavelengths_um": [0.532],
                    "primary_index": 0,
                    "aperture_type": "EPD",
                    "aperture_value": 12.7,
                    "object_distance_mm": "inf",
                    "field_type": "angle",
                    "fields": [{"x": 0, "y": 0, "weight": 1}, {"x": 0, "y": 2.0, "weight": 1}],
                },
                "elements": [_to_el(la1207, "el_1", 0.0, 100.0, 12.7)],
                "image_plane": {"distance_mm": 98.0, "auto_focus": True, "chamber": {"mode": "air"}},
            },
        },
        {
            "id": "lightsheet_dish_water",
            "label": "光片显微照明 → 石英皿 + 水溶液",
            "description": "405/488/532nm 多波长准直光经消色差透镜 + 10x 理想照明物镜，射入 1mm 石英皿壁与水溶液",
            "spec": {
                "title": "光片显微照明 (皿+水溶液)",
                "source": {
                    "wavelengths_um": [0.405, 0.488, 0.532],
                    "primary_index": 2,
                    "aperture_type": "EPD",
                    "aperture_value": 8.0,
                    "object_distance_mm": "inf",
                    "field_type": "angle",
                    "fields": [{"x": 0, "y": 0, "weight": 1}, {"x": 0, "y": 1.0, "weight": 1}],
                },
                "elements": [
                    _to_el(ac150, "el_tube", 0.0, 150.0, 25.4),
                    _to_el(pc50, "el_relay", 200.0, 50.0, 25.4),
                    {
                        "id": "el_obj",
                        "name": "理想 10x 照明物镜 (f=20mm)",
                        "kind": "paraxial_objective",
                        "fidelity": "paraxial_ideal",
                        "spacing_before_mm": 60.0,
                        "flipped": False,
                        "is_stop": False,
                        "params": {"mag": 10.0, "tube_f_mm": 200.0, "na": 0.3},
                        "pose": {"dx_mm": 0, "dy_mm": 0, "tx_deg": 0, "ty_deg": 0, "tz_deg": 0, "order": "decenter_then_tilt", "pivot": "element_center"},
                    },
                ],
                "image_plane": {
                    "distance_mm": 20.0,
                    "auto_focus": True,
                    "chamber": {
                        "mode": "dish_liquid",
                        "air_gap_before_mm": 12.0,
                        "wall": {
                            "material": "SILICA",
                            "thickness_mm": 1.0,
                            "radius_mm": None,
                            "tilt_x_deg": 0.0,
                            "tilt_y_deg": 0.0,
                        },
                        "medium": "WATER",
                        "depth_in_medium_mm": 8.0,
                    },
                },
            },
        },
        {
            "id": "axicon_4f_water",
            "label": "轴锥镜 + 4f → 培养皿水溶液",
            "description": "532nm 轴锥镜无衍射照明经 4f 缩束进入石英培养皿与水介质",
            "spec": {
                "title": "轴锥镜 4f 培养皿水环境",
                "source": {
                    "wavelengths_um": [0.532],
                    "primary_index": 0,
                    "aperture_type": "EPD",
                    "aperture_value": 4.0,
                    "object_distance_mm": "inf",
                    "field_type": "angle",
                    "fields": [{"x": 0, "y": 0, "weight": 1}],
                },
                "elements": [
                    {
                        "id": "el_axicon",
                        "name": "熔石英轴锥镜 (底角 2°)",
                        "kind": "axicon",
                        "fidelity": "formula_approx",
                        "spacing_before_mm": 0.0,
                        "flipped": False,
                        "params": {"base_angle_deg": 2.0, "thickness_mm": 5.0, "diameter_mm": 25.4, "material": "SILICA"},
                    },
                    _to_el(ac150, "el_L1", 150.0, 150.0, 25.4),
                    _to_el(pc50, "el_L2", 200.0, 50.0, 25.4),
                ],
                "image_plane": {
                    "distance_mm": 45.0,
                    "auto_focus": False,
                    "chamber": {
                        "mode": "dish_liquid",
                        "air_gap_before_mm": 35.0,
                        "wall": {"material": "SILICA", "thickness_mm": 1.0},
                        "medium": "WATER",
                        "depth_in_medium_mm": 15.0,
                    },
                },
            },
        },
    ]
    return {"presets": presets}


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


# --- Zemax OpticStudio ZOS-API Engine Panel Routes ---
@app.get("/api/zemax/status")
def api_zemax_status() -> dict[str, Any]:
    return zemax_service.status()


@app.post("/api/zemax/connect")
def api_zemax_connect(req: ZemaxConnectRequest) -> dict[str, Any]:
    try:
        return zemax_service.connect(mode=req.mode)
    except Exception as exc:
        code = 400 if "OB-ZMX-403" in str(exc) else 500
        raise HTTPException(status_code=code, detail=str(exc)) from exc


class ZemaxRecoveryRequest(BaseModel):
    baseline: BenchSpec
    confirm: bool = Field(strict=True)


@app.post("/api/zemax/recover-dirty")
def api_zemax_recover_dirty(req: ZemaxRecoveryRequest) -> dict[str, Any]:
    if not req.confirm:
        raise HTTPException(status_code=400, detail="请明确确认恢复基线")
    try:
        if zemax_service.tx_status["status"] != "DIRTY":
            raise ValueError("当前没有待恢复的 DIRTY 事务")
        tx = zemax_service.recover_dirty(req.baseline)
        if (tx["status"] != "COMPLETED" or not tx["baseline_digest"]
                or tx["post_digest"] != tx["baseline_digest"]):
            raise ValueError("基线尚未通过回读验证")
        return dict(zemax_service.status(), tx_status=tx)
    except Exception as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/zemax/disconnect")
def api_zemax_disconnect() -> dict[str, Any]:
    return zemax_service.disconnect()


@app.post("/api/zemax/sync-bench")
def api_zemax_sync_bench(spec: BenchSpec) -> dict[str, Any]:
    try:
        return zemax_service.sync_bench(spec)
    except Exception as exc:
        code = 400 if "OB-ZMX-403" in str(exc) else 500
        raise HTTPException(status_code=code, detail=str(exc)) from exc


@app.post("/api/zemax/load-file")
async def api_zemax_load_file(file: UploadFile = File(...)) -> dict[str, Any]:
    try:
        raw = await _read_upload_bounded(file, 16 * 1024 * 1024, "Zemax 镜头文件")
        return await run_in_threadpool(zemax_service.load_uploaded_file, file.filename or "lens.zmx", raw)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/zemax/open-gui")
def api_zemax_open_gui() -> dict[str, Any]:
    try:
        return zemax_service.open_in_gui()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/zemax/core-analysis")
def api_zemax_core_analysis(req: ZemaxCoreRequest) -> dict[str, Any]:
    try:
        return zemax_service.run_core_analysis(req)
    except Exception as exc:
        code = 400 if "OB-ZMX-403" in str(exc) else 500
        raise HTTPException(status_code=code, detail=str(exc)) from exc


@app.post("/api/zemax/pop")
def api_zemax_start_pop(req: ZemaxPopRequest) -> dict[str, Any]:
    try:
        return zemax_service.start_pop_job(req)
    except Exception as exc:
        code = _scan_start_error_status(exc)
        raise HTTPException(status_code=code, detail=str(exc)) from exc


@app.get("/api/zemax/pop/{job_id}")
def api_zemax_get_pop(job_id: str) -> dict[str, Any]:
    try:
        return zemax_service.get_pop_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/zemax/pop/{job_id}/cancel")
def api_zemax_cancel_pop(job_id: str) -> dict[str, Any]:
    try:
        return zemax_service.cancel_pop_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/zemax/huygens-psf")
def api_zemax_start_huygens(req: ZemaxHuygensRequest) -> dict[str, Any]:
    try:
        return zemax_service.start_huygens_job(req)
    except Exception as exc:
        code = _scan_start_error_status(exc)
        raise HTTPException(status_code=code, detail=str(exc)) from exc


@app.get("/api/zemax/huygens-psf/{job_id}")
def api_zemax_get_huygens(job_id: str) -> dict[str, Any]:
    try:
        return zemax_service.get_huygens_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/zemax/huygens-psf/{job_id}/cancel")
def api_zemax_cancel_huygens(job_id: str) -> dict[str, Any]:
    try:
        return zemax_service.cancel_huygens_job(job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _scan_start_error_status(exc: Exception) -> int:
    if str(exc).startswith("OB-ZMX-429:"):
        return 429
    return 400 if "OB-ZMX-403" in str(exc) else 500


@app.get("/")
def index() -> HTMLResponse:
    html_text = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    meta_tag = f'<meta name="ob-session-token" content="{SESSION_TOKEN}" />'
    if "</head>" in html_text:
        html_text = html_text.replace("</head>", f"  {meta_tag}\n</head>", 1)
    else:
        html_text = meta_tag + "\n" + html_text
    return HTMLResponse(content=html_text, headers={"Cache-Control": "no-store"})
