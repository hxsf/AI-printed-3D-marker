# MVP · 工作台到本机队列

关联 [Issue #26](https://github.com/hxsf/AI-printed-3D-marker/issues/26)。从 #25 的 `49107e4` 合并 #24 的 `8f9f95d`。候选包含同一套 Rust API、受管 CAD Agent 和现有 Web 工作台。切片、确认和入队沿用 HTTP 契约。界面保持 #24 的实现。

## 在专用云复现

准备 Rust 1.96、Node.js、Python 3.12、Playwright、Chromium、CadQuery、rootless Docker 和 Bambu Studio 及同发行版的 BBL 配置。运行工作台的 Python 环境须同时能导入 Playwright 和项目的 CAD 依赖。配置 `BAMBU_STUDIO` 和 `BAMBU_PROFILES`，解包 CLI 所需的动态库路径由本机环境提供。

从候选仓库根目录构建合流 API、既有工作台及实际 CAD Agent 镜像。若专用云的依赖代理要求 CA，可沿用受管 Agent 的构建说明。 [受管 Agent 复现](managed-agent-validation.md)

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r cad_samples/requirements.txt playwright
cargo build --locked --bins
npm ci --prefix web
npm run --prefix web build
docker --host unix:///var/run/docker.sock build -f Dockerfile.agent --target release \
  --build-arg AGENT_BINARY=target/debug/cad-agent -t marker-agent:mvp26 .
```

开发启动使用一个数据目录和一个 Rust API。向该 API 导入公开样件，再启动现有 Vite 代理，浏览器打开本机 5173。在 Web 上保存孔壁标注并发送消息，先构建 2.1 mm，在实际构建事件出现后纠偏为 2.4 mm。打开胜出候选和孔位剖面。后半段 HTTP 请求从该候选的 UUID 和清单 SHA-256 发起。 [孔深工作台复现](m2-workbench-validation.md) · [模型审批、切片与队列契约](api-contract.md)

```sh
target/debug/marker-api --data-dir ./data/mvp --bind 127.0.0.1:3011 \
  --agent-image marker-agent:mvp26 --cad-python .venv/bin/python \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES"
```

```sh
python3 web/scripts/seed-review.py --api http://127.0.0.1:3011
MARKER_API_URL=http://127.0.0.1:3011 npm run --prefix web dev
```

自动验收使用独立端口及数据目录。它在合流 API 上从真实 Chromium 点击开始，另启动 #24 和 #25 的原版程序生成两套旧库后原地升级。把两端构建放在独立目录，避免替换当前候选的可执行文件。两个基线工作树可以放在空的临时目录。下列命令假定已获取两个固定提交。

```sh
baseline_dir=$(mktemp -d)
git worktree add --detach "$baseline_dir/web24" 8f9f95d
git worktree add --detach "$baseline_dir/queue25" 49107e4
cargo build --locked --bins --manifest-path "$baseline_dir/web24/Cargo.toml" \
  --target-dir "$baseline_dir/web-build"
cargo build --locked --bins --manifest-path "$baseline_dir/queue25/Cargo.toml" \
  --target-dir "$baseline_dir/queue-build"

.venv/bin/python tests/mvp_workbench_queue.py \
  --bin-dir target/debug \
  --web-baseline-bin-dir "$baseline_dir/web-build/debug" \
  --queue-baseline-bin-dir "$baseline_dir/queue-build/debug" \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES" \
  --agent-image marker-agent:mvp26 --output /tmp/marker-mvp-26-evidence
```

验收脚本把公开 A/B 快照提交到本机 API，并用 `?session=<id>` 打开工作台。截图、API 日志和 JSON 由 `--output` 指定目录保存。所有测试数据库在独立临时目录，损坏场景只改隔离副本。也可用 `--phase candidate`、`--phase web-upgrade` 或 `--phase queue-upgrade` 分开复跑。

## 同一版的来源与输出

真实浏览器从公开 B 样件选中 `fan-seat/face-0011` 孔壁，保存并发送标注。2.1 mm 尝试进入真实 CAD 构建后被接替，其迟到快照返回 409。2.4 mm 尝试保留同一会话、消息、附件、CAD 原生引用及 B 基准。用这份候选的 BREP 实时求交，孔壁在 `X=21.5 mm, Y=18 mm` 的直线从 `Z=3.6 mm` 到 `6.0 mm`。

HTTP 为上述候选审批归档 manifest 和 STL。用 Bambu Studio 02.09.02.62 的 H2C 0.4 mm、Bambu PETG Basic、0.20 mm Standard 实切两盘。测试把输入 3MF 的两份网格逐三角形与该候选的 STL 比较，并核对实际摆放、有效配置、独立及包内 G-code。确认引用该次切片凭证和按盘排序的 G-code SHA-256，入队冻结同一审批和确认。重复提交返回原队列 ID。

随后从同一历史附件构建 2.7 mm 新候选。它成为最新预览后，2.4 mm 的队列项及资产不变。重启后，工作台可重新打开原 B 孔壁，队列可逐字节下载归档。截断隔离副本中的第二盘，队列显示 `blocked`、`printable:false`，下载 3MF 和入队重试均返回 409。 [实际 ID、摘要和响应证据](evidence/mvp-workbench-queue.json)

## 实跑旧库升级

两个旧库均由固定提交编译出的原版二进制运行生成。合流 API 从同一数据目录启动，更新 `user_version` 后检查外键和实际 HTTP 读取。两线共享早期快照结构，队列线与消息线的后续表互不冲突，schema 5 只补齐缺失表、索引及触发器。

| 来源 | 升级前的真实数据 | 升级后核对 |
| --- | --- | --- |
| #24 `8f9f95d` · schema 3 → 5 | 浏览器孔壁标注和消息、实际纠偏和检查点。另用原 CAD 查询冻结真实边环和剖面轮廓附件。 | 历史消息及三类附件、会话、事件、原生 CAD 引用、两次尝试和检查点、候选资产原字节一致。原提交重试返回原回执。新浏览器可点击原消息回到 B 的同一孔壁。 |
| #25 `49107e4` · schema 4 → 5 | 通过原版 API 执行真实 B 两盘切片、模型审批、切片确认、入队和取消。 | 原审批、切片、确认和队列 ID 保留，首次取消时间相同，各归档文件逐字节一致。相同确认再入队返回原取消项。新消息入口初始为空。 |

默认 Rust 契约还覆盖冻结 schema 1 的旧 STL/标注升级，继续保持 `legacy_unverified`。实跑旧库在无活动 CAD 或切片作业时升级。另在试用合流上补测了独立部署 #22 的 schema 3 切片库。 [独立切片库补测](mvp-trial-diff.md#22-独立切片库补测)

带活动容器或执行中切片的在线升级、其他机型配置、几何变化 Diff、切片与队列的 Web 交互、付费模型和实体打印均超出本次验收。
