# AI-printed-3D-marker

面向 3D 打印农场的浏览器工作台。不会建模的用户也能通过对话、在模型上点选标注和预览，说明要改哪里；确认设计和切片结果后，把指定版本送入打印队列。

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

[API + Worker Compose 入口](docs/compose-deployment.md)将生产 Web 和持久状态交给 API，将 CAD 执行交给 Worker。默认仅映射 localhost，使用两份独立数据卷，无 Docker socket、Bambu 或模型密钥。

本地候选可手调公开 B 的孔深。打开方垫片的历史版后，可在「参数」手调已声明的孔径或厚度，也可直接发送「把孔径改为 8.8 mm」。配置[模型设置](deploy/provider.md)后还可发送「把厚度改为 5 mm」。空白项目的方垫片首件需要模型设置或离线决策。对话显示建模进度，Worker 预约前可点「取消排队」。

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
