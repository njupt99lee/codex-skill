"""Meaningful offline contract checks for the platform-UI plan generator."""

import contextlib
import copy
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "make_plan.py"
SPEC = importlib.util.spec_from_file_location("make_plan", SCRIPT)
make_plan = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(make_plan)


def profile():
    return {
        "schema_version": 1,
        "execution_mode": "platform-ui",
        "model_label": "待选择",
        "hardware_label": "待选择",
        "target": {"platform_url": None, "node_ids": [], "device_ids": []},
        "baseline_parameters": {
            "max_num_seqs": 4, "max_num_batched_tokens": 128,
            "max_model_len": 2048, "tensor_parallel_size": 2,
            "dtype": "bfloat16", "enable_chunked_prefill": True,
        },
        "parameter_candidates": {"max_num_seqs": [4, 8], "max_num_batched_tokens": [128, 256]},
        "scenarios": [{"id": "short-cold", "input_tokens": 500, "output_tokens": 100,
                       "cache_state": "cold", "dataset_id": "dataset-v1", "ignore_eos": True}],
        "concurrency": [1, 16],
        "tuning_probe_concurrency": [2],
        "slo": {"ttft_p99_ms": None, "tpot_p99_ms": None, "max_failure_rate": None},
        "metadata": {"weights_revision": "to-confirm", "tokenizer_revision": "to-confirm"},
    }


class PlanTests(unittest.TestCase):
    def test_omitted_repetitions_schedule_each_point_once(self):
        data = profile()
        for mode, expected_runs in (("capacity", 2), ("tune", 3)):
            with self.subTest(mode=mode):
                plan = make_plan.build_plan(data, mode)
                self.assertEqual(plan["summary"]["runs"], expected_runs)
                self.assertEqual({run["repetition"] for run in plan["runs"]}, {1})
                self.assertEqual(plan["effective_settings"]["repetitions"], 1)
                self.assertNotIn("repetitions", plan["profile"])

    def test_capacity_freezes_baseline_and_uses_capacity_concurrency(self):
        data = profile()
        data["repetitions"] = 3
        plan = make_plan.build_plan(data, "capacity", "grid")
        self.assertEqual(len(plan["configurations"]), 1)
        self.assertEqual(plan["configurations"][0]["parameters"], data["baseline_parameters"])
        self.assertTrue(plan["configurations"][0]["is_baseline"])
        self.assertIsNone(plan["strategy"])
        self.assertEqual({r["concurrency"] for r in plan["runs"]}, {1, 16})
        self.assertEqual(plan["summary"]["runs"], 6)
        self.assertEqual(plan["summary"]["total_required_requests"], 630)
        self.assertEqual(plan["summary"]["total_warmup_requests"], 60)
        self.assertEqual(plan["summary"]["total_requests"], 690)

    def test_one_factor_never_changes_both_parameters(self):
        data = profile()
        data["repetitions"] = 3
        plan = make_plan.build_plan(data, "tune")
        self.assertEqual(len(plan["configurations"]), 3)
        for config in plan["configurations"]:
            changed = [k for k in make_plan.TUNABLE_PARAMETERS
                       if config["parameters"][k] != data["baseline_parameters"][k]]
            self.assertLessEqual(len(changed), 1)
            self.assertEqual(config["parameters"]["tensor_parallel_size"], 2)
            self.assertEqual(config["parameters"]["dtype"], "bfloat16")
        self.assertEqual({r["concurrency"] for r in plan["runs"]}, {2})
        self.assertEqual(len(plan["runs"]), 9)

    def test_grid_cartesian_product_plus_missing_baseline(self):
        data = profile()
        data["repetitions"] = 3
        data["parameter_candidates"] = {"max_num_seqs": [8, 16], "max_num_batched_tokens": [256, 512]}
        plan = make_plan.build_plan(data, "tune", "grid")
        pairs = {(c["parameters"]["max_num_seqs"], c["parameters"]["max_num_batched_tokens"])
                 for c in plan["configurations"]}
        self.assertEqual(pairs, {(4, 128), (8, 256), (8, 512), (16, 256), (16, 512)})
        self.assertEqual(len(plan["runs"]), 15)

    def test_duplicate_candidates_and_concurrency_are_deduplicated(self):
        data = profile()
        data["repetitions"] = 3
        data["parameter_candidates"]["max_num_seqs"] = [4, 4, 8, 8]
        data["concurrency"] = [1, 1, 16, 16]
        data["tuning_probe_concurrency"] = [2, 2]
        plan = make_plan.build_plan(data, "tune", "grid")
        self.assertEqual(len(plan["configurations"]), 4)
        self.assertEqual(len(plan["runs"]), 12)
        self.assertEqual(plan["profile"]["concurrency"], [1, 1, 16, 16])

    def test_duplicate_scenario_ids_are_rejected(self):
        data = profile()
        data["scenarios"].append(copy.deepcopy(data["scenarios"][0]))
        with self.assertRaisesRegex(make_plan.ValidationError, "duplicate scenario"):
            make_plan.build_plan(data)

    def test_capacity_and_tuning_runs_increase_concurrency_after_deduplication(self):
        data = profile()
        data["repetitions"] = 3
        data["concurrency"] = [32, 1, 8, 32, 1]
        data["tuning_probe_concurrency"] = [32, 1, 8, 8, 32]
        data["scenarios"].append({**data["scenarios"][0], "id": "second"})
        original = copy.deepcopy(data)
        for mode in ("capacity", "tune"):
            with self.subTest(mode=mode):
                plan = make_plan.build_plan(data, mode)
                self.assertEqual(plan["effective_settings"]["concurrency"], [1, 8, 32])
                self.assertEqual(plan["effective_settings"]["tuning_probe_concurrency"], [1, 8, 32])
                for config in plan["configurations"]:
                    for scenario in data["scenarios"]:
                        runs = [run for run in plan["runs"]
                                if run["configuration_id"] == config["configuration_id"]
                                and run["scenario_id"] == scenario["id"]]
                        self.assertEqual([run["concurrency"] for run in runs],
                                         [1, 1, 1, 8, 8, 8, 32, 32, 32])
                        self.assertEqual([run["repetition"] for run in runs],
                                         [1, 2, 3, 1, 2, 3, 1, 2, 3])
                self.assertEqual(plan["profile"], original)
        self.assertEqual(data, original)

    def test_configuration_and_run_budgets_cover_all_combinations(self):
        data = profile()
        data["max_configurations"] = 2
        with self.assertRaisesRegex(make_plan.ValidationError, "configuration budget"):
            make_plan.build_plan(data, "tune")
        # Capacity does not search candidates or consume their configuration budget.
        self.assertEqual(make_plan.build_plan(data, "capacity")["summary"]["configurations"], 1)
        data = profile()
        data["scenarios"].append({**data["scenarios"][0], "id": "second"})
        data["repetitions"] = 3
        data["tuning_probe_concurrency"] = [2, 4]
        data["max_runs"] = 35
        with self.assertRaisesRegex(make_plan.ValidationError, "36 > max_runs=35"):
            make_plan.build_plan(data, "tune")

    def test_request_budget_includes_warmup_and_is_checked_before_generation(self):
        data = profile()
        data["repetitions"] = 3
        data["max_total_requests"] = 689
        with self.assertRaisesRegex(make_plan.ValidationError, "including warmup"):
            make_plan.build_plan(data)
        data["max_total_requests"] = 690
        self.assertEqual(make_plan.build_plan(data)["summary"]["total_requests"], 690)

    def test_over_context_rejected_for_both_modes(self):
        data = profile()
        data["repetitions"] = 3
        data["scenarios"][0]["output_tokens"] = 1549
        for mode in ("capacity", "tune"):
            with self.subTest(mode=mode), self.assertRaisesRegex(make_plan.ValidationError, "max_model_len"):
                make_plan.build_plan(data, mode)
        data["scenarios"][0]["output_tokens"] = 1548
        self.assertEqual(len(make_plan.build_plan(data)["runs"]), 6)

    def test_client_concurrency_may_exceed_server_sequence_limit(self):
        plan = make_plan.build_plan(profile())
        queued = [r for r in plan["runs"] if r["concurrency"] == 16]
        self.assertTrue(queued)
        self.assertTrue(all(r["parameters"]["max_num_seqs"] == 4 for r in queued))

    def test_batch_token_budget_may_be_shorter_than_input(self):
        plan = make_plan.build_plan(profile(), "tune", "grid")
        self.assertTrue(all(r["parameters"]["max_num_batched_tokens"] < r["scenario"]["input_tokens"]
                            for r in plan["runs"]))

    def test_unknown_candidate_parameter_is_rejected(self):
        data = profile()
        data["parameter_candidates"]["tensor_parallel_size"] = [1, 2]
        with self.assertRaisesRegex(make_plan.ValidationError, "unsupported parameters"):
            make_plan.build_plan(data)

    def test_strict_integers_booleans_and_numeric_domains(self):
        cases = [("repetitions", True), ("minimum_requests", 1.5), ("max_runs", 0),
                 ("warmup_requests", -1), ("max_total_requests", False)]
        for key, value in cases:
            with self.subTest(key=key, value=value):
                data = profile()
                data[key] = value
                with self.assertRaises(make_plan.ValidationError):
                    make_plan.build_plan(data)
        for value in (True, 0, 2.0, -1):
            data = profile()
            data["concurrency"] = [value]
            with self.subTest(concurrency=value), self.assertRaises(make_plan.ValidationError):
                make_plan.build_plan(data)
        for value in (1, "true", None):
            data = profile()
            data["scenarios"][0]["ignore_eos"] = value
            with self.subTest(ignore_eos=value), self.assertRaises(make_plan.ValidationError):
                make_plan.build_plan(data)

    def test_nonfinite_values_anywhere_and_failure_rate_range_rejected(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            data = profile()
            data["metadata"]["nested"] = {"value": value}
            with self.subTest(value=value), self.assertRaisesRegex(make_plan.ValidationError, "finite"):
                make_plan.build_plan(data)
        for value in (-0.1, 1.01, True):
            data = profile()
            data["slo"]["max_failure_rate"] = value
            with self.subTest(value=value), self.assertRaises(make_plan.ValidationError):
                make_plan.build_plan(data)

    def test_fingerprint_shared_across_configurations_concurrency_and_repeats(self):
        data = profile()
        data["repetitions"] = 3
        data["tuning_probe_concurrency"] = [1, 16]
        plan = make_plan.build_plan(data, "tune", "grid")
        self.assertEqual(len({r["workload_fingerprint"] for r in plan["runs"]}), 1)
        self.assertEqual(len(plan["runs"][0]["workload_fingerprint"]), 64)
        data["repetitions"] = 1
        data["tuning_probe_concurrency"] = [3]
        data["baseline_parameters"]["max_num_seqs"] = 3
        changed = make_plan.build_plan(data, "tune")
        self.assertEqual(plan["runs"][0]["workload_fingerprint"], changed["runs"][0]["workload_fingerprint"])

    def test_fingerprint_changes_with_actual_workload_and_loading_context(self):
        original = make_plan.build_plan(profile())["runs"][0]["workload_fingerprint"]
        changes = [lambda p: p["scenarios"][0].update(cache_state="warm"),
                   lambda p: p["scenarios"][0].update(ignore_eos=False),
                   lambda p: p["scenarios"][0].update(input_tokens=501),
                   lambda p: p["scenarios"][0].update(output_tokens=101),
                   lambda p: p["metadata"].update(weights_revision="different"),
                   lambda p: p["baseline_parameters"].update(dtype="float16")]
        for change in changes:
            data = profile()
            change(data)
            self.assertNotEqual(original, make_plan.build_plan(data)["runs"][0]["workload_fingerprint"])

    def test_configuration_id_is_canonical_parameter_hash(self):
        data = profile()
        plan = make_plan.build_plan(data)
        canonical = json.dumps(data["baseline_parameters"], ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False)
        expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
        self.assertEqual(plan["configurations"][0]["configuration_id"], expected)

    def test_source_profile_untouched_and_plan_contains_no_measured_values(self):
        data = profile()
        before = copy.deepcopy(data)
        plan = make_plan.build_plan(data, "tune")
        self.assertEqual(data, before)
        self.assertEqual(plan["profile"], before)
        self.assertEqual(plan["status"], "planned")
        self.assertEqual(plan["target_verification"], "unverified")
        self.assertTrue(plan["ui_requirements"])
        for run in plan["runs"]:
            self.assertEqual(run["status"], "planned")
            self.assertFalse({"succeeded", "failed", "output_tokens_per_s", "ttft_p99_ms"} & run.keys())
        plan["profile"]["baseline_parameters"]["dtype"] = "changed"
        plan["runs"][0]["parameters"]["dtype"] = "changed"
        self.assertEqual(data, before)
        self.assertEqual(plan["runs"][1]["parameters"]["dtype"], "bfloat16")

    def test_cli_preserves_input_and_refuses_overwrite(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "profile.json"
            output = Path(directory) / "plan.json"
            data = profile()
            data["repetitions"] = 3
            source.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            original = source.read_bytes()
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = make_plan.main([str(source), "--mode", "capacity", "--output", str(output)])
            self.assertEqual(code, 0)
            self.assertIn("PLANNED ONLY", stdout.getvalue())
            self.assertIn("configurations=1 runs=6 requests=690", stdout.getvalue())
            self.assertEqual(source.read_bytes(), original)
            saved = output.read_bytes()
            for destination in (output, source):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(make_plan.main([str(source), "--mode", "tune", "--output", str(destination)]), 2)
            self.assertEqual(source.read_bytes(), original)
            self.assertEqual(output.read_bytes(), saved)

    def test_invalid_json_constants_duplicate_keys_and_exponents(self):
        for document in ('{"x":NaN}', '{"x":Infinity}', '{"x":1,"x":2}', '{"x":1e999}'):
            with self.subTest(document=document), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "profile.json"
                output = Path(directory) / "plan.json"
                source.write_text(document, encoding="utf-8")
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(make_plan.main([str(source), "--mode", "capacity", "--output", str(output)]), 2)
                self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
