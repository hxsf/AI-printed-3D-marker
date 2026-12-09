# Web 合流验收 · 从孔壁标注到本机队列

关联 [#26](https://github.com/hxsf/AI-printed-3D-marker/issues/26)。在 [#38 `36188e5`](https://github.com/hxsf/AI-printed-3D-marker/commit/36188e5) 上合入 [#37 `ee13625`](https://github.com/hxsf/AI-printed-3D-marker/commit/ee13625)，沿用 [UI / UE 规格](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md)。

从公开 B 的孔壁标注进入「样件演示 · 修改孔深」。归档候选旁提供「准备此版本切片」，用该预览 ID 预选切片表单。审批切片、确认结果和本机入队分别由用户触发。切片结果里的「打开来源模型」按归档绑定的预览 ID 返回模型。切片窗格聚焦后，公共工具栏提供移动 Auto 和旋转、平移、缩放，盘、层位与相机继续按窗格和盘独立。

| 用例 | Chromium 操作与核对 |
| --- | --- |
| 合流新增 · 归档候选 | 在 B 的 `fan-seat/face-0011` 标注并发送给确定性 CAD Agent。2.10 mm 尝试中途接收纠偏，归档 2.40 mm 候选。Y=18 mm 的同位剖面验证 B 原孔壁 1.80 mm、候选两点击距 2.40 mm；候选顶面圆口测得 Ø7.00 mm。测量与剖切使用同一份候选身份。 |
| 合流新增 · 归档切片 | 聚焦原 B 模型时，从胜出候选的卡片预选切片。核对审批的预览 ID、manifest、STL 与实际候选一致，Bambu Studio 真实切出 H2C 双盘。由切片结果回到同一候选，再确认和单独入队。 |
| UE-01～04 · 既有回归 | 复跑单双行、亮暗、宽窄、分屏、Esc 与刷新。B 正交顶视命中 Z=6.0 mm 孔口，斜视命中露出的 Z=4.2 mm 台肩。检查实际引用，排除 GLB 折线接点误作顶点、椭圆读孔径及跨版引用。 |
| UE-05/06 · 既有回归 | 复跑边环候选、附件勾选、发送重试、迟到回执与历史剖面回放。验证选面定向和第二点定锚、选线与对齐、相邻剖面隔离、连续精调与迟到响应。 |
| UE-08 · 既有与新增 | 对胜出候选的真实双盘复跑层轨、实际 Z、换盘、分屏、坏字节拒绝与重试、迟到下载和确认后另行入队。新增断言共享移动命令只影响焦点切片，切换单双行保留操作。丢失入队回执后刷新重试，仍返回同一 ID。 |
| 归档与重启 | 核对两盘输入 3MF 与候选 STL 逐三角形一致，正式 3MF 与两盘 G-code 的摘要与确认、队列项一致。再归档 2.70 mm 候选并重启 API，既有队列与归档字节保持一致。在独立副本截断盘文件，验证队列阻塞与 HTTP 409。 |

本次沿用对话内孔深输入。参数面板及 UE-07、未接通的圈选和画笔、#24/#25 两套旧库的实跑升级未纳入本次验收。[已存档的旧库迁移验证](mvp-integration-validation.md#实跑旧库升级)

## 复跑

按 [MVP 集成验收](mvp-integration-validation.md#在专用云复现)准备 Rust API、发行 CAD Agent 镜像、CadQuery、Playwright、Chromium 和 Bambu Studio 02.09.02.62。新增的 `frontend` 阶段使用独立端口和临时数据库验证公开 A/B。

```sh
npm ci --prefix web
npm run --prefix web build
cargo build --locked --bins
python3 tests/mvp_workbench_queue.py --phase frontend --bin-dir target/debug \
  --agent-image marker-agent:mvp26 --bambu-studio "$BAMBU_STUDIO" \
  --bambu-profiles "$BAMBU_PROFILES" --output /tmp/marker-web-mvp-evidence
```

UE-01～04 使用 [工作台测量脚本](web-measurement-toolbar-validation.md#复跑)。UE-05/06 使用[对话和精确剖面脚本](../web/README.md#验证)。G-code 解析断言使用 `node --experimental-strip-types web/scripts/check-gcode.mjs`。

[合流浏览器报告](../web/evidence/mvp-integration/frontend-browser-to-queue.json) · [候选剖面实测](../web/evidence/mvp-integration/candidate-distance.png) · [真实双盘分屏](../web/evidence/mvp-integration/ue08-split.png) · [同版待打印条目](../web/evidence/mvp-integration/ue08-queue.png)
