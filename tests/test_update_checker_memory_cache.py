import hashlib
import tempfile
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.modules.setdefault("ddddocr", types.SimpleNamespace())

from query_tool.utils import update_checker as update_checker_module
from query_tool.utils.update_checker import UpdateChecker, VersionInfo


class _Response:
    def raise_for_status(self):
        return None

    def json(self):
        return {"version": "9.9.9", "update_strategy": "prompt"}


class UpdateCheckerMemoryCacheTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(patch.stopall)
        patch.object(UpdateChecker, "_session_config", None).start()
        patch.object(UpdateChecker, "_session_config_at", None).start()
        self.release = {
            "methd": "nt", "version": "3.8.10", "download_url": "https://example.test/new.exe",
            "file_size_bytes": "3", "file_hash": hashlib.sha256(b"exe").hexdigest(), "update_strategy": "prompt",
        }
        self.temp_dir = tempfile.TemporaryDirectory()
        self.cache_dir = Path(self.temp_dir.name) / "update"
        self.cache_file = self.cache_dir / "version_cache.json"
        self.cache_dir.mkdir()
        self.cache_file.write_text('{"version_info": {}}', encoding="utf-8")
        self.dir_patch = patch.object(UpdateChecker, "LEGACY_CACHE_DIR", self.cache_dir)
        self.file_patch = patch.object(UpdateChecker, "LEGACY_CACHE_FILE", self.cache_file)
        self.dir_patch.start()
        self.file_patch.start()
        self.config_patch = patch.object(update_checker_module, "read_nt_update_config", return_value={})
        self.config_patch.start()
        UpdateChecker._memory_cache_data = None
        UpdateChecker._memory_cache_at = None

    def tearDown(self):
        self.config_patch.stop()
        self.file_patch.stop()
        self.dir_patch.stop()
        UpdateChecker._memory_cache_data = None
        UpdateChecker._memory_cache_at = None
        self.temp_dir.cleanup()

    def test_initialization_removes_legacy_disk_cache(self):
        UpdateChecker("1.0.0")

        self.assertFalse(self.cache_dir.exists())

    def test_remote_version_info_is_kept_only_in_memory(self):
        checker = UpdateChecker("1.0.0")

        with patch.object(update_checker_module.requests, "get", return_value=_Response()):
            version_info = checker._fetch_version_info()

        self.assertEqual("9.9.9", version_info.version)
        self.assertFalse(self.cache_dir.exists())
        self.assertEqual("9.9.9", UpdateChecker.get_memory_cache_data()["version"])

    def test_remote_failure_is_silent(self):
        checker = UpdateChecker("1.0.0")

        with patch.object(update_checker_module.requests, "get", side_effect=RuntimeError("offline")):
            result = checker.check_update_force_refresh()

        self.assertEqual((False, None, ""), result)
        self.assertEqual({}, UpdateChecker.get_memory_cache_data())

    def test_nt_checks_reuse_startup_snapshot_across_instances(self):
        config = {
            "methd": "nt", "version": "v3.8.9", "download_url": "https://example.test/tool.exe",
            "file_size_bytes": "1048576", "file_hash": "ab" * 32, "changelog": "one\ntwo",
        }
        with patch.object(update_checker_module, "read_nt_update_config", return_value=config) as read_config, \
                patch.object(UpdateChecker, "_fetch_version_info") as fetch:
            snapshot = UpdateChecker.get_session_config()
            checker = UpdateChecker("3.8.8")
            with patch.object(checker, "_is_version_skipped", return_value=False):
                for result in (checker.check_update(automatic=True, config=snapshot),
                               checker.check_update(automatic=True)):
                    available, info, _ = result
                    self.assertTrue(available)
                    self.assertEqual(("3.8.9", config["download_url"], 1048576, 1, "ab" * 32, "sha256"),
                                     (info.version, info.download_url, info.file_size_bytes,
                                      info.file_size_mb, info.file_hash, info.hash_algorithm))
                    self.assertEqual(["one", "two"], info.changelog)
            read_config.assert_called_once_with()
            fetch.assert_not_called()

    def test_cached_session_config_is_read_without_fetching(self):
        snapshot = {"methd": "nt", "show_model": "true"}
        with patch.object(UpdateChecker, "_session_config", snapshot), \
                patch.object(update_checker_module, "read_nt_update_config") as read_config:
            cached = UpdateChecker.get_cached_session_config()

        self.assertEqual(snapshot, cached)
        self.assertIsNot(snapshot, cached)
        read_config.assert_not_called()

    def test_startup_config_snapshot_keeps_model_visibility_flag(self):
        config = dict(self.release, show_model="true")
        with patch.object(
            update_checker_module,
            "read_nt_update_config",
            return_value=config,
        ) as read_config:
            startup_config = UpdateChecker.get_session_config()
            cached_config = UpdateChecker.get_cached_session_config()

        self.assertEqual("true", startup_config.get("show_model"))
        self.assertEqual("true", cached_config.get("show_model"))
        read_config.assert_called_once_with()

    def test_empty_session_cache_returns_an_empty_snapshot_without_fetching(self):
        with patch.object(UpdateChecker, "_session_config", None), \
                patch.object(update_checker_module, "read_nt_update_config") as read_config:
            self.assertEqual({}, UpdateChecker.get_cached_session_config())

        read_config.assert_not_called()

    def test_manual_refresh_reads_current_notion_release_once(self):
        checker = UpdateChecker("3.8.9")
        old = {"methd": "nt", "version": "3.8.9", "update_strategy": "manual"}
        new = dict(old, version="3.8.10", download_url="https://example.test/new.exe",
                   file_size_bytes="123", file_hash="ab" * 32)
        with patch.object(UpdateChecker, "_session_config", old), \
                patch.object(update_checker_module, "read_nt_update_config", return_value=new) as read, \
                patch.object(checker, "_fetch_version_info") as manifest, \
                patch.object(checker, "_is_version_skipped", return_value=False):
            available, info, _ = checker.check_update_force_refresh()
            self.assertTrue(available)
            self.assertEqual((new["version"], new["download_url"], 123, new["file_hash"]),
                             (info.version, info.download_url, info.file_size_bytes, info.file_hash))
            read.assert_called_once_with()
            manifest.assert_not_called()

    def test_empty_notion_refresh_reuses_nt_then_manifest_cache(self):
        checker = UpdateChecker("3.8.8")
        previous = {"methd": "nt", "version": "3.8.9", "update_strategy": "manual",
                    "file_size_bytes": "123", "file_hash": "ab" * 32,
                    "download_url": "https://example.test/tool.exe"}
        checker._save_cache({"version": "3.8.10"})
        with patch.object(update_checker_module, "read_nt_update_config", return_value={}), \
                patch.object(checker, "_fetch_version_info") as fetch, \
                patch.object(checker, "_is_version_skipped", return_value=False):
            for snapshot, expected in ((previous, "3.8.9"), (None, "3.8.10")):
                with patch.object(UpdateChecker, "_session_config", snapshot):
                    available, info, _ = checker.check_update_force_refresh()
                    self.assertTrue(available)
                    self.assertEqual(info.version, expected)
            fetch.assert_not_called()

    def test_notion_query_failures_use_manifest_cache(self):
        from query_tool.utils import nt_sn

        checker = UpdateChecker("3.8.8")
        checker._save_cache({"version": "3.8.10"})
        with patch.object(update_checker_module, "read_nt_update_config", nt_sn.read_nt_update_config), \
                patch.object(nt_sn, "get_nt_connection", return_value=("test", "1" * 32)), \
                patch.object(nt_sn.requests, "Session") as session, \
                patch.object(checker, "_is_version_skipped", return_value=False), \
                patch.object(checker, "_fetch_version_info") as fetch:
            post = session.return_value.__enter__.return_value.post
            for stage, error in (("post", nt_sn.requests.Timeout()),
                                 ("raise_for_status", nt_sn.requests.HTTPError()),
                                 ("json", ValueError("invalid JSON"))):
                with self.subTest(stage=stage):
                    failing_call = post if stage == "post" else getattr(post.return_value, stage)
                    failing_call.side_effect = error
                    available, info, _ = checker.check_update_force_refresh()
                    self.assertTrue(available)
                    self.assertEqual(info.version, "3.8.10")
                    failing_call.side_effect = None
            fetch.assert_not_called()

    def test_nt_skips_manifest_when_table_has_no_new_version_or_auto_check_is_disabled(self):
        checker = UpdateChecker("3.8.9")
        with patch.object(checker, "_fetch_version_info") as fetch:
            for target, strategy in (("v3.8.8", "auto"), ("V3.8.9", "auto"), ("v3.8.10", "manual")):
                with self.subTest(target=target, strategy=strategy):
                    result = checker.check_update(automatic=True, config={
                        **self.release, "version": target, "update_strategy": strategy,
                    })
                    self.assertFalse(result[0])
            fetch.assert_not_called()

    def test_nt_manual_check_uses_table_and_hides_changelog_when_disabled(self):
        checker = UpdateChecker("3.8.8")
        config = {
            "methd": "nt", "version": "3.8.9", "update_strategy": "manual",
            "file_size_bytes": "128", "file_hash": "ab" * 32, "download_url": "https://example.test/tool.exe",
            "show_change": "false", "changelog": "隐藏这行",
        }
        manifest = VersionInfo({"version": "3.8.9", "download_url": "https://example.test/tool.exe"})
        with patch.object(checker, "_fetch_version_info", return_value=manifest) as fetch, \
                patch.object(checker, "_is_version_skipped", return_value=False):
            has_update, info, _ = checker.check_update_force_refresh(config=config)

        fetch.assert_not_called()
        self.assertTrue(has_update)
        self.assertEqual(("manual", False, []), (info.update_strategy, info.show_change, info.changelog))

    def test_nt_changelog_splits_semicolon_and_legacy_newline_separators(self):
        checker = UpdateChecker("3.8.8")
        with patch.object(checker, "_is_version_skipped", return_value=False):
            for changelog in ("修复甲；优化乙", "修复甲;优化乙", "修复甲\n优化乙"):
                with self.subTest(changelog=changelog):
                    has_update, info, _ = checker._get_nt_version_info(
                        {**self.release, "changelog": changelog, "show_change": "true"},
                        automatic=False,
                    )
                    self.assertTrue(has_update)
                    self.assertEqual(["修复甲", "优化乙"], info.changelog)

    def test_incomplete_nt_snapshot_falls_back_to_remote_manifest(self):
        checker = UpdateChecker("3.8.8")
        manifest = VersionInfo({"version": "3.8.7", "download_url": "https://example.test/tool.exe"})
        with patch.object(checker, "_fetch_version_info", return_value=manifest) as fetch:
            has_update, _, _ = checker.check_update(config={
                "methd": "nt", "version": "3.8.9", "update_strategy": "auto",
            })
        fetch.assert_called_once_with()
        self.assertFalse(has_update)

    def test_invalid_release_never_replaces_last_good_snapshot(self):
        checker = UpdateChecker("3.8.9")
        with patch.object(update_checker_module, "read_nt_update_config", return_value=self.release) as read, \
                patch.object(checker, "_is_version_skipped", return_value=False), \
                patch.object(checker, "_fetch_version_info") as fetch:
            UpdateChecker.get_session_config()
            timestamp = UpdateChecker._session_config_at
            for key, bad in (("version", "oops"), ("download_url", "bad"),
                             ("file_hash", "0"), ("file_size_bytes", "0"), ("methd", "")):
                for value in (bad, "  "):
                    with self.subTest(key=key, value=value):
                        read.return_value = dict(self.release, **{key: value})
                        available, info, _ = checker.check_update_force_refresh()
                        self.assertTrue(available)
                        self.assertEqual(info.version, "3.8.10")
                        self.assertEqual(UpdateChecker._session_config, self.release)
                        self.assertEqual(UpdateChecker._session_config_at, timestamp)
            fetch.assert_not_called()

    def test_configured_interval_controls_both_caches(self):
        checker = UpdateChecker("3.8.9")
        with (
            patch.object(update_checker_module, "monotonic", return_value=0) as clock,
            patch.object(update_checker_module, "read_nt_update_config") as read,
        ):
            for method in ("nt", "vs"):
                with self.subTest(method=method):
                    clock.return_value = 0
                    read.reset_mock()
                    read.return_value = dict(self.release, methd=method, check_interval=" 0.5 ")
                    UpdateChecker.get_session_config(refresh=True)
                    checker._save_cache({"version": "3.8.10"})
                    clock.return_value = 1799
                    UpdateChecker.get_session_config()
                    self.assertIsNotNone(checker._load_cache())
                    read.assert_called_once_with()
                    clock.return_value = 1800
                    self.assertIsNone(checker._load_cache())
                    UpdateChecker.get_session_config()
                    self.assertEqual(read.call_count, 2)

    def test_disabled_interval_can_be_reenabled_by_manual_refresh(self):
        with patch.object(update_checker_module, "read_nt_update_config") as read:
            read.return_value = dict(self.release, check_interval="0")
            UpdateChecker.get_session_config()
            self.assertEqual(UpdateChecker.check_interval_ms(), 0)
            read.return_value = {}
            UpdateChecker.get_session_config(refresh=True)
            self.assertEqual(UpdateChecker.check_interval_ms(), 0)
            read.return_value = {"methd": "vs", "check_interval": "2"}
            UpdateChecker.get_session_config(refresh=True)
            self.assertEqual(UpdateChecker.check_interval_ms(), 7_200_000)

    def test_failed_or_missing_interval_keeps_custom_schedule(self):
        with patch.object(update_checker_module, "read_nt_update_config") as read:
            for method in ("nt", "vs"):
                for result in ({}, dict(self.release, methd=method),
                               dict(self.release, methd=method, check_interval="bad"),
                               dict(self.release, methd=method, check_interval="")):
                    read.return_value = dict(self.release, methd=method, check_interval="0.5")
                    UpdateChecker.get_session_config(refresh=True)
                    self.assertEqual(UpdateChecker.check_interval_ms(), 1_800_000)
                    read.return_value = result
                    UpdateChecker.get_session_config(refresh=True)
                    self.assertEqual(UpdateChecker.check_interval_ms(), 1_800_000)

    def test_first_failed_query_defaults_to_six_hours(self):
        UpdateChecker.get_session_config()
        self.assertEqual(UpdateChecker.check_interval_ms(), 21_600_000)

    def test_positive_intervals_under_five_minutes_use_one_minute(self):
        for hours, expected_ms in (
            ("0", 0), ("0.00000001", 60_000), ("0.01", 60_000),
            ("0.05", 60_000), ("0.08333", 60_000),
            (str(5 / 60), 300_000), ("0.1", 360_000),
        ):
            with self.subTest(hours=hours):
                self.assertEqual(UpdateChecker._parse_interval_ms(hours), expected_ms)

    def test_invalid_interval_uses_six_hours(self):
        for value in (None, "", "abc", "-1", "nan", "inf", "999999999"):
            with self.subTest(value=value):
                UpdateChecker._session_config = {"check_interval": value}
                self.assertEqual(UpdateChecker.check_interval_ms(), 21_600_000)

    def test_periodic_refresh_and_six_hour_expiry(self):
        checker = UpdateChecker("3.8.9")
        with patch.object(update_checker_module, "monotonic", return_value=0) as clock, \
                patch.object(update_checker_module, "read_nt_update_config") as read, \
                patch.object(checker, "_is_version_skipped", return_value=False):
            read.return_value = dict(self.release, version="3.8.9")
            snapshot = UpdateChecker.get_session_config()
            checker.check_update(automatic=True, config=snapshot)
            clock.return_value = 21599
            self.assertFalse(checker.check_update(automatic=True)[0])
            read.assert_called_once_with()
            read.return_value = self.release
            clock.return_value = 21600
            self.assertTrue(checker.check_update(automatic=True)[0])
            self.assertEqual(read.call_count, 2)
            read.return_value = dict(self.release, update_strategy="manual")
            self.assertFalse(checker.check_update_force_refresh(automatic=True)[0])
            self.assertEqual(read.call_count, 3)
            self.assertTrue(UpdateChecker.show_manual_check_button())

    def test_manager_notifies_after_manifest_fallback_and_nt_strategy_change(self):
        from query_tool.utils.update_manager import UpdateManager
        manager = UpdateManager("3.8.10")
        visible = []
        manager.update_strategy_ready.connect(lambda: visible.append(UpdateChecker.show_manual_check_button()))

        def check_now(callback, **kwargs):
            callback(*manager.checker.check_update_force_refresh(**kwargs))

        with patch.object(manager.checker, "check_update_async_force_refresh", check_now), \
                patch.object(update_checker_module, "read_nt_update_config") as read, \
                patch.object(update_checker_module.requests, "get") as get:
            read.return_value = dict(self.release, file_hash="")
            get.return_value.json.return_value = {"version": "3.8.10", "update_strategy": "manual"}
            manager.check_update_async(force_refresh=True)
            read.return_value = self.release
            manager.check_update_async(force_refresh=True)
            self.assertEqual(visible, [True, False])
            self.assertEqual(read.call_count, 2)
            get.assert_called_once()

    def test_nt_recovery_requires_matching_version_size_and_hash(self):
        from query_tool.utils.update_manager import UpdateManager
        from query_tool.utils.update_downloader import UpdateDownloader
        directory = Path(self.temp_dir.name)
        with patch.object(UpdateDownloader, "DOWNLOAD_DIR", directory):
            manager = UpdateManager("3.8.9")
            directory.mkdir(exist_ok=True)
            recovered = []
            offered = []
            manager.download_finished.connect(lambda ok, path: recovered.append((ok, path)))
            manager.update_available.connect(offered.append)

            def check_now(callback, **kwargs):
                callback(*manager.checker.check_update(**kwargs))

            with patch.object(manager.checker, "check_update_async", check_now), \
                    patch.object(manager.checker, "_is_version_skipped", return_value=False):
                (directory / "TPQueryTool_3.8.11.exe").write_bytes(b"exe")
                package = directory / "TPQueryTool_3.8.10.exe"
                for content in (b"", b"wrong size", b"bad", b"exe"):
                    if content:
                        package.write_bytes(content)
                    manager.check_update_async(config=self.release)
                manager.check_update_async(config=dict(self.release, update_strategy="manual"))
            self.assertEqual(len(offered), 3)
            self.assertEqual(recovered, [(True, str(package))])
            self.assertEqual(manager.downloaded_file_path, str(package))

    def test_vs_and_unknown_method_keep_manifest_policy(self):
        checker = UpdateChecker("3.8.8")
        checker._save_cache({"version": "3.8.9", "update_strategy": "prompt", "changelog": "manifest"})
        with patch.object(checker, "_fetch_version_info") as fetch, \
                patch.object(checker, "_is_version_skipped", return_value=False):
            for method in ("vs", "unknown", ""):
                with self.subTest(method=method):
                    has_update, info, _ = checker.check_update(automatic=True, config={
                        "methd": method, "version": "3.8.8", "update_strategy": "manual",
                    })
                    self.assertTrue(has_update)
                    self.assertEqual(("prompt", ["manifest"]), (info.update_strategy, info.changelog))
            fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
