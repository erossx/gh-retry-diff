import copy
import unittest

from retry_diff.compare import compare


def run(attempt, **changes):
    value = {"id": 100, "workflow_id": 20, "head_sha": "a" * 40,
             "run_attempt": attempt, "status": "completed", "conclusion": "failure"}
    value.update(changes)
    return value


def job(attempt, conclusion="failure", name="test (ubuntu, 3.9)", **changes):
    value = {"id": 1000 + attempt, "run_id": 100, "run_attempt": attempt,
             "name": name, "status": "completed", "conclusion": conclusion,
             "steps": [{"number": 1, "name": "test", "status": "completed", "conclusion": conclusion}]}
    value.update(changes)
    return value


class CompareTests(unittest.TestCase):
    def transition(self, old="failure", new="success", **changes):
        return compare(run(1), run(2), [job(1, old)], [job(2, new, **changes)])

    def test_observed_transitions_and_failed_step_details(self):
        for old, new, expected in (
            ("failure", "success", "fail_to_pass"),
            ("failure", "failure", "fail_to_fail"),
            ("success", "failure", "pass_to_fail"),
            ("success", "success", "pass_to_pass"),
            ("timed_out", "success", "fail_to_pass"),
            ("failure", "timed_out", "fail_to_fail"),
        ):
            with self.subTest(old=old, new=new):
                report = self.transition(old, new)
                self.assertEqual(report["jobs"][0]["classification"], expected)
                self.assertEqual(report["summary"][expected], 1)
        evidence = self.transition("timed_out")["jobs"][0]["before"][0]
        self.assertEqual(evidence["failed_steps"][0]["conclusion"], "timed_out")

    def test_cancel_skip_neutral_are_not_passing_tests(self):
        for conclusion in ("cancelled", "skipped", "neutral", "action_required", "stale"):
            self.assertEqual(self.transition(new=conclusion)["jobs"][0]["classification"], "not_tested")
            self.assertEqual(self.transition(old=conclusion)["jobs"][0]["classification"], "not_tested")

    def test_missing_job_is_omitted_not_success(self):
        report = compare(run(1), run(2), [job(1)], [])
        self.assertEqual(report["summary"]["omitted"], 1)
        self.assertEqual(report["summary"]["fail_to_pass"], 0)
        self.assertEqual(report["jobs"][0]["after"], [])

    def test_new_job_is_not_a_retry_transition(self):
        report = compare(run(1), run(2), [], [job(2, "success")])
        self.assertEqual(report["summary"]["new"], 1)

    def test_duplicate_names_are_ambiguous(self):
        report = compare(run(1), run(2), [job(1), job(1, id=9000)], [job(2, "success")])
        self.assertEqual(report["summary"]["ambiguous"], 1)
        self.assertEqual(len(report["jobs"][0]["before"]), 2)
        self.assertEqual(report["summary"]["fail_to_pass"], 0)

    def test_matrix_names_are_exact_and_sorted(self):
        report = compare(run(1), run(2), [job(1, name="test (z)")], [job(2, "success", name="test (a)")])
        self.assertEqual([entry["name"] for entry in report["jobs"]], ["test (a)", "test (z)"])
        self.assertEqual(report["summary"]["new"], 1)
        self.assertEqual(report["summary"]["omitted"], 1)

    def test_historical_partial_rerun_is_not_fresh_success(self):
        report = compare(run(2), run(3), [job(1, "success")], [job(1, "success")])
        self.assertEqual(report["summary"]["historical"], 1)
        self.assertEqual(report["summary"]["pass_to_pass"], 0)
        self.assertTrue(report["jobs"][0]["after"][0]["historical"])
        # A failure returned from an older attempt is also not a fresh baseline.
        report = compare(run(2), run(3), [job(1)], [job(3, "success")])
        self.assertEqual(report["summary"]["historical"], 1)

    def test_pending_and_missing_conclusions_are_incomplete(self):
        for status, conclusion in (("in_progress", None), ("queued", None), ("completed", None)):
            report = self.transition(new=conclusion, status=status)
            self.assertEqual(report["summary"]["incomplete"], 1)

    def test_new_job_ids_and_attempt_numbers_can_still_be_carried_results(self):
        timing = {"started_at": "2026-12-01T01:00:01Z", "completed_at": "2026-12-01T01:00:10Z", "runner_id": 42}
        report = compare(run(1), run(2), [job(1, "success", **timing)], [job(2, "success", **timing)])
        self.assertEqual(report["summary"]["historical"], 1)
        self.assertEqual(report["jobs"][0]["after"][0]["historical_reason"], "unchanged_execution_timestamps")
        self.assertEqual(report["jobs"][0]["step_changes"], [])

    def test_completion_before_reliable_attempt_start_is_historical(self):
        report = compare(run(1, run_started_at="2026-12-01T01:00:00Z"),
                         run(2, run_started_at="2026-12-01T02:00:00Z"),
                         [job(1)], [job(2, "success", completed_at="2026-12-01T01:30:00Z")])
        self.assertEqual(report["summary"]["historical"], 1)
        self.assertEqual(report["jobs"][0]["after"][0]["historical_reason"], "completed_before_attempt_started")

    def test_baseline_retry_completed_before_its_start_is_historical(self):
        # Attempt 2 can already contain copied results from attempt 1 even when
        # the API assigns the copy a new ID and run_attempt=2.
        report = compare(run(2, run_started_at="2026-12-01T02:00:00Z"),
                         run(3, run_started_at="2026-12-01T03:00:00Z"),
                         [job(2, completed_at="2026-12-01T01:30:00Z")],
                         [job(3, "success", completed_at="2026-12-01T03:30:00Z")])
        self.assertEqual(report["summary"]["historical"], 1)
        self.assertEqual(report["summary"]["fail_to_pass"], 0)
        self.assertTrue(report["jobs"][0]["before"][0]["historical"])
        self.assertFalse(report["jobs"][0]["after"][0]["historical"])
        self.assertEqual(report["jobs"][0]["step_changes"], [])

    def test_baseline_historical_boundary_is_strict(self):
        for completed_at in ("2026-12-01T02:00:00Z", "2026-12-01T02:30:00Z", None, "invalid"):
            report = compare(run(2, run_started_at="2026-12-01T02:00:00Z"), run(3),
                             [job(2, completed_at=completed_at)], [job(3, "success")])
            self.assertFalse(report["jobs"][0]["before"][0]["historical"])

    def test_repeated_run_start_and_incomplete_timestamps_are_not_carry_proof(self):
        for timestamp in (None, "bad-date", "1970-01-01T00:00:00Z"):
            report = compare(run(1, run_started_at="2026-12-01T01:00:00Z"),
                             run(2, run_started_at="2026-12-01T01:00:00Z"),
                             [job(1, started_at=timestamp, completed_at=timestamp)],
                             [job(2, "success", started_at=timestamp, completed_at=timestamp)])
            self.assertEqual(report["summary"]["fail_to_pass"], 1)

    def test_distinct_execution_times_are_fresh(self):
        report = compare(run(1, run_started_at="2026-12-01T01:00:00Z"),
                         run(2, run_started_at="2026-12-01T02:00:00Z"),
                         [job(1, started_at="2026-12-01T01:00:01Z", completed_at="2026-12-01T01:00:10Z")],
                         [job(2, "success", started_at="2026-12-01T02:00:01Z", completed_at="2026-12-01T02:00:10Z")])
        self.assertEqual(report["summary"]["fail_to_pass"], 1)

    def test_step_changes_exact_identity_and_missing_or_duplicate_steps(self):
        old_steps = [{"number": 1, "name": "test", "conclusion": "failure"},
                     {"number": 2, "name": "upload", "conclusion": "skipped"},
                     {"number": 3, "name": "cleanup", "conclusion": "success"},
                     {"number": 4, "name": "duplicate", "conclusion": "failure"},
                     {"number": 4, "name": "duplicate", "conclusion": "success"}]
        new_steps = [{"number": 1, "name": "test", "conclusion": "success"},
                     {"number": 2, "name": "upload", "conclusion": "success"},
                     {"number": 4, "name": "duplicate", "conclusion": "success"},
                     {"number": 5, "name": "extra", "conclusion": "success"}]
        report = compare(run(1), run(2), [job(1, steps=old_steps)], [job(2, "success", steps=new_steps)])
        self.assertEqual(report["jobs"][0]["step_changes"], [
            {"number": 1, "name": "test", "before": "failure", "after": "success"},
            {"number": 2, "name": "upload", "before": "skipped", "after": "success"},
            {"number": 3, "name": "cleanup", "before": "success", "after": None},
            {"number": 5, "name": "extra", "before": None, "after": "success"},
        ])
        duplicate = compare(run(1), run(2), [job(1), job(1, id=8000)], [job(2, "success")])
        omitted = compare(run(1), run(2), [job(1)], [])
        self.assertEqual(duplicate["jobs"][0]["step_changes"], [])
        self.assertEqual(omitted["jobs"][0]["step_changes"], [])

    def test_no_steps_does_not_infer_infrastructure_or_tests(self):
        report = compare(run(1), run(2), [job(1, steps=[], runner_name="")], [job(2, "success", steps=[])])
        evidence = report["jobs"][0]["before"][0]
        self.assertTrue(evidence["no_steps_recorded"])
        self.assertFalse(evidence["steps_unknown"])
        self.assertEqual(evidence["evidence_kind"], "job_failure_without_failed_steps")
        self.assertIn("does not prove an infrastructure failure", report["warnings"][-1])
        absent = job(1)
        del absent["steps"]
        report = compare(run(1), run(2), [absent], [job(2, "success")])
        self.assertTrue(report["jobs"][0]["before"][0]["steps_unknown"])

    def test_skipped_jobs_alone_do_not_create_missing_step_warning(self):
        for steps in ([], None):
            report = compare(run(1), run(2), [job(1, "skipped", steps=steps)], [job(2, "skipped", steps=steps)])
            self.assertEqual(report["warnings"], [])
            self.assertTrue(report["jobs"][0]["before"][0]["no_steps_recorded"])
        for conclusion in ("failure", "cancelled", "timed_out"):
            report = compare(run(1), run(2), [job(1, "skipped", steps=[])], [job(2, conclusion, steps=[])])
            self.assertTrue(any("no recorded steps" in warning for warning in report["warnings"]))

    def test_transition_notes_describe_conclusions_not_proven_execution(self):
        for old in ("failure", "success"):
            for new in ("failure", "success"):
                note = self.transition(old, new)["jobs"][0]["note"]
                self.assertIn("conclusions", note)
                self.assertNotIn("Both observed job executions", note)
        report = self.transition("failure", "cancelled")
        self.assertEqual(report["summary"]["not_tested"], 1)
        self.assertTrue(report["jobs"][0]["before"][0]["failed_steps"])
        self.assertIn("does not imply that neither job ran tests", report["jobs"][0]["note"])

    def test_reject_different_run_workflow_commit_or_bad_order(self):
        for change in ({"id": 200}, {"workflow_id": 21}, {"head_sha": "b" * 40}, {"run_attempt": 1}, {"run_attempt": 0}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(run(1), run(2, **change), [], [])

    def test_reject_mixed_or_duplicate_job_evidence(self):
        for change in ({"run_id": 999}, {"run_attempt": 3}, {"head_sha": "b" * 40}, {"workflow_id": 999}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                compare(run(1), run(2), [job(1)], [job(2, **change)])
        with self.assertRaises(ValueError):
            compare(run(1), run(2), [job(1), job(1)], [])
        with self.assertRaises(ValueError):
            compare(run(1), run(2), [job(1)], [job(2, id=1001)])

    def test_requires_identity_metadata(self):
        for key in ("id", "workflow_id", "head_sha", "run_attempt"):
            broken = run(1)
            del broken[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                compare(broken, run(2), [], [])
        for key in ("id", "name", "run_id", "run_attempt"):
            broken = job(1)
            del broken[key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                compare(run(1), run(2), [broken], [])

    def test_incomplete_run_warns_and_empty_evidence_stays_empty(self):
        report = compare(run(1), run(2, status="in_progress", conclusion=None), [], [])
        self.assertFalse(report["run"]["after_completed"])
        self.assertTrue(report["warnings"])
        self.assertEqual(report["jobs"], [])
        self.assertEqual(sum(report["summary"].values()), 0)

    def test_determinism_and_no_input_mutation(self):
        args = (run(1), run(2), [job(1, name="z"), job(1, name="a", id=5000)], [job(2, "success")])
        originals = copy.deepcopy(args)
        first = compare(*args)
        second = compare(args[0], args[1], list(reversed(args[2])), args[3])
        self.assertEqual(args, originals)
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
