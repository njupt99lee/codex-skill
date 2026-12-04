# 离线工具的数据契约

## 计划输入

`make_plan.py` 只读取 profile JSON 并生成平台操作清单；它不连接平台或模型。参考 `assets/profile.example.json`，所有示例数值必须在本次任务中重新核对。

| 字段 | 含义 |
|---|---|
| `schema_version` | 整数 1 |
| `execution_mode` | 固定 `platform-ui` |
| `model_label`, `hardware_label`, `target` | 模型、硬件与平台资源说明；节点和设备 ID 使用字符串数组（如 `"0"`）；空目标只允许生成草案，执行前必须选定实际部署和设备 |
| `baseline_parameters` | 原始部署参数，至少含正整数 `max_num_seqs`、`max_num_batched_tokens`、`max_model_len`；其余参数静态保留 |
| `parameter_candidates` | 仅支持上述两项调度参数的正整数离散候选；不包含 `max_model_len` 搜索 |
| `scenarios` | 唯一 `id`、目标 `input_tokens/output_tokens`、`cache_state`、`dataset_id`、`ignore_eos` |
| `concurrency` | 固定参数容量测试的初始粗扫并发档位；不代表完整搜索或最终容量 |
| `tuning_probe_concurrency` | 参数搜索时保持一致的探测并发档位 |
| `repetitions` | 每配置／场景／并发正式轮数，默认1；额外异常复测先询问用户 |
| `minimum_requests`, `requests_per_concurrency` | 请求数取二者推得的最大值，默认 `max(50, 10×C)` |
| `warmup_requests` | 每次运行的预热请求数下限，默认 10；平台中仍需核验是否稳定 |
| `max_configurations`, `max_runs`, `max_total_requests` | 配置数、运行数和正式＋预热请求总预算，默认 16／120／100000 |
| `slo` | TTFT／TPOT p99 毫秒阈值及失败率 0–1；未知写 `null`，不能填任意值冒充业务要求 |

`capacity` 只使用 baseline；`tune/one-factor` 为 baseline 加单变量候选；`tune/grid` 为 baseline 加候选笛卡尔积。并发档位去重后升序排列，候选参数按输入顺序去重；超过预算、非法数值或目标输入＋输出大于上下文上限会被拒绝。脚本不要求输入长度小于 token 调度预算，也不要求客户端并发小于序列上限。

输出保留完整 profile、参数组合、每轮目标、请求数与工作负载指纹，状态均为 `planned`，没有测量值。`configuration_id` 是参数摘要，`workload_fingerprint` 是负载说明的摘要；它们不替代真实部署日志。模型修订、资源、引擎、代理、采样等变动时，分析阶段应建立新的完整比较指纹。

场景长度依据、主场景／边界／诊断角色及输出停止条件应随 profile 或任务证据保存。示例长输入／长输出组合只用于生成探索性计划，不能当作实际业务分布。冻结配置完成粗扫后，使用 [capacity-search.md](capacity-search.md) 与 `refine_capacity.py` 继续并发细化，不用静态清单的最高成绩冒充完整搜索。

## 结果输入

`analyze_results.py` 接受如下结构，不直接兼容任意版本的上游 JSON：

```json
{"schema_version": 1, "runs": []}
```

每条 run 的字段：

| 字段 | 类型与约定 |
|---|---|
| `run_id` | 非空唯一字符串，关联平台测试 ID 和本地证据 |
| `configuration_id` | 非空字符串，对应真实生效参数；变参必须更换 |
| `scenario_id` | 非空字符串，说明输入输出／任务场景 |
| `workload_fingerprint` | 非空字符串；覆盖模型与引擎修订、设备资源、数据集／种子、模板、采样、推理、缓存、超时、链路和统计定义；纯调度候选变化放在 configuration_id，其他可比性条件保持一致 |
| `source` | `platform-ui`、`vllm-bench-serve` 或 `guidellm`；后两者只表示既有导出来源，不授权 CLI 执行 |
| `measurement_kind` | `measured` 为实际跑出的记录；`synthetic` 为人为虚构的工具样例。使用随机数据集的真实压测仍是 measured |
| `concurrency`, `repetition` | 正整数；并发是客户端请求并发，不是 max-num-seqs |
| `status` | `completed`／`failed`／`skipped`；planned 不是结果，不能直接分析 |
| `duration_s` | completed 必填，实际计时区间，正数秒，不含独立预热 |
| `requested`, `succeeded`, `failed` | completed 必填整数；requested>0，成功＋失败＝请求总数。未收尾请求须查清，不能静默丢弃 |
| `output_tokens_per_s` | completed 必填，有限非负输出吞吐；不是总 token 吞吐或 req/s |
| `ttft_p50_ms`, `ttft_p99_ms`, `tpot_p50_ms`, `tpot_p99_ms` | completed 必填，毫秒；成功请求数大于0时不可缺失，p99≥p50；零成功时允许 null |
| `actual_input_tokens_mean`, `actual_output_tokens_mean` | 可选，成功请求的实际平均长度，缺失写 null |
| `itl_p99_ms`, `e2e_p99_ms` | 可选；记录原工具确切统计含义，缺失写 null |

可以附加 `provenance`、平台配置、[telemetry资源条目](platform-and-hardware.md)、`anomalies`、原始路径、统计口径和失败原因。额外字段保留，但不会自动参与分组，所以把影响可比性的内容纳入指纹。资源缺失写null及原因，不补0；不把不同设备的即时快照拼成整轮峰值。不要把凭据或完整业务提示词放入可分享结果。

失败／跳过运行仍保留通用识别字段；没有测量结果的字段省略，不能补零。一次压测完成但其中有请求失败，仍可记 completed，并如实填写请求失败数；部署失败、压测中断且无法取得完整计数应记 failed。

当前助手只分析固定并发结果。开放到达率测试、按任务统计的 Agent goodput 或多目标 Pareto 表可以保留在报告中，但不要伪造 concurrency 字段强行导入。

`refine_capacity.py` 复用这里的结果格式，只处理指定的一个冻结配置／场景／指纹、`platform-ui` 来源及单一 measurement_kind。并发细化时 workload_fingerprint 固定输入输出、缓存等条件，但将变化的客户端并发单列在 concurrency；不要直接复用包含固定探测并发的 autotune study 指纹。原始与规范化结果都需保留，细化脚本不会把结果转换为新的实测数据。

## 从平台或上游转换

保留原始文件，创建独立规范化副本并记录每个字段来源、单位和转换公式。不要覆盖原始结果。

- 平台的 TTFT 如果是秒，乘 1000 转为毫秒；TPOT 也独立核对单位。不能按数值大小猜单位。
- vLLM 各版本字段不同。常见 `completed` 只表示成功数；requested 必须从同一次 benchmark 的请求总数取得，不能直接等同。`output_throughput` 与 `total_token_throughput` 不能互换。
- GuideLLM 可能同时包含 total／successful 等类别，延迟与吞吐的统计总体必须写明。固定并发模式下的 `rate` 不是 RPS。
- JSON／页面只提供 p95 时，不能改名成 p99。缺少助手要求的字段时先补导出或在报告中手工保留局限，不用插值填充。
- 成功样本延迟不含失败请求；HTTP 200 后流式超时仍然是失败。输出含思考／工具调用时，保留计时和 token 口径。

## 统计与筛选

分组键为 configuration、scenario、workload fingerprint、source、measurement kind、concurrency。JSON 对象键、run_id 和同组轮次不能重复。非法数字、NaN／Infinity、计数不一致直接报错。

吞吐输出每组 mean／median／min／max；各轮 p50／p99 单独保留，并报告跨轮范围，不计算伪总体分位数。请求失败率按 completed 轮次请求数合并，failed／skipped 运行另外展示并阻止该组成为合格候选。

只有三项SLO均给出、完成数达到 `--min-repeats`（默认1）、每轮符合阈值、没有失败或跳过且为measured，组才可能eligible。这是分析器原有的完整SLO筛选，不替代控制器对部分约束或场景指标的处理。随后仅在同场景／指纹／来源内比较输出吞吐。单轮eligible仍只是单轮符合，不检查业务正确率、持续时间或完整E2E SLO，不是上线批准。

结果提供 `evidence_status`（single_run_exploratory／repeated_observations／no_completed_runs）和 `repeat_variance_status`（no_repeat_variance／observed_repeat_range）。只有一轮时没有跨轮波动证据；多轮范围也不自动等于置信区间。并发建议器的 `needs_user_retest_decision` 表示要先向用户报告异常或不确定性并询问是否复测，而不是执行重复任务的授权。

`summary.json` 保存可复核分组，`summary.md` 用中文解释，三张 SVG 绘制每配置／场景／轮次的独立曲线。默认拒绝写入非空输出目录；显式 `--overwrite` 只替换上述五个文件，不删除目录中的其他材料。
