# CAD 快照绑定与校验边界

本实现解决 [issue #8](https://github.com/hxsf/AI-printed-3D-marker/issues/8)：把实际预览文件、几何索引、完整源码包和原始 CAD 身份一起归档到 API，拒绝把不同构建的文件混装成一个预览。HTTP 用法见 [API 契约](api-contract.md)。

## 输入来自可信的本地 CAD producer

当前只接受 `cad-sample-snapshot/v1`，对应 [PR #6](https://github.com/hxsf/AI-printed-3D-marker/pull/6) 固定提交 `0a31123fa74c23202051e2809b6166e795d484ad` 的导出布局。仓库内 [`artifacts/cad-sample/`](../artifacts/cad-sample/pair.json) 保存原始 A/B 快照及源码，假 Agent 原样提交，不执行 CAD。

“可信”是本地部署对 producer 的信任前提。API 不验证生产者签名、来源证明或 CAD 几何语义。SHA-256 能验证上传字节是否与给定 manifest 一致，不能证明 manifest 诚实，也不能证明一段 Python 确实生成了这些几何。若调用方同时重写文件和清单来伪造一致包，仍需可信构建链或 CAD 内核验证来识别；不能把 `binding_status: "bound"` 解读为可制造性认证。

## 固定 profile 的检查

一次请求提交原始 `manifest.json` 字节、其 `artifacts` 中的全部文件，以及完整 `source_files`。API 保留原始字节；不会因 JSON 重排、重新编码模型或拼接源码而改变下载内容。

| 检查层 | 当前行为 |
| --- | --- |
| manifest 与资产集合 | `schema` 为 `cad-sample-snapshot/v1`；提交的 artifact 名称集合与清单完全相同，每项字节数和小写 SHA-256 匹配。至少包含 `model.stl`、`model.glb`、`model.brep`、`geometry-index.json`。 |
| CAD 身份 | 原样保留 `model_uid`、`preview_id`、`part_id`、`version`、`geometry_sha256`；BREP 摘要与 `geometry_sha256` 一致。同会话已绑定的 CAD `model_uid` 与 `part_id` 不允许静默改变。 |
| 几何索引 | `cad-geometry-index/v1`，根身份与 manifest 一致。默认每条面/边引用完整匹配根身份和局部 ID。多工件时允许有序的 `parts` 数组，包含 2–128 个唯一且不同于根 ID 的零件 ID，每个须拥有面和边。引用的 `part_id` 指所属零件，其余身份字段匹配根身份。局部 ID、序号与 GLB node 对应不重复；面的 STL 三角形范围按顺序完整覆盖网格。 |
| STL | 当前 profile 使用二进制 STL；字节长度与三角形计数一致，几何非空，坐标和法向量有限，三角形不退化。不是封闭性、尺寸、干涉或打印验证。 |
| GLB | glTF 2.0，自包含 JSON/BIN 两块、一个内嵌 buffer；检查数据范围、有限数、节点/mesh/primitive/accessor 结构、数量及完整 CAD reference 与索引一致。每面一个三角形 primitive、每边一个线段 primitive，默认场景显示面，第二场景显示全部面边。 |
| 坐标 | CAD/STL/index 为 mm、右手 XYZ、Z-up；索引使用 PR #6 的 `right-handed CAD XYZ; plate bottom Z=0; top Z=6` 描述。GLB 为 m、Y-up，metadata 记录 `(x, y, z) -> (x, z, -y) / 1000`。API 不执行坐标转换或重新网格化。 |
| 源码包 | `source.path` 为 `../source`。必须带 `inventory.json` 和清单中的全部文件，禁止缺失或额外文件；逐项校验字节数与摘要。`model.py` 必须是非空 UTF-8；API 的 `source_python` 从它派生，参数从 manifest 派生。 |
| 便捷引用文件 | `references/*.json` 若随清单提交，其内容必须完整对应索引中的某条 reference。 |

这是一个有意受限的导出 profile，不是通用 glTF 或任意 CAD 包导入器。当前拒绝 GLB 外部 URI、扩展、纹理、动画、皮肤、稀疏 accessor、索引 primitive，以及节点层级或节点变换。STEP、剖面等额外清单资产被按字节归档并校验摘要，API 不重新解释或计算它们的几何含义。完整检查以 [`src/snapshot.rs`](../src/snapshot.rs) 为准。

PR #6 的源码聚合摘要不是 `inventory.json` 文件本身的摘要，而是：

```python
sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()
```

此 profile 的 inventory 使用 ASCII 相对文件名、整数长度和十六进制摘要。API 按同一规范核对 `manifest.source.sha256`，并把原始 `inventory.json` 和每个源文件单独归档。`source_python` 只是为原调用方保留的单文件便利字段，完整重放材料应从 `snapshot.artifacts` 下载。

## API 身份、基准与定位

API 仍自行分配会话 `model_uid` 和预览 UUID；CAD producer 的完整身份放在 `cad_identity` 中，两套 ID 不互相冒充。face/edge 的 API `entity_id` 由索引派生为 `part_id/element_id`，例如 `fan-seat/face-0011`。原始 CAD reference 的 `preview_id` 保持不变。多工件 BREP 的实际实体顺序与拓扑归属由可信 CAD 查询 worker 读取时核对。

同一数据库中，已接受的 CAD `model_uid + part_id + preview_id` 只能对应同一完整身份和原始 manifest 摘要，跨 API 预览或会话也不能改绑。相同包可以再次导入为新的 API 预览 ID；改变文件或 manifest 后，producer 必须分配新的 CAD preview ID。这里比较原始 manifest 字节摘要，重新排版 JSON 也会改变该摘要。

创建执行时使用 API 的 `base_preview_id`。导入时，manifest 中 CAD `base_preview_id` 必须等于这个 API 基准已绑定的 CAD preview ID；两者同时为空才表示无基准。跨会话、错误版本以及只有历史 STL、尚无 CAD 绑定的基准都不能用于导入新的绑定预览。

`POST /v1/previews/{id}/resolve` 将该版 API 面/边引用解析为原始完整 CAD reference 和原索引条目 `locator`，其中包含 GLB node、STL 范围或边线段信息。查询直接读取 API 已归档的索引，不需要手工 sidecar，也不会执行 CAD 内核。后续 CAD 工具应使用返回的完整 reference 与同一快照的归档几何，不能只拿局部编号解析另一版。

## 原子接受与旧数据

格式与摘要检查通过后，API 在同一 SQLite 写事务内再次核对当前执行、输入修订号、CAD 模型身份和基准。随后一起保存预览、所有资产字节、CAD/API 关联、当前指针与事件。失败不会留下可见半包或移动当前候选；下载不访问 Agent 暂存路径。

数据库 schema 从 1 加性升级到 2，新增关联与资产表。已有预览行、STL、标注和摘要保持不变，读取时明确显示：

```json
{"binding_status":"legacy_unverified","cad_identity":null,"snapshot":null}
```

历史模型和标注继续可读，仍可按原引用清单保存标注；它们不会因升级自动获得可信 CAD 绑定。对历史预览调用 `resolve` 返回 `409 unbound_preview`，新增 GLB/索引资产端点在没有对应资产时返回 `404`。要获得完整绑定，需经新执行导入完整快照，产生新预览 ID；没有就地改写历史预览的接口。

## 验证范围

回归入口为 `cargo test --locked --all-targets`，测试使用归档真实 CAD 快照，但不需要 CadQuery。HTTP 验收覆盖完整 A+A、B+B 导入、全部资产下载、面/边解析、API 重启读回、A/B 混装拒绝与无部分写入，以及 schema 1 历史数据保留。旧执行晚到、跨版标注和事件回放仍走原 HTTP 验收。

这些常规检查验证资产绑定和持久化契约，不需要浏览器或 CAD 内核。原始样件的生成证据见 PR #6。

另有可选的真实消费者验收 [`tests/snapshot_consumer.py`](../tests/snapshot_consumer.py)。它启动真实 API 和假 Agent，下载归档字节，用下载的源码与 API 返回的完整 CAD reference 调用 CadQuery 定位 BREP；随后在 headless Chromium 中通过 Three.js GLTFLoader 读取实时 API GLB、射线选面、保存标注并解析引用。测试只提供空白 harness 与本地 JS 依赖；所有 `/v1` 请求均访问真实 API。没有正式页面、渲染截图或指针点击验证。

该可选入口需要 Python 3、Node、`/usr/bin/chromium`、归档 requirements 中的 CadQuery/OCP 和 Python Playwright。本次使用 Python 3.12.14、CadQuery 2.7.0、OCP 7.8.1.1.post1、Playwright 1.62.0、Chromium 156.0.8078.79；浏览器 JS 依赖由 lockfile 固定。

```sh
cargo build --locked --bins
python3 -m pip install -r artifacts/cad-sample/source/requirements.txt 'playwright==1.62.0'
npm ci --prefix tests/browser
SNAPSHOT_EVIDENCE=$(mktemp -d)
python3 tests/snapshot_consumer.py --bin-dir target/debug --output "$SNAPSHOT_EVIDENCE"
```

建议在独立 Python 环境安装可选依赖。输出目录必须为空，包含完整下载与 `report.json`；测试不会开放产品页面。仓库保存了[实测摘要](evidence/issue8-consumer.json)，结果为：

| 验收 | 实测 |
| --- | --- |
| A+A / B+B | 每版 19 项归档文件，重启前后逐字节及摘要一致。 |
| 内核定位 | 重启前后共 8 次 face/edge 定位；A `face-0011` 为 CONE，B 同编号为 CYLINDER，两版 `edge-0014` 为 CIRCLE。完整原生引用直接来自 API，无人工映射表。 |
| 浏览器消费 | 共 4 次 GLTFLoader 加载及面射线命中。CAD 坐标 `(18,18,5.1)` 向 +X 发射，A 命中约 `(20.6,18,5.1)` mm，B 约 `(21.5,18,5.1)` mm；由命中节点保存的标注重启后保持原绑定。两版 GLB 均为 0 validator errors、0 warnings。 |
| A 索引配 B 模型 | 替换 STL、GLB 两种情况均返回 `422 snapshot_mismatch`；当前预览、事件、历史列表不变。 |

上述记录来自固定包重放。集成候选另外用同一消费者直接提交现生成的 A/B，并在包含固定 A/B 的数据库中验证两组身份可以共存。复现步骤见 [M1 集成验证](m1-integration-validation.md)。接入正式预览仍需按确认设计实现页面与指针交互，将 GLB 节点完整身份核对后转换成 API 引用，并处理过期执行、历史版本和错误状态。跨版本面/边映射、切片、打印和真实 Agent 恢复仍待验收。
