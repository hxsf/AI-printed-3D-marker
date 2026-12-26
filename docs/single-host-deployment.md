# MVP 单机部署

面向单个使用者和一台可信 Linux 主机。Rust API 在同一端口提供 Web、`/health` 和 `/v1/`。`managed` 与 `run` 使用同一个受管建模入口，后者额外启用切片。仅需双容器 STEP 导入、归档复核和可选切片时，见[单 Worker 部署](compose-deployment.md)。

## 浏览器实时连接

要使用 HTTP/2 多流，在现有 HTTPS 入口通过 ALPN 协商 `h2`，让 Web 和 API 保持同源。对 `/v1/sessions/*/events/*` 禁用代理缓冲与缓存，允许长响应，读取超时建议至少 60 秒。代理保留原始 Host 和端口，并为 WS 降级转发 Upgrade。浏览器到代理和代理到 API 可分别协商协议。API 本身提供明文 HTTP，浏览器直连本机明文端口一般从 WS 开始。

浏览器在已协商 h2 或 h3 的入口先使用 HTTP 响应流，失败依次转 WS、SSE 和普通 GET。消息、补答与控制操作独立提交。无需额外启动流服务。[事件流接口](api-contract.md#会话事件流)

## 受管建模

### 下载 Actions 安装包

在含此改动的仓库中，打开 [Single-worker images](https://github.com/hxsf/AI-printed-3D-marker/actions/workflows/worker-stack-images.yml)，手动运行时仅选 `managed_bundle`，保持发布和切片关闭。在成功运行的 Artifacts 下载与目标提交对应的 `marker-managed-linux-amd64-<完整提交>-<运行次数>`。只使用自己信任的运行记录，核对摘要与提交。包内文件校验用于检查下载完整性，不能证明来源。

目标主机为 Debian 13 x86_64。需要 Git、系统 Python 3、Docker CLI、已启动的 [rootless Docker](https://docs.docker.com/engine/security/rootless/) 和 CAD 查询所需的系统库（包括 `libgl1 libglib2.0-0t64 libgomp1 libxrender1 libxext6`）。无需 Rust、Node、宿主 FreeCAD 或额外 pip 安装。将 ZIP 解压到当前用户可写、允许执行的新目录，在该目录运行：

```sh
bash managed
```

只校验下载文件可用 `bash managed --check`。首次启动按镜像 ID 导入随附的 Worker，核对提交和入口，从未启动的容器中取出同版宿主 API、Web、CAD 查询模块及 Python 3.12 环境。后续用相同命令启动。保留解压目录和镜像，升级另解压到新目录。数据、口令、端口和 Docker 端点沿用下方设置。该包固定程序和镜像，不使用外部程序路径覆盖。Actions 产物有保存期限，按需留存。这项构建开关不代表已有可用下载或 GHCR 发布。

### 源码工作区

在仓库根目录以普通用户启动。需要 Git、Python 3.12、Docker CLI、本机 [rootless Docker](https://docs.docker.com/engine/security/rootless/) 和配套的 API、生产 Web、CAD Python 环境及 Agent 镜像。已有这些产物时只需最后一条命令。从源码准备时，还需 Rust 1.96、C 编译器及 Node.js 20.19+ 或 22.12+。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r cad_samples/requirements.txt
./deploy/workbench build
./deploy/workbench managed
```

启动器使用本机已有的 `marker-agent:local` 镜像。已有同版安装时，可指定 `MARKER_API_BIN`、`MARKER_WEB_DIR`、`MARKER_CAD_PYTHON` 和 `MARKER_AGENT_IMAGE`。源码协调容器默认复用该镜像，也可指定 `MARKER_SOURCE_AGENT_IMAGE`。Docker 端点可用 `MARKER_DOCKER_SOCKET=/run/user/$(id -u)/docker.sock` 指定。API 直接使用当前用户的本机 rootless 端点，拒绝普通 rootful daemon。无需给 API 容器挂载 socket。源码协调和 CAD 执行分属独立容器，都没有 Docker socket。请勿在已有单 Worker Compose 上开启任意源码执行。

看到 `LISTENING` 后打开 `http://127.0.0.1:3000`。启动器仅提示如何在本机查看访问口令。默认口令文件为 `${XDG_CONFIG_HOME:-$HOME/.config}/marker/managed-access`，首次创建后复用。也可以用 `MARKER_PROVIDER_ACCESS_FILE` 指向已有私密口令文件，放在仓库、Web 和数据目录以外。该口令用于解锁模型设置、受管请求、文件构建与参数写入，不能代替整站登录。仅使用回环地址。

在「模型设置」解锁并配置支持 Responses 工具调用的 HTTPS 服务，明确授权分享必要源码。新建项目后发送建模要求。现有项目须先选定同一会话的归档版本，按需勾选标注。导入文件见[对话文件回执](api-contract.md#对话文件回执)。

按 Ctrl+C 停止。默认数据在 `${XDG_DATA_HOME:-$HOME/.local/share}/marker/managed`，下次用相同目录启动即可保留项目。模型配置只驻内存，重启后需重新设置。此模式不使用切片器，拒绝同时开启离线回放或本地首件决策程序。

### 同时启用本机切片

源码工作区使用 `./deploy/workbench run`。它使用同一个工作台口令与受管模型设置，另须设置 `BAMBU_STUDIO` 为已安装的 CLI、`BAMBU_PROFILES` 为同版本的 `resources/profiles/BBL` 目录。启动前核对 H2C 0.4 mm、PETG Basic、0.20 mm Standard 预设。切片须用户明确批准归档版本。

## 配置与启动检查

| 配置 | 默认值与用途 |
| --- | --- |
| `MARKER_DATA_DIR` | `managed` 默认使用上述用户目录。`run` 和 `import` 默认使用 `./data/workbench`。需要查看同一归档时须显式指向同一目录，停止旧 API 后再切换。 |
| `MARKER_BIND` | `127.0.0.1:3000`，一个本机 HTTP 监听。 |
| `MARKER_WEB_DIR` | `./web/dist`，已构建的 `index.html` 和 `assets/`。 |
| `MARKER_CAD_PYTHON` | `./.venv/bin/python`，能从仓库导入 CadQuery 和 CAD 查询模块的解释器。 |
| `MARKER_AGENT_IMAGE` | `marker-agent:local`，由 `build` 生成。 |
| `MARKER_DOCKER_SOCKET` | `$XDG_RUNTIME_DIR/docker.sock`，未设置运行时目录时检查 `/var/run/docker.sock`。必要时显式提供本机 rootless socket。 |
| `MARKER_BUILD_CA` | 可选。需要代理 CA 时，把信任链作为 BuildKit secret 提供给镜像构建。 |

API 在就绪前检查 Web、CAD Python、rootless daemon、Agent 镜像与实际挂载权限。Unix socket 路径过长时使用较短的数据目录。工作台口令保护受管操作，不提供多用户隔离。保持回环监听，不直接暴露到公网。

## 停止、备份与恢复

在前台按 Ctrl+C，或向该 API 进程发送 SIGTERM，再等待进程退出。API 停止接收请求并清理自己启动的 Agent 和私有 socket。正在执行的 CAD 尝试标为失败，可从最后成功快照重新构建。若仍有切片子进程，正常关停会等待实际切片完成或超时。已确认的切片、正式发布及队列项持久化在 SQLite 中。

首件接入不启用重启后自动续跑。API 强杀后仍沿用精确 owner、容器 ID 与当前尝试的匹配结算：先持久标记可证明的中断尝试为 failed，再确认清理，完成后才提供服务。检查点保留不等于 failed 尝试可直接 `/resume`；新的建模要求应明确提交新请求。无对应容器证据的接收至启动窗口仍在此保证之外。[运行与恢复边界](architecture.md)

停机后备份整个 `MARKER_DATA_DIR`，包括 `state.sqlite3`、可能存在的 SQLite WAL、`model-sources/` 裸库和会话清单。恢复时复制到一个新的目录，令 `MARKER_DATA_DIR` 指向副本后再启动。SQLite 和 Git 要来自同一份停机备份。标签和草稿视图的浏览器偏好由同源浏览器存储保管。

SQLite 主文件能打开不代表备份包含最新的逻辑状态；存在 WAL 时，只复制主文件可能遗漏尚未检查点写回的数据。恢复后须同时核对会话、版本、源码提交和归档资产，不以数据库文件可读代替配套备份验证。

反馈包生成使用 GNU `/usr/bin/tar` 与 gzip。缺少打包能力时反馈创建返回可读的 `503 feedback_archive_unavailable`，不影响旧归档的只读读取；部署时需单独检查这些依赖，原 launcher 预检不覆盖反馈打包。

历史盘反馈只从既有 SQLite 切片归档读取，不要求为导出启动 Bambu、读取当前 profiles 或接触设备；沿用原备份边界。真实盘身份必须来自正式 API 切片归档，不能把独立 CLI 输出或历史摘要事后拼成 slice ID。

用 `MARKER_FEEDBACK_STORAGE_BYTES` 设置[反馈持久化预算](api-contract.md#数据目录整体反馈写入预算)。升级前保存完整停机备份，回退时恢复配套的数据和程序。

## 导入已生成的完整 CAD 快照

在同一台机器启动工作台并核对 `MARKER_DATA_DIR` 和 `MARKER_URL` 后，先用可信的 CAD 生产器导出既有 `cad-sample-snapshot/v1` 目录和对应的源文件清单目录。下面的入口创建新会话，并在冻结归档成功后登记到本机工作台。刷新工作台即可从版本历史打开，也可访问命令返回的 `workbench_path`。

```sh
./deploy/workbench import /path/to/snapshot --source /path/to/source --name "项目评审"
```

快照目录须包含 `manifest.json` 和清单列出的全部资产。源目录须包含 `inventory.json` 和其中列出的全部文件。路径相对调用者当前目录，工作台连接和数据目录沿用 `MARKER_URL`、`MARKER_BIND` 和 `MARKER_DATA_DIR`。命令只连接 loopback HTTP。源文件只作为归档资料提交，不运行其中的 Python。该入口适用于现有完整快照协议，暂不处理单独 STEP 或 FreeCAD 文件。

根快照应声明空基准。也可指定 `--session SESSION_ID` 导入到现有空会话。派生快照必须另给 `--base PREVIEW_ID`，使用该会话内与生产者清单相匹配的冻结 API 预览 ID。导入使用现有尝试围栏和完整快照校验，已有会话条目保留。服务明确拒绝归档时，相应尝试标记失败。若网络中断导致结果未知，先查该会话再决定是否重试。
