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

    def _use_subdirectory_layout(self):
        """Rebuild the fixture with the project root a STRICT SUBDIRECTORY of the
        repository, and point `self.proj` at it.

        This is the layout where work_root != the repository root and where the
        two git path namespaces diverge — every defect in this series that
        deleted or leaked something lived there, and the default fixture (repo
        root == project root) cannot reach any of them.
        """
        root = pathlib.Path(self._tmp.name)
        repo = root / "repo"
        proj = repo / "sub"
        proj.mkdir(parents=True)
        (repo / ".gitignore").write_text("sub/.dev-pipeline/\n", encoding="utf-8")
        (proj / "README.md").write_text("# e2e target\n", encoding="utf-8")
        _git(repo, "init", "-q")
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.email=e2e@x", "-c", "user.name=e2e",
             "commit", "-q", "-m", "baseline")
        self.proj = proj
        return repo

    def _run(self, tdd, stage_impl=False, violate_once=False, worktree=False):
        cfg = self._write_config(tdd, stage_impl=stage_impl, violate_once=violate_once)
        plan = self._write_plan(tdd)
        return e2e_lib.run_pipeline_to_done(
            project_root=self.proj, driver_path=DRIVER,
            plan_path=plan, config_path=cfg, tdd_mode=tdd, worktree=worktree)

    # -- the two cases -----------------------------------------------------

    def test_tdd_full_run(self):
        s = self._run(tdd=True)
        self.assertEqual(s["final_state"], "done", s)
        # full TDD sequence, in order, no retries
        self.assertEqual(
            s["trace"],
            ["init", "test_implementation", "red_test", "implementation", "test", "review", "done"])
        self.assertEqual(s["iterations"],
                         {"test": 0, "review": 0, "test_implementation": 0, "environment": 0})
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

    def test_tdd_full_run_in_subdirectory_layout(self):
        """The same TDD run with project_root a STRICT SUBDIRECTORY of the repo.

        8.0.0 made `prepare-review-diff` emit `--relative`, so the reviewer reads
        paths in the same namespace as `test_paths` and the manifest. That
        matters ONLY in this layout: with repo root == project root the two
        namespaces coincide and the assertion cannot fail (which is why
        `test_tdd_full_run` above, on the default fixture, never covered it).

        The pairing is what makes it bite: the run must be TDD (so `test_paths`
        exists and a test-file finding can be routed at all) AND in a
        subdirectory (so a repo-root-relative path would read `sub/tests/…`).
        The prior subdirectory e2e was `tdd=False` and asserted nothing about
        the diff, so this exact combination was unexercised.
        """
        repo = self._use_subdirectory_layout()
        s = self._run(tdd=True)
        self.assertEqual(s["final_state"], "done", s)
        self.assertEqual(
            s["trace"],
            ["init", "test_implementation", "red_test", "implementation", "test", "review", "done"])
        # work_root-relative — `tests/gen.txt`, NOT `sub/tests/gen.txt`. This is
        # the namespace cmd_advance matches against test_paths to decide which
        # role fixes a finding; the repo-root spelling misroutes a test finding
        # to the implementor, which cannot edit tests, and the run ends `failed`.
        self.assertIn("tests/gen.txt", s["review_diff_paths"])
        self.assertIn("src/impl.txt", s["review_diff_paths"])
        # …while the commit itself is reported repository-root-relative.
        self.assertEqual(_committed_files(repo), ["sub/src/impl.txt", "sub/tests/gen.txt"])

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

    def test_worktree_run_merges_back_and_cleans_up(self):
        """The first end-to-end exercise of --worktree.

        Until 7.10.1 `finalize-worktree`/`cleanup-worktree` were only ever
        reached from unit tests, and the bug that hid there — cleanup passing
        work_root where `git worktree remove` needs the CHECKOUT ROOT, so the
        checkout and branch leaked on every run — was invisible to this suite.

        Runs in the SUBDIRECTORY layout deliberately: with repo root == project
        root the two paths coincide and this test cannot fail, which is exactly
        how the bug survived (verified — the repo-root version passes with the
        fix reverted).
        """
        repo = self._use_subdirectory_layout()
        s = self._run(tdd=False, worktree=True)
        self.assertEqual(s["final_state"], "done", s)
        # The run edited an isolated checkout, not the project's own tree.
        self.assertNotEqual(pathlib.Path(s["work_root"]), self.proj)
        self.assertIsNotNone(s["commit"])

        # …and its commit landed in project_root as a fast-forward.
        self.assertTrue(s["finalize"]["merged"], s["finalize"])
        # Repository-root-relative here: the project root is `sub/`.
        self.assertEqual(_committed_files(repo), ["sub/src/impl.txt"])
        parents = subprocess.run(
            ["git", "-C", str(repo), "rev-list", "--parents", "-1", "HEAD"],
            capture_output=True, text=True, env=e2e_lib.GIT_ENV).stdout.split()
        self.assertEqual(len(parents), 2, "expected linear history, not a merge commit")
        self.assertTrue((self.proj / "src" / "impl.txt").exists())

        # …and the worktree CHECKOUT ROOT + branch are gone, not leaked. Asserting
        # on the checkout root (work_root's parent here) is what makes this bite:
        # cleanup was handed work_root, which `git worktree remove` rejects.
        self.assertTrue(s["cleanup"]["worktree_removed"], s["cleanup"])
        checkout_root = pathlib.Path(
            json.loads((pathlib.Path(s["run_dir"]) / "state.json")
                       .read_text(encoding="utf-8"))["worktree_path"])
        self.assertNotEqual(checkout_root, pathlib.Path(s["work_root"]),
                            "fixture wrong: this must be the subdirectory layout")
        self.assertFalse(checkout_root.exists(), "worktree checkout leaked")
        branches = subprocess.run(["git", "-C", str(repo), "branch", "--list",
                                   "dev-pipeline/*"],
                                  capture_output=True, text=True,
                                  env=e2e_lib.GIT_ENV).stdout.strip()
        self.assertEqual(branches, "", f"worktree branch leaked: {branches}")
        listed = subprocess.run(["git", "-C", str(repo), "worktree", "list"],
                                capture_output=True, text=True,
                                env=e2e_lib.GIT_ENV).stdout
        self.assertNotIn("worktrees/", listed, listed)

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


if __name__ == "__main__":
    unittest.main()
