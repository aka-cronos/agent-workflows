import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from agents_block import SUMMARY_MARK, Agent, parse_mark, rebuild  # noqa: E402
import carry  # noqa: E402
from carry import (  # noqa: E402
    carried_description, carry_anchor, needs_new_walk, patch_id, round_reason, statuses_to_carry,
    verify_carries,
)
from common import match_paths, summarize_checks  # noqa: E402
from low_risk_merge import blockers, risk_grade  # noqa: E402
import zones  # noqa: E402
from zones import ChangedFile, classify, comment_only  # noqa: E402

PROCESS = {
    "version": 1,
    "uiFiles": ["src/routes/**", "src/components/**", "*.css"],
    "sensitiveZones": {"money": [], "access": ["src/server/auth/**"], "migrations": ["migrations/"]},
    "lowRiskLane": False,
}


def modified(path, patch="@@ -1 +1 @@\n-a = 1\n+a = 2"):
    return ChangedFile(path=path, status="modified", patch=patch)


class MatchPaths(unittest.TestCase):
    def test_gitignore_syntax(self):
        paths = ["migrations/001.sql", "lib/migrations/002.sql", "src/routes/a/b.tsx",
                 "src/x.css", "src/keep.css", "README.md"]
        matched = match_paths(["migrations/", "src/routes/**", "*.css", "!src/keep.css"], paths)
        self.assertEqual(matched, {"migrations/001.sql", "lib/migrations/002.sql",
                                   "src/routes/a/b.tsx", "src/x.css"})

    def test_negation_reaches_any_depth(self):
        patterns = ["src/components/**", "!src/**/*.test.tsx"]
        paths = ["src/components/a.test.tsx", "src/components/gallery/b.test.tsx",
                 "src/components/gallery/b.tsx"]
        self.assertEqual(match_paths(patterns, paths), {"src/components/gallery/b.tsx"})

    def test_escapes_and_classes(self):
        paths = ["src/routes/[.]well-known/a.ts", "src/routes/x.ts", "axc", "abc"]
        self.assertEqual(match_paths(["src/routes/\\[.]well-known/**", "a[!b]c"], paths),
                         {"src/routes/[.]well-known/a.ts", "axc"})

    def test_last_match_wins(self):
        self.assertEqual(match_paths(["*.ts", "!src/**", "src/keep.ts"],
                                     ["a.ts", "src/b.ts", "src/keep.ts"]), {"a.ts", "src/keep.ts"})

    def test_empty(self):
        self.assertEqual(match_paths([], ["a"]), set())
        self.assertEqual(match_paths(["*"], []), set())


class CommentOnly(unittest.TestCase):
    def test_comment_lines(self):
        patch = "@@ -1,2 +1,2 @@\n-// old note\n+// new note\n \n+   \n+/* block */"
        self.assertTrue(comment_only(modified("src/a.ts", patch)))

    def test_code_line(self):
        self.assertFalse(comment_only(modified("src/a.ts", "@@\n+// note\n+const a = 1;")))

    def test_hash_is_code_in_css(self):
        self.assertFalse(comment_only(modified("src/a.css", "@@\n+#id { color: red; }")))

    def test_unknown_extension_or_new_file(self):
        self.assertFalse(comment_only(modified("src/a.unknown", "@@\n+// note")))
        self.assertFalse(comment_only(ChangedFile("src/a.ts", "added", patch="@@\n+// note")))
        self.assertFalse(comment_only(ChangedFile("src/a.ts", "modified", patch=None)))

    def test_sql(self):
        self.assertTrue(comment_only(modified("migrations/1.sql", "@@\n+-- why")))


class Classify(unittest.TestCase):
    def test_zones(self):
        files = [modified("src/server/auth/session.ts"), modified("migrations/002.sql"),
                 modified("src/components/Button.tsx")]
        result = classify(PROCESS, files, "someone", False)
        self.assertEqual(result.zones, ["access", "migrations", "ui"])
        self.assertIsNone(result.exempt)
        self.assertEqual(result.labels, {"zone:access", "zone:migrations", "zone:ui"})

    def test_comment_only_change_does_not_trigger(self):
        files = [modified("src/server/auth/session.ts", "@@\n-// old\n+// new")]
        self.assertEqual(classify(PROCESS, files, "someone", False).zones, [])

    def test_docs_only(self):
        files = [modified("README.md"), modified("docs/guide/setup.md")]
        result = classify(PROCESS, files, "someone", False)
        self.assertEqual(result.exempt, "docs only")
        self.assertEqual(result.labels, {"exempt"})

    def test_agent_instructions_are_not_docs(self):
        for path in ("AGENTS.md", "docs/agents/worktree.md", ".agents/skills/x/SKILL.md"):
            result = classify(PROCESS, [modified("README.md"), modified(path)], "someone", False)
            self.assertIsNone(result.exempt, path)

    def test_docs_files_extend_defaults(self):
        process = dict(PROCESS, docsFiles=["content/**"])
        result = classify(process, [modified("content/post.json")], "someone", False)
        self.assertEqual(result.exempt, "docs only")

    def test_rename_out_of_docs_is_not_docs_only(self):
        moved = ChangedFile("src/notes.ts", "renamed", previous_path="docs/notes.md")
        self.assertIsNone(classify(PROCESS, [moved], "someone", False).exempt)

    def test_dependency_update(self):
        files = [modified("package.json"), modified("pnpm-lock.yaml")]
        self.assertEqual(classify(PROCESS, files, "dependabot[bot]", True).exempt, "dependency update")
        self.assertIsNone(classify(PROCESS, files, "dependabot[bot]", False).exempt)
        self.assertIsNone(classify(PROCESS, files, "someone", True).exempt)

    def test_owner_exempt_override(self):
        files = [modified(".agents/skills/verify-taste/SKILL.md")]
        self.assertIsNone(classify(PROCESS, files, "aka-cronos", False, owner_exempt=False).exempt)
        result = classify(PROCESS, files, "aka-cronos", False, owner_exempt=True)
        self.assertEqual(result.exempt, "owner override")
        self.assertEqual(result.labels, {"exempt"})


class RevokeExemptions(unittest.TestCase):
    def test_only_exempt_required_statuses_go_back_to_pending(self):
        latest = {
            "verify": {"state": "success", "description": "exempt: owner override"},
            "review/spec": {"state": "success", "description": "0 blocking, 1 note"},
            "review/interrogate": {"state": "success", "description": "exempt: owner override"},
            "risk": {"state": "success", "description": "exempt: owner override"},
        }
        calls = []
        original = zones.latest_statuses, zones.set_status
        zones.latest_statuses = lambda repo, sha: latest
        zones.set_status = lambda repo, sha, context, state, description: calls.append((context, state))
        try:
            self.assertEqual(zones.revoke_exemptions("o/r", "abc"), ["verify", "risk"])
        finally:
            zones.latest_statuses, zones.set_status = original
        self.assertEqual(calls, [("verify", "pending"), ("risk", "pending")])


class Checks(unittest.TestCase):
    def test_summarize(self):
        done = {"status": "completed", "conclusion": "success"}
        self.assertEqual(summarize_checks([done, dict(done, conclusion="skipped")]), "green")
        self.assertEqual(summarize_checks([done, {"status": "in_progress", "conclusion": None}]), "pending")
        self.assertEqual(summarize_checks([done, dict(done, conclusion="failure")]), "red")
        self.assertEqual(summarize_checks([]), "red")


class Carry(unittest.TestCase):
    def test_patch_id_ignores_position(self):
        a = ("diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,3 +1,3 @@\n x\n-y\n+z\n w\n")
        b = a.replace("@@ -1,3 +1,3 @@", "@@ -10,3 +10,3 @@")
        self.assertEqual(patch_id(a), patch_id(b))
        self.assertNotEqual(patch_id(a), patch_id(a.replace("+z", "+q")))
        self.assertIsNone(patch_id(""))

    def test_statuses_to_carry(self):
        previous = {"verify": {"context": "verify"}, "review/spec": {"context": "review/spec"}, "ci": {}}
        current = {"verify": {"context": "verify"}}
        self.assertEqual([s["context"] for s in statuses_to_carry(previous, current)], ["review/spec"])

    def test_design_only(self):
        ok = {"verify": {"state": "success"}, "review/spec": {"state": "success"}}
        self.assertTrue(verify_carries(ok, {}, walk_needed=False))
        self.assertFalse(verify_carries(ok, {}, walk_needed=True))
        self.assertFalse(verify_carries(ok, {"verify": {"state": "failure"}}, walk_needed=False))
        spec_failed = dict(ok, **{"review/spec": {"state": "failure"}})
        self.assertFalse(verify_carries(spec_failed, {}, walk_needed=False))
        self.assertEqual(round_reason(ok), "design-only round")

    def test_before_review(self):
        verified = {"verify": {"state": "success"}}
        self.assertTrue(verify_carries(verified, {}, walk_needed=False))
        self.assertFalse(verify_carries(verified, {}, walk_needed=True))
        self.assertFalse(verify_carries({"verify": {"state": "failure"}}, {}, walk_needed=False))
        self.assertEqual(round_reason(verified), "test-only round before review")

    def test_anchor_is_the_latest_verified_or_reviewed_commit(self):
        statuses = {
            "a": {"verify": {"state": "success"}, "review/spec": {"state": "success"}},
            "b": {"ci": {"state": "success"}},
            "c": {"verify": {"state": "success"}},
            "d": {},
        }
        self.assertEqual(carry_anchor(["a", "b", "c", "d"], statuses.get), ("c", statuses["c"]))
        self.assertEqual(carry_anchor(["a", "b"], statuses.get), ("a", statuses["a"]))
        self.assertIsNone(carry_anchor(["b", "d"], statuses.get))
        self.assertIsNone(carry_anchor([], statuses.get))

    def test_new_walk_after_code_or_ui_change(self):
        self.assertTrue(needs_new_walk(PROCESS, ["src/server/auth/session.ts"]))
        self.assertTrue(needs_new_walk(PROCESS, ["src/routes/a.tsx"]))
        self.assertFalse(needs_new_walk(PROCESS, ["src/server/auth/session.test.ts"]))
        self.assertFalse(needs_new_walk(PROCESS, ["tests/login.e2e.ts", "README.md"]))

    def test_code_files_override_the_default(self):
        process = dict(PROCESS, codeFiles=["app/**"])
        self.assertTrue(needs_new_walk(process, ["app/server.py"]))
        self.assertFalse(needs_new_walk(process, ["src/lib/x.ts"]))

    def test_description(self):
        sha = "0123456789abcdef"
        self.assertEqual(carried_description(sha, "clean rebase", "0 blocking, 1 note"),
                         "carried from 0123456: clean rebase · 0 blocking, 1 note")
        self.assertEqual(carried_description(sha, "clean rebase", "carried from aaaaaaa: x"),
                         "carried from 0123456: clean rebase")


class CarryStackedRebase(unittest.TestCase):
    """A rebase after the branch below merged or moved: the old commit still
    holds the lower branch's change, which is not part of this pull request."""

    LOWER = "diff --git a/low.ts b/low.ts\n--- a/low.ts\n+++ b/low.ts\n@@ -1 +1 @@\n-a\n+b\n"
    OWN = "diff --git a/own.ts b/own.ts\n--- a/own.ts\n+++ b/own.ts\n@@ -1 +1 @@\n-c\n+d\n"

    def run_handle(self, base, diffs, pushes, old_bases=(), pulls=None, diverged=()):
        """`diffs` maps (base, head) to a diff, `pushes` a PR number to its
        force pushes, `pulls` a branch to the pull requests opened from it.
        `diverged` lists the tips whose fork point is on another line of history."""
        carried = []

        def graphql(_query, number, **_):
            return {"repository": {"pullRequest": {
                "timelineItems": {"nodes": [
                    {"beforeCommit": {"oid": before} if before else None, "afterCommit": {"oid": after}}
                    for before, after in pushes.get(number, [])]},
                "baseChanges": {"nodes": [{"previousRefName": ref} for ref in old_bases]},
                "commits": {"nodes": [{"commit": {"oid": oid}} for oid in ["new"]]},
            }}}

        def statuses(_repo, sha):
            return {"verify": {"context": "verify", "state": "success", "description": "5 passed"}} if sha == "old" else {}

        def list_pulls(path, key=None):
            ref = path.split("head=o:")[1].split("&")[0]
            return [{"number": n, "head": {"sha": sha}} for n, sha in (pulls or {}).get(ref, [])]

        with mock.patch.multiple(
            carry, graphql=graphql, api_list=list_pulls, latest_statuses=statuses,
            checks_state=lambda *_: "green",
            compare_diff=lambda _repo, b, h: diffs.get((b, h)),
            fork_point=lambda _repo, b, h: (b, diffs[b, h].count("diff --git")) if (b, h) in diffs else None,
            contains=lambda _repo, _descendant, ancestor: ancestor not in diverged,
            set_status=lambda _repo, sha, context, *_: carried.append((sha, context)),
        ):
            line = carry.handle("o/r", {"number": 2, "head": {"sha": "new"}, "base": {"ref": base}})
        return line, carried

    def test_base_merged_and_retargeted(self):
        line, carried = self.run_handle(
            "main",
            {("main", "old"): self.LOWER + self.OWN, ("main", "new"): self.OWN, ("lower-tip", "old"): self.OWN},
            {2: [("old", "new")]}, old_bases=["lower"], pulls={"lower": [(1, "lower-tip")]})
        self.assertEqual(carried, [("new", "verify")], line)
        self.assertIn("clean rebase from old", line)

    def test_base_branch_rebased_below(self):
        line, carried = self.run_handle(
            "lower",
            {("lower", "old"): self.LOWER + self.OWN, ("lower", "new"): self.OWN,
             ("lower-new", "old"): self.LOWER + self.OWN, ("lower-old", "old"): self.OWN},
            {2: [("old", "new")], 1: [("lower-old", "lower-new")]}, pulls={"lower": [(1, "lower-new")]})
        self.assertEqual(carried, [("new", "verify")], line)

    def test_changed_during_the_rebase(self):
        changed = self.OWN.replace("+d", "+e")
        line, carried = self.run_handle(
            "main",
            {("main", "old"): self.LOWER + self.OWN, ("main", "new"): changed, ("lower-tip", "old"): self.OWN},
            {2: [("old", "new")]}, old_bases=["lower"], pulls={"lower": [(1, "lower-tip")]})
        self.assertEqual(carried, [])
        self.assertIn("a new round", line)

    def test_unknown_old_base_carries_nothing(self):
        line, carried = self.run_handle(
            "main", {("main", "old"): self.LOWER + self.OWN, ("main", "new"): self.OWN},
            {2: [("old", "new")]}, old_bases=["lower"])
        self.assertEqual(carried, [])
        self.assertIn("a new round", line)

    def test_lower_commit_absorbed_by_the_rebase(self):
        """The lower branch dropped a commit and this pull request took it in."""
        both = self.LOWER + self.OWN
        line, carried = self.run_handle(
            "lower",
            {("lower", "old"): both, ("lower", "new"): both, ("lower-new", "old"): both,
             ("lower-tip", "old"): self.OWN, ("lower-first", "old"): both},
            {2: [("old", "new")], 1: [("lower-first", "lower-tip"), ("lower-tip", "lower-new")]},
            pulls={"lower": [(1, "lower-new")]})
        self.assertEqual(carried, [], line)

    def test_retargeted_before_the_lower_branch_merged(self):
        both = self.LOWER + self.OWN
        line, carried = self.run_handle(
            "main", {("main", "old"): both, ("main", "new"): both, ("lower-tip", "old"): self.OWN},
            {2: [("old", "new")]}, old_bases=["lower"], pulls={"lower": [(1, "lower-tip")]})
        self.assertEqual(carried, [], line)

    def test_base_merged_into_the_old_commit(self):
        """`old` merged main, so the lower tip looks farther than main does."""
        both = self.LOWER + self.OWN
        line, carried = self.run_handle(
            "main",
            {("main", "old"): both, ("main", "new"): both, ("lower-tip", "old"): both + self.OWN},
            {2: [("old", "new")]}, old_bases=["lower"], pulls={"lower": [(1, "lower-tip")]},
            diverged=["lower-tip"])
        self.assertEqual(carried, [], line)

    def test_unreadable_tip_carries_nothing(self):
        line, carried = self.run_handle(
            "main", {("main", "old"): self.OWN, ("main", "new"): self.OWN},
            {2: [("old", "new")]}, old_bases=["lower"], pulls={"lower": [(1, "gone")]})
        self.assertEqual(carried, [], line)

    def test_plain_rebase(self):
        line, carried = self.run_handle(
            "main", {("main", "old"): self.OWN, ("main", "new"): self.OWN}, {2: [("old", "new")]})
        self.assertEqual(carried, [("new", "verify")], line)


class LowRiskMerge(unittest.TestCase):
    def statuses(self, risk="low: small and revertible"):
        green = {"state": "success"}
        return {"verify": green, "review/spec": green, "review/design": green,
                "risk": {"state": "success", "description": risk}}

    def test_merges_when_all_green_and_low(self):
        self.assertEqual(blockers({"labels": []}, self.statuses(), "green"), [])

    def test_risk_grade(self):
        self.assertEqual(risk_grade("low: small"), "low")
        self.assertEqual(risk_grade("carried from abc1234: clean rebase · low: small"), "low")
        self.assertEqual(risk_grade("carried from abc1234: clean rebase"), "")
        self.assertEqual(risk_grade("lower than expected"), "lower than expected")
        self.assertEqual(risk_grade(None), "")

    def test_merges_a_carried_low_grade(self):
        statuses = self.statuses("carried from abc1234: clean rebase · low: small")
        self.assertEqual(blockers({"labels": []}, statuses, "green"), [])

    def test_waits(self):
        self.assertIn("risk is not low", blockers({"labels": []}, self.statuses("medium: x"), "green"))
        self.assertIn("checks pending", blockers({"labels": []}, self.statuses(), "pending"))
        self.assertIn("labelled zone:ui", blockers({"labels": [{"name": "zone:ui"}]}, self.statuses(), "green"))
        self.assertIn("labelled exempt", blockers({"labels": [{"name": "exempt"}]}, self.statuses(), "green"))
        self.assertIn("draft", blockers({"labels": [], "draft": True}, self.statuses(), "green"))
        missing = self.statuses()
        del missing["verify"]
        self.assertIn("verify missing", blockers({"labels": []}, missing, "green"))
        failed = dict(self.statuses(), **{"review/interrogate": {"state": "failure"}})
        self.assertIn("review/interrogate failure", blockers({"labels": []}, failed, "green"))


class AgentsBlock(unittest.TestCase):
    MARKED = "> [!NOTE]\n> 🤖 **GPT-6.1 Sol (high), design reviewer, on behalf of someone**\n\nLooks good."
    BODY = (
        "Fixes the thing.\nCloses #1\n\n## Summary\n\nStuff.\n\n## Agents\n\n"
        "| Role | Model | Effort | Tool | Thread |\n| --- | --- | --- | --- | --- |\n"
        "| Implementer | Claude Opus 5.5 | medium | Claude Code | link |"
    )

    def test_parse_mark(self):
        agent = parse_mark(self.MARKED, "u")
        self.assertEqual((agent.role, agent.model, agent.effort), ("design reviewer", "GPT-6.1 Sol", "high"))
        self.assertIsNone(parse_mark("Plain comment", "u"))
        no_effort = parse_mark("> 🤖 **Some Harness, verifier, on behalf of someone**", "u")
        self.assertEqual((no_effort.model, no_effort.effort, no_effort.role), ("Some Harness", None, "verifier"))

    def test_adds_missing_rows_and_summary(self):
        agents = [Agent("design reviewer", "GPT-6.1 Sol", "high", "https://c/1"),
                  Agent("implementer", "Claude Opus 5.5", "medium", "https://c/2")]
        statuses = {"review/design": {"state": "success", "description": "0 blocking, 1 note"}}
        out = rebuild(self.BODY, agents, statuses, 1)
        self.assertIn("| Design reviewer | GPT-6.1 Sol | high | — | [comment](https://c/1) |", out)
        self.assertEqual(out.count("Claude Opus 5.5"), 1)
        self.assertIn(SUMMARY_MARK + "\nReview rounds: 1 · review/design success (0 blocking, 1 note)", out)
        self.assertTrue(out.startswith("Fixes the thing.\nCloses #1\n\n## Summary\n\nStuff.\n\n## Agents\n"))
        self.assertEqual(rebuild(out, agents, statuses, 1), out)

    def test_summary_is_replaced(self):
        first = rebuild(self.BODY, [], {"verify": {"state": "pending"}}, 0)
        second = rebuild(first, [], {"verify": {"state": "success"}}, 0)
        self.assertNotIn("verify pending", second)
        self.assertEqual(second.count(SUMMARY_MARK), 1)

    def test_section_in_the_middle_keeps_the_next_one(self):
        body = self.BODY + "\n\n## Later\n\nText."
        out = rebuild(body, [Agent("spec reviewer", "GPT-6.1 Sol", "medium", "u")], {}, 0)
        self.assertTrue(out.endswith("| Spec reviewer | GPT-6.1 Sol | medium | — | [comment](u) |\n\n## Later\n\nText."))

    def test_creates_section_when_missing(self):
        out = rebuild("Body.", [Agent("verifier", "X", None, "u")], {}, 0)
        self.assertEqual(out, "Body.\n\n## Agents\n\n| Role | Model | Effort | Tool | Thread |\n"
                              "| --- | --- | --- | --- | --- |\n| Verifier | X | — | — | [comment](u) |")

    def test_nothing_to_write(self):
        self.assertEqual(rebuild("Body.", [], {}, 0), "Body.")


if __name__ == "__main__":
    unittest.main()
