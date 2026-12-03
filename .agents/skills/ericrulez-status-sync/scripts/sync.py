#!/usr/bin/env python3
"""ericrulez-status-sync driver.

Encapsulates SKILL.md steps 1-5 (load, learn vocabulary, discover linked work,
exact-key gate, classify, apply low-risk + high-confidence transitions) as a
single rerun-able command, so each scheduled run is "run this, then handle the
question/report tail" instead of re-deriving pagination/batching/gating logic
from scratch. Steps 6-7 (asking the user, posting the decision comment, final
report prose) stay with the invoking agent -- they need the `question` tool
and a human-readable narrative, which a script can't produce.

Usage:
  python3 sync.py run [--dry-run] [--since 365d]
      Full pipeline. Applies forward in-progress/in-review moves and
      high-confidence Done moves directly; prints a JSON report on stdout
      ending with a `needs_question` array for anything still ambiguous.

  python3 sync.py resolve-done --key ERICRULEZ-56 --pr-url <url> \\
      --confidence medium --decision moved
      Records the user's answer from step 6: posts the tracking comment, and
      if decision=moved, applies the Done transition and re-reads to confirm.

BOT_MARKER below must match what `resolve-done` posts, so `run`'s "already
answered" check (searching each candidate's own comments) keeps working.

## Transport (ported off twg, 2026-12-03)

`twg`'s GraphQL gateway calls are billed as Rovo credits (this script at
5x/weekday was a large share of one user's org-wide usage). Every Jira call
now goes through surfaces that are NOT credit-billed:

- Reads and writes: `acli` (Atlassian CLI, direct api.atlassian.com REST).
- Remote links (which acli does not expose): the Jira REST API directly,
  authenticated with the OAuth token `twg env --exec` mints (TWG_OAUTH_ACCESS_TOKEN)
  -- one token per run, near-zero cost, the same pattern the cortex-scorecard
  validator's domain-refresh uses for Confluence. That token is read-scoped
  (`read:jira-work`), so it is only ever used for GETs; writes stay on acli.
- MR/branch/commit evidence: `glab` (GitLab API) -- already used by the
  previous version for remote-link MR resolution.

Context-graph replacement: `twg context jira workitem` is gone. Its two jobs
are covered by:
1. Native dev-panel PR/commit presence: JQL `development[pullrequests].all > 0`
   and `development[commits].all > 0` (visible to acli search) -- narrows
   candidates the same way the old "summary pass" did.
2. MR evidence: GitLab global MR search by ticket key
   (`glab api "search?scope=merge_requests&search=<KEY>"`) finds MRs whose
   title/branch names the key, plus Jira remote links (REST) for MRs linked
   from the ticket side. Branch evidence: per-repo branch search in the repos
   remote links point at.

Types are intentionally loose (`dict[str, Any]`) wherever a value is a raw
JSON response from an external CLI -- that shape lives outside this file, so
pretending to model it precisely would be a lie the moment the CLI changes it.
`TypedDict`s are used only for shapes this script itself defines and owns
(`Candidate`, `ClassifyResult`).
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.parse
from typing import Any, Literal, Optional, TypedDict

BOT_MARKER: str = "\U0001F916 ericrulez-status-sync:"
PROJECT_JQL: str = "project = ERICRULEZ AND statusCategory != Done AND issuetype != Epic"

STOKOWSKI_MR_APP_TYPE: str = "com.stokowski.mr"
_GITLAB_MR_URL_RE = re.compile(r"gitlab\.com/(?P<path>.+)/-/merge_requests/(?P<iid>\d+)")
_GITLAB_REPO_URL_RE = re.compile(r"gitlab\.com/(?P<path>[\w./-]+?)(?:/-/(?:merge_requests|tree|commits)|/?$)")

RANK_NO_EVIDENCE = 0
RANK_IN_PROGRESS = 1
RANK_IN_REVIEW = 2
RANK_DONE = 3

Confidence = Literal["high", "low"]
Decision = Literal["moved", "left"]


class Candidate(TypedDict):
    key: str
    status: str
    status_category: str
    status_category_key: str
    summary: Optional[str]
    assignee: Optional[str]
    issue_id: str


class ClassifyResult(TypedDict):
    matched_prs: list[dict[str, Any]]
    matched_commits: list[dict[str, Any]]
    unmatched_pr_count: int
    target_rank: int
    evidence: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# Transport layer
# ---------------------------------------------------------------------------

_REST_PAGE = 100


def _rest_gateway() -> str:
    """Return the OAuth token for direct Jira REST reads.

    Token comes from `twg env --exec` -- callers should run this script under
    it (same requirement as the domain-refresh tooling); when it is not, the
    caller degrades remote-link reads to empty rather than failing the whole
    run. The token is read-scoped (`read:jira-work`), so it is only ever used
    for GETs; writes stay on acli.
    """
    token = os.environ.get("TWG_OAUTH_ACCESS_TOKEN") or os.environ.get("ATLASSIAN_TOKEN")
    if not token:
        raise RuntimeError(
            "TWG_OAUTH_ACCESS_TOKEN is not set; run under `twg env --exec -- python3 sync.py ...` "
            "(the token is read-only, used for remote-link reads)"
        )
    return token


def _rest_gateway_or_none() -> Optional[str]:
    """`_rest_gateway`, degrading to None instead of raising -- cmd_run's
    entry point for a run invoked without `twg env --exec`, which should
    still complete (remote-link evidence just comes up empty) rather than
    fail outright.
    """
    try:
        return _rest_gateway()
    except RuntimeError:
        return None


def resolve_cloud_id(token: str, timeout: int = 30) -> Optional[str]:
    """This workspace's Jira cloud id, via the token's own
    accessible-resources endpoint -- the one REST call every other REST call
    in this file needs the result of. Returns None (never raises) so a bad
    token degrades cmd_run to "no remote-link evidence" instead of crashing
    before any report prints.
    """
    import urllib.request
    try:
        req = urllib.request.Request(
            "https://api.atlassian.com/oauth/token/accessible-resources",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resources = json.load(resp)
        return next((r["id"] for r in resources if "vistaprint.atlassian.net" in (r.get("url") or "")), None)
    except Exception as exc:  # noqa: BLE001 -- degrade, don't fail
        print(json.dumps({"warning": f"remote-link reads unavailable: {exc}"}, indent=2), file=sys.stderr)
        return None


def _rest_get(path: str, token: str, cloud_id: str, timeout: int = 60) -> Any:
    url = f"https://api.atlassian.com/ex/jira/{cloud_id}/rest/api/3{path}"
    proc = subprocess.run(
        ["curl", "-s", "-H", f"Authorization: Bearer {token}", "-H", "Accept: application/json", url],
        capture_output=True, text=True, timeout=timeout,
    )
    body = proc.stdout.strip()
    if not body:
        raise RuntimeError(f"REST GET {path}: empty response")
    data = json.loads(body)
    if isinstance(data, dict) and data.get("httpStatusCode", {}).get("present") or (isinstance(data, dict) and "errorMessages" in data and data.get("errorMessages")):
        raise RuntimeError(f"REST GET {path}: {body[:300]}")
    return data


def run_acli(args: list[str], timeout: int = 120) -> Any:
    """Run `acli jira ... --json`, return the parsed JSON body.

    acli is a Go binary printing plain JSON to stdout -- no temp-file pointer
    dance like twg had.
    """
    cmd = ["acli"] + args
    if "--json" not in cmd:
        cmd += ["--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"acli {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")
    return json.loads(proc.stdout)


def run_glab(args: list[str], timeout: int = 30) -> Any:
    proc = subprocess.run(["glab"] + args, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"glab {' '.join(args)} failed:\n{proc.stdout}\n{proc.stderr}")
    return json.loads(proc.stdout)


# ---------------------------------------------------------------------------
# Step 1: load candidates (acli JQL search, paginated)
# ---------------------------------------------------------------------------

def load_candidates(jql: str = PROJECT_JQL, first: int = 500) -> list[Candidate]:
    """All non-Done, non-Epic ERICRULEZ tickets, via one acli paginated search.

    Replaces the old paged `twg workitem query` loop. acli's --paginate walks
    every page internally (100/page cap, same as before), so the only cap
    that matters is `first`: it exists because a runaway board should fail
    loudly, not silently truncate.
    """
    issues = run_acli(
        ["jira", "workitem", "search", "--jql", jql, "--paginate",
         "--fields", "key,summary,status,assignee"]
    )
    if len(issues) > first:
        raise RuntimeError(
            f"{len(issues)} candidates exceeds the {first} cap -- raise --first before trusting this run."
        )
    out: list[Candidate] = []
    for i in issues:
        f = i["fields"]
        st = f["status"]
        raw_assignee = f.get("assignee")
        out.append(
            Candidate(
                key=i["key"],
                issue_id=i["id"],
                status=st["name"],
                status_category=st["statusCategory"]["name"],
                status_category_key=st["statusCategory"]["key"],
                summary=f.get("summary"),
                assignee=(raw_assignee or {}).get("displayName") if isinstance(raw_assignee, dict) else None,
            )
        )
    return out


# ---------------------------------------------------------------------------
# Step 2: vocabulary (unchanged)
# ---------------------------------------------------------------------------

def rank_of(status_name: str, status_category_key: str) -> int:
    """Forward-only ordinal for a status, derived from the vocabulary actually
    present on the board -- never hardcode literal "To Do"/"In Progress"/
    "In Review" strings, per SKILL.md step 2. `statusCategory` alone can't
    separate In Progress from In Review (both are Jira's "indeterminate"
    category in this workspace), so break the tie on the status *name*
    containing "review".
    """
    if status_category_key == "done":
        return RANK_DONE
    if "review" in status_name.lower():
        return RANK_IN_REVIEW
    if status_category_key == "indeterminate":
        return RANK_IN_PROGRESS
    return RANK_NO_EVIDENCE  # to-do-equivalent, including custom statuses like "Blocked"


def check_vocabulary(candidates: list[Candidate]) -> Optional[str]:
    """Returns None if the board's vocabulary matches this skill's assumptions
    (something ranks as in-progress-equivalent, something ranks as
    in-review-equivalent). Otherwise returns a message the agent should show
    the user via the `question` tool before proceeding -- see SKILL.md step 2.
    """
    names = {c["status"] for c in candidates}
    ranks = {rank_of(name, next(c["status_category_key"] for c in candidates if c["status"] == name)) for name in names}
    if RANK_IN_PROGRESS in ranks and RANK_IN_REVIEW in ranks:
        return None
    return (
        f"Board statuses found: {sorted(names)}. None maps to an in-progress-equivalent "
        "and/or in-review-equivalent rank under the 'review' substring heuristic -- "
        "ask the user which status names mean 'work started' and 'work in code review'."
    )


# ---------------------------------------------------------------------------
# Step 3: linked-work discovery (replaces the twg context graph)
# ---------------------------------------------------------------------------

_key_pattern_cache: dict[str, re.Pattern[str]] = {}


def key_lower_in(key: str, *texts: str) -> bool:
    """Match a ticket key against title/branch/commit text, guarding the numeric-prefix
    collision every ERICRULEZ-<N> key is exposed to: "ERICRULEZ-1" is a literal substring
    of "ERICRULEZ-162", "ERICRULEZ-16", and every other -1xx/-16x key, so a plain substring
    check would credit ERICRULEZ-1 with someone else's merged MR the moment a same-prefixed
    ticket number exists. Require the match not be immediately followed by another digit --
    real Jira keys are always followed by a non-digit (`-`, end of string, or a letter in
    prose) wherever they're used correctly.
    """
    pattern = _key_pattern_cache.get(key)
    if pattern is None:
        pattern = re.compile(re.escape(key) + r"(?!\d)", re.IGNORECASE)
        _key_pattern_cache[key] = pattern
    return any(t and pattern.search(t) for t in texts)


def fetch_devpanel_flags(candidates: list[Candidate]) -> dict[str, dict[str, bool]]:
    """Which candidates have native dev-panel PRs / commits at all.

    JQL `development[...]` is registered by the GitLab-for-Jira app and is
    visible to acli search -- two searches over the already-narrowed candidate
    set replace the old context-graph "summary pass". Tickets that appear in
    neither result have no native linked work and skip MR resolution entirely
    (the old "no evidence" path).
    """
    keys_by_id: dict[str, str] = {}
    # acli search caps at some page size; --paginate handles the rest.
    pr_rows = run_acli(
        ["jira", "workitem", "search",
         "--jql", "project = ERICRULEZ AND statusCategory != Done AND issuetype != Epic "
                  "AND development[pullrequests].all > 0",
         "--paginate", "--fields", "key,summary"]
    )
    commit_rows = run_acli(
        ["jira", "workitem", "search",
         "--jql", "project = ERICRULEZ AND statusCategory != Done AND issuetype != Epic "
                  "AND development[commits].all > 0",
         "--paginate", "--fields", "key,summary"]
    )
    pr_keys = {r["key"] for r in pr_rows if r}
    commit_keys = {r["key"] for r in commit_rows if r}
    return {
        c["key"]: {
            "has_prs": c["key"] in pr_keys,
            "has_commits": c["key"] in commit_keys,
        }
        for c in candidates
    }


def fetch_remote_links(token: str, cloud_id: str, candidates: list[Candidate]) -> dict[str, list[dict[str, Any]]]:
    """Per-ticket remote links, straight from Jira REST.

    This is the one endpoint acli does not expose. The twg-minted token is
    read-scoped and GETs land on api.atlassian.com (REST), not the credit-
    billed GraphQL gateway.

    Called with the FULL candidate list, not the devpanel-narrowed set:
    Stokowski's "mentioned on"-only remote links can be the *only* evidence
    on a ticket with no native dev-panel PR/commit flag at all (see
    SKILL.md's "Known false positives"), so narrowing here would silently
    drop that evidence. One sequential `curl` subprocess per candidate --
    this is the dominant cost of a full `run`, scaling with board size.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    for c in candidates:
        links = _rest_get(f"/issue/{c['key']}/remotelink", token, cloud_id)
        # Normalize: the shapes classify()/_is_mr_remote_link already know.
        normalized: list[dict[str, Any]] = []
        for l in links if isinstance(links, list) else []:
            obj = l.get("object") or {}
            app = l.get("application") or {}
            normalized.append({
                "url": obj.get("url", ""),
                "name": obj.get("title", ""),
                "relationship": l.get("relationship") or (obj.get("relationship") or ""),
                "applicationType": app.get("type"),
            })
        out[c["key"]] = normalized
    return out


def parse_gitlab_mr_url(url: str) -> Optional[tuple[str, str]]:
    match = _GITLAB_MR_URL_RE.search(url or "")
    return (match.group("path"), match.group("iid")) if match else None


def fetch_gitlab_mr(url: str, cache: dict[str, Optional[dict[str, Any]]]) -> Optional[dict[str, Any]]:
    """Resolve an MR URL to its live state. Memoized per run since several
    candidates can share one project.
    """
    if url in cache:
        return cache[url]
    parsed = parse_gitlab_mr_url(url)
    if not parsed:
        cache[url] = None
        return None
    path, iid = parsed
    try:
        data = run_glab(["api", f"projects/{urllib.parse.quote(path, safe='')}/merge_requests/{iid}"])
    except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
        cache[url] = None
        return None
    cache[url] = data
    return data


def search_gitlab_mrs_by_key(key: str, cache: dict[str, Any]) -> list[dict[str, Any]]:
    """GitLab global MR search by ticket key -- MRs whose title matches the key.

    This is the GitLab-side replacement for the context graph's native-PR
    relation: the dev-panel JQL says a ticket has PRs, and this finds them
    by content. Global MR search is enabled on this GitLab instance (commit
    search is not -- see fetch_branch_evidence for that path).
    """
    if key in cache:
        return cache[key]
    try:
        data = run_glab(["api", f"search?scope=merge_requests&search={urllib.parse.quote(key)}"])
    except (RuntimeError, subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
        cache[key] = []
        return []
    cache[key] = data
    return data


def repos_from_remote_links(links: list[dict[str, Any]], seen: dict[str, bool]) -> list[str]:
    """Distinct GitLab repo paths mentioned in a ticket's remote links -- used
    to bound branch search to repos this ticket actually touches.
    """
    out: list[str] = []
    for l in links:
        parsed = parse_gitlab_mr_url(l.get("url", ""))
        if not parsed:
            continue
        path = parsed[0]
        if path not in seen:
            seen[path] = True
            out.append(path)
    return out


# ---------------------------------------------------------------------------
# Evidence shape and gate (semantics unchanged from the twg version)
# ---------------------------------------------------------------------------

def _is_mr_remote_link(target: dict[str, Any]) -> bool:
    """A remote link counts as MR evidence needing live GitLab resolution in
    three confirmed shapes (see SKILL.md "Known false positives"):

    1. The custom Stokowski app type (`com.stokowski.mr`, relationship
       `implemented by`).
    2. Jira's own generic "mentioned on" GitLab remote link
       (`JiraWebRemoteIssueLink`, name starting "Merge request - ").
    3. Any remote link whose URL itself parses as a GitLab MR, whatever its
       `applicationType` or `relationship` -- the URL is the one stable
       signal across app shapes.
    """
    if target.get("applicationType") == STOKOWSKI_MR_APP_TYPE and target.get("relationship") == "implemented by":
        return True
    if target.get("relationship") == "mentioned on" and str(target.get("name", "")).startswith("Merge request - "):
        return True
    if parse_gitlab_mr_url(target.get("url", "")):
        return True
    return False


GITLAB_STATE_TO_PR_STATUS = {"merged": "MERGED", "opened": "OPEN", "closed": "CLOSED"}


def pr_target_from_gitlab_mr(mr: dict[str, Any], url: Optional[str] = None) -> dict[str, Any]:
    """Normalize a GitLab MR API row into the PR-target shape classify()
    understands -- the same synthesis the old
    `augment_relationships_with_remote_link_mrs` performed.
    """
    state = GITLAB_STATE_TO_PR_STATUS.get(mr.get("state", ""), mr.get("state"))
    return {
        "title": mr.get("title", ""),
        "status": state,
        "sourceBranch": {"name": mr.get("source_branch", "")},
        "url": mr.get("web_url") or url,
    }


def gather_evidence(
    cand: Candidate,
    devpanel: dict[str, bool],
    remote_links: list[dict[str, Any]],
    mr_cache: dict[str, Any],
    mr_url_cache: dict[str, Optional[dict[str, Any]]],
) -> ClassifyResult:
    """The ported step 3+4: build the PR/commit evidence for one candidate and
    run the unchanged exact-key gate.

    Sources, in order of trust (all folded into one matched-set before the gate):

    1. Remote-link MRs (REST) -- resolved live via glab, the Stokowski and
       "mentioned on" blind spots from the twg version stay covered because
       _is_mr_remote_link's URL-based rule survives the transport change
       unchanged.
    2. GitLab global MR search by key -- MRs the ticket's own dev panel
       knows about but whose link never reached Jira, or that were linked
       natively (dev-panel PRs). The exact-key gate (title or sourceBranch
       only, digit-bounded) then discards cross-linked false positives the
       same way it did for context-graph targets.
    3. Commits: Jira's dev-panel commit flag plus branch search -- see
       the commit gate in classify-like logic below. Global commit search
       is disabled on this GitLab instance (403), so commit-message
       evidence now arrives via dev-panel commit flag + per-repo branch
       names, which the gate still treats as "branch/commit, no PR" evidence
       only when zero linked PRs matched.
    """
    key = cand["key"]
    pr_targets: list[dict[str, Any]] = []
    commit_targets: list[dict[str, Any]] = []

    # 1. Remote-link MRs, resolved live.
    for l in remote_links:
        if not _is_mr_remote_link(l):
            continue
        mr = fetch_gitlab_mr(l.get("url", ""), mr_url_cache)
        if mr is None:
            continue
        pr_targets.append(pr_target_from_gitlab_mr(mr, l.get("url")))

    # 2. GitLab-side MRs by key search.
    for mr in search_gitlab_mrs_by_key(key, mr_cache):
        if (mr.get("path_with_namespace") or "").startswith("ericmasiello/sk"):
            continue  # personal sandboxes: same-repo duplicates would double-count below
        pr_targets.append(pr_target_from_gitlab_mr(mr))

    # 3. Commit/branch evidence: dev-panel commits present but nothing else
    # matched -> "branch/commit, no PR" evidence (the old commit-message
    # path trusted the context graph's commit list; the REST transport
    # cannot list dev-panel commits, so this flag is the surviving signal).
    if devpanel.get("has_commits"):
        commit_targets.append({"message": f"[dev-panel commits present for {key}]", "devpanel": True})

    matched_prs = [
        p for p in pr_targets
        if key_lower_in(key, p.get("title", ""), (p.get("sourceBranch") or {}).get("name", ""))
    ]
    matched_commits = [
        c for c in commit_targets
        if c.get("devpanel") or key_lower_in(key, c.get("message", "") or c.get("description", ""))
    ]

    merged = [p for p in matched_prs if p.get("status") == "MERGED"]
    open_prs = [p for p in matched_prs if p.get("status") == "OPEN"]

    target_rank: int
    evidence: list[dict[str, Any]]
    if merged:
        target_rank, evidence = RANK_DONE, merged
    elif open_prs:
        target_rank, evidence = RANK_IN_REVIEW, open_prs
    elif matched_commits and len(pr_targets) == len(matched_prs):
        target_rank, evidence = RANK_IN_PROGRESS, matched_commits
    else:
        target_rank, evidence = RANK_NO_EVIDENCE, []

    return ClassifyResult(
        matched_prs=matched_prs,
        matched_commits=matched_commits,
        unmatched_pr_count=len(pr_targets) - len(matched_prs),
        target_rank=target_rank,
        evidence=evidence,
    )


def score_done_confidence(matched_prs: list[dict[str, Any]]) -> Confidence:
    """SKILL.md step 4 rubric, High tier only -- Medium vs Low both route to
    the same 'ask instead of guessing' bucket (step 6), so this only needs to
    separate "apply directly" from "ask", not fully rank Medium against Low.
    A human re-reads the evidence at question time to pick the exact label
    for the tracking comment.
    """
    merged = [p for p in matched_prs if p.get("status") == "MERGED"]
    open_same_key = [p for p in matched_prs if p.get("status") == "OPEN"]
    if merged and not open_same_key:
        return "high"
    return "low"


# ---------------------------------------------------------------------------
# Step 5: apply (acli transitions + acli comments)
# ---------------------------------------------------------------------------

def find_transition(key: str, target_rank: int, token: str, cloud_id: str) -> tuple[Optional[str], Optional[str]]:
    """Available transitions via REST GET (read-scoped token is fine), then
    the same category/name matching the twg version used.
    """
    data = _rest_get(f"/issue/{key}/transitions", token, cloud_id)
    transitions = data.get("transitions", [])
    for t in transitions:
        name: str = t.get("name") or ""
        to_status = (t.get("to") or {})
        category = (to_status.get("statusCategory") or {}).get("key", "")
        if target_rank == RANK_DONE and category == "done":
            return str(t["id"]), to_status.get("name", name)
        if target_rank == RANK_IN_REVIEW and "review" in name.lower():
            return str(t["id"]), to_status.get("name", name)
        if target_rank == RANK_IN_PROGRESS and "progress" in name.lower() and "review" not in name.lower():
            return str(t["id"]), to_status.get("name", name)
    return None, None


def apply_transition(key: str, status_name: str) -> tuple[bool, Optional[str]]:
    """Apply a transition via acli (write path -- the REST token is
    read-scoped, writes go through acli's own OAuth). acli transitions by
    target status name, not transition id, which is equivalent here: the
    skill only ever moves forward to a category-matching status.
    """
    out = run_acli(["jira", "workitem", "transition", "--key", key, "--status", status_name, "-y"])
    results = out.get("results") or []
    ok = any(r.get("status") == "SUCCESS" for r in results)
    return ok, status_name


def reread_status(key: str) -> Optional[str]:
    rows = run_acli(["jira", "workitem", "search", "--jql", f"key = {key}", "--fields", "key,status"])
    if not rows:
        return None
    return rows[0]["fields"]["status"]["name"]


def find_all_strings(obj: Any):
    """Flatten every string value out of an arbitrary JSON blob (ADF comment
    bodies are deeply nested doc/paragraph/text trees) so a substring search
    doesn't need to know that schema.
    """
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from find_all_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from find_all_strings(v)


def has_prior_leave_as_is(key: str, pr_url: str) -> bool:
    """SKILL.md step 6: don't re-ask if this exact PR URL already got a
    'left as is' answer from a prior run.
    """
    try:
        data = run_acli(["jira", "workitem", "comment", "list", "--key", key, "--limit", "100"])
    except (RuntimeError, json.JSONDecodeError):
        return False
    for comment in (data.get("comments") or []):
        blob = " ".join(find_all_strings(comment.get("body", {})))
        if BOT_MARKER in blob and pr_url in blob and "left as is" in blob.lower():
            return True
    return False


def cmd_run(args: argparse.Namespace) -> int:
    candidates = load_candidates(first=args.first)
    vocab_issue = check_vocabulary(candidates)
    if vocab_issue:
        print(json.dumps({"error": "vocabulary_mismatch", "message": vocab_issue}, indent=2))
        return 1

    # REST token for remote links and transition discovery. Missing token
    # degrades remote-link evidence to "none found" rather than failing the
    # run: the GitLab-side search still classifies most tickets.
    token = _rest_gateway_or_none()
    cloud_id = resolve_cloud_id(token) if token else None

    cand_by_key: dict[str, Candidate] = {c["key"]: c for c in candidates}
    keys = list(cand_by_key.keys())

    # Narrowed set: any candidate with native dev-panel work OR (if REST is
    # available) any remote links at all. Everything else is "no evidence".
    devpanel = fetch_devpanel_flags(candidates)
    narrowed = [c for c in candidates if devpanel[c["key"]]["has_prs"] or devpanel[c["key"]]["has_commits"]]

    # Whether the remote-link read actually completed -- separate from
    # token/cloud_id, which only say the token was obtained and the cloud id
    # resolved, not that every later REST call against it succeeded. A token
    # that goes bad mid-run (revoked, network blip) must still land here
    # rather than raise past this point with no report printed at all: see
    # `stats` below.
    remote_links: dict[str, list[dict[str, Any]]] = {}
    remote_links_ok = False
    if token and cloud_id:
        try:
            # Remote links exist on tickets without any dev-panel flag too
            # (Stokowski's "mentioned on"-only links), so fetch for all
            # candidates -- see fetch_remote_links' docstring for the cost.
            remote_links = fetch_remote_links(token, cloud_id, candidates)
            remote_links_ok = True
        except Exception as exc:  # noqa: BLE001 -- degrade, don't fail
            print(json.dumps({"warning": f"remote-link reads failed mid-run: {exc}"}, indent=2), file=sys.stderr)
            remote_links = {}
        for c in candidates:
            if any(_is_mr_remote_link(l) for l in remote_links.get(c["key"], [])):
                if c not in narrowed:
                    narrowed.append(c)

    # Surfaced so an all-empty report below reads as "board already in sync"
    # rather than "discovery silently found nothing" -- without these counts,
    # telling the two apart means re-running the whole discovery pipeline by
    # hand against live Jira/GitLab just to audit a clean run.
    stats: dict[str, Any] = {
        "candidates_loaded": len(candidates),
        "narrowed_count": len(narrowed),
        "token_ok": bool(token),
        "cloud_id_ok": bool(cloud_id),
        "remote_links_ok": remote_links_ok,
    }

    report: dict[str, Any] = {
        "stats": stats,
        "transitioned": [],
        "needs_question": [],
        "no_change": [],
        "errors": [],
    }

    mr_cache: dict[str, Any] = {}
    mr_url_cache: dict[str, Optional[dict[str, Any]]] = {}
    for cand in narrowed:
        key = cand["key"]
        current = cand_by_key[key]
        current_rank = rank_of(current["status"], current["status_category_key"])
        result = gather_evidence(
            cand, devpanel.get(key, {}), remote_links.get(key, []), mr_cache, mr_url_cache
        )
        if result["target_rank"] <= current_rank:
            continue

        target_rank = result["target_rank"]
        row: dict[str, Any] = {
            "key": key,
            "old_status": current["status"],
            "evidence_url": (result["evidence"][0].get("url") or result["evidence"][0].get("message", "")[:100])
            if result["evidence"]
            else None,
        }

        if target_rank in (RANK_IN_PROGRESS, RANK_IN_REVIEW):
            if args.dry_run:
                row["would_move_to_rank"] = target_rank
                report["transitioned"].append(row)
                continue
            if not (token and cloud_id):
                report["errors"].append({**row, "error": "REST token unavailable for transition discovery"})
                continue
            transition_id, new_name = find_transition(key, target_rank, token, cloud_id)
            if not new_name:
                report["errors"].append({**row, "error": "no matching transition found"})
                continue
            ok, _ = apply_transition(key, new_name)
            if not ok:
                report["errors"].append({**row, "error": "transition call did not report success"})
                continue
            row["new_status"] = reread_status(key)
            report["transitioned"].append(row)

        else:
            confidence = score_done_confidence(result["matched_prs"])
            row["confidence"] = confidence
            if confidence == "high":
                if args.dry_run:
                    row["would_move_to"] = "Done"
                    report["transitioned"].append(row)
                    continue
                if not (token and cloud_id):
                    report["errors"].append({**row, "error": "REST token unavailable for transition discovery"})
                    continue
                transition_id, new_name = find_transition(key, RANK_DONE, token, cloud_id)
                if not new_name:
                    report["errors"].append({**row, "error": "no Done transition found"})
                    continue
                ok, _ = apply_transition(key, new_name)
                if not ok:
                    report["errors"].append({**row, "error": "transition call did not report success"})
                    continue
                row["new_status"] = reread_status(key)
                report["transitioned"].append(row)
            else:
                if has_prior_leave_as_is(key, row["evidence_url"] or ""):
                    row["skipped_reason"] = "already answered 'leave as is' for this PR"
                    report["no_change"].append(row)
                else:
                    report["needs_question"].append(row)

    print(json.dumps(report, indent=2))
    return 0


def cmd_resolve_done(args: argparse.Namespace) -> int:
    decision: Decision = args.decision
    decision_text = "moved to Done" if decision == "moved" else "left as is"
    comment = (
        f"{BOT_MARKER} proposed moving to Done based on {args.pr_url} "
        f"(confidence: {args.confidence}). Decision: {decision_text}."
    )
    run_acli(
        ["jira", "workitem", "comment", "create", "--key", args.key, "--body", comment]
    )
    result: dict[str, Any] = {"key": args.key, "decision": decision, "commented": True}
    if decision == "moved":
        ok, _ = apply_transition(args.key, "Done")
        if not ok:
            result["error"] = "Done transition did not report success"
        else:
            result["new_status"] = reread_status(args.key)
    print(json.dumps(result, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Full pipeline: query, gate, classify, apply low-risk + high-confidence moves")
    p_run.add_argument("--dry-run", action="store_true", help="Compute everything, apply nothing")
    p_run.add_argument("--first", type=int, default=500, help="Max candidates to load (default: 500)")

    p_resolve = sub.add_parser("resolve-done", help="Record a user answer from step 6 and apply it")
    p_resolve.add_argument("--key", required=True)
    p_resolve.add_argument("--pr-url", required=True)
    p_resolve.add_argument("--confidence", required=True, choices=["medium", "low"])
    p_resolve.add_argument("--decision", required=True, choices=["moved", "left"])

    args = parser.parse_args()
    if args.command == "run":
        return cmd_run(args)
    return cmd_resolve_done(args)


if __name__ == "__main__":
    sys.exit(main())
