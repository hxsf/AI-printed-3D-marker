# 冻结 CAD 交付评分

从仓库根目录使用项目 CAD Python 执行一条命令。评分只读取目录中的 `manifest.json` 和 `model.brep`，校验冻结摘要及基准绑定。运行记录单独传入。评分不会执行交付中的源码。

```sh
PYTHONPATH="$PWD" .venv/bin/python scripts/score-cad-delivery.py r1 --before "$BEFORE" --after "$AFTER" --run "$RUN_JSON"
PYTHONPATH="$PWD" .venv/bin/python scripts/score-cad-delivery.py b-correction --before "$RUN/before" --after "$RUN/after" --run "$RUN/run.json"
```

退出码 0 表示通过，1 表示交付未达到评分要求，2 表示证据无效。省略 `--after` 得到 `no_delivery`。实际未改动、改错目标、改动超出范围、尺寸不正确和纠偏失效各有独立结果。R1 按公开夹具坐标识别工件并计算双向 BREP 布尔差，要求左柱顶部 13 → 14 mm 且右柱、底板不变。B 从实际 BREP 的 Y=18 mm 剖面量取孔壁，并和按该孔深构造的公开基准做全实体双向布尔差。几何比较使用 1e-6 mm³ 容差。

B 还核对最新修订、候选 UUID 和清单摘要，要求新修订完成、旧修订被替代，旧预览、回复与剖面写入均产生 `409 stale_attempt`。报告给出对应 API 事件 ID，包括 CAD worker 开始事件，以及运行记录存在时的客户端单调时钟观察值。计时起点为提交最终纠偏，首个可见接收、首次工具进展、可见候选和观察到完成分开记录。当前 API 事件没有原生时间戳，首次工具进展是开始执行的观察上界。静态 R1 夹具没有运行时间。导出的 `tokens` 字段如存在则原样转记。公开夹具与本地回放标记未接模型及未计数，其他缺失值标记未记录。

## B 运行记录

`run.json` 使用下列字段。值来自同一次已完成的运行。

- `session` 为最终会话记录，`winner` 为胜出尝试，`stale_attempts` 为被替代的尝试。
- `preview` 为胜出 API 预览 ID，`cad_identity` 与 `manifest_sha256` 从对应冻结预览读取。
- `events` 为按 API 事件 ID 排序的会话事件，`stale_writes` 包含 `preview`、`reply`、`section` 的实际拒绝状态与错误码。
- 可选的 `observed_seconds`、`tokens` 和 `execution` 描述观察时间、原始计数和执行方式。使用 `local_replay` 标记本地脚本回放。

## 复跑最小示例

```sh
PYTHONPATH="$PWD" .venv/bin/python tests/score_cad_delivery.py
```

测试用仓库公开 R1 几何生成正确和只改右柱两份冻结交付，调用同一个评分入口验证两种判定。仅依赖项目的 CAD Python。
