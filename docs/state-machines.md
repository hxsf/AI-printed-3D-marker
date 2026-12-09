# 会话、执行与产物状态机

以下先描述 M1 已实现的状态，再列后续发布约束。API 字段与请求见 [M1 API 契约](api-contract.md)，状态所有权见[架构图](architecture.md)。

## 会话与执行尝试分别持久化

会话保存 `input_revision`、当前执行和当前预览指针；执行尝试保存独立 ID、输入修订号、基准预览、目标、检查点及暂存目录。会话可以更换执行，历史预览仍按原 ID 可读。

```mermaid
stateDiagram-v2
    [*] --> idle: 创建会话，input_revision = 0
    idle --> running: 新尝试，修订号加一
    running --> running: 当前尝试追加预览或检查点
    running --> running: 新目标替换旧尝试，修订号加一
    running --> idle: 当前尝试 completed 或 failed
```

```mermaid
stateDiagram-v2
    [*] --> running: API 分配新 attempt_id 和目录
    running --> running: 预览、检查点、消息
    running --> superseded: 同一会话接受新尝试
    running --> completed: 显式完成
    running --> failed: 显式失败
    completed --> completed: 仍是当前尝试时追加文字
    superseded --> [*]
    completed --> [*]
    failed --> [*]
```

新尝试提交 `expected_input_revision`；它必须与会话一致，防止两个客户端同时把同一旧输入当成最新输入。基准预览必须属于该会话，且由调用方明确选择；API 不用“最新”替代指定基准。导入完整 CAD 快照时，还需核对 manifest 的 CAD 基准与该 API 基准保存的原始 CAD preview ID 相同；没有 CAD 绑定的旧预览不能作为新完整快照的 CAD 基准。

所有 Agent 写入在 SQLite 事务内同时检查：尝试属于目标会话、`current_attempt_id` 仍匹配、请求 `input_revision` 与会话及执行一致。预览、检查点和结束操作还要求执行处于 `running`。不满足时返回 `409 stale_attempt`，不更新当前指针、检查点或事件。文字消息可以在当前尝试完成后继续追加；更换执行后仍会拒绝旧尝试。

新预览不会自动结束执行。一个尝试可以先给进度，再提供多次预览和多条补充文字；每份预览都是新快照。显式完成或失败才结束本次执行。新目标开始后，上一份当前预览仍可读取，直到新预览被接受；它始终保留旧 `input_revision` 和来源执行，不冒充新目标结果。

M1 只保存检查点并在 API 重启后读回。它不检测 Agent 退出，不自动转入“中断”，也不自动重建 Agent；实际取消、重启恢复和检查点解释留给 M2。不能将 API 持久化验收当作真实 Agent 恢复验收。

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

## 附属 CAD 查询

```mermaid
flowchart LR
    Request["固定 API 预览 ID 与查询参数"] --> Archive["读取归档 BREP 与索引"]
    Archive --> Kernel["CAD 子进程"]
    Kernel --> Result["剖面 / 拾取方向 / 边环结果"]
    Request -->|"无效引用或无绑定"| Error["查询错误"]
    Kernel -->|"失败或超时"| Error
    Result --> Apply["调用方核对预览、BREP 摘要、切面 ID 与修订"]
    Apply -->|"仍匹配"| Current["显示对应切面结果"]
    Apply -->|"已过期"| Discard["丢弃该响应"]
```

剖面实切、重合、空、点接触均是正常结果。边环可返回多候选，由调用方选定。查询允许判断历史快照，也允许同一切面的不同修订独立返回。查询前后会话状态、候选指针、预览及归档保持一致。晚到结果由调用方按切面身份过滤，API 不维护切面的“当前修订”。重启后从归档重新计算。[HTTP 契约](api-contract.md#实时-cad-查询)

## 对话提交与历史回放

```mermaid
stateDiagram-v2
    [*] --> Editable: 会话草稿
    Editable --> Pending: 冻结文字、勾选项、版本和提交 UUID
    Pending --> Pending: 可继续编辑下一份草稿
    Pending --> Editable: 明确拒绝，保留草稿并允许修正
    Pending --> Retryable: 服务错误或回执不可用
    Retryable --> Pending: 用原 UUID 和原载荷重试
    Pending --> Editable: 核对持久回执，清除已接收且未再更改的项
```

- 会话消息在独立事务中追加，用户发送时不推进 `input_revision`，不创建或替换执行。重试相同 UUID 和载荷返回已提交记录，同 UUID 的不同载荷返回冲突。附件无效则整条拒绝。
- 草稿归属会话。文字编辑、勾选变更和重新添加附件都更新本地版本。回执仅对当次提交的版本生效。明确拒绝后输入仍可编辑，结果未确认时可用原提交重试。
- 历史边环取冻结的 CAD 边集合。历史剖面单独打开只读标签，用原预览、修订、截线、显示方向和观察状态回放。活跃切面调整后仍可回看旧修订，API 重启后也无需重新求交。

## 后续：确认、发布与入队

本图是[模型审查契约](model-review.md)规定的后续流程。M1 API 的实现入口见[HTTP 端点](api-contract.md#http-端点)。

```mermaid
flowchart LR
    Preview["不可变候选预览"] -->|"用户确认具体预览"| Approved["已确认模型"]
    Approved -->|"非切片交付"| DesignRelease["正式模型版本"]
    Approved -->|"固定机型、材料、工艺"| Slice["实际切片预览与摘要"]
    Slice -->|"用户确认配置和结果"| Confirmed["已确认打印结果"]
    Confirmed -->|"发布"| PrintRelease["正式打印版本"]
    PrintRelease -->|"独立幂等操作"| Queued["本机待打印"]
    Slice -->|"切片失败"| Failed["保存诊断，不入队"]
```

用户确认 A 后，即使 Agent 已给出 B，发布 A 仍从 A 的冻结源和几何读取。影响打印结果的配置变化需要重新确认；发布不自动入队。新模型或重切片结果不能覆盖已有确认、正式交付或队列项。
