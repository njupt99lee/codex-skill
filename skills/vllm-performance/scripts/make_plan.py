#!/usr/bin/env python3
"""Generate offline platform-UI work plans; never deploy or run a benchmark.

Only the Python standard library is used. Candidates are deduplicated in input
order; concurrency values are deduplicated and sorted from low to high.
Duplicate scenario IDs and JSON keys are errors.
The input profile is retained unchanged in the plan for provenance.
"""

import argparse
import copy
import hashlib
import itertools
import json
import math
from pathlib import Path
import sys


TUNABLE_PARAMETERS = ("max_num_seqs", "max_num_batched_tokens")
DEFAULTS = {
    "repetitions": 3,
    "minimum_requests": 50,
    "requests_per_concurrency": 10,
    "warmup_requests": 10,
    "max_runs": 120,
    "max_configurations": 16,
    "max_total_requests": 100000,
}
UI_REQUIREMENTS = [
    "所有实际部署、参数修改、预热和压测只能通过平台 UI 完成；本文件没有执行任何操作。",
    "model_label/hardware_label 只是用户标签；必须在平台 UI 确认实际模型、真实权重及硬件类型。禁止用 dummy 权重结果代替真实模型验证。",
    "必须在平台 UI 选择并确认平台地址、节点、设备 ID、卡数及资源范围；草案中的空 target 不表示资源已识别或已获分配。",
    "必须通过平台 UI 核对镜像、vLLM/硬件插件版本、权重版本、量化和其他静态部署参数，并记录部署标识。",
    "每次部署或修改配置后必须通过平台 UI 等待健康就绪，并检查错误、资源和服务日志。",
    "每轮按 warmup_requests 完成独立预热；预热不计入正式请求数或正式统计。按 cache_state 在 UI 可用范围内准备并确认缓存状态；冷缓存测试不得沿用预热缓存。",
    "通过平台 UI 核对数据集、tokenizer/模板、实际输入输出 token 分布、ignore_eos 支持情况及目标长度；不满足时记录差异，不伪造实际长度。",
    "通过平台 UI 设置客户端并发、正式请求数和重复轮次；max_num_seqs 是服务端调度参数，不是客户端并发。",
    "平台 UI 未暴露的参数、缓存控制或测试功能应标记不可调或未验证；不得改用 SSH、容器 exec、私有 API 或其他路径绕过。",
    "逐轮从平台 UI 导出实际请求成功/失败数、持续时间、输出吞吐和延迟分位数；计划不是实测记录，也不能据此宣称容量或 SLO 达标。",
]


class ValidationError(ValueError):
    """A profile or output error suitable for a CLI diagnostic."""


def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _hash(value):
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _json_value(value, label="profile"):
    """Reject non-JSON types and non-finite floats even in preserved metadata."""
    if value is None or isinstance(value, (str, bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError(f"{label}: number must be finite")
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _json_value(item, f"{label}[{index}]")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValidationError(f"{label}: object keys must be strings")
            _json_value(item, f"{label}.{key}")
        return
    raise ValidationError(f"{label}: unsupported JSON value")


def _object(value, label):
    if not isinstance(value, dict):
        raise ValidationError(f"{label}: must be an object")
    return value


def _string(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"{label}: must be a nonempty string")
    return value


def _integer(value, label, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValidationError(f"{label}: must be an integer >= {minimum}; booleans are not integers")
    return value


def _number(value, label, maximum=None):
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{label}: must be null or a finite nonnegative number")
    try:
        finite = math.isfinite(value)
    except OverflowError:
        finite = False
    if not finite or value < 0 or (maximum is not None and value > maximum):
        raise ValidationError(f"{label}: number out of range or not finite")


def _integer_list(value, label):
    if not isinstance(value, list) or not value:
        raise ValidationError(f"{label}: must be a nonempty array")
    result = []
    seen = set()
    for index, item in enumerate(value):
        _integer(item, f"{label}[{index}]")
        if item not in seen:
            result.append(item)
            seen.add(item)
    return result


def validate_profile(profile):
    """Return effective settings without changing the source profile."""
    _object(profile, "profile")
    _json_value(profile)
    if type(profile.get("schema_version")) is not int or profile["schema_version"] != 1:
        raise ValidationError("schema_version must be integer 1")
    if profile.get("execution_mode") != "platform-ui":
        raise ValidationError("execution_mode must be 'platform-ui'")
    for key in ("model_label", "hardware_label"):
        _string(profile.get(key), key)
    target = _object(profile.get("target"), "target")
    if "platform_url" not in target:
        raise ValidationError("target.platform_url is required (null is allowed)")
    if target["platform_url"] is not None:
        _string(target["platform_url"], "target.platform_url")
    for key in ("node_ids", "device_ids"):
        if not isinstance(target.get(key), list):
            raise ValidationError(f"target.{key}: must be an array (empty is allowed)")
        for index, item in enumerate(target[key]):
            _string(item, f"target.{key}[{index}]")
        if len(target[key]) != len(set(target[key])):
            raise ValidationError(f"target.{key}: duplicate IDs are not allowed")
    baseline = _object(profile.get("baseline_parameters"), "baseline_parameters")
    for key in (*TUNABLE_PARAMETERS, "max_model_len"):
        _integer(baseline.get(key), f"baseline_parameters.{key}")
    candidates = _object(profile.get("parameter_candidates"), "parameter_candidates")
    unknown = set(candidates) - set(TUNABLE_PARAMETERS)
    if unknown:
        raise ValidationError(f"parameter_candidates: unsupported parameters: {', '.join(sorted(unknown))}")
    normalized_candidates = {
        key: _integer_list(candidates.get(key), f"parameter_candidates.{key}")
        for key in TUNABLE_PARAMETERS
    }
    scenarios = profile.get("scenarios")
    if not isinstance(scenarios, list) or not scenarios:
        raise ValidationError("scenarios: must be a nonempty array")
    scenario_ids = set()
    for index, scenario in enumerate(scenarios):
        label = f"scenarios[{index}]"
        _object(scenario, label)
        scenario_id = _string(scenario.get("id"), f"{label}.id")
        if scenario_id in scenario_ids:
            raise ValidationError(f"{label}: duplicate scenario id {scenario_id!r}")
        scenario_ids.add(scenario_id)
        for key in ("input_tokens", "output_tokens"):
            _integer(scenario.get(key), f"{label}.{key}")
        if scenario.get("cache_state") not in ("cold", "warm", "mixed", "unknown"):
            raise ValidationError(f"{label}.cache_state: expected cold/warm/mixed/unknown")
        _string(scenario.get("dataset_id"), f"{label}.dataset_id")
        if type(scenario.get("ignore_eos")) is not bool:
            raise ValidationError(f"{label}.ignore_eos: must be a boolean")
    settings = {
        key: _integer(profile.get(key, default), key, 0 if key == "warmup_requests" else 1)
        for key, default in DEFAULTS.items()
    }
    settings["concurrency"] = sorted(_integer_list(profile.get("concurrency"), "concurrency"))
    settings["tuning_probe_concurrency"] = sorted(_integer_list(
        profile.get("tuning_probe_concurrency"), "tuning_probe_concurrency"))
    settings["parameter_candidates"] = normalized_candidates
    slo = _object(profile.get("slo"), "slo")
    for key in ("ttft_p99_ms", "tpot_p99_ms", "max_failure_rate"):
        if key not in slo:
            raise ValidationError(f"slo.{key}: required (null is allowed)")
        _number(slo[key], f"slo.{key}", 1 if key == "max_failure_rate" else None)
    if "metadata" in profile:
        _object(profile["metadata"], "metadata")
    return settings


def _configurations(profile, settings, mode, strategy):
    baseline = profile["baseline_parameters"]
    unique = {}

    def add(parameters):
        canonical = _canonical(parameters)
        if canonical in unique:
            return
        if len(unique) >= settings["max_configurations"]:
            raise ValidationError("configuration budget exceeded: increase max_configurations in the profile explicitly")
        for scenario in profile["scenarios"]:
            if scenario["input_tokens"] + scenario["output_tokens"] > parameters["max_model_len"]:
                raise ValidationError(
                    f"scenario {scenario['id']!r}: input_tokens + output_tokens exceeds max_model_len")
        unique[canonical] = {
            "configuration_id": _hash(parameters)[:12],
            "is_baseline": parameters == baseline,
            "parameters": copy.deepcopy(parameters),
        }

    add(baseline)
    if mode == "tune":
        candidates = settings["parameter_candidates"]
        if strategy == "one-factor":
            for key in TUNABLE_PARAMETERS:
                for value in candidates[key]:
                    add({**baseline, key: value})
        else:
            for seqs, tokens in itertools.product(*(candidates[key] for key in TUNABLE_PARAMETERS)):
                add({**baseline, "max_num_seqs": seqs, "max_num_batched_tokens": tokens})
    configurations = list(unique.values())
    ids = [config["configuration_id"] for config in configurations]
    if len(ids) != len(set(ids)):
        raise ValidationError("configuration hash collision; cannot assign unique IDs")
    return configurations


def build_plan(profile, mode="capacity", strategy="one-factor"):
    """Build a deterministic plan with no network, process, or filesystem writes."""
    if mode not in ("capacity", "tune"):
        raise ValidationError("mode must be capacity or tune")
    if strategy not in ("one-factor", "grid"):
        raise ValidationError("strategy must be one-factor or grid")
    settings = validate_profile(profile)
    configurations = _configurations(profile, settings, mode, strategy)
    concurrency = settings["concurrency" if mode == "capacity" else "tuning_probe_concurrency"]
    multiplier = len(configurations) * len(profile["scenarios"]) * settings["repetitions"]
    run_count = multiplier * len(concurrency)
    if run_count > settings["max_runs"]:
        raise ValidationError(f"run budget exceeded: {run_count} > max_runs={settings['max_runs']}")
    measured_requests = multiplier * sum(
        max(settings["minimum_requests"], c * settings["requests_per_concurrency"])
        for c in concurrency)
    warmup_requests = run_count * settings["warmup_requests"]
    total_requests = measured_requests + warmup_requests
    if total_requests > settings["max_total_requests"]:
        raise ValidationError(
            f"request budget exceeded: {total_requests} (including warmup) > max_total_requests={settings['max_total_requests']}")
    # Keep all static loading parameters and optional provenance metadata, while
    # excluding the two searched parameters, concurrency, and repetitions.
    workload_context = {
        "model_label": profile["model_label"],
        "hardware_label": profile["hardware_label"],
        "target": profile["target"],
        "static_parameters": {
            key: value for key, value in profile["baseline_parameters"].items()
            if key not in TUNABLE_PARAMETERS
        },
        "metadata": profile.get("metadata", {}),
    }
    fingerprints = {
        scenario["id"]: _hash({"scenario": scenario, "loading_context": workload_context})
        for scenario in profile["scenarios"]
    }
    runs = []
    for config, scenario, c, repetition in itertools.product(
            configurations, profile["scenarios"], concurrency, range(1, settings["repetitions"] + 1)):
        runs.append({
            "run_id": f"run-{len(runs) + 1:06d}",
            "status": "planned",
            "execution_mode": "platform-ui",
            "source": "platform-ui",
            "configuration_id": config["configuration_id"],
            "parameters": copy.deepcopy(config["parameters"]),
            "scenario_id": scenario["id"],
            "scenario": copy.deepcopy(scenario),
            "workload_fingerprint": fingerprints[scenario["id"]],
            "concurrency": c,
            "repetition": repetition,
            "required_requests": max(settings["minimum_requests"], c * settings["requests_per_concurrency"]),
            "warmup_requests": settings["warmup_requests"],
        })
    return {
        "schema_version": 1,
        "status": "planned",
        "execution_mode": "platform-ui",
        "target_verification": "unverified",
        "mode": mode,
        "strategy": strategy if mode == "tune" else None,
        "profile": copy.deepcopy(profile),
        "effective_settings": copy.deepcopy(settings),
        "duplicate_policy": "candidate values are deduplicated in input order; concurrency and tuning_probe_concurrency are deduplicated and sorted ascending; duplicate scenario IDs and JSON object keys are rejected",
        "ui_requirements": list(UI_REQUIREMENTS),
        "configurations": configurations,
        "runs": runs,
        "summary": {
            "configurations": len(configurations),
            "scenarios": len(profile["scenarios"]),
            "concurrency_levels": len(concurrency),
            "repetitions": settings["repetitions"],
            "runs": run_count,
            "total_required_requests": measured_requests,
            "total_warmup_requests": warmup_requests,
            "total_requests": total_requests,
        },
    }


def _reject_constant(value):
    raise ValidationError(f"non-finite JSON number is forbidden: {value}")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON object key: {key!r}")
        result[key] = value
    return result


def load_profile(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"),
                          parse_constant=_reject_constant, object_pairs_hook=_unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read input JSON: {exc}") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线生成平台 UI 操作计划，不部署、不压测、不联网。")
    parser.add_argument("input", type=Path, help="输入 JSON profile（只读）")
    parser.add_argument("--mode", required=True, choices=("capacity", "tune"))
    parser.add_argument("--strategy", choices=("one-factor", "grid"), default="one-factor",
                        help="仅 tune 模式使用；两种策略均保留基线")
    parser.add_argument("--output", required=True, type=Path, help="新输出文件，拒绝覆盖已有文件")
    args = parser.parse_args(argv)
    try:
        if args.output.exists() or args.output.is_symlink():
            raise ValidationError(f"output already exists; refusing to overwrite: {args.output}")
        plan = build_plan(load_profile(args.input), args.mode, args.strategy)
        encoded = json.dumps(plan, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        # Exclusive creation protects existing files, including the input profile
        # and files created concurrently after the initial existence check.
        with args.output.open("x", encoding="utf-8", newline="\n") as output:
            output.write(encoded)
    except (ValidationError, OSError, UnicodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    summary = plan["summary"]
    print("PLANNED ONLY / 仅生成计划，未执行: "
          f"configurations={summary['configurations']} runs={summary['runs']} "
          f"requests={summary['total_requests']} "
          f"(formal={summary['total_required_requests']}, warmup={summary['total_warmup_requests']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
