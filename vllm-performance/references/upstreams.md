# 方法来源与实现核查

核查日期：2026-12-02。以下结论针对固定提交；上游 main、实际平台镜像及硬件插件可能不同。使用时重新核对兼容性，不把此文件当作永远有效的命令手册。

本 skill 的操作规范和离线工具为独立编写，没有复制或打包上游执行脚本。两个参考项目均采用 Apache-2.0 许可证；若后续直接复制或改写其代码，需要保留适用的许可、归属和修改说明。

## openshift-psap/auto-tuning-vllm

固定提交：[`acff3609d12305c7173b45ecb0af603767edf2f8`](https://github.com/openshift-psap/auto-tuning-vllm/commit/acff3609d12305c7173b45ecb0af603767edf2f8)。

它用 Optuna 管理候选与试验，使用 Ray 分配资源并启动 vLLM 服务，再运行 GuideLLM，保存目标值、详细指标、日志和错误。我们借鉴的是“基线→有限搜索空间→逐 trial 结果→多目标取舍→独立验证”的组织方法，不继承它启动服务的执行路径。

关键核查：

- GuideLLM provider 使用 `--rate-type concurrent`，其中 benchmark.rate 是并发请求数，不是 RPS。
- `high_throughput` 当前代码优化吞吐 mean；文档中存在 median 表述。balanced 返回吞吐与请求延迟的多目标结果，不能将所有指标混成一个无说明的分数。
- 参数 constraints 在执行前检查参数表达式，不等于执行后自动满足 TTFT／TPOT／错误率 SLO。本 skill 单独做结果阈值筛选。
- 文档和实现有差异：CLI 当前只接受 Ray；可调环境变量使用 `env_var: true`；参数空间需要明确范围或 options；baseline 的 concurrency_levels 循环未改变实际传给 provider 的 rate，不能据此宣称完成并发扫描。
- README 以 NVIDIA/CUDA 为目标，执行层申请 Ray GPU 资源并处理 CUDA 设备变量。它不是现成的 Ascend 或任意平台 UI 适配器。

证据：

- [README](https://github.com/openshift-psap/auto-tuning-vllm/blob/acff3609d12305c7173b45ecb0af603767edf2f8/README.md)
- [study_controller.py](https://github.com/openshift-psap/auto-tuning-vllm/blob/acff3609d12305c7173b45ecb0af603767edf2f8/auto_tune_vllm/core/study_controller.py)
- [providers.py](https://github.com/openshift-psap/auto-tuning-vllm/blob/acff3609d12305c7173b45ecb0af603767edf2f8/auto_tune_vllm/benchmarks/providers.py)
- [config.py](https://github.com/openshift-psap/auto-tuning-vllm/blob/acff3609d12305c7173b45ecb0af603767edf2f8/auto_tune_vllm/core/config.py) 与 [constraint.py](https://github.com/openshift-psap/auto-tuning-vllm/blob/acff3609d12305c7173b45ecb0af603767edf2f8/auto_tune_vllm/core/constraint.py)
- [CLI](https://github.com/openshift-psap/auto-tuning-vllm/blob/acff3609d12305c7173b45ecb0af603767edf2f8/auto_tune_vllm/cli/main.py) 与 [执行后端](https://github.com/openshift-psap/auto-tuning-vllm/blob/acff3609d12305c7173b45ecb0af603767edf2f8/auto_tune_vllm/execution/backends.py)
- [许可证](https://github.com/openshift-psap/auto-tuning-vllm/blob/acff3609d12305c7173b45ecb0af603767edf2f8/LICENSE)

## vllm-project/vllm benchmarks/auto_tune

固定提交：[`16463f0f386fe6260fb6c0c037f28f687c8a122b`](https://github.com/vllm-project/vllm/commit/16463f0f386fe6260fb6c0c037f28f687c8a122b)。

它搜索 `NUM_SEQS_LIST × NUM_BATCHED_TOKENS_LIST`。每组启动服务，先以无限到达率运行；若 P99 E2E 超限，再降低请求到达率寻找满足约束的吞吐。最终按 request throughput（req/s）选择组合，虽记录 goodput，但不按 goodput 排名。

我们借鉴两参数离散搜索、明确约束和保存每轮日志，另外补上平台执行、真实权重、重复测试、失败筛选、固定参数容量验证及可比性规则。

不能原样运行的原因：

- 脚本硬编码 `--load-format dummy`、端口 8004 和前缀缓存；不是对现有真实权重服务的只读评估。
- 使用 `pkill -if "vllm serve"`，可能影响共享主机上的其他服务；还会安装依赖、删除按分钟命名的结果目录。
- 它不传 `--max-concurrency`。服务端序列上限和客户端请求并发不能混同；有限 `request-rate` 表示到达率。
- `MIN_CACHE_HIT_PCT` 用于构造共享前缀长度，没有验证实际缓存命中率达到该比例。
- 显存比例探测是启动成功检查，不是持续运行无 OOM 证明；也不能把当前 main 的 GPU 默认值套到任意硬件插件。
- 默认流程缺少我们需要的重复轮次和完整成功率门槛；启动或结果解析失败不能当成有效“最佳配置”。

证据：

- [README](https://github.com/vllm-project/vllm/blob/16463f0f386fe6260fb6c0c037f28f687c8a122b/benchmarks/auto_tune/README.md)
- [auto_tune.sh](https://github.com/vllm-project/vllm/blob/16463f0f386fe6260fb6c0c037f28f687c8a122b/benchmarks/auto_tune/auto_tune.sh)
- [batch_auto_tune.sh](https://github.com/vllm-project/vllm/blob/16463f0f386fe6260fb6c0c037f28f687c8a122b/benchmarks/auto_tune/batch_auto_tune.sh)
- [vLLM benchmark 统计与负载定义](https://github.com/vllm-project/vllm/blob/16463f0f386fe6260fb6c0c037f28f687c8a122b/vllm/benchmarks/serve.py)
- [许可证](https://github.com/vllm-project/vllm/blob/16463f0f386fe6260fb6c0c037f28f687c8a122b/LICENSE)

## 本 skill 如何落实自动调优

| 借鉴点 | 本实现 | 保留的区别 |
|---|---|---|
| Study／trial 与结果反馈 | `autotune.py` 保存基线、候选、重复轮次、观察、预算和下一动作 | 不依赖 Optuna／Ray／数据库，不声称使用贝叶斯优化 |
| 参数组合搜索 | 小空间可用 `grid`；`adaptive` 根据已记录结果选择候选邻域 | 只搜索明确给出的离散空间，不承诺全局最优 |
| 多目标与延迟约束 | 明确目标或 Pareto 集；约束可以为空或只包含用户给出的部分指标 | 不套用上游默认 E2E 阈值，不把请求吞吐与输出吞吐混同 |
| 应用候选并测量 | Codex 在平台 UI 改参、核验健康、使用内置压测，再回写证据 | Python 控制器不连接服务，也不执行上游的服务启停脚本 |
| 中断、故障与最终配置 | 幂等 pending、暂停续跑、故障恢复核验、最终配置证据 | 本地状态不等于远端动作；需要真实 UI 观察与候选验证 |

自动调优由 Codex 的 UI 执行与本地反馈控制器共同完成，工作流见[自动调优操作](autotuning.md)。离线程序本身不是无人值守的浏览器代理，也不能自动识别任意平台的菜单或后端兼容性。只有真实执行了参数搜索、候选验证及服务收尾，才能报告已完成本次自动调优。

上游方法借鉴、控制器离线测试、真实平台调优是三种不同证据。未运行上游程序时写“参考其方法”，不能写“完成上游算法复现”；模拟测试不能证明真实模型提速。平台支持范围、质量验收和实际资源观测始终决定最终结论。
