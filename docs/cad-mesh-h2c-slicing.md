# 192 孔托框的 H2C 切片对照

在 #92 `368d579` 上，从同一份公开合成托框 BREP 重建两档网格。线性偏差均为 0.05 mm，角向偏差分别为 0.12 rad 和 0.28 rad。0.28 rad 的 STL 摘要与 #92 的受管 Agent 候选一致。0.12 rad 参考超过预览归档限额，因此直接走切片适配器。[网格和归档验收](cad-mesh-tolerance-benchmark.md) · [机器可读汇总](evidence/cad-mesh-h2c-slicing.json)

使用 Bambu Studio CLI `02.09.02.62`、Bambu Lab H2C 0.4 nozzle、Bambu PETG Basic、`0.20mm Standard @BBL H2C` 和 Textured PEI Plate。两档都是单盘正放，中心 `(165, 160) mm`，关支撑、自动重排和转向。所有切片的生效配置除验收作业标记外一致。

| 路径 | 次数 | 估时（时:分:秒） | 用料 | 支撑 |
| --- | ---: | --- | ---: | ---: |
| 0.12 rad 参考，直接切片 | 3 | 4:09:09–4:10:53 | 130.3143 g | 0 g |
| 0.28 rad 候选，直接切片 | 3 | 4:06:58–4:07:34 | 130.2807–130.2814 g | 0 g |
| 0.28 rad 候选，工作台归档后切片 | 2 | 4:08:11–4:09:15 | 130.2807 g | 0 g |
| 逐字节复用首次 API 切片的 CLI 输入和预设 | 2 | 4:07:09–4:07:20 | 130.2814 g | 0 g |

## 切片实际输入

API 的两次试验均核对归档下载的 STL、模型审批绑定的 STL SHA-256、适配器调用 CLI 前读取的 STL，以及归档切片收据。逐点逐三角形核对 CLI 输入 3MF 的几何与 STL 相同，放置与指定变换一致。候选直接重建的输入 3MF 各成员内容与首次 API 输入一致，ZIP 容器时间戳不同。两次逐字节复跑使用 API 归档的原始输入 3MF 和原预设。JSON 保存两档网格的 SHA-256、审批绑定的 manifest 和 STL 摘要，以及实际交给 CLI 的输入 3MF 和切片收据摘要。

## 孔和外轮廓

十次切片均为 69 层。以现有工作台解析器读取 G-code，在托框底板的 25 层逐层核对了 192 个孔周的壁线，每孔覆盖至少 358.75°。未在名义孔半径 2.6 mm 内发现挤出中心线，也没有支撑刀路。

两档的外轮廓包围框一致。以逐孔最小壁线径向距离折算中心线直径，两档最大差约 0.010 mm。每层沿 720 条射线采样外墙，49,612 对共同命中中，最大的径向差约 0.025 mm。候选经 API 和直接切片时，这两项差值均为零。测量对象是 G-code 储存的挤出中心线。实物孔径、装配和打印质量仍未经打印验证。

相同候选从归档与直接路径得到一致的几何输入、工艺、摆放和上述刀路量测。但 G-code 字节、走刀顺序和估时会随重复切片变化，在输入 3MF 和预设字节相同的复跑中也观察到变化。这组结果不足以把估时差单独归因于网格公差。用料差约 0.034 g。

## 复跑

从此草稿检出运行。需能导入 CadQuery 2.7.0、OCP 7.8.1.1.post1 和 NumPy 的 Python 3.12，Node.js 24，以及本机 Bambu Studio CLI 和同版本 BBL 预设目录。`BAMBU_STUDIO` 指向 CLI，`BAMBU_PROFILES` 指向 BBL 目录。各次切片只写入本地验收输出。工作台路径使用临时数据库及 loopback API，止于准备好的切片收据。

```sh
cargo build --locked --release --bin marker-api
out=$(mktemp -d)
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
for phase in prepare slice repeat; do
  python3 tests/cad_mesh_slice_benchmark.py "$phase" --output "$out" \
    --studio "$BAMBU_STUDIO" --profiles "$BAMBU_PROFILES"
done
node tests/cad_mesh_slice_toolpaths.mjs "$out"
```

`prepare` 校验冻结 BREP 并重建两档 STL。`slice` 运行 API 候选、直接候选和直接参考三条主路径。`repeat` 增加同设置的重复试验和逐字节复跑。分析输出位于 `toolpath-evidence.json`，CLI 输入核验记录位于 `cli-invocations.jsonl`。估时按次保存，复跑无需匹配原始估时或整个 G-code 摘要。
