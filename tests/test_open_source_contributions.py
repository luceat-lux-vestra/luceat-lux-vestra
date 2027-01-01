"""Exercise typed GitHub search, evidence ranking, collaboration verification and anonymous fallback."""
import json
import re
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import update_profile as subject

USER = subject.USER


def issue(repo, number, *, pr=False, updated="2026-10-20T00:00:00Z"):
    """Build a canonical synthetic issue or PR search row."""
    result = {
        "repository_url": f"https://api.github.com/repos/{repo}",
        "number": number,
        "title": f"Work {number}",
        "html_url": f"https://github.com/{repo}/{'pull' if pr else 'issues'}/{number}",
        "updated_at": updated,
        "created_at": updated,
        "user": {"login": USER},
    }
    if pr:
        result["pull_request"] = {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"}
    return result


def comment(date, *, user=USER):
    """Build a timestamped comment fixture for the specified account."""
    return {"user": {"login": user}, "created_at": date}


def review(date, *, user=USER, state="APPROVED"):
    """Build a review-state fixture with an explicit owner and timestamp."""
    return {"user": {"login": user}, "submitted_at": date, "state": state}


def mock_api(*, authored_issues=(), authored_prs=(), commented_issues=(), commented_prs=(),
             reviewed_prs=(), details=None, fail_query=None, incomplete_query=None):
    """Route synthetic search and detail requests and record calls for assertions."""
    details = details or {}
    recorded = []

    def github(path, params=None):
        """Dispatch a mocked API call and capture its route for evidence."""
        recorded.append((path, params))
        if path == "/search/issues":
            query = params["q"]
            if fail_query and fail_query in query:
                raise OSError("GitHub unavailable")
            if query.startswith(f"author:{USER}"):
                items = authored_prs if "is:pr" in query else authored_issues
            elif query.startswith(f"commenter:{USER}"):
                items = commented_prs if "is:pr" in query else commented_issues
            elif query.startswith(f"reviewed-by:{USER}"):
                items = reviewed_prs
            else:
                raise AssertionError(query)
            page = params.get("page", 1)
            offset = (page - 1) * params["per_page"]
            return {
                "items": list(items)[offset:offset + params["per_page"]],
                "total_count": len(items),
                "incomplete_results": bool(incomplete_query and incomplete_query in query),
            }
        match = re.fullmatch(r"/repos/([^/]+/[^/]+)/(issues|pulls)/(\d+)/(comments|reviews|timeline)", path)
        if match:
            repo, family, number, endpoint = match.groups()
            records = details.get((repo, int(number), family, endpoint), [])
            start = (params["page"] - 1) * params["per_page"]
            return records[start:start + params["per_page"]]
        raise AssertionError(f"unexpected call: {path}")

    return github, recorded


class CollaborationSearchTest(unittest.TestCase):
    """Verify identity, author activity, completeness and ranking contracts."""
    def setUp(self):
        """Reset process-local search state and prepare deterministic fixtures."""
        auth = patch.object(subject, "TOKEN", "")
        auth.start()
        self.addCleanup(auth.stop)
        clock = patch.object(subject, "_recent_cutoff", create=True,
                             return_value=datetime(2026, 1, 1, tzinfo=timezone.utc))
        clock.start()
        self.addCleanup(clock.stop)

    def test_wrong_typed_issue_result_cannot_overwrite_authored_pr(self):
        """A canonical PR cannot be overwritten by an issue search result with contradictory type."""
        pr = issue("external/project", 5, pr=True)
        api, _ = mock_api(authored_prs=[pr], authored_issues=[pr])
        with patch.object(subject, "github_json", side_effect=api):
            with self.assertRaises(RuntimeError):
                subject.external_contributions()
            with self.assertRaises(RuntimeError):
                subject.notable_external_contributions()

    def test_wrong_typed_collaboration_result_is_not_verified(self):
        """Wrongly typed collaboration search rows must not reach detail verification."""
        pr = issue("external/project", 9, pr=True)
        api, calls = mock_api(commented_issues=[pr])
        with (
            patch.object(subject, "github_json", side_effect=api),
            self.assertRaises(RuntimeError),
        ):
            subject.external_contributions()
        self.assertFalse(any(path.endswith("/comments") for path, _ in calls))

    def test_search_total_rejects_wrong_kind_duplicate_and_incomplete_receipts(self):
        """Totals are qualified only by consistent item kinds, identities and complete receipts."""
        issue_row = issue("external/project", 5)
        pr_row = issue("external/project", 6, pr=True)
        for response in (
            {"total_count": 1, "incomplete_results": False, "items": [pr_row]},
            {"total_count": 2, "incomplete_results": False, "items": [issue_row, issue_row]},
            {"total_count": 1, "incomplete_results": True, "items": [issue_row]},
            {"total_count": 1, "items": [issue_row]},
            {"total_count": True, "incomplete_results": False, "items": [issue_row]},
            {"total_count": 1, "incomplete_results": False, "items": []},
            {"total_count": 0, "incomplete_results": False, "items": [issue_row]},
            {"total_count": 1, "incomplete_results": False,
             "items": [{**issue_row, "html_url": pr_row["html_url"]}]},
        ):
            with (
                self.subTest(response=response),
                patch.object(subject, "github_json", return_value=response),
                self.assertRaises(RuntimeError),
            ):
                subject.search_total(f"author:{USER} is:issue is:public")
        with patch.object(subject, "github_json", return_value={
            "total_count": 1, "incomplete_results": False, "items": [issue_row]
        }):
            self.assertEqual(subject.search_total(f"author:{USER} is:issue is:public"), 1)

    def test_verified_old_collaboration_is_not_recent(self):
        """An old verified owner action must not be shown as recent."""
        pr = issue("external/project", 7, pr=True)
        api, _ = mock_api(commented_prs=[pr], details={
            ("external/project", 7, "issues", "comments"): [comment("2017-07-17T00:00:00Z")]
        })
        with patch.object(subject, "github_json", side_effect=api):
            self.assertEqual(subject.external_contributions(), [
                "_No recent public contributions to external repositories found._"
            ])

    def test_contradictory_type_for_same_identity_across_searches_is_rejected(self):
        """Conflicting types for the same canonical thread fail the combined refresh."""
        pr = issue("external/project", 9, pr=True)
        ticket = issue("external/project", 9)
        api, _ = mock_api(authored_prs=[pr], authored_issues=[ticket])
        with patch.object(subject, "github_json", side_effect=api):
            with self.assertRaises(RuntimeError):
                subject.external_contributions()
            with self.assertRaises(RuntimeError):
                subject.notable_external_contributions()

    def test_notable_pagination_rejects_duplicate_or_changed_population(self):
        """Notable ranking rejects repeated identities and changing paginated populations."""
        items = [issue("external/project", n) for n in range(1, 102)]
        for response in (
            {"total_count": 101, "incomplete_results": False, "items": [items[0]]},
            {"total_count": 102, "incomplete_results": False, "items": items[:2]},
        ):
            api, _ = mock_api(authored_issues=items)
            def unstable(response, api, path, params=None):
                """Simulate changes to result pagination or total metadata."""
                if path == "/search/issues" and params.get("page") == 2:
                    return response
                return api(path, params)
            with (
                self.subTest(response=response),
                patch.object(
                    subject, "github_json", side_effect=partial(unstable, response, api)
                ),
                self.assertRaises(RuntimeError),
            ):
                subject.notable_external_contributions()

    def test_search_rejects_wrong_author(self):
        """An authored result must match the configured account."""
        raw = {**issue("external/project", 7), "user": {"login": "different-user"}}
        api, _ = mock_api(authored_issues=[raw])
        with (
            patch.object(subject, "github_json", side_effect=api),
            self.assertRaises(RuntimeError),
        ):
            subject.external_contributions()

    def test_authored_thread_update_by_other_user_not_recent_owner_activity(self):
        """Another user's thread update is not evidence of a new owner contribution."""
        old = issue("external/project", 9, updated="2026-12-20T00:00:00Z")
        old["created_at"] = "2024-06-01T00:00:00Z"
        api, _ = mock_api(authored_issues=[old], commented_issues=[old], details={
            ("external/project", 9, "issues", "comments"): [
                comment("2026-12-20T00:00:00Z", user="another"),
                comment("2025-12-30T00:00:00Z"),
            ]
        })
        with patch.object(subject, "github_json", side_effect=api):
            self.assertEqual(subject.external_contributions(), [subject.EMPTY_RECENT])

    def test_old_authored_thread_uses_latest_verified_owner_comment(self):
        """The latest verified owner comment can refresh an older authored thread."""
        old = issue("external/project", 9, updated="2026-12-20T00:00:00Z")
        old["created_at"] = "2024-06-01T00:00:00Z"
        api, _ = mock_api(authored_issues=[old], commented_issues=[old], details={
            ("external/project", 9, "issues", "comments"): [
                comment("2026-12-20T00:00:00Z", user="another"),
                comment("2026-08-30T00:00:00Z"),
            ]
        })
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertIn("— 2026-08-30", lines[0])
        self.assertNotIn("2026-12-20", lines[0])

    def test_authored_baseline_missing_creation_is_unverified(self):
        """Missing creation time prevents qualification of an authored baseline."""
        bad = issue("external/project", 9)
        bad.pop("created_at")
        api, _ = mock_api(authored_issues=[bad])
        with (
            patch.object(subject, "github_json", side_effect=api),
            self.assertRaises(RuntimeError),
        ):
            subject.external_contributions()

    def test_old_authored_candidate_outside_collaboration_sample_is_verified(self):
        """An old authored candidate outside the sampled collaboration page still gets detail verification."""
        old = issue("external/project", 99, updated="2026-12-20T00:00:00Z")
        old["created_at"] = "2024-06-01T00:00:00Z"
        crowd = [issue("other/project", n, updated="2026-12-31T00:00:00Z") for n in range(1, 9)]
        details = {("other/project", n, "issues", "comments"): [
            comment("2025-12-31T00:00:00Z"), comment("2026-12-31T00:00:00Z", user="another")
        ] for n in range(1, 9)}
        details[("external/project", 99, "issues", "comments")] = [
            comment("2026-10-30T00:00:00Z"), comment("2026-12-20T00:00:00Z", user="another")
        ]
        api, calls = mock_api(authored_issues=[old], commented_issues=crowd + [old], details=details)
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertEqual(len(lines), 1)
        self.assertIn("**Issue · Commented**", lines[0])
        self.assertIn("— 2026-10-30", lines[0])
        self.assertTrue(any(path == "/repos/external/project/issues/99/comments" for path, _ in calls))

    def test_old_authored_pr_outside_search_can_be_verified_by_review(self):
        """An old authored PR may qualify through a verified owner review outside keyword search."""
        old = issue("external/project", 9, pr=True, updated="2026-12-20T00:00:00Z")
        old["created_at"] = "2024-06-01T00:00:00Z"
        api, _ = mock_api(authored_prs=[old], details={
            ("external/project", 9, "pulls", "reviews"): [review("2026-10-30T00:00:00Z")],
        })
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertIn("**PR · Reviewed**", lines[0])
        self.assertIn("— 2026-10-30", lines[0])

    def test_old_authored_thread_with_only_non_owner_updates_is_not_credited(self):
        """Other users' updates alone do not refresh an old authored contribution."""
        old = issue("external/project", 10, updated="2026-12-20T00:00:00Z")
        old["created_at"] = "2024-06-01T00:00:00Z"
        api, calls = mock_api(authored_issues=[old], details={
            ("external/project", 10, "issues", "comments"): [
                comment("2026-12-20T00:00:00Z", user="another"),
            ],
        })
        with patch.object(subject, "github_json", side_effect=api):
            self.assertEqual(subject.external_contributions(), [subject.EMPTY_RECENT])
        self.assertTrue(any(path == "/repos/external/project/issues/10/comments" for path, _ in calls))

    def test_old_authored_thread_without_recent_update_does_not_scan_details(self):
        """An old thread with no recent update does not trigger unnecessary detail scans."""
        old = issue("external/project", 11, updated="2025-12-31T00:00:00Z")
        old["created_at"] = "2024-06-01T00:00:00Z"
        api, calls = mock_api(authored_issues=[old])
        with patch.object(subject, "github_json", side_effect=api):
            self.assertEqual(subject.external_contributions(), [subject.EMPTY_RECENT])
        self.assertFalse(any(path.endswith("/comments") for path, _ in calls))

    def test_authored_fallback_detail_failure_is_fatal(self):
        """A failed authored-detail lookup aborts instead of claiming partial verification."""
        old = issue("external/project", 12, updated="2026-12-20T00:00:00Z")
        old["created_at"] = "2024-06-01T00:00:00Z"
        api, _ = mock_api(authored_issues=[old])
        def broken(path, params=None):
            """Fail the specified detail lookup to exercise snapshot preservation."""
            if path.endswith("/12/comments"):
                raise OSError("GitHub unavailable")
            return api(path, params)
        with (
            patch.object(subject, "github_json", side_effect=broken),
            self.assertRaises(OSError),
        ):
            subject.external_contributions()

    def test_verified_recent_or_notable_authored_thread_needs_no_fallback(self):
        """A fully verified recent or excluded notable item does not need unnecessary lookups."""
        old = issue("external/project", 13, updated="2026-11-20T00:00:00Z")
        old["created_at"] = "2024-06-01T00:00:00Z"
        api, calls = mock_api(authored_issues=[old], commented_issues=[old], details={
            ("external/project", 13, "issues", "comments"): [comment("2026-11-20T00:00:00Z")],
        })
        with patch.object(subject, "github_json", side_effect=api):
            self.assertIn("— 2026-11-20", subject.external_contributions()[0])
        self.assertEqual(sum(path.endswith("/13/comments") for path, _ in calls), 1)
        api, calls = mock_api(authored_issues=[old])
        with patch.object(subject, "github_json", side_effect=api):
            self.assertEqual(subject.external_contributions(excluded_keys={("external/project", 13)}),
                             [subject.EMPTY_RECENT])
        self.assertFalse(any(path.endswith("/13/comments") for path, _ in calls))

    def test_recent_authored_thread_with_newer_owner_activity_outside_sample(self):
        """A newer owner action on an already sampled author is discovered beyond collaboration search."""
        item = issue("external/project", 22, updated="2026-12-20T00:00:00Z")
        item["created_at"] = "2026-07-01T00:00:00Z"
        api, calls = mock_api(authored_issues=[item], details={
            ("external/project", 22, "issues", "comments"): [
                comment("2026-11-20T00:00:00Z"), comment("2026-12-20T00:00:00Z", user="another"),
            ]
        })
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertIn("— 2026-11-20", lines[0])
        self.assertNotIn("2026-12-20", lines[0])
        self.assertTrue(any(path == "/repos/external/project/issues/22/comments" for path, _ in calls))

    def test_recent_authored_thread_without_owner_activity_retains_creation_date(self):
        """Without newer owner evidence the original authored creation date remains authoritative."""
        item = issue("external/project", 23, updated="2026-12-20T00:00:00Z")
        item["created_at"] = "2026-07-01T00:00:00Z"
        api, calls = mock_api(authored_issues=[item], details={
            ("external/project", 23, "issues", "comments"): [
                comment("2026-12-20T00:00:00Z", user="another"),
            ]
        })
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertIn("— 2026-07-01", lines[0])
        self.assertTrue(any(path == "/repos/external/project/issues/23/comments" for path, _ in calls))

    def test_earlier_verified_owner_activity_still_checks_possible_newer_activity(self):
        """Earlier known evidence does not suppress a potentially newer owner activity scan."""
        item = issue("external/project", 24, updated="2026-12-20T00:00:00Z")
        item["created_at"] = "2026-06-01T00:00:00Z"
        api, _ = mock_api(authored_issues=[item], commented_issues=[item], details={
            ("external/project", 24, "issues", "comments"): [comment("2026-08-01T00:00:00Z")]
        })
        comment_reads = 0
        def response(path, params=None):
            """Provide a deterministic mocked provider response for the scenario."""
            nonlocal comment_reads
            if path.endswith("/24/comments"):
                comment_reads += 1
                if comment_reads == 2:
                    return [comment("2026-11-20T00:00:00Z")]
            return api(path, params)
        with patch.object(subject, "github_json", side_effect=response):
            lines = subject.external_contributions()
        self.assertIn("— 2026-11-20", lines[0])
        self.assertEqual(comment_reads, 2)

    def test_authored_thread_update_cannot_predate_creation(self):
        """Thread metadata cannot establish an update date preceding creation."""
        item = issue("external/project", 25, updated="2026-07-01T00:00:00Z")
        item["created_at"] = "2026-12-20T00:00:00Z"
        api, _ = mock_api(authored_issues=[item])
        with (
            patch.object(subject, "github_json", side_effect=api),
            self.assertRaises(RuntimeError),
        ):
            subject.external_contributions()

    def test_existing_pr_has_verified_comment_and_review_without_duplicate(self):
        """Comments and reviews on one PR are combined rather than shown twice."""
        repo = "zed-industries/extensions"
        item = issue(repo, 6875, pr=True, updated="2026-10-15T10:24:31Z")
        api, calls = mock_api(
            authored_prs=[item], commented_prs=[item], reviewed_prs=[item],
            details={
                (repo, 6875, "issues", "comments"): [
                    comment("2026-10-15T10:24:31Z"), comment("2026-10-27T01:00:00Z", user="another")
                ],
                (repo, 6875, "pulls", "reviews"): [review("2026-09-17T12:14:29Z")],
                (repo, 6875, "pulls", "comments"): [],
            },
        )
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertEqual(len(lines), 1)
        self.assertIn("zed-industries/extensions#6875", lines[0])
        self.assertIn("**PR · Commented · Reviewed**", lines[0])
        self.assertIn("— 2026-10-15", lines[0])
        self.assertNotIn(" · commented, reviewed —", lines[0])
        self.assertNotIn("2026-10-27", lines[0])
        self.assertTrue(any("reviewed-by:" in args["q"] for p, args in calls if p == "/search/issues"))

    def test_comment_on_someone_elses_issue_survives_event_history_expiry(self):
        """An owner comment remains discoverable beyond the transient public event timeline."""
        item = issue("external/project", 51, updated="2026-10-26T00:00:00Z")
        api, _ = mock_api(
            commented_issues=[item],
            details={("external/project", 51, "issues", "comments"): [
                comment("2026-10-02T08:30:00Z"), comment("2026-10-26T00:00:00Z", user="other")
            ]},
        )
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertEqual(len(lines), 1)
        self.assertIn("external/project#51", lines[0])
        self.assertIn("**Commented on Issue**", lines[0])
        self.assertIn("— 2026-10-02", lines[0])

    def test_review_activity_only_pr_is_included(self):
        """A PR with only a verified review can appear as a collaboration."""
        item = issue("external/project", 77, pr=True, updated="2026-10-28T00:00:00Z")
        api, _ = mock_api(
            reviewed_prs=[item],
            details={
                ("external/project", 77, "pulls", "reviews"): [
                    review("2026-10-10T13:00:00Z", state="COMMENTED"),
                    review("2026-10-26T14:00:00Z", user="other"),
                    review("", state="PENDING"),
                ],
                ("external/project", 77, "pulls", "comments"): [
                    comment("2026-10-11T00:00:00Z")
                ],
            },
        )
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertEqual(len(lines), 1)
        self.assertIn("**Reviewed PR · Review Comment**", lines[0])
        self.assertIn("— 2026-10-11", lines[0])

    def test_plain_authored_items_have_simple_leading_type(self):
        """Plain authored entries begin with the issue or PR type."""
        for kind, expected in (("Issue", "Issue"), ("PR", "PR")):
            with self.subTest(kind=kind):
                self.assertEqual(
                    subject._contribution_activity_label(
                        {"kind": kind, "notes": set()}, authored=True
                    ),
                    expected,
                )

    def test_authored_issue_with_comment_has_visible_leading_activity(self):
        """An authored issue preserves its type and visibly identifies owner comments."""
        label = subject._contribution_activity_label(
            {"kind": "Issue", "notes": {"commented"}}, authored=True
        )
        self.assertEqual(label, "Issue · Commented")

    def test_collaboration_only_pr_comment_and_review_labels(self):
        """Collaboration-only PR comment and review labels identify the actual activity."""
        cases = [
            ({"commented"}, "Commented on PR"),
            ({"reviewed"}, "Reviewed PR"),
            ({"review comment"}, "Review Comment on PR"),
            ({"commented", "reviewed"}, "Commented on PR · Reviewed"),
            ({"reviewed", "review comment"}, "Reviewed PR · Review Comment"),
        ]
        for notes, expected in cases:
            with self.subTest(notes=notes):
                self.assertEqual(
                    subject._contribution_activity_label(
                        {"kind": "PR", "notes": notes}, authored=False
                    ),
                    expected,
                )

    def test_authored_issue_activity_is_not_relabelled_as_collaboration_only(self):
        """An authored issue does not lose its authored classification when commented on."""
        item = issue("JetBrains/jcef", 47)
        api, _ = mock_api(
            authored_issues=[item], commented_issues=[item],
            details={("JetBrains/jcef", 47, "issues", "comments"): [
                comment("2026-10-22T00:00:00Z")
            ]},
        )
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("- **Issue · Commented** · "))
        self.assertIn("](https://github.com/JetBrains/jcef/issues/47)", lines[0])

    def test_notable_external_contributions_are_automatically_ranked(self):
        """Evidence-rich upstream contributions are selected automatically by rank."""
        report = issue("JetBrains/jcef", 47, updated="2026-10-22T22:28:04Z")
        report["created_at"] = "2026-10-22T22:28:04Z"
        report["body"] = (
            "Describe the bug: RemoteClient.dispose cleanup differs. "
            "Steps to Reproduce: repeatedly dispose remote clients. "
            "Expected behavior: remove router configs. Actual behavior: stale configs. "
            "Environment: JetBrains Runtime. Source path RemoteClient.cpp. "
            "Measured RSS and PSS: 169 MiB per lifecycle vs 131 MiB, "
            "performance regression. " + "More experimental measurements. " * 35
        )
        short = issue("other/simple", 9, updated="2026-11-18T00:00:00Z")
        short["body"] = "Please fix this."
        api, _ = mock_api(authored_issues=[short, report])
        with patch.object(subject, "github_json", side_effect=api):
            lines, excluded = subject.notable_external_contributions()
        self.assertEqual(len(lines), 1)
        self.assertIn("JetBrains/jcef#47", lines[0])
        self.assertEqual(excluded, {("jetbrains/jcef", 47)})

    def test_verified_outcome_adds_old_low_score_report_without_displacing_evidence(self):
        """A verified older outcome can use its separate slot without displacing evidence-rich reports."""
        repo = "external/project"
        old = issue(repo, 42)
        old.update(body="Mapper changes are not loaded.", created_at="2022-10-08T00:00:00Z",
                   state="closed", state_reason="completed", closed_at="2026-12-03T08:04:36Z")
        strong = [issue("other/project", number) for number in range(1, 4)]
        for report in strong:
            report["body"] = (
                "Steps to reproduce. Expected behavior. Actual behavior. Environment. "
                "Measured 70 MiB RSS. Root cause and performance regression. " * 15
            )
        source = {
            "repository_url": old["repository_url"], "number": 788,
            "body": "Fixes #42 (mapper reload).",
            "pull_request": {"merged_at": "2026-12-03T08:04:33Z"},
        }
        api, calls = mock_api(
            authored_issues=[old, *strong],
            details={(repo, 42, "issues", "timeline"): [
                {"event": "cross-referenced", "source": {"issue": source}}
            ]},
        )
        with patch.object(subject, "github_json", side_effect=api):
            lines, selected = subject.notable_external_contributions()
            recent = subject.external_contributions(excluded_keys=selected)
        self.assertEqual(len(lines), 4)
        self.assertIn("**Issue · Upstream fix**", lines[0])
        self.assertIn("reported 2022-10-08", lines[0])
        self.assertIn("[Fix PR #788](https://github.com/external/project/pull/788) merged 2026-12-03", lines[0])
        self.assertIn((repo, 42), selected)
        self.assertNotIn("external/project#42", "\n".join(recent))
        self.assertTrue(all("is:public" in args["q"] for p, args in calls
                            if p == "/search/issues" and args.get("sort") == "created"))

    def test_unverified_outcomes_do_not_qualify(self):
        """An unverified closure is not a qualified outcome."""
        repo = "external/project"
        report = issue(repo, 42)
        report.update(body="Short report", state="closed", state_reason="completed",
                      closed_at="2026-12-03T08:04:36Z")
        source = {"repository_url": report["repository_url"], "number": 9,
                  "body": "Fixes #42", "pull_request": {"merged_at": "2026-12-03T08:04:33Z"}}
        for override in (
            {"body": "Refs #42"},
            {"body": "Fixes #420"},
            {"body": "Fixes other/project#42"},
            {"repository_url": "https://api.github.com/repos/other/project"},
            {"pull_request": {"merged_at": None}},
            {"pull_request": {"merged_at": "2026-12-04T00:00:00Z"}},
            {"pull_request": {}},
        ):
            with self.subTest(override=override):
                api, _ = mock_api(authored_issues=[report], details={
                    (repo, 42, "issues", "timeline"): [
                        {"event": "cross-referenced", "source": {"issue": {**source, **override}}}
                    ]
                })
                with patch.object(subject, "github_json", side_effect=api):
                    self.assertEqual(subject.notable_external_contributions()[1], set())
        for reason in ("not_planned", "duplicate", None):
            with self.subTest(reason=reason):
                api, calls = mock_api(authored_issues=[{**report, "state_reason": reason}])
                with patch.object(subject, "github_json", side_effect=api):
                    self.assertEqual(subject.notable_external_contributions()[1], set())
                self.assertFalse(any(path.endswith("/timeline") for path, _ in calls))

    def test_outcome_lane_selects_latest_verified_closure_and_paginates(self):
        """Outcome ranking picks the latest verified closure from bounded pagination."""
        repo = "external/project"
        reports = []
        details = {}
        for number, day in ((1, "01"), (2, "02"), (3, "03")):
            report = issue(repo, number)
            report.update(state="closed", state_reason="completed",
                          closed_at=f"2026-12-{day}T12:00:00Z")
            reports.append(report)
            if number != 3:
                details[(repo, number, "issues", "timeline")] = [
                    {"event": "commented"} for _ in range(100)
                ] + [{"event": "cross-referenced", "source": {"issue": {
                    "repository_url": report["repository_url"], "number": 90 + number,
                    "body": f"Fixes #{number}",
                    "pull_request": {"merged_at": f"2026-12-{day}T11:59:59Z"},
                }}}]
        api, calls = mock_api(authored_issues=reports, details=details)
        with patch.object(subject, "github_json", side_effect=api):
            lines, selected = subject.notable_external_contributions()
        self.assertEqual(selected, {(repo, 2)})
        self.assertIn("Fix PR #92", lines[0])
        self.assertEqual([args["page"] for path, args in calls if path.endswith("/2/timeline")], [1, 2])
        self.assertFalse(any(path.endswith("/1/timeline") for path, _ in calls))

    def test_outcome_timeline_failure_is_fatal(self):
        """Failure to verify a needed timeline is fatal to the refresh."""
        report = issue("external/project", 42)
        report.update(state="closed", state_reason="completed", closed_at="2026-12-03T00:00:00Z")
        api, _ = mock_api(authored_issues=[report])

        def broken(path, params=None):
            """Fail the specified detail lookup to exercise snapshot preservation."""
            if path.endswith("/timeline"):
                raise OSError("GitHub unavailable")
            return api(path, params)

        with (
            patch.object(subject, "github_json", side_effect=broken),
            self.assertRaises(OSError),
        ):
            subject.notable_external_contributions()

    def test_notable_reports_are_removed_from_recent_slots(self):
        """Notable reports cannot occupy a duplicate recent contribution slot."""
        pinned = issue("JetBrains/jcef", 47, updated="2026-11-19T00:00:00Z")
        recent = issue("some/upstream", 8, updated="2026-11-18T00:00:00Z")
        api, _ = mock_api(authored_issues=[pinned, recent])
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions(excluded_keys={("jetbrains/jcef", 47)})
        self.assertEqual(len(lines), 1)
        self.assertIn("some/upstream#8", lines[0])
        self.assertNotIn("JetBrains/jcef#47", lines[0])

    def test_no_manual_notable_allowlist(self):
        """Notable ranking derives from evidence rather than a manually maintained allowlist."""
        report = issue("another/project", 42)
        report["body"] = (
            "Steps to Reproduce, Expected behavior, Actual behavior, Environment. "
            "We measured 70 MiB RSS in a regression and found a root cause in "
            "a source path. " + "Detailed investigation. " * 40
        )
        api, _ = mock_api(authored_issues=[report])
        with patch.object(subject, "github_json", side_effect=api):
            lines, selected = subject.notable_external_contributions()
        self.assertIn("another/project#42", lines[0])
        self.assertEqual(selected, {("another/project", 42)})

    def test_thread_last_updated_by_other_user_is_not_falsely_credited(self):
        """The thread's overall update time cannot be claimed as an owner action."""
        item = issue("external/maintained", 8, updated="2026-10-27T00:00:00Z")
        api, _ = mock_api(commented_issues=[item], details={
            ("external/maintained", 8, "issues", "comments"): [
                comment("2026-08-05T10:00:00Z"), comment("2026-10-27T00:00:00Z", user="another")
            ]})
        with patch.object(subject, "github_json", side_effect=api):
            self.assertIn("2026-08-05", subject.external_contributions()[0])

    def test_search_match_without_own_comment_is_not_displayed(self):
        """A search match with no verified own comment is excluded."""
        item = issue("external/project", 8)
        api, _ = mock_api(commented_issues=[item], details={
            ("external/project", 8, "issues", "comments"): [
                comment("2026-10-25T00:00:00Z", user="other")
            ]})
        with patch.object(subject, "github_json", side_effect=api):
            self.assertEqual(subject.external_contributions(), [
                "_No recent public contributions to external repositories found._"
            ])

    def test_private_repo_noise_and_owned_repos_are_filtered(self):
        """Private repositories and the owner's own repositories are excluded from external contributions."""
        api, calls = mock_api(
            commented_issues=[
                issue(f"{USER}/private", 9),
                issue("other/public", 10),
            ],
            details={("other/public", 10, "issues", "comments"): [
                comment("2026-10-25T00:00:00Z", user="other")
            ]},
        )
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertEqual(len(lines), 1)
        self.assertIn("No recent", lines[0])
        self.assertFalse(any(f"/repos/{USER}/" in p for p, _ in calls))

    def test_multiple_authored_threads_in_same_repo_are_preserved(self):
        """Multiple independent authored threads in one external repository retain their distinct identities."""
        api, _ = mock_api(authored_issues=[
            issue("zed-industries/zed", 61349, updated="2026-10-26T00:00:00Z"),
            issue("zed-industries/zed", 61865, updated="2026-09-11T00:00:00Z"),
        ])
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertEqual(len(lines), 2)
        self.assertIn("#61349", lines[0])
        self.assertIn("#61865", lines[1])

    def test_four_authored_plus_two_collaboration_threads(self):
        """Preserve four authored slots and up to two distinct collaboration slots."""
        authored = [
            issue("owned-contributions/external", number,
                  updated=f"2026-10-{number:02d}T00:00:00Z") for number in range(21, 26)
        ]
        recent = [issue("other/project", number, updated="2026-10-27T00:00:00Z")
                  for number in (1, 2, 3)]
        details = {("other/project", number, "issues", "comments"):
                   [comment("2026-10-27T00:00:00Z")] for number in (1, 2, 3)}
        api, _ = mock_api(authored_issues=authored, commented_issues=recent, details=details)
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertEqual(len(lines), 6)
        self.assertEqual(sum("owned-contributions/external" in x for x in lines), 4)
        self.assertEqual(sum("other/project" in x for x in lines), 2)

    def test_authored_issue_and_pr_failures_are_fatal(self):
        """A failure in either authored search is fatal rather than an empty result."""
        api, _ = mock_api(fail_query=f"author:{USER}")
        with (
            patch.object(subject, "github_json", side_effect=api),
            self.assertRaises(OSError),
        ):
            subject.external_contributions()

    def test_collaboration_search_failure_is_fatal_to_preserve_last_good(self):
        """Collaboration search failure preserves the prior verified snapshot."""
        api, _ = mock_api(authored_issues=[issue("JetBrains/jcef", 47)],
                          fail_query=f"commenter:{USER}")
        with (
            patch.object(subject, "github_json", side_effect=api),
            self.assertRaises(OSError),
        ):
            subject.external_contributions()

    def test_incomplete_collaboration_search_is_fatal(self):
        """An incomplete collaboration search is not a usable population."""
        api, _ = mock_api(incomplete_query=f"reviewed-by:{USER}")
        with (
            patch.object(subject, "github_json", side_effect=api),
            self.assertRaisesRegex(RuntimeError, "incomplete"),
        ):
            subject.external_contributions()

    def test_review_pending_or_wrong_user_cannot_be_claimed(self):
        """Pending reviews and other reviewers cannot be credited to the owner."""
        repo = "other/reviews"
        item = issue(repo, 3, pr=True)
        api, _ = mock_api(reviewed_prs=[item], details={
            (repo, 3, "pulls", "reviews"): [
                review("2026-10-21T00:00:00Z", state="PENDING"),
                review("2026-10-22T00:00:00Z", user="other"),
            ],
        })
        with patch.object(subject, "github_json", side_effect=api):
            self.assertEqual(subject.external_contributions(), [
                "_No recent public contributions to external repositories found._"
            ])

    def test_comment_scan_paginates_and_verifies_correct_user(self):
        """Comment verification scans enough pages to find the configured account."""
        repo = "other/project"
        item = issue(repo, 7)
        many = [comment("2026-10-01T00:00:00Z", user="other") for _ in range(100)]
        many.append(comment("2026-10-20T00:00:00Z"))
        api, calls = mock_api(commented_issues=[item], details={
            (repo, 7, "issues", "comments"): many,
        })
        with patch.object(subject, "github_json", side_effect=api):
            lines = subject.external_contributions()
        self.assertIn("2026-10-20", lines[0])
        self.assertEqual([params["page"] for path, params in calls if path.endswith("/comments")], [1, 2])

    def test_truncated_comment_history_aborts_instead_of_claiming_partial(self):
        """A truncated comment history cannot establish a verified latest action."""
        repo = "other/project"
        item = issue(repo, 7)
        api, _ = mock_api(commented_issues=[item], details={
            (repo, 7, "issues", "comments"): [
                comment("2026-10-01T00:00:00Z", user="other")
                for _ in range(300)
            ],
        })
        with (
            patch.object(subject, "github_json", side_effect=api),
            self.assertRaisesRegex(RuntimeError, "could not verify collaboration"),
        ):
            subject.external_contributions()

    def test_only_scan_eight_search_candidates_per_source(self):
        """Limit candidate detail discovery to eight search results per source."""
        items = [issue("other/repo", n) for n in range(1, 12)]
        details = {
            ("other/repo", n, "issues", "comments"): [comment("2026-10-20T00:00:00Z")]
            for n in range(1, 12)
        }
        api, calls = mock_api(commented_issues=items, details=details)
        with patch.object(subject, "github_json", side_effect=api):
            subject.external_contributions()
        self.assertEqual(
            len([path for path, _ in calls if path.endswith("/issues/9/comments")]),
            0,
        )
        self.assertEqual(
            len([path for path, _ in calls if "/issues/" in path and path.endswith("/comments")]),
            8,
        )


def row(number, *, pr=False):
    """Construct a typed search row for fallback fixtures."""
    repo = "external/project"
    item = {
        "repository_url": f"https://api.github.com/repos/{repo}",
        "number": number,
        "html_url": f"https://github.com/{repo}/{'pull' if pr else 'issues'}/{number}",
        "user": {"login": USER},
    }
    if pr:
        item["pull_request"] = {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"}
    return item


def receipt(*items, total=None, incomplete=False):
    """Construct a search response with specified total and completeness."""
    return {
        "total_count": len(items) if total is None else total,
        "incomplete_results": incomplete,
        "items": list(items),
    }


class PublicIssueSearchFallbackTest(unittest.TestCase):
    """Prove the exact boundary and failure latch of anonymous issue search."""
    def setUp(self):
        """Reset process-local search state and prepare deterministic fixtures."""
        for name, value in (
            ("TOKEN", "inert-authenticated-transport"),
            ("_public_issue_state", subject._PublicIssueSearchState()),
        ):
            guard = patch.object(subject, name, value, create=True)
            guard.start()
            self.addCleanup(guard.stop)
        self.params = {"q": f"author:{USER} is:issue is:public -user:{USER}",
                       "sort": "created", "order": "desc", "per_page": 1, "page": 1}

    def test_native_typed_pr_mismatch_recovers_one_public_typed_page(self):
        """Pure native issue/PR type mismatch may recover with one public typed page."""
        with (
            patch.object(subject, "github_json", return_value=receipt(row(1, pr=True))) as native,
            patch.object(subject, "public_github_json", return_value=receipt(row(2))) as public,
        ):
            self.assertEqual(subject._search_page("issue", self.params, authored=True), (1, [row(2)]))
        native.assert_called_once_with("/search/issues", self.params)
        public.assert_called_once_with("/search/issues", {
            **self.params, "q": self.params["q"].replace("is:issue", "type:issue")
        })
        self.assertEqual(subject._public_issue_state.requests, 1)

    def test_mixed_native_page_is_discarded_not_combined_with_public(self):
        """Discard the entire contradictory native page before accepting a public replacement."""
        params = {**self.params, "per_page": 2}
        native_items = [row(1), row(2, pr=True)]
        public_items = [row(3), row(4)]
        with (
            patch.object(subject, "github_json", return_value=receipt(*native_items)),
            patch.object(subject, "public_github_json", return_value=receipt(*public_items)),
        ):
            self.assertEqual(subject._search_page("issue", params, authored=True), (2, public_items))

    def test_native_type_mismatch_with_other_malformed_or_duplicate_rows_does_not_fallback(self):
        """Malformed or duplicate rows alongside a mismatch cannot qualify for fallback."""
        params = {**self.params, "per_page": 2}
        pr = row(1, pr=True)
        for other in (pr, {**row(2), "html_url": "https://example.invalid/issue/2"},
                      {**row(2), "user": {"login": "wrong"}}):
            with (
                self.subTest(other=other),
                patch.object(subject, "github_json", return_value=receipt(pr, other)),
                patch.object(subject, "public_github_json", return_value=receipt(row(3), row(4))) as public,
            ):
                with self.assertRaises(RuntimeError):
                    subject._search_page("issue", params, authored=True)
                public.assert_not_called()

    def test_public_fallback_actual_transport_disables_authentication(self):
        """Anonymous fallback transport explicitly disables authentication."""
        with (
            patch.object(subject, "github_json", return_value=receipt(row(1, pr=True))),
            patch.object(subject, "request_bytes", return_value=json.dumps(receipt(row(2))).encode()) as request,
        ):
            self.assertEqual(subject._search_page("issue", self.params, authored=True), (1, [row(2)]))
        url = request.call_args.args[0]
        self.assertTrue(url.startswith("https://api.github.com/search/issues?"))
        self.assertIn("type%3Aissue", url)
        self.assertEqual(request.call_args.kwargs, {"authenticated": False})

    def test_bad_public_count_or_incomplete_receipt_never_qualifies(self):
        """An invalid count or incomplete anonymous receipt cannot qualify for publication."""
        for response in (receipt(row(2), incomplete=True), receipt(row(2), total=0)):
            with (
                self.subTest(response=response),
                patch.object(subject._public_issue_state, "failed", False),
                patch.object(subject._public_issue_state, "queries", set()),
                patch.object(subject, "github_json", return_value=receipt(row(1, pr=True))),
                patch.object(subject, "public_github_json", return_value=response) as public,
            ):
                with self.assertRaises(RuntimeError):
                    subject._search_page("issue", self.params, authored=True)
                with self.assertRaises(RuntimeError):
                    subject._search_page("issue", self.params, authored=True)
                public.assert_called_once()

    def test_qualified_native_response_never_uses_public_fallback(self):
        """Valid native search responses do not consume anonymous quota."""
        with (
            patch.object(subject, "github_json", return_value=receipt(row(2))),
            patch.object(subject, "public_github_json") as public,
        ):
            self.assertEqual(subject._search_page("issue", self.params, authored=True), (1, [row(2)]))
        public.assert_not_called()

    def test_fallback_transport_stays_public_across_qualified_pages(self):
        """After qualification, all pages in a recovered population use the same anonymous transport."""
        with (
            patch.object(subject, "github_json", return_value=receipt(row(1, pr=True), total=2)) as native,
            patch.object(subject, "public_github_json",
                         side_effect=[receipt(row(2), total=2), receipt(row(3), total=2)]) as public,
        ):
            self.assertEqual(subject._search_page("issue", self.params, authored=True), (2, [row(2)]))
            self.assertEqual(subject._search_page("issue", {**self.params, "page": 2}, authored=True), (2, [row(3)]))
        native.assert_called_once()
        self.assertEqual(public.call_count, 2)

    def test_native_page_two_type_mismatch_does_not_mix_populations(self):
        """A mismatch on a later native page cannot mix native and anonymous populations."""
        with (
            patch.object(subject, "github_json", side_effect=[
                receipt(row(2), total=2), receipt(row(3, pr=True), total=2)]),
            patch.object(subject, "public_github_json") as public,
        ):
            subject._search_page("issue", self.params, authored=True)
            with self.assertRaises(RuntimeError):
                subject._search_page("issue", {**self.params, "page": 2}, authored=True)
        public.assert_not_called()

    def test_incomplete_malformed_or_wrong_author_receipts_do_not_fallback(self):
        """Malformed, incomplete or wrong-author native responses are not retried anonymously."""
        invalid = [
            receipt(row(1, pr=True), incomplete=True),
            receipt(row(1, pr=True), total=0),
            receipt({**row(1, pr=True), "pull_request": None}),
            receipt({**row(1, pr=True), "user": {"login": "wrong"}}),
            receipt({**row(1, pr=True), "html_url": row(1)["html_url"]}),
        ]
        for result in invalid:
            with (
                self.subTest(result=result),
                patch.object(subject, "github_json", return_value=result),
                patch.object(subject, "public_github_json") as public,
            ):
                with self.assertRaises(RuntimeError):
                    subject._search_page("issue", self.params, authored=True)
                public.assert_not_called()

    def test_pr_wrong_kind_native_http_error_or_no_auth_do_not_retry(self):
        """PR mismatch, transport denial and absent authentication do not trigger issue fallback."""
        with (
            patch.object(subject, "github_json", return_value=receipt(row(1))),
            patch.object(subject, "public_github_json") as public,
        ):
            with self.assertRaises(RuntimeError):
                subject._search_page("pr", {**self.params, "q": self.params["q"].replace("is:issue", "is:pr")}, authored=True)
            public.assert_not_called()
        for code in (403, 429):
            error = urllib.error.HTTPError("https://api.github.com/search/issues", code, "limited", {}, None)
            with (
                patch.object(subject, "github_json", side_effect=error),
                patch.object(subject, "public_github_json") as public,
            ):
                with self.assertRaises(urllib.error.HTTPError):
                    subject._search_page("issue", self.params, authored=True)
                public.assert_not_called()
        with (
            patch.object(subject, "TOKEN", ""),
            patch.object(subject, "github_json", return_value=receipt(row(1, pr=True))),
            patch.object(subject, "public_github_json") as public,
        ):
            with self.assertRaises(RuntimeError):
                subject._search_page("issue", self.params, authored=True)
            public.assert_not_called()

    def test_fallback_is_never_used_for_non_public_or_unapproved_queries(self):
        """Queries outside approved public issue scope cannot spend anonymous fallback quota."""
        for q in (f"author:{USER} is:issue", f"author:{USER} is:issue is:private",
                  f"author:{USER} is:issue is:public is:private",
                  "author:another is:issue is:public"):
            with (
                self.subTest(q=q),
                patch.object(subject, "github_json", return_value=receipt(row(1, pr=True))),
                patch.object(subject, "public_github_json") as public,
            ):
                with self.assertRaises(RuntimeError):
                    subject._search_page("issue", {**self.params, "q": q}, authored=True)
                public.assert_not_called()

    def test_invalid_anonymous_response_stops_future_fallback(self):
        """A malformed anonymous response latches failure for the remainder of the process."""
        with (
            patch.object(subject, "github_json", return_value=receipt(row(1, pr=True))),
            patch.object(subject, "public_github_json", return_value=receipt(row(1, pr=True))) as public,
        ):
            for _ in range(2):
                with self.assertRaises(RuntimeError):
                    subject._search_page("issue", self.params, authored=True)
        public.assert_called_once()

    def test_anonymous_rate_failure_stops_future_fallback(self):
        """An anonymous rate-limit response prevents further fallback attempts."""
        error = urllib.error.HTTPError("https://api.github.com/search/issues", 403, "limited", {}, None)
        with (
            patch.object(subject, "github_json", return_value=receipt(row(1, pr=True))),
            patch.object(subject, "public_github_json", side_effect=error) as public,
        ):
            with self.assertRaises(urllib.error.HTTPError):
                subject._search_page("issue", self.params, authored=True)
            with self.assertRaises(RuntimeError):
                subject._search_page("issue", self.params, authored=True)
        public.assert_called_once()

    def test_invalid_recovered_population_stops_later_section_fallback(self):
        """An invalid recovered population blocks subsequent sections from spending anonymous quota."""
        first_page = [row(number) for number in range(1, 101)]
        readme = "\n".join(
            f"{start}\n- previous {section}\n{end}"
            for section, (start, end) in subject.SECTIONS.items()
        )
        cases = (
            ("duplicate", [receipt(*first_page, total=101), receipt(first_page[-1], total=101)]),
            ("changed total", [receipt(*first_page, total=101), receipt(row(101), row(102), total=102)]),
            ("result cap", [receipt(*first_page, total=1001)]),
            ("cross-kind identity", [receipt(row(1))]),
        )
        for label, pages in cases:
            def native(path, params, *, label=label):
                """Return the controlled authenticated response for the fallback scenario."""
                self.assertEqual(path, "/search/issues")
                query, sort = params["q"], params.get("sort")
                if "is:issue" in query:
                    if sort == "created":
                        return receipt(*([row(1, pr=True)] + first_page[1:]), total=101)
                    if sort == "updated" and query.startswith(f"author:{USER}"):
                        return receipt(row(123, pr=True))
                if "is:pr" in query and sort == "created" and label == "cross-kind identity":
                    return receipt(row(1, pr=True))
                return receipt()

            with (
                self.subTest(label=label),
                TemporaryDirectory() as directory,
                patch.object(subject, "_public_issue_state", subject._PublicIssueSearchState()),
                patch.object(subject, "github_json", side_effect=native),
                patch.object(subject, "public_github_json", side_effect=[*pages, receipt()]) as public,
                patch.object(subject, "latest_writing", return_value=["- new writing"]),
                patch.object(subject, "generate_github_assets") as assets,
            ):
                target = Path(directory) / "README.md"
                target.write_text(readme, encoding="utf-8")
                with patch.object(subject, "README_PATH", target):
                    self.assertEqual(subject.main(), 1)
                # Once notable qualification failed, recent contribution diagnosis
                # must not spend another anonymous request or publish partial data.
                self.assertEqual(public.call_count, len(pages))
                self.assertTrue(subject._public_issue_state.failed)
                self.assertEqual(target.read_text(encoding="utf-8"), readme)
                assets.assert_not_called()

    def test_hard_per_process_anonymous_budget_refuses_excess(self):
        """The process-wide anonymous request budget cannot be exceeded."""
        with (
            patch.object(subject._public_issue_state, "requests", 5),
            patch.object(subject, "github_json", return_value=receipt(row(1, pr=True))),
            patch.object(subject, "public_github_json", return_value=receipt(row(2))) as public,
        ):
            subject._search_page("issue", self.params, authored=True)
            with self.assertRaises(RuntimeError):
                subject._search_page("issue", self.params, authored=True)
        public.assert_called_once()


def youtrack_issue(number=1, *, state="Open", kind="Bug", reporter="reporter",
                   visibility="UnlimitedVisibility", title="A detailed report", created=1798406394738):
    """Construct a synthetic YouTrack issue without using a real reporter or issue ID."""
    return {
        "$type": "Issue", "idReadable": f"TEST-{number}", "summary": title,
        "description": (
            "Steps to reproduce. Expected result. Actual result. Environment. "
            "Measured 70 MiB RSS. Root cause and performance regression. "
        ) * 15,
        "reporter": {"login": reporter}, "created": created,
        "visibility": {"$type": visibility},
        "customFields": [
            {"name": "State", "value": {"name": state}},
            {"name": "Type", "value": {"name": kind}},
        ],
        "commentsCount": 0,
    }


class YouTrackReportTest(unittest.TestCase):
    """Exercise public-only report selection without any live credential or network."""
    def setUp(self):
        """Reset process-local search state and prepare deterministic fixtures."""
        self.reporter = patch.object(subject, "YOUTRACK_REPORTER", "reporter")
        self.reporter.start()
        self.addCleanup(self.reporter.stop)

    def test_public_anonymous_ranking_and_exclusion(self):
        """Rank eligible guides and render literal titles without restricted records."""
        old = youtrack_issue(1, created=1798300000000)
        new = youtrack_issue(2, title="[code] <img> *text*")
        short = youtrack_issue(3, title="Short report")
        short["description"] = "Please fix"
        excluded = [
            youtrack_issue(4, visibility="LimitedVisibility", title="private title"),
            youtrack_issue(5, state="Duplicate"),
            youtrack_issue(6, state="Answered"),
            youtrack_issue(7, state="Incomplete"),
            youtrack_issue(8, kind="Feature"),
            youtrack_issue(9, state="[Open](https://example.invalid)"),
        ]
        with patch.object(subject, "request_bytes", return_value=json.dumps([old, new, short, *excluded]).encode()) as call:
            lines = subject._youtrack_notable_report()
        self.assertEqual(len(lines), 1)
        self.assertIn("TEST-2", lines[0])
        self.assertIn("&lt;img&gt;", lines[0])
        self.assertIn(chr(92) + "[code" + chr(92) + "]", lines[0])
        self.assertIn(chr(92) + "*text" + chr(92) + "*", lines[0])
        self.assertNotIn("private title", lines[0])
        url = urllib.parse.urlparse(call.call_args.args[0])
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "youtrack.jetbrains.com", "/api/issues"))
        self.assertEqual(urllib.parse.parse_qs(url.query)["query"], ["by: reporter sort by: created desc"])
        self.assertEqual(call.call_args.kwargs, {"negotiation": subject.RequestHeaders(accept="application/json"), "authenticated": False})

    def test_disabled_source_does_not_make_network_calls(self):
        """Keep the optional source entirely inert when no reporter is configured."""
        with patch.object(subject, "YOUTRACK_REPORTER", ""), patch.object(subject, "request_bytes") as call:
            self.assertEqual(subject._youtrack_notable_report(), [])
        call.assert_not_called()

    def test_missing_visibility_never_publishes(self):
        """Missing visibility must never be treated as proof of public access."""
        raw = youtrack_issue()
        del raw["visibility"]
        with patch.object(subject, "request_bytes", return_value=json.dumps([raw]).encode()), self.assertRaises(TypeError):
            subject._youtrack_notable_report()

    def test_incorrect_public_author_and_malformed_classification_fail(self):
        """Reject public rows with malformed identity, metadata, or creation time."""
        for raw in (youtrack_issue(reporter="another"), {**youtrack_issue(), "customFields": [{"name": "Type", "value": []}]},
                    {**youtrack_issue(), "created": True}, {**youtrack_issue(), "idReadable": "TEST-1/unsafe"}):
            with (
                self.subTest(raw=raw["idReadable"]),
                patch.object(subject, "request_bytes", return_value=json.dumps([raw]).encode()),
                self.assertRaises(RuntimeError),
            ):
                subject._youtrack_notable_report()

    def test_paginated_reports_select_global_best_and_detect_repeat(self):
        """Rank across all bounded pages and reject repeated public issue identities."""
        top = youtrack_issue(1, created=1798300000000)
        next_row = youtrack_issue(2)
        with patch.object(subject, "YOUTRACK_PAGE_SIZE", 1), patch.object(
            subject, "request_bytes", side_effect=[json.dumps([top]).encode(), json.dumps([next_row]).encode(), b"[]"] * 2
        ) as calls:
            self.assertIn("TEST-2", subject._youtrack_notable_report()[0])
        self.assertEqual([urllib.parse.parse_qs(urllib.parse.urlparse(c.args[0]).query)["$skip"]
                          for c in calls.call_args_list], [["0"], ["1"], ["2"]] * 2)
        with (
            patch.object(subject, "YOUTRACK_PAGE_SIZE", 1),
            patch.object(subject, "request_bytes", return_value=json.dumps([top]).encode()),
            self.assertRaises(RuntimeError),
        ):
            subject._youtrack_notable_report()

    def test_page_limit_fails_instead_of_using_partial_population(self):
        """Refuse a partial ranking when the provider exceeds the page budget."""
        with (
            patch.object(subject, "YOUTRACK_PAGE_SIZE", 1),
            patch.object(subject, "YOUTRACK_PAGE_LIMIT", 2),
            patch.object(subject, "request_bytes", side_effect=[json.dumps([youtrack_issue(n)]).encode() for n in (1, 2, 3)]),
            self.assertRaises(RuntimeError),
        ):
            subject._youtrack_notable_report()

    def test_exact_page_limit_accepts_exhausted_population(self):
        """At the budget boundary require an empty probe and stable second scan."""
        pages = [json.dumps([youtrack_issue(n)]).encode() for n in (1, 2)] + [b"[]"]
        with (
            patch.object(subject, "YOUTRACK_PAGE_SIZE", 1),
            patch.object(subject, "YOUTRACK_PAGE_LIMIT", 2),
            patch.object(subject, "request_bytes", side_effect=pages * 2) as calls,
        ):
            self.assertIn("TEST-2", subject._youtrack_notable_report()[0])
        self.assertEqual(calls.call_count, 6)

    def test_pagination_population_shift_fails_closed(self):
        """A deletion before the next offset cannot silently lose a candidate."""
        pages = [json.dumps([youtrack_issue(n)]).encode() for n in (1, 3)] + [b"[]"]
        stable = [json.dumps([youtrack_issue(n)]).encode() for n in (2, 3)] + [b"[]"]
        with (
            patch.object(subject, "YOUTRACK_PAGE_SIZE", 1),
            patch.object(subject, "request_bytes", side_effect=pages + stable),
            self.assertRaisesRegex(RuntimeError, "population changed"),
        ):
            subject._youtrack_notable_report()

    def test_youtrack_identity_retains_ascii_digit_contract(self):
        """The concise digit class must not broaden accepted IDs to Unicode digits."""
        for identity in ("TEST-1２", "TEST２-1", "TEST-01", "TEST-٠", "test-1"):
            with self.subTest(identity=identity), self.assertRaisesRegex(RuntimeError, "identity or author"):
                subject._youtrack_identity({**youtrack_issue(), "idReadable": identity}, set())
        seen = set()
        identity = subject._youtrack_identity({**youtrack_issue(), "idReadable": "TEST2-12"}, seen)
        self.assertEqual(identity, "TEST2-12")
        self.assertEqual(seen, {"TEST2-12"})

    def test_youtrack_evidence_rejects_each_invalid_field(self):
        """Independent field validation retains the exact failure contract."""
        for name, value in (
            ("description", []), ("summary", " "), ("commentsCount", True),
            ("commentsCount", -1), ("created", False), ("created", 0),
        ):
            with self.subTest(field=name, value=value), self.assertRaisesRegex(RuntimeError, "evidence is invalid"):
                subject._youtrack_evidence({**youtrack_issue(), name: value})

    def test_missing_classification_is_ineligible(self):
        """Projects without a Type or State field must not block other reports."""
        raw = youtrack_issue()
        raw["customFields"] = []
        with patch.object(subject, "request_bytes", return_value=json.dumps([raw, youtrack_issue(2)]).encode()):
            self.assertIn("TEST-2", subject._youtrack_notable_report()[0])

    def test_null_classification_is_ineligible(self):
        """Explicit null Type or State must not mask other valid bug reports."""
        for name in ("Type", "State"):
            raw = youtrack_issue(3)
            for field in raw["customFields"]:
                if field["name"] == name:
                    field["value"] = None
            with (
                self.subTest(name=name),
                patch.object(subject, "request_bytes", return_value=json.dumps([raw, youtrack_issue(2)]).encode()),
            ):
                self.assertIn("TEST-2", subject._youtrack_notable_report()[0])

    def test_duplicate_null_classification_and_missing_value_fail(self):
        """Null is a value, not permission to accept duplicated or malformed fields."""
        for fields in (
            [{"name": "Type", "value": None}, {"name": "Type", "value": {"name": "Bug"}}],
            [{"name": "State", "value": {"name": "Open"}}, {"name": "State", "value": None}],
            [{"name": "Type"}],
        ):
            raw = {**youtrack_issue(), "customFields": fields}
            with (
                self.subTest(fields=fields),
                patch.object(subject, "request_bytes", return_value=json.dumps([raw]).encode()),
                self.assertRaises(RuntimeError),
            ):
                subject._youtrack_notable_report()

    def test_unknown_visibility_fails_closed(self):
        """Unknown visibility is not equivalent to explicitly restricted access."""
        raw = youtrack_issue(visibility="UnexpectedVisibility")
        with (
            patch.object(subject, "request_bytes", return_value=json.dumps([raw]).encode()),
            self.assertRaisesRegex(RuntimeError, "visibility"),
        ):
            subject._youtrack_notable_report()

    def test_extra_slot_retains_existing_github_reports_and_github_keys(self):
        """The additional report lane must not displace or relabel GitHub evidence."""
        reports = [issue("public/project", n) for n in range(1, 5)]
        for report in reports:
            report["body"] = youtrack_issue()["description"]
        api, _ = mock_api(authored_issues=reports)
        with patch.object(subject, "github_json", side_effect=api), patch.object(
            subject, "request_bytes", return_value=json.dumps([youtrack_issue()]).encode()
        ):
            lines, keys = subject.notable_external_contributions()
        self.assertEqual(len(lines), 4)
        self.assertEqual(len(keys), 3)
        self.assertTrue(all(repo == "public/project" for repo, _ in keys))
        self.assertIn("YouTrack", lines[-1])

    def test_upstream_failure_leaves_readme_whole(self):
        """An upstream failure must preserve all previously qualified README sections."""
        readme = "\n".join(f"{start}\n- previous {section}\n{end}"
                           for section, (start, end) in subject.SECTIONS.items())
        api, _ = mock_api()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "README.md"
            path.write_text(readme, encoding="utf-8")
            with (
                patch.object(subject, "README_PATH", path),
                patch.object(subject, "github_json", side_effect=api),
                patch.object(subject, "request_bytes", side_effect=OSError("unavailable")),
                patch.object(subject, "latest_writing", return_value=["- new writing"]),
                patch.object(subject, "generate_github_assets") as assets,
            ):
                self.assertEqual(subject.main(), 1)
            self.assertEqual(path.read_text(encoding="utf-8"), readme)
            assets.assert_not_called()


if __name__ == "__main__":
    unittest.main()
