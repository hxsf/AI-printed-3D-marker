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
    Store -->|"写入前核对围栏 · 只送冻结源码与参数"| Sources["API 独占 · 按会话模型 UID 分库"]
    Sources -->|"固定 Git commit 后登记 API 预览"| Store
    Store --> State["会话、执行、检查点、标注、事件、对话消息"]
    Store --> Snapshots["不可变资产字节 + 原始 CAD 身份 + API 预览关联"]
    Client["HTTP 客户端 · Web 与验收脚本"] <-->|"下载、标注、resolve、CAD 查询与对话提交"| API
    Snapshots -->|"按固定预览 ID 读取归档"| ReviewScratch["API 私有 · 单次 CAD 查询暂存"]
    ReviewScratch --> Review["可信 cad_samples.review · 独立 Python / OCP 进程"]
    Review -->|"剖面、方向或边环"| API
    API -->|"按会话核验视图、冻结几何附件和笔迹"| Messages["事务追加用户消息与附件"]
    Messages --> Store
    Client -->|"发送消息后单独启动样件命令，或修正当前孔深"| API
    Messages -->|"原消息、附件与 B 版快照"| Edit["确定性孔深命令"]
    API --> Edit
    Edit -->|"SQLite 递增输入修订，围栏旧尝试"| Store
    API -->|"独占 Docker 控制，按会话限制一个活动容器"| Supervisor["API 内监督器 · 启动、等待、清理、接替"]
    Supervisor -->|"rootless Docker · 本次 hostpath 与受限 Unix socket"| CadAgent["cad-agent · 独立 PID 命名空间"]
    API -->|"受限 HTTP · 冻结基准、标注与保存的计划"| CadAgent
    CadAgent -->|"编辑可信 CAD 源，调用 CadQuery"| Worker["CAD worker · 源、模型与布尔差异"]
    Worker --> Scratch
    CadAgent -->|"受限 Unix socket · 检查点、进度、快照与候选补充材料"| API
    API -->|"游标事件、当前候选、指定版本剖面与补充材料"| Client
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
- **CAD 查询** 由 API 从 SQLite 读取指定预览的归档清单和模型资产，单独暂存后调用仓库内 `cad_samples.review`。进程只接收 API 暂存的输入和本次查询参数，归档中的 Python 源不执行。查询结束后清理暂存文件，结果随 HTTP 返回。查询计算期间不持有 SQLite 锁，结果不写入候选或事件。3D 测量复用同一进程完成已选 CAD 几何的吸附和解析圆读数。剖面测量可直接消费当次截线的端点、解析类型与半径。运行环境仍为可信本机进程。
- **浏览器** 从某个 API 预览读取 GLB/STL 和索引。面/边标注显式绑定预览 UUID 与 `part_id/element_id`；`resolve` 从同一快照取出完整 CAD reference 和索引定位信息。无需外部 sidecar，也不猜测跨版本面/边映射。工作台用 Three.js + WebGL 2 显示模型并拾取原版几何。停靠、工具栏、主题、分屏和通用查看器不持有会话或附件数据。审查模块管理会话草稿，草稿与历史共用附件标签及定位动作，历史剖面复用剖面查看器的只读模式。
- **对话提交** 由 API 按会话和提交 UUID 幂等落库。API 核对原预览归属，读取已有标注或调用相同 CAD worker 验证边环和截线。计算期间不持有 SQLite 事务。通过验证后原子写入文字和附件，回执仅在提交成功后返回。剖面历史保存验证过的截线显示数据、原切面修订、显示基与观察状态。圈选、画笔、文字及箭头在同一消息记录中冻结原画幅、归一化点列和模型相机或精确剖面，回放使用这些记录。文字和箭头的可选吸附引用按原模型索引或原截线校验。消息只追加审查记录。样件操作通过独立命令解析已保存的附件。[对话提交契约](api-contract.md#对话消息与附件)
- **Docker 与工具** 在受管模式下，API 拥有 rootless Docker 接口。每个活动尝试只有自己的可写 hostpath、只读镜像、独立 PID 命名空间和本地临时目录。Agent 通过尝试专属的 Unix socket 下载冻结输入，API 为它限制可读的基准和可写的尝试。Docker socket、SQLite 和其他会话目录在容器之外。专用云的 cgroup driver 为 `none`，CPU 和内存配额未启用。

## 样件命令在工作台中的位置

- 对话使用同一附件定位和候选卡。动作仅出现在符合条件的已发送孔壁标注下，并复用操作详情档位。停靠、主题与标签由工作台外框持有，3D 和实时剖面由既有查看器显示。浏览器按事件游标读取 API，用户显式打开候选。
- API 从 SQLite 查找固定消息和已冻结的标注，核对公开 B 的原始 CAD 身份和孔壁引用后派生 Agent 输入。初次接收与途中纠偏都使用每会话监督器。纠偏在同一事务内建立新输入及旧写入围栏，保留来源与基准，按新参数生成计划。只在确认旧容器移除后启动接替者。
- 归档候选按自身 API 预览 ID 请求 `Y = 18 mm` 剖面。尺寸来自实际 BREP 截出的对应直线边，改动预设切面后收起这项指定孔位的读数。剖面查询独立于 Agent 写入。

## 本地脚本化对话与工具循环

```mermaid
sequenceDiagram
    participant Web as 工作台 · 对话与纠偏
    participant API as API · SQLite 与尝试围栏
    participant Agent as cad-agent · 有界回放循环
    participant CAD as 可信公开样件与 CAD 内核
    Web->>API: 已保存的 B 版孔壁附件 + 孔深
    API-->>Web: 已接受的尝试与同一个接收事件
    API->>Agent: 受限 socket · 尝试、修订、基准、检查点
    Agent->>API: 首句回复随检查点提交
    Agent->>API: 读取冻结清单，解析原标注的原生引用
    Agent->>API: 每个工具结果随检查点提交
    API-->>Web: 游标轮询返回回复与实际工具进展
    Agent->>CAD: 核对基准摘要并构建真实预览
    Agent->>API: 归档候选与保存预览 UUID 检查点
    API-->>Web: 候选可打开 · 剖面待补
    opt Agent 在剖面提交前退出
        API->>Agent: 新尝试 · 从同一归档 UUID 继续
    end
    Agent->>API: 按该候选 UUID 追加精确剖面
    API->>CAD: 截取候选的冻结 BREP
    API-->>Web: 同一事务保存补充材料并完成当前尝试
```

本机验收显式选择脚本化驱动。Agent 执行有限的可信工具，并通过原有 socket 提交结果。持久检查点、尝试所有权和可见事件都由 API 保存。归档检查点由 API 在冻结候选事务中写入，接替可用它提交同一个候选的指定剖面。候选创建者和冻结资产身份保留，补充事件记录实际写入者。自由文字作为评审历史保存，驱动只消费孔壁附件和明确提交的数值。共享部署继续使用默认的固定 CAD 命令。[快速回执与中断恢复验收](agent-receipt-recovery-validation.md)

## 变更审查读取路径

```mermaid
flowchart LR
    Candidate["候选快照 · 基准 ID"] --> Pair["解析同会话基准"]
    Pair --> Diff["核对已归档的 CAD 差异清单"]
    Diff --> Removed["删除区域 GLB · 基准模型"]
    Diff --> Added["新增区域 GLB · 候选模型"]
    Diff --> Section["同一切面请求两份归档 BREP"]
```

变更工具窗根据当前标签解析预览对。模型高亮只作用于指定的变更标签，普通模型沿用原来的选中状态与标注。查看器共享归档坐标系。差异读取失败仍可通过普通标签检查原模型。详见 [Diff 验收](m2-diff-validation.md)。

## 手调参数与候选归档

```mermaid
flowchart LR
    Preview["冻结预览 · API ID + manifest 摘要"] --> Declaration["按版本注册的 CAD 参数声明"]
    Client["浏览器参数草稿 · 停顿校验与版本跟踪"] -->|"参数 ID、数值、输入修订"| Validation["API · 校验声明与参数"]
    Declaration --> Validation
    Validation --> Supervisor["既有每会话 Agent 监督器与写入围栏"]
    Supervisor --> Plan["手调检查点 · 基准预览与目标孔深"]
    Plan --> CAD["安装镜像内的风扇座 CAD producer"]
    CAD --> Commit["同一修订归档 GLB、BREP 与完成状态"]
    Commit -->|"完成尝试的 result_preview_id"| Client
    Client -->|"一个已应用归档 ID"| DraftViews["草稿模型、精确剖面、导航器"]
    Preview --> FrozenViews["历史模型与剖面标签"]
    Preview --> Approved["旧审批、切片确认和队列继续绑定原快照"]
```

版本声明是服务端注册的有限配方。固定 B 样件以 manifest 摘要识别，新版通过成功手调的来源和冻结参数继承配方。没有通用参数发现。手调计划只含基准与数值，使用已安装的生成模块并复用内核比对。用户输入不提供脚本、表达式或文件路径。候选写入仍由 API 在事务内检查。浏览器为草稿和历史标签保留独立身份。草稿从所选快照复制相机、切面位置和观察状态，成功回执经尝试 ID、输入修订和预览身份核对后，所有草稿视图读取同一个新归档。几何拾取引用仍属于产生它的归档，切版后需重新拾取。[浏览器验收](parameter-workbench-validation.md)

## 单机生产入口

```mermaid
flowchart LR
    Browser["浏览器 · 本机 HTTP 或可信 HTTPS"] --> API["Rust API · 同一个站点根"]
    API --> Web["构建后的 index.html 与 assets"]
    API --> DB["数据目录 · SQLite 与会话清单"]
    API --> Git["宿主机 Git CLI · 数据目录中的裸库"]
    API --> Docker["本机 rootless Docker daemon"]
    Docker --> Agent["CAD Agent · 独立工作区和受限 socket"]
    Agent -->|"原执行与预览 UUID · 候选补充请求"| API
    API --> Bambu["宿主机 Bambu Studio CLI 与发行版预设"]
```

数据目录中的会话清单只暴露项目名称及已列出的会话入口。SQLite、Agent 工作目录和临时切片目录不由静态路由提供。启动前检查 Agent 容器内的实际挂载身份及其读写权限。只读 CAD 查询仍由 API 调用宿主机 Python。 [启动与恢复](single-host-deployment.md)

## 数据目录与升级

`marker-api --data-dir ./data` 使用：

```text
data/
  workbench-sessions.json      可选的同源 Web 会话清单
  state.sqlite3                API 独占：状态、完整资产和身份关联
  model-sources/<model_uid>.git API 独占：新候选的 Python、参数和复现清单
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

schema 2 加性新增快照关联与资产表，保留 schema 1 的原预览行、STL 和标注。旧预览继续显示 `legacy_unverified`。#24 增加 schema 3 的消息表，#25 增加审批、切片归档及 schema 4 的队列表。合流 schema 5 在同一事务中补齐这两路结构。 [MVP 迁移实测](mvp-integration-validation.md)

#47 的 schema 6 增加 `preview_supplements`，#48 的 schema 6 增加 `local_releases`。统一的 schema 7 在单个 SQLite 写事务内执行所有加性 DDL，补齐缺失的表、索引和不可变触发器，最后写入 `user_version`。两种 schema 6、schema 5 和空目录均使用这一路径。已有行、外键、消息附件和冻结 BLOB 保持原值。备份和升级按单个数据目录独立执行。 [合流迁移与回放](combined-production-validation.md)

schema 8 加性新增不可变的 `preview_source_commits`。会话的 API 模型 UID 选择 Git 裸库，producer 的模型 ID 和冻结归档继续沿用。API 在 SQLite 写事务和尝试围栏内，通过本机 Git 写对象并创建只用于保全对象的 `refs/marker/previews/<preview_id>`。随后同一 SQLite 事务登记 commit、预览、事件、当前指针和可选完成状态。Git 只接收通过验证的文本源与少量复现清单，Agent 无仓库挂载。 [源码 Git 验收](cad-source-git-validation.md)

## 候选预览与正式交付

预览保存 API UUID、原始 CAD 身份、明确基准、完整来源及资产摘要，可以回看和作为编辑基准，不自动分配正式发布版本。API 同时保存 STL、GLB、索引与包内 CAD/剖面文件。Agent 文字进展通过事件追加，用户评审文字和附件经会话消息入口保存。候选补充材料通过受限 Agent socket 或本机 API 提交。工作台按事件中的预览 ID 把材料附在对应模型卡，历史使用同一回放。

### 候选补充材料

```mermaid
flowchart LR
    Agent["Agent 或固定样件 · 尝试、修订、预览、提交 UUID"] --> Check["归属与当前尝试检查"]
    Check --> Work["文本校验 / 栅格重编码 / 读取冻结 BREP 求剖面"]
    Work --> Commit["事务内重复检查围栏和提交 UUID"]
    Commit --> Append["原子追加会话事件和补充资产"]
    Append --> Cards["按预览 ID 绑定对话卡片及版本历史"]
    Append --> Replay["只读剖面回放 · 核对 CAD 身份、切面与摘要"]
```

候选指针和审批、切片、队列继续引用原归档。Agent 的 socket 只开放自身尝试下的追加路径，事务还校验该 UUID 对应的完整候选所有权。浏览器展示静态 PNG，精确剖面走现有查看器。 [实测记录](preview-supplements-validation.md)

## M3 切片信任边界

API 从 SQLite 读取审批所指向的冻结 STL 和 manifest，并重算摘要。每次作业使用新建的 0700 目录和新的 Bambu 数据目录，由 API 指定可信本机可执行文件及对应预设。适配器准备纯模型输入 3MF，关闭自动摆放、自动定向和旧切片复用路径。一份预设在作业准备时加入唯一注释，实际导出的配置和执行区 G-code 都需含该标记。适配器检查导出三角面计数、盘成员、摆放、版本、有效配置和嵌入/独立 G-code 一致性。ZIP 和嵌入 MD5 用于完整性检查。作业归属另外来自 API 的私有执行与捕获路径、作业标记以及一次事务归档的 SHA-256 凭证。

切片进程既不接收客户端的已有 3MF 或 G-code，也没有 SQLite 写入接口。受管 CAD Agent 的可写路径和 HTTP 作用域不含切片暂存或确认端点。切片 worker 是受信任的本机进程。摘要与作业注释用于防止过期输出和错误混包，部署仍须保护本机二进制、预设目录、工作目录和数据库。该注释不提供对抗本机操作者的认证。

API 可配置一个本地活动作业。成功归档以及失败诊断分别以单个事务落库。重启后的查询直接读库。进程崩溃时遗留的作业不可发布，启用切片的下一次启动将其标记为失败。M4 用 M3 的明确确认记录作为独立入队操作的输入。


## M4 本机待打印队列

队列与切片归档共用 API 的 SQLite。API 接收切片 ID、确认 ID 和凭证摘要，重算实际参与切片的 CAD manifest/STL、作业凭证和完整归档文件摘要。一次写事务冻结确认外键、会话和模型身份、预览和审批、实际配置摘要及文件清单。确认 ID 的唯一约束让并发重试收敛到同一队列项。队列行只保存引用和审计元数据，下载的字节直接来自原作业归档。

单项查询、分页列表和队列下载各自在一致的 SQLite 读视图里重新校验。待打印条目的归档或来源不匹配时，HTTP 查询显示 `blocked` 和错误，下载拒绝。取消时间独立于归档可用性，已取消条目仍可审计，完整的归档仍可下载。受管 Agent 的 socket 作用域不含队列路由。队列没有后台消费者或外部设备接口，验收入口为本机 HTTP。 [M4 复现](m4-queue-validation.md)

## 本地正式发布

工作台在已确认切片的结果面板提交 SemVer 和选定身份。API 使用同一 SQLite 写事务核对会话、CAD 预览、确认、3MF 及原始源码，并从选定预览的 Git 对象验证同一批源文件。事务提交正式记录及其源 commit。SemVer 唯一约束使并发重试保留原正式记录。升级前已经存在的发布保留原空值及下载能力。

发布历史由本机 API 跨会话读取，下载重校验绑定后读取原切片的 3MF BLOB。发布表不复制文件，使用同一原始归档。发布路由不挂到受管 Agent 的 socket，与入队路由各自接收明确的用户请求。 [发布契约](api-contract.md#本地正式发布)
