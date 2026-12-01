"""Command line interface for comparing attempts of one Actions workflow run."""
import argparse
import json
import re
import sys
from urllib.parse import urlsplit

from . import __version__
from .compare import compare
from .github import GitHub, GitHubError
from .render import markdown, plain


REPOSITORY = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+"
NUMBER = r"[1-9][0-9]*"
FAILED = {"failure", "timed_out", "startup_failure", "cancelled", "action_required"}


def positive(value):
    if not re.fullmatch(NUMBER, str(value)):
        raise ValueError("Expected a positive integer.")
    return int(value)


def parse_target(value, repository):
    if repository and (not re.fullmatch(REPOSITORY, repository) or repository.split("/")[1] in (".", "..")):
        raise ValueError("Use OWNER/REPO with --repo.")
    if re.fullmatch(NUMBER, value):
        if not repository:
            raise ValueError("A numeric run ID needs --repo OWNER/REPO.")
        return repository, "run", int(value), None
    url = urlsplit(value)
    if url.scheme != "https" or url.netloc.lower() != "github.com":
        raise ValueError("Use an https://github.com pull request or workflow run URL.")
    path = url.path.rstrip("/")
    run = re.fullmatch(r"/(" + REPOSITORY + r")/actions/runs/(" + NUMBER + r")(?:/attempts/(" + NUMBER + r"))?", path)
    pr = re.fullmatch(r"/(" + REPOSITORY + r")/pull/(" + NUMBER + r")(?:/checks)?", path)
    match = run or pr
    if not match:
        raise ValueError("Expected /OWNER/REPO/actions/runs/ID or /OWNER/REPO/pull/NUMBER.")
    repo = match[1]
    if repo.split("/")[1] in (".", "..") or (repository and repository.casefold() != repo.casefold()):
        raise ValueError("Repository in URL is invalid or differs from --repo.")
    return repo, "run" if run else "pr", int(match[2]), int(run[3]) if run and run[3] else None


def run_url(repo, run_id):
    return f"https://github.com/{repo}/actions/runs/{positive(run_id)}"


def candidate(repo, run):
    return {"id": positive(run.get("id")), "name": run.get("name") or "Workflow",
            "attempt": positive(run.get("run_attempt")), "status": run.get("status"),
            "conclusion": run.get("conclusion"), "url": run_url(repo, run["id"])}


def guidance(api, repo, url):
    access = api.repo_access(repo)
    if access == "write":
        return "If a retry would help diagnose this result, review the failed jobs and the rerun options on the workflow run."
    return (f"Copy for a maintainer: Could you review {url} and rerun the affected jobs if appropriate? "
            "I can compare the recorded attempts on the same commit.")


def report(api, args):
    repo, target_kind, target_id, pinned = parse_target(args.target, args.repo)
    to = args.to_attempt
    if pinned and to and pinned != to:
        raise ValueError("--to-attempt conflicts with the attempt in the URL.")
    to = pinned or to
    if args.from_attempt and to and args.from_attempt >= to:
        raise ValueError("--from-attempt must be earlier than --to-attempt.")
    if target_kind == "pr":
        runs = api.pr_runs(repo, target_id)
        candidates = sorted((candidate(repo, r) for r in runs), key=lambda r: r["id"])
        required = to or max(2, (args.from_attempt or 1) + 1)
        eligible = [r for r in candidates if r["attempt"] >= required]
        if not candidates:
            return {"schema_version": 1, "kind": "no_comparison", "repository": repo, "candidates": [],
                    "message": "No workflow run could be associated with this PR's current head. Open a specific workflow run URL to inspect it."}
        if len(eligible) == 1:
            run_id = eligible[0]["id"]
        elif len(candidates) == 1:
            run_id = candidates[0]["id"]
        else:
            return {"schema_version": 1, "kind": "choose_run", "repository": repo, "candidates": eligible or candidates,
                    "message": "Choose a workflow run below and pass its URL to gh retry-diff. Each run has its own attempt history."}
    else:
        run_id = target_id
    latest = api.get_run(repo, run_id)
    if positive(latest.get("id")) != run_id:
        raise ValueError("GitHub returned a different workflow run.")
    last = positive(latest.get("run_attempt"))
    after_n = to or last
    if after_n > last:
        raise ValueError(f"Run {run_id} has {last} recorded attempt(s).")
    before_n = args.from_attempt or after_n - 1
    if args.from_attempt and before_n >= after_n:
        raise ValueError("--from-attempt must be earlier than the selected attempt.")
    url = run_url(repo, run_id)
    if after_n == 1:
        selected = latest if last == 1 else api.get_attempt(repo, run_id, 1)
        result = {"schema_version": 1, "kind": "no_comparison", "repository": repo,
                  "message": "Attempt 1 has no earlier attempt to compare.", "run": candidate(repo, selected),
                  "head_sha": selected.get("head_sha")}
        if last == 1 and selected.get("status") == "completed" and selected.get("conclusion") in FAILED:
            result["guidance"] = guidance(api, repo, url)
        return result
    before = api.get_attempt(repo, run_id, before_n)
    after = api.get_attempt(repo, run_id, after_n)
    for attempt, expected in ((before, before_n), (after, after_n)):
        if attempt.get("id") != run_id or attempt.get("run_attempt") != expected:
            raise ValueError("GitHub returned a different run or attempt than requested.")
    result = compare(before, after, api.get_jobs(repo, run_id, before_n), api.get_jobs(repo, run_id, after_n))
    result.update(kind="comparison", repository=repo)
    result["run"].update(before_url=f"{url}/attempts/{before_n}", after_url=f"{url}/attempts/{after_n}")
    if after_n == last and after.get("status") == "completed" and after.get("conclusion") in FAILED:
        result["guidance"] = guidance(api, repo, url)
    return result


def main(argv=None, github=None):
    parser = argparse.ArgumentParser(prog="gh retry-diff", description=__doc__)
    parser.add_argument("target", help="github.com workflow run URL, pull request URL, or numeric run ID")
    parser.add_argument("-R", "--repo", help="OWNER/REPO (required for a numeric run ID)")
    parser.add_argument("--from-attempt", type=positive, metavar="N", help="earlier attempt (default: preceding attempt)")
    parser.add_argument("--to-attempt", type=positive, metavar="N", help="later attempt (default: latest, or the URL's attempt)")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON (schema version 1)")
    parser.add_argument("--all-jobs", action="store_true", help="include unchanged and retained jobs in Markdown")
    parser.add_argument("--version", action="version", version="gh retry-diff " + __version__)
    args = parser.parse_args(argv)
    try:
        result = report(github if github is not None else GitHub(), args)
        print(json.dumps(result, indent=2, ensure_ascii=True) if args.json else markdown(result, args.all_jobs))
    except (ValueError, GitHubError) as exc:
        print("gh retry-diff: " + plain(str(exc)), file=sys.stderr)
        return 2
    return 0
