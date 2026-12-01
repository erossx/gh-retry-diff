"""Read-only, github.com-pinned GitHub API access through the user's gh session."""
import json
import os
import re
import subprocess
from urllib.parse import urlencode


class GitHubError(RuntimeError):
    """An actionable, credential-safe GitHub read failure."""


def _repo(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", value):
        raise GitHubError("Repository must be a github.com OWNER/REPO name.")
    if value.split("/")[1] in (".", ".."):
        raise GitHubError("Invalid repository name.")
    return value


def _number(value, label):
    if isinstance(value, bool) or not re.fullmatch(r"[1-9][0-9]*", str(value)):
        raise GitHubError("{} must be a positive integer.".format(label))
    return int(value)


def _name(value):
    if not isinstance(value, dict):
        return None
    result = value.get("full_name")
    return result.lower() if isinstance(result, str) else None


class GitHub:
    def __init__(self, transport=None, timeout=45, max_pages=100):
        self._transport = transport
        self.timeout = timeout
        self.max_pages = max_pages

    def _get(self, path, params=None):
        endpoint = path + ("?" + urlencode(params) if params else "")
        if self._transport is not None:
            return self._transport(endpoint)
        env = os.environ.copy()
        # gh debug output can contain request/response bodies. Never inherit it.
        env.pop("GH_DEBUG", None)
        env["GH_PROMPT_DISABLED"] = "1"
        env["GH_PAGER"] = "cat"
        try:
            result = subprocess.run(
                ["gh", "api", "--hostname", "github.com", "--method", "GET",
                 "-H", "Accept: application/vnd.github+json",
                 "-H", "X-GitHub-Api-Version: 2022-11-28", endpoint],
                capture_output=True, text=True, timeout=self.timeout, env=env,
            )
        except FileNotFoundError:
            raise GitHubError("GitHub CLI (gh) is required; install gh and run gh auth login --hostname github.com.") from None
        except subprocess.TimeoutExpired:
            raise GitHubError("GitHub request timed out; retry when the connection is available.") from None
        except OSError:
            raise GitHubError("Could not start GitHub CLI (gh); check its installation.") from None
        if result.returncode:
            status = re.search(r"HTTP\s+(\d{3})", result.stderr or "")
            code = status.group(1) if status else None
            hints = {
                "401": "Check gh auth status --hostname github.com and sign in again.",
                "403": "Check repository Actions read access and GitHub API rate limits.",
                "404": "Check the repository, run/attempt ID, and repository read access.",
                "429": "GitHub rate-limited the request; retry later.",
                "422": "GitHub rejected the request parameters; check the supplied identifiers.",
            }
            raise GitHubError("GitHub GET failed{}: {}".format(
                " (HTTP {})".format(code) if code else "",
                hints.get(code, "Check gh auth status --hostname github.com and your network connection."),
            ))
        try:
            return json.loads(result.stdout)
        except (ValueError, TypeError):
            raise GitHubError("GitHub CLI returned invalid JSON; retry or update gh.") from None

    def _object(self, path):
        value = self._get(path)
        if not isinstance(value, dict):
            raise GitHubError("GitHub returned an unexpected JSON response (expected an object).")
        return value

    def _pages(self, path, key=None, params=None, search_limit=None):
        rows, seen = [], set()
        for page in range(1, self.max_pages + 1):
            query = dict(params or {})
            query.update(per_page=100, page=page)
            response = self._get(path, query)
            total = None
            if key:
                if not isinstance(response, dict) or not isinstance(response.get(key), list):
                    raise GitHubError("GitHub returned an unexpected JSON list response.")
                items = response[key]
                total = response.get("total_count")
                if total is not None and (isinstance(total, bool) or not isinstance(total, int) or total < 0):
                    raise GitHubError("GitHub returned an invalid pagination count.")
                if search_limit and total is not None and total > search_limit:
                    raise GitHubError("GitHub's search result limit was reached; use an explicit workflow run URL.")
            else:
                items = response
                if not isinstance(items, list):
                    raise GitHubError("GitHub returned an unexpected JSON list response.")
            added = 0
            for item in items:
                if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                    raise GitHubError("GitHub returned a list item without a valid ID.")
                if item["id"] not in seen:
                    seen.add(item["id"])
                    rows.append(item)
                    added += 1
            if len(items) < 100:
                if total is not None and len(rows) < total:
                    raise GitHubError("GitHub pagination changed or was incomplete; retry the request.")
                return rows
            if not added:
                raise GitHubError("GitHub pagination repeated a page; retry the request.")
            if search_limit and page * 100 >= search_limit:
                if total is not None and len(rows) >= total:
                    return rows
                raise GitHubError("GitHub's search result limit was reached; use an explicit workflow run URL.")
        raise GitHubError("GitHub pagination safety limit reached; use a narrower target or an explicit workflow run URL.")

    def get_run(self, repo, run_id):
        return self._object("/repos/{}/actions/runs/{}".format(_repo(repo), _number(run_id, "Run ID")))

    def get_attempt(self, repo, run_id, attempt):
        return self._object("/repos/{}/actions/runs/{}/attempts/{}".format(
            _repo(repo), _number(run_id, "Run ID"), _number(attempt, "Attempt")))

    def get_jobs(self, repo, run_id, attempt):
        return self._pages("/repos/{}/actions/runs/{}/attempts/{}/jobs".format(
            _repo(repo), _number(run_id, "Run ID"), _number(attempt, "Attempt")), key="jobs")

    def repo_access(self, repo):
        repo = _repo(repo)
        try:
            permissions = self._object("/repos/" + repo).get("permissions")
        except GitHubError:
            return "unknown"
        if not isinstance(permissions, dict):
            return "unknown"
        if any(permissions.get(p) is True for p in ("push", "admin", "maintain")):
            return "write"
        if permissions.get("pull") is True and permissions.get("push") is False:
            return "read"
        return "unknown"

    def pr_runs(self, repo, pr_number):
        repo = _repo(repo)
        pr_number = _number(pr_number, "Pull request number")
        pr = self._object("/repos/{}/pulls/{}".format(repo, pr_number))
        head, base = pr.get("head") or {}, pr.get("base") or {}
        sha, branch = head.get("sha"), head.get("ref")
        head_repo, base_repo = _name(head.get("repo")), _name(base.get("repo"))
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40,64}", sha):
            raise GitHubError("Pull request has no usable current head SHA; use an explicit workflow run URL.")
        if base_repo != repo.lower():
            raise GitHubError("Pull request repository does not match the requested github.com repository.")
        runs = self._pages("/repos/{}/actions/runs".format(repo), key="workflow_runs",
                           params={"head_sha": sha, "exclude_pull_requests": "false"}, search_limit=1000)
        result = []
        candidates = None
        for run in runs:
            if run.get("head_sha", "").lower() != sha.lower():
                continue
            if _name(run.get("repository")) not in (None, base_repo):
                continue
            links = run.get("pull_requests")
            if not isinstance(links, list):
                raise GitHubError("Workflow run has no valid pull request association data; use its explicit run URL.")
            if links:
                for link in links:
                    if not isinstance(link, dict) or link.get("number") != pr_number:
                        continue
                    linked_base, linked_head = link.get("base") or {}, link.get("head") or {}
                    linked_repo = linked_base.get("repo") or {}
                    # Embedded repository objects may contain only their numeric ID.
                    if linked_repo.get("id") is not None and linked_repo.get("id") != (base.get("repo") or {}).get("id"):
                        continue
                    if _name(linked_repo) not in (None, base_repo):
                        continue
                    if linked_base.get("ref") not in (None, base.get("ref")):
                        continue
                    if linked_head.get("sha", sha).lower() != sha.lower():
                        continue
                    result.append(run)
                    break
                continue
            # Empty pull_requests is common, including same-repository runs and forks.
            # SHA alone is insufficient: verify source repo, branch, PR event and
            # uniqueness against all PRs sharing that head (including closed PRs).
            if (run.get("event") not in ("pull_request", "pull_request_target")
                    or not head_repo or not branch
                    or _name(run.get("head_repository")) != head_repo
                    or run.get("head_branch") != branch
                    or _name(run.get("repository")) != base_repo):
                continue
            run_base = run.get("base_branch")
            if run_base is not None and run_base != base.get("ref"):
                continue
            if candidates is None:
                candidates = self._pages("/repos/{}/pulls".format(repo), params={
                    "state": "all", "head": head_repo.split("/")[0] + ":" + branch,
                })
            matching = []
            for candidate in candidates:
                ch, cb = candidate.get("head") or {}, candidate.get("base") or {}
                if (_name(ch.get("repo")) == head_repo and ch.get("ref") == branch
                        and ch.get("sha", "").lower() == sha.lower()
                        and _name(cb.get("repo")) == base_repo
                        and (run_base is None or cb.get("ref") == run_base)):
                    matching.append(candidate.get("number"))
            if set(matching) != {pr_number}:
                raise GitHubError("Cannot unambiguously associate current-head workflow runs with this PR; use an explicit workflow run URL.")
            result.append(run)
        return result
