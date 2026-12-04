"""Offline capacity refinement behavior; fixtures are synthetic observations."""

import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "refine_capacity.py"
sys.path.insert(0, str(SCRIPT.parent))


def config(**changes):
    value = {
        "schema_version": 1, "configuration_id": "frozen", "scenario_id": "long-long",
        "workload_fingerprint": "sha256:synthetic", "measurement_kind": "synthetic",
        "mode": "pareto", "lower_concurrency": 32, "upper_concurrency": 64,
        "max_new_points": 8, "constraints": {},
    }
    value.update(changes)
    return value


def point(concurrency, count=3, **changes):
    runs = []
    for repetition in range(1, count + 1):
        run = {
            "run_id": f"c{concurrency}-r{repetition}", "configuration_id": "frozen",
            "scenario_id": "long-long", "workload_fingerprint": "sha256:synthetic",
            "source": "platform-ui", "measurement_kind": "synthetic",
            "concurrency": concurrency, "repetition": repetition, "status": "completed",
            "duration_s": 60, "requested": 100, "succeeded": 100, "failed": 0,
            "output_tokens_per_s": 1000, "ttft_p50_ms": 10, "ttft_p99_ms": 100,
            "tpot_p50_ms": 2, "tpot_p99_ms": 20,
        }
        run.update(changes)
        runs.append(run)
    return runs


def results(runs):
    return {"schema_version": 1, "runs": runs}


class RefinementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if SCRIPT.exists():
            spec = importlib.util.spec_from_file_location("refine_capacity", SCRIPT)
            cls.refine = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(cls.refine)

    def setUp(self):
        self.assertTrue(SCRIPT.exists(), "capacity refinement helper is not implemented")

    def suggest(self, runs, **changes):
        return self.refine.suggest_next(config(**changes), results(runs))

    def test_default_single_run_continues_new_points_without_claiming_repeat_variance(self):
        self.assertEqual(self.suggest([])["next_test"]["repetitions"], [1])
        report = self.suggest(point(32, 1) + point(64, 1, output_tokens_per_s=1200), mode="throughput")
        self.assertEqual(report["next_test"]["concurrency"], 48)
        self.assertEqual(report["next_test"]["repetitions"], [1])
        self.assertEqual(report["config"]["min_repeats"], 1)
        self.assertFalse(report.get("needs_user_retest_decision"))
        for observation in report["points"] + report["frontier"] + [report["best_observed"]]:
            self.assertEqual(observation.get("evidence_status"), "single_run_exploratory")
            self.assertEqual(observation.get("repeat_variance_status"), "no_repeat_variance")

    def test_single_run_overlap_requests_user_decision_but_only_schedules_new_point(self):
        report = self.suggest(point(32, 1) + point(64, 1), mode="throughput")
        self.assertTrue(report.get("needs_user_retest_decision"))
        self.assertIsNone(report["best_observed"])
        self.assertEqual(report["next_test"]["concurrency"], 48)
        self.assertEqual(report["next_test"]["repetitions"], [1])

    def test_review_requires_user_retest_decision_without_scheduling_repeats(self):
        report = self.suggest(point(32, 1) + point(64, 1, status="failed"))
        self.assertEqual(report["status"], "review")
        self.assertTrue(report.get("needs_user_retest_decision"))
        self.assertIsNone(report["next_test"])

    def test_first_midpoint_is_48_and_context_is_preserved(self):
        report = self.suggest(point(32) + point(64), min_repeats=3)
        self.assertEqual(report["status"], "suggest")
        self.assertEqual(report["next_test"]["concurrency"], 48)
        self.assertEqual(report["next_test"]["repetitions"], [1, 2, 3])
        self.assertEqual(report["next_test"]["source"], "platform-ui")
        self.assertEqual(report["next_test"]["measurement_kind"], "synthetic")
        self.assertIsNone(report["best_observed"])

    def test_missing_boundaries_and_repeats_precede_new_points(self):
        self.assertEqual(self.suggest([])["next_test"]["concurrency"], 32)
        report = self.suggest(point(32, 1) + point(64), min_repeats=3)
        self.assertEqual(report["next_test"]["concurrency"], 32)
        self.assertEqual(report["next_test"]["repetitions"], [2, 3])
        report = self.suggest(point(32) + point(48, 1) + point(64), max_new_points=1, min_repeats=3)
        self.assertEqual(report["next_test"]["concurrency"], 48)
        self.assertEqual(report["next_test"]["repetitions"], [2, 3])

    def test_repeat_suggestions_fill_unused_numbers(self):
        low = point(32)
        del low[1]
        self.assertEqual(self.suggest(low + point(64), min_repeats=3)["next_test"]["repetitions"], [2])

    def test_failed_skipped_and_incomplete_records_require_review_without_zero_fill(self):
        bad_records = [point(48, 1, status="failed")[0], point(48, 1, status="skipped")[0]]
        incomplete = point(48, 1)[0]
        del incomplete["output_tokens_per_s"]
        bad_records.append(incomplete)
        bad_records.append(point(48, 1, succeeded=0, failed=100,
                                 ttft_p50_ms=None, ttft_p99_ms=None,
                                 tpot_p50_ms=None, tpot_p99_ms=None)[0])
        for bad in bad_records:
            with self.subTest(record=bad):
                original = copy.deepcopy(bad)
                report = self.suggest(point(32) + [bad] + point(64))
                self.assertEqual(report["status"], "review")
                self.assertIsNone(report["next_test"])
                self.assertEqual(report["points"][1]["runs"], [original])
                self.assertIsNone(report["points"][1]["output_tokens_per_s"])
                self.assertEqual(bad, original)

    def test_slo_bisects_between_highest_pass_and_lowest_fail(self):
        runs = point(32) + point(64, ttft_p99_ms=250)
        options = {"mode": "slo_boundary", "constraints": {"max_ttft_p99_ms": 200}}
        report = self.suggest(runs, **options)
        self.assertEqual(report["next_test"]["concurrency"], 48)
        report = self.suggest(runs + point(48, ttft_p99_ms=180), **options)
        self.assertEqual(report["next_test"]["concurrency"], 56)
        self.assertEqual(report["uncertainty_interval"], {"lower_pass": 48, "upper_fail": 64})

    def test_slo_uses_worst_repetition_not_average_p99_or_pooled_failure_rate(self):
        runs = point(32) + point(64, ttft_p99_ms=120)
        runs[-1]["ttft_p99_ms"] = 250
        report = self.suggest(runs, mode="slo_boundary", constraints={"max_ttft_p99_ms": 200})
        self.assertEqual(report["points"][1]["constraint_status"], "review")
        self.assertEqual(report["status"], "review")
        self.assertEqual(report["points"][1]["ttft_p99_ms"],
                         {"per_run": [120, 120, 250], "min": 120, "max": 250, "worst": 250})
        runs = point(32) + point(64, requested=1000, succeeded=1000)
        runs[-1].update(requested=10, succeeded=9, failed=1)
        report = self.suggest(runs, mode="slo_boundary", constraints={"max_failure_rate": .05})
        self.assertEqual(report["points"][1]["constraint_status"], "review")
        self.assertEqual(report["status"], "review")

    def test_slo_monotonicity_contradiction_requires_review(self):
        report = self.suggest(point(32, ttft_p99_ms=250) + point(64),
                              mode="slo_boundary", constraints={"max_ttft_p99_ms": 200})
        self.assertEqual(report["status"], "review")
        self.assertEqual(report["reason"], "non_monotonic_constraints")
        self.assertTrue(report.get("needs_user_retest_decision"))
        self.assertIsNone(report["next_test"])

    def test_all_pass_or_all_fail_do_not_invent_capacity_limit(self):
        for latency, reason in ((100, "upper_bound_passes"), (250, "no_feasible_boundary")):
            report = self.suggest(point(32, ttft_p99_ms=latency) + point(64, ttft_p99_ms=latency),
                                  mode="slo_boundary", constraints={"max_ttft_p99_ms": 200})
            self.assertEqual(report["status"], "stop")
            self.assertEqual(report["reason"], reason)
            self.assertIsNone(report["next_test"])
            self.assertIsNone(report["uncertainty_interval"])

    def test_slo_resolution_reports_observed_bracket_and_unmeasured_range(self):
        report = self.suggest(point(32) + point(36, ttft_p99_ms=250),
                              upper_concurrency=36, resolution=4, mode="slo_boundary",
                              constraints={"max_ttft_p99_ms": 200})
        self.assertEqual(report["reason"], "resolution_reached")
        self.assertEqual(report["uncertainty_interval"], {"lower_pass": 32, "upper_fail": 36})
        self.assertEqual(report["untested_concurrency_ranges"], [{"lower": 33, "upper": 35}])

    def test_throughput_refinement_keeps_other_half_when_middle_is_worse(self):
        report = self.suggest(point(32, output_tokens_per_s=1200) +
                              point(48, output_tokens_per_s=400) + point(64, output_tokens_per_s=900),
                              mode="throughput")
        self.assertEqual(report["next_test"]["concurrency"], 40)
        self.assertEqual(report["best_observed"]["concurrency"], 32)
        self.assertFalse(report["ranking_uncertain"])
        self.assertEqual([p["concurrency"] for p in report["throughput_contenders"]], [32])
        self.assertEqual(report["verification_concurrency"], [])
        self.assertEqual([(r["lower"], r["upper"]) for r in report["remaining_intervals"]],
                         [(32, 48), (48, 64)])

    def test_overlapping_throughput_ranges_preserve_contenders_and_continue_refinement(self):
        runs = point(32) + point(64)
        for run, throughput in zip(runs, (990, 1000, 1010, 900, 1000, 1110)):
            run["output_tokens_per_s"] = throughput
        report = self.suggest(runs, mode="throughput")
        self.assertIsNone(report["best_observed"])
        self.assertTrue(report["ranking_uncertain"])
        self.assertEqual(report["mean_leader"]["concurrency"], 64)
        self.assertEqual([p["concurrency"] for p in report["throughput_contenders"]], [32, 64])
        self.assertEqual(report["verification_concurrency"], [32, 64])
        self.assertTrue(report.get("needs_user_retest_decision"))
        self.assertEqual(report["status"], "suggest")
        self.assertEqual(report["next_test"]["concurrency"], 48)

    def test_budget_stop_preserves_uncertainty_for_user_retest_decision(self):
        runs = point(32) + point(64)
        for run, throughput in zip(runs, (990, 1000, 1010, 900, 1000, 1110)):
            run["output_tokens_per_s"] = throughput
        runs += point(48, output_tokens_per_s=400)
        report = self.suggest(runs, mode="throughput", max_new_points=1)
        self.assertEqual(report["status"], "stop")
        self.assertEqual(report["reason"], "new_point_budget_exhausted")
        self.assertIsNone(report["best_observed"])
        self.assertTrue(report["ranking_uncertain"])
        self.assertEqual([p["concurrency"] for p in report["throughput_contenders"]], [32, 64])
        self.assertEqual(report["verification_concurrency"], [32, 48, 64])
        self.assertTrue(report.get("needs_user_retest_decision"))
        self.assertIsNone(report["next_test"])
        self.assertIn("independent", report["verification_note"])
        self.assertIn(report["verification_note"], report["message"])

    def test_equal_throughput_remains_tied_when_resolution_stops_search(self):
        report = self.suggest(point(32) + point(33), upper_concurrency=33, mode="throughput")
        self.assertEqual(report["reason"], "resolution_reached")
        self.assertTrue(report["ranking_uncertain"])
        self.assertIsNone(report["best_observed"])
        self.assertEqual([p["concurrency"] for p in report["throughput_contenders"]], [32, 33])
        self.assertEqual(report["verification_concurrency"], [32, 33])

    def test_overlapping_infeasible_point_does_not_enter_throughput_contenders(self):
        report = self.suggest(point(32) + point(64, ttft_p99_ms=300), mode="throughput",
                              constraints={"max_ttft_p99_ms": 200})
        self.assertEqual(report["best_observed"]["concurrency"], 32)
        self.assertFalse(report["ranking_uncertain"])
        self.assertEqual([p["concurrency"] for p in report["throughput_contenders"]], [32])

    def test_other_intervals_are_explored_after_good_neighbors_reach_resolution(self):
        runs = point(1, output_tokens_per_s=1200) + point(2, output_tokens_per_s=400) + point(8)
        report = self.suggest(runs, mode="throughput", lower_concurrency=1, upper_concurrency=8)
        self.assertEqual(report["next_test"]["concurrency"], 5)

    def test_pareto_frontier_retains_tradeoffs_and_removes_dominated_points(self):
        report = self.suggest(point(32, output_tokens_per_s=800, ttft_p99_ms=100) +
                              point(48, output_tokens_per_s=700, ttft_p99_ms=150) +
                              point(64, output_tokens_per_s=1000, ttft_p99_ms=200))
        self.assertEqual([p["concurrency"] for p in report["frontier"]], [32, 64])
        self.assertIsNone(report["best_observed"])

    def test_throughput_range_and_individual_repetitions_are_preserved(self):
        runs = point(32) + point(64)
        runs[-3]["output_tokens_per_s"] = 600
        runs[-2]["output_tokens_per_s"] = 900
        runs[-1]["output_tokens_per_s"] = 1500
        report = self.suggest(runs)
        self.assertEqual(report["points"][1]["output_tokens_per_s"],
                         {"per_run": [600, 900, 1500], "mean": 1000, "min": 600, "max": 1500})

    def test_budget_counts_distinct_interior_points_but_not_boundaries(self):
        report = self.suggest(point(32) + point(48) + point(64), max_new_points=1)
        self.assertEqual(report["status"], "stop")
        self.assertEqual(report["reason"], "new_point_budget_exhausted")
        self.assertEqual(report["new_points_used"], 1)
        self.assertEqual(report["tested_concurrency"], [32, 48, 64])
        self.assertEqual(report["untested_concurrency_ranges"],
                         [{"lower": 33, "upper": 47}, {"lower": 49, "upper": 63}])
        self.assertEqual(self.suggest(point(32) + point(64), max_new_points=1)["status"], "suggest")

    def test_adjacent_integer_boundaries_stop_without_duplicate_midpoint(self):
        report = self.suggest(point(32) + point(33), upper_concurrency=33)
        self.assertEqual(report["reason"], "resolution_reached")
        self.assertEqual(report["remaining_intervals"], [])

    def test_outside_range_same_context_is_explicitly_excluded(self):
        report = self.suggest(point(1, output_tokens_per_s=99999) + point(32) + point(64))
        self.assertEqual(report["ignored_concurrency"], [1])
        self.assertEqual(report["tested_concurrency"], [32, 64])

    def test_mixed_contexts_sources_or_measurement_kinds_are_rejected(self):
        for field, value in (("configuration_id", "other"), ("scenario_id", "other"),
                             ("workload_fingerprint", "other"), ("source", "guidellm"),
                             ("measurement_kind", "measured")):
            runs = point(32) + point(64, **{field: value})
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.suggest(runs)

    def test_invalid_numbers_bounds_and_missing_slo_are_rejected(self):
        for changes in ({"lower_concurrency": True}, {"upper_concurrency": 32},
                        {"resolution": 1.5}, {"min_repeats": 0}, {"max_new_points": 0},
                        {"constraints": {"max_ttft_p99_ms": float("nan")}},
                        {"constraints": {"max_failure_rate": 1.1}},
                        {"constraints": {"max_tpot_p999_ms": 100}},
                        {"mode": "slo_boundary"}, {"mode": "fastest"}, {"mode": []}, {"mode": {}}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.suggest(point(32) + point(64), **changes)

    def test_invalid_or_duplicate_results_fail_safely(self):
        bad_sets = [point(32) + point(32), point(True),
                    point(32, output_tokens_per_s=float("nan")), point(32, requested=1)]
        for runs in bad_sets:
            with self.subTest(runs=runs), self.assertRaises(ValueError):
                self.suggest(runs)


class CliTests(unittest.TestCase):
    def test_cli_writes_suggestion_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            search, observed, output = [root / name for name in ("search.json", "results.json", "next.json")]
            search.write_text(json.dumps(config()), encoding="utf-8")
            observed.write_text(json.dumps(results(point(32) + point(64))), encoding="utf-8")
            command = [sys.executable, str(SCRIPT), str(search), str(observed), "--output", str(output)]
            run = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertEqual(run.returncode, 0, run.stderr)
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["next_test"]["concurrency"], 48)
            self.assertEqual(report["next_test"]["repetitions"], [1])
            before = output.read_bytes()
            run = subprocess.run(command, capture_output=True, text=True, check=False)
            self.assertNotEqual(run.returncode, 0)
            self.assertEqual(output.read_bytes(), before)

    def test_invalid_json_creates_no_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            search, observed, output = [root / name for name in ("search.json", "results.json", "next.json")]
            observed.write_text(json.dumps(results(point(32) + point(64))), encoding="utf-8")
            for raw, diagnostic in (('{"schema_version":1,"schema_version":1}', 'duplicate JSON key'),
                                    ('{"value":NaN}', 'non-finite')):
                search.write_text(raw, encoding="utf-8")
                run = subprocess.run([sys.executable, str(SCRIPT), str(search), str(observed), "--output", str(output)],
                                     capture_output=True, text=True, check=False)
                self.assertNotEqual(run.returncode, 0)
                self.assertIn(diagnostic, run.stderr)
                self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
