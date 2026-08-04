# dev-pipeline — usage

`SKILL.md` [Step 1] reads and prints this file when `--help` is passed. It lives
outside `SKILL.md` because it is needed on exactly one invocation path, and
`SKILL.md` is loaded on every one.

```
dev-pipeline — turn a goal into a plan and run the (TDD) test → implement → review loop

Usage:
  /dev-pipeline --request "<what to build>" [--auto-run] [--worktree] [--allow-dirty]
  /dev-pipeline --plan <path-to-plan.md>    [--auto-run] [--worktree] [--allow-dirty]
  /dev-pipeline --update-config [<path-to-plan.md>]
  /dev-pipeline --plan-review <path-to-plan.md>
  /dev-pipeline --resume [<run_dir>]
  /dev-pipeline --help

Parameters:
  --request "<goal>"        Build plan.md spec conversationally (planner), then run.
  --plan <path>             Run an existing plan.md (a pure spec body).
  --update-config [<plan>]  Recommend + write config.json (plan optional), then stop.
  --plan-review <path>      Standalone adversarial review of a plan.md; reports and stops.
                            Never runs automatically; does not create a run or edit the plan.
  --resume [<run_dir>]      Continue an interrupted run (default .dev-pipeline/latest).
  --auto-run                Skip the post-plan approval gate; run end-to-end.
  --worktree                Isolate this run in a git worktree + branch; auto-merged on done.
  --allow-dirty             Start despite uncommitted changes to tracked files. Any such
                            file the pipeline also edits is committed with the run's
                            changes; `done` lists the overlap as preexisting_dirty.
  --help                    Show this message.

Workflow (TDD, default):
  0. planning (--request only)  Planner writes plan.md spec; you approve it
  1. init                 Validate config + contract, snapshot config, write contract.md
  2. test_implementation  Test author writes tests from the contract
  3. red_test             Tester proves the tests FAIL before any code exists
  4. implementation       Implementor agent writes code
  5. test                 Tester runs build / install / test (exact commands from config)
  6. review               Reviewer runner (order from config.runners.reviewer)
  7. done                 Commit, retrospective feedback, optional self-evolution
  failed                  Stops on exhausted iterations or environment error
With driver.tdd_mode=false the test_implementation and red_test states are skipped.

Prerequisites:
  - .dev-pipeline/dev-pipeline.config.json — created automatically on first run.
    Config (runners + instructions + gate keys) is set by --update-config, which
    --plan/--request auto-run when the config is incomplete.
  - Start with a clean working tree — enforced: init refuses uncommitted changes
    to tracked files, and only --allow-dirty overrides it

Installation:
  bash /path/to/dev-pipeline/install.sh /path/to/project
```
