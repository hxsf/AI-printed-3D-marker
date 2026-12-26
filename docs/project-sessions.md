# 项目与会话的本地 API

面向一人使用的一个 API 数据目录。项目可以有多个会话，首个会话是固定的默认项。选中哪个会话属于客户端状态。目录和单写检查在服务端。Web 通过[独立项目与会话栏](workbench-ui-ue.md#ue-12--ue-13--项目和会话)打开会话。原样件清单用于标识公开回放及兼容旧入口。

## 创建和恢复

| 请求 | 操作 |
| --- | --- |
| `POST /v1/projects` | 在一次事务中创建项目及首个会话，返回项目和 `default_session_id`。 |
| `GET /v1/projects`、`GET /v1/projects/{pid}` | 读项目页或单个项目，含 `project_id, name, sequence, created_at, default_session_id, start`。 |
| `POST /v1/projects/{pid}/sessions` | 默认新建空会话。显式传入同项目的 `source_start` 可锁定独立副本的来源。旧对话、默认项和当前运行保持原样。 |
| `GET /v1/projects/{pid}/sessions` | 页中另有 `project_id, default_session_id, active_session_id`。最后一项表示写入占用者，空闲为 `null`，可指向另一页。 |
| `GET /v1/projects/{pid}/sessions/{sid}` | 取单条成员信息。项目不存在、跨项目或成员不存在返回 404。 |
| `GET /v1/unassigned-sessions` | 兼容旧库和原 `POST /v1/sessions` 创建的独立会话。只读列表，不猜项目。 |

每次新建用新的规范小写 UUID 作 `submission_id`。项目和会话创建共用此去重范围。请求体上限 4 KiB，名字可省略，去首尾空白后须为 1–128 字节单行文本。下列示例的 UUID 仅供一次测试。

```json
{
  "submission_id": "1eca08aa-2dc9-48df-9566-e9677ba24811",
  "name": "外壳",
  "session_name": "尺寸讨论",
  "start": {"kind": "blank"}
}
```

在打开的项目新建空白会话，只发给该项目的 `/sessions`。

```json
{"submission_id": "a6434dc1-3619-46bf-b2f8-9b4afe8c502d", "name": "孔位探索"}
```

首次创建返回 201。同一请求重试返回 200 和原 ID，活动时间按当前记录读取。换项目、改名称、改起点或混用两个创建操作返回 409 `submission_conflict`。空白会话从修订 0 开始，不复制消息或预览，也不创建运行。项目和会话 ID 各自独立。

- 列表都是 `{items,next_before}`，默认 20 条，`limit=1..50`。把返回的非空 `next_before` 原样传入下一页的 `before`。项目和成员按不可变创建序号倒序，游标为正整数。新消息不会把条目移到别页。未归属会话按 ID 倒序，游标为 ID，顺序没有时间含义。非法查询参数 400，越界 422。目录响应 `Cache-Control: no-store`。
- 成员行含 `project_id, session_id, sequence, name, created_at, last_active_at`。省略名字时按项目内的固定顺序显示「会话 1」「会话 2」等。首项可用 `session_name` 命名。时间为 UTC 毫秒字符串，前端转本地时间。新会话从真实创建时间起算。已提交的用户消息、含文字的 Agent 进度或补充消息、预览归档会更新活跃时间。列表读取、切换、轮询、重复提交和被拒事务不更新。未归属行仅含会话 ID、稳定的短 ID 名称和两个时间。旧库未记时的字段返回 `null`，界面显示「时间未知」。
- 切换时先核对成员，再用 `GET /v1/sessions/{sid}/review-history` 打开最近的执行、当前预览和直接父版。优先合入实时事件，后台按 `before_revision` 逐页补齐旧记录。所选旧页尚未读到时保留标签和草稿，不改用另一版发送。`/messages` 仍独立恢复消息与附件，旧 `/previews` 列表和按 ID 读取保留。客户端按项目和会话丢弃迟到响应，保存最后打开的二元 ID，缺失时用默认项。成员归属不是多租户鉴权。

同一项目新会话可复用用户显式保存的[建模约定](api-contract.md#项目约定和通用偏好)。它不复制旧会话的消息、标注或可写版本。项目成员关系由服务端解析，未归属会话不会套用项目约定或通用偏好。

## 从明确归档开始项目

将创建项目的 `start` 换为下列字段，值来自**同一个已选预览**及其 `GET /v1/previews/{id}/source-version`。

```json
{
  "kind": "archive",
  "source_project_id": "<来源项目 ID，未归属历史用 JSON null>",
  "source_session_id": "<来源会话 ID>",
  "preview_id": "<用户选定的预览 ID>",
  "source_commit_id": "<source.source_commit_id>",
  "manifest_sha256": "<snapshot.manifest_sha256>"
}
```

服务端核对来源归属、绑定、清单与归档字节及本地 Git 源树。未知预览、错归属、摘要或提交不匹配、无 CAD 绑定返回 422 `invalid_reference`。归档资产损坏返回 409 `archive_unavailable`。不回退到最新版本。项目保存冻结引用，通过原预览和资产 URL 回看，来源之后新增版本不会移动它。此操作不复制模型、不改变父记录、不把别人的预览写成当前会话的可编辑基准。归档项目也不会因空消息历史触发空白首件。

## 以本项目选定的源码版本新建会话

在从空白建立的项目中，打开含受管 FreeCAD 源码的会话，解锁模型设置，在项目名旁新建会话并选择「会话起点」。起点默认空白。选择版本后，创建操作仅登记来源。进入新会话再点「构建独立首版」才会运行源码。原文件、原会话的历史和当前预览都不动。

1. 带工作台口令向 `POST /v1/projects/{pid}/sessions` 增加 `source_start`，值是上面的 `archive` 对象。来源项目必须是 `pid`，预览须有 `managed-freecad-v1` 身份、可核对的原生工程和单文件 `model.py`。API 核对成员、预览、Git 提交、清单及归档字节。该操作不传源码给模型。
2. 创建回执和成员详情的 `source_copy.binding` 指向同一归档，`source_copy.file` 是新会话专用的文件身份和摘要。尚未暂存或执行源码，刷新可恢复。相同创建请求返回同一份绑定，换来源需新的提交 ID。
3. 显式构建复用工作台口令和 `POST /v1/sessions/{sid}/messages` 的 `file_action="build_freecad"`。以成员回执的 `source_copy.file` 作为唯一 `files` 项，空标注、空父版、修订 0。无需重复上传。API 在受理事务内复核原归档和冻结摘要，按原字节绑定文件，通过原有的单写准入和隔离构建。重发同一消息只读回执。来源不符或归档损坏时停止，不尝试别的版。
4. 成功后，独立首版使用新会话的 `model_uid` 和 Git 根提交。来源通过成员绑定和消息附件回查，不共享可写分支头。后续编辑只引用本会话预览。原版若依赖外部输入或有随机性，重新执行同一脚本也可能产生不同形状，应以新预览为准。建模约定按项目继承，旧会话的消息、标注、审批不会迁移。

## 同项目单写

启动尝试时，在同一个 SQLite 即时写事务里检查项目占用，再分配工作区、递增修订并接受尝试。若另一会话在运行、Worker 尚未结算或受管清理未完，返回 409 `project_busy`，`error.active_session_id` 指向占用者。客户端可跳到该会话，待其释放后重读修订和几何基准，由用户决定是否重发。冲突请求不会建立排队工作、尝试或待执行的消息。已有同会话校验仍可先返回 `worker_job_pending`、`agent_busy` 或修订冲突。同一拥有者显式纠偏或接替仍须通过原围栏，不能绕过未结算 Worker。

其他会话可以回看、切换、保存普通文字。其他项目使用独立的会话和尝试目录。单 Worker 全库最多领取一个 STEP 导入任务，项目独立不代表 CAD 并行。未归属旧会话沿用原会话级规则。详见[状态机](state-machines.md)和[双容器边界](compose-deployment.md)。

## 从单实体 STEP 开始只读会话

[单 Worker](compose-deployment.md) 通过单独的 HTTP 调用向已有项目添加冻结几何会话。项目栏可找回已导入的会话。对话中的[文件附件](api-contract.md#对话文件回执)不会触发 STEP 转换。

### 发起、恢复与取消

客户端为一次导入生成一个规范 UUID，重试沿用这个 UUID 和同一文件的原始字节。先把 `API` 和 `PID` 设为本机受信任的 API 地址和已打开项目的 ID。

```sh
SUBMISSION=$(python3 -c 'import uuid; print(uuid.uuid4())')
IMPORT="$API/v1/projects/$PID/step-sessions/$SUBMISSION"
curl -fsS -X PUT -H 'Content-Type: model/step' --data-binary @model.step "$IMPORT"
curl -fsS "$IMPORT"
```

- `PUT` 只收未压缩的单份 STEP，最大 512 KiB，收取限时 15 秒。固定长度和分块传输均受限。禁止传目录、URL、程序、旧会话 ID 或自制快照。类型不符返回 415，超限 413，接收超时 408，文件首尾或字符不符 422。这些失败不创建会话。
- 首次接收返回 202，在同一事务新增项目成员、修订 1 的尝试和任务。沿用同项目单写检查，冲突返回 `409 project_busy` 和占用会话。既有默认项、旧历史和项目起点保持不变。相同提交重试返回 200 和当前回执。换文件、项目或混用空会话入口返回 `409 submission_conflict`。
- `GET` 同一路径，或读取项目成员的 `step_import`，返回 `project_id, submission_id, session_id, attempt_id, input_revision, sha256, byte_length, state, read_only, preview_id`。只有 `ready` 拥有非空预览 ID。接收成功只表示任务已建立，可能仍在 `queued` 或 `claimed`。按返回的项目和会话 ID 恢复，无需猜测最新会话。
- `DELETE` 同一路径取消未完成任务。取消重试返回同一 `cancelled` 回执，已完成或已失败返回 `409 step_terminal`。已领取的任务等 Worker 结算后才释放项目占用。跨项目读取和取消返回 404。
- 内核拒绝或转换超时记为 `failed`。失败和取消保留只读会话及回执，清除暂存输入，不发布部分预览。重新导入须显式使用新 UUID。

### 来源和只读边界

[固定转换器](../cad_samples/step_origin.py)只处理受限的 ASCII AP214 解析几何子集。要求一个可传输根、一个有效正体积实体、单长度上下文。允许毫米或明确按 25.4 换算的英寸。拒绝装配、多实体、外部引用、混合单位和未支持的记录。部分合法 STEP 也会被拒绝，例如带转义文件名、自由曲面或超过预算的模型。限制为 12000 条实体记录、256 个面、1024 条边，包围盒各坐标绝对值不超过 10000 mm。只用于可信单人工作台，不能据此开放不受信任的公网文件解析。

API 保留原文件 `origin.step`，原生 BREP 统一使用毫米。GLB 使用米和 Y-up。冻结版本为 `step-frozen-v1`，成员的 `origin` 含 `kind=frozen_step, read_only, preview_id, sha256, byte_length, manifest_sha256`。前一摘要属于原文件，后一摘要属于清单。按 API 预览 ID 读取原文件、BREP、GLB、STL 和索引，精确查询与标注绑定该预览。没有 Python、特征历史、源码提交或可编辑参数。写尝试返回 `409 frozen_step`，参数检查也可先返回 `422 parameters_unsupported`。不能把它当作带源码提交的项目起点。

受管模式可在空白会话显式导入 FCStd 或构建 `model.py`，无需调用 STEP 接口。
