# Canary

Canary 用独立的 Codex 登录目录和全新临时会话，定期采集模型的数字生成指纹。它直接调用本仓库的 Python 评分器并读取 `data/unified_bank.json`。请在保留这些文件的 ModelTrace checkout 中用 uv 运行。

## 配置

下列命令从仓库根目录执行。需要 uv、Python 3.14 和 Codex CLI。默认后端使用 `codex exec --ephemeral --json`。App Server 后端已用 Codex CLI 0.174.0 验证。

```sh
uv sync --project canary --locked
mkdir -p ~/.config/modeltrace-canary ~/.codex-canary
cp canary/canary.example.toml ~/.config/modeltrace-canary/canary.toml
# 使用 Codex 登录态巡检时执行。CPR 模式使用 Canary 管理的 probe API 密钥。
CODEX_HOME="$HOME/.codex-canary" codex login
```

编辑复制的 `canary.toml`，将 `model` 和 `effort` 设为要巡检的模型及推理强度。Canary 用 `model` 与库中型号比对。专用 Codex 目录可放置 `config.toml` 来配置 provider。使用 `exec` 后端时，可设置 `profile = "probe"` 选择 `$CODEX_HOME/probe.config.toml`。使用 App Server 后端时，将 Codex 设置放在专用 `$CODEX_HOME/config.toml`，并省略 `profile`。Canary 将模型和推理强度作为每次执行的显式参数。使用自定义 provider 时，在 daemon 环境中提供该 provider 所需的认证。

`timeout_seconds` 控制单次 Codex 调用时限，默认 300 秒。到达时限时，Canary 将已收到的回复作为截断样本进行校验。完整数字足够时照常参与检测和提前结束判断，数字不足或回复为空时按现有采样预算补采。App Server 可保留流式回复中的完整数字，exec 可保留已经输出的回复事件。SQLite 采样记录用 `timed_out = true` 标记超时。

`workdir` 指定 `exec` 后端的探针工作目录，建议选择工作项目之外的空目录，以便控制加载的项目指令。App Server 每次采样都在 `/tmp` 下创建独立的临时工作目录，并在采样结束后删除。`database` 指定 SQLite 历史文件。相对路径都按 Canary 配置文件所在目录解析。完整字段见 [配置样例](canary.example.toml)。

### 定时巡检

在 `canary.toml` 顶层设置五字段 cron 表达式，依次为分钟、小时、月中日期、月份和星期。`timezone` 使用 IANA 时区名。下面的配置在新加坡时间每天 08:00 和 20:00 开始巡检。

```toml
cron = "0 8,20 * * *"
timezone = "Asia/Singapore"
```

默认表达式为 `0 */6 * * *`，默认时区为 `UTC`，每天在 00:00、06:00、12:00、18:00 触发。每半小时巡检一次可设 `cron = "*/30 * * * *"`。常驻进程会打印下一次巡检的当地时间和时区。Bark 和飞书通知也按 `timezone` 显示事件时间及轮次的起止时间。

### 通过 codex-proxy-rs 轮询账号

在 CPR 中准备待测组并取得管理员 API 密钥。把以下表加入同一个 `canary.toml`。待测组、漂移组和中间组填写 CPR 中对应记录的完整名称，区分大小写。配置文件含管理员凭证，请只给运行 Canary 的用户读取权限。

```toml
[cpr]
base_url = "http://127.0.0.1:8080"
admin_api_key = "YOUR_ADMIN_API_KEY"
target_group_name = "Target Accounts"
probe_prefix = "@canary/probe"
workers = 1  # 可选，默认同时检查 1 个账号
spot_check_probability = 0.1  # 例：正常组每个账号有 10% 的概率跑完整指纹；默认 1.0
timeout_seconds = 10  # CPR 管理 API 连接、读写和等待连接池的超时（秒）
max_retries = 2  # 每个请求额外重试的次数
retry_delay_seconds = 1  # 两次尝试之间的固定等待（秒）
# 启用漂移跟踪时，以下两项都填写 CPR 中已有的组名
# drift_group_name = "Drift Accounts"
# recovery_group_name = "Recovery Accounts"
provider_name = "my-cpr"  # 可选，默认 "canary_cpr"
```

`base_url` 填 CPR 服务根地址。`workers` 是并发检查的账号数上限，接受正整数，默认 1。每个 worker 使用独立的 probe 组和客户端密钥，两者均命名为 `<probe_prefix>:<worker 编号>`，编号从 1 开始。例如 `workers = 2` 时，上述前缀会得到 `@canary/probe:1` 和 `@canary/probe:2`。为每个 Canary 实例选择独占的前缀，并给待测组和漂移组使用不同于这些派生名称的组名。

每轮开始时，Canary 用管理员凭证查找资源，按需创建并启用各 worker 的 probe 组和客户端密钥，将各密钥限定到该 worker 的组。Canary 分页读取待测组的全部账号，按轮初的状态计数，将 `normal` 账号排入本轮检测。绑定前会再次检查账号状态，状态变化的账号会跳过。

上述三个 HTTP 设置仅作用于 CPR 管理 API。顶层 `timeout_seconds` 单独控制 Codex 采样时限。查询和设置账号分组等可重复的请求，在超时、网络中断或 HTTP 502、503、504 时重试。默认最多尝试 3 次，设 `max_retries = 0` 可关闭重试。超时和等待时间均支持小数秒。

创建分组或密钥时，连接尚未建立的失败可直接重试。若请求可能已送达，Canary 会按名称查询创建结果，找到后继续使用，查不到则报告本轮准备失败。下轮准备时会重新检查已有资源。

`provider_name` 指定 Codex 会话访问 CPR 时使用的自定义 provider。Canary 用这个名称设置 `model_provider` 和对应的 `model_providers` 条目。

每个 worker 一次只处理一个账号。切换时先移除自身 probe 组的残留成员，再将目标账号加入组中，保留账号的其他分组。只有回读确认组内恰好包含该账号时，才开始逐次采样。每个账号独立使用 `max_samples` 和提前结束阈值。切换或采样失败会留下错误记录，worker 继续处理下一个账号。每个阶段结束后清理 probe 组，进程被强制终止时会在下一轮处理残留。日志、历史及通知均以邮箱标识账号。CPR 未提供邮箱时，显示“邮箱未提供”。`check` 的退出码取整轮最高值，`run` 在下一周期重新读取账号名单。

#### 跟踪漂移账号

在 CPR 中准备漂移组和中间组，在 `[cpr]` 中分别填写 `drift_group_name` 和 `recovery_group_name`。三个业务组使用不同名称。每次转组只替换源组，保留账号的其他分组。

| 当前分组 | 指纹匹配 | 命中已启用的漂移规则 | 其他检测故障 |
| --- | --- | --- | --- |
| 待测组 | 留在待测组 | 移入漂移组 | 留在待测组 |
| 漂移组 | 移入中间组 | 留在漂移组 | 留在漂移组 |
| 中间组 | 移回待测组，并发送恢复通知 | 移回漂移组 | 留在中间组，下轮复查 |

每轮先检查待测组并发送总结，再依次检查中间组和漂移组。每个正常账号一轮最多检查一次，从漂移组进入中间组的账号最早在下一轮复核。中间组和漂移组均使用完整指纹检测，沿用现有提前停止阈值和宽容正则。两个组只在成功移回待测组后发送恢复通知。单账号手动检查也按账号当前所在组执行一次转组判断。

### 巡检规则

在 `canary.toml` 中通过 `[rules].enabled` 选择已定义的规则。省略 `[rules]` 时默认启用 `fingerprint_drift`。设置 `enabled = []` 可停用规则动作，评分、结果通知、巡检统计和漂移组复查照常运行。

```toml
[rules]
enabled = ["fingerprint_drift", "upstream_overloaded", "effort_unsupported"]
```

| 规则 | 触发条件和结果 |
| --- | --- |
| `fingerprint_drift` | 当前检查的最终结果为 `mismatch`。 |
| `upstream_overloaded` | App Server 的 `error.additionalDetails` 包含 `Our servers are currently overloaded` 时结束该项采样，包括 `willRetry = true` 的事件。 |
| `effort_unsupported` | 指纹请求本身明确被上游拒绝所请求的 disabled 档位时，立即触发漂移规则。Codex 的 `effort = "persistent"` 会发送该值。 |

### 正常组抽查和漂移组恢复

CPR 待测组每个状态正常的账号每轮独立抽签一次，两种路径均使用顶层 `model`、`effort` 和原有数字挑战。

- 抽中时运行完整指纹流程，并将各次采样回复保存为 JSONL。指纹按 `max_samples`、`early_stop_probability` 及可选的 `accepted_model_pattern` 判定。
- 未抽中时只发一次相同类型的指纹请求，在收到首段非空可见回复时中断，记录为「响应正常」。首段回复前的上游错误仍参与规则判断。
- 中间组和漂移组对每个正常账号都执行指纹评分，沿用相同的采样上限、宽容正则和提前确认阈值。只有评分匹配且转组成功才发出恢复通知。

`[cpr].spot_check_probability` 接受 0 到 1（含端点），默认 1 表示全量指纹检测，0 表示待测组全部进行快速检查。小于 1 时使用 `backend = "app-server"` 接收可见输出增量。直连模式始终进行指纹评分。

### 保存完整指纹回复

正常组抽中的回复自动保存。顶层设置 `keep_full_replies = true` 可同时保存中间组、漂移组与直连模式的回复。需要保存时，单次挑战等模型自然结束或达到 `timeout_seconds`，并跳过 `max_output_chars_per_sample` 字符上限。超时的部分文本原样留档，完整且达到数字数量门槛的样本标为 `strict_valid = true`。原始协议 trace 仍由 `app_server_trace_dir` 独立控制。

回复追加到 SQLite 数据库旁的 `effort-samples/`，每个请求型号一个 JSONL 文件，含提示词、原文、账号邮箱、模型、档位和质量标记。例如 GPT-6.3 Astra 的文件为 `effort-samples/gpt-6.3-astra.jsonl`。建库前按可信来源筛选 `strict_valid` 样本，再将选定记录合并到参考数据。

### 采样上限和提前确认

以下示例将每轮有效样本上限设为 5，提前结束阈值设为 95%。

```toml
max_samples = 5
early_stop_probability = 0.95
```

`max_samples` 是每组有效样本上限，默认 3，最小 1。每收到一份有效回答，就用本组迄今收集的全部有效回答重新评分。`early_stop_probability` 接受 0 到 1 之间的值（含端点），比较的是库内第一候选的绝对概率。例如，阈值为 0.95 时，若前两份合并得分为 0.93，前三份合并得分为 0.97，就在第三份结束本轮。恰好等于阈值且仍有采样额度时，继续采集下一份。

越过阈值或达到上限时，都根据累计评分的第一候选判定匹配或漂移。省略阈值时采满上限。超过三份时，评分器会使用全部样本，并沿用库中三份及以上样本的校准参数。

### 宽容模式

在 `canary.toml` 顶层设置 `accepted_model_pattern`，允许累计评分的第一候选通过正则匹配。例如，请求 `gpt-6.2-sol` 时，也接受实测的 `gpt-6.2-astra`。

```toml
accepted_model_pattern = 'gpt-6\.2-astra'
```

Canary 先比较第一候选与 `model`，也接受完整型号符合正则的第一候选，即使 `model` 尚未收录。正则默认区分大小写，可加 `(?i)` 忽略大小写。提前结束仍使用第一候选自身的概率，只有超过 `early_stop_probability` 才在样本上限前确认。补采耗尽且有效样本不足仍判为漂移。这套判定同时用于待测组巡检以及中间组、漂移组的复查。

### App Server 后端和输出上限

在 `canary.toml` 顶层设置 `backend = "app-server"`，可为每次采样设置可见输出上限。默认后端是 `exec`，省略上限时生成自然结束或受 `timeout_seconds` 限制。

```toml
backend = "app-server"
max_output_chars_per_sample = 1800
```

App Server 为每条挑战开启独立临时会话，并在 `thread/start` 发送 `environments: []`，关闭会话的执行环境访问。上限按 Unicode 字符计数，包括数字、分隔符和换行。达到上限时，Canary 请求中断并裁去多出的字符和末尾可能残缺的数字。上游可能在收到请求前继续生成少量内容，因此该配置约束的是本地保留的可见文本。计费 token 和不可见的推理 token 不在该上限内。 [App Server 协议](https://developers.openai.com/codex/app-server/)

建议从 1,800 字符起步，给常规样本留足空间。截断后的数字达到原挑战的校验门槛时，样本仍参与累计评分和提前结束判断。数字不足时按常规样本补采，用尽尝试次数后按有效样本不足判为漂移。检测记录保存是否截断、收到的字符数和实际保留的字符数。

### 记录 App Server 原始交互

排查上游错误时，在 `canary.toml` 顶层加入以下配置。

```toml
backend = "app-server"
app_server_trace_dir = "logs/app-server"
```

每次采样在该路径下创建一个独立子目录，其中的 `stdin`、`stdout`、`stderr` 分别保存 Canary 发出的请求和回复、App Server 的协议输出和标准错误。三个文件都按原始字节写入，保留换行和非 UTF-8 内容。没有数据的流对应空文件。

相对路径按配置文件所在目录解析。可以从运行日志或 SQLite 检测记录的 `attempts[].trace_dir` 找到对应采样。App Server 检测记录的 `workdir` 为临时目录的父目录 `/tmp`，具体目录见交互记录中 `thread/start` 的 `cwd`。记录可能含提示词、路径或上游返回的敏感内容。POSIX 系统上新建的记录文件仅供当前用户读写。

## 运行

```sh
uv run --project canary canary check -c ~/.config/modeltrace-canary/canary.toml
uv run --project canary canary check -c ~/.config/modeltrace-canary/canary.toml -a user@example.com
uv run --project canary canary run -c ~/.config/modeltrace-canary/canary.toml
uv run --project canary canary history -c ~/.config/modeltrace-canary/canary.toml --limit 20
```

`check` 立即执行一次，适合验证配置。`run` 在前台等待下一个 cron 时刻，每轮完成后按当前时间计算下一次触发点。巡检轮次依次运行，期间错过的触发点会跳过。可交给系统服务管理器运行。Ctrl+C 或 SIGTERM 会结束监测。`history` 显示最近的检测结果和样本数。三个命令默认都读取当前目录下的 `canary.toml`。

在 `canary/` 目录中运行 `uv run canary check -a user@example.com`，即可按完整邮箱在 CPR 的三个巡检分组中选取一个正常账号。长选项为 `--account`。手动指定的账号走完整指纹检测，沿用提前停止、回复保存、转组和该组的通知规则。单账号结果写入历史，整轮总结仅在全组巡检时发送。手动检测使用独立的 `<probe_prefix>:manual` 探针组和密钥。

## 检测结果

每条挑战使用新的临时会话。常规输出的有效数字不足或出现工具事件时，换一条挑战补采。每组最多尝试 `2 × max_samples` 次。用尽尝试次数仍缺少有效样本时，记为漂移，并记录实际有效样本数。有部分有效样本时保留累计候选和概率，零份有效样本时这两个字段为空。每组采样结束后记录结果，并向订阅该事件的渠道推送。

日志以 Loguru 默认格式写入标准错误，在终端显示颜色。要同时保存纯文本日志，在 `canary.toml` 顶层（各个表之前）设置 `log_file = "logs/canary.log"`。相对路径按配置文件所在目录解析，每次运行向同一文件追加。错误详情按实际内容输出，可能包含 URL 或凭证。

SQLite 的 `checks` 表每行保存一次检测结果。CPR 单账号记录同时保存内部账号 ID 和当时的邮箱。每条记录包含时间、请求的模型与推理强度、profile、Codex 版本、指纹库哈希、挑战生成与评分源码哈希、各次尝试的有效数字数量、评分或错误。评分中保存第一候选、绝对概率、累计有效样本数、采样上限和提前结束阈值。中断时已完成的组保留，未完成的组随临时会话丢弃。

SQLite 的 `check_actions` 表通过 `check_id` 关联检测结果，保存 `rule_id`、`attempt_id`、`action`、`reason`、`status` 和 `detail`。转组开始前状态为 `pending`，结束后更新为 `succeeded` 或 `failed`，跳过的动作为 `skipped`。恢复转组也写入该表。实时命中的原始错误和 `willRetry` 可在对应采样的 `attempts[].rule_evidence` 中查看。

| 结果 | 含义 |
| --- | --- |
| `responsive` | 快速检查已收到助手可见回复。 |
| `match` | 累计评分的第一候选与预期模型相符，或符合 `accepted_model_pattern`。 |
| `mismatch` | 第一候选未通过型号判定，或补采耗尽后有效样本不足。均判为漂移，记录中附原因。 |
| `error` | Codex 执行失败或 CPR 操作失败，记录中附故障详情。 |

`check` 遇到漂移返回 1，遇到配置、执行、CPR 或存储故障返回 2，其他情况返回 0。`run` 遇到单轮采样错误会记录诊断，在下一周期继续。这里检测的信号是数字输出分布的变化，实际任务能力需要另行评测。

## 通知推送

在 `canary.toml` 末尾为每台 Bark 设备或每个飞书群机器人添加一个 `[[notifications]]`。下例让手机接收指纹漂移和恢复提醒，飞书群同时接收故障及待测组总结。

```toml
[[notifications]]
type = "bark"
device_key = "你的设备密钥"
events = ["drift_confirmed", "recovered"]
# server = "https://api.day.app"  # 自托管时填自己的服务地址

[[notifications]]
type = "feishu"
webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/你的令牌"
secret = "机器人的签名密钥"  # 启用签名校验时填写，否则省略这行
events = ["drift_confirmed", "check_failed", "recovered", "round_summary"]
```

| 订阅事件 | 触发时机 |
| --- | --- |
| `drift_confirmed` | 第一候选未通过型号判定、补采耗尽后有效样本不足，或该请求命中 `effort_unsupported`。 |
| `responsive` | 快速检查已收到助手可见回复。 |
| `check_failed` | 采样失败、命中 `upstream_overloaded`，或 CPR 配置同步、账号切换、转组及清理失败。 |
| `matched` | 达到采样上限或提前确认时，第一候选通过型号判定。 |
| `recovered` | 中间组账号复核匹配且成功移回待测组。 |
| `round_summary` | 待测组巡检结束后发送一次，汇总匹配、漂移、失败与跳过的数量，CPR 模式下另附待测分组的账号状态统计。直连模式每轮也发送一次。 |

每个渠道省略 `events` 时默认订阅 `drift_confirmed`、`check_failed` 和 `recovered`。已显式配置 `events` 的渠道，可将 `recovered` 加入列表来接收恢复提醒。配置中的 webhook 和密钥应保存在本机私有的 TOML 文件中。飞书若启用关键词校验，可将 `Canary` 加入允许的关键词。

`canary check` 和 `canary run` 都在单次检测结果写入 SQLite 后推送对应事件，正文附记录 ID。只想接收汇总时，设置 `events = ["round_summary"]`。Bark 使用 Markdown 正文，飞书使用 Markdown 消息卡片。时间均按配置的 `timezone` 显示。

总结标题形如 **🔴 Canary 巡检总结 · 匹配 10/12**。分母是实际检查数。含快速检查通过的账号时，标题汇总通过数，正文分别统计「响应正常」和「指纹匹配」。跳过的账号单独计数。全数匹配为 🟢，出现漂移或故障为 🔴，其余账号均匹配但有跳过、或整轮无可测账号时为 🟡。

CPR 总结在待测组账号处理与清理结束后发送，先展示待测分组名及轮初六类账号的数量（正常、限流、额度耗尽、额度暂停、已停用、错误），再展示待测组的巡检结果。准备失败时，正文注明统计未取得，准备和清理故障也会在总结中列出。完整故障详情可在历史记录中查看。投递失败会记入运行日志，其他渠道继续发送。
