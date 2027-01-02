"""Verify atomic profile refresh and preservation of the last valid snapshot."""
import hashlib
import io
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from scripts import update_profile

README = """# Profile

## Writing & Knowledge

### Sites & Resources

- [ox0.uk](https://ox0.uk/) — Personal engineering home.
- [Engineering Knowledge (EK)](https://ek.ox0.uk/) — Living knowledge base for backend engineering, architecture, distributed systems, and engineering patterns.
- [Research to Action (R2A)](https://r2a.ox0.uk/) — Research notes and practical applications.
- [Blog](https://blog.ox0.uk/) — Technical articles, experiments, and engineering reflections.

### Recent Publications

<!-- LATEST-WRITING:START -->
- old writing
<!-- LATEST-WRITING:END -->

<!-- OSS-NOTABLE:START -->
- old notable
<!-- OSS-NOTABLE:END -->

<!-- OSS-CONTRIBUTIONS:START -->
- old contribution
<!-- OSS-CONTRIBUTIONS:END -->
"""


class ProfileRefreshTest(unittest.TestCase):
    """Exercise the profile generator with isolated README and asset paths."""
    def setUp(self):
        """Reset the fixtures and per-process fallback state before each refresh."""
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.readme_path = Path(directory.name) / "README.md"
        self.readme_path.write_text(README, encoding="utf-8")

    def test_heatmap_refactor_preserves_svg_bytes(self):
        """Pin the reviewed R8 rendering for both palettes and intensity boundaries."""
        counts = (0, 1, 2, 3, 4, 5, 8, 9, 16)
        days = [
            {"date": (date(2026, 12, 25) + timedelta(days=index)).isoformat(),
             "contributionCount": count}
            for index, count in enumerate(counts)
        ]
        expected = {
            False: "782d73f6053287c116fccf5ae185f23013dc400cfc42fb0d0ec3a7cd93e3411a",
            True: "d47a268fcd13f92409ddcc51074c07203c512c0c3b42835f3eae637ea281ca61",
        }
        for dark, digest in expected.items():
            with self.subTest(dark=dark):
                svg = update_profile.heatmap_svg(
                    sum(counts), days, days[0]["date"], days[-1]["date"], dark=dark
                )
                self.assertEqual(hashlib.sha256(svg.encode("utf-8")).hexdigest(), digest)

    def test_success_updates_sections_without_obsolete_activity_markers(self):
        """Successful refresh replaces managed regions without reintroducing obsolete markers."""
        self.assertNotIn("activity", update_profile.SECTIONS)
        with (
            patch.object(update_profile, "README_PATH", self.readme_path),
            patch.object(update_profile, "latest_writing", return_value=["- new writing"]),
            patch.object(update_profile, "notable_external_contributions", return_value=(["- new notable"], {("jetbrains/jcef", 47)})),
            patch.object(update_profile, "external_contributions", return_value=["- new contribution"]),
            patch.object(update_profile, "generate_github_assets") as assets,
        ):
            self.assertEqual(update_profile.main(), 0)
        assets.assert_called_once_with()
        actual = self.readme_path.read_text(encoding="utf-8")
        self.assertIn("- new writing", actual)
        self.assertIn("- new contribution", actual)
        self.assertIn("- new notable", actual)
        self.assertNotIn("- old notable", actual)
        self.assertNotIn("old writing", actual)
        # The complete permanent sites directory must survive feed updates unchanged.
        sites_directory = README.split("### Recent Publications", 1)[0]
        self.assertEqual(actual.split("### Recent Publications", 1)[0], sites_directory)
        self.assertLess(actual.index("### Sites & Resources"), actual.index("- new writing"))

    def test_unexpected_empty_contribution_section_cannot_erase_prior_snapshot(self):
        """An unexpectedly empty upstream response cannot erase previously verified contributions."""
        cases = (
            (["_No evidence-rich external contributions identified yet._"], ["- new contribution"]),
            (["- new notable"], ["_No recent public contributions to external repositories found._"]),
        )
        for notable, recent in cases:
            with (
                self.subTest(notable=notable, recent=recent),
                patch.object(update_profile, "README_PATH", self.readme_path),
                patch.object(update_profile, "latest_writing", return_value=["- new writing"]),
                patch.object(update_profile, "notable_external_contributions", return_value=(notable, set())),
                patch.object(update_profile, "external_contributions", return_value=recent),
                patch.object(update_profile, "generate_github_assets") as assets,
            ):
                self.assertEqual(update_profile.main(), 1)
                assets.assert_not_called()
                self.assertEqual(self.readme_path.read_text(encoding="utf-8"), README)

    def test_youtrack_cannot_mask_empty_github_notable_lane(self):
        """A valid YouTrack report must not erase prior verified GitHub entries."""
        youtrack = "- **Issue · YouTrack · Open** · [JetBrains TEST-1: Report](https://youtrack.jetbrains.com/issue/TEST-1)"
        with (
            patch.object(update_profile, "README_PATH", self.readme_path),
            patch.object(update_profile, "latest_writing", return_value=["- new writing"]),
            patch.object(update_profile, "notable_external_contributions", return_value=([youtrack], set())),
            patch.object(update_profile, "external_contributions", return_value=["- new contribution"]),
            patch.object(update_profile, "generate_github_assets") as assets,
        ):
            self.assertEqual(update_profile.main(), 1)
        assets.assert_not_called()
        self.assertEqual(self.readme_path.read_text(encoding="utf-8"), README)
        prior = README.replace("- old notable", youtrack)
        update_profile._reject_empty_regression(prior, "notable", [youtrack])
        update_profile._reject_empty_regression(prior, "notable", [update_profile.EMPTY_NOTABLE])

    def test_expired_recent_snapshot_can_be_replaced_with_verified_empty(self):
        """An entirely expired recent snapshot may be replaced with a verified empty result."""
        expired = README.replace("- old contribution", "- verified old contribution — 2025-12-31")
        self.readme_path.write_text(expired, encoding="utf-8")
        with (
            patch.object(update_profile, "README_PATH", self.readme_path),
            patch.object(update_profile, "_recent_cutoff",
                         return_value=datetime(2026, 1, 1, tzinfo=timezone.utc)),
            patch.object(update_profile, "latest_writing", return_value=["- new writing"]),
            patch.object(update_profile, "notable_external_contributions", return_value=(["- new notable"], set())),
            patch.object(update_profile, "external_contributions", return_value=[update_profile.EMPTY_RECENT]),
            patch.object(update_profile, "generate_github_assets") as assets,
        ):
            self.assertEqual(update_profile.main(), 0)
        assets.assert_called_once_with()
        actual = self.readme_path.read_text(encoding="utf-8")
        self.assertIn(update_profile.EMPTY_RECENT, actual)
        self.assertIn("- new writing", actual)
        self.assertNotIn("verified old contribution", actual)

    def test_empty_prior_day_mixed_or_malformed_is_still_unverified(self):
        """Mixed, missing or malformed dates do not establish that previous entries expired."""
        cutoff = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
        for prior in ("- not expired — 2026-01-01",
                      "- expired — 2025-12-31\n- recent — 2026-01-02",
                      "- missing date", "- impossible — 2025-02-30"):
            with self.subTest(prior=prior), patch.object(update_profile, "_recent_cutoff", return_value=cutoff):
                readme = README.replace("- old contribution", prior)
                with self.assertRaises(RuntimeError):
                    update_profile._reject_empty_regression(readme, "contrib", [update_profile.EMPTY_RECENT])

    def test_upstream_failure_is_not_green_and_preserves_readme(self):
        """A failed upstream lookup leaves the previous README unchanged and reports failure."""
        stderr = io.StringIO()
        with (
            patch.object(update_profile, "README_PATH", self.readme_path),
            patch.object(update_profile, "latest_writing", return_value=["- new writing"]),
            patch.object(update_profile, "notable_external_contributions", return_value=(["- new notable"], {("jetbrains/jcef", 47)})),
            patch.object(update_profile, "external_contributions", side_effect=OSError("GitHub unavailable")),
            patch.object(update_profile, "generate_github_assets") as assets,
            redirect_stderr(stderr),
        ):
            self.assertEqual(update_profile.main(), 1)
        assets.assert_not_called()
        self.assertEqual(self.readme_path.read_text(encoding="utf-8"), README)
        self.assertIn("could not update contrib", stderr.getvalue())

    def test_asset_failure_is_not_green_and_preserves_readme(self):
        """Asset generation failure must not commit the replacement README."""
        stderr = io.StringIO()
        with (
            patch.object(update_profile, "README_PATH", self.readme_path),
            patch.object(update_profile, "latest_writing", return_value=["- new writing"]),
            patch.object(update_profile, "notable_external_contributions", return_value=(["- new notable"], {("jetbrains/jcef", 47)})),
            patch.object(update_profile, "external_contributions", return_value=["- new contribution"]),
            patch.object(update_profile, "generate_github_assets", side_effect=RuntimeError("GraphQL unavailable")),
            redirect_stderr(stderr),
        ):
            self.assertEqual(update_profile.main(), 1)
        self.assertEqual(self.readme_path.read_text(encoding="utf-8"), README)
        self.assertIn("could not refresh GitHub metric assets", stderr.getvalue())

    def test_missing_notable_markers_fail_without_partial_publish(self):
        """A missing notable-region marker aborts the refresh rather than partially publishing."""
        malformed = README.replace("<!-- OSS-NOTABLE:END -->", "")
        self.readme_path.write_text(malformed, encoding="utf-8")
        stderr = io.StringIO()
        with (
            patch.object(update_profile, "README_PATH", self.readme_path),
            patch.object(update_profile, "latest_writing", return_value=["- new writing"]),
            patch.object(update_profile, "notable_external_contributions", return_value=(["- new notable"], set())),
            patch.object(update_profile, "external_contributions", return_value=["- new contribution"]),
            patch.object(update_profile, "generate_github_assets") as assets,
            redirect_stderr(stderr),
        ):
            self.assertEqual(update_profile.main(), 1)
        assets.assert_not_called()
        self.assertEqual(self.readme_path.read_text(encoding="utf-8"), malformed)
        self.assertIn("README markers missing for notable", stderr.getvalue())

    def test_missing_section_markers_fail_instead_of_silently_skipping(self):
        """Missing managed markers must fail explicitly."""
        malformed = README.replace("<!-- OSS-CONTRIBUTIONS:END -->", "")
        self.readme_path.write_text(malformed, encoding="utf-8")
        stderr = io.StringIO()
        with (
            patch.object(update_profile, "README_PATH", self.readme_path),
            patch.object(update_profile, "latest_writing", return_value=["- new writing"]),
            patch.object(update_profile, "notable_external_contributions", return_value=(["- new notable"], {("jetbrains/jcef", 47)})),
            patch.object(update_profile, "external_contributions", return_value=["- new contribution"]),
            patch.object(update_profile, "generate_github_assets") as assets,
            redirect_stderr(stderr),
        ):
            self.assertEqual(update_profile.main(), 1)
        assets.assert_not_called()
        self.assertEqual(self.readme_path.read_text(encoding="utf-8"), malformed)
        self.assertIn("README markers missing for contrib", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
