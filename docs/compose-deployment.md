# 单机 API + Worker 部署

这组容器用于 STEP 导入、归档复核和可选切片。首次启动没有预置项目。API 提供 Web、会话、几何查询和归档。独立 Worker 串行处理 STEP 转换及已授权的切片。此模式没有模型设置或建模任务看板。需要对话建模时使用 [managed 工作台](../deploy/provider.md)。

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
