"""Core built-in plugins mounted on the OpticBench Harness microkernel.

Every built-in capability is mounted via the exact same `PluginContext` interface
as external third-party plugins ("no privileged core").
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..ai_tools import TOOL_CATALOG_META, execute_optical_tool, get_openai_tool_schemas
from ..web_catalog import download_and_import_lens, import_lens_from_datasheet, web_fetch_page, web_search_optics
from .kernel import HarnessKernel, PluginContext, PluginMeta


_CORE_GROUPS: dict[str, dict[str, Any]] = {
    "optical-bench-core": {
        "name": "光路工作台与 LensBench 核心插件",
        "description": "本地元件库检索、搭台/改光路、LensBench 系统体检、空气/样品池对比、色差扫描、1D/2D 参数扫描与 .zmx 导出。",
        "tools": {
            "search_catalog",
            "build_or_modify_bench",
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
            "zemax_run_pop",
        },
    },
}


def mount_builtin_plugins(kernel: HarnessKernel, data_dir: Path) -> None:
    """Mount all 5 core OpticBench plugins through the standard PluginContext API."""
    schema_by_name = {
        s["function"]["name"]: s["function"]
        for s in get_openai_tool_schemas()
    }
    meta_by_name = {m["name"]: m for m in TOOL_CATALOG_META}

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

                    ctx.register_tool(
                        name=tname,
                        label=str(tmeta.get("label") or tname),
                        category=str(tmeta.get("category") or "核心"),
                        description=str(fn_def["description"]),
                        parameters=fn_def["parameters"],
                        handler=_make_handler(tname),
                    )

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

        def _h_web_fetch(args: dict[str, Any], _run_ctx: Any) -> dict[str, Any]:
            return web_fetch_page(
                url=str(args.get("url") or ""),
                max_chars=int(args.get("max_chars") or 7000),
            )

        def _h_download_import(args: dict[str, Any], run_ctx: Any) -> dict[str, Any]:
            res = download_and_import_lens(
                ctx.services.catalog,
                url=str(args.get("url") or ""),
                vendor=args.get("vendor"),
                part_no=args.get("part_no"),
                staging_dir=staging_dir,
            )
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
            name="web_search_optics",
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
            name="web_fetch_page",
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
            name="download_and_import_lens",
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
            name="import_lens_from_datasheet",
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
            name="list_skills",
            label="查看技能列表",
            category="扩展生态",
            description="查看所有已安装的光学技能（SKILL.md）及其触发关键词与启用状态。",
            parameters={"type": "object", "properties": {}},
            handler=_h_list_skills,
        )
        ctx.register_tool(
            name="read_skill",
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
            name="create_skill",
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
