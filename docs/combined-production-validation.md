# 候选补充材料与本地发布合流验收

候选基于 [#47 生产补充材料](https://github.com/hxsf/AI-printed-3D-marker/commit/0b410b55ce7467d4ad7c4d687f1373c6a4362fea) 和 [#48 本地 3MF 发布](https://github.com/hxsf/AI-printed-3D-marker/commit/def30c8173e43120daff885e945b5d8b9b07b40b)。使用 [单机生产入口](single-host-deployment.md) 构建与启动。

## 同一浏览器流程

1. 按 #44 的生产入口打开公开风扇座，真实切片 H2C 两盘并确认。显式加入一次待打印队列，作为后续持久化对照。
2. 同源切换到合流 API，保留旧切片卡。由受管容器重建孔深 `2.40 mm` 的新候选。Chromium 打开真实 GLB 后，验收探针经该容器的 Unix socket 附加文字、PNG 和从该版归档 BREP 求得的 `Y = 18 mm` 精确剖面。
3. 在版本历史打开新候选剖面。刷新后回放同一资产。选回旧候选的「切片结果」，展开「正式发布」，填写 `1.0.0` 并实际下载。核对旧确认、manifest、STL、BREP、源码包及原切片 3MF 的摘要，确认待打印队列仍为原记录。
4. 原数据目录重启后，从版本历史分别重新回放新候选材料、下载旧版 3MF。另核对升级前已保存的评审附件。

公开样件和固定容器探针仅用于回归。CAD 由真实内核重建，切片使用本机 Bambu Studio CLI。同一次流程没有调用模型供应商或使用 API key，也没有连接打印机。默认试用使用标准生产镜像，验收探针镜像仅用于测试。

```sh
./deploy/workbench build

docker --host "unix://${MARKER_DOCKER_SOCKET:-/var/run/docker.sock}" build \
  -f tests/Dockerfile.preview-supplement-probe \
  --build-arg "BASE_IMAGE=${MARKER_AGENT_IMAGE:-marker-agent:local}" \
  -t marker-agent:combined-probe .

MARKER_AGENT_IMAGE=marker-agent:combined-probe \
  python3 tests/production_preview_supplements.py \
  --baseline-api /absolute/path/to/pr44/target/release/marker-api \
  --scratch-parent /absolute/path/visible/to/docker \
  --output /tmp/marker-combined-browser
```

Python 环境需安装 Playwright，并设置 `MARKER_CAD_PYTHON`、`BAMBU_STUDIO` 和 `BAMBU_PROFILES`。旧 API 所在目录还需有 #44 的 `fake-agent`。独立回归使用 `tests/local_release_workbench.py` 以及 `web/scripts/check-preview-supplements.py --url <隔离合流入口> --bin-dir "$PWD/target/release"`，两项验收的准备步骤见[本地发布](local-release-validation.md)与[补充材料](preview-supplements-validation.md)。

## 迁移与停机恢复演练

分别准备三份独立的公开样件数据目录，并停止各自的 API。#44 的 schema 5 数据有一条已确认并入队的切片和一条带标注附件的评审消息。#47 的 schema 6 还有追加的文字、PNG 和剖面。#48 的 schema 6 有正式版本和已确认队列归档。各目录由对应提交实际启动、通过 HTTP 写入，直接保留旧目录备份。

```sh
python3 tests/combined_schema_migration.py \
  --v5 /absolute/path/to/stopped-v5 \
  --supplements-v6 /absolute/path/to/stopped-supplements-v6 \
  --release-v6 /absolute/path/to/stopped-release-v6 \
  --scratch-parent /absolute/path/visible/to/docker \
  --output /tmp/marker-combined-migrations
```

可选 `--trial-backup` 传入本次部署的停机备份，预演从备份恢复到独立目录。程序自动检查空目录。每个非空输入都只在副本中启动；逐行比较原有 SQL 对象、记录、附件及 BLOB，核对补充材料、发布下载和队列归档，并重启再验。支持两个不同的 schema 6，无需携带另一条分支的数据库。

## Linux 云端结果

使用 Chromium `156.0.8078.79`、Rust `1.96.0` 和 Bambu Studio CLI `02.09.02.62`。同一生产浏览器打开重建候选、接收并回放材料，切回明确确认的旧版发布与下载，队列项和旧模型的 19 份切片归档保持原样。[同一浏览器的结构化结果](evidence/combined-production-workbench.json) · [精确剖面回放](evidence/combined-production-supplement.png) · [旧切片发布](evidence/combined-production-release.png)

两种 schema 6 分别由原提交在独立目录写入公开测试数据。schema 5 使用 `c7b6d84` 的运行代码，#44 的 `a3ff385` 只增补文档和验收证据。原试用目录的停机备份另作恢复演练。 [迁移与恢复逐项证据](evidence/combined-schema7-migration.json)

已验证 #47 与 #48 的旧程序拒绝打开升级后的独立副本，原数据保持一致。

两条既有固定样件回归均已在合流生产构建复跑。Rust fmt、Clippy 和 HTTP 契约回归通过。 [补充材料独立回归](evidence/combined-fixed-supplements.json) · [正式发布独立回归](evidence/combined-fixed-release.json)

原 5173 试用入口在停机备份恢复演练通过后，使用运行代码 `70ca8a2` 原地升级。SQLite 文件、原会话、两条队列和 57 份切片 BLOB 保持原值。生产 Chromium 重新核对了原 GLB 摘要并打开正式发布历史。 [原地升级核对](evidence/combined-5173-cutover.json)

测试范围为 Linux 云端和公开样件。用户机器和用户的 HTTPS 反代未实测。
