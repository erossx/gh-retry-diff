"""Markdown rendering for the terminal and pull request discussions."""
from collections import Counter
import html
import re
import unicodedata


LABELS = {
    "fail_to_pass": "Failed → passed", "fail_to_fail": "Failed twice",
    "pass_to_fail": "Passed → failed", "pass_to_pass": "Both passed",
    "new": "Only in later attempt", "omitted": "Only in earlier attempt",
    "ambiguous": "Duplicate job name", "incomplete": "Pending",
    "not_tested": "Other outcomes", "historical": "Earlier result retained",
}


def plain(value):
    """Strip control characters, including terminal escapes and bidi overrides."""
    return " ".join("".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c
                            for c in str(value)).split())


def field(value):
    clean = plain(value)
    # Common names stay legible in raw Markdown. HTML handles pipe characters
    # inside tables, which have precedence over Markdown code spans.
    if "|" in clean or not clean:
        return "<code>" + html.escape(clean).replace("|", "&#124;") + "</code>"
    tick = "`"
    fence = tick * (1 + max((len(s) for s in re.findall(tick + "+", clean)), default=0))
    pad = " " if clean.startswith(tick) or clean.endswith(tick) else ""
    return fence + pad + clean + pad + fence


def evidence(items, url):
    if not items:
        return "Unobserved"
    parts = []
    for item in items:
        state = item["conclusion"] or item["status"] or "unknown"
        label = "[" + field(state) + "](" + url + "/job/" + str(item["id"]) + ")"
        if item["historical"]:
            label += " (carried forward)"
        if item["steps_unknown"]:
            label += " (steps unavailable)"
        elif item["no_steps_recorded"] and state != "skipped":
            label += " (0 recorded steps)"
        if state in ("failure", "timed_out", "startup_failure"):
            for step in item["failed_steps"]:
                label += " · " + field(step.get("name") or "unnamed step")
        parts.append(label)
    return ", ".join(parts)


def outcome(items):
    return items[0]["conclusion"] if len(items) == 1 else None


def job_row(job, url):
    details = [LABELS[job["classification"]]]
    for step in job.get("step_changes", []):
        old, new = step["before"], step["after"]
        details.append("{}: {} → {}".format(field(step["name"]), field(old or "unobserved"),
                                              field(new or "unobserved")))
    return "| {} | {} | {} | {} |".format(field(job["name"]), evidence(job["before"], url),
                                          evidence(job["after"], url), "<br>".join(details))


def comparison(result, all_jobs):
    run = result["run"]
    url = f"https://github.com/{result['repository']}/actions/runs/{run['id']}"
    before, after = run["before_attempt"], run["after_attempt"]
    old_state = run["before_conclusion"] or run["before_status"] or "unknown"
    new_state = run["after_conclusion"] or run["after_status"] or "unknown"
    lines = [f"## Retry diff · {result['repository']} · run {run['id']}", "",
             f"[Attempt {before}]({run['before_url']}) {field(old_state)} → "
             f"[Attempt {after}]({run['after_url']}) {field(new_state)}",
             "", f"Commit {field(run['head_sha'])}", "",
             " · ".join(f"{LABELS[k]}: {n}" for k, n in result["summary"].items() if n)
             or "No jobs recorded."]
    prominent, other = [], []
    for job in result["jobs"]:
        before_outcome, after_outcome = outcome(job["before"]), outcome(job["after"])
        quiet = (before_outcome == after_outcome and after_outcome in ("success", "skipped")
                 and job["classification"] in ("pass_to_pass", "not_tested", "historical")
                 and not job["step_changes"])
        (other if quiet else prominent).append(job)
    header = [f"| Job | Attempt {before} | Attempt {after} | Evidence |", "| --- | --- | --- | --- |"]
    if prominent:
        lines.extend([""] + header + [job_row(job, url) for job in prominent])
    if other and all_jobs:
        lines.extend(["", "Other recorded outcomes", ""] + header + [job_row(job, url) for job in other])
    elif other:
        outcomes = Counter(outcome(job["after"]) or "unknown" for job in other)
        counts = ", ".join(f"{count} {field(label)}" for label, count in sorted(outcomes.items()))
        lines.extend(["", f"{len(other)} additional job rows ({counts}). Use --all-jobs to show their links."])
    for warning in result["warnings"]:
        lines.extend(["", warning])
    return lines


def markdown(result, all_jobs=False):
    if result["kind"] == "comparison":
        lines = comparison(result, all_jobs)
    else:
        lines = [result["message"]]
        items = result.get("candidates") or ([result["run"]] if "run" in result else [])
        for item in items:
            lines.extend(["", f"- {field(item['name'])} · [Run {item['id']}]({item['url']}) · "
                          f"attempt {item['attempt']} · {field(item['conclusion'] or item['status'] or 'unknown')}"])
        if result.get("head_sha"):
            lines.extend(["", "Commit " + field(result["head_sha"])])
    if "guidance" in result:
        lines.extend(["", result["guidance"]])
    return "\n".join(lines)
