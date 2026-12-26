# 标注回放与源版本发布合流验收

> 历史记录。以下结果限于当时的版本和环境。当前入口见[工作台部署](single-host-deployment.md)及[API 契约](api-contract.md)。

合流以 [#56 源码 Git](https://github.com/hxsf/AI-printed-3D-marker/commit/c55b97a40fbde5e5fb213d33d9397ad68635b78d) 为基底，合入 [#54 文字和箭头](https://github.com/hxsf/AI-printed-3D-marker/commit/4163631ff9327a5ce36c1b622e744314e2d590f0) 及其 [#50 圈选和画笔](https://github.com/hxsf/AI-printed-3D-marker/commit/8f0ebb490a0446d4646be64b216150cc887afd65)。沿用已确认的 [UI／UE](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md#标注审查附件不改模型) 和 schema 8。

## Linux 云端实测

使用 Chromium `156.0.8078.79`、Rust `1.96.0` 和 Bambu Studio CLI `02.09.02.62`。同一生产浏览器保存并逐项点回 11 份附件，随后发布已确认的 C1。C2 仍为当前候选。C1 发布绑定 `f67acb92fe8d0da0ce3aa35ffe2e767e9ee3a88f` 和 `2.0.0`，下载与 C1 原切片文件逐字节一致。旧备份中的 Git、已发布记录和队列原样读回。新副本上的历史回放重用了冻结几何，浏览器未发起 CAD 重算。 [结构化证据](evidence/annotation-release-workbench.json) · [发布 C1](evidence/annotation-release-c1.png) · [恢复后原视图](evidence/annotation-release-replay.png)

发行构建、Rust fmt、Clippy、HTTP 契约以及旧版本迁移测试通过。数据库保留 schema 8。

原 5173 在停机备份恢复通过后，使用运行提交 `4abb276` 原地更新。通过 Chromium 打开原样件，校验原 GLB，核对四种标注工具和正式发布历史入口。原数据库文件、两条队列和 57 份切片 BLOB 保持原值。含旧 Git 提交和旧正式发布的数据保全由上述独立 #56 样件目录验证。 [试用库恢复](evidence/annotation-release-trial-restore.json) · [原入口只读核对](evidence/annotation-release-trial-live.json)
