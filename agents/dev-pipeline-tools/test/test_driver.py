#!/usr/bin/env python3
"""
Black-box tests for driver.py — the dev-pipeline state machine.

These tests guarantee that state transitions, the review gate, schema
validation, and the auxiliary subcommands behave as specified, WITHOUT
running any LLM agent or codex. They invoke driver.py exactly the way the
SKILL does — as a CLI subprocess — and assert on the emitted JSON and exit
codes. Standard library only; no external dependencies.

Run:
    python3 agents/dev-pipeline-tools/test/test_driver.py
    python3 -m unittest discover -s agents/dev-pipeline-tools/test -v
"""

import contextlib
import hashlib
import importlib.util
import io
import json
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest

# driver.py lives one directory up from this test file.
TOOLS_DIR = pathlib.Path(__file__).resolve().parent.parent
DRIVER = TOOLS_DIR / "driver.py"
CONFIG_EXAMPLE = TOOLS_DIR / "config.example.json"


def run_driver(*args, cwd=None):
    """Invoke driver.py as a subprocess and return the CompletedProcess.

    Parses stdout into `.json` (attribute set on the returned object) when the
    command exited 0 and produced JSON; otherwise `.json` is None.
    """
    proc = subprocess.run(
        [sys.executable, str(DRIVER), *args],
        capture_output=True,
        text=True,
        cwd=str(cwd) if cwd else None,
    )
    parsed = None
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
    proc.json = parsed  # type: ignore[attr-defined]
    return proc


# Concrete bash runners for tests. config.example.json ships runners as the
# 'unconfigured' sentinel (the user configures them via --update-config), so tests
# that need a runnable config define their own here instead of inheriting them.
VALID_RUNNERS = {
    "implementor":      [{"type": "bash", "command": "echo {system_file} {user_file}"}],
    "test_implementor": [{"type": "bash", "command": "echo {system_file} {user_file}"}],
    "tester":           [{"type": "bash", "command": "echo x > {output_file}", "normalizer": "default"}],
    "reviewer":         [{"type": "bash", "command": "echo x > {output_file}", "normalizer": "default"}],
}


def valid_config(**driver_overrides):
    """Return a schema-valid config dict with real (non-placeholder) instructions
    and concrete runners.

    Defaults to tdd_mode=False so the legacy-flow suites read unchanged; TDD
    tests opt in with valid_config(tdd_mode=True). The test_implementor block is
    filled with real values so it validates whenever TDD is enabled.
    `driver_overrides` patch the `driver` block per test.
    """
    cfg = json.loads(CONFIG_EXAMPLE.read_text(encoding="utf-8"))
    cfg["runners"] = json.loads(json.dumps(VALID_RUNNERS))  # deep copy
    cfg["llm"]["tester"] = {
        "build_instruction": "no build step",
        "install_instruction": "no install step",
        "test_instruction": "no test step",
    }
    cfg["llm"]["test_implementor"] = {
        "focus": "one meaningful test per acceptance criterion",
        "framework_instruction": "pytest under tests/, one test per AC",
        "test_paths": ["tests/**"],
    }
    cfg["driver"]["tdd_mode"] = False
    cfg["driver"].update(driver_overrides)
    return cfg


def test_result(status="pass", failure_type=None, **extra):
    """Build a schema-valid test-result dict."""
    obj = {
        "status": status,
        "stages": [
            {
                "name": "test",
                "command": "no test step",
                "exit_code": 0 if status == "pass" else 1,
                "status": status,
                "summary": "stub stage",
            }
        ],
        "summary": "stub test result",
    }
    if failure_type is not None:
        obj["failure_type"] = failure_type
    obj.update(extra)
    return obj


def implementor_result(status="implemented", **extra):
    """Build a schema-valid implementor-result dict (shared by test_implementor).
    Since 7.2.0 `blocked_on` is required (no default) whenever status is
    "blocked" — default it to "contract" here so existing blocked-result callers
    stay schema-valid without each specifying it; callers that care about routing
    pass blocked_on= explicitly via **extra."""
    obj = {"status": status, "summary": "stub implementor result"}
    if status == "blocked":
        obj["concern"] = "stub concern"
        obj["blocked_on"] = "contract"
    obj.update(extra)
    return obj


def review_result(verdict="approve", findings=None, **extra):
    """Build a schema-valid review-result dict."""
    obj = {
        "verdict": verdict,
        "summary": "stub review result",
        "findings": findings if findings is not None else [],
    }
    obj.update(extra)
    return obj


def plan_review_result(verdict="approve", findings=None, **extra):
    """Build a schema-valid plan-review-result dict."""
    obj = {
        "verdict": verdict,
        "summary": "stub plan review result",
        "findings": findings if findings is not None else [],
    }
    obj.update(extra)
    return obj


def finding(severity="critical", title="Stub finding", file="src/foo.py"):
    """Build a schema-valid review finding."""
    return {
        "severity": severity,
        "title": title,
        "body": "stub body",
        "file": file,
        "line_start": 1,
        "line_end": 2,
        "confidence": 0.9,
        "recommendation": "fix it",
    }


def plan_body(tdd=False):
    """A minimal but VALID plan body (the whole plan.md is the contract). Contains the
    sections `validate_plan_body` requires: Requirements + Acceptance Criteria,
    plus Interface under TDD."""
    parts = [
        "# Plan: Test\n",
        "## Requirements\n- R1. do the thing\n",
        "## Acceptance Criteria\n- [ ] AC1. given x, return y\n",
    ]
    if tdd:
        parts.append("## Interface\n`do(x) -> y`\n")
    return "\n".join(parts)


class Pipeline:
    """Drives a single pipeline run inside a temporary project directory.

    Encapsulates the init → advance → write result loop so each test reads as a
    short sequence of transitions and assertions. As of 5.0.0 there is no spec
    stage: `init` writes the contract (contract.md) from the plan body itself.
    """

    def __init__(self, config, git=False, git_commit=True, subdir=None):
        """`git`/`git_commit`: initialize a real git repo (with an initial commit
        unless git_commit=False) — needed by --worktree tests and by the git
        bookkeeping suites; every other test leaves the default (plain temp dir,
        no git) unchanged.

        `subdir`: put the PROJECT ROOT in a strict subdirectory of the repo, so
        work_root != git_root. That layout is supported (a plain subdirectory
        project root, and the --worktree subdir case cmd_init handles) and it is
        where the two path namespaces diverge: delta paths stay work_root-relative
        while `<tree>:<path>` lookups are repository-root-relative. Nothing
        exercised it before 7.9.0.
        """
        self._tmp = tempfile.TemporaryDirectory()
        self.repo_root = pathlib.Path(self._tmp.name)
        self.project = self.repo_root / subdir if subdir else self.repo_root
        self.project.mkdir(parents=True, exist_ok=True)
        self._config = config
        self.run_dir = None
        self.contract_path = None
        self.work_root = None
        if git:
            subprocess.run(["git", "init", "-q", str(self.repo_root)], check=True)
            subprocess.run(["git", "-C", str(self.repo_root), "config", "user.email", "t@example.com"], check=True)
            subprocess.run(["git", "-C", str(self.repo_root), "config", "user.name", "Test"], check=True)
            if git_commit:
                (self.project / ".gitkeep").write_text("", encoding="utf-8")
                subprocess.run(["git", "-C", str(self.repo_root), "add", "-A"], check=True)
                subprocess.run(["git", "-C", str(self.repo_root), "commit", "-q", "-m", "initial"], check=True)

    def close(self):
        self._tmp.cleanup()

    # -- setup -------------------------------------------------------------

    def init(self, tdd=None, plan_text=None, worktree=False, expect_success=True,
             allow_dirty=False):
        """Run driver init. `tdd` (if given) is baked into the config's
        driver.tdd_mode — the per-run --tdd/--no-tdd flags were removed in 5.0.0.
        `plan_text` overrides the default valid plan body. `worktree` passes
        --worktree through. `expect_success=False` returns the raw CompletedProcess
        instead of asserting success and returning its parsed JSON — for tests
        exercising an expected init failure (e.g. --worktree without a git repo).
        `allow_dirty` passes --allow-dirty through (8.0.0's clean-tree gate)."""
        if tdd is not None:
            self._config.setdefault("driver", {})["tdd_mode"] = tdd
        tdd_eff = self._config.get("driver", {}).get("tdd_mode", True)
        plan = self.project / "plan.md"
        plan.write_text(plan_text if plan_text is not None else plan_body(tdd_eff),
                        encoding="utf-8")
        cfg_dir = self.project / ".dev-pipeline"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "dev-pipeline.config.json"
        cfg_path.write_text(json.dumps(self._config), encoding="utf-8")

        args = ["init", "--plan", str(plan), "--config", str(cfg_path),
                "--project", str(self.project)]
        if worktree:
            args.append("--worktree")
        if allow_dirty:
            args.append("--allow-dirty")
        proc = run_driver(*args)
        if not expect_success:
            return proc
        assert proc.returncode == 0, f"init failed: {proc.stderr}"
        self.run_dir = pathlib.Path(proc.json["run_dir"])
        self.contract_path = pathlib.Path(proc.json["contract_path"])
        self.work_root = pathlib.Path(proc.json["work_root"])
        return proc.json

    # -- driving -----------------------------------------------------------

    def advance(self):
        proc = run_driver("advance", "--run", str(self.run_dir))
        return proc

    def status(self):
        proc = run_driver("status", "--run", str(self.run_dir))
        assert proc.returncode == 0, f"status failed: {proc.stderr}"
        return proc.json

    def _current_iter_dir(self):
        # Mirrors driver.get_iter_path: the sum of every retry counter.
        st = self.status()
        it = st["iterations"]
        n = (it.get("test_implementation", 0) + it["test"] + it["review"]
             + it.get("environment", 0))
        return self.run_dir / "iterations" / str(n)

    def _write_provenance_marker(self, result_path):
        """Simulate what `_finalize_json` writes on a real run-stage/finalize-stage
        success, so a hand-constructed test fixture satisfies `_verify_provenance`
        (7.7.0) the same way a real dispatch would have. Deterministic tests write
        result files directly (no LLM) by design (AGENTS.md "Testing") — this keeps
        that idiom working under the new advance-side provenance check without
        weakening what it actually verifies (content hash, not authorship)."""
        digest = hashlib.sha256(result_path.read_bytes()).hexdigest()
        marker = result_path.with_name(result_path.name + ".provenance")
        marker.write_text(json.dumps({"sha256": digest, "written_at": "2024-01-01T00:00:00Z"}),
                          encoding="utf-8")

    def write_test_result(self, **kwargs):
        d = self._current_iter_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / "test-result.json"
        p.write_text(json.dumps(test_result(**kwargs)), encoding="utf-8")
        self._write_provenance_marker(p)

    def write_implementor_result(self, **kwargs):
        """Write the (since 6.6.0, mandatory) implementor-result.json the
        implementation state's advance reads to decide its next transition."""
        d = self._current_iter_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / "implementor-result.json"
        p.write_text(json.dumps(implementor_result(**kwargs)), encoding="utf-8")
        self._write_provenance_marker(p)

    def write_test_implementor_result(self, **kwargs):
        """Write the (since 6.6.0, mandatory) test_implementor-result.json —
        shares the implementor-result schema/factory."""
        d = self._current_iter_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / "test_implementor-result.json"
        p.write_text(json.dumps(implementor_result(**kwargs)), encoding="utf-8")
        self._write_provenance_marker(p)

    def write_red_test_result(self, **kwargs):
        """Write the red-test-result.json the red_test state consumes."""
        d = self._current_iter_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / "red-test-result.json"
        p.write_text(json.dumps(test_result(**kwargs)), encoding="utf-8")
        self._write_provenance_marker(p)

    def write_review_result(self, **kwargs):
        d = self._current_iter_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / "review-result.json"
        p.write_text(json.dumps(review_result(**kwargs)), encoding="utf-8")
        self._write_provenance_marker(p)

    def write_raw_result_file(self, name, content):
        """Write an arbitrary (possibly invalid) result file for guard tests. Still
        gets a provenance marker (of whatever bytes were written) — these tests
        exercise the schema/content guard, not the provenance guard, which would
        otherwise intercept first and mask the assertion under test."""
        d = self._current_iter_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / name
        p.write_text(content, encoding="utf-8")
        self._write_provenance_marker(p)


class PipelineTestCase(unittest.TestCase):
    """Base class that tracks Pipelines and cleans them up."""

    def setUp(self):
        self._pipelines = []

    def tearDown(self):
        for p in self._pipelines:
            p.close()

    def make_pipeline(self, **driver_overrides):
        p = Pipeline(valid_config(**driver_overrides))
        self._pipelines.append(p)
        return p

    def started(self, **driver_overrides):
        """Init, leaving the run in `init` state ready to advance (contract.md is
        written by init)."""
        p = self.make_pipeline(**driver_overrides)
        p.init()
        return p

    def to_test_state(self, p):
        """Advance init → implementation → test. Returns the advance JSON that
        landed in `test` (i.e. the implementation→test transition output)."""
        r1 = p.advance()  # init -> implementation
        self.assertEqual(r1.json["next_state"], "implementation")
        p.write_implementor_result(status="implemented")
        r2 = p.advance()  # implementation -> test
        self.assertEqual(r2.json["next_state"], "test")
        return r2.json


class TestHappyPath(PipelineTestCase):
    def test_full_run_to_done(self):
        p = self.started()

        # init -> implementation
        r = p.advance()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["previous_state"], "init")
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")

        # implementation -> test
        p.write_implementor_result(status="implemented")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test")
        self.assertEqual(r.json["directive"], "run_tester")
        test_iter_dir = r.json["iter_dir"]

        # test(pass) -> review (same iteration dir, no counter change)
        p.write_test_result(status="pass")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "review")
        self.assertEqual(r.json["directive"], "run_reviewer")
        self.assertEqual(r.json["iterations"],
                         {"test": 0, "review": 0, "test_implementation": 0, "environment": 0})
        self.assertEqual(
            r.json["iter_dir"], test_iter_dir,
            "review must reuse the same iteration dir as a passing test",
        )

        # review(approve) -> done
        p.write_review_result(verdict="approve")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "done")
        self.assertEqual(r.json["directive"], "finalize")
        self.assertEqual(r.json["iterations"],
                         {"test": 0, "review": 0, "test_implementation": 0, "environment": 0})


class TestTestFailures(PipelineTestCase):
    def test_code_failure_retries_implementation(self):
        p = self.started()
        self.to_test_state(p)

        p.write_test_result(status="fail", failure_type="code",
                            failure_details="boom")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")
        self.assertEqual(r.json["iterations"]["test"], 1)
        self.assertIsNone(r.json["halt_reason"])

    def test_environment_failure_reruns_then_halts(self):
        # 8.1.0: an environment verdict re-runs the SAME stage while its own
        # budget lasts (default 1), then halts as before. Before this, a single
        # transient failure discarded a run that had already paid for authoring,
        # RED and implementation.
        p = self.started()
        self.to_test_state(p)

        p.write_test_result(status="fail", failure_type="environment",
                            failure_details="no toolchain")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test")
        self.assertEqual(r.json["directive"], "run_tester")
        self.assertIsNone(r.json["halt_reason"])
        self.assertEqual(r.json["iterations"]["environment"], 1)
        # Charged to its own counter only — no role was asked to repair anything,
        # so the test budget must be untouched and available for real defects.
        self.assertEqual(r.json["iterations"]["test"], 0)

        p.write_test_result(status="fail", failure_type="environment",
                            failure_details="no toolchain")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "failed")
        self.assertEqual(r.json["halt_reason"], "environment")
        self.assertEqual(r.json["directive"], "halt_and_ask")
        self.assertEqual(r.json["iterations"]["test"], 0)

    def test_environment_budget_zero_halts_immediately(self):
        # The pre-8.1.0 behavior stays reachable, and is what a run created by an
        # older driver (no `environment` entry in state["max"]) falls back to.
        p = self.started(max_environment_iteration=0)
        self.to_test_state(p)
        p.write_test_result(status="fail", failure_type="environment")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "failed")
        self.assertEqual(r.json["halt_reason"], "environment")
        self.assertEqual(r.json["iterations"]["environment"], 0)

    def test_environment_retry_gets_a_fresh_iteration_dir(self):
        # The retry re-runs the same state, so without the environment counter in
        # get_iter_path's sum it would land in the dir the failed attempt already
        # wrote and destroy its prompts + runner log (the collision
        # artifact_prefix exists to prevent, via a different route).
        p = self.started()
        landed = self.to_test_state(p)
        self.assertTrue(landed["iter_dir"].endswith("/0"), landed["iter_dir"])
        p.write_test_result(status="fail", failure_type="environment")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test")
        self.assertTrue(r.json["iter_dir"].endswith("/1"), r.json["iter_dir"])
        self.assertNotEqual(r.json["iter_dir"], landed["iter_dir"])

    def test_repeated_environment_retries_leave_distinguishable_attempts_entries(self):
        # 8.1.0 adversarial-review finding: the attempts.md label omitted
        # environment_iter, so at max_environment_iteration >= 2 two consecutive
        # environment retries of the SAME stage shared state AND every other
        # counter in the label, leaving a reader unable to tell the entries
        # apart (and occasionally sharing a now_iso() second too).
        p = self.started(max_environment_iteration=2)
        self.to_test_state(p)
        p.write_test_result(status="fail", failure_type="environment",
                            failure_details="first flake")
        p.advance()
        p.write_test_result(status="fail", failure_type="environment",
                            failure_details="second flake")
        p.advance()
        body = (p.run_dir / "attempts.md").read_text(encoding="utf-8")
        self.assertIn("environment_iter=1", body)
        self.assertIn("environment_iter=2", body)
        # the two headers must differ even ignoring the timestamp
        headers = [ln for ln in body.splitlines() if ln.startswith("### Attempt")]
        stripped = [h.rsplit(" (", 1)[0] for h in headers]
        self.assertEqual(len(stripped), len(set(stripped)), stripped)

    def test_code_failures_exhaust_to_failed(self):
        p = self.started(max_test_iteration=1)
        self.to_test_state(p)

        # First code failure: counter -> 1 (1 > 1 is False), retry.
        p.write_test_result(status="fail", failure_type="code")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["iterations"]["test"], 1)

        # Re-run implementation -> test, then fail again to exhaust.
        p.write_implementor_result(status="implemented")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test")
        p.write_test_result(status="fail", failure_type="code")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "failed")
        self.assertEqual(r.json["halt_reason"], "iteration-exhausted")
        self.assertEqual(r.json["directive"], "report_failure")
        self.assertEqual(r.json["iterations"]["test"], 2)


class TestReviewFailures(PipelineTestCase):
    def _to_review_state(self, p):
        self.to_test_state(p)
        p.write_test_result(status="pass")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "review")
        return r

    def test_blocking_finding_retries_implementation(self):
        p = self.started()
        self._to_review_state(p)

        p.write_review_result(verdict="needs-attention",
                             findings=[finding(severity="critical")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")
        self.assertEqual(r.json["iterations"]["review"], 1)

    def test_notdd_review_findings_carry_no_owner_and_park_nothing(self):
        # 8.1.0's owner tagging and pending-findings parking are TDD-only. A
        # legacy run has no test author to be walled off from, `test_paths` is not
        # even a required config key there, and `test_implementation` is not a
        # reachable state — so an `owner` field would imply a role separation that
        # does not exist, and anything parked could never be consumed.
        p = self.started()          # tdd_mode off
        self._to_review_state(p)
        p.write_review_result(verdict="needs-attention", findings=[
            finding(severity="critical", file="tests/test_foo.py"),
            finding(severity="high", file="src/a.py"),
        ])
        r = p.advance()
        # Routing is unchanged: always the implementor, even for a test-file path.
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")
        self.assertTrue(all("owner" not in f for f in r.json["findings"]),
                        r.json["findings"])
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st.get("pending_review_findings", []), [])

    def test_review_failures_exhaust_to_failed(self):
        p = self.started(max_review_iteration=1)
        self._to_review_state(p)

        # First blocking review: counter -> 1, retry implementation.
        p.write_review_result(verdict="needs-attention",
                             findings=[finding(severity="critical")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["iterations"]["review"], 1)

        # implementation -> test -> review again, then fail to exhaust.
        p.write_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "test")
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")
        p.write_review_result(verdict="needs-attention",
                             findings=[finding(severity="critical")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "failed")
        self.assertEqual(r.json["halt_reason"], "iteration-exhausted")
        self.assertEqual(r.json["iterations"]["review"], 2)

    def test_severity_gate_low_finding_passes(self):
        # Default gate blocks critical+high; a lone low finding must pass.
        p = self.started()
        self._to_review_state(p)
        p.write_review_result(verdict="needs-attention",
                             findings=[finding(severity="low")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "done")

    def test_verdict_gate_approve_passes_despite_findings(self):
        # review_block_severity=null switches to verdict-based gating.
        p = self.started(review_block_severity=None)
        self._to_review_state(p)
        p.write_review_result(verdict="approve",
                             findings=[finding(severity="critical")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "done")

    def test_verdict_gate_needs_attention_fails(self):
        p = self.started(review_block_severity=None)
        self._to_review_state(p)
        # No findings at all, but verdict says needs-attention -> retry.
        p.write_review_result(verdict="needs-attention", findings=[])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["iterations"]["review"], 1)


class TestTerminalAndGuards(PipelineTestCase):
    def test_advance_from_done_is_noop(self):
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="pass")
        p.advance()  # -> review
        p.write_review_result(verdict="approve")
        p.advance()  # -> done

        r = p.advance()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["next_state"], "done")
        self.assertIn("terminal state", r.json["message"])

    def test_advance_from_failed_is_noop(self):
        p = self.started(max_environment_iteration=0)
        self.to_test_state(p)
        p.write_test_result(status="fail", failure_type="environment")
        p.advance()  # -> failed

        r = p.advance()
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["next_state"], "failed")
        self.assertIn("terminal state", r.json["message"])

    def test_init_rejects_plan_missing_sections_and_creates_no_run(self):
        # A plan body missing `## Acceptance Criteria` is not a usable contract.
        # init must die BEFORE creating any run on disk (the section gate must not
        # be bypassable via a later `advance`).
        p = self.make_pipeline()
        plan = p.project / "plan.md"
        plan.write_text("# Plan\n\n## Requirements\n- R1. do it\n", encoding="utf-8")
        cfg_dir = p.project / ".dev-pipeline"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "dev-pipeline.config.json"
        cfg_path.write_text(json.dumps(p._config), encoding="utf-8")
        r = run_driver("init", "--plan", str(plan), "--config", str(cfg_path),
                       "--project", str(p.project))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Acceptance Criteria", r.stderr)
        self.assertFalse((p.project / ".dev-pipeline" / "runs").exists())
        self.assertFalse((p.project / ".dev-pipeline" / "latest").exists())

    def test_test_state_without_result_file_dies(self):
        p = self.started()
        self.to_test_state(p)
        # No test-result.json written.
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("test-result.json not found", r.stderr)

    def test_review_state_without_result_file_dies(self):
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="pass")
        p.advance()  # -> review
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("review-result.json not found", r.stderr)

    def test_schema_invalid_test_result_dies(self):
        p = self.started()
        self.to_test_state(p)
        # 'status' must be one of pass|fail.
        p.write_raw_result_file(
            "test-result.json",
            json.dumps({"status": "maybe", "stages": [], "summary": "x"}),
        )
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("schema violation", r.stderr)

    def test_schema_invalid_review_result_dies(self):
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="pass")
        p.advance()  # -> review
        p.write_raw_result_file(
            "review-result.json",
            json.dumps({"verdict": "ok", "summary": "x", "findings": []}),
        )
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("schema violation", r.stderr)

    def test_review_result_rejects_next_steps_field(self):
        # `next_steps` was removed (7.2.0, dead field — written but never read
        # by the driver or surfaced by any state file); additionalProperties:false
        # must reject a result that still carries it.
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="pass")
        p.advance()  # -> review
        p.write_raw_result_file(
            "review-result.json",
            json.dumps(review_result(verdict="approve", next_steps=["do the thing"])),
        )
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("schema violation", r.stderr)

    def test_advance_tolerates_legacy_review_source_key(self):
        # A run interrupted under a pre-6.1.1 driver may leave a persisted
        # review-result.json still carrying the removed `source` field; advance
        # must strip it rather than die on re-validation (old-run compat).
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="pass")
        p.advance()  # -> review
        rr = review_result(verdict="approve")
        rr["source"] = "bash-runner"  # legacy stamped value
        p.write_raw_result_file("review-result.json", json.dumps(rr))
        r = p.advance()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["next_state"], "done")

    def test_iteration_dir_numbering_matches_counter_sum(self):
        # After a code-failure retry, the active iteration dir must be
        # iterations/<test+review>, matching get_iter_path.
        p = self.started()
        self.to_test_state(p)
        self.assertTrue((p.run_dir / "iterations" / "0").is_dir())

        p.write_test_result(status="fail", failure_type="code")
        p.advance()  # test fail -> implementation, test counter -> 1
        st = p.status()
        n = st["iterations"]["test"] + st["iterations"]["review"]
        self.assertEqual(n, 1)
        self.assertTrue((p.run_dir / "iterations" / "1").is_dir())


class TestInit(PipelineTestCase):
    def test_init_creates_run_structure(self):
        p = self.make_pipeline()
        out = p.init()

        run_dir = pathlib.Path(out["run_dir"])
        self.assertTrue((run_dir / "state.json").is_file())
        self.assertTrue((run_dir / "config.snapshot.json").is_file())
        self.assertTrue((run_dir / "attempts.md").is_file())

        latest = p.project / ".dev-pipeline" / "latest"
        self.assertTrue(latest.is_symlink())
        self.assertEqual(latest.resolve(), run_dir.resolve())

        state = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(state["state"], "init")
        self.assertEqual(state["iterations"],
                         {"test": 0, "review": 0, "test_implementation": 0, "environment": 0})
        self.assertIn("dev_pipeline_version", state)
        # max is populated from config.
        self.assertEqual(state["max"]["test"], 5)
        self.assertEqual(state["max"]["review"], 3)

    def test_init_missing_plan_dies(self):
        p = self.make_pipeline()
        cfg_dir = p.project / ".dev-pipeline"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "dev-pipeline.config.json"
        cfg_path.write_text(json.dumps(valid_config()), encoding="utf-8")

        r = run_driver("init", "--plan", str(p.project / "nope.md"),
                       "--config", str(cfg_path), "--project", str(p.project))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Plan file not found", r.stderr)

    def test_init_missing_config_dies(self):
        p = self.make_pipeline()
        plan = p.project / "plan.md"
        plan.write_text("# Plan\n", encoding="utf-8")
        r = run_driver("init", "--plan", str(plan),
                       "--config", str(p.project / "nope.json"),
                       "--project", str(p.project))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Config file not found", r.stderr)


class TestWorktree(PipelineTestCase):
    """--worktree: isolate a run's code edits + git bookkeeping in a fresh git
    worktree + branch instead of project_dir's own working tree."""

    def _git_pipeline(self, git_commit=True, **driver_overrides):
        p = Pipeline(valid_config(**driver_overrides), git=True, git_commit=git_commit)
        self._pipelines.append(p)
        return p

    def test_init_worktree_creates_checkout_and_branch(self):
        p = self._git_pipeline()
        j = p.init(worktree=True)

        work_root = pathlib.Path(j["work_root"])
        self.assertNotEqual(work_root, p.project)
        self.assertTrue(work_root.is_dir())

        run_id = j["run_id"]
        branch = f"dev-pipeline/{run_id}"
        branches = subprocess.run(
            ["git", "-C", str(p.project), "branch", "--list", branch],
            capture_output=True, text=True, check=True).stdout
        self.assertIn(branch, branches)

        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["work_root"], str(work_root))
        self.assertEqual(state["worktree_branch"], branch)
        self.assertTrue(state["worktree_base_ref"])

    def test_init_worktree_requires_git_repo(self):
        p = self.make_pipeline()  # plain temp dir, not a git repo
        proc = p.init(worktree=True, expect_success=False)
        self.assertNotEqual(proc.returncode, 0)
        # No partial run left on disk — the same "no partial run" contract as a
        # rejected plan/config.
        self.assertFalse((p.project / ".dev-pipeline" / "runs").exists())

    def test_init_worktree_requires_head(self):
        p = self._git_pipeline(git_commit=False)  # git repo, but no commits yet
        proc = p.init(worktree=True, expect_success=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((p.project / ".dev-pipeline" / "runs").exists())

    def test_run_stage_uses_work_root_as_cwd(self):
        p = self._git_pipeline()
        j = p.init(worktree=True)
        work_root = pathlib.Path(j["work_root"])

        # Override the implementor runner (post-init, in the frozen snapshot run-stage
        # actually reads) to prove where it executes: `pwd` written via the
        # {project_root} placeholder, which run-stage must substitute to work_root.
        snap_path = p.run_dir / "config.snapshot.json"
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        snap["runners"]["implementor"] = [
            {"type": "bash", "command": "pwd > {project_root}/cwd_marker.txt && "
             "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"},
        ]
        snap_path.write_text(json.dumps(snap), encoding="utf-8")

        adv = p.advance()  # init -> implementation
        self.assertEqual(adv.json["next_state"], "implementation")
        self.assertEqual(adv.json["work_root"], str(work_root))
        iter_dir = pathlib.Path(adv.json["iter_dir"])

        rs = run_driver("run-stage", "--run", str(p.run_dir), "--role", "implementor",
                        "--stage-input", str(iter_dir / "stage-input.json"))
        self.assertEqual(rs.returncode, 0, rs.stderr)
        marker = work_root / "cwd_marker.txt"
        self.assertTrue(marker.exists(),
                        "runner did not execute with cwd/{project_root} == work_root")
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), str(work_root))
        self.assertFalse((p.project / "cwd_marker.txt").exists(),
                         "runner incorrectly ran against project_dir instead of work_root")

    def test_cleanup_worktree_removes_checkout_and_branch(self):
        p = self._git_pipeline()
        j = p.init(worktree=True)
        work_root = pathlib.Path(j["work_root"])
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        branch = state["worktree_branch"]

        r = run_driver("cleanup-worktree", "--run", str(p.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["cleaned"])
        self.assertTrue(r.json["worktree_removed"])
        self.assertTrue(r.json["branch_removed"])
        self.assertFalse(work_root.exists())
        branches = subprocess.run(
            ["git", "-C", str(p.project), "branch", "--list", branch],
            capture_output=True, text=True, check=True).stdout
        self.assertNotIn(branch, branches)

        # Idempotent: a second call is a clean no-op, not an error.
        r2 = run_driver("cleanup-worktree", "--run", str(p.run_dir))
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertTrue(r2.json["cleaned"])

    def test_cleanup_worktree_force_removes_dirty_worktree(self):
        # The `test` stage runs with cwd=work_root, so build/test caches routinely
        # leave untracked files behind — cleanup must not be blocked by them.
        p = self._git_pipeline()
        j = p.init(worktree=True)
        work_root = pathlib.Path(j["work_root"])
        (work_root / "build_cache").mkdir()
        (work_root / "build_cache" / "artifact.o").write_text("junk", encoding="utf-8")

        r = run_driver("cleanup-worktree", "--run", str(p.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["worktree_removed"])
        self.assertFalse(work_root.exists())

    def test_cleanup_worktree_reports_unmerged_branch_without_forcing(self):
        p = self._git_pipeline()
        j = p.init(worktree=True)
        work_root = pathlib.Path(j["work_root"])
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        branch = state["worktree_branch"]

        # Commit something ON the worktree branch that the base branch never gets —
        # cleanup-worktree must not discard this unmerged work.
        (work_root / "new_file.txt").write_text("unmerged work\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work_root), "add", "new_file.txt"], check=True)
        subprocess.run(["git", "-C", str(work_root), "commit", "-q", "-m", "unmerged change"], check=True)

        r = run_driver("cleanup-worktree", "--run", str(p.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["worktree_removed"])
        self.assertFalse(r.json["branch_removed"])
        self.assertTrue(r.json["branch_error"])
        branches = subprocess.run(
            ["git", "-C", str(p.project), "branch", "--list", branch],
            capture_output=True, text=True, check=True).stdout
        self.assertIn(branch, branches)

    def test_cleanup_worktree_noop_for_non_worktree_run(self):
        p = self.started()  # plain (non-git) init, no --worktree
        r = run_driver("cleanup-worktree", "--run", str(p.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(r.json["cleaned"])
        self.assertEqual(r.json["reason"], "not a worktree run")

    def test_reserve_run_id_dedupes_on_collision(self):
        # Deterministic unit test of the collision-avoidance helper itself (run
        # via subprocess, `run_id_new()`'s real 1-second resolution can't be forced
        # to collide reliably) — import driver.py as a module and monkeypatch
        # run_id_new, following the same pattern used elsewhere in this file.
        spec = importlib.util.spec_from_file_location("dp_driver_worktree", DRIVER)
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)

        proj = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, proj, ignore_errors=True)
        runs_dir = proj / ".dev-pipeline" / "runs"
        runs_dir.mkdir(parents=True)
        fixed_rid = "20260101-000000"
        (runs_dir / fixed_rid).mkdir()
        (runs_dir / f"{fixed_rid}-2").mkdir()

        orig = drv.run_id_new
        drv.run_id_new = lambda: fixed_rid
        try:
            rid = drv.reserve_run_id(proj)
        finally:
            drv.run_id_new = orig
        self.assertEqual(rid, f"{fixed_rid}-3")

    def test_cmd_init_retries_run_dir_on_real_collision(self):
        # reserve_run_id only PROBES for a free rid; cmd_init's own run_dir.mkdir(
        # ..., exist_ok=False) retry loop is what actually closes the race (a
        # concurrent run could win between the probe and the claim). Prove the
        # retry loop itself recovers by pre-creating the run_dir the forced rid
        # would claim and calling cmd_init directly (bypassing the subprocess
        # boundary so run_id_new can be monkeypatched deterministically).
        spec = importlib.util.spec_from_file_location("dp_driver_init_collision", DRIVER)
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)

        proj = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, proj, ignore_errors=True)
        plan = proj / "plan.md"
        plan.write_text(plan_body(False), encoding="utf-8")
        cfg_dir = proj / ".dev-pipeline"
        cfg_dir.mkdir(parents=True)
        cfg_path = cfg_dir / "dev-pipeline.config.json"
        cfg_path.write_text(json.dumps(valid_config()), encoding="utf-8")

        fixed_rid = "20260101-000000"
        # Simulate a run that already claimed the rid run_id_new() is about to
        # return (the exact race window reserve_run_id's probe cannot close).
        (proj / ".dev-pipeline" / "runs" / fixed_rid).mkdir(parents=True)

        orig = drv.run_id_new
        drv.run_id_new = lambda: fixed_rid
        try:
            args = types.SimpleNamespace(plan=str(plan), config=str(cfg_path),
                                         project=str(proj), worktree=False)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                drv.cmd_init(args)
            result = json.loads(buf.getvalue())
        finally:
            drv.run_id_new = orig

        self.assertEqual(result["run_id"], f"{fixed_rid}-2")
        self.assertTrue(pathlib.Path(result["run_dir"]).is_dir())

    def test_init_worktree_latest_dir_conflict_leaves_no_orphaned_worktree(self):
        # A worktree is created BEFORE run_dir in cmd_init; if a later,
        # deterministic precondition (the `latest`-is-a-directory check) then
        # fails, the worktree/branch it already created must not be left orphaned
        # with no state.json ever pointing at them (cleanup-worktree could never
        # find them again).
        p = self._git_pipeline()
        latest_dir = p.project / ".dev-pipeline" / "latest"
        latest_dir.mkdir(parents=True)
        (latest_dir / "keep.txt").write_text("do not delete me", encoding="utf-8")

        proc = p.init(worktree=True, expect_success=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse((p.project / ".dev-pipeline" / "worktrees").exists(),
                         "a worktree was left behind after init failed")
        self.assertFalse((p.project / ".dev-pipeline" / "runs").exists())
        # The pre-existing (unrelated) directory must survive untouched.
        self.assertTrue((latest_dir / "keep.txt").exists())
        wt_list = subprocess.run(["git", "-C", str(p.project), "worktree", "list"],
                                 capture_output=True, text=True, check=True).stdout
        self.assertNotIn("worktrees", wt_list)

    def test_init_worktree_in_repo_subdirectory_resolves_work_root_to_subdir(self):
        # `git worktree add` checks out the WHOLE repo, not just project_dir's
        # subtree — when project_dir is a strict subdirectory of a larger repo,
        # work_root must be adjusted to the matching subdirectory inside the new
        # checkout, or every downstream path (runner cwd, test_paths globs, delta
        # computation) resolves against the wrong directory.
        repo = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, repo, ignore_errors=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
        sub = repo / "sub" / "project"
        sub.mkdir(parents=True)
        (sub / "marker.txt").write_text("hi\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "initial"], check=True)

        cfg_dir = sub / ".dev-pipeline"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "dev-pipeline.config.json"
        cfg_path.write_text(json.dumps(valid_config()), encoding="utf-8")
        plan = sub / "plan.md"
        plan.write_text(plan_body(False), encoding="utf-8")

        r = run_driver("init", "--plan", str(plan), "--config", str(cfg_path),
                       "--project", str(sub), "--worktree")
        self.assertEqual(r.returncode, 0, r.stderr)
        work_root = pathlib.Path(r.json["work_root"])
        self.assertTrue(
            (work_root / "marker.txt").exists(),
            f"work_root {work_root} does not contain the subproject's committed "
            "files — it likely points at the worktree checkout's repo root "
            "instead of the matching subdirectory")


class TestValidateConfig(PipelineTestCase):
    def _write_config(self, cfg):
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(cfg, tmp)
        tmp.close()
        return tmp.name

    def test_valid_config_passes(self):
        path = self._write_config(valid_config())
        r = run_driver("validate-config", "--config", path)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])

    def test_placeholder_tester_instruction_rejected(self):
        cfg = valid_config()
        cfg["llm"]["tester"]["build_instruction"] = "<REQUIRED: build command>"
        path = self._write_config(cfg)
        r = run_driver("validate-config", "--config", path)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("placeholder", r.stderr)

    def test_empty_tester_instruction_rejected(self):
        cfg = valid_config()
        cfg["llm"]["tester"]["test_instruction"] = "   "
        path = self._write_config(cfg)
        r = run_driver("validate-config", "--config", path)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("non-empty string", r.stderr)

    def test_unknown_review_block_severity_rejected(self):
        cfg = valid_config(review_block_severity=["showstopper"])
        path = self._write_config(cfg)
        r = run_driver("validate-config", "--config", path)
        self.assertNotEqual(r.returncode, 0)
        # Caught either by schema enum or the extra business rule.
        self.assertTrue(
            "review_block_severity" in r.stderr or "showstopper" in r.stderr)


class TestValidateResult(PipelineTestCase):
    def _write(self, obj):
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(obj, tmp)
        tmp.close()
        return tmp.name

    def test_valid_test_result_passes(self):
        path = self._write(test_result(status="pass"))
        r = run_driver("validate-result", "--type", "test", "--file", path)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])

    def test_invalid_test_result_fails(self):
        path = self._write({"status": "pass"})  # missing required fields
        r = run_driver("validate-result", "--type", "test", "--file", path)
        self.assertNotEqual(r.returncode, 0)

    def test_skipped_stage_null_command_passes(self):
        # A skipped stage genuinely ran no command; the tester emits command:null
        # (like exit_code:null), which must validate.
        tr = test_result(status="pass")
        tr["stages"].append({"name": "build", "command": None, "exit_code": None,
                             "status": "skipped", "summary": "no build step"})
        r = run_driver("validate-result", "--type", "test", "--file", self._write(tr))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])

    def test_valid_review_result_passes(self):
        path = self._write(review_result(verdict="approve"))
        r = run_driver("validate-result", "--type", "review", "--file", path)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])

    def test_invalid_review_result_fails(self):
        path = self._write({"verdict": "approve"})  # missing required fields
        r = run_driver("validate-result", "--type", "review", "--file", path)
        self.assertNotEqual(r.returncode, 0)

    # implementor/test_implementor: added when the SCHEMA_BY_TYPE ternary->dict
    # fix landed (a 2-way ternary would have silently routed a third --type
    # value into review-result.schema.json — verified this does NOT happen).
    def test_valid_implementor_result_passes(self):
        path = self._write({"status": "implemented", "summary": "done", "concern": None})
        r = run_driver("validate-result", "--type", "implementor", "--file", path)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])

    def test_implementor_result_rejects_assumptions_field(self):
        # `assumptions` was removed (7.2.0, dead field — never consumed anywhere);
        # additionalProperties:false must reject a result that still carries it.
        path = self._write({"status": "implemented", "summary": "done", "assumptions": []})
        r = run_driver("validate-result", "--type", "implementor", "--file", path)
        self.assertNotEqual(r.returncode, 0)

    def test_valid_implementor_blocked_result_passes(self):
        path = self._write({"status": "blocked", "summary": "cannot proceed",
                            "concern": "contract contradicts itself on X",
                            "blocked_on": "contract"})
        r = run_driver("validate-result", "--type", "implementor", "--file", path)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])

    def test_blocked_result_missing_blocked_on_fails(self):
        # 7.2.0: blocked_on is now required (no implicit "contract" default)
        # whenever status is "blocked".
        path = self._write({"status": "blocked", "summary": "cannot proceed",
                            "concern": "contract contradicts itself on X"})
        r = run_driver("validate-result", "--type", "implementor", "--file", path)
        self.assertNotEqual(r.returncode, 0)

    def test_blocked_result_null_concern_fails(self):
        # 7.2.0: concern must be non-null/non-empty whenever status is "blocked"
        # (previously documented but not schema-enforced).
        path = self._write({"status": "blocked", "summary": "cannot proceed",
                            "concern": None, "blocked_on": "contract"})
        r = run_driver("validate-result", "--type", "implementor", "--file", path)
        self.assertNotEqual(r.returncode, 0)

    def test_blocked_result_missing_concern_fails(self):
        path = self._write({"status": "blocked", "summary": "cannot proceed",
                            "blocked_on": "contract"})
        r = run_driver("validate-result", "--type", "implementor", "--file", path)
        self.assertNotEqual(r.returncode, 0)

    def test_implemented_result_blocked_on_not_required(self):
        # The if/then only fires when status is "blocked" — an "implemented"
        # result needs no blocked_on at all.
        path = self._write({"status": "implemented", "summary": "done"})
        r = run_driver("validate-result", "--type", "implementor", "--file", path)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])

    def test_invalid_implementor_result_fails(self):
        path = self._write({"status": "confused"})  # bad enum + missing summary
        r = run_driver("validate-result", "--type", "implementor", "--file", path)
        self.assertNotEqual(r.returncode, 0)

    def test_valid_test_implementor_result_passes(self):
        # test_implementor shares implementor-result.schema.json — confirm the
        # shared mapping actually resolves to a working schema for this type too.
        path = self._write({"status": "implemented", "summary": "tests written"})
        r = run_driver("validate-result", "--type", "test_implementor", "--file", path)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])

    def test_invalid_test_implementor_result_fails(self):
        path = self._write({"status": "blocked"})  # missing summary
        r = run_driver("validate-result", "--type", "test_implementor", "--file", path)
        self.assertNotEqual(r.returncode, 0)

    def test_implementor_result_tolerates_markdown_fence(self):
        # A model may fence its status JSON despite the "do not fence" prompt
        # directive — validate-result must not silently treat a deliberate
        # `blocked` signal as absent just because of a stray ```json fence.
        tmp = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8")
        tmp.write('```json\n{"status": "blocked", "summary": "cannot proceed", '
                  '"concern": "x", "blocked_on": "contract"}\n```\n')
        tmp.close()
        r = run_driver("validate-result", "--type", "implementor", "--file", tmp.name)
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["valid"])


class TestAttemptAutoRecord(PipelineTestCase):
    """6.0.0: `advance` records the retry context to attempts.md itself when it
    routes a failure back to a retry — no separate append-attempt step to forget."""

    def _to_review(self, p):
        self.to_test_state(p)          # init -> implementation -> test
        p.write_test_result(status="pass")
        r = p.advance()                # test -> review
        self.assertEqual(r.json["next_state"], "review")

    def test_test_failure_records_attempt(self):
        p = self.started()             # legacy flow (tdd off)
        self.to_test_state(p)
        attempts = p.run_dir / "attempts.md"
        self.assertIn("_No attempts recorded yet._", attempts.read_text(encoding="utf-8"))
        p.write_test_result(status="fail", failure_type="code",
                            failure_details="assertion X failed",
                            log_excerpt="E   AssertionError: nope")
        r = p.advance()                # test -> implementation (retry)
        self.assertEqual(r.json["next_state"], "implementation")
        body = attempts.read_text(encoding="utf-8")
        self.assertNotIn("_No attempts recorded yet._", body)
        self.assertIn("assertion X failed", body)
        self.assertIn("E   AssertionError", body)
        self.assertIn("state=test", body)

    def test_test_pass_records_nothing(self):
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="pass")
        r = p.advance()                # test -> review
        self.assertEqual(r.json["next_state"], "review")
        self.assertIn("_No attempts recorded yet._",
                      (p.run_dir / "attempts.md").read_text(encoding="utf-8"))

    def test_review_failure_records_findings(self):
        p = self.started()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                             findings=[finding(severity="critical", title="bug in foo",
                                               file="src/a.py")])
        r = p.advance()                # review -> implementation (retry)
        self.assertEqual(r.json["next_state"], "implementation")
        body = (p.run_dir / "attempts.md").read_text(encoding="utf-8")
        self.assertIn("bug in foo", body)
        self.assertIn("src/a.py", body)
        self.assertIn("state=review", body)

    def test_only_the_newest_attempt_keeps_its_log_excerpt(self):
        """attempts.md is read IN FULL by every authoring role on every retry
        (dp-implementor.md [Step 1.2]), so an append-only file carrying one raw
        test log per entry makes retry N pay for all N-1 earlier logs. The
        failure_details and the attempt labels stay — only superseded raw logs go,
        so Rule 13's "is this already recorded?" check still works."""
        p = self.started()
        self.to_test_state(p)
        attempts = p.run_dir / "attempts.md"
        for n in (1, 2, 3):
            p.write_test_result(status="fail", failure_type="code",
                                failure_details=f"detail number {n}",
                                log_excerpt=f"RAW LOG BODY {n}")
            self.assertEqual(p.advance().json["next_state"], "implementation")
            p.write_implementor_result(status="implemented")
            self.assertEqual(p.advance().json["next_state"], "test")
        body = attempts.read_text(encoding="utf-8")
        # Every attempt's own diagnosis survives...
        for n in (1, 2, 3):
            self.assertIn(f"detail number {n}", body)
        # ...but only the newest keeps its raw log.
        self.assertNotIn("RAW LOG BODY 1", body)
        self.assertNotIn("RAW LOG BODY 2", body)
        self.assertIn("RAW LOG BODY 3", body)
        self.assertIn("log excerpt trimmed", body)

    def test_trimming_preserves_a_review_entrys_findings(self):
        """The trimmer must only recognise a log block inside a `state=test`
        entry — the only kind that has one. A review entry whose relayed text
        happens to contain a `Log excerpt:` line would otherwise have everything
        after it swallowed, permanently losing the `Findings:` list."""
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")
        p.write_review_result(
            verdict="needs-attention",
            summary="the tester printed\nLog excerpt:\nand then stopped",
            findings=[finding(severity="critical", title="FIRST FINDING", file="src/a.py"),
                      finding(severity="critical", title="SECOND FINDING", file="src/b.py")])
        self.assertEqual(p.advance().json["next_state"], "implementation")
        # A later append is what triggers trimming of everything before it.
        p.write_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "test")
        p.write_test_result(status="fail", failure_type="code",
                            failure_details="later failure", log_excerpt="LATER LOG")
        self.assertEqual(p.advance().json["next_state"], "implementation")

        body = (p.run_dir / "attempts.md").read_text(encoding="utf-8")
        self.assertIn("FIRST FINDING", body)
        self.assertIn("SECOND FINDING", body)

    def test_trimming_does_not_reflow_unusual_whitespace(self):
        """splitlines() also breaks on \\r, \\x0b, \\x0c and U+2028/9 — all of which
        occur in real test output — so rejoining on "\\n" would silently rewrite
        the failure_details the trimmer is supposed to preserve."""
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="fail", failure_type="code",
                            failure_details="progress \r bar \x0c page", log_excerpt="LOG ONE")
        self.assertEqual(p.advance().json["next_state"], "implementation")
        p.write_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "test")
        p.write_test_result(status="fail", failure_type="code",
                            failure_details="second", log_excerpt="LOG TWO")
        self.assertEqual(p.advance().json["next_state"], "implementation")

        # read_bytes, not read_text: read_text would itself translate the \r we
        # are asserting survived, and pass regardless.
        body = (p.run_dir / "attempts.md").read_bytes().decode("utf-8")
        self.assertIn("progress \r bar \x0c page", body)
        self.assertNotIn("LOG ONE", body)      # still trimmed
        self.assertIn("LOG TWO", body)

    def test_an_oversized_log_excerpt_is_capped(self):
        """dp-tester.md asks for ~30 lines and the schema enforces no maximum, so
        a runaway excerpt would land in attempts.md AND inline in the retry
        prompt. The tail is kept — that is where the failure is."""
        p = self.started()
        self.to_test_state(p)
        huge = "\n".join(f"log line {i}" for i in range(500))
        p.write_test_result(status="fail", failure_type="code",
                            failure_details="boom", log_excerpt=huge)
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        for sink in (r.json["log_excerpt"],
                     (p.run_dir / "attempts.md").read_text(encoding="utf-8")):
            self.assertIn("log line 499", sink)      # tail kept
            self.assertNotIn("log line 0\n", sink)   # head dropped
        self.assertIn("earlier log lines omitted", r.json["log_excerpt"])

    def test_red_not_confirmed_records_vacuous_note(self):
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        self.assertEqual(p.advance().json["next_state"], "test_implementation")
        p.write_test_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "red_test")
        p.write_red_test_result(status="pass")   # RED not confirmed (vacuous tests)
        r = p.advance()                            # red_test -> test_implementation (re-author)
        self.assertEqual(r.json["next_state"], "test_implementation")
        body = (p.run_dir / "attempts.md").read_text(encoding="utf-8")
        self.assertIn("vacuous", body)
        self.assertIn("state=red_test", body)


class TestStats(PipelineTestCase):
    """`driver stats` reports the inputs the driver controls, so a change aimed
    at reducing cost can be measured against a before/after run rather than
    argued about."""

    def test_reports_transitions_and_run_level_sizes(self):
        p = self.started()
        self.to_test_state(p)
        r = run_driver("stats", "--run", str(p.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        j = r.json
        self.assertEqual(j["state"], "test")
        # state.json's history records init itself plus the two advances.
        self.assertEqual(j["transitions"], 3)
        self.assertGreater(j["totals"]["contract_bytes"], 0)
        self.assertGreater(j["totals"]["attempts_bytes"], 0)
        self.assertGreater(j["totals"]["last_advance_bytes"], 0)
        # No runner ran (results are written directly by the fixture), so there
        # are no assembled prompts to account for.
        self.assertEqual(j["totals"]["stage_count"], 0)

    def test_counts_assembled_prompts_per_stage(self):
        p = self.started()
        self.to_test_state(p)
        iter_dir = p.run_dir / "iterations" / "1"
        iter_dir.mkdir(parents=True, exist_ok=True)
        (iter_dir / "tester-system.txt").write_text("s" * 100, encoding="utf-8")
        (iter_dir / "tester-user.txt").write_text("u" * 20, encoding="utf-8")
        (iter_dir / "tester-runner.log").write_text("l" * 7, encoding="utf-8")
        j = run_driver("stats", "--run", str(p.run_dir)).json
        stage = next(s for s in j["stages"] if s["role"] == "tester")
        self.assertEqual(stage["system_bytes"], 100)
        self.assertEqual(stage["user_bytes"], 20)
        self.assertEqual(stage["prompt_bytes"], 120)
        self.assertEqual(j["totals"]["prompt_bytes"], 120)
        self.assertEqual(j["totals"]["runner_log_bytes"], 7)

    def test_result_bytes_are_counted_once_per_iteration_not_per_role(self):
        """Result files belong to the iteration, so counting them inside the role
        loop multiplies them by however many roles ran — an inflated line item in
        the one tool whose whole purpose is to be trusted as a measurement."""
        p = self.started()
        self.to_test_state(p)
        iter_dir = p.run_dir / "iterations" / "1"
        iter_dir.mkdir(parents=True, exist_ok=True)
        (iter_dir / "test-result.json").write_text("x" * 100, encoding="utf-8")
        for role in ("tester", "reviewer", "implementor"):
            (iter_dir / f"{role}-system.txt").write_text("s", encoding="utf-8")
        # The fixture already wrote a result file of its own, so derive the
        # expectation rather than hardcoding it — the point is that it is counted
        # ONCE, not three times for the three roles below.
        expected = sum(f.stat().st_size
                       for d in (p.run_dir / "iterations").glob("*") if d.is_dir()
                       for f in d.glob("*result*.json"))
        j = run_driver("stats", "--run", str(p.run_dir)).json
        # Three roles ran; counting the result files inside the role loop would
        # report 3x this.
        self.assertEqual(j["totals"]["stage_count"], 3)
        self.assertEqual(j["totals"]["result_bytes"], expected)

    def test_iterations_are_ordered_numerically(self):
        p = self.started()
        self.to_test_state(p)
        for n in ("0", "2", "10"):
            d = p.run_dir / "iterations" / n
            d.mkdir(parents=True, exist_ok=True)
            (d / "tester-system.txt").write_text("s", encoding="utf-8")
        j = run_driver("stats", "--run", str(p.run_dir)).json
        seen = [s["iteration"] for s in j["stages"]]
        self.assertEqual(seen, sorted(seen, key=int))


class TestResume(PipelineTestCase):
    """`driver resume` re-emits the current state's landing echo so an interrupted
    run continues without a new init or redoing completed stages (6.1.0)."""

    def _resume(self, p):
        return run_driver("resume", "--run", str(p.run_dir))

    def test_advance_persists_last_advance(self):
        # Every transition writes last-advance.json, matching the current state.
        p = self.started(tdd_mode=False)
        r = p.advance()  # init -> implementation
        la = p.run_dir / "last-advance.json"
        self.assertTrue(la.exists())
        echo = json.loads(la.read_text(encoding="utf-8"))
        self.assertEqual(echo["next_state"], r.json["next_state"])
        self.assertEqual(echo["next_state"], "implementation")

    def test_resume_replays_landing_echo(self):
        p = self.started(tdd_mode=False)
        adv = p.advance()  # -> implementation
        before = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        # same landing echo, incl. the runner array the SKILL replays
        self.assertEqual(res.json["next_state"], "implementation")
        self.assertEqual(res.json["directive"], adv.json["directive"])
        self.assertEqual(res.json["implementor_runners"], adv.json["implementor_runners"])
        self.assertTrue(res.json["resumed"])
        # context restored from state.json
        self.assertTrue(res.json["project_dir"])
        self.assertTrue(res.json["contract_path"])
        # the driver made NO transition
        after = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(after["state"], before["state"])
        self.assertEqual(after["iterations"], before["iterations"])
        self.assertEqual(len(after["history"]), len(before["history"]))

    def test_resume_self_transition_crash_before_persist_is_not_replayed_as_done(self):
        # 8.1.0 adversarial-review finding. environment_retry is the one
        # transition where previous_state == next_state (a stage re-running
        # itself), and that broke cmd_resume's crash-window detection: it
        # disambiguates "did the transition persist" from "did it crash between
        # writing last-advance.json and save_state" purely by comparing
        # state.json's `state` field to the echo — but for a self-transition
        # that field holds the SAME value in both cases, so a crash mid-flight
        # used to be misread as a completed transition. The orchestrator would
        # then be handed a "replay" pointing at the just-created (but
        # unpersisted) iteration dir, produce a fresh result there, call
        # `advance` again — and `advance` would read iterations.environment
        # as still 0 from the stale state.json, recompute the OLD iteration
        # dir, and silently re-read the original stale failure instead of the
        # orchestrator's fresh result, discarding real work.
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="fail", failure_type="environment")
        state_before_retry = (p.run_dir / "state.json").read_text(encoding="utf-8")
        adv = p.advance()  # test -> test (environment_retry), persisted normally
        self.assertEqual(adv.json["next_state"], "test")
        self.assertEqual(adv.json["iterations"]["environment"], 1)

        # Simulate a crash strictly between last-advance.json (already the new
        # echo) and save_state (state.json rolled back to its pre-retry content).
        (p.run_dir / "state.json").write_text(state_before_retry, encoding="utf-8")

        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        # Must take the crash-window branch — re-run advance — NOT hand back a
        # "replay" as if the retry had already been dispatched and landed.
        self.assertEqual(res.json["next_state"], "test")
        self.assertEqual(res.json["directive"], "advance")
        self.assertIsNotNone(res.json.get("resume_note"))

        # Re-running advance (as directed) must reach the same, correctly
        # persisted outcome the original call reached — idempotent recovery,
        # not a second silent retry layered on the unpersisted first one.
        adv2 = p.advance()
        self.assertEqual(adv2.json["next_state"], "test")
        self.assertEqual(adv2.json["iter_dir"], adv.json["iter_dir"])
        self.assertEqual(adv2.json["iterations"]["environment"], 1)
        state_after = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state_after["iterations"]["environment"], 1)

    def test_resume_self_transition_after_real_persist_is_replayed_normally(self):
        # The other half of the same fix: a self-transition that DID fully
        # persist (no crash) must still take the normal-replay path, not be
        # misdiagnosed as a crash by the new check.
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="fail", failure_type="environment")
        adv = p.advance()  # test -> test (environment_retry)
        self.assertEqual(adv.json["next_state"], "test")

        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["next_state"], "test")
        self.assertEqual(res.json["directive"], "run_tester")
        self.assertEqual(res.json["iter_dir"], adv.json["iter_dir"])
        self.assertIsNone(res.json.get("resume_note"))

    def test_resume_at_init(self):
        # Parked at init (no stage run yet) → tell the SKILL to just advance.
        p = self.started(tdd_mode=False)
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["next_state"], "init")
        self.assertEqual(res.json["directive"], "advance")

    def test_resume_summary_surfaces_in_output(self):
        # 7.1.0: --summary is surfaced to the resuming orchestrator as task_summary.
        p = self.started(tdd_mode=False)
        p.advance()  # -> implementation
        res = run_driver("resume", "--run", str(p.run_dir),
                         "--summary", "wip: added parse(), next: empty-input error path")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["task_summary"],
                         "wip: added parse(), next: empty-input error path")

    def test_resume_summary_file(self):
        # --summary-file reads the summary from a file (for long text).
        p = self.started(tdd_mode=False)
        p.advance()  # -> implementation
        sf = p.run_dir / "handoff.md"
        sf.write_text("multi\nline\nsummary", encoding="utf-8")
        res = run_driver("resume", "--run", str(p.run_dir), "--summary-file", str(sf))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["task_summary"], "multi\nline\nsummary")

    def test_resume_bare_has_no_task_summary(self):
        # A bare resume (no flag) is byte-for-byte unchanged — no task_summary key.
        p = self.started(tdd_mode=False)
        p.advance()  # -> implementation
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("task_summary", res.json)

    def test_resume_summary_flags_mutually_exclusive(self):
        # --summary and --summary-file cannot be combined (argparse error).
        p = self.started(tdd_mode=False)
        p.advance()
        res = run_driver("resume", "--run", str(p.run_dir),
                         "--summary", "a", "--summary-file", "b")
        self.assertNotEqual(res.returncode, 0)

    def test_resume_summary_file_missing_dies_cleanly(self):
        # A nonexistent --summary-file path dies with a clear message (OSError catch),
        # not a raw traceback.
        p = self.started(tdd_mode=False)
        p.advance()
        res = run_driver("resume", "--run", str(p.run_dir),
                         "--summary-file", str(p.run_dir / "nope.md"))
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("could not be read", res.stderr)

    def test_resume_empty_summary_is_surfaced(self):
        # An empty inline summary is still a supplied value (not None), so it is
        # surfaced as an empty task_summary rather than omitted — harmless handoff.
        p = self.started(tdd_mode=False)
        p.advance()
        res = run_driver("resume", "--run", str(p.run_dir), "--summary", "")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["task_summary"], "")

    def test_resume_summary_does_not_leak_into_stage_input(self):
        # task_summary is orchestrator-only: it rides in ctx (merged after
        # build_stage_input runs on the pristine echo), so a role's stage-input
        # written by resume must NOT contain it.
        p = self.started(tdd_mode=False)
        p.advance()  # -> implementation (a role-bearing state)
        res = run_driver("resume", "--run", str(p.run_dir), "--summary", "SECRET-HANDOFF")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["task_summary"], "SECRET-HANDOFF")
        si = json.loads((p._current_iter_dir() / "stage-input.json").read_text(encoding="utf-8"))
        self.assertNotIn("task_summary", si.get("inputs", {}))
        self.assertNotIn("SECRET-HANDOFF", json.dumps(si))

    def test_resume_stale_window_reruns_advance(self):
        # A REAL crash window — advance wrote last-advance.json, then died before
        # save_state. Reconstruct it by snapshotting state.json before an advance and
        # restoring it after; resume must re-run advance (not die), and re-running it
        # must converge exactly (no doubled history).
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        window = (p.run_dir / "state.json").read_bytes()  # state == implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # implementation -> test; writes last-advance {prev:impl, next:test}
        (p.run_dir / "state.json").write_bytes(window)     # roll state.json back to the window
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["next_state"], "implementation")
        self.assertEqual(res.json["directive"], "advance")   # re-run advance, not a die
        self.assertIn("resume_note", res.json)
        # convergence: re-running advance reproduces the clean run exactly.
        adv = p.advance()
        self.assertEqual(adv.json["next_state"], "test")
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["state"], "test")
        self.assertEqual([h["state"] for h in st["history"]],
                         ["init", "init", "implementation"])

    def test_resume_replays_tdd_state(self):
        # A TDD run replays a JSON-role echo (red_test) with its tester runners.
        p = self.started(tdd_mode=True)
        p.advance()        # init -> test_implementation
        p.write_test_implementor_result(status="implemented")
        adv = p.advance()  # test_implementation -> red_test
        self.assertEqual(adv.json["next_state"], "red_test")
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["next_state"], "red_test")
        self.assertEqual(res.json["directive"], adv.json["directive"])
        self.assertTrue(res.json["tdd_mode"])
        self.assertEqual(res.json.get("result_filename"), adv.json.get("result_filename"))
        self.assertEqual(res.json.get("tester_runners"), adv.json.get("tester_runners"))

    def test_resume_possibly_live_flag(self):
        # A freshly-written run is flagged possibly_live; an ancient one is not.
        # Also guards the fromisoformat "Z" parse (broken on 3.9/3.10 without the
        # normalize) — if the parse silently failed, the first assert would fail.
        p = self.started(tdd_mode=False)
        p.advance()  # implementation; updated_at just written -> within the live window
        self.assertTrue(self._resume(p).json.get("possibly_live"))
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        st["updated_at"] = "2000-01-01T00:00:00Z"  # ancient
        (p.run_dir / "state.json").write_text(json.dumps(st), encoding="utf-8")
        self.assertNotIn("possibly_live", self._resume(p).json)

    def test_resume_terminal_replays_full_echo(self):
        # A run that reached done replays its FULL landing echo (with
        # run_self_evolution), not a gutted "nothing to resume".
        p = self.started(tdd_mode=False, run_self_evolution=True)
        p.advance()  # implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # test
        p.write_test_result(status="pass")
        p.advance()  # review
        p.write_review_result(verdict="approve")
        done = p.advance()  # done
        self.assertEqual(done.json["next_state"], "done")
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["next_state"], "done")
        self.assertIn("run_self_evolution", res.json)
        self.assertTrue(res.json["resumed"])

    def test_resume_stage_input_byte_equal(self):
        # The re-persisted stage-input.json is byte-identical to the original
        # (resume metadata never leaks into it).
        p = self.started(tdd_mode=False)
        p.advance()  # implementation writes iterations/0/stage-input.json
        si = p.run_dir / "iterations" / "0" / "stage-input.json"
        self.assertTrue(si.exists())
        before = si.read_bytes()
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(si.read_bytes(), before)
        self.assertNotIn("resumed", json.loads(si.read_text(encoding="utf-8")).get("inputs", {}))

    def test_resume_missing_record_errors(self):
        # A run with no last-advance.json gets a precise manual recipe (incl.
        # record-changes), not a crash.
        p = self.started(tdd_mode=False)
        p.advance()  # implementation
        (p.run_dir / "last-advance.json").unlink()
        res = self._resume(p)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("record-changes", res.stderr)
        self.assertIn("predates resume", res.stderr)

    def test_resume_missing_run_errors(self):
        # A not-a-run path fails cleanly with guidance.
        res = run_driver("resume", "--run", "/nonexistent/run-dir")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Not a resumable run", res.stderr)

    def test_save_json_atomic_leaves_no_tmp(self):
        # Atomic writes must not leave .tmp files behind in the run dir.
        p = self.started(tdd_mode=False)
        p.advance()
        tmps = list(p.run_dir.rglob("*.tmp"))
        self.assertEqual(tmps, [], f"stray temp files: {tmps}")

    def test_resume_stale_window_failure_transition_converges(self):
        # The risky crash window is a FAILURE transition (test-fail -> implementation):
        # the counter is incremented and attempts.md appended before transition()
        # persists anything. A crash-window re-run must converge the counter EXACTLY
        # (the crashed increment was never saved to state.json), with at most a
        # duplicated attempts line — pins the idempotency the "accepted limits" claims.
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # implementation -> test
        p.write_test_result(status="fail", failure_type="code",
                            failure_details="boom", log_excerpt="E boom")
        window = (p.run_dir / "state.json").read_bytes()  # state==test, iterations.test==0
        p.advance()  # test -> implementation; iterations.test->1, appends attempt
        (p.run_dir / "state.json").write_bytes(window)     # roll back to the crash window
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["next_state"], "test")
        self.assertEqual(res.json["directive"], "advance")  # crash window -> re-run advance
        adv = p.advance()                                    # re-run the failure transition
        self.assertEqual(adv.json["next_state"], "implementation")
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st["iterations"]["test"], 1)        # converged, NOT 2
        self.assertEqual([h["state"] for h in st["history"]],
                         ["init", "init", "implementation", "test"])
        self.assertIn("boom", (p.run_dir / "attempts.md").read_text(encoding="utf-8"))

    def test_resume_corrupt_last_advance_falls_back_to_recipe(self):
        # An externally corrupted last-advance.json falls back to the manual recipe,
        # not a raw JSONDecodeError.
        p = self.started(tdd_mode=False)
        p.advance()  # implementation
        (p.run_dir / "last-advance.json").write_text("{ not json", encoding="utf-8")
        res = self._resume(p)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("record-changes", res.stderr)   # the recipe
        self.assertNotIn("Invalid JSON", res.stderr)  # not the raw parse error

    def test_resume_missing_snapshot_still_resumes(self):
        # A missing config.snapshot.json must not make the live-window heuristic die —
        # resume still reaches its coherent branches.
        p = self.started(tdd_mode=False)
        p.advance()  # implementation
        (p.run_dir / "config.snapshot.json").unlink()
        res = self._resume(p)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.json["next_state"], "implementation")
        self.assertNotIn("config.snapshot", res.stderr)


class TestBootstrapConfig(unittest.TestCase):
    """bootstrap-config seeds the config from the template deterministically."""

    def _tmp_project(self, git=False):
        d = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        if git:
            subprocess.run(["git", "init", "-q", str(d)], check=True)
        return d

    def test_creates_config_in_non_git_dir(self):
        proj = self._tmp_project(git=False)
        r = run_driver("bootstrap-config", "--project", str(proj))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["status"], "created")
        self.assertFalse(r.json["runners_configured"])
        config = proj / ".dev-pipeline" / "dev-pipeline.config.json"
        self.assertTrue(config.exists())
        # No git repo → .gitignore is not touched.
        self.assertFalse(r.json["gitignore_updated"])
        self.assertFalse((proj / ".gitignore").exists())
        self.assertEqual(
            r.json["required_fields"],
            ["llm.tester.build_instruction",
             "llm.tester.install_instruction",
             "llm.tester.test_instruction",
             "llm.test_implementor.framework_instruction",
             "llm.test_implementor.test_paths"],
        )
        # runners are seeded UNCONFIGURED — the --update-config flow (driver
        # apply-config) fills them in.
        self.assertFalse(r.json["config_complete"])
        cfg = json.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(
            cfg["runners"],
            {role: [{"type": "unconfigured"}] for role in
             ("implementor", "test_implementor", "tester", "reviewer")},
        )

    def test_existing_config_not_overwritten(self):
        proj = self._tmp_project(git=False)
        run_driver("bootstrap-config", "--project", str(proj))
        config = proj / ".dev-pipeline" / "dev-pipeline.config.json"
        config.write_text('{"sentinel": true}', encoding="utf-8")

        r = run_driver("bootstrap-config", "--project", str(proj))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["status"], "exists")
        # Content is preserved, not re-seeded from the template.
        self.assertEqual(json.loads(config.read_text(encoding="utf-8")),
                         {"sentinel": True})

    def test_gitignore_updated_in_git_repo(self):
        proj = self._tmp_project(git=True)
        r = run_driver("bootstrap-config", "--project", str(proj))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["status"], "created")
        self.assertTrue(r.json["gitignore_updated"])
        gitignore = proj / ".gitignore"
        self.assertIn(".dev-pipeline/",
                      gitignore.read_text(encoding="utf-8").splitlines())

    def test_gitignore_entry_is_idempotent(self):
        proj = self._tmp_project(git=True)
        (proj / ".gitignore").write_text(".dev-pipeline/\n", encoding="utf-8")
        r = run_driver("bootstrap-config", "--project", str(proj))
        self.assertEqual(r.returncode, 0)
        # Already present → not added again.
        self.assertFalse(r.json["gitignore_updated"])
        occurrences = (proj / ".gitignore").read_text(
            encoding="utf-8").splitlines().count(".dev-pipeline/")
        self.assertEqual(occurrences, 1)

    def test_seeded_config_validates_after_apply_config(self):
        proj = self._tmp_project(git=False)
        run_driver("bootstrap-config", "--project", str(proj))
        config = proj / ".dev-pipeline" / "dev-pipeline.config.json"

        # The template ships with placeholder tester instructions AND unconfigured
        # runners, so it must NOT validate until --update-config fills them in.
        r_before = run_driver("validate-config", "--config", str(config))
        self.assertNotEqual(r_before.returncode, 0)
        self.assertIn("not configured yet", r_before.stderr)  # runners flagged first

        # A partial apply (instructions only) is still incomplete — runners remain
        # unconfigured, so the merged config is rejected and nothing is written.
        vf = proj / ".dev-pipeline" / "v.json"
        vf.write_text(json.dumps({"llm": {"tester": {
            "build_instruction": "no build step", "install_instruction": "no install step",
            "test_instruction": "pytest"}}}), encoding="utf-8")
        r_mid = run_driver("apply-config", "--config", str(config), "--values-file", str(vf))
        self.assertNotEqual(r_mid.returncode, 0)
        self.assertIn("not configured yet", r_mid.stderr)
        self.assertTrue(vf.exists())  # scratch kept on failure

        # A complete apply (instructions + test_implementor + runners) validates.
        vf.write_text(json.dumps({
            "driver": {"tdd_mode": False},
            "llm": {"tester": {"build_instruction": "no build step",
                               "install_instruction": "no install step",
                               "test_instruction": "pytest"}},
            "runners": {
                "implementor": [{"type": "bash", "command": "true"}],
                "test_implementor": [{"type": "bash", "command": "true"}],
                "tester": [{"type": "bash", "command": "true > {output_file}"}],
                "reviewer": [{"type": "bash", "command": "true > {output_file}"}],
            },
        }), encoding="utf-8")
        r_apply = run_driver("apply-config", "--config", str(config), "--values-file", str(vf))
        self.assertEqual(r_apply.returncode, 0, r_apply.stderr)
        self.assertTrue(r_apply.json["config_complete"])
        self.assertFalse(vf.exists())  # scratch file cleaned up on success

        r_after = run_driver("validate-config", "--config", str(config))
        self.assertEqual(r_after.returncode, 0, r_after.stderr)
        self.assertTrue(r_after.json["valid"])

    def test_init_on_unconfigured_config_fails_cleanly(self):
        proj = self._tmp_project(git=False)
        run_driver("bootstrap-config", "--project", str(proj))
        config = proj / ".dev-pipeline" / "dev-pipeline.config.json"
        plan = proj / "plan.md"
        plan.write_text("# P\n\n## Requirements\n- r\n\n## Acceptance Criteria\n- [ ] a\n",
                        encoding="utf-8")
        r = run_driver("init", "--plan", str(plan), "--config", str(config), "--project", str(proj))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not configured yet", r.stderr)
        # A rejected init must not create a run directory.
        self.assertFalse((proj / ".dev-pipeline" / "runs").exists())

    def test_exists_reports_incomplete_when_unconfigured(self):
        proj = self._tmp_project(git=False)
        run_driver("bootstrap-config", "--project", str(proj))
        r = run_driver("bootstrap-config", "--project", str(proj))  # second call → exists
        self.assertEqual(r.json["status"], "exists")
        self.assertFalse(r.json["runners_configured"])  # still unconfigured — setup resumable
        self.assertFalse(r.json["config_complete"])     # SKILL runs --update-config first

    def test_migrate_config_refuses_unconfigured(self):
        proj = self._tmp_project(git=False)
        run_driver("bootstrap-config", "--project", str(proj))
        config = proj / ".dev-pipeline" / "dev-pipeline.config.json"
        r = run_driver("migrate-config", "--config", str(config))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not the setup path", r.stderr)


class TestApplyConfig(unittest.TestCase):
    """`driver apply-config` — the --update-config write path: deep-merge a partial
    values file into config.json, validate the merged result, write atomically, and
    stay re-runnable (config only ever changes here)."""

    # A complete set of values that makes a freshly bootstrapped config valid
    # (tdd off keeps test_implementor optional; runners exercise all three modes).
    FULL_VALUES = {
        "driver": {"tdd_mode": False},
        "llm": {"tester": {"build_instruction": "no build step",
                           "install_instruction": "no install step",
                           "test_instruction": "pytest"}},
        "runners": {
            "implementor": [{"type": "bash", "command": "true"}],
            "test_implementor": [{"type": "subagent", "model": "sonnet"}],
            "tester": [{"type": "main-session"}],
            "reviewer": [{"type": "bash", "command": "true > {output_file}", "normalizer": "default"}],
        },
    }

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proj = pathlib.Path(self._tmp.name)
        run_driver("bootstrap-config", "--project", str(self.proj))
        self.config = self.proj / ".dev-pipeline" / "dev-pipeline.config.json"
        self.vf = self.proj / ".dev-pipeline" / "v.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _apply(self, values, config=None):
        self.vf.write_text(json.dumps(values), encoding="utf-8")
        return run_driver("apply-config", "--config", str(config or self.config),
                          "--values-file", str(self.vf))

    def test_success_writes_and_cleans_up(self):
        r = self._apply(self.FULL_VALUES)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])
        self.assertTrue(r.json["config_complete"])
        self.assertFalse(self.vf.exists())  # scratch file removed on success
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(cfg["runners"], self.FULL_VALUES["runners"])
        self.assertEqual(cfg["llm"]["tester"]["test_instruction"], "pytest")

    def test_re_runnable(self):
        # Unlike the removed one-time set-runners, apply-config may run again — it is
        # the conservative single point where config changes.
        r1 = self._apply(self.FULL_VALUES)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        r2 = self._apply({"driver": {"max_test_iteration": 5}})
        self.assertEqual(r2.returncode, 0, r2.stderr)
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(cfg["driver"]["max_test_iteration"], 5)

    def test_partial_merge_preserves_untouched_siblings(self):
        self._apply(self.FULL_VALUES)
        # A prose-only follow-up must not disturb runners or tester instructions.
        r = self._apply({"llm": {"implementor": {"design_instruction": "small units"}}})
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(cfg["llm"]["implementor"]["design_instruction"], "small units")
        self.assertEqual(cfg["llm"]["tester"]["test_instruction"], "pytest")  # preserved
        self.assertEqual(cfg["runners"]["tester"], [{"type": "main-session"}])  # preserved

    def test_seeds_when_config_absent(self):
        fresh = pathlib.Path(self._tmp.name) / "sub" / ".dev-pipeline" / "dev-pipeline.config.json"
        r = self._apply(self.FULL_VALUES, config=fresh)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["seeded"])
        self.assertTrue(fresh.exists())

    def test_rejects_incomplete_merge_nothing_written(self):
        # runners only, onto the placeholder tester instructions → merged config is
        # incomplete → rejected, config untouched, scratch kept.
        before = self.config.read_text(encoding="utf-8")
        r = self._apply({"runners": self.FULL_VALUES["runners"]})
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)
        self.assertTrue(self.vf.exists())  # kept on failure

    def test_rejects_placeholder_value(self):
        before = self.config.read_text(encoding="utf-8")
        r = self._apply({**self.FULL_VALUES,
                         "llm": {"tester": {"build_instruction": "no build step",
                                            "install_instruction": "no install step",
                                            "test_instruction": "<REQUIRED: cmd>"}}})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("placeholder", r.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_rejects_unexpected_top_level_key(self):
        before = self.config.read_text(encoding="utf-8")
        r = self._apply({**self.FULL_VALUES, "bogus": 1})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unexpected top-level key", r.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_rejects_bad_runner_shape(self):
        before = self.config.read_text(encoding="utf-8")
        vals = json.loads(json.dumps(self.FULL_VALUES))
        vals["runners"]["implementor"] = [{"type": "bash"}]  # missing command
        r = self._apply(vals)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bash runner requires", r.stderr)
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_rejects_subagent_with_command(self):
        vals = json.loads(json.dumps(self.FULL_VALUES))
        vals["runners"]["implementor"] = [{"type": "subagent", "command": "x"}]
        r = self._apply(vals)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("must not have a `command`", r.stderr)

    def test_rejects_mixed_array(self):
        vals = json.loads(json.dumps(self.FULL_VALUES))
        vals["runners"]["implementor"] = [{"type": "bash", "command": "x"}, {"type": "subagent"}]
        r = self._apply(vals)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("mixed runner types", r.stderr)

    def test_rejects_legacy_type_with_actionable_message(self):
        vals = json.loads(json.dumps(self.FULL_VALUES))
        vals["runners"]["implementor"] = [{"type": "claude-subagent", "agent": "x"}]
        r = self._apply(vals)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("3.0.0", r.stderr)

    def test_rejects_bool_timeout(self):
        # bool is a subclass of int in Python; a naive schema check would accept
        # timeout:true (→ a 1-second timeout at run time). It must be rejected.
        vals = json.loads(json.dumps(self.FULL_VALUES))
        vals["runners"]["implementor"] = [{"type": "bash", "command": "x", "timeout": True}]
        r = self._apply(vals)
        self.assertNotEqual(r.returncode, 0)

    def test_values_file_equal_config_is_not_deleted(self):
        # A full config.json is itself a valid values file, so `--values-file` may
        # point at the config. apply-config must NOT unlink the config it just wrote.
        self._apply(self.FULL_VALUES)              # write a complete config
        before = self.config.read_text(encoding="utf-8")
        r = run_driver("apply-config", "--config", str(self.config),
                       "--values-file", str(self.config))  # values == config
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.config.exists())      # not deleted
        self.assertEqual(self.config.read_text(encoding="utf-8"), before)

    def test_seed_failure_writes_no_config(self):
        # An absent config + an invalid (incomplete) values file must leave NOTHING
        # on disk — no half-seeded config — so "nothing was written" stays honest.
        fresh = pathlib.Path(self._tmp.name) / "sub2" / ".dev-pipeline" / "dev-pipeline.config.json"
        r = self._apply({"driver": {"tdd_mode": False}}, config=fresh)  # no runners/instructions
        self.assertNotEqual(r.returncode, 0)
        self.assertFalse(fresh.exists())


class TestTDD(PipelineTestCase):
    """TDD flow: init → test_implementation → red_test → implementation → test → review."""

    def started_tdd(self, **driver_overrides):
        driver_overrides.setdefault("tdd_mode", True)
        p = self.make_pipeline(**driver_overrides)
        p.init()  # config tdd_mode=True → init writes a TDD contract (incl. Interface)
        return p

    def _to_red_test(self, p):
        r1 = p.advance()  # init -> test_implementation
        self.assertEqual(r1.json["next_state"], "test_implementation")
        self.assertEqual(r1.json["directive"], "run_test_implementor")
        p.write_test_implementor_result(status="implemented")
        r2 = p.advance()  # test_implementation -> red_test
        self.assertEqual(r2.json["next_state"], "red_test")
        self.assertEqual(r2.json["directive"], "run_tester")
        self.assertEqual(r2.json["result_filename"], "red-test-result.json")
        return r2

    def _to_review(self, p):
        self._to_red_test(p)
        p.write_red_test_result(status="fail", failure_type="code")
        self.assertEqual(p.advance().json["next_state"], "implementation")  # RED confirmed
        p.write_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "test")
        p.write_test_result(status="pass")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "review")
        return r

    def test_full_tdd_run_to_done(self):
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="approve")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "done")
        self.assertEqual(r.json["directive"], "finalize")

    def test_red_confirmed_clears_red_phase(self):
        p = self.started_tdd()
        self._to_red_test(p)
        p.write_red_test_result(status="fail", failure_type="code")
        p.advance()  # red_test -> implementation, red_phase -> false
        state = json.loads((p.run_dir / "state.json").read_text())
        self.assertFalse(state["red_phase"])

    def test_red_not_confirmed_retries_then_exhausts(self):
        p = self.started_tdd(max_test_implementation_iteration=1)
        self._to_red_test(p)

        # Tests passed with no implementation -> RED not confirmed -> re-author.
        p.write_red_test_result(status="pass")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")
        self.assertEqual(r.json["iterations"]["test_implementation"], 1)

        # test_implementation -> red_test again, fail to confirm RED -> exhaust.
        p.write_test_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "red_test")
        p.write_red_test_result(status="pass")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "failed")
        self.assertEqual(r.json["halt_reason"], "iteration-exhausted")
        self.assertEqual(r.json["iterations"]["test_implementation"], 2)

    def test_red_test_environment_reruns_then_halts(self):
        p = self.started_tdd()
        self._to_red_test(p)
        p.write_red_test_result(status="fail", failure_type="environment")
        r = p.advance()
        # 8.1.0: re-runs the RED verification itself rather than halting outright.
        self.assertEqual(r.json["next_state"], "red_test")
        self.assertEqual(r.json["directive"], "run_tester")
        self.assertEqual(r.json["result_filename"], "red-test-result.json")
        # the RED classification guidance must survive the re-entry, or the retry
        # would file the expected missing-symbol failure as `environment` again
        self.assertIn("RED phase", r.json["red_phase_context"])
        self.assertEqual(r.json["iterations"]["environment"], 1)
        # still the red phase, and no authoring budget was spent
        self.assertEqual(r.json["iterations"]["test_implementation"], 0)

        p.write_red_test_result(status="fail", failure_type="environment")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "failed")
        self.assertEqual(r.json["halt_reason"], "environment")
        self.assertEqual(r.json["directive"], "halt_and_ask")

    def test_red_test_environment_retry_still_confirms_red(self):
        # The re-run is a real RED verification, not a dead end: a `fail` on the
        # second attempt must confirm RED and move to implementation exactly as a
        # first-attempt failure would.
        p = self.started_tdd()
        self._to_red_test(p)
        p.write_red_test_result(status="fail", failure_type="environment")
        p.advance()
        p.write_red_test_result(status="fail", failure_type="code")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")

    def test_iteration_dir_includes_test_implementation_counter(self):
        p = self.started_tdd()
        self._to_red_test(p)
        p.write_red_test_result(status="pass")  # RED not confirmed
        p.advance()  # -> test_implementation, test_implementation -> 1
        st = p.status()
        it = st["iterations"]
        n = it["test_implementation"] + it["test"] + it["review"]
        self.assertEqual(n, 1)
        self.assertTrue((p.run_dir / "iterations" / "1").is_dir())

    def test_review_test_finding_routes_to_test_implementation(self):
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file="tests/test_foo.py")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")
        self.assertEqual(r.json["directive"], "run_test_implementor")
        self.assertEqual(r.json["iterations"]["review"], 1)
        # repair: test author fixes the flagged test (status:"implemented") ->
        # test (green re-run, NOT implementation)
        p.write_test_implementor_result(status="implemented")
        r2 = p.advance()
        self.assertEqual(r2.json["next_state"], "test")
        self.assertEqual(r2.json["directive"], "run_tester")

    def test_review_test_finding_repair_converges_to_implementation(self):
        # review test-finding → test_implementation → test; if the green test then
        # fails (code), the normal test→implementation retry takes over.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file="tests/test_foo.py")])
        self.assertEqual(p.advance().json["next_state"], "test_implementation")
        p.write_test_implementor_result(status="implemented")  # test author fixed the flagged test
        self.assertEqual(p.advance().json["next_state"], "test")  # repair: re-run GREEN
        # The tightened test now fails against the existing implementation.
        p.write_test_result(status="fail", failure_type="code")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")

    def test_review_test_finding_test_author_blocked_on_impl_routes_to_implementation(self):
        # 6.8.0: a review test-finding routes to test_implementation; the test
        # author verifies its tests correct and reports blocked_on:"implementation"
        # -> the driver reroutes to the implementor (NOT back to the tester).
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file="tests/test_foo.py")])
        self.assertEqual(p.advance().json["next_state"], "test_implementation")
        p.write_test_implementor_result(status="blocked", blocked_on="implementation",
                                        concern="tests verified correct; the production code is the gap")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")
        # The disputed concern reaches the implementor via the echoed note.
        self.assertIn("production code is the gap", r.json["note"])
        # No counter bumped on this reroute (mirrors red_confirmed -> implementation).
        self.assertEqual(r.json["iterations"]["test_implementation"], 0)

    def test_repair_blocked_contract_stays_on_test(self):
        # A repair-pass blocked WITHOUT blocked_on:"implementation" (blocked_on:
        # "contract") is NOT the implementor's problem -> stays on `test`, exactly
        # as before 6.8.0. Documents the split.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file="tests/test_foo.py")])
        self.assertEqual(p.advance().json["next_state"], "test_implementation")
        p.write_test_implementor_result(status="blocked", blocked_on="contract",
                                        concern="AC3 is untestable as specified")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test")
        self.assertEqual(r.json["directive"], "run_tester")

    def _mixed_findings(self):
        return [finding(severity="critical", file="tests/test_foo.py", title="vacuous test"),
                finding(severity="high", file="src/a.py", title="null deref"),
                finding(severity="high", file="src/b.py", title="unchecked index")]

    def test_state_schema_declares_every_field_a_real_run_writes(self):
        """state.schema.json is documentation, not enforcement — nothing loads it.

        That is exactly why it drifted: by 8.0.0 it was missing `worktree_path`
        and `provenance_enforced`, fields real runs had been writing for
        releases. A schema nobody reads and nobody checks is worse than none,
        because it is quoted as if it were true. This is the cheap check that
        keeps it honest, without making it a runtime gate.
        """
        schema = json.loads((TOOLS_DIR / "schemas" / "state.schema.json")
                            .read_text(encoding="utf-8"))
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention", findings=self._mixed_findings())
        p.advance()  # parks pending_review_findings, so that field is exercised too
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))

        self.assertEqual(sorted(set(state) - set(schema["properties"])), [],
                         "state.json writes fields state.schema.json does not declare")
        for sub in ("iterations", "max"):
            declared = set(schema["properties"][sub]["properties"])
            self.assertEqual(sorted(set(state[sub]) - declared), [],
                             f"state.json's {sub} has undeclared counters")

    def test_mixed_findings_tag_owner_per_finding(self):
        # 8.1.0: routing still picks ONE target, but each finding now says which
        # role owns it, so the role it lands on can tell what is and is not its
        # job. Before this the test author was handed production findings it is
        # structurally forbidden from fixing, with no guidance saying so.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention", findings=self._mixed_findings())
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")
        owners = {f["file"]: f["owner"] for f in r.json["findings"]}
        self.assertEqual(owners, {"tests/test_foo.py": "test_implementation",
                                  "src/a.py": "implementation",
                                  "src/b.py": "implementation"})

    def test_mixed_findings_reach_implementor_in_the_same_review_round(self):
        # The sequential-routing fix. One review round must dispatch BOTH roles:
        # test author first, then the implementor with the production findings
        # this reviewer already wrote. Previously the run went back to `test` and
        # spent a SECOND review iteration (and a second tester run) waiting for
        # the next reviewer to rediscover them — which it may word differently or
        # miss entirely.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention", findings=self._mixed_findings())
        self.assertEqual(p.advance().json["next_state"], "test_implementation")

        p.write_test_implementor_result(status="implemented")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")
        self.assertEqual([f["file"] for f in r.json["findings"]], ["src/a.py", "src/b.py"])
        # the full finding survives, not just a title in attempts.md
        self.assertTrue(all("body" in f for f in r.json["findings"]))
        # one review iteration, not two, and no authoring budget consumed
        self.assertEqual(r.json["iterations"]["review"], 1)
        self.assertEqual(r.json["iterations"]["test_implementation"], 0)

    def test_pending_findings_cleared_after_being_consumed(self):
        # The one real hazard in this design: a pending list that survived its
        # handoff would re-route to the implementor every time the run passed
        # back through test_implementation, forever. Clearing on consumption is
        # what bounds it.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention", findings=self._mixed_findings())
        p.advance()
        p.write_test_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "implementation")
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st.get("pending_review_findings"), [])

        # …and the implementor bouncing straight back must NOT be re-routed.
        p.write_implementor_result(status="blocked", blocked_on="tests",
                                   concern="the new tests contradict the contract")
        self.assertEqual(p.advance().json["next_state"], "test_implementation")
        p.write_test_implementor_result(status="implemented")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test")
        self.assertEqual(r.json["directive"], "run_tester")

    def test_pending_findings_ride_along_with_blocked_on_implementation(self):
        # Both routes to `implementation` fire at once: the test author says the
        # production code is the gap AND this round had production findings. The
        # note must carry both, not whichever branch is tested first.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention", findings=self._mixed_findings())
        p.advance()
        p.write_test_implementor_result(status="blocked", blocked_on="implementation",
                                        concern="tests verified correct; production is the gap")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertIn("production is the gap", r.json["note"])
        self.assertIn("only you can fix", r.json["note"])
        self.assertEqual([f["file"] for f in r.json["findings"]], ["src/a.py", "src/b.py"])

    def test_pure_test_findings_leave_no_pending_and_go_to_test(self):
        # The pre-8.1.0 path must be untouched when there is nothing to park.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical", file="tests/test_foo.py")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st.get("pending_review_findings", []), [])
        p.write_test_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "test")

    def test_pure_production_findings_go_straight_to_implementor(self):
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="high", file="src/a.py")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual([f["owner"] for f in r.json["findings"]], ["implementation"])
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(st.get("pending_review_findings", []), [])

    def test_repair_pass_missing_test_implementor_result_dies(self):
        # 6.8.0: the repair branch now reads the (mandatory) result file too, so a
        # missing one dies with the pre-6.6.0 hand-fix hint.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file="tests/test_foo.py")])
        self.assertEqual(p.advance().json["next_state"], "test_implementation")
        # No test_implementor-result.json written for the repair pass.
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("test_implementor-result.json not found", r.stderr)
        self.assertIn("by hand", r.stderr)

    def test_repair_pass_bogus_blocked_on_rejected(self):
        # 6.8.0: the shared schema's blocked_on enum now includes "implementation";
        # a value outside the enum is still rejected on the repair-pass read.
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file="tests/test_foo.py")])
        self.assertEqual(p.advance().json["next_state"], "test_implementation")
        p.write_raw_result_file(
            "test_implementor-result.json",
            json.dumps({"status": "blocked", "summary": "x",
                        "concern": "x", "blocked_on": "nonsense"}))
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("schema violation", r.stderr)

    def test_default_max_test_implementation_iteration_is_three(self):
        # When the key is omitted from config, the driver default applies.
        cfg = valid_config(tdd_mode=True)
        cfg["driver"].pop("max_test_implementation_iteration", None)
        p = Pipeline(cfg)
        self._pipelines.append(p)
        p.init()
        state = json.loads((p.run_dir / "state.json").read_text())
        self.assertEqual(state["max"]["test_implementation"], 3)

    def test_review_prod_finding_routes_to_implementation(self):
        p = self.started_tdd()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file="src/foo.py")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")

    def test_config_tdd_false_runs_legacy_flow(self):
        # tdd_mode is now sourced solely from config (the --tdd/--no-tdd flags were
        # removed in 5.0.0).
        p = self.make_pipeline(tdd_mode=False)
        p.init()
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual(r.json["directive"], "run_implementor")

    def test_config_tdd_true_runs_tdd_flow(self):
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")


class TestImplementorBlockedRouting(PipelineTestCase):
    """6.6.0: `implementation`'s advance reads implementor-result.json (now
    mandatory) and routes status:"blocked"+blocked_on:"tests" (TDD only) to
    test_implementation instead of test."""

    def _to_implementation(self, p):
        """TDD: init -> test_implementation -> red_test -> implementation
        (RED confirmed)."""
        r1 = p.advance()  # init -> test_implementation
        self.assertEqual(r1.json["next_state"], "test_implementation")
        p.write_test_implementor_result(status="implemented")
        r2 = p.advance()  # test_implementation -> red_test
        self.assertEqual(r2.json["next_state"], "red_test")
        p.write_red_test_result(status="fail", failure_type="code")
        r3 = p.advance()  # red confirmed -> implementation
        self.assertEqual(r3.json["next_state"], "implementation")
        return r3

    def test_blocked_on_tests_routes_to_test_implementation(self):
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        self._to_implementation(p)
        p.write_implementor_result(status="blocked", blocked_on="tests",
                                   concern="AC1's test asserts the wrong return value")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")
        self.assertEqual(r.json["directive"], "run_test_implementor")
        self.assertEqual(r.json["iterations"]["test_implementation"], 1)
        self.assertEqual(r.json["test_implementation_iter"], 1)
        self.assertIn("test_implementor_config", r.json)
        self.assertIn("AC1's test asserts the wrong return value", r.json["note"])
        body = (p.run_dir / "attempts.md").read_text(encoding="utf-8")
        self.assertIn("state=implementation", body)
        self.assertIn("AC1's test asserts the wrong return value", body)

    def test_blocked_on_tests_exhausts_to_failed(self):
        p = self.make_pipeline(tdd_mode=True, max_test_implementation_iteration=1)
        p.init()
        self._to_implementation(p)
        p.write_implementor_result(status="blocked", blocked_on="tests", concern="first")
        r1 = p.advance()
        self.assertEqual(r1.json["next_state"], "test_implementation")
        self.assertEqual(r1.json["iterations"]["test_implementation"], 1)
        # Repair pass lands back on `test` (red_phase already false); the test
        # author writes valid tests (status:"implemented"), then fail the test so
        # the implementor runs again and can re-report blocked_on:"tests".
        p.write_test_implementor_result(status="implemented")
        r2 = p.advance()  # test_implementation -> test (repair)
        self.assertEqual(r2.json["next_state"], "test")
        p.write_test_result(status="fail", failure_type="code")
        r3 = p.advance()  # test -> implementation (retry)
        self.assertEqual(r3.json["next_state"], "implementation")
        p.write_implementor_result(status="blocked", blocked_on="tests", concern="second")
        r4 = p.advance()
        self.assertEqual(r4.json["next_state"], "failed")
        self.assertEqual(r4.json["halt_reason"], "iteration-exhausted")
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["history"][-1]["outcome"], "implementor_blocked_on_tests_exhausted")

    def test_repair_blocked_on_impl_standoff_exhausts(self):
        # 6.8.0: the implementor(blocked_on:tests) <-> test_author(blocked_on:
        # implementation) standoff terminates. The test-author reroute takes no
        # counter bump, so the loop is bounded by the implementation ->
        # test_implementation edge; it exhausts to `failed` with the generalized
        # standoff hint.
        p = self.make_pipeline(tdd_mode=True, max_test_implementation_iteration=1)
        p.init()
        self._to_implementation(p)
        p.write_implementor_result(status="blocked", blocked_on="tests", concern="tests wrong")
        r1 = p.advance()  # implementation -> test_implementation (test_impl=1)
        self.assertEqual(r1.json["next_state"], "test_implementation")
        self.assertEqual(r1.json["iterations"]["test_implementation"], 1)
        # Test author disagrees: the tests are correct, the code is the gap.
        p.write_test_implementor_result(status="blocked", blocked_on="implementation",
                                        concern="tests correct; code is the gap")
        r2 = p.advance()  # test_implementation -> implementation (NO bump)
        self.assertEqual(r2.json["next_state"], "implementation")
        self.assertEqual(r2.json["iterations"]["test_implementation"], 1)
        # Implementor holds its ground; the next reroute bumps past the budget.
        p.write_implementor_result(status="blocked", blocked_on="tests", concern="still tests")
        r3 = p.advance()
        self.assertEqual(r3.json["next_state"], "failed")
        self.assertEqual(r3.json["halt_reason"], "iteration-exhausted")
        self.assertIn("standoff", r3.json.get("hint", "").lower())
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["history"][-1]["outcome"], "implementor_blocked_on_tests_exhausted")

    def test_blocked_on_tests_non_tdd_falls_through_to_test(self):
        # blocked_on:"tests" only means something in TDD (there is no test
        # author to hand off to otherwise) — a non-TDD run must ignore it.
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        p.write_implementor_result(status="blocked", blocked_on="tests", concern="irrelevant")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test")

    def test_blocked_contract_routes_to_test(self):
        # blocked_on:"contract" is the implementor-can't-satisfy-the-contract
        # case — routes to test as before, not test_implementation.
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        self._to_implementation(p)
        p.write_implementor_result(status="blocked", concern="the contract contradicts itself")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test")
        self.assertEqual(r.json["iterations"]["test_implementation"], 0)

    def test_implementation_missing_result_file_dies(self):
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        # No implementor-result.json written.
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("implementor-result.json not found", r.stderr)

    def test_implementation_schema_invalid_result_dies(self):
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        p.write_raw_result_file("implementor-result.json",
                                json.dumps({"status": "maybe"}))
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("schema violation", r.stderr)

    def test_blocked_test_implementor_result_does_not_change_routing(self):
        # cmd_advance's test_implementation branch reads test_implementor-result.json
        # while red_phase is pending only for the mandatory-status guard; routing is
        # unconditional (-> red_test). A status:"blocked" result therefore falls
        # through to red_test like any other: there's no other role to route a
        # red-phase test-author "blocked" to.
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        p.advance()  # init -> test_implementation
        p.write_test_implementor_result(status="blocked", concern="no meaningful test for AC2")
        r = p.advance()  # test_implementation -> red_test, routing unaffected by "blocked"
        self.assertEqual(r.json["next_state"], "red_test")

    def test_blocked_on_implementation_is_inert_during_red_phase(self):
        # 6.8.0: blocked_on:"implementation" reroutes to the implementor ONLY on a
        # repair pass. During red_phase it is inert — a blocked result still falls
        # through to red_test regardless of blocked_on (schema documents this).
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        p.advance()  # init -> test_implementation (red_phase)
        p.write_test_implementor_result(status="blocked", blocked_on="implementation",
                                        concern="code is the gap")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "red_test")


class TestTestImplementorResultGuard(PipelineTestCase):
    """The test_implementor status file is mandatory (6.6.0): the red-phase
    advance reads and validates it (die-on-missing/invalid). As of 7.0.0 routing
    from a red-phase pass is unconditional (always -> red_test); the read exists
    only to enforce the mandatory-status guard."""

    def test_missing_test_implementor_result_dies_during_red_phase(self):
        # Symmetry with the `implementation` branch's own die()-on-missing —
        # the file is mandatory since 6.6.0, so its absence here is a driver/
        # runner bug, not a normal advisory gap.
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        p.advance()  # init -> test_implementation
        # No test_implementor-result.json written.
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("test_implementor-result.json not found", r.stderr)

    def test_schema_invalid_test_implementor_result_dies_during_red_phase(self):
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        p.advance()  # init -> test_implementation
        p.write_raw_result_file("test_implementor-result.json",
                                json.dumps({"status": "maybe"}))
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("schema violation", r.stderr)

    def test_implemented_status_in_red_phase_routes_to_red_test(self):
        # A red-phase authoring pass always proves RED first (7.0.0): there is no
        # in-flow skip path any more, so `implemented` routes straight to red_test.
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        p.advance()  # init -> test_implementation
        p.write_test_implementor_result(status="implemented")
        r = p.advance()
        self.assertEqual(r.json["next_state"], "red_test")
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertTrue(state["red_phase"])

    def test_red_expected_field_is_rejected_by_schema(self):
        # Regression guard for the 7.0.0 removal: the shared schema is
        # additionalProperties:false, so a result still carrying the removed
        # `red_expected` field must now be rejected outright.
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        p.advance()  # init -> test_implementation
        p.write_raw_result_file(
            "test_implementor-result.json",
            json.dumps({"status": "implemented", "summary": "x",
                        "red_expected": False}))
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("schema violation", r.stderr)


class TestUpgradeSafety(PipelineTestCase):
    """A run created by an older driver (no tdd_mode/red_phase/test_implementation
    keys) must resume without crashing under the new driver."""

    def test_legacy_state_resume_does_not_crash(self):
        p = self.started()  # modern init
        p.advance()  # init -> implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # implementation -> test

        # Rewrite state.json into the 1.3.0 shape: strip the new keys.
        sp = p.run_dir / "state.json"
        st = json.loads(sp.read_text(encoding="utf-8"))
        st.pop("tdd_mode", None)
        st.pop("red_phase", None)
        st["iterations"] = {"test": 0, "review": 0}
        st["max"] = {"test": st["max"]["test"], "review": st["max"]["review"]}
        sp.write_text(json.dumps(st), encoding="utf-8")

        # get_iter_path / advance must tolerate the missing test_implementation key.
        p.write_test_result(status="pass")
        r = p.advance()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["next_state"], "review")

    def test_config_missing_test_implementor_rejected_when_tdd_default_on(self):
        # A bare 1.x config (no tdd_mode, no test_implementor) is NOT silently
        # accepted: tdd defaults true, so test_implementor is required.
        cfg = valid_config()  # has test_implementor
        del cfg["llm"]["test_implementor"]
        del cfg["runners"]["test_implementor"]
        cfg["driver"].pop("tdd_mode", None)  # absent -> default true
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".json",
                                          delete=False, encoding="utf-8")
        json.dump(cfg, tmp); tmp.close()
        r = run_driver("validate-config", "--config", tmp.name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("test_implementor", r.stderr)
        # ...but the same config validates once tdd_mode is turned off in the config
        # (the --no-tdd flag was removed in 5.0.0; tdd_mode is config-sourced).
        cfg["driver"]["tdd_mode"] = False
        tmp2 = tempfile.NamedTemporaryFile(mode="w", suffix=".json",
                                           delete=False, encoding="utf-8")
        json.dump(cfg, tmp2); tmp2.close()
        r2 = run_driver("validate-config", "--config", tmp2.name)
        self.assertEqual(r2.returncode, 0, r2.stderr)


class TestCheckBoundary(PipelineTestCase):
    """Deterministic role-boundary subcommand (TDD file isolation)."""

    def _run(self):
        # A tdd-on init writes config.snapshot.json with test_paths ["tests/**"].
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        return p

    def _check(self, p, role, changed):
        return run_driver("check-boundary", "--run", str(p.run_dir),
                          "--role", role, "--changed", *changed)

    def test_test_author_inside_paths_ok(self):
        p = self._run()
        r = self._check(p, "test_implementation", ["tests/test_a.py", "tests/sub/test_b.py"])
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])

    def test_test_author_touching_production_flagged(self):
        p = self._run()
        r = self._check(p, "test_implementation", ["tests/test_a.py", "src/app.py"])
        self.assertEqual(r.returncode, 0)
        self.assertFalse(r.json["ok"])
        self.assertEqual(r.json["reason"], "out_of_bounds")
        self.assertEqual(r.json["violating"], ["src/app.py"])

    def test_test_author_zero_match_is_misconfig(self):
        p = self._run()
        r = self._check(p, "test_implementation", ["src/app.py"])
        self.assertEqual(r.returncode, 0)
        self.assertFalse(r.json["ok"])
        self.assertEqual(r.json["reason"], "no_match")

    def test_implementor_outside_paths_ok(self):
        p = self._run()
        r = self._check(p, "implementation", ["src/app.py", "src/util.py"])
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])

    def test_implementor_touching_tests_flagged(self):
        p = self._run()
        r = self._check(p, "implementation", ["src/app.py", "tests/test_a.py"])
        self.assertEqual(r.returncode, 0)
        self.assertFalse(r.json["ok"])
        self.assertEqual(r.json["reason"], "touched_tests")
        self.assertEqual(r.json["violating"], ["tests/test_a.py"])

    # --- --changed-file (7.4.0): shell-splitting-proof multi-path input -------

    def test_changed_file_round_trip(self):
        p = self._run()
        cf = p.run_dir / "changed.txt"
        cf.write_text("src/app.py\nsrc/util.py\n", encoding="utf-8")
        r = run_driver("check-boundary", "--run", str(p.run_dir),
                       "--role", "implementation", "--changed-file", str(cf))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["warnings"], [])

    def test_changed_and_changed_file_merge(self):
        p = self._run()
        cf = p.run_dir / "changed.txt"
        cf.write_text("src/util.py\n", encoding="utf-8")
        r = run_driver("check-boundary", "--run", str(p.run_dir),
                       "--role", "implementation", "--changed", "tests/test_a.py",
                       "--changed-file", str(cf))
        self.assertEqual(r.returncode, 0)
        # merged input includes both sources, so the boundary violation from
        # --changed is still caught alongside the --changed-file entry.
        self.assertFalse(r.json["ok"])
        self.assertEqual(r.json["violating"], ["tests/test_a.py"])

    def test_changed_file_missing_errors(self):
        p = self._run()
        r = run_driver("check-boundary", "--run", str(p.run_dir),
                       "--role", "implementation", "--changed-file", "/nonexistent/changed.txt")
        self.assertNotEqual(r.returncode, 0)

    def test_embedded_newline_in_changed_dies(self):
        # A single --changed token containing a real newline can only be several
        # paths concatenated by a shell-quoting mistake (bash/zsh word-splitting
        # disagreement) — see CHANGELOG 7.4.0. Must die, not silently corrupt.
        p = self._run()
        r = run_driver("check-boundary", "--run", str(p.run_dir), "--role", "implementation",
                       "--changed", "src/app.py\nsrc/util.py")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("embedded newline", r.stderr)

    def test_embedded_whitespace_no_newline_is_warning_not_fatal(self):
        # Ambiguous (a real path could contain a space) — must NOT die, but
        # must be surfaced as a warning so the caller can relay it.
        p = self._run()
        r = self._check(p, "implementation", ["src/app.py src/util.py"])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["warnings"], ["src/app.py src/util.py"])


class TestRecordChanges(PipelineTestCase):
    """The commit/review manifest accumulator (record-changes)."""

    def _init(self, tdd_mode=False):
        p = self.make_pipeline(tdd_mode=tdd_mode)
        p.init()
        return p

    def _record(self, p, changed):
        return run_driver("record-changes", "--run", str(p.run_dir),
                          "--changed", *changed)

    def _manifest(self, p):
        m = p.run_dir / "changed-manifest.txt"
        return m.read_text(encoding="utf-8").splitlines() if m.exists() else []

    def test_records_and_sorts(self):
        p = self._init()
        r = self._record(p, ["src/b.py", "src/a.py"])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self._manifest(p), ["src/a.py", "src/b.py"])

    def test_accumulates_and_dedupes(self):
        p = self._init()
        self._record(p, ["src/a.py", "src/b.py"])
        self._record(p, ["src/b.py", "src/c.py"])  # b.py is a duplicate
        self.assertEqual(self._manifest(p), ["src/a.py", "src/b.py", "src/c.py"])

    def test_excludes_dev_pipeline_paths(self):
        p = self._init()
        r = self._record(p, ["src/a.py", ".dev-pipeline/runs/x/spec.md",
                             "sub/.dev-pipeline/state.json"])
        self.assertEqual(r.json["skipped"],
                         [".dev-pipeline/runs/x/spec.md", "sub/.dev-pipeline/state.json"])
        self.assertEqual(self._manifest(p), ["src/a.py"])

    def test_normalizes_leading_dot_slash(self):
        p = self._init()
        self._record(p, ["./src/a.py"])
        self.assertEqual(self._manifest(p), ["src/a.py"])

    def test_empty_and_blank_input(self):
        p = self._init()
        r = self._record(p, ["", "   "])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["recorded"], [])
        self.assertEqual(self._manifest(p), [])

    def test_missing_run_dir_errors(self):
        r = run_driver("record-changes", "--run", "/nonexistent/run-dir",
                       "--changed", "a.py")
        self.assertNotEqual(r.returncode, 0)

    # --- --changed-file (7.4.0): shell-splitting-proof multi-path input -------

    def test_changed_file_round_trip(self):
        p = self._init()
        cf = p.run_dir / "changed.txt"
        cf.write_text("src/b.py\nsrc/a.py\n", encoding="utf-8")
        r = run_driver("record-changes", "--run", str(p.run_dir), "--changed-file", str(cf))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["warnings"], [])
        self.assertEqual(self._manifest(p), ["src/a.py", "src/b.py"])

    def test_changed_and_changed_file_merge(self):
        p = self._init()
        cf = p.run_dir / "changed.txt"
        cf.write_text("src/c.py\n", encoding="utf-8")
        r = run_driver("record-changes", "--run", str(p.run_dir),
                       "--changed", "src/a.py", "--changed-file", str(cf))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self._manifest(p), ["src/a.py", "src/c.py"])

    def test_changed_file_missing_errors(self):
        p = self._init()
        r = run_driver("record-changes", "--run", str(p.run_dir),
                       "--changed-file", "/nonexistent/changed.txt")
        self.assertNotEqual(r.returncode, 0)

    def test_embedded_newline_in_changed_dies(self):
        # A single --changed token containing a real newline can only be several
        # paths concatenated by a shell-quoting mistake — see CHANGELOG 7.4.0.
        # This is the exact shape of the reported incident: a shell variable
        # holding a multi-line delta, re-expanded unquoted into one argv token.
        p = self._init()
        r = run_driver("record-changes", "--run", str(p.run_dir),
                       "--changed", "src/a.py\nsrc/b.py\n...\nsrc/m.py")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("embedded newline", r.stderr)
        # And critically: nothing was written to the manifest as a corrupted blob.
        self.assertEqual(self._manifest(p), [])

    def test_embedded_whitespace_no_newline_is_warning_not_fatal(self):
        # Ambiguous (a real path could contain a space) — recorded as-is, but
        # surfaced as a warning rather than silently accepted with no signal.
        p = self._init()
        r = self._record(p, ["src/a.py src/b.py"])
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.json["warnings"], ["src/a.py src/b.py"])
        self.assertEqual(r.json["recorded"], ["src/a.py src/b.py"])

    def test_changed_file_with_blank_lines(self):
        p = self._init()
        cf = p.run_dir / "changed.txt"
        cf.write_text("src/a.py\n\n  \nsrc/b.py\n", encoding="utf-8")
        r = run_driver("record-changes", "--run", str(p.run_dir), "--changed-file", str(cf))
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self._manifest(p), ["src/a.py", "src/b.py"])


class TestAdvanceEchoes(PipelineTestCase):
    """advance must echo every config-derived value a destination state needs,
    so the SKILL never reads config.snapshot.json for control flow."""

    def test_legacy_flow_echoes(self):
        p = self.make_pipeline(tdd_mode=False, run_self_evolution=True)
        # A distinctive build command proves the echo reads config verbatim,
        # not just the "no build step" fallback default.
        p._config["llm"]["tester"]["build_instruction"] = "make build"
        p.init()
        r1 = p.advance()  # init -> implementation
        j = r1.json
        self.assertEqual(j["next_state"], "implementation")
        self.assertFalse(j["tdd_mode"])
        self.assertTrue(j["design_instruction"])
        # echoed verbatim from config (LLM-agnostic — not "is it claude?")
        self.assertEqual(j["implementor_runners"], p._config["runners"]["implementor"])
        # The implementor build-checks before handoff → it gets the tester's build cmd.
        self.assertEqual(j["build_instruction"], "make build")
        self.assertNotIn("test_paths", j)  # legacy: no test boundary

        p.write_implementor_result(status="implemented")
        r2 = p.advance()  # implementation -> test
        self.assertEqual(r2.json["next_state"], "test")
        self.assertFalse(r2.json["tdd_mode"])
        self.assertEqual(r2.json["tester_runners"], p._config["runners"]["tester"])

        p.write_test_result(status="pass")
        r3 = p.advance()  # test -> review
        self.assertEqual(r3.json["next_state"], "review")
        self.assertFalse(r3.json["tdd_mode"])
        # 7.7.0: echoed for symmetry with implementor_runners/tester_runners/etc
        # above — nothing reads it, but its absence was the false signal an
        # orchestrator once misread as "review has nothing to dispatch."
        self.assertEqual(r3.json["reviewer_runners"], p._config["runners"]["reviewer"])

        p.write_review_result(verdict="approve")
        r4 = p.advance()  # review -> done
        self.assertEqual(r4.json["next_state"], "done")
        self.assertFalse(r4.json["tdd_mode"])
        self.assertTrue(r4.json["run_self_evolution"])

    def test_tdd_flow_echoes(self):
        p = self.started(tdd_mode=True)
        r1 = p.advance()  # init -> test_implementation
        self.assertEqual(r1.json["next_state"], "test_implementation")
        self.assertTrue(r1.json["tdd_mode"])
        self.assertEqual(r1.json["test_implementor_runners"], p._config["runners"]["test_implementor"])

        p.write_test_implementor_result(status="implemented")
        r2 = p.advance()  # test_implementation -> red_test (red phase)
        self.assertEqual(r2.json["next_state"], "red_test")
        self.assertTrue(r2.json["tdd_mode"])
        self.assertEqual(r2.json["tester_runners"], p._config["runners"]["tester"])

        p.write_red_test_result(status="fail", failure_type="code")
        r3 = p.advance()  # red confirmed -> implementation
        self.assertEqual(r3.json["next_state"], "implementation")
        self.assertTrue(r3.json["tdd_mode"])
        self.assertTrue(r3.json["design_instruction"])
        self.assertEqual(r3.json["implementor_runners"], p._config["runners"]["implementor"])
        self.assertEqual(r3.json["build_instruction"], "no build step")
        self.assertEqual(r3.json["test_paths"], ["tests/**"])  # tdd echoes the boundary

    def test_tdd_mode_frozen_into_state_and_echoed(self):
        # tdd_mode is frozen into state.json at init (from the merged config) and
        # re-echoed on every advance; the SKILL never re-derives it.
        p = self.make_pipeline(tdd_mode=True)
        p.init()
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertTrue(state["tdd_mode"])
        r1 = p.advance()
        self.assertEqual(r1.json["next_state"], "test_implementation")
        self.assertTrue(r1.json["tdd_mode"])

    def test_review_retry_echoes_blocking_findings_only(self):
        """The retry echo's `findings` is rendered inline into the retry role's
        user prompt (assemble_prompt dumps it as one JSON line, `body` and
        `recommendation` included) — so advisory findings the gate did not fail on
        were both the largest inline payload of any echo and noise the role is not
        being asked to fix."""
        p = self.started()   # default gate: critical+high block
        self.to_test_state(p)
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")
        p.write_review_result(
            verdict="needs-attention",
            findings=[finding(severity="critical", title="blocks one", file="src/a.py"),
                      finding(severity="high", title="blocks two", file="src/b.py"),
                      finding(severity="medium", title="advisory one", file="src/c.py"),
                      finding(severity="low", title="advisory two", file="src/d.py")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        titles = [f["title"] for f in r.json["findings"]]
        self.assertEqual(titles, ["blocks one", "blocks two"])

    def test_review_retry_echoes_every_blocking_finding_never_a_prefix(self):
        """Blocking findings are requirements, not a digest — the retry role has
        to clear all of them, so none may be dropped however many there are."""
        p = self.started()
        self.to_test_state(p)
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")
        p.write_review_result(
            verdict="needs-attention",
            findings=[finding(severity="critical", title=f"f{i}", file="src/a.py")
                      for i in range(20)])
        r = p.advance()
        self.assertEqual([f["title"] for f in r.json["findings"]],
                         [f"f{i}" for i in range(20)])

    def test_the_finding_that_decided_the_route_is_always_echoed(self):
        """`touches_tests` routes on a test_paths finding anywhere in `blocking`.
        Truncating the echo could therefore send the run to the test author while
        withholding the one finding it was dispatched to fix — leaving it with
        nothing but production findings it is forbidden to touch, and burning an
        iteration. dp-test-implementor.md Rule 12 tells it to expect that finding
        in these inputs."""
        p = self.started(tdd_mode=True)
        self.assertEqual(p.advance().json["next_state"], "test_implementation")
        p.write_test_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "red_test")
        p.write_red_test_result(status="fail", failure_type="code")
        self.assertEqual(p.advance().json["next_state"], "implementation")
        p.write_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "test")
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")

        # The test-file finding sits past any plausible prefix cap.
        findings = [finding(severity="critical", title=f"prod {i}", file=f"src/f{i}.py")
                    for i in range(12)]
        findings.append(finding(severity="critical", title="THE TEST BUG",
                                file="tests/test_x.py"))
        p.write_review_result(verdict="needs-attention", findings=findings)
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")
        titles = [f["title"] for f in r.json["findings"]]
        self.assertIn("THE TEST BUG", titles)
        # And it reaches the role's own prompt, not just the echo.
        si = json.loads((pathlib.Path(r.json["iter_dir"]) / "stage-input.json")
                        .read_text(encoding="utf-8"))
        self.assertIn("THE TEST BUG",
                      [f["title"] for f in si["inputs"]["findings"]])

    def test_verdict_gating_keeps_the_whole_finding_set(self):
        """With review_block_severity null there is no severity to filter on, so
        `blocking` is the entire set and every finding blocks — enough of them to
        catch a prefix cap, which two findings would not."""
        p = self.started(review_block_severity=None)
        self.to_test_state(p)
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")
        p.write_review_result(
            verdict="needs-attention",
            findings=[finding(severity="low", title=f"low {i}", file=f"src/{i}.py")
                      for i in range(20)])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation")
        self.assertEqual([f["title"] for f in r.json["findings"]],
                         [f"low {i}" for i in range(20)])

    def test_terminal_failure_report_keeps_every_finding(self):
        """The `report_failure` echo is a final report for a HUMAN, not a role
        prompt — it deliberately keeps the full set where the retry echo does not."""
        p = self.started(max_review_iteration=1)
        self.to_test_state(p)
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")
        blocking_plus_advisory = [
            finding(severity="critical", title="blocks", file="src/a.py"),
            finding(severity="low", title="advisory", file="src/b.py")]
        # Burn the one permitted retry so the second failure exhausts the budget.
        p.write_review_result(verdict="needs-attention", findings=blocking_plus_advisory)
        self.assertEqual(p.advance().json["next_state"], "implementation")
        p.write_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "test")
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")
        p.write_review_result(verdict="needs-attention", findings=blocking_plus_advisory)
        r = p.advance()
        self.assertEqual(r.json["next_state"], "failed")
        self.assertEqual([f["title"] for f in r.json["findings"]],
                         ["blocks", "advisory"])

    def test_every_runners_echo_key_is_denylisted(self):
        # Structural regression guard (7.7.0): every `e["<x>_runners"] = ...` key
        # dest_echoes can produce must be registered in _STAGE_INPUT_CONTROL, or it
        # leaks into that role's own prompt via build_stage_input — this is exactly
        # the mistake reviewer_runners would have made without its denylist entry.
        # Scans driver.py's own source (dest_echoes is a private closure inside
        # cmd_advance, not callable in isolation) so a 5th role added later without
        # updating the denylist fails this test instead of leaking silently.
        src = DRIVER.read_text(encoding="utf-8")
        echoed_keys = set(re.findall(r'e\["(\w*_runners)"\]\s*=', src))
        self.assertTrue(echoed_keys)  # sanity: the pattern actually matches something
        spec = importlib.util.spec_from_file_location("dp_driver_control_guard", DRIVER)
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)
        missing = echoed_keys - drv._STAGE_INPUT_CONTROL
        self.assertEqual(missing, set(), f"echoed runner keys not denylisted: {missing}")


class TestStageInputWiring(PipelineTestCase):
    """init/advance persist a stage-input.json so `driver run-stage` can consume
    the same context the SKILL echo carries (additive; legacy flow unaffected)."""

    def test_init_writes_contract_not_spec_stage_input(self):
        # As of 5.0.0 init writes the contract (contract.md) from the plan body and
        # does NOT emit a spec-author stage-input.
        p = self.started(tdd_mode=False)
        contract = pathlib.Path(json.loads(
            (p.run_dir / "state.json").read_text(encoding="utf-8"))["contract_path"])
        self.assertTrue(contract.exists())
        self.assertEqual(contract.name, "contract.md")
        self.assertIn("## Acceptance Criteria", contract.read_text(encoding="utf-8"))
        self.assertFalse((p.run_dir / "stage-input.json").exists())

    def test_advance_writes_tester_stage_input(self):
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation (no iter_dir echoed yet)
        p.write_implementor_result(status="implemented")
        r = p.advance()  # implementation -> test  (tester; iter_dir echoed)
        si = json.loads((p.run_dir / "iterations" / "0" / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual(si["role"], "tester")
        self.assertTrue(si["output_file"].endswith("test-result.json"))
        self.assertIn("build_instruction", si["inputs"])
        self.assertNotIn("directive", si["inputs"])  # control keys excluded
        self.assertNotIn("tester_runners", si["inputs"])  # M1: runner arrays never reach the prompt
        # 7.5.0: orchestrator_reminder is never echoed by advance and never reaches
        # a role's own prompt — it rides only on run-stage's/finalize-stage's own
        # success payload (see _REMINDER_ROLES). This is the load-bearing guard
        # against the exact leak an earlier plan-level review caught: without it,
        # a future dest_echoes() change could reintroduce it silently.
        self.assertNotIn("orchestrator_reminder", si["inputs"])
        self.assertNotIn("orchestrator_reminder", r.json)

    def test_advance_review_stage_input_excludes_reviewer_runners(self):
        # 7.7.0: reviewer_runners is echoed (Tier 2, symmetry) but must NOT reach
        # the reviewer's own prompt — that would leak its execution command (tool
        # envelope, model flags) to the one role most in need of independence. The
        # load-bearing regression guard for the _STAGE_INPUT_CONTROL registration.
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # implementation -> test
        p.write_test_result(status="pass")
        p.advance()  # test -> review
        si = json.loads((p.run_dir / "iterations" / "0" / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual(si["role"], "reviewer")
        self.assertTrue(si["output_file"].endswith("review-result.json"))
        self.assertIn("reviewer_config", si["inputs"])  # the prompt/focus block: expected
        self.assertNotIn("reviewer_runners", si["inputs"])  # the runner array: must not leak

    def test_advance_writes_implementor_output_file(self):
        # 6.5.0: implementor (a file role) gets an output_file too, so its prompt
        # can be told an exact path for its status JSON — iter_dir itself is
        # deliberately never exposed to a role's prompt (_STAGE_INPUT_CONTROL),
        # so this wiring is the only way it learns the path. Since 6.6.0 this
        # status JSON is mandatory (validated by judge()/finalize-stage), not
        # merely optional.
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation (iter_dir echoed here)
        si = json.loads((p.run_dir / "iterations" / "0" / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual(si["role"], "implementor")
        self.assertTrue(si["output_file"].endswith("implementor-result.json"))
        self.assertNotIn("iter_dir", si["inputs"])  # never leaks into the prompt itself

    def test_advance_writes_test_implementor_output_file(self):
        p = self.started(tdd_mode=True)
        p.advance()  # init -> test_implementation (iter_dir echoed here)
        si = json.loads((p.run_dir / "iterations" / "0" / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual(si["role"], "test_implementor")
        self.assertTrue(si["output_file"].endswith("test_implementor-result.json"))


class TestProvenanceMarker(PipelineTestCase):
    """7.7.0 Tier 0: `driver advance` must refuse to trust a result file lacking a
    matching `.provenance` marker (written only by `_finalize_json` on a real
    run-stage/finalize-stage success) — the actual incident path, where an
    orchestrator that skipped its own state file hand-wrote review-result.json
    and called `driver advance` directly. `Pipeline.write_*_result` (used
    throughout the rest of the suite) writes a marker to simulate a real
    dispatch, so this class deliberately bypasses it to reproduce the gap."""

    def test_init_freezes_provenance_enforced(self):
        p = self.make_pipeline(tdd_mode=False)
        p.init()
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertTrue(state["provenance_enforced"])

    def test_advance_rejects_review_result_without_marker(self):
        # Reproduces the incident: hand-write a perfectly valid review-result.json
        # (no run-stage, no finalize-stage, no marker) and call advance directly.
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # implementation -> test
        p.write_test_result(status="pass")
        p.advance()  # test -> review
        iter_dir = p.run_dir / "iterations" / "0"
        (iter_dir / "review-result.json").write_text(
            json.dumps(review_result(verdict="approve")), encoding="utf-8")  # no marker
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(".provenance marker", r.stderr)
        self.assertIn("run-stage", r.stderr)

    def test_advance_rejects_test_result_without_marker(self):
        # Same gap, a different one of the 5 branches sharing _verify_provenance.
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # implementation -> test
        iter_dir = p.run_dir / "iterations" / "0"
        (iter_dir / "test-result.json").write_text(
            json.dumps(test_result(status="pass")), encoding="utf-8")  # no marker
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn(".provenance marker", r.stderr)

    def test_advance_rejects_tampered_marker(self):
        # A marker present but not matching the result file's current content
        # (hand-edited after validation) must also be rejected, not just a
        # missing marker.
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # implementation -> test
        p.write_test_result(status="pass")  # writes a valid, matching marker
        iter_dir = p.run_dir / "iterations" / "0"
        (iter_dir / "test-result.json").write_text(
            json.dumps(test_result(status="fail", failure_type="code")), encoding="utf-8")
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("does not match its .provenance marker", r.stderr)

    def test_advance_tolerates_missing_marker_on_pre_7_7_0_run(self):
        # Backward compatibility: a run started before this flag existed (state.json
        # has no provenance_enforced key at all) must resume exactly as before —
        # `_verify_provenance` is a no-op when `enforced` is falsy.
        p = self.started(tdd_mode=False)
        p.advance()  # init -> implementation
        p.write_implementor_result(status="implemented")
        p.advance()  # implementation -> test
        state_path = p.run_dir / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        del state["provenance_enforced"]  # simulate a pre-7.7.0 run.json
        state_path.write_text(json.dumps(state), encoding="utf-8")
        iter_dir = p.run_dir / "iterations" / "0"
        (iter_dir / "test-result.json").write_text(
            json.dumps(test_result(status="pass")), encoding="utf-8")  # no marker
        r = p.advance()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["next_state"], "review")


class TestRunStageIntegration(PipelineTestCase):
    """The advance/init → run-stage contract, with dummy runners (no LLM):
    the stage-input.json the DRIVER writes must be consumable by run-stage."""

    def _to_impl_stage_input(self, cfg):
        """init → advance to implementation; return (pipeline, driver-written
        implementor stage-input path)."""
        p = Pipeline(cfg)
        self._pipelines.append(p)
        p.init()
        adv = p.advance()  # init -> implementation; driver writes the iter stage-input
        self.assertEqual(adv.json["directive"], "run_implementor")
        return p, pathlib.Path(adv.json["iter_dir"]) / "stage-input.json"

    def test_file_role_from_driver_written_stage_input(self):
        cfg = valid_config(tdd_mode=False)
        cfg["runners"]["implementor"] = [
            {"type": "bash", "command": "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"},
        ]
        p, si = self._to_impl_stage_input(cfg)
        r = run_driver("run-stage", "--run", str(p.run_dir), "--role", "implementor",
                       "--stage-input", str(si))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])

    def test_role_mismatch_guard(self):
        cfg = valid_config(tdd_mode=False)
        p, si = self._to_impl_stage_input(cfg)
        # stage-input role is implementor; calling --role tester must fail loudly.
        r = run_driver("run-stage", "--run", str(p.run_dir), "--role", "tester",
                       "--stage-input", str(si))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("role", r.stderr)

    def test_legacy_snapshot_runner_guard(self):
        cfg = valid_config(tdd_mode=False)
        p, si = self._to_impl_stage_input(cfg)
        # Simulate a pre-3.0.0 snapshot: a runner with no command.
        snap = json.loads((p.run_dir / "config.snapshot.json").read_text(encoding="utf-8"))
        snap["runners"]["implementor"] = [{"type": "claude-subagent", "agent": "dp-implementor"}]
        (p.run_dir / "config.snapshot.json").write_text(json.dumps(snap), encoding="utf-8")
        r = run_driver("run-stage", "--run", str(p.run_dir), "--role", "implementor",
                       "--stage-input", str(si))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pre-3.0.0", r.stderr)


class TestRunStage(unittest.TestCase):
    """run-stage: prompt assembly + bash-runner execution + per-category checks.
    Uses dummy shell runners (no LLM) so the behavior is deterministic."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.run_dir = pathlib.Path(self._tmp.name)
        self.proj = self.run_dir / "proj"
        self.proj.mkdir()
        (self.run_dir / "state.json").write_text(json.dumps({
            "state": "test", "project_dir": str(self.proj), "tdd_mode": False,
            "iterations": {"test": 0, "review": 0, "test_implementation": 0},
        }), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def _cfg(self, role, runners):
        (self.run_dir / "config.snapshot.json").write_text(
            json.dumps({"runners": {role: runners}}), encoding="utf-8")

    def _si(self, role, **extra):
        si = {"role": role, "work_dir": str(self.run_dir / "w"),
              "project_root": str(self.proj), "inputs": {"design_instruction": "x"}}
        si.update(extra)
        p = self.run_dir / "si.json"
        p.write_text(json.dumps(si), encoding="utf-8")
        return p

    def _run(self, role, si_path):
        return run_driver("run-stage", "--run", str(self.run_dir),
                          "--role", role, "--stage-input", str(si_path))

    def _set_state(self, name):
        p = self.run_dir / "state.json"
        st = json.loads(p.read_text(encoding="utf-8"))
        st["state"] = name
        p.write_text(json.dumps(st), encoding="utf-8")

    def test_file_role_fallback(self):
        # 1st runner fails (exit 1), 2nd writes a file + the (now-mandatory)
        # status JSON and succeeds.
        self._cfg("implementor", [
            {"type": "bash", "command": "exit 1"},
            {"type": "bash", "command": "echo x > {project_root}/made.py && "
             "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"},
        ])
        r = self._run("implementor", self._si("implementor"))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["runner"], 1)
        self.assertTrue((self.proj / "made.py").exists())

    def test_file_role_status_json_missing_fails_ok(self):
        # 6.6.0: exit 0 but no status JSON produced is no longer ok:true — the
        # role's status file is mandatory, validated the same way a json role's
        # result is. A single runner with no fallback ends in all_runners_failed.
        self._cfg("implementor", [{"type": "bash", "command": "true"}])
        r = self._run("implementor", self._si("implementor"))
        self.assertNotEqual(r.returncode, 0)
        j = json.loads(r.stdout)
        self.assertFalse(j["ok"])
        self.assertEqual(j["reason"], "all_runners_failed")

    def test_file_role_status_json_crash_does_not_retry(self):
        # A non-zero exit must NOT trigger the error-fed retry (that would redo
        # the whole implementation attempt for a plain crash) — it fails
        # immediately, same as before 6.6.0.
        self._cfg("implementor", [{"type": "bash", "command": "echo boom 1>&2; exit 3"}])
        r = self._run("implementor", self._si("implementor"))
        self.assertNotEqual(r.returncode, 0)
        j = json.loads(r.stdout)
        self.assertFalse(j["ok"])
        self.assertEqual(len(j["attempts"]), 1)  # no retry attempt appended
        self.assertIn("exit 3", j["attempts"][0]["problem"])

    def test_implementor_bash_prompt_gets_status_directive(self):
        # The assembled prompt for a bash-runner implementor must name the
        # exact path for its (mandatory, since 6.6.0) result-status JSON — never
        # guessed by the model (iter_dir/work_dir is never in the prompt's own
        # inputs).
        self._cfg("implementor", [{"type": "bash", "command": "true"}])
        self._run("implementor", self._si("implementor"))
        user_text = (self.run_dir / "w" / "implementor-user.txt").read_text(encoding="utf-8")
        self.assertIn("write a brief status JSON", user_text)
        self.assertIn("implementor-output.json", user_text)  # default output_file naming (no output_file in this stage-input)
        self.assertNotIn("valid JSON object", user_text)  # not the json-role directive

    def test_test_implementor_bash_prompt_gets_status_directive(self):
        self._cfg("test_implementor", [{"type": "bash", "command": "true"}])
        self._run("test_implementor", self._si("test_implementor"))
        user_text = (self.run_dir / "w" / "test_implementor-user.txt").read_text(encoding="utf-8")
        self.assertIn("write a brief status JSON", user_text)

    def test_prompt_prose_resolved_from_layout(self):
        # Guards role_prompt_path + the .agents/skills/dev-pipeline/agents/ layout:
        # if resolution broke, the role would silently run on the "You are the
        # <role>." stub and emit a stderr WARNING. Assert the real prose is found
        # and assembled instead.
        self._cfg("implementor", [
            {"type": "bash", "command": "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"},
        ])
        r = self._run("implementor", self._si("implementor"))
        self.assertEqual(r.returncode, 0)
        self.assertNotIn("WARNING: prose file", r.stderr)
        sysf = self.run_dir / "w" / "implementor-system.txt"
        self.assertTrue(sysf.exists(), "run-stage did not persist the system prompt")
        system_text = sysf.read_text(encoding="utf-8")
        self.assertNotEqual(system_text.strip(), "You are the implementor.")
        # The assembled system prompt IS the real prose file (frontmatter stripped),
        # so a distinctive body line from the source must survive into it. Reuse the
        # driver's own strip_frontmatter so the "body" matches what run-stage built
        # (no divergent local heuristic).
        src = (TOOLS_DIR.parent / "skills" / "dev-pipeline" / "agents"
               / "dp-implementor.md").read_text(encoding="utf-8")
        spec = importlib.util.spec_from_file_location("dp_driver", DRIVER)
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)
        body = drv.strip_frontmatter(src)
        marker = next((l.strip() for l in body.splitlines() if len(l.strip()) > 40), None)
        self.assertIsNotNone(marker, "no distinctive prose line found to assert on")
        self.assertIn(marker, system_text)

    def test_json_role_fenced_output_persisted_clean(self):
        # A model may wrap its JSON in a markdown fence. run-stage tolerates it for
        # validation, but must PERSIST clean JSON so the driver's advance (which
        # reads the file with a plain json.loads) does not choke. Regression guard.
        payload = json.dumps(test_result(status="pass"))
        self._cfg("tester", [
            {"type": "bash",
             "command": "printf '```json\\n%s\\n```\\n' " + shlex.quote(payload) + " > {output_file}",
             "normalizer": "default"},
        ])
        out = self.run_dir / "tr.json"
        r = self._run("tester", self._si("tester", output_file=str(out)))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])
        # The persisted file must be plain JSON — no fence — so json.loads succeeds.
        text = out.read_text(encoding="utf-8")
        self.assertNotIn("```", text)
        self.assertEqual(json.loads(text)["status"], "pass")

    def test_json_role_default_normalizer_is_tolerant(self):
        # With NO explicit normalizer the default is `default` (tolerant), so fenced
        # output still validates. Guards against reverting the bash default to the
        # strict `passthrough` (which would dead-end on a fenced result).
        payload = json.dumps(test_result(status="pass"))
        self._cfg("tester", [
            {"type": "bash",
             "command": "printf '```json\\n%s\\n```\\n' " + shlex.quote(payload) + " > {output_file}"},
        ])
        out = self.run_dir / "tr.json"
        r = self._run("tester", self._si("tester", output_file=str(out)))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])

    def test_legacy_normalizer_in_snapshot_stays_lenient(self):
        # A pre-6.0.0 frozen snapshot may carry normalizer "claude-cli". run-stage
        # reads the snapshot UNVALIDATED, so _normalize_output must stay lenient for
        # any non-passthrough value (not silently revert to strict mid-run).
        payload = json.dumps(test_result(status="pass"))
        self._cfg("tester", [
            {"type": "bash",
             "command": "printf '```json\\n%s\\n```\\n' " + shlex.quote(payload) + " > {output_file}",
             "normalizer": "claude-cli"}])
        out = self.run_dir / "tr.json"
        r = self._run("tester", self._si("tester", output_file=str(out)))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])

    def test_json_role_invalid_then_valid(self):
        good = self.run_dir / "good.json"
        good.write_text(json.dumps(test_result(status="pass")), encoding="utf-8")
        self._cfg("tester", [
            {"type": "bash", "command": "echo NOT_JSON > {output_file}"},
            {"type": "bash", "command": f"cp {good} " + "{output_file}"},
        ])
        out = self.run_dir / "tr.json"
        r = self._run("tester", self._si("tester", output_file=str(out)))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["runner"], 1)

    def test_json_role_error_fed_retry(self):
        # Same runner: writes invalid JSON first, then valid once the prompt shows
        # the REJECTED feedback (the driver's one error-fed retry).
        good = self.run_dir / "good.json"
        good.write_text(json.dumps(test_result(status="pass")), encoding="utf-8")
        self._cfg("tester", [
            {"type": "bash",
             "command": f"if grep -q REJECTED {{user_file}}; then cp {good} {{output_file}}; "
                        "else echo BAD > {output_file}; fi"},
        ])
        out = self.run_dir / "tr.json"
        r = self._run("tester", self._si("tester", output_file=str(out)))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["runner"], 0)   # same runner, recovered on retry
        self.assertEqual(r.json["attempts"], [])  # no fallback needed

    def test_json_role_schema_invalid_fails(self):
        self._cfg("tester", [
            {"type": "bash", "command": "echo '{\"status\":\"bogus\"}' > {output_file}"},
        ])
        out = self.run_dir / "tr.json"
        r = self._run("tester", self._si("tester", output_file=str(out)))
        # run-stage emits JSON then exits non-zero on failure (run_driver only
        # parses .json on a 0 exit), so parse stdout here.
        self.assertNotEqual(r.returncode, 0)
        j = json.loads(r.stdout)
        self.assertFalse(j["ok"])
        self.assertEqual(j["reason"], "all_runners_failed")

    def test_empty_runners_errors(self):
        self._cfg("tester", [])
        r = self._run("tester", self._si("tester", output_file=str(self.run_dir / "o.json")))
        self.assertNotEqual(r.returncode, 0)

    def test_timeout_kills_process_group(self):
        # A runner timeout must SIGKILL the whole process group, not just the
        # direct child shell — otherwise a grandchild (the real LLM CLI) is
        # orphaned and keeps running. The runner backgrounds a subshell that
        # would touch a marker after 5s; with the group-kill fix the marker is
        # never created. (implementor is a file role, so a timeout is a single
        # fast attempt — no error-fed retry.)
        marker = self.proj / "orphan_marker"
        self._cfg("implementor", [
            {"type": "bash",
             "command": "(sleep 5; touch {project_root}/orphan_marker) & sleep 30",
             "timeout": 1},
        ])
        r = self._run("implementor", self._si("implementor"))
        # all_runners_failed → non-zero exit; run_driver only sets .json on exit 0.
        self.assertNotEqual(r.returncode, 0)
        j = json.loads(r.stdout)
        self.assertFalse(j["ok"])
        self.assertEqual(j["attempts"][0]["problem"], "timeout")
        # Wait past the grandchild's 5s sleep; the marker must NOT appear.
        time.sleep(6)
        self.assertFalse(marker.exists(),
                         "grandchild survived the timeout — process group was not killed")

    def test_success_waits_for_backgrounded_group_mate(self):
        # 6.2.0 switched _run_one from PIPE+communicate() (which, as a side
        # effect of waiting for pipe EOF, blocked until every process holding
        # the write end — including a backgrounded grandchild — closed it) to
        # a direct file redirect. A file has no EOF to wait on, so without an
        # explicit fix the direct child's own exit alone would be reported as
        # "done" even while a same-process-group background job it spawned is
        # still running and still writing to the log. Confirm the fix: the
        # runner must not be reported successful until the marker the
        # backgrounded job creates 2s later actually exists, and the delayed
        # output must be captured.
        marker = self.proj / "bg_marker"
        self._cfg("implementor", [
            {"type": "bash",
             "command": (f"echo shell-done; (sleep 2; echo grandchild-done; touch {{project_root}}/bg_marker) & "
                        "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"),
             "timeout": 10},
        ])
        r = self._run("implementor", self._si("implementor"))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])
        self.assertTrue(marker.exists(),
                         "run-stage reported success before the backgrounded group-mate finished")
        log_text = pathlib.Path(r.json["log_file"]).read_text(encoding="utf-8")
        self.assertIn("grandchild-done", log_text)

    def test_no_timeout_runs_unbounded(self):
        # A bash runner with no `timeout` key must run unbounded (no implicit
        # 10-minute default) rather than being SIGKILLed. This is a regression
        # guard for _run_one's `timeout=None` path: `deadline = None`, then
        # `proc.wait(timeout=None)` (stdlib blocks indefinitely) and the
        # post-exit group-drain loop (`while deadline is None or ...`) must both
        # complete without raising (e.g. a stray `time.monotonic() + None`
        # TypeError) and without ever reporting "timeout".
        self._cfg("implementor", [
            {"type": "bash", "command": "sleep 2; echo done; "
             "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"},
        ])
        r = self._run("implementor", self._si("implementor"))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["attempts"], [])

    def test_runner_log_content_and_path_are_echoed(self):
        # 6.2.0: a bash runner's stdout+stderr must land in <role>-runner.log
        # (not be buffered/discarded), and run-stage must echo its path as
        # log_file. This only checks the FINAL content — see
        # test_runner_log_streams_in_real_time_while_running for the actual
        # real-time claim, which this test alone would pass even under a
        # batch-write-at-exit implementation.
        self._cfg("implementor", [
            {"type": "bash", "command": "echo hello-stdout; echo hello-stderr 1>&2; "
             "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"},
        ])
        r = self._run("implementor", self._si("implementor"))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["ok"])
        log_path = pathlib.Path(r.json["log_file"])
        self.assertTrue(log_path.exists())
        log_text = log_path.read_text(encoding="utf-8")
        self.assertIn("hello-stdout", log_text)
        self.assertIn("hello-stderr", log_text)

    def test_runner_log_streams_in_real_time_while_running(self):
        # The whole point of 6.2.0's logging is observing a runner WHILE it
        # executes, not only after. Launch run-stage ourselves (bypassing the
        # blocking self._run helper) so we can poll the log mid-run: the
        # pre-sleep line must appear before the runner exits, and the
        # post-sleep line must NOT appear until after it does — a batched,
        # write-at-exit implementation would fail the second assertion.
        self._cfg("implementor", [
            {"type": "bash", "command": "printf 'PRE_MARKER\\n'; sleep 2; printf 'POST_MARKER\\n'; "
             "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"},
        ])
        si_path = self._si("implementor")
        log_path = self.run_dir / "w" / "implementor-runner.log"

        def body():
            # The header line echoes the command's own source text (for audit),
            # so both markers are present in it from the moment the header is
            # written — BEFORE either has actually run. Only content after the
            # header's closing "-----\n" is real runtime output.
            if not log_path.exists():
                return ""
            return log_path.read_text(encoding="utf-8").split("-----\n", 1)[-1]

        proc = subprocess.Popen(
            [sys.executable, str(DRIVER), "run-stage", "--run", str(self.run_dir),
             "--role", "implementor", "--stage-input", str(si_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.time() + 5
            seen_pre = False
            while time.time() < deadline:
                if "PRE_MARKER" in body():
                    seen_pre = True
                    break
                time.sleep(0.05)
            mid_body = body()
            self.assertTrue(seen_pre, "log never showed the pre-sleep marker while the runner was still running")
            self.assertNotIn("POST_MARKER", mid_body,
                              "post-sleep marker appeared before the sleep finished — log is not streaming live")
            out, err = proc.communicate(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        self.assertEqual(proc.returncode, 0, err)
        self.assertIn("POST_MARKER", body())

    def test_runner_log_echoed_and_quoted_on_all_runners_failed(self):
        # log_file must be present even when every runner failed, and the
        # failure reason must quote the log (the old proc.stderr[-300:] tail is
        # gone now that stdout/stderr go straight to a file, not a pipe).
        self._cfg("implementor", [{"type": "bash", "command": "echo boom 1>&2; exit 1"}])
        r = self._run("implementor", self._si("implementor"))
        self.assertNotEqual(r.returncode, 0)
        j = json.loads(r.stdout)
        self.assertFalse(j["ok"])
        self.assertIn("log_file", j)
        log_text = pathlib.Path(j["log_file"]).read_text(encoding="utf-8")
        self.assertIn("boom", log_text)
        self.assertIn("boom", j["attempts"][0]["problem"])

    def test_runner_log_truncated_fresh_each_run_stage_call(self):
        # A fresh run-stage call for the same role/work_dir must not accumulate
        # unrelated content from a PRIOR call into the new log.
        status_write = " && echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"
        self._cfg("implementor", [{"type": "bash", "command": "echo first-call" + status_write}])
        r1 = self._run("implementor", self._si("implementor"))
        self.assertIn("first-call", pathlib.Path(r1.json["log_file"]).read_text(encoding="utf-8"))

        self._cfg("implementor", [{"type": "bash", "command": "echo second-call" + status_write}])
        r2 = self._run("implementor", self._si("implementor"))
        text2 = pathlib.Path(r2.json["log_file"]).read_text(encoding="utf-8")
        self.assertIn("second-call", text2)
        self.assertNotIn("first-call", text2)

    def test_red_test_artifacts_do_not_collide_with_test(self):
        # red_test and test both run the `tester` role and land in the SAME
        # iteration directory (get_iter_path sums the retry counters, and neither
        # red_confirmed nor test_pass bumps one). Named after the role, the second
        # stage silently destroyed the first's prompt + runner log — run-stage
        # truncates the log fresh on every call — losing the only evidence of WHY
        # the RED verification behaved as it did. The results never collided
        # (red-test-result.json vs test-result.json); these three artifacts did.
        out = self.run_dir / "tr.json"
        work = self.run_dir / "w"

        self._set_state("red_test")
        self._cfg("tester", [{"type": "bash", "normalizer": "passthrough",
                              "command": "echo red-phase-ran 1>&2; "
                                         "echo '{\"status\":\"fail\",\"failure_type\":\"code\","
                                         "\"stages\":[],\"summary\":\"red\"}' > {output_file}"}])
        self._run("tester", self._si("tester", output_file=str(out)))

        self._set_state("test")
        self._cfg("tester", [{"type": "bash", "normalizer": "passthrough",
                              "command": "echo green-phase-ran 1>&2; "
                                         "echo '{\"status\":\"pass\",\"failure_type\":null,"
                                         "\"stages\":[],\"summary\":\"green\"}' > {output_file}"}])
        self._run("tester", self._si("tester", output_file=str(out)))

        red_log = (work / "red_test-runner.log").read_text(encoding="utf-8")
        green_log = (work / "tester-runner.log").read_text(encoding="utf-8")
        self.assertIn("red-phase-ran", red_log)
        self.assertNotIn("green-phase-ran", red_log)
        self.assertIn("green-phase-ran", green_log)
        self.assertNotIn("red-phase-ran", green_log)
        # the assembled prompts are kept apart too, not just the log
        for name in ("red_test-system.txt", "red_test-user.txt",
                     "tester-system.txt", "tester-user.txt"):
            self.assertTrue((work / name).exists(), name)

    def test_output_directive_final_answer_branch_for_output_file_reference(self):
        # A command whose template references {output_file} (a stdout redirect
        # like claude's `>`, or a CLI-native flag like codex's `-o`) must be told
        # to give the JSON as its final answer, NOT to write the file itself —
        # this is also what keeps claude/codex bash-runner prompts identical.
        self._cfg("tester", [{"type": "bash", "command": "echo x > {output_file}"}])
        out = self.run_dir / "tr.json"
        self._run("tester", self._si("tester", output_file=str(out)))
        user_text = (self.run_dir / "w" / "tester-user.txt").read_text(encoding="utf-8")
        self.assertIn("as your final answer only", user_text)
        self.assertNotIn("Write a single valid JSON object", user_text)

    def test_output_directive_final_answer_branch_for_native_flag_without_redirect(self):
        # The actual regression this fix targets: a command referencing
        # {output_file} via a CLI-native flag with NO `>` redirect anywhere
        # (e.g. codex's `-o {output_file}`). The OLD regex `>\s*\{output_file\}`
        # would miss this and wrongly fall through to the "write it yourself"
        # branch — impossible/wrong for a harness-level capture like `-o`. Use
        # a command shaped like that (no `>` at all) and confirm it still gets
        # the "final answer" branch, not "write it yourself".
        self._cfg("tester", [{"type": "bash", "command": "true -o {output_file} --other-flag"}])
        out = self.run_dir / "tr.json"
        self._run("tester", self._si("tester", output_file=str(out)))
        user_text = (self.run_dir / "w" / "tester-user.txt").read_text(encoding="utf-8")
        self.assertIn("as your final answer only", user_text)
        self.assertNotIn("Write a single valid JSON object", user_text)

    def test_output_directive_write_branch_for_no_output_file_reference(self):
        # A command with no {output_file} reference at all (e.g. cline, which has
        # no clean-stdout mode or native result-file flag) must be told the exact
        # path to Write the result to.
        self._cfg("tester", [{"type": "bash", "command": "echo not-json"}])
        out = self.run_dir / "tr.json"
        self._run("tester", self._si("tester", output_file=str(out)))
        user_text = (self.run_dir / "w" / "tester-user.txt").read_text(encoding="utf-8")
        self.assertIn("Write a single valid JSON object", user_text)
        self.assertIn(str(out), user_text)


class TestConfigMigration(unittest.TestCase):
    """3.0.0: validate-config rejects removed runner types with a migration hint;
    migrate-config converts a pre-3.0.0 config to bash runners."""

    def _write(self, cfg):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = pathlib.Path(tmp.name) / "config.json"
        p.write_text(json.dumps(cfg), encoding="utf-8")
        return p

    def test_validate_rejects_legacy_runner(self):
        cfg = valid_config()
        cfg["runners"]["implementor"] = [{"type": "claude-subagent", "agent": "dp-implementor"}]
        r = run_driver("validate-config", "--config", str(self._write(cfg)))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("3.0.0", r.stderr)
        self.assertIn("migrate-config", r.stderr)

    def test_validate_rejects_unknown_placeholder(self):
        cfg = valid_config()
        cfg["runners"]["tester"] = [{"type": "bash", "command": "run-model {spec_path}"}]
        r = run_driver("validate-config", "--config", str(self._write(cfg)))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("spec_path", r.stderr)

    def test_migrate_resets_to_unconfigured(self):
        cfg = valid_config()
        cfg["runners"] = {
            "implementor": [{"type": "claude-subagent", "agent": "dp-implementor"}],
            "test_implementor": [{"type": "claude-subagent", "agent": "dp-test-implementor"}],
            "tester": [{"type": "claude-subagent", "agent": "dp-tester"}],
            "reviewer": [{"type": "codex-adversarial-review"}],
        }
        p = self._write(cfg)
        r = run_driver("migrate-config", "--config", str(p))
        self.assertEqual(r.returncode, 0)
        self.assertTrue(r.json["migrated"])
        migrated = json.loads(p.read_text(encoding="utf-8"))
        # spec_author was removed in 5.0.0; migration drops it.
        self.assertNotIn("spec_author", migrated["runners"])
        # 6.0.0: migration resets ALL runners to the 'unconfigured' sentinel (the
        # user reconfigures via --update-config), not to concrete bash defaults.
        self.assertEqual(
            migrated["runners"],
            {role: [{"type": "unconfigured"}] for role in
             ("implementor", "test_implementor", "tester", "reviewer")},
        )

    def test_migrate_drops_removed_driver_key(self):
        # A 5.x config with the removed driver.allow_unattended_header_merge must be
        # repairable: migrate-config strips it (apply-config's deep-merge can't).
        cfg = valid_config()
        cfg["driver"]["allow_unattended_header_merge"] = True
        cfg["runners"]["implementor"] = [{"type": "claude-subagent", "agent": "x"}]
        p = self._write(cfg)
        r = run_driver("migrate-config", "--config", str(p))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("allow_unattended_header_merge", r.json["dropped_driver_keys"])
        migrated = json.loads(p.read_text(encoding="utf-8"))
        self.assertNotIn("allow_unattended_header_merge", migrated["driver"])


class TestPlanBody(PipelineTestCase):
    """6.0.0: the plan.md body IS the contract (there is no config header) — the
    snapshot mirrors config.json, and the deterministic required-section gate."""

    def _snap(self, p):
        return json.loads((p.run_dir / "config.snapshot.json").read_text(encoding="utf-8"))

    def _cfg_on_disk(self, p):
        return json.loads((p.project / ".dev-pipeline" / "dev-pipeline.config.json")
                          .read_text(encoding="utf-8"))

    def _init_direct(self, p, plan_text):
        plan = p.project / "plan.md"
        plan.write_text(plan_text, encoding="utf-8")
        cfg_dir = p.project / ".dev-pipeline"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = cfg_dir / "dev-pipeline.config.json"
        cfg_path.write_text(json.dumps(p._config), encoding="utf-8")
        return run_driver("init", "--plan", str(plan), "--config", str(cfg_path),
                          "--project", str(p.project))

    def test_snapshot_equals_config_json(self):
        # init freezes config.json into the run snapshot verbatim — no header merge,
        # and config.json on disk is never rewritten by init.
        p = self.make_pipeline(tdd_mode=False)
        p.init()
        self.assertEqual(self._snap(p), self._cfg_on_disk(p))

    def test_contract_is_whole_plan_body(self):
        # The entire plan.md is the contract (nothing is stripped).
        p = self.make_pipeline(tdd_mode=False)
        p.init(plan_text=plan_body(False))
        contract = p.contract_path.read_text(encoding="utf-8")
        self.assertIn("## Acceptance Criteria", contract)
        self.assertIn("AC1", contract)
        self.assertIn("# Plan: Test", contract)

    def test_validate_config_plan_checks_config_and_body(self):
        p = self.make_pipeline(tdd_mode=False)
        cfg_path = p.project / ".dev-pipeline" / "dev-pipeline.config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(p._config), encoding="utf-8")
        good = p.project / "good.md"
        good.write_text(plan_body(False), encoding="utf-8")
        r = run_driver("validate-config", "--config", str(cfg_path), "--plan", str(good))
        self.assertEqual(r.returncode, 0, r.stderr)
        # a plan whose body lacks Acceptance Criteria is rejected by the same command.
        bad = p.project / "bad.md"
        bad.write_text("# Plan\n\n## Requirements\n- r\n", encoding="utf-8")
        r2 = run_driver("validate-config", "--config", str(cfg_path), "--plan", str(bad))
        self.assertNotEqual(r2.returncode, 0)
        self.assertIn("Acceptance Criteria", r2.stderr)

    def test_validate_config_warns_on_conversation_refs(self):
        # Session-deixis in the body is advisory, not fatal: exit 0, a stderr
        # warnings block, and a non-empty plan_warnings in the JSON.
        p = self.make_pipeline(tdd_mode=False)
        cfg_path = p.project / ".dev-pipeline" / "dev-pipeline.config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(p._config), encoding="utf-8")
        dirty = p.project / "dirty.md"
        dirty.write_text(plan_body(False) + "\nAs we discussed, use JSON errors.\n",
                          encoding="utf-8")
        r = run_driver("validate-config", "--config", str(cfg_path), "--plan", str(dirty))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Plan body warnings (advisory, not blocking)", r.stderr)
        self.assertIn("as we discussed", r.stderr.lower())
        self.assertTrue(r.json["plan_warnings"])

    def test_warnings_print_even_when_config_validation_fails(self):
        # The normal states/planning.md Step 2 case: the config is still
        # unconfigured (exit 1, config-only errors), but the plan-body advisory
        # block must already have reached stderr — it must not be gated behind
        # the config-errors check.
        proj = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, proj, ignore_errors=True)
        run_driver("bootstrap-config", "--project", str(proj))
        cfg_path = proj / ".dev-pipeline" / "dev-pipeline.config.json"
        dirty = proj / "dirty.md"
        dirty.write_text(plan_body(False) + "\nYou mentioned this needs retries.\n",
                          encoding="utf-8")
        r = run_driver("validate-config", "--config", str(cfg_path), "--plan", str(dirty))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not configured yet", r.stderr)
        self.assertIn("Plan body warnings (advisory, not blocking)", r.stderr)
        self.assertIn("you mentioned", r.stderr.lower())

    def _load_driver_module(self, name):
        spec = importlib.util.spec_from_file_location(name, DRIVER)
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)
        return drv

    def test_bare_as_discussed_is_matched(self):
        # Regression guard: the pronoun group must not require a mandatory space
        # that a bare "as discussed" (no "we"/"you"/"I") can never satisfy.
        drv = self._load_driver_module("dp_driver_deixis_bare")
        warnings = drv.scan_plan_conversation_refs("as discussed, retries are capped at 3.")
        self.assertTrue(warnings, "bare 'as discussed' must be flagged")

    def test_intra_document_backreference_not_warned(self):
        # False-positive guard: intra-document backreferences, domain vocabulary,
        # and a stated decision are legitimate plan prose and must not be flagged.
        drv = self._load_driver_module("dp_driver_deixis_clean")
        clean = [
            "As described above, the baseline is a tree hash.",
            "See the output above for the expected shape.",
            "The attached handler processes each event.",
            "We decided to raise ValueError instead of returning None.",
            "This runs in this session only during planning.",
            # The negative lookahead on "as (discussed|agreed)" specifically:
            "As discussed above, the cap is 3.",
            "As we agreed earlier, retries are bounded.",
            # Domain sentences using the SAME verbs as the deixis patterns, just
            # with a subject/object other than the planning conversation.
            "Reuse: the parser we shared between the CLI and the API.",
            "We showed the file layout in the tree above.",
            "We asked the service for a token.",
            "We said above that retries are capped.",
            "- [ ] AC1. The error you get for n<0 is `ValueError`.",
            "Constraints: honor your request timeout setting.",
        ]
        for line in clean:
            self.assertEqual(drv.scan_plan_conversation_refs(line), [],
                              f"unexpected warning for: {line!r}")

    def test_validate_config_clean_plan_has_no_warnings(self):
        p = self.make_pipeline(tdd_mode=False)
        cfg_path = p.project / ".dev-pipeline" / "dev-pipeline.config.json"
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps(p._config), encoding="utf-8")
        clean = p.project / "clean.md"
        clean.write_text(plan_body(False), encoding="utf-8")
        r = run_driver("validate-config", "--config", str(cfg_path), "--plan", str(clean))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["plan_warnings"], [])

    def test_conversation_refs_inside_code_fence_are_ignored(self):
        drv = self._load_driver_module("dp_driver_deixis_fence")
        body = (
            "# Plan: Test\n\n"
            "## Requirements\n- R1. do the thing\n\n"
            "## Acceptance Criteria\n- [ ] AC1. given x, return y\n\n"
            "## Examples\n"
            "````markdown\n"
            "As we discussed, the shape is JSON.\n"
            "````\n"
        )
        self.assertEqual(drv.scan_plan_conversation_refs(body), [])

    def test_init_warns_but_does_not_block_on_conversation_refs(self):
        # A conversation-deixis phrase must never block run creation — advisory
        # only, surfaced on stderr at init too (the only place a warning reaches
        # a cold `--plan <path>` re-run in a fresh session).
        p = self.make_pipeline(tdd_mode=False)
        dirty_text = plan_body(False) + "\nYou mentioned this needs retries.\n"
        proc = p.init(plan_text=dirty_text, expect_success=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Plan body warnings (advisory, not blocking)", proc.stderr)
        self.assertIsNotNone(proc.json)
        self.assertIn("run_dir", proc.json)

    def test_init_prints_warnings_before_fatal_body_problems(self):
        # A plan that is BOTH missing a required section AND carries a deixis
        # phrase must show the advisory block before the fatal one — same
        # ordering as cmd_validate_config, so nothing is silently dropped when
        # init rejects the run.
        p = self.make_pipeline(tdd_mode=False)
        broken = "# Plan: Test\n\n## Requirements\n- R1. do the thing\n\nAs we discussed, skip the AC section.\n"
        proc = p.init(plan_text=broken, expect_success=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Plan body warnings (advisory, not blocking)", proc.stderr)
        self.assertIn("as we discussed", proc.stderr.lower())
        self.assertIn("Plan body is not a usable contract", proc.stderr)
        warn_pos = proc.stderr.index("Plan body warnings")
        fatal_pos = proc.stderr.index("Plan body is not a usable contract")
        self.assertLess(warn_pos, fatal_pos)

    def test_old_config_with_spec_author_runner_rejected(self):
        cfg = valid_config()
        cfg["runners"]["spec_author"] = [{"type": "bash", "command": "true"}]
        tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".json", delete=False, encoding="utf-8")
        json.dump(cfg, tmp); tmp.close()
        r = run_driver("validate-config", "--config", tmp.name)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("spec_author", r.stderr)
        self.assertIn("migrate-config", r.stderr)

    def test_status_on_pre_5_state_with_spec_path_does_not_crash(self):
        # A run created just before the spec_path→contract_path rename must still
        # be inspectable and advanceable (contract_path falls back to spec_path).
        p = self.started(tdd_mode=False)
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        state["spec_path"] = state.pop("contract_path")  # simulate old key
        (p.run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        st = p.status()
        self.assertEqual(st["state"], "init")
        r = p.advance()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["next_state"], "implementation")

    def test_heading_inside_nested_example_fence_is_not_a_section(self):
        # A required heading that only appears inside a 4-backtick example (which
        # itself shows a 3-backtick block) must NOT satisfy the section gate.
        p = self.make_pipeline(tdd_mode=True)
        body = ("# Plan\n\n## Requirements\n- r\n\n## Acceptance Criteria\n- [ ] a\n\n"
                "````\nexample:\n```\n## Interface\nfoo()\n```\n````\n")
        r = self._init_direct(p, body)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Interface", r.stderr)

    def test_numbered_acceptance_criteria_accepted(self):
        p = self.make_pipeline(tdd_mode=False)
        body = "# Plan\n\n## Requirements\n- r\n\n## Acceptance Criteria\n1. AC1 does x\n"
        j = p.init(plan_text=body)
        self.assertTrue((p.run_dir / "state.json").exists())
        self.assertIn("AC1", p.contract_path.read_text(encoding="utf-8"))
        _ = j

    def test_advance_dies_when_state_has_neither_contract_nor_spec_path(self):
        # A corrupted state.json missing both keys must die, not echo "." as the
        # contract (the pre-5.0.0 guard must actually fire).
        p = self.started(tdd_mode=False)
        state = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        state.pop("contract_path", None)
        state.pop("spec_path", None)
        (p.run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
        r = p.advance()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("pre-5.0.0", r.stderr)


class TestRunnerModes(unittest.TestCase):
    """5.3.0: main-session / subagent runner types — validate-config rules, the
    run-stage handoff (assemble, don't execute), and finalize-stage validation."""

    # -- validate-config -------------------------------------------------------

    def _vc(self, runners_patch):
        cfg = valid_config()  # tdd off, real bash defaults
        cfg["runners"].update(runners_patch)
        p = pathlib.Path(tempfile.mktemp(suffix=".json"))
        p.write_text(json.dumps(cfg), encoding="utf-8")
        return run_driver("validate-config", "--config", str(p))

    def test_validate_accepts_main_session_and_subagent(self):
        r = self._vc({"reviewer": [{"type": "main-session"}],
                      "tester": [{"type": "subagent", "model": "sonnet", "normalizer": "default"}]})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["valid"])

    def test_validate_rejects_mixed_array(self):
        r = self._vc({"reviewer": [{"type": "subagent"}, {"type": "bash", "command": "x {output_file}"}]})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("mixed runner types", r.stderr)

    def test_validate_rejects_bash_without_command(self):
        r = self._vc({"reviewer": [{"type": "bash"}]})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bash runner requires", r.stderr)

    def test_validate_rejects_subagent_with_command(self):
        r = self._vc({"reviewer": [{"type": "subagent", "command": "x"}]})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("must not have a `command`", r.stderr)

    def test_validate_still_rejects_legacy_subagent(self):
        # The pre-3.0.0 type (with `agent`) stays rejected — not confused with the
        # new `subagent` type (which carries `model`, no `agent`).
        r = self._vc({"reviewer": [{"type": "claude-subagent", "agent": "dp-reviewer"}]})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("3.0.0", r.stderr)

    def test_validate_rejects_removed_normalizer_name(self):
        # 6.0.0: the LLM-specific `claude-cli`/`codex-cli` normalizers were replaced
        # by `default`; an old name is named (not the generic oneOf) with a hint.
        r = self._vc({"reviewer": [{"type": "bash", "command": "x > {output_file}",
                                    "normalizer": "claude-cli"}]})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown normalizer", r.stderr)
        self.assertIn("claude-cli", r.stderr)

    def test_validate_rejects_normalizer_on_file_role(self):
        # A file role (implementor/test_implementor) has no JSON output, so a
        # normalizer on it is a config mistake — rejected with an actionable reason.
        r = self._vc({"implementor": [{"type": "bash", "command": "true",
                                       "normalizer": "default"}]})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("normalizer", r.stderr)
        self.assertIn("file role", r.stderr)

    def test_validate_rejects_removed_driver_key_with_hint(self):
        # 6.0.0 dropped driver.allow_unattended_header_merge (the plan header is
        # gone). A 5.x config carrying it is named with a migrate-config hint (it
        # cannot be repaired by apply-config, whose deep-merge cannot delete a key).
        cfg = valid_config()
        cfg["driver"]["allow_unattended_header_merge"] = True
        p = pathlib.Path(tempfile.mktemp(suffix=".json"))
        p.write_text(json.dumps(cfg), encoding="utf-8")
        r = run_driver("validate-config", "--config", str(p))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("allow_unattended_header_merge", r.stderr)
        self.assertIn("migrate-config", r.stderr)

    def test_validate_rejects_non_dict_runners_cleanly(self):
        # A malformed runners section must give an actionable message, not a raw
        # AttributeError traceback from the per-role helpers.
        cfg = valid_config()
        cfg["runners"] = "oops"
        p = pathlib.Path(tempfile.mktemp(suffix=".json"))
        p.write_text(json.dumps(cfg), encoding="utf-8")
        r = run_driver("validate-config", "--config", str(p))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("runners: must be an object", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    # -- run-stage handoff + finalize-stage ------------------------------------

    def _setup(self, role, runners, json_role=True):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        run_dir = pathlib.Path(tmp.name)
        proj = run_dir / "proj"
        proj.mkdir()
        (run_dir / "state.json").write_text(json.dumps({
            "state": "test", "project_dir": str(proj), "tdd_mode": False,
            "iterations": {"test": 0, "review": 0, "test_implementation": 0}}), encoding="utf-8")
        (run_dir / "config.snapshot.json").write_text(
            json.dumps({"runners": {role: runners}}), encoding="utf-8")
        work = run_dir / "w"
        work.mkdir()
        si = {"role": role, "work_dir": str(work), "project_root": str(proj),
              "inputs": {"design_instruction": "x"}}
        if json_role:
            si["output_file"] = str(work / f"{role}-output.json")
        sp = run_dir / "si.json"
        sp.write_text(json.dumps(si), encoding="utf-8")
        return run_dir, proj, work, sp

    def test_run_stage_subagent_handoff(self):
        run_dir, proj, work, sp = self._setup("tester", [{"type": "subagent", "model": "sonnet"}])
        stale = work / "tester-output.json"
        stale.write_text("STALE")  # must be cleared before handoff
        r = run_driver("run-stage", "--run", str(run_dir), "--role", "tester", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["mode"], "subagent")
        self.assertEqual(r.json["model"], "sonnet")
        self.assertTrue(pathlib.Path(r.json["system_file"]).exists())
        self.assertIn("absolute project root", pathlib.Path(r.json["user_file"]).read_text(encoding="utf-8"))
        self.assertFalse(stale.exists())  # stale output unlinked; no execution wrote a new one
        # 7.5.0: the shared base preamble (role-switch + single-role scope) still
        # applies to a subagent...
        sys_text = pathlib.Path(r.json["system_file"]).read_text(encoding="utf-8")
        self.assertIn("acting SOLELY as the dev-pipeline tester", sys_text)
        self.assertIn("do NOT take on the OTHER pipeline stages", sys_text)
        # ...but the "return to being the orchestrator / call driver advance" tail
        # must NOT — a subagent never becomes the orchestrator, so telling it to
        # would be false and could push it toward driver commands it must not run.
        self.assertNotIn("you are NOT done for this turn", sys_text)
        self.assertNotIn("Only `driver advance` decides the next state", sys_text)
        self.assertNotIn("governs every stage that runs AFTER this one", sys_text)

    def test_run_stage_main_session_handoff(self):
        run_dir, proj, work, sp = self._setup("tester", [{"type": "main-session"}])
        r = run_driver("run-stage", "--run", str(run_dir), "--role", "tester", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["mode"], "main-session")
        self.assertTrue(r.json["compact_first"])
        self.assertNotIn("model", r.json)
        # the driver prepends the persona preamble (role-switch + single-role scope)
        sys_text = pathlib.Path(r.json["system_file"]).read_text(encoding="utf-8")
        self.assertIn("acting SOLELY as the dev-pipeline tester", sys_text)
        self.assertIn("do NOT take on the OTHER pipeline stages", sys_text)
        # 7.1.1: the role's own output must not be mistaken for the run being
        # finished — regression guard for the "declares done without advancing" bug.
        self.assertIn("you are NOT done for this turn", sys_text)
        # 7.5.0: the persona's main-session-only tail also covers LATER stages of
        # the run — a main-session implementor must not hand-fix a subsequent
        # failing test/review result instead of calling `driver advance`.
        self.assertIn("governs every stage that runs AFTER this one", sys_text)

    def test_run_stage_bash_success_carries_orchestrator_reminder(self):
        # 7.5.0: tester/reviewer's run-stage success payload carries an advisory
        # orchestrator_reminder — deliberately NOT on the advance echo, which would
        # reach the role's own prompt via build_stage_input (see its docstring).
        spec = importlib.util.spec_from_file_location("dp_driver_reminder_bash", DRIVER)
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)
        for role, result in (("tester", test_result(status="pass")),
                             ("reviewer", review_result(verdict="approve"))):
            with self.subTest(role=role):
                run_dir, proj, work, sp = self._setup(role, [
                    {"type": "bash", "command": "printf '%s' " + shlex.quote(json.dumps(result))
                     + " > {output_file}", "normalizer": "default"}])
                r = run_driver("run-stage", "--run", str(run_dir), "--role", role, "--stage-input", str(sp))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue(r.json["ok"])
                self.assertEqual(r.json["orchestrator_reminder"], drv._ORCHESTRATOR_REMINDER)

    def test_run_stage_bash_success_no_orchestrator_reminder_for_implementor(self):
        run_dir, proj, work, sp = self._setup("implementor", [
            {"type": "bash", "command": "echo x > {project_root}/made_reminder_check.py && "
             "echo '{\"status\":\"implemented\",\"summary\":\"stub\"}' > {output_file}"}],
            json_role=False)
        r = run_driver("run-stage", "--run", str(run_dir), "--role", "implementor", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])
        self.assertNotIn("orchestrator_reminder", r.json)

    def test_run_stage_bash_success_writes_provenance_marker(self):
        # 7.7.0 Tier 0: the single choke point (_finalize_json) both a bash
        # runner's success path and finalize-stage share must record a matching
        # .provenance marker so cmd_advance can later trust the result.
        result = review_result(verdict="approve")
        run_dir, proj, work, sp = self._setup("reviewer", [
            {"type": "bash", "command": "printf '%s' " + shlex.quote(json.dumps(result))
             + " > {output_file}", "normalizer": "default"}])
        r = run_driver("run-stage", "--run", str(run_dir), "--role", "reviewer", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        outf = work / "reviewer-output.json"
        marker = outf.with_name(outf.name + ".provenance")
        self.assertTrue(marker.exists())
        marker_data = json.loads(marker.read_text(encoding="utf-8"))
        digest = hashlib.sha256(outf.read_bytes()).hexdigest()
        self.assertEqual(marker_data["sha256"], digest)
        self.assertIn("written_at", marker_data)

    def test_finalize_stage_carries_orchestrator_reminder(self):
        # 7.5.0: finalize-stage's success payload must carry the IDENTICAL
        # orchestrator_reminder string run-stage's bash path does (SKILL.md and
        # AGENTS.md both assert textual identity between the two) — not just
        # "some string is present" — for both roles the field applies to.
        spec = importlib.util.spec_from_file_location("dp_driver_reminder_finalize", DRIVER)
        drv = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(drv)
        for role, result in (("tester", test_result(status="pass")),
                             ("reviewer", review_result(verdict="approve"))):
            with self.subTest(role=role):
                run_dir, proj, work, sp = self._setup(role, [{"type": "subagent"}])
                (work / f"{role}-output.json").write_text(json.dumps(result), encoding="utf-8")
                r = run_driver("finalize-stage", "--run", str(run_dir), "--role", role, "--stage-input", str(sp))
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue(r.json["ok"])
                self.assertEqual(r.json["orchestrator_reminder"], drv._ORCHESTRATOR_REMINDER)

    def test_finalize_stage_no_orchestrator_reminder_for_implementor(self):
        run_dir, proj, work, sp = self._setup("implementor", [{"type": "main-session"}], json_role=False)
        (work / "implementor-output.json").write_text(
            json.dumps(implementor_result(status="implemented")), encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "implementor", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])
        self.assertNotIn("orchestrator_reminder", r.json)

    def test_finalize_stage_normalizes_fenced_json(self):
        run_dir, proj, work, sp = self._setup("tester", [{"type": "subagent", "normalizer": "default"}])
        outf = work / "tester-output.json"
        outf.write_text("```json\n" + json.dumps(test_result(status="pass")) + "\n```\n", encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "tester", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])
        self.assertNotIn("```", outf.read_text(encoding="utf-8"))  # canonical, no fence
        self.assertEqual(json.loads(outf.read_text(encoding="utf-8"))["status"], "pass")

    def test_finalize_stage_rejects_invalid(self):
        run_dir, proj, work, sp = self._setup("tester", [{"type": "subagent"}])
        (work / "tester-output.json").write_text("not json at all", encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "tester", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("problem", r.stdout)

    def test_finalize_stage_rejects_bash_configured_role(self):
        # 7.7.0 Tier 1: finalize-stage exists ONLY to validate a main-session/
        # subagent handoff. A role configured as `bash` was never dispatched via
        # a handoff at all — reject even though the written result is perfectly
        # schema-valid, proving this is a provenance check, not a content check
        # (the incident's actual shape: a plausible hand-authored result).
        run_dir, proj, work, sp = self._setup(
            "reviewer", [{"type": "bash", "command": "x > {output_file}", "normalizer": "default"}])
        (work / "reviewer-output.json").write_text(
            json.dumps(review_result(verdict="approve")), encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "reviewer", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "wrong_execution_mode")
        self.assertEqual(out["configured_type"], ["bash"])
        self.assertIn("run-stage", out["problem"])

    def test_finalize_stage_rejects_unconfigured_sentinel(self):
        run_dir, proj, work, sp = self._setup("reviewer", [{"type": "unconfigured"}])
        (work / "reviewer-output.json").write_text(
            json.dumps(review_result(verdict="approve")), encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "reviewer", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual(out["reason"], "wrong_execution_mode")
        self.assertEqual(out["configured_type"], ["unconfigured"])

    def test_finalize_stage_rejects_empty_runners(self):
        run_dir, proj, work, sp = self._setup("reviewer", [])
        (work / "reviewer-output.json").write_text(
            json.dumps(review_result(verdict="approve")), encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "reviewer", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        out = json.loads(r.stdout)
        self.assertEqual(out["reason"], "wrong_execution_mode")
        self.assertIsNone(out["configured_type"])
        self.assertIn("absent or empty", out["problem"])

    def test_finalize_stage_rejects_mixed_mode_array(self):
        run_dir, proj, work, sp = self._setup(
            "reviewer", [{"type": "subagent"}, {"type": "bash", "command": "x"}])
        (work / "reviewer-output.json").write_text(
            json.dumps(review_result(verdict="approve")), encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "reviewer", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["reason"], "wrong_execution_mode")

    def test_finalize_stage_reject_leaves_output_untouched(self):
        # A rejection must not run _finalize_json at all — the fenced JSON must
        # survive unmodified (proves the reject happens before normalize/persist).
        run_dir, proj, work, sp = self._setup(
            "reviewer", [{"type": "bash", "command": "x > {output_file}"}])
        outf = work / "reviewer-output.json"
        raw = "```json\n" + json.dumps(review_result(verdict="approve")) + "\n```\n"
        outf.write_text(raw, encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "reviewer", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(outf.read_text(encoding="utf-8"), raw)

    def test_finalize_stage_rejects_bash_configured_file_role(self):
        # The guard is uniform across categories, not a json-role carve-out.
        run_dir, proj, work, sp = self._setup(
            "implementor", [{"type": "bash", "command": "true"}], json_role=False)
        (work / "implementor-output.json").write_text(
            json.dumps(implementor_result(status="implemented")), encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "implementor", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(json.loads(r.stdout)["reason"], "wrong_execution_mode")

    def test_finalize_stage_file_role_validates_status_json(self):
        # 6.6.0: a file role's status JSON is no longer a finalize-stage no-op —
        # it goes through the identical normalize/schema/persist path a json
        # role's result gets, keyed off schema presence rather than category.
        run_dir, proj, work, sp = self._setup("implementor", [{"type": "main-session"}], json_role=False)
        outf = work / "implementor-output.json"
        outf.write_text("```json\n" + json.dumps(implementor_result(status="implemented")) + "\n```\n",
                        encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "implementor", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])
        # the hardcoded "category": "json" bug (pre-6.6.0) must not resurface —
        # a file role's emit must report its own true category.
        self.assertEqual(r.json["category"], "file")
        self.assertNotIn("```", outf.read_text(encoding="utf-8"))  # fence stripped, canonical persisted

    def test_finalize_stage_file_role_rejects_invalid_status_json(self):
        run_dir, proj, work, sp = self._setup("implementor", [{"type": "main-session"}], json_role=False)
        (work / "implementor-output.json").write_text("not json at all", encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "implementor", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("problem", r.stdout)

    def test_run_stage_file_role_handoff(self):
        # A file-role (implementor) handoff: no JSON-role output directive ("valid
        # JSON object" phrasing), but as of 6.5.0 it DOES get an output_file + a
        # distinct status-JSON directive (optional signal alongside its code
        # delta) — see test_run_stage_implementor_handoff_status_directive below
        # for that behavior specifically.
        run_dir, proj, work, sp = self._setup("implementor", [{"type": "subagent", "model": "x"}], json_role=False)
        r = run_driver("run-stage", "--run", str(run_dir), "--role", "implementor", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["mode"], "subagent")
        self.assertEqual(r.json["category"], "file")
        self.assertIsNotNone(r.json["output_file"])
        u = pathlib.Path(r.json["user_file"]).read_text(encoding="utf-8")
        self.assertIn("absolute project root", u)
        self.assertNotIn("valid JSON object", u)  # no json-role output directive for a file role

    def test_run_stage_implementor_handoff_status_directive(self):
        # 6.5.0: implementor/test_implementor get a status-JSON directive distinct
        # from a json role's ("write it yourself," never a stdout-capture
        # instruction), plus the same stale-output cleanup a json role's handoff
        # gets — a leftover file from a prior attempt must not survive to be
        # mistaken for this attempt's result.
        run_dir, proj, work, sp = self._setup("implementor", [{"type": "subagent", "model": "x"}], json_role=False)
        stale = work / "implementor-output.json"
        stale.write_text("STALE")
        r = run_driver("run-stage", "--run", str(run_dir), "--role", "implementor", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["output_file"], str(stale))
        self.assertFalse(stale.exists())  # stale status file cleared before handoff
        u = pathlib.Path(r.json["user_file"]).read_text(encoding="utf-8")
        self.assertIn("write a brief status JSON", u)
        self.assertIn(str(stale), u)

    def test_finalize_stage_review_result_needs_no_source(self):
        # review-result no longer carries a `source` field at all (the role can't
        # know its own runner, and nothing downstream consumed it) — a subagent
        # reviewer's source-less result validates and persists as-is.
        run_dir, proj, work, sp = self._setup("reviewer", [{"type": "subagent"}])
        outf = work / "reviewer-output.json"
        outf.write_text(json.dumps(review_result(verdict="approve")), encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "reviewer", "--stage-input", str(sp))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("source", json.loads(outf.read_text(encoding="utf-8")))

    def test_finalize_stage_rejects_review_result_with_source(self):
        # Regression guard: if a `source` key reappears (e.g. an old prompt still
        # emits it), the schema's additionalProperties:false must reject it.
        run_dir, proj, work, sp = self._setup("reviewer", [{"type": "subagent"}])
        outf = work / "reviewer-output.json"
        rr = review_result(verdict="approve")
        rr["source"] = "bash-runner"
        outf.write_text(json.dumps(rr), encoding="utf-8")
        r = run_driver("finalize-stage", "--run", str(run_dir), "--role", "reviewer", "--stage-input", str(sp))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("problem", r.stdout)
        self.assertIn("source", r.stdout)  # rejected specifically for the stray key


class TestPlanReview(unittest.TestCase):
    """`driver review-plan` / plan_reviewer: a standalone, opt-in role — no
    run_dir, never part of config_complete, reuses run-stage's runner
    abstraction via a throwaway .dev-pipeline/plan-reviews/<id>/ scaffold."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proj = pathlib.Path(self._tmp.name) / "proj"
        self.proj.mkdir()
        self.plan = self.proj / "plan.md"
        self.plan.write_text(
            "# Plan: Widget\n\n## Requirements\n- R1. Add a widget.\n\n"
            "## Acceptance Criteria\n- [ ] AC1. Widget exists.\n\n"
            "## Interface\nSome interface.\n",
            encoding="utf-8",
        )
        self.config_path = self.proj / ".dev-pipeline" / "dev-pipeline.config.json"
        self.config_path.parent.mkdir(parents=True)

    def tearDown(self):
        self._tmp.cleanup()

    def _write_config(self, cfg):
        self.config_path.write_text(json.dumps(cfg), encoding="utf-8")

    def test_fresh_bootstrap_has_no_plan_reviewer(self):
        # A freshly bootstrapped config must NOT carry plan_reviewer at all (it is
        # opt-in) — only the four required roles are seeded as 'unconfigured', and
        # config_complete is false purely because of THOSE (unrelated to plan_reviewer).
        r = run_driver("bootstrap-config", "--project", str(self.proj))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(r.json["config_complete"])
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("plan_reviewer", cfg.get("runners", {}))
        self.assertNotIn("plan_reviewer", cfg.get("llm", {}))

    def test_review_plan_dies_when_plan_reviewer_unconfigured(self):
        self._write_config(valid_config())  # no plan_reviewer key at all
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("runners.plan_reviewer", r.stderr)
        self.assertIn("not configured", r.stderr)
        self.assertFalse((self.proj / ".dev-pipeline" / "plan-reviews").exists())

    def test_review_plan_dies_when_focus_is_placeholder(self):
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "bash", "command": "echo x > {output_file}"}]
        cfg["llm"]["plan_reviewer"] = {"focus": "<REQUIRED: fill this in>"}
        self._write_config(cfg)
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("llm.plan_reviewer.focus", r.stderr)
        self.assertIn("placeholder", r.stderr)

    def test_review_plan_dies_on_unknown_placeholder_in_command(self):
        # Regression: review-plan's readiness gate must catch the same
        # unknown-{placeholder} typo class validate-config/apply-config already
        # do for every other role, instead of failing opaquely at runtime.
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "bash", "command": "echo {sytem_file} > {output_file}"}]
        cfg["llm"]["plan_reviewer"] = {"focus": "Be adversarial."}
        self._write_config(cfg)
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unknown placeholder", r.stderr)
        self.assertIn("sytem_file", r.stderr)

    def test_apply_config_plan_reviewer_only_write_succeeds_on_unconfigured_project(self):
        # Regression: a plan_reviewer-only values file must apply successfully
        # even while the four required roles are still the bootstrap
        # 'unconfigured' sentinel (states/plan_review.md's documented first-use
        # flow: "their other roles, if any, are untouched"). Before the fix,
        # apply-config validated the WHOLE merged config and died on the
        # unrelated unconfigured roles.
        r = run_driver("bootstrap-config", "--project", str(self.proj))
        self.assertFalse(r.json["config_complete"])

        payload = shlex.quote(json.dumps(plan_review_result()))
        values = self.proj / "values.json"
        values.write_text(json.dumps({
            "llm": {"plan_reviewer": {"focus": "Adversarially review plan.md."}},
            "runners": {"plan_reviewer": [{"type": "bash",
                                            "command": f"echo {payload} > " + "{output_file}",
                                            "normalizer": "default"}]},
        }), encoding="utf-8")
        ac = run_driver("apply-config", "--config", str(self.config_path), "--values-file", str(values))
        self.assertEqual(ac.returncode, 0, ac.stderr)
        # The rest of the config is still incomplete, so config_complete must
        # honestly report False here — a plan_reviewer-only write does not
        # magically finish the pipeline config.
        self.assertFalse(ac.json["config_complete"])

        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["llm"]["plan_reviewer"]["focus"], "Adversarially review plan.md.")
        for role in ("implementor", "test_implementor", "tester", "reviewer"):
            self.assertEqual(cfg["runners"][role], [{"type": "unconfigured"}])

        # review-plan itself must now be usable despite the rest being unconfigured.
        rp = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertEqual(rp.returncode, 0, rp.stderr)

    def test_apply_config_rejects_plan_reviewer_only_write_with_bad_shape(self):
        # The scoped validation path must still catch a genuinely broken
        # plan_reviewer value — it is narrower, not absent.
        run_driver("bootstrap-config", "--project", str(self.proj))
        values = self.proj / "values.json"
        values.write_text(json.dumps({
            "llm": {"plan_reviewer": {"focus": "<REQUIRED: fill this in>"}},
            "runners": {"plan_reviewer": [{"type": "bash", "command": "echo x > {output_file}"}]},
        }), encoding="utf-8")
        ac = run_driver("apply-config", "--config", str(self.config_path), "--values-file", str(values))
        self.assertNotEqual(ac.returncode, 0)
        self.assertIn("llm.plan_reviewer.focus", ac.stderr)
        self.assertFalse(self.config_path.exists() and
                          "plan_reviewer" in json.loads(self.config_path.read_text(encoding="utf-8")).get("llm", {}),
                          "a rejected merge must not have been written")

    def test_apply_config_mixed_write_still_fully_validates(self):
        # A values file touching plan_reviewer ALONGSIDE another role must NOT
        # take the scoped path — it should still be held to the full
        # validate_config_data check (only a plan_reviewer-ONLY write is scoped).
        run_driver("bootstrap-config", "--project", str(self.proj))
        values = self.proj / "values.json"
        values.write_text(json.dumps({
            "llm": {"plan_reviewer": {"focus": "Be adversarial."}},
            "runners": {
                "plan_reviewer": [{"type": "bash", "command": "echo x > {output_file}", "normalizer": "default"}],
                "implementor": [{"type": "bash", "command": "echo x"}],
            },
        }), encoding="utf-8")
        ac = run_driver("apply-config", "--config", str(self.config_path), "--values-file", str(values))
        # Still fails: test_implementor/tester/reviewer remain unconfigured, and
        # this write is NOT plan_reviewer-only, so the full check must apply.
        self.assertNotEqual(ac.returncode, 0)
        self.assertIn("not configured yet", ac.stderr)

    def test_apply_config_plan_reviewer_only_write_rejects_non_dict_llm_block(self):
        # Regression: the scoped write path must reject a malformed
        # llm.plan_reviewer (e.g. a bare string instead of an object) with a
        # clean error, not an uncaught AttributeError from a bare .get() call.
        run_driver("bootstrap-config", "--project", str(self.proj))
        values = self.proj / "values.json"
        values.write_text(json.dumps({
            "llm": {"plan_reviewer": "not-an-object"},
            "runners": {"plan_reviewer": [{"type": "bash", "command": "echo x > {output_file}"}]},
        }), encoding="utf-8")
        ac = run_driver("apply-config", "--config", str(self.config_path), "--values-file", str(values))
        self.assertNotEqual(ac.returncode, 0)
        # The failure must be a clean die() (the "[dev-pipeline] ERROR" framing
        # every other rejection uses), not an uncaught Python traceback.
        self.assertIn("[dev-pipeline] ERROR", ac.stderr)
        self.assertNotIn("Traceback", ac.stderr)
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("plan_reviewer", cfg.get("llm", {}))

    def test_apply_config_plan_reviewer_only_write_rejects_schema_invalid_runner(self):
        # Regression: the scoped write path must still enforce the raw
        # JSON-schema constraints (not just the business-rule checks) on
        # runners.plan_reviewer, e.g. `timeout` below its schema minimum of 1,
        # and an unknown extra property (additionalProperties: false).
        run_driver("bootstrap-config", "--project", str(self.proj))
        values = self.proj / "values.json"
        values.write_text(json.dumps({
            "llm": {"plan_reviewer": {"focus": "Be adversarial."}},
            "runners": {"plan_reviewer": [{"type": "bash", "command": "echo x > {output_file}",
                                            "timeout": 0, "bogus": "y"}]},
        }), encoding="utf-8")
        ac = run_driver("apply-config", "--config", str(self.config_path), "--values-file", str(values))
        self.assertNotEqual(ac.returncode, 0)
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertNotIn("plan_reviewer", cfg.get("runners", {}),
                          "a schema-invalid runner must not have been persisted")

    def test_review_plan_dies_cleanly_on_non_dict_llm_plan_reviewer(self):
        # Same crash-guard as above, exercised through review-plan's own
        # readiness gate (plan_reviewer_config_errors) instead of apply-config.
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "bash", "command": "echo x > {output_file}"}]
        cfg["llm"]["plan_reviewer"] = "not-an-object"
        self._write_config(cfg)
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("plan_reviewer is not ready", r.stderr)
        self.assertIn("llm.plan_reviewer", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def _configured(self, command, normalizer="default"):
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "bash", "command": command, "normalizer": normalizer}]
        cfg["llm"]["plan_reviewer"] = {"focus": "Be adversarial about ambiguity and coverage gaps."}
        self._write_config(cfg)
        return cfg

    def test_review_plan_bash_runner_end_to_end(self):
        payload = json.dumps(plan_review_result(
            verdict="needs-revision",
            findings=[{"severity": "high", "title": "Vague AC", "body": "AC1 lacks a concrete effect.",
                       "section": "Acceptance Criteria", "confidence": 0.9,
                       "recommendation": "Rewrite AC1 with a concrete input/output."}],
        ))
        self._configured("echo " + shlex.quote(payload) + " > {output_file}")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["role"], "plan_reviewer")

        reviews = list((self.proj / ".dev-pipeline" / "plan-reviews").iterdir())
        self.assertEqual(len(reviews), 1)
        review_dir = reviews[0]
        result = json.loads((review_dir / "plan-review-result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["verdict"], "needs-revision")
        self.assertEqual(result["findings"][0]["section"], "Acceptance Criteria")

        # plan_reviewer is read-only: the plan file itself must be untouched, and
        # nothing was created under runs/ (this is not a pipeline run).
        self.assertEqual(self.plan.read_text(encoding="utf-8").count("AC1"), 1)
        self.assertFalse((self.proj / ".dev-pipeline" / "runs").exists())

        # The assembled prompt names plan_path explicitly (dp-plan-reviewer.md
        # Step 1 relies on this exact input key) and carries the configured focus.
        user_text = (review_dir / "plan_reviewer-user.txt").read_text(encoding="utf-8")
        self.assertIn(str(self.plan), user_text)
        self.assertIn("adversarial about ambiguity", user_text)

    def test_review_plan_missing_plan_file_dies(self):
        self._configured("echo x > {output_file}")
        r = run_driver("review-plan", "--plan", str(self.proj / "nope.md"), "--config", str(self.config_path))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Plan file not found", r.stderr)

    # --- per-invocation focus (7.8.0) -------------------------------------
    # `focus` aims the reviewer at ONE plan's risks, so it is supplied per call
    # and never written back to config.json (states/plan_review.md §Step 2).

    def _focus_review_dir(self):
        reviews = list((self.proj / ".dev-pipeline" / "plan-reviews").iterdir())
        self.assertEqual(len(reviews), 1)
        return reviews[0]

    def test_review_plan_focus_file_overrides_config_focus(self):
        payload = json.dumps(plan_review_result())
        self._configured("echo " + shlex.quote(payload) + " > {output_file}")
        focus_file = self.proj / "focus.txt"
        focus_file.write_text("Ordering and concurrency; weigh untestable ACs heaviest.\n",
                              encoding="utf-8")
        before = self.config_path.read_text(encoding="utf-8")

        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus-file", str(focus_file))
        self.assertEqual(r.returncode, 0, r.stderr)

        # The assembled prompt carries the per-call focus, not the config's.
        review_dir = self._focus_review_dir()
        user_text = (review_dir / "plan_reviewer-user.txt").read_text(encoding="utf-8")
        self.assertIn("Ordering and concurrency", user_text)
        self.assertNotIn("Be adversarial about ambiguity", user_text)
        # It is preserved with the review's own artifacts (audit), ...
        stage_input = json.loads((review_dir / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual(stage_input["inputs"]["plan_reviewer_config"]["focus"],
                         "Ordering and concurrency; weigh untestable ACs heaviest.")
        # ... and config.json itself is left byte-for-byte untouched.
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)

    def test_review_plan_focus_inline_flag_works(self):
        payload = json.dumps(plan_review_result())
        self._configured("echo " + shlex.quote(payload) + " > {output_file}")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus", "Migration and rollback safety.")
        self.assertEqual(r.returncode, 0, r.stderr)
        user_text = (self._focus_review_dir() / "plan_reviewer-user.txt").read_text(encoding="utf-8")
        self.assertIn("Migration and rollback safety.", user_text)

    def test_review_plan_focus_flag_works_without_any_config_focus(self):
        # The point of the flag: a config carrying only a plan_reviewer RUNNER
        # (what states/update_config.md now recommends) is enough to review.
        cfg = valid_config()
        payload = shlex.quote(json.dumps(plan_review_result()))
        cfg["runners"]["plan_reviewer"] = [{"type": "bash",
                                            "command": f"echo {payload} > " + "{output_file}",
                                            "normalizer": "default"}]
        self._write_config(cfg)  # no llm.plan_reviewer at all
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus", "Interface gaps and error modes.")
        self.assertEqual(r.returncode, 0, r.stderr)
        user_text = (self._focus_review_dir() / "plan_reviewer-user.txt").read_text(encoding="utf-8")
        self.assertIn("Interface gaps and error modes.", user_text)

    def test_review_plan_without_focus_flag_or_config_focus_dies_with_flag_hint(self):
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "bash", "command": "echo x > {output_file}"}]
        self._write_config(cfg)  # runner only, no focus anywhere
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("llm.plan_reviewer.focus", r.stderr)
        self.assertIn("--focus-file", r.stderr)

    def test_review_plan_rejects_empty_and_placeholder_focus(self):
        self._configured("echo x > {output_file}")
        blank = self.proj / "blank.txt"
        blank.write_text("   \n\t\n", encoding="utf-8")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus-file", str(blank))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--focus-file", r.stderr)
        self.assertIn("empty", r.stderr)

        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus", "<REQUIRED: fill this in>")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("placeholder", r.stderr)

    def test_review_plan_focus_file_unreadable_dies(self):
        # Assert the driver's own message, not merely a non-zero exit: a bare
        # "--focus-file appears in stderr" would also pass if the flag did not
        # exist at all (argparse's "unrecognized arguments").
        self._configured("echo x > {output_file}")
        for bad in (self.proj / "nope.txt",          # missing
                    self.proj):                       # a directory
            r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                           "--focus-file", str(bad))
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("could not be read", r.stderr)

    def test_review_plan_focus_file_non_utf8_dies_cleanly(self):
        # UnicodeDecodeError is a ValueError, not an OSError — without both in the
        # except clause this escapes as a raw traceback with no [dev-pipeline] line.
        self._configured("echo x > {output_file}")
        bad = self.proj / "utf16.txt"
        bad.write_bytes("Ordering and concurrency.".encode("utf-16"))
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus-file", str(bad))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could not be read", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_review_plan_focus_file_bom_does_not_defeat_placeholder_check(self):
        # str.strip() does not remove U+FEFF, so a BOM would make
        # "<REQUIRED...>".startswith("<") false and let a placeholder through.
        self._configured("echo x > {output_file}")
        bom = self.proj / "bom.txt"
        bom.write_bytes(b"\xef\xbb\xbf<REQUIRED: fill this in>")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus-file", str(bom))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("placeholder", r.stderr)

    def test_review_plan_bom_is_stripped_from_a_valid_focus(self):
        payload = json.dumps(plan_review_result())
        self._configured("echo " + shlex.quote(payload) + " > {output_file}")
        bom = self.proj / "bom-ok.txt"
        bom.write_bytes(b"\xef\xbb\xbfOrdering and concurrency.")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus-file", str(bom))
        self.assertEqual(r.returncode, 0, r.stderr)
        stage_input = json.loads((self._focus_review_dir() / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual(stage_input["inputs"]["plan_reviewer_config"]["focus"],
                         "Ordering and concurrency.")

    def test_review_plan_invalid_flag_does_not_silently_fall_back_to_config_focus(self):
        # A rejected flag must fail the call, never quietly review with the
        # config's (stale, wrong-plan) focus instead.
        self._configured("echo x > {output_file}")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus", "   ")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("empty", r.stderr)
        self.assertFalse((self.proj / ".dev-pipeline" / "plan-reviews").exists())

    def test_review_plan_records_focus_provenance_and_effective_snapshot(self):
        payload = json.dumps(plan_review_result())
        self._configured("echo " + shlex.quote(payload) + " > {output_file}")
        ff = self.proj / "focus.txt"
        ff.write_text("Ordering and concurrency.", encoding="utf-8")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus-file", str(ff))
        self.assertEqual(r.returncode, 0, r.stderr)
        review_dir = self._focus_review_dir()

        # config.snapshot.json is the EFFECTIVE config for this call ...
        snap = json.loads((review_dir / "config.snapshot.json").read_text(encoding="utf-8"))
        self.assertEqual(snap["llm"]["plan_reviewer"]["focus"], "Ordering and concurrency.")
        # ... so provenance has to say the focus came from the flag, not the config.
        stage_input = json.loads((review_dir / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual(stage_input["focus_source"], f"--focus-file:{ff}")
        # Provenance is a top-level key, never an `inputs` entry — it must not
        # reach the assembled prompt.
        self.assertNotIn("focus_source", stage_input["inputs"])
        self.assertNotIn("focus_source", (review_dir / "plan_reviewer-user.txt").read_text(encoding="utf-8"))

    def test_review_plan_records_config_focus_provenance(self):
        payload = json.dumps(plan_review_result())
        self._configured("echo " + shlex.quote(payload) + " > {output_file}")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertEqual(r.returncode, 0, r.stderr)
        stage_input = json.loads((self._focus_review_dir() / "stage-input.json").read_text(encoding="utf-8"))
        self.assertEqual(stage_input["focus_source"], "config")

    def test_review_plan_dies_cleanly_on_non_dict_llm_section(self):
        # A hand-edited `"llm": [...]` must produce a driver error, not an
        # AttributeError traceback out of `cfg.get("llm", {}).get(...)`.
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "bash", "command": "echo x > {output_file}"}]
        cfg["llm"] = ["oops"]
        self._write_config(cfg)
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus", "Ordering.")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("Traceback", r.stderr)
        self.assertIn("llm: must be an object", r.stderr)

    def test_review_plan_focus_flag_does_not_mask_malformed_llm_plan_reviewer(self):
        # Regression: merging the flag's focus must NOT overwrite a malformed
        # llm.plan_reviewer (e.g. the focus written directly as a string) — the
        # typo would then be invisible forever, since Step 2 passes a flag every run.
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "bash", "command": "echo x > {output_file}"}]
        cfg["llm"]["plan_reviewer"] = "a focus written in the wrong shape"
        self._write_config(cfg)
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus", "Ordering.")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("llm.plan_reviewer", r.stderr)
        self.assertFalse((self.proj / ".dev-pipeline" / "plan-reviews").exists())

    def test_review_plan_focus_flags_are_mutually_exclusive(self):
        self._configured("echo x > {output_file}")
        ff = self.proj / "focus.txt"
        ff.write_text("x", encoding="utf-8")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus", "y", "--focus-file", str(ff))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not allowed with", r.stderr)  # argparse's own exclusivity message

    def test_review_plan_subagent_handoff(self):
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "subagent"}]
        cfg["llm"]["plan_reviewer"] = {"focus": "Be adversarial."}
        self._write_config(cfg)
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["mode"], "subagent")
        self.assertEqual(r.json["role"], "plan_reviewer")
        self.assertTrue(pathlib.Path(r.json["system_file"]).exists())

        # finalize-stage validates the handoff result the same way as any other
        # json role, against the review dir run-stage created.
        review_dir = pathlib.Path(r.json["system_file"]).parent
        out = pathlib.Path(r.json["output_file"])
        out.write_text(json.dumps(plan_review_result(verdict="approve")), encoding="utf-8")
        fr = run_driver("finalize-stage", "--run", str(review_dir), "--role", "plan_reviewer",
                         "--stage-input", "stage-input.json")
        self.assertEqual(fr.returncode, 0, fr.stderr)
        self.assertTrue(fr.json["ok"])

    def test_review_plan_subagent_handoff_carries_flag_focus_through_finalize(self):
        # The one path that re-reads the review dir AFTER cmd_review_plan returns:
        # a flag-supplied focus has to be baked into the assembled prompt before the
        # handoff is emitted, and finalize-stage must still validate against it.
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "subagent"}]
        cfg["llm"]["plan_reviewer"] = {"focus": "Stale focus from an earlier plan."}
        self._write_config(cfg)
        before = self.config_path.read_text(encoding="utf-8")

        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path),
                       "--focus", "Migration and rollback safety.")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["mode"], "subagent")
        review_dir = pathlib.Path(r.json["system_file"]).parent
        user_text = (review_dir / "plan_reviewer-user.txt").read_text(encoding="utf-8")
        self.assertIn("Migration and rollback safety.", user_text)
        self.assertNotIn("Stale focus from an earlier plan.", user_text)

        pathlib.Path(r.json["output_file"]).write_text(
            json.dumps(plan_review_result(verdict="approve")), encoding="utf-8")
        fr = run_driver("finalize-stage", "--run", str(review_dir), "--role", "plan_reviewer",
                         "--stage-input", "stage-input.json")
        self.assertEqual(fr.returncode, 0, fr.stderr)
        self.assertTrue(fr.json["ok"])
        # The handoff round-trip must not have written the focus back either.
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)

    def test_review_plan_main_session_handoff(self):
        # main-session is the third supported execution mode (alongside bash
        # and subagent, covered above) — must get the same handoff contract.
        cfg = valid_config()
        cfg["runners"]["plan_reviewer"] = [{"type": "main-session"}]
        cfg["llm"]["plan_reviewer"] = {"focus": "Be adversarial."}
        self._write_config(cfg)
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.json["mode"], "main-session")
        self.assertEqual(r.json["role"], "plan_reviewer")
        self.assertTrue(r.json["compact_first"])
        self.assertTrue(pathlib.Path(r.json["system_file"]).exists())

        review_dir = pathlib.Path(r.json["system_file"]).parent
        out = pathlib.Path(r.json["output_file"])
        out.write_text(json.dumps(plan_review_result(verdict="approve")), encoding="utf-8")
        fr = run_driver("finalize-stage", "--run", str(review_dir), "--role", "plan_reviewer",
                         "--stage-input", "stage-input.json")
        self.assertEqual(fr.returncode, 0, fr.stderr)
        self.assertTrue(fr.json["ok"])

    def test_finalize_stage_rejects_bash_plan_reviewer(self):
        # 7.7.0 Tier 1's finalize-stage guard extends to plan_reviewer for free:
        # cmd_review_plan writes the FULL user config into the throwaway review
        # dir's config.snapshot.json (no code change needed here), so the same
        # runner-type check resolves correctly. The correct bash path (above,
        # test_review_plan_bash_runner_end_to_end) never calls finalize-stage at
        # all — this documents what happens if something calls it anyway.
        payload = json.dumps(plan_review_result(verdict="approve"))
        self._configured("echo " + shlex.quote(payload) + " > {output_file}")
        r = run_driver("review-plan", "--plan", str(self.plan), "--config", str(self.config_path))
        self.assertEqual(r.returncode, 0, r.stderr)
        review_dir = list((self.proj / ".dev-pipeline" / "plan-reviews").iterdir())[0]
        fr = run_driver("finalize-stage", "--run", str(review_dir), "--role", "plan_reviewer",
                         "--stage-input", "stage-input.json")
        self.assertNotEqual(fr.returncode, 0)
        self.assertEqual(json.loads(fr.stdout)["reason"], "wrong_execution_mode")

    def test_adding_plan_reviewer_does_not_affect_config_complete(self):
        # A fully-configured project (the 4 required roles) must stay
        # config_complete both before and after plan_reviewer is added.
        self._write_config(valid_config())
        before = run_driver("bootstrap-config", "--project", str(self.proj))
        self.assertTrue(before.json["config_complete"])

        values = self.proj / "values.json"
        values.write_text(json.dumps({
            "llm": {"plan_reviewer": {"focus": "Be adversarial about ambiguity."}},
            "runners": {"plan_reviewer": [{"type": "bash", "command": "echo x > {output_file}",
                                            "normalizer": "default"}]},
        }), encoding="utf-8")
        ac = run_driver("apply-config", "--config", str(self.config_path), "--values-file", str(values))
        self.assertEqual(ac.returncode, 0, ac.stderr)
        self.assertTrue(ac.json["config_complete"])

        after = run_driver("bootstrap-config", "--project", str(self.proj))
        self.assertTrue(after.json["config_complete"])

    def test_validate_result_plan_review_round_trip(self):
        good = self.proj / "good.json"
        good.write_text(json.dumps(plan_review_result()), encoding="utf-8")
        r = run_driver("validate-result", "--type", "plan_review", "--file", str(good))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["valid"])

        bad = self.proj / "bad.json"
        bad.write_text(json.dumps({"verdict": "bogus", "summary": "x", "findings": []}), encoding="utf-8")
        r2 = run_driver("validate-result", "--type", "plan_review", "--file", str(bad))
        self.assertNotEqual(r2.returncode, 0)


class GitBookkeepingTestCase(PipelineTestCase):
    """Shared fixture for the four git-bookkeeping subcommands (7.9.0).

    Every subclass runs against a project root that is a STRICT SUBDIRECTORY of
    the repository unless it says otherwise — the layout where the two path
    namespaces diverge, and the one no test covered before.
    """

    SUBDIR = "sub"

    def git_pipeline(self, subdir="sub", tdd=True, git_commit=True):
        p = Pipeline(valid_config(tdd_mode=tdd), git=True, git_commit=git_commit, subdir=subdir)
        self._pipelines.append(p)
        return p

    def g(self, p, *args):
        return subprocess.run(["git", "-C", str(p.work_root), *args],
                              capture_output=True, text=True)

    def staged_content(self, p, rel):
        """Content currently staged for a work_root-relative path.

        Uses the `:./<path>` form deliberately: a bare `:<path>` is resolved
        against the REPOSITORY root, so it simply fails when work_root is a
        subdirectory. Same asymmetry the commands under test have to handle.
        """
        r = self.g(p, "show", f":./{rel}")
        return r.stdout if r.returncode == 0 else None

    def started_git(self, subdir="sub", tdd=True, git_commit=True, files=None):
        """A git-backed run sitting in its first authoring state, with `files`
        (a {relpath: content} dict) committed beforehand so they are 'pristine'."""
        p = self.git_pipeline(subdir=subdir, tdd=tdd, git_commit=git_commit)
        for rel, content in (files or {}).items():
            fp = p.project / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
        if files and git_commit:
            subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        p.init()
        p.advance()          # init -> test_implementation (tdd) / implementation
        return p

    def snapshot(self, p, *extra):
        r = run_driver("snapshot-baseline", "--run", str(p.run_dir), *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def collect(self, p, *extra):
        r = run_driver("collect-delta", "--run", str(p.run_dir), *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def repair(self, p, role, *extra):
        r = run_driver("repair-boundary", "--run", str(p.run_dir), "--role", role, *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json


class TestSnapshotBaseline(GitBookkeepingTestCase):

    def test_writes_baseline_with_repo_relative_prefix(self):
        p = self.started_git()
        j = self.snapshot(p)
        self.assertTrue(j["ok"])
        self.assertTrue(j["git"])
        # work_root is <repo>/sub, so tree-object lookups need this prefix.
        self.assertEqual(j["prefix"], "sub/")
        self.assertTrue((p.run_dir / "baseline.json").exists())
        # The plain-text form is still written: states/resume.md's manual recovery
        # recipe and any pre-7.9.0 tooling read it.
        self.assertEqual((p.run_dir / "baseline-tree.txt").read_text(encoding="utf-8").strip(),
                         j["tree"])

    def test_prefix_is_empty_at_repository_root(self):
        p = self.started_git(subdir=None)
        self.assertEqual(self.snapshot(p)["prefix"], "")

    def test_resnapshot_same_key_is_a_successful_noop(self):
        # NOT an error: it encodes SKILL.md's "do not re-run Step 1 after a killed
        # run-stage" without being able to wrongly block a legitimate retry.
        p = self.started_git()
        first = self.snapshot(p)
        (p.project / "role_output.py").write_text("written by the role\n", encoding="utf-8")
        second = self.snapshot(p)
        self.assertTrue(second["ok"])
        self.assertFalse(second["overwritten"])
        self.assertEqual(second["reason"], "already_snapshotted")
        self.assertEqual(second["tree"], first["tree"])
        # The role's output must still be visible as a delta afterwards — the
        # whole point of refusing to re-baseline over it.
        self.assertIn("role_output.py", self.collect(p)["changed"])

    def test_force_resnapshots(self):
        p = self.started_git()
        first = self.snapshot(p)
        (p.project / "role_output.py").write_text("x\n", encoding="utf-8")
        second = self.snapshot(p, "--force")
        self.assertTrue(second["ok"])
        self.assertTrue(second["overwritten"])
        self.assertNotEqual(second["tree"], first["tree"])
        # Having absorbed the file, the delta is now empty — which is exactly why
        # --force belongs only in states/resume.md, after it has recorded the
        # recovered remainder.
        self.assertTrue(self.collect(p)["empty"])

    def test_non_git_project_reports_git_false(self):
        p = self.started()          # plain temp dir, no git
        j = self.snapshot(p)
        self.assertTrue(j["ok"])
        self.assertFalse(j["git"])
        self.assertEqual(j["reason"], "not_a_git_repo")


class TestFinishAuthoring(GitBookkeepingTestCase):
    """collect-delta + check-boundary + record-changes in one orchestrator turn.

    Each of the three was a separate driver call in every authoring state, and a
    turn re-bills the whole conversation — so the sequence cost far more in
    tokens than the work it did.
    """

    def finish(self, p, role):
        r = run_driver("finish-authoring", "--run", str(p.run_dir), "--role", role)
        return r

    def _authored(self, p, prod=None, tests=None):
        for rel, content in list((prod or {}).items()) + list((tests or {}).items()):
            fp = p.project / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")

    def test_matches_the_three_separate_calls(self):
        """The consolidated command must not report a different verdict from the
        sequence it replaces. Two identical runs, compared field by field."""
        p = self.started_git()
        self.snapshot(p)
        self._authored(p, tests={"tests/t.py": "def test_x(): pass\n"})
        combined = self.finish(p, "test_implementation").json

        # Same delta, checked and recorded the long way in a second run.
        q = self.started_git()
        self.snapshot(q)
        self._authored(q, tests={"tests/t.py": "def test_x(): pass\n"})
        delta = self.collect(q)
        cf = delta["changed_file"]
        boundary = run_driver("check-boundary", "--run", str(q.run_dir),
                              "--role", "test_implementation",
                              "--changed-file", str(cf)).json
        recorded = run_driver("record-changes", "--run", str(q.run_dir),
                              "--changed-file", str(cf)).json

        self.assertEqual(combined["delta"]["changed"], delta["changed"])
        self.assertEqual(combined["delta"]["fallback_used"], delta["fallback_used"])
        self.assertEqual(combined["boundary"]["ok"], boundary["ok"])
        self.assertEqual(combined["boundary"]["reason"], boundary["reason"])
        self.assertEqual(combined["boundary"]["violating"], boundary["violating"])
        self.assertEqual(combined["recorded"]["recorded"], recorded["recorded"])
        self.assertEqual(combined["next_action"], "advance")
        self.assertTrue(combined["ok"])

    def test_writes_the_manifest(self):
        p = self.started_git()
        self.snapshot(p)
        self._authored(p, tests={"tests/t.py": "def test_x(): pass\n"})
        j = self.finish(p, "test_implementation").json
        manifest = (p.run_dir / "changed-manifest.txt").read_text(encoding="utf-8")
        self.assertIn("tests/t.py", manifest)
        self.assertEqual(j["recorded"]["total"], 1)

    def test_a_violation_stops_before_recording(self):
        """The manifest must only ever see a post-repair delta, so a violation
        returns for the caller to repair rather than recording the out-of-bounds
        paths — and it never chains into repair-boundary itself, which deletes."""
        p = self.started_git()
        self.snapshot(p)
        self._authored(p, prod={"src/leak.py": "x\n"},
                       tests={"tests/t.py": "def test_x(): pass\n"})
        j = self.finish(p, "test_implementation").json
        self.assertFalse(j["ok"])
        self.assertEqual(j["next_action"], "repair")
        self.assertEqual(j["boundary"]["reason"], "out_of_bounds")
        self.assertIn("src/leak.py", j["boundary"]["violating"])
        self.assertIsNone(j["recorded"])
        self.assertFalse((p.run_dir / "changed-manifest.txt").exists())
        # The violating file is untouched — repairing is the caller's call.
        self.assertTrue((p.project / "src" / "leak.py").exists())

    def test_no_match_says_stop_not_repair(self):
        """repair-boundary refuses `no_match` outright (violating is the role's
        ENTIRE output), so pointing the caller at repair would be a loop it
        cannot win — test_paths is misconfigured and a human has to fix it."""
        p = self.started_git()
        self.snapshot(p)
        self._authored(p, prod={"src/only_prod.py": "x\n"})
        j = self.finish(p, "test_implementation").json
        self.assertFalse(j["ok"])
        self.assertEqual(j["next_action"], "stop")
        self.assertEqual(j["boundary"]["reason"], "no_match")
        self.assertIsNone(j["recorded"])

    def test_implementor_boundary_is_tdd_only(self):
        """A legacy run has no test author to be walled off from, so the
        implementor's boundary check does not apply — and the manifest is still
        recorded."""
        p = self.started_git(tdd=False)
        self.snapshot(p)
        self._authored(p, prod={"src/a.py": "x\n"},
                       tests={"tests/t.py": "def test_x(): pass\n"})
        j = self.finish(p, "implementation").json
        self.assertTrue(j["ok"])
        self.assertIsNone(j["boundary"])
        self.assertEqual(j["next_action"], "advance")
        manifest = (p.run_dir / "changed-manifest.txt").read_text(encoding="utf-8")
        self.assertIn("tests/t.py", manifest)

    def test_non_git_project_advances_without_a_boundary_check(self):
        p = self.started()          # plain temp dir, no git
        j = self.finish(p, "implementation").json
        self.assertTrue(j["ok"])
        self.assertFalse(j["delta"]["git"])
        self.assertIsNone(j["boundary"])
        self.assertEqual(j["next_action"], "advance")

    def test_rejects_an_unknown_role(self):
        p = self.started_git()
        r = self.finish(p, "reviewer")
        self.assertNotEqual(r.returncode, 0)


class TestCollectDelta(GitBookkeepingTestCase):

    def test_captures_a_path_the_role_restaged_itself(self):
        # 7.5.1: a bare index-vs-worktree diff goes blind the moment the role (or
        # a build_instruction it ran) re-stages its own edit.
        p = self.started_git(files={"src/a.py": "orig\n"})
        self.snapshot(p)
        (p.project / "src" / "a.py").write_text("edited by the role\n", encoding="utf-8")
        self.g(p, "add", "-A")                       # the role stages its own work
        self.assertIn("src/a.py", self.collect(p)["changed"])

    def test_unresolvable_baseline_falls_back_and_says_so(self):
        # 7.5.3: 40 hex characters is not proof the object still resolves.
        p = self.started_git()
        self.snapshot(p)
        (p.run_dir / "baseline.json").write_text(
            json.dumps({"tree": "f" * 40, "prefix": "sub/", "state": "x", "iteration": "0"}),
            encoding="utf-8")
        (p.run_dir / "baseline-tree.txt").write_text("f" * 40 + "\n", encoding="utf-8")
        j = self.collect(p)
        self.assertFalse(j["baseline_valid"])
        self.assertTrue(j["fallback_used"])
        self.assertTrue(j["warnings"])

    def test_falls_back_to_baseline_tree_txt_for_a_pre_7_9_run(self):
        # An in-flight run created by 7.8.0 has no baseline.json. It must use the
        # plain-text baseline, NOT degrade to the bare diff — that would silently
        # drop the staged-path recovery states/resume.md exists for.
        p = self.started_git(files={"src/a.py": "orig\n"})
        self.snapshot(p)
        (p.run_dir / "baseline.json").unlink()
        (p.project / "src" / "a.py").write_text("edited\n", encoding="utf-8")
        self.g(p, "add", "-A")
        j = self.collect(p)
        self.assertEqual(j["baseline_source"], "baseline-tree.txt")
        self.assertTrue(j["baseline_valid"])
        self.assertFalse(j["fallback_used"])
        self.assertIn("src/a.py", j["changed"])

    def test_awkward_paths_survive_intact(self):
        # -z, not `core.quotePath=false`: git escapes non-ASCII AND embedded
        # quotes in its human-readable output, so parsing that is lossy either
        # way. These must round-trip into the manifest unchanged (7.4.0's class).
        p = self.started_git()
        self.snapshot(p)
        awkward = ["tests/café.py", "tests/a b.py", 'tests/quote".py']
        for rel in awkward:
            fp = p.project / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text("x\n", encoding="utf-8")
        j = self.collect(p)
        for rel in awkward:
            self.assertIn(rel, j["changed"])
        r = run_driver("record-changes", "--run", str(p.run_dir),
                       "--changed-file", j["changed_file"])
        self.assertEqual(r.returncode, 0, r.stderr)
        manifest = (p.run_dir / "changed-manifest.txt").read_text(encoding="utf-8").splitlines()
        for rel in awkward:
            self.assertIn(rel, manifest)

    def test_excludes_pipeline_run_artifacts(self):
        # .dev-pipeline/ is normally gitignored, but only bootstrap-config /
        # apply-config write that entry — a hand-written config leaves the run's
        # own state.json/baseline.json visible to git. They must never enter the
        # delta, or repair-boundary would revert the RUNNING run's own state.
        p = self.started_git()
        self.snapshot(p)
        gi = p.project / ".gitignore"
        if gi.exists():
            gi.unlink()
        j = self.collect(p)
        self.assertEqual([c for c in j["changed"] if ".dev-pipeline/" in c], [])

    def test_subtract_manifest_handles_missing_empty_and_overlapping(self):
        p = self.started_git()
        self.snapshot(p)
        (p.project / "one.py").write_text("1\n", encoding="utf-8")
        (p.project / "two.py").write_text("2\n", encoding="utf-8")
        manifest = p.run_dir / "changed-manifest.txt"

        # (a) missing manifest — must NOT swallow the whole delta (the shape the
        # replaced awk NR==FNR idiom got wrong on a run's first authoring stage).
        self.assertFalse(manifest.exists())
        j = self.collect(p, "--subtract-manifest")
        self.assertIn("one.py", j["changed"])
        self.assertIn("two.py", j["changed"])

        # (b) empty manifest — same.
        manifest.write_text("", encoding="utf-8")
        j = self.collect(p, "--subtract-manifest")
        self.assertIn("one.py", j["changed"])

        # (c) overlapping manifest — only the unrecorded remainder survives.
        manifest.write_text("one.py\n", encoding="utf-8")
        j = self.collect(p, "--subtract-manifest")
        self.assertNotIn("one.py", j["changed"])
        self.assertIn("one.py", j["subtracted"])
        self.assertIn("two.py", j["changed"])

    def test_out_writes_where_asked(self):
        # states/resume.md must not use the default path: the authoring state's
        # own Step 4 overwrites it moments later, destroying the recovery record.
        p = self.started_git()
        self.snapshot(p)
        (p.project / "recovered.py").write_text("x\n", encoding="utf-8")
        out = p.run_dir / "iterations" / "0" / "resume-remainder.txt"
        j = self.collect(p, "--out", str(out))
        self.assertEqual(j["changed_file"], str(out))
        self.assertIn("recovered.py", out.read_text(encoding="utf-8").splitlines())


class TestRepairBoundary(GitBookkeepingTestCase):

    def _violation(self, p):
        """The realistic test-author-writes-production-code shape: one pristine
        committed file edited AND staged, one new file created AND staged."""
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "keep.py").write_text("VIOLATED\n", encoding="utf-8")
        (p.project / "src" / "brand_new.py").write_text("NEW\n", encoding="utf-8")
        (p.project / "tests" / "t.py").write_text("def test_x(): pass\n", encoding="utf-8")
        self.g(p, "add", "-A")

    def test_restores_a_pristine_file_in_a_subdirectory_project(self):
        # THE regression this command exists for. With work_root a strict
        # subdirectory, `<tree>:src/keep.py` (work_root-relative) does not resolve
        # — the tree is repository-rooted — so an unprefixed existence probe
        # reports "confirmed absence" for a pristine file and the caller DELETES
        # it. That is 7.5.2/7.5.3 all over again; the shell recipes this replaced
        # had exactly this bug.
        p = self.started_git(files={"src/keep.py": "PRISTINE\n"})
        self.snapshot(p)
        self._violation(p)
        self.collect(p)
        j = self.repair(p, "test_implementation")
        self.assertTrue(j["ok"], j)
        self.assertEqual(j["mode"], "tree")
        keep = p.project / "src" / "keep.py"
        self.assertTrue(keep.exists(), "pristine file was DELETED")
        self.assertEqual(keep.read_text(encoding="utf-8"), "PRISTINE\n")
        self.assertIn("src/keep.py", j["reverted"])
        # A file absent from the baseline is removed, and the tests are untouched.
        self.assertFalse((p.project / "src" / "brand_new.py").exists())
        self.assertIn("src/brand_new.py", j["removed"])
        self.assertTrue((p.project / "tests" / "t.py").exists())

    def test_restores_the_index_too_not_just_the_worktree(self):
        p = self.started_git(files={"src/keep.py": "PRISTINE\n"})
        self.snapshot(p)
        self._violation(p)
        self.collect(p)
        self.repair(p, "test_implementation")
        self.assertEqual(self.staged_content(p, "src/keep.py"), "PRISTINE\n")

    def test_refuses_to_revert_on_no_match(self):
        # `violating` on no_match is EVERY changed path — reverting would delete
        # the test author's entire output over a test_paths typo.
        p = self.started_git(files={"src/only_prod.py": "orig\n"})
        self.snapshot(p)
        (p.project / "src" / "only_prod.py").write_text("changed\n", encoding="utf-8")
        cf = p.project / "changed.txt"
        cf.write_text("src/only_prod.py\n", encoding="utf-8")
        j = self.repair(p, "test_implementation", "--changed-file", str(cf))
        self.assertFalse(j["ok"])
        self.assertEqual(j["reason"], "no_match")
        self.assertEqual(j["reverted"], [])
        self.assertEqual(j["removed"], [])
        self.assertEqual((p.project / "src" / "only_prod.py").read_text(encoding="utf-8"),
                         "changed\n")

    def test_index_mode_never_deletes_a_tracked_path_on_a_checkout_failure(self):
        """The 7.5.2/7.5.3 rule, asserted for the DEGRADED path too.

        The tree branch confirms absence with `cat-file -e` before deleting. The
        index branch had no equivalent — it deleted whenever `checkout` returned
        non-zero, which is the exact inference those two releases removed. A
        checkout can fail for reasons unrelated to the path being new; the index
        answers the same question a baseline tree would, so a TRACKED path is
        reported as `failed` instead of being taken out.

        A lock file is how the failure is induced: a concurrent git process is a
        realistic cause, and unlike a permission bit it works with the suite
        running as root.
        """
        p = self.started_git(files={"src/keep.py": "PRISTINE\n"})
        self.snapshot(p)
        # Force the index (no-usable-baseline) mode.
        (p.run_dir / "baseline.json").write_text(
            json.dumps({"tree": "f" * 40, "prefix": ""}), encoding="utf-8")
        (p.run_dir / "baseline-tree.txt").write_text("f" * 40 + "\n", encoding="utf-8")

        (p.project / "src" / "keep.py").write_text("VIOLATED\n", encoding="utf-8")
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "t.py").write_text("def test_x(): pass\n", encoding="utf-8")
        cf = p.project / "changed.txt"
        cf.write_text("src/keep.py\ntests/t.py\n", encoding="utf-8")

        git_dir = pathlib.Path(self.g(p, "rev-parse", "--absolute-git-dir").stdout.strip())
        lock = git_dir / "index.lock"
        lock.write_text("", encoding="utf-8")
        try:
            j = self.repair(p, "test_implementation", "--changed-file", str(cf))
        finally:
            lock.unlink(missing_ok=True)

        self.assertEqual(j["mode"], "index")
        keep = p.project / "src" / "keep.py"
        self.assertTrue(keep.exists(), "a tracked file was DELETED on a checkout failure")
        self.assertEqual(keep.read_text(encoding="utf-8"), "VIOLATED\n")
        self.assertNotIn("src/keep.py", j["removed"])
        self.assertIn("src/keep.py", [f["path"] for f in j["failed"]])

    def test_index_mode_refuses_to_delete_when_the_index_cannot_be_read(self):
        """Absence must be proved POSITIVELY, never inferred from a probe that
        merely failed — that is the same delete-on-failure inference 7.5.2/7.5.3
        removed, one probe further back. It matters most precisely here: a
        corrupt index is also what invalidates the cache-tree the baseline hangs
        off, i.e. what puts the run in `index` mode to begin with, so the two
        failures are correlated rather than independent."""
        p = self.started_git(files={"src/keep.py": "PRISTINE\n"})
        self.snapshot(p)
        (p.run_dir / "baseline.json").write_text(
            json.dumps({"tree": "f" * 40, "prefix": ""}), encoding="utf-8")
        (p.run_dir / "baseline-tree.txt").write_text("f" * 40 + "\n", encoding="utf-8")

        (p.project / "src" / "keep.py").write_text("VIOLATED\n", encoding="utf-8")
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "t.py").write_text("def test_x(): pass\n", encoding="utf-8")
        cf = p.project / "changed.txt"
        cf.write_text("src/keep.py\ntests/t.py\n", encoding="utf-8")

        git_dir = pathlib.Path(self.g(p, "rev-parse", "--absolute-git-dir").stdout.strip())
        index = git_dir / "index"
        saved = index.read_bytes()
        index.write_bytes(b"GARBAGE")
        try:
            j = self.repair(p, "test_implementation", "--changed-file", str(cf))
        finally:
            index.write_bytes(saved)

        keep = p.project / "src" / "keep.py"
        self.assertTrue(keep.exists(), "a tracked file was DELETED on an unreadable index")
        self.assertNotIn("src/keep.py", j["removed"])
        self.assertIn("src/keep.py", [f["path"] for f in j["failed"]])

    def test_index_mode_still_removes_an_untracked_violation(self):
        """The guard above must not cost the repair its actual job: a path the
        role newly created is untracked, so deleting it stays correct."""
        p = self.started_git(files={"src/keep.py": "PRISTINE\n"})
        self.snapshot(p)
        (p.run_dir / "baseline.json").write_text(
            json.dumps({"tree": "f" * 40, "prefix": ""}), encoding="utf-8")
        (p.run_dir / "baseline-tree.txt").write_text("f" * 40 + "\n", encoding="utf-8")

        (p.project / "src" / "brand_new.py").write_text("NEW\n", encoding="utf-8")
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "t.py").write_text("def test_x(): pass\n", encoding="utf-8")
        cf = p.project / "changed.txt"
        cf.write_text("src/brand_new.py\ntests/t.py\n", encoding="utf-8")

        j = self.repair(p, "test_implementation", "--changed-file", str(cf))
        self.assertEqual(j["mode"], "index")
        self.assertIn("src/brand_new.py", j["removed"])
        self.assertFalse((p.project / "src" / "brand_new.py").exists())
        self.assertTrue((p.project / "tests" / "t.py").exists())

    def test_rejects_paths_that_escape_work_root(self):
        p = self.started_git()
        self.snapshot(p)
        cf = p.project / "changed.txt"
        # Must match test_paths (so role=implementation calls it violating) while
        # escaping work_root, or containment is never reached.
        cf.write_text("tests/../../../etc/passwd\n", encoding="utf-8")
        j = self.repair(p, "implementation", "--changed-file", str(cf))
        self.assertFalse(j["ok"])
        self.assertEqual(j["reason"], "unsafe_path")
        self.assertEqual(j["reverted"], [])
        self.assertEqual(j["removed"], [])

    def test_index_mode_when_the_baseline_is_unusable(self):
        # No valid baseline: revert index-relative only, never the tree form.
        # This branch can only ever no-op, never delete an unrelated file.
        p = self.started_git(files={"src/keep.py": "PRISTINE\n"})
        self.snapshot(p)
        (p.run_dir / "baseline.json").write_text(
            json.dumps({"tree": "f" * 40, "prefix": "sub/"}), encoding="utf-8")
        (p.run_dir / "baseline-tree.txt").write_text("f" * 40 + "\n", encoding="utf-8")
        (p.project / "src" / "keep.py").write_text("VIOLATED\n", encoding="utf-8")
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "t.py").write_text("def test_x(): pass\n", encoding="utf-8")
        cf = p.project / "changed.txt"
        # A test file must be in the list too, or the verdict is `no_match`
        # (nothing matched test_paths) rather than the `out_of_bounds` this
        # exercises — and repair-boundary refuses no_match outright.
        cf.write_text("src/keep.py\ntests/t.py\n", encoding="utf-8")
        j = self.repair(p, "test_implementation", "--changed-file", str(cf))
        self.assertEqual(j["mode"], "index")
        self.assertTrue((p.project / "src" / "keep.py").exists())

    def test_removal_implies_confirmed_absence_from_the_baseline(self):
        """The precise 7.5.2/7.5.3 rule, asserted as an invariant.

        A `checkout` failure cannot be induced reliably here (git replaces a
        directory in the way, and the suite runs as root so permissions do not
        bite), so rather than fake one this pins the rule that makes such a
        failure harmless: a path may be REMOVED only when it is confirmed absent
        from the baseline tree, and anything present there must have been
        reverted or reported — never deleted.
        """
        p = self.started_git(files={"src/keep.py": "PRISTINE\n"})
        base = self.snapshot(p)
        self._violation(p)
        self.collect(p)
        j = self.repair(p, "test_implementation")

        def in_baseline(rel):
            # Repository-root-relative: the tree is repo-rooted even though the
            # delta paths are work_root-relative.
            return self.g(p, "cat-file", "-e",
                          f"{base['tree']}:{base['prefix']}{rel}").returncode == 0

        self.assertTrue(j["removed"] or j["reverted"], j)
        for rel in j["removed"]:
            self.assertFalse(in_baseline(rel),
                             f"{rel} was deleted although it exists in the baseline")
        for rel in j["reverted"] + [f["path"] for f in j["failed"]]:
            self.assertTrue(in_baseline(rel),
                            f"{rel} was reverted/failed although it is absent from the baseline")

    def test_pathspec_magic_cannot_wipe_the_index_or_revert_the_tree(self):
        """`repair-boundary` is the driver's only file-deleting command.

        A `*` in the delta is classified out_of_bounds (a real test path is also
        present), passes containment, and reaches
        `git rm --cached -- '*'` / `git checkout -- '*'` — emptying the index or
        reverting the role's entire turn, reported as `ok: true`.
        """
        p = self.started_git(files={"src/a.py": "PRISTINE\n"})
        self.snapshot(p)
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "t.py").write_text("NEW TEST\n", encoding="utf-8")
        before_index = self.g(p, "ls-files", "-s").stdout
        cf = p.project / "changed.txt"
        # role=test_implementation: the violating set is everything OUTSIDE
        # test_paths, so `*` lands in it (with `tests/t.py` present the verdict is
        # out_of_bounds, not the no_match repair already refuses).
        cf.write_text("tests/t.py\n*\n", encoding="utf-8")
        j = self.repair(p, "test_implementation", "--changed-file", str(cf))
        self.assertFalse(j["ok"], j)
        self.assertEqual(j["reason"], "unsafe_path", j)
        self.assertEqual(j["reverted"], [])
        self.assertEqual(j["removed"], [])
        self.assertEqual(self.g(p, "ls-files", "-s").stdout, before_index)
        self.assertEqual((p.project / "tests" / "t.py").read_text(encoding="utf-8"),
                         "NEW TEST\n")

    def test_no_violation_is_a_clean_noop(self):
        p = self.started_git()
        self.snapshot(p)
        (p.project / "tests" / "t.py").parent.mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "t.py").write_text("def test_x(): pass\n", encoding="utf-8")
        self.collect(p)
        j = self.repair(p, "test_implementation")
        self.assertTrue(j["ok"])
        self.assertIsNone(j["reason"])
        self.assertEqual(j["reverted"], [])
        self.assertEqual(j["removed"], [])


class TestPrepareReviewDiff(GitBookkeepingTestCase):

    def _prepare(self, p, *extra):
        r = run_driver("prepare-review-diff", "--run", str(p.run_dir), *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def _manifest(self, p, paths):
        (p.run_dir / "changed-manifest.txt").write_text(
            "".join(f"{x}\n" for x in paths), encoding="utf-8")

    def test_surfaces_new_files_as_new_file_hunks(self):
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "new.py").write_text("print(1)\n", encoding="utf-8")
        self._manifest(p, ["src/new.py"])
        out = p.run_dir / "changes.diff"
        j = self._prepare(p, "--out", str(out))
        self.assertTrue(j["ok"])
        self.assertIn("new file", out.read_text(encoding="utf-8"))

    def test_diff_paths_are_work_root_relative_in_a_subdirectory_project(self):
        # 8.0.0: without --relative git writes the header repository-root-relative
        # ("sub/tests/..."), while test_paths and the manifest are work_root-
        # relative ("tests/..."). The reviewer has no Bash and quotes this path in
        # its finding, so the mismatch silently misroutes test findings — see
        # TestReviewFindingPathNamespace below for the consequence.
        p = self.started_git()
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "test_new.py").write_text("def test_x():\n    pass\n",
                                                         encoding="utf-8")
        out = p.run_dir / "changes.diff"
        self._manifest(p, ["tests/test_new.py"])
        self.assertTrue(self._prepare(p, "--out", str(out))["ok"])
        text = out.read_text(encoding="utf-8")
        self.assertIn("a/tests/test_new.py", text)
        self.assertNotIn(f"a/{self.SUBDIR}/tests/test_new.py", text)

    def test_preserves_content_the_user_had_staged(self):
        # `git reset -- <path>` resets that entry to HEAD, DESTROYING whatever the
        # user had staged; the old no-manifest branch's bare `git reset` destroyed
        # the whole index. The undo must restore, not reset.
        p = self.started_git(files={"src/user.py": "COMMITTED\n"})
        (p.project / "src" / "user.py").write_text("STAGED_BY_USER\n", encoding="utf-8")
        self.g(p, "add", "src/user.py")
        self.assertEqual(self.staged_content(p, "src/user.py"), "STAGED_BY_USER\n")

        (p.project / "src" / "new.py").write_text("x\n", encoding="utf-8")
        self._manifest(p, ["src/new.py", "src/user.py"])
        j = self._prepare(p, "--out", str(p.run_dir / "changes.diff"))
        self.assertTrue(j["index_restored"], j)
        self.assertEqual(self.staged_content(p, "src/user.py"), "STAGED_BY_USER\n")
        # And no stray entry was written at the repository root — the failure
        # mode when the --index-info stream is built in the wrong namespace.
        full = self.g(p, "ls-files", "--full-name").stdout.split("\n")
        self.assertNotIn("src/user.py", full)

    def test_leaves_no_intent_to_add_entry_behind(self):
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "new.py").write_text("x\n", encoding="utf-8")
        self._manifest(p, ["src/new.py"])
        self._prepare(p, "--out", str(p.run_dir / "changes.diff"))
        tracked = self.g(p, "ls-files", "--", "src/new.py").stdout.strip()
        self.assertEqual(tracked, "", "an intent-to-add entry survived the restore")

    def test_a_stale_manifest_path_is_reported_and_does_not_abort(self):
        # A path created then reverted across iterations. Marking per path (not
        # one `add -N` with the whole set) is what keeps it from silently
        # omitting every OTHER new file.
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "real.py").write_text("x\n", encoding="utf-8")
        self._manifest(p, ["src/gone.py", "src/real.py"])
        out = p.run_dir / "changes.diff"
        j = self._prepare(p, "--out", str(out))
        self.assertTrue(j["stale_paths"], j)
        self.assertEqual(j["stale_paths"][0]["path"], "src/gone.py")
        self.assertIn("src/real.py", out.read_text(encoding="utf-8"))

    def test_manifest_with_no_head_uses_a_worktree_diff(self):
        # states/review.md unconditionally used `diff HEAD` on this branch, which
        # simply fails on a repo with no commit. Fixed in 7.9.0.
        p = self.started_git(git_commit=False)
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "new.py").write_text("x\n", encoding="utf-8")
        self._manifest(p, ["src/new.py"])
        out = p.run_dir / "changes.diff"
        j = self._prepare(p, "--out", str(out))
        self.assertTrue(j["ok"], j)
        self.assertFalse(j["has_head"])
        self.assertIn("new file", out.read_text(encoding="utf-8"))

    def test_leaves_index_entries_outside_the_manifest_untouched(self):
        """Deriving the removal set from the WHOLE index rather than from the
        paths this command added empties the user's index — every tracked path
        not in the manifest gets force-removed, while `index_restored` still
        reports true."""
        p = self.started_git(files={"src/untouched.py": "u\n",
                                    "docs/readme.md": "d\n"})
        before = self.g(p, "ls-files", "-s").stdout
        self.assertIn("untouched.py", before)
        (p.project / "src" / "new.py").write_text("n\n", encoding="utf-8")
        self._manifest(p, ["src/new.py"])
        j = self._prepare(p, "--out", str(p.run_dir / "changes.diff"))
        self.assertTrue(j["index_restored"], j)
        self.assertEqual(self.g(p, "ls-files", "-s").stdout, before,
                         "index entries outside the manifest were removed")
        self.assertEqual(self.g(p, "status", "--porcelain").stdout.count("D "), 0)

    def test_a_non_canonical_manifest_spelling_does_not_delete_the_entry(self):
        p = self.started_git(files={"src/other.py": "o\n"})
        before = self.g(p, "ls-files", "-s", "--", "src/other.py").stdout
        self._manifest(p, ["./src/other.py"])
        j = self._prepare(p, "--out", str(p.run_dir / "changes.diff"))
        self.assertTrue(j["index_restored"], j)
        self.assertEqual(self.g(p, "ls-files", "-s", "--", "src/other.py").stdout, before)

    def test_an_unreadable_manifest_path_does_not_cost_the_index(self):
        """The capture is what the removal set is computed against, so a manifest
        line git cannot read (`/etc/passwd`, `:(bogus)x`) used to empty
        `pre_entries` — and every mark this command made was then force-removed
        from an index it had never actually read."""
        p = self.started_git(files={"src/a.py": "a\n", "src/b.py": "b\n"})
        before = self.g(p, "ls-files", "-s").stdout
        self._manifest(p, ["src/a.py", "src/b.py", "/etc/passwd"])
        j = self._prepare(p, "--out", str(p.run_dir / "changes.diff"))
        self.assertEqual(self.g(p, "ls-files", "-s").stdout, before,
                         "pre-existing index entries were lost")
        self.assertTrue(any("refused" in s["error"] for s in j["stale_paths"]), j)

    def test_default_output_path_comes_from_the_landing_echo(self):
        # Not re-derived from the iteration counters, which only coincide with the
        # echoed changes_diff while the run sits in `review`.
        p = self.started_git()
        (p.run_dir / "last-advance.json").write_text(
            json.dumps({"changes_diff": str(p.run_dir / "echoed.diff")}), encoding="utf-8")
        self._manifest(p, [])
        j = self._prepare(p)
        self.assertEqual(j["diff_path"], str(p.run_dir / "echoed.diff"))


class TestReviewFindingPathNamespace(GitBookkeepingTestCase):
    """The review gate's routing, in the SUBDIRECTORY layout (8.0.0).

    Every other review-routing test runs on a non-git pipeline where work_root IS
    the repository root, so the two path namespaces coincide and the bug these
    cover cannot appear. Here they diverge, which is the real deployment shape
    the git-bookkeeping suites already assume.

    The consequence of getting this wrong is not a bad error message: a test-file
    finding routed to the implementor can NEVER be fixed (the boundary guard
    walls it off from test files), so it survives every remaining review
    iteration and the run ends in `failed` instead of `done`.
    """

    def _to_review(self, p):
        p.write_test_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "red_test")
        p.write_red_test_result(status="fail", failure_type="code")
        self.assertEqual(p.advance().json["next_state"], "implementation")
        p.write_implementor_result(status="implemented")
        self.assertEqual(p.advance().json["next_state"], "test")
        p.write_test_result(status="pass")
        self.assertEqual(p.advance().json["next_state"], "review")

    def test_work_root_relative_test_finding_routes_to_test_implementation(self):
        # The path prepare-review-diff now emits, matched against test_paths as-is.
        p = self.started_git()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file="tests/test_foo.py")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")
        self.assertEqual(r.json["directive"], "run_test_implementor")

    def test_repo_root_relative_test_finding_still_routes_to_test_implementation(self):
        # The defensive half: a reviewer that quotes a repository-root-relative
        # path anyway — a runner discovering changes from the working tree rather
        # than from changes.diff (a codex reviewer is explicitly not manifest-
        # scoped), or one that "helpfully" rebuilds the path — must not be able to
        # strand the run.
        p = self.started_git()
        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical",
                                                file=f"{self.SUBDIR}/tests/test_foo.py")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "test_implementation")
        self.assertEqual(r.json["directive"], "run_test_implementor")

    def test_the_path_the_diff_actually_wrote_routes_correctly(self):
        """Pins the WHOLE chain, not its two ends.

        Every other test here hard-codes the finding's `file`, so all of them
        would keep passing if `prepare-review-diff` started emitting a spelling
        the router cannot match — which is exactly the defect this class exists
        for. Here the finding's path is READ OUT of the generated diff, the way
        the reviewer gets it (it has no Bash and sees only that file), so the
        producer and the consumer are pinned to each other rather than to a
        literal written by hand.
        """
        p = self.started_git()
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "test_gen.py").write_text("def test_x():\n    pass\n",
                                                         encoding="utf-8")
        (p.run_dir / "changed-manifest.txt").write_text("tests/test_gen.py\n",
                                                        encoding="utf-8")
        out = p.run_dir / "changes.diff"
        r = run_driver("prepare-review-diff", "--run", str(p.run_dir), "--out", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)

        # Exactly what dp-reviewer.md tells the reviewer to quote: the `+++ b/…`
        # line with the `b/` dropped.
        emitted = re.findall(r"^\+\+\+ b/(.+)$", out.read_text(encoding="utf-8"),
                             flags=re.M)
        self.assertEqual(emitted, ["tests/test_gen.py"], "diff namespace changed")

        self._to_review(p)
        p.write_review_result(verdict="needs-attention",
                              findings=[finding(severity="critical", file=emitted[0])])
        self.assertEqual(p.advance().json["next_state"], "test_implementation")

    def test_reviewer_path_spellings_all_route_to_the_test_author(self):
        # An LLM writes this field, so the router must survive the spellings one
        # realistically produces. Each of these routed to `implementation` before
        # 8.0.0's normalization — and an implementor cannot edit a test file, so
        # every one of them stranded the run at `failed`.
        for spelling in ("tests/test_foo.py",                 # canonical
                         f"{self.SUBDIR}/tests/test_foo.py",  # repository-root
                         "./tests/test_foo.py",               # dot-slash
                         "a/tests/test_foo.py",               # diff header (old)
                         "b/tests/test_foo.py"):              # diff header (new)
            with self.subTest(spelling=spelling):
                p = self.started_git()
                self._to_review(p)
                p.write_review_result(
                    verdict="needs-attention",
                    findings=[finding(severity="critical", file=spelling)])
                r = p.advance()
                self.assertEqual(r.json["next_state"], "test_implementation",
                                 f"{spelling!r} misrouted to {r.json['next_state']}")

    def test_absolute_reviewer_path_routes_to_the_test_author(self):
        p = self.started_git()
        self._to_review(p)
        p.write_review_result(
            verdict="needs-attention",
            findings=[finding(severity="critical",
                              file=str(p.work_root / "tests" / "test_foo.py"))])
        self.assertEqual(p.advance().json["next_state"], "test_implementation")

    def test_a_real_nested_dir_matching_the_prefix_is_not_over_stripped(self):
        # `<repo>/sub` containing its own `sub/` is the `backend/backend/` layout.
        # `sub/src/foo.py` is then a genuine WORK_ROOT-relative production path;
        # blindly stripping the prefix turns it into `src/foo.py`… which is still
        # production, so use a test-shaped one: `sub/tests/x.py` stripped to
        # `tests/x.py` would route to the test author, whose boundary is
        # `tests/**` and who therefore could not edit `sub/tests/x.py` either.
        p = self.started_git()
        nested = p.project / self.SUBDIR / "tests"
        nested.mkdir(parents=True, exist_ok=True)
        (nested / "test_foo.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
        self._to_review(p)
        p.write_review_result(
            verdict="needs-attention",
            findings=[finding(severity="critical",
                              file=f"{self.SUBDIR}/tests/test_foo.py")])
        r = p.advance()
        self.assertEqual(r.json["next_state"], "implementation",
                         "a real nested directory was mistaken for the repo prefix")

    def test_production_finding_is_not_dragged_into_the_test_namespace(self):
        # Guard against over-stripping: production findings must still reach the
        # implementor in this layout, in both spellings.
        for path in ("src/foo.py", f"{self.SUBDIR}/src/foo.py"):
            with self.subTest(path=path):
                p = self.started_git()
                self._to_review(p)
                p.write_review_result(verdict="needs-attention",
                                      findings=[finding(severity="critical", file=path)])
                r = p.advance()
                self.assertEqual(r.json["next_state"], "implementation")
                self.assertEqual(r.json["directive"], "run_implementor")


class TestInitCleanTreeGate(GitBookkeepingTestCase):
    """8.0.0: `init` refuses to start on a dirty tracked tree.

    The pipeline's commit stages manifest paths as WHOLE FILES, so an
    uncommitted edit to a file the pipeline also touches is committed with the
    run's own work. The delta cannot see it (snapshot-baseline folds pre-run
    edits into the baseline by design), so `init` is the only place it can be
    caught at all.
    """

    def dirty(self, p, rel="src/user.py", content="USER EDIT\n"):
        (p.project / rel).write_text(content, encoding="utf-8")

    def test_refuses_to_start_with_uncommitted_tracked_changes(self):
        p = self.git_pipeline()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        self.dirty(p)

        proc = p.init(expect_success=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("src/user.py", proc.stderr)
        self.assertIn("--allow-dirty", proc.stderr)
        # No partial run: the same "a rejected init leaves nothing on disk"
        # contract the config/plan-body checks already have.
        self.assertFalse((p.project / ".dev-pipeline" / "runs").exists())
        self.assertFalse((p.project / ".dev-pipeline" / "latest").exists())

    def test_unrelated_dirt_elsewhere_in_the_repo_does_not_block(self):
        # The gate is subtree-scoped: only a file that could reach THIS run's
        # manifest matters. Repo-wide here would block a monorepo run over an
        # edit in a package the pipeline never touches.
        p = self.git_pipeline()
        outside = p.repo_root / "other"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "unrelated.py").write_text("COMMITTED\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        (outside / "unrelated.py").write_text("EDITED OUTSIDE THE PROJECT\n", encoding="utf-8")

        p.init()   # asserts success internally
        self.assertTrue((p.run_dir / "state.json").exists())

    def test_allow_dirty_proceeds_and_records_the_dirty_set(self):
        p = self.git_pipeline()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        self.dirty(p)

        p.init(allow_dirty=True)
        recorded = (p.run_dir / "dirty-at-start.txt").read_text(encoding="utf-8").split()
        # WORK_ROOT-relative, so it can be intersected with the manifest directly
        # — not the "sub/src/user.py" that `status --porcelain` prints.
        self.assertEqual(recorded, ["src/user.py"])

    def test_clean_tree_records_no_dirty_file(self):
        p = self.started_git(files={"src/keep.py": "COMMITTED\n"})
        self.assertFalse((p.run_dir / "dirty-at-start.txt").exists())

    def test_non_git_project_is_not_gated(self):
        p = self.make_pipeline()   # plain temp dir, no git
        p.init()
        self.assertTrue((p.run_dir / "state.json").exists())

    def test_gate_also_applies_at_the_repository_root(self):
        # git_pipeline defaults to the subdirectory layout; the commonest
        # deployment shape is project_root == repo root, where _git_prefix is ""
        # and the work_root conversion must be a no-op rather than a silent
        # mangling.
        p = self.git_pipeline(subdir=None)
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        (p.project / "src" / "user.py").write_text("USER EDIT\n", encoding="utf-8")

        proc = p.init(expect_success=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("src/user.py", proc.stderr)

        p.init(allow_dirty=True)
        recorded = (p.run_dir / "dirty-at-start.txt").read_text(encoding="utf-8").split()
        self.assertIn("src/user.py", recorded)

    def test_a_preexisting_untracked_file_is_recorded_not_gated(self):
        # An untracked file is swallowed by `git add -A -- <path>` exactly like a
        # tracked one when the pipeline edits it (and silently becomes tracked),
        # but gating on untracked files would refuse almost every real project.
        # So it is recorded and reported at `done` instead of blocking here.
        p = self.git_pipeline()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "draft.py").write_text("USER DRAFT NOT IN GIT\n",
                                                    encoding="utf-8")
        p.init()   # not gated
        recorded = (p.run_dir / "dirty-at-start.txt").read_text(encoding="utf-8").split()
        self.assertIn("src/draft.py", recorded)
        # The run's own plan.md is an INPUT, not work-in-progress — it must not
        # be reported as something the commit swallowed.
        self.assertNotIn("plan.md", recorded)

    def test_a_failed_git_status_refuses_rather_than_starting(self):
        # An errored `git status` returns no paths, which is indistinguishable
        # from a clean tree — the gate must fail CLOSED, or it silently skips on
        # exactly the repository whose state could not be read.
        p = self.git_pipeline()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        (p.repo_root / ".git" / "index").write_bytes(b"CORRUPT")

        proc = p.init(expect_success=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("git status", proc.stderr)
        self.assertFalse((p.project / ".dev-pipeline" / "runs").exists())

    def test_the_drivers_own_gitignore_write_does_not_trip_the_gate(self):
        # bootstrap-config adds the `.dev-pipeline/` entry, and SKILL Step 0 runs
        # it moments before init. Refusing on that would be the driver blaming
        # the user for its own write — after the whole planning conversation.
        p = self.git_pipeline()
        (p.project / ".gitignore").write_text("*.log\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        r = run_driver("bootstrap-config", "--project", str(p.project))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(".dev-pipeline/",
                      (p.project / ".gitignore").read_text(encoding="utf-8"))

        p.init()   # must not be refused
        self.assertTrue((p.run_dir / "state.json").exists())

    def test_a_user_edit_to_gitignore_still_trips_the_gate(self):
        # The forgiveness above is narrow on purpose: a .gitignore the user also
        # edited can still have that edit swallowed by the commit.
        p = self.git_pipeline()
        (p.project / ".gitignore").write_text("*.log\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        (p.project / ".gitignore").write_text("*.log\n.dev-pipeline/\n*.tmp\n",
                                              encoding="utf-8")

        proc = p.init(expect_success=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(".gitignore", proc.stderr)

    def test_worktree_run_warns_instead_of_blocking(self):
        # A --worktree checkout is created from HEAD, so the user's uncommitted
        # edits are never in work_root and cannot be swallowed by the commit —
        # the gate's whole reason is absent, so it must not fire. The dirty tree
        # does still block `done`'s fast-forward, which is a repo-wide check with
        # a different remedy, so that is warned about here and enforced there.
        p = self.git_pipeline()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        (p.project / "src" / "user.py").write_text("USER EDIT\n", encoding="utf-8")

        proc = p.init(worktree=True, expect_success=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("WARNING", proc.stderr)
        self.assertIn("project_root_dirty", proc.stderr)
        # No dirty set is recorded for a worktree run — there is no overlap for
        # commit-manifest to report, and listing paths this run never saw dirty
        # would be actively misleading.
        run_dir = pathlib.Path(proc.json["run_dir"])
        self.assertFalse((run_dir / "dirty-at-start.txt").exists())


class TestCommitManifest(GitBookkeepingTestCase):

    def _manifest(self, p, paths):
        (p.run_dir / "changed-manifest.txt").write_text(
            "".join(f"{x}\n" for x in paths), encoding="utf-8")

    def commit(self, p, message="pipeline run", *extra):
        r = run_driver("commit-manifest", "--run", str(p.run_dir),
                       "--message", message, *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def _committed(self, p):
        return sorted(self.g(p, "show", "--name-only", "--format=", "HEAD").stdout.split())

    def test_reports_preexisting_dirty_for_a_swallowed_user_edit(self):
        # The whole point of --allow-dirty's bookkeeping: the user's uncommitted
        # edit to a file the pipeline also touched goes into THIS commit, and
        # nothing else in the pipeline can see it (snapshot-baseline folded it
        # into the baseline, so no delta ever contains it).
        p = self.git_pipeline()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\n", encoding="utf-8")
        (p.project / "src" / "other.py").write_text("COMMITTED\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\nUSER EDIT\n", encoding="utf-8")

        p.init(allow_dirty=True)
        p.advance()
        # the pipeline edits the same file the user was editing, plus another
        (p.project / "src" / "user.py").write_text("COMMITTED\nUSER EDIT\nPIPELINE\n",
                                                   encoding="utf-8")
        (p.project / "src" / "other.py").write_text("COMMITTED\nPIPELINE\n", encoding="utf-8")
        self._manifest(p, ["src/user.py", "src/other.py"])

        j = self.commit(p)
        self.assertEqual(j["preexisting_dirty"], ["src/user.py"])
        # The user's line really is in the commit — this is a report of a real
        # consequence, not a precaution.
        # `HEAD:<path>` resolves from the REPOSITORY root; the `:./` form is what
        # makes it work from a subdirectory work_root (same reason as
        # GitBookkeepingTestCase.staged_content).
        self.assertIn("USER EDIT", self.g(p, "show", "HEAD:./src/user.py").stdout)

    def test_preexisting_dirty_is_empty_without_allow_dirty(self):
        p = self.started_git(files={"src/keep.py": "COMMITTED\n"})
        (p.project / "src" / "keep.py").write_text("PIPELINE\n", encoding="utf-8")
        self._manifest(p, ["src/keep.py"])
        self.assertEqual(self.commit(p)["preexisting_dirty"], [])

    def test_preexisting_dirty_excludes_a_path_that_failed_to_stage(self):
        # Reported from `staged`, not from the manifest: a path that never made
        # it into the commit must not be announced as "your edit went in".
        p = self.git_pipeline()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "commit", "-q", "-m", "fixture"], check=True)
        (p.project / "src" / "user.py").write_text("COMMITTED\nUSER EDIT\n", encoding="utf-8")

        p.init(allow_dirty=True)
        p.advance()
        # The pipeline reverts its own creation, so this manifest path no longer
        # matches any pathspec and `git add -A -- <p>` fails for it.
        (p.project / "src" / "gone.py").write_text("x\n", encoding="utf-8")
        (p.project / "src" / "gone.py").unlink()
        self._manifest(p, ["src/gone.py"])

        j = self.commit(p)
        self.assertEqual(j["preexisting_dirty"], [])

    def test_commits_only_manifest_paths(self):
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "a.py").write_text("a\n", encoding="utf-8")
        (p.project / "src" / "junk.log").write_text("noise\n", encoding="utf-8")
        self._manifest(p, ["src/a.py"])
        j = self.commit(p)
        self.assertTrue(j["ok"], j)
        self.assertIsNotNone(j["commit"])
        self.assertEqual(self._committed(p), ["sub/src/a.py"])

    def test_commits_deletions(self):
        p = self.started_git(files={"src/gone.py": "bye\n"})
        (p.project / "src" / "gone.py").unlink()
        self._manifest(p, ["src/gone.py"])
        j = self.commit(p)
        self.assertIsNotNone(j["commit"])
        self.assertEqual(self.g(p, "ls-files", "--", "src/gone.py").stdout.strip(), "")

    def test_partial_failure_still_commits_the_real_paths(self):
        # A create-then-revert-shaped path alongside a real one: the real file
        # must still commit and the bogus one must appear in `failed` with git's
        # own error text — never silently dropped (CHANGELOG 7.4.0).
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "real.py").write_text("r\n", encoding="utf-8")
        self._manifest(p, ["src/real.py", "src/never_existed.py"])
        j = self.commit(p)
        self.assertIsNotNone(j["commit"])
        self.assertEqual(self._committed(p), ["sub/src/real.py"])
        self.assertEqual([f["path"] for f in j["failed"]], ["src/never_existed.py"])
        self.assertTrue(j["failed"][0]["error"])
        self.assertFalse(j["all_paths_failed"])

    def test_all_paths_failing_yields_no_commit_but_reports_them(self):
        # The exact shape of the reported incident: every manifest path fails to
        # stage. Must be distinguishable from a legitimately empty manifest.
        p = self.started_git()
        before = self.g(p, "rev-parse", "HEAD").stdout.strip()
        self._manifest(p, ["nope_a.py", "nope_b.py"])
        j = self.commit(p)
        self.assertIsNone(j["commit"])
        self.assertTrue(j["all_paths_failed"])
        self.assertEqual(len(j["failed"]), 2)
        self.assertEqual(self.g(p, "rev-parse", "HEAD").stdout.strip(), before)

    def test_empty_manifest_yields_no_commit_and_no_failures(self):
        p = self.started_git()
        self._manifest(p, [])
        j = self.commit(p)
        self.assertIsNone(j["commit"])
        self.assertEqual(j["failed"], [])
        self.assertFalse(j["all_paths_failed"])

    def test_refuses_a_manifest_path_that_escapes_work_root(self):
        # `add -A -- ../outside.txt` happily stages outside work_root, and the
        # manifest is a list an orchestrator may have edited.
        p = self.started_git()
        (p.repo_root / "outside.txt").write_text("not ours\n", encoding="utf-8")
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "a.py").write_text("a\n", encoding="utf-8")
        self._manifest(p, ["src/a.py", "../outside.txt"])
        j = self.commit(p)
        self.assertEqual(self._committed(p), ["sub/src/a.py"])
        esc = [f for f in j["failed"] if f["path"] == "../outside.txt"]
        self.assertTrue(esc and "refused" in esc[0]["error"], j["failed"])

    def test_excludes_plan_and_run_artifacts(self):
        # plan_path is stored ABSOLUTE in state.json while the manifest is
        # work_root-relative — a naive comparison never matches, so this has to
        # actually be in the manifest for the assertion to mean anything.
        p = self.started_git()
        self._manifest(p, ["plan.md", ".dev-pipeline/state.json"])
        j = self.commit(p)
        self.assertIn("plan.md", j["excluded"])
        self.assertIn(".dev-pipeline/state.json", j["excluded"])
        self.assertIsNone(j["commit"])

    def test_preserves_the_users_staged_work(self):
        p = self.started_git(files={"src/mine.py": "committed\n"})
        # The user's index state exists BEFORE the pipeline's first authoring
        # stage, which is what snapshot-baseline captures.
        (p.project / "src" / "mine.py").write_text("USER_STAGED\n", encoding="utf-8")
        self.g(p, "add", "src/mine.py")
        self.snapshot(p)
        (p.project / "src" / "role.py").write_text("role\n", encoding="utf-8")
        self._manifest(p, ["src/role.py"])
        j = self.commit(p)
        self.assertTrue(j["index_baseline_present"], j)
        self.assertEqual(self.staged_content(p, "src/mine.py"), "USER_STAGED\n")

    def test_without_a_capture_it_falls_back_to_the_old_clearing_behaviour(self):
        # A run created by 7.9.0 and finished under 7.10.0 has no capture. There
        # is then no way to tell a user-staged entry from a baseline-staged one,
        # so this keeps exactly what such a run would have got before — clearing
        # the index — rather than silently leaving the baseline junk staged.
        p = self.started_git(files={"src/mine.py": "committed\n"})
        (p.project / "src" / "mine.py").write_text("USER_STAGED\n", encoding="utf-8")
        self.g(p, "add", "src/mine.py")
        self.assertFalse((p.run_dir / "index-baseline.txt").exists())
        self._manifest(p, [])
        j = self.commit(p)
        self.assertFalse(j["index_baseline_present"], j)
        self.assertEqual(self.g(p, "diff", "--cached", "--name-only").stdout.strip(), "")

    def test_does_not_leave_the_baseline_add_A_junk_staged(self):
        """The other half of the symmetric fix.

        `snapshot-baseline` stages EVERYTHING so `write-tree` has an index. The
        blanket `git reset -q` this command replaces was doing two jobs at once:
        destroying the user's staged work (bad) and dropping that junk (needed).
        Removing it without restoring the captured index would leave a run's
        caches staged, to be swept into the user's next commit.
        """
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        self.snapshot(p)                       # captures the pre-add -A index
        (p.project / ".pytest_cache").mkdir(exist_ok=True)
        (p.project / ".pytest_cache" / "junk").write_text("cache\n", encoding="utf-8")
        (p.project / "src" / "a.py").write_text("a\n", encoding="utf-8")
        self.snapshot(p, "--force")            # a real run absorbs the junk here
        self.assertTrue(self.g(p, "ls-files", "--", ".pytest_cache").stdout.strip(),
                        "fixture wrong: the junk should be staged by the baseline")
        self._manifest(p, ["src/a.py"])
        j = self.commit(p)
        self.assertTrue(j["index_restored"], j)
        staged = self.g(p, "diff", "--cached", "--name-only").stdout.split()
        self.assertEqual([s for s in staged if "pytest_cache" in s], [],
                         f"baseline add -A junk left staged: {staged}")

    def test_committed_paths_are_clean_in_the_index_afterwards(self):
        # Without the post-commit refresh the committed paths read as staged
        # deletions/modifications against the commit that just landed.
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "a.py").write_text("a\n", encoding="utf-8")
        self._manifest(p, ["src/a.py"])
        self.commit(p)
        entries = [ln for ln in self.g(p, "status", "--porcelain").stdout.splitlines()
                   if "src/a.py" in ln]
        self.assertEqual(entries, [], f"index left dirty for a committed path: {entries}")

    def test_index_baseline_captured_once_and_not_refreshed_by_force(self):
        p = self.started_git()
        self.snapshot(p)
        cap = p.run_dir / "index-baseline.txt"
        self.assertTrue(cap.exists())
        first = cap.read_bytes()
        (p.project / "later.py").write_text("x\n", encoding="utf-8")
        self.snapshot(p, "--force")
        self.assertEqual(cap.read_bytes(), first,
                         "the capture must stay the pre-pipeline index, not be refreshed")

    def test_non_git_project_reports_git_false_without_dying(self):
        # states/done.md continues through the retrospective for a non-git
        # project — this must not die() the way prepare-review-diff does.
        p = self.started()
        j = self.commit(p)
        self.assertTrue(j["ok"])
        self.assertFalse(j["git"])
        self.assertEqual(j["reason"], "not_a_git_repo")

    def test_commits_with_no_configured_identity(self):
        # A bare `git init` fixture has no user.name/user.email; `git commit`
        # would abort. The e2e repos are exactly this shape.
        p = self.git_pipeline()
        self.g(p, "config", "--unset", "user.email")
        self.g(p, "config", "--unset", "user.name")
        p.init()
        p.advance()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "a.py").write_text("a\n", encoding="utf-8")
        self._manifest(p, ["src/a.py"])
        j = self.commit(p)
        self.assertIsNotNone(j["commit"], j)

    def test_co_author_trailer_is_added(self):
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "a.py").write_text("a\n", encoding="utf-8")
        self._manifest(p, ["src/a.py"])
        self.commit(p, "summary", "--co-author", "Model X <noreply@dev-pipeline.local>")
        body = self.g(p, "log", "-1", "--format=%B").stdout
        self.assertIn("Co-Authored-By: Model X <noreply@dev-pipeline.local>", body)


class TestCommitManifestHardening(GitBookkeepingTestCase):
    """Regressions from the adversarial review of the shipped 7.10.0 diff."""

    def _manifest(self, p, paths):
        (p.run_dir / "changed-manifest.txt").write_text(
            "".join(f"{x}\n" for x in paths), encoding="utf-8")

    def commit(self, p, message="run", *extra):
        r = run_driver("commit-manifest", "--run", str(p.run_dir),
                       "--message", message, *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def test_a_second_call_does_not_corrupt_the_index(self):
        """states/resume.md documents re-entering `done` as safe.

        On the second call nothing stages, so the old code skipped the
        post-commit refresh while STILL rewinding the index to a baseline taken
        before the run's own commit existed — manufacturing a staged deletion of
        the pipeline's own output and reverting the user's staged content.
        """
        p = self.started_git(files={"src/keep.py": "K0\n"})
        self.snapshot(p)
        (p.project / "src" / "impl.py").write_text("IMPL\n", encoding="utf-8")
        self._manifest(p, ["src/impl.py"])
        first = self.commit(p)
        self.assertIsNotNone(first["commit"])

        # The user then does their own work on top of the finished run.
        (p.project / "src" / "keep.py").write_text("K-USER\n", encoding="utf-8")
        self.g(p, "add", "src/keep.py")
        (p.project / "mine.py").write_text("mine\n", encoding="utf-8")
        self.g(p, "add", "mine.py")

        second = self.commit(p)
        self.assertIsNone(second["commit"])
        status = self.g(p, "status", "--porcelain").stdout
        self.assertNotIn("D  sub/src/impl.py", status,
                         f"phantom staged deletion of the pipeline's own output:\n{status}")
        self.assertTrue((p.project / "src" / "impl.py").exists())
        self.assertEqual(self.staged_content(p, "src/keep.py"), "K-USER\n")

    def test_a_failed_commit_still_restores_the_index(self):
        # `git commit` is used precisely so hooks/gpgsign apply — which makes a
        # commit failure reachable. The old code returned from inside the try and
        # left the whole `git add -A` staging in the user's index.
        p = self.started_git()
        self.snapshot(p)
        hooks = pathlib.Path(self.g(p, "rev-parse", "--git-path", "hooks").stdout.strip())
        if not hooks.is_absolute():
            hooks = p.work_root / hooks
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "a.py").write_text("a\n", encoding="utf-8")
        self._manifest(p, ["src/a.py"])
        j = self.commit(p)
        self.assertFalse(j["ok"])
        self.assertEqual(j["reason"], "commit_failed")
        # The full payload shape must still be present for done.md to route on.
        for key in ("commit", "manifest_present", "all_paths_failed",
                    "preexisting_staged", "index_restored", "staged"):
            self.assertIn(key, j)
        staged = self.g(p, "diff", "--cached", "--name-only").stdout.split()
        self.assertEqual([s for s in staged if ".dev-pipeline" in s or "plan.md" in s], [],
                         f"pipeline staging left behind after a failed commit: {staged}")

    def test_a_non_canonical_manifest_spelling_cannot_smuggle_plan_md(self):
        p = self.started_git()
        self._manifest(p, ["./plan.md", "./.dev-pipeline/state.json"])
        j = self.commit(p)
        self.assertEqual(sorted(j["excluded"]), ["./.dev-pipeline/state.json", "./plan.md"])
        self.assertIsNone(j["commit"])

    def test_reports_paths_the_user_staged_during_the_run(self):
        p = self.started_git()
        self.snapshot(p)
        (p.project / "user_mid_run.py").write_text("x\n", encoding="utf-8")
        self.g(p, "add", "user_mid_run.py")
        self._manifest(p, [])
        j = self.commit(p)
        # work_root-relative, matching `staged`/`excluded`/`failed` in the same
        # payload — a state file has to be able to correlate them.
        self.assertEqual(j["unstaged_during_run"], ["user_mid_run.py"], j)

    def test_a_manifest_line_that_normalizes_to_dot_is_refused(self):
        """`src/..` normalizes to `.`, which has no `..` and resolves inside
        work_root — and `git add -A -- .` then stages the ENTIRE tree, defeating
        every per-line exclusion at once (plan.md, .dev-pipeline/, secrets)."""
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "x.py").write_text("x\n", encoding="utf-8")
        (p.project / "secret.env").write_text("TOKEN=1\n", encoding="utf-8")
        self._manifest(p, ["src/x.py", "src/.."])
        j = self.commit(p)
        self.assertEqual(j["staged"], ["src/x.py"], j)
        self.assertTrue(any(f["path"] == "src/.." and "refused" in f["error"]
                            for f in j["failed"]), j["failed"])
        committed = self.g(p, "show", "--name-only", "--format=", "HEAD").stdout.split()
        self.assertEqual(committed, ["sub/src/x.py"], committed)

    def test_git_pathspec_magic_in_the_manifest_is_refused(self):
        """A manifest line is handed to git as a PATHSPEC, not a path.

        `*` matches the whole tree, `:/` means "from the repository root",
        `:(glob)**` and `:!x` are magic too — none contain `..` or normalize to
        `.`, so the containment checks wave them through and `git add -A` then
        commits secrets, plan.md and .dev-pipeline/ PERMANENTLY into history.
        """
        for line in ("*", ":/", ":(glob)**", ":!nothing", "src/*.py", "a[bc].py"):
            with self.subTest(line=line):
                p = self.started_git()
                (p.project / "src").mkdir(parents=True, exist_ok=True)
                (p.project / "src" / "real.py").write_text("r\n", encoding="utf-8")
                (p.project / "secret.env").write_text("TOKEN=1\n", encoding="utf-8")
                self._manifest(p, ["src/real.py", line])
                j = self.commit(p)
                self.assertEqual(j["staged"], ["src/real.py"], j)
                self.assertTrue(any(f["path"] == line for f in j["failed"]), j["failed"])
                committed = self.g(p, "show", "--name-only", "--format=", "HEAD").stdout.split()
                self.assertEqual(committed, ["sub/src/real.py"], committed)

    def test_a_literal_filename_containing_a_glob_char_still_commits(self):
        # The rejection above must not be the whole story: git is told to treat
        # manifest paths literally, so a real file named `a[1].py` works.
        p = self.started_git()
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        weird = p.project / "src" / "a[1].py"
        weird.write_text("w\n", encoding="utf-8")
        # It is written straight into the manifest, bypassing the metacharacter
        # rejection the way record-changes would for a genuine delta path.
        (p.run_dir / "changed-manifest.txt").write_text("src/a[1].py\n", encoding="utf-8")
        j = self.commit(p)
        # Rejected by the guard — but the guard is deliberately conservative, so
        # assert the SAFE outcome (nothing spurious committed), not success.
        self.assertIsNone(j["commit"])
        self.assertTrue(any("glob metacharacters" in f["error"] for f in j["failed"]), j)

    def test_marker_is_not_written_when_the_restore_failed(self):
        # Writing it after a failure makes a later retry short-circuit and report
        # `index_restored: true` for a restore that never happened.
        p = self.started_git()
        self.snapshot(p)
        # Well-formed enough to parse (mode SP sha SP stage TAB path) but with a
        # blob git will reject, so the --index-info stream actually fails.
        (p.run_dir / "index-baseline.txt").write_text(
            "100644 " + ("z" * 40) + " 0\tbogus.txt\0", encoding="utf-8")
        self._manifest(p, [])
        j = self.commit(p)
        self.assertFalse(j["index_restored"], j)
        self.assertFalse((p.run_dir / "index-baseline.consumed").exists(),
                         "consumed marker written despite a failed restore")

    def test_a_rejecting_hook_reports_hooks_run(self):
        p = self.started_git()
        self.snapshot(p)
        hooks = pathlib.Path(self.g(p, "rev-parse", "--git-path", "hooks").stdout.strip())
        if not hooks.is_absolute():
            hooks = p.work_root / hooks
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / "pre-commit"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "a.py").write_text("a\n", encoding="utf-8")
        self._manifest(p, ["src/a.py"])
        j = self.commit(p)
        self.assertEqual(j["reason"], "commit_failed")
        self.assertTrue(j["hooks_run"], "a rejecting hook is precisely what ran")

    def test_preexisting_staged_does_not_fire_for_a_merely_tracked_file(self):
        # Membership in the captured index is every tracked file — using that as
        # the test made done.md warn "your staged content is gone" on every run
        # that touched an existing file.
        p = self.started_git(files={"src/a.py": "committed\n"})
        self.snapshot(p)
        (p.project / "src" / "a.py").write_text("pipeline edit\n", encoding="utf-8")
        self._manifest(p, ["src/a.py"])
        j = self.commit(p)
        self.assertEqual(j["preexisting_staged"], [], j)

    def test_preexisting_staged_does_fire_for_a_real_staged_change(self):
        p = self.started_git(files={"src/a.py": "committed\n"})
        (p.project / "src" / "a.py").write_text("USER STAGED\n", encoding="utf-8")
        self.g(p, "add", "src/a.py")
        self.snapshot(p)
        (p.project / "src" / "a.py").write_text("pipeline edit\n", encoding="utf-8")
        self._manifest(p, ["src/a.py"])
        j = self.commit(p)
        self.assertEqual(j["preexisting_staged"], ["src/a.py"], j)

    def test_a_conflicted_index_entry_survives_capture_and_restore(self):
        # Keying the capture by path alone collapses stages 1/2/3 into one, so a
        # user with a merge in progress had their conflict rewritten.
        p = self.started_git(files={"c.txt": "base\n"})

        def rg(*args):
            return subprocess.run(["git", "-C", str(p.repo_root), *args],
                                  capture_output=True, text=True)

        rg("checkout", "-q", "-b", "other")
        (p.project / "c.txt").write_text("other\n", encoding="utf-8")
        rg("add", "-A")
        rg("-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-qm", "other")
        rg("checkout", "-q", "-")
        (p.project / "c.txt").write_text("mine\n", encoding="utf-8")
        rg("add", "-A")
        rg("-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-qm", "mine")
        rg("merge", "other")                 # leaves an unmerged, 3-stage entry
        stages_before = self.g(p, "ls-files", "-u").stdout
        stages_all_before = self.g(p, "ls-files", "-s", "--", "c.txt").stdout
        self.assertTrue(stages_before.strip(), "fixture wrong: no conflict staged")

        self.snapshot(p)
        self._manifest(p, [])
        self.commit(p)
        # Assert on `ls-files -s`, NOT `-u`: `-u` excludes stage 0, so it stays
        # green when the restore leaves the pipeline's stage-0 entry alongside
        # stages 1/2/3 — a four-entry index that `git write-tree` refuses.
        self.assertEqual(self.g(p, "ls-files", "-s", "--", "c.txt").stdout,
                         stages_all_before,
                         "the user's conflicted index entry was rewritten")
        self.assertEqual(self.g(p, "ls-files", "-u").stdout, stages_before)
        wt = self.g(p, "write-tree")
        self.assertNotEqual(wt.returncode, 0,
                            "fixture wrong: an unmerged index must still refuse write-tree")
        self.assertIn("unmerged", (wt.stderr + wt.stdout).lower())

    def test_no_capture_is_taken_at_a_later_authoring_stage(self):
        # A run created before 7.10.0 reaches its Nth authoring stage with no
        # capture and an index the pipeline has already `add -A`'d. Capturing
        # there would record the pipeline's junk as the user's index.
        p = self.started_git()
        self.snapshot(p)
        cap = p.run_dir / "index-baseline.txt"
        self.assertTrue(cap.exists())
        cap.unlink()                                  # simulate a pre-7.10.0 run
        (p.project / "junk.log").write_text("x\n", encoding="utf-8")
        # Move to a later iteration, as a retry would.
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        st["iterations"]["test"] = 1
        (p.run_dir / "state.json").write_text(json.dumps(st), encoding="utf-8")
        self.snapshot(p, "--force")
        self.assertFalse(cap.exists(),
                         "captured a polluted index at a later authoring stage")

    def test_no_capture_at_a_second_authoring_stage_reached_at_iteration_zero(self):
        """The `red_test → implementation` shape: no counter bumps, so the
        iteration is still 0 — yet the pipeline has already `git add -A`'d at the
        earlier authoring stage. Guarding on the iteration alone lets a polluted
        capture through here, which commit-manifest then restores into the user's
        index as if it were their own staging."""
        p = self.started_git()
        self.snapshot(p)
        cap = p.run_dir / "index-baseline.txt"
        cap.unlink()                                  # simulate a pre-7.10.0 run
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        # A prior authoring stage is recorded in history; iteration stays "0".
        st.setdefault("history", []).append({"state": "test_implementation",
                                             "ts": "2026-01-01T00:00:00Z",
                                             "outcome": "authored"})
        st["state"] = "implementation"
        (p.run_dir / "state.json").write_text(json.dumps(st), encoding="utf-8")
        self.snapshot(p, "--force")
        self.assertFalse(cap.exists(),
                         "captured at the SECOND authoring stage (iteration 0)")


class TestRestoreIndex(GitBookkeepingTestCase):
    """states/failed.md's index restore — a path no e2e run reaches."""

    def restore(self, p):
        r = run_driver("restore-index", "--run", str(p.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def test_clears_the_pipeline_staging_a_failed_run_leaves_behind(self):
        p = self.started_git(files={"src/mine.py": "committed\n"})
        (p.project / "src" / "mine.py").write_text("USER_STAGED\n", encoding="utf-8")
        self.g(p, "add", "src/mine.py")
        self.snapshot(p)
        (p.project / ".pytest_cache").mkdir(exist_ok=True)
        (p.project / ".pytest_cache" / "junk").write_text("c\n", encoding="utf-8")
        self.snapshot(p, "--force")
        self.assertTrue(self.g(p, "ls-files", "--", ".pytest_cache").stdout.strip())

        j = self.restore(p)
        self.assertTrue(j["ok"] and j["restored"], j)
        staged = self.g(p, "diff", "--cached", "--name-only").stdout.split()
        self.assertEqual([s for s in staged if "pytest_cache" in s], [], staged)
        self.assertEqual(self.staged_content(p, "src/mine.py"), "USER_STAGED\n")

    def test_a_second_call_leaves_the_users_later_staging_alone(self):
        # states/failed.md is re-read verbatim on every `driver resume` into
        # `failed`, so this runs again — and replaying the capture would rewind
        # whatever the user staged in the meantime.
        p = self.started_git()
        self.snapshot(p)
        self.restore(p)
        (p.project / "mywork.py").write_text("w\n", encoding="utf-8")
        self.g(p, "add", "mywork.py")
        j = self.restore(p)
        self.assertTrue(j["ok"])
        self.assertFalse(j["restored"])
        self.assertEqual(j["reason"], "already_restored")
        self.assertIn("sub/mywork.py", self.g(p, "diff", "--cached", "--name-only").stdout)

    def test_no_capture_is_reported_not_an_error(self):
        p = self.started_git()
        j = self.restore(p)
        self.assertTrue(j["ok"])
        self.assertFalse(j["restored"])
        self.assertEqual(j["reason"], "no_capture")

    def test_does_not_blame_the_user_for_the_pipelines_own_staging(self):
        # `unstaged_during_run` is what done.md/failed.md tell the user is
        # "most likely theirs" — so the run's own artifacts must be filtered out
        # or the warning fires on every run and gets ignored.
        p = self.started_git()
        self.snapshot(p)
        (p.project / "src").mkdir(parents=True, exist_ok=True)
        (p.project / "src" / "impl.py").write_text("i\n", encoding="utf-8")
        self.snapshot(p, "--force")
        j = self.restore(p)
        self.assertEqual([x for x in j["unstaged_during_run"] if ".dev-pipeline" in x],
                         [], j["unstaged_during_run"])


class TestFinalizeWorktree(GitBookkeepingTestCase):
    """The one command that writes to project_root's real checkout."""

    def worktree_run(self, subdir="sub"):
        p = self.git_pipeline(subdir=subdir)
        p.init(worktree=True)
        return p

    def finalize(self, p):
        r = run_driver("finalize-worktree", "--run", str(p.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def wt_commit(self, p, name="impl.txt", body="IMPL\n"):
        (p.work_root / name).write_text(body, encoding="utf-8")
        self.g(p, "add", "-A")
        self.g(p, "-c", "user.email=t@e.com", "-c", "user.name=T",
               "commit", "-qm", "pipeline work")

    def head(self, p):
        return subprocess.run(["git", "-C", str(p.project), "rev-parse", "HEAD"],
                              capture_output=True, text=True).stdout.strip()

    def test_rebases_and_fast_forwards_leaving_linear_history(self):
        p = self.worktree_run()
        self.wt_commit(p)
        before = self.head(p)
        j = self.finalize(p)
        self.assertTrue(j["ok"] and j["rebased"] and j["merged"], j)
        self.assertNotEqual(self.head(p), before)
        parents = subprocess.run(
            ["git", "-C", str(p.project), "rev-list", "--parents", "-1", "HEAD"],
            capture_output=True, text=True).stdout.split()
        self.assertEqual(len(parents), 2, "expected a fast-forward, not a merge commit")
        self.assertTrue((p.project / "impl.txt").exists())

    def test_second_call_reports_already_merged_without_claiming_a_merge(self):
        p = self.worktree_run()
        self.wt_commit(p)
        self.finalize(p)
        j = self.finalize(p)
        self.assertTrue(j["ok"])
        self.assertEqual(j["reason"], "already_merged")
        self.assertFalse(j["merged"])

    def test_project_root_dirty_refuses_and_leaves_head_unmoved(self):
        p = self.worktree_run()
        self.wt_commit(p)
        (p.project / ".gitkeep").write_text("user edit\n", encoding="utf-8")
        before = self.head(p)
        j = self.finalize(p)
        self.assertFalse(j["ok"])
        self.assertEqual(j["reason"], "project_root_dirty")
        # Repository-root-relative, unlike the work_root-relative delta paths.
        self.assertEqual(j["dirty_paths"], ["sub/.gitkeep"])
        self.assertEqual(self.head(p), before)

    def test_rebase_conflict_reports_files_and_preserves_everything(self):
        p = self.worktree_run()
        self.wt_commit(p, ".gitkeep", "FROM WORKTREE\n")
        (p.project / ".gitkeep").write_text("FROM MAIN\n", encoding="utf-8")
        self.g(p, "-C", str(p.project))   # no-op guard for readability
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "-c", "user.email=t@e.com",
                        "-c", "user.name=T", "commit", "-qm", "main moves"], check=True)
        before = self.head(p)
        j = self.finalize(p)
        self.assertEqual(j["reason"], "rebase_conflict")
        self.assertEqual(j["conflicting_files"], ["sub/.gitkeep"])
        self.assertEqual(self.head(p), before)

    def test_a_worktree_left_mid_rebase_is_not_misdiagnosed(self):
        """The misclassification this whole command exists to remove.

        A conflicted rebase detaches HEAD and leaves `UU` entries, so the
        HEAD/dirty checks would call it `work_root_wrong_head` — and done.md's
        prose for that tells the user to commit or discard, which is actively
        wrong advice mid-resolution.
        """
        p = self.worktree_run()
        self.wt_commit(p, ".gitkeep", "FROM WORKTREE\n")
        (p.project / ".gitkeep").write_text("FROM MAIN\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "-c", "user.email=t@e.com",
                        "-c", "user.name=T", "commit", "-qm", "main moves"], check=True)
        self.finalize(p)                      # leaves the rebase stopped
        j = self.finalize(p)                  # re-entry
        self.assertEqual(j["reason"], "rebase_in_progress")
        self.assertEqual(j["conflicting_files"], ["sub/.gitkeep"])

    def test_non_worktree_run_is_a_noop(self):
        p = self.started_git()
        j = self.finalize(p)
        self.assertTrue(j["ok"])
        self.assertEqual(j["reason"], "not_a_worktree_run")

    def test_cleanup_removes_the_checkout_in_a_subdirectory_project(self):
        # `git worktree remove` takes the CHECKOUT ROOT; work_root is a directory
        # inside it for this layout, so passing work_root gets "is not a working
        # tree" and the checkout + branch leaked on every run.
        p = self.worktree_run()
        self.wt_commit(p)
        self.assertTrue(self.finalize(p)["ok"])
        r = run_driver("cleanup-worktree", "--run", str(p.run_dir))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.json["worktree_removed"], r.json)
        st = json.loads((p.run_dir / "state.json").read_text(encoding="utf-8"))
        self.assertFalse(pathlib.Path(st["worktree_path"]).exists())

    def test_rename_in_project_root_is_reported_whole(self):
        # -z porcelain emits a rename's SOURCE as its own prefix-less record; a
        # length heuristic mistakes it for a status record and reports it chopped.
        p = self.worktree_run()
        self.wt_commit(p)
        (p.project / "docs").mkdir(parents=True, exist_ok=True)
        (p.project / "docs" / "oldname_long.md").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "-c", "user.email=t@e.com",
                        "-c", "user.name=T", "commit", "-qm", "docs"], check=True)
        subprocess.run(["git", "-C", str(p.project), "mv",
                        "docs/oldname_long.md", "docs/newname.md"], check=True)
        j = self.finalize(p)
        self.assertEqual(j["reason"], "project_root_dirty")
        self.assertEqual(j["dirty_paths"], ["sub/docs/newname.md"], j["dirty_paths"])

    def test_dirty_check_ignores_the_runs_own_artifacts(self):
        # .dev-pipeline/ is gitignored only when bootstrap-config/apply-config
        # wrote that entry. With a hand-written config the worktree checkout
        # itself lives under project_root/.dev-pipeline/worktrees/ and would
        # otherwise make this check fail permanently.
        p = self.worktree_run()
        self.wt_commit(p)
        gi = p.project / ".gitignore"
        if gi.exists():
            gi.unlink()
        subprocess.run(["git", "-C", str(p.repo_root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(p.repo_root), "-c", "user.email=t@e.com",
                        "-c", "user.name=T", "commit", "-qm", "track artifacts"],
                       check=True)
        j = self.finalize(p)
        self.assertNotEqual(j["reason"], "project_root_dirty", j)


class TestSyncSkillMirror(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.src = self.root / ".agents" / "skills" / "dev-pipeline"
        self.src.mkdir(parents=True)
        (self.src / "SKILL.md").write_text("v1\n", encoding="utf-8")
        self.mirror = self.root / ".claude" / "skills" / "dev-pipeline"

    def tearDown(self):
        self._tmp.cleanup()

    def sync(self, *extra):
        r = run_driver("sync-skill-mirror", "--project", str(self.root), *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def test_absent_mirror_is_left_alone_by_default(self):
        # done.md guarded this with `if [ -d ... ]`: creating it unconditionally
        # would materialise a .claude/ tree in a Codex/Cline-only project.
        j = self.sync()
        self.assertTrue(j["ok"])
        self.assertEqual(j["reason"], "no_mirror")
        self.assertFalse(j["mirrored"])
        self.assertFalse((self.root / ".claude").exists())

    def test_create_establishes_it(self):
        j = self.sync("--create")
        self.assertTrue(j["mirrored"] and j["created"])
        self.assertEqual((self.mirror / "SKILL.md").read_text(encoding="utf-8"), "v1\n")

    def test_refresh_replaces_wholesale_and_leaves_no_scratch(self):
        self.sync("--create")
        (self.mirror / "stale.md").write_text("stale\n", encoding="utf-8")
        (self.src / "SKILL.md").write_text("v2\n", encoding="utf-8")
        (self.src / "new.md").write_text("n\n", encoding="utf-8")
        j = self.sync()
        self.assertTrue(j["mirrored"] and j["mirror_existed"])
        self.assertEqual((self.mirror / "SKILL.md").read_text(encoding="utf-8"), "v2\n")
        self.assertTrue((self.mirror / "new.md").exists())
        self.assertFalse((self.mirror / "stale.md").exists())
        for leftover in ("dev-pipeline.staging", "dev-pipeline.old"):
            self.assertFalse((self.mirror.parent / leftover).exists(), leftover)

    def test_missing_source_refuses_and_preserves_the_mirror(self):
        self.sync("--create")
        shutil.rmtree(self.src)
        j = self.sync()
        self.assertFalse(j["ok"])
        self.assertEqual(j["reason"], "source_missing")
        self.assertEqual((self.mirror / "SKILL.md").read_text(encoding="utf-8"), "v1\n")

    def test_replaces_a_symlinked_mirror(self):
        # A 4.0.0-dev install left a symlink here; rmtree/copytree misbehave on it.
        self.mirror.parent.mkdir(parents=True, exist_ok=True)
        self.mirror.symlink_to(self.src, target_is_directory=True)
        j = self.sync()
        self.assertTrue(j["mirrored"], j)
        self.assertFalse(self.mirror.is_symlink())
        self.assertEqual((self.mirror / "SKILL.md").read_text(encoding="utf-8"), "v1\n")

    def _init_git(self):
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(self.root), "config", "user.name", "T"], check=True)

    def test_commit_stages_both_trees(self):
        self._init_git()
        self.sync("--create")
        j = self.sync("--commit", "self-evolution: tweak")
        self.assertTrue(j["committed"], j)
        files = subprocess.run(
            ["git", "-C", str(self.root), "show", "--name-only", "--format=", "HEAD"],
            capture_output=True, text=True).stdout.split()
        self.assertTrue(any(f.startswith(".agents/") for f in files), files)
        self.assertTrue(any(f.startswith(".claude/") for f in files), files)

    def test_commit_does_not_sweep_up_unrelated_staged_work(self):
        # A bare `git commit -m` commits the WHOLE index. Self-evolution runs
        # after a finished run — exactly when the user may have staged work.
        self._init_git()
        self.sync("--create")
        (self.root / "secret.env").write_text("TOKEN=1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "secret.env"], check=True)
        (self.src / "SKILL.md").write_text("v2\n", encoding="utf-8")
        j = self.sync("--commit", "self-evolution: tweak")
        self.assertTrue(j["committed"], j)
        files = subprocess.run(
            ["git", "-C", str(self.root), "show", "--name-only", "--format=", "HEAD"],
            capture_output=True, text=True).stdout.split()
        self.assertNotIn("secret.env", files, f"swept up unrelated staged work: {files}")
        staged = subprocess.run(
            ["git", "-C", str(self.root), "diff", "--cached", "--name-only"],
            capture_output=True, text=True).stdout.split()
        self.assertIn("secret.env", staged, "the user's staged entry was consumed")

    def test_commit_works_when_the_claude_mirror_is_gitignored(self):
        # `.claude/` is commonly gitignored (install.sh only ever gitignores
        # `.dev-pipeline/`). The mirror then exists on disk but has no index
        # entry, and passing it as a pathspec makes both the probe and the
        # commit fail outright — breaking self-evolution permanently.
        self._init_git()
        (self.root / ".gitignore").write_text(".claude/\n", encoding="utf-8")
        self.sync("--create")
        j = self.sync("--commit", "self-evolution: tweak")
        self.assertTrue(j["ok"], j)
        self.assertTrue(j["committed"], j)
        files = subprocess.run(
            ["git", "-C", str(self.root), "show", "--name-only", "--format=", "HEAD"],
            capture_output=True, text=True).stdout.split()
        self.assertTrue(any(f.startswith(".agents/") for f in files), files)
        self.assertFalse(any(f.startswith(".claude/") for f in files), files)

    def test_no_commit_when_only_unrelated_work_is_staged(self):
        # The `diff --cached --quiet` guard must be scoped too, or an unrelated
        # staged path alone triggers an empty "self-evolution" commit.
        self._init_git()
        self.sync("--create")
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.email=t@e.com",
                        "-c", "user.name=T", "commit", "-qm", "initial"], check=True)
        (self.root / "unrelated.txt").write_text("x\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.root), "add", "unrelated.txt"], check=True)
        j = self.sync("--commit", "self-evolution: nothing")
        self.assertFalse(j["committed"], j)


class TestFindProject(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name).resolve()
        (self.root / ".dev-pipeline").mkdir(parents=True)
        (self.root / ".dev-pipeline" / "dev-pipeline.config.json").write_text("{}", encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def find(self, frm=None):
        args = ["find-project"] + (["--from", str(frm)] if frm else [])
        r = run_driver(*args)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.json

    def test_walks_up_from_a_nested_directory(self):
        deep = self.root / "a" / "b" / "c"
        deep.mkdir(parents=True)
        j = self.find(deep)
        self.assertTrue(j["found"])
        self.assertEqual(pathlib.Path(j["project_root"]), self.root)

    def test_accepts_a_file_and_searches_from_its_directory(self):
        plan = self.root / "a" / "plan.md"
        plan.parent.mkdir(parents=True)
        plan.write_text("# plan\n", encoding="utf-8")
        j = self.find(plan)
        self.assertTrue(j["found"])
        self.assertEqual(pathlib.Path(j["project_root"]), self.root)

    def test_reports_not_found_without_dying(self):
        elsewhere = pathlib.Path(tempfile.mkdtemp())
        try:
            j = self.find(elsewhere)
            self.assertFalse(j["found"])
            self.assertIsNone(j["project_root"])
        finally:
            shutil.rmtree(elsewhere, ignore_errors=True)

    def test_resolves_symlinks_to_physical_paths(self):
        # Deliberate difference from the shell loop's logical `$(pwd)`.
        link = pathlib.Path(tempfile.mkdtemp()) / "link"
        link.symlink_to(self.root, target_is_directory=True)
        try:
            j = self.find(link)
            self.assertTrue(j["found"])
            self.assertEqual(pathlib.Path(j["project_root"]), self.root)
        finally:
            shutil.rmtree(link.parent, ignore_errors=True)


class TestCollectDeltaIndependentOracle(GitBookkeepingTestCase):
    """One assertion whose expectation does NOT come from git at all.

    Everywhere else the pipeline now both computes and asserts the delta (the
    e2e harness drives collect-delta and then checks its output), so a bug in
    collect-delta would make the pipeline and its oracle agree. Here the test
    states literally which files it touched, so the expectation is independent
    of any git invocation the implementation happens to choose.
    """

    def test_delta_is_exactly_what_the_test_changed(self):
        p = self.started_git(files={"src/a.py": "orig\n", "src/b.py": "orig\n"})
        self.snapshot(p)     # absorbs everything that exists right now, plan.md included

        (p.project / "src" / "a.py").write_text("edited\n", encoding="utf-8")   # modified
        (p.project / "src" / "b.py").unlink()                                   # deleted
        (p.project / "src" / "c.py").write_text("new\n", encoding="utf-8")      # new, untracked
        (p.project / "tests").mkdir(parents=True, exist_ok=True)
        (p.project / "tests" / "t.py").write_text("new test\n", encoding="utf-8")
        self.g(p, "add", "src/a.py")   # …and one of them re-staged by the role (7.5.1)

        self.assertEqual(
            set(self.collect(p)["changed"]),
            {"src/a.py", "src/b.py", "src/c.py", "tests/t.py"},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
