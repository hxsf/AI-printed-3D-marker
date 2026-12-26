# 本机试算一个受信 FreeCAD 选区

入口只监听本机回环地址。使用同一版本的选区工具、私有宿主、启用 `pcb-inspect` 的 API 和生产 Web 包。每次启动必须显式选择一种模式。`--demo` 使用 `replay-v1`，只覆盖约定的离线对话。`--responses` 为指定项目及会话开启专用模型设置。缺少对应的选区工具或会话能力时，启动器退出。

## 准备和启动

在仓库根目录使用可信的构建产物。当前 `python3` 需能导入 CadQuery 并运行项目的 CAD 工具，系统 `/usr/bin/python3` 需能使用 FreeCAD 1.0.0、OCC 7.8.1。参考环境使用 Debian `freecad-common` 随包提供的 `/usr/share/freecad/examples/examples/PartDesignExample.FCStd`，51,794 字节，SHA-256 为 `306020ed8e32439d9e211ee474dcdd59bb95dcfc9c43bcc68771ea9c675c7c85`。固定样件模式只认这份原件。所有模式都拒绝由网页指定宿主路径、宏或聊天程序。

依赖已缓存时可离线构建。

```sh
cargo build --release --locked --offline --features pcb-inspect --bin marker-api
npm --prefix web ci --offline --no-audit --no-fund
npm --prefix web run build
```

每次使用一个新的私有空目录。离线演示使用以下命令。`--demo` 不接受访问口令和证书。

```sh
fresh="$(mktemp -d)"
python3 -B scripts/run-selected-cad.py --api-bin target/release/marker-api \
  --web-dir web/dist --work-dir "$fresh" --demo
```

只打开启动器输出的 `http://127.0.0.1:<端口>/?session=<会话>`。端口由系统选择。按 Ctrl+C 停止。引导进程、试算 API 和本地通信套接字都随各自阶段关闭。保留工作目录供核对，重复启动会拒绝非空目录。失败后也应保留已有内容，改用另一个空目录。不允许符号链接、位于 Web 发布目录内或其他用户可访问的工作目录。

## 从空白对话创建居中矩形盲槽板

私有联验使用 `--responses --create-pocket`，要求 API、宿主和 Web 都支持此入口。该开关只给新空项目的默认会话建一次根件，与文件导入、恢复及离线样件互斥。创建后可在本次活宿主选面，也可从明确选定的候选续改。重启恢复仍要求已有私有确认的候选。这里仅覆盖轴向平行、顶面居中、单矩形盲槽和毫米尺寸。

在任意检出的完整同版仓库根目录，按上节离线构建。另需 Python Playwright、系统 Chromium、OpenSSL 及 `/usr/lib/freecad/lib` 中的 FreeCAD 模块。使用以下命令即可在临时目录中生成测试口令和本机 HTTPS 替身，不需要模型 Key、输入文件、预置数据库或上一次运行的工作目录。API 会把 Python 传输代码编入二进制，合入变更后须重编。

```sh
PYTHONPATH="$PWD/tests:$PWD" OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
  python3 -Bu tests/selected_create_browser.py \
  --api-bin "${CARGO_TARGET_DIR:-target}/release/marker-api" --web-dir web/dist
```

以下是验收要求。实际结果以同一版本的完整运行记录为准。

1. 从空白发送“做一块长84毫米、宽54毫米、厚13毫米的板，顶面居中开一个长26毫米、宽18毫米的矩形盲槽。”只问槽深。回答“4 毫米”时只建一次根件。丢弃已成功的首个建根回执后重试，同号重放须返回同一记录，改文重发须拒绝。根版预览应自动打开。
2. 下载该行根件 FCStd，点真实槽底，发送“想把选中的凹槽做得更深些”，补“1.5 毫米”。审阅、私有确认并下载 5.5 mm 候选。选它续改“再深0.5mm”，再取 6 mm 候选。两步分别去料 702、234 mm³，根版保持 4 mm。
3. 另起空项目，板长宽厚 72.5 × 43.5 × 9.5 mm，槽长宽深 20.5 × 13.5 × 2.75 mm。先明确要求“不要居中，槽沿板长方向相对中心偏 3 mm”。须拒绝、保留草稿且零提案、零建模。改发居中要求，一次说全，预期体积 29,199.5625 mm³。选面再深 0.75 mm，预期剩余 28,992 mm³。
4. 浏览器上传次数、正式审批、远端作业、切片和打印队列都应为零。两件预期各一次建根，分别两次和一次候选改模。记录回环请求正文的字节数。独立检验进程另计，关闭服务后仅重开摘要匹配的浏览器下载件，在副本中再加深 0.5 mm、另存并重开。原下载件保持原摘要。

## 从本地文件重建一个矩形盲槽

启动器的 `--responses --import-pocket` 组合仅在本机空项目启用一次文件选择。默认关闭，不能配合 `--demo`。本轮限定为 FreeCAD 1.0 的一类小型原生文档，最多 32 KiB。支持一个 Body、一个 AdditiveBox、一个平行 XY 的四线段矩形草图及一个定长盲槽。额外特征、表达式、约束、脚本、自定义对象、其他坐标变换或无法核实的结构会被拒绝。

1. 只在启动器指定的空会话解锁并保存本机模型设置。选择一个受支持的 `.FCStd`，单独按发送。工作台按可识别的尺寸重建一份新副本，不保留完整工程、外观和注释。上传件不会交给 FreeCAD 打开。
2. 等待根预览，在顶视图标注槽底。发“想把选中的凹槽做得更深些”，只在追问后补充增量。步长 0.01 mm，最多加深到剩余 1 mm 底材。此限制只检查几何。
3. 通过同一请求的“查看此候选”审阅并下载 GLB、STL 和 BREP，几何索引由查看器读取。试算不改变原版，不发起正式审批、切片或排队。`receipt.json` 记录启动时的空项目，导入结果以会话的 `selected_root` 为准。
4. 如果这份候选已有原生归档，点该行「确认此候选」。看到「已选定（私有）」后再点「下载 FCStd」。文件名中的 UUID 对应该次试算请求。用 FreeCAD 打开后，检查 Body 中的 Pocket 长度。若要手工改动，请在单独副本上另存。原始上传件、根预览和这份候选是不同的文件。固定样件和历史上没有原生归档的候选仍只提供审阅资产。
5. 刷新后，从原会话的消息找回同一行。需要时在「模型设置」中用工作台访问口令解锁。本机取件不依赖模型 Key。没有可核对的文件或选定回执时，请停止取件，勿用原版预览的同名文件替代。

以下联合检查自行创建两个同名、内部分别命名的合成档及临时口令、CA 和回环 HTTPS 替身。它从正常浏览器入口开始，要求同一份 API 和 Web 实现完整导入能力。下节的固定样件应答不用于这个检查。

```sh
python3 -B tests/selected_import_browser.py \
  --api-bin "${CARGO_TARGET_DIR:-target}/release/marker-api" --web-dir web/dist
```

| 检查 | 第一档 | 第二档 |
| --- | --- | --- |
| 料块长宽厚 mm | 80 × 50 × 12 | 66 × 42 × 9 |
| 增量 mm | 2 | 1.5 |
| 槽深 mm | 4 → 6 | 3.25 → 4.75 |
| 余厚 mm | 8 → 6 | 5.75 → 4.25 |
| 预期去料 mm³ | 800 | 342 |

检查下载摘要、视图切换、槽中心余厚及双向差集，在宿主另行重开子件。每档应只建根一次、只调用两次本机提案、只生成一次候选。重放导入和已受理的补答不得重复执行。测试读回进程与产品重算分别统计。该命令不能验证在线模型质量。

要覆盖原生交付，请单独运行以下检查。它从普通发送开始，在真实 Chromium 中审阅、私有确认并下载，关闭生产者后只复制 API 数据目录，再以新口令和空白浏览器上下文恢复同一候选。独立 FreeCAD 只打开与受信子件摘要一致的下载副本，另存时再加深 0.5 mm。两档重开后应为 6.5 和 5.25 mm，交付文件保持 6 和 4.75 mm。

```sh
python3 -B tests/selected_native_browser.py \
  --api-bin "${CARGO_TARGET_DIR:-target}/release/marker-api" --web-dir web/dist
```

`tests/selected_import_api.py` 在受控宿主接单、尚未交回原生结果时轮询同一会话。启动器和模型设置仍须识别本机连接，导入名额保持关闭。断线或结算失败后，重新启动也不能重派未定请求。该检查只验证接口与状态，真实几何由上面的双文件检查核对。

### 关闭宿主后取回同一候选

先停止原本机进程，保留整个 `data/`。从原工作目录的 `receipt.json` 读取 `project_id` 和 `session_id` 作为下面的 `project`、`sid`。将 `data_copy` 指向停机后的完整数据目录副本，`access` 指向 Web 目录外的本机口令文件（权限 0600，至少 32 位随机可见 ASCII 字符）。可以更换工作台口令。无需复制 `trials/`、`producer/` 或模型设置。

在同版代码的仓库根目录运行以下命令。此命令只启动取件 API。

```sh
MARKER_PCB_TRIAL_PROJECT_ID="${project:?}" \
MARKER_PCB_TRIAL_TRANSPORT=history-v1 \
MARKER_SELECTED_IMPORT=rect-pocket-v1 \
MARKER_SELECTED_AGENT_MODE=responses-v1 \
MARKER_SELECTED_AGENT_SESSION_ID="${sid:?}" \
MARKER_PROVIDER_ACCESS_FILE="${access:?}" \
"${CARGO_TARGET_DIR:-target}/release/marker-api" --single-worker --bind 127.0.0.1:0 \
  --cad-python "$(command -v python3)" --web-dir web/dist --data-dir "${data_copy:?}"
```

在 `LISTENING` 显示的回环地址后附加回执的 `workbench_path`，进入同一会话，点「模型设置」解锁本机取件。只有已归档且仍与当前根版匹配的原生候选可在选定后下载。这里的 `responses-v1` 限定口令与会话范围，历史模式不能发起新试算、导入或从候选续改。按 Ctrl+C 关闭。

### 选定候选后再加深一步

仅当生产 API、受信宿主和 Web 都支持续改时使用。新建会话时给 `--responses --import-pocket` 加 `--continue-pocket`。默认不启用。启动会打印一个本机地址，模型设置仍需手动解锁和配置。

1. 在 4 mm 根件上标注槽底，按追问补 2 mm。核对 6 mm 候选，点「确认此候选」。即使列表里已有较新的 5.5 mm 候选，也要在 6 mm 那行点「从此候选续改」。
2. 发送“再深一点”。收到“请补充槽的加深量（毫米）。”后，核对输入区的“正在补答”、槽深 6 mm 和父请求短号。这一步不会建模。回答“1 mm”后应得到 7 mm 的独立候选。也可以一开始就发送完整指令“再深1mm”。
3. 等待补答时，如果查看或改选 5.5 mm 候选，草稿会保留。此时单发“1 mm”会提示选回原候选。请在 6 mm 那行点「从此候选续改」，或在原追问处点「补答此试算」，核对来源后再发送。若想改 5.5 mm 那件，明确选中它并发送完整指令“再深1mm”，应得到 6.5 mm。旧追问随新消息受理而失效。
4. 确认 7 mm 候选，再在同一行点「从此候选续改」。发送“再深一些”，按追问答“0.5 mm”。新候选应为 7.5 mm，本步加深 0.5 mm，相对 4 mm 根件累计加深 3.5 mm。12 mm 厚的料块还剩 4.5 mm 底材。
5. 每个新结果都要单独确认才能下载或继续修改。根件为第 0 代，每条分支最多 8 代，底材至少保留 1 mm。第 8 代仍可确认和下载。

要在原宿主退出后续改，先停止所有访问该数据目录的服务。沿用上节的项目和会话标识、访问口令文件及停机后完整的私有数据目录。只使用自己受信的工作台数据，切勿传入外来数据库、下载的文档或上传目录。无需旧宿主文件。本次续改仍写入 `data_copy` 中的原会话，新的 `--work-dir` 只存启动回执和宿主输出。

```sh
python3 -B scripts/run-selected-cad.py --api-bin "${CARGO_TARGET_DIR:-target}/release/marker-api" \
  --web-dir web/dist --work-dir "$(mktemp -d)" --responses \
  --resume-pocket "${data_copy:?}" --project-id "${project:?}" --session-id "${sid:?}" \
  --provider-access-file "${access:?}"
```

打开启动器给出的原会话地址，重新解锁和配置模型，按槽深和请求短号选回要改的那一行。恢复模式只接受指定候选的续改。若追问时的模型设置已更换或服务已重启，请重新选择父件并发起新问题。若只是发送后未收到回执，先用「重试上次发送」保留原提交号，或从历史找回已受理的请求。仅取件请用上节的历史模式。

以下验收脚本自备本机 HTTPS 替身与合成凭据，使用真实浏览器和 FreeCAD。首件移走旧宿主后分别检查追问、重启换代、切换来源停发、选回补答和兄弟件的新指令。从 6 mm 和 5.5 mm 加深 1 mm 各去料 400 mm³。再次冷启后取回较早的 7 mm 候选，补答 0.5 mm 得到 7.5 mm，独立核验新增去料 200 mm³。第二件在活宿主上从 4.75 mm 加深到 5.75 mm，去料 228 mm³。脚本按回环端收到的 HTTP 正文字节计数，另核对投影、编辑、重放、父子独立取件和独立复开。

```sh
python3 -B tests/selected_continuation_browser.py \
  --api-bin "${CARGO_TARGET_DIR:-target}/release/marker-api" --web-dir web/dist
```

## 用本机 HTTPS 替身检查模型设置

先安装项目测试依赖、OpenSSL、Chromium 和 Playwright。以下两条命令使用合成数据，无需任何现有凭据。

```sh
node tests/selected_local_state.cjs
python3 -B tests/selected_local_responses.py \
  --api-bin "${CARGO_TARGET_DIR:-target}/release/marker-api" --web-dir web/dist
```

第一条检查实际发送函数，模拟状态与回执。第二条检查启动参数、临时文件权限和两阶段环境。它用真实 FreeCAD 制备受信原版并导入，刻意隐藏会话能力以验证拒绝启动和关闭端口。另起的普通空项目对照通过浏览器「模型设置」和「发送消息」向临时 HTTPS 服务发出一次请求，由替身回答。这个对照不执行选区编辑，也不验证外部服务的理解质量或计费。

手动试用选区前，确认 API、决策客户端与生产 Web 均来自同一版本。以下命令只使用现有回环夹具、一次性访问口令和合成 Key。保留终端直到试用结束。替身只按预定的两轮公开文字应答。

```sh
umask 077
export WORK_DIR="$(mktemp -d)"
PYTHONPATH=tests python3 -B - <<'PY'
import os, secrets, subprocess, sys
from pathlib import Path
from tempfile import TemporaryDirectory
from selected_responses_wire import loopback

api = Path(os.environ.get("CARGO_TARGET_DIR", "target")) / "release/marker-api"

def respond(data, schema, waiting, release):
    if data.get("schema") == "selected-cad-input/v1":
        if data["pending"] is None and data["text"] == "想把选中的凹槽做得更深些":
            return dict(kind="ask", missing=["operand_mm"])
        if data["pending"] == ["operand_mm"] and data["text"] == "2 毫米":
            return dict(kind="edit", selection_id=data["selection_id"], driver_id="Pocket.Length",
                        op="add", operand_mm=2)
    return dict(kind="reject", reason="unsupported_request")

with TemporaryDirectory() as folder, loopback(Path(folder), respond) as (endpoint, calls, _, _):
    access = Path(folder) / "access"
    access.write_text(secrets.token_urlsafe(32))
    print("模拟服务地址", endpoint + "/a/v1", flush=True)
    print("临时工作台口令文件", access, flush=True)
    subprocess.run([sys.executable, "-B", "scripts/run-selected-cad.py", "--api-bin", api,
        "--web-dir", "web/dist", "--work-dir", os.environ["WORK_DIR"], "--responses",
        "--provider-access-file", access, "--provider-ca-file", Path(folder) / "fixture.crt"], check=True)
PY
```

访问文件需属于当前用户，权限 `0600`，文件最多 256 字节，口令至少 32 个可见 ASCII 字符。可选 `--provider-ca-file` 只传入受信的 PEM CA 证书。两者均放在 Web 目录之外，不接受符号链接。不要使用私钥文件或真实服务 Key。引导进程不接收模型配置。导入成功后，仅绑定导入回执的第二个进程获得文件路径。工作台 HTTP 只在 `127.0.0.1` 上使用，不转发给局域网。

1. 打开启动器给出的会话链接，在「模型设置」中使用本机私有文件里的临时工作台口令解锁。专用地址初始为空。填写上面打印的模拟服务地址、模型 ID `demo` 和合成 Key `fixture-only`。点击「保存设置」。已保存的 Key 不会回显，同地址留空保留，输入新值替换，更改地址需重新输入。点击「清除 Key」撤销配置。
2. 按下节步骤打开原版并标注槽底。首句使用“想把选中的凹槽做得更深些”，追问后补“2 毫米”。本轮文字、待补项、选区编号、可调参数、方向和范围会交给模型服务。原档、面坐标、源提交和会话身份留在本机。其他服务可能计费。本例只连接本机替身。
3. 浏览器只在当前标签页内存中保存口令。刷新或新开标签页后，如果配置仍在，只需重新解锁。选区授权不能用于其他会话、普通首件或参数提案。再次保存会更换版本。更改或清除后，原追问和旧提交不能借用新设置。请核对历史，重新选中原版并主动发起新请求。
4. 连接中断时先查看历史。已找到的同号回执会核对内容，未找到时「重试上次发送」沿用原提交号、正文、选区和设置版本。收到明确拒绝后保留草稿，再点「发送消息」发起新提交。服务报告已尝试但结果未知时，重试只查询原提交。此时编辑正文再发送会发起新请求，可能重复计费。客户端不会自动补发。

## 固定样件从空项目到候选

1. 启动器先用无试算能力的单工作进程 API，通过 `POST /v1/projects` 建立空项目及默认会话。它沿用 `web/scripts/seed-multipart.py` 的 HTTP 导入流程，创建一次尝试并归档一份原版。原生文件和源码声明作为数据归档。
2. 启动器核对项目成员、默认会话、源版本和清单，关闭引导进程，再把同一数据目录交给仅绑定该项目的本机宿主。持久化的 `receipt.json` 记录归档结果，包含项目、会话、尝试、API 预览、源提交、输入修订、原生 CAD 身份和摘要。它不代表当前服务在线。原件副本在 `producer/base`，API 数据在 `data`，试算产物在 `trials`。
3. 从历史打开 `partdesign-v1` 原版，在顶视图标注目标槽底。勾选这一处已保存的面标注并普通发送“这个槽再深一点”。应只追问“请补充槽的加深量（毫米）。” 保持同一原版可见，下一条输入“2 毫米”，无需重复附上标注。客户端保留原版、源提交、修订、项目及清单，补答通过 `reply_to` 关联追问。面编号只用于定位，实际测量由受信工具复核。
4. 响应丢失时用“重试上次发送”。重试沿用冻结的提交号和请求体。若换了项目、会话、原版、修订或本机宿主离线，先核对原目标。已过期的提交不能自动改投新版本。
5. 成功候选应显示槽深、槽底 Z 和去料体积。这个演示只允许从 15 mm 原件加深至不超过 17 mm，步长为 0.01 mm。候选为只读对象，私有确认不会替换原版、发起正式审批、切片或排队。历史模式下，工作台只提供第三件已登记候选的查看和下载。本机启动器不会自行恢复旧目录。

## 选区模型设置的联合验收

```sh
python3 -B tests/selected_responses_browser.py \
  --api-bin "${CARGO_TARGET_DIR:-target}/release/marker-api" --web-dir web/dist
```

该命令自动创建临时口令、测试 CA 和本机 HTTPS 替身。普通发送、设置、精确投影、受信 FreeCAD 编辑、下载与审阅均走实际路径。首轮只问加深量。补答 2 毫米后丢弃已受理的响应，切换模型地址并从历史恢复。还检查后端同体重放、错误增量、认证失败、实际超时和清除设置。超时对照会等待约 20 秒。模型理解质量、外部服务兼容性与计费不在本机验收范围内。

若已有上述手动试用的可信原档，可另用新的临时数据库验证同项目的另一会话、缺少授权头、并发发送和切换配置。该命令复核已知原档的摘要，只做 BREP 投影和一次本机 HTTPS 请求，不执行原生编辑。

```sh
python3 -B tests/selected_responses_scope.py \
  --bin-dir "${CARGO_TARGET_DIR:-target}/release" --web-dir web/dist \
  --base-dir "$WORK_DIR/producer/base"
```

## 离线演示的联合验收

在仓库根目录使用生产 Web、带 `pcb-inspect` 的同版本 API 和系统 Chromium。测试还使用 Playwright、Pillow 与 CadQuery 的 OCP 绑定。使用了自定义 `CARGO_TARGET_DIR` 时，启动器的 `--api-bin` 也需要指向相应的 release 文件。

```sh
python3 -B tests/selected_agent_browser.py \
  --api-bin "${CARGO_TARGET_DIR:-target}/release/marker-api" --web-dir web/dist
```

[联合脚本](../tests/selected_agent_browser.py)从上面的实际 `--demo` 命令启动新目录。浏览器只向该次回环服务发请求。第二次发送已获 201 后，测试丢弃一次响应，点击“重试上次发送”，检查 200 与原回执逐项一致。计算完成后再重放一次，核对请求、文件摘要、调用计数与原版均保持不变。退出后检查回环端口关闭。

| 环节 | 此用例应观察到的次数 |
| --- | --- |
| 启动导入 | 原件检查、FreeCAD 进程与重算各 1 次，正式预览 1 份 |
| 首句 | API 投影与离线提案各 1 次，无宿主编辑 |
| 补答 | API 再投影 1 次，离线提案 1 次。宿主经 API 复查保存的面 1 次，原生选区在映射和持锁后各解析 1 次 |
| 候选 | 1 次编辑、1 个 FreeCAD 进程，原件、改值和重开各重算 1 次。独立几何核验 1 次 |
| 两次重放 | 只返回已有消息，以上阶段新增调用为零 |
| 在线模型 | 0 次 |

`selected-agent` 和 `selected-native` 是本机标准错误流中的分阶段计数依据。前者记录提交号、请求号、阶段、结果和次数，后者按实际宿主入口及重算记录。两个来源分开统计。每次新演示会产生新的项目、请求、候选和清单摘要，重试必须保留本次的身份。

从同一请求下载 GLB、STL、BREP 和几何索引。查看器打开 GLB 后切换到顶视图，Open CASCADE 读取二进制 STL。用下载的 BREP 与原版作双向差集，预计仅去除约 3266.57463 mm³。以 X=Y=0 的竖线穿过实体，剩余材料应从 85 变为 83 mm。以实际 CAD 为准。固定 Pad、后续槽和贯穿切除均须保持，原版与正式审批不变。

## 分开核验

```sh
node tests/selected_local_state.cjs
python3 -B tests/selected_local.py --api-bin target/release/marker-api --web-dir web/dist
python3 -B tests/selected_local_browser.py --api-bin target/release/marker-api \
  --web-dir web/dist --root-dir "$fixture"
```

- 状态测试用合成输入核对真实的发送函数、会话、视图、追问和冻结重试边界。
- `selected_local.py` 显式注入现有 R1 工具与原有本机宿主。走真实 HTTP 项目导入、Chromium 普通发送、FreeCAD 编辑、丢响应重试、候选查看和下载。此路径不验证第三件决策。
- `selected_local_browser.py` 的 `fixture` 是交接附录二在仓库外生成、含 `base/snapshot` 与 `base/source` 的可信目录。只接受清单 SHA-256 为 `e51c3a30159cf083b9e9efa7ef1c45ba420d058d6569ab05f995ca77fc1a8107` 的参考根档。项目、归档、Chromium 标注和精确 BREP 投影均为实际调用。试算能力、消息、状态与确认使用受控响应，仅核对发送契约、文案、下载链接和重试，不验证第三件候选资产的可加载性。
- 第三件从空项目到子件的结论以联合验收为准。单实体索引省略 `parts` 时，查看器从身份中派生唯一的 `Body`。显式声明的多零件清单仍须包含至少两个互异、区别于装配根的零件 ID。
