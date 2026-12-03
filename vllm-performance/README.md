# 通用 vLLM 平台自动调优 Skill

让 Codex 通过管理平台自动完成 **基线→选择参数→部署核验→压测→按结果继续搜索或回退→复测→冻结配置与容量验证**。它面向任意已被平台和运行时支持的模型、硬件与资源规模，不固定厂商、卡数或设备编号。

这里的自动调优由两部分组成：Codex 操作平台界面，离线控制器管理试验状态并根据结果决定下一步。只运行 Python 脚本不会启动服务或产生压力；报告是调优决定的证据，不能代替真实执行。

## 使用

Skill 目录与调用名均为 `vllm-performance`，仓库路径：

`https://github.com/njupt99lee/codex-skill/tree/main/vllm-performance`

自动调优示例：

> 使用 $vllm-performance，通过这个平台自动优化当前模型。在现有资源范围内建立必要基线，然后迭代平台支持的启动参数，比较吞吐、TTFT 和 TPOT；在预算内复测候选，给出最终配置、相对基线的收益与代价。每次调整解释含义和实测效果。所有部署与测试都通过平台界面完成。

只测基线或只分析时明确限定即可：

> 使用 $vllm-performance，只建立性能基线，不修改启动参数。

> 使用 $vllm-performance，只分析这些已有结果，不启动新测试。

暂停会保留已完成证据和待处理试验，不因打开报告或修改 skill 而继续平台测试。

## 自动调优会做什么

| 阶段 | 行为与产物 |
|---|---|
| 核验与基线 | 记录模型、软件、资源、完整配置、恢复来源，并按业务输入／输出分布选择代表负载 |
| 参数搜索 | 在明确的离散候选和预算内，根据已完成结果选择下一组参数；支持自适应邻域搜索或小空间网格搜索 |
| 平台执行 | Codex 修改 UI 参数，核验运行时实际生效，等待健康后预热并使用平台内置工具压测 |
| 结果反馈 | 保留每轮结果与证据，比较目标／约束和 Pareto 候选，决定继续、复测、回退或停止 |
| 容量细化与收尾 | 冻结候选，按业务场景粗扫并发，再在转折区间逐次测中点、复测邻点并做持续验证，交付配置、容量范围及取舍 |

没有延迟阈值也能搜索。明确单一目标时优化该目标；未指定优先级时比较吞吐与延迟的非支配候选，不凭空构造“综合最优”。不同业务场景分别比较，不能无说明地把多场景混为一个分数。

长上下文业务覆盖多个长输入档并搭配业务需要的长输出；4K／8K／16K／32K 只是可调整示例，不是固定矩阵。短输入长输出可用于诊断或有依据的业务测试，不能因为输出吞吐更高而取代真实主场景。设置的输出上限与实际 OSL 分开记录。

粗扫 32 并发优于 64 时继续测 48 等中点，不能直接认定 32 最优。吞吐峰值采用保留未测区间的中点细化；明确 SLO 且可行性边界无矛盾时才做二分判界。详细步骤与停止条件见[并发细化](references/capacity-search.md)。

## 本地工具

Python 3.10+，仅使用标准库，不需要安装 vLLM、Optuna、Ray 或 GuideLLM。以下命令均在本地管理文件，不连接平台或模型服务。

自动调优使用[控制器参考](references/autotuning.md)和 `assets/study.example.json`：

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

