# M1 API 契约与验证

本契约对应 [issue #3](https://github.com/hxsf/AI-printed-3D-marker/issues/3)，遵循 [PR #5 的预览约束](https://github.com/hxsf/AI-printed-3D-marker/pull/5)：可见预览是固定模型快照，标注和增量材料绑定具体预览，正式发布另行触发。当前实现 Rust API、独立假 Agent 和 SQLite 持久化；不依赖并行推进的 CAD 样件，也没有正式 Web 页面。

## 运行与一次完整读写

从仓库根目录运行，需要 Rust stable、C 编译器、Python 3；以下手动示例还使用 `curl`。

```sh
cargo build --locked --bins
./target/debug/marker-api --data-dir ./data --bind 127.0.0.1:3000
```

API 默认监听 `127.0.0.1:3000`，`--bind 127.0.0.1:0` 可分配动态端口，启动后打印 `LISTENING http://...`。当前端点用于可信本机调用，没有用户认证或跨用户权限控制。

在另一终端创建会话和执行，再启动假 Agent：

```sh
API=http://127.0.0.1:3000
SESSION_ID=$(curl -fsS -X POST "$API/v1/sessions" \
  -H 'Content-Type: application/json' -d '{}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
ATTEMPT_ID=$(curl -fsS -X POST "$API/v1/sessions/$SESSION_ID/attempts" \
  -H 'Content-Type: application/json' \
  -d '{"expected_input_revision":0,"base_preview_id":null,"goal":"验证 M1 合成模型契约"}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
./target/debug/fake-agent --api "$API" --attempt "$ATTEMPT_ID" --variant v1
PREVIEW_ID=$(curl -fsS "$API/v1/sessions/$SESSION_ID" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["current_preview_id"])')
curl -fsS "$API/v1/previews/$PREVIEW_ID"
curl -fsS "$API/v1/previews/$PREVIEW_ID/model.stl" -o /tmp/marker-preview.stl
curl -fsS -X POST "$API/v1/previews/$PREVIEW_ID/annotations" \
  -H 'Content-Type: application/json' \
  -d "{\"reference\":{\"preview_id\":\"$PREVIEW_ID\",\"kind\":\"face\",\"entity_id\":\"base\"},\"text\":\"检查这一面\"}"
curl -fsS "$API/v1/previews/$PREVIEW_ID/annotations"
```

停止 API，再用相同 `--data-dir` 启动后，原 `SESSION_ID` 和 `PREVIEW_ID` 仍可查询。假 Agent 只读取指定执行的输入，写入该执行的暂存目录，并经 HTTP 提交模型字节；它不访问 SQLite。`--variant v2` 使用另一份合成模型，`--wait-stdin` 在提交前打印 `READY` 并等待一行输入，供验收精确控制旧请求晚到。

测试数据在 [`fixtures/contract/`](../fixtures/contract/README.md)，包含 Python 源和两份 STL。它们是接口测试用合成网格；没有运行 CAD 内核、尺寸或打印验证，不能作为正式样件验收证据。

## 身份与不可变记录

| 字段 | 含义 |
| --- | --- |
| `session_id` | 持久会话，独立于 Agent 进程生命周期。 |
| `model_uid` | API 创建会话时分配的模型身份；该会话的预览沿用它。 |
| `input_revision` | 会话内单调递增的输入修订号，每次接受新尝试加一。 |
| `attempt_id` | API 分配的执行尝试 ID；重试或修正必须创建新尝试。 |
| `preview_id` | 不可变候选快照的 ID，不是正式发布版本号。 |
| `base_preview_id` | 创建尝试时明确选择的同会话基准，可以为空；不会被“最新”隐式替换。 |
| `reference` | `preview_id + kind + entity_id`，只在指定预览的引用清单中解析。 |

SQLite 保存会话、尝试、检查点、预览元数据、模型字节、标注和事件。模型 BLOB、源代码、参数、基准与几何引用一并冻结，下载摘要由 API 计算。Agent 后续改写暂存文件或提交新预览，都不会改变已有预览。

新尝试不会删除历史预览或标注；当前预览指针在新快照提交成功后才移动。新目标运行期间，客户端应检查预览的 `input_revision`，明确它是否仍来自上一轮输入。

## HTTP 端点

业务路径带 `/v1` 前缀，另有 `GET /health` 返回 `{"status":"ok"}`。JSON 请求使用 `Content-Type: application/json`；下表端点除模型下载外，成功响应均为 JSON。请求结构见 [`src/contract.rs`](../src/contract.rs)，未知字段会被拒绝。

| 方法与路径 | 请求 / 返回 |
| --- | --- |
| `POST /v1/sessions` | `{}`；`201` 返回新会话，初始修订号为 `0`。 |
| `GET /v1/sessions/{session_id}` | 返回会话状态、当前执行、当前预览与当前检查点。 |
| `POST /v1/sessions/{session_id}/attempts` | `expected_input_revision`、`base_preview_id`、`goal`；`201` 返回执行及 `workspace_path`。 |
| `GET /v1/attempts/{attempt_id}` | 返回该执行的输入、状态和已提交检查点。 |
| `POST /v1/attempts/{attempt_id}/checkpoint` | `input_revision`、`checkpoint`；返回更新后的执行。 |
| `POST /v1/attempts/{attempt_id}/previews` | 预览载荷，见下例；`201` 返回冻结的预览元数据。 |
| `GET /v1/sessions/{session_id}/previews` | 返回该会话的预览数组，可回看旧版及基准。 |
| `GET /v1/previews/{preview_id}` | 返回一个预览的冻结元数据与下载引用。 |
| `GET /v1/previews/{preview_id}/model.stl` | 返回模型字节，内容类型 `model/stl`。 |
| `POST /v1/previews/{preview_id}/annotations` | `reference`、`text`；`201` 返回带 ID 的标注。 |
| `GET /v1/previews/{preview_id}/annotations` | 返回该预览的标注数组。 |
| `POST /v1/attempts/{attempt_id}/events` | `input_revision`、可空的 `preview_id`、`message`；`201` 返回追加的文字事件。 |
| `GET /v1/sessions/{session_id}/events?after=0` | 返回 `id` 大于游标的事件数组，按递增 `id` 回放，每次最多 1000 条。 |
| `POST /v1/attempts/{attempt_id}/finish` | `input_revision`、`outcome: "completed"` 或 `"failed"`；返回已结束的执行。 |

### 提交预览

```json
{
  "input_revision": 1,
  "source_python": "# 与此候选对应的建模源代码",
  "parameters": {"edge_length_mm": 10},
  "geometry_refs": [
    {"kind": "part", "entity_id": "tetrahedron"},
    {"kind": "face", "entity_id": "base"},
    {"kind": "edge", "entity_id": "x_axis"}
  ],
  "stl_base64": "<完整 STL 字节的标准 base64 编码>"
}
```

`parameters` 必须是 JSON 对象；`source_python` 保存该版源代码。API 从执行记录取得会话、模型 UID 和基准，不允许 Agent 自报另一个归属。当前支持可解析的非空 ASCII 或二进制 STL，检查顶点与法向量为有限数、三角形不退化；这不保证封闭流形、尺寸正确或可打印。不接受图片、文字或缺失模型的“成功预览”。GLB 支持留给后续扩展。

本阶段请求体上限 4 MiB，解码后的 STL 上限 2 MiB，源代码上限 262144 字节；引用清单最多 10000 项，允许为空，但不能重复。`entity_id` 最多 256 字节，目标、标注和文字消息最多 32768 字节，均不能只有空白。这些是小模型契约验证的边界，大模型上传留待后续扩展。

成功响应包含 `id`、`session_id`、`model_uid`、`attempt_id`、`input_revision`、`base_preview_id`、`source_python`、`parameters`、`geometry_refs`，以及：

```json
{
  "artifact": {
    "sha256": "<API 计算的十六进制摘要>",
    "byte_length": 1234,
    "media_type": "model/stl",
    "download_url": "/v1/previews/<preview_id>/model.stl"
  }
}
```

一个执行可提交多份候选，每次成功产生新的预览 ID。当前 POST 没有幂等键；遇到不确定的网络结果时，先读取预览列表和事件确认是否已接受，不能假定重试会复用原 ID。源代码与 STL 的对应、局部引用与真实 CAD 拓扑的对应是生产者契约，API 的格式校验不能证明这些几何事实。

### 标注与补充文字

标注显式携带引用所属的预览，即使两版都存在 `face/base`，下面的 `preview_id` 也必须与 URL 中的预览一致：

```json
{
  "reference": {
    "preview_id": "<与路径一致的 preview_id>",
    "kind": "face",
    "entity_id": "base"
  },
  "text": "检查这一面"
}
```

局部引用只接受 `part`、`face`、`edge` 三种类型，且必须存在于该快照的 `geometry_refs`。跨版本、跨会话或未知引用返回错误，不尝试猜测或重绑；旧版标注可以继续查询。

文字事件可在模型到达前发送进度，模型到达后可带 `preview_id` 追加说明。所绑定预览必须属于这个执行；无需等待一个固定附件槽，也不会改写模型快照。事件响应携带 `id`、`session_id`、`attempt_id`、可空的 `preview_id`、`kind`、`payload`。文字事件类型为 `progress` 或 `supplement`；API 还产生 `attempt_started`、`checkpoint`、`preview` 和 `attempt_finished` 事件。客户端保存最后收到的 `id`，重新连接后以 `after` 回放，每次最多 1000 条，继续使用最后一条的 ID 读取，直至空数组。事件 ID 在数据库中全局递增，同一会话的 ID 不保证连续。图片和带坐标系、方向、位置、单位的真实 CAD 剖面尚未实现。

## 旧执行拒绝与错误

开始新尝试先比较 `expected_input_revision`，冲突返回 `409 revision_conflict`。通过后 API 增加修订号，使之前仍在运行的执行变为 `superseded`，分配新执行 ID 和目录。旧检查点仍保存在旧执行记录中，新执行不自动沿用它；真实恢复策略由 M2 实现。

每次 Agent 写入都在事务中核对当前执行 ID 和输入修订号。预览、检查点、结束还要求执行为 `running`；文字消息允许在仍为当前的已完成执行上追加。旧执行无论是否晚到成功，都不能更新预览、检查点或事件。SQLite 在同一事务内提交模型字节、元数据、当前指针和预览事件，避免校验后被新执行抢先替换的竞态。

错误体形如：

```json
{"error":{"code":"stale_attempt","message":"..."}}
```

| 状态 / 错误码 | 调用方处理 |
| --- | --- |
| `409 revision_conflict` | 重新读取会话输入修订号，核对目标后显式提交新尝试。 |
| `409 stale_attempt` | 此执行已失去写入资格；不要继续重试旧结果。 |
| `422 invalid_reference` | 核对预览归属、引用预览 ID 和局部几何引用。 |
| `422 invalid_model` | 修正缺失、不可解析或无有效几何的模型载荷。 |
| `422 bad_input` | 修正空值、无效参数等输入。 |
| `400` / `413` / `415 bad_input` | 分别修正 JSON 语法或游标格式、超过 HTTP 上限的载荷、错误内容类型。 |

不存在的资源返回 `404`。格式错误或不符合 JSON 请求结构的载荷同样被拒绝；不返回成功预览或移动当前候选。

## 可复现验收

```sh
cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
```

`cargo test` 通过 [`tests/contract.rs`](../tests/contract.rs) 自动调用 Python HTTP 验收，使用编译后的 `marker-api` 和 `fake-agent`，以临时数据目录和动态端口启动真实进程；Python 只使用标准库。CI 在 Rust 1.96.0 上执行上述检查。需要单独调试 HTTP 脚本时可运行 `cargo build --locked --bins && python3 tests/http_contract.py`，也可用脚本的 `--bin-dir` 指向其他构建目录。

1. 创建会话、执行、预览和版本绑定标注，通过 API 下载模型并验证 SHA-256。
2. 旧假 Agent 在 `READY` 屏障暂停，启动新尝试并接受新版，再释放旧 Agent；旧预览与检查点必须被拒绝，当前候选和下载字节保持新版。
3. 接受预览后重写执行目录中的暂存文件；重新下载，摘要必须保持原值。另一会话仍能独立接受预览。
4. 两版使用相同局部引用名称，提交跨版引用、未知引用和跨会话基准，必须拒绝；旧版标注保持原绑定。
5. 无效模型、错误输入修订号不能留下可见成功预览。停止并重启 API 后，读回原预览、标注、检查点、事件和模型字节。
6. 二进制 STL 即使头部以 `solid` 开头也可接受，下载保留原始字节；退化、非有限坐标、截断和虚假三角形计数会被拒绝。
7. 两个客户端同时以同一输入修订号创建新尝试，只有一个成功；另一个返回修订冲突，不留下重复的执行事件。

这些检查通过 HTTP 入口执行，不靠直接查库代替下载验证。它们不验证真实 Agent 恢复、Docker 权限与资源隔离、CAD 生成/剖面/拓扑映射、GLB 浏览器交互、付费 LLM、正式发布、切片或入队；这些仍是后续阶段工作。
