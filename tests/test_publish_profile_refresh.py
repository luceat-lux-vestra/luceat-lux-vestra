"""Verify the publication workflow, immutable PR guards, token isolation and Git receipts."""
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch, sentinel

from scripts import publish_profile_refresh as refresh
from scripts.github_metrics_snapshot import SNAPSHOT_PATH, MetricsSnapshot

SHA = "a" * 40
OTHER = "b" * 40
BRANCH = "automation/profile-refresh-41-1"
DUMMY_PAT = "github_pat_INERT_TEST_FIXTURE"
DUMMY_CLASSIC_PAT = "ghp_INERT_CLASSIC_FIXTURE"
NATIVE_TEST_CREDENTIAL = str(sentinel.native_auth)


def pr(number=25, branch="docs/profile", managed=False):
    """Construct a representative open-main PR receipt with explicit branch ownership."""
    return {
        "number": number, "state": "open", "title": refresh.TITLE if managed else "Human work",
        "user": {"login": refresh.OWNER if managed else "owner"},
        "body": refresh.MARKER if managed else "",
        "head": {"ref": branch, "repo": {"full_name": refresh.REPOSITORY}, "sha": SHA},
        "base": {"ref": "main"},
    }


class WorkflowContractTests(unittest.TestCase):
    """Check triggers and separation of preparation from publication."""
    def test_every_generated_path_triggers_pull_request_validation_not_recursive_push(self):
        """Generated paths trigger validation on pull requests, not recursive publication on main."""
        workflow = Path(".github/workflows/update-profile.yml").read_text()
        pull_request, push = workflow.split("  pull_request:\n", 1)[1].split("  push:\n", 1)
        for path in refresh.GENERATED:
            self.assertIn(f'      - "{path}"', pull_request)
            self.assertNotIn(f'      - "{path}"', push)
        self.assertIn("vars.PROFILE_REFRESH_PR_ENABLED == 'true'", push)
        self.assertIn("github.ref == 'refs/heads/main'", push)
        self.assertIn("pull-requests: read", push)
        self.assertNotIn("pull-requests: write", push)
        self.assertIn("PROFILE_REFRESH_PR_TOKEN: ${{ secrets.PROFILE_REFRESH_PR_TOKEN }}", push)
        generate, publication = workflow.split("- name: Generate and qualify substantive profile refresh", 1)[1].split("- name: Open ordinary refresh PR", 1)
        self.assertNotIn("PROFILE_REFRESH_PR_TOKEN", generate)
        self.assertIn("publish_profile_refresh.py prepare", generate)
        self.assertIn("steps.prepare.outputs.publish == 'true'", publication)
        self.assertIn("PROFILE_REFRESH_PR_TOKEN: ${{ secrets.PROFILE_REFRESH_PR_TOKEN }}", publication)
        self.assertIn("publish_profile_refresh.py publish", publication)


class PreflightTests(unittest.TestCase):
    """Exercise the live-inventory safety fences using deterministic provider fixtures."""
    @staticmethod
    def check(pulls, files, bases=(SHA, SHA)):
        """Evaluate the preflight guard against controlled PR and base snapshots."""
        with patch.object(refresh, "current_main", side_effect=bases), \
                patch.object(refresh, "paginated", return_value=iter(pulls)), \
                patch.object(refresh, "changed_pr_paths", side_effect=lambda p: files[p["number"]]), \
                contextlib.redirect_stdout(io.StringIO()):
            return refresh.preflight(SHA)

    def test_human_readme_overlap_defers(self):
        """An open human PR modifying README blocks an overlapping generated refresh."""
        self.assertFalse(self.check([pr()], {25: {"README.md"}}))

    def test_unrelated_pr_permits(self):
        """An unrelated open PR does not prevent publication."""
        self.assertTrue(self.check([pr()], {25: {".github/dependabot.yml"}}))

    def test_managed_pr_remains_immutable(self):
        """An existing managed PR must remain immutable pending review."""
        self.assertFalse(self.check([pr(branch=BRANCH, managed=True)], {25: {"README.md"}}))

    def test_reserved_branch_without_bot_marker_rejected(self):
        """An unmarked reserved branch cannot be treated as a managed PR."""
        with self.assertRaisesRegex(RuntimeError, "unverified ownership"):
            self.check([pr(branch=BRANCH)], {25: {"README.md"}})

    def test_confirmed_fork_reserved_looking_branch_is_human_with_overlap_check(self):
        """A similarly named fork branch is treated as human work and still checked for file overlap."""
        fork = pr(branch=BRANCH)
        fork["head"]["repo"]["full_name"] = "external/profile-fork"
        self.assertTrue(self.check([fork], {25: {"LICENSE"}}))
        self.assertFalse(self.check([fork], {25: {"README.md"}}))
        fork["head"]["repo"] = None
        with self.assertRaisesRegex(RuntimeError, "unknown repository ownership"):
            self.check([fork], {25: {"LICENSE"}})

    def test_pat_human_actor_requires_managed_marker_and_local_reserved_ref(self):
        """The expected PAT author must also provide the managed marker and local reserved branch."""
        managed = pr(branch=BRANCH, managed=True)
        self.assertTrue(refresh.pr_shape(managed))
        managed["user"]["login"] = refresh.BOT_NAME  # unproven legacy identity
        with self.assertRaisesRegex(RuntimeError, "unverified ownership"):
            refresh.pr_shape(managed)
        human = pr(branch="docs/profile")
        human["user"]["login"] = refresh.OWNER
        self.assertFalse(refresh.pr_shape(human))

    def test_missing_or_nonstring_reserved_owner_is_unverified(self):
        """Unknown or malformed reserved-branch ownership blocks automatic operations."""
        for login in (None, 42, {}):
            managed = pr(branch=BRANCH, managed=True)
            managed["user"]["login"] = login
            with self.subTest(login=login), self.assertRaisesRegex(RuntimeError, "unverified ownership"):
                refresh.pr_shape(managed)

    def test_managed_pr_with_unrelated_change_rejected(self):
        """A managed PR changing a path outside generated content is rejected."""
        with self.assertRaisesRegex(RuntimeError, "unexpected paths"):
            self.check([pr(branch=BRANCH, managed=True)], {25: {"LICENSE"}})

    def test_two_open_managed_prs_rejected(self):
        """Multiple managed PRs are ambiguous and block the refresh."""
        with self.assertRaisesRegex(RuntimeError, "Multiple managed"):
            self.check([pr(branch=BRANCH, managed=True), pr(26, "automation/profile-refresh-42-1", True)],
                       {25: {"README.md"}, 26: {"README.md"}})

    def test_main_advanced_before_or_during_guard(self):
        """Advancement of main before or during the inventory stops the refresh."""
        self.assertFalse(self.check([], {}, (OTHER,)))
        self.assertFalse(self.check([], {}, (SHA, OTHER)))

    def test_pagination_bounded_and_complete(self):
        """Pagination consumes the complete verified population and fails at an unproven limit."""
        with patch.object(refresh, "api", side_effect=[[{}] * 100, [{}]]) as api:
            self.assertEqual(len(list(refresh.paginated("repos/example/pulls?state=open"))), 101)
            self.assertTrue(api.call_args_list[1].args[0].endswith("&per_page=100&page=2"))
        with (
            patch.object(refresh, 'MAX_PAGES', 2),
            patch.object(refresh, 'api', return_value=[{}] * 100),
            self.assertRaisesRegex(RuntimeError, 'pagination limit'),
        ):
            list(refresh.paginated("repos/example/pulls"))

    def test_file_rename_source_overlap_and_head_drift(self):
        """Rename sources count as affected paths; head and inventory drift invalidate the receipt."""
        original = pr()
        detail = {**original, "changed_files": 1}
        with patch.object(refresh, "api", side_effect=[detail, detail]), \
                patch.object(refresh, "paginated", return_value=iter([{
                    "filename": "renamed.md", "previous_filename": "README.md", "status": "renamed",
                }])):
            self.assertEqual(refresh.changed_pr_paths(original), {"renamed.md", "README.md"})
        changed = {**detail, "head": {**detail["head"], "sha": OTHER}}
        with (
            patch.object(refresh, 'api', side_effect=[detail, changed]),
            patch.object(refresh, 'paginated', return_value=iter([{'filename': 'README.md', 'status': 'modified'}])),
            self.assertRaisesRegex(RuntimeError, 'changed during inspection'),
        ):
            refresh.changed_pr_paths(original)
        with (
            patch.object(refresh, 'api', side_effect=[detail, detail]),
            patch.object(refresh, 'paginated', return_value=iter([])),
            self.assertRaisesRegex(RuntimeError, 'changed during inspection'),
        ):
            refresh.changed_pr_paths(original)


def mock_gh_cli(test_case: unittest.TestCase) -> None:
    """Provide a deterministic CLI path to a test case and restore the resolver afterward."""
    resolver = patch.object(refresh.shutil, "which", return_value="/usr/bin/gh")
    resolver.start()
    test_case.addCleanup(resolver.stop)


class PatScopeTests(unittest.TestCase):
    """Verify that only the fixed GitHub identity and creation calls receive the PAT."""

    def setUp(self):
        """Keep identity and authorization tests independent of the installed CLI."""
        mock_gh_cli(self)

    def test_executable_path_rejects_relative_or_missing_command(self):
        """Reject relative PATH resolutions before a subprocess can receive credentials."""
        for candidate in (None, "local/gh", "./gh"):
            with (
                self.subTest(candidate=candidate),
                patch.object(refresh.shutil, "which", return_value=candidate),
                self.assertRaisesRegex(RuntimeError, "absolute executable"),
            ):
                refresh.executable_path("gh")
        with patch.object(refresh.shutil, "which", return_value="/usr/bin/gh"):
            self.assertEqual(refresh.executable_path("gh"), "/usr/bin/gh")

    def test_executable_resolution_rejects_checkout_local_path(self):
        """Reject an absolute executable selected from the checked-out source tree."""
        with (
            patch.object(refresh.shutil, "which", return_value=str(Path.cwd() / "fake-gh")),
            self.assertRaisesRegex(RuntimeError, "inside checkout"),
        ):
            refresh.executable_path("gh")

    def test_unqualified_branch_never_reaches_pr_creation_cli(self):
        """Reject option switches, shell syntax and invalid generated branch names before execution."""
        for branch in (
            "--help", "main", "automation/profile-refresh-1-2;echo unexpected",
            "automation/profile-refresh-1-2 --method DELETE", "automation/profile-refresh-1-2\n",
            "automation/profile-refresh-$(echo x)-2", "automation/profile-refresh-0-2",
        ):
            with (
                self.subTest(branch=branch),
                patch.object(refresh.subprocess, "check_output") as output,
                self.assertRaisesRegex(RuntimeError, "Invalid managed branch"),
            ):
                refresh.create_profile_pr(branch, DUMMY_PAT)
            output.assert_not_called()

    def test_runner_denies_unapproved_commands_before_subprocess(self):
        """The publication helpers reject arbitrary executables and unrelated Git operations."""
        with (
            patch.object(refresh.subprocess, "run") as run,
            patch.object(refresh.subprocess, "check_output") as output,
        ):
            for args in (("sh", "-c", "true"), ("git", "reset"), (refresh.sys.executable, "unexpected.py")):
                with self.subTest(args=args), self.assertRaises(RuntimeError):
                    refresh.run(*args)
            with self.assertRaises(RuntimeError):
                refresh.git("push", "origin")
            run.assert_not_called()
            output.assert_not_called()

    def test_inventory_uses_only_fixed_https_repository_routes(self):
        """Avoid CLI command parsing while inventory uses the ordinary native token."""
        path = f"repos/{refresh.REPOSITORY}/pulls?state=open&base=main&per_page=100&page=1"
        with (
            patch.object(refresh, "NATIVE_API_TOKEN", NATIVE_TEST_CREDENTIAL),
            patch.object(refresh, "github_json", return_value=[]) as fetch,
        ):
            self.assertEqual(refresh.api(path), [])
            fetch.assert_called_once_with("/" + path)
        with (
            patch.object(refresh, "github_json") as fetch,
            self.assertRaisesRegex(RuntimeError, "inventory path"),
        ):
            refresh.api("repos/other/project/pulls")
        fetch.assert_not_called()
        with (
            patch.object(refresh, "NATIVE_API_TOKEN", ""),
            patch.object(refresh, "github_json") as fetch,
            self.assertRaisesRegex(RuntimeError, "Native GitHub inventory token required"),
        ):
            refresh.api(path)
        fetch.assert_not_called()

    def test_pat_identity_fixed_host_login_only_and_no_native_fallback(self):
        """The owner check uses only the fixed GitHub host and the publication credential."""
        with (
            patch.dict(os.environ, {'GH_TOKEN': NATIVE_TEST_CREDENTIAL, 'GITHUB_TOKEN': NATIVE_TEST_CREDENTIAL, refresh.PAT_ENVIRONMENT_KEY: DUMMY_PAT, 'GH_DEBUG': 'api', 'GH_HOST': 'example.invalid'}),
            patch.object(refresh.subprocess, 'check_output', return_value=(refresh.OWNER.upper() + '\n').encode()) as call,
        ):
            refresh.verify_pat_owner(DUMMY_PAT)
            call.assert_called_once()
            self.assertEqual(call.call_args.args[0],
                             [refresh.executable_path("gh"), "api", "--hostname", "github.com", "user", "--jq", ".login"])
            env = call.call_args.kwargs["env"]
            self.assertEqual(env["GH_TOKEN"], DUMMY_PAT)
            for name in ("GITHUB_TOKEN", refresh.PAT_ENVIRONMENT_KEY, "GH_DEBUG", "GH_HOST"):
                self.assertNotIn(name, env)
            self.assertEqual(os.environ["GH_TOKEN"], NATIVE_TEST_CREDENTIAL)
        with (
            patch.object(refresh.subprocess, 'check_output', return_value=b'unrelated-owner\n'),
            self.assertRaisesRegex(RuntimeError, 'expected account'),
        ):
            refresh.verify_pat_owner(DUMMY_PAT)
        with patch.object(refresh.subprocess, "check_output") as call:
            for bad in ("", "ghp_", "github_pat_", "ghp_BAD TOKEN", "github_pat_BAD TOKEN", "unapproved_prefix"):
                with self.assertRaisesRegex(RuntimeError, "approved classic public_repo or fine-grained"):
                    refresh.verify_pat_owner(bad)
            call.assert_not_called()


    def test_classic_pat_uses_same_fixed_owner_and_separate_pr_environment(self):
        """Classic PAT identity and creation use the same isolated publication environment."""
        with patch.object(refresh.subprocess, "check_output", return_value=(refresh.OWNER + "\n").encode()) as identity:
            refresh.verify_pat_owner(DUMMY_CLASSIC_PAT)
            identity.assert_called_once()
            self.assertEqual(identity.call_args.kwargs["env"]["GH_TOKEN"], DUMMY_CLASSIC_PAT)
            self.assertNotIn(DUMMY_CLASSIC_PAT, identity.call_args.args[0])
        body = b'HTTP/2.0 201 Created\nContent-Type: application/json\r\n\r\n{"number":41}'
        with patch.object(refresh.subprocess, "check_output", return_value=body) as post:
            self.assertEqual(refresh.create_profile_pr(BRANCH, DUMMY_CLASSIC_PAT), {"number": 41})
            post.assert_called_once()
            self.assertEqual(post.call_args.kwargs["env"]["GH_TOKEN"], DUMMY_CLASSIC_PAT)
            self.assertNotIn(DUMMY_CLASSIC_PAT, post.call_args.args[0])


class PrCreationReceiptTests(unittest.TestCase):
    """Classify successful, explicitly rejected and uncertain HTTP receipts."""

    def setUp(self):
        """Keep receipt parsing tests independent of the installed CLI."""
        mock_gh_cli(self)

    @staticmethod
    def response(status, body=b"{}"):
        # Actual gh api --include format: status LF, headers CRLF.
        """Construct a GitHub CLI response with its actual mixed line endings."""
        return f"HTTP/2.0 {status} status\nContent-Type: application/json\r\n\r\n".encode() + body

    def test_post_exact_args_and_created_receipt(self):
        """The fixed POST arguments create a single qualified ordinary PR."""
        with patch.object(refresh.subprocess, "check_output", return_value=self.response(201, b'{"number":41}')) as post:
            self.assertEqual(refresh.create_profile_pr(BRANCH, DUMMY_PAT), {"number": 41})
            post.assert_called_once()
            argv = post.call_args.args[0]
            self.assertEqual(argv[:8], [refresh.executable_path("gh"), "api", "--hostname", "github.com", "--include", f"repos/{refresh.REPOSITORY}/pulls", "--method", "POST"])
            self.assertIn("base=main", argv)
            self.assertIn(f"head={BRANCH}", argv)
            self.assertIn(f"title={refresh.TITLE}", argv)
            self.assertEqual(post.call_args.kwargs["env"]["GH_TOKEN"], DUMMY_PAT)
            self.assertNotIn("GITHUB_TOKEN", post.call_args.kwargs["env"])
            self.assertNotIn(refresh.PAT_ENVIRONMENT_KEY, post.call_args.kwargs["env"])
            self.assertNotIn(DUMMY_PAT, argv)
            self.assertTrue(any(a.startswith(f"body={refresh.MARKER}\n") for a in argv))

    def test_mixed_gh_header_format_and_uniform_supported_controls(self):
        """Mixed CLI line endings and supported uniform controls parse consistently."""
        body = b'{"message":"rejected"}'
        for status_end, header_end in ((b"\n", b"\r\n"), (b"\r\n", b"\r\n"), (b"\n", b"\n")):
            data = b"HTTP/2.0 422 status" + status_end + b"Content-Type: application/json" + header_end + b"X-Other: valid" + header_end * 2 + body
            with self.subTest(status_end=status_end, header_end=header_end):
                self.assertEqual(refresh.http_response(data), (422, body))
                with (
                    patch.object(refresh.subprocess, 'check_output', side_effect=subprocess.CalledProcessError(1, 'gh', output=data)),
                    self.assertRaises(refresh.PrCreationRejected),
                ):
                    refresh.create_profile_pr(BRANCH, DUMMY_PAT)
        malformed = b"HTTP/2.0 422 status\nContent-Type: application/json\nX-Other: valid\r\n\r\n" + body
        with self.assertRaises(RuntimeError):
            refresh.http_response(malformed)

    def test_rejection_requires_valid_unique_json_content_type(self):
        """An HTTP rejection must have one valid JSON content type before cleanup is eligible."""
        for headers in (
            b"Content-Type: text/html",
            b"Malformed Header",
            b"",
            b"Content-Type: application/json\r\nContent-Type: text/html",
            b"Content-Type: application/json; invalid",
        ):
            data = b"HTTP/2.0 422 status\r\n" + (headers + b"\r\n" if headers else b"") + b'\r\n{"message":"rejected"}'
            with self.subTest(headers=headers), patch.object(
                refresh.subprocess, "check_output",
                side_effect=subprocess.CalledProcessError(1, "gh", output=data),
            ):
                with self.assertRaises(RuntimeError) as error:
                    refresh.create_profile_pr(BRANCH, DUMMY_PAT)
                self.assertNotIsInstance(error.exception, refresh.PrCreationRejected)
        for data in (
            b"HTTP/2.0 422 bad\x00reason\r\nContent-Type: application/json\r\n\r\n{\"message\":\"rejected\"}",
            b"HTTP/2.0 422 status\r\nContent-Type: application/json\r\nX-Test: bad\x00value\r\n\r\n{\"message\":\"rejected\"}",
        ):
            with patch.object(refresh.subprocess, "check_output",
                              side_effect=subprocess.CalledProcessError(1, "gh", output=data)):
                with self.assertRaises(RuntimeError) as error:
                    refresh.create_profile_pr(BRANCH, DUMMY_PAT)
                self.assertNotIsInstance(error.exception, refresh.PrCreationRejected)
        for media in (b"application/json", b"application/json; charset=utf-8"):
            data = b"HTTP/2.0 403 status\r\nContent-Type: " + media + b'\r\n\r\n{"message":"rejected"}'
            with (
                patch.object(refresh.subprocess, 'check_output', side_effect=subprocess.CalledProcessError(1, 'gh', output=data)),
                self.assertRaises(refresh.PrCreationRejected),
            ):
                refresh.create_profile_pr(BRANCH, DUMMY_PAT)

    def test_nonstandard_and_ambiguous_json_rejection_is_uncertain(self):
        """Ambiguous or nonstandard JSON never establishes an explicit creation rejection."""
        for body in (
            b'{"message":"rejected","extra":NaN}',
            b'{"message":"first","message":"rejected"}',
            '{"message":"rejected"}'.encode("utf-16"),
            b'{"message":"rejected\xff"}',
        ):
            with self.subTest(body=body), patch.object(
                refresh.subprocess, "check_output",
                side_effect=subprocess.CalledProcessError(1, "gh", output=self.response(422, body)),
            ):
                with self.assertRaises(RuntimeError) as error:
                    refresh.create_profile_pr(BRANCH, DUMMY_PAT)
                self.assertNotIsInstance(error.exception, refresh.PrCreationRejected)

    def test_only_explicit_documented_rejection_permits_cleanup(self):
        """Only documented explicit creation rejection authorizes exact orphan reconciliation."""
        for status in (403, 422):
            with (
                self.subTest(status=status),
                patch.object(refresh.subprocess, 'check_output', side_effect=subprocess.CalledProcessError(1, 'gh', output=self.response(status, b'{"message":"rejected"}'))),
                self.assertRaises(refresh.PrCreationRejected),
            ):
                refresh.create_profile_pr(BRANCH, DUMMY_PAT)
        for data in (b"", b"HTTP/2.0 422", self.response(500), self.response(201), self.response(422), self.response(403, b"not json")):
            with self.subTest(data=data), patch.object(
                refresh.subprocess, "check_output",
                side_effect=subprocess.CalledProcessError(1, "gh", output=data),
            ):
                with self.assertRaises(RuntimeError) as error:
                    refresh.create_profile_pr(BRANCH, DUMMY_PAT)
                self.assertNotIsInstance(error.exception, refresh.PrCreationRejected)


class LocalGitTests(unittest.TestCase):
    """Exercise real Git staging, commit and remote ref operations in disposable repositories."""
    def setUp(self):
        """Create a disposable local repository and bare remote for publication tests."""
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.previous = Path.cwd()
        self.addCleanup(os.chdir, self.previous)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        os.chdir(self.repo)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "test@example.invalid")
        self.readme = "\n".join(
            ["Unmanaged intro"] + [
                f"<!-- {s}:START -->\nold\n<!-- {s}:END -->" for s in refresh.SECTIONS
            ] + ["Unmanaged end", ""]
        )
        Path("README.md").write_text(self.readme)
        Path("assets").mkdir()
        self.today = datetime.now(UTC).date()
        start = self.today - timedelta(days=364)
        days = tuple(((start + timedelta(days=i)).isoformat(), 1 if i == 10 else 0) for i in range(365))
        self.snapshot = MetricsSnapshot(20, 74, 100, 50, 1, start.isoformat(), self.today.isoformat(), days, 0, (), 96, 4)
        self.write_snapshot(self.snapshot)
        Path("unrelated.txt").write_text("preserve")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    @staticmethod
    def write_snapshot(snapshot):
        """Create the actual coherent generated fixture, not mocked SVG fragments."""
        Path(SNAPSHOT_PATH).write_bytes(snapshot.canonical_bytes())
        for path, data in refresh._snapshot_files(snapshot).items():
            Path(path).write_bytes(data)

    @staticmethod
    def git(*args):
        """Run a local fixture Git command and return its text output."""
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL)

    def test_unchanged_empty(self):
        """No generated changes means there is nothing to publish."""
        self.assertEqual(refresh.changed_generated_files(), [])

    def test_generated_only_and_outside_readme_rejected(self):
        """Changes must affect only generated assets and managed README regions."""
        Path("README.md").write_text(self.readme.replace("old", "new"))
        Path("assets/github-stats-light.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><g/></svg>')
        self.assertEqual(refresh.changed_generated_files(), ["README.md", "assets/github-stats-light.svg"])
        Path("README.md").write_text(self.readme.replace("Unmanaged intro", "changed"))
        with self.assertRaisesRegex(RuntimeError, "Unmanaged README"):
            refresh.changed_generated_files()

    def test_duplicate_or_nested_later_markers_are_not_hidden_by_earlier_removal(self):
        """Repeated or nested markers are detected even when an earlier region is valid."""
        original = self.readme.encode()
        duplicate = original.replace(b"<!-- SELECTED-WORK:START -->",
                                     b"<!-- SELECTED-WORK:START -->\n<!-- LATEST-WRITING:START -->")
        with self.assertRaisesRegex(RuntimeError, "Ambiguous README"):
            refresh.readme_skeleton(duplicate)
        nested = original.replace(b"<!-- LATEST-WRITING:START -->", b"").replace(b"<!-- LATEST-WRITING:END -->", b"")
        nested = nested.replace(b"<!-- SELECTED-WORK:START -->",
                                b"<!-- SELECTED-WORK:START -->\n<!-- LATEST-WRITING:START -->")
        nested = nested.replace(b"<!-- SELECTED-WORK:END -->",
                                b"<!-- LATEST-WRITING:END -->\n<!-- SELECTED-WORK:END -->")
        with self.assertRaisesRegex(RuntimeError, "Reordered README"):
            refresh.readme_skeleton(nested)

    def test_ambiguous_markers_untracked_mode_deletion_and_bad_svg(self):
        """Ambiguous markers, untracked files, mode changes, deletion and malformed SVG are rejected."""
        Path("README.md").write_text(self.readme + "<!-- SELECTED-WORK:START -->")
        with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
            refresh.changed_generated_files()
        Path("README.md").write_text(self.readme)
        Path("new.txt").write_text("unexpected")
        with self.assertRaisesRegex(RuntimeError, "change type"):
            refresh.changed_generated_files()
        Path("new.txt").unlink()
        Path("unrelated.txt").chmod(0o755)
        with self.assertRaisesRegex(RuntimeError, "mode or type"):
            refresh.changed_generated_files()
        Path("unrelated.txt").chmod(0o644)
        Path("assets/github-stats-light.svg").write_text("<html/>")
        with self.assertRaisesRegex(RuntimeError, "Invalid SVG"):
            refresh.changed_generated_files()
        Path("assets/github-stats-light.svg").unlink()
        with self.assertRaisesRegex(RuntimeError, "Unexpected"):
            refresh.changed_generated_files()

    def test_readme_markers_always_verified_even_if_only_svg_changes_or_noop(self):
        """README markers remain mandatory on assets-only updates and no-op runs."""
        malformed = self.readme.replace("<!-- LATEST-WRITING:START -->", "")
        Path("README.md").write_text(malformed)
        self.git("add", "README.md")
        self.git("commit", "-qm", "malformed baseline")
        with self.assertRaisesRegex(RuntimeError, "Ambiguous README"):
            refresh.changed_generated_files()
        Path("assets/github-stats-light.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><g/></svg>')
        with self.assertRaisesRegex(RuntimeError, "Ambiguous README"):
            refresh.changed_generated_files()

    def test_generated_svg_parser_requires_bounded_utf8_without_dtd(self):
        """Locally generated SVG must be bounded UTF-8 without DTDs."""
        path = Path("assets/github-stats-light.svg")
        path.write_text('<!DOCTYPE svg><svg xmlns="http://www.w3.org/2000/svg"/>')
        with self.assertRaisesRegex(RuntimeError, "Unexpected XML declaration"):
            refresh.changed_generated_files()
        path.write_bytes(b"x" * (refresh.MAX_SVG_BYTES + 1))
        with self.assertRaisesRegex(RuntimeError, "size limit"):
            refresh.changed_generated_files()
        path.write_bytes(b"\xff")
        with self.assertRaises(UnicodeDecodeError):
            refresh.changed_generated_files()
        path.write_text('<svg xmlns="http://www.w3.org/2000/svg"><g/></svg>')
        self.assertEqual(refresh.changed_generated_files(), [str(path)])

    def test_real_new_branch_push_only_and_pr_creation(self):
        """Real local Git creates and pushes exactly one new branch and invokes one PR creation."""
        bare = self.root / "remote.git"
        self.git("init", "-q", "--bare", str(bare))
        self.git("remote", "add", "origin", str(bare))
        self.git("push", "-q", "origin", "main")
        Path("README.md").write_text(self.readme.replace("old", "new"))

        def create_pr(branch, token):
            """Capture the publication call and inspect the already pushed fixture ref."""
            self.assertEqual(branch, BRANCH)
            self.assertEqual(token, DUMMY_PAT)
            data = pr(branch=BRANCH, managed=True)
            data["head"]["sha"] = self.git("rev-parse", "HEAD").strip()
            return data

        with patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "create_profile_pr", side_effect=create_pr) as post:
            refresh.publish(self.base, refresh.changed_generated_files(), BRANCH, DUMMY_PAT,
                            refresh.generated_digest(self.base, refresh.changed_generated_files()))
            post.assert_called_once_with(BRANCH, DUMMY_PAT)
        candidate = self.git("rev-parse", "HEAD").strip()
        self.assertNotEqual(candidate, self.base)
        main = self.git("--git-dir", str(bare), "rev-parse", "refs/heads/main").strip()
        managed = self.git("--git-dir", str(bare), "rev-parse", f"refs/heads/{BRANCH}").strip()
        self.assertEqual(main, self.base)
        self.assertEqual(managed, candidate)
        self.assertEqual(self.git("diff", "--name-only", self.base, candidate).strip(), "README.md")
        # A different candidate cannot reuse the existing ref even when it is
        # a descendant and a normal push would fast-forward the remote.
        Path("README.md").write_text(self.readme.replace("old", "later"))
        self.git("add", "README.md")
        self.git("commit", "-qm", "second")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("push", f"--force-with-lease=refs/heads/{BRANCH}:", "origin", f"HEAD:refs/heads/{BRANCH}")
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", f"refs/heads/{BRANCH}").strip(), candidate)

    def test_confirmed_rejected_post_only_deletes_unchanged_orphan(self):
        """Explicit creation rejection allows deletion only of the unchanged confirmed orphan."""
        bare = self.root / "remote.git"
        self.git("init", "-q", "--bare", str(bare))
        self.git("remote", "add", "origin", str(bare))
        self.git("push", "-q", "origin", "main")
        # Preserve an unrelated human branch across the cleanup.
        self.git("push", "-q", "origin", "main:refs/heads/human-work")
        Path("README.md").write_text(self.readme.replace("old", "new"))
        with patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "create_profile_pr", side_effect=refresh.PrCreationRejected("HTTP 422")) as post, \
                patch.object(refresh, "paginated", return_value=iter([])) as lookup:
            with self.assertRaises(refresh.PrCreationRejected):
                refresh.publish(self.base, refresh.changed_generated_files(), BRANCH, DUMMY_PAT,
                            refresh.generated_digest(self.base, refresh.changed_generated_files()))
            post.assert_called_once_with(BRANCH, DUMMY_PAT)
            lookup.assert_called_once()
            query = lookup.call_args.args[0]
            self.assertIn("state=all", query)
            self.assertIn("head=luceat-lux-vestra%3A" + BRANCH.replace("/", "%2F"), query)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", "refs/heads/main").strip(), self.base)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", "refs/heads/human-work").strip(), self.base)
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("--git-dir", str(bare), "rev-parse", f"refs/heads/{BRANCH}")

    def test_uncertain_post_or_any_pr_or_ref_change_preserves_branch(self):
        """Uncertain creation and any PR or ref drift preserve the remote branch."""
        bare = self.root / "remote.git"
        self.git("init", "-q", "--bare", str(bare))
        self.git("remote", "add", "origin", str(bare))
        self.git("push", "-q", "origin", "main")
        Path("README.md").write_text(self.readme.replace("old", "new"))
        with patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "create_profile_pr", side_effect=RuntimeError("uncertain transport")), \
                patch.object(refresh, "paginated") as lookup:
            with self.assertRaisesRegex(RuntimeError, "uncertain"):
                refresh.publish(self.base, refresh.changed_generated_files(), BRANCH, DUMMY_PAT,
                            refresh.generated_digest(self.base, refresh.changed_generated_files()))
            lookup.assert_not_called()
        original = self.git("rev-parse", "HEAD").strip()
        ref = f"refs/heads/{BRANCH}"
        with patch.object(refresh, "paginated", return_value=iter([{"state": "closed"}])):
            refresh.cleanup_rejected_branch(BRANCH, original)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", ref).strip(), original)
        with (
            patch.object(refresh, 'paginated', side_effect=RuntimeError('incomplete')),
            self.assertRaisesRegex(RuntimeError, 'incomplete'),
        ):
            refresh.cleanup_rejected_branch(BRANCH, original)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", ref).strip(), original)
        Path("README.md").write_text(self.readme.replace("old", "later"))
        self.git("add", "README.md")
        self.git("commit", "-qm", "ref advanced externally")
        moved = self.git("rev-parse", "HEAD").strip()
        self.git("push", "-q", "origin", f"HEAD:{ref}")
        with (
            patch.object(refresh, 'paginated', return_value=iter([])),
            self.assertRaises(subprocess.CalledProcessError),
        ):
            refresh.cleanup_rejected_branch(BRANCH, original)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", ref).strip(), moved)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", "refs/heads/main").strip(), self.base)

    def step_env(self):
        """Construct the trusted workflow event environment for the fixture."""
        return {"GITHUB_REPOSITORY": refresh.REPOSITORY, "GITHUB_REF": refresh.BASE_REF,
                "GITHUB_SHA": self.base, "GITHUB_RUN_ID": "41", "GITHUB_RUN_ATTEMPT": "1",
                "GH_TOKEN": NATIVE_TEST_CREDENTIAL, "GITHUB_TOKEN": NATIVE_TEST_CREDENTIAL,
                "GITHUB_OUTPUT": str(self.root / "prepare-output")}

    def check_native(self, *_args):
        """Assert that ordinary subprocesses do not inherit the publication credential."""
        self.assertNotIn(refresh.PAT_ENVIRONMENT_KEY, os.environ)
        self.assertEqual(os.environ["GH_TOKEN"], NATIVE_TEST_CREDENTIAL)
        self.assertEqual(os.environ["GITHUB_TOKEN"], NATIVE_TEST_CREDENTIAL)

    def prepare_digest(self, generator):
        """Qualify the prepared fixture and return its generation digest."""
        with patch.dict(os.environ, self.step_env()), patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "run", side_effect=generator) as commands, \
                patch.object(refresh, "verify_pat_owner") as identity, patch.object(refresh, "publish") as publish:
            refresh.prepare()
            self.assertEqual(commands.call_count, 3)
            identity.assert_not_called()
            publish.assert_not_called()
        output = dict(line.split("=", 1) for line in (self.root / "prepare-output").read_text().splitlines())
        self.assertEqual(output["publish"], "true")
        self.assertRegex(output["digest"], r"^[0-9a-f]{64}$")
        return output["digest"]

    def test_prepare_rejects_pat_environment_before_any_child(self):
        """Preparation fails before launching a child if the publication credential is present."""
        env = {**self.step_env(), refresh.PAT_ENVIRONMENT_KEY: DUMMY_PAT}
        with patch.dict(os.environ, env), patch.object(refresh, "git") as git, patch.object(refresh, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "must not be present"):
                refresh.prepare()
            git.assert_not_called()
            run.assert_not_called()

    def test_publication_only_secret_removed_and_wrong_owner_never_publishes(self):
        """Publication strips the credential from ordinary child environments and rejects a wrong owner."""
        def generator(*args):
            """Simulate the generator while checking its environment and controlled output."""
            self.check_native()
            if args[-1] == "scripts/update_profile.py":
                Path("README.md").write_text(self.readme.replace("old", "genuine content"))
        digest = self.prepare_digest(generator)
        env = {**self.step_env(), refresh.PAT_ENVIRONMENT_KEY: DUMMY_PAT, refresh.PREPARED_DIGEST: digest}
        def guard(*_args):
            """Simulate preflight during the publication-only step."""
            self.check_native()
            return True
        with patch.dict(os.environ, env), patch.object(refresh, "preflight", side_effect=guard), \
                patch.object(refresh, "run") as run, \
                patch.object(refresh, "verify_pat_owner", side_effect=RuntimeError("wrong owner")) as identity, \
                patch.object(refresh, "publish") as publish:
            with self.assertRaisesRegex(RuntimeError, "wrong owner"):
                refresh.publish_prepared()
            run.assert_not_called()  # no generators during publication
            identity.assert_called_once_with(DUMMY_PAT)
            publish.assert_not_called()
        with patch.dict(os.environ, env), patch.object(refresh, "preflight", side_effect=guard), \
                patch.object(refresh, "run") as run, patch.object(refresh, "verify_pat_owner") as identity, \
                patch.object(refresh, "publish") as publish:
            refresh.publish_prepared()
            run.assert_not_called()
            identity.assert_called_once_with(DUMMY_PAT)
            publish.assert_called_once_with(self.base, ["README.md"], BRANCH, DUMMY_PAT, digest)

    def test_self_generated_metrics_only_no_publication_even_when_stats_change(self):
        """Own PR/count/date churn never causes the next refresh PR."""
        day = self.today.isoformat()
        own = replace(self.snapshot, public_prs=101, contributions=2,
                      days=tuple((d, n + (d == day)) for d, n in self.snapshot.days),
                      managed_refreshes=1, managed_days=(day,))

        def self_metric_change(*args):
            self.check_native()
            if args[-1] == "scripts/render_github_overview.py":
                self.write_snapshot(own)

        with patch.dict(os.environ, self.step_env()), patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "run", side_effect=self_metric_change), \
                patch.object(refresh, "verify_pat_owner") as identity, patch.object(refresh, "publish") as publish:
            refresh.prepare()
            identity.assert_not_called()
            publish.assert_not_called()
        self.assertEqual((self.root / "prepare-output").read_text(), "publish=false\n")
        self.assertNotIn("README.md", refresh.changed_generated_files())
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.base)
        with self.assertRaisesRegex(RuntimeError, "qualified"):
            refresh.publish(self.base, refresh.changed_generated_files(), BRANCH, DUMMY_CLASSIC_PAT, "a" * 64)

    def test_substantive_readme_change_carries_stats_snapshot_in_same_pr(self):
        """A real managed README change publishes the corresponding coherent metrics."""
        def substantive_and_stats(*args):
            self.check_native()
            if args[-1] == "scripts/update_profile.py":
                Path("README.md").write_text(self.readme.replace("old", "genuine article update"))
            if args[-1] == "scripts/render_github_overview.py":
                self.write_snapshot(replace(self.snapshot, stars=76))

        digest = self.prepare_digest(substantive_and_stats)
        paths = refresh.changed_generated_files()
        self.assertIn("README.md", paths)
        self.assertIn(SNAPSHOT_PATH, paths)
        env = {**self.step_env(), refresh.PAT_ENVIRONMENT_KEY: DUMMY_CLASSIC_PAT, refresh.PREPARED_DIGEST: digest}
        with patch.dict(os.environ, env), patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "verify_pat_owner") as identity, patch.object(refresh, "publish") as publish:
            refresh.publish_prepared()
            identity.assert_called_once_with(DUMMY_CLASSIC_PAT)
            publish.assert_called_once_with(self.base, paths, BRANCH, DUMMY_CLASSIC_PAT, digest)

    def test_star_only_and_repo_only_changes_qualify_without_readme(self):
        for candidate in (replace(self.snapshot, stars=76), replace(self.snapshot, repos=21), replace(self.snapshot, stars=73)):
            with self.subTest(candidate=candidate):
                self.write_snapshot(candidate)
                paths = refresh.changed_generated_files()
                self.assertNotIn("README.md", paths)
                self.assertIn(SNAPSHOT_PATH, paths)
                self.assertEqual(refresh.publication_reason(self.base, paths), "owned public repository/star change")

    def test_real_stats_only_branch_push_and_next_self_count_do_not_open_again(self):
        bare = self.root / "remote.git"
        self.git("init", "-q", "--bare", str(bare))
        self.git("remote", "add", "origin", str(bare))
        self.git("push", "-q", "origin", "main")
        current = replace(self.snapshot, stars=76)
        def generator(*args):
            self.check_native()
            if args[-1] == "scripts/render_github_overview.py":
                self.write_snapshot(current)
        digest = self.prepare_digest(generator)
        paths = refresh.changed_generated_files()
        self.assertNotIn("README.md", paths)
        def create_pr(branch, token):
            self.assertEqual(token, DUMMY_PAT)
            receipt = pr(branch=branch, managed=True)
            receipt["head"]["sha"] = self.git("rev-parse", "HEAD").strip()
            return receipt
        with patch.dict(os.environ, {**self.step_env(), refresh.PAT_ENVIRONMENT_KEY: DUMMY_PAT, refresh.PREPARED_DIGEST: digest}), \
                patch.object(refresh, "preflight", return_value=True), patch.object(refresh, "verify_pat_owner"), \
                patch.object(refresh, "create_profile_pr", side_effect=create_pr) as post:
            refresh.publish_prepared()
            post.assert_called_once_with(BRANCH, DUMMY_PAT)
        head = self.git("rev-parse", "HEAD").strip()
        self.assertEqual(self.git("diff", "--name-only", self.base, head).splitlines(), paths)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", "refs/heads/main").strip(), self.base)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", f"refs/heads/{BRANCH}").strip(), head)
        self.assertEqual(Path("README.md").read_text(), self.readme)
        # Model the ordinary protected merge having published this exact snapshot.
        self.git("switch", "main")
        self.git("merge", "--ff-only", head)
        base = self.git("rev-parse", "HEAD").strip()
        day = self.today.isoformat()
        own = replace(current, public_prs=current.public_prs+1, managed_refreshes=1, managed_days=(day,),
                      contributions=current.contributions+1, days=tuple((d,n+(d==day)) for d,n in current.days))
        self.write_snapshot(own)
        self.assertIsNone(refresh.publication_reason(base, refresh.changed_generated_files()))
        self.assertFalse(refresh._independent_periodic_change(current, own))

    def test_weekly_after_protected_publication_age_not_generation_date(self):
        # Simulate a snapshot generated 10 days earlier but merged today. Only
        # the actual protected-main history, not its historical SVG date, gates cadence.
        old_end = self.today-timedelta(days=10)
        old_start = old_end-timedelta(days=364)
        days = tuple(((old_start+timedelta(days=i)).isoformat(), 0) for i in range(365))
        stale = MetricsSnapshot(20,74,100,50,0,old_start.isoformat(),old_end.isoformat(),days,0,(),96,4)
        self.write_snapshot(stale);self.git("add", "assets");self.git("commit", "-qm", "late snapshot merge")
        base = self.git("rev-parse", "HEAD").strip()
        independent = replace(self.snapshot, public_prs=102, outside_profile_prs=97, managed_refreshes=1, managed_days=(old_end.isoformat(),))
        self.write_snapshot(independent)
        paths = refresh.changed_generated_files()
        self.assertIsNone(refresh.publication_reason(base, paths))
        with patch.object(refresh, "_published_snapshot_day", return_value=self.today-timedelta(days=7)):
            self.assertEqual(refresh.publication_reason(base, paths), "independent periodic metrics change")

    def test_weekly_real_main_history_admits_independent_change_only(self):
        end = self.today-timedelta(days=8); start=end-timedelta(days=364)
        days=tuple(((start+timedelta(days=i)).isoformat(),0) for i in range(365))
        old=MetricsSnapshot(20,74,100,50,0,start.isoformat(),end.isoformat(),days,0,(),96,4)
        self.write_snapshot(old);self.git("add","assets")
        # Real local Git history with a qualifying older main snapshot commit.
        stamp=end.isoformat()+"T12:00:00+00:00"
        with patch.dict(os.environ,{"GIT_AUTHOR_DATE":stamp,"GIT_COMMITTER_DATE":stamp}):
            self.git("commit","-qm","older protected snapshot")
        base=self.git("rev-parse","HEAD").strip()
        self.assertEqual(refresh._published_snapshot_day(base),end)
        shifted=replace(old,start=(self.today-timedelta(days=364)).isoformat(),end=self.today.isoformat(),
                        days=tuple(((self.today-timedelta(days=364-i)).isoformat(),0) for i in range(365)))
        self.write_snapshot(shifted)
        self.assertIsNone(refresh.publication_reason(base,refresh.changed_generated_files()))
        own=replace(shifted,public_prs=101,managed_refreshes=1,managed_days=(self.today.isoformat(),),
                    contributions=1,days=shifted.days[:-1]+((self.today.isoformat(),1),))
        self.write_snapshot(own)
        self.assertIsNone(refresh.publication_reason(base,refresh.changed_generated_files()))
        self.write_snapshot(replace(own,public_prs=102,manual_profile_prs=5))
        self.assertEqual(refresh.publication_reason(base,refresh.changed_generated_files()),"independent periodic metrics change")

    def test_weekly_managed_calendar_utc_offsets_do_not_qualify(self):
        """UTC-adjacent calendar counts alone cannot start another managed refresh."""
        end = self.today - timedelta(days=8)
        start = end - timedelta(days=364)
        old = replace(self.snapshot, start=start.isoformat(), end=end.isoformat(), contributions=0,
                      days=tuple(((start+timedelta(days=i)).isoformat(), 0) for i in range(365)))
        self.write_snapshot(old)
        self.git("add", "assets")
        stamp = end.isoformat()+"T12:00:00+00:00"
        with patch.dict(os.environ, {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}):
            self.git("commit", "-qm", "older managed publication")
        base = self.git("rev-parse", "HEAD").strip()
        managed = self.today - timedelta(days=3)
        cases = (("05:00:00+09:00", 1), ("18:00:00-07:00", -1))
        for clock, shift in cases:
            with self.subTest(offset=clock, shift=shift):
                event = datetime.fromisoformat((managed+timedelta(days=shift)).isoformat()+"T"+clock)
                self.assertEqual(event.astimezone(UTC).date(), managed)
                self.assertEqual(event.date(), managed+timedelta(days=shift))
                contribution_day = event.date().isoformat()
                current = replace(self.snapshot, public_prs=101, managed_refreshes=1,
                                  managed_days=(managed.isoformat(),), contributions=1,
                                  days=tuple((day, int(day==contribution_day)) for day, _ in self.snapshot.days))
                self.write_snapshot(current)
                paths = refresh.changed_generated_files()
                self.assertIn(SNAPSHOT_PATH, paths)
                self.assertEqual(current.contributions, 1)  # published totals are not filtered
                self.assertIsNone(refresh.publication_reason(base, paths))
                # At an ambiguous date, an independently confirmed manual PR,
                # outside PR or issue still qualifies; stars/repositories do too.
                for field, value in (("manual_profile_prs", 5), ("outside_profile_prs", 97), ("public_issues", 51)):
                    independent = replace(current, public_prs=102, **{field: value})
                    self.write_snapshot(independent)
                    self.assertEqual(refresh.publication_reason(base, refresh.changed_generated_files()),
                                     "independent periodic metrics change")
                self.write_snapshot(replace(current, stars=76))
                self.assertEqual(refresh.publication_reason(base, refresh.changed_generated_files()),
                                 "owned public repository/star change")
                # The first non-ambiguous date in each direction still qualifies.
                farther = (managed+timedelta(days=2*shift)).isoformat()
                independent = replace(current, contributions=2,
                                      days=tuple((day, n+int(day==farther)) for day, n in current.days))
                self.write_snapshot(independent)
                self.assertEqual(refresh.publication_reason(base, refresh.changed_generated_files()),
                                 "independent periodic metrics change")

    def test_prior_managed_adjacent_expiry_remains_ambiguous(self):
        """Compare the union of prior/current lifecycle history, including nonzero expiry."""
        managed = date.fromisoformat(self.snapshot.start)
        expired = managed - timedelta(days=1)
        old = replace(self.snapshot, start=expired.isoformat(),
                      end=(self.today-timedelta(days=1)).isoformat(),
                      managed_refreshes=1, managed_days=(managed.isoformat(),),
                      contributions=1, days=((expired.isoformat(),1),)+
                      tuple((day, 0) for day, _ in self.snapshot.days[:-1])).validated()
        current = replace(self.snapshot, contributions=0, managed_refreshes=1,
                          managed_days=(managed.isoformat(),),
                          days=tuple((day, 0) for day, _ in self.snapshot.days)).validated()
        self.assertFalse(refresh._independent_periodic_change(old, current))
        # The predicate also includes earlier evidence, not just the new dates.
        self.assertFalse(refresh._independent_periodic_change(
            old, replace(current, managed_refreshes=0, managed_days=())))
        # Ordinal comparisons must not overflow on valid extreme calendar boundaries.
        ranges = ((date.min, date.min+timedelta(days=364)), (date.max-timedelta(days=364), date.max))
        for start, end in ranges:
            with self.subTest(start=start, end=end):
                boundary = start if start == date.min else end
                stable = replace(current, start=start.isoformat(), end=end.isoformat(),
                                 days=tuple(((start+timedelta(days=i)).isoformat(),0) for i in range(365)),
                                 managed_days=(boundary.isoformat(),)).validated()
                self.assertFalse(refresh._independent_periodic_change(stable, stable))

    def test_periodic_only_independent_activity_and_no_timestamp_churn(self):
        day = self.today.isoformat()
        own = replace(self.snapshot, public_prs=101, managed_refreshes=1, managed_days=(day,), contributions=2,
                      days=tuple((d,n+(d==day)) for d,n in self.snapshot.days))
        self.assertFalse(refresh._independent_periodic_change(self.snapshot, own))
        self.assertFalse(refresh._independent_periodic_change(self.snapshot, replace(own, public_prs=100))) # search lag
        self.assertFalse(refresh._independent_periodic_change(self.snapshot, replace(own, public_prs=103))) # delayed historical indexing
        self.assertFalse(refresh._independent_periodic_change(self.snapshot, replace(own, public_prs=99))) # index drops historical managed PR
        self.assertTrue(refresh._independent_periodic_change(self.snapshot, replace(own, public_prs=102, manual_profile_prs=5)))
        self.assertTrue(refresh._independent_periodic_change(self.snapshot, replace(own, public_prs=102, outside_profile_prs=97)))
        self.assertTrue(refresh._independent_periodic_change(self.snapshot, replace(own, public_issues=51)))
        day2 = (self.today-timedelta(days=2)).isoformat()
        real = replace(own, contributions=3, days=tuple((d,n+(d==day2)) for d,n in own.days))
        self.assertTrue(refresh._independent_periodic_change(self.snapshot, real))
        shifted = replace(self.snapshot, start=(date.fromisoformat(self.snapshot.start)+timedelta(days=1)).isoformat(),
                          end=(self.today+timedelta(days=1)).isoformat(),
                          days=self.snapshot.days[1:]+(((self.today+timedelta(days=1)).isoformat(),0),))
        self.assertFalse(refresh._independent_periodic_change(self.snapshot, shifted))

    def test_unknown_historical_pr_baseline_becomes_known_after_real_star_change(self):
        historical=replace(self.snapshot,managed_refreshes=None,managed_days=(),outside_profile_prs=None,manual_profile_prs=None)
        self.write_snapshot(historical)
        self.git("add","assets");self.git("commit","-qm","historical migration snapshot")
        base=self.git("rev-parse","HEAD").strip()
        day=self.today.isoformat()
        current=replace(self.snapshot,public_prs=101,managed_refreshes=1,managed_days=(day,))
        # Unknown historical independent counts cannot prove a raw PR change.
        self.assertFalse(refresh._independent_periodic_change(historical,current))
        self.write_snapshot(current)
        self.assertIsNone(refresh.publication_reason(base,refresh.changed_generated_files()))
        current=replace(current,stars=76)
        self.write_snapshot(current)
        self.assertEqual(refresh.publication_reason(base,refresh.changed_generated_files()),"owned public repository/star change")
        # The truthful new snapshot establishes both independent populations.
        # An outside PR on the same managed day now qualifies even if the raw
        # index total and calendar have not caught up.
        self.assertTrue(refresh._independent_periodic_change(current,replace(current,outside_profile_prs=97)))
        self.assertTrue(refresh._independent_periodic_change(current,replace(current,manual_profile_prs=5)))
        self.assertFalse(refresh._independent_periodic_change(current,replace(current,public_prs=102)))

    def test_nonzero_rolling_expiry_is_substantive_but_managed_expiry_is_ambiguous(self):
        end=self.today-timedelta(days=8);start=end-timedelta(days=364)
        old_days=tuple(((start+timedelta(days=i)).isoformat(),1 if i==0 else 0) for i in range(365))
        old=replace(self.snapshot,start=start.isoformat(),end=end.isoformat(),days=old_days)
        self.write_snapshot(old);self.git("add","assets")
        stamp=end.isoformat()+"T12:00:00+00:00"
        with patch.dict(os.environ,{"GIT_AUTHOR_DATE":stamp,"GIT_COMMITTER_DATE":stamp}):
            self.git("commit","-qm","older activity snapshot")
        base=self.git("rev-parse","HEAD").strip()
        today_days=tuple((d,0) for d,_ in self.snapshot.days)
        current=replace(self.snapshot,contributions=0,days=today_days)
        self.write_snapshot(current)
        self.assertEqual(refresh.publication_reason(base,refresh.changed_generated_files()),"independent periodic metrics change")
        zero_old=replace(old,contributions=0,days=tuple((d,0) for d,_ in old.days))
        self.assertFalse(refresh._independent_periodic_change(zero_old,current))
        managed_day=(start.isoformat(),)
        self.assertFalse(refresh._independent_periodic_change(replace(old,managed_refreshes=1,managed_days=managed_day),
                                                             replace(current,managed_refreshes=1,managed_days=managed_day)))

    def test_snapshot_incoherence_stale_date_and_history_refuse(self):
        self.write_snapshot(replace(self.snapshot, stars=76))
        Path("assets/github-overview-light.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
        with self.assertRaisesRegex(RuntimeError, "match its canonical"):
            refresh.publication_reason(self.base, refresh.changed_generated_files())
        self.write_snapshot(replace(self.snapshot, stars=76))
        with self.assertRaisesRegex(RuntimeError, "date is stale or future"):
            refresh.publication_reason(self.base, refresh.changed_generated_files(), today=self.today+timedelta(days=1))
        self.write_snapshot(replace(self.snapshot, public_issues=51))
        with patch.object(refresh, "_published_snapshot_day", side_effect=RuntimeError("Snapshot publication history is shallow")), self.assertRaisesRegex(RuntimeError, "shallow"):
            refresh.publication_reason(self.base, refresh.changed_generated_files())

    def test_changed_bytes_between_steps_are_rejected_before_any_publication(self):
        """Prepared bytes altered across workflow steps fail before remote publication."""
        def generator(*args):
            """Simulate the generator while checking its environment and controlled output."""
            if args[-1] == "scripts/update_profile.py":
                Path("README.md").write_text(self.readme.replace("old", "genuine content"))
        digest = self.prepare_digest(generator)
        Path("README.md").write_text(self.readme.replace("old", "changed after preparation"))
        env = {**self.step_env(), refresh.PAT_ENVIRONMENT_KEY: DUMMY_PAT, refresh.PREPARED_DIGEST: digest}
        with patch.dict(os.environ, env), patch.object(refresh, "verify_pat_owner") as identity, \
                patch.object(refresh, "publish") as publish:
            with self.assertRaisesRegex(RuntimeError, "Prepared generated content changed"):
                refresh.publish_prepared()
            identity.assert_not_called()
            publish.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "Staged generated content changed"):
            refresh.publish(self.base, ["README.md"], BRANCH, DUMMY_PAT, digest)
        self.assertEqual(self.git("rev-parse", "HEAD").strip(), self.base)

    def test_entrypoint_defers_and_noop_without_publication(self):
        """The entry point safely reports deferral or no-op without publishing."""
        with patch.dict(os.environ, self.step_env()), patch.object(refresh, "preflight", return_value=False), \
                patch.object(refresh, "run") as run, patch.object(refresh, "publish") as publish:
            refresh.prepare()
            run.assert_not_called()
            publish.assert_not_called()
        with patch.dict(os.environ, self.step_env()), patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "run") as run, patch.object(refresh, "publish") as publish:
            refresh.prepare()
            self.assertEqual(run.call_count, 3)
            publish.assert_not_called()
        self.assertEqual((self.root / "prepare-output").read_text(), "publish=false\npublish=false\n")


if __name__ == "__main__":
    unittest.main()
