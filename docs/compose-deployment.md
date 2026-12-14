# 单机 API + Worker 部署

该入口运行两个独立容器：API 提供生产 Web、持久状态和 CAD 查询；Worker 运行受限 `cad-agent` 与真实 CadQuery。已交付的试用镜像仅支持仓库公开 B 样件的参数修改，归档和版本检查仍在 API。普通消息仅保存，不会自动建模；首件、任意源码编辑、LLM、Bambu 切片和打印尚未接入这个执行模式。原完整 launcher 与 review-only 入口保持独立。

本地源码候选可在 API 端为 `--single-worker` 同时传入 `--bambu-studio` 和 `--bambu-profiles`，复用现有切片器。容器入口对应 `MARKER_BAMBU_STUDIO` 和 `MARKER_BAMBU_PROFILES`，须由管理员提供容器内可执行的可信 CLI、动态库及 BBL 配置目录。默认镜像未包含这些依赖，默认关闭切片。缺一项或启动探测失败时拒绝启动。审批绑定预览、manifest 和 STL，切片后仍需确认归档并手动加入本地队列，不提交到打印机。

离线改孔测试 `tests/worker_hole_message.py` 可在原有三个参数后追加一个不存在的目标目录。成功停止测试服务后复制合成 API 数据，供后续按原提交核验审批与切片。

## 拉取已发布的同版镜像

在 Linux x86_64 主机准备 Docker Engine 与 Compose 插件。当前工作流只构建 `linux/amd64`；ARM64 镜像、用户的 Debian 13 VM 和 macOS Docker Desktop 尚未实测。Mac 在这里作为浏览器与 SSH 客户端。从发布记录取得两镜像对应的**完整 40 位小写 Git commit SHA**，在仓库根目录设置；不要填 `latest` 或短 SHA。

```sh
export IMAGE_TAG=完整40位提交SHA
docker compose -f deploy/compose.yml pull
docker compose -f deploy/compose.yml up -d --no-build --pull always --wait
docker compose -f deploy/compose.yml logs -f
```

默认从 `ghcr.io/hxsf/ai-printed-3d-marker-api` 与 `ghcr.io/hxsf/ai-printed-3d-marker-worker` 拉取同一 tag。镜像未发布、无法拉取或账户无权读取时停止处理，不用本地临时镜像冒充已发布版本。此提交只提供构建与发布工作流，不表示 GHCR 已有镜像。工作流不改变 package 可见性；若镜像是私有的，使用者须先在自己的机器完成有读取权限的 GHCR 登录（`docker login ghcr.io`）。仓库中不存放该登录信息，也不要求模型 Key。

SHA tag 按发布流程约定不得覆盖，但普通 GHCR tag 不是注册表强制不可变对象。更严格的部署请同时使用发布摘要里的两个 digest，仍保留同一 `IMAGE_TAG` 作为版本元数据：

```sh
export API_IMAGE=ghcr.io/hxsf/ai-printed-3d-marker-api@sha256:发布记录中的API摘要
export WORKER_IMAGE=ghcr.io/hxsf/ai-printed-3d-marker-worker@sha256:同一发布记录中的Worker摘要
docker compose -f deploy/compose.yml up -d --no-build --pull always --wait
```

两镜像必须来自同一提交/发布记录，不能自行混搭；环境变量标签不能证明任意覆盖镜像的来源。仅当成对镜像全部发布并记录 digest 后才交付这个版本；部分发布失败不算可部署版本，也不要覆写已成功的 SHA tag。

## 项目和会话的版本边界

带[项目目录 API](project-sessions.md)的本地候选在新专用卷首次导入时，将已知的公开 A/B 放进同一个样件项目及其首会话。项目栏从目录接口恢复，原静态清单保留公开回放标记。原有卷不改清单、不重新导入，旧独立会话经 `/v1/unassigned-sessions` 找回。使用候选前须保留升级前的匹配备份，本地 STEP 候选曾将 v16 任务库升为 v17。本地[对话文件候选](api-contract.md#对话文件回执)首次启动时自动将 v18 或 v19 升级到 v20。升级前停服务并备份两个完整数据卷，v18 还需预留重建附件表及 WAL 的空间。旧程序拒开 v20，回退须用匹配的旧程序及升级前备份。独立 v15 首件开发库不在这条升级路径上。

一个 API 可保存多项目、多会话，同项目只接收一个写运行。一个 Worker 仍全局串行领取任务。本地配对候选新增[只读 STEP 会话 HTTP 入口](project-sessions.md#从单实体-step-开始只读会话)，需要同版 API 与 Worker。对话中的回形针只发送附件，不调用这个转换入口。新建项目、增加会话、回看归档均不触发建模。本地候选在标题栏左上角收展[项目与会话栏](workbench-ui-ue.md#ue-12--ue-13--项目和会话)。可建空白项目，或在来源会话选定已归档的版本作为只读起点。双镜像没有任意文件导入、空白首件或跨会话可写模型继承。已发布镜像是否具有目录 API 取决于具体发布提交。

## 首次启动与访问

默认只映射宿主 `127.0.0.1:3000`，在同机浏览器打开 `http://127.0.0.1:3000/`。API 使用用于 localhost 端口映射的 bridge 与内部工作网络；Worker 只接内部工作网络且没有宿主端口。内部网络不承担宿主端口发布；不挂 Docker socket、不启用 privileged、不传模型或设备密钥。API 和 Worker 使用各自的 `api-data`、`worker-work` named volume，实际名称带 Compose 项目前缀，Worker 不挂数据库卷。

API 首次启动只接受专用空卷，写入 single-worker 标记后调用已有 importer 导入公开 A/B 快照。健康状态要等样件导入完成才就绪，Worker 随后启动。重启复用原会话与归档，不重新建模。未知非空目录、review-only/full 数据目录会拒绝；若初次导入中断且还没有样件清单，保留该卷供检查并使用新的专用卷，不补写标记或自动重新导入。

Mac 可用 SSH 转发查看 Linux 主机；替换实际用户和地址，保持终端运行：

```sh
ssh -N -L 127.0.0.1:3000:127.0.0.1:3000 USER@LINUX_HOST
```

随后在 Mac 打开同一个 localhost 地址。SSH Ctrl+C 只关闭隧道，日志跟随 Ctrl+C 只停止看日志。此文不表示用户 Debian VM、Mac 或 SSH 环境已经实测。

## 停止、保留数据与本地构建

```sh
docker compose -f deploy/compose.yml down
```

`down` 保留两个卷；正常使用不要加 `-v` / `--volumes`。再次启动使用相同目录、Compose 项目名及镜像对。备份前停止两服务，再完整备份 API 数据卷（SQLite/WAL/SHM、归档、源码 Git、会话清单）和 Worker 工作卷，不混用不同时间的副本。原运行尚缺退出证据时不能通过删除 Worker 状态强行重跑；本模式不承诺跨容器崩溃后的自动接替。

Worker 的持久日志与 API 的任务身份须配对：API 仍 running、但旧子进程属于无法核实的 PID namespace 时，保持 `worker_blocked / child_exit_unconfirmed`，不会凭超时重跑。API 已终态时可按原身份幂等结算且不重新执行 CAD；这证明写入围栏，不证明旧 namespace 的资源已清理。网络中断保留工作记录；丢失 Worker 卷而 API 仍保留原 owner 时拒绝换 owner，不能删卷绕过。

开发者可明确使用本地覆盖文件，不改变默认拉取配置：

```sh
export IMAGE_TAG=$(git rev-parse HEAD)
docker compose -f deploy/compose.yml -f deploy/compose.build.yml build
docker compose -f deploy/compose.yml -f deploy/compose.build.yml up -d --no-build --pull never --wait
docker compose -f deploy/compose.yml -f deploy/compose.build.yml down
```

本地镜像名为 `marker-stack-api`、`marker-stack-worker`，并非 GHCR 发布物。`Dockerfile.worker-stack` 的两个 target 共享一份运行文件层，只有入口和镜像元数据不同；不意味着两个进程合为一个容器。首次构建需要公开依赖及足够磁盘，不要求宿主另装 Rust、Node 或 CadQuery。不要在未知数据卷上运行验收脚本。

## CI 与人工发布

`worker-stack-images.yml` 的 PR/main 检查只构建两镜像并通过 Compose 执行公开合成参数修改、停止 Worker 后重启 API 读回。测试使用自己的可丢弃项目与卷，结束清理该 CI 项目的卷。默认 token 只有 `contents: read`。

发布须手动选择该 workflow、指定要发布的代码版本并显式勾选 `publish=true`；只有独立 publish job 获得 `packages: write`。它先构建并 load 本次要发布的两镜像，再用这对实际镜像完成 Compose 的修改/重启验收；通过后才在登录步骤使用本次工作流的 `GITHUB_TOKEN`，拒绝覆盖任一已有完整 SHA tag，直接 tag/push 已验镜像，不重新构建。随后在 job summary 记录 digest 对，不生成 `latest`。本轮没有触发 GitHub workflow、登录仓库或实际发布。

本轮实际执行的验证与尚未通过的依赖由对应验收记录提供；这里定义命令与边界，不把新建工作流当作已经执行的 CI 证据。

### 本地候选 · 空会话首件

默认仍只保存对话。管理员可在 API 服务中将可信离线决策程序只读挂载到固定位置，并设置 `MARKER_WORKER_INITIAL_PROJECT_DECISION` 为容器内可执行文件的绝对路径。Worker 无需该程序。支持固定方垫片首件及其单孔标注改径，需决策程序分别支持两种输入。不提供通用自然语言模型。请用同版本 API 和 Worker。首次启动升级到 schema 22，升级前停机备份两卷。

本机验证可在构建 API、cad-agent 和 Web 后执行 `python3 tests/worker_first_message.py target/debug web/dist`。脚本使用临时目录和回环端口，分别验证默认保存和显式启用仓库离线测试决策。它实际运行 Worker、CAD 和归档下载，不验证容器或前端。
