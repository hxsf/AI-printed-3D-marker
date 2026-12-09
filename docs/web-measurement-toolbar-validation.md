# 工作台工具栏和测量浏览器验收

从 [#36 的合流基线](https://github.com/hxsf/AI-printed-3D-marker/commit/c83c01d) 实现 [#32](https://github.com/hxsf/AI-printed-3D-marker/issues/32) 与 [#33](https://github.com/hxsf/AI-printed-3D-marker/issues/33)。布局、交互和 SVG 依据已确认的 [UI / UE 规格](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md)。公开风扇座 A/B 的 GLB 和 BREP 分别用于可见性拾取和精确查询。

| 用例 | Chromium 实际操作 | 观察与断言 |
| --- | --- | --- |
| UE-01 | 点单行组按钮与旁边的下拉，切双行，滚动窄工具区，切暗色，刷新与恢复默认。 | 单行菜单只有专用动作，双行保留五组 Auto。密度切换保留当前命令和读数，刷新恢复密度和命令，保留草稿文字。输入框中的快捷键作为文字输入，分屏共享一个工具栏。 |
| UE-02 | 用移动 Auto 在模型上左拖、右拖、滚轮；在剖面上拖动、滚轮和翻视。 | 左拖移动相机与目标，右拖绕目标旋转，无浏览器菜单；滚轮改变倍率。剖面禁用旋转命令，拖动只改观察坐标。 |
| UE-03 | 正交顶视悬停、点击，改变缩放和分屏宽度，再右拖至斜视。分别拾取顶点、边中点、面内、空白和一个经 GLB 数据确认的折线接点。 | B 顶视拾取 `edge-0014`（Z=6.0 mm），斜视拾取露出的 `edge-0031`（Z=4.2 mm）。两圈均为 Ø7.00 mm。悬停坐标与提交一致，测距、标注和切面方向查询都验证了台肩的引用和高度。折线接点保留边上位置身份。 |
| UE-04 | 用顶部的两点距离、孔径分别量 A/B，再建 Z=5.1 mm 同位剖面；尝试直边、斜截椭圆、空白和跨版引用，改切面修订，按 Escape。 | A/B 的 3D 孔径和两点距离均显示 7.00 mm；剖面是 5.20 / 7.00 mm。直边、椭圆和空白无孔径读数，跨版请求返回 422。修改切面修订清除旧读数；Escape 清除当前窗格的临时读数。 |

测量结果只在当前工作台运行期间保留。台肩斜视验证实际取的是远侧可见弧段，测距使用实际吸附位置和内核重定位的结果。当前索引的 3D API 引用是面或边。直线 CAD 边的端点以顶点位置显示，提交时用原生边引用加模型坐标。

[浏览器断言](../web/evidence/measurement-toolbar/report.json) · [亮色正交孔口](../web/evidence/measurement-toolbar/model-top-light.png) · [暗色斜视台肩](../web/evidence/measurement-toolbar/model-shoulder-dark.png) · [窄窗双行](../web/evidence/measurement-toolbar/double-dark-narrow-start.png) · [A 剖面](../web/evidence/measurement-toolbar/section-a.png) · [B 剖面](../web/evidence/measurement-toolbar/section-b.png)

## 复跑

按 [工作台启动说明](../web/README.md) 用独立 API 数据目录载入公开 A/B 样件。以下脚本需要 Chromium 和 Python Playwright，会为公开样件写入测试标注和对话：

```sh
npm run --prefix web build
python3 web/scripts/check-measurement-toolbar.py --output /tmp/workbench-measurement
```
