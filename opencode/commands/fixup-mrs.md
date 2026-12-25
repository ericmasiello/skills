---
description: Address non-controversial feedback on one or more MRs, rebase on the default branch, force push
agent: build
subagent: false
---

Input: `$ARGUMENTS` — one or more GitLab merge request URLs, separated by whitespace, commas, or newlines (e.g. `https://gitlab.example.com/group/project/-/merge_requests/123`).

For each MR: address the unresolved feedback that is clearly worth fixing, rebase the branch onto the latest default branch, and force push. The **Per-MR procedure** below is the unit of work. This section decides who runs it.

## Orchestration

### A. Parse and preflight

1. Split `$ARGUMENTS` into URLs, drop duplicates, and check that each is an MR URL. If there are none, or any isn't an MR URL, stop and ask.
2. For each MR, do the cheap part of the procedure yourself: steps 1 and 2 of the Per-MR procedure (load the MR, find the clone, `git fetch`, look for a worktree). Record per MR: project, source branch, state, and its **mode**:
   - `worktree` — a worktree already has the source branch checked out.
   - `in-place` — no worktree; it would use the clone's main checkout.
   - `skip` — merged or closed, or no local clone found. Report these at the end; don't spawn anything.

### B. One MR: do it yourself

If exactly one MR is runnable, run the Per-MR procedure directly in this chat. No subagents.

### C. Several MRs: orchestrate with subagents

Stay in this chat as the orchestrator and delegate each MR to a `general` subagent (the `subagent` tool). Don't do the fixes yourself.

- **`worktree` MRs run in parallel**, at most 4 subagents at once. Each has its own directory, so they don't interfere.
- **`in-place` MRs run one at a time per clone**, because they share one checkout and a checkout can hold only one branch. Start the next in-place subagent for a clone only after the previous one has finished. In-place chains can run alongside the worktree subagents.
- Never create a worktree for an in-place MR to get more parallelism.

Each subagent prompt must be self-contained (subagents have none of this conversation) and include:
- the MR URL, and the resolved location: the worktree path, or "work in place in `<clone path>`"
- the instruction: "Read `~/.config/opencode/commands/fixup-mrs.md` and follow the **Per-MR procedure** section exactly for this one MR. Do not follow the Orchestration section and do not spawn further subagents."
- the standing rules: don't post to or resolve threads on the MR, never plain `--force`, and no questions are possible, so on any Stop condition end with `STOPPED: <reason>` instead of improvising
- that the final message must follow the report format in step 7

When all subagents have finished, don't re-do their work. Spot check that each reported push really landed (`git ls-remote origin <branch>` matches the reported SHA), then give me one combined report: a table with one row per MR (URL, mode/location, addressed count, skipped count, rebase result, pushed SHA or `STOPPED` reason), followed by each MR's skipped items so I can decide what to do. Note which branch each in-place clone was left on.

If a subagent failed or stopped, report it and move on. Don't retry unless I ask.

## Per-MR procedure

Work through the steps in order and stop at any "Stop" condition rather than improvising.

### 1. Load the MR

Parse the host, project path, and MR IID from the URL. Use `glab` (if it fails with 401 or "no token found", load the `glab-auth-error` skill and follow it).

```bash
glab api "projects/<url-encoded project path>/merge_requests/<iid>"
glab api "projects/<url-encoded project path>/merge_requests/<iid>/discussions" --paginate
```

Record:
- `source_branch`, `target_branch`, `state`, `draft`
- the project's default branch (`glab api projects/<encoded path>` → `default_branch`)
- all discussions, with each note's author, body, resolved state, and position (file/line) for diff notes

Stop if the MR is `merged` or `closed`.

### 2. Find the code locally

If the orchestrator already gave you a location (a worktree path, or a clone to work in place), use it, but still re-verify the checks below (clean tree, branch, not diverged).

1. Find a local clone of the MR's project: the current directory if `git remote -v` has an `origin` matching the project path; otherwise look for one under `~/Sites` (up to two levels deep) whose `origin` matches. If none is found, stop and tell me.
2. From that clone, run `git fetch origin` (fetch the source branch explicitly if needed).
3. Look for an existing worktree on the source branch: `git worktree list --porcelain`. Match on `branch refs/heads/<source_branch>`.
   - **Found** → do all work in that worktree's directory (use `workdir` on every command). If the worktree has uncommitted changes, stop and tell me.
   - **Not found** → work **in place** in the clone from step 1. Do **not** create a new worktree. If it has uncommitted changes, stop and tell me. Otherwise `git checkout <source_branch>` (create a local branch tracking `origin/<source_branch>` if needed).
4. Make sure the local branch is not behind or diverged from `origin/<source_branch>`. If it has local commits that aren't on the remote, or diverged, stop and tell me. If it's only behind, fast-forward.

State which location you're working in (worktree path or in place) before making changes.

#### Tooling

- `glab` prints config warnings to stderr. When piping its output to a JSON parser, use `2>/dev/null`.
- Agent shells often lack the user's Node/pnpm setup. If `pnpm` or `node` isn't on PATH, use the repo's `.nvmrc` version from `~/.nvm/versions/node/<version>/bin` and `~/Library/pnpm`.
- If a git hook fails only because it triggers `pnpm install` / a dependency check that needs credentials you don't have, re-run with `npm_config_verify_deps_before_run=false pnpm_config_verify_deps_before_run=false`. Never use `--no-verify`, and never bypass a hook that fails for a real reason (format, commit message lint).

### 3. Triage feedback

Consider only **unresolved** discussions where the last note is from someone other than the MR author, plus any top-level MR comments that contain an actionable request. Ignore system notes, bot/CI notes (Danger, preview links, agent "couldn't finish" errors), and resolved threads.

Also look at:
- **Review-bot findings** (e.g. an `ai-code-review` comment). Treat a finding as in scope only by the same rules below. If I (the authenticated `glab` user) have quoted or forwarded a finding in a comment (e.g. "@agent fix the following: ..."), treat it as endorsed and in scope, but still skip any part that fails the "Skip it" test.
- **A failing pipeline** on the head commit: list the failed jobs (`glab api projects/<id>/pipelines/<pipeline id>/jobs`), read their traces, and fix causes that come from this MR's changes (formatting, lint, type errors, test failures). Ignore failures that look like infra flakes and mention them in the report.
- **"Needs rebase" notes** — step 5 covers them.

Classify each thread:

**Address it** — all of these hold:
- The request is specific and unambiguous (typo, naming, missing null check, dead code, missing test case, comment wording, small refactor the reviewer spelled out, lint/format issue, etc.).
- The change is local and low-risk, and nobody in the thread disagrees with it.
- It doesn't alter public API, data models, or overall approach.

**Skip it** — any of these hold:
- It's a question, a design debate, or a "consider / maybe / what do you think" with no clear ask.
- The author and reviewer already disagree, or there are conflicting suggestions.
- It requires a product decision, a large rewrite, or changes outside this MR's scope.
- You can't tell what's being asked.

When in doubt, skip. Never make a speculative change to satisfy a vague comment.

### 4. Make the fixes

- Read the surrounding code before editing; follow the repo's conventions and any AGENTS.md / CLAUDE.md guidance.
- Prefer applying a reviewer's literal suggestion block when one exists and still applies cleanly.
- Make one commit per thread (or per tightly related group), with a message that says what changed and why, in the repo's commit message style (check for a commit-msg lint hook; keep the subject short and conventional).
- After the edits, run the repo's relevant validation (lint, typecheck, and tests for the touched code — check package.json / the repo's docs for the right commands). If validation fails because of your changes, fix it. If you can't, revert that change, treat the thread as skipped, and say so.

Before moving on, run the repo's formatter check against the base branch (e.g. `pretty-quick --check --branch origin/<default_branch>`) and fix anything it flags.

If nothing is worth addressing, skip straight to the rebase.

### 5. Rebase

```bash
git fetch origin
git rebase origin/<default_branch>
```

Use the project's default branch from step 1 (the MR's `target_branch` if it differs, since that's what the MR will merge into).

- Resolve conflicts carefully, preserving the intent of both sides. Continue with `git rebase --continue`.
- If conflicts are non-trivial or you aren't confident about the resolution, `git rebase --abort`, do **not** push, and report what conflicted.
- Re-run the validation from step 4 after the rebase, including any monorepo-level validators the repo has (e.g. `pnpm validate:monorepo`), since the rebase can pull in new files that trip them. Commit any generated or reformatted files they produce as a separate commit.

### 6. Push

```bash
git push --force-with-lease origin <source_branch>
```

Always `--force-with-lease`, never plain `--force`. Never push to the default branch. If the lease check fails, someone pushed in the meantime: stop and report; don't retry with a bare force.

### 7. Report

Don't post comments on the MR or resolve threads unless I ask. Finish with a short summary (when run as a subagent, this is your final message; if you hit a "Stop" condition, start it with `STOPPED:` and the reason, because nobody can answer questions mid-run):

- **Where** you worked (worktree path or in place) and the branch
- **Addressed**: each thread with a link/file:line and what you changed (commit SHA)
- **Skipped**: each thread with a one-line reason, so I can decide what to do
- **Rebase**: onto which commit, whether there were conflicts and how you resolved them
- **Push**: new head SHA, and validation results
