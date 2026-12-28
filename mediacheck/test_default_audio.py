import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import default_audio
import mclib
import mkv_tracks

loader = importlib.machinery.SourceFileLoader("mediacheck_languages", str(HERE / "mediacheck"))
mediacheck = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(mediacheck)


def track(code, default=False, title="", special=False, forced=False):
    return {"code": code, "title": title, "default": default, "forced": forced, "special": special}


class ChooseTests(unittest.TestCase):
    def test_the_original_language_goes_before_a_dub(self):
        self.assertEqual(default_audio.choose([track("fre", True), track("eng")], ["English"]), 1)
        self.assertEqual(default_audio.choose([track("por", True), track("ara")], ["Arabic", "English"]), 1)

    def test_a_file_that_starts_right_is_left_alone(self):
        self.assertIsNone(default_audio.choose([track("eng"), track("fre")], ["English"]))        # nothing marked: the first
        self.assertIsNone(default_audio.choose([track("eng"), track("fre"), track("eng", True)], ["English"]))

    def test_both_the_first_track_and_the_default_one_have_to_be_right(self):
        self.assertEqual(default_audio.choose([track("fre"), track("eng", True)], ["English"]), 1)
        self.assertEqual(default_audio.choose([track("eng"), track("fre", True)], ["English"]), 0)

    def test_a_forced_dub_is_played_whatever_the_default_is(self):
        self.assertEqual(default_audio.choose([track("ger", forced=True), track("eng", True)], ["English"]), 1)

    def test_the_next_language_when_the_first_is_missing(self):
        self.assertEqual(default_audio.choose([track("ger", True), track("eng")], ["Turkish", "English"]), 1)
        self.assertIsNone(default_audio.choose([track("ger", True), track("ita")], ["Turkish", "English"]))
        self.assertEqual(default_audio.choose([track("ger", True), track("eng")], [None, "English"]), 1)

    def test_commentary_is_never_chosen_and_the_compatible_track_is_preferred(self):
        audio = [track("fre", True), track("eng", special=True), track("eng"),
                 track("eng", title=default_audio.COMPATIBLE)]
        self.assertEqual(default_audio.choose(audio, ["English"]), 3)
        self.assertEqual(default_audio.choose(audio[:3], ["English"]), 2)
        self.assertEqual(default_audio.choose([track("eng", True, special=True), track("eng")], ["English"]), 1)

    def test_names_of_languages(self):
        self.assertEqual(default_audio.codes_of("Spanish (Latino)"), default_audio.codes_of("spanish"))
        self.assertIn("ger", default_audio.codes_of("German"))
        self.assertEqual(default_audio.codes_of("Unknown"), set())
        self.assertEqual(default_audio.codes_of(None), set())


class OriginalLanguageTests(unittest.TestCase):
    CFG = {"host_media_root": "/library/", "arr_media_root": "/media/",
           "arr": {"sonarr": {"url": "http://sonarr", "key": "k"}, "radarr": {"url": "http://radarr", "key": "k"}}}

    def test_asked_once_and_again_for_a_title_added_since(self):
        shows = [{"path": "/media/tv/Example Show", "originalLanguage": {"name": "Turkish"}}]
        calls = []

        def call(self, method, path, body=None, **params):
            calls.append(path)
            return list(shows)
        with patch.object(mclib.Arr, "call", call), patch.object(mclib, "_ORIGINALS", {}):
            for _ in range(2):
                self.assertEqual(mclib.original_language("/library/tv/Example Show/a.mkv", self.CFG), "Turkish")
            self.assertEqual(calls, ["series"])
            shows.append({"path": "/media/tv/Example Show 2", "originalLanguage": {"name": "Korean"}})
            self.assertEqual(mclib.original_language("/library/tv/Example Show 2/a.mkv", self.CFG), "Korean")
            self.assertIsNone(mclib.original_language("/library/tv/Unlisted/a.mkv", self.CFG))


class LibraryNotVisibleTests(unittest.TestCase):
    def test_imports_wait_and_the_admin_hears_once(self):
        with tempfile.TemporaryDirectory() as root:
            job = Path(root) / "a.job"
            job.write_text("app=sonarr\npath=/media/tv/a.mkv\n")
            cfg = {"library_dirs": [root + "/tv"], "hook_queues": [root]}
            with patch.object(mediacheck, "alert_admin") as alert, patch.object(mediacheck, "log"), \
                    patch.object(mediacheck, "_library_missed", False), patch.object(mediacheck, "lock") as lock:
                self.assertEqual([mediacheck.cmd_hook(None, cfg) for _ in range(3)], [1, 1, 1])
                alert.assert_called_once()
                lock.assert_not_called()
                self.assertTrue(job.exists())
                os.mkdir(root + "/tv")
                self.assertTrue(mediacheck.library_visible(cfg))


@unittest.skipUnless(shutil.which("mkvpropedit") and shutil.which("ffmpeg"), "needs mkvtoolnix and ffmpeg")
class RealFileTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.folder = Path(self.root.name, "tv", "Example Show")
        self.folder.mkdir(parents=True)
        self.cfg = {"policy": {"default_audio": ["original", "English"]}, "library_dirs": [self.root.name + "/tv"],
                    "host_media_root": self.root.name + "/", "arr_media_root": "/media/"}
        for name, value in (("LOGFILE", self.root.name + "/log"), ("original_language", lambda path, cfg: "English")):
            patcher = patch.object(mclib, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def film(self, name, *audio, video=("libx264", "yuv420p")):
        """A two-second MKV with one (language, codec, title, disposition) per audio track."""
        path = self.folder / name
        command = ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=d=2:s=128x72:r=10",
                   "-f", "lavfi", "-i", "sine=d=2", "-map", "0:v"] + ["-map", "1:a"] * len(audio)
        command += ["-c:v", video[0], "-pix_fmt", video[1], "-ac", "6"]
        for i, (code, codec, title, marks) in enumerate(audio):
            command += [f"-c:a:{i}", codec, f"-metadata:s:a:{i}", f"language={code}", f"-metadata:s:a:{i}", f"title={title}",
                        f"-disposition:a:{i}", marks]
        subprocess.run(command + [str(path)], check=True)
        return str(path)

    def test_only_the_marks_change(self):
        path = self.film("a.mkv", ("fre", "ac3", "French", "default+forced"), ("eng", "ac3", "Commentary", "0"),
                         ("eng", "ac3", "", "0"))

        def sound(*order):
            """What each track holds, picture included: a checksum per track."""
            maps = [part for i in order for part in ("-map", f"0:a:{i}")]
            out = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-map", "0:v", *maps, "-c", "copy", "-f", "streamhash", "-"],
                                 capture_output=True, text=True, check=True).stdout
            return [line.split("=")[1] for line in out.splitlines()]
        before, size = sound(2, 0, 1), os.stat(path).st_size
        self.assertEqual(mediacheck.language_stage(path, self.cfg), "eng (audio track 3) plays first, not fre")
        self.assertEqual([(t["code"], t["title"], t["default"], t["forced"]) for t in default_audio.tracks(path)],
                         [("eng", "", True, False), ("fre", "French", False, False), ("eng", "Commentary", False, False)])
        self.assertEqual(sound(0, 1, 2), before)
        self.assertAlmostEqual(os.stat(path).st_size, size, delta=4096)
        info = subprocess.run(["mkvmerge", "-J", path], capture_output=True, text=True)
        self.assertEqual((info.returncode, json.loads(info.stdout)["errors"], json.loads(info.stdout)["warnings"]), (0, [], []))
        self.assertEqual(mediacheck.language_stage(path, self.cfg), "")                      # once is enough

    def test_a_list_that_reads_back_wrong_is_put_back(self):
        path = self.film("a.mkv", ("fre", "ac3", "", "default"), ("eng", "ac3", "", "0"))
        before = Path(path).read_bytes()
        with self.assertRaises(ZeroDivisionError):
            mkv_tracks.put_first(path, 1, lambda: 1 / 0)
        self.assertEqual(Path(path).read_bytes(), before)
        for wrong in (2, -1):
            with self.assertRaises(mkv_tracks.NotUnderstood):
                mkv_tracks.put_first(path, wrong, lambda: None)
        for junk in (b"", b"RIFF not a film", before[:60], before[:4] + b"\x00" * 200):
            Path(path).write_bytes(junk)
            with self.assertRaises(mkv_tracks.NotUnderstood):
                mkv_tracks.put_first(path, 1, lambda: None)
            self.assertEqual(Path(path).read_bytes(), junk)

    def test_a_list_an_editor_moved_to_the_end_of_the_file(self):
        path = self.film("a.mkv", ("fre", "ac3", "", "default"), ("eng", "ac3", "", "0"))
        subprocess.run(["mkvpropedit", path, "--edit", "track:a1", "--set", "name=" + "x" * 9000], check=True, capture_output=True)
        self.assertTrue(mediacheck.language_stage(path, self.cfg))
        self.assertEqual([t["code"] for t in default_audio.tracks(path)], ["eng", "fre"])

    def test_a_seeding_copy_stays_as_it_was(self):
        path = self.film("a.mkv", ("fre", "ac3", "", "default"), ("eng", "ac3", "", "0"))
        seeding = self.root.name + "/seeding.mkv"
        os.link(path, seeding)
        os.chmod(path, 0o640)
        before = Path(seeding).read_bytes()
        self.assertTrue(mediacheck.language_stage(path, self.cfg))
        self.assertEqual(Path(seeding).read_bytes(), before)
        self.assertEqual((os.stat(path).st_nlink, sorted(os.listdir(self.folder))), (1, ["a.mkv"]))
        self.assertEqual(os.stat(path).st_mode & 0o7777, 0o640)

    def test_a_link_to_another_file_is_left_alone(self):
        path = self.film("a.mkv", ("fre", "ac3", "", "default"), ("eng", "ac3", "", "0"))
        elsewhere = self.root.name + "/elsewhere.mkv"
        os.rename(path, elsewhere)
        os.symlink(elsewhere, path)
        before = Path(elsewhere).read_bytes()
        self.assertEqual(mediacheck.language_stage(path, self.cfg), "")
        self.assertEqual((Path(elsewhere).read_bytes(), os.path.islink(path)), (before, True))
        self.assertEqual(sorted(os.listdir(self.folder)), ["a.mkv"])

    def test_the_compatible_track_is_made_from_the_language_played(self):
        path = self.film("a.mkv", ("fre", "aac", "", "default"), ("eng", "eac3", "", "0"), video=("libx265", "yuv420p10le"))
        state = {"files": {}, "backups": {}}
        status, why = mediacheck.fix_stage(path, state, self.cfg, rescan=False)
        audio = default_audio.tracks(path)
        self.assertEqual(status, "fixed", why)
        self.assertEqual([(t["code"], t["title"], t["default"]) for t in audio],
                         [("eng", default_audio.COMPATIBLE, True), ("eng", "", False), ("fre", "", False)])
        self.assertEqual(mediacheck.fix_stage(path, state, self.cfg, rescan=False)[0], "ok")

    def test_the_whole_library_with_and_without_a_dry_run(self):
        wrong = self.film("a.mkv", ("fre", "ac3", "", "default"), ("eng", "ac3", "", "0"))
        right = self.film("b.mkv", ("eng", "ac3", "", "default"), ("fre", "ac3", "", "0"))
        single = self.film("c.mkv", ("fre", "ac3", "", "default"))
        stamps = {p: os.stat(p).st_mtime_ns for p in (wrong, right, single)}
        with patch.object(mediacheck, "STATE_FILE", self.root.name + "/state.json"), \
                patch.object(mediacheck, "LOCK_FILE", self.root.name + "/lock"), \
                patch.object(mclib, "locate", return_value={"title": "x"}), patch.object(mclib, "rescan") as rescan, \
                patch("builtins.print"):
            mediacheck.cmd_languages(types.SimpleNamespace(dry_run=True), self.cfg)
            self.assertEqual({p: os.stat(p).st_mtime_ns for p in stamps}, stamps)
            rescan.assert_not_called()
            mediacheck.cmd_languages(types.SimpleNamespace(dry_run=False), self.cfg)
            rescan.assert_called_once()
            self.assertEqual(list(json.loads(Path(self.root.name, "state.json").read_text())["files"]), [wrong])
        self.assertEqual({p for p in stamps if os.stat(p).st_mtime_ns != stamps[p]}, {wrong})

    def test_an_unreachable_arr_changes_nothing(self):
        path = self.film("a.mkv", ("fre", "ac3", "", "default"), ("eng", "ac3", "", "0"))
        with patch.object(mclib, "original_language", side_effect=OSError("no route")) as asked, \
                patch.object(mediacheck, "LANGUAGE_WAIT_SECONDS", 0):
            self.assertEqual(mediacheck.language_stage(path, self.cfg), "")
            self.assertEqual(asked.call_count, mediacheck.LANGUAGE_TRIES)
        self.assertEqual(default_audio.tracks(path)[0]["code"], "fre")


if __name__ == "__main__":
    unittest.main()
