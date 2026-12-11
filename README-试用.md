# 本机样件试用

这个入口用于先看公开风扇座 A/B 样件：打开 3D、切换已有版本、查看剖面和标注。现有参数可查看，参数改值需要未启用的建模 Agent；普通消息只保存留言，不会由 AI 回复或生成模型。容器包含生产 Web、Rust API 和 CadQuery 查询依赖；无需 API Key 或 Bambu Studio，不启动模型服务、建模 Agent、源码编辑构建或切片。

这不是完整自然语言建模入口，反馈包后端也不等于已有反馈表单。完整模式的额外依赖与配置另见[单机部署](docs/single-host-deployment.md)。

## 在 Debian 13 VM 启动

先按 [Docker 官方 Debian 安装文档](https://docs.docker.com/engine/install/debian/) 准备 Docker Engine、Buildx 和 Compose 插件，在解压后的项目目录检查：

```sh
docker --version
docker compose version
docker info
```

宿主无需另外安装 Rust、Node、CadQuery 或 SQLite 服务。首次镜像构建需要下载 Dockerfile 指定的公开构建依赖；准备好后执行：

```sh
docker compose -f compose.review.yml up --build -d
docker compose -f compose.review.yml logs -f
```

看到服务和公开 A/B 样件就绪后，用 VM 本机浏览器打开 `http://127.0.0.1:3000/`。Compose 只映射宿主 `127.0.0.1:3000`，不挂 Docker socket、不用 privileged，也不传模型或打印机凭据。SQLite、归档和源码 Git 保存在本试用的 `marker-review-data` named volume，实际卷名使用 Compose 项目前缀，避免固定名称与其他项目混用。

首次启动自动初始化专用空卷并写入试用标记，等 API 就绪后，用仓库已有导入器载入真实公开 A/B 归档。它导入已生成的模型，不调用 AI，也不重新建模。完整首次导入成功后，重启时核对原样件清单并复用原会话，不新增样件。首次导入中途被终止的自动恢复未验，可能留下未完成的样件会话。未知的非空目录会被拒绝；遇到此提示应选新的专用卷，不覆盖已有数据或补写标记强行放行。

## 在 Mac 浏览器查看 VM

Mac 只负责浏览器和 SSH 本地转发。在 Mac 终端运行，把 `VM_USER` 和 `VM_HOST` 换成实际登录用户与地址：

```sh
ssh -N -L 127.0.0.1:3000:127.0.0.1:3000 VM_USER@VM_HOST
```

保持该终端打开，在 Mac 浏览器访问 `http://127.0.0.1:3000/`。无须把 VM 的 3000 端口开放到公网。结束转发时按 Ctrl+C；这只关闭隧道，不停止 VM 内的工作台。若 Mac 的 3000 已占用，可将命令第一个 `3000` 换成 `13000`，浏览器相应访问 `http://127.0.0.1:13000/`。

## 停止和再次打开

在 VM 的同一候选目录执行：

```sh
docker compose -f compose.review.yml down
```

此命令保留 named volume 中的数据。**不要加 `-v` / `--volumes`**，否则会删除试用卷。日志跟随窗口中的 Ctrl+C 仅退出日志查看。

之后在同一目录、用相同 Compose 项目重新启动：

```sh
docker compose -f compose.review.yml up -d
```

已保存内容应从原卷读回；不要以重新导入或重建样件代替读回检查。升级前先停机并备份整个数据卷，避免只复制裸 SQLite 而遗漏 WAL、Git 或归档。不要将试用卷与其他项目数据混用。

## 支持范围与限制

本试用限定 Linux amd64 容器和浏览器访问；ARM64 / Apple Silicon Docker 不在支持范围内。Mac 可通过 SSH 本地转发访问 Linux 主机，宿主 Docker、浏览器及 SSH 配置仍须在实际使用环境检查。

本入口只读取公开样件及本机保存的会话，不提供真实模型服务、源码修改构建、切片或打印。完整工作台的依赖与配置见[单机部署](docs/single-host-deployment.md)。
