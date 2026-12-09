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
