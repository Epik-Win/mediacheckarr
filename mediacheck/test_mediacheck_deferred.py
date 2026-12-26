import contextlib
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import mclib

TEST_CONFIG = tempfile.TemporaryDirectory()
mclib.CONFIG_DIR = TEST_CONFIG.name
mclib.DATA_DIR = TEST_CONFIG.name
mclib.LOGFILE = str(Path(TEST_CONFIG.name) / "mediacheck.log")
mclib.IDENTITY_LOG = str(Path(TEST_CONFIG.name) / "identity_check.log")
Path(TEST_CONFIG.name, "mediacheck.yaml").write_text(
    "identity:\n"
    "  audio_sample_minutes: 30\n"
    "  minimum_transcript_words: 50\n"
    "  minimum_reference_words: 50\n"
    "  match_threshold_pct: 15\n"
    "  movie_runtime_tolerance_pct: 25\n"
    "  bazarr:\n"
    "    url: http://localhost:6767\n"
    "    reference_provider: subvault\n"
    "    minimum_candidate_score: 70\n"
    "    max_episode_reference_tries: 6\n"
    "    minimum_movie_candidate_score: 70\n"
    "    movie_reference_providers: [subtitlecat, yifysubtitles]\n",
)
Path(TEST_CONFIG.name, "checkrr.yaml").write_text("arr: {}\n")
import identity_check

loader = importlib.machinery.SourceFileLoader(
    "mediacheck_deferred_test", str(HERE / "mediacheck"),
)
spec = importlib.util.spec_from_loader(loader.name, loader)
mediacheck = importlib.util.module_from_spec(spec)
loader.exec_module(mediacheck)


class MediaCheckDeferredTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.deferred_dir = os.path.join(self.tempdir.name, "hook-deferred")
        os.makedirs(self.deferred_dir)
        deferred_patch = patch.object(mediacheck, "HOOK_DEFERRED", self.deferred_dir)
        deferred_patch.start()
        self.addCleanup(deferred_patch.stop)

    def test_rate_limit_expires_even_if_provider_is_still_unavailable(self):
        now = 2_000_000_000
        job = Path(self.deferred_dir) / "episode.job"
        job.write_text(
            "\n".join(
                (
                    "path=/media/tv/Example/Example.S01E01.mkv",
                    "queue=/queue",
                    "defer_reason=RATE_LIMITED",
                    f"first_rate_limited_at={now - 24 * 60 * 60 - 1}",
                    f"not_before={now + 60 * 60}",
                )
            ) + "\n"
        )

        with patch.object(mediacheck.time, "time", return_value=now), patch.object(
            mediacheck, "bazarr_throttled"
        ) as throttled:
            due, waiting = mediacheck.due_deferred_jobs(
                {"identity": {"max_reference_wait_hours": 24}}
            )

        self.assertEqual(due, [str(job)])
        self.assertTrue(waiting)
        self.assertIn("accept_unverified", mediacheck.read_job(str(job)))
        throttled.assert_not_called()

    def test_expired_import_is_accepted_without_another_identity_check(self):
        path = Path(self.tempdir.name) / "sample.mkv"
        path.touch()
        state = {"files": {str(path): {}}}
        fields = {
            "path": str(path),
            "app": "sonarr",
            "accept_unverified": "subtitle sources remained unavailable for 24 hours",
        }
        cfg = {
            "arr_media_root": "/media/",
            "host_media_root": "/media/",
            "identity": {"on_import": True, "use_audio": True},
        }

        with (
            patch.object(mediacheck, "fingerprint", return_value={"size": 1, "mtime": 1}),
            patch.object(mediacheck, "fix_stage", return_value=("ok", None)),
            patch.object(mediacheck, "run_identity") as run_identity,
            patch.object(mediacheck, "log"),
        ):
            result, _ = mediacheck.hook_job(fields, state, cfg)

        self.assertIsNone(result)
        self.assertEqual(
            state["files"][str(path)]["identity"]["result"], "UNVERIFIABLE"
        )
        run_identity.assert_not_called()

    def test_final_reference_download_failure_is_unverifiable_not_a_review(self):
        path = "/media/tv/Example/Example.S01E01.mkv"
        state = {"files": {}}
        with (
            patch.object(
                mediacheck,
                "run_identity",
                return_value=(
                    "DOWNLOAD_FAILED",
                    "subtitle downloads failed",
                    "VERDICT: REFERENCE_DOWNLOAD_FAILED - subtitle downloads failed",
                ),
            ),
            patch.object(mediacheck, "log"),
            patch.object(mediacheck, "flag_identity_review") as flag_review,
        ):
            result = mediacheck.identity_stage(
                path, state, {}, allow_audio=False, final_try=True
            )

        self.assertEqual(result, "UNVERIFIABLE")
        self.assertEqual(state["files"][path]["identity"]["result"], "UNVERIFIABLE")
        flag_review.assert_not_called()

    def test_subvault_candidate_is_preferred_and_downloaded_through_bazarr(self):
        identity = {
            "series_id": 37,
            "episode_id": 4845,
            "reference_language": {
                "name": "English",
                "code2": "en",
                "code3": "eng",
            },
        }
        candidates = [
            {"provider": "opensubtitlescom", "language": "en", "score": 95},
            {"provider": "subvault", "language": "en", "score": 70},
        ]

        def request(*args, **kwargs):
            return {"data": candidates}

        @contextlib.contextmanager
        def profile(*args, **kwargs):
            yield request

        with (
            patch.dict(
                identity_check._IDENTITY["bazarr"],
                {
                    "reference_provider": "subvault",
                    "minimum_candidate_score": 70,
                    "max_episode_reference_tries": 6,
                },
            ),
            patch.object(identity_check, "bazarr_validation_profile", profile),
            patch.object(identity_check, "validation_profile_name", return_value="test"),
            patch.object(
                identity_check,
                "_download_via_bazarr",
                return_value="1\n00:00:01,000 --> 00:00:02,000\nDialogue",
            ) as download,
            patch.object(identity_check, "log"),
        ):
            _, candidate = next(identity_check.iter_episode_references(identity))

        self.assertEqual(candidate["provider"], "subvault")
        download.assert_called_once()

    def test_bazarr_status_failure_is_deferred_as_source_unavailable(self):
        failures = (
            OSError("Bazarr unavailable"),
            urllib.error.HTTPError(
                "http://bazarr:6767/api/providers",
                401,
                "Unauthorized",
                None,
                None,
            ),
        )
        for failure in failures:
            with (
                self.subTest(failure=type(failure).__name__),
                patch.object(
                    identity_check,
                    "bazarr_throttled_providers",
                    side_effect=failure,
                ),
                patch.object(identity_check.ReferenceSearch, "rate_limited", []),
                patch.object(identity_check.ReferenceSearch, "download_failures", 0),
                patch.object(identity_check, "log"),
            ):
                with self.assertRaises(SystemExit) as result:
                    identity_check.no_reference_verdict(
                        "no usable English subtitle", is_tv=True
                    )

                self.assertEqual(
                    result.exception.code,
                    identity_check.REFERENCE_RATE_LIMITED_EXIT,
                )


if __name__ == "__main__":
    unittest.main()
