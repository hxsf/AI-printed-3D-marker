# 风扇座手调参数 API 验收

关联 [Issue #30](https://github.com/hxsf/AI-printed-3D-marker/issues/30)，以 #28 `af7bc17` 为基线。该增量交付版本化参数声明和真实 CAD 重建接口。Web 面板及活动视图的联动留待视觉稿确认后接线。

## 在独立数据目录复跑

从仓库根目录准备 Rust、安装了 `cad_samples/requirements.txt` 的 Python、rootless Docker，以及 Bambu Studio 02.09.02.62 和配套 BBL 预设。[运行依赖](mvp-integration-validation.md)

```sh
cargo build --locked --bins
docker build -f Dockerfile.agent --target acceptance \
  --build-arg AGENT_BINARY=target/debug/cad-agent -t marker-agent:parameters-acceptance .
python3 tests/manual_parameters_http.py --image marker-agent:parameters-acceptance \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES" \
  --evidence /tmp/manual-parameters-http.json
```

专用云容器需要代理 CA 时，可为镜像构建添加 `--secret id=build_ca,src=/etc/ssl/certs/ca-certificates.crt`。验收用临时 API 端口和 SQLite 数据目录。acceptance 镜像的真实 CAD 子进程在完成 STEP 导出后暂停，由验收脚本在合适的时点放行。发行镜像无需此同步点。

## 验收内容

- A 样件和旧式 STL 没有可编辑声明。原 B 版声明孔深 **1.80 mm**。在生成前拒绝未知参数、越界和不符合步进的数值、表达式、额外脚本字段及未变值。
- 从尚无标注的 B 版启动 **2.10 mm** 构建。真实 CAD 运行期间纠偏为 **2.40 mm**。以 2.40 mm 的执行修订提交真实但参数错误的 2.10 mm 成果，返回 422；以旧执行修订迟交相同成果，返回 409。
- 下载胜出修订的完整 GLB。用同一预览的归档 BREP 在 `Y = 18 mm` 求交，测得指定孔壁 **2.40 mm**，原版剖面为 **1.80 mm**。
- 以胜出候选为下一次手调基准。终止该实际 CAD 子进程所在容器，再终止第一次自动接替的容器。API 报告尝试失败并保留已成功的 2.40 mm 快照。
- 原标注、原几何资产、真实 H2C 双盘切片确认与队列均从原 ID 读回。入队时冻结的 19 份文件与变更前逐字节一致。

[HTTP 实测记录](evidence/manual-parameters-http.json) · [HTTP 契约](api-contract.md#版本化手调参数) · [架构](architecture.md#手调参数与候选归档) · [状态机](state-machines.md#手调-cad-参数)

范围为公开风扇座的单一孔深、受管本机 CAD 与固定 H2C 验收预设。通用 CAD 参数、浏览器视图联动、已中断 API 进程的自动续跑以及实体打印不在本次验证范围。
