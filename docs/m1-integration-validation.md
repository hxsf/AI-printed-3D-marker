# M1 集成验证

候选分支包含 PR #5 的 WebGL 2、版本化几何标注和剖面设计，PR #6 的 CAD CLI 与固定资产，以及 PR #9 中含 PR #7 的 Rust API 历史。假 Agent、HTTP 验收和 CAD CLI 的归档回读共用 `artifacts/cad-sample/`。该目录的固定文件与 PR #6 提交 `0a31123` 逐字节一致。

## 复现

从仓库根目录运行。实测环境使用 Rust 1.96.0、Python 3.12.14、CadQuery 2.7.0、OCP 7.8.1.1.post1、Playwright 1.62.0、Chromium 156.0.8078.79 和 Three.js r187。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r cad_samples/requirements.txt 'playwright==1.62.0'
npm ci --prefix tests/browser

cargo fmt --all -- --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
cargo build --locked --bins
python -m unittest discover -s tests -v

EVIDENCE=$(mktemp -d)
python -m cad_samples build --output "$EVIDENCE/pair"
python tests/snapshot_consumer.py --sample-root "$EVIDENCE/pair" --output "$EVIDENCE/http-rebuilt"
python tests/snapshot_consumer.py --output "$EVIDENCE/http-fixed"
python tests/browser_smoke.py "$EVIDENCE/pair" --output "$EVIDENCE/browser"
```

`--sample-root` 通过真实 HTTP 逐版提交重建包。测试先在同一 SQLite 库中的另一个会话用假 Agent 导入固定 A/B，再导入重建 A/B，验证原始与新身份能够共存。浏览器脚本输出 `browser-report.json` 和 `pair.png`，消费者输出资产、内核定位结果和 `report.json`。文档中的 [curl、假 Agent 与直接导入流程](api-contract.md#运行与-ab-两版读写)也单独执行。

## 实测结果

[机器可读的实测记录](evidence/m1-integration.json)包含二进制摘要、预览身份、HTTP 结果、浏览器命中位置与重启后读回的标注 ID。

| 检查 | 结果 |
| --- | --- |
| CAD CLI 和内核 | 13 项通过。重建的 A/B 各自产物及 manifest 可逐字节再现，固定 BREP 摘要保持一致。Y = 18 mm 同位置剖面区分圆锥沉头与平底沉孔。布尔差仅移除 29.5184045731 mm³，范围约 `[14.5, 14.5, 4.2]` 至 `[21.5, 21.5, 6]` mm。 |
| Rust 回归 | fmt、Clippy、12 项真实 HTTP 用例和 schema 1 → 2 的迁移验收通过，覆盖旧执行晚到、竞态、不可变归档和历史标注。 |
| HTTP 归档与重启 | 固定和重建两组的 A、B 各有 19 项资产。GLB/STL、索引、固定剖面、BREP、STEP、源码与清单重启前后与输入逐字节一致。A 索引混配 B STL 或 GLB 均返回 `422 snapshot_mismatch`，当前候选、事件和预览历史不变。 |
| HTTP 消费者 | 每组在重启前后合计 4 次实时 GLB 加载与选面、8 次归档 BREP 面/边定位。A 面为 `CONE`，B 面为 `CYLINDER`，两版孔口边均为 `CIRCLE`。浏览器从实时模型建立的标注在 API 重启后按原预览读回。 |
| WebGL 2 样件测试 | Chromium 渲染 A/B 和差异叠加，执行相机拖转和屏幕点选。三份 GLB 的 Khronos 校验均为 0 错误、0 警告。 |

修复前，旧 CLI 重建包仅因 STEP 导出时间改变 manifest，复用原 CAD 预览 ID 时实测返回 `422 snapshot_mismatch`。新 CLI 固定 STEP 头的时间戳，并将 STEP 摘要和内核版本纳入 ID 计算。API 继续拒绝原身份绑定不同清单。

## 验收边界

- M1 的产品验收还需要按确认稿在正式工作台完成面／边点选、标注与刷新回看。本次浏览器使用测试页面。WebGL 2 指针测试读取重建资产，独立的同源消费者通过真实 API 加载、射线选面与读写标注。正式页面的部署接线、跨域和交互仍待验证。
- API 提供固定剖面下载与面／边解析。任意切面的内核求交、分屏精调、顶点和环选、对话标注附件及跨版本拓扑映射仍待实现。CAD 差异验证覆盖同坐标单零件。
- API 按可信本地 producer 的导出格式检查完整性与身份。真实 Agent 中止及恢复、Docker 权限与资源隔离、正式确认与发布、切片、队列和打印均不在本次验收范围内。
