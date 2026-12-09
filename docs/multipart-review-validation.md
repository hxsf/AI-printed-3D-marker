# 多工件审查验收

范围见 [#55](https://github.com/hxsf/AI-printed-3D-marker/issues/55) 和[已确认的工作台规格](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md#查看器与可停靠控件)。验收样件由 [CadQuery 生成脚本](../cad_samples/multipart_fixture/model.py) 实际构建。两份快照分别包含一个长方体 `base` 和一个直径从 6 mm 变为 8 mm 的圆柱 `pin`，两个实体都从 Z=0 延伸到 Z=6 mm，使用真实 BREP、STEP、STL、GLB 和几何索引。

在模型标签右侧的「添加控件」打开「零件树」。名称选择零件，眼睛切换显隐，独看后可恢复先前的显隐。只读「导航器」显示聚焦模型的总览和可见零件。显隐按模型标签保存，模型来源、原生引用和坐标系继续绑定原归档。剖面和切片读取整份模型。模型审查笔迹使用捕获时的可见零件，旧笔迹没有显隐记录时显示完整模型。定位历史原生面／边环标注时，只在打开的目标 Viewer 恢复被引用的零件。

## 复跑

先按[单机说明](single-host-deployment.md)配置 CAD Python、Bambu Studio 和构建环境。以下脚本会各自启动临时数据目录，使用 Chromium 访问生产构建。

```sh
cargo build --locked --release --bins
npm --prefix web run build
python3 tests/multipart_review_browser.py --output /tmp/multipart-review
python3 tests/review_ink_browser.py --output /tmp/multipart-review-ink
python3 tests/review_text_arrow_browser.py --output /tmp/multipart-review-callouts
```

在独立试用数据目录中也可以运行 `python3 -m cad_samples.multipart_fixture --output /tmp/multipart-fixture`，再用 `python3 web/scripts/seed-multipart.py --api "$API" --fixture /tmp/multipart-fixture` 归档样件。打开输出会话对应的 `/?session=<session UUID>`。以该路径打开工作台可切换该样件的两个归档。

## 验收范围

本轮切片采用等高样件。最初 4 mm 底座与 6 mm 圆柱的组合在翻转盘触发了已有的 Bambu 回执 XY 校验，适配器拒绝归档。本轮没有更改切片器或扩展其摆放能力。浏览器与离线切片均使用公开样件。没有验证私有装配、其他浏览器、连接打印机或实物打印。

## 爆炸预览

当前代码没有爆炸预览命令或零件位移。本轮验证的是同一归档内原坐标的显隐与审查。未来如加入爆炸预览，需先决定在变换状态中是否允许拾取、测量和标注。要允许拾取，需将命中点按所属零件逆变换到原 CAD 坐标并核验归档引用。完整装配剖面的平面和各零件交点仍以同一原始坐标系求解。原视图附件目前只能保存原版相机与显隐，未定义爆炸状态的附件回放。
