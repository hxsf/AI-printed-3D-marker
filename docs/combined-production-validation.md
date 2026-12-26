# 候选补充材料与本地发布合流验收

> 历史记录。以下结果限于当时的版本和环境。当前入口见[工作台部署](single-host-deployment.md)及[API 契约](api-contract.md)。

候选基于 [#47 生产补充材料](https://github.com/hxsf/AI-printed-3D-marker/commit/0b410b55ce7467d4ad7c4d687f1373c6a4362fea) 和 [#48 本地 3MF 发布](https://github.com/hxsf/AI-printed-3D-marker/commit/def30c8173e43120daff885e945b5d8b9b07b40b)。使用 [单机生产入口](single-host-deployment.md) 构建与启动。

## Linux 云端结果

使用 Chromium `156.0.8078.79`、Rust `1.96.0` 和 Bambu Studio CLI `02.09.02.62`。同一生产浏览器打开重建候选、接收并回放材料，切回明确确认的旧版发布与下载，队列项和旧模型的 19 份切片归档保持原样。[同一浏览器的结构化结果](evidence/combined-production-workbench.json) · [精确剖面回放](evidence/combined-production-supplement.png) · [旧切片发布](evidence/combined-production-release.png)

两种 schema 6 分别由原提交在独立目录写入公开测试数据。schema 5 使用 `c7b6d84` 的运行代码，#44 的 `a3ff385` 只增补文档和验收证据。原试用目录的停机备份另作恢复演练。 [迁移与恢复逐项证据](evidence/combined-schema7-migration.json)

已验证 #47 与 #48 的旧程序拒绝打开升级后的独立副本，原数据保持一致。

两条既有固定样件回归均已在合流生产构建复跑。Rust fmt、Clippy 和 HTTP 契约回归通过。 [补充材料独立回归](evidence/combined-fixed-supplements.json) · [正式发布独立回归](evidence/combined-fixed-release.json)

原 5173 试用入口在停机备份恢复演练通过后，使用运行代码 `70ca8a2` 原地升级。SQLite 文件、原会话、两条队列和 57 份切片 BLOB 保持原值。生产 Chromium 重新核对了原 GLB 摘要并打开正式发布历史。 [原地升级核对](evidence/combined-5173-cutover.json)

测试范围为 Linux 云端和公开样件。用户机器和用户的 HTTPS 反代未实测。
