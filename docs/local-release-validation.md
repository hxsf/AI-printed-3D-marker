# 本地 3MF 发布复现

本页记录 #48 的行为与当时的验收。当前候选需要真实 Git 源提交。复跑当前浏览器与迁移检查见[源码 Git 验收](cad-source-git-validation.md)。

从 [单机生产入口](single-host-deployment.md) 安装依赖并设置 Bambu Studio CLI、同版 `BBL` 预设及 rootless Docker socket。在仓库根目录完成发行构建，将 Chromium 验收输出写到数据目录之外。测试机需要 Python Playwright 和 Chromium。`--scratch-parent` 指向 Docker 可挂载的绝对目录，脚本为每次运行创建临时数据目录与独立 HTTP loopback 端口。

```sh
./deploy/workbench build
python3 tests/local_release_workbench.py \
  --scratch-parent "$PWD" \
  --chromium /usr/bin/chromium \
  --output /tmp/marker-local-release-evidence
```

也可加 `--schema5-api /absolute/path/to/marker-api`，使用 #44 提交 `a3ff3850d6e81a5da4cc205a3990d937e3c927ca` 的已编译 API，在隔离目录先建立 schema 5 和公开样件，再启动此候选验证加性升级。

工作台手动操作顺序如下。

1. 初始化公开样件。打开「修订版 · 平底沉孔」，审批并实际切片。在「切片结果」预览刀路并点「确认此切片结果」，记为 A。
2. 从 A 打开「参数」草稿，设孔深为 `2.40 mm`，等实际重建得到 B。审批、切片并确认 B。
3. 在对话中重新打开 A 的切片结果，展开「正式发布」，填写 `1.0.0` 并发布。从卡片下载原始 3MF。再次提交返回同一记录。
4. 从 B 的切片结果尝试发布 `1.0.0`，应提示已被占用。改用 `1.1.0` 可发布 B。在「项目版本历史」打开来源与摘要，确认两条记录各自指向原审批、CAD 及 3MF。本机待打印队列保持原状。
5. 停止并重启同一数据目录，在另一个会话打开历史并下载 A。历史可读且原始字节一致。脚本还复制一份停机后的隔离数据库，分别破坏 A 的 3MF 与 B 的源码，核对两个下载都被拒绝。

脚本额外检查未确认结果、跨会话提交、预览/确认/3MF 错配、无效 SemVer、原始 CAD 源文件清单及 BREP/STL 摘要。源 Commit ID 在现有样件中为「未记录」。只使用公开合成样件；没有设备、付费 API 或 GitHub Release 参与。生产私有试用数据不参与验收。

## Linux 云端实测

使用生产构建、Chromium 156 和 Bambu Studio `02.09.02.62`。HTTP loopback 保持安全上下文并运行浏览器摘要校验。公开风扇座 A 的孔深为 `1.80 mm`，B 为实际重建的 `2.40 mm`，各实切 H2C 两盘。B 成为当前候选后，A 的 `1.0.0` 仍下载 A 的原始字节。两次发布后队列保持为空。schema 5 升级、同目录重启以及隔离损坏副本均已实测。 [逐项证据](evidence/local-release-workbench.json) · [选回 A 发布](evidence/local-release-older.png) · [重启后从另一会话读取历史](evidence/local-release-history.png)

原 5173 试用入口使用同一个 SQLite 文件升级到 schema 6。更新前后校对原会话、两条队列记录与 57 份切片归档的 SHA-256，独立浏览器实测记录留在隔离目录。用户机器与反代未验证。
