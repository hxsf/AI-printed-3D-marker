# 会话、执行与产物状态机

这是实现应保持的行为约束。图中名称是语义标签，不是已定 API 字段或数据库枚举。参见[架构图](architecture.md)。

## 会话与执行尝试

会话的持久记录独立于 Agent 进程。正常情况下复用同一个会话 Agent；修正要求、失败重试或进程重建时，API 可以创建新的执行尝试。

```mermaid
stateDiagram-v2
    [*] --> Waiting
    Waiting --> Running: 接收当前目标并创建尝试
    Running --> Running: 通过校验并送达候选预览，继续执行
    Running --> Ready: 本轮执行结束，等待反馈
    Running --> Interrupted: 中断或 Agent 退出
    Running --> Superseded: 用户修正目标
    Interrupted --> Running: 按最新检查点，用新标识恢复
    Superseded --> Running: 按新目标，用新标识执行
    Ready --> Running: 继续修改或选用新输入
    Ready --> Waiting: 等待用户下一步
```

- 一个结果只有同时匹配当前尝试和输入版本，才可以更新当前候选。失效尝试即使稍后返回成功，也不能更新检查点或候选指针。
- API 保存恢复所需检查点，并按尝试分配可写目录。API 校验候选文件并生成独立不可变副本，才条件更新当前指针并记录预览事件。Agent 不得写入只读输入或 API 的产物目录；不得通过硬链接给仍可写的文件作快照。
- 关键验收：旧尝试晚到和获胜尝试归档后改写各自暂存文件，均不能改变已归档产物的摘要；同时另一会话继续运行。另测进程重启后从检查点继续。

## 预览、确认、发布与入队

```mermaid
flowchart LR
    Staged["尝试内暂存"] -->|"校验真实 3D 并冻结"| Model["候选预览"]
    Model -->|"用户确认具体预览"| Approved["已确认模型"]
    Approved -->|"固定机型、材料、工艺并切片"| Slice["切片预览与产物摘要"]
    Slice -->|"用户确认具体切片结果"| Confirmed["已确认的打印配置与结果"]
    Approved -->|"独立发布非切片交付件"| DesignRelease["正式模型版本"]
    Confirmed -->|"发布打印交付件"| PrintRelease["正式打印版本"]
    PrintRelease -->|"独立的幂等入队操作"| Queued["本机待打印"]
    Slice -->|"切片失败"| Failed["保留失败信息，不入队"]
```

模型修改或重切片产生新结果，不覆盖既有预览、确认和队列项。正式发布只读取用户确认的预览快照；如果配置变更会影响打印结果，需重新预览并确认。入队绑定正式打印版本、配置与具体产物，重试不得重复入队。允许先发模型再追加说明与证据，详见[预览与审查](model-review.md)。
