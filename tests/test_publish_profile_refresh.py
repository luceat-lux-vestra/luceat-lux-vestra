import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import publish_profile_refresh as refresh

SHA = "a" * 40
OTHER = "b" * 40
BRANCH = "automation/profile-refresh-41-1"
DUMMY_PAT = "github_pat_INERT_TEST_FIXTURE"


def pr(number=25, branch="docs/profile", managed=False):
    return {
        "number": number, "state": "open", "title": refresh.TITLE if managed else "Human work",
        "user": {"login": refresh.OWNER if managed else "owner"},
        "body": refresh.MARKER if managed else "",
        "head": {"ref": branch, "repo": {"full_name": refresh.REPOSITORY}, "sha": SHA},
        "base": {"ref": "main"},
    }


class WorkflowContractTests(unittest.TestCase):
    def test_every_generated_path_triggers_pull_request_validation_not_recursive_push(self):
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


class PreflightTests(unittest.TestCase):
    def check(self, pulls, files, bases=(SHA, SHA)):
        with patch.object(refresh, "current_main", side_effect=bases), \
                patch.object(refresh, "paginated", return_value=iter(pulls)), \
                patch.object(refresh, "changed_pr_paths", side_effect=lambda p: files[p["number"]]), \
                contextlib.redirect_stdout(io.StringIO()):
            return refresh.preflight(SHA)

    def test_human_readme_overlap_defers(self):
        self.assertFalse(self.check([pr()], {25: {"README.md"}}))

    def test_unrelated_pr_permits(self):
        self.assertTrue(self.check([pr()], {25: {".github/dependabot.yml"}}))

    def test_managed_pr_remains_immutable(self):
        self.assertFalse(self.check([pr(branch=BRANCH, managed=True)], {25: {"README.md"}}))

    def test_reserved_branch_without_bot_marker_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "unverified ownership"):
            self.check([pr(branch=BRANCH)], {25: {"README.md"}})

    def test_confirmed_fork_reserved_looking_branch_is_human_with_overlap_check(self):
        fork = pr(branch=BRANCH)
        fork["head"]["repo"]["full_name"] = "external/profile-fork"
        self.assertTrue(self.check([fork], {25: {"LICENSE"}}))
        self.assertFalse(self.check([fork], {25: {"README.md"}}))
        fork["head"]["repo"] = None
        with self.assertRaisesRegex(RuntimeError, "unknown repository ownership"):
            self.check([fork], {25: {"LICENSE"}})

    def test_pat_human_actor_requires_managed_marker_and_local_reserved_ref(self):
        managed = pr(branch=BRANCH, managed=True)
        self.assertTrue(refresh.pr_shape(managed))
        managed["user"]["login"] = refresh.BOT_NAME  # unproven legacy identity
        with self.assertRaisesRegex(RuntimeError, "unverified ownership"):
            refresh.pr_shape(managed)
        human = pr(branch="docs/profile")
        human["user"]["login"] = refresh.OWNER
        self.assertFalse(refresh.pr_shape(human))

    def test_managed_pr_with_unrelated_change_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "unexpected paths"):
            self.check([pr(branch=BRANCH, managed=True)], {25: {"LICENSE"}})

    def test_two_open_managed_prs_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "Multiple managed"):
            self.check([pr(branch=BRANCH, managed=True), pr(26, "automation/profile-refresh-42-1", True)],
                       {25: {"README.md"}, 26: {"README.md"}})

    def test_main_advanced_before_or_during_guard(self):
        self.assertFalse(self.check([], {}, (OTHER,)))
        self.assertFalse(self.check([], {}, (SHA, OTHER)))

    def test_pagination_bounded_and_complete(self):
        with patch.object(refresh, "api", side_effect=[[{}] * 100, [{}]]) as api:
            self.assertEqual(len(list(refresh.paginated("repos/example/pulls?state=open"))), 101)
            self.assertTrue(api.call_args_list[1].args[0].endswith("&per_page=100&page=2"))
        with patch.object(refresh, "MAX_PAGES", 2), patch.object(refresh, "api", return_value=[{}] * 100):
            with self.assertRaisesRegex(RuntimeError, "pagination limit"):
                list(refresh.paginated("repos/example/pulls"))

    def test_file_rename_source_overlap_and_head_drift(self):
        original = pr()
        detail = {**original, "changed_files": 1}
        with patch.object(refresh, "api", side_effect=[detail, detail]), \
                patch.object(refresh, "paginated", return_value=iter([{
                    "filename": "renamed.md", "previous_filename": "README.md", "status": "renamed",
                }])):
            self.assertEqual(refresh.changed_pr_paths(original), {"renamed.md", "README.md"})
        changed = {**detail, "head": {**detail["head"], "sha": OTHER}}
        with patch.object(refresh, "api", side_effect=[detail, changed]), \
                patch.object(refresh, "paginated", return_value=iter([{"filename": "README.md", "status": "modified"}])):
            with self.assertRaisesRegex(RuntimeError, "changed during inspection"):
                refresh.changed_pr_paths(original)
        with patch.object(refresh, "api", side_effect=[detail, detail]), \
                patch.object(refresh, "paginated", return_value=iter([])):
            with self.assertRaisesRegex(RuntimeError, "changed during inspection"):
                refresh.changed_pr_paths(original)


class PatScopeTests(unittest.TestCase):
    def test_pat_identity_fixed_host_login_only_and_no_native_fallback(self):
        with patch.dict(os.environ, {"GH_TOKEN": "native-fixture", "GITHUB_TOKEN": "native-fixture",
                                     refresh.PAT_SECRET: DUMMY_PAT, "GH_DEBUG": "api", "GH_HOST": "example.invalid"}):
            with patch.object(refresh.subprocess, "check_output", return_value=(refresh.OWNER.upper() + "\n").encode()) as call:
                refresh.verify_pat_owner(DUMMY_PAT)
                call.assert_called_once()
                self.assertEqual(call.call_args.args[0],
                                 ["gh", "api", "--hostname", "github.com", "user", "--jq", ".login"])
                env = call.call_args.kwargs["env"]
                self.assertEqual(env["GH_TOKEN"], DUMMY_PAT)
                for name in ("GITHUB_TOKEN", refresh.PAT_SECRET, "GH_DEBUG", "GH_HOST"):
                    self.assertNotIn(name, env)
                self.assertEqual(os.environ["GH_TOKEN"], "native-fixture")
        with patch.object(refresh.subprocess, "check_output", return_value=b"unrelated-owner\n"):
            with self.assertRaisesRegex(RuntimeError, "expected account"):
                refresh.verify_pat_owner(DUMMY_PAT)
        with patch.object(refresh.subprocess, "check_output") as call:
            for bad in ("", "ghp_classic", "github_pat_BAD TOKEN"):
                with self.assertRaisesRegex(RuntimeError, "fine-grained"):
                    refresh.verify_pat_owner(bad)
            call.assert_not_called()


class PrCreationReceiptTests(unittest.TestCase):
    def response(self, status, body=b"{}"):
        # Actual gh api --include format: status LF, headers CRLF.
        return f"HTTP/2.0 {status} status\nContent-Type: application/json\r\n\r\n".encode() + body

    def test_post_exact_args_and_created_receipt(self):
        with patch.object(refresh.subprocess, "check_output", return_value=self.response(201, b'{"number":41}')) as post:
            self.assertEqual(refresh.create_profile_pr(BRANCH, DUMMY_PAT), {"number": 41})
            post.assert_called_once()
            argv = post.call_args.args[0]
            self.assertEqual(argv[:8], ["gh", "api", "--hostname", "github.com", "--include", f"repos/{refresh.REPOSITORY}/pulls", "--method", "POST"])
            self.assertIn("base=main", argv)
            self.assertIn(f"head={BRANCH}", argv)
            self.assertIn(f"title={refresh.TITLE}", argv)
            self.assertEqual(post.call_args.kwargs["env"]["GH_TOKEN"], DUMMY_PAT)
            self.assertNotIn("GITHUB_TOKEN", post.call_args.kwargs["env"])
            self.assertNotIn(refresh.PAT_SECRET, post.call_args.kwargs["env"])
            self.assertNotIn(DUMMY_PAT, argv)
            self.assertTrue(any(a.startswith(f"body={refresh.MARKER}\n") for a in argv))

    def test_mixed_gh_header_format_and_uniform_supported_controls(self):
        body = b'{"message":"rejected"}'
        for status_end, header_end in ((b"\n", b"\r\n"), (b"\r\n", b"\r\n"), (b"\n", b"\n")):
            data = b"HTTP/2.0 422 status" + status_end + b"Content-Type: application/json" + header_end + b"X-Other: valid" + header_end * 2 + body
            with self.subTest(status_end=status_end, header_end=header_end):
                self.assertEqual(refresh.http_response(data), (422, body))
                with patch.object(refresh.subprocess, "check_output",
                                  side_effect=subprocess.CalledProcessError(1, "gh", output=data)):
                    with self.assertRaises(refresh.PrCreationRejected):
                        refresh.create_profile_pr(BRANCH, DUMMY_PAT)
        malformed = b"HTTP/2.0 422 status\nContent-Type: application/json\nX-Other: valid\r\n\r\n" + body
        with self.assertRaises(RuntimeError):
            refresh.http_response(malformed)

    def test_rejection_requires_valid_unique_json_content_type(self):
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
            with patch.object(refresh.subprocess, "check_output",
                              side_effect=subprocess.CalledProcessError(1, "gh", output=data)):
                with self.assertRaises(refresh.PrCreationRejected):
                    refresh.create_profile_pr(BRANCH, DUMMY_PAT)

    def test_nonstandard_and_ambiguous_json_rejection_is_uncertain(self):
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
        for status in (403, 422):
            with self.subTest(status=status), patch.object(
                refresh.subprocess, "check_output",
                side_effect=subprocess.CalledProcessError(1, "gh", output=self.response(status, b'{"message":"rejected"}')),
            ):
                with self.assertRaises(refresh.PrCreationRejected):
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
    def setUp(self):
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
        Path("assets/github-stats-light.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
        Path("unrelated.txt").write_text("preserve")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL)

    def test_unchanged_empty(self):
        self.assertEqual(refresh.changed_generated_files(), [])

    def test_generated_only_and_outside_readme_rejected(self):
        Path("README.md").write_text(self.readme.replace("old", "new"))
        Path("assets/github-stats-light.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"><g/></svg>')
        self.assertEqual(refresh.changed_generated_files(), ["README.md", "assets/github-stats-light.svg"])
        Path("README.md").write_text(self.readme.replace("Unmanaged intro", "changed"))
        with self.assertRaisesRegex(RuntimeError, "Unmanaged README"):
            refresh.changed_generated_files()

    def test_duplicate_or_nested_later_markers_are_not_hidden_by_earlier_removal(self):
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
        bare = self.root / "remote.git"
        self.git("init", "-q", "--bare", str(bare))
        self.git("remote", "add", "origin", str(bare))
        self.git("push", "-q", "origin", "main")
        Path("README.md").write_text(self.readme.replace("old", "new"))

        def create_pr(branch, token):
            self.assertEqual(branch, BRANCH)
            self.assertEqual(token, DUMMY_PAT)
            data = pr(branch=BRANCH, managed=True)
            data["head"]["sha"] = self.git("rev-parse", "HEAD").strip()
            return data

        with patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "create_profile_pr", side_effect=create_pr) as post:
            refresh.publish(self.base, refresh.changed_generated_files(), BRANCH, DUMMY_PAT)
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
                refresh.publish(self.base, refresh.changed_generated_files(), BRANCH, DUMMY_PAT)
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
        bare = self.root / "remote.git"
        self.git("init", "-q", "--bare", str(bare))
        self.git("remote", "add", "origin", str(bare))
        self.git("push", "-q", "origin", "main")
        Path("README.md").write_text(self.readme.replace("old", "new"))
        with patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "create_profile_pr", side_effect=RuntimeError("uncertain transport")), \
                patch.object(refresh, "paginated") as lookup:
            with self.assertRaisesRegex(RuntimeError, "uncertain"):
                refresh.publish(self.base, refresh.changed_generated_files(), BRANCH, DUMMY_PAT)
            lookup.assert_not_called()
        original = self.git("rev-parse", "HEAD").strip()
        ref = f"refs/heads/{BRANCH}"
        with patch.object(refresh, "paginated", return_value=iter([{"state": "closed"}])):
            refresh.cleanup_rejected_branch(BRANCH, original)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", ref).strip(), original)
        with patch.object(refresh, "paginated", side_effect=RuntimeError("incomplete")):
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                refresh.cleanup_rejected_branch(BRANCH, original)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", ref).strip(), original)
        Path("README.md").write_text(self.readme.replace("old", "later"))
        self.git("add", "README.md")
        self.git("commit", "-qm", "ref advanced externally")
        moved = self.git("rev-parse", "HEAD").strip()
        self.git("push", "-q", "origin", f"HEAD:{ref}")
        with patch.object(refresh, "paginated", return_value=iter([])):
            with self.assertRaises(subprocess.CalledProcessError):
                refresh.cleanup_rejected_branch(BRANCH, original)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", ref).strip(), moved)
        self.assertEqual(self.git("--git-dir", str(bare), "rev-parse", "refs/heads/main").strip(), self.base)

    def test_entrypoint_pat_removed_before_children_and_wrong_owner_never_publishes(self):
        env = {"GITHUB_REPOSITORY": refresh.REPOSITORY, "GITHUB_REF": refresh.BASE_REF,
               "GITHUB_SHA": self.base, "GITHUB_RUN_ID": "41", "GITHUB_RUN_ATTEMPT": "1",
               refresh.PAT_SECRET: DUMMY_PAT, "GH_TOKEN": "native-fixture", "GITHUB_TOKEN": "native-fixture"}
        def check_native(*_args):
            self.assertNotIn(refresh.PAT_SECRET, os.environ)
            self.assertEqual(os.environ["GH_TOKEN"], "native-fixture")
            self.assertEqual(os.environ["GITHUB_TOKEN"], "native-fixture")
        with patch.dict(os.environ, env), patch.object(refresh, "preflight", side_effect=lambda *_: (check_native(), True)[1]), \
                patch.object(refresh, "run", side_effect=check_native) as generators, \
                patch.object(refresh, "changed_generated_files", return_value=["README.md"]), \
                patch.object(refresh, "verify_pat_owner", side_effect=RuntimeError("wrong owner")) as identity, \
                patch.object(refresh, "publish") as publish:
            with self.assertRaisesRegex(RuntimeError, "wrong owner"):
                refresh.main()
            self.assertEqual(generators.call_count, 3)
            identity.assert_called_once_with(DUMMY_PAT)
            publish.assert_not_called()
        with patch.dict(os.environ, env), patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "run", side_effect=check_native), \
                patch.object(refresh, "changed_generated_files", return_value=["README.md"]), \
                patch.object(refresh, "verify_pat_owner") as identity, patch.object(refresh, "publish") as publish:
            refresh.main()
            identity.assert_called_once_with(DUMMY_PAT)
            publish.assert_called_once_with(self.base, ["README.md"], BRANCH, DUMMY_PAT)

    def test_entrypoint_defers_and_noop_without_publication(self):
        env = {"GITHUB_REPOSITORY": refresh.REPOSITORY, "GITHUB_REF": refresh.BASE_REF,
               "GITHUB_SHA": self.base, "GITHUB_RUN_ID": "41", "GITHUB_RUN_ATTEMPT": "1",
               refresh.PAT_SECRET: DUMMY_PAT, "GH_TOKEN": "native-fixture", "GITHUB_TOKEN": "native-fixture"}
        with patch.dict(os.environ, env), patch.object(refresh, "preflight", return_value=False), \
                patch.object(refresh, "run") as run, patch.object(refresh, "publish") as publish:
            refresh.main()
            run.assert_not_called()
            publish.assert_not_called()
        with patch.dict(os.environ, env), patch.object(refresh, "preflight", return_value=True), \
                patch.object(refresh, "run") as run, patch.object(refresh, "publish") as publish:
            refresh.main()
            self.assertEqual(run.call_count, 3)
            publish.assert_not_called()


if __name__ == "__main__":
    unittest.main()
