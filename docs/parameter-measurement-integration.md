# 手调参数与只读测量合流验收

关联 [Issue #26](https://github.com/hxsf/AI-printed-3D-marker/issues/26)。从 #35 的 `257be02` 合入 #34 的 `231b655`。本候选沿用两条线的现有 API、CAD worker 和 SQLite schema。工作台和试用服务继续运行原版本。

## 复现

需在可信本机准备 Rust、装有项目 CAD 依赖的 Python、rootless Docker，以及 Bambu Studio 02.09.02.62 与其配套 BBL 配置。用合流分支的 `cad-agent` 构建发行镜像。脚本启动临时 API 端口和数据目录，仅导入公开样件。独立运行这条串联验收无需启动 Web。 [运行依赖](mvp-integration-validation.md)

```sh
cargo build --locked --bins
docker --host unix:///var/run/docker.sock build -f Dockerfile.agent --target release \
  --build-arg AGENT_BINARY=target/debug/cad-agent -t marker-agent:parameter-measurement .
.venv/bin/python tests/parameter_measurement_http.py \
  --bin-dir target/debug --image marker-agent:parameter-measurement \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES" \
  --evidence /tmp/parameter-measurement-http.json
```

脚本先为公开 B 版创建实际 H2C 双盘切片、确认和队列记录。再用手调参数 API 提交 `recess_depth_mm = 2.40`，等待受管 CAD 归档，从完成尝试的 `parameter_edit.result_preview_id` 读取胜出 BREP。以同一切面 `Y = 18 mm` 读取新版 **2.40 mm** 和原版 **1.80 mm** 的孔壁。两版各自的顶面圆边直径仍是 **7.00 mm**，把旧版有效边引用提交给新版返回 `422 invalid_reference`。原版切片、确认和队列 ID 保持一致，19 个冻结文件逐字节相同。 [串联实测记录](evidence/parameter-measurement-http.json)

## 前端接线边界

1. 按活动预览 ID 读取 `editable-parameters`。B 版及成功手调派生版本返回已注册的孔深声明。编辑前核对该预览和目标会话的输入修订。POST 返回 `201` 表示尝试已接收。 [版本化手调参数](api-contract.md#版本化手调参数)
2. 按返回的尝试 ID 和输入修订等待 `completed`。从 `parameter_edit.result_preview_id` 加载同版 GLB、索引和剖面。失败或被接替的尝试没有结果 ID，继续使用上次成功预览。纠偏和晚到写入的已有验收见 [手调参数回归](manual-parameters-validation.md)。
3. 3D 测量只提交当前预览索引中的原生几何引用。剖面复用该版本自己的截线端点和圆数据，读数按预览、CAD 身份、切面 ID 与切面修订绑定。切面修订由查询方维护，独立于写命令的输入修订。已有精度和边界实测见 [CAD 测量回归](cad-review-geometry.md#只读-cad-测量)。
4. 旧审批、切片和队列仍按原预览及原确认查询。若需打印新候选，由客户端另行发起审批、切片确认和入队。 [切片与队列契约](api-contract.md#m3--模型审批切片作业与确认)

本次串联覆盖公开 B 样件、一个成功手调、同版与跨版查询、原结果读回。沿用各分支对纠偏、恢复与测量反例的独立验收。Web 设计与组件接线、浏览器交互、其他 CAD 参数、在线迁移、实体打印和付费模型均未纳入。
