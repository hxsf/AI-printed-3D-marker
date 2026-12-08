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

新尝试提交 `expected_input_revision`；它必须与会话一致，防止两个客户端同时把同一旧输入当成最新输入。基准预览必须属于该会话，且由调用方明确选择；API 不用“最新”替代指定基准。

所有 Agent 写入在 SQLite 事务内同时检查：尝试属于目标会话、`current_attempt_id` 仍匹配、请求 `input_revision` 与会话及执行一致。预览、检查点和结束操作还要求执行处于 `running`。不满足时返回 `409 stale_attempt`，不更新当前指针、检查点或事件。文字消息可以在当前尝试完成后继续追加；更换执行后仍会拒绝旧尝试。

新预览不会自动结束执行。一个尝试可以先给进度，再提供多次预览和多条补充文字；每份预览都是新快照。显式完成或失败才结束本次执行。新目标开始后，上一份当前预览仍可读取，直到新预览被接受；它始终保留旧 `input_revision` 和来源执行，不冒充新目标结果。

M1 只保存检查点并在 API 重启后读回。它不检测 Agent 退出，不自动转入“中断”，也不自动重建 Agent；实际取消、重启恢复和检查点解释留给 M2。不能将 API 持久化验收当作真实 Agent 恢复验收。

## 预览与标注不变量

```mermaid
flowchart LR
    Scratch["尝试内暂存 STL"] --> Check["解析模型并校验当前执行"]
    Check -->|"同一 SQLite 事务"| Snapshot["候选预览 · 元数据与模型 BLOB"]
    Check -->|"无效或旧尝试"| Reject["拒绝 · 不移动当前指针"]
    Snapshot --> Current["更新会话当前预览"]
    Snapshot --> Events["追加 preview 事件"]
    Snapshot --> Annotation["标注 · preview_id + 局部几何引用"]
    Snapshot --> Download["按固定预览 ID 下载"]
```

- API 保存收到的模型字节副本并计算 SHA-256，不把工作目录路径或硬链接当快照。返回成功前已提交事务；后续暂存文件变化不影响下载。
- 标注的 `reference.preview_id` 必须与请求路径一致，`kind + entity_id` 必须出现在该版的引用清单。新版复用同名局部引用时，也不能把旧版引用传过去；历史标注保持原绑定。
- 不提供覆盖或改写预览、模型字节、标注的接口。补充文字追加事件，可以绑定具体预览，不修改快照。
- STL 解析与引用清单验证只证明接口载荷可用，不证明源代码、几何拓扑和 CAD 模型相符。几何映射、关键尺寸和真实剖面仍需 CAD 验证。

HTTP 验收使用同步屏障让旧假 Agent 明确晚于新版提交，检查旧预览与检查点被拒绝，并通过实际下载验证模型摘要不变；另外覆盖另一会话继续运行以及 API 重启读回。详细步骤见[契约验收](api-contract.md#可复现验收)。

## 后续：确认、发布与入队

本图表达后续约束，不代表 M1 已有对应端点。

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
