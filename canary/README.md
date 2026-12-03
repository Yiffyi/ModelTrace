# Canary

Canary 用独立的 Codex 登录目录和全新临时会话，定期采集模型的数字生成指纹。它直接调用本仓库的 Python 评分器并读取 `data/unified_bank.json`。请在保留这些文件的 ModelTrace checkout 中用 uv 运行。

## 配置

下列命令从仓库根目录执行。需要 uv、Python 3.14 和支持 `codex exec --ephemeral --json` 的 Codex CLI。开发验证使用 Codex CLI 0.172.0。

```sh
uv sync --project canary --locked
mkdir -p ~/.config/modeltrace-canary ~/.codex-canary
cp canary/canary.example.toml ~/.config/modeltrace-canary/canary.toml
CODEX_HOME="$HOME/.codex-canary" codex login
```

编辑复制的 `canary.toml`，将 `model` 和 `effort` 设为要巡检的模型及推理强度。Canary 用 `model` 与库中型号比对。专用 Codex 目录可放置 `config.toml` 来配置 provider。如需选择命名配置，在 Canary TOML 中设置 `profile = "probe"`，对应 `$CODEX_HOME/probe.config.toml`。Canary 将模型和推理强度作为每次执行的显式参数。使用自定义 provider 时，在 daemon 环境中提供该 provider 所需的认证。

`interval_seconds` 控制巡检周期，默认 21600 秒。`timeout_seconds` 控制单次 Codex 调用时限，默认 300 秒。`workdir` 是探针使用的工作目录，建议选择工作项目之外的空目录，以便控制加载的项目指令。`database` 指定 SQLite 历史文件。相对路径都按 Canary 配置文件所在目录解析。完整字段见 [配置样例](canary.example.toml)。

## 运行

```sh
uv run --project canary canary check -c ~/.config/modeltrace-canary/canary.toml
uv run --project canary canary run -c ~/.config/modeltrace-canary/canary.toml
uv run --project canary canary history -c ~/.config/modeltrace-canary/canary.toml --limit 20
```

`check` 执行一次，适合验证配置。`run` 在前台常驻，启动后立即检查，并以固定间隔继续。上一轮跨过的调度时间会跳过。同一进程按顺序完成每轮采样和复测。可交给系统服务管理器运行。Ctrl+C 或 SIGTERM 会结束监测。`history` 显示最近的检测及其关联复测。三个命令默认都读取当前目录下的 `canary.toml`。

## 检测结果

每组检测为每条挑战创建新的 `codex exec --ephemeral` 会话，收齐三份有效回答后联合评分。遇到有效数字不足或工具事件时换一条挑战补采，每组最多六次。Codex 执行失败或超时会结束该组并记为采样错误。普通检测产生不一致或拒绝归因时，Canary 立即用全新的一组挑战复测一次。对于指纹库尚未收录的预期型号，首次评分就会记录原因并结束本轮。

日志写入标准错误。SQLite 中每组记录包含时间、请求的模型与推理强度、profile、Codex 版本、指纹库哈希、挑战生成与评分源码哈希、各次尝试的有效数字数量、评分或错误。复测用 `repeat_of` 关联首次检测。中断时已完成的组保留，未完成的组随临时会话丢弃。

| 结果 | 含义 |
| --- | --- |
| `match` | 评分器接受预期模型。 |
| `mismatch` | 评分器接受另一个库内模型。两组均指向同一其他型号时，日志发出指纹偏移提醒。 |
| `abstain` | 证据不足或预期型号尚未收录，记录第一候选及原因。 |
| `error` | 采样失败或有效样本不足，详见诊断。 |

`check` 退出码为 0 表示首次或复测匹配，1 表示归因仍待确认或持续偏移，2 表示配置、采样或存储错误。`run` 遇到单轮采样错误会记录诊断，在下一周期继续。这里检测的信号是数字输出分布的变化，实际任务能力需要另行评测。

## 通知推送

在 `canary.toml` 末尾为每台 Bark 设备或每个飞书群机器人添加一个 `[[notifications]]`。下例让手机只接收确认偏移，飞书群同时接收采样故障。

```toml
[[notifications]]
type = "bark"
device_key = "你的设备密钥"
events = ["drift_confirmed"]
# server = "https://api.day.app"  # 自托管时填自己的服务地址

[[notifications]]
type = "feishu"
webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/你的令牌"
secret = "机器人的签名密钥"  # 启用签名校验时填写，否则省略这行
events = ["drift_confirmed", "check_failed"]
```

| 订阅事件 | 触发时机 |
| --- | --- |
| `drift_confirmed` | 首测和复测均接受同一个其他型号。 |
| `check_failed` | 首测或复测发生采样错误。 |
| `inconclusive` | 复测后仍无法确认归因，或预期型号尚未收录。 |
| `matched` | 首测或复测匹配预期型号。 |

每个渠道省略 `events` 时默认订阅 `drift_confirmed` 和 `check_failed`。配置中的 webhook 和密钥应保存在本机私有的 TOML 文件中。飞书若启用关键词校验，可将 `Canary` 加入允许的关键词。

`canary check` 和 `canary run` 都在本轮最后一组结果写入 SQLite 后推送。每个订阅渠道每轮发送一次，正文附首测和可用的复测记录 ID。投递失败会记入运行日志，其他渠道继续发送。命令退出码仍表示巡检结果。
