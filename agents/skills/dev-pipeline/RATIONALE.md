# Why the orchestrator rules are what they are

**Not read at runtime.** `SKILL.md` and `states/*.md` are loaded on every run —
`SKILL.md` once per invocation, a state file on every single transition — so
anything an executing orchestrator does not need in order to *act* is paid for
repeatedly and buys nothing. The rules stay there; the incident histories that
produced them live here, for whoever maintains those files.

Read this when you are about to weaken, reorder, or "simplify" one of the rules
below. Each of them looks arbitrary until you know what it cost.

---

## Global Rule 3 — a later stage's result is never yours to act on

An orchestrator that has just performed a `main-session` role still has full tool
access and fresh context on the code. When the *next* stage then reports a
failing `test-result.json` or blocking review findings, hand-fixing it is the
locally sensible move and the wrong one: it takes the work outside the
state machine, so no boundary check, no manifest entry, and no provenance marker
covers it. The result is `driver advance`'s input; the fix goes through
`run-stage` like any other role's work.

## Global Rule 9 — never read `config.snapshot.json` for control flow

Every value a destination state needs is echoed by the `advance` that lands
there (see AGENTS.md, "Determinism: the advance echo is the single channel").
Two sources for one decision is how a state file and the driver come to disagree
about, say, `tdd_mode` — and the driver is the one that owns the transition. The
snapshot is an audit record.

## Global Rule 12 — the advance echo is context, never a dispatch decision

Which fields an advance carries varies by destination state by design. An
orchestrator once read `review`'s landing echo having no runner array — unlike
`implementation`/`test`/`test_implementation` — as "nothing to dispatch here,"
and reviewed the code itself instead of calling `run-stage`. `review`'s echo now
carries a `reviewer_runners` array too, purely for symmetry; it changes nothing
about the rule. The only answer to "who executes this?" is the `mode` field of
that role's own `run-stage` JSON.

The 7.7.0 provenance marker exists for the same incident: it stops an
orchestrator that reviewed in-session from feeding that fabricated result
straight into `advance`. It is not a security boundary — see AGENTS.md's
"Result provenance" note.

## `snapshot-baseline` — the baseline is a tree object, not the index

`snapshot-baseline` follows its `git add -A` with `git write-tree`, and that tree
hash is the delta's baseline. `git diff <tree>` **without** `--cached` reports
tree-vs-working-tree regardless of what is currently staged, so a path the role —
or a `build_instruction` it runs via Bash — re-stages with its own `git add` is
still caught. The bare `git diff` this replaced compared working-tree-vs-index
and went blind the moment anything was re-staged, silently dropping the path from
the manifest, the review diff, and `done`'s commit — which actively discards it,
since `done` clears the index before staging manifest paths. (7.5.1)

The baseline must stay **per-entry**. Diffing against `HEAD`, or unioning in
`git diff --cached`, would report everything staged since the run began — nothing
commits until `done`, so that means the previous iteration's files, the `test`
state's caches, and any pre-run dirty edit, resurfacing in the next role's delta
and tripping false boundary violations.

## `repair-boundary` — why a revert is never a blind checkout-or-delete

This is the driver's only file-deleting command. It reverts a violating path from
the baseline tree when the path exists there, and removes it only on a
**confirmed absence** — never because a `checkout` failed, which can happen for
reasons that have nothing to do with the path being new.

Three incidents shaped that rule:

- **7.5.2** — an unconditional revert deleted a pristine file whenever the
  baseline file was simply absent.
- **7.5.3** — the same class of deletion was reachable through a baseline hash
  that was present, 40 characters, and merely unresolvable (nothing pins the
  baseline tree to a ref; a `git gc` a `build_instruction` happens to run can
  prune it). Hence `git cat-file -t <hash>` must print exactly `tree` before the
  hash is trusted.
- **The `index`-mode branch** (taken when no baseline tree resolves) had no
  equivalent confirmation at all: it deleted whenever `checkout` returned
  non-zero. It now probes the index (`ls-files --error-unmatch`) — a tracked path
  existed before the role ran, so a checkout that failed for some other reason
  (an index lock, an unmerged entry) must not take it out.

The existence probe is prefix-aware for a reason that is easy to miss:
`git write-tree` snapshots the whole repository even from a subdirectory and
`<tree>:<path>` resolves from the tree root, while `git checkout <tree> -- <path>`
takes a pathspec and *is* prefix-aware. Getting this wrong reports "confirmed
absence" for a pristine file whenever `work_root` is a strict subdirectory of the
repo — and the caller then deletes it.

`no_match` is refused outright: there, `violating` is the role's *entire* output,
so reverting would delete everything the test author produced over a `test_paths`
typo.

## Passing a delta — `--changed-file`, not `--changed`

A shell variable holding a multi-line delta, re-expanded unquoted, word-splits
differently across shells (bash does by default; zsh does not unless `${=VAR}`,
an array, or `setopt SH_WORD_SPLIT`). A real incident collapsed a 13-path delta
into one corrupted `changed-manifest.txt` line this way, which then made `done`'s
commit silently no-op. Hence: the driver writes the delta to a file itself and
the path never passes through a shell variable at all. (7.4.0)

`done.md`'s manifest-staging loop surfaces a failed `git add -A -- <path>` for
the same reason — but does not treat "nothing got staged" as fatal on its own,
since a normal multi-iteration run legitimately reverts files it created.

## `finish-authoring` — why three commands became one, and why repair stayed out

`collect-delta` → `check-boundary` → `record-changes` ran back-to-back in every
authoring state, each taking nothing but `--run` and a path the driver had just
written itself. Every one was an orchestrator turn, and a turn re-bills the whole
conversation. Consolidating also removes the opportunity to run them out of order
or skip one — the same argument that moved the git commands into the driver in
7.9.0/7.10.0.

`repair-boundary` is deliberately **not** part of it. Chaining a destructive
action off a verdict computed in the same breath is exactly the coupling the
blast-radius note argues against; a violation comes back as
`next_action: "repair"` and the caller decides.

## Runner execution modes — the token cost, alongside the security one

The security argument (a `main-session`/`subagent` runner has no hard tool
sandbox) is in AGENTS.md. There is a cost argument pointing the same way:

- **bash** — the orchestrator holds only the `run-stage` JSON. One blocking call.
- **subagent** — the whole assembled prompt (persona preamble + the role's
  `dp-*.md`, 6–15 KB) transits the orchestrator's window so it can be passed
  through, and again on a rejection retry.
- **main-session** — the assembled prompt *and* all of the role's work product
  (the code it read, the edits, the build output) land in the orchestrator's
  window, where every later turn re-bills them. `compact_first` is the mitigation
  and it is best-effort.

Prefer `bash` runners where a CLI exists — cheaper and sandboxed, for once the
same answer.
