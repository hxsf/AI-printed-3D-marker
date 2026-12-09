# M2 真实 CAD 修改与 Agent 恢复

[Issue #13](https://github.com/hxsf/AI-printed-3D-marker/issues/13) 从 M1 集成候选的真实 B 风扇座开始。当前命令编辑 `(18,18)` mm 的平底沉孔深度，输入是绑定在该版沉孔圆柱壁上的面标注。

## 运行

从仓库根目录执行。测试使用 Python 3.12、CadQuery 2.7.0 和 Rust 1.96.0。

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r cad_samples/requirements.txt
cargo build --locked --bins
python tests/m2_agent_http.py
```

脚本启动独立的 `marker-api`、准备基础 A/B 的 `fake-agent` 和真正构建的 `cad-agent`。使用临时数据库及端口，以 HTTP 读写会话、版本、检查点及资产。脚本输出实测 JSON，包含内核差异、旧结果拒绝、并行进程和恢复后的数据。

手动运行时，先按 [M1 A/B 导入](api-contract.md#运行与-ab-两版读写)取得 B 的 API 预览 ID。用 `POST /v1/previews/{id}/annotations` 在该版孔壁创建标注。固定 B 的孔壁引用为 `fan-seat/face-0011`，实际应用从该版索引产生引用。新建尝试时以 B 的 API 预览 ID 作为 `base_preview_id`，`goal` 使用以下对象序列化成的 JSON 字符串。

```json
{"command":"set_recess_depth","annotation_id":"<B 版标注 ID>","depth_mm":2.4}
```

用 `./target/debug/cad-agent --api http://127.0.0.1:3000 --attempt "$ATTEMPT_ID" --python .venv/bin/python` 运行。Agent 从标注读取原生 CAD 引用，将已解析的计划写到 API 检查点。它下载归档的 BREP、索引与模型资产，修改本地可信 CAD 源副本的 `EDITED_RECESS_DEPTH_MM`。内核验证基准和目标面，生成新模型与两方向布尔差，再把新源码、BREP、GLB/STL 和差异叠加资产一次提交给 API。原始标注保持绑定其创建版本，可通过尝试的检查点追溯候选所用的标注和参数。

进程被停掉后，明确调用 [恢复端点](api-contract.md#事务限制与错误)，把旧尝试的 `input_revision` 发送到 `POST /v1/attempts/{id}/resume`。用响应中的新 ID 启动替代 Agent。普通运行无需标准输入。验收使用 `--pause-after planned` 在检查点提交后暂停，或用 `--pause-after built` 在生成真实文件但尚未上传时暂停，输入换行继续。构建失败可从保存的计划走接替流程，改变目标则提交新尝试。

## 实测

| 验收 | 结果 |
| --- | --- |
| 真 CAD 修改 | 从 B 的带版本孔壁标注将深度由 1.8 调到 2.4 mm。用 API 下载的旧新 BREP 独立做布尔差。仅移除 17.6431843426 mm³，范围为 `[14.5,14.5,3.6]–[21.5,21.5,4.2]` mm，无添加区域。 |
| 冻结与重建 | API 下载的新源码含真实的 2.4 mm 参数。用下载的源码和基准重新构建，候选清单、源、GLB/STL、BREP 和差异资产逐字节一致。覆盖 Agent 暂存里的获胜 GLB/STL 后，归档仍一致。 |
| 迟到围栏 | 深度 2.1 mm 的旧 Agent 生成了与获胜预览不同的真实文件。在 2.4 mm 候选提交后，旧进程的上传及旧执行的检查点写入都返回 `409 stale_attempt`。当前候选、事件、历史和已下载的资产保持一致。 |
| 停进程并接替 | 停掉已构建 2.8 mm 候选但尚未上传的 Agent，删除它的测试目录。另一个会话的原 Agent 在这段时间实际构建并提交 2.2 mm 候选。替代 Agent 从 API 读取原计划，以新目录重建 2.8 mm，归档清单摘要与被丢弃的构建一致。API 重启后仍能读回。 |

[机器实测记录](evidence/m2-agent-http.json)

验收覆盖一个公开样件、一个明确的孔壁、可信本机进程和分离的尝试目录。接替由调用方显式触发，从已提交计划重建。本次在构建后、上传前终止 Agent。构建子进程运行中被杀后的回收、自动调度、多用户权限、Docker 挂载以及 CPU/内存限额未验收。正式 Web、付费模型、切片、队列和打印超出此阶段。
