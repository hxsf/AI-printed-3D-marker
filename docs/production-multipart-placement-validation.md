# 统一工作台多工件审查与切片验收

> 历史记录。以下结果限于当时的版本和环境。当前入口见[工作台部署](single-host-deployment.md)及[API 契约](api-contract.md)。

[合流候选 #62](https://github.com/hxsf/AI-printed-3D-marker/pull/62) 的代码合流提交为 `e7ddd737be54958ca739e2577fedbee3562cb03b`。第一父提交为 [#58 的 `4b109c3`](https://github.com/hxsf/AI-printed-3D-marker/commit/4b109c3c803c0798347430c14e7ab31ece373c97)，合入 [#61 的 `33ab16f`](https://github.com/hxsf/AI-printed-3D-marker/commit/33ab16f7433b27971e640d83ba70dfd49838e806)，包含 #57 零件树。SQLite 沿用 schema 8；模型源 Git 仍位于独立的 `model-sources` 裸库。合流没有增加 DDL 或第二条数据迁移。

[零件树与已确认的 UI/UE](multipart-review-validation.md)和[异高翻转盘校验](bambu-multipart-placement-validation.md)继续适用。使用同一原异高公开样件，原 STL SHA-256 为 `554d9a3fb2c0f01e4c6057535c8edec211db3c47c78b862c834152e60aca92e7`。模型在两个 Viewer 中独立显隐，审批与切片仍取完整冻结 STL。异高翻转盘分别核验实际模型摆放和首层足迹；禁止将工作台显示状态用于生成切片输入。

## 实测结果

- Chromium 156 在异高样件中同时打开两个 Viewer，验证名称选择、高亮、显隐与独看。关闭圆柱显示后，实际 Bambu Studio 02.09.02.62 仍从同版 STL 生成 H2C 两盘。两盘输入逐顶点对照均含长方体和圆柱，逐盘回放、确认、入队及重启后摘要复核通过。异高翻转仍通过原生摆放校验，真实 CLI 的八项负例保持拒绝。 [浏览器报告](../web/evidence/production-multipart-placement/multipart-browser.json) · [分屏](../web/evidence/production-multipart-placement/multipart-viewers.png) · [CLI 正反例](../web/evidence/production-multipart-placement/h2c-direct.json)
- 用独立编译的 #58 制备原发布和队列，候选从停止后的 schema 8 与独立 Git 副本启动。源文件逐项和既存 Git 及归档对照。C2 成为当前候选后，C1 的 11 个标注可回放，`2.0.0` 仍绑定 C1 的源提交和原确认 3MF。下载逐字节相同；再次从停机副本启动，旧发布、旧队列和源提交保持一致，历史回放没有请求 CAD 重算。 [联合回归](../web/evidence/production-multipart-placement/source-release-browser.json) · [旧版发布](../web/evidence/production-multipart-placement/c1-release.png) · [恢复后原视图](../web/evidence/production-multipart-placement/restored-review.png)

原 #62 记录使用临时同源入口。完整生产入口与原 5173 的停机备份、恢复演练和切换记录见[统一 5173 切换验收](production-multipart-rollout.md)。
