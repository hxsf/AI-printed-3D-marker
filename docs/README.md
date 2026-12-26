# 项目文档

- [MVP 范围与架构](mvp.md)：已确认的边界、验收重点和待决问题。
- [路线图](../ROADMAP.md)：里程碑、验收目标和进展。每个里程碑只保留能独立验证的结果与必要依赖。

后续实现规格、决策记录和验收说明放在这里，并在本索引或路线图中链接；不在多个文件复制同一份清单。

- [受管 CAD 对话与工具粒度](agent-tools.md#受管对话的工具粒度)说明如何对齐用户的当前选区和模型可读取的事实，以及如何在 `ask` 补答后继续。完整[工具契约](agent-tools.md)记录各工具的输入、输出、失败和实现状态。
- [CAD Agent 决策与工具](agent-runtime.md)记录实际上下文、提示词设计、工具断点和正式发布边界。
- [API / Agent 架构图](architecture.md)：状态所有权、进程和目录边界。
- [状态机](state-machines.md)：会话、执行、候选、切片确认和待打印队列。
- [API 契约与验证](api-contract.md)：SQLite 持久化、预览读取、标注引用和 HTTP 验收。
- [MVP 归档 Diff 试用](mvp-trial-diff.md)记录候选卡、双盘切片和 #22 旧库停机升级。
- [手调参数与测量合流验收](parameter-measurement-integration.md)记录同一 B 样件的新旧尺寸和原队列读回。
- [MVP 同版全链路验收](mvp-integration-validation.md)记录浏览器标注、真实 CAD、双盘切片、入队与两线旧库升级。
- [M4 本机待打印队列验收](m4-queue-validation.md)记录并发入队、重启下载、取消历史和归档错误。
- [M3 H2C 切片与确认验收](m3-slice-validation.md)记录真实多盘作业、配置与产物追溯。
- [M2 受管理 Agent](managed-agent-validation.md)记录 rootless Docker、目录和进程隔离以及自动接替。
- [M2 Agent 恢复验收](m2-agent-validation.md)记录真实 CAD 编辑、迟到拒绝和进程接替。
- [M1 集成验证](m1-integration-validation.md)：样件重建、HTTP、浏览器复跑步骤及验收边界。
- [CAD 样件与预览](cad-samples.md)：可复跑的真实模型、同位置剖面、版本化引用与内核差异定位。
- [从本机空项目试用 FreeCAD 槽底编辑](selected-cad-local.md)介绍受信导入、两轮普通消息、离线决策、真实原生重算和独立候选下载。
- [FreeCAD 选区与局部预览原型](freecad-pcb.md)用合成 PCB 和 R1 验证选面、明确父件的续改、局部加高、无宿主恢复和私有确认。
- [CAD 查询与 HTTP 验收](cad-review-geometry.md)涵盖精确剖面、拾取方向、边环和 A/B 重启复现。
- [模型预览与审查](model-review.md)：必备 3D 产物、增量补充、版本对比和正式交付。
- [会话续接与模型 Git 分叉](session-and-forks.md)：续接与分叉的区别、数据边界和验收场景；本阶段不做合并。
- [Web 审查交接](web-review-handoff.md)：首个可演示增量、真剖面用例和依赖。
- [剖面工具交互](section-interaction.md)：法向、参照对齐、多切面与精调。
- [对话与标注附件](chat-and-annotation.md)：三档操作详情、标注工具与消息附件。
