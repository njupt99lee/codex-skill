# 通用 vLLM 平台自动调优 Skill

让Codex通过管理平台完成 **确定业务场景与ISL／OSL→建立/核验基线→调参→单轮压测与资源诊断→继续搜索或异常询问→冻结配置与容量验证**。它面向平台和运行时支持的任意模型、硬件与资源规模，不固定厂商、卡数或设备编号。

这里的自动调优由两部分组成：Codex 操作平台界面，离线控制器管理试验状态并根据结果决定下一步。只运行 Python 脚本不会启动服务或产生压力；报告是调优决定的证据，不能代替真实执行。

## 使用

Skill 目录与调用名均为 `vllm-performance`，仓库路径：

`https://github.com/njupt99lee/codex-skill/tree/main/vllm-performance`

自动调优示例：

> 使用 $vllm-performance，通过这个平台自动优化当前模型。先和我确定业务场景、ISL／OSL组合、目标与基线来源；每个测试点一轮，结合吞吐/延迟以及显存、设备利用率、KV使用和前缀命中分析。发现异常先说明指标和证据，再问我是否复测。所有部署与测试通过平台界面完成。

只测基线或只分析时明确限定即可：

> 使用 $vllm-performance，只建立性能基线，不修改启动参数。

> 使用 $vllm-performance，只分析这些已有结果，不启动新测试。

暂停会保留已完成证据和待处理试验，不因打开报告或修改 skill 而继续平台测试。

## 自动调优会做什么

| 阶段 | 行为与产物 |
|---|---|
| 测试前设置 | 确定对话/代码/Agent等场景、ISL／OSL组合、输出停止条件、场景指标/约束；保存任务确认表 |
| 核验与基线 | 同条件已有测量可复用；否则原配置改参前测一轮，冻结原基线和恢复来源 |
| 参数搜索 | 在明确的离散候选和预算内，根据已完成结果选择下一组参数；支持自适应邻域搜索或小空间网格搜索 |
| 平台执行 | Codex 修改 UI 参数，核验运行时实际生效，等待健康后预热并使用平台内置工具压测 |
| 结果反馈 | 保留业务与资源证据，比较目标/约束并解释瓶颈；异常先报告再询问复测，故障先恢复健康 |
| 容量细化与收尾 | 冻结候选按场景粗扫并细化，每个新点默认一轮；额外复测与持续验证按用户授权执行，交付配置、范围和限制 |

没有延迟阈值也能搜索。明确单一目标时优化该目标；未指定优先级时比较吞吐与延迟的非支配候选，不凭空构造“综合最优”。不同业务场景分别比较，不能无说明地把多场景混为一个分数。

指标不止吞吐、TTFT和TPOT：对话关注交互延迟，代码生成结合完整任务耗时和正确性，Agent结合任务耗时/成功率及工具链。逐卡显存、NPU/GPU利用率、KV池占用、前缀命中和排队参与诊断及明确资源约束；不是简单追求利用率最高或显存最低。详见[任务设置](references/task-setup.md)和[资源契约](references/platform-and-hardware.md)。

所有工具的新任务默认一轮；一轮包含多个正式请求，预热独立。资源缺失写原因，单轮不声称跨轮稳定。健康性能异常可通过observation.anomalies登记，控制器等待用户决定；批准一次只补该点一次，拒绝则保留未验证状态。旧档案显式多轮不静默迁移，本次要求覆盖旧约定时另建档案。

长上下文业务覆盖多个长输入档并搭配业务需要的长输出；4K／8K／16K／32K 只是可调整示例，不是固定矩阵。短输入长输出可用于诊断或有依据的业务测试，不能因为输出吞吐更高而取代真实主场景。设置的输出上限与实际 OSL 分开记录。

粗扫 32 并发优于 64 时继续测 48 等中点，不能直接认定 32 最优。吞吐峰值采用保留未测区间的中点细化；明确 SLO 且可行性边界无矛盾时才做二分判界。详细步骤与停止条件见[并发细化](references/capacity-search.md)。

## 本地工具

Python 3.10+，仅使用标准库，不需要安装 vLLM、Optuna、Ray 或 GuideLLM。以下命令均在本地管理文件，不连接平台或模型服务。

先填写 `assets/task-contract.example.json` 的场景、长度、目标与基线选择；它是由Agent执行的任务确认表，不是控制器可直接运行的config。自动调优再使用[控制器参考](references/autotuning.md)和 `assets/study.example.json`：

```bash
python scripts/autotune.py init --config study.json --state state.json
python scripts/autotune.py next --state state.json
# Codex 在平台 UI 完成返回的试验，保存真实 observation.json 后：
python scripts/autotune.py record --state state.json --observation observation.json
python scripts/autotune.py next --state state.json
python scripts/autotune.py status --state state.json
```

不要把样例的模拟模式直接当成实际部署档案。使用真实目标时填写核验过的指纹、参数支持证据、负载和预算。控制器的候选必须由 UI 实测后回写；它不会自行执行远端操作。

基线或容量的一次性清单仍可使用：

```bash
python scripts/make_plan.py profile.json --mode capacity --output capacity-plan.json
python scripts/make_plan.py profile.json --mode tune --strategy one-factor --output tuning-plan.json
python scripts/analyze_results.py results.json --output-dir analysis
```

粗扫结果按冻结配置与场景归组后，使用 `assets/capacity-search.example.json` 填写细化配置，并逐次反馈平台结果：

```bash
python scripts/refine_capacity.py capacity-search.json scenario-results.json --output next-001.json
```

该建议器不执行测试；下一点、缺少的重复轮次、已测最佳／Pareto 候选、未测区间及停止原因用于驱动 Agent 的平台 UI 操作。总请求、时长、故障恢复和用户暂停继续遵守原有流程。

`make_plan.py` 的静态两参数计划与 `autotune.py` 的反馈搜索用途不同。`analyze_results.py` 接受[规范化结果](references/data-contract.md)，输出 `summary.json`、`summary.md` 和吞吐／TTFT／TPOT 三张 SVG；其原有“完整三项 SLO 后推荐”的分析规则不限制自动调优控制器使用部分约束或无约束搜索。分位数保留每轮数值，不能把多个 p99 平均成总体 p99。

## 与参考项目的关系

参考 [openshift-psap/auto-tuning-vllm](https://github.com/openshift-psap/auto-tuning-vllm) 的试验管理、结果反馈和多目标取舍，以及 [vLLM benchmarks/auto_tune](https://github.com/vllm-project/vllm/tree/main/benchmarks/auto_tune) 的参数组合搜索和延迟约束。

本实现独立编写：使用 Codex 的平台 UI 操作替代上游 Ray／Shell 的服务管理，并以有界离散搜索控制器保存反馈状态；没有运行或复现 Optuna／贝叶斯优化。固定提交与逐项差异见[来源核查](references/upstreams.md)。

## 验证与范围

```bash
python -m unittest discover -s tests -v
```

离线测试验证候选选择、约束、预算、回退、暂停续跑和统计逻辑，不代表在任意真实模型、硬件或平台上完成端到端认证。脚本不使用 SSH、容器终端、独立压测或隐藏 API；平台不支持的功能明确标为未验证。

实际报告应包含经验证的参数配置、相对基线变化、每次调参理由、失败与回退记录、三张性能图和真实资源证据。内部地址、业务提示词、截图及原始日志保留在任务本地，不随 skill 自动发布。

