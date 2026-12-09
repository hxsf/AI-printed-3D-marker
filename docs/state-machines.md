# 会话、执行与产物状态机

以下描述 M1 预览与 M2 Agent 接替，再列后续发布约束。API 字段与请求见 [M1 API 契约](api-contract.md)，状态所有权见[架构图](architecture.md)。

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
    running --> failed: 显式失败
    completed --> completed: 仍是当前尝试时追加文字
    superseded --> [*]
    completed --> [*]
    failed --> [*]
```

新尝试提交 `expected_input_revision`；它必须与会话一致，防止两个客户端同时把同一旧输入当成最新输入。基准预览必须属于该会话，且由调用方明确选择；API 不用“最新”替代指定基准。导入完整 CAD 快照时，还需核对 manifest 的 CAD 基准与该 API 基准保存的原始 CAD preview ID 相同；没有 CAD 绑定的旧预览不能作为新完整快照的 CAD 基准。

所有 Agent 写入在 SQLite 事务内同时检查：尝试属于目标会话、`current_attempt_id` 仍匹配、请求 `input_revision` 与会话及执行一致。预览、检查点和结束操作还要求执行处于 `running`。不满足时返回 `409 stale_attempt`，不更新当前指针、检查点或事件。文字消息可以在当前尝试完成后继续追加；更换执行后仍会拒绝旧尝试。

一个尝试可以给出多次预览和补充文字，每份预览都是新快照。M2 的最终预览提交带 `complete:true`，归档、更新指针与结束尝试在同一事务提交。新目标开始后，上一份预览仍保留原修订号与来源，直到新候选被接受。

手动模式由操作者停止进程。旧尝试仍显示 `running`，直到接替事务创建新 ID、目录和输入修订号，将旧尝试标为 `superseded`。原目标、基准和计划检查点复制给新尝试。替代进程凭这个计划回读 API 冻结的基准、再建模型。接替前保留上次候选指针，旧进程的检查点和真实文件继续由原有写入围栏拒绝。受管模式的退出检测见下节。[手动接替复现](m2-agent-validation.md)

## 受管容器生命周期

```mermaid
stateDiagram-v2
    [*] --> Launching: API 建立当前尝试与受限 socket
    Launching --> Running: 启动 rootless 容器
    Launching --> Failed: 创建或启动失败
    Running --> Cleaning: 完成、失败、停止或容器异常退出
    Running --> Cleaning: 显式接替，事务先更新写入围栏
    Cleaning --> Launching: 确认清理，启动继承检查点的新尝试
    Cleaning --> Failed: 无检查点或一次自动接替后仍失败
    Cleaning --> Blocked: 无法确认旧容器的移除
    Cleaning --> [*]: 完成或已由其他目标接管
```

监督器等待容器退出。意外退出被观察到后，API 在事务中复制当前尝试的持久检查点并让旧尝试失效。显式接替也先更新写入围栏。新进程使用新的尝试 ID、修订和目录。两种路径均须确认旧容器移除后才启动接替者。一个受管理的会话若由普通尝试抢先接管，监督器清理失效容器。未能确认清理时保留会话占位，避免并行启动另一容器。运行范围与验证见 [rootless Docker 验收](managed-agent-validation.md)。

## 预览与标注不变量

```mermaid
flowchart LR
    Scratch["暂存 manifest、资产与完整源码包"] --> Check["校验文件集合、摘要、索引与 GLB 绑定"]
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
- 不提供覆盖预览、资产或身份关联的接口。补充文字追加事件，可绑定具体预览，但不修改快照。
- 文件/索引/GLB 的绑定校验依赖可信 producer 的 manifest，不能代替 CAD 几何语义、尺寸或可打印性验证。完整信任边界见[快照校验](snapshot-validation.md)。

schema 1 历史快照在升级后保留 `legacy_unverified` 状态；模型、元数据和标注仍可读，`resolve` 返回 `409 unbound_preview`。升级不把旧预览转成 `bound`；需要新执行提交完整包来创建新的绑定预览。

HTTP 验收覆盖 A+A、B+B 完整包、混装拒绝、原生引用解析与升级保留；同步屏障让旧假 Agent 明确晚于新版提交，检查旧预览与检查点被拒绝，通过实际下载核对资产字节；另外覆盖另一会话和 API 重启读回。详细步骤见[契约验收](api-contract.md#可复现验收)。

## M3 · 模型审批和切片确认

```mermaid
flowchart LR
    Preview["冻结的 bound CAD 预览"] -->|"核对所选 UUID 和 manifest 摘要"| Approved["不可变模型审批"]
    Approved -->|"固定预设、摆放与支撑选项"| Running["切片作业 running"]
    Running -->|"同次 CLI 输出校验及原子归档"| Ready["作业 ready · 凭证与资产"]
    Running -->|"执行或归档失败、服务重启发现中断"| Failed["作业 failed · 可读诊断"]
    Ready -->|"核对凭证、3MF、各盘 G-code 及归档字节"| Confirmed["不可变切片确认"]
    Confirmed -->|"客户端独立提交 M4 入队请求"| Queued["本机待打印"]
```

审批一直指向用户选定的预览。当前候选转为 B 后，已有 A 审批仍只提供 A 的归档输入。作业身份包含审批、逐盘计划和实际配置。重新切片创建独立作业，失败后从原审批重试也使用新 ID。旧包或摘要只允许匹配其自身的成功作业。确认记录是单独的不可变行，作业保持 `ready`，相同确认请求重复返回原确认。切片确认之后由客户端独立提交入队请求。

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

`printable` 只表示未取消且归档完整的本机待打印项。状态机止于等待、阻塞或取消。 [HTTP 契约](api-contract.md#m4--本机待打印队列)
