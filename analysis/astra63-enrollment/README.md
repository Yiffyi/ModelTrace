# GPT-6.3 Astra 入库测试 · 2026-12-13

49 条候选来自 24 个账号，共 15,927 个有效数字，数字序列全部不同。全部使用 GPT-6.3 Astra 的 disabled 档位，覆盖约 29 分钟。18 个账号的 36 条回复（11,682 个数字）写入 GPT 参考集，另外 6 个账号的 13 条始终留出。留出包含唯一能提供 3 条回复的账号。新参考行及评测文件均已去除邮箱。

## 正式库

原有各型号的训练数据全部保留，联合库现有 23 个型号。使用 Canary 的严格型号第一候选，以及上游 v6 默认阈值分别统计。[逐条回放](production.json)

| 同一账号的回复数 | 第一候选为 6.3 Astra | v6 阈值确认正确 | 阈值确认错误 | 拒绝归因 |
| --- | --- | --- | --- | --- |
| 1 | 11/13 | 10/13 | 1/13 | 2/13 |
| 2 | 6/6 | 5/6 | 0/6 | 1/6 |
| 3 | 1/1 | 1/1 | 0/1 | 0/1 |

单份的两次第一候选错误均为 6.2 Astra。分组在同一行内互不重叠，不同样本数的测试复用了同一批回复。按采集时间回放当前 Canary 提前停止设置（最大 3 份，阈值 90%），2 个账号在第二份达到阈值，其余 4 个账号只有两份可用且均未过阈值，实际巡检会继续请求第三份。[按时间回放](early-stop.json)

## 近邻双向验证

额外训练两份实验联合库，在两份库中都从 6.2 Astra、6.2 Sol 的各 21 条参考数据中排除同样的挑战，共各留出 7 条。两份实验库唯一的训练差别是是否加入 36 条 6.3 样本。下表为第一候选命中数。[同划分旧模型对照](control.json) · [加入 6.3 后](validation.json)

| 真实型号 | 单份，加入前 → 加入后 | 双份，加入前 → 加入后 |
| --- | --- | --- |
| 6.2 Astra | 7/7 → 5/7 | 3/3 → 3/3 |
| 6.2 Sol | 5/7 → 6/7 | 3/3 → 3/3 |
| 6.3 Astra | 0/13 → 12/13 | 0/6 → 6/6 |

6.2 Astra 有 2 条被排为 6.3，其中 1 条超过 v6 归因阈值。加入 6.3 后，6.2 Sol 的单份和双份测试都被 v6 默认阈值拒绝归因。6.2 的账号标识缺失，双份组合按提示词和样本 ID 排序。正式库恢复了这两种 6.2 型号全部旧参考数据，所以引用反向误判时应使用实验库结果。

这些测试覆盖本批账号、提示词和推理档位组合。历史 6.2 样本以 low 为主，另有 high，来源和提示词与新收集的数据有差异。还需另一时段或相同采集条件的新样本检验泛化。

## 复现

在仓库根目录运行。当前分析已保存固定划分，直接使用 training-6.3.jsonl 和 holdout.jsonl 即可回放，原始候选文件继续增长时可保留此快照。prepare.py 记录当时的划分方法。使用 NumPy 2.5.5 和 SciPy 1.18.1 建库。

```sh
export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1
folder=analysis/astra63-enrollment
uv run --no-project --python ./canary/.venv/bin/python --with scipy==1.18.1 python "$folder/fit.py" --kind validation --output "$folder/validation-bank.json"
canary/.venv/bin/python analysis/astra63-eval.py --bank "$folder/validation-bank.json" --holdout "$folder/holdout.jsonl" --output "$folder/validation.json"
canary/.venv/bin/python analysis/astra63-eval.py --bank data/unified_bank.json --holdout "$folder/holdout-6.3.jsonl" --output "$folder/production.json"
```

fit.py 的 control 模式拟合同划分的旧模型对照，production 模式保留原始 6.2 参考数据，gpt 模式仅构建 GPT 子库。baseline.json 单独记录仓库入库前的正式库，它已见过 6.2 对照数据。验证环境中 Canary 的 83 项测试通过，正式联合库与网页静态镜像逐字节一致。
