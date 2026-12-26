# AI-printed-3D-marker

面向 3D 打印建模的 B/S 工作台。用户在浏览器里选版本、标注和预览，模型通过 [CAD 工具](docs/agent-tools.md#受管对话的工具粒度)读取同一版的几何与源码。可以直接说要改哪里，看到模型回复与工具进度，在追问中补充尺寸或选区，再审阅父子版本的实际变化。

**当前阶段：单人自用 MVP。** 农场老板和顾客是同一个人，单机部署、浏览器使用。先跑通「标注 → 修改 → 验收 → 切片 → 待打印队列」，不承诺已实现这些功能。

- [工程路线图](ROADMAP.md)列出当前调用路径、代码缺口、改动顺序和交付条件。
- [MVP 范围与架构](docs/mvp.md)：已确定的产品与技术边界。
- [API 契约与验证](docs/api-contract.md)：模型预览、版本标注、执行隔离和 HTTP 示例。
- [M4 本机待打印队列验收](docs/m4-queue-validation.md)记录并发入队、重启下载、取消历史和归档错误。
- [M3 H2C 切片与确认验收](docs/m3-slice-validation.md)记录真实多盘作业、配置与产物追溯。
- [M2 受管理 Agent](docs/managed-agent-validation.md)记录 rootless Docker 启动和真实进程接替。
- [Agent 执行与归档](docs/agent-runtime.md)说明模型、API 和隔离运行器的职责。
- [M1 集成验证](docs/m1-integration-validation.md)：真实 CAD 样件、HTTP 和浏览器复跑记录。
- [协作规则](AGENTS.md)：贡献者和 Agent 如何推进任务。
- [CAD 样件与预览](docs/cad-samples.md)：成对样件、真实 GLB/STL、内核剖面、版本化面边索引与复跑命令。

## 单机启动工作台

**默认用 Docker Compose 启动项目建模。** 模型自主选择追问、查看几何、读取源码和提交构建。普通消息在未启用模型时只保存原文与附件。

根目录的 [Compose](docs/compose-deployment.md) 共用一套 Web 和 API，按项目启动 Agent Worker。模型调用、工具循环和 CAD 查询在项目 Worker 中完成，项目代码在同一镜像派生的无网容器中执行。建模会话与标注按项目和版本绑定，默认不共享跨项目记忆。

在 Linux 上使用同一个 rootless Docker 守护进程和 Compose 2.20.3 或更新版本。需要包含项目调度器的同一提交的 API 和 Worker 镜像。先核对发布记录，旧版镜像不会因更新仓库而具备这些能力。

```sh
export IMAGE_TAG=已发布配对镜像的40位提交SHA
export MARKER_DOCKER_SOCKET="$XDG_RUNTIME_DIR/docker.sock"
export DOCKER_HOST="unix://$MARKER_DOCKER_SOCKET"
docker compose up -d --no-build --wait
docker compose exec -T api cat /run/marker-auth/access
```

最后一行在本机显示工作台口令。打开 `http://127.0.0.1:3000`，在「模型设置」解锁并设置模型。不要把口令写进仓库或发给其他人。首次使用、备份和端口配置见[部署指南](docs/compose-deployment.md)。

### 同一项目少重复说明

在「模型设置」解锁，展开「建模约定与偏好」。把这个项目的材料、配合要求等写在「本项目约定」并保存，同项目新会话也能使用。需要跨项目复用时，单独保存「通用偏好」，再到需要的项目勾选「本项目使用通用偏好」并保存。新项目默认关闭。

发送后，消息下方标明本轮选入的来源。约定只是给模型的默认信息。用户当前明确要求优先，关键尺寸仍要核对实际几何。[设置、停用和清空](deploy/provider.md#建模约定与偏好)

### 在新会话试另一种做法

先解锁「模型设置」，打开有受管 FreeCAD 源码的会话。点同一项目名旁的「＋」，在「会话起点」选定修订。创建后点「构建独立首版」，就可以在新会话继续改。原会话的版本、对话、标注和审批保持原样。仅支持含单文件 `model.py` 的受管原生版本。[来源和权限](docs/project-sessions.md#以本项目选定的源码版本新建会话)

### 直接在宿主机启动

Debian 13 x86_64 可使用 [Actions 受管建模安装包](docs/single-host-deployment.md#下载-actions-安装包)。从对应提交生成的运行记录下载，解压后执行 `bash managed`，无需自己编译或构建镜像。

要从普通对话新建可编辑的 FreeCAD 工程，在已备好同版程序和镜像的 Linux 主机运行 `./deploy/workbench managed`，打开 `http://127.0.0.1:3000`。在「模型设置」解锁并配置模型，描述工件，完成后从消息下载 FCStd。打开历史预览再提修改，工作台从选定版本生成独立子版。此入口使用本机 rootless Docker 隔离执行源码，无需安装切片器。[启动条件和命令](docs/single-host-deployment.md#受管建模) · [模型设置与使用示例](deploy/provider.md#受管项目的源码修改)

已有工作台导出的 FreeCAD `model.py` 时，新建空白会话，在「模型设置」用工作台口令解锁，点回形针选择文件，再点「构建 FreeCAD 首版」。普通发送只保存附件。构建直接使用原源码，支持单个 UTF-8 文件，最多 64 KiB。打开完成的预览后可继续对话修改。[文件要求](deploy/provider.md#从-modelpy-开始)

也可以从已有的 [FCStd](deploy/provider.md#从现有-fcstd-开始) 建立独立会话。工作台按保存的实体读取几何，不执行文档里的宏。源码、标注和改模操作始终绑定到明确的修订。

### 仅导入、复核和切片

[API + Worker Compose](docs/compose-deployment.md) 支持显式导入 STEP、核对已有归档和可选的本机切片。两服务不接触宿主 Docker socket。需要对话建模时，使用根目录的 Compose 或上面的宿主机入口。

启用[本地 H2C 切片](docs/compose-deployment.md#可选的-worker-切片)后，可以审批正在查看的归档模型，确认切片并加入本机待打印队列。从队列可复核原版模型和每盘刀路。队列不会向打印机发送作业。

使用发布记录中同一完整提交的两份镜像启动。主分支源码更新不会自动更新已发布镜像。

```sh
export IMAGE_TAG=完整40位提交SHA
docker compose -f deploy/compose.yml up -d --no-build --pull always --wait
```

### 同时使用对话建模和本机切片

在 Linux 上准备项目 CAD 依赖、Git CLI、rootless Docker 和本机安装的 Bambu Studio。按[本机切片配置](docs/single-host-deployment.md#同时启用本机切片)设置 `BAMBU_STUDIO` 和 `BAMBU_PROFILES`，再在源码工作区运行以下命令。

```sh
./deploy/workbench build
./deploy/workbench run
```

使用浏览器打开 `http://127.0.0.1:3000/`。完整的配置、快照导入、停止和备份恢复步骤见[单机部署](docs/single-host-deployment.md)。

## 开发与 API

Rust API 归档 CAD 快照、标注、消息及其附件。新预览的 Python 和参数由 API 写入独立本地 Git 库，确认切片可按对应源 commit 和 SemVer 发布本地 3MF，也可单独加入待打印队列。工作台可查询原版几何、通过受管 Agent 提交和纠偏孔深编辑。 [源码与 3MF 联合验收](docs/cad-source-git-validation.md)

需要 Rust stable、C 编译器及 PATH 上的 Git CLI。`cargo test` 内的 HTTP 验收另需 Python 3。SQLite 随 Rust 依赖编译，不需要单独启动数据库服务。

```sh
cargo build --locked --bins
cargo run --bin marker-api -- --data-dir ./data --bind 127.0.0.1:3000
```

API 默认只监听本机，当前没有用户认证。保留 `data/` 即可在重启后读取同一批预览、资产、标注和 CAD 身份关联。A/B 导入、模型下载、标注与面/边解析步骤见 [API 契约](docs/api-contract.md)。快照依赖可信的本地 CAD producer；摘要校验的能力与限制见[快照校验](docs/snapshot-validation.md)。

```sh
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
```

`cargo test` 自动调用 HTTP 验收脚本，启动真实 API 与假 Agent 进程，使用临时目录和动态端口，覆盖 A/B 完整快照、混装拒绝、资产下载、面/边解析、旧执行晚到、数据库升级及重启读回。所需固定 CAD 数据已在仓库中；测试不需要 CadQuery 或 LLM 密钥，也不重新验证 CAD 几何语义或浏览器交互。CI 使用 Rust 1.96.0 运行上述检查。

长期方向：项目级隔离和受控的全局记忆、可复用零件库、独立上下文的多 Agent 复核、农场管理员维护机型/材料/工艺和模型配置、用户可选自带 API Key，以及按打印时间和耗材计费。它们不是首版交付承诺。
