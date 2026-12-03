from pathlib import Path
import sys
import unittest
from unittest import mock

repo_root = Path(__file__).resolve().parent.parent.parent.parent.parent
sys.path.insert(0, str(repo_root / ".agents" / "skills" / "ericrulez-status-sync" / "scripts"))

import sync  # noqa: E402


def make_candidate(key, status="To Do", status_category="To Do", status_category_key="new"):
    return sync.Candidate(
        key=key,
        issue_id="1",
        status=status,
        status_category=status_category,
        status_category_key=status_category_key,
        summary=None,
        assignee=None,
    )


class TestRankOf(unittest.TestCase):
    def test_done_category_outranks_everything(self):
        self.assertEqual(sync.rank_of("Done", "done"), sync.RANK_DONE)

    def test_done_category_is_checked_before_the_review_substring(self):
        # A done-category status whose name also happens to contain "review"
        # (e.g. a board's "Reviewed & Closed") must still rank as Done -- the
        # statusCategory check has to run first, not the name heuristic.
        self.assertEqual(sync.rank_of("Reviewed & Closed", "done"), sync.RANK_DONE)

    def test_review_name_beats_indeterminate_tie(self):
        # "In Progress" and "In Review" share statusCategory "indeterminate" on
        # this board; only the "review" substring in the name tells them apart.
        self.assertEqual(sync.rank_of("In Review", "indeterminate"), sync.RANK_IN_REVIEW)
        self.assertEqual(sync.rank_of("In Progress", "indeterminate"), sync.RANK_IN_PROGRESS)

    def test_custom_todo_equivalent_status(self):
        self.assertEqual(sync.rank_of("Blocked", "new"), sync.RANK_NO_EVIDENCE)


class TestCheckVocabulary(unittest.TestCase):
    def test_passes_when_board_has_progress_and_review(self):
        candidates = [
            make_candidate("A", status="To Do", status_category_key="new"),
            make_candidate("B", status="In Progress", status_category_key="indeterminate"),
            make_candidate("C", status="In Review", status_category_key="indeterminate"),
        ]
        self.assertIsNone(sync.check_vocabulary(candidates))

    def test_flags_board_with_no_review_equivalent_status(self):
        candidates = [
            make_candidate("A", status="To Do", status_category_key="new"),
            make_candidate("B", status="In Progress", status_category_key="indeterminate"),
        ]
        self.assertIsNotNone(sync.check_vocabulary(candidates))


class TestKeyLowerIn(unittest.TestCase):
    def test_matches_exact_key(self):
        self.assertTrue(sync.key_lower_in("ERICRULEZ-645", "fix(ERICRULEZ-645): ship it"))

    def test_case_insensitive(self):
        self.assertTrue(sync.key_lower_in("ERICRULEZ-645", "ericrulez-645 fix"))

    def test_numeric_prefix_collision_is_rejected(self):
        # ERICRULEZ-1 is a literal substring of ERICRULEZ-162 -- the digit
        # guard must reject this, or ERICRULEZ-1 would inherit -162's MR.
        self.assertFalse(sync.key_lower_in("ERICRULEZ-1", "stokowski/ERICRULEZ-162-fix"))
        self.assertFalse(sync.key_lower_in("ERICRULEZ-16", "stokowski/ERICRULEZ-162-fix"))

    def test_digit_boundary_allows_non_digit_suffix(self):
        self.assertTrue(sync.key_lower_in("ERICRULEZ-1", "stokowski/ERICRULEZ-1-fix"))
        self.assertTrue(sync.key_lower_in("ERICRULEZ-1", "ERICRULEZ-1"))

    def test_no_match_in_empty_or_missing_text(self):
        self.assertFalse(sync.key_lower_in("ERICRULEZ-1", "", None))


class TestIsMrRemoteLink(unittest.TestCase):
    def test_stokowski_app_type(self):
        link = {"applicationType": sync.STOKOWSKI_MR_APP_TYPE, "relationship": "implemented by", "url": "", "name": ""}
        self.assertTrue(sync._is_mr_remote_link(link))

    def test_generic_mentioned_on_gitlab_link(self):
        link = {
            "applicationType": None,
            "relationship": "mentioned on",
            "name": "Merge request - fix things",
            "url": "https://example.com/not-a-gitlab-url",
        }
        self.assertTrue(sync._is_mr_remote_link(link))

    def test_any_gitlab_mr_url_regardless_of_app_type(self):
        # Bitbucket-app links named "!27 publish ..." with relationship
        # "implements" -- neither the Stokowski nor "mentioned on" shape --
        # still count, because the URL itself is a GitLab MR.
        link = {
            "applicationType": "com.atlassian.bitbucket",
            "relationship": "implements",
            "name": "!27 publish domain pages",
            "url": "https://gitlab.com/group/project/-/merge_requests/27",
        }
        self.assertTrue(sync._is_mr_remote_link(link))

    def test_unrelated_link_is_not_mr_evidence(self):
        link = {"applicationType": None, "relationship": "relates to", "name": "Some design doc", "url": "https://confluence.example.com/page"}
        self.assertFalse(sync._is_mr_remote_link(link))


def _gitlab_mr(title, state, source_branch, url="https://gitlab.com/g/p/-/merge_requests/1", path="g/p"):
    return {
        "title": title,
        "state": state,
        "source_branch": source_branch,
        "web_url": url,
        "path_with_namespace": path,
    }


class TestGatherEvidence(unittest.TestCase):
    """gather_evidence's only outside calls (search_gitlab_mrs_by_key,
    fetch_gitlab_mr) check their cache before ever touching the network --
    every case here seeds that cache for the candidate's own key (`[]` when
    no GitLab-search evidence is under test), so no case here makes a real
    `glab`/`curl` call. Leaving a key unseeded doesn't fail loudly: it falls
    through to a live network call whose result decides the assertion by
    luck, so seed every key, every time.
    """

    def test_merged_pr_matching_own_key_reaches_done(self):
        cand = make_candidate("ERICRULEZ-100", status="In Review", status_category_key="indeterminate")
        mr_cache = {"ERICRULEZ-100": [_gitlab_mr("fix(ERICRULEZ-100): ship it", "merged", "ericrulez-100-fix")]}
        result = sync.gather_evidence(cand, {"has_prs": True, "has_commits": False}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_DONE)
        self.assertEqual(len(result["matched_prs"]), 1)

    def test_open_pr_matching_key_reaches_in_review_not_done(self):
        cand = make_candidate("ERICRULEZ-200")
        mr_cache = {"ERICRULEZ-200": [_gitlab_mr("fix(ERICRULEZ-200): wip", "opened", "ericrulez-200-fix")]}
        result = sync.gather_evidence(cand, {"has_prs": True, "has_commits": False}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_IN_REVIEW)

    def test_stacked_branch_cross_link_is_rejected(self):
        # A PR whose branch was cut from a DIFFERENT ticket's branch never
        # mentions this ticket's key in its title or source branch -- the
        # gate must not credit ERICRULEZ-56 with ERICRULEZ-62's merged MR.
        cand = make_candidate("ERICRULEZ-56")
        mr_cache = {"ERICRULEZ-56": [_gitlab_mr("fix(ERICRULEZ-62): unrelated work", "merged", "ericrulez-62-fix")]}
        result = sync.gather_evidence(cand, {"has_prs": True, "has_commits": False}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_NO_EVIDENCE)
        self.assertEqual(result["unmatched_pr_count"], 1)

    def test_stacked_destination_branch_is_rejected(self):
        # ERICRULEZ-140's PR merging INTO ERICRULEZ-139's still-open branch
        # (target_branch, not source_branch) is not evidence 139 itself
        # shipped. pr_target_from_gitlab_mr never carries target_branch into
        # the shape the gate checks, so this must stay NO_EVIDENCE even
        # though the raw GitLab MR row below names 139 as its destination.
        cand = make_candidate("ERICRULEZ-139")
        raw_mr = {
            "title": "fix(ERICRULEZ-140): ship it",
            "state": "merged",
            "source_branch": "ericrulez-140-fix",
            "target_branch": "ericrulez-139",
            "web_url": "https://gitlab.com/g/p/-/merge_requests/5",
            "path_with_namespace": "g/p",
        }
        mr_cache = {"ERICRULEZ-139": [raw_mr]}
        result = sync.gather_evidence(cand, {"has_prs": True, "has_commits": False}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_NO_EVIDENCE)
        self.assertEqual(result["unmatched_pr_count"], 1)

    def test_closed_pr_is_not_evidence(self):
        cand = make_candidate("ERICRULEZ-300")
        mr_cache = {"ERICRULEZ-300": [_gitlab_mr("fix(ERICRULEZ-300): abandoned", "closed", "ericrulez-300-fix")]}
        result = sync.gather_evidence(cand, {"has_prs": True, "has_commits": False}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_NO_EVIDENCE)

    def test_merged_pr_takes_precedence_over_a_same_key_open_pr(self):
        cand = make_candidate("ERICRULEZ-400")
        mr_cache = {"ERICRULEZ-400": [
            _gitlab_mr("fix(ERICRULEZ-400): first attempt", "merged", "ericrulez-400-fix-1", url="https://gitlab.com/g/p/-/merge_requests/6"),
            _gitlab_mr("fix(ERICRULEZ-400): follow-up", "opened", "ericrulez-400-fix-2", url="https://gitlab.com/g/p/-/merge_requests/7"),
        ]}
        result = sync.gather_evidence(cand, {"has_prs": True, "has_commits": False}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_DONE)

    def test_citation_only_commit_is_rejected_when_a_pr_is_unmatched(self):
        # A dev-panel commit flag alongside an unmatched PR must NOT be read
        # as "in progress" -- the commit almost certainly belongs to the
        # unmatched PR, not to this ticket.
        cand = make_candidate("ERICRULEZ-56")
        mr_cache = {"ERICRULEZ-56": [_gitlab_mr("fix(ERICRULEZ-62): unrelated work", "merged", "ericrulez-62-fix")]}
        result = sync.gather_evidence(cand, {"has_prs": True, "has_commits": True}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_NO_EVIDENCE)

    def test_commit_only_evidence_is_trusted_with_zero_linked_prs(self):
        cand = make_candidate("ERICRULEZ-70", status="In Progress", status_category_key="indeterminate")
        mr_cache = {"ERICRULEZ-70": []}
        result = sync.gather_evidence(cand, {"has_prs": False, "has_commits": True}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_IN_PROGRESS)

    def test_stokowski_remote_link_mr_resolves_to_done(self):
        # Stokowski posts via a custom remote-link app, invisible to the
        # native dev-panel PR flag entirely -- resolution has to go through
        # the remote-link path, not fetch_devpanel_flags.
        cand = make_candidate("ERICRULEZ-162")
        remote_links = [{
            "url": "https://gitlab.com/g/p/-/merge_requests/3",
            "name": "Draft: Draft: ERICRULEZ-162 fix",
            "relationship": "implemented by",
            "applicationType": sync.STOKOWSKI_MR_APP_TYPE,
        }]
        mr_cache = {"ERICRULEZ-162": []}
        mr_url_cache = {
            remote_links[0]["url"]: _gitlab_mr(
                "fix(ERICRULEZ-162): ship it", "merged", "stokowski/ERICRULEZ-162-fix", url=remote_links[0]["url"]
            )
        }
        result = sync.gather_evidence(cand, {"has_prs": False, "has_commits": False}, remote_links, mr_cache, mr_url_cache)
        self.assertEqual(result["target_rank"], sync.RANK_DONE)

    def test_no_evidence_leaves_rank_unchanged(self):
        cand = make_candidate("ERICRULEZ-999")
        mr_cache = {"ERICRULEZ-999": []}
        result = sync.gather_evidence(cand, {"has_prs": False, "has_commits": False}, [], mr_cache, {})
        self.assertEqual(result["target_rank"], sync.RANK_NO_EVIDENCE)
        self.assertEqual(result["matched_prs"], [])


class TestScoreDoneConfidence(unittest.TestCase):
    def test_merged_only_is_high(self):
        self.assertEqual(sync.score_done_confidence([{"status": "MERGED"}]), "high")

    def test_merged_plus_open_same_key_is_low(self):
        self.assertEqual(sync.score_done_confidence([{"status": "MERGED"}, {"status": "OPEN"}]), "low")

    def test_open_only_is_low(self):
        self.assertEqual(sync.score_done_confidence([{"status": "OPEN"}]), "low")


class TestParseGitlabMrUrl(unittest.TestCase):
    def test_parses_valid_mr_url(self):
        result = sync.parse_gitlab_mr_url("https://gitlab.com/group/sub/project/-/merge_requests/42")
        self.assertEqual(result, ("group/sub/project", "42"))

    def test_rejects_non_mr_url(self):
        self.assertIsNone(sync.parse_gitlab_mr_url("https://gitlab.com/group/project"))
        self.assertIsNone(sync.parse_gitlab_mr_url(""))


class TestFindAllStrings(unittest.TestCase):
    def test_flattens_nested_adf_doc(self):
        body = {
            "type": "doc",
            "content": [{"type": "paragraph", "content": [{"type": "text", "text": "hello"}, {"type": "text", "text": "world"}]}],
        }
        self.assertEqual(list(sync.find_all_strings(body)), ["doc", "paragraph", "text", "hello", "text", "world"])


class TestFindTransition(unittest.TestCase):
    def test_finds_review_transition_by_name(self):
        fake_response = {
            "transitions": [
                {"id": "11", "name": "Start Review", "to": {"name": "In Review", "statusCategory": {"key": "indeterminate"}}},
                {"id": "12", "name": "Done", "to": {"name": "Done", "statusCategory": {"key": "done"}}},
            ]
        }
        with mock.patch.object(sync, "_rest_get", return_value=fake_response):
            _, new_name = sync.find_transition("ERICRULEZ-1", sync.RANK_IN_REVIEW, "tok", "cloud")
        self.assertEqual(new_name, "In Review")

    def test_finds_done_transition_by_category_not_name(self):
        fake_response = {"transitions": [{"id": "12", "name": "Mark Done", "to": {"name": "Done", "statusCategory": {"key": "done"}}}]}
        with mock.patch.object(sync, "_rest_get", return_value=fake_response):
            _, new_name = sync.find_transition("ERICRULEZ-1", sync.RANK_DONE, "tok", "cloud")
        self.assertEqual(new_name, "Done")

    def test_returns_none_when_no_matching_transition(self):
        fake_response = {"transitions": [{"id": "12", "name": "Reopen", "to": {"name": "To Do", "statusCategory": {"key": "new"}}}]}
        with mock.patch.object(sync, "_rest_get", return_value=fake_response):
            _, new_name = sync.find_transition("ERICRULEZ-1", sync.RANK_DONE, "tok", "cloud")
        self.assertIsNone(new_name)


class TestHasPriorLeaveAsIs(unittest.TestCase):
    def _comment(self, text):
        return {"body": {"type": "doc", "content": [{"type": "text", "text": text}]}}

    def test_true_when_marker_url_and_left_as_is_present(self):
        pr_url = "https://gitlab.com/g/p/-/merge_requests/9"
        text = f"{sync.BOT_MARKER} proposed moving to Done based on {pr_url} (confidence: low). Decision: left as is."
        with mock.patch.object(sync, "run_acli", return_value={"comments": [self._comment(text)]}):
            self.assertTrue(sync.has_prior_leave_as_is("ERICRULEZ-1", pr_url))

    def test_false_when_decision_was_moved(self):
        pr_url = "https://gitlab.com/g/p/-/merge_requests/9"
        text = f"{sync.BOT_MARKER} proposed moving to Done based on {pr_url} (confidence: high). Decision: moved to Done."
        with mock.patch.object(sync, "run_acli", return_value={"comments": [self._comment(text)]}):
            self.assertFalse(sync.has_prior_leave_as_is("ERICRULEZ-1", pr_url))

    def test_false_when_no_comments(self):
        with mock.patch.object(sync, "run_acli", return_value={"comments": []}):
            self.assertFalse(sync.has_prior_leave_as_is("ERICRULEZ-1", "https://gitlab.com/g/p/-/merge_requests/9"))


class TestLoadCandidates(unittest.TestCase):
    def _issue(self, key, status_name, category_key, assignee=None):
        return {
            "key": key,
            "id": "1001",
            "fields": {
                "status": {"name": status_name, "statusCategory": {"name": status_name, "key": category_key}},
                "summary": "summary",
                "assignee": {"displayName": assignee} if assignee else None,
            },
        }

    def test_parses_issue_rows_into_candidates(self):
        rows = [self._issue("ERICRULEZ-1", "To Do", "new", assignee="Eric Masiello")]
        with mock.patch.object(sync, "run_acli", return_value=rows):
            candidates = sync.load_candidates()
        self.assertEqual(candidates[0]["key"], "ERICRULEZ-1")
        self.assertEqual(candidates[0]["assignee"], "Eric Masiello")

    def test_raises_when_board_exceeds_cap(self):
        rows = [self._issue(f"ERICRULEZ-{i}", "To Do", "new") for i in range(3)]
        with mock.patch.object(sync, "run_acli", return_value=rows):
            with self.assertRaises(RuntimeError):
                sync.load_candidates(first=2)


if __name__ == "__main__":
    unittest.main()
