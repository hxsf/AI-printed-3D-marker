# 单机 Compose 部署

## 默认入口 · 按项目运行对话建模

根目录的 `compose.yaml` 合并 `deploy/compose.yml` 和 `deploy/compose.projects.yml`。浏览器共用一个 Web/API，项目归属由 API 从会话记录解析。项目首次需要模型或 CAD 时，manager 启动该项目的 Agent Worker，后续会话可复用同一个容器。每次对话独立启动工具循环，模型获得当前会话的上下文。不同项目有不同容器和网络，不自动共享记忆。空闲约十分钟后回收，历史和版本留在 API 归档中。

在 Linux x86_64 主机准备 **rootless Docker**、Compose 插件 2.20.3 或更新版本，以及包含这套入口的同一提交的 API 和 Worker 镜像。请先从发布记录确认实际可用的镜像和完整 SHA。仓库推送不会自动发布镜像，旧的双容器发布缺少项目调度器。使用专属于工作台的普通系统账号运行 rootless 守护进程。只在本机或受控的 SSH 隧道内访问工作台。

```sh
# 在仓库根目录执行。若守护进程使用其他路径，替换下面的 socket。
export MARKER_DOCKER_SOCKET="$XDG_RUNTIME_DIR/docker.sock"
export DOCKER_HOST="unix://$MARKER_DOCKER_SOCKET"
export IMAGE_TAG=已发布配对镜像的40位小写提交SHA
# 可选 export MARKER_PORT=13000
docker compose up -d --no-build --wait
docker compose ps
docker compose exec -T api cat /run/marker-auth/access
```

最后一条命令仅供本人在可信终端读取口令。打开 `http://127.0.0.1:3000/`（改过端口时使用实际端口），进入「模型设置」，用口令解锁，设置 HTTPS 地址、模型与 Key。刷新后重新解锁，API 重启后重新配置模型。详见[模型设置](../deploy/provider.md)。未启用模型时普通发送只保存消息。不要在局域网明文 HTTP 页面输入口令或 Key。

「模型设置」显示当前[运行状态](api-contract.md#运行状态)。对话框在发送前分别提示口令、模型配置和项目调度器连接问题。「准备切片」列出切片通道，已明确停用时禁用新提交，保留本标签页原版原设置的回执重试。状态读取不调用模型或启动切片，已配置的服务能否接单以实际请求为准。

- `api` 管理 Web、会话、授权、归档和事件，只有它挂载 `api-data` 和私有口令卷 `project-auth`。它仅使用 `project-control` 中的专用 Unix socket 调度。
- `manager` 是唯一挂载 rootless Docker socket 的受信服务。它没有网络、API 数据卷或对外端口。容器 UID 0 映射到该守护进程的普通宿主用户。它校验 Worker 镜像的提交标签并按本地镜像 ID 创建容器。不要给它系统级 Docker socket。
- 项目 Worker 运行模型客户端与工具循环、源码操作和几何查询。执行项目代码时使用同一个 Worker 镜像单独创建无网络、无挂载的短命容器。模型配置只交给获准请求的客户端。常驻 `worker` 只处理 STEP 导入和可选切片，不能领取项目建模请求。
- 停止时在同一目录运行 `docker compose down`，保留数据卷。正常停止会回收动态容器，意外中断时同名栈下次启动清理残留。备份时先停止并保护好 `api-data`、`worker-work` 和 `project-auth`。控制卷只有临时套接字，无需恢复。
- 从旧栈升级须先停服务并备份，在同一 rootless 守护进程上沿用相同 Compose 项目名（`export COMPOSE_PROJECT_NAME=原项目名`）。不同守护进程不共享数据卷。使用新的项目名会创建空卷。项目名只标识部署栈，与浏览器中的项目不同。
- 启用 H2C 时按下文准备 Bambu Studio，保持同一项目名，使用 `docker compose -f deploy/compose.yml -f deploy/compose.projects.yml -f deploy/compose.bambu.yml up -d --no-build --wait`。停止时也使用相同的三个文件。

### 用同一次发布的 Compose 启动包

在明确开启 `publish` 且已成功发布两张镜像的 [Single-worker images](../.github/workflows/worker-stack-images.yml) 运行中，下载 `marker-compose-<完整提交>-<运行次数>`，在独立目录解压。核对可信运行摘要中的提交、两张 GHCR 镜像的 `@sha256` 和对应文件校验值。这个包只包含启动配置，镜像由 Compose 按摘要拉取。私有包需要先在本机登录 GHCR。

在解压目录执行，以下示例使用固定栈名 `marker`。升级已有安装请沿用原栈名和同一个 rootless 守护进程。

```sh
sha256sum --check --strict SHA256SUMS
unset IMAGE_TAG API_IMAGE WORKER_IMAGE
export MARKER_DOCKER_SOCKET="$XDG_RUNTIME_DIR/docker.sock"
export DOCKER_HOST="unix://$MARKER_DOCKER_SOCKET"
export COMPOSE_PROJECT_NAME=marker
docker compose --env-file stack.env up -d --no-build --wait
docker compose --env-file stack.env exec -T api cat /run/marker-auth/access
```

按前述方式在本机打开页面。停止时使用 `docker compose --env-file stack.env down`，保留卷。只启用 STEP 或另行启用 H2C 时，同样在相应命令的 `docker compose` 后加 `--env-file stack.env`。不要将启动包与其他提交的覆盖文件混用。

### CI 覆盖范围

- 构建任务在同一个 rootless Docker 守护进程中构建 linux/amd64 镜像。默认栈叠加 `deploy/compose.build.yml` 和 `deploy/compose.projects.build.yml`，禁止拉取镜像。[检查脚本](../deploy/check-project-stack.py)核对它与根配置的差异仅限本地镜像和构建策略，只有 manager 挂载守护进程 socket。
- CI 使用临时空卷，通过附件入口明确提交合成的 `model.py`，对照项目 Worker 和一次性执行容器的镜像身份，检查原始源码、FCStd 和 GLB 归档。单独的双服务栈继续检查 STEP 导入和重启读取。这里不调用在线模型。H2C 仍需单独勾选 `verify_h2c`，不能与发布同时执行。
- 普通构建只记录提交、两张本地镜像的配置 ID 与启动文件校验值。仅显式发布时，发布任务接收同一次构建的两张已检查镜像，核对传输摘要、镜像 ID 和启动清单后发布，拒绝覆盖已有提交标签。发布记录再核对远端 manifest 的配置 ID，生成含 `stack.env` 的启动包。中转镜像归档只保留一天。源码变更和普通 CI 成功均不能证明已有可下载镜像。

## 只启动 STEP、复核和可选切片

以下命令单独指定 `deploy/compose.yml`，用于只需要导入、复核与切片的情况。这个入口无需项目调度器。

这组容器用于 STEP 导入、归档复核和可选切片。首次启动没有预置项目。API 提供 Web、会话、几何查询和归档。独立 Worker 串行处理 STEP 转换及已授权的切片。此模式没有模型设置或建模任务看板。需要对话建模时使用上方默认入口。

## 配对升级与执行授权

两镜像须来自**同一完整提交**。升级前停掉两服务，成对备份 API 数据卷与 Worker 工作卷。回退时同时恢复升级前的两卷和对应镜像，不混用数据或镜像版本。

## 拉取已发布的同版镜像

在 Linux x86_64 主机准备 Docker Engine 与 Compose 插件。从已发布的配对记录取得完整 40 位小写 Git commit SHA。先在仓库根目录设置 `IMAGE_TAG`，不要填 `latest` 或短 SHA。

```sh
export IMAGE_TAG=完整40位提交SHA
docker compose -f deploy/compose.yml pull
docker compose -f deploy/compose.yml up -d --no-build --pull always --wait
docker compose -f deploy/compose.yml ps
```

默认从 `ghcr.io/hxsf/ai-printed-3d-marker-api` 与 `ghcr.io/hxsf/ai-printed-3d-marker-worker` 拉取同一 tag。私有包须先在自己的主机完成 GHCR 登录。仓库代码不代表镜像已发布。若发布记录提供两个 digest，可同时固定镜像，仍保留 `IMAGE_TAG` 作为版本元数据。

```sh
export API_IMAGE=ghcr.io/hxsf/ai-printed-3d-marker-api@sha256:发布记录中的API摘要
export WORKER_IMAGE=ghcr.io/hxsf/ai-printed-3d-marker-worker@sha256:同一发布记录中的Worker摘要
docker compose -f deploy/compose.yml up -d --no-build --pull always --wait
```

## 首次启动与访问

默认仅映射宿主 `127.0.0.1:3000`。在同机浏览器打开 `http://127.0.0.1:3000/`。Worker 只有内部网络且没有宿主端口。两服务均不挂 Docker socket、不启用 privileged、不传入模型或设备密钥。

使用专用数据卷。首次启动可新建项目，显式[导入单实体 STEP](project-sessions.md#从单实体-step-开始只读会话)。普通消息附件不触发转换。重启后按原会话和版本读取已有归档。最简检查是在 `ps` 中确认 API 健康、Worker 正在运行，再从浏览器打开项目栏。

从另一台机器访问时可使用 SSH 转发，保留终端并打开同一个 localhost 地址。

```sh
ssh -N -L 127.0.0.1:3000:127.0.0.1:3000 USER@LINUX_HOST
```

## 可选的 Worker 切片

默认只用 `deploy/compose.yml`，无需 Bambu。启用切片需要支持该功能的同版镜像和管理员提供的 Bambu Studio。仓库与镜像均不分发 Bambu 程序和预设。

Linux amd64 管理员自行取得有权使用的官方 `BambuStudio_ubu24-v02.09.02.62-20261124164959.AppImage`，在空目录校验并解包。保留整个目录及执行权限，确保 UID 10001 能读取和执行。请勿将用户配置或密钥放入该目录。

```sh
asset=BambuStudio_ubu24-v02.09.02.62-20261124164959.AppImage
echo "01a9d25179df6495ecb3d402628232b31a10cff1f8991f052988383adf680eea  $asset" | sha256sum -c - &&
chmod +x "$asset" && "./$asset" --appimage-extract
export BAMBU_ROOT="$PWD/squashfs-root"
```

回到仓库根目录，设置 `PROJECT` 为现有 Compose 项目名，保持原 `IMAGE_TAG` 和数据卷。

```sh
docker compose -p "$PROJECT" -f deploy/compose.yml -f deploy/compose.bambu.yml config -q &&
docker compose -p "$PROJECT" -f deploy/compose.yml -f deploy/compose.bambu.yml up -d
docker compose -p "$PROJECT" -f deploy/compose.yml -f deploy/compose.bambu.yml logs --tail 20 worker
```

只有 Worker 挂载只读 `/opt/bambu`，启动核对 CLI 摘要、11 个继承预设文件的组合摘要和真实 CLI 能力，成功后输出 `worker_ready`。预设固定为 H2C 0.4、0.20mm Standard、PETG Basic。API 健康不代表 Worker 已就绪。缺文件或校验失败时检查挂载、权限和 Worker 日志。要恢复默认配置，移除覆盖文件后用同一项目名重新启动。

两服务仅共享专用 `slice-exchange` 临时卷，不共享数据库和 CAD 工作卷。Worker 串行处理 STEP 导入与切片。API 先通过卷中的 Unix socket 预约空闲 Worker，4 秒内未就绪返回 503，不建切片记录。审批仍绑定预览、manifest 和 STL，按任务 UUID 交换文件，API 验收归档后清理临时目录。异常掉电可能残留临时文件，不自动重放。需手动确认并加入本机队列，不提交打印机。

## 停止与备份

```sh
docker compose -f deploy/compose.yml down
```

启用切片时沿用相同的项目名和两个 `-f` 参数。`down` 默认保留卷，不加 `-v` 或 `--volumes`。停止服务后，成对保存 `api-data`（SQLite、归档与 Git）和 `worker-work`（执行日志）。不要删除不确定任务的日志、替换原 Worker 身份或强行重跑。
