# 参数草稿浏览器验收

[#30](https://github.com/hxsf/AI-printed-3D-marker/issues/30) · [参数面板规格与 UE-07](https://github.com/hxsf/AI-printed-3D-marker/blob/a6c17adde9452b6e5e29da1a78df179d11bd4780/docs/workbench-ui-ue.md#查看器与可停靠控件) · [参数 HTTP 契约](api-contract.md#版本化手调参数)

从对话打开公开 B 风扇座，在右侧「添加控件」打开「参数」。相应预览有声明时可打开独立参数草稿。草稿复制原有切面和观察位置；公开样件没有已打开切面时，从归档位置开启精确孔位剖面。原标签仍可并排打开。编辑孔深后停顿约 440 ms 自动重建，Enter 可立即提交。「还原孔深」使用打开草稿时的值。未声明参数的版本无输入。重建期间模型、剖面和导航器保留已应用版本。

## 复跑

准备 Node、Python Playwright、Chromium、项目 CAD 依赖、rootless Docker、Bambu Studio 及同版预设。从仓库根目录构建 API 和带 STEP 验收同步点的 Agent。预览使用项目的发行镜像。

```sh
cargo build --locked --bins
npm ci --prefix web
docker build -f Dockerfile.agent --target acceptance \
  --build-arg AGENT_BINARY=target/debug/cad-agent -t marker-agent:ue07-acceptance .
target/debug/marker-api --data-dir ./data/ue07 --bind 127.0.0.1:5312 \
  --cad-python "$(command -v python3)" --agent-image marker-agent:ue07-acceptance \
  --bambu-studio "$BAMBU_STUDIO" --bambu-profiles "$BAMBU_PROFILES"
```

在另一终端启动测试工作台。脚本自行给测试 API 创建公开 A/B 会话，再通过 Chromium 使用工作台。

```sh
MARKER_API_URL=http://127.0.0.1:5312 \
  web/node_modules/.bin/vite --config web/vite.config.ts --host 127.0.0.1 --port 5174 --strictPort web
python3 web/scripts/check-parameter-workbench.py --data-dir ./data/ue07 --output /tmp/marker-ue07
```

| UE-07 场景 | 浏览器断言 |
| --- | --- |
| 打开 A、B 及参数草稿 | A 无可编辑声明。B 的原始档案显示 1.80 mm，精确剖面在 Y = 18 mm 测得同一值。历史 B 模型保留在独立窗格。 |
| 输入 2.10 后立即纠偏至 2.40 | 确认 2.10 的真实 CAD 已导出 STEP，再由浏览器提交纠偏。生成期间继续显示 1.80 mm。胜出尝试的归档更新草稿模型、精确剖面和导航器。 |
| 延迟原执行的真实运行状态响应 | 新版已显示后放行旧回执。模型和剖面仍显示胜出归档。原切面参数、观察翻向和模型相机保持一致。 |
| 越界及真实 CAD 失败 | 输入 6.10 mm 不发写请求。2.70 mm 构建和接替容器均在进入 CAD 后终止，页面显示失败并保留 2.40 mm。 |
| 回看原切片与本机队列 | 原 B 历史标签仍显示同一快照。原确认的 H2C 切片可从对话打开，队列记录与原归档文件摘要一致。 |

[浏览器记录](../web/evidence/ue07.json) · [草稿与历史并排截图](../web/evidence/ue07-draft.png)
