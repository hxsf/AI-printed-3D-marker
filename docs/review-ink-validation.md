# UE-05 · 圈选和画笔回放

[#49](https://github.com/hxsf/AI-printed-3D-marker/issues/49) 基于 [#47 固定提交](https://github.com/hxsf/AI-printed-3D-marker/commit/0b410b55ce7467d4ad7c4d687f1373c6a4362fea)，沿用 [已确认的 UI／UE 设计](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md#标注审查附件不改模型)。圈选闭合所画区域。画笔保留开放笔迹。完成后两者进入现有对话附件列表，默认勾选。查看器中的回放使用独立只读标签。

| UE-05 检查 | Chromium 实际动作和断言 |
| --- | --- |
| 聚焦与上下文 | 公开 B 的真实 WebGL 模型和 Y=18 mm 的精确剖面分屏。用单行和双行工具栏绘制，画布只在聚焦窗格可接收手势。实际 H2C 切片窗格中的两个命令均禁用。 |
| 完成与取消 | 在模型和剖面分别绘制圈选及自由线。绘制途中按 Esc 后无草稿。未勾选的模型画笔留在草稿，删除的剖面圈选从草稿及画布移除。发送只包含已勾选的模型圈选和剖面画笔。 |
| 切版与回执 | 提交后暂缓回执，改变活动切面的偏移，切到 A 再画一笔，并更新旧项勾选版本和草稿文字。人为改写回执中一项的预览 ID，前端拒绝清理。按原提交重试后只清除已收到且未编辑的项。 |
| 原视图与调整 | 从历史打开 B 的模型和原剖面。逐个核对原预览、原切面修订与摘要，以及保留的翻向。拖动分屏宽度后，再将浏览器从 1640×960 调到 1220×810，两幅画面的绘制区仍和对应原视图共用捕获宽高比，笔迹点列一致。 |
| 持久回放 | 停止 API 后在同一测试库重启。新 Chromium 上下文从历史打开两幅原视图，无新增 CAD 求交请求。同会话的错版资产、错误剖面摘要和越界点列均被拒绝，消息及原预览保持原样。 |

也复跑了既有的 CAD 边环和剖面轮廓发送、失败重试、迟到回执及重启回放。 [既有附件回归](../web/evidence/review-ink/previous-attachments.json)

笔迹使用现有对话消息附件 JSON，数据库仍是 schema 6。文字、箭头的扩展未纳入本轮。测试使用公开本地样件、真实离线切片和本机队列，未连接打印机或模型供应商。

[浏览器报告](../web/evidence/review-ink/ue05-ink.json) · [缩放后分屏](../web/evidence/review-ink/original-section-resized.png) · [重启后历史](../web/evidence/review-ink/history-after-restart.png)

## 复跑

在 [单机生产工作台](single-host-deployment.md) 完成构建并配置本地 CAD、Bambu Studio 与 Chromium，安装 Playwright。脚本通过生产启动器使用临时数据目录，自动导入 A/B。

```sh
python3 tests/review_ink_browser.py --output /tmp/marker-review-ink
cargo +1.96.0 fmt --all -- --check
cargo +1.96.0 clippy --locked --all-targets -- -D warnings
cargo +1.96.0 test --locked --all-targets
```
