# API 契约与验证

本契约覆盖 [issue #3](https://github.com/hxsf/AI-printed-3D-marker/issues/3) 的 API/Agent 边界和 [issue #8](https://github.com/hxsf/AI-printed-3D-marker/issues/8) 的真实预览与索引绑定，遵循 [PR #5](https://github.com/hxsf/AI-printed-3D-marker/pull/5) 的候选预览约束。API 和假 Agent 是独立 Rust 进程。SQLite 保存完整候选快照、CAD/API 身份关联、标注、事件与对话消息。M3 增加不可变模型审批、真实切片归档与结果确认，M4 增加本机持久待打印队列。

## 运行与 A/B 两版读写

从仓库根目录运行，需要 Rust stable、C 编译器、Python 3；手动示例另用 `curl`。固定 CAD 快照已包含在仓库内，运行 API 与假 Agent 不需要 CadQuery 或 LLM 密钥。

```sh
cargo build --locked --bins
./target/debug/marker-api --data-dir ./data --bind 127.0.0.1:3000
```

API 默认监听 `127.0.0.1:3000`，使用端口 `0` 时打印实际 `LISTENING http://...`。当前端点用于可信本机调用，没有用户认证或跨用户权限控制。

在另一终端导入 A（圆锥沉头），保存面标注并解析回原始 CAD reference：

```sh
API=http://127.0.0.1:3000
SESSION_ID=$(curl -fsS -X POST "$API/v1/sessions" \
  -H 'Content-Type: application/json' -d '{}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
ATTEMPT_A=$(curl -fsS -X POST "$API/v1/sessions/$SESSION_ID/attempts" \
  -H 'Content-Type: application/json' \
  -d '{"expected_input_revision":0,"base_preview_id":null,"goal":"导入 A 圆锥沉头快照"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
./target/debug/fake-agent --api "$API" --attempt "$ATTEMPT_A" --variant v1
PREVIEW_A=$(curl -fsS "$API/v1/sessions/$SESSION_ID" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["current_preview_id"])')
curl -fsS -X POST "$API/v1/previews/$PREVIEW_A/annotations" \
  -H 'Content-Type: application/json' \
  -d "{\"reference\":{\"preview_id\":\"$PREVIEW_A\",\"kind\":\"face\",\"entity_id\":\"fan-seat/face-0011\"},\"text\":\"检查圆锥沉头面\"}"
curl -fsS -X POST "$API/v1/previews/$PREVIEW_A/resolve" \
  -H 'Content-Type: application/json' \
  -d "{\"preview_id\":\"$PREVIEW_A\",\"kind\":\"face\",\"entity_id\":\"fan-seat/face-0011\"}"
```

再以 API 返回的 A UUID 为基准导入 B（平底沉孔）。B manifest 自带 CAD A 的基准身份；API 核对两套身份的关联，不能省略此基准或直接填 CAD 字符串 ID。

```sh
ATTEMPT_B=$(curl -fsS -X POST "$API/v1/sessions/$SESSION_ID/attempts" \
  -H 'Content-Type: application/json' \
  -d "{\"expected_input_revision\":1,\"base_preview_id\":\"$PREVIEW_A\",\"goal\":\"导入 B 平底沉孔快照\"}" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
./target/debug/fake-agent --api "$API" --attempt "$ATTEMPT_B" --variant v2
PREVIEW_B=$(curl -fsS "$API/v1/sessions/$SESSION_ID" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["current_preview_id"])')
DOWNLOAD_DIR=$(mktemp -d)
curl -fsS "$API/v1/previews/$PREVIEW_B/model.stl" -o "$DOWNLOAD_DIR/model.stl"
curl -fsS "$API/v1/previews/$PREVIEW_B/model.glb" -o "$DOWNLOAD_DIR/model.glb"
curl -fsS "$API/v1/previews/$PREVIEW_B/geometry-index.json" -o "$DOWNLOAD_DIR/geometry-index.json"
curl -fsS "$API/v1/previews/$PREVIEW_B/artifacts/manifest.json" -o "$DOWNLOAD_DIR/manifest.json"
curl -fsS "$API/v1/previews/$PREVIEW_B/artifacts/source/model.py" -o "$DOWNLOAD_DIR/model.py"
curl -fsS "$API/v1/previews/$PREVIEW_B"
curl -fsS "$API/v1/previews/$PREVIEW_A/annotations"
curl -fsS -X POST "$API/v1/previews/$PREVIEW_B/resolve" \
  -H 'Content-Type: application/json' \
  -d "{\"preview_id\":\"$PREVIEW_B\",\"kind\":\"edge\",\"entity_id\":\"fan-seat/edge-0014\"}"
```

停止 API 后用同一 `--data-dir` 启动，A/B 预览、标注、下载和 `resolve` 继续可用，不需要本地身份映射表。`resolve` 返回归档的索引定位信息，并不调用 CAD 内核。

假 Agent 使用 [`artifacts/cad-sample/`](../artifacts/cad-sample/pair.json) 中 PR #6 的原始真实 CAD 快照，`v1` 为 A、`v2` 为 B。它在 API 分配的本次执行目录写入资产，再经 HTTP 提交完整字节包，不访问 SQLite。`--wait-stdin` 在提交前打印 `READY` 并等待一行输入，供验收控制旧执行晚到。它不会生成新的 CAD，也没有恢复逻辑。

## 从分离字段改为完整快照

旧写入载荷可以分别声明 `source_python`、`parameters`、`geometry_refs`、`stl_base64`，API 无法证明它们来自同一构建。现在这些字段不能独立写入；旧格式返回 `422 bad_input`。新请求只包含 `input_revision` 和 `snapshot`：

```json
{
  "input_revision": 1,
  "snapshot": {
    "manifest_base64": "<原始 manifest.json 字节的标准 base64>",
    "artifacts": {"<manifest 中的每个产物名称>": "<对应原始字节的标准 base64>"},
    "source_files": {"<完整源码包中的每个相对名称，包括 inventory.json>": "<原始字节的标准 base64>"}
  }
}
```

下面的假 Agent 替代入口从新会话开始，提交 A 的 manifest、全部资产与完整源码包。要提交本地重建的 A，先用 `python3 -m cad_samples build --output /tmp/fan-seat-review` 生成，再设 `CAD_SAMPLE_ROOT=/tmp/fan-seat-review`。

```sh
API=http://127.0.0.1:3000
IMPORT_SESSION=$(curl -fsS -X POST "$API/v1/sessions" \
  -H 'Content-Type: application/json' -d '{}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
IMPORT_ATTEMPT=$(curl -fsS -X POST "$API/v1/sessions/$IMPORT_SESSION/attempts" \
  -H 'Content-Type: application/json' \
  -d '{"expected_input_revision":0,"base_preview_id":null,"goal":"直接导入完整 A 快照"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
PAYLOAD_FILE=$(mktemp)
python3 - "$API" "$IMPORT_ATTEMPT" "${CAD_SAMPLE_ROOT:-artifacts/cad-sample}" <<'PY' > "$PAYLOAD_FILE"
import base64, json, pathlib, sys, urllib.request
api, attempt_id, sample_root = sys.argv[1:]
with urllib.request.urlopen(f"{api}/v1/attempts/{attempt_id}") as response:
    attempt = json.load(response)
root = pathlib.Path(sample_root)
snapshot = root / "a-countersink"
manifest_bytes = (snapshot / "manifest.json").read_bytes()
manifest = json.loads(manifest_bytes)
source = root / "source"
inventory = json.loads((source / "inventory.json").read_bytes())
encode = lambda data: base64.b64encode(data).decode("ascii")
json.dump({"input_revision": attempt["input_revision"], "snapshot": {
    "manifest_base64": encode(manifest_bytes),
    "artifacts": {name: encode((snapshot / name).read_bytes()) for name in manifest["artifacts"]},
    "source_files": {name: encode((source / name).read_bytes()) for name in [*inventory, "inventory.json"]}
}}, sys.stdout)
PY
curl -fsS -X POST "$API/v1/attempts/$IMPORT_ATTEMPT/previews" \
  -H 'Content-Type: application/json' --data-binary "@$PAYLOAD_FILE"
```

API 从 manifest 派生参数，从已校验的 `source/model.py` 派生 `source_python`，从完整索引派生引用清单。A manifest 配 B STL、B GLB 或 B 索引会返回 `422 snapshot_mismatch`，不归档半包、不移动当前指针。当前接受的精确 profile、大小限制背后的范围和信任边界见[快照校验](snapshot-validation.md)；摘要一致不等于 CAD 语义已获证明。

## 身份与响应

| 字段 | 含义 |
| --- | --- |
| `session_id` / API `model_uid` | API 分配的会话与模型身份，独立于 Agent 生命周期。 |
| `input_revision` / `attempt_id` | 每次接受新尝试递增输入修订号，并分配独立执行 ID。 |
| API `id` / `base_preview_id` | 候选预览 UUID 与明确选择的同会话基准；不是正式发布版本号。 |
| `cad_identity` | producer 原始完整身份：`model_uid`、`preview_id`、`part_id`、`version`、BREP `geometry_sha256`。不会被 API UUID 替换。 |
| `reference` | API `preview_id + kind + entity_id`。新快照面/边 ID 使用 `part_id/element_id` 命名空间。 |
| `binding_status` | 新完整快照为 `bound`；schema 1 历史预览为 `legacy_unverified`。 |

预览保留 `session_id`、`model_uid`、`attempt_id`、`input_revision`、`base_preview_id`、`source_python`、`parameters`、`geometry_refs` 和原 `artifact` STL 下载字段，新增：

```json
{
  "binding_status": "bound",
  "cad_identity": {
    "model_uid": "fan-seat-sample",
    "preview_id": "<producer 原始 preview ID>",
    "part_id": "fan-seat",
    "version": "a-countersink",
    "geometry_sha256": "<BREP 摘要>"
  },
  "snapshot": {
    "manifest_sha256": "<原始 manifest.json 摘要>",
    "manifest_url": "/v1/previews/<API preview ID>/artifacts/manifest.json",
    "artifacts": [{
      "name": "model.glb",
      "sha256": "<该文件摘要>",
      "byte_length": 377804,
      "media_type": "model/gltf-binary",
      "download_url": "/v1/previews/<API preview ID>/artifacts/model.glb"
    }]
  }
}
```

`artifacts` 实际返回完整归档清单，包括 manifest、STL/GLB、索引、BREP/STEP、随包剖面和 `source/` 文件；上例仅展示一个条目的形状。下载使用原字节，响应 ETag 为该文件摘要。STL 摘要与 BREP `geometry_sha256`、manifest 摘要是不同值。

多工件快照在 `geometry-index.json` 中声明有序的 `parts` 零件 ID 数组，顺序与 BREP 实体一致。`cad_identity.part_id` 仍标识整份装配。每条面或边引用使用实际所属零件的 `part_id`，其余身份字段与整份装配一致。API 派生零件清单和各自的面、边名称空间。省略 `parts` 的单工件归档继续从原身份派生引用。各 Viewer 的显隐不进入预览、审批或切片请求。

同一 CAD `model_uid + part_id + preview_id` 在整个数据库中不能绑定不同的完整身份或原始 manifest 摘要。重复导入相同包可生成新 API UUID；修改包后复用原 CAD preview ID 返回 `422 snapshot_mismatch`，即使换到另一个会话也一样。

数据库从 schema 1 加性升级到 2，再加性升级到 schema 3 的对话消息表，原预览和标注保持可读。旧预览返回 `binding_status: "legacy_unverified"`、`cad_identity: null`、`snapshot: null`；原 STL、元数据和标注保持可读，`resolve` 返回 `409 unbound_preview`。新绑定预览不能使用未绑定历史预览作 CAD 基准，不会将旧数据冒认为已验证的完整快照。

## HTTP 端点

[项目与会话目录](project-sessions.md)说明 `/v1/projects`、项目内会话、未归属会话、UTC 活动时间、精确归档起点、分页和 `409 project_busy`。旧的 `POST /v1/sessions` 继续创建独立会话，项目内新增必须提供项目路径。

对话上传使用[当前会话的文件回执](#对话文件回执)。既有[单实体 STEP 会话实验](project-sessions.md#从单实体-step-开始只读会话)仅在 `--single-worker` 下通过 `PUT /v1/projects/{pid}/step-sessions/{submission_id}` 接收原始 `model/step` 字节。上限 512 KiB，15 秒接收超时。返回 202 或幂等重读的 200。同一路径 GET 查看、DELETE 取消。成员的 `step_import` 记录状态，成功后另有 `origin`。普通会话和预览写接口仍不接受调用方自报的 `frozen_step` 快照，普通源码快照可附带 STEP 产物。

业务路径带 `/v1` 前缀，`GET /health` 返回 `{"status":"ok"}`。JSON 请求使用 `Content-Type: application/json`；请求结构见 [`src/contract.rs`](../src/contract.rs)，未知字段会被拒绝。

| 方法与路径 | 请求 / 返回 |
| --- | --- |
| `POST /v1/sessions` | `{}`；`201` 新会话，修订号为 `0`。 |
| `GET /v1/sessions/{id}` | 会话状态、当前执行、当前预览与当前检查点。 |
| `POST /v1/sessions/{id}/managed-attempts` | 请求同普通尝试。返回 `201`，由 API 在后台启动容器。 |
| `POST /v1/sessions/{id}/attempts` | `expected_input_revision`、`base_preview_id`、`goal`；`201` 执行及 `workspace_path`。 |
| `GET /v1/attempts/{id}` | 执行输入、状态与检查点。 |
| `POST /v1/attempts/{id}/checkpoint` | `input_revision`、`checkpoint`；返回更新后的执行。 |
| `POST /v1/attempts/{id}/replace-agent` | `input_revision`。为当前受管 Agent 创建接替尝试并终止旧容器，返回新尝试。 |
| `POST /v1/sessions/{sid}/attempts/{aid}/stop` | `{input_revision}`。[受管停止](#用户主动停止当前受管尝试)首次返回 `202`，重试读回清理状态。[单 Worker 撤回](#单-worker-建模状态与撤回)仅限尚未领取的普通建模，返回 `200` 和持久回执。 |
| `POST /v1/attempts/{id}/resume` | `input_revision`。返回 `201` 和复制了检查点的新执行。 |
| `POST /v1/attempts/{id}/previews` | `input_revision`、完整 `snapshot`、可选 `complete`（默认 false）。返回 `201` 和冻结的预览。 |
| `GET /v1/sessions/{id}/previews` | 按创建顺序返回历史预览数组。 |
| `GET /v1/previews/{id}` | 一个预览的元数据、绑定身份与资产清单。 |
| `GET /v1/previews/{id}/model.stl` | 原始 STL，`model/stl`；保留旧路径。 |
| `GET /v1/previews/{id}/model.glb` | 原始 GLB，`model/gltf-binary`。 |
| `GET /v1/previews/{id}/geometry-index.json` | 原始索引，`application/json`。 |
| `GET /v1/previews/{id}/artifacts/{name}` | 按完整名称下载归档字节；支持 `references/face.json`、`source/model.py` 等路径。 |
| `POST /v1/previews/{id}/resolve` | API `{preview_id,kind,entity_id}`；返回 `{api_reference,cad_reference,locator}`。只接受面或边。 |
| `POST /v1/previews/{id}/cad-review` | 按 API 预览 ID 对归档 BREP 做精确剖面、拾取方向、边环或测量查询。见[实时 CAD 查询](#实时-cad-查询)。 |
| `POST /v1/sessions/{id}/pcb-inspect` | 仅启用 `pcb-inspect` 编译特性并配置非受管 CAD 查询时可用。读取[已保存的合成 PCB 或 R1 面选区](freecad-pcb.md#只读会话试验)，不建模、不改变会话。 |
| `GET /v1/sessions/{sid}/pcb-trials/{rid}` | [仅本机 PCB 试算](#合成-pcb-消息与只读候选)的单请求状态。 |
| `GET /v1/sessions/{sid}/pcb-trials/{rid}/artifacts/{name}` | 同一请求只读候选的白名单文件。 |
| `POST /v1/sessions/{sid}/pcb-trials/{rid}/confirm` | 将这一请求的候选保存为私有选择，无正式审批权限。 |
| `POST /v1/sessions/{sid}/pcb-trials/{rid}/native-download` | [已私有选定的矩形盲槽候选](#下载已选定的盲槽副本)。按请求读取归档的 FCStd。 |
| `POST /v1/previews/{id}/annotations` | `{reference:{preview_id,kind,entity_id},text}`；`201` 带 ID 的标注。 |
| `GET /v1/previews/{id}/annotations` | 该预览的标注数组。 |
| `PUT /v1/sessions/{sid}/message-files/{fid}` | 暂存当前会话的一份文件，返回[文件回执](#对话文件回执)。 |
| `DELETE /v1/sessions/{sid}/message-files/{fid}` | 取消未发送的文件，包括在途上传。 |
| `GET /v1/sessions/{sid}/messages/{mid}/files/{fid}` | 仅下载该会话该条消息已绑定的原始字节。 |
| `POST /v1/sessions/{id}/messages` | 原子追加用户文字与选中附件；可选源码上下文按显式离线配置接受尝试。新建返回 `201`，同载荷重放返回 `200`。 |
| `GET /v1/sessions/{id}/messages?after=0` | 按消息 ID 递增读取最多 20 条用户消息及其冻结附件。 |
| `POST /v1/attempts/{id}/events` | `input_revision`、可空 `preview_id`、`message`；`201` 追加文字事件。 |
| `POST /v1/attempts/{attempt}/previews/{preview}/supplements` | 候选补充材料。首次返回 `201`，符合围栏的同载荷重试返回 `200` 与原事件。 |
| `GET /v1/previews/{preview}/supplements/{id}/asset` | 下载该预览补充项的归档 PNG 或精确剖面 JSON。 |
| `GET /v1/sessions/{id}/events?after=0` | 按递增 `id` 回放大于游标的事件，每次最多 1000 条。 |
| `POST /v1/attempts/{id}/finish` | `input_revision`、`outcome: "completed"` 或 `"failed"`；返回结束的执行。 |

标注支持 `part`、`face`、`edge`，必须在该版派生清单中存在。`resolve` 支持 `face`、`edge`，返回的 `cad_reference` 是原始完整引用，`locator` 是原始索引条目；不把同名面/边自动跨版重绑。请求的 API `preview_id` 必须与路径一致。

文字进度可在预览前发送，补充说明可在预览后绑定该执行的某份预览。事件类型为 `progress`、`supplement`，以及 API 产生的 `attempt_started`、`attempt_resumed`、`attempt_corrected`、`checkpoint`、`preview`、`attempt_finished`、`attempt_stop_requested`、`attempt_stop_recovery_ready`、`attempt_stop_cleanup`。保存最后收到的 ID 后，以 `after` 继续读取直至空数组。同一会话的事件 ID 不保证连续。随完整快照导入的剖面可以下载，实时 CAD 查询直接返回辅助结果。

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

普通模型对话向已配置的 HTTPS Responses 端点请求 `stream: true`。仅处理与助手消息对应的可见文本增量和本轮声明的工具名。推理内容、函数参数增量、内部错误体不转发。只有 `response.completed` 中完整有效的结果能进入原决策链，截断或失败不提交半个调用。受管模型随单个工具调用给出的已完成说明以 `progress` 的 `stage: "model_comment"` 保存，不能充当内核测量。若上游直接返回完整 JSON，仍在同一次请求中解析，无自动重发。整个上游 SSE 最多 1 MiB，单事件或非流式响应最多 256 KiB，可见正文上限 4096 个字符。

### 原事件内的操作阶段观察

不新增追踪端点、事件总线或表。新普通消息实际接受为建模尝试时，API 在原 `attempt_started` / `attempt_corrected` 事件的同一未提交事务内补 `api_acceptance`（`api-message-admission/v1`）：以消息 `submission_id` 为 `operation_id`，带消息 ID、开始时间、耗时和固定 observer/scope。聊天不伪造建模准入；相同 HTTP 提交返回原回执，不重复写观察。该时长从已解码消息进入校验起，到准入记录、最终 COMMIT 前止，不包含请求传输、JSON 解码、COMMIT 完成或 Agent 启动。

原 source-tool progress / PatchSource checkpoint 可带可选 `tool_timing:{call_id,tool,started_unix_ms,elapsed_ms,status}`。API 校验 UUID、非零开始时间、0–600,000 ms 的完成时长及工具/事件一致性；缺字段兼容旧调用，不生成零耗时。ListSource/ReadSource/CreateSourceFile 为匹配观察的 completed，PatchSource 为匹配检查点的 completed；BuildSource 只记录 started，`elapsed_ms:null`，私有 build 请求可携 `tool_call_id`，必须对应本 attempt 唯一有效的 BuildSource start。该字段是 Agent 上报观察，不是 API 独立测量或完成承诺。

受管源码 BuildSource 由服务端追加原 `progress {stage:"cad_build",cad_trace:...}`，绑定 attempt/revision、`build_id` 和可用的工具 call ID。三阶段为 `requested`、`finished`、`archived`；runner 观察可含创建回执中的完整容器 ID、状态/时长、清理确认与受限错误码。`archived` 只在实际归档成功后关联同 attempt 的 preview 与 source commit；`finished` 成功仍不等于归档成功。服务端收尾观察可记录到已失效旧 attempt，但不解除写入围栏、不发布几何或改变尝试状态；观察写入失败不改变构建/清理结果。

| 时长 | 测量边界 |
| --- | --- |
| Agent `tool_timing.elapsed_ms` | 该工具在 Agent 内的实际执行，可能含读取归档/API 的等待；不含后续进度上报。PatchSource 在发送 checkpoint 前取值，不含 API 确认。BuildSource 尚无 Agent 结束时长。 |
| `cad_trace.runner.elapsed_ms` | Docker attach CLI 已启动后，到输入/输出、退出、超时或取消被观察；不含此前 create 和之后清理，不是纯内核计算。 |
| `cad_trace.elapsed_ms` | 服务端 BuildSource 协调入口起的累计时长。requested 为 null；finished 包含 runner 收包与清理；archived 还包含结果核验和实际归档。 |

开始时间是记录方 wall clock，elapsed 来自其局部单调计时，整数毫秒向下取整，实测不足 1 ms 可为 0；缺失仍为 null / not_recorded。不能跨进程减时间戳或把嵌套阶段相加当作端到端/纯 CAD 内核耗时。旧 coordinator、未采本地工具时长的直接工作流、提前退出或未上报步骤不补造时长。

## 本机反馈快照

反馈是显式的本机 HTTP 记录与导出；工作台只在下述已有动作回调中报告，不采集通用浏览器遥测，也不是 Agent 工具或 GitHub issue。当前没有 project ID；`workbench-sessions.json` 的项目显示名不参与权限或范围推导。操作环的容量覆盖当前 API 数据库，每次查询和导出只包含路径指定的一个 session。数据目录只是单机存储边界，不新增项目权限。

| 方法与路径 | 请求 / 返回 |
| --- | --- |
| `POST /v1/sessions/{sid}/feedback-actions` | `{submission_id,action}`，最多 2 KiB。校验引用属于该会话后记录，首次 `201`，仍保留的相同 UUID/载荷返回 `200`。 |
| `GET /v1/sessions/{sid}/feedback-actions` | 该会话仍保留的记录、字节数和已淘汰计数；不是全库动作列表。 |
| `POST /v1/sessions/{sid}/feedback` | 最多 64 KiB，选择已存操作与版本、填写期望/实际并显式选择证据。首次 `201` 返回冻结 manifest 与压缩包描述符；相同 UUID/载荷 `200` 读回原快照。 |
| `GET /v1/sessions/{sid}/feedback/{id}` | 原 manifest 与归档 SHA-256、长度、媒体类型、下载地址。 |
| `GET /v1/sessions/{sid}/feedback/{id}/bundle` | 核对已存压缩包 SHA-256 后下载 `feedback.tar.gz`，`application/gzip`，ETag 为该摘要。 |

动作枚举仅含 `preview_opened {preview_id}`、`slice_plate_opened {preview_id,slice_id,plate}`、`compared {before_preview_id,after_preview_id}`、`annotation_selected {annotation_id}`、`message_sent {message_id}`、`event_inspected {event_id}`。记录带服务端 sequence、时间和 `origin:"explicit_http_record"`，继续兼容直接 HTTP 调用与工作台回调；该字段不构成浏览器来源或真实手势的密码学证明。当前数据库全局最多保留 200 条且合计不超过 65,536 字节，超限按 sequence 淘汰最旧记录，保留每会话淘汰计数；被淘汰记录不再承担永久 UUID 去重。仍保留的 UUID 换载荷为 `409 action_submission_conflict`。

工作台报告三类既有动作：`preview_opened` 来自用户明确打开历史条目或对话预览卡的回调，先核对目标是已知、绑定正确的归档 preview；`annotation_selected` 来自几何标注保存完成并加入消息草稿，或用户明确定位已有标注，后者须通过引用核验与过期异步请求检查；`slice_plate_opened` 来自明确打开切片结果卡、并排打开或选择盘按钮。普通标签焦点、自动载入、轮询、刷新、切片层调整和未保存的几何拾取不报告；载荷仅含动作类型及必要既有身份，不加入文字、刀路或原始几何。

`slice_plate_opened.plate` 是从 1 开始的整数盘号。后端复用 `slicing::feedback_plate`，按指定 session、preview、slice 和盘核对同会话归属、已批准预览、`ready` 不可变切片归档、实际盘记录及资产摘要，不读取 latest；错版、错盘、跨会话或缺少可信归档均拒绝。它只追加动作，不确认切片、不入队、不改变既有归档。新增枚举不改变 schema 12 或动作环格式；旧动作仍可读，但旧二进制不认识新枚举，不能承诺含新动作的库可降级读取。

Web 在上述明确打开回调中保存仅内存存在的目标意图，冻结 session/preview/slice/plate；只有同一目标的 `pathKey` 对应刀路经过摘要核验、真实 Canvas 就绪，且意图仍有效，才记录。后来的点击替换该标签的旧意图，标签隐藏或关闭取消未完成意图；重建页面不会恢复待发意图。发送前消费意图，异步旧结果不能为新盘或另一会话记账，迟到 POST 回应也不修改 Viewer。

发送时固定原 preview 的 session/ID，每次仅发一个带超时的同源一次性 POST，不等待回执来完成原操作，无重试、补发队列或动作环 GET 依赖。失败、额度拒绝和超时不阻塞原预览、标注或切片盘查看流程；超时也可能已由服务端持久化，因此只提供尽力记录。sequence 是服务端接收并写入的顺序，不能当作严格点击顺序。后端 200 条/65,536 字节环及数据目录反馈预算保持原合同；不新增反馈按钮、控件或视觉。本段说明接线范围，不追加浏览器验收结论。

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

Agent 提交完整候选后，可按返回的 **API 预览 UUID** 逐项追加。预览和补充请求各自独立提交。请求有三个字段，分别为 `input_revision`、调用方生成的 UUID `submission_id` 和以下形状之一的 `material`。每次提交一项，候选未设附件槽位或总项数上限。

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

下面的命令沿用上文的 `API` 和 `PREVIEW_B` 来提交 B 的水平剖面。

```sh
curl -fsS -X POST "$API/v1/previews/$PREVIEW_B/cad-review" \
  -H 'Content-Type: application/json' \
  -d '{"operation":"section","section_id":"mounting","revision":4,"origin_mm":[0,0,5.1],"normal":[0,0,1]}'
```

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

每次查询按请求重新计算。附属结果直接随 HTTP 返回。重启后可基于同一归档重新查询。详细的 A/B、错误及重启复现见 [CAD 查询验收](cad-review-geometry.md#通过-rust-api-验收)。

### 测量点和剖面读数

测量仍通过 `POST /v1/previews/{id}/cad-review`。以下是对公开 B 样件的请求体。实际 `preview_id` 应替换为当前选择所在的 API 预览 UUID。

```json
{
  "operation": "measure_distance",
  "points": [
    {"reference":{"preview_id":"<B>","kind":"edge","entity_id":"fan-seat/edge-0002"},"point_mm":[-24.02,24.02,6.01],"max_distance_mm":0.05},
    {"reference":{"preview_id":"<B>","kind":"face","entity_id":"fan-seat/face-0003"},"point_mm":[-20,21,6.02],"max_distance_mm":0.05}
  ]
}
```

```json
{
  "operation":"measure_circle",
  "edge":{"preview_id":"<B>","kind":"edge","entity_id":"fan-seat/edge-0014"}
}
```

响应的长度单位为 `mm`。两点距离用内核在指定裁剪面或边上找到的唯一最近点计算。面引用要求投影落于面内，边引用可以吸附到端点。超距、多解或位于圆轴的拾取返回 `422 pick_unresolved`。未凑齐两个选择时没有距离读数，发送缺项请求会返回 `422 bad_input`。同版有效的非圆形边返回 HTTP 200 的 `unsupported`，没有半径或直径字段。圆弧的 `closed` 为 false，读数是该圆弧所在解析圆的直径。

剖面沿用当前 `section` 结果。保存本次 `preview_id`、`cad_identity`、`section_id` 和 `revision` 一起核对从哪个剖面选择几何。两点使用实际修剪曲线的 `start_mm`、`end_mm` 按需投影到当次平面，再得到毫米距离。圆直径用 `geometry_type == "CIRCLE"` 的 `radius_mm × 2`。椭圆只保留长、短半轴。剖面为空、只有孤立点接触或只有重合面的描述时，没有可选圆轮廓。展示折线用于绘制，像素长度和网格位置不参与精确读数。

调用方在确认选择后提交 3D 查询。剖面已经提供测量所需数据，读数可以由调用方计算。换版或切面变化时按响应身份丢弃旧结果。HTTP 验收和具体读数见 [CAD 测量复跑](cad-review-geometry.md#只读-cad-测量)。

## 对话文件回执

在对话框选取文件，点击发送或显式构建才上传。客户端在选择时固定当前会话 `sid` 和新的规范 UUID `fid`。切换会话后，迟到的结果只属于原草稿。替换选择要另取 UUID。服务端沿用可信单人边界，按路径会话及不可变项目成员关系隔离引用，不存在全局当前会话。

1. STEP 附件使用 `PUT /v1/sessions/{sid}/message-files/{fid}` 发送原始字节，带 `Content-Type: model/step` 及 `X-Content-SHA256` 小写十六进制摘要。仅核对传输、非空、长度和摘要，不解析内容或保证可转换。不接收文件路径、URL 或脚本指令。上限 1 MiB（1,048,576 字节），接收前检查声明长度，分块或无长度时也限制实际读取，15 秒超时，不接受内容编码。超时、超限、类型错误和摘要错误依次返回 408、413、415、422。
   可选 `X-File-Name-Base64` 为单个文件名的 UTF-8 字节经标准 Base64 编码。原名最多 255 字节，须有非空主名及 .step 或 .stp 后缀，大小写不限。路径、控制字符、双向文本控制符、非法编码或超长等不适用的名称按缺省处理。仅作显示和建议下载名，文件摘要只覆盖正文。
2. 首次 201 返回 `{session_id,file_id,version,sha256,byte_length,media_type}` 和可选 `display_name`，版本由 API 分配。同会话同 ID 同字节重放 200，保持首次回执的名称或缺省状态，不重写字节或延长有效期。换字节 409。每会话最多 16 份待发文件，合计最多 8 MiB。新增会超额则返回 409 `draft_files_full`，不挤掉已有草稿。满额时仍可重读原回执。取消、到期或绑定消息均释放暂存额度。已发送的历史文件不计入该额度。24 小时内可发送，超时不可绑定，下一次同会话成功上传时清除过期正文。
3. 未勾选就省略 `files`。移除时调用同路径 DELETE，重复取消仍为 204。取消先到也会保留 ID，使迟到或重放的 PUT 返回 410。已发文件不能取消，返回 409。取消清除逻辑正文，不承诺从 WAL 或备份物理擦除。
4. 向原会话 `POST /v1/sessions/{sid}/messages` 时将所选回执原样放入 `files: [receipt]`，普通标注照常放在 `attachments`，不传 `source_context`。可只发文件。当前每条限一份，连同几何附件共最多 16 项。版本、会话、摘要、长度、类型、显示名不匹配或回执失效均整条拒绝。每个文件只绑定一条消息。结果不明时用原消息 UUID 和完整载荷重试，勿改用新 UUID。
5. 原消息回执和分页历史含相同 `files`，无文件时省略，旧消息摘要不变。读取原字节使用上表中会话、消息 ID 和文件 ID 三者绑定的 GET，错误归属或未发返回 404。API 复核长度与摘要，按 `application/octet-stream` 附件下载，禁用嗅探及缓存。接收方再按回执校验。没有按文件 ID 单独列举、执行或导入的接口。

**只读导入 FCStd**。本机受管模式沿用附件 PUT、文件摘要、工作台口令及 UTF-8 文件名头。媒体类型为 `application/x-extension-fcstd`，后缀为 `.FCStd`，最多 1 MiB。空白会话按下方相同的空目标与单回执提交 `file_action: "import_fcstd"`，返回 `source_dispatch.decision: "fcstd_import"`。导入不需要配置模型，普通发送只保存附件。成功后，修订 1 的 `cad_identity.version` 为 `fcstd-frozen-v1`，`parameters.part_labels` 以工件 ID 对应显示名。`origin.FCStd` 与消息附件逐字节一致，源码提交为空。失败时保留原附件。

受管导入件仅在归档的 `parameters.boxes` 含所有工件时支持尺寸副本。每件提供 `Length`、`Width`、`Height`、`xyz_mm`，单位均为毫米。普通消息需绑定明确的 `base_preview_id`、空的 `source_commit_id`、当前 `expected_input_revision` 和仅一条同版标注。受理回执为 `fcstd_parameter`。模型可直接答复，或提交单项数值变更。成功子版使用 `model.FCStd`，清单 `box_edit` 记录 CAD 父版、父档摘要、工件、字段和前后值。没有源码提交或补丁执行权限。

**明确从文件构建首版**。仅本机受管模式可在同一 PUT 上传 `text/x-python`，必须提供单个 `X-File-Name-Base64` 表示精确名称 `model.py`、正文摘要以及 `X-Workbench-Access`。最多 64 KiB（65,536 字节），不接受内容编码。不同类型不可复用同一文件 ID。暂存和普通消息不会执行附件。

构建时在消息 POST 仅用工作台口令授权，不传模型版本。提交 `file_action: "build_freecad"`、单个完整文件回执、`attachments: []` 和 `source_context: {"base_preview_id":null,"source_commit_id":null,"expected_input_revision":0}`。会话须无模型、无归档起点且没有进行中的任务。文本只用于展示。事务内核对回执和原始字节并冻结 UTF-8 源码。新消息返回 201，`source_dispatch.decision` 为 `freecad_file`，后续按 `attempt_id` 查看构建结果。同提交同载荷重试返回 200，不再次启动构建。

复验需要已构建的 `web/dist`、可导入 CadQuery 的 Python 和 `cargo build --locked --bin marker-api`。执行 `python3 tests/message_files_http.py --bin-dir target/debug`。追加 `--previous-bin-dir` 指向 v17 或 v18 的 marker-api 所在目录，可验证旧库升级。v18 路径在停机副本验证回执、归档、升级失败回滚、旧程序拒开新库及原备份可读。可再用 `--public-slide` 指向 FreeCAD/FreeCAD-library 提交 `abe9eaf5243196137c68b25dda740b30dae6a423` 的 `LinearSlide-MGN7-12x-Block.step`（524445 字节，测试固定 SHA-256），省略时使用合成字节。测试使用本机临时目录和回环端口，不启动 Worker。

## 对话消息与附件

`POST /v1/sessions/{id}/messages` 接收 `{submission_id,text,attachments,files?,source_context?}`。客户端在发送时固定 UUID、文字、勾选附件和可选源码执行上下文。文字最多 32 KiB；空白文字需至少一个附件。每条最多 16 个附件，几何附件冻结数据合计最多 1 MiB。文件独立遵循[文件回执](#对话文件回执)限制。几何附件形状为 `{id,preview_id,source}`，ID 在当次提交内唯一，预览必须属于路径中的会话。

| `source.kind` | 输入与冻结记录 |
| --- | --- |
| `annotation` | 提交 `annotation_id` 和可选 `view`（原模型相机 `pose` 与拾取点 `point`）。API 在该版标注中查找，回执含原标注文字和几何引用。 |
| `edge_loop` | 提交 `loop_id`、该环的一条 API `edge_id`（`part_id/element_id`）和可选模型 `view`。API 重新解析 CAD 环候选，冻结匹配候选的完整引用。 |
| `section_contour` | 提交 `section_id`、`revision`、`name`、`plane`、`view`、`brep_sha256`、`edge_ordinal`。平面由模型坐标原点、单位法向和显示 U/V 轴组成，`view` 保存平移、缩放与翻向。API 按冻结平面重新验证截线 BREP 摘要和曲线序号，保存原截线显示数据供历史回放。可选的 `endpoint: "start" \| "end"` 引用同一条非闭合截线的内核端点，省略时继续引用整段截线。 |
| `view_ink` | `drawing` 为 `lasso` 或 `brush`。 `points` 为原画幅左上到右下的归一化 XY 点列，最多 1024 点。 `aspect` 为捕获时的宽高比。 `frame.kind = "model"` 提交 `pose` 和同版 `glb_sha256`。捕获时有隐藏零件可提交 `hidden_parts`，每个 ID 需来自该预览已校验的零件清单。历史回放沿用捕获时的显隐。 `frame.kind = "section"` 提交 `section_id`、`revision`、`name`、`plane`、`view` 和 `brep_sha256`。API 核对冻结 GLB 或重新验证同切面摘要，并随消息保存剖面显示数据。文字与箭头字段见下文。 |

`view_ink` 的 `drawing: "text"` 保存一个归一化位置和 1–2048 字节的非空 `text`。 `drawing: "arrow"` 保存两个不同位置，按起点、终点排列。两者可同时给出与点列一一对应的 `anchors`，`null` 槽表示画面坐标。全是画面坐标时省略 `anchors`。模型吸附发送 `{kind:"model",reference:{preview_id,kind,entity_id}}`，API 核对快照并将 `cad_reference` 加入回执。精确剖面吸附发送 `{kind:"section",edge_ordinal,endpoint?}`，API 以原修订的冻结截线核对曲线和端点，保留剖面自身的引用。关联几何和文字内容独立，回放直接使用保存的画面点列，文字按纯文本显示。

回执为 `{id,session_id,submission_id,role:"user",text,attachments,files?}`。相同会话和 UUID 重放同一载荷返回原回执。UUID 已用于其他内容时返回 `409 submission_conflict`。错误引用返回 `422 invalid_reference`；CAD 不可用、繁忙或超时沿用实时 CAD 查询错误码。提交全部成功才落库。历史读取无需调用 CAD worker。用户消息与 Agent 的进展事件分开存放。未传 `source_context` 的旧客户端仍只保存消息；有界的源码执行规则见下节。

浏览器对结果不明的发送保留原 pending UUID、正文、附件与源码目标，明确重试仍发原载荷。历史 GET 展示已存消息不等于确认该 pending，不自动清除或重发；匹配 POST 回执才清除本次已接收且未改动的草稿项。可用 localStorage 中已保存的 pending 在刷新后仍沿此路径恢复；不承诺禁用存储、配额失败或写入前立即卸载。[对应 API 契约](api-contract.md)分别记录已提交后丢回执与未送达后的手动重试。

笔迹是画面坐标上的审查记录。回放用捕获宽高比同时缩放原模型或精确剖面及笔迹。模型和剖面身份由冻结资产绑定。

浏览器与 API 重启验收从公开 A/B 样件的工作台入口起步，覆盖失败后使用同一 UUID 重试、延迟回执、快照与修订回看。运行见[工作台验收](../web/README.md#验证)。

### 合成 PCB 消息与只读候选

此项只供显式启用的 PCB、R1、受信 PartDesign 样件或受限矩形盲槽重建试验。两种模式均需 `pcb-inspect` 构建、`--single-worker`、`--cad-python`、IPv4 回环和受信进程配置的 `MARKER_PCB_TRIAL_PROJECT_ID`。工作台使用 `--web-dir`。默认启动不安装试算路由。客户端不能自授权限。

| `MARKER_PCB_TRIAL_TRANSPORT` | 本项目会话返回的能力 | 允许操作 |
| --- | --- | --- |
| `socketpair-v1` 且匿名 Unix 套接字连接活宿主 | `pcb_trial_available` 和 `pcb_trial_history_available` | 可发起试算、审阅和私有确认 |
| `history-v1` | `pcb_trial_history_available`，受限取件另查 `selected_native_available` | 按请求读取历史和已受理回执。允许符合权限的私有选定与取件。没有新试算权限。 |

- 发送沿用普通消息接口，附 `pcb_trial={project_id,manifest_sha256,reply_to?,origin?}` 和正式原版 `source_context={base_preview_id,source_commit_id,expected_input_revision}`。首条需附一个同版已保存标注及拾取点，允许控制板顶面、左柱顶面或受信 PartDesign 的槽底。补答或明确更正以 `reply_to` 指向请求，附件为空。服务端重读原面，拒绝文件、源码追问 ID、客户端驱动值及额外字段。
- PartDesign 必须由本机宿主显式选择提案模式。`MARKER_SELECTED_AGENT_MODE=replay-v1` 仅支持演示约定的离线请求。`responses-v1` 使用[指定会话的模型设置](#指定会话的选区提案)。首句无数值，只允许追问 `operand_mm` 或拒绝。相邻补答给出单一正毫米增量，最多两位小数。根件流程禁止传 `origin` 或客户端决定。未启用模式时，新的槽底试算返回 409 `selected_agent_unavailable`。
- 明确选择 PCB 或下述受限盲槽候选续改时传 `origin={kind:"candidate",request_id,candidate_id,manifest_sha256}`，附件为空。候选必须属于同一会话和正式原版。选中的候选可以早于其他结果。紧邻补答沿用原问题的几何来源，明确更正总量仍从正式原版计算。不得以候选 ID 代替正式预览 UUID。
- 回执带 `pcb_trial={request_id,root_message_id,origin?,reply_to?}` 和 `source_dispatch.status=no_action`。只有盲槽候选的补答回执另带 `reply_to`。`no_action` 表示没有派发源码尝试。新建 201，同提交同内容重放 200，内容冲突 409。已受理的同体重放先读原回执，不重新投影、提案或计算。
- 状态按请求返回会话、项目、根消息、此次消息、正式原版上下文、清单和 `write_supported=false`。`lineage` 记录 `root_id,parent_id,before_mm,step_mm,after_mm,total_mm`。几何父件和上一条对话分别记录。`decision.kind` 仅有 `ask`、`edit`、`reject`。缺项时返回 `missing` 和 `question`，只有完整的 edit 进入 `queued → running`。绝对 set 表示驱动目标值，add 表示本次有符号增量。没有指令文本或脚本传入 FreeCAD。
- 仅 `preview_only` 带 `candidate`，含请求、候选、直接父件 `parent`、候选身份和清单摘要。PCB 返回前后 X、联动位移、间隙及交叠体积。R1 返回前后柱高、`left_top_mm` 和 `added_mm3`。PartDesign 返回 `pocket_depth_mm`、`floor_z_mm` 和 `removed_mm3`。其单实体几何索引省略 `parts`，所有面的零件身份均为 `Body`。下载白名单为 `model.glb`、`model.stl`、`model.brep`、`geometry-index.json`。逐项附相对路径、媒体类型、字节数与 SHA-256。没有“最新候选”地址。
- 私有确认正文为 `{submission_id,project_id,candidate_id,manifest_sha256}`，提交号使用 UUID。首次返回 201 和 `status=confirmed` 的回执，同提交同内容重放 200，混用提交号或再次新增确认返回 409。状态从 `confirmation_required=true` 变为 `false` 并附原 `confirmation`。回执绑定确认号、提交号、项目、会话、请求、候选及清单。确认不改变正式版本、模型审批和打印队列。
- 错会话读取或确认、非白名单文件返回 404。换版后状态显示 `rejected/stale_selection`，旧下载与新增确认返回 409。未知净空依据、无效面或指令返回 422。驱动越界返回 `rejected/outside_driver_range`，没有建模。真实计算间隙不足返回 `rejected/insufficient_clearance`，不登记文件。详见[复验步骤](freecad-pcb.md#普通消息联合复验)。

#### 空白对话新建居中矩形盲槽板

[本机联验](selected-cad-local.md#从空白对话创建居中矩形盲槽板)要求显式启用 `--responses --create-pocket`。仅当指定会话有 `selected_create_available:true` 时，使用普通 `POST /v1/sessions/{sid}/messages` 和同一代次的专用提案请求头。传入新的 `submission_id`、原文、空 `attachments` 和 `pocket_create={project_id,reply_to?}`。空版 `source_context` 的两个来源 ID 均为 null，`expected_input_revision=0`。不接受文件、标注、客户端尺寸、`pcb_trial` 或并行上传。

消息的 `source_dispatch` 含 `status=pocket_create`、项目、请求号与所答请求号。首句省略请求中的 `reply_to`，首句回执该值为 null。`action=ask` 返回缺项和问题，补答指向该追问请求号。`action=ready` 返回 `attempt_id` 和下节同形的 `selected_root`。用户完成建根后关闭新建资格，后续选面复用原试算。201 首次受理，200 重放相同提交，409 同号换文。根件 FCStd 沿用精确根预览的快照下载，子件仍须私有确认。

此入口的 `input_sha256` 绑定规格，取无空格、无换行的 UTF-8 JSON `["rect-pocket-create-v1",dims100]` 的 SHA-256。`dims100` 按板长、宽、厚、槽起点 X、Y、槽长、宽、深排序，单位为 0.01 mm。文件模式仍按原始字节计算，下载时另核各自文件摘要。

#### 空项目内的矩形盲槽重建

仅限 `socketpair-v1` 的活宿主及下述 `responses-v1` 会话。另需由启动器设置 `MARKER_SELECTED_IMPORT=rect-pocket-v1`。空白目标会话返回 `selected_import_available:true` 时才允许选档。此入口不修改 STEP 的格式或容量限制。

新请求占用导入名额后，`selected_import_available` 暂时消失。同一进程仍在重建时，指定会话继续返回 `pcb_trial_available:true` 和 `selected_agent_mode:"responses-v1"`，供启动器和模型设置识别连接。当前版本、根回执与导入状态来自同一次数据库读取。只有已登记且与本机宿主精确匹配的根版可以试算。重启后遗留的未定记录不能恢复导入权限。

| 项目 | 契约 |
| --- | --- |
| 请求 | `PUT /v1/sessions/{sid}/selected-imports/{submission_id}`。提交号为 UUID。访问口令、设置版本和选区模式请求头同下。`Content-Type: application/x-extension-fcstd`，`X-Content-SHA256` 为完整文件的小写摘要。正文为 1 到 32768 字节的原始数据，无路径和可执行选项。 |
| 成功 | 首次 201，同提交同字节重放 200。回执含 `submission_id,session_id,project_id,selected_root`。导入不产生对话消息或模型调用。 |
| 绑定 | 会话的 `selected_root` 与导入回执一致。核对 `kind,input_sha256,preview_id,source_commit_id,input_revision,manifest_sha256,cad_identity,depth_mm,max_depth_mm,floor_area_mm2`。`preview_id` 对应 API 预览，`cad_identity.preview_id` 对应内核版本。 |
| 拒绝 | 超量 413，媒体类型不符 415，无法安全提取受支持结构时 422 `unsupported_fcstd`。同号不同内容或状态冲突时拒绝。无权切换到普通建模或旧样件。 |

新件版本为 `rect-pocket-v1`，以此根版生成的私有候选为 `rect-pocket-v2`。根件首句引用登记过的根版、源提交和当前面。相邻补答为正增量，分辨率 0.01 mm。审阅文件仍为四项。支持原生取件的请求有独立描述，见[本机验收](selected-cad-local.md#从本地文件重建一个矩形盲槽)。

#### 下载已选定的盲槽副本

仅限这类 `rect-pocket-v2` 重建候选。检查目标会话的 `selected_native_available:true`，再按原消息的请求号读取状态。只有已经归档原生字节的候选才有 `candidate.native_file`。其字段为 `name="model.FCStd"`、`media_type="application/octet-stream"`、`byte_length` 和小写十六进制 `sha256`。文件描述不携带 URL。没有原生归档的旧记录仍按原路径审阅，不补算或按名称找文件。

1. 用户在该行确认。沿用上面的私有确认接口，用 `candidate.manifest_sha256` 和候选 ID。使用服务端返回的 `confirmation_id`，客户端幂等键 `submission_id` 不能代替它。已选定的候选可从同一请求的 `confirmation` 恢复。
2. 在同一行发起 `POST /v1/sessions/{sid}/pcb-trials/{rid}/native-download`。JSON 正文只含 `project_id`、`candidate_id`、`manifest_sha256`、`confirmation_id`、`native_sha256`。最后一项来自该候选的 `native_file.sha256`。状态顶层的清单摘要属于根版，不可用作候选摘要。
3. 两次 POST 都要求本机同源检查和工作台口令头 `X-Workbench-Access`。服务器复核项目、指定会话、冻结的根版及源提交、请求、选区和归档。下载还需匹配同一候选的选定回执和文件摘要。无需模型 Key，不调用模型或 CAD。没有按宿主路径、文件名或最新候选取件的接口。
4. 成功返回 200 和已登记的字节，媒体类型为 `application/octet-stream`，附件名为 `candidate-<rid>.FCStd`。响应使用带双引号的 SHA-256 强 ETag、`Cache-Control: no-store` 和 `X-Content-Type-Options: nosniff`。浏览器核对响应头、长度和摘要后才保存。切换目标或授权失效会取消未完成的操作。失败不返回附件，不跳转到预览或源文件。

未提供正确口令或来源异常时返回 403。未启用此范围、跨会话或没有原生登记时下载返回 404。未确认、清单或文件摘要错误、根版失效时返回 409。详见[无宿主取件步骤](selected-cad-local.md#关闭宿主后取回同一候选)。

#### 从已选定的盲槽候选续改

仅限同项目、同会话，且 `selected_pocket_continuation` 为 `live-v1` 或 `resume-v1`。前者允许初次导入后续改。后者只从已登记的根和明确选择的候选出发。两者均要求活宿主、专用 Responses 设置与当前授权。历史取件能力不能用于发起计算。

沿用普通消息接口及设置版本头。保留原 `source_context`、根版 `pcb_trial.manifest_sha256` 和空的 `attachments=[]`。`pcb_trial.origin` 严格包含 `kind="candidate"` 和本步已私有确认的直接父件的 `request_id`、`candidate_id`、`manifest_sha256`。不传文件、驱动数值、确认号或脚本。每条新消息使用新的提交号。

| 消息 | `pcb_trial.reply_to` | 结果 |
| --- | --- | --- |
| 在 6 mm 父件上发送“再深一点” | 省略 | 追问 H 进入 `awaiting_input`，只缺 `operand_mm`。`before_mm=6`，本步、结果和累计增量均为 `null`。没有新候选或 CAD 任务。 |
| 紧接着回答“1 mm” | H 的 `request_id` | 必须再传 H 的原始 `origin`。新消息、历史回执和状态均保留该父件和 H 的请求号。 |
| 单独发送“再深1mm” | 省略 | 从该次明确指定的父件创建独立请求，受理后旧追问失效。 |

补答只接受当前问题所问的一个正毫米增量，最多两位小数。无问题的裸数不能启动计算。未确认、错父件、切版或不再相邻时拒绝，不选择其他目标。超出余厚范围返回 422 `outside_driver_range`。清除设置后不能补答，保存新设置或重启后不能用新代次补旧问题，返回 409 `provider_changed`。需重新指定父件并发起新请求。原提交和原正文仍可重放。

消息回执与本次试算状态回显同一 `origin`。例如 4 → 6 → 7 → 7.5 mm，最后一轮在已确认的 7 mm 行发“再深一些”，补答“0.5 mm”。`root_message_id` 指最初保存选面的消息，`candidate.parent` 指 7 mm 版本。`lineage` 中的 `before_mm,step_mm,after_mm,total_mm` 依次为 7、0.5、7.5、3.5。`removed_mm3` 按本步计算。新结果沿用原生取件接口，各请求分别私有确认。已受理请求重放不再调用模型或 FreeCAD。

根件记为第 0 代，直接从根件生成的候选为第 1 代。每条分支最多 8 代，追问不增加代数。第 8 代仍可确认和下载。以它为父件的新请求在调用模型前返回 409 `stale_selection`。服务端逐步核对父链，不接受客户端传入上游 CAD 编号或祖先文件。任一步缺失、错绑或损坏时停止，不改用根件或其他候选。

#### 指定会话的选区提案

[本机启动器](selected-cad-local.md)的 `--responses` 启动专用 API，要求活宿主、`MARKER_SELECTED_AGENT_MODE=responses-v1`、导入项目、`MARKER_SELECTED_AGENT_SESSION_ID` 和私有 `MARKER_PROVIDER_ACCESS_FILE`。只有指定会话同时报告 `pcb_trial_available:true` 和 `selected_agent_mode:"responses-v1"`。历史读取和私有确认不需要模型。

| 操作 | 请求和结果 |
| --- | --- |
| 设置 | `POST /v1/provider` 带 `x-workbench-access`。JSON 中 `action` 为 read、save 或 clear。save 另带 HTTPS base、model、key。首次保存或更换地址必须输入 Key。专用进程返回 `selected_only:true` 和 configured，已配置时另有 base、model、version。每次保存产生新版本。 |
| 首句与补答 | 普通消息原有 JSON 保持不变。两次都发送 `x-selected-agent: responses-v1`、`x-workbench-access` 和同一 `x-provider-version`。不允许其他会话或普通建模使用专用设置。 |
| 未调用或已拒绝 | 缺配置 403 `provider_off`，访问口令无效 403 `provider_locked`，代次改变 409 `provider_changed`，原版或标注失效 409 `stale_selection`。不合要求的提案为 422 `invalid_selected_decision` 或 `unsupported_selected_request`。 |
| 传输失败 | 认证失败、拒答或输出格式错误等明确失败返回 422 `selected_provider_failed`。超时、连接失败或中断未决返回 409 `selected_provider_uncertain`。已预留的提交号不能再次调用服务。同号不同正文返回 409。 |

已受理后丢失响应时，可从同一会话历史按提交号找回原请求。设置已更换时，浏览器不会把未核实的旧请求改投新地址。先查看历史，确认需要重新提案后再主动发起新提交。不要用模型原文、客户端参数或最新候选替换服务端冻结的选择。详见[工具边界](agent-tools.md#本机选区的检查提案与试算)。

### 普通消息的源码执行上下文

既有 `--scripted-replay` 是管理员显式启用的本地离线决策开关，仍要求 loopback、受管 Agent 镜像及 CAD Python。Web 在会话返回 `scripted_replay: true` 或当前标签已解锁模型设置时附加以下上下文。逐尝试 Docker 的离线回放沿用本节的标注要求。未启用回放且设置了 `MARKER_PROVIDER_ACCESS_FILE` 的本机受管服务在解锁后返回 `managed_source:true`。保存设置须显式发送 `share_source:true`。普通无附件消息沿用访问口令及配置版本请求头，支持空白会话新建或对选定源码按需读取、修改并隔离构建。在单 Worker 模式下，用户明确打开内置方垫片的可编辑归档后，未解锁的标签也会附加上下文，供[本地改径](#单-worker-的方垫片改径)使用。仅打开队列复核、自动聚焦或刷新不构成新选择。

```json
{
  "source_context": {
    "base_preview_id": "<用户明确选择的同会话归档预览 UUID>",
    "source_commit_id": "<该预览返回的完整源码 commit>",
    "expected_input_revision": 2
  }
}
```

受管模型模式下，两项均为 null 的纯文字仅在无归档起点、无预览的空白会话中进入首件规划。API 校验 `expected_input_revision`，复用 `POST /v1/sessions/{id}/messages` 的 `provider_source` 回执。模型只收到本次文字和同一配置、连续修订上已绑定的追问上下文。普通回答不构建，`ask({question})` 进入待补答，`create_and_build({engine, model_py})` 提交一份不超过 4096 UTF-8 字节的 `model.py`。`freecad` 优先，`make_model(doc)` 返回关联原生可编辑尺寸的 Part 文档对象。`cadquery` 沿用返回单实体 `cq.Shape` 的 `make_model(variant)`。工具没有路径、基准、运行程序或归档参数。

**受管对话的补答**　`ask` 不构建。尝试查询返回 `state=awaiting_input` 与 `source_dialogue.{message_id,clarification}`，其中 `clarification` 含 `need=source_question` 和模型的原问句 `message`。下一条 `messages` 使用新 `submission_id`，沿用原来的 `base_preview_id` 与 `source_commit_id`（空白新建均为 null），`source_context.clarification_of` 填提问尝试 ID，`expected_input_revision` 填该次输入修订。不同时提交 `correction_of`。勾选的同版新标注追加到原顺序末尾。仅文字补答可传空 `attachments`，由宿主沿用原标注。另发新要求省略 `clarification_of`。

服务端先查幂等回执，再核对当前提问和设置代次。每个会话仅保留当前问题，配置内存至多保存 64 个待回答会话。累计问答按紧凑 JSON 限 8192 字节。换配置、服务重启或问题失效时停止恢复，`source_clarification_stale` 提示另发完整要求。浏览器无需重发源码片段或模型历史。

API 冻结 `managed-source-root/v1` 检查点，协调 Agent 在本次尝试目录写入源码并调用私有 `build-source`。API 对照已接受消息、会话、修订及完整源码，沿用无挂载的 CAD runner。首次预览的 `base_preview_id` 与 Git 父提交均为 null，CAD 的 `model_uid` 由会话给出。根版可继续作为已有源码编辑的明确基准。原生版本的 CAD 身份标记为 `managed-freecad-v1`，保留 `model.FCStd`。清单中的 `native` 绑定原生文件摘要、重开后导出的 BREP 摘要、结果特征和一个可编辑尺寸。归档缺项即失败。

受管原生续改复用 `annotation` 与 `source_context`，可勾选本版多个面、边或零件。API 核对消息、提交与几何索引。模型按冻结顺序看到从 1 开始的 `picks`，通过 `inspect_pick` 查询局部几何。只有跨工件修改才需在模型补丁中传 `target_pick`，由服务端校验并冻结，客户端不能直接写入。目标唯一时宿主自动绑定。选区跨版或无法解析时不请求模型、不发补丁。涉及至少两件时可按需指定一对计算交集和最小间隙。`measurement.volume_mm3` 为实体交集体积，`minimum_gap_mm` 为非负距离，未求出距离时为 null。API 的 `progress` 事件保留 `measured_preview_id` 和 `measurement`。后续模型请求只接收后者，模型可继续读取、追问或提交修改。见[工具契约](agent-tools.md#受管对话的工具粒度)。

受管对话可按需对同版两个不同面或边调用 `measure_gap`。宿主把标注编号还原为已核验的原生引用，调用与浏览器相同的 `cad-review`。每次实测写入 `progress` 事件的 `payload.measured_preview_id` 和 `payload.measurement`，后者含 `tool`、`ok`、`revision`、`picks`、`distance_mm`、`points_mm`。模型通过 `gaps` 读取最近五条实测回执，补答沿用原编号。重复请求同一对时复用已知值，不再计算。单独测量不产生子版。

受管 FreeCAD 续改可在 `source_context.correction_of` 指定同会话已完成修改的预览 ID。`base_preview_id` 和 `source_commit_id` 必须指向该候选的原父版，`expected_input_revision` 仍按发送时的会话填写。API 从已接受记录读取原请求和引用，当前消息只写用户补充。新结果是同父的独立子版。`preview` 事件的 `payload.source_edit` 分列模型自述 `model_intent`、核定的父版与目标工件、几何差异的增减体积（mm³）。缺项不推断。

原生续改沿用所选提交的引擎。模型按需读取的窗口可附 `read.lengths_mm`，键为 `对象名.属性名`，值来自该次 Git 提交内的 `parameters.json`。此映射仅供理解原件，不能直接写入。子版须通过同一原生归档校验，几何差异绑定该次选定的父版。

`base_preview_id` 和 `source_commit_id` 可为 null，表示没有可信活动源码目标；API 不从选中附件或 `current_preview_id` 猜测。Web 按会话记住用户明确选择的 Viewer，发送时才解析其当前冻结预览和源码 commit。常规模型、归档剖面及已成功归档的参数 Viewer 均可指向自己的版本；同一参数标签从 B 完成到 C 后，发送必须解析 C，而非标签名中的 B。构建中、等待发送、输入无效或失败的参数草稿仍显示上次成功图形，但不能以该图形或旧目标执行；数值未变且没有待执行构建的输入仍属于当前归档。差异、历史笔迹/截线回放、补充材料不成为编辑目标。

查看旧附件只显示原引用，保留独立选择且仍打开的编辑 Viewer；用户明确点击历史版本或其普通标签则选择该版。关闭目标会明确清除选择，初始化、刷新或关闭后的自动焦点不会静默选择另一个旧标签。没有显式选择时，待答消息只能从当前可编辑 Viewer 恢复与原冻结预览/commit 完全相同的追问目标；未完成草稿不能触发此回退。整个上下文进入提交摘要与重试快照，切版不会改写已发载荷。可选 `clarification_of` 为当前待答的消息源码尝试 ID，未提供时省略。

逐尝试 Docker 的离线源码策略接收明确尺寸命令，以“开口半径改为”或“通孔半径改为”开头；“请修改标注的模型”“请调整标注处”“请把孔改一下”只进入有界追问。当前追问的裸毫米值可进入补答判断；通孔回合还接受范围答复以便明确追问，但只有本轮完整确认四孔范围和半径（如「四个都改，通孔半径改为 1.9 mm」）才可授权共享通孔参数修改。普通聊天或只有附件仍不触发执行。首条建模要求至少包含一个本轮已勾选的模型标注。API 核对目标同会话、归档 commit、输入修订；源码文字限 2 KiB，序列化目标沿用尝试的 32 KiB 上限。

有上下文的成功消息回执及历史记录额外返回原 `source_context` 和不可变 `source_dispatch`：

| `source_dispatch` | 含义 |
| --- | --- |
| `{status:"disabled"}` | 当前执行路径不可用，仅保存消息。例如未解锁时发送选定方垫片的自由文本厚度要求。 |
| `{status:"no_action"}` | 此次没有受理建模尝试，例如基准不属于受支持的固定方垫片。 |
| `{status:"accepted",attempt_id,base_preview_id,source_commit_id}` | 消息、冻结附件、尝试及关联在同一 SQLite 写事务接受，输入修订加一。受管模式随后由监督器执行。 |
| 上述 `accepted` 另含 `decision:"provider_source"` | 受管源码决策已受理。按消息对应尝试查询结果。模型回复、读取和冲突本身不产生预览。空白新建可从该尝试的根预览取源码与 STEP。已有源码修改成功后可从对应子预览读取差异与源码。 |
| 上述 `accepted` 另含 `decision:"provider_parameter"` | [在线改参](#单-worker-的方垫片单参数编辑)或[追加通孔](#选定方垫片追加通孔)的受理标记。是否进入建模队列须查询 `worker_job`。 |

首发返回 `201`，相同 UUID 与相同内容重发返回 `200` 及原消息、原结果；不会按新的配置、焦点或当前修订重新分类，不新建尝试。原结果若指向尚未由监督器接管的 running 尝试，启用的监督器可跟随该同一尝试；完成或正在受管的尝试不重复启动。这一行为不代表任意 API 中断后的完整恢复保证。未传上下文的请求保持旧回执形状。

目标缺失返回 `422 source_target_required`，没有归档源码返回 `422 source_unavailable`，目标 commit 错配返回 `422 source_target_mismatch`，首条无标注返回 `422 source_reference_required`；跨会话沿用 `422 invalid_reference`。修订过期、会话正在执行或清理、追问过期分别返回 `409 revision_conflict`、`409 agent_busy`、`409 source_clarification_stale`。这些拒绝回滚整条消息与执行，不留下只保存未执行的半次接收。

受管 `SourceGoal.message` 由 API 从已冻结消息生成：`message_id`、本轮 `attachments`，每项包含完整 `attachment` 及其原 `source_commit_id` / `cad_identity`（存在时），以及可选 `clarification:{attempt_id,need,text}`。未勾选标签不在该轮输入中，补答不自动继承上轮附件；旧版标签保留旧预览和身份，不能改写目标 commit。该元数据只作为参考，当前策略用文字中明确命名的参数和真实源码工具结果定位补丁，没有通用几何到源码语句映射。

尝试查询对消息来源的执行返回 `source_dialogue.message_id`，补答另带 `clarification_of`；待答时仍带 `clarification:{need,message}`。工作台把现有回复、操作日志和候选卡关联回该消息，已自动接受的消息不再显示第二个样件执行按钮。补答仍通过普通 `messages` 提交新 UUID，要求原基准/commit 与当前追问一致。中心开口的单参数缺值仍可用裸毫米值补答；通孔回合必须在同一条新消息中同时确认四孔范围和明确半径，不能继承旧消息的范围。未确认、裸 `1.9 mm` 或「只改这个」返回 `source_dialogue.clarification.need: "source_bore_scope"`，不运行源码工具或 CAD。完整确认四孔但通孔尺寸无效时返回 `source_bore_value`，其问句同样要求下次同时重述范围与数值。多目标请求不按一个裸值补全。已有 `source-dialogues`、`source-edits` 和样件孔深接口继续可用。

`SourceBoreScope` 沿用既有 Ask 事件、终态检查点及 `awaiting_input`，不新增 HTTP 输入字段或 Agent 工具。问句明确共享 `hole_radius` 影响四个通孔及相连的三个锥形孔口；勾选一个孔只提供该版参考，不能据此许可改四孔。旧 `c65d317` 的值追问与裸值补答不含这份范围确认，历史记录保持原样，不能重新解释为已授权。

专项复跑入口为 `tests/message_source_dialogue_browser.py`，用于核对正常消息、选中快照、追问、单参数补答、幂等、原归档及真实 CAD；运行结果应以当次记录为准。

## 工作台样件孔深命令

这组入口使用 `--agent-image` 启用的受管监督器。会话 GET 在此配置下返回 `sample_recess_edit_available: true`，固定的公开 B 版预览返回 `sample_recess_wall: "fan-seat/face-0011"`。浏览器仅在同一会话中，给已发送且引用该预览孔壁的文字标注显示动作。样件命令继续读取已保存消息；带源码上下文的普通消息另按上节原子接受源码尝试。

| 请求 | 请求体与约束 |
| --- | --- |
| `POST /v1/sessions/{id}/sample-recess-edits` | `{expected_input_revision, message_id, attachment_id, depth_mm}`。从该会话的持久消息读取附件，核对固定的 B 版 CAD 身份、标注原版本和孔壁。新尝试要求会话闲置。 |
| `POST /v1/attempts/{id}/correct-sample-recess` | `{input_revision, depth_mm}`。仅限当前仍在运行的样件尝试。API 从原尝试和持久附件确认同一基准与标注。新值应不同于当前目标。 |

两条命令都要求 `0 < depth_mm < 6` 且不同于 B 版的 `1.8` mm。返回 `201` 时，响应为已保存的尝试，包含新 ID、输入修订、`sample_recess_edit` 和原样的 `acceptance_event`。后者是同事务写入会话事件流的 `attempt_started` 或 `attempt_corrected`，包含事件 ID、会话 ID、尝试 ID 和 `payload.input_revision`。尝试 GET 的 `sample_recess_edit` 仍返回 `{message_id, attachment_id, depth_mm}`，供 UI 将事件和候选关联到原消息。浏览器由读侧事件重建同一回执。会话 GET 的 `current_preview_id` 只在快照归档时推进。

纠偏事务将旧尝试标为 `superseded`，分配新目录和空检查点。`attempt_corrected.payload.previous_attempt_id` 指向旧尝试。旧容器仍在启动或清理时，API 也可提交事务并返回 `201`。同一会话可继续用最新尝试 ID 和修订纠偏。监督器确认旧容器移除后才启动最新目标。中途被取代的修订保留各自的回执和 `superseded` 状态，可能没有启动过容器。若无法启动实际选中的目标，或无法确认旧容器已移除，受影响的当前尝试进入 `failed`。CAD 启动后，Agent 经受限 socket 写入的 `progress` 另有 `payload.stage = "cad_build"`。

- 未配置受管进程返回 `503 agents_disabled`。范围无效或命令附件不匹配返回 `422 bad_input` 或 `422 invalid_reference`，未知消息或尝试返回 `404 not_found`。
- 会话已被占用且无法接受该请求时返回 `409 agent_busy`，提交使用旧会话修订返回 `409 revision_conflict`，对已接替或已完成尝试纠偏返回 `409 stale_attempt`。本次 API 进程未管理该会话的当前目标时返回 `409 agent_not_managed`。超时或回执未收到时读会话当前 ID 与尝试，浏览器根据 API 状态更新可用动作。
- 精确剖面经过 `POST /v1/previews/{候选 ID}/cad-review`。用户从历史附件打开原 B 版。

## 已归档 CAD 差异

Compare 当前只读取候选已归档差异，不触发两版计算；缺报告不等于几何无变化。现存冻结 pair 不能原地追加 Diff，直接支持需另行确认派生比较结果及资产寻址合同，当前未提供该入口。[对应 API 契约](api-contract.md)

工作台从候选 `snapshot.artifacts` 下载 `diff/diff.json` 与清单指向的 `diff/removed/model.glb` 或 `diff/added/model.glb`。这是原有的按预览归档下载接口。差异清单提供 `cad-geometric-diff/v1`、`before`、`after`、内核确认的区域及其体积、包围盒与资产摘要。阅读方按会话的 `base_preview_id` 解析基准，将清单的两个 CAD 身份与两份冻结预览核对。空 `changes` 表示内核没有检出区域变化；缺少清单表示未提供差异证据。 多工件清单以已归档工件 ID 标记每条变更，区域路径使用 `diff/<change_id>/<side>/model.glb`；区域 GLB 同时绑定变更与工件。每一版都必须有对应工件引用。

区域 GLB 由候选的归档资产 URL 下载。浏览器核对字节数与 SHA-256，并检查区域 GLB 内的增删方向、基准和候选 CAD 身份及坐标系。剖面对两个版本使用相同的 `cad-review` 参数。容器、SQLite 和 HTTP 路由由已有契约提供。

`comparison_section` 保留既有 `cad-part-comparison/v1` 多件绑定，并为受支持的根级单件 legacy 报告增加受限兼容：`comparison_id = legacy-diff:<原始 diff/diff.json 的 SHA-256>:solid-difference-1`。这个 ID 是只读查询绑定，不写回报告。before 必须匹配候选持久 `base_preview_id` 指向的完整身份，after 匹配候选本身，实际根级部件相同，且报告只有唯一受支持 change；没有多件 `parts` 不靠伪补清单解决。所选侧必须有已归档区域，API 与 CAD 解析器核对报告/manifest 的区域路径、摘要和长度，拒绝错误摘要、未知/重复 change、错部件、空侧或混装字节。

区域查询只读取对应的 `diff/removed/model.brep` 或 `diff/added/model.brep`，不重算布尔差，不替换为两份完整模型。成功响应同时绑定输入区域摘要与本次切面的截线 BREP 摘要，二者不能互换。普通 `section` 仍查询完整模型；Web 保留 legacy `difference-region` GLB 校验，将它与区域查询绑定区分，不伪装成多件 GLB。接口、DTO、存储和冻结归档不变；此次是既有操作接受报告类型的受限语义扩展。[对应 API 契约](api-contract.md) · [对应 API 契约](api-contract.md)

旧 legacy GLB 若省略 `part_id`，只读查询可由两版相同的唯一根部件和报告确认身份；显式空值或错误部件仍拒绝。新参数候选的严格收包校验不因此放宽。legacy 查询绑定错误统一返回 `422 bad_input`，没有修改缺报告旧候选或为其生成新差异。

## 版本化手调参数

`GET /v1/previews/{id}/editable-parameters` 返回：

```json
{
  "preview_id": "选中的 API 预览 ID",
  "profile": "fan-seat-b-counterbore/v1",
  "manual_rebuild_available": true,
  "parameters": [
    {"id": "recess_depth_mm", "type": "number", "unit": "mm", "minimum": 0.1, "maximum": 5.9, "step": 0.01, "value": 1.8}
  ]
}
```

声明绑定冻结的预览版本。内置 profile 注册仓库中 B 版的确切 manifest SHA-256。通过此 profile 手调成功并归档的候选继承声明，值读取该快照的参数记录。旧 STL、A 样件和未注册的历史 CAD 快照返回 `profile: null` 和空参数数组。受管 Agent 未配置时仍可读取已注册声明；普通模式的 `manual_rebuild_available` 为 false，显式单 Worker 模式下公开 B 和内置方垫片的例外见下文。未知预览返回 404。

| 请求 | 请求体 |
| --- | --- |
| `POST /v1/sessions/{id}/parameter-edits` | `{submission_id?,expected_input_revision,base_preview_id,parameter:{parameter_id,value}}`。基准必须属于空闲的目标会话且已声明该参数。 |
| `POST /v1/attempts/{id}/correct-parameters` | `{submission_id?,input_revision,parameter:{parameter_id,value}}`。路径引用当前运行的手调尝试，继续使用它的原基准。 |

工作台为每次手调或纠偏生成独立的 `submission_id`（小写、带连字符的非零 UUID，格式非法返回 `422 bad_input`）。首次受理返回 `201` 和新尝试。尝试和 `acceptance_event.payload` 都回显该 ID。相同 ID、入口、路径目标和参数请求重放返回 `200` 与首次受理时的完整回执，即使任务已撤回、完成或已有后继。改动任一绑定字段返回 `409 submission_conflict`。省略 ID 的旧请求仍走原修订校验。查询当前状态用 `GET /v1/attempts/{id}`，自动恢复的尝试继承原提交 ID。

两条写入口沿用[样件孔深命令](#工作台样件孔深命令)的纠偏和失败语义。只接受有限数值，区间 **0.10–5.90 mm** 含端点，步进 **0.01 mm**。无效 ID、范围或步进为 `422 invalid_parameter`，表达式、额外字段或非数字为 `422 bad_input`。等于基准值或正在构建的值返回 `422 parameter_unchanged`，保留已接收的尝试。其他错误包括 `422 parameters_unsupported`、`422 invalid_reference`、`409 revision_conflict`、`409 stale_attempt`、`409 agent_busy` 与 `503 agents_disabled`。

手调尝试的响应及查询包含 `parameter_edit: {parameter_id,value,result_preview_id}`。运行、失败和被接替时结果 ID 为空。成功时结果和同一 `input_revision` 的 GLB/BREP 在一个事务归档。校验候选的生成参数与当前目标，拒绝不匹配结果或缺少候选的完成请求，返回 `422 parameter_snapshot_mismatch`。纠偏使用已有 `attempt_corrected` 事件、写入围栏和旧容器清理流程。Agent 的构建进度仍是会话运行事件，手调流程无须创建对话消息或标注。

工作台用按预览读取的声明显示范围和步进。用户在参数草稿输入后停顿，或按 Enter 提交。客户端按提交 ID、接收事件、尝试 ID、输入修订、基准和目标值核对回执，只采用仍属于当前输入的完成尝试。一次成功切换后，草稿模型、精确剖面和导航器均用该 `result_preview_id`。历史视图仍读取各自原有的预览 ID。查阅同一快照的 CAD 响应仍须核对查询自身的切面 ID 和修订。响应不确定时先查询会话和尝试，保留原请求供显式重试。构建失败时保留上次成功结果。模型审批、切片确认和队列仍按原快照 ID 查阅，新候选需单独审批、切片与确认。 [手调结果与测量串联验收](parameter-measurement-integration.md) · [UE-07 浏览器验收](parameter-workbench-validation.md)

## 显式单 Worker 领取契约

`marker-api --single-worker` 显式开启此模式，须同时提供生产 Web 和 CAD Python，不能与 `--review-only`、受管 Docker、`--scripted-replay` 或 `--initial-project-decision` 混用。未启用时原完整 `AgentSupervisor` 保持原行为。这里支持受限的只读 STEP 导入。`POST /v1/sessions/{sid}/parameter-edits` 支持公开 B 声明的 `recess_depth_mm` 和核验通过的内置方垫片单个声明参数。普通消息支持[可选首件](#单-worker-的可选首件)、[本地改径](#单-worker-的方垫片改径)和[在线单参数编辑](#单-worker-的方垫片单参数编辑)。它是可信 localhost 单人 HTTP，没有 Worker 凭据认证或多用户权限隔离。

自 schema 14 起保存全 Store 的不可变 owner 和任务领取状态，不新增租约、凭据或自动接替记录。参数接收继续返回 `201` 和冻结 attempt，同时在同一事务保存 `queued` job。会话已有 queued/reserved/claimed 返回 `409 worker_job_pending`；不支持的生产路径返回 `422 remote_worker_unsupported`，原参数值、预览归属和修订校验继续适用。`manual_rebuild_available` 在此模式仅对公开 B 的孔深声明和通过 `washer_base` 核验的源码参数声明为 true。

| 请求 | 输入与响应 |
| --- | --- |
| `POST /v1/worker/jobs/claim` | `{worker_id}`。首次调用固定整个 Store 的 owner。无任务返回 `{job:null,resumed:false}`。新预约返回 `job.state="reserved"` 和 `resumed:false`。重领返回原任务和 `resumed:true`，保留当前阶段。 |
| `POST /v1/worker/jobs/{id}/confirm` | `{worker_id,input_revision,journal_id}`。Worker 持久化预约后才能发送。API 核对 owner、原任务、当前修订和 running 状态，绑定唯一日志 UUID。成功返回 `{job,journal_id}`，其中 `job.state="claimed"`。在当前尝试仍运行时，以同一日志重试返回相同授权。 |
| `GET /v1/worker/jobs/{id}?worker_id=<UUID>` | 返回 `{job}`，只允许原 owner 读取。查询和重领都不返回 `journal_id`。 |
| `POST /v1/worker/jobs/{id}/complete` | `{worker_id,input_revision}`。原 owner、原 revision 且 attempt 为 `completed`、`failed` 或 `superseded` 才可结算，包括确认前已取消的预约。返回 `{job,released:true}`，重复结算保持原结果。该请求不能发布候选或结束 running 尝试。 |

job 含 `id`、`attempt_id`、`session_id`、`input_revision`、`base_preview_id`、`goal`、`state`、`worker_id` 和 `attempt_state`。`id == attempt_id`。Worker 和日志 ID 都须为规范 UUID。同一 Store 只有一个预约或已授权任务。重复领取的 `resumed` 只说明任务曾被领取。只有 `reserved` 证明尚未授权，允许在首次回执丢失后补建日志。已授权或旧版的 `claimed` 一律不凭重领启动 CAD。该协议没有超时接替。

这四个路由仅在显式模式注册，请求体上限 1 KiB，响应 `no-store`。冲突返回 409。owner 不符为 `worker_owner_mismatch`，修订不符为 `revision_conflict`，旧尝试不能确认执行（`stale_attempt`），换日志或跨任务复用日志为 `worker_confirmation_mismatch`，未终态结算为 `worker_job_running`。已授权且尚未结算时，先核对原日志再报告取消。单 Worker 任务的通用进度、检查点、候选和完成写入在排队和预约期间返回 `worker_confirmation_required`，结算后返回 `stale_attempt`。STEP 沿用 `step_claim_required`。

STEP 专用 job 增加 `step={project_id, session_id, attempt_id, sha256, byte_length}`，`base_preview_id=null`，修订固定为 1。Worker 使用 `claim={worker_id,input_revision,step}` 原样回传绑定。两个 POST 都要求该 Worker 已取得原任务的执行授权。仅预约时均返回 `409 step_claim_mismatch`。API 同时核对项目归属、摘要、长度、当前修订和运行状态。

| 请求 | 输入与响应 |
| --- | --- |
| `POST /v1/worker/jobs/{id}/step-input` | 请求体为 claim，最多 1 KiB。返回 `{data_base64}`，Worker 必须复核字节数和 SHA-256。 |
| `POST /v1/worker/jobs/{id}/step-result` | 成功提交 `{outcome:"ready",claim,snapshot}`，失败提交 `{outcome:"failed",claim}`，最多 12 MiB。返回当前导入回执。与通用完成接口分开，之后仍需按原协议结算。 |

专用 snapshot 使用原 `cad-sample-snapshot/v1` 校验，`source_files={}`，清单来源为 `{kind:"frozen_step",path:"origin.step",sha256,byte_length,read_only:true}`。除四项必需几何产物外只允许 `origin.step`，必须与暂存输入逐字节一致。API 在发布事务内再次检查领取和尝试资格。通用候选、检查点、进度和完成写入不能代替 STEP 结算前的结果提交。全部专用响应设为 `no-store`。Worker UUID 依旧只标识本机归属。

API 与 Worker 必须配对升级。Worker 在独立卷原子写入并同步 `active.json` 和父目录，收到匹配的确认后才进入执行阶段。丢失确认回执时只用原预约日志重试。日志进入 `claimed` 或更晚阶段后重启仅对账。API 已授权却缺失日志时一直阻止新启动和结算。详见[领取状态机与双项目故障验收](state-machines.md#显式单-worker-的持久领取)。

通用复跑入口为 `python3 tests/compose_worker_http.py --help`：在专用空 Compose 卷运行 `--phase task --state <本机文件>`，停止 Worker、重启 API 后用同一文件运行 `--phase reopen`；脚本核对固定参数的真实结果及旧档读回，不代替其余恢复场景。

### 单 Worker 建模状态与撤回

在 `--single-worker` 模式，`GET /v1/sessions/{sid}` 对当前尝试、`GET /v1/attempts/{aid}` 对指定尝试返回可选的 `worker_job`，例如 `{"phase":"queued","can_stop":true}`。仅公开 B 手调、方垫片首件和方垫片单参数作业带此字段。等待在线决策或追问时没有作业。会话与尝试原有的 `state` 保持不变。读取阶段无需提供 Worker 身份，响应禁止缓存。

仅会话 GET 可额外返回顶层 `"recent_worker_claim_rejection":"worker_owner_mismatch"`。API 在全局领取位置空闲、同一尝试排在队首期间，实际多次拒绝了身份不符的 `POST /v1/worker/jobs/claim`。这些拒绝至少跨 1 秒，相邻间隔和最近一次距今均小于 5 秒。原身份通过领取检查、离开队首、过期或 API 重启后不再返回。没有该字段时 Worker 状态未知。轮询间隔过长也可能没有提示。

原因码同时附带 `recent_worker_claim_rejection_ttl_ms`。API 将本次拒绝记录的剩余有效期向下取整到 250 毫秒，不足 250 毫秒时两个字段都省略。浏览器从发出本次会话 GET 时开始扣减有效期。即使下一次轮询卡住，到期也恢复「Worker 状态未知」。迟到的旧响应不能重新点亮提示。

该提示只说明 API 拒绝过领取请求。单机接口没有 Worker 凭据认证，无法证明请求来自哪个进程、是否丢卷或 Worker 是否存活。诊断不接受客户端自报，不回传标识、路径或日志。空队列、已有预约或执行、单次拒绝、其他入口的身份错误和等待时长都不能触发提示。`GET /health` 仍只检查 API。见[排队时检查 Worker](compose-deployment.md#排队时检查-worker)。

| phase | 含义 |
| --- | --- |
| `queued` | 当前修订已入队，尚未领取。仅此阶段 `can_stop=true`。 |
| `reserved` | Worker 已预约，尚未确认执行。 |
| `authorized` | 已绑定启动日志，尚未收到 CAD 启动进展。 |
| `running` | 已收到 `cad_build` 进展，尚无尝试终态。进展不能证明进程当前仍存活。 |
| `settling` | 尝试已有结果，仍等待原 Worker 结算，项目继续占用。 |
| `completed`、`failed`、`superseded` | 已结算，结果见尝试。 |
| `cancelled` | 用户在领取前撤回，项目已释放。 |
| `unknown` | 无法证明当前阶段，例如旧领取没有预约记录。禁止撤回。 |

会话运行块的「取消排队」显式提交 `POST /v1/sessions/{sid}/attempts/{aid}/stop`，请求体只接受 `{"input_revision":N}`。成功返回 `200` 和 `{session_id,attempt_id,input_revision,status:"cancelled",event_id}`。API 同事务将作业置为 `settled`、尝试置为原有的 `failed`、会话置为 `idle`，写入带可见消息的 `progress`（`code=worker_job_cancelled`、原修订）和 `attempt_finished`（`outcome=cancelled`）。`event_id` 指向该进度事件。原消息、检查点、预览和修订均保留。原绑定在重启或新尝试开始后仍可重复 POST 读回同一回执。Web 回执丢失后只刷新 GET。

关闭原提交页后，在同一浏览器、同一来源打开原会话。手调运行块的「恢复排队控制」只用 GET 核对项目成员、原归档与源码、受理事件、会话和尝试，要求同一修订仍为 `queued` 且两处 `can_stop=true`。同源独占锁可用且无人持有时，才显示「取消排队」。点击后再次核对，再按原尝试与修订提交。缺本机草稿、请求或回执不符、其他标签持锁或任务已被预约时不恢复。打开和轮询均不自动提交、纠偏或撤回。

未知尝试返回 `404 not_found`，串会话返回 `422 invalid_reference`，修订不符或已失效的建模尝试返回 `409 stale_attempt`。尚无作业、非建模尝试、STEP 或已预约及执行中的建模作业返回 `409 worker_job_not_queued`。撤回与领取共用 SQLite 即时写入边界，预约先提交即禁止撤回，授权和结算仍只走原协议。详见[状态机与复验](state-machines.md#显式单-worker-的持久领取)。

## 事务、限制与错误

开始新尝试先比较 `expected_input_revision`。每次 Agent 写入在 SQLite 事务内核对当前执行 ID 和输入修订号；预览、检查点、结束还要求 `running`，文字允许在仍为当前的 `completed` 执行上追加。新快照校验后，CAD 基准关联、所有字节、预览、当前指针和事件在同一事务提交。旧执行晚到不能覆盖新版或已归档资产。

新尝试保留旧预览，直到新快照提交才移动当前指针。客户端应检查预览的 `input_revision`。普通新目标从空检查点开始。POST 没有幂等键，网络结果不确定时可先读会话、预览和事件。

`POST /v1/attempts/{id}/resume` 用于已停掉的 Agent，由操作者提交旧执行的 `input_revision`。API 在事务内验证该执行仍是当前 `running` 尝试并且存在检查点。API 把原目标、基准和检查点复制到新 ID，分配新目录，递增修订号并使旧尝试失效。原候选指针保持指向上次成功归档的预览。事件 `attempt_resumed` 的 `payload.previous_attempt_id` 指向被接替的尝试。原执行已结束、已被接替或修订不匹配时返回 `409 stale_attempt`，无检查点时返回 `409 no_checkpoint`。如果响应丢失，读取会话的当前执行以判断接替是否成功。

成功提交预览时传 `"complete":true`，可在归档资产、更新当前指针和追加 `preview` 事件的同一事务内终结执行，并追加 `attempt_finished`。该执行随后处于 `completed`，会话为 `idle`。这让 Agent 的最后一次发布只有完整提交或未提交两种可观察结果。省略 `complete` 时仍允许继续追加预览。具体的计划检查点和恢复命令见 [M2 Agent 验收](m2-agent-validation.md)。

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

启用 `--agent-image IMAGE` 后，`POST /v1/sessions/{id}/managed-attempts` 接收普通尝试的请求形状。基准预览必填。返回 `201` 代表已登记执行，容器随后启动。一个会话有受管尝试在运行、启动或清理时，再次创建受管尝试返回 `409 agent_busy`。普通尝试仍可用于导入 PR #6 的固定样件。

对当前运行的受管尝试调用 `POST /v1/attempts/{id}/replace-agent`，发送 `{"input_revision":N}`。成功时 API 安装替代尝试的写入围栏，等待旧容器移除并返回 `201` 和新尝试，新容器在后台启动。失败语义沿用 `stale_attempt` 和 `no_checkpoint`。观察到容器意外退出时，API 核对尝试状态与检查点并使旧尝试失效。旧容器清理完成后至多自动接替一次。没有检查点、恢复后再次异常、或者启动失败时，该尝试进入 `failed`。清理无法确认时停止该会话的受管启动并记录错误，API 重启时核对该数据目录的容器。未配置管理功能时受管入口返回 `503 agents_disabled`。

样件和手调参数的纠偏回执只依赖尝试事务。监督器在每个会话内保留最新已接受的目标，等待正在执行的 `docker run` 返回可确认的结果，清理旧容器后再安排最新目标。同一执行只有一个受管启动占位。启动结果或移除无法确认时，该会话的受管启动保持阻塞。浏览器刷新从已提交的会话事件恢复回执。[生产浏览器验收](cold-start-cad-corrections-validation.md)

容器通过独立 Unix socket 读取自己的尝试和明确的基准，并在本尝试内提交检查点、完整候选、事件和候选补充材料。其他 HTTP 路径在该 socket 上返回 `403 agent_scope`。管理员仍通过普通 API 访问会话与历史。见 [rootless Docker 复现](managed-agent-validation.md)。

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

切片进程或归档验证失败时进入 `failed / slice_worker_failed`。启用切片的 API 重启时把仍处于 `running` 的旧作业标记为 `failed / slice_interrupted`。可从同一个审批创建新作业。旧作业没有可确认输出。这里的确认操作只记录切片对应的审查决定。真实入口、逐盘结果和重打包回归见 [M3 切片验收](m3-slice-validation.md)。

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

其他错误包括已知切片未经明确确认（`409 queue_slice_unconfirmed`），确认 ID 或凭证摘要和指定切片不符（`409 queue_confirmation_mismatch`），未知切片、队列项或清单外文件（`404 not_found`）。无效分页范围、未知请求字段返回 `bad_input`。此处 `printable` 仅为本机待打印归档就绪状态。用真实 H2C 双盘从 HTTP 复现见 [M4 队列验收](m4-queue-validation.md)。

工作台从队列复核只使用 GET。单项必须匹配已选择的队列 ID、序号及完整 `binding`。客户端按冻结的审批核对来源预览和源码版本，按原切片和确认核对回执，通过队列文件地址读取配置与指定盘 G-code。校验失败时清空刀路并允许重试原项，不切换到当前候选。详见[浏览器复验](compose-deployment.md#复用公开双盘归档)。

## 预览源码 Git 版本

完整快照通过验证、当前尝试仍具备写权限后，API 为新候选归档源码 Git commit。预览成功响应与之后的预览查询返回 `source_commit_id`。它是本地 Git 的完整对象 ID，由 API 生成；普通消息的可选 `source_context` 回传已读取的值用于校验，不创建或指定任意 commit。顶层 `model_uid` 来自会话，仍与 producer 的 CAD 身份分开。Git 使用明确基准已有的登记 commit 作为父节点。较早的预览缺少登记时省略 `source_commit_id`。

`GET /v1/previews/{id}/source-version` 返回 `preview_id` 和 `source`。已登记的 `source` 包含 `model_uid`、`source_commit_id`、可空的 `parent_commit_id` 及文件清单，每项给出 Git 相对路径、`sha256` 和 `byte_length`。API 核对 Git 引用、父提交及冻结字节。未登记的早期预览和只读 STEP 预览返回 `source: null`。STEP 的 `source_python` 为空字符串，无 `source_commit_id`。未知预览返回 `404 not_found`，已登记的 Git 源缺失或损坏返回 `503 source_git_unavailable`，读取不缓存。写入 Git 失败同样返回 `503 source_git_unavailable`，候选、事件、当前指针及本次提交附带的完成状态均未生效。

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

升级前已存在的正式记录保留可空的 `source_commit_id`，仍可读回、幂等重试或下载。对未记录源 commit 的历史候选创建新发布返回 `409 release_source_unrecorded`。新发布与下载校验所登记的 Git 内容，缺失或损坏使用 `409 release_archive_unavailable`。 [源码 Git 验收](cad-source-git-validation.md)

已占用的 SemVer 对不同绑定返回 `409 release_version_conflict`。已知切片未经确认返回 `409 release_slice_unconfirmed`，选定会话、预览、manifest、确认或 3MF 摘要错配返回 `409 release_selection_mismatch`。来源或切片归档不可用时，发布与下载返回 `409 release_archive_unavailable`，已存在的发布元数据仍可读取。API 验证 manifest、STL、BREP、源码清单及各源文件、实际切片凭证及全部归档文件。未知资源返回 `404 not_found`，SemVer 无效返回 `422 release_invalid_semver`。正常发布不会新建切片或队列项。 [浏览器复现](local-release-validation.md)

## 可复现验收

```sh
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
```

`cargo test` 调用 Python 标准库 HTTP 验收，启动编译后的 API 与独立假 Agent，使用临时目录和动态端口。CI 使用 Rust 1.96.0。独立调试脚本可先 `cargo build --locked --bins`，再运行 `python3 tests/http_contract.py`，或使用 `--bin-dir` 指定构建目录。

覆盖完整 A+A、B+B 快照及基准、原始资产下载、面/边解析和重启读回；混装 STL/GLB/索引、无效源码包及旧载荷拒绝且不部分写入；schema 1 数据迁移保留；旧执行晚到、跨版标注、事件回放和并发输入修订冲突。范围与边界见[快照校验](snapshot-validation.md#验证范围)。

上述默认回归使用固定快照。专用云的真实验证见 [M4 队列验收](m4-queue-validation.md)、[M3 切片验收](m3-slice-validation.md)、[CAD 样件验证](cad-samples-validation.md)和 [M2 容器接替](managed-agent-validation.md)。

### 本地样件回放（#60 / #64）

仅在 loopback 实例显式设置 `MARKER_SCRIPTED_REPLAY=1`（API `--scripted-replay`）并配置托管 Agent 与 CAD Python 后，工作台的原样件孔深命令才选择回放。请求使用同一个 `POST /v1/sessions/{id}/sample-recess-edits`，仍要求引用公开 B 样件的已发送孔壁标注。会话和样件尝试返回 `scripted_replay: true`，真实 `201` 附带原有 `acceptance_event`。自由文字依然是评审记录。

首句与工具进展以 `scripted_reply` / `scripted_tool` 阶段持久化。候选入库时，API 在同一事务更新尝试的既有检查点，供 `sample_recess_edit.archived_preview_id` 读侧显示。接替者只可补齐该 UUID 对应的固定精确剖面。补充与完成状态原子提交，同一提交重试返回原事件。不同修订的晚到写入仍返回 `409 stale_attempt`。

本地回放启用时，原样件入口的 `depth_mm` 可省略或为 null。此时输入取自该请求引用的已保存消息及孔壁附件。回执中的深度为 null，Agent 提交检查点后轮询可读取已决定值。原纠偏入口用可选 `source`（`message_id`、`attachment_id`）引用同一冻结孔壁的新消息。文字纠偏要求新消息且保持原基准。传数值的请求沿用原行为。

若文本不足以决定，Agent 用 `POST /v1/attempts/{id}/events` 发送 `{input_revision,stage:"scripted_reply",message,clarification:"target"|"depth"|"valid_depth"}`。该写入仅允许当前尚无检查点的文字回放。API 核对标准问句后原子写入追问事件、`scripted-cad-clarification/v1` 检查点和 `attempt_finished(outcome=awaiting_input)`。成功返回 `201` 及追问事件；重复或迟到写入返回 `409 stale_attempt`。会话为 `idle`，当前预览保留。

`GET /v1/attempts/{id}` 显示 `state: "awaiting_input"` 及 `sample_recess_edit.clarification: {need,message}`，深度仍为 null，且没有 `archived_preview_id`。补答先走原 `messages` 保存，再向 `sample-recess-edits` 传当前 `expected_input_revision` 和新消息的附件。同一冻结孔壁的补答在新尝试上带 `sample_recess_edit.clarification_of`，原追问回执保持可读。同一条或更旧的消息不能作为补答。若之前容器仍在退出，入口可能先返回 `409 agent_busy`，可用同一修订重试。 `depth` 或 `valid_depth` 的补答可以只填绝对毫米值； `target` 仍需明确孔深命令。 [实际工具与验收](agent-runtime.md)

在有已构建的 Web/API、现有公开夹具与 rootless acceptance 镜像的工作树，用下列命令复跑双消息纠偏。该镜像的 STEP 暂停点用来确认旧执行确实在生成中。

```sh
PYTHONPATH="$PWD:$PWD/web/scripts" "$MARKER_CAD_PYTHON" \
  tests/dialogue_decision_workbench.py --scratch-parent "$SCRATCH_PARENT" --output "$OUTPUT"
```

### 从历史版本编辑 CAD 源码

显式启用受管本地回放后，`POST /v1/sessions/{id}/source-edits` 接受 `{expected_input_revision,base_preview_id,edits}`。基准是同一会话中用户选定的一个预览，API 锁定它的 Git commit。每个可见的项目相对 `.py` 路径最多提交一条 `{kind:"create",path,text}` 或 `{kind:"replace",path,before,after}`。替换要求原文中精确出现一次。返回 `201` 和原有 `acceptance_event`。超过修订、会话忙、不可用基准、无效补丁或不合法路径不产生候选。执行阶段失败的尝试可以在原接口轮询。

本次受管 Agent 从只能读取该基准的私有 socket 查询 `source-version`、下载所需的源码并校验摘要。私有 `POST /v1/attempts/{id}/build-source` 接受 `{input_revision,files}`（修改后文件映射）。API 复核冻结的变更，协调无挂载的 CAD runner，并在原预览事务里校验模型与同版源码、写入以基准 commit 为父级的新提交。这条内部路径对应用 HTTP 不开放。普通候选上传接口也不能代替源码构建归档。 [工具契约](agent-tools.md)

### 单次输入的源码工具回合

在相同的本地回放模式，`POST /v1/sessions/{id}/source-dialogues` 接收 `{expected_input_revision,base_preview_id,text}`。文本最多 2 KiB，不带预制编辑。API 返回 `201` 和已有接收回执，并锁定基准源码 commit。已完成候选通过会话的 `preview` 事件读取。列源与读取产生 `progress`。已接受补丁产生 `checkpoint`。这些事件的 `payload.stage` 为 `source_tool`。类型化 `source_tool` 包含 `tool` 和对应的路径、范围或摘要。工具给决策器的源码片段不写入事件。

文本路径的 `POST /v1/attempts/{id}/checkpoint` 使用 `{input_revision,checkpoint:{schema:"cad-source-patch/v1",expected_patches,patch:{edit,sha256},cursor:{next,turns}}}`。API 对冻结版本或上次已接受的文件快照核验补丁和摘要，再保存修改后文件、已接受补丁及恢复位置。同一修订的最后一次相同提交返回当前检查点且不重复添事件。序号或位置不符返回 `409 source_checkpoint_conflict`，过期执行返回 `409 stale_attempt`。

文本补丁仅允许公开 B 样件身份（`fan-seat-sample` / `fan-seat` / `b-counterbore`）下 `model.py` 的 `fan_opening_radius` 或 `hole_radius` 完整参数行替换，且只能改变有限数值字面量，保持参数名、缩进及其余字节不变；目标范围分别为 10–15 mm 和 1.2–2.2 mm。通孔还核对当前冻结 `SourceGoal.text` 的完整四孔确认及相同目标半径，不能借前轮 `clarification` 授权；其 `model.py` 必须与 `artifacts/cad-sample/source/model.py` 的公开 producer 模板一致，仅上述两个数值字面量允许不同。非受控文件、表达式、多行代码、参数或范围不符均拒绝。

每次 checkpoint 接收先从冻结基准重放所有已存补丁，按当前规则复核授权、各步 SHA-256 和最终文件，再处理幂等重发或新补丁；私有 `build-source` 在启动 CAD 前执行同一复核。不符合范围或重放结果返回 `422 source_scope_mismatch`，因此修正前留下的检查点也不能绕过本轮确认。该限制属于文本源码回合，结构化 `source-edits` 仍按原显式编辑契约执行。

私有 `build-source` 仍接收 `{input_revision,files}`。文本路径的文件必须匹配 API 最后一次已接受的源码快照。直接源码入口继续使用已提交的编辑。缺少决定所需信息时，API 一次性记录追问与完成事件，`GET /v1/attempts/{id}` 返回 `state: "awaiting_input"` 及 `source_dialogue.clarification: {need,message}`。会话空闲，已归档预览和历史 Git 绑定继续有效。 [工具契约](agent-tools.md)

### 单 Worker 的可选首件

普通单 Worker 服务在满足条件的空白项目会话上返回 `local_initial_available: true`。本地新建通过 `POST /v1/sessions/{sid}/messages` 发送纯文本，顶层的 `local_initial` 指定 `square-washer-v1` 或 `rect-pocket-create-v1`，`attachments` 为空。`source_context` 的 `base_preview_id` 与 `source_commit_id` 都是 `null`，`expected_input_revision` 为当前修订。不能混用文件、模型授权头、专用试算或管理员决策程序。

接收后 `source_dispatch` 含 `status: "accepted"`、`decision: "local_initial"` 和 `attempt_id`。缺尺寸时返回 `missing` 字段名列表与 `question`，不派 CAD。用新提交 UUID、最新修订和原 `local_initial` 补答，`source_context.clarification_of` 指向该追问的尝试 ID。只缺一项时可直接回复「8毫米」。重复发送完全相同的提交会返回原回执。过期修订或错绑追问返回 409，无法识别的配方输入返回 422。

`rect-pocket-create-v1` 只接收顶面居中、与板边平行的单槽。六个尺寸分别为板长、板宽、板厚、槽长、槽宽、槽深，每项带毫米或 mm。板长宽 10–200 mm，板厚 3–50 mm，槽长宽和四边余量至少 1 mm，槽深至少 0.1 mm，底厚须大于 1 mm。尺寸和居中偏距均须精确到 0.01 mm。完整请求产生 `initial_rect_pocket` 任务，`frozen_project` 持有整数尺寸和规格摘要。归档的 CAD 身份为 `local-pocket-{attempt_id}`、`Body`、`rect-pocket-v1`。通过该预览的 `snapshot.artifacts` 取得 `model.FCStd`，不产生专用试算的 `selected_root`。

`--single-worker --worker-initial-project-decision EXEC` 复用普通会话消息及已有首件决策契约，默认关闭。领取结果中 `kind=initial_square_washer` 带 `model_uid` 与 `frozen_project`。Worker 通过现有预览 POST 带 `X-Marker-Worker-Id` 完成归档，须与已领取任务及冻结配方一致。身份检查沿用单人可信边界。

未启用本地决策程序时可单独配置 [Responses](../deploy/provider.md)。在线首件须提供 `source_context`，其中预览和提交均为空，修订为当前值。缺少上下文时只保存消息，不创建尝试或调用模型。在线首件的尺寸参数 和在线单参数决策的 `value` 都可以带冗余小数尾零，`6.200` 与 `6.2` 生成相同尺寸。去尾零后仍超过两位小数、指数、字符串和越界尺寸均拒绝。API 不把失败详情写进消息回执，工作台从会话 `progress` 事件的 `scripted_reply` 读取固定提示。只有 `status=incomplete` 且 `incomplete_details.reason=max_output_tokens` 才提示输出达到上限。

首件发送 `tool_choice:"auto"` 和 `parallel_tool_calls:false`。服务可返回一条完成的助手文本，或一个完成的 `function_call`。文本回复不创建 CAD。只允许 `create_square_washer`（边长、厚度、孔径）和 `create_pocket_plate`（板长、板宽、板厚、槽长、槽宽、槽深），全部字段必填，数值为毫米，缺项返回 `null`。API 对照本轮数值、可识别的明确标签和几何范围校验，开放用语中的尺寸含义仍需用户核对。齐全时冻结并投递原有 Worker，缺项时保存工具、已知值与待填字段，不排队。

补答使用新的提交 UUID 和最新输入修订。API 绑定同会话当前追问，显式传入的 `source_context.clarification_of` 过期时返回 `409 source_clarification_stale`。过期 `x-provider-version` 返回 `409 provider_changed`。配置版本有效但追问内存绑定失效时，保留消息并提示完整重述。补答只提供该工具和待填参数，原文、其他会话、文件及执行路径不会转发。任意旧提交重放沿用原回执。

方垫片首件补答可用「改成」或「改为」明确纠正原尺寸。例如先发「方垫片边长40毫米，厚4毫米」，再答「厚度改成5毫米，孔径8毫米」，本轮工具需同时返回厚度和孔径。后端核对显式纠正，旧值不匹配则拒绝。回环检查需按新函数调用契约返回结果，旧版首件的文本决策不触发 CAD。见[发送与改参](../deploy/provider.md#发送与改参)。

### 单 Worker 选版加深盲槽

普通消息的 `source_context` 指定同会话 `base_preview_id`、`source_commit_id` 和当前 `expected_input_revision`。已授权模型只获得一个 `edit_pocket_depth` 函数。参数 `operation` 取 `set`（目标深度）或 `add`（增加量），`value_mm` 是正数或表示追问的 `null`。纯文本回复不会排队。数值使用毫米，步进 0.01 mm，目标大于选定版槽深，且底厚大于 1 mm。补答携带 `clarification_of`，裸数值仅能回答原选版和原操作的追问。

子版的 CAD 版本为 `rect-pocket-v2`，沿用根件的模型 UID。预览的 `base_preview_id` 绑定 API 父版，归档清单的同名字段绑定父版 CAD 身份。用子版预览的 `snapshot.artifacts` 获取 `model.FCStd` 和 `diff/diff.json`。

### 单 Worker 的方垫片改径

`POST /v1/sessions/{sid}/messages` 可用原 `source_context` 选定同会话的有源方垫片，包括历史版。基准填写该版的预览 UUID 和完整源码提交，修订填写会话最新值。普通发送「把孔径改为 8.8 mm」即可。允许 `attachments: []` 或该版唯一圆柱孔壁的一条标注。服务端只接受已核对的固定三文件配方，父 BREP 的 Base64 最多 512 KiB。不会从会话当前候选或附件推断基准，也不会调用首件 Provider。网页需明确打开要修改的归档。此本地操作无需解锁模型设置或提供模型请求头。

- 「孔径改为」「孔径改成」或明确的中心通孔直径命令接受 `mm` 或「毫米」的绝对值，2 mm 至边长减 4 mm，最多两位小数。只更改 `dimensions.py` 的 `HOLE_DIAMETER_MM`。整毫米按固定配方写成整数。消息、尝试和 `washer_hole` 任务在同一事务接受，成功只新增一个以选定版为父的预览及 Git 提交。
- 「把孔径改大一点」或缺单位、数值越界等请求只记录追问，`GET /v1/attempts/{id}` 返回 `awaiting_input` 和 `source_dialogue.clarification.need=source_washer_diameter`。原值不变时返回 `source_unchanged`。用新提交 UUID、原预览和 commit、最新修订及 `clarification_of` 指向该追问后可补答「8.8 mm」。无追问的裸数字不建模。
- 同时要求修改厚度和孔径、给出多个孔径或补答的数值与增减方向相反时，返回 `source_washer_command`。此时仅回复「8.8 mm」仍会追问。请单独写明「孔径改为 8.8 mm」。
- 同 UUID、同载荷重试只返回原回执。错版、错提交、过期修订、错绑追问或其他标注拒绝并回滚。未提供可信目标的消息不会发起改模。带文件消息只保存。

验收用已构建的 `web/dist`、Chromium、Playwright 和项目 CAD Python。在仓库根运行 `cargo test --locked --test worker_washer_chat -- --ignored --nocapture`。测试用两份固定配方导入合成历史，打开工作台普通发送、追问并补答，核对唯一任务、旧档所有下载摘要、父提交以及新旧实体的布尔差异。只使用本机地址和临时测试配置。

已解锁并启用模型时，明确选版的纯文本改径交给在线单参数决策。未启用时仍可用本地命令。只回复「8.8 mm」不能把原先的厚度追问改绑到孔径。

管理员配置的离线标注决策仍限制为当前版本，且返回值必须与「只改这个孔，直径改为 8.8 mm」中明确给出的声明孔径一致。已有公开 Ø8 方垫片归档（含 manifest.json 和 source 目录）可用 `python3 tests/worker_hole_message.py target/debug web/dist /path/to/root-archive` 复验离线 Ø8.8 回放。

### 单 Worker 的方垫片单参数编辑

明确选定同会话内置方垫片后，用户有两种单参数入口。两者都按选定归档声明校验范围、步进和原值。新单 Worker 首件声明 `side_mm`（`max(10, hole_diameter_mm + 4)` 至 200 mm）、`hole_diameter_mm`（2 mm 至边长减 4 mm）和 `thickness_mm`（1–30 mm），步进均为 0.01 mm。旧版按原有的一项或两项声明执行。仅在尺寸记录中存在的值不会成为可写字段。发送「把边长改为 46 毫米」只修改所选提交的 `dimensions.py` 中的 `SIDE_MM`，派生一个子版并按新边长核算孔径上限。

- 「打开参数草稿」沿用 `parameter-edits`，无需模型。撤回已确认时，面板保留最后成功的归档和参数值，只清除对应的已撤回的输入。真正失败的重建仍可重试。
- 带有匹配孔壁标注的命令或未启用在线决策的改径命令走本地。默认单 Worker 未启用在线决策时，还接受「把边长改为46毫米」或 `side_mm = 46 mm` 这类单一绝对赋值。纯文本最多 2048 字节，无附件或文件，`source_context` 必须绑定同会话的显式预览、完整源码提交和修订。未指定基准时不回退到最新版。增减、建议、裸答与多参数消息均不触发本地边长编辑。归档未声明边长或已识别的目标值超出声明范围时返回 422 `invalid_parameter`，原值不变时返回 422 `parameter_unchanged`。这些错误不创建任务或孔径追问。成功时复用 `washer_hole` 作业和按提交 UUID 幂等的原回执。
- 启用在线配置后，选定版的无附件纯文本（包括改边长的命令）可提交单参数决策。API 保存消息与带 `decision:"provider_parameter"` 的受理回执，在事务外请求模型。模型可请求追问、返回 `no_action` 或提出一项 `edit` 或 `adjust`。单参数通过校验后，API 在同一事务替换临时目标并创建 `washer_hole`。原受理回执始终不变。
- `edit: {parameter_id,value}` 只表示所声明毫米参数的绝对目标。`adjust: {parameter_id,operation,unit,current_value,amount}` 只表示增减。`operation` 取 `increase` 或 `decrease`，`unit` 必须为 `mm`，`current_value` 必须等于所选归档的原值，`amount` 是原文中的正数。数值沿用原始十进制精度检查。API 以 0.01 mm 为单位，从冻结值加减后复核范围、步进、变化和固定配方。Worker 始终只接收一项已核实的绝对目标。
- 自动执行要求整条消息能核对参数、操作和一个明确的毫米数，例如 `thickness_mm = 5 mm`、`thickness_mm += 1 mm`、`hole_diameter_mm -= 0.2 mm`。也接受对应的简短指令，如「把厚度改为 5 mm」「把厚度增加 1 毫米」或 `decrease hole diameter by 0.2 mm`。字段或操作相反、原值不符、单位错误等均结束尝试并说明原因。数值和计划合法但措辞无法核实时，API 冻结一条建议并转入 `source_washer_parameter` 追问。可核对后在该条消息上确认。单独回复「确认」「同意」或「5 mm」均不能接受该建议。
- 在线追问 `source_washer_parameter` 要求说明参数和目标绝对值。仅 `source_washer_thickness` 允许直接补答「5 mm」并锁定厚度。补答必须携带原版预览、源码提交、最新修订和当前 `clarification_of`。配置或绑定失效时不会把旧原文发往新地址，厚度补答也不会退回本地改径。
- 用 `python3 -B tests/worker_provider_parameter.py target/debug web/dist /usr/bin/chromium` 从普通发送复验误选孔径、把增量当目标、错误方向、原值或单位、确认补答、历史派生和回执重播。配置范围、输入限制和失败处理见[模型设置](../deploy/provider.md)。

### 选定方垫片追加通孔

普通消息使用同一 `source_context` 和 `provider_parameter` 回执。已选方垫片的源码声明为 `cad-source-parameters/v2` 且有余量、无待补参数时，模型可调用一次 `add_through_holes({holes:[{x_mm,y_mm,diameter_mm}]})`。API 读取选定归档，检查直径数值出现在本条消息、数值精度、边界和孔间距。位置由模型根据用户描述确定。完成时预览的 `parameters.through_holes_mm` 按追加顺序列出全部附加孔，`hole_diameter_mm` 仍指中心孔。以消息关联的尝试和子预览查结果，沿用父子差异和源码下载。多孔件不接受以唯一圆柱壁为前提的标注捷径。

### 确认单参数建议

仅单 Worker 的在线单参数决策能产生可确认建议。`GET /v1/attempts/{question_id}` 在 `awaiting_input` 上可返回 `parameter_proposal: {proposal_id, can_confirm, plan}`。普通追问和历史纯文字建议没有该字段。生成建议和结束追问在同一事务内提交，尚无任务。原消息与 `source_dispatch` 始终绑定这次提问。

| `plan` 字段 | 冻结内容 |
| --- | --- |
| `session_id`、`question_id`、`message_id` | 会话、提问尝试和原始消息 |
| `input_revision` | 提问尝试的输入修订，即原消息 `expected_input_revision + 1` |
| `base_preview_id`、`base_input_revision`、`source_commit_id` | 用户选中的归档预览、该归档的修订和完整源码提交 |
| `change` | `parameter_id`、`unit="mm"`、`operation`、`current_value`、`operand`、`target_value`。对 `set`，操作数等于目标。对 `increase` 和 `decrease`，操作数是正的增减量 |
| `summary` | 使用以上数据生成的用户可见文字，与该建议的进展事件一致 |

`proposal_id` 是计划紧凑 JSON 的 SHA-256。浏览器按响应键序对 `JSON.stringify(plan)` 的 UTF-8 字节复核摘要，并核对消息、尝试、事件、预览和选择。摘要只校验内容一致性。`can_confirm` 表示读取时该建议仍是本会话当前问题，原配置的内存绑定仍在。重存、清除设置、追问绑定被淘汰或重启 API 都使未消费建议失效。

**用户点击「确认并生成候选」**时提交 `POST /v1/sessions/{sid}/attempts/{question_id}/confirm-parameter`。新确认需要已解锁原配置的 `x-workbench-access` 和 `x-provider-version`，不再请求模型。JSON 对象限 1 KiB，只接受下列五个字段。

| 字段 | 取值 |
| --- | --- |
| `proposal_id` | 所核对建议的完整 ID |
| `submission_id` | 为这次点击分配的 UUID，同一操作重试沿用 |
| `expected_input_revision` | `plan.input_revision` |
| `base_preview_id`、`source_commit_id` | `plan` 中的原始预览与源码提交 |

API 在同一个即时写事务中验证未消费条件、待答状态、版本、声明、原值与操作，再经已有项目写锁和固定参数入口建立下一修订的唯一任务。首次受理返回 `201`，原封重试返回 `200` 和同一份 `{status:"accepted",session_id,question_id,proposal_id,submission_id,attempt_id,input_revision,base_preview_id,source_commit_id}`。回执的 `input_revision` 为新尝试修订。查询新尝试时，`source_dialogue` 的 `message_id`、`confirmation_of`、`proposal_id` 分别关联原消息、追问尝试和建议。任务阶段及撤回沿用[建模状态与撤回](#单-worker-建模状态与撤回)。已受理确认即使撤回或重启也只能重放回执。

- 额外字段、改值、数组或不合法的 UUID 返回 `422 bad_input`。建议与来源不符返回 `422 invalid_reference`。
- 修订错配、待答失效、已被不同提交消费、同一提交编号用于另一建议分别返回 `409 revision_conflict`、`proposal_stale`、`proposal_consumed`、`submission_conflict`。
- 未解锁或配置变更沿用 `403 provider_locked` 或 `409 provider_changed`。项目占用和作业未结算沿用 `409 project_busy` 或 `worker_job_pending`，不会消费建议。
- 在仓库根目录运行 `python3 -B tests/worker_parameter_proposal.py target/debug web/dist /usr/bin/chromium`，从普通发送复验历史版确认、并发和重启。测试仅使用回环 HTTPS 替身与临时合成件。
