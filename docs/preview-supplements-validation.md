# 候选补充材料验收

#46 从 [#41 的固定提交](https://github.com/hxsf/AI-printed-3D-marker/commit/d21dba59056fcb2ded60ffabb8d4d7ec2174c839) 验收 [#43](https://github.com/hxsf/AI-printed-3D-marker/issues/43)。使用 Chromium、公开风扇座 A/B、现有确定性 CAD Agent 和本机 Bambu Studio 02.09.02.62 CLI。

| 检查 | 实测结果 |
| --- | --- |
| 模型先到 | 在对话打开公开 B 的 WebGL 模型，再提交两条文字、一幅模型视窗 PNG 和一个定向剖面。各项依次进入同一候选卡片，无需刷新。普通文字按纯文本展示。 |
| 精确剖面 | 从 B 的归档 BREP 求 `Y = 18 mm`，原点 `(0, 18, 0) mm`，法向 `(0, -1, 0)`。中央标签使用已归档的剖面，核对候选 API UUID、CAD 身份、剖面摘要和坐标方向。回放期间没有浏览器 CAD 重算请求。 |
| 历史回放 | 生成独立的 2.40 mm 参数候选后，旧 B 的四项材料保留在 B，初版 A 和新候选均无这些材料。新浏览器上下文从版本历史打开 B 的剖面，刷新后同一标签继续回放。 |
| 隔离与重试 | 浏览器同源 API 拒绝错修订、旧执行、跨会话、错候选、缺候选及错资产路径。拒绝 SVG、URL、路径、零法向和超限请求。重复 UUID 与相同载荷返回原事件，不同载荷返回冲突。Rust 契约另跑了运行中执行上的并发重复提交和 API 进程重启回放。 |
| 冻结产物 | 先完成 B 的真实 H2C 双盘切片、逐盘回放、显式确认和本机入队。追加材料及生成新版后，旧 B 的 manifest、GLB、STL、BREP、切片结果、队列记录及 19 个归档文件与原摘要一致。 |
| 旧预览数据 | 在现有 5173 数据副本演练 schema 5 → 6，逐表比较 13 张旧表及 BLOB。随后在原数据目录升级，页面和数据入口保留。通过 5173 的生产构建打开同一个公开 B、回放剖面并刷新，再次逐行核对原数据，仅多出四条演示材料和对应事件。 |

本表记录 #46 的本机 HTTP 固定样件测试。其他 UE 沿用 #41 的验收。生产合流的独立容器和迁移测试见下节。

[Chromium 断言与归档摘要](../web/evidence/preview-supplements/report.json) · [旧版历史回放](../web/evidence/preview-supplements/history-replay.png) · [现有 5173 入口](../web/evidence/preview-supplements/5173.png)

## 复跑

在仓库根目录构建 Rust 二进制，使用 [切片工具设置](web-mvp-integration-validation.md#复跑) 和本机已构建的标准 Agent 镜像。隔离 API 数据，保留正在试用的数据目录。前端开发入口的操作与 5173 生产构建相同。

```sh
cargo build --locked --bins
target/debug/marker-api --data-dir ./data/supplements-test --bind 127.0.0.1:5318 \\
  --cad-python .venv/bin/python \\
  --agent-image marker-agent:web-mvp \\
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES"
```

另开终端运行：

```sh
MARKER_API_URL=http://127.0.0.1:5318 npm --prefix web run dev -- --port 5174 --strictPort
python3 web/scripts/check-preview-supplements.py --output /tmp/marker-supplements-evidence
```

可用 `--bin-dir` 与 `--chromium` 指定二进制。默认契约回归用 `cargo test --locked`。


## 生产合流中的受管 Agent 验收

在 [#44 的固定提交](https://github.com/hxsf/AI-printed-3D-marker/commit/a3ff3850d6e81a5da4cc205a3990d937e3c927ca) 上合入 #46 的材料能力及 Rust 1.96 lint 修正。测试先用 #44 的 schema 5 API 对公开 B 完成真实 H2C 双盘、确认和本机入队。停机复制数据目录后，用 `deploy/workbench run` 启动合流构建。升级逐一对比原表和 BLOB，保留原备份的数据库摘要。

生产 Rust API 启动独立 rootless 容器，标准 Rust `cad-agent` 真实构造并归档 2.40 mm 候选。验收镜像中的固定探针取得这次发布回执，用同一尝试、输入修订和 API 预览 UUID 通过 `/run/marker-agent.sock` 写说明、示意图和精确剖面。探针在 Chromium 打开真实 GLB 后才发材料，剖切由 API 从归档 BREP 计算。探针仅用于验收，默认部署使用标准发行镜像。

| 容器内 Unix socket 操作 | 预期 HTTP 结果 |
| --- | --- |
| 同一执行向本次候选写文字、图片、剖面 | 各 `201` |
| 同提交 UUID 的同载荷重发／更改载荷 | `200` 和同一事件／`409 supplement_conflict` |
| 越权使用另一会话的尝试路径／以本次路径引用其预览 | `403 agent_scope`／`422 invalid_reference` |
| 当前输入修订推进后，旧执行仍从原 socket 提交 | `409 stale_attempt` |

Chromium 用同源生产入口打开剖面，核对 BREP 结果、坐标与法向，刷新后回放同一资产。重启服务后从版本历史再次打开。原 B 的 CAD、切片确认、队列及 19 个归档文件保持原样。

现有 5173 的数据库已是 schema 6。先用其副本演练生产入口，再停机备份并在原目录启动合流构建。生产入口刷新回放原 B 的演示材料，备份中的 14 张表和会话清单保持一致。范围限公开样件，无模型供应商、凭据、设备连接或用户主机部署实测。

[容器写入、迁移及摘要](evidence/production-managed-supplements.json) · [生产 Chromium 回放](evidence/production-managed-supplements.png)

### 复跑生产验收

在 #44 固定提交的独立检出编译 `marker-api`、`fake-agent`。在合流检出依照 [单机部署](single-host-deployment.md) 构建，配置 `MARKER_CAD_PYTHON`、`BAMBU_STUDIO`、`BAMBU_PROFILES` 并安装 Playwright。下面的镜像只用于隔离测试，`marker-agent:local` 为单机部署生成的标准 Agent 镜像。

```sh
docker --host unix:///var/run/docker.sock build \
  -f tests/Dockerfile.preview-supplement-probe \
  --build-arg BASE_IMAGE=marker-agent:local -t marker-agent:supplement-probe .

MARKER_AGENT_IMAGE=marker-agent:supplement-probe \
MARKER_DOCKER_SOCKET=/var/run/docker.sock \
  python3 tests/production_preview_supplements.py \
  --baseline-api /path/to/pr44/target/release/marker-api \
  --output /tmp/marker-production-supplements
```

Docker 仅能挂载工作区时，加 `--scratch-parent` 指向一个较短的共享路径。旧库、新库和测试容器均由测试隔离管理。实际部署的停机备份和恢复沿用单机指南。
