# M2 工作台浏览器验收

[Issue #21](https://github.com/hxsf/AI-printed-3D-marker/issues/21) 基于 #20 的 `cbf8ac4`，合并 #18 的 `d9ee0b5` 及其 #15 的真实 CAD 编辑。页面沿用已确认的[工作台交接](https://github.com/hxsf/AI-printed-3D-marker/blob/cbf8ac4712097bf7872f6fc31afd86fb6e78bc07/docs/web-review-handoff.md)和[对话附件规格](chat-and-annotation.md)。这次把孔深输入、任务状态和一键打开孔位剖面放在对应的对话回合里，复用停靠、主题、标签和查看器。

## 复现

在仓库根目录准备 [rootless 镜像](managed-agent-validation.md#构建与启动)和 [CAD Python 环境](cad-review-geometry.md#通过-rust-api-验收)。以下命令使用独立数据库和端口。

```sh
cargo build --locked --bins
docker build -f Dockerfile.agent --target release \
  --build-arg AGENT_BINARY=target/debug/cad-agent -t marker-agent:local .
target/debug/marker-api --data-dir ./data/m2-web --bind 127.0.0.1:3011 \
  --cad-python .venv/bin/python --agent-image marker-agent:local
```

在另一终端装载公开样件，并从 5173 打开工作台。

```sh
python3 web/scripts/seed-review.py --api http://127.0.0.1:3011
npm ci --prefix web
MARKER_API_URL=http://127.0.0.1:3011 npm run --prefix web dev
```

在对话中打开「修订版 · 平底沉孔」。从默认斜视角选择 (18, 18) mm 沉孔的圆柱内壁，保存一条文字标注并随消息发送。展开消息下的「样件演示 · 修改孔深」，输入 2.1 mm 构建。在「正在构建」时改成 2.4 mm 并提交纠偏。打开归档候选和「打开孔位精确剖面」，查看蓝色孔壁边及「实测孔深 2.40 mm」。点历史附件回到原 B 版。

```sh
python3 web/scripts/check-m2-workbench.py --output /tmp/marker-m2-web
```

脚本需要 Python Playwright 和 Chromium。它从真实页面点击 CAD 面完成标注，再经过按钮提交、纠偏、打开候选和剖面。使用发行目标镜像，构建过程由真实 CAD 子进程运行。快速机器上的构建窗口可能更短，纠偏须在当前尝试归档前提交。

## 结果

- Chromium 在专用云 5173 拾取 `fan-seat/face-0011`。保存消息附件后启动 2.1 mm 编辑，等待 API 的 `cad_build` 事件显示「正在构建」，经浏览器提交 2.4 mm 修订。旧尝试状态为 `superseded`，没有归档事件。新尝试重新保存计划并成为当前候选。把真实候选包以旧修订重新提交，API 返回 `409 stale_attempt`。
- 候选直接加载归档 GLB。对候选 BREP 实时求交 `Y = 18 mm`，孔壁直线在 `X = 21.5 mm` 上从 `Z = 3.6 mm` 到 `Z = 6.0 mm`，内核返回的长度为 `2.4 mm`。工作台显示该尺寸并标亮同一截线。刷新及全新浏览器上下文均能重新打开当前候选，点击历史消息的附件会回到原 B 版并重选孔壁。
- 受管 Agent 回归单独验证容器清理、跨会话隔离与检查点自动接替。现有 CAD 查询和宿主 Agent HTTP 验收继续通过。

[机器记录](../web/evidence/m2-workbench-browser.json) · [构建途中](../web/evidence/m2-cad-building.png) · [胜出候选与精确剖面](../web/evidence/m2-winning-section.png) · [原版标注回放](../web/evidence/m2-original-annotation.png)

只接公开 B 样件的确定性 CAD 操作。此次验收范围之外包括 LLM、切片、实体打印、私有文件、容器资源配额和 API 进程重启后的自动续跑。受管隔离覆盖可信单机的会话目录和进程。接口和图见 [API 契约](api-contract.md#工作台样件孔深命令)、[架构](architecture.md#样件命令在工作台中的位置)及[状态机](state-machines.md#工作台样件命令与纠偏)。
