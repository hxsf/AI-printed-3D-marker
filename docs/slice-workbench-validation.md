# 工作台切片与本机待打印验收

[#31](https://github.com/hxsf/AI-printed-3D-marker/issues/31) · [切片 Viewer 规格与 UE-08](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md#查看器与可停靠控件)

对话里的「准备切片」可选归档模型、单盘或双盘，以及是否启用支撑。默认用公开样件适用的双盘摆放，盘 1 正放于 (100, 110)，盘 2 绕 X 翻转后放于 (104, 130)。切片任务出现在当前对话中，点卡片打开中心标签和右侧结果。结果显示切片器实际生效的机型、工艺、材料、构建板和逐盘统计。支撑情况来自切片器报告；支撑线条来自各盘 G-code 的支撑特征。

点「并排查看切片」可复用相邻窗格，或在只有一个窗格时开启左右分屏。各标签分别记住选盘、该盘的层位与相机。左拖平移，右拖旋转，滚轮缩放。细轨从底层累积到选中层，支持拖动、方向键、Home 和 End。切片记录的入口和窗格状态保存在当前浏览器；确认、归档和队列由 API 持久化。

「审批模型并切片」「确认此切片结果」「加入本机待打印队列」分别由用户触发。确认提交该切片凭证、3MF 和按盘排序的 G-code 摘要。本机队列支持查看健康状态、下载归档及取消待打印。设备与付费模型未接入。

## 复跑

使用独立数据目录。准备同版 Bambu Studio CLI 和 `resources/profiles/BBL`，以及 Rust、Node、Python Playwright 和 Chromium。从仓库根目录运行：

```sh
cargo build --locked --bins
target/debug/marker-api --data-dir ./data/ue08 --bind 127.0.0.1:5311 \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES"
```

在另一个终端导入仓库中的公开 A/B 风扇座，并启动 Web：

```sh
python3 web/scripts/seed-review.py --api http://127.0.0.1:5311
npm ci --prefix web
MARKER_API_URL=http://127.0.0.1:5311 npm run --prefix web dev
```

```sh
node --experimental-strip-types web/scripts/check-gcode.mjs
python3 web/scripts/check-slice-workbench.py --output /tmp/marker-ue08
```

解析断言使用 Node 22.12 或更新版本，核对顺逆圆弧坐标、行走与回抽的排除、非等距层高、累计顶点范围、支撑分类，以及不支持的命令与截断。浏览器脚本通过工作台真实提交 B 样件，并保留本机队列测试项。

| UE-08 操作 | Chromium 实测 |
| --- | --- |
| 审批并实切 B 样件，打开结果并换盘 | 两盘使用不同的归档 SHA-256。各 30 层，最大 Z 6.00 mm。翻转盘有 124 条挤出圆弧，含支撑刀路，支撑克重显示不可用。 |
| 拖动细轨、用键盘选层、同时查看两窗格 | 拖到 18 层后始终显示 `层 18 / 30`、`Z 3.60 / 6.00 mm`。同一盘分别停在 18 和 1 层，切主题、右键旋转及刷新后层位仍独立。 |
| 截留旧盘响应并切回，修改另一次下载字节 | 晚到响应未切换画面。坏档显示摘要错误并禁用确认，页面重试后恢复正确刀路。 |
| 确认、单独入队、丢失入队回执后刷新并重试 | 确认前队列为空或没有该条目；确认也未入队。服务端首次提交成功后让浏览器丢失响应，刷新后重试返回 HTTP 200 和原队列 ID。队列的盘 2 下载摘要与切片归档相同。 |

[浏览器断言结果](../web/evidence/ue08.json) · [分屏实拍](../web/evidence/ue08-split.png)
