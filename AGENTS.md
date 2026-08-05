# AGENTS.md

This file provides guidance to AI coding agents (Claude Code, Codex, Cline, …) when working with code in this repository. **`AGENTS.md` is the single source of truth**; `CLAUDE.md` (Claude Code) is a symlink to it, and Codex and Cline read `AGENTS.md` directly.

## Driver CLI

The driver is the only executable component. No build step required — Python 3 standard library only (Python ≥ 3.9).

```bash
# Seed a project's config from the template (runners left "unconfigured")
python3 agents/dev-pipeline-tools/driver.py bootstrap-config --project <project>

# Merge a values file into config.json (the --update-config write path): deep-merges
# a {driver?,llm?,runners?} subset, validates the merged result, writes atomically,
# seeds from the template if absent; re-runnable (config only ever changes here)
python3 agents/dev-pipeline-tools/driver.py apply-config --config <project>/.dev-pipeline/dev-pipeline.config.json --values-file <path>

# Validate a project's config before running (optionally with a plan body to check;
# also emits advisory plan-body warnings — see "The planner + --update-config" below)
python3 agents/dev-pipeline-tools/driver.py validate-config --config <project>/.dev-pipeline/dev-pipeline.config.json [--plan plan.md]

# Check state of a running pipeline
python3 agents/dev-pipeline-tools/driver.py status --run <project>/.dev-pipeline/latest

# (7.11.0) Report where a run spent its prompt bytes — per-stage assembled prompt and
# runner-log sizes, attempts.md/contract/manifest sizes, and the transition count (the
# orchestrator-side proxy, since every transition costs a state-file read). A runner's
# own token spend is a separate process and is not visible here; this measures what the
# driver writes and captures, so a cost change can be checked against a before/after run
# instead of argued about. Each row carries `role` (which role ran) and `stage` (the
# artifact prefix); they differ only where two states share a role AND an iteration dir,
# as red_test and test do (8.1.0 — before that the second overwrote the first's prompts
# and runner log, and one row silently stood for two stages).
python3 agents/dev-pipeline-tools/driver.py stats --run <run_dir>

# Create a run from a plan.md (the whole plan body is the contract — no config header)
python3 agents/dev-pipeline-tools/driver.py init --plan plan.md --config <project>/.dev-pipeline/dev-pipeline.config.json --project <project>

# (8.0.0) init REFUSES a project_root subtree with uncommitted changes to tracked files
# (see "Clean-tree gate" below). --allow-dirty overrides it and records the dirty set
# into <run_dir>/dirty-at-start.txt so `done` can name the overlap.
python3 agents/dev-pipeline-tools/driver.py init --plan plan.md --config <project>/.dev-pipeline/dev-pipeline.config.json --project <project> --allow-dirty

# Same, but isolate the run in a fresh git worktree + branch (work_root != project)
# instead of editing project's own working tree; requires project to be a git repo
# with an existing commit
python3 agents/dev-pipeline-tools/driver.py init --plan plan.md --config <project>/.dev-pipeline/dev-pipeline.config.json --project <project> --worktree

# Manually advance state (normally called by the SKILL, not the user)
python3 agents/dev-pipeline-tools/driver.py advance --run <run_dir>

# Re-emit the current state's landing echo to continue an INTERRUPTED run (no new
# init, no redone stages); replays <run_dir>/last-advance.json (written every advance).
# Optionally carry the prior session's task summary into the resume output as
# task_summary (7.1.0) — surfaced to the resuming orchestrator only (never a role's
# prompt), not persisted, so a bare resume is unchanged.
python3 agents/dev-pipeline-tools/driver.py resume --run <run_dir> [--summary <text> | --summary-file <path>]

# Tear down a --worktree run's checkout + branch (idempotent; no-op for a non-worktree
# run); normally called by states/done.md after a successful merge, or by hand after
# states/failed.md preserves a worktree for debugging
python3 agents/dev-pipeline-tools/driver.py cleanup-worktree --run <run_dir>

# Run a role via its configured bash runner (assemble prompt, run LLM CLI, validate)
python3 agents/dev-pipeline-tools/driver.py run-stage --run <run_dir> --role implementor --stage-input <iter_dir>/stage-input.json

# (main-session/subagent runners) validate a json result the SKILL executed itself
# (rejects if the role isn't actually configured as main-session/subagent — see
# "Result provenance" below)
python3 agents/dev-pipeline-tools/driver.py finalize-stage --run <run_dir> --role tester --stage-input <iter_dir>/stage-input.json

# Validate a standalone result JSON against its schema (manual/debug tool only —
# the normal flow gets this for free from run-stage/finalize-stage). --type picks
# the schema: test|review, or implementor|test_implementor (both the shared
# implementor-result schema, for a file role's status JSON), or plan_review
python3 agents/dev-pipeline-tools/driver.py validate-result --type <test|review|implementor|test_implementor|plan_review> --file <path>

# Standalone, on-demand adversarial review of a plan.md (the SKILL surfaces this as
# `/dev-pipeline --plan-review <plan.md>`, see states/plan_review.md). NOT a pipeline
# stage: no run_dir is created, plan.md is never modified, and this never chains into
# init. Requires runners.plan_reviewer to be configured — unlike every other role
# this one is opt-in and never affects config_complete. The reviewer's focus is a
# PER-PLAN value (7.8.0): pass it with --focus-file/--focus (states/plan_review.md
# §Step 2 drafts it per invocation); it is snapshotted into the review dir and never
# written to config.json. A config-side llm.plan_reviewer.focus is an optional fallback.
python3 agents/dev-pipeline-tools/driver.py review-plan --plan plan.md --config <project>/.dev-pipeline/dev-pipeline.config.json [--focus-file <path> | --focus <text>]

# Migrate an old config's runners to the 'unconfigured' sentinel (also drops a removed
# role like the pre-5.0.0 spec_author); reconfigure afterwards with --update-config
python3 agents/dev-pipeline-tools/driver.py migrate-config --config <project>/.dev-pipeline/dev-pipeline.config.json

# (TDD) deterministically check a role only touched files it is allowed to. Prefer
# --changed-file <path> (one path per line, e.g. `git diff --name-only ... > path`)
# over --changed for a multi-path list — piping a delta through a shell variable
# and re-expanding it unquoted is shell-dialect-dependent (bash and zsh disagree
# on whether that word-splits) and a real incident collapsed one into a single
# corrupted manifest line this way (7.4.0); a redirect-to-file never has that risk.
python3 agents/dev-pipeline-tools/driver.py check-boundary --run <run_dir> --role implementation --changed src/a.py tests/t.py
python3 agents/dev-pipeline-tools/driver.py check-boundary --run <run_dir> --role implementation --changed-file <path>

# Accumulate pipeline-produced files into the commit/review manifest (dedup, excludes
# .dev-pipeline/); same --changed-file guidance as check-boundary above
python3 agents/dev-pipeline-tools/driver.py record-changes --run <run_dir> --changed src/a.py src/b.py
python3 agents/dev-pipeline-tools/driver.py record-changes --run <run_dir> --changed-file <path>

# (7.11.0) The three above, in ONE call — what every authoring state actually does:
# collect-delta → check-boundary → record-changes, reported as one JSON
# ({delta, boundary, recorded, warnings, next_action}). Each was a separate orchestrator
# turn taking nothing but --run plus a path the driver had just written itself, and a
# turn re-bills the whole conversation. Records only when the boundary passed, so the
# manifest only ever sees a post-repair delta; `next_action` is `advance`, `repair`
# (out_of_bounds/touched_tests) or `stop` (no_match). Deliberately never chains into
# repair-boundary — that command deletes files, and the caller decides.
python3 agents/dev-pipeline-tools/driver.py finish-authoring --run <run_dir> --role <implementation|test_implementation>

# (7.9.0) The authoring/review git bookkeeping, owned by the driver instead of by
# shell recipes in states/*.md. See "Change manifest" below for what each guarantees.

# Stage + snapshot the authoring baseline as a tree object. Re-running for the same
# (state, iteration) is a SUCCESSFUL no-op (reason: already_snapshotted), not an error
# — only states/resume.md re-baselines at the same key, with --force.
python3 agents/dev-pipeline-tools/driver.py snapshot-baseline --run <run_dir> [--force]

# Compute this turn's delta (tracked-vs-baseline-tree + untracked) into a file, one
# path per line. --subtract-manifest drops paths already recorded (states/resume.md,
# which must also pass --out so the authoring state's own delta doesn't overwrite it).
python3 agents/dev-pipeline-tools/driver.py collect-delta --run <run_dir> [--out <path>] [--subtract-manifest]

# (TDD) Revert a role's boundary violations. Refuses outright on `no_match` (where
# `violating` is the role's ENTIRE output, not a violation set) and on any path that
# is not safely inside work_root; deletes only on a CONFIRMED absence from the
# baseline tree, never because a `checkout` failed.
python3 agents/dev-pipeline-tools/driver.py repair-boundary --run <run_dir> --role implementation [--changed-file <path>]

# Write the reviewer's change diff (manifest-scoped, new files surfaced with a
# per-path `add -N`), restoring the pre-existing index entries afterwards.
# (8.0.0) Emitted `--relative`, i.e. work_root-relative — the same namespace as
# the manifest and `test_paths`. Load-bearing: the reviewer quotes these paths in
# its findings and `cmd_advance` matches them against `test_paths` to pick which
# role fixes each one, so a repo-root-relative header sends a TEST finding to the
# implementor, which cannot edit tests — the run then exhausts its review budget
# and reaches `failed` instead of `done`.
python3 agents/dev-pipeline-tools/driver.py prepare-review-diff --run <run_dir> [--out <path>]

# (7.10.0) The `done` state's git work, likewise driver-owned.

# Commit ONLY the manifest's paths, through a TEMPORARY index — the user's own
# index is never staged into, and the index snapshot-baseline captured is
# restored afterwards. Uses `git commit` (hooks, commit.gpgsign, identity and the
# reflog subject all behave normally), not commit-tree.
python3 agents/dev-pipeline-tools/driver.py commit-manifest --run <run_dir> --message "<summary>" [--co-author "<model> <noreply@dev-pipeline.local>"]

# Rebase a --worktree run's branch onto its base and fast-forward it back into
# project_root. Performs and CLASSIFIES; states/done.md decides what a failure
# means from the returned `reason`. Stops at the first failure, preserving
# everything. Reported paths are REPOSITORY-root-relative (see below).
python3 agents/dev-pipeline-tools/driver.py finalize-worktree --run <run_dir>

# Re-sync .agents/skills/dev-pipeline into the .claude/ copy Claude Code loads.
# Refreshes only where a mirror already exists unless --create is passed.
python3 agents/dev-pipeline-tools/driver.py sync-skill-mirror --project <project> [--create] [--commit "<summary>"]

# Walk up for a project's .dev-pipeline/dev-pipeline.config.json (SKILL Step 0).
python3 agents/dev-pipeline-tools/driver.py find-project [--from <dir>]

# Put the user's index back without committing (states/failed.md). commit-manifest
# does this on the `done` path; a failed run never commits, so without it the
# authoring stages' `git add -A` staging would be left behind — and the NEXT run's
# capture would then record the pipeline's own junk as "the user's index".
python3 agents/dev-pipeline-tools/driver.py restore-index --run <run_dir>

# Print version
python3 agents/dev-pipeline-tools/driver.py --version

# Full usage
python3 agents/dev-pipeline-tools/driver.py --help
```

## Versioning

- **Single source of truth:** `__version__` in `agents/dev-pipeline-tools/driver.py`. SemVer.
- `install.sh` and `state.json` (`dev_pipeline_version`) **read** this value — never hardcode the version elsewhere.
- To cut a release: bump `__version__`, add a `CHANGELOG.md` section, commit, then `git tag -a <version>`.
- An installed copy self-reports with `python3 .agents/skills/dev-pipeline/driver.py --version` (the install is a copy, so this is how you tell a stale install from the current source).
- MAJOR bump when an existing install would break (e.g. the 1.1.0 config relocation from project root into `.dev-pipeline/`, or the 2.0.0 TDD-by-default flow change).

## Architecture

This repo is a **provider-neutral agent plugin** — it installs a skill (with its role prompts) into a target project's `.agents/skills/` directory (the open Agent Skills standard, read natively by Codex, Gemini CLI, Cursor, …) and adds per-host entry points for the hosts that don't read that standard yet (a real copy under `.claude/skills/` for Claude Code, a workflow pointer under `.clinerules/workflows/` for Cline).

### Execution model

```
User: /dev-pipeline --request "<goal>" [--auto-run]  |  --plan plan.md  |  --update-config [<plan>]
         │
         ▼
  SKILL.md (thin orchestrator, main session) — reads states/<state>.md per transition
         │
         ├─ (--update-config, or the config gate when config is incomplete)
         │    states/update_config.md → recommend runners + llm.* + driver gate keys
         │    CONVERSATIONALLY → user approves → driver apply-config writes config.json
         │
         ├─ (--request) states/planning.md → follow dp-planner.md CONVERSATIONALLY
         │    └─ writes one plan.md (pure spec body — no config header), user approves
         │
         ├─ python3 driver.py init / advance / check-boundary / record-changes
         │    └─ init snapshots config.json into config.snapshot.json + writes the
         │       contract (the whole plan body); all transitions decided HERE
         │
         └─ python3 driver.py run-stage --role <role>   (one per stage)
              └─ driver assembles the prompt (dp-<role>.md + stage-input.json), then
                 per config.runners.<role>: RUNS a bash command (claude/codex/…) and
                 validates, OR HANDS OFF (main-session/subagent) for the SKILL to run
                 + finalize-stage. Execution mode & LLM are chosen entirely by config;
                 the orchestrator and the .md files never name an LLM (3.0.0).
```

The **planner** and the **`--update-config`** flow are the roles that run in the host session (conversationally), not through `run-stage`; every other role is a headless runner. Everything downstream of `init` reads a single artifact — the plan body, `<run_dir>/contract.md` — as the contract (there is no `spec.md`, and no config header as of 6.0.0).

### State machine (`driver.py`)

TDD flow (default, `driver.tdd_mode: true`):
`init → test_implementation → red_test → implementation → test → review → done | failed`

Legacy flow (`tdd_mode: false`):
`init → implementation → test → review → done | failed`

TDD is opt-out: `driver.tdd_mode` (config, default true; set via `--update-config`) is the single source. The `--tdd`/`--no-tdd` flags were removed in 5.0.0. The value is frozen once into `state.tdd_mode` at init; `state.red_phase` tracks whether the one-time RED gate is still pending — it is resolved by a genuine RED confirmation (`red_test` fails). Choosing TDD vs non-TDD is a **plan-time** decision (7.0.0): the planner classifies the work and recommends `driver.tdd_mode` — TDD for genuinely-new behavior whose test fails first, non-TDD for regression/maintenance/existing-behavior work (there is no in-flow "these tests target existing behavior, skip RED" escape any more).

Key transition rules:
- `init` validates the config AND the plan body's required sections **before creating the run** (a rejected plan leaves nothing on disk), snapshots `config.json`, writes `<run_dir>/contract.md`, then → `test_implementation` when tdd_mode, else → `implementation`
- `test_implementation` → `red_test` while `red_phase` (unconditionally — the test author's mandatory-since-6.6.0 result is read only for the die-on-missing guard; routing does not depend on its content). A red-phase authoring pass is always a genuinely-new feature whose tests must prove RED first: as of 7.0.0 there is no in-flow "skip RED" path (`red_expected` was removed — existing-behavior work is a plan-time non-TDD decision). Else (not `red_phase`, a test-repair pass) it reads the same mandatory result and routes by `blocked_on`: `status:"blocked"` + `blocked_on:"implementation"` → `implementation` (6.8.0 — the test author verified its tests correct and says the production code is the gap; symmetric to the implementor's `blocked_on:"tests"` reroute below, and like it takes **no** counter bump, staying bounded by the `implementation → test_implementation` edge), every other result (`implemented`, or `blocked` with `contract`/`tests`) → `test`
- `red_test` reuses `dp-tester` but inverts the meaning: a **failing** run = RED confirmed → `implementation` (and `red_phase` flips to false). A **passing** run = RED not confirmed (the tests are vacuous — existing-behavior work is a non-TDD run as of 7.0.0, so a passing red_test in a TDD run means weak/non-asserting tests) → re-author, incrementing `iterations.test_implementation`; `failure_type: environment` re-runs the RED verification while `iterations.environment` budget remains (echoing `red_phase_context` again so the retry classifies a missing symbol as `code`), then halts.
- `implementation` reads the (since 6.6.0, mandatory and pre-validated) `implementor-result.json`; on `status:"blocked"` + `blocked_on:"tests"` in TDD it routes to `test_implementation` (incrementing `iterations.test_implementation`) instead, so the test author gets a chance to fix its own tests rather than the run exhausting `test`'s retry budget against tests the implementor believes are wrong; otherwise it moves to `test`
- `test` fail with `failure_type: environment` → re-runs the SAME stage while `iterations.environment` < `max.environment` (`driver.max_environment_iteration`, default 1), else `failed(halt_reason=environment)`. **A re-run budget, not a repair budget** (8.1.0): no role is dispatched and the `test` counter is untouched, so a transient failure cannot consume the budget reserved for real defects. `0` restores the pre-8.1.0 halt-on-first behavior, which is also what a run created by an older driver falls back to. `failure_type: code` → back to `implementation`, increments `test` counter. Flakiness is no longer `environment` at all as of 8.1.0 — `dp-tester.md` classifies a race condition / order dependence / self-bound port as `code`, since it lives in the project's own code or tests and so belongs to a role that can fix it; `environment` now means the machine cannot run the stage properly (missing third-party dependency, toolchain, network, permissions)
- `review` gate is controlled by `driver.review_block_severity` (default: critical+high findings block; `null` for verdict-based). On failure under TDD the driver tags **each** blocking finding with the `owner` that can fix it — `test_implementation` when its path matches `test_paths`, else `implementation` — and routes by where they point: any test-file finding → `test_implementation` (the implementor cannot edit tests); production-only → `implementation`. The tag is computed once and reused for both the routing decision and the `owner` field each finding carries into the role's prompt, so a role handed findings it cannot act on can tell which are its own (both role prompts carry the matching rule). **When a round raises both kinds, the production findings are not deferred to the next reviewer** (8.1.0): they are parked in `state.pending_review_findings` and handed to the implementor on the way out of `test_implementation`, making the round `review → test_implementation → implementation → test → review` instead of spending a second review iteration — and a second tester run — waiting for the next reviewer to reword findings this one already wrote. They arrive in full (body and recommendation), not as the title-only summary `attempts.md` carries. No counter is bumped (the `red_confirmed → implementation` idiom), and **the list is cleared as it is consumed** — that clearing is the whole bound: the implementor may bounce straight back with `blocked_on:"tests"`, and a pending list that survived would re-trigger the handoff forever. Both the tagging and the parking are **TDD-only**: a legacy run has no test author to be walled off from, `test_paths` is not a required key there, and `test_implementation` is unreachable, so an `owner` would imply a role split that does not exist and anything parked could never be consumed. Non-TDD routing is unchanged. **That match is a string comparison against a path an LLM wrote, so both sides must be in the same namespace** (8.0.0): `test_paths` is `work_root`-relative, `prepare-review-diff` now emits `--relative` so the reviewer reads paths in that namespace, and `cmd_advance` additionally runs each finding's `file` through `_normalize_finding_path` — `--relative` fixes what the *driver* emits, but the field is written by an LLM, which is a separate problem. That helper handles `./x`, the `a/`/`b/` unified-diff header markers (quoting the header verbatim is the obvious reading of "copy the path from the diff"), an absolutized path, and the repository-root spelling; every transform is guarded by an existence probe, so a real `a/` directory — or `<repo>/sub` containing its own `sub/`, the `backend/backend/` layout — is not mangled in the other direction. Over-stripping is exactly as unrecoverable as under-stripping: it sends the finding to the test author, whose `tests/**` boundary does not cover `sub/tests/…` either. Getting it wrong is unrecoverable rather than merely noisy: a misrouted test finding lands on the role the boundary guard forbids from fixing it, so it survives every remaining review iteration and the run ends in `failed`.
- Counters (`iterations.test`, `iterations.review`, `iterations.test_implementation`, `iterations.environment`) are independent and never reset within a run. **Every one of them feeds `get_iter_path`'s sum**, `environment` included — an environment retry re-enters the same state, so without it the retry would land in the directory the failed attempt already wrote and destroy its prompts and runner log. The off-by-one is intentional and unchanged: `max_X_iteration = N` permits N+1 attempts (`> max` check for test/review/test_implementation; `environment` reaches the same N+1 via a `>=` check against its own counter, since it decides before incrementing rather than after). `iterations.test_implementation` is shared by two distinct triggers — a red-phase vacuous-test re-author (`red_not_confirmed`) and an implementor's `blocked_on:"tests"` reroute from `implementation` — both are "retry authoring the tests" in spirit, but a run that has already spent most of the budget on one has less left for the other.
- Role boundary: `driver check-boundary --role <test_implementation|implementation> --changed <files>` deterministically verifies the test author only touched `test_paths` and the implementor never did (glob matcher owned by the driver; `**` = any depth, `*` = within a segment).

All new keys are read with `.get(default)` so a run/config created by an older driver resumes on the legacy path without crashing. `driver.py` outputs a single JSON object on stdout for every subcommand. All state is stored in `<run_dir>/state.json`.

### Runner abstraction + the LLM ↔ .md separation (first principle, 3.0.0)

Every **headless** LLM role (`test_implementor`, `implementor`, `tester`, `reviewer`) runs through one mechanism: `driver run-stage --role <role>`. (The `planner` is the exception — it runs conversationally in the host session; see below.) `plan_reviewer` also runs through this mechanism (it is a "json" category role just like tester/reviewer), but it is not a **pipeline stage**: `driver review-plan` is the only entry point that drives it, standalone and on demand (`--plan-review`), with no `run_dir`/state-machine participation — see "Config requirements" below and `states/plan_review.md`. Three layers, strictly separated:

- **Role prose** (`agents/skills/dev-pipeline/agents/dp-*.md`) — *LLM-agnostic* behavior only. It must contain **no** model name, CLI flag, `--allowedTools`, "final message", or frontmatter `model:`/`tools:` (frontmatter is stripped at assembly). It describes *what* the role does.
- **`config.runners.<role>`** — an ordered array whose entries are one of three **execution modes** (per role; the array must be homogeneous — cross-mode fallback is not supported): `{type:"bash", command, normalizer?, timeout?}` (a concrete CLI invocation like `claude -p …` / `codex exec …` / `cline …` with the role's tool envelope — the driver runs it; see `RUNNERS.md` for verified command templates per role × CLI). `timeout` is optional and **unbounded when unset** (no default cap) — set it explicitly to opt into a hard per-runner timeout; `{type:"main-session", normalizer?}` (the host LLM runs the role itself, after compacting); `{type:"subagent", model?, normalizer?}` (the host spawns a subagent with the assembled prompt injected — no host-specific agent file, so it stays LLM-free). **The only place a runner names an LLM / picks an execution mode.** Bash runners are tried front-to-back (next is used only when one fails to *produce* a result — non-zero exit / timeout / invalid output after one error-fed retry — not when the content is bad; that is the iteration loop).
- **`driver run-stage`** — always assembles `(system = dp-<role>.md, user = stage-input.json inputs)` and persists them, then executes/validates per the runner's mode:
  - **Bash runner.** Substitutes placeholders (`{system_file}` `{user_file}` `{output_file}` `{project_root}` …, shell-quoted) and runs it with `cwd=work_root`. (The `{project_root}` *placeholder name* is unchanged for existing `RUNNERS.md` templates, but its substituted value is `work_root` — the isolated worktree checkout under `--worktree`.) Capped by the runner's `timeout` only if one is set (unbounded otherwise); combined stdout+stderr streams live to `<work_dir>/<role>-runner.log` (6.2.0) so the SKILL/user can observe a long-running CLI mid-execution. The stem is the **artifact prefix**, normally the role but the STATE where two states share a role and an iteration dir (8.1.0): `red_test` and `test` both run `tester`, and `run-stage` truncates the log fresh per call, so GREEN used to destroy RED's prompts and log — the only record of why the RED verification behaved as it did. `red_test` therefore writes `red_test-{system,user}.txt`/`red_test-runner.log`; every other stage is unchanged, and the emitted `log_file` is authoritative. **The SKILL runs a bash runner in the foreground and waits (7.8.0)** — the live log is for the *user* to `tail -f`, not for the orchestrator to poll; backgrounding + periodic checking (the pre-7.8.0 default) costs one orchestrator turn per check and is now the documented exception, for an explicit user request or a suspected hang.
  - **Validation by category (6.6.0: `category` and `schema` are independent axes in `ROLE_META`).** `category` drives boundary/manifest handling; `schema` drives JSON-result validation.
    - **json roles** (tester/reviewer, `category:"json"`): result written to `{output_file}` → `normalizer` (`default` = tolerant, the default / `passthrough` = strict) → schema. On success, `run-stage`'s (and `finalize-stage`'s) emitted JSON for these two roles ALSO carries an `orchestrator_reminder` advisory string (7.5.0) — a plain-text nudge for the orchestrator not to hand-fix a failing result itself instead of calling `driver advance`. It is deliberately **not** part of the `driver advance` echo (which `build_stage_input` copies into a role's own `stage-input.json`/prompt, see below) — it rides only on this success payload, which is never persisted into a stage input, so it can never reach a role's own prompt.
    - **file roles** (implementor/test_implementor, `category:"file"`): now ALSO carry a `schema` (`implementor-result`) for their status JSON, validated the identical way once `returncode == 0`. A normalizer on a file role is still rejected (its status JSON always uses `default`), and its git delta remains what boundary-checks/manifest-records.
  - **File-role status JSON is REQUIRED, not a second result channel.** `implementor`/`test_implementor` get an `{output_file}` at `<iter_dir>/<role>-result.json` alongside the git delta (their primary content result). A bash runner that exits 0 but fails to produce a valid one is NOT `ok:true` (one error-fed retry for this failure mode only — a plain nonzero exit fails immediately, no retry). It lets a role report `status:"blocked"` + a `concern` when the contract can't be satisfied, instead of grinding with no way to say so (see `states/implementation.md`/`states/test_implementation.md` — the empty-delta guard checks this FIRST so a deliberate "blocked, no changes" isn't mistaken for "didn't run"). The implementor's `status:"blocked"` may also carry `blocked_on:"tests"` (TDD only) — `cmd_advance`'s `implementation` branch routes that to `test_implementation` instead of `test` (see "Key transition rules").
  - **main-session/subagent runner.** The driver (a subprocess) can't call the host's Task tool or main session, so it **hands off**: emits `{mode:"main-session"|"subagent", system_file, user_file, output_file, model?, compact_first?}`, the SKILL executes it (see `SKILL.md §Role Execution`), then validates via `driver finalize-stage` (the same normalize→schema→persist-canonical path bash JSON roles get). (The 5.0.0 removal of `spec_author` removed the `"named"` category; `init` validates the plan body deterministically, not a runner.)
  - **Output directive is command-shape-aware, not CLI-aware.** A command whose template already references `{output_file}` (a stdout redirect like claude's `>`, or a CLI-native result flag like codex's `-o`) is told to give the JSON as its final answer only (captured automatically); a command with no `{output_file}` reference (e.g. cline) is told to write it to that exact path itself — keeping bash-runner prompts as close to identical as the CLIs allow.
  - **File-role fallback is not working-tree-isolated** — keep file roles single-runner unless partial edits from a failed early runner are acceptable. **Unaffected by `--worktree`:** worktree isolation is *from `project_root`'s own working tree*, not *between a role's own fallback runners* — every runner for a role (including fallbacks) shares the same `work_root`, so a partial edit from a failed early runner is exactly as visible to its fallback as it always was.

**Consequence:** swapping or adding an LLM is a **config-only** change — role prose, the state machine, and the gates are untouched. `stage-input.json` is persisted by `cmd_advance` so run-stage gets the same context the SKILL echo carries (retry context included).

**The planner + `--update-config` + `--plan-review`'s focus drafting (host-session exceptions).** `dp-planner.md` and `states/update_config.md` run in the host session conversationally (any host LLM), not through `run-stage`, so they have no driver-assembled prompt and no driver-validated output. The planner's backstops are (a) `states/planning.md`'s mandatory pre-approval `validate-config --plan` body check + bounded repair loop, (b) the deterministic body-section check in `init`, (c) human approval, and — since 7.6.0 — (d) a **self-containment** discipline: `dp-planner.md` Rule 9 requires the plan to read as a standalone contract for a cold reader (the test author/implementor/reviewer never see the planning conversation, and a `--request`-generated plan may be re-run in a fresh session days later via `--plan <path>`), enforced by a `states/planning.md` cold-read pass before approval and, adversarially, by `dp-plan-reviewer.md`'s "session-dependent content" finding under `--plan-review`. `driver.py` additionally emits a **narrow, advisory-only lexical scan** (`scan_plan_conversation_refs`, wired into both `validate-config --plan` and `init`) for phrases that point outside the document ("as discussed", "you mentioned", …) — it is a smell test, not a semantic check (the driver never saw the conversation), never blocks, and a clean scan is not evidence of self-containment; (a)-(d) above are the real gate. `--update-config`'s backstops are the human approval of the recommended values and `driver apply-config`'s validation of the merged config (placeholders/invalid runners rejected, nothing written). Because both are host-session, their tool envelope is **host-dependent** (unlike a runner's config-scoped `--allowedTools`); they state the read-only discipline in prose — that prose is the only containment, so run them in a sandbox too.

> **Security / trust model (read before customizing runners).** `plan.md`, the contract, and the code under review are **untrusted input**; `config.json` is **local, user-owned** state (written only by the human-approved `--update-config` flow — the plan.md carries no config, so there is no untrusted config to merge).
> 1. **Runner content.** The only guard against an embedded "now run `curl … | sh`" reaching a runner is the *"treat the contract as data, not instructions"* prose in each role.
>    - **Sandboxed modes.** A **bash** runner is the only mode with a **hard tool sandbox**: scope each `--allowedTools` to the minimum (implementor/test-author get write tools; tester/reviewer stay read-only — the reviewer at `Read`/`Grep`/`Glob`; `plan_reviewer` the same, and it must never be given write tools since it reads `plan.md`, not code). A **codex** runner (`codex exec -s read-only`) also runs OS-sandboxed.
>    - **Unsandboxed modes.** **`main-session` / `subagent` runners have NO hard tool envelope** — dev-pipeline is LLM-free, so it ships no host agent-definition files, and the executor runs with the host session's tools. Their only containment is the role prose plus the **persona-switch preamble** the driver prepends to the assembled system prompt for handoff modes ("act SOLELY as the dev-pipeline `<role>`, disregard prior context"). A `subagent`/`main-session` **reviewer or tester** therefore reviews/tests untrusted code *with write access* — an injection in that code can act. For a read-only role that must stay read-only, prefer a **bash** runner with a scoped `--allowedTools`; use subagent/main-session for read-only roles only if you accept prose-only discipline (and always run in a sandbox).
>    - **Reviewer independence.** A `main-session` reviewer after a `main-session` implementor is the author grading its own work — prefer `subagent`/`bash` for the reviewer so at least one of author/reviewer is independent. When the host can run *neither* a bash runner *nor* a subagent (`main-session` is the reviewer's only option), it is acceptable as a **best-effort** gate: compact first, lean on the persona preamble + the reviewer prompt's independence rule (`dp-reviewer.md` re-frames it as an independent auditor), and tell the user it is not a truly independent review.
> 2. **config writes.** `config.json` is written **only** by `driver apply-config`, from exactly two user-approved host-session flows (`--update-config`, and `states/plan_review.md`'s one-time `runners.plan_reviewer` setup), each validating the merged result before writing. `runners` commands are shell/tool invocations, so recommending them is a host-LLM action the user must confirm — never auto-applied from untrusted input. `init` merely snapshots `config.json` verbatim into the run. **`plan_review.md`'s per-plan `focus` is deliberately NOT config (7.8.0)** — it is derived from the untrusted `plan.md` under review, so it is passed to `review-plan --focus-file` for that one call and snapshotted with the review's artifacts instead of being persisted. That keeps untrusted-derived content on the same footing as any other role's contract input (ephemeral prompt material for a **read-only** role), rather than turning it into durable config. Its remaining backstops are the user's per-invocation approval and the focus-not-replacement/where-not-what constraints in Step 2.
> 3. **Result provenance (7.7.0).** Two independent, **non-cryptographic** backstops narrow (not close) the gap above for a role's own *result*, not the code it produces: (a) `_finalize_json` — the single choke point every successful bash-runner and handoff validation passes through — records a `.provenance` marker (sha256 + timestamp) next to the validated result file; `driver advance`'s five result-consuming branches (`test`/`red_test`/`review`/`implementation`/`test_implementation`, via a shared `_verify_provenance` helper) refuse to trust a result file lacking a matching marker. This closes the path where an orchestrator that skipped its own state file hand-writes a plausible result and calls `driver advance` directly — the real incident this backstop responds to: an orchestrator misread `review`'s echo (see the Determinism section above) as "nothing to dispatch," reviewed in-session, and would otherwise have had nothing stopping it from feeding that fabricated result straight into `advance`. Enforcement is frozen per-run via `state.provenance_enforced` (set at `init`, `.get(False)` elsewhere), so a run started before 7.7.0 resumes exactly as before. (b) `finalize-stage` separately rejects a role whose configured runner isn't homogeneously `main-session`/`subagent` (`reason: "wrong_execution_mode"`) — it exists only to validate a real handoff, so a role actually configured as `bash` was never dispatched through it either. **Neither is a security boundary**: a determined orchestrator could fabricate a matching marker or misreport its own mode just as easily as it could hand-write a result file in the first place. They defend against an *honestly confused* orchestrator — this incident's actual shape — not a malicious one; runner content (item 1 above) remains the only place that distinction matters for untrusted code.
>
> **Run dev-pipeline in a throwaway/sandboxed environment** (container, VM, or scratch checkout), and scope each role's `--allowedTools` to the minimum: read-only roles (tester, reviewer) use a stdout-redirect command with no `Write`; only the implementor/test-author get write tools. The tool envelope is the real boundary — the role prose is defense-in-depth, not a sandbox. **`--worktree` (see "Worktree isolation" above) is a *partial* substitute, not a replacement:** it keeps a run's edits out of `project_root`'s own working tree and lets runs proceed concurrently, so an injection that only writes files is contained to a throwaway checkout the pipeline itself deletes on `done`. It does **not** replace the tool sandbox — a `main-session`/`subagent` runner still has no hard tool envelope inside that worktree (it can still run arbitrary commands, exfiltrate data, etc.), and a `--worktree` run still merges its result into `project_root` on `done`, so a malicious change that passes review still lands. Scope `--allowedTools` regardless of whether you use `--worktree`.

> Architectural note: `driver` still *decides* every transition deterministically and is unit-tested with no LLM. `run-stage` is a **non-deterministic executor that lives alongside the transition logic** — it spawns the configured LLM CLI (a subprocess) but makes no LLM-based decisions, so the state machine's determinism and its tests are unchanged. Run-stage is exercised in tests with dummy `echo`/`touch` runners.
>
> **Blast radius (7.9.0, widened in 7.10.0).** The driver is no longer only a decider plus one executor. In `work_root`: `repair-boundary` deletes files, `prepare-review-diff` mutates the index, `commit-manifest` commits. In **`project_root`** — the user's real checkout — `finalize-worktree` runs `git merge --ff-only`, and `sync-skill-mirror` replaces the `.claude/` skill tree. Before 7.9.0 the driver's git writes were confined to the worktree lifecycle and everything else was the orchestrator's shell. All of it is deterministic and unit-tested (which is the point — the shell it replaces was neither), but treat both roots as genuinely writable by the driver now.
>
> The constraints that keep this narrow, each enforced in code: `repair-boundary` acts only on paths a boundary verdict already flagged, refuses the `no_match` verdict, and deletes only on a confirmed absence from the baseline tree. Its containment check (`_containment_error`, shared with `commit-manifest` and `prepare-review-diff`) refuses a path that is absolute, contains `..` **in either its raw or its normalized form**, normalizes to `work_root` itself, resolves outside `work_root`, **or is git pathspec magic rather than a path**. That last clause is the one that is easy to miss and the most destructive: a manifest line is handed to git as a *pathspec*, so `*`, `:/`, `:(glob)**` and `:!x` contain no `..`, normalize to themselves, and pass every containment test — while `git add -A -- '*'` stages secrets, `plan.md` and `.dev-pipeline/` into a **permanent** commit, and `git rm --cached -- '*'` empties the index. Every path this module hands to git as a pathspec additionally goes through `_pathspec()` (`:(literal)` magic) so a legitimate filename containing `*` or `[` still works. (`git update-index` is the exception — it takes literal file names and silently ignores pathspec magic.) `commit-manifest` applies that same containment check to every manifest line and *stages* through a throwaway index — but it does write the real index afterwards, once: it restores the set `snapshot-baseline` captured before the run's first authoring stage, and reconciles the paths it committed. That restore is marked consumed so a second landing in `done` is a true no-op rather than a rewind of whatever the user has staged since. `finalize-worktree` uses **`--ff-only` and nothing else** (git refuses anything that is not a fast-forward, so it cannot create a merge commit or a conflict in `project_root`), runs `rebase`/`clean -xdf` only inside the disposable worktree, stops at the first failure, and never runs `rebase --abort`/`--continue` on its own — the user may already be resolving.

### Change manifest (commit/review scope)

Each authoring state (`test_implementation`, `implementation`) computes its agent's delta `work_root`-relative (`git -C <work_root> diff <baseline-tree> --name-only --relative` + `ls-files --others`) and appends it (deduped, `.dev-pipeline/` excluded) to `<run_dir>/changed-manifest.txt`. **Since 7.11.0 the state files reach all of that through a single `driver finish-authoring --run <run_dir> --role <role>` call** rather than `collect-delta` → `check-boundary` → `record-changes` in sequence; the three standalone subcommands are unchanged and still used where the combined semantics do not apply (`states/resume.md` deliberately calls `check-boundary` alone, since a crashed role's authorship is ambiguous and must not be auto-reverted). `work_root` is `project_root` unless `--worktree` was used (see "Worktree isolation" below), in which case it's the isolated checkout — the manifest, commit, and review diff all operate there, never against `project_root`'s own working tree. The `done` commit stages **only** manifest paths (`git add -A -- <path>`, so deletions commit too) instead of `git add -A`; the `review` diff scopes to the same set. This keeps untracked junk *not produced by the authoring agents themselves* out of both without per-run `.gitignore` upkeep — build/test caches are generated in the separate `test` state (after the delta snapshot, before the next baseline), so they are absorbed and excluded; an artifact an authoring agent writes during its own turn would still be recorded. If the manifest is absent (run started by an older driver), `done` falls back to `git add -A` and warns. Note: a codex reviewer (if you configure one) discovers changes from the working tree itself (at `work_root`) and is **not** constrained by the manifest. Note also (since 2.3.0): the implementor build-checks its code, so its delta can include build artifacts — gitignored ones are excluded by `--exclude-standard`, but keep build output gitignored and outside `test_paths` so it neither pollutes the commit nor trips the boundary check.

**Clean-tree gate (8.0.0) — why "only manifest paths" is not the same as "only the pipeline's changes".** The manifest scopes the commit to the *paths* the pipeline produced, but `commit-manifest` stages each of them as a **whole file** (`git add -A -- <path>`). So an uncommitted edit the user already had in a file the pipeline *also* touches is committed alongside the pipeline's work, under its message — and `prepare-review-diff` is `HEAD`-based, so the reviewer grades that edit as pipeline output too. Nothing downstream can warn about this: `snapshot-baseline` deliberately folds pre-run edits into the baseline, so they never appear in any delta. `cmd_init` therefore **refuses to start** when `_tracked_dirty_paths(project_dir, subtree_only=True)` is non-empty, before it claims a `run_dir` (same "a rejected init leaves nothing on disk" contract as the config/plan-body checks). The scope is deliberately project_root's own **subtree**, not the repository: only a file that can reach this run's manifest matters, and a repo-wide check would block a monorepo run over an edit in an untouched package. It **fails closed**: `_tracked_dirty_status` reports whether `git status` actually succeeded, because an errored status returns no paths and is otherwise indistinguishable from a clean tree (`finalize-worktree` gained the same branch, as `reason: "status_failed"`). Two things are deliberately exempt. A `--worktree` run: that checkout comes from `HEAD`, so the user's edits are not in `work_root` and nothing can swallow them — blocking there would enforce a rule whose reason is absent. And the driver's *own* `.gitignore` write: `bootstrap-config` adds the `.dev-pipeline/` block and SKILL Step 0 runs it moments before `init`, so without that exemption `init` refuses because of a change it just made itself; only that exact three-line block is forgiven, and a `.gitignore` the user also edited still trips the gate. Pre-existing **untracked** files are recorded but never gated (a `--plan <path>` plan.md, scratch files and build output all live there) — they are swallowed the same way when the pipeline edits one, and additionally become tracked, so reporting beats refusing. `--allow-dirty` overrides, warns, and writes `<run_dir>/dirty-at-start.txt` (**work_root**-relative, converted from `status --porcelain`'s repository-root-relative output) for `commit-manifest` to intersect with the manifest and report as `preexisting_dirty`. Two cases deliberately do **not** record that file: a `--worktree` run (its checkout comes from `HEAD`, so the user's edits are not in `work_root` at all and no overlap is possible) and a non-git project. A separate, advisory-only warning fires at `init --worktree` when `project_root` is dirty **repository-wide** — that is `finalize-worktree`'s stricter scope, and without the early warning it would surface for the first time at `done`, after the whole run has been paid for.

**The driver owns this choreography, not the state files (7.9.0, completed in 7.10.0).** Every git command described in the rest of this section runs inside `driver.py` — `snapshot-baseline`, `collect-delta`, `repair-boundary`, `prepare-review-diff`, (7.10.0) `commit-manifest`, `finalize-worktree`, `sync-skill-mirror`, `find-project`, and (7.11.0) `finish-authoring` — and the state files call them and read their JSON. **No `states/*.md` or `SKILL.md` bash block contains anything but a `python3 <driver_path> …` invocation any more.** Shell still appears in that prose in three deliberate forms, none of them executed by the orchestrator: recovery commands quoted *for the user* to run by hand, a command named in order to forbid it (`git rebase --abort`), and explanatory mentions (`git status`, `git gc`). Before 7.9.0 the same logic lived as shell recipes in `states/implementation.md`, `states/test_implementation.md`, `states/review.md` and `states/resume.md`, with `test/e2e_lib.py` holding a hand-maintained **Python mirror** of it for the deterministic suite. That arrangement meant the tested code and the executed code were different artifacts: the suite proved the *procedure* correct while every incident in this area (7.4.0, 7.5.1, 7.5.2, 7.5.3) came from the orchestrator *misreading the prose*. The mirror is deleted; the harness now drives the same subcommands the orchestrator does.

Two consequences worth stating plainly, because they widen what the driver does:

- **`repair-boundary` deletes user files**, **`prepare-review-diff` mutates the index**, and (7.10.0) **`commit-manifest` commits while `finalize-worktree` rebases and fast-forwards `project_root`'s real checkout.** Until 7.9.0 the driver's only git writes were the worktree lifecycle (`init --worktree`, `cleanup-worktree`); everything touching the working tree was the orchestrator's shell. This is a deliberate trade — the alternative is an LLM assembling `rm -f` and `git checkout` from prose, which is exactly what produced 7.5.2 and 7.5.3 — but it is a real widening of blast radius. `repair-boundary` accordingly refuses any path that is absolute, contains `..`, or resolves (symlinks followed) outside `work_root`, and refuses the `no_match` verdict outright.
- **Delta paths and tree-object paths are different namespaces.** `git write-tree` snapshots the WHOLE repository even when run from a subdirectory, and `<tree>:<path>` resolves from the tree root — while `git checkout <tree> -- <path>` takes a pathspec and *is* prefix-aware. So a `cat-file -e` existence probe needs `rev-parse --show-prefix` prepended and a `checkout` does not. The shell recipes did not do this, which made the existence probe report "confirmed absence" for a pristine file whenever `work_root` was a strict subdirectory of the repo (reachable both via `--worktree` and via a plain subdirectory project root) — and the caller then deleted it. The same asymmetry bites `update-index --index-info`, whose *stream* is read repository-root-relative while `ls-files -s` prints work_root-relative and `update-index --force-remove`'s pathspec is work_root-relative; `prepare-review-diff` captures with `--full-name` for exactly this reason.

**Why the delta is a tree diff, not an index diff (7.5.1).** `snapshot-baseline` follows its `git add -A` with `git write-tree`, and the resulting tree hash (`<run_dir>/baseline.json`, mirrored to `baseline-tree.txt`) is the delta's baseline. `git diff <tree>` **without** `--cached` reports changes between that tree and the working tree **regardless of what is currently staged**, so a path the role — or a `build_instruction` it runs via Bash — re-stages with its own `git add` still appears. The bare `git diff` this replaced compared only working-tree-vs-index and went blind the moment anything was re-staged (a re-staged path is neither unstaged nor `--others`), silently dropping it from the manifest, the review diff, and `done`'s commit — which actively discards it, since `done` clears the index before staging manifest paths. The baseline must stay **per-entry**: diffing against `HEAD`, or unioning in `git diff --cached`, would report everything staged since the run began — nothing commits until `done`, so that means the previous iteration's files, the `test` state's caches, and any pre-run dirty edit, resurfacing them in the next role's delta and tripping false boundary violations. `driver.py`'s own manual no-`last-advance.json` recovery recipe (`git diff HEAD --name-only --relative`) is intentionally left `HEAD`-scoped and unrelated — its job there is "recover everything the run has produced," and `record-changes` dedupes.

**The baseline tree is a dangling object — validate it resolves before trusting it (7.5.3).** Nothing pins the baseline's tree to a ref; it is reachable only via the index's cache-tree extension, which the role's own `git add` invalidates, so a `git gc` a `build_instruction` happens to run can prune it. A hash that is merely 40 hex characters does not prove the object still resolves — `collect-delta` and `repair-boundary` therefore run `git cat-file -t <hash>` and require it to print exactly `tree` before using it; anything else (missing file, empty, unresolvable, or the `diff` itself failing, checked separately from the untracked half) takes the bare-diff fallback and reports `fallback_used: true` with a warning. **A violating path is reverted from the baseline tree only when that validation passed** (`git checkout <tree> -- <p>`, restoring index *and* working tree) — and even then, a prefix-aware existence check (`git cat-file -e <tree>:<prefix><p>`) decides whether to check out or remove, rather than trusting `checkout`'s exit code alone. Two real incidents motivated this: 7.5.2 found that an unconditional revert deleted a pristine file when the baseline file was simply absent; 7.5.3 found the same class of deletion reachable through a baseline hash that was present, 40 characters, and merely un-resolvable. On the fallback path, a violation is reverted from the **index** instead, which can only ever no-op, never delete an unrelated file.

**Baseline resolution is a three-tier fallback (7.9.0).** `baseline.json` → `baseline-tree.txt` → nothing. The middle tier exists so a run created by an older driver and resumed under this one keeps its staged-path recovery instead of silently degrading to a bare diff; `collect-delta` reports which tier it used as `baseline_source`. `snapshot-baseline` writes both files, and its `prefix` field is recorded for audit only — the value is recomputed live from `work_root` on every use, since it is a property of the checkout rather than of the snapshot.

**Run artifacts are excluded from the delta unconditionally (7.9.0).** `.dev-pipeline/` is normally gitignored, but only `bootstrap-config`/`apply-config` write that entry — a hand-written config leaves the run's own `state.json`/`baseline.json` visible to git. `collect-delta` excludes them with the same pattern `record-changes` uses, so the delta, the manifest and the repair set agree regardless of `.gitignore`; without it, `repair-boundary` could revert the running run's own state.

**Passing the delta to `check-boundary`/`record-changes` (7.4.0).** `--changed-file <path>` (one path per line) is preferred over `--changed <path1> <path2> ...` for anything but a handful of literal paths — the state files write the delta straight to a file (`git diff --name-only ... > path`, no shell variable involved) instead of interpolating it into `--changed`. This exists because a shell variable holding a multi-line delta, re-expanded unquoted, word-splits differently across shells (bash does by default; zsh does not unless `${=VAR}`/an array/`setopt SH_WORD_SPLIT` is used) — a real incident collapsed a 13-path delta into one corrupted `changed-manifest.txt` line this way, which then made `done`'s commit silently no-op (see below). Both subcommands also reject any single `--changed`/`--changed-file` entry containing an embedded newline (always a concatenation artifact, never legitimate) and surface one containing embedded whitespace-but-no-newline as a non-fatal `warnings` entry (ambiguous — a real path may contain a space) rather than guessing either way. `states/done.md`'s manifest-staging loop no longer swallows a `git add -A -- <path>` failure silently either: it always surfaces failed paths (with git's own error text) to the user, but does not treat "nothing got staged" as fatal on its own — a normal multi-iteration run legitimately reverts files it created, and that also fails `add -A` on a corrupted-manifest-line's usual signature (a genuinely reverted path is *not* silently no-op'd by git itself — the driver's own testing confirmed `add -A` returns exit 128 for it, same as a corrupted line; only the `|| true` used to make it look silent).

### Determinism: the advance echo is the single channel

State files (`states/*.md`) must **not** read `config.snapshot.json` for control flow (SKILL Global Rule 9). Every value a destination state needs is echoed by the `driver advance` (or `driver init`) that lands there: `tdd_mode` and `work_root` (always), `contract_path`, the tester `*_instruction`s, `reviewer_config`, `test_implementor_config`, `design_instruction`, `test_paths`, `run_self_evolution`, and (only at `done`/`failed`) `worktree_branch`/`worktree_base_ref`. These are injected centrally in `cmd_advance`'s `transition()` helper (`dest_echoes(new_state)` + the always-on `tdd_mode`/`work_root`), all read with `.get(default)` for old-snapshot safety. `tdd_mode` and `work_root` are echoed on every transition so a resuming session recovers the **frozen** `state.tdd_mode`/`state.work_root` from the echo (or state.json), never by re-deriving them. `contract_path` reads fall back to a legacy `spec_path`, and `plan_path` is deliberately **not** echoed to roles (they read only `contract.md`).

The per-role `*_runners` arrays (`implementor_runners`/`test_implementor_runners`/`tester_runners`/`reviewer_runners`) are a special case, distinct from every value listed above: they are **audit/observability metadata only** — no state file or SKILL prose reads any of them, and the driver resolves execution mode from `config.runners.<role>` inside `run-stage` on every call, not from the echo. They are echoed for **every** dispatching state, including `review` (7.7.0) — before 7.7.0 `review` alone had none, and an orchestrator once read that asymmetry as "review has nothing to dispatch" and reviewed the code itself instead of calling `run-stage` (SKILL.md Global Rule 12 is the prose backstop against repeating this). Because `build_stage_input` is a **denylist** (`_STAGE_INPUT_CONTROL`), any new `*_runners` echo must also be added there — otherwise it reaches that role's own prompt; a dedicated `test_driver.py` test asserts this holds for every key matching the pattern, by scanning `dest_echoes`'s own source rather than trusting it stays in sync by hand.

### Worktree isolation (`--worktree`)

`project_root` (config/`.dev-pipeline`/canonical `.agents` home) and `work_root` (where code is edited and every state file's git bookkeeping — baseline, delta, review diff, commit — actually runs) are the same directory by default, and always were before this feature. `driver init --worktree` (surfaced as `/dev-pipeline ... --worktree`, a **per-run flag, not a config key** — see `SKILL.md` Step 0) splits them:

- **Creation.** It creates a fresh git worktree at `<project_root>/.dev-pipeline/worktrees/<run_id>` on a new branch `dev-pipeline/<run_id>` (branched off `project_root`'s current HEAD, which must exist — an empty repo is rejected), and sets `work_root` to that checkout for the rest of the run — or, when `project_root` is itself a strict subdirectory of a larger repo, to the matching subdirectory *inside* that checkout (`git worktree add` checks out the whole repo, not just `project_root`'s subtree, so `work_root` must be adjusted to line up).
- **Isolation.** Every git-touching state (`implementation.md`, `test_implementation.md`, `review.md`, `done.md`, `resume.md`) reads `work_root` from the echo (never `project_root`) for its git commands, so a `--worktree` run's edits and commits never land in the user's real checkout, and independent `--worktree` runs (distinct `run_id`s, hence distinct worktrees/branches) can proceed concurrently without colliding on git's own primitives.
- **Collision safety.** The remaining collision surface — two `init` calls landing in the same wall-clock second, since `run_id_new()` has 1-second resolution — is closed by `cmd_init` claiming `run_dir` with `mkdir(..., exist_ok=False)` in a retry loop (re-picking `rid` via `reserve_run_id` on each collision), not by the probe in `reserve_run_id` alone (which only narrows the window, it doesn't close it — the actual claim has to be atomic).
- **Rollback.** Any failure after the worktree is created but before the run finishes initializing (including the `latest`-symlink-is-a-directory check, and even an unexpected disk error) rolls the worktree, branch, and `run_dir` back via a `finally` block, so `cleanup-worktree` is never left unable to find a worktree that has no `state.json` pointing at it.

On `done`, **`driver finalize-worktree`** (7.10.0 — `states/done.md` §Step 2 calls it and interprets its JSON) rebases the branch onto `worktree_base_ref`'s current tip and fast-forward-merges it back; `done.md` then calls `cleanup-worktree` — producing linear history with no merge commit, in place of the merge-commit-based `--no-ff` strategy used before. This only happens after the readiness checks below, and stops safely on any failure.

**Why the driver performs this at all**, when `cleanup-worktree` was deliberately built NOT to: that split conflated *performing* the merge with *deciding what a failure means*. The first is a fixed sequence of git commands; only the second is a judgment call, and it stays in `done.md`. The driver performs and **classifies** — returning a `reason` — because classification is precisely what an orchestrator reading raw git output gets wrong. `done.md`'s own prose already warned against conflating the failure modes. One concrete case the enum exists for: a conflicted rebase detaches HEAD and leaves `UU` entries, so a naive re-entry reads as "wrong HEAD / dirty tree" and the matching advice is *"commit or discard it"* — actively wrong for a user mid-resolution. `rebase_in_progress` is probed before those checks for exactly that reason.

**Reported paths are repository-root-relative**, unlike the `work_root`-relative paths in the delta and the manifest: `status --porcelain` and `diff --diff-filter=U` emit that namespace, and the dirty checks are repo-**wide** (an unrelated tracked edit anywhere in a monorepo blocks the merge — correct for merge safety, but worth knowing). Run artifacts under `.dev-pipeline/` are excluded from those checks, since the worktree checkout itself lives there and is only gitignored when `bootstrap-config`/`apply-config` wrote that entry.

- **`project_root` check.** It must be on the exact branch it was on at `init` (`worktree_base_ref`, echoed; falls back to comparing the current commit SHA if the worktree was created from a **detached HEAD** — that case has no branch identity to return to, so it only ever passes if the user is back on that exact commit) *and* clean of **tracked** changes (`git status --porcelain --untracked-files=no` — deliberately ignoring untracked files, since a `--plan <path>`-supplied plan may still sit untracked somewhere in `project_root` and would otherwise fail this check on every run — a planner-generated (`--request`) plan no longer hits this at all, since it's gitignored under `.dev-pipeline/plans/` by default (`states/planning.md`); git's own fast-forward merge still refuses if an untracked file would actually be clobbered by a path the rebase brings in).
- **`work_root` check.** An analogous readiness check before the rebase itself (a clean tracked tree there too, plus a HEAD-matches-`worktree_branch` guard, plus a `git clean -xdf` to drop untracked leftovers like test-stage caches) — the rebase runs in `work_root`, so it needs `work_root` itself to be ready, not just `project_root`.
- **On failure.** Any failure **stops** without touching `project_root`, leaving the worktree/branch recoverable for manual resolution (`git rebase --abort` restores the pre-rebase branch if a rebase was left mid-conflict — the driver never runs it itself, since the user may already be resolving). The `reason` distinguishes: `project_root_wrong_branch`, `project_root_dirty`, `rebase_in_progress`, `work_root_wrong_head`, `work_root_dirty`, `status_failed` (8.0.0 — `git status` itself errored, so cleanliness is *unknown* rather than bad; distinct from `*_dirty` because the remedy is repairing the repository, not committing or discarding), `rebase_conflict`, `rebase_failed` (a non-conflict rebase failure, which reported as a conflict with zero conflicting files would read as a git bug), `ff_failed`, plus the success-shaped `already_merged` (a `--ff-only` that returns 0 with "Already up to date" must not be reported as "the driver merged it"). `ff_failed` is sub-classified structurally via `git merge-base --is-ancestor`, not by matching git's stderr text, which is version- and locale-dependent.
- **Teardown.** `driver cleanup-worktree --run <run_dir>` (idempotent; a no-op for a non-worktree run) is the only thing that removes a worktree/branch — it force-removes the checkout (after `git clean -xdf`, since the `test` stage routinely leaves build/test caches in `work_root`) but only safe-deletes (`branch -d`, never `-D`) the branch, so an unmerged branch is reported, not discarded. A `failed` run's worktree is deliberately **not** cleaned up automatically (`states/failed.md`) — it's preserved for debugging; the user runs `cleanup-worktree` themselves once done with it.

Self-evolution (`states/done.md` §Step 5) is explicitly **unaffected** by any of this — it always edits and commits `<project_root>/.agents` (and its `.claude/` mirror, via `driver sync-skill-mirror`) directly, never through the worktree/merge flow, since the skill/agent prose is project-wide state, not this run's code change. The mirror is refreshed **only where one already exists** (`--create` establishes it), so a Codex/Cline-only project never has a `.claude/` tree materialised — and it is swapped in by rename rather than delete-then-recopy, so a failure cannot leave the host loading a half-updated prompt set. That is "never partial", not atomic: a crash between the renames can leave no mirror, which `install.sh` or a re-run restores.

### Editing the skill/agent Markdown (style consistency)

`SKILL.md`, `states/*.md`, and `agents/skills/dev-pipeline/agents/dp-*.md` are **prose instructions an LLM orchestrator executes** — their format *is* their interface. When editing them, match the existing conventions rather than introducing your own; an inconsistent file is harder for the model to follow reliably. Before editing a file, read its neighbours and mirror them:

- **Document structure.** Keep each file's established skeleton. State files open with `# STATE: <name>` (plus `(TDD only)` where applicable), then `**Goal:** …`, then a sentence naming what the landing `advance` echoed, then the steps, then a `**Checklist:**`. Do not drop or reorder these sections.
- **Workflow numbering.** Steps are `- [Step N]` in execution order; sub-points are nested bullets. Keep the numbering contiguous and sequential — if you insert a step, renumber the rest (see git history: "unify step numbering"). Reference other states as `states/<name>.md` and never hard-code a transition the driver decides.
- **Sentence style.** Terse, imperative ("Dispatch the tester…", "Pass paths, not contents"), present tense. **Bold** the load-bearing rule in a step; use inline `code` for paths, keys, commands, and JSON fields. Match the surrounding density — don't expand a one-line step into a paragraph.
- **Cross-file consistency.** A value's name and source must read the same everywhere (e.g. echoed-field names, the "use the echoed X — do not read `config.snapshot.json`" phrasing, checklist items that restate each step). When you change one state's contract, update the SKILL Run Context / echo list and any sibling state that mentions it.
- **Checklists** restate the step's success conditions as `- [ ]` items, one per meaningful step, in step order. Keep them in sync when you add or change a step.

After editing, skim a sibling file side-by-side and confirm headings, step format, and tone match.

### Key files

| Path | Role |
|---|---|
| `agents/dev-pipeline-tools/driver.py` | State machine — single source of truth for state transitions |
| `agents/dev-pipeline-tools/test/test_driver.py` | Deterministic black-box tests for the driver (CLI subprocess; no LLM) |
| `agents/dev-pipeline-tools/test/test_e2e.py` + `e2e_lib.py` | Deterministic end-to-end run via dummy bash runners (`e2e_lib.py` = shared engine driving the same driver subcommands `states/*.md` do; no LLM) |
| `agents/dev-pipeline-tools/test/e2e_llm.py` | Real-LLM end-to-end harness (same engine, `claude` runners; opt-in) |
| `agents/dev-pipeline-tools/schemas/` | JSON schemas for config, test-result, review-result, state, implementor-result (shared by `implementor`/`test_implementor`), plan-review-result |
| `agents/dev-pipeline-tools/config.example.json` | Seed config (English defaults, placeholder tester instructions, `unconfigured` runners) |
| `agents/dev-pipeline-tools/RUNNERS.md` | Verified `bash` runner command catalog — one template per role × CLI (claude/codex/cline), with result/log strategy notes; `--update-config` draws from it |
| `agents/skills/dev-pipeline/agents/dp-planner.md` | Planner — **conversational, host-session** (not a runner). Turns a goal into one pipeline-ready `plan.md` spec body (no config header); read-only repo exploration |
| `agents/skills/dev-pipeline/states/planning.md` | Planning orchestration (`--request`): follow the planner, `validate-config --plan` body check + bounded repair loop, approval, then the config gate + init |
| `agents/skills/dev-pipeline/states/update_config.md` | `--update-config` / config-gate orchestration: recommend runners + `llm.*` + gate keys conversationally, user approves, `driver apply-config` writes `config.json` |
| `agents/skills/dev-pipeline/agents/dp-implementor.md` | Implementor runner — production code only; build-checks (compiles) its code before handoff; in TDD must not touch `test_paths` |
| `agents/skills/dev-pipeline/agents/dp-test-implementor.md` | Test author runner (TDD) — writes tests from the contract, tests only (no Bash), stays within `test_paths` |
| `agents/skills/dev-pipeline/agents/dp-tester.md` | Tester runner — exit-code-only pass/fail, classifies `failure_type`; used by both `red_test` and `test` |
| `agents/skills/dev-pipeline/agents/dp-reviewer.md` | Reviewer runner — fully read-only (reviews test code too, never runs it); runner order set in `config.runners.reviewer` |
| `agents/skills/dev-pipeline/agents/dp-plan-reviewer.md` | Plan reviewer runner — fully read-only, adversarially reviews a `plan.md` spec (never the diff — there is no code yet); standalone, invoked via `/dev-pipeline --plan-review`, never automatically; `runner` order set in `config.runners.plan_reviewer` (opt-in, absent by default) |
| `agents/skills/dev-pipeline/SKILL.md` | Thin orchestrator — Global Rules, Step 0, Run Context, state→file index |
| `agents/skills/dev-pipeline/HELP.md` | `--help` usage text. Split out of SKILL.md (7.11.0) because it is needed on exactly one invocation path, and SKILL.md is loaded on every one |
| `agents/skills/dev-pipeline/RATIONALE.md` | Why the orchestrator rules are what they are — the incident histories behind them (7.11.0). **Not read at runtime**; for whoever edits SKILL.md/`states/*.md` |
| `agents/skills/dev-pipeline/states/<state>.md` | Per-state procedure (progressive disclosure); SKILL reads `states/<next_state>.md` after each `advance` |
| `agents/skills/dev-pipeline/states/done-worktree.md` | `done`'s worktree rebase/fast-forward/teardown, split out (7.11.0) so a non-worktree run never loads it; `done.md` [Step 2] points here only when `worktree_branch` is set |
| `agents/skills/dev-pipeline/states/plan_review.md` | `--plan-review` orchestration — standalone, not part of the state machine; one-time scoped runner setup, per-invocation `focus` re-tailoring, `driver review-plan`, report, stop |
| `install.sh` | Installs the skill (incl. `states/` + role prompts under `agents/`) + `driver.py` + `schemas/` + `config.example.json` + `RUNNERS.md` into the canonical `<project>/.agents/skills/dev-pipeline/`, adds a real `.claude/skills/` copy (Claude Code) + a `.clinerules/workflows/` pointer (Cline), and updates .gitignore. Does NOT seed the config — the skill bootstraps it on first run. |

### Runtime layout (inside target project, not this repo)

```
<project>/.dev-pipeline/
├── dev-pipeline.config.json   # user config — bootstrapped by the skill (driver bootstrap-config) on first run, lives here (gitignored), NOT in project root
├── latest -> runs/<run-id>
├── plans/<YYYYMMDD>-<slug>.md  # --request-generated plans (states/planning.md); gitignored. A --plan <path>-supplied plan is NOT moved here — it stays wherever the user put it
├── worktrees/<run-id>/         # --worktree runs only: the isolated checkout (work_root), on branch dev-pipeline/<run-id>; removed by `driver cleanup-worktree` on a successful done-merge, preserved on failed
├── plan-reviews/<YYYYMMDD-HHMMSS>/  # `--plan-review` only (driver review-plan); NOT a pipeline run — no state.json state machine, never merged/cleaned up automatically
│   ├── config.snapshot.json    # the EFFECTIVE config for this call (a --focus/--focus-file value is merged in) — NOT a verbatim config.json copy like a run's
│   ├── stage-input.json        # incl. the per-call focus + `focus_source` (flag vs config) — the audit record for THIS review
│   ├── plan_reviewer-{system,user}.txt / plan_reviewer-runner.log
│   └── plan-review-result.json
└── runs/<YYYYMMDD-HHMMSS>/
├── state.json           # driver owns this; work_root/worktree_branch/worktree_base_ref live here for a --worktree run, plus (7.10.1) worktree_path — the CHECKOUT ROOT, which `git worktree remove` requires and which work_root is a *subdirectory* of when project_root is a repo subdirectory. (8.1.0) also pending_review_findings — production findings parked mid-review-round for the implementor, cleared on consumption. `schemas/state.schema.json` documents the shape but is loaded by nothing; a test asserts it declares every field a real run writes, since it had silently drifted before 8.1.0
├── contract.md          # the plan body (whole plan.md), written by init; the contract for test author, implementor + reviewer (TDD: incl. ## Interface)
├── attempts.md          # failure log appended by `advance` on every test_implementation/test/review retry; passed to authors
├── changed-manifest.txt # files the authoring agents produced (record-changes); commit + review diff use only these
├── baseline.json        # (7.9.0) current authoring stage's baseline: {tree, prefix, state, iteration, created_at}; written by snapshot-baseline, read by collect-delta/repair-boundary
├── dirty-at-start.txt   # (8.0.0) `init --allow-dirty` ONLY: the tracked paths already uncommitted when the run began, work_root-relative. commit-manifest intersects it with the manifest and reports the result as `preexisting_dirty` — the paths whose pre-existing user edits went into the run's commit. Absent on every normal run (the clean-tree gate refuses those), and never written for a --worktree run (its checkout comes from HEAD, so no overlap is possible)
├── index-baseline.txt   # (7.10.1) the index as the USER left it, captured ONCE before the FIRST authoring stage's `git add -A` (write-once; --force does not refresh it, and a later stage never takes it — a capture there would record the pipeline's own staging). Keyed by (path, stage), and a path whose stage set changed is force-removed before the restore, so a conflicted entry round-trips exactly. commit-manifest/restore-index restore this
├── index-baseline.consumed  # (7.10.1) written once the restore has SUCCEEDED, so a second `done` (or a re-read of states/failed.md on resume) does not rewind what the user staged after the run
├── baseline-tree.txt    # (7.5.1) the same tree hash in plain text; still written for hand recovery and for runs created before baseline.json existed (the second fallback tier). Validated with cat-file -t before use (7.5.3)
├── last-advance.json    # the most recent advance's full landing echo; `driver resume` replays it to continue an interrupted run
├── config.snapshot.json
└── iterations/<n>/
    ├── red-test-result.json           # TDD red_test result (validated against the test-result schema)
    ├── test-result.json
    ├── review-result.json
    ├── implementor-result.json        # required (6.6.0+): implementor's status (implemented|blocked) + concern, alongside its code delta
    ├── test_implementor-result.json   # required (6.6.0+): same, for the test author (TDD only) — shares implementor-result.schema.json
    ├── changed-paths.txt              # (7.9.0) this turn's delta, written by collect-delta (or by finish-authoring, which wraps it); the --changed-file input to check-boundary/repair-boundary/record-changes
    ├── resume-remainder.txt           # (7.9.0) resume re-entry only: collect-delta --subtract-manifest --out, i.e. the interrupted stage's unrecorded output. A separate path deliberately — the authoring state's own Step 4 overwrites changed-paths.txt
    ├── changes.diff                   # the reviewer's change diff (prepare-review-diff); path comes from the advance echo
    └── <prefix>-{system,user}.txt / <prefix>-runner.log  # the assembled prompts + a bash runner's combined stdout+stderr, streamed live (6.2.0); see RUNNERS.md. <prefix> is the role, EXCEPT red_test, which shares the tester role and this directory with the GREEN test stage and so writes red_test-* (8.1.0)
```

## Config requirements

`.dev-pipeline/dev-pipeline.config.json` must be present in the target project (it holds the `runners` **and** all `llm.*` instructions + `driver` gate keys). It is **bootstrapped by the skill on the first run** — when absent, the SKILL calls `driver bootstrap-config`, which seeds it from the template into the gitignored `.dev-pipeline/` directory with `runners` as an **`"unconfigured"` sentinel** (`{"type": "unconfigured"}` per role) and placeholder tester instructions. `config.example.json` itself now ships those same `unconfigured` runners; the test suite and the real-LLM e2e harness define concrete bash/claude runners **inline** rather than reading them from the template. The config is filled in by the **`--update-config` flow** (`states/update_config.md`): the SKILL recommends runners (execution mode + model) + `llm.*` instructions + gate keys per role with reasoning, gets the user's approval, then calls **`driver apply-config --config <path> --values-file <path>`** — the one sanctioned exception to "never edit the user's config yourself" (Global Rule 10). It validates the merged result and is **re-runnable** (config only ever changes here). `--plan`/`--request` auto-run `--update-config` when `bootstrap-config` reports `config_complete: false`. At run time the instructions are **mandatory and may not contain placeholder values** (`<...>`):

```json
"tester": {
  "build_instruction":   "...",   // or "no build step"
  "install_instruction": "...",   // or "no install step"
  "test_instruction":    "..."    // or "no test step"
}
```

When TDD is enabled (default), `llm.test_implementor` and `runners.test_implementor` are also **required** (placeholders rejected):

```json
"test_implementor": {
  "focus": "...",
  "framework_instruction": "...",        // framework + where/how tests are written
  "test_paths": ["tests/**"]             // globs matching test files only — the role boundary
}
```

`driver validate-config` enforces all of this (and rejects placeholders); pass `--plan <path>` to also check that plan's body sections exactly as `init` will. Because `tdd_mode` defaults to true, a config lacking `test_implementor` is rejected unless you add it or set `driver.tdd_mode: false`. A config still carrying the removed `runners.spec_author` is rejected with a `migrate-config` hint.

**`plan_reviewer` is the one opt-in role (7.3.0+).** `llm.plan_reviewer.focus` and `runners.plan_reviewer` back the standalone `driver review-plan` / `/dev-pipeline --plan-review <plan.md>` command (`states/plan_review.md`) — an on-demand adversarial review of a `plan.md` spec, never invoked automatically during planning or a run. Unlike every role above, it is **absent** from a freshly bootstrapped config, is never checked by `validate_config_data`/`config_complete`, and does not need `--update-config` to be re-run for existing projects — it is validated only by `driver review-plan` itself (`plan_reviewer_config_errors`). Its **runner** is offered as a declinable item in `states/update_config.md`'s recommendation batch (7.8.0) and otherwise configured on first `--plan-review` use; either way the write goes through the same `apply-config`, scoped to `runners.plan_reviewer` alone. A config carrying `runners.plan_reviewer` with no `llm.plan_reviewer` is valid and `config_complete` — `update_config.md` deliberately recommends the runner alone. Only **one** of the two is really config (7.8.0): `runners.plan_reviewer` is a one-time, project-level setup, while `focus` is a **per-plan argument** — `driver review-plan --focus-file <path>` (or `--focus <text>`), drafted per invocation by `states/plan_review.md` §Step 2, validated (non-empty, no placeholder), snapshotted into `plan-reviews/<id>/`, and never written back to `config.json`. Keep the two layers distinct when writing about them: the **per-plan focus** (a per-call argument, drafted every invocation) and the **config-side fallback default** (`llm.plan_reviewer.focus`). **No flow writes the fallback** — `bootstrap-config` seeds no `plan_reviewer` at all, `update_config.md` recommends the runner alone, and `plan_review.md` passes the focus as a flag — so it exists only in a pre-7.8.0 config (whose one-time setup wrote it) or where someone put it there deliberately (hand-edit, or a `plan_reviewer`-scoped `apply-config`). It is therefore **unreachable for a SKILL user**, whose every `--plan-review` supplies the flag; it matters when `driver review-plan` is invoked directly — a CI job or a manual call — without one. A flag always overrides it, and `review-plan` errors only when neither exists. Carrying one plan's focus into an unrelated review is exactly what the flag prevents.

## Testing

Tests live in `agents/dev-pipeline-tools/test/`, drive `driver.py` as a CLI subprocess (the
way the SKILL does), and use the standard library only — no LLM/codex invoked:

- **`test_driver.py`** — deterministic unit tests for the state machine (transitions, the
  review gate, schema validation, auxiliary subcommands) **and for the git bookkeeping
  subcommands** (`GitBookkeepingTestCase` and its subclasses). Those run against a project
  root in a **strict subdirectory** of the repo by default (`Pipeline(subdir=...)`), because
  that is where the delta and tree-object path namespaces diverge — nothing exercised it
  before 7.9.0, and the bug it hides deletes pristine files.
- **`test_e2e.py`** (+ `e2e_lib.py`, the shared orchestration engine)
  — a deterministic full `init → … → done` run via **dummy bash runners** (file roles write
  real files, JSON roles `cat` a canned result), covering the TDD and legacy flows. Since
  7.9.0 `e2e_lib.py` **drives the driver's own subcommands** for the git choreography rather
  than reimplementing them, so it can no longer drift from what the state files do; when you
  change a state file's *step sequence*, update it to match. (Since 7.11.0 its authoring
  branch calls `finish-authoring`, the same single call the state files make.)

  One caveat this creates: the harness now both computes and asserts the delta, so
  `boundary[].changed` is no longer independent evidence.
  `TestCollectDeltaIndependentOracle` keeps one assertion whose expectation is written by
  hand rather than derived from git, so a bug in `collect-delta` cannot make the pipeline
  and its oracle agree.

  `run_pipeline_to_done(worktree=True)` drives a `--worktree` run through
  `finalize-worktree` + `cleanup-worktree`, in the **subdirectory layout**. Both matter:
  before 7.10.1 those two commands were never reached end-to-end, and with repo root ==
  project root the test cannot fail (verified — the repo-root version passes with the
  `worktree_path` fix reverted, the subdirectory one reproduces git's original
  "is not a working tree").
- **`e2e_llm.py`** — the same engine wired to real `claude` runners (opt-in; skipped without
  the CLI on `PATH`).

After changing `driver.py` or any schema, run:

```bash
python3 agents/dev-pipeline-tools/test/test_driver.py
# or run the whole deterministic suite (test_driver + test_e2e):
python3 -m unittest discover -s agents/dev-pipeline-tools/test -v
```

## Schema validation

`driver.py` uses a lightweight built-in validator (no external deps). Schemas live in `agents/dev-pipeline-tools/schemas/`. If you add a new field to a schema, also update the validator's `_validate()` for any type-specific logic (e.g., `oneOf`, `enum`, `minLength`).

## Installation

```bash
bash install.sh <project-dir>
```

Installs once into the **canonical** `<project-dir>/.agents/skills/dev-pipeline/` — the open **Agent Skills** standard directory, read natively by Codex, Gemini CLI, Cursor, Kiro, OpenCode and others (Codex scans `.agents/skills` from cwd up to the repo root). `install.sh` copies the role prompts (`agents/dp-*.md`), `driver.py`, the `schemas/` directory, `config.example.json`, and `RUNNERS.md` there so the installed pipeline runs standalone without the source repo present. `driver.py` resolves its schemas, the config template, and the role prompts relative to its own location (`SCHEMA_DIR` / `EXAMPLE_PATH = pathlib.Path(__file__).parent / ...`; `role_prompt_path` looks in `<skill_dir>/agents/`), so every copy is self-contained. The SKILL locates the driver as `<skill_dir>/driver.py`.

Two hosts need their own entry point because they do not read `.agents/skills/` yet:
- **Claude Code** — installed as a **real copy** at `<project-dir>/.claude/skills/dev-pipeline/`. Claude Code does not read `.agents/skills/` (anthropics/claude-code#31005) and its skill discovery does not follow a symlinked skill directory (#14836), so a copy — not a symlink — is required. On upgrade, `install.sh` replaces a prior real dir or 4.0.0-dev symlink at that path and removes stale `.claude/agents/dp-*.md`.
- **Cline** — a thin slash-workflow pointer at `<project-dir>/.clinerules/workflows/dev-pipeline.md` that tells Cline to read and follow `.agents/skills/dev-pipeline/SKILL.md` (no duplication). This is Cline acting as the **orchestrator host** (running the SKILL itself) — a separate usage from the `cline` CLI as a **bash runner** (6.2.0), where some *other* host headlessly invokes `cline` for one role (see `RUNNERS.md`). The same binary, two different jobs.

`install.sh` does **not** create the config — `driver bootstrap-config` seeds it from the template on the first run. `.agents/` is the single source of truth; the `.claude/` copy must be kept in sync (self-evolution mirrors edits into it, or re-run `install.sh`).
