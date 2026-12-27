# API 契约与验证

## 运行与受管建模

[managed 工作台](single-host-deployment.md#受管建模) 以 `POST /v1/sessions/{id}/messages` 作为模型入口。用户先用工作台口令解锁并授权模型访问必要源码，发送时绑定配置代次、会话、输入修订和选定版本。单 Worker 模式只支持 STEP 导入、归档复核和可选切片，不接收模型建模请求。

## 身份与响应

| 字段 | 含义 |
| --- | --- |
| `session_id` / API `model_uid` | API 分配的会话与模型身份，独立于 Agent 生命周期。 |
| `input_revision` / `attempt_id` | 每次接受新尝试递增输入修订号，并分配独立执行 ID。 |
| API `id` / `base_preview_id` | 候选预览 UUID 与明确选择的同会话基准；不是正式发布版本号。 |
| `cad_identity` | producer 原始完整身份：`model_uid`、`preview_id`、`part_id`、`version`、BREP `geometry_sha256`。不会被 API UUID 替换。 |
| `reference` | API `preview_id + kind + entity_id`。新快照面/边 ID 使用 `part_id/element_id` 命名空间。 |
| `binding_status` | 新完整快照为 `bound`；schema 1 历史预览为 `legacy_unverified`。 |

`snapshot.manifest_sha256` 与 `snapshot.artifacts` 描述已冻结的清单和文件。按实际清单下载 STL、GLB、索引、BREP、STEP、FCStd 及源码等，每项包含 `name`、`sha256`、`byte_length`、`media_type` 和 `download_url`。下载使用原字节，响应 ETag 为该文件摘要。STL 摘要与 BREP `geometry_sha256`、manifest 摘要是不同值。

多工件快照在 `geometry-index.json` 中声明有序的 `parts` 零件 ID 数组，顺序与 BREP 实体一致。`cad_identity.part_id` 仍标识整份装配。每条面或边引用使用实际所属零件的 `part_id`，其余身份字段与整份装配一致。API 派生零件清单和各自的面、边名称空间。省略 `parts` 的单工件归档继续从原身份派生引用。各 Viewer 的显隐不进入预览、审批或切片请求。

同一 CAD `model_uid + part_id + preview_id` 在整个数据库中不能绑定不同的完整身份或原始 manifest 摘要。重复导入相同包可生成新 API UUID；修改包后复用原 CAD preview ID 返回 `422 snapshot_mismatch`，即使换到另一个会话也一样。

旧预览返回 `binding_status: "legacy_unverified"`、`cad_identity: null`、`snapshot: null`；原 STL、元数据和标注保持可读，`resolve` 返回 `409 unbound_preview`。新绑定预览不能使用未绑定历史预览作 CAD 基准，不会将旧数据冒认为已验证的完整快照。

## HTTP 端点

[项目与会话目录](project-sessions.md)说明 `/v1/projects`、项目内会话、未归属会话、UTC 活动时间、精确归档起点、分页和 `409 project_busy`。旧的 `POST /v1/sessions` 继续创建独立会话，项目内新增必须提供项目路径。

对话上传使用[当前会话的文件回执](#对话文件回执)。既有[单实体 STEP 会话导入](project-sessions.md#从单实体-step-开始只读会话)仅在 `--single-worker` 下通过 `PUT /v1/projects/{pid}/step-sessions/{submission_id}` 接收原始 `model/step` 字节。上限 512 KiB，15 秒接收超时。返回 202 或幂等重读的 200。同一路径 GET 查看、DELETE 取消。成员的 `step_import` 记录状态，成功后另有 `origin`。已启用 `step_import` 时，浏览器在回形针处提供单独的导入操作，须核对项目、提交 ID、文件摘要和长度后再给出新只读会话链接。普通发送仍只保存附件。普通会话和预览写接口仍不接受调用方自报的 `frozen_step` 快照，普通源码快照可附带 STEP 产物。

业务路径带 `/v1` 前缀，`GET /health` 返回 `{"status":"ok"}`。JSON 请求使用 `Content-Type: application/json`；请求结构见 [`src/contract.rs`](../src/contract.rs)，未知字段会被拒绝。

| 方法与路径 | 请求 / 返回 |
| --- | --- |
| `GET /v1/runtime` | [运行状态](#运行状态)。只读当前启动配置和浏览器授权，`Cache-Control: no-store`。 |
| `POST /v1/sessions` | `{}`；`201` 新会话，修订号为 `0`。 |
| `GET /v1/sessions/{id}` | 会话状态、当前执行、当前预览与当前检查点。 |
| `POST /v1/sessions/{id}/attempts` | `expected_input_revision`、`base_preview_id`、`goal`；`201` 执行及 `workspace_path`。 |
| `GET /v1/attempts/{id}` | 执行输入、状态与检查点。 |
| `POST /v1/attempts/{id}/checkpoint` | `input_revision`、`checkpoint`；返回更新后的执行。 |
| `POST /v1/attempts/{id}/replace-agent` | `input_revision`。为当前受管 Agent 创建接替尝试并终止旧容器，返回新尝试。 |
| `POST /v1/sessions/{sid}/attempts/{aid}/stop` | `{input_revision}`。[受管停止](#用户主动停止当前受管尝试)首次返回 `202`，重试读回清理状态。 |
| `POST /v1/attempts/{id}/resume` | `input_revision`。返回 `201` 和复制了检查点的新执行。 |
| `POST /v1/attempts/{id}/previews` | `input_revision`、完整 `snapshot`、可选 `complete`（默认 false）。返回 `201` 和冻结的预览。 |
| `GET /v1/sessions/{id}/previews` | 按创建顺序返回历史预览数组。 |
| `GET /v1/sessions/{id}/review-history` | 同一会话的 `status`、`attempts`、`previews` 和 `events`。`message_cursor` 是独立的最新已提交消息 ID，空会话为 0，用于发现未产生修订的文字消息。首屏从最近 12 次尝试起，附当前预览、对应基准和归档来源。用 `?before_revision=N` 向前读到 `before_revision:null`。另用 `?after=event_cursor` 向后追赶，最多 1000 条，`has_more_events` 表示还有增量。两个游标互斥。保留追问和手调受理身份，省略源码、工作目录和原始检查点。 |
| `GET /v1/previews/{id}` | 一个预览的元数据、绑定身份与资产清单。 |
| `GET /v1/previews/{id}/model.stl` | 原始 STL，`model/stl`；保留旧路径。 |
| `GET /v1/previews/{id}/model.glb` | 原始 GLB，`model/gltf-binary`。 |
| `GET /v1/previews/{id}/geometry-index.json` | 原始索引，`application/json`。 |
| `GET /v1/previews/{id}/artifacts/{name}` | 按完整名称下载归档字节；支持 `references/face.json`、`source/model.py` 等路径。 |
| `POST /v1/previews/{id}/resolve` | API `{preview_id,kind,entity_id}`；返回 `{api_reference,cad_reference,locator}`。只接受面或边。 |
| `POST /v1/previews/{id}/cad-review` | 按 API 预览 ID 对归档 BREP 做精确剖面、拾取方向、边环或测量查询。见[实时 CAD 查询](#实时-cad-查询)。 |
| `POST /v1/previews/{id}/annotations` | `{reference:{preview_id,kind,entity_id},text}`；`201` 带 ID 的标注。 |
| `GET /v1/previews/{id}/annotations` | 该预览的标注数组。 |
| `PUT /v1/sessions/{sid}/message-files/{fid}` | 暂存当前会话的一份文件，返回[文件回执](#对话文件回执)。 |
| `DELETE /v1/sessions/{sid}/message-files/{fid}` | 取消未发送的文件，包括在途上传。 |
| `GET /v1/sessions/{sid}/messages/{mid}/files/{fid}` | 仅下载该会话该条消息已绑定的原始字节。 |
| `POST /v1/sessions/{id}/messages` | 原子追加用户文字与选中附件；受管建模按[源码上下文](#普通消息的源码执行上下文)接受尝试。新建返回 `201`，同载荷重放返回 `200`。 |
| `GET /v1/sessions/{id}/messages/receipt/{submission_id}` | 按原会话和提交 UUID 核对已保存回执。返回原消息或 JSON `null`。后者只表示读取时尚无记录，原提交仍可能在途。只读、禁缓存，不重新受理。 |
| `GET /v1/sessions/{id}/messages?after=0` | 按消息 ID 递增读取最多 20 条用户消息及其冻结附件。 |
| `POST /v1/attempts/{id}/events` | `input_revision`、可空 `preview_id`、`message`；`201` 追加文字事件。 |
| `POST /v1/attempts/{attempt}/previews/{preview}/supplements` | 候选补充材料。首次返回 `201`，符合围栏的同载荷重试返回 `200` 与原事件。 |
| `GET /v1/previews/{preview}/supplements/{id}/asset` | 下载该预览补充项的归档 PNG 或精确剖面 JSON。 |
| `GET /v1/sessions/{id}/events?after=0` | 按递增 `id` 回放大于游标的事件，每次最多 1000 条。 |
| `POST /v1/attempts/{id}/finish` | `input_revision`、`outcome: "completed"` 或 `"failed"`；返回结束的执行。 |

标注支持 `part`、`face`、`edge`，必须在该版派生清单中存在。`resolve` 支持 `face`、`edge`，返回的 `cad_reference` 是原始完整引用，`locator` 是原始索引条目；不把同名面/边自动跨版重绑。请求的 API `preview_id` 必须与路径一致。

文字进度可在预览前发送，补充说明可在预览后绑定该执行的某份预览。事件类型为 `progress`、`supplement`，以及 API 产生的 `attempt_started`、`attempt_resumed`、`attempt_corrected`、`checkpoint`、`preview`、`attempt_finished`、`attempt_stop_requested`、`attempt_stop_recovery_ready`、`attempt_stop_cleanup`。保存最后收到的 ID 后，以 `after` 继续读取直至空数组。同一会话的事件 ID 不保证连续。随完整快照导入的剖面可以下载，实时 CAD 查询直接返回辅助结果。

### 运行状态

`GET /health` 只表示 API 存活。`GET /v1/runtime` 返回当次观察结果，不授予权限，也不代替实际请求的准入检查。浏览器仅在已解锁时携带现有 `X-Workbench-Access` 和可选的 `X-Provider-Version`。返回体不含地址、模型 ID、授权版本、路径、口令或 Key。

| 字段 | 含义 |
| --- | --- |
| `mode` | `projects` 项目调度栈、`managed` 宿主机受管栈、`queue` 独立 STEP 和复核栈、`review` 仅 CAD 复核、`api` 其他 API 组合。 |
| `model` | `disabled` 未挂载模型设置入口。`locked` 尚未解锁或口令无效，不披露是否已有配置。解锁后，`unconfigured` 尚未配置，`stale` 需要重新打开设置以取得当前授权，`configured` 当前授权有效。无法判断时为 `unknown`。 |
| `manager` | 仅项目栈检查。`reachable` 私有套接字能连接，`unreachable` 连接失败，400 ms 内未能判断为 `unknown`。其他模式为 `not_applicable`。 |
| `cad_review`、`step_import` | 布尔值，分别表示已配置 CAD 查询、已挂载独立 STEP 导入入口。 |
| `slicing` | `disabled` 未启用，`local` 服务端本机切片，`worker` 已配置独立 Worker 切片通道。 |
| `model_connection`、`slice_readiness` | 本接口均返回 `unknown`。不向模型发请求，不向切片 Worker 预约位置，也不启动 CAD 或项目容器。 |

### 会话事件流

三个只读入口沿用上述事件对象、会话访问控制和非负 `after` 游标。订阅先回放再等待新事件，空闲约 15 秒发一次心跳。

| GET 路径 | 传输 |
| --- | --- |
| `/v1/sessions/{id}/events/stream?after=N` | `application/x-ndjson`，每行一个 UTF-8 JSON，空行表示就绪或心跳。 |
| `/v1/sessions/{id}/events/ws?after=N` | WebSocket 升级，每条文本帧一个事件。校验浏览器 Origin 和公开 Host，心跳为 Ping/Pong，不接受业务写入。 |
| `/v1/sessions/{id}/events/sse?after=N` | `text/event-stream`，事件 ID 写入 `id`，对象写入 `data`。恢复取 `after` 和 `Last-Event-ID` 的较大值，心跳为注释。 |

序列化事件超过 32 KiB 时下发 `{"type":"refresh","session_id":"…","id":123}`，客户端从最后成功合入的游标 GET 补取，不能直接将通知 ID 当作已读。重连、切换传输只恢复读取。写入、停止和审批继续用现有 HTTP 接口，未确认的写回执沿用原处理方式。[订阅状态](state-machines.md#会话事件订阅)

#### 生成中的回复和工具

除已归档事件外，三种订阅可收到 `type: "model_live"`。这是一条可覆盖的快照，包含 `session_id`、`attempt_id`、`input_revision`、`phase`，以及可选 `text`（累计可见正文）和 `tool`（工具名）。它没有持久事件 ID，不推进 `after`，也不重置 SSE 的 Last-Event-ID。新订阅者可直接取得尚在生成的最新快照。普通 GET 历史不包含草稿。

| phase | 含义 |
| --- | --- |
| `thinking` | 正在请求本轮模型。 |
| `text` | 替换显示当前回复前缀。 |
| `preparing` | 模型正在准备工具调用，参数尚未获准执行。 |
| `running` | 宿主开始处理通过相应检查的工具请求。构建进度仍以执行器原有事件为准。 |
| `clear` | 清除这一尝试的临时内容。最终文字和工具回执从持久事件读取。 |

普通模型对话向已配置的 HTTPS Responses 端点请求 `stream: true`。仅处理与助手消息对应的可见文本增量和本轮声明的工具名。推理内容、函数参数增量、内部错误体不转发。只有 `response.completed` 中完整有效的结果能进入原决策链，截断或失败不提交半个调用。受管模型随单个工具调用给出的已完成说明以 `progress` 的 `stage: "model_comment"` 保存，不能充当内核测量。若上游直接返回完整 JSON，仍在同一次请求中解析，无自动重发。单个上游事件或非流式响应最多 256 KiB。流式预览最多显示 4096 个字符，最终结果按完整响应处理。活动帧保持链路存活，不传输推理文本。

### 原事件内的操作阶段观察

不新增追踪端点、事件总线或表。新普通消息实际接受为建模尝试时，API 在原 `attempt_started` / `attempt_corrected` 事件的同一未提交事务内补 `api_acceptance`（`api-message-admission/v1`）：以消息 `submission_id` 为 `operation_id`，带消息 ID、开始时间、耗时和固定 observer/scope。聊天不伪造建模准入；相同 HTTP 提交返回原回执，不重复写观察。该时长从已解码消息进入校验起，到准入记录、最终 COMMIT 前止，不包含请求传输、JSON 解码、COMMIT 完成或 Agent 启动。

受管源码 BuildSource 由服务端追加原 `progress {stage:"cad_build",cad_trace:...}`，绑定 attempt/revision、`build_id` 和可用的工具 call ID。三阶段为 `requested`、`finished`、`archived`；runner 观察可含创建回执中的完整容器 ID、状态/时长、清理确认与受限错误码。`archived` 只在实际归档成功后关联同 attempt 的 preview 与 source commit；`finished` 成功仍不等于归档成功。服务端收尾观察可记录到已失效旧 attempt，但不解除写入围栏、不发布几何或改变尝试状态；观察写入失败不改变构建/清理结果。

| 时长 | 测量边界 |
| --- | --- |
| `cad_trace.runner.elapsed_ms` | Docker attach CLI 已启动后，到输入/输出、退出、超时或取消被观察；不含此前 create 和之后清理，不是纯内核计算。 |
| `cad_trace.elapsed_ms` | 服务端 BuildSource 协调入口起的累计时长。requested 为 null；finished 包含 runner 收包与清理；archived 还包含结果核验和实际归档。 |

开始时间是记录方 wall clock，elapsed 来自其局部单调计时，整数毫秒向下取整，实测不足 1 ms 可为 0；缺失仍为 null / not_recorded。不能跨进程减时间戳或把嵌套阶段相加当作端到端/纯 CAD 内核耗时。旧 coordinator、未采本地工具时长的直接工作流、提前退出或未上报步骤不补造时长。

## 本机反馈快照

反馈是显式的本机 HTTP 记录与导出；工作台只在下述已有动作回调中报告，不采集通用浏览器遥测，也不是 Agent 工具或 GitHub issue。反馈不单独绑定 project ID；`workbench-sessions.json` 的项目显示名不参与权限或范围推导。操作环的容量覆盖当前 API 数据库，每次查询和导出只包含路径指定的一个 session。数据目录只是单机存储边界，不新增项目权限。

| 方法与路径 | 请求 / 返回 |
| --- | --- |
| `POST /v1/sessions/{sid}/feedback-actions` | `{submission_id,action}`，最多 2 KiB。校验引用属于该会话后记录，首次 `201`，仍保留的相同 UUID/载荷返回 `200`。 |
| `GET /v1/sessions/{sid}/feedback-actions` | 该会话仍保留的记录、字节数和已淘汰计数；不是全库动作列表。 |
| `POST /v1/sessions/{sid}/feedback` | 最多 64 KiB，选择已存操作与版本、填写期望/实际并显式选择证据。首次 `201` 返回冻结 manifest 与压缩包描述符；相同 UUID/载荷 `200` 读回原快照。 |
| `GET /v1/sessions/{sid}/feedback/{id}` | 原 manifest 与归档 SHA-256、长度、媒体类型、下载地址。 |
| `GET /v1/sessions/{sid}/feedback/{id}/bundle` | 核对已存压缩包 SHA-256 后下载 `feedback.tar.gz`，`application/gzip`，ETag 为该摘要。 |

动作枚举仅含 `preview_opened {preview_id}`、`slice_plate_opened {preview_id,slice_id,plate}`、`compared {before_preview_id,after_preview_id}`、`annotation_selected {annotation_id}`、`message_sent {message_id}`、`event_inspected {event_id}`。记录带服务端 sequence、时间和 `origin:"explicit_http_record"`，继续兼容直接 HTTP 调用与工作台回调；该字段不构成浏览器来源或真实手势的密码学证明。当前数据库全局最多保留 200 条且合计不超过 65,536 字节，超限按 sequence 淘汰最旧记录，保留每会话淘汰计数；被淘汰记录不再承担永久 UUID 去重。仍保留的 UUID 换载荷为 `409 action_submission_conflict`。

工作台报告三类既有动作：`preview_opened` 来自用户明确打开历史条目或对话预览卡的回调，先核对目标是已知、绑定正确的归档 preview；`annotation_selected` 来自几何标注保存完成并加入消息草稿，或用户明确定位已有标注，后者须通过引用核验与过期异步请求检查；`slice_plate_opened` 来自明确打开切片结果卡、并排打开或选择盘按钮。普通标签焦点、自动载入、轮询、刷新、切片层调整和未保存的几何拾取不报告；载荷仅含动作类型及必要既有身份，不加入文字、刀路或原始几何。

`slice_plate_opened.plate` 是从 1 开始的整数盘号。后端复用 `slicing::feedback_plate`，按指定 session、preview、slice 和盘核对同会话归属、已批准预览、`ready` 不可变切片归档、实际盘记录及资产摘要，不读取 latest；错版、错盘、跨会话或缺少可信归档均拒绝。它只追加动作，不确认切片、不入队、不改变既有归档。旧动作仍可读，但旧二进制不认识新枚举，不能承诺含新动作的库可降级读取。

Web 在上述明确打开回调中保存仅内存存在的目标意图，冻结 session/preview/slice/plate；只有同一目标的 `pathKey` 对应刀路经过摘要核验、真实 Canvas 就绪，且意图仍有效，才记录。后来的点击替换该标签的旧意图，标签隐藏或关闭取消未完成意图；重建页面不会恢复待发意图。发送前消费意图，异步旧结果不能为新盘或另一会话记账，迟到 POST 回应也不修改 Viewer。

发送时固定原 preview 的 session/ID，每次仅发一个带超时的同源一次性 POST，不等待回执来完成原操作，无重试、补发队列或动作环 GET 依赖。失败、额度拒绝和超时不阻塞原预览、标注或切片盘查看流程；超时也可能已由服务端持久化，因此只提供尽力记录。sequence 是服务端接收并写入的顺序，不能当作严格点击顺序。后端 200 条/65,536 字节环及数据目录反馈预算保持原合同。

创建反馈输入为 `{submission_id,event_id,preview_id,expected,actual,description?,message_id?,evidence?,slice_id?}`。`expected`、`actual` 必填，`description` 可选，单项最多 8192 UTF-8 字节。选定 event 必须属于该 session 的 attempt；preview 必须已归档，且只能是该 attempt 的基准或结果，不能仅凭同 session 任意配对。支持已有版本的 running、completed、failed 操作；尚无归档版本的纯启动/UI 问题不在本切面内。源消息仅按 `conversation_source_inputs.attempt_id` 精确绑定当前 attempt，不沿恢复或接替链回溯。可选 `message_id` 必须等于这一绑定；无绑定时 manifest 的 `origin_message_status` 为 `not_available`，显式指定不匹配消息返回 `422`。

`evidence` 最多 4 项且不可重复：`{kind:"message_attachment",message_id,attachment_id}` 或 `{kind:"supplement",preview_id,supplement_id}`。它们必须已存在且属于同一 session；可以明确引用旧 preview，导出仍保留旧身份，不重绑为反馈选定版本。不接受上传字节、调用方路径或 URL。当前消息没有用户图片上传，图片只复用显式选择、已归档且规范化的 supplement PNG；核对事件、描述符、摘要、长度及 PNG 限制，不做 OCR。剖面只投影已存精确结果的身份、平面、状态、摘要和计数，不重新运行 CAD，也不导出绘图坐标或相机。

包内固定文件为 `manifest.json`、`feedback.json`、`version.json`、`actions.json`、`messages.json`、`events.json`、`process.json`，另有被选证据的 `evidence/0001.json` 等及需要的 PNG。消息最多 100 条、事件最多 200 条，每类完整 JSON 不超过 256 KiB：优先保留所选事件与已绑定源消息，再从最新记录取有界窗口，按完整行从旧到新导出；报告高水位、省略数量与锚点保留状态。解析已存 payload 后只投影允许的可见字段与类型化工具观察；目标、检查点源码、模型内部推理、原始工具输出、环境和未选证据不写入包。`version.json` 带归档身份、manifest 摘要、源码 commit、STL 摘要/长度和受限数值参数，不含源码或模型二进制。可选 slice 必须属于该 preview 的批准归档，只记录已存计划/状态/凭证；未选时明确不采集工艺预设，不切片。

可见文本先应用 `declared-credential-patterns/v1` 声明模式过滤，再按 UTF-8 边界截断；参数键名也过滤，声明凭据赋值模式覆盖键与等号间的空白及 CR/LF。manifest 记录过滤、截断和省略统计。这不是完整秘密检测，图片内容没有 OCR 审查。生成包使用现成 GNU `/usr/bin/tar` 与 gzip、固定成员名、私有临时目录和清空的子进程环境，不读取调用方文件。未压缩归档总量上限 8 MiB，包含 tar 头与填充；manifest 列出其他成员摘要，自身由 HTTP 回执的完整压缩包摘要覆盖。

创建在同一 SQLite 事务内冻结读取截止位置、内容、manifest 与压缩字节；后续消息和环淘汰不改变原包。不匹配引用为 `422 invalid_reference`；参数/容量无效为 `422 bad_input`，HTTP body 超限为 `413`；反馈 UUID 换载荷为 `409 feedback_conflict`，归档摘要异常为 `409 feedback_archive_mismatch`，本机 tar/gzip 不可用为 `503 feedback_archive_unavailable`。缺失或跨 session 查询不到的反馈为 `404`。这些路由的成功及错误响应均带 `no-store` / `nosniff`，Agent 私有 socket 不开放这些入口。[对应 API 契约](api-contract.md)

### 冻结所选操作的阶段关联

新一次性反馈和新 capture 的 `events.json.operation_trace` 使用 `feedback-operation-trace/v1`，只在捕获事务内读取一次：选中 event 定位精确 session/attempt/revision，以该会话当时事件高水位为含端点 cutoff。`agent_tools`、`cad_builds` 只含该 attempt/revision 的合法记录，不吸收同会话其他尝试或其他会话数据；缺失为 `not_recorded`，不从前后事件推算耗时，CAD `kernel_elapsed` 明确未记录。

`operation` 首先查精确消息绑定；只有唯一、合法的 `attempt_resumed.previous_attempt_id` 边才可沿同会话较小修订回溯，最多 8 条、拒绝环或歧义，仅关联根消息/API admission。纠偏、相邻事件和复制 goal 都不能替代这条边。此关联不改变原 `selection.origin_message_id` 的精确 attempt 语义，也不把前驱工具/CAD 合并进所选尝试。

按 ID 升序最多扫描 64 个带追踪字段的候选事件，投影最多 64 KiB；报告缺失、非法、截断及已观察起止覆盖，超字节限从末端省略，不把仅有 start 当成零时长。含 trace 的完整 `events.json` 仍最多 256 KiB，必要时去掉非锚点历史行并更新统计，保留选中事件。晚导出复用原冻结字节，既有 capture/包不回填；无数据库 schema 变化或新的公开追踪 API。

### 即时捕获、延后导出

原 `POST /feedback` 的一次性冻结及其 GET/download 保留。新增 capture 先固定问题发生时的上下文，用户可稍后填写描述并导出；没有可变草稿，也不要求捕获时已有归档版本。

| 方法与路径 | 请求 / 返回 |
| --- | --- |
| `POST /v1/sessions/{sid}/feedback-captures` | 最多 2 KiB，`{submission_id,event_id,attempt_id,message_id?,preview_id?,slice_id?}`；首次 `201`，相同 UUID/载荷 `200` 回读原 capture。 |
| `GET /v1/sessions/{sid}/feedback-captures/{id}` | `{id,session_id,manifest,manifest_sha256}`，核对已存 manifest 摘要。 |
| `POST /v1/sessions/{sid}/feedback-captures/{id}/export` | 最多 64 KiB，`{submission_id,expected,actual,description?,evidence?,body?,image_ids?}`；首次 `201` 返回原反馈格式的不可变包回执，同 UUID/载荷 `200` 回读。补充材料规则见下。 |
| `POST /v1/sessions/{sid}/feedback-captures/{id}/discard` | 最多 128 B，仅 `{}`。显式丢弃支持此策略且尚未导出的草稿；`200 {id,session_id,status:"discarded"}`，相同目标重试返回同一回执。 |

捕获必须显式指定同 session 内精确对应的 event 与 attempt。源消息仍只按当前 attempt 的持久绑定校验；preview 若提供，仍须是该操作已归档的 base/result。省略或传 null 不推断最近版本：`version.json` 为 `null`，`selection.preview_status` 在会话无 preview 记录时为 `not_archived`，已有记录但未选时为 `not_selected`；明确选定则为 `selected`。后续新增候选不会填补原 null。`slice_id` 只能随明确选中的归档 preview 提供。无归档操作可以捕获，但仍不能省略已存 event/attempt 来报告任意启动/UI 问题。

同一事务冻结已经净化的 `actions.json`、`messages.json`、`events.json`、`version.json`、`process.json` 字节和 `workbench-feedback-capture/v1` manifest。核心文件加 manifest 合计最多 1 MiB；manifest 记录文件摘要/长度及 `cutoff.messages_through`、`cutoff.events_through`，两者都是捕获时该会话的含端点高水位。历史窗口继续优先保留选定 event 与精确绑定源消息，再按原有行数/字节上限取最近完整记录。

延后导出复用原核心字节，不重新读取最新历史、动作、版本或工艺状态，也不允许调用方覆盖 selection。最多 4 项晚选证据仍须同 session：消息附件的消息 ID 不大于 `messages_through`，supplement 必须有不晚于 `events_through` 的对应持久事件，均继续核对旧身份和内容摘要。证据可以属于明确选中的旧版本；捕获后产生的证据拒绝。普通 API 的消息/事件只追加，但这些原表没有不可变 DB trigger；cutoff 不是抵抗直接 SQL 改写或替换数据库的保证。

导出沿用 `workbench-feedback/v1`，新增 `manifest.capture` 绑定原 capture ID、创建时间、manifest 摘要及核心文件描述符；最终 tar/gzip 仍最多 8 MiB。不同 submission 可为同 capture 生成不同描述的独立不可变包；导出 submission 与原 `/feedback` 共用该 session 的去重空间，换 capture 或载荷为 `409 feedback_conflict`。capture submission 换载荷为 `409 feedback_capture_conflict`；manifest 或首次导出时核心文件完整性不符为 `409 feedback_capture_mismatch`。其他引用、容量、body 与打包错误沿用原反馈错误码，所有成功/错误响应仍带 `no-store`/`nosniff`。

schema 10 新增 `feedback_captures`、`feedback_capture_files` 与不可变 UPDATE/DELETE 触发器；schema 13 仅为下述显式丢弃替换三个草稿 DELETE 守卫，UPDATE 仍禁止。1 MiB capture 和 8 MiB export 是单次上限；当前还受下方数据目录整体反馈预算约束，未实现后台 GC。该阶段的 UI/上传边界见[对应 API 契约](api-contract.md)，后续用户材料见下。

### 显式丢弃未导出草稿

只有新 capture 冻结的 `manifest.discard_policy:"explicit_unexported/v1"` 支持 discard；旧 capture 不回填该标识，包括已导出的旧 capture 均优先返回 `409 feedback_capture_legacy`。带新策略但已生成任何反馈包的 capture 返回 `409 feedback_capture_exported`。不存在或不属于路径 session 的 ID 返回 `404`，不会泄露另一会话的丢弃状态。关闭页面、刷新、其他请求失败或满额不触发自动丢弃；当前没有 Web 操作入口。显式 discard 的回执不可用时，不能据此判断未提交，可重试同一目标取得确定回执。

discard 在一个 IMMEDIATE 事务中先核验同 session 所有反馈包的真实 archive、manifest、成员及 capture 关联，再核算预算，保存仅含 `id/session_id/submission_id/request_sha256` 四项 TEXT 的不可变删除身份，删除该 capture 的图片、核心文件与 capture 行。不能证明包关联时拒绝，不把损坏包当成未导出；沿用 `409 feedback_archive_mismatch` 等已有完整性错误。export、上传与 discard 在原 SQLite 写事务间串行：先导出则不可丢弃，先丢弃则后续请求不可复活；无文件系统 unlink。

丢弃后同 session 的 GET、图片读取/上传、export 及原创建 UUID/同载荷重放返回 `410 feedback_capture_discarded`；原 UUID 换载荷仍是 `409 feedback_capture_conflict`。重复 discard 返回原 `200`，重启保持。schema 13 的删除身份也计入总体预算；满额或超额仍可显式回收，但未知计量返回 `503 feedback_storage_unavailable`，事务必须证明回收后的逻辑占用减少才提交。释放的是反馈逻辑内容额度，不保证 SQLite/WAL 文件缩小或安全擦除；已导出包、其他草稿及业务归档不删除。[对应 API 契约](api-contract.md)

### 成功切片的历史盘反馈

`POST /v1/sessions/{sid}/feedback-captures` 可额外提供 `plate_number`，是从 1 开始的明确盘号，必须同时提供 `slice_id` 和 `preview_id`。只接受该预览已批准且 `ready` 的切片作业；不要求打印确认，不新增确认或入队动作。原无盘号请求保持原有语义与去重摘要。schema 10 不变。

`attempt_id/event_id` 仍标识原 CAD 操作上下文，不能填写 slice ID：既有 `slice_jobs` 是独立执行域，没有 CAD attempt 或会话工具事件。manifest 的 selection 另记 `slice_execution_kind:"slice_job"`、`slice_id`、`plate_number`，经 `slice → approval → preview/session` 精确绑定，与 `version.json` 的源码 commit 一致。既不查询 latest，也不借别版归档补缺。

`process.json` 使用 `feedback-slice-plate/v1`：核对批准的 manifest/STL 实际字节、完整 receipt job、全部已归档资产摘要和长度，再核对唯一盘记录、固定 `plate_N` 资产名、盘输入中的 slice/approval/计划及输入摘要。导出只含选中盘计划、已有切片器估时/总用料/支撑摘要、slicer 版本、已归档有效配置白名单、预设来源摘要和相关资产描述符。`effective_config_scope:"whole_slice_job"` 表示有效配置属于整次切片；`support_used` 不证明孔内位置，`support_location` 明确为 `not_determined_by_plate_summary`。缺失可选字段为 null/unavailable，支撑单独用料无真实记录时不估算。不会读取当前安装预设，也不夹入完整 3MF、G-code、配置脚本或日志。

错误盘号、错版或跨会话归属为 `422 invalid_reference`；非 ready 为 `409 slice_not_ready`；必需回执/资产缺失或错配拒绝，不伪装成缺少可选统计。捕获后晚填导出直接复用冻结 process 字节，新切片、确认或新版都不改原包。一次 submission 改盘号仍是 capture 冲突。[对应 API 契约](api-contract.md)

### 晚填正文与用户显式图片

已冻结的 capture 可接收本机用户补充图片；图片与捕获的操作/会话核心分开，不推进 cutoff，不生成 Agent 事件。没有可变正文草稿或自动保存：正文在 export 请求中填写，形成独立不可变包，原 capture 和旧导出保持不变。

| 入口 | 合同 |
| --- | --- |
| `POST /v1/sessions/{sid}/feedback-captures/{id}/images` | 最多 3 MiB JSON，`{submission_id,alt,data_base64}`，无文件名、路径、URL 或自报媒体类型。首次 `201`；同 capture/UUID/内容 `200`，换内容 `409`。 |
| `GET /v1/sessions/{sid}/feedback-captures/{id}/images/{image_id}/asset` | 仅返回该会话/草稿的规范化 PNG；核对摘要/媒体/尺寸，复用 artifact 响应并带 `no-store`、`nosniff`、ETag。 |

沿用 preview supplement 的真实 PNG/JPEG 解码与重新编码：源文件及规范化 PNG 各最多 2 MiB，宽高各最多 2048 像素、解码分配最多 32 MiB。EXIF、文本及尾随原字节不复制，只保存新 PNG；不做 OCR，不保证图像像素没有敏感信息。每 capture 最多 4 张、合计最多 6 MiB 规范化字节，在事务中核对预算；未选图片保存在本机草稿附件中，**不会自动入包**。不支持动画语义或其他媒体格式。`alt` 非空且最多 256 UTF-8 字节，可见输出沿用凭据模式过滤。

export 可加 `image_ids:[UUID,...]`，至多 4 个且不得重复，只允许当前 capture 已上传图片；不接受其他草稿、其他会话或未知图片。旧 `evidence` 仍是截止位置内的历史受管证据，保持原归属/时间限制；新图片是用户主动的晚填材料，不冒充原历史。原数据模型没有独立 project ID，边界仍是当前 API 数据目录和精确 session/capture，不按 UI 项目名称借用附件。

可选 `body` 二选一：`{"format":"markdown","text":"## 预期\n只改选中的孔"}`；或 `{"format":"rich_text","blocks":[{"type":"paragraph","text":"实际结果与预期不符"}]}`。body 完整序列化 JSON 最多 16 KiB；结构化正文 1–64 块，每块非空且最多 4096 字节，类型仅 paragraph/heading/quote/code/bullet，拒绝未知字段。Markdown 不支持含 `<` 的原始 HTML、`![对应 API 契约](api-contract.md)

### 数据目录整体反馈写入预算

schema 12 加性保存一个管理员预算 `feedback_budget_settings`。新库或旧库首次升级默认 **64 MiB（67,108,864 字节）**；API 启动参数 `--feedback-storage-bytes N` 可显式保存正整数新值，省略时沿用已有值，重启不自动恢复默认。HTTP/Agent 请求不能指定预算；无新增公共管理 API。

计量覆盖当前数据目录所有会话的 `feedback_actions`、`feedback_action_stats`、`feedback_captures`、`feedback_capture_files`、`feedback_images`、`feedback_snapshots`、schema 13 的 `feedback_capture_discards` 和预算设置表。每个 TEXT 按实际 UTF-8 字节、BLOB 按实际字节、INTEGER 按 8 字节，再每行加 1024 字节额度。草稿 manifest/核心、图片本体/说明、已完成包的压缩字节和单存 manifest、保留的删除身份都计入，不信任字段里自报的 byte_length 或 manifest 摘要描述。每次写入从实际行重新核对，不维护可能漂移的已用量缓存。

五条既有反馈写入口在 `BEGIN IMMEDIATE` 事务内守住同一预算：一次性 `/feedback`、新 capture、capture export、图片上传和动作追加。新 capture/image/snapshot 在插入前计算完整待存行；动作环沿用原有淘汰机制，核对事务完成后的实际行与统计，拒绝时整个事务回滚，包括占位行、淘汰及 sequence。只在幂等检查后核预算，已存在的合法重试仍返回原结果，不为拒绝新增事件或错误材料。

超额返回 **507 `feedback_storage_full`**，消息包含已用量、本次检查的预留量和限额（满额早检可能只预留最少 1 字节，并非最终包大小）；计量结构、字段类型、版本或整数总量不能证明时返回 **503 `feedback_storage_unavailable`**，不假设为零。旧数据已超额或管理员把限制降到已用量以下时，新反馈写入被拒绝，已有草稿/图片/包仍按原入口读取、摘要核对和重试，不自动删除。已有 schema 12 或更新数据库的预算记录缺失时不重新填默认值；schema 13 升级仍只对版本低于 12 的库初始化预算，无覆盖配置可启动只读反馈，写入拒绝。

这是反馈持久内容的有界预算，**不是整个 SQLite 文件或文件系统的硬配额**。每行额度不等于实测索引/页/WAL 开销；打包临时目录沿用单包上限并自动收尾，模型/源码/切片、其他日志和非反馈业务不纳入。仍须给 SQLite/WAL 与临时空间留余量；本轮不模拟物理磁盘耗尽、不自动清理内容，也不新增后台任务。[对应 API 契约](api-contract.md)

### 本地 Issue 正文草稿

`POST /v1/sessions/{sid}/feedback/{id}/issue-draft` 只读一个已冻结反馈包，返回本机 Markdown 草稿，不批准或发送 issue。JSON body 最多 1024 字节，缺省请求为 `{}`；可选 `include_text` 是 `expected`、`actual`、`description`、`body` 的数组，最多 4 项且不可重复，拒绝未知字段或枚举。可选 `download` 默认 false。成功为 `200 text/markdown; charset=utf-8`，正文最多 96 KiB；`Content-Disposition` 为 inline 或 download=true 时的 attachment，文件名固定 `issue-draft.md`。成功与错误响应均带 `no-store`/`nosniff`。

入口按精确 session/snapshot 查找，先由不可变行回执核对压缩包长度不超过 8 MiB + 64 KiB，再读取包并核对已存 SHA；仅在内存中严格读取本服务固定成员的 USTAR/gzip，解压最多 8 MiB；拒绝非固定成员、重复名、链接/特殊成员、拼接 gzip 流和尾随数据，核对 manifest 与持久回执一致、完整成员集合及每项 SHA/长度/媒体类型。不会解压到调用方路径、调用外部解包程序，或从最新会话、文件、模型、日志、环境补缺。session 范围检查沿用现有本机 API 边界，不新增身份认证，也不证明调用者是文字作者。

缺省只输出固定白名单标签：所选事件类型、该事件记录的已知阶段、捕获时执行状态。未知值显示未记录；结构化错误类别与应用版本没有冻结记录，明确显示未记录，不从 failed 状态或自由文本推测原因。切片器版本仅接受已归档 `feedback-slice-plate/v1` 中的 Bambu Studio，版本严格为四组点分 ASCII 数字、每组 1–3 位；其余显示未记录或不在公开字段清单内。

默认不带用户文字，也不自动输出 ID、源码路径、摘要、预设/材料名、对话、动作明细、图片、日志或附件链接。只有 `include_text` 明确选中的已冻结用户字段进入正文：补充正文的 rich_text 仅投影各块文字，不恢复样式；文字再次经过既有声明凭据模式过滤，并置于比原文围栏更长的自适应代码围栏内，HTML、链接与图片语法均保持惰性文本。过滤不保证文字适合公开；显式选入的文字仍需用户审查，草稿不附私有诊断包。

选中但不存在的文字字段、重复/非法选择或输出超限为 `422 bad_input`；请求体超限为 `413`；反馈不存在或不属于路径 session 为 `404`；归档/manifest/成员损坏或绑定不一致为 `409 feedback_archive_mismatch`。生成草稿不持久化行、不改 schema 或反馈预算，不追加事件或材料。没有新 UI、GitHub/网络调用、模型、CAD 或切片行为。[对应 API 契约](api-contract.md)

## 候选补充材料

API 归档完整候选后，可按返回的 **API 预览 UUID** 逐项追加。预览和补充请求各自独立提交。请求有三个字段，分别为 `input_revision`、调用方生成的 UUID `submission_id` 和以下形状之一的 `material`。每次提交一项，候选未设附件槽位或总项数上限。

| `material.kind` | 其余字段 | 归档内容 |
| --- | --- | --- |
| `text` | `text`，非空，最多 32 KiB UTF-8 | 事件中的纯文本。 |
| `image` | `alt`，非空，最多 256 字节。 `data_base64` 为 PNG 或 JPEG 原始字节的标准 Base64。 | 解码并重新编码为静态 PNG。输入和归档 PNG 各限 2 MiB，单边限 2048 px。工作台标为示意图片。 |
| `section` | `title`，非空，最多 256 字节。 `origin_mm` 为三维 CAD 毫米坐标，`normal` 为非零法向。 | API 记录归一化的方向，并从该候选的归档 BREP 求截面，保存最多 4 MiB 的精确绘图 JSON。包含切面基、方向、坐标系、单位、模型身份、轮廓与交线 BREP 摘要。 |

例如，候选已归档为 `PREVIEW_B` 后，向以下路径发送请求。尝试与预览 ID 及修订号取自提交候选成功的回执，重试沿用同一 UUID。

```sh
curl -fsS "$API/v1/attempts/$ATTEMPT/previews/$PREVIEW_B/supplements" \
  -H 'Content-Type: application/json' \
  -d '{"input_revision":2,"submission_id":"df734263-6921-4ad3-9ae2-8a17558ab856","material":{"kind":"section","title":"穿过孔轴的剖面","origin_mm":[0,18,0],"normal":[0,-1,0]}}'
```

成功回传 `kind: "supplement"` 事件，顶层是 `id`（事件游标）、`session_id`、`attempt_id` 和 `preview_id`。 `payload.material` 带材料类型、提交 UUID 和相应说明。图片和剖面还带 `asset: {url, media_type, sha256, byte_length}`，剖面另带 `plane`。会话事件回放使用同一结构，旧版 `payload.message` 也可读。补充剖面读取归档资产，实时查询仍走独立接口。

请求体限 3 MiB，超限返回 `413`。JSON 不接受外部 URL、文件路径、SVG 或额外字段。错误预览或跨会话引用返回 `422 invalid_reference`。只有仍为当前且输入修订匹配的运行中或已完成尝试可写，失效后返回 `409 stale_attempt`。合法范围内同一提交 UUID 改内容或目标返回 `409 supplement_conflict`。CAD 未配置返回 `503 cad_unavailable`。处理失败不生成事件或附件。

事件和附件由同一事务提交。大图解码或剖切期间如果当前尝试改变，事务内再次核对围栏。候选及其不可变资产清单、审批、切片和队列保持原绑定。资产 URL 同时绑定预览和材料 UUID，错配或文字项返回 `404`。受管 Agent 可通过对应尝试的 Unix socket 提交，浏览器仍从普通会话 API 回放。

## 实时 CAD 查询

在仓库根目录使用装有 `cad_samples/requirements.txt` 的 Python 启动 `marker-api --cad-python .venv/bin/python`。当前预览和历史预览都可查询，只要其 `binding_status` 为 `bound`。路径绑定 API 预览 UUID，API 从自己的归档读取同版清单、几何索引与 BREP。请求坐标为右手 XYZ、Z 向上的 CAD 毫米坐标。法向和切线是无量纲的单位向量。

| `operation` | 请求字段 | `result` |
| --- | --- | --- |
| `section` | `section_id` 为非空稳定字符串（最多 128 字节），`revision` 为非负的 JavaScript 安全整数。`origin_mm` 和非零 `normal` 各有三个数。 | `cad-plane-section/v1`。沿用 `section_id`、`revision`，`plane` 返回归一化后的法向和二维坐标系。`edges` 包含真实曲线属性和 `display_polyline_uv_mm`。`isolated_points_mm` 给出孤立接触点。存在精确截线或接触点 BREP 时，`brep` 为 `{sha256,byte_length,data_base64}`，否则为 `null`。 |
| `comparison_section` | 同一切面字段，另含 `comparison_id`、实际 `part_id` 和 `side: "removed" \| "added"`；查询对象是候选已归档且绑定其实际基准的差异区域。 | 同一 `cad-plane-section/v1`，另含 `comparison`：比较 ID、part/side、报告与输入区域摘要、完整 before/after 身份。见[已归档 CAD 差异](#已归档-cad-差异)。 |
| `pick_direction` | `reference` 为该 API 预览的 `{preview_id,kind,entity_id}`，`kind` 取 `face` 或 `edge`。`point_mm` 有三个数，`max_distance_mm` 为正数。 | `cad-pick-direction/v1`。`resolved` 返回原生引用、输入和投影点、距离、单位 `direction` 与 `direction_kind`（`face_normal` 或 `edge_tangent`）。 |
| `edge_loops` | `edge` 和 `face` 都使用 API 引用，分别要求 `kind` 为 `edge` 或 `face`，至少提供一个。 | `cad-edge-loops/v1`。候选保留 `loop_id`、按环顺序的原生 CAD 边引用和相关面。只给面返回 `listed` 或 `not_found`。给出边后返回 `resolved`、`ambiguous` 或 `not_found`。按面限定可缩小共享边的候选。 |
| `measure_distance` | `points` 固定两个。每个点提交一个同版面或边 `reference`、CAD 坐标 `point_mm` 和正的 `max_distance_mm`。 | `cad-distance-measurement/v1`，`status:"measured"`。返回按请求顺序的两个原生引用、输入点、吸附点及每次吸附的 `snap_distance_mm`，以及吸附点之间的 `distance_mm`。 |
| `measure_gap` | `references` 为同一归档版本上两个不同的面或边，可跨工件。每项为 `{preview_id,kind,entity_id}`。 | `cad-element-gap/v1` 返回 `status:"measured"`、`units:"mm"`、按原顺序的原生 `references`、裁剪几何最短距离 `distance_mm` 与一对最近点 `points_mm`。不使用点击点或无限延伸的曲面。 |
| `measure_circle` | `edge` 是同版 CAD 边的 API 引用。 | `cad-circle-measurement/v1`。圆或圆弧返回 `measured`、`geometry_type:"CIRCLE"`、`closed`、`centre_mm`、`radius_mm`、`diameter_mm`。其他边返回 `unsupported` 和实际几何类型。 |

这些操作共用成功响应 `{preview_id,cad_identity,result}`。`preview_id` 是 API UUID，`cad_identity.preview_id` 是 producer 身份，`cad_identity.geometry_sha256` 是该预览完整模型的 BREP 摘要；区域剖面的实际输入另由 `result.comparison.region_sha256` 绑定。结果中的原生引用可用 `part_id/element_id` 生成 API `entity_id`，配上响应外层的 `preview_id`；差异区域不生成原模型面引用。

`plane.origin`、`horizontal_axis` 和 `vertical_axis` 原样来自 CAD worker。把 `display_polyline_uv_mm` 的 `(u,v)` 还原为模型空间点时，使用 `origin + u × horizontal_axis + v × vertical_axis`。U/V 是本次结果的传输坐标系，UI 相机的平移、缩放和朝向由调用方维护。当归一化法向跨过 `abs(normal.z) = 0.99` 时，参考轴会切换。例如 `normal = (sin θ, 0, cos θ)`，θ 从 8.10° 增至 8.12° 时，返回 U 轴会转 90°，模型截线仍随平面连续变化。需要跨次比较时，先还原到模型空间。

剖面 HTTP 200 的 `status` 为 `intersected`（有截线）、`coincident`（有重合平面面）、`empty`（无交集）或 `contact`（只有点接触）。失败返回非 2xx，响应带 `status: "error"`、`preview_id` 和 `{error:{code,message}}`，已成功解析的剖面请求还会回显 `section_id` 与 `revision`。JSON 解码失败走通用 `bad_input` 响应。用 `preview_id`、输入 BREP 摘要、`section_id` 与 `revision` 核对成功响应，只把仍匹配的结果应用到对应切面。换版或修改切面后，忽略先前请求的响应。切面修订是调用方的身份，服务端不保存或递增它。

| HTTP / 错误码 | 含义 |
| --- | --- |
| `422 bad_input` | 字段形状或取值无效，例如零法向。 |
| `422 invalid_reference` | 未知面边、引用种类错误或跨 API 预览。 |
| `422 pick_unresolved` | 拾取超距，或对应操作没有唯一可用的投影点。 |
| `409 unbound_preview`、`404 not_found` | 历史 STL 无 CAD 绑定，或指定预览不存在。 |
| `503 cad_unavailable`、`503 cad_busy` | CAD 进程未配置或启动失败，或两条并发查询已在运行。 |
| `502 cad_query_failed`、`504 cad_timeout` | CAD 进程或结果校验失败，或执行超过 30 秒。 |

附属结果直接随 HTTP 返回，不改写归档。

### 测量点和剖面读数

响应的长度单位为 `mm`。两点距离用内核在指定裁剪面或边上找到的唯一最近点计算。面引用要求投影落于面内，边引用可以吸附到端点。超距、多解或位于圆轴的拾取返回 `422 pick_unresolved`。未凑齐两个选择时没有距离读数，发送缺项请求会返回 `422 bad_input`。同版有效的非圆形边返回 HTTP 200 的 `unsupported`，没有半径或直径字段。圆弧的 `closed` 为 false，读数是该圆弧所在解析圆的直径。

剖面沿用当前 `section` 结果。保存本次 `preview_id`、`cad_identity`、`section_id` 和 `revision` 一起核对从哪个剖面选择几何。两点使用实际修剪曲线的 `start_mm`、`end_mm` 按需投影到当次平面，再得到毫米距离。圆直径用 `geometry_type == "CIRCLE"` 的 `radius_mm × 2`。椭圆只保留长、短半轴。剖面为空、只有孤立点接触或只有重合面的描述时，没有可选圆轮廓。展示折线用于绘制，像素长度和网格位置不参与精确读数。

## 对话文件回执

在对话框选取文件，点击发送或显式构建才上传。客户端在选择时固定当前会话 `sid` 和新的规范 UUID `fid`。切换会话后，迟到的结果只属于原草稿。替换选择要另取 UUID。服务端沿用可信单人边界，按路径会话及不可变项目成员关系隔离引用，不存在全局当前会话。

1. STEP 附件使用 `PUT /v1/sessions/{sid}/message-files/{fid}` 发送原始字节，带 `Content-Type: model/step` 及 `X-Content-SHA256` 小写十六进制摘要。仅核对传输、非空、长度和摘要，不解析内容或保证可转换。不接收文件路径、URL 或脚本指令。上限 1 MiB（1,048,576 字节），接收前检查声明长度，分块或无长度时也限制实际读取，15 秒超时，不接受内容编码。超时、超限、类型错误和摘要错误依次返回 408、413、415、422。
   可选 `X-File-Name-Base64` 为单个文件名的 UTF-8 字节经标准 Base64 编码。原名最多 255 字节，须有非空主名及 .step 或 .stp 后缀，大小写不限。路径、控制字符、双向文本控制符、非法编码或超长等不适用的名称按缺省处理。仅作显示和建议下载名，文件摘要只覆盖正文。
2. 首次 201 返回 `{session_id,file_id,version,sha256,byte_length,media_type}` 和可选 `display_name`，版本由 API 分配。同会话同 ID 同字节重放 200，保持首次回执的名称或缺省状态，不重写字节或延长有效期。换字节 409。每会话最多 16 份待发文件，合计最多 8 MiB。新增会超额则返回 409 `draft_files_full`，不挤掉已有草稿。满额时仍可重读原回执。取消、到期或绑定消息均释放暂存额度。已发送的历史文件不计入该额度。24 小时内可发送，超时不可绑定，下一次同会话成功上传时清除过期正文。
3. 未勾选就省略 `files`。移除时调用同路径 DELETE，重复取消仍为 204。取消先到也会保留 ID，使迟到或重放的 PUT 返回 410。已发文件不能取消，返回 409。取消清除逻辑正文，不承诺从 WAL 或备份物理擦除。
4. 向原会话 `POST /v1/sessions/{sid}/messages` 时将所选回执原样放入 `files: [receipt]`，普通标注照常放在 `attachments`，不传 `source_context`。可只发文件。当前每条限一份，连同几何附件共最多 16 项。版本、会话、摘要、长度、类型、显示名不匹配或回执失效均整条拒绝。每个文件只绑定一条消息。结果不明时用原消息 UUID 和完整载荷重试，勿改用新 UUID。
5. 原消息回执和分页历史含相同 `files`，无文件时省略，旧消息摘要不变。读取原字节使用上表中会话、消息 ID 和文件 ID 三者绑定的 GET，错误归属或未发返回 404。API 复核长度与摘要，按 `application/octet-stream` 附件下载，禁用嗅探及缓存。接收方再按回执校验。没有按文件 ID 单独列举、执行或导入的接口。

**只读导入 FCStd**。本机受管模式沿用附件 PUT、文件摘要、工作台口令及 UTF-8 文件名头。媒体类型为 `application/x-extension-fcstd`，后缀为 `.FCStd`，最多 1 MiB。尚无模型的空闲会话按下方相同的空目标与单回执提交 `file_action: "import_fcstd"`，返回 `source_dispatch.decision: "fcstd_import"`。导入不需要配置模型，普通发送只保存附件。成功后，根版的 `cad_identity.version` 为 `fcstd-frozen-v1`，`parameters.part_labels` 以工件 ID 对应显示名。`origin.FCStd` 与消息附件逐字节一致，源码提交为空。失败时保留原附件。

受管对话查看导入件时，普通消息绑定明确的 `base_preview_id`、为空的 `source_commit_id`、当前 `expected_input_revision` 及可选的同版标注。沿用 `fcstd_parameter` 受理回执。模型可查询标注、测量面边距离、核对两件干涉、直接回答或追问。几何检查使用归档 BREP，不创建新版本。

仅在归档的 `parameters.boxes` 含所有工件且所选标注均指向同一件时，模型可提交单项数值变更。每件提供 `Length`、`Width`、`Height`、`xyz_mm`，单位均为毫米。成功子版使用 `model.FCStd`，清单 `box_edit` 记录 CAD 父版、父档摘要、工件、字段和前后值。没有源码提交或补丁执行权限。

**明确从文件构建首版**。仅本机受管模式可在同一 PUT 上传 `text/x-python`，必须提供单个 `X-File-Name-Base64` 表示合法的单个 `.py` 文件名、正文摘要以及 `X-Workbench-Access`。附件保留原名，运行入口固定为 `model.py`，原名不作执行路径。最多 64 KiB（65,536 字节），不接受内容编码。不同类型不可复用同一文件 ID。暂存和普通消息不会执行附件。

构建时在消息 POST 仅用工作台口令授权，不传模型版本。提交 `file_action: "build_freecad"`、单个完整文件回执、`attachments: []` 和 `source_context: {"base_preview_id":null,"source_commit_id":null,"expected_input_revision":0}`。示例中的 0 表示初始修订。纯对话、失败或取消后仍可从文件开始，填实际的当前输入修订。会话须无模型、无其他保留起点且没有进行中的任务。文件动作的消息只含操作说明。输入框原有文字留在本地，待用户确认后再发送。事务内核对回执和原始字节并冻结 UTF-8 源码。新消息返回 201，`source_dispatch.decision` 为 `freecad_file`，后续按 `attempt_id` 查看构建结果。同提交同载荷重试返回 200，不再次启动构建。

**从本项目归档构建副本**。在[新会话选择来源](project-sessions.md#以本项目选定的源码版本新建会话)后，`source_copy.file` 作为同一 `build_freecad` 操作的唯一文件回执。该身份由 API 保留，不接收附件 PUT 或 DELETE，误用返回 409 `source_file_reserved`。首版必须与所选来源一致，否则返回 409 `source_start_required`。操作成功仍是 `freecad_file`，新会话里的归档和后续改模独立。单纯创建会话、查看来源或刷新页面不会构建。

## 对话消息与附件

`POST /v1/sessions/{id}/messages` 接收 `{submission_id,text,attachments,files?,file_action?,source_context?}`。客户端在发送时固定 UUID、文字、勾选附件和可选源码执行上下文。文字最多 32 KiB；空白文字需至少一个附件。每条最多 16 个附件，几何附件冻结数据合计最多 1 MiB。文件独立遵循[文件回执](#对话文件回执)限制。几何附件形状为 `{id,preview_id,source}`，ID 在当次提交内唯一，预览必须属于路径中的会话。

| `source.kind` | 输入与冻结记录 |
| --- | --- |
| `annotation` | 提交 `annotation_id` 和可选 `view`（原模型相机 `pose` 与拾取点 `point`）。面标注可附 `view.mesh_hit`，其中 `triangle` 为面内三角形编号，`weights` 为三个重心权重。API 在该版查找标注并按归档网格复算命中，回执含原标注文字和几何引用。有效命中另附 `display_hit`，只供定位。 |
| `edge_loop` | 提交 `loop_id`、该环的一条 API `edge_id`（`part_id/element_id`）和可选模型 `view`。API 重新解析 CAD 环候选，冻结匹配候选的完整引用。 |
| `section_contour` | 提交 `section_id`、`revision`、`name`、`plane`、`view`、`brep_sha256`、`edge_ordinal`。平面由模型坐标原点、单位法向和显示 U/V 轴组成，`view` 保存平移、缩放与翻向。API 按冻结平面重新验证截线 BREP 摘要和曲线序号，保存原截线显示数据供历史回放。可选的 `endpoint: "start" \| "end"` 引用同一条非闭合截线的内核端点，省略时继续引用整段截线。 |
| `view_ink` | `drawing` 为 `lasso` 或 `brush`。 `points` 为原画幅左上到右下的归一化 XY 点列，最多 1024 点。 `aspect` 为捕获时的宽高比。 `frame.kind = "model"` 提交 `pose` 和同版 `glb_sha256`。捕获时有隐藏零件可提交 `hidden_parts`，每个 ID 需来自该预览已校验的零件清单。历史回放沿用捕获时的显隐。 `frame.kind = "section"` 提交 `section_id`、`revision`、`name`、`plane`、`view` 和 `brep_sha256`。API 核对冻结 GLB 或重新验证同切面摘要，并随消息保存剖面显示数据。文字与箭头字段见下文。 |

`view_ink` 的 `drawing: "text"` 保存一个归一化位置和 1–2048 字节的非空 `text`。 `drawing: "arrow"` 保存两个不同位置，按起点、终点排列。两者可同时给出与点列一一对应的 `anchors`，`null` 槽表示画面坐标。全是画面坐标时省略 `anchors`。模型吸附发送 `{kind:"model",reference:{preview_id,kind,entity_id}}`，API 核对快照并将 `cad_reference` 加入回执。精确剖面吸附发送 `{kind:"section",edge_ordinal,endpoint?}`，API 以原修订的冻结截线核对曲线和端点，保留剖面自身的引用。关联几何和文字内容独立，回放直接使用保存的画面点列，文字按纯文本显示。

回执为 `{id,session_id,submission_id,role:"user",text,attachments,files?}`。相同会话和 UUID 重放同一载荷返回原回执。UUID 已用于其他内容时返回 `409 submission_conflict`。错误引用返回 `422 invalid_reference`；CAD 不可用、繁忙或超时沿用实时 CAD 查询错误码。提交全部成功才落库。历史读取无需调用 CAD worker。用户消息与 Agent 的进展事件分开存放。未传 `source_context` 的旧客户端仍只保存消息；受管建模规则见下节。

浏览器对结果不明的发送保留原 pending UUID、正文、附件与源码目标，明确重试仍发原载荷。历史 GET 展示已存消息不等于确认该 pending，不自动清除或重发；匹配 POST 回执才清除本次已接收且未改动的草稿项。可用 localStorage 中已保存的 pending 在刷新后仍沿此路径恢复；不承诺禁用存储、配额失败或写入前立即卸载。[对应 API 契约](api-contract.md)分别记录已提交后丢回执与未送达后的手动重试。

笔迹是画面坐标上的审查记录。回放用捕获宽高比同时缩放原模型或精确剖面及笔迹。模型和剖面身份由冻结资产绑定。

### 项目约定和通用偏好

受管入口提供 `POST /v1/projects/{pid}/model-context`。解锁后带上单个 `X-Workbench-Access`，不带 `X-Provider-Version`。读取和保存均不需要模型 Key，也不会触发模型请求。响应为 `Cache-Control: no-store`。

| 请求字段 | 行为 |
| --- | --- |
| `action: "read"` | 读取本项目约定、工作台通用偏好以及本项目是否启用它。 |
| `action: "save_project", revision, project_note, use_preferences` | 只更新本项目。约定最多 600 个 Unicode 字符，空串清除。通用偏好为空时不能启用。 |
| `action: "save_preferences", revision, preferences` | 只更新工作台通用偏好，最多 300 个 Unicode 字符。清空时撤销所有项目的引用，之后重新保存也不会自动启用。 |

三种操作返回同一结构 `{project_id, revision, project_note, use_preferences, preferences}`。`revision` 绑定项目及两部分设置内容，写入需带回读取值。冲突返回 409 `model_context_changed`，须重新读取。访问口令不符返回 403，未知项目返回 404，非法输入返回 422。项目目录、普通消息和未解锁接口不返回设置正文。

接受一条新的模型请求时，API 根据会话的真实成员关系在同一事务中读取有效默认值。模型输入按需附带 `design_defaults.project_note` 和 `design_defaults.preferences`，两者都空时整个字段省略。每次补答按新消息受理时的设置取值，仍受原追问的会话、版本、选区和模型代次约束。直接文件构建、只读 STEP、未启用模型的发送和未归属会话不携带默认值。

消息回执可包含 `source_dispatch.context_sources: {project_note: boolean, preferences: boolean}`，只说明本轮选入了哪些来源，不代表模型已执行或接受其中的要求。重试返回原回执。修改或清空设置不撤回已发送的内容，不重写历史消息或已归档资产。

### 普通消息的源码执行上下文

本机受管服务解锁后返回 `managed_source:true`。保存模型设置须显式授权 `share_source:true`。对话建模请求带 `X-Workbench-Access` 和 `X-Provider-Version`。对已有源码，发送选定预览返回的完整提交 ID。仅查看历史、刷新或打开切片复核不会自动选择目标。

```json
{
  "source_context": {
    "base_preview_id": "<用户明确选择的同会话归档预览 UUID>",
    "source_commit_id": "<该预览返回的完整源码 commit>",
    "expected_input_revision": 2
  }
}
```

受管模型模式下，两项均为 null 的纯文字仅在无归档起点、无预览的空白会话中进入首件规划。API 校验 `expected_input_revision`，复用 `POST /v1/sessions/{id}/messages` 的 `provider_source` 回执。模型收到本次文字，按权限附带项目约定、紧邻的已完成对话或已绑定的追问上下文。普通回答不构建，`ask({question})` 进入待补答，`create_and_build({engine, model_py})` 提交一份不超过 64 KiB（UTF-8）的 `model.py`。`freecad` 优先，`make_model(doc)` 返回关联原生可编辑尺寸的最终对象或具名对象列表。`cadquery` 沿用返回单实体 `cq.Shape` 的 `make_model(variant)`。工具没有路径、基准、运行程序或归档参数。

**受管对话的补答**　空白和选版正文均以 UTF-8 的 32 KiB 为限，内部引用按已冻结的标注与视图摘要绑定，不重复占用正文空间。问句同限，待答链文字总计最多 128 KiB，序列化后最多 1 MiB，超出时明确提示合并需求。`ask` 不构建。尝试查询返回 `state=awaiting_input` 与 `source_dialogue.{message_id,clarification}`，其中 `clarification` 含 `need=source_question` 和模型的原问句 `message`。下一条 `messages` 使用新 `submission_id`，沿用原来的 `base_preview_id` 与 `source_commit_id`（空白新建均为 null），`source_context.clarification_of` 填提问尝试 ID，`expected_input_revision` 填该次输入修订。不同时提交 `correction_of`。勾选的同版新标注追加到原顺序末尾。仅文字补答可传空 `attachments`，由宿主沿用原标注。另发新要求省略 `clarification_of`。

普通消息在受理事务中绑定同会话紧邻的上一轮。仅限同一模型设置代次且选版一致时的最终回复，或用户本次明确选定的上一轮建模结果。`previous_turn` 按需包含上一轮输入修订、来源版本、用户文字和回复或结果修订，文字各限 2048 个 UTF-8 字节，截断时给出 `truncated`。不传旧附件、源码、流式草稿、失败记录，不为纠偏另找版本。补答保留原问题绑定的引用。

紧邻轮是同版纯文字问答时，`previous_turn.earlier_requests` 可再带按时间排序的至多 3 条 `{turn,user}`。仅沿受理时绑定的连续完成轮，限定同一会话、模型设置代次、预览与源码提交。更早的内容只取用户原文，不取回复、工具结果、标注或授权。数组序列化后最多 1024 个 UTF-8 字节，从近到远取整条，遇到超限、附件、补答、纠偏、构建或中间插入的仅保存消息即停止。没有符合条件的要求时省略字段。历史只帮助理解，不用于确定当前目标或授予修改权限。

服务端先查幂等回执，再核对当前提问和设置代次。SQLite 每个会话只保留当前问题、原选区对应的观察、必要测量和最后源码窗口的位置。凭据只在内存，重启后先配置原服务和模型。恢复资格使用规范化 Base URL 和模型 ID 的联合摘要，不记录 Key 或 Key 摘要。

`POST /v1/sessions/{id}/questions/{attempt_id}/resume` 需要工作台口令与当前设置代次请求头。发 `{"action":"status"}`，返回 `session_id`、`attempt_id` 和 `status`。同代可答为 `ready`，重启或重新保存后服务与模型匹配时为 `authorization_required`，仅用户明确操作再发 `{"action":"authorize"}` 恢复这一问。接口不发送消息、不调用模型或 CAD。清空配置、更换服务或模型、问题被替代或目标不符为 `stale`。实际发送时再次校验原消息、版本、提交、修订与勾选顺序，未授权的续答报 `409 source_clarification_stale`。浏览器无需重发源码片段或模型历史。

受理补答只占用原问题。若补答失败、没有新预览、会话仍在这次失败且当前预览未变化，`status.recoverable_question_id` 指向原问题。`source_dialogue.clarification_of` 将失败的答复记录关联至该问题。对原问题的 `status` 与 `authorize` 请求都要带 `expected_input_revision`，值取失败后的当前会话修订。重新发出时仍指定原 `clarification_of`、原目标与当前修订，使用新提交 ID。旧提交 ID 只返回原回执。成功、转为新问题、另发任务或主动停止会消费原恢复点。再次失败需重新授权。

API 冻结 `managed-source-root/v1` 检查点，协调 Agent 在本次尝试目录写入源码并调用私有 `build-source`。API 对照已接受消息、会话、修订及完整源码，沿用无挂载的 CAD runner。首次预览的 `base_preview_id` 与 Git 父提交均为 null，CAD 的 `model_uid` 由会话给出。根版可继续作为已有源码编辑的明确基准。原生版本的 CAD 身份标记为 `managed-freecad-v1`，保留 `model.FCStd`。清单中的 `native` 绑定原生文件摘要、重开后导出的 BREP 摘要、结果特征和原生可编辑尺寸。归档缺项即失败。

原生 FreeCAD 隔离进程的诊断只接受不超过 128 字节的结构化回执。模型输入 `build_error` 含类别、阶段及可核对的位置。模型沿用 `read_source`、`patch_and_build`、`ask` 与普通回复，失败草稿禁用几何工具。只有有效构建可产生预览。补丁按已读片段定位，续改时还核对上一补丁的写入范围。[工具与诊断](agent-tools.md)

受管源码的 `patch_and_build` 接受同一文件的 1–64 处精确替换，替换前后文本合计最多 64 KiB，每处原文须在一个可见片段内唯一定位，且在该文件中唯一。构建后，项目 Worker 可继续观察已校验草稿并提出下一次修改。期间采用同一尝试、输入修订和原始父版。仅最终结果写入 `previews` 和源码提交。模型正文在 `progress` 的 `stage=model_reply`、`build_review=reply`，复核调用中断时标记 `build_review=incomplete`。`GET /v1/attempts/{id}` 与 `review-history` 都将绑定到同会话、同尝试、同修订及归档预览的复核结果投影到 `attempt.build_review`。字段缺失时不可推断模型已确认。`state=completed` 只表示执行已结束，模型复核中断时 `attempt_finished.outcome=review_incomplete`。如果后续修改未能通过，`build_review=draft` 标出本轮保留的最近有效稿，`draft` 为该稿序号。其源码、几何和测量均来自这一稿。完成回执为 `draft`，若模型同时追问则保持 `awaiting_input` 和追问绑定。一次尝试最多形成一个对话预览。

普通追问继续沿用原目标。若 `source_dialogue.clarification.after_build_preview_id` 存在，回答的 `base_preview_id` 必须等于该 ID，`source_commit_id` 必须是同会话、同尝试、同修订的对应源码提交。数据型 FCStd 副本保持 `fcstd_parameter` 和空提交，另核对父子归档、文件摘要及原始参数目标。起始选区为空，只接受这个预览的新标注。继续使用原 `clarification_of` 和问题授权。

多件修改提案保存在 `source_dialogue.clarification.edit_scope`。`parts` 和 `add` 分别是原版修改件与追加件的有序名称数组。补答时仅在用户明确勾选后原样提交为 `source_context.approved_scope`，并带原 `clarification_of`、预览、源码提交和输入修订。缺少勾选的补答只能澄清或重新提议，文字同意不授予权限。换版、名单不一致或没有对应提案时拒绝授权。一次授权只覆盖同一补答及其内部修订，重试沿用冻结请求。多件或新增件的预览事件 `source_edit.part_changes` 按顺序记录 `part_id`、`type`（`modified` 或 `added`）和 `added_mm3`、`removed_mm3`。新增件计整件体积。

受管原生续改可在同一 `source_context` 下勾选 `annotation`、`edge_loop`、`section_contour` 或 `view_ink`。整圈只占一个编号，补答追加新标注不会重排。轮廓与端点只提供所选剖面的局部几何，笔迹只作画面位置提示，两者不能单独授权选择多件中的改动对象，也不会撤销单件源码版本原有的编辑权限。API 核对消息、提交与几何索引。模型按冻结顺序看到从 1 开始的 `picks`，通过 `inspect_pick` 查询局部几何。无显式多件授权且参考多件时，模型须传 `target_pick` 指明唯一改动件，由服务端校验并冻结，客户端不能直接写入。目标唯一时宿主自动绑定。明确确认 `approved_scope` 的补答按该范围执行，不再传 `target_pick`。选区跨版或无法解析时不请求模型、不发补丁。涉及至少两件时可从勾选的工件或 `inspect_model` 已核验的同版清单指定一对计算交集和最小间隙。查清单不改变可编辑范围。`measurement.volume_mm3` 为实体交集体积，`minimum_gap_mm` 为非负距离，未求出距离时为 null。API 的 `progress` 事件保留 `measured_preview_id` 和 `measurement`。后续模型请求只接收后者，模型可继续读取、追问或提交修改。见[工具契约](agent-tools.md#受管对话的工具粒度)。

受管对话可按需对同版两个不同面或边调用 `measure_gap`。宿主把标注编号还原为已核验的原生引用，调用与浏览器相同的 `cad-review`。每次实测写入 `progress` 事件的 `payload.measured_preview_id` 和 `payload.measurement`，后者含 `tool`、`ok`、`revision`、`picks`、`distance_mm`、`points_mm`。模型通过 `gaps` 读取最近五条实测回执，补答沿用原编号。重复请求同一对时复用已知值，不再计算。单独测量不产生子版。

受管 FreeCAD 续改可在 `source_context.correction_of` 指定同会话已完成修改的预览 ID。`base_preview_id` 和 `source_commit_id` 必须指向该候选的原父版，`expected_input_revision` 仍按发送时的会话填写。API 从已接受记录读取原请求和引用，当前消息只写用户补充。新结果是同父的独立子版。`preview` 事件的 `payload.source_edit` 分列模型自述 `model_intent`、核定的父版与目标工件、几何差异的增减体积（mm³）。缺项不推断。

原生续改沿用所选提交的引擎。模型按需读取的窗口可附 `read.lengths_mm`，键为 `对象名.属性名`，值来自该次 Git 提交内的 `parameters.json`。此映射仅供理解原件，不能直接写入。子版须通过同一原生归档校验，几何差异绑定该次选定的父版。

Web 发送时从用户明确选择的 Viewer 解析版本。待构建、无效或失败的草稿不能用旧图形代为提交。差异、历史笔迹、截线回放和补充材料均不成为编辑目标。API 不从 `current_preview_id` 或附件猜测基准。

查看旧附件只显示原引用，保留独立选择且仍打开的编辑 Viewer；用户明确点击历史版本或其普通标签则选择该版。关闭目标会明确清除选择，初始化、刷新或关闭后的自动焦点不会静默选择另一个旧标签。没有显式选择时，待答消息只能从当前可编辑 Viewer 恢复与原冻结预览/commit 完全相同的追问目标；未完成草稿不能触发此回退。整个上下文进入提交摘要与重试快照，切版不会改写已发载荷。可选 `clarification_of` 为当前待答的消息源码尝试 ID，未提供时省略。

受管建模的 `source_dispatch.status` 为 `accepted` 时，消息、附件、尝试及关联在同一事务接受，修订加一。`decision:"provider_source"` 标记模型源码决策。按 `attempt_id` 查询该次受理。普通答复或测量不会生成模型版本。`disabled` 或 `no_action` 表示只保存消息，不启动建模。

首发返回 `201`，相同 UUID 与相同内容重发返回 `200` 及原消息、原结果；不会按新的配置、焦点或当前修订重新分类，不新建尝试。原结果若指向尚未由监督器接管的 running 尝试，启用的监督器可跟随该同一尝试；完成或正在受管的尝试不重复启动。这一行为不代表任意 API 中断后的完整恢复保证。未传上下文的请求保持旧回执形状。

已有源码目标无法核验或提交不符时分别返回 `422 source_unavailable` 或 `422 source_target_mismatch`。跨会话引用返回 `422 invalid_reference`。修订过期、会话正在执行或清理、追问过期分别返回 `409 revision_conflict`、`409 agent_busy`、`409 source_clarification_stale`。这些拒绝回滚整条消息与执行，不留下只保存未执行的半次接收。

## 已归档 CAD 差异

Compare 只读取与明确父版绑定的候选归档差异。缺报告时不推断几何是否变化，不向旧预览补写差异。

工作台从候选 `snapshot.artifacts` 下载 `diff/diff.json` 与清单指向的 `diff/removed/model.glb` 或 `diff/added/model.glb`。这是原有的按预览归档下载接口。差异清单提供 `cad-geometric-diff/v1`、`before`、`after`、内核确认的区域及其体积、包围盒与资产摘要。阅读方按会话的 `base_preview_id` 解析基准，将清单的两个 CAD 身份与两份冻结预览核对。空 `changes` 表示内核没有检出区域变化；缺少清单表示未提供差异证据。 多工件清单以已归档工件 ID 标记每条变更，区域路径使用 `diff/<change_id>/<side>/model.glb`；区域 GLB 同时绑定变更与工件。每一版都必须有对应工件引用。

区域 GLB 由候选的归档资产 URL 下载。浏览器核对字节数与 SHA-256，并检查区域 GLB 内的增删方向、基准和候选 CAD 身份及坐标系。剖面对两个版本使用相同的 `cad-review` 参数。容器、SQLite 和 HTTP 路由由已有契约提供。

`comparison_section` 保留既有 `cad-part-comparison/v1` 多件绑定，并为受支持的根级单件 legacy 报告增加受限兼容：`comparison_id = legacy-diff:<原始 diff/diff.json 的 SHA-256>:solid-difference-1`。这个 ID 是只读查询绑定，不写回报告。before 必须匹配候选持久 `base_preview_id` 指向的完整身份，after 匹配候选本身，实际根级部件相同，且报告只有唯一受支持 change；没有多件 `parts` 不靠伪补清单解决。所选侧必须有已归档区域，API 与 CAD 解析器核对报告/manifest 的区域路径、摘要和长度，拒绝错误摘要、未知/重复 change、错部件、空侧或混装字节。

区域查询只读取对应的 `diff/removed/model.brep` 或 `diff/added/model.brep`，不重算布尔差，不替换为两份完整模型。成功响应同时绑定输入区域摘要与本次切面的截线 BREP 摘要，二者不能互换。普通 `section` 仍查询完整模型；Web 保留 legacy `difference-region` GLB 校验，将它与区域查询绑定区分，不伪装成多件 GLB。接口、DTO、存储和冻结归档不变；此次是既有操作接受报告类型的受限语义扩展。[对应 API 契约](api-contract.md) · [对应 API 契约](api-contract.md)

旧 legacy GLB 若省略 `part_id`，只读查询可由两版相同的唯一根部件和报告确认身份；显式空值或错误部件仍拒绝。新参数候选的严格收包校验不因此放宽。legacy 查询绑定错误统一返回 `422 bad_input`，没有修改缺报告旧候选或为其生成新差异。

## 版本化手调参数

`GET /v1/previews/{id}/editable-parameters` 返回 `preview_id`、`profile`、`manual_rebuild_available` 与 `parameters`。API 只解析[已声明的源码参数](agent-tools.md#显式声明的源码参数)，核对 Git 与冻结资产。缺少有效声明时参数列表为空。读取参数不授予修改权限。

下列写操作限 managed，须提供 `X-Workbench-Access` 工作台口令。只接受服务端为该版声明的字段和符合范围及步进的有限数值。API 按绑定的旧值生成精确补丁，走与对话相同的隔离源码构建，不请求模型。

| 请求 | 请求体 |
| --- | --- |
| `POST /v1/sessions/{id}/parameter-edits` | `{submission_id?,expected_input_revision,base_preview_id,parameter:{parameter_id,value}}`。基准必须属于空闲的目标会话且已声明该参数。 |
| `POST /v1/attempts/{id}/correct-parameters` | `{submission_id?,input_revision,parameter:{parameter_id,value}}`。路径引用当前运行的手调尝试，继续使用它的原基准。 |

工作台为每次手调或纠偏生成独立的 `submission_id`（小写、带连字符的非零 UUID，格式非法返回 `422 bad_input`）。首次受理返回 `201` 和新尝试。尝试和 `acceptance_event.payload` 都回显该 ID。相同 ID、入口、路径目标和参数请求重放返回 `200` 与首次受理时的完整回执，即使任务已撤回、完成或已有后继。改动任一绑定字段返回 `409 submission_conflict`。省略 ID 的旧请求仍走原修订校验。查询当前状态用 `GET /v1/attempts/{id}`。

手调尝试的响应及查询包含 `parameter_edit: {parameter_id,value,result_preview_id}`。运行、失败和被接替时结果 ID 为空。成功时结果和同一 `input_revision` 的 GLB/BREP 在一个事务归档。校验候选的生成参数与当前目标，拒绝不匹配结果或缺少候选的完成请求，返回 `422 parameter_snapshot_mismatch`。纠偏使用已有 `attempt_corrected` 事件、写入围栏和旧容器清理流程。Agent 的构建进度仍是会话运行事件，手调流程无须创建对话消息或标注。

工作台用按预览读取的声明显示范围和步进。用户在参数草稿输入后停顿，或按 Enter 提交。客户端按提交 ID、接收事件、尝试 ID、输入修订、基准和目标值核对回执，只采用仍属于当前输入的完成尝试。一次成功切换后，草稿模型、精确剖面和导航器均用该 `result_preview_id`。历史视图仍读取各自原有的预览 ID。查阅同一快照的 CAD 响应仍须核对查询自身的切面 ID 和修订。响应不确定时先查询会话和尝试，保留原请求供显式重试。构建失败时保留上次成功结果。模型审批、切片确认和队列仍按原快照 ID 查阅，新候选需单独审批、切片与确认。

## 显式单 Worker 领取契约

已完成且结算的旧建模记录可在 `GET /v1/attempts/{id}` 返回 `archived_worker_build:true`。该字段只标识归档来源，不触发任务或授予写权限。

以下内部接口只为单 Worker 的 STEP 导入服务。专用工作网络内固定一个 Worker 身份，不接受跨任务或跨修订替换。预约本身不允许执行。

| 请求 | 输入与响应 |
| --- | --- |
| `POST /v1/worker/jobs/claim` | `{worker_id}`。首次调用固定整个 Store 的 owner。无任务返回 `{job:null,resumed:false}`。新预约返回 `job.state="reserved"` 和 `resumed:false`。重领返回原任务和 `resumed:true`，保留当前阶段。 |
| `POST /v1/worker/jobs/{id}/confirm` | `{worker_id,input_revision,journal_id}`。Worker 持久化预约后才能发送。API 核对 owner、原任务、当前修订和 running 状态，绑定唯一日志 UUID。成功返回 `{job,journal_id}`，其中 `job.state="claimed"`。在当前尝试仍运行时，以同一日志重试返回相同授权。 |
| `GET /v1/worker/jobs/{id}?worker_id=<UUID>` | 返回 `{job}`，只允许原 owner 读取。查询和重领都不返回 `journal_id`。 |
| `POST /v1/worker/jobs/{id}/complete` | `{worker_id,input_revision}`。原 owner、原 revision 且 attempt 为 `completed`、`failed` 或 `superseded` 才可结算，包括确认前已取消的预约。返回 `{job,released:true}`，重复结算保持原结果。该请求不能发布候选或结束 running 尝试。 |

STEP 专用 job 增加 `step={project_id, session_id, attempt_id, sha256, byte_length}`，`base_preview_id=null`，修订固定为 1。Worker 使用 `claim={worker_id,input_revision,step}` 原样回传绑定。两个 POST 都要求该 Worker 已取得原任务的执行授权。仅预约时均返回 `409 step_claim_mismatch`。API 同时核对项目归属、摘要、长度、当前修订和运行状态。

| 请求 | 输入与响应 |
| --- | --- |
| `POST /v1/worker/jobs/{id}/step-input` | 请求体为 claim，最多 1 KiB。返回 `{data_base64}`，Worker 必须复核字节数和 SHA-256。 |
| `POST /v1/worker/jobs/{id}/step-result` | 成功提交 `{outcome:"ready",claim,snapshot}`，失败提交 `{outcome:"failed",claim}`，最多 12 MiB。返回当前导入回执。与通用完成接口分开，之后仍需按原协议结算。 |

专用 snapshot 使用原 `cad-sample-snapshot/v1` 校验，`source_files={}`，清单来源为 `{kind:"frozen_step",path:"origin.step",sha256,byte_length,read_only:true}`。除四项必需几何产物外只允许 `origin.step`，必须与暂存输入逐字节一致。API 在发布事务内再次检查领取和尝试资格。通用候选、检查点、进度和完成写入不能代替 STEP 结算前的结果提交。全部专用响应设为 `no-store`。Worker UUID 依旧只标识本机归属。

API 与 Worker 必须配对升级。Worker 在独立卷原子写入并同步 `active.json` 和父目录，收到匹配的确认后才进入执行阶段。丢失确认回执时只用原预约日志重试。日志进入 `claimed` 或更晚阶段后重启仅对账。API 已授权却缺失日志时一直阻止新启动和结算。详见[领取状态机](state-machines.md#显式单-worker-的持久领取)。

## 事务、限制与错误

开始新尝试先比较 `expected_input_revision`。每次 Agent 写入在 SQLite 事务内核对当前执行 ID 和输入修订号；预览、检查点、结束还要求 `running`，文字允许在仍为当前的 `completed` 执行上追加。新快照校验后，CAD 基准关联、所有字节、预览、当前指针和事件在同一事务提交。旧执行晚到不能覆盖新版或已归档资产。

直到新预览事务提交才移动当前指针。对支持 `submission_id` 的请求，结果不明时只重发相同提交和相同载荷。缺少幂等键的写入应先核实原会话、预览和事件。

`POST /v1/attempts/{id}/resume` 用于已停掉的 Agent，由操作者提交旧执行的 `input_revision`。API 在事务内验证该执行仍是当前 `running` 尝试并且存在检查点。API 把原目标、基准和检查点复制到新 ID，分配新目录，递增修订号并使旧尝试失效。原候选指针保持指向上次成功归档的预览。事件 `attempt_resumed` 的 `payload.previous_attempt_id` 指向被接替的尝试。原执行已结束、已被接替或修订不匹配时返回 `409 stale_attempt`，无检查点时返回 `409 no_checkpoint`。如果响应丢失，读取会话的当前执行以判断接替是否成功。

成功提交预览时传 `"complete":true`，可在归档资产、更新当前指针和追加 `preview` 事件的同一事务内终结执行，并追加 `attempt_finished`。该执行随后处于 `completed`，会话为 `idle`。这让 Agent 的最后一次发布只有完整提交或未提交两种可观察结果。省略 `complete` 时仍允许继续追加预览。

| 限制 | 上限 |
| --- | --- |
| HTTP 请求体 | 12 MiB |
| 全部解码文件（含 manifest、源码） | 8 MiB、128 个文件 |
| 一般资产文件 | 4 MiB；STL 另限 2 MiB |
| manifest / geometry-index | 128 KiB / 1 MiB |
| 源码文件 | 512 KiB/文件；`model.py` 另限 262144 字节 |
| goal / 标注 text / message | 各 32768 字节，不能只有空白 |

资产名称为安全的 ASCII 相对路径，不接受绝对路径、`..` 或 URL。文件直接以 base64 字节传入，API 不读取调用方指定的宿主机路径。

错误体为 `{"error":{"code":"...","message":"..."}}`：

| 状态 / 错误码 | 含义 |
| --- | --- |
| `409 revision_conflict` | 创建执行时输入修订号过期。 |
| `409 stale_attempt` | 执行不再有资格写入或被接替。 |
| `409 no_checkpoint` | 当前尝试尚无可复制的检查点。 |
| `409 unbound_preview` | 历史预览没有 CAD 快照绑定，不能解析。 |
| `422 snapshot_mismatch` | 文件摘要/集合、索引身份、GLB 映射或 CAD 基准不一致。 |
| `422 invalid_snapshot` | 不支持的 profile、结构、路径、格式或快照大小。 |
| `422 invalid_model` | STL 几何载荷无效。 |
| `422 invalid_reference` | 预览归属、API 引用 ID 或局部引用无效。 |
| `422 bad_input` | 旧的分离载荷、未知字段、空值或不符合请求结构。 |
| `400` / `413` / `415 bad_input` | JSON/游标语法、HTTP 大小上限、内容类型错误。 |
| `404 not_found` | 资源或该预览中的资产不存在。 |

## 受管理的 Agent

受管 Agent 只接收当前尝试的冻结输入。独立 Unix socket 限定尝试和明确的基准，`POST /v1/attempts/{id}/build-source` 仅供本次构建。API 核对输入与修订，调度无网络、无宿主目录挂载的隔离 CAD runner，并校验输出后归档。越权路径返回 `403 agent_scope`。

### 用户主动停止当前受管尝试

`POST /v1/sessions/{sid}/attempts/{aid}/stop` 只接收 `{"input_revision":N}`，绑定明确的会话、尝试和原修订；不按会话当前指针替换请求中的尝试。首次接受返回 `202`：

```json
{
  "session_id": "原会话 UUID",
  "attempt_id": "被停止的尝试 UUID",
  "input_revision": 3,
  "status": "accepted",
  "cleanup": "pending",
  "request_event_id": 42,
  "cleanup_event_id": null
}
```

示例 ID 仅说明形状。接受事务先将尝试标记为既有 `failed`、会话置为 `idle`，写入 `attempt_finished {outcome:"failed"}` 和单次 `attempt_stop_requested {input_revision:N,reason:"user_stop"}`。输入修订、检查点和已归档预览保持原值，失败状态立即撤销旧写入资格。之后监督器设置停止中的准入屏障，清理本尝试 Agent 与独立 CAD；数据库 idle 不等于进程已停止。

没有新增 GET 端点。用相同 sid/aid/revision 重复 POST 读回原接受回执：清理未完成仍为 `202` / `cleanup:"pending"`；持久记录清理结果后为 `200` / `cleanup:"cleaned"` 或 `"blocked"`，并返回对应 `cleanup_event_id`。`status` 始终是 `accepted`，`request_event_id` 不变。`200 blocked` 表示已读到受阻结果，不代表资源已清理。清理事件为 `attempt_stop_cleanup {status:"cleaned"|"blocked"}`；同一结果不重复追加。已接受请求优先回放，即使同会话已有后继尝试，也不修改、停止或重试启动后继。

只有持久写入 `cleaned` 后才释放该会话的受管准入占位。已排队但尚未启动的目标同样要等前驱清理屏障，再结算停止；不能因该目标没有容器而忽略前驱。启动结果无法确认或清理失败记为 `blocked`，继续拒绝该会话的新受管目标，包括空会话首件。

API 只为已确认 Agent 启动、已关闭私有 socket、实际执行与停止目标一致且 CAD scope 已关闭并成功排空的停止，持久写入内部 `attempt_stop_recovery_ready` 事件，再按该证明的完整 CID 删除 Agent，确认移除并再次核对 daemon 后写原 `cleaned` 回执。证明阶段任何身份、daemon 或存储错误均保留 blocked，不按名称兜底为成功。事件 payload 为 `schema:"managed-stop-recovery/v1"`、原 `request_event_id` / `input_revision`、数据根 owner 摘要、Docker `daemon_id`、完整 `agent_container_id` 和 `cad_scope:"drained"`；事件信封绑定原 session/attempt。它不等于清理完成，也不能由 HTTP 客户端或 Agent 提交；不改变 stop 请求或回执形状。

同目录重启持有受管锁，在原 current failed / session idle 围栏下核对唯一、完整的上述证据、同一 owner/daemon 和精确容器 ID。若该 ID 仍存在，须先核对归属并确认移除；若已不存在，须完成精确 ID 查询，且启动清理前观察到的本 owner 容器不能有同 attempt 的额外容器等反证。通过后才追加原停止的 `attempt_stop_cleanup {status:"cleaned"}` 并释放该会话，不创建后继或自动 resume。缺证据、旧版本未记录证据、排队前驱、启动/排空不明、daemon 改变或绑定矛盾时继续 `blocked`，重建准入占位；不回填证据，空容器列表本身仍不能证明完成，也没有人工强制解除的新接口。[运行与恢复边界](architecture.md)

| HTTP / 错误码 | 含义 |
| --- | --- |
| `422 invalid_reference` | 尝试不属于路径中的会话。 |
| `409 stale_attempt` | 修订错误、未受理停止的旧尝试已非当前，或它已 completed/failed。 |
| `409 agent_not_managed` | 当前尝试没有对应受管占位。 |
| `409 agent_busy` | 首次请求遇到 blocked/stopping 占位；已接受的同一停止请求仍优先回放。 |
| `503 agents_disabled` | API 未配置受管监督器。 |

最终归档与停止竞争同一写入围栏：`complete:true` 的归档先完成，停止返回 `409 stale_attempt`，不撤销已完成版本；停止先提交，旧检查点、进展和归档被拒绝。已归档中间预览但尝试仍 running 时可以停止，该预览保持可读。

停止不自动 resume，也不把保留检查点变成新的执行许可。待清理完成后，用户通过既有消息或参数入口提交新要求，重新绑定明确的已归档基准、源码 commit 与本轮附件；不继承失败尝试的追问或未归档补丁。此入口属于应用控制，不在 Agent 私有 socket 中开放。受管模式没有前端停止控件。普通消息不会解析为停止指令。[运行与恢复边界](architecture.md)

## M3 · 模型审批、切片作业与确认

在可信本机运行 `marker-api --bambu-studio PATH --bambu-profiles DIR`，两项同时配置。PATH 是已安装的 Bambu Studio CLI，DIR 是同一发行版的 `resources/profiles/BBL`。Python 3 适配器由 API 启动。未配置时新切片返回 `503 slicer_disabled`，审批、已受理请求的回执重放、历史读取及确认仍可用。Agent 的受限 socket 无权访问这些新入口。

| 方法和路径 | 请求与结果 |
| --- | --- |
| `GET /v1/previews/{id}/print-parts` | 核对该预览的清单、毫米单位、几何索引和二进制 STL。返回 `preview_id`、`manifest_sha256`、`model_stl_sha256`、`units:"mm"`、`parts:[{part_id,part_stl_sha256,triangle_count}]`。每件按索引中的面顺序拼接原三角记录，只重写三角数。单件返回空列表。查询不会审批、重建或切片。 |
| `POST /v1/previews/{id}/approve` | 传 `{"manifest_sha256":"<已查看的快照摘要>"}`，返回 `200` 和 `id`、`preview_id`、`manifest_sha256`、`model_stl_sha256`。重复同一审批返回原记录。未绑定的旧数据或摘要不符返回 `409 preview_mismatch`。 |
| `POST /v1/model-approvals/{id}/slices` | 审批 ID 必须已存在。传下列提交 UUID、预设、摆放及支撑配置。首次受理与同一请求重放都返回 `202` 和原受理回执，含 `submission_id`、`presets`、`job: {slice_id, approval, plan}`、`state: "running"`。其他新作业占用切片槽时返回 `503 slice_busy`。 |
| `GET /v1/sessions/{sid}/slices?limit=100&after=<UUID>` | 只读该会话的 `ready` 切片目录，返回 `{"items":[{"slice_id":"…","preview_id":"…","session_id":"…"}],"next_after":"…"}`。`after` 可省略；无下一页时 `next_after` 为 null。通过审批关联到同会话预览，不返回其他会话、日志或刀路。 |
| `GET /v1/sessions/{sid}/slice-jobs` | 只读当前会话的切片任务，按同样的 UUID 游标分页。支持 `limit`、`after`、`project_id` 和 `include_ready`。默认返回全部状态，设 `include_ready=false` 只读运行中和失败项。返回 `items` 与 `next_after`。 |
| `GET /v1/sessions/{sid}/slice-jobs/{slice_id}` | 读取单个任务的当前状态，可传 `project_id`。不属于该会话或指定项目时返回 404。 |
| `GET /v1/slices/{id}` | `running` 可轮询。只有 `ready` 才返回 `receipt`、`result`、`confirm_with` 和 `confirmation`。已归档前 `confirm_with` 不出现，首次确认前 `confirmation` 为 null。失败返回 `failed` 和 `failure.code`，有诊断时附 `failure.log_url`。 |
| `GET /v1/slices/{id}/artifacts/{name}` | 读取 API 原始归档字节和 SHA-256 ETag。成功作业的 `receipt.json` 提供文件清单。文件缺失返回 `404 not_found`，归档文件字节与摘要不符返回 `409 slice_mismatch`。 |
| `POST /v1/slices/{id}/confirm` | 传查看该结果时保留的 `confirm_with`。成功返回 `200` 和 `id`、`slice_id`、`receipt_sha256`。相同请求可重复，返回原确认。未就绪返回 `409 slice_not_ready`，身份、排序、摘要或归档不符返回 `409 slice_mismatch`。 |

切片目录 `limit` 默认 100，允许 1–1000；`after` 是排他的 slice UUID 游标，按 UUID 字符串升序分页，**不是创建或完成时间顺序**。非法范围或 UUID 为 `422 bad_input`，查询格式/未知字段为 `400 bad_input`，不存在的会话为 `404 not_found`；响应使用既有 `no-store` 边界。每次恢复或重新加载必须从第一页开始，不能把上次最后游标当作增量尾读位置：较小 UUID 的作业可能稍后才变为 ready。目录只返回身份引用，不证明完整归档或审批字节已通过核验；打开仍通过原 `readSlice`、receipt 与资产摘要校验后才显示 Canvas。没有新 schema、迁移或事件，也不返回路径、日志、刀路或凭据。

两个 `slice-jobs` 入口均返回 `Cache-Control: no-store`。每行包含 `project_id`（未归属时为 null）、`session_id`、`preview_id`、`input_revision`、`slice_id`、`state` 和 `failure_code`。状态取 `running`、`failed` 或 `ready`，仅公开 `slice_worker_failed` 和 `slice_interrupted` 两种失败代码，其余为 null。无效游标或超出范围的页长返回 422，未知查询字段返回 400。指定项目时校验会话归属，单项查询也核对任务归属。读任务不会创建审批、重发请求或更新反馈。

Web 先按会话读取未就绪任务，再读取原 `ready` 目录，按切片 ID 去重。两次扫描之间完成的同版任务以归档为准。任务必须匹配当前会话已绑定的预览。浏览器仅轮询已发现的运行项，手动刷新会重新从第一页读取。读取失败时显示错误，本地缓存仅用于触发刷新和排序。提交响应丢失时，原标签读一次任务列表并保留本次提交编号。列表不会替代受理回执，也不会主动打开刀路或记录查看动作。仅在用户明确打开并完成归档和盘的核验后记录 `slice_plate_opened`。

切片请求示例。每个盘摆放一个同版已审批模型实例，包含归档中的全部工件，最多两盘，顺序即 3MF 盘号。中心坐标以各盘的局部毫米 XY 表示，默认 `upright`，也可绕 X 翻转 180°，实例最低点贴床。API 关闭切片器自动摆放和定向，逐盘比对导出 3MF 中的模型网格、变换及盘身份，单独校验实际首层足迹。实际模型或足迹越界、工件错配或刀路错盘时拒绝归档，诊断写入日志。机型、材料、层高及床板固定为 H2C 0.4 mm、Bambu PETG Basic、0.20 mm Standard 和 Textured PEI Plate。每次明确给出支撑开关。

```json
{
  "submission_id": "1be8b916-0b61-446c-a6c3-4c9e8c8d6839",
  "presets": {
    "machine": "Bambu Lab H2C 0.4 nozzle",
    "filament": "Bambu PETG Basic @BBL H2C 0.4 nozzle",
    "process": "0.20mm Standard @BBL H2C",
    "bed": "Textured PEI Plate"
  },
  "plates": [
    {"center_mm":[100,110]},
    {"center_mm":[104,130],"orientation":"flipped_x"}
  ],
  "enable_support": false
}
```

多件版本可在每盘增加 `part_id`，如 `[{"center_mm":[100,110],"part_id":"Body"},{"center_mm":[104,130],"part_id":"Cover"}]`。名称必须来自本次审批的 `print-parts`。所有盘均省略即整模，每盘一件时每盘都要选，可重复同件。不得传 null、其他版独有工件或由客户端填写 `part_stl_sha256`。API 从不可变归档提取毫米网格，原子保存每盘 `part_id` 与 `part_stl_sha256`。两者均出现在 `job.plan.plates`、`plate_N-input.json` 的 `placement` 及 `slicer_observations.plates`。换工件与换摆放一样须用新提交号。整模沿用既有回执字段。

每次明确发起切片生成一个新的 `submission_id`（小写带连字符的 UUID）。若 202 丢失，用原审批 ID 和原请求重发。API 在该数据目录的全部切片提交中按 UUID 查找，命中后核对原审批、预设、支撑、盘数、盘序、坐标及朝向。省略 `orientation` 等同于 `upright`，省略 `presets` 等同于上面的固定组合。换审批或更改这些值返回 `409 slice_submission_conflict`。首次提交不支持的预设、非法 UUID（包括显式 null）或未知字段返回 `422 bad_input`。兼容旧客户端省略 `submission_id`，每次受理仍创建新作业，回执只有 `job` 和 `state`，无法按请求去重。

回执的 `running` 表示受理时状态。按原 `job.slice_id` 读取 `GET /v1/slices/{id}` 获取当前状态及最终归档。即使作业已完成、失败或重启后标为中断，重放也不再预约 Worker。首次未获预约的 `503` 不写回执，可用原 UUID 重试。Web 用同源标签页的 `sessionStorage` 暂存未核对的提交编号，刷新后需要用户选回原版和原配置再点击提交。换标签页、关闭标签页或清除存储后不保证恢复该编号。工作台不自动重发、确认或入队。

`result` 是 API 的同次作业凭证，`receipt.sha256` 基于下载的 `receipt.json` 原字节。凭证绑定作业 ID、审批、源 STL/manifest 和摆放计划，并给出文件名到 `{sha256,byte_length}` 的映射。每盘 `observed_model_bbox_mm` 为从导出模型网格和摆放变换核对的盘内 XY 边界。`observed_bbox_mm` 保留原字段含义，记录盘回执中该对象的首层足迹。实际输出含 `sliced.3mf`、每盘独立 G-code、摆放、导出的实际配置、切片器报告、版本与日志。输入含每盘清单 `plate_N-input.json`、本次纯模型 `input.3mf`、解析继承后的三份 JSON 和预设源文件摘要。原 STL 和 manifest 通过审批的 `preview_id` 从预览资产入口下载。

`result.slicer_observations.plates` 中，每盘给出估时（秒）、总用料（克）、支撑使用情况、能核实的支撑用料（克）和切片器警告。指标含 `value`、`status`、`source`，缺少可靠数据时使用 `{"value":null,"status":"unavailable","source":"…"}`。本版切片器报告使用支撑，但不提供经核实的支撑专用质量。报告明确无支撑时，支撑质量记录为 0。时间和质量是切片估算。

确认请求严格匹配凭证摘要、归档 3MF 摘要和按盘号排序的 G-code 摘要。不接收文件上传。客户端可先下载核对自己查看的字节，再回传所保留的三个字段。有效配置、CAD 版本、各盘输入和原始输出通过收据绑定。API 在写确认事务中重新读取并计算归档摘要，拒绝替换包、旧结果和损坏的归档。

```json
{
  "receipt_sha256": "<下载的 receipt.json 摘要>",
  "sliced_3mf_sha256": "<下载的 sliced.3mf 摘要>",
  "plate_gcode_sha256": ["<第 1 盘摘要>", "<第 2 盘摘要>"]
}
```

切片进程或归档验证失败时进入 `failed / slice_worker_failed`。启用切片的 API 重启时把仍处于 `running` 的旧作业标记为 `failed / slice_interrupted`。可从同一个审批创建新作业。旧作业没有可确认输出。这里的确认操作只记录切片对应的审查决定。[历史切片记录](m3-slice-validation.md)。

## M4 · 本机待打印队列

队列是单机可信客户端接口。浏览或操作已有切片归档无需启用 Bambu Studio。入队是切片确认之后的独立请求。客户端只提交这三个字段，产物、配置、宿主机路径和文件 URL 不能由请求指定。

```json
{
  "slice_id":"<已审查的切片 UUID>",
  "confirmation_id":"<确认端点返回的 id>",
  "receipt_sha256":"<该确认的 receipt_sha256>"
}
```

| 方法和路径 | 成功结果 |
| --- | --- |
| `POST /v1/print-queue` | 核对该切片、明确确认和凭证，校验完整归档，首次返回 `201` 和队列对象。相同确认的并发请求和后续重试返回 `200` 与原项，包括已取消项。 |
| `GET /v1/print-queue?after=0&limit=10` | 返回 `{"items":[…],"next_after":null}`。按入队 `sequence` 升序，包含历史。若还有下一页，`next_after` 给出当前页末尾的 `sequence`。默认从 0 开始，每页 10 条，可设 1–20 条。 |
| `GET /v1/print-queue/{id}` | 返回指定队列对象，读取时重新核对归档完整性。 |
| `POST /v1/print-queue/{id}/cancel` | 发送空对象 `{}`。返回原项及首次取消时间。重复取消返回同一历史，已阻塞的条目也可取消。 |
| `GET /v1/print-queue/{id}/artifacts/{name}` | 从同一切片归档下载凭证清单中的原始文件，包括 3MF、逐盘 G-code、有效配置、输入和诊断。响应含 SHA-256 ETag。队列端点使用 `Cache-Control: no-store`，每次下载都重新核对完整归档。已取消项的健康归档仍可下载。 |

队列对象返回 `id`、`sequence`、`created_at`、`cancelled_at`、`state`、`printable`、`archive`、`binding` 和 `artifact_base_url`。时间为 UTC。 `binding` 含：

- `selection` 的切片、明确确认 ID 和凭证 SHA-256。
- 本机模型的 `model_uid`、`session_id` 和 CAD 版本身份 `cad_identity`。
- `approval` 的审批和预览 ID、源 manifest 及 STL 摘要。
- `effective_config_sha256` 和 `artifacts` 清单。清单记录凭证与每个原始归档文件的 `sha256` 和 `byte_length`，由客户端把名称接到 `artifact_base_url` 下载。

`archive` 给出 `status` 和 `error`。归档一致时为 `verified` 和 null，未取消项显示 `pending`、`printable:true`。发现缺失、内容损坏或错配后，列表及单项仍返回记录，未取消项显示 `blocked`、`printable:false` 和 `archive.status:"unavailable"`。其中 `error` 含 `code:"queue_archive_unavailable"` 和原因。恢复原始归档字节并通过校验后，未取消项可重新显示 `pending`。取消状态始终为 `cancelled`、`printable:false`，仍反映归档错误。对异常归档发起下载或提交入队重试时返回 `409 queue_archive_unavailable`，HTTP 不会从其他作业补文件。一次确认最多一条队列项，取消后要再排队需新切片和新确认。

其他错误包括已知切片未经明确确认（`409 queue_slice_unconfirmed`），确认 ID 或凭证摘要和指定切片不符（`409 queue_confirmation_mismatch`），未知切片、队列项或清单外文件（`404 not_found`）。无效分页范围、未知请求字段返回 `bad_input`。`printable` 仅为本机待打印归档就绪状态。[历史队列记录](m4-queue-validation.md)。

工作台从队列复核只使用 GET。单项必须匹配已选择的队列 ID、序号及完整 `binding`。客户端按冻结的审批核对来源预览和源码版本，按原切片和确认核对回执，通过队列文件地址读取配置与指定盘 G-code。校验失败时清空刀路并允许重试原项，不切换到当前候选。

## 预览源码 Git 版本

完整快照通过验证、当前尝试仍具备写权限后，API 为带有受管源码的新候选归档 Git commit。预览成功响应与之后的预览查询返回 `source_commit_id`。它是本地 Git 的完整对象 ID，由 API 生成；普通消息的可选 `source_context` 回传已读取的值用于校验，不创建或指定任意 commit。顶层 `model_uid` 来自会话，仍与 producer 的 CAD 身份分开。Git 使用明确基准已有的登记 commit 作为父节点。较早的预览缺少登记时省略 `source_commit_id`。

`GET /v1/previews/{id}/source-version` 返回 `preview_id` 和 `source`。已登记的 `source` 包含 `model_uid`、`source_commit_id`、可空的 `parent_commit_id` 及文件清单，每项给出 Git 相对路径、`sha256` 和 `byte_length`。API 核对 Git 引用、父提交及冻结字节。未登记的早期预览、无源码 FCStd 和只读 STEP 预览返回 `source: null`。STEP 的 `source_python` 为空字符串，无 `source_commit_id`。未知预览返回 `404 not_found`，已登记的 Git 源缺失或损坏返回 `503 source_git_unavailable`，读取不缓存。写入 Git 失败同样返回 `503 source_git_unavailable`，候选、事件、当前指针及本次提交附带的完成状态均未生效。

## 本地正式发布

在切片明确确认后，向 `POST /v1/sessions/{id}/releases` 提交选定的冻结 CAD 与切片身份。请求中的摘要为十六进制 SHA-256，与该预览 manifest、切片确认及凭证一致。

```json
{
  "semver": "1.0.0",
  "preview_id": "<冻结 CAD 预览 UUID>",
  "manifest_sha256": "<选中预览的 manifest 摘要>",
  "slice_id": "<同一预览的切片 UUID>",
  "confirmation_id": "<该切片的明确确认 UUID>",
  "receipt_sha256": "<已确认的凭证摘要>",
  "sliced_3mf_sha256": "<凭证中 3MF 摘要>"
}
```

| 方法和路径 | 成功结果 |
| --- | --- |
| `POST /v1/sessions/{id}/releases` | 首次成功返回 `201` 与正式发布记录，相同版本和绑定通过重校验后返回 `200` 与原记录。 |
| `GET /v1/releases?before=&limit=20` | 跨会话按 `sequence` 降序读取 `{"items":[…],"next_before":null}`。第一页省略 `before`。下一页使用上一页返回的正整数 `next_before`。`limit` 默认 20，可设 1–50。 |
| `GET /v1/releases/{id}` | 读取指定正式发布记录。 |
| `GET /v1/releases/{id}/3mf` | 在同一读取事务内核对来源及完整切片归档，再按 `marker-<SemVer>.3mf` 提供原始 3MF。返回 SHA-256 ETag。 |

正式记录含 `id`、`sequence`、`semver`、`preview_id`、`confirmation_id`、UTC `created_at`、`binding` 和 `download_url`。`binding` 冻结 `session_id`、请求的 `selection`、`approval`、`cad_identity`、`source_bundle_sha256`、`source_commit_id` 和 `model_3mf` 清单项。源 commit 由 API 从选定冻结预览查出并核对，客户端不可传入。SemVer 使用完整有效字符串作为本机唯一键，包含用户填写的预发布与构建标识。所有发布响应标记 `Cache-Control: no-store`。

升级前已存在的正式记录保留可空的 `source_commit_id`，仍可读回、幂等重试或下载。对未记录源 commit 的历史候选创建新发布返回 `409 release_source_unrecorded`。新发布与下载校验所登记的 Git 内容，缺失或损坏使用 `409 release_archive_unavailable`。 [历史源码 Git 记录](cad-source-git-validation.md)

已占用的 SemVer 对不同绑定返回 `409 release_version_conflict`。已知切片未经确认返回 `409 release_slice_unconfirmed`，选定会话、预览、manifest、确认或 3MF 摘要错配返回 `409 release_selection_mismatch`。来源或切片归档不可用时，发布与下载返回 `409 release_archive_unavailable`，已存在的发布元数据仍可读取。API 验证 manifest、STL、BREP、源码清单及各源文件、实际切片凭证及全部归档文件。未知资源返回 `404 not_found`，SemVer 无效返回 `422 release_invalid_semver`。正常发布不会新建切片或队列项。 [历史浏览器记录](local-release-validation.md)

## 最简核对

以 `GET /health` 确认 API 可达。受管建模按提交回执读取原尝试的事件，构建成功后用结果预览 ID 核对 `base_preview_id`、资产清单和 `source-version`。提问或测量回执不代表已归档。
