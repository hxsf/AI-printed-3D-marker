# 项目文档

- [MVP 范围与架构](mvp.md)：已确认的边界、验收重点和待决问题。
- [路线图](../ROADMAP.md)：里程碑、验收目标和进展。每个里程碑只保留能独立验证的结果与必要依赖。

后续实现规格、决策记录和验收说明放在这里，并在本索引或路线图中链接；不在多个文件复制同一份清单。

- [Agent 工具契约](agent-tools.md)记录每个工具的输入、输出、失败和实现状态。
- [首次 CAD 建模验收](source-project-validation.md)从空会话创建项目并验证下一版的 Git 继承和精确剖面。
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
- [192 孔托框的预览网格公差对照](cad-mesh-tolerance-benchmark.md)记录实测几何误差、导出字节和真实归档结果。
- [同 BREP 的 GLB 索引与按需边线试验](cad-preview-indexed-benchmark.md)记录三种编码的字节、时间与拾取一致性。
- [复杂单件的源码编辑尺度基准](cad-source-scale-benchmark.md)记录托框补丁、分段计时、资产字节和 HTTP 边界。
- [CAD 样件与预览](cad-samples.md)：可复跑的真实模型、同位置剖面、版本化引用与内核差异定位。
- [CAD 查询与 HTTP 验收](cad-review-geometry.md)涵盖精确剖面、拾取方向、边环和 A/B 重启复现。
- [模型预览与审查](model-review.md)：必备 3D 产物、增量补充、版本对比和正式交付。
- [会话续接与模型 Git 分叉](session-and-forks.md)：续接与分叉的区别、数据边界和验收场景；本阶段不做合并。
- [Web 审查交接](web-review-handoff.md)：首个可演示增量、真剖面用例和依赖。
- [剖面工具交互](section-interaction.md)：法向、参照对齐、多切面与精调。
- [对话与标注附件](chat-and-annotation.md)：三档操作详情、标注工具与消息附件。
