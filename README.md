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

## 运行 API

当前代码提供独立的 Rust API 和假 Agent，以 SQLite 保存会话、执行、完整 CAD 候选快照及标注。假 Agent 提交仓库内从 [PR #6](https://github.com/hxsf/AI-printed-3D-marker/pull/6) 固定的真实 CAD A/B 快照；API 绑定 GLB/STL、几何索引、完整源码包与原始 CAD 身份，校验后统一归档。可按需启用确定性 CAD Agent 和真实切片。已确认的切片可加入 SQLite 持久化待打印队列。运行 A/B 快照、审批、切片和入队无需付费 LLM。

需要 Rust stable、C 编译器；`cargo test` 内的 HTTP 验收另需 Python 3。SQLite 随 Rust 依赖编译，不需要单独启动数据库服务。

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
