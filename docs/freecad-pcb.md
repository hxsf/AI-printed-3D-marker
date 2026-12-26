# FreeCAD 选区与局部预览原型

[两个工具](../cad_samples/freecad_pcb/__init__.py)只在本机处理内置合成装配。默认配置保持关闭。[本机聊天试验](#普通消息联合复验)允许通过普通消息发起限定试算，未向在线模型或通用 Worker 注册工具。工具输入不接受文件、路径、代码或表达式。受信宿主负责创建空目录和选择是否附上公开插拔包络。该实验不导入项目或外部 FCStd。

## 复跑

从仓库根目录使用装有 [CadQuery 依赖](../cad_samples/requirements.txt)的 Python 3.12。另需 Debian 的 `/usr/bin/python3` 能从 `/usr/lib/freecad/lib` 加载 FreeCAD 和 Part。两套 OCCT 绑定在不同进程里运行。本机实测 FreeCAD 1.0.0、OCC 7.8.1、CadQuery 2.7.0、cadquery-ocp 7.8.1.1.post1。

```sh
out=$(mktemp -d)
python -m cad_samples.freecad_pcb --output "$out"
python -m unittest discover -s tests -p freecad_pcb.py -v
python -m unittest discover -s tests -p 'test_cad*.py' -v
```

首条 Python 命令跑一份内置用例，拒绝覆盖非空目录。实际输入、父版和候选回执在 `$out/receipt.json`。原版和候选分别位于 `base/snapshot`、`candidate/snapshot`。各自保留原生 `model.FCStd`、重开读回记录、BREP、STEP、GLB、STL、几何索引和 Z=9.5 mm 内核剖面。候选另有 `diff/diff.json` 及增减区域的 BREP、GLB 和 STL。FCStd 含创建信息，复跑须使用本次生成的版本和摘要。

## 调用与信任边界

```python
from pathlib import Path
from cad_samples.freecad_pcb import PcbTools

tools = PcbTools(Path("new-empty-fixture"), with_harness=True)
catalog = tools.inspect()
picked = tools.inspect({
    "selection": catalog["selections"]["Board"],
    "text": "把整块控制板沿装配 X 轴负方向移动 4 mm",
})
result = tools.preview({"mark": picked["mark"], "expected_old_mm": picked["driver"]["value_mm"]})
```

- `inspect()` 校验冻结清单、原生文件、源码清单和几何，再从 BREP 读取六个公开特征的唯一命中面和锚点。每个选区含 `feature`、`anchor_mm` 及原有完整面 `reference`，包括稳定 `part_id`、该版 `element_id`、`preview_id` 和几何摘要。只识别这组预先声明的特征。面序号不能跨版复用。
- `inspect({selection, text})` 接受一个同版选区和一句受限中文。返回的 `mark` 保留选区、原话、`source_version`（CAD 身份、manifest 和 FCStd 的 SHA-256）及机器可读的 `intent`。示例中为 `{"kind":"translate","frame":"assembly","axis":"X","direction":-1,"magnitude_mm":4}`。允许省略「把整块控制板」和整个数值含单位，省略幅度记为 `null`。沿装配 X/Y/Z 轴的正、负方向可记录。只写「往左」或多重要求会追问，不能从相机朝向推定装配轴。
- `preview({mark, expected_old_mm})` 重新解析原话，逐项比对版本、选区、意图和旧值。唯一可编辑入口是 `Board` 的 `Layout.BoardX`，绝对值范围 12–28 mm，增量为正的毫米数，最多两位小数。只在已核验的原生副本上写入该变量，保存后关闭、重开、核对表达式并导出几何。内核验证、差异和净空均通过才将临时目录改名为候选。每个实例至多产生一份候选，原版始终保留，接收候选由未来宿主负责。
- `manifest.json` 和同级 `provenance.json` 记录父预览、父清单摘要、原话和锚点位移。复用现有快照、面边索引、GLB、内核剖面和按部件双向差异工具。这里的预览 ID 是 CAD producer ID。没有建立 API UUID、Git 源码提交或持久会话。内置 `model.py` 是固定生成器，运行时只执行仓库内的可信文件，归档源码只供复核。

### 区域意见

`这片加料`、`这片去料`、`这片保留` 会把同一合成面选区标为 `annotation_only`，仅返回 `{"kind":"region_feedback","operation":"add"}`、`remove` 或 `preserve`。它们不含装配轴，不能通过 `preview` 改动几何。

以后若接入笔刷，区域应另带原版、零件、覆盖范围和可核验的表面锚点，凹凸意图按局部法向解释，深度、公差和跨面边界待确认。三轴旋转还需明确转轴、中心和角度。现有屏幕笔迹没有这项语义，本原型没有实现 Web 手柄、笔刷、雕刻、任意涂抹到 BREP 的映射或旋转执行。

## 验收依据

公开夹具用右手 XYZ、毫米、Z 向上。PCB 正 X 侧的插拔运动简化为沿 +X 的 18 × 6 × 6 mm 直线扫掠盒，从板右边开始，中心线 Y=13、Z=12。用 BREP 检查与挡板和壳体的交叠及最短距离，要求无体积交叠且间隙至少 1 mm。该依据只覆盖合成直线路径，未检查真实接头、线缆弯折或整机装拆。

| 读回对象 | 原版 X (mm) | 候选 X (mm) |
| --- | ---: | ---: |
| 板顶中心和旋钮孔轴心 | 20 | 16 |
| 凹槽底面中心 | 25.5 | 21.5 |
| 止转台端面中心 | 14 | 10 |
| 壳体左外壁 | 0 | 0 |
| 过线孔壁中心 | 45 | 45 |

[专用测试](../tests/freecad_pcb.py)另起 FreeCAD 进程重开两版，比较原生实体与归档 BREP，并在内存改到 X=18 复核表达式仍生效。独立 CadQuery 构造逐实体双向相减验证完整材料。原版文件逐字节摘要不变。板与挡板分别产生约 102.4 和 55.27364 mm³ 的各向增减，壳体没有差异。扫掠盒与壳体交叠从 15.45133 mm³ 降到 0，候选最短间隙为 2 mm。移动 2.9 mm 未达标，3 mm 恰好通过。

| 输入或故障 | 结果 |
| --- | --- |
| 缺选区、多选、意图不清 | `awaiting_input`，缺 `single_target` 或 `explicit_intent` |
| 幅度、旧值或宿主提供的插拔依据缺失 | `awaiting_input`，列出 `magnitude_mm`、`expected_old_mm`、`harness_clearance_basis` 中实际缺项 |
| 直接修改孔、槽、台或固定部位 | `dependent_feature` 或 `fixed_feature`，不自动扩大修改范围 |
| 旧版、错误锚点、旧参数、篡改标记或归档 | `stale_version`、`unresolved_selection`、`stale_parameter`、`mark_mismatch` 或 `source_changed` |
| 净空不足、几何复验失败 | `insufficient_clearance` 或 `verification_failed`，清理暂存 |

所有缺项和拒绝均不形成新候选。测试还覆盖现存候选防覆盖、非 X 轴、区域意见、越界输入和跨版引用拒绝。这组独立几何测试不涉及在线模型、普通聊天、浏览器、打印机或切片。

## 只读会话试验

现有 `resolve` 能返回原生面，`cad-review.pick_direction` 能投影拾取点。合成 PCB 不属于现有手调参数模板，`editable-parameters` 仍返回空列表。试验把已核验的面和 FreeCAD 变量关联到同一份已保存的消息，单独查询，不改变对话派发或手调权限。

```sh
cargo build --locked --bin marker-api --features pcb-inspect
python tests/pcb_inspect_http.py
cargo test --locked --lib --features pcb-inspect cad_review::tests::
```

默认构建没有此路由。启用特性且配置 `--cad-python`、未启用受管 Agent 时，`POST /v1/sessions/{id}/pcb-inspect` 只接收 `message_id`、`attachment_id`、`reference`（已有 API 面引用）和原预览的 `manifest_sha256`。请求上限 2 KiB。实际拾取点、基准预览、源 commit 和输入修订取自该会话冻结的附件和 `source_context`。仅支持当前空闲会话中未提供线束依据的 `pcb-v1` 原版板顶面，或 `r1-native-v1` 的左柱顶面。代码固定公开根 BREP、源清单和 FreeCAD 读回的摘要。换夹具或内核造成字节变化时拒绝，不能拿同名零件代替。未开放给 Agent 私有 socket。

[HTTP 验收](../tests/pcb_inspect_http.py)只在准备阶段用内置样件和已有导入接口创建归档及消息。删除生成目录、重启 API 后，从归档 BREP 将偏心拾取点 `[19,11,12.61]` 投影至 `[19,11,12.6]` mm，容差 0.05 mm。返回的 `normal=[0,0,1]` 是局部面法向。驱动 `Layout.BoardX=20 mm` 沿装配 X 轴，关联 `KnobHole`、`Recess`、`Stop`。缺少插拔包络和最小间隙，`write_supported=false`。查询只运行现有只读 CAD 检查，未重新执行 FreeCAD、归档脚本或模型决策。

跨会话返回 404，改写清单摘要或错误源提交返回 409，伪造面、离面点和额外路径字段返回 422。复用相同几何字节另行归档后，原选择返回 `409 stale_selection`。检查前后 SQLite 全库逻辑内容摘要一致，Worker 建模作业为零。测试独立启动和关闭回环 API，不需要模型凭据。

## 从归档选面到本机受限预览

[内部适配器](../cad_samples/freecad_pcb/selected.py)仅供生成这份公开原版的受信宿主试算。宿主须保留原来的 `PcbTools` 实例和未经改动的本机副本。读取已保存的选面使用上面的只读接口。单有 API 归档无法调用 FreeCAD 重算，也不从归档加载脚本或原生文档。

```python
from cad_samples.freecad_pcb.archive import fingerprint
from cad_samples.freecad_pcb.selected import BoardShift, PublicHarness, preview_selected

# inspection 是已有 pcb-inspect 的完整回执，api_port 是宿主管理的回环端口。
harness = PublicHarness(fingerprint(inspection), (18, 6, 6), 1)
trial = preview_selected(tools, api_port=api_port, inspection=inspection,
                         shift=BoardShift(expected_old_mm=20, delta_x_mm=-4), harness=harness)
```

- 宿主显式附上同一选面的公开 +X 直线包络和最小间隙。只接受本文的固定合成尺寸与中心线。完整回执摘要绑定会话、消息、附件、API 预览、源提交、修订、面、锚点和法向。宿主按真实 BREP 分别计算原版与候选净空。缺依据时仍追问，假旧值、改小间隙要求或仍有交叠均不产生候选。
- 试算前和暂存完成后均通过回环 `pcb-inspect` 重查同一选面。版本变化、回执不一致或查询失败时丢弃本次暂存。本机与 API 核对完整 CAD 身份、清单、板顶面和驱动。保留实际锚点，不用板顶中心替代。候选 `provenance.json` 记录原回执、依据绑定、父版和前后测量。
- 返回 `preview_only`、`write_supported=false` 和 `confirmation_required=true`。检查仅反映最后一次查询时的状态，没有跨进程版本锁。程序不持久化正式候选，不写会话、不确认、不提交。现有手调模板没有该驱动，用户确认和正式写入仍需另行接入。单独调用该适配器不登记消息或 API 资产。

按上一节构建启用特性的 API 后，运行 `python tests/pcb_preview_http.py`。[验收](../tests/pcb_preview_http.py)使用临时回环 API 和真实 FreeCAD，检查 X=19 仍交叠、重算期间相同几何另存新版本、旧选择和旧依据失效。重新选中并绑定依据后 X=16 成功。测试用独立实体双向相减核对材料，读回两次归档全部文件并校验摘要，核对试算期间数据库未变且 Worker 作业为零。退出后清理临时文件和进程。

## 普通消息联合复验

本机受信宿主和 API 通过[专用通道](architecture.md#仅本机的合成-pcb-试算)连接。工作台只在当前项目有试验能力、用户已主动聚焦合成件原版时发送试算目标。标注、补答和重试都经过普通消息接口。两套公开夹具仅支持控制板沿装配 X 负方向的位移和已知插拔依据，或左方柱沿 Z 加高。输入由有界规则处理，未接入在线模型。它不支持任意装配、真实线束或外部 FreeCAD 程序。

从仓库根目录执行。沿用上文的两套 CAD 环境和 Rust 工具链。Web 需要 Node.js 22.12 以上和锁文件依赖。浏览器复验还使用 Python Playwright、Pillow 和系统 `chromium`。测试自动创建空工作区和原档，以临时回环地址启动服务，退出时关闭进程并清理试算。

```bash
set -eu
cargo build --locked --release --features pcb-inspect --bin marker-api
npm --prefix web ci
npm --prefix web run build
bin="${CARGO_TARGET_DIR:-target}/release"
python3 -B tests/pcb_chat_journey.py --bin-dir "$bin" --web-dir web/dist
python3 -B tests/pcb_browser_journey.py --bin-dir "$bin" --web-dir web/dist
python3 -B tests/selected_cad_browser.py --bin-dir "$bin" --web-dir web/dist
out=$(mktemp -d)
node tests/pcb_chat_target_state.cjs --output "$out/pcb"
node tests/trial_review_state.cjs --output "$out/history"
node tests/focused_source_target_state.cjs --output "$out/source"
```

| 普通消息或操作 | 应看到的结果 |
| --- | --- |
| 明确打开原版，顶视图标注控制板上表面，发送“把选中的控制板沿装配 X 负方向移动 1 毫米” | 已知原值为 20 mm，只问包络和最小间隙 |
| “线束插拔包络沿 +X 方向 18×6×6 毫米” | 只问最小间隙，尚未建模 |
| “最小间隙 1 毫米” | X19 干涉，拒绝生成候选 |
| 选择“更正原版总量”，发送“改成 4 毫米” | 从 X20 算至 X16，净空 2 mm。丢失 201 响应后重发得到原回执 |
| 在这份候选下更正为“改成 5 毫米” | 仍从 X20 算至 X15，净空 3 mm。两条消息可分别打开各自结果 |
| 刷新，再次查看第一条成功回执 | 第一份 GLB、STL、BREP 的下载摘要仍对应 X16，切换顶视图可见，原版仍是当前模型 |
| 另行归档相同几何并改变输入版本 | 旧目标与旧下载均被拒绝，延迟交回的结果不登记 |

API 联验还在领取后断开私有通道，检查失联回执和重启重放不会重复执行。浏览器端实际读取两份 GLB 和几何索引并核对摘要。独立测试从下载的 BREP 对每个实体执行双向布尔差，验证控制板、孔、槽、止转特征以及未动壳体。试算只写自己的登记表和消息，未创建新正式预览或审批、切片、打印记录。候选不成为下一次建模的隐式父版。

## 直接父件、跨重启审阅和第二种工件

[联合浏览器用例](../tests/selected_cad_browser.py)使用编译后的工作台和真实的本机单 Worker API，浏览器只访问回环。先在已生成的公开原档上标注。新建空会话没有隐式选面，也不会自动生成这两种原档。

| 用户操作 | 可核对的结果 |
| --- | --- |
| 控制板 X20，按上述公开包络和间隙沿装配 X 负方向移 4 mm | 原档为父，候选 X16，净空 2 mm |
| 选择“更正原版总量”，发送“改成 5 毫米” | 仍以 X20 为父，本步和累计均为 −5 mm |
| 选回较早的 X16，点击“从此候选续改”，发送“再沿装配 X 负方向移 1 mm” | 直接父件 X16，本步 −1 mm、累计 −5 mm。两个 X15 的 BREP 相同，候选和清单不同。丢失已提交的 201 后重试只返回原回执 |
| 选回 X16，发送“再向左 6 mm” | 仅追问装配方向。补答 X 负方向后目标 X10 越界，不启动建模 |
| 关闭生产者、移走原生工作目录，以 `history-v1` 从同库重启 | 新浏览器按原消息重开相对续改候选，四份资产摘要相同。私有确认重放不重复登记，刷新后同终点的兄弟候选仍未选定 |
| R1 原档选择左方柱顶面，发送“把选中的左方柱加高”再补“1 毫米” | 只追问加高量。原高 10 mm，顶面从 Z13 到 Z14。新增 64 mm³，底板和右柱保持不动。错选右柱的 API 请求被拒 |

原版投影和直接父件投影分别保留。X20 上的 X23 点投到 X16 父档时移动至 X19。宿主对照 BREP 校验转移后的点，API 核验父档身份和登记的几何索引。候选只在明确选择后成为下一次试算的输入。R1 本轮只接受原版左柱加高，最多 1 mm。私有选定不授权生产，也无法仅靠审阅资产还原可执行宿主。
