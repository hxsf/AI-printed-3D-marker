# API / Agent 架构

API 和 Agent 独立运行。API 拥有持久状态。M1 的假 Agent 通过 HTTP 提交固定 CAD 快照，M2 的 `cad-agent` 通过实际孔位标注执行确定性 CAD 深度编辑。接口见 [API 契约](api-contract.md)，快照校验边界见[完整快照](snapshot-validation.md)，转换见[状态机](state-machines.md)。

```mermaid
flowchart LR
    Producer["可信本地 CAD producer · manifest 与完整资产包"] --> Agent["fake-agent · 独立 Rust 进程，当前重放归档样件"]
    Agent --> Scratch["每次执行可写暂存目录"]
    Scratch -->|"读取原始字节"| Agent
    Agent -->|"HTTP · 完整快照、执行 ID、输入修订号"| API["marker-api · Rust 进程"]
    API --> Validate["profile、摘要、索引、GLB 绑定校验"]
    Validate -->|"同一事务检查当前执行与 CAD 基准"| Store["API 独占 SQLite"]
    Store --> State["会话、执行、检查点、标注、事件"]
    Store --> Snapshots["不可变资产字节 + 原始 CAD 身份 + API 预览关联"]
    Client["HTTP 客户端 · 浏览器验收脚本"] <-->|"下载、标注、resolve"| API
    Client -->|"创建受管尝试或请求接替"| API
    API -->|"独占 Docker 控制，按会话限制一个活动容器"| Supervisor["API 内监督器 · 启动、等待、清理、接替"]
    Supervisor -->|"rootless Docker · 本次 hostpath 与受限 Unix socket"| CadAgent["cad-agent · 独立 PID 命名空间"]
    API -->|"受限 HTTP · 冻结基准、标注与保存的计划"| CadAgent
    CadAgent -->|"编辑可信 CAD 源，调用 CadQuery"| Worker["CAD worker · 源、模型与布尔差异"]
    Worker --> Scratch
    CadAgent -->|"检查点与最终快照"| API
```

## 所有权与边界

- **API** 是持久状态的唯一写入方。它接收完整快照，从清单、源码包和索引派生参数、`source_python` 和几何引用；不再接受这些字段与模型分别写入。资产字节、原始 CAD 身份、API 预览关联、当前指针及事件在同一事务提交。下载只读数据库中的归档字节。
- **CAD producer** 负责正确生成并冻结同一构建的 manifest、模型、索引、源代码与派生证据。当前 API 假设 producer 可信，检查清单一致性与受支持的文件结构；不会证明 producer 身份、重新执行源代码或核验 CAD 几何语义。
- **Agent** 通过 HTTP 读取输入、提交检查点和完整快照。一次尝试由独立的 `cad-agent` 进程运行，接替进程使用新尝试 ID 和新目录。手动模式由操作者停止旧进程并调用恢复端点。受管模式由 API 观察容器退出并接替，或响应替换请求。API 复制已保存的计划，新进程从冻结基准重建。
- **CAD 编辑** 从绑定到基础预览的面标注起步。Agent 暂存 API 归档的模型，修改可信本地 CAD 源的孔深参数并构建。归档中的代码用于回放和审计。构建通过内核对比后，把新源、模型、版本化引用和差异资产一起冻结。
- **执行目录** 由 API 按会话/尝试分配。请求传入原始文件字节和包内相对名称，不接受宿主机文件路径。目录内容是可变暂存；接受后重写暂存模型、索引或源码不会改变已归档结果。
- **浏览器** 从某个 API 预览读取 GLB/STL 和索引。面/边标注显式绑定预览 UUID 与 `part_id/element_id`；`resolve` 从同一快照取出完整 CAD reference 和索引定位信息。无需外部 sidecar，也不猜测跨版本面/边映射。正式工作台将采用 Three.js + WebGL 2，本地完成显示、拾取、基础测量和标注交互。顶点、边环、剖面轮廓和对话附件的产品设计见[标注规格](chat-and-annotation.md)。
- **Docker 与工具** 在受管模式下，API 拥有 rootless Docker 接口。每个活动尝试只有自己的可写 hostpath、只读镜像、独立 PID 命名空间和本地临时目录。Agent 通过尝试专属的 Unix socket 下载冻结输入，API 为它限制可读的基准和可写的尝试。Docker socket、SQLite 和其他会话目录在容器之外。专用云的 cgroup driver 为 `none`，CPU 和内存配额未启用。

## 数据目录与升级

`marker-api --data-dir ./data` 使用：

```text
data/
  state.sqlite3                API 独占：状态、完整资产和身份关联
  agent-supervisor.lock        同一数据目录的监督进程单例锁
  agent-sockets/               丢弃式的每尝试 Unix socket
  workspaces/
    <session_id>/
      <attempt_id>/            本次 Agent 可写暂存
        plan.json              从 API 检查点读取的衍生工作副本
        base/                  本次下载的归档输入
        runtime/               修改前后受控的 CAD producer 源
        candidate/             生成中的候选和差异
```

schema 2 加性新增快照关联与资产表；保留 schema 1 的原预览行、STL 和标注。旧预览显示 `legacy_unverified`，新完整快照显示 `bound`。旧数据没有原生 CAD 身份与索引，不会在升级时自动获得绑定；新导入也不原地改写历史预览。详见[升级语义](snapshot-validation.md#原子接受与旧数据)。SQLite 日志、目录清理、大文件存储和备份策略仍需在部署阶段处理。

## 候选预览与正式交付

预览保存 API UUID、原始 CAD 身份、明确基准、完整来源及资产摘要，可以回看和作为编辑基准，不自动分配正式发布版本。API 同时保存 STL、GLB、索引与包内 CAD/剖面文件；文字通过事件追加。新增剖面或图片的动态上传接口、变化审查和正式 Web 尚未实现。

正式发布必须绑定用户明确确认的快照；切片确认须绑定具体配置和结果，发布与入队分别触发。M1 目前提供候选预览下载。正式确认、发布和入队的后续约束见[预览与审查](model-review.md)。
