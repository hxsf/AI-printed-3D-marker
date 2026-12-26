# 路线图

**面向 3D 打印建模的 B/S Harness。** 用户在浏览器指认对象、补充要求、审查实际变化。LLM 在同一版模型上读取证据、决定建模策略、组合工具。代码负责通用工具、交互、授权、隔离和版本归档。

**最先补齐边环从浏览器到模型的传递。** 用户现在能把 CAD 边环附在消息里，模型却读不到它。先让同版边环能随消息发送、在补答时保留，并让模型按需查看。安装和发布工程可独立推进。

## 已接通的代码路径

按 [`1006871`](https://github.com/hxsf/AI-printed-3D-marker/tree/100687170f683a44f56018cfd2fa10280a02b15b) 的源码核对。下文「已接入」指仓库内已有调用路径，镜像交付和在线运行证据另列。

| 层 | 已接入的实现 | 责任边界 |
| --- | --- | --- |
| 浏览器与 API | [会话发送](web/src/review/conversation.ts) → [消息事务](src/conversation.rs) → [执行准入](src/message_source.rs)。[事件流](web/src/review/sessionStream.ts)已有 HTTP 流、WS 和 SSE 路径。 | Web 持有视图和草稿。API 冻结目标版本、标注、消息和写入许可。实时文本与已提交的结果分开。 |
| 项目 Worker | 共享 Web/API。[项目运行时](src/project_runtime.rs)从会话归属生成执行范围，[manager](deploy/project-manager.py)通过 rootless Docker 按项目创建和回收 Worker。[工具循环](src/provider/source/harness.rs)在项目 Worker 内按轮执行。 | 项目共用运行环境，会话独立持有状态。项目代码在无网临时容器执行。API 不挂宿主 Docker socket。常驻队列 Worker 另管 STEP 和可选切片。 |
| 会话与版本 | [项目约定](src/provider/model_context.rs)已进普通模型输入，通用偏好逐项目启用。[新会话起点](src/projects.rs)可冻结同项目的受管 FreeCAD 源码，确认后独立构建。 | 复用约定不复制聊天、标注和审批。副本有自己的模型库和根提交。继续原版本线仍回原会话。 |
| 版本到打印 | [模型审批与切片](src/slicing.rs)、[本机队列](src/print_queue.rs)已有按归档确认、入队和回查的实现。 | 保留审批与产物摘要校验。队列止于本机待打印。 |

## 工程待办与依赖

### P0 · 普通对话到真实 CAD

**A1　让模型读到用户勾选的边环。** [`freeze`](src/conversation.rs) 能保存 `annotation`、`edge_loop`、`section_contour` 和 `view_ink`。但 [`checkedReferences`](web/src/review/conversation.ts)、[`bind_answer`](src/message_source.rs) 和 [`resolve_pick`](src/source_edit.rs) 只接通普通面、边、零件标注。仅放宽前端判断，仍会在 API 准备模型输入时失败。

- **改动**　API 复核已冻结的边环及其成员边，在 [`Picks`](src/source_edit.rs) 中保留用户勾选顺序和所属工件。Web 的首发、补答、纠偏共用同版检查。沿用 [`inspect_pick`](src/responses.py)，默认只给编号、种类和摘要，按需返回内核事实。宿主绑定长 ID。
- **完成条件**　勾选一条边环，追问后再补一处标注，原编号不变。模型能查明是哪一圈，原版失效时明确提示。下一步才接有 BREP 摘要与剖面坐标的轮廓。屏幕笔迹只作方位线索，不能直接当精确选面。

**A2　把普通回复、追问和重启恢复分开实现。** [`dialogue::open`](src/provider/source/dialogue.rs) 只在 `clarification_of` 命中时接回前文。普通回复会留在历史，但用户接着说“按刚才第二种方案做”时，新请求没有通用的上一轮对话上下文。

- **先接相邻对话**　在[消息受理](src/conversation.rs)时记录上一轮已完成的消息和结果引用。[组装模型输入](src/provider/source/dialogue.rs)时仅取同会话、当前授权范围内的必要片段，标明来源版本。排除实时草稿、未勾选附件和其他配置下的对话。让模型理解“刚才说的”，版本和写入目标仍由本次选择确定。新会话不自动带入旧聊天。
- **再接追问恢复**　[`Config::pending`](src/provider.rs) 最多保留 64 项。问题已写入检查点，续答线索仍在 API 内存。Worker 回收与 API 重启影响不同。用 [SQLite](src/schema.sql) 记录恢复所缺的关联、选区顺序、证据引用和源码窗口位置。[发送前](web/src/review/conversation.ts) 区分可直接续答、需重新授权、目标失效。重新授权后须能核对原配置与版本，核对失败提示重发。不保存 Key，不自动重放外呼。中断中的执行仍按 [`open_projects`](src/agent_supervisor/project.rs) 结算。
- **完成条件**　普通跟进能引用前一条明确方案。重启后，待回答问题能在核对来源并得到授权后继续，或显示确切的不可恢复原因。重发已受理消息不多建一版。

**A3　让模型在续改失败时能修正草稿。** [`propose` / `plan`](src/provider/source.rs) 能在一次请求内反复查看和测量，提交一次精确替换后交出控制权。[`stage`](src/project_stage.rs) 和 [`build_source`](src/agent_supervisor.rs) 在后续执行。即使补丁文本匹配，CAD 仍可能构建失败。当前只有模型生成的 FreeCAD 首件会获得一次[单行修复](src/provider/source/repair.rs)机会。

- **改动**　复用 [CAD runner](cad_samples/source_runner/native.py) 已返回的错误类别和行号。把 supervisor 中只给空父版设置的 `repair` 授权扩展到已核对的续改尝试。API 从本次失败草稿取必要片段，经 [Worker 协议](src/provider/source/harness.rs) 交回模型，在原预算内局部修正或说明问题。基础设施断线、授权变化和用户取消单独结束。成功结果使用实际归档的体积、尺寸或工件变化，不让模型猜测。
- **完成条件**　修正只作用于失败草稿，父版不动，最终至多一个成功子版。后续如需同文件多处修改，再改 [`SourceGoal`](src/source_edit.rs) 与暂存协议，按同一底稿原子应用。当前暂存逐路径取走原文件，直接放宽调用次数仍无法对同一文件连续应用多处替换。

### 与 P0 并行 · 安装和发布链

| 工程缺口 | 修改位置与完成条件 |
| --- | --- |
| **D1　缺少统一的运行状态。** [`/health`](src/api.rs) 只报告进程正常。[模型设置](web/src/review/ProviderSettings.tsx)解锁后才核对 `managed_source`，不能据此判断项目调度和切片是否就绪。 | API 按实际启动配置区分项目建模、宿主机 managed、仅复核栈。分别报告模型入口、manager 连接和切片配置的状态，未知项明确标注。Web 在发送或审批前就能说明缺哪一项，不能把模型未配置报成 Worker 掉线。 |
| **D2　发布前检查未覆盖默认建模栈。** 根 [`compose.yaml`](compose.yaml) 加载 [`compose.projects.yml`](deploy/compose.projects.yml)，但 [Actions](.github/workflows/worker-stack-images.yml) 的构建和发布任务都只启动基础栈与 [build 覆盖文件](deploy/compose.build.yml)，后者仅覆盖 API 和队列 Worker。 | 在默认栈专用的构建覆盖配置中，让 manager 和它拉起的 Worker 引用同一份本地 Worker 镜像。在 rootless Docker 上启动含 manager 的默认栈，将这对镜像直接用于交付，保留独立 STEP 入口。让交付记录绑定确切提交、两张镜像摘要和启动配置。真实 Provider、可选 H2C、镜像发布各自独立授权。 |

### 需要随上述改动处理的工程债

- **长会话加载**　[`Store::previews`](src/store.rs) 逐版查出含 `source_python`、几何引用和资产清单的完整预览。Web [`loadSession`](web/src/review/api.ts) 初次打开时读完事件，再按尝试 ID 分别取详情。流式进度已接通，首次打开仍随历史增长。结合 A2 增加分页摘要和按 ID 取详情，优先加载当前版、所选父版和待答项。历史页未载入不能被当成版本不存在。
- **工具契约维护**　[`responses.py`](src/responses.py) 声明工具字段，Rust [`propose`](src/provider/source.rs) 分派与校验，[Worker 协议](src/provider/source/harness.rs) 另管宿主请求。随 A1 收敛选区编号、单位、返回值与错误码的定义，让工具声明和参数解析共用一份字段定义。授权、版本与资源上限仍由宿主检查。先改涉及的工具，不重写整个框架。
- **隔离接口**　[`ProjectIsolation`](src/project_runtime.rs) 已抽出，当前 `connect` 返回 Unix 流，创建、回收和容器清理由 [Docker manager](deploy/project-manager.py) 承担。先补 D1 的运行状态和故障原因。只有确定第二种后端后才拆传输接口。

### P1 · 版本审查与打印交接

| 工程缺口 | 修改位置与完成条件 |
| --- | --- |
| **V1　副本来源可查，跨会话对照未接。** [副本消息](web/src/review/ReviewPanels.tsx)显示来源 ID，[`baseFor`](web/src/review/geometricDiff.ts) 只接受同会话的直接父版。副本是新根，不能假造父子关系。 | 用 [`readFrozen`](web/src/review/projectDirectory.ts) 核对 `source_copy.binding`，先只读打开确切来源和副本。没有这对版本的几何报告就不显示增减量。查看来源不得改变编辑目标。无需共享 Git 分支。 |
| **S1　多盘和多工件尚未对应。** [`Plate`](src/slicing.rs) 有中心与朝向，没有工件 ID。[`input_project`](slicer/bambu_job.py) 在每盘放置同一份网格。现有双盘不能表达“盒体一盘、挡板另一盘”。 | 先在 [CAD 导出](cad_samples/mesh.py) 建立工件 ID 到可打印网格、单位与摘要的对应，再由审批、分盘计划、[切片 Worker](deploy/worker_slice.py) 和[队列回查](web/src/slice/queueReview.ts)传递同一绑定。每盘能追到所选版本和实际工件。单件入队不依赖此项。 |

## 进度口径与取舍

- **合并顺序**　建模主线 A1 → A2 → A3。D1、D2 可分别合入，发布默认建模栈前先补 D2。V1 复用已有副本来源，S1 依赖工件级网格归档。
- **已有证据**　此前在 rootless Docker 上跑通过项目调度、模型协议替身与真实 FreeCAD。后续的项目约定和独立副本在本机进程转发路径验证。这两段记录均未覆盖当前提交的线上模型和镜像发布。[切片](docs/m3-slice-validation.md)和[队列](docs/m4-queue-validation.md)已有独立记录。
- **待验证或发布**　实际在线模型、当前提交的 GHCR 配对镜像、同一版本从对话建模到待打印的运行记录分别列账。[`responses.py`](src/responses.py) 当前接 HTTPS Responses，支持流式和单次 JSON。不能据协议替身认定具体模型已适配。
- **暂缓**　自动跨项目记忆、全库检索、共享可写分支、第二种隔离后端、通用装配、实体打印和农场调度。沿用[精简工具契约](docs/agent-tools.md)，低频组合按需加载，不按模型等级或工件名称写路由。

[产品边界](docs/mvp.md) · [架构](docs/architecture.md) · [状态机](docs/state-machines.md) · [部署](docs/compose-deployment.md) · [会话与版本](docs/project-sessions.md)

---

以下 M1–M4 和 MVP 是原始验收目标与 Issue 索引。当前实现范围和工程顺序见上文。

## M1 · 真模型版本化与几何标注

验收出口：打开一个真实 CAD 样件，能在浏览器选中面或边，按模型版本保存标注，刷新后可回看。

- [#1 Web 设计与交互确认](https://github.com/hxsf/AI-printed-3D-marker/issues/1)
- [#2 可复跑 CAD 样件与预览](https://github.com/hxsf/AI-printed-3D-marker/issues/2)
- [#3 API/Agent 边界与最小契约](https://github.com/hxsf/AI-printed-3D-marker/issues/3)
- [#4 Web 按确认稿实现](https://github.com/hxsf/AI-printed-3D-marker/issues/4)

## M2 · Agent 修改、途中纠偏与恢复

验收出口：根据同一处标注生成新候选预览，能用变化列表和 3D 高亮核对一处实际几何修改。用户途中修改要求后，旧执行不能更新当前结果或改写已归档产物。重启一个 Agent 后从 API 检查点恢复，另一会话不受干扰。

- [#13 真实 CAD 修改、旧执行拒绝与 Agent 断点恢复](https://github.com/hxsf/AI-printed-3D-marker/issues/13)
- [#16 按会话隔离 Agent 并由 API 自动接替](https://github.com/hxsf/AI-printed-3D-marker/issues/16)

## M3 · 真实切片与结果确认

验收出口：对已评审的模型版本实际切片，记录 H2C 0.4 mm / PETG Basic / 0.20 mm Standard 的时间、用料和支撑；切片产物与配置可追溯，正式交付绑定用户确认的具体预览和切片结果。

- [#19 真实 H2C 切片、配置追溯与结果确认](https://github.com/hxsf/AI-printed-3D-marker/issues/19)

## M4 · 本机持久待打印队列

验收出口：将显式确认的同一 CAD 版本、实际配置和切片归档加入本机待打印队列。并发重试只形成一项，重启后仍能查询状态和下载原归档，取消保留历史，损坏的归档在用户入口显示为阻塞。本阶段止于本机待打印。

- [#23 本机持久待打印队列](https://github.com/hxsf/AI-printed-3D-marker/issues/23)

## MVP · 同版全链路集成

验收出口为通过真实工作台按所选版本与标注进行对话建模和纠偏，产生候选，再对同一版完成审批、切片确认和本机入队。两线旧库可升级并保留原数据。

- [#26 组合真实 CAD、切片确认与本机队列](https://github.com/hxsf/AI-printed-3D-marker/issues/26)
