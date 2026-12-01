# gh-retry-diff

Find the job and step that changed when someone reran GitHub Actions on the same commit. Give `gh retry-diff` a pull request or workflow run URL to get a Markdown report with links to both attempts. It uses your GitHub CLI session to read run metadata on github.com.

In Hindsight PR #6973, GitHub listed 96 jobs in each attempt. The report surfaced **one failure that turned green**. The other 95 rows carried forward three successes and 92 skips. [Pull request](https://github.com/vectorize-io/hindsight/pull/6973)

| Job | Step | Attempt 1 | Attempt 2 |
| --- | --- | --- | --- |
| `test-coding-agents` | Unit tests | [failure](https://github.com/vectorize-io/hindsight/actions/runs/45976385225/job/140429289290) | [success](https://github.com/vectorize-io/hindsight/actions/runs/45976385225/job/140432414811) |
| `test-coding-agents` | Build | skipped | success |

## Try it

Install [GitHub CLI](https://cli.github.com/) and Python 3.9 or later. Sign in with `gh auth login --hostname github.com` if needed. The extension uses only the Python standard library.

```sh
gh extension install erossx/gh-retry-diff
gh retry-diff https://github.com/vectorize-io/hindsight/pull/6973
```

By default, the command compares the latest attempt to the one immediately before it. A run URL ending in `/attempts/2` pins the later attempt to 2. You can also pass a numeric run ID with its repository.

```sh
gh retry-diff 45976385225 -R vectorize-io/hindsight --from-attempt 1 --to-attempt 2
gh retry-diff 45976385225 -R vectorize-io/hindsight --all-jobs
gh retry-diff 45976385225 -R vectorize-io/hindsight --json > report.json
```

A PR URL looks up runs associated with its current head. If several workflow runs qualify, the command lists their URLs so you can choose one. Use an explicit run URL for older commits or ambiguous PR associations. For private repositories, your credentials need access to the repository and permission to read Actions metadata.

## Read the evidence

The Markdown report puts changed and unresolved jobs first, including failures after a carried-forward success. Each carried result is marked beside its job link. `--all-jobs` also shows links for unchanged successes, skips and retained results. The JSON report always includes all rows. The tool only reads metadata. You decide whether to share a report or request another run.

- **Failure then success.** The job name, commit SHA, and workflow run match across attempts. Open the failed step to investigate the cause. A single transition can have several explanations.
- **Cancelled with zero recorded steps.** In Kora, a macOS job was cancelled with an empty step list and later succeeded with 10 steps. The report preserves both observations. The cancellation’s cause requires separate evidence. [Earlier job](https://github.com/realkarych/kora/actions/runs/42268398633/job/128067000235) · [Later job](https://github.com/realkarych/kora/actions/runs/42268398633/job/128093797148)
- **Carried results.** A partial retry can assign a new job ID while preserving earlier execution times. The report identifies earlier-attempt metadata and matching execution timestamps where available.
- **Missing or duplicate jobs.** Jobs are paired by exact name, including matrix suffixes. Omitted jobs stay unobserved. Duplicate names stay unpaired, with links to each candidate.

## Use the JSON output

Schema version 1 has three report kinds.

| `kind` | Contents |
| --- | --- |
| `comparison` | Run identity, shared SHA, attempt links, classification counts, job records, step changes, and warnings. |
| `choose_run` | Candidate workflow runs with IDs, names, attempt numbers, and URLs. |
| `no_comparison` | A single selected attempt, or no identifiable workflow on the PR’s current head. |

Each compared job has `before` and `after` arrays of evidence and a `classification`. The outcome classes are `fail_to_pass`, `fail_to_fail`, `pass_to_fail` and `pass_to_pass`. Other classes are `new`, `omitted`, `ambiguous`, `historical`, `incomplete` and `not_tested`. The latter groups outcomes such as cancellation and skipping. Inspect `conclusion`, `steps`, and `step_changes` for detail. Counts refer to jobs.

Exit code **0** means the command produced a report, including a selection list or a report of failing jobs. Exit code **2** means invalid input, a GitHub API error, or inconsistent evidence. Errors go to stderr.

## Update or develop locally

```sh
gh extension upgrade retry-diff
```

To work on the extension from a checkout, run the following in the repository root.

```sh
gh extension install .
python3 -m unittest discover -s tests -v
```

[MIT license](LICENSE) · [한국어 사용 안내](사용%20안내.txt)
