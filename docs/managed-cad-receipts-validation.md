# 正常受管 CAD 的接收回执

接续已上线的 [#62](https://github.com/hxsf/AI-printed-3D-marker/pull/62) 与 [#68 的生产证据](production-multipart-rollout.md)。样件命令和手调参数复用各自的一条状态行。`201` 后显示「已接收 · 启动中」，正常 Agent 发出 `cad_build` 后显示构建进展。现有 Agent 的第一条可见文字是实际 CAD 进展。失败仍保留最后成功的冻结归档。

POST 附带同一 SQLite 事务中的原会话事件。浏览器按会话、尝试、输入修订和事件 ID 归并回执。连续纠偏从刚接受的修订继续，已被接替的尝试仍在历史下可查。监督器仍按会话清理旧容器后启动接替者。请求未接受时显示错误，事务接受后出现的启动或构建故障通过尝试状态呈现。[API 契约](api-contract.md#工作台样件孔深命令) · [状态机](state-machines.md#工作台样件命令与纠偏) · [UI／UE](chat-and-annotation.md#左侧以对话为主)

## 复跑

沿用[单机启动配置](single-host-deployment.md)。本轮可复用已通过生产验证的 #62 `release` Agent 镜像，`cad-agent`、CAD Python 文件和镜像定义均沿用同版代码。验收使用普通生产启动器、独立数据目录、公开 B 版 CAD 和真实 Chromium。

```bash
cargo build --release --locked --bins
npm ci --prefix web
npm run --prefix web build
export MARKER_AGENT_IMAGE=marker-agent:multipart-2e57006
python3 tests/managed_cad_receipts_browser.py \
  --scratch-parent /absolute/path/visible/to/docker \
  --output /absolute/path/to/receipt-evidence
```

验收分别计时首次表单提交、真实 `201` 响应后的 UI 回执和 Agent 首条实际进展。只有浏览器会话读取故意滞后，写入、产物与进展都走真实 API。真实服务器拒绝无效样件命令及重复提交，刷新使用同一接收事件。浏览器连续纠偏后检查旧尝试失效，并用实际 CAD 归档剖面测量最后一次孔深。参数草稿也检查接收、刷新、构建及成功应用。终态失败在独立工作区用 `plan.json` 目录冲突触发，验证常规监督器接替后仍失败时，最新成功预览保持原样。

切换前后沿用 [#68 的停机备份及恢复演练](production-multipart-rollout.md#切换顺序)。现有 5173 上用只读浏览器检查旧模型、零件树和发行 Web，写入验收在独立会话进行。真实 LLM、用户机器与登录后的远程网关不在本轮验收范围内。

## 隔离生产实测

Chromium 156 使用 #62 的正常发布镜像 `sha256:776ca632d428b1cddaafb77b96efc2f7960421162be8730cdc5ba14a0099a6dc`。样件表单提交后 **210 ms** 显示接收回执，实际 `201` 后 **15 ms** 可见。Agent 首条构建进展「CAD 内核正在构建候选」在提交后 **23.393 秒**可见。参数草稿在 `201` 后 **176 ms** 显示回执，并在刷新后继续跟踪原尝试，最终应用 2.80 mm。[即时回执](evidence/managed-cad-receipts/accepted.png) · [参数结果](evidence/managed-cad-receipts/parameter-applied.png)

连续提交 2.30、2.40、2.60 mm 时，旧读取未跟上也能按最新回执继续。两次纠偏在各自 `201` 后约 **30、34 ms** 可见；当时监督器在容器启动期间排队处理纠偏，两次提交至可见回执实测 **19.307、16.246 秒**。旧修订返回 `409 stale_attempt`，获胜候选的真实剖面测得 2.60 mm。首次拒绝为 `422`，重试到仍在运行的样件命令为 `409`，事件没有重复。已接受的尝试及其自动接替发生实际执行失败之后，浏览器显示「构建失败」，最后成功预览保持原值。[连续纠偏截图](evidence/managed-cad-receipts/rapid-correction.png) · [时序及 CAD 摘要](evidence/managed-cad-receipts/managed-cad-receipts.json)

Rust 1.96 Clippy、18 项 HTTP 契约、旧库迁移测试和 Web 发行构建通过。

在测试简洁档位时去掉了折叠标题中重复的回执文字。使用同一生产 Agent 再测最终 Web 资产，简洁、要点、详尽各档均只有一条接收状态。复测中 `201` 到回执可见为 **23 ms**，提交到首次 Agent 进展为 **19.2 秒**。[三档复测](evidence/managed-cad-receipts/display-densities.json)

## 原 5173 切换

先正常停机备份，再用独立副本和生产启动器核验恢复。线上随后以原 SQLite 文件启动，schema 8、2 条待打印记录及 57 项冻结切片归档逐项核对。最终的三档修正资产先经过隔离 Chromium，再替换 5173 的 Web 入口，保留已经分发的旧摘要路径。切换后只读打开原模型和零件树，并比较线上入口与最终发行 Web。Agent 镜像继续使用 #62 正常发布版本。[停机恢复与切换](evidence/managed-cad-receipts/trial-restore-and-cutover.json) · [最终同源浏览器复核](evidence/managed-cad-receipts/trial-live-summary.json)
