"""Deterministic end-to-end harness (no LLM).

Drives a full `init -> ... -> done` pipeline run through the shared
`e2e_lib.run_pipeline_to_done` engine, using **dummy bash runners**:
  - file roles (implementor/test_implementor) write real files,
  - JSON roles (tester/reviewer) `cat` a canned schema-valid result,
so the whole orchestration plumbing (run-stage, git delta, boundary check,
manifest, reviewer change-diff incl. `git add -N`, manifest-scoped commit) is
exercised end-to-end without any LLM. Complements `test_driver.py`, which
tests the driver's pieces in isolation. Two cases: TDD and legacy no-TDD.

Run: `python3 -m unittest discover -s agents/dev-pipeline-tools/test`
"""
import json
import pathlib
import shlex
import subprocess
import tempfile
import unittest

import e2e_lib
from test_driver import DRIVER, review_result, test_result


def _git(proj, *args):
    subprocess.run(["git", "-C", str(proj), *args], check=True,
                   capture_output=True, text=True, env=e2e_lib.GIT_ENV)


def _tracked(proj, path):
    r = subprocess.run(["git", "-C", str(proj), "ls-files", path],
                       capture_output=True, text=True, env=e2e_lib.GIT_ENV)
    return bool(r.stdout.strip())


def _committed_files(proj):
    r = subprocess.run(["git", "-C", str(proj), "show", "HEAD", "--name-only",
                        "--pretty=format:"], capture_output=True, text=True, env=e2e_lib.GIT_ENV)
    return sorted(p for p in r.stdout.split("\n") if p.strip())


class E2ETestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = pathlib.Path(self._tmp.name)
        self.proj = root / "proj"
        self.proj.mkdir()
        self.canned = root / "canned"
        self.canned.mkdir()
        # canned, schema-valid results the dummy JSON runners emit
        (self.canned / "pass.json").write_text(json.dumps(test_result(status="pass")))
        (self.canned / "fail.json").write_text(
            json.dumps(test_result(status="fail", failure_type="code")))
        (self.canned / "approve.json").write_text(json.dumps(review_result(verdict="approve")))
        # a committed baseline so HEAD exists; .dev-pipeline gitignored so run
        # artifacts never enter the delta/manifest
        (self.proj / "README.md").write_text("# e2e target\n")
        (self.proj / ".gitignore").write_text(".dev-pipeline/\n")
        _git(self.proj, "init", "-q")
        _git(self.proj, "add", "-A")
        _git(self.proj, "-c", "user.email=e2e@x", "-c", "user.name=e2e",
             "commit", "-q", "-m", "baseline")

    def tearDown(self):
        self._tmp.cleanup()

    # -- config with dummy runners ----------------------------------------

    def _write_config(self, tdd, stage_impl=False, violate_once=False):
        pass_j = self.canned / "pass.json"
        fail_j = self.canned / "fail.json"
        approve_j = self.canned / "approve.json"
        # `stage_impl`: the implementor's dummy runner also `git add`s its own
        # edit before writing the status JSON — simulates a build_instruction
        # (or the model itself) re-staging mid-turn, which is exactly the
        # scenario the tree-baseline fix (7.5.1) exists to survive.
        impl_stage_cmd = (" && git -C {project_root} add src/impl.txt" if stage_impl else "")
        # `violate_once`: the implementor's FIRST invocation also creates and
        # stages a file under test_paths (a boundary violation), but not on
        # any subsequent invocation — a counter file distinguishes "first
        # call" from "the state file's single retry" without any driver/
        # e2e_lib involvement, so this exercises the actual revert-and-retry
        # loop end-to-end (7.5.2/7.5.3's regression target), not just the
        # revert mechanics in isolation (see BaselineTreeRevertTestCase).
        # The counter lives under .dev-pipeline/ (already gitignored, and
        # excluded from record-changes by its own path regex) so it never
        # shows up as a spurious untracked path in the delta being tested.
        violate_cmd = (
            " && n=$(( $(cat {project_root}/.dev-pipeline/.violate_count 2>/dev/null || echo 0) + 1 )) "
            "&& echo $n > {project_root}/.dev-pipeline/.violate_count "
            "&& if [ \"$n\" = \"1\" ]; then mkdir -p {project_root}/tests "
            "&& printf 'violation\\n' > {project_root}/tests/violation.txt "
            "&& git -C {project_root} add tests/violation.txt; fi"
            if violate_once else "")
        cfg = {
            "driver": {"max_test_iteration": 3, "max_review_iteration": 3,
                       "max_test_implementation_iteration": 2, "tdd_mode": tdd,
                       "run_self_evolution": False,
                       "review_block_severity": ["critical", "high"]},
            "llm": {
                "implementor": {"design_instruction": "dummy — write production code"},
                "test_implementor": {"focus": "dummy — write tests",
                                     "framework_instruction": "dummy framework under tests/",
                                     "test_paths": ["tests/**"]},
                "tester": {"build_instruction": "no build step",
                           "install_instruction": "no install step",
                           "test_instruction": "no test step"},
                "reviewer": {"focus": "dummy — adversarial review", "scope": "working-tree"},
            },
            "runners": {
                # file roles: write a real file (production vs test dirs) AND the
                # mandatory-since-6.6.0 status JSON to {output_file}.
                "implementor": [{"type": "bash",
                                 "command": "mkdir -p {project_root}/src && printf 'impl\\n' > {project_root}/src/impl.txt "
                                            + impl_stage_cmd + violate_cmd +
                                            " && printf '{\"status\":\"implemented\",\"summary\":\"dummy\"}' > {output_file}"}],
                "test_implementor": [{"type": "bash",
                                      "command": "mkdir -p {project_root}/tests && printf 'test\\n' > {project_root}/tests/gen.txt "
                                                 "&& printf '{\"status\":\"implemented\",\"summary\":\"dummy\"}' > {output_file}"}],
                # tester: fail until the implementor's file exists (RED->GREEN), else pass
                "tester": [{"type": "bash", "normalizer": "passthrough",
                            "command": f"if [ -f {{project_root}}/src/impl.txt ]; then cat {shlex.quote(str(pass_j))}; else cat {shlex.quote(str(fail_j))}; fi > {{output_file}}"}],
                # reviewer: always approve
                "reviewer": [{"type": "bash", "normalizer": "passthrough",
                              "command": f"cat {shlex.quote(str(approve_j))} > {{output_file}}"}],
            },
        }
        cfg_dir = self.proj / ".dev-pipeline"
        cfg_dir.mkdir(exist_ok=True)
        cfg_path = cfg_dir / "dev-pipeline.config.json"
        cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
        return cfg_path

    def _write_plan(self, tdd):
        body = ["# Plan: add impl\n",
                "## Requirements\n- R1. produce src/impl.txt\n",
                "## Acceptance Criteria\n- [ ] AC1. the tester passes once impl exists\n"]
        if tdd:
            body.append("## Interface\n`impl` marker file under src/\n")
        plan = self.proj / "plan.md"
        plan.write_text("\n".join(body), encoding="utf-8")
        return plan

    def _run(self, tdd, stage_impl=False, violate_once=False):
        cfg = self._write_config(tdd, stage_impl=stage_impl, violate_once=violate_once)
        plan = self._write_plan(tdd)
        return e2e_lib.run_pipeline_to_done(
            project_root=self.proj, driver_path=DRIVER,
            plan_path=plan, config_path=cfg, tdd_mode=tdd)

    # -- the two cases -----------------------------------------------------

    def test_tdd_full_run(self):
        s = self._run(tdd=True)
        self.assertEqual(s["final_state"], "done", s)
        # full TDD sequence, in order, no retries
        self.assertEqual(
            s["trace"],
            ["init", "test_implementation", "red_test", "implementation", "test", "review", "done"])
        self.assertEqual(s["iterations"], {"test": 0, "review": 0, "test_implementation": 0})
        # boundary: author touched only tests/, implementor only src/
        roles = {b["role"]: b for b in s["boundary"]}
        self.assertTrue(roles["test_implementor"]["ok"])
        self.assertEqual(roles["test_implementor"]["changed"], ["tests/gen.txt"])
        self.assertTrue(roles["implementor"]["ok"])
        self.assertEqual(roles["implementor"]["changed"], ["src/impl.txt"])
        # reviewer's diff surfaced BOTH brand-new files. src/impl.txt is untracked
        # at review time, so asserting it appears specifically exercises the
        # per-path `git add -N` fix (without it the file is silently unreviewed).
        self.assertIn("src/impl.txt", s["review_diff_paths"])
        self.assertIn("tests/gen.txt", s["review_diff_paths"])
        # commit staged exactly the manifest files; plan.md never committed
        self.assertIsNotNone(s["commit"])
        self.assertEqual(_committed_files(self.proj), ["src/impl.txt", "tests/gen.txt"])
        self.assertFalse(_tracked(self.proj, "plan.md"))

    def test_notdd_full_run(self):
        s = self._run(tdd=False)
        self.assertEqual(s["final_state"], "done", s)
        # legacy sequence: no test_implementation / red_test
        self.assertEqual(s["trace"], ["init", "implementation", "test", "review", "done"])
        self.assertEqual(s["iterations"]["test"], 0)
        self.assertEqual(s["iterations"]["review"], 0)
        self.assertEqual(s["boundary"], [])  # no boundary check under no-TDD
        # src/impl.txt is untracked at review → present only thanks to `git add -N`
        self.assertIn("src/impl.txt", s["review_diff_paths"])
        self.assertIsNotNone(s["commit"])
        self.assertEqual(_committed_files(self.proj), ["src/impl.txt"])
        self.assertFalse(_tracked(self.proj, "plan.md"))

    def test_tdd_run_with_self_staging_implementor(self):
        # 7.5.1 regression guard: the implementor's own runner (standing in for a
        # build_instruction, or the model itself, running `git add`) stages its
        # edit before finishing. Against the pre-7.5.1 mirror (a bare index-vs-
        # worktree diff) this made the delta go BLIND — the path is neither
        # unstaged nor untracked once staged — producing changed == [] and, if
        # the empty-delta guard didn't catch it first, a change silently dropped
        # from the commit (states/done.md resets the index before re-staging
        # only manifest paths). The tree-baseline fix must see it regardless.
        s = self._run(tdd=True, stage_impl=True)
        self.assertEqual(s["final_state"], "done", s)
        roles = {b["role"]: b for b in s["boundary"]}
        # No false touched_tests: the implementor's own staged file must not be
        # confused with the test author's tests/gen.txt from an earlier stage
        # (this is exactly what a HEAD-scoped or --cached-based alternative
        # would get wrong — see AGENTS.md's Change manifest section, 7.5.1).
        self.assertTrue(roles["implementor"]["ok"], roles["implementor"])
        self.assertEqual(roles["implementor"]["changed"], ["src/impl.txt"])
        # Survives done's `git reset -q` (which drops the baseline git-add-A
        # junk) + manifest-scoped re-stage — the actual user-visible harm.
        self.assertIsNotNone(s["commit"])
        self.assertEqual(_committed_files(self.proj), ["src/impl.txt", "tests/gen.txt"])

    def test_tdd_run_recovers_from_boundary_violation_via_revert_and_retry(self):
        # 7.5.3 regression guard: exercises the ACTUAL revert-and-retry LOOP
        # end-to-end through run_pipeline_to_done — not just the revert
        # mechanics in isolation (BaselineTreeRevertTestCase tests those
        # directly against a scratch repo, but e2e_lib's boundary-failure
        # branch previously just raised immediately, so the loop itself had
        # zero coverage even after 7.5.2). The implementor's first invocation
        # creates and STAGES a file under test_paths (out-of-bounds — the
        # realistic shape, since it's absent from the baseline tree and must
        # go through the `_revert_violation` existence-check path, not the
        # `checkout`-succeeds path); its second invocation (the state files'
        # single retry) does not repeat the violation.
        s = self._run(tdd=True, violate_once=True)
        self.assertEqual(s["final_state"], "done", s)
        roles = {b["role"]: b for b in s["boundary"]}
        # The retry converged: boundary ends up ok, and the violating path is
        # gone from the reported delta (it was reverted, not merely ignored).
        self.assertTrue(roles["implementor"]["ok"], roles["implementor"])
        self.assertNotIn("tests/violation.txt", roles["implementor"]["changed"])
        self.assertEqual(roles["implementor"]["changed"], ["src/impl.txt"])
        # The revert actually happened on disk, not just in the reported delta.
        self.assertFalse((self.proj / "tests" / "violation.txt").exists())
        # The violating path never reached the manifest or the commit; the
        # legitimate paths from both authoring stages still did.
        manifest = (pathlib.Path(s["run_dir"]) / "changed-manifest.txt").read_text(encoding="utf-8")
        self.assertNotIn("tests/violation.txt", manifest)
        self.assertIsNotNone(s["commit"])
        self.assertEqual(_committed_files(self.proj), ["src/impl.txt", "tests/gen.txt"])


class DoneCommitStageFailuresTestCase(unittest.TestCase):
    """`e2e_lib._done_commit`'s (sha, failures) return shape — the Python mirror
    of `states/done.md`'s manifest-staging loop. Only the Python side is
    reachable from an automated test; the markdown-embedded shell in done.md
    itself (its `failures` capture/print, the `$'\\n'` vs real-newline choice,
    the ALL-MANIFEST-PATHS-FAILED-TO-STAGE marker) is verified manually and
    documented as such in CHANGELOG.md — this test exists to at least pin the
    Python mirror's contract so it can't silently regress back to a bare sha."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proj = pathlib.Path(self._tmp.name) / "proj"
        self.proj.mkdir()
        (self.proj / "README.md").write_text("# target\n")
        _git(self.proj, "init", "-q")
        _git(self.proj, "add", "-A")
        _git(self.proj, "-c", "user.email=e2e@x", "-c", "user.name=e2e",
             "commit", "-q", "-m", "baseline")
        self.run_dir = self.proj / ".dev-pipeline" / "runs" / "x"
        self.run_dir.mkdir(parents=True)
        self.plan_path = self.proj / "plan.md"
        self.plan_path.write_text("# plan\n")

    def tearDown(self):
        self._tmp.cleanup()

    def _manifest(self, lines):
        (self.run_dir / "changed-manifest.txt").write_text(
            "".join(f"{ln}\n" for ln in lines), encoding="utf-8")

    def test_partial_failure_still_commits_the_real_paths(self):
        # A create-then-revert-shaped bogus path alongside one real file: the
        # real file must still commit, and the bogus one must show up in
        # `failures` with a non-empty git error — never silently dropped.
        (self.proj / "src.txt").write_text("real\n")
        self._manifest(["src.txt", "never-existed.txt"])
        sha, failures = e2e_lib._done_commit(self.proj, self.run_dir, self.plan_path)
        self.assertIsNotNone(sha)
        self.assertEqual(_committed_files(self.proj), ["src.txt"])
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0][0], "never-existed.txt")
        self.assertTrue(failures[0][1])  # real git error text, not empty

    def test_all_paths_failing_yields_no_commit_but_reports_failures(self):
        # The exact shape the reported incident produced: every manifest path
        # fails to stage. Must NOT look identical to a legitimately empty
        # manifest — `failures` is what a caller uses to tell the two apart.
        self._manifest(["never-existed.txt", "also-never-existed.txt"])
        before = subprocess.run(["git", "-C", str(self.proj), "rev-parse", "HEAD"],
                                capture_output=True, text=True, env=e2e_lib.GIT_ENV).stdout.strip()
        sha, failures = e2e_lib._done_commit(self.proj, self.run_dir, self.plan_path)
        self.assertIsNone(sha)
        self.assertEqual(len(failures), 2)
        after = subprocess.run(["git", "-C", str(self.proj), "rev-parse", "HEAD"],
                               capture_output=True, text=True, env=e2e_lib.GIT_ENV).stdout.strip()
        self.assertEqual(before, after)  # no spurious commit was made

    def test_empty_manifest_yields_no_commit_and_no_failures(self):
        # Legitimately nothing to commit — must be distinguishable from the
        # all-failed case above by an empty `failures`, not just a None sha.
        self._manifest([])
        sha, failures = e2e_lib._done_commit(self.proj, self.run_dir, self.plan_path)
        self.assertIsNone(sha)
        self.assertEqual(failures, [])


class BaselineTreeRevertTestCase(unittest.TestCase):
    """7.5.1 regression guard for the boundary-violation revert recipe added to
    implementation.md/test_implementation.md — verified directly against real
    git, not through the full pipeline (a fabricated boundary violation isn't
    reachable through the dummy runners' normal happy path). Exercises the two
    branches the state files document: `git checkout <baseline-tree> -- <p>`
    for a path present in the baseline (a pre-existing tracked file modified
    and staged mid-turn), and the `||` fallback for a path absent from it (a
    new file created and staged mid-turn) — the realistic implementor-boundary-
    violation shape a real run would hit."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proj = pathlib.Path(self._tmp.name)
        (self.proj / "tests").mkdir()
        (self.proj / "tests" / "existing.py").write_text("original\n", encoding="utf-8")
        _git(self.proj, "init", "-q")
        _git(self.proj, "add", "-A")
        _git(self.proj, "-c", "user.email=e2e@x", "-c", "user.name=e2e",
             "commit", "-q", "-m", "baseline")
        # A prior stage's uncommitted, still-untracked output — mirrors the
        # real flow, where Step 1's `git add -A` absorbs whatever an earlier
        # stage left in the tree (nothing commits until `done`). This makes
        # `baseline_tree != HEAD^{tree}`, so an assertion here can't pass
        # merely because the fixture happened to equal HEAD.
        (self.proj / "src").mkdir()
        (self.proj / "src" / "from_earlier_stage.py").write_text("earlier\n", encoding="utf-8")
        _git(self.proj, "add", "-A")
        # Snapshot the baseline tree exactly as implementation.md Step 1 does.
        wt = subprocess.run(["git", "-C", str(self.proj), "write-tree"],
                            capture_output=True, text=True, env=e2e_lib.GIT_ENV)
        self.baseline_tree = wt.stdout.strip()
        self.assertTrue(self.baseline_tree)
        head_tree = subprocess.run(["git", "-C", str(self.proj), "rev-parse", "HEAD^{tree}"],
                                   capture_output=True, text=True, env=e2e_lib.GIT_ENV).stdout.strip()
        self.assertNotEqual(self.baseline_tree, head_tree)

    def tearDown(self):
        self._tmp.cleanup()

    def _blob_at(self, tree, path):
        """The blob content `path` has inside `tree` (empty string if absent)."""
        r = subprocess.run(["git", "-C", str(self.proj), "cat-file", "-p", f"{tree}:{path}"],
                           capture_output=True, text=True, env=e2e_lib.GIT_ENV)
        return r.stdout if r.returncode == 0 else None

    def _index_blob(self, path):
        """The blob content currently staged for `path` (empty if unstaged/absent)."""
        r = subprocess.run(["git", "-C", str(self.proj), "cat-file", "-p", f":{path}"],
                           capture_output=True, text=True, env=e2e_lib.GIT_ENV)
        return r.stdout if r.returncode == 0 else None

    def _revert(self, path):
        """The exact recipe from implementation.md/test_implementation.md's
        touched_tests/out_of_bounds bullet (7.5.3): check existence in
        `self.baseline_tree` FIRST — never decide from `checkout`'s exit code
        alone. Returns whether the path existed in the baseline tree."""
        exists = subprocess.run(["git", "-C", str(self.proj), "cat-file", "-e",
                                 f"{self.baseline_tree}:{path}"],
                                capture_output=True, text=True, env=e2e_lib.GIT_ENV).returncode == 0
        if exists:
            subprocess.run(["git", "-C", str(self.proj), "checkout", self.baseline_tree, "--", path],
                           capture_output=True, text=True, env=e2e_lib.GIT_ENV, check=True)
        else:
            subprocess.run(["git", "-C", str(self.proj), "rm", "-q", "-f", "--cached", "--", path],
                           capture_output=True, text=True, env=e2e_lib.GIT_ENV)
            (self.proj / path).unlink(missing_ok=True)
        return exists

    def test_checkout_branch_restores_modified_and_staged_tracked_file(self):
        # A path PRESENT in the baseline tree: modify it, stage it (simulating
        # the role re-staging its own edit), then revert. `checkout <tree> --`
        # must succeed and restore BOTH the index and the working tree to the
        # BASELINE's content specifically — not merely "nothing staged
        # afterwards" (which would trivially hold if baseline == HEAD, a
        # simplification this fixture deliberately avoids; see setUp).
        p = "tests/existing.py"
        baseline_content = self._blob_at(self.baseline_tree, p)
        self.assertIsNotNone(baseline_content)
        (self.proj / p).write_text("violation\n", encoding="utf-8")
        _git(self.proj, "add", p)
        existed = self._revert(p)
        self.assertTrue(existed)
        self.assertEqual((self.proj / p).read_text(encoding="utf-8"), baseline_content)
        self.assertEqual(self._index_blob(p), baseline_content)

    def test_fallback_branch_removes_created_and_staged_new_file(self):
        # A path ABSENT from the baseline tree: created and staged inside the
        # turn. The existence check must correctly report it absent, and the
        # removal branch must remove it from both the index and the working
        # tree, leaving no trace — this is the realistic implementor-writes-
        # into-test_paths violation shape.
        p = "tests/new_violation.py"
        self.assertIsNone(self._blob_at(self.baseline_tree, p))
        (self.proj / p).write_text("violation\n", encoding="utf-8")
        _git(self.proj, "add", p)
        existed = self._revert(p)
        self.assertFalse(existed)  # confirms the removal branch was actually exercised
        self.assertFalse((self.proj / p).exists())
        self.assertIsNone(self._index_blob(p))
        self.assertFalse(_tracked(self.proj, p))


class BaselineValidationTestCase(unittest.TestCase):
    """7.5.3 regression guard for `e2e_lib._is_valid_tree` — the check that
    stands between a baseline hash and the destructive revert path. A 40-hex
    string alone is not sufficient (a pruned or otherwise unresolvable object
    looks identical); `cat-file -t` must actually resolve it."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proj = pathlib.Path(self._tmp.name)
        _git(self.proj, "init", "-q")
        (self.proj / "f.txt").write_text("x\n", encoding="utf-8")
        _git(self.proj, "add", "-A")

    def tearDown(self):
        self._tmp.cleanup()

    def test_real_tree_is_valid(self):
        wt = subprocess.run(["git", "-C", str(self.proj), "write-tree"],
                            capture_output=True, text=True, env=e2e_lib.GIT_ENV)
        self.assertTrue(e2e_lib._is_valid_tree(self.proj, wt.stdout.strip()))

    def test_syntactically_plausible_but_nonexistent_hash_is_invalid(self):
        # 40 hex characters, never written to this repo's object store —
        # exactly the shape a pruned baseline tree degrades to.
        self.assertFalse(e2e_lib._is_valid_tree(self.proj, "f" * 40))

    def test_missing_or_empty_value_is_invalid(self):
        self.assertFalse(e2e_lib._is_valid_tree(self.proj, ""))
        self.assertFalse(e2e_lib._is_valid_tree(self.proj, None))

    def test_blob_hash_is_not_a_valid_tree(self):
        # A real, resolvable object — just the wrong TYPE. Confirms the check
        # is `cat-file -t ... == "tree"`, not merely "does this resolve at all".
        h = subprocess.run(["git", "-C", str(self.proj), "hash-object", "-w", "f.txt"],
                           capture_output=True, text=True, env=e2e_lib.GIT_ENV).stdout.strip()
        self.assertTrue(h)
        self.assertFalse(e2e_lib._is_valid_tree(self.proj, h))


if __name__ == "__main__":
    unittest.main()
