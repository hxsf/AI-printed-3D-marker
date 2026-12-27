# 会话、执行与产物状态机

字段与请求见 [API 契约](api-contract.md)，运行方式及责任边界见[架构图](architecture.md)。

[运行状态查询](api-contract.md#运行状态)是只读观察。未解锁不得获知模型是否已配置，调度器不可达与缺少模型配置分别报告。查询不创建尝试、不启动容器、不取得写入许可或切片预约。验收时对照查询前后的会话修订、任务记录与 manager 操作，应均无变化。

## 项目内的写入许可

```mermaid
stateDiagram-v2
    [*] --> Free
    Free --> Owned: 即时事务接受一个会话的写尝试
    Owned --> Owned: 拒绝冲突请求，允许读取和切换
    Owned --> Draining: 尝试结束，仍需结算或清理
    Draining --> Draining: 拒绝新写入，继续允许查看
    Draining --> Free: Worker 结算且受管清理完成
    Owned --> Free: 尝试结束，无待清理资源
```

以上是从现有状态推导的许可，不新增可过期租约。忙时返回活动会话，未接受的命令不会自动重发。重启时重新读取运行、Worker 和停止回执，受管模式沿用启动核对。项目外的独立会话保留原身份。[项目与会话](project-sessions.md)

## 会话与执行尝试分别持久化

会话保存 `input_revision`、当前执行和当前预览指针；执行尝试保存独立 ID、输入修订号、基准预览、目标、检查点及暂存目录。会话可以更换执行，历史预览仍按原 ID 可读。

```mermaid
stateDiagram-v2
    [*] --> idle: 创建会话，input_revision = 0
    idle --> running: 新尝试，修订号加一
    running --> running: 当前尝试追加预览或检查点
    running --> running: 手调纠偏替换旧尝试，修订号加一
    running --> idle: 模型 ask，保留问题、上下文和可选的工件提案
    idle --> running: 补答占用原问题，显式勾选的范围只授权本次尝试
    running --> idle: 补答失败且未产生预览，原问题可显式恢复
    running --> running: 接替已停 Agent，新尝试继承检查点并递增修订
    running --> idle: 当前尝试 completed 或 failed
```

```mermaid
stateDiagram-v2
    [*] --> running: API 分配新 attempt_id 和目录
    running --> running: 预览、检查点、消息
    running --> superseded: 同一会话接受新目标或接替请求
    running --> completed: ask，结果标记为 awaiting_input
    running --> completed: 显式完成或原子提交最终候选
    running --> completed: 构建有效但模型复核中断，标记 review_incomplete
    running --> completed: 后续修改失败，保留最近有效稿，标记 draft
    running --> failed: 显式失败或接受用户停止
    completed --> completed: 仍是当前尝试时追加文字
    superseded --> [*]
    completed --> [*]
    failed --> [*]
```

新尝试提交 `expected_input_revision`；它必须与会话一致，防止两个客户端同时把同一旧输入当成最新输入。基准预览必须属于该会话，且由调用方明确选择；API 不用“最新”替代指定基准。导入完整 CAD 快照时，还需核对 manifest 的 CAD 基准与该 API 基准保存的原始 CAD preview ID 相同；没有 CAD 绑定的旧预览不能作为新完整快照的 CAD 基准。

所有 Agent 写入在 SQLite 事务内同时检查：尝试属于目标会话、`current_attempt_id` 仍匹配、请求 `input_revision` 与会话及执行一致。预览、检查点和结束操作还要求执行处于 `running`。不满足时返回 `409 stale_attempt`，不更新当前指针、检查点或事件。文字消息可以在当前尝试完成后继续追加；更换执行后仍会拒绝旧尝试。

一个尝试可以给出多次预览及其独立的补充材料，每份预览都是新快照。最终预览提交带 `complete:true`，归档、更新指针与结束尝试在同一事务提交。新目标开始后，上一份预览仍保留原修订号与来源，直到新候选被接受。

## 显式单 Worker 的持久领取

单 Worker 的持久领取只用于显式 STEP 导入，不执行用户源码或接受模型任务。`queued` 任务由唯一 Worker 预约，`reserved` 期间不得执行。Worker 持久化预约日志后，API 核对身份、输入修订和日志 ID 并返回 `claimed`，Worker 确认授权后才启动转换。日志缺失、退出不确定或原任务类型不符时阻止新执行，不通过换身份或删卷恢复。

### STEP 导入回执

`step-sessions` 创建独立的只读会话。普通对话附件遵循[文件暂存与绑定](#对话文件的暂存与绑定)。

```mermaid
stateDiagram-v2
    [*] --> queued: 建立新会话和修订 1
    queued --> claimed: 固定 Worker 占位，包含预约和授权阶段
    queued --> cancelled: 清除输入并结算
    claimed --> cancelled: 写入终态并阻止结果发布
    claimed --> failed: 原生转换失败或超时后确认退出
    claimed --> ready: 复核原字节和领取后提交全部资产
```

回执与领取分别持久化。取消与发布在同一个写入边界竞争。取消先提交，后到产物不能成为预览。发布先提交，取消返回 `409 step_terminal`。已领取的任务在业务终态后仍占用项目，直到原 Worker 结算。任务进程轮询当前尝试，看到取消即终止子进程组。取消与失败的尝试都记为 `failed`，导入回执单独标识 `cancelled`。同一提交 UUID 重试只返回本次结果，重新尝试使用新 UUID 和新会话。

## 用户指定的建模默认值

```mermaid
stateDiagram-v2
    [*] --> Off
    Off --> On: 有通用偏好且用户在此项目显式开启并保存
    On --> On: 更新通用偏好
    On --> Off: 本项目停用，或清空工作台通用偏好
    Off --> Off: 创建或重填通用偏好
```

项目约定与上述开关独立。每次新受理的模型消息只读取本项目约定及已启用的偏好。保存时使用内容修订号，旧页面发生冲突时不覆盖新设置。Worker 空闲回收、切会话、清除模型 Key 都不会清空这些本地设置。消息重放不重新取值。

## 受管容器生命周期

### 项目模式

```mermaid
stateDiagram-v2
    [*] --> Absent
    Absent --> Active: 首次 plan 或 stage，创建项目容器与专属网络
    Active --> Idle: 本次 exec 正常退出，无其他调用
    Idle --> Active: 同项目任一会话，新 exec
    Idle --> Absent: 空闲约 10 分钟，回收容器与网络
    Active --> Retiring: 执行中断、超时或断连
    Retiring --> Absent: 已确认移除
    Retiring --> Pending: 无法确认清理，阻止该项目新调用
    Pending --> Absent: 按原资源标签完成清理
```

API 按 `project_sessions` 解析项目，未归组会话使用自身 ID。共享 Web 与 API，各项目独立容器。每轮在新进程中读取 API 绑定的会话上下文与选区。`plan` 每次请求模型都要取得 API 的 `permit`，`stage` 只准备冻结源码。`build` 使用单独的一次性离线 runner，不改变项目容器的空闲条件。

项目写入许可仍按[会话和尝试](#项目内的写入许可)判断。尝试结束时，API 等待已登记构建排空，再由 manager 以项目和尝试 ID 确认 `settle`。空闲容器不持有写入许可。验收时，同项目两个会话在空闲期内应复用容器、分别启动进程，跨项目应使用不同容器，已停止的旧修订不能归档。

### 单机 managed

```mermaid
stateDiagram-v2
    [*] --> Launching: API 建立当前尝试与受限 socket
    Launching --> Running: 启动 rootless 容器
    Launching --> Cleaning: 目标已取代或启动失败，等待可确认的启动结果
    Running --> Cleaning: 完成、失败、停止或容器异常退出
    Running --> Cleaning: 手调纠偏或尝试被取代，事务先更新写入围栏
    Cleaning --> Launching: 旧协调 Agent 与该尝试独立 CAD 均确认清理，启动最新目标
    Cleaning --> Failed: 无检查点或一次自动接替后仍失败
    Cleaning --> Blocked: 无法确认旧容器或 CAD scope 清理
    Cleaning --> [*]: 完成或已由其他目标接管
```

每个会话分别记录 API 持久接受的最新受管目标和监督器正在启动、监视或清理的容器。纠偏事务直接推进目标与写入围栏。监督器等正在执行的 Docker 启动命令有可确认结果，再关闭旧 socket、确认移除并安排最新目标。任务可在尚未启动时被下一次纠偏取代。观察到意外退出时，API 可为仍然有效的尝试复制持久检查点并自动接替一次。启动结果或清理无法确认时，API 使当前受管目标失败并保留该会话占位。

源码路径先使退出、被替换或停止的旧尝试失去写入资格；`Cleaning` 同时关闭其 CAD scope，取消并等待所有已登记的独立 runner 构建。接替记录可以先创建，进程仍须等待清理。取消不能丢弃正在进行的 Docker create；必须先取得可确认结果，再确认容器移除及任务结束。scope 关闭后拒绝新 build，清理失败沿用 `Blocked`，不能跳过清理启动接替者。此范围属于 API 进程内的运行协调，不增加持久任务平台。[运行与恢复边界](architecture.md)

### CAD 阶段观察不新增执行状态

```mermaid
flowchart LR
    Request["API 复核冻结源码与 BuildSource · scope 登记"] --> Requested["requested 观察"]
    Requested --> Runner["原 runner 与清理屏障"]
    Runner --> Finished["finished 观察 · 含结果/清理状态"]
    Finished --> Validate["原写入围栏 / 源码与快照核验"]
    Validate -->|"实际归档成功"| Archived["archived 观察 · preview/source commit"]
```

以上是同 attempt/revision 的观察顺序，不是新的持久状态；finished 不能保证后续归档，缺少某阶段也不从邻近记录推断。观察失败不改变原构建/清理结果，旧 attempt 的收尾记录不恢复其写入资格。显式 resume 继续分配新 attempt/revision；反馈只可沿受验证的 previous-attempt 边关联根 API 准入，所选尝试的工具/CAD 仍单独冻结。新 capture 的 trace 有 64 候选事件/64 KiB 上限，整体 events 文件仍限 256 KiB，晚导出与旧包不重算。[字段、缺失和计时边界](api-contract.md#冻结所选操作的阶段关联)

### 用户主动停止与清理回执

受管模式的停止复用 `failed` 尝试终态。API 在同一事务内写失败围栏、`attempt_finished` 和单次 `attempt_stop_requested`，保留输入修订、检查点与预览。以下 pending/cleaned/blocked 仅表示受管停止回执的清理状态。

```mermaid
flowchart LR
    Running["精确 sid / aid / revision 的当前受管目标"] --> Accepted["持久受理 · attempt failed / session idle · cleanup pending"]
    Accepted --> Barrier["阻止新受管目标 · 关闭 CAD scope · 等待可确认的启动与清理"]
    Barrier -->|"单机 · 相关资源已清理"| Cleaned["cleanup cleaned · 释放准入占位"]
    Barrier -->|"启动不确定或清理失败"| Blocked["cleanup blocked · 保留准入占位"]
    Barrier -->|"项目模式 · CAD 已排空且 settle 确认"| Cleaned
    Barrier -->|"单机 · 实际停止目标 · socket 已关闭 · CAD 已排空"| Proof["持久 recovery_ready · 原停止及精确 Agent CID"]
    Proof -->|"删除 Agent 并持久记录完成"| Cleaned
    Accepted -->|"项目模式重启 · reset 已清理本部署受管资源"| Cleaned
    Blocked -->|"项目模式重启 · reset 成功"| Cleaned
    Accepted -->|"单机 API 重启且无 cleaned 回执"| Recover["持受管锁核对原失败围栏、证据与 daemon"]
    Proof -->|"API 在后半清理窗口中断后重启"| Recover
    Blocked -->|"单机重启重新核对原证据"| Recover
    Recover -->|"完整证据 · 精确 CID 已移除/不存在 · 无额外容器反证"| Cleaned
    Recover -->|"缺证据、绑定矛盾或清理未确认"| Blocked
    Cleaned -. "用户另行提交明确新要求" .-> New["既有入口创建新尝试与修订"]
```

首次返回 202 pending；相同停止请求只读回原接受事件及最新清理事件，pending 为 202、cleaned/blocked 为 200，永不转向后继尝试。停止也覆盖尚未启动的排队目标，须先确认前驱清理。若最终归档已先完成，停止按旧尝试拒绝；中间预览仍保留。受理停止后不走意外退出的自动接替，failed 也不能通过 `/resume` 变回 running。

单机 managed 用 `attempt_stop_recovery_ready` 记录内部清理证据。它仅由原实际执行在启动确认、私有 socket 关闭、CAD scope 关闭且 drain 成功后记录，绑定原停止事件/修订、数据根 owner、daemon 和唯一完整 Agent CID。记录后仅按该完整 CID 删除 Agent，确认移除并再次核对 daemon 后才用原 `attempt_stop_cleanup` 记 cleaned。证明阶段任何身份、daemon 或存储错误均保留 blocked，不按名称兜底为成功。

单机重启只在完整证据与原 current failed/session idle 仍相符、同 daemon、精确 CID 清理确认且无额外同 attempt 容器反证时，将原 pending/blocked 结算为 cleaned。无证据的旧停止、排队目标、启动失败或排空不明继续保留阻塞，不从空容器列表推断完成，不回填证明。新要求须在清理完成后从明确归档基准进入原消息/参数流程，旧检查点只保留审查用途。详见[停止与恢复边界](architecture.md#用户主动停止受管目标)。

### API SIGKILL 后的启动结算

项目模式先持写入锁并请求 manager `reset`。确认 manager 清理本部署的项目容器、网络与 runner 后，API 将仍在运行的当前对话或参数尝试记为失败，结算待处理的停止回执。独立 STEP 任务由原领取协议恢复。启动不重发模型请求，未确认清理则不开放服务。

单机 managed 按以下容器证据结算。

```mermaid
flowchart LR
    Restart["同一规范化数据根 · 受管 API 重启并持有监督器锁"] --> Inspect["精确 owner 过滤 · inspect CID 与 session/attempt 标签"]
    Inspect -->|"匹配数据库当前 running 尝试和修订"| Settle["事务：attempt failed、session idle · 只追加一次结束事件"]
    Inspect -->|"同 owner 但无当前 running 匹配"| Keep["不改尝试历史 · 不推断管理身份"]
    Settle --> Remove["按本 owner 的精确 CID 移除并确认"]
    Keep --> Remove
    Remove -->|"全部确认"| Ready["LISTENING · 不自动 resume 或构建"]
    Remove -->|"清理失败"| Failed["启动失败 · 不提供 HTTP 服务"]
```

结算保留原 `input_revision`、`current_attempt_id`、检查点、基准与 `current_preview_id`；`failed` 状态使旧修订写入失效。同一受管尝试由多个容器证明时只结算一次。保留检查点不使 failed 尝试重新满足 `/resume` 条件；后续明确新请求使用现有入口创建新尝试和修订，不自动恢复 CAD 半成品。非本 owner 容器不清理；同 owner 的 completed/stale 容器可以清理但不改写其终态。没有匹配容器的手动 running 行或尚未启动的新目标不能被推断为可结算对象。

这一转换与正常关停、API 在线时 Agent 退出后的自动接替不同。它只处理有明确容器证据的中断，不能保证所有 running 行恢复；Docker create 晚到、启动中再次崩溃和数据目录迁移不在该有限启动恢复保证内。

## 会话事件订阅

```mermaid
stateDiagram-v2
    [*] --> Snapshot
    Snapshot --> Snapshot: 按 before_revision 补齐旧页，保留实时游标
    Snapshot --> Stream: 单会话已协商 h2 或 h3
    Snapshot --> WS: 单会话协议未知或 HTTP/1
    Stream --> WS: 下行中断或超时
    WS --> SSE: 升级失败或断开
    SSE --> Poll: 建连失败或断开
    Poll --> Snapshot: 退避重连
```

旧页补读与订阅并行。首屏的 `event_cursor` 是同一会话的已提交事件上界，旧页的 `before_revision` 是下一页的排他修订上界。补旧页只合并历史记录，不能推进实时游标或替换当前尝试。按预览、尝试和事件的各自 ID 去重，回到旧版时仍按精确 ID 选取。

连接状态独立于尝试状态。订阅从最后成功合入的 ID 续接。断线、大事件通知或积压时用 GET 补取，按会话和事件 ID 去重，永不因此重发 POST。切会话或卸载时取消旧读请求、订阅和定时器。全页刷新从 API 恢复，旧的多会话目录沿用轮询。

运行、排队或结算期间约每 500 ms 核对状态，以覆盖未产生事件的变更。空闲时连接正常约 12 秒兜底读取，断线约 1800 ms，全部流失败后每 3 至 60 秒退避重连。成功空清单不安排下一轮。消息历史 GET 仍仅在读取错误时约 1800 ms 重试。

### 临时模型状态

```mermaid
stateDiagram-v2
    [*] --> Thinking
    Thinking --> Text: 可见回复
    Text --> Text: 累计前缀
    Thinking --> Preparing: 工具名
    Text --> Preparing: 说明后发出调用
    Preparing --> Running: 开始工具调用
    Running --> Thinking: 带回工具结果
    Thinking --> Cleared
    Preparing --> Cleared
    Running --> Cleared
    Text --> Cleared
    Cleared --> [*]
```

项目 `plan` 将可见增量和工具名传回 API，API 核对配置代次后发布。草稿绑定当前会话、执行与输入修订。收到终态、连接断开或切会话时撤掉，不能替代正式回复、授权或检查点。截断不触发工具。

「已接收 · 启动中」来自尝试写事务中的同一个会话事件。POST 回执、订阅与刷新按事件 ID 合并。旧容器启动或清理期间也可接受多次纠偏。清理完成后监督器选择最新目标执行。受管构建由 API 记录 `cad_build` 进展，清理或启动失败沿用原有失败事件。旧修订的候选写入始终由事务围栏拦截。

生产 API 正常关停时先停止接收新请求，再终止本次执行、等待已登记构建结束并取得清理结果。项目模式另等 manager 确认收尾，单机模式直接移除协调容器。无法确认移除时记录需重启清理，不将 API 退出当成清理成功。已接受且仍在运行的 CAD 尝试结算为失败，保留上次成功预览。完成的切片及队列按原 ID 恢复。 [单机关停说明](single-host-deployment.md)

## 对话提交与历史回放

```mermaid
stateDiagram-v2
    [*] --> Editable: 当前标签页的会话草稿
    Editable --> Editable: 仅在草稿为空时手动取回已关闭页的记录
    Editable --> Retryable: 手动取回的记录仍有原提交待核对
    Editable --> Drawing: 在聚焦模型或精确剖面绘制
    Drawing --> Editable: 取消手势或完成并添加勾选标签
    Drawing --> EnteringText: 点下原视图位置并捕获原画幅
    EnteringText --> Editable: 取消或保存纯文本并添加勾选标签
    Editable --> Pending: 冻结文字、勾选项、版本、可选源码目标和提交 UUID
    Pending --> Pending: 可继续编辑下一份草稿
    Pending --> Editable: 明确拒绝，保留草稿并允许修正
    Pending --> Retryable: 服务错误或回执不可用
    Retryable --> Retryable: 只读核对未找到或不可用，保留原提交
    Retryable --> Editable: 核对到同一消息，保留后续编辑
    Retryable --> Editable: 放弃本地重试，保留草稿，不取消服务端任务
    Retryable --> Pending: 用原 UUID 和原载荷重试
    Pending --> Editable: 核对持久回执，清除已接收且未再更改的项
```

- 仅保存消息不启动构建。managed 的授权请求通过 [普通消息入口](api-contract.md#普通消息的源码执行上下文)接受建模尝试或显式文件操作。
- 本地草稿按浏览器标签页和会话保存。支持 Web Locks 时刷新可续用本页记录，关闭的标签页留下的记录只能在原会话空草稿处明确取回，不发送消息或覆盖已有草稿。不支持 Web Locks 时只在本页 sessionStorage 保存，关闭后不保证恢复。文字编辑、勾选变更和重新添加附件都更新本地版本。回执仅对当次提交的版本生效。明确拒绝后输入仍可编辑，结果未确认时可用原提交重试。
- `Retryable` 在可用 localStorage 已保存后可跨刷新保留；读取历史不让它自动进入已确认状态，也不自动 POST。用户明确重试仍使用原 UUID、正文、附件和源码目标，只有匹配回执才清除本次未改动项；存储失败或写入前卸载不在此保证内。[对应 API 契约](api-contract.md)复用这一既有状态，不新增消息或尝试状态。
- 历史边环取冻结的 CAD 边集合。历史剖面单独打开只读标签，用原预览、修订、截线、显示方向和观察状态回放。活跃切面调整后仍可回看旧修订，API 重启后也无需重新求交。圈选、画笔、文字及箭头用原模型相机或冻结剖面显示数据回放，在窗格尺寸变化时保持捕获画幅。

### 对话文件的暂存与绑定

```mermaid
stateDiagram-v2
    [*] --> Staged: 当前会话收完、核对字节且有暂存额度
    [*] --> Gone: 取消先于上传完成
    Staged --> Staged: 同载荷重试、未勾选或发送失败
    Staged --> Gone: 取消或超时
    Staged --> Bound: 明确选择并与消息一起提交
    Gone --> Gone: 迟到上传不能恢复
    Bound --> Bound: 重试原消息或重读历史
```

[文件回执](api-contract.md#对话文件回执)绑定原会话。首次暂存固定显示名或无名状态。同一文件 ID 重传不改名，发送时按完整回执核对。API 在同一个 `BEGIN IMMEDIATE` 事务内清理过期正文、处理同 ID 重放，再对新增文件核对当前会话的 16 份及 8 MiB 上限并写入。只有 Staged 占暂存额度。重试不重复占用，取消、到期和发送释放额度。上传失败不动草稿中的其他选择。取消和发送在同一数据库写入边界竞争，取消先提交则发送整条回滚，发送先提交则拒绝取消。普通发送文件不请求源码处理。冻结标注可同发，回放仍按原预览。此流程没有新建会话、切换模型或排队转换的步骤。

## 版本化源码构建

```mermaid
flowchart LR
    Doc["暂存 FCStd"] -->|普通发送| Saved
    Doc -->|明确只读导入 · 工作台口令 · 无模型且当前修订吻合| Import["201 · fcstd_import · 绑定消息附件"]
    Import -->|隔离读取缓存实体并核对原件| Baseline["只读根版 · 可预览和下载"]
    Import -->|不支持或校验失败| NoModel["保留原附件，不创建预览"]
    Baseline -->|同版标注 · 受管设置| Param["201 · fcstd_parameter · 冻结父版与所选几何"]
    Param -->|按需查标注、间距或干涉| Param
    Param -->|模型答复或无效提案| Done
    Param -->|ask| Q
    Q -->|同版导入件与原选区| Param
    Param -->|已核实独立长方体 · 唯一目标件 · 旧值与目标通过校验| Copy["隔离执行原生单属性重算"]
    Copy -->|回读一致| Child["新增 FCStd 子版和网格 · 保留父版"]
    Copy -->|校验失败| F
    File["暂存 model.py"] -->|普通发送| Saved["仅保存附件"]
    File -->|显式构建 · 工作台口令 · 无模型且当前修订吻合| FileRoot["201 · freecad_file · 绑定文件并冻结原文"]
    SelectedSource["同项目选版新建会话 · 修订 0"] -->|只保存来源与文件身份| SourceReady["等待明确构建，可恢复"]
    SourceReady -->|工作台口令和源版本复核通过| FileRoot
    SourceReady -->|过期或错绑| NoCopy["拒绝执行，保留原版"]
    FileRoot -->|不请求模型| Root
    R -->|按需查原生能力 · 只读| R
    R -->|首件或追问参数错误 · 不启动 CAD| R
    P -->|工具参数错误或导入件旧值不符 · 保留本轮| P
    R["201 · 空白首件 · provider_source"] -->|ask| Q["等待同一配置下的补答"]
    Q -->|API 重启 · 首次配置与原服务和模型匹配| Authorize["等待用户确认恢复这条追问"]
    Authorize -->|原版与原问题仍有效 · 只换授权不发消息| Q
    Q -->|明确补答，空目标| R
    Q -->|明确补答，原版与原提交| Check
    Q -->|过期或目标不符| StopReply["拒绝续接，保留草稿"]
    Q -->|另发新要求| Fresh["按新消息独立处理"]
    R -->|create_and_build · 冻结引擎与 model.py| Root["协调器暂存冻结的首件源码"]
    Root --> Verify["API 核对冻结文件或精确补丁"]
    R -->|普通回答或无效操作| Done
    Done -->|仅已完成的普通回复 · 下一次同会话同版同配置发送| History["附带前一轮文字 · 仍以新消息的授权和目标为准"]
    History -->|空目标| R
    History -->|有目标| Check
    S["固定预览 ID 和源 commit"] -->|工作台口令通过 · 手调已声明字段| E["读取并应用本轮编辑"]
    Redo["用户在受管子版选择纠正，打开其父版"] -->|父版与所选候选匹配 · 发送补充| S
    Redo -->|切换版本 · 保留草稿| Redo
    S -->|provider_source| Check{"已勾选引用都属于冻结基准"}
    Check -->|否 · 请重新选择| Done
    Check -->|是 · 发送编号与摘要| P["模型按意图选择，API 持有配置代次和基准"]
    P -->|ask · 暂停并保留有效回执| Q
    P -->|按需查询几何或源码| P
    P -->|模型选择两个面或边| Gap["核对归档、实测最短距离"]
    Gap -->|保留原版回执| P
    Gap -->|可恢复失败 · 交回原因| P
    P -->|两件可查且模型请求干涉检查| Common["核对归档并计算交集体积和最小间隙"]
    Common -->|写入父版实测回执| P
    Common -->|可恢复失败 · 交回原因| P
    P -->|任一处冲突则整组拒绝，交回模型| P
    P -->|同一底稿的 1–4 处替换，复核设置、修订与目标工件| E
    P -->|模型答复或未通过校验| Done["结束，不创建预览"]
    E --> Verify
    Verify --> Fenced["早期核对修订 · 登记到尝试 CAD scope"]
    Fenced --> B["一次性离线 CAD runner 完整重算"]
    B -->|可识别的 FreeCAD 程序或几何错误| Repair["已清理 runner · 交回本次草稿诊断"]
    Repair -->|读取草稿片段或返回可恢复错误| Repair
    Repair -->|同配置与修订 · 核对修改范围| B
    Repair -->|追问 · 无有效稿| Q
    Repair -->|答复 · 无有效稿| Done
    Repair -->|未完成后续修改| Retain{"已有本轮有效稿且授权和清理有效"}
    Retain -->|是 · 保留稿与其源码和回执| A
    Retain -->|是 · 另有追问| NewQ
    Retain -->|否| F
    B -->|FreeCAD| Native["核对可编辑特征与重开后 BREP"]
    Native -->|版本、特征、选定工件和其余工件核过| Draft
    Native -->|缺失或不一致| Retain
    B -->|CadQuery 校验通过| Draft{"已核验草稿 · 是否属于当前授权的模型回合"}
    DataOnly["导入 FCStd 的已授权原生数值操作"] -->|隔离重算，核对父档和预期参数| Draft
    Review -->|数据型副本仅再调原字段| DataOnly
    Draft -->|手动提交| A["当前修订 · 源码 commit 和候选同时可见"]
    Draft -->|同一模型回合| Review["模型取得本次构建回执和几何概况"]
    Review -->|查当前草稿、读源码、查两件干涉| Review
    Review -->|局部修正 · 不变更原始父版和授权目标| B
    Review -->|正文答复或明确标注未完成复核| A
    Review -->|ask · 归档并锁定此候选| NewQ["等待补答 · 新版本重新选择几何"]
    NewQ -->|核对此版和源码提交| Check
    E -->|冲突| F["失败 · 现有候选保留"]
    B -->|构建或校验失败| Retain
    Fenced -->|修订失效或 scope 已关闭| X["拒绝构建或归档 · 现有候选保留"]
    B -->|修订失效| X
```

`ask` 后会话空闲，尝试查询显示 `awaiting_input`。空白首件和已有版本使用相同的 `source_question`。补答应带原提问 ID 和当前输入修订。核对原标注编号、最后源码窗口和测量结果，浏览另一版时不能改用该版。另发要求不继承问题。相同提交号重放返回原回执。

恢复时核对会话、当前输入修订和原目标。补答失败且没有新预览时，只有最近一次失败所属的原问题可恢复。恢复后可以取回原答复并编辑，发送时使用新的提交编号。API 重启或重新保存相同服务与模型后须明确授权该问题。换服务、换模型、清空配置或问题失效时，用户须另发完整要求。历史记录仍可阅读。

## 手调 CAD 参数

用户从明确选定的归档读取参数。只有服务端能核验声明、冻结源码与 Git 提交时才提供可编辑字段。写入与纠偏均须工作台口令。

```mermaid
flowchart LR
    Select["原版和声明"] --> Guard{"口令、修订、字段、范围和步进有效"}
    Guard -->|否| Reject["拒绝并保留原版"]
    Guard -->|是| Edit["按声明生成精确补丁 · 受管隔离构建"]
    Edit -->|纠偏 · 原尝试失效| Guard
    Edit -->|归档前复核未通过| Reject
    Edit -->|当前尝试且参数相符| Child["独立子版 · 返回 result_preview_id"]
```

同一提交号重试只读取原回执。失败保留最近成功归档。审批、切片、确认和队列继续绑定原预览。[手调参数契约](api-contract.md#版本化手调参数)

## 预览与标注不变量

```mermaid
flowchart LR
    Scratch["暂存 manifest、资产与完整源码包"] --> Check["校验文件集合、摘要、索引与 GLB 绑定"]
    Step["显式导入 · 原 STEP 或 FCStd 与只读来源"] --> Check
    Check --> Fence["事务内核对执行、输入修订号、CAD 模型与基准"]
    Fence -->|"同一 SQLite 事务"| Snapshot["bound 预览 · 全部字节与 CAD/API 身份关联"]
    Check -->|"无效或混装"| Reject["拒绝 · 无部分写入，不移动指针"]
    Fence -->|"旧执行或基准错配"| Reject
    Snapshot --> Current["更新会话当前预览"]
    Snapshot --> Events["追加 preview 事件"]
    Snapshot --> Annotation["标注 · API preview_id + 命名空间引用"]
    Snapshot --> Resolve["resolve · 原始完整 CAD reference 与 locator"]
    Snapshot --> Download["按固定预览 ID 下载完整资产"]
```

- API 保存 manifest、模型、索引、源码等全部原始字节，核对清单的字节数和 SHA-256，不把暂存路径或硬链接当快照。返回成功前已提交事务；后续暂存变化不影响下载。
- 标注的 `reference.preview_id` 必须与请求路径一致，`kind + entity_id` 必须出现在该版派生清单中；面/边 ID 使用 `part_id/element_id`。新版复用相同局部编号也不能接收旧版 API 引用，历史标注保持原绑定。
- `resolve` 从已归档索引返回原始完整 CAD reference 和 locator，不需要本地 sidecar，不改写 CAD preview ID；它不调用 CAD 内核或执行跨版拓扑映射。
- 不提供覆盖预览、资产或身份关联的接口。候选补充材料有独立追加状态，写入时绑定具体预览。
- 文件/索引/GLB 的绑定校验依赖可信 producer 的 manifest，不能代替 CAD 几何语义、尺寸或可打印性验证。完整信任边界见[快照校验](snapshot-validation.md)。

schema 1 历史快照在升级后保留 `legacy_unverified` 状态；模型、元数据和标注仍可读，`resolve` 返回 `409 unbound_preview`。升级不把旧预览转成 `bound`；需要新执行提交完整包来创建新的绑定预览。

[只读 STEP 会话](project-sessions.md#从单实体-step-开始只读会话)沿用同一项目写入检查。Worker 只写自己的临时目录。API 在原尝试仍有效时一次提交全部资产、预览与完成事件，回滚不留下部分预览。导入的 STEP 和无源码 FCStd 均无下节的源码入 Git 步骤。只读约束不能靠省略基准或改用通用快照接口绕过。

## 候选源码入 Git

```mermaid
flowchart LR
    Input["验证完整 CAD 快照"] --> Fence["SQLite 写事务 · 核对尝试、修订、基准"]
    Fence --> Pin["API 写本地 Git 对象并固定预览引用"]
    Pin --> DB["登记 commit、快照、事件和可选完成状态"]
    DB --> Visible["SQLite 提交 · 预览及源版本可读"]
    Fence -->|旧尝试或错配| Reject["拒绝且不改变当前候选"]
    Pin -->|Git 失败| Reject
    DB -->|SQLite 回滚或中断| Hidden["可能留有私有 Git 引用 · API 历史不可见"]
```

迟到尝试在 Git 写入前被围栏拒绝。Git 写成功后若 SQLite 回滚，私有引用可留作诊断，API 历史以已提交的 SQLite 登记为准。进程重启后，API 在读取源码清单或交付归档时重新校验已登记的 Git 源。发现缺失时拒绝源码校验和正式下载，迁移不会为旧预览创建提交。 [历史失败记录](cad-source-git-validation.md)

## 候选补充材料

```mermaid
stateDiagram-v2
    [*] --> Requested
    Requested --> Rejected: 候选未归档 / 错配 / 围栏过期
    Requested --> Replay: 同 UUID 与相同载荷
    Requested --> Preparing: 初次提交
    Preparing --> Rejected: 无效媒体 / 剖切失败 / 围栏失效
    Preparing --> Replay: 并发请求已提交同一材料
    Preparing --> Appended: 一次事务保存素材与事件
    Appended --> [*]
    Rejected --> [*]
    Replay --> [*]
```

仍为当前且修订匹配的 `running` 和 `completed` 尝试可追加。相同 UUID 的同内容重试返回同一个事件 ID；改内容或目标会拒绝。切换尝试后写入失效，已保存的材料继续按旧预览回放。材料写入不推进会话、尝试状态或审批流程。

## 只读剖面进程

```mermaid
stateDiagram-v2
    [*] --> Cold
    Cold --> Reading: 首次 section 按需启动
    Reading --> Idle: 回执匹配且原结果校验通过
    Idle --> Reading: 新暂存目录，重读冻结 BREP
    Reading --> Cold: 取消、失败、超时或已完成 128 次
    Idle --> Cold: 空闲 60 秒或发现子进程退出
```

API 沿用两个查询名额。普通剖面占用复用进程时，并发的第二条查询走原单次进程，不排队。名额已满时返回 `503 cad_busy`。复用进程每次限时 30 秒，异常时丢弃该进程，当前请求不重放。API 关闭时终止并回收子进程。切面修订仍由调用端提供，历史查询可完成，客户端按版本与修订丢弃过期响应。此过程不改变项目写入许可、建模任务或持久状态。[查询契约](api-contract.md#实时-cad-查询)

## 附属 CAD 查询

```mermaid
flowchart LR
    View["已绑定的原始 3D 视图 · 测量 → 最短距离"] --> First["选第一个面或边"]
    First -->|选另一处可辨认的面或边| Request
    First -->|切换版本或退出工具| Clear["清空选择，取消未完成的请求"]
    Request["固定 API 预览 ID 与查询参数"] --> Archive["读取归档 BREP 与索引"]
    Archive --> Kernel["CAD 子进程"]
    Kernel --> Result["剖面 / 拾取方向 / 边环 / 测量结果"]
    Kernel -->|两条不同的面或边引用| Gap["裁剪几何最短距离与一对最近点"]
    Gap --> Apply
    Request -->|"无效引用或无绑定"| Error["查询错误"]
    Kernel -->|"失败或超时"| Error
    Result --> Apply["调用方核对预览、BREP 摘要、切面 ID 与修订"]
    Apply -->|"仍匹配"| Current["显示绑定版本的查询结果"]
    Apply -->|"已过期"| Discard["丢弃该响应"]
```

剖面实切、重合、空、点接触均是正常结果。边环可返回多候选，由调用方选定。查询允许判断历史快照，也允许同一切面的不同修订独立返回。查询前后会话状态、候选指针、预览及归档保持一致。晚到结果由调用方按切面身份过滤，API 不维护切面的“当前修订”。重启后从归档重新计算。[HTTP 契约](api-contract.md#实时-cad-查询)

浏览器在有归档 BREP 的模型中提供“测量 → 最短距离”。依次选两个面或边，核对高亮对象和内核最近点连线。原有“两点距离”仍按点选位置计算。切换预览后清空当前测量，迟到的结果不得标在新版本上。

3D 测量响应绑定所选预览及原生引用。核对最短距离时，用两最近点的欧氏距离复核毫米值。平行面可有多个等距解，零距离只表明所选几何相触或相交。非圆边仍可查询并返回 `unsupported`，无孔径数值。剖面测量随当次预览、切面 ID 与修订读取既有截线。浏览器直接测量不追加会话事件。受管对话中由模型调用时，API 另将实测回执写入这次对话。

多工件比较的 `comparison_section` 是只读查询：冻结候选与实际基准 → 核对同一报告、部件及区域摘要 → 对 3D 资产对应的区域 BREP 求剖面 → 返回剖面及比较绑定。未配对或无区域返回 422，不计算猜测差异；不改变会话、尝试或候选状态。原模型剖面和旧差异输出继续可用。[对应 API 契约](api-contract.md)

受支持的根级单件 legacy Diff 沿同一只读序列，用 `legacy-diff:<报告原字节 SHA-256>:solid-difference-1` 选择唯一已归档区域；不新增持久状态或改写归档。浏览器核对当前 pair、报告/区域摘要及切面 ID/修订后才使用结果，切版后丢弃旧响应。区域查询绑定与 legacy GLB 格式独立，普通完整模型 `section` 保持独立。[对应 API 契约](api-contract.md)

## 模型 Viewer 的零件显隐

```mermaid
stateDiagram-v2
    state "常规显隐" as Browsing
    state "独看指定零件" as Isolated
    [*] --> Browsing: 打开已绑定预览
    Browsing --> Browsing: 切换眼睛或按名称选择
    Browsing --> Isolated: 记住原显隐并独看
    Isolated --> Isolated: 独看另一个零件
    Isolated --> Browsing: 恢复独看前的显隐
    Isolated --> Browsing: 切换眼睛并采用调整后的显隐
```

各模型标签独立保存显示状态。导航器跟随聚焦模型，只读展示其状态。有显隐变更时清理该 Viewer 的临时拾取、测量和边环高亮，隐藏的选中项也会清除。模型笔迹捕获该画幅的显隐；回放读取冻结记录。历史原生标注定位时可在目标 Viewer 恢复被引用的零件。精确剖面、预览归档和切片保持完整模型。新的参数快照不继承旧版零件选择或显隐。 [历史记录](multipart-review-validation.md)

## 本机反馈冻结与有界动作记录

反馈生命周期独立于 attempt：原一次性 `/feedback` 引用已有归档 base/result 的 running、completed 或 failed 操作，不恢复、不取消，也不生成新候选。该路径仍不覆盖无归档版本；下方 capture 可省略版本，但必须有已存 event/attempt。源消息只精确绑定所选 attempt，不从前驱或接替尝试猜回溯。动作由客户端显式 HTTP 报告，校验同 session 后加入全当前 API store 的环；超出 200 条或 65,536 字节即淘汰最旧记录。读取/导出仅按所选 session，保留该 session 的淘汰计数，不把动作报告当作已观测的浏览器手势。

切片盘查看沿用这条动作环：明确打开结果、并排打开或选盘先建立内存意图，只有对应归档刀路摘要核验且 Canvas 就绪后才消费意图并发出一次 `slice_plate_opened`。新点击替换旧意图，隐藏或关闭标签取消未完成意图；刷新、自动恢复、轮询和层调整不建意图。晚到结果须仍匹配原 session/preview/slice/plate，POST 失败不阻断查看且不重试，迟到回应不改 Viewer。API 复用历史盘校验，只接受同会话、已批准预览下的 `ready` 切片及实际盘，不改 slice/approval/queue 状态。[动作字段与边界](api-contract.md#本机反馈快照)与原反馈冻结状态分开。

```mermaid
flowchart LR
    Input["选 event、已归档 base/result、期望/实际和显式证据"] --> Bind["同 session / attempt 绑定检查"]
    Bind --> Freeze["同一事务 · 有界历史与允许字段投影 · 过滤统计"]
    Freeze --> Pack["固定成员 · tar/gzip · 大小及摘要"]
    Pack --> Saved["不可变 manifest 与包字节 · 201"]
    Bind -->|"引用或内容不合法"| Reject["拒绝 · 不产生反馈"]
    Freeze -->|"投影或容量失败"| Reject
    Pack -->|"打包失败"| Reject
    Saved -->|"同 UUID / 同载荷"| Replay["200 · 原反馈回执"]
    Saved --> Download["GET · 原压缩包摘要复核"]
```

创建后，新增消息/事件或动作环淘汰都不更新原反馈。显式选中的旧版附件仍带原 preview/commit，未选证据不被补入；同 UUID 换载荷拒绝。没有上传、issue、模型或切片后续状态，schema 9 只新增三张反馈表。当前实现与实际验证范围见[对应 API 契约](api-contract.md)。

### 捕获后延迟填写

```mermaid
flowchart LR
    Input["显式 event + attempt · 可选源消息/版本"] --> Capture["同一事务 · 净化核心字节 + inclusive cutoffs"]
    Capture --> Frozen["不可变 capture · 201"]
    Frozen --> Read["GET · 原 manifest 摘要"]
    Frozen --> Later["稍后填写描述 · 显式选截止前证据"]
    Later --> Export["复用核心字节 · 生成独立不可变包"]
    Later -->|"迟到证据 / 绑定或完整性失败"| Reject["拒绝 · 原 capture 不变"]
    Frozen -->|"同 submission / 同载荷"| Replay["200 · 原 capture"]
    Export -->|"同 submission / 同 capture 与载荷"| Receipt["200 · 原反馈包回执"]
```

捕获后会话可继续产生消息、事件和候选，不推进原 capture 的 cutoff；`version=null` 永不后补。export 不读取 latest history，不修改 capture；不同 submission 允许同 capture 的独立描述，换载荷复用 UUID 则拒绝。单 capture 的核心与 manifest 限 1 MiB，最终包限 8 MiB；均受总体预算约束，没有后台回收，也不新增建模/恢复状态。[对应 API 契约](api-contract.md)

### 显式丢弃反馈草稿

```mermaid
flowchart LR
    New["新 capture · 冻结显式丢弃策略"] -->|"核验未导出 · POST discard {}"| Gone["200 discarded · 保留紧凑身份"]
    New -->|"export 先提交"| Exported["既有不可变包 · discard 409"]
    Legacy["旧 capture · 无策略标识"] -->|"discard"| Protected["409 legacy · 原内容不变"]
    Gone -->|"重复 discard"| Gone
    Gone -->|"GET / image / export / 原创建重放"| Rejected["410 discarded · 不复活"]
```

discard 与 export/上传复用 IMMEDIATE 事务串行，先核验同 session 包的真实归档关联及预算，再原子保存四项身份、删除该草稿核心与图片。旧 capture 不升级为可丢弃，已导出或无法证明未导出时拒绝；原创建 UUID 换载荷仍 409。删除身份跨重启保留并计入预算，满额可回收逻辑额度，未知计量仍阻塞。关闭、刷新或其他请求失败不触发自动丢弃；显式 discard 丢失回执时可重试同一目标确认。没有文件系统删除、物理空间缩小或安全擦除承诺，也不改变 Agent/模型归档状态。[对应 API 契约](api-contract.md)

### 冻结成功切片的选中盘

capture 可引用明确 `ready` slice job 的盘号，经批准关联验证其 preview/session/source commit。它不使切片确认、不入队，也不把 slice job 变为 CAD attempt。选盘后的 `process.json` 随 capture 固定，晚填导出不重读切片；后到切片或新版不更新旧包。盘号不存在或归属不符拒绝；非 ready 的盘结果暂不支持，可继续使用原不选盘的操作反馈路径。schema 和建模/切片生命周期不变。[对应 API 契约](api-contract.md)

### 用户晚填材料

`capture frozen → explicit image upload (optional, immutable) → export with body/selected image IDs`。图片的本机上传是 capture 下的独立不可变记录，不改变原操作时间、核心文件或 cutoff；允许捕获后上传，但不能转移到其他草稿。上传重试同 UUID/内容返回原记录，换内容拒绝，事务内核对每草稿 4 张/6 MiB 预算。export 是最终正文与选择的冻结点，无可变正文草稿，也不自动选择所有上传图片；不同 export submission 仍产生独立包。无图、无正文的新字段缺省请求保留旧去重语义，旧包下载不重建。失败上传/导出不改变 capture 或已生成包；没有建模、切片、打印或外部 issue 状态转换。[对应 API 契约](api-contract.md)

### 反馈整体预算

反馈持久预算拒绝不新增生命周期状态。合法重复请求先返回既有对象；新写入在原事务中核算，超额 507、无法证明计量 503，都不提交新草稿/图片/包或部分关联行。动作环原有淘汰也随该事务一起回滚，不以额度不足为由额外删内容。重启读取已保存限额与实际行，不能通过新会话或重启绕过；旧内容超额仍可读，管理员显式调小上限不会修改旧状态。[对应 API 契约](api-contract.md)

## M3 · 模型审批和切片确认

```mermaid
flowchart LR
    Preview["冻结的 bound CAD 预览"] -->|打开准备切片或明确选版| Target["工作台固定目标 UUID 与 manifest"]
    Target -->|多件 · 本版清单核验| Modes{"明确选择整模或分件"}
    Modes -->|整模或每盘均选一件 · 同版画布就绪| Submit
    Modes -->|来源失效或选件不完整| Target
    Target -->|单件 · 当前编辑区同版 GLB 与画布就绪| Submit["用户点击审批"]
    Target -->|缺档、切走、加载中或失败| Blocked["禁止提交"]
    Blocked -->|恢复原版或显式重选后重新核对| Target
    Submit -->|"API 核对所选 UUID 和 manifest 摘要"| Approved["不可变模型审批"]
    Preview -->|"按同一预览追加"| Material["文字、图片或精确剖面，可回放"]
    Approved -->|"提交 UUID、固定预设、逐盘摆放与支撑"| Request{"已有提交回执？"}
    Request -->|"同 UUID 同请求"| Replay["返回原 202，不触发作业转换"]
    Request -->|"未收到有效回执"| Unknown["原标签保留提交 UUID，GET 复核任务"]
    Unknown -->|"用户明确按原配置重试"| Request
    Request -->|"同 UUID 换审批或配置"| Conflict["409，保留原作业"]
    Request -->|"新请求获准执行 · 同事务绑定各盘工件与摘要"| Running["切片作业 running"]
    Running -->|"同次 CLI 输出核对模型摆放、首层足迹及盘绑定后原子归档"| Ready["作业 ready · 凭证与资产"]
    Running -->|"执行或归档失败、服务重启发现中断"| Failed["作业 failed · 可读诊断"]
    Ready -->|"核对凭证、3MF、各盘 G-code 及归档字节"| Confirmed["不可变切片确认"]
    Confirmed -->|"客户端独立提交 M4 入队请求"| Queued["本机待打印"]
    Confirmed -->|"明确选择该 CAD 和 3MF，填写 SemVer"| Released["本地正式发布"]
```

审批一直指向用户选定的预览。新候选与其补充材料到达后，旧候选的审批及切片确认仍引用自己的冻结归档。作业身份包含审批、逐盘计划和实际配置。受理回执丢失时重发原 UUID，按原作业 ID 查询当前状态，包含 `ready`、`failed` 和中断诊断。明确重新切片时用新提交 UUID，允许同审批、同配置再切一次。旧包或摘要只允许匹配其自身的成功作业。确认记录是单独的不可变行，作业保持 `ready`，相同确认请求重复返回原确认。客户端可在确认后分别发起正式发布或入队。 [历史浏览器记录](combined-production-validation.md)

已知会话通过 `slice-jobs` 发现运行与失败项，通过原 `slices` 目录恢复已就绪归档。浏览器按切片 ID 合并记录，UUID 顺序不代表时间。自动读取列表和轮询运行项都不改变业务状态，不代替用户重试或确认。回执不确定时只从服务端重新读取。原标签显式重试即使再次收到 `running` 受理回执，仍以查询到的实际状态为准。打开结果后按原流程校验 receipt 与资产摘要。[目录契约](api-contract.md#m3--模型审批切片作业与确认)

`running` 和 `failed` 无可确认结果。完成凭证和所有正式归档资产同时可见。失败可单独保留日志，进程被强制中断时下一次持有切片锁的 API 将旧作业记为 `slice_interrupted`，放弃其暂存输出。HTTP 转换见[切片契约](api-contract.md#m3--模型审批切片作业与确认)，见[历史 M3 记录](m3-slice-validation.md)。

## M4 · 本机待打印队列

```mermaid
stateDiagram-v2
    state "待打印 · pending" as Pending
    state "归档不可用 · blocked" as Blocked
    state "已取消 · cancelled" as Cancelled
    [*] --> Pending : 切片确认和完整归档通过核对，首次入队
    Pending --> Pending : 重复入队返回原项
    Pending --> Blocked : 读取时发现源或归档缺失、损坏或错配
    Blocked --> Pending : 恢复同一份原始字节，重新核对通过
    Pending --> Cancelled : 记录首次取消时间
    Blocked --> Cancelled : 允许取消，仍显示归档错误
    Cancelled --> Cancelled : 保留原记录和首次取消时间
```

持久化的是不可变队列绑定和可一次写入的取消时间。API 对未取消项按当次完整性核对派生 `pending` 或 `blocked`，不把旧的可用状态缓存成结果。取消优先显示 `cancelled`，归档状态仍独立核对。对同一次确认的重试会保留原队列项及取消时间，归档异常时返回错误。若要再次加入队列，可创建并确认新的切片作业。

复核是独立的浏览器状态。选择原队列项与盘号后进入校验，核对通过才显示刀路。切盘或刷新会重新核对对应引用，迟到结果不能覆盖新选择。错误时清空画布，重试仍绑定原项。待打印及已取消的完整归档可复核，阻塞或缺失归档不能用其他模型代替。整个过程不改变上图中的持久状态。

切片确认、入队或取消的响应丢失时，浏览器只刷新 GET。仅在查到该切片的确认、对应的入队记录或原条目的取消状态后，才清除相应的回执缺失提示。未送达的请求保留提示，明确拒绝和归档校验错误按原错误展示。切片详情核对期间不提供入队操作，已取消记录保留只读复核入口。

`printable` 只表示未取消且归档完整的本机待打印项。状态机止于等待、阻塞或取消。 [HTTP 契约](api-contract.md#m4--本机待打印队列)

## 本地正式发布

切片确认保持不可变。已确认结果经独立发布请求校验后，创建一条不可变正式记录。`running`、`failed` 和尚未经明确确认的结果不能进入发布。同一 SemVer 与同一冻结绑定重试返回原记录；已有版本号指向不同绑定时，拒绝整个请求。

会话随后产生的新预览、新确认和服务重启不会改变已发布记录。新发布要求所选预览已有可核对的 Git commit，并保留 Commit ID 和 SemVer。升级前已发布的记录继续沿用原身份。发现 Git、CAD 或切片归档损坏时拒绝下载。若恢复同一份原始归档并通过核对，原记录可以继续下载。入队为另一项显式操作。 [历史发布记录](cad-source-git-validation.md)
