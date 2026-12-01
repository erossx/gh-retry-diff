"""Conservative, offline comparison of GitHub Actions run attempts.

An attempt number or a new job ID alone does not establish fresh execution:
GitHub can carry earlier results into a partial rerun. Attempt metadata and
timestamps identify historical evidence where possible; outcome comparisons
describe recorded job conclusions and do not prove that a test ran. Job names
are matched exactly, including matrix suffixes.
"""

from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List


FAILURES = frozenset(("failure", "timed_out", "startup_failure"))
CLASSIFICATIONS = (
    "fail_to_pass", "fail_to_fail", "pass_to_fail", "pass_to_pass",
    "new", "omitted", "ambiguous", "incomplete", "not_tested", "historical",
)


def _positive_integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("{} must be a positive integer".format(label))
    return value


def _run_metadata(run: Dict[str, Any], label: str) -> Dict[str, Any]:
    if not isinstance(run, dict):
        raise ValueError("{} must be an object".format(label))
    result = {
        key: _positive_integer(run.get(key), "{}.{}".format(label, key))
        for key in ("id", "workflow_id", "run_attempt")
    }
    sha = run.get("head_sha")
    if not isinstance(sha, str) or not sha.strip():
        raise ValueError("{}.head_sha is required".format(label))
    result["head_sha"] = sha
    result["status"] = run.get("status")
    result["conclusion"] = run.get("conclusion")
    result["html_url"] = run.get("html_url")
    result["run_started_at"] = run.get("run_started_at")
    result["completed"] = run.get("status") == "completed" and bool(run.get("conclusion"))
    return result


def _job_evidence(jobs: List[Dict[str, Any]], run: Dict[str, Any], label: str) -> Dict[str, List[Dict[str, Any]]]:
    if not isinstance(jobs, list):
        raise ValueError("{} must be a list".format(label))
    grouped = defaultdict(list)
    seen = set()
    for raw in jobs:
        if not isinstance(raw, dict):
            raise ValueError("{} contains a non-object job".format(label))
        job_id = _positive_integer(raw.get("id"), label + ".job.id")
        if job_id in seen:
            raise ValueError("{} repeats job id {}; evidence may contain duplicated pages".format(label, job_id))
        seen.add(job_id)
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("{} job {} has no name".format(label, job_id))
        if _positive_integer(raw.get("run_id"), label + ".job.run_id") != run["id"]:
            raise ValueError("{} job {} belongs to a different run".format(label, job_id))
        attempt = _positive_integer(raw.get("run_attempt"), label + ".job.run_attempt")
        if attempt > run["run_attempt"]:
            raise ValueError("{} job {} belongs to a later attempt".format(label, job_id))
        for key in ("head_sha", "workflow_id"):
            if raw.get(key) is not None and raw[key] != run[key]:
                raise ValueError("{} job {} has a different {}".format(label, job_id, key))
        steps = raw.get("steps")
        steps_unknown = steps is None
        if steps is None:
            steps = []
        if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
            raise ValueError("{} job {} has invalid steps".format(label, job_id))
        failed_steps = [
            {key: step.get(key) for key in ("number", "name", "status", "conclusion")}
            for step in steps if step.get("conclusion") in ("failure", "timed_out")
        ]
        status, conclusion = raw.get("status"), raw.get("conclusion")
        if status is not None and not isinstance(status, str):
            raise ValueError("{} job {} has invalid status".format(label, job_id))
        if conclusion is not None and not isinstance(conclusion, str):
            raise ValueError("{} job {} has invalid conclusion".format(label, job_id))
        completed = status == "completed" and bool(conclusion)
        if not completed:
            kind = "incomplete"
        elif conclusion in FAILURES:
            kind = "step_failure" if failed_steps else "job_failure_without_failed_steps"
        elif conclusion == "success":
            kind = "successful_job"
        else:
            kind = "non_test_outcome"
        grouped[name].append({
            "id": job_id, "name": name, "run_id": run["id"],
            "run_attempt": attempt, "requested_attempt": run["run_attempt"],
            "status": status, "conclusion": conclusion, "html_url": raw.get("html_url"),
            "runner_name": raw.get("runner_name"), "failed_steps": failed_steps,
            "runner_id": raw.get("runner_id"),
            "started_at": raw.get("started_at"), "completed_at": raw.get("completed_at"),
            "steps": [{key: step.get(key) for key in ("number", "name", "status", "conclusion")} for step in steps],
            "step_count": len(steps), "no_steps_recorded": not steps,
            "steps_unknown": steps_unknown, "completed": completed,
            "historical": attempt < run["run_attempt"], "evidence_kind": kind,
            "historical_reason": "earlier_run_attempt" if attempt < run["run_attempt"] else None,
        })
    for values in grouped.values():
        values.sort(key=lambda job: job["id"])
    return grouped


def _timestamp(value: Any):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.timestamp() <= 0:
            return None
        return parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _mark_carried_results(old_jobs, new_jobs, old_run, new_run):
    """GitHub may copy job results while assigning a new ID and run_attempt."""
    old_start = _timestamp(old_run["run_started_at"])
    new_start = _timestamp(new_run["run_started_at"])
    # The baseline can itself be a partial rerun. A job completed before that
    # retry started cannot establish an execution within the baseline attempt.
    if old_run["run_attempt"] > 1 and old_start is not None:
        for jobs in old_jobs.values():
            for job in jobs:
                completed = _timestamp(job["completed_at"])
                if not job["historical"] and completed is not None and completed < old_start:
                    job["historical"] = True
                    job["historical_reason"] = "completed_before_attempt_started"
    # Some API responses repeat the original run start for every attempt. Only
    # use this boundary when the two attempt starts actually advance.
    reliable_boundary = old_start is not None and new_start is not None and new_start > old_start
    for name, jobs in new_jobs.items():
        for job in jobs:
            completed = _timestamp(job["completed_at"])
            if not job["historical"] and reliable_boundary and completed is not None and completed < new_start:
                job["historical"] = True
                job["historical_reason"] = "completed_before_attempt_started"
        if len(jobs) != 1 or len(old_jobs.get(name, [])) != 1:
            continue
        old, new = old_jobs[name][0], jobs[0]
        old_times = (_timestamp(old["started_at"]), _timestamp(old["completed_at"]))
        new_times = (_timestamp(new["started_at"]), _timestamp(new["completed_at"]))
        same_execution_times = all(old_times) and old_times == new_times and old_times[0] <= old_times[1]
        old_runner, new_runner = old["runner_id"], new["runner_id"]
        runner_conflict = bool(old_runner and new_runner and old_runner != new_runner)
        if same_execution_times and not runner_conflict and not new["historical"]:
            new["historical"] = True
            new["historical_reason"] = "unchanged_execution_timestamps"


def _step_changes(before, after):
    if len(before) != 1 or len(after) != 1 or before[0]["historical"] or after[0]["historical"]:
        return []
    sides = []
    for job in (before[0], after[0]):
        steps = defaultdict(list)
        for step in job["steps"]:
            number, name = step["number"], step["name"]
            if isinstance(number, int) and not isinstance(number, bool) and number > 0 and isinstance(name, str) and name:
                steps[(number, name)].append(step["conclusion"])
        sides.append(steps)
    old, new = sides
    changes = []
    for number, name in sorted(set(old) | set(new)):
        key = (number, name)
        if len(old.get(key, [])) > 1 or len(new.get(key, [])) > 1:
            continue
        old_value, new_value = old.get(key, [None])[0], new.get(key, [None])[0]
        if old_value != new_value:
            changes.append({"number": number, "name": name, "before": old_value, "after": new_value})
    return changes


def _classify(before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> tuple:
    if len(before) > 1 or len(after) > 1:
        return "ambiguous", "Duplicate exact job names cannot be paired reliably."
    if not before:
        return "new", "No matching job was observed in the earlier attempt; this is not a failure-to-success transition."
    if not after:
        return "omitted", "No matching job was observed in the later attempt; omission is not success or proof of execution."
    old, new = before[0], after[0]
    if old["historical"] or new["historical"]:
        return "historical", "At least one result contains evidence of an earlier execution; no fresh retry transition can be established."
    if not old["completed"] or not new["completed"]:
        return "incomplete", "At least one job has no terminal conclusion; its final outcome is unknown."
    old_failed, new_failed = old["conclusion"] in FAILURES, new["conclusion"] in FAILURES
    if old_failed and new["conclusion"] == "success":
        return "fail_to_pass", "Recorded job conclusions changed from failure to success; this alone does not establish fresh test execution, test flakiness, or a root cause."
    if old_failed and new_failed:
        return "fail_to_fail", "Both recorded job conclusions indicate failure; fresh execution and identical root causes are not established by conclusions alone."
    if old["conclusion"] == "success" and new_failed:
        return "pass_to_fail", "Recorded job conclusions changed from success to failure; conclusions alone do not establish fresh test execution."
    if old["conclusion"] == "success" and new["conclusion"] == "success":
        return "pass_to_pass", "Both recorded job conclusions indicate success; fresh execution and test execution are not inferred from these conclusions."
    return "not_tested", "At least one job has a conclusion such as skipped or cancelled, so this pair has no comparable pass/fail transition. This does not imply that neither job ran tests; any recorded failed steps remain evidence."


def compare(before: dict, after: dict, before_jobs: list, after_jobs: list) -> dict:
    """Return a deterministic JSON-compatible report without modifying inputs.

    ``before`` and ``after`` are raw REST run-attempt objects. Job lists must
    include every fetched page. Invalid or contradictory identity metadata raises
    ``ValueError``. Earlier-attempt jobs are retained and visibly marked instead
    of being mistaken for fresh results of a partial rerun.

    URLs are preserved as untrusted source fields. Renderers should construct
    canonical links from the requested repository and these numeric IDs.
    """
    old_run, new_run = _run_metadata(before, "before"), _run_metadata(after, "after")
    for key in ("id", "workflow_id", "head_sha"):
        if old_run[key] != new_run[key]:
            raise ValueError("Cannot compare attempts with different {}".format(key))
    if new_run["run_attempt"] <= old_run["run_attempt"]:
        raise ValueError("after.run_attempt must be greater than before.run_attempt")
    old_repo = (before.get("repository") or {}).get("full_name")
    new_repo = (after.get("repository") or {}).get("full_name")
    if old_repo and new_repo and old_repo.casefold() != new_repo.casefold():
        raise ValueError("Cannot compare attempts from different repositories")
    old_jobs = _job_evidence(before_jobs, old_run, "before_jobs")
    new_jobs = _job_evidence(after_jobs, new_run, "after_jobs")
    _mark_carried_results(old_jobs, new_jobs, old_run, new_run)
    old_ids = {job["id"]: job for values in old_jobs.values() for job in values}
    for values in new_jobs.values():
        for job in values:
            previous = old_ids.get(job["id"])
            if previous and (previous["run_attempt"] != job["run_attempt"] or previous["name"] != job["name"]):
                raise ValueError("Job id {} has contradictory identity across attempts".format(job["id"]))
    entries = []
    warnings = []
    if not old_run["completed"] or not new_run["completed"]:
        warnings.append("At least one run attempt is incomplete; additional jobs or outcomes may still appear.")
    if not before_jobs or not after_jobs:
        warnings.append("At least one attempt has no job records; no execution or passing-test inference is possible for that attempt.")
    for name in sorted(set(old_jobs) | set(new_jobs)):
        old, new = old_jobs.get(name, []), new_jobs.get(name, [])
        classification, note = _classify(old, new)
        entries.append({"name": name, "classification": classification, "before": old, "after": new,
                        "note": note, "step_changes": _step_changes(old, new)})
    all_jobs = [job for entry in entries for side in ("before", "after") for job in entry[side]]
    if any(job["historical"] for job in all_jobs):
        warnings.append("Historical job results are present. They do not prove execution during the requested attempt.")
    if any(job["no_steps_recorded"] and not (job["completed"] and job["conclusion"] == "skipped") for job in all_jobs):
        warnings.append("Some jobs have no recorded steps. Step execution and the cause are unknown; this alone does not prove an infrastructure failure.")
    counts = Counter(entry["classification"] for entry in entries)
    return {
        "schema_version": 1,
        "run": {
            "id": old_run["id"], "workflow_id": old_run["workflow_id"], "head_sha": old_run["head_sha"],
            "before_attempt": old_run["run_attempt"], "after_attempt": new_run["run_attempt"],
            "before_url": old_run["html_url"], "after_url": new_run["html_url"],
            "before_status": old_run["status"], "after_status": new_run["status"],
            "before_conclusion": old_run["conclusion"], "after_conclusion": new_run["conclusion"],
            "before_completed": old_run["completed"], "after_completed": new_run["completed"],
        },
        "summary": {key: counts[key] for key in CLASSIFICATIONS},
        "jobs": entries, "warnings": warnings,
    }
