# MVP · 带归档 Diff 的试用候选

在 [Issue #26](https://github.com/hxsf/AI-printed-3D-marker/issues/26) 的集成候选上，从 #28 的 `af7bc17` 合并 #27 的 `5fc3984`。生产 Web 源码与 #27 一致。工作台用于查看和审查已有归档差异，审批、切片确认及队列仍走原 HTTP 契约。

## 试用

从工作台对话中的「候选 · 孔深 2.4 mm」卡片点击「审查变更」。选择「删除 17.643 mm³」可在原 B 模型查看实际差异区域高亮，选择「并排精确剖面」可查看 `Y = 18 mm` 的基准 **1.80 mm** 孔壁和候选 **2.40 mm** 孔壁。预置对话由 Chromium 拾取 B 版孔壁并发送标注。公开样件的 2.1 mm 尝试在真实 CAD 构建中被替换为 2.4 mm，卡片使用胜出尝试的归档。

试用服务使用独立数据库和本任务的 Vite 5173。个人 HTTPS 入口由 Codex Cloud 登录，匿名探测返回 401。实际浏览器功能在同一服务的本机入口实测，部署时另以已配置预览的 Host 检查了同一页面与健康代理。此试用从候选卡读模型、差异和剖面，确认模型和切片、入队由自动验收用 HTTP 执行。同版候选的切片凭证与队列项留在试用数据库里。

## 从空目录复现

需要 #28 的 [CAD Agent、浏览器与 Bambu Studio 环境](mvp-integration-validation.md#在专用云复现)。从当前候选仓库根目录构建。生产 Agent 入口及 CAD 生成程序沿用 #28 的镜像构建方式。给 API、Web 选定空闲端口，启动时用 `--strictPort` 检查 5173。两个进程各用一个终端。

```sh
cargo build --locked --bins
npm ci --prefix web
npm run --prefix web build
target/debug/marker-api --data-dir ./data/trial --bind 127.0.0.1:3011 \
  --agent-image marker-agent:mvp26 --cad-python .venv/bin/python \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES"
```

```sh
MARKER_API_URL=http://127.0.0.1:3011 \
  __VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS="$TRIAL_PREVIEW_HOST" \
  web/node_modules/.bin/vite --config web/vite.config.ts --host 0.0.0.0 --port 5173 --strictPort web
```

`TRIAL_PREVIEW_HOST` 取该实例 5173 已配置的个人预览主机名，仅作用于本次 Vite 进程。API 仍绑定本机环回。仅从云机本地检查时可省略该变量。以下步骤导入公开样件、建立真实改孔候选，再从工作台根路由验证同位剖面与高亮。验收脚本随后针对同版执行一次新的实际两盘切片、确认和入队。

```sh
python3 web/scripts/seed-review.py --api http://127.0.0.1:3011
.venv/bin/python web/scripts/check-m2-workbench.py \
  --url http://127.0.0.1:5173/ --output /tmp/marker-trial-diff
.venv/bin/python tests/mvp_trial_diff.py preview \
  --source-report /tmp/marker-trial-diff/m2-workbench-browser.json \
  --output /tmp/marker-trial-diff
```

浏览器验收核对从归档下载的区域 GLB 摘要、在基准模型上的有效高亮网格，以及两个剖面用的归档 BREP 摘要和相同切面参数。HTTP 验收将同版候选的 STL 与两盘输入网格逐三角形核对，确认输出 3MF 和逐盘 G-code 后入队。重复提交返回同一队列项。 [试用及迁移实测](evidence/mvp-trial-diff.json)

## #22 独立切片库补测

用 #22 的 `d9c4e57` 原版程序生成真实两盘切片，审批公开 B 样件并确认结果。关闭旧 API，原地打开该临时数据目录。合流 schema 5 保留原审批与切片确认，重算并比较全部 **19 个归档文件**的原始字节。以相同摘要重新确认返回原记录。新消息和队列入口为空。本案例检查停机升级，执行中的切片仍按 M3 的中断契约处理。

```sh
baseline_dir=$(mktemp -d)
git worktree add --detach "$baseline_dir/web-free-slice" d9c4e57
cargo build --locked --bins --manifest-path "$baseline_dir/web-free-slice/Cargo.toml" \
  --target-dir "$baseline_dir/slice-build"
.venv/bin/python tests/mvp_trial_diff.py schema22 \
  --baseline-bin-dir "$baseline_dir/slice-build/debug" --bin-dir target/debug \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES" \
  --output /tmp/marker-trial-diff
```

验收限于公开样件、归档 Diff、固定 H2C 配置和本机待打印。任意两版实时 Diff、切片与队列 Web 操作、在线迁移、付费模型和实体打印未纳入。
