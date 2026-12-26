# 单机 API + Worker 部署

API 容器提供生产 Web、持久状态和 CAD 查询。Worker 容器运行受限 `cad-agent`，由 CadQuery 或 FreeCAD 生成实体。早期试用镜像仅支持公开 B 样件的参数修改。本地候选还支持[方垫片首件](../deploy/provider.md)、[选定方垫片单参数编辑](api-contract.md#单-worker-的方垫片单参数编辑)、排队撤回、下述可选切片及只读队列复核。实际可用功能以两镜像共同的发布提交为准。

## 配对升级与执行授权

两镜像须来自**同一完整提交**。停掉两服务，成对备份 API 数据卷与 Worker 工作卷。本源码的 API 首次启动将数据库升级到 v23，保留已有排队次序、预约及确认记录。升级和回退都不能混用新旧镜像。回退须同时恢复升级前的两卷和对应镜像。

`POST /v1/worker/jobs/claim` 返回的 `reserved` 只占用执行位置。Worker 先持久化 `/work/active.json` 并同步目录，再向 `/v1/worker/jobs/{id}/confirm` 提交原 Worker、输入修订和日志 UUID。核对 `claimed` 回执并同步启动前日志后，才可启动 CAD。首次领取回执丢失可由原 Worker 重领预约。API 已授权但本地日志丢失时须保留现场，不能删除工作卷、换 owner 或强行重跑。见[恢复条件与故障验收](state-machines.md#显式单-worker-的持久领取)。

### 排队时检查 Worker

正常调度也会短暂显示「排队中，等待领取」。Worker 状态未知时，API 无法确认进程是否就绪。持续等待或出现「领取请求多次被拒（身份不匹配）」时，先查本次启动的服务和日志。`/health` 成功只说明 API 可用，`worker_ready` 早于首次领取检查。

回到原部署目录，沿用原 `IMAGE_TAG`、项目名和启动时的 Compose 文件组合。以下以基础配置为例，`PROJECT` 取原项目名，只筛选运行服务和已知事件、原因。

```sh
docker compose -p "$PROJECT" -f deploy/compose.yml ps --services --status running
docker compose -p "$PROJECT" -f deploy/compose.yml logs --no-color --no-log-prefix --tail 100 worker |
  grep -Eo '"(event|code)": "(worker_ready|worker_blocked|worker_fatal|worker_stopped|worker_owner_mismatch|child_exit_unconfirmed|claimed_job_has_no_local_journal|api_unreachable|local_state_or_configuration_invalid|cad_started|job_settled)"'
```

- 两个服务都应运行。若 Worker 缺失或报 `api_unreachable`，检查 Worker 启动配置、内部网络及 API 地址。相同阻塞码可能只记录一次，尾部无输出时扩大日志范围。不要公开原始日志。
- 提示只能证明 [API 近期拒绝过领取](api-contract.md#单-worker-建模状态与撤回)。核对当前 Worker 日志是否也有 `worker_blocked` 和 `worker_owner_mismatch`，排除旧实例或其他请求方。检查两镜像是否同一完整提交、项目名及挂载是否对应同一备份的 `api-data` 和 `worker-work`。
- 若确认卷不配套，停两服务，保留当前两卷和日志。核对备份时间和恢复点之后的写入，确认无数据丢失风险后成对恢复原备份。原卷缺失、执行日志缺失或旧进程退出无法核实时保留现场，不删卷、不改身份、不强制解锁。仍在排队且有控制权时可显式「取消排队」。
- 恢复后核对原任务经过预约、确认、建模、结算且项目占用解除。提示也会因证据过期或 API 重启而消失，单凭提示消失无法确认恢复。检查过程无需提交新任务，也不要手工调用领取接口。

## 可选的 Worker 切片（本地候选，待 Actions 构建）

默认只用 `deploy/compose.yml`，无需 Bambu。启用须使用包含本改动的同版 API 和 Worker。原生 API 的本地切片参数不用于容器。现有 Actions 的 `worker` 目标单独安装 Debian 13 动态库，仓库及镜像均不分发 Bambu 程序和预设。

Linux amd64 管理员自行取得有权使用的官方 `BambuStudio_ubu24-v02.09.02.62-20261124164959.AppImage`，在空目录校验并解包。保留整个目录及执行权限，确保 UID 10001 能读取和执行。请勿将用户配置或密钥放入该目录。

```sh
asset=BambuStudio_ubu24-v02.09.02.62-20261124164959.AppImage
echo "01a9d25179df6495ecb3d402628232b31a10cff1f8991f052988383adf680eea  $asset" | sha256sum -c - &&
chmod +x "$asset" && "./$asset" --appimage-extract
export BAMBU_ROOT="$PWD/squashfs-root"
```

回到仓库根目录，按下节设置已发布的 `IMAGE_TAG`，沿用原项目名和数据卷。以下两个文件合并成一个 Compose 项目。

```sh
docker compose -p "$PROJECT" -f deploy/compose.yml -f deploy/compose.bambu.yml config -q &&
docker compose -p "$PROJECT" -f deploy/compose.yml -f deploy/compose.bambu.yml up -d
docker compose -p "$PROJECT" -f deploy/compose.yml -f deploy/compose.bambu.yml logs --tail 20 worker
```

只有 Worker 挂载只读 `/opt/bambu`，启动核对 CLI 摘要、11 个继承预设文件的组合摘要和真实 CLI 能力，成功后输出 `worker_ready`。预设固定为 H2C 0.4、0.20mm Standard、PETG Basic。API 健康不代表 Worker 已就绪。缺文件或校验失败时检查挂载、权限和 Worker 日志。要恢复纯 CAD，移除覆盖文件后用同一项目名重新启动。

两服务仅共享专用 `slice-exchange` 临时卷，不共享数据库和 CAD 工作卷。Worker 串行处理 CAD 与切片。API 先通过卷中的 Unix socket 预约空闲 Worker，4 秒内未就绪返回 503，不建切片记录。审批仍绑定预览、manifest 和 STL，按任务 UUID 交换文件，API 验收归档后清理临时目录。异常掉电可能残留临时文件，不自动重放。需手动确认并加入本机队列，不提交打印机。

手动验收用 Single-worker images 的 `verify_h2c=true` 和 `publish=false`。仅此选项在临时 runner 校验并解包官方 AppImage，复用本次已加载的两镜像。API 容器内的 HTTPS 回环替身只响应一次普通发送，Worker 从空白项目生成边长 51.2 mm、厚 3.6 mm、孔径 7.4 mm 的方垫片。此检查走 HTTP，使用临时测试口令，不需要在线模型或打印机。

`tests/compose_h2c.py` 直接接收该次发送的归档回执，审批同一预览，按单盘正放、关闭支撑切片。它逐面核对归档 STL 和输入 3MF，验证切片回执、配置、估时、用料及 3MF 内的 G-code。未确认、错配 3MF 或错配回执须拒绝。重复确认、重复入队及停止 Worker 后重启 API 均须保留同一项 `pending`，重启后从队列重新下载的所有文件须与切片原件逐字节相同。默认 CI 不下载 Bambu。

### 宿主机浏览器验收

也可以在有同版 `marker-api`、`cad-agent`、生产 Web、CAD Python、Playwright、Chromium、OpenSSL 和已解包 Bambu 运行时的 Linux 上，从仓库根目录运行下列命令。输出目录须为新目录。脚本使用临时数据和自签测试证书，限制浏览器请求到本机工作台，关闭时清理服务和临时目录。

```sh
python3 tests/worker_h2c_browser.py --bin-dir target/debug --web-dir web/dist \
  --bambu-root "$BAMBU_ROOT" --chromium /usr/bin/chromium --output /tmp/marker-h2c-evidence
```

Chromium 在空白项目通过「模型设置」配置 HTTPS 回环替身，经「发送消息」生成首件并打开真实 3D 预览。单盘审批、切片确认和入队均点击工作台控件。停掉 Worker 后，仅用原数据重启 API，在新浏览器上下文再次入队并下载原回执、3MF 和 G-code。输出含四张截图和此次测试的归档证据。此项验证宿主机进程，容器挂载及其权限由上面的独立 Actions 检查覆盖。

在上面的命令中加 `--review-history` 可用同一入口验收跨版本审批。先依次发送边长 40 mm、厚 4 mm、孔径 8 mm 三条消息，前两条只追问，第三条生成一份 CAD。普通消息将孔径改到 8.8 mm 后，从版本历史打开 8 mm 首件并审批。检查生产 Web 读到的 GLB 摘要、审批引用的 manifest 与 STL、切片输入网格和重启后的两份归档。两种模式均拒绝未确认入队、错配 3MF 和错配回执。

只验证审批绑定可运行 `python3 -B tests/worker_slice_target_browser.py target/debug web/dist`。该用例通过实际 Worker 生成历史版和新候选，刻意关闭切片。审批成功后的切片请求应收到 `503 slicer_disabled`，此时没有切片作业。

离线改孔测试 `tests/worker_hole_message.py` 可在原有三个参数后追加一个不存在的目标目录。成功停止测试服务后复制合成 API 数据，供后续按原提交核验审批与切片。

### 单参数与撤回复验

使用同一套二进制、生产 Web 和 CAD Python，模型请求只发给测试创建的本地 HTTPS 替身，无需供应商凭据。

```sh
python3 -B tests/worker_provider_parameter.py target/debug web/dist /usr/bin/chromium
python3 -B tests/worker_saved_thickness_browser.py target/debug web/dist /usr/bin/chromium
python3 -B tests/worker_parameter_withdrawal.py target/debug web/dist /usr/bin/chromium
```

先核对历史 Ø8 的绝对值与增减量派生、误选参数、歧义建议和服务重启。第二项从未解锁标签明确选版，验证消息提示、原值草稿、手动建模、切换会话和回执丢失后的显式重试。串联用例在同一会话完成本地改径、选中旧版、在线厚度追问与排队撤回。检查旧任务未启动 CAD，接续任务仍以 Ø8 为父。再通过参数草稿撤回一次，刷新后仍显示上次成功的厚度值，无错误重试。

用同一构建复验建议与独立草稿。先检查建议确认前零 CAD、重复点击和重启回读，再检查同一原版的两份草稿能独立重建、还原和撤回。

```sh
python3 -B tests/worker_parameter_proposal.py target/debug web/dist /usr/bin/chromium
python3 -B tests/worker_parameter_drafts_browser.py target/debug web/dist /usr/bin/chromium
python3 -B tests/worker_proposal_drafts_browser.py target/debug web/dist /usr/bin/chromium
```

最后一项让手工草稿和对话建议都从历史 Ø8、厚 4 mm 生成厚 5.75 mm 的候选，核对两份 BREP 相同且预览 ID 不同。刻意丢失已受理的手工回执时，草稿应找回自己的任务。手工请求未到达 API、同值的确认任务却成功时，刷新后该草稿应保留原版与待重试输入。另一个 Ø8.8 草稿仍能单独撤回。

### 复用公开双盘归档

已有完整测试夹具时仅运行第二条命令。首次准备需新的目录、Bambu 可执行文件和 BBL 预设，使用公开模型 A 的一次 H2C 双盘切片。夹具含合成 API 数据库与冻结引用，请放在仓库外，仅用于本机测试。

```sh
python3 -B tests/queue_review_replay.py --fixture "$FIXTURE" --prepare \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES"
python3 -B tests/queue_review_replay.py --fixture "$FIXTURE"
```

复验复制夹具到临时目录，启动不带切片器的 API，无需 Worker。生产 Web 只允许本机 GET。浏览器打开 A 的第 2 盘后，独立的测试客户端提交公开 B 作为新候选。检查原版、原盘、刷新后的层位、跨会话查看及业务表不变，另以 B 代替 A 或错盘字节验证拒绝及重试。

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

一个 API 可保存多项目、多会话，同项目只接收一个写运行。一个 Worker 仍全局串行领取任务。本地配对候选新增[只读 STEP 会话 HTTP 入口](project-sessions.md#从单实体-step-开始只读会话)，需要同版 API 与 Worker。对话中的回形针只发送附件，不调用这个转换入口。新建项目、增加会话、回看归档均不触发建模。本地候选在标题栏左上角收展[项目与会话栏](workbench-ui-ue.md#ue-12--ue-13--项目和会话)。可建空白项目，或在来源会话选定已归档的版本作为只读起点。此源码版本支持[内置方垫片首件](#本地候选--空会话首件)。双镜像没有任意文件导入或跨会话可写模型继承。已发布镜像是否具有目录 API 取决于具体发布提交。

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

用同版源码构建的 Worker 通过 Debian 的 `/usr/bin/python3` 和 `freecad-python3` 运行固定的 PartDesign 配方。普通空白会话可发送「做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米、深4毫米的矩形盲槽」。核对该消息下的预览及 FCStd 下载。无需专用启动器或模型密钥。此前发布的镜像未包含此改动。

在未启用在线模型的标签页中，空白项目可直接发送「做一个方垫片，边长40毫米，厚4毫米，中心开通孔」。按追问补「8毫米」后，Worker 才会建模。选中预览再发「把孔径改为 8.8 mm」会保留首件并生成子版。普通聊天和带文件的消息只保存。此流程使用 API 的内置配方，不需要设置下述环境变量。

启用[在线模型设置](../deploy/provider.md)时须关闭离线决策。使用离线决策时，管理员可在 API 服务中将可信离线决策程序只读挂载到固定位置，并设置 `MARKER_WORKER_INITIAL_PROJECT_DECISION` 为容器内可执行文件的绝对路径。Worker 无需该程序。离线程序用于固定方垫片首件及其单孔标注改径，需分别支持两种输入。普通本地改径与手动参数草稿无需在线模型。不提供通用自然语言模型。请用同版本 API 和 Worker。首次启动升级到 schema 23，升级前停机备份两卷。

本机验证可在构建 API、cad-agent 和 Web 后执行 `python3 tests/worker_first_message.py target/debug web/dist`。脚本使用临时目录和回环端口，分别验证旧请求省略 `local_initial` 时只保存，以及显式启用仓库离线测试决策的行为。它实际运行 Worker、CAD 和归档下载，不验证容器或前端。
