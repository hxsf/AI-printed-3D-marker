# 项目与会话的本地 API

面向一人使用的一个 API 数据目录。项目可以有多个会话，首个会话是固定的默认项。选中哪个会话属于客户端状态。目录和单写检查在服务端。Web 通过[独立项目与会话栏](workbench-ui-ue.md#ue-12--ue-13--项目和会话)打开会话。原样件清单用于标识公开回放及兼容旧入口。

## 创建和恢复

| 请求 | 操作 |
| --- | --- |
| `POST /v1/projects` | 在一次事务中创建项目及首个会话，返回项目和 `default_session_id`。 |
| `GET /v1/projects`、`GET /v1/projects/{pid}` | 读项目页或单个项目，含 `project_id, name, sequence, created_at, default_session_id, start`。 |
| `POST /v1/projects/{pid}/sessions` | 仅在指定项目里增加一个空会话，返回该成员。旧对话、默认项和当前运行保持原样。 |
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

在打开的项目继续新建会话，只发给该项目的 `/sessions`。

```json
{"submission_id": "a6434dc1-3619-46bf-b2f8-9b4afe8c502d", "name": "孔位探索"}
```

首次创建返回 201。同一请求重试返回 200 和原 ID，活动时间按当前记录读取。换项目、改名称、改起点或混用两个创建操作返回 409 `submission_conflict`。空白会话从修订 0 开始，不复制样件、消息或预览，也不创建运行。项目和会话 ID 各自独立。

- 列表都是 `{items,next_before}`，默认 20 条，`limit=1..50`。把返回的非空 `next_before` 原样传入下一页的 `before`。项目和成员按不可变创建序号倒序，游标为正整数。新消息不会把条目移到别页。未归属会话按 ID 倒序，游标为 ID，顺序没有时间含义。非法查询参数 400，越界 422。目录响应 `Cache-Control: no-store`。
- 成员行含 `project_id, session_id, sequence, name, created_at, last_active_at`。省略名字时按项目内的固定顺序显示「会话 1」「会话 2」等。首项可用 `session_name` 命名。时间为 UTC 毫秒字符串，前端转本地时间。新会话从真实创建时间起算。已提交的用户消息、含文字的 Agent 进度或补充消息、预览归档会更新活跃时间。列表读取、切换、轮询、重复提交和被拒事务不更新。未归属行仅含会话 ID、稳定的短 ID 名称和两个时间。旧库未记时的字段返回 `null`，界面显示「时间未知」。
- 切换时先核对成员，再按原 `GET /v1/sessions/{sid}`、`/messages`、`/previews`、`/events?after=...` 恢复。旧预览接口返回整份列表，没有目录分页语义。客户端按项目和会话丢弃迟到响应，保存最后打开的二元 ID，缺失时用默认项。成员归属不是多租户鉴权。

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

现有每个会话仍有独立 `model_uid`，原版本写入须引用本会话预览。新会话能在同一项目继续讨论和回看项目起点，暂未提供跨会话继承可写 CAD、共享 Git 分支头、worktree 或合并。继续编辑现有模型须切回拥有该版本的会话。

## 同项目单写

启动尝试时，在同一个 SQLite 即时写事务里检查项目占用，再分配工作区、递增修订并接受尝试。若另一会话在运行、Worker 尚未结算或受管清理未完，返回 409 `project_busy`，`error.active_session_id` 指向占用者。客户端可跳到该会话，待其释放后重读修订和几何基准，由用户决定是否重发。冲突请求不会建立排队工作、尝试或待执行的消息。已有同会话校验仍可先返回 `worker_job_pending`、`agent_busy` 或修订冲突。同一拥有者显式纠偏或接替仍须通过原围栏，不能绕过未结算 Worker。

其他会话可以回看、切换、保存普通文字。其他项目使用独立的会话和尝试目录。单 Worker 仍然全库最多领取一个任务，项目独立不代表 CAD 并行。未归属旧会话沿用原会话级规则。详见[状态机](state-machines.md)和[双容器边界](compose-deployment.md)。

## 从单实体 STEP 开始只读会话

项目栏只保留常规新建项目和新建会话。文件走[当前会话的消息附件](api-contract.md#对话文件回执)，只在点击发送时上传。将来如需转换，须另由用户在对话内明确发起。

以下保留旧的单实体转换实验和原生单位验收。它在 `--single-worker` 下通过独立 HTTP 调用向既有项目添加一个冻结几何会话。对话上传不调用它。项目栏能找回成功导入的会话、查看模型、做精确剖面并回放标注。Web 不提供此实验的专用导入按钮。已发布镜像未因此更新。

### 发起、恢复与取消

客户端为一次导入生成一个规范 UUID，重试沿用这个 UUID 和同一文件的原始字节。下例只使用公开样件。先把 `API` 和 `PID` 设为本机受信任的 API 地址和已打开项目的 ID。

```sh
SUBMISSION=$(python3 -c 'import uuid; print(uuid.uuid4())')
IMPORT="$API/v1/projects/$PID/step-sessions/$SUBMISSION"
curl -fsS -X PUT -H 'Content-Type: model/step' --data-binary @artifacts/cad-sample/a-countersink/model.step "$IMPORT"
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

### 本地复验

需要已有的 Python CAD 环境、Node、Web 依赖和生产 Web 资源。测试使用临时目录、真实回环 API 和独立 Worker。可另加 `--chromium /usr/bin/chromium` 检查项目栏和刷新回放。

```sh
npm --prefix web run build
cargo build --locked --bin marker-api
python3 tests/step_worker_http.py --bin-dir "${CARGO_TARGET_DIR:-target}/debug"
```

[单位验收](../tests/step_units.py)用同一实体生成两份 STEP。固定内核写入时同时指定文件声明和写出长度比例，检查圆柱半径实际为 3.175 mm 或 0.125 in。导入后从下载的 BREP 验证 50.8 × 25.4 × 12.7 mm，从 Z=6.35 mm 的精确截面验证孔心及 Ø6.35 mm，从 Three.js 场景的世界坐标顶点验证米制边界。重启后分别检查两份原始摘要与孔标注，跨文件不复用边序号。

旧的 [离线例程](../examples/step_origin.rs)继续只接受固定公开样件，仅用于已停 API 的一次性测试库。不得对活动数据目录启动第二个写进程。

## 其他文件类型待单独设计

- FCStd 属于独立的原生文档路径。需要另行约束文档内容、外部链接和重建环境，不执行宏。STEP 导入只提供冻结形体。
- 网格预览可先研究本地选定的单个二进制 STL 或自包含 GLB。最少记录格式、实际字节数、SHA-256 和只读标志。先限制输入大小、解码预算及三角面数，核验头、长度与结构，拒绝截断和外部依赖。临时预览可取消，刷新后无持久化承诺。要成为可恢复的项目起点，须先有受限的不可变资产存取和完整性校验。
- 可编辑 CAD 另需经过验证的受支持源、重建入口、版本和参数声明。网格不产生 BRep、可编辑特征或参数历史。不执行用户脚本或宏。取消、无效输入和失败均不创建项目或修改旧会话。

## 复验

`cargo test --locked --test contract project_sessions_through_http` 使用临时库、公开 A/B 和真实 API 进程，覆盖分页、重试、会话名与时间、冲突无副作用、不同项目磁盘目录、重启恢复、旧归档和损坏拒绝。`cargo test --locked --lib projects::tests` 检查双连接争用、Worker 结算及受管清理。HTTP 测试中的通用尝试不运行 CAD。生产 Worker 的 CAD 验收另需独立空 Compose 卷。
