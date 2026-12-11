# CAD 剖面与边环查询

新增 `comparison_section` 使用同一 CAD worker 截取已归档的多工件差异区域，绑定同一报告和区域摘要以供 3D/剖面共用。原整模型 `section` 不变。请求、配对条件和区域身份见 [API 契约](api-contract.md)。

当前候选另兼容受支持的根级单件 legacy Diff，使用 `legacy-diff:<原始报告 SHA-256>:solid-difference-1` 绑定同一归档区域。解析器核对两版身份、唯一区域、清单与区域字节后，只对该 BREP 求交；不重建模型、求差或虚构原模型面引用。区域输入摘要位于 `comparison.region_sha256`，返回的 `brep.sha256` 则属于本次截线。区域截线与两份完整模型的剖面是不同结果；现有 Compare 切面控件不因此增加 Z2 编辑能力。

从仓库根目录运行，沿用 [CAD 样件的 Python 依赖](cad-samples.md#生成与验收入口)。查询读取 [PR #6 的固定 A/B 样件](../artifacts/cad-sample/pair.json)，校验快照清单、产物摘要和版本身份，以 `model.brep` 为几何来源。参数和结果均使用模型的右手 XYZ 坐标，长度单位为毫米。GLB 的点转换为 CAD 坐标时用 `(x,y,z) → (1000x,-1000z,1000y)`，方向只换轴。

## 精确剖面

```sh
samples=artifacts/cad-sample
a="$samples/a-countersink"
b="$samples/b-counterbore"
out=$(mktemp -d)

python -m cad_samples.review section --snapshot "$a" \
  --section-id mount-horizontal --revision 0 \
  --origin 0 0 5.1 --normal 0 0 1 --output "$out/a-z-5.1"

python -m cad_samples.review section --snapshot "$b" \
  --section-id mount-horizontal --revision 0 \
  --origin 0 0 5.1 --normal 0 0 1 --output "$out/b-z-5.1"

python -m cad_samples.review section --snapshot "$b" \
  --section-id oblique --revision 0 \
  --origin 0 0 3 --normal 0.025 -0.03 1 --output "$out/b-oblique"

revision=0
for z in 5.5 6 6.5; do
  python -m cad_samples.review section --snapshot "$b" \
    --section-id top-offset --revision "$revision" \
    --origin 0 0 "$z" --normal 0 0 1 --output "$out/b-z-$z"
  revision=$((revision + 1))
done
```

`section.json` 与 stdout 返回相同数据。每次作业使用一个新输出目录，通过快照身份（含 preview ID、零件和 BREP 摘要）、`section_id`、`revision` 绑定结果。调用方按这一组合核对返回值。切面法向归一化，默认朝法向方向观察。二维坐标由 `plane.origin` 与水平、竖直轴给出，竖直轴优先对齐模型 Z 的平面投影，接近水平切面时使用模型 Y 的投影。查看器可镜像 U 轴以翻向观察。

| 状态 | CLI 结果 |
| --- | --- |
| `intersected` | 产生截线。 |
| `coincident` | 至少一个平面 CAD 面在内核角度和该面距离公差内与切面重合。返回同版的 `coincident_faces` 及内核返回的截线或重合边界。 |
| `empty` | 正常无交集，退出码 0，`edges` 为空，`brep` 为 null。 |
| `contact` | 仅有点接触，`isolated_points_mm` 给出内核返回的点。 |
| `error` | 输入、快照、计算或输出出错。退出码 2，诊断在 stderr。部分输出目录可用于排查，成功记录为 `section.json`。 |

精确结果为导出的 `section.brep`（含 SHA-256），由 OpenCascade `BRepAlgoAPI_Section` 直接对原 BREP 与平面求交，使用内核公差。`edges` 按该输出 BREP 的边序号列出类型、参数范围、端点和长度，圆和椭圆另附中心、半径。`display_polyline_uv_mm` 是按 0.02 mm 偏差参数取样的二维显示折线，任意曲线以 BREP 回读为准。截线序号仅属于这一次剖面结果。

### 用 CAD 拾取点定方向

```sh
python -m cad_samples.review pick-direction --snapshot "$a" \
  --reference "$a/references/face.json" \
  --point 20.247821067 19.297780098 5.1 --max-distance-mm 0.05

python -m cad_samples.review pick-direction --snapshot "$b" \
  --reference "$b/references/edge.json" \
  --point 20.474873734 20.474873734 6 --max-distance-mm 0.05
```

提供带完整版本的面或边引用，以及相同版本下拾取的 CAD 坐标。工具在该裁剪面或边内求唯一最近点，返回 `point_mm`、投影距离和单位 `direction`。面采用实体的外法向，边采用拾取处的曲线参数正向切线。超距、仅落在边界或最近点不唯一时返回错误。点击面后可以保留这次的法向，再把另一处锚点作为 `section --origin`。直边可直接用返回点与切线定面。

## 真实 CAD 边环

```sh
jq '.faces[] | select(.element_id == "face-0003").reference' \
  "$b/geometry-index.json" > "$out/b-top.json"
jq '.edges[] | select(.element_id == "edge-0002").reference' \
  "$b/geometry-index.json" > "$out/b-top-edge.json"

python -m cad_samples.review edge-loops --snapshot "$b" --face "$out/b-top.json"
python -m cad_samples.review edge-loops --snapshot "$b" --edge "$b/references/edge.json"
python -m cad_samples.review edge-loops --snapshot "$b" --edge "$out/b-top-edge.json"
python -m cad_samples.review edge-loops --snapshot "$b" \
  --edge "$out/b-top-edge.json" --face "$out/b-top.json"
```

查询遍历真实 CAD 面的 wire，以相邻边的拓扑顶点闭合为条件。周期曲面的接缝用于裁剪或参数化，沿接缝分段后仅保留能独立闭合的实际边界。几何来源为 BREP。三角网格、网格边和屏幕圈画不参与计算。面选择可通过 `--face` 限定边环，`--face` 单独使用时列出该面的各个闭合边界。以一条边查询时，`resolved` 表示一个候选，`ambiguous` 表示用户需从多候选选择，`not_found` 表示该边没有可用闭环。

每个候选提供单一 `loop_id` 和按环遍历的完整 `edge_references`。同一版中，拓扑边集合相同的边界共用一个 ID，相关面及其边界角色见 `face_boundaries`。面过滤保留 ID。跨版本引用、三角面编号和伪造边 ID 会被拒绝。工具基于可遍历的面边界，不搜索任意共切边链或跨零件的闭合路径。

## 复跑记录

用 Python 3.12.14、CadQuery 2.7.0、cadquery-ocp 7.8.1.1.post1 执行 [CLI 验收](../tests/test_cad_review.py)。测试读取固定快照，精确截线从输出 BREP 回读，并抽查曲线上点到切面的距离。

```sh
python -m unittest discover -s tests -p 'test_cad_review.py' -v
python -m unittest discover -s tests -v
```

PR #11 从 PR #6 分支验证了当时的 `build` 入口。集成分支保留 PR #10 的 STEP 时间戳规范化和预览 ID 计算。仓库的两份固定样件仍与 PR #6 逐字节一致，新构建由同环境重复构建回归验证。

| 用例 | 从 CLI 实测的结果 |
| --- | --- |
| A/B，Z=5.1 mm | 每版 4 条直线、5 条圆。中心风口半径均为 13 mm。(18,18) mm 孔的截线半径在 A 为 2.60 mm、B 为 3.50 mm。 |
| B，原点 (0,0,3)，输入法向 (0.025,−0.03,1) | 回读 4 条直线、5 条椭圆。中心风口椭圆半轴约 13.0099087 mm 和 13 mm。 |
| B，Z=5.5 / 6 / 6.5 mm | 依次为 `intersected`、`coincident`、`empty`。Z=6 返回顶面 `face-0003` 及 9 条边界。Z=6.5 只有有效空结果 JSON。 |
| B，法向 (1,1,1) 经过 (24,24,6) | `contact`，仅原点处的一个角点。零法向则明确报错。 |
| B，Y=18 / X=0 / Y=−18 mm | 分别得到平底台阶、26 mm 风口、圆锥斜面。新修订与另一切面各自保留。反转 Y=18 的法向后，三维线集相同。 |
| A/B 孔壁 30° 与 60° | 使用 #5 记录的 GLB 拾取坐标投影到该版孔壁。两版都引用 `face-0011`，但身份不同。各版 30° 和 60° 得到不同单位法向。A 的法向 Z 分量约 +0.707107，B 为 0。 |
| A/B 顶面、修改孔口 | 顶面各有 6 个环，分别为 1 个四边外环与 5 个单圆边内环。`edge-0014` 只返回该孔的一个环。 |
| A/B 顶面与侧面共享 `edge-0002` | 未限定面时返回顶面 `face-0003` 与侧面 `face-0001` 两个候选。限定顶面后只返回顶面外环。 |
| A 派生的分段环 | 临时目录中由 OCCT 将闭合圆边拆成两段弧，保持实体体积。点其中一段返回两段组成的一个环，弧长和为 2π × 3.5 mm。 |
| 开边和版本反例 | 周期面的纵向接缝不给出环。伪造的网格边、A 引用用于 B 都失败。 |

几何用例对应 PR #5 的[剖面交互](https://github.com/hxsf/AI-printed-3D-marker/blob/7761c4e05b8706a46c6c95b1f9074be5c84b5b55/docs/section-interaction.md)、[标注附件](https://github.com/hxsf/AI-printed-3D-marker/blob/7761c4e05b8706a46c6c95b1f9074be5c84b5b55/docs/chat-and-annotation.md)和 [Web 交接](https://github.com/hxsf/AI-printed-3D-marker/blob/7761c4e05b8706a46c6c95b1f9074be5c84b5b55/docs/web-review-handoff.md)中的离线 CAD 部分。参考对齐求解、界面拾取与分屏、标注持久化和晚到结果的请求协调属于后续调用方集成，本次未验证。样件验证范围为固定的单零件 A/B 及其分段拓扑派生件。

## 通过 Rust API 验收

从仓库根目录运行。HTTP 验收启动真实 Rust API 与假 Agent，从固定样件导入 A/B，然后覆盖两次 Agent 的暂存 BREP、manifest 和索引，确认查询仍可从 SQLite 复现。测试回读 API 返回的截线 BREP，并在同一数据目录重启 API 后复跑两版的 CAD 查询。完整请求形状见 [HTTP 契约](api-contract.md#实时-cad-查询)。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r cad_samples/requirements.txt
cargo build --locked --bins
python tests/cad_review_http.py
python -m unittest discover -s tests -v
cargo test --locked --all-targets
```

手动运行时，从仓库根目录启动 `./target/debug/marker-api --cad-python .venv/bin/python`，然后按 [A/B 导入步骤](api-contract.md#运行与-ab-两版读写)取得预览 ID。没有配置 `--cad-python` 时，下载、标注和索引 `resolve` 仍可用，CAD 查询返回 `503 cad_unavailable`。

| 实测 | HTTP 结果 |
| --- | --- |
| Z=5.1 mm、斜切 | A/B 被改孔半径分别为 2.60 / 3.50 mm。斜切回读 5 个椭圆，返回的 BREP 字节 SHA-256 与描述一致。 |
| U/V 参考轴切换 | B 同一切面从 8.10° 调到 8.12°，两次返回共同的模型原点和各自的切面修订。U 轴相差 90°。各自的 U/V 折线还原到模型坐标后与真实截线端点一致，两次模型空间直线端点的最近距离小于 0.1 mm。 |
| 几何状态 | `intersected`、`coincident`、`empty`、`contact` 由真实 BREP 得出。零法向返回 422，错误仍带切面 ID 和修订号。 |
| 拾取与边环 | A 圆锥面法向 Z 分量约 0.707107，B 圆柱面为 0。B 圆弧切线为单位向量。两版顶面各列出 6 个环，共享边返回两候选，限定面后唯一。超距、错误种类、未知 ID 和跨版引用被拒绝。 |
| 修订与重启 | 先查询更新的切面修订，再查较旧修订，各自返回原参数与身份。重启后重算 A/B 的剖面、方向和边环，共 6 次结果与重启前一致。会话、归档、标注及事件的读回内容一致。 |

[机器实测记录](evidence/m1-cad-review-http.json)来自 `tests/cad_review_http.py`。此验收覆盖可信本机、单零件和已导入快照。正式 Web 接线、浏览器对晚到响应的调度、参照对齐、结果持久化及大模型负载仍待验证。

## 只读 CAD 测量

沿用上面的 `python tests/cad_review_http.py`。验收通过 HTTP 导入仓库固定 A/B 的完整归档，并覆盖 Agent 暂存，再从同版本的归档 OpenCascade BREP 提取测量。CLI 的真实分段圆弧用例复用内核拆分后的 A 样件。

| 用例 | 读数或响应 |
| --- | --- |
| 3D 两点吸附到 A/B 的顶面孔口 | 各测得 7.00 mm。输入点刻意略偏离孔口，结果返回实际圆边上的点。 |
| B 的真实边端点到面内点 | 测得 5.00 mm，吸附端点为 `[-24,24,6]`，面内点为 `[-20,21,6]`。 |
| A/B 3D 孔口和派生圆弧 | 两版原生孔口的半径为 3.50 mm，直径为 7.00 mm。派生真实圆弧也报告解析圆直径 7.00 mm，其 `closed` 为 false。 |
| A/B 同位 `Z = 5.1 mm` 剖面 | 孔轮廓直径分别为 5.20 mm 和 7.00 mm。基于同次框架投影精确直线端点，两版分别测得 48.00 mm。 |
| 非圆或缺少几何 | 3D 直边为 `unsupported`。斜切返回原生椭圆和长、短半轴。空剖面无轮廓，缺少 CAD 绑定的历史 STL 返回 `409 unbound_preview`。 |
| 无效选择 | 缺一个或两个拾取、网格 ID、跨版引用、超距以及圆轴上的非唯一拾取均拒绝。 |

测量通过相同的 CAD worker 与预览归档接口完成。HTTP 验收重启后复查数值及身份，同时核对同一会话、预览、事件、标注及归档字节。Web 工具栏、读数高亮、Esc 和分屏状态仍待界面验收。 [HTTP 契约](api-contract.md#测量点和剖面读数) · [实测 JSON](evidence/cad-measurement-http.json)
