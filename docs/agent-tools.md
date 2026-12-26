# Agent 工具契约

受管对话把用户当前可见的版本、勾选顺序和可用工具交给模型。模型决定如何澄清、查询和修改。API 核对每次调用，隔离执行器通过本次尝试的私有 socket 接收工作。模型不能注册新工具或访问宿主 shell。单 Worker 仅能执行已安装的配方，固定回放须显式启动。

用户停止属于应用控制。`POST /v1/sessions/{sid}/attempts/{aid}/stop` 不属于 Agent 工具，也不在其私有 socket 开放。受管模式接受后先以 failed 终态撤销旧写入资格，再清理 Agent/CAD。pending 或 blocked 不代表清理完成。停止不自动恢复检查点，后续要求经原入口重新冻结明确归档基准和本轮输入。会话按钮仅用于[单 Worker 建模入队后的领取前撤回](api-contract.md#单-worker-建模状态与撤回)，不解析自然语言停止指令。[运行与恢复边界](architecture.md)

监督器可在启动确认、socket 关闭且本次 CAD scope 完整排空后记录内部停止恢复证据；同目录重启只据原停止绑定、同 daemon 与精确 CID 清理确认结算原回执，不调用 Agent 工具或自动续跑。无证明的停止仍 blocked。该事件不是新增工具、模型输出或客户端可提交的恢复请求。[运行与恢复边界](architecture.md)

## 显式单 Worker 的范围

`--single-worker` 是与原 `AgentSupervisor` 分开的可选运行方式，未启用时原完整模式不变。它处理公开 B 孔深与内置方垫片的 `parameter-edits` 和独立的[旧 STEP 会话转换实验](project-sessions.md#从单实体-step-开始只读会话)。普通消息中，只有通过 API 校验并入队的[可选首件](api-contract.md#单-worker-的可选首件)、[本地改径](api-contract.md#单-worker-的方垫片改径)和[在线单参数编辑](api-contract.md#单-worker-的方垫片单参数编辑)进入下述领取流程。Worker 不接受任意代码或模型输出，不使用模型凭据。

[对话文件](api-contract.md#对话文件回执)只由 API 暂存并绑定消息。上传输入为同会话字节与摘要，输出为不可变版本回执。发送输入仅包含选中回执和普通消息内容，输出为持久消息。Agent 不接收文件字节、路径或执行指令，所有模式均不从该消息自动建立尝试。文件回执不能代替 CAD 标注、源码或 Worker 领取凭据。

预约、确认执行、读取和结算都是应用调度 HTTP。Worker 使用原进度、候选和 finish 接口回报结果，沿用 attempt/revision 围栏与归档校验。它有独立容器和工作卷，API 无 Docker socket，API 的只读 CAD 查询不迁到 Worker。Worker UUID 在整个 Store 固定，仅标识归属，适用于可信 localhost 单人环境。

每个预约持久绑定 attempt 和 revision。Worker 同步本地预约日志和父目录后，以日志 UUID 请求执行授权。领取回执丢失时，只有 `reserved` 可以补建日志。确认回执丢失时，只能用原预约日志重试。进入本地 `claimed` 阶段后，重启只核对原任务。未知运行或跨 namespace 的 running 尝试保持阻塞，不自动重跑或超时放行。结算必须先有 API 终态，终态只保证写入围栏，不替代旧进程资源退出证据。完整状态及 HTTP 形状见[单 Worker 状态](state-machines.md#显式单-worker-的持久领取)和[领取契约](api-contract.md#显式单-worker-领取契约)。通用复跑入口是 `tests/compose_worker_http.py`，原逐尝试 Docker 验收不适用于这一模式。

## 固定风扇座回放

| 工具 | 输入 | 输出 | 失败 | 状态 |
| --- | --- | --- | --- | --- |
| `InspectBase` | 本次尝试冻结的预览 ID | 校验绑定后的 manifest SHA-256，`inspected` 检查点 | 归档缺失、摘要不可读、基准不支持或修订已过期 | 本地回放已接通 |
| `ResolveFace` | 预览 ID、已保存的标注 ID 和载荷中的孔壁引用 | 原生 CAD 版本与元素，`resolved` 检查点 | 引用不属于同版、不是可解析的孔壁或修订已过期 | 本地回放已接通 |
| `BuildPreview` | 基准、manifest 摘要、原生孔壁、确定的毫米值 | 样件候选 UUID，完整快照及 `archived` 检查点 | 缺归档、CAD 构建或内核差异不符、候选校验失败、旧修订 | 本地回放已接通。它复制镜像的固定生产代码并改一处常量，归档源码并未参与执行。 |
| `AttachSection` | 已归档候选 UUID、固定剖切平面、该 UUID 作为幂等键 | 来自同版 BREP 的精确剖面补充项，完成事件 | 候选归属错误、剖面失败、旧修订 | 本地回放已接通 |

## 版本化源码与多轮文本工作流

空白会话复用 `create_and_build`。FreeCAD 的 `make_model(doc)` 可以返回单个最终对象，或按文档坐标放置的 2–8 个最终对象列表。每项须有独立特征树、可编辑长度属性和一个有效实体。多件按各自的 FreeCAD `Name` 标识，使用互不重复的 ASCII 标识符，保留根 ID `model`。名称也是零件树和几何引用中的 ID。多件工程沿用同一组读取和补丁工具。

模型生成 FreeCAD 首件时，若 `make_model` 在 `model.py` 内抛出 `AttributeError`、`TypeError`、`ValueError` 或 `NameError`，原配置最多收到一次 `build_error`（类别、行号）与 `read`（文件名、首行号、出错行）。这次只开放 `patch_and_build`。`before` 必须逐字引用该行且唯一，`after` 为非空单行，前后各不超过 384 字节。修正后源码仍限 4 KiB。只有通过隔离构建和回读的根版会归档。

导入的 FCStd 可用同版标注查询归档几何。按选区提供 `inspect_pick`、`measure_gap` 和 `check_interference`，可用 `ask` 续问，不提供源码工具。仅当全档可核对为独立内置长方体，且全部标注指向同一件，才额外提供 `set_box_dimension(field, expected_mm, value_mm)`。模型可直接答复或追问。字段只接受 `Length`、`Width`、`Height`，值必须为数值。工件和父档由 API 绑定，工具不接收路径、对象选择器、表达式或源码。执行结果为独立副本。

### 受管对话的工具粒度

浏览器是用户操作和观察模型的界面，harness 是模型操作和观察同一项目的界面。二者共享修订、选择顺序与内核证据。宿主负责绑定与执行，建模和澄清由模型决定。

| 意图 | 用户在浏览器中看到或做的事 | 模型可用的操作与反馈 |
| --- | --- | --- |
| 指明对象 | 打开某版，勾选零件、面或边 | 先看编号摘要，按需用 `inspect_pick` 查局部事实 |
| 澄清 | 回一句话，或追加同版标注 | `ask` 暂停。补答后继续使用已核实的选区及回执 |
| 了解实现 | 选中已归档的工程 | `read_source` 只读必要窗口，可以按字面定位 |
| 核对局部间距 | 勾选两个面或边，查看最近点和距离 | `measure_gap` 读取本版裁剪几何的最短距离 |
| 核对装配 | 指定两件，看到本版实测结果 | `check_interference` 一次取得交集体积和最小间隙 |
| 修改 | 审阅独立预览及父子差异，必要时纠正 | 空项目 `create_and_build`，已有源码 `patch_and_build`，执行交给隔离 runner |

**划分原则**　一次调用完成一个有明确输入、输出和失败含义的动作。按工作对象和执行权限分组，不把所有能力塞进单一 `cad_tool`，也不逐个暴露内核函数。FreeCAD 特征可以在受管源码中自由组合，模型无法在 API 进程执行脚本。读几何与读源码分开，理解局部形状无需交出项目代码。补丁与构建成对，失败不产生可误用的半成品。只有实测能回答的几何问题交给内核，装配是否合适、怎样留打印余量由模型结合用户要求判断。

同一套短契约供所有模型使用。基础操作随当前上下文可见，模型按用户意图组合。能由基础操作组合的高频复用流程，优先整理成**按需加载的 skill**，平时不放入提示。只有确需内核计算或独立执行边界的能力才增加工具，复用相同的版本、权限和预算约束。工具按能力出现，不按模型等级分组。

[启用受管源码](../deploy/provider.md#受管项目的源码修改)后，宿主绑定消息、预览和提交。模型看到修订号、用户本次文字、文件名、毫米单位和按勾选顺序从 1 编号的 `picks`。模型决定回答、问一个必要问题、检查或编辑。选区提供空间上下文，标注数量不决定任务。

- `ask(question)` 在新建、续改和导入件上语义相同。只问当前缺少的关键信息，用用户的语言，问句最多 512 UTF-8 字节。普通文本回复结束当前任务。用户补答后 `text` 是这一次的原文，`clarification` 保存上次 `text`、`question` 和可选的更早 `history`。仅补勾新标注时文字可以为空，`added_picks` 明示这一条新增的编号。宿主恢复之前的 `geometry`、`measurement`、纠偏信息与最后一次成功读取的有效窗口。没有旧疑问时可直接操作。
- `inspect_pick(pick)` 按编号取同版局部几何，包括可用的包围盒、面积或长度、最终对象和已核实的属性。新原生索引还提供平面法向、直边切向，圆边和圆柱面提供直径和轴向。圆边附圆心、闭合标记与扫角，圆柱面附轴上一点。轴向不代表内外，圆柱面可能属于凸台。坐标使用 CAD XYZ，中心不代表点击点。
- `read_source(first_line, last_line)` 读取首尾都包含的 1–64 行。多个文件才传 `path`。FreeCAD 另传 `find`，空串按行读，非空在 `model.py` 指定范围内查第一个字面匹配（至多 96 字节），返回附近完整行。`model.py` 每次最多 4 KiB，其他源码最多 12 KiB。`lengths_mm` 至多列出 12 项片段提到的原生长度。
- `patch_and_build(before, after)` 只在读到源码且目标可编辑时出现。精确替换最近片段中全文件唯一的原文并构建子版。FreeCAD 续改时用 `intent` 简述打算做的修改，无明确目标填空串。只有用户主动纠偏时，`redo` 才附带原请求、原标注引用和可核实的候选变化。旧标注仅供理解，以当前 `picks` 和父版源码为准。跨工件参考时多传一个 `target_pick` 编号，只有该工件可变。无须抄录 UUID 或 Git 提交。
- `measure_gap` 仅在复核服务可用且勾选至少两个不同面或边时提供，同件和跨件均可。恰好两个时传 `{}`，更多时从 `gap_picks` 选两个不同的标注编号传 `first_pick` 和 `second_pick`。结果在 `gaps`，含 `revision`、`picks`、`distance_mm` 和依次对应两处的 `points_mm`。点击位置仅用于定位元素。距离为零时需另查实体交集才能判断是否干涉。
- `check_interference` 是按需的内核计算。复核服务可用且选区覆盖至少两件时提供。仅两件时传 `{}`，三件及以上传 `first_pick`、`second_pick`，指向两个不同工件的标注。宿主只用所选父版 BREP 计算一次。`measurement` 包含 `revision`、`parts`、`volume_mm3`、`overlap` 和 `minimum_gap_mm`。间隙为零可能是接触或重叠，后者以正交集体积为据。距离求解失败时为 `null`。结果只说明本次选定的父版。

`last_tool` 标出最近的调用。真实回执保存在 `geometry`、`read`、`gaps` 和 `measurement`，带 `tool` 和 `ok`。可恢复错误带 `code` 和 `retry`。模型可以依据实测继续读取、答复、调用 `ask` 或按要求修改。工作台单独展示内核回执，模型无需转录数值或内部 ID。

`calls_after_this` 表示本次响应后剩余请求数。一次消息最多五次模型请求。查询几何、读取源码和修正补丁共用这份预算，顺序由模型决定。源码未命中清除旧片段，补丁冲突返回原因。最后一轮仍可答复、追问、取得独立测量回执或根据已读片段构建。申请构建后以独立子版和父子 Diff 为准。

以下是底层工具与离线回放的契约。

| 工具 | 输入 | 输出 | 失败 | 状态 |
| --- | --- | --- | --- | --- |
| `ListSource` | 用户选定的预览 ID，API 为该尝试锁定的 commit | 经 Git pin、父版本与字节核验的路径、摘要及长度。决策可见源码路径和 CAD 身份，事件记录 commit 与文件数。 | 无源码绑定、跨会话、Git 或归档不一致 | 直接源码和文本循环均已接通。 |
| `ReadSource` | 已列出的源码路径。文本工具另接收从 1 开始、两端包含的行范围，最多 64 行和 12 KiB。 | 当前尝试的 UTF-8 行片段。首次读取校验归档完整文件，之后可读工作区。事件记录范围和该文件摘要。 | 未列出、摘要或编码不符、无效或超限范围 | 已接通。传输仍按单文件，只有所选行进入决策。 |
| `CreateSourceFile` | 项目相对 `.py` 路径、新文件文本。首件由协调 Agent 根据已冻结尺寸生成 `dimensions.py`、`editable_parameters.py` 和 `model.py`。 | 工作区新增文件字节，首件逐文件事件记录路径、字节数和 SHA-256。 | 路径不可用、文件已存在、超限，或首件文件不符合冻结计划 | 直接源码入口及受限首件路径已接通；三文件声明受下文首件契约约束。 |
| `PatchSource` | 项目相对 `.py` 路径、唯一旧片段、新片段。文本工具的旧片段须来自上一条 ReadSource 观察。 | 修改后文件的路径和 SHA-256。文本循环以 API 的原子补丁回执作为恢复断点，再回传给决策。 | 旧片段错误、文本修改范围不符、摘要或顺序不符、无变化、超限、修订过期 | 两个入口均已接通。文本循环可逐次修改同一文件，接替时从已接受快照继续。 |
| `RunCAD` | 锁定的基准 commit、受管 Agent 本轮编辑结果、API 已接受的补丁快照、当前输入修订。首件无基准，改为核验冻结尺寸生成的文件及根身份。 | 新 BREP、STEP、STL、GLB、几何索引及构建结果；显式源码参数分支另含归档前生成的单件 Diff。 | 源码或本轮授权不匹配、检查点重放不符、脚本报错、超时、形状或资产不合法 | 首版已接通。只在隔离容器内执行 Python，源码进程不挂载 Agent 的 socket、工作区、数据库或 Git。参数 Diff 的归档约束见下文。 |
| `ArchiveCandidate` | 当前尝试及修订、经过构建的资产和该次源码 | 可审查的预览 UUID 和源 commit，可以查询父 commit；首件 commit 无父级。真实归档结果回传决策，随后停止。 | 当前修订已过期、资产或源码不匹配、参数 Diff 的版本或区域绑定不符、网格设置不匹配、Git 不可用 | 首版已接通。API 从构建结果调用原归档事务。 |
| `Ask` | 类型化的缺失目标、尺寸、修改范围、源码布局或无变化原因 | 一条具体问句、一条结束事件，尝试进入 `awaiting_input` | 旧修订、原因和执行入口不符或本次尝试已结束 | 已接通，为文本回合的终止动作。 |

私有 `BuildSource` 的 Agent 请求仍为当前修订与编辑文件。冻结目标含 `SourceGoal.parameter` 或来自受管模型补丁时，API 给隔离 worker 的 `BuildJob` 增加 `parameter_diff_base = { identity, brep_base64, brep_sha256 }`：从该尝试的实际基准核验 manifest、索引及 BREP 摘要。受管多件补丁另带宿主解析的 `selected_part`（有序工件清单及唯一改动目标），其余工件的位置和几何须保持不变。

worker 核验基准身份、摘要及有效单实体，使用实际 `part_id` 调用既有 `compare_part`，在 manifest 前生成 `cad-geometric-diff/v1` 报告与区域 BREP/STL/GLB。私有指纹纳入 `parameter-archive-diff/v1` 和基准 BREP 摘要，避免相同源码、几何与旧无 Diff 归档复用一个 producer 预览 ID。API 在原子归档前核对报告的两版身份、实际部件、区域文件集合、摘要和长度，以及 GLB 内嵌身份、单位与轴；这些是来源与字节绑定校验，不是 Rust 再次证明几何布尔结果。失败不形成候选归档。

该扩展只为之后的显式参数候选附带现有格式差异，不回填既有快照，不增加公共 API、schema、权限或 Agent 工具。现有 legacy `DiffHighlight` 的剖面共享同一版本对、切面和视图，但读取的是两份完整模型，不读取同一差异区域的 BREP/摘要，也未扩展 `comparison_section`。[对应 API 契约](api-contract.md) · [对应 API 契约](api-contract.md)

直接入口接收明确的源码操作，兼容以往逐次提交的方式。独立 `source-dialogues` 入口仍接收一句用户意图与选定基准；正常 `messages` 在显式离线回放启用后可携带冻结源码上下文，复用同一文本工具循环。可替换的离线决策逐步接收真实工具结果。一个完整回合可以列源、读取片段、打补丁、再读更新后的片段、再打补丁、运行 CAD 并返回已归档预览。目标或尺寸不清楚、版本布局不支持，或目标值已经满足时，`Ask` 把类型化原因与一条具体回复交给 API，尝试进入 `awaiting_input`。文本入口当前支持公开 B 样件的开口与通孔半径。

已有模型的消息入口中，`SourceGoal.message` 含已保存 `message_id`、本轮选中附件及各自的原源码 commit/CAD 身份；可选 `clarification` 只保留当前追问 ID、原因和原文字。附件的面、拾取点和相机属于原版参考，不是新的工具或自动源码定位结果；选定目标 commit 由 API 独立锁定。该分支的普通聊天、未配置模式或无源码上下文的旧客户端不进入工具循环。空会话首件须另行显式配置下述决策程序。

离线回放的源码决策仍限公开 B 样件的 `fan_opening_radius`（10–15 mm）和 `hole_radius`（1.2–2.2 mm）。中心开口的单参数缺值追问保留裸毫米值补答。共享通孔参数另需本轮完整的四孔范围确认，例如「四个都改，通孔半径改为 1.9 mm」；单孔标签、裸 `1.9 mm`、前轮确认或「只改这个」不能授权共享参数补丁。缺范围时 `SourceBoreScope` 在任何源码工具前结束回合，说明四孔及三个锥形孔口会一起变化；无法可靠定位单孔源码时不猜测。`PatchSource` 的旧片段仍来自上一条实际源码读取，只替换唯一匹配，不根据附件的面编号、位置或形状猜测源码语句。

文本循环的 API 校验只接受 `model.py` 中上述参数的完整纯数值行，数值以外的字节保持不变；不接受表达式、多行代码或其他文件替换。通孔修改还核对当前冻结文字中的范围与目标值，并要求 `model.py` 与公开 B producer 模板仅在这两个数值字面量上有差别。补丁接收和构建前均重放检查点、核对摘要及最终文件，旧检查点不能绕过当前授权；不符返回 `422 source_scope_mismatch`。这些是现有工具的服务端限制，没有新增工具，也不改变结构化直接源码入口。

已有项目以选定的只读 commit 为基准，优先修改现有参数或必要的行。隔离 runner 从继承的完整文件装配可运行项目。

### 显式声明的源码参数

既有参数入口可读取归档的 `source/editable_parameters.py` 中 `cad-source-parameters/v1` 声明，经 Git 与冻结源码字节核验后，将参数 ID 绑定到项目相对模块的唯一顶格常量。声明是原始三引号字符串内的 JSON，解析不执行 Python；绑定模块只接受有限十进制字面量赋值、注释与空行。声明或绑定无效时不提供可编辑参数，不扫描模型表达式猜测参数。

合法参数修改冻结为 `SourceGoal.parameter` 加一项精确字面量替换，不携带 `text` 或对话附件；API 复核所选 commit 的声明与补丁一致后，复用原源码构建和归档工具。读取声明不要求回放开关，执行仍需受管本地回放。该分支不改变普通消息的 `SourceGoal.message` 和四孔范围授权，也不新增 Agent 工具、模型 provider 或 Web 控件。首件声明的具体范围见[对应 API 契约](api-contract.md)。

新首件只声明 `hole_diameter_mm`，绑定 `dimensions.py` 的 `HOLE_DIAMETER_MM`，范围为 2 mm 至冻结边长减 4 mm、步进 0.01 mm。`model.py` 相对导入尺寸常量，声明文件随同版源码归档；边长、厚度不开放编辑。没有该声明的旧根快照保持原样，不自动补声明或修改旧源码。

三个范围各自独立。**源码修改**只涉及指定文件或片段，未编辑的源码按原字节继承。**CAD 重算**首版从完整、已编辑项目执行一次确定的入口，零件级重算需要后续的依赖关系和缓存契约。**预览归档**保存该次可打开的完整 STL/GLB、CAD 和索引与源码清单，Git 的相同 blob 按内容共享。候选归档可用于审查，正式交付和入队仍经独立的用户操作。

首件只接通固定方形垫片模板；更自由的初始项目创建、删除或重命名、跨文件搜索与按行网络传输、运行失败后交互修复、多零件入口与可靠依赖图下的局部重算仍在计划中。审批、发布、打印入队由应用提供，未授予 Agent 工具权限。

### 首件对话决策

`marker-api --scripted-replay --initial-project-decision EXEC` 由管理员选定可信程序；HTTP 消息不能选择程序路径。无归档模型、无附件、无明确目标的普通消息由 API 冻结为 `ProjectDialogue`，协调 Agent 通过本次私有 socket 的 `GET /v1/attempts/{id}/initial-project-decision` 读取 `initial-source-project-observation/v1`：`session_id`、`input_revision`、`message_id`、`text` 和 `clarification`。首次的 `clarification` 为 `null`；补答只带服务端绑定的当前首件追问的尝试、修订、消息 ID、原文字、`need` 和问句。它不从旧模型附件推断源码或新项目身份。

程序在协调 Agent 的无网络、只读根文件系统容器中接收观察 JSON 标准输入，并在 15 秒内输出不超过 4 KiB 的单份 JSON：

- `{"ask":{"need":"initial_project_dimensions"}}`：保存追问并进入 `awaiting_input`，不创建源码、CAD 或候选。
- `"no_action"`：完成已创建的首件规划尝试，不运行 CAD 或归档候选；显式启用后的空会话纯文字会先进入该尝试，不承诺闲聊完全不启动 Agent。
- `{"create":{"dimensions":{"side_mm":40,"thickness_mm":4,"hole_diameter_mm":8}}}`：由 API 校验并冻结方形垫片尺寸，输入为最多两位小数的十进制毫米值。边长为 10–200 mm、厚度为 1–30 mm、孔径为 2 mm 至边长减 4 mm。

Agent 向同一路径 `POST {input_revision, decision}`。合法 `create` 先写入 `initial-source-project/v1` 检查点，再允许 `CreateSourceFile`、隔离 `RunCAD` 与根快照归档；初始网格设置为 0.05 mm / 0.12 rad。错误尺寸、非法输出、超时或程序不可用不能形成构建许可；旧修订返回 `409 stale_attempt`。本候选不提供公共 `source-projects` 路由；外部向 `attempts` 或 `managed-attempts` 提交保留的 `ProjectGoal`（`create_cad_source_project`）或 `ProjectDialogue` goal 都会被拒绝。无基准的首件计划只允许由显式启用后的普通消息内部事务创建 `ProjectDialogue`，再经受管决策接受为检查点中的 `ProjectGoal`，不能绕过管理员 opt-in。

已有模型仍走前节的 `SourceGoal`、真实读取和参数补丁校验，首件分支不放宽共享四孔修改授权。接收使用同一普通消息冻结事务与 `source_dispatch` 幂等回执。未配置首件程序时保持原分类：在已有源码执行开关启用的情况下，普通闲聊返回 `source_dispatch.status = no_action`；空目标文字若命中原源码改模分类，仍返回 `422 source_target_required`，不会改为宽松的 disabled。API 重启保留当前精确 owner/CID 安全失败策略，不导入早期首件的自动续跑。该协议没有真实模型 provider；公开测试程序只提供可控本地决策。[启动配置](single-host-deployment.md#可选的本地首件决策程序) · [对应 API 契约](api-contract.md)

单 Worker 首件复用 `plan_initial_source_project` 的决策结果。仅根据已接受的检查点构建固定方垫片。Worker 不接收决策可执行文件、用户源码或宿主机路径。输出包括三份源码、清单和几何资产，使用既有预览与完成回执。

单 Worker 的显式离线决策程序收到带一条冻结标注的 `edit_cad_source` 时，返回现有 `ParameterEdit` 对象，限 `hole_diameter_mm`。Worker 任务带父配方、类型化补丁与经校验的 `parameter_diff_base`，不接收任意执行代码。此路径只覆盖内置单孔方垫片。
