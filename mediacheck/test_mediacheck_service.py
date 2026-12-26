import errno
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mclib

loader = importlib.machinery.SourceFileLoader(
    "mediacheck_cli", str(HERE / "mediacheck"),
)
spec = importlib.util.spec_from_loader(loader.name, loader)
mediacheck = importlib.util.module_from_spec(spec)
loader.exec_module(mediacheck)


class MediacheckContainerTests(unittest.TestCase):
    def test_move_job_falls_back_to_copy_across_mounts(self):
        with tempfile.TemporaryDirectory() as source_dir, tempfile.TemporaryDirectory() as target_dir:
            source = Path(source_dir) / "job.job"
            target = Path(target_dir) / "job.job"
            source.write_text("path=/media/movies/example.mkv\n")
            real_replace = os.replace
            first_call = True

            def replace_with_cross_device(source_path, target_path):
                nonlocal first_call
                if first_call:
                    first_call = False
                    raise OSError(errno.EXDEV, "cross-device move")
                return real_replace(source_path, target_path)

            with patch.object(mediacheck.os, "replace", side_effect=replace_with_cross_device):
                mediacheck.move_job(str(source), str(target))

            self.assertFalse(source.exists())
            self.assertEqual(target.read_text(), "path=/media/movies/example.mkv\n")

    def test_arr_api_urls_use_container_service_addresses_and_basepaths(self):
        with tempfile.TemporaryDirectory() as config_dir:
            Path(config_dir, "mediacheck.yaml").write_text(
                "hook_queues: []\nlibrary_dirs: []\n",
            )
            Path(config_dir, "checkrr.yaml").write_text(
                "arr:\n"
                "  radarr:\n"
                "    address: radarr\n"
                "    port: 7878\n"
                "    baseurl: /radarr/\n"
                "    apikey: test-key\n"
                "    ssl: false\n",
            )

            with patch.object(mclib, "CONFIG_DIR", config_dir):
                config = mclib.load_config()

            self.assertEqual(
                config["arr"]["radarr"]["url"],
                "http://radarr:7878/radarr/api/v3",
            )
            self.assertEqual(config["arr"]["radarr"]["key"], "test-key")

    def test_bazarr_url_can_be_overridden_for_container_network(self):
        with tempfile.TemporaryDirectory() as config_dir:
            Path(config_dir, "mediacheck.yaml").write_text(
                "identity:\n"
                "  bazarr:\n"
                "    url: http://127.0.0.1:6767\n"
                "    config_file: /run/secrets/bazarr.yaml\n"
                "hook_queues: []\nlibrary_dirs: []\n",
            )
            Path(config_dir, "checkrr.yaml").write_text("arr: {}\n")

            with (
                patch.object(mclib, "CONFIG_DIR", config_dir),
                patch.dict(os.environ, {"MEDIACHECK_BAZARR_URL": "http://bazarr:6767"}),
            ):
                config = mclib.load_config()

        self.assertEqual(config["identity"]["bazarr"]["url"], "http://bazarr:6767")

    def test_import_identity_runs_when_library_backfill_is_disabled(self):
        state = {"files": {}}
        config = {
            "host_media_root": "/media",
            "arr_media_root": "/media",
            "identity": {
                "enabled": False,
                "on_import": True,
                "use_audio": True,
            },
        }
        with (
            patch.object(mediacheck.os.path, "exists", return_value=True),
            patch.object(mediacheck, "fingerprint", return_value={"size": 1}),
            patch.object(mediacheck, "fix_stage", return_value=("ok", "unchanged")),
            patch.object(mediacheck, "identity_stage") as identity_stage,
            patch.object(mediacheck, "log"),
        ):
            mediacheck.hook_job(
                {"app": "radarr", "path": "/media/movie.mkv"},
                state,
                config,
            )

        identity_stage.assert_called_once()

    def test_disabled_on_import_does_not_run_identity(self):
        state = {"files": {}}
        config = {
            "host_media_root": "/media",
            "arr_media_root": "/media",
            "identity": {
                "enabled": True,
                "on_import": False,
                "use_audio": True,
            },
        }
        with (
            patch.object(mediacheck.os.path, "exists", return_value=True),
            patch.object(mediacheck, "fingerprint", return_value={"size": 1}),
            patch.object(mediacheck, "fix_stage", return_value=("ok", "unchanged")),
            patch.object(mediacheck, "identity_stage") as identity_stage,
            patch.object(mediacheck, "log"),
        ):
            mediacheck.hook_job(
                {"app": "radarr", "path": "/media/movie.mkv"},
                state,
                config,
            )

        identity_stage.assert_not_called()


class DebugarrOutageTests(unittest.TestCase):
    """Debugarr restarting or not up yet is waited out, not treated as a crash."""

    def run_reviews(self, state, listing):
        logged, pending = [], []
        with (
            patch.object(mediacheck, "lock", return_value=object()),
            patch.object(mediacheck, "load_state", return_value=state),
            patch.object(mediacheck, "save_state"),
            patch.object(mediacheck, "log", side_effect=logged.append),
            patch.object(mediacheck, "complete_pending_identity_replacements",
                         side_effect=lambda *a, **k: pending.append(1)),
            patch.object(mclib, "list_identity_review_decisions", side_effect=listing),
        ):
            mediacheck.cmd_reviews(None, {})
        return logged, pending

    def test_an_unreachable_debugarr_is_logged_once_and_nothing_else_is_tried(self):
        import urllib.error

        def down(cfg):
            raise urllib.error.URLError(OSError(113, "No route to host"))

        state = {"files": {}}
        first, pending = self.run_reviews(state, down)
        second, _ = self.run_reviews(state, down)
        self.assertEqual(len(first), 1)
        self.assertIn("can't be reached", first[0])
        self.assertEqual((second, pending), ([], []))
        self.assertTrue(mediacheck.DEBUGGARR_UNREACHABLE)

        back, pending = self.run_reviews(state, lambda cfg: [])
        self.assertEqual(back, ["Debuggarr is reachable again"])
        self.assertEqual(pending, [1])
        self.assertFalse(mediacheck.DEBUGGARR_UNREACHABLE)
        self.assertNotIn("debuggarr_unreachable", state)

    def test_a_refusal_is_still_an_error(self):
        import io
        import urllib.error

        def refused(cfg):
            raise urllib.error.HTTPError("http://debugarr.invalid/api/reviews", 403, "Forbidden", {}, io.BytesIO(b""))

        with self.assertRaises(urllib.error.HTTPError):
            self.run_reviews({"files": {}}, refused)


if __name__ == "__main__":
    unittest.main()
