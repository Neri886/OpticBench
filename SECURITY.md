# 安全政策与信任边界

## 私下报告

请勿在公开 Issue、PR、日志或截图披露可利用细节、密钥或私有光路。优先使用仓库 **Security → Report a vulnerability**（若已启用）；若不可用，请通过[维护者公开资料](https://github.com/Neri886)提供的私下联系方式联系，或仅公开请求建立私密渠道，不附漏洞细节。

请提供受影响版本、平台、最小脱敏复现、必要权限、影响及缓解建议。先在隔离副本复现，协商修复和披露时间。不要测试无授权的系统。误泄露令牌时先撤销并轮换。

## 本机不等于多用户安全

[服务端](opticbench/server.py) 设计为单机回环应用，只绑定 `127.0.0.1`，不要暴露到局域网、端口转发或公网代理。API 中间件检查提供的 Host（含测试用 testserver），Origin 存在时要求回环且与请求同源。写方法及列出的敏感读取（如项目、知识库、MCP、AI 配置）需 `X-OpticBench-Token`，并非所有 GET。令牌由服务进程生成，经首页 meta 提供；刷新过期页面，不把令牌发给第三方。

这些措施用于限制跨站访问，不抵御能读取首页、用户目录或注入本机进程的攻击者。外部模型、文献、HTTP 插件与 MCP 都可能让数据离开本机。仅传递必要且获授权的内容。

[AI 凭据](opticbench/credentials.py) 在 Windows 使用当前用户 DPAPI 保护 API key；这不是对同用户恶意程序的隔离。**非 Windows 的 plaintext_fallback 只是 Base64 编码，相当于明文**。不要在共享机器上保存密钥。该保护不能推及 MCP 环境变量、请求头、插件文件、附件、会话或日志。

## 脚本、插件与输入

- [沙箱](opticbench/harness/sandbox.py) 使用 AST 检查、受限 builtins、导入限制、审计钩子与子进程超时。Windows 借助 pywin32 Job Object 限制内存与进程数，支持的平台使用 RLIMIT_AS。检查 `os_limits_active` 和 `containment_warning`；严格或数据集路径要求限制生效，普通脚本不能假设一定启用。**不是完整 OS 虚拟机，不适合敌对原生代码。**
- [Optical CodeAct](opticbench/harness/codeact.py) 通过专用匿名管道开放有限能力，限制帧、累计字节、调用和物理追迹量。模型不能凭候选输出直接认证结论。数值库仍有原生攻击面，未知代码请放在独立隔离环境审查。
- Python 插件与指标模块拥有宿主权限。禁用外部 Python 插件时的静态扫描不等于安全审计。HTTP 插件可向配置地址发请求；MCP stdio 可启动本机命令，http 可访问允许的回环或公共服务。`trusted_annotations` 默认 False；不要把远端只读提示当证明。Skill、论文和工具输出也可能含诱导指令。详见 [SDK](docs/PLUGIN_AND_SKILL_SDK.md)。
- [公共资源抓取](opticbench/web_catalog.py) 的受控路径验证目标地址、绑定已解析地址并限制响应，不是所有网络客户端的全局防火墙。PDF 提取采用工作进程与页数、字符等限制，回退解析限制解压量。[文献 XML](opticbench/literature.py) 检查类型、拒绝 NUL、DOCTYPE 和 ENTITY，限制复杂度，降低实体膨胀风险。仍应拒绝可疑文档。
- [项目导入](opticbench/projects.py) 校验归档成员和清单；[更新器](opticbench/updater.py) 检查 ZIP 大小、路径穿越、符号链接与根文件。格式检查不能排除恶意代码。项目迁移包和可执行更新包不要混用。

## 更新信任模型 · AUD-20

自定义清单优先；未指定时，有有效提交的 Git 工作副本走 Git 更新（仅快进，信任配置的 origin），普通解压安装走 GitHub Releases。Git 拉取不使用下述 ZIP 清单验签。

| 来源 | 当前行为 |
|---|---|
| GitHub Releases 直连 | 默认可用。依赖直连来源与传输信任，按清单 SHA-256 核验更新包。固定公钥后直连清单也必须验签。 |
| 离线 `.zip` | 默认可导入，无需配置密钥。先从独立可信渠道核对来源及摘要；计算本地哈希不证明发布者身份。 |
| 镜像 | **拒绝未认证的镜像清单**。镜像提供清单与仅代传 ZIP 是两件事：后者仍须匹配可信清单的 SHA-256。 |
| 自定义清单 | 仅使用自己信任的源；固定公钥后同样验签。不要从同一不可信来源同时获取公钥与包。 |

**当前状态**：[opticbench/version.json](opticbench/version.json) 的 `release_public_key` 为空，[release.yml](.github/workflows/release.yml) 没有向构建步骤注入签名密钥。界面出现镜像选项不代表认证镜像回退已启用。

发布者启用步骤（非用户安装步骤）：

1. 用可信渠道把 Ed25519 公钥的十六进制值预置到用户安装版本的 `release_public_key`。仅在镜像的新 ZIP 里加入公钥不能建立初始信任。
2. 仅在受信发布工作流的构建步骤，将受保护的 secret 映射到 `OPTICBENCH_RELEASE_SIGNING_KEY`（32 字节种子的十六进制）。不要提交种子、写到命令行、公开日志或提供给 PR CI。[构建脚本](scripts/build_release.py) 的纯 Python 签名运算不是恒定时间实现，应使用隔离的可信构建环境。
3. 核对 `latest.json` 的 `signature_ed25519` 与预置公钥，并验证包摘要。签名覆盖 version、tag、release_date、package_name、sha256、size_bytes、download_url 的规范化表示，而非任意附加文本。用错误公钥和未签名镜像清单做拒绝测试。

更新前备份项目及本地改动。签名证明指定密钥认可清单，不保证软件没有缺陷，也不替代发布审查。
