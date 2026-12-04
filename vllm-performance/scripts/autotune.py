#!/usr/bin/env python3
"""Offline ask/tell controller. It never contacts or controls a model/platform.

Codex executes returned actions through the platform UI and records observations.
One study fixes one target and probe workload. Different workloads use separate
studies; no hidden cross-workload weighting or synthetic production result exists.
"""

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import statistics
import sys


DEFAULT_OBJECTIVES = [
    {"metric": "output_tokens_per_s", "direction": "max"},
    {"metric": "ttft_p99_ms", "direction": "min"},
    {"metric": "tpot_p99_ms", "direction": "min"},
]


class ValidationError(ValueError):
    pass


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def config_id(parameters):
    return "cfg-" + digest(parameters)[:16]


def timestamp(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def parse_time(value):
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is None:
            raise ValueError("missing timezone")
        return result
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValidationError("timestamp must be an ISO-8601 string with timezone") from exc


def nonempty(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(label + " must be a nonempty string")
    return value


def integer(value, label, minimum=1):
    if type(value) is not int or value < minimum:
        raise ValidationError(f"{label} must be an integer >= {minimum}")
    return value


def number(value, label, minimum=0):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(label + " must be a finite number")
    try:
        valid = math.isfinite(value) and value >= minimum
    except OverflowError:
        valid = False
    if not valid:
        raise ValidationError(label + " must be finite and >= " + str(minimum))
    return value


def object_value(value, label):
    if not isinstance(value, dict):
        raise ValidationError(label + " must be an object")
    return value


def validate_config(source):
    cfg = copy.deepcopy(object_value(source, "config"))
    try:
        canonical(cfg)
    except (TypeError, ValueError) as exc:
        raise ValidationError("config must contain only finite JSON values") from exc
    if cfg.get("schema_version") != 1 or type(cfg.get("schema_version")) is not int:
        raise ValidationError("schema_version must be integer 1")
    if cfg.get("execution_mode") != "platform-ui":
        raise ValidationError("execution_mode must be platform-ui")
    if cfg.get("mode", "measured") not in ("measured", "simulation"):
        raise ValidationError("mode must be measured or simulation")
    cfg.setdefault("mode", "measured")
    for key in ("target_fingerprint", "workload_fingerprint"):
        nonempty(cfg.get(key), key)
    baseline = object_value(cfg.get("baseline_parameters"), "baseline_parameters")
    if not baseline:
        raise ValidationError("baseline_parameters cannot be empty")
    space = object_value(cfg.get("search_space"), "search_space")
    if not space:
        raise ValidationError("search_space cannot be empty")
    evidence = object_value(cfg.get("parameter_evidence"), "parameter_evidence")
    for key, values in space.items():
        nonempty(key, "parameter name")
        if key not in baseline:
            raise ValidationError("search parameter missing from baseline: " + key)
        nonempty(evidence.get(key), "parameter_evidence." + key)
        if not isinstance(values, list) or not values:
            raise ValidationError("search_space values must be nonempty arrays")
        for value in values:
            if type(value) not in (str, bool, int, float) or (isinstance(value, str) and not value):
                raise ValidationError("search_space values must be nonempty JSON scalars")
        encoded = [canonical(value) for value in values]
        if len(set(encoded)) != len(encoded):
            raise ValidationError("duplicate typed search value for " + key)
        if canonical(baseline[key]) not in encoded:
            raise ValidationError("search_space must include baseline value for " + key)
    cfg.setdefault("objectives", copy.deepcopy(DEFAULT_OBJECTIVES))
    if not isinstance(cfg["objectives"], list) or not cfg["objectives"]:
        raise ValidationError("objectives must be a nonempty array")
    seen = set()
    for goal in cfg["objectives"]:
        object_value(goal, "objective")
        metric = nonempty(goal.get("metric"), "objective.metric")
        if metric in seen or goal.get("direction") not in ("max", "min"):
            raise ValidationError("objectives need unique metrics and max/min directions")
        seen.add(metric)
    cfg.setdefault("constraints", {})
    for key, bounds in object_value(cfg["constraints"], "constraints").items():
        nonempty(key, "constraint metric")
        object_value(bounds, "constraint bounds")
        if not bounds or set(bounds) - {"min", "max"}:
            raise ValidationError("constraint bounds require min and/or max")
        for bound, value in bounds.items():
            number(value, "constraint " + key + "." + bound)
        if bounds.get("min", 0) > bounds.get("max", math.inf):
            raise ValidationError("constraint min cannot exceed max")
    requirements = cfg.get("telemetry_requirements", [])
    if not isinstance(requirements, list):
        raise ValidationError("telemetry_requirements must be an array")
    for metric in requirements:
        nonempty(metric, "telemetry requirement")
    if len(set(requirements)) != len(requirements):
        raise ValidationError("telemetry_requirements must be unique")
    for key, default, minimum in (("repeats", 1, 1), ("requests_per_trial", 100, 1),
                                  ("warmup_requests", 3, 0), ("patience", 0, 0)):
        cfg.setdefault(key, default)
        integer(cfg[key], key, minimum)
    cfg.setdefault("strategy", "adaptive")
    if cfg["strategy"] not in ("adaptive", "grid"):
        raise ValidationError("strategy must be adaptive or grid")
    cfg.setdefault("continue_after_failure", False)
    if type(cfg["continue_after_failure"]) is not bool:
        raise ValidationError("continue_after_failure must be boolean")
    cfg.setdefault("max_trial_failure_rate", 0.0)
    number(cfg["max_trial_failure_rate"], "max_trial_failure_rate")
    if cfg["max_trial_failure_rate"] > 1:
        raise ValidationError("max_trial_failure_rate must be <= 1")
    budget = object_value(cfg.get("budget"), "budget")
    for key in ("max_configurations", "max_trials", "max_total_requests", "max_walltime_s"):
        integer(budget.get(key), "budget." + key)
    if budget["max_trials"] < cfg["repeats"]:
        raise ValidationError("budget cannot complete even the baseline repeats")
    cost = cfg["requests_per_trial"] + cfg["warmup_requests"]
    if budget["max_total_requests"] < cfg["repeats"] * cost:
        raise ValidationError("request budget cannot complete baseline repeats")
    return cfg


def init_study(config, now=None):
    cfg = validate_config(config)
    created_at = timestamp(now)
    return {
        "schema_version": 1, "kind": "offline-platform-autotune-state",
        "study_id": ("sim-" if cfg["mode"] == "simulation" else "measured-") + digest(
            {"config": cfg, "created_at": created_at})[:16],
        "config": cfg, "config_digest": digest(cfg), "created_at": created_at,
        "phase": "active", "stop_reason": None, "trials": [], "pending_trial_id": None,
        "charged_requests": 0, "no_progress_configurations": 0,
        "frontier_signature": [], "ui_parameters": copy.deepcopy(cfg["baseline_parameters"]),
        "baseline_restore_parameters": copy.deepcopy(cfg["baseline_parameters"]),
        "events": [], "final_configuration": None,
    }


def _event(state, event, details=None, now=None):
    state["events"].append({"at": timestamp(now), "event": event, "details": details})


def _metrics(observation):
    result = dict(observation.get("metrics", {}))
    if observation.get("requested"):
        result["failure_rate"] = observation["failed"] / observation["requested"]
    return result


def _within(metrics, constraints):
    return all(("min" not in bounds or metrics[key] >= bounds["min"]) and
               ("max" not in bounds or metrics[key] <= bounds["max"])
               for key, bounds in constraints.items())


def _validate_telemetry(observation, requirements):
    entries = observation.get("telemetry", [])
    if not isinstance(entries, list):
        raise ValidationError("telemetry must be an array")
    recorded = set()
    for entry in entries:
        object_value(entry, "telemetry entry")
        metric = nonempty(entry.get("metric"), "telemetry.metric")
        recorded.add(metric)
        for key in ("unit", "scope", "evidence"):
            nonempty(entry.get(key), "telemetry." + key)
        expected_unit = {"device_memory_used_bytes": "bytes", "device_utilization_pct": "percent",
                         "kv_cache_usage_ratio": "ratio", "prefix_cache_hit_ratio": "ratio"}.get(metric)
        if expected_unit and entry["unit"] != expected_unit:
            raise ValidationError("telemetry." + metric + " requires unit " + expected_unit)
        if entry.get("source") != "platform-ui":
            raise ValidationError("telemetry.source must be platform-ui")
        if entry.get("aggregation") not in ("instant", "mean", "peak", "interval_ratio"):
            raise ValidationError("telemetry.aggregation must be instant, mean, peak or interval_ratio")
        if "value" not in entry:
            raise ValidationError("telemetry.value must be explicit, including null when unavailable")
        if entry["value"] is None:
            nonempty(entry.get("unavailable_reason"), "telemetry.unavailable_reason")
            continue
        value = number(entry["value"], "telemetry.value")
        if metric.endswith("_ratio") and value > 1:
            raise ValidationError("telemetry ratio must be between 0 and 1")
        if metric.endswith("_pct") and value > 100:
            raise ValidationError("telemetry percentage must be between 0 and 100")
        start, end = parse_time(entry.get("window_start")), parse_time(entry.get("window_end"))
        if end < start:
            raise ValidationError("telemetry window_end precedes window_start")
        if "sample_count" not in entry:
            raise ValidationError("telemetry.sample_count must be explicit, or null when the UI omits it")
        count = entry["sample_count"]
        if count is not None:
            integer(count, "telemetry.sample_count")
        if entry["aggregation"] != "instant" and (count == 1 or end == start):
            raise ValidationError("a snapshot cannot be labeled a window aggregate")
    if set(requirements) - recorded:
        raise ValidationError("required telemetry missing; record null with an unavailable_reason")


def _validate_anomalies(observation):
    anomalies = observation.get("anomalies", [])
    if not isinstance(anomalies, list):
        raise ValidationError("anomalies must be an array")
    for item in anomalies:
        object_value(item, "anomaly")
        for key in ("metric", "reason", "evidence"):
            nonempty(item.get(key), "anomaly." + key)
        for key in ("observed", "reference"):
            if item.get(key) is not None:
                number(item[key], "anomaly." + key, minimum=-math.inf)
    return anomalies


def groups(state):
    cfg, collected = state["config"], {}
    for trial in state["trials"]:
        group = collected.setdefault(trial["configuration_id"], {
            "configuration_id": trial["configuration_id"], "parameters": trial["parameters"],
            "trials": [], "completed": [], "failed_trials": [], "cancelled_trials": [],
            "selection_observations": [], "selection_failed_trials": [],
            "excluded_trials": [], "skip_configuration": False,
        })
        group["trials"].append(trial["trial_id"])
        excluded = trial.get("selection_exclusion")
        if excluded:
            group["excluded_trials"].append({"trial_id": trial["trial_id"], "reason": excluded})
            group["skip_configuration"] |= excluded in ("anomaly_pending", "anomaly_unverified")
        if trial["status"] == "completed":
            group["completed"].append(trial["observation"])
            if not excluded:
                group["selection_observations"].append(trial["observation"])
            if _metrics(trial["observation"])["failure_rate"] > cfg["max_trial_failure_rate"]:
                group["failed_trials"].append(trial["trial_id"])
                if not excluded:
                    group["selection_failed_trials"].append(trial["trial_id"])
        elif trial["status"] == "failed":
            group["failed_trials"].append(trial["trial_id"])
            if not excluded:
                group["selection_failed_trials"].append(trial["trial_id"])
        elif trial["status"] == "cancelled":
            group["cancelled_trials"].append(trial["trial_id"])
    for group in collected.values():
        observations = group["selection_observations"]
        eligible = (len(observations) >= cfg["repeats"] and not group["selection_failed_trials"]
                    and not group["skip_configuration"])
        group["selection_values"], group["per_repeat_metrics"] = {}, [_metrics(o) for o in observations]
        group["per_repeat_telemetry"] = [copy.deepcopy(o.get("telemetry", [])) for o in observations]
        if observations:
            for goal in cfg["objectives"]:
                values = [_metrics(o)[goal["metric"]] for o in observations]
                # Conservative worst repeat for minimization (including latency p99).
                # This is NOT a pooled p99 or an average of p99s.
                group["selection_values"][goal["metric"]] = (
                    statistics.mean(values) if goal["direction"] == "max" else max(values))
            eligible = eligible and all(_within(_metrics(o), cfg["constraints"]) and
                _metrics(o)["failure_rate"] <= cfg["max_trial_failure_rate"] for o in observations)
        group["eligible"] = bool(eligible)
        group["completed_repeats"] = len(group["completed"])
        group["valid_repeats"] = len(observations)
        group["cross_run_variability_available"] = len(observations) > 1
        group["evidence_level"] = "repeated_observations" if len(observations) > 1 else "single_run_exploratory"
    return list(collected.values())


def pareto_frontier(state):
    candidates = [g for g in groups(state) if g["eligible"]]
    goals = state["config"]["objectives"]

    def dominates(left, right):
        a, b = left["selection_values"], right["selection_values"]
        weak = all(a[o["metric"]] >= b[o["metric"]] if o["direction"] == "max" else
                   a[o["metric"]] <= b[o["metric"]] for o in goals)
        strict = any(a[o["metric"]] > b[o["metric"]] if o["direction"] == "max" else
                     a[o["metric"]] < b[o["metric"]] for o in goals)
        return weak and strict

    return [g for g in candidates if not any(dominates(other, g) for other in candidates)]


def _summary(state):
    frontier = pareto_frontier(state)
    public = [{k: copy.deepcopy(g[k]) for k in ("configuration_id", "parameters",
              "completed_repeats", "valid_repeats", "selection_values", "per_repeat_metrics",
              "per_repeat_telemetry", "excluded_trials", "evidence_level",
              "cross_run_variability_available")} for g in frontier]
    return {
        "study_id": state["study_id"], "mode": state["config"]["mode"],
        "phase": state["phase"], "stop_reason": state["stop_reason"],
        "trials_allocated": len(state["trials"]), "charged_requests": state["charged_requests"],
        "pending_trial_id": state["pending_trial_id"], "candidates": public,
        "pending_anomaly": copy.deepcopy(state.get("pending_anomaly")),
        "telemetry_requirements": copy.deepcopy(state["config"].get("telemetry_requirements", [])),
        "telemetry": [{"trial_id": t["trial_id"], "configuration_id": t["configuration_id"],
                       "entries": copy.deepcopy(t["observation"].get("telemetry", []))}
                      for t in state["trials"] if "observation" in t],
        "excluded_trials": [{"trial_id": t["trial_id"], "configuration_id": t["configuration_id"],
                             "reason": t["selection_exclusion"],
                             "anomalies": copy.deepcopy(t["observation"].get("anomalies", []))}
                            for t in state["trials"] if t.get("selection_exclusion")],
        "evidence_level": ("single_run_exploratory" if state["config"]["repeats"] == 1
                           else "repeated_observations_required"),
        "cross_run_variability_available": any(g["cross_run_variability_available"] for g in frontier),
        "recommendation_kind": "single_tested_candidate" if len(public) == 1 else "pareto_candidates",
        "selection_rule": "max objectives: repeat arithmetic mean; min objectives: worst repeat; constraints: every repeat",
        "selection_status": ("simulation_only" if state["config"]["mode"] == "simulation" else
                             "final_configuration_recorded" if state["phase"] == "finished" else "requires_platform_finalization"),
        "global_optimum_proven": False,
        "baseline_restore_parameters": copy.deepcopy(state["baseline_restore_parameters"]),
        "final_configuration": copy.deepcopy(state["final_configuration"]),
    }


def status(state):
    return _summary(state)


def _trial_action(state, trial):
    return {
        "action": "execute_trial", "trial_id": trial["trial_id"],
        "configuration_id": trial["configuration_id"], "parameters": copy.deepcopy(trial["parameters"]),
        "repetition": trial["repetition"], "mode": state["config"]["mode"],
        "target_fingerprint": state["config"]["target_fingerprint"],
        "workload_fingerprint": state["config"]["workload_fingerprint"],
        "requests": state["config"]["requests_per_trial"], "warmup_requests": state["config"]["warmup_requests"],
        "reason": trial["reason"],
        "telemetry_requirements": copy.deepcopy(state["config"].get("telemetry_requirements", [])),
        "steps": ["核对当前目标和参数；中断恢复时先检查已有平台评测，勿重复提交",
                  "通过平台 UI 应用本 trial 参数（已有相同健康配置则复用）",
                  "等待健康就绪并核对实际生效参数，保存证据",
                  "通过平台内置工具预热及执行冻结的探测负载",
                  "保存平台评测 ID、成功失败计数、指标及注明窗口/来源的 telemetry；缺失写 null 和原因",
                  "发现异常时写入 anomalies 并询问是否复测；未经用户明确答复不重复发压，用 record 写回"],
    }


def _stop(state, reason, now=None):
    state["phase"], state["stop_reason"] = "stopped", reason
    _event(state, "search_stopped", reason, now)
    return {"action": "stop", **_summary(state),
            "next_step": "核对候选并完成本次已约定的容量/验证；额外复测先询问，未约定持续测试不自动加测。通过平台 UI 留下候选或恢复基线，再 finalize；validation 仅引用实际验证证据。多目标取舍未确定时不擅自选择。"}


def _unseen_config(state):
    cfg = state["config"]
    existing = {trial["configuration_id"] for trial in state["trials"]}
    baseline = cfg["baseline_parameters"]
    if not state["trials"]:
        return copy.deepcopy(baseline), "baseline_first"
    completed_groups = groups(state)
    for group in completed_groups:
        if (not group["selection_failed_trials"] and not group["skip_configuration"]
                and group["valid_repeats"] < cfg["repeats"]):
            return copy.deepcopy(group["parameters"]), "repeat_before_selection"
    keys = list(cfg["search_space"])
    if cfg["strategy"] == "grid":
        for values in itertools.product(*(cfg["search_space"][key] for key in keys)):
            candidate = {**baseline, **dict(zip(keys, values))}
            if config_id(candidate) not in existing:
                return candidate, "bounded_grid"
        return None, "search_space_exhausted"
    frontier = pareto_frontier(state)
    frontier_ids = {g["configuration_id"] for g in frontier}
    # Try neighbors of the measured frontier first. Fallback exploration allows
    # crossing a locally unpromising point when budget/patience permit.
    anchors = frontier + [g for g in completed_groups if g["configuration_id"] not in frontier_ids]
    for anchor in anchors:
        for key in keys:
            values = cfg["search_space"][key]
            index = [canonical(v) for v in values].index(canonical(anchor["parameters"][key]))
            for neighbor in (index - 1, index + 1):
                if 0 <= neighbor < len(values):
                    candidate = {**anchor["parameters"], key: values[neighbor]}
                    if config_id(candidate) not in existing:
                        return candidate, ("measured_frontier_neighbor" if anchor["configuration_id"] in frontier_ids
                                           else "fallback_neighbor_exploration")
    return None, "search_space_exhausted"


def next_action(state, now=None):
    cfg = state["config"]
    phase = state["phase"]
    if phase == "paused":
        if state.get("pending_anomaly") and state.get("resume_phase") != "rollback":
            return {"action": "ask_retest_confirmation", **_summary(state),
                    "requires": "询问用户是否仅复测该配置一次；resume 证据顶层须含 retest_decision 和真实 user_decision_ref"}
        return {"action": "paused", **_summary(state)}
    if phase == "rollback":
        return {"action": "rollback", "parameters": copy.deepcopy(cfg["baseline_parameters"]),
                "target_fingerprint": cfg["target_fingerprint"],
                "reason": state["rollback_reason"], "requires": "通过平台 UI 恢复基线并健康核验，再 restore 写入证据"}
    if phase in ("stopped", "finished"):
        return {"action": "stop", **_summary(state)}
    if state["pending_trial_id"]:
        trial = next(t for t in state["trials"] if t["trial_id"] == state["pending_trial_id"])
        elapsed = (parse_time(timestamp(now)) - parse_time(state["created_at"])).total_seconds()
        if elapsed >= cfg["budget"]["max_walltime_s"]:
            return {"action": "stop_pending_trial", "trial_id": trial["trial_id"],
                    "reason": "walltime_budget_exhausted", "requires": "停止平台评测并 record 真实完成/取消结果；不得重新提交"}
        return _trial_action(state, trial)
    elapsed = (parse_time(timestamp(now)) - parse_time(state["created_at"])).total_seconds()
    if elapsed >= cfg["budget"]["max_walltime_s"]:
        return _stop(state, "walltime_budget_exhausted", now)
    retest = state.get("approved_retest")
    if not retest and cfg["patience"] and state["no_progress_configurations"] >= cfg["patience"]:
        return _stop(state, "no_progress_patience", now)
    parameters, reason = ((copy.deepcopy(retest["parameters"]), "user_approved_retest")
                          if retest else _unseen_config(state))
    if parameters is None:
        return _stop(state, reason, now)
    cid = config_id(parameters)
    prior = [t for t in state["trials"] if t["configuration_id"] == cid]
    completed_repeats = sum(t["status"] == "completed" for t in prior)
    valid_repeats = sum(t["status"] == "completed" and not t.get("selection_exclusion") for t in prior)
    needed = 1 if retest else cfg["repeats"] - valid_repeats
    if not prior and len({t["configuration_id"] for t in state["trials"]}) >= cfg["budget"]["max_configurations"]:
        return _stop(state, "configuration_budget_exhausted", now)
    if len(state["trials"]) + needed > cfg["budget"]["max_trials"]:
        return _stop(state, "insufficient_repeat_trial_budget", now)
    cost = cfg["requests_per_trial"] + cfg["warmup_requests"]
    if state["charged_requests"] + needed * cost > cfg["budget"]["max_total_requests"]:
        return _stop(state, "insufficient_repeat_request_budget", now)
    trial = {
        "trial_id": state["study_id"] + f"-t{len(state['trials']) + 1:04d}",
        "configuration_id": cid, "parameters": copy.deepcopy(parameters),
        "repetition": completed_repeats + 1, "attempt": len(prior) + 1,
        "status": "pending", "created_at": timestamp(now),
        "reason": reason, "reserved_requests": cost,
    }
    state["trials"].append(trial)
    if retest:
        trial["retest_of"] = retest["trial_id"]
        state.pop("approved_retest")
    state["pending_trial_id"] = trial["trial_id"]
    state["charged_requests"] += cost  # Includes warmup; unknown failed consumption stays reserved.
    _event(state, "trial_allocated", trial["trial_id"], now)
    return _trial_action(state, trial)


def _evidence(evidence, names):
    object_value(evidence, "evidence")
    for name in names:
        nonempty(evidence.get(name), "evidence." + name)


def _ui_observation(state, observation, expected_parameters=None, allow_unavailable=False):
    expected_kind = "synthetic" if state["config"]["mode"] == "simulation" else "measured"
    if observation.get("source") != "platform-ui" or observation.get("measurement_kind") != expected_kind:
        raise ValidationError("UI evidence source/measurement_kind must match the study mode")
    if observation.get("target_fingerprint") != state["config"]["target_fingerprint"]:
        raise ValidationError("target fingerprint mismatch")
    if "observed_parameters" not in observation:
        raise ValidationError("observed_parameters must be explicit; use null plus a reason when unavailable")
    observed = observation["observed_parameters"]
    if observed is None and allow_unavailable:
        nonempty(observation.get("observation_unavailable_reason"), "observation_unavailable_reason")
    else:
        object_value(observed, "observed_parameters")
    if expected_parameters is not None and canonical(observed) != canonical(expected_parameters):
        raise ValidationError("observed parameters differ from required configuration")
    _evidence(observation.get("evidence"), ("configuration", "health"))
    return observed


def record(state, observation, now=None):
    cfg = state["config"]
    obs = copy.deepcopy(object_value(observation, "observation"))
    try:
        encoded_digest = digest(obs)
    except (TypeError, ValueError) as exc:
        raise ValidationError("observation must be finite JSON") from exc
    trial = next((t for t in state["trials"] if t["trial_id"] == obs.get("trial_id")), None)
    if trial is None:
        raise ValidationError("unknown trial_id")
    if trial["status"] != "pending":
        if trial.get("observation_digest") == encoded_digest:
            return {"action": "recorded", "idempotent": True, **_summary(state)}
        raise ValidationError("trial already recorded with different observation")
    if state["phase"] in ("stopped", "finished", "rollback"):
        raise ValidationError("cannot record a new result in this phase")
    if obs.get("source") != "platform-ui":
        raise ValidationError("source must be platform-ui")
    expected_kind = "synthetic" if cfg["mode"] == "simulation" else "measured"
    if obs.get("measurement_kind") != expected_kind:
        raise ValidationError("measurement_kind does not match study mode")
    if obs.get("workload_fingerprint") != cfg["workload_fingerprint"]:
        raise ValidationError("workload fingerprint mismatch")
    outcome = obs.get("status")
    if outcome not in ("completed", "failed", "cancelled"):
        raise ValidationError("status must be completed, failed or cancelled")
    _validate_telemetry(obs, cfg.get("telemetry_requirements", []))
    anomalies = _validate_anomalies(obs)
    if outcome == "completed":
        _ui_observation(state, obs, trial["parameters"])
    else:
        if canonical(obs.get("attempted_parameters")) != canonical(trial["parameters"]):
            raise ValidationError("failed/cancelled trial must retain matching attempted_parameters")
        _ui_observation(state, obs, allow_unavailable=True)
        _evidence(obs["evidence"], ("attempt",))
    benchmark = obs["evidence"].get("benchmark")
    if outcome == "completed":
        _evidence(obs["evidence"], ("benchmark",))
    if benchmark:
        nonempty(benchmark, "evidence.benchmark")
        if any(t.get("observation", {}).get("evidence", {}).get("benchmark") == benchmark for t in state["trials"]
               if t["trial_id"] != trial["trial_id"]):
            raise ValidationError("benchmark evidence already used by another trial")
    operational_failure = False
    if outcome == "completed":
        if obs.get("healthy") is not True:
            raise ValidationError("completed trial requires healthy=true")
        integer(obs.get("requested"), "requested")
        integer(obs.get("succeeded"), "succeeded", 0)
        integer(obs.get("failed"), "failed", 0)
        if obs["requested"] != cfg["requests_per_trial"]:
            raise ValidationError("request count differs from frozen probe workload")
        if obs["succeeded"] + obs["failed"] != obs["requested"]:
            raise ValidationError("request counts do not add up")
        number(obs.get("duration_s"), "duration_s")
        if obs["duration_s"] <= 0:
            raise ValidationError("duration_s must be positive")
        object_value(obs.get("metrics"), "metrics")
        for key, value in obs["metrics"].items():
            number(value, "metrics." + key)
        metrics = _metrics(obs)
        if "failure_rate" in obs["metrics"] and obs["metrics"]["failure_rate"] != metrics["failure_rate"]:
            raise ValidationError("failure_rate must agree with counts")
        for key in {o["metric"] for o in cfg["objectives"]} | set(cfg["constraints"]):
            number(metrics.get(key), "required metric " + key)
        for prefix in ("ttft", "tpot", "itl", "e2e"):
            lo, hi = metrics.get(prefix + "_p50_ms"), metrics.get(prefix + "_p99_ms")
            if lo is not None and hi is not None and lo > hi:
                raise ValidationError(prefix + " p50 exceeds p99")
        operational_failure = metrics["failure_rate"] > cfg["max_trial_failure_rate"]
    else:
        nonempty(obs.get("reason"), "reason")
        if obs.get("metrics"):
            raise ValidationError("failed/cancelled trial must not contain ranked metrics")
        if outcome == "failed":
            if obs.get("failure_kind") not in ("startup", "oom", "health", "benchmark"):
                raise ValidationError("failed trial requires startup/oom/health/benchmark failure_kind")
            operational_failure = True
    trial.update(status=outcome, observation=obs, observation_digest=encoded_digest, finished_at=timestamp(now))
    if anomalies or (outcome == "cancelled" and trial.get("retest_of")):
        trial["selection_exclusion"] = "anomaly_pending"
        state["pending_anomaly"] = {"trial_id": trial["trial_id"],
                                    "configuration_id": trial["configuration_id"],
                                    "anomalies": copy.deepcopy(anomalies),
                                    "reason": ("reported_anomalies" if anomalies else
                                               "approved_retest_cancelled_requires_new_decision")}
    state["pending_trial_id"] = None
    state["ui_parameters"] = copy.deepcopy(obs["observed_parameters"])
    _event(state, "trial_recorded", {"trial_id": trial["trial_id"], "status": outcome}, now)
    if operational_failure:
        if state["phase"] == "paused":
            state["resume_phase"] = "rollback"
        else:
            state["phase"] = "rollback"
        state["rollback_reason"] = obs.get("reason", "trial failure rate exceeded operational guard")
    elif outcome == "cancelled":
        state["phase"], state["stop_reason"] = "paused", "trial_cancelled"
        state["resume_phase"] = "active"
    elif anomalies:
        if state["phase"] != "paused":
            state["resume_phase"] = state["phase"]
        state["phase"], state["stop_reason"] = "paused", "anomaly_requires_retest_decision"
    else:
        group = next(g for g in groups(state) if g["configuration_id"] == trial["configuration_id"])
        if group["valid_repeats"] == cfg["repeats"]:
            signature = sorted({canonical(g["selection_values"]) for g in pareto_frontier(state)})
            progressed = signature != state["frontier_signature"]
            is_baseline = trial["configuration_id"] == config_id(cfg["baseline_parameters"])
            state["no_progress_configurations"] = 0 if progressed or is_baseline else state["no_progress_configurations"] + 1
            state["frontier_signature"] = signature
    return {"action": "recorded", "idempotent": False, **_summary(state)}


def pause(state, reason, now=None):
    nonempty(reason, "reason")
    if state["phase"] == "finished":
        raise ValidationError("finished study cannot be paused")
    if state["phase"] != "paused":
        state["resume_phase"] = state["phase"]
        state["phase"] = "paused"
        _event(state, "paused", reason, now)
    return {"action": "paused", **_summary(state)}


def resume(state, evidence, now=None):
    if state["phase"] != "paused":
        raise ValidationError("only a paused study can resume")
    obs = object_value(evidence, "resume evidence")
    observed = _ui_observation(state, obs)
    if obs.get("healthy") is not True:
        raise ValidationError("resume requires healthy=true; repair through platform UI first")
    allowed = [state["ui_parameters"]]
    if state.get("resume_phase") == "rollback" or state["ui_parameters"] is None:
        allowed.append(state["config"]["baseline_parameters"])
    if state["pending_trial_id"]:
        pending = next(t for t in state["trials"] if t["trial_id"] == state["pending_trial_id"])
        allowed.append(pending["parameters"])
    if not any(canonical(observed) == canonical(params) for params in allowed):
        raise ValidationError("current UI configuration is neither last observed nor pending trial")
    pending = state.get("pending_anomaly")
    decision = obs.get("retest_decision")
    if pending and state.get("resume_phase") != "rollback":
        if decision not in ("approve", "decline"):
            raise ValidationError("anomaly requires explicit retest_decision approve or decline")
        nonempty(obs.get("user_decision_ref"), "user_decision_ref")
    elif decision is not None:
        raise ValidationError("retest decision requires a pending anomaly after baseline restoration")
    state["ui_parameters"] = copy.deepcopy(observed)
    state["phase"] = state.pop("resume_phase", "active")
    _event(state, "resume_ui_verified", copy.deepcopy(obs), now)
    if pending and decision:
        trial = next(t for t in state["trials"] if t["trial_id"] == pending["trial_id"])
        trial["retest_decision"] = {"decision": decision, "user_decision_ref": obs["user_decision_ref"],
                                    "at": timestamp(now)}
        trial["selection_exclusion"] = "anomaly_superseded" if decision == "approve" else "anomaly_unverified"
        state.pop("pending_anomaly")
        state["stop_reason"] = None
        if decision == "approve":
            state["approved_retest"] = {"trial_id": trial["trial_id"],
                                        "parameters": copy.deepcopy(trial["parameters"])}
        elif trial["configuration_id"] == config_id(state["config"]["baseline_parameters"]):
            group = next(g for g in groups(state) if g["configuration_id"] == trial["configuration_id"])
            if group["valid_repeats"] < state["config"]["repeats"]:
                return _stop(state, "baseline_unverified_retest_declined", now)
    return {"action": "resumed", **_summary(state)}


def restore(state, evidence, now=None):
    if state["phase"] != "rollback":
        raise ValidationError("restore is only accepted after a rollback action")
    observed = _ui_observation(state, evidence, state["config"]["baseline_parameters"])
    if evidence.get("healthy") is not True:
        raise ValidationError("restore requires healthy=true")
    state["ui_parameters"] = copy.deepcopy(observed)
    _event(state, "baseline_restored", copy.deepcopy(evidence), now)
    if state.get("pending_anomaly"):
        state["phase"], state["resume_phase"] = "paused", "active"
        state["stop_reason"] = "anomaly_requires_retest_decision"
        return {"action": "restored", **_summary(state)}
    if state["config"]["continue_after_failure"]:
        baseline_id = config_id(state["config"]["baseline_parameters"])
        baseline_group = next((g for g in groups(state) if g["configuration_id"] == baseline_id), None)
        if baseline_group and baseline_group["failed_trials"]:
            return _stop(state, "baseline_failed_requires_diagnosis", now)
        state["phase"], state["stop_reason"] = "active", None
        return {"action": "restored", **_summary(state)}
    return _stop(state, "restored_after_failed_trial", now)


def stop_study(state, reason, now=None):
    nonempty(reason, "reason")
    if state["phase"] == "finished":
        return {"action": "stop", **_summary(state)}
    if state["phase"] == "rollback" or state.get("resume_phase") == "rollback":
        raise ValidationError("verify baseline restoration before ending a failed study")
    if state["pending_trial_id"]:
        if state["phase"] != "paused":
            state["resume_phase"] = state["phase"]
            state["phase"] = "paused"
        _event(state, "stop_requested_pending_trial", reason, now)
        return {"action": "stop_pending_trial", "trial_id": state["pending_trial_id"],
                "reason": reason, "requires": "先通过平台 UI 结束该评测并 record 真实结果，再 stop；不得遗失在途 trial"}
    return _stop(state, "user_stop: " + reason, now)


def finalize(state, configuration_id, evidence, now=None):
    if state["phase"] not in ("stopped", "finished") or state["pending_trial_id"]:
        raise ValidationError("finish or stop the search before finalizing")
    baseline = state["config"]["baseline_parameters"]
    available = {g["configuration_id"]: g["parameters"] for g in pareto_frontier(state)}
    available[config_id(baseline)] = baseline
    if configuration_id not in available:
        raise ValidationError("cannot finalize an untested, insufficient-repeat, infeasible or dominated configuration")
    if state["config"]["mode"] == "simulation" and evidence.get("measurement_kind") != "synthetic":
        raise ValidationError("simulation finalization must be labeled synthetic")
    _ui_observation(state, evidence, available[configuration_id])
    if evidence.get("healthy") is not True:
        raise ValidationError("finalize requires healthy=true")
    if configuration_id != config_id(baseline):
        _evidence(evidence["evidence"], ("validation",))
    final = {"configuration_id": configuration_id, "parameters": copy.deepcopy(available[configuration_id]),
             "evidence": copy.deepcopy(evidence), "verified_at": timestamp(now),
             "meaning": "simulation_only" if state["config"]["mode"] == "simulation" else "platform_final_configuration_recorded",
             "capacity_and_stability": "external UI evidence; controller did not execute or independently certify validation"}
    if state["phase"] == "finished":
        previous = state["final_configuration"]
        if previous["configuration_id"] == configuration_id and previous["evidence"] == evidence:
            return {"action": "finished", **_summary(state)}
        raise ValidationError("final configuration already recorded; do not silently replace")
    state["final_configuration"], state["phase"] = final, "finished"
    _event(state, "final_ui_configuration_verified", final, now)
    return {"action": "finished", **_summary(state)}


def _reject_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError("duplicate JSON key: " + key)
        result[key] = value
    return result


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_reject_duplicates,
                          parse_constant=lambda value: (_ for _ in ()).throw(ValidationError("invalid JSON constant: " + value)))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(str(exc)) from exc


def load_state(path):
    state = read_json(path)
    if not isinstance(state, dict) or state.get("kind") != "offline-platform-autotune-state" or state.get("schema_version") != 1 or type(state.get("schema_version")) is not int:
        raise ValidationError("not an autotune state file")
    cfg = validate_config(state.get("config"))
    if digest(cfg) != state.get("config_digest") or canonical(cfg) != canonical(state["config"]):
        raise ValidationError("study configuration changed; create a new study for a different contract")
    if state.get("phase") not in ("active", "paused", "rollback", "stopped", "finished"):
        raise ValidationError("invalid study phase")
    try:
        canonical(state)
    except (TypeError, ValueError) as exc:
        raise ValidationError("state contains invalid/nonfinite JSON") from exc
    parse_time(state.get("created_at"))
    prefix = "sim-" if cfg["mode"] == "simulation" else "measured-"
    if state.get("study_id") != prefix + digest({"config": cfg, "created_at": state["created_at"]})[:16]:
        raise ValidationError("saved study identity/creation time changed")
    object_value(state.get("baseline_restore_parameters"), "baseline_restore_parameters")
    if canonical(state["baseline_restore_parameters"]) != canonical(cfg["baseline_parameters"]):
        raise ValidationError("baseline restore configuration changed")
    if not isinstance(state.get("trials"), list) or not isinstance(state.get("events"), list):
        raise ValidationError("state trials/events must be arrays")
    ids = [t["trial_id"] for t in state["trials"]]
    if len(ids) != len(set(ids)):
        raise ValidationError("duplicate trial IDs in state")
    pending = [t["trial_id"] for t in state["trials"] if t["status"] == "pending"]
    if pending != ([state["pending_trial_id"]] if state["pending_trial_id"] else []):
        raise ValidationError("pending trial state is inconsistent")
    reserved = 0
    expected_repetition = {}
    expected_attempt = {}
    benchmark_ids = set()
    cost = cfg["requests_per_trial"] + cfg["warmup_requests"]
    for trial in state["trials"]:
        nonempty(trial.get("trial_id"), "trial_id")
        if trial.get("status") not in ("pending", "completed", "failed", "cancelled"):
            raise ValidationError("invalid saved trial status")
        parameters = object_value(trial.get("parameters"), "trial.parameters")
        if set(parameters) != set(cfg["baseline_parameters"]):
            raise ValidationError("saved trial parameter keys changed")
        for key, value in parameters.items():
            permitted = cfg["search_space"].get(key, [cfg["baseline_parameters"][key]])
            if canonical(value) not in [canonical(v) for v in permitted]:
                raise ValidationError("saved trial parameters outside declared search space")
        cid = config_id(parameters)
        if trial.get("configuration_id") != cid:
            raise ValidationError("saved configuration ID disagrees with parameters")
        expected_attempt[cid] = expected_attempt.get(cid, 0) + 1
        integer(trial.get("attempt"), "saved attempt")
        if trial["attempt"] != expected_attempt[cid]:
            raise ValidationError("saved attempt sequence is inconsistent")
        expected_repetition.setdefault(cid, 1)
        integer(trial.get("repetition"), "saved repetition")
        if trial.get("repetition") != expected_repetition[cid]:
            raise ValidationError("saved repetition sequence is inconsistent")
        if trial["status"] == "completed":
            expected_repetition[cid] += 1
        integer(trial.get("reserved_requests"), "reserved_requests")
        if trial.get("reserved_requests") != cost:
            raise ValidationError("saved request reservation changed")
        reserved += cost
        if trial["status"] != "pending":
            observation = object_value(trial.get("observation"), "saved observation")
            if digest(observation) != trial.get("observation_digest"):
                raise ValidationError("saved observation digest mismatch")
            if observation.get("trial_id") != trial["trial_id"] or observation.get("status") != trial["status"]:
                raise ValidationError("saved observation identity/status mismatch")
            benchmark = observation.get("evidence", {}).get("benchmark")
            if benchmark:
                if benchmark in benchmark_ids:
                    raise ValidationError("saved benchmark evidence was reused")
                benchmark_ids.add(benchmark)
    integer(state.get("charged_requests"), "charged_requests", 0)
    if state.get("charged_requests") != reserved:
        raise ValidationError("saved request budget accounting is inconsistent")
    if reserved > cfg["budget"]["max_total_requests"] or len(state["trials"]) > cfg["budget"]["max_trials"]:
        raise ValidationError("saved trials exceed study budget")
    if len(expected_repetition) > cfg["budget"]["max_configurations"]:
        raise ValidationError("saved configurations exceed study budget")
    _validate_retest_state(state)
    return state


def _validate_retest_state(state):
    trials = {trial["trial_id"]: trial for trial in state["trials"]}
    waiting = []
    used_approvals = set()
    for trial in state["trials"]:
        exclusion = trial.get("selection_exclusion")
        if exclusion:
            if exclusion not in ("anomaly_pending", "anomaly_superseded", "anomaly_unverified"):
                raise ValidationError("invalid saved selection exclusion")
            if not (trial.get("observation", {}).get("anomalies") or
                    (trial.get("retest_of") and trial["status"] == "cancelled")):
                raise ValidationError("selection exclusion has no recorded anomaly or cancelled retest")
            if exclusion == "anomaly_pending":
                waiting.append(trial["trial_id"])
            else:
                decision = object_value(trial.get("retest_decision"), "saved retest decision")
                expected = "approve" if exclusion == "anomaly_superseded" else "decline"
                if decision.get("decision") != expected:
                    raise ValidationError("saved exclusion disagrees with retest decision")
                nonempty(decision.get("user_decision_ref"), "saved user_decision_ref")
                parse_time(decision.get("at"))
        source_id = trial.get("retest_of")
        if source_id:
            source = trials.get(source_id)
            if (not source or source.get("selection_exclusion") != "anomaly_superseded" or
                    source["configuration_id"] != trial["configuration_id"] or source_id in used_approvals):
                raise ValidationError("saved retest lacks a unique approved source configuration")
            used_approvals.add(source_id)
    pending = state.get("pending_anomaly")
    if waiting != ([pending.get("trial_id")] if isinstance(pending, dict) else []):
        raise ValidationError("saved anomaly confirmation gate is inconsistent")
    if pending:
        source = trials[pending["trial_id"]]
        if (pending.get("configuration_id") != source["configuration_id"] or
                pending.get("anomalies") != source["observation"].get("anomalies", []) or
                state["phase"] not in ("paused", "rollback", "stopped", "finished")):
            raise ValidationError("saved pending anomaly details/phase are inconsistent")
    approved = state.get("approved_retest")
    if approved:
        object_value(approved, "saved approved_retest")
        source = trials.get(approved.get("trial_id"))
        if (pending or state["pending_trial_id"] or not source or
                source.get("selection_exclusion") != "anomaly_superseded" or
                source["trial_id"] in used_approvals or
                canonical(source["parameters"]) != canonical(approved.get("parameters"))):
            raise ValidationError("saved approved retest is inconsistent")


def write_state(path, state):
    destination = Path(path)
    temporary = destination.with_name(destination.name + ".tmp")
    data = json.dumps(state, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    with temporary.open("w", encoding="utf-8", newline="\n") as output:
        output.write(data)
        output.flush()
        os.fsync(output.fileno())
    os.replace(temporary, destination)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("init", "next", "status", "record", "pause", "resume", "restore", "stop", "finalize"):
        item = sub.add_parser(command)
        item.add_argument("--state", required=True, type=Path)
        if command == "init":
            item.add_argument("--config", required=True, type=Path)
        elif command == "record":
            item.add_argument("--observation", required=True, type=Path)
        elif command in ("pause", "stop"):
            item.add_argument("--reason", required=True)
        elif command in ("resume", "restore", "finalize"):
            item.add_argument("--evidence", required=True, type=Path)
        if command == "finalize":
            item.add_argument("--configuration-id", required=True)
    args = parser.parse_args(argv)
    lock_path = args.state.with_name(args.state.name + ".lock")
    locked = False
    try:
        if args.command == "status":
            result = status(load_state(args.state))
        else:
            # Prevent separate Codex processes from reserving the same state concurrently.
            with lock_path.open("x", encoding="utf-8") as lock:
                lock.write(str(os.getpid()))
            locked = True
            if args.command == "init":
                if args.state.exists():
                    raise ValidationError("state already exists; use next/resume, not init")
                state = init_study(read_json(args.config))
                result = {"action": "initialized", **status(state)}
            else:
                state = load_state(args.state)
                if args.command == "next":
                    result = next_action(state)
                elif args.command == "record":
                    result = record(state, read_json(args.observation))
                elif args.command == "pause":
                    result = pause(state, args.reason)
                elif args.command == "stop":
                    result = stop_study(state, args.reason)
                elif args.command == "resume":
                    result = resume(state, read_json(args.evidence))
                elif args.command == "restore":
                    result = restore(state, read_json(args.evidence))
                else:
                    result = finalize(state, args.configuration_id, read_json(args.evidence))
            write_state(args.state, state)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (ValidationError, OSError, TypeError, KeyError) as exc:
        print("autotune: " + str(exc), file=sys.stderr)
        return 2
    finally:
        if locked:
            lock_path.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
