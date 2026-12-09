import os
from typing import Optional

# Container check for the uploaded file (reads only the box headers, never the media data).
#
# A fragmented MP4 (a small `moov` followed by hundreds of `moof`+`mdat` pairs; typical for downloads from video sites,
# live recordings, some editors) has no complete index. A browser needs the whole file to learn the duration and to seek:
# the player shows length 0 and reads the file piece by piece (hundreds of Range requests) for minutes, on every page load.
# The same happens when the `moov` box is stored after the `mdat` box (no "faststart").
# Both are cured without re-encoding: `ffmpeg -c copy -movflags +faststart`.

_MAX_BOXES = 200000


def mp4_needs_remux(path: str) -> Optional[str]:
    """
    Returns the reason ("fragmented" / "moov_after_mdat") when the file is an MP4/MOV that should be rewritten
    with the index in front, otherwise None (a normal MP4, a real WebM, an unknown or damaged file - left as is).
    """
    try:
        total = os.path.getsize(path)
        with open(path, "rb") as f:
            pos = 0
            first = True
            seen_mdat = False
            moov_late = False
            for _ in range(_MAX_BOXES):
                if pos + 8 > total:
                    break
                f.seek(pos)
                hdr = f.read(8)
                if len(hdr) < 8:
                    break
                size = int.from_bytes(hdr[:4], "big")
                typ = hdr[4:8]
                if first:
                    if typ not in (b"ftyp", b"styp"):
                        return None  # not an ISO base media file (WebM/Matroska, etc.)
                    first = False
                if size == 1:
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    size = int.from_bytes(ext, "big")
                elif size == 0:
                    size = total - pos
                if size < 8:
                    break
                if typ == b"moof":
                    return "fragmented"
                if typ == b"mdat":
                    seen_mdat = True
                elif typ == b"moov" and seen_mdat:
                    moov_late = True
                pos += size
            return "moov_after_mdat" if moov_late else None
    except Exception:
        return None
