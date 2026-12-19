# M3 · H2C 真实切片和确认验收

关联 [Issue #19](https://github.com/hxsf/AI-printed-3D-marker/issues/19)。使用专用 Codex Cloud 的 Bambu Studio **02.09.02.62**。机型 **Bambu Lab H2C 0.4 nozzle**，材料 **Bambu PETG Basic @BBL H2C 0.4 nozzle**，工艺 **0.20mm Standard @BBL H2C**，床板 **Textured PEI Plate**。

## 从 HTTP 复跑

准备同一发行版的 CLI 与 BBL 预设、Rust、C 编译器和 Python 3（标准库）。设定 `BAMBU_STUDIO` 为 CLI 路径，`BAMBU_PROFILES` 为该发行版的 `resources/profiles/BBL`。对于解包运行的 AppImage，先由运行环境提供其动态库搜索路径。验收使用命令行执行文件，无需登录 Bambu 账号。脚本使用新的临时目录和端口，自己启动真实 API 和假 Agent。

```sh
cargo build --locked --bins
python3 tests/m3_slice_http.py \
  --bin-dir target/debug \
  --bambu-studio "$BAMBU_STUDIO" \
  --bambu-profiles "$BAMBU_PROFILES" \
  --evidence /tmp/marker-m3-slice-http.json
```

脚本通过 HTTP 导入公开的 A 圆锥沉头、B 平底沉孔快照。B 成为当前候选后，分别用两份审批提交切片。每份作业都由同一次 CLI 生成原生两盘 3MF。盘 1 的模型中心为 **(100, 110) mm**，盘 2 为 **(104, 130) mm** 且绕 X 翻转。脚本逐盘比对输入清单、实际摆放、真实报告、G-code 和 API SHA-256。继续对同一 B 审批开启支撑，验证变更后的实际配置和作业凭证。手动调用方式和响应字段见 [HTTP 契约](api-contract.md)。

## 估算来源

- 估时读 CLI `result.json` 对应盘的 `total_predication`，与包内 `Metadata/slice_info.config` 的整秒 `prediction` 核对。
- 总用料读 CLI `filaments[].total_used_g` 之和，与包内该盘的两位小数 `weight` 核对。主报告缺失时可读取对应包内数值，两者都缺失时以 `unavailable` 表示。
- 支撑使用情况来自包内该盘 `support_used`。明确为 false 的盘记录 **0 g** 支撑。B 开启支撑的两盘都报告为 true。该版未提供可核实的支撑专用克重，返回 `unavailable`。CLI 的总量与主材料之差没有支撑用量语义。
- 有效配置保存 3MF 实际导出的 `Metadata/project_settings.config`。预设解析结果、继承源文件摘要、输入 3MF 与逐盘清单一并归档。版本同时核对包内客户端版本字段和 G-code 标头。警告使用每盘实际报告，stdout/stderr 按作业存为日志。

同一档几何和预设重跑会得到新的作业 ID、G-code 作业注释与凭证摘要。切片器本身也可能生成不同的估算小数及包元数据。以下证据对应一次归档的确切字节；重启读回逐文件比较原字节。仓库仅保存摘要证据，复跑时可通过 API 下载工具的原始输出。 [逐盘 JSON 证据](evidence/m3-slice-http.json)

| 作业 | 盘号 | 估时（秒） | 总用料（g） | 支撑用量（g） |
| --- | ---: | ---: | ---: | ---: |
| A · 圆锥沉头 | 1 | 811.54 | 6.2817 | 0 |
| A · 圆锥沉头 | 2 | 805.51 | 6.2926 | 0 |
| B · 平底沉孔 | 1 | 822.94 | 6.3540 | 0 |
| B · 平底沉孔 | 2 | 810.52 | 6.3020 | 0 |
| B · 开启支撑 | 1 | 821.94 | 6.3540 | 不可用 |
| B · 开启支撑 | 2 | 816.94 | 6.3260 | 不可用 |
| B · 单盘 | 1 | 822.90 | 6.3540 | 0 |

## 实际拒绝与恢复

| 回归 | 实际入口的结果 |
| --- | --- |
| 没有审批就提交切片 | 输入预览 UUID 不能代替审批 ID，返回 404。 |
| A 确认送给 B、不同支撑配置替换、交换盘号摘要 | 均返回 `409 slice_mismatch`。 |
| 把 A 的 G-code 塞入 B 的 3MF，重新计算 ZIP CRC 和内嵌 MD5 | 回传重打包的 3MF 和 G-code 摘要仍返回 `409 slice_mismatch`。 |
| 在真实 B CLI 成功退出后，同时把独立及包内 G-code 换成旧 A | 测试启动器保留本次成功报告，生成 CRC、MD5 均有效的包。适配器仍拒绝缺少本次作业标记的 G-code。API 作业失败，仅保留诊断，确认返回 `409 slice_not_ready`。 |
| 一份隔离的数据库副本发生截断 | 归档下载与确认均返回 `409 slice_mismatch`。 |
| API 在真实 CLI 已生成单盘结果但尚未归档时被强制终止 | 作业重启后为 `slice_interrupted`。运行中和中断后重发提交 UUID 都返回原 202，仍按原 ID 读取诊断。不暴露暂存资产或确认。 |
| 审批、成功归档、确认、失败诊断经过重启 | A/B 的完整归档及确认 ID 相同。失败日志原字节可读。 |

该验收只用仓库公开合成样件，验证一个可信本机切片进程、一个或两个盘以及固定预设。归档指标是切片器估算。实体打印时间、实际用料、成品质量、其他机型/材料/版本、正式 Web 工作台、付费模型、打印队列和实体打印均未验收。

## 在生产 Web 丢弃切片 202

另用 Chromium、Playwright、项目的 CAD Python 和解包的 Bambu Studio 02.09.02.62 复验。设定 `BAMBU_ROOT` 为包含 `bin/bambu-studio` 与 `resources/profiles/BBL` 的目录，按运行环境配置动态库路径。

```sh
cargo test --locked --test contract http_contract_with_separate_processes
cargo build --locked --bins
(cd web && npm ci && npm run build)
python3 -B tests/worker_slice_submission_browser.py target/debug web/dist "$BAMBU_ROOT"
```

HTTP 回归覆盖 8 路并发、写入回滚、v22 增量建表、旧客户端、审批与逐盘配置冲突、失败后关闭切片重启。浏览器脚本用离线决策和真实 Worker 生成两版合成方垫片，选回旧版，丢弃 API 已提交的双盘 202。核对归档配置、3MF、逐盘 G-code 和摘要后，在同一地址重启 API、保留浏览器标签、暂不启动 Worker。更改支撑应使用独立编号，恢复原配置后应拒绝被篡改的回执，再次提交取回原作业。此时仍只有一个作业。显式再次提交相同配置产生新编号，Worker 恢复后按新编号切出第二个作业。确认、队列和发布表保持空，不连接打印机或模型服务。

## 同一切片任务跨浏览器复验

先执行前两项，无需 Bambu Studio。第一项在临时数据中检查分页、会话隔离、恢复中断、归档缺失和只读约束。第二项通过本地套接字替身保持运行态，截断真实 202 后让该任务失败。原标签和新浏览器都应显示同一个任务，从运行中转为失败。只有原标签显式重试时才发送同一请求，不能把旧受理回执当成新任务。

```sh
python3 -B tests/session_slice_tasks_browser.py target/debug web/dist
python3 -B tests/worker_slice_lost_job_browser.py target/debug web/dist
```

下列联合入口需要解包的本机 H2C 运行时，只发起一次真实双盘切片。建议单独执行。它在临时数据库创建待打印记录，不连接设备。

```sh
python3 -B tests/worker_slice_recovery_queue_browser.py target/debug web/dist "$BAMBU_ROOT"
```

从历史 Ø8 预览提交，当前候选保留 Ø8.8。提交后丢弃 202，在干净浏览器只用 GET 查找该作业，同时用原编号重放八次。API 重启且 Worker 离线时，从原标签显式重试应得到同一回执。依次核对两盘刀路、查看反馈、用户确认和唯一的本机待打印记录，再从队列只读复核第二盘。

联合脚本在 API 停止时保留确认前和入队后的临时副本，复用同一次切片。确认前的副本分别截断确认、入队和取消请求，区分请求未送达和写入成功但响应丢失。只允许用户显式提交，GET 须核对到对应状态才能清除提示。入队后的副本验证查询失败、3MF 损坏与恢复、取消、切换会话再返回后收到旧页面、重载及只读复核第二盘。原队列保持待打印。
