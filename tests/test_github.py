import copy
import json
import subprocess
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from retry_diff.github import GitHub, GitHubError

SHA = "a" * 40
REPO = "owner/project"


def pr(number=1, branch="feature", head_repo="fork/project", base="main", sha=SHA):
    return {"id": number + 100, "number": number,
            "head": {"sha": sha, "ref": branch, "repo": {"id": 2, "full_name": head_repo}},
            "base": {"ref": base, "repo": {"id": 1, "full_name": REPO}}}


def run(identifier=20, links=None, **changes):
    result = {"id": identifier, "head_sha": SHA, "head_branch": "feature", "event": "pull_request",
              "repository": {"id": 1, "full_name": REPO},
              "head_repository": {"id": 2, "full_name": "fork/project"},
              "pull_requests": [] if links is None else links, "run_attempt": 1}
    result.update(changes)
    return result


class Resolver:
    def __init__(self, runs, pull_requests=None, target=None):
        self.runs = runs
        self.pull_requests = pull_requests if pull_requests is not None else [pr()]
        self.target = target or pr()
        self.calls = []

    def __call__(self, endpoint):
        self.calls.append(endpoint)
        path = urlsplit(endpoint).path
        if path.endswith("/pulls/1"):
            return copy.deepcopy(self.target)
        if path.endswith("/actions/runs"):
            return {"total_count": len(self.runs), "workflow_runs": copy.deepcopy(self.runs)}
        if path.endswith("/pulls"):
            return copy.deepcopy(self.pull_requests)
        raise AssertionError(endpoint)


class GitHubTransportTests(unittest.TestCase):
    def test_read_only_pinned_command_and_debug_disabled(self):
        response = subprocess.CompletedProcess([], 0, '{"id":123}', "")
        with patch("retry_diff.github.subprocess.run", return_value=response) as call:
            with patch.dict("os.environ", {"GH_HOST": "evil.example", "GH_DEBUG": "api"}):
                self.assertEqual(GitHub().get_run(REPO, 123), {"id": 123})
        args, kwargs = call.call_args
        self.assertIn("--hostname", args[0])
        self.assertEqual(args[0][args[0].index("--hostname") + 1], "github.com")
        self.assertEqual(args[0][args[0].index("--method") + 1], "GET")
        self.assertEqual(args[0][-1], "/repos/owner/project/actions/runs/123")
        self.assertNotIn("GH_DEBUG", kwargs["env"])
        self.assertNotIn("shell", kwargs)

    def test_invalid_inputs_never_call_transport(self):
        calls = []
        api = GitHub(transport=lambda path: calls.append(path))
        for repository in ["https://evil.example/a/b", "a/../b", "a/b?x=1", "a/b#x", "a/..", "a/b/c", "-x/y"]:
            with self.subTest(repository=repository), self.assertRaises(GitHubError):
                api.get_run(repository, 1)
        for number in [0, -1, True, "1/../../x", " 1", "1?x=2"]:
            with self.subTest(number=number), self.assertRaises(GitHubError):
                api.get_run(REPO, number)
        self.assertEqual(calls, [])

    def test_invalid_json_is_helpful_and_does_not_echo_body(self):
        with patch("retry_diff.github.subprocess.run", return_value=subprocess.CompletedProcess([], 0, "secret unexpected HTML", "")):
            with self.assertRaises(GitHubError) as error:
                GitHub().get_run(REPO, 1)
        self.assertIn("invalid JSON", str(error.exception))
        self.assertNotIn("secret", str(error.exception))

    def test_error_never_echoes_stderr_or_body(self):
        response = subprocess.CompletedProcess([], 1, "secret response", "gh: secret credential (HTTP 403)")
        with patch("retry_diff.github.subprocess.run", return_value=response):
            with self.assertRaises(GitHubError) as error:
                GitHub().get_run(REPO, 1)
        self.assertIn("HTTP 403", str(error.exception))
        self.assertNotIn("secret", str(error.exception))

    def test_timeout_and_missing_cli(self):
        for failure in [FileNotFoundError(), subprocess.TimeoutExpired("gh", 45)]:
            with patch("retry_diff.github.subprocess.run", side_effect=failure), self.assertRaises(GitHubError):
                GitHub().get_run(REPO, 1)

    def test_attempt_endpoints_and_exhaustive_jobs(self):
        calls = []
        def transport(endpoint):
            calls.append(endpoint)
            if "/jobs?" not in endpoint:
                return {"id": 12, "run_attempt": 2}
            page = int(parse_qs(urlsplit(endpoint).query)["page"][0])
            values = range(100) if page == 1 else range(100, 137)
            return {"total_count": 137, "jobs": [{"id": i} for i in values]}
        api = GitHub(transport)
        self.assertEqual(api.get_attempt(REPO, 12, 2)["run_attempt"], 2)
        self.assertEqual(len(api.get_jobs(REPO, 12, 2)), 137)
        self.assertEqual(calls[0], "/repos/owner/project/actions/runs/12/attempts/2")
        self.assertIn("page=2", calls[-1])

    def test_duplicate_runs_removed(self):
        resolver = Resolver([run(links=[pr()]), run(links=[pr()])])
        # An API count counts unique runs, not repeated pagination entries.
        original = resolver.__call__
        def transport(path):
            value = original(path)
            if isinstance(value, dict) and "workflow_runs" in value:
                value["total_count"] = 1
            return value
        self.assertEqual(len(GitHub(transport).pr_runs(REPO, 1)), 1)

    def test_pagination_incomplete_and_repeated_and_limit(self):
        for response, pages in [({"jobs": [{"id": 1}], "total_count": 2}, 100),
                                ({"jobs": [{"id": i} for i in range(100)], "total_count": 200}, 100),
                                ({"jobs": [{"id": i} for i in range(100)], "total_count": 200}, 1)]:
            with self.subTest(response_count=len(response["jobs"]), pages=pages), self.assertRaises(GitHubError):
                GitHub(lambda path: response, max_pages=pages).get_jobs(REPO, 1, 1)

    def test_repo_rights(self):
        for permissions, expected in [({"push": True}, "write"), ({"maintain": True}, "write"),
                                      ({"admin": True}, "write"), ({"pull": True, "push": False}, "read"),
                                      ({"pull": True}, "unknown"), (None, "unknown")]:
            self.assertEqual(GitHub(lambda path: {"permissions": permissions}).repo_access(REPO), expected)
        def failure(path):
            raise GitHubError("unavailable")
        self.assertEqual(GitHub(failure).repo_access(REPO), "unknown")


class PullRequestResolutionTests(unittest.TestCase):
    def test_exact_link_and_single_attempt_retained(self):
        resolver = Resolver([run(links=[pr()])])
        self.assertEqual(GitHub(resolver).pr_runs(REPO, 1)[0]["run_attempt"], 1)
        self.assertEqual(len(resolver.calls), 2)

    def test_other_pr_link_not_replaced_with_fallback(self):
        resolver = Resolver([run(links=[pr(2)])])
        self.assertEqual(GitHub(resolver).pr_runs(REPO, 1), [])
        self.assertEqual(len(resolver.calls), 2)

    def test_link_base_repo_or_sha_mismatch_rejected(self):
        for field in ["repo", "sha", "base"]:
            linked = pr()
            if field == "repo":
                linked["base"]["repo"]["id"] = 777
            elif field == "sha":
                linked["head"]["sha"] = "b" * 40
            else:
                linked["base"]["ref"] = "release"
            self.assertEqual(GitHub(Resolver([run(links=[linked])])).pr_runs(REPO, 1), [])

    def test_fork_fallback(self):
        resolver = Resolver([run()])
        self.assertEqual(len(GitHub(resolver).pr_runs(REPO, 1)), 1)
        query = parse_qs(urlsplit(resolver.calls[-1]).query)
        self.assertEqual(query["head"], ["fork:feature"])
        self.assertEqual(query["state"], ["all"])

    def test_same_repo_fallback_for_real_example_shape(self):
        target = pr(head_repo=REPO)
        resolver = Resolver([run(head_repository={"full_name": REPO})], [target], target)
        self.assertEqual(len(GitHub(resolver).pr_runs(REPO, 1)), 1)

    def test_sha_branch_repo_and_event_all_required(self):
        for change in [{"head_sha": "b" * 40}, {"head_branch": "other"},
                       {"head_repository": {"full_name": "other/project"}},
                       {"repository": {"full_name": "other/project"}}, {"event": "push"},
                       {"event": "workflow_dispatch"}, {"base_branch": "release"}]:
            with self.subTest(change=change):
                self.assertEqual(GitHub(Resolver([run(**change)])).pr_runs(REPO, 1), [])

    def test_same_head_multiple_prs_ambiguous_including_different_base(self):
        for second in [pr(2), pr(2, base="release")]:
            with self.assertRaisesRegex(GitHubError, "unambiguously"):
                GitHub(Resolver([run()], [pr(), second])).pr_runs(REPO, 1)

    def test_explicit_base_disambiguates(self):
        resolver = Resolver([run(base_branch="main")], [pr(), pr(2, base="release")])
        self.assertEqual(len(GitHub(resolver).pr_runs(REPO, 1)), 1)

    def test_missing_deleted_head_does_not_guess(self):
        target = pr()
        target["head"]["repo"] = None
        self.assertEqual(GitHub(Resolver([run()], target=target)).pr_runs(REPO, 1), [])

    def test_query_injection_branch_encoded(self):
        branch = "feature&state=open#evil"
        target = pr(branch=branch)
        resolver = Resolver([run(head_branch=branch)], [target], target)
        GitHub(resolver).pr_runs(REPO, 1)
        query = parse_qs(urlsplit(resolver.calls[-1]).query)
        self.assertEqual(query["head"], ["fork:" + branch])
        self.assertEqual(query["state"], ["all"])

    def test_run_search_cap_fails_explicitly(self):
        resolver = Resolver([])
        def transport(path):
            if "/actions/runs?" in path:
                return {"total_count": 1001, "workflow_runs": []}
            return resolver(path)
        with self.assertRaisesRegex(GitHubError, "search result limit"):
            GitHub(transport).pr_runs(REPO, 1)


if __name__ == "__main__":
    unittest.main()
