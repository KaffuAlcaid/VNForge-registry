# VNForge-registry

VNForge 去中心化插件市场注册表，仅托管各插件的元数据清单 `manifests/<id>.json` 与聚合索引 `dist/index.json`，插件压缩包由作者自行托管

默认市场索引地址：

```text
https://raw.githubusercontent.com/KaffuAlcaid/VNForge-registry/main/dist/index.json
```

## 仓库结构

| 路径 | 用途 |
| --- | --- |
| `manifests/<id>.json` | 插件清单文件，文件名（不含 `.json`）必须与清单内 `id` 一致 |
| `dist/index.json` | 由 `main` 分支 CI 自动生成的市场索引，禁止人工提交修改 |
| `scripts/validate.py` | 校验清单 Schema、PR 权限策略、历史不可变性及离线/在线 ZIP 包一致性 |
| `scripts/build_index.py` | 确定性聚合生成 `dist/index.json`（按 `id` 升序、版本降序、UTF-8 无 BOM、LF） |
| `scripts/packages.py` | SSRF 防护下载器与 ZIP 安全扫描（大小、CRC、路径穿越、入口清单校验） |
| `.github/workflows/` | PR 自动审查（`review.yml`）与合并后自动索引发布（`publish.yml`） |

## 插件投稿流程

1. 在插件仓库运行 `py -3.13 VNForge.py --plugin-verify <插件目录>`，生成原始 ZIP 并取得字节数、SHA-256 与初始 JSON 记录
2. 将该原始 ZIP 上传至公开 HTTPS Release 页面（禁止使用平台自动打包的源码压缩包）
3. 参照 [manifests/psb-emote.json](manifests/psb-emote.json) 新增或更新 `manifests/<id>.json` 并提交 Pull Request（作者严禁附带二进制包或改动 `dist/index.json`）

### 清单字段约束

| 字段 | 规则与说明 |
| --- | --- |
| `id` | 2–64 位小写 ASCII 字母、数字、下划线或连字符，首字符为字母或数字，排除 Windows 保留设备名 |
| `runtime` | 仅支持 `"python"` 或 `"bridge"`，须与目标 ZIP 内 `plugin.json` 完全一致 |
| `trust_tier` | 社区 PR 仅可填写 `"community"`，`"verified"` 与 `"official"` 仅允许仓库维护者通过本仓同源 PR 变更 |
| `versions[]` | 必填 `version`、`min_api`、`download_url`、`sha256`（64 位小写 hex）、`size`（精确字节数）与 `changelog`。同一版本合并后即冻结不可更改 |
| `dist/index.json` | 顶层 `{"schema": 1, "plugins": [...]}`，总上限 16 MiB，单个插件 ZIP 上限 256 MiB |

## 安全校验机制

- **PR 隔离检查**：`review.yml` 固定运行目标基线（`main`）中的校验脚本，只读分析候选合并 Git 对象，不检出也不执行 PR 内任何代码。非同源维护者不得触碰 `.github/`、`scripts/`、受保护记录或 `dist/index.json`
- **网络与安装包防护**：在线校验仅允许公网 DNS 解析后的 HTTPS 443 直连与原主机名 TLS 验证，拒绝内网/保留 IP（防 SSRF），流式统计真实字节数与 SHA-256（ZIP ≤ 256 MiB、展开总量 ≤ 512 MiB、文件数 ≤ 8192），阻断 Zip Slip 路径穿越、符号链接及 Windows 大小写重名冲突
- **包内一致性核验**：校验包内 `plugin.json`（仅允许根目录或唯一顶层目录下）的 `id`、`version`、`runtime`、`min_api` 以及入口文件存在性，全部匹配才允许通过

## 本地验证命令

日常校验仅依赖 Python 3.13 标准库：

```powershell
# 1. 静态检查 manifests/ 格式与约束
py -3.13 -B scripts/validate.py

# 2. 结合本地 ZIP 目录校验摘要与包内结构（包命名：<id>-v<version>.zip）
py -3.13 -B scripts/validate.py --packages E:/Project/vnforge-psb-emote/dist

# 3. 联网下载真实 download_url 做全量在线校验
py -3.13 -B scripts/validate.py --online

# 4. 本地预览生成 dist/index.json
py -3.13 -B scripts/build_index.py

# 5. 运行注册表单元测试（17 项全用例，附 VNFORGE_SOURCE 与 VNFORGE_PSB_ZIP 可启用真实客户端联调）
$env:VNFORGE_SOURCE = 'E:/Project/VNForge'
$env:VNFORGE_PSB_ZIP = 'E:/Project/vnforge-psb-emote/dist/psb-emote-v0.1.1.zip'
py -3.13 -B tests/test_registry.py -v
```

## 维护者 GitHub 配置提示

- 仓库启用 GitHub Actions。若需强制 PR 审查保护分支的同时允许工作流自动提交 `dist/index.json`，可在 `registry-publication` 环境配置专用 GitHub App（仅授予本仓 `Contents` 与 `Commit statuses` 写权限，变量 `REGISTRY_APP_ID` 与密钥 `REGISTRY_APP_PRIVATE_KEY`），并将 `registry/validated` 设为 `main` 分支必需状态检查
- 若作者先合并 PR 或先上传 Release 后需要补触发索引生成，可在 Actions 中手动运行 **Publish registry index → `main`**
