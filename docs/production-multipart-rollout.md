# 统一 5173 多工件生产切换

> 历史记录。以下结果限于当时的版本和环境。当前入口见[工作台部署](single-host-deployment.md)及[API 契约](api-contract.md)。

[合流 #62](https://github.com/hxsf/AI-printed-3D-marker/pull/62) 固定头为 `2e570069c86cc302fbc23635b7f28747d3c1826b`，应用代码来自 `e7ddd737be54958ca739e2577fedbee3562cb03b`。发行入口沿用 `deploy/workbench`。SQLite 仍为 schema 8，模型源裸库由 API 单独保存。切换范围是现有云端单机的 5173。

## 隔离验证结果

- `deploy/workbench build` 完成发行 Rust、Web 资产与 `Dockerfile.agent` 的 `release` 镜像。镜像为 `marker-agent:multipart-2e57006`，ID `sha256:776ca632d428b1cddaafb77b96efc2f7960421162be8730cdc5ba14a0099a6dc`。启动时探针验证了挂载身份。C1、C2 两个 CAD 容器均使用该镜像、无网络、只读根文件系统及仅本次可写的工作区。API 的尝试 socket 只读挂载，容器没有 Docker socket。[受管容器与源码发布证据](evidence/production-multipart-rollout/managed-source-release.json)
- Chromium 156 和 Bambu Studio 02.09.02.62 验证异高样件。两个 Viewer 各自维护显隐，两盘输入都含完整冻结 STL 的两件几何。实际双盘通过摆放校验、逐盘回放、确认及隔离队列重启核验。直接 CLI 的八项负例均拒绝。[双盘浏览器记录](evidence/production-multipart-rollout/multipart-browser.json) · [分屏截图](evidence/production-multipart-rollout/multipart-viewers.png) · [CLI 实测](evidence/production-multipart-rollout/h2c-placement.json)
- #58 生成的旧 schema 8 数据在 #62 启动时保持全表内容和 Git 文件一致，19 项旧队列归档逐个核验。浏览器从 C2 回放 C1 的 11 项附件，实际下载了原先确认、绑定 C1 的 `2.0.0` 3MF。停机副本中的旧队列、旧发布及 C1、C2 独立 Git 提交均可读，回放未触发 CAD 重算。[发布 C1 截图](evidence/production-multipart-rollout/c1-release.png) · [停机副本回放截图](evidence/production-multipart-rollout/restored-review.png)
- Rust 1.96 Clippy、18 项 HTTP 契约及历史 SQLite 迁移测试通过。上述 CAD、切片及发布均使用公开合成样件。

## 原 5173 实测

2026-12-09 09:19:30 UTC 开始停机窗口，先备份并在隔离副本用完整生产入口演练。恢复报告确认 schema 8、原 SQLite 行、2 个队列条目和 57 项切片归档仍一致。这个试用快照原本没有正式发布或模型源提交，带独立 Git 和正式发布的旧库恢复由前述 #58 隔离样件验证。随后启动 `2e57006` 在同一数据目录提供 5173，用原 SQLite inode。09:20:26 UTC 完成浏览器读侧复核。浏览器校验原 GLB 并加载零件树，静态入口与本次发布构建逐字节相同。[恢复和切换记录](evidence/production-multipart-rollout/trial-restore-and-cutover.json) · [5173 读侧复核](evidence/production-multipart-rollout/trial-live-summary.json)
