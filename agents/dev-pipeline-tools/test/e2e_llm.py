#!/usr/bin/env python3
"""Real-LLM end-to-end harness (manual, on-demand — NOT part of the unittest suite).

Runs a full pipeline through the SAME `e2e_lib.run_pipeline_to_done` engine as
`test_e2e.py`, but with **real LLM CLI runners** (`claude` by default, `gemini`
when `DP_E2E_LLM_CLI=gemini`). It confirms that real LLM runner outputs flow
through the whole run (init -> ... -> done) and pass the driver's validation — a
smoke test, not a determinism check. It costs tokens, is non-deterministic, and
needs a CLI on PATH, so it is gated and never collected by `unittest` (no
`test_` prefix).

Note: this is a *headless mechanical orchestrator* + real runners. It does NOT
validate the SKILL's own prose orchestration — that is what a host LLM
(e.g. a subagent) following SKILL.md verifies.

Every gate below exits 0 ("skipped"), so CI can invoke this unconditionally and
have it degrade to a no-op when the CLI or its API key is absent.

Usage:
    DP_E2E_LLM=1 python3 agents/dev-pipeline-tools/test/e2e_llm.py [tdd|notdd|both]
    DP_E2E_LLM=1 DP_E2E_LLM_CLI=gemini python3 .../e2e_llm.py notdd

Environment:
    DP_E2E_LLM        must be set (any truthy value) — the cost gate
    DP_E2E_LLM_CLI    claude (default) | gemini
    DP_E2E_LLM_MODEL  override the model passed to the CLI
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

import e2e_lib
from test_driver import DRIVER

EXAMPLE = pathlib.Path(DRIVER).parent / "config.example.json"

# config.example.json ships runners as the 'unconfigured' sentinel (the user picks
# them via --update-config), so this real-LLM harness defines the concrete runners
# it needs inline. One builder per CLI; see RUNNERS.md for the same templates and
# their verification status.


def claude_runners(model):
    """claude has a native separate-system-prompt flag, so no concatenation."""
    def cmd(tools, redirect=""):
        return ("cat {user_file} | claude -p --model " + model +
                " --append-system-prompt-file {system_file} --allowedTools " + tools + redirect)
    return {
        "implementor":      [{"type": "bash", "command": cmd("Read Edit Write Bash")}],
        "test_implementor": [{"type": "bash", "command": cmd("Read Edit Write")}],
        "tester":   [{"type": "bash", "command": cmd("Read Bash", " > {output_file}"), "normalizer": "default"}],
        "reviewer": [{"type": "bash", "command": cmd("Read Grep Glob", " > {output_file}"), "normalizer": "default"}],
    }


def gemini_runners(model):
    """gemini has no --append-system-prompt-file, so it uses the same
    prompt-concatenation convention as codex/cline (RUNNERS.md).

    `--approval-mode` is per-role, not all-or-nothing: `yolo` auto-approves every
    tool, `plan` is the CLI's own read-only mode. The reviewer gets `plan` — it
    only reads. The tester keeps `yolo` because it must actually run the build and
    test commands.

    `--skip-trust` is mandatory headlessly: without it the CLI refuses to run in a
    directory nobody has interactively trusted, exiting 55 — the same class of
    trap as codex's `--skip-git-repo-check`.
    """
    prompt = r'''"$(printf '# System Prompt\n\n'; cat {system_file}; printf '\n\n# User Prompt\n\n'; cat {user_file})"'''

    def cmd(approval, redirect=""):
        # `< /dev/null` for the same reason codex needs it: a headless run must
        # not block on a CLI that reads stdin when it isn't closed.
        return ("gemini --model " + model + " --approval-mode " + approval +
                " --skip-trust -p " + prompt + " < /dev/null" + redirect)

    return {
        "implementor":      [{"type": "bash", "command": cmd("yolo")}],
        "test_implementor": [{"type": "bash", "command": cmd("yolo")}],
        "tester":   [{"type": "bash", "command": cmd("yolo", " > {output_file}"), "normalizer": "default"}],
        "reviewer": [{"type": "bash", "command": cmd("plan", " > {output_file}"), "normalizer": "default"}],
    }


# binary that must be on PATH; API key env vars (any one suffices; empty = the CLI
# carries its own auth, e.g. a `claude` login); default model.
CLIS = {
    "claude": {"binary": "claude", "keys": (), "model": "sonnet", "runners": claude_runners},
    "gemini": {"binary": "gemini", "keys": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
               "model": "gemini-2.5-flash", "runners": gemini_runners},
}

SRC_INIT = ""
TEST_SEED = '''import unittest
from src.mathutil import is_prime


class TestIsPrime(unittest.TestCase):
    def test_small_primes(self):
        self.assertTrue(is_prime(2)); self.assertTrue(is_prime(3))

    def test_non_primes(self):
        for n in (0, 1, -5, 4, 9):
            self.assertFalse(is_prime(n))

    def test_larger(self):
        self.assertTrue(is_prime(97)); self.assertFalse(is_prime(100))


if __name__ == "__main__":
    unittest.main()
'''

PLAN_BODY = """# Plan: implement is_prime

## Requirements
- R1. Implement `is_prime(n: int) -> bool` in `src/mathutil.py` (stdlib only).

## Acceptance Criteria
- [ ] AC1. `is_prime(2)` and `is_prime(3)` are True.
- [ ] AC2. `is_prime(0)`, `is_prime(1)`, negatives, and composites (4, 9, 100) are False.
- [ ] AC3. `is_prime(97)` is True.

## Interface
`is_prime(n: int) -> bool` in `src/mathutil.py` — True iff n is a prime number.

## File Layout
```
src/mathutil.py   # NEW — is_prime()
tests/            # unittest test_*.py
```
"""


def _git(proj, *args):
    subprocess.run(["git", "-C", str(proj), *args], check=True,
                   capture_output=True, text=True, env=e2e_lib.GIT_ENV)


def _setup(root, tdd, runners):
    proj = root / ("proj-tdd" if tdd else "proj-notdd")
    (proj / "src").mkdir(parents=True)
    (proj / "tests").mkdir(parents=True)
    (proj / "src" / "__init__.py").write_text(SRC_INIT)
    (proj / "tests" / "__init__.py").write_text(SRC_INIT)
    (proj / "README.md").write_text("# e2e-llm target\n")
    (proj / ".gitignore").write_text(".dev-pipeline/\n__pycache__/\n*.pyc\n")
    if not tdd:  # legacy flow has no test author — seed the tests
        (proj / "tests" / "test_math.py").write_text(TEST_SEED)

    cfg = json.loads(EXAMPLE.read_text())
    cfg["runners"] = json.loads(json.dumps(runners))  # real LLM CLI runners
    cfg["driver"]["tdd_mode"] = tdd
    cfg["driver"]["run_self_evolution"] = False
    cfg["llm"]["implementor"]["design_instruction"] = (
        "Implement production code in src/mathutil.py, stdlib only. Production code only.")
    cfg["llm"]["test_implementor"]["focus"] = "One meaningful unittest per acceptance criterion."
    cfg["llm"]["test_implementor"]["framework_instruction"] = (
        "stdlib unittest under tests/, files test_*.py, import `from src.mathutil import is_prime`.")
    cfg["llm"]["test_implementor"]["test_paths"] = ["tests/**"]
    cfg["llm"]["tester"]["build_instruction"] = "no build step"
    cfg["llm"]["tester"]["install_instruction"] = "no install step"
    cfg["llm"]["tester"]["test_instruction"] = "python3 -m unittest discover -s tests -t . -p 'test_*.py' -q"
    cfg["llm"]["reviewer"]["focus"] = "Adversarially verify is_prime correctness and edge handling."

    (proj / ".dev-pipeline").mkdir()
    cfg_path = proj / ".dev-pipeline" / "dev-pipeline.config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2))
    plan = proj / "plan.md"
    plan.write_text(PLAN_BODY)

    _git(proj, "init", "-q")
    _git(proj, "add", "-A")
    _git(proj, "-c", "user.email=e2e@x", "-c", "user.name=e2e", "commit", "-q", "-m", "baseline")
    return proj, plan, cfg_path


def _run_one(root, tdd, runners, cli):
    label = "TDD" if tdd else "no-TDD"
    print(f"\n===== real-LLM e2e: {label} ({cli}) =====")
    proj, plan, cfg = _setup(root, tdd, runners)
    try:
        s = e2e_lib.run_pipeline_to_done(
            project_root=proj, driver_path=DRIVER, plan_path=plan,
            config_path=cfg, tdd_mode=tdd)
    except Exception as e:  # PipelineError or a malformed echo — report, don't crash
        print(f"  FAILED ({type(e).__name__}): {e}")
        return False
    ok = s["final_state"] == "done"
    print(f"  final_state : {s['final_state']}")
    print(f"  trace       : {' -> '.join(s['trace'])}")
    print(f"  iterations  : {s['iterations']}")
    print(f"  review diff had new file: {s['review_diff_had_new_file']}")
    print(f"  commit      : {s['commit']}")
    if tdd:
        print(f"  boundary    : {[ (b['role'], b['ok']) for b in s['boundary'] ]}")
    print(f"  {'OK' if ok else 'NOT done'} (run_dir={s['run_dir']})")
    return ok


def main(argv):
    cli = os.environ.get("DP_E2E_LLM_CLI", "claude").lower()
    spec = CLIS.get(cli)
    if spec is None:
        print(f"error: DP_E2E_LLM_CLI={cli!r} — choose one of {', '.join(sorted(CLIS))}")
        return 2
    mode = (argv[1] if len(argv) > 1 else "tdd").lower()
    modes = {"tdd": [True], "notdd": [False], "both": [True, False]}.get(mode)
    if modes is None:
        print(f"usage: {argv[0]} [tdd|notdd|both]")
        return 2

    # Three gates, all exiting 0 so an unconfigured CI job is a clean no-op.
    if not os.environ.get("DP_E2E_LLM"):
        print("Skipped: set DP_E2E_LLM=1 to run the real-LLM harness (costs tokens).")
        return 0
    if shutil.which(spec["binary"]) is None:
        print(f"Skipped: `{spec['binary']}` CLI not on PATH.")
        return 0
    if spec["keys"] and not any(os.environ.get(k) for k in spec["keys"]):
        print(f"Skipped: none of {', '.join(spec['keys'])} is set for the {cli} CLI.")
        return 0

    model = os.environ.get("DP_E2E_LLM_MODEL") or spec["model"]
    runners = spec["runners"](model)
    print(f"CLI={cli} model={model} mode={mode}")
    d = tempfile.mkdtemp(prefix="dp-e2e-llm-")
    results = [_run_one(pathlib.Path(d), tdd, runners, cli) for tdd in modes]
    ok = all(results)
    if ok:
        shutil.rmtree(d, ignore_errors=True)
    else:
        print(f"\n(kept scratch dir for inspection: {d})")
    print(f"\n===== {'ALL OK' if ok else 'SOME FAILED'} =====")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
