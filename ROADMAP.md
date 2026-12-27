# 路线图

**面向 3D 打印建模的 B/S Harness。** 用户在浏览器指认对象、补充要求、审查实际变化。LLM 在同一版模型上读取证据、决定建模策略、组合工具。代码负责通用工具、交互、授权、隔离和版本归档。

**首要目标是让用户指得准、模型问得少、修改有据可查。** 用户可以在模型提出联动范围后确认要改动和新增的工件。模型能按需查工件清单、干涉和源码，构建后继续检查各件差异。

**构建回执是下一次决策的输入。** 模型可以继续观察、精调、问用户或直接解释结果。浏览器显示本次绑定、草稿进度、最终预览和模型正文，用户可停止当前轮。新代码交付与已发布镜像分开记录。

[限制复核清单](docs/harness-review.md) 记录 56 项疑点的初评、复核分、处置及运行证据。第 2、3 批已处理其余 6 个原评 8 分问题。已纳入显式历史引用和资源回收，具体限制与验证范围见清单。

## 已接通的代码路径

| 层 | 已接入的实现 | 责任边界 |
| --- | --- | --- |
| 浏览器与 API | [会话发送](web/src/review/conversation.ts) → [消息事务](src/conversation.rs) → [执行准入](src/message_source.rs)。[事件流](web/src/review/sessionStream.ts)已有 HTTP 流、WS 和 SSE 路径。 | Web 持有视图和草稿。API 冻结目标版本、标注、消息和写入许可。实时文本与已提交的结果分开。 |
| 项目 Worker | 共享 Web/API。[项目运行时](src/project_runtime.rs)从会话归属生成执行范围，[manager](deploy/project-manager.py)通过 rootless Docker 按项目创建和回收 Worker。[工具循环](src/provider/source/harness.rs)在项目 Worker 内按轮执行。 | 项目共用运行环境，会话独立持有状态。项目代码在无网临时容器执行。API 不挂宿主 Docker socket。常驻队列 Worker 另管 STEP 和可选切片。 |
| 会话与版本 | [项目约定](src/provider/model_context.rs)已进普通模型输入，通用偏好逐项目启用。[新会话起点](src/projects.rs)可冻结同项目的受管 FreeCAD 源码，确认后独立构建。 | 复用约定不复制聊天、标注和审批。副本有自己的模型库和根提交。继续原版本线仍回原会话。 |
| 版本到打印 | [模型审批与切片](src/slicing.rs)、[本机队列](src/print_queue.rs)已有按归档确认、入队和回查的实现。 | 保留审批与产物摘要校验。队列止于本机待打印。 |

## P0 · 普通对话到真实 CAD

| 工程项 | 当前实现 | 使用边界 |
| --- | --- | --- |
| **A1　把用户所指的几何交给模型** | [浏览器](web/src/review/conversation.ts) → [消息绑定](src/message_source.rs) → [几何核对](src/source_edit/picks.rs)。一圈边占一个编号。补答沿用原编号，新选区追加。模型用 `inspect_pick(pick)` 查成员边、所属工件和周长。编号字段由 [Rust](src/provider/source.rs) 同时供参数校验与 [Responses 声明](src/responses.py) 使用。 | 剖面轮廓核对 BREP 摘要、所在平面及端点。没有唯一所属工件时不给写入目标。面内点击点来自已核对的预览网格，圈选和笔刷提供简化屏幕轨迹。二者不能代替 CAD 测量。切版后需回到对应版本或重新标注。 |
| **A2　分开处理跟进和追问** | [相邻对话](src/provider/history.rs)取同一会话、同一配置代次、与当前选版相关的上一轮已完成交流。连续同版的纯文字交流可附带至多 3 条更早的短请求。也可点击历史消息或模型最终回复旁的引号，手动将原文加入草稿。[`ask` 恢复](src/provider/questions.rs)另存问题、版本和选区关联、必要工具回执及源码窗口位置。 | 普通跟进不选择修改目标。补答失败且没产生新版本时，可点“恢复这条追问”，取回原答复或改答后再发送。API 重启后先重新配置同一服务和模型。恢复动作本身不请求模型。Key、源码片段和流式草稿不写入恢复记录。清除授权或更换目的地会使旧追问失效。 |
| **A3　把构建失败交回模型** | [执行监督](src/agent_supervisor.rs)等待失败进程清理后返回 [FreeCAD 错误类别、阶段和可用位置](docs/agent-runtime.md#freecad-草稿的局部修正)。模型可先用 `inspect_freecad` 查能力清单。没有行号的重算、布尔或实体错误也可继续读源码、修正、追问或解释。 | 只处理模型生成的草稿。续改仍需核对父版、目标工件与补丁范围。取消、执行环境故障和用户直接上传的代码不自动改写。 |
| **A4　一次改动涉及多处特征** | [同一文件](src/source_edit.rs)可一次精确替换 1–64 处。[源码窗口](src/provider/source/windows.rs)按 UTF-8 字节翻页，保留预算内的已读片段。模型可用 `ask` 提议联动或增件，用户核对父版和清单后明确许可。 | 未经额外授权只改一个目标件。每段原文须已读、唯一且互不重叠。核验授权件的实际变化、追加件的身份及其他件的几何与位置。只归档一个子版。 |
| **A5　会话交接与控制** | [当前选区](web/src/review/App.tsx)和测量可附到消息，历史备注由用户明确插入。发送中断后可只查回执，或放弃本地重试并保留草稿。[停止](web/src/review/useAttemptStop.tsx)按会话、尝试与修订跟进清理。 | 画面与修改目标不同时须显式选定。旧版标注不转为新版本的写权限。 |
| **A6　模型观察** | [几何投影](src/source_edit/observation.rs)按需提供版本包络、件名和单件事实。[标注](src/source_edit/picks.rs)区分视向提示、已核实的吸附点和 CAD 引用。 | 查整体无需先选面，读工件表后可直接指定两个编号核对干涉与间隙。几何仅供阅读，修改权限从原始目标得出。 |
| **A7　构建后继续** | [监督器](src/agent_supervisor.rs)把已核验草稿交回[模型循环](src/provider/source/review.rs)，可查干涉、局部修改、答复或追问。 | 模型决定继续或结束，用户可以随时打断。后续失败可保留本轮最近一份有效稿，明确提示未完成。复核中断单独显示。只归档一版，追问精确绑定到该版，旧选区清空。 |
| **A8　从文件开始** | [附件栏](web/src/review/ReviewPanels.tsx)在尚无模型且空闲时可明确用 `.py` 或 FCStd 建立首版，允许先聊再导入。支持 STEP 的项目可从附件另开只读会话。 | 仅上传不会运行文件。普通文字草稿留在编辑框。导入不会替换已有模型，原生档的可编辑范围取决于可核实的特征。 |
| **长会话首屏** | [批量历史接口](src/api/review_history.rs)返回最近 12 次尝试、当前版、有关父版、追问和事件。[浏览器](web/src/review/useReviewProject.ts)按修订向前补页，分别跟进事件和消息游标，同步不产生 CAD 修订的文字，不再逐次请求尝试详情。 | 首屏省略源码和原始检查点。旧标签或草稿的目标尚未载入时保留引用，不能把另一版当成发送目标。 |

## 安装与运行

| 工程项 | 当前实现 | 交付条件 |
| --- | --- | --- |
| **D1　运行状态** | [Web](web/src/review/runtime.tsx) 从 `GET /v1/runtime` 读取当前模式、模型授权、调度器可达性和切片配置。发送和审批前显示缺项。 | 未解锁不披露授权详情。套接字可达仅说明可连接。模型是否能正常答复、切片能否接单，仍取决于实际请求。 |
| **D2　默认 Compose 的交付** | [构建工作流](.github/workflows/worker-stack-images.yml)用 rootless Docker 构建一对镜像，[检查默认栈](deploy/check-project-stack.py)的 manager、项目 Worker 和无网络 FreeCAD runner，另保留独立 STEP 栈检查。 | 发布任务须使用本次检查的镜像，绑定源码提交、API 和 Worker 摘要及 Compose 文件。实际运行和 GHCR 发布单独记录。可选 H2C 实切与发布分开。 |

## P1 · 版本审查与打印交接

| 工程项 | 当前实现 | 使用边界 |
| --- | --- | --- |
| **V1　对照来源与会话副本** | [核对来源回执](web/src/review/projectDirectory.ts)和归档身份后，从副本消息[并排只读打开](web/src/review/SourceCopyReview.tsx)冻结来源与独立根版。 | 查看不改变编辑目标。副本不伪造 Git 父子关系，不从两个预览推算实体增减量。 |
| **S1　按件分盘** | [归档网格](src/snapshot.rs)按已核对的面与三角形范围提取工件。Web 在[准备切片](web/src/slice/SlicePanels.tsx)中明确选整模或每盘一件。[API](src/slicing/parts.rs)从审批版本计算每件 STL 摘要，[切片适配器](slicer/bambu_job.py)依次核对输入、实际 3MF 和 G-code。[队列回查](web/src/slice/queueReview.ts)保留对应工件。 | 默认单盘正放。双盘可选不同工件或同件多份，批准前显示各盘工件、份数及朝向。换版重选。重试沿用同一提交编号，不能换件。确认后只进入本机待打印队列。 |

## 本轮运行记录

- **多件修改与追加**　[浏览器确认范围后生成独立子版](docs/harness-review.md#按版本确认多件修改)。FreeCAD 重开核得两件增高、一件新增，未授权件位置和体积不变。使用本机模型协议替身，未验证线上模型或 Docker 部署。
- **保住可用草稿并继续修改**　[真实浏览器和 FreeCAD](docs/harness-review.md#失败后继续工作) 经历两次无交集，保留第二份有效稿。下载重开测得宽 6 mm。补答失败后手动恢复并改答，子版增料 32 mm³，复核断线在界面可见。由本机 HTTPS 替身选择工具，未调用线上模型。
- **由模型决定何时结束**　[普通浏览器发送一次，模型请求 16 次](docs/harness-review.md#运行证据与边界)。本机 HTTPS 替身在真实 FreeCAD 两次报错后逐次修正，继续核对干涉、修改、复测，再对唯一归档版追问。已验证补答的版本绑定及停止后迟到正文不落库。容器调度和线上模型未验证。

### 早期版本的运行记录

下述记录保留各版本当时的行为，其中的剩余请求次数只适用于当时的实现。

- **构建后决策**　浏览器从空会话发送，真实 FreeCAD 首稿报两件交叠 48 mm³。模型客户端收到内核回执后读源码、修改、再构建并追问。用户对该版附上底座答复，子版只将底座从 3 mm 加高至 5 mm，增加 192 mm³。随后核对交集 0 mm³、间隙 1 mm 和 12 × 8 × 5 mm 的底座包络，模型正文进入对话。两条消息共产生三个构建、两个正式预览。使用正式 Web、API、Agent、CAD runner，本机 HTTPS 替身控制决策，进程桥接替代容器调度。未据此确认线上模型或镜像。

- **导入件与主动结束**　浏览器显式导入原生 FCStd，选定工件后，本机 HTTPS 替身要求将高度从 3 mm 调到 5 mm，再调到 6 mm。真实 FreeCAD 保留原件，只新增 6 mm 副本。模型在尚余两次请求时追问。用户补答时绑定该副本，第一次响应即结束，尚余四次。另一次点击停止，浏览器收到清理完成状态，观察时归档数量未增加。本机测试桥在中止请求时报告连接中断，完整容器内取消行为未验证。

以下记录均使用生产 Web、Chromium、release API、临时 SQLite 和真实 FreeCAD。项目调度通过本机 Unix socket 将合成输入交给同版进程，未使用 Docker。各次使用独立临时库，结果不能合并为一次线上全链路验收。

- **对话到子版**　[边环与工具循环](docs/agent-runtime.md)使用本机 HTTPS Responses 替身。询问两种方案后发送“按第二种做”，第二次请求带上前一轮方案。生成 31 × 16 × 4 mm 的父版后选定一条由四条边构成的环，读取的周长为 40 mm。模型询问增量，API 重启后重新授权，补答“加高 2 毫米”。草稿首次在 FreeCAD 中报 `NameError`，替身按行修正一次。只入库一个子版，实际高度 4 → 6 mm，体积增加 992 mm³，重发原请求没有新外呼或 CAD 构建。另一次补答追加面，边环仍是 1 号，面为 2 号。
- **一条要求修改两处**　[5fbe94c](https://github.com/hxsf/AI-printed-3D-marker/tree/5fbe94c8bc6ba8414f29c75e84c8c5326fba4f8d) 显式构建 6,368 字节、102 行的 `model.py`。在浏览器要求“长度改到 43.5 毫米，高度也调大，宽度不动”。本机模型替身分两次读取，追问后补答“高度设成 6 毫米”，请求仍带两个局部窗口，没有中间未读内容。两处修改按相反行序提交，FreeCAD 只在高度行报错。单次修正后，修订 1 → 3 只生成一个子版，长度 31 → 43.5 mm，高度 4 → 6 mm，宽度保持 16 mm，增料 2,192 mm³。核对源码摘要确认其余字节不变。
- **来源与独立副本**　从已打开版本在同项目新建会话，显式构建副本。两个根版的提交和模型 ID 不同，几何摘要一致。打开“只读对照来源与副本”，两侧 3D 视图均载入对应归档。关闭后焦点仍在副本上，未触发第三次构建。
- **选件到本机队列**　[4d2378c](https://github.com/hxsf/AI-printed-3D-marker/tree/4d2378c705e3f31e05afb019bee5c73f27ca4083) 从对话附件显式构建两个独立 FreeCAD 体，打开预览，选择“准备切片 → 分件”。实跑 [SliceLane](deploy/worker_slice.py)、Bambu Studio 02.09.02.62、H2C 0.4 mm、PETG Basic。盘 1 为 Cover 正放，读回 22 × 16 × 7 mm。盘 2 为 Base 翻转 X，读回 12 × 8 × 3 mm。两份 G-code 分别对应指定网格。重发同一切片请求仍只有一条任务。浏览器确认后显示一条本机待打印记录。未连接打印机。

## 剩余工程与交付边界

1. **历史加载的体积**　分页已拆开旧历史与当前事件。每页还包含预览几何引用，超大模型需要将几何详情改为按版本请求，同时保留当前选区核验。新增工具沿用编号和字段共用定义。可组合流程优先按需提供，避免默认工具膨胀。
2. **实际交付**　`deploy/check-project-stack.py --live` 只走显式文件构建。判断模型回路接通，须看到构建成功后发出的下一条模型请求确实带有该稿的几何回执，并核对前端收到的最终正文或可补答的具体版本。默认栈通过同提交的 Actions 检查后，才能用该版本镜像和配置发布。HTTPS Responses 支持流式和单次 JSON。具体在线模型的工具调用、当前镜像安装以及同版从在线对话到待打印的结果仍需分别记录。详见[部署](docs/compose-deployment.md)与[工具契约](docs/agent-tools.md)。

**暂缓**　跨项目自动记忆、全库检索、共享可写分支、通用装配、实体打印和农场调度。保留 [ProjectIsolation](src/project_runtime.rs) 与 Docker manager 的职责划分，第二种后端有实际需求后再拆传输接口。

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
