# 复杂单件的源码编辑尺度基准

在 #87（`89dfbb3`）上通过受管 `source-edits` 路径试验。模型为 [公开合成托框](../tests/fixtures/cad_scale_tray.py)，外廓 220 × 164 mm，底板厚 5 mm，带圆角、围边、五条圆角筋和规则通孔。没有使用私人机架或生产数据。

## 源码与几何

普通档保持 66 孔。第一轮只替换 `model.py` 中的孔径值 5.2 → 5.6 mm。第二轮从第一轮归档选作基准，只替换筋宽 4.0 → 4.5 mm。下载的源码和预期逐字节相同，Git 父提交逐轮对应选定基准。用已归档 BREP 通过 CAD Review 精确剖面量得第一轮 5.6 / 4.0 mm，第二轮仍为 5.6 mm 孔径且筋宽为 4.5 mm。两次完整重算均归档成功。

密档用已归档的 84 孔模型作基准，唯一补丁把孔数改为 192。独立 CAD runner 完成重算、导出和编码，但待输出的 JSON 超过内部 12 MiB 读取上限。API 记为 `source_build_failed`，保留原 84 孔候选。没有新快照进入 API 校验或归档。

## 分段耗时

| 轮次 | CAD 重算 | BREP/STEP | STL/GLB 网格 | 索引和 manifest | API 校验 | API 归档 | 提交至终态 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 66 孔 · 补丁 1 | 0.377 | 0.053 | 4.094 | 0.188 | 0.577 | 0.087 | 9.05 |
| 66 孔 · 补丁 2 | 0.329 | 0.042 | 4.118 | 0.203 | 0.658 | 0.080 | 8.59 |
| 192 孔 · 未归档 | 0.784 | 0.109 | 12.258 | 0.389 | — | — | 16.47 |

单位为秒，单次采样，非吞吐量或承诺延迟。CAD 阶段包括导入模型、构建实体与核验实体。BREP/STEP 与网格、索引分开计时。网格阶段包括三角化、边线采样及 STL/GLB 写出。API 校验从快照校验开始，包含 STL 检查。API 归档从取连接开始，到 SQLite 提交结束，包含 Git 归档。提交至终态还包含容器启动、传输及轮询。Python 和 Rust 只增设了测量点，主分支执行代码与限制保持原值。

## 导出字节

| 文件 | 66 孔 · 补丁 1 | 66 孔 · 补丁 2 | 192 孔 · 未归档 |
| --- | ---: | ---: | ---: |
| `model.brep` | 104,727 | 105,649 | 219,953 |
| `model.step` | 474,015 | 474,705 | 976,305 |
| `model.stl` | 1,531,884 | 1,531,884 | 4,203,084 |
| `model.glb` | 2,968,172 | 2,968,120 | 7,658,168 |
| `geometry-index.json` | 483,633 | 483,967 | 977,389 |
| `manifest.json` | 1,749 | 1,749 | — |
| `source/model.py` | 1,601 | 1,601 | — |
| `source/inventory.json` | 124 | 124 | — |
| runner JSON 计划输出 | 7,421,403 | 7,423,935 | 18,718,027 |
| API 解码归档合计 | 5,565,905 | 5,567,799 | — |

基准中的 STL 和 GLB 都是实际 CAD 输出。成功两轮测量后，从 API 逐份下载资产并核对长度和 SHA-256。失败列是在 runner 中已生成的几何资产字节。此档没有对应归档下载，记录未单列 manifest 和源码文件字节。完整回执、父 commit、耗时和字节均在 [机器可读证据](evidence/cad-source-scale.json)。

## HTTP 预览归档的实际边界

| 限制 | 接受字节 / HTTP | 拒绝字节 / HTTP | 错误码 |
| --- | ---: | ---: | --- |
| STL 2 MiB | 2,097,134 / 201 | 2,097,184 / 422 | `invalid_model` |
| 索引 1 MiB | 1,048,576 / 201 | 1,048,577 / 422 | `invalid_snapshot` |
| 一般资产 4 MiB | 4,194,304 / 201 | 4,194,305 / 422 | `invalid_snapshot` |
| 解码合计 8 MiB | 8,388,608 / 201 | 8,388,609 / 422 | `invalid_snapshot` |
| HTTP 请求体 12 MiB | 12,582,912 / 201 | 12,582,913 / 413 | `bad_input` |

边界组走真实 `POST /v1/attempts/{id}/previews`。每组先发超限包并核实无预览提交，再用同一尝试发送可接受包。STL 阈值专用包将真实箱体的一个平面三角形细分，并由现有导出器生成一致的 STL、GLB 和几何索引。其余组分别使用索引 JSON 空白、可选归档填充件或外层 HTTP JSON 空白来隔离限制。这些阈值探针与自然托框网格分开解释。

源码中的 [快照校验](../src/snapshot.rs)先限制解码文件和合计大小。[STL 专项校验](../src/store.rs)随后再施加 2 MiB，受管归档与直接 HTTP 上传共用该路径。HTTP 请求体的 12 MiB 与 [CAD runner stdout 的 12 MiB](../src/agent_supervisor.rs)是不同入口和限制。密档几何资产本身也已超过 8 MiB，GLB、STL 分别超过各自的归档上限。该比较以实测文件与独立 HTTP 阈值为依据，密档本身未提交到预览归档接口。

## 下一轮比较

普通档两轮的网格导出均约 4.1 秒，CAD 重算均低于 0.4 秒。密档的网格导出约 12.3 秒，GLB 单文件增长至约 7.3 MiB。优先做网格导出的对照实验，分别量共享顶点与按需加载边线的时间和字节收益，保留同一 BREP 的精确查询，并复用上述尺寸和归档断言。现有 GLB 校验仅接受非索引几何，若采用共享顶点需同步设计并验证快照契约。再比较预览资产分段传输对 base64 和整包载荷的影响。当前只有一件合成托框、两次普通编辑和一次密档失败；暂不据此设定新限制或零件级重算方案。

## 复跑

需有 rootless Docker 和能导入 CadQuery 的 Python。在本工作树构建未插桩的 Agent，在临时工作树构建 #87 的计时 API。正常有足够 Docker 空间时，用 release 镜像作为 probe 的基底。下面的容器只覆盖计时入口，`original.py` 是原来的源码 runner。生产镜像配置不需要改变。

```sh
scratch=$(mktemp -d)
mkdir -p "$scratch/api" "$scratch/image"
git archive 89dfbb3c700c52ff024087e3960dc44bedea7db5 | tar -x -C "$scratch/api"
python3 tests/cad_scale_instrument_api.py "$scratch/api"
cargo build --locked --manifest-path "$scratch/api/Cargo.toml" --bin marker-api
cargo build --locked --bin cad-agent

docker build -f Dockerfile.agent --target release \
  --build-arg AGENT_BINARY=target/debug/cad-agent -t marker-agent:cad-scale-release .
docker build -f Dockerfile.agent --target source-agent \
  --build-arg AGENT_BINARY=target/debug/cad-agent -t marker-agent:cad-scale-control .
cp cad_samples/source_runner/__main__.py "$scratch/image/original.py"
cp tests/cad_scale_runner_probe.py "$scratch/image/probe.py"
cat > "$scratch/image/Dockerfile" <<'EOF'
FROM marker-agent:cad-scale-release
COPY --chmod=0755 original.py /app/cad_samples/source_runner/original.py
COPY --chmod=0755 probe.py /app/cad_samples/source_runner/__main__.py
EOF
docker build -t marker-agent:cad-scale-probe "$scratch/image"
PYTHONPATH="$PWD" OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 \
  python3 tests/cad_source_scale_benchmark.py \
  --bin-dir "$scratch/api/target/debug" --image marker-agent:cad-scale-probe \
  --source-agent-image marker-agent:cad-scale-control --socket /var/run/docker.sock \
  --evidence "$scratch/cad-source-scale.json"
```

本次 Cloud VFS 空间有限，实际用小型 Linux 测试镜像与只读挂载的公共 CadQuery 2.7.0/OCP 运行库执行同一 runner。HTTP、源码补丁、隔离进程和归档走 #87 的真实路径，墙钟值仅描述该试验环境。
