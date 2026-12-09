# UE-05 · 文字和箭头

[#51](https://github.com/hxsf/AI-printed-3D-marker/issues/51) 基于 [#50 固定提交](https://github.com/hxsf/AI-printed-3D-marker/commit/8f0ebb490a0446d4646be64b216150cc887afd65)，沿用 [已确认的 UI／UE 设计](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md#标注审查附件不改模型)。

从工具栏「标注」选择文字或箭头。文字点下位置后打开纯文本输入，箭头按拖动起点与终点保存方向。有效吸附可记录模型原生面／边，或原切面的截线／端点。空白位置和无法确认的落点保存为画面坐标。完成后沿用默认勾选的对话附件和原视图只读回放，消息继续使用 schema 6 的附件 JSON。

| UE-05 检查 | Chromium 实测 |
| --- | --- |
| 真实模型与剖面 | 在公开 B 的 WebGL 顶视图写入空白文字、拾取孔口文字，再拖出孔口到空白的箭头。在 Y=18 mm 精确剖面回放前完成翻向，写入截线上的文字，并用双行工具栏拖出空白到截线端点的箭头。两个箭头的头部与保存的终点一致。 |
| 输入和取消 | 把包含 `<b>`、URL 字符串及工具快捷键字母的说明保留为纯文本。Tab 在输入弹窗内循环。Esc 取消文字或未完成的箭头时无草稿附件。 |
| 发送和错版 | 五条带相机或切面状态的附件默认勾选。模拟暂时失败后以同一提交重试。模型的有效吸附返回该版原生 CAD 引用，剖面引用同一修订的截线。错版模型引用和不存在的剖面曲线均拒绝，原消息不变。 |
| 缩放和重启 | 调整正在使用的模型和剖面缩放，移动活跃切面并切到 A。再回点历史，保存的原 B 文字位置和箭头方向保持一致。缩小窗口以及重启 API 后，从新浏览器上下文重放同一批标注，无浏览器发起的 CAD 重算。 |
| 既有附件 | 复跑 #50 的圈选和画笔、切片窗格禁止绘制、混版与迟到回执、分屏调整和重启回放。另跑既有 CAD 边环及剖面轮廓的发送、重试与历史回放。 |

实测为 Linux 上的 Chromium、公开风扇座和本地 CAD。其他浏览器、触控和未支持精确拾取的曲线未纳入回归。未使用模型供应商或连接设备。

[文字与箭头报告](../web/evidence/review-text-arrow/ue05-text-arrow.json) · [纯文本截图](../web/evidence/review-text-arrow/literal-text.png) · [缩放后回放](../web/evidence/review-text-arrow/scaled-callouts.png) · [重启后回放](../web/evidence/review-text-arrow/callouts-after-restart.png) · [圈选与画笔回归](../web/evidence/review-text-arrow/ink-regression.json) · [边环及剖面回归](../web/evidence/review-text-arrow/previous-attachments.json)

## 复跑

按 [单机生产工作台](single-host-deployment.md) 构建，配置本地 CAD、Bambu Studio、Chromium 和 Playwright。脚本启动隔离的生产 API，导入公开样件，在重启时复用测试数据目录。

```sh
python3 tests/review_text_arrow_browser.py --output /tmp/marker-review-text-arrow
python3 tests/review_ink_browser.py --output /tmp/marker-review-ink-regression
cargo +1.96.0 clippy --locked --all-targets -- -D warnings
cargo +1.96.0 test --locked --all-targets
```
