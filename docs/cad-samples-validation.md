# CAD 样件验证记录

验证日期：2026-12-08。测试对象为 [固定样件](../artifacts/cad-sample/pair.json) 及其归档源码，运行环境为 Python 3.12.14、CadQuery 2.7.0、cadquery-ocp 7.8.1.1.post1。

## 实际执行

```sh
python -m cad_samples build --output artifacts/cad-sample
python -m unittest discover -s tests -v
npm ci --prefix tests/browser
python tests/browser_smoke.py artifacts/cad-sample --output docs/evidence/cad-samples
```

- **12 项 CLI/几何测试通过**（34.510 秒）：两版构建、同版面边解析、跨版双向拒绝、缺少版本字段拒绝、产物损坏/错换拒绝、非空目录拒绝覆盖、STEP/BREP 一致、STL 闭合和朝向、GLB 单位与全部面边映射、真实剖面和实际局部差异、改变网格精度不误报几何变化。
- 从 `source/` 单独复制成可执行 Python 包，在新目录通过相同入口重放；两版 preview ID、BREP 和 GLB 字节均与固定产物相同。STEP 头包含导出时间，未要求所有文件逐字节一致。
- **浏览器验证通过**：Chromium 156.0.8078.79，WebGL2，Three.js 0.187.0。Khronos glTF Validator 对 A、B、差异体三个 GLB 均报告 0 errors / 0 warnings。鼠标拖动实际改变相机，随后屏幕点击返回 A 的沉头面引用。射线分别命中 A 圆锥面、B 圆柱壁和 A 孔口边，均与内核索引一致。

| 固定版本 | BREP SHA-256 | 面 / 边 | STL 三角形 |
| --- | --- | --- | --- |
| A：圆锥沉头 | `32da61725abd89a1177f2476acba2a2c4726db550536dcb022059a0b0ae2fa54` | 15 / 35 | 4,244 |
| B：平底沉孔 | `1581efb0c00b9bce310d56635aec5f9539c12f384d3c2c6336d06e0eece51b47` | 16 / 36 | 4,136 |

两版的目标面都碰巧叫 `face-0011`，但完整 preview 与几何摘要不同；测试确认 A 的引用传给 B 会失败。这里特意证明“同序号”不表示“同版本几何”。

内核布尔差为 **29.518404573129747 mm³** 移除材料，无新增材料；范围是 `[14.5,14.5,4.2]–[21.5,21.5,6] mm`。浏览器加载实际差异 GLB 并在 A 同坐标叠加，网格范围与内核范围的最大差约 0.0016 mm（曲线三角化误差）。Y=18 mm 的两版内核截线显示斜面改为垂直壁与平底。

![浏览器加载真实模型、差异体及同位置 CAD 剖面](evidence/cad-samples/pair.png)

详细选择坐标、完整版本引用、相机变化与 GLB 校验结果见 [browser-report.json](evidence/cad-samples/browser-report.json)。此页面仅是测试消费者；模型高亮来自实际几何，不是效果图。截图不能替代已提交的 GLB/STL。

## 未验证的范围

未验证产品 Web 工作台、API 收取/归档产物、保存和刷新标注、API 发布/入队、切片、实体打印或装配。未承诺通用装配 Diff 或跨版本精确面重映射；本样件只支持同坐标单零件的实体差异与版本内面边解析。
