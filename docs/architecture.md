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
    Client -->|"审批预览清单、提交摆放、确认已查看的切片摘要"| API
    Snapshots -->|"按审批取冻结 manifest 和 STL"| API
    API -->|"私有目录、CLI、固定预设与逐盘输入"| Slicer["Bambu Studio · 本机一次性 worker"]
    Slicer -->|"报告、实际配置、带作业标记的逐盘 G-code 和 3MF"| API
    API -->|"验证同次输入输出后原子归档"| SliceStore["SQLite · 审批、作业凭证、资产和确认"]
    SliceStore -->|"恢复读取及确认前重新核对字节"| API
    Client <-->|"按确认入队、分页查阅、取消、下载或读取完整性错误"| API
    API <-->|"SQLite 写事务内去重，冻结引用及摘要"| Queue["本机待打印队列 · 元数据和取消历史"]
    Queue -.->|"确认、实际配置、归档清单"| SliceStore
    Queue -.->|"会话、模型和已审批预览"| Snapshots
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
  slice-writer.lock             同一数据目录最多一个切片写入者
  slice-work-<slice_id>/       一次切片的私有暂存，由正常结束的 API 清理
  agent-sockets/               丢弃式的每尝试 Unix socket
  workspaces/
    <session_id>/
      <attempt_id>/            本次 Agent 可写暂存
        plan.json              从 API 检查点读取的衍生工作副本
        base/                  本次下载的归档输入
        runtime/               修改前后受控的 CAD producer 源
        candidate/             生成中的候选和差异
```

schema 2 加性新增快照关联与资产表，保留 schema 1 的原预览行、STL 和标注。旧预览显示 `legacy_unverified`，新完整快照显示 `bound`。旧数据没有原生 CAD 身份与索引，会保留原始绑定状态。新导入创建独立预览。详见[升级语义](snapshot-validation.md#原子接受与旧数据)。schema 3 加性新增模型审批、切片作业、作业资产和切片确认表。schema 4 加性新增队列表，现有审批、切片和确认原样保留。已有确认需显式入队。SQLite 日志、异常终止残留目录、大文件存储和备份策略仍需在部署阶段处理。

## 候选预览与正式交付

预览保存 API UUID、原始 CAD 身份、明确基准、完整来源及资产摘要，可以回看和作为编辑基准，不自动分配正式发布版本。API 同时保存 STL、GLB、索引与包内 CAD/剖面文件；文字通过事件追加。新增剖面或图片的动态上传接口、变化审查和正式 Web 尚未实现。

## M3 切片信任边界

API 从 SQLite 读取审批所指向的冻结 STL 和 manifest，并重算摘要。每次作业使用新建的 0700 目录和新的 Bambu 数据目录，由 API 指定可信本机可执行文件及对应预设。适配器准备纯模型输入 3MF，关闭自动摆放、自动定向和旧切片复用路径。一份预设在作业准备时加入唯一注释，实际导出的配置和执行区 G-code 都需含该标记。适配器检查导出三角面计数、盘成员、摆放、版本、有效配置和嵌入/独立 G-code 一致性。ZIP 和嵌入 MD5 用于完整性检查。作业归属另外来自 API 的私有执行与捕获路径、作业标记以及一次事务归档的 SHA-256 凭证。

切片进程既不接收客户端的已有 3MF 或 G-code，也没有 SQLite 写入接口。受管 CAD Agent 的可写路径和 HTTP 作用域不含切片暂存或确认端点。切片 worker 是受信任的本机进程。摘要与作业注释用于防止过期输出和错误混包，部署仍须保护本机二进制、预设目录、工作目录和数据库。该注释不提供对抗本机操作者的认证。

API 可配置一个本地活动作业。成功归档以及失败诊断分别以单个事务落库。重启后的查询直接读库。进程崩溃时遗留的作业不可发布，启用切片的下一次启动将其标记为失败。M4 用 M3 的明确确认记录作为独立入队操作的输入。


## M4 本机待打印队列

队列与切片归档共用 API 的 SQLite。API 接收切片 ID、确认 ID 和凭证摘要，重算实际参与切片的 CAD manifest/STL、作业凭证和完整归档文件摘要。一次写事务冻结确认外键、会话和模型身份、预览和审批、实际配置摘要及文件清单。确认 ID 的唯一约束让并发重试收敛到同一队列项。队列行只保存引用和审计元数据，下载的字节直接来自原作业归档。

单项查询、分页列表和队列下载各自在一致的 SQLite 读视图里重新校验。待打印条目的归档或来源不匹配时，HTTP 查询显示 `blocked` 和错误，下载拒绝。取消时间独立于归档可用性，已取消条目仍可审计，完整的归档仍可下载。受管 Agent 的 socket 作用域不含队列路由。队列没有后台消费者或外部设备接口，验收入口为本机 HTTP。 [M4 复现](m4-queue-validation.md)
