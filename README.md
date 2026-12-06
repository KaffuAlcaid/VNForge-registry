# VNForge 插件注册表

本仓库保存插件清单和市场索引。作者在自己的 Release 或公开 HTTPS 站点托管 ZIP。VNForge 的默认索引地址为：

```text
https://raw.githubusercontent.com/KaffuAlcaid/VNForge-registry/main/dist/index.json
```

## 提交插件

1. 在作者仓库运行 VNForge MDK 的 `--plugin-verify`，将生成的原始 ZIP 上传到对应版本的 Release。MDK 会输出实际字节数、SHA-256 和注册表记录。不要使用平台自动打包的源码 ZIP。
2. 参照 [psb-emote.json](manifests/psb-emote.json)，把 MDK 记录保存为 `manifests/<id>.json`，补齐作者、主页、许可证、标签和变更说明。新投稿使用 `community`。更新时只追加版本；版本、地址、摘要、字节数、最低 API 和变更说明一经合并即冻结。
3. 提交只改清单的 PR，可同时提交多个插件。维护者核对作者身份、代码来源、二进制分发许可及发布位置。审核通过后合并，索引由 CI 生成。作者不提交 ZIP，也不编辑 `dist/index.json`。

ID 使用 2 至 64 个小写 ASCII 字母、数字、下划线或连字符，首字符为字母或数字，排除 Windows 设备名。版本遵循 MDK 格式；客户端按数字段降序比较，不能有两个比较结果相同的版本。最低 API 写作 `主版本.次版本`，允许为未来宿主发布；客户端负责判断能否安装。每个版本必须显式填写清单中的六个字段，`changelog` 可为空字符串。

## 本地验证

在仓库根目录运行；注册表脚本和常规测试只需 Python 3.13 标准库。在 Linux 上用 `python3.13` 替代 `py -3.13`。

```powershell
py -3.13 -B scripts/validate.py
py -3.13 -B scripts/validate.py --packages E:/Project/vnforge-psb-emote/dist
py -3.13 -B scripts/validate.py --online
py -3.13 -B scripts/build_index.py
py -3.13 -B -m unittest discover -s tests -v
```

第一条只查清单。第二条从指定目录读取每个版本的 `<id>-v<version>.zip`，缺包即失败。第三条直接下载远端资产，404、网络错误或字节不符都会失败。给校验器附加 `--base <基线提交> --head <候选合并提交>` 时，按 Git 对象审查差异、检查整个候选索引，并校验所有变动清单里的每个版本；工作目录中未提交的文件不能替代候选内容。构建命令只做静态校验，生成本地预览，不能作为在线校验通过的证据。

要复现实机安装测试，在装有 VNForge 自身依赖的 Python 3.13 环境中运行：

```powershell
$env:VNFORGE_SOURCE = 'E:/Project/VNForge'
$env:VNFORGE_PSB_ZIP = 'E:/Project/vnforge-psb-emote/dist/psb-emote-v0.1.1.zip'
py -3.13 -B -m unittest discover -s tests -v
```

测试先用真实客户端打开生成的索引，再仅在临时索引中替换下载地址为原始本地 ZIP 的文件 URI。安装目录和设置目录都指向临时位置；测试检查兼容排序、已启用的解码器，以及摘要错误时原安装保持完整。常规 CI 没有这两个外部仓库，会明确跳过该项。

## 审核和发布

[PR 工作流](.github/workflows/review.yml) 运行目标基线的脚本，仅读取候选合并的 Git 对象，不检出 PR 代码，不导入或运行插件。它核对合并提交的两个父提交，以 PR 作者账号及来源仓库判断维护者身份，不使用提交作者、PR 标签或重跑者身份。社区 PR 只能改清单，不能改受保护等级的记录。现有记录的作者、主页及新包的发布位置发生变化时需要维护者审查；GitHub Release 按所有者和仓库区分，其他 HTTPS 托管只接受原地址中版本号的替换，不能仅凭共享 CDN 域名认定发布者。只有注册表所有者从本仓库发起的 PR 能标记 `verified` 或 `official`。维护者同样不能通过投稿改写历史或手填索引。

下载限公开 DNS 名称的 HTTPS 443 端口，忽略环境代理，不带凭据。每次跳转均重新检查地址，最多五次；连接直接使用已检查的公网 IP，TLS 验证原主机名。流式检查实际大小和 SHA-256。ZIP 上限 256 MiB，展开总量上限 512 MiB、最多 8192 项，支持常规 Stored/Deflate 包。检查所有文件的 CRC、路径、Windows 名称冲突和入口文件，不解压执行。包内仅接受根目录或单一顶层目录的 `plugin.json`，其 `id/version/runtime/min_api` 必须逐项匹配。校验能发现发布后换包，不能证明作者首次提交的程序行为安全。

[发布工作流](.github/workflows/publish.yml) 在 `main` 更新或手动运行时重新验证全部远端资产。全部成功后，独立作业只提交 `dist/index.json`；内容相同时不提交，不强推。索引按 ID 排序，版本按宿主规则降序，固定键序、两空格缩进、UTF-8 无 BOM、LF 换行，最大 16 MiB。首次推送源码时不带本地预览。作者仓上传 Release 不会触发另一个仓库的工作流；上传后在注册表 Actions 中运行 **Publish registry index → Run workflow → main**，或等下一次合并。

首次启用 GitHub 时：

1. 开启 Actions。普通仓库可用工作流的 `GITHUB_TOKEN` 写状态和生成索引。要强制 PR 审查并允许自动提交，在注册表安装专用 GitHub App，仅授予本仓库 Contents 和 Commit statuses 的写权限。在 `registry-publication` 环境配置变量 `REGISTRY_APP_ID` 和秘密 `REGISTRY_APP_PRIVATE_KEY`，限制环境仅服务 `main`。报告作业只请求状态权限；发布作业只请求内容权限。
2. 在 `main` 的规则集中要求 PR、维护者审查、新提交撤销旧批准、分支与基线同步；禁止强推和删除。将 `registry/validated` 设为必需状态，指定专用 App 为唯一认可的报告来源。首次可先用正常 PR 产生一次状态供选择。仅给该 App 绕过生成索引所需的推送限制；单给 `contents: write` 不会绕过分支保护。
3. 远端资产必须公开且与记录逐字节一致。在线校验失败时，不会创建或覆盖公开索引。若发布期间 `main` 已前进，旧提交无法快进推送，由新基线重新验证和发布。
