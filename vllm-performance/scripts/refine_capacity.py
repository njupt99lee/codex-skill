#!/usr/bin/env python3
"""Suggest one offline capacity-refinement step; all tests remain platform UI work.

This is a stateless advisor, not a benchmark runner or study controller. Its
budget counts distinct observed interior concurrency points; the two supplied
boundaries do not count. Keep the same search config and append retained runs.
"""

import argparse
import copy
import importlib.util
import json
from pathlib import Path
import statistics
import sys


# Load the sibling validator explicitly, including under isolated Python runtimes.
_spec = importlib.util.spec_from_file_location("capacity_result_contract", Path(__file__).with_name("analyze_results.py"))
_contract = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_contract)
ValidationError = _contract.ValidationError
CONTEXT_FIELDS = ("configuration_id", "scenario_id", "workload_fingerprint", "measurement_kind")
CONSTRAINTS = {"max_ttft_p99_ms": "ttft_p99_ms", "max_tpot_p99_ms": "tpot_p99_ms",
               "max_failure_rate": "failure_rate"}
MEASUREMENTS = ("duration_s", "requested", "succeeded", "failed", "output_tokens_per_s") + _contract.LATENCIES


def validate_config(raw):
    _contract.finite_json(raw)
    if not isinstance(raw, dict) or type(raw.get("schema_version")) is not int or raw["schema_version"] != 1:
        raise ValidationError("search.schema_version must be integer 1")
    config = copy.deepcopy(raw)
    allowed = set(CONTEXT_FIELDS) | {"schema_version", "mode", "lower_concurrency", "upper_concurrency",
                                   "min_repeats", "resolution", "max_new_points", "constraints"}
    if set(config) - allowed:
        raise ValidationError("unknown search fields: " + ", ".join(sorted(set(config) - allowed)))
    for name in CONTEXT_FIELDS:
        if not isinstance(config.get(name), str) or not config[name].strip():
            raise ValidationError(f"search.{name}: must be a nonempty string")
    if config["measurement_kind"] not in _contract.KINDS:
        raise ValidationError("measurement_kind must be measured or synthetic")
    if config.get("mode") not in ("pareto", "throughput", "slo_boundary"):
        raise ValidationError("mode must be pareto, throughput or slo_boundary")
    config.setdefault("min_repeats", 1)
    config.setdefault("resolution", 1)
    for name in ("lower_concurrency", "upper_concurrency", "min_repeats", "resolution", "max_new_points"):
        _contract.number(config.get(name), name, integer=True, positive=True)
    if config["lower_concurrency"] >= config["upper_concurrency"]:
        raise ValidationError("lower_concurrency must be < upper_concurrency")
    config.setdefault("constraints", {})
    constraints = config["constraints"]
    if not isinstance(constraints, dict) or set(constraints) - set(CONSTRAINTS):
        raise ValidationError("constraints accepts only max_ttft_p99_ms, max_tpot_p99_ms, max_failure_rate")
    _contract.validate_slo(constraints, config["min_repeats"])
    if config["mode"] == "slo_boundary" and not any(value is not None for value in constraints.values()):
        raise ValidationError("slo_boundary needs at least one business constraint")
    return config


def validated_records(results):
    """Validate malformed values strictly while retaining incomplete runs for review.

    Incomplete completed records cannot pass the existing completed-run schema.
    A validation-only copy uses its incomplete-run branch; the original status,
    absent fields and measurements remain untouched in the returned evidence.
    """
    _contract.finite_json(results)
    checked = copy.deepcopy(results)
    incomplete = {}
    if isinstance(checked, dict) and isinstance(checked.get("runs"), list):
        for index, run in enumerate(checked["runs"]):
            if not isinstance(run, dict) or run.get("status") != "completed":
                continue
            missing = [name for name in MEASUREMENTS if run.get(name) is None]
            if missing:
                incomplete[index] = "incomplete_measurements:" + ",".join(missing)
                run["status"] = "failed"
                for name in missing:
                    run.pop(name, None)
    validated = _contract.validate_data(checked)
    originals = copy.deepcopy(results["runs"])
    for index, run in enumerate(validated):
        if index in incomplete and all(name in run for name in ("requested", "succeeded", "failed")):
            if run["succeeded"] + run["failed"] != run["requested"]:
                raise ValidationError(f"runs[{index}]: succeeded + failed must equal requested")
    return originals, incomplete


def summarize_point(concurrency, indexed_runs, config, incomplete):
    members = sorted(indexed_runs, key=lambda item: item[1]["repetition"])
    usable, issues = [], []
    for index, run in members:
        reason = incomplete.get(index)
        if run["status"] != "completed":
            reason = "run_" + run["status"]
        elif run.get("succeeded") == 0:
            reason = "no_successful_requests"
        if reason:
            issues.append({"run_id": run["run_id"], "reason": reason})
        else:
            usable.append(run)
    point = {"concurrency": concurrency, "runs": [run for _, run in members],
             "completed_repeats": len(usable), "review_reasons": issues,
             "evidence_status": ("single_run_exploratory" if len(usable) == 1 else
                                 "repeated_observations" if usable else "no_completed_runs"),
             "repeat_variance_status": "observed_repeat_range" if len(usable) > 1 else "no_repeat_variance",
             "constraint_status": "not_requested", "output_tokens_per_s": None}
    throughput = [run["output_tokens_per_s"] for run in usable]
    if throughput:
        point["output_tokens_per_s"] = {"per_run": throughput, "mean": statistics.mean(throughput),
                                        "min": min(throughput), "max": max(throughput)}
    for name in ("ttft_p99_ms", "tpot_p99_ms", "failure_rate"):
        values = [(run["failed"] / run["requested"] if name == "failure_rate" else run[name]) for run in usable]
        point[name] = {"per_run": values, "min": min(values), "max": max(values), "worst": max(values)} if values else None
    constraints = {name: value for name, value in config["constraints"].items() if value is not None}
    if issues:
        point["constraint_status"] = "review"
    elif len(usable) < config["min_repeats"]:
        point["constraint_status"] = "insufficient_repeats"
    elif constraints:
        passed = [all((run["failed"] / run["requested"] if CONSTRAINTS[name] == "failure_rate"
                       else run[CONSTRAINTS[name]]) <= threshold for name, threshold in constraints.items())
                  for run in usable]
        if all(passed):
            point["constraint_status"] = "pass"
        elif not any(passed):
            point["constraint_status"] = "fail"
        else:
            point["constraint_status"] = "review"
            issues.append({"run_ids": [run["run_id"] for run in usable], "reason": "constraint_crossing_variation"})
    return point


def observation(point):
    return {name: copy.deepcopy(point[name]) for name in
            ("concurrency", "output_tokens_per_s", "ttft_p99_ms", "tpot_p99_ms", "failure_rate", "constraint_status",
             "evidence_status", "repeat_variance_status")}


def frontier(points):
    """Maximize mean output throughput, minimize worst per-run p99 and failure rate."""
    def objectives(point):
        return (-point["output_tokens_per_s"]["mean"], point["ttft_p99_ms"]["worst"],
                point["tpot_p99_ms"]["worst"], point["failure_rate"]["worst"])
    vectors = [objectives(point) for point in points]
    return [observation(point) for point, vector in zip(points, vectors)
            if not any(all(a <= b for a, b in zip(other, vector)) and
                       any(a < b for a, b in zip(other, vector)) for other in vectors)]


def suggest_next(config, results):
    """Return a suggestion/review/stop report without mutation, I/O or execution."""
    config = validate_config(config)
    runs, incomplete = validated_records(results)
    context = {name: config[name] for name in CONTEXT_FIELDS}
    context["source"] = "platform-ui"
    for run in runs:
        if any(run[name] != value for name, value in context.items()):
            raise ValidationError(f"run {run['run_id']!r}: mixed or mismatched frozen context; split results first")
    low, high = config["lower_concurrency"], config["upper_concurrency"]
    grouped, ignored = {}, set()
    for index, run in enumerate(runs):
        concurrency = run["concurrency"]
        if low <= concurrency <= high:
            grouped.setdefault(concurrency, []).append((index, run))
        else:
            ignored.add(concurrency)
    points = [summarize_point(c, grouped[c], config, incomplete) for c in sorted(grouped)]
    tested = sorted(grouped)
    anchors = sorted(set(tested) | {low, high})
    intervals = [{"lower": a, "upper": b, "width": b - a,
                  "eligible_for_refinement": b - a > config["resolution"]}
                 for a, b in zip(anchors, anchors[1:]) if b - a > 1]
    # Inclusive integer ranges avoid expanding a potentially large search space.
    gaps = [{"lower": a + 1, "upper": b - 1}
            for a, b in zip([low - 1] + tested, tested + [high + 1]) if b - a > 1]
    eligible = [point for point in points if point["completed_repeats"] >= config["min_repeats"]
                and point["constraint_status"] in {"pass", "not_requested"}]
    observed_frontier = frontier(eligible)
    mean_leader = (max(eligible, key=lambda point: (point["output_tokens_per_s"]["mean"], -point["concurrency"]))
                   if eligible and config["mode"] == "throughput" else None)
    contenders, verification = [], set()
    if mean_leader:
        leader_range = mean_leader["output_tokens_per_s"]
        contenders = [point for point in eligible
                      if point["output_tokens_per_s"]["min"] <= leader_range["max"]
                      and leader_range["min"] <= point["output_tokens_per_s"]["max"]]
    ranking_uncertain = len(contenders) > 1
    if ranking_uncertain:
        for point in contenders:
            index = tested.index(point["concurrency"])
            verification.update(tested[max(0, index - 1):index + 2])
    # Range overlap signals uncertainty for the user's retest decision, not a significance test.
    best = mean_leader if not ranking_uncertain else None
    verification_note = (
        "Report the uncertainty and ask the user whether to append independent platform-UI verification runs "
        "at the contenders and their listed tested neighbors. Do not schedule or run these retests without "
        "the user's answer; preserve earlier evidence and report unresolved ties. "
        "Overlapping observed ranges do not establish a unique throughput winner."
        if ranking_uncertain else None)
    passes = [point["concurrency"] for point in points if point["constraint_status"] == "pass"]
    failures = [point["concurrency"] for point in points if point["constraint_status"] == "fail"]
    report = {"schema_version": 1, "analysis_kind": "offline_capacity_refinement", "config": config,
              "context": context, "status": None, "reason": None, "message": None, "next_test": None,
              "points": points, "tested_concurrency": tested, "ignored_concurrency": sorted(ignored),
              "new_points_used": len([c for c in tested if low < c < high]),
              "remaining_intervals": intervals, "untested_concurrency_ranges": gaps,
              "frontier": observed_frontier, "best_observed": observation(best) if best else None,
              "mean_leader": observation(mean_leader) if mean_leader else None,
              "throughput_contenders": [observation(point) for point in contenders],
              "ranking_uncertain": ranking_uncertain, "verification_concurrency": sorted(verification),
              "needs_user_retest_decision": ranking_uncertain,
              "verification_note": verification_note,
              "boundaries": {"highest_observed_pass": max(passes) if passes else None,
                             "lowest_observed_fail": min(failures) if failures else None},
              "uncertainty_interval": None,
              "limitations": ["Observed points within the supplied interval only; no global capacity or optimum claim.",
                              "Per-run p99 values and their ranges are not a pooled p99.",
                              "The frontier uses point estimates; it does not establish statistical significance.",
                              "A single run is exploratory (single_run_exploratory / no_repeat_variance); meeting min_repeats or constraints does not establish statistical stability.",
                              "No constraints means no business SLO acceptance; synthetic records are examples only."]}

    def finish(status, reason, message):
        if status == "review":
            report["needs_user_retest_decision"] = True
            message += " Report the anomaly and ask the user whether to retest; do not schedule or run repeat tests without the user's answer."
        if verification_note:
            message += " " + verification_note
        report.update(status=status, reason=reason, message=message)
        return report

    def suggest(concurrency, reason):
        members = [run for _, run in grouped.get(concurrency, [])]
        used = {run["repetition"] for run in members}
        repetitions, candidate = [], 1
        while len(repetitions) < config["min_repeats"] - len(members):
            if candidate not in used:
                repetitions.append(candidate)
            candidate += 1
        report["next_test"] = {**context, "concurrency": concurrency, "repetitions": repetitions}
        return finish("suggest", reason, "Run the suggested repetitions through the platform UI and append their records.")

    if any(point["review_reasons"] for point in points):
        return finish("review", "records_require_review", "Preserve all original records; investigate incomplete, failed, skipped or unstable observations before continuing.")
    if config["mode"] == "slo_boundary" and passes and failures and min(failures) < max(passes):
        return finish("review", "non_monotonic_constraints", "A lower concurrency fails while a higher concurrency passes; do not bisect this contradictory evidence.")
    for concurrency in [low, high] + [c for c in tested if low < c < high]:
        if len(grouped.get(concurrency, [])) < config["min_repeats"]:
            return suggest(concurrency, "complete_repetitions")

    candidates = [interval for interval in intervals if interval["eligible_for_refinement"]]
    if config["mode"] == "slo_boundary":
        if not failures:
            return finish("stop", "upper_bound_passes", "The supplied upper boundary still passes the supplied constraints; the capacity limit has not been found.")
        if not passes:
            return finish("stop", "no_feasible_boundary", "No tested point is known to pass the supplied constraints; no feasible lower boundary or capacity is established.")
        left, right = max(passes), min(failures)
        report["uncertainty_interval"] = {"lower_pass": left, "upper_fail": right}
        candidates = [{"lower": left, "upper": right}] if right - left > config["resolution"] else []
    if not candidates:
        return finish("stop", "resolution_reached", "No remaining refinement interval exceeds the requested integer resolution; untested points remain explicitly listed.")
    if report["new_points_used"] >= config["max_new_points"]:
        return finish("stop", "new_point_budget_exhausted", "The interior-point budget is exhausted; retained intervals and untested points remain uncertain.")
    preferred = {point["concurrency"] for point in (contenders or observed_frontier)}
    interval = min(candidates, key=lambda item: (not bool({item["lower"], item["upper"]} & preferred),
                                                -(item["upper"] - item["lower"]), item["lower"]))
    return suggest((interval["lower"] + interval["upper"]) // 2, "refine_interval")


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"),
                          parse_constant=_contract.reject_constant, object_pairs_hook=_contract.unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read JSON {path}: {exc}") from exc


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "constraints is an optional object of max_ttft_p99_ms / max_tpot_p99_ms / max_failure_rate "
        "business limits (not autotune.py's constraints structure and not default SLOs). "
        "Use pareto without a single priority; throughput only when throughput is the requested priority. "
        "slo_boundary needs at least one non-null constraint."))
    parser.add_argument("config", help="capacity-search JSON (schema_version=1)")
    parser.add_argument("results", help="normalized results JSON with retained runs")
    parser.add_argument("--output", required=True, help="new JSON report path; existing paths are never overwritten")
    args = parser.parse_args(argv)
    try:
        report = suggest_next(load_json(args.config), load_json(args.results))
        encoded = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        with Path(args.output).open("x", encoding="utf-8") as stream:
            stream.write(encoded)
    except (ValidationError, OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(args.output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
