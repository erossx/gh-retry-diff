"""Offline CLI contracts: target resolution, attempt selection and safe reports."""
import contextlib
import io
import json
import unittest

from retry_diff.cli import main
from retry_diff.github import GitHubError


REPO = "example/project"
RUN_URL = "https://github.com/example/project/actions/runs/100"
PR_URL = "https://github.com/example/project/pull/7"


def run_record(run_id=100, attempt=2, status="completed", conclusion="success"):
    return {
        "id": run_id, "workflow_id": 9, "run_attempt": attempt,
        "name": "CI", "head_sha": "a" * 40, "status": status,
        "conclusion": conclusion, "repository": {"full_name": REPO},
        "html_url": "https://github.com/{}/actions/runs/{}".format(REPO, run_id),
    }


class FakeGitHub:
    def __init__(self, run=None, runs=None, access="read", error=None):
        self.run = run or run_record()
        self.runs = runs if runs is not None else [self.run]
        self.access = access
        self.error = error
        self.calls = []

    def get_run(self, repo, run_id):
        self.calls.append(("get_run", repo, int(run_id)))
        if self.error:
            raise self.error
        return next((r for r in self.runs if r["id"] == int(run_id)), self.run)

    def get_attempt(self, repo, run_id, attempt):
        self.calls.append(("get_attempt", repo, int(run_id), int(attempt)))
        result = run_record(int(run_id), int(attempt), conclusion="failure" if int(attempt) == 1 else "success")
        result["run_started_at"] = "2026-11-27T09:{:02d}:00Z".format(int(attempt) * 10)
        return result

    def get_jobs(self, repo, run_id, attempt):
        self.calls.append(("get_jobs", repo, int(run_id), int(attempt)))
        conclusion = "failure" if int(attempt) == 1 else "success"
        return [{
            "id": int(run_id) * 100 + int(attempt), "run_id": int(run_id),
            "run_attempt": int(attempt), "name": "unit tests", "status": "completed",
            "conclusion": conclusion,
            "started_at": "2026-11-27T09:{:02d}:01Z".format(int(attempt) * 10),
            "completed_at": "2026-11-27T09:{:02d}:30Z".format(int(attempt) * 10),
            "html_url": RUN_URL + "/job/" + str(int(run_id) * 100 + int(attempt)),
            "steps": [{"number": 1, "name": "Run tests", "status": "completed", "conclusion": conclusion}],
        }]

    def pr_runs(self, repo, number):
        self.calls.append(("pr_runs", repo, int(number)))
        return self.runs

    def repo_access(self, repo):
        self.calls.append(("repo_access", repo))
        return self.access


class CLITests(unittest.TestCase):
    def invoke(self, argv, fake=None):
        fake = fake or FakeGitHub()
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(argv, github=fake)
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue(), fake

    def test_default_markdown_and_job_links(self):
        code, output, error, _ = self.invoke([RUN_URL])
        self.assertEqual(code, 0, error)
        self.assertIn("unit tests", output)
        self.assertIn(RUN_URL, output)
        self.assertIn("/job/10001", output)
        self.assertIn("/job/10002", output)
        self.assertFalse(output.lstrip().startswith("{"))

    def test_json_comparison(self):
        code, output, error, _ = self.invoke([RUN_URL, "--json"])
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["kind"], "comparison")

    def test_numeric_run_requires_repository(self):
        code, _, _, fake = self.invoke(["100"])
        self.assertEqual(code, 2)
        self.assertEqual(fake.calls, [])
        code, output, error, fake = self.invoke(["100", "-R", REPO, "--json"])
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["kind"], "comparison")
        self.assertIn(("get_run", REPO, 100), fake.calls)

    def test_default_compares_latest_two_attempts(self):
        fake = FakeGitHub(run=run_record(attempt=4))
        code, _, error, _ = self.invoke([RUN_URL], fake)
        self.assertEqual(code, 0, error)
        self.assertIn(("get_attempt", REPO, 100, 3), fake.calls)
        self.assertIn(("get_attempt", REPO, 100, 4), fake.calls)

    def test_explicit_attempts(self):
        fake = FakeGitHub(run=run_record(attempt=4))
        code, _, error, _ = self.invoke([RUN_URL, "--from-attempt", "1", "--to-attempt", "3"], fake)
        self.assertEqual(code, 0, error)
        self.assertIn(("get_jobs", REPO, 100, 1), fake.calls)
        self.assertIn(("get_jobs", REPO, 100, 3), fake.calls)

    def test_attempt_url_pins_destination(self):
        fake = FakeGitHub(run=run_record(attempt=4))
        code, _, error, _ = self.invoke([RUN_URL + "/attempts/2"], fake)
        self.assertEqual(code, 0, error)
        self.assertIn(("get_attempt", REPO, 100, 1), fake.calls)
        self.assertIn(("get_attempt", REPO, 100, 2), fake.calls)
        self.assertNotIn(("get_attempt", REPO, 100, 4), fake.calls)

    def test_attempt_pin_conflict_and_invalid_ranges(self):
        for args in [
            [RUN_URL + "/attempts/2", "--to-attempt", "3"],
            [RUN_URL, "--from-attempt", "2", "--to-attempt", "2"],
            [RUN_URL, "--from-attempt", "3", "--to-attempt", "2"],
            [RUN_URL, "--from-attempt", "0"],
            [RUN_URL, "--to-attempt", "5"],
        ]:
            with self.subTest(args=args):
                self.assertEqual(self.invoke(args)[0], 2)

    def test_reject_non_github_or_mismatching_repository(self):
        for args in [
            ["https://evil.example/example/project/actions/runs/100"],
            [RUN_URL, "-R", "different/project"],
            ["https://github.com/example/project/actions/runs/not-a-number"],
        ]:
            with self.subTest(args=args):
                code, _, _, fake = self.invoke(args)
                self.assertEqual(code, 2)
                self.assertEqual(fake.calls, [])

    def test_single_attempt_is_no_comparison(self):
        code, output, error, fake = self.invoke([RUN_URL, "--json"], FakeGitHub(run=run_record(attempt=1, conclusion="failure")))
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["kind"], "no_comparison")
        self.assertFalse(any(call[0] == "get_jobs" for call in fake.calls))

    def test_pr_multiple_reruns_requests_choice(self):
        fake = FakeGitHub(runs=[run_record(100), run_record(200)])
        code, output, error, _ = self.invoke([PR_URL, "--json"], fake)
        self.assertEqual(code, 0, error)
        result = json.loads(output)
        self.assertEqual(result["kind"], "choose_run")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertFalse(any(call[0] == "get_jobs" for call in fake.calls))

    def test_pr_one_rerun_auto_selects_among_single_attempt_runs(self):
        fake = FakeGitHub(runs=[run_record(100), run_record(200, attempt=1)])
        code, output, error, _ = self.invoke([PR_URL, "--json"], fake)
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["kind"], "comparison")
        self.assertIn(("get_jobs", REPO, 100, 2), fake.calls)
        self.assertFalse(any(call[0] == "get_jobs" and call[2] == 200 for call in fake.calls))

    def test_pr_no_runs_is_no_comparison(self):
        code, output, error, _ = self.invoke([PR_URL, "--json"], FakeGitHub(runs=[]))
        self.assertEqual(code, 0, error)
        self.assertEqual(json.loads(output)["kind"], "no_comparison")

    def test_successful_and_active_single_attempts_do_not_offer_rerun_command(self):
        for status, conclusion in [("completed", "success"), ("in_progress", None), ("queued", None)]:
            for target in [RUN_URL, PR_URL]:
                with self.subTest(status=status, target=target):
                    fake = FakeGitHub(run=run_record(attempt=1, status=status, conclusion=conclusion), access="write")
                    code, output, error, _ = self.invoke([target, "--json"], fake)
                    self.assertEqual(code, 0, error)
                    self.assertEqual(json.loads(output)["kind"], "no_comparison")
                    self.assertFalse(json.loads(output).get("guidance"))
                    self.assertNotIn("gh run rerun", output)

    def test_read_only_contributor_receives_maintainer_request_for_failed_run(self):
        fake = FakeGitHub(run=run_record(attempt=1, conclusion="failure"), access="read")
        code, output, error, _ = self.invoke([RUN_URL, "--json"], fake)
        self.assertEqual(code, 0, error)
        guidance = json.loads(output).get("guidance", "")
        self.assertIn("maintainer", guidance.lower())
        self.assertIn(RUN_URL, guidance)
        self.assertNotIn("gh run rerun", guidance)

    def test_api_error_is_actionable_nonzero(self):
        code, output, error, _ = self.invoke([RUN_URL], FakeGitHub(error=GitHubError("GitHub GET failed (HTTP 404): check repository access.")))
        self.assertEqual(code, 2)
        self.assertIn("404", output + error)
        self.assertNotIn("Traceback", output + error)


if __name__ == "__main__":
    unittest.main()
