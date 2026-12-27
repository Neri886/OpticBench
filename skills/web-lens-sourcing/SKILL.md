---
name: web-lens-sourcing
description: 当本地镜头库找不到指定型号时，联网搜索厂商官网或 .zmx/.zmf 模型文件并永久入库
triggers: ["网上找", "联网搜", "下载模型", "库里没有", "找一下型号", "导入型号", "thorlabs", "edmund"]
tools: ["search_catalog", "web_search_optics", "web_fetch_page", "download_and_import_lens", "import_lens_from_datasheet", "build_or_modify_bench"]
---

# 联网光学元件检索与永久入库流程

当用户提到的镜头型号在本地元件库未命中时，严格执行以下步骤：

1. **先查本地库**：调用 `search_catalog(query=<型号>)` 确认确实缺失，避免重复下载。
2. **联网检索**：调用 `web_search_optics(query="<厂商> <型号> Zemax zmx")` 获取厂商官方页面与 `.zmx` / `.zmf` / `.zip` 链接。
3. **优先直接下载精确处方**：
   - 若搜索结果中包含 `.zmx`、`.zmf`、`.zip` 或厂商产品页（如 Thorlabs/Edmund），直接调用 `download_and_import_lens(url=..., vendor=..., part_no=...)`，它会自动追踪页面中的 Zemax 模型并永久写入本地 `catalog.sqlite`。
4. **规格书兜底建模**：
   - 若厂商页面不提供 `.zmx` 文件，调用 `web_fetch_page(url=...)` 读取官方规格书中的真实曲率半径（R1/R2/R3）、中心厚度（CT）、口径（Diameter）和玻璃牌号，再调用 `import_lens_from_datasheet(...)` 永久入库（严禁编造任何未在页面查到的曲率或材料）。
5. **验证与上台**：入库成功后，简明汇报已入库的厂商、型号、有效焦距与口径；如用户要求直接搭台，随即调用 `build_or_modify_bench` 装载该新元件。
