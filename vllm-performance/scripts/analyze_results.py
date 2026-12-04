#!/usr/bin/env python3
"""Validate and summarize offline vLLM benchmark records using only the stdlib.

This program never runs benchmarks or contacts an endpoint. Run with --help for
the CLI; the skill's data-contract reference documents the input contract.
"""

import argparse
import html
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import textwrap


SOURCES = {"platform-ui", "vllm-bench-serve", "guidellm"}
KINDS = {"measured", "synthetic"}
STATUSES = {"completed", "failed", "skipped"}
GROUP_FIELDS = (
    "configuration_id", "scenario_id", "workload_fingerprint", "source",
    "measurement_kind", "concurrency",
)
LATENCIES = ("ttft_p50_ms", "ttft_p99_ms", "tpot_p50_ms", "tpot_p99_ms")
OPTIONAL_METRICS = (
    "actual_input_tokens_mean", "actual_output_tokens_mean", "itl_p99_ms",
    "e2e_p99_ms",
)
OUTPUT_FILES = ("summary.json", "summary.md", "throughput.svg", "ttft.svg", "tpot.svg")


class ValidationError(ValueError):
    """Input or output contract violation safe to present to a CLI user."""


def number(value, label, minimum=0, integer=False, nullable=False, positive=False):
    if value is None and nullable:
        return value
    expected = (int,) if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, expected):
        raise ValidationError(f"{label}: expected {'integer' if integer else 'number'}")
    try:
        finite = math.isfinite(value)
    except (OverflowError, TypeError):
        finite = False
    if not finite or value < minimum or (positive and value <= 0):
        raise ValidationError(f"{label}: must be finite and {'> 0' if positive else f'>= {minimum}'}")
    return value


def required(record, field, label):
    if field not in record:
        raise ValidationError(f"{label}: missing {field}")
    return record[field]


def finite_json(value, label="input"):
    """Reject non-finite JSON values even in optional metadata."""
    if isinstance(value, float) and not math.isfinite(value):
        raise ValidationError(f"{label}: NaN/Infinity is forbidden")
    if isinstance(value, dict):
        for key, item in value.items():
            finite_json(item, f"{label}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            finite_json(item, f"{label}[{index}]")


def validate_data(data):
    """Return validated independent run dictionaries, without changing input."""
    finite_json(data)
    if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValidationError("schema_version must be integer 1")
    if not isinstance(data.get("runs"), list):
        raise ValidationError("runs must be an array")
    runs, ids, observations = [], set(), set()
    for index, raw in enumerate(data["runs"]):
        label = f"runs[{index}]"
        if not isinstance(raw, dict):
            raise ValidationError(f"{label}: must be an object")
        run = dict(raw)
        for field in ("run_id",) + GROUP_FIELDS[:5] + ("status",):
            value = required(run, field, label)
            if not isinstance(value, str) or not value.strip():
                raise ValidationError(f"{label}.{field}: must be a nonempty string")
        for field, allowed in (("source", SOURCES), ("measurement_kind", KINDS), ("status", STATUSES)):
            if run[field] not in allowed:
                raise ValidationError(f"{label}.{field}: expected one of {', '.join(sorted(allowed))}")
        for field in ("concurrency", "repetition"):
            number(required(run, field, label), f"{label}.{field}", integer=True, positive=True)
        if run["run_id"] in ids:
            raise ValidationError(f"{label}: duplicate run_id {run['run_id']!r}")
        ids.add(run["run_id"])
        # The measurement-kind flag cannot make a repeated observation distinct.
        observation = tuple(run[k] for k in GROUP_FIELDS[:4]) + (run["concurrency"], run["repetition"])
        if observation in observations:
            raise ValidationError(f"{label}: duplicate configuration/scenario/workload/source/concurrency/repetition")
        observations.add(observation)
        complete = run["status"] == "completed"
        for field in ("duration_s", "requested", "succeeded", "failed", "output_tokens_per_s") + LATENCIES:
            if complete:
                required(run, field, label)
            if field not in run:
                continue
            number(run[field], f"{label}.{field}",
                   integer=field in ("requested", "succeeded", "failed"),
                   nullable=field in LATENCIES and (not complete or run.get("succeeded") == 0),
                   positive=field in ("duration_s", "requested"))
        if complete and run["succeeded"] + run["failed"] != run["requested"]:
            raise ValidationError(f"{label}: succeeded + failed must equal requested")
        for metric in ("ttft", "tpot"):
            p50, p99 = run.get(f"{metric}_p50_ms"), run.get(f"{metric}_p99_ms")
            if p50 is not None and p99 is not None and p99 < p50:
                raise ValidationError(f"{label}.{metric}: p99 must be >= p50")
        for field in OPTIONAL_METRICS:
            if field in run:
                number(run[field], f"{label}.{field}", nullable=True)
        runs.append(run)
    return runs


def reject_constant(value):
    raise ValidationError(f"non-finite JSON number is forbidden: {value}")


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValidationError(f"duplicate JSON key is forbidden: {key!r}")
        result[key] = value
    return result


def load_runs(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"),
                          parse_constant=reject_constant, object_pairs_hook=unique_object)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValidationError(f"cannot read input JSON: {exc}") from exc
    return validate_data(data)


def value_range(values):
    present = [v for v in values if v is not None]
    return {"min": min(present), "max": max(present)} if present else None


def finite_median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    # All accepted throughput values are nonnegative. Avoid overflowing a+b.
    low, high = ordered[middle - 1], ordered[middle]
    return low + (high - low) / 2


def validate_slo(slo, min_repeats):
    number(min_repeats, "min_repeats", integer=True, positive=True)
    for name in ("max_ttft_p99_ms", "max_tpot_p99_ms", "max_failure_rate"):
        number(slo.get(name), name, nullable=True)
    if slo.get("max_failure_rate") is not None and slo["max_failure_rate"] > 1:
        raise ValidationError("max_failure_rate must be between 0 and 1")


def analyze_results(runs, slo=None, min_repeats=1):
    """Summarize validated runs. Percentiles stay attached to each repetition."""
    slo = {name: (slo or {}).get(name) for name in
           ("max_ttft_p99_ms", "max_tpot_p99_ms", "max_failure_rate")}
    validate_slo(slo, min_repeats)
    complete_slo = all(value is not None for value in slo.values())
    grouped = {}
    for run in runs:
        grouped.setdefault(tuple(run[k] for k in GROUP_FIELDS), []).append(run)
    groups, excluded = [], []
    for key, members in sorted(grouped.items()):
        completed = sorted((r for r in members if r["status"] == "completed"), key=lambda r: r["repetition"])
        other = sorted((r for r in members if r["status"] != "completed"), key=lambda r: r["repetition"])
        excluded.extend(other)
        throughput = [r["output_tokens_per_s"] for r in completed]
        requested = sum(r["requested"] for r in completed)
        failed = sum(r["failed"] for r in completed)
        group = dict(zip(GROUP_FIELDS, key))
        group.update({
            "completed_repeats": len(completed),
            "evidence_status": ("single_run_exploratory" if len(completed) == 1 else
                                "repeated_observations" if completed else "no_completed_runs"),
            "repeat_variance_status": "observed_repeat_range" if len(completed) > 1 else "no_repeat_variance",
            "excluded_run_ids": [r["run_id"] for r in other],
            "completed_runs": completed,
            "output_tokens_per_s": {
                "mean": statistics.mean(throughput), "median": finite_median(throughput),
                "min": min(throughput), "max": max(throughput),
            } if throughput else None,
            "requests": {
                "requested": requested, "succeeded": sum(r["succeeded"] for r in completed),
                "failed": failed, "pooled_failure_rate": failed / requested if requested else None,
            },
        })
        for metric in ("ttft", "tpot"):
            group[metric] = {
                "per_run": [{"run_id": r["run_id"], "repetition": r["repetition"],
                             "p50_ms": r[f"{metric}_p50_ms"], "p99_ms": r[f"{metric}_p99_ms"]}
                            for r in completed],
                "p50_range_ms": value_range(r[f"{metric}_p50_ms"] for r in completed),
                "p99_range_ms": value_range(r[f"{metric}_p99_ms"] for r in completed),
            }
        reasons = []
        if not complete_slo:
            reasons.append("incomplete_slo")
        if group["measurement_kind"] == "synthetic":
            reasons.append("synthetic_data")
        if len(completed) < min_repeats:
            reasons.append("insufficient_completed_repeats")
        if other:
            reasons.append("failed_or_skipped_runs")
        if complete_slo:
            for run in completed:
                if (run["ttft_p99_ms"] is None or run["tpot_p99_ms"] is None or
                        run["succeeded"] == 0):
                    reasons.append(f"missing_successful_latency:{run['run_id']}")
                    continue
                if (run["ttft_p99_ms"] > slo["max_ttft_p99_ms"] or
                        run["tpot_p99_ms"] > slo["max_tpot_p99_ms"] or
                        run["failed"] / run["requested"] > slo["max_failure_rate"]):
                    reasons.append(f"slo_exceeded:{run['run_id']}")
        group["eligible"] = not reasons
        group["eligibility_reasons"] = reasons
        groups.append(group)
    # Select only among comparable scenario/workload/source groups. Configuration
    # and C may vary, but measured and synthetic results never compete.
    winners = {}
    for index, group in enumerate(groups):
        if not group["eligible"]:
            continue
        key = tuple(group[k] for k in ("scenario_id", "workload_fingerprint", "source"))
        if key not in winners or group["output_tokens_per_s"]["mean"] > groups[winners[key]]["output_tokens_per_s"]["mean"]:
            winners[key] = index
    selections = []
    for key, index in sorted(winners.items()):
        group = groups[index]
        selections.append({**{k: group[k] for k in GROUP_FIELDS},
                           "group_index": index,
                           "evidence_status": group["evidence_status"],
                           "repeat_variance_status": group["repeat_variance_status"],
                           "mean_output_tokens_per_s": group["output_tokens_per_s"]["mean"]})
    return {"schema_version": 1, "analysis_kind": "offline_observations",
            "slo": slo, "slo_complete": complete_slo, "min_repeats": min_repeats,
            "selection_rule": "highest observed mean throughput among eligible groups within each scenario/workload/source; ties use sorted group order",
            "groups": groups, "excluded_runs": excluded, "selected_candidates": selections}


def display(value):
    return "—" if value is None else f"{value:.4g}"


def md_text(value):
    return html.escape(str(value)).replace("|", "&#124;").replace("\n", " ").replace("\r", " ")


def describe_group(group):
    kind = "模拟数据" if group["measurement_kind"] == "synthetic" else "实测"
    return " / ".join(str(group[k]) for k in GROUP_FIELDS[:4]) + f" / {kind} / C={group['concurrency']}"


def render_markdown(summary):
    lines = ["# 离线性能结果分析", "",
             "以下结果仅描述输入记录；不代表生产验收、全局最优配置或未测容量。模拟数据永不进入合格候选。",
             "每轮 p50/p99 独立保留，范围是各轮统计值的最小值与最大值，不是合并请求后的分位数。",
             "单轮结果标记 single_run_exploratory / no_repeat_variance：无法估计跨轮波动；满足最少轮数或给定阈值不代表统计稳定。",
             "运行 failed/skipped 单列，不按零吞吐计入均值；请求失败率只汇总 completed 轮次。", "",
             f"最少完成重复轮数：{summary['min_repeats']}。"]
    if summary["slo_complete"]:
        slo = summary["slo"]
        lines.append(f"逐轮阈值：TTFT p99 ≤ {display(slo['max_ttft_p99_ms'])} ms；TPOT p99 ≤ {display(slo['max_tpot_p99_ms'])} ms；请求失败率 ≤ {display(slo['max_failure_rate'])}。")
    else:
        lines.append("未提供完整的三项 SLO：仅展示观测结果，不推荐最优或合格容量档。")
    lines += ["", "## 分组观测", "", "| 配置 / 场景 / 负载 / 来源 / 类型 / 并发 | 完成轮数 | 吞吐 mean / median / min / max (tokens/s) | 请求失败 / 总数（合并失败率） | 候选状态 |",
              "| --- | ---: | --- | --- | --- |"]
    for group in summary["groups"]:
        stats, requests = group["output_tokens_per_s"], group["requests"]
        stats_text = " / ".join(display(stats[k]) for k in ("mean", "median", "min", "max")) if stats else "无完成轮次"
        eligible = "满足给定 SLO" if group["eligible"] else "未入选：" + ", ".join(group["eligibility_reasons"])
        if group["evidence_status"] == "single_run_exploratory":
            eligible += "；single_run_exploratory / no_repeat_variance"
        lines.append(f"| {md_text(describe_group(group))} | {group['completed_repeats']} | {stats_text} | {requests['failed']} / {requests['requested']}（{display(requests['pooled_failure_rate'])}） | {md_text(eligible)} |")
    lines += ["", "## 每轮时延与跨轮范围", ""]
    for group in summary["groups"]:
        lines += [f"### {md_text(describe_group(group))}", "",
                  "| run_id / 重复轮 | TTFT p50 / p99 (ms) | TPOT p50 / p99 (ms) |", "| --- | --- | --- |"]
        for run in group["completed_runs"]:
            lines.append(f"| {md_text(run['run_id'])} / {run['repetition']} | {display(run['ttft_p50_ms'])} / {display(run['ttft_p99_ms'])} | {display(run['tpot_p50_ms'])} / {display(run['tpot_p99_ms'])} |")
        lines.append("")
        for metric in ("ttft", "tpot"):
            ranges = []
            for quantile in ("p50", "p99"):
                bounds = group[metric][f"{quantile}_range_ms"]
                ranges.append(f"{quantile}: {display(bounds['min'])}–{display(bounds['max'])} ms" if bounds else f"{quantile}: 无数据")
            lines.append(f"{metric.upper()} 各轮范围：{'；'.join(ranges)}。")
        lines.append("")
    lines += ["## 给定 SLO 下的候选容量档", "",
              "按场景、负载指纹及来源分别选择合格组中观测平均吞吐最高的一档；并列时按分组排序选取。"]
    if not summary["selected_candidates"]:
        lines.append("无合格候选。")
    for selected in summary["selected_candidates"]:
        lines.append(f"- {md_text(describe_group(selected))}：平均吞吐 {display(selected['mean_output_tokens_per_s'])} tokens/s。")
    lines += ["", "## 未完成的轮次", "", "| run_id | 分组 | 状态 |", "| --- | --- | --- |"]
    for run in summary["excluded_runs"]:
        lines.append(f"| {md_text(run['run_id'])} | {md_text(describe_group(run))} | {run['status']} |")
    if not summary["excluded_runs"]:
        lines.append("| — | 无 | — |")
    return "\n".join(lines) + "\n"


def render_svg(runs, metric):
    """Draw individual repetition series on a true numeric concurrency axis."""
    fields = ("output_tokens_per_s",) if metric == "throughput" else (f"{metric}_p50_ms", f"{metric}_p99_ms")
    series = {}
    for run in runs:
        for field in fields:
            key = tuple(run[k] for k in GROUP_FIELDS[:5]) + (run["repetition"], field)
            value = run.get(field) if run["status"] == "completed" else None
            series.setdefault(key, []).append((run["concurrency"], value))
    # Missing observations remain inside a series to break its line. A C value
    # that was never recorded for that series does not invent a missing sample.
    series = sorted((key, points) for key, points in series.items()
                    if any(value is not None for _, value in points))
    labels = []
    for key, _ in series:
        labels.append(" / ".join(str(v) for v in key[:4]) +
                      f" / {'模拟数据' if key[4] == 'synthetic' else '实测'} / 重复 {key[5]} / {key[6]}")
    # A conservative width also fits identifiers containing wide CJK characters.
    wrapped_labels = [textwrap.wrap(label, 70) or [""] for label in labels]
    height = 495 + sum(22 * len(lines) + 7 for lines in wrapped_labels)
    width, left, right, top, bottom = 1200, 90, 1160, 65, 395
    all_points = [(x, y) for _, points in series for x, y in points if y is not None]
    xs = sorted({run["concurrency"] for run in runs})
    xmin, xmax = (min(xs), max(xs)) if xs else (0, 1)
    ymax = max((y for _, y in all_points), default=1) or 1
    def x_pos(x):
        return (left + right) / 2 if xmax == xmin else left + (x - xmin) / (xmax - xmin) * (right - left)
    def y_pos(y):
        return bottom - (y / ymax) * (bottom - top)
    title = {"throughput": "输出吞吐（tokens/s）", "ttft": "TTFT（ms）", "tpot": "TPOT（ms）"}[metric]
    escape = lambda value: html.escape(str(value), quote=True)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img">',
             f'<title>{escape(title)}：每条线代表独立重复轮次</title>',
             '<rect width="100%" height="100%" fill="white"/>',
             '<g font-family="Arial, Microsoft YaHei, sans-serif" font-size="13" fill="#182536">',
             f'<text x="90" y="28" font-size="20">{escape(title)} · 各重复轮次独立显示</text>',
             '<text x="90" y="48">模拟数据仅用于流程验证；不代表生产验收。p50/p99 不跨轮合并；失败、跳过或缺值处断线。</text>']
    for i in range(6):
        y, value = bottom - (bottom - top) * i / 5, ymax * (i / 5)
        parts += [f'<line x1="{left}" y1="{y:.2f}" x2="{right}" y2="{y:.2f}" stroke="#dde3eb"/>',
                  f'<text x="80" y="{y + 4:.2f}" text-anchor="end">{display(value)}</text>']
    parts.append(f'<path d="M {left} {top} V {bottom} H {right}" fill="none" stroke="#62748a"/>')
    for x in xs:
        parts.append(f'<text x="{x_pos(x):.2f}" y="420" text-anchor="middle">{x}</text>')
    parts.append('<text x="625" y="449" text-anchor="middle">并发数 C（数值坐标）</text>')
    # Give every configuration/scenario/load/source/kind/repetition a unique
    # hue. Its p50/p99 share that hue, distinguished by dashed/solid strokes.
    base_keys = sorted({key[:-1] for key, _ in series})
    colors = {key: f"hsl({(210 + index * 360 / len(base_keys)) % 360:.12g},67%,38%)"
              for index, key in enumerate(base_keys)}
    legend_y = 482
    for index, ((key, points), label_lines) in enumerate(zip(series, wrapped_labels)):
        color = colors[key[:-1]]
        dash = ' stroke-dasharray="7 4"' if key[-1].endswith("p50_ms") else ""
        segments, current = [], []
        for x, y in sorted(points):
            if y is None:
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append((x, y))
        if current:
            segments.append(current)
        for segment_index, segment in enumerate(segments):
            coords = " ".join(f"{x_pos(x):.2f},{y_pos(y):.2f}" for x, y in segment)
            parts.append(f'<polyline data-series="{escape(labels[index])}" data-segment="{segment_index}" points="{coords}" fill="none" stroke="{color}" stroke-width="2"{dash}/>')
        for x, y in ((x, y) for x, y in points if y is not None):
            parts.append(f'<circle cx="{x_pos(x):.2f}" cy="{y_pos(y):.2f}" r="3.5" fill="{color}"><title>C={x}; {escape(key[-1])}={display(y)}</title></circle>')
        parts.append(f'<line x1="90" y1="{legend_y - 4}" x2="125" y2="{legend_y - 4}" stroke="{color}" stroke-width="3"{dash}/>')
        for label in label_lines:
            parts.append(f'<text x="136" y="{legend_y}">{escape(label)}</text>')
            legend_y += 22
        legend_y += 7
    if not series:
        parts.append('<text x="625" y="225" text-anchor="middle">无可绘制的完成轮次数据</text>')
    parts += ["</g>", "</svg>"]
    return "\n".join(parts) + "\n"


def write_outputs(output_dir, documents, overwrite=False):
    directory = Path(output_dir)
    if directory.exists():
        if not directory.is_dir():
            raise ValidationError("output directory is an existing file")
        if not overwrite and any(directory.iterdir()):
            raise ValidationError("output directory is nonempty; choose another directory or use --overwrite")
    for name in OUTPUT_FILES:
        target = directory / name
        if target.exists() and (not target.is_file() or target.is_symlink()):
            raise ValidationError(f"refusing to replace non-regular output: {target}")
    directory.mkdir(parents=True, exist_ok=True)
    for name in OUTPUT_FILES:
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=directory,
                                             prefix=".analysis-", suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(documents[name])
            os.replace(temporary, directory / name)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线分析 vLLM 性能记录；不启动压测、部署或网络请求。")
    parser.add_argument("input", type=Path, help="schema_version=1 的 JSON 文件")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--max-ttft-p99-ms", type=float)
    parser.add_argument("--max-tpot-p99-ms", type=float)
    parser.add_argument("--max-failure-rate", type=float, help="0 至 1；逐轮检查")
    parser.add_argument("--min-repeats", type=int, default=1)
    parser.add_argument("--overwrite", action="store_true", help="只替换五个指定输出文件，保留其他文件")
    args = parser.parse_args(argv)
    try:
        runs = load_runs(args.input)
        slo = {name: getattr(args, name) for name in ("max_ttft_p99_ms", "max_tpot_p99_ms", "max_failure_rate")}
        summary = analyze_results(runs, slo, args.min_repeats)
        documents = {"summary.json": json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
                     "summary.md": render_markdown(summary)}
        for metric in ("throughput", "ttft", "tpot"):
            documents[f"{metric}.svg"] = render_svg(runs, metric)
        write_outputs(args.output_dir, documents, args.overwrite)
    except (ValidationError, OSError, ValueError, OverflowError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"Wrote {', '.join(OUTPUT_FILES)} to {args.output_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
