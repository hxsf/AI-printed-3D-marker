# 受管 CAD 冷启动期间的连续纠偏

跟踪 [#21](https://github.com/hxsf/AI-printed-3D-marker/issues/21) 和 [#64](https://github.com/hxsf/AI-printed-3D-marker/issues/64)。在已上线的 [#70](https://github.com/hxsf/AI-printed-3D-marker/pull/70) 中，浏览器在读到 `201` 后立即显示回执，但纠偏请求本身会等 Docker 启动，两个提交至可见回执实测分别为 19.307 和 16.246 秒。[基线实测](managed-cad-receipts-validation.md#隔离生产实测)

API 接受纠偏时在同一 SQLite 事务递增输入修订、围栏旧尝试并写入会话接收事件。提交后返回 `201`。监督器继续等待已经执行的 Docker 命令，确认旧容器移除后才启动最新目标。仍未启动的中间修订有自己的持久回执，随后以「已被接替」显示。实际开始构建时，Agent 单独发送 `cad_build` 进展。样件和手调参数共用接收流程，Web、Agent 镜像和数据库 schema 沿用 #70。[API](api-contract.md#受管理的-agent) · [状态机](state-machines.md#受管容器生命周期)

## 复跑

按 [单机文档](single-host-deployment.md) 配置受信任的 Linux 主机、本机 rootless Docker、CAD Python 和已安装的 Bambu CLI 与配套预设。验收 Python 需安装 Playwright，`--chromium` 可选择本机 Chromium。脚本使用发布模式启动器、随机 loopback 端口和一个短路径下的干净数据目录。已有正常发布镜像时直接复用，否则先用 `./deploy/workbench build` 生成本地正常镜像并使用对应镜像标签。

```bash
cargo build --locked --release --bins
npm ci --prefix web
npm run --prefix web build
export MARKER_AGENT_IMAGE=marker-agent:multipart-2e57006
python3 tests/managed_cad_receipts_browser.py \
  --scratch-parent /absolute/path/visible/to/docker \
  --output /absolute/path/to/correction-evidence
```

只在浏览器中滞后会话和事件的 GET，POST、实际 Docker 调度和产物走生产入口。观察旧尝试的 Unix socket 开始监听后，从工作台提交 2.40 及 2.60 mm 两次纠偏。用 Docker daemon 的 `create`、`start` 和 `destroy` 事件与浏览器回执时刻核对顺序。刷新读取已落库的回执，重放旧请求测试 `409 stale_attempt`，用最终归档的 BREP 剖面和浏览器下载的 GLB 核验候选。另一会话在纠偏窗口内正常发送审查消息，随后从自己的基准完成一次独立参数重建。脚本也检查无效请求、重复提交、回执显示档位、正常参数草稿和自动接替后仍失败时保留最后成功归档。

## Linux 云端验收记录

首轮完整验收使用 Chromium 156.0.8078.79、rootless Docker 29.9.2（VFS）和正常发布镜像 `sha256:776ca632d428b1cddaafb77b96efc2f7960421162be8730cdc5ba14a0099a6dc`。本次测量针对公开 B 版 CAD。

| 操作 | 提交至回执可见 | HTTP 201 至回执可见 | 提交至 Agent 首条实际 CAD 进展 |
| --- | ---: | ---: | ---: |
| 初次构建 2.10 mm | 0.219 秒 | 0.038 秒 | 22.908 秒 |
| 第一次纠偏 2.40 mm | 2.275 秒 | 0.015 秒 | 被下一次纠偏取代 |
| 第二次纠偏 2.60 mm | 2.111 秒 | 0.220 秒 | 33.973 秒 |

两条纠偏回执都在原尝试容器的 `destroy` 事件前显示。原容器的 `destroy` 早于最终目标的 `create`，中间尝试没有容器事件。刷新保留各次回执，旧尝试晚到的进展和预览提交均返回 `409 stale_attempt`。最终归档精确剖面测得 2.60 mm，浏览器实际下载的 GLB 通过 SHA-256 校验，摘要为 `8856ddec8d954a83e61f9f3c752ac7aab525ff8fc4af5de5ad547fa44dfd894a`。独立会话在纠偏期间成功发送消息，CAD 尝试、预览指针和事件流保持原样，此后从自己的基准完成了 2.20 mm 重建。该环境没有足够的 VFS 空间并行跑两套 CAD 容器。

首轮完整验收之后，最终代码保留了意外退出时在清理前安装恢复围栏的既有顺序。最终代码通过 Rust 1.96 Clippy、18 项 HTTP 契约、旧 SQLite 迁移和 Web 发行构建。最终隔离 Chromium 复跑已通过初次回执并保存截图，云端随后断开，完整复跑结果和截图文件暂无法取回。5173 继续使用原 #70 构建，切换未执行。断开前该服务的 `/health` 返回 `ok`。
