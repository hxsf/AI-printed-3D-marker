# 工作台接收回执与候选剖面中断验收

[Issue #64](https://github.com/hxsf/AI-printed-3D-marker/issues/64) 接续 [#63](https://github.com/hxsf/AI-printed-3D-marker/pull/63)。浏览器在同一尝试卡区分 API 接收、Agent 首句、CAD 构建和精确剖面补充。执行使用公开合成风扇座和本地脚本回放，实际预览及精确剖面由 CAD 内核生成。[工作台 UI／UE 规格](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md) · [对话交互](chat-and-annotation.md)

## 复跑

按[脚本化 Agent 验收](scripted-agent-validation.md#复跑)构建发行 API、Web 和 `acceptance` Agent 镜像，保留其 `MARKER_AGENT_IMAGE`、`MARKER_CAD_PYTHON` 和 `MARKER_DOCKER_SOCKET`。脚本会用空数据目录和临时 loopback 端口启动生产 Web/API，导入公开样件，并仅在这一实例开启回放。

```bash
python3 tests/agent_receipt_recovery.py --scratch-parent "$PWD" --output "$PWD/receipt-recovery-evidence"
```

1. 在 Chromium 从 B 版原沉孔壁发送评审，再提交样件命令。先验证一个被真实 API 拒绝的无效目标没有接收行，再延迟会话和事件轮询，只按真实 `201` 回执显示「已接收 · 启动中」。刷新应从相同的事件 ID 重现该行。分别记录点击到接收行、POST 到接收行以及点击到 Agent 首句的耗时。运行中仍可附加新的评审文字。
2. 真实 STEP 导出后解除构建暂停，在工作台打开已归档预览并核对 GLB 摘要。验收专用 CAD Python 包装器只卡住本轮第一条固定的剖面请求，给出预览已可打开而剖面尚未落盘的窗口。此时 `SIGKILL` 正在等待该剖面的容器，等 API 接替后释放旧请求。检查接替的 `archived` 检查点仍指向原预览，剖面 JSON 通过浏览器摘要校验，原预览字节和创建归属未变。把相同材料重新提交给当前接替尝试，应返回同一事件。
3. 将 2.30 mm 候选停在补充阶段，连续提交 2.40 mm 和 2.60 mm。读侧仍保留旧修订时，对话按实际 `201` 接收回执定位当前尝试。已被纠偏的执行对回复、快照及剖面的晚到写入均应返回 `409 stale_attempt`，它此前成功归档的模型继续可读。最新候选的精确剖面仍绑定自身 UUID。

恢复依赖仍在运行的 API 监督器，并沿用一次自动接替。范围只覆盖脚本承诺的固定剖面，通用补充仍走原归属规则。API 进程停机恢复、真实 LLM 的首字延迟和用户机器上的冷启动时间未测。

## Linux 云端实测

Chromium 156.0.8078.79 中，受延迟轮询影响的浏览器约在提交后 **216 ms** 显示接收状态，其中真实 POST 回执到显示约 **22 ms**。Agent 首句约在提交后 **20.9 秒** 到达，包含本机 rootless 容器冷启动。无效提交由 API 返回 `422`，刷新复用了原接收事件。运行中补充的评审文字成功保存。[接收状态截图](evidence/agent-receipt-recovery/immediate-receipt.png)

2.10 mm 候选先归档并能打开。停止等待剖面的 Agent 后，接替者只给同一 UUID 追加一份剖面。浏览器核对了实际剖面和冻结 GLB 的摘要，精确 CAD 孔深为 2.10 mm。重试返回 `200` 和相同事件，错误候选返回 `422`。连续纠偏后，新候选孔深实测 2.60 mm，被纠偏执行的回复、快照和剖面提交均返回 `409 stale_attempt`。它已经冻结的预览保留，发布与待打印队列为空。[补充前预览](evidence/agent-receipt-recovery/preview-before-section.png) · [恢复后的剖面](evidence/agent-receipt-recovery/recovered-section.png) · [时序与归档摘要](evidence/agent-receipt-recovery/receipt-recovery.json)

同一分支通过 Web 发行构建、Rust 1.96 Clippy、18 项 HTTP 契约和旧数据库迁移测试。未开启脚本模式的 M2 真实 CAD 回归也通过。实测使用 #58 现有 CadQuery 镜像层、当前发行 Rust 二进制和验收专用暂停钩子。共享 5173 仍运行原版本及数据。
