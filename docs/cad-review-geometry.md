# CAD 剖面与边环查询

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

旧 `build` 入口另在临时目录复跑。`pair.json`、归档源码、两版模型 BREP/GLB/STL、固定剖面、几何索引与面边引用均与固定样件逐字节相同。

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
