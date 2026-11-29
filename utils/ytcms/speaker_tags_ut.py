"""
Copy speaker spans (<c.spkN>text</c>) from labelled captions into another VTT of the same video
(translations). Cues are matched by their start time, the text of the target is never changed.
"""
import bisect
import re
from typing import Dict, List, Optional, Tuple

_SPK_OPEN_RE = re.compile(r"^\s*<c\.(spk\d+)>")
_SPK_WRAP_RE = re.compile(r"^(\s*)<c\.spk\d+>(.*)</c>(\s*)$", re.S)
_TIMING_RE = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{3})\s*-->")
_BLOCK_SPLIT_RE = re.compile(r"\n{2,}")


def has_speaker_tags(vtt_text: str) -> bool:
    return re.search(r"<c\.spk\d+>", vtt_text or "") is not None


def _start_sec(line: str) -> Optional[float]:
    m = _TIMING_RE.match(line or "")
    if not m:
        return None
    h = int(m.group(1) or 0)
    return h * 3600 + int(m.group(2)) * 60 + int(m.group(3)) + int(m.group(4)) / 1000.0


def _split(text: str):
    t = (text or "").replace("\r\n", "\n").replace("\r", "\n").lstrip("﻿").strip("\n")
    return [b for b in _BLOCK_SPLIT_RE.split(t) if b.strip() != ""]


def _cue_parts(block: str):
    """-> (start_sec, index_of_timing_line, lines) or None for a non-cue block (header, NOTE, STYLE...)."""
    lines = block.split("\n")
    for i, ln in enumerate(lines[:2]):
        s = _start_sec(ln)
        if s is not None:
            return s, i, lines
    return None


def source_speakers(src_vtt: str) -> List[Tuple[float, Optional[str]]]:
    """[(start, "spk1" | None)] for all cues of the source, sorted by start."""
    out: List[Tuple[float, Optional[str]]] = []
    for b in _split(src_vtt)[1:]:
        p = _cue_parts(b)
        if not p:
            continue
        start, ti, lines = p
        payload = "\n".join(lines[ti + 1:])
        m = _SPK_OPEN_RE.match(payload)
        out.append((start, m.group(1) if m else None))
    out.sort(key=lambda x: x[0])
    return out


def copy_speaker_tags(src_vtt: str, dst_vtt: str, tol: float = 0.25, min_match: float = 0.9) -> Tuple[str, Dict]:
    """
    Returns (new_dst_vtt, info). info: cues, matched, tagged, applied, reason.
    Nothing is changed (applied=False) when the source has no speaker spans or when fewer than
    `min_match` of the target cues have a source cue with (almost) the same start time -
    that means the target was made from a different version of the captions.
    """
    info = {"cues": 0, "matched": 0, "tagged": 0, "applied": False, "reason": ""}
    if not has_speaker_tags(src_vtt):
        info["reason"] = "source has no speaker tags"
        return dst_vtt, info

    src = source_speakers(src_vtt)
    starts = [s for s, _ in src]
    if not src:
        info["reason"] = "source has no cues"
        return dst_vtt, info

    blocks = _split(dst_vtt)
    if not blocks or not blocks[0].lstrip().startswith("WEBVTT"):
        info["reason"] = "target is not a WebVTT file"
        return dst_vtt, info

    plan = []  # (block index, timing idx, lines, spk)
    cues = 0
    matched = 0
    for bi, b in enumerate(blocks[1:], start=1):
        p = _cue_parts(b)
        if not p:
            continue
        cues += 1
        start, ti, lines = p
        k = bisect.bisect_left(starts, start)
        best = None
        for j in (k - 1, k):
            if 0 <= j < len(starts) and abs(starts[j] - start) <= tol:
                if best is None or abs(starts[j] - start) < abs(starts[best] - start):
                    best = j
        if best is None:
            continue
        matched += 1
        plan.append((bi, ti, lines, src[best][1]))

    info["cues"], info["matched"] = cues, matched
    if cues == 0 or matched / cues < min_match:
        info["reason"] = "cue times do not match the source captions (translated from another version?)"
        return dst_vtt, info

    tagged = 0
    for bi, ti, lines, spk in plan:
        payload = "\n".join(lines[ti + 1:])
        m = _SPK_WRAP_RE.match(payload)
        if m:                      # already wrapped (the translator kept it): take the plain text
            payload = m.group(1) + m.group(2) + m.group(3)
        if spk:
            payload = f"<c.{spk}>{payload}</c>"
            tagged += 1
        blocks[bi] = "\n".join(lines[: ti + 1] + payload.split("\n"))

    info["tagged"] = tagged
    info["applied"] = True
    return "\n\n".join(blocks) + "\n", info
