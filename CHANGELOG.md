# Changelog

All notable changes to dev-pipeline are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The version is defined in one place — `__version__` in
`agents/dev-pipeline-tools/driver.py`. Check an installed copy with
`python3 .agents/skills/dev-pipeline/driver.py --version`.

## [8.1.0] - 2026-08-05

Four items identified while reviewing 8.0.0 but left unfixed there. Each was
reproduced before being fixed, and each new test was confirmed to fail without
its fix. 411 → 424 tests.

### Fixed — one flaky test no longer discards an entire run

`dp-tester.md` told the tester to classify "clearly flaky/non-deterministic
behavior (race conditions, intermittent timeouts, port conflicts)" as
`failure_type: environment`, and `environment` halted the run immediately, with
no retry, in both `red_test` and `test`. A single intermittent failure therefore
threw away a run that had already paid for test authoring, RED verification and
implementation — reproduced end-to-end: `init → test_implementation → red_test →
implementation → test → failed`, `iterations.test` still 0, nothing committed.
The classification also sat badly with the tester's own Rule 5 ("pass/fail by
exit code only, never subjective judgment"), since "this looks flaky" is exactly
a subjective judgment.

Two changes, either of which alone would have left a real gap:

- **Flakiness is now `code`.** A race condition, order dependence or a
  self-bound port lives in the project's own code or tests, so it belongs to a
  role that can fix it. `environment` is now reserved for the machine being
  unfit to run the stage at all (missing third-party dependency, toolchain,
  network, permissions). In TDD, if the flakiness is in a test, the implementor
  still has `blocked_on: "tests"` to hand it to the test author.
- **`environment` gets its own re-run budget.** `driver.max_environment_iteration`
  (default 1, `minimum: 0`) re-runs the *same* stage before halting. This is a
  re-run budget, not a repair budget: no role is dispatched and `iterations.test`
  is untouched, so a transient failure cannot eat the budget reserved for real
  defects. `0` restores the pre-8.1.0 halt-on-first behavior, which is also what
  a run created by an older driver falls back to.

`iterations.environment` joins `get_iter_path`'s sum, so the re-run lands in a
fresh iteration directory instead of overwriting the failed attempt's prompts and
log — the same collision the artifact-prefix fix below addresses, reachable by a
different route.

### Fixed — mixed review findings no longer waste a review round

When a review round raised findings against **both** test files and production
code, `cmd_advance` picked a single target and handed it *every* blocking
finding. The test author received production findings it is structurally
forbidden from fixing, and `dp-test-implementor.md` had no rule covering that
case at all. Worse, the implementor was never dispatched that round: the flow ran
`review → test_implementation → test → review`, so the production findings were
only acted on after a *second* review iteration (budget 3 by default) and a
second tester run — and only if the next reviewer happened to word them again.
Reproduced: 3 mixed findings, all delivered with no ownership marker, then
`→ test`, one review iteration already spent.

- **Per-finding `owner`.** Each blocking finding now carries
  `owner: "implementation" | "test_implementation"`, computed once from the
  existing `_normalize_finding_path` + `matches_test_paths` pair and reused for
  the routing decision. Both role prompts gained a rule (and a checklist item):
  act only on your own findings, leave the rest alone.
- **Sequential routing.** Production findings raised alongside test findings are
  parked in `state.pending_review_findings` and handed to the implementor on the
  way out of `test_implementation`, so **one** review round dispatches both
  roles: `review → test_implementation → implementation → test → review`. They
  arrive in full — body and recommendation included — rather than as the
  title-only summary `attempts.md` carries. No counter is bumped (the same idiom
  as `red_confirmed → implementation`), and the list is cleared as it is
  consumed; that clearing is what stops the implementor's `blocked_on: "tests"`
  from re-triggering the handoff.

Both are **TDD-only**. A legacy run has no test author to be walled off from,
`llm.test_implementor.test_paths` is not even a required key there, and
`test_implementation` is unreachable — so no `owner` is attached (it would imply
a role split that does not exist) and nothing is parked (it could never be
consumed). Routing in a non-TDD run is byte-for-byte unchanged.

**Behavior note:** the implementor now runs against tests the tester has not yet
re-verified. This is safe — the very next `test` stage validates both roles' work
and any failure falls into the normal `test → implementation` retry — and it
means the implementor can read the freshly repaired tests directly instead of
waiting a full round to learn about them.

### Fixed — the RED phase's runner log is no longer destroyed by GREEN

`red_test` and `test` both run the `tester` role, and because `get_iter_path`
sums the retry counters while neither transition bumps one, they share an
iteration directory. Their results never collided (`red-test-result.json` vs
`test-result.json`), but `tester-system.txt`, `tester-user.txt` and
`tester-runner.log` did — and `run-stage` truncates the log fresh on every
invocation, so the GREEN run silently erased the only record of *why* the RED
verification behaved as it did. Artifacts are now named by an **artifact prefix**
(`artifact_prefix()`), which is the role except where a state shares one:
`red_test` writes `red_test-*`. Every other stage's filenames are unchanged, and
the emitted `log_file` remains authoritative. `driver stats` scans by prefix and
each row now carries both `role` and `stage`; the "`stages` undercounts" caveat
in its note and in AGENTS.md is gone because the undercount is.

### Added — e2e coverage for the combination 8.0.0 actually fixed

`test_tdd_full_run` ran in the default fixture (repository root == project root),
where `work_root`-relative and repository-root-relative paths coincide, and the
only subdirectory e2e was `tdd=False` and asserted nothing about the review diff.
So the pairing 8.0.0's `--relative` fix exists for — TDD **and** a project root
in a strict subdirectory — was never exercised end-to-end.
`test_tdd_full_run_in_subdirectory_layout` closes it, asserting the reviewer's
diff carries `tests/gen.txt`, not `sub/tests/gen.txt`. Verified by reverting
`--relative`: the new test fails while `test_tdd_full_run` still passes, which is
precisely how the gap survived.

### Changed — `state.schema.json` refreshed, and kept honest

Nothing loads `state.schema.json`; it is documentation. That is why it had
drifted — it was missing `worktree_path` and `provenance_enforced`, fields real
runs had been writing for releases, while still being quoted as if authoritative.
It now declares those plus `pending_review_findings` and the `environment`
counters, and a new test asserts every field a real run writes is declared, so it
cannot silently rot again. It remains documentation, not a runtime gate.

### Fixed — adversarial review of the 8.1.0 fixes

An opus subagent adversarially reviewed the diff above. Its most-severe finding
was reproduced before being fixed and its regression test confirmed to fail
without the fix, matching this project's standard practice; the other three were
confirmed by direct code inspection. 424 → 427 tests.

- **`driver resume` could silently discard a freshly produced result after a
  crash mid-`environment_retry`.** `environment_retry` is the one transition
  where `previous_state == next_state` — a stage re-running itself — and
  `cmd_resume`'s crash-window detection disambiguates "did the last transition
  persist" from "did it crash between `last-advance.json` and `save_state`"
  purely by comparing `state.json`'s `state` field to the echo. For a
  self-transition that field holds the identical value either way, so a crash in
  that narrow window was misread as a completed transition: resume handed back a
  stale "replay" pointing at an iteration directory whose `iterations.environment`
  bump was never persisted, the orchestrator produced a fresh (passing) result
  there per that replay, and the next `advance` — reading the still-unpersisted
  counter from disk — recomputed the OLD iteration directory and silently re-read
  the original stale failure instead, discarding the fresh result and re-issuing
  the same retry. Reproduced end-to-end by rolling `state.json` back to simulate
  the crash window. Fixed by adding a second disambiguator for the self-transition
  case only: `environment_retry` always increments `iterations.environment`
  before calling `transition`, so comparing the echo's `iterations` against what
  is actually on disk tells "persisted" from "crashed" apart even when `state`
  itself did not change. Every non-self transition is unaffected (verified: the
  fix's own regression test for the no-crash case, plus the full pre-existing
  `TestResume` suite, all still pass unchanged).
- **Five prose files described the pre-8.1.0 halt-on-first behavior.**
  `states/red_test.md` and `states/test.md` enumerated `environment` failure as
  going straight to `failed`, omitting the retry now possible.
  `states/update_config.md`'s cheap-tester-model advice cited "a `failure_type:
  "environment"` halts the run with no retry" as the reason a misclassifying
  small model needs to be caught quickly — still true in spirit, reworded for
  the actual (still-fast, now-budgeted) mechanism. `states/implementation.md`'s
  echo description didn't mention the new `review_findings_to_implementor` entry
  path's `note` + `findings`. `README.md` was missing `max_environment_iteration`
  from its config sample and field table.
- **`attempts.md` entries from repeated environment retries were
  indistinguishable.** The attempt-log label included every other counter
  (`test_implementation_iter`/`test_iter`/`review_iter`) but not
  `environment_iter`, so two consecutive environment retries of the same stage —
  reachable whenever `max_environment_iteration >= 2` — produced two headers
  differing only in body text (and, at `now_iso()`'s 1-second resolution,
  sometimes not even in timestamp). Reproduced with `max_environment_iteration:
  2`; fixed by adding `environment_iter` to the label.
- **`dp-implementor.md` Rule 14 described a case the driver cannot produce.**
  It said the implementor "may be handed both" test- and production-owned
  findings and must act only on its own — but the implementor's two arrival
  paths (`review → implementation` directly, and the sequential-routing handoff
  out of `test_implementation`) both filter to `owner: "implementation"` findings
  only; a `test_implementation`-owned finding can never reach it. Confirmed by
  code inspection of both paths plus a live run's `stage-input.json`. The rule
  and its checklist item are shrunk instead of teaching the driver to send the
  full mixed list, matching this project's own stated discipline around prompt
  byte cost (7.11.0) — sending tokens for a case with no possible action would
  cut against it.

## [8.0.0] - 2026-08-04

Two defects that the 389-test deterministic suite passed straight over, plus the
findings of an adversarial review of the first fix. Everything here was reproduced
before being fixed, and each new test was confirmed to fail without its fix.

### Fixed — a review finding could strand a run short of `done` (routing)

`prepare-review-diff` ran `git diff HEAD` **without `--relative`**, so the diff header
was repository-root-relative while the manifest, `test_paths` and every boundary check
are `work_root`-relative. Wherever `project_root` is a strict subdirectory of the repo
those namespaces diverge:

```
manifest / test_paths : tests/test_a.py
reviewer's diff       : proj/tests/test_a.py
```

The reviewer has no Bash and sees only that diff, so it quotes the second spelling in
its finding. `cmd_advance` asks whether the path matches `test_paths`, gets `False`, and
routes a **test-file** finding to the implementor — which the boundary guard forbids
from editing test files. The finding then survives every remaining review iteration and
the run ends in `failed` rather than `done`. It is not reachable when the repository
root and `project_root` coincide, which is why nothing caught it.

- `prepare-review-diff` now passes `--relative` on all four of its diff invocations,
  matching what `collect-delta` has always done.
- `cmd_advance`'s review branch normalizes each finding's `file` before matching
  (`_normalize_finding_path`). `--relative` fixes what the driver emits; this covers
  what an LLM actually writes, which is a different problem. It handles `./x`, the
  `a/`/`b/` unified-diff header markers, an absolutized path, and the repository-root
  spelling — every one of which routed to the wrong role, and therefore stranded the
  run at `failed`. Each transform is guarded by an existence probe, so a project with
  a real `a/` directory, or `<repo>/sub` containing its own `sub/` (the
  `backend/backend/` layout), is not mangled the other way.
- `dp-reviewer.md` now says `file` is the `+++ b/<path>` line **with `b/` dropped**.
  The first draft of this said "copy it from the diff header" — which, read literally,
  produces exactly the `a/`/`b/` spellings the router could not match.

**Behavior change:** with no manifest present, the fallback diff is now scoped to
`work_root`'s subtree instead of the whole repository. The pipeline never edits outside
`work_root`, so this narrows the fallback to what it was always meant to cover.

### Added — `init` refuses to start on a dirty tracked tree (BREAKING)

The manifest scopes the commit to the *paths* the pipeline produced, but
`commit-manifest` stages each one as a **whole file**. An uncommitted edit the user
already had in a file the pipeline also touches was therefore committed with the
pipeline's work, under its message, and reviewed as pipeline output — with no warning
anywhere, because `snapshot-baseline` folds pre-run edits into the baseline by design,
so no delta ever sees them. `SKILL.md` claimed the opposite; that text is corrected.

- `cmd_init` now refuses when `project_root`'s own subtree has uncommitted changes to
  tracked files, listing them, before it claims a `run_dir` — so a refused init still
  leaves nothing on disk. **`--allow-dirty` overrides it.**
- Scope is deliberately the **subtree**, not the repository: only a file that can reach
  this run's manifest matters, and a repo-wide check would block a monorepo run over an
  edit in a package the pipeline never touches. `_tracked_dirty_paths` grew a
  `subtree_only` parameter; `finalize-worktree`'s repo-wide calls are unchanged.
- `--allow-dirty` records the dirty set to `<run_dir>/dirty-at-start.txt`
  (work_root-relative). `commit-manifest` intersects it with the manifest and reports
  `preexisting_dirty` — the paths whose pre-existing user edits went into the commit.
  `states/done.md` relays it. Not written for a `--worktree` run (that checkout comes
  from `HEAD`, so no overlap is possible) or a non-git project.
- **`--worktree` runs are warned, not blocked.** That checkout comes from `HEAD`, so the
  user's uncommitted edits are never in `work_root` and cannot be swallowed — the gate's
  reason is absent, so it does not fire. A dirty `project_root` still blocks `done`'s
  fast-forward, which is a repo-wide check with a different remedy, so `init --worktree`
  warns about that instead — advisory, never blocking. Without it, that condition
  surfaced for the first time at `done`, after the whole run had been paid for.

- A pre-existing **untracked** file is swallowed identically when the pipeline edits it
  (and silently becomes tracked), but gating on untracked files would refuse almost
  every real project — a `--plan <path>` plan.md, scratch files and build output all
  live there. So they are recorded rather than gated, and surface at `done` in
  `preexisting_dirty`. The run's own plan.md is excluded: it is an input, not
  work-in-progress.
- The gate **fails closed**. `_tracked_dirty_status` reports whether `git status`
  actually succeeded; an errored status returns no paths, which is indistinguishable
  from a clean tree. `init` refuses and `finalize-worktree` returns the new
  `reason: "status_failed"` rather than proceeding on an unread repository.
- `bootstrap-config` adds the `.dev-pipeline/` line to `.gitignore`, and SKILL Step 0
  runs it moments before `init` — so on a project whose `.gitignore` lacked it, `init`
  refused because of a change it had just made itself, after the entire planning
  conversation. That exact three-line block is now forgiven; a `.gitignore` the user
  also edited still trips the gate.

**Upgrading:** a project that habitually ran with uncommitted changes now needs a clean
tree, or `--allow-dirty` (surfaced as `/dev-pipeline … --allow-dirty`). The SKILL is
instructed never to add that flag on the user's behalf. **This also affects re-running
after a `failed` run:** a failed run makes no commit and deliberately leaves its partial
edits in the working tree, so the next `init` will refuse and list them. `states/failed.md`
now says so at the point of failure and offers commit / discard / stash — `--allow-dirty`
there means "fold the failed run's leftovers into the next run's commit", which is rarely
what you want.

## [7.11.0] - 2026-08-03

Token-cost work, in the two places a run actually spends: the orchestrator's context
and the runner prompts. Plus one destructive-path bug found while reviewing the first.

**Orchestrator turns.** Every authoring state fired `collect-delta` → `check-boundary`
→ `record-changes` back-to-back, each taking nothing but `--run` and a path the driver
had just written itself. A turn re-bills the whole conversation, so the sequence cost
far more in tokens than the work it did.
- **New `driver finish-authoring --run <run_dir> --role <role>`** does all three and
  reports one JSON (`{delta, boundary, recorded, warnings, next_action}`). Saves 2 turns
  per authoring stage — 4 on a TDD happy path, 6–10 with retries, out of roughly 32.
  It also removes the orchestrator's opportunity to run them out of order or skip one,
  which is the same argument that moved the git commands into the driver in 7.9.0/7.10.0.
- It records **only when the boundary passed**, so the manifest still only ever sees a
  post-repair delta, and it **never chains into `repair-boundary`** — that command
  deletes files, and coupling a destructive action to a verdict computed in the same
  breath is what the blast-radius note argues against. A violation returns
  `next_action: "repair"` and the caller decides; `no_match` returns `"stop"`, since
  `repair-boundary` refuses that reason outright.
- The three standalone subcommands are unchanged. `states/resume.md` still calls
  `check-boundary` alone, deliberately.

**Orchestrator prose.** Global Rule 1 makes the orchestrator re-read
`states/<next_state>.md` in full on every transition, and it all stays in context to be
re-billed each turn. Measured, not estimated:

| | before | after |
|---|---:|---:|
| TDD happy path (SKILL.md + 7 state files) | 92,757 B | 76,227 B (**−17.8%**) |
| per test-failure retry | 14,238 B | 10,893 B (−23.5%) |
| per review-failure retry | 21,889 B | 17,830 B (−18.5%) |
| `SKILL.md` alone | 40,367 B | 35,019 B (−13.2%) |

No rule was weakened. What moved:
- `--help`'s usage text → `HELP.md`, read only when `--help` is passed.
- The worktree merge procedure → `states/done-worktree.md`, read only when
  `worktree_branch` is set. `done.md` 13,304 → 9,070 B.
- Incident histories → `RATIONALE.md`, **not read at runtime**. The rules stay in
  `SKILL.md`/`states/*.md`; the post-mortems that produced them are now in one place for
  whoever edits those files. Version archaeology (`since 6.6.0`, `CHANGELOG 7.5.2/7.5.3`)
  went with them.
- The foreground/polling rule was one 4,275 B section in `SKILL.md` plus a ~750 B copy
  pasted into six state files plus a restatement in five checklists. Now: one compressed
  section and a one-line pointer.

**Runner prompts.**
- **A review-failure retry echoed the entire `findings` array** into the retry role's
  user prompt — `assemble_prompt` renders it as one JSON line with every `body` and
  `recommendation`, making it the largest inline payload of any echo, and most of it
  advisory findings the role is not being asked to fix. It now echoes the **blocking**
  findings only — `blocking` was already computed one line above and simply unused —
  and **all** of them, never a truncated prefix. (An 8-item cap was written first and
  removed before release: adversarial review showed it could withhold the very finding
  the run was routed for. `touches_tests` routes on a `test_paths` finding anywhere in
  `blocking`, so with that finding past the cap the driver sent the run to the test
  author while handing it nothing but production findings it is forbidden to touch —
  and under verdict gating, where every finding blocks, the cap simply hid work. Every
  blocking finding is a requirement, so none may be dropped.) The terminal
  `report_failure` echo keeps everything, blocking or not: it is a report for a human.
- **`attempts.md` grew without bound** while every authoring role is told to read it in
  full on every retry — so retry N paid for all N−1 earlier test logs. Only the newest
  entry keeps its raw log excerpt now; every entry's `failure_details` and label survive,
  so `dp-implementor.md` Rule 13's "is this already recorded?" check still works.
  Quadratic → linear. The trimmer recognises a log block only inside a `state=test`
  entry (the only kind that has one), so a review entry whose relayed text happens to
  contain a `Log excerpt:` line does not have its `Findings:` list swallowed.
- **`attempts.md` is now read and written with `newline=""`.** It was rewritten in full
  on every append through `read_text`/`write_text`, whose universal-newline translation
  turned every `\r` already in the file into `\n` — so a preserved `failure_details`
  carrying progress-bar or spinner output was silently re-flowed, cumulatively, once per
  retry. Pre-existing; found while testing the trimming above.
- **An oversized log excerpt is capped** (40 lines / 4,000 chars, tail kept). `dp-tester.md`
  asks for ~30 lines and `test-result.schema.json` enforced no maximum.
- `RUNNERS.md` gains a **§Cost** table right-sizing the model per role, and
  `states/update_config.md` now recommends from it instead of "ask for a `model` where
  relevant". The `tester` runs configured commands and reports exit codes, is invoked
  more than any other role, and belongs on a small fast model; the reviewer does not —
  a missed finding costs a whole iteration, which dwarfs the model price. `update_config.md`
  also notes the context cost of each execution mode, which points the same way the
  security argument already did: prefer `bash`.

**Fixed — `repair-boundary` could delete a tracked file in `index` mode.** The function
docstring claimed, for the whole function, that it never deletes on a `checkout` failure
and only ever on a confirmed absence. The `tree` branch does that. The `index` branch —
the degraded path taken when no baseline tree resolves — did the opposite: it deleted
whenever `checkout` returned non-zero, which is the exact inference 7.5.2 and 7.5.3
removed. A checkout can fail for reasons unrelated to the path being new (an index lock,
an unmerged entry), and the file then went. The existing test covered only the branch
where `checkout` succeeds, and its comment asserted the branch "can only ever no-op".

The absence is now proved **positively**: `git ls-files -- <path>` must exit 0 *and*
print nothing. A first attempt used `ls-files --error-unmatch` and read its exit code,
which adversarial review showed reinstates the same delete-on-failure inference one probe
further back — that command also exits non-zero on an unreadable or corrupt index. Worse
than it sounds: a corrupt index is *also* what invalidates the cache-tree the baseline
hangs off, i.e. exactly what puts a run in `index` mode to begin with, so the two failures
are correlated rather than independent. With a garbage `.git/index` the "fixed" version
still deleted a committed file while reporting `ok: true`.

**New `driver stats --run <run_dir>`** reports per-stage assembled-prompt and runner-log
sizes, `attempts.md`/contract/manifest sizes, and the transition count, so a cost change
can be measured against a before/after run instead of argued about — the standard
`RUNNERS.md` already holds itself to.

**Also fixed in `stats` before release** (both found by the same review, both now tested):
`result_bytes` was summed inside the per-role loop, inflating it by the number of roles
that ran in each iteration — the wrong defect to ship in the one tool whose purpose is to
be trusted as a measurement — and iteration directories were ordered lexicographically
(`0`, `10`, `2`).

**Testing.** 389 tests (was 366). Every behavioural fix in this release was verified by
reverting it and confirming the named test fails. Two of the tests written for the first
draft were replaced after review showed they could not fail: the verdict-gating test used
two findings where the cap was eight, and no test asserted `result_bytes` at all.

## [7.10.3] - 2026-08-03

Fixes from the fourth adversarial review in this series. 7.10.2 hardened the manifest
guard against exactly the one input the previous review reported (`src/..`) and stopped
there — so the 7.4.0 incident class it exists for was still wide open.

**A manifest line is a git PATHSPEC, not a path.** `*`, `:/`, `:(glob)**` and `:!x`
contain no `..`, normalize to themselves, and sailed through every containment check.

**Fixed.**
- **One manifest line committed the entire tree, permanently.** `git add -A -- '*'` staged
  `secret.env`, `plan.md`, the whole of `.dev-pipeline/` — including the driver's own live
  `commit-index.tmp` — with `ok: true`, an empty `failed` and an empty `excluded`, so
  `states/done.md` had nothing to report. Unlike an index mistake this lands in git history.
- **The same hole let `repair-boundary` empty the index or revert the whole working tree.**
  `git rm -q -f --cached -- '*'` took the index from 13 entries to 0; `git checkout -- '*'`
  reverted the role's entire turn. Both reported `ok: true` with `failed: []`.
  `repair-boundary` is the driver's only file-deleting command and this guard is the thing
  standing in front of it.
  Both are fixed twice over: `_containment_error` now rejects pathspec magic and glob
  metacharacters outright, and every path handed to git as a pathspec goes through
  `_pathspec()` (`:(literal)`) so git cannot reinterpret it. (`git update-index` is
  excluded — it takes literal file names and silently ignores the magic, which would have
  turned the force-remove into a no-op.)
- **`prepare-review-diff` could still empty the user's index while reporting success** —
  the defect 7.10.2's headline claimed to have removed. It had *no* containment guard at
  all, and its index capture was a single unchunked call: a `/etc/passwd` or `:(bogus)x`
  line made that call exit non-zero, leaving the captured set empty, and the removal set is
  computed against it — so every mark it had just made was force-removed from an index it
  never actually read. It now guards the manifest, chunks the capture, and refuses to touch
  the index at all if the capture fails (`reason: "index_capture_failed"`).
- **`preexisting_staged` false-alarmed on every run that touched an existing file.** It
  tested membership in the captured index — i.e. every tracked file — so `states/done.md`
  told the user "your staged content is gone" for a path nobody had staged. It now requires
  the captured blob to actually differ from HEAD's. This is the identical defect 7.10.2
  fixed for `unstaged_during_run`, one line below it in the same payload.
- The consumed marker is written only on a successful restore, and `hooks_run` reports true
  for a `commit_failed` — both were listed as 7.10.2 fixes but had **no test**, and both
  regressed silently when reverted. They have tests now.

**Testing.** Every fix in this release was verified by reverting it and confirming the
named test fails. The same was done for the two 7.10.2 fixes the review found untested.

## [7.10.2] - 2026-08-03

Fixes from an adversarial review of 7.10.1 — a release that was itself the product of
an adversarial review. **Two of its four "fixes" were regressions strictly worse than the
bugs they replaced**, both provable by A/B against 7.10.0. The pattern is the same one
7.5.2 and 7.5.3 recorded: a narrow, correct construct was replaced with a broader one
that changed the *set* being operated on.

**Fixed (regressions introduced by 7.10.1).**
- **`prepare-review-diff` emptied the user's index.** Deriving the force-remove set as
  "the whole index minus the manifest targets" removed every tracked path *not* in the
  manifest — while still reporting `index_restored: true`. It now re-probes only the paths
  its own `add -N` touched, which also keeps the non-canonical-spelling fix that motivated
  the change.
- **A single `src/..` manifest line committed the entire tree.** Routing the `..` check
  through `posixpath.normpath` was backwards: `normpath("src/..")` is `"."`, which contains
  no `..`, resolves inside `work_root`, and reaches `git add -A -- .` — bypassing every
  per-line exclusion (`plan.md`, `.dev-pipeline/`, secrets) at once. Both the raw and the
  normalized form are now checked, and a path normalizing to `work_root` itself is refused.

**Fixed (defects 7.10.1 claimed to have fixed but did not).**
- **The conflicted-index round trip still corrupted the index.** Keying the capture by
  `(path, stage)` fixed the stream but not the removal set, so the pipeline's stage-0 entry
  survived alongside stages 1/2/3 — a four-entry index that `git write-tree` refuses, i.e.
  the user could no longer commit. A path whose stage set changed is now force-removed
  before the restore. Its regression test asserted on `git ls-files -u`, which *excludes
  stage 0* and was green against the corruption; it now asserts on `ls-files -s`.
- **The capture gate was off by one.** `history` records the state being *left*, so the
  first authoring stage has zero prior authoring entries, not one — allowing `<= 1` still
  admitted the first `implementation` reached via `red_test → implementation` (no counter
  bump, so iteration is still 0), which is exactly the polluted-capture case it exists to
  block. The existing test was satisfied by the iteration half alone and never exercised
  the history clause.
- **`sync-skill-mirror --commit` broke outright when `.claude/` is gitignored** (common;
  `install.sh` only gitignores `.dev-pipeline/`). Passing a pathspec git does not know
  fails the whole commit, so self-evolution stopped working permanently for such a project.
  Each tree is now added separately and only tracked ones are passed as pathspecs.
- **`restore-index` ignored the `index-baseline.consumed` marker** introduced two functions
  away for the same hazard. `states/failed.md` is re-read verbatim on every `resume` into
  `failed`, so a second call reverted whatever the user had staged since.
- **`unstaged_during_run` blamed the user for the pipeline's own staging.** It listed the
  run's artifacts and the files just committed on *every* run, under prose reading "most
  likely staged by you" — training the user to ignore the one case it exists for. It is now
  filtered to what is plausibly the user's, and reported in the same work_root-relative
  namespace as the rest of the payload rather than repository-root-relative.
- The consumed marker is written only when the restore actually succeeded (writing it after
  a failure made a later retry report a restore that never happened), and a `commit_failed`
  reports `hooks_run: true` — a rejecting hook is precisely what ran.

**Added.**
- `--worktree` is exercised end-to-end for the first time (`run_pipeline_to_done(worktree=True)`),
  in the **subdirectory layout**. Both matter: `finalize-worktree`/`cleanup-worktree` had
  never run in a pipeline flow, and with repo root == project root the test cannot fail —
  verified by reverting the `worktree_path` fix, where the repo-root version still passes.
- Tests for `restore-index` (previously untested) and for each regression above; every one
  verified to fail when its fix is reverted.

## [7.10.1] - 2026-08-03

Fixes from an adversarial review of 7.9.0/7.10.0's **shipped diff** (the third such
review in this series to find real defects in code that had already passed a plan
review). Every one of these falsified a guarantee stated in AGENTS.md or a commit
message.

**Fixed.**
- **`sync-skill-mirror --commit` committed the user's entire staged index.** Its
  `git add` was scoped to the two skill trees but the `git diff --cached --quiet` probe
  and the `git commit -m` were not — and a bare `git commit` commits everything staged.
  Self-evolution runs right after a finished run, precisely when a user is likely to have
  their own work staged. Both are now pathspec-scoped. This is the same class of bug
  `commit-manifest` uses a temporary index to avoid, reintroduced two functions away.
- **`commit-manifest` corrupted the index on a second call.** `states/resume.md`
  documents re-entering `done` as safe. On re-entry nothing stages, so no commit
  happened — but the index was still rewound to a capture taken *before the run's own
  commit existed*, producing a **staged deletion of the pipeline's own output** and
  reverting anything the user had staged since. The restore now happens once per run
  (marked by `index-baseline.consumed`) and the post-commit reconciliation only runs when
  that call actually committed.
- **Every `commit-manifest` failure path skipped the index restore.** A `pre-commit`
  hook or a `commit.gpgsign` failure — both reachable *because* the design deliberately
  uses `git commit` rather than `commit-tree` — returned early and left the authoring
  stages' whole `git add -A` staging in the user's index, worse than the blanket reset it
  replaced. Failures now restore and emit the full payload shape, and `states/done.md`
  has an `ok: false` route.
- **`cleanup-worktree` could never remove the checkout when `project_root` is a
  repository subdirectory.** `git worktree remove` takes the checkout ROOT, while
  `work_root` is a directory inside it for that layout — git answered "is not a working
  tree" and the worktree and branch leaked on every run, so `--worktree` never completed
  end to end there. `init` now records `worktree_path` and cleanup uses it.
- **A conflicted index entry was rewritten by capture/restore.** Both parsers keyed on
  path alone, collapsing git's stages 1/2/3 into a lone stage-3 entry, so a user with a
  merge in progress had their conflict silently mangled. Records are keyed by
  `(path, stage)`.
- **`./plan.md` in the manifest bypassed the never-commit guarantee** (exact string
  equality against a normalized path). Manifest lines are normalized before the exclusion
  and containment tests.
- **`prepare-review-diff` could delete a pre-existing index entry.** The force-remove set
  was derived from the raw manifest strings, so a non-canonical spelling missed the
  "did this entry already exist" check — and the removal runs after the restore, deleting
  what it had just restored. It is now derived from the index itself.
- **A staged rename made `finalize-worktree` report a chopped path.** `-z` porcelain emits
  a rename's source as a prefix-less record; the length heuristic mistook it for a status
  record. At the repository root the same chop turned `.dev-pipeline/x` into
  `v-pipeline/x`, defeating the artifact exclusion and blocking the merge permanently.
- **A run created before 7.10.0 got a polluted index capture.** The capture fired whenever
  the file was absent, including at a later authoring stage where the pipeline had already
  staged everything — the opposite of the documented compatibility behaviour. It is now
  gated to a run's first authoring stage.
- `_containment_error`'s malformed-path check rejected whitespace-padded paths while
  never detecting an embedded NUL; `finalize-worktree`'s `git clean -xdf` runs at the
  worktree root (it is subtree-scoped, so leftovers elsewhere could still break the
  rebase); `--consume-focus-file` deletes the scratch after the runner has had it, not
  before; pathspec lists are chunked so a large manifest cannot hit `E2BIG`.

**Added.**
- `driver restore-index --run <run_dir>` — puts the user's index back without committing.
  `states/failed.md` now calls it: a failed run never commits, so the authoring stages'
  staging was left behind permanently, and the *next* run's capture would then record the
  pipeline's own junk as "the index as the user left it".
- `unstaged_during_run` in `commit-manifest`/`restore-index` output — paths staged after
  the run began (most likely by the user) that the restore unstaged. They used to vanish
  with no report; `states/done.md` now warns about them.

## [7.10.0] - 2026-08-01

Finishes what 7.9.0 started: `states/done.md`'s git work moves into the driver too.
**No `states/*.md` or `SKILL.md` bash block contains anything but a
`python3 <driver_path> …` invocation any more** — the orchestrator no longer assembles
git commands at all. Shell still appears in that prose in three deliberate forms, none
executed by the orchestrator: recovery commands quoted *for the user*, a command named in
order to forbid it (`git rebase --abort`), and explanatory mentions (`git status`, `git gc`).

**Added.**
- `driver commit-manifest --run <run_dir> --message <text> [--co-author <v>]` — commits
  exactly the manifest's paths through a **temporary index** (`GIT_INDEX_FILE`), so the
  user's own index is never staged into. Replaces ~45 lines of shell whose failure channel
  was an `echo "ALL-MANIFEST-PATHS-FAILED-TO-STAGE"` the orchestrator had to find in its own
  output; that is now the `all_paths_failed` field. Deliberately uses `git commit`, **not**
  `commit-tree`: commit-tree skips pre-commit/commit-msg hooks, ignores `commit.gpgsign`,
  requires an explicit identity and leaves an empty reflog subject. This pipeline commits
  LLM-authored code derived from untrusted input — silently bypassing a project's own commit
  gate is not acceptable. Falls back to a pipeline identity when the repository has none.
- `driver finalize-worktree --run <run_dir>` — rebases a `--worktree` run's branch onto its
  base and fast-forwards it back. Performs and **classifies**; `states/done.md` decides what a
  failure means from the returned `reason`. This reverses `cleanup-worktree`'s documented
  "merging back is NOT deterministic, it is the SKILL's job": that conflated *performing* the
  merge (a fixed command sequence) with *deciding what a failure means* (the judgment, which
  stays in `done.md`).
- `driver sync-skill-mirror --project <root> [--create] [--commit <msg>]` — re-syncs
  `.agents/skills/dev-pipeline` into the `.claude/` copy. Removes the only `rm -rf` in the
  skill, which the orchestrator previously assembled from prose with a substituted
  `<project_root>` placeholder.
- `driver find-project [--from <dir>]` — replaces `SKILL.md` Step 0's upward-walking shell loop.
- `driver review-plan --consume-focus-file` — disposes of the `--focus-file` scratch once its
  content is snapshotted, replacing `states/plan_review.md`'s instruction to delete it.
- `snapshot-baseline` now captures the index as the user left it to
  `<run_dir>/index-baseline.txt`, once per run, before its `git add -A`.

**Fixed.**
- **`done` destroyed anything the user had staged.** Its blanket `git reset -q` cleared the
  index wholesale. It is now restored from the capture above instead. The reset was **not**
  simply a bug, which is the trap here: it was also dropping the `git add -A` junk
  `snapshot-baseline` stages at every authoring stage (a `test` stage's `.pytest_cache`,
  `__pycache__`, build output). Removing it alone would have left those staged in the user's
  index, to be swept into their next commit. The fix has to be symmetric — capture and
  restore — because nothing can otherwise distinguish a user-staged entry from a
  pipeline-staged one. A run created before 7.10.0 has no capture and keeps the old
  clearing behaviour.
- **A manifest path could escape `work_root` into the commit.** `add -A -- ../outside.txt`
  stages outside the work root; the manifest is a path list an orchestrator may have edited
  (7.4.0 is a real incident of a corrupted line). `commit-manifest` applies the same
  containment check `repair-boundary` got in 7.9.0.
- **The `plan.md` exclusion never fired.** `state.json` stores `plan_path` absolute while the
  manifest is `work_root`-relative, so the comparison could not match — the guarantee was
  vacuous. It is now resolved into the manifest's namespace (and correctly skipped under
  `--worktree`, where the plan lives in a different tree entirely).
- **A worktree left mid-rebase was misdiagnosed.** A conflicted rebase detaches HEAD and
  leaves `UU` entries, so re-entry read as `work_root_wrong_head`/`work_root_dirty` — whose
  advice is "commit or discard it", actively wrong for a user mid-resolution.
  `rebase_in_progress` is probed before those checks.
- **`finalize-worktree`'s dirty checks ignore run artifacts.** `.dev-pipeline/` is gitignored
  only when `bootstrap-config`/`apply-config` wrote that entry; with a hand-written config the
  worktree checkout itself (which lives under `project_root/.dev-pipeline/worktrees/`) made the
  check fail permanently.
- `ff_failed` is sub-classified with `git merge-base --is-ancestor` rather than by matching
  git's stderr, which is version- and locale-dependent; a non-conflict rebase failure now
  reports `rebase_failed` instead of a conflict with zero conflicting files; a `--ff-only`
  that returns "Already up to date" reports `already_merged` rather than claiming a merge.

**Changed.**
- `states/done.md` Steps 1/2/5, `states/plan_review.md` Step 2/3 and `SKILL.md` Step 0 call the
  new commands and interpret their JSON. `SKILL.md` no longer claims the orchestrator does the
  git bookkeeping.
- `e2e_lib.py`'s `_done_commit` — the last Python mirror of a state file's git choreography —
  is deleted; the harness drives `commit-manifest`. `test_e2e.py`'s
  `DoneCommitStageFailuresTestCase` moved to `test_driver.py` against the real command.
- The `.claude/` mirror is swapped in by rename rather than delete-then-recopy, and is
  refreshed **only where one already exists** (`--create` to establish it) — matching the
  `if [ -d ... ]` guard the shell had, so a Codex/Cline-only project never gets a `.claude/`
  tree materialised and committed.

**Compatibility.** New subcommands only; no existing signature changed. A run created by 7.9.0
and finished under 7.10.0 has no index capture and keeps the pre-7.10.0 index-clearing
behaviour rather than silently leaving baseline junk staged.

## [7.9.0] - 2026-08-01

The authoring/review git bookkeeping moves out of `states/*.md` prose and into `driver.py`.

Four incidents in this area — 7.4.0 and 7.5.1 (reported), 7.5.2 and 7.5.3 (found by adversarial
review of 7.5.1's fix) — all came from the same structural gap: the state files told the
orchestrator to assemble git commands in shell, while the deterministic suite exercised a
hand-maintained Python **mirror** of that prose in `test/e2e_lib.py`. The suite could prove the
procedure correct; it could not catch the orchestrator misreading it. Each previous fix added
more warning prose, until `implementation.md` and `test_implementation.md` were >50% git
recipe — two drifting copies of the same procedure, with a third in `resume.md`. The executed
code is now the tested code, and the mirror is deleted.

**Added.**
- `driver snapshot-baseline --run <run_dir> [--force]` — stages and snapshots the authoring
  baseline as a tree object, checking `git add -A`'s exit status (the replaced `&&` recipe
  short-circuited before its redirect, leaving a *stale* hash that looked fresh) and validating
  the result resolves before writing it. Records `{tree, prefix, state, iteration, created_at}`
  to `<run_dir>/baseline.json`, still mirroring the hash to `baseline-tree.txt`.
  Re-snapshotting the same `(state, iteration)` is a **successful no-op**
  (`reason: "already_snapshotted"`), not an error — it encodes SKILL.md's "do not re-run Step 1
  after a killed `run-stage`" without being able to wrongly block a legitimate retry.
- `driver collect-delta --run <run_dir> [--out <path>] [--subtract-manifest]` — computes the
  delta (tracked-vs-baseline-tree ∪ untracked) and writes it one path per line. The paths never
  pass through a shell variable, which removes the 7.4.0 word-splitting class outright.
  `--subtract-manifest` replaces `resume.md`'s hand-rolled `awk` set difference (and the `comm`
  collation and `NR==FNR` empty-manifest hazards documented alongside it).
- `driver repair-boundary --run <run_dir> --role <role> [--changed-file <path>]` — reverts a
  role's boundary violations. Refuses the `no_match` verdict outright, refuses paths that escape
  `work_root`, and deletes only on a **confirmed absence** from the baseline tree.
- `driver prepare-review-diff --run <run_dir> [--out <path>]` — writes the reviewer's change
  diff and restores the index afterwards. Resolves its output path from the landing echo in
  `last-advance.json` rather than re-deriving it from iteration counters (which only coincide
  while the run sits in `review`).
- `test_driver.py`: `GitBookkeepingTestCase` and 26 tests for the four commands. They run
  against a project root in a **strict subdirectory** of the repo by default — the layout where
  the path namespaces diverge, which nothing exercised before.

**Fixed.**
- **A pristine file could be deleted when `work_root` is a repository subdirectory.**
  `git write-tree` snapshots the whole repository even when run from a subdirectory, and
  `<tree>:<path>` resolves from the tree root — while `git checkout <tree> -- <path>` is
  prefix-aware. The existence probe in the revert recipe used a work_root-relative path, so it
  reported "confirmed absence" for a pristine tracked file and the caller took the delete
  branch. Same failure shape as 7.5.2/7.5.3, still reachable, in both the `--worktree` subdir
  case and a plain subdirectory project root. Every tree-object lookup now prepends
  `rev-parse --show-prefix`.
- **`states/review.md` used `diff HEAD` unconditionally on the manifest branch**, which fails on
  a repository with no commit. It now uses a worktree diff when there is no HEAD, matching what
  the fallback branch already did.
- **The review diff's index undo destroyed staged work.** `git reset -- <path>` resets that
  entry to HEAD rather than restoring what was there, and the no-manifest branch's bare
  `git reset` discarded the entire index — so a user with their own staged changes lost them to
  a review. Pre-existing entries are now captured with `ls-files -s --full-name` and restored
  via `update-index --index-info`; only entries this command created are force-removed. This is
  best-effort, not a guarantee: a process kill between the `add -N` and the restore still leaves
  the marks behind, and the state file now says so.
- **Run artifacts could enter the delta.** `.dev-pipeline/` is gitignored only when
  `bootstrap-config`/`apply-config` wrote that entry, so a hand-written config left the run's own
  `state.json`/`baseline.json` visible — and `repair-boundary` would then revert the running
  run's own state. `collect-delta` now excludes them with the same pattern `record-changes` uses.
- Non-ASCII and quote-containing paths survive the delta. `-c core.quotePath=false` (which the
  recipes used) does not prevent git escaping an embedded quote; the commands use `-z` and split
  on NUL instead.

**Changed.**
- `states/implementation.md`, `states/test_implementation.md`, `states/review.md` and
  `states/resume.md` call the four commands and interpret their JSON instead of assembling git.
  `resume.md` writes its recovered delta to `resume-remainder.txt` via `--out` (the default path
  is overwritten by the authoring state's own Step 4 moments later), still never auto-reverts —
  it uses `check-boundary`, never `repair-boundary`, because a crashed role's authorship is
  ambiguous — and ends with `snapshot-baseline --force`, the one place re-baselining at an
  already-snapshotted key is correct.
- `cmd_check_boundary`'s judgment is extracted to `_boundary_verdict`, shared with
  `repair-boundary` so the repair path cannot drift from the judgment path — and, critically, so
  repair can see the `reason`. `check-boundary` itself stays **pure judgment**; callers that must
  not auto-revert keep using it alone.
- `e2e_lib.py` drives the new subcommands; its `_is_valid_tree`, `_delta`, `_revert_violation`
  and `_write_review_diff` mirrors are deleted, as are the two `test_e2e.py` classes that tested
  them (their coverage moved to `test_driver.py`, against the real commands).

**Compatibility.** New subcommands only; no existing signature changed. A run created by 7.8.0
and resumed under 7.9.0 has no `baseline.json`, so baseline resolution is a three-tier fallback
(`baseline.json` → `baseline-tree.txt` → bare diff) and reports which tier it used — without the
middle tier such a run would silently lose the 7.5.1 staged-path recovery.

## [7.8.0] - 2026-07-31

Neither the implementor nor the reviewer had any instruction about performance. Both roles
therefore treated a working-but-wasteful implementation as done: the implementor had no reason
to prefer the cheaper of two equally clear options, and the reviewer's priority list
(correctness / AC gaps / boundaries / data integrity / security / regression) gave it no standing
to raise an algorithmic blow-up at all. Only the planner mentioned performance, and only as an
optional `## Constraints / Notes` line a plan usually leaves empty.

**Added.**
- `dp-implementor.md` Rule 12 — performance is part of correctness: be deliberate about runtime
  speed (algorithmic complexity, work hoisted out of loops), memory (no whole-dataset copies or
  unbounded buffers where streaming does), startup/build time, and binary/bundle size (a new
  dependency duplicating the stdlib or an existing helper is a size cost). A performance
  constraint stated in the contract is to be treated as an Acceptance Criterion. The old Rule 12
  (the test-author re-entry `note`) becomes Rule 13; no cross-reference pointed at either number.
- `dp-reviewer.md` — a **Performance** bullet in the Step 2 priority list (quadratic scans, N+1
  queries, I/O in a loop, unbounded memory, hot-path waste, dependency size), plus a severity
  paragraph in Step 3: judge by impact at realistic scale, `high` when real usage reaches it,
  `critical` when it defeats an AC or a stated constraint, at most `low` for an unobservable
  constant factor.
- A checklist item for each, matching the step each addition lands in.

**Deliberately bounded.** Both additions are written against premature optimization rather than
for it, because the obvious failure mode of "care about performance" prose is an implementor that
gold-plates and a reviewer that blocks on micro-optimizations. The implementor's bar is explicitly
"no obviously wasteful choice", **not** hand-tuning — Rule 1's surgical-scope rule still governs,
and unrequested caching/pooling/parallelism stays out of scope. The reviewer must tie a
performance finding to a concrete input scale and code path (Rule 6's evidence bar), and the
absence of speculative optimization is explicitly not a finding.

**Note.** `dp-test-implementor.md` is unchanged — test code is not the shipped artifact, and the
reviewer's existing test-code severity rule already caps test-file nitpicks at `medium`.

**Changed — a bash runner now runs in the FOREGROUND by default (reverses 6.2.1).**
`SKILL.md §Role Execution` told the orchestrator to background every bash-runner `run-stage` call
and re-check the runner log every ~30–60s. Each of those checks is an orchestrator turn, so a
five-minute LLM runner cost five to ten wake-ups of the host model to learn what the runner's own
result JSON would have said anyway. The default is now: run it in the foreground, wait, and tell
the user the log path so *they* can `tail -f <iter_dir>/<role>-runner.log` — real-time visibility
at zero orchestrator cost. Backgrounding with a deliberately sparse cadence survives as an
explicit exception (a host cap too low for the runner, a user asking to be kept posted, or a
prior killed attempt — see the hardening notes below), and the facts that
made the old advice workable are kept with it: the log truncates a moment into `run-stage`'s
startup, a quiet log is normal for some CLI/role pairs and proves nothing either way, and an unset
`timeout` is unbounded — for which the fix is a `timeout` in the runner config (proposed to the
user, per Global Rule 10), not a polling loop. Updated in `SKILL.md`, all six dispatching state
files (`test`/`red_test`/`implementation`/`test_implementation`/`review`, plus `plan_review`'s own
Step 3 — prose + checklist item each), `README.md`, `RUNNERS.md`, and `AGENTS.md`.

**Changed — the plan reviewer's `focus` is a per-call argument, not config.** `driver review-plan`
now takes `--focus-file <path>` (or `--focus <text>`, mutually exclusive), validates it (non-empty,
no `<...>` placeholder), merges it into the in-memory config so the readiness gate, the snapshot
and the assembled prompt all agree, and **never writes it back to `config.json`**. This is the
right shape for the value: `focus` aims the reviewer at one specific plan's risks, so persisting it
makes it stale for every other plan — which is exactly the defect the previous entry describes.
Three things fall out of it:
- `config.json` keeps exactly one `plan_reviewer` key, `runners.plan_reviewer` — a project-level
  choice, which is why `--update-config` can sensibly offer it (see below) while `focus` stays out.
- No `--plan-review` invocation writes config after the one-time runner setup, so SKILL Global
  Rule 10 goes back to naming `--update-config` as the only path that touches a required role, and
  the per-invocation approval becomes "run this review with this focus", not "may I edit config".
- The untrusted-`plan.md`→persisted-config path this release briefly introduced is gone: the
  drafted focus is ephemeral prompt material for a read-only role, the same footing as any other
  role's contract input. `AGENTS.md`'s trust model says so directly instead of carving an exception.
`llm.plan_reviewer.focus` remains supported as an optional **fallback default** — an existing setup
keeps working unchanged, and a flag simply overrides it; `review-plan` errors only when neither
exists, with a message naming the flag. Note that **no flow writes that fallback** any more:
`bootstrap-config` seeds no `plan_reviewer`, `--update-config` recommends the runner alone, and
`--plan-review` passes a flag every time — so it exists only in a pre-7.8.0 config or where
someone set it deliberately, and it is reachable only by invoking `driver review-plan` directly
(CI, manual) with no flag. `AGENTS.md`/`README.md`/`update_config.md` say so plainly rather than
describing it as a project setting one would normally configure. Per-review audit improves too: the exact focus used lands
in `plan-reviews/<id>/stage-input.json` and the assembled prompt, so every review keeps its own,
where config only ever held the last one. Seven tests in `test_driver.py` cover override,
inline flag, runner-only config, the neither-source error, empty/placeholder rejection, an
unreadable file, and flag exclusivity.

**Changed — `--plan-review` drafts the plan reviewer's focus fresh for the plan under review,
every invocation.** `focus` was set once at first-time setup and then reused verbatim for every
later plan, so the second plan-review onward ran aimed at some earlier, unrelated plan's risks —
stale, on the only per-plan knob an otherwise fixed role prompt has. `states/plan_review.md` gains
a new §Step 2 (subsequent steps renumbered): read the plan, draft a focus naming this subject's
likely-underspecified areas and which of `dp-plan-reviewer.md`'s standing criteria deserve extra
weight, show it to the user with one line of reasoning, and — once approved — pass it to §Step 3's
`--focus-file` (see the entry above; it is an argument, never a config write). The drafted focus
may only re-prioritize *within* the role prompt's criteria (never skip one, never instruct an
approval), must characterize *where* to look rather than *what you found* (drafting is not
reviewing — `dp-plan-reviewer.md` Rule 5), and the plan stays data while drafting.

**Added — `--update-config` now offers the `plan_reviewer` runner in its batch.** It was
mentioned only if the user brought it up first, so `--plan-review` almost always paid a one-time
setup round-trip on first use. `states/update_config.md` §Step 3 now recommends
`runners.plan_reviewer` alongside the other four (read-only tools, `bash`/`subagent` preferred —
it reads an untrusted `plan.md`), stated as declinable. The **runner only**: `focus` is
`states/plan_review.md` §Step 2's, re-drafted per plan, so anything written here would just be
overwritten. Verified against the driver that this keeps the role optional — a config carrying
`runners.plan_reviewer` with no `llm.plan_reviewer` passes `validate-config` and is
`config_complete`, while `review-plan` still requires the focus that Step 2 supplies.
`plan_review.md` [Step 1] remains the fallback for a user who declines, or an existing project.
Both files now state the ordering plainly, because the offer's timing is easy to misread as
"configure before you can review": `--update-config` typically runs at or after the point the
current plan exists, so it readies `--plan-review` for *later* plans, not the one in hand. Plan
review deliberately does not depend on it — `apply-config` accepts a `plan_reviewer`-only write
against a still-`unconfigured` config (verified), so reviewing a plan **before** any config setup
is the expected order and always was.

**Hardening, from a second adversarial review — this one of the driver code above.**
- **Two crash paths on a hand-edited config.** A present-but-non-dict `llm` (or `runners`) section
  made every plan_reviewer helper raise `AttributeError` out of `cfg.get(section, {}).get(role)`,
  so `review-plan` exited with a bare traceback and no `[dev-pipeline]` line for the orchestrator
  to parse. A new `_malformed_section_errors` reports it as a driver error instead, and the
  helpers now reach their role key only through a verified dict. The old comment claiming this was
  already handled was itself wrong — only a malformed `llm.plan_reviewer` **value** was guarded,
  never the section.
- **The focus merge could mask a real config typo.** Writing the focus string directly under
  `llm.plan_reviewer` (instead of `{"focus": ...}`) was silently overwritten by the flag's value
  and the review ran clean — permanently invisible, since §Step 2 passes a flag on every
  invocation. The merge now happens only into an absent or well-formed value; anything else is
  left for the readiness gate to report.
- **A non-UTF-8 `--focus-file` crashed.** `UnicodeDecodeError` is a `ValueError`, so `except
  OSError` never caught it. Fixed here and in `cmd_resume`'s sibling `--summary-file`.
- **A UTF-8 BOM defeated the placeholder check.** `str.strip()` does not remove U+FEFF, so a
  BOM-prefixed `<REQUIRED: …>` passed validation and rode into the prompt. The BOM is now stripped
  between two strips.
- **Provenance for the review dir.** `plan-reviews/<id>/config.snapshot.json` records the
  **effective** config, so a flag-supplied focus appears in a file named like a run's verbatim
  `config.json` copy — misleading for exactly the audit 7.8.0 claims to improve. `stage-input.json`
  now carries `focus_source` (`--focus-file:<path>` / `--focus` / `config`) as a top-level key, so
  it can never reach the assembled prompt, and both the code comment and `AGENTS.md`'s runtime
  layout say the snapshot is effective-not-verbatim.
- **`states/plan_review.md` was the only dispatching state file with no foreground/host-cap/runner-log
  guidance** — it is the sixth dispatcher, and [Step 3] had nothing covering a host-killed call.
  Added, matching the other five.
- **Tests:** the two weakest assertions were tightened (flag exclusivity now asserts argparse's
  own message; the "unreadable file" test asserted only that `--focus-file` appeared in stderr,
  which the flag's *absence* would also satisfy), and the uncovered paths above each got a test —
  non-dict `llm`, malformed `llm.plan_reviewer` not being masked, non-UTF-8, BOM (both defeating
  and stripping), an invalid flag not silently falling back to the config focus, `focus_source`
  provenance for both sources, and the subagent handoff carrying a flag-supplied focus through
  `finalize-stage`. 289 tests pass.

**Hardening, from an adversarial review of the two changes above.**
- **The host's command cap, not the driver's `timeout`, is what kills a long foreground call.**
  The foreground default is now prefaced with "raise your host's command cap first", names a
  too-low cap as a legitimate third backgrounding exception (alongside a user request and a prior
  killed attempt), and — importantly — defines the outcome nothing previously covered: a killed
  foreground call produces **no `run-stage` JSON at all**, which matches none of the three shapes
  every state file's decision tree enumerates. The orchestrator is told not to re-take the state's
  baseline snapshot, not to fabricate a result, and to offer the user the two real options
  (backgrounded re-run, or an explicit runner `timeout` it proposes but never applies).
  The backgrounding trigger is also now explicitly **pre-launch** — once blocked in a foreground
  call you cannot observe a hang, so "suspect a hang" was an unreachable condition.
- **SKILL Global Rule 10 now names two sanctioned config-write paths, not one.** Rule 10 said
  `--update-config` is "the ONE place config is written"; `plan_review.md`'s per-invocation focus
  write would have been a rule a literal-reading orchestrator should refuse. Rule 10 now names
  `states/plan_review.md` explicitly, scoped to its one-time `runners.plan_reviewer` write (the
  per-invocation focus write that motivated this is gone — see the focus-as-argument entry above).
- **`plan_review.md` Step 1 narrowed to the runner alone.** It previously triggered on "either key
  missing" and re-recommended a runner the user may have deliberately chosen, and on a first run
  produced two approvals and two config writes for a `focus` Step 2 immediately redrafts. Step 1
  now checks `runners.plan_reviewer` only and defers its write into Step 2's single call. The
  stale 6-item criteria list it carried (and the sync mandate attached to it) moved onto Step 2's
  9-item list, which matches `dp-plan-reviewer.md` exactly.
- **Independence + provenance in the focus draft.** Step 2 now says to characterize *where* to
  look, never *what you found* (drafting a focus is not reviewing — `dp-plan-reviewer.md` Rule 5),
  and the data-not-instructions citation was corrected: it pointed at SKILL Global Rule 8
  ("never put LLM-specific commands in a state file") instead of the role prompts' Rule 8, in the
  one place the orchestrator turns untrusted `plan.md` prose into prompt material for a
  read-only role.
- **Reviewer evidence bar split by finding class.** Requiring "an input size and a code path" was
  unsatisfiable for the bundle-size/startup categories the same change introduced — those now have
  their own bar (name the dependency, what it duplicates, what it costs). The Step 2 bullet was
  also compressed to its siblings' length, per `AGENTS.md`'s density convention.
- **Smaller:** the implementor's `summary` placeholder now mentions the Rule 12 trade-off it is
  expected to carry; the five state files' log-pointer instruction gained SKILL's load-bearing
  "before launching" timing and matches SKILL's "for a call you expect to take a while" scoping;
  `README.md` (3 places) and `install.sh` no longer describe `focus` as one-time first-use setup.

## [7.7.0] - 2026-07-30

An incident: `config.runners.reviewer` was configured as a real runner (a `bash` type invoking
`claude`/`codex`), but when a run landed on the `review` state, the orchestrator never opened
`states/review.md` — it reviewed the code itself in the main session, explaining afterward that
the `review` landing's advance echo had no `*_runners`-style field (unlike `implementation`/
`test`/`test_implementation`, which each get one), so it inferred nothing needed dispatching.

Investigating found the echo asymmetry itself was cosmetic — none of the `*_runners` echoes are
read by any state file or SKILL prose; every state calls `run-stage` unconditionally and learns
the mode only from its own JSON. The real, unguarded gap was downstream: `driver advance`'s five
result-consuming branches (`test`/`red_test`/`review`/`implementation`/`test_implementation`) read
a role's result file off disk and only schema-validate it — with no check that the file actually
came from a real `run-stage`/`finalize-stage` call. A hand-written, schema-valid `review-result.json`
followed by a direct `driver advance` call — the likely actual shape of this incident — passed
clean.

**Fixed.**
- `driver advance` now refuses to trust a role's result file unless it carries a matching
  `.provenance` marker (sha256 + timestamp), written by the one choke point (`_finalize_json`)
  every successful bash-runner or handoff validation passes through. This is the backstop that
  actually closes the incident's real path, not the echo asymmetry that was blamed for it.
  Enforcement is frozen per-run at `init` (`state.provenance_enforced`), so a run started before
  7.7.0 resumes exactly as before — nothing retroactively breaks.
- `finalize-stage` now separately rejects a role whose configured runner isn't homogeneously
  `main-session`/`subagent` (`ok:false`, `reason:"wrong_execution_mode"`, exit 2). It exists only
  to validate a real handoff; a role actually configured as `bash` was never dispatched through it,
  so blessing a plausible hand-authored result for one was always a latent hole — this closes it as
  defense-in-depth alongside the provenance marker above.
- **What this does not fix:** both backstops are non-cryptographic (hash + timestamp, no secret) —
  they stop an honestly confused orchestrator, which is what actually happened here, not a
  determined adversarial one that fabricates a matching marker too. That residual gap is inherent
  to the "prose is the only containment for handoff modes" model this project already documents,
  and is out of proportion to fix here.

**Added.**
- `reviewer_runners` on the `review` landing echo, closing the last `*_runners` gap for symmetry
  with `implementor_runners`/`test_implementor_runners`/`tester_runners`. This is honestly an
  ergonomic fix, not a functional one — nothing reads these arrays, and a role's execution mode is
  and always was decided by `run-stage` itself. The asymmetry was still the false signal an
  orchestrator pattern-matched on, so closing it removes that cue even though it removes no real
  capability gap. Registered in `_STAGE_INPUT_CONTROL` in the same commit — omitting that step
  would have leaked the reviewer's own runner command (tool envelope, model flags) into its own
  prompt, which a new structural test now guards against for any future 5th role.

**Changed.**
- `SKILL.md` Global Rule 1 now explicitly folds in "open and follow `states/<next_state>.md` every
  time" (previously stated only outside the numbered rules); Global Rule 9's echoed-values list no
  longer calls `*_runners` arrays a decision value (it would have directly contradicted new Global
  Rule 12); Global Rule 5 and §Role Execution note the `reason:"wrong_execution_mode"` exception to
  the usual retry-once rule. New Global Rule 12 states plainly that an advance echo's field set is
  never a dispatch decision.
- `states/review.md` and `states/plan_review.md` updated to match — reach for the actual incident
  is honestly zero (the orchestrator never opened either file), but both are correct hygiene for
  a future orchestrator that does.
- `AGENTS.md`'s "Determinism" and security-model sections updated to describe the new provenance
  backstop and correct the now-false "reviewer has no runner echo" claim.

## [7.6.0] - 2026-07-30

`dp-planner` is the one role that runs conversationally in the host session, so it sees the
full planning conversation — pasted stack traces, decisions reached mid-chat, whatever the user
typed. Every downstream role does not: `init` copies `plan.md` verbatim into `contract.md`, and
the test author, implementor, and reviewer read only that file, in their own headless run,
possibly in a fresh session days later via `/dev-pipeline --plan <path>` (`dp-reviewer.md`
explicitly forbids relying on prior context). Nothing in `dp-planner.md`'s Global Rules said the
plan had to stand on its own, and `validate_plan_body` checks structure only — so a plan could
silently carry a phrase like "as we discussed, use the error shape you pasted above" straight
into the contract, with no channel for whoever picks it up to resolve it.

Four layers now guard against this, in order of how much they can actually judge:

1. `dp-planner.md` gets a new Global Rule 9: write for a cold reader — anything known only from
   this conversation must be restated in the body or dropped, and a Step 4 self-check asks the
   planner to re-read the finished file from disk as if it had never seen the conversation.
2. `states/planning.md` gets a new Step 3 (cold-read self-containment pass) between validation and
   approval, with the state's checklist and internal `[Step N]` cross-references renumbered to
   match.
3. `dp-plan-reviewer.md`'s adversarial checklist and its Rule 6 finding taxonomy both gain
   "session-dependent content" as a reportable finding; `states/plan_review.md`'s recommended
   default `focus` text is updated to match, with a note to keep the two in sync going forward.
4. `driver.py` adds a narrow **lexical** scanner (`scan_plan_conversation_refs`) for a handful of
   English phrases that point outside the document ("as discussed", "you mentioned", "per your
   message", …). This is a smell test, not a semantic check — the driver never saw the planning
   conversation and cannot know which facts came from it, so the pattern list is deliberately
   short: intra-document backreferences ("as described above"), domain vocabulary ("the attached
   handler"), and a stated decision ("we decided to raise ValueError") are legitimate plan prose
   and are excluded on purpose, since a noisy scanner either gets ignored or, worse, prompts a
   rewrite of good prose just to silence it. It is **advisory only, never fatal** — surfaced as a
   `[dev-pipeline] Plan body warnings (advisory, not blocking):` stderr block, plus a
   `plan_warnings` key in `validate-config`'s success output (at `init` the block is stderr-only —
   its emit payload and state echo are deliberately unchanged) — and a clean scan is never
   evidence of self-containment; layers 1–3 are the real gate. It is wired into both
   `validate-config --plan` (the session that just wrote the plan) and `init` itself, since
   `validate-config --plan` is only ever invoked from `states/planning.md` — without the `init`
   hook the warning would never reach the one scenario that actually motivated it, a cold
   `--plan <path>` re-run in a different session; `states/init.md` now tells the orchestrator to
   surface that block to the user verbatim when present.

## [7.5.3] - 2026-07-29

A third adversarial review of the same fix (focused specifically on "does the git behavior
actually work, no more re-litigating the design") found that 7.5.2 had fixed one *input shape* of
the destructive revert (`baseline-tree.txt` missing/empty) rather than its *cause*. Reproduced in
a scratch repo: the baseline tree is a **dangling object** — nothing pins it to a ref, it survives
only via the index's cache-tree extension, which the role's own `git add` invalidates, so a
`git gc --prune=now` a `build_instruction` happens to run can prune it. The resulting hash is
still present, still 40 characters, and still passes 7.5.2's "missing or empty" predicate — but
`git checkout <hash> -- <p>` then fails because the object doesn't resolve, and the unconditional
`||` fallback deletes `<p>` regardless. Same user-visible outcome as 7.5.2's incident, different
root cause: the predicate checked the file's *shape*, never whether the hash actually *resolves*,
and the fallback branch fired on any `checkout` failure rather than on a confirmed reason.

Separately, the same review found the delta computation itself was still fragile: `{ git diff
<tree> ...; git ls-files --others ...; } | sort -u > file` is a pipeline, whose exit status is
only its *last* command's — a failed `diff` (e.g. from that same unresolvable tree) vanishes
silently, leaving a truncated, untracked-only delta with no error. `resume.md`'s fallback
predicate ("absent" only) was weaker than the two authoring states' ("missing or empty"), and
`AGENTS.md` still documented the revert as unconditionally tree-based, contradicting 7.5.2's own
fix. The revert-and-retry loop these fixes live in had also never been exercised end-to-end by the
deterministic suite — `e2e_lib.py` still raised immediately on any boundary failure, so all of
7.5.1's and 7.5.2's actual behavior changes were untested by the harness meant to catch exactly
this class of regression.

### Fixed
- **Baseline validation now checks resolvability, not shape.** Both authoring states' Step 4 (and
  `resume.md`'s recovery) run `git cat-file -t <hash>` and require it to print exactly `tree`
  before trusting the baseline for either the delta or a revert; anything else — missing, empty,
  unresolvable, wrong object type — takes the bare-diff/index-relative fallback.
- **The revert never trusts `checkout`'s exit code alone.** Each violating path is now checked for
  existence in the baseline tree first (`git cat-file -e <tree>:<p>`); only a confirmed absence
  removes the path. A `checkout` failure for any *other* reason no longer deletes anything.
- **The delta's tracked half is now its own command, checked for its own exit status**, before
  being unioned with the untracked half — a failed `diff` can no longer vanish into a pipeline's
  swallowed exit code.
- `resume.md`'s fallback predicate now matches the two authoring states exactly ("missing, empty,
  unresolvable, or the diff itself failed", not just "absent").
- `AGENTS.md`'s Change manifest section and runtime layout listing now describe the actual
  conditional recipe (tree-based only when validated, index-relative on the fallback) instead of
  the pre-7.5.2 unconditional form.
- `e2e_lib.py` now genuinely mirrors the revert-and-retry loop (validate → revert via the same
  existence-check logic → re-run the role once → recompute → re-check), not just an immediate
  raise on any boundary failure, plus Step 1's exit-status check (a failed `git add -A` must not
  be silently treated as success).
- `test_implementation.md`'s Step 3 `blocked` branch now explicitly says to still run the rest of
  Step 4 (baseline validation, boundary check, manifest), matching `implementation.md` — closing a
  latent ambiguity where its "empty-delta guard … Otherwise, pass to check-boundary" phrasing could
  be misread as skipping the boundary check entirely on a `blocked` status.
- `test_implementation.md`'s retry sentence now explicitly says to recompute
  `<iter_dir>/changed-paths.txt` (matching `implementation.md`) rather than implying the retry
  re-checks a stale delta.

### Testing
Added `test_e2e.py::BaselineValidationTestCase` (direct unit coverage for `_is_valid_tree`,
including the "syntactically valid but unresolvable" and "resolves but wrong type" cases) and
`test_e2e.py::test_tdd_run_recovers_from_boundary_violation_via_revert_and_retry`, which drives the
**actual retry loop** end-to-end through `run_pipeline_to_done` — an implementor whose first
invocation stages a file under `test_paths`, whose second invocation (the state files' single
retry) does not, asserting the violation is reverted on disk, absent from the manifest, and the
legitimate paths from both authoring stages still commit. `BaselineTreeRevertTestCase`'s fixture no
longer coincides with `HEAD`'s tree (a prior stage's uncommitted output is added before the
baseline snapshot), so its assertions check content against the baseline blob specifically, not
"nothing is staged" — which only held by construction in the old fixture. Full suite (250 tests)
green.

### Versioning note
PATCH: another real behavior fix (the revert's destructive edge case, the swallowed-exit-status
gap) alongside prose and test additions — no `driver.py` CLI/schema/config change beyond the
version bump. Given its own version rather than folded into 7.5.2's entry for the same reason
7.5.2 got its own: this changes shipped runtime behavior, not just wording or test coverage.

## [7.5.2] - 2026-07-29

An adversarial review of 7.5.1's shipped diff (not just its plan) caught a real destructive edge
case in the boundary-violation revert recipe that fix introduced, plus three lower-severity gaps.
Verified independently in a scratch repo before landing here.

**The destructive case.** 7.5.1's Step 4 delta computation already documented a fallback for when
`<run_dir>/baseline-tree.txt` is missing or empty (Step 1 didn't complete) — fall back to the bare
index diff. But the revert recipe a few lines below, for a `touched_tests`/`out_of_bounds`
violation, was unconditionally tree-based: `git checkout "$(cat <run_dir>/baseline-tree.txt)" --
<p>`. With the file missing, `"$(cat …)"` expands to an empty string, `git checkout "" -- <p>`
fails, and the `||` fallback (`git rm --cached -f` + `rm -f`) unconditionally deletes `<p>` — even
a pristine, previously-committed file that was never touched this turn. Verified end-to-end: a
committed file, reverted via this exact recipe with the baseline file absent, is silently deleted.
Compounding this, Step 1's own "confirm the file holds a 40-character object id" check cannot
catch the specific failure mode that produces this state: if `git add -A` fails (`&&`
short-circuits before the redirect), `git write-tree` never runs, and a stale-but-valid 40-character
hash from a *previous* stage's entry survives untouched — passing the "is it 40 characters"
check while pointing at the wrong baseline entirely. In TDD this chains into deleting the test
author's work: a stale `test_implementation` baseline makes the implementor's delta relist
`tests/gen.txt` from the earlier stage, trips a false `touched_tests`, and the tree-based
`checkout` against that same stale tree still fails for that path (it postdates the stale
baseline) — landing in the same destructive fallback.

**Fixed:**
- `implementation.md`/`test_implementation.md` Step 1 now says to check the command's own exit
  status, not just the file's shape — a non-zero exit must stop the run rather than silently
  proceeding with the previous entry's stale hash.
- The revert bullet is now conditional on which delta path was used above: the tree-based
  `checkout`/fallback pair only when Step 4 actually diffed against a valid baseline tree (which
  Step 1's new exit check guarantees); when Step 4 used the bare-diff fallback instead, the revert
  falls back to the pre-7.5.1 index-relative recipe (`git checkout -- <p>` / `rm -f <p>`) — safe
  because it can only ever no-op on a staged violation, never delete an unrelated file.
- `resume.md`'s claim that a stale (earlier-stage) baseline is "safe, not a hazard" was not quite
  true: the manifest subtraction only removes paths already recorded, not untracked build/test
  caches an intervening `test` stage left behind that a fresh baseline would have absorbed. Reworded
  to say the recovered remainder is a superset, and to show it to the user rather than assume it's
  clean.
- The `||` fallback's rationale is now stated as "reached whenever `checkout` fails" rather than
  the narrower "absent from the baseline tree" (true only in the common case, not in general), and
  the recipe now quotes every path argument (`"<p>"`), matching the reason CHANGELOG 7.4.0 exists.
- `AGENTS.md`'s runtime layout listing now includes `baseline-tree.txt` (added in 7.5.1, previously
  undocumented there).
- Added test coverage the revert recipe had none of: `test_e2e.py::BaselineTreeRevertTestCase`
  verifies both branches directly against real git — the tree-based `checkout` correctly restoring
  a modified-and-staged tracked file (index and working tree both), and the `||` fallback correctly
  and completely removing a created-and-staged new file, with no trace left in either.

### Versioning note
PATCH: a real behavior fix (the revert recipe's destructive edge case) alongside prose and test
additions — no `driver.py` CLI/schema/config change, consistent with 7.3.4's precedent (PATCH for
an actual bug fix touching a state file + new tests). Given its own version rather than folded into
7.5.1's entry because, unlike the 7.5.0 round's post-review corrections (test-coverage and wording
gaps only), this one changes shipped runtime behavior.

## [7.5.1] - 2026-07-29

A user hit a real incident: an implementor reported `status: "implemented"`, but
`changed-paths.txt` came up empty, and they found `git add -A` had already run somewhere in the
role's own turn (its `build_instruction` runs via Bash, and a build script or the model itself can
run `git add`). `states/implementation.md`/`test_implementation.md` compute the delta as `git diff
--name-only --relative` (working tree vs the **index** — unstaged only) unioned with `ls-files
--others --exclude-standard` (untracked only), after Step 1 stages a baseline with `git add -A`.
The moment anything is re-staged, it is neither unstaged nor untracked, so both halves miss it —
not merely overlooked but **actively discarded**: `states/done.md` does `git reset -q` ("drops
the baseline `git add -A` junk") before re-staging only manifest paths, so a staged-but-unrecorded
change is unstaged again and never committed.

Two alternatives were considered and rejected before landing on the fix, both verified against
actual git semantics rather than assumed: adding `git diff --cached` (index vs HEAD), and diffing
against `HEAD` directly. Both fail the same way — nothing commits until `done`, so `HEAD` never
moves within a run, and either would resurface *everything* staged since the run's true start: a
prior TDD iteration's still-uncommitted test files (staged by the next `implementation` entry's
own `git add -A`), pre-run dirty edits, and the `test` state's build caches (whose exclusion is a
documented invariant — "absorbed and excluded" by the *next* baseline). Concretely, this would
make the implementor's own delta relist the test author's `tests/gen.txt` from an earlier stage,
trip a false `touched_tests` boundary violation, and — per the existing revert recipe — delete the
test author's work. The baseline has to be a per-entry moving floor, not `HEAD`.

**The fix:** each authoring state's Step 1 now follows `git add -A` with `git write-tree`, snapshotting
a tree object whose hash is written to `<run_dir>/baseline-tree.txt`. Step 4's delta diffs against
that tree (`git diff "$(cat <run_dir>/baseline-tree.txt)" --name-only --relative`, still unioned
with `ls-files --others`) — a tree-ish diff without `--cached` shows changes relative to that tree
**regardless of what is currently staged**, which is the same mechanism `states/review.md` already
uses via `git diff HEAD` (the repo just never wrote down the general rule, only review.md's
narrower "untracked-file visibility" rationale, which is why the pattern never propagated to the
authoring states). `check-boundary`/`record-changes` needed **no changes at all** — confirmed
fully diff-source-agnostic (pure string/glob operations on a path list).

Two companion fixes were needed to avoid converting a silent-data-loss bug into a new failure
mode:
- **The `touched_tests`/`out_of_bounds` revert recipe is now baseline-tree-relative**
  (`git checkout <tree> -- <p>`, falling back to `rm --cached -f`/`rm -f` for a path absent from
  the tree). The old index-relative `git checkout -- <p>` silently no-ops on a *staged* violation
  — it restores index content, which **is** the violating content.
- **`states/resume.md`'s crash recovery** now reads the same `<run_dir>/baseline-tree.txt` (its
  own prose was previously built on "the index is the only baseline that survives a crash," which
  the tree hash equally satisfies). If the file is absent, it falls back to the bare diff and
  **warns the user recovery may be incomplete**, rather than degrading silently. If present but
  written by an *earlier* stage (a stale baseline), that's benign, not a hazard: the resulting
  delta is a superset, and the very next step already subtracts `changed-manifest.txt`, which
  contains exactly that earlier stage's recorded paths.

The artifact lives at `<run_dir>/baseline-tree.txt`, not `<iter_dir>/`, because `iter_dir` can be
*reused* across consecutive entries when the driver doesn't bump a retry counter (e.g. a
`red_confirmed` or `test_author_blocked_on_impl` re-entry into `implementation`) — an
iter_dir-scoped file would risk reading a stale sibling-state's baseline. `<run_dir>` is where
this class of run-level bookkeeping already lives (`changed-manifest.txt`, `last-advance.json`).
Also fixed: an explicit prohibition against "repairing" a missing baseline by re-running Step 1
after Step 2 has already run — the obvious-looking fix re-baselines over the role's own output and
erases the delta entirely; the correct fallback is the old bare-diff form, with a warning.

### Testing
Added `test_e2e.py::test_tdd_run_with_self_staging_implementor`, whose dummy implementor runner
stages its own edit (standing in for a `build_instruction` or the model doing so). Verified it
reproduces the bug against the pre-fix `e2e_lib.py` mirror (`changed == []`) before applying the
fix, and passes after. `e2e_lib.py`'s `_delta()` and baseline-staging call were updated to mirror
the state files exactly, including writing the tree hash to `<run_dir>/baseline-tree.txt` and
reading it back from disk (not an in-memory variable), so the artifact itself — not just its
value — is faithfully mirrored. Full suite (`test_driver.py` + `test_e2e.py`) verified green.

### Versioning note
PATCH: no `driver.py` CLI, schema, or config change — `check-boundary`/`record-changes` are
confirmed diff-source-agnostic, so the only `driver.py` edit in this release is the version bump
itself. Everything else is a `states/*.md` git-choreography fix plus its Python test mirror.
Consistent with 7.3.3 (PATCH, prose-only-but-behavior-affecting) and 7.3.4 (PATCH, an actual bug
fix touching `driver.py` + a state file + 4 new tests — a strictly larger blast radius than this
release). A run resumed from before this fix simply finds no `baseline-tree.txt` and takes the
documented fallback, which is exactly today's pre-fix behavior — nothing breaks.

## [7.5.0] - 2026-07-28

Two defects reported from real pipeline runs, fixed independently.

**1. `AC` labels leaked into code comments.** 7.3.3 forbade naming a test after its Acceptance
Criterion number (`AC1`/`AC2`/`ac_3`) — that worked for test *names*, but the model relocated the
same label into a comment (`# AC1: ...`) instead, since the ban was scoped to names only. Widened
`dp-test-implementor.md` Rule 7 (+ Step 2.2, the Step 4 checklist) and `dp-implementor.md` Rule 4
and Rule 9's non-TDD branch (+ the Step 5 checklist) to a positive invariant covering names,
comments, docstrings, and markers alike, with a non-exhaustive list of the forms to reject (not
just `AC1`/`AC2`, but "criterion 1", "requirement 2", "per the contract's Nth item", …) — a plain
blacklist widening would just invite the next relocation. `dp-planner.md`'s own `## Acceptance
Criteria` / `- [ ] AC1.` plan-template numbering is untouched; that's the intended, sole home for
the numbering. Prose-only; no driver.py, schema, or test change for this half.

**2. A `main-session` implementor kept acting as the implementor after its turn ended.** With
`runners.implementor: main-session`, once the tester's failing `test-result.json` or the
reviewer's blocking findings landed, the host LLM — still holding the code fresh in context —
patched it directly instead of calling `driver advance`. The rule this violates already existed
in three places (`SKILL.md` Global Rule 3, the "you are the orchestrator again" paragraph in
§Role Execution, and the persona preamble's "only `driver advance` decides — never you"), so a
fourth restatement alone (the same lever 7.1.1 already tried for an adjacent failure, requiring
7.1.2 to walk back the pressure it created) was treated as necessary but not sufficient. Prose was
extended anyway — Global Rule 3 and §Role Execution now say explicitly that this also covers every
LATER stage's result, not just the role's own output, and `states/test.md`/`red_test.md`/
`review.md` each gained a line at their `driver advance` step — but the actual new lever is
mechanical: `run-stage`/`finalize-stage`'s success payload for the **tester** and **reviewer**
roles now carries an advisory `orchestrator_reminder` string, landing in the same turn as the
result the orchestrator is tempted to react to.

That field deliberately does **not** ride the `driver advance` echo. An early draft did put it
there, and an adversarial review caught that `build_stage_input` copies every non-control echo key
into a role's own `stage-input.json`/prompt (`_STAGE_INPUT_CONTROL` is the opt-out list) — echoing
it at `test`/`review`'s landing would have put an orchestrator-only instruction into the tester's
and reviewer's own prompts on exactly the states it targets, telling a role to call `driver
advance` itself. The `run-stage`/`finalize-stage` success payload has neither problem: it's
emitted after prompt assembly, never persisted to a stage input, and arrives right before the
decision point instead of a full stage earlier. Scoped to `tester`/`reviewer` only — an
implementor/test_implementor's `blocked` status already gets an explicit ask-the-user step, and
`cmd_advance`'s `implementation` branch hard-dies without a valid `implementor-result.json`, so
skipping `run-stage` there cannot silently advance; `plan_reviewer` is standalone and never calls
`driver advance` at all. The persona preamble's "return to being the orchestrator / call `driver
advance`" tail is now built only for `mode == "main-session"` — it was previously shared with
`subagent`, where it was simply false (a subagent never becomes the orchestrator and must never
run `driver advance`).

### Versioning note
MINOR: a new advisory field (`orchestrator_reminder`) on the `tester`/`reviewer` `run-stage`/
`finalize-stage` success payload, alongside prose-only changes elsewhere. Additive and read
optionally — no existing install or config breaks. Consistent with 7.1.0 (new `task_summary`
output field) and 7.4.0 (new `--changed-file`) both being MINOR, while pure-prose releases
(7.1.1, 7.1.2, 7.3.3) stayed PATCH.

### Post-review corrections
A second adversarial review (this time of the shipped diff, not the plan) approved the change but
found five gaps, all fixed here without a version bump — none change driver.py's actual runtime
behavior:
- `orchestrator_reminder` was never added to `_STAGE_INPUT_CONTROL`, and nothing asserted its
  absence from a `driver advance` echo or `stage-input.json` — the load-bearing "never on the
  echo" invariant had no regression guard. Added the denylist entry and the assertions.
- The `finalize-stage` reminder test only checked the field was *present*, and only for `tester` —
  its `run-stage` sibling checks textual equality against the module constant for both `tester`
  and `reviewer`. Brought it in line.
- The banned-form example list (`AC1`/`AC2`/`ac_3`, "criterion 1", "requirement 2", "per the
  contract's Nth item", …) wasn't identical across the three rule sites it was added to —
  `dp-implementor.md` Rule 9's non-TDD branch was missing "requirement 2", and its Step 5
  checklist item omitted the "test marker/label" scope Rule 9 itself covers. Made all three sites
  and both checklists read the same, per `AGENTS.md`'s own cross-file-consistency requirement.
- That example list read as a bare token ban, which would over-broadly catch a legitimate domain
  term (e.g. a compliance/requirements-tracing feature the code is actually about, using the same
  words for an unrelated reason). Added "when they point at the contract's own numbering" to all
  three sites.
- `states/test.md`'s new Step 2 line said "even after you performed the tester role yourself as
  `main-session`," but the failure mode this whole change targets is a `main-session`
  **implementor** reacting to a later result — after performing the tester role there's no
  authored code freshly in context to be tempted to fix. Reworded to name the implementor
  (matching `SKILL.md`'s phrasing) instead of the role that was actually just dispatched.

## [7.4.0] - 2026-07-27

A user hit a real production incident: during `--resume`, a run's git delta (13 paths) got
collapsed into a single `changed-manifest.txt` line, and `done`'s commit step silently produced
no commit at all — no error, no warning. Root cause: `states/resume.md`/`implementation.md`/
`test_implementation.md` only ever described the delta-passing step as a prose placeholder
(`--changed <path1> <path2> ...`) that the orchestrating host LLM turns into a real shell command
each time; if that command routes the delta through a shell variable and re-expands it unquoted,
bash and zsh disagree on whether it word-splits (zsh does not, by default, unless `${=VAR}`/an
array/`setopt SH_WORD_SPLIT` is used) — under a shell that doesn't split it, all N paths arrive as
one argv token, and neither `cmd_record_changes` nor `cmd_check_boundary` re-split on internal
whitespace. `states/done.md`'s staging loop then swallowed the resulting `git add -A` failure with
`2>/dev/null || true`, so the corrupted manifest line produced total silence instead of a visible
problem.

An adversarial review of the initial fix plan (opus subagent) caught three further defects before
any of this shipped, all independently reproduced in a scratch repo before being fixed:
- The originally-proposed "nothing staged ⇒ hard stop" logic would have false-positived on a
  completely normal multi-iteration run where a file is created in one iteration and reverted in
  a later one — `git add -A -- <path>` genuinely returns exit 128 for that case too (verified
  directly; the pre-existing code comment claiming it "is silently skipped" was simply wrong —
  `|| true` was doing all the work of making it look that way).
- A first draft of the failure-message accumulation used `"${failures}${p}\n"` inside double
  quotes, which is a literal backslash-n, not a newline (verified with `cat -A`).
- A first draft of `resume.md`'s "subtract already-recorded paths" step used `comm -23`, which
  silently produces wrong output when its two inputs aren't sorted in the same collation —
  reproduced directly: `changed-manifest.txt` is Python-`sorted()` (codepoint order) while a
  shell `sort -u`'s collation depends on locale, and a locale mismatch made `comm` both warn
  *and* return spurious entries. Replaced with an order-independent `awk` set difference.

### Added
- **`driver.py`**: `check-boundary`/`record-changes` gain `--changed-file <path>` (one path per
  line), read via a new shared `_resolve_changed_paths()` helper. This is the recommended way to
  pass a multi-path delta — the caller redirects `git diff`/`ls-files` output straight to a file
  (no shell variable, no argv word-splitting involved at all), eliminating the risk class rather
  than just detecting it after the fact. `--changed` is unchanged and still works exactly as
  before (full backward compatibility — existing callers, including `e2e_lib.py`'s prior calls,
  needed no behavior change, only a call-site update to exercise the new flag).
- **`driver.py`**: both subcommands now reject (die) any single `--changed`/`--changed-file` entry
  containing an embedded newline/CR — a single line of git output can never contain one, so its
  presence always means several paths were concatenated by a shell-quoting mistake. An entry
  containing embedded whitespace but no newline is ambiguous (a legitimate path may itself
  contain a space) and is instead surfaced as a non-fatal `warnings` list in both commands' JSON
  output, so a caller can relay it without false-failing on a real space-containing filename.

### Fixed
- **`states/done.md`**: the manifest-staging loop no longer swallows a `git add -A -- <path>`
  failure with `2>/dev/null || true`. It captures every failure's real git error text and always
  surfaces it to the user — but does **not** treat "nothing got staged" as fatal on its own (see
  the false-positive finding above): a normal reverted-file case and a corrupted-manifest-line
  case produce the identical git failure, so the fix is to always show what failed (with a
  space-containing-path heads-up when relevant), never to auto-stop the run over it. The one
  exception: if the manifest was non-empty and *every* path failed to stage, that is now told to
  the user explicitly ("no commit was made — inspect changed-manifest.txt") instead of the prior
  complete silence.
- **`states/implementation.md`/`test_implementation.md`/`resume.md`**: the delta-computation steps
  now write straight to a scratch file (`<iter_dir>/changed-paths.txt`, or
  `resume-raw-delta.txt`/`resume-remainder.txt` for the resume re-entry case) and pass it via
  `--changed-file`, instead of describing a shell-variable-based `--changed <path1> <path2> ...`
  placeholder that left the actual (shell-dialect-dependent) construction to the orchestrator.
- **`states/resume.md`**: the "subtract what's already recorded" step now uses an order-independent
  `awk 'NR==FNR{seen[$0];next} !($0 in seen)'` set difference instead of `comm -23`, which requires
  matching sort collation between its two inputs and silently misbehaves otherwise.
- **`driver.py`** `cmd_resume`'s no-`last-advance.json` manual-recovery recipe now recommends
  `--changed-file` too, for the same reason.

### Changed
- **`states/review.md`**: unchanged in logic (its per-path `add -N` loop already isolates a
  corrupted manifest line's failure from the other, valid entries), but a comment now cross-
  references that `record-changes` already surfaces this failure class as a `warnings` entry
  before `review` ever runs.

### Testing
- `test_driver.py`: new tests on both `check-boundary` and `record-changes` covering
  `--changed-file` round-trips, `--changed`+`--changed-file` merging, a missing `--changed-file`
  erroring cleanly, an embedded-newline entry dying with nothing written to the manifest, and an
  embedded-whitespace-only entry landing in `warnings` without failing the call. All prior tests
  in both classes pass unchanged (the shared resolution helper preserves each command's existing
  strip/normalize semantics exactly).
- `e2e_lib.py`: `run_pipeline_to_done` now writes the per-iteration delta to a scratch file and
  calls `check-boundary`/`record-changes` with `--changed-file`, exercising the new flag inside
  the deterministic TDD/non-TDD full-run suite. `_done_commit` now returns
  `(commit_sha_or_None, failures)` and the pipeline summary gains a `stage_failures` field.
- The `awk` set-difference approach was verified directly in a scratch repo against out-of-order
  inputs (confirming `comm -23` really does emit wrong entries there) and, after the second review
  round below, against an empty and a missing manifest file too; the `create-then-revert` git
  behavior (`add -A` returns 128 for it, same as a corrupted line) was likewise verified directly.
  None of this is covered by an automated resume-simulation harness (none exists yet for
  `--resume`) — documented here as an accepted, honest gap rather than claimed as tested; the
  `states/done.md` failure-surfacing logic below has the same limitation for the same reason
  (it's markdown-embedded shell, not Python `driver.py` code, so `test_driver.py` cannot reach it).

A second adversarial review of the merged commit (opus subagent, same session) — reviewing the
actual diff rather than the plan — found four further real defects, each reproduced directly
before being fixed, none of which the first review round or the test suite could have caught
(all four are in markdown-embedded shell, invisible to `test_driver.py`):
- The first `awk 'NR==FNR{...}'` set-difference silently returned **nothing** (dropping the whole
  recovered delta) whenever `changed-manifest.txt` was empty or absent — exactly the state a
  crash before a run's first `record-changes` call leaves it in. `NR==FNR` only reliably means
  "still reading the first file" when that file is non-empty; with an empty first file, `NR==FNR`
  stays true into the *second* file's first lines too, misclassifying raw-delta paths as already-
  recorded ones. Fixed by loading the manifest up front via `getline line < manifest` in a `BEGIN`
  block instead, which is empty/missing-safe by construction (verified against all three cases).
- `states/done.md`'s staging-failure text was captured into a `failures` shell variable but never
  printed anywhere — the bullet describing "surface it to the user" was a separate prose step with
  no command of its own, and a shell variable does not survive from one fenced `bash` block to
  another (each is typically its own subprocess). The fix commit's headline claim ("no longer
  swallows failures silently") was therefore not actually true as shipped. Fixed by having the
  same block that captures `failures` also `printf` it as part of its own output.
- The same block's `failures="${failures}${p}: ${err}"$'\n'` used `$'\n'` (bash/zsh ANSI-C
  quoting) to append a newline — under a POSIX `/bin/sh` without that extension (e.g. `dash`,
  which is `/bin/sh` on Debian/Ubuntu), `$'\n'` is not special syntax at all and produces the 4
  literal characters `$`, `\`, `n` (verified with `dash -c` + `cat -A`), silently reintroducing a
  variant of the exact "literal backslash-n instead of a real newline" defect the *first* review
  round already caught and fixed once. Replaced with a real embedded newline written directly in
  the double-quoted string (portable to any POSIX shell, no special quoting syntax needed).
- `done.md`'s "nothing staged AND the manifest was non-empty" condition was described only in
  English, with no concrete command — and the one git command that could answer it
  (`git diff --cached --quiet`) was consumed by the adjacent `||` used to gate the commit, leaving
  nothing for the orchestrator to actually check. Fixed by capturing that exit code explicitly and
  printing a literal `ALL-MANIFEST-PATHS-FAILED-TO-STAGE` marker when both conditions hold, so the
  orchestrator has something concrete to look for in its own command output instead of having to
  infer the condition itself.

Two lower-severity findings were fixed the same pass: `--changed-file`'s file read used
`splitlines()`, which also breaks on `\x0b`/`\x0c`/`\x85`/U+2028/U+2029 (all legal in a Linux
filename), silently splitting one path into two before the embedded-newline check could see it —
changed to `split("\n")`, which only splits on the byte git itself uses. And a non-UTF-8
`--changed-file` raised an uncaught `UnicodeDecodeError` (a traceback) instead of a clean `die()` —
now caught explicitly.

## [7.3.4] - 2026-07-24

A final pre-merge Opus adversarial review of all 5 `plan_reviewer` commits (7.3.0-7.3.3) against `main` found
one real bug: `apply-config`'s plan_reviewer-only scoped write path (added in 7.3.1) validated only its own
business rules (`_plan_reviewer_shape_errors`), never the raw JSON-schema constraints every other role gets
via `validate_against_schema` over the whole config. Two concrete consequences: (a) a non-dict
`llm.plan_reviewer` in the values file crashed with an uncaught `AttributeError` instead of a clean `die()`
(bare `.get()` calls on a value that might not be a dict); (b) a schema-invalid `runners.plan_reviewer` entry
(e.g. `timeout: 0`, below the schema's `minimum: 1`, or an unknown property — the schema is
`additionalProperties: false`) was silently accepted and written, later failing opaquely at review-plan
runtime instead of at config-write time.

### Fixed
- **`driver.py`** gained `_plan_reviewer_schema_errors()`, which schema-checks `llm.plan_reviewer`/
  `runners.plan_reviewer` (IF PRESENT) against the exact `$defs` `config.schema.json` already declares for
  them, via the existing generic `_validate()` — no need to construct a fake whole config just to reuse the
  schema. `_plan_reviewer_shape_errors()` now calls it, and its own business-rule checks are guarded with
  `isinstance(..., dict)` before any `.get()` call, closing the crash. `plan_reviewer_config_errors()`
  (review-plan's own readiness gate) had the identical unguarded pattern and is fixed the same way.
- **`states/update_config.md`** no longer asserts `config_complete: true` unconditionally after a successful
  `apply-config` write — it now reads the response's actual `config_complete` value (a plan_reviewer-only
  write can legitimately return `ok: true` with `config_complete: false`) and, in config-gate mode, loops back
  to Step 3 instead of handing off to `init` when it's still `false`.

### Testing
- 4 new regression tests: a non-dict `llm.plan_reviewer` block is rejected cleanly (not a traceback) via both
  `apply-config` and `review-plan`; a schema-invalid `runners.plan_reviewer` entry is rejected and not
  persisted; a `main-session` plan_reviewer handoff (previously only `bash`/`subagent` were covered) validates
  end-to-end through `finalize-stage`.

## [7.3.3] - 2026-07-24

Forbid naming tests after their Acceptance Criterion number (`AC1`/`AC2`/…) in `dp-test-implementor.md` /
`dp-implementor.md` — **no driver.py logic change**, prose only. Both roles already said "mirror the
project's existing test conventions," but that alone did not stop an AC-number naming scheme from being
layered on top as a perceived traceability aid. It isn't one: nothing downstream — the driver, `state.json`,
the reviewer, a later run — persists or correlates a plan's `AC1`/`AC2` labels back to anything, so the
prefix adds no real traceability and just produces test names that don't read like the rest of the suite.

### Changed
- **`dp-test-implementor.md` Rule 7** now explicitly forbids an `AC1`/`AC2`/`ac_3`-style prefix and gives a
  concrete fallback (name the test for the behavior it asserts, in the language/framework's own convention)
  for when there is no existing project convention to mirror. Step 2.2 and the Step 4 self-check checklist
  updated to match.
- **`dp-implementor.md` Rule 9's non-TDD branch** (the implementor owns tests too when `tdd_mode` is off)
  gained the identical instruction, since the same risk applies there.

### Versioning note
PATCH: prose-only instruction added to two role prompts; no driver.py, schema, or test change (the 220-test
suite passes unchanged).

## [7.3.2] - 2026-07-24

Refined the 7.3.1 inline-test guidance in `states/update_config.md` — **no driver.py logic change**, prose
only. The previous wording jumped straight to recommending `driver.tdd_mode: false` for any plan touching a
language that embeds unit tests inside the same file as the code (e.g. Rust's `#[cfg(test)] mod tests`). That
overreaches: many such languages ALSO have a structurally separate, public-interface-only test target — Rust's
own `tests/` directory (integration tests, outside `src/`) is the clearest example — which keeps TDD's
file-level boundary perfectly valid whenever the plan's acceptance criteria are verifiable through the public
interface, which is the common case.

### Changed
- **`states/update_config.md` §Step 3** — the inline-test bullet now checks first whether the ACs are
  verifiable through a separately-located integration-test target; if so, scope `test_paths` there (e.g.
  `tests/**`) and keep `tdd_mode: true` — the implementor may still add its own inline unit tests as part of
  its own work, just not as the test author's TDD deliverable. `tdd_mode: false` is now reserved for the
  narrower case where the ACs genuinely require white-box assertions on internals unreachable from the public
  interface (inline unit tests are the *only* way to verify them, not merely *a* way).
- Checklist item reworded to match.

### Versioning note
PATCH: prose-only guidance refinement in one state file; no driver.py, schema, or test change (the 220-test
suite passes unchanged).

## [7.3.1] - 2026-07-24

Strengthened `states/update_config.md`'s `test_paths` guidance — **no driver.py logic change**, prose only.
`test_paths` is the hard boundary `driver check-boundary` enforces file-by-file (the implementor's changes
must all be outside it, the test author's all inside it); a `test_paths` glob that unintentionally also
matches files the implementor needs to touch was previously only warned about in one clause ("too broad
blocks the implementor"), with no guidance on how that actually happens or what to recommend instead.

### Changed
- **`states/update_config.md` §Step 3** — the `test_paths` bullet is now three bullets: (1) an explicit
  reminder that a wrong `test_paths` costs iteration budget on a `touched_tests`/`no_match` loop before the
  run fails outright, and to verify it against the plan's `## File Layout`/`## Interface`, not a generic
  guess; (2) prefer a **filename pattern** (`**/*_test.go`, `**/*.test.ts`) over a **directory glob** when the
  framework co-locates tests with production code in the same directory — a directory glob would also match
  the production files there; (3) when a language embeds unit tests **inside the same file** as the
  production code (e.g. Rust's `#[cfg(test)] mod tests`), no glob can separate them — recommend
  `driver.tdd_mode: false` for that plan instead of a TDD config whose file-level boundary can never hold.
- Checklist gained a matching item for this verification step.

### Versioning note
PATCH: prose-only guidance improvement in one state file; no driver.py, schema, or test change (the 220-test
suite passes unchanged — it exercises driver.py, which was not touched).

## [7.3.0] - 2026-07-24

**Added a standalone, adversarial `plan_reviewer` role and `/dev-pipeline --plan-review <plan.md>` /
`driver review-plan`, so a plan.md can get an independent, read-only second opinion before it ever drives a
run.** This is deliberately **not** a pipeline stage: it has no state-machine transition, is never invoked
automatically by `states/planning.md`, never chains into the config gate or `init`, and never edits `plan.md`
— it only reports `verdict`/`summary`/`findings` (ambiguity, untestable acceptance criteria, coverage gaps,
interface gaps, stale reuse claims, scope, TDD/no-TDD mode mismatches) and stops. `plan_reviewer` reuses the
same runner abstraction as every other role (bash/subagent/main-session, retry, fallback, logging) via
`driver review-plan` tail-calling the existing `run-stage` machinery against a throwaway
`.dev-pipeline/plan-reviews/<id>/` scaffold — no parallel execution path was written.

`plan_reviewer` is deliberately the one **opt-in** role: `runners.plan_reviewer`/`llm.plan_reviewer` are
absent from a freshly bootstrapped config, are never checked by `validate_config_data`/`config_complete`, and
so never force an existing project through `--update-config` just because this new role exists. It is
configured — scoped to only its own two keys, via the same `apply-config` — the first time `--plan-review` is
actually used (`states/plan_review.md`), or opportunistically during a normal `--update-config` if the user
asks for it there.

### Added
- `agents/skills/dev-pipeline/agents/dp-plan-reviewer.md` — the plan reviewer role prompt (read-only,
  adversarial, mirrors `dp-reviewer.md`'s structure but judges a spec, not a diff).
- `agents/skills/dev-pipeline/states/plan_review.md` — `--plan-review` orchestration (one-time scoped config
  setup, `driver review-plan`, report, stop).
- `schemas/plan-review-result.schema.json` — `{verdict: approve|needs-revision, summary, findings[]}`, each
  finding carrying a `section` (the plan section it's about) instead of a reviewer finding's `file`/
  `line_start`/`line_end`.
- `driver.py`: `ROLE_META["plan_reviewer"]` (category `json`), `plan_reviewer_config_errors()` (a
  standalone readiness check, deliberately separate from `validate_config_data` — see above), and the
  `review-plan` subcommand.
- `apply-config` gained a plan_reviewer-only scoped write path (`_values_touch_only_plan_reviewer` +
  `_plan_reviewer_shape_errors`): a values file touching *only* `llm.plan_reviewer`/`runners.plan_reviewer`
  validates and writes independent of whether the other (required) roles are configured yet, instead of
  being rejected by the full-config check. Without this, `states/plan_review.md`'s documented first-use
  setup ("their other roles, if any, are untouched") would fail on exactly the project most likely to try
  it — one that hasn't run `--update-config` for the main pipeline at all. `apply-config`'s
  `config_complete` in its response now also reflects the true state of the full merged config (it was
  previously hardcoded `true` on any successful write) — a plan_reviewer-only write can succeed while the
  rest of the config is still incomplete.
- `config.schema.json`: optional (not required) `llm.plan_reviewer`/`runners.plan_reviewer` properties.
- `RUNNERS.md`: `plan_reviewer` command templates (claude/codex/cline), same read-only shape as `reviewer`.

## [7.2.0] - 2026-07-22

**Tightened the implementor/test_implementor result contract: `blocked_on` is now required (no implicit
default) whenever `status` is `"blocked"`, and `concern` is now genuinely enforced non-empty in that case
too — both were previously documented as required but not schema-enforced.** Before this, `blocked_on` was
optional with `"contract"` described as "the default if omitted"; the driver's routing only special-cased
`"tests"`/`"implementation"`, so an omitted value, `"contract"`, and any unknown value all fell through the
same branch. An omitted value silently meaning `"contract"` is an ambiguous soft-contract — a role reporting
`blocked` must now pick `contract`/`tests`/`implementation` explicitly every time.

Also removed two result-schema fields found to have zero downstream consumers in a full field-by-field
audit: `implementor-result.assumptions` (written by the implementor/test_implementor role prose, never read
by the driver, any state file, or the reviewer) and `review-result.next_steps` (echoed once into an
unconsumed review-retry payload, never surfaced by any state file). `test-result.stages`/`summary` and the
reviewer finding's `body`/`line_start`/`line_end`/`confidence`/`recommendation` were audited too and kept —
the former is the tester's structured human-debugging record, the latter is relayed to the user via the
echoed finding objects.

### Added
- **`_validate()` (`driver.py`) gained minimal `if`/`then`/`else` + `const` support** — the lightweight
  built-in schema validator previously supported only unconditional `required`/`type`/`enum`/`oneOf`/etc.
  This lets a single conditional rule ("`blocked_on` and `concern` are required when `status` is `blocked`")
  live in the schema itself and apply uniformly at every validation call site (`cmd_advance`'s three
  `implementation`/`test_implementation`/`review` branches, `run-stage`, `finalize-stage`), instead of
  imperative code at each site.

### Changed
- **`implementor-result.schema.json`** (shared by `implementor`/`test_implementor`) gained an `if status ==
  "blocked"` conditional requiring both `blocked_on` and a non-empty `concern`. The `blocked_on` description
  no longer calls `"contract"` a default-on-omission; it now states the value is required with no default,
  and `"contract"` is the value to use whenever the blocker can't be attributed specifically to the tests or
  the production code. The `assumptions` property was removed.
- **`review-result.schema.json`** dropped `next_steps` from both `required` and `properties`; `driver.py`'s
  review-retry echo no longer includes it (its only reference).
- **Role prose** (`dp-implementor.md`, `dp-test-implementor.md`) — the "omit it, or set `contract`" `blocked_on`
  guidance is now "always set `blocked_on` explicitly when blocked; never omit it," and the removed
  `assumptions` field's purpose (surfacing a Rule 5/10 assumption) folds into the existing `summary` field.
  `dp-reviewer.md`'s JSON example dropped `next_steps`. `states/implementation.md`/`states/test_implementation.md`
  updated their `blocked_on`-based user-facing wording to match (no more "omitted or contract" phrasing).

### Compatibility note
A run interrupted at exactly a legacy `blocked`-without-`blocked_on` result and resumed under this driver
would now fail re-validation on resume — narrow and expected, since results are validated the moment they're
produced, not deferred.

No routing/state-machine logic changed — `cmd_advance`'s existing `blocked_on == "tests"`/`"implementation"`
checks are unaffected; this only changes what counts as a schema-valid result. MINOR bump (new required-field
enforcement is backward-incompatible for any hand-crafted legacy result missing `blocked_on`, but no existing
transition behavior changed).

## [7.1.2] - 2026-07-22

**Fixed a reliability gap: under the default (no `--auto-run`) `--request` flow, the orchestrator could
proceed straight from writing `plan.md` into running the pipeline — the `--plan` downstream path — without
the user ever actually approving it in the conversation.** `--request` and `--plan` are architecturally
designed to converge on one downstream path (config gate → `states/init.md`) once `plan_path` is set, so
this isn't a literal mode-switch bug — it's the plan-approval step lacking a genuine stop. `states/planning.md`
Step 3 only said "show the user the finished plan... for sign-off," with no hard-stop verb and no instruction
to wait for a reply; its checklist item audited that the plan was *shown*, not that a *reply arrived*. Since
7.1.1 added Global Rule 11 ("always advance, don't stop early") to fix a different bug, that pressure could
now make an orchestrator *more* likely to blow through this pause, absent an explicit carve-out.

As with the 7.1.1 fix, there is no code-level barrier available here: `driver init` has no
approval/consent concept, and a human-approved plan is a byte-identical input to one nobody looked at — any
orchestrator-supplied "approved" flag would be self-certified by the same actor skipping the gate. The fix is
prose-only, mirroring how the reviewer's main-session gate was hardened previously.

### Changed
- **`states/planning.md` Step 3** leads with the `--auto-run` split (matching `states/review.md`'s proven
  mode-first structure) and, under the default flow, gives a genuine blocking stop with two concrete paths:
  the user replies now (an explicit affirmative reply releases the gate; display or the orchestrator's own
  judgement does not), or comes back later by re-invoking `/dev-pipeline --plan <plan_path>` themselves —
  a disk-anchored off-ramp symmetric to `review.md`'s "open a new session" branch, since nothing has run yet
  and that plan file already exists. States that **Global Rule 11 does not override this pause**.
- **`states/planning.md`'s checklist** now audits that the flow **blocked for an explicit reply**, not merely
  that the plan was shown.
- **`SKILL.md` Global Rule 11** gains a reconciling sentence distinguishing an **approval gate** (e.g.
  `states/planning.md`'s sign-off — skipped under `--auto-run`) from a **runtime safety confirmation** (e.g.
  `states/review.md`'s main-session reviewer question — not an approval gate, not skipped by `--auto-run`),
  matching the distinction `states/review.md`/`SKILL.md` already draw elsewhere, so the carve-out doesn't
  introduce a terminology mismatch about which gates `--auto-run` actually skips.

An adversarial Opus review of the initial fix found the reviewer-question example in Global Rule 11 had been
mislabeled a "human-approval pause," contradicting `review.md`/`SKILL.md`'s own "runtime safety confirmation,
not an approval gate" framing for that exact question — corrected above. It also noted `states/planning.md`'s
stop, unlike `states/review.md`'s, had no disk-anchored off-ramp (review.md's "open a new session" branch is
backed by the run being parked on disk at `review` for `--resume` to replay) — addressed by the "come back
later via `--plan <plan_path>`" path above, and by leading with the `--auto-run` check rather than burying it
at the end of the stop paragraph.

No schema/CLI/driver-logic changed and no test-visible behavior changed — prose-only reliability fix, PATCH
bump.

## [7.1.1] - 2026-07-21

**Fixed a reliability gap: a main-session/subagent role's own output could be mistaken for run
completion, most visibly an approving `main-session` reviewer causing the orchestrator to declare
"done" without ever calling `driver advance` or running `states/done.md`'s finalization (commit,
worktree merge/cleanup, self-evolution).** The state machine and its echoes were always correct —
the review-pass branch of `cmd_advance` returns `next_state:"done"` plus everything `done.md`
needs, and `done.md` is self-sufficient from that echo. The gap was entirely in the **prose** that
drives the LLM orchestrator, and it generalized beyond review→done to any main-session/subagent
role finishing in any state: the driver-injected persona-switch preamble said "STOP and hand back"
without saying what handing back concretely requires; several state files' mode-dispatch bullets
said the vague "then proceed" with no step named; and nothing locally countered the "an approving
review feels like completion" framing at the one point most likely to trigger it.

### Changed
- **`driver.py`'s persona-switch preamble** (prepended to every main-session/subagent role's system
  prompt, for every role) now explicitly says finishing the role's own work is not a stopping
  point — even when the output looks like the task is finished (an approving review) — and
  restates concretely what "hand back" requires: complete the dispatching state file's remaining
  steps through `driver advance`, then open whatever `states/<next_state>.md` it returns. The
  "acting SOLELY as …" persona text is unchanged. The implementor sub-example that used to say
  "...then stop" was reworded to "...without also running the project's test suite or reviewing
  the diff" — reusing the trigger word right next to the new "not a stopping point" paragraph
  undermined it.
- **`SKILL.md` gains Global Rule 11**: finishing a role's own output is not the end of the state,
  for any role in any state; cross-referenced from the existing §Role Execution "you are the
  orchestrator again" paragraph.
- **`states/test.md`, `states/red_test.md`, `states/review.md`**: **every** mode-dispatch bullet —
  main-session, subagent, and the plain bash-runner `ok: true` path alike — now names the exact
  next Step to continue to and says "do not stop here" (matching the pattern
  `states/implementation.md`/`states/test_implementation.md` already used), instead of the vague
  "then proceed."; `states/review.md`'s three bullets also each state that an approving verdict
  does not end the run (Global Rule 11), so none of the three review paths is under-reinforced
  relative to the others.
- **`states/review.md`**: Step 4 and its checklist item now say a passing review is not itself
  completion — only `driver advance` decides the next state, and it still routes to
  `states/done.md`, which has real work left.
- **`states/test.md`**: Step 3 notes a passing test run is not the end — `review` is still ahead.
- **`states/done.md`**: a new line up front states that completing Step 1 (the commit) is not the
  end of this state — the literal form of the reported bug is stopping after the commit and
  skipping the worktree merge, retrospective, self-evolution, and next-step recommendations.
- **`states/resume.md`**: restates that resuming re-enters the same loop a non-resumed run follows
  — the normal advance loop continues through whichever state was resumed into until `next_state`
  is `done` or `failed`; reaching the first resumed-into state file is not itself the task.
- **`dp-implementor.md`/`dp-test-implementor.md`**: the closing "...this file is written, **stop**."
  line — the last words the executor reads, since the persona preamble is prepended to the role
  body — reworded to "...you are done authoring..." for the same reason as the persona example
  above. (`dp-reviewer.md`/`dp-tester.md` already ended cleanly, on schema-formatting instructions.)

### Added
- A regression-guard test (`test_driver.py`, `test_run_stage_main_session_handoff`) pins the new
  preamble text ("you are NOT done for this turn") in the assembled system prompt, mirroring the
  existing assertion on the original wording, so this fix can't silently regress.

No schema/CLI/driver-logic changed and no test-visible behavior changed beyond the preamble string
(the existing substring assertion on it still passes) — prose-only reliability fix, PATCH bump.

## [7.1.0] - 2026-07-21

**`driver resume` optionally carries a prior-session task summary to the resuming
orchestrator.** When the host session fills its context and hands off to a fresh
session, that new orchestrator starts cold — it has the precise state echo but no
narrative of what the prior session was doing/decided/planned. `resume` now takes
an optional summary so the fresh session can re-orient.

### Added
- **`resume --summary <text>` / `--summary-file <path>`** (mutually exclusive). The
  text is surfaced in the resume output as `task_summary`, which `states/resume.md`
  reads as prior-session handoff context (distinct from `contract.md` and
  `attempts.md`). It rides in the resume `ctx` — merged *after* `build_stage_input`
  runs on the pristine echo — so it reaches the orchestrator but **never** a role's
  `stage-input.json` (a role stays fed only by the contract/attempts). Explicit-only
  and **not persisted**: a bare `resume` carries no summary and is byte-for-byte
  unchanged, so a stale summary is never auto-reused (pass it again to reuse).

## [7.0.0] - 2026-07-21

**Removed `red_expected`** (the 6.7.0 in-flow "these tests target pre-existing
behavior, skip RED confirmation" escape hatch) and moved the TDD-vs-non-TDD
decision to **plan time**. `red_expected` encoded a question — *"is this
genuinely-new-feature work whose test truly fails first, or existing-behavior
work?"* — that belongs to planning, not a mid-flow test-author declaration. It
also carried real weight (a schema field, a driver branch, `red_confirmation_skipped`
state + a reviewer echo, and the long Rule 13) and entangled with the 6.8.0
routing work. With the decision made up front, it is unnecessary.

New principle: **TDD** is only for genuinely new behavior where a freshly-written
test *actually fails first* (real RED); **non-TDD** covers regression tests,
maintenance, bug fixes, refactors, and coverage for already-existing behavior.

### Removed (BREAKING)
- **`red_expected`** from `implementor-result.schema.json` (the schema is
  `additionalProperties:false`, so a result JSON still carrying the field is now
  rejected — affects only an in-flight run created by ≤6.8.0 resuming under 7.0.0).
- The driver's red-phase skip branch: a `test_implementation` red-phase pass now
  **always** → `red_test` (the mandatory test-author status file is still read for
  the die-on-missing guard, but routing no longer depends on its content). The
  `tests_added_no_red_expected` transition, the `red_confirmation_skipped` /
  `red_confirmation_skip_summary` state, and the reviewer's
  `red_confirmation_skipped_note` echo (`dest_echoes`) are gone.
- `dp-test-implementor.md` Rule 13 and its cross-references (Rule 3 exception,
  Rule 8, Step 3.5, Step 5 JSON/prose, checklist); `dp-reviewer.md`'s
  `red_confirmation_skipped_note` severity rule; the `red_expected`/`red_confirmation`
  clauses in `states/test_implementation.md`, `states/test.md`, `states/review.md`,
  and the `AGENTS.md` transition rules. `red_test`'s `red_not_confirmed` now
  unambiguously means "vacuous tests" (existing-behavior work never reaches it).

### Changed
- **The planner classifies TDD vs non-TDD** (`dp-planner.md`) and recommends
  `driver.tdd_mode` through the existing planning → `--update-config` flow —
  non-TDD for regression/maintenance/existing-behavior work, TDD only when a
  written test genuinely fails until new code exists. The `plan.md` body stays
  config-free.
- **The non-TDD implementor owns tests too** (`dp-implementor.md`): Rule 9's
  test-file boundary is explicitly TDD-only (it already keys on `test_paths` being
  provided), and the implementor now carries concise test-writing guidance for
  non-TDD runs (meaningful asserting tests, edge/error cases, existing
  conventions) — since a non-TDD run has no test-author role, this is how
  regression/coverage tests for existing behavior get written.

## [6.8.0] - 2026-07-20

On a **repair pass** (a `test_implementation` re-entry driven by a reviewer
finding about a test file, or the implementor's `blocked_on:"tests"` reroute),
`cmd_advance` transitioned to `test` **unconditionally** — it never read the
(mandatory since 6.6.0) `test_implementor-result.json`. So when the test author
verified its tests correct and reported `status:"blocked"`, the run re-ran the
tester against unchanged tests (which passed), returned to `review`, re-raised
the same finding, and spun `test → review → test_implementation` until the
`review` budget was exhausted — **the implementor was never reached**. This is
the missing mirror of the implementor's `blocked_on:"tests"` reroute
(`implementation → test_implementation`): there was no reverse route, and no
prose telling the test author how to signal "the production code is the gap".

### Added
- **`blocked_on` gains an `"implementation"` value** (`implementor-result.schema.json`,
  shared enum → `["contract", "tests", "implementation"]`; not schema-enforced
  against `status`/role, matching the existing convention). **test_implementor
  only, and only on a repair pass** — it is inert during `red_phase` (a `blocked`
  authoring pass still falls through to `red_test` regardless of `blocked_on`).
  The test author sets it when it verified the authored tests correct and the
  production code is what must change.
- **`cmd_advance`'s repair-pass `test_implementation` branch now reads
  `test_implementor-result.json`** (die()-on-missing/invalid, keeping the
  pre-6.6.0 hand-fix hint) and routes `status:"blocked"` + `blocked_on:"implementation"`
  → `implementation` (symmetric to the implementor's `blocked_on:"tests"`
  reroute; takes **no** counter bump, mirroring `red_confirmed → implementation`,
  so the standoff stays bounded by the `implementation → test_implementation`
  edge). Every other result (`implemented`, or `blocked` with
  `contract`/omitted/`tests`) → `test`, exactly as before.

### Changed
- **`dp-test-implementor.md` Rule 12** widened to cover BOTH repair-pass
  re-entry causes (implementor concern **and** reviewer finding), with distinct
  guidance: fix a genuinely-wrong or vacuous test (`implemented`); report
  `blocked_on:"implementation"` (quoting the disputed finding) only when the
  tests are verified correct and the production code is the gap; report a Rule 11
  contract block (`blocked_on` `contract`/omitted) when the AC is untestable as
  specified. Without this the reported bug reproduced unchanged — the driver
  route existed but the author never emitted the value that keys it.
- **`dp-implementor.md`**: corrected the `blocked_on` doc (the shared schema now
  also defines `"implementation"`, which is test-author-only — the implementor
  must never set it), and added a rule: on a re-entry note saying the tests were
  verified correct, re-verify against the contract rather than re-asserting
  `blocked_on:"tests"` with no new evidence (avoids a zero-information standoff).
- **Standoff exhaust messaging** (`implementor_blocked_on_tests_exhausted` and
  the TDD `review_fail_exhausted` hint) generalized to name an
  author↔implementor standoff — the ping-pong can now be initiated from either
  side, so the failure no longer reads as solely the implementor's fault.
- **State prose** (`states/test_implementation.md`, `states/implementation.md`,
  `states/failed.md`) and the **Key transition rules** (`AGENTS.md`) updated to
  describe the new route and the generalized standoff exhaustion; the driver's
  `advance` still decides the destination from `blocked_on` (the SKILL never
  routes it). `states/failed.md` now surfaces the echoed `hint` verbatim rather
  than paraphrasing the review-exhaust one, and names both standoff initiators.

## [6.7.0] - 2026-07-17

A legitimate TDD authoring pass — adding regression/coverage tests for
behavior that **already exists**, with no new implementation-requiring AC in
the same pass — used to be indistinguishable from a vacuous test suite: the
tests pass immediately with no implementation present, and `red_test` always
routed that to a re-author loop (`red_not_confirmed`), burning
`iterations.test_implementation` budget on a pass that was correct as
written and could eventually exhaust the run. (`cmd_advance`'s own comment
already flagged this ambiguity: `"RED not confirmed (vacuous tests **or
feature exists**)"`.)

### Added
- **`test_implementor-result.json` gains an optional `red_expected` boolean**
  (`implementor-result.schema.json`, shared with `implementor`; not schema-
  enforced against `status`/`red_phase`, matching the existing
  `concern`/`blocked_on` convention). Meaningful only when `status:
  "implemented"` and the driver's one-time RED gate (`state.red_phase`) is
  still pending. Defaults to `true` (normal RED-confirmation behavior,
  unchanged). Set to `false` only when EVERY test authored in this pass
  targets already-existing behavior — the driver then skips the
  RED-confirmation `red_test` run entirely and lands directly on `test`
  (the GREEN run), flipping `red_phase` to `false` in the same step `red_test`
  itself would have.
- **`cmd_advance`'s `test_implementation` branch now reads this file while
  `red_phase` is pending** (die()-on-missing/invalid, mirroring the 6.6.0
  `implementation`-branch pattern — the file has been mandatory since 6.6.0,
  so this is not a new compatibility gap). `status: "blocked"` still always
  falls through to `red_test` unconditionally, same as before — there is
  still no other role to route a test-author "blocked" to; `red_expected`
  only affects the `status: "implemented"` path.
- **Safety**: skipping RED confirmation never skips GREEN verification. If
  `red_expected: false` turns out to be wrong because the feature genuinely
  isn't implemented yet, the unmodified `test` branch's existing
  test↔implementation retry loop (`iterations.test`, not
  `iterations.test_implementation`) catches it exactly like any other test
  failure. The one case this doesn't protect against — a genuinely vacuous
  test wrongly declared `red_expected: false` — bypasses the only automatic
  vacuous-test detector (`red_test`) and reaches GREEN too; `reviewer` is the
  backstop for that case. `dp-test-implementor.md`'s new Rule 13 documents
  this asymmetry. **The `reviewer` backstop is now actually informed of it**
  (adversarial-review fix, before release): `state.red_confirmation_skipped`
  persists across however many test↔implementation retries happen before
  review is reached, and `dest_echoes("review")` surfaces it to the reviewer
  as `red_confirmation_skipped_note` — without this, the reviewer had no way
  to know which tests bypassed RED confirmation, and `dp-reviewer.md`'s own
  default severity ceiling (test-file nitpicks capped at `medium`, below the
  default blocking threshold) meant a wrongly-skipped vacuous test could
  reach `done` without ever being flagged at a blocking severity.
  `dp-reviewer.md` gained a rule to escalate a vacuous/non-asserting finding
  in that case to at least `high`.
- `dp-test-implementor.md`: Rule 3 gains an exception for tests expected to
  pass immediately under Rule 13; Rule 8 and Step 3.5 gain a carve-out so a
  `red_not_confirmed` re-entry — the field's primary use case — can resolve
  via `red_expected: false` instead of being forced to "always strengthen";
  new Rule 13 spells out the all-or-nothing scope, that it's valid on any
  pass while `red_phase` is pending (not just the first), verification
  requirements (read the actual code, don't trust `attempts.md`'s "vacuous"
  framing at face value), and the safety asymmetry above.

### Changed
- `states/test_implementation.md`, `states/test.md`, `AGENTS.md` (`red_phase`
  description + the `test_implementation`/`red_test` transition rules):
  updated to describe the new third arrival path at `test`.
- `test_driver.py`: `test_test_implementor_result_not_read_by_advance`
  renamed to `test_blocked_test_implementor_result_does_not_change_routing`
  and its comment corrected — the `test_implementation` branch now reads
  this file when `red_phase` is pending; it just doesn't change the routing
  for a `status: "blocked"` result. All other call sites that advance from
  `test_implementation` while `red_phase` is true were retrofitted to write
  a valid `test_implementor-result.json` first (mandatory since 6.6.0, now
  actually enforced by this branch).

## [6.6.2] - 2026-07-15

`--worktree` runs now merge back into `project_root` at `done` via **rebase +
fast-forward** (`git rebase <base>` then `git merge --ff-only`) instead of
`git merge --no-ff`, so the resulting history is linear — no merge commit —
replacing the old strategy outright (not a config option).

### Changed
- **`states/done.md` Step 2** ("Merge and clean up the worktree" → "Rebase and merge the worktree branch, then clean up"): the `project_root` precondition check (branch + clean-tree) keeps its command block and both sub-checks unchanged; only its failure-message's manual-recovery command was updated to the new rebase+ff two-step form. A **new `work_root` readiness check** precedes the rebase — the rebase runs *in* `work_root`, which the old merge-based flow never touched, so it needs its own guard: `work_root`'s `HEAD` must equal the echoed `worktree_branch`, and its tracked tree must be clean (a test-stage side effect outside the manifest could otherwise leave it dirty and unnoticed) — **checked before anything destructive runs**; only once both pass does `git clean -xdf` drop untracked leftovers (e.g. test-stage caches) ahead of the rebase, so a precondition failure never discards evidence worth investigating. The old single **Merge** step is now two: **Rebase** (`git -C <work_root> rebase <worktree_base_ref>` — sees the base branch's live tip with no fetch needed, since a worktree shares the main repo's object database) and **Fast-forward merge** (`git -C <project_root> merge --ff-only <worktree_branch>` — always a pure fast-forward after a clean rebase, never a 3-way merge). Conflict/failure handling is split by failure class instead of one generic "conflict" bucket: a `work_root` precondition failure (STOP, not a rebase conflict — the old `--continue`/`--abort` recovery doesn't apply), a mid-rebase conflict (STOP, `rebase --continue`/`rebase --abort` — abort safely restores the pre-rebase branch), or a fast-forward failure (STOP — either a race, recoverable by re-running the step, or an ignore-not-covered untracked file in `project_root` colliding with a path the rebase adds, which needs the user to move/remove/commit it before re-running). `driver cleanup-worktree` (unchanged) still runs only after a successful fast-forward.
- **`AGENTS.md` / `README.md`**: the worktree-isolation description updated to describe rebase + fast-forward instead of `merge --no-ff`; "leaving the worktree/branch intact" softened to "recoverable" (a rebase conflict leaves the worktree mid-rebase, not literally untouched).

### Fixed (adversarial review, before release)
- **The `work_root` readiness check's `git clean -xdf` ran unconditionally**,
  before the HEAD/tracked-clean checks it sat next to were evaluated — a
  precondition-check failure (HEAD mismatch, or a dirty tracked tree) would
  have already discarded any untracked files worth investigating (e.g. a
  scratch patch the user left mid-resolution) before the state file even told
  them there was a problem, contradicting this same step's own
  "discarding that silently would be worse than leaving it" principle for
  rebase conflicts a few lines below. Reordered so `clean -xdf` only runs
  after both checks pass.
- **The rebase-conflict recovery text conflated two different recovery paths
  into one "then re-run this step."** Read literally, aborting
  (`rebase --abort`) and then re-running would just reproduce the same
  conflict — re-running is only valid after the branch or the base has
  actually changed. Split into two explicit paths with their own next action.
- **`README.md` still said a stopped run "leaves the worktree + branch in
  place"** — inconsistent with `AGENTS.md`'s "recoverable" wording, and
  inaccurate for a mid-conflict rebase (the worktree sits mid-rebase, not
  literally untouched). Aligned to the same "recoverable" language.

### Design note
This is a full replacement, not an option — no new config key or CLI flag was
added (deliberately; adding a `driver.worktree_merge_strategy` toggle was
considered and rejected to keep the config surface unchanged for a single-user
default swap).

### Known regression surface (documented, not fixed — none of it loses work)
- **Rebase can conflict where the old 3-way merge would have auto-resolved.**
  A 3-way merge reconciles final trees in one shot; `git rebase` replays commits
  one at a time, so a history where an early commit touches a line and a later
  commit in the same branch fixes it back can conflict mid-replay even though
  the *net* change is identical to what a 3-way merge would have taken cleanly.
- **`work_root` must now be tracked-clean before `done` can proceed** — a new
  precondition the old merge-based flow didn't have (it only ever read the
  branch ref, never `work_root`'s working tree). A test-stage side effect
  outside the change manifest will now stop the run at `done` instead of being
  silently absorbed into a merge commit.
Both failure modes are safe (stop-and-preserve, nothing lost, no history
corruption) and fall well short of this project's own MAJOR-bump criterion
("an existing install would break"), consistent with the PATCH classification
below.

### Versioning note
PATCH: this project's PATCH/MINOR line is drawn by **change scope** (prose-only
== PATCH — see 6.5.1–6.5.3), not by behavioral semantics. No driver.py logic,
schema, or test change — `states/done.md` (a Markdown file whose git commands
the host LLM orchestrator executes, not driver.py) is the only behavioral
change; `driver.py`'s only edit is this version string. `cmd_cleanup_worktree`
and `cmd_init`'s worktree creation are both merge-strategy-agnostic and
required no change (confirmed: `cmd_cleanup_worktree`'s own docstring already
states merging is the SKILL's job, not the driver's).

## [6.6.1] - 2026-07-14

Prompt-prose consistency refactor of the skill/state/agent Markdown — **no
behavior or state-machine change** (driver.py logic untouched; the only driver.py
edit is this version string). Improves how reliably a host LLM follows the
runner→result-JSON→state flow by making the instructions uniform across roles.

### Changed
- **The 5 runner state files** (`states/test.md`, `red_test.md`, `review.md`, `implementation.md`, `test_implementation.md`) now share one "run the runner → read the result JSON → branch" skeleton (`mode` bullet(s) / `ok: true` / `ok: false`). The two file-role states (`implementation`/`test_implementation`) previously described this inline as prose; they now use the same bullet structure the json-role states already used, with the `finalize-stage` handoff call restated inline and both the `mode` and `ok: true` bullets naming their next destination (`[Step 3]` → `[Step 4]`) so the status-read and empty-delta steps are never skipped. `ok: false` lead phrasing unified to "every runner failed to produce a valid result" across all five. `red_test.md` gains the same "do not run the tester yourself" reassurance note `test.md` already had. State-specific content (result filenames, `red_test`'s "pass/fail is the driver's to interpret", `review.md`'s two-mode-bullet ask/subagent split and security note) is preserved.
- **`dp-tester.md` / `dp-reviewer.md`** step order: the "Checklist before outputting" step now comes **before** the "Output the result" step (previously after — contradicting its own name), matching `dp-implementor.md`/`dp-test-implementor.md`. Content is unchanged, only step positions/numbers. This also makes Global Rule 6/7's "Match the JSON shown in the **final step**" accurate (the JSON block is now the final step). **`dp-reviewer.md` Step 1.3's empty-diff "Skip to Step 4" is corrected to "Skip to [Step 5]"** — after the reorder Step 4 is the checklist, so the old target would have routed the empty-diff path into a review checklist that cannot apply.
- **`SKILL.md` §Role Execution** file-role bullet split from one dense paragraph into three ordered sub-steps (validate status JSON → read status → empty-delta guard) for readability; wording/meaning unchanged. The `## 🎭 Role Execution` heading (an anchor target) was left untouched.

### Fixed (intended correction, not pure prose)
- **`implementation.md` / `test_implementation.md` checklists** now read "…**or** a `mode` handoff was executed **and** `finalize-stage` returned `ok: true`" (previously stopped at "handoff was executed"), matching the json-role states and the actual 6.6.0 behavior where file-role handoffs are validated via `finalize-stage` too.
- **`test_implementation.md` Step 1** referenced "skip the boundary guard in `[Step 3]`" — a stale reference left over from 6.6.0 (which inserted the status-read as Step 3, pushing the boundary guard to Step 4). Corrected to `[Step 4]`.

### Versioning note
PATCH: prose consistency across the skill/state/agent Markdown plus a one-line
`__version__` bump; no driver.py logic, schema, or test change. The full 183-test
suite passes unchanged (it exercises driver.py, which was not touched).

## [6.6.0] - 2026-07-13

`implementor`/`test_implementor`'s status JSON (added optional in 6.5.0) is now
**required and schema-validated exactly like `tester`/`reviewer`'s result** —
a bash runner that edits code but fails to produce a valid status file is no
longer `ok: true`. On top of that mandatory foundation, `cmd_advance` can now
route a `blocked` implementor result back to the test author instead of always
retrying implementation, closing a gap where a genuinely wrong test could
exhaust `test`'s retry budget with no way to recover inside the run.

### Added
- **`blocked_on` field** (`implementor-result.schema.json`, optional, `"contract"|"tests"`): when `status:"blocked"`, distinguishes "the contract itself is unsatisfiable" (`"contract"`, the default if omitted) from "I believe the authored tests — not the contract — are wrong" (`"tests"`, implementor-only, TDD-only).
- **`cmd_advance`'s `implementation` branch now reads `implementor-result.json`** (previously it moved to `test` unconditionally, no result file). `status:"blocked"` + `blocked_on:"tests"` + TDD routes to `test_implementation` instead — incrementing `iterations.test_implementation` (shared with the existing `red_not_confirmed` re-author budget), recording an `attempts.md` entry, and echoing a `note` telling the test author to verify (not blindly obey) the implementor's claim. Every other case (`implemented`; `blocked` with `blocked_on` omitted/`"contract"`; non-TDD) still routes to `test`, unchanged.
- **`dp-implementor.md` Rule 11 / Step 6, `dp-test-implementor.md` Rule 12**: the implementor may now report `blocked_on:"tests"` when it's confident the tests are wrong (it may read, just never edit, test files — including a retry pass's `failure_details`/`log_excerpt`, which show it the failing assertion directly); the test author, on re-entry via that `note`, is told to verify the claim against the contract before touching anything, and to leave a test unchanged if its own check finds the test was already correct.

### Changed
- **`ROLE_META`**: `implementor`/`test_implementor` gain `"schema": "implementor-result"` (was `None`). `category` (boundary/manifest handling) and `schema` (JSON-result validation) are now independent axes — a file role's git delta still drives boundary checks, but its status JSON is validated the same way a json role's result is.
- **`judge()`** (run-stage's bash-runner path): a file role now additionally runs `_finalize_json` on its status JSON after a `returncode == 0` exit — a produce/schema failure there is a failed attempt, not silently ignored. A nonzero exit still fails immediately with no retry (unchanged); only a "ran fine but bad/missing status JSON" failure gets the same one-shot error-fed retry a json role's bad output already gets — a plain crash must not force redoing the whole implementation attempt.
- **`cmd_finalize_stage`** (main-session/subagent handoff validation): its no-op guard now keys off `schema` presence rather than `category == "json"`, so a file role's status JSON gets the identical normalize→schema→persist-canonical treatment a json role's result already gets. Its success response now reports the role's true `category` (previously hardcoded to `"json"` — a file role finalizing would have been mislabeled).
- **`states/implementation.md` / `states/test_implementation.md` Step 3**: dropped the "absent — proceed exactly as before" branch and the separate `validate-result` call — the file is now guaranteed present and valid by the time the state file reads it (`run-stage`/`finalize-stage` already checked it), so both state files read it directly. `states/implementation.md` Step 5's hardcoded "(it will be `test`)" is corrected to name the new `test_implementation` possibility instead of asserting a transition the driver decides.
- **`SKILL.md` Global Rule 5 / §Role Execution**: the file-role exception added in 6.5.3 for "you still run `validate-result` yourself" is reverted — `driver finalize-stage` now covers file roles too, so the rule is unified back to one sentence for every role.
- **`RUNNERS.md`**: the 4 cline bash-runner templates (implementor/test_implementor/tester/reviewer) drop a hardcoded `-t 570`. This was a **deliberate** 6.3.0-era choice (giving cline its own ceiling after the driver's own default 10-minute runner cap was removed that same release), not an oversight — removed now because it gave cline alone a hidden ~9.5-minute cap no other CLI's template carried, at odds with the driver's unbounded-by-default philosophy; a user who wants a cap sets the runner's own `timeout` (and `-t` alongside it) explicitly, same as for any other CLI.

### Fixed (adversarial review, before release)
- **`dp-implementor.md`'s Step 6 example JSON included `"blocked_on": null`**, which the schema rejects (unlike `concern`, `blocked_on` has no `oneOf`-with-null — it's a string enum or entirely absent). A model that copied the example literally would have every `status:"implemented"` result rejected by `_finalize_json`, retried once, and potentially fail the whole role. Removed from the example; the prose now explicitly calls out that `blocked_on` must be omitted rather than nulled.
- **`states/implementation.md`'s "continue anyway" path after a `blocked` result dropped the boundary check and manifest recording**, calling `driver advance` directly instead of running the rest of Step 4 first. Rule 11 explicitly allows the implementor to leave partial changes when blocked — skipping Step 4 meant that partial delta never reached `changed-manifest.txt` (dropped from the `done` commit/review diff, and under `--worktree`, lost entirely once the worktree is cleaned up) and a TDD implementor's out-of-bounds test edit would pass unchecked. Restored: skip only the *empty-delta guard* sub-step, not boundary check / manifest recording.
- **`dp-test-implementor.md`'s Rule 12 ("if the tests were already correct, leave them unchanged") deadlocked the run** — an unchanged test suite is indistinguishable from "the role didn't run" to the empty-delta guard, so this exact scenario (the one the whole `blocked_on` feature exists to allow: the implementor being wrong) triggered a re-execute, then `stop and report`. Rule 12 now directs the test author to report `status:"blocked"` with a `concern` stating the tests were verified correct, instead of silently leaving them unchanged with no signal; `states/test_implementation.md`'s relay wording was generalized from "untestable as written" to cover both this case and Rule 11's original one.
- **No `cmd_advance` routing tests existed** for the `blocked_on` feature at all — every `write_implementor_result` call in the test suite used `status="implemented"`, and the newly-added `write_test_implementor_result` helper was never called. Added: `blocked_on:"tests"`+TDD routing (including the `attempts.md`/echo content), its exhaustion path, the non-TDD negative case (must fall through to `test`, `blocked_on` is meaningless there), the `blocked`+`"contract"` case (must still route to `test`), the `implementation`-branch `die()` paths (missing/schema-invalid file), and a test confirming `test_implementor`'s status file is validated but never read by `cmd_advance` (by design — there is no other role to route a test-author "blocked" to).
- **`states/failed.md`'s iteration-exhausted outcome list was missing `implementor_blocked_on_tests_exhausted`** (this diff's own new outcome) and didn't note it shares the `test_implementation` budget with `red_not_confirmed_exhausted`.
- **The `implementor-result.json not found` `die()` message told the user to "write a valid status file by hand" without showing the required shape.** Added a minimal inline example.
- **`states/implementation.md`'s blocked-relay message always said "unimplementable as written... revise plan.md"**, even for `blocked_on:"tests"` (where the implementor is blaming the tests, not the contract). Now worded per `blocked_on`.

### Known limitation
**codex + `--worktree`, for the implementor/test_implementor roles specifically.** Under `--worktree`, codex's `-C {project_root}` substitutes to `work_root` (the isolated worktree checkout), but this role's status JSON always lives under the true `project_root`'s `.dev-pipeline/` — outside codex's `workspace-write` sandbox. Since the status file is now mandatory, this combination now fails loudly (retry, then `all_runners_failed`) where it previously failed silently (the file was just never produced, unnoticed). Documented in `RUNNERS.md` with a workaround (prefer `claude`/`cline` for these two roles under `--worktree`); a proper fix (widen codex's writable roots, or switch to a stdout-capture result channel like tester/reviewer already use) is out of scope here — it would change a `RUNNERS.md` command template this project only ships after live CLI re-verification, which this change did not do.

### Versioning note
MINOR, not MAJOR, though this narrows a previously-graceful case into a hard
failure for one specific combination:
1. **Standard configurations are unaffected.** `claude`/`cline` runners, and a
   `codex` runner used without `--worktree`, have always had unrestricted
   write access to the status-file path — and the role prompts have
   unconditionally instructed writing this file since 6.5.0, so nothing about
   what a well-behaved runner needs to do has changed.
2. **The only combination that newly fails is `codex` + `--worktree`** for
   implementor/test_implementor — and that combination was already silently
   failing to produce the status file before this release; this makes that
   failure visible instead of introducing a new one.
3. **A run already parked in `implementation` when upgrading to 6.6.0** will
   `die()` with an explicit migration note if its `implementor-result.json` is
   absent (a pre-6.6.0 driver could reach this state without one) — the error
   message tells the user to either write the file by hand or start a new run;
   there is no silent data loss, but there is no automatic recovery either.

## [6.5.3] - 2026-07-13

`states/review.md`: a `main-session` reviewer now **always asks the user** before
running — continue in this session, or open a new session for an independent
review — instead of silently proceeding with a best-effort warning.

### Changed
- **`states/review.md` Step 2**: split the `main-session`/`subagent` bullet in two. `mode: "subagent"` is unchanged (executes directly). `mode: "main-session"` now asks the user first: "continue here" proceeds exactly as before (compact first, then execute per §Role Execution); "open a new session" stops without executing the reviewer or calling `driver advance` — the run stays parked at `review`, and the user is told to run `/dev-pipeline --resume <run_dir>` in a fresh session (which will ask the same question again, where "continue here" is now genuinely independent). New checklist item.
- **`SKILL.md`** "Reviewer independence" paragraph rewritten to describe the ask-every-time behavior instead of the prior silent best-effort-and-warn behavior.

### Fixed (adversarial review, before release)
- **`--auto-run` interaction was undefined.** `SKILL.md` describes `--auto-run` as "run end-to-end," which read as suppressing this question too. `--auto-run`'s description and `states/review.md` Step 2 now both state explicitly that this is a runtime safety confirmation, not the approval gate `--auto-run` skips, so it is always asked regardless.
- **`states/update_config.md`'s existing self-review acknowledgement** (the one-time approval when recommending a `main-session` reviewer) read as if it superseded the new per-review question, since neither file cross-referenced the other. Added a clarifying line: the two checks are complementary (one-time runner-choice consent vs. every-review runtime confirmation), not duplicative.

### Design note
The trigger condition is deliberately just "is the reviewer itself `main-session`" —
it does **not** track whether the implementor/test_implementor earlier in the same
run was also `main-session` (an earlier design explored this via run-directory marker
files, which turned out to need extra machinery to avoid re-triggering forever after
a legitimate `--resume` into a fresh session). Asking every time a `main-session`
reviewer is about to run sidesteps that: the question itself, not a persisted flag,
is what changes across a session boundary, so there is nothing to get stale.

### Versioning note
PATCH: prose-only (one state file + one SKILL paragraph); no driver.py logic,
schema, or state-machine change — same precedent as 6.5.1/6.5.2.

## [6.5.2] - 2026-07-13

`--request`-generated plans are now saved to `.dev-pipeline/plans/<YYYYMMDD>-<slug>.md`
instead of `<project_root>/plan.md` — no longer overwritten by the next `--request`,
and no longer left in the user's tracked working tree.

### Changed
- **`states/planning.md` Step 1**: computes `<project_root>/.dev-pipeline/plans/<YYYYMMDD>-<slug>.md` (UTC date, matching the driver's own run-id convention; a filesystem-safe slug of the goal; `-2`/`-3`… on a same-day collision) as the default save path, creating `.dev-pipeline/plans/` if needed. A user-named path still overrides this. Only affects `--request`; a `--plan <path>`-supplied plan is untouched, wherever it lives.
- **`states/done.md` / `AGENTS.md`**: the `done`-state merge precondition's `--untracked-files=no` rationale updated — it previously justified itself entirely by "the planner's plan.md sits untracked in project_root," which is no longer true for `--request` (now gitignored under `.dev-pipeline/plans/`, so it never appears in `git status` at all); the rationale now correctly scopes to `--plan <path>`-supplied plans, which can still live untracked anywhere in the tree.
- **`SKILL.md`**: `plan_path`'s Run Context description documents the new default location.
- **`AGENTS.md` / `README.md`**: runtime-layout diagram and usage docs updated with the new `.dev-pipeline/plans/` entry.

### Versioning note
PATCH: prose-only (SKILL orchestration + docs); no driver.py logic, schema, or state-machine change. `driver init --plan <path>` already accepted any path with no location assumption, so nothing there needed to change.

## [6.5.1] - 2026-07-13

`dp-test-implementor.md`: makes edge/error-case coverage a first-class, explicit
requirement instead of a parenthetical aside — in practice `test_implementor` was
observed writing only happy-path tests per Acceptance Criterion and skipping the
edge cases the criterion or Interface implies.

### Changed
- **Rule 4** rewritten: previously "Cover each Acceptance Criterion (and its edge/error cases)..." buried the requirement in a parenthetical, and its "nothing speculative" framing was ambiguous about whether an *implied* edge case (e.g. empty-list handling, given the Interface takes a list) counted as "speculative" and should be skipped. Now explicit: an AC covered by only a happy-path test is incomplete, and the speculative/non-speculative line is drawn precisely — behavior a criterion or the Interface implies is in scope, behavior nothing in the contract points to is not.
- **New Step 3.2** ("Author the tests"): requires identifying and testing each AC's edge/error cases (empty/null/zero/missing input, boundary values, invalid input, implied error conditions) immediately after its happy-path test, before moving to the next criterion — turns the rule into a concrete per-AC procedure rather than a general aside. Subsequent steps renumbered 3.3–3.6.
- **Step 4 checklist** item replaced with an edge-case-specific check (was the same parenthetical as Rule 4's old wording).

### Versioning note
PATCH: a single role-prompt's prose, no schema/driver.py/state-machine change — same precedent as 6.1.1's prose-only changes.

## [6.5.0] - 2026-07-13

Gives `implementor` and `test_implementor` a structured, optional way to report
"I concluded this can't be done as specified" instead of grinding indefinitely
(the only external supervision `main-session` runners have is their own
prose — no subprocess, no timeout, nothing driver.py can enforce) or writing a
vacuous test to satisfy a rule against empty/skip/always-true tests while
violating its intent.

### Added
- **`implementor-result.schema.json`** (`agents/dev-pipeline-tools/schemas/`): a small schema (`status: "implemented"|"blocked"`, `summary`, `concern`, `assumptions`) shared by both roles — same precedent as `test-result.schema.json` already being shared by the `test` and `red_test` states. `concern`-required-when-`status:"blocked"` is documented (not schema-enforced, matching `test-result.schema.json`'s `failure_type` convention — the hand-rolled validator doesn't support `if`/`then`).
- **`driver.py`**: `build_stage_input` now wires an `output_file` for `implementor`/`test_implementor` (`<iter_dir>/implementor-result.json` / `<iter_dir>/test_implementor-result.json`), reusing the same mechanism `tester`/`reviewer` already have — a role that never saw its own `iter_dir` (the driver's `_STAGE_INPUT_CONTROL` deliberately strips it from every role's prompt) now gets an absolute path via `output_directive()` instead. `output_directive()` grows a third branch for these two roles: always "write it yourself" (never a stdout-capture directive — a file role's stdout is tool-call chatter, not a clean JSON answer), since this is an OPTIONAL signal alongside the git delta (the role's real result), not a replacement for it. The three `category == "json"` gates in the main-session/subagent handoff path (the output directive, the stale-output cleanup, and the `output_file` field in the handoff payload) are relaxed to also cover these two roles, so the mechanism works identically across bash, main-session, and subagent execution. `judge()`'s stale-output cleanup is extended the same way, so a retry can't mistake a previous attempt's leftover status file for the current one.
- **`driver validate-result --type implementor|test_implementor`**: validates a role's result-status JSON against the shared schema. The `--type`→schema mapping changed from a 2-way ternary to a dict (`SCHEMA_BY_TYPE`) — the ternary would have silently routed a third `--type` value into its `else` branch (i.e. validated an implementor result against `review-result.schema.json`), a real bug caught in review before it shipped.
- **`dp-implementor.md`**: Rule 5 (ambiguity) now explicitly distinguishes "unsure how the existing codebase works" (keep reading) from "unsure what the contract intends" (no amount of extra reading answers that — state the smallest reasonable assumption instead), with a matching stop-condition at the end of the codebase-exploration step. New Rule 11: when implementation is genuinely impossible as specified (not just difficult), stop and report `status: "blocked"` with a specific `concern` instead of forcing a broken implementation. A new final workflow step writes the result-status JSON to the path given in the prompt's output directive.
- **`dp-test-implementor.md`**: the same two rules, adapted — Rule 10 for ambiguous expected behavior, Rule 11 for "no meaningful test can be written for this Acceptance Criterion as specified," which is a real dead end this role could hit today: Rule 3 already forbids empty/skipped/always-true tests, so without an escape hatch a genuinely untestable criterion had no valid path forward. Same final "write your result status" step.
- **`SKILL.md` §Role Execution / `states/implementation.md` / `states/test_implementation.md`**: the existing empty-delta guard ("no file changes means the role didn't run — re-execute") now runs *after* checking for a result-status file. A `status: "blocked"` result is treated as the role's deliberate outcome (an empty or partial delta is expected and correct) and is never mistaken for a no-op re-execute trigger — this reordering was a real gap caught in review: without it, the guard would have fired first in exactly the `main-session` case this feature targets, silently discarding the "blocked" signal before it was ever surfaced. A `blocked` result is relayed to the user with a suggestion to revise `plan.md`; the user decides whether to stop or continue — nothing here auto-halts a run.

### Fixed (adversarial review, before release)
- **`install.sh`** never copied the new `implementor-result.schema.json` — every real install would have had `validate-result --type implementor|test_implementor` fail with "Schema file not found" (advisory-only, so silently swallowed), permanently discarding a `blocked` signal in exactly the `main-session` case this feature targets. Added to the copy list; file count corrected 4 → 5.
- **`driver validate-result`** used a strict JSON parser with no fence tolerance, unlike a json role's `default` normalizer — a model fencing its status JSON despite the "do not fence" prompt directive would have had its result silently treated as absent. Now falls back to the same fence/prose-stripping normalizer json roles get, with a regression test.
- **`dp-implementor.md` Rule 10 / `dp-test-implementor.md` Rule 2** ("never touch `.dev-pipeline/`" / "stay inside `test_paths`") had no exception for the new result-status write, directly contradicting the new final step that requires it. Both rules now explicitly exempt the output-directive path.
- **`SKILL.md` Global Rule 5** claimed "a bash runner's result file is already schema-validated by run-stage" — true for json roles, but `judge()` never schema-validates a file role's optional status JSON, so `states/implementation.md`/`test_implementation.md`'s own instruction to call `validate-result` after a bash runner contradicted this global rule. Rule 5 now carves out the file-role exception.
- **`states/implementation.md`** referenced "[Step 4]'s result-status check" where it meant Step 3 (the check that actually runs before the empty-delta guard) — a mismatch with the correctly-numbered mirror text in `test_implementation.md`.
- **`test_implementation.md`'s checklist** was missing the "empty-delta guard applied when no blocked status was found" item `implementation.md`'s checklist already had.
- **The `blocked`-relay wording** in both state files quoted `<concern>` unconditionally, but the schema does not force `concern` non-null even when `status: "blocked"` (documented as doc-only, not schema-enforced) — both now fall back to `summary` when `concern` is absent.

### Versioning note
MINOR: new schema, two new `validate-result` types, and new (fully optional, backward-compatible) role behavior. A result-status file's absence is handled identically to before this release; no existing config, run, or prompt breaks.

## [6.4.0] - 2026-07-13

Adds `--worktree`: a per-run flag (not a config key) that isolates a pipeline
run's code edits and working-tree git bookkeeping in a fresh git worktree +
branch instead of the project's own working tree, so a run never touches the
user's real checkout while it's in progress and independent runs can proceed
concurrently. On `done`, the branch is merged back (after verifying the
checkout is safe to merge into) and the worktree is removed; a `failed` run's
worktree is preserved for manual debugging/cleanup instead.

### Added
- **`driver.py init --worktree`.** Validates `project_dir` is a git repo with an existing HEAD, then `git worktree add`s a checkout at `<project_dir>/.dev-pipeline/worktrees/<run_id>` on a new `dev-pipeline/<run_id>` branch (off `project_dir`'s current HEAD/branch, recorded as `worktree_base_ref` — a SHA if HEAD was detached). If `project_dir` is a strict subdirectory of a larger repo, `work_root` is adjusted to the matching subdirectory inside the new checkout (`git worktree add` checks out the whole repo, not just the subtree). `run_dir` is now claimed atomically (`mkdir(..., exist_ok=False)` in a retry loop, re-picking `rid` via `reserve_run_id` on collision — `reserve_run_id` alone only narrows a same-second collision window from `run_id_new()`'s 1-second resolution, it doesn't close it), and any failure after the worktree is created — including a `latest`-symlink precondition or an unexpected disk error — rolls the worktree, branch, and `run_dir` back via a `finally` block, so a failed `--worktree` init genuinely leaves nothing on disk (not just "before `run_dir` exists," which left a gap a die() between worktree-add and the final write could fall into). `state.json` gains `work_root` (the worktree checkout, or `project_dir` for a non-worktree run — identical either way to every prior run), `worktree_branch`, and `worktree_base_ref` (all optional in `state.schema.json`, unvalidated at runtime like the rest of `state.json`, so old runs are unaffected).
- **`driver.py cleanup-worktree --run <run_dir>`.** Idempotent teardown of a `--worktree` run's checkout + branch (a no-op for a non-worktree run): `git clean -xdf` the checkout (the `test` stage routinely leaves build/test caches there), `git worktree remove --force` it, then `git branch -d` (safe delete only — never `-D`; an unmerged branch is reported, not force-discarded). This is the sole place a worktree/branch is removed; merging is not its job.
- **`work_root` joins `tdd_mode` as an always-echoed value** (`cmd_advance`'s `transition()`), and `worktree_branch`/`worktree_base_ref` are echoed at `done`/`failed`. Every git-touching state file (`implementation.md`, `test_implementation.md`, `review.md`, `done.md`, `resume.md`) now reads `work_root` from the echo for its `git -C .../cd ...` commands instead of `project_root` — identical under a normal run, the isolated worktree checkout under `--worktree`. `cmd_run_stage`'s runner `cwd`/`{project_root}` placeholder substitution (the placeholder *name* is unchanged for existing `RUNNERS.md` templates) and both `build_stage_input` call sites (`transition()`, `cmd_resume`) now resolve to `work_root`, falling back to `project_dir` for old stage-input/state data. `cmd_resume`'s manual-recovery recipe (printed when `last-advance.json` is missing) also targets `work_root`.
- **`states/done.md` §Step 2 (new): merge + cleanup, worktree runs only.** Before attempting `git merge --no-ff <worktree_branch>` into `project_root`, verifies `project_root` is still on `worktree_base_ref` (falling back to a commit-SHA comparison for a worktree created from a detached HEAD, which has no branch to return to) *and* clean of **tracked** changes (`status --porcelain --untracked-files=no` — deliberately ignoring untracked files, since the planner's `plan.md` sits untracked in `project_root` by design in the default flow and would otherwise fail this check on every single run; git's own merge still refuses if an untracked file would actually be clobbered). The merge is skipped entirely (not attempted-then-aborted) if either check fails, and the worktree/branch are left untouched either way. A merge conflict likewise stops without an automatic `--abort`, showing the conflicting files and leaving resolution to the user. `cleanup-worktree` runs only after a successful merge. `states/failed.md` preserves a worktree run's checkout for debugging and points the user at `cleanup-worktree` to remove it manually — the pipeline never auto-discards a failed run's work.
- Docs: `AGENTS.md` (new "Worktree isolation" subsection; the `project_dir`/`work_root` split threaded through the runner-abstraction, change-manifest, and echo-channel sections; the security/trust-model sandbox note reconciled — `--worktree` isolates from `project_dir`'s working tree, it does not add a tool sandbox), `README.md` (usage + Runtime directory + Driver CLI), `agents/skills/dev-pipeline/SKILL.md` (Step 0, Run Context, Role Execution), all touched `states/*.md`.

### Versioning note
MINOR: `--worktree` is fully opt-in and backward-compatible — a run started without it behaves byte-for-byte as before (`work_root` simply equals `project_dir`, and every echoed/state field this release adds is new, not repurposed). No existing config, state.json, or install breaks.

## [6.3.0] - 2026-07-12

Removes the hardcoded 10-minute (600s) default timeout on bash runners: a
runner with no `timeout` set now runs unbounded instead of being SIGKILLed
at 600s. `timeout` stays available as an opt-in per-runner cap, unchanged.

### Changed
- **`driver.py`: bash-runner `timeout` is now optional with no default cap.** `cmd_run_stage` no longer falls back to `600` when a runner omits `timeout` — it passes `None` through to `_run_one`, which now blocks on `proc.wait(timeout=None)` (stdlib's documented indefinite-wait behavior) instead of capping at 10 minutes. The post-exit process-group drain (waiting out a backgrounded group-mate after the direct child exits) is likewise uncapped when `timeout` is `None` — an accepted trade-off documented in `_run_one`'s docstring: a runner that backgrounds a job it never reaps (`… & true` with a non-exiting child) will hang run-stage indefinitely; set an explicit `timeout` on that runner if you need a hang backstop. Runners with `timeout` set behave exactly as before (hard cap, whole process group SIGKILLed on expiry).
- **`_resume_live_window`'s heuristic accounts for unbounded runners.** This best-effort heuristic (decides whether to flag a resumed run as `possibly_live`, prompting the SKILL to confirm before re-dispatching) previously assumed every runner without an explicit `timeout` took 600s. With unbounded now the default, that assumption would under-estimate how long a runner might legitimately still be running, letting `cmd_resume` silently treat a still-live unbounded runner as dead and risk a double-dispatch. The per-runner fallback used by this heuristic (`_RESUME_ASSUMED_UNBOUNDED_RUNNER_SECS`, only used here — it does not bound actual execution) is now 24h instead of 600s: erring long only costs an extra confirmation prompt on a genuinely dead run, whereas erring short risked working-tree corruption from a concurrent double-dispatch.
- **Docs** (`AGENTS.md`, `RUNNERS.md`, `agents/skills/dev-pipeline/SKILL.md`): every "timeout defaults to 600s" statement updated to describe the new unbounded-unless-set behavior, including the guidance that a quiet bash-runner log is not proof of a hang (there is no default backstop killing it) and that hang detection now requires an explicit `timeout`.

### Added
- `test_no_timeout_runs_unbounded` (`test/test_driver.py`): a bash runner with no `timeout` key runs to completion (`sleep 2`) without being killed — a regression guard for `_run_one`'s `timeout=None` path (deadline computation, `proc.wait`, and the group-drain loop all handle `None` without raising or misreporting a timeout).

### Versioning note
MINOR: this changes `driver.py`'s runtime behavior for any existing config that omits a runner's `timeout` (that runner now runs unbounded instead of being capped at 600s) — backward-compatible in the sense that no existing config becomes invalid and no install breaks, but the default *behavior* for unset `timeout` genuinely changes, which is more than a docs/patch-level change.

## [6.2.1] - 2026-07-12

Refines 6.2.0's bash-runner observability with real CLI runs: adopts a codex
flag that makes its log genuinely useful, deliberately declines the
equivalent for claude, and reduces the token cost of the SKILL's background
polling. Docs/config-template only — no `driver.py` logic changes (see
Versioning note below).

### Added
- **`codex` templates gain `-c model_reasoning_summary=auto`** (`RUNNERS.md`, all four roles). Verified: this makes codex stream genuine natural-language reasoning text mid-run (e.g. `"I'm reading the contract and diff first, then I'll inspect every changed file..."`) plus the shell commands it runs and their output — previously the log showed only a banner, the echoed prompt, and the final answer, with a long silent gap between. `-o {output_file}` result capture is untouched and still validates cleanly (confirmed via `driver._normalize_output` + schema validation) — the flag only adds stdout content, so `output_directive()`'s command-shape branching (`driver.py`) is unaffected. Verified end-to-end through the real `driver run-stage` for three of the four roles (implementor, tester, reviewer); the fourth, test_implementor, is inconclusive — that run hit this account's codex usage quota mid-task rather than completing, though it showed rich reasoning text streaming right up to that point (see `RUNNERS.md`'s Verified combinations table for the per-role detail).

### Changed
- **SKILL.md §Role Execution: separated log *checking* from user-facing *relaying*.** Checking a runner's log (a single file read) is cheap; composing a "still running" note every cycle is not. The guidance now checks every ~30–60s as before, but only relays a note to the user when the log has new content since the last relay — a log that never changes (e.g. a claude json-role reviewer) now gets a sparse fallback relay (~90–180s) instead of one every check. This is CLI-agnostic by construction (it reacts to "did the log change," never to which CLI produced it) and does not weaken the underlying always-background-if-possible default — the point of that default (a multi-minute call shouldn't leave the session looking hung) is preserved by the fallback cadence, not removed.
- **`states/{implementation,test_implementation,red_test,test,review}.md`**: the "prefer running in the background" sentence in each now notes that a quiet log doesn't mean the runner is stuck, pointing at `SKILL.md §Role Execution` for the reasoning instead of repeating it five times. Their checklist items changed from treating "the log was polled" as a success condition (which read as a failure for a runner whose log is quiet by design, or on a foreground-only host) to "checked periodically ... relayed only when there was something new to say," matching the new SKILL.md guidance.
- **`states/review.md` no longer names an LLM.** It previously said "e.g. a stdout-redirect claude runner" when explaining why some reviewer logs stay quiet — a Global Rule 8 violation (state files must reference roles abstractly; which LLM runs a role belongs only in `config.runners.<role>`). Reworded to name the command *shape* (stdout-redirect), not the CLI.
- **`RUNNERS.md`**: log-strategy table's codex row updated to reflect the new flag (still ✅ real-time, now with genuinely useful content); a new "Why the claude json role doesn't stream reasoning" section records that a full `stream-json` + `--json-schema` + `tee` + exit-code-preserving-subshell + extraction pipeline for claude's tester/reviewer was prototyped and verified working end-to-end (real-time log growth, correct exit code, clean schema-valid result) but rejected — the complexity cost wasn't worth it once this account's claude CLI (2.1.207, observed 2026-07-11) turned out to return empty `thinking` fields (an opaque `signature` blob instead of readable text), leaving only tool-call names visible. The prototype's `--json-schema` payload was supplied by hand-editing `_run_one`'s `subst` dict in the verification harness, not through a real `driver.py` placeholder — `{schema_file}` isn't one of the six placeholders `driver.py` actually substitutes, so reviving this design would need a matching `driver.py` change first, not just the command shape recorded in `RUNNERS.md`. Re-evaluate if a future claude/account streams genuinely readable reasoning. The file-role `stream-json` recommendation stays (it's cheap there — no extraction needed) but now says plainly it shows tool names, not reasoning. Also records (Prerequisites) that this account's local codex config (`model_reasoning_effort=low`, `gpt-5.4-mini`) answered without actually reading the contract/diff in roughly 3 of 5 test runs, while still returning a schema-valid result — a local reliability characteristic, not a `RUNNERS.md`/`driver.py` bug, tracked for future investigation.

### Existing installs
If you already ran `--update-config` under 6.2.0, your `config.json` has the *old* codex commands baked in verbatim — this release doesn't change them for you. `--update-config` recommends from your project's **installed** `RUNNERS.md` copy (`.agents/skills/dev-pipeline/RUNNERS.md`, written by `install.sh`), not this source repo's copy, so re-running `--update-config` alone won't pick up 6.2.1's changes — **re-run `install.sh` first** (installs 6.2.1's `RUNNERS.md`/`SKILL.md`/`states/`), then `/dev-pipeline --update-config` to get `-c model_reasoning_summary=auto` (and any other `RUNNERS.md` refinements) into your recommendations.

### Versioning note
This is a PATCH bump, not MINOR: `driver.py`'s logic and state machine are byte-for-byte unchanged (only `__version__` itself differs), no existing install breaks, and no config auto-changes (`RUNNERS.md` is human/`--update-config`-facing only — "Nothing here is read by the driver"). 6.1.1 is a related but not identical precedent — it was a patch that included both a `driver.py`/schema change (the `source` field removal) and a `dp-planner.md` prose behavior change, so it doesn't establish "prose-only is always patch" on its own; it's cited here only for "shipped prose behavior changes have been treated as patch-eligible before," not as an exact match. A reasonable counter-argument is that shipping a new observability capability in the installed templates is "backward-compatible new functionality" and thus MINOR by strict SemVer; noted here for the record rather than treated as settled.

## [6.2.0] - 2026-07-11

Adds `cline` as a third supported bash-runner CLI, real-time observability for
every bash runner, and a verified runner-command catalog.

### Added
- **Live bash-runner log streaming.** `_run_one` now connects a bash runner's combined stdout+stderr directly to `<iter_dir>/<role>-runner.log` (truncated fresh each `run-stage` call), so a long-running LLM CLI's progress is observable via `tail -f` while it is still executing, not only after it exits. `run-stage` echoes the path as `log_file` on both success and `all_runners_failed`. Error/timeout reasons now quote a tail of this log instead of the old in-memory `stderr[-300:]` (the old pipe-based capture is gone — stdout/stderr go straight to a file, removing the prior `communicate()`-deadlock class of risk entirely). `SKILL.md` §Role Execution documents the companion pattern: run a bash-runner `run-stage` call in the background where the host supports it, and poll the log every ~30–60s to keep the user informed instead of going silent for the runner's whole timeout window.
- **`cline` as a third bash-runner CLI**, alongside claude/codex. `agents/dev-pipeline-tools/RUNNERS.md` is a new verified command catalog — one template per role × CLI, each combination actually run end-to-end (including through the real `driver run-stage` path, not just standalone) before being marked verified. Because cline has no clean-stdout mode or native result-file flag, its json-role result strategy is prompt tool-writer (the model Writes `{output_file}` itself) rather than a stdout/`-o` capture — and because `--auto-approve` is all-or-nothing (no per-tool allowlist like claude's `--allowedTools` or codex's `-s read-only`), a cline tester/reviewer carries the same no-hard-sandbox caveat as a `subagent`/`main-session` runner; `RUNNERS.md` and `states/update_config.md` both surface this so claude/codex stay the default recommendation for read-only roles.

### Changed
- **`output_directive()` collapses to two branches by command *shape*, not CLI identity**, keeping bash-runner prompts as close to identical as the underlying CLIs allow: a command whose template already references `{output_file}` (claude's `> {output_file}` stdout redirect, or codex's CLI-native `-o {output_file}` result flag) is told to give the JSON as its final answer only; a command with no such reference (cline) is told to write it to that exact path itself. This also **fixes a latent bug**: previously only a literal `> {output_file}` redirect was recognized, so a codex `-o {output_file}` runner was wrongly told to write the file itself (impossible under `-s read-only`, since that's a model tool-write, not codex's own harness-level result capture) — codex reviewers/testers now get the correct instruction.
- **`dp-tester.md` / `dp-reviewer.md`** — unified their output-instruction wording to the same transport-neutral sentence ("...either as your final answer text, or written to the exact file path given"), matching the `output_directive()` change above; previously `dp-reviewer.md` was written as if the file-write path were the only option.

### Fixed (found by an adversarial review of this release before it shipped)
- **`_run_one` no longer reports a runner "done" while a group-mate it backgrounded is still running.** Switching stdout/stderr from a `PIPE` to a direct file redirect (above) removed the pipe-EOF wait that `communicate()` used to provide for free — the direct child's own exit is not proof the whole process group is finished. Reproduced concretely: a command like `real-work & true` returned in ~10ms with `ok: true`, while the backgrounded work (and its log output) was still 2s from completing. Fixed by polling the process group for emptiness, bounded by whatever remains of the runner's `timeout`; a group-mate that outlives that budget is killed and reported as a timeout, so this can never hang longer than the configured limit, and adds no measurable overhead to the (overwhelmingly common) non-backgrounding case.
- **The `cline` runner templates in `RUNNERS.md` originally piped through `sed` to strip the ANSI color codes cline emits even off a TTY, and that pipe caused two real bugs**, both traced to the same root cause: `/bin/sh` reports a pipeline's LAST command's exit status (sed's, almost always `0`) unless `pipefail` is active — not POSIX, silently a no-op on `dash` (`/bin/sh` on Debian/Ubuntu) — so a crashing `cline` could be reported as a false `ok: true`; and plain `sed` fully block-buffers a pipe when its output isn't a TTY (measured on both BSD and GNU sed), so the log stayed at 0 bytes until the whole command exited, silently defeating real-time streaming for cline specifically. A POSIX-portable exit-code-capture pattern plus `sed -u` fixed both (verified end-to-end, including a `PATH`-shadowed failing fake `cline` correctly returning `ok: false`) but added real complexity for what it bought — so the templates now run `cline` **directly, with no pipe at all**: its exit code and real-time output both come through unmodified because there's no pipe left to lose them through. The cost is that `<role>-runner.log` now contains raw ANSI escapes for a cline runner (fine for a human `tail -f`; strip them host-side only if relaying an excerpt somewhere that won't render them, e.g. a chat message) — see `RUNNERS.md`'s "Why the cline templates don't strip ANSI" for the full trade-off and the abandoned intermediate fix.
- **`RUNNERS.md`** incorrectly claimed cline has no flag for a separate system prompt; it does (`-s`/`--system`), the project just doesn't use it (a deliberate convention — see the file for why) — the false technical claim is corrected without changing the command templates.

## [6.1.1] - 2026-07-11

### Removed
- **The review-result `source` field.** It was write-only provenance: no state file read it, `done.md` never surfaced it, and it duplicated `config.snapshot.json`'s `runners.reviewer[0].type`. It was also the root cause of a correctness bug — `dp-reviewer.md` told the role to always emit `"source": "bash-runner"`, and the driver only corrected it to the true execution mode inside `finalize-stage`/`run-stage`'s `judge()`; if that stamp step was ever skipped (e.g. a `subagent`/`main-session` reviewer whose `finalize-stage` call didn't run), the false `bash-runner` value passed `advance`'s schema re-validation undetected, because it was a valid enum member. Removing the field removes the possibility of a false value entirely. `review-result.schema.json` drops `source` from both `required` and `properties`; `dp-reviewer.md`'s example output and checklist no longer mention it; `_finalize_json` no longer takes a `source` argument. For old-run compatibility, `advance` strips a legacy `source` key from a result persisted by a pre-6.1.1 driver before re-validating (new emissions are still rejected at `finalize-stage`/`run-stage`).

### Changed
- **`dp-planner.md`** — when the interface has real alternatives (e.g. exceptions vs. a result value, a data shape, how a function is decomposed), the planner now surfaces the 1–2 leading options with a one-line trade-off each instead of silently picking one, since the interface is the one HOW decision it owns and it binds every downstream role. `## Background` is reframed from a bare "why" to "why + what prompted it + the intended outcome", giving the reviewer and implementor clearer intent to judge the diff against.

## [6.1.0] - 2026-07-10

Re-introduces `--resume`, removes an orphaned subcommand, and folds Karpathy-style discipline into the authoring role prompts.

### Added
- **`--resume [<run_dir>]` / `driver resume`** — continue an **interrupted** run from the state it stopped in, without re-running `init` (which starts a NEW run) or redoing completed stages. Every `advance` now persists its full landing echo to `<run_dir>/last-advance.json` (written **before** `state.json`, so a crash between the two is disambiguable); `driver resume` replays it. Handles: parked-at-init (→ advance), normal replay (re-emits the exact echo incl. runner arrays + re-persists a byte-identical `stage-input.json`), the crash window (advance died before persisting → re-run advance, idempotent), terminal states (replays the full `done`/`failed` echo for idempotent finalization), a best-effort `possibly_live` concurrency flag, and a precise manual recipe for a run with no `last-advance.json`. `states/resume.md` adds the SKILL-side delta recovery (worktree-vs-index minus the manifest, boundary-checked, `record-changes`d) so a pre-crash authoring edit is never silently dropped. Ported from the parked 5.3.0 branch and adapted to the 6.0.0 flow (no header; attempts are auto-recorded by advance).
- **Karpathy-style discipline in the authoring prompts** — `dp-implementor.md` sharpens its scope rule to **minimum, surgical changes** (nothing speculative; touch only what the contract requires; do not refactor unrelated code or delete pre-existing dead code) and to **surface assumptions instead of guessing** when the contract is ambiguous. `dp-test-implementor.md` frames each test as the **executable success criterion** for its Acceptance Criterion and adds a **test-only-what-is-specified** rule (no speculative/redundant tests).

### Removed
- **The orphaned `normalize-review --source codex` subcommand** — its only caller, the pre-3.0.0 `codex-adversarial-review` runner type, was removed in 3.0.0; no state file, runner, or doc referenced it. (A codex reviewer is still fully supported as a bash runner emitting plain review-result JSON through the `default`/`passthrough` normalizer.)

### Changed
- Conservative MD pass: trimmed a couple of clearly-redundant restatements (the files are deliberately dense LLM-executed prose, so load-bearing rules/checklists/structure were preserved).
- Provider-neutrality: replaced the Claude-Code-specific `/advisor` reference in `done.md`/`dp-tester.md` with host-agnostic wording ("a dedicated advisory/code-review capability").

## [6.0.0] - 2026-07-10

Config/plan flow redesign: the `plan.md` config header is **removed**, config lives solely in `config.json` and is written by a new conversational **`--update-config`** flow, and `main-session`/`subagent` handoffs get a firm single-role persona preamble. Also: `advance` records retry context to `attempts.md` itself (the `append-attempt` subcommand is gone), and the LLM-named `claude-cli`/`codex-cli` normalizers are replaced by a single `default`. Folds in the reviewer-independence guidance drafted for 5.4.1. **Breaking** — existing installs must reconfigure.

### Removed (breaking)
- **The `plan.md` `dev-pipeline-config` header is gone.** `plan.md` is now a pure spec body (Requirements, Acceptance Criteria, Interface). All header machinery is deleted: `parse_plan_header`, `merge_plan_header`, the `_HEADER_PROSE_KEYS`/`_HEADER_EXEC_KEYS` whitelists, the `--header-approved` flag (on `init` and `validate-config`), and the `driver.allow_unattended_header_merge` opt-in. `init` now reads the whole plan file as the contract and snapshots `config.json` verbatim; there is nothing untrusted to merge, which **simplifies the trust model** (the plan carries no config).
- **`driver set-runners` is replaced by `driver apply-config`** (see Added). The one-time, runners-only, refuse-when-configured write is gone; config setup is now the re-runnable `apply-config`.
- **The `append-attempt` subcommand is removed** — `advance` now records the retry context to `attempts.md` itself (see Changed), so there is no separate step to call (or forget).
- **The `claude-cli`/`codex-cli` normalizer names are removed** — replaced by a single LLM-agnostic **`default`** (see Changed). A config using an old name is now rejected by the schema enum.

### Added
- **`driver apply-config --config <path> --values-file <path>`** — the sanctioned config-write path behind `--update-config`. Deep-merges a partial `{driver?, llm?, runners?}` values file into `config.json` (only the named leaves change; a role's whole `runners` array replaces wholesale), validates the merged result (placeholders/invalid runners → nothing written), writes atomically, and seeds the config from the template first if absent. Unlike the removed `set-runners`, it is **re-runnable** — config only ever changes here, kept conservative. Safety: it never deletes the config even when `--values-file` points at the config itself, and a failed apply on an absent config leaves nothing on disk (seed happens only on a valid merge).
- **`--update-config [<plan>]` entry mode + `states/update_config.md`** — a conversational, host-session step (like the planner) that recommends the per-role **runners** (execution mode + model), the **`llm.*`** instructions, and the **`driver`** gate keys, gets the user's approval (required even under `--auto-run`), and calls `apply-config`. A plan path is **optional** (it sharpens the recommendations); omit it to reconfigure from the repo + current config. `--plan`/`--request` **auto-run** it (with their plan) when the config is incomplete; run it standalone to reconfigure.
- **`bootstrap-config` reports `config_complete`** — true when `config.json` is ready to run (runners configured **and** no placeholders), so the SKILL knows whether the config gate needs to run. Reported on both the `created` and `exists` paths.
- **`main-session`/`subagent` persona injection** — `run-stage` now prepends a firm role-switch preamble to the assembled system prompt for handoff modes ("act SOLELY as the dev-pipeline `<role>` … disregard any prior role/context; **do ONLY the work THIS role's instructions define, then STOP — do not take on the other pipeline stages**"; the role instructions win for that role's own work, so e.g. the implementor's build-check is untouched), so prior-role/context bleed cannot weaken the role and a `main-session` implementor does not run the project's test suite itself. `SKILL.md §Role Execution` adds the matching discipline: freshly Read the `system_file` at each role start, and re-anchor as the orchestrator after the role. Bash runners are unaffected (fresh subprocess + hard sandbox).
- **Reviewer-independence rule in `dp-reviewer.md`** (drafted for 5.4.1, shipped here) — "You did not write this code — review it as an independent auditor; judge only the diff+contract from disk, do not rely on prior context or memory of how it was produced." Assembled into the reviewer prompt for **every** mode. **Honest limit:** a same-session reviewer retains latent memory after compaction, so this is best-effort independence, not equivalent to a fresh subagent — ordering stays bash/subagent > main-session.

### Changed
- **`config.example.json` ships `runners` as the `unconfigured` sentinel** (was concrete claude bash defaults). The test suite and the real-LLM e2e harness now define their concrete runners inline instead of reading them from the template.
- **`migrate-config` resets runners to `unconfigured`** (was: replace with the template's bash defaults) — a legacy config is converted to the setup state, then reconfigured via `--update-config`. It also **drops removed `driver` keys** (e.g. the pre-6.0.0 `allow_unattended_header_merge`), which `apply-config`'s deep-merge cannot delete — so a 5.x config carrying one stays repairable.
- **`advance` records the retry context to `attempts.md` itself** — when it routes a failure back to a retry (test→implementation, review→implementation/test_implementation, red_test not-confirmed→re-author) it writes the failure log / blocking findings / vacuous-tests note directly, using the result it already loaded. The old two-step "advance then `append-attempt`" (which a `main-session` orchestrator could forget) is gone; `states/test.md`/`review.md`/`red_test.md` drop the manual step.
- **Normalizer `default` replaces `claude-cli`/`codex-cli`** — the two were identical (both strip a markdown fence + extract the outermost JSON), so they collapse into one LLM-agnostic `default`, which is now the default for both bash and handoff json roles (`passthrough` remains the strict opt-in). A `normalizer` on a **file** role (implementor/test_implementor, which produce a git delta, not JSON) is now rejected, and a removed/unknown normalizer in a config is **named with a hint** (not the generic oneOf error). A pre-6.0.0 name frozen in a run's `config.snapshot.json` still normalizes **leniently** at runtime (any non-`passthrough` value ⇒ tolerant), so an in-flight run resumed after upgrading does not silently start rejecting fenced output.
- **The 5.4.0 absolute ban on a `main-session` reviewer alongside a `main-session` implementor is relaxed to a preference** (drafted for 5.4.1). It over-restricted the exact host it targeted: one with *neither* an LLM CLI *nor* a subagent tool forces every role to `main-session`. Now: prefer `subagent`/`bash` for the reviewer; a `main-session` reviewer is acceptable **only as a last resort**, as a best-effort gate (compact first, rely on the persona preamble + the reviewer's independence rule, warn the user).
- **Global Rule 10's config-write exception** now names the `--update-config`/`apply-config` flow (was `set-runners`). `SKILL.md` gains the `--update-config` entry mode and config gate, drops the header trust gate (old Step 7) and the runner-setup dialog (old Step 5, subsumed by `--update-config`); `states/planning.md` writes a spec-only plan; `dp-planner.md` no longer authors a config header. `AGENTS.md`/`README.md`/`install.sh` updated to match.
- **Default iteration budgets raised**: `max_test_iteration` 3→5 (retries after a test failure) and `max_test_implementation_iteration` 2→3 (test re-authoring when RED is not confirmed) — 3 total attempts was tight for a retry loop meant to catch fixable implementor/test-author mistakes, not just structural ones. `max_review_iteration` stays 3.

## [5.4.0] - 2026-07-09

`config.runners` — previously the one setting nobody ever inferred or confirmed — is now configured through a one-time interactive dialog right after the config is first bootstrapped, instead of silently copying the template's concrete claude commands.

### Added
- **`driver bootstrap-config` seeds `runners` as `"unconfigured"`** — each role gets `[{"type": "unconfigured"}]` instead of the template's concrete bash commands. `config.example.json` itself is untouched (still the known-good bash defaults `migrate-config`, the real-LLM e2e harness, and the test suite rely on); only the newly written `.dev-pipeline/dev-pipeline.config.json` differs.
- **`driver set-runners --config <path> --runners-file <path>`** — the one-time write of the user-confirmed `runners` into a still-unconfigured config: validates the given runners (schema shape + actionable business-rule messages — bash-needs-command, no-command-on-subagent/main-session, homogeneous array, and named errors for unknown/legacy/`unconfigured` types so the SKILL's repair loop can act on them), then atomically replaces `runners` and deletes the scratch file on success (left in place on failure, for the retry). Refuses to run once runners are already configured — edit the config file directly after that.
- **`save_json` is now atomic** (temp file + `fsync` + `os.replace`) — a crash mid-write can no longer truncate `config.json` or `state.json`.
- **`validate-config` detects "not configured yet"** — a config with any `unconfigured` role fails with an actionable message (before the generic schema error), pointing at the interactive setup or `set-runners` directly.
- **`SKILL.md` Step 5: interactive runner-setup dialog** — runs whenever `bootstrap-config` reports `runners_configured: false` (a fresh bootstrap **or** a first run that was interrupted before setup finished — the setup is resumable, not deadlocked), for **both** `--request` and `--plan`, even under `--auto-run`. Detects available CLIs (`command -v claude`/`codex`), proposes a runner per role with reasoning in a single batched message (mirroring the planner's Step 2 confirmation pattern) — bash with a scoped tool envelope when a CLI is available (reviewer defaults to read-only, the only mode with a **hard** sandbox); `subagent`/`main-session` otherwise, with the no-hard-sandbox trade-off stated plainly for the reviewer, and never a `main-session` reviewer when the implementor is also `main-session` (self-review). A bounded (3-attempt) repair loop handles `set-runners` validation failures. This is the SKILL's one sanctioned exception to Global Rule 10 ("never modify the user's config yourself"), scoped to a config whose runners are still unconfigured. `bootstrap-config` reports `runners_configured` on both the `created` and `exists` paths; `migrate-config` refuses a still-unconfigured config (it converts a legacy config, not the setup path).

### Changed
- `bootstrap-config`'s `required_fields`/`next_action` output no longer implies runners are ready; it points at the new setup step first.

## [5.3.0] - 2026-07-09

Role runners gain two **host execution modes** alongside `bash`, so a role can run in the host session instead of shelling out to a CLI — chosen per role, kept LLM-free (no host agent-definition files).

### Added
- **`config.runners.<role>` execution modes** — besides `{type:"bash", command, …}`, a runner may now be `{type:"main-session", normalizer?}` (the host LLM performs the role itself, after compacting the conversation — works on any host) or `{type:"subagent", model?, normalizer?}` (the host spawns a subagent with the driver-assembled prompt injected — no `.claude/agents` file needed, so it stays provider-neutral; `model` is selectable). A role's runner array must be homogeneous (cross-mode fallback is a future feature).
- **`driver run-stage` handoff** — for a `main-session`/`subagent` runner the driver assembles + persists the prompt (as always) but cannot execute it (a subprocess can't call the host's Task tool), so it emits `{mode, system_file, user_file, output_file, model?, compact_first?}` and the SKILL executes it per the new **`SKILL.md §Role Execution`** section (dispatch a subagent, or compact-then-run in the main session; STOP if a subagent runner lands on a host with no Task tool). The `Task` tool is re-added to the SKILL's `allowed-tools` (ignored by hosts that lack it).
- **`driver finalize-stage --run --role [--stage-input]`** — normalizes (strips fences), schema-validates, and persists the canonical JSON for a result the SKILL got from a main-session/subagent runner — the exact post-processing a bash JSON role gets inside `run-stage` (shared `_finalize_json`), so results validate identically regardless of who produced them. File roles are a no-op (their result is the git delta).
- **`validate-config` rules** — accepts the new types; rejects a bash runner without `command`, a main-session/subagent runner *with* one, and a heterogeneous runner array — each with a precise message. The pre-3.0.0 `claude-subagent` type is still rejected (not confused with the new `subagent`, which carries `model`, not `agent`).

### Changed
- `run-stage`'s no-command guard now allows main-session/subagent runners (they have no command by design) while still rejecting an unsupported/legacy type. The bash JSON validation path was factored into `_finalize_json` and shared with `finalize-stage`.

### Security
- `subagent`/`main-session` runners have **no hard tool envelope** (LLM-free means no host agent-definition files); the executor runs with the host's tools, contained only by the role prose (role prompts were reworded to be tool-envelope-agnostic — e.g. "do not run anything even if a Bash tool is available"). A `subagent`/`main-session` **reviewer/tester** reviews untrusted code with write access — for a read-only role prefer a `bash` runner with a scoped `--allowedTools`. Also: don't run `main-session` for the reviewer when the implementor is also `main-session` (the gate becomes self-review). The driver now **stamps the review-result `source`** with the true execution mode (`bash-runner` / `host-subagent` / `main-session`) instead of the role self-reporting a fixed `bash-runner`, so an audit reflects how a review was actually run (schema enum extended). `bash` remains the default and the portable/sandboxable option; the new modes are opt-in and host-coupled. Documented in `AGENTS.md`, `README.md`, and `SKILL.md §Role Execution`.

## [5.2.0] - 2026-07-07

Stronger conversational planner: plans are contract-detailed but implementation-agnostic, and the required config-header values are decided **with the user**.

### Added
- **`dp-planner.md` guidance** — new Global Rules ("right-size to one increment", "specify WHAT, delegate HOW / every added detail must be a testable AC or a real constraint"); Step 1 now captures **concrete reuse targets** (`file:symbol`) and the new-file directory, and derives build/install/test commands **by reading the project's build files** (choosing a test command that runs the new tests *with* the existing suite, so regressions aren't missed); Interface calls for data shapes/error modes; a new optional **`## File Layout`** section (kept consistent with `test_paths`); `## Constraints / Notes` carries explicit `Reuse:` pointers; Acceptance-Criteria guidance now requires one-behavior, concrete, deterministic criteria including edge/error cases.

### Changed
- **Required config-header values are confirmed with the user during planning.** The planner presents the derived `tester.*` commands and (TDD) `test_implementor.framework_instruction` + `test_paths` with their evidence and has the user confirm/correct them instead of silently guessing. In the `--request` flow this confirmation **is** the human consent the executable/gate keys require, so `states/planning.md` now sets `header_approved = true` from it — the confirmed values merge into the run snapshot **even under `--auto-run`** (a hand-written `--plan` still runs the planner-less path and stays gated by SKILL Step 0). `config.json` is never overwritten — the header always merges into the per-run `config.snapshot.json`. The batched confirmation covers **all** executable/gate keys (`tester.*`, `test_paths`, `review_block_severity`, `tdd_mode`), and `header_approved` is set only when that confirmation actually happened. Removed the old `--auto-run` + placeholder-config planning stop — the planner now confirms and fills those values instead.

## [5.1.0] - 2026-07-06

Default runners are now **all `claude`, pinned to the `sonnet` model**; the shipped default reviewer is claude (codex is no longer the default). Role/orchestrator prose is kept LLM-neutral.

### Changed
- **`config.example.json` (bootstrap template)** — every default `claude` runner (`implementor`, `test_implementor`, `tester`, `reviewer`) now passes `--model sonnet`, pinning the model instead of relying on the CLI default. The **codex reviewer runner was removed** from the default `reviewer` array, which now ships a single claude reviewer. Codex remains fully supported as an opt-in runner (the `codex-cli` normalizer, `codex exec -s read-only`, and `llm.reviewer.scope` are unchanged) — add it back to `config.runners.reviewer` to use it.
- **LLM-neutral prose** — the `done` commit `Co-Authored-By` trailer is no longer hardcoded to `Claude`; it names the orchestrator model actually running the skill. Removed the vestigial `model:`/`tools:` frontmatter from the `dp-*.md` role prompts (stripped at assembly; per the "no LLM name in prose" rule). Generalized "codex then claude"/"codex fallback" wording in `states/*.md`, `SKILL.md`, `dp-reviewer.md`, `README.md`, `install.sh`, and `driver.py --help` to reference `config.runners.reviewer` order instead of naming the default LLMs. `AGENTS.md` security/architecture notes updated to reflect the claude default reviewer. The `done` state's "Update CLAUDE.md" step now targets the project's agent memory doc generically (`AGENTS.md`, the open standard; `CLAUDE.md` is just one host's variant/symlink).

### Fixed
- **Review diff omitted brand-new files** — `states/review.md` built the reviewer's `changes_diff` with `git diff HEAD -- <manifest paths>`, which silently drops **untracked** files. For a change consisting of newly-created files (e.g. the first file on a branch), the reviewer received an empty/partial diff and the `dp-reviewer.md` empty-diff guard could raise a spurious blocking finding — observed causing an extra review→implementation round-trip in an end-to-end run. The diff step now marks manifest files intent-to-add (`git add -N`) before diffing and resets afterward, so new files appear as `new file` hunks while the working tree is left unchanged. The reviewer's empty-diff guard is unchanged (a genuinely empty diff still means "nothing to review").
- **Runner timeout orphaned the LLM CLI** — `run-stage` ran each runner via `subprocess.run(shell=True, timeout=…)`, which on timeout SIGKILLs only the direct child shell, leaving the LLM CLI it spawned orphaned (reparented to PID 1) and still running (wasting compute and able to write its output file late). `_run_one` now starts the runner in its own session (`start_new_session=True`) and SIGKILLs the whole **process group** on timeout — or when the driver itself is interrupted. (Limits: a grandchild that calls `setsid()` itself escapes the group, and a `SIGKILL` of the driver leaves nothing to clean up.)

### Migration
- No action needed for existing installs — their `.dev-pipeline/dev-pipeline.config.json` is unchanged. New runs bootstrapped after upgrading get the sonnet-pinned, claude-only reviewer default. To keep a codex reviewer, add its runner to `config.runners.reviewer`. To use a different claude model, change `--model` in the runner commands.

## [5.0.0] - 2026-07-05

Conversational **planner** front-end; `plan.md` becomes the single contract (config header + spec body); `spec.md` / the `spec_author` role are removed.

### Added
- **`dp-planner.md` + `states/planning.md`** — a conversational planner that runs in the **host session** (not a headless runner). `/dev-pipeline --request "<goal>"` refines the goal, explores the repo read-only, asks the user when ambiguous, decides TDD/no-TDD, and writes one `plan.md`, then runs the pipeline. `--auto-run` skips the post-plan approval gate (planning-phase questions still happen).
- **`plan.md` config header** — a leading fenced `dev-pipeline-config` JSON block. `init` parses it and merges a **trust-tiered whitelist** into the run's `config.snapshot.json` (never `config.json`): prose keys (`design_instruction`, `focus`, `framework_instruction`, `reviewer.scope`) always; executable/gate keys (`tester.*` commands, `test_paths`, `review_block_severity`, `tdd_mode`) only with human approval (`init --header-approved`, set by the SKILL on approval) or the durable `driver.allow_unattended_header_merge`. `runners` are **never** merged. Parsing is **fail-closed**: a malformed header is a hard error, never a silent fallback.
- **`driver validate-config --plan <path>`** — validate the config exactly as `init` will (header merged, plan body sections checked).
- **`driver.allow_unattended_header_merge`** (optional config bool) — opt into unattended executable/gate header merges.

### Changed (breaking)
- **Removed `spec.md` and the `spec_author` role.** The header-stripped plan **body is the contract**, written by `init` to `<run_dir>/contract.md` and read by the test author, implementor, and reviewer. `init` validates the required body sections deterministically (`## Requirements`, `## Acceptance Criteria`, and `## Interface` under TDD) with non-empty checks — replacing the LLM `INSUFFICIENT` refusal. Section validation runs **before** any run directory is created.
- **Removed the `--tdd` / `--no-tdd` flags.** `tdd_mode` is sourced solely from `driver.tdd_mode` (which a plan header may set) and frozen into `state.tdd_mode` at init.
- **State key `spec_path` → `contract_path`** (with a `spec_path` fallback so an in-flight pre-5.0.0 run stays inspectable). The `plan_path` echo to downstream roles was dropped — roles read only `contract.md`.
- **`runners.spec_author` removed** from the schema/template; a config still carrying it is rejected with a `migrate-config` hint. The run-stage `"named"` category and `INSUFFICIENT` machinery were removed.
- `install.sh` now installs `dp-planner.md` and `states/planning.md` (9 state files) and no longer `dp-spec-author.md`.

### Migration
- Re-run `bash install.sh <project>`. Old configs carrying `runners.spec_author` fail validation → run `driver migrate-config --config <path>` (drops it). A pre-5.0.0 run in flight should be finished with the driver version that started it. Hand-written plans now need the section headings above; add a `dev-pipeline-config` header (or keep the instructions in `config.json`).

## [4.0.0] - 2026-07-03

Make the install layout **provider-neutral and multi-host**. The role prompts
are no longer Claude Code subagents (since 3.0.0 they are just LLM-agnostic prose
the driver assembles), so they move inside the skill, and the skill installs into
the **open Agent Skills standard** location `.agents/skills/dev-pipeline/` — read
natively by Codex, Gemini CLI, Cursor, Kiro, OpenCode and others. Hosts that
don't read that standard yet get their own entry point. **Breaking** — existing
installs must be reinstalled (`bash install.sh <project-dir>`).

### Changed
- **Source layout**: the `claude/` directory is gone. The skill lives at
  `agents/skills/dev-pipeline/`, and the role prompts move from `claude/agents/`
  into the skill's own `agents/` subdir (`agents/skills/dev-pipeline/agents/dp-*.md`).
- **Install layout**: `install.sh` installs the canonical skill into
  `<project>/.agents/skills/dev-pipeline/` (prompts under `agents/`).
  `driver.role_prompt_path` resolves prompts from `<skill_dir>/agents/`, so every
  installed copy is self-contained.
- **Per-host entry points**:
  - **Claude Code** — a **real copy** at `.claude/skills/dev-pipeline/`. Claude Code
    does not read `.agents/skills/` yet (anthropics/claude-code#31005) and won't
    follow a symlinked skill directory (#14836), so a copy is required, not a symlink.
  - **Cline** — a thin pointer at `.clinerules/workflows/dev-pipeline.md` (slash
    `/dev-pipeline.md`) that reads and follows `.agents/skills/dev-pipeline/SKILL.md`.
  - **Codex / Gemini / Cursor / …** — no wiring needed; they discover
    `.agents/skills/` directly.
- **Committing the install**: stage `.agents/skills/dev-pipeline/`,
  `.claude/skills/dev-pipeline/`, and `.clinerules/workflows/dev-pipeline.md`.
  `.agents/` is the single source of truth; the self-evolution commit in `done.md`
  edits `.agents/` and mirrors the change into the `.claude/` copy.

### Fixed
- Upgrading over a pre-4.0.0 install: `install.sh` replaces the old real
  `.claude/skills/dev-pipeline` directory (or a 4.0.0-dev symlink) with the real
  copy and removes the stale `.claude/agents/dp-*.md` prompts.
- The driver now warns on stderr when a role's prose file is missing instead of
  silently running with a stub system prompt.

## [3.0.0] - 2026-06-30

Run every LLM role through a single **bash runner** so the pipeline is
host-agnostic: any LLM can drive the loop, and each stage can use a different
LLM. The Claude-Code subagent path is removed. **Breaking** — existing configs
must be migrated.

### Added
- **`driver run-stage --role <role>`**: the driver deterministically assembles a
  role's prompt from its LLM-agnostic `dp-*.md` (frontmatter stripped → system) +
  the persisted `stage-input.json` (inputs), runs the configured bash runner(s)
  front-to-back, and validates by category — file roles (exit 0), JSON roles
  (result written to `{output_file}` → normalizer → schema), named roles
  (spec_author: required sections / `INSUFFICIENT:` marker). One error-fed retry
  before fallback. Normalizers: `passthrough` / `claude-cli` / `codex-cli`.
- **`dp-spec-author`** role + runner: the spec is now authored by a runner, not
  the orchestrator, so the whole creative path is LLM-agnostic.
- **`driver migrate-config`**: converts a pre-3.0.0 config (claude-subagent /
  codex-adversarial-review runners) to the bash defaults (incl. `spec_author`).
- First principle, documented and enforced: **role `.md` files are LLM-agnostic**
  (no model/tool/CLI references); the LLM, flags, and per-role tool envelope live
  only in `config.runners.<role>`. Swapping/adding an LLM is a config-only change.

### Changed / Breaking
- `config.runners.<role>` items are now `{type:"bash", command, normalizer?,
  timeout?}` only; `claude-subagent` and `codex-adversarial-review` are removed
  from the schema. `runners.spec_author` is now required. `validate-config`
  detects the removed types and points at `migrate-config`.
- `config.example.json` ships per-role bash runners with minimal tool envelopes
  (claude `--allowedTools` by role; codex `exec -s read-only` reviewer + claude
  fallback), validated by a real-CLI spike.
- The SKILL and every state file call `driver run-stage` instead of dispatching a
  subagent / assembling prompts inline; `SKILL.md` drops the `Agent` tool. The git
  baseline/boundary/manifest bookkeeping and the `done` commit are unchanged.
- `review-result.source` gains `bash-runner`; the reviewer no longer claims a
  specific backend (it does not know which LLM runs it).

### Migration
- Run `python3 .claude/skills/dev-pipeline/driver.py migrate-config --config
  <project>/.dev-pipeline/dev-pipeline.config.json`, then review the generated
  runner commands. Update the driver and the installed skill **in lockstep**.
- Requires the `claude` and/or `codex` CLI on PATH for the default runners.
- **Security:** default `claude` runners run headless with pre-approved tools and
  no OS sandbox; `plan.md`/`spec.md`/code are untrusted. Run dev-pipeline in a
  sandboxed/throwaway environment and keep each role's `--allowedTools` minimal
  (read-only roles use a stdout-redirect command with no `Write`). See AGENTS.md
  "Security / trust model".

## [2.3.1] - 2026-07-01

### Fixed
- A **skipped** test stage now validates when the tester emits `command: null`.
  The `test-result` schema required `command` to be a string, so a skipped stage
  (which runs no command) failed schema validation — forcing a needless retry.
  `command` is now nullable (like `exit_code`), and `dp-tester` is told to emit
  `command: null` for skipped stages.

## [2.3.0] - 2026-06-30

The implementor build-checks its code before handing off, so compile errors are
caught early instead of bouncing through the tester.

### Changed
- `dp-implementor` now runs the project's `build_instruction` after implementing
  (skipped for "no build step"), fixes compile errors within its turn (soft cap of
  2–3 rebuilds), and only then hands off. It still must not run the separate
  install/test stages — the tester remains the authoritative build/install/test
  gate. `build_instruction` is now echoed on every transition into `implementation`.

### Notes / limitations
- The implementor's build is a best-effort early check, not a replacement for the
  tester's build (which may run in a cleaner/different environment) — it reduces
  bounces from obvious compile errors but adds a second build per iteration.
- **Keep build output gitignored and outside `test_paths`.** Build artifacts the
  implementor produces are part of its git delta: gitignored untracked files are
  excluded automatically (`--exclude-standard`), but a non-gitignored artifact
  under `test_paths` can trip the role-boundary check, and a build that rewrites a
  *tracked* file (e.g. a lockfile) can land that change in the commit. Gitignore
  build output and do not let `test_paths` overlap the build directory.

## [2.2.0] - 2026-06-30

Harden RED-phase failure classification so an unimplemented feature is not
mistaken for an environment failure, and forbid the orchestrator from silently
editing the user's config.

### Added
- **Config guardrail (Global Rule 10).** The orchestrator must never modify
  `.dev-pipeline/dev-pipeline.config.json` itself, nor let an agent do so. If at
  any point it judges the config needs changing (validation failure, a wrong
  tester instruction, an environment halt, a runner change), it must STOP, propose
  the exact change to the user, and let the user apply/confirm it before
  continuing — never edit-and-proceed. Reinforced in `init`/`failed` states and in
  every write-capable agent (`dp-implementor`, `dp-test-implementor`, `dp-tester`).

### Changed
- `dp-tester` now distinguishes a **missing third-party dependency/toolchain**
  (`environment`) from a **missing first-party symbol that is part of the feature
  under test** (`code`). The latter — e.g. `ModuleNotFoundError` for a module the
  spec defines, or a compile error referencing a not-yet-implemented function — is
  the expected RED signal, not an environment problem.
- The `red_test` state now passes the tester an explicit RED-phase context:
  production is intentionally absent, so import/compile/symbol failures pointing at
  the spec's interface must be classified `code`. This prevents a misclassification
  from halting the run (`red_test` treats `environment` as a hard halt). The driver
  state machine is unchanged — `fail`+`code` still confirms RED → implementation,
  and genuine `environment` failures still halt.

## [2.1.0] - 2026-06-30

Commit only what the pipeline produced, and make every state decision flow
through the driver's echoes instead of the config snapshot.

### Added
- **Change manifest** — a new `driver record-changes` subcommand accumulates the
  files each authoring agent actually wrote (the same per-step delta already used
  for the role-boundary check) into `<run_dir>/changed-manifest.txt`, de-duplicated
  and excluding `.dev-pipeline/` artifacts. The `done` commit now stages **only**
  manifest paths (with `git add -A -- <path>` so deletions are committed too)
  instead of `git add -A`, so untracked junk **not produced by the authoring
  agents themselves** (cscope, ctags, and build/test caches — the latter are
  generated in the separate `test` state, after the delta snapshot) no longer
  lands in the commit — no per-run `.gitignore` upkeep required. The `review`
  state's dp-reviewer fallback scopes to the manifest as well.
- `tdd_mode` and every config-derived value a destination state needs
  (`design_instruction`, `test_paths`, the per-role runner arrays,
  `run_self_evolution`) are now echoed by **every** `driver advance`. State files
  read these echoes; reading `config.snapshot.json` for control flow is now
  forbidden (new Global Rule 9). This removes a class of resume/compaction bugs —
  notably recovering `tdd_mode` from `config.snapshot.driver.tdd_mode`, which is
  wrong under a `--tdd`/`--no-tdd` override (the authoritative value is the frozen
  `state.tdd_mode`).

### Changed
- The per-agent delta is now computed `project_root`-relative
  (`git -C <project_root> diff --name-only --relative` + `ls-files --others`) so
  the manifest, boundary check, and commit agree on one path base even when the
  config lives in a repo subdirectory.
- In legacy (`--no-tdd`) runs the `implementation` state now also stages a baseline
  and records the manifest, so non-TDD commits get the same junk filtering.

### Compatibility
- MINOR bump: no driver API breaks. A run started by an older driver (no manifest)
  resumes fine — `done` falls back to the legacy `git add -A` flow and warns. All
  newly echoed values are read with `.get(default)`.
- **Update the driver and the skill in lockstep.** A partial install (new
  `states/*.md` against an old `driver.py`) would call `record-changes` on a driver
  that lacks it; the call fails, no manifest is written, and `done` silently falls
  back to `git add -A` — re-admitting junk. `install.sh` copies both together, so
  this only affects manual partial updates.

## [2.0.0] - 2026-06-29

Test-Driven Development support. The pipeline can now author tests from the spec
and prove they fail (RED) before writing code, then make them pass (GREEN).

### Added
- **TDD flow** (default): `init → test_implementation → red_test → implementation
  → test → review → done`. New states `test_implementation` (a new
  `dp-test-implementor` agent writes tests from the spec) and `red_test` (the
  existing `dp-tester` proves those tests fail; a failing run is the success
  condition). Disable per run with `--no-tdd` or `driver.tdd_mode: false`.
- `driver.tdd_mode` (config, default true) and `--tdd` / `--no-tdd` flags on
  `init` and `validate-config` (precedence: flag > config > default). The
  resolved value is frozen into `state.tdd_mode`; `state.red_phase` tracks the
  one-time RED gate.
- `llm.test_implementor` config (`focus`, `framework_instruction`, `test_paths`)
  and `runners.test_implementor`; `driver.max_test_implementation_iteration`
  (default 2) bounds re-authoring when RED is not confirmed.
- New `check-boundary` subcommand + role guard: the test author may only touch
  `test_paths`, the implementor may never touch them. The driver owns a
  deterministic glob matcher (`**` = any depth, `*` = within a segment).
- Review-failure routing is finding-aware under TDD: a blocking finding in a
  test file routes back to `test_implementation`; production findings route to
  `implementation`.
- `spec.md` gains a `Test Targets / Interface` section under TDD, and the init
  state requires Acceptance Criteria concrete enough to test (it stops and asks
  rather than fabricating tests for a too-vague plan).
- New `dp-test-implementor.md` agent; `TestTDD`, `TestUpgradeSafety`, and
  `TestCheckBoundary` suites in `test_driver.py`.

### Changed
- **BREAKING:** TDD is on by default. Upgrading a 1.x install: the new config
  keys are optional in the schema (code-level defaults), but because `tdd_mode`
  defaults to true a config without `llm.test_implementor` is rejected at
  `validate-config`/`init` — add the `test_implementor` block, or set
  `tdd_mode: false` / run `--no-tdd` to keep the legacy flow. Refresh the
  installed schema by re-running `install.sh`.
- SKILL.md is now a thin orchestrator (Global Rules, Step 0, Run Context,
  state→file index); each state's procedure lives in
  `claude/skills/dev-pipeline/states/<state>.md` and is read on demand. The
  driver echoes the per-step `iter_dir` so each state file is self-contained.
- `dp-reviewer.md` clarifies that read-only means "never *run* tests" — test
  source code is in review scope, and a test that contradicts the spec is a
  legitimate high-severity finding (test style/coverage nitpicks stay ≤ medium).
  This guidance is also in the default `reviewer.focus` so the codex path sees it.
- `dp-implementor.md` must not create/modify `test_paths` files under TDD.
- `install.sh` installs `dp-test-implementor.md` and the `states/` directory.
- All new state/iteration keys are read with `.get(default)`, so a run created
  by an older driver resumes on the legacy path without crashing.

## [1.3.0] - 2026-06-28

### Added
- Done-state retrospective (SKILL Step 5.3) now reports the model running the
  orchestrator (main session) and, for each state, the runner/method that
  actually carried out the work (claude-subagent + agent name, bash command, or
  codex vs dp-reviewer fallback), making a finished run's execution path
  traceable from the retrospective alone.
- The codex reviewer now receives the spec through the focus text (codex has no
  dedicated spec flag), so it can review changes against the spec's Acceptance
  Criteria instead of focus text alone.

### Changed
- `dp-tester.md` / `dp-reviewer.md`: the JSON example in each agent is now the
  single source of truth for output shape; rules no longer re-list keys or tell
  the tester to read `test-result.schema.json`. Field-level constraints and
  enum meanings (per-stage `status`, `severity`) are defined once, reducing the
  risk of emitting placeholder strings like `"pass or fail"`.
- SKILL Step 3 no longer passes a schema path to the tester — the driver still
  enforces the shape via `validate-result`.
- SKILL Step 4.4 reviewer instruction references only the spec (the reviewer
  reads spec.md, never the plan).
- SKILL Step 5.4 spells out exactly which installed files self-evolution may
  edit and commit (`.claude/agents/dp-*.md`, `.claude/skills/dev-pipeline/SKILL.md`).
- `README.md` and `CLAUDE.md` updated to note that the spec is passed to the
  codex reviewer and that self-evolution may also update `SKILL.md`.

### Removed
- `dp-reviewer.md`: dropped the redundant "fallback reviewer" sentence (no
  behavioral effect; already stated in the frontmatter description).

## [1.2.0] - 2026-06-28

### Added
- `driver.py bootstrap-config [--project <dir>]` — seeds
  `.dev-pipeline/dev-pipeline.config.json` from the template when it is absent.
  The driver detects the project root (git top-level, else cwd), creates the
  directory, copies the template, and idempotently adds `.dev-pipeline/` to
  `.gitignore` (in a git repo). Emits a JSON object with
  `status` (`created`/`exists`), `config_path`, and `required_fields`. Existing
  configs are never overwritten.

### Changed
- Config seeding moved from `install.sh` into the skill. On the first
  `/dev-pipeline` run, the SKILL calls `driver bootstrap-config` when no config
  is found, then stops so the user can fill in the tester instructions and
  re-run. This makes the pipeline self-bootstrapping for anyone who obtains the
  repo without knowing about `install.sh`.
- `install.sh` no longer creates `.dev-pipeline/dev-pipeline.config.json`.
  Instead it copies `config.example.json` next to the installed `driver.py`
  (`.claude/skills/dev-pipeline/config.example.json`) so `bootstrap-config` can
  find the template standalone. It still adds `.dev-pipeline/` to `.gitignore`.

## [1.1.1] - 2026-06-27

### Added
- Deterministic test suite for `driver.py` in `agents/dev-pipeline-tools/test/`.
  Drives the driver as a CLI subprocess (as the SKILL does) and verifies state
  transitions, the review gate (severity and verdict modes), schema validation,
  and the auxiliary subcommands — without invoking any LLM agent or codex.
  Standard library only. Run with
  `python3 agents/dev-pipeline-tools/test/test_driver.py`.

## [1.1.0] - 2026-06-27

### Added
- `driver.py --version` (also `-V` / `version`) prints the dev-pipeline version.
- `dev_pipeline_version` is recorded in each run's `state.json` for audit.
- `install.sh` prints the version it installs and how to check it afterward.

### Changed
- The implementor and reviewer agents now receive **file paths** (plan, spec,
  attempts, diff) instead of inlined file contents; agents read large files
  themselves via the Read tool. Small config strings remain inline.
- `dev-pipeline.config.json` moved from the project root into the gitignored
  `.dev-pipeline/` directory, so it no longer clutters the project root or gets
  confused with the project's own source files.
  **Note:** this is a relocation — copies installed from 1.0.0 keep their config
  at the project root. Re-run `install.sh` (or move the config) to adopt 1.1.0.
- The installed `.claude/` machinery is intentionally NOT gitignored (its history
  is tracked, e.g. for self-evolution). `install.sh` instead instructs the user
  to commit the installed agents + skill before running, so they stay out of the
  working-tree review scope.

### Fixed
- Test state: the tester now receives the authoritative schema path and the exact
  allowed keys, and on schema-validation failure the orchestrator re-dispatches to
  the tester instead of running build/install/test itself (which violated the
  delegation rule). `dp-tester.md` forbids inventing fields like `failure_stage`.
- Review scope: documented gitignoring build outputs, and stopped the installed
  dev-pipeline files from being swept into the working-tree review scope.

## [1.0.0] - 2026-06-27

### Added
- Initial release: automated **implement → test → review** loop for Claude Code.
- Deterministic state machine in `driver.py` (Python 3 stdlib only).
- Specialized agents: `dp-implementor`, `dp-tester`, `dp-reviewer`.
- Orchestrator skill `dev-pipeline` (`/dev-pipeline --plan <path>`).
- Codex adversarial-review as primary reviewer with `dp-reviewer` fallback.
- Pluggable runner abstraction (ordered backends with fallback).
- `attempts.md` oscillation prevention; environment-vs-code failure routing.
- `install.sh` copies driver + schemas for standalone operation.
