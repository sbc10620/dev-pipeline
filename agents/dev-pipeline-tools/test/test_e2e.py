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

    def _write_config(self, tdd, stage_impl=False):
        pass_j = self.canned / "pass.json"
        fail_j = self.canned / "fail.json"
        approve_j = self.canned / "approve.json"
        # `stage_impl`: the implementor's dummy runner also `git add`s its own
        # edit before writing the status JSON — simulates a build_instruction
        # (or the model itself) re-staging mid-turn, which is exactly the
        # scenario the tree-baseline fix (7.5.1) exists to survive.
        impl_stage_cmd = (" && git -C {project_root} add src/impl.txt" if stage_impl else "")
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
                                            + impl_stage_cmd +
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

    def _run(self, tdd, stage_impl=False):
        cfg = self._write_config(tdd, stage_impl=stage_impl)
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
        # Snapshot the baseline tree exactly as implementation.md Step 1 does.
        wt = subprocess.run(["git", "-C", str(self.proj), "write-tree"],
                            capture_output=True, text=True, env=e2e_lib.GIT_ENV)
        self.baseline_tree = wt.stdout.strip()
        self.assertTrue(self.baseline_tree)

    def tearDown(self):
        self._tmp.cleanup()

    def _revert(self, path):
        """The exact recipe from implementation.md/test_implementation.md's
        touched_tests/out_of_bounds bullet, run against `self.baseline_tree`."""
        co = subprocess.run(["git", "-C", str(self.proj), "checkout",
                             self.baseline_tree, "--", path],
                            capture_output=True, text=True, env=e2e_lib.GIT_ENV)
        if co.returncode != 0:
            subprocess.run(["git", "-C", str(self.proj), "rm", "-q", "-f", "--cached", "--", path],
                           capture_output=True, text=True, env=e2e_lib.GIT_ENV)
            (self.proj / path).unlink(missing_ok=True)
        return co

    def test_checkout_branch_restores_modified_and_staged_tracked_file(self):
        # A path PRESENT in the baseline tree: modify it, stage it (simulating
        # the role re-staging its own edit), then revert. `checkout <tree> --`
        # must succeed and restore BOTH the index and the working tree — a
        # bare `git checkout -- <p>` would only restore from the index, which
        # already holds the violating (staged) content, i.e. a no-op.
        p = "tests/existing.py"
        (self.proj / p).write_text("violation\n", encoding="utf-8")
        _git(self.proj, "add", p)
        co = self._revert(p)
        self.assertEqual(co.returncode, 0, co.stderr)
        self.assertEqual((self.proj / p).read_text(encoding="utf-8"), "original\n")
        self.assertFalse(_git_staged(self.proj, p))

    def test_fallback_branch_removes_created_and_staged_new_file(self):
        # A path ABSENT from the baseline tree: created and staged inside the
        # turn. `checkout <tree> --` must FAIL (nothing to check out), and the
        # `||` fallback must remove it from both the index and the working
        # tree, leaving no trace — this is the realistic implementor-writes-
        # into-test_paths violation shape.
        p = "tests/new_violation.py"
        (self.proj / p).write_text("violation\n", encoding="utf-8")
        _git(self.proj, "add", p)
        co = self._revert(p)
        self.assertNotEqual(co.returncode, 0)  # confirms the fallback branch was actually exercised
        self.assertFalse((self.proj / p).exists())
        self.assertFalse(_git_staged(self.proj, p))
        self.assertFalse(_tracked(self.proj, p))


def _git_staged(proj, path):
    r = subprocess.run(["git", "-C", str(proj), "diff", "--cached", "--name-only", "--", path],
                       capture_output=True, text=True, env=e2e_lib.GIT_ENV)
    return bool(r.stdout.strip())


if __name__ == "__main__":
    unittest.main()
