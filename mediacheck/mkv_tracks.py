"""Change the order in which an MKV lists its audio tracks, in place.

The list is one element near the start of the file ("Tracks") with an entry
per track. Each entry carries its track's number, and the audio itself refers
to that number, so the entries can change places without anything else moving:
the element keeps its size, and only its few kilobytes are written.

The layout is described in RFC 9559 (Matroska) and RFC 8794 (EBML).
"""
import os
import zlib

EBML, SEGMENT, TRACKS, CLUSTER = 0x1A45DFA3, 0x18538067, 0x1654AE6B, 0x1F43B675
SEEK_HEAD, SEEK, SEEK_ID, SEEK_POSITION = 0x114D9B74, 0x4DBB, 0x53AB, 0x53AC
TRACK_ENTRY, TRACK_TYPE, CRC32 = 0xAE, 0x83, 0xBF
AUDIO = 2
LARGEST = 64 * 1024 * 1024                              # no track list comes near this (codec data included)


class NotUnderstood(RuntimeError):
    """The file isn't laid out the way this module expects; it is untouched."""


def _number(data, at, keep_marker):
    """(value, next position) of the variable-length number at `at`; the value
    is None for a size that is marked unknown."""
    if at >= len(data) or not data[at]:
        raise NotUnderstood("a broken element")
    length = 9 - data[at].bit_length()
    raw = data[at:at + length]
    if len(raw) < length:
        raise NotUnderstood("an element that is cut off")
    value = int.from_bytes(raw, "big")
    if not keep_marker:
        value &= (1 << (7 * length)) - 1
        if value == (1 << (7 * length)) - 1:
            value = None
    return value, at + length


def _children(data, start=0):
    """(id, where the element starts, where its content starts, where it ends)
    of the elements in `data`."""
    at = start
    while at < len(data):
        element, body = _number(data, at, True)
        size, body = _number(data, body, False)
        if size is None or body + size > len(data):
            raise NotUnderstood("an element larger than what holds it")
        yield element, at, body, body + size
        at = body + size


def _header(fh, at):
    fh.seek(at)
    data = fh.read(12)
    element, body = _number(data, 0, True)
    size, body = _number(data, body, False)
    return element, at + body, size


def _find(fh):
    """(where the content of the track list starts, its size)."""
    end = os.fstat(fh.fileno()).st_size
    element, body, size = _header(fh, 0)
    if element != EBML or size is None:
        raise NotUnderstood("not a Matroska file")
    element, segment, _size = _header(fh, body + size)
    if element != SEGMENT:
        raise NotUnderstood("no segment")
    at, found, listed = segment, [], []
    while at < end:
        element, body, size = _header(fh, at)
        if element == CLUSTER or size is None:
            break
        if element == TRACKS:
            found.append((body, size))
        elif element == SEEK_HEAD and size < LARGEST:
            fh.seek(body)
            data = fh.read(size)
            for kind, _s, inner, stop in _children(data):
                if kind == SEEK:
                    part = {k: data[b:e] for k, _s2, b, e in _children(data[:stop], inner)}
                    if part.get(SEEK_ID) == TRACKS.to_bytes(4, "big"):
                        listed.append(segment + int.from_bytes(part.get(SEEK_POSITION, b""), "big"))
        at = body + size
    if not found:                                       # an edited file may keep it at the end
        for at in listed:
            element, body, size = _header(fh, at)
            if element == TRACKS and size is not None:
                found.append((body, size))
    if len(found) != 1 or found[0][1] > LARGEST:
        raise NotUnderstood(f"{len(found)} track lists")
    return found[0]


def _is_audio(entry_body):
    return any(kind == TRACK_TYPE and int.from_bytes(entry_body[b:e], "big") == AUDIO
               for kind, _s, b, e in _children(entry_body))


def reordered(content, first):
    """The track list with its audio track number `first` (from 0) before the
    other audio tracks; every other track keeps its place."""
    parts = [(kind, content[s:e], content[b:e]) for kind, s, b, e in _children(content)]
    places = [i for i, (kind, _whole, body) in enumerate(parts) if kind == TRACK_ENTRY and _is_audio(body)]
    if not 0 <= first < len(places):
        raise NotUnderstood("fewer audio tracks than expected")
    order = [places[first]] + [p for p in places if p != places[first]]
    whole = [p[1] for p in parts]
    for place, source in zip(places, order):
        whole[place] = parts[source][1]
    if parts and parts[0][0] == CRC32:                  # covers everything after it
        checksum = zlib.crc32(b"".join(whole[1:])).to_bytes(4, "little")
        whole[0] = whole[0][:-4] + checksum
    return b"".join(whole)


def put_first(path, first, check):
    """Make audio track number `first` (from 0) the first one. `check` is
    called afterwards; if it raises, the old list is put back."""
    with open(path, "r+b") as fh:
        at, size = _find(fh)
        fh.seek(at)
        before = fh.read(size)
        after = reordered(before, first)
        if len(after) != len(before):
            raise NotUnderstood("the track list would change size")

        def write(data):
            fh.seek(at)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        write(after)
        try:
            check()
        except BaseException:
            write(before)
            raise
