---
name: ericrulez-status-sync
description: Sync ERICRULEZ Jira ticket status to match real work state — move To Do to In Progress once a branch or commit lands, to In Review once a PR/MR opens, to Done once it merges. Use when the user says "sync my ericrulez board", "check ticket statuses", "sync jira status", or as the prompt for a recurring/scheduled ERICRULEZ status check.
---

# ERICRULEZ Status Sync

Jira status drifts from reality the moment someone (or Stokowski) starts coding without touching the board. This skill closes that gap by reading actual implementation evidence — branches, PRs, merges — and moving each ticket to the status that evidence supports. Read-then-write, forward-only, and built to run unattended on an OpenChamber schedule.

**Transport (2026-12-03): no `twg` GraphQL calls — they are billed as Rovo credits.** All Jira reads/writes go through `acli` (direct REST, not credit-billed), except remote links and transition discovery, which use Jira REST with the OAuth token minted by `twg env --exec` (one near-zero-cost token per run; the same pattern `cortex-scorecard-validator`'s domain-refresh uses for Confluence). MR/branch/commit evidence comes from `glab`. Run the script under `twg env --exec` so the token exists; without it the run degrades (no remote-link evidence, no transitions) rather than failing. Requires `acli` authenticated against `vistaprint.atlassian.net` (`acli auth status`) and `glab` authenticated against `gitlab.com` (see [`glab-auth-error`](../glab-auth-error/SKILL.md)). MRs that only show up as a remote link (Stokowski-authored or not) still need the live GitLab lookup — see step 3's remote-link shapes.

## Scope and safety rules

- **Board**: every non-Done, non-Epic ticket in `project = ERICRULEZ` — regardless of assignee, including tickets Stokowski is executing. Status should reflect real work state no matter who's driving it.
- **Forward only**: never move a ticket to an earlier status than its current one, even if evidence for the current status has disappeared (e.g. a PR got closed). A ticket already past a stage stays there; this skill only advances.
- **Never touch Done or Epics**: Epics don't map to a single branch/PR, and Done is terminal — evidence found for an already-Done ticket is ignored.

## Run it

The query/gate/classify/apply pipeline (steps 1-5 below) is a checked-in script, not something to re-derive each run:

```
twg env --exec -- python3 .agents/skills/ericrulez-status-sync/scripts/sync.py run
```

The `twg env --exec` wrapper only mints the read-scoped OAuth token the script uses for remote-link and transition reads — it makes no `twg` GraphQL calls, so it costs essentially nothing. Without it the run still works but finds no remote-link evidence and cannot discover transitions, so always use the wrapper.

Stdlib-only (no pip install). Prints a JSON report: `stats` (read this first — see `cmd_run`'s own comments in `sync.py` for what each field means and degrades to) plus `transitioned` (moves it already applied), `needs_question` (Done candidates that need step 6 below), `no_change`, `errors`. An all-empty `transitioned`/`needs_question`/`no_change`/`errors` with a healthy `stats` means the board is already in sync, not that discovery broke. Add `--dry-run` to see what it *would* do without writing anything — useful when validating a change to the script itself against the live board.

A full run makes one REST call per candidate for remote-link discovery, over the whole board rather than just the devpanel-narrowed set (see `fetch_remote_links`'s docstring for why) — expect it to take a couple of minutes on a board this size and scale with board growth. Let it finish rather than re-invoking to check whether it's stuck.

After the user answers a `needs_question` item, record and apply the decision with:

```
python3 .agents/skills/ericrulez-status-sync/scripts/sync.py resolve-done --key <key> --pr-url <url> --confidence <medium|low> --decision <moved|left>
```

This posts the tracking comment from step 6 and, if `--decision moved`, applies the Done transition and re-reads to confirm.

### What the script does (steps 1-5)

1. **Load candidates** — `acli jira workitem search --jql "project = ERICRULEZ AND statusCategory != Done AND issuetype != Epic" --paginate --json` (one call; acli walks every page internally). Collects up to `--first` (default 500) and errors out rather than truncating if the board has more than that — raise `--first` when it does. The 500 default is deliberately well clear of the current count (137 as of early November, up from 104 a week earlier) so normal board growth doesn't fail the run.
2. **Learn the board's actual status names** — never hardcodes literal "To Do"/"In Progress"/"In Review"/"Done" strings. Ranks each status by `statusCategory` plus whether the name contains "review" (needed because this board's "In Review" and "In Progress" share the same `indeterminate` category — name-matching is the only way to tell them apart). If no status ranks as in-progress-equivalent or in-review-equivalent, the script exits with an error the agent should turn into a `question` tool call before proceeding, rather than guessing.
3. **Discover linked work** — replaces the old `twg context` graph with three read paths: (a) JQL `development[pullrequests].all > 0` / `development[commits].all > 0` over the candidate set (two acli searches) to find tickets with native dev-panel work; (b) per-ticket remote links via Jira REST (`/issue/<key>/remotelink`) with the `twg env --exec` token — the Stokowski `com.stokowski.mr`, generic "mentioned on", and any-GitLab-MR-URL shapes are all still detected by the same URL-based rules; (c) `glab api "search?scope=merge_requests&search=<KEY>"` (GitLab global MR search, enabled on this instance) to find MRs by key even when no Jira link exists. Any MR found as a remote link gets its live state resolved via `glab api projects/<id>/merge_requests/<iid>`. No fallback for candidates with zero linked work — that's treated as legitimate "no evidence," not a gap to backfill.
4. **Exact-key gate + classify** — a ticket's own key must appear in the *PR's own identity* (title or source branch), or in a commit/branch signal when that ticket has zero linked PRs at all. See "Known false positives" below for why both of those carve-outs exist and aren't just "check every field for the key."
5. **Apply** — in-progress/in-review moves (low risk) and high-confidence Done moves apply directly via `acli jira workitem transition --key <key> --status <name> -y`; every transition is re-read afterward to confirm the write stuck. Medium/low-confidence Done moves are held for step 6, but skipped entirely if a prior run's comment already recorded "left as is" for the same PR URL.

If `acli`'s flags or the REST response shapes ever drift from what the script expects, run `acli <command> --help` / `curl` the endpoint and fix the script — don't hand-roll a one-off workaround in the session and let the script silently fall behind.

### Known false positives (why the exact-key gate isn't just "check every field")

The old context graph linked PRs/commits to an issue by branch ancestry, not just direct key reference, and over-linked in several confirmed ways. The transport is gone (acli/REST/glab now), but the over-linking survives in the new evidence sources — GitLab's key search returns every MR that *mentions* a key, and remote links can name more than one ticket — so every rule below still applies to the new sources unchanged:

- **Stacked-branch cross-linking**: a PR whose branch was cut from another ticket's branch shows up as "linked work" on both tickets. Confirmed live: `ERICRULEZ-56` (a PRD-tracking ticket, still To Do) came back with three linked PRs — all merged/open, none of them mentioning "56" anywhere in their title or branch name; each one was actually `ERICRULEZ-62`, `-164`, or `-162`'s work.
- **Stacked-destination-branch false positive**: `ERICRULEZ-139` initially looked Done because a *different* ticket's PR (`ERICRULEZ-140`) merged with `destinationBranch: ericrulez-139` — i.e. it merged **into** 139's own still-open branch, not evidence 139 itself shipped. This is why the script only matches a PR's `title` or `sourceBranch` against the candidate's key, never `destinationBranch`.
- **Citation-only commit mentions**: `ERICRULEZ-56` and `ERICRULEZ-145` each had a commit that *mentioned* them ("parent PRD ERICRULEZ-56", "so ERICRULEZ-145's benchmark step can aggregate...") while the commit's own PR belonged to a different ticket entirely. This is why the script only trusts a commit-message match when the candidate has **zero** linked PRs at all — if any PR is linked (even one that failed the title/sourceBranch match), the commit almost certainly belongs to that PR, not to the candidate.
- **Stokowski MRs are invisible to the PR relationship entirely**: `ERICRULEZ-62`, `-162`, and `-163` each had a merged MR whose branch name matched (`stokowski/ERICRULEZ-162-...`), but the run before this fix reported all three as "no change" — not even as a false positive, just silently missing. Stokowski posts its MR link to Jira through a custom remote-link app (`applicationType: com.stokowski.mr`) instead of the native GitLab dev-panel integration, so it never shows up under `jira_work_item_links_external_pull_request` at all — only under `jira_work_item_links_jira_work_item_remote_link`. Worse, that remote link's own display name is a static snapshot from when Stokowski first opened the MR ("Draft: Draft: ...") and never updates, so even finding the link doesn't tell you if it merged. `augment_relationships_with_remote_link_mrs` in the script resolves each such link's live state via `glab api` and folds it into a synthetic PR target — title, status, and `sourceBranch` all populated from GitLab directly — so the *existing* exact-key gate (title or branch, never destination branch) applies unchanged. Branch-name matching was already correct here; the gap was that these MRs never reached the gate in the first place.
- **Numeric-prefix collision in the exact-key gate itself**: `key_lower_in`'s plain substring check meant `ERICRULEZ-1` matched inside `ERICRULEZ-162`, `ERICRULEZ-16` matched inside `ERICRULEZ-162`, and in general any key is a substring of every other key that starts with the same digits. A single- or double-digit ticket sharing a stacked branch with a triple-digit one (the first bullet's scenario) would silently inherit the wrong MR's merge status. `key_lower_in` now requires the matched key not be immediately followed by another digit — real Jira keys are always followed by `-`, end of string, or a non-digit character wherever they're used correctly, so this closes the collision without narrowing genuine matches.
- **Generic "mentioned on" remote links are invisible too, and it's not just Stokowski**: `ERICRULEZ-291` (Stokowski-authored MR 795) and `ERICRULEZ-283` (human-authored MR 23) each had their *only* MR evidence sitting under `jira_work_item_links_jira_work_item_remote_link` as a `JiraWebRemoteIssueLink` named `"Merge request - <title>"` with relationship `"mentioned on"` and **no `applicationType` field at all** — not `com.stokowski.mr`, so the Stokowski-only filter skipped it, and neither ticket had any native `jira_work_item_links_external_pull_request` entry to fall back on. This is the same blind spot as the previous bullet, just triggered by any MR whose repo posts Jira's generic "mentioned on" link instead of (or in addition to) the full GitLab-Jira dev-panel smart link — being Stokowski-authored isn't what caused it. `_is_mr_remote_link` now recognizes both shapes, and `augment_relationships_with_remote_link_mrs` resolves either via `glab api` before handing off to the unchanged exact-key gate.
- **Bitbucket-app MR links, matched only by URL**: `ERICRULEZ-599`, `-586` and `-536` each carried a **merged** MR naming its own key under `applicationType: com.atlassian.bitbucket` with relationship `"implements"` and title `"!27 publish domain pages..."` — all three sat in In Review while their work had shipped. Both earlier shapes missed them: app type isn't Stokowski's, relationship isn't `"mentioned on"`, and the name doesn't start `"Merge request - "`. A clean run reported "no change" for every one of them. `_is_mr_remote_link` now also accepts any remote link whose URL parses as a GitLab MR, which covers this and any future app-type/relationship combination without another special case — branch names vary by repo (`main` here, `master` in Studio), so the URL is the only stable signal.

None of the linked evidence above is ever taken as ownership proof on its own — a ticket's own key still has to appear, digit-bounded, in the PR's own title or source branch (points 1-2 and now the digit guard) or a commit message with zero linked PRs (point 3) before it counts as that ticket's work. Points 4-7 extend which *sources* feed that same gate; they don't relax it.

If a future run surfaces an eighth pattern, fix `classify()` (or its data-fetching/matching layer, per the fixes above) and add it to this list — don't just note it in a report and move on, or every future run pays for the same mistake by hand.

## 6. Ask instead of guessing

For every Medium/Low-confidence Done candidate the script reports under `needs_question` (it already excludes any that a prior run's comment marked "left as is" for the same PR), batch them into one `question` tool call — one question per ticket, header = ticket key, options "Move to Done" / "Leave as is" — so OpenChamber sends a single push notification covering everything this run found uncertain, rather than one per ticket.

After the user answers, run `scripts/sync.py resolve-done` (see "Run it" above) once per answered ticket.

## 7. Report

One table built from the script's JSON output: ticket key, old status → new status (or "no change"), evidence (PR/branch URL), and confidence for any Done move. Call out separately which tickets triggered a question this run and how they were resolved (or that they're still pending an answer). If every bucket is empty, cite `stats` in the report (candidates loaded, narrowed count, token/cloud-id resolved) so "board already in sync" reads as a verified clean run, not an unconfirmed one.

## Not in scope

- No label changes (that's `stokowski-implement`), no PR/MR comment posting outside the step 6 decision record, no code changes.
- No handling of Epics or sub-task-specific rollups — this skill only moves leaf work items.
- No persisted session/thread between runs — each run is a fresh, self-contained check against the board and the ticket comments are the only continuity (see step 6). If a question from one run goes unanswered before the next scheduled run fires, you'll see it posted again in the newer run's session rather than a reminder in the old one.
</content>
