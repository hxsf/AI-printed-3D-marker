# M2 工作台变更审查

> 历史记录。以下结果限于当时的版本和环境。当前入口见[工作台部署](single-host-deployment.md)及[API 契约](api-contract.md)。

此增量叠在 #24 的 `8f9f95d` 上，验收 [Issue #21](https://github.com/hxsf/AI-printed-3D-marker/issues/21) 中的[变更审查用例](model-review.md#变化审查diff)。沿用[已确认的工作台布局](https://github.com/hxsf/AI-printed-3D-marker/blob/8f9f95d/docs/web-review-handoff.md)，使用原工具窗、编辑标签和查看器。

## 浏览器结果

- B 版 1.80 mm 孔深加深到 2.40 mm，在 B 基准上高亮 `17.643 mm³` 删除区域。改浅到 1.20 mm，在新候选上高亮同体积新增区域。
- 对加深候选和基准使用 `Y = 18 mm`、法向 `[0, -1, 0]` 同位求交，工作台展示实测 `1.80 mm` 与 `2.40 mm`，两侧共享视野和翻向。
- 无基准和缺少归档差异分开显示。只改变网格细分的快照报告无实体变化。差异清单 503 与区域字节损坏都可以重试，期间没有高亮。切换到普通模型或其他版本后，旧区域没有附着到新模型。

[机器记录](../web/evidence/cad-diff-browser.json) · [删除区域](../web/evidence/cad-diff-removed.png) · [新增区域](../web/evidence/cad-diff-added.png) · [同位精确剖面](../web/evidence/cad-diff-paired-sections.png)

## 已识别工件的区域审查

双工件回归使用公开异高样件。冻结基准与候选共享长方体 base，仅圆柱 pin 的半径从 3 mm 改为 4 mm。归档前对 base 做双向 BREP 布尔差。变化列表显示工件 ID、区域类型、体积和 XYZ 范围。比较标签只叠加归档区域；用标签关闭按钮清除高亮，普通模型的相机、显隐和标注按原视图保留。

区域资产额外记录工件 ID，并与冻结两版的工件及差异清单核对。对多个已配对工件，区域路径按变更 ID 分开。GLB 同时绑定变更 ID、工件 ID 和前后冻结 CAD 身份。未知工件的清单报错，工作台不提供高亮。已有单工件历史路径继续可读。工件配对由生产者明确提供。
