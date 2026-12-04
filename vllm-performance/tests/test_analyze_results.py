"""Behavior tests for the offline result helper; no benchmark or network calls."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "analyze_results.py"
SPEC = importlib.util.spec_from_file_location("analyze_results", SCRIPT)
analysis = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(analysis)
SLO = {"max_ttft_p99_ms": 200, "max_tpot_p99_ms": 30, "max_failure_rate": 0.05}
SVG_NS = {"s": "http://www.w3.org/2000/svg"}


def run_record(run_id="r1", **changes):
    record = {
        "run_id": run_id, "configuration_id": "baseline", "scenario_id": "short-chat",
        "workload_fingerprint": "sha256:abc", "source": "vllm-bench-serve",
        "measurement_kind": "measured", "concurrency": 1, "repetition": 1,
        "status": "completed", "duration_s": 60, "requested": 100, "succeeded": 98,
        "failed": 2, "output_tokens_per_s": 500,
        "ttft_p50_ms": 80, "ttft_p99_ms": 150, "tpot_p50_ms": 10, "tpot_p99_ms": 20,
    }
    record.update(changes)
    return record


def repetitions(prefix="r", **changes):
    return [run_record(f"{prefix}{i}", repetition=i, **changes) for i in (1, 2, 3)]


def analyze(runs, slo=SLO, min_repeats=3):
    return analysis.analyze_results(analysis.validate_data({"schema_version": 1, "runs": runs}), slo, min_repeats)


class SummaryTests(unittest.TestCase):
    def test_default_single_run_is_exploratory_without_repeat_variance(self):
        summary = analysis.analyze_results([run_record()], SLO)
        self.assertEqual(summary["min_repeats"], 1)
        group = summary["groups"][0]
        self.assertTrue(group["eligible"])
        self.assertEqual(group.get("evidence_status"), "single_run_exploratory")
        self.assertEqual(group.get("repeat_variance_status"), "no_repeat_variance")
        self.assertEqual(summary["selected_candidates"][0].get("evidence_status"), "single_run_exploratory")
        self.assertEqual(summary["selected_candidates"][0].get("repeat_variance_status"), "no_repeat_variance")

    def test_explicit_minimum_repeats_is_preserved(self):
        summary = analysis.analyze_results([run_record()], SLO, min_repeats=3)
        self.assertEqual(summary["selected_candidates"], [])
        self.assertIn("insufficient_completed_repeats", summary["groups"][0]["eligibility_reasons"])

    def test_selects_highest_mean_only_after_each_repetition_passes(self):
        runs = repetitions("low", concurrency=1, output_tokens_per_s=400)
        runs += repetitions("high", concurrency=8, output_tokens_per_s=800)
        runs += repetitions("unstable", concurrency=16, output_tokens_per_s=1000)
        runs[-1]["ttft_p99_ms"] = 201
        summary = analyze(runs)
        self.assertEqual(summary["selected_candidates"][0]["concurrency"], 8)
        self.assertEqual([g["eligible"] for g in summary["groups"]], [True, True, False])

    def test_failure_rate_is_pooled_but_slo_is_per_run(self):
        runs = repetitions()
        runs[0].update(requested=1000, succeeded=1000, failed=0)
        runs[1].update(requested=10, succeeded=9, failed=1)
        runs[2].update(requested=100, succeeded=100, failed=0)
        group = analyze(runs)["groups"][0]
        self.assertAlmostEqual(group["requests"]["pooled_failure_rate"], 1 / 1110)
        self.assertFalse(group["eligible"], "A low pooled rate must not hide a failing repetition")

    def test_failed_and_skipped_runs_are_excluded_and_block_candidate(self):
        for status in ("failed", "skipped"):
            with self.subTest(status=status):
                incomplete = {key: value for key, value in run_record("bad", repetition=4, status=status).items()
                              if key in ("run_id", "configuration_id", "scenario_id", "workload_fingerprint", "source",
                                         "measurement_kind", "concurrency", "repetition", "status")}
                summary = analyze(repetitions() + [incomplete])
                group = summary["groups"][0]
                self.assertEqual(group["output_tokens_per_s"]["mean"], 500)
                self.assertEqual(group["requests"]["requested"], 300)
                self.assertFalse(group["eligible"])
                self.assertEqual(summary["excluded_runs"], [incomplete])

    def test_missing_partial_slo_and_insufficient_repeats_are_observations(self):
        for slo, runs in ((None, repetitions()), ({"max_ttft_p99_ms": 200}, repetitions()), (SLO, repetitions()[:2])):
            with self.subTest(slo=slo, repeats=len(runs)):
                summary = analyze(runs, slo)
                self.assertEqual(summary["selected_candidates"], [])
                self.assertFalse(summary["groups"][0]["eligible"])

    def test_synthetic_never_eligible(self):
        summary = analyze(repetitions(measurement_kind="synthetic"))
        self.assertEqual(summary["selected_candidates"], [])
        self.assertIn("模拟数据", analysis.render_markdown(summary))
        self.assertIn("synthetic_data", summary["groups"][0]["eligibility_reasons"])

    def test_no_merging_of_scenarios_loads_sources_or_configurations(self):
        runs = repetitions("a")
        runs += repetitions("b", workload_fingerprint="sha256:other", output_tokens_per_s=900)
        runs += repetitions("c", scenario_id="long-output", output_tokens_per_s=1200)
        runs += repetitions("d", source="guidellm", output_tokens_per_s=700)
        runs += repetitions("e", configuration_id="optimized", output_tokens_per_s=600)
        summary = analyze(runs)
        self.assertEqual(len(summary["groups"]), 5)
        self.assertEqual(len(summary["selected_candidates"]), 4)
        baseline_selection = next(c for c in summary["selected_candidates"]
                                  if c["scenario_id"] == "short-chat" and c["workload_fingerprint"] == "sha256:abc"
                                  and c["source"] == "vllm-bench-serve")
        self.assertEqual(baseline_selection["configuration_id"], "optimized")

    def test_percentiles_remain_per_run_and_range_is_not_a_pooled_percentile(self):
        runs = repetitions()
        for run, throughput, p99 in zip(runs, (100, 400, 1000), (100, 150, 190)):
            run.update(output_tokens_per_s=throughput, ttft_p99_ms=p99)
        group = analyze(runs)["groups"][0]
        self.assertEqual(group["output_tokens_per_s"], {"mean": 500, "median": 400, "min": 100, "max": 1000})
        self.assertEqual([r["p99_ms"] for r in group["ttft"]["per_run"]], [100, 150, 190])
        self.assertEqual(group["ttft"]["p99_range_ms"], {"min": 100, "max": 190})
        self.assertNotIn("mean", group["ttft"])
        self.assertNotIn("p99", group["ttft"])

    def test_zero_success_allows_null_latency_but_is_not_candidate(self):
        runs = repetitions(succeeded=0, failed=100, output_tokens_per_s=0,
                            ttft_p50_ms=None, ttft_p99_ms=None, tpot_p50_ms=None, tpot_p99_ms=None)
        summary = analyze(runs, dict(SLO, max_failure_rate=1))
        group = summary["groups"][0]
        self.assertEqual(group["requests"]["pooled_failure_rate"], 1)
        self.assertIsNone(group["ttft"]["p99_range_ms"])
        self.assertFalse(group["eligible"])
        self.assertEqual(len(ET.fromstring(analysis.render_svg(runs, "ttft")).findall(".//s:polyline", SVG_NS)), 0)

    def test_empty_input_has_no_candidates_and_valid_empty_chart(self):
        summary = analyze([])
        self.assertEqual(summary["groups"], [])
        self.assertEqual(summary["selected_candidates"], [])
        ET.fromstring(analysis.render_svg([], "throughput"))

    def test_large_finite_throughput_remains_finite_in_summary_and_svg(self):
        runs = repetitions(output_tokens_per_s=1e308)[:2]
        summary = analyze(runs)
        self.assertEqual(summary["groups"][0]["output_tokens_per_s"]["median"], 1e308)
        json.dumps(summary, allow_nan=False)
        svg = analysis.render_svg(runs, "throughput")
        self.assertNotIn("inf", svg)
        self.assertNotIn("nan", svg)
        ET.fromstring(svg)


class ValidationTests(unittest.TestCase):
    def test_invalid_numbers_counts_and_quantile_order(self):
        changes = [
            {"requested": True}, {"concurrency": True}, {"repetition": 1.0},
            {"concurrency": 0}, {"duration_s": 0}, {"output_tokens_per_s": -1},
            {"ttft_p99_ms": 79}, {"tpot_p99_ms": 9}, {"succeeded": 99},
            {"failed": -1}, {"ttft_p50_ms": None}, {"output_tokens_per_s": float("nan")},
            {"ttft_p99_ms": float("inf")}, {"actual_input_tokens_mean": -1},
            {"actual_output_tokens_mean": True}, {"itl_p99_ms": float("-inf")},
            {"e2e_p99_ms": "100"}, {"source": "unknown"}, {"measurement_kind": "assumed"},
        ]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(analysis.ValidationError):
                analyze([run_record(**change)])

    def test_optional_metrics_accept_null_and_finite_zero(self):
        analysis.validate_data({"schema_version": 1, "runs": [run_record(
            actual_input_tokens_mean=None, actual_output_tokens_mean=0, itl_p99_ms=None, e2e_p99_ms=0)]})

    def test_missing_required_fields_and_boolean_schema_version(self):
        for key in ("run_id", "configuration_id", "source", "ttft_p50_ms", "requested"):
            record = run_record()
            del record[key]
            with self.subTest(key=key), self.assertRaises(analysis.ValidationError):
                analyze([record])
        with self.assertRaises(analysis.ValidationError):
            analysis.validate_data({"schema_version": True, "runs": []})

    def test_duplicate_run_id_and_observation_rejected(self):
        for second in (run_record(concurrency=2), run_record("different-id"),
                       run_record("synthetic-copy", measurement_kind="synthetic")):
            with self.subTest(second=second), self.assertRaises(analysis.ValidationError):
                analyze([run_record(), second])

    def test_threshold_contract(self):
        for slo, repeats in ((dict(SLO, max_failure_rate=1.1), 3), (dict(SLO, max_ttft_p99_ms=float("nan")), 3),
                             (dict(SLO, max_tpot_p99_ms=-1), 3), (SLO, 0), (SLO, True)):
            with self.subTest(slo=slo, repeats=repeats), self.assertRaises(analysis.ValidationError):
                analyze(repetitions(), slo, repeats)


class ChartTests(unittest.TestCase):
    def test_failed_skipped_and_null_samples_break_lines_and_keep_all_c_ticks(self):
        for status in ("failed", "skipped", "completed"):
            with self.subTest(status=status):
                missing = run_record("middle", concurrency=2, status=status,
                                     succeeded=0, failed=100, ttft_p50_ms=None, ttft_p99_ms=None,
                                     tpot_p50_ms=None, tpot_p99_ms=None)
                runs = [run_record("low", concurrency=1), missing, run_record("high", concurrency=4)]
                analysis.validate_data({"schema_version": 1, "runs": runs})
                for metric in ("ttft", "tpot"):
                    chart = ET.fromstring(analysis.render_svg(runs, metric))
                    curves = chart.findall(".//s:polyline", SVG_NS)
                    self.assertEqual(len(curves), 4)
                    self.assertTrue(all(len(curve.attrib["points"].split()) == 1 for curve in curves))
                    tick_labels = [node.text for node in chart.findall(".//s:text", SVG_NS)
                                   if node.attrib.get("y") == "420"]
                    self.assertEqual(tick_labels, ["1", "2", "4"])
                if status != "completed":
                    chart = ET.fromstring(analysis.render_svg(runs, "throughput"))
                    curves = chart.findall(".//s:polyline", SVG_NS)
                    self.assertEqual(len(curves), 2)
                    self.assertTrue(all(len(curve.attrib["points"].split()) == 1 for curve in curves))

    def test_unmeasured_middle_c_does_not_break_another_series(self):
        runs = [run_record("low", concurrency=1), run_record("high", concurrency=4),
                run_record("other", concurrency=2, configuration_id="different", status="failed")]
        chart = ET.fromstring(analysis.render_svg(runs, "throughput"))
        curves = chart.findall(".//s:polyline", SVG_NS)
        self.assertEqual(len(curves), 1)
        self.assertEqual(len(curves[0].attrib["points"].split()), 2)
        self.assertEqual([node.text for node in chart.findall(".//s:text", SVG_NS)
                          if node.attrib.get("y") == "420"], ["1", "2", "4"])

    def test_failure_only_chart_keeps_recorded_c_axis(self):
        runs = [run_record("oom", concurrency=8, status="failed")]
        chart = ET.fromstring(analysis.render_svg(runs, "throughput"))
        self.assertEqual(chart.findall(".//s:polyline", SVG_NS), [])
        self.assertEqual([node.text for node in chart.findall(".//s:text", SVG_NS)
                          if node.attrib.get("y") == "420"], ["8"])

    def test_twelve_series_have_unique_styles_and_keep_percentile_dash_semantics(self):
        runs = repetitions("a", configuration_id="a") + repetitions("b", configuration_id="b")
        for metric in ("ttft", "tpot"):
            svg = analysis.render_svg(runs, metric)
            self.assertEqual(svg, analysis.render_svg(list(reversed(runs)), metric))
            chart = ET.fromstring(svg)
            curves = chart.findall(".//s:polyline", SVG_NS)
            self.assertEqual(len(curves), 12)
            styles = [(curve.attrib["stroke"], curve.attrib.get("stroke-dasharray", "solid")) for curve in curves]
            self.assertEqual(len(set(styles)), 12)
            for curve in curves:
                if "p50_ms" in curve.attrib["data-series"]:
                    self.assertEqual(curve.attrib["stroke-dasharray"], "7 4")
                else:
                    self.assertNotIn("stroke-dasharray", curve.attrib)

    def test_numeric_x_axis_and_independent_repetition_percentile_series(self):
        runs = []
        for concurrency in (1, 2, 8):
            runs += repetitions(f"c{concurrency}-", concurrency=concurrency,
                                configuration_id='model<&"A', output_tokens_per_s=concurrency * 100)
        root = ET.fromstring(analysis.render_svg(runs, "throughput"))
        curves = root.findall(".//s:polyline", SVG_NS)
        self.assertEqual(len(curves), 3)
        points = [[float(n) for n in point.split(",")] for point in curves[0].attrib["points"].split()]
        self.assertAlmostEqual((points[1][0] - points[0][0]) / (points[2][0] - points[0][0]), 1 / 7, places=4)
        for metric in ("ttft", "tpot"):
            svg = analysis.render_svg(runs, metric)
            chart = ET.fromstring(svg)
            self.assertEqual(len(chart.findall(".//s:polyline", SVG_NS)), 6)
            self.assertIn('model&lt;&amp;&quot;A', svg)
            self.assertIn('model<&"A', " ".join(chart.itertext()))
        self.assertEqual(len({curve.attrib["data-series"] for curve in curves}), 3)

    def test_all_configuration_and_scenario_series_are_retained(self):
        runs = [run_record("a"), run_record("b", configuration_id="other"),
                run_record("c", scenario_id="other"), run_record("d", workload_fingerprint="other"),
                run_record("e", source="platform-ui")]
        chart = ET.fromstring(analysis.render_svg(runs, "throughput"))
        self.assertEqual(len(chart.findall(".//s:polyline", SVG_NS)), 5)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.input = self.root / "input.json"
        self.output = self.root / "out"

    def invoke(self, runs=None, extra=(), raw=None):
        self.input.write_text(raw if raw is not None else json.dumps({"schema_version": 1, "runs": runs or repetitions()}), encoding="utf-8")
        return subprocess.run([sys.executable, str(SCRIPT), str(self.input), "--output-dir", str(self.output), *extra],
                              capture_output=True, text=True, encoding="utf-8", check=False)

    def test_cli_defaults_to_single_exploratory_run(self):
        result = self.invoke(runs=[run_record()], extra=("--max-ttft-p99-ms", "200", "--max-tpot-p99-ms", "30", "--max-failure-rate", "0.05"))
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads((self.output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(report["min_repeats"], 1)
        self.assertEqual(report["selected_candidates"][0].get("evidence_status"), "single_run_exploratory")
        self.assertIn("no_repeat_variance", (self.output / "summary.md").read_text(encoding="utf-8"))

    def test_cli_writes_five_outputs_and_full_slo_selects_candidate(self):
        result = self.invoke(extra=("--max-ttft-p99-ms", "200", "--max-tpot-p99-ms", "30", "--max-failure-rate", "0.05"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.name for p in self.output.iterdir()}, set(analysis.OUTPUT_FILES))
        report = json.loads((self.output / "summary.json").read_text(encoding="utf-8"))
        self.assertEqual(len(report["selected_candidates"]), 1)
        for path in self.output.glob("*.svg"):
            ET.parse(path)

    def test_cli_without_slo_and_partial_slo_remain_observations(self):
        for extra in ((), ("--max-ttft-p99-ms", "200", "--overwrite")):
            result = self.invoke(extra=extra)
            self.assertEqual(result.returncode, 0, result.stderr)
            report = json.loads((self.output / "summary.json").read_text(encoding="utf-8"))
            self.assertFalse(report["slo_complete"])
            self.assertEqual(report["selected_candidates"], [])

    def test_parse_and_validation_failures_create_no_output_directory(self):
        invalid_runs = repetitions()
        invalid_runs[-1]["requested"] = 5
        invalid_json = ["not JSON", '{"schema_version":1,"runs":[],"extra":NaN}',
                        '{"schema_version":1,"runs":[],"extra":Infinity}',
                        '{"schema_version":1,"runs":[],"extra":1e999}',
                        json.dumps({"schema_version": 1, "runs": invalid_runs})]
        for raw in invalid_json:
            with self.subTest(raw=raw):
                result = self.invoke(raw=raw)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("error:", result.stderr)
                self.assertFalse(self.output.exists())

    def test_duplicate_json_keys_are_rejected_at_top_level_and_in_records(self):
        record = json.dumps(run_record())
        duplicate_requested = record[:-1] + ', "requested": 100}'
        raw_cases = [
            '{"schema_version":1,"schema_version":1,"runs":[]}',
            '{"schema_version":1,"runs":[' + duplicate_requested + ']}',
            '{"schema_version":1,"runs":[],"metadata":{"tag":"a","tag":"b"}}',
        ]
        for raw in raw_cases:
            with self.subTest(raw=raw):
                result = self.invoke(raw=raw)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("duplicate JSON key", result.stderr)
                self.assertFalse(self.output.exists())

    def test_nonempty_directory_requires_explicit_overwrite_and_preserves_other_files(self):
        self.output.mkdir()
        sentinel = self.output / "unrelated.txt"
        sentinel.write_text("keep me", encoding="utf-8")
        old_summary = self.output / "summary.json"
        old_summary.write_text("old report", encoding="utf-8")
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(old_summary.read_text(encoding="utf-8"), "old report")
        self.assertEqual(len(list(self.output.iterdir())), 2)
        result = self.invoke(extra=("--overwrite",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(len(list(self.output.iterdir())), 6)
        before = {p.name: p.read_bytes() for p in self.output.iterdir()}
        result = self.invoke(raw="{bad}", extra=("--overwrite",))
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual({p.name: p.read_bytes() for p in self.output.iterdir()}, before)

    def test_invalid_threshold_does_not_write(self):
        for option in ("nan", "inf", "-1"):
            with self.subTest(option=option):
                result = self.invoke(extra=("--max-ttft-p99-ms", option))
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
