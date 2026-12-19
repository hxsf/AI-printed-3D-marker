# M1 Web 审查工作台

工作台通过现有 Rust API 加载不可变 CAD 快照。工作台支持 GLB 查看、CAD 面／边／零件拾取、文字标注和按原快照回看。支持同版 BREP 任意剖切、CAD 闭合边环和可回看的对话附件。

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
- 「剖面 → 法向 · 选面」第一下确定锚点和 CAD 法线，第二下吸附法线外一点，切面经过整条法线和该点。点到法线上可重选第二点。选线时用 CAD 拾取处的切线一次定面。也可直接「贴合表面」或「新建切面」。
- 从「当前切面」回选后可拖动手柄移动或旋转，也可单独删除。三维手柄和剖面精调会禁用无法转动切面的轴。按面／边对齐保留当前位置并锁住旋转，可在剖面控件解除对齐。
- 「打开剖面」为选中切面打开独立标签。实时精调的两条滑块从当前数值按步进增减，松手后滑块回中并保留结果。大幅调整可直接输入偏移或倾角。画布内用方向键微调偏移，按 Shift 加方向键微调倾角。平移画布、缩放、翻向仅改变观察。右侧只读导航器跟随中心焦点。归档切面仍可通过「打开剖面 归档」查看。
- 「标注 → 环选」点一条 CAD 边。唯一候选会高亮整环并添加一条默认勾选的本地草稿；共享边先显示候选，悬停或聚焦可预览。点击草稿标签可返回原快照高亮。
- 在精确剖面里打开「标注 → 轮廓」，点选一条真实截线曲线。它随当时的切面修订、显示坐标与翻向加入草稿。输入评审文字并发送时只提交勾选的附件。历史中点附件可回到原模型或打开原截线的只读回放。
- 从工具窗标题或边缘图标拖动到左、右、底部。拖分隔线改尺寸。中心标签可拖入另一组或拖到窗格边缘分屏。同一工作台保留各模型的相机、选择与草稿。

`src/workbench` 管理停靠、分屏、标签和通用查看器外框。`src/theme` 为界面和 WebGL 画布提供同一套语义变量。`src/review` 消费快照、索引、事件与标注，其状态独立于停靠与主题。

## 验证

```sh
npm run --prefix web build
cargo test --locked --all-targets
python3 tests/cad_review_http.py
python3 web/scripts/check-review.py --output /tmp/marker-workbench-evidence
python3 web/scripts/check-cad-review.py --output /tmp/marker-cad-browser
python3 web/scripts/check-cut-precision.py --url http://127.0.0.1:5173/
node --test web/scripts/check-section-geometry.mjs web/scripts/check-mesh-section.mjs  # Node 24
python3 web/scripts/check-mesh-section.py --url http://127.0.0.1:5173/ --output /tmp/marker-mesh-browser
```

浏览器回归需要 Python Playwright 和 Chromium，默认使用 `/usr/bin/chromium` 的软件 WebGL 2。它在 5173 的页面以实际指针选择公开样件并写入两条标注，运行时应使用用于测试的 API 数据目录。故障用例单独中止一次 GLB 请求，并让一次解析请求携带不存在的实体以触发 Rust API 的 422 响应。

实时剖面先显示已校验的 GLB 网格截线。拖动中的粗预览仅供观察，精确剖切使用 [实时 CAD 查询](../docs/api-contract.md#实时-cad-查询)。有网格时松手后，或键盘调整停下约 270 ms 后，浏览器请求同版精确结果，并用预览与 CAD 身份、切面 ID、修订号和参数核对结果。每个剖面在各自的显示坐标系中投影还原后的真实截线。空剖面、接触、重合和超时各有独立反馈。

网格回归使用同一套公开 A/B 样件，在浏览器拦截首个和松手后的求交请求，再恢复真实查询并点击圆边核实直径。输出逐次滑块输入到 SVG 路径变化及下一次动画帧回调的耗时。帧回调不代表显示器实际呈现时间。测试不会保存测量或发送标注。

切面编辑状态与未提交草稿保存在浏览器。用户消息和选中附件通过 API 持久化，已有单面／单边文字标注通过原 API 保存。边环及剖面轮廓随消息冻结。公开样件导入标示为回放，新提交的文字显示为用户消息。

公开样件的实测记录见[浏览器报告](evidence/browser-report.json)、[亮色工作台](evidence/workbench-light.png)、[暗色拾边与附件](evidence/workbench-dark-annotation.png)及[重启 API 后回看原标注](evidence/workbench-reopened.png)。

第二个增量见[精确 CAD 浏览器报告](evidence/cad-review-report.json)、[两张独立剖面与导航器](evidence/independent-sections.png)和[共享边候选](evidence/shared-edge-choice.png)。超时界面用单次 HTTP 504 注入验证，空剖面、重合和晚到结果使用真实 API 响应。

### 独立对话验收

使用独立工作目录并空出 5174 和 3004。先构建 Rust API 并安装 Web 依赖。在一个终端启动 Vite，在另一个终端运行浏览器验收。后者在 3004 启动 API、导入公开 A/B 样件并在同一临时数据库上重启，随后停止测试 API。它会写当前目录下忽略的样件入口配置。

```sh
MARKER_API_URL=http://127.0.0.1:3004 web/node_modules/.bin/vite --config web/vite.config.ts --host 0.0.0.0 --port 5174 --strictPort web
python3 web/scripts/check-conversation.py --output /tmp/marker-conversation-evidence
```

[对话浏览器报告](evidence/conversation-report.json)与[只读剖面回放](evidence/conversation-section-replay.png)记录失败重试、提交回执晚到、原版边环与剖面重启读回。验收注入一次发送失败，随后重试与历史读取使用真实 API。

## 样件演示 · 孔深纠偏

参照 [M2 工作台复现](../docs/m2-workbench-validation.md) 同时启用受管 Agent 和 CAD 查询。在对话回放打开「修订版 · 平底沉孔」，用「选择 → 表面」选择 (18, 18) mm 孔的内侧圆柱壁，添加并发送文字标注。展开发送后的「样件演示 · 修改孔深」。显示「正在构建」后输入新值并「提交纠偏」。候选归档后可打开 3D 和孔位精确剖面，点回历史标注可重访原 B 快照。
