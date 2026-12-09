# 从空会话创建方形垫片

在空会话提交一条 `创建方形垫片 边长 40 mm 孔径 8 mm 厚度 4 mm`。接收前由本地规则冻结尺寸。受管 Agent 在没有源码或预览基准的工作区生成 `model.py` 并记录 `create_source_file` 的路径、字节数和摘要。API 核对生成的文件，再用现有隔离 CAD runner 返回实体和可审查网格。

| 检查 | 首版 | 后续补丁 |
| --- | --- | --- |
| 源码 | 创建 352 B 的 `model.py` | 只把孔径常量由 8 改为 10 |
| Git | 根提交，无父级 | 子提交，父级为首版 |
| 二进制 STL / GLB | 21,884 B / 59,056 B | 21,884 B / 59,060 B |
| 网格核对 | 436 个三角形，GLB 与 STL 逐面一致 | 436 个三角形，GLB 与 STL 逐面一致 |
| `Y=0` 精确剖面 | 孔壁 `X=-4/+4 mm`，孔径 8 mm | 孔壁 `X=-5/+5 mm`，孔径 10 mm |

HTTP 逐个下载两版快照并核对 SHA-256，直接读取 API 的真实 Git 对象，验证第二次只有 `source/model.py` 这一个 Python 文件改动。首版 manifest 无基准，第二版引用首版，重新读取首版资产时摘要全部一致。不支持的文字和非法尺寸保持修订不变，已有预览的会话拒绝再次建立根项目，旧修订的事件被围栏拒绝。未启用受管回放时入口返回 `503`。 [机器可读证据](evidence/source-project-http.json)

本轮验证覆盖受管 API、真实 STL/GLB 解码以及精确 CAD 查询。当前离线规则只支持明确尺寸的方形垫片，后续补丁调用既有 `source-edits`。未做浏览器操作、正式审批、切片或打印。实跑使用新编译的 API 和 Agent、rootless Docker 轻量测试镜像及只读挂载的 CadQuery 2.7.0/OCP 运行时。

## 复跑

宿主 Python 需能导入 CadQuery 2.7.0 和 NumPy。测试启动独立的本机 API 与临时数据目录。

```sh
cargo build --locked --release --bins
docker --host=unix:///var/run/docker.sock build -f Dockerfile.agent \
  --target release -t marker-agent:local-source-project .
PYTHONPATH="$PWD" OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
  python3 tests/source_project_http.py \
  --bin-dir target/release --image marker-agent:local-source-project \
  --evidence /tmp/source-project-http.json
```
