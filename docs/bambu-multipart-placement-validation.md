# H2C 异高多工件翻转盘

关联 [#59](https://github.com/hxsf/AI-printed-3D-marker/issues/59)。原公开样件包含同底面的 4 mm 高长方体和 6 mm 高圆柱，归档 STL 的 SHA-256 为 `554d9a3fb2c0f01e4c6057535c8edec211db3c47c78b862c834152e60aca92e7`。两盘各输入同一份完整 STL 作为一个模型实例，保留两个分离的实体。翻转盘绕 X 旋转 180°，整个实例的最低面贴床，因此长方体翻转后底面离床 2 mm。

以 #57 的 `66953c2aa9cd8f41f0cbbe226ad9ae1ceb08699a` 用真实 Bambu Studio 02.09.02.62 重现。相同版本源码分别读取 [CLI 对象包围盒](https://github.com/bambulab/BambuStudio/blob/v02.09.02.62/src/BambuStudio.cpp#L8401-L8420)和[首层截片或 brim 边界](https://github.com/bambulab/BambuStudio/blob/v02.09.02.62/src/libslic3r/Print.cpp#L2113-L2132)。盘 2 的报告模型边界及从导出 3MF 网格、组件与 build 矩阵计算得到的模型边界均与计划一致，实例也留在原指定盘。原校验拿启用支撑时的首层足迹对比完整 CAD 模型的 XY 边界，因此拒绝归档。盘 2 输入 build 变换的平移为 `[502.5, 130, 6]` mm，导出为 `[500, 130, 3]` mm。导出网格本地坐标同时重新居中，应用翻转和平移后的模型坐标一致。CLI 的 X 坐标包含第二盘的 396 mm 偏移。 [原版实测](../web/evidence/bambu-multipart-placement/baseline.json)

| 盘 2 记录 | 盘内边界 `[xmin, ymin, xmax, ymax]`（mm） |
| --- | --- |
| 计划模型 | `[84.5, 122, 123.5, 138]` |
| 导出 3MF 的模型 | `[84.5, 122, 123.5, 138]` |
| 启用支撑时的首层足迹 | `[82.02727, 119.21194, 123.49999, 140.78804]` |

校验以冻结 STL 的全部三角形为基准，在盘坐标中与导出网格逐顶点比对并核对三角形及朝向。坐标容差为 0.0001 mm，以适配导出浮点精度。CLI 的模型边界继续用原 0.03 mm 容差核验。首层足迹验证归属与床边界，允许在盘内随支撑变化。G-code 的对象编号须匹配本盘输入与导出的实例，原文件摘要与作业标记校验照常执行。 [真实 CLI 与篡改拒绝记录](../web/evidence/bambu-multipart-placement/adapter.json)

实际关闭支撑后，Bambu 在翻转盘报告悬空，首层只剩圆柱附近的足迹。该作业仍被拒绝，可启用支撑或使用工作台已有的「单盘 · 正放」。两种可用摆放均使用同一原 STL 实测。摆放与支撑按模型实例计算，工件相对位置保留。PR 验收到本机待打印归档，范围不包含真实打印、其他机型或其他 Bambu Studio 版本。

Chromium 156 从工作台审批异高和等高两种快照，均实际切出 H2C 双盘、回放两盘刀路、确认及加入隔离的待打印队列。两盘的输入网格逐顶点匹配原 STL，重启后复核队列归档摘要。 [异高 Chromium](../web/evidence/bambu-multipart-placement/chromium-unequal.json) · [等高 Chromium](../web/evidence/bambu-multipart-placement/chromium-equal.json)

云磁盘不足，生产启动器未完成 Docker 挂载探针。Chromium 使用本机临时同源入口提供原 Web 构建，`/v1` 转发给真实 Rust API，CAD 和切片仍使用原宿主工具。5173 与原试用数据保持原样。

已有风扇座 A/B 的 M3 真实 HTTP 回归通过，覆盖双盘、单盘、支撑切换、摘要错配及重启。 [M3 回归](../web/evidence/bambu-multipart-placement/m3-compatibility.json)

## 复跑

使用[单机启动配置](single-host-deployment.md)中的工具链。各脚本使用独立数据目录。

```sh
python3 tests/bambu_multipart_placement.py --studio "$BAMBU_STUDIO" --profiles "$BAMBU_PROFILES" --output /tmp/multipart-placement-guard
python3 tests/multipart_review_browser.py --base-height 4 --output /tmp/multipart-placement-unequal
python3 tests/multipart_review_browser.py --base-height 6 --output /tmp/multipart-placement-equal
```
