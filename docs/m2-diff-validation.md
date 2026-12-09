# M2 工作台变更审查

此增量叠在 #24 的 `8f9f95d` 上，验收 [Issue #21](https://github.com/hxsf/AI-printed-3D-marker/issues/21) 中的[变更审查用例](model-review.md#变化审查diff)。沿用[已确认的工作台布局](https://github.com/hxsf/AI-printed-3D-marker/blob/8f9f95d/docs/web-review-handoff.md)，使用原工具窗、编辑标签和查看器。

## 操作

1. 打开实际改深候选。候选卡的「审查变更」打开可停靠的工具窗。也可从右侧「添加控件」打开「变更审查」。上方显示归档基准和当前审查候选。
2. 点删除区域，在基准模型的变更标签中查看高亮。点新增区域，在候选模型的变更标签中查看高亮。点击会将相机对准区域。高亮绘制的是内核布尔差异的区域 GLB，可透视观察被实体挡住的区域。普通模型标签保留独立的拾取和标注。
3. 打开「并排精确剖面」。对同一组剖切参数分别查询两个版本的归档 BREP。共享显示范围、平移、缩放和翻向。对公开风扇座的指定孔，两个查看器各显示实际截线的直线孔壁长度。
4. 选择其他版本时，工具窗随该标签切换。基准缺失、没有归档差异、内核未检出实体变化、读取失败各有独立反馈。

## 从独立入口复跑

准备 [#24 的受管 CAD Agent 与 CAD Python](m2-workbench-validation.md#复现)，使用另一个数据目录。以下使用 3019 和 5182，便于与原 5173 预览并行。

```sh
target/debug/marker-api --data-dir ./data/m2-diff --bind 127.0.0.1:3019 \
  --cad-python .venv/bin/python --agent-image marker-agent:local
```

```sh
python3 web/scripts/seed-review.py --api http://127.0.0.1:3019
npm ci --prefix web
MARKER_API_URL=http://127.0.0.1:3019 web/node_modules/.bin/vite \
  --config web/vite.config.ts --host 0.0.0.0 --port 5182 --strictPort web
```

```sh
.venv/bin/python web/scripts/check-cad-diff.py --output /tmp/marker-diff-browser
```

验收 Python 需要 Playwright 和 `cad_samples/requirements.txt` 的依赖。Chromium 在 5182 的真实页面创建两份深度候选，验证删除和新增区域、同位剖面、切版以及失败重试。无变化用例用更粗的细分参数重导出同一 BREP。原版与重导出的 GLB 摘要不同，实际内核布尔比较返回空变化。错误注入覆盖差异报告 HTTP 503 与区域 GLB 响应字节损坏。

## 浏览器结果

- B 版 1.80 mm 孔深加深到 2.40 mm，在 B 基准上高亮 `17.643 mm³` 删除区域。改浅到 1.20 mm，在新候选上高亮同体积新增区域。
- 对加深候选和基准使用 `Y = 18 mm`、法向 `[0, -1, 0]` 同位求交，工作台展示实测 `1.80 mm` 与 `2.40 mm`，两侧共享视野和翻向。
- 无基准和缺少归档差异分开显示。只改变网格细分的快照报告无实体变化。差异清单 503 与区域字节损坏都可以重试，期间没有高亮。切换到普通模型或其他版本后，旧区域没有附着到新模型。

[机器记录](../web/evidence/cad-diff-browser.json) · [删除区域](../web/evidence/cad-diff-removed.png) · [新增区域](../web/evidence/cad-diff-added.png) · [同位精确剖面](../web/evidence/cad-diff-paired-sections.png)

## 范围

此实现读取候选随附的 `cad-geometric-diff/v1` 归档，支持已有资产覆盖的基准与候选对。任意两版的临时布尔比较、跨零件配对与跨版本面级映射仍属后续工作。比较视图按原快照隔离。刷新后可从历史候选重新打开。

## 已识别工件的区域审查

双工件回归使用公开异高样件。冻结基准与候选共享长方体 base，仅圆柱 pin 的半径从 3 mm 改为 4 mm。归档前对 base 做双向 BREP 布尔差。变化列表显示工件 ID、区域类型、体积和 XYZ 范围。比较标签只叠加归档区域；用标签关闭按钮清除高亮，普通模型的相机、显隐和标注按原视图保留。

区域资产额外记录工件 ID，并与冻结两版的工件及差异清单核对。对多个已配对工件，区域路径按变更 ID 分开。GLB 同时绑定变更 ID、工件 ID 和前后冻结 CAD 身份。未知工件的清单报错，工作台不提供高亮。已有单工件历史路径继续可读。工件配对由生产者明确提供。

### 双工件和 R1 复跑

在独立检出，沿用仓库同源测试所需的 Playwright、Chromium、CAD Python 和本机 Bambu 工具路径。此用例只做预览和差异，没有切片步骤。单侧和双侧用例均由仓库生成公开合成几何。TEST_ROOT 是独立临时文件夹。

~~~sh
cargo build --locked --release --bin marker-api --bin fake-agent
npm ci --prefix web
npm --prefix web run build
python3 -m cad_samples.multipart_fixture --case r1 --output "$TEST_ROOT/r1"
python3 -m cad_samples.multipart_fixture --case both --output "$TEST_ROOT/both"
python3 tests/multipart_diff_browser.py --bin-dir target/release --web-dir web/dist \
  --r1 "$TEST_ROOT/r1" --both "$TEST_ROOT/both"
~~~

R1 只应列出 left。左顶层精确新增体积为 64 mm³，right 与 base 在逐工件布尔差中没有区域。双侧样件应列出 left 和 right，点击时分别下载不同 GLB 并在比较标签显示。错误归属用例有完整资产摘要，仍必须拒绝。
