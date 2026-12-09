# 候选补充材料验收

本轮从 [#41 的固定提交](https://github.com/hxsf/AI-printed-3D-marker/commit/d21dba59056fcb2ded60ffabb8d4d7ec2174c839) 验收 [#43](https://github.com/hxsf/AI-printed-3D-marker/issues/43)。使用 Chromium、公开风扇座 A/B、现有确定性 CAD Agent 和本机 Bambu Studio 02.09.02.62 CLI。

| 检查 | 实测结果 |
| --- | --- |
| 模型先到 | 在对话打开公开 B 的 WebGL 模型，再提交两条文字、一幅模型视窗 PNG 和一个定向剖面。各项依次进入同一候选卡片，无需刷新。普通文字按纯文本展示。 |
| 精确剖面 | 从 B 的归档 BREP 求 `Y = 18 mm`，原点 `(0, 18, 0) mm`，法向 `(0, -1, 0)`。中央标签使用已归档的剖面，核对候选 API UUID、CAD 身份、剖面摘要和坐标方向。回放期间没有浏览器 CAD 重算请求。 |
| 历史回放 | 生成独立的 2.40 mm 参数候选后，旧 B 的四项材料保留在 B，初版 A 和新候选均无这些材料。新浏览器上下文从版本历史打开 B 的剖面，刷新后同一标签继续回放。 |
| 隔离与重试 | 浏览器同源 API 拒绝错修订、旧执行、跨会话、错候选、缺候选及错资产路径。拒绝 SVG、URL、路径、零法向和超限请求。重复 UUID 与相同载荷返回原事件，不同载荷返回冲突。Rust 契约另跑了运行中执行上的并发重复提交和 API 进程重启回放。 |
| 冻结产物 | 先完成 B 的真实 H2C 双盘切片、逐盘回放、显式确认和本机入队。追加材料及生成新版后，旧 B 的 manifest、GLB、STL、BREP、切片结果、队列记录及 19 个归档文件与原摘要一致。 |
| 旧预览数据 | 在现有 5173 数据副本演练 schema 5 → 6，逐表比较 13 张旧表及 BLOB。随后在原数据目录升级，页面和数据入口保留。通过 5173 的生产构建打开同一个公开 B、回放剖面并刷新，再次逐行核对原数据，仅多出四条演示材料和对应事件。 |

本轮覆盖补充材料主链和现有切片、队列的归档保护。沿用 #41 其他 UE 的验收。补充材料实测由本机 HTTP 固定样件提交。未从受管容器内实际发送补充材料，未接模型供应商、凭据、打印机或正式发布流程。单机部署 #40 独立。

[Chromium 断言与归档摘要](../web/evidence/preview-supplements/report.json) · [旧版历史回放](../web/evidence/preview-supplements/history-replay.png) · [现有 5173 入口](../web/evidence/preview-supplements/5173.png)

## 复跑

在仓库根目录构建 Rust 二进制，使用 [切片工具设置](web-mvp-integration-validation.md#复跑) 和本机已构建的标准 Agent 镜像。隔离 API 数据，保留正在试用的数据目录。前端开发入口的操作与 5173 生产构建相同。

```sh
cargo build --locked --bins
target/debug/marker-api --data-dir ./data/supplements-test --bind 127.0.0.1:5318 \\
  --cad-python .venv/bin/python \\
  --agent-image marker-agent:web-mvp \\
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES"
```

另开终端运行：

```sh
MARKER_API_URL=http://127.0.0.1:5318 npm --prefix web run dev -- --port 5174 --strictPort
python3 web/scripts/check-preview-supplements.py --output /tmp/marker-supplements-evidence
```

可用 `--bin-dir` 与 `--chromium` 指定二进制。默认契约回归用 `cargo test --locked`。
