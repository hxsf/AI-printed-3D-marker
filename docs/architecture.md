# API / Agent 架构

正式建模共用一套[受管对话循环](agent-runtime.md)。浏览器把原文、选定版本与标注提交到 `POST /v1/sessions/{id}/messages`。模型决定答复、追问、读取、测量或提交源码。API 负责授权、核验和归档。

## 共享 Web 和 API 的项目 Worker

```mermaid
flowchart LR
    Web["共享 Web · 各项目和会话"] --> API["共享 API · project_sessions 定位项目"]
    API --> DB["SQLite 与 Git · 会话、检查点和归档"]
    API -->|失败补答用当前修订显式恢复| Q["SQLite · 原追问与在途回答"]
    API <-->|私有 Unix socket| M["受信 manager · 连接 rootless Docker"]
    Web -. 只读运行状态 .-> API
    API -. 仅尝试连接 · 不发送命令 .-> M
    M <-->|按需创建 · 每次独立 exec| A["项目 A 容器 · plan 或 stage"]
    M <-->|独立容器和网络| B["项目 B 容器"]
    A <-->|plan 逐次获得 permit 后调用| L["HTTPS Responses"]
    M <-->|build · 每次新建| CAD["离线 CAD runner · 执行用户源码"]
    API -->|按尝试覆盖| Last["本轮最近有效快照 · 已验证输入与测量"]
    Last -->|终结时核对修订与授权| DB
```

Compose 在 `--single-worker` 上显式启用 `--project-manager-socket`。API 按尝试和会话查询 `project_sessions`，独立会话以自身 ID 隔离。浏览器不能指定容器。每个项目按需保留一个容器，同项目各会话复用容器，各轮独立启动进程。源码、对话记忆和标注按本次会话与冻结版本提供，不跨项目共享。空闲约 10 分钟后回收容器及专属网络，历史仍由 API 保存。

[运行状态](api-contract.md#运行状态)按已挂载的入口区分项目栈、宿主机受管服务和复核服务。API 只在项目模式下尝试连接 manager 的私有套接字，随即关闭。能连接不保证 Docker、任务调度或模型可用。切片套接字连接会触发预约，状态查询只读取切片配置。

项目约定由 API 存在 SQLite 的 `project_model_context`。工作台通用偏好保存在单独的 `modeling_preferences`，只有明确启用的项目才会取用。模型收不到其他项目的约定和未启用的偏好。管理界面解锁后可查看和清除设置，正文不写入消息回执。

项目模式在 [`ProjectRuntime::scope`](../src/project_runtime.rs) 绑定项目与尝试。上层通过该作用域选择 `plan`、`stage`、`query` 或 `build`，由 `ProjectIsolation` 提供数据流。启动清理 `reset` 和单次尝试收尾 `settle` 单独等待确认。当前唯一实现 [`DockerBroker`](../src/project_runtime/docker.rs) 封装 Unix socket 握手和调度协议。

`deploy/project-manager.py` 仅接受固定操作。项目模式下只有 manager 连接 rootless Docker，API 与项目容器都不挂载 Docker socket。项目容器不挂载数据库、归档、宿主工作区或调度 socket。`plan` 可访问模型服务，`stage` 只在临时目录整理源码。用户源码仅在单独的无网络、无宿主挂载 runner 中执行。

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
    Agent -->|"本次尝试的 build-source"| API
    Docker --> Runner["受管源码 · 无挂载的隔离 CAD runner"]
    API -.-> Bambu["可选切片器 · Bambu Studio CLI 与发行版预设"]
```

[`deploy/workbench managed`](single-host-deployment.md#受管建模) 在宿主机以前台进程运行 API，使用当前用户的本机 rootless Docker 端点，不启动切片器。`deploy/workbench run` 启用同一受管建模路径和本机切片器。源码协调 Agent 和隔离 CAD runner 默认共用一个镜像，分属两个容器。两者都不挂载 Docker socket。

数据目录中的会话清单只暴露项目名称及已列出的会话入口。SQLite、Agent 工作目录和临时切片目录不由静态路由提供。启动前检查 Agent 容器内的实际挂载身份及其读写权限。只读 CAD 查询仍由 API 调用宿主机 Python。 [启动与恢复](single-host-deployment.md)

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
    I["显式导入 STEP"] --> T
    T -->|空闲且导入获准| D["按导入回执建立只读会话并冻结资产"]
    D --> M
    T -->|空闲且为运行请求| A["会话的尝试目录与输入修订"]
    T -->|忙| R["409 和活动会话 ID"]
```

[项目与会话 API](project-sessions.md)将目录归属与模型写权限分开。单个 API 以已有运行、未结算 Worker、受管停止回执及监督进程持有的会话为准。目录读取不启动任务，也不切换全局指针。会话文件按会话与文件 UUID 暂存，写消息时原子绑定文件版本与摘要。仅上传不触发执行。

## 可选的单 Worker 模式

仅启用 `--single-worker` 的 [Compose](compose-deployment.md) 提供 STEP 导入、归档复核和可选切片。API 独占数据库和归档，Worker 独占其工作卷，串行执行受控转换和切片。API 不向容器提供宿主 Docker socket。首次启动不预装模型，不提供模型配置、建模调度或任务看板。原有资产按原身份只读保留。

## 所有权与边界

API 用预览绑定的模型回执区分执行结束与模型复核结果。历史页和实时增量均按尝试、修订与预览关联取回同一状态，浏览器无需从流式文字或最后一条事件猜测模型结论。

- **API** 是持久状态的唯一写入方。它接收完整快照，从清单、源码包和索引派生参数、`source_python` 和几何引用；不再接受这些字段与模型分别写入。资产字节、原始 CAD 身份、API 预览关联、当前指针及事件在同一事务提交。下载只读数据库中的归档字节。
- **CAD producer** 负责正确生成并冻结同一构建的 manifest、模型、索引、源代码与派生证据。当前 API 假设 producer 可信，检查清单一致性与受支持的文件结构；不会证明 producer 身份、重新执行源代码或核验 CAD 几何语义。
- **Agent** 在项目模式下由 `plan` 执行工具循环，由 `stage` 准备 API 冻结的源码。单机 managed 在 API 内运行相同循环，独立 `cad-agent` 经本次尝试的私有 socket 请求构建。
- **执行目录** 由 API 按会话与尝试分配。项目容器不使用此目录，`stage` 在自己的 `/tmp` 临时目录中操作。请求传入原始文件字节和包内相对名称，不接受宿主机文件路径。目录内容是可变暂存；接受后重写暂存模型、索引或源码不会改变已归档结果。
- **CAD 查询** 由 API 从 SQLite 读取指定预览的归档清单和模型资产，单独暂存后调用仓库内 `cad_samples.review`。进程只接收 API 暂存的输入和本次查询参数，归档中的 Python 源不执行。查询结束后清理暂存文件，结果随 HTTP 返回。查询计算期间不持有 SQLite 锁，结果不写入候选或事件。3D 测量复用同一进程完成已选 CAD 几何的吸附和解析圆读数。剖面测量可直接消费当次截线的端点、解析类型与半径。运行环境仍为可信本机进程。 面边最短距离由 OCCT 在两个裁剪后的几何元素上求解，API 按原顺序核对两条引用、最近点坐标与长度。
- **普通剖面** 由 API 按需启动一个只读 Python 子进程，复用已加载的 CadQuery 和 OCP。每次仍走同一 CLI 解析、快照校验、BREP 读入和输出核验。相交可能改变内存形体的顶点容差，跨请求复用形体会使相同剖面的摘要依赖操作顺序。进程间只用私有管道传递 API 构造的参数与单次回执，不开放新端口，不连接建模队列。并发、超时和回收见[只读剖面进程](state-machines.md#只读剖面进程)。
- **浏览器** 从某个 API 预览读取 GLB/STL 和索引。面/边标注显式绑定预览 UUID 与 `part_id/element_id`；`resolve` 从同一快照取出完整 CAD reference 和索引定位信息。无需外部 sidecar，也不猜测跨版本面/边映射。工作台用 Three.js + WebGL 2 显示模型并拾取原版几何。 零件树与只读导航器都读取正在聚焦的 Viewer，显隐与独看是该 Viewer 的显示状态。分屏标签先完成自身点击再激活对应 Viewer，父窗格不能在手势中抢先激活旧标签并滚动目标；活动标签的键盘焦点仍同步当前分组。[Viewer 状态边界](state-machines.md)。拾取只接受可见零件中的原生几何，精确剖面与审批仍读取完整归档。停靠、工具栏、主题、分屏和通用查看器不持有会话或附件数据。审查模块管理会话草稿，草稿与历史共用附件标签及定位动作，历史剖面复用剖面查看器的只读模式。
- **对话提交** 由 API 按会话和提交 UUID 幂等落库。API 核对原预览归属，读取已有标注或调用相同 CAD worker 验证边环和截线。大附件在任务内按摘要定位，工具按冻结消息核验原文，笔迹只作为屏幕方位。计算期间不持有 SQLite 事务。通过验证后原子写入文字和附件，回执仅在提交成功后返回。剖面历史保存验证过的截线显示数据、原切面修订、显示基与观察状态。圈选、画笔、文字及箭头在同一消息记录中冻结原画幅、归一化点列和模型相机或精确剖面，回放使用这些记录。模型笔迹也会冻结捕获时的零件显隐。文字和箭头的可选吸附引用按原模型索引或原截线校验。[对话提交契约](api-contract.md#对话消息与附件)
- **单机 Docker 与工具** 仅在宿主机直接运行的 managed 模式下，API 连接本机 rootless Docker。每个活动尝试只有自己的可写 hostpath、只读镜像、独立 PID 命名空间和本地临时目录。Agent 通过尝试专属的 Unix socket 下载冻结输入，API 为它限制可读的基准和可写的尝试。Docker socket、SQLite 和其他会话目录在容器之外。

## 版本化源码

```mermaid
flowchart LR
    FC["无模型的空闲会话明确导入 FCStd"] --> Pin["API 绑定消息、文件版本和摘要"]
    Pin --> Cache["已有隔离 CAD runner · 仅读取文档目录和实体缓存"]
    Cache --> Frozen["API 核对原件、具名几何和网格 · 归档只读基线"]
    Frozen -->|受管对话 · 同版标注 · 无源码权限| Read
    Read -->|导入件均为独立长方体且只选中一件| Dim["仅该件可改尺寸"]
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
    SourceStart["同项目明确选择受管源码归档"] -->|新会话只登记来源| SourcePin["预览、Git 提交、清单与源码摘要"]
    SourcePin -->|用户确认构建，事务内复核| Upload
    Upload["无模型的空闲会话明确导入 .py · 固定入口 model.py"] -->|冻结原始源码| Writer
    Root -->|冻结首件源码| Writer["协调器在独立目录准备首件源码"]
    Writer -->|返回准备好的源码| V
    U["用户选择归档父版和标注"] --> A["API 冻结基准、commit 和输入修订"]
    A -->|手调已声明参数 · 核验工作台口令| G["协调器 · 只对选定文件应用冻结补丁"]
    Redo["纠正指定子版 · 显示原父版与标注"] -->|同会话回查原消息及差异| A
    A -->|同一配置、会话与选版| Prev["仅引用相邻的已完成问答或用户选定的上一轮结果"]
    Prev -->|只帮助理解 · 不提供写入许可| Read
    A -->|授权对话 · 核实同版标注| Read["模型看到编号、修订和局部几何摘要"]
    Read -->|按需读选区、源码或修正补丁| Read
    Read -->|模型选择两个勾选的面或边| Gap["复用 CAD 复核进程 · 求最近点对"]
    Gap -->|回传原版标注编号、最近点与距离| Read
    Gap -->|查询不可用 · 返回工具错误| Read
    Read -->|两件可查且模型请求干涉检查| Common["CAD 复核进程 · 归档 BREP 求交与最小间隙"]
    Common -->|保存原版实测回执| Read
    Common -->|查询不可用 · 返回工具错误| Read
    Read -->|同一底稿上各处唯一且不重叠 · 冻结整组和工件| G
    Read -->|ask| Wait["SQLite · 待答问题、已核实回执和窗口位置"]
    Wait -->|同版补答 · 重启后先重授权| A
    Read -->|直接回复或校验失败| End["不构建，保留原版"]
    G -->|"仅本轮变更"| V["API 复核冻结源码或补丁"]
    V -->|"早期修订围栏 · 登记本次 build"| Scope["API · 按尝试持有 CAD 运行 scope"]
    Scope -->|"stdin · 完整可运行源码"| C["独立 rootless CAD runner · 无挂载、无网络"]
    C -->|FreeCAD| N["系统 Python 写入 FCStd · 新进程重开并导出 BREP"]
    N -->|可识别的程序或几何错误 · 容器已移除| Fix["错误类别与定位 · 原模型按需读失败草稿"]
    Fix -->|有效稿保持不动 · 核对修订与修改范围| Scope
    Fix -->|ask · 绑定保留稿或原目标| Wait
    Fix -->|说明原因| Keep["有有效稿则明确保留，无稿则只给答复"]
    N -->|单件| M["同一 BREP 导出网格、索引及 STEP"]
    N -->|多件工程| Parts["逐件核对重开实体 · 按声明顺序组成 BREP compound"]
    Parts -->|每个面和边归属唯一的 FreeCAD Name| M
    C -->|CadQuery| M
    M -->|"stdout · CAD 与预览资产"| P["API 核对源码和资产，归档候选及 Git commit"]
```

导入已有 FCStd 时，API 在受管会话的同一个 CAD 取消和清理范围内投递不可变字节。运行器不恢复 FreeCAD 文档，不展开用户路径，只在内存读取 Document.xml 和已保存的最终形状，用 OCCT 读取实体并复用网格与索引导出。导入不调用模型或源码 Agent。之后的受管对话可按标注查询该版归档几何和两件干涉，检查本身不写入修订。归档写入前再次检查会话修订，比较提交原件与返回字节。只读版本不创建源码 Git 提交。唯一允许的派生操作要求服务端确认导入文件全为受支持的独立长方体。API 绑定勾选标注、父版、工件名及文件摘要。隔离运行器再次从父档核对缓存实体和原生字段，只把内置对象名、显示名、尺寸、位置及单个数值改动交给 FreeCAD。上传文档始终不交给 FreeCAD 打开。归档前复核新文件中的几何、位置和全体参数。

同一多件版本共用一个会话修订、一份源码和一个 FCStd。重开的每个最终特征与对应 BREP 实体做双向差集核对。预览导出器再按顺序核对体积和质心。API 对照清单 `native.parts` 与几何索引 `parts` 的顺序和名称，核对每件的长度属性，沿用已有 GLB 节点与几何引用校验。预览显隐只改变当前视图。

续改多件工程时，API 在提案、构建和归档时从已冻结的消息标注和该父版几何索引解析工件 ID。构建器按父版声明次序读取 BREP 实体，要求新版工件 ID 和次序一致。对每个未选工件检查 BREP 位置矩阵和世界坐标下的双向实体差集。只对选中工件生成材料变化，API 核对差异清单、区域 GLB 的工件 ID 及父子身份。此检查约束实体和位置，不校验其他工件源码逐字不变或装配间隙。

受管对话共享 `provider/source/dialogue.rs`。API 保存提问及其原消息，用户补答会创建一次新的执行尝试，沿用原任务的上下文。恢复依据为明确提问 ID、会话、配置代次、当前输入修订和冻结目标。补答失败且头版本未变时，原追问与失败补答的关联允许显式恢复，修订号保持递增。SQLite 每个会话仅保留一个待答问题及必需的工具观察。API 重启后首次配置须匹配原服务地址与模型的摘要，并由用户对该问题重新授权。会话里的原文及已登记的测量事件仍然保留。源码窗口只记位置，恢复时从同一份核验过的 Git 树重新读取。服务重启、清空或替换配置后不会自动将旧上下文投给另一配置。

受管对话根据发送时已勾选的标注顺序编号。精确求交只接受该版选区中的不同工件。API 核对内核回执和输入修订后先写入测量事件，再将修订号、两件名称、交集体积、最小间隙和是否重叠交回模型。后续模型调用失败不丢失这条实测证据。宿主在该版索引内核实所属零件、面或边。新建原生索引记录平面法向、直边切向及圆边或圆柱面的解析几何，旧索引缺项留空。已核实的 `native_bore` 可提供长度线索，不决定能否修改或如何修改。多件引用用一次性编号指明唯一写入目标，构建与归档再次从原消息解析。同一件内部的影响由用户通过父子差异审阅。

CAD runner 独立于协调 Agent。API 通过标准输入输出传递构建内容并限制结果大小，项目模式由 manager 转发。两种模式共用完整快照校验。源码容器没有工作区、API、Git 或 Docker 挂载。 [工具契约](agent-tools.md)

API 为每个尝试管理独立的 CAD scope。项目模式下 manager 在清理 runner 后才返回构建结果，API 还会按项目与尝试请求 `settle` 确认收尾。单机模式下 API 直接管理容器。构建在创建容器前核对当前修订并登记；scope 关闭后不再接收 build，已登记任务收到取消。正在执行的 Docker create 必须得到可确认结果，不能因取消而直接丢弃其 future；随后停止并确认移除对应容器。监督器等待该 scope 的所有构建结束、清理结果确定，才允许启动接替协调 Agent。清理无法确认时保留阻塞占位并使受管目标失败，不继续启动同会话的替代工作。其他会话有独立的 scope。API 正常关停也等待同一清理屏障；失败会明确记录需重启清理，API 退出不等于所有容器已移除。此进程内屏障不扩展为 API 强杀后的自动任务恢复；重启仅执行[对应模式的启动结算](#api-强杀后的有限启动结算)。

## 手调参数与候选归档

API 从所选预览的冻结源码及对应 Git 提交读取显式参数声明，不推测未声明的参数。手调写入须验证工作台口令、会话归属、当前输入修订和声明约束，通过后复用受管源码补丁及隔离构建。结果绑定原基准并形成独立子版。[手调参数契约](api-contract.md#版本化手调参数)

## 浏览器与 API 的双向多流

同源 HTTPS 协商 HTTP/2 后，浏览器保持一个会话事件下行流。发送、补答、停止和取件各用独立 HTTP 请求，同一连接上的这些请求可以并行完成。浏览器 Fetch 无法在同个请求里边上传边读取回复。这里用独立流实现双向交互，保留原有授权、幂等与版本绑定。TCP 丢包仍可能影响整条 HTTP/2 连接。

```mermaid
sequenceDiagram
    participant Web as 浏览器
    participant API as API
    participant DB as SQLite
    Web->>API: GET review-history 首屏
    API->>DB: 按执行修订批量读归档、事件和尝试
    API-->>Web: 当前状态、历史页、事件游标 N 和消息游标 M
    Note over Web,API: 同源标签只通知会话与消息 ID，按已有消息游标从 API 补读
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
    H["API · 每次核验配置代次与修订"] -->|permit| I["项目 plan 或单机模型循环"]
    I <-->|HTTPS · SSE 或单次 JSON| P[Responses]
    I -->|可见文字增量与工具名| L[API 会话内存快照]
    I -->|完整结果| V[API 版本与参数校验]
    V -->|正式回复和工具回执| D[SQLite 事件日志]
    V -->|受控操作| C[CAD 执行器]
    C -->|受管源码草稿 · 核验源码、实体及父版差异| R[本轮构建回执]
    R -->|交回同一对话继续决策| H
    R -->|模型回复、追问或复核中断 · 只归档最终预览| D
    L --> S[会话订阅]
    D --> S
    S --> W[浏览器对话区]
```

授权设置暂存在 API 内存。每次模型请求前，API 校验尝试、修订、目标及配置代次。`plan` 获准后经私有管道取得本次 URL、模型名与 Key，在项目容器内启动 Responses 传输进程。草稿和工具名流回 API，凭据不进入 `stage`、CAD runner 或事件。每个会话只保留一份活动快照，慢连接跳到最近前缀。切换设置或取消尝试后，旧任务不能替换新任务的草稿。只有持久事件使用回放游标。对话区独立订阅，文字增量不驱动三维场景重建。

### 原事件中的阶段观察

API 准入和服务端 CAD 协调分别在既有 attempt 事件中记录有界观察，不新增存储表或追踪服务。普通消息准入在原事务提交前关联消息 submission，CAD 请求/runner/清理/归档由 supervisor 观察。`finished` 只说明 runner/清理已返回，`archived` 才绑定实际 preview/source commit；观察不控制成功状态或解除写入围栏，旧 attempt 收尾也不能借此写候选。计时分属不同范围，不能当作纯内核或端到端耗时。[字段与计时边界](api-contract.md#原事件内的操作阶段观察)

反馈在捕获时将所选 attempt/revision/cutoff 的有界 trace 投影进 `events.json`，晚导出不再查询。显式同会话 resume 链只关联根消息/API 准入，工具/CAD 保持所选 attempt；原 source message 精确绑定不变。缺失和截断明确报告，旧 coordinator/旧 capture 不补录。[冻结关联](api-contract.md#冻结所选操作的阶段关联)

## 用户主动停止受管目标

停止是应用到 API 的控制请求，按路径 sid/aid 和输入修订绑定目标，不由 Agent 工具或普通消息推断。API 持久层复用现有事件表：事务内先把当前尝试结算为 failed、会话置 idle，并保存 `attempt_finished` 与单次 `attempt_stop_requested`。不迁移数据库 schema，不清除检查点、修改已归档版本或推进输入修订。重试先查原目标的接受回执，不能把旧停止作用到同会话的新尝试。

监督器在同一准入协调下设置 stopping，阻止首件和其他受管新目标；随后复用独立 CAD scope 的关闭与清理屏障。正在执行的 Docker 启动不能被直接丢弃，排队目标也要等前驱退场。持久写入 `attempt_stop_cleanup: cleaned` 后才释放占位；启动或清理结果不确定时记录 blocked 并保留阻塞。HTTP 接受回执与资源清理结果分别可见，数据库 idle 不是资源完成凭证。旧 Agent 因主动停止失去资格后，不进入崩溃自动接替。

项目模式下，API 等待本次构建排空和 manager 的 `settle` 确认。复用中的项目容器可以保留。单机模式下，后半清理窗口有窄范围的持久恢复证据。只有 Agent 启动已经确认、私有 socket 已关闭、实际执行就是停止目标（没有排队前驱）、CAD scope 已关闭且全部构建成功 drain，监督器才在事件表写入 `attempt_stop_recovery_ready`，随后按返回的完整 CID 删除 Agent。其 `managed-stop-recovery/v1` payload 绑定原停止事件 ID、修订、规范化数据根原始路径字节的 owner 摘要、Docker daemon ID、完整 Agent CID 与 `cad_scope:"drained"`；session/attempt 由事件信封绑定。这说明资源集合已收敛为该 Agent，不是已完成删除的回执。证明阶段任何 daemon、归属或存储错误都会保留清理错误与 blocked，不按名称兜底删除后视为成功；精确 CID 清理后还须再次核对 daemon 身份。

单机 managed 启动时持有该数据根的受管锁，先执行原 owner 清扫并保留清扫前的精确容器观察；对未 cleaned 的停止，在原 current failed/session idle 围栏下验证唯一证明、同 owner/daemon 及完整 CID，拒绝额外同 attempt 容器等矛盾证据。只有该 CID 被确认移除或精确查明已不存在，才持久写原 cleaned 并释放这一会话。缺证明、旧版本停止、排队/启动不明、CAD 排空失败、daemon 改变或记录矛盾继续 blocked；空容器列表不构成证明，不自动补写缺失证据。没有新增公共恢复接口、数据库迁移或通用资源账本。

恢复只完成停止清理，不启动 Agent/CAD 或复制检查点。用户后续建模仍经既有消息/参数入口创建新尝试，从明确归档基准和本轮输入开始，不把停止前未归档补丁或追问自动带入。停止与恢复证据不加入 Agent 私有 socket 或模型工具。见[停止与清理回执](state-machines.md#用户主动停止与清理回执)。

### API 强杀后的有限启动结算

项目模式下，API 持写入锁向 manager 请求 `reset`，确认清理该 manager 在本部署创建的容器与网络后，结算中断的受管对话和参数尝试，保留原预览。STEP 领取记录独立恢复。不会重放模型请求或重新构建。

单机 managed 的监督任务不会跨 SIGKILL 保留。宿主 API 重启时，以规范化数据根路径的 SHA-256 生成精确 `io.marker.api-owner`，持有该数据目录的监督器锁后列出并 inspect 本 owner 的遗留容器。仅当容器的 session/attempt 标签与数据库当前且仍为 `running`、修订一致的尝试匹配时，才有依据把该受管尝试持久结算为 `failed`、会话置为 `idle`。同一尝试只追加一次 `attempt_finished`；原输入修订、当前尝试指针、检查点和预览指针保留。失败状态本身撤销旧写入资格，无需伪造新修订或候选。

结算先于按不可变容器 ID 的移除确认，全部本 owner 容器清理完成后才输出 `LISTENING` 并提供 HTTP 服务。已完成或过期尝试的同 owner 容器仍会清理，但不改写其数据库历史；非本 owner 容器不处理。清理失败不能继续提供服务，已经落库的失败结算也不会恢复成 `running`。启动不自动 resume、不生成新候选；保留检查点不代表 failed 尝试可以直接调用 `/resume` 恢复，后续明确新请求另行创建尝试和修订。

这不扫描并失败所有 `running` 行。没有精确容器证据的手动尝试、已接收但尚未启动的目标，或仅发现旧 A 容器而当前已切到尚无容器的 B，都不据此推断 B 的受管身份。该限制也不覆盖 Docker create 晚到、启动结算过程中再次崩溃或数据根迁移。

API 启动恢复只结算具有完整归属证据的中断尝试；结算后保留原修订和检查点，拒绝旧写入，不自动启动接替、CAD 或新候选。无法证明归属或清理完成时保持阻塞。

## 变更审查读取路径

```mermaid
flowchart LR
    Candidate["候选快照 · 基准 ID"] --> Pair["解析同会话基准"]
    Pair --> Diff["核对已归档的 CAD 差异清单"]
    Diff --> Removed["删除区域 GLB · 基准模型"]
    Diff --> Added["新增区域 GLB · 候选模型"]
    Diff --> Section["同一切面请求两份归档 BREP"]
```

变更工具窗根据当前标签解析预览对。模型高亮只作用于指定的变更标签，普通模型沿用原来的选中状态与标注。查看器共享归档坐标系。差异读取失败仍可通过普通标签检查原模型。详见 [历史 Diff 记录](m2-diff-validation.md)。

多工件比较复用冻结资产与 CAD 查询边界：生产者按声明 ID 及 BREP 已存位姿生成独立 `comparison/parts.json` 和区域资产。Web 优先核对新报告，仅将已配对的形状区域映射到既有差异条目；纯位姿或不确定配对不能成为增删料高亮，错误新报告不能回退旧结果。3D 下载报告指向的 GLB；并排剖面通过 `comparison_section` 核对同一比较/部件/方向及摘要，以真实区域截线确定共同视窗，原两栏仍显示各自整模型截线。API 对同报告的区域 BREP 求交；客户端绑定失败或等待期间不绘图。它不新增持久状态或 Agent 权限，没有新控件或分类标签，旧差异格式不变。[对应 API 契约](api-contract.md)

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
  agent-sockets/               单机 managed 每次尝试的 Unix socket
  workspaces/
    <session_id>/
      <attempt_id>/            单次暂存，仅单机 managed 挂给协调器
```

升级前成对保留原数据目录和程序。旧预览缺少可复核声明或结构时，保留已归档的原始资产，不推测或补写源码与权限。

`preview_source_commits` 记录预览与提交的不可变关联。会话的 API 模型 UID 选择 Git 裸库，producer 的模型 ID 和冻结归档继续沿用。API 在 SQLite 写事务和尝试围栏内，通过本机 Git 写对象并创建只用于保全对象的 `refs/marker/previews/<preview_id>`。随后同一 SQLite 事务登记 commit、预览、事件、当前指针和可选完成状态。Git 只接收通过验证的文本源与少量复现清单，Agent 无仓库挂载。 [历史源码 Git 记录](cad-source-git-validation.md)

### 本机反馈快照边界

显式 HTTP 动作记录与 Agent 事件分开：全当前 API store 共用 200 条/65,536 字节容量，API 按 session 验证引用并只导出所选会话。反馈动作记录按会话校验，不按项目显示名扩大范围；数据目录边界不新增项目权限。创建反馈在同一 SQLite 事务中绑定选中 event 的 attempt 与其已归档 base/result preview，再冻结允许字段的历史窗口和显式证据。源消息只取 `conversation_source_inputs.attempt_id` 的精确绑定，不沿恢复/接替链猜回溯；显式旧版证据仍属于旧 preview。原一次性 `/feedback` 可引用 running、completed、failed，但仍要求归档版本；即时捕获的可空版本规则见下。

工作台通过现有历史条目/对话预览卡的显式打开回调报告 `preview_opened`，并在已保存几何标注加入草稿、或核验引用后显式定位已有标注时报告 `annotation_selected`。目标先验证为已知绑定归档，异步定位受过期检查约束；发送 helper 固定原 preview 的 session/ID，不随之后会话切换重绑。仅发送类型和已有 ID，不收文字、原始几何或普通焦点/自动载入/轮询/刷新/未保存拾取/切片事件。

每个动作只尝试一个带超时的 POST，原操作不等待记录结果，无重试、队列或读环依赖。失败与预算拒绝不影响原操作；超时不证明服务端未写入。服务端 sequence 表示接收写入顺序，不能承诺点击顺序或完整采集。`explicit_http_record` 保留直接 HTTP 合同，也可来自上述 UI 回调，但不是可信浏览器来源证明。后端动作环和反馈总预算不变，未增加反馈 UI 或视觉；这里不声明新的浏览器实测结果。

API 不读调用方路径、URL 或进程环境，不扫描工作区；已存 payload 经解析后按允许字段投影，原始工具输出、goal、checkpoint 和未选证据不写入包。原一次性反馈的证据图片只复用已有规范化 supplement PNG，剖面只取已存结果摘要，不运行新 CAD 查询；后续用户显式图片路径见下。可见文本按已声明凭据模式过滤和限长，记录省略统计；不承诺完整秘密检测，不对图片 OCR。固定成员经本机 GNU tar/gzip 在私有临时目录打包，8 MiB 上限含 tar 开销；归档摘要和不可变字节在事务中一起提交，下载再核对摘要。没有反馈创建/导出 UI、外部上传、issue 创建、模型调用、切片或新增 Agent 权限。[对应 API 契约](api-contract.md)

### 捕获与导出分离

schema 10 加性新增不可变 `feedback_captures` 与 `feedback_capture_files`，保留 schema 9 的包与原接口。capture 在同一事务内校验显式 event/attempt 与可选 exact origin、归档 preview，再保存净化核心字节和消息/事件高水位；省略 preview 固定为 null，不采用未来候选。它仍需要已存操作，不能代替没有 event/attempt 的通用 UI 故障记录。

延后 export 只复用 capture 的历史、动作、版本及工艺字节，附上此时填写的描述与明确选择的截止位置内旧证据；不从当前会话重建上下文。输出 manifest 绑定原 capture ID、时间、摘要及核心文件描述符。不同 submission 可产生多个独立包，没有可变草稿。核心加 manifest 限 1 MiB，最终归档限 8 MiB，但保存总量尚无 quota/GC。消息/事件通过普通 API 只追加，未新增其不可变 DB trigger，不能把 ID 截止位置当作抵御直接 SQL 改写的保证。[对应 API 契约](api-contract.md)

历史切片反馈在上述 capture 内复用已有切片收包验证：显式 slice job/盘号与批准预览、源码版本绑定，成功状态下把选中盘摘要及整 job 的归档有效设置投影为 `process.json`，与其他核心文件一起冻结。slice job 不是 CAD attempt，不补造事件或消息来源；无新表、事件通道、切片器或归档存储。默认不复制二进制与配置脚本，详细合同见[对应 API 契约](api-contract.md)。

用户晚填材料阶段采用 schema 11 的加性 `feedback_images` 表，图片直接引用 capture，通过 capture 约束 session 和本机存储域。复用 supplement 的 PNG/JPEG 解码/规范化函数，不复制原 metadata 或引入通用上传服务。上传不更新 capture 或 Agent 事件；只有 export 的显式 image IDs 进入包。正文以有界、类型化 JSON 保存，图片从本机受限下载入口读回；冻结的五份核心字节保持不变，用户新增材料有单独 manifest 描述。旧捕获、旧包和缺省请求哈希保留；没有 project ID 时不把显示名称当权限边界。每草稿图片条数/字节有限，持久化字节另计入反馈预算。[材料合同](api-contract.md#晚填正文与用户显式图片)

反馈整体预算在 schema 12 中单独保存管理员上限，默认 64 MiB，同数据目录所有会话共享。六张反馈数据表及设置表按实际列字节与固定行额度计量，在原 IMMEDIATE 写事务内检查；没有异步计费、后台任务或新用户账务。新草稿/图片/包先核完整待存行，动作环原有替换/统计在事务结束前核量，拒绝会回滚全部关联写入。已有包与 capture 不回写，幂等返回先于额度检查；旧库超限保留读取，未知计量守住新写入。此前文档中总容量无上限的缺口由此补齐，仍不提供删除/GC 或整个磁盘硬配额。[合同](api-contract.md#数据目录整体反馈写入预算)

### 本地 Issue 正文草稿

Issue 草稿是已完成反馈包的只读投影，不是新草稿存储或发布通道。API 先按 session/snapshot 查找不可变包回执并限制读取长度，再核对归档摘要，以已锁定的进程内 `flate2` 和严格有界 USTAR 读取器检查本服务固定成员、文件摘要与持久 manifest，再从冻结内容生成最多 96 KiB Markdown。读取器不落地解包、不运行外部命令，不查询最新会话或环境补缺；无新表、预算写入、事件、身份认证或 Agent 权限。session 归属检查不等于作者认证。

默认输出已知事件/阶段/状态的固定标签，结构化错误与应用版本缺失时明确未记录；切片器版本仅投影已归档盘反馈内格式受限的 Bambu Studio 版本。ID、路径、摘要、预设/材料名、对话、动作、图片、日志与链接不自动输出；只有调用方逐项选中的冻结用户文字进入惰性代码围栏，并复用有限凭据模式过滤。结果只是本机 inline/下载预览，尚未批准或外发；无反馈 UI、GitHub、网络、模型、CAD 或切片调用。[输入与只读边界](api-contract.md#本地-issue-正文草稿)

## 候选预览与正式交付

预览保存 API UUID、原始 CAD 身份、明确基准、完整来源及资产摘要，可以回看和作为编辑基准，不自动分配正式发布版本。API 同时保存 STL、GLB、索引与包内 CAD/剖面文件。Agent 文字进展通过事件追加，用户评审文字和附件经会话消息入口保存。候选补充材料通过受限 Agent socket 或本机 API 提交。工作台按事件中的预览 ID 把材料附在对应模型卡，历史使用同一回放。

### 候选补充材料

```mermaid
flowchart LR
    Agent["补充请求 · 尝试、修订、预览、提交 UUID"] --> Check["归属与当前尝试检查"]
    Check --> Work["文本校验 / 栅格重编码 / 读取冻结 BREP 求剖面"]
    Work --> Commit["事务内重复检查围栏和提交 UUID"]
    Commit --> Append["原子追加会话事件和补充资产"]
    Append --> Cards["按预览 ID 绑定对话卡片及版本历史"]
    Append --> Replay["只读剖面回放 · 核对 CAD 身份、切面与摘要"]
```

候选指针和审批、切片、队列继续引用原归档。Agent 的 socket 只开放自身尝试下的追加路径，事务还校验该 UUID 对应的完整候选所有权。浏览器展示静态 PNG，精确剖面走现有查看器。 [历史记录](preview-supplements-validation.md)

## M3 切片信任边界

切片 POST 在数据目录的单写者锁下处理新作业。API 先按提交 UUID 查原回执，在 Worker 预约和 SQLite 提交之间协调并发重发，预约期间不持有数据库事务。启动时在 v22 库加建只追加的 `slice_submissions`，旧行和 `user_version` 不变。一个 UUID 只关联一个作业，预设与作业在同一事务内落库，按作业的不可变计划及审批外键绑定原预览、manifest 和 STL。事务提交后才向 Worker 发送作业 ID。重放只读原受理信息，切片关闭时仍可恢复。见[提交契约](api-contract.md#m3--模型审批切片作业与确认)。

工作台按会话在内存中保存切片表单。打开时取当前聚焦的归档模型，或由用户指定目标，固定预览 UUID 与 manifest 摘要。轮询出现新候选、切换分屏或重新打开对话面板都不能替换目标。提交时再次核对目录、manifest 条目、STL 条目和当前编辑区的模型身份。仅当该版 GLB 校验通过且画布就绪时，才向 API 请求审批。服务端仍独立验证审批材料。

```mermaid
flowchart LR
    Parts["同版 manifest、几何索引、STL"] -->|逐面提取 · 校验每件摘要| Form
    Form["切片表单"] -->|"按原版、计划、预设保留本标签请求编号"| Submit["审批后提交"]
    Submit -->|"分件计划 · 存工件 ID 和 STL 摘要"| Freeze["按盘号传入各件的独立 STL"]
    Freeze -->|按工件核对输入、导出几何与逐盘凭证| List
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

单项查询、分页列表和队列下载各自在一致的 SQLite 读视图里重新校验。待打印条目的归档或来源不匹配时，HTTP 查询显示 `blocked` 和错误，下载拒绝。取消时间独立于归档可用性，已取消条目仍可审计，完整的归档仍可下载。受管 Agent 的 socket 作用域不含队列路由。队列没有后台消费者或外部设备接口。 [历史 M4 记录](m4-queue-validation.md)

Web 按工作区与队列项 ID 保存独立复核标签，冻结序号和完整绑定。`queueReview.ts` 通过只读请求核对队列单项、审批来源、源码、切片和确认，浏览器对原清单、配置、回执和指定盘文件验摘要。打开来源模型时原 GLB 也须通过校验。标签使用原工作区的查看状态，当前候选或其他会话不改变它的归档引用。这里只读已有数据，无需 Worker 或切片器。

## 本地正式发布

工作台在已确认切片的结果面板提交 SemVer 和选定身份。API 使用同一 SQLite 写事务核对会话、CAD 预览、确认、3MF 及原始源码，并从选定预览的 Git 对象验证同一批源文件。事务提交正式记录及其源 commit。SemVer 唯一约束使并发重试保留原正式记录。升级前已经存在的发布保留原空值及下载能力。

发布历史由本机 API 跨会话读取，下载重校验绑定后读取原切片的 3MF BLOB。发布表不复制文件，使用同一原始归档。发布路由不挂到受管 Agent 的 socket，与入队路由各自接收明确的用户请求。 [发布契约](api-contract.md#本地正式发布)
