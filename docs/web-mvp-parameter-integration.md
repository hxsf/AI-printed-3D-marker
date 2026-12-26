# 参数、测量与归档切片合流

> 历史记录。以下结果限于当时的版本和环境。当前入口见[工作台部署](single-host-deployment.md)及[API 契约](api-contract.md)。

#41 记录了参数草稿、测量及归档刀路之间的绑定。

[浏览器实测报告](../web/evidence/mvp-parameters/parameter-to-queue.json) · [胜出草稿与测量](../web/evidence/mvp-parameters/ue07-draft.png) · [胜出候选的 H2C 与队列](../web/evidence/mvp-parameters/ue07-winner-queue.png)

按 [Bambu Studio 02.09.02.62 的 G-code 定位与移动分类](https://github.com/bambulab/BambuStudio/blob/v02.09.02.62/src/libslic3r/GCode/GCodeProcessor.cpp#L4195-L4229)，直线沉积需要 XY 位移，G91 的全局相对模式或 M83 的挤出相对模式均使 E 采用增量。合成断言覆盖只升 Z 的正 E、M82 下 G91 的正 E、切回 G90 后的累计量，以及端点未移动的完整 G2/G3。问题来自合成离线用例。

修正后 Chromium 打开前一阶段已经归档的原 B 和 2.40 mm 候选，逐一回放共四盘的原始 G-code。各盘摘要、层号、真实 Z 和可见刀路通过断言。[原归档回放记录](../web/evidence/mvp-parameters/h2c-replay.json)
