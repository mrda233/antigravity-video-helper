# -*- coding: utf-8 -*-
"""Pluggable transcription & alignment adapters (with full AnchorInterpolateAligner)."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import wave
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from .models import SubtitleCue

DEFAULT_QWEN_ALIGNER_PYTHON = r"C:\Users\26966\miniconda3\envs\qwen-align\python.exe"
DEFAULT_QWEN_MODEL_PATH = r"F:\ollama\models\Qwen3-ForcedAligner-0.6B"
QWEN_MAX_SINGLE_PASS_SEC = 270.0
QWEN_TARGET_SEGMENT_SEC = 210.0
QWEN_MAX_SEGMENT_WINDOW_SEC = 285.0
QWEN_ANCHORED_TARGET_SEC = 110.0
QWEN_ANCHORED_EDGE_PAD_SEC = 1.0
QWEN_CONTEXT_MAX_CUES = 2
QWEN_CONTEXT_MAX_SEC = 15.0
QWEN_ANCHORED_MAX_WINDOW_SEC = 270.0
QWEN_UNANCHORED_BUFFER_SEC = 15.0
QWEN_MIN_CUE_DUR_SEC = 0.35

_STAGE_DIR_RE = re.compile(
    r"（[^（）]*）|【[^【】]*】|\([^()]*\)|\[[^\[\]]*\]"
)
_MULTI_WS_RE = re.compile(r"\s+")


def clean_text_for_alignment(text: str) -> str:
    """
    Strip unspoken stage directions (e.g. （小声）, （笑）, （ジングル）, （SE：...）, 【...】)
    and collapse whitespace for forced-alignment input ONLY. Never mutates cue.text_ja.
    """
    s = str(text or "")
    # Iteratively strip nested/adjacent bracketed stage directions
    prev = None
    while prev != s:
        prev = s
        s = _STAGE_DIR_RE.sub(" ", s)
    s = _MULTI_WS_RE.sub(" ", s).strip()
    return s


def plan_qwen_alignment_segments(
    alignable_cues: List[Tuple[SubtitleCue, str]],
    total_duration_sec: float,
    max_single_pass_sec: float = QWEN_MAX_SINGLE_PASS_SEC,
    target_segment_sec: float = QWEN_TARGET_SEGMENT_SEC,
    max_window_sec: float = QWEN_MAX_SEGMENT_WINDOW_SEC,
    anchored_edge_pad_sec: float = QWEN_ANCHORED_EDGE_PAD_SEC,
    unanchored_buffer_sec: float = QWEN_UNANCHORED_BUFFER_SEC,
    anchored_target_sec: float = QWEN_ANCHORED_TARGET_SEC,
    context_max_cues: int = QWEN_CONTEXT_MAX_CUES,
    context_max_sec: float = QWEN_CONTEXT_MAX_SEC,
    anchored_max_window_sec: float = QWEN_ANCHORED_MAX_WINDOW_SEC,
    heading_indices: Optional[List[int]] = None,
) -> List[Dict[str, Any]]:
    """
    Plan audio segmentation windows strictly under Qwen3-ForcedAligner's 300s limit.
    - <= 270s: single full segment [0, total_duration_sec]
    - > 270s with anchors (prefers cue.anchor_sec, falls back to cue.start_sec):
      batch by chapter (heading) + ~110s span, then dynamically borrow 1-2 context cues
      on each side within the same chapter (Context Overlap & Discard), edge pad +-1.0s.
    - > 270s without anchors: batch cues every ~210s by cleaned char weight, +-15s buffer.
    """
    if not alignable_cues:
        return []
    total_dur = max(1.0, round(float(total_duration_sec), 3))

    def _serialize_cues(batch: List[Tuple[SubtitleCue, str]], keep: bool = True) -> List[Dict[str, Any]]:
        return [{"index": c.index, "text_clean": txt, "keep": keep} for c, txt in batch]

    if total_dur <= max_single_pass_sec:
        return [
            {
                "offset_sec": 0.0,
                "end_sec": total_dur,
                "duration_sec": total_dur,
                "cues": _serialize_cues(alignable_cues, keep=True),
            }
        ]

    use_anchor_sec = any(c.anchor_sec is not None for c, _ in alignable_cues)
    has_anchors = use_anchor_sec or any(c.start_sec is not None for c, _ in alignable_cues)
    segments: List[Dict[str, Any]] = []

    if has_anchors:
        def _cue_anchor(c: SubtitleCue) -> Optional[float]:
            return c.anchor_sec if use_anchor_sec else c.start_sec

        # Build estimated anchor time for every alignable cue for batching
        n = len(alignable_cues)
        est_times: List[float] = []
        last_known = 0.0
        for i, (cue, _) in enumerate(alignable_cues):
            raw_t = _cue_anchor(cue)
            if raw_t is not None:
                t = max(0.0, min(total_dur, float(raw_t)))
                last_known = t
                est_times.append(t)
            else:
                # Look ahead for next known anchor
                next_t = total_dur
                for j in range(i + 1, n):
                    nxt_raw = _cue_anchor(alignable_cues[j][0])
                    if nxt_raw is not None:
                        next_t = max(last_known, min(total_dur, float(nxt_raw)))
                        break
                est_times.append(round((last_known + next_t) / 2.0, 3))

        sorted_headings = sorted(int(h) for h in (heading_indices or []))

        def _has_heading_between(prev_idx: int, curr_idx: int) -> bool:
            if not sorted_headings:
                return False
            for h_idx in sorted_headings:
                if prev_idx < h_idx < curr_idx:
                    return True
                if h_idx >= curr_idx:
                    break
            return False

        # Partition into chapters (never cross headings)
        chapters: List[Tuple[int, int]] = []
        ch_start = 0
        for i in range(1, n):
            if _has_heading_between(alignable_cues[i - 1][0].index, alignable_cues[i][0].index):
                chapters.append((ch_start, i))
                ch_start = i
        chapters.append((ch_start, n))

        # Within each chapter, batch cues by ~110s target span
        batches: List[Tuple[int, int, int, int]] = []  # (lo, hi, ch_lo, ch_hi)
        for ch_lo, ch_hi in chapters:
            b_start = ch_lo
            while b_start < ch_hi:
                t0 = est_times[b_start]
                b_end = b_start + 1
                while b_end < ch_hi and (est_times[b_end] - t0) < anchored_target_sec:
                    b_end += 1
                batches.append((b_start, b_end, ch_lo, ch_hi))
                b_start = b_end

        def _compute_window(c_lo: int, c_hi: int) -> Tuple[float, float]:
            w_start = max(0.0, est_times[c_lo] - anchored_edge_pad_sec)
            next_after = est_times[c_hi] if c_hi < n else total_dur
            w_end = min(total_dur, max(w_start + 0.5, next_after + anchored_edge_pad_sec))
            return w_start, w_end

        for lo, hi, ch_lo, ch_hi in batches:
            # Dynamically borrow 1~2 context cues before [lo, hi) within same chapter
            ctx_lo = lo
            if ctx_lo > ch_lo and context_max_cues >= 1:
                ctx_lo -= 1
                left_dur = max(0.0, est_times[lo] - est_times[ctx_lo])
                borrowed_left = 1
                while (
                    borrowed_left < context_max_cues
                    and ctx_lo > ch_lo
                    and left_dur < context_max_sec
                ):
                    ctx_lo -= 1
                    borrowed_left += 1
                    left_dur = max(0.0, est_times[lo] - est_times[ctx_lo])

            # Dynamically borrow 1~2 context cues after [lo, hi) within same chapter
            ctx_hi = hi
            if ctx_hi < ch_hi and context_max_cues >= 1:
                ctx_hi += 1
                right_end = est_times[ctx_hi] if ctx_hi < n else total_dur
                right_dur = max(0.0, right_end - est_times[hi])
                borrowed_right = 1
                while (
                    borrowed_right < context_max_cues
                    and ctx_hi < ch_hi
                    and right_dur < context_max_sec
                ):
                    ctx_hi += 1
                    borrowed_right += 1
                    right_end = est_times[ctx_hi] if ctx_hi < n else total_dur
                    right_dur = max(0.0, right_end - est_times[hi])

            win_start, win_end = _compute_window(ctx_lo, ctx_hi)
            # If window exceeds 270s, shrink borrowed context cues first (never truncate core [lo, hi))
            while (win_end - win_start) > anchored_max_window_sec and (ctx_lo < lo or ctx_hi > hi):
                if ctx_hi > hi and (ctx_lo == lo or (win_end - est_times[hi]) >= (est_times[lo] - win_start)):
                    ctx_hi -= 1
                elif ctx_lo < lo:
                    ctx_lo += 1
                else:
                    break
                win_start, win_end = _compute_window(ctx_lo, ctx_hi)

            if (win_end - win_start) > anchored_max_window_sec:
                win_end = min(total_dur, win_start + anchored_max_window_sec)
            win_dur = round(max(0.5, win_end - win_start), 3)

            seg_cues = [
                {
                    "index": alignable_cues[idx][0].index,
                    "text_clean": alignable_cues[idx][1],
                    "keep": bool(lo <= idx < hi),
                }
                for idx in range(ctx_lo, ctx_hi)
            ]
            segments.append(
                {
                    "offset_sec": round(win_start, 3),
                    "end_sec": round(win_start + win_dur, 3),
                    "duration_sec": win_dur,
                    "cues": seg_cues,
                }
            )
    else:
        weights = [float(max(2, len(txt))) for _, txt in alignable_cues]
        total_w = sum(weights) or 1.0
        n = len(alignable_cues)
        cum_start: List[float] = []
        cum_end: List[float] = []
        acc = 0.0
        for w in weights:
            s = total_dur * (acc / total_w)
            acc += w
            e = total_dur * (acc / total_w)
            cum_start.append(s)
            cum_end.append(e)

        b_start = 0
        while b_start < n:
            prop_s = cum_start[b_start]
            b_end = b_start + 1
            while b_end < n and (cum_end[b_end] - prop_s) <= target_segment_sec:
                b_end += 1
            prop_e = cum_end[b_end - 1]
            win_start = max(0.0, prop_s - unanchored_buffer_sec)
            win_end = min(total_dur, prop_e + unanchored_buffer_sec)
            if win_end - win_start > max_window_sec:
                win_end = min(total_dur, win_start + max_window_sec)
            win_dur = round(max(0.5, win_end - win_start), 3)
            segments.append(
                {
                    "offset_sec": round(win_start, 3),
                    "end_sec": round(win_start + win_dur, 3),
                    "duration_sec": win_dur,
                    "cues": _serialize_cues(alignable_cues[b_start:b_end]),
                }
            )
            b_start = b_end

    return segments


# ---- Audio duration probing (ffprobe -> pure-Python WAV/MP3 -> fallback) ----

# MPEG1 Layer III bitrates (kbps) indexed by 4-bit header value
_MPEG1_L3_BITRATES = (
    0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0
)
# MPEG2 / 2.5 Layer III bitrates (kbps)
_MPEG2_L3_BITRATES = (
    0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0
)
_SAMPLE_RATES = {
    3: (44100, 48000, 32000),  # MPEG1
    2: (22050, 24000, 16000),  # MPEG2
    0: (11025, 12050, 8000),   # MPEG2.5
}


def _estimate_mp3_duration_pure_python(audio_path: Path) -> Optional[float]:
    """Best-effort pure-Python MP3 duration estimator (ID3v2 + Xing/CBR header)."""
    try:
        file_size = audio_path.stat().st_size
        if file_size <= 0:
            return None
        with audio_path.open("rb") as fh:
            head = fh.read(10)
            offset = 0
            if len(head) == 10 and head[:3] == b"ID3":
                # Synchsafe 28-bit integer
                tag_size = (
                    ((head[6] & 0x7F) << 21)
                    | ((head[7] & 0x7F) << 14)
                    | ((head[8] & 0x7F) << 7)
                    | (head[9] & 0x7F)
                )
                offset = 10 + tag_size
            fh.seek(offset)
            buf = fh.read(min(65536, max(4096, file_size - offset)))

        # Scan for first valid MPEG frame sync (11 set bits)
        for i in range(len(buf) - 4):
            b0, b1, b2, b3 = buf[i], buf[i + 1], buf[i + 2], buf[i + 3]
            if b0 != 0xFF or (b1 & 0xE0) != 0xE0:
                continue
            version_id = (b1 >> 3) & 0x03
            layer_id = (b1 >> 1) & 0x03
            bitrate_idx = (b2 >> 4) & 0x0F
            sr_idx = (b2 >> 2) & 0x03
            channel_mode = (b3 >> 6) & 0x03

            if version_id == 1 or layer_id != 1 or bitrate_idx in (0, 15) or sr_idx == 3:
                continue

            sr = _SAMPLE_RATES.get(version_id, (44100, 48000, 32000))[sr_idx]
            samples_per_frame = 1152 if version_id == 3 else 576

            # Check for Xing / Info VBR header inside the first frame
            side_info = (17 if channel_mode == 3 else 32) if version_id == 3 else (9 if channel_mode == 3 else 17)
            xing_off = i + 4 + side_info
            if xing_off + 12 <= len(buf) and buf[xing_off : xing_off + 4] in (b"Xing", b"Info"):
                flags = struct.unpack(">I", buf[xing_off + 4 : xing_off + 8])[0]
                if flags & 0x0001:
                    frames = struct.unpack(">I", buf[xing_off + 8 : xing_off + 12])[0]
                    if frames > 0:
                        return round((frames * samples_per_frame) / float(sr), 3)

            # Fallback to CBR estimate using audio payload bytes
            kbps = _MPEG1_L3_BITRATES[bitrate_idx] if version_id == 3 else _MPEG2_L3_BITRATES[bitrate_idx]
            if kbps > 0:
                audio_bytes = max(0, file_size - (offset + i))
                return round((audio_bytes * 8.0) / (kbps * 1000.0), 3)
    except Exception:
        return None
    return None


def probe_audio_duration(
    audio_path: Optional[str],
    fallback_duration: Optional[float] = None,
    ffprobe_path: Optional[str] = None,
) -> Optional[float]:
    """Probe audio duration: ffprobe -> pure-Python WAV/MP3 -> caller fallback."""
    if audio_path:
        p = Path(audio_path)
        if p.is_file():
            # 1. Try ffprobe
            probe_bin = ffprobe_path or shutil.which("ffprobe")
            if probe_bin:
                try:
                    proc = subprocess.run(
                        [
                            probe_bin,
                            "-v",
                            "error",
                            "-show_entries",
                            "format=duration",
                            "-of",
                            "default=noprint_wrappers=1:nokey=1",
                            str(p),
                        ],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if proc.returncode == 0 and proc.stdout.strip():
                        val = float(proc.stdout.strip())
                        if val > 0:
                            return round(val, 3)
                except Exception:
                    pass

            # 2. Pure-Python WAV
            if p.suffix.lower() == ".wav":
                try:
                    with wave.open(str(p), "rb") as wf:
                        rate = wf.getframerate()
                        frames = wf.getnframes()
                        if rate > 0 and frames > 0:
                            return round(frames / float(rate), 3)
                except Exception:
                    pass

            # 3. Pure-Python MP3 estimate
            if p.suffix.lower() == ".mp3":
                est = _estimate_mp3_duration_pure_python(p)
                if est and est > 0:
                    return est

    if fallback_duration is not None and fallback_duration > 0:
        return round(float(fallback_duration), 3)
    return None


# ---- Transcriber Interfaces (Phase 2/3 Placeholders) ----


class TranscriberAdapter(ABC):
    """Abstract base class for pluggable audio transcription backends."""

    name: str = "base"

    @abstractmethod
    def capabilities(self) -> Dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def transcribe(self, audio_path: str, language: str = "ja", **kwargs: Any) -> List[SubtitleCue]:
        raise NotImplementedError


class InternalAgentTranscriber(TranscriberAdapter):
    """Placeholder adapter for Antigravity native/internal transcription."""

    name = "internal_agent"

    def capabilities(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "implemented": False,
            "status": "reserved_phase_2",
            "description": "Reserved placeholder for Antigravity internal multimodal audio transcription.",
        }

    def transcribe(self, audio_path: str, language: str = "ja", **kwargs: Any) -> List[SubtitleCue]:
        raise NotImplementedError("Reserved for Phase 2/3: InternalAgentTranscriber is not implemented yet.")


class ExternalApiTranscriber(TranscriberAdapter):
    """Placeholder adapter for external ASR API providers."""

    name = "external_api"

    def capabilities(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "implemented": False,
            "status": "reserved_phase_2_3",
            "description": "Reserved placeholder for external ASR API (Whisper / Gemini / OpenAI-compatible).",
        }

    def transcribe(self, audio_path: str, language: str = "ja", **kwargs: Any) -> List[SubtitleCue]:
        raise NotImplementedError("Reserved for Phase 2/3: ExternalApiTranscriber is not implemented yet.")


# ---- Aligner Interfaces ----


class AlignerAdapter(ABC):
    """Abstract base class for pluggable subtitle timestamp aligners."""

    name: str = "base"

    @abstractmethod
    def capabilities(self) -> Dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def align(
        self,
        audio_path: Optional[str],
        cues: List[SubtitleCue],
        duration_sec: Optional[float] = None,
        **kwargs: Any,
    ) -> List[SubtitleCue]:
        raise NotImplementedError


def _cue_weight(cue: SubtitleCue) -> float:
    """Compute character-length weight for interpolation."""
    text = (cue.text_ja or cue.text_zh or "").strip()
    return float(max(4, len(text)))


class AnchorInterpolateAligner(AlignerAdapter):
    """Align subtitle cues using existing [mm:ss] anchors + audio duration, or linear char-weight interpolation."""

    name = "anchor_interpolate"

    def __init__(
        self,
        min_duration: float = 0.8,
        max_duration: float = 8.0,
        gap_sec: float = 0.05,
        default_cps: float = 7.0,
    ) -> None:
        self.min_duration = max(0.1, float(min_duration))
        self.max_duration = max(self.min_duration, float(max_duration))
        self.gap_sec = max(0.0, float(gap_sec))
        self.default_cps = max(1.0, float(default_cps))

    def capabilities(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "implemented": True,
            "status": "ready",
            "supports_anchors": True,
            "supports_unanchored_interpolation": True,
            "min_duration": self.min_duration,
            "max_duration": self.max_duration,
            "gap_sec": self.gap_sec,
        }

    def align(
        self,
        audio_path: Optional[str],
        cues: List[SubtitleCue],
        duration_sec: Optional[float] = None,
        ffprobe_path: Optional[str] = None,
        **kwargs: Any,
    ) -> List[SubtitleCue]:
        if not cues:
            return []

        result = [copy.deepcopy(c) for c in cues]
        probed_total = probe_audio_duration(audio_path, fallback_duration=duration_sec, ffprobe_path=ffprobe_path)

        # Separate timeline cues (dialogue/se/note) from chapter heading cues
        timeline_indices = [i for i, c in enumerate(result) if c.cue_type != "heading"]
        if not timeline_indices:
            return result

        # Determine anchor positions among timeline cues
        anchored_pos: List[int] = [
            pos for pos, idx in enumerate(timeline_indices) if result[idx].start_sec is not None
        ]

        # Estimate total duration if still unknown
        if probed_total is None or probed_total <= 0:
            max_heading_end = max(
                (c.end_sec for c in result if c.cue_type == "heading" and c.end_sec is not None),
                default=0.0,
            )
            max_anchor = max(
                (result[timeline_indices[p]].start_sec or 0.0 for p in anchored_pos),
                default=0.0,
            )
            est_from_chars = sum(_cue_weight(result[i]) / self.default_cps for i in timeline_indices)
            probed_total = max(
                max_heading_end,
                max_anchor + self.max_duration,
                est_from_chars,
                float(len(timeline_indices)) * self.min_duration,
            )

        total_dur = round(float(probed_total), 3)

        if not anchored_pos:
            self._align_unanchored(result, timeline_indices, total_dur)
        else:
            self._align_with_anchors(result, timeline_indices, anchored_pos, total_dur)

        # Final invariant enforcement: strictly monotonic start_sec and non-overlapping end_sec
        self._enforce_strict_monotonic_and_bounds(result, timeline_indices, total_dur)
        return result

    def _align_unanchored(
        self,
        cues: List[SubtitleCue],
        timeline_indices: List[int],
        total_dur: float,
    ) -> None:
        weights = [_cue_weight(cues[i]) for i in timeline_indices]
        total_w = sum(weights) or 1.0
        cursor = 0.0
        n = len(timeline_indices)

        for pos, idx in enumerate(timeline_indices):
            share = total_dur * (weights[pos] / total_w)
            start = cursor
            raw_end = total_dur if pos == n - 1 else cursor + share
            # Cap duration to max_duration while keeping gap before next cue
            usable_end = raw_end if pos == n - 1 else max(start + 0.05, raw_end - self.gap_sec)
            end = min(usable_end, start + self.max_duration, total_dur)
            if end <= start:
                end = min(total_dur, start + 0.05)

            cues[idx].start_sec = round(start, 3)
            cues[idx].end_sec = round(end, 3)
            cues[idx].timestamp_source = "interpolated"
            cursor = raw_end

    def _align_with_anchors(
        self,
        cues: List[SubtitleCue],
        timeline_indices: List[int],
        anchored_pos: List[int],
        total_dur: float,
    ) -> None:
        n = len(timeline_indices)
        starts: List[Optional[float]] = [cues[i].start_sec for i in timeline_indices]
        sources: List[str] = [cues[i].timestamp_source for i in timeline_indices]

        # 1. Fill leading unanchored cues before first anchor
        first_a = anchored_pos[0]
        if first_a > 0:
            first_t = max(0.0, float(starts[first_a] or 0.0))
            self._fill_span_starts(cues, timeline_indices, starts, sources, 0, first_a, 0.0, first_t)

        # 2. Fill interior gaps between consecutive anchors
        for k in range(len(anchored_pos) - 1):
            a = anchored_pos[k]
            b = anchored_pos[k + 1]
            if b - a > 1:
                t_a = float(starts[a] or 0.0)
                t_b = max(t_a, float(starts[b] or t_a))
                self._fill_span_starts(cues, timeline_indices, starts, sources, a + 1, b, t_a, t_b, include_left=True)

        # 3. Fill trailing unanchored cues after last anchor
        last_a = anchored_pos[-1]
        if last_a < n - 1:
            last_t = float(starts[last_a] or 0.0)
            end_t = max(total_dur, last_t + (n - last_a) * self.min_duration)
            self._fill_span_starts(cues, timeline_indices, starts, sources, last_a + 1, n, last_t, end_t, include_left=True)

        # 4. Resolve tied or non-monotonic consecutive starts (e.g. two lines both anchored at [03:16])
        pos = 0
        while pos < n:
            run_end = pos + 1
            base_t = float(starts[pos] or 0.0)
            while run_end < n and float(starts[run_end] or 0.0) <= base_t:
                run_end += 1
            if run_end - pos > 1:
                next_t = float(starts[run_end]) if run_end < n else max(total_dur, base_t + (run_end - pos) * self.min_duration)
                span = max(0.05 * (run_end - pos), next_t - base_t)
                weights = [_cue_weight(cues[timeline_indices[p]]) for p in range(pos, run_end)]
                total_w = sum(weights) or 1.0
                acc = 0.0
                for offset, p in enumerate(range(pos, run_end)):
                    starts[p] = round(base_t + span * (acc / total_w), 3)
                    if offset > 0 and sources[p] == "anchor":
                        sources[p] = "interpolated"
                    acc += weights[offset]
            pos = run_end

        # 5. Compute end_sec from starts (dynamically relax cap for long lines when next anchor exists)
        for pos, idx in enumerate(timeline_indices):
            s = max(0.0, float(starts[pos] or 0.0))
            has_next = pos + 1 < n
            next_s = float(starts[pos + 1]) if has_next else max(total_dur, s + self.min_duration)
            max_allowed = next_s - self.gap_sec if has_next else max(total_dur, s + self.min_duration)
            dynamic_max = max(self.max_duration, _cue_weight(cues[idx]) / 3.0)
            e = min(max_allowed, s + dynamic_max)
            if e <= s:
                e = next_s if has_next and next_s > s else s + 0.05

            cues[idx].start_sec = round(s, 3)
            cues[idx].end_sec = round(e, 3)
            cues[idx].timestamp_source = sources[pos]

    def _fill_span_starts(
        self,
        cues: List[SubtitleCue],
        timeline_indices: List[int],
        starts: List[Optional[float]],
        sources: List[str],
        lo: int,
        hi: int,
        t_start: float,
        t_end: float,
        include_left: bool = False,
    ) -> None:
        """Linearly interpolate start times for positions [lo, hi) within [t_start, t_end]."""
        count = hi - lo
        if count <= 0:
            return
        span = max(0.0, t_end - t_start)
        if include_left and lo > 0:
            # Account for the cue at lo - 1 occupying the start of [t_start, t_end]
            weights = [_cue_weight(cues[timeline_indices[p]]) for p in range(lo - 1, hi)]
            total_w = sum(weights) or 1.0
            acc = weights[0]
            for k, p in enumerate(range(lo, hi)):
                starts[p] = round(t_start + span * (acc / total_w), 3)
                sources[p] = "interpolated"
                acc += weights[k + 1]
        else:
            weights = [_cue_weight(cues[timeline_indices[p]]) for p in range(lo, hi)]
            total_w = sum(weights) or 1.0
            acc = 0.0
            for k, p in enumerate(range(lo, hi)):
                starts[p] = round(t_start + span * (acc / total_w), 3)
                sources[p] = "interpolated"
                acc += weights[k]

    def _enforce_strict_monotonic_and_bounds(
        self,
        cues: List[SubtitleCue],
        timeline_indices: List[int],
        total_dur: float,
    ) -> None:
        eps = 0.01
        prev_start = -1.0
        n = len(timeline_indices)
        for pos, idx in enumerate(timeline_indices):
            c = cues[idx]
            s = float(c.start_sec or 0.0)
            if s <= prev_start:
                s = round(prev_start + eps, 3)
            c.start_sec = round(s, 3)
            prev_start = c.start_sec

        for pos, idx in enumerate(timeline_indices):
            c = cues[idx]
            s = float(c.start_sec or 0.0)
            e = float(c.end_sec or (s + self.min_duration))
            if pos + 1 < n:
                next_s = float(cues[timeline_indices[pos + 1]].start_sec or (s + self.min_duration))
                limit = next_s - self.gap_sec if (next_s - s) > (self.gap_sec + eps) else next_s
                e = min(e, limit)
            else:
                if total_dur > s:
                    e = min(e, max(total_dur, s + eps))
            if e <= s:
                e = round(s + eps, 3)
                if pos + 1 < n:
                    next_s = float(cues[timeline_indices[pos + 1]].start_sec or e)
                    if e > next_s:
                        e = next_s
            c.end_sec = round(e, 3)


class QwenForcedAligner(AlignerAdapter):
    """Local Qwen3-ForcedAligner-0.6B aligner via isolated one-shot worker subprocess."""

    name = "qwen3_forced_aligner"

    def __init__(
        self,
        aligner_python: Optional[str] = None,
        model_path: Optional[str] = None,
        ffmpeg_path: Optional[str] = None,
        ffprobe_path: Optional[str] = None,
        worker_script: Optional[Path] = None,
        min_duration: float = QWEN_MIN_CUE_DUR_SEC,
        gap_sec: float = 0.02,
    ) -> None:
        self.aligner_python = str(aligner_python or "").strip()
        self.model_path = str(model_path or "").strip()
        self.ffmpeg_path = str(ffmpeg_path or "").strip() or None
        self.ffprobe_path = str(ffprobe_path or "").strip() or None
        self.worker_script = (
            Path(worker_script).resolve()
            if worker_script
            else (Path(__file__).resolve().parent.parent / "scripts" / "qwen_align_worker.py")
        )
        self.min_duration = max(0.1, float(min_duration))
        self.gap_sec = max(0.0, float(gap_sec))
        self.last_run_info: Dict[str, Any] = {}

    @staticmethod
    def _is_valid_model_ref(model_path: str) -> bool:
        m = str(model_path or "").strip()
        if not m:
            return False
        if Path(m).exists():
            return True
        # Allow HuggingFace repo IDs like "Qwen/Qwen3-ForcedAligner-0.6B"
        if "/" in m and "\\" not in m and not Path(m).is_absolute():
            parts = [p for p in m.split("/") if p]
            return len(parts) == 2
        return False

    def capabilities(self) -> Dict[str, Any]:
        py_ok = bool(self.aligner_python and Path(self.aligner_python).is_file())
        model_ok = self._is_valid_model_ref(self.model_path)
        worker_ok = self.worker_script.is_file()
        ready = py_ok and model_ok and worker_ok
        missing: List[str] = []
        if not py_ok:
            missing.append("aligner_python")
        if not model_ok:
            missing.append("aligner_model_path")
        if not worker_ok:
            missing.append("qwen_align_worker.py")
        return {
            "name": self.name,
            "implemented": True,
            "ready": ready,
            "status": "ready" if ready else "unconfigured",
            "model_target": "Qwen3-ForcedAligner-0.6B",
            "aligner_python": self.aligner_python,
            "model_path": self.model_path,
            "python_exists": py_ok,
            "model_exists": model_ok,
            "missing": missing,
            "description": (
                "Local Qwen3-ForcedAligner-0.6B word/sentence forced alignment (auto-segments >270s audio)."
            ),
        }

    def _slice_audio_segment(
        self,
        ffmpeg_bin: str,
        audio_path: Path,
        out_wav: Path,
        offset_sec: float,
        duration_sec: float,
    ) -> None:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        cmd = [
            ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{max(0.0, offset_sec):.3f}",
            "-t",
            f"{max(0.5, duration_sec):.3f}",
            "-i",
            str(audio_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "wav",
            str(out_wav),
        ]
        proc = subprocess.run(cmd, capture_output=True, timeout=180, creationflags=creationflags)
        if proc.returncode != 0 or not out_wav.is_file() or out_wav.stat().st_size == 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip() or "ffmpeg 切分 16kHz WAV 失败"
            raise RuntimeError(f"切分临时音频失败 ({offset_sec:.1f}s+{duration_sec:.1f}s): {err}")

    def align(
        self,
        audio_path: Optional[str],
        cues: List[SubtitleCue],
        duration_sec: Optional[float] = None,
        language: str = "Japanese",
        progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        **kwargs: Any,
    ) -> List[SubtitleCue]:
        def _report(
            percent: int,
            message: str,
            *,
            indeterminate: bool = False,
            done: int = 0,
            total: int = 0,
        ) -> None:
            if progress_cb is not None:
                try:
                    progress_cb(
                        {
                            "percent": max(0, min(100, int(percent))),
                            "indeterminate": bool(indeterminate),
                            "done": int(done),
                            "total": int(total),
                            "message": str(message),
                        }
                    )
                except Exception:
                    pass

        if not cues:
            return []
        if not audio_path or not Path(audio_path).is_file():
            raise ValueError("该片段未绑定有效的音频文件，无法执行 Qwen3 精准打轴。")

        caps = self.capabilities()
        if not caps["python_exists"]:
            raise RuntimeError(
                f"未找到打轴 Python 环境：{self.aligner_python or '(未配置)'}，请在右上角「环境设置」中配置。"
            )
        if not caps["model_exists"]:
            raise RuntimeError(
                f"未找到 Qwen3-ForcedAligner 模型路径：{self.model_path or '(未配置)'}，请在右上角「环境设置」中配置。"
            )
        if not self.worker_script.is_file():
            raise RuntimeError(f"缺少推理脚本：{self.worker_script}")

        ffmpeg_bin = self.ffmpeg_path or shutil.which("ffmpeg")
        if not ffmpeg_bin:
            raise RuntimeError(
                "未检测到 ffmpeg，无法导出 16kHz 单声道临时音频供 Qwen3 对齐。请在右上角「环境设置」中配置 ffmpeg 路径。"
            )

        audio_p = Path(audio_path).resolve()
        total_dur = probe_audio_duration(
            str(audio_p), fallback_duration=duration_sec, ffprobe_path=self.ffprobe_path
        )
        if total_dur is None or total_dur <= 0:
            raise RuntimeError("无法探测音频时长，请先确认音频文件完整或手动填写片段时长。")

        result = [copy.deepcopy(c) for c in cues]
        timeline_indices = [i for i, c in enumerate(result) if c.cue_type != "heading"]
        if not timeline_indices:
            return result

        # Collect cues with usable Japanese text (cleaned ONLY for alignment model)
        alignable: List[Tuple[SubtitleCue, str]] = []
        alignable_index_set = set()
        for idx in timeline_indices:
            c = result[idx]
            cleaned = clean_text_for_alignment(c.text_ja)
            if cleaned:
                alignable.append((c, cleaned))
                alignable_index_set.add(c.index)

        if not alignable:
            raise ValueError(
                "当前片段没有可用于 Qwen3 对齐的日文原文（text_ja 为空或全为舞台提示），请先导入含日文台词的文本。"
            )

        heading_indices = [c.index for c in result if c.cue_type == "heading"]
        planned = plan_qwen_alignment_segments(
            alignable,
            total_duration_sec=total_dur,
            heading_indices=heading_indices,
        )
        total_segs = len(planned)
        _report(5, f"准备切分 {total_segs} 段音频...", done=0, total=total_segs)

        with tempfile.TemporaryDirectory(prefix="qwen_align_") as td:
            td_path = Path(td)
            worker_segments: List[Dict[str, Any]] = []
            for si, seg in enumerate(planned):
                seg_wav = td_path / f"seg_{si:03d}.wav"
                self._slice_audio_segment(
                    ffmpeg_bin=ffmpeg_bin,
                    audio_path=audio_p,
                    out_wav=seg_wav,
                    offset_sec=float(seg["offset_sec"]),
                    duration_sec=float(seg["duration_sec"]),
                )
                worker_segments.append(
                    {
                        "audio_path": str(seg_wav),
                        "offset_sec": float(seg["offset_sec"]),
                        "duration_sec": float(seg["duration_sec"]),
                        "cues": seg["cues"],
                    }
                )
                slice_pct = 5 + int(5 * (si + 1) / max(1, total_segs))
                _report(
                    slice_pct,
                    f"已切分音频 {si + 1}/{total_segs}...",
                    done=si + 1,
                    total=total_segs,
                )

            in_json = td_path / "worker_in.json"
            out_json = td_path / "worker_out.json"
            in_json.write_text(
                json.dumps(
                    {
                        "model_path": self.model_path,
                        "language": str(language or "Japanese").strip() or "Japanese",
                        "segments": worker_segments,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )

            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            timeout_sec = max(600, int(total_dur * 2.5))

            _report(15, "正在启动本地模型推理进程...", indeterminate=True, done=0, total=total_segs)
            proc = subprocess.Popen(
                [
                    self.aligner_python,
                    str(self.worker_script),
                    "--input",
                    str(in_json),
                    "--output",
                    str(out_json),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=creationflags,
            )

            timed_out = False

            def _kill_on_timeout() -> None:
                nonlocal timed_out
                if proc.poll() is None:
                    timed_out = True
                    try:
                        proc.kill()
                    except OSError:
                        pass

            timer = threading.Timer(timeout_sec, _kill_on_timeout)
            timer.daemon = True
            timer.start()
            stderr_lines: List[str] = []
            try:
                if proc.stderr is not None:
                    for raw_line in proc.stderr:
                        line = raw_line.strip()
                        if not line:
                            continue
                        if line.startswith("@@PROGRESS "):
                            try:
                                p_obj = json.loads(line[len("@@PROGRESS ") :])
                                stage = str(p_obj.get("stage") or "")
                                p_done = int(p_obj.get("done") or 0)
                                p_total = int(p_obj.get("total") or total_segs)
                                p_msg = str(p_obj.get("message") or "")
                                if stage == "loading":
                                    _report(15, p_msg or "正在加载模型到 GPU...", indeterminate=True, done=p_done, total=p_total)
                                elif stage == "aligning":
                                    pct = 20 + int(75 * p_done / max(1, p_total))
                                    _report(pct, p_msg or f"对齐分片 {p_done}/{p_total}...", indeterminate=False, done=p_done, total=p_total)
                                else:
                                    _report(15, p_msg or "正在处理...", indeterminate=True, done=p_done, total=p_total)
                            except Exception:
                                stderr_lines.append(line)
                        else:
                            stderr_lines.append(line)
                proc.wait()
            finally:
                timer.cancel()
                if proc.stderr is not None:
                    try:
                        proc.stderr.close()
                    except OSError:
                        pass

            stderr_text = "\n".join(stderr_lines).strip()
            if timed_out:
                raise RuntimeError(f"Qwen3 精准打轴超时（>{timeout_sec}s），已中止推理进程。")

            if not out_json.is_file():
                stderr_tail = stderr_text[-600:]
                raise RuntimeError(
                    f"Qwen3 打轴子进程异常退出 (code={proc.returncode})：{stderr_tail or '未生成输出文件'}"
                )

            out_data = json.loads(out_json.read_text(encoding="utf-8"))
            if not out_data.get("ok"):
                err_msg = out_data.get("error") or stderr_text or "未知推理错误"
                raise RuntimeError(f"Qwen3 精准打轴失败：{err_msg}")

        # Apply aligned timestamps back onto result cues
        aligned_map: Dict[int, Dict[str, Any]] = {}
        for item in out_data.get("results") or []:
            if isinstance(item, dict) and "index" in item:
                aligned_map[int(item["index"])] = item

        aligned_count = 0
        for idx in timeline_indices:
            c = result[idx]
            hit = aligned_map.get(c.index)
            if hit is not None:
                c.start_sec = round(max(0.0, min(total_dur, float(hit["start_sec"]))), 3)
                c.end_sec = round(max(0.0, min(total_dur, float(hit["end_sec"]))), 3)
                c.timestamp_source = "aligned"
                aligned_count += 1

        # Interpolate any skipped timeline cues (e.g., SE / note / empty text_ja)
        skipped_count = len(timeline_indices) - aligned_count
        if skipped_count > 0:
            self._interpolate_unaligned_cues(result, timeline_indices, aligned_map, total_dur)

        # Final invariant enforcement: strictly monotonic, non-overlapping, min_duration >= 0.35s where space allows
        self._enforce_monotonic_and_min_duration(result, timeline_indices, total_dur)

        matched_cues = int(out_data.get("matched_cues") or 0)
        matched_tokens = int(out_data.get("matched_tokens") or 0)
        self.last_run_info = {
            "device": str(out_data.get("device") or "unknown"),
            "elapsed_sec": float(out_data.get("elapsed_sec") or 0.0),
            "segment_count": len(planned),
            "aligned_count": aligned_count,
            "matched_cues": matched_cues,
            "matched_tokens": matched_tokens,
            "skipped_count": skipped_count,
            "duration_sec": total_dur,
        }
        return result

    def _interpolate_unaligned_cues(
        self,
        cues: List[SubtitleCue],
        timeline_indices: List[int],
        aligned_map: Dict[int, Dict[str, Any]],
        total_dur: float,
    ) -> None:
        n = len(timeline_indices)
        pos = 0
        while pos < n:
            idx = timeline_indices[pos]
            if cues[idx].index in aligned_map:
                pos += 1
                continue
            run_end = pos + 1
            while run_end < n and cues[timeline_indices[run_end]].index not in aligned_map:
                run_end += 1

            left_t = (
                float(cues[timeline_indices[pos - 1]].end_sec or 0.0)
                if pos > 0
                else 0.0
            )
            right_t = (
                float(cues[timeline_indices[run_end]].start_sec or total_dur)
                if run_end < n
                else total_dur
            )
            if right_t <= left_t:
                right_t = min(total_dur, left_t + (run_end - pos) * self.min_duration)

            weights = [_cue_weight(cues[timeline_indices[k]]) for k in range(pos, run_end)]
            total_w = sum(weights) or 1.0
            span = max(0.05 * (run_end - pos), right_t - left_t)
            acc = 0.0
            for wi, k in enumerate(range(pos, run_end)):
                c = cues[timeline_indices[k]]
                s = left_t + span * (acc / total_w)
                acc += weights[wi]
                e = left_t + span * (acc / total_w)
                c.start_sec = round(s, 3)
                c.end_sec = round(max(s + 0.05, e - self.gap_sec), 3)
                c.timestamp_source = "interpolated"
            pos = run_end

    def _enforce_monotonic_and_min_duration(
        self,
        cues: List[SubtitleCue],
        timeline_indices: List[int],
        total_dur: float,
    ) -> None:
        eps = 0.01
        prev_start = -1.0
        n = len(timeline_indices)
        for idx in timeline_indices:
            c = cues[idx]
            s = max(0.0, float(c.start_sec or 0.0))
            if s <= prev_start:
                s = round(prev_start + eps, 3)
            c.start_sec = round(s, 3)
            prev_start = c.start_sec

        for pos, idx in enumerate(timeline_indices):
            c = cues[idx]
            s = float(c.start_sec or 0.0)
            e = float(c.end_sec or (s + self.min_duration))
            if e - s < self.min_duration:
                e = s + self.min_duration
            if pos + 1 < n:
                next_s = float(cues[timeline_indices[pos + 1]].start_sec or (s + self.min_duration))
                limit = next_s - self.gap_sec if (next_s - s) > (self.gap_sec + eps) else next_s
                e = min(e, limit)
            else:
                if total_dur > s:
                    e = min(e, max(total_dur, s + eps))
            if e <= s:
                e = round(s + eps, 3)
                if pos + 1 < n:
                    next_s = float(cues[timeline_indices[pos + 1]].start_sec or e)
                    if e > next_s:
                        e = next_s
            c.end_sec = round(e, 3)


class QwenForcedAlignerStub(AlignerAdapter):
    """Backward-compatible placeholder stub (use QwenForcedAligner for live alignment)."""

    name = "qwen3_forced_aligner_stub"

    def capabilities(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "implemented": False,
            "status": "deprecated_stub",
            "model_target": "Qwen3-ForcedAligner-0.6B",
            "description": "Legacy stub retained for compatibility; use QwenForcedAligner instead.",
        }

    def align(
        self,
        audio_path: Optional[str],
        cues: List[SubtitleCue],
        duration_sec: Optional[float] = None,
        **kwargs: Any,
    ) -> List[SubtitleCue]:
        raise NotImplementedError(
            "Reserved for Phase 3: QwenForcedAlignerStub (Qwen3-ForcedAligner-0.6B) is not implemented yet."
        )
