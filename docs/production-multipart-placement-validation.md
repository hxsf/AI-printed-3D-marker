# 统一工作台多工件审查与切片验收

[合流候选 #62](https://github.com/hxsf/AI-printed-3D-marker/pull/62) 的代码合流提交为 `e7ddd737be54958ca739e2577fedbee3562cb03b`。第一父提交为 [#58 的 `4b109c3`](https://github.com/hxsf/AI-printed-3D-marker/commit/4b109c3c803c0798347430c14e7ab31ece373c97)，合入 [#61 的 `33ab16f`](https://github.com/hxsf/AI-printed-3D-marker/commit/33ab16f7433b27971e640d83ba70dfd49838e806)，包含 #57 零件树。SQLite 沿用 schema 8；模型源 Git 仍位于独立的 `model-sources` 裸库。合流没有增加 DDL 或第二条数据迁移。

[零件树与已确认的 UI/UE](multipart-review-validation.md)和[异高翻转盘校验](bambu-multipart-placement-validation.md)继续适用。使用同一原异高公开样件，原 STL SHA-256 为 `554d9a3fb2c0f01e4c6057535c8edec211db3c47c78b862c834152e60aca92e7`。模型在两个 Viewer 中独立显隐，审批与切片仍取完整冻结 STL。异高翻转盘分别核验实际模型摆放和首层足迹；禁止将工作台显示状态用于生成切片输入。

## 隔离工作台复跑

在同会话的云盘已经接近满盘时，可用临时同源入口提供原 Web 构建，并把 `/v1` 请求转给从候选编译的 Rust API。标注、源 Git、切片、发布、下载和重启回放仍走原入口与真实后端。风扇座 C1、C2 用宿主机 `cad-agent` 通过本机 HTTP 执行公开 CAD 编辑。这个模式需要独立数据目录和原 CAD Python、Bambu CLI、Git 及 Chromium 工具链。

```sh
git worktree add --detach /tmp/marker-pr58 4b109c3c803c0798347430c14e7ab31ece373c97
cargo build --manifest-path /tmp/marker-pr58/Cargo.toml --locked --release --bins --target-dir /tmp/marker-pr58/target
cargo build --locked --release --bins --target-dir target
npm --prefix web run build
python3 tests/multipart_source_release_workbench.py \
  --baseline-api /tmp/marker-pr58/target/release/marker-api \
  --bin-dir target/release --web-dir web/dist --output /tmp/marker-unified-review
```

测试先验收异高样件的两个 Viewer、完整双盘输入与重启后的队列归档，再以 #58 单独生成一份 schema 8 数据，核对候选启动前后的 SQLite 行、独立 Git 文件和原 3MF。浏览器在 C1 保存 11 个模型/剖面附件。宿主 Agent 构建 C2 后，浏览器回放 C1，并发布 C1 原确认的 3MF。停机复制 SQLite 与 Git，再从副本重启复核。

## 实测结果

- Chromium 156 在异高样件中同时打开两个 Viewer，验证名称选择、高亮、显隐与独看。关闭圆柱显示后，实际 Bambu Studio 02.09.02.62 仍从同版 STL 生成 H2C 两盘。两盘输入逐顶点对照均含长方体和圆柱，逐盘回放、确认、入队及重启后摘要复核通过。异高翻转仍通过原生摆放校验，真实 CLI 的八项负例保持拒绝。 [浏览器报告](../web/evidence/production-multipart-placement/multipart-browser.json) · [分屏](../web/evidence/production-multipart-placement/multipart-viewers.png) · [CLI 正反例](../web/evidence/production-multipart-placement/h2c-direct.json)
- 用独立编译的 #58 制备原发布和队列，候选从停止后的 schema 8 与独立 Git 副本启动。源文件逐项和既存 Git 及归档对照。C2 成为当前候选后，C1 的 11 个标注可回放，`2.0.0` 仍绑定 C1 的源提交和原确认 3MF。下载逐字节相同；再次从停机副本启动，旧发布、旧队列和源提交保持一致，历史回放没有请求 CAD 重算。 [联合回归](../web/evidence/production-multipart-placement/source-release-browser.json) · [旧版发布](../web/evidence/production-multipart-placement/c1-release.png) · [恢复后原视图](../web/evidence/production-multipart-placement/restored-review.png)

## 完整生产 Docker 与 5173 切换

在具备空间的统一生产候选环境按[单机启动与恢复](single-host-deployment.md)配置原工具链。使用可被 rootless Docker 挂载的独立目录，核对完整 Agent 镜像探针、工作区与 socket 权限和容器 CAD，再跑原生产入口的两条测试：

```sh
./deploy/workbench build
python3 tests/multipart_review_browser.py --base-height 4 \
  --scratch-parent /absolute/path/visible/to/docker --output /tmp/marker-multipart-production
python3 tests/annotation_release_workbench.py \
  --baseline-api /absolute/path/to/pr58/target/release/marker-api \
  --scratch-parent /absolute/path/visible/to/docker --output /tmp/marker-source-release-production
```

原 #62 记录使用临时同源入口。完整生产入口与原 5173 的停机备份、恢复演练和切换记录见[统一 5173 切换验收](production-multipart-rollout.md)。
