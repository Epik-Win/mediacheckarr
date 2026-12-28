"""Which audio track of an MKV plays first.

A release with several languages often puts a dub first and marks it as the
default, so everybody hears the dub although the film's own language is in the
file. Plex plays the first audio track, unless the account picks a language by
itself; most other players follow the "default" mark. So both have to be right.

policy.default_audio in mediacheck.yaml lists the languages wanted, best
first; "original" is the title's own language as Radarr or Sonarr know it.
The first of them the file has becomes the first and the default track. Only
the file's track list changes: the "default" and "forced" marks (mkvpropedit)
and the order (mkv_tracks.py). Nothing is re-encoded, copied or removed, and
every language stays selectable.

Left alone: files that already start in the language wanted, files that have
none of them, and containers other than MKV. Commentary and audio description
are never chosen.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile

import mkv_tracks

ORIGINAL = "original"
# Title of the track fix_mkv_audio.sh adds: the one to prefer in its language.
COMPATIBLE = "AAC (Plex-compatible)"
_SPECIAL = re.compile(r"comment|kommentar|descri|\bad\b|\bdvs\b|visually|isolated score", re.IGNORECASE)
_SPECIAL_MARKS = ("comment", "visual_impaired", "descriptions")

# Radarr's and Sonarr's language names, and the codes a track may carry.
_CODES = {
    "albanian": "sq sqi alb", "arabic": "ar ara", "bengali": "bn ben", "bosnian": "bs bos", "bulgarian": "bg bul",
    "catalan": "ca cat", "chinese": "zh zho chi cmn yue", "croatian": "hr hrv", "czech": "cs ces cze",
    "danish": "da dan", "dutch": "nl nld dut", "english": "en eng", "estonian": "et est", "finnish": "fi fin",
    "flemish": "nl nld dut vls", "french": "fr fra fre", "georgian": "ka kat geo", "german": "de deu ger",
    "greek": "el ell gre", "hebrew": "he heb iw", "hindi": "hi hin", "hungarian": "hu hun",
    "icelandic": "is isl ice", "indonesian": "id ind", "italian": "it ita", "japanese": "ja jpn",
    "kannada": "kn kan", "korean": "ko kor", "latvian": "lv lav", "lithuanian": "lt lit",
    "macedonian": "mk mkd mac", "malayalam": "ml mal", "marathi": "mr mar", "mongolian": "mn mon",
    "norwegian": "no nor nb nob nn nno", "persian": "fa fas per", "polish": "pl pol", "portuguese": "pt por",
    "romanian": "ro ron rum", "russian": "ru rus", "serbian": "sr srp", "slovak": "sk slk slo",
    "slovenian": "sl slv", "spanish": "es spa", "swedish": "sv swe", "tagalog": "tl tgl fil", "tamil": "ta tam",
    "telugu": "te tel", "thai": "th tha", "turkish": "tr tur", "ukrainian": "uk ukr", "urdu": "ur urd",
    "vietnamese": "vi vie",
}


def codes_of(name):
    """The codes a track in this language may carry: "Spanish (Latino)" is
    Spanish. Empty for a name that isn't a language ("Unknown")."""
    return set(_CODES.get(re.sub(r"\s*\(.*", "", name or "").strip().lower(), "").split())


def tracks(path):
    """The file's audio tracks in order: {"code", "title", "default", "forced", "special"}."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index:stream_tags=language,title:stream_disposition", "-of", "json", path],
        capture_output=True, text=True, timeout=300, check=True).stdout
    found = []
    for stream in json.loads(out).get("streams", []):
        tags, marks = stream.get("tags") or {}, stream.get("disposition") or {}
        title = tags.get("title") or ""
        found.append({
            "code": re.split(r"[-_]", tags.get("language") or "und")[0].lower(),
            "title": title,
            "default": bool(marks.get("default")),
            "forced": bool(marks.get("forced")),
            "special": bool(_SPECIAL.search(title)) or any(marks.get(m) for m in _SPECIAL_MARKS),
        })
    return found


def _played(audio):
    """The tracks players may start with: the first, and the marked one."""
    return [0, next((i for mark in ("forced", "default") for i, t in enumerate(audio) if t[mark]), 0)]


def choose(audio, languages):
    """The track to play first, or None to leave the file as it is.
    `languages` are names, best first."""
    for name in languages:
        codes = codes_of(name)
        fitting = [i for i, t in enumerate(audio) if t["code"] in codes and not t["special"]]
        if fitting:
            if set(_played(audio)) <= set(fitting):
                return None
            return next((i for i in fitting if audio[i]["title"] == COMPATIBLE), fitting[0])
    return None


def plan(path, wanted, original):
    """(tracks, the one to play first or None). `original` is called for
    the title's own language only when the file has a choice to make."""
    if not path.lower().endswith(".mkv"):
        return [], None
    audio = tracks(path)
    if len({t["code"] for t in audio}) < 2 and not any(t["special"] for t in audio):
        return audio, None
    return audio, choose(audio, [original() if name == ORIGINAL else name for name in wanted])


def _own_copy(path):
    """A file with a second name on disk is still shared, by a torrent that is
    seeding: give the library its own copy, so that only this one changes."""
    # Opened once, never through a link: owner, permissions and content all come from this one file
    try:
        source = open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
    except OSError as e:
        raise RuntimeError(f"could not open the file itself: {e.strerror}") from e
    with source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("not a regular file")
        if info.st_nlink < 2:
            return
        # Written through open handles in a private folder: nobody else who may write beside the file can redirect it
        work = tempfile.mkdtemp(prefix=".mediacheck-copy.", dir=os.path.dirname(path))
        folder = None
        try:
            folder = os.open(work, os.O_DIRECTORY | os.O_NOFOLLOW)
            own = os.fstat(folder)
            if own.st_uid != os.geteuid() or stat.S_IMODE(own.st_mode) != 0o700:
                raise RuntimeError("the work folder is not private")
            out = os.open("copy.tmp", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
            with open(out, "wb") as copy:
                shutil.copyfileobj(source, copy, 1 << 20)
                copy.flush()
                os.fchown(out, info.st_uid, info.st_gid)
                os.fchmod(out, info.st_mode & 0o777)
                os.utime(out, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace("copy.tmp", path, src_dir_fd=folder)
        finally:
            if folder is not None:
                os.close(folder)
            shutil.rmtree(work, ignore_errors=True)


def play_first(path, audio, index):
    """Make this track the first audio track and the only default. Raises
    RuntimeError if the file doesn't read back as intended."""
    _own_copy(path)
    command = ["mkvpropedit", path]
    for i in range(len(audio)):
        command += ["--edit", f"track:a{i + 1}", "--set", f"flag-default={int(i == index)}", "--set", "flag-forced=0"]
    done = subprocess.run(command, capture_output=True, text=True, timeout=600)
    if done.returncode > 1:                             # 1: done, with warnings
        said = (done.stdout + done.stderr).strip().splitlines()
        raise RuntimeError(said[-1] if said else "mkvpropedit failed")
    marked = [dict(t, default=i == index, forced=False) for i, t in enumerate(audio)]

    def check(wanted):
        if tracks(path) != wanted:
            raise RuntimeError("the audio tracks don't read back as intended")
    check(marked)
    if index:
        mkv_tracks.put_first(path, index, lambda: check([marked[index]] + marked[:index] + marked[index + 1:]))


def describe(audio, index):
    """What changes, for the log: "eng (audio track 2) plays first, not fre"."""
    other = next((audio[i]["code"] for i in _played(audio) if audio[i]["code"] != audio[index]["code"]), "commentary")
    return f"{audio[index]['code']} (audio track {index + 1}) plays first, not {other}"
