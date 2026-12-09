# M4 · 本机待打印队列验收

关联 [Issue #23](https://github.com/hxsf/AI-printed-3D-marker/issues/23)。在专用 Codex Cloud 通过 HTTP 跑通公开 CAD 样件 A 圆锥沉头和 B 平底沉孔的模型审批、切片确认、入队、查询、取消及重启下载。真实 CLI 为 Bambu Studio **02.09.02.62**，采用 **H2C 0.4 mm / Bambu PETG Basic / 0.20 mm Standard**，每个正式作业有两个盘。

## 复现

从仓库根目录运行。准备可执行的 Bambu Studio 与该发行版的 BBL 配置目录。解包运行的 AppImage 需由运行环境提供动态库搜索路径。Python 3 验收脚本使用标准库，自己启动 API、真实切片和重放公开 CAD 样件的假 Agent。具体请求形状见 [HTTP 契约](api-contract.md#m4--本机待打印队列)。

```sh
cargo build --locked --bins
python3 tests/m4_queue_http.py \
  --bin-dir target/debug \
  --bambu-studio "$BAMBU_STUDIO" \
  --bambu-profiles "$BAMBU_PROFILES" \
  --evidence /tmp/marker-m4-queue-http.json
```

## HTTP 实测结果

| 场景 | 观测结果 |
| --- | --- |
| 同一次确认的并发入队 | 12 个请求同步发出，1 个返回 201，11 个返回 200。全部返回同一队列 ID 和同一冻结清单。 |
| CAD 候选与切片配置变更 | B 成为当前候选后，A 项仍保留原会话、CAD 审批、确认、有效配置和归档摘要。从 B 的另一份支撑配置作业借用确认会被拒绝。 |
| 取消及重试 | 重复取消保留首次时间。原确认再次提交返回已取消的同一个 ID。分页列表保留历史与入队顺序。 |
| 重启时未启用切片器 | 两条记录的状态保留。A 和 B 各 19 个文件逐字节匹配重启前的归档，包括 3MF、两盘 G-code、作业凭证、有效配置和日志。ETag 与下载字节的 SHA-256 相同。 |
| 未确认、跨预览或跨配置的确认、请求提供资产替换字段 | 均拒绝，队列不变。 |
| 入队前缺少第二盘或换入另一个有效的两盘 3MF | 即使替换包的 ZIP CRC 和归档行的 SHA-256 都有效，仍无法匹配原确认的凭证。返回 409，不创建队列项。 |
| 已入队后换包或截断第二盘 | 单项和列表显示 `blocked`、`printable:false` 及具体出错文件。队列下载返回 409，携带旧 ETag 的请求也被拒绝。 |
| 恢复精确的原始盘文件 | 用原字节恢复未取消项的第二盘后，原 ID 恢复为 `pending`，所有归档可再次逐字节下载。 |
| 取消一条已损坏的历史项 | 取消成功，重启后仍为 `cancelled`，归档错误继续可见。 |

故障注入使用独立的临时 SQLite 副本，分别模拟归档文件缺失、跨真实结果替换和截断。正常库与最后入队的原始字节由 HTTP 下载校验。版本、队列身份、文件大小、摘要和拒绝结果见 [JSON 实测记录](evidence/m4-queue-http.json)。

本轮覆盖可信本机 API 和真实 H2C 双盘归档，止于待打印队列。浏览器工作台、设备通信、实体打印、计费和付费模型均未纳入验收。
