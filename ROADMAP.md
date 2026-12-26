# 路线图

范围与技术边界见 [MVP 文档](docs/mvp.md)。执行状态以 GitHub Issues/PRs 为准。

对话建模由配置的 LLM 理解要求并组合通用 CAD 工具。浏览器和模型共享版本、标注与真实几何证据。框架负责工具、隔离执行和版本归档，样件只用于演示或验证。

## M1 · 真模型版本化与几何标注

验收出口：打开一个真实 CAD 样件，能在浏览器选中面或边，按模型版本保存标注，刷新后可回看。

- [#1 Web 设计与交互确认](https://github.com/hxsf/AI-printed-3D-marker/issues/1)
- [#2 可复跑 CAD 样件与预览](https://github.com/hxsf/AI-printed-3D-marker/issues/2)
- [#3 API/Agent 边界与最小契约](https://github.com/hxsf/AI-printed-3D-marker/issues/3)
- [#4 Web 按确认稿实现](https://github.com/hxsf/AI-printed-3D-marker/issues/4)

设计、样件与契约工作可以并行。Web 正式实现以设计稿确认和具备可用数据为前置。

## M2 · Agent 修改、途中纠偏与恢复

验收出口：根据同一处标注生成新候选预览，能用变化列表和 3D 高亮核对一处实际几何修改。用户途中修改要求后，旧执行不能更新当前结果或改写已归档产物。重启一个 Agent 后从 API 检查点恢复，另一会话不受干扰。

- [#13 真实 CAD 修改、旧执行拒绝与 Agent 断点恢复](https://github.com/hxsf/AI-printed-3D-marker/issues/13)
- [#16 按会话隔离 Agent 并由 API 自动接替](https://github.com/hxsf/AI-printed-3D-marker/issues/16)

## M3 · 真实切片与结果确认

验收出口：对已评审的模型版本实际切片，记录 H2C 0.4 mm / PETG Basic / 0.20 mm Standard 的时间、用料和支撑；切片产物与配置可追溯，正式交付绑定用户确认的具体预览和切片结果。

- [#19 真实 H2C 切片、配置追溯与结果确认](https://github.com/hxsf/AI-printed-3D-marker/issues/19)

## M4 · 本机持久待打印队列

验收出口：将显式确认的同一 CAD 版本、实际配置和切片归档加入本机待打印队列。并发重试只形成一项，重启后仍能查询状态和下载原归档，取消保留历史，损坏的归档在用户入口显示为阻塞。本阶段止于本机待打印。

- [#23 本机持久待打印队列](https://github.com/hxsf/AI-printed-3D-marker/issues/23)

## MVP · 同版全链路集成

验收出口为通过真实工作台按所选版本与标注进行对话建模和纠偏，产生候选，再对同一版完成审批、切片确认和本机入队。两线旧库可升级并保留原数据。

- [#26 组合真实 CAD、切片确认与本机队列](https://github.com/hxsf/AI-printed-3D-marker/issues/26)

## 首版以外

[会话续接与模型 Git 分叉](docs/session-and-forks.md)先设计，实施阶段另排，不挡 M1；暂不做合并。零件库、独立 Agent 复核、角色拆分、多租户、外部农场对接和计费，等单人闭环验证后再排。
