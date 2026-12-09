# API / Agent 架构

M1 使用两个独立 Rust 进程：API 拥有持久状态，假 Agent 通过 HTTP 提交固定 CAD 快照。真实 Agent 与 Docker 启动管理仍属后续实现。接口见 [API 契约](api-contract.md)，快照校验边界见[完整快照](snapshot-validation.md)，转换见[状态机](state-machines.md)；边界变化时一起更新。

```mermaid
flowchart LR
    Producer["可信本地 CAD producer · manifest 与完整资产包"] --> Agent["fake-agent · 独立 Rust 进程，当前重放归档样件"]
    Agent --> Scratch["每次执行可写暂存目录"]
    Scratch -->|"读取原始字节"| Agent
    Agent -->|"HTTP · 完整快照、执行 ID、输入修订号"| API["marker-api · Rust 进程"]
    API --> Validate["profile、摘要、索引、GLB 绑定校验"]
    Validate -->|"同一事务检查当前执行与 CAD 基准"| Store["API 独占 SQLite"]
    Store --> State["会话、执行、检查点、标注、事件、对话消息"]
    Store --> Snapshots["不可变资产字节 + 原始 CAD 身份 + API 预览关联"]
    Client["HTTP 客户端 · Web 与验收脚本"] <-->|"下载、标注、resolve、CAD 查询与对话提交"| API
    Snapshots -->|"按固定预览 ID 读取归档"| ReviewScratch["API 私有 · 单次 CAD 查询暂存"]
    ReviewScratch --> Review["可信 cad_samples.review · 独立 Python / OCP 进程"]
    Review -->|"剖面、方向或边环"| API
    API -->|"按会话核验并冻结附件"| Messages["事务追加用户消息与附件"]
    Messages --> Store
    Docker["后续 · 每会话 Docker 与真实 Agent"] -.-> API
    Docker -.-> Tools["CAD / 切片 worker"]
```

## 所有权与边界

- **API** 是持久状态的唯一写入方。它接收完整快照，从清单、源码包和索引派生参数、`source_python` 和几何引用；不再接受这些字段与模型分别写入。资产字节、原始 CAD 身份、API 预览关联、当前指针及事件在同一事务提交。下载只读数据库中的归档字节。
- **CAD producer** 负责正确生成并冻结同一构建的 manifest、模型、索引、源代码与派生证据。当前 API 假设 producer 可信，检查清单一致性与受支持的文件结构；不会证明 producer 身份、重新执行源代码或核验 CAD 几何语义。
- **Agent** 通过 HTTP 读取输入、提交检查点、完整快照和文字，不访问数据库。当前假 Agent 为一次验收启动一个进程，使用 PR #6 固定资产；未来真实 Agent 应按会话复用。进程监控、取消、恢复和调度未实现。
- **执行目录** 由 API 按会话/尝试分配。请求传入原始文件字节和包内相对名称，不接受宿主机文件路径。目录内容是可变暂存；接受后重写暂存模型、索引或源码不会改变已归档结果。
- **CAD 查询** 由 API 从 SQLite 读取指定预览的归档清单和模型资产，单独暂存后调用仓库内 `cad_samples.review`。进程只接收 API 暂存的输入和本次查询参数，归档中的 Python 源不执行。查询结束后清理暂存文件，结果随 HTTP 返回。查询计算期间不持有 SQLite 锁，结果不写入候选或事件。运行环境仍为可信本机进程。
- **浏览器** 从某个 API 预览读取 GLB/STL 和索引。面/边标注显式绑定预览 UUID 与 `part_id/element_id`；`resolve` 从同一快照取出完整 CAD reference 和索引定位信息。无需外部 sidecar，也不猜测跨版本面/边映射。工作台用 Three.js + WebGL 2 显示模型并拾取原版几何。停靠、工具栏、主题、分屏和通用查看器不持有会话或附件数据。审查模块管理会话草稿，草稿与历史共用附件标签及定位动作，历史剖面复用剖面查看器的只读模式。
- **对话提交** 由 API 按会话和提交 UUID 幂等落库。API 核对原预览归属，读取已有标注或调用相同 CAD worker 验证边环和截线。计算期间不持有 SQLite 事务。通过验证后原子写入文字和附件，回执仅在提交成功后返回。剖面历史保存验证过的截线显示数据、原切面修订、显示基与观察状态，读取时直接使用冻结记录。此次提交只产生用户消息，Agent 执行和事件仍经原入口管理。[对话提交契约](api-contract.md#对话消息与附件)
- **Docker 与工具** 仍按每会话隔离规划。API/宿主机拥有 Docker 管理接口，Agent 只获得当前执行目录写访问和输入只读访问，不挂载 SQLite、其他会话目录或 Docker socket。当前本机进程边界不代表操作系统权限或容器资源配额隔离已验证。

## 数据目录与升级

`marker-api --data-dir ./data` 使用：

```text
data/
  state.sqlite3                API 独占：状态、完整资产和身份关联
  workspaces/
    <session_id>/
      <attempt_id>/            本次 Agent 可写暂存
```

schema 2 加性新增快照关联与资产表，schema 3 加性新增对话消息表。两个升级都保留已有数据。旧预览显示 `legacy_unverified`，新完整快照显示 `bound`。旧数据没有原生 CAD 身份与索引，不会在升级时自动获得绑定；新导入也不原地改写历史预览。详见[升级语义](snapshot-validation.md#原子接受与旧数据)。SQLite 日志、目录清理、大文件存储和备份策略仍需在部署阶段处理。

## 候选预览与正式交付

预览保存 API UUID、原始 CAD 身份、明确基准、完整来源及资产摘要，可以回看和作为编辑基准，不自动分配正式发布版本。API 同时保存 STL、GLB、索引与包内 CAD/剖面文件。Agent 文字进展通过事件追加，用户评审文字和附件经会话消息入口保存。动态上传图片及将新剖面作为候选预览产物仍是独立工作。

正式发布必须绑定用户明确确认的快照；切片确认须绑定具体配置和结果，发布与入队分别触发。M1 目前提供候选预览下载。正式确认、发布和入队的后续约束见[预览与审查](model-review.md)。
