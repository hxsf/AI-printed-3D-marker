# MVP 单机部署

生产候选合并了 [#42 的单机入口](https://github.com/hxsf/AI-printed-3D-marker/commit/7c1899eb71e5457c262667ce79bac82bc0f4041a) 和 [#41 的全量前端](https://github.com/hxsf/AI-printed-3D-marker/commit/d21dba59056fcb2ded60ffabb8d4d7ec2174c839)。检出候选后，本页两条 `build`、`run` 命令包含所需的全部项目构建和启动步骤。

面向一台可信 Linux 主机和单个使用者。Rust API 在一个端口提供生产 Web、`/health` 和 `/v1/`。SQLite、CAD 快照、切片确认与本机待打印队列落在同一数据目录。CAD Agent 由 API 在 rootless Docker 中按会话启动。Bambu Studio CLI 和配套预设由操作者在宿主机安装。[Issue #40](https://github.com/hxsf/AI-printed-3D-marker/issues/40)

## 第一次启动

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

## 配置与启动检查

| 配置 | 默认值与用途 |
| --- | --- |
| `MARKER_DATA_DIR` | `./data/workbench`，SQLite、会话清单和工作目录所在位置。 |
| `MARKER_BIND` | `127.0.0.1:3000`，一个本机 HTTP 监听。 |
| `MARKER_WEB_DIR` | `./web/dist`，已构建的 `index.html` 和 `assets/`。 |
| `MARKER_CAD_PYTHON` | `./.venv/bin/python`，能从仓库导入 CadQuery 和 CAD 查询模块的解释器。 |
| `MARKER_AGENT_IMAGE` | `marker-agent:local`，同一个 `build` 生成且由 `run` 使用的镜像标签。 |
| `MARKER_DOCKER_SOCKET` | `$XDG_RUNTIME_DIR/docker.sock`，未设置运行时目录时检查 `/var/run/docker.sock`。必要时显式提供本机 rootless socket。 |
| `BAMBU_STUDIO`、`BAMBU_PROFILES` | 必填。宿主机可执行 CLI 与同发行版的 `resources/profiles/BBL`。允许用本机包装脚本提供该 CLI 自带的动态库路径。 |
| `MARKER_BUILD_CA` | 可选。需要代理 CA 时，把信任链作为 BuildKit secret 提供给镜像构建。 |
| `MARKER_URL` | 可选。公开样件导入目标，默认用监听地址构造 URL。 |

相对文件路径以仓库根目录为准。切片器启动检查运行无交互的 CLI 帮助并解析 H2C 0.4 mm、PETG Basic 和 0.20 mm Standard 的预设继承。API 在就绪前检查 Web 构建、CAD Python、rootless daemon、Agent 镜像和实际挂载权限。若遇到 Unix socket 路径过长，将数据目录放在较短的路径下。若挂载检查失败，确认 API 和 rootless daemon 属于预期用户，并能访问数据目录。启动探针采用容器实际看到的 UID/GID，兼容宿主用户映射为容器 UID 0 的方式。Agent 自己没有 Docker socket，只有本次工作目录及 API 分配的受限通信 socket。[Docker UID/GID 映射](https://docs.docker.com/engine/security/rootless/uid-gid-mapping)

API 面向可信单机使用，缺少内建身份验证和权限控制，请勿直接暴露到公网。工作台用 Web Crypto 核对 GLB、几何索引和切片文件的 SHA-256。本机用 loopback 的 HTTP 地址。跨设备时让可信反代在固定站点根 `/` 提供客户端信任的 HTTPS，并在反代或私人网络上限制访问。普通局域网 HTTP 会显示安全来源提示。 [Web Crypto](https://www.w3.org/TR/webcrypto/#crypto-interface) · [安全来源](https://www.w3.org/TR/secure-contexts/#is-origin-trustworthy)

## 停止、备份与恢复

在前台按 Ctrl+C，或向该 API 进程发送 SIGTERM，再等待进程退出。API 停止接收请求并清理自己启动的 Agent 和私有 socket。正在执行的 CAD 尝试标为失败，可从最后成功快照重新构建。若仍有切片子进程，正常关停会等待实际切片完成或超时。已确认的切片、正式发布及队列项持久化在 SQLite 中。

停机后备份整个 `MARKER_DATA_DIR`，包括 `state.sqlite3`、可能存在的 SQLite WAL、`model-sources/` 裸库和会话清单。恢复时复制到一个新的目录，令 `MARKER_DATA_DIR` 指向副本后再启动。SQLite 和 Git 要来自同一份停机备份。标签和草稿视图的浏览器偏好由同源浏览器存储保管。

升级到 schema 8 时，先用 `deploy/workbench run` 在停机备份的独立副本上试启动，再在原数据目录启动新版本。老版本 API 会拒绝 schema 8。如需回退，使用升级前同一数据目录的完整停机备份。旧候选与发布会保留既有身份。 [源 Git 升级与恢复](cad-source-git-validation.md) · [schema 7 合流迁移历史](combined-production-validation.md)

## 云端冷启动验收

本轮从没有 `target/` 和 `web/node_modules/` 的独立检出执行上述发行构建。复跑时使用同一检出的 `build` 产物，并在验收 Python 中安装 Playwright。验收脚本为每次运行新建独立 SQLite 目录。从公开 B 样件的参数草稿真实重建 2.40 mm 候选，在 Chromium 量取同一版的 Ø7.00 mm 和 Y=18 mm 剖面的 2.40 mm，再从该草稿进入 H2C 双盘切片、确认与本机入队。重启后重新回放两盘。随后停止服务，把整个测试数据目录复制到独立路径，用副本启动并核对原队列 ID、原切片凭证及 19 份归档的 SHA-256。

```sh
.venv/bin/python -m pip install playwright
.venv/bin/python tests/single_host_deployment.py --output /tmp/marker-deployment-evidence
```

若 Docker 只能访问工作区内的绑定路径，可用 `--scratch-parent` 选一个宿主机可见且较短的目录。可额外传入 `--lan-ip` 加测验收机隔离的私有 IPv4 上的普通 HTTP。受管云测试提供了该私有地址。验收需要已安装的 Chromium，也可用 `--chromium` 指定路径。

[合流冷启动、重启和备份恢复证据](evidence/production-mvp.json) · [同版 CAD 测量](evidence/production-mvp-cad.png) · [双盘切片与队列](evidence/production-mvp-slice.png) · [#42 单机基线证据](evidence/single-host-deployment.json)

统一候选的 schema 7 迁移、受管容器补充材料与正式发布见[合流验收](combined-production-validation.md)。

本次在项目 Linux 云环境实测，尚未在用户机器、用户的 HTTPS 反代或实体设备上验证。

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
