# 候选源码入本地 Git 验收

本轮基于 [#52 的固定提交](https://github.com/hxsf/AI-printed-3D-marker/commit/442fc07d1e4144648378055f3c045b38c8cba0e5) 验收 [#53](https://github.com/hxsf/AI-printed-3D-marker/issues/53)。使用 [单机生产入口](single-host-deployment.md)、公开风扇座、确定性 CAD Agent、Chromium 和已安装的 Bambu Studio CLI。

## 生产浏览器流程

1. 在风扇座的参数草稿生成 `2.10 mm` 的 C1。打开 C1，检查版本历史里的源码清单，确认 C1 的实际 H2C 双盘切片。
2. 从 C1 继续重建 `2.60 mm` 的 C2。C2 沿用会话模型 UID，父提交是 C1。C2 成为最新候选后，从对话切回 C1 的确认结果。
3. 正式发布 C1 为 `2.0.0` 并从浏览器下载。下载字节应与 C1 原始切片一致，发布记录应为 C1 的 commit 和 SemVer。另一会话的版本历史也应读取同一结果。队列保持原样。
4. 停机复制整个数据目录。用独立副本启动，再读 C1 的源和 3MF。以下命令可单独核对实际 Git 对象。`model_uid` 取预览响应顶层字段，`source_commit_id` 取该预览或发布回执。

```sh
git --git-dir "$MARKER_DATA_DIR/model-sources/$model_uid.git" rev-list --parents -1 "$source_commit_id"
git --git-dir "$MARKER_DATA_DIR/model-sources/$model_uid.git" ls-tree -r "$source_commit_id"
git --git-dir "$MARKER_DATA_DIR/model-sources/$model_uid.git" show "$source_commit_id:source/model.py" | sha256sum
```

清单来自 `/v1/previews/{id}/source-version`。脚本逐字节比较 Git 中的源码和 API 的冻结文件，同时核对参数值和复现清单。在线目录应按 [单机手册](single-host-deployment.md#停止备份与恢复) 整体停机备份。

```sh
./deploy/workbench build
python3 tests/local_release_workbench.py \
  --scratch-parent /absolute/path/visible/to/docker \
  --output /tmp/marker-source-git-evidence
```

Python 环境需安装 Playwright。可加 `--baseline-data` 指向 #52 生成且已停机的 schema 7 公开样件目录。该目录须保留公开会话清单和至少一条既有正式发布。脚本在私有副本内对比老表和原始字节，再验证历史发布可下载、历史候选不能新增无 commit 的发布。也可使用 `--schema5-api` 提供 #44 的已编译旧 API，或直接从空目录运行。默认试用可复用前一候选构建的 Agent 镜像，源码 Git 由宿主 API 执行。

## 失败与恢复

- HTTP 契约测试覆盖真实 Git 写入路径不可用、Git 写入成功后 SQLite 注入错误，以及被后续尝试接替的旧执行。失败不创建 API 预览、推进当前指针或记录成功完成；恢复后可重新提交。Git 与 SQLite 分别持久化，SQLite 回滚可能留下私有保全引用。该引用没有 API 记录，重启后也无法通过工作台读取。试用数据没有注入故障。
- 在独立停机副本中删除 C1 的 Git 保全引用，核对源码查询和已发布 3MF 的下载均拒绝。恢复同一引用后可下载，再分别用损坏的原 3MF 和源码验证冻结归档拦截。
- schema 8 仅添加 Git 关联。旧发布保留「未记录」和原下载。新发布须有经过核对的源提交。已有确认可继续显式入队。

## Linux 云端实测

使用 Rust `1.96.0`、Git `2.56.1`、Chromium `156.0.8078.79` 和 Bambu Studio CLI `02.09.02.62`。C1、C2 均真实重建 CAD 并各切两盘，从指定的 C1 发布并实际下载。保留 schema 7 副本上的两个旧发布和原队列。新发布可在另一会话中查看 Commit ID 和源码清单。重启和独立停机副本恢复后仍可读取，并验证 Git 引用、源码和 3MF 损坏的拒绝路径。 [结构化证据](evidence/cad-source-git-workbench.json) · [选回 C1 发布](evidence/cad-source-git-release.png) · [跨会话历史](evidence/cad-source-git-history.png)

发行构建、Rust fmt、Clippy 和 HTTP 契约通过。生产补充材料回归也通过，从 schema 5 启动，验证重建候选的图片和剖面回放、新发布绑定及旧队列读回。验收使用公开样件与确定性 CAD Agent。用户机器、反代和设备未实测。 [补充材料回归](evidence/cad-source-git-supplement-regression.json)

原 5173 先停机备份，在独立目录恢复并重启。通过后使用 `06ce14a` 的生产构建在原目录升级。核对同一个 SQLite 文件、所有旧表行、两条队列和 57 份切片 BLOB。只读 Chromium 检查再次验证原模型 GLB 的 WebCrypto 摘要，历史显示「未记录」。 [备份恢复](evidence/cad-source-git-trial-restore.json) · [原入口升级](evidence/cad-source-git-trial-live.json)
