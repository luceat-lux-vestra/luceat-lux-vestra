"""Qualify one coherent public metric snapshot and independent refresh evidence."""
import tempfile
import unittest
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from scripts import render_github_overview, update_profile
from scripts.github_metrics_snapshot import MetricsSnapshot, load_snapshot
from scripts.publish_profile_refresh import _snapshot_files


class SnapshotTests(unittest.TestCase):
    @staticmethod
    def fixture():
        start = date(2025, 12, 26)
        days = [{"date": (start+timedelta(days=i)).isoformat(), "contributionCount": 1 if i==10 else 0} for i in range(365)]
        calendar = (1, days, days[0]["date"], days[-1]["date"])
        return calendar, MetricsSnapshot.from_provider(20,74,100,50,calendar,(1,(days[-1]["date"],),3),96)

    def test_checked_in_snapshot_matches_all_six_published_assets_exactly(self):
        snapshot = load_snapshot(Path("assets/github-metrics.json").read_bytes())
        self.assertEqual(len(snapshot.days),365)
        for path, expected in _snapshot_files(snapshot).items():
            self.assertEqual(Path(path).read_bytes(), expected, path)

    def test_one_provider_read_and_both_renderers_use_identical_metrics(self):
        calendar, snapshot = self.fixture()
        with tempfile.TemporaryDirectory() as temp:
            asset = Path(temp)
            with (patch.object(update_profile,"ASSETS_DIR",asset), patch.object(render_github_overview,"ASSETS_DIR",asset),
                  patch.object(update_profile,"owned_public_repo_stats",return_value=(20,74)) as owned,
                  patch.object(update_profile,"managed_refresh_evidence",return_value=(1,(snapshot.end,),3)) as managed,
                  patch.object(update_profile,"outside_profile_pr_total",return_value=96) as independent,
                  patch.object(update_profile,"search_total",side_effect=[100,50]) as search,
                  patch.object(update_profile,"contribution_calendar",return_value=calendar) as contrib):
                update_profile.generate_github_assets()
                render_github_overview.main()
                owned.assert_called_once_with();managed.assert_called_once_with();contrib.assert_called_once_with();independent.assert_called_once_with()
                self.assertEqual(search.call_count,2)
            self.assertEqual(load_snapshot((asset/"github-metrics.json").read_bytes()),snapshot)
            for path, expected in _snapshot_files(snapshot).items():
                self.assertEqual((asset/Path(path).name).read_bytes(),expected)

    def test_snapshot_rejects_missing_duplicate_negative_or_inconsistent_days(self):
        calendar,_ = self.fixture(); total,days,start,end=calendar
        invalid = [(total,days[:-1],start,end),(total,days+[days[-1]],start,end),(2,days,start,end),
                   (total,[{**days[0],"contributionCount":True}]+days[1:],start,end),
                   (total,[{**days[0],"contributionCount":-1}]+days[1:],start,end),
                   (total,[{**days[0],"date":"2025-2-01"}]+days[1:],start,end), (total,days,"2025-12-25",end)]
        for data in invalid:
            with self.subTest(data=data[2:]),self.assertRaises(RuntimeError):
                MetricsSnapshot.from_provider(20,74,100,50,data,(1,(end,),3),96)
        for value in (-1,True,"74",None):
            with self.subTest(value=value),self.assertRaises(RuntimeError):
                MetricsSnapshot.from_provider(20,value,100,50,calendar,(1,(end,),3),96)

    def test_invalid_provider_calendar_shapes_fail_before_render(self):
        calendar,_ = self.fixture()
        total,days,start,end = calendar
        for malformed in ((total,None,start,end),(total,["not a calendar row"]+days[1:],start,end)):
            with self.subTest(malformed=malformed[1]), self.assertRaises(TypeError):
                MetricsSnapshot.from_provider(20,74,100,50,malformed,(1,(end,),3),96)

    def test_snapshot_canonical_bytes_and_managed_history_fail_closed(self):
        _,snapshot=self.fixture(); raw=snapshot.canonical_bytes()
        self.assertEqual(load_snapshot(raw),snapshot)
        for value in (raw+b" ",raw.replace(b'"schema": 1,',b'"schema": 1,\n  "schema": 1,'),
                      raw.replace(b'"schema": 1',b'"schema": true'),b"[]",b"\xff"):
            with self.subTest(value=value[:35]),self.assertRaises(RuntimeError):load_snapshot(value)
        for candidate in (replace(snapshot,managed_refreshes=None),replace(snapshot,managed_refreshes=101),
                          replace(snapshot,managed_days=("2026-12-26",)),replace(snapshot,managed_days=(snapshot.end,snapshot.end)),
                          replace(snapshot,manual_profile_prs=None),replace(snapshot,outside_profile_prs=True)):
            with self.assertRaises(RuntimeError): candidate.canonical_bytes()


class ProviderEvidenceTests(unittest.TestCase):
    @staticmethod
    def repo(n, stars, *, fork=False, private=False, archived=False):
        return {"id":n,"full_name":f"{update_profile.USER}/r{n}","owner":{"login":update_profile.USER},
                "stargazers_count":stars,"fork":fork,"private":private,"archived":archived}

    def test_public_repository_inventory_includes_archived_excludes_forks(self):
        profile={**self.repo(1,31),"full_name":f"{update_profile.USER}/{update_profile.USER}"}
        rows=[profile,self.repo(2,45,archived=True),self.repo(3,100,fork=True)]
        with patch.object(update_profile,"github_json",return_value=rows):
            self.assertEqual(update_profile.owned_public_repo_stats(),(2,76))

    def test_repository_inventory_refuses_unverified_values_and_duplicates(self):
        good=self.repo(1,31)
        profile={**self.repo(2,0),"full_name":f"{update_profile.USER}/{update_profile.USER}"}
        with patch.object(update_profile,"github_json",return_value=[profile,good]):
            self.assertEqual(update_profile.owned_public_repo_stats(),(2,31))
        for bad in ({**good,"private":True},{**good,"fork":None},{**good,"stargazers_count":None},
                    {**good,"owner":{"login":"other"}},{**good,"id":True},{**good,"stargazers_count":-1}):
            with self.subTest(bad=bad),patch.object(update_profile,"github_json",return_value=[profile,bad]),self.assertRaises(RuntimeError):
                update_profile.owned_public_repo_stats()
        for duplicate in (good,{**good,"id":3},{**good,"full_name":f"{update_profile.USER}/another"}):
            with patch.object(update_profile,"github_json",return_value=[profile,good,duplicate]),self.assertRaisesRegex(RuntimeError,"Duplicate public repository"):
                update_profile.owned_public_repo_stats()
        for rows in ([],[good]):
            with patch.object(update_profile,"github_json",return_value=rows),self.assertRaisesRegex(RuntimeError,"lacks its own profile"):
                update_profile.owned_public_repo_stats()

    @staticmethod
    def pull(n,ref,*,managed=False,origin=None,body=None,merged=None):
        user=update_profile.USER
        return {"number":n,"head":{"ref":ref,"repo":{"full_name":origin or f"{user}/{user}"}},
                "user":{"login":user},"title":"chore: refresh profile activity" if managed else "Manual profile work",
                "body":body if body is not None else ("## Wrapped by reviewer\n<!-- managed-profile-refresh:v1 -->\nreview" if managed else "human"),
                "created_at":"2026-12-25T00:01:00Z","merged_at":merged}

    def test_malformed_provider_rows_fail_closed(self):
        with patch.object(update_profile,"github_json",return_value=[None]), self.assertRaises(TypeError):
            update_profile.owned_public_repo_stats()
        malformed={**self.pull(1,"fix/profile"),"head":{"ref":None}}
        with patch.object(update_profile,"github_json",return_value=[malformed]), self.assertRaises(TypeError):
            update_profile.managed_refresh_evidence()

    def test_managed_history_exact_identity_including_wrapped_marker_and_manual_profile_pr(self):
        manual=self.pull(1,"fix/profile")
        auto=self.pull(2,"automation/profile-refresh-41-1",managed=True,merged="2026-12-26T00:00:00Z")
        fork=self.pull(3,"automation/profile-refresh-42-1",managed=True,origin="other/profile")
        other={**self.pull(4,"fix/other-user"),"user":{"login":"other-user"}}
        with patch.object(update_profile,"github_json",return_value=[manual,auto,fork,other]) as fetch:
            self.assertEqual(update_profile.managed_refresh_evidence(),(1,("2026-12-25","2026-12-26"),2))
            self.assertEqual(fetch.call_args.args[1]["state"],"all")

    def test_verified_other_author_deleted_fork_is_irrelevant_but_owner_is_not(self):
        manual=self.pull(1,"fix/profile")
        deleted={**self.pull(2,"automation/profile-refresh-41-1"),"head":{"ref":"automation/profile-refresh-41-1","repo":None},
                 "user":{"login":"another-contributor"}}
        with patch.object(update_profile,"github_json",return_value=[manual,deleted]):
            self.assertEqual(update_profile.managed_refresh_evidence(),(0,(),1))
        for invalid in ({**deleted,"user":{"login":update_profile.USER}},{**deleted,"user":None},
                        {**deleted,"user":{"login":" "}}):
            with patch.object(update_profile,"github_json",return_value=[manual,invalid]),self.assertRaises((RuntimeError,TypeError)):
                update_profile.managed_refresh_evidence()
        with patch.object(update_profile,"github_json",return_value=[manual,deleted,deleted]),self.assertRaisesRegex(RuntimeError,"Duplicate profile PR history"):
            update_profile.managed_refresh_evidence()

    def test_independent_public_pr_population_excludes_exact_profile_repo(self):
        def row(repo):
            return {"repository_url":f"https://api.github.com/repos/{repo}","number":1,
                    "html_url":f"https://github.com/{repo}/pull/1","user":{"login":update_profile.USER},
                    "pull_request":{"url":f"https://api.github.com/repos/{repo}/pulls/1"}}
        outside={"incomplete_results":False,"total_count":1,"items":[row("another/project")]}
        with patch.object(update_profile,"github_json",return_value=outside) as fetch:
            self.assertEqual(update_profile.outside_profile_pr_total(),1)
            self.assertIn(f"-repo:{update_profile.USER}/{update_profile.USER}",fetch.call_args.args[1]["q"].split())
        wrong={**outside,"items":[row(f"{update_profile.USER}/{update_profile.USER}")]}
        with patch.object(update_profile,"github_json",return_value=wrong),self.assertRaisesRegex(RuntimeError,"included the refresh repository"):
            update_profile.outside_profile_pr_total()

    def test_managed_ambiguous_identity_missing_marker_bad_dates_refuse(self):
        auto=self.pull(2,"automation/profile-refresh-41-1",managed=True)
        for row in ({**auto,"body":"unverified"},{**auto,"body":"<!-- managed-profile-refresh:v1 -->\n<!-- managed-profile-refresh:v1 -->"},
                    {**auto,"created_at":"2026-02-30T00:00:00Z"},{**auto,"merged_at":"2026-12-24T01:00:00Z"},
                    {k:v for k,v in auto.items() if k != "merged_at"}):
            with self.subTest(row=row),patch.object(update_profile,"github_json",return_value=[row]),self.assertRaises(RuntimeError):
                update_profile.managed_refresh_evidence()
        malformed={**auto,"head":{"ref":"automation/profile-refresh-41-1","repo":None}}
        with patch.object(update_profile,"github_json",return_value=[malformed]),self.assertRaises(TypeError):
            update_profile.managed_refresh_evidence()
        with patch.object(update_profile,"github_json",return_value=[auto,auto]),self.assertRaises(RuntimeError):
            update_profile.managed_refresh_evidence()


if __name__ == "__main__":
    unittest.main()
