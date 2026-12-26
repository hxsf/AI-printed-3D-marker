# 本地 3MF 发布记录

> 历史记录。以下结果限于当时的版本和环境。当前入口见[工作台部署](single-host-deployment.md)及[API 契约](api-contract.md)。

脚本额外检查未确认结果、跨会话提交、预览/确认/3MF 错配、无效 SemVer、原始 CAD 源文件清单及 BREP/STL 摘要。源 Commit ID 在现有样件中为「未记录」。只使用公开合成样件；没有设备、付费 API 或 GitHub Release 参与。生产私有试用数据不参与验收。

## Linux 云端实测

使用生产构建、Chromium 156 和 Bambu Studio `02.09.02.62`。HTTP loopback 保持安全上下文并运行浏览器摘要校验。公开风扇座 A 的孔深为 `1.80 mm`，B 为实际重建的 `2.40 mm`，各实切 H2C 两盘。B 成为当前候选后，A 的 `1.0.0` 仍下载 A 的原始字节。两次发布后队列保持为空。schema 5 升级、同目录重启以及隔离损坏副本均已实测。 [逐项证据](evidence/local-release-workbench.json) · [选回 A 发布](evidence/local-release-older.png) · [重启后从另一会话读取历史](evidence/local-release-history.png)

原 5173 试用入口使用同一个 SQLite 文件升级到 schema 6。更新前后校对原会话、两条队列记录与 57 份切片归档的 SHA-256，独立浏览器实测记录留在隔离目录。用户机器与反代未验证。
