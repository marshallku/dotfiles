# Harness reference

The detail behind the rules in `~/.claude/CLAUDE.md`: what each hook does, where it
logs, why it is shaped the way it is, and the history of what broke. CLAUDE.md is loaded
into every session, so it keeps only the rules; read this file when you change the
harness, debug a hook, or need to know why a rule exists.

Tests: `cd ~/.claude/scripts && python3 -m unittest discover -s __tests__` and
`cd ~/.claude/scripts/codex-harness && python3 -m unittest discover -s __tests__`
(on macOS put Homebrew's bash first on PATH; /bin/bash 3.2 is not supported).

## The tools

The full collaboration surface, mapped to where they belong in the workflow:

| Stage | Tool | Mode | Notes |
|---|---|---|---|
| Quick design Q during work | `/ask-codex "q"` | foreground, read-only, 1 turn | Low-effort, treat as 30s consult. Do not use for trivia you are 80%+ confident on. |
| Plan validation before implementation | `/codex-plan` | foreground, read-only, **multi-round** | Same codex thread across rounds via `--continue`. Frames codex as adversarial planner, not implementer. |
| Sub-task delegation | `/codex-delegate` | **background, write** | Codex actually edits files. Returns job id; check progress with `--status`/`--tail`/`--result`. |
| Code review before commit | `/cross-review` | foreground, read-only, VERDICT loop | Runs while findings stay valid (safety limit 10), Fix-First triage. Hooks tied to exit code. |
| Direct script calls | `bash ~/.claude/scripts/codex-{ask,review,plan,delegate}.sh` | — | For scripting / CI / piping context via stdin. |

All four user-facing skills (`/ask-codex`, `/codex-plan`, `/codex-delegate`, `/cross-review`) route through `~/.claude/scripts/codex-exec.sh`, a thin runner over `codex exec --json`. Its contract: **stdout = the final assistant message only** (safe to parse for `VERDICT:`), **stderr = rendered progress** (`🧵 thread` / `🟢 turn started` / `▶ command` / `✓ exit N` / `💬 message` / `🔵 turn completed`), so codex is not a black box. Exit codes: `0` ok · `2` error · `3` resume unavailable · `124` timeout.

- **Thread resume is by explicit id.** `--thread-key KEY` persists the thread id under `~/.claude/state/codex-threads/<key>`; `--resume` continues exactly that thread. Keys are `plan-<repo_hash>` and `review-<repo_hash>-<session_hash>`, so an `/ask-codex` between VERDICT rounds can no longer hijack a resume — the failure mode of the old workspace-wide `--resume-last`. A missing or GC'd thread exits `3` and the wrapper degrades to a fresh round instead of failing.
- **Delegate jobs are plain files** at `~/.claude/state/codex-jobs/<repo-hash>/<id>.{meta,log,out,prompt}`. A background job is its own process group (`setsid`, or perl `POSIX::setsid` on macOS; the job confirms startup before the parent hands over the active lock), so `--cancel` takes down codex and its tool commands together; liveness is verified against the recorded process start time, so a recycled pid can't fake a running job.
- **Runs are visible while they run.** Each run keeps its event stream at
  `~/.claude/state/codex-live/<key>-<run>.jsonl` with `<key>-<run>.status.json` (state, round,
  session, pid, exit, verdict). `bash ~/.claude/scripts/codex-tail.sh [key-substring]` follows the newest
  run from another pane with the same renderer (`codex-render.jq`); `--list` shows recent runs.
  `session-start.sh` drops files older than 7 days. The ledger also records `effective_model` /
  `effective_effort` from `~/.codex/config.toml` when the call passes none.
- **Read-only sandbox limits are in `~/.codex/AGENTS.md`.** Nothing is writable (zsh heredocs, Go
  builds fail); codex ignores `$SHELL` and its shell snapshot resets PATH, so no wrapper env can
  fix it. AGENTS.md tells codex to use `python3 -c` / `bash -c` heredocs, skip Go builds, and
  silence the macOS xcrun-shim git warnings.
- `/ask-codex` runs at `medium` effort (`CODEX_ASK_EFFORT`); high ran p50 145 s for a 30 s consult.
- **Notifications are native again.** `codex exec` invokes the `notify` program from `~/.codex/config.toml`, so a finished turn pings the user by itself. Wrappers call `notify_codex_done` only for outcomes codex never reports (empty diff, timeout, spawn failure) — adding it to a success path double-pings.

> Migrated 2026-08-02 from the @openai/codex-plugin-cc app-server runtime (`~/dev/codex-plugin-cc` + `codex-companion.sh`). It was never installed as a Claude Code plugin (only its `codex-companion.mjs` was used, as a node CLI), its background job manager had 11 uses total — all on setup day — and its broker daemon had no idle timeout, leaking an 85–290 MB process pair per workspace until reboot. That leak was the sole reason `reap-codex-brokers.sh` + a launchd timer existed; both are gone.

Codex also auto-loads `~/.codex/AGENTS.md`, which mirrors this user's coding profile — so any codex call already follows the same principles (Rule of Three, anti-patterns, review format with `VERDICT:` contract).

## Waiting on codex — block foreground, do NOT poll

Codex calls (`/codex-plan`, `/cross-review`, a heavy `/ask-codex`) are slow — a multi-round plan or review runs for minutes. The wrong pattern, observed repeatedly in past sessions, is to launch codex and then wait on it with the **Monitor** tool (poll-for-condition), which times out and forces a manual re-arm. Each re-arm burns a turn and the loop reads as "still waiting" when nothing is actually progressing. That polling — not foreground execution — was the actual friction. Don't do it.

**Default: run the codex wrapper script foreground and block on it — ALWAYS pass an explicit `timeout`.** In the work-unit gate a cross-review or plan is the step that decides whether you commit; you wait on its verdict regardless, so there is nothing to overlap.

The one thing that makes foreground "look broken": the Bash tool's **default timeout is 120 s (2 min)**, but a real review/plan runs 3–8 min (the wrappers' own internal caps are 540 s for review, 420 s for plan). With the default, the Bash call is killed at 2 min and you see a half-finished review that "just exited" — so **set `timeout: 600000`** (the 10-min Bash maximum) on every foreground codex call. That, not backgrounding, is the fix. `notify_codex_done` still pings you on completion so you can step away during the wait.

**Do NOT background a gating review/plan.** A `run_in_background` Bash call returns instantly, so with nothing else to do you end the turn — the session goes idle and the verdict arrives detached from the flow. That is exactly the "nothing executes, it just exits" symptom. Background is only for the rare case where you have genuine independent work to do alongside codex (and never edit the same files codex is reviewing); there a backgrounded Bash command re-invokes you automatically when it exits.

- Codex call gating the next step (the usual case) → **foreground, `timeout: 600000`, block.**
- Codex call with real parallel work alongside (rare) → `run_in_background: true`, continue; you are re-invoked when it exits.
- **Never** → a `Monitor` poll-loop + re-arm, or a hand-rolled "poll for completion marker" background script, for a *local* codex job. Reserve `Monitor`/`ScheduleWakeup` for external state the harness cannot observe (a remote CI run, a deploy), never for a background job the harness already tracks.

## Auto-review — work-unit approval

**The work unit is the staged index.** `save.sh` commits the index only, so the commit gate and
the review both judge exactly that: `HEAD -> index`. Stage this work unit (`git add <paths>`), then
`/cross-review` (`codex-review.sh --session <id>`); unstaged and untracked files — another
session's edits in the same directory included — are in neither the review nor the gate. Nothing
staged → the review exits 2 instead of approving. `--base` does not apply; no baseline is needed.

Approval is content-addressed: `reviewed-<repo-hash>-<index-tree>` records the HEAD tree it was
reviewed against and the reviewer set. It is not bound to a session, so sessions never overwrite
each other's approval and any session may commit a reviewed tree. Further `git add`, or HEAD
moving, makes the pair stop matching. Unstaged edits never invalidate it. `--files`, `--focus`,
`--uncommitted` and branch mode are advisory and never approve. Markers older than 7 days are
GC'd by `session-start.sh`.

Path eligibility: documentation-only changes may skip;
single-file implementation, configuration and dependency changes still require review. A
repo-root `.reviewignore` (bash globs, `*` crosses `/`) marks automation-written data (bot memory,
sync metadata) as doc-like; protected paths (`SKILL.md`, `AGENTS.md`, `CLAUDE.md`, `.claude/*`,
`.codex/*`, `.reviewignore` itself) always require review.
The commit gate counts every staged path, whoever wrote it (Bash edits leave no log).
There are no review reminders: the commit gate already enforces approval. The Stop block
(`auto-cross-review.sh`) and the per-prompt reminder (`remind-cross-review.sh`), with the
session baseline and session-scoped diff they needed, were removed 2026-11-19 — in their last
30 days they cost 409 extra turns, 2276 dedup skips and 618 prompt injections.
`pre-commit-gate` judges the repository each command really commits in
(`hooks/_commit_targets.py`): reading `save.sh` (`grep`/`head`/`cat`) is not a commit, and
`cd ~/docs && ~/save.sh` is judged in `~/docs`; `bash -n FILE` only parses; `ssh host CMD` is
judged by its remote command (a remote commit, a commit-mentioning option such as ProxyCommand, or
a pipe into ssh falls back); a program fed by a pipe falls back when the line mentions a commit
(`echo "git commit" | bash` used to pass). Python is never treated as inert — allowed modules
reach `os` (`pathlib.os`) — so a python patch whose text mentions save.sh, run while unreviewed
content is staged, is still judged as a commit: write such patches with Edit/Write or a file.
Any shape it cannot fully parse falls back to the old substring match. `block-raw-git` asks the
same parser first (`--kinds`: `save`/`git`/`fallback` per directory), so `grep "git commit"`
and other reads no longer trip it; a fallback still goes through its regex. Empty/legacy `reviewed-*` markers are not approvals. Global opt-out remains
`~/.claude/state/auto-review-disabled`, only when requested by the user.

**Attribution is blocked at commit time** in three layers: `commit-policy-gate.sh`, `~/save.sh`
and the global `commit-msg` hook all reject a message line that starts with a co-author trailer
(anyone, not only AI) or the Claude Code "Generated with" line; the hook also catches the
`--trailer` / separate `-m` forms. Mid-line mentions (docs about the policy) pass.
GitHub writes merge commits server-side, past every git hook: its default squash message
(`COMMIT_MESSAGES`) appends `Co-authored-by:` for other authors and for trailers in the branch
commits. So the hook (`hooks/_gh_merge_policy.py`) denies `gh pr merge` (squash/merge) and
`gh api .../pulls/N/merge` without an explicit `--body` / `commit_message`. Pass a short summary,
or `--body ""` for the title only. `--rebase` replays commits under their own authors and passes.
It also checks `gh pr create|edit|merge` titles, bodies and `--body-file` for the same lines.
Hook denials must use `hookSpecificOutput.permissionDecision` — emit them with
`hook_permission deny <reason>` from `_lib.sh` (never `ask`: it waits for a human and
stalls autonomous loops; a test fails if any hook passes `ask`). The old top-level `{permissionDecision}`
shape is silently ignored and the tool runs: `commit-policy-gate` and `block-raw-git` were
log-only until 2026-10-30, and `careful-with-judge`, `protect-secrets`, `freeze` and
`plan-ssot-gate` until 2026-11-14 (their logs said "deny" the whole time; found by a
`claude -p` A/B probe). `scripts/__tests__/test_hook_contract.py` runs every deciding hook from
`~/.claude/hooks` and fails on the old shape. A helper a gate depends on failing must deny,
never allow (`careful-with-judge` denies deletes when `_rm_policy.py` fails): `commit-policy-gate` denies gh writes when `_gh_merge_policy.py` is
missing. `block-raw-git` also matches a heredoc that merely contains the words, so write
such content with Edit/Write, not a Bash heredoc.

For REVISE, verify each finding before accepting it, make minimal fixes, run relevant tests,
and send dispositions/evidence using `--resume --response-file`. Resume sends only the delta
from the prior snapshot. There is no fixed round cap: keep going while each round brings valid,
in-scope findings. Stop and present both sides' evidence on a repeated unresolved finding, or when
only invalid or out-of-scope findings remain (new issues in code the fixes did not touch).
From round 3 (`CODEX_REVIEW_RESTART_ROUND`, `0` = always resume) the review starts a new thread
with the full current diff plus the earlier rounds' CRITICAL sections and responses (clipped,
last 6), instead of resuming: a resumed thread replays everything, and input doubled per round
(329k → 680k → 1.2M → 1.9M on the work Mac). A finding that comes back at the same `file:line`
prints a warning (never blocks). `CODEX_REVIEW_RESUME_EFFORT` optionally lowers effort for
resumed rounds only.
`CODEX_REVIEW_MAX_ROUNDS` (default 10, `0` = none) is a runaway guard, not a convergence target. The skill defines this workflow for automatic and manual calls alike.

Snapshots (and the index tree, written through a copy of the index) create unreferenced Git
tree/blob objects; the user's index file and branches are unchanged. They follow normal Git object retention. Do not prune
objects during an active review.
Usage telemetry records round, snapshot, resume, verdict, elapsed time and cached tokens; missing
usage is explicitly marked. The actual model remains unknown unless reported by the CLI.

## Complete hook registry

**Bash hook cost.** Every Bash call runs seven PreToolUse hooks. The work-Mac audit measured
p50 337 ms per call and proposed one `pre-bash.sh` dispatcher. Not done: Claude Code runs matching
hooks in parallel (per its docs, not measured here), so wall time is the slowest hook, and a
dispatcher would merge five fail-closed gates into one failure domain. Instead the two gates that
started python on every call skip it when the command cannot commit (no `save.sh` and no
`git … commit`, a superset of the parser's own first test): `pre-commit-gate` 35 → 15 ms and
`block-raw-git` 32 → 12 ms per call on Linux, 58 → 39 and 51 → 37 ms on macOS (2026-11-22).
`protect-read` (~35 ms) keeps running its python policy on every call: a recursive walk rooted
above a protected path never names it, so no substring test can skip it safely.

**A gate that breaks must block.** By default Claude Code runs the tool call when a PreToolUse hook is
missing, crashes (any exit but 0 or 2) or times out. Every gate is registered with
`"onFailure": "block"`; a hook that decides nothing says `# @on-failure: open`, and
`scripts/hook-contract.py` reports any other. Reproduced on 2.1.358 for a missing file, a timeout and
`exit 1`. A hook that exits 0 with plain text still lets the call through. If a broken `_lib.sh`
blocks every tool, repair it from another terminal.

Every registered hook declares its event on line 2 — `# @hook-event: Stop`, or
`# @hook-event: PreToolUse=pre PostToolUse=post` when the argument picks the mode.
`scripts/hook-contract.py` checks settings.json against those lines (test + trip wire).
Removed 2026-12-31: `auto-handoff.sh` (git state on every Stop, about 2,900 runs in three weeks on the
Mac; only `/catchup` read it, and transcripts and git hold the same) and `pre-compact.sh`'s copy of it;
`plan-ssot-gate.sh` (two recorded runs; the Macs have no `dn`), and intent
capture: `intent-capture.sh`, off since 2026-06-30 (7,713 runs a week for about 2 files, no ack after
2026-05-29), `intent-finalize.sh`, the commit gate's intent branch, `save.sh`'s Intent trailers and
`codex-review.sh --intent-file`. The `/cross-review` brief states the intent.

| Hook | Event | Matcher | Purpose |
|---|---|---|---|
| `careful-with-judge.sh` | PreToolUse | Bash | Dangerous commands → deny or flagged, **never ask** (a prompt stalls autonomous loops; a deny with a reason lets the agent adapt). Recursive deletes are judged by `_rm_policy.py`, which walks the command like the shell (cd and `&&`/`||`/subshell outcomes, variables, mktemp, `bash -c`, `ssh`, `trap`, heredocs, `find -exec/-delete`) and resolves each operand: catastrophic roots deny, temp/scratch/build artifacts allow, the rest run and are recorded as `flagged`; a failing classifier denies. Plain force push (`--force`, `-f`, `+ref`; found by the same walker, so the words in a commit message or prompt do not count) denies — use `--force-with-lease`. DROP/TRUNCATE, `git reset --hard`, `kubectl delete`, docker prune are flagged. Read flagged commands in `harness-report.sh` ("Flagged", last 24h). **Blocked nothing until 2026-11-14** (top-level decision shape, see below). |
| `test-pipefail.sh` | PreToolUse | Bash | Prefix a piped test run with `set -o pipefail` so its failure is reported (see "Test evidence"). Decides nothing, fails open. Opt-out: `test-pipefail-disabled` |
| `freeze.sh` | PreToolUse | Edit/Write | Block edits outside `~/.claude/freeze-dir.txt` scope (night-agent sandbox). Without that file it exits before sourcing `_lib.sh` or reading stdin |
| `protect-secrets.sh` | PreToolUse | Edit/Write | Deny writes to `.env*` (templates `.env.example/.sample/.template` allowed), `.secrets`, `credentials`, `*.pem`, `*.key`, `id_rsa*`, `.ssh/`. Bash writes are not covered. |
| `env-guard.sh` | PreToolUse | Bash/PowerShell/Read/Grep | Keep environment secrets out of transcripts: deny calls that would print them (`env`, `cat .env`, `echo $TOKEN`) and name the `sv ls` / `sv get NAME` to run instead; commands that only use a secret pass. The judging is `sv hook` ([marshallku/sv](https://github.com/marshallku/sv)), which works from the command text and the owner's `sv hide` list. `sv allow` needs a person in a terminal. A failing `sv` denies everything; a missing one denies only text that looks like a dump, so its install script can still repair it. Prevents accidents only: `python -c`, `set -x`, `docker exec … env` are not seen. Codex gets it through `bridge.py` |
| `protect-read.sh` | PreToolUse | Bash/Read/Glob/Grep/Edit/Write/MultiEdit/NotebookEdit | Keep agents out of the paths in `~/.claude/agent-deny-paths` — **private, not in git, optional**: one `~/…` or `/abs` entry per line (directory or single file, `*`/`?`/`**` globs); missing, empty or malformed lines protect nothing and never error. Because the list stays out of git it cannot feed settings.json `Read(...)` rules, so this hook is the only layer; Claude Code's own rule never covered a recursive command rooted above the path (`grep -r TOKEN proj` printed the denied file, reproduced 2026-11-16 on 2.1.325). `_shell_parse.py` reads the command as the shell does (quotes, comments, heredocs, `$(…)`, `{a,b}`, subshells, pipelines) and `_read_policy.py` judges each command in the directories it can run in: `cd` to an existing folder moves the rest, one that may not have run adds to them. Denied: opened paths and globs inside an entry, paths inside code (`python3 -c`, heredocs), and walks (find, rg, fd, tree, du, tar -c, rsync, `grep -r`, `ls -R`, `cp -r`, `zip -r`) that reach an entry from the paths they name, within their depth limit. A walk passes when it leaves the entry's literal name out in a form whose semantics are pinned (`rg … -g '!NAME'` with only exclusions after it, `grep --exclude-dir=NAME`, `find ROOT -name NAME -prune -o …` also in a chain, `find … -not -path '*/NAME/*'` before any action, `fd -E NAME`, `tar`/`rsync`/`du --exclude=NAME`); the denial names every entry and the option to use. Not paths: search patterns, `git`/`gh` messages, a bare word that is only printed, what `ssh HOST` runs, prose. Blind to run-time paths (`$VAR`, xargs input, scripts walking the tree) and to codex. A failing helper denies while a list exists |
| `pre-commit-gate.sh` | PreToolUse | Bash | Block `save.sh`/`git commit` until the staged diff (HEAD → index) has a matching `reviewed-<repo>-<tree>` approval. A staged `.rs` change also needs `rust-lints-<repo>-<tree>.json` with result 0 or 2 from `rust_lints.py check --cached`; a missing or unreadable record denies |
| `commit-policy-gate.sh` | PreToolUse | Bash | Deny commits whose message has a line starting with a co-author trailer (anyone) or the "Generated with Claude Code" line; deny `gh pr merge`/API merges without an explicit body (GitHub's default squash message adds co-authors) and attribution in PR text. Opt-out: `commit-policy-disabled` |
| `block-raw-git.sh` | PreToolUse | Bash | UNCONDITIONALLY deny raw `git commit` (incl. `-C`/composed forms); allows save.sh and every other git subcommand (push, tag, …). Forces all commits through `~/save.sh`. Opt-out: `raw-git-block-disabled` |
| `sim-boot-guard.sh` | PreToolUse | Bash | Deny a direct `simctl boot` and name `sim-slim`, which boots an iOS simulator without the daemons our apps don't use (4.2 → 1.3 GB). `_sim_boot.py` ignores quoted text, comments and heredocs; a boot inside a script is not seen, so e2e scripts opt in themselves. No-op when `~/.local/bin/sim-slim` is absent. Opt-out: `SIM_STOCK=1` in the command, or `sim-boot-guard-disabled` |
| `track-edit.sh` | PostToolUse | Edit/Write | Append edited file path to `~/.claude/state/dirty-<session>.log` (subagent and scratchpad edits skipped); review validity is checked from Git content |
| `track-bash-edit.sh` | PreToolUse + PostToolUse | Bash | `pre` stamps the start time; `post` sends repository files the command changed (mtime ≥ stamp, `git ls-files -m -o`) to the dirty log and to `post-typecheck.sh` (once). Skips subagents, scratchpad and file-moving git commands (pull/checkout/rebase…). Exists because heredoc/sed edits bypassed every Edit/Write sensor. |
| `comment-guard.sh` | PostToolUse | Edit/Write (Bash via `track-bash-edit.sh`) | Comment sensor for the CLAUDE.md comment policy. `scripts/comment_guard.py` (tree-sitter through `uv run --script`, pinned `tree-sitter-language-pack`) extracts the comments a file gained since HEAD (untracked files count whole) in Rust, TS/JS, Go, Bash and Python and reports those with high-precision hits: review/plan references (`codex round 2`, `[P2]`, `(C2b)`, `docs/plans/`), history (`previously`, `HISTORY`), escape hatches (`for now`, placeholder, untracked TODO, a comment on `todo!()`), commented-out code (the body parses as code; Bash, where prose parses too, by code-only shapes), step narration, banners, emphasis, restating the next line. Each finding goes back once per session (`state/comment-guard/<session>.json`, 7-day GC); directives (`eslint-disable`, `nolint`, `SAFETY:`, `shellcheck`, PEP 723 headers) and doc comments are never flagged for length. Never blocks and never touches the index. Measured 2026-11-22: precision 0.86 / recall 0.67 on 98 held-out comments, 0.95 precision on agent-written code; 50–80 ms with a warm uv cache. Track-bash-edit runs it in parallel with the type check. Logs `checked` / `skip` (no_uv, disabled) / `error` (timeout, exit) plus a daily `heartbeat`. Opt-out: `comment-guard-disabled` |
| `post-typecheck.sh` | PostToolUse | Edit/Write | **The computational sensor.** Runs the project's `tsc --noEmit` / `rust_lints.py check --worktree` (clippy with the personal lint set; falls back to `cargo check` when clippy or the script is unavailable) / `go vet ./...` once per edit and feeds errors back as `additionalContext`. Rust lint hits on the edited file's changed lines are logged as `lint`, not `fail`, so `fail` keeps counting compile errors; a file no default target compiles is `skip reason=not_compiled`. Requires a *local* `tsc` (walks up for workspace hoisting) — bare `npx tsc` resolves to an unrelated binary and silently reports clean. Yarn PnP projects (`.pnp.cjs`) run `yarn tsc --incremental` with build info cached in `~/.cache/post-typecheck` once `yarn bin tsc` resolves. Unchecked file types record one `heartbeat` event a day. Logs every outcome (pass/fail/skip/timeout/checker_error) to the event ledger. **Was silently dead 2026-04-21 → 2026-08-31**: `set -e` + an unguarded pipefail pipeline killed it on the error path only. Runs without `set -e` now — do not re-add it. Opt-out: `post-typecheck-disabled` |
| `session-start.sh` | SessionStart | — | GC stale state files; rotate `hooks-debug.log` + the two JSONL ledgers; after compaction, re-inject the `pre-compact.sh` snapshot: what the owner typed word for word (the first message and the newest that fit, from `leverctl transcript prompts --digest`; one line says so when `leverctl` cannot list it), git state, the work-unit gate. Over 10,000 characters Claude Code would show only a preview, so it is capped. |
| `vault-context.sh` | SessionStart | — | On `startup`/`clear` in a repository, list the owner's Lever notes about it (`leverctl repo-notes --at-start`, Lever newer than 1.0.75: up to 6, or what Lever's settings say) and say to open the ones that bear on the task. Only where Lever does not do it itself: it tells agents in its own terminal panes (`AIDE_AGENT_CONTEXT=on`), not in a plain terminal, over ssh or in a pane without its agent context. Lists nothing while no Lever has the notes open or the owner turned the list off there; a note gets on it with `repo: <name>` in its properties. Skips resumed sessions, `claude -p`, and machines where `leverctl` is missing or older (`skip reason=no_leverctl` / `leverctl_too_old`). Exists because agents knew the vault was there but searched it in 1 of 46 sessions (2026-12, both machines). Opt-out: `vault-context-disabled` |
| `contract-inject.sh` | UserPromptSubmit | — | On `/goal`·`/loop` activation, inject the per-work-unit autonomous-loop contract as additionalContext so the user need not retype it (non-blocking). Opt-out: `contract-inject-disabled` |
| `skill-route.sh` | UserPromptSubmit | — | **Not registered here**: no personal machine has routes. Register it where `~/.claude/skill-routes` exists (the work Mac). A prompt of up to 40 characters that matches a route in the private `~/.claude/skill-routes` (`<regex>\t<skill>`, see `skill-routes.example`) gets an additionalContext naming the installed skill to invoke. Natural-language "PR 올려줘" reached ship-pr 17 of 40 times on the work Mac; the improvised rest skipped its evidence step. Slash commands, long prompts and skills not installed for the receiving runtime (Claude: `~/.claude/skills`, project `.claude/skills`; Codex via the bridge: `~/.agents/skills`, `~/.codex/skills`) pass untouched; plugin skills are not routed. Opt-out: `skill-route-disabled` |
| `verification-gate.sh` | Stop | — | Block stop once/session when code changed but no test/e2e/run/deploy command was actually executed this session (scans executed Bash commands, not output text; excludes build/typecheck). Single-shot, so a genuinely-N/A change is handled by stating the reason once. Opt-out: `verify-gate-disabled` |
| `session-size.sh` | Stop | — | After this session committed through `~/save.sh` (its save ledger, `~/.claude/state/save-ledger.jsonl`, records `CLAUDE_CODE_SESSION_ID`, repo and sha on every successful commit+push), in a session whose latest turn re-read more than `SESSION_SIZE_NUDGE_TOKENS` (300k), show the user one `systemMessage` suggesting a fresh session for the next unit. Never blocks. Opt-out: `session-size-disabled` |
| `harness-report.sh --tripwire` | SessionStart | — | Trip wires over the two ledgers: codex spend >2x the 6-day mean, a sensor whose usual result in 24h is an error or timeout (25% of checks), a tool a hook needs that is not installed (`sv`, `uv`), an enabled Lever automation whose last 3 runs all failed (`leverctl automations list`), a component that used to emit events going silent for 7d (post-typecheck only when the machine edited files that week), and install drift (hook files missing vs the dotfiles source, settings.json referencing missing hooks or diverged from dotfiles, a hook registered under an event its `# @hook-event:` header does not declare (`scripts/hook-contract.py`), settings.json changed in the dotfiles working tree but not committed (compared as JSON, so Claude Code's key reorders stay quiet), macOS LaunchAgents pointing at deleted `~/.claude` files). The same conditions are shown once a day, not in every session. Silent unless something trips; every trip is logged with its reasons. Opt-out: `tripwire-disabled` |

## Comment review — scripts/comment_review.py

`/cross-review` runs `uv run -q --script ~/.claude/scripts/comment_review.py --cached` before the
first code review, because the codex contract suppresses comment findings. It takes the comments
the staged diff adds (`comment_guard.py diff --cached`) and reports a comment when a comment-guard
rule hits or when Haiku and Sonnet both judge it trim/delete against `scripts/comment-review-rubric.md`
(batches of 10, both models in parallel, `claude -p` with no tools, settings or MCP). Exit 0 clean,
1 findings, 2 a model call failed (never read as clean). Advisory: it does not gate approval.
Usage per call: `state/comment-review-usage.jsonl`. Measured 2026-11-22 on 98 held-out comments:
precision 0.81 / recall 0.96 for the two-model agreement, about $0.003 per comment, 10–15 s for a
work unit; on the last five dotfiles commits it flagged 11 of 54 added comments for $0.21.
`COMMENT_REVIEW_CLAUDE` points it at another CLI (the tests use a fake).

## Changed-line mutation — scripts/mutate_changed.py

AI-written tests mostly fail by not failing: they pass with or without the change. `/cross-review`
runs `mutate_changed.py --cmd "<narrow test command>"` before the first code review. It flips one
operator per mutant on the production lines the staged diff adds (`CODE_EXTENSIONS`: rs/go/swift/ts/js/py/sh/kt/java/c/cpp/cs;
test paths, comments, string literals and Rust `#[cfg(test)]` tails skipped), writes it in place so
incremental build caches stay warm, runs the command, and restores the file. Lists survivors; no
score, because a score turns into tests that pin implementation. In place rather than a temp copy:
a fresh copy of a large Rust/Swift workspace rebuilds from scratch per mutant. Safety: only files
whose working copy equals the index, a backup in `state/mutate-backup/<repo-hash>/` before every write
(`--restore`, and a new run refuses while one is left), SIGINT/SIGTERM restore, and a final check that
the index tree did not change. Compile errors count as unviable, port/fd exhaustion is retried then
counted as env error, so neither inflates "killed". Advisory: it does not gate approval. Measured
2026-12-05 on its own first version: 21 mutants, 6 survivors (2 equivalent, 4 real gaps fixed);
timeouts dominate cost (60 s floor each).

The reviewer side is `### Test quality` in `.codex/AGENTS.md`: `[HOLLOW-TEST]` INFORMATIONAL, CRITICAL
only when the test is presented as this change's guard and a mutation it misses can be named. The
writer side is the "Tests" block in `CLAUDE.md` and `.codex/AGENTS.md`.

## Unused code — scripts/unused_changed.py

`/cross-review` runs `unused_changed.py` before the first code review. It reports, over the staged
index only: definitions on staged production lines whose name no other tracked code line mentions or
only tests mention (the "seams only the test calls" the Tests rule bans), existing definitions whose
last production mention the change deleted, and newly added unused-code suppressions. Text matching
with `git grep --cached` rather than per-language tools (Go `deadcode`, knip, Periphery, detekt):
the owner works in Go, TS (monorepos and single repos), Kotlin and some Rust on macOS and Linux, and
those tools each need a build, an index or per-repo config. Same-named symbols hide findings rather
than invent them; framework entry points are skipped by annotation (anything outside
`PLAIN_ANNOTATIONS`), `override`, well-known interface method names (`ENTRY_NAMES`), and Swift members.
One PCRE alternation (ERE when git lacks PCRE): `-w -F -f names` took 50 s on aide against 0.8 s. Names on deleted lines first go through a definition-only grep, so locals and fields never reach the mention search. The ERE path is checked by hand (forcing it needs a seam the tests would own).
Measured 2026-12-06 by restaging 31 past commits of aide, sssup and blog: 1–5 s each, 6 findings,
all still dead at HEAD (`session_vault`, `layoutMargin` test-only, three Rust design tokens), and
the false positives found on the way (UIKit delegate methods, a `*deref` line read as a comment)
fixed. Advisory: it does not gate approval.

## Rust lints — scripts/rust_lints.py

One lint list (`scripts/rust-lints/lints.toml`, plus `clippy.toml` knobs) applied to every Rust repo
without touching it: `-W clippy::<lint>` on the command line, which beats a repo's Cargo `[lints]` but
not a source `#[allow]`/`#[expect]`. Only hits on changed lines count — full-repo runs found 57–230
sites per repo, mostly in code that predates the rules. Compile errors count wherever they are,
because a crate that does not compile yields no lints. Edit time (`post-typecheck.sh`) is feedback;
`/cross-review` runs `check --cached`, which copies the index (`git checkout-index`), runs one
`cargo clippy --all-targets` per package with a staged `.rs` change against that package's real target
dir, and records the result per HEAD/index pair for `pre-commit-gate.sh`. A changed file that no target
compiled (cfg-gated, feature-gated) is exit 2, never clean; so is a package whose `-sys` crates cannot
build here (aide/copad GTK on macOS). A check that fails for any other reason (timeout, cargo error,
no clippy) is 1, so it blocks. The gate accepts 0 and 2. Lints run under `--cap-lints warn`: a repo's
`-D warnings` would otherwise turn every existing hit into an error in every file. The index copy
holds tracked files only, so a crate that needs gitignored inputs (generated code, `.sqlx`) fails there. A repo `clippy.toml` replaces ours in
clippy, so the script appends our missing keys to a merged copy under `~/.cache/rust-lints`. Clippy
skips macro-expanded code. `rust_lints.py template` prints `[workspace.lints]`, `overflow-checks` and
`clippy.toml` for repos that want CI enforcement. Rules and incidents: `profile/110-rust-patterns.md`.
Measured 2026-12-08: warm edit-time run 0.6–1.1 s on tmx and blog; the first run in a repo re-lints
once (16 s on blog) because `CLIPPY_CONF_DIR` is fingerprinted.

## Test evidence — verify.py and test-pipefail.sh

`cargo test | tail -5` exits with `tail`'s status, so a failed run comes back as a success. Two layers:

- `test-pipefail.sh` (PreToolUse Bash) rewrites such a call to start with `set -o pipefail`
  (`updatedInput`). `_test_pipe.py` decides from the program each stage runs. It leaves a command
  alone when a stage may stop reading (`head`, `grep -q`/`-m`), because the writer's SIGPIPE would
  read as a failure, and points to `verify.py` instead. Not seen: a pipe inside `ssh host '…'`, and
  `cargo test > log; tail log`. The shell still returns the status of the last
  command, so in `cargo test | tail; echo done` the failure is lost as it is without the pipe. A deny from any other hook still wins (reproduced on 2.1.358).
- `scripts/verify.py run -- <command>` owns the run: real exit status, short summary, full log, and a
  receipt in `~/.claude/state/verify/<repo>/` holding the working tree's id before the run (none if
  the tree changed meanwhile). `verify.py status` lists the receipts whose tree has the staged
  content in every staged path; the newest run of each command counts. The key is the git common
  directory, so a check run in one worktree covers the same content staged in another.

`codex-review.sh` puts that list in every staged review prompt, so the reviewer reads recorded
results and not the author's claims. It never blocks: many repositories have checks that fail for
unrelated reasons, and a gate there would teach agents to skip the tool. A receipt is a file the
agent could forge; it guards against misreading, not against lying.

## Harness line — scripts/harness-line.py

`statusline.sh` prints one more line in the session's own pane: `codex r2 · REVISE · 4m   ✓ 3 checks · 2m ago`.
The review is the session's newest codex review of the last 6 hours, not a plan (`(+2 running)` counts its others); the
checks are what `verify.py status` says covers the staged content, blank until it has answered.
`harness-line.py open review|checks` opens the text. The line carries no path, command or review text,
since a pane can be on a phone. Reads `~/.claude/state`, keeps answers in `~/.cache/harness-line`. Reviews
run with `--reviewer claude` write no live file and do not show.

## Card states — harness-line.py card

`codex-review.sh` and `verify.py` also put the session's newest review (`codex r2 · REVISE`) and the
checks covering the staged content (`✓ 3 checks`) on the Lever board card its pane works on, with
`leverctl board status` (Lever 1.0.73 or newer), for 6 hours. Lever tells only a process inside the pane
which card that is, so the card is looked up in the foreground and the rest runs detached. Nothing
happens outside a Lever pane, without a linked card, or without `leverctl`. Opt-out: `lever-card-disabled`.

They also record results on the card for good, with `leverctl board evidence` (Lever newer than 1.0.75; an
older one records nothing): each `verify.py run` and each verdict of a staged review (`cross-review`), with the
tree it ran on. This part runs in the foreground, 3 s at most, because `leverctl` finds the notes through the
pane. A name keeps one result, and the same result on the same tree is not written again. A check is called by
its program and subcommand only (`cargo test …`, `design-check.sh`), never by its arguments, which can hold a
secret; `…` says some were left out. Commands that share a name pass together or not at all on one tree.
A run that could not start, was interrupted, or whose code changed meanwhile is not recorded, nor is anything
on a finished card.

## Lever status item — scripts/lever-status.py

A Lever device plugin cannot read local files or run commands, so the harness pushes instead:
`codex-review.sh` (start and end of a run) and `verify.py` call `lever-status.py push`, which sums up
the last 6 hours from `codex-live/` and `verify/` into one item, `ext.harness`, at the bottom of
Lever's rail: `⟳` reviews running, `↩` sessions whose newest review sent the work back, `✗` checks failing, names in the tooltip.
It clears itself when nothing waits. One item for the machine, because parallel agents would
overwrite each other's. Agents waiting for an answer are not in it: Lever's Attention shows those.
No-op without `leverctl`. Opt-out: `lever-status-disabled`.

## Codex Lens — mods/codex-lens

A Claude Code mod (hooks module, not a shell hook) that shows the codex run working for the
session or its repository as one dim line above the prompt — `⟳ codex review r2 · 1:12 · ▶ rg -n …`.
Only the session that started the run (`session` in the status, from `CLAUDE_CODE_SESSION_ID`,
against `$.session.id()`) gets the pane and the verdict toast (`codex plan: REVISE (3:41)`); the
others see the line marked `another session`, since the review holds the index they share. A run
with no session id (a plain terminal) gets the line only. It polls
`~/.claude/state/codex-live/` once a second through `$.fs` (no process of its own); a run counts
when its `cwd` and the session's are the same folder or one holds the other, or when it ran in
any worktree of the session's repository, or when the session started it (`repo` in the status is the git common directory,
which every worktree shares; the mod finds the session's by reading `.git` / `commondir` from
disk). A run from another folder is named in the band and toast (`⟳ codex review r2 · feat ·
1:12`, `codex review r2 (feat): APPROVED`). A "running"
status whose event stream has been quiet for 15 minutes is ignored (a wrapper that died). A run
the session started is toasted when the session saw it running and then sees it done — no timestamp comparison, so
nothing that ended before the session is toasted and no boundary drops one that ends after; the
watched list is in `$.state`, so a run that ends during a mod reload is still toasted.

The **Codex pane** follows the newest live run, the session's own first, step by step: what codex wrote (`›`, its
preambles and answer), reasoning summaries (`∴`, when codex emits them — 0.163.0 emits none,
even with `model_reasoning_summary="detailed"`), each command with `✓`/`✗`, exit code, time and
a failed command's last two output lines, and the running command `▶` with its elapsed time.
It is cut to the newest steps that fit (8 rows when seated inline above the prompt). It reads
only the documented `codex exec --json` events, from the last byte offset each poll (whole
lines only, so a half-written line waits), and ignores event and item types it does not know.
It opens when the session's own run starts, unasked, so the engine seats it from 144 columns (docked beside the
transcript in fullscreen, else inline); it closes when the run ends unless `/codex-lens` pinned
it open, and a pane the person closed stays closed for that run. Command times are measured
from when the poll saw each event, so steps read back after a load carry none.
Loaded in every session by `env.CLAUDE_CODE_PLUGIN_DIRS` in settings.json
(`~/dotfiles/claude/.claude/mods/codex-lens`; `claude plugin list` shows `codex-lens@inline`).
Check: `claude plugin validate` and `claude plugin test` in `mods/` (tests stand in for the
engine's band, so they pass on 2.1.311 and 2.1.330). The engine writes `.claude-plugin/types/`
at each load; it is git-ignored.

## Transcripts — leverctl transcript

`leverctl transcript list`, `find <text>` and `prompts <id>` read Claude Code's and Codex's own session files:
only what a person typed, with the command that resumes each session (`leverctl transcript help`). It comes with
a Lever newer than 1.0.75; `unknown command "transcript"` means Lever needs an update. Agents had re-written a
parser for this 195 times in a month.

## Notes from every machine — share-transcripts.sh

The nightly note catch-up reads only its own machine's transcripts, so work done elsewhere never
reached the notes. `scripts/share-transcripts.sh HOST` copies the last 2 days' typed sessions there with
`leverctl transcript share`; `--install HOST` runs it at 23:50 and 01:50 (systemd user timer, before the 23:59 and
02:00 catch-ups), `--remove` undoes it. The script stays for that timer and for the event ledger, and fails with
one line when `leverctl` is missing or too old. The copies show up in the receiving machine's
`leverctl transcript`, where `claude --resume` cannot open them.

## Disk — reap-disk.sh

Disk that refills by itself is a scheduler's job, not an agent turn's (49 agent `rm -r` denials
in a month, 33 on scratch paths; four hand clean-ups in three weeks on the work Mac).
`scripts/reap-disk.sh` is a dry run by default. `--apply` moves these to the trash
(`/usr/bin/trash` or `~/.Trash` on macOS, `gio trash` or the freedesktop Trash on Linux):

- `chrome-clone` (macOS): `code_sign_clone` copies older than 1 h with no file open per `lsof`.
  Chrome runs from `/Applications`, so its command line never names the clone in use; no lsof →
  the target is skipped.
- `claude-scratch` that holds a `.git`: a checkout there may have work nobody pushed.
- `~/.config/reap-disk/targets` (private, not in git): `<path glob> <days> [remove]` lines for
  machine-specific agent temp dirs. With `remove` they are deleted instead.

and removes these for real, because the trash keeps the space until someone empties it (the daily
job had filed scratch there as "reclaimed"; the log now gives the disk's free space before and after):

- `claude-scratch`: `/tmp/claude-<uid>/<project>/<session>` with nothing modified for 3 days.
- `worktree`: linked worktrees under `~/.config/reap-disk/worktree-roots` (default
  `~/dev ~/workspace`) with no file changed for 7 days. This is the safety net; at the end of the
  work the agent runs `worktrees.py done`. `~/save.sh` prompts for that after a push: it names, once
  per HEAD, worktrees whose own commits or at least half of whose uncommitted files are on
  `origin/HEAD`. It never removes one, because git cannot tell a finished unit from one with more to
  come. Dirty ones count because a lead that applies a unit's patch to master leaves the unit's
  worktree dirty for good ("clean and merged" found 1 of 12 on 2026-12-25).
  Uncommitted work goes to `refs/worktree-attic/*` first (never pushed by a normal `git push`);
  `worktrees.py attic` lists it. Kept: locked, open in a process, mid-merge, or holding an ignored
  file that is neither regenerable nor identical to the main checkout's (`.env`).
- `rust-incremental`: `target/*/incremental/<crate>-<hash>` unused for 2 days, under cargo's own
  lock. The version is part of the hash, so each release strands a full set: aide's `target` held 61
  caches of `aide_core`, 19 GB.
- `rust-superseded`: `deps/` files and fingerprints of the repo's own crates whose build is 2 days
  older than that crate's newest one, under the same lock and only while no program from there runs.
  Third-party crates stay. On 2026-12-30 these were 54.5 of the 71 GB in aide's `target/debug/deps`,
  and every worktree cloned from it pinned the same blocks, so all copies have to go.

Reclaimable Docker build cache is only listed.

`worktrees.py new <branch>` makes a worktree whose `target/` and npm `node_modules/` are
copy-on-write clones of the main checkout's (APFS; btrfs/XFS reflinks). Do not share a
`CARGO_TARGET_DIR` or `build.build-dir` between worktrees instead: cargo names a workspace crate by
its path relative to the workspace, so the second worktree finds the first one's build `Fresh` and
runs the wrong code (reproduced with cargo 1.96). pnpm needs nothing: it already clones from its
store (aide-site: 441 MB apparent, 5 MB real). `du` counts clones in full.

Each run writes `~/.claude/state/reap-disk.json` and a `reap-disk` ledger event.
`bash ~/.claude/scripts/reap-disk-install.sh` schedules `--apply --quiet` daily at 12:30
(launchd LaunchAgent / systemd `--user` timer with `Persistent=true`); `--remove` undoes it,
`--print` shows the unit.

## Incidents behind the code

The hooks and scripts keep only present-tense whys in their comments (2026-11-23 cleanup, per the
CLAUDE.md comment policy). The incidents that produced those rules live here.

- **`protect-read.sh`**: judged a command as loose words until 2026-12-31, so Markdown bold, `**kwargs`, a
  `/**` comment, a Python variable named `tree` or a `cd` it did not follow all read as access. Replaying 45
  days of real commands (16,435 distinct) on the desktop: 377 denials before, 112 after, one new and right,
  and no more 8 s hang. The lifted ones started in folders without an entry or were text.
- **`_lib.sh`**: `portable_timeout` kills after a grace period because a codex turn blocked in a tool
  call ignored SIGTERM (a 180 s `/ask-codex` ran past 10 min). Its perl fallback exists because macOS
  without Homebrew on PATH (ssh, launchd) skipped the type checker as `no_timeout_binary`.
  `hook_log`/`hook_event` replaced 9 hand-rolled `log()` functions that stamped `%H:%M:%S` without a
  date and lost history at the 5 MB rotation.
  `STOP_REPLY_NOTE` exists because English Stop
  reasons got English replies ("한글로 말해줘" typed 48 times on two machines).
- **`post-typecheck.sh`**: once emitted a bare `{"hookSpecificOutput":{"message":…}}` without
  `hookEventName`. Before Yarn PnP support 1,799 of 2,664 TS edits on the work machine skipped as
  `no_local_tsc`. The Rust `^error` pattern matched only cargo's summary line ("1 Rust error"); Go
  `vet: `-prefixed errors never matched and were logged as `checker_error`; `OUTPUT=$(run_checker …)`
  lost `RUN_STATUS` in the subshell, so timeouts read as clean. The daily heartbeat followed 309 false
  "gone silent" trips on Linux in November, which is also why harness-report gates that check on a
  recent `dirty-*.log`.
- **`verification-gate.sh`**: auto-skipped once on the intent file's `verification.e2e`; removed because
  parsing YAML in bash kept loosening the gate.
- **`careful-with-judge.sh`**: a nested `claude -p --model haiku` judge always got "Not logged in", so
  its `|| echo deny` fallback denied everything (193 deny / 0 allow); deterministic rules replaced it.
  Whitespace-splitting rm commands treated heredoc bodies, remote commands and `find -exec` as
  operands (67 denies and 1,242 asks out of 1,487 rm calls).
- **`commit-policy-gate.sh`** fails closed because per-file hook symlinks without
  `_gh_merge_policy.py` let `gh pr merge --squash` through on one machine. **`block-raw-git.sh`**:
  before `_commit_targets.py`, at least 5 of 11 blocks in a month were reads like `grep "git commit"`.
- **Cost-driven early exits**: `auto-handoff` rewrote the handoff on every Stop (about 2,500 times a
  month, p50 541 ms) before the unchanged-body skip; `freeze` ran 2,730 times a month with 0 blocks at
  p50 117 ms before its early exit; session-start's handoff injection cost about 672 × 1.4 KB over 30
  days.
- **`session-size.sh`** (work Mac, 10-20 → 11-19): average re-read 274k tokens, 30% of turns over
  300k, the ten largest sessions 57% of all tokens, cache hits already 98%.
- **`skill-route.sh`**: ship-pr ran 3 times by slash and 55 by natural language, a raw `gh pr create`
  17 times; /ticket 21 of 29 from natural language, /cleanup 1 of 8; 28 follow-up screenshot prompts.
- **`track-bash-edit.sh`**: 6,188 Bash edits in four months (27% of Bash input) on the work machine;
  on the mac-mini Bash writes outnumbered Edit/Write calls. It sat under UserPromptSubmit on the work
  Mac from 2026-11-14, which led to the hook-event contract check. **`track-edit.sh`**: subagent
  edits made the since-removed Stop review reminder block the lead 163 times in one session.
- **`surface-open-loops.sh`**: 11 loops were 38–56 days overdue on 2026-07-16.
- **`codex-ask.sh`**: an inherited stdin pipe that never sent EOF hung a bare `cat` (two consults sat
  5–10 min), hence `CODEX_ASK_STDIN_WAIT`. **`codex-exec.sh`**: runs used to stream into a temp file
  deleted on exit, so nobody could watch them (1,054 runs, 29.8 h of waiting on the work Mac); 740
  runs logged as "default" effort were really high before `effective_*`.
- **`harness-report.sh` install drift**: per-file `~/.claude/hooks` symlinks without the `_*.py`
  helpers made the merge policy allow everything; a retired launchd job failed every few minutes
  for months. Neither produced a ledger event.
- **`jump-attention.sh`**: `tac … 2>/dev/null` on macOS hid the missing binary, so the hotkey did
  nothing. **`notify-attention.sh`**: `hyprctl … && return` swallowed failures (hyprctl exits 0 on
  rejected requests), leaving the wmctrl fallback dead; Hyprland 0.57 drops hyprlang, hence the Lua
  dispatcher attempt.
- **`reap-disk.sh`**: a Chrome code_sign_clone is 2.2 GB per killed launch (17 clones, 37 GB on the
  work Mac, once 179); 2 of 6 clones were open on the mac-mini, hence lsof; hand clean-ups went
  62 → 115 GB and 91 → 243 GB free.
- **`wait-for.sh`**: hand-written sleep loops added up to 958 sleeps and 8.4 h in a month on the work
  Mac; one session spent 124 tool calls polling.

## Observability — the two ledgers

Everything the harness does is recorded in three places. This layer exists
because `post-typecheck.sh` was dead for four months and nothing noticed: the
harness could enforce a gate but could not answer "is a component that used to
work still working?".

| Sink | Written by | Shape |
|---|---|---|
| `~/.claude/hooks-debug.log` | `hook_log <component> <msg>` in `_lib.sh` | `[YYYY-MM-DD HH:MM:SS] component: message` |
| `~/.claude/state/hook-events.jsonl` | `hook_event <component> <event> [k=v…]` | one JSON object per line: `ts` (UTC), `component`, `event`, plus arbitrary fields |
| `~/.claude/state/codex-usage.jsonl` | `record_usage` in `codex-exec.sh` | per-run token spend: `day`, `thread_key`, `model`, `status`, `input_tokens`, `output_tokens`, `total_tokens` |

Rules:
- **Never hand-roll another `log()`.** Nine hooks each defined their own with a
  `%H:%M:%S` stamp and no date, so no query could span days and rotation threw
  the history away. Source `_lib.sh` and call `hook_log`.
- **A new hook logs on every exit path**, especially the skip paths. A hook that
  only logs when it acts is indistinguishable from a hook that is not running.
- **`hook_log` / `hook_event` never fail the caller** — they always return 0, so
  a `set -e` hook cannot die from its own instrumentation.

Read them with `bash ~/.claude/scripts/harness-report.sh` (scorecard: sensor
pass/fail/skip counts, codex spend per day, gate-block frequency). The same
script runs as `--tripwire` on SessionStart and stays silent unless something
tripped.

## Installed skills (slash commands)

User-invocable skills live at `~/dotfiles/claude/.claude/skills/<name>/SKILL.md`:

- `/ask-codex` — one-shot design consultation with Codex
- `/codex-plan` — multi-round plan pressure-testing with Codex (pre-implementation)
- `/codex-delegate` — delegate a sub-task to Codex (write-capable, background by default)
- `/cross-review` — full cross-review loop with VERDICT gate (runs while findings stay valid; safety limit 10)
- `/debug` — 5-phase structured debugging (3-strike + scope lock)

- `/audit` — 프로젝트 갭 감사: 코드/문서/로드맵 병렬 탐색(Explore fan-out) → 미완성 구현·문서-실제 불일치·품질 갭을 P0/P1/P2 우선순위 리스트로 보고 (read-only; 수정은 후속 작업으로)

(Other installed skills not in the codex set: `/debug`, `/catchup`, `/tabd`, `/frontend-design`, `/find-skills`, `/slides`. See `~/dotfiles/claude/.claude/skills/`.)

> Removed 2026-06-01: `/ship`, `/review`, `/verify`, `/handoff` — each was fully subsumed by automation. `/ship` → `~/save.sh` + `pre-commit-gate` (review) + autonomous-loop contract. `/review` (self-review) → `/cross-review` + the suppression rules folded into the Codex principles below. `/verify` → the e2e step of the loop gate (tabd browser). `/handoff` → an `auto-handoff.sh` Stop hook, itself removed 2026-12-31.
>
> Removed 2026-12-31: `/mentor`, `/extract`, `/dotfiles-drift`, `/probe-hooks` and the agents `@codex-reviewer`, `@doc-updater`, `@security-reviewer`. No use in 30 days on the personal Mac and the desktop.
>
> Removed 2026-12-05: `/iterate`. 0 invocations in 60 days on the personal Mac (Claude and Codex) and outside the top 25 on the work Mac; the same gate lives in `CLAUDE.md` "Autonomous loops" and `contract-inject.sh` injects it on every `/goal`·`/loop`.

## Autonomous loop contract (`/goal`, `/loop`)

`/goal <text>` and `/loop` drive the session autonomously — a native session-scoped Stop hook re-feeds the goal until it is done. When you are driving any such loop, treat the per-work-unit gate below as **standing policy**. The user should NOT have to restate it in the goal text every time (they have been retyping it into nearly every `/goal` — that is the failure this contract fixes):

> **plan (if non-trivial) → codex review of plan → implement → unit test → e2e test (if applicable) → codex cross-review → `~/save.sh`**

1. One work-unit = one coherent change. Run the full gate **per unit**, not once at the very end.
2. Skip a step only with a stated reason ("e2e skipped — library-internal change, unit tests suffice"). Never skip silently.
3. The final commit always goes through `~/save.sh` (never raw `git commit`/`git push`). Stage deliberately first — `git add <paths>` for exactly the files this work-unit touched; save.sh commits the index only, so unrelated working-tree files no longer get swept in.
4. Only pause for the user at planning checkpoints; otherwise run to completion.
5. Long codex review/plan steps in the loop follow the waiting rule above — foreground with `timeout: 600000`, never Monitor polling.

## The rule (strong, manual fallback)

Use `/cross-review` before declaring an implementation work unit complete; reuse its approval while the reviewed content is unchanged.

"Non-trivial" means:
- Any change touching 2+ files with logic (not just formatting/rename)
- Anything security-sensitive (auth, input validation, crypto, secrets)
- Refactors that move or rename public APIs
- New features, new modules, new endpoints

Skip the gate only for documentation-only changes. Small implementation, configuration,
dependency and agent-instruction changes are reviewed regardless of size (the commit gate
enforces this; see "Auto-review" above).

## The rule (soft)

**When you find yourself uncertain during work, call `/ask-codex` rather than guessing.** A 30-second consultation is cheaper than a 10-minute wrong turn. Good triggers:
- "I'm not sure whether X or Y is more idiomatic here"
- "This trade-off could go either way"
- "I'm about to introduce a pattern I haven't used in this codebase before"

Do not call it for trivia you are 80%+ confident about — noise is worse than signal loss.

## Principles for dealing with codex output

1. **Codex is not ground truth**. It is another LLM with its own failure modes. Treat its output as a second opinion, never as a verdict you must obey.
2. **Valid feedback only — Fix-First pattern**. Mechanical fixes get applied immediately; judgment calls go to the user as questions. Suppress this class of finding (do not report): style/formatting (prettier/eslint handles it), things CI already catches (lint, typecheck), subjective naming preference, "future improvement" suggestions, TODO/FIXME comments, missing test coverage (separate task), import ordering.
3. **When you and codex disagree, surface both opinions to the user**. Do not silently pick one side. The disagreement itself is valuable signal.
4. **Read-only by default; write-capable only via `/codex-delegate`**. `/ask-codex`, `/codex-plan`, and `/cross-review` all run codex in `read-only` sandbox so it can investigate but not edit. `/codex-delegate` is the one path that grants `workspace-write`, and the user must opt in to it explicitly. Code that codex writes via delegate should be reviewed by Claude (and ideally by `/cross-review`) before commit — same as any third-party patch.
5. **Stop on repetition, not on a count**. `/cross-review` continues while findings are valid and in scope (round 10 is only a runaway guard); it stops on a repeated finding or when only invalid/out-of-scope findings remain. `/codex-plan` is different: stop at ~3 rounds — beyond that the plan itself probably needs a rewrite, not more critique. If the same CRITICAL finding appears twice in a row, stop and ask the user — either codex is wrong or Claude cannot fix it cleanly.
6. **Language split — codex always English, user reply always matches user's language**. Prompts and briefs sent to codex (via any wrapper or direct `codex exec`) are always in English; codex's `~/.codex/AGENTS.md` is English and the wrapper templates are English, so this stays consistent and is more token-efficient for technical content. Replies back to the user always match the user's most recent message language, even right after a long English exchange with codex. When quoting codex output to the user, keep technical identifiers (paths, function names, error strings) verbatim but translate the surrounding narrative — do not pass codex's English prose through unchanged when the user is speaking another language.

## Integration with existing workflows

- **Per-unit gate** — the autonomous-loop contract above (implement → covering tests → e2e → `/cross-review` → `~/save.sh`) is where commit-time cross-review lives; commit always goes through `~/save.sh`, never raw git.
- **`/codex-plan` before non-trivial implementation** — pair it with the existing `ExitPlanMode` checkpoint. After Claude writes a plan and before going wide on edits, run `/codex-plan --plan-file <path>` to pressure-test it. Cheaper than discovering plan flaws via `/cross-review` after the code is written.
- **`/codex-delegate` for clean-cut sub-tasks** — when a piece of work is well-scoped (clear input, clear acceptance) and would burn Claude's context, delegate it. Always verify the diff afterwards; never trust codex's "I ran the tests" claim without checking.
- **`@code-reviewer`** — Claude-based worktree reviewer (existing). Use together with `/cross-review` for two independent perspectives on the same diff when the stakes are high (CodeX-Verify research shows 2-3 independent agents with different concerns beat single-agent review by ~40 percentage points).
- **`/debug`** — 5-phase structured debugging. Invoke when `/ask-codex` alone is not enough and you want a scoped debugging session (3-strike rule + scope lock prevents flailing).
- **Frontend visual check** — fold into the gate's e2e step: drive the dev server with tabd, screenshot the changed UI, and inspect layout/console errors before declaring done.
