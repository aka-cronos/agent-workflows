"""Status carry: move process statuses to a new commit when the new commit
does not need them run again.

- Clean rebase: the pull request's own change is identical before and after
  (`git patch-id`), so every process status carries over. In a stack, the
  change before is measured from the branch the pull request was built on.
- Round without code: the latest earlier commit with `verify` or
  `review/spec` had `verify` in success (and `review/spec` in success when it
  was reviewed), and the commits since touched no UI file and no code file
  (`codeFiles`, by default everything under `src/` except tests), so `verify`
  carries over. That covers a design-only review round and a test-only fix
  pushed after verify, before the first review. The new commit's reviews
  still run again.

Both need every check on the new commit green first, e2e included."""

from __future__ import annotations

import subprocess
from typing import Iterator
from urllib.parse import quote

from common import (
    PROCESS_STATUSES, api, api_list, checks_state, env, graphql, latest_statuses,
    load_process, log, match_paths, open_prs_for_sha, set_status, summary,
)

HISTORY_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      timelineItems(itemTypes: [HEAD_REF_FORCE_PUSHED_EVENT], last: 100) {
        nodes { ... on HeadRefForcePushedEvent { beforeCommit { oid } afterCommit { oid } } }
      }
      baseChanges: timelineItems(
        itemTypes: [BASE_REF_CHANGED_EVENT, AUTOMATIC_BASE_CHANGE_SUCCEEDED_EVENT], last: 1
      ) {
        nodes {
          ... on BaseRefChangedEvent { previousRefName }
          ... on AutomaticBaseChangeSucceededEvent { previousRefName: oldBase }
        }
      }
      commits(last: 100) { nodes { commit { oid } } }
    }
  }
}
"""
LOOKBACK = 30
# Code whose change needs a new verifier walk, when the project sets no `codeFiles`.
CODE_DEFAULTS = ["src/**", "!*.test.*", "!*.spec.*", "!__tests__/", "!__mocks__/"]


def patch_id(diff: str) -> str | None:
    """Stable patch id of a whole diff; None for an empty diff."""
    if not diff.strip():
        return None
    result = subprocess.run(["git", "patch-id", "--stable"], input=diff,
                            capture_output=True, text=True, check=True)
    ids = [line.split()[0] for line in result.stdout.splitlines() if line.strip()]
    return ids[0] if len(ids) == 1 else None


def statuses_to_carry(previous: dict[str, dict], current: dict[str, dict],
                      contexts=PROCESS_STATUSES) -> list[dict]:
    """Statuses the previous commit has and the new one lacks."""
    return [previous[c] for c in contexts if c in previous and c not in current]


def needs_new_walk(process: dict, files: list[str]) -> bool:
    """True when the round changed a UI file or a code file."""
    code = process.get("codeFiles")
    return bool(match_paths(process.get("uiFiles") or [], files)
                or match_paths(CODE_DEFAULTS if code is None else code, files))


def carry_anchor(earlier: list[str], statuses_of) -> tuple[str, dict[str, dict]] | None:
    """The latest of `earlier` (oldest first) with a `verify` or `review/spec`
    status, and its statuses; None when no commit has either."""
    for previous_sha in reversed(earlier):
        previous = statuses_of(previous_sha)
        if "verify" in previous or "review/spec" in previous:
            return previous_sha, previous
    return None


def verify_carries(previous: dict[str, dict], current: dict[str, dict],
                   walk_needed: bool) -> bool:
    """`verify` carries when the anchor passed it and the round needs no new
    walk. A reviewed anchor also needs `review/spec` in success: a fix to a spec
    finding gets a new walk."""
    spec = previous.get("review/spec")
    return (
        not walk_needed
        and "verify" not in current
        and previous.get("verify", {}).get("state") == "success"
        and (spec is None or spec.get("state") == "success")
    )


def round_reason(previous: dict[str, dict]) -> str:
    return "design-only round" if "review/spec" in previous else "test-only round before review"


def carried_description(sha: str, reason: str, original: str | None) -> str:
    text = f"carried from {sha[:7]}: {reason}"
    if original and not original.startswith("carried from"):
        text += f" · {original}"
    return text[:140]


def history(repo: str, number: int) -> tuple[list[dict], list[str], list[str]]:
    """The pull request's last force pushes (oldest first), the branch it was
    last retargeted from, if any, and its commits."""
    owner, name = repo.split("/")
    pr = graphql(HISTORY_QUERY, owner=owner, name=name, number=number)["repository"]["pullRequest"]
    pushes = pr["timelineItems"]["nodes"]
    commits = [node["commit"]["oid"] for node in pr["commits"]["nodes"]]
    previous_bases = [node["previousRefName"] for node in pr["baseChanges"]["nodes"]]
    return pushes, previous_bases, commits


def compare_diff(repo: str, base: str, head: str) -> str | None:
    try:
        return api(f"repos/{repo}/compare/{base}...{head}", accept="application/vnd.github.diff")
    except Exception as error:  # noqa: BLE001 - a diff too large to fetch means no carry
        log(f"Could not fetch the diff {base}...{head}: {error}")
        return None


def fork_point(repo: str, base: str, head: str) -> tuple[str, int] | None:
    """Where `head` left `base` and how many commits it has since; None when
    unreadable."""
    try:
        data = api(f"repos/{repo}/compare/{base}...{head}?per_page=1")
        return data["merge_base_commit"]["sha"], data["ahead_by"]
    except Exception as error:  # noqa: BLE001 - an unreadable commit means no carry
        log(f"Could not compare {base}...{head}: {error}")
        return None


def contains(repo: str, descendant: str, ancestor: str) -> bool:
    fork = fork_point(repo, descendant, ancestor)
    return fork is not None and fork[1] == 0


def branch_tips(repo: str, branch: str) -> Iterator[str]:
    """Commits a pull request's branch has pointed at, newest first: its head
    and what its last force pushes replaced. They outlive the branch."""
    owner = repo.split("/")[0]
    pulls = api_list(f"repos/{repo}/pulls?head={owner}:{quote(branch, safe='/')}&state=all")
    if not pulls:
        return
    latest = max(pulls, key=lambda pull: pull["number"])
    yield latest["head"]["sha"]
    for push in reversed(history(repo, latest["number"])[0]):
        before = (push.get("beforeCommit") or {}).get("oid")
        if before:
            yield before


def same_change(repo: str, base: str, previous_bases: list[str], before: str, sha: str) -> bool:
    """True when the pull request's own change is identical in `before` and `sha`.

    After the branch below merges or is rebased, `before` still holds that
    branch's old commits. Its own change starts at the closest tip of the
    branches it was built on: a farther tip would count lower commits that were
    never reviewed here. It fails when that start is uncertain: a tip is
    unreadable, or `before` merged another branch and no start is past them all."""
    tips = [base] + [tip for branch in dict.fromkeys([*previous_bases, base])
                     for tip in branch_tips(repo, branch)]
    forks = {tip: fork_point(repo, tip, before) for tip in dict.fromkeys(tips)}
    if None in forks.values():
        return False
    closest = min(forks, key=lambda tip: forks[tip][1])
    start = forks[closest][0]
    if not all(contains(repo, start, fork) for fork in {other for other, _ in forks.values()} - {start}):
        return False
    old = patch_id(compare_diff(repo, closest, before) or "")
    return old is not None and old == patch_id(compare_diff(repo, base, sha) or "")


def carry(repo: str, sha: str, previous_sha: str, reason: str, statuses: list[dict]) -> list[str]:
    for status in statuses:
        set_status(repo, sha, status["context"], status["state"],
                   carried_description(previous_sha, reason, status.get("description")),
                   status.get("target_url"))
    return [s["context"] for s in statuses]


def handle(repo: str, pr: dict) -> str:
    number, sha = pr["number"], pr["head"]["sha"]
    state = checks_state(repo, sha)
    if state != "green":
        return f"#{number}: checks are {state} on {sha[:7]}; nothing carried"

    current = latest_statuses(repo, sha)
    pushes, previous_bases, commits = history(repo, number)
    last_push = pushes[-1] if pushes else None

    if last_push and (last_push.get("afterCommit") or {}).get("oid") == sha:
        before = (last_push.get("beforeCommit") or {}).get("oid")
        if not before:
            return f"#{number}: force push without a previous commit; nothing carried"
        if not same_change(repo, pr["base"]["ref"], previous_bases, before, sha):
            return f"#{number}: the change differs from {before[:7]}: a new round, nothing carried"
        moved = carry(repo, sha, before, "clean rebase",
                      statuses_to_carry(latest_statuses(repo, before), current))
        return f"#{number}: clean rebase from {before[:7]}; carried {', '.join(moved) or 'nothing'}"

    if sha not in commits:
        return f"#{number}: {sha[:7]} not among the last 100 commits; nothing carried"
    index = commits.index(sha)
    anchor = carry_anchor(commits[max(0, index - LOOKBACK):index],
                          lambda commit: latest_statuses(repo, commit))
    if anchor is None:
        return f"#{number}: no earlier verified or reviewed commit; nothing carried"
    previous_sha, previous = anchor
    process = load_process(repo, pr["base"]["ref"]) or {}
    files = [f["filename"] for f in api_list(f"repos/{repo}/compare/{previous_sha}...{sha}", key="files")]
    if not verify_carries(previous, current, needs_new_walk(process, files)):
        return f"#{number}: round since {previous_sha[:7]} needs a new walk; nothing carried"
    reason = round_reason(previous)
    carry(repo, sha, previous_sha, f"{reason}, e2e green", [previous["verify"]])
    return f"#{number}: {reason} since {previous_sha[:7]}; carried verify"


def main() -> None:
    repo = env("REPO")
    sha = env("HEAD_SHA")
    results = [handle(repo, pr) for pr in open_prs_for_sha(repo, sha)] or [f"No open pull request at {sha[:7]}"]
    for line in results:
        log(line)
    summary(["### Status carry", ""] + [f"- {line}" for line in results])


if __name__ == "__main__":
    main()
