# agent-workflows

Reusable GitHub workflows for a pull request process where coding agents implement, verify, review and grade changes. None of them runs a model: they do the mechanical part of the line, so agents and people never repeat it by hand.

| Workflow | What it does | Triggered by |
| --- | --- | --- |
| [`zones.yml`](.github/workflows/zones.yml) | Labels the PR with the sensitive zones and UI it touches; marks dependency updates and docs-only PRs as exempt | `pull_request` |
| [`carry.yml`](.github/workflows/carry.yml) | Carries process statuses to a new commit after a clean rebase, or `verify` after a round with no code or UI change | `workflow_run` of CI |
| [`low-risk-merge.yml`](.github/workflows/low-risk-merge.yml) | Squash-merges PRs graded low risk, once the project turns its lane on | `status`, `workflow_run` |
| [`agents-block.yml`](.github/workflows/agents-block.yml) | Keeps the `## Agents` section of the PR body up to date from marked comments and statuses | `issue_comment`, `pull_request_review`, `status` |

## Use it in a project

1. Add `.agents/process.json` to the project (below).
2. Copy the caller files from [`examples/`](examples/) into the project's `.github/workflows/`. In `agent-carry.yml` and `agent-low-risk-merge.yml`, list the project's CI workflows by their `name:`.
3. Add `agent-low-risk-merge.yml` only when you turn the lane on: until then every run would end without merging.

Callers pin a major version (`@v1`). Each workflow checks out its own scripts at the ref in its `workflows-ref` input, which defaults to `v1`; when you pin anything else, pass the same ref there.

## Project data: `.agents/process.json`

Read from the PR's base branch (the default branch for the merge), so a PR cannot change the rules it is judged by.

```json
{
  "version": 1,
  "uiFiles": ["src/routes/**", "src/components/**", "src/**/*.css"],
  "sensitiveZones": {
    "money": [],
    "access": ["src/server/auth/**"],
    "migrations": ["migrations/"]
  },
  "docsFiles": [],
  "lowRiskLane": false
}
```

| Field | Used by | Meaning |
| --- | --- | --- |
| `uiFiles` | zones, carry | Globs whose change the owner must see on screen |
| `codeFiles` | carry | Optional. Globs whose change needs a new verifier walk. Default: `src/**` except `*.test.*`, `*.spec.*`, `__tests__/` and `__mocks__/` |
| `sensitiveZones` | zones | Globs per zone: `money`, `access`, `migrations`. An empty list means the project has none |
| `docsFiles` | zones | Optional. Globs added to the default docs list |
| `lowRiskLane` | low-risk merge | Nothing merges unless it is `true` |

Globs use gitignore syntax: `**`, `*`, `?`, `[...]`, a trailing `/` for folders, a slash anywhere else to anchor at the root, `\` to escape and `!` to negate. One difference from `.gitignore`: the last pattern that matches a file decides, even when an earlier one matched a folder above it, so `src/components/**` followed by `!src/**/*.test.tsx` leaves out tests at any depth.

A project without `.agents/process.json` is left alone.

## Statuses and labels

The process uses these commit statuses. Agents set them; these workflows read them and, in the cases below, set them.

| Context | Set by | Meaning |
| --- | --- | --- |
| `verify` | The verifier | Every acceptance criterion proven on this commit |
| `review/spec`, `review/design` | The reviewers | `success` approves this commit, `failure` asks for changes |
| `review/interrogate` | The interrogator | Only on PRs that touch a sensitive zone |
| `risk` | The risk grader | `success` once graded; the description starts with the grade: `low`, `medium` or `high` |

Labels set by `zones.yml`, created on first use:

| Label | When |
| --- | --- |
| `zone:money`, `zone:access`, `zone:migrations` | A code change in that zone |
| `zone:ui` | A change in `uiFiles` |
| `exempt` | A dependency update, a docs-only PR or the owner's `owner-exempt` |

Labels change only when the result changes.

### Zones

A file counts toward a zone only when it changes code. Docs files never count, and neither does a modified file whose changed lines are all comments or blank lines in a language the script knows (C-style, `#`-style and SQL comments). A new, deleted, renamed or binary file always counts.

### Exempt pull requests

- **Dependency update**: opened by `dependabot[bot]` and every commit is the bot's (merge commits that bring in the base branch are allowed).
- **Docs only**: every changed file matches the docs list: `*.md`, `*.mdx`, `docs/**`, `LICENSE*`, `.github/ISSUE_TEMPLATE/**`, `.github/PULL_REQUEST_TEMPLATE*`, plus `docsFiles`. Agent instructions are never docs: `AGENTS.md`, `CLAUDE.md`, `docs/agents/**`, `.agents/**`, `.claude/**`.

- **Owner override**: the repo owner adds the `owner-exempt` label. It covers the commit they saw: the next push removes the label and comments, and the agents run again unless the owner adds it back.

An exempt PR gets the `exempt` label and `verify`, `review/spec`, `review/design` and `risk` set to `success` with the description `exempt: dependency update`, `exempt: docs only` or `exempt: owner override`, so a ruleset that requires them still lets it merge after CI. Nobody needs to bypass the ruleset. When a PR stops being exempt (the owner removes `owner-exempt`), those statuses go back to `pending` on the head commit.

### Carry

Runs when a workflow listed in the caller finishes, and acts only when every check run on the PR's head commit is green.

- **Clean rebase**: the last force push replaced commit A with the head, and the PR's own change (its diff against the base, compared with `git patch-id --stable`) is identical. In a stack, A's change is measured from the closest commit of the branch it was built on, so it also carries when that branch merged or was rebased. Every process status A had and the head lacks is copied, described as `carried from <sha>: clean rebase`.
- **Round without code**: a normal push after commit A, the latest commit with a `verify` or `review/spec` status. When A had `verify` in `success`, and `review/spec` in `success` if A has one, and the commits since A touch no `uiFiles` and no `codeFiles`, `verify` is copied. A reviewed A gives `carried from <sha>: design-only round, e2e green`; an A verified but not yet reviewed (a fix for a CI or Bugbot finding on the verifier's flow, pushed before the first review) gives `carried from <sha>: test-only round before review, e2e green`. The reviews run again on the new commit.

Anything else carries nothing: the agents run again.

### Low-risk merge

On every run it checks each open PR against the default branch and merges (squash, pinned to the head commit) only when all of these hold:

- `lowRiskLane` is `true`.
- The PR is not a draft and has no `zone:*` or `exempt` label.
- Every check run on the head commit is green.
- `verify`, `review/spec`, `review/design` and `risk` are `success`, and `review/interrogate`, when present, too.
- The `risk` description starts with `low`.

### Agents block

Agents mark every comment they post with a first line like:

```md
> [!NOTE]
> 🤖 **Model name (effort), role, on behalf of owner**
```

The workflow reads those marks from PR comments and reviews. Rows already in the `## Agents` table stay as written; a role and model that has no row yet gets one, linking to its first comment. Under the table it rewrites one summary line, after an HTML comment marker: review rounds (commits with a review of their own), then each process status on the head commit with its description. A PR without an `## Agents` section gets one at the end of its body.

## Limits

- Statuses and labels set with `GITHUB_TOKEN` do not start other workflows. That is why the merge listens to `workflow_run` of the carry too, and why a merge made with `GITHUB_TOKEN` starts no workflow on the merge commit; pass `merge_token` to change that.
- Dependabot runs get a read-only token unless the caller grants permissions, as the examples do. PRs from forks get a read-only token: zones cannot label them.
- `carry` looks at the last 100 commits of a PR; a diff too large for the GitHub API carries nothing.

## License

[MIT](LICENSE)
