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

一个尝试可以给出多次预览及其独立的补充材料，每份预览都是新快照。M2 的最终预览提交带 `complete:true`，归档、更新指针与结束尝试在同一事务提交。新目标开始后，上一份预览仍保留原修订号与来源，直到新候选被接受。

手动模式由操作者停止进程。旧尝试仍显示 `running`，直到接替事务创建新 ID、目录和输入修订号，将旧尝试标为 `superseded`。原目标、基准和计划检查点复制给新尝试。替代进程凭这个计划回读 API 冻结的基准、再建模型。接替前保留上次候选指针，旧进程的检查点和真实文件继续由原有写入围栏拒绝。受管模式的退出检测见下节。[手动接替复现](m2-agent-validation.md)

## 受管容器生命周期

```mermaid
stateDiagram-v2
    [*] --> Launching: API 建立当前尝试与受限 socket
    Launching --> Running: 启动 rootless 容器
    Launching --> Cleaning: 目标已取代或启动失败，等待可确认的启动结果
    Running --> Cleaning: 完成、失败、停止或容器异常退出
    Running --> Cleaning: 目标纠偏或显式接替，事务先更新写入围栏
    Cleaning --> Launching: 确认清理，启动最新目标
    Cleaning --> Failed: 无检查点或一次自动接替后仍失败
    Cleaning --> Blocked: 无法确认旧容器的移除
    Cleaning --> [*]: 完成或已由其他目标接管
```

每个会话分别记录 API 持久接受的最新受管目标和监督器正在启动、监视或清理的容器。纠偏事务直接推进目标与写入围栏。监督器等正在执行的 Docker 启动命令有可确认结果，再关闭旧 socket、确认移除并安排最新目标。任务可在尚未启动时被下一次纠偏取代。观察到意外退出时，API 可为仍然有效的尝试复制持久检查点并自动接替一次。显式接替先更新围栏并等到旧容器移除才响应。普通尝试接管同一会话时，监督器清理已失效的受管容器。启动结果或清理无法确认时，API 使当前受管目标失败并保留该会话占位。运行范围与验证见 [rootless Docker 验收](managed-agent-validation.md) 与[冷启动纠偏验收](cold-start-cad-corrections-validation.md)。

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

「已接收 · 启动中」来自尝试写事务中的同一个会话事件。POST 回执和刷新轮询按事件 ID 合并。旧容器启动或清理期间也可接受多次纠偏。清理完成后监督器选择最新目标执行。确实开始执行的 Agent 单独提交 `cad_build` 进展，清理或启动失败沿用原有失败事件。旧修订的候选写入始终由事务围栏拦截。

生产 API 正常关停时先停止接收新请求，再终止本进程管理的 Agent。已接受且仍在运行的 CAD 尝试结算为失败，保留上次成功预览。完成的切片及队列按原 ID 恢复。 [单机关停验收](single-host-deployment.md)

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

```mermaid
stateDiagram-v2
    [*] --> Applied: 从声明版本打开草稿
    Applied --> Submitting: 停顿或提交有效输入
    Submitting --> Applied: 请求无效或被拒绝，保留已应用归档
    Submitting --> Accepted: API 提交尝试和接收事件
    Accepted --> Building: Agent 写入实际 cad_build 进展
    Accepted --> Submitting: 用户提交新目标
    Building --> Submitting: 用户提交纠偏
    Building --> Applied: 匹配完成回执，统一换版
    Accepted --> Applied: 容器启动失败，保留已应用归档
    Building --> Applied: 构建失败，保留已应用归档
```

在服务端自动恢复时，浏览器沿匹配参数和基准的 `attempt_resumed` 事件续订。更新只朝草稿组应用，原相机、切面位置及观察方向沿用。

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
- 不提供覆盖预览、资产或身份关联的接口。候选补充材料有独立追加状态，写入时绑定具体预览。
- 文件/索引/GLB 的绑定校验依赖可信 producer 的 manifest，不能代替 CAD 几何语义、尺寸或可打印性验证。完整信任边界见[快照校验](snapshot-validation.md)。

schema 1 历史快照在升级后保留 `legacy_unverified` 状态；模型、元数据和标注仍可读，`resolve` 返回 `409 unbound_preview`。升级不把旧预览转成 `bound`；需要新执行提交完整包来创建新的绑定预览。

HTTP 验收覆盖 A+A、B+B 完整包、混装拒绝、原生引用解析与升级保留；同步屏障让旧假 Agent 明确晚于新版提交，检查旧预览与检查点被拒绝，通过实际下载核对资产字节；另外覆盖另一会话和 API 重启读回。详细步骤见[契约验收](api-contract.md#可复现验收)。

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
    Request["固定 API 预览 ID 与查询参数"] --> Archive["读取归档 BREP 与索引"]
    Archive --> Kernel["CAD 子进程"]
    Kernel --> Result["剖面 / 拾取方向 / 边环 / 测量结果"]
    Request -->|"无效引用或无绑定"| Error["查询错误"]
    Kernel -->|"失败或超时"| Error
    Result --> Apply["调用方核对预览、BREP 摘要、切面 ID 与修订"]
    Apply -->|"仍匹配"| Current["显示对应切面结果"]
    Apply -->|"已过期"| Discard["丢弃该响应"]
```

剖面实切、重合、空、点接触均是正常结果。边环可返回多候选，由调用方选定。查询允许判断历史快照，也允许同一切面的不同修订独立返回。查询前后会话状态、候选指针、预览及归档保持一致。晚到结果由调用方按切面身份过滤，API 不维护切面的“当前修订”。重启后从归档重新计算。[HTTP 契约](api-contract.md#实时-cad-查询)

3D 测量响应绑定所选预览及原生引用。非圆边仍可查询并返回 `unsupported`，无孔径数值。剖面测量随当次预览、切面 ID 与修订读取既有截线。测量不会追加会话事件。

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
    Editable --> Pending: 冻结文字、勾选项、版本和提交 UUID
    Pending --> Pending: 可继续编辑下一份草稿
    Pending --> Editable: 明确拒绝，保留草稿并允许修正
    Pending --> Retryable: 服务错误或回执不可用
    Retryable --> Pending: 用原 UUID 和原载荷重试
    Pending --> Editable: 核对持久回执，清除已接收且未再更改的项
```

- 会话消息在独立事务中追加，用户发送时不推进 `input_revision`，不创建或替换执行。重试相同 UUID 和载荷返回已提交记录，同 UUID 的不同载荷返回冲突。附件无效则整条拒绝。
- 草稿归属会话。文字编辑、勾选变更和重新添加附件都更新本地版本。回执仅对当次提交的版本生效。明确拒绝后输入仍可编辑，结果未确认时可用原提交重试。
- 历史边环取冻结的 CAD 边集合。历史剖面单独打开只读标签，用原预览、修订、截线、显示方向和观察状态回放。活跃切面调整后仍可回看旧修订，API 重启后也无需重新求交。圈选、画笔、文字及箭头用原模型相机或冻结剖面显示数据回放，在窗格尺寸变化时保持捕获画幅。

## M3 · 模型审批和切片确认

```mermaid
flowchart LR
    Preview["冻结的 bound CAD 预览"] -->|"核对所选 UUID 和 manifest 摘要"| Approved["不可变模型审批"]
    Preview -->|"按同一预览追加"| Material["文字、图片或精确剖面，可回放"]
    Approved -->|"固定预设、摆放与支撑选项"| Running["切片作业 running"]
    Running -->|"同次 CLI 输出核对模型摆放、首层足迹及盘绑定后原子归档"| Ready["作业 ready · 凭证与资产"]
    Running -->|"执行或归档失败、服务重启发现中断"| Failed["作业 failed · 可读诊断"]
    Ready -->|"核对凭证、3MF、各盘 G-code 及归档字节"| Confirmed["不可变切片确认"]
    Confirmed -->|"客户端独立提交 M4 入队请求"| Queued["本机待打印"]
    Confirmed -->|"明确选择该 CAD 和 3MF，填写 SemVer"| Released["本地正式发布"]
```

审批一直指向用户选定的预览。新候选与其补充材料到达后，旧候选的审批及切片确认仍引用自己的冻结归档。作业身份包含审批、逐盘计划和实际配置。重新切片创建独立作业，失败后从原审批重试也使用新 ID。旧包或摘要只允许匹配其自身的成功作业。确认记录是单独的不可变行，作业保持 `ready`，相同确认请求重复返回原确认。客户端可在确认后分别发起正式发布或入队。 [同一生产浏览器复现](combined-production-validation.md)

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

空会话通过 `source-projects` 冻结初始尺寸，进入无基准的当前尝试。Agent 创建第一份源码，API 在同一修订围栏内核验文件并交给隔离 runner。首个候选、无父 Git 提交和尝试完成在同一归档事务对读侧可见。无效意图或尺寸在接收前拒绝，构建失败后会话回到空闲且无候选，可以重新提交。出现预览后拒绝再次创建项目；第二轮选择已有候选应用补丁。 [HTTP 契约](api-contract.md#从空会话创建第一个-cad-项目)

```mermaid
flowchart LR
    S["201 · 固定预览 ID、源 commit 和可选网格档位"] --> E["读取并应用本轮编辑"]
    N["201 · 空会话固定初始尺寸"] --> C["创建 model.py 并与冻结计划核对"]
    C --> B
    C -->|校验失败| F
    E --> B["隔离容器完整重算"]
    B --> A["当前修订 · 源码 commit 和候选同时可见"]
    E -->|冲突| F["失败 · 现有候选保留"]
    B -->|构建或校验失败| F
    B -->|修订失效| X["围栏拒绝归档 · stale_attempt"]
```

源码尝试保留接收回执和冻结补丁。重试时从同一版本和补丁重启计算。首版没有 CAD 中间状态检查点。正式发布仍依据已确认的明确产物。 [HTTP 契约](api-contract.md#从历史版本编辑-cad-源码)

显式选 `compact` 时，接收回执和持久尝试冻结网格参数。直接编辑的断点与接收回执同事务提交，接替后从同一 Git 基准重放冻结补丁。文本路径沿用补丁断点，从已接受的文件字节继续。双方校验冻结的档位，接替回执也保留同组参数。归档以前核对 runner 输出的 manifest。构建失败、超限或参数不符时保留当前候选，状态机不发起自动降档。正式切片的输入仍由选定候选的审批锁定到具体 STL。

### 一条文本的工具循环

```mermaid
flowchart LR
    S["201 · 冻结文字、预览与 commit"] --> D["离线决策"]
    D -->|"下一项源码工具"| T["列出、按行读取或应用补丁"]
    T -->|"读取结果"| D
    T -->|"补丁成功"| K["API 核验并原子保存快照及回执"]
    K --> D
    K -->|"受管 Agent 退出"| R["新目录和新修订 · 恢复文件、决策位置和已选网格"]
    R --> D
    D -->|"输入充分"| B["当前修订围栏下重算并归档候选"]
    B --> E["归档结果回传 · 结束"]
    D -->|"需要补充"| Q["原子记录一条回复 · awaiting_input"]
```

同一回合可对工作区多次补丁。每次接受的补丁与已改动文件、摘要和决策位置一起作为 API 检查点提交。接替者从新目录恢复修改后字节，已接受的补丁不再执行。未收到补丁回执的读和暂存写可重新执行。归档前原预览保持有效，旧修订无法写检查点或归档。归档与完成同事务提交，该尝试随后失去写入资格。每个会话由各自的监督任务接替。 [故障注入验收](evidence/source-dialogue-recovery-http.json)
