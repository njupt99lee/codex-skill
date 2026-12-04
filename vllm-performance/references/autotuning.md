# 自动调优执行与反馈控制器

本参考用于“自动调优／优化性能”任务。只测基线、只分析结果或用户已经停止的平台任务不进入此循环。

## 谁负责执行

`autotune.py` 是本地的试验状态与决策层；Codex 是执行者。控制器返回候选、重复测量、回退或停止动作，Codex 通过用户指定的平台界面完成实际工作，再把可核验的结果交给控制器。它不操作浏览器、不连接平台、不部署服务，也不发送模型请求。

`next` 成功只代表产生计划，`record` 成功只代表接收观察记录。服务参数生效、性能收益和验证通过都需要相应平台证据，不能由脚本退出码推断。

## 建立 study

先按[任务设置](task-setup.md)确定业务场景、定向ISL／OSL、目标和基线来源，再从 `assets/study.example.json` 复制任务档案。新任务默认每点一轮。样例及其模拟数据不是业务选择或任何模型的推荐值。

| 字段 | 如何填写 |
|---|---|
| `mode` | `measured` 用于平台实测；`simulation` 只验证控制器流程 |
| `execution_mode` | `platform-ui` |
| `target_fingerprint` | 冻结模型／权重、量化、软件版本、节点设备与稳定部署标识；随重启变化的实例／容器 UUID 逐 trial 记录，不放进静态指纹 |
| `workload_fingerprint` | 冻结探测并发或到达率、输入输出分布、模板、tokenizer、采样、超时、缓存准备与随机种子策略 |
| `baseline_parameters` | 保存本次比较涉及的完整部署参数，包括不参与搜索的固定项，作为核验和恢复依据 |
| `search_space` | `参数名: [离散候选值]`；包含原值，只纳入本次允许且平台／运行时已确认支持的参数 |
| `parameter_evidence` | 每个搜索参数的 UI 字段、当前版本支持或启动日志证据 |
| `objectives` | `[{"metric": "...", "direction": "max 或 min"}]`；未指定时为吞吐最大、TTFT p99 最小、TPOT p99 最小的 Pareto 比较 |
| `constraints` | `{"指标": {"max": 上限}}` 或 `{"指标": {"min": 下限}}`；只写已给出的约束，可以为空或仅部分指标 |
| `repeats` | 每配置正式轮次，默认 1；显式多轮只用于用户已约定的任务。单轮结果标为探索性观察，不能称统计稳定 |
| `telemetry_requirements` | 本次必须记录的资源指标名；样例含逐卡内存、设备利用率、KV使用率、前缀命中率。平台不可见时也要提供null和不可用原因，不能补0 |
| `requests_per_trial`、`warmup_requests` | 每轮正式请求与独立预热的计划；预热不纳入正式性能统计 |
| `strategy` | `adaptive` 根据结果选择候选邻域；`grid` 用于有界的小型组合空间 |
| `budget` | 同时限制 `max_configurations`、`max_trials`、`max_total_requests`、`max_walltime_s`；请求预算包括正式请求和预热 |
| `patience` | 可选的无改进停止设置，按完成所有重复轮次的配置计数；0 表示不启用，不能替代总预算 |
| `max_trial_failure_rate` | 运行保护上限，默认 0；超过后进入回退流程。它不是自动推断的业务验收 SLO，若要容忍失败须明确设置并解释 |
| `continue_after_failure` | 默认 false，故障恢复并核验后停止；只有任务允许继续试验时才设 true |

参数空间可以包含数值、布尔值和字符串，但“脚本接受”不代表模型支持。先排除无效组合并解释参数依赖；控制器不替代版本兼容性判断。模型权重、软件栈、资源规模或并行拓扑改变时另立比较组，不能混入纯调度参数的收益。

一个 study 对应固定探测负载。先按[业务场景选择规则](workflow.md)填写输入／输出的来源与代表性，再选主场景探测；不能为提高输出吞吐而默认用短输入长输出调参。多场景可以分别建 study，或明确一个代表场景搜索，再用其他目标场景验证候选。没有商定权重时，不把多个场景的平均 tok/s 合成优化分数。种子逐轮独立时记录其生成策略和实际值，不能声称逐条相同提示词回放。

## 目标与约束

- 用户说“吞吐优先”时，可将输出 token/s 设为最大化目标，同时报告延迟与失败情况；没有延迟阈值不妨碍搜索。
- 用户只给 TPOT 上限时，只按已知约束筛选，不要求补齐 TTFT 和失败率阈值。
- 没有唯一优先级时保留 Pareto 候选：一个候选不能在所有目标上都被另一个候选超过。它是取舍集合，不是隐藏加权后的赢家。
- OOM、服务不健康、测试失效与不可解释的失败先处理，不能用高吞吐掩盖运行故障。

控制器对最大化目标比较重复均值，对最小化目标使用各轮中较差的值，各约束要求每轮通过。这是保守的决策汇总；例如 p99 最坏轮值不是合并样本 p99。每轮原值、样本数和失败记录仍需保留。

默认三项只是通用模型层目标，`objectives`／`constraints` 接受其他已定义的数值指标，例如端到端任务耗时、任务成功率或明确的内存上限。资源证据按[资源契约](platform-and-hardware.md)保存，默认用于诊断和候选选择理由，不隐式加入Pareto排名。若资源需要参与硬约束，先明确scope、时间窗口及聚合规则，再把对应值显式映射进flat `metrics`，例如 `device_memory_peak_max_bytes` 表示各分配卡本轮显存峰值的最大值；缺少必要数据时不得编造该约束值。

脚本的自适应候选仍由已配置目标/约束驱动；它不会自动从任意资源曲线推断瓶颈。Agent必须在领取下一候选前分析资源证据，解释这一候选与瓶颈的关系；若原搜索空间不再适合，停止原study并记录原因，调整假设后另建可比对照，不能声称脚本已自动理解NPU或KV缓存。

## 逐次执行

命令从 skill 目录运行，任务文件放在工作目录，不把真实目标与记录写进公开 skill。

```bash
python scripts/autotune.py init --config study.json --state state.json
python scripts/autotune.py next --state state.json
```

`action=execute_trial` 返回 `trial_id`、`configuration_id`、`parameters`、`repetition`、`attempt`、`requests`、`warmup_requests`、选择理由和 UI 步骤。`repetition` 是当前要补足的完成轮次编号，`attempt` 是该配置累计尝试次数；取消后的再测不能覆盖之前的试验记录。一次处理一个 trial：

1. 记录平台部署／测试 ID。解释参数原值→新值、含义、瓶颈假设、预期收益和代价。
2. 用平台 UI 应用候选。重启后核对实际参数、当前实例、目标资源和日志，等待健康。基线 trial 不需要为制造变化而重启原服务。
3. 在相同缓存策略与固定负载下独立预热，再使用平台内置工具测量。调参阶段不能同时改变客户端并发，把两种变化归因到一个服务参数。
4. 等正式点位结束，保存请求计数、时长、业务指标、实际ISL／OSL、同窗口资源telemetry及原始证据。检查异常并按下节登记；瞬时吞吐不是完整trial结果，默认不补第二、三轮。
5. 保存观察后回写，再按控制器的新动作继续：

```bash
python scripts/autotune.py record --state state.json --observation observation.json
python scripts/autotune.py next --state state.json
python scripts/autotune.py status --state state.json
```

已有 pending trial 时，`next` 返回同一计划。先查平台任务是否已启动、仍在运行或已完成，不能把幂等返回当成再发一次压力的命令。每个新 trial 使用独立测试证据，不复用旧报告冒充重复轮次。

### 观察记录

完成记录包含 `trial_id`、`status=completed`、`source=platform-ui`、`measurement_kind`、目标／负载指纹、`observed_parameters`、`healthy=true`，以及顶层 `requested`、`succeeded`、`failed`、`duration_s` 和 `metrics`。目标及约束使用的指标必须存在，数值有限且非负；`failure_rate` 由请求计数计算。

`evidence.configuration`、`evidence.health`、`evidence.benchmark` 应定位到本地原始快照、平台任务 ID 或截图，记录本次实际实例标识。实测与模拟的模式和数据类型必须一致。成功请求数不能从四舍五入的成功率反推，缺失指标不能补为 0。

目标或固定负载变化时，先解释并建立新的比较条件，不能继续写入旧 study。启动失败时区分“尝试应用的参数”与“实际观察到的参数”；未生效或未知的值不能填成候选已经运行。

### 资源与异常记录

`observation.telemetry` 是[资源条目](platform-and-hardware.md)数组。`telemetry_requirements` 中每种指标至少有一个数值条目或带原因的缺失条目；逐卡覆盖由Agent对照实际设备清单核验，不能用一张卡代表全部卡。状态与候选保留 `per_repeat_telemetry`。旧档案未配置requirements仍兼容，新任务使用完整资源要求。

Agent发现异常时，填写 `observation.anomalies` 数组，每项至少包括 `metric`、`reason`、`evidence`；`observed`与`reference`填写可得数值或null，非数值的参照条件写入reason。参照可以是冻结基线、明确约束或运行条件；不要把所有正常参数取舍标为异常，也不要用单轮数据虚构跨轮方差。

健康但含异常的测量保存后，控制器暂停，`next` 返回 `ask_retest_confirmation`，不分配下一次试验。先向用户列明异常和建议补测的一轮，等明确答复。需要恢复时沿用下节resume的UI核验文件，并在该JSON**顶层**增加：

```json
{"retest_decision":"approve","user_decision_ref":"本次真实用户同意复测的消息引用"}
```

这个片段不是完整resume文件，还需目标、参数、健康、来源及配置/健康证据。`approve`仅批准该异常点补一轮，仍受原预算限制；复测又异常须再询问。`decline`保留异常并跳过该候选；唯一基线无有效测量时停止，不能继续计算可靠收益。普通resume不能绕过此决定；不得自造用户答复。原异常的completed请求记录与是否参与排序分开，复测不会覆盖旧数据。

OOM/不健康等故障优先走原回退流程，恢复后再说明异常并询问，不把等待确认当作让坏服务继续运行的理由。分析器的异常提示不等于统计检测覆盖一切，未记录的监控缺项仍需写出诊断限制。

## 失败与暂停恢复

启动失败、OOM 或健康异常作为失败 trial 记录 `failure_kind`、`reason` 及实际证据。`attempted_parameters` 对应本次计划；`observed_parameters` 必须显式提供，写真实现状（仍为基线也可），无法观察时填 null 并附 `observation_unavailable_reason`。失败／取消记录保留 `evidence.attempt`、`evidence.configuration`、`evidence.health`，不填写虚构的零性能指标。控制器要求回退时，由 Codex 在 UI 恢复基线并核验健康，之后登记：

```bash
python scripts/autotune.py restore --state state.json --evidence restored-ui.json
```

恢复文件必须记录 `target_fingerprint`、实际基线 `observed_parameters`、`healthy: true`、`source: "platform-ui"`、`measurement_kind`，以及 `evidence.configuration`／`evidence.health`。实测类型为 `measured`，模拟为 `synthetic`；`resume` 与 `finalize` 的证据也遵守同样的来源要求。默认在恢复后停止；命令不会执行平台回滚。失败或未知完成数量的试验仍占用预留预算，不把未知请求数猜成 0，也不把失败试验作为零吞吐混入均值。

若基线本身实际失败，恢复后必须停止并诊断，停止原因是 `baseline_failed_requires_diagnosis`；即使 `continue_after_failure=true` 也不能跳过失效基线继续比较。排除问题后建立条件明确的新 study，保留旧失败记录。

用户暂停、浏览器无法继续或任务被打断时：

```bash
python scripts/autotune.py pause --state state.json --reason "实际暂停原因"
```

本地暂停不取消平台已运行的任务、不改变服务。Codex 仍需按用户指令在 UI 停止发压并保存状态；不能只调用 `pause` 就声称平台已经停压。迟到结果可归档，但不能成为自动恢复的授权。

主动取消记录为中断，不记为服务故障；已预留的请求预算不退回。用户明确恢复后，继续补足该配置／基线尚未完成的测量轮次，而不是把取消尝试计为已完成重复。

用户恢复授权且 UI 可用后，核对当前目标、参数、健康与 pending 任务，再执行：

```bash
python scripts/autotune.py resume --state state.json --evidence current-ui.json
```

恢复证据的参数须与 pending 候选或暂停前确认的配置匹配；若处于故障恢复或此前参数未知，可提供已恢复的基线证据，随后仍须完成控制器要求的恢复核验。平台状态不同则先解释差异、恢复一致条件，不能盲目重启或把未知状态写成完成。控制器预算和实际剩余时间也须重新检查。

状态文件使用独占写锁，不能同时运行两个写入同一 study 的控制器。若进程崩溃留下 `state.json.lock`，先确认没有活动写入者，保留并检查原 `state.json`；只有确认锁已过期后才清理这个 study 对应的锁，再继续 `status`／`resume`／`next`。不要见到锁就删除，也不要重新 `init` 覆盖已有状态或批量删除其他 study 的文件。

## 结束搜索与冻结配置

用户结束本次搜索或需要在预算内转入验证时，可登记停止原因：

```bash
python scripts/autotune.py stop --state state.json --reason "实际停止原因"
```

还有 pending trial 时先持久暂停，Codex 在平台确认它已取消或完成并回写，然后再 `stop`／`finalize`。本地 stop 不能终止平台正在执行的压测，也不能跳过尚未核验的故障恢复。

记录空间检查完毕、无新增候选、预算耗尽、故障或用户停止等真实原因；邻域搜索停止不证明全局最优，预算耗尽不等于目标达成。

候选完成约定轮次并满足已给约束后，按[实验设计](workflow.md)进行冻结参数的容量测试，继续[并发中点细化](capacity-search.md)。默认新点一轮；额外重复和持续验证按用户答复及任务范围执行，不自动恢复三轮。`autotune.py`保持参数搜索职责，`refine_capacity.py`给容量建议，两者不互相冒充已执行的验证。多个互不支配候选无唯一优先级时交付取舍集合。若任务未约定保留哪个配置，收尾恢复原基线并说明待选择项。

只有实际核验过的配置才能登记为最终部署：

```bash
python scripts/autotune.py finalize --state state.json --configuration-id CONFIG_ID --evidence final-ui.json
```

最终文件包含目标、实际参数、健康与来源。非基线配置还需 `evidence.validation` 指向本次已完成的约定验证，例如冻结参数后的单轮容量记录；该引用不证明做过持续测试。检查真实内容、轮次、失败和时长；仅单轮时明确限制，未完成的阶段不写成已验证。

交付推荐配置或 Pareto 集、相对基线变化、每个参数的理由、覆盖负载和资源、停止原因、实际运行配置、恢复来源及未完成验证。三张性能曲线和报告用于解释这些决定，不能代替执行闭环。
