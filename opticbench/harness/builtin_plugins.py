"""Core built-in plugins mounted on the OpticBench Harness microkernel.

Every built-in capability is mounted via the exact same `PluginContext` interface
as external third-party plugins ("no privileged core").
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..ai_tools import TOOL_CATALOG_META, execute_optical_tool, get_openai_tool_schemas
from ..knowledge import KnowledgeEntry
from ..models import MemorySaveRequest
from ..web_catalog import download_and_import_lens, import_lens_from_datasheet, web_fetch_page, web_search_optics
from .kernel import HarnessKernel, PluginContext, PluginMeta
from .sandbox import run_python_sandbox


_CORE_GROUPS: dict[str, dict[str, Any]] = {
    "optical-bench-core": {
        "name": "光路工作台与 LensBench 核心插件",
        "description": "本地元件库检索、搭台/改光路、LensBench 系统体检、空气/样品池对比、色差扫描、1D/2D 参数扫描与 .zmx 导出。",
        "tools": {
            "search_catalog",
            "build_or_modify_bench",
            "fast_rail_preview",
            "manage_scheme_comparison",
            "run_lensbench_analyze",
            "compare_air_vs_chamber",
            "run_chromatic_analysis",
            "run_parameter_sweep",
            "export_current_zmx",
        },
    },
    "metric-packs-plugin": {
        "name": "光学指标专项包插件",
        "description": "查看专项指标包、读取各指标计算与读取规则（Python 源码）供审计校验、实时创建并热加载 .obpack.json 专项包。",
        "tools": {
            "list_and_evaluate_metrics",
            "inspect_metric_rules",
            "create_and_load_metric_pack",
        },
    },
    "zemax-zosapi-plugin": {
        "name": "Zemax OpticStudio 深度仿真插件",
        "description": "连接 OpticStudio ZOS-API、同步光路、运行原生核心像质分析与 POP 物理光学传播 Z-Scan。",
        "tools": {
            "zemax_connect_and_sync",
            "zemax_core_analysis",
            "zemax_run_huygens_psf",
            "zemax_run_pop",
        },
    },
}


def mount_builtin_plugins(kernel: HarnessKernel, data_dir: Path) -> None:
    """Mount all core OpticBench plugins through the standard PluginContext API."""
    schema_by_name = {
        s["function"]["name"]: s["function"]
        for s in get_openai_tool_schemas()
    }
    meta_by_name = {m["name"]: m for m in TOOL_CATALOG_META}

    def alias(ctx, source, name, handler=None):
        tool = kernel.get_tool(source)
        ctx.register_tool(name=name, label=tool.label, category=tool.category,
                          description=tool.description, parameters=tool.parameters,
                          handler=handler or tool.handler, risk_level=tool.risk_level,
                          read_only=tool.read_only)

    # 1-3: Optical Bench Core, Metric Packs, and Zemax ZOS-API
    for pid, grp in _CORE_GROUPS.items():
        pmeta = PluginMeta(
            id=pid,
            name=grp["name"],
            version="2.0.0",
            author="OpticBench Core",
            description=grp["description"],
            kind="core",
        )

        def _make_reg(tool_names: set[str]):
            def _register(ctx: PluginContext) -> None:
                for tname in sorted(tool_names):
                    fn_def = schema_by_name.get(tname)
                    tmeta = meta_by_name.get(tname, {})
                    if not fn_def:
                        continue

                    def _make_handler(bound_name: str):
                        def _handler(args: dict[str, Any], run_ctx: Any) -> dict[str, Any]:
                            return execute_optical_tool(bound_name, args, run_ctx)

                        return _handler

                    readonly = tname in {"search_catalog", "inspect_metric_rules",
                                         "fast_rail_preview", "list_and_evaluate_metrics"}
                    ctx.register_tool(
                        name=tname, read_only=readonly, risk_level="low" if readonly else "write",
                        label=str(tmeta.get("label") or tname),
                        category=str(tmeta.get("category") or "核心"),
                        description=str(fn_def["description"]),
                        parameters=fn_def["parameters"],
                        handler=_make_handler(tname),
                    )

                if "search_catalog" in tool_names:
                    alias(ctx, "search_catalog", "search_stock_catalog")
                    alias(ctx, "fast_rail_preview", "fast_rail_trace", lambda args, run:
                          execute_optical_tool("fast_rail_preview", dict(args, auto_align_image_plane=False), run))
                if "inspect_metric_rules" in tool_names:
                    alias(ctx, "inspect_metric_rules", "list_metric_rules")
                    alias(ctx, "inspect_metric_rules", "read_metric_rule")

            return _register

        kernel.register_plugin(pmeta, _make_reg(grp["tools"]), auto_mount=True)

    # 4: Online Optical Search & Web Lens Model Import Plugin
    web_meta = PluginMeta(
        id="web-catalog-plugin",
        name="联网光学搜索与在线镜头导入插件",
        version="1.0.0",
        author="OpticBench Core",
        description="搜索全网光学厂商（Thorlabs/Edmund/Asphericon 等）与 .zmx/.zmf 资源，自动下载解析或按规格书永久入库。",
        kind="core",
    )

    def _register_web_plugin(ctx: PluginContext) -> None:
        staging_dir = data_dir / "web_downloads"

        def _h_web_search(args: dict[str, Any], _run_ctx: Any) -> dict[str, Any]:
            return web_search_optics(
                query=str(args.get("query") or ""),
                max_results=int(args.get("max_results") or 6),
                optics_bias=bool(args.get("optics_bias", True)),
            )

        def _record_assist(res: dict[str, Any], run_ctx: Any) -> None:
            assist = res.get("manual_assist")
            if isinstance(assist, dict) and assist.get("product_url"):
                entries = run_ctx.ui_sync.setdefault("manual_download_assist", [])
                if len(entries) < 3 and not any(e["product_url"] == assist["product_url"] for e in entries):
                    entries.append(assist)

        def _h_web_fetch(args: dict[str, Any], run_ctx: Any) -> dict[str, Any]:
            res = web_fetch_page(
                url=str(args.get("url") or ""),
                max_chars=int(args.get("max_chars") or 7000),
            )
            _record_assist(res, run_ctx)
            return res

        def _h_download_import(args: dict[str, Any], run_ctx: Any) -> dict[str, Any]:
            res = download_and_import_lens(
                ctx.services.catalog,
                url=str(args.get("url") or ""),
                vendor=args.get("vendor"),
                part_no=args.get("part_no"),
                staging_dir=staging_dir,
            )
            _record_assist(res, run_ctx)
            if res.get("ok"):
                run_ctx.ui_sync["catalog_updated"] = True
            return res

        def _h_datasheet_import(args: dict[str, Any], run_ctx: Any) -> dict[str, Any]:
            res = import_lens_from_datasheet(
                ctx.services.catalog,
                vendor=str(args.get("vendor") or "WEB_DATASHEET"),
                part_no=str(args.get("part_no") or ""),
                lens_type=str(args.get("lens_type") or "singlet"),
                diameter_mm=float(args["diameter_mm"]),
                material=str(args.get("material") or "N-BK7"),
                center_thickness_mm=float(args.get("center_thickness_mm") or 4.0),
                r1_mm=args.get("r1_mm"),
                r2_mm=args.get("r2_mm"),
                r3_mm=args.get("r3_mm"),
                material_2=args.get("material_2"),
                center_thickness_2_mm=args.get("center_thickness_2_mm"),
                base_angle_deg=args.get("base_angle_deg"),
                conic_1=float(args.get("conic_1") or 0.0),
                conic_2=float(args.get("conic_2") or 0.0),
                efl_mm=args.get("efl_mm"),
                source_url=args.get("source_url"),
                description=args.get("description"),
            )
            if res.get("ok"):
                run_ctx.ui_sync["catalog_updated"] = True
            return res

        ctx.register_tool(
            name="web_search_optics", read_only=True,
            label="联网搜光学元件",
            category="联网元件库",
            description="在互联网上搜索本地元件库没有的光学元件型号、厂商产品页、Zemax (.zmx/.zmf) 模型链接或镜头规格书。",
            parameters={
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词，如 'Thorlabs AC254-075-A zmx' 或 'Edmund 49-358 lens datasheet'"},
                    "max_results": {"type": "integer", "description": "返回条数（1-12，默认 6）"},
                    "optics_bias": {"type": "boolean", "description": "是否自动补充 Zemax/optical 关键词（默认 true）"},
                },
                "required": ["query"],
            },
            handler=_h_web_search,
        )
        ctx.register_tool(
            name="web_fetch_page", read_only=True,
            label="读取光学网页/PDF",
            category="联网元件库",
            description="抓取公开网页（自动提取内嵌 JSON 规格字段、脚本内 .zmx/.zmf/.zip 模型直链与 PDF 规格书链接）或直接解析静态 PDF 规格书文本，提取曲率/厚度/材料参数；若遇 JS 空壳或反爬会明确标注并给出直链。",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "公开 http/https 网址或静态 PDF 规格书直链"},
                    "max_chars": {"type": "integer", "description": "最大返回正文字符数（默认 7000）"},
                },
                "required": ["url"],
            },
            handler=_h_web_fetch,
        )
        ctx.register_tool(
            name="download_and_import_lens", risk_level="external",
            label="在线下载入库模型",
            category="联网元件库",
            description="从给定 URL（.zmx/.zmf/.zip 或含模型下载链接的厂商产品页）下载光学模型，验证处方并永久写入本地元件库，之后即可直接用于搭台。",
            parameters={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": ".zmx / .zmf / .zip 直链，或 Thorlabs/Edmund 等厂商产品页链接"},
                    "vendor": {"type": "string", "description": "可选厂商名称（留空则按域名自动推断）"},
                    "part_no": {"type": "string", "description": "可选型号名称（用于匹配 zip 内对应处方或命名）"},
                },
                "required": ["url"],
            },
            handler=_h_download_import,
        )
        ctx.register_tool(
            name="import_lens_from_datasheet", risk_level="external",
            label="规格书建模入库",
            category="联网元件库",
            description="当厂商页面仅给出规格参数而无 .zmx 文件时，按真实曲率半径/底角/中心厚度/材料将元件永久入库（singlet、doublet 或 axicon）。",
            parameters={
                "type": "object",
                "properties": {
                    "vendor": {"type": "string", "description": "厂商名，如 THORLABS / EDMUND OPTICS"},
                    "part_no": {"type": "string", "description": "型号，如 AC254-075-A"},
                    "lens_type": {"type": "string", "enum": ["singlet", "doublet", "axicon"], "description": "元件类型"},
                    "diameter_mm": {"type": "number", "description": "口径 (mm)"},
                    "material": {"type": "string", "description": "第一片玻璃材料（如 N-BK7、FUSED SILICA、N-SF11）"},
                    "center_thickness_mm": {"type": "number", "description": "第一片中心厚度 (mm)"},
                    "r1_mm": {"type": "number", "description": "前表面曲率半径 (mm)，平面可省略"},
                    "r2_mm": {"type": "number", "description": "第二面曲率半径 (mm)，平面可省略"},
                    "r3_mm": {"type": "number", "description": "双胶合第三面曲率半径 (mm)"},
                    "material_2": {"type": "string", "description": "双胶合第二片玻璃材料"},
                    "center_thickness_2_mm": {"type": "number", "description": "双胶合第二片中心厚度 (mm)"},
                    "base_angle_deg": {"type": "number", "description": "轴锥镜底角 (°)"},
                    "efl_mm": {"type": "number", "description": "可选标称有效焦距 (mm)"},
                    "source_url": {"type": "string", "description": "参数来源网页链接"},
                    "description": {"type": "string", "description": "简要备注"},
                },
                "required": ["vendor", "part_no", "lens_type", "diameter_mm", "material", "center_thickness_mm"],
            },
            handler=_h_datasheet_import,
        )

        alias(ctx, "web_fetch_page", "web_fetch_optics")
        alias(ctx, "download_and_import_lens", "web_download_and_import_lens")

    kernel.register_plugin(web_meta, _register_web_plugin, auto_mount=True)

    # 5: Open Skill & Harness Introspection Plugin
    skill_meta = PluginMeta(
        id="skill-manager-plugin",
        name="技能（Skills）与扩展管理插件",
        description="列出、读取、创建可复用光学 Skill（SKILL.md）并查询当前 Harness 挂载插件状态。",
        version="1.0.0",
        author="OpticBench Core",
        kind="core",
    )

    def _register_skill_plugin(ctx: PluginContext) -> None:
        def _h_list_skills(_args: dict[str, Any], _run_ctx: Any) -> dict[str, Any]:
            if kernel.skill_manager is None:
                return {"ok": True, "skills": []}
            return {"ok": True, "skills": kernel.skill_manager.list_skills()}

        def _h_read_skill(args: dict[str, Any], _run_ctx: Any) -> dict[str, Any]:
            if kernel.skill_manager is None:
                return {"ok": False, "error": "Skill 管理器未启用"}
            sk = kernel.skill_manager.get_skill(str(args.get("name") or ""))
            if sk is None:
                return {"ok": False, "error": f"未找到技能: {args.get('name')}"}
            return {"ok": True, **sk.to_detail()}

        def _h_create_skill(args: dict[str, Any], run_ctx: Any) -> dict[str, Any]:
            if kernel.skill_manager is None:
                return {"ok": False, "error": "Skill 管理器未启用"}
            detail = kernel.skill_manager.create_or_update_skill(
                name=str(args.get("name") or ""),
                description=str(args.get("description") or ""),
                body=str(args.get("body") or ""),
                triggers=list(args.get("triggers") or []),
                tools=list(args.get("tools") or []),
            )
            run_ctx.ui_sync["harness_updated"] = True
            return {"ok": True, **detail, "message": f"已保存技能 {detail['name']} 并立即生效。"}

        ctx.register_tool(
            name="list_skills", read_only=True,
            label="查看技能列表",
            category="扩展生态",
            description="查看所有已安装的光学技能（SKILL.md）及其触发关键词与启用状态。",
            parameters={"type": "object", "properties": {}},
            handler=_h_list_skills,
        )
        ctx.register_tool(
            name="read_skill", read_only=True,
            label="读取技能 SOP",
            category="扩展生态",
            description="读取指定光学技能（SKILL.md）的完整标准流程与参数建议。",
            parameters={
                "type": "object",
                "properties": {"name": {"type": "string", "description": "技能名称，如 bessel-beam-design"}},
                "required": ["name"],
            },
            handler=_h_read_skill,
        )
        ctx.register_tool(
            name="create_skill", risk_level="write",
            label="创建/保存技能",
            category="扩展生态",
            description="将总结好的光学设计流程或实验规范保存为可复用的 SKILL.md 技能，立即可被后续对话触发。",
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "英文小写技能名，如 lightsheet-alignment"},
                    "description": {"type": "string", "description": "一句话说明何时使用该技能"},
                    "triggers": {"type": "array", "items": {"type": "string"}, "description": "自动触发关键词列表"},
                    "tools": {"type": "array", "items": {"type": "string"}, "description": "推荐调用的工具名"},
                    "body": {"type": "string", "description": "Markdown 格式的标准操作步骤与检验标准"},
                },
                "required": ["name", "description", "body"],
            },
            handler=_h_create_skill,
        )

    kernel.register_plugin(skill_meta, _register_skill_plugin, auto_mount=True)

    def _register_memory(ctx: PluginContext) -> None:
        def scope(run):
            store = run.services.project_store
            if store is None:
                raise ValueError("未启用项目存储")
            return store, run.project_id or store.get_active_project_id()

        def save(args, run):
            store, pid = scope(run)
            fields = MemorySaveRequest.model_validate(args).model_dump()
            return {"ok": True, "memory": store.upsert_memory(pid, **fields)}

        def search(args, run):
            store, pid = scope(run)
            items = store.search_memories(pid, args.get("query") or "", min(20, max(1, int(args.get("limit", 8)))))
            return {"ok": True, "memories": items}

        def delete(args, run):
            store, pid = scope(run)
            mid = args.get("memory_id")
            if not mid and args.get("key"):
                mid = next((m["id"] for m in store.list_memories(pid, limit=200) if m["key"] == args["key"]), None)
            if not mid or not store.delete_memory(pid, mid):
                return {"ok": False, "error": "未找到该项目记忆"}
            return {"ok": True, "memory_id": mid}

        ctx.register_tool(name="memory_save", risk_level="write", label="保存项目记忆", category="项目",
                          description="保存当前项目已确认的目标、约束、设计或结论，使用相同 key 更新。",
                          parameters=MemorySaveRequest.model_json_schema(), handler=save)
        ctx.register_tool(name="memory_search", read_only=True, label="查找项目记忆", category="项目",
                          description="按关键词查找当前项目记忆，省略 query 列出最近记忆。",
                          parameters={"type": "object", "properties": {
                              "query": {"type": "string"}, "limit": {"type": "integer"}}}, handler=search)
        ctx.register_tool(name="memory_delete", risk_level="write", label="删除项目记忆", category="项目",
                          description="按 memory_id 或 key 删除当前项目已失效的记忆。",
                          parameters={"type": "object", "properties": {
                              "memory_id": {"type": "string"}, "key": {"type": "string"}}}, handler=delete)

    kernel.register_plugin(PluginMeta(
        id="project-memory", name="项目长期记忆", description="保存、查找和删除本项目的长期记忆。",
        version="1.0.0", author="OpticBench Core", kind="core",
    ), _register_memory, auto_mount=True)

    def register_knowledge(ctx):
        def kb(run, scope):
            store = run.services.project_store
            if scope == "global":
                return store.global_knowledge
            if scope != "project":
                raise ValueError("无效知识库范围")
            return store.knowledge(run.project_id or store.get_active_project_id())

        def search(args, run):
            scope = args.get("scope", "all")
            limit = max(1, min(50, int(args.get("limit", 6))))
            entries = []
            for name in (("project", "global") if scope == "all" else (scope,)):
                rows = kb(run, name).search(args.get("query") or "", tags=args.get("tags"), limit=limit)
                entries.extend(dict(row, scope=name) for row in rows)
            return {"ok": True, "entries": entries[:limit]}

        def save(args, run):
            fields = KnowledgeEntry.model_validate(args).model_dump()
            entry = kb(run, args.get("scope", "project")).upsert(**fields, source="ai")
            return {"ok": True, "entry": entry}

        def delete(args, run):
            return {"ok": kb(run, args.get("scope", "project")).delete(args["entry_id"])}

        def read_spool(args, run):
            store = run.services.project_store
            return store.spool(run.project_id or store.get_active_project_id()).read(**args)

        scope = {"type": "string", "enum": ["global", "project"]}
        string = {"type": "string"}
        ctx.register_tool(name="kb_search", read_only=True, label="检索知识库", category="知识",
            description="按需查阅全局光学知识和当前项目知识，默认 all，默认返回 6 条。",
            parameters={"type": "object", "properties": {"query": string,
                "scope": {"type": "string", "enum": ["global", "project", "all"]},
                "tags": {"type": "array", "items": string}, "limit": {"type": "integer"}}}, handler=search)
        ctx.register_tool(name="kb_save", risk_level="write", label="保存知识", category="知识",
            description="保存已验证的知识，同 key 更新，默认仅当前项目。",
            parameters={"type": "object", "required": ["title", "content"], "properties": {
                "scope": scope, "title": string, "content": string, "key": string, "category": string,
                "tags": {"type": "array", "items": string}}}, handler=save)
        ctx.register_tool(name="kb_delete", risk_level="write", label="删除知识", category="知识",
            description="按 ID 删除指定知识，默认当前项目。",
            parameters={"type": "object", "required": ["entry_id"],
                        "properties": {"scope": scope, "entry_id": string}}, handler=delete)
        ctx.register_tool(name="read_spool", read_only=True, label="读取工具输出", category="知识",
            description="按字符偏移读取本项目完整工具输出，默认从 0 开始，最多 4000 字。",
            parameters={"type": "object", "required": ["spool_id"], "properties": {
                "spool_id": string, "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 4000}}}, handler=read_spool)

    def register_lab(ctx):
        from ..lab_diagnostics import analyze_beam_image, compare_lab_vs_sim
        from ..zemax_service import _compute_spec_sha256

        def analyze(args, run):
            projects = run.services.project_store
            pid = run.project_id or projects.get_active_project_id()
            item, raw = projects.attachments.content(pid, args["attachment_id"])
            lab = analyze_beam_image(raw, filename=item["name"], pixel_size_um=args.get("pixel_size_um"),
                                     background_percentile=args.get("background_percentile", 10.0))
            comparison = None
            if args.get("compare_with_sim", True):
                digest = _compute_spec_sha256(run.spec)

                def current(result):
                    return result if result and result.get("spec_sha256", digest) == digest else None

                core = current(run.last_zemax_core) or {}
                comparison = compare_lab_vs_sim(lab, current(run.last_huygens) or core.get("huygens_psf"),
                                                current(run.last_pop))
            return dict(ok=True, attachment_id=item["id"], comparison=comparison, analysis=lab)

        ctx.register_tool(name="analyze_lab_beam_image", read_only=True, risk_level="low",
            label="实拍光斑诊断", category="实验",
            description="分析当前项目相机图或二维 CSV/TSV 强度矩阵，可与本轮同光路 Huygens/POP 结果对照。",
            parameters={"type": "object", "required": ["attachment_id"], "additionalProperties": False,
                        "properties": {"attachment_id": {"type": "string"},
                            "pixel_size_um": {"type": "number", "exclusiveMinimum": 0},
                            "background_percentile": {"type": "number", "minimum": 0, "exclusiveMaximum": 100,
                                                      "default": 10.0},
                            "compare_with_sim": {"type": "boolean", "default": True}}}, handler=analyze)

    def register_sandbox(ctx):
        def read(args, run):
            store = run.services.project_store
            aid = args["attachment_id"]
            text = store.attachments.text(run.project_id or store.get_active_project_id(), aid)
            offset, limit = args.get("offset", 0), args.get("limit", 4000)
            if offset < 0 or not 1 <= limit <= 4000:
                raise ValueError("Invalid attachment range")
            return dict(ok=True, attachment_id=aid, offset=offset, total_chars=len(text),
                        content=text[offset:offset + limit])

        def calculate(args, run):
            return run_python_sandbox(**args, bench_spec=run.spec.model_dump(mode="json"),
                                      project_store=getattr(run.services, "project_store", None),
                                      project_id=run.project_id)

        string = {"type": "string"}
        ids = {"type": "array", "items": string}
        ctx.register_tool(name="read_attachment", read_only=True, label="读取项目附件", category="知识",
            description="按字符分段读取当前项目附件文本（不含图片）。",
            parameters={"type": "object", "required": ["attachment_id"], "properties": {
                "attachment_id": string, "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 4000}}}, handler=read)
        ctx.register_tool(name="run_python_calc", read_only=True, label="Python 光学计算", category="计算",
            description="受限 Python 数值计算，支持 math、numpy、可选 scipy。BENCH_SPEC 为当前光路副本。"
                        "显式传入 ID 列表后可用 read_attachment_text(id)、read_attachment_bytes(id)、read_spool_text(id)。赋值 RESULT 返回 JSON。",
            parameters={"type": "object", "required": ["code"], "additionalProperties": False,
                        "properties": {"code": string, "timeout_s": {"type": "number", "minimum": 1, "maximum": 25},
                                       "attachment_ids": ids, "spool_ids": ids}}, handler=calculate)

    def register_plan(ctx):
        statuses = ["pending", "in_progress", "done", "blocked"]

        def update(args, run):
            steps = args.get("steps")
            if not isinstance(steps, list) or any(
                not isinstance(s, dict) or not isinstance(s.get("title"), str)
                or not s["title"].strip() or s.get("status") not in statuses for s in steps
            ):
                raise ValueError("无效计划或步骤状态")
            run.plan = [{"title": s["title"], "status": s["status"]} for s in steps]
            if run.event_cb:
                run.event_cb("plan_update", {"steps": run.plan})
            return {"ok": True, "steps": run.plan}

        ctx.register_tool(name="update_plan", read_only=True, label="更新计划", category="计划",
            description="提交完整任务清单；开始、完成或阻塞时同步状态。",
            parameters={"type": "object", "required": ["steps"], "properties": {
                "steps": {"type": "array", "items": {"type": "object", "required": ["title", "status"],
                    "properties": {"title": {"type": "string"}, "status": {"type": "string", "enum": statuses}}}}}},
            handler=update)

    def register_subagent(ctx):
        from .subagent import delegate_subtask
        ctx.register_tool(name="delegate_subtask", label="委派只读子任务", category="协作",
            read_only=True, description="委派独立的只读研究任务，仅返回简明结论，不共享对话历史。",
            parameters={"type": "object", "required": ["role", "task"], "properties": {
                "role": {"type": "string"}, "task": {"type": "string"},
                "max_steps": {"type": "integer", "default": 8},
                "include_bench": {"type": "boolean", "default": True}}},
            handler=delegate_subtask)

    for plugin_id, name, register in (("subagent-delegation", "只读子任务委派", register_subagent),
                                      ("knowledge-base", "光学知识库", register_knowledge),
                                      ("lab-diagnostics", "实验光斑诊断", register_lab),
                                      ("python-sandbox", "Python 光学计算", register_sandbox),
                                      ("agent-planning", "任务计划", register_plan)):
        kernel.register_plugin(PluginMeta(id=plugin_id, name=name, description=name,
            version="1.0.0", author="OpticBench Core", kind="core"), register, auto_mount=True)
