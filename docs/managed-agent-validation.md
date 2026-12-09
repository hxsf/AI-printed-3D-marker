# M2 rootless Docker Agent 接替

[Issue #16](https://github.com/hxsf/AI-printed-3D-marker/issues/16) 续接 #15 的确定性 CAD 命令和计划检查点。当前实现每个会话最多运行一个受管理的 Agent 容器。API 持有 Docker 接口并负责启动、终止和接替。

## 构建与启动

在 Linux 上从仓库根目录构建。镜像的 Python 基础系统是 Debian trixie，复制进去的 Rust 二进制需与该系统 ABI 兼容。专用云环境的 Docker socket 是 `/var/run/docker.sock`。

```sh
cargo build --locked --bins
docker --host unix:///var/run/docker.sock build -f Dockerfile.agent \
  --build-arg AGENT_BINARY=target/debug/cad-agent -t marker-agent:local .
./target/debug/marker-api --data-dir ./data --agent-image marker-agent:local
```

如果云环境的代理需要 CA，将 `--secret id=build_ca,src=/etc/ssl/certs/ca-certificates.crt` 加到构建命令。证书只供安装依赖的构建步骤读取。API 启用管理时核对托管 Docker 的 rootless 状态和本地镜像 ID。也可通过 `--docker-socket PATH` 指到另一个本机 Unix socket。

沿用 [M2 的基准预览、标注和目标结构](m2-agent-validation.md)。把创建尝试的地址改为 `POST /v1/sessions/{id}/managed-attempts`，由 API 创建尝试并在后台启动容器。需要接替时调用 `POST /v1/attempts/{id}/replace-agent` 并传入该尝试的 `input_revision`。API 先安装新写入围栏，停止并移除旧容器，在确认清理后启动新尝试。意外退出被观察到时，API 用已保存的检查点建立新的写入围栏，在清理后自动接替一次。详情见 [HTTP 契约](api-contract.md#受管理的-agent)。

Agent 的可写持久挂载只有 API 分配的本次尝试目录。专用云的 bind mount 保留数字 UID/GID，容器以本次 Unix socket 的属主身份运行。镜像根文件系统是只读的，另有容器本地的 `/tmp`。容器使用独立 PID 命名空间和 `--network none`，以该尝试专属的 Unix socket 访问原有 HTTP 契约的必要子集。它可以读取自己的尝试、指定基准与标注，以及提交自己的检查点、预览和该次已归档候选的补充材料。参见[候选补充材料接口](api-contract.md#候选补充材料)。Docker socket、数据库和其他会话目录均在挂载之外。

## 在真实 CAD 子进程上复跑

用同一 Dockerfile 的 `acceptance` 目标构建验收镜像。测试探针在真实 CAD 子进程已生成 BREP/STEP、仍需网格化与提交时设置同步点。

```sh
docker --host unix:///var/run/docker.sock build -f Dockerfile.agent --target acceptance \
  --build-arg AGENT_BINARY=target/debug/cad-agent \
  --secret id=build_ca,src=/etc/ssl/certs/ca-certificates.crt \
  -t marker-agent:acceptance .
python3 tests/managed_agent_http.py --image marker-agent:acceptance
```

脚本启动自己的 API、临时数据目录和两套基准。它对比容器 PID 命名空间、hostpath、进程树和受限 HTTP 路由。先由 API 接替一个真实 Agent，再测试当前容器被 Docker 意外终止后的自动接替。每次都在旧 CAD 子进程仍存活时终止容器，通过宿主机 `/proc` 确认旧进程消失。另一会话保留同一个 Agent 并完成提交。脚本用接替者生成的真实快照测试旧尝试的迟到提交。

## 专用云实测

| 项目 | 结果 |
| --- | --- |
| 文件与访问范围 | 两个容器各自读到本次 hostpath，无法看到另一个会话的标记文件。镜像根文件系统只读，两个容器都看不到 Docker 接口和 SQLite。通过受限 socket 读取自己的尝试返回 200，跨会话和全局入口均返回 403。 |
| 进程清理 | 两个会话到达真实 CAD 构建同步点，PID 命名空间不同。API 接替 A 时，旧容器移除且记录的 4 个宿主进程全部消失。B 的原进程树继续运行，同一个容器完成候选归档。 |
| 自动接替 | 从 Docker 侧终止仍在构建的 A 替代容器。API 自动复制同一检查点，启动新尝试并归档 2.4 mm 候选。两个旧尝试的晚到检查点和真正的候选快照均返回 409。 |
| 资源 | Docker 29.9.2 报告 rootless、VFS 和 `CgroupDriver=none`。验收检查了两个容器的 CPU 和内存配置为零。 |

[机器实测记录](evidence/m2-managed-agent-http.json)

## 环境边界

此流程适用于单主机和可信本地 API。专用云的 rootless Docker 使用 VFS，启动较大的 CAD 镜像时需要复制容器根文件系统。运行环境的 cgroup driver 为 `none`。测试分别核对了文件挂载、进程隔离、网络与 HTTP 范围以及 CPU/内存参数。当前没有启用 CPU 和内存配额。API 整体进程重启时会清理同一数据目录遗留的受管容器。跨 API 进程重启的自动任务恢复、恶意多租户隔离、分布式调度、付费模型和打印属于本次验收范围之外。
