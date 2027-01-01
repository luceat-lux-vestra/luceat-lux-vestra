"""Verify stable repository-ID resolution and last-known-good Selected Work links."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import update_selected_work as MODULE


def sample_readme() -> str:
    """Construct the managed Selected Work region and surrounding invariant text."""
    return (
        "before\n"
        f"{MODULE.START_MARKER}\n"
        "<table>\n"
        "<tr>\n"
        "<td>\n\n"
        "<!-- repo-id:100 -->\n"
        "### [Project A](https://github.com/luceat-lux-vestra/Project-A-old)\n\n"
        "Description A.\n\n"
        "</td>\n"
        "<td>\n\n"
        "<!-- repo-id:200 -->\n"
        "### [Project B](https://github.com/luceat-lux-vestra/Project-B)\n\n"
        "Description B.\n\n"
        "</td>\n"
        "</tr>\n"
        "</table>\n"
        f"{MODULE.END_MARKER}\n"
        "after\n"
    )


class SelectedWorkTests(unittest.TestCase):
    """Exercise stable ID resolution, preservation and temporary failure contracts."""
    def test_request_repo_uses_bounded_shared_https_transport(self) -> None:
        """Use the same credential-scoped, redirect-safe transport as the profile generator."""
        with mock.patch.object(MODULE, "request_bytes", return_value=b'{"id":100}') as fetch:
            self.assertEqual(MODULE.request_repo(100), {"id": 100})
            fetch.assert_called_once_with("https://api.github.com/repositories/100", negotiation=MODULE.RequestHeaders(user_agent=MODULE.USER_AGENT))
        with (
            mock.patch.object(MODULE, "request_bytes") as fetch,
            self.assertRaises(ValueError),
        ):
            MODULE.request_repo(0)
        fetch.assert_not_called()

    def test_update_tracks_rename_without_touching_selected_work_content(self) -> None:
        """A repository rename updates the URL without modifying unrelated Selected Work content."""
        original = sample_readme()
        urls = {
            100: "https://github.com/luceat-lux-vestra/Project-A",
            200: "https://github.com/luceat-lux-vestra/Project-B",
        }
        updated = MODULE.update_selected_work(original, urls.__getitem__)

        expected = original.replace(
            "https://github.com/luceat-lux-vestra/Project-A-old",
            "https://github.com/luceat-lux-vestra/Project-A",
        )
        self.assertEqual(updated, expected)
        self.assertIn("Description A.", updated)
        self.assertIn("Description B.", updated)

    def test_update_supports_inline_logo_in_heading(self) -> None:
        """An inline logo in the heading does not obstruct the adjacent stable ID marker."""
        original = (
            "before\n"
            f"{MODULE.START_MARKER}\n"
            "<!-- repo-id:100 -->\n"
            "### <a href=\"https://github.com/luceat-lux-vestra/Project-A-old\">"
            "<img src=\"logo.svg\" width=\"24\" height=\"24\" alt=\"Project A logo\" /></a> "
            "[Project A](https://github.com/luceat-lux-vestra/Project-A-old)\n"
            f"{MODULE.END_MARKER}\n"
            "after\n"
        )

        updated = MODULE.update_selected_work(
            original,
            lambda _: "https://github.com/luceat-lux-vestra/Project-A",
        )

        self.assertIn(
            "[Project A](https://github.com/luceat-lux-vestra/Project-A)",
            updated,
        )
        self.assertIn(
            "<a href=\"https://github.com/luceat-lux-vestra/Project-A-old\">",
            updated,
        )
        self.assertIn("<img src=\"logo.svg\"", updated)

    def test_collect_repo_ids_rejects_unannotated_selected_heading(self) -> None:
        """Every managed GitHub heading must carry an adjacent repository-ID marker."""
        block = (
            "<!-- repo-id:100 -->\n"
            "### [Project A](https://github.com/luceat-lux-vestra/Project-A)\n"
            "### [Project B](https://github.com/luceat-lux-vestra/Project-B)\n"
        )
        with self.assertRaises(RuntimeError):
            MODULE.collect_repo_ids(block)

    def test_collect_repo_ids_rejects_duplicate_ids(self) -> None:
        """Duplicate repository IDs invalidate the Selected Work inventory."""
        block = (
            "<!-- repo-id:100 -->\n"
            "### [Project A](https://github.com/luceat-lux-vestra/Project-A)\n"
            "<!-- repo-id:100 -->\n"
            "### [Project B](https://github.com/luceat-lux-vestra/Project-B)\n"
        )
        with self.assertRaises(RuntimeError):
            MODULE.collect_repo_ids(block)

    def test_resolve_repo_url_rejects_owner_change(self) -> None:
        """A repository transfer to a different owner is not accepted as a rename."""
        transferred = {
            "owner": {"login": "someone-else"},
            "private": False,
            "html_url": "https://github.com/someone-else/Project-A",
        }
        with (
            mock.patch.object(MODULE, 'request_repo', return_value=transferred),
            self.assertRaises(RuntimeError),
        ):
            MODULE.resolve_repo_url(100)

    def test_resolve_repo_url_rejects_private_repository(self) -> None:
        """A formerly public repository resolving as private is rejected."""
        private = {
            "owner": {"login": "luceat-lux-vestra"},
            "private": True,
            "html_url": "https://github.com/luceat-lux-vestra/Project-A",
        }
        with (
            mock.patch.object(MODULE, 'request_repo', return_value=private),
            self.assertRaises(RuntimeError),
        ):
            MODULE.resolve_repo_url(100)

    def test_main_preserves_last_known_good_on_retryable_api_failure(self) -> None:
        """A temporary upstream failure preserves the last-known-good README in ordinary refresh mode."""
        original = sample_readme()
        with tempfile.TemporaryDirectory() as tmp:
            readme = Path(tmp) / "README.md"
            readme.write_text(original, encoding="utf-8")
            with (
                mock.patch.object(MODULE, "README_PATH", readme),
                mock.patch.object(MODULE, "STRICT_UPSTREAM", False),
                mock.patch.object(
                    MODULE,
                    "resolve_repo_url",
                    side_effect=MODULE.TemporaryGitHubError("temporary failure"),
                ),
            ):
                self.assertEqual(MODULE.main(), 0)
            self.assertEqual(readme.read_text(encoding="utf-8"), original)

    def test_main_propagates_retryable_api_failure_in_strict_mode(self) -> None:
        """Strict PR validation propagates a retryable upstream failure."""
        original = sample_readme()
        with tempfile.TemporaryDirectory() as tmp:
            readme = Path(tmp) / "README.md"
            readme.write_text(original, encoding="utf-8")
            with (
                mock.patch.object(MODULE, "README_PATH", readme),
                mock.patch.object(MODULE, "STRICT_UPSTREAM", True),
                mock.patch.object(
                    MODULE,
                    "resolve_repo_url",
                    side_effect=MODULE.TemporaryGitHubError("temporary failure"),
                ),
                self.assertRaises(MODULE.TemporaryGitHubError),
            ):
                MODULE.main()
            self.assertEqual(readme.read_text(encoding="utf-8"), original)

    def test_missing_markers_fail_instead_of_silently_succeeding(self) -> None:
        """Missing section markers fail explicitly instead of producing a successful no-op."""
        with self.assertRaises(RuntimeError):
            MODULE.update_selected_work("no markers here", lambda _: "unused")


if __name__ == "__main__":
    unittest.main()
