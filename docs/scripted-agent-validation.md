# Rust Agent 对话与工具回放验收

[Issue #60](https://github.com/hxsf/AI-printed-3D-marker/issues/60) 使用公开合成风扇座 B 版来验证独立 Rust Agent 的多步执行。工作台标记「本地脚本回放 · 未接入真实 LLM」。本轮用脚本选择动作，冻结清单读取、CAD 面引用解析、候选构建及补充剖面使用实际归档和 CAD 内核。用户可以边运行边追加评审文字，也可以提交明确的孔深纠偏。脚本不解释自由文字。

## 复跑

先按[单机启动指南](single-host-deployment.md)配置 Rust、Node、rootless Docker、宿主机 CAD Python 及已安装的 Bambu Studio CLI 和对应预设。验收还需要 Python Playwright 和 Chromium。运行以下命令。验收实例使用空数据目录、临时 loopback 端口以及独立镜像标签。`acceptance` 镜像在真实 STEP 导出完成时暂停，测试用文件释放其余计算，以便观察实际产生候选前的对话和控制替换时间。

```bash
cargo build --locked --release --bins
npm ci --prefix web
npm run --prefix web build
export MARKER_AGENT_IMAGE=marker-agent:scripted-replay-acceptance
docker --host "unix://${MARKER_DOCKER_SOCKET:?Set MARKER_DOCKER_SOCKET}" \
  build -f Dockerfile.agent --target acceptance -t "$MARKER_AGENT_IMAGE" .
python3 tests/scripted_replay_workbench.py --scratch-parent "$PWD" --output "$PWD/replay-evidence"
```

将 `MARKER_DOCKER_SOCKET` 设为实际本机路径，例如 `/var/run/docker.sock`。使用其他 Chromium 时传 `--chromium /path/to/chromium`。`replay-evidence` 包含浏览器截图、事件时序、命中的写入围栏及归档摘要。发布启动默认关闭回放。验收脚本自己启用 `MARKER_SCRIPTED_REPLAY=1`，正常工作台仍走固定的 CAD 样件流程。

## 检查项

1. 在工作台选择 B 版原沉孔壁，添加文字标注并发出消息。在同一条消息展开样件操作后请求 2.10 mm 孔深。看见 Agent 首句回复、冻结清单读取和原生孔壁解析的进展时，候选尚未归档。对照 API 检查点中的 manifest 摘要和原生引用。构建中追加一条普通评审消息，并检查它入库后活动尝试与修订保持原值。
2. 在 CAD 子进程已导出 STEP 时停止整个 Agent 容器。受管监督器分配新尝试、修订及目录，复制已保存的孔壁解析步骤。替换进程显示恢复提示并从该步骤继续，跳过已完成的独立清单检查和标注解析步骤，构建仍下载并核对基准。释放替换进程的构建后，在浏览器打开新候选及绑定的 `Y = 18 mm` 精确剖面。
3. 在第二次构建 2.30 mm 期间从工作台纠偏到 2.60 mm。新尝试使用空检查点。向旧尝试重送有效格式的回复、公开样件快照并验证 `409 stale_attempt`。打开新 2.60 mm 候选及其补充剖面，核对实际壁长、模型字节与补充文件的 SHA-256。刷新后检查仍保有 2.10 mm 历史候选，发布与待打印队列为空。

这里记录 #63 的归档前中断路径。归档后至补充材料落盘前的恢复见后续的[接收回执与中断验收](agent-receipt-recovery-validation.md)。部署不接云模型，验收不使用打印机或真实用户模型。

## Linux 云端实测

Chromium 156.0.8078.79 通过 loopback 的发行版 Web 完成上述场景。浏览器测得从提交到出现首句 Agent 回复约 28.3 秒，含 rootless 容器冷启动。清单和原生孔壁两条进展在候选出现前已记录并显示。替换容器产出 2.10 mm，纠偏后新容器产出 2.60 mm。两份归档均有真实 Git 源提交，浏览器通过模型 GLB 和剖面 JSON 的 SHA-256 校验。剖面的原生 CAD 直线边分别测得 2.10 mm 与 2.60 mm。过期回复和快照上传均返回 `409 stale_attempt`。[生成前的对话截图](evidence/scripted-agent-replay/before-candidate.png) · [事件与归档摘要](evidence/scripted-agent-replay/scripted-replay.json)

实测镜像复用了 #58 的 CadQuery 运行时，替换成当前发行构建的 Rust Agent 并加入仓库已有的 STEP 暂停钩子。相同分支通过 Rust 1.96 Clippy、全部 Rust 测试（含 18 项 HTTP 契约检查）和 Web 发行构建。关闭回放的既有 M2 Agent 回归也通过，覆盖真实 CAD 布尔差异、从已有计划恢复和晚到真实文件拒绝。验收在独立数据目录运行，共享 5173 继续服务其原版本。未测用户机器上的冷启动时延。

浏览器截图保留历史 2.10 mm 模型在左窗，右窗显示当前 2.60 mm 候选的归档精确剖面。[纠偏候选及同版剖面](evidence/scripted-agent-replay/corrected-candidate-section.png)
