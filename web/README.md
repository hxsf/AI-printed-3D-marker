# M1 Web 审查工作台

工作台通过现有 Rust API 加载不可变 CAD 快照。工作台支持 GLB 查看、CAD 面／边／零件拾取、文字标注和按原快照回看。第二个增量增加同版 BREP 任意剖切和 CAD 闭合边环。

## 启动

从仓库根目录运行。需要 Node.js 20.19+ 或 22.12+、Python 3 和现有 Rust 构建环境。精确剖切、法向和边环查询需要安装 CAD 依赖。

```sh
cargo build --locked --bins
python3 -m venv .venv
.venv/bin/python -m pip install -r cad_samples/requirements.txt
target/debug/marker-api --data-dir ./data/workbench --bind 127.0.0.1:3000 --cad-python .venv/bin/python
```

在另一个终端载入仓库的公开 A/B 样件并启动 5173。

```sh
python3 web/scripts/seed-review.py
npm ci --prefix web
npm run --prefix web dev
```

打开 `http://localhost:5173/`。保持 API 数据目录可在 API 重启后回读标注。载入脚本将会话入口写入本地忽略的 `web/public/workbench-sessions.json`，重复运行会复用已成功载入的样件。也可以用 `/?session=<API 会话 ID>` 打开现有会话。API 使用其他端口时同时调整载入脚本的 `--api` 和 Vite 的 `MARKER_API_URL`。模型和总览使用浏览器的 WebGL 2。使用云环境的 HTTP 预览时，可通过 `__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS` 传入该预览的完整主机名。

## 审查操作

- 从对话预览卡或项目版本历史打开模型。公共工具栏「选择」切换表面、边和零件。选择结果的几何 ID 和坐标显示在窗格底部。
- 从「标注 → 文字」为当前选择写入标注，也可以通过「标注 → 面／线」拾取后直接编辑。保存后附件自动进入原会话的本地草稿。右侧「添加控件 → 已保存标注」从 API 读取聚焦预览的标注，点击会回到原模型与几何。
- 从公共工具栏「剖面」贴合表面、拾取法向或新建切面。两次选面先取法向、再定锚点。选择边时用 CAD 拾取处的切线。已有切面可用三维手柄移动、转向，或按面／边对齐；对齐保留当前位置并锁住旋转，剖面控件可解除对齐。
- 「打开剖面」为该切面打开一个标签。新建另一张切面即可并排对照。剖面控件支持偏移、角度和步进；画布内用方向键微调偏移，按 Shift 加方向键微调角度。移动、缩放、翻向仅改变观察。右侧只读导航器跟随中心焦点。归档切面仍可通过「打开剖面 归档」查看。
- 「标注 → 环选」点一条 CAD 边。唯一候选会高亮整环并添加一条默认勾选的本地草稿；共享边先显示候选，悬停或聚焦可预览。点击草稿标签可返回原快照高亮。
- 从工具窗标题或边缘图标拖动到左、右、底部。拖分隔线改尺寸。中心标签可拖入另一组或拖到窗格边缘分屏。同一工作台保留各模型的相机、选择与草稿。

`src/workbench` 管理停靠、分屏、标签和通用查看器外框。`src/theme` 为界面和 WebGL 画布提供同一套语义变量。`src/review` 消费快照、索引、事件与标注，其状态独立于停靠与主题。

## 验证

```sh
npm run --prefix web build
cargo test --locked --all-targets
python3 tests/cad_review_http.py
python3 web/scripts/check-review.py --output /tmp/marker-workbench-evidence
python3 web/scripts/check-cad-review.py --output /tmp/marker-cad-browser
```

浏览器回归需要 Python Playwright 和 Chromium，默认使用 `/usr/bin/chromium` 的软件 WebGL 2。它在 5173 的页面以实际指针选择公开样件并写入两条标注，运行时应使用用于测试的 API 数据目录。故障用例单独中止一次 GLB 请求，并让一次解析请求携带不存在的实体以触发 Rust API 的 422 响应。

精确剖切使用 [实时 CAD 查询](../docs/api-contract.md#实时-cad-查询)。3D 先更新切面，浏览器停下约 270 ms 后求交，并用预览与 CAD 身份、切面 ID、修订号和参数核对结果。每个剖面在各自的显示坐标系中投影还原后的真实截线。空剖面、接触、重合和超时各有独立反馈。

切面编辑状态、边环草稿和草稿勾选状态保存在当前浏览器。已有单面／单边文字标注仍通过原 API 保存。消息提交与回执、服务端边环标注、剖面轮廓标注及其历史回放等待相应契约。对话时间线呈现既有 API 记录，公开样件导入标示为回放。

公开样件的实测记录见[浏览器报告](evidence/browser-report.json)、[亮色工作台](evidence/workbench-light.png)、[暗色拾边与附件](evidence/workbench-dark-annotation.png)及[重启 API 后回看原标注](evidence/workbench-reopened.png)。

第二个增量见[精确 CAD 浏览器报告](evidence/cad-review-report.json)、[两张独立剖面与导航器](evidence/independent-sections.png)和[共享边候选](evidence/shared-edge-choice.png)。超时界面用单次 HTTP 504 注入验证，空剖面、重合和晚到结果使用真实 API 响应。
