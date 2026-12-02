# OpticBench — 实验室可视化光路搭台与自动化光学分析工具

面向光学实验室的桌面/本地 Web 积木式光路搭建、样品环境建模（空气 / 培养皿+溶液 / 直接液浸）、高精度色差光谱分析与参数敏感度扫描工具。底层采用常驻预热的 **LensBench (`lb.exe mcp`)** 光学引擎，支持一键导出 `.zmx` 交由 Zemax OpticStudio 复核，并内置可扩展评价指标体系与 AI 光学助手。

## 环境要求

- Windows 10/11（桌面模式依赖系统自带 Edge WebView2）
- Python 3.10+（推荐 3.12）
- 本机已安装并登录 **LensBench**（默认路径 `E:\LensBench\bridge\lb.exe`，可通过环境变量 `LENSBENCH_EXE` 覆盖）

安装 Python 依赖：

```powershell
pip install -r requirements.txt
```

## 快速启动

### 方式一：原生桌面应用（推荐）

直接双击根目录下的 [`OpticBench.vbs`](OpticBench.vbs) 即可无黑框启动独立桌面窗口（100% 本地离线资源，不依赖外网 CDN）。

如需在桌面生成快捷方式，可运行：

```powershell
powershell -ExecutionPolicy Bypass -File .\create_shortcut.ps1
```

### 方式二：命令行 + 浏览器模式

```powershell
python run_opticbench.py
```

启动后在浏览器访问 `http://127.0.0.1:8765`。

## 镜头库初始化

仓库默认不包含商业厂商的 Zemax `.ZMF` 镜头库数据库（`data/catalog.sqlite` 已在 `.gitignore` 中忽略）。首次启动后可通过以下任一方式导入：

- 在前端「镜头库更新」入口直接上传厂商官网下载的 `.ZMF` 或 `.zip` 压缩包（支持增量热更新）；
- 或点击「一键同步本机 Zemax Stockcat」，自动导入 `Documents\Zemax\Stockcat`（可通过环境变量 `ZEMAX_STOCKCAT_DIR` 指定目录）。

## 核心功能

1. **积木式光路搭台**：光源（单/多波长、多视场、EPD/NA/F#、无穷远/有限物距、远心/无焦）→ 现货库模糊检索 + 理想等效物镜 + 轴锥镜 + 上传 `.zmx`（自动拆分多元件系统与样品室）→ 一键翻转、偏心/倾斜自动坐标断点管理。
2. **实验室成像环境（样品池 / 培养皿 + 溶液）**：支持 `空气` / `皿壁+溶液` / `直接液浸` 三模式，支持 **空气 vs 样品环境一键对比**。
3. **交互式原位光学视图（全中文工具栏）**：
   - **2D 光路截面图**：支持 `1:1` 真实物理比例与纵轴自适应切换；
   - **Zemax 风格 Hexapolar 点列图**：多视场切换、多波长符号区分、1:1 等比例方框；
   - **相干波动衍射光斑（Huygens PSF）**：可解析轴锥镜贝塞尔同心干涉环与像差 PSF。
4. **可扩展评价指标体系**：
   - 通用成像指标包（含真实光瞳波前 OPD 与严格物理适用性门控）；
   - 折叠式专项评价包（内置贝塞尔无衍射光束几何 + 多平面波动层评价包）；
   - 支持与 AI 助手共创声明式自定义指标配方，并一键导出/导入 `.obpack.json` + `.py` 专项插件包。
5. **1 nm 高精度色差分析模块**：支持 14 项色差光谱指标（轴向焦移与衍射焦深带、EFFL、BFL、垂轴色差、固定像面 RMS/GEO、波前 OPD/Strehl、球色差及轴锥镜贝塞尔色漂移），支持双 Y 轴叠加、球色差/垂轴色差诊断图与 CSV 导出。
6. **1D / 2D 自动化参数敏感度扫描**：支持进度显示、随时取消与 CSV 导出。

## 运行测试

```powershell
python tests\test_golden.py
python tests\test_v2_gates.py
```
