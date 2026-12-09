# 参数、测量与归档切片合流

[合流 #41](https://github.com/hxsf/AI-printed-3D-marker/pull/41) 继续接入 [参数面板 #39 的固定头](https://github.com/hxsf/AI-printed-3D-marker/commit/7057193fc0b9c10412ffcb68b5a153208a82e192)，沿用 [参数和查看器 UI / UE 规格](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md)。

参数草稿的标签、相机和切面坐标跨成功版本保留。模型、精确剖面、导航器与测量使用当前已应用的归档 ID。旧版本的临时测量和迟到响应不能进入新版。右侧参数窗提供「准备已应用版本切片」，把当前已应用的归档 ID 交给现有切片表单。审批、确认、入队仍是独立操作。

| 用例 | 实跑范围 |
| --- | --- |
| UE-07 · 本轮 | 公开 A 无编辑字段。公开 B 先冻结真实双盘切片与队列，再由参数草稿输入 2.10 mm，待真实 CAD 导出 STEP 后改为 2.40 mm。胜出后模型、同位剖面、导航器和测量读取同一归档版本，切面位置、相机和翻向保留。模拟延迟递送旧执行状态及原版真实圆径回复。越界不发写请求，失败及自动接替继续使用已应用版本。 |
| UE-03/04 · 合流交叉验证 | 保留原 B 历史原生引用。候选顶面圆径为 Ø7.00 mm，Y=18 mm 截线两端点距离为 2.40 mm，两者使用胜出归档。前一版本的临时测量在应用新版本时清除。 |
| UE-08 · 同版双盘 | 从右侧参数窗口预选胜出 ID，审批及实切 H2C 双盘，逐盘重播已核对摘要的 G-code，然后确认并另行入队。审批的 manifest 和 STL 摘要、两盘 G-code 与正式 3MF 摘要、确认与队列条目同版绑定。前一版的历史、标注、切片及队列保留，19 份冻结文件摘要不变。 |
| 既有范围 | 全套 UE-01～04、UE-05/06、UE-08 的细轨分屏、迟到盘文件、坏字节、幂等重试与 API 重启场景见 [#41 合流验收](web-mvp-integration-validation.md)。 |

本轮使用公开 A/B、确定性 CAD Agent、Bambu Studio 本机 CLI 和本机队列。旧库迁移、单机部署 #40、付费模型及设备连接未在本轮验收。

## 复跑

使用 [参数验收的隔离 API 和同步点镜像](parameter-workbench-validation.md#复跑)。脚本用 Chromium 在同一测试会话创建原 B 与胜出候选两条真实队列记录。测试副本使用 acceptance 镜像；试用服务使用发行镜像。

```sh
python3 web/scripts/check-parameter-workbench.py \
  --data-dir ./data/ue07 --output /tmp/marker-web-mvp-parameter-evidence
```

[浏览器实测报告](../web/evidence/mvp-parameters/parameter-to-queue.json) · [胜出草稿与测量](../web/evidence/mvp-parameters/ue07-draft.png) · [胜出候选的 H2C 与队列](../web/evidence/mvp-parameters/ue07-winner-queue.png)

## 离线刀路回归

按 [Bambu Studio 02.09.02.62 的 G-code 定位与移动分类](https://github.com/bambulab/BambuStudio/blob/v02.09.02.62/src/libslic3r/GCode/GCodeProcessor.cpp#L4195-L4229)，直线沉积需要 XY 位移，G91 的全局相对模式或 M83 的挤出相对模式均使 E 采用增量。合成断言覆盖只升 Z 的正 E、M82 下 G91 的正 E、切回 G90 后的累计量，以及端点未移动的完整 G2/G3。问题来自合成离线用例。

修正后 Chromium 打开前一阶段已经归档的原 B 和 2.40 mm 候选，逐一回放共四盘的原始 G-code。各盘摘要、层号、真实 Z 和可见刀路通过断言。[原归档回放记录](../web/evidence/mvp-parameters/h2c-replay.json)
