"""Unit tests for release-watcher."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import watcher


class VersionComparisonTests(unittest.TestCase):
    def test_parse_version_and_is_newer(self) -> None:
        self.assertGreater(watcher.parse_version("0.15.0"), watcher.parse_version("0.9.36"))
        self.assertTrue(watcher.is_newer("0.15.0", {"0.9.36"}))
        self.assertFalse(watcher.is_newer("0.9.36", {"0.15.0"}))
        self.assertFalse(watcher.is_newer("0.15.0", {"0.15.0"}))

        self.assertTrue(watcher.is_newer("v12.4.1", {"v12.4"}))
        self.assertFalse(watcher.is_newer("v12.4.0", {"v12.4"}))
        self.assertTrue(watcher.is_newer("v5.0.0.3041", {"v4.0.20.3014"}))
        self.assertTrue(watcher.is_newer("3.0.0", {"2.26.0"}))

        self.assertTrue(watcher.is_newer("app-v0.23.4", {"app-v0.23.3"}))
        self.assertFalse(watcher.is_newer("app-v0.23.2", {"app-v0.23.3"}))
        self.assertTrue(watcher.is_newer("tool-v0.17.8", {"tool-v0.17.7"}))

    def test_mainline_rc_ordering(self) -> None:
        self.assertTrue(watcher.is_newer("7.4-rc6", {"7.4-rc5"}))
        self.assertTrue(watcher.is_newer("7.4", {"7.4-rc6"}))
        self.assertTrue(watcher.is_newer("7.5-rc1", {"7.4"}))
        self.assertFalse(watcher.is_newer("7.4-rc5", {"7.4"}))
        self.assertFalse(watcher.is_newer("7.4-rc4", {"7.4-rc5"}))

    def test_kernel_stable_overlapping_branches(self) -> None:
        seen = {"7.3.8"}
        self.assertTrue(watcher.is_newer_kernel_stable("7.3.9", seen))
        self.assertTrue(watcher.is_newer_kernel_stable("7.4.1", seen))
        self.assertFalse(watcher.is_newer_kernel_stable("6.18.67", seen))
        self.assertFalse(watcher.is_newer_kernel_stable("7.3.8", seen))

        seen_overlap = {"7.3.8", "7.4.1"}
        self.assertTrue(watcher.is_newer_kernel_stable("7.3.10", seen_overlap))
        self.assertTrue(watcher.is_newer_kernel_stable("7.4.2", seen_overlap))
        self.assertFalse(watcher.is_newer_kernel_stable("7.3.7", seen_overlap))
        self.assertFalse(watcher.is_newer_kernel_stable("6.18.68", seen_overlap))

    def test_semver_prerelease_ordering(self) -> None:
        ordered_tags = [
            "2.26.0",
            "3.0.0-alpha.1",
            "3.0.0-beta",
            "3.0.0-beta.5",
            "3.0.0-beta.6",
            "3.0.0-beta.7",
            "3.0.0-beta.10",
            "3.0.0-rc.1",
            "3.0.0",
            "3.0.1-beta.1",
        ]
        parsed_keys = []
        for tag in ordered_tags:
            key = watcher.parse_version(tag)
            self.assertIsNotNone(key, f"Expected version tag {tag!r} to parse")
            assert key is not None
            parsed_keys.append(key)

        for idx in range(len(parsed_keys) - 1):
            self.assertLess(
                parsed_keys[idx],
                parsed_keys[idx + 1],
                f"Expected {ordered_tags[idx]} < {ordered_tags[idx + 1]}",
            )

        self.assertTrue(watcher.is_newer("3.0.0-beta.7", {"2.26.0", "3.0.0-beta.5"}))
        self.assertFalse(watcher.is_newer("3.0.0-beta.6", {"3.0.0-beta.7"}))
        self.assertTrue(watcher.is_newer("3.0.0", {"3.0.0-beta.7"}))


class SourceFetchTests(unittest.TestCase):
    def test_fetch_tofa_latest_filters_and_paginates(self) -> None:
        responses = {
            "https://ghcr.io/token?service=ghcr.io&scope=repository:tofatv/tofa:pull": (
                200,
                {},
                json.dumps({"token": "tok-123"}).encode(),
            ),
            "https://ghcr.io/v2/tofatv/tofa/tags/list?n=1000": (
                200,
                {"link": '</v2/tofatv/tofa/tags/list?last=0.12.0>; rel="next"'},
                json.dumps(
                    {
                        "tags": [
                            "latest",
                            "beta",
                            "0.9.36",
                            "0.12.0",
                            "test-spartacus-c3e68397c",
                        ]
                    }
                ).encode(),
            ),
            "https://ghcr.io/v2/tofatv/tofa/tags/list?last=0.12.0": (
                200,
                {},
                json.dumps(
                    {
                        "tags": [
                            "0.14.0",
                            "0.15.0",
                            "preview-0.15.0-rc2",
                            "preview-0.16.0-rc1",
                            "test-nvenc-partial-gpu",
                        ]
                    }
                ).encode(),
            ),
        }

        def fake_http(url: str, **_: object) -> tuple[int, dict[str, str], bytes]:
            return responses[url]

        with mock.patch("watcher.http_request", side_effect=fake_http):
            result = watcher.fetch_tofa_latest()

        self.assertEqual(result["source"], "tofa")
        self.assertEqual(result["version"], "0.15.0")

    def test_fetch_kernel_releases_filters_monikers(self) -> None:
        kernel_payload = {
            "latest_stable": {"version": "7.3.8"},
            "releases": [
                {"moniker": "mainline", "version": "7.4-rc5", "released": {"isodate": "2026-11-29"}},
                {"moniker": "stable", "version": "7.3.8", "released": {"isodate": "2026-12-06"}},
                {"moniker": "longterm", "version": "6.18.67", "released": {"isodate": "2026-12-06"}},
                {"moniker": "linux-next", "version": "next-20261204", "released": {"isodate": "2026-12-04"}},
            ],
        }
        with mock.patch(
            "watcher.http_request",
            return_value=(200, {}, json.dumps(kernel_payload).encode()),
        ):
            results = watcher.fetch_kernel_releases()

        self.assertEqual(
            [(r["source"], r["version"]) for r in results],
            [("kernel-mainline", "7.4-rc5"), ("kernel-stable", "7.3.8")],
        )

    def test_fetch_github_release_include_prereleases_picks_highest_non_draft(self) -> None:
        releases_payload = [
            {
                "tag_name": "v5.0.0.9999",
                "draft": True,
                "prerelease": True,
                "html_url": "https://github.com/Sonarr/Sonarr/releases/tag/v5.0.0.9999",
            },
            {
                "tag_name": "v5.0.0-beta.1",
                "draft": False,
                "prerelease": True,
                "html_url": "https://github.com/Sonarr/Sonarr/releases/tag/v5.0.0-beta.1",
            },
            {
                "tag_name": "v5.0.0.3041",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-11-28T00:00:00Z",
                "html_url": "https://github.com/Sonarr/Sonarr/releases/tag/v5.0.0.3041",
            },
            {
                "tag_name": "v5.0.0.3119",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-07T14:33:26Z",
                "html_url": "https://github.com/Sonarr/Sonarr/releases/tag/v5.0.0.3119",
                "body": "Sonarr v5 release",
            },
            {
                "tag_name": "v4.0.20.3014",
                "draft": False,
                "prerelease": False,
                "html_url": "https://github.com/Sonarr/Sonarr/releases/tag/v4.0.20.3014",
            },
        ]
        with mock.patch(
            "watcher.http_request",
            return_value=(200, {}, json.dumps(releases_payload).encode()),
        ) as mock_http:
            result = watcher.fetch_github_release(
                "sonarr", "Sonarr", "Sonarr/Sonarr", "tok", include_prereleases=True
            )

        self.assertEqual(
            mock_http.call_args.args[0],
            "https://api.github.com/repos/Sonarr/Sonarr/releases?per_page=30",
        )
        self.assertEqual(result["source"], "sonarr")
        self.assertEqual(result["version"], "v5.0.0.3119")
        self.assertEqual(result["notes"], "Sonarr v5 release")

    def test_fetch_github_release_default_rejects_prerelease(self) -> None:
        latest_payload = {
            "tag_name": "v5.0.0.3119",
            "draft": False,
            "prerelease": True,
            "html_url": "https://github.com/Sonarr/Sonarr/releases/tag/v5.0.0.3119",
        }
        with mock.patch(
            "watcher.http_request",
            return_value=(200, {}, json.dumps(latest_payload).encode()),
        ) as mock_http:
            with self.assertRaises(RuntimeError):
                watcher.fetch_github_release("sonarr", "Sonarr", "Sonarr/Sonarr", None)

        self.assertEqual(
            mock_http.call_args.args[0],
            "https://api.github.com/repos/Sonarr/Sonarr/releases/latest",
        )

    def test_fetch_github_release_plezy_prereleases_picks_latest_beta(self) -> None:
        self.assertIn(("plezy", "Plezy", "edde746/plezy", True), watcher.GITHUB_SOURCES)
        releases_payload = [
            {
                "tag_name": "3.0.0-beta.8",
                "draft": True,
                "prerelease": True,
                "html_url": "https://github.com/edde746/plezy/releases/tag/3.0.0-beta.8",
            },
            {
                "tag_name": "3.0.0-beta.7",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-11T15:21:45Z",
                "html_url": "https://github.com/edde746/plezy/releases/tag/3.0.0-beta.7",
                "body": "Plezy 3.0.0 beta 7",
            },
            {
                "tag_name": "3.0.0-beta.6",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-09T12:02:53Z",
                "html_url": "https://github.com/edde746/plezy/releases/tag/3.0.0-beta.6",
            },
            {
                "tag_name": "3.0.0-beta.5",
                "draft": False,
                "prerelease": True,
                "published_at": "2026-12-05T23:27:55Z",
                "html_url": "https://github.com/edde746/plezy/releases/tag/3.0.0-beta.5",
            },
            {
                "tag_name": "2.26.0",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-11-09T01:46:46Z",
                "html_url": "https://github.com/edde746/plezy/releases/tag/2.26.0",
            },
        ]
        with mock.patch(
            "watcher.http_request",
            return_value=(200, {}, json.dumps(releases_payload).encode()),
        ) as mock_http:
            result = watcher.fetch_github_release(
                "plezy", "Plezy", "edde746/plezy", "tok", include_prereleases=True
            )

        self.assertEqual(
            mock_http.call_args.args[0],
            "https://api.github.com/repos/edde746/plezy/releases?per_page=30",
        )
        self.assertEqual(result["source"], "plezy")
        self.assertEqual(result["version"], "3.0.0-beta.7")
        self.assertEqual(result["notes"], "Plezy 3.0.0 beta 7")


class OrchestrationTests(unittest.TestCase):
    def _write_baseline(self, tmpdir: str, versions: dict[str, str]) -> Path:
        path = Path(tmpdir) / "baseline.json"
        path.write_text(json.dumps({"versions": versions}), encoding="utf-8")
        return path

    def _base_versions(self) -> dict[str, str]:
        return {
            "tofa": "0.15.0",
            "jellyfin": "v12.4",
            "sonarr": "v4.0.20.3014",
            "plezy": "2.26.0",
            "tracearr": "v3.3.0",
            "kernel-mainline": "7.4-rc5",
            "kernel-stable": "7.3.8",
        }

    def _mock_candidates(self, overrides: dict[str, str] | None = None) -> list[dict[str, str]]:
        versions = self._base_versions()
        if overrides:
            versions.update(overrides)
        return [
            {
                "source": src,
                "display_name": src,
                "version": ver,
                "url": f"https://example.com/{src}",
            }
            for src, ver in versions.items()
        ]

    def test_no_updates_opens_zero_issues(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            baseline = self._write_baseline(tmpdir, self._base_versions())
            with (
                mock.patch.dict(
                    "os.environ",
                    {"GITHUB_TOKEN": "tok", "GITHUB_REPOSITORY": "u/release-watcher"},
                    clear=False,
                ),
                mock.patch("watcher.fetch_issue_ledger", return_value={}),
                mock.patch("watcher.collect_all_candidates", return_value=(self._mock_candidates(), [])),
                mock.patch("watcher.open_issue") as mock_open,
                mock.patch("watcher.send_discord_notification") as mock_discord,
            ):
                rc = watcher.run_watch(baseline, dry_run=False, strict=True)
                self.assertEqual(rc, 0)
                mock_open.assert_not_called()
                mock_discord.assert_not_called()

    def test_new_release_opens_issue_once_and_skips_closed_ledger_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            baseline = self._write_baseline(tmpdir, self._base_versions())
            candidates = self._mock_candidates({"tofa": "0.15.1", "jellyfin": "v12.5"})
            ledger = {"jellyfin": {"v12.5"}}
            with (
                mock.patch.dict(
                    "os.environ",
                    {
                        "GITHUB_TOKEN": "tok",
                        "GITHUB_REPOSITORY": "u/release-watcher",
                        "GITHUB_REPOSITORY_OWNER": "u",
                    },
                    clear=False,
                ),
                mock.patch("watcher.fetch_issue_ledger", return_value=ledger),
                mock.patch("watcher.collect_all_candidates", return_value=(candidates, [])),
                mock.patch(
                    "watcher.open_issue",
                    return_value="https://github.com/u/release-watcher/issues/1",
                ) as mock_open,
            ):
                rc = watcher.run_watch(baseline, dry_run=False, strict=True)
                self.assertEqual(rc, 0)
                mock_open.assert_called_once()
                self.assertEqual(mock_open.call_args.args[3]["source"], "tofa")
                self.assertEqual(mock_open.call_args.args[3]["version"], "0.15.1")

    def test_rollback_version_does_not_open_issue(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            baseline = self._write_baseline(tmpdir, self._base_versions())
            candidates = self._mock_candidates({"jellyfin": "v12.3", "kernel-mainline": "7.4-rc4"})
            with (
                mock.patch.dict(
                    "os.environ",
                    {"GITHUB_TOKEN": "tok", "GITHUB_REPOSITORY": "u/release-watcher"},
                    clear=False,
                ),
                mock.patch("watcher.fetch_issue_ledger", return_value={}),
                mock.patch("watcher.collect_all_candidates", return_value=(candidates, [])),
                mock.patch("watcher.open_issue") as mock_open,
            ):
                rc = watcher.run_watch(baseline, dry_run=False, strict=True)
                self.assertEqual(rc, 0)
                mock_open.assert_not_called()

    def test_ledger_failure_aborts_without_opening_issues(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            baseline = self._write_baseline(tmpdir, self._base_versions())
            with (
                mock.patch.dict(
                    "os.environ",
                    {"GITHUB_TOKEN": "tok", "GITHUB_REPOSITORY": "u/release-watcher"},
                    clear=False,
                ),
                mock.patch("watcher.fetch_issue_ledger", side_effect=RuntimeError("API down")),
                mock.patch("watcher.collect_all_candidates") as mock_collect,
                mock.patch("watcher.open_issue") as mock_open,
            ):
                rc_sched = watcher.run_watch(baseline, dry_run=False, strict=False)
                self.assertEqual(rc_sched, 0)
                mock_collect.assert_not_called()
                mock_open.assert_not_called()

                rc_strict = watcher.run_watch(baseline, dry_run=False, strict=True)
                self.assertEqual(rc_strict, 1)
                mock_open.assert_not_called()


class DiscordWebhookTests(unittest.TestCase):
    def test_redact_url_masks_webhook_token(self) -> None:
        secret = "https://discord.com/api/webhooks/123456789/super-secret-token"
        self.assertEqual(
            watcher.redact_url(secret),
            "https://discord.com/api/webhooks/***",
        )
        self.assertEqual(
            watcher.redact_url(f"Error calling {secret}?wait=true"),
            "Error calling https://discord.com/api/webhooks/***?wait=true",
        )
        normal = "https://api.github.com/repos/jellyfin/jellyfin/releases/latest"
        self.assertEqual(watcher.redact_url(normal), normal)

    def test_new_release_sends_discord_notification_with_issue_and_prev_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            baseline = Path(tmpdir) / "baseline.json"
            baseline.write_text(
                json.dumps(
                    {
                        "versions": {
                            "tofa": "0.15.0",
                            "kernel-mainline": "7.4-rc5",
                        }
                    }
                ),
                encoding="utf-8",
            )
            candidates = [
                {
                    "source": "tofa",
                    "display_name": "tofatv/tofa (GHCR)",
                    "version": "0.15.1",
                    "url": watcher.TOFA_PACKAGE_URL,
                },
                {
                    "source": "kernel-mainline",
                    "display_name": "Linux Kernel (mainline)",
                    "version": "7.4-rc5",
                    "url": watcher.KERNEL_RELEASES_URL,
                },
            ]
            webhook = "https://discord.com/api/webhooks/999/secret-tok"
            issue_url = "https://github.com/u/release-watcher/issues/2"

            with (
                mock.patch.dict(
                    "os.environ",
                    {
                        "GITHUB_TOKEN": "tok",
                        "GITHUB_REPOSITORY": "u/release-watcher",
                        "GITHUB_REPOSITORY_OWNER": "u",
                        "DISCORD_WEBHOOK_URL": webhook,
                    },
                    clear=False,
                ),
                mock.patch("watcher.fetch_issue_ledger", return_value={}),
                mock.patch("watcher.collect_all_candidates", return_value=(candidates, [])),
                mock.patch("watcher.open_issue", return_value=issue_url) as mock_open,
                mock.patch("watcher.send_discord_notification") as mock_discord,
            ):
                rc = watcher.run_watch(baseline, dry_run=False, strict=True)

            self.assertEqual(rc, 0)
            mock_open.assert_called_once()
            mock_discord.assert_called_once()
            called_url, payload = mock_discord.call_args.args
            self.assertEqual(called_url, webhook)
            self.assertIn("0.15.1", payload["content"])
            self.assertEqual(payload["embeds"][0]["url"], issue_url)
            fields = {f["name"]: f["value"] for f in payload["embeds"][0]["fields"]}
            self.assertEqual(fields["Bisherige Version"], "`0.15.0`")
            self.assertEqual(fields["Neue Version"], "`0.15.1`")

    def test_test_discord_flag_and_missing_secret(self) -> None:
        with (
            mock.patch.dict("os.environ", {}, clear=True),
            mock.patch("watcher.open_issue") as mock_open,
            mock.patch("watcher.send_discord_notification") as mock_discord,
        ):
            rc_missing = watcher.main(["--test-discord"])
            self.assertEqual(rc_missing, 1)
            mock_open.assert_not_called()
            mock_discord.assert_not_called()

        webhook = "https://discord.com/api/webhooks/999/secret-tok"
        with (
            mock.patch.dict("os.environ", {"DISCORD_WEBHOOK_URL": webhook}, clear=True),
            mock.patch("watcher.open_issue") as mock_open,
            mock.patch("watcher.send_discord_notification") as mock_discord,
        ):
            rc_ok = watcher.main(["--test-discord"])
            self.assertEqual(rc_ok, 0)
            mock_open.assert_not_called()
            mock_discord.assert_called_once()
            self.assertEqual(mock_discord.call_args.args[0], webhook)
            self.assertIn("Test", mock_discord.call_args.args[1]["content"])


if __name__ == "__main__":
    unittest.main()
