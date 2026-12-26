# 会话、执行与产物状态机

多工件比较的 `comparison_section` 是只读查询：冻结候选与实际基准 → 核对同一报告、部件及区域摘要 → 对 3D 资产对应的区域 BREP 求剖面 → 返回剖面及比较绑定。未配对或无区域返回 422，不计算猜测差异；不改变会话、尝试或候选状态。原模型剖面和旧差异输出继续可用。[对应 API 契约](api-contract.md)

受支持的根级单件 legacy Diff 沿同一只读序列，用 `legacy-diff:<报告原字节 SHA-256>:solid-difference-1` 选择唯一已归档区域；不新增持久状态或改写归档。浏览器核对当前 pair、报告/区域摘要及切面 ID/修订后才使用结果，切版后丢弃旧响应。区域查询绑定与 legacy GLB 格式独立，普通完整模型 `section` 保持独立。[对应 API 契约](api-contract.md)

以下描述 M1 预览与 M2 Agent 接替，再列后续发布约束。API 字段与请求见 [M1 API 契约](api-contract.md)，状态所有权见[架构图](architecture.md)。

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

API 沿用两个查询名额。普通剖面占用复用进程时，并发的第二条查询走原单次进程，不排队。名额已满时返回 `503 cad_busy`。复用进程每次限时 30 秒，异常时丢弃该进程，当前请求不重放。API 关闭时终止并回收子进程。切面修订仍由调用端提供，历史查询可完成，客户端按版本与修订丢弃过期响应。此过程不改变项目写入许可、建模任务或持久状态。[查询契约](api-contract.md#实时-cad-查询) · [回归脚本](../tests/warm_section_http.py)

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

以上是从现有状态推导的许可，不新增可过期租约。忙时返回活动会话，未接受的命令不会自动重发。重启时重新读取运行、Worker 和停止回执，受管模式沿用启动核对。测试应令同项目两个会话竞争，确认只创建一个尝试，再在空闲时显式重试。项目外的原独立会话维持原有语义。[项目与会话验收](project-sessions.md)

## 会话与执行尝试分别持久化

会话保存 `input_revision`、当前执行和当前预览指针；执行尝试保存独立 ID、输入修订号、基准预览、目标、检查点及暂存目录。会话可以更换执行，历史预览仍按原 ID 可读。

```mermaid
stateDiagram-v2
    [*] --> idle: 创建会话，input_revision = 0
    idle --> running: 新尝试，修订号加一
    running --> running: 当前尝试追加预览或检查点
    running --> running: 新目标替换旧尝试，修订号加一
    running --> running: 接替已停 Agent，新尝试继承检查点并递增修订
    running --> idle: 当前尝试 completed 或 failed
```

```mermaid
stateDiagram-v2
    [*] --> running: API 分配新 attempt_id 和目录
    running --> running: 预览、检查点、消息
    running --> superseded: 同一会话接受新目标或接替请求
    running --> completed: 显式完成或原子提交最终候选
    running --> failed: 显式失败或接受用户停止
    completed --> completed: 仍是当前尝试时追加文字
    superseded --> [*]
    completed --> [*]
    failed --> [*]
```

新尝试提交 `expected_input_revision`；它必须与会话一致，防止两个客户端同时把同一旧输入当成最新输入。基准预览必须属于该会话，且由调用方明确选择；API 不用“最新”替代指定基准。导入完整 CAD 快照时，还需核对 manifest 的 CAD 基准与该 API 基准保存的原始 CAD preview ID 相同；没有 CAD 绑定的旧预览不能作为新完整快照的 CAD 基准。

所有 Agent 写入在 SQLite 事务内同时检查：尝试属于目标会话、`current_attempt_id` 仍匹配、请求 `input_revision` 与会话及执行一致。预览、检查点和结束操作还要求执行处于 `running`。不满足时返回 `409 stale_attempt`，不更新当前指针、检查点或事件。文字消息可以在当前尝试完成后继续追加；更换执行后仍会拒绝旧尝试。

一个尝试可以给出多次预览及其独立的补充材料，每份预览都是新快照。M2 的最终预览提交带 `complete:true`，归档、更新指针与结束尝试在同一事务提交。新目标开始后，上一份预览仍保留原修订号与来源，直到新候选被接受。

手动模式由操作者停止进程。旧尝试仍显示 `running`，直到接替事务创建新 ID、目录和输入修订号，将旧尝试标为 `superseded`。原目标、基准和计划检查点复制给新尝试。替代进程凭这个计划回读 API 冻结的基准、再建模型。接替前保留上次候选指针，旧进程的检查点和真实文件继续由原有写入围栏拒绝。受管模式的退出检测见下节。[手动接替复现](m2-agent-validation.md)

## 显式单 Worker 的持久领取

这一分支在 `--single-worker` 下接受公开 B 与内置方垫片的类型化参数修改、受限 STEP 导入、[可选方垫片首件](#单-worker-的首件交接)、[本地改径](#单-worker-的方垫片改径)和[在线单参数编辑](#单-worker-的在线单参数编辑)。未启用时仍走原 `AgentSupervisor`。以下逐尝试 Docker 生命周期不适用于此分支。下图的等待阶段位于 API 内，此时尚无 Worker 任务。

```mermaid
stateDiagram-v2
    [*] --> Saved: 在线发送缺少 source_context，仅保存消息
    [*] --> Waiting: 已受理在线首件消息，等待模型决策
    [*] --> Waiting: 已选方垫片或盲槽板，消息标记 provider_parameter
    Waiting --> Queued: 原子写入首件计划、单参数目标或追加通孔补丁及对应任务
    Waiting --> Finished: 追问、无需建模或决策失败
    Waiting --> Interrupted: API 重启，核实未派发后结束尝试
    [*] --> Queued: 核对归属及参数、STEP 字节或方垫片计划后同事务入队
    note right of Queued
        身份不匹配的领取仍返回 409
        近期多次拒绝只影响普通建模的会话提示
        提示到期或读取失败时恢复状态未知
        阶段、项目写锁和撤回条件不变
    end note
    Queued --> Cancelled: 普通建模的精确 stop 先提交，原子结算并释放项目
    Cancelled --> Cancelled: 原会话、尝试和修订重试，只读原回执
    Queued --> Reserved: 固定 Worker UUID 预约
    Reserved --> Reserved: 领取回执丢失，原 owner 重领
    Reserved --> Claimed: 本地预约日志已同步，API 绑定日志 UUID
    Reserved --> Settled: 确认前 STEP 已取消，原 owner 核实后结算
    Queued --> Settled: 派发前过期或用户取消 STEP
    Claimed --> Claimed: 原日志重试确认，或执行状态未知
    Claimed --> Building: CAD 子进程启动后报告 cad_build
    Claimed --> Settling: 未报告 cad_build 就已写终态
    Building --> Settling: 已归档或失败，保留领取和项目写锁
    Settling --> Settled: 原 owner 对原 revision 提交 complete
```

图中 `Cancelled` 是已结算的撤回结果，`Building` 和 `Settling` 是领取期间的可见进展，数据库保留原状态集。普通建模的[会话查询和撤回](api-contract.md#单-worker-建模状态与撤回)只允许从 `Queued` 取消。撤回和领取竞争同一即时写事务，先提交的决定结果。预约一经提交，即使确认回执丢失、日志缺失、启动或退出情况不明，停止按钮和原请求都不能释放占位。等待模型决策的尝试尚无作业，STEP 始终使用单独入口。

用 `python3 -B tests/worker_claim_health_browser.py target/debug web/dist /usr/bin/chromium` 在临时目录检查[单卷恢复与配对](compose-deployment.md#排队时检查-worker)。使用生产 Web、Playwright、离线决策和 CadQuery。只恢复 API 时应见重复领取被拒、写锁保留和零 CAD 启动。读取失败、证据过期或新尝试不能继承旧提示。挂起真实会话 GET，等提示自行过期后再放行旧响应，下一次轮询返回之前仍须显示状态未知。恢复原 Worker 后在预约回执丢失处检查提示已撤除，继续确认、建模和结算一次。无需模型凭据或切片器。

构建二进制和生产 Web 后，运行 `python3 -B tests/worker_model_job_http.py target/debug web/dist` 检查会话与修订绑定、重复请求、写入回滚、领取与确认竞争、迟到写入、同项目接续和 STEP 边界。再运行 `python3 -B tests/worker_model_job_browser.py target/debug web/dist`，用 Chromium、Playwright、OpenSSL、CadQuery 和回环 HTTPS 替身，从对话撤回排队首件、重新发送，核对另一项目实际领取、授权、启动、退出结算和重启后的预览。改径撤回回执丢失后须从 GET 恢复，旧版所有归档摘要保持一致。

启动时，API 核对会话与当前尝试均为 `running`、输入修订一致，且首件目标、受理事件、原消息和冻结输入相符。首件恢复只接受尚无基准、检查点、预览和任何 Worker 任务的尝试。在线改参另需有基准、`provider_parameter` 标记和匹配的原消息、提交及临时目标，同样不得有检查点、预览或任务。API 在一个即时事务中追加可见的 `progress` 消息（`code=provider_interrupted`）和 `attempt_finished`，将尝试置为 `failed`、会话置为 `idle`，保留消息、尝试 ID 和输入修订。重启与原提交重试都不重发模型请求。用户可按当前修订发起新请求，同项目其他会话也可继续。已入队或已领取的任务仍走原结算流程。

构建 API、cad-agent 和 Web 后，用 `python3 tests/worker_provider_recovery.py target/debug web/dist` 在临时目录复验。脚本使用本机 HTTPS 替身、OpenSSL 和 CadQuery，在等待模型回复时强制结束测试 API，检查两次重启、迟到写入拒绝、显式续发和原任务及归档读回。

Store 的 owner 在首次领取时持久固定。预约和授权共占一个全局位置，任务结算前保留同项目的写入限制。job ID 等于 attempt ID，revision 必须精确匹配。`settled` 表示领取已结算，业务结果以 attempt 的 `completed` / `failed` / `superseded` 为准。API 终态不会自动释放位置。

Worker 以原子替换及文件、目录 `fsync` 保存 `reserved → claimed → spawn_pending → running → exited → settled`。每次都核对任务归属和冻结输入。

| 中断位置 | 原 owner 的恢复动作 |
| --- | --- |
| 预约已提交，领取回执或本地日志丢失 | API 仍返回 `reserved`。Worker 为原任务创建日志并确认，继续按 FIFO 处理。 |
| 已持久化 `reserved`，确认请求或回执丢失 | 仅以原日志 UUID 重试确认。核对回执后先写 `claimed`，启动前再写 `spawn_pending`。若确认前已取消，核对终态并结算，不启动。 |
| API 返回 `claimed`，本地没有日志 | 保持 `claimed_job_has_no_local_journal`。旧版本的未知领取同样处理。 |
| 本地已写 `claimed` 或之后阶段 | 只对账。若尚未写 `spawn_pending` 可证明没有启动。进程身份未知、组仍存活，或跨 PID namespace 且尝试仍 running 时保持阻塞。确认未启动或进程组已退出后才可把未完成尝试报 failed 并结算。 |

同 namespace 中须核对进程身份和组退出。执行超时先终止并确认本地进程组，不允许另一 Worker 按时间接管。

构建 `marker-api`、`cad-agent` 和生产 Web 后，运行 `python3 tests/worker_claim_recovery.py target/debug web/dist`。需要 Linux、Chromium、Playwright、OpenSSL 和 CadQuery。脚本在临时目录用 HTTPS 回环替身，从工作台创建两个项目并发送消息。代理在 API 提交后分别丢弃领取与确认回执，检查重启后每个任务只启动一次 CAD、归档摘要一致、浏览器可打开对应预览。另一组在 CAD 构建后阻断发布，移走测试日志验证阻塞，恢复原始退出证据后 A 失败且不重跑，B 正常完成。脚本还核对结算后迟到进度被拒绝，以及 STEP 在两种回执丢失后均可取消且不启动 CAD。此验收不调用真实模型或打印机。

跨 namespace 时，API 已有终态可用于结算且不再执行该任务，但只证明旧写入已被围栏拒绝，不证明旧 namespace 的资源已经退出。已有归档不因失败或结算改写；新任务必须使用正常入口的明确版本和新修订。本模式没有自动接替，旧 Docker 故障验收不能覆盖这些转换。通用入口为 `python3 tests/compose_worker_http.py --help`。

### STEP 导入回执

以下只适用于旧的 `step-sessions` 实验调用。对话附件有[独立状态](#对话文件的暂存与绑定)。

```mermaid
stateDiagram-v2
    [*] --> queued: 建立新会话和修订 1
    queued --> claimed: 固定 Worker 占位，包含预约和授权阶段
    queued --> cancelled: 清除输入并结算
    claimed --> cancelled: 写入终态并阻止结果发布
    claimed --> failed: 原生转换失败或超时后确认退出
    claimed --> ready: 复核原字节和领取后提交全部资产
```

回执与领取分别持久化。取消与发布在同一个写入边界竞争。取消先提交，后到产物不能成为预览。发布先提交，取消返回 `409 step_terminal`。已领取的任务在业务终态后仍占用项目，直到原 Worker 结算。任务进程轮询当前尝试，看到取消即终止子进程组。取消与失败的尝试都记为 `failed`，导入回执单独标识 `cancelled`。同一提交 UUID 重试只返回本次结果，重新尝试使用新 UUID 和新会话。验收见 [HTTP 到 Worker 测试](../tests/step_worker_http.py)。

## 受管容器生命周期

```mermaid
stateDiagram-v2
    [*] --> Launching: API 建立当前尝试与受限 socket
    Launching --> Running: 启动 rootless 容器
    Launching --> Cleaning: 目标已取代或启动失败，等待可确认的启动结果
    Running --> Cleaning: 完成、失败、停止或容器异常退出
    Running --> Cleaning: 目标纠偏或显式接替，事务先更新写入围栏
    Cleaning --> Launching: 旧协调 Agent 与该尝试独立 CAD 均确认清理，启动最新目标
    Cleaning --> Failed: 无检查点或一次自动接替后仍失败
    Cleaning --> Blocked: 无法确认旧容器或 CAD scope 清理
    Cleaning --> [*]: 完成或已由其他目标接管
```

每个会话分别记录 API 持久接受的最新受管目标和监督器正在启动、监视或清理的容器。纠偏事务直接推进目标与写入围栏。监督器等正在执行的 Docker 启动命令有可确认结果，再关闭旧 socket、确认移除并安排最新目标。任务可在尚未启动时被下一次纠偏取代。观察到意外退出时，API 可为仍然有效的尝试复制持久检查点并自动接替一次。显式接替先更新围栏并等到旧容器移除才响应。普通尝试接管同一会话时，监督器清理已失效的受管容器。启动结果或清理无法确认时，API 使当前受管目标失败并保留该会话占位。运行范围与验证见 [rootless Docker 验收](managed-agent-validation.md) 与[冷启动纠偏验收](cold-start-cad-corrections-validation.md)。

源码路径先使退出、被替换或停止的旧尝试失去写入资格；`Cleaning` 同时关闭其 CAD scope，取消并等待所有已登记的独立 runner 构建。接替记录可以先创建，进程仍须等待清理。取消不能丢弃正在进行的 Docker create；必须先取得可确认结果，再确认容器移除及任务结束。scope 关闭后拒绝新 build，清理失败沿用 `Blocked`，不能跳过清理启动接替者。此范围属于 API 进程内的运行协调，不增加持久任务平台。[运行与恢复边界](architecture.md)

### CAD 阶段观察不新增执行状态

```mermaid
flowchart LR
    Request["BuildSource 校验 / scope 登记"] --> Requested["requested 观察"]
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
    Barrier -->|"持久记录清理完成"| Cleaned["cleanup cleaned · 释放准入占位"]
    Barrier -->|"启动不确定或清理失败"| Blocked["cleanup blocked · 保留准入占位"]
    Barrier -->|"实际停止目标 · 启动已确认 · socket 已关闭 · CAD 已排空"| Proof["持久 recovery_ready · 原停止及精确 Agent CID"]
    Proof -->|"删除 Agent 并持久记录完成"| Cleaned
    Accepted -->|"API 重启且无 cleaned 回执"| Recover["持受管锁核对原失败围栏、证据与 daemon"]
    Proof -->|"API 在后半清理窗口中断后重启"| Recover
    Blocked -->|"重启重新核对原证据"| Recover
    Recover -->|"完整证据 · 精确 CID 已移除/不存在 · 无额外容器反证"| Cleaned
    Recover -->|"缺证据、绑定矛盾或清理未确认"| Blocked
    Cleaned -. "用户另行提交明确新要求" .-> New["既有入口创建新尝试与修订"]
```

首次返回 202 pending；相同停止请求只读回原接受事件及最新清理事件，pending 为 202、cleaned/blocked 为 200，永不转向后继尝试。停止也覆盖尚未启动的排队目标，须先确认前驱清理。若最终归档已先完成，停止按旧尝试拒绝；中间预览仍保留。受理停止后不走意外退出的自动接替，failed 也不能通过 `/resume` 变回 running。

`attempt_stop_recovery_ready` 是内部证据，不是新增尝试状态或公开操作。它仅由原实际执行在启动确认、私有 socket 关闭、CAD scope 关闭且 drain 成功后记录，绑定原停止事件/修订、数据根 owner、daemon 和唯一完整 Agent CID。记录后仅按该完整 CID 删除 Agent，确认移除并再次核对 daemon 后才用原 `attempt_stop_cleanup` 记 cleaned。证明阶段任何身份、daemon 或存储错误均保留 blocked，不按名称兜底为成功。

重启只在完整证据与原 current failed/session idle 仍相符、同 daemon、精确 CID 清理确认且无额外同 attempt 容器反证时，将原 pending/blocked 结算为 cleaned。无证据的旧停止、排队目标、启动失败或排空不明继续保留阻塞，不从空容器列表推断完成，不回填证明。新要求须在清理完成后从明确归档基准进入原消息/参数流程，旧检查点只保留审查用途。当前无 UI 或自然语言停止解析。[运行与恢复边界](architecture.md)保留历史边界；[运行与恢复边界](architecture.md)说明恢复所需证据。

### API SIGKILL 后的启动结算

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

## 工作台样件命令与纠偏

```mermaid
stateDiagram-v2
    [*] --> Attached: 对话回执已保存原 B 版孔壁附件
    Attached --> Accepted: 命令入库，推进输入修订
    Accepted --> Building: Agent 启动 CAD 子进程并写入 cad_build 事件
    Accepted --> Failed: 受管启动失败
    Building --> Failed: 构建失败且无法恢复
    Building --> Archived: 当前尝试事务归档并完成
    Building --> Superseded: 修正孔深，事务内切换写入围栏
    Accepted --> Superseded: 排队或准备阶段也可修正
    Superseded --> Accepted: 新尝试用原附件和基准重建计划
    Archived --> Reviewed: 显式打开候选的 3D 或精确剖面
```

每一次纠偏产生独立尝试，事件携带前序 ID，旧尝试保留在同一条消息下。进程恢复复制检查点，孔深纠偏按新参数建立计划。冻结的 B 版标注与候选的剖面使用各自的预览 ID。读取失败保留已打开视图并显示重试，刷新后从 API 恢复历史和当前候选。会话当前预览在完成归档前继续指向上一次成功快照。

## 会话事件订阅

```mermaid
stateDiagram-v2
    [*] --> Snapshot
    Snapshot --> Stream: 单会话已协商 h2 或 h3
    Snapshot --> WS: 单会话协议未知或 HTTP/1
    Stream --> WS: 下行中断或超时
    WS --> SSE: 升级失败或断开
    SSE --> Poll: 建连失败或断开
    Poll --> Snapshot: 退避重连
```

连接状态独立于尝试状态。订阅从最后成功合入的 ID 续接。断线、大事件通知或积压时用 GET 补取，按会话和事件 ID 去重，永不因此重发 POST。切会话或卸载时取消旧读请求、订阅和定时器。全页刷新从 API 恢复，旧的多会话目录沿用轮询。

运行、排队或结算期间约每 500 ms 核对状态，以覆盖未产生事件的变更。空闲时连接正常约 12 秒兜底读取，断线约 1800 ms，全部流失败后每 3 至 60 秒退避重连。成功空清单不安排下一轮。消息历史 GET 仍仅在读取错误时约 1800 ms 重试。

验收时在同一会话保持 HTTP/2 下行打开，确认同连接另一条流能提交消息或进度并收到回执。依次断开下行和 WS，检查 WS、SSE 各从已合入游标续接，每条进度只展示一次，写请求没有因降级而重发。[会话事件契约](api-contract.md#会话事件流)

### 临时模型状态

```mermaid
stateDiagram-v2
    [*] --> Thinking
    Thinking --> Text: 可见回复
    Text --> Text: 累计前缀
    Thinking --> Preparing: 工具名
    Text --> Preparing: 说明后发出调用
    Preparing --> Running: 宿主开始查询
    Running --> Thinking: 带回工具结果
    Thinking --> Cleared
    Preparing --> Cleared
    Running --> Cleared
    Text --> Cleared
    Cleared --> [*]
```

草稿绑定当前会话、执行与输入修订。收到终态、连接断开或切会话时撤掉，不能替代正式回复、授权或检查点。验收时分别在正文与函数调用过程中暂停上游，检查先显示前缀和准备状态，完成后只留下正式回执。截断不触发工具。

「已接收 · 启动中」来自尝试写事务中的同一个会话事件。POST 回执、订阅与刷新按事件 ID 合并。旧容器启动或清理期间也可接受多次纠偏。清理完成后监督器选择最新目标执行。确实开始执行的 Agent 单独提交 `cad_build` 进展，清理或启动失败沿用原有失败事件。旧修订的候选写入始终由事务围栏拦截。

生产 API 正常关停时先停止接收新请求，再终止本进程管理的 Agent；独立源码 CAD 使用相同的取消与清理屏障，等待已登记构建结束并取得清理结果。无法确认移除时记录需重启清理，不将 API 退出当成清理成功。已接受且仍在运行的 CAD 尝试结算为失败，保留上次成功预览。完成的切片及队列按原 ID 恢复。 [单机关停验收](single-host-deployment.md)

## 手调 CAD 参数

```mermaid
stateDiagram-v2
    [*] --> Declared: 读取指定预览的声明与值
    Declared --> Declared: 无效或未变参数，拒绝
    Declared --> Running: 接收有效输入，推进输入修订
    Running --> Running: 接受纠偏，旧执行变 superseded，接替并重新计划
    Running --> Ready: 同一修订校验并原子归档候选
    Running --> Failed: 构建失败，保留上次成功预览
    Ready --> Declared: 读取新版本的值
    Failed --> Declared: 从保留的预览重新输入
```

手调的成功结果 ID 只从已完成尝试获得。纠偏和旧归档争用同一个事务围栏，旧提交不能覆盖已接收的新修订。确认记录、队列与历史标注继续指向各自的原快照。浏览器按草稿维护最新输入，历史标签的快照身份不参与切换。

显式源码参数在接收和纠偏时，都从所选基准 commit 核验 `cad-source-parameters/v1` 声明，冻结参数 ID、数值和唯一字面量补丁。纠偏继续使用原基准，旧尝试失去归档资格；成功候选按既有事务返回 `parameter_edit.result_preview_id`。无声明的旧归档仍无可编辑参数，不迁移或猜测补齐。首件新增声明的范围见[对应 API 契约](api-contract.md)。

对之后新建的 `SourceGoal.parameter` 候选，`Running → Ready` 的归档前条件还包括：API 核验冻结单件基准的 BREP、manifest 和索引，隔离 worker 在该次构建中生成旧格式 Diff，API 校验报告、区域资产与两版身份后，才沿原事务归档完整候选。比较失败、绑定不符或修订过期仍进入原失败/过期路径，不单独归档模型或改写旧快照。这是现有运行态内的校验步骤，没有新增持久状态、自动重建或现存 pair 的补档转换；首件、普通源码消息及原启动安全失败策略不变。[对应 API 契约](api-contract.md)

手调和纠偏各自携带独立的 `submission_id`。API 在事务内先核对已受理的请求。相同请求只返回首次回执，复用 ID 改动入口、目标或内容则拒绝，两者均不触发状态转换。新请求和省略 ID 的旧请求仍须通过修订、当前尝试和项目写入围栏。普通消息、上游改参确认和启动安全失败规则不变。

```mermaid
stateDiagram-v2
    [*] --> Applied: 从声明版本另开草稿或继续指定草稿
    Applied --> Applied: 切换前未发出请求，保留输入待显式重试
    Applied --> Submitting: 停顿或提交有效输入
    Submitting --> Applied: 请求无效或被拒绝，保留已应用归档
    Submitting --> Accepted: 回执或查询匹配本次提交与接收事件
    Submitting --> Unconfirmed: 回执丢失或下一修订属于另一请求
    Unconfirmed --> Accepted: 查询核实本次提交已受理
    Unconfirmed --> Submitting: 用户核对输入后显式重试
    Accepted --> ReadOnly: 手调仍在排队，原提交页已关闭
    ReadOnly --> ReadOnly: 无 Web Locks、其他页面持锁或证据不足
    ReadOnly --> Withdrawable: 用户主动恢复，核对原回执和排队状态并取得独占锁
    Withdrawable --> Applied: 用户取消，复核通过且先于预约提交
    Withdrawable --> ReadOnly: 切换会话、刷新或失去核对依据
    ReadOnly --> Building: Worker 先预约并启动
    Withdrawable --> Building: Worker 先预约并启动
    Accepted --> Building: Agent 写入实际 cad_build 进展
    Accepted --> Submitting: 用户提交新目标
    Building --> Submitting: 用户提交纠偏
    Building --> Applied: 匹配完成回执，统一换版
    Accepted --> Applied: 容器启动失败，保留已应用归档
    Building --> Applied: 构建失败，保留已应用归档
```

每份草稿独立跟踪输入和尝试。标签内同会话写请求串行提交，跨标签按草稿合并记录。切换草稿会停止尚未提交的输入，已发出的请求仍由原草稿跟踪。页面重载只查询，不自动重发。即使基准、修订、参数和值都相同，也不能认领其他提交或对话的尝试。手调纠偏限原提交标签。原页关闭后，其他页面只可显式恢复同一笔手调的排队撤销入口。服务端自动恢复时沿提交 ID、参数和基准均匹配的 `attempt_resumed` 事件续订。原相机、切面位置及观察方向沿用。

用 `tests/worker_parameter_receipts.py` 核验并发重放、冲突和撤回后重启。用 `tests/worker_parameter_tabs_browser.py` 在同一浏览器的两个标签对历史 Ø8 垫片同填 5.62 mm，分别中断未送达和已受理的请求，核对唯一归属、输入保留及真实 CAD 归档。

用 `python3 -B tests/worker_parameter_recovery_browser.py target/debug web/dist /usr/bin/chromium` 复验关页后同项目仍报 `project_busy`、恢复只读、撤销释放占用、错配拒绝和真实 Worker 抢先预约。另用禁用 Web Locks 的同源弹窗验证复制的请求编号不能取得撤销权限。只用离线决策生成两份合成方垫片归档。

## 预览与标注不变量

```mermaid
flowchart LR
    Scratch["暂存 manifest、资产与完整源码包"] --> Check["校验文件集合、摘要、索引与 GLB 绑定"]
    Step["离线验证 · 原 STEP、原生快照与只读来源"] --> Check
    Check --> Fence["事务内核对执行、输入修订号、CAD 模型与基准"]
    Fence -->|"同一 SQLite 事务"| Snapshot["bound 预览 · 全部字节与 CAD/API 身份关联"]
    Check -->|"无效或混装"| Reject["拒绝 · 无部分写入，不移动指针"]
    Fence -->|"旧执行或基准错配"| Reject
    Snapshot --> Current["更新会话当前预览"]
    Snapshot --> Events["追加 preview 事件"]
    Snapshot --> Annotation["标注 · API preview_id + 命名空间引用"]
    Snapshot --> Resolve["resolve · 原始完整 CAD reference 与 locator"]
    Snapshot --> Download["按固定预览 ID 下载完整资产"]
    Annotation -->|"可选 pcb-inspect · 已保存消息"| Inspect["投影前后核对空闲会话、当前预览和修订"]
    Inspect -->|"匹配或拒绝"| Stable["只读返回，预览、尝试与事件不变"]
```

- API 保存 manifest、模型、索引、源码等全部原始字节，核对清单的字节数和 SHA-256，不把暂存路径或硬链接当快照。返回成功前已提交事务；后续暂存变化不影响下载。
- 标注的 `reference.preview_id` 必须与请求路径一致，`kind + entity_id` 必须出现在该版派生清单中；面/边 ID 使用 `part_id/element_id`。新版复用相同局部编号也不能接收旧版 API 引用，历史标注保持原绑定。
- `resolve` 从已归档索引返回原始完整 CAD reference 和 locator，不需要本地 sidecar，不改写 CAD preview ID；它不调用 CAD 内核或执行跨版拓扑映射。
- 不提供覆盖预览、资产或身份关联的接口。候选补充材料有独立追加状态，写入时绑定具体预览。
- 文件/索引/GLB 的绑定校验依赖可信 producer 的 manifest，不能代替 CAD 几何语义、尺寸或可打印性验证。完整信任边界见[快照校验](snapshot-validation.md)。

schema 1 历史快照在升级后保留 `legacy_unverified` 状态；模型、元数据和标注仍可读，`resolve` 返回 `409 unbound_preview`。升级不把旧预览转成 `bound`；需要新执行提交完整包来创建新的绑定预览。

HTTP 验收覆盖 A+A、B+B 完整包、混装拒绝、原生引用解析与升级保留；同步屏障让旧假 Agent 明确晚于新版提交，检查旧预览与检查点被拒绝，通过实际下载核对资产字节；另外覆盖另一会话和 API 重启读回。详细步骤见[契约验收](api-contract.md#可复现验收)。

[只读 STEP 会话](project-sessions.md#从单实体-step-开始只读会话)沿用同一项目写入检查。Worker 只写自己的临时目录。API 在原尝试仍有效时一次提交全部资产、预览与完成事件，回滚不留下部分预览。离线样件例程在同一事务内记录尝试和预览，仍只用于临时测试库。两种来源均无下节的源码入 Git 步骤。只读约束不能靠省略基准或改用通用快照接口绕过。

## 本机 PCB 试算

### 空白会话建立一次矩形盲槽根版

```mermaid
stateDiagram-v2
    [*] --> Empty: 显式启用且会话为空
    Empty --> Asking: 仅对话建根，缺尺寸且追问已受理
    Asking --> Asking: 补答后仍缺项，保持无根
    Asking --> Preparing: 同设置下补答匹配前序，尺寸齐备
    Empty --> Preparing: 对话规格齐备，或独立文件模式下提交号和字节摘要通过准入
    Preparing --> Preparing: 轮询保留本机设置，不接受第二个根
    Preparing --> Empty: 仅文件模式，结构不支持可另选新档
    Preparing --> Bound: 同一会话登记唯一根版和回执
    Preparing --> Closed: 版本改变、宿主失联或结果不确定
    Bound --> Bound: 同号同内容重放，只返回回执
    Bound --> Review: 当前根版选区发起试算
    Review --> Bound: 查看候选，原版不变
```

状态名描述用户可见行为。对话建根与文件导入互斥。对话追问只记录消息与设置代次，输入修订保持 0。建根完成后修订为 1，后续试算走原选面和候选路径。内容冲突、已切换的项目、其他会话或过时面引用不能改绑。登记失败的副本不能成为可编辑来源。已有成功请求的回放不重新建模。

### 选区提案的一次调用

`responses-v1` 在试算状态机之前单独登记调用。`selected_provider_calls` 的主键为会话 ID 和提交 UUID。请求摘要、提案请求 ID、设置版本摘要和前一条消息 ID 在预留时固定。相同提交若更改请求体则拒绝，包括去掉试算字段转投普通消息的情形。

```mermaid
stateDiagram-v2
    [*] --> reserved: 授权、版本、选区和提问关系有效
    reserved --> committed: 提案通过，消息和试算同事务落库
    reserved --> failed: 记录明确的拒绝、协议或绑定错误
    reserved --> uncertain: 超时、连接失败或运行异常
    reserved --> reserved: 中断后同号重放只报告结果未知
    committed --> [*]
    failed --> [*]
    uncertain --> [*]
```

图中 failed 和 uncertain 表示错误类别，数据库保存具体原因。进程在结算前中断时，原 reserved 行保留且禁止重领。只有 committed 才有对应消息和试算。相同内容的并发发送在当前进程合并，重启后的防重依据是持久记录。保存设置会替换版本，清除或重启会使授权失效。已提交的消息和候选仍可按精确请求读取。重新请求须由用户主动生成新提交号。

### 试算与只读候选

```mermaid
stateDiagram-v2
    [*] --> awaiting_input: 原版和选区已核对，缺尺寸或槽深增量
    [*] --> queued: 根版、直接父件、选区与参数已核对
    [*] --> rejected: 超出驱动范围，不领取
    awaiting_input --> rejected: 已补答、已过期或被取代
    queued --> running: 独占领取
    queued --> rejected: 换版、宿主不可用或被取代
    running --> rejected: 干涉、失效、结果不符或执行不确定
    running --> preview_only: 复查通过，同事务登记只读文件
    preview_only --> preview_only: 按请求重开或新建私有选定回执
    preview_only --> preview_only: 合格的盲槽候选按已确认身份取件
    preview_only --> [*]
    rejected --> [*]
```

每条被接受的补答和纠正都有新消息与请求 ID。选定回执单独保存，原试算终态不变。PCB 相对命令以明确选择的 PCB 候选为直接父件。屏幕方向不推断装配方向，补答继承该候选。R1 仅允许选左柱顶面并从原高增加，缺加高量时只追问这一项。补答仅接紧邻问题，纠正须指向同一会话最后一次试算并按原版计算总量。相同几何的不同分支分别保留。图中的失效包括读时判定，插入其他消息后旧问题会显示为已过期，换版后旧候选读取被拒，终态记录仍保持原样。

[PartDesign 本机演示](selected-cad-local.md)只接受当前原版槽底。首条只产生缺项 `operand_mm`，不领取计算。相邻补答重新投影原面，固定样件在 15 mm 基础上加深至多 2 mm。矩形槽重建件按登记的初始槽深和料厚计算上限，至少保留 1 mm 底材。已有问题和新编辑各有请求 ID，旧问题不能跨会话或版本复用。唯一槽底、去料位置、固定特征或资产校验失败会进入 `rejected`。

[盲槽候选取件](api-contract.md#下载已选定的盲槽副本)以同一请求的私有确认回执为准。仅有四项审阅资产时没有原生取件权。已归档原生副本时，主动选定只新增一条回执。重复下载不改变任何状态。无宿主冷启后可用本机口令重新解锁，核对通过后仍返回同一份文件。过期根版、其他会话或混用确认号均不能取件。选定操作本身不会启动续改。

在[指定候选续改模式](api-contract.md#从已选定的盲槽候选续改)中，用户明确选择已确认且能追溯至当前根版的父件。追问和补答分别生成独立请求，沿用同一个几何父件。原件、根版和父件的状态均不改变。标签页切换或恢复历史均不得自动改选最近的候选。

```mermaid
flowchart LR
    P["从根件生成的第一代候选已归档"] -->|私有确认| C["本行可按请求号取件"]
    C -->|已达第 8 代| L["保留取件，停止本分支续改"]
    C -->|未达上限且明确选中本行| E["绑定本步直接父件"]
    E -->|明确加深但缺少增量| H["awaiting_input 只问加深量"]
    E -->|提交完整增量| B{"父链和余厚通过核验"}
    H -->|相邻补答且同一来源和设置| B
    H -->|另一条消息获受理| S["旧追问失效"]
    H -->|错父件或换代| F["拒绝本次补答，不派发计算"]
    B -->|否| X["拒绝，保留原件"]
    B -->|是| Q["新请求独立试算并核验"]
    Q -->|成功| V["新候选待私有确认"]
    V -->|本行私有确认| C
```

每次生成候选沿所选父件增加一代。其他分支、追问、确认和下载都不占用该分支的代数。第 8 代仍能独立取件。

补答带追问号和父件身份。接受补答时在同一事务内登记子请求和父件证据，原追问变为 `rejected/stale_selection`，不能再次接受新答案。已受理提交的回执仍可重放。重启后保留追问的历史记录，重新配置模型后需另发新问题。同一提交重试不增加提案或编辑。不同提交同时争用一个追问时可能各自调用模型，最多一条补答可以被接受。

相同提交和内容重放原消息。相同提交但内容冲突会被拒绝。项目同时最多一个登记为运行中的请求，宿主逐条处理，过期请求的晚到结果不能覆盖后续请求。断线或 API 重启时，已领取且没有确定回执的请求按 `execution_uncertain` 停止，禁止自动重领。仍在排队且从未交给宿主的请求需要重新验证。已保存的候选不能直接成为批准、切片或入队对象。

[HTTP 联验](../tests/pcb_chat_journey.py)覆盖断线、重启、跨会话、同几何切版和晚到结果。 [浏览器联验](../tests/pcb_browser_journey.py)从真实选面和普通发送进入，验证丢失响应重发、两次纠正、按原消息重开和下载。[选区联验](../tests/selected_cad_browser.py)还检查左柱加高、从旧候选明确续改、无宿主恢复和幂等私有确认。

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

迟到尝试在 Git 写入前被围栏拒绝。Git 写成功后若 SQLite 回滚，私有引用可留作诊断，API 历史以已提交的 SQLite 登记为准。进程重启后，API 在读取源码清单或交付归档时重新校验已登记的 Git 源。发现缺失时拒绝源码校验和正式下载，迁移不会为旧预览创建提交。 [失败路径复现](cad-source-git-validation.md)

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

仍为当前且修订匹配的 `running` 和 `completed` 尝试可追加。受管 Agent 使用本次 socket 提交，容器退出后监督器关闭该 socket。相同 UUID 的同内容重试返回同一个事件 ID；改内容或目标会拒绝。切换尝试后写入失效，已保存的材料继续按旧预览回放。材料写入不推进会话、尝试状态或审批流程。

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

各模型标签独立保存显示状态。导航器跟随聚焦模型，只读展示其状态。有显隐变更时清理该 Viewer 的临时拾取、测量和边环高亮，隐藏的选中项也会清除。模型笔迹捕获该画幅的显隐；回放读取冻结记录。历史原生标注定位时可在目标 Viewer 恢复被引用的零件。精确剖面、预览归档和切片保持完整模型。新的参数快照不继承旧版零件选择或显隐。 [复现步骤](multipart-review-validation.md)

## 对话提交与历史回放

```mermaid
stateDiagram-v2
    [*] --> Editable: 会话草稿
    Editable --> Drawing: 在聚焦模型或精确剖面绘制
    Drawing --> Editable: 取消手势或完成并添加勾选标签
    Drawing --> EnteringText: 点下原视图位置并捕获原画幅
    EnteringText --> Editable: 取消或保存纯文本并添加勾选标签
    Editable --> Pending: 冻结文字、勾选项、版本、可选源码目标和提交 UUID
    Pending --> Pending: 可继续编辑下一份草稿
    Pending --> Editable: 明确拒绝，保留草稿并允许修正
    Pending --> Retryable: 服务错误或回执不可用
    Retryable --> Pending: 用原 UUID 和原载荷重试
    Pending --> Editable: 核对持久回执，清除已接收且未再更改的项
```

- 默认只追加消息。已有模型时，未配置源码执行、未传 `source_context` 或普通聊天不推进 `input_revision`，不创建或替换执行。空会话可显式请求[单 Worker 内置首件](#单-worker-的首件交接)，受管模式的管理员决策程序见下节。启用后的建模消息将消息、尝试和接收结果一起提交。相同 UUID 和载荷返回原记录及原结果，不重新判断意图或目标；同 UUID 的不同载荷返回冲突。附件或执行目标无效则整条拒绝。
- 草稿归属会话。文字编辑、勾选变更和重新添加附件都更新本地版本。回执仅对当次提交的版本生效。明确拒绝后输入仍可编辑，结果未确认时可用原提交重试。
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

[文件回执](api-contract.md#对话文件回执)绑定原会话。首次暂存固定显示名或无名状态。同一文件 ID 重传不改名，发送时按完整回执核对。API 在同一个 `BEGIN IMMEDIATE` 事务内清理过期正文、处理同 ID 重放，再对新增文件核对当前会话的 16 份及 8 MiB 上限并写入。只有 Staged 占暂存额度。重试不重复占用，取消、到期和发送释放额度。上传失败不动草稿中的其他选择。取消和发送在同一数据库写入边界竞争，取消先提交则发送整条回滚，发送先提交则拒绝取消。普通发送文件不请求源码处理，也不走旧的自动首件路径。冻结标注可同发，回放仍按原预览。此流程没有新建会话、切换模型或排队转换的步骤。

### 普通消息的源码接收与补答

```mermaid
flowchart LR
    Input["POST messages · 固定 UUID、勾选快照与可选源码目标"] --> Check["核对原附件与持久接收结果"]
    Check -->|"同 UUID / 同载荷"| Replay["返回原消息和原结果 · 不新增尝试"]
    Check -->|"已有模型：未启用、未请求或普通聊天"| Saved["只保存消息 · 不推进修订"]
    Check -->|"已启用的建模要求"| Bound["核对目标 commit、修订与可选最新追问"]
    Bound -->|"目标缺失、错配或会话忙"| Rejected["回滚消息与执行 · 可读错误"]
    Bound --> Accepted["同事务保存消息、源码尝试与关联 · 修订加一"]
    Accepted -->|逐尝试 Docker| Supervisor["既有受管监督器"]
    Bound -->|单 Worker 方垫片| Washer["核对固定配方和直径"]
    Washer -->|需补答| Asked
    Washer -->|声明参数单行补丁| Queue["消息、尝试与 washer_hole 一起入库"]
    Queue -->|领取并完成 CAD| Archived
    Supervisor --> Decision["源码离线策略"]
    Decision -->|"缺目标、尺寸或本轮修改范围"| Asked["追问 checkpoint + 完成事件 · 会话 idle"]
    Asked -->|"新消息 / 新 UUID / 同基准补答"| Input
    Decision -->|"本轮范围及参数均明确"| Tools["逐步列源、读取、补丁、隔离 CAD"]
    Tools --> Archived["唯一候选与源码 commit 原子归档"]
```

追问仍以 `scripted-cad-clarification/v1` 和 `attempt_finished(outcome=awaiting_input)` 持久化，数据库尝试为 completed，查询派生 `awaiting_input`。补答创建新尝试，不 resume 追问检查点；它必须指向当前等待的同会话、同基准、同 commit 追问。中心开口的单参数缺值追问仍可接受裸毫米值；共享通孔参数需要当前消息完整重述四孔范围及数值。`SourceBoreScope`（HTTP 为 `source_bore_scope`）用于未确认、裸值或只改单孔的回复，在第一项源码工具前结束；即使前轮出现过范围，也不继承为本轮授权。原请求含多个目标时不按一个裸值补全。每轮附件仅取本轮勾选快照，不自动继承上轮标签。

进入工具循环后，API 在接受补丁（包括幂等重发）及 `BuildSource` 前，从冻结基准重放检查点并复核当前文字授权、受控参数行、通孔 producer 模板、逐步摘要与最终文件。不符返回 `422 source_scope_mismatch`，不运行 CAD 或归档候选；已有检查点不是跳过授权的状态。

旧版标签一直属于原预览，可作为参考；查看附件不会替换独立选择的编辑 Viewer。参数 Viewer 的合法完成回执将其解析到新归档，后续普通消息冻结新版；等待、构建、无效或失败的草稿没有可信编辑目标，不能回退到上次成功图形。用户显式选历史 B 仍可从 B 分支，关闭目标后的自动焦点不建立新选择。缺可信目标时拒绝建模，不能从附件或会话当前预览推断。接受后重试仅跟随已关联的 running 尝试；已完成或已有监督任务的尝试不重复启动，未知提交结果也保留原发送快照。此项不承诺任意 API 崩溃恢复，现有补丁接替规则继续适用。

### 空会话首件与已有源码修改共存

```mermaid
flowchart LR
    Message["普通 messages · 固定提交 UUID"] --> Route["事务内核对会话、冻结上下文和原回执"]
    Route -->|"已有预览"| Source["原源码目标、标注及本轮范围校验"]
    Route -->|"空会话 + 管理员显式首件决策"| Initial["无基准尝试 · 冻结本轮文字及追问"]
    Route -->|"首件未启用"| Legacy["沿原消息分类 · 不创建首件尝试"]
    Legacy -->|"源码执行开启 · 普通闲聊"| Saved["保存消息 · source_dispatch no_action"]
    Legacy -->|"源码执行开启 · 改模意图且空目标"| Rejected["422 source_target_required"]
    Initial --> Decision["受管协调 Agent 调用本地决策程序"]
    Decision -->|"ask"| Asked["awaiting_input · 无 CAD 或候选"]
    Asked -->|"新消息补答 · 新尝试"| Message
    Decision -->|"no_action"| Done["completed · 无 CAD 或候选"]
    Decision -->|"合法 create"| Planned["initial-source-project/v1 · 冻结尺寸"]
    Planned --> Build["CreateSourceFile · 隔离 CAD · 归档根快照"]
    Decision -->|"非法输出、超时或程序失败"| Failed["失败 · 不据此生成几何"]
```

首件入口接受现有 Web 的空目标（`base_preview_id` 与 `source_commit_id` 为 `null`），不用旧版附件猜测新项目基准。决策只能使用冻结的当前消息和最近追问；合法尺寸确定前不创建源码或启动 CAD。首件追问完成旧尝试并释放会话，补答另建尝试；正常重发使用原 `source_dispatch` 接收结果，不重新作意图分类或产生第二个根候选。已有模型仍走前节的四孔范围及源码重放验证，不由首件分支接管。

显式首件启用后，符合条件的空会话纯文字会创建规划尝试；`no_action` 是该尝试的完成结果，不是“没有启动尝试”。未启用时不改变旧分类，源码执行本身关闭仍为原 disabled；已启用源码执行的普通闲聊为 `no_action`，命中改模意图的空目标仍拒绝。公共 `source-projects` 路由不在本候选内，外部 `attempts` / `managed-attempts` 的原始首件 goal 也被拒绝；只有普通消息的内部原子接收及受管决策能形成无基准首件计划。

两条路径共用现有受管生命周期与写入围栏。API 强杀后的启动仍先对精确 owner/CID 能证明的当前 running 尝试安全结算为 failed、清理后才提供服务，不恢复早期首件分支的自动 resume。检查点保留用于审查，不使 failed 尝试直接变为可续跑；无容器证据的接收至启动窗口等限制保持不变。[对应 API 契约](api-contract.md) · [运行与恢复边界](architecture.md)

## 本机反馈冻结与有界动作记录

反馈生命周期独立于 attempt：原一次性 `/feedback` 引用已有归档 base/result 的 running、completed 或 failed 操作，不恢复、不取消，也不生成新候选。该路径仍不覆盖无归档版本；下方 capture 可省略版本，但必须有已存 event/attempt。源消息只精确绑定所选 attempt，不从前驱或接替尝试猜回溯。动作由客户端显式 HTTP 报告，校验同 session 后加入全当前 API store 的环；超出 200 条或 65,536 字节即淘汰最旧记录。读取/导出仅按所选 session，保留该 session 的淘汰计数，不把动作报告当作已观测的浏览器手势。

切片盘查看沿用这条动作环：明确打开结果、并排打开或选盘先建立内存意图，只有对应归档刀路摘要核验且 Canvas 就绪后才消费意图并发出一次 `slice_plate_opened`。新点击替换旧意图，隐藏或关闭标签取消未完成意图；刷新、自动恢复、轮询和层调整不建意图。晚到结果须仍匹配原 session/preview/slice/plate，POST 失败不阻断查看且不重试，迟到回应不改 Viewer。API 复用历史盘校验，只接受同会话、已批准预览下的 `ready` 切片及实际盘，不改 slice/approval/queue 状态。schema 仍为 12，但新动作枚举不保证旧二进制可读；[动作字段与边界](api-contract.md#本机反馈快照)与原反馈冻结状态分开。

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
    Target -->|当前编辑区同版 GLB 与画布就绪| Submit["用户点击审批"]
    Target -->|缺档、切走、加载中或失败| Blocked["禁止提交"]
    Blocked -->|恢复原版或显式重选后重新核对| Target
    Submit -->|"API 核对所选 UUID 和 manifest 摘要"| Approved["不可变模型审批"]
    Preview -->|"按同一预览追加"| Material["文字、图片或精确剖面，可回放"]
    Approved -->|"提交 UUID、固定预设、逐盘摆放与支撑"| Request{"已有提交回执？"}
    Request -->|"同 UUID 同请求"| Replay["返回原 202，不触发作业转换"]
    Request -->|"未收到有效回执"| Unknown["原标签保留提交 UUID，GET 复核任务"]
    Unknown -->|"用户明确按原配置重试"| Request
    Request -->|"同 UUID 换审批或配置"| Conflict["409，保留原作业"]
    Request -->|"新请求获准执行，原子写入"| Running["切片作业 running"]
    Running -->|"同次 CLI 输出核对模型摆放、首层足迹及盘绑定后原子归档"| Ready["作业 ready · 凭证与资产"]
    Running -->|"执行或归档失败、服务重启发现中断"| Failed["作业 failed · 可读诊断"]
    Ready -->|"核对凭证、3MF、各盘 G-code 及归档字节"| Confirmed["不可变切片确认"]
    Confirmed -->|"客户端独立提交 M4 入队请求"| Queued["本机待打印"]
    Confirmed -->|"明确选择该 CAD 和 3MF，填写 SemVer"| Released["本地正式发布"]
```

审批一直指向用户选定的预览。新候选与其补充材料到达后，旧候选的审批及切片确认仍引用自己的冻结归档。作业身份包含审批、逐盘计划和实际配置。受理回执丢失时重发原 UUID，按原作业 ID 查询当前状态，包含 `ready`、`failed` 和中断诊断。明确重新切片时用新提交 UUID，允许同审批、同配置再切一次。旧包或摘要只允许匹配其自身的成功作业。确认记录是单独的不可变行，作业保持 `ready`，相同确认请求重复返回原确认。客户端可在确认后分别发起正式发布或入队。 [同一生产浏览器复现](combined-production-validation.md)

已知会话通过 `slice-jobs` 发现运行与失败项，通过原 `slices` 目录恢复已就绪归档。浏览器按切片 ID 合并记录，UUID 顺序不代表时间。自动读取列表和轮询运行项都不改变业务状态，不代替用户重试或确认。回执不确定时只从服务端重新读取。原标签显式重试即使再次收到 `running` 受理回执，仍以查询到的实际状态为准。打开结果后按原流程校验 receipt 与资产摘要。[目录契约](api-contract.md#m3--模型审批切片作业与确认)

`running` 和 `failed` 无可确认结果。完成凭证和所有正式归档资产同时可见。失败可单独保留日志，进程被强制中断时下一次持有切片锁的 API 将旧作业记为 `slice_interrupted`，放弃其暂存输出。HTTP 转换见[切片契约](api-contract.md#m3--模型审批切片作业与确认)，实测见 [M3 复现](m3-slice-validation.md)。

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

会话随后产生的新预览、新确认和服务重启不会改变已发布记录。新发布要求所选预览已有可核对的 Git commit，并保留 Commit ID 和 SemVer。升级前已发布的记录继续沿用原身份。发现 Git、CAD 或切片归档损坏时拒绝下载。若恢复同一份原始归档并通过核对，原记录可以继续下载。入队为另一项显式操作。 [发布复现](cad-source-git-validation.md)

## MVP · 同一候选从标注进入队列

```mermaid
flowchart LR
    Note["浏览器选择旧版孔壁，随消息保存"] --> Old["尝试 2.1 mm · 实际 CAD 构建"]
    Old -->|"保留来源并递增输入修订"| Winner["纠偏尝试 2.4 mm · 归档新 CAD"]
    Old --> Fenced["原尝试 superseded，禁止晚到发布"]
    Winner -->|"按预览 ID 和 manifest 取得冻结 STL"| Job["审批并实切两盘"]
    Job -->|"用同次凭证与逐盘摘要确认"| Queue["唯一的本机队列项"]
    Winner -->|"同一原标注还能生成更新候选"| Later["最新预览改为 2.7 mm"]
    Queue -->|"原确认仍指向 2.4 mm，重启后读回"| Read["原始归档"]
    Queue -->|"任一盘归档异常"| Blocked["blocked · 下载被拒"]
```

最新候选指针只影响工作台的当前预览。审批、切片、确认和队列使用明确版本。在 API 重启和从两条旧库升级后，历史附件、已保存检查点与归档身份沿用。 [同版全链路复现](mvp-integration-validation.md)

试用工作台的「审查变更」读取归档候选及其固定基准。打开区域高亮或同位剖面不推进候选指针或会话输入修订。独立 HTTP 审批继续接受候选卡对应的明确预览版本，新切片和本机队列保持原确认规则。 [试用复现](mvp-trial-diff.md)

## 本地回放的 API 检查点

```mermaid
flowchart LR
    A[201 接收] --> Decision[离线决策]
    Decision -->|深度已知| B[回复和目标深度入检查点]
    Decision -->|缺少目标或有效尺寸| Q[原子保存一条追问并结束]
    Q --> W[尝试 awaiting_input · 会话 idle]
    W -->|同一冻结孔壁的新消息| A
    B --> C[读取冻结清单]
    C --> D[解析原生孔壁]
    D --> E[候选和 UUID 检查点同事务归档]
    E --> F[精确剖面与完成同事务保存]
    C -. 接替读取 API 检查点 .-> C
    D -. 接替从已解析结果继续 .-> D
    E -. 接替沿用原候选 UUID .-> E
    D -. 纠偏分配新修订和空检查点 .-> A
    E -. 纠偏保留冻结旧候选 .-> A
```

回放复用监督器当前目标和写入围栏。归档前可能重做尚未提交的 CAD 计算，只有当前修订可归档。归档后接替沿用预览原归属和冻结字节。该路径针对 API 进程仍运行时的 Agent 接替。

追问不会推进候选指针。API 用终态检查点区分 `awaiting_input` 和归档完成；补答通过原样件入口创建新尝试，同一询问的旧消息和旧尝试的晚到写入都会拒绝。运行中来自同一冻结 B 孔壁的新消息沿用原纠偏入口。 [Agent 决策与工具](agent-runtime.md)

## 版本化源码构建

```mermaid
flowchart LR
    Doc["暂存 FCStd"] -->|普通发送| Saved
    Doc -->|明确只读导入 · 工作台口令 · 空白修订 0| Import["201 · fcstd_import · 绑定消息附件"]
    Import -->|隔离读取缓存实体并核对原件| Baseline["只读修订 1 · 可预览和下载"]
    Import -->|不支持或校验失败| NoModel["保留原附件，不创建预览"]
    Baseline -->|已识别独立长方体 · 单标注 · 受管设置| Param["201 · fcstd_parameter · 冻结父版与唯一工件"]
    Param -->|模型答复或无效提案| Done
    Param -->|旧值与目标通过校验| Copy["隔离执行原生单属性重算"]
    Copy -->|回读一致| Child["新增 FCStd 子版和网格 · 保留父版"]
    Copy -->|校验失败| F
    F["暂存 model.py"] -->|普通发送| Saved["仅保存附件"]
    F -->|显式构建 · 工作台口令 · 空白修订 0| FileRoot["201 · freecad_file · 绑定文件并冻结原文"]
    FileRoot -->|不请求模型| Root
    R["201 · 空白首件 · provider_source"] -->|ask| Q["等待同一配置下的补答"]
    Q -->|明确补答，空目标| R
    Q -->|明确补答，原版与原提交| Check
    Q -->|过期或目标不符| StopReply["拒绝续接，保留草稿"]
    Q -->|另发新要求| Fresh["按新消息独立处理"]
    R -->|create_and_build · 冻结引擎与 model.py| Root["Agent 写入首件源码"]
    Root --> Fenced
    R -->|普通回答或无效操作| Done
    S["201 · 固定预览 ID 和源 commit"] -->|直接编辑| E["读取并应用本轮编辑"]
    Redo["用户在受管子版选择纠正，打开其父版"] -->|父版与所选候选匹配 · 发送补充| S
    Redo -->|切换版本 · 保留草稿| Redo
    S -->|provider_source| Check{"已勾选引用都属于冻结基准"}
    Check -->|否 · 请重新选择| Done
    Check -->|是 · 发送编号与摘要| P["模型按意图选择，API 持有配置代次和基准"]
    P -->|ask · 暂停并保留有效回执| Q
    P -->|按需读取局部几何或源码，共三次| P
    P -->|模型选择两个面或边| Gap["核对归档、实测最短距离"]
    Gap -->|保留原版回执 · 请求尚有余量| P
    Gap -->|请求用尽或测量失败| Done
    P -->|两件可查且模型请求干涉检查| Common["核对归档并计算交集体积和最小间隙"]
    Common -->|写入父版实测回执 · 请求尚有余量| P
    Common -->|请求用尽或测量失败| Done
    P -->|不匹配，可纠正一次| P
    P -->|唯一替换，复核设置、修订与目标工件| E
    P -->|模型答复或未通过校验| Done["结束，不创建预览"]
    E --> Fenced["早期核对修订 · 登记到尝试 CAD scope"]
    Fenced --> B["隔离容器完整重算"]
    B -->|模型生成的 FreeCAD 首件 · 可定位的首次错误| Repair["已清理 runner · 消耗一次修正机会"]
    Repair -->|同配置和修订 · 唯一单行替换| B
    Repair -->|未得到有效补丁| F
    B -->|FreeCAD| Native["核对可编辑特征与重开后 BREP"]
    Native -->|单件归档一致，续改保留父版引擎| A
    Native -->|多件首版 · 独立实体和有序零件清单一致| A
    Native -->|多件续改 · 仅目标有差异且其余工件位置不变| A
    Native -->|缺失或不一致| F
    B -->|CadQuery| A["当前修订 · 源码 commit 和候选同时可见"]
    E -->|冲突| F["失败 · 现有候选保留"]
    B -->|构建或校验失败| F
    Fenced -->|修订失效或 scope 已关闭| X["拒绝构建或归档 · 现有候选保留"]
    B -->|修订失效| X
```

`ask` 后会话空闲，尝试查询显示 `awaiting_input`。空白首件和已有版本使用相同的 `source_question`。补答应带原提问 ID 和当前输入修订。核对原标注编号、最后源码窗口和测量结果，浏览另一版时不能改用该版。另发要求不继承问题。相同提交号重放返回原回执。

在无模型设置的受管工作台解锁并用回形针导入有两个工件的 FCStd。检查原消息里的只读修订号、工件显示名、零件树显隐以及附件下载摘要。该版不应含源码或成为源码工具的修改目标。

另选一份仅有独立长方体的文件。配置受管模型后，打开修订 1，标注挡板的一个面并勾选。发送「把这个工件的高度改为 16 毫米」。核对修订卡显示正确父版与高度变化。下载副本，在 FreeCAD 中核对挡板高度、两件位置、底板尺寸和原附件摘要。

勾选同版的两个不同面或边。模型可直接测量，无须抄录长 ID。核对回执中的修订、标注顺序及最近点与距离。追问后沿用实测结果，仅测量时不产生新预览。

同版勾选不同工件，按编号指定一对并说明有干涉时才修改其中一件。核对实测事件绑定父版与指定工件，下一请求包含交集体积、最小间隙和重叠状态，不重复求交。只测量或追问时预览数不变。若生成子版，实测仍指向原父版。

多件首版可用盒体和挡板验收。检查一次发送只生成一个根版，零件树隐藏挡板后盒体仍可见。下载同版 FCStd 并独立重开，按名称找到两个最终对象，调整挡板高度后仅挡板变化。续改时勾选挡板面标注并发送新高度，审查消息中的精确父子对，差异仅应归属于挡板。下载两版重开后，盒体世界坐标下的双向差集应为空。

受管首件验收时，从空项目发送缺少总高的双孔 L 形支架要求。追问期间预览应为空，补答后应仅有一个无父提交的根版。核对该消息下载的源码和 STEP 与归档一致，并从 BREP 读取几何。FreeCAD 工程还需检查 FCStd 摘要，在独立副本修改一个输入特征、重算并另存重开，确认最终实体随之变化。

选区续改时，打开历史版本，在同一件勾选面和边，用编号指明目标与参考。再以两个不同工件的标注说明只改其中一件。核对 UI 编号与冻结顺序、提案目标及实际差异，其他工件保持不动。切换到另一版后，旧标注应被拒绝。

原生续改时，明确打开父版，从输入区核对修订。用相对尺寸请求修改一项特征，检查所读片段对应的归档值和父子差异。分别下载两份 FCStd 并核对旧版未变、子版特征可再编辑。

源码尝试保留接收回执和冻结补丁。重试时从同一版本和补丁重启计算。首版没有 CAD 中间状态检查点。正式发布仍依据已确认的明确产物。 [HTTP 契约](api-contract.md#从历史版本编辑-cad-源码)

构建被取消后先确认独立 runner 清理，再从持久源码检查点重新计算；不会续跑旧内核的半成品。输入围栏与最终归档围栏仍分别生效。清理屏障只约束所属尝试，不取消其他会话的 CAD。

### 一条文本的工具循环

```mermaid
flowchart LR
    S["201 · 冻结文字、预览与 commit"] --> D["离线决策"]
    D -->|"下一项源码工具"| T["列出、按行读取或应用补丁"]
    T -->|"读取结果"| D
    T -->|"补丁成功"| K["API 核验并原子保存快照及回执"]
    K --> D
    K -->|"受管 Agent 退出"| C["关闭 CAD scope · 取消并等待旧容器清理"]
    B -->|"受管 Agent 退出或被替换"| C
    C -->|"确认清理完成"| R["启动接替 Agent · 从新尝试恢复文件与决策位置"]
    C -->|"清理无法确认"| Blocked["失败并保留占位 · 不启动接替者"]
    R --> D
    D -->|"输入充分"| B["当前修订围栏下重算并归档候选"]
    B --> E["归档结果回传 · 结束"]
    D -->|"需要补充"| Q["原子记录一条回复 · awaiting_input"]
```

同一回合可对工作区多次补丁。每次接受的补丁与已改动文件、摘要和决策位置一起作为 API 检查点提交。接替者从新目录恢复修改后字节，已接受的补丁不再执行。未收到补丁回执的读和暂存写可重新执行。归档前原预览保持有效，旧修订无法写检查点或归档。归档与完成同事务提交，该尝试随后失去写入资格。每个会话由各自的监督任务接替。 [故障注入验收](evidence/source-dialogue-recovery-http.json)

补丁检查点可恢复不等于 CAD 进程已清理。独立 runner 的接替必须在精确归属的旧 CAD 退出并清理确认后启动；一次接替不应改变另一会话的工作或已有归档。故障用例可分别从构建前和真实 CAD 运行中检查这些边界，不能相互替代。

### 单 Worker 的首件交接

空白项目的 `local_initial` 消息或管理员决策程序的有效首件请求 → 冻结计划与 queued 同事务提交 → reserved → 确认后 claimed → 生成独立源码根和预览 → settled。澄清或不执行时不入队。相同提交重读原回执，不重新决策。带文件的消息仍只绑定附件，既有模型不交给首件计划。

使用 [Responses](../deploy/provider.md) 时，已保存的消息对应一次规划尝试。仅参数齐全且通过校验的单个工具调用 能进入上述队列。输出达到 token 上限、其他未完成、拒答、非法决策、认证或连接失败时，API 在同一事务写入固定提示并结束为 `failed`，保留消息，不保存部分计划，不自动重试。

```mermaid
flowchart LR
    Local["方垫片或居中矩形盲槽板 · 普通消息"] --> Bound{"空白项目、会话修订与追问匹配"}
    Bound -->|失效| Reject["拒绝 · 不建模"]
    Bound -->|缺尺寸| Need["awaiting_input · 保存已知尺寸"]
    Need -->|新提交指定原追问| Local
    Bound -->|方垫片三项或盲槽板六项尺寸通过校验| Queue
    Accepted["已受理的在线首件尝试"] --> Check{"新要求或有效补答"}
    Check -->|绑定失效| Failed["failed · 固定提示，无 CAD"]
    Check -->|通过| Request["一次 HTTPS 请求"]
    Request -->|配置已变、响应无效或再追问超限| Failed
    CheckDims -->|工具参数含缺项| Ask["awaiting_input · 绑定工具、已知尺寸与缺项"]
    Ask -->|用户以新提交补答| Accepted
    Request -->|助手文本| Done["completed · 显示回复，无 CAD"]
    Request -->|一个受信工具调用| CheckDims{"核对输入数值、字段和几何约束"}
    CheckDims -->|越界或不符| Failed
    CheckDims -->|方垫片三项或盲槽板六项齐全| Queue["冻结计划与 queued 同事务提交"]
```

重新保存配置、清除配置、重启或待答绑定被淘汰后，已受理的旧问题补答不会发出模型请求。HTTPS 期间更换配置时，原请求可能已经发出，迟到的结果不会进入队列。

选版加深盲槽也使用 `provider_parameter`。模型未给出数值时，`source_pocket_depth` 追问目标值，`source_pocket_increment` 追问增量。两者均进入 `awaiting_input`，不创建 Worker 任务。补答须锁定原预览、源码提交、问题和设置版本。通过后冻结计划并排队，完成时写入直接子版。验证失败不切换到其他预览。

### 单 Worker 的方垫片改径

用户可以从同会话明确选中的历史版派生。基准预览和源码提交必须成对匹配，`expected_input_revision` 使用会话最新修订。任何错配、非孔壁标注、多选或未结算的任务都使本次写入回滚。相同提交 UUID 与相同载荷重读原回执，不再建模。

```mermaid
stateDiagram-v2
    [*] --> Bound: 明确选版并核验固定配方
    Bound --> AwaitingInput: 缺单位、目标不明确、越界或相同值
    Bound --> Restate: 复合要求或补答方向冲突
    Restate --> Restate: 仅补答数值
    Restate --> Bound: 单独重述改径要求
    AwaitingInput --> Bound: 新 UUID 补答绑定当前追问、原基准与最新修订
    Bound --> Queued: 已验证的直径与唯一补丁
    Queued --> Cancelled: 预约前按尝试和修订撤回
    Queued --> Reserved: 原 Worker 预约 washer_hole
    Reserved --> Claimed: 确认执行
    Claimed --> Archived: 一次性归档子版、差异和源码提交
    Archived --> Settled: 原 Worker 结算
```

两类追问沿用 `scripted-cad-clarification/v1`，原会话回到 idle。查询都显示 `awaiting_input`，不写 Worker 任务，不改变当前预览。`source_washer_diameter` 可补答带单位的目标直径，`source_washer_command` 要求单独重述修改范围。补答不沿用其他会话、其他版本或过期追问。生成时只有固定配方的孔径发生变化，旧版及当时的当前版都保留完整归档。原离线标注程序的当前版限制保留。

### 单 Worker 的在线单参数编辑

```mermaid
stateDiagram-v2
    [*] --> Selected: 用户明确选择已核验的同会话归档
    Selected --> Local: 改径、本地补答或未启用在线决策时的明确边长赋值
    Selected --> SavedOnly: 在线改参未启用且不匹配本地命令
    SavedOnly --> Draft: 用户打开匹配原版的可编辑草稿
    Draft --> Queued: 用户另行输入并提交合法声明值
    Selected --> Deciding: 受理纯文本并保存 provider_parameter
    Selected --> Draft: 从参数面板手动打开
    Local --> Queued: 声明允许的有效孔径或边长
    Local --> Selected: 边长未声明、超范围或不变，拒绝且不追问孔径
    Local --> LocalAsk: 需补充孔径或重述范围
    LocalAsk --> Local: 补答仍绑定本地追问
    Deciding --> Queued: 选定源码与通孔坐标校验通过，冻结追加补丁
    Deciding --> OnlineAsk: 询问参数或厚度
    Deciding --> Proposed: 有效改动但原文不足以授权，冻结建议并释放项目
    Proposed --> Deciding: 普通发送补答，仍按原参数策略重新判断
    Proposed --> Proposed: 项目被占用或写入回滚，保留建议
    Proposed --> Expired: 待答绑定失效或会话进入新修订
    Proposed --> Queued: 该条建议确认通过，新尝试、唯一任务和回执一起提交
    OnlineAsk --> Deciding: 同一配置、版本和追问的相邻补答
    OnlineAsk --> Local: 同版独立本地命令，核对原追问后处理
    Proposed --> Local: 同版独立本地命令，原建议随新修订失效
    Deciding --> Finished: 无操作、校验失败或 API 重启中断
    Deciding --> Queued: 核对声明、原文、操作、单位及冻结值后原子写入补丁和任务
    Queued --> Cancelled: 撤回先提交，空闲且无新预览
    Queued --> Reserved: 预约先提交，禁止撤回
    Reserved --> Settled: 原 Worker 确认、建模、结算
```

边长沿用同一单参数流程。只有选中版本声明了 `side_mm`，才允许改边长。新首件和子版成功结算后，可从各自的消息下载源码。切换当前预览不会改变旧消息的下载版本。

仅保存的 `disabled` 回执没有尝试。Web 可以在明确的厚度修改消息旁显示原版草稿入口。该入口只读取并核对原版声明，既不授权建模，也不把消息里的数值填入草稿。解锁或重新聚焦不重发旧消息。

建议沿用 `source_washer_parameter` 待答状态。当前修订与所选基准修订可以不同。显示确认按钮和点击时都核对原版预览、完整源码提交、待答问题和提问时的会话修订。未完成的草稿即使仍显示原版，也不能用它确认建议。确认任务及候选保留在原消息下。另一次提交不能重复消费。原确认 UUID 在排队、结算、撤回、后续修订和重启后都只返回第一次受理结果，不触发状态转换。旧建议文字、通用追问及普通「确认」没有按钮授权。

两种追问都释放项目，尝试查询显示 `awaiting_input`，不会出现撤回按钮。在线追问锁定原配置和归档，厚度补答不会进入本地改径。撤回后用新消息明确提出下一项修改，重放旧撤回只读原回执。撤回只清除对应任务的跟踪和输入。参数草稿保留上次成功的值及用户后来输入的内容。见[单参数契约](api-contract.md#单-worker-的方垫片单参数编辑)和[串联复验](compose-deployment.md#单参数与撤回复验)。
