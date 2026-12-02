# 通用 vLLM 性能测试 Skill

面向通过管理平台部署和测试 vLLM 模型的中文 Codex skill。它帮助完成基线压测、启动参数对照、固定参数并发扫描、资源瓶颈分析和报告整理。

**不限定模型、厂商、卡数或设备编号。所有实际部署、参数修改、服务重启和负载测试均通过平台界面完成。** 仓库内 Python 工具只在本地生成计划、检查结果和绘图，不连接模型服务，不调用平台私有 API，不管理推理进程。

## 安装与使用

Skill 目录是 [`skills/vllm-performance`](skills/vllm-performance/SKILL.md)。可使用 Codex 的 skill-installer 从以下目录安装，或将整个 `vllm-performance` 文件夹复制到自己的 Codex skills 目录：

`https://github.com/njupt99lee/codex-skill/tree/main/skills/vllm-performance`

安装后可这样发起任务：

> 使用 $vllm-performance，通过我指定的平台测试当前部署的模型。先保持启动参数不变建立基线，确认本次节点与设备范围，再比较不同输入输出和并发。每次调参说明参数含义、原因、预期收益与实测结果。不要通过 SSH 或独立脚本压测。

> 使用 $vllm-performance，分析这些平台导出的三轮结果；只整理数据，不启动新测试。给出吞吐、TTFT、TPOT 三张折线图，说明满足业务阈值的候选并发和证据不足的部分。

## 两种实验必须分开

| 实验 | 固定什么 | 改变什么 | 回答什么问题 |
|---|---|---|---|
| 启动参数对照 | 模型、资源、数据集、输入输出、缓存状态与测试负载 | 少量已被平台和运行时支持的启动参数 | 哪组配置在目标负载下更合适 |
| 并发容量扫描 | 已选启动参数和场景 | 客户端请求并发，或平台明确支持的到达率 | 满足业务延迟与成功率要求时能承受多大负载 |

搜索得到的候选还需要独立复测、持续运行及真实任务验证。“已测候选最好”不等于全局最优或硬件极限。

## 本地辅助工具

Python 3.10+，仅使用标准库，无需安装 vLLM、Optuna、Ray 或 GuideLLM。以下命令从仓库根目录运行；它们不会触发服务器操作。

1. 复制并编辑 [`profile.example.json`](skills/vllm-performance/assets/profile.example.json)。示例模型、硬件及资源范围均未指定，参数数值只用于演示，不代表任何模型的推荐配置。
2. 生成固定参数并发计划：

```bash
python skills/vllm-performance/scripts/make_plan.py skills/vllm-performance/assets/profile.example.json --mode capacity --output capacity-plan.json
```

3. 或生成参数对照计划：

```bash
python skills/vllm-performance/scripts/make_plan.py skills/vllm-performance/assets/profile.example.json --mode tune --strategy one-factor --output tuning-plan.json
```

4. 完成平台测试后，按[数据契约](skills/vllm-performance/references/data-contract.md)整理为 `results.json`，离线分析：

```bash
python skills/vllm-performance/scripts/analyze_results.py results.json --output-dir analysis
```

业务明确给出阈值后，可以增加 `--max-ttft-p99-ms`、`--max-tpot-p99-ms`、`--max-failure-rate`。三项不齐全时只输出观测结果，不自动推荐达标配置。脚本保留各轮分位数，不将多个 p99 平均成“总体 p99”。

输出包括 `summary.json`、`summary.md`，以及吞吐、TTFT、TPOT 三张 SVG 折线图；延迟保留各轮 p50／p99，失败档位断线。`assets/results.synthetic.json` 是检验工具的虚构数据，明确标记为 `synthetic`，不能成为真实性能证据或合格候选。

## 来源与适配

参考 [openshift-psap/auto-tuning-vllm](https://github.com/openshift-psap/auto-tuning-vllm) 的试验管理、多目标取舍与结果组织，以及 [vLLM benchmarks/auto_tune](https://github.com/vllm-project/vllm/tree/main/benchmarks/auto_tune) 的参数组合搜索和延迟约束思路。实现与操作规范为本仓库独立编写，没有打包或执行上游自动启停脚本。

两个上游的目标、环境、实现限制与固定提交链接见[来源核查](skills/vllm-performance/references/upstreams.md)。本项目不声称自动适配平台未提供的功能，也不把 NVIDIA、TPU 或 Ascend 的参数相互照搬。

## 本地校验

```bash
python -m unittest discover -s tests -v
```

这里验证离线计划和统计逻辑，不代表已经在任何真实模型或硬件上完成兼容性认证。真实平台截图、端点、日志、业务提示词和压测报告应保留在本地，不纳入公开仓库。
