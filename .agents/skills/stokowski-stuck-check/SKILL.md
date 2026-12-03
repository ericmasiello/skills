---
name: stokowski-stuck-check
description: Find testing-uplift work that Stokowski has parked on a human — escalated items, failed or cancelled runs, and work items that stopped moving — across the ERICRULEZ and DEX Jira boards. Re-dispatches failed runs automatically, and triages every open MR into drafts, MRs with feedback, and MRs ready to merge. Use when the user says "run the stokowski stuck check", "what's stuck in Stokowski", "which Stokowski runs need me", "check my testing uplift work", or as the prompt for a recurring/scheduled stuck check.
---

# Stokowski Stuck Check

Stokowski hands control back to a human in three ways, and only one of them is good news. This skill separates them, so a run that is quietly rotting does not hide behind the merge requests that are merely waiting for review.

Scope is the testing-uplift workflows (`coverage-execute`, `coverage-audit`, `install-mutation-testing`) on the `ERICRULEZ` and `DEX` boards. Two writes. A failed run is re-dispatched, the same as the dashboard's re-dispatch. And a rework comment is posted on each MR the user picks in [Offer reworks](#offer-reworks), and only on those. Everything else is read-only: this skill never writes to Jira and never answers a gate.

Requires `acli` authenticated against `vistaprint.atlassian.net` (`acli auth status`), which carries every Jira read, and `twg` signed in, but only so `twg env --exec` can mint the read-scoped OAuth token the script uses for the one thing `acli` cannot return: a ticket's transition list, read from Jira REST. Never run any other `twg` command for this skill: `twg jira …` and the other GraphQL commands are billed as Rovo credits, and this scan, run on a schedule, was once the org's largest consumer. It also requires `stok` authenticated against Stokowski (see [`stokowski-cli`](../stokowski-cli/SKILL.md)), and — unless you pass `--no-mr-check` — `glab` authenticated against `gitlab.com`, because the script opens every claimed merge request to confirm it still is one.

## Run it

```
python3 <this-skill>/scripts/scan.py --redispatch-failed > <tmp>/stuck-check.json
```

Write the JSON to a file in the session's temp directory and read it from there: the output runs to hundreds of kilobytes, which the shell truncates, and [Offer reworks](#offer-reworks) needs the same file.

Resolve `<this-skill>` to the directory holding this `SKILL.md` (e.g. `~/.agents/skills/stokowski-stuck-check`). The script prints one JSON document and takes two to four minutes, so run it with a shell timeout of at least 300 seconds: one label query, one `stok list` per project, one `acli jira workitem view` per ticket (ten at a time), one exact-key JQL probe per 50 tickets to find the archived ones, a REST transitions read for each ticket that probe cannot see, a `stok status` call for each work item that needs explaining, a GitLab check for every ticket whose stage claims a merge request, a Jira comment read for every audit gate, a `stok run` per failed item, and four GitLab reads per open MR.

- `--redispatch-failed` re-dispatches every `failed` row (`stok run <id> -w <workflow>`). Always pass it unless the user asked for a report only.
- `--max-redispatches 2` caps retries per work item, counted from its earlier primary runs of the same workflow. Past the cap the row stays in `needs_human`, so a failure that repeats lands on the user instead of burning a run on every scan.
- `--board ERICRULEZ` limits to one board (repeatable).
- `--idle-days 3` sets when a wait counts as stale.
- `--stall-hours 6` sets when a silent running item counts as stalled.
- `--review-wait-hours 24` sets how long an MR must have sat ready for review before [Waiting on a reviewer](#open-mrs) reports it at all.
- `--no-mr-check` skips the GitLab verification and the MR triage. Only for working offline: without it a `merge-review` row may name a merged or closed MR.

Exit `0` means the scan is sound. Exit `1` means the scan itself failed or was truncated — read `errors`, report it, and do not present partial results as complete. A clean exit with empty buckets is the normal all-clear, not an error.

## Read the buckets

| Bucket | Meaning |
|---|---|
| `code_review` | Waiting at a merge-review gate, **and the MR is verified open**. The run is done and the MR is there to read. Expected, not broken. |
| `needs_human` | Escalated, failed, cancelled, or parked at a non-merge gate (`blocked_gate`). The run stopped because it could not continue. Also holds a merge-review stage whose MR was closed unmerged, or which has no MR at all. |
| `idle` | Nothing is waiting on a human and nothing is moving: `never_picked_up`, `finished_not_closed`, `stalled_running`, `mr_merged_ticket_open`, `gate_without_plan`. |
| `healthy` | Running normally. Never report these, only count them. |
| `redispatched` | Was `failed`; the script started a fresh run this scan. `redispatch` carries the `run_id` and the failure `cause`. |
| `mr_triage` | Every open MR linked to an in-scope ticket, from any bucket, read in full. See [Read the MR triage](#read-the-mr-triage). |

A `failed` row still in `needs_human` carries `redispatch.status`: `skipped` (closed item, or the retry cap was reached; `why` says which) or `error` (`stok run` refused; `why` holds the message).

Archived tickets never reach a bucket: they are set aside before classification, so a ticket archived in Jira cannot reappear as `finished_not_closed` work, and cannot be re-dispatched. `scope.archived_excluded` counts them and `scope.archived_tickets` names them, so the exclusion stays auditable instead of looking like tickets the scan lost. See [Gotchas](#gotchas) for how they are identified.

`age_days` is time since Stokowski last did anything (`waiting_since`), not ticket age — that is what makes a wait visible. `stale` is the same number against `--idle-days`. `kind` is the precise classification; `stage` is where the run stopped.

Each row also carries `mrs` and `mr_check`. `mr_check` is `found`, `none`, `unknown`, `no_repo_mapping`, `not_applicable` (audit stages never open MRs), or `disabled`. **`none` means nothing was ever pushed**: no branch in the ticket's repo carries the key and the run recorded no MR artifact. That single fact is usually the answer to "is it really stuck?" — the work is not sitting in review, it does not exist.

Rows at an audit or plan gate also carry `plan_check` and `plan_comment_at`. `plan_check` is `posted`, `missing`, `unknown`, or `not_applicable`. **`posted` means the plan comment exists on the ticket, newer than the gate that is open** — so there is something to read and approve. `missing` means the gate opened but the plan never arrived, and the row moves to `idle` as `gate_without_plan` rather than sitting in `needs_human` asking for an approval nobody can give.

### Read the MR triage

`mr_triage` sorts every open MR into one `category`; the script decides, in this order:

| `category` | Rule |
|---|---|
| `draft` | GitLab marks it draft. |
| `ready_to_merge` | Not draft, approved, and `merge_status` is `mergeable`: GitLab itself says the merge button works. |
| `has_feedback` | Not draft, not mergeable yet, and `feedback` is non-empty. |
| `awaiting_review` | Not draft, no feedback, no approval yet. Nobody has looked; nothing for the user to do. |

`feedback` is the list of reasons someone has to act: a `failed`/`canceled` pipeline naming the failing checks in a parenthetical (`failed_jobs`, each with a link; "no failing job listed" when nothing names one), a Percy visual review (`visual_review`: someone must approve the snapshots in Percy, at its `url`), `needs rebase` or `merge conflicts`, AI review findings (`must_fix` and `suggestions` titles under `ai_review`), `unresolved_threads`, and `comments_since_handoff` (human comments newer than the last rework request or Stokowski push). It reports every live issue, including ones already asked about, so the row stays honest about what is actually broken. Each thread entry carries `author`, `excerpt`, and a `url` straight to the note. `rework_running: true` means Stokowski is already reworking the MR right now; say so, because the feedback may be addressed in minutes. `rework_pending: true` means you already asked for a rework and nothing has been pushed since; say "rework requested" in the row. `rework_failed` means Stokowski answered the request with "I couldn't finish this step" and pushed nothing; say "rework failed: <reason>" with its link, and the MR can be offered again. `blocking_threads` lists open threads that you or a bot started (old rework requests, AI reviews, bot nudges): nobody else will resolve them, and any open thread keeps the merge button disabled, so name them with a "resolve" action. `answered_threads` are reviewer threads Stokowski has already replied to: they wait on that reviewer, never on a rework, so write "answered, waiting on <author>".

`has_new_feedback` is narrower than `feedback`: true only when something in it was never named in a past `@stokowski-native` comment on this MR — a job name, the rebase marker, and thread URLs are fingerprinted from your own prior comments and checked against what's still live. A push that doesn't fix anything clears `rework_pending` without teaching Stokowski anything new, so `rework_eligible` gates on `has_new_feedback`, not on `feedback` being merely non-empty. `already_requested: true` marks an MR where `feedback` is non-empty but none of it is new — say "already requested, still unresolved" rather than offering a fresh ask; `repeat_failed_jobs`, `repeat_rebase`, and `repeat_unresolved_threads` name exactly which part is the repeat.

`rework_eligible: true` marks the MRs a click can rework: draft or has feedback, the run parked at merge review, nothing new that hasn't already been asked for, and no rework running or pending. `has_new_feedback` implies something in `rework_feedback` (the feedback minus the Percy review, which no code change clears). In the Pipeline column, write a Percy-only failure as "🖼 Percy: 5 visual changes" with its link, not ❌, and put "approve in Percy" in the action cell. Approved, mergeable MRs are never eligible; merging is the user's call.

`approvers` is who GitLab expects to approve, and whether they have: the MR's reviewer list unioned with `approved_by`, each entry `{username, name, approved}`, with `approvals_required` and `approvals_left` alongside. `approved` is the summary flag GitLab sets once the rules are satisfied; `approvers` is the detail behind it, and the two can disagree in the useful direction — an MR can be `approved: false` with two reviewers already holding a ✔ and one more needed.

`ready_for_review_at` is when a reviewer was actually asked to look — the moment the MR came off draft, or its creation time if it was never a draft — and `review_wait_hours` is the hours since. `review_wait_long: true` once that passes `--review-wait-hours` (default 24); it is the only gate on [Waiting on a reviewer](#open-mrs).

Translate `stage` into plain words in the report rather than pasting the raw value:

| `stage` | In plain words |
|---|---|
| `*-merge-review` | MR is open, waiting on review (only when `mr_check` is `found`) |
| `coverage-audit-review`, `plan-review` | a plan is drafted and on the ticket, waiting on your approval (only when `plan_check` is `posted`) |
| `coverage-execute-escalated` | an item escalated mid-loop and the loop stopped |
| `coverage-execute-review` | per-item review; only a problem once it escalates |

## Report

Lead with one line: how many tickets were scanned, how many runs were re-dispatched, how many MRs are ready to merge, and how many items need a decision — and, only when `scope.archived_excluded` is above zero, how many archived tickets were set aside. Then emit only the sections that have rows (waiting on a reviewer additionally needs a row with `review_wait_long: true`), in this order: re-dispatched, ready to merge, MRs with feedback, drafts, waiting on a reviewer, needs a decision or fix, idle. Every section is a table with one ticket per row, using the columns shown below; never fold several tickets into one row or a section into a sentence. The user is scanning for work, so every row answers *which ticket*, *what is true right now*, and *what they can do about it*.

### Re-dispatched

```markdown
## Re-dispatched
| Ticket | Failed at | Cause | Now |
|---|---|---|---|
| [ERICRULEZ-367](url) … | implement | stale context after an MR rework | fresh run started · [dashboard](url) |
```

### Open MRs

The MR triage replaces the old code-review list: `code_review` rows all appear here, sorted by what the user has to do. Every MR here was read from GitLab this scan.

```markdown
## Ready to merge
| Ticket | MR | Approvers | Notes |
|---|---|---|---|
| [ERICRULEZ-390](url) universal-tools: alignment button groups | [!13913](url) | roman.dziuba ✔ | pipeline passed · approver left one suggestion (update zero coverage thresholds) |

## MRs with feedback
| Ticket | MR | Pipeline | Approvers | What needs doing |
|---|---|---|---|---|
| [ERICRULEZ-401](url) … | [!13919](url) | ❌ failed (typecheck) | s.okhotnik ✔ · june.eldred pending | fix the pipeline · 2 AI suggestions: … |
| [ERICRULEZ-394](url) … | [!13915](url) | ✅ | vhrohan ✔ | 2 unresolved threads from june.eldred: [happy-dom vs …](note-url), [DIYCP-1417 note](note-url) |

## Drafts
| Ticket | MR | Pipeline | Rebase | Feedback |
|---|---|---|---|---|
| [ERICRULEZ-369](url) … | [!13892](url) | ❌ failed (unit-tests 3/4) | not needed | 2 AI suggestions: restore test never checks the tracking event; `clearAllMocks` reason doesn't hold |

## Waiting on a reviewer
| Ticket | MR | Pipeline | Waiting | Approvers |
|---|---|---|---|---|
| [ERICRULEZ-346](url) … | [!13849](url) | ✅ | 2.1d | aarbi pending · john.gillespie pending · 1 of 2 needed |
```

- **Every non-draft table carries `Approvers`** (drafts are not being reviewed yet). Build it from `approvers`, which is GitLab's reviewer list unioned with `approved_by`, in the MR's own order: `<username> ✔` for an approved one and `<username> pending` for one who has not, then "— nothing requested" when the list is empty. Name at most four and collapse the rest to "+N more". Add "N of M needed" from `approvals_left`/`approvals_required` **only while `approvals_left` is above zero**: once `approved` is true the fraction is noise and can read as a shortfall, because GitLab keeps reporting the rule's full count (on !13849, `approved: true`, `approvals_left: 0`, `approvals_required: 6`).
- **Any broken pipeline names its jobs.** `feedback` already carries them as `pipeline failed (typecheck)`; keep that parenthetical in the Pipeline cell — `❌ failed (typecheck)` — rather than a bare `❌ failed`. Where the scan could not name one, `feedback` says `(no failing job listed)` and the cell must too; that is different from "no job failed" and the reader needs to know which they are looking at.
- Name the feedback, not its count: the AI finding titles and each thread's excerpt with its link, so the user can act without opening the MR. Collapse to "N more" past three per row.
- Say whether a must-fix or a failed pipeline is the blocker; those come before suggestions in the cell.
- A `ready_to_merge` row may still carry suggestions. Show them as notes: GitLab already permits the merge, so they are the user's call, not a blocker.
- **If `already_requested` is true and `rework_eligible` is false, say so instead of restating the feedback as actionable**: "already requested Nov 3, still unresolved — not re-asking" beats repeating the same job name or rebase note as if it were new. These rows are never offered in [Offer reworks](#offer-reworks).
- **Omit `## Waiting on a reviewer` entirely unless at least one `awaiting_review` MR has `review_wait_long: true`.** Nobody has looked yet is only worth a human's attention once it's sat that way for a while (24h by default); a fresh MR with no reviewer yet is not news. When the section does appear, include only the rows that qualify, not every `awaiting_review` MR.
- `awaiting_review` MRs wait on a reviewer, not on the user; the table says so by having no action column — the `Approvers` cell is what shows who to nudge.

### Needs a decision or fix

Escalations and blocked gates. Link the ticket key to Jira; the title rides beside it so the row is identifiable without clicking.

```markdown
## Needs a decision or fix

Four coverage-execute runs lost their workspace at 23:10 UTC on Oct 30.

| Ticket | Stopped at | Waiting | Current state | Your options |
|---|---|---|---|---|
| [ERICRULEZ-352](url) Coverage uplift (utils-assets) | item 6 of 22 | 2.5d | Workspace re-cloned between stages; the approved commits for items 1–5 are gone and the branch was never pushed. Nothing is running. | `approve` after pushing the branch from the old pod, resumes at item 6 · `needs-rework: workspace lost, redo 1–5` resets the progress comment and redoes items 1–5 · [dashboard](url) |
| [ERICRULEZ-229](url) Coverage audit: sim-framework | plan awaiting approval | 21d ⚠ | The audit drafted a ticket plan for 17 backlog items and has been waiting on you since Oct 12. Nothing is running. | `approve` publishes the drafted tickets · `needs-rework: strategy=per-module` redrafts the plan without creating anything · [dashboard](url) |
```

**`Current state`** — one or two sentences, built from `reason`, `reason_tail`, and `events`:

- Name what broke and what is blocked now. The `turn.failed` event carries the real cause (deadline exceeded, OOM) when `latest_result.summary` only says "Execution stopped".
- State whether anything is still running. "Nothing is running" tells the user time will not fix it.
- Translate the novelty voice: several runs write in an affected `uwu`/cackling style. Report the substance in plain English; never quote the voice.
- Name the item and its position when the run does ("item 6 of 22"), since that is what the user has to reason about.

**`Your options`** — the actual decision, not a pointer to one:

- Start from the row's `choices` and say what each one does *in this run's terms*, taken from the run's own summary. "`approve` resumes at item 6" beats "`approve`".
- For an escalation with no clean approve path, give the concrete recovery the run proposed — restore the branch vs reset the progress comment — instead of a generic rework.
- If the summary never says what a choice does, name the choice and link the dashboard. Never invent the consequence.
- End with the dashboard link: it is the only place the full turn output and logs live.

General rules:

- **Group a shared cause into one finding.** When several items failed the same way within minutes of each other (same `stage`, same `waiting_since` hour, same error event), say it once above the table — "four coverage-execute runs lost their workspace at 23:10 UTC on the 30th". Then each row says only its own consequence: which item is blocked and how much work is lost. Restating the cause in every row is what makes a table worse than prose.
- **Say when two rows look like the same work.** Identical summaries usually mean a re-run superseded the other; naming that saves the user from answering the same gate twice.
- **Never call a `merge_review` item stuck.** It is the handoff working. Give the link and move on.
- **State the MR evidence when a run claims lost work.** If `mr_check` is `none`, write it plainly — "no MR exists; the branch was never pushed" — because that is what separates lost work from work that is waiting on a reviewer. If `mr_check` is `unknown` or `no_repo_mapping`, say the MR state is unverified rather than implying there is none.
- **`idle` rows go in their own table**, after needs a decision or fix: `| Ticket | State | Age | Your options |`. The state in plain words: `mr_merged_ticket_open` (work landed, ticket still open — close it), `gate_without_plan` (gate open, plan not on the ticket yet — nothing to approve), `stalled_running` (quiet past `--stall-hours` with nothing waiting on you), `finished_not_closed` (the run completed but nobody opened the MR or closed the ticket), `never_picked_up` (age is `ticket_age_days`, from creation; say whether it carries `stokowski_label`, because that splits the fix in two: missing label, or a label that landed without a pickup).
- **Flag `stale` rows with ⚠** and mention how long in the heading when every row is stale.
- **Omit empty sections.** If every bucket is empty, the whole report is one line: `Nothing stuck in the testing uplift (<n> tickets).`
- **Report `warnings` verbatim-ish** when non-empty: they name rows whose MR state could not be checked, which the reader must not mistake for "no MR".

## Offer reworks

After the report, when at least one MR is `rework_eligible`, ask with the `question` tool, `multiple: true`, one option per eligible MR. This is the click: each selected MR gets a `@stokowski-native fix the following:` comment carrying its feedback, and Stokowski answers it, sends its merge review back for rework, and pushes the fix. Never offer an `already_requested` MR here, even if its `feedback` list looks identical to an eligible one's — the scan already excluded it from `rework_eligible` because none of that feedback is new.

- Label: `!<iid> <ticket key>`. Description: the feedback in priority order, e.g. "pipeline failed (lint) · 1 must-fix · 2 suggestions".
- Post the selection: `python3 <this-skill>/scripts/request_rework.py --scan <tmp>/stuck-check.json --mr <url> [--mr <url> ...]`. It builds each comment from only the MR's *new* feedback (failed job links, rebase, the AI review's must-fix and suggestion sections verbatim, reviewer threads quoted with links) and refuses any MR not marked `rework_eligible`. Write every `--mr <url>` pair out literally or expand a shell array; zsh does not word-split a `$ARGS` string, so the script sees no `--mr` at all.
- Report one row per MR: ticket, MR, and the posted note link, or the `why` for any skip or error.
- A scheduled run has nobody to answer: skip the question and end the report with the eligible MRs as a table.
- An empty selection means post nothing.

## Options vocabulary

Fallback phrasing for the `Your options` cell when the run's own summary is thin. Each is a suggestion the user may take; the only one this skill performs itself is re-dispatching a `failed` run.

| `kind` | What the user can do |
|---|---|
| `merge_review` | Review and merge the MR. |
| `mr_merged_ticket_open` | The MR merged but the ticket is still open. Verify the work is on master, then close the ticket (and any child items) rather than re-dispatching. |
| `mr_closed_unmerged` | The MR was closed without merging, so the work never landed. Re-dispatch, or close the ticket if the work is obsolete. |
| `merge_review_without_mr` | The run believes it handed off a merge review, but no branch or MR exists. Treat as lost work: re-dispatch or recover the branch. |
| `gate_without_plan` | The audit gate is open but the plan comment never reached the ticket. Nothing to approve yet: wait for the comment, or open the dashboard if it stays missing. |
| `blocked_gate` | Answer the gate: add `approved` or leave a comment plus `needs-rework` (or `@stokowski approved` / `@stokowski needs-rework: <what to change>`). |
| `escalated` | Decide the item. If there is nothing to approve, re-dispatch with corrected input. |
| `failed` | Re-dispatched automatically. A row still here was not: past the cap means the same failure keeps coming back, so read the cause on the dashboard and fix the input before dispatching again; `error` means `stok run` refused, so quote `why`. |
| `cancelled`, `closed_without_success` | Re-dispatch, or close the ticket if the work is obsolete. |
| `never_picked_up` | No work item exists at all. Missing `stokowski-ericrulez` (`workflow:gitlab-first` on DEX) means the label never landed — add it. Already present (`stokowski_label: true`) means the label landed without a pickup: remove and re-add it, or `stok dispatch` the work directly. |
| `finished_not_closed` | The run finished but nobody opened the MR or closed the ticket. |
| `stalled_running` | Open the dashboard; cancel and re-dispatch if the turn is hung. |

## Gotchas

- **"In Review" on the board is a gate status, not an MR.** Stokowski moves a ticket to `In Review` when it parks on any review gate — including a blocked item whose branch was never pushed. ERICRULEZ-347 sat `In Review` for three days with no MR, no branch, and five approved commits lost. Read `mr_check`, not the Jira status.
- **An MR that mentions a ticket key is not that ticket's MR.** On 2026-10-30 a prompt-fix MR in `stokowski-configs` mentioned ERICRULEZ-347 in its description while that ticket's coverage run was still blocked; GitLab's search returns it for the key and it was merged. The script therefore links only through a run's `merge_request` artifact or a branch whose name contains the key — a structural link, never a text match. Don't "improve" it back to a search.
- **A `merge-review` stage does not prove an MR is open.** The stage string is the run's own claim. ERICRULEZ-228's MR was closed unmerged on 2026-10-10 and the stage still said merge review. That is why every merge-review row is now verified against GitLab before it is called the good stuck.
- **A running item's clock starts at the newest event, not the last finished turn.** `latest_result.completed_at` only moves when a turn completes, so a rework that started minutes ago inherits the old turn's timestamp. On 2026-11-02 three fresh reworks were reported 62.9 hours quiet — abandoned — while they were actively running. The script asks the event log before calling a live turn dead.
- **An open gate does not mean the comment is on the ticket.** The engine opens the gate and the stage's Jira comment lands separately, lagging by minutes and on 2026-11-02 by up to 2.5 hours: ERICRULEZ-318's gate opened 13:12:57Z and its plan comment arrived 14:06:16Z, while ERICRULEZ-327/328 had no plan comment at all. Reporting those as "plan awaiting approval" told the reader to approve a plan that did not exist. The script now looks for the plan comment (`Next Action Needed`, `Ticket Plan`, or `the plan below`) newer than the gate before counting the row as a review.
- **Jira search can omit tickets the issue API still returns.** That is why the script resolves every ticket through `acli jira workitem view` (issue API) and uses JQL only to discover labeled tickets with no work item. Do not "simplify" this back to a single JQL.
- **An archived ticket reads exactly like a live one, and only the transition list tells them apart.** ERICRULEZ-230 sat in the `idle` bucket as `finished_not_closed` for 25 days, telling the reader to close a ticket that could no longer be opened. An archived issue is dropped from JQL entirely — even `key = ERICRULEZ-230` returns nothing — while the issue API (`acli jira workitem view`) serves it with the same status and fields as any other ticket, and no archive flag anywhere in the payload. The tell is that an archived issue is read-only, so Jira offers it no transitions: ERICRULEZ-228 and 230 return 0, while ERICRULEZ-229 and 231 return 6. The scan requires *both* signals before excluding anything, because JQL absence alone is index lag — the very reason every ticket read goes through the issue API — and a live ticket can offer no transitions to an account that may not move it. A ticket that is missing from search but still transitionable is kept and named in `warnings`, never dropped. Archived tickets leave the buckets, the counts and the re-dispatch loop altogether, and are recorded in `scope.archived_tickets` / `scope.archived_excluded` so the exclusion stays visible.
- **`acli jira workitem comment list` cannot feed the plan check.** Its JSON drops each comment's `created` timestamp and flattens the body, and the plan check has to compare the comment's time against the gate's. The script reads the issue's `comment` field through `acli jira workitem view --fields comment` instead, and pages the rest of a long thread from Jira REST.
- **`stok list --all-projects` silently truncates at `--limit`**, dropping whole projects (500 rows returned 12 of 92 ericrulez items). One `stok list -p <project>` per board is the only complete read.
- **`--all` is not optional.** A work item can be closed while its ticket is still open; without `--all` that case vanishes instead of showing up as `closed_without_success`.
- **DEX returning zero rows is normal** — VADP tickets carry `workflow:gitlab-first`, not these uplift labels. It is not a broken query.
- **Re-dispatch is `stok run`, not `stok dispatch`.** `dispatch` creates a new work item and orphans the ticket's progress comment and branch; `run -w <workflow>` on the existing item starts a new primary run in place. Verified on ERICRULEZ-343 on 2026-11-03: the failed run stayed in the run list and the new one started at `coverage-execute-implement`. The idempotency key is built from the failed attempt id, so two scans of the same failure send one request.
- **The AI review runs once per MR, and a push does not answer it.** Its findings count as handled only once a `@stokowski-native` comment from you or a Stokowski push lands after the review; the script then marks the review `stale`. Commit dates were the first signal and failed on 2026-11-03: a batch rebase made every review look older than the head commit and hid findings nobody had acted on.
- **A rework comment can lag by hours.** On !13905 the request was posted at 10:53 and Stokowski's "Rework requested" reply and the gate change arrived at 19:07. `rework_pending` keeps the MR out of the next offer until something is pushed after the request, so a slow rework is not requested twice. Any account's push ends it: Stokowski's rework pushes on studio MRs show up under the human assignee. GitLab's `discussions_not_resolved` status, not the AI note, is what blocks a merge.
- **A rework comment quotes the AI review, so it must not look like one.** On 2026-11-04 the quoted sections carried the review's hidden `<!-- ai-code-review -->` marker, and the scan read six of the requests as fresh reviews and offered those MRs again. `request_rework.py` now strips HTML comments, and the scan accepts a review only from a bot account.
- **The AI reviewer rewrites its note in place.** It edits the newest note that carries `<!-- ai-code-review -->`, so `updated_at`, not `created_at`, dates a review. Because of the marker bug, it overwrote rework comments posted on 2026-11-04 on !13912 and !13919 with fresh reviews under your name. The script therefore reads a marker-bearing note as a review whoever wrote it, once the rework check has passed it by.
- **A rework request opens a thread that nobody resolves.** Each `@stokowski-native` comment is a resolvable discussion. Once the rework lands it still blocks the merge (`discussions_not_resolved`), as on !13872 and !13919. These show up in `blocking_threads`.
- **A red pipeline is often only Percy.** On 2026-11-04, 13 of 15 failed studio pipelines had every job and child pipeline green. The only failure was Percy's external commit status, "N visual changes need review", on MRs that only add tests. The script reads the head commit's statuses rather than the pipeline's jobs, names the real failing checks, and keeps Percy out of rework requests.
- **"Failed" with nothing failed in it is still worth naming.** !13849 read `failed` on 2026-11-05 with 37 of 37 jobs green and no Percy status: an aggregate GitLab would not explain. The statuses read names nothing there, so the script falls back to the pipeline's own jobs and then one level into a failed bridge's downstream child pipeline, which is where a child-pipeline failure lives. Only when that also comes up empty does the row say `(no failing job listed)`, and that wording is deliberate: it is not the same claim as "no job failed".
- **Merging an MR cancels its run.** ERICRULEZ-352 and 399 merged at 21:47Z on 2026-11-03 and their runs were cancelled at 22:06Z. A `cancelled` row whose MR merged is reported as `mr_merged_ticket_open` in `idle`, not as a decision.
- **A push doesn't mean the thing asked for got fixed.** `rework_pending` only tracks whether *anything* was pushed since the last request, so a push that touches an unrelated file leaves the same job failing and, on the next scan, `rework_eligible` flips back to true for exactly the feedback already asked about. On 2026-11-04, four MRs (!13905, !13872, !13881, !13916) would have been re-asked to fix the same already-named failing job a second time. The script now fingerprints job names, the rebase marker, and thread URLs out of its own past `@stokowski-native` comments and only calls something `has_new_feedback` if it wasn't already named; `already_requested` marks the rest.
- **A ready MR is not the same as a new MR.** `review_wait_hours` starts at the "marked this merge request as ready" system note, not the MR's creation time, so an MR opened as a draft weeks ago and only un-drafted an hour before the scan reports as freshly waiting, not stale.
- If `scope.truncated` reports anything true, say so in the report; the check is incomplete by definition at that point.
