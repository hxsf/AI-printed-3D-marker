# 可复跑 CAD 样件与几何产物

关联 [#2](https://github.com/hxsf/AI-printed-3D-marker/issues/2)，遵循[预览契约](model-review.md)。这里提供 CAD worker 的本地输入、生成入口与验收数据。导入完整快照见 [API 契约](api-contract.md)。

## 打开固定样件

仓库保存一组 [固定验收产物](../artifacts/cad-sample/pair.json)：

| 版本 | 真实交互模型 | CAD 与同位置剖面 |
| --- | --- | --- |
| A：圆锥沉头 | [GLB](../artifacts/cad-sample/a-countersink/model.glb)、[STL](../artifacts/cad-sample/a-countersink/model.stl) | [STEP](../artifacts/cad-sample/a-countersink/model.step)、[剖面 SVG](../artifacts/cad-sample/a-countersink/section.svg) |
| B：平底沉孔 | [GLB](../artifacts/cad-sample/b-counterbore/model.glb)、[STL](../artifacts/cad-sample/b-counterbore/model.stl) | [STEP](../artifacts/cad-sample/b-counterbore/model.step)、[剖面 SVG](../artifacts/cad-sample/b-counterbore/section.svg) |

GLB 可在支持 glTF 2.0 的查看器旋转、缩放。默认场景显示实体；第二场景 `Solid with CAD edges` 包含用于选择的真实 CAD 边折线。SVG 是内核剖面的补充证据，不替代模型。

样件为 48 × 48 × 6 mm 风扇座，中心通孔直径 26 mm，四个安装孔位于 `(±18, ±18)`，通孔直径 3.4 mm，孔口直径 7 mm、深 1.8 mm。A 的四个孔都是 90° 圆锥沉头；B 只把 `(18,18)` 孔的上部改为平底沉孔。尺寸是固定样件参数，不是经打印验证的机械设计。

CAD、STEP、STL、索引与剖面均以 **mm、右手 XYZ、Z 向上** 表示，底面 Z=0。GLB 使用 **m、Y 向上**，变换为 `(x,y,z) → (x,z,-y)/1000`；同一变换也用于差异 GLB。GLB 的 asset extras 记录此变换。所有样件和差异都保留原始位置，查看器不能分别居中后直接叠加。

## 生成与验收入口

支持 Python 3.12；固定 CadQuery 2.7.0 / cadquery-ocp 7.8.1.1.post1。首次在仓库根目录安装：

```sh
python -m venv .venv
.venv/bin/python -m pip install -r cad_samples/requirements.txt
```

以下命令从仓库根目录执行；已有相同依赖的环境可以使用 `python`：

```sh
.venv/bin/python -m cad_samples build --output /tmp/fan-seat-review
.venv/bin/python -m unittest discover -s tests -v
```

生成入口必须使用新目录，非空输出会以状态码 2 拒绝，避免覆盖已有候选。失败可能留下诊断用的部分文件；只有入口成功且存在 `pair.json` 才表示该次构建完成。CLI 输出 JSON，错误写入 stderr 并返回 2。没有服务、账号、私有模型或 API 依赖。

测试从同一个 CLI 生成两组不同网格精度的样件，重新加载 CAD/STEP/STL/GLB/剖面，验证引用、体积与实际差异。浏览器加载及选择测试的命令见 [browser smoke](../tests/browser/README.md)。

## 目录与最小索引

每组包含 `source/`、`a-countersink/`、`b-counterbore/`、`diff/` 和 `pair.json`。`source/` 是生成时复制的 Python 源与依赖文件，`inventory.json` 记录源码摘要。需要重放归档源码时，将该目录复制为新 Python 路径下的 `cad_samples/`，用同样的 `python -m cad_samples build` 入口运行。

每版包含：

- `model.brep`：精确实体与该版面/边顺序的权威来源；`model.step` 便于 CAD 软件复核。
- `model.glb`、`model.stl`：由同一实体逐面三角化得到的真实网格；STL 不自带单位或面标识。
- `manifest.json`：模型 UID、preview ID、基准 preview、源摘要、参数、内核版本、网格精度与各产物 SHA-256。B 明确引用 A 作为基准。
- `geometry-index.json`：所有 CAD 面和边的序号、几何类型、范围、面积或长度、版本化引用和 GLB node。面的 `stl_triangle_start` 与 `triangle_count` 可映射此份 STL 的三角形范围。
- `references/face.json`、`references/edge.json`：从实际几何唯一识别的修改孔壁面和孔口边。
- `section.brep`、`section.json`、`section.svg`：从该版 BREP 在 Y=18 mm 执行 `BRepAlgoAPI_Section` 得到的精确截线。两版采用相同平面原点、法向、视向（从 −Y 看向 +Y）、水平/竖直轴和单位；SVG 只绘制内核返回的直线，遇到未支持的曲线会失败，不画猜测弦线。

引用包含 `model_uid`、`part_id`、`version`、`preview_id`、`geometry_sha256`、`kind` 和 `element_id`。新生成的预览 ID 绑定源、精确 BREP、STEP、内核版本、版本标签与网格参数。STEP 的 `FILE_NAME` 时间戳固定为 `1970-01-01T00:00:00`，同一依赖环境重建时不会仅因导出时间改变清单。仓库固定产物保留 PR #6 的原始字节和 ID。面/边 ID **只在该快照内有效**。

```sh
.venv/bin/python -m cad_samples resolve \
  --snapshot /tmp/fan-seat-review/a-countersink \
  --reference /tmp/fan-seat-review/a-countersink/references/face.json

# 明确失败：不能把 A 的面引用悄悄绑定到 B 的同序号面。
.venv/bin/python -m cad_samples resolve \
  --snapshot /tmp/fan-seat-review/b-counterbore \
  --reference /tmp/fan-seat-review/a-countersink/references/face.json
```

将 `face.json` 换为 `edge.json` 可验证边。解析先校验产物摘要与完整版本身份，再按归档 BREP 的序号定位，并核对真实几何描述；跨版、缺少版本字段、未知元素、损坏或替换的产物都会失败。即使未改变的孔沿用同序号，也不会跨版自动解析。manifest 的摘要用于一致性检查，不是签名或恶意输入的安全边界。

## 从实际模型定位变化

```sh
.venv/bin/python -m cad_samples compare \
  --before /tmp/fan-seat-review/a-countersink \
  --after /tmp/fan-seat-review/b-counterbore \
  --output /tmp/fan-seat-diff
```

比较直接读取两份归档 BREP，分别计算 `A − B` 和 `B − A`，不以参数说明、网格或面序号判断变化。`diff.json` 的变化条目绑定前后 preview，包含真实差异体的 GLB/STL/BREP 路径、体积、范围和定位状态。选择条目后，查看器可加载同坐标的差异 GLB，在旧版显示移除材料、在新版显示新增材料；无需猜测跨版面的对应关系。

本例只有一项实体修改：移除约 **29.5184045731 mm³**，范围为 X/Y **14.5–21.5 mm**、Z **4.2–6 mm**，无新增材料。两版 CAD 同位置剖面显示锥斜面与平底台阶。相同 CAD 仅改变网格精度时，`changes` 为空，即使 GLB/STL 和 preview ID 变化。

当前比较限于同坐标、同模型 UID 的单零件；不会处理装配配准或推断跨版本精确面匹配。小于 `1e-7 mm³` 的差异体积按数值噪声忽略。浏览器折线和网格用于选择与显示；精确尺寸、截线、差异体来自 CAD 内核。

## 交互几何查询

[任意平面剖面与 CAD 边环查询](cad-review-geometry.md)可直接复用固定样件，结果输出到独立目录。

## 验证边界

固定产物的测试记录与浏览器截图见 [验证记录](cad-samples-validation.md)。本任务不验证 API 冻结快照、Web 工作台保存/刷新标注、发布/入队、切片参数、打印时间、材料或实物装配。这些能力不能从静态样件及几何检查推断。
