---
name: vista-atlassian
description: Interact with Atlassian Jira and Confluence. Jira goes through `acli` (direct REST, free) and Confluence through the REST API with the OAuth token `twg env --exec` mints (near-free). Never call `twg`'s GraphQL commands — they are billed as Rovo credits. Use when querying Jira issues, searching with JQL, viewing or editing Confluence pages, creating issues or pages, transitioning work items, adding comments, managing sprints or boards, or any Atlassian product interaction.
---

# Atlassian (Jira + Confluence)

## Auth Context

| Product    | Site                      |
|------------|---------------------------|
| Jira       | vistaprint.atlassian.net  |
| Confluence | vistaprint.atlassian.net  |

Jira: `acli auth status` (already authenticated as emasiello@vista.com). Confluence: the `twg env --exec` token (see below). If `twg` sign-in itself is broken, `twg doctor` diagnoses it.

## Tool Routing (2026-12-03: Rovo credits)

**`twg`'s GraphQL gateway calls are billed as Rovo credits** (Atlassian changed billing to pay-as-you-go; Vistaprint capped this user at 200K/month after a scheduled job burned 325K in 30 days). The `backend: agg` commands — `twg jira ...`, `twg confluence ...`, `twg context ...`, and everything else that queries data — all go through the gateway. **Do not call them** in skills, scripts, or scheduled runs.

Allowed `twg` surface, which is not credit-billed:
- `twg env --exec -- <command>` — mints a fresh OAuth token (`TWG_OAUTH_ACCESS_TOKEN`) and runs a command with it. One token per invocation, near-zero cost. This is the ONLY `twg` command to use.

| Task | Use |
|---|---|
| Jira JQL search | `acli jira workitem search --jql "<jql>" --paginate --fields "key,summary,status" --json` |
| Jira view one issue | `acli jira workitem view <KEY> --fields "<fields>" --json` |
| Jira create/edit | `acli jira workitem create` / `acli jira workitem edit` |
| Jira transition | `acli jira workitem transition --key <KEY> --status "<Status name>" -y` |
| Jira comments | `acli jira workitem comment create/list/update --key <KEY>` |
| Jira links | `acli jira workitem link list/create --key <KEY>` |
| Jira filters | `acli jira filter get/update` |
| Jira remote links | REST: `twg env --exec -- curl -H "Authorization: Bearer $TWG_OAUTH_ACCESS_TOKEN" "https://api.atlassian.com/ex/jira/<cloud-id>/rest/api/3/issue/<KEY>/remotelink"` (acli has no remote-link command; `<cloud-id>` = `d0d09142-cff1-4724-ac8b-8f10f111b61e` for vistaprint.atlassian.net, or resolve via `/oauth/token/accessible-resources`) |
| Jira transitions list | REST: `.../rest/api/3/issue/<KEY>/transitions` (same token; it is read-scoped, fine for GETs) |
| Confluence read page | REST: `twg env --exec -- curl -H "Authorization: Bearer $TWG_OAUTH_ACCESS_TOKEN" "https://api.atlassian.com/ex/confluence/<cloud-id>/wiki/api/v2/pages/<id>?body-format=storage"` |
| Confluence write page | REST `PUT .../wiki/api/v2/pages/<id>` with `{"id","status":"current","title","body":{"representation":"storage","value":<html>},"version":{"number":<current+1>,"message":<why>}}` — the version number is a compare-and-swap; a 409 means someone saved since your read. (acli's `confluence page view` is read-only — no acli write exists.) |

**Python instead of curl**: for scripts, read the token from `os.environ["TWG_OAUTH_ACCESS_TOKEN"]` and call `api.atlassian.com` with `requests`/`urllib` — the exact pattern `cortex-scorecard-validator`'s `domain_refresh/confluence.py` uses (see that file for the full client, including the 409 Conflict handling).

### Formatting rules

- acli comment/description bodies: plain text or the CLI's documented formats; pass `--json` and read the echoed result to confirm.
- Confluence REST writes use `representation: "storage"`. The storage format is XHTML-ish; status lozenges are `<span data-type="status" data-color="...">Label</span>` (not the old `<ac:structured-macro>` XML), smart links carry `data-confluence-metadata`. When re-submitting a fetched body, strip churn (`data-local-id` on `<figure>`, `versionAtSave` in smart-link metadata) before diffing.

### Gotchas

- **acli `--fields` must not be bare `key`**: request `key,summary` or rows come back null. `key` is always included in output regardless.
- **Search index lags writes**: after an edit, JQL can return stale results for seconds. Verify a just-made change with `acli jira workitem view <KEY>`, not search.
- **The REST token's scope list lies**: `accessible-resources` reports only `read:jira-work`, but it reads Confluence v2 pages and the domain-refresh publishes write with it. Treat a 403 as the real scope answer, not the listed scopes.
- **Jira dev-panel details are not readable**: `development[pullrequests].all > 0` / `development[commits].all > 0` work as JQL *predicates* (use them to narrow searches), but no tool returns the PR/commit details behind them. Get MR state from GitLab (`glab api "search?scope=merge_requests&search=<KEY>"`) or remote links instead.
- **GitLab global search**: MR search by key works; commit search is disabled (403) on this instance. Per-repo branch search works.

## MCP Fallback Protocol

The Rovo MCP server (`io.vista/atlassian-mcp`) is disabled by default and also consumes credits — do not enable it as a fallback. If `acli`/`twg env --exec` are unavailable:
1. Tell the user what's missing: `acli` (install from developer.atlassian.com/cloud/acli/) or `twg` sign-in (`twg doctor`).
2. Degrade gracefully: ask for issue keys / page IDs directly; draft content and give the edit link for manual paste; provide comment text to post by hand.

## Skills that still reference `twg` commands

Older skills may still show `twg jira ...` / `twg confluence ...` command examples. When following such a skill, substitute per the routing table above rather than running the literal commands; and fix the skill's text as you touch it (see `ericrulez-status-sync/SKILL.md` for the ported pattern). Do not "helpfully" run a twg GraphQL command because a skill's old text says to.
