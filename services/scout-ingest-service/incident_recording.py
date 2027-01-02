"""Bounded preflight for short incident recordings. This inspects the container, without codec playback."""

import io
import wave
from collections.abc import Iterator


def _boxes(data: memoryview) -> Iterator[tuple[bytes, memoryview]]:
    """ISO BMFF length-delimited boxes. Only bounded, non-fragmented clips."""
    offset = 0
    count = 0
    while offset < len(data):
        size = int.from_bytes(data[offset : offset + 4], "big")
        end = offset + size
        count += 1
        if size < 8 or end > len(data) or count > 2048:
            raise ValueError("invalid box")
        yield bytes(data[offset + 4 : offset + 8]), data[offset + 8 : end]
        offset = end


def _video(data: bytes) -> bool:
    boxes = list(_boxes(memoryview(data)))
    if not boxes or boxes[0][0] != b"ftyp" or len(boxes[0][1]) < 8:
        return False
    if bytes(boxes[0][1][:4]) not in (b"isom", b"iso2", b"mp41", b"mp42", b"avc1"):
        return False
    if not any(k == b"mdat" and len(buf) > 0 for k, buf in boxes):
        return False
    for name, movie in boxes:
        if name != b"moov":
            continue
        for kind, track in _boxes(movie):
            if kind != b"trak":
                continue
            for key, media in _boxes(track):
                if key == b"mdia":
                    children = dict(_boxes(media))
                    if (
                        bytes(children.get(b"hdlr", b"")[8:12]) == b"vide"
                        and children.get(b"mdhd")
                        and children.get(b"minf")
                    ):
                        return True
    return False


def supported_recording(data: bytes, mime: str) -> bool:
    """Verify PCM frames or MP4 video structure, never trust the file name."""
    try:
        if mime == "audio/wav":
            if len(data) < 44 or int.from_bytes(data[4:8], "little") + 8 != len(data):
                return False
            with wave.open(io.BytesIO(data), "rb") as audio:
                n = audio.getnframes()
                width = audio.getsampwidth() * audio.getnchannels()
                return (
                    audio.getnchannels() in (1, 2)
                    and 8000 <= audio.getframerate() <= 96000
                    and 0 < n * width <= len(data)
                    and len(audio.readframes(n)) == n * width
                )
        return mime == "video/mp4" and _video(data)
    except (ValueError, EOFError, wave.Error):
        return False
