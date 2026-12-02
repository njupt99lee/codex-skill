"""Offline behavioral tests. Synthetic observations never contact a platform."""

import contextlib
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import json
from pathlib import Path
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "autotune.py"
SPEC = importlib.util.spec_from_file_location("autotune", SCRIPT)
tune = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tune)
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def configuration(**updates):
    result = {
        "schema_version": 1, "execution_mode": "platform-ui", "mode": "simulation",
        "target_fingerprint": "synthetic-model-engine-resource-group",
        "workload_fingerprint": "synthetic-fixed-probe",
        "baseline_parameters": {"x": 1, "y": 1, "fixed": "unchanged"},
        "search_space": {"x": [0, 1, 2], "y": [0, 1, 2]},
        "parameter_evidence": {"x": "synthetic UI field x", "y": "synthetic UI field y"},
        "objectives": [{"metric": "output_tokens_per_s", "direction": "max"}],
        "repeats": 1, "requests_per_trial": 10, "warmup_requests": 2,
        "budget": {"max_configurations": 9, "max_trials": 30,
                   "max_total_requests": 360, "max_walltime_s": 3600},
    }
    result.update(updates)
    return result


def ui_evidence(state, parameters=None, **updates):
    result = {
        "source": "platform-ui",
        "measurement_kind": "synthetic" if state["config"]["mode"] == "simulation" else "measured",
        "target_fingerprint": state["config"]["target_fingerprint"],
        "observed_parameters": copy.deepcopy(parameters if parameters is not None else state["ui_parameters"]),
        "healthy": True,
        "evidence": {"configuration": "synthetic-ui-config", "health": "synthetic-health",
                     "validation": "synthetic-capacity-and-stability-evidence"},
    }
    result.update(updates)
    return result


def observation(state, action, throughput=100, ttft=20, tpot=10, **updates):
    result = ui_evidence(state, action["parameters"])
    result.update({
        "trial_id": action["trial_id"], "status": "completed",
        "workload_fingerprint": state["config"]["workload_fingerprint"],
        "requested": state["config"]["requests_per_trial"],
        "succeeded": state["config"]["requests_per_trial"], "failed": 0,
        "duration_s": 10,
        "metrics": {"output_tokens_per_s": throughput, "ttft_p99_ms": ttft,
                    "tpot_p99_ms": tpot},
    })
    result["evidence"]["benchmark"] = "synthetic-evaluation-" + action["trial_id"]
    result.update(updates)
    return result


def failed_observation(state, action, **updates):
    result = observation(state, action)
    result.update(status="failed", attempted_parameters=action["parameters"],
                  failure_kind="startup", reason="synthetic startup failure", healthy=False)
    for key in ("metrics", "requested", "succeeded", "failed", "duration_s"):
        result.pop(key)
    result["evidence"]["attempt"] = "synthetic UI apply attempt"
    result["evidence"].pop("benchmark")
    result.update(updates)
    return result


def measure(state, throughput=100, ttft=20, tpot=10, **updates):
    action = tune.next_action(state, NOW)
    assert action["action"] == "execute_trial", action
    tune.record(state, observation(state, action, throughput, ttft, tpot, **updates), NOW)
    return action


class AutotuneTests(unittest.TestCase):
    def test_baseline_first_and_next_is_idempotent(self):
        state = tune.init_study(configuration(), NOW)
        first = tune.next_action(state, NOW)
        self.assertEqual(first["parameters"], state["config"]["baseline_parameters"])
        self.assertEqual(tune.next_action(state, NOW), first)
        self.assertEqual(len(state["trials"]), 1)
        self.assertEqual(state["charged_requests"], 12)

    def test_results_change_next_candidate(self):
        better = tune.init_study(configuration(), NOW)
        worse = tune.init_study(configuration(), NOW)
        for state in (better, worse):
            measure(state, 100)
        a = measure(better, 120)
        b = measure(worse, 80)
        self.assertEqual(a["parameters"], b["parameters"])
        self.assertEqual(tune.next_action(better, NOW)["parameters"]["y"], 0)
        self.assertEqual(tune.next_action(worse, NOW)["parameters"]["x"], 2)

    def test_known_grid_surface_finds_measured_optimum_and_ends(self):
        state = tune.init_study(configuration(strategy="grid"), NOW)
        count = 0
        while True:
            action = tune.next_action(state, NOW)
            if action["action"] == "stop":
                break
            p = action["parameters"]
            value = 100 - (p["x"] - 2) ** 2 * 10 - p["y"] ** 2 * 5
            tune.record(state, observation(state, action, value), NOW)
            count += 1
        self.assertEqual(count, 9)
        self.assertEqual(action["stop_reason"], "search_space_exhausted")
        self.assertEqual(len(action["candidates"]), 1)
        self.assertEqual(action["candidates"][0]["parameters"], {"x": 2, "y": 0, "fixed": "unchanged"})
        self.assertFalse(action["global_optimum_proven"])

    def test_repeats_required_and_tail_is_worst_repeat_not_pooled(self):
        cfg = configuration(repeats=3, objectives=copy.deepcopy(tune.DEFAULT_OBJECTIVES))
        state = tune.init_study(cfg, NOW)
        one = measure(state, 90, 10, 8)
        self.assertEqual(tune.status(state)["candidates"], [])
        two = measure(state, 100, 50, 10)
        three = measure(state, 110, 20, 9)
        self.assertEqual({x["configuration_id"] for x in (one, two, three)}, {one["configuration_id"]})
        candidate = tune.status(state)["candidates"][0]
        self.assertEqual(candidate["selection_values"]["output_tokens_per_s"], 100)
        self.assertEqual(candidate["selection_values"]["ttft_p99_ms"], 50)
        self.assertEqual(candidate["selection_values"]["tpot_p99_ms"], 10)
        self.assertEqual(len(candidate["per_repeat_metrics"]), 3)

    def test_partial_slo_filters_each_repeat_and_infeasible_baseline_still_searches(self):
        cfg = configuration(constraints={"ttft_p99_ms": {"max": 100}}, patience=1)
        state = tune.init_study(cfg, NOW)
        measure(state, 120, 200)
        self.assertEqual(tune.status(state)["candidates"], [])
        second = measure(state, 110, 50)
        self.assertEqual(tune.status(state)["candidates"][0]["configuration_id"], second["configuration_id"])

    def test_repeat_constraint_cannot_be_hidden_by_mean(self):
        state = tune.init_study(configuration(repeats=3, constraints={"ttft_p99_ms": {"max": 100}}), NOW)
        measure(state, 100, 10)
        measure(state, 100, 110)
        measure(state, 100, 10)
        self.assertFalse(tune.groups(state)[0]["eligible"])

    def test_default_no_slo_returns_real_pareto_set(self):
        cfg = configuration()
        cfg.pop("objectives")
        state = tune.init_study(cfg, NOW)
        first = measure(state, 100, 10, 10)
        second = measure(state, 150, 20, 20)
        ids = {g["configuration_id"] for g in tune.status(state)["candidates"]}
        self.assertEqual(ids, {first["configuration_id"], second["configuration_id"]})
        self.assertEqual(tune.status(state)["recommendation_kind"], "pareto_candidates")

    def test_failure_requires_ui_rollback_ack_before_continuing(self):
        state = tune.init_study(configuration(continue_after_failure=True), NOW)
        measure(state)
        action = tune.next_action(state, NOW)
        tune.record(state, failed_observation(state, action), NOW)
        self.assertEqual(tune.next_action(state, NOW)["action"], "rollback")
        with self.assertRaises(tune.ValidationError):
            tune.restore(state, ui_evidence(state, action["parameters"]), NOW)
        tune.restore(state, ui_evidence(state, state["config"]["baseline_parameters"]), NOW)
        new = tune.next_action(state, NOW)
        self.assertNotEqual(new["configuration_id"], action["configuration_id"])

    def test_default_failure_policy_stops_after_verified_restore(self):
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        tune.record(state, failed_observation(state, action), NOW)
        restored = tune.restore(state, ui_evidence(state, state["config"]["baseline_parameters"]), NOW)
        self.assertEqual(restored["action"], "stop")
        self.assertEqual(restored["stop_reason"], "restored_after_failed_trial")

    def test_startup_rejection_records_actual_old_or_unknown_parameters(self):
        for unknown in (False, True):
            state = tune.init_study(configuration(), NOW)
            measure(state)
            action = tune.next_action(state, NOW)
            observed = None if unknown else state["config"]["baseline_parameters"]
            obs = failed_observation(state, action, observed_parameters=observed)
            if unknown:
                obs["observation_unavailable_reason"] = "platform has no running instance"
            tune.record(state, obs, NOW)
            self.assertEqual(state["ui_parameters"], observed)
            self.assertEqual(tune.next_action(state, NOW)["parameters"], state["config"]["baseline_parameters"])

    def test_request_failures_in_baseline_require_diagnosis_even_with_continue_policy(self):
        state = tune.init_study(configuration(repeats=3, continue_after_failure=True), NOW)
        measure(state, succeeded=9, failed=1)
        self.assertEqual(state["phase"], "rollback")
        tune.restore(state, ui_evidence(state, state["config"]["baseline_parameters"]), NOW)
        new = tune.next_action(state, NOW)
        self.assertEqual(new["action"], "stop")
        self.assertEqual(new["stop_reason"], "baseline_failed_requires_diagnosis")

    def test_pause_resume_reuses_pending_after_ui_verification(self):
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        tune.pause(state, "user asks to pause", NOW)
        self.assertEqual(tune.next_action(state, NOW)["action"], "paused")
        with self.assertRaises(tune.ValidationError):
            tune.resume(state, ui_evidence(state, healthy=False), NOW)
        tune.resume(state, ui_evidence(state), NOW)
        self.assertEqual(tune.next_action(state, NOW)["trial_id"], action["trial_id"])
        self.assertEqual(state["charged_requests"], 12)

    def test_late_failure_preserves_pause_and_requires_restore_on_resume(self):
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        tune.pause(state, "user pause", NOW)
        tune.record(state, failed_observation(state, action), NOW)
        self.assertEqual(tune.next_action(state, NOW)["action"], "paused")
        tune.resume(state, ui_evidence(state, state["config"]["baseline_parameters"]), NOW)
        self.assertEqual(tune.next_action(state, NOW)["action"], "rollback")

    def test_pending_stop_persists_after_late_completed_result(self):
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        self.assertEqual(tune.stop_study(state, "user stop", NOW)["action"], "stop_pending_trial")
        tune.record(state, observation(state, action), NOW)
        self.assertEqual(tune.next_action(state, NOW)["action"], "paused")
        tune.stop_study(state, "user stop", NOW)
        self.assertEqual(state["phase"], "stopped")

    def test_record_idempotent_and_reused_benchmark_is_rejected(self):
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        obs = observation(state, action)
        tune.record(state, obs, NOW)
        self.assertTrue(tune.record(state, obs, NOW)["idempotent"])
        self.assertEqual(state["charged_requests"], 12)
        altered = copy.deepcopy(obs)
        altered["metrics"]["output_tokens_per_s"] += 1
        with self.assertRaises(tune.ValidationError):
            tune.record(state, altered, NOW)
        second = tune.next_action(state, NOW)
        reused = observation(state, second)
        reused["evidence"]["benchmark"] = obs["evidence"]["benchmark"]
        with self.assertRaises(tune.ValidationError):
            tune.record(state, reused, NOW)

    def test_cancelled_baseline_can_resume_and_complete_required_repeats(self):
        state = tune.init_study(configuration(repeats=2), NOW)
        action = tune.next_action(state, NOW)
        cancelled = failed_observation(state, action, status="cancelled", reason="user interruption")
        cancelled.pop("failure_kind")
        tune.record(state, cancelled, NOW)
        self.assertEqual(state["phase"], "paused")
        tune.resume(state, ui_evidence(state), NOW)
        retry = tune.next_action(state, NOW)
        self.assertEqual(retry["configuration_id"], action["configuration_id"])
        self.assertEqual(retry["repetition"], 1)
        tune.record(state, observation(state, retry), NOW)
        measure(state)
        self.assertEqual(tune.status(state)["candidates"][0]["completed_repeats"], 2)
        self.assertEqual(state["charged_requests"], 36)
        self.assertEqual(len(state["trials"]), 3)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            tune.write_state(path, state)
            self.assertEqual(tune.load_state(path)["charged_requests"], 36)

    def test_cancelled_reservation_can_exhaust_remaining_repeat_budget(self):
        cfg = configuration(repeats=2)
        cfg["budget"]["max_trials"] = 2
        state = tune.init_study(cfg, NOW)
        action = tune.next_action(state, NOW)
        tune.record(state, failed_observation(state, action, status="cancelled", reason="user interruption"), NOW)
        tune.resume(state, ui_evidence(state), NOW)
        self.assertEqual(tune.next_action(state, NOW)["stop_reason"], "insufficient_repeat_trial_budget")

    def test_missing_observed_parameters_rejected_without_partial_state_mutation(self):
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        obs = failed_observation(state, action, observation_unavailable_reason="no runtime")
        obs.pop("observed_parameters")
        before = copy.deepcopy(state)
        with self.assertRaises(tune.ValidationError):
            tune.record(state, obs, NOW)
        self.assertEqual(state, before)

    def test_budget_stops_before_partial_new_confirmation_group(self):
        cfg = configuration(repeats=3)
        cfg["budget"]["max_trials"] = 4
        state = tune.init_study(cfg, NOW)
        for _ in range(3):
            measure(state)
        self.assertEqual(tune.next_action(state, NOW)["stop_reason"], "insufficient_repeat_trial_budget")
        self.assertEqual(len(state["trials"]), 3)

    def test_request_budget_includes_warmup_and_unknown_failures(self):
        cfg = configuration(continue_after_failure=True)
        cfg["budget"]["max_total_requests"] = 24
        state = tune.init_study(cfg, NOW)
        measure(state)
        action = tune.next_action(state, NOW)
        tune.record(state, failed_observation(state, action), NOW)
        tune.restore(state, ui_evidence(state, state["config"]["baseline_parameters"]), NOW)
        self.assertEqual(state["charged_requests"], 24)
        self.assertEqual(tune.next_action(state, NOW)["stop_reason"], "insufficient_repeat_request_budget")

    def test_configuration_and_walltime_budgets(self):
        cfg = configuration()
        cfg["budget"]["max_configurations"] = 1
        state = tune.init_study(cfg, NOW)
        measure(state)
        self.assertEqual(tune.next_action(state, NOW)["stop_reason"], "configuration_budget_exhausted")
        state = tune.init_study(configuration(), NOW)
        self.assertEqual(tune.next_action(state, NOW + timedelta(hours=2))["stop_reason"], "walltime_budget_exhausted")
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        expired = tune.next_action(state, NOW + timedelta(hours=2))
        self.assertEqual(expired["action"], "stop_pending_trial")
        self.assertEqual(expired["trial_id"], action["trial_id"])

    def test_no_progress_patience_stops(self):
        state = tune.init_study(configuration(patience=2), NOW)
        measure(state, 100)
        measure(state, 90)
        measure(state, 90)
        self.assertEqual(tune.next_action(state, NOW)["stop_reason"], "no_progress_patience")

    def test_typed_scalar_space_preserves_false_vs_zero(self):
        cfg = configuration(baseline_parameters={"flag": False, "ratio": 0.5, "name": "a"},
                            search_space={"flag": [False, 0, True], "ratio": [0.5, 0.9], "name": ["a", "b"]},
                            parameter_evidence={"flag": "field", "ratio": "field", "name": "field"})
        state = tune.init_study(cfg, NOW)
        first = measure(state)
        next_trial = tune.next_action(state, NOW)
        self.assertIs(first["parameters"]["flag"], False)
        self.assertIs(type(next_trial["parameters"]["flag"]), int)
        self.assertNotEqual(first["configuration_id"], next_trial["configuration_id"])

    def test_bad_provenance_config_counts_and_nonfinite_values_rejected(self):
        state = tune.init_study(configuration(mode="measured"), NOW)
        action = tune.next_action(state, NOW)
        valid = observation(state, action)
        invalid = [
            {"source": "guidellm"}, {"measurement_kind": "synthetic"},
            {"target_fingerprint": "other target"}, {"workload_fingerprint": "changed workload"},
            {"observed_parameters": {"x": 99}}, {"requested": 11},
            {"succeeded": 9}, {"duration_s": 0},
            {"metrics": {"output_tokens_per_s": float("nan")}},
        ]
        for change in invalid:
            obs = {**copy.deepcopy(valid), **change}
            with self.subTest(change=change), self.assertRaises(tune.ValidationError):
                tune.record(state, obs, NOW)
        self.assertEqual(state["trials"][0]["status"], "pending")

    def test_synthetic_ui_evidence_cannot_finalize_or_resume_measured_study(self):
        state = tune.init_study(configuration(mode="measured"), NOW)
        measure(state)
        tune.pause(state, "pause", NOW)
        wrong = ui_evidence(state, measurement_kind="synthetic")
        with self.assertRaises(tune.ValidationError):
            tune.resume(state, wrong, NOW)
        tune.stop_study(state, "stop", NOW)
        with self.assertRaises(tune.ValidationError):
            tune.finalize(state, tune.config_id(state["config"]["baseline_parameters"]), wrong, NOW)

    def test_finalize_records_actual_candidate_and_validation_evidence(self):
        state = tune.init_study(configuration(), NOW)
        measure(state, 100)
        candidate = measure(state, 120)
        tune.stop_study(state, "bounded review complete", NOW)
        evidence = ui_evidence(state, candidate["parameters"])
        missing = copy.deepcopy(evidence)
        missing["evidence"].pop("validation")
        with self.assertRaises(tune.ValidationError):
            tune.finalize(state, candidate["configuration_id"], missing, NOW)
        result = tune.finalize(state, candidate["configuration_id"], evidence, NOW)
        self.assertEqual(result["final_configuration"]["parameters"], candidate["parameters"])
        self.assertEqual(result["final_configuration"]["meaning"], "simulation_only")
        self.assertEqual(tune.next_action(state, NOW)["action"], "stop")

    def test_finalize_rejects_untested_insufficient_repeats_or_dominated(self):
        state = tune.init_study(configuration(repeats=2), NOW)
        measure(state, 100)
        measure(state, 100)
        candidate = measure(state, 200)
        tune.stop_study(state, "stop before confirmation", NOW)
        with self.assertRaises(tune.ValidationError):
            tune.finalize(state, candidate["configuration_id"], ui_evidence(state), NOW)
        with self.assertRaises(tune.ValidationError):
            tune.finalize(state, "cfg-unknown", ui_evidence(state), NOW)

    def test_failed_trial_cannot_be_ranked_as_zero_performance(self):
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        obs = failed_observation(state, action, metrics={"output_tokens_per_s": 0})
        with self.assertRaises(tune.ValidationError):
            tune.record(state, obs, NOW)

    def test_state_reload_preserves_pending_and_rejects_accounting_corruption(self):
        state = tune.init_study(configuration(), NOW)
        action = tune.next_action(state, NOW)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            tune.write_state(path, state)
            loaded = tune.load_state(path)
            self.assertEqual(tune.next_action(loaded, NOW), action)
            self.assertEqual(loaded["charged_requests"], 12)
            for key, value in (("charged_requests", 0), ("created_at", timestamp_future())):
                bad = copy.deepcopy(state)
                bad[key] = value
                tune.write_state(path, bad)
                with self.subTest(key=key), self.assertRaises(tune.ValidationError):
                    tune.load_state(path)
            bad = copy.deepcopy(state)
            bad["trials"][0]["parameters"]["x"] = 99
            tune.write_state(path, bad)
            with self.assertRaises(tune.ValidationError):
                tune.load_state(path)

    def test_observation_digest_detects_saved_result_edit(self):
        state = tune.init_study(configuration(), NOW)
        measure(state)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            tune.write_state(path, state)
            self.assertEqual(tune.load_state(path)["phase"], "active")
            state["trials"][0]["observation"]["metrics"]["output_tokens_per_s"] = 999
            tune.write_state(path, state)
            with self.assertRaises(tune.ValidationError):
                tune.load_state(path)

    def test_duplicate_json_keys_and_missing_support_evidence_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            path.write_text('{"x": 1, "x": 2}', encoding="utf-8")
            with self.assertRaises(tune.ValidationError):
                tune.read_json(path)
        bad = configuration(parameter_evidence={"x": "field"})
        with self.assertRaises(tune.ValidationError):
            tune.init_study(bad, NOW)

    def test_cli_init_next_status_and_lock_do_not_overwrite_existing_state(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = Path(directory) / "config.json"
            state_path = Path(directory) / "state.json"
            cfg.write_text(json.dumps(configuration()), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(tune.main(["init", "--config", str(cfg), "--state", str(state_path)]), 0)
                self.assertEqual(tune.main(["next", "--state", str(state_path)]), 0)
                before = state_path.read_bytes()
                self.assertEqual(tune.main(["next", "--state", str(state_path)]), 0)
                self.assertEqual(state_path.read_bytes(), before)
                self.assertEqual(tune.main(["status", "--state", str(state_path)]), 0)
                self.assertEqual(tune.main(["init", "--config", str(cfg), "--state", str(state_path)]), 2)
                lock = state_path.with_name("state.json.lock")
                lock.write_text("other-controller", encoding="utf-8")
                self.assertEqual(tune.main(["next", "--state", str(state_path)]), 2)
                self.assertTrue(lock.exists())
                self.assertEqual(state_path.read_bytes(), before)


def timestamp_future():
    return (NOW + timedelta(hours=1)).isoformat()


if __name__ == "__main__":
    unittest.main()
