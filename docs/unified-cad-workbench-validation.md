# 受管纠偏与爆炸预览的生产联合验收

本分支合入 [#72 的受管纠偏](https://github.com/hxsf/AI-printed-3D-marker/pull/72)和 [#73 的爆炸预览前端](https://github.com/hxsf/AI-printed-3D-marker/pull/73)。两个场景使用同一生产启动器、同源 Web/API 和同一个独立 SQLite 数据目录。Agent 通过 rootless Docker 运行，切片使用本机 Bambu Studio CLI 和对应预设。

## 用公开样件复跑

按 [单机部署](single-host-deployment.md)配置 Docker、CAD Python、Bambu CLI 和 Chromium。验收环境另需 Playwright。首次构建运行生产入口的 `build` 命令。已有与此候选使用同一 Agent 源码、协议、锁文件和 CAD 模块的正常发布镜像时，可设置 `MARKER_AGENT_IMAGE` 复用，只重建 Rust 与 Web。

```bash
./deploy/workbench build
python3 tests/unified_cad_workbench_browser.py \
  --scratch-parent /absolute/path/visible/to/docker \
  --output /absolute/path/to/local-evidence
```

风扇座测试从浏览器核对 API 持久接收与首条真实 CAD 进展。旧容器启动期间连续纠偏两次，回执早于旧容器移除。中间目标跳过容器启动，旧写入返回 `409 stale_attempt`。最终版本通过 BREP 精确截面核对孔深。

异高的公开长方体与圆柱样件随后进入同一工作台。浏览器核对零件树、导航器、爆炸预览三面板、分屏状态和复位行为，读取原版精确剖面。模型处于展开且隐藏圆柱时仍可实际切片。确认后显式加入本机待打印队列，逐盘核对原完整 STL 的摆放以及入队时绑定的归档。工作台重启后核对切片归档和历史标注，再按原事件与摘要核对之前纠偏生成的候选。验收摘要仅输出计时、尺寸和计数，可重放代码与本地生成的报告、截图分开保存。

## 原目录切换

先运行公开样件验收。停止当前服务并备份整个数据目录，包含 SQLite、可能存在的 WAL、会话清单和本地源码 Git。在独立副本用候选验证旧会话、模型和下载，随后用上一版原二进制与 Web 在同一副本复核回退。核对数据库行、冻结 BLOB、Git 文件和归档摘要后，在原目录启动候选。保留上个版本的静态摘要路径供已打开的标签读取。若切换检查失败，先停止候选，再用上一版入口与原目录恢复服务。 [单机备份恢复](single-host-deployment.md#停止备份与恢复)
