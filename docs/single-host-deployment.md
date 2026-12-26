# MVP 单机部署

面向单个使用者和一台可信 Linux 主机。Rust API 在一个端口提供生产 Web、`/health` 和 `/v1/`，使用本机 rootless Docker 启动独立的 CAD 容器。只需对话建模用 `managed`。有 Bambu Studio CLI 和配套预设、需要切片时用 `run`。两者默认使用各自的数据目录。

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

启动器使用本机已有的 `marker-agent:local` 镜像。已有同版安装时，可指定 `MARKER_API_BIN`、`MARKER_WEB_DIR`、`MARKER_CAD_PYTHON` 和 `MARKER_AGENT_IMAGE`。Docker 端点可用 `MARKER_DOCKER_SOCKET=/run/user/$(id -u)/docker.sock` 指定。API 直接使用当前用户的本机 rootless 端点，拒绝普通 rootful daemon。无需给 API 容器挂载 socket。源码协调和 CAD 执行分属独立容器，都没有 Docker socket。请勿在已有单 Worker Compose 上开启任意源码执行。

看到 `LISTENING` 后打开 `http://127.0.0.1:3000`。启动器仅提示如何在本机查看访问口令。默认口令文件为 `${XDG_CONFIG_HOME:-$HOME/.config}/marker/managed-access`，首次创建后复用。也可以用 `MARKER_PROVIDER_ACCESS_FILE` 指向已有私密口令文件，放在仓库、Web 和数据目录以外。该口令只解锁模型设置和发送权限，不能代替整站登录。仅使用回环地址。

在「模型设置」解锁，配置支持 Responses 工具调用的 HTTPS 服务并允许发送源码片段。在空白项目中发送「做一块 72 × 32 × 6 mm 固定板，以左下角为原点，在 (18,16) 和 (54,16) 各打一个直径 8 mm 的通孔」。从完成的消息打开预览或下载可编辑 FCStd。修改时先打开目标版本。[支持范围与模型设置](../deploy/provider.md#受管项目的源码修改)

按 Ctrl+C 停止。默认数据在 `${XDG_DATA_HOME:-$HOME/.local/share}/marker/managed`，下次用相同目录启动即可保留项目。模型配置只驻内存，重启后需重新设置。此模式不使用切片器，拒绝同时开启离线回放或本地首件决策程序。

## 第一次启动

以下为带切片器的完整工具链。

准备 Rust 1.96、C 编译器、Node.js 20.19+ 或 22.12+、Python 3.12、PATH 上的 Git CLI 和可访问的本机 rootless Docker。用普通用户在仓库根目录运行。把示例里的 Bambu 路径换成实际安装路径。验收使用 02.09.02.62 发行版及其 BBL 预设。[Docker rootless 安装说明](https://docs.docker.com/engine/security/rootless/)

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r cad_samples/requirements.txt

export BAMBU_STUDIO=/path/to/BambuStudio/bin/bambu-studio
export BAMBU_PROFILES=/path/to/BambuStudio/resources/profiles/BBL
./deploy/workbench build
./deploy/workbench run
```

看到 `LISTENING http://127.0.0.1:3000` 后打开该地址。启动器保持在前台，`build` 构建 Rust release 程序、Vite 生产资产和本地 Agent 镜像。平时用 `run` 重新启动即可。Web 的站点根固定为 `/`，源目录和数据目录是独立配置。

仅在需要公开 A/B 样件时，在另一个终端使用相同的地址和数据目录配置运行：

```sh
./deploy/workbench seed
```

样件入口会写到数据目录的 `workbench-sessions.json`，重复导入会复用已经建立的样件会话。打开 B 的「参数」草稿可实测孔深，也可从对话执行模型审批和切片。确认切片后，可分别正式发布本地 3MF 或加入本机待打印队列。已有会话可用 `/?session=<会话 UUID>` 直接打开，或加入该目录中的会话清单。导入命令会保留已有的非样件清单。 [本地发布复现](local-release-validation.md)

已知会话的成功切片卡片从服务端持久目录读取；刷新或使用新的浏览器上下文时，不需要恢复 `slice-jobs-v1` 本地偏好。用户仍通过原“打开切片结果”卡片及盘按钮查看，打开时核对原归档摘要。目录仅恢复 `ready` 作业，UUID 排序不代表创建先后；没有会话清单时仍须使用已有会话 URL，不自动发现全部会话。

### 复用编译物的默认无模型冷启动

已有与当前源码对应的 `target/release/marker-api` 和生产 Web dist 时，可以仅运行 `run`，无需重复 `build`、安装依赖或构建镜像。启动器固定读取仓库的 `target/release/marker-api`；`MARKER_WEB_DIR` 可以指向已核对的生产 dist。运行仍需要 PATH 上的 Python 3、Git、Docker CLI，可访问的 rootless daemon、真实兼容的主 CAD/Agent release 镜像、能导入 CadQuery 的 CAD Python，以及下面的 Bambu 预检依赖。编译工具链属于 `build` 要求，不是复用编译物时的启动步骤。

把以下路径替换为已存在的运行层，使用独立、较短的绝对数据路径。显式取消回放与首件决策配置，避免继承另一轮测试的 opt-in；默认启动不提供模型 provider，也不要求模型 API key。

```sh
export MARKER_DATA_DIR=/path/to/short/new-marker-data
export MARKER_BIND=127.0.0.1:3000
export MARKER_URL=http://127.0.0.1:3000
export MARKER_WEB_DIR=/path/to/production-dist
export MARKER_CAD_PYTHON=/path/to/existing/cad-python
export MARKER_DOCKER_SOCKET=/path/to/rootless/docker.sock
export MARKER_AGENT_IMAGE=marker-agent:release
export BAMBU_STUDIO=/path/to/real-bambu-studio-or-runtime-wrapper
export BAMBU_PROFILES=/path/to/same-release/resources/profiles/BBL
unset MARKER_SCRIPTED_REPLAY MARKER_INITIAL_PROJECT_DECISION MARKER_SOURCE_AGENT_IMAGE
./deploy/workbench run
```

`MARKER_AGENT_IMAGE` 应替换为实际可用、已核对兼容的 release 镜像标签或 ID。独立 source-agent 镜像只包含源码协调执行能力，不能把它当成主 CAD release 镜像；需要时通过下列显式选项单独配置。默认冷启动的镜像/挂载探针通过，不代表已执行建模任务。

Bambu 预检必须实际运行官方 CLI 的 `--help`，并读取同一发行版的 H2C 0.4 mm、PETG Basic、0.20 mm Standard 三组预设及其继承配置。即使此次不切片，正式启动入口仍需要这些依赖。如果宿主缺少该发行版所需动态库，而复用已有独立缓存 Ubuntu 24 运行环境的 wrapper，应明确记录所用 runtime、官方 CLI 与预设来源；这种预检不等于在宿主原生安装完成，也不等于真实切片通过。无需为了这次最小启动另装宿主依赖或重建该 runtime。

就绪后，在另一个终端沿用相同的连接和数据目录配置，通过正式 import 入口导入**已经生成**的公开合成根快照及源码清单：

```sh
./deploy/workbench import /path/to/public-root/snapshot \
  --source /path/to/public-root/source --name "冷启动核对"
```

这只校验并归档既有字节，不执行 `model.py`，不能计为一次 CAD 构建。保持一份导入版本即可核对基本历史入口。随后按[停止、备份与恢复](#停止备份与恢复)正常停止，保留同一个 `MARKER_DATA_DIR` 和运行配置，再执行 `./deploy/workbench run`；从原会话清单核对同一会话、预览和资产，不重复导入来代替重启恢复。

## 配置与启动检查

| 配置 | 默认值与用途 |
| --- | --- |
| `MARKER_DATA_DIR` | `run`、`seed` 和 `import` 默认用 `./data/workbench`，`managed` 默认使用上述用户数据目录。导入时明确指定相同的目录。 |
| `MARKER_BIND` | `127.0.0.1:3000`，一个本机 HTTP 监听。 |
| `MARKER_WEB_DIR` | `./web/dist`，已构建的 `index.html` 和 `assets/`。 |
| `MARKER_CAD_PYTHON` | `./.venv/bin/python`，能从仓库导入 CadQuery 和 CAD 查询模块的解释器。 |
| `MARKER_AGENT_IMAGE` | `marker-agent:local`，由 `build` 生成，`run` 和 `managed` 复用。 |
| `MARKER_SOURCE_AGENT_IMAGE` | 默认未设置，源码协调程序沿用主镜像。可选的兼容 source-agent 镜像标签或 ID，透传 API `--source-agent-image`。`managed` 可独立指定，`run` 需开启回放。API 启动时在同一个 rootless Docker 中解析并固定镜像 ID，缺失会报错。此选项不替换 `MARKER_AGENT_IMAGE` 的真实 CAD runner，也不自动构建或下载镜像。 |
| `MARKER_SCRIPTED_REPLAY` | 默认关闭。仅 `run` 可设为 `1` 开启本机回放。 |
| `MARKER_INITIAL_PROJECT_DECISION` | 仅供 `run` 离线回放使用的可选管理员决策程序。受管模型首件无需该程序。 |
| `MARKER_DOCKER_SOCKET` | `$XDG_RUNTIME_DIR/docker.sock`，未设置运行时目录时检查 `/var/run/docker.sock`。必要时显式提供本机 rootless socket。 |
| `BAMBU_STUDIO`、`BAMBU_PROFILES` | 仅 `run` 必填。宿主机可执行 CLI 与同发行版的 `resources/profiles/BBL`。允许用本机包装脚本提供该 CLI 自带的动态库路径。 |
| `MARKER_BUILD_CA` | 可选。需要代理 CA 时，把信任链作为 BuildKit secret 提供给镜像构建。 |
| `MARKER_URL` | 可选。公开样件导入目标，默认用监听地址构造 URL。 |

相对文件路径以仓库根目录为准。仅 `run` 的切片器启动检查运行无交互的 CLI 帮助并解析 H2C 0.4 mm、PETG Basic 和 0.20 mm Standard 的预设继承。API 在就绪前检查 Web 构建、CAD Python、rootless daemon、Agent 镜像和实际挂载权限。若遇到 Unix socket 路径过长，将数据目录放在较短的路径下。若挂载检查失败，确认 API 和 rootless daemon 属于预期用户，并能访问数据目录。启动探针采用容器实际看到的 UID/GID，兼容宿主用户映射为容器 UID 0 的方式。Agent 自己没有 Docker socket，只有本次工作目录及 API 分配的受限通信 socket。[Docker UID/GID 映射](https://docs.docker.com/engine/security/rootless/uid-gid-mapping)

API 面向可信单机使用，缺少内建身份验证和权限控制，请勿直接暴露到公网。工作台用 Web Crypto 核对 GLB、几何索引和切片文件的 SHA-256。本机用 loopback 的 HTTP 地址。跨设备时让可信反代在固定站点根 `/` 提供客户端信任的 HTTPS，并在反代或私人网络上限制访问。普通局域网 HTTP 会显示安全来源提示。 [Web Crypto](https://www.w3.org/TR/webcrypto/#crypto-interface) · [安全来源](https://www.w3.org/TR/secure-contexts/#is-origin-trustworthy)

### 可选的本地首件决策程序

首件决策默认关闭；回放开关不会自动选择决策程序。管理员可在启动时显式配置：

```sh
export MARKER_SCRIPTED_REPLAY=1
export MARKER_INITIAL_PROJECT_DECISION=/absolute/path/to/trusted-initial-project-decision
./deploy/workbench run
```

路径相对仓库根目录解析，允许空格。程序必须是当前启动用户可读、可执行的普通文件；API 另校验解析后的 UTF-8 路径且不含逗号。启动器透传已有 `--initial-project-decision` 参数。缺失回放开关或程序缺失、不可读、不可执行时，启动失败并显示原因。未设置或置空该变量后重启即关闭首件决策；不会将普通空会话消息当成首件执行，也不改变已显式启用的既有模型源码入口。

HTTP 消息不能提供或替换程序路径。API 将管理员选择的文件只读挂载到协调 Agent；程序在无网络的容器内通过标准输入/输出交换观察与决策，所需解释器及依赖必须已包含在 Agent 镜像中。宿主文件检查通过不代表容器一定能执行；程序退出失败、超时或输出非法会使尝试报告失败，不能据此声称已生成模型。此接线不提供真实模型服务、API key 或默认 provider；本地测试替身只响应固定的合成消息。

同一启动配置支持两个分支：无归档模型的会话经首件决策追问、补答并创建根快照；已有模型的消息仍须冻结明确的源码目标及本轮勾选标注，沿用原源码工具循环和四孔范围校验。首件启用后的空会话纯文字会创建规划尝试，程序返回 `no_action` 时完成该尝试而无 CAD 或候选。首件未启用时保留旧分类：开启源码执行的普通闲聊为 `no_action`，命中改模意图的空目标仍返回 `422 source_target_required`。没有公共首件结构化路由，外部原始 goal 不能绕过 opt-in。首件决策协议见 [Agent 工具](agent-tools.md#首件对话决策)。运行 `python3 tests/workbench_initial_project_config.py` 只检查默认关闭、显式配置、带空格路径和错误配置，使用临时参数记录器，不启动 API、CAD 或切片。[对应 API 契约](api-contract.md)

## 停止、备份与恢复

在前台按 Ctrl+C，或向该 API 进程发送 SIGTERM，再等待进程退出。API 停止接收请求并清理自己启动的 Agent 和私有 socket。正在执行的 CAD 尝试标为失败，可从最后成功快照重新构建。若仍有切片子进程，正常关停会等待实际切片完成或超时。已确认的切片、正式发布及队列项持久化在 SQLite 中。

首件接入不启用重启后自动续跑。API 强杀后仍沿用精确 owner、容器 ID 与当前尝试的匹配结算：先持久标记可证明的中断尝试为 failed，再确认清理，完成后才提供服务。检查点保留不等于 failed 尝试可直接 `/resume`；新的建模要求应明确提交新请求。无对应容器证据的接收至启动窗口仍在此保证之外。[运行与恢复边界](architecture.md)

停机后备份整个 `MARKER_DATA_DIR`，包括 `state.sqlite3`、可能存在的 SQLite WAL、`model-sources/` 裸库和会话清单。恢复时复制到一个新的目录，令 `MARKER_DATA_DIR` 指向副本后再启动。SQLite 和 Git 要来自同一份停机备份。标签和草稿视图的浏览器偏好由同源浏览器存储保管。

同目录重启与从备份恢复是两个范围。前者不移动数据、不重建会话清单，也不证明后者可用。备份须等 API 及其受管工作完全停止后再复制整个目录，保留实际存在的 SQLite 主文件、`-wal`/`-shm` 等配套文件、全部 `model-sources/` 和 `workbench-sessions.json`；不要将不同时间的数据库、Git 和清单拼接成一份备份。恢复副本沿用对应编译物与配置重新启动，并单独核对恢复结果。

SQLite 主文件能打开不代表备份包含最新的逻辑状态；存在 WAL 时，只复制主文件可能遗漏尚未检查点写回的数据。恢复后须同时核对会话、版本、源码提交和归档资产，不以数据库文件可读代替配套备份验证。

升级到 schema 8 时，先用 `deploy/workbench run` 在停机备份的独立副本上试启动，再在原数据目录启动新版本。老版本 API 会拒绝 schema 8。如需回退，使用升级前同一数据目录的完整停机备份。旧候选与发布会保留既有身份。 [源 Git 升级与恢复](cad-source-git-validation.md) · [schema 7 合流迁移历史](combined-production-validation.md)

schema 9 加性新增动作环、淘汰统计和反馈归档三张表；它们及压缩包 BLOB 都在 `state.sqlite3` 中。升级前须完整停机备份，并先在独立副本核对迁移。旧 schema 8 二进制拒绝 schema 9，不能靠换回旧二进制或手改 `user_version` 回退；回退使用升级前 SQLite/WAL/SHM、Git 与清单同一时点的完整备份。

schema 10 加性新增 `feedback_captures`、`feedback_capture_files` 及不可变触发器；核心文件和导出包仍随 SQLite 一起备份。升级前完整停机备份，并先在独立副本核对迁移。旧 schema 9 二进制拒绝打开 v10；回退只能使用升级前同一时点的完整目录，不改写 `user_version` 或移除新表来降级。每份 capture 限 1 MiB、每份导出限 8 MiB；后续 schema 12 增加下述总体预算，仍须给数据库和临时空间留余量。

反馈包生成使用 GNU `/usr/bin/tar` 与 gzip。缺少打包能力时反馈创建返回可读的 `503 feedback_archive_unavailable`，不影响旧归档的只读读取；部署时需单独检查这些依赖，原 launcher 预检不覆盖反馈打包。

历史盘反馈只从既有 SQLite 切片归档读取，不要求为导出启动 Bambu、读取当前 profiles 或接触设备；沿用原备份边界。真实盘身份必须来自正式 API 切片归档，不能把独立 CLI 输出或历史摘要事后拼成 slice ID。

schema 11 加性新增不可变 `feedback_images`，PNG BLOB 与 capture/导出包都在 SQLite 中，无新目录或处理服务，沿用已锁定的 image PNG/JPEG 依赖。升级前停机整体备份 SQLite/WAL/SHM、Git 与资产；旧 schema 10 程序拒绝 v11，回退用升级前配套备份，不手改版本号。每 capture 图片最多 4 张/6 MiB，未选图片也占本机存储，导出仍限 8 MiB；总体预算遵守下段 schema 12 契约。

整体反馈预算候选进一步升级至 schema 12；默认 64 MiB，存于当前数据目录的 `feedback_budget_settings`，重启不传值时保留。正式 launcher 可用 `MARKER_FEEDBACK_STORAGE_BYTES=67108864 ./deploy/workbench run` 显式设置；对应原生 API 为 `marker-api --data-dir DIR --feedback-storage-bytes 67108864`。参数只接收正整数、最多 i64::MAX；不是请求字段。旧目录超出新预算仍能启动读取，但拒绝新增反馈。升级仍先停机整体备份 SQLite/WAL/SHM、Git 与资产；旧 v11 程序拒绝 v12，回退用升级前完整备份，不改版本号。

预算计实际反馈列字节并留每行额度，不等于 SQLite 页/索引/WAL、临时 tar 或全盘空间上限，不涵盖模型和其他业务。没有自动删附件/旧包、VACUUM 或后台回收；原动作环的既定淘汰不变。已有 v12 预算行缺失或未知计量时守住反馈新写，不自动当作空库。

## 导入已生成的完整 CAD 快照

在同一台机器启动工作台后，先用可信的 CAD 生产器导出既有 `cad-sample-snapshot/v1` 目录和对应的源文件清单目录。下面的入口创建新会话，并在冻结归档成功后登记到本机工作台。刷新工作台即可从版本历史打开，也可访问命令返回的 `workbench_path`。

```sh
./deploy/workbench import /path/to/snapshot --source /path/to/source --name "项目评审"
```

快照目录须包含 `manifest.json` 和清单列出的全部资产。源目录须包含 `inventory.json` 和其中列出的全部文件。路径相对调用者当前目录，工作台连接和数据目录沿用 `MARKER_URL`、`MARKER_BIND` 和 `MARKER_DATA_DIR`。命令只连接 loopback HTTP。源文件只作为归档资料提交，不运行其中的 Python。该入口适用于现有完整快照协议，暂不处理单独 STEP 或 FreeCAD 文件。

根快照应声明空基准。也可指定 `--session SESSION_ID` 导入到现有空会话。派生快照必须另给 `--base PREVIEW_ID`，使用该会话内与生产者清单相匹配的冻结 API 预览 ID。导入使用现有尝试围栏和完整快照校验，已有会话条目保留。服务明确拒绝归档时，相应尝试标记失败。若网络中断导致结果未知，先查该会话再决定是否重试。

公开验收使用合成双工件夹具。在配置好单机运行依赖、Playwright 和 Chromium 的干净检出中运行：

```sh
PYTHONPATH="$PWD:$PWD/web/scripts" "$MARKER_CAD_PYTHON" tests/snapshot_import_workbench.py \
  --scratch-parent "$SCRATCH_PARENT" --output "$OUTPUT"
```

## 独立归档评审试用

无需建模 Agent 或 Bambu 的单容器入口见根目录 `README-试用.md`、`Dockerfile.review` 和 `compose.review.yml`。API 的显式 `--review-only` 要求生产 Web 与真实 CAD 查询 Python，拒绝 Agent、回放、决策程序、Docker socket 与 Bambu 参数；默认完整模式的预检不变。该模式导入公开归档、保存标注并查询几何，不启用参数重建、AI 或切片。专用数据卷由评审启动器初始化，未知非空卷拒绝使用。
