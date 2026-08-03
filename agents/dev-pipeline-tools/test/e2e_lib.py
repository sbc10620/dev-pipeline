"""Shared end-to-end orchestration engine for the dev-pipeline harnesses.

This module encodes, in code, what the SKILL + `states/*.md` do when a host
LLM drives a run: it loops `driver advance`, runs the role for each landed
state via `driver run-stage`, computes the git delta, enforces the boundary,
records the manifest, builds the reviewer's change diff, and makes the
manifest-scoped `done` commit. It is **runner-agnostic** — the caller supplies
a project whose `config.runners.*` are either dummy bash commands
(`test_e2e.py`, deterministic, no LLM) or real `claude` commands
(`e2e_llm.py`). Only the runners differ; this flow is shared (DRY).

It intentionally MIRRORS `states/*.md`; if those step commands change, update
this file to match (see: implementation.md / test_implementation.md / red_test.md
/ test.md / review.md / done.md). It does NOT validate the SKILL prose itself
(a host LLM following SKILL.md does that) — only the driver + this copy of the
git choreography.
"""
import json
import os
import pathlib
import subprocess

# Run git with the developer's global/system config neutralized, so a machine
# with commit.gpgsign / core.hooksPath doesn't break the harness commits.
GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


class PipelineError(RuntimeError):
    """Raised when a stage fails to produce a valid result or the run halts."""


ROLE_BY_DIRECTIVE = {
    "run_test_implementor": "test_implementor",
    "run_implementor": "implementor",
    "run_tester": "tester",
    "run_reviewer": "reviewer",
}
# The check-boundary role name differs from the runner role name.
BOUNDARY_ROLE = {"test_implementor": "test_implementation", "implementor": "implementation"}


def _run(cmd, cwd=None, env=None):
    return subprocess.run(cmd, capture_output=True, text=True,
                          cwd=str(cwd) if cwd else None, env=env)


def _driver(driver_path, *args):
    """Run a driver subcommand; return (proc, parsed_json_or_None)."""
    proc = _run(["python3", str(driver_path), *args])
    parsed = None
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except json.JSONDecodeError:
            parsed = None
    return proc, parsed


def _git(proj, *args):
    return _run(["git", "-C", str(proj), *args], env=GIT_ENV)


def _manifest_paths(run_dir):
    m = pathlib.Path(run_dir) / "changed-manifest.txt"
    if not m.exists():
        return []
    return [ln.strip() for ln in m.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _write_review_diff(driver_path, run_dir, changes_diff):
    """review.md Step 1, now a single driver call (7.9.0). The intent-to-add /
    diff / index-restore choreography this used to reimplement lives in
    `driver prepare-review-diff`, so the harness drives the same code the
    orchestrator does instead of a parallel copy of it."""
    proc, j = _driver(driver_path, "prepare-review-diff", "--run", run_dir,
                      "--out", str(changes_diff))
    if proc.returncode != 0 or not j:
        raise PipelineError(f"prepare-review-diff failed: {proc.stdout}\n{proc.stderr}")
    if not j.get("index_restored"):
        raise PipelineError(f"prepare-review-diff left the index modified: {j}")
    return pathlib.Path(changes_diff).read_text(encoding="utf-8")


def _done_commit(driver_path, run_dir):
    """states/done.md Step 1, now a single driver call (7.10.0). The manifest-scoped
    staging / plan.md + .dev-pipeline exclusion / index handling this used to
    reimplement lives in `driver commit-manifest`, so the harness drives the same
    code the orchestrator does. Returns (commit_sha_or_None, failures)."""
    proc, j = _driver(driver_path, "commit-manifest", "--run", run_dir,
                      "--message", "dev-pipeline e2e run",
                      "--co-author", "dp-e2e <noreply@dev-pipeline.local>")
    if proc.returncode != 0 or not j or not j.get("ok"):
        raise PipelineError(f"commit-manifest failed: {proc.stdout}\n{proc.stderr}")
    return j.get("commit"), [(f["path"], f["error"]) for f in j.get("failed", [])]


def _run_stage(driver_path, run_dir, role, iter_dir):
    si = str(pathlib.Path(iter_dir) / "stage-input.json")
    proc, j = _driver(driver_path, "run-stage", "--run", run_dir, "--role", role, "--stage-input", si)
    if not (j and j.get("ok")):
        raise PipelineError(f"run-stage {role} failed: {proc.stdout}\n{proc.stderr}")
    return j


def _diff_paths(diff_text):
    """The set of file paths present in a unified diff (from its `+++ b/<path>`
    lines) — used to prove new files actually reached the reviewer's diff."""
    out = set()
    for ln in diff_text.splitlines():
        if ln.startswith("+++ b/"):
            out.add(ln[len("+++ b/"):])
    return out


def _finalize_worktree(driver_path, run_dir):
    """states/done.md Step 2: rebase the run's branch onto its base, fast-forward
    it into project_root, then tear the worktree down. Returns the two commands'
    JSON. Only reached for a --worktree run; for a normal run finalize-worktree
    reports `not_a_worktree_run` and cleanup-worktree no-ops."""
    fproc, fj = _driver(driver_path, "finalize-worktree", "--run", run_dir)
    if fproc.returncode != 0 or not fj:
        raise PipelineError(f"finalize-worktree failed: {fproc.stdout}\n{fproc.stderr}")
    if not fj.get("ok"):
        raise PipelineError(f"finalize-worktree refused ({fj.get('reason')}): {fj.get('message')}")
    cproc, cj = _driver(driver_path, "cleanup-worktree", "--run", run_dir)
    if cproc.returncode != 0 or not cj:
        raise PipelineError(f"cleanup-worktree failed: {cproc.stdout}\n{cproc.stderr}")
    return fj, cj


def run_pipeline_to_done(project_root, driver_path, plan_path, config_path,
                         tdd_mode, max_steps=40, worktree=False):
    """Drive a run from init to done/failed, mirroring the SKILL. Returns a
    summary dict. Raises PipelineError on a stage failure.

    `worktree=True` adds `--worktree` to init and runs done.md Step 2 at the end,
    so `finalize-worktree`/`cleanup-worktree` are exercised in a real pipeline
    flow rather than only in unit tests — the gap the `worktree_path` bug
    (a leaked checkout on every subdirectory-project run) lived in."""
    proj = pathlib.Path(project_root)
    driver_path = pathlib.Path(driver_path)

    args = ["init", "--plan", str(plan_path), "--config", str(config_path), "--project", str(proj)]
    if worktree:
        args.append("--worktree")
    iproc, init = _driver(driver_path, *args)
    if not init:
        raise PipelineError(f"init failed: {iproc.stdout}\n{iproc.stderr}")
    run_dir = init["run_dir"]
    # Under --worktree every role edits, and every bookkeeping command operates
    # on, the isolated checkout — not project_root. The driver resolves this from
    # the run itself, so the harness only needs it for its own assertions.
    work_root = pathlib.Path(init.get("work_root") or proj)

    trace = ["init"]
    boundary = []
    review_diff_paths = []
    review_diff_had_new_file = None
    state = "init"

    for _ in range(max_steps):
        aproc, adv = _driver(driver_path, "advance", "--run", run_dir)
        if not adv:
            raise PipelineError(f"advance failed: {aproc.stdout}\n{aproc.stderr}")
        state = adv["next_state"]
        trace.append(state)
        if state in ("done", "failed"):
            break

        # Use the frozen tdd_mode the driver echoes, never the caller's flag
        # (the repo's single-channel rule — see AGENTS.md determinism section).
        state_tdd = adv.get("tdd_mode", tdd_mode)
        role = ROLE_BY_DIRECTIVE.get(adv.get("directive"))
        iter_dir = adv.get("iter_dir")

        if role in ("test_implementor", "implementor"):
            # Step 1: stage the baseline and snapshot it as a tree object.
            sproc, sj = _driver(driver_path, "snapshot-baseline", "--run", run_dir)
            if sproc.returncode != 0 or not sj or not sj.get("ok"):
                raise PipelineError(f"snapshot-baseline failed: {sproc.stdout}\n{sproc.stderr}")

            _run_stage(driver_path, run_dir, role, iter_dir)

            changed_file = pathlib.Path(iter_dir) / "changed-paths.txt"

            def _current_delta():
                """Step 4's delta, computed by the driver. The harness no longer
                reimplements the baseline validation / tree-vs-index choice /
                untracked union — it drives the same command the state files
                do, so a bug there can no longer pass here (7.9.0)."""
                cproc, cj = _driver(driver_path, "collect-delta", "--run", run_dir,
                                    "--out", str(changed_file))
                if cproc.returncode != 0 or not cj:
                    raise PipelineError(f"collect-delta failed: {cproc.stdout}\n{cproc.stderr}")
                return cj["changed"]

            delta = _current_delta()

            if state_tdd:                                # boundary check is TDD-only
                bproc, bj = _driver(driver_path, "check-boundary", "--run", run_dir,
                                    "--role", BOUNDARY_ROLE[role], "--changed-file", str(changed_file))
                ok = bool(bj and bj.get("ok"))
                if not ok and bj and bj.get("reason") in ("touched_tests", "out_of_bounds"):
                    # The state files' revert-and-retry: repair-boundary reverts
                    # each violating path (existence-check based, never a blind
                    # checkout-or-delete), then the role runs once more and the
                    # delta/boundary are recomputed. `no_match` is deliberately
                    # NOT in the tuple above — repair-boundary refuses it, and so
                    # do the state files.
                    rbproc, rbj = _driver(driver_path, "repair-boundary", "--run", run_dir,
                                          "--role", BOUNDARY_ROLE[role],
                                          "--changed-file", str(changed_file))
                    if rbproc.returncode != 0 or not rbj or not rbj.get("ok"):
                        raise PipelineError(f"repair-boundary failed: {rbproc.stdout}\n{rbproc.stderr}")
                    _run_stage(driver_path, run_dir, role, iter_dir)
                    delta = _current_delta()
                    bproc, bj = _driver(driver_path, "check-boundary", "--run", run_dir,
                                        "--role", BOUNDARY_ROLE[role], "--changed-file", str(changed_file))
                    ok = bool(bj and bj.get("ok"))
                boundary.append({"role": role, "ok": ok, "changed": delta})
                if not ok:
                    raise PipelineError(f"boundary {role} failed: {bproc.stdout}")
            rproc, _ = _driver(driver_path, "record-changes", "--run", run_dir, "--changed-file", str(changed_file))
            if rproc.returncode != 0:
                raise PipelineError(f"record-changes failed: {rproc.stdout}\n{rproc.stderr}")

        elif role == "tester":
            _run_stage(driver_path, run_dir, "tester", iter_dir)

        elif role == "reviewer":
            diff_text = _write_review_diff(driver_path, run_dir, adv["changes_diff"])
            review_diff_paths = sorted(_diff_paths(diff_text))
            review_diff_had_new_file = "new file" in diff_text
            _run_stage(driver_path, run_dir, "reviewer", iter_dir)
    else:
        raise PipelineError(f"exceeded {max_steps} steps without terminating (trace={trace})")

    commit, stage_failures = _done_commit(driver_path, run_dir) if state == "done" else (None, [])
    finalize, cleanup = (None, None)
    if state == "done" and worktree:
        finalize, cleanup = _finalize_worktree(driver_path, run_dir)
    _, st = _driver(driver_path, "status", "--run", run_dir)
    return {
        "final_state": state,
        "trace": trace,
        "run_dir": run_dir,
        "work_root": str(work_root),
        "iterations": (st or {}).get("iterations"),
        "boundary": boundary,
        "review_diff_paths": review_diff_paths,
        "review_diff_had_new_file": review_diff_had_new_file,
        "commit": commit,
        "stage_failures": stage_failures,
        "finalize": finalize,
        "cleanup": cleanup,
    }
