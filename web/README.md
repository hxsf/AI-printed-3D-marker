# M1 Web 审查工作台

工作台通过现有 Rust API 加载不可变 CAD 快照。首个增量覆盖 GLB 查看、CAD 面／边／零件拾取、文字标注与按原快照回看，以及已归档 CAD 剖面的只读查看。

## 启动

从仓库根目录运行。需要 Node.js 20.19+ 或 22.12+、Python 3 和现有 Rust 构建环境。

```sh
cargo build --locked --bins
target/debug/marker-api --data-dir ./data/workbench --bind 127.0.0.1:3000
```

在另一个终端载入仓库的公开 A/B 样件并启动 5173。

```sh
python3 web/scripts/seed-review.py
npm ci --prefix web
npm run --prefix web dev
```

打开 `http://localhost:5173/`。保持 API 数据目录可在 API 重启后回读标注。载入脚本将会话入口写入本地忽略的 `web/public/workbench-sessions.json`，重复运行会复用已成功载入的样件。也可以用 `/?session=<API 会话 ID>` 打开现有会话。API 使用其他端口时同时调整载入脚本的 `--api` 和 Vite 的 `MARKER_API_URL`。模型和总览使用浏览器的 WebGL 2。

## 审查操作

- 从对话预览卡或项目版本历史打开模型。公共工具栏「选择」切换表面、边和零件。选择结果的几何 ID 和坐标显示在窗格底部。
- 从「标注 → 文字」为当前选择写入标注，也可以通过「标注 → 面／线」拾取后直接编辑。保存后附件自动进入原会话的本地草稿。右侧「添加控件 → 已保存标注」从 API 读取聚焦预览的标注，点击会回到原模型与几何。
- 从「剖面 → 打开剖面」打开当前快照的归档剖面。视图允许缩放、平移、翻向。标签与视角固定在各自快照上。
- 从工具窗标题或边缘图标拖动到左、右、底部。拖分隔线改尺寸。中心标签可拖入另一组或拖到窗格边缘分屏。同一工作台保留各模型的相机、选择与草稿。

`src/workbench` 管理停靠、分屏、标签和通用查看器外框。`src/theme` 为界面和 WebGL 画布提供同一套语义变量。`src/review` 消费快照、索引、事件与标注，其状态独立于停靠与主题。

## 验证

```sh
npm run --prefix web build
cargo test --locked --all-targets
python3 web/scripts/check-review.py --output /tmp/marker-workbench-evidence
```

浏览器回归需要 Python Playwright 和 Chromium，默认使用 `/usr/bin/chromium` 的软件 WebGL 2。它在 5173 的页面以实际指针选择公开样件并写入两条标注，运行时应使用用于测试的 API 数据目录。故障用例单独中止一次 GLB 请求，并让一次解析请求携带不存在的实体以触发 Rust API 的 422 响应。

下一增量包括 BREP 任意剖面、连续显示坐标下的剖面微调、CAD 边环、其余圈画工具和消息发送回执。对话时间线呈现既有 API 记录，公开 fixture 导入标示为回放。

公开样件的实测记录见[浏览器报告](evidence/browser-report.json)、[亮色工作台](evidence/workbench-light.png)、[暗色拾边与附件](evidence/workbench-dark-annotation.png)及[重启 API 后回看原标注](evidence/workbench-reopened.png)。
