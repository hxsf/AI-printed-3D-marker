# AI-printed-3D-marker

面向 3D 打印建模的 B/S 工作台。用户在浏览器里选版本、标注和预览，模型通过 [CAD 工具](docs/agent-tools.md#受管对话的工具粒度)读取同一版的几何与源码。可以直接说要改哪里，看到模型回复与工具进度，在追问中补充尺寸或选区，再审阅父子版本的实际变化。

**当前阶段：单人自用 MVP。** 农场老板和顾客是同一个人，单机部署、浏览器使用。先跑通「标注 → 修改 → 验收 → 切片 → 待打印队列」，不承诺已实现这些功能。

- [路线图](ROADMAP.md)：阶段目标、验收方式和进展。
- [MVP 范围与架构](docs/mvp.md)：已确定的产品与技术边界。
- [API 契约与验证](docs/api-contract.md)：模型预览、版本标注、执行隔离和 HTTP 示例。
- [M4 本机待打印队列验收](docs/m4-queue-validation.md)记录并发入队、重启下载、取消历史和归档错误。
- [M3 H2C 切片与确认验收](docs/m3-slice-validation.md)记录真实多盘作业、配置与产物追溯。
- [M2 受管理 Agent](docs/managed-agent-validation.md)记录 rootless Docker 启动和真实进程接替。
- [M2 Agent 验收](docs/m2-agent-validation.md)记录确定性 CAD 编辑、迟到拒绝和进程接替。
- [M1 集成验证](docs/m1-integration-validation.md)：真实 CAD 样件、HTTP 和浏览器复跑记录。
- [协作规则](AGENTS.md)：贡献者和 Agent 如何推进任务。
- [CAD 样件与预览](docs/cad-samples.md)：成对样件、真实 GLB/STL、内核剖面、版本化面边索引与复跑命令。

## 单机启动工作台

**受管建模**用于普通对话和可编辑的原生 FreeCAD 项目。**单 Worker** 用于内置配方。两种方式的执行权限不同。

Debian 13 x86_64 可使用 [Actions 受管建模安装包](docs/single-host-deployment.md#下载-actions-安装包)。从对应提交生成的运行记录下载，解压后执行 `bash managed`，无需自己编译或构建镜像。

要从普通对话新建可编辑的 FreeCAD 工程，在已备好同版程序和镜像的 Linux 主机运行 `./deploy/workbench managed`，打开 `http://127.0.0.1:3000`。在「模型设置」解锁并配置模型，描述工件，完成后从消息下载 FCStd。打开历史预览再提修改，工作台从选定版本生成独立子版。此入口使用本机 rootless Docker 隔离执行源码，无需安装切片器。[启动条件和命令](docs/single-host-deployment.md#受管建模) · [模型设置与使用示例](deploy/provider.md#受管项目的源码修改)

已有工作台导出的 FreeCAD `model.py` 时，新建空白会话，在「模型设置」用工作台口令解锁，点回形针选择文件，再点「构建 FreeCAD 首版」。普通发送只保存附件。构建直接使用原源码，支持单个 UTF-8 文件，最多 64 KiB。打开完成的预览后可继续对话修改。[文件要求](deploy/provider.md#从-modelpy-开始)

[API + Worker Compose 入口](docs/compose-deployment.md)将生产 Web 和持久状态交给 API，将内置 CAD 配方交给单 Worker。默认仅映射 localhost，使用两份独立数据卷，无 Docker socket、Bambu 或模型密钥。该模式不执行模型生成的 Python。

已解锁并启用[模型设置](deploy/provider.md)时，空白会话的普通文字交给模型决定是否调用方垫片或居中矩形盲槽板工具。缺尺寸时工作台只问缺项。模型需要支持 Responses 函数调用。

打开新版方垫片的预览后，可直接说「在这版上加两个直径 3 毫米的通孔，孔心在（−12，0）和（12，0）毫米，保留中心孔」。坐标以零件中心为原点。新消息会显示新增孔数，可审查两版差异并下载子版源码。

此源码版本的单 Worker 工作台可以直接制作方垫片，无需模型密钥或外部决策程序。新建空白项目，发送「做一个方垫片，边长40毫米，厚4毫米，中心开通孔」，看到孔径追问后回复「8毫米」。打开预览可核对尺寸，在消息下方可下载尺寸源码和模型源码。

在生成结果或「项目版本历史」中，点击对应版本的「下载修订 … 的 STEP」。工作台核对该版的归档清单和文件摘要后，保存为 `CAD-r修订号-归档ID.step`。在 FreeCAD 中选择「文件 → 打开」即可读取实体。STEP 不含原始建模历史，继续改参数时请在工作台打开相应版本。

打开刚生成的方垫片预览，直接发送「把边长改为46毫米」。无需模型密钥，工作台只改这一版的边长，保留孔径和厚度，生成独立子版。原消息和修改消息都可以下载对应版本的 STEP 和源码。要改孔径，先打开目标版本，再发送「把孔径改为 8.8 mm」。每条消息只改一项。Worker 预约前可点「取消排队」。

要做居中矩形盲槽板，在另一个空白项目的普通对话里发送「做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽」。等工作台询问槽深后，回复「4毫米」。打开消息下的预览，点「下载可编辑 FreeCAD 工程」可取得这次生成的 FCStd。需要同版 API 和带 FreeCAD 的 Worker。

启用模型后，打开想修改的盲槽板预览，发送「把这个盲槽再加深一点」，按追问回复「1.5 毫米」。也可以直接发「槽深改到 5.5 mm」。工作台将修改保存为独立子版，消息中显示父子修订、槽深变化和该版 FCStd 下载。当前支持单个矩形盲槽加深，底厚须大于 1 mm。

「参数」可以手调所选版声明的尺寸，包括公开 B 的孔深。旧归档只开放原有参数。增减量和需要确认的建议见[模型设置](deploy/provider.md)。

启用[本地 H2C 切片](docs/compose-deployment.md#宿主机浏览器验收)后，可以审批正在查看的归档模型，确认切片并加入本机待打印队列。从队列可只读复核原版模型和每盘刀路，即使当前候选已经改变。队列不会向打印机发送作业。

发布后使用同一完整 commit SHA 的两份镜像启动；本地源码构建使用文档中的显式 override。新增配置不表示镜像已经上传 GHCR。

```sh
export IMAGE_TAG=完整40位提交SHA
docker compose -f deploy/compose.yml up -d --no-build --pull always --wait
```

### 原完整工具链入口

在 Linux 上准备项目 CAD 依赖、Git CLI、rootless Docker 和本机安装的 Bambu Studio，再运行以下命令。

```sh
./deploy/workbench build
./deploy/workbench run
```

使用浏览器打开 `http://127.0.0.1:3000/`。完整的配置、样件导入、停止和备份恢复步骤见[单机部署](docs/single-host-deployment.md)。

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
