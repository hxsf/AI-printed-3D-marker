# 统一 5173 多工件生产切换

[合流 #62](https://github.com/hxsf/AI-printed-3D-marker/pull/62) 固定头为 `2e570069c86cc302fbc23635b7f28747d3c1826b`，应用代码来自 `e7ddd737be54958ca739e2577fedbee3562cb03b`。发行入口沿用 `deploy/workbench`。SQLite 仍为 schema 8，模型源裸库由 API 单独保存。切换范围是现有云端单机的 5173。

## 生产复跑

沿用[原生产构建和隔离回归命令](production-multipart-placement-validation.md#完整生产-docker-与-5173-切换)。将 CAD Python、Bambu CLI 与同版本预设目录配置为已安装组件，使用临时 loopback 端口和 rootless Docker 可挂载的独立目录。`--baseline-api` 指向先前经过独立编译的 #58 `marker-api`，目录中同时需要配套 `fake-agent`。

- `multipart_review_browser.py --base-height 4` 从真实浏览器操作异高公开样件，在两个 Viewer 中核对独立显隐、选中、高亮和历史回放。切片必须仍使用被冻结的两件完整模型与原审批摘要，复查 H2C 正放盘和翻转盘的输入顶点、G-code 及重启后的归档。
- `annotation_release_workbench.py --baseline-api ...` 使用 #58 构造已发布、已入队的 schema 8 原档，在 #62 启动前后逐项对照旧 SQLite 与独立 Git。浏览器参数草稿必须启动两个受管 Agent，记录 Docker 镜像、尝试专用工作区和受限 socket。C2 成为当前候选后，重新打开 C1 的 11 个附件并发布先前明确确认的 3MF，下载必须与同一切片归档字节一致。停机复制再重启并复核。
- `bambu_multipart_placement.py` 使用同一公开异高样件和实际 H2C CLI 单独核对两个盘的摆放、实际首层足迹和八项拒绝用例。

## 切换顺序

先跑完隔离回归，再确认原服务没有正在运行的 CAD 尝试和切片作业。正常关停原服务并复制整个数据目录。记录原 SQLite inode，核对停机副本的数据库、会话清单与独立 Git 文件。在同一个维护窗口，用候选发行入口在临时地址打开停机副本的再复制件。用 `annotation_release_workbench.py --trial-backup` 逐项核对原队列及可下载归档。确认原目录仍与刚验收的备份匹配，再以同一原目录启动候选。恢复演练或新服务启动失败时，回到原二进制、Web 路径和 Agent 镜像，仍使用原数据目录。

正式切换后，浏览器在 5173 打开原公开会话，并验证原 GLB 的摘要及候选构建的零件树入口。通过同源 HTTP 对照旧队列和每个归档文件。线上检查只读原模型、历史和队列。发布、切片和入队动作在隔离样件上实测。

## 隔离验证结果

- `deploy/workbench build` 完成发行 Rust、Web 资产与 `Dockerfile.agent` 的 `release` 镜像。镜像为 `marker-agent:multipart-2e57006`，ID `sha256:776ca632d428b1cddaafb77b96efc2f7960421162be8730cdc5ba14a0099a6dc`。启动时探针验证了挂载身份。C1、C2 两个 CAD 容器均使用该镜像、无网络、只读根文件系统及仅本次可写的工作区。API 的尝试 socket 只读挂载，容器没有 Docker socket。[受管容器与源码发布证据](evidence/production-multipart-rollout/managed-source-release.json)
- Chromium 156 和 Bambu Studio 02.09.02.62 验证异高样件。两个 Viewer 各自维护显隐，两盘输入都含完整冻结 STL 的两件几何。实际双盘通过摆放校验、逐盘回放、确认及隔离队列重启核验。直接 CLI 的八项负例均拒绝。[双盘浏览器记录](evidence/production-multipart-rollout/multipart-browser.json) · [分屏截图](evidence/production-multipart-rollout/multipart-viewers.png) · [CLI 实测](evidence/production-multipart-rollout/h2c-placement.json)
- #58 生成的旧 schema 8 数据在 #62 启动时保持全表内容和 Git 文件一致，19 项旧队列归档逐个核验。浏览器从 C2 回放 C1 的 11 项附件，实际下载了原先确认、绑定 C1 的 `2.0.0` 3MF。停机副本中的旧队列、旧发布及 C1、C2 独立 Git 提交均可读，回放未触发 CAD 重算。[发布 C1 截图](evidence/production-multipart-rollout/c1-release.png) · [停机副本回放截图](evidence/production-multipart-rollout/restored-review.png)
- Rust 1.96 Clippy、18 项 HTTP 契约及历史 SQLite 迁移测试通过。上述 CAD、切片及发布均使用公开合成样件。

## 原 5173 实测

2026-12-09 09:19:30 UTC 开始停机窗口，先备份并在隔离副本用完整生产入口演练。恢复报告确认 schema 8、原 SQLite 行、2 个队列条目和 57 项切片归档仍一致。这个试用快照原本没有正式发布或模型源提交，带独立 Git 和正式发布的旧库恢复由前述 #58 隔离样件验证。随后启动 `2e57006` 在同一数据目录提供 5173，用原 SQLite inode。09:20:26 UTC 完成浏览器读侧复核。浏览器校验原 GLB 并加载零件树，静态入口与本次发布构建逐字节相同。[恢复和切换记录](evidence/production-multipart-rollout/trial-restore-and-cutover.json) · [5173 读侧复核](evidence/production-multipart-rollout/trial-live-summary.json)

活跃进程仍使用原 5173 预览入口，#63／#67 没有进入此发布。为给 VFS 的临时复制留空间，上一轮独立验收镜像的差量已在云端本地归档，并在移出 Docker 前验证可从旧生产基础层恢复出同一镜像 ID。原生产镜像仍保留。当前验收覆盖这台 Linux 云端的生产启动和 5173 同源浏览器路径，用户机器与登录后远程网关未复测。
