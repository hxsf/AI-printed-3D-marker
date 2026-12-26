# API / Agent 架构

多工件比较复用冻结资产与 CAD 查询边界：生产者按声明 ID 及 BREP 已存位姿生成独立 `comparison/parts.json` 和区域资产。Web 优先核对新报告，仅将已配对的形状区域映射到既有差异条目；纯位姿或不确定配对不能成为增删料高亮，错误新报告不能回退旧结果。3D 下载报告指向的 GLB；并排剖面通过 `comparison_section` 核对同一比较/部件/方向及摘要，以真实区域截线确定共同视窗，原两栏仍显示各自整模型截线。API 对同报告的区域 BREP 求交；客户端绑定失败或等待期间不绘图。它不新增持久状态或 Agent 权限，没有新控件或分类标签，旧差异格式不变。[对应 API 契约](api-contract.md)

API 和 Agent 独立运行。API 拥有持久状态。M1 的假 Agent 通过 HTTP 提交固定 CAD 快照，M2 的 `cad-agent` 通过实际孔位标注执行确定性 CAD 深度编辑。接口见 [API 契约](api-contract.md)，快照校验边界见[完整快照](snapshot-validation.md)，转换见[状态机](state-machines.md)。

```mermaid
flowchart LR
    Producer["可信本地 CAD producer · manifest 与完整资产包"] --> Agent["fake-agent · 独立 Rust 进程，当前重放归档样件"]
    Agent --> Scratch["每次执行可写暂存目录"]
    Scratch -->|"读取原始字节"| Agent
    Agent -->|"HTTP · 完整快照、执行 ID、输入修订号"| API["marker-api · Rust 进程"]
    API --> Validate["profile、摘要、零件清单、索引、GLB 绑定校验"]
    Validate -->|"同一事务检查当前执行与 CAD 基准"| Store["API 独占 SQLite"]
    Store -->|"写入前核对围栏 · 只送冻结源码与参数"| Sources["API 独占 · 按会话模型 UID 分库"]
    Sources -->|"固定 Git commit 后登记 API 预览"| Store
    Store --> State["会话、执行、检查点、标注、事件、对话消息"]
    Store --> Snapshots["不可变资产字节 + 原始 CAD 身份 + API 预览关联"]
    Client["HTTP 客户端 · Web 与验收脚本"] <-->|"下载、标注、resolve、CAD 查询与对话提交"| API
    Snapshots -->|"按固定预览 ID 读取归档"| ReviewScratch["API 私有 · 单次 CAD 查询暂存"]
    ReviewScratch -->|"普通 section，空闲时复用"| Warm["API 私有 Python 子进程 · 逐次验档并重读 BREP"]
    ReviewScratch -->|"并发溢出或其他查询"| Review["单次 cad_samples.review 进程"]
    Warm -->|"一次性回执与原剖面结果"| API
    Review -->|"剖面、方向、点距、圆径或边环"| API
    Review -->|"最短距离 · 只发同版面或边的两条引用"| API
    State -->|"可选 pcb-inspect · 已保存的同版面选区"| Inspect["只读检查 · 核验 Git 源码和公开夹具"]
    Inspect -->|"复用 pick_direction，不创建尝试"| ReviewScratch
    API -->|"按会话核验视图、冻结几何附件和笔迹"| Messages["事务追加用户消息与附件"]
    Messages --> Store
    Inspect -->|"仅本机 replay-v1 · 受限观察"| Proposal["离线提案 · 只可询问、编辑或拒绝"]
    Proposal -->|"写事务外提出，提交时再次核对"| Trial["冻结消息、正式根版、选面、直接父件与决策"]
    Messages -->|"本机授权的 PCB、R1 或单实体槽底"| Trial
    Trial -->|"只领取 edit · 匿名 Unix socket"| LocalPCB["保留的原生档案与 FreeCAD 子进程"]
    LocalPCB -->|"核对原面，在直接父件重新投影"| Inspect
    LocalPCB -->|"按请求返回候选及来源证据"| TrialCheck["API 校验内核读回、几何身份和四份资产"]
    TrialCheck -->|"写事务复核源版"| TrialBytes["仅供审阅的独立记录 · 不移动当前版本"]
    TrialBytes -->|"按会话和请求读取，支持无宿主恢复"| Client
    TrialBytes -->|"明确选作 PCB 父件，重新核对身份"| Trial
    Client -->|"指定请求、候选和清单"| PrivateChoice["仅新增私有选定回执"]
    TrialBytes -->|"核对正式根版、直接父件及四份文件"| PrivateChoice
    Messages -->|"显式本地回放 + 冻结源码目标 + 有界建模意图"| Admission["消息、源码尝试与接收结果同事务"]
    Messages -->|"另配首件决策程序 · 空会话纯文字"| Admission
    Admission --> Store
    Admission -->|"提交后沿用同一受管尝试"| Supervisor
    Client -->|"发送消息后单独启动样件命令，或修正当前孔深"| API
    Messages -->|"原消息、附件与 B 版快照"| Edit["确定性孔深命令"]
    API --> Edit
    Edit -->|"SQLite 递增输入修订，围栏旧尝试"| Store
    API -->|"事务已提交的最新受管目标 · 按会话更新"| Supervisor["API 内监督器 · 独占 Docker 控制、清理后再启动"]
    Supervisor -->|"rootless Docker · 本次 hostpath 与受限 Unix socket"| CadAgent["cad-agent · 独立 PID 命名空间"]
    API -->|"受限 HTTP · 冻结基准、标注与保存的计划"| CadAgent
    CadAgent -->|"编辑可信 CAD 源，调用 CadQuery"| Worker["CAD worker · 源、模型与布尔差异"]
    Worker --> Scratch
    CadAgent -->|"受限 Unix socket · 检查点、进度、快照与候选补充材料"| API
    API -->|"游标事件、当前候选、指定版本剖面与补充材料"| Client
    Client -->|"审批预览清单、按提交 UUID 请求切片、确认已查看的切片摘要"| API
    Snapshots -->|"按审批取冻结 manifest 和 STL"| API
    API -->|"私有目录、CLI、固定预设与逐盘输入"| Slicer["Bambu Studio · 本机一次性 worker"]
    Slicer -->|"报告、实际配置、带作业标记的逐盘 G-code 和 3MF"| API
    API <-->|"查原受理回执或原子写入新提交与作业"| SliceStore["SQLite · 审批、切片提交、作业凭证、资产和确认"]
    API -->|"验证同次输入输出后原子归档"| SliceStore
    SliceStore -->|"恢复读取及确认前重新核对字节"| API
    Client <-->|"按确认入队、分页查阅、取消、下载或读取完整性错误"| API
    API <-->|"SQLite 写事务内去重，冻结引用及摘要"| Queue["本机待打印队列 · 元数据和取消历史"]
    Queue -.->|"确认、实际配置、归档清单"| SliceStore
    Queue -.->|"会话、模型和已审批预览"| Snapshots
```

## 项目目录和写入归属

```mermaid
flowchart LR
    P["项目和固定默认会话"] --> M["成员表 · 一对多"]
    M --> S["会话 · 独立模型标识和历史"]
    S --> C["已提交的消息、可见事件与活动时间"]
    S --> Upload["API 暂存会话文件 · 不启动任务"]
    Upload -->|显式选中并与消息原子绑定| C
    P -.-> F["可选的只读起点 · 来源预览和源提交"]
    W["运行请求"] --> T{"同一事务检查项目占用"}
    I["仅离线验证 · 已核对的 STEP 与原生快照"] -.-> T
    T -->|空闲且为离线导入| D["同一事务新增只读会话、完成尝试并冻结资产"]
    D --> M
    T -->|空闲且为运行请求| A["会话的尝试目录与输入修订"]
    T -->|忙| R["409 和活动会话 ID"]
```

[项目与会话 API](project-sessions.md)将目录归属与模型写权限分开。单个 API 以已有运行、未结算 Worker、受管停止回执及监督进程持有的会话为准。目录读取不启动任务，也不切换全局指针。schema 16 加性创建目录、成员及活动时间表。旧会话保留原 ID，不回填归属或虚构时间。本分支支持从 v14 及更早版本、v16 至 v19 升级到 v20，不打开另一开发分支的 v15。升级前保留原数据和匹配的旧程序，旧程序不能直接打开新库。

schema 18 加性创建 `conversation_files`。API 在同一 SQLite 库中持有文件字节，按会话和文件 UUID 暂存，按会话和消息提交 UUID 外键绑定。写消息、核对完整回执及存储摘要、绑定文件、更新活动时间同事务成功或回滚。已发正文和绑定不可改写。原消息、标注、快照、STEP 实验会话和队列原样保留，不猜测旧会话对应哪条消息。回退需恢复配套旧备份。[对话文件回执](api-contract.md#对话文件回执)复用 STEP 字节接收逻辑，文件不会进入下图的 Worker 转换流程。

schema 19 仅将对话文件上限放宽至 1 MiB。API 在启动的同一 SQLite 写事务内重建 v18 的 `conversation_files`，保留 rowid、文件及会话标识、版本、摘要、长度、正文、原到期时刻和消息绑定。取消和过期记录随表复制，不重新计时。核对表定义、索引、触发器、文件字节与摘要、待发限额和外键。发现未识别的依赖、结构差异或坏数据则回滚，保持 v18。迁移不改项目、消息、源码 Git 或 CAD 归档。

schema 20 在同一启动事务内向 `conversation_files` 追加可空的 `display_name` 和禁止改名的触发器。v18 先按原规则校验并迁移，v19 直接加列。旧行保持 NULL，序列化省略该字段，原消息请求摘要仍可重放。STEP 名称只供 Web 展示及下载。受管源码上传另保留精确名称 `model.py`，仅在声明对应媒体类型时接收。名称不会用作宿主文件路径，也不能单独发起构建。

## 仅本机的合成 PCB 试算

[本机宿主](../cad_samples/freecad_pcb/bridge.py)保留导入原版的同一个 `PcbTools`、`R1Tools` 或 `PartDesignTools` 实例和独立的私有输出目录，在启动带 `pcb-inspect` 的单 Worker API 时传入已连接的匿名 Unix 流套接字。服务只监听 `127.0.0.1`。仅在配置合法项目 UUID、指定 `socketpair-v1` 并接入该通道时允许计算。显式配置 `history-v1` 可在同一回环限制下单独读取历史及确认，不能领取请求。无效套接字不会自动降级到历史模式。无公开的领取或交回接口。Web 不能指定脚本、宿主文件路径、目录、端口、驱动原值或实测结论。

普通消息中的试算分支与首件、垫片分支分别准入。API 负责投影、权限、冻结消息和结果登记。宿主负责 FreeCAD 运算、私有文件和每请求的独占记录。等待宿主期间不持有数据库锁。API 对比领取内容、归档身份、宿主几何读回、差异、净空和文件摘要，复用已有索引、STL 与 GLB 校验。满足条件的四份只读文件写入 `pcb_trial_artifacts`，与 `pcb_trials` 的完成状态同事务提交。请求表和文件表以附加 DDL 创建，未改已有正式快照和审批表。

[选区工具](../cad_samples/selected_drivers/__init__.py)按直接父件重查原生面、关联参数和旧值。API 的正式预览 UUID 与原生 CAD 身份分别核对。原始取点保存在 `mark.inspection`，实际父件投影在 `mark.selection`。候选父件的顶面还须出现在已登记的父索引中。API 以选区与来源冻结决策，原生工具按保留的档案、选区和参数另算选择 ID，二者各自在执行边界复核。聊天文本不进入原生程序。

`pcb_trial_lineage` 保存 PCB 的根版、直接父件和有符号位移。`r1_trial_lineage` 只允许从原高 10 mm 的左柱增加至多 1 mm。`pocket_trial_lineage` 只允许从 15 mm 原件增加 0.01 至 2 mm。三种工件共用请求及资产表。`pcb_trial_confirmations` 对请求和会话内提交号分别去重，不产生正式审批或更新当前版本。这三类固定样件的原生文档留在生产者，SQLite 保存四份审阅资产。下述矩形盲槽重建件另有独立的原生归档。

[本机启动器](selected-cad-local.md)在固定样件模式下先创建空项目并经 HTTP 归档固定的公开 PartDesign 原件，关闭引导 API 后在同一数据目录绑定项目。槽底提案有两种显式模式。`replay-v1` 使用固定的离线答复。`responses-v1` 通过指定会话的模型设置进行一次结构化提案。原生进程只读取受信副本和已核验的数字。保存后重开、检查固定特征、核对实际截面与去料区域，全部通过才返回。

### 从文字或本地文件建立矩形盲槽根版

对话建根的[私有联验契约](selected-cad-local.md#从空白对话创建居中矩形盲槽板)要求启动器显式选择 `--responses --create-pocket`。启动器通过已有项目 API 建空项目，核对默认会话没有版本和消息。活宿主须仅开放该会话的对话建根能力。文件重建、固定样件及历史恢复入口不得同时获得此能力。

显式选择 `--responses --import-pocket` 时，引导进程只建空项目。第二个 API 绑定该项目和默认会话。启动器对两阶段身份和能力分别核验，不接受模型路径。专用导入与既有 STEP 附件各走自己的入口。

```mermaid
flowchart TD
    T["空白会话 · 用户描述盲槽板"] --> C["回环 API · 冻结会话、设置、提交和缺项"]
    C -->|只发送本轮文字、已知尺寸和缺项| M["Responses · 结构化提案"]
    M -->|只提议 ask、create 或 reject| V["API · 对照用户原文、居中条件和底厚"]
    V -->|只缺尺寸，保留追问身份| T
    V -->|规格唯一，传整数尺寸和摘要| F["隔离的 FreeCAD · 固定程序建根"]
    W["空白会话 · 用户选档后发送"] --> A["回环 API · 准入、摘要与提交号"]
    A -->|导入中继续轮询 · 名额已占用| W
    A -->|匿名通道 · 仅一次交接| R["宿主 · 限量解析文档结构"]
    R -->|不能可靠定位| X["拒绝 · 不启动 FreeCAD"]
    R -->|八个受限尺寸| F
    F --> H["保留原生副本与可编辑槽底绑定"]
    H -->|根快照与核验材料| A
    A -->|重查同一建根请求并登记| D["根预览、源提交与建根回执"]
    D --> S["用户标注重建版槽底 · 继续下图"]
```

原始字节只送给受限解析器。FreeCAD 不打开上传档或其中的缓存几何。生产者从可信代码和尺寸创建新根件，选区提案不得携带档案、对象名、原件摘要或坐标。首次编辑在保留的同一实例上进行，重查实际 BREP、面锚点和登记的尺寸。对这类重建件，生产者根据已完成的请求、固定子快照和实际几何读回核对原生文档。私有通道的 `native` 字段采用 `rect-pocket-native/v1`，包含原始清单和子件 FCStd 的标准 Base64。解码后清单至多 64 KiB，子件至多 32 KiB。两个文件均从核过摘要的字节编码，不按外来路径读取。

API 验证父子身份、选区、清单及原生摘要后，将子件与清单写入 `pcb_trial_native_files`，同一事务还登记四项审阅资产和试算结果。旧记录没有原生档时继续只读四项。浏览器通过[取件接口](api-contract.md#下载已选定的盲槽副本)接收已登记字节。历史进程不依赖原宿主目录，取件权仅限指定会话，在当前标签页内存中保留。原生副本不创建新的正式预览或源码提交。

明确启用 `MARKER_SELECTED_POCKET_CONTINUATION` 时，可从私有确认的原生候选继续加深。根件为第 0 代，每条分支最多生成 8 代候选。`live-v1` 依赖本次导入的宿主，`resume-v1` 从停机后的 API 数据目录恢复指定会话，使用新宿主和全新输出目录。启动器只读核对项目、会话和当前根，再比对 API 的能力和源版本。启动器之间对数据目录互斥。直接启动 API 的进程仍须单独停止。

API 沿冻结的父请求号回溯至当前根件，拒绝环、倒序和缺失的来源，再从根件逐步复核消息、私有确认、清单、原生档和四项审阅资产。追问只提供对话证据，不计作几何版本。启动时仅迁移与两版已知旧定义匹配的 `register_rect_pocket_parent` 触发器，保留历史记录。

仅 `rect-pocket-continue-v1` 私有消息携带直接父件的清单、FCStd、BREP 和索引的标准 Base64，含换行至多 384 KiB。其他请求仍限 64 KiB。生产者对照父件的实体和实际槽底，核对旧值后在隔离副本上另存，并对父子做几何差。原上传和宿主目录都不能充当归档父件。

以 R → P → Q → T 为例。生成 T 时，`parent_archive.root_version` 固定为 R，`version` 是 Q。API 从已复核的 P → Q 记录提取 P 的 CAD 预览号，写入私有 `source_base_preview_id`。宿主用它核对 Q 的清单，新清单的 `base_preview_id` 则指向 Q。若直接父件是第一代 P，省略该私有字段，按 R 校验。模型、浏览器和公开结果均不接收该字段或祖先档案。

### 从已绑定选区到提案

```mermaid
sequenceDiagram
    participant W as 受信会话
    participant A as 回环 API
    participant D as SQLite
    participant M as HTTPS Responses
    participant F as 受信 FreeCAD 宿主
    W->>A: 普通消息、原选区或指定候选、设置版本
    A->>D: 按会话、提交号与摘要查重
    alt 已有回执或未决记录
        D-->>A: 原回执、稳定失败或结果未知
    else 专用模式的新请求
        A->>A: 核对授权、项目、会话与版本
        alt 盲槽候选续改
            A->>D: 核验父链、私有确认与归档，补答另核对相邻追问
        else 从根件选面
            A->>A: 核验 BREP 投影
        end
        A->>D: 持久预留本次调用
        A->>M: 单次最小输入和严格 schema
        M-->>A: 结构化提案或传输失败
        A->>A: 复核同一代设置、来源、缺项和精确毫米值
        opt 已验证的盲槽候选编辑提案
            A->>A: 复核父件并重新投影根件选面
        end
        A->>D: 提交消息与追问或编辑，失败只结算调用
        opt 已受理且允许编辑
            alt 已确认的盲槽候选续改
                A->>D: 按直接父件及确认回执核对归档
                A->>F: 原选区、父件证据及冻结增量
            else 首次编辑
                A->>F: 冻结后的选区、驱动与数值
            end
            F-->>A: 几何读回和私有候选
            A->>D: 同事务登记四项审阅资产及合格盲槽子件的原生档
        end
    end
    A-->>W: 读取同一请求的回执和状态
    opt 已归档的盲槽候选
        W->>A: 本机口令及精确候选的私有确认
        A->>D: 复核根版和登记并保存幂等选定回执
        A-->>W: 原请求及确认号
        W->>A: 点击下载，提交确认号及候选和文件摘要
        A->>D: 复核绑定及归档字节
        A-->>W: 同一请求的 FCStd 重建副本
    end
```

API 在隔离的单次 HTTPS 客户端中复用 Responses 协议。API 进程只在内存维护设置，Key 经私有 stdin 传给客户端。外呼不持有 SQLite 事务或设置锁。模型只接收当前文本、缺项、不透明的选择编号与本次允许的驱动信息。精确面身份、坐标、源档及项目标识由 API 和宿主本地核验。服务地址由明确保存的 HTTPS 设置决定。回环限制针对工作台监听，验收只使用合成本机 HTTPS 服务。

指定盲槽候选后，缺量追问只核验已有证据，不投影、不派发宿主。补答使用新提交号，按追问的原提交恢复同一选择摘要。API 同时核对两轮的设置代次、面、父件、清单、确认号和原生文件摘要。SQLite 中追问自成一条对话链，补答沿用该链。对外的 `root_message_id` 始终指保存根件选面的消息。已消费的追问不能再接受补答，读取旧候选仍可按当时的不可变记录验证。

此通道仅用于本机受信样件或静态提取参数后重建的副本，依赖宿主与 API 的同一信任边界。SQLite 写入锁只保护登记。切版或失去连接期间已经交给宿主的计算可能完成，过期结果不会成为可下载候选。详见[试算状态](state-machines.md#本机-pcb-试算)和[联合复验](freecad-pcb.md#普通消息联合复验)。

## 可选的单 Worker 模式

`--single-worker` 显式启用固定任务。单 Worker 接受公开 B 孔深和内置方垫片已声明的类型化参数编辑，以及[单实体 STEP 只读会话](project-sessions.md#从单实体-step-开始只读会话)。普通消息可在明确选择方垫片版本后本地改径，或通过在线模型修改一项声明参数。空会话首件另需启用决策，见[单 Worker 方垫片](#单-worker-方垫片)。STEP 有单独的取消入口。上图及逐尝试 Docker 的监督、停止和接替规则仍属于原完整模式。

单 Worker API 启动时取得专用数据目录的 `agent-supervisor.lock`，持有到服务退出，防止另一个进程把仍在等待的请求结算为中断。该锁按数据目录生效，不参与项目间的任务调度。目录里如有受管模式的 `agent-sockets/`，跳过这项恢复。API 在启动时核对[未派发的首件和在线改参尝试](state-machines.md#显式单-worker-的持久领取)，不需要恢复模型设置或访问模型服务。

```mermaid
flowchart LR
    Bytes["独立的旧 step-sessions 实验入口"] --> Limit["API 限长、限时、计算摘要"]
    Limit --> Admit["事务内检查项目写入许可、新建成员和尝试"]
    Admit --> Queue["API 库内暂存 · 绑定项目、会话、尝试和摘要"]
    Queue -->|原 Worker 获得执行授权后复核| Child["Worker 私有暂存 · 有限时的原生 OCCT 子进程"]
    Child -->|原文件、BREP、索引、GLB、STL| Check["API 校验绑定与字节，再核对当前领取"]
    Check -->|同事务| Archive["冻结只读预览、结束尝试、清除暂存输入"]
    Queue -->|取消或失败| Fail["清除输入、保留终态回执、无预览"]
```

[STEP 转换器](../cad_samples/step_origin.py)由既有 Worker 直接启动。程序路径来自固定安装目录，输入通过标准输入提供。子进程在专用目录运行，环境不带 API 地址或密钥。墙钟限时取 Worker 原超时与 30 秒的较小值，CPU 20 秒，虚拟地址空间 2 GiB，单文件 12 MiB。上限不放宽宿主已有约束。进程组退出后清理临时转换目录。任务日志只保存领取元数据和执行状态，不保存文件内容。此边界依赖可信本机和可信 Worker，资源限制不提供多租户隔离。

API 与 Worker 分属两个容器和两个持久卷。API 持有 SQLite、源码 Git 和归档，Worker 持有固定 UUID、执行日志及每尝试工作目录。API 不挂 Docker socket，也不创建逐尝试容器。Worker 通过原 HTTP 读取目标和提交进度、候选、完成或失败，CAD 只读查询仍由 API 的 CAD worker 处理。两者不共享 API 数据卷，Worker 不接收模型或设备凭据。这是可信 localhost 单人边界，Worker UUID 是归属标识，不是认证秘密或多用户授权。

schema 17 在一次事务内扩展 `remote_worker_jobs` 的类型约束和 STEP 暂存列。旧表按原 rowid、尝试、状态与领取者复制，保留不可变 owner 和单个 claimed 的唯一索引。原模型归档不改写。配对升级 API 和 Worker，旧程序不能回读 v17。回退须恢复升级前的配套备份。`cargo test --locked --lib v16_worker_queue` 验证原领取与队列顺序。

固定 Worker UUID、FIFO 和单个 `claimed` 的唯一索引继续生效。启动事务在 v22 库上加建 `remote_worker_reservations`，不改原表、旧行或 `user_version`。预约和已授权任务共用原领取位置及项目写锁。API 只在领取事务同时插入了预约记录且 `journal_id` 为空时对外返回 `reserved`。绑定后返回 `claimed`。升级前已领取的任务没有预约记录，可能已经启动，保持 `claimed`，不能靠补发确认解锁。升级前停机备份两卷，使用同版 API 与 Worker。

```mermaid
sequenceDiagram
    participant U as 会话运行块
    participant W as Worker
    participant A as API 与 SQLite
    participant C as CAD 子进程
    U->>A: 读取会话与尝试的 worker_job
    opt 位置空闲，队首等待期间有身份不匹配的领取请求
        A->>A: 拒绝领取，仅在内存中记下队首和拒绝时间
        U->>A: 继续轮询当前会话
        A-->>U: 仅近期多次拒绝时附固定原因码和剩余有效期
        U->>U: 从本次请求起计时，过期即恢复状态未知
    end
    alt 普通建模在领取前撤回
        U->>A: stop 会话、尝试、修订
        A->>A: 同事务结算 queued、写可见事件并结束尝试
        A-->>U: cancelled 与原事件 ID
    else 领取先提交
        W->>A: claim 固定 owner
        A->>A: 同事务占用唯一位置并写入预约
        A-->>W: reserved，丢失可由原 owner 重领
        U->>A: 旧排队页面请求 stop
        A-->>U: 409，保留占位
        W->>W: 生成日志 UUID，同步预约文件和目录
        W->>A: confirm 任务 ID、修订、owner、日志 UUID
        A->>A: 核对当前尝试并绑定唯一日志
        A-->>W: claimed 与日志 UUID，丢失可用原日志重试
        W->>W: 核对回执，持久化 claimed 和启动前的 spawn_pending
        W->>C: 启动一次
        W->>A: 对账后按原任务和修订 complete
    end
```

会话运行块沿用原有 GET 轮询。[建模状态](api-contract.md#单-worker-建模状态与撤回)由 API 在同一读事务内根据尝试、领取、预约和已有事件推导，浏览器无需读取 Worker 日志。撤回只处理尚未分配给 Worker 的普通建模作业，保留消息、检查点、预览及修订。API 不发送进程信号，也不为此路径建立 Docker 清理回执。

领取拒绝提示按 Store 保留一条临时记录，与领取和会话查询共用连接锁排序。记录只使用队首尝试 ID 和单调时钟，不保存请求身份、日志或请求正文，不写 SQLite 或会话事件。浏览器只核对当前会话、尝试、修订和排队阶段，提示变化复用会话响应，不请求 Worker 接口。记录缺失或读取失败时明确显示状态未知。提示不参与调度、授权、结算或撤回判定。

确认回执丢失后，Worker 只能用仍处于 `reserved` 阶段的原日志重试确认。授权后丢失日志、进程状态不明或旧库无法证明从未授权时，原位置继续由该任务占用。没有领取租约和超时抢占。API 的终态围栏保护既有归档，不能代替对旧进程是否退出的证明。详细规则见[领取契约](api-contract.md#显式单-worker-领取契约)和[故障验收](state-machines.md#显式单-worker-的持久领取)。

`tests/compose_worker_http.py` 提供专用空 Compose 卷上的通用 `task` / `reopen` 检查入口，具体参数见脚本 `--help`。该模式不能借用旧的逐尝试 Docker、API 崩溃或 Agent 接替验收来证明其隔离和恢复行为；脚本存在也不代表当前环境已运行通过。

## 所有权与边界

- **API** 是持久状态的唯一写入方。它接收完整快照，从清单、源码包和索引派生参数、`source_python` 和几何引用；不再接受这些字段与模型分别写入。资产字节、原始 CAD 身份、API 预览关联、当前指针及事件在同一事务提交。下载只读数据库中的归档字节。
- **CAD producer** 负责正确生成并冻结同一构建的 manifest、模型、索引、源代码与派生证据。当前 API 假设 producer 可信，检查清单一致性与受支持的文件结构；不会证明 producer 身份、重新执行源代码或核验 CAD 几何语义。
- **Agent** 通过 HTTP 读取输入、提交检查点和完整快照。一次尝试由独立的 `cad-agent` 进程运行，接替进程使用新尝试 ID 和新目录。手动模式由操作者停止旧进程并调用恢复端点。受管模式由 API 观察容器退出并接替，或响应替换请求。API 复制已保存的计划，新进程从冻结基准重建。
- **CAD 编辑** 从绑定到基础预览的面标注起步。Agent 暂存 API 归档的模型，修改可信本地 CAD 源的孔深参数并构建。归档中的代码用于回放和审计。构建通过内核对比后，把新源、模型、版本化引用和差异资产一起冻结。
- **执行目录** 由 API 按会话/尝试分配。请求传入原始文件字节和包内相对名称，不接受宿主机文件路径。目录内容是可变暂存；接受后重写暂存模型、索引或源码不会改变已归档结果。
- **CAD 查询** 由 API 从 SQLite 读取指定预览的归档清单和模型资产，单独暂存后调用仓库内 `cad_samples.review`。进程只接收 API 暂存的输入和本次查询参数，归档中的 Python 源不执行。查询结束后清理暂存文件，结果随 HTTP 返回。查询计算期间不持有 SQLite 锁，结果不写入候选或事件。3D 测量复用同一进程完成已选 CAD 几何的吸附和解析圆读数。剖面测量可直接消费当次截线的端点、解析类型与半径。运行环境仍为可信本机进程。 面边最短距离由 OCCT 在两个裁剪后的几何元素上求解，API 按原顺序核对两条引用、最近点坐标与长度。
- **普通剖面** 由 API 按需启动一个只读 Python 子进程，复用已加载的 CadQuery 和 OCP。每次仍走同一 CLI 解析、快照校验、BREP 读入和输出核验。相交可能改变内存形体的顶点容差，跨请求复用形体会使相同剖面的摘要依赖操作顺序。进程间只用私有管道传递 API 构造的参数与单次回执，不开放新端口，不连接建模队列。并发、超时和回收见[只读剖面进程](state-machines.md#只读剖面进程)。
- **浏览器** 从某个 API 预览读取 GLB/STL 和索引。面/边标注显式绑定预览 UUID 与 `part_id/element_id`；`resolve` 从同一快照取出完整 CAD reference 和索引定位信息。无需外部 sidecar，也不猜测跨版本面/边映射。工作台用 Three.js + WebGL 2 显示模型并拾取原版几何。 零件树与只读导航器都读取正在聚焦的 Viewer，显隐与独看是该 Viewer 的显示状态。分屏标签先完成自身点击再激活对应 Viewer，父窗格不能在手势中抢先激活旧标签并滚动目标；活动标签的键盘焦点仍同步当前分组。[Viewer 状态边界](state-machines.md)。拾取只接受可见零件中的原生几何，精确剖面与审批仍读取完整归档。停靠、工具栏、主题、分屏和通用查看器不持有会话或附件数据。审查模块管理会话草稿，草稿与历史共用附件标签及定位动作，历史剖面复用剖面查看器的只读模式。
- **对话提交** 由 API 按会话和提交 UUID 幂等落库。API 核对原预览归属，读取已有标注或调用相同 CAD worker 验证边环和截线。计算期间不持有 SQLite 事务。通过验证后原子写入文字和附件，回执仅在提交成功后返回。剖面历史保存验证过的截线显示数据、原切面修订、显示基与观察状态。圈选、画笔、文字及箭头在同一消息记录中冻结原画幅、归一化点列和模型相机或精确剖面，回放使用这些记录。模型笔迹也会冻结捕获时的零件显隐。文字和箭头的可选吸附引用按原模型索引或原截线校验。默认仍只追加审查记录。显式启用本地回放时，已有模型的可信 `source_context` 与有界建模要求可在同一消息事务中接受源码尝试；空会话首件另需管理员配置决策程序。样件孔深操作仍可通过原独立命令解析已保存的附件。[对话提交契约](api-contract.md#对话消息与附件)
- **Docker 与工具** 在受管模式下，API 拥有 rootless Docker 接口。每个活动尝试只有自己的可写 hostpath、只读镜像、独立 PID 命名空间和本地临时目录。Agent 通过尝试专属的 Unix socket 下载冻结输入，API 为它限制可读的基准和可写的尝试。Docker socket、SQLite 和其他会话目录在容器之外。专用云的 cgroup driver 为 `none`，CPU 和内存配额未启用。

### 浏览器与 API 的双向多流

同源 HTTPS 协商 HTTP/2 后，浏览器保持一个会话事件下行流。发送、补答、停止和取件各用独立 HTTP 请求，同一连接上的这些请求可以并行完成。浏览器 Fetch 无法在同个请求里边上传边读取回复。这里用独立流实现双向交互，保留原有授权、幂等与版本绑定。TCP 丢包仍可能影响整条 HTTP/2 连接。

```mermaid
sequenceDiagram
    participant Web as 浏览器
    participant API as API
    participant DB as SQLite
    Web->>API: GET 事件快照
    par 下行流持续打开
        Web->>API: GET events/stream?after=N
        API-->>Web: NDJSON 首行及空闲心跳
    and 独立上行请求
        Web->>API: POST 消息或操作
        API->>DB: 提交原业务事务
        API-->>Web: 该请求的回执
    end
    API->>DB: 按会话读取已提交事件 id 大于 N
    API-->>Web: 在下行流追加事件
```

SQLite 写入钩子只唤醒订阅者。API 通过同一连接锁在事务结束后按游标读日志，每批最多 32 条。订阅先注册再读，慢客户端从持久日志追赶。回执和事件的网络到达顺序无保证。断开读取不影响 Agent，服务退出时主动结束订阅。同一下行流还携带按执行身份替换的模型草稿。[会话事件契约](api-contract.md#会话事件流)

### 模型到浏览器

```mermaid
flowchart LR
    P[HTTPS Responses] -->|SSE 或单次 JSON| I[隔离传输进程]
    I -->|可见文字增量与工具名| L[会话内存快照]
    I -->|完整输出且成功退出| V[版本与参数校验]
    V -->|正式回复和工具回执| D[SQLite 事件日志]
    V -->|受控操作| C[CAD 执行器]
    L --> S[会话订阅]
    D --> S
    S --> W[浏览器对话区]
```

受管规划、修正和单 Worker 对话复用同一条传输。模型进程以逐行 JSON 输出草稿和最终结果。每个会话只保留一份活动快照，慢连接跳到最近前缀。切换设置或取消尝试后，旧任务不能替换新任务的草稿。只有持久事件使用回放游标。对话区独立订阅，文字增量不驱动三维场景重建。

### 原事件中的阶段观察

API 准入、Agent 本地工具和服务端 CAD 协调分别在既有 attempt 事件中记录有界观察，不新增存储表或追踪服务。普通消息准入在原事务提交前关联消息 submission；工具时长由 Agent 上报，CAD 请求/runner/清理/归档由 supervisor 观察。`finished` 只说明 runner/清理已返回，`archived` 才绑定实际 preview/source commit；观察不控制成功状态或解除写入围栏，旧 attempt 收尾也不能借此写候选。计时分属不同范围，不能当作纯内核或端到端耗时。[字段与计时边界](api-contract.md#原事件内的操作阶段观察)

反馈在捕获时将所选 attempt/revision/cutoff 的有界 trace 投影进 `events.json`，晚导出不再查询。显式同会话 resume 链只关联根消息/API 准入，工具/CAD 保持所选 attempt；原 source message 精确绑定不变。缺失和截断明确报告，旧 coordinator/旧 capture 不补录。[冻结关联](api-contract.md#冻结所选操作的阶段关联)

## 用户主动停止受管目标

停止是应用到 API 的控制请求，按路径 sid/aid 和输入修订绑定目标，不由 Agent 工具或普通消息推断。API 持久层复用现有事件表：事务内先把当前尝试结算为 failed、会话置 idle，并保存 `attempt_finished` 与单次 `attempt_stop_requested`。不迁移数据库 schema，不清除检查点、修改已归档版本或推进输入修订。重试先查原目标的接受回执，不能把旧停止作用到同会话的新尝试。

监督器在同一准入协调下设置 stopping，阻止首件和其他受管新目标；随后复用独立 CAD scope 的关闭与清理屏障。正在执行的 Docker 启动不能被直接丢弃，排队目标也要等前驱退场。持久写入 `attempt_stop_cleanup: cleaned` 后才释放占位；启动或清理结果不确定时记录 blocked 并保留阻塞。HTTP 接受回执与资源清理结果分别可见，数据库 idle 不是资源完成凭证。旧 Agent 因主动停止失去资格后，不进入崩溃自动接替。

后半清理窗口有窄范围的持久恢复证据：只有 Agent 启动已经确认、私有 socket 已关闭、实际执行就是停止目标（没有排队前驱）、CAD scope 已关闭且全部构建成功 drain，监督器才在事件表写入 `attempt_stop_recovery_ready`，随后按返回的完整 CID 删除 Agent。其 `managed-stop-recovery/v1` payload 绑定原停止事件 ID、修订、规范化数据根原始路径字节的 owner 摘要、Docker daemon ID、完整 Agent CID 与 `cad_scope:"drained"`；session/attempt 由事件信封绑定。这说明资源集合已收敛为该 Agent，不是已完成删除的回执。证明阶段任何 daemon、归属或存储错误都会保留清理错误与 blocked，不按名称兜底删除后视为成功；精确 CID 清理后还须再次核对 daemon 身份。

启动持有该数据根的受管锁，先执行原 owner 清扫并保留清扫前的精确容器观察；对未 cleaned 的停止，在原 current failed/session idle 围栏下验证唯一证明、同 owner/daemon 及完整 CID，拒绝额外同 attempt 容器等矛盾证据。只有该 CID 被确认移除或精确查明已不存在，才持久写原 cleaned 并释放这一会话。缺证明、旧版本停止、排队/启动不明、CAD 排空失败、daemon 改变或记录矛盾继续 blocked；空容器列表不构成证明，不自动补写缺失证据。没有新增公共恢复接口、数据库迁移或通用资源账本。

恢复只完成停止清理，不启动 Agent/CAD 或复制检查点。用户后续建模仍经既有消息/参数入口创建新尝试，从明确归档基准和本轮输入开始，不把停止前未归档补丁或追问自动带入。停止与恢复证据不加入 Agent 私有 socket，也没有前端或模型工具接线。[运行与恢复边界](architecture.md)与[运行与恢复边界](architecture.md)分别记录历史和本次范围。

## 普通消息进入源码 Agent

Web 记住用户明确选择的可编辑 Viewer，在发送快照时解析该 Viewer 当前已归档的预览、源码 commit 和会话修订。已完成参数标签保留相同 view ID，但其预览由 B 更新为 C，普通消息必须随之绑定 C；草稿等待、构建、无效输入或错误时不可沿用屏幕上残留的成功图形。编辑目标与附件查看分开维护：打开或激活归档模型/剖面可以选择目标，查看历史附件只显示原版证据；关闭目标页或缺少可核验来源时不取当前候选、自动焦点或附件版本作替代。待答消息仅能从当前可编辑 Viewer 恢复已冻结的同版目标，显式切版或清空仍优先。

[显式构建附件](api-contract.md#对话文件回执)使用同一受管首版执行路径。仅本机受管 API 用工作台口令授权，绑定会话内不可变的文件回执，在写消息的事务中将原文冻结到首版检查点。监督器跳过模型提案，校验该消息绑定的源码字节与检查点一致。协调 Agent 只写文件，导入和重算都发生在无挂载的隔离 CAD 容器。归档沿用首版源码、几何和修订校验。

逐尝试 Docker 模式在回环监听、配置访问口令且未开回放时，支持[按需读取和修改源码](../deploy/provider.md#受管项目的源码修改)。空白项目只提供首件追问和单文件构建工具。已有预览时，API 在消息入库时锁定用户选择及模型配置代次，提供修订号、已勾选引用摘要、Python 文件名和 FreeCAD 主文件行数。对受管 FreeCAD 源码，API 在冻结的 Git 版本内按字面查找或读取指定行，仅把最近的至多 4 KiB 片段交给模型。模型可读取局部源码，或请求把最新片段中的唯一匹配替换后构建。API 将校验过的直接补丁写入原尝试，再将其交给现有 Agent 和隔离 CAD 容器。模型凭据只由 API 及 HTTPS 子进程持有。

离线源码回放仅在受管 `--scripted-replay` 已启用、消息带 `source_context` 且文字符合现有离线命令范围时接受执行。首条要求至少一个本轮勾选标注；补答验证最新追问、原基准、commit 和修订。API 用一个 SQLite 写事务保存消息、冻结附件、源码尝试及 `conversation_source_inputs` 接收结果，再交给已有监督器。相同提交 UUID 返回原结果，不重新按焦点或配置分类；已接受但尚无监督任务的 running 尝试可由同一消息重试跟随启动，不另建尝试。这不扩展为 API 任意中断后的完整恢复保证。

`SourceGoal.message` 只携带该轮已冻结的选中附件及各自原 commit/CAD 身份，另保留前次追问的最小文字和原因。它不赋予跨版几何重绑或额外 socket 权限。现有源码策略依据用户明确命名的参数与真实 `ListSource` / `ReadSource` 结果决定补丁，附件面、拾取点或相机不会被猜成源码位置。候选仍通过原隔离 CAD runner 和归档事务生成。[消息接收契约](api-contract.md#普通消息的源码执行上下文)

### 同一 API 的空会话首件分支

管理员在本地回放之外显式配置 `--initial-project-decision EXEC`，才为无归档预览、无附件、无明确目标的会话启用首件纯文字决策。现有 Web 发送的空 `source_context` 目标（预览与 commit 为 `null`）表示尚无模型，不要求伪造基准或标注；有归档、附件或明确目标的消息不由此分支接管。接收仍复用普通 `messages`、冻结消息及 `source_dispatch` 回执，同一提交重试不重复分配尝试。Web 回执保留原 context，并在 accepted 结果中返回尝试 ID 与空基准/commit；未传 context 的旧客户端保留原回执形状，内部仍保存幂等派发记录。

协调 Agent 通过本次受限 socket 读取首件观察，把冻结文字及服务端绑定的当前首件追问交给管理员选择的容器内程序。程序只能返回 `ask`、`no_action` 或受限尺寸 `create` 决策；API 接受并冻结合法计划后，才允许从固定方形垫片模板创建 `model.py`，用同一独立 CAD runner 构建和归档无父 commit 的根快照。追问先结束当前回合，补答以新消息、新尝试进入；`no_action` 完成已经启动的规划尝试，不构建 CAD。程序路径不能来自 HTTP 请求。此候选不暴露公共 `source-projects` 路由，`attempts` / `managed-attempts` 也拒绝外部 `ProjectGoal`（`create_cad_source_project`）与 `ProjectDialogue` goal；无基准 `ProjectGoal` 只来自本消息路径的 `ProjectDialogue` 与已接受检查点。[工具协议](agent-tools.md#首件对话决策)

首件默认关闭，无真实模型 provider 或通用自然语言建模承诺。未配置程序时精确保留原消息分类：仅开启源码执行时，普通闲聊为 `source_dispatch` 的 `no_action`；空目标文字若命中源码改模分类仍为 `422 source_target_required`，不会为首件接入改成无条件保存或 disabled。

首件接入不移植早期分支的启动自动续跑。API 重启继续使用下文的精确 owner/CID 结算，保留检查点但安全失败，不自动创建替代首件或候选。两条消息路径在同一启动中的真实 CAD 结果与限界单独记录，既有故障验证不因代码合流被重新宣称通过。[对应 API 契约](api-contract.md)

## 样件命令在工作台中的位置

- 对话使用同一附件定位和候选卡。动作仅出现在符合条件的已发送孔壁标注下，并复用操作详情档位。停靠、主题与标签由工作台外框持有，3D 和实时剖面由既有查看器显示。浏览器按事件游标读取 API，用户显式打开候选。
- API 从 SQLite 查找固定消息和已冻结的标注，核对公开 B 的原始 CAD 身份和孔壁引用后派生 Agent 输入。纠偏在同一事务内建立新输入及旧写入围栏并写回执事件，保留来源与基准。API 提交后直接返回回执。每会话监督器独立等待正在执行的 Docker 命令，确认旧容器移除后才按最新目标安排建模。手调参数使用相同的接收与调度流程。
- 归档候选按自身 API 预览 ID 请求 `Y = 18 mm` 剖面。尺寸来自实际 BREP 截出的对应直线边，改动预设切面后收起这项指定孔位的读数。剖面查询独立于 Agent 写入。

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
    Preview -->|"另开或继续指定草稿"| Client["浏览器按会话、原版和草稿 ID 跟踪"]
    Client -->|"提交 UUID、基准、参数、输入修订"| Receipt["API · 按提交 UUID 核对手调回执"]
    Receipt -->|"同一请求重放原回执"| Client
    Client -->|"关页后主动恢复"| Verify["只读核对原草稿、归档、受理事件与当前排队状态"]
    Verify -->|"取得该请求的同源独占锁"| Withdraw["仅本页可撤回该排队任务"]
    Verify -->|"无独占锁或证据不全"| Observe["仅查看当前作业"]
    Withdraw -->|"用户再点取消并复核"| Stop["原 stop 接口与 Worker 预约互斥"]
    Receipt -->|"新提交"| Validation["API · 校验声明与参数"]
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

API 在同一写事务中核对请求、创建尝试，并把手调 UUID 和请求摘要写入接收事件。单 Worker 入队也在该事务内完成。重放不另建尝试、不重复排队，也不切换监督器的当前任务。不同标签按草稿 ID 合并本地记录。即使目标尺寸相同，也只有提交 ID 与接收事件匹配的草稿能认领任务。

手调请求随草稿保存项目、会话、原草稿与基准预览、源码提交和清单摘要。受理后附上请求摘要、接收事件 ID、尝试 ID 和修订。原提交页和显式恢复页用 Web Locks 按提交 UUID 互斥，关页释放锁。恢复页只在当前运行块内保留撤销权限，不写原标签的纠偏凭据。浏览器锁仅协调同源标签，API 仍按单人本机模式校验作业与修订。[单 Worker 建模状态与撤回](api-contract.md#单-worker-建模状态与撤回)

通过原标签打开的新窗口可能复制其 `sessionStorage`。Web Locks 不可用时，手调控制权限于原提交页面的内存，页面重载或关闭后只读。锁可用时，浏览器自动还原的原标签可以继续持锁，其他标签不能接管。

版本声明是服务端注册的有限配方。固定 B 样件以 manifest 摘要识别，新版通过成功手调的来源和冻结参数继承配方。没有通用参数发现。手调计划只含基准与数值，使用已安装的生成模块并复用内核比对。用户输入不提供脚本、表达式或文件路径。候选写入仍由 API 在事务内检查。同一个历史快照可以派生多份草稿。每份草稿从原版复制相机、切面位置和观察状态。浏览器核对手工任务的来源、尝试 ID、输入修订和预览身份后，只更新发起操作的草稿及其剖面。其他草稿和历史标签保留原来的归档。几何拾取引用仍属于产生它的归档，切版后需重新拾取。[浏览器验收](parameter-workbench-validation.md)

## 单机生产入口

```mermaid
flowchart LR
    Bundle["Actions 可选受管包 · 提交与镜像 ID"] -->|从未启动的容器提取宿主程序| API
    Bundle -->|导入同版 Agent 和 CAD 镜像| Docker
    Browser["浏览器 · 本机 HTTP 或可信 HTTPS"] --> API["Rust API · 同一个站点根"]
    API --> Web["构建后的 index.html 与 assets"]
    API --> DB["数据目录 · SQLite 与会话清单"]
    API --> Git["宿主机 Git CLI · 数据目录中的裸库"]
    API --> Docker["本机 rootless Docker daemon"]
    Docker --> Agent["CAD Agent · 独立工作区和受限 socket"]
    Agent -->|"原执行与预览 UUID · 候选补充请求"| API
    Docker --> Runner["受管源码 · 无挂载的隔离 CAD runner"]
    API -.-> Bambu["仅完整工具链 · Bambu Studio CLI 与发行版预设"]
```

[`deploy/workbench managed`](single-host-deployment.md#受管建模) 在宿主机以前台进程运行 API，使用当前用户的本机 rootless Docker 端点，不启动切片器或回放程序。源码协调 Agent 和隔离 CAD runner 默认共用一个镜像，分属两个容器。两者都不挂载 Docker socket。原单 Worker Compose 的执行边界保持不变。

数据目录中的会话清单只暴露项目名称及已列出的会话入口。SQLite、Agent 工作目录和临时切片目录不由静态路由提供。启动前检查 Agent 容器内的实际挂载身份及其读写权限。只读 CAD 查询仍由 API 调用宿主机 Python。 [启动与恢复](single-host-deployment.md)

### API 强杀后的有限启动结算

API 进程中的监督任务不会跨 SIGKILL 保留。受管 API 重启时，以规范化数据根路径的 SHA-256 生成精确 `io.marker.api-owner`，持有该数据目录的监督器锁后列出并 inspect 本 owner 的遗留容器。仅当容器的 session/attempt 标签与数据库当前且仍为 `running`、修订一致的尝试匹配时，才有依据把该受管尝试持久结算为 `failed`、会话置为 `idle`。同一尝试只追加一次 `attempt_finished`；原输入修订、当前尝试指针、检查点和预览指针保留。失败状态本身撤销旧写入资格，无需伪造新修订或候选。

结算先于按不可变容器 ID 的移除确认，全部本 owner 容器清理完成后才输出 `LISTENING` 并提供 HTTP 服务。已完成或过期尝试的同 owner 容器仍会清理，但不改写其数据库历史；非本 owner 容器不处理。清理失败不能继续提供服务，已经落库的失败结算也不会恢复成 `running`。启动不自动 resume、不生成新候选；保留检查点不代表 failed 尝试可以直接调用 `/resume` 恢复，后续明确新请求另行创建尝试和修订。

这不扫描并失败所有 `running` 行。没有精确容器证据的手动尝试、已接收但尚未启动的目标，或仅发现旧 A 容器而当前已切到尚无容器的 B，都不据此推断 B 的受管身份。该限制也不覆盖 Docker create 晚到、启动结算过程中再次崩溃或数据根迁移。

API 启动恢复只结算具有完整归属证据的中断尝试；结算后保留原修订和检查点，拒绝旧写入，不自动启动接替、CAD 或新候选。无法证明归属或清理完成时保持阻塞。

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

`conversation_source_inputs` 通过同一加性 DDL 路径补入现有 schema 8，按消息 ID 唯一保存源码上下文、不可变接收结果和可空尝试 ID，不改写旧消息或归档。

反馈快照将 schema 升到 9，加性新增 `feedback_actions`、`feedback_action_stats`、`feedback_snapshots` 三张表。前两者维护有界动作环和每会话淘汰统计，后者不可变保存 manifest 与压缩包 BLOB；不修改原消息、事件、预览或源码 Git。旧 schema 8 API 拒绝打开 schema 9，回退使用升级前完整停机备份。[备份边界](single-host-deployment.md#停止备份与恢复)

### 本机反馈快照边界

显式 HTTP 动作记录与 Agent 事件分开：全当前 API store 共用 200 条/65,536 字节容量，API 按 session 验证引用并只导出所选会话。当前没有 project ID，不按会话清单的项目显示名扩大范围；数据目录边界不新增项目权限。创建反馈在同一 SQLite 事务中绑定选中 event 的 attempt 与其已归档 base/result preview，再冻结允许字段的历史窗口和显式证据。源消息只取 `conversation_source_inputs.attempt_id` 的精确绑定，不沿恢复/接替链猜回溯；显式旧版证据仍属于旧 preview。原一次性 `/feedback` 可引用 running、completed、failed，但仍要求归档版本；即时捕获的可空版本规则见下。

工作台通过现有历史条目/对话预览卡的显式打开回调报告 `preview_opened`，并在已保存几何标注加入草稿、或核验引用后显式定位已有标注时报告 `annotation_selected`。目标先验证为已知绑定归档，异步定位受过期检查约束；发送 helper 固定原 preview 的 session/ID，不随之后会话切换重绑。仅发送类型和已有 ID，不收文字、原始几何或普通焦点/自动载入/轮询/刷新/未保存拾取/切片事件。

每个动作只尝试一个带超时的 POST，原操作不等待记录结果，无重试、队列或读环依赖。失败与预算拒绝不影响原操作；超时不证明服务端未写入。服务端 sequence 表示接收写入顺序，不能承诺点击顺序或完整采集。`explicit_http_record` 保留直接 HTTP 合同，也可来自上述 UI 回调，但不是可信浏览器来源证明。后端动作环和反馈总预算不变，未增加反馈 UI 或视觉；这里不声明新的浏览器实测结果。

API 不读调用方路径、URL 或进程环境，不扫描工作区；已存 payload 经解析后按允许字段投影，原始工具输出、goal、checkpoint 和未选证据不写入包。原一次性反馈的证据图片只复用已有规范化 supplement PNG，剖面只取已存结果摘要，不运行新 CAD 查询；后续用户显式图片路径见下。可见文本按已声明凭据模式过滤和限长，记录省略统计；不承诺完整秘密检测，不对图片 OCR。固定成员经本机 GNU tar/gzip 在私有临时目录打包，8 MiB 上限含 tar 开销；归档摘要和不可变字节在事务中一起提交，下载再核对摘要。没有反馈创建/导出 UI、外部上传、issue 创建、模型调用、切片或新增 Agent 权限。[对应 API 契约](api-contract.md)

### 捕获与导出分离

schema 10 加性新增不可变 `feedback_captures` 与 `feedback_capture_files`，保留 schema 9 的包与原接口。capture 在同一事务内校验显式 event/attempt 与可选 exact origin、归档 preview，再保存净化核心字节和消息/事件高水位；省略 preview 固定为 null，不采用未来候选。它仍需要已存操作，不能代替没有 event/attempt 的通用 UI 故障记录。

延后 export 只复用 capture 的历史、动作、版本及工艺字节，附上此时填写的描述与明确选择的截止位置内旧证据；不从当前会话重建上下文。输出 manifest 绑定原 capture ID、时间、摘要及核心文件描述符。不同 submission 可产生多个独立包，没有可变草稿。核心加 manifest 限 1 MiB，最终归档限 8 MiB，但保存总量尚无 quota/GC。消息/事件通过普通 API 只追加，未新增其不可变 DB trigger，不能把 ID 截止位置当作抵御直接 SQL 改写的保证。[对应 API 契约](api-contract.md)

历史切片反馈在上述 capture 内复用已有切片收包验证：显式 slice job/盘号与批准预览、源码版本绑定，成功状态下把选中盘摘要及整 job 的归档有效设置投影为 `process.json`，与其他核心文件一起冻结。slice job 不是 CAD attempt，不补造事件或消息来源；无新表、事件通道、切片器或归档存储。默认不复制二进制与配置脚本，详细合同见[对应 API 契约](api-contract.md)。

用户晚填材料阶段采用 schema 11 的加性 `feedback_images` 表，图片直接引用 capture，通过 capture 约束 session 和本机存储域。复用 supplement 的 PNG/JPEG 解码/规范化函数，不复制原 metadata 或引入通用上传服务。上传不更新 capture 或 Agent 事件；只有 export 的显式 image IDs 进入包。正文以有界、类型化 JSON 保存，图片从本机受限下载入口读回；冻结的五份核心字节保持不变，用户新增材料有单独 manifest 描述。旧捕获、旧包和缺省请求哈希保留；没有 project ID 时不把显示名称当权限边界。每草稿图片条数/字节有限，总 capture/包/图片存储仍无全局 quota/GC。[材料合同](api-contract.md#晚填正文与用户显式图片)

反馈整体预算在 schema 12 中单独保存管理员上限，默认 64 MiB，同数据目录所有会话共享。六张反馈数据表及设置表按实际列字节与固定行额度计量，在原 IMMEDIATE 写事务内检查；没有异步计费、后台任务或新用户账务。新草稿/图片/包先核完整待存行，动作环原有替换/统计在事务结束前核量，拒绝会回滚全部关联写入。已有包与 capture 不回写，幂等返回先于额度检查；旧库超限保留读取，未知计量守住新写入。此前文档中总容量无上限的缺口由此补齐，仍不提供删除/GC 或整个磁盘硬配额。[合同](api-contract.md#数据目录整体反馈写入预算)

### 本地 Issue 正文草稿

Issue 草稿是已完成反馈包的只读投影，不是新草稿存储或发布通道。API 先按 session/snapshot 查找不可变包回执并限制读取长度，再核对归档摘要，以已锁定的进程内 `flate2` 和严格有界 USTAR 读取器检查本服务固定成员、文件摘要与持久 manifest，再从冻结内容生成最多 96 KiB Markdown。读取器不落地解包、不运行外部命令，不查询最新会话或环境补缺；无新表、预算写入、事件、身份认证或 Agent 权限。session 归属检查不等于作者认证。

默认输出已知事件/阶段/状态的固定标签，结构化错误与应用版本缺失时明确未记录；切片器版本仅投影已归档盘反馈内格式受限的 Bambu Studio 版本。ID、路径、摘要、预设/材料名、对话、动作、图片、日志与链接不自动输出；只有调用方逐项选中的冻结用户文字进入惰性代码围栏，并复用有限凭据模式过滤。结果只是本机 inline/下载预览，尚未批准或外发；无反馈 UI、GitHub、网络、模型、CAD 或切片调用。[输入与只读边界](api-contract.md#本地-issue-正文草稿)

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

切片 POST 在数据目录的单写者锁下处理新作业。API 先按提交 UUID 查原回执，在 Worker 预约和 SQLite 提交之间协调并发重发，预约期间不持有数据库事务。启动时在 v22 库加建只追加的 `slice_submissions`，旧行和 `user_version` 不变。一个 UUID 只关联一个作业，预设与作业在同一事务内落库，按作业的不可变计划及审批外键绑定原预览、manifest 和 STL。事务提交后才向 Worker 发送作业 ID。重放只读原受理信息，切片关闭时仍可恢复。见[提交契约](api-contract.md#m3--模型审批切片作业与确认)。

工作台按会话在内存中保存切片表单。打开时取当前聚焦的归档模型，或由用户指定目标，固定预览 UUID 与 manifest 摘要。轮询出现新候选、切换分屏或重新打开对话面板都不能替换目标。提交时再次核对目录、manifest 条目、STL 条目和当前编辑区的模型身份。仅当该版 GLB 校验通过且画布就绪时，才向 API 请求审批。服务端仍独立验证审批材料。

```mermaid
flowchart LR
    Form["切片表单"] -->|"按原版、计划、预设保留本标签请求编号"| Submit["审批后提交"]
    Submit -->|"已核对的 202"| Received["记住该作业并清除对应待收回执"]
    Submit -->|"回执未知，保留编号"| List["按会话读取任务与已就绪归档"]
    Received --> List
    Open["重开会话或手动刷新"] --> List
    List -->|"按切片 ID 去重"| Cards["运行中、失败、已完成"]
    Cards -->|"仅轮询运行项"| Status["GET 当前任务"]
    Status --> Cards
    Cards -->|"用户打开已完成项"| Verify["核验原归档、清单与所选盘的刀路"]
```

任务查询独立于写入和 Worker 连接。浏览器仅信任当前会话及项目匹配的 API 记录。本地引用用于排序，不能授予确认或入队权限。用户显式重试原计划时才重用同一提交编号。在新标签页查看任务不会接管原提交。

API 从 SQLite 读取审批所指向的冻结 STL 和 manifest，并重算摘要。每次作业使用新建的 0700 目录和新的 Bambu 数据目录，由 API 指定可信本机可执行文件及对应预设。适配器准备纯模型输入 3MF，关闭自动摆放、自动定向和旧切片复用路径。一份预设在作业准备时加入唯一注释，实际导出的配置和执行区 G-code 都需含该标记。适配器比对导出三角网格、实际放置和盘成员，另查首层足迹是否越界。`result.json` 的模型边界须与导出一致，每份嵌入和独立 G-code 须字节一致并匹配自己的盘实例。版本、有效配置和作业标记继续参与核对。ZIP 和嵌入 MD5 用于完整性检查。作业归属另外来自 API 的私有执行与捕获路径、作业标记以及一次事务归档的 SHA-256 凭证。

切片进程既不接收客户端的已有 3MF 或 G-code，也没有 SQLite 写入接口。受管 CAD Agent 的可写路径和 HTTP 作用域不含切片暂存或确认端点。切片 worker 是受信任的本机进程。摘要与作业注释用于防止过期输出和错误混包，部署仍须保护本机二进制、预设目录、工作目录和数据库。该注释不提供对抗本机操作者的认证。

API 可配置一个本地活动作业。成功归档以及失败诊断分别以单个事务落库。重启后的查询直接读库。进程崩溃时遗留的作业不可发布，启用切片的下一次启动将其标记为失败。M4 用 M3 的明确确认记录作为独立入队操作的输入。

## M4 本机待打印队列

```mermaid
flowchart LR
    Viewer["切片详情"] -->|"GET 已查看作业"| Approval["切片确认与回执摘要"]
    Approval -->|"已确认"| Lookup["按游标核对队列记录"]
    Panel["本机队列"] -->|"共享当前页"| Lookup
    Lookup -->|"精确匹配"| Status["待打印、已取消或归档异常"]
    Lookup -->|"查完所有页且无记录"| Offer["允许用户显式入队"]
    Lookup -->|"读取失败或绑定不一致"| Retry["提示重试，禁止入队"]
```

队列跨会话共享。切片详情只接受与当前会话、预览、审批、切片、确认和归档摘要对应的记录。切换会话、查看器或分页以及主动刷新时，浏览器更新请求标识，旧响应不能更新当前显示。查询和队列复核不发送查看反馈。

队列与切片归档共用 API 的 SQLite。API 接收切片 ID、确认 ID 和凭证摘要，重算实际参与切片的 CAD manifest/STL、作业凭证和完整归档文件摘要。一次写事务冻结确认外键、会话和模型身份、预览和审批、实际配置摘要及文件清单。确认 ID 的唯一约束让并发重试收敛到同一队列项。队列行只保存引用和审计元数据，下载的字节直接来自原作业归档。

单项查询、分页列表和队列下载各自在一致的 SQLite 读视图里重新校验。待打印条目的归档或来源不匹配时，HTTP 查询显示 `blocked` 和错误，下载拒绝。取消时间独立于归档可用性，已取消条目仍可审计，完整的归档仍可下载。受管 Agent 的 socket 作用域不含队列路由。队列没有后台消费者或外部设备接口。 [M4 复现](m4-queue-validation.md)

Web 按工作区与队列项 ID 保存独立复核标签，冻结序号和完整绑定。`queueReview.ts` 通过只读请求核对队列单项、审批来源、源码、切片和确认，浏览器对原清单、配置、回执和指定盘文件验摘要。打开来源模型时原 GLB 也须通过校验。标签使用原工作区的查看状态，当前候选或其他会话不改变它的归档引用。这里只读已有数据，无需 Worker 或切片器。

## 本地正式发布

工作台在已确认切片的结果面板提交 SemVer 和选定身份。API 使用同一 SQLite 写事务核对会话、CAD 预览、确认、3MF 及原始源码，并从选定预览的 Git 对象验证同一批源文件。事务提交正式记录及其源 commit。SemVer 唯一约束使并发重试保留原正式记录。升级前已经存在的发布保留原空值及下载能力。

发布历史由本机 API 跨会话读取，下载重校验绑定后读取原切片的 3MF BLOB。发布表不复制文件，使用同一原始归档。发布路由不挂到受管 Agent 的 socket，与入队路由各自接收明确的用户请求。 [发布契约](api-contract.md#本地正式发布)

### 工作台样件回放

显式启用 loopback 回放时，公开 B 样件的普通孔深命令交给同一个受管 Rust Agent。Agent 依次调用归档读取、原生引用解析和 CAD 构建，API 的 CAD worker 从同一冻结候选计算精确剖面。进展和可恢复步骤复用单一 API 检查点，候选 UUID 由归档事务写入。回放脚本没有外部模型依赖，现有快速纠偏仍由监督器按已提交的最新修订协调。

回放文字取自已发送消息及其冻结 B 孔壁附件。API 绑定本次尝试的修订及前一次追问的最小来源；受管 Agent 从可替换的离线决策入口得到类型化的深度或追问。深度沿原检查点进入真实构建，追问通过 API 原子记录并释放本次尝试。已有显式数值命令仍可使用。

```mermaid
flowchart LR
    M["本会话已发送的文字与孔壁附件"] --> A["API 冻结输入并提交 201 接收事件"]
    A --> D["受管 Agent · 离线类型化决策"]
    D -->|"深度"| C["检查点 → 读取 → 解析 → CAD 构建"]
    C --> P["API 归档候选以及同版精确剖面"]
    D -->|"追问"| Q["API 同事务保存追问、检查点与结束"]
    Q -->|"同一目标的新消息"| M
    C -. "运行中纠偏 · 新修订" .-> A
```

[Agent 决策与工具](agent-runtime.md)列出决策输入、工具调用和权限。

### 版本化源码

```mermaid
flowchart LR
    FC["空白会话明确导入 FCStd"] --> Pin["API 绑定消息、文件版本和摘要"]
    Pin --> Cache["已有隔离 CAD runner · 仅读取文档目录和实体缓存"]
    Cache --> Frozen["API 核对原件、具名几何和网格 · 归档只读基线"]
    Frozen -->|已核实全部为独立长方体 · 单条同版标注| Dim["模型仅见所选件和尺寸"]
    Dim -->|单一数值变更| Copy["隔离 FreeCAD 按已验证属性生成副本并重算"]
    Copy -->|核对父件摘要及全体参数| FrozenChild["版本化 FCStd 副本 · 无源码"]
    Blank["空项目纯文字"] --> Root["模型追问或提交单个 model.py"]
    Root -->|ask| Ask["API 保存问题与消息绑定，释放执行资源"]
    Dim -->|ask| Ask
    Ask -->|原导入件与选择| Dim
    Read -->|ask| Ask
    Ask -->|同一配置与连续修订，空目标| Root
    Ask -->|同一配置和原基准，恢复选区与回执| Read
    Ask -->|过期或换版| Halt["保留草稿，回到原版或另发要求"]
    Root -->|冻结首件源码| Writer["受管 Agent 在独立目录写入文件"]
    Writer -->|受限 socket| V
    U["用户选择历史预览并给出增量补丁"] --> A["API 冻结基准、commit 和输入修订"]
    A -->|已有直接补丁| G["受管 Agent · 只读取指定文件，在尝试目录打补丁"]
    Redo["纠正指定子版 · 显示原父版与标注"] -->|同会话回查原消息及差异| A
    A -->|授权对话 · 核实同版标注| Read["模型看到编号、修订和局部几何摘要"]
    Read -->|按需读取选区详情或源码片段| Read
    Read -->|模型选择两个勾选的面或边| Gap["复用 CAD 复核进程 · 求最近点对"]
    Gap -->|回传原版标注编号、最近点与距离| Read
    Gap -->|请求用尽或计算失败| End
    Read -->|两件可查且模型请求干涉检查| Common["CAD 复核进程 · 归档 BREP 求交与最小间隙"]
    Common -->|保存原版实测回执 · 有剩余请求| Read
    Common -->|仅展示实测回执或明确失败| End
    Read -->|窗口内唯一匹配 · 冻结补丁和目标工件| G
    Read -->|直接回复或校验失败| End["不构建，保留原版"]
    G -->|"受限 socket · 本轮变更"| V["API 复核冻结源码或补丁"]
    V -->|"早期修订围栏 · 登记本次 build"| Scope["API · 按尝试持有 CAD 运行 scope"]
    Scope -->|"stdin · 完整可运行源码"| C["独立 rootless CAD runner · 无挂载、无网络"]
    C -->|FreeCAD| N["系统 Python 写入 FCStd · 新进程重开并导出 BREP"]
    N -->|模型生成的首件报错且容器已移除| Fix["API 从检查点读取出错行 · 原模型最多修正一次"]
    Fix -->|仍为原配置和输入修订 · 更新同一检查点| Scope
    N -->|单件| M["同一 BREP 导出网格、索引及 STEP"]
    N -->|多件工程| Parts["逐件核对重开实体 · 按声明顺序组成 BREP compound"]
    Parts -->|每个面和边归属唯一的 FreeCAD Name| M
    C -->|CadQuery| M
    M -->|"stdout · CAD 与预览资产"| P["API 核对源码和资产，归档候选及 Git commit"]
```

导入已有 FCStd 时，API 在受管会话的同一个 CAD 取消和清理范围内投递不可变字节。运行器不恢复 FreeCAD 文档，不展开用户路径，只在内存读取 Document.xml 和已保存的最终形状，用 OCCT 读取实体并复用网格与索引导出。导入不调用模型或源码 Agent。归档写入前再次检查会话修订，比较提交原件与返回字节。只读版本不创建源码 Git 提交。唯一允许的派生操作要求服务端确认导入文件全为受支持的独立长方体。API 绑定勾选标注、父版、工件名及文件摘要。隔离运行器再次从父档核对缓存实体和原生字段，只把内置对象名、显示名、尺寸、位置及单个数值改动交给 FreeCAD。上传文档始终不交给 FreeCAD 打开。归档前复核新文件中的几何、位置和全体参数。

同一多件版本共用一个会话修订、一份源码和一个 FCStd。重开的每个最终特征与对应 BREP 实体做双向差集核对。预览导出器再按顺序核对体积和质心。API 对照清单 `native.parts` 与几何索引 `parts` 的顺序和名称，核对每件的长度属性，沿用已有 GLB 节点与几何引用校验。预览显隐只改变当前视图。

续改多件工程时，API 在提案、构建和归档时从已冻结的消息标注和该父版几何索引解析工件 ID。构建器按父版声明次序读取 BREP 实体，要求新版工件 ID 和次序一致。对每个未选工件检查 BREP 位置矩阵和世界坐标下的双向实体差集。只对选中工件生成材料变化，API 核对差异清单、区域 GLB 的工件 ID 及父子身份。此检查约束实体和位置，不校验其他工件源码逐字不变或装配间隙。

受管对话共享 `provider/source/dialogue.rs`。API 保存提问及其原消息，用户补答会创建一次新的执行尝试，沿用原任务的上下文。恢复依据为明确提问 ID、会话、配置代次、连续输入修订和冻结目标。可向模型续传的问题链和工具观察只在原配置的内存中暂存。会话里的原文及已登记的测量事件仍然保留。源码窗口只记位置，恢复时从同一份核验过的 Git 树重新读取。服务重启、清空或替换配置后不会自动将旧上下文投给另一配置。

受管对话根据发送时已勾选的标注顺序编号。精确求交只接受该版选区中的不同工件。API 核对内核回执和输入修订后先写入测量事件，再将修订号、两件名称、交集体积、最小间隙和是否重叠交回模型。后续模型调用失败不丢失这条实测证据。宿主在该版索引内核实所属零件、面或边。新建原生索引记录平面法向、直边切向及圆边或圆柱面的解析几何，旧索引缺项留空。已核实的 `native_bore` 可提供长度线索，不决定能否修改或如何修改。多件引用用一次性编号指明唯一写入目标，构建与归档再次从原消息解析。同一件内部的影响由用户通过父子差异审阅。

现有固定样件回放仍运行可信的镜像内生产代码。CAD runner 独立于有尝试 socket 的协调 Agent。API 通过 stdin 交给 runner 输入，通过有上限的 stdout 接收结果并复用完整快照校验。源码容器没有工作区、API、Git 或 Docker 挂载。 [工具契约](agent-tools.md)

独立 runner 的存活期由 API 的每尝试 CAD scope 管理，不能仅依赖协调 Agent 或请求 future 存活。构建在创建容器前核对当前修订并登记；scope 关闭后不再接收 build，已登记任务收到取消。正在执行的 Docker create 必须得到可确认结果，不能因取消而直接丢弃其 future；随后停止并确认移除对应容器。监督器等待该 scope 的所有构建结束、清理结果确定，才允许启动接替协调 Agent。清理无法确认时保留阻塞占位并使受管目标失败，不继续启动同会话的替代工作。其他会话有独立的 scope。API 正常关停也等待同一清理屏障；失败会明确记录需重启清理，API 退出不等于所有容器已移除。此进程内屏障不扩展为 API 强杀后的自动任务恢复；重启只执行上面的有限结算。

同一结构可处理一条文本输入。API 冻结原文和基准，源码 Agent 的决策函数逐轮读取上次工具结果，再选择下一条读取、补丁、CAD 构建或追问。工具观察的摘要通过尝试事件公开。本地离线策略与工具执行分离。读出的片段只回传决策。补丁成功后，API 核验并将改动文件快照、补丁摘要、选定源码 commit 和决策位置写入现有检查点，与回执原子提交。

```mermaid
flowchart LR
    A["会话 A 的隔离 Agent 和临时工作目录"] -->|"提交精确补丁"| C["API · 检查点与回执"]
    C -->|"旧 Agent 退出或被替换"| Stop["关闭旧尝试 CAD scope · 取消构建并等待清理"]
    Stop -->|"旧协调 Agent 与独立 CAD 都确认清理"| R["启动会话 A 的接替 Agent · 读取新尝试与修订"]
    Stop -->|"清理结果不确定"| Blocked["该会话阻塞 · 不启动接替者"]
    R -->|"从快照重建新目录 · 从已接受步骤继续"| P["同一 CAD runner 和候选归档"]
    B["会话 B 的监督任务"] --> Q["自己的进程、目录和候选"]
```

旧尝试退出、被替换或停止时先失去写入资格；接替记录可以先创建，但新进程必须等清理屏障通过。接替者读取基准和 API 检查点。旧 Agent 目录可以损坏或丢失。检查点保存被编辑的文件，未改动文件继续取冻结基准。旧修订的上传受原围栏拒绝。

检查点恢复与进程清理是不同保证：前者保留已接受的补丁，后者防止新旧独立 CAD 重叠运行。接替必须等待旧 CAD 清理确认；正常关停、纠偏和清理失败也必须遵守相同屏障，不能从一种场景推定其他场景已得到验证。

### 单 Worker 本地首件

空白会话选择 `rect-pocket-create-v1` 时，API 复用矩形盲槽尺寸解析，按百分之一毫米冻结居中位置和尺寸。Worker 领取 `initial_rect_pocket` 后，`cad-agent` 调用已安装的 `RectPocketTools.create`，只把数值交给 FreeCAD。归档要核对尝试 ID、FCStd 摘要、原生复读、体积、中心剖面和唯一槽底。消息上的预览与工程下载共用同一归档 ID。此流程不接收上传的工程或程序。v23 在同一事务内扩展任务表，迁移预约和参数确认的外键。

### 单 Worker 选版加深盲槽

普通对话复用现有选版改参尝试和 `initial_rect_pocket` 队列。仅已有 Worker 完成的可信归档可提供父版。检查点 `rect-pocket-edit-v1` 固定源提交、父版 CAD 身份和文件摘要、根版尺寸、原深度及目标值。Worker 从指定预览取出 FCStd 和 BREP，核对两份摘要，在隔离目录修改原生 Pocket.Length 并计算实体差异。API 校验直接父版、体积、槽底和去料包围盒，归档子版与同父源码提交。历史版与正式审批保持原样。

### 单 Worker 方垫片

默认单 Worker 的本地首件使用 Rust 校验空白项目、会话修订和尺寸。工作台在普通消息上显式选择 `square-washer-v1`。缺项时 API 将已知尺寸、问题、项目和消息摘要保存在本地检查点。补答只读取匹配的当前检查点。尺寸齐全后，消息、计划和 `initial_square_washer` 任务在同一事务提交，复用现有 Worker 的固定源码和归档校验。此分支不访问模型服务。

schema 21 沿用原任务表和单领取者约束，扩展任务类型为可接收 `initial_square_washer`。迁移保留顺序、归属、状态及 STEP 暂存字段。显式启用时 API 在普通消息事务内调用受信任的本地决策程序，复用首件观察、尺寸校验与检查点。决策期间持有写锁，最长等待 15 秒，仅适用于短时离线程序。Worker 从固定安装目录运行真实 CAD，独立空工作目录只存临时产物。API 对照已领取任务、首件计划和固定源码验证归档。

单 Worker 启用[Responses 模型设置](../deploy/provider.md)后，空白会话的普通发送携带冻结的 `source_context`，前端不先按工件名称分类。缺少上下文时仅保存消息。API 先提交消息和尝试，再在事务外通过隔离的 Python 子进程发出一次 HTTPS 请求。仅声明 `create_square_washer` 和 `create_pocket_plate`，禁止并行调用。助手文本只显示为回复。单个已完成的函数调用经 Rust 校验输入修订、配置、数值和几何约束后，按原有队列冻结方垫片或盲槽板计划。Worker 不接收模型生成的代码、文件路径或密钥。

API 只在当前模型配置的内存中保存最近 64 个会话各自最后一次已提交的首件或单参数追问。补答前复核同会话的目标、尝试、消息、原文及相邻输入修订，首件只转交已选工具、已知值和待填项，单参数编辑保留必要的文字上下文。重存或清除配置以及进程重启都会使绑定失效。发出请求的子进程持有原配置，API 在接受结果的事务中再次核对配置版本，过期结果不产生 CAD 任务。见[补答状态](state-machines.md#单-worker-的首件交接)。

schema 22 的 `washer_hole` 复用普通消息和参数修改边界。单 Worker 支持明确选定的同会话历史方垫片。API 从已核验的 Git 树读取三份固定源码和声明，核对完整源码清单、模型 UID、与孔数一致的圆柱孔壁和父 BREP。若勾选标注，仅接受所选版本的唯一孔壁。消息无需携带源码、可执行程序或工作目录。即使工作台附上在线参数追问，API 核验追问和原版后仍优先在本地处理明确、带单位的独立改径命令。裸数值仍绑定原追问。在线单参数决策只发送纯文本、可用参数声明和绑定的追问上下文。API 在收发两侧核对原选择，模型不能指定目标版本、源码补丁或路径。仅原离线标注程序仍要求当前版。

```mermaid
flowchart LR
    Chat["普通消息 · 明确预览、commit、会话修订"] --> Verify["API 核验冻结版本、源码和孔壁"]
    Verify -->|本地命令需要补充| Ask["追问并结束尝试 · 无 CAD 任务"]
    Verify -->|本地改径或本地改边长| Patch["声明绑定 dimensions.py · 精确替换一行"]
    Verify -->|在线纯文本 · 先存消息和尝试| Decide["事务外请求模型 · 回包复核修订、配置和声明"]
    Decide -->|v2 新增通孔，核对孔位及所选源码| Drill["API 生成 model.py 片段替换"]
    Drill -->|冻结补丁与任务| Queued
    Decide -->|有效追问| Ask
    Decide -->|数值合法但原文有歧义| Plan["API 冻结建议与待答检查点 · 无 CAD 任务"]
    Plan -->|用户点击该建议| Check["核对原配置、待答修订、归档、声明与项目占用"]
    Check -->|同一事务写入唯一确认回执| Patch
    Decide -->|核对消息中的参数、操作和单位，按冻结值求目标| Patch
    Draft["独立参数草稿 · 无需模型"] -->|核验同一归档与声明| Patch
    Patch -->|目标与任务原子写入| Queued["washer_hole · 等待预约"]
    Queued -->|先撤回| Cancelled["原子结算 · 无 CAD"]
    Queued -->|先预约| Worker["单 Worker · 根据数值重建配方并核对完整源码"]
    Worker -->|确认执行后重建并与所选 BREP 求差| Archive["API 核对领取和修订 · 归档子预览及 Git 父子关系"]
    Archive -->|直接受理或匹配原问题的确认任务| Card["按消息、任务、修订和所选父版显示预览与源码"]
    Archive -->|手工请求与草稿跟踪的尝试匹配| Applied["只更新该草稿"]
```

单 Worker 新首件入队时，API 在冻结计划中写入 `parameter_schema: cad-source-parameters/v2`。模型只能提出尺寸。历史版本按其 Git 树中的声明恢复权限。对外的参数列表仍使用 `cad-source-parameters/v1`，每次读取时按同版的孔径和边长计算有效范围。浏览器核对会话、模型和任务后，以工作台归档 ID 生成源码清单链接，只为该版快照中路径匹配的固定文件提供下载。修改消息和原消息各用自己的归档。

启动事务在 v22 库上加建两个只追加的表，不改旧行或 `user_version`。每个追问最多一条 `parameter_proposals`，记录已校验的参数、操作、原值、目标值、来源与显示文字。确认时先取得 SQLite 即时写锁，再核对内存待答绑定，锁定原配置直至提交。API 复用手调参数的建模准入，新增尝试和 `washer_hole` 任务，`parameter_confirmations` 把建议、确认 UUID 和该任务一一关联。回执写入失败时事务整体回滚。重放同一确认只读原回执。确认与重放都不请求模型，不写入审批或切片记录。[确认接口](api-contract.md#确认单参数建议)

补丁沿用声明参数的 `SourceGoal`、唯一片段替换和 `ParameterDiffBase`。Worker 只对内置方垫片源码应用补丁，结果必须等于新尺寸的固定配方。原始 BREP 与重建实体按同一坐标求差，归档沿用参数 Diff 校验。
