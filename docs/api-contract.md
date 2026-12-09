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
| `POST /v1/previews/{id}/annotations` | `{reference:{preview_id,kind,entity_id},text}`；`201` 带 ID 的标注。 |
| `GET /v1/previews/{id}/annotations` | 该预览的标注数组。 |
| `POST /v1/sessions/{id}/messages` | 原子追加用户文字与选中的附件，新建返回 `201`，同载荷重放返回 `200`。 |
| `GET /v1/sessions/{id}/messages?after=0` | 按消息 ID 递增读取最多 20 条用户消息及其冻结附件。 |
| `POST /v1/attempts/{id}/events` | `input_revision`、可空 `preview_id`、`message`；`201` 追加文字事件。 |
| `POST /v1/attempts/{attempt}/previews/{preview}/supplements` | 候选补充材料。首次返回 `201`，符合围栏的同载荷重试返回 `200` 与原事件。 |
| `GET /v1/previews/{preview}/supplements/{id}/asset` | 下载该预览补充项的归档 PNG 或精确剖面 JSON。 |
| `GET /v1/sessions/{id}/events?after=0` | 按递增 `id` 回放大于游标的事件，每次最多 1000 条。 |
| `POST /v1/attempts/{id}/finish` | `input_revision`、`outcome: "completed"` 或 `"failed"`；返回结束的执行。 |

标注支持 `part`、`face`、`edge`，必须在该版派生清单中存在。`resolve` 支持 `face`、`edge`，返回的 `cad_reference` 是原始完整引用，`locator` 是原始索引条目；不把同名面/边自动跨版重绑。请求的 API `preview_id` 必须与路径一致。

文字进度可在预览前发送，补充说明可在预览后绑定该执行的某份预览。事件类型为 `progress`、`supplement`，以及 API 产生的 `attempt_started`、`attempt_resumed`、`attempt_corrected`、`checkpoint`、`preview`、`attempt_finished`。保存最后收到的 ID 后，以 `after` 继续读取直至空数组。同一会话的事件 ID 不保证连续。随完整快照导入的剖面可以下载，实时 CAD 查询直接返回辅助结果。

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
| `pick_direction` | `reference` 为该 API 预览的 `{preview_id,kind,entity_id}`，`kind` 取 `face` 或 `edge`。`point_mm` 有三个数，`max_distance_mm` 为正数。 | `cad-pick-direction/v1`。`resolved` 返回原生引用、输入和投影点、距离、单位 `direction` 与 `direction_kind`（`face_normal` 或 `edge_tangent`）。 |
| `edge_loops` | `edge` 和 `face` 都使用 API 引用，分别要求 `kind` 为 `edge` 或 `face`，至少提供一个。 | `cad-edge-loops/v1`。候选保留 `loop_id`、按环顺序的原生 CAD 边引用和相关面。只给面返回 `listed` 或 `not_found`。给出边后返回 `resolved`、`ambiguous` 或 `not_found`。按面限定可缩小共享边的候选。 |
| `measure_distance` | `points` 固定两个。每个点提交一个同版面或边 `reference`、CAD 坐标 `point_mm` 和正的 `max_distance_mm`。 | `cad-distance-measurement/v1`，`status:"measured"`。返回按请求顺序的两个原生引用、输入点、吸附点及每次吸附的 `snap_distance_mm`，以及吸附点之间的 `distance_mm`。 |
| `measure_circle` | `edge` 是同版 CAD 边的 API 引用。 | `cad-circle-measurement/v1`。圆或圆弧返回 `measured`、`geometry_type:"CIRCLE"`、`closed`、`centre_mm`、`radius_mm`、`diameter_mm`。其他边返回 `unsupported` 和实际几何类型。 |

这些操作共用成功响应 `{preview_id,cad_identity,result}`。`preview_id` 是 API UUID，`cad_identity.preview_id` 是 producer 身份，`cad_identity.geometry_sha256` 是输入 BREP 摘要。结果中的原生引用可用 `part_id/element_id` 生成 API `entity_id`，配上响应外层的 `preview_id`。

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

## 对话消息与附件

`POST /v1/sessions/{id}/messages` 接收 `{submission_id,text,attachments}`。客户端在发送时固定 UUID、文字与勾选的附件。文字最多 32 KiB；空白文字需至少一个附件。每条最多 16 个附件，冻结数据合计最多 1 MiB。附件形状为 `{id,preview_id,source}`，ID 在当次提交内唯一，预览必须属于路径中的会话。

| `source.kind` | 输入与冻结记录 |
| --- | --- |
| `annotation` | 提交 `annotation_id` 和可选 `view`（原模型相机 `pose` 与拾取点 `point`）。API 在该版标注中查找，回执含原标注文字和几何引用。 |
| `edge_loop` | 提交 `loop_id`、该环的一条 API `edge_id`（`part_id/element_id`）和可选模型 `view`。API 重新解析 CAD 环候选，冻结匹配候选的完整引用。 |
| `section_contour` | 提交 `section_id`、`revision`、`name`、`plane`、`view`、`brep_sha256`、`edge_ordinal`。平面由模型坐标原点、单位法向和显示 U/V 轴组成，`view` 保存平移、缩放与翻向。API 按冻结平面重新验证截线 BREP 摘要和曲线序号，保存原截线显示数据供历史回放。可选的 `endpoint: "start" \| "end"` 引用同一条非闭合截线的内核端点，省略时继续引用整段截线。 |
| `view_ink` | `drawing` 为 `lasso` 或 `brush`。 `points` 为原画幅左上到右下的归一化 XY 点列，最多 1024 点。 `aspect` 为捕获时的宽高比。 `frame.kind = "model"` 提交 `pose` 和同版 `glb_sha256`。捕获时有隐藏零件可提交 `hidden_parts`，每个 ID 需来自该预览已校验的零件清单。历史回放沿用捕获时的显隐。 `frame.kind = "section"` 提交 `section_id`、`revision`、`name`、`plane`、`view` 和 `brep_sha256`。API 核对冻结 GLB 或重新验证同切面摘要，并随消息保存剖面显示数据。文字与箭头字段见下文。 |

`view_ink` 的 `drawing: "text"` 保存一个归一化位置和 1–2048 字节的非空 `text`。 `drawing: "arrow"` 保存两个不同位置，按起点、终点排列。两者可同时给出与点列一一对应的 `anchors`，`null` 槽表示画面坐标。全是画面坐标时省略 `anchors`。模型吸附发送 `{kind:"model",reference:{preview_id,kind,entity_id}}`，API 核对快照并将 `cad_reference` 加入回执。精确剖面吸附发送 `{kind:"section",edge_ordinal,endpoint?}`，API 以原修订的冻结截线核对曲线和端点，保留剖面自身的引用。关联几何和文字内容独立，回放直接使用保存的画面点列，文字按纯文本显示。

回执为 `{id,session_id,submission_id,role:"user",text,attachments}`。相同会话和 UUID 重放同一载荷返回原回执。UUID 已用于其他内容时返回 `409 submission_conflict`。错误引用返回 `422 invalid_reference`；CAD 不可用、繁忙或超时沿用实时 CAD 查询错误码。提交全部成功才落库。历史读取无需调用 CAD worker。用户消息与 Agent 的进展事件分开存放，发送消息本身不启动 Agent。

笔迹是画面坐标上的审查记录。回放用捕获宽高比同时缩放原模型或精确剖面及笔迹。模型和剖面身份由冻结资产绑定。

浏览器与 API 重启验收从公开 A/B 样件的工作台入口起步，覆盖失败后使用同一 UUID 重试、延迟回执、快照与修订回看。运行见[工作台验收](../web/README.md#验证)。

## 工作台样件孔深命令

这组入口使用 `--agent-image` 启用的受管监督器。会话 GET 在此配置下返回 `sample_recess_edit_available: true`，固定的公开 B 版预览返回 `sample_recess_wall: "fan-seat/face-0011"`。浏览器仅在同一会话中，给已发送且引用该预览孔壁的文字标注显示动作。普通对话消息端点保持单独事务。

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

工作台从候选 `snapshot.artifacts` 下载 `diff/diff.json` 与清单指向的 `diff/removed/model.glb` 或 `diff/added/model.glb`。这是原有的按预览归档下载接口。差异清单提供 `cad-geometric-diff/v1`、`before`、`after`、内核确认的区域及其体积、包围盒与资产摘要。阅读方按会话的 `base_preview_id` 解析基准，将清单的两个 CAD 身份与两份冻结预览核对。空 `changes` 表示内核没有检出区域变化；缺少清单表示未提供差异证据。 多工件清单以已归档工件 ID 标记每条变更，区域路径使用 `diff/<change_id>/<side>/model.glb`；区域 GLB 同时绑定变更与工件。每一版都必须有对应工件引用。

区域 GLB 由候选的归档资产 URL 下载。浏览器核对字节数与 SHA-256，并检查区域 GLB 内的增删方向、基准和候选 CAD 身份及坐标系。剖面对两个版本使用相同的 `cad-review` 参数。容器、SQLite 和 HTTP 路由由已有契约提供。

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

声明绑定冻结的预览版本。内置 profile 注册仓库中 B 版的确切 manifest SHA-256。通过此 profile 手调成功并归档的候选继承声明，值读取该快照的参数记录。旧 STL、A 样件和未注册的历史 CAD 快照返回 `profile: null` 和空参数数组。受管 Agent 未配置时仍可读取已注册声明，`manual_rebuild_available` 为 false。未知预览返回 404。

| 请求 | 请求体 |
| --- | --- |
| `POST /v1/sessions/{id}/parameter-edits` | `{expected_input_revision,base_preview_id,parameter:{parameter_id,value}}`。基准必须属于空闲的目标会话且已声明该参数。 |
| `POST /v1/attempts/{id}/correct-parameters` | `{input_revision,parameter:{parameter_id,value}}`。路径引用当前运行的手调尝试，继续使用它的原基准。 |

两条写入口都返回 `201` 和新尝试，使用与[样件孔深命令](#工作台样件孔深命令)相同的 `acceptance_event`、纠偏回执和失败语义。只接受有限数值，区间 **0.10–5.90 mm** 含端点，步进 **0.01 mm**。无效 ID、范围或步进为 `422 invalid_parameter`，表达式、额外字段或非数字为 `422 bad_input`。等于基准值或正在构建的值返回 `422 parameter_unchanged`，保留已接收的尝试。其他错误包括 `422 parameters_unsupported`、`422 invalid_reference`、`409 revision_conflict`、`409 stale_attempt`、`409 agent_busy` 与 `503 agents_disabled`。

手调尝试的响应及查询包含 `parameter_edit: {parameter_id,value,result_preview_id}`。运行、失败和被接替时结果 ID 为空。成功时结果和同一 `input_revision` 的 GLB/BREP 在一个事务归档。校验候选的生成参数与当前目标，拒绝不匹配结果或缺少候选的完成请求，返回 `422 parameter_snapshot_mismatch`。纠偏使用已有 `attempt_corrected` 事件、写入围栏和旧容器清理流程。Agent 的构建进度仍是会话运行事件，手调流程无须创建对话消息或标注。

工作台用按预览读取的声明显示范围和步进。用户在参数草稿输入后停顿，或按 Enter 提交。客户端按尝试 ID、输入修订、基准和目标值核对回执，只采用仍属于当前输入的完成尝试。一次成功切换后，草稿模型、精确剖面和导航器均用该 `result_preview_id`。历史视图仍读取各自原有的预览 ID。查阅同一快照的 CAD 响应仍须核对查询自身的切面 ID 和修订。请求超时或 CAS 冲突时读取会话和尝试状态，避免用旧修订重提。构建失败时保留上次成功结果。模型审批、切片确认和队列仍按原快照 ID 查阅，新候选需单独审批、切片与确认。 [手调结果与测量串联验收](parameter-measurement-integration.md) · [UE-07 浏览器验收](parameter-workbench-validation.md)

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

## M3 · 模型审批、切片作业与确认

在可信本机运行 `marker-api --bambu-studio PATH --bambu-profiles DIR`，两项同时配置。PATH 是已安装的 Bambu Studio CLI，DIR 是同一发行版的 `resources/profiles/BBL`。Python 3 适配器由 API 启动。未配置时提交切片返回 `503 slicer_disabled`，审批、历史读取及确认仍可用。Agent 的受限 socket 无权访问这些新入口。

| 方法和路径 | 请求与结果 |
| --- | --- |
| `POST /v1/previews/{id}/approve` | 传 `{"manifest_sha256":"<已查看的快照摘要>"}`，返回 `200` 和 `id`、`preview_id`、`manifest_sha256`、`model_stl_sha256`。重复同一审批返回原记录。未绑定的旧数据或摘要不符返回 `409 preview_mismatch`。 |
| `POST /v1/model-approvals/{id}/slices` | 传下列摆放及支撑配置。审批 ID 必须已存在。返回 `202` 和 `{"job":{"slice_id":"…","approval":{…},"plan":{…}},"state":"running"}`。每次接受创建新 ID。正处理其他切片时返回 `503 slice_busy`。 |
| `GET /v1/slices/{id}` | `running` 可轮询。只有 `ready` 才返回 `receipt`、`result`、`confirm_with` 和 `confirmation`。已归档前 `confirm_with` 不出现，首次确认前 `confirmation` 为 null。失败返回 `failed` 和 `failure.code`，有诊断时附 `failure.log_url`。 |
| `GET /v1/slices/{id}/artifacts/{name}` | 读取 API 原始归档字节和 SHA-256 ETag。成功作业的 `receipt.json` 提供文件清单。文件缺失返回 `404 not_found`，归档文件字节与摘要不符返回 `409 slice_mismatch`。 |
| `POST /v1/slices/{id}/confirm` | 传查看该结果时保留的 `confirm_with`。成功返回 `200` 和 `id`、`slice_id`、`receipt_sha256`。相同请求可重复，返回原确认。未就绪返回 `409 slice_not_ready`，身份、排序、摘要或归档不符返回 `409 slice_mismatch`。 |

切片请求示例。每个盘摆放一个同版已审批模型实例，包含归档中的全部工件，最多两盘，顺序即 3MF 盘号。中心坐标以各盘的局部毫米 XY 表示，默认 `upright`，也可绕 X 翻转 180°，实例最低点贴床。API 关闭切片器自动摆放和定向，逐盘比对导出 3MF 中的模型网格、变换及盘身份，单独校验实际首层足迹。实际模型或足迹越界、工件错配或刀路错盘时拒绝归档，诊断写入日志。机型、材料、层高及床板固定为 H2C 0.4 mm、Bambu PETG Basic、0.20 mm Standard 和 Textured PEI Plate。每次明确给出支撑开关。

```json
{
  "plates": [
    {"center_mm":[100,110]},
    {"center_mm":[104,130],"orientation":"flipped_x"}
  ],
  "enable_support": false
}
```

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

## 预览源码 Git 版本

完整快照通过验证、当前尝试仍具备写权限后，API 为新候选归档源码 Git commit。预览成功响应与之后的预览查询返回 `source_commit_id`。它是本地 Git 的完整对象 ID，客户端或 Agent 无需传入。顶层 `model_uid` 来自会话，仍与 producer 的 CAD 身份分开。Git 使用明确基准已有的登记 commit 作为父节点。较早的预览缺少登记时省略 `source_commit_id`。

`GET /v1/previews/{id}/source-version` 返回 `preview_id` 和 `source`。已登记的 `source` 包含 `model_uid`、`source_commit_id`、可空的 `parent_commit_id` 及文件清单，每项给出 Git 相对路径、`sha256` 和 `byte_length`。API 核对 Git 引用、父提交及冻结字节。较早预览的 `source` 为 `null`。未知预览返回 `404 not_found`，已登记的 Git 源缺失或损坏返回 `503 source_git_unavailable`，读取不缓存。写入 Git 失败同样返回 `503 source_git_unavailable`，候选、事件、当前指针及本次提交附带的完成状态均未生效。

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

### 从空会话创建第一个 CAD 项目

启用受管本地回放后，`POST /v1/sessions/{id}/source-projects` 接收 `{expected_input_revision,text}`，返回 `201` 和 `acceptance_event`。会话必须空闲且没有预览，接收的尝试 `base_preview_id` 为 `null`。有效示例为 `创建方形垫片 边长 40 mm 孔径 8 mm 厚度 4 mm`。当前离线规则只解析这种空格分隔的尺寸请求，单位为整数毫米。边长 10–200 mm，厚度 1–30 mm，孔径 2 mm 至边长减 4 mm。未识别意图与非法尺寸分别返回 `422 source_project_intent` 与 `422 source_project_dimensions`，修订不变。会话已含预览返回 `409 source_project_not_empty`；未启用受管回放返回 `503 source_edit_disabled`。

受管 Agent 只能读取本次尝试，提交工具进展并请求隔离构建。它在空工作区生成 `model.py`，`progress` 事件的 `payload.source_tool` 为 `{tool:"create_source_file",path,sha256,byte_length}`。私有 `build-source` 仍接收 `{input_revision,files}`。API 对照冻结的尺寸重建预期文件，验明源码字节，并由会话模型 UID 派生根 CAD 身份。候选 manifest 的 `base_preview_id` 为空，Git 根提交父级为空。归档完成后通过原候选接口读取和下载。第一版后续改动走 `source-edits`，提交选中的预览和一处或多处精确源码替换。失败或晚到执行无权发布候选。 [离线验收](source-project-validation.md)

### 从历史版本编辑 CAD 源码

显式启用受管本地回放后，`POST /v1/sessions/{id}/source-edits` 接受 `{expected_input_revision,base_preview_id,edits}`。基准是同一会话中用户选定的一个预览，API 锁定它的 Git commit。每个可见的项目相对 `.py` 路径最多提交一条 `{kind:"create",path,text}` 或 `{kind:"replace",path,before,after}`。替换要求原文中精确出现一次。返回 `201` 和原有 `acceptance_event`。超过修订、会话忙、不可用基准、无效补丁或不合法路径不产生候选。执行阶段失败的尝试可以在原接口轮询。

本次受管 Agent 从只能读取该基准的私有 socket 查询 `source-version`、下载所需的源码并校验摘要。私有 `POST /v1/attempts/{id}/build-source` 接受 `{input_revision,files}`（修改后文件映射）。API 复核冻结的变更，协调无挂载的 CAD runner，并在原预览事务里校验模型与同版源码、写入以基准 commit 为父级的新提交。这条内部路径对应用 HTTP 不开放。普通候选上传接口也不能代替源码构建归档。 [工具契约](agent-tools.md)

`source-edits` 和 `source-dialogues` 另接收可选的 `mesh_profile: "compact"`。省略或传 `null` 时沿用 0.05 mm / 0.12 rad，原回执与 manifest 格式保持原样。显式选 `compact` 时，API 将 `{"profile":"compact","linear_deflection_mm":0.05,"angular_deflection_radians":0.28}` 冻结为 `meshing`，写入尝试、`acceptance_event.payload.meshing`、源码对话断点和接替事件。新请求需自行选择，历史预览未隐式继承此档。未知档或直接传数值字段返回 `422 bad_input`，不会消耗输入修订。

直接 `source-edits` 显式选档时，接收事务生成 API 独占的 `cad-source-edit-checkpoint/v1`，包含 `base_preview_id`、`source_commit_id` 和 `meshing`。协调 Agent 意外退出时，接替者从该 Git 基准重新应用冻结补丁。客户端不能改写该断点。源码对话继续从已接受的补丁断点恢复。

私有 `build-source` 的输入字段保持原样，API 根据该尝试内已接受的 `meshing` 构造 runner stdin。归档前核对输出 manifest 的 `meshing`，不符返回 `422 source_meshing_mismatch`。两档共用原大小限制。超限保留原候选，无自动降档。参数是网格生成偏差，实际曲面误差仍随模型变化。候选的 GLB 和 STL 都按同档生成。审批仍绑定用户所选候选的 manifest 和实际 `model.stl` SHA-256，切片读取该审批绑定的 STL。 [尺度与精确 CAD 验证](cad-mesh-tolerance-benchmark.md)

### 单次输入的源码工具回合

在相同的本地回放模式，`POST /v1/sessions/{id}/source-dialogues` 接收 `{expected_input_revision,base_preview_id,text}`。文本最多 2 KiB，不带预制编辑。API 返回 `201` 和已有接收回执，并锁定基准源码 commit。已完成候选通过会话的 `preview` 事件读取。列源与读取产生 `progress`。已接受补丁产生 `checkpoint`。这些事件的 `payload.stage` 为 `source_tool`。类型化 `source_tool` 包含 `tool` 和对应的路径、范围或摘要。工具给决策器的源码片段不写入事件。

文本路径的 `POST /v1/attempts/{id}/checkpoint` 使用 `{input_revision,checkpoint:{schema:"cad-source-patch/v1",expected_patches,patch:{edit,sha256},cursor:{next,turns}}}`。API 对冻结版本或上次已接受的文件快照核验补丁和摘要，再保存修改后文件、已接受补丁及恢复位置。若已接受 `compact`，API 附上冻结的 `meshing`，恢复时与 Git 基准一并校验。旧断点缺少该字段时继续沿用原默认。同一修订的最后一次相同提交返回当前检查点且不重复添事件。序号或位置不符返回 `409 source_checkpoint_conflict`，过期执行返回 `409 stale_attempt`。

私有 `build-source` 仍接收 `{input_revision,files}`。文本路径的文件必须匹配 API 最后一次已接受的源码快照。直接源码入口继续使用已提交的编辑。缺少决定所需信息时，API 一次性记录追问与完成事件，`GET /v1/attempts/{id}` 返回 `state: "awaiting_input"` 及 `source_dialogue.clarification: {need,message}`。会话空闲，已归档预览和历史 Git 绑定继续有效。 [工具契约](agent-tools.md)
