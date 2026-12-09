# #60 / #64 本地回放集成候选

冻结基线为 #77 Web `30d193b2359b9ee11d1f7fee9f73a8b7ef1ee532`，其 API/Agent 来自 #74。该基线的普通样件孔深入口没有 #63/#67 的多工具回放。此候选移植回放和归档恢复能力，保留基线对即时回执、快速纠偏、源码归档和预览 Viewer 的实现。

公开 B 样件的原评审标注入口接受孔深命令。现有尝试卡显示回放标记、简短回复及真实清单读取和原生引用解析进展。预览与固定精确剖面用 CAD 内核生成。每个测试在一次性公开数据库和随机 loopback 端口启动生产工作台。

按单机文档准备 Rust、Node、CAD Python、Bambu CLI 和 rootless Docker。测试另需 Python Playwright 和 Chromium。从候选根目录执行：

```sh
cargo build --locked --release --bins
npm ci --prefix web
npm run --prefix web build
export MARKER_WEB_DIR="$PWD/web/dist"
export MARKER_AGENT_IMAGE=marker-agent:private-replay-acceptance
export MARKER_DOCKER_SOCKET=/var/run/docker.sock
docker --host "unix://$MARKER_DOCKER_SOCKET" build -f Dockerfile.agent \
  --target acceptance -t "$MARKER_AGENT_IMAGE" .
export PYTHONPATH="$PWD/web/scripts"
python3 tests/scripted_replay_workbench.py --scratch-parent "$SCRATCH_PARENT" --output /tmp/replay-before
python3 tests/agent_receipt_recovery.py --scratch-parent "$SCRATCH_PARENT" --output /tmp/replay-after
```

验收镜像仅增加 STEP 导出暂停点。第一个脚本在归档前杀掉受管容器并验证接替、精确剖面和旧写入围栏。第二个脚本验证即时回执、归档后接替不再创建预览、相同剖面重试和快速连续纠偏。两者默认由脚本启用回放。公开样件在测试结束清理，日志与证据输出到指定目录。
