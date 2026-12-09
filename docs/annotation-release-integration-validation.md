# 标注回放与源版本发布合流验收

合流以 [#56 源码 Git](https://github.com/hxsf/AI-printed-3D-marker/commit/c55b97a40fbde5e5fb213d33d9397ad68635b78d) 为基底，合入 [#54 文字和箭头](https://github.com/hxsf/AI-printed-3D-marker/commit/4163631ff9327a5ce36c1b622e744314e2d590f0) 及其 [#50 圈选和画笔](https://github.com/hxsf/AI-printed-3D-marker/commit/8f0ebb490a0446d4646be64b216150cc887afd65)。沿用已确认的 [UI／UE](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md#标注审查附件不改模型) 和 schema 8。

## 从单机生产入口复跑

先按[单机启动](single-host-deployment.md)安装 Git、CAD、Bambu Studio CLI、Chromium 及 Python Playwright。在 #56 独立检出编译 `marker-api` 与 `fake-agent`。在合流检出按文档设置 `MARKER_CAD_PYTHON`、`BAMBU_STUDIO`、`BAMBU_PROFILES` 和 rootless Docker socket，再构建并执行：

```sh
./deploy/workbench build
python3 tests/annotation_release_workbench.py \
  --baseline-api /absolute/path/to/pr56/target/release/marker-api \
  --scratch-parent /absolute/path/visible/to/docker \
  --output /tmp/marker-annotation-release
```

脚本在独立目录通过 #56 的 API 导入公开风扇座，保留已发送的面附件、原 Git 对象、实际 H2C 双盘切片、正式发布和一条显式入队记录。停止旧 API 后复制数据，在副本中启动合流生产入口。比较旧 schema、全部行与 BLOB、Git 对象和引用文件，再开始浏览器操作。

要演练已有试用数据，先按[停机备份指南](single-host-deployment.md#停止备份与恢复)保存整个目录。用同一脚本传入 `--trial-backup /absolute/path/to/stopped-backup` 代替 `--baseline-api`。脚本只在独立副本启动候选，逐条检查发布、队列归档及已登记的源提交。

## 同一生产 Chromium 流程

1. 打开固定样件，实际重建并确认 `2.10 mm` 的 C1 切片。回到 C1 模型，用现有工具保存面、边环、圈选、画笔、文字和箭头。在 `Y = 18 mm` 精确剖面翻转观察方向，再保存轮廓以及四种原视图标注。用「发送消息」提交审查附件。
2. 移动当前切面，实际重建 `2.60 mm` 的 C2 并确认它成为当前候选。从对话点回同一条消息里的各附件。原模型的 CAD 身份、原剖面的修订和摘要，以及笔迹位置与方向应保持一致。
3. 选回 C1 的已确认切片，填写 `2.0.0`，从生产浏览器下载。核对 C1 的 Git commit、父链、源码与 CAD 摘要、确认回执和原 3MF 字节。原待打印队列及旧发布保持原样。
4. 关闭服务，复制整个数据目录。用独立副本启动，在新 Chromium 上下文重新点回历史并下载 C1。原标注回放不发起 CAD 重算。源码和 3MF 也从副本读回。

测试使用公开样件、确定性 CAD Agent、真实 CAD 内核和 Bambu Studio CLI。实际试用目录与测试目录分开。用户主机、HTTPS 反代、触控和实体打印设备未纳入本轮验证。
